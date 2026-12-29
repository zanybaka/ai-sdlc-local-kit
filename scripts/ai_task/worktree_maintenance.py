"""Standing bounded preservation and release of terminal attempt checkouts."""

from __future__ import annotations

import errno
import hashlib
import heapq
import json
import math
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from itertools import islice
from pathlib import Path
from typing import Any

from ai_task import preservation
from ai_task._shared import now, pid_alive
from ai_task.artifacts import _safe_path, artifact_prune_keep_reason
from ai_task.capture_ref_transaction import capture_publication_exists
from ai_task.local_storage import (
    LocalStorageBoundReached,
    decode_evidence,
    read_local_regular_file,
    require_local_metadata,
    require_local_worktree,
    worktree_creation_identity_error,
)
from ai_task.preservation import (
    _git,
    _owned_checkout,
    preserve_run_worktree,
    verify_preserved_checkout,
)
from ai_task.project_mode import require_legacy
from ai_task.restore_objects import PublishedRestoreBound
from ai_task.review_queue import remove_review_run
from ai_task.runs import (
    RUN_BRANCH_NAMESPACE,
    WorktreeBudgetReached,
    _run_worktree_removal,
    bounded_worktree_operations,
    external_worktree_verification,
    note_worktree_proof_progress,
    release_run_worktree,
    remove_run_worktree,
    worktree_operation_timeout,
)
from ai_task.state import (
    StateLockTimeoutError,
    _state_lock,
    _state_public_view,
    _write_json_atomic,
    clear_run_ownership_field,
    load_state,
    save_state,
)
from ai_task.worktree_capture import (
    retire_published_checkpoint,
    retire_redundant_checkpoint,
)
from ai_task.worktree_lock import (
    WorktreeMaintenanceBusy,
    WorktreeMaintenanceLease,
    worktree_maintenance_lock,
)

_TERMINAL = {"done", "failed", "dry_run", "backend_unusable", "superseded"}
_PROGRESS = ".ai-task/cleanup/worktree-maintenance.json"


_RECEIPT_MAX_BYTES = 16384
_FINDER_METADATA = ".DS_Store"
_FINDER_MAX_BYTES = 1024 * 1024
_REMOVAL_EVIDENCE = ".ai-task/cleanup/native-removal-recovery"


def _read_creation_receipt(
    receipt_path: Path,
) -> tuple[dict[str, Any] | None, str]:
    """Open the receipt as a regular local file and parse a bounded payload.

    Review rework: a FIFO at the receipt path used to hang the
    whole maintenance pass past its deadline, because a plain read blocks on a
    writer that never comes. The open itself now refuses symlinks
    (O_NOFOLLOW), opens non-blocking so a FIFO cannot park the reader, and
    fstat on the opened descriptor closes the substitution window between a
    type check and the read: only a regular file is read, at most
    _RECEIPT_MAX_BYTES + 1 bytes through this exact descriptor.
    """
    try:
        initial = require_local_metadata(receipt_path)
    except (OSError, ValueError) as exc:
        return None, f"unreadable creation receipt: {exc}"
    try:
        fd = os.open(
            receipt_path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK, errno.EPERM, errno.EACCES):
            return None, "creation receipt is not a readable regular local file; refuse and inspect"
        return None, f"unreadable creation receipt: {exc}"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            kind = "a FIFO" if stat.S_ISFIFO(info.st_mode) else "not a regular file"
            return None, f"creation receipt is {kind}; refuse and inspect"
        if (info.st_dev, info.st_ino) != (initial.st_dev, initial.st_ino):
            return None, "creation receipt changed while opening; inspect explicitly"
        chunks: list[bytes] = []
        total = 0
        while total <= _RECEIPT_MAX_BYTES:
            chunk = os.read(fd, min(4096, _RECEIPT_MAX_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            chunks.append(chunk)
        if total > _RECEIPT_MAX_BYTES:
            return None, "oversized creation receipt; inspect explicitly"
        receipt = json.loads(b"".join(chunks).decode("utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"unreadable creation receipt: {exc}"
    finally:
        os.close(fd)
    if not isinstance(receipt, dict):
        return None, "unknown worktree recovery receipt"
    return receipt, ""


def _git_lock_barrier(checkout: Path, common: Path, branch: str) -> str | None:
    """Check the target ref and the checkout/common Git administrative locks."""
    ref_lock = f"refs/heads/{branch}.lock"
    try:
        (common / ref_lock).lstat()
    except FileNotFoundError:
        pass
    else:
        return f"Git lock present ({ref_lock}); retain checkout until its owner finishes"
    git_dir = Path(os.fsdecode(_git(checkout, "rev-parse", "--absolute-git-dir")).strip())
    for folder in dict.fromkeys((git_dir, common)):
        require_local_metadata(folder)
        with os.scandir(folder) as entries:
            for entry in entries:
                worktree_operation_timeout(1)
                if entry.name.endswith(".lock"):
                    return f"Git lock present ({entry.name}); retain checkout until its owner finishes"
    return None


def _receipt_only_barrier(
    root: Path, state: dict[str, Any], rid: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate one unregistered ready receipt, or name its barrier.

    A prepared checkout whose run row never appeared (refusal or interruption
    between ``prepare_run_worktree`` and the durable publish) is recoverable
    only through this proof chain: a valid producer receipt, exact path and
    dev/inode identity, Git registration on the receipt's own branch of this
    repository, a dead creator, no lease and no review claim. Anything else is
    a named barrier, never an assumed-disposable directory. Returns the
    pseudo-run carrying only receipt facts, or None with the reason.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", rid):
        return None, "invalid run identity in creation receipt directory"
    directory = root / ".ai-task/runs" / rid
    receipt_path = directory / "worktree-creation.json"
    if rid in state.get("runs", {}):
        return None, None  # the ordinary run-row path owns this checkout
    if rid in state.get("review_queue", []):
        return None, "pending review queue"
    for path in (directory, directory.parent, root / ".ai-task"):
        if path.is_symlink():
            return None, "symlinked run receipt path"
    if not os.path.lexists(receipt_path):
        return None, None
    receipt, read_problem = _read_creation_receipt(receipt_path)
    if receipt is None:
        return None, read_problem
    rel = f".ai-task/worktrees/{rid}"
    if (
        receipt.get("schema_version") != 1
        or receipt.get("id") != rid
        or receipt.get("worktree_path") != rel
        or receipt.get("phase") != "ready"
        or receipt.get("rollback") != "not_attempted"
    ):
        return None, "creation recovery/ownership requires inspection"
    task_id = receipt.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return None, "creation receipt names no owning task"
    creator = receipt.get("creator_pid")
    if type(creator) is not int or creator <= 0:
        return None, "creation receipt has no creator pid; ownership unverifiable"
    if os.name == "posix":
        try:
            os.kill(creator, 0)
        except ProcessLookupError:
            pass
        except (OSError, OverflowError) as exc:
            return None, f"cannot verify creation receipt's creator process: {exc}"
        else:
            return None, "creation receipt's creator process is still alive"
    elif pid_alive(creator):
        return None, "creation receipt's creator process is still alive"
    checkout = root / rel
    removal = directory / "worktree-removal.json"
    if checkout.is_symlink() or checkout.parent.is_symlink():
        return None, "symlinked checkout path; retain for inspection"
    if not checkout.is_dir():
        if not checkout.exists() and os.path.lexists(removal):
            return None, None  # no checkout to remove
        return None, "prepared checkout is missing or not a directory; inspect explicitly"
    if os.path.lexists(removal):
        return None, "prior removal receipt exists; inspect remaining checkout before retrying"
    try:
        identity_problem = worktree_creation_identity_error(root, checkout, receipt)
    except (OSError, ValueError) as exc:
        return None, f"cannot inspect prepared checkout: {exc}"
    if identity_problem:
        return None, identity_problem
    branch = receipt.get("worktree_branch")
    if not isinstance(branch, str) or not branch.startswith(RUN_BRANCH_NAMESPACE):
        return None, "receipt branch is outside the run namespace"
    lease = state.get("leases", {}).get(task_id)
    if lease:
        return None, (
            f"task lease remains (held by run {lease.get('run_id', 'unknown')}); "
            "finish its owner before receipt recovery"
        )
    listed = _git(root, "worktree", "list", "--porcelain", "-z")
    marker = b"worktree " + os.fsencode(checkout.resolve())
    fields = []
    for block in listed.split(b"\0\0"):
        if block.split(b"\0", 1)[0] == marker:
            fields = block.split(b"\0")
            break
    if not fields:
        return None, "prepared checkout is not registered; inspect Git state explicitly"
    if any(f == b"locked" or f.startswith(b"locked ") for f in fields):
        return None, "checkout is locked; unlock it explicitly before receipt recovery"
    try:
        head = _git(checkout, "symbolic-ref", "--short", "HEAD").decode().strip()
        common = Path(
            _git(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir")
            .decode()
            .strip()
        )
        root_common = Path(
            _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
            .decode()
            .strip()
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, f"cannot establish checkout identity: {exc}"
    if head != branch:
        return None, f"checkout branch {head} differs from receipt branch {branch}"
    if common.resolve() != root_common.resolve():
        return None, "checkout belongs to a foreign Git repository"
    lock_problem = _git_lock_barrier(checkout, common, branch)
    if lock_problem:
        return None, lock_problem
    return {
        "id": rid,
        "task_id": task_id,
        "worktree_path": rel,
        "worktree_branch": branch,
        "_creation_receipt": receipt,
    }, ""


def _receipt_recheck(root: Path, original: dict[str, Any]) -> None:
    """Re-establish the whole receipt proof immediately before removal (rework).

    Called at the destructive boundary (the preservation ``before_remove``
    hook, or directly before a removal that only follows an earlier published
    record): everything proven at the start of the pass is proven again
    against fresh state and the live filesystem — the receipt, its exact
    directory identity, Git registration and branch, the creator process, the
    run row, the review queue, the task lease and every Git lock. A changed
    or contradictory proof raises and the checkout stays.
    """
    state = load_state(root)
    pseudo, barrier = _receipt_only_barrier(root, state, original["id"])
    if pseudo is None:
        raise ValueError(barrier or "receipt ownership no longer established")
    if pseudo != original:
        raise ValueError("creation receipt ownership changed during preservation")


def _receipt_window(
    root: Path, registered_runs: dict[str, Any], cursor: str, limit: int,
) -> list[str]:
    """Rotate over active Git worktrees without enumerating historical receipts."""
    managed = root / ".ai-task/worktrees"
    if managed.is_symlink():
        raise ValueError("symlinked checkout directory; retain for inspection")
    candidates: set[str] = set()
    listed = _git(root, "worktree", "list", "--porcelain", "-z")
    for block in listed.split(b"\0\0"):
        worktree = block.split(b"\0", 1)[0]
        if worktree.startswith(b"worktree "):
            path = Path(os.fsdecode(worktree[9:]))
            if path.parent == managed and path.name not in registered_runs:
                candidates.add(path.name)
        worktree_operation_timeout()

    # Include a bounded sample of paths Git does not own for diagnostics only.
    # Historical receipts without a checkout cannot be removal candidates.
    try:
        entries = os.scandir(managed)
    except FileNotFoundError:
        pass
    else:
        with entries:
            for entry in islice(entries, limit):
                worktree_operation_timeout()
                if entry.name not in registered_runs and (
                    entry.is_symlink() or entry.is_dir(follow_symlinks=False)
                ):
                    candidates.add(entry.name)
    return heapq.nsmallest(limit + 1, candidates, key=lambda name: (name <= cursor, name))


def _receipt_guard(root: Path, run: dict[str, Any], *, allow_removal_recovery: bool = False) -> None:
    run_id = str(run.get("id", ""))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError("invalid run identity")
    directory = root / ".ai-task/runs" / run_id
    for path in (directory, directory.parent, root / ".ai-task"):
        if path.is_symlink():
            raise ValueError("symlinked run receipt path")
    for name in ("worktree-creation.json", "worktree-removal.json"):
        path = directory / name
        if not path.exists() and not path.is_symlink():
            continue  # legacy state-only ownership is independently checked
        receipt = json.loads(read_local_regular_file(path, _RECEIPT_MAX_BYTES))
        if not isinstance(receipt, dict):
            raise TypeError("unknown worktree recovery receipt")
        if name == "worktree-creation.json":
            if receipt.get("schema_version") != 1 or receipt.get("id") != run_id or receipt.get("phase") != "ready" or receipt.get("worktree_path") != run.get("worktree_path"):
                raise ValueError("creation recovery/ownership requires inspection")
            checkout = root / str(run.get("worktree_path", ""))
            if checkout.exists() and (identity_problem := worktree_creation_identity_error(root, checkout, receipt)):
                raise ValueError(identity_problem)
        elif not allow_removal_recovery and (receipt.get("phase") != "removed" or (root / str(run.get("worktree_path", ""))).exists()):
            raise ValueError("native removal recovery receipt requires inspection; no automatic retry")


def retire_rework_attempt(root: Path, run_id: str) -> None:
    """Explicitly close a resolved rejected attempt, keeping its evidence."""
    require_legacy(root)
    _retire_review_attempt(root, run_id, "rework")


def _retire_review_attempt(root: Path, run_id: str, verdict: str) -> None:
    from ai_task.delivery_timing import checkpoint_for_run

    with _state_lock(root, timeout_seconds=1), ExitStack() as locks:
        state = load_state(root)
        run = state.get("runs", {}).get(run_id)
        if not isinstance(run, dict) or run.get("id") != run_id or run.get("status") != "needs_review" or run.get("verdict") != verdict:
            raise ValueError(f"retirement requires an inactive needs_review attempt with verdict {verdict}")
        if verdict != "rework":
            if checkpoint_for_run(state, run_id):
                raise ValueError("wave checkpoint retains its review attempt")
            directory = f".ai-task/runs/{run_id}"
            if run.get("run_dir", directory) != directory:
                raise ValueError("cannot confirm the review attempt directory")
            for name in ("verify.lock", "review.lock"):
                lock = _safe_path(root, f"{directory}/{name}")
                locks.enter_context(_state_lock(root, lock_path=lock, timeout_seconds=0))

        if pid_alive(run.get("pid")):
            raise ValueError("cannot retire an active worker")
        if any(run.get(key) for key in ("pinned", "protected", "pending_acceptance", "keep_worktree")):
            raise ValueError("cannot retire a pinned/protected/pending acceptance attempt")
        protection = artifact_prune_keep_reason(root, run, run_id)
        if protection:
            raise ValueError(protection)
        _receipt_guard(root, run)
        task_id = str(run.get("task_id", ""))
        lease = state.get("leases", {}).get(task_id)
        if lease and lease.get("run_id") != run_id:
            raise ValueError("conflicting task lease; retain review state")
        run.update(status="failed", retired_at=now(), retirement_reason=f"reviewed {verdict} attempt; results retained")
        remove_review_run(state, run_id)
        if lease:
            state["leases"].pop(task_id)
        _write_json_atomic(root / ".ai-task/state.json", _state_public_view(state))


def _reason(
    root: Path, state: dict[str, Any], run: dict[str, Any], *,
    artifact_protections: dict[str, str] | None = None,
) -> str | None:
    run_id = str(run.get("id", ""))
    if run.get("status") not in _TERMINAL:
        return "finish review or recovery first; run is not terminal"
    if pid_alive(run.get("pid")):
        return "run process is still alive"
    if any(run.get(key) for key in ("pinned", "protected", "pending_acceptance", "keep_worktree")):
        return "explicit keep, pin or pending acceptance"
    if run_id in state.get("review_queue", []):
        return "pending review queue"
    if state.get("leases", {}).get(str(run.get("task_id", ""))):
        return "task lease remains; finish its owner before checkout release"
    if artifact_protections is not None:
        return artifact_protections.get(run_id)
    return artifact_prune_keep_reason(root, run, run_id)


def load_worktree_progress(root: Path) -> dict[str, Any]:
    path = root / _PROGRESS
    for parent in (path, path.parent, path.parent.parent):
        if parent.is_symlink():
            raise ValueError("symlinked maintenance progress is unsupported")
    try:
        progress = json.loads(read_local_regular_file(path, 4 * 1024 * 1024))
    except FileNotFoundError:
        return {"version": 1, "cursor": "", "runs": {}}
    if not isinstance(progress, dict) or progress.get("version") != 1 or not isinstance(progress.get("runs"), dict):
        raise ValueError("unknown maintenance progress; retain for inspection")
    return progress


def _legacy_validation_bound(row: dict[str, Any]) -> bool:
    return (
        row.get("phase") == "checkpoint_blocked"
        and row.get("checkpoint_retirement_blocked") is True
        and row.get("reason") == "preservation validation reached audit deadline"
        and bool(row.get("checkpoint") and row.get("record"))
    )


def worktree_inspection_reason(row: dict[str, Any], *, checkout_present: bool) -> str | None:
    """Decide whether ordinary maintenance will wait for explicit inspection."""
    if row.get("released_capture_blocked"):
        fallback = "released capture requires inspection"
    elif row.get("phase") == "checkpoint_blocked" and not _legacy_validation_bound(row):
        fallback = "capture checkpoint retirement requires inspection"
    elif row.get("phase") in {"attempting", "blocked"} and (
        checkout_present or row.get("reconciliation_blocked")
    ):
        fallback = "interrupted maintenance; inspect explicitly before --retry-run"
    else:
        return None
    reason = row.get("reason")
    return reason if isinstance(reason, str) and reason else fallback


def _guard(
    root: Path, run: dict[str, Any], *, allow_removal_recovery: bool = False,
    owned_capture_packed_lock: bool = False, state: dict | None = None,
) -> None:
    current_state = load_state(root) if state is None else state
    current = current_state.get("runs", {}).get(run["id"])
    if not isinstance(current, dict) or any(
        current.get(key) != run.get(key)
        for key in ("status", "pid", "worktree_path", "worktree_branch")
    ):
        raise ValueError("run ownership/activity changed during maintenance")
    reason = _reason(root, current_state, current)
    if reason:
        raise ValueError(reason)
    _receipt_guard(root, run, allow_removal_recovery=allow_removal_recovery)
    _owned_checkout(root, run, allow_missing=True, state=state)
    wt = root / run["worktree_path"]
    if wt.exists():
        git_dir = Path(_git(wt, "rev-parse", "--absolute-git-dir").decode().strip())
        common = Path(_git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip())
        known_lock = common / "packed-refs.lock" if owned_capture_packed_lock else None
        for folder in (git_dir, common):
            if any(path != known_lock for path in folder.glob("*.lock")):
                raise ValueError("Git lock present; retain checkout until its owner finishes")


def _reconcile_removed(
    root: Path, run: dict[str, Any], row: dict[str, Any], maintenance_lock: WorktreeMaintenanceLease,
) -> bool:
    """Repair a crash after native removal, never restart partial deletion."""
    path = root / str(run["worktree_path"])
    if path.exists() or path.is_symlink():
        return False
    receipt = root / ".ai-task/runs" / str(run["id"]) / "worktree-removal.json"
    if os.path.lexists(receipt.with_name("worktree-removal-recovery.json")):
        raise ValueError("explicit removal recovery receipt exists; inspect with --recover-removal")
    record_path = row.get("record")
    if not receipt.exists() or not isinstance(record_path, str):
        raise ValueError("missing checkout needs an owned removal receipt and validated restore mapping")
    journal = json.loads(read_local_regular_file(receipt, _RECEIPT_MAX_BYTES))
    if (
        not isinstance(journal, dict)
        or journal.get("run_id") != run["id"]
        or journal.get("original") != run["worktree_path"]
        or journal.get("phase") not in {"removing", "needs_inspection", "removed"}
        or pid_alive(journal.get("removal_pid"))
    ):
        raise ValueError("removal receipt ownership or process is uncertain")
    _record, _value, confirm = _validated_record(root, run["id"], record_path, maintenance_row=row, scoped=True)
    confirm()
    listed = _git(root, "worktree", "list", "--porcelain", "-z")
    if b"worktree " + str(path.resolve()).encode() + b"\0" in listed:
        raise ValueError("missing checkout is still registered; inspect and repair Git registration")
    _guard(root, run, allow_removal_recovery=True)
    journal.update(phase="removed", contents_verified=True, restore_record=record_path)
    _write_json_atomic(receipt, journal)
    released = release_run_worktree(root, run, _maintenance_lock=maintenance_lock)
    if released["error"]:
        raise ValueError(released["error"])
    row.pop("reason", None)
    row.pop("reconciliation_blocked", None)
    row.update(phase="removed", branch_kept=released["branch_kept"])
    return True


ValidatedRestore = tuple[Path, dict[str, Any], Callable[[], None]]


def _validated_record(
    root: Path, run_id: str, relative: Any, *, maintenance_row: dict[str, Any] | None = None,
    scoped: bool = False,
) -> ValidatedRestore:
    if not isinstance(relative, str):
        raise TypeError("missing validated restore mapping")
    record = root / relative
    expected = root / ".ai-task/preserved" / run_id
    if (
        record.parent != expected
        or record.suffix != ".json"
        or any(path.is_symlink() for path in (record, expected, expected.parent))
    ):
        raise ValueError("invalid restore mapping")
    payload = preservation.read_restore_payload(root, record)
    value = decode_evidence(payload)
    if (
        not isinstance(value, dict) or value.get("run_id") != run_id
        or value.get("ref") != f"refs/ai-task/preserved/{run_id}/{record.stem}"
    ):
        raise ValueError("restore mapping belongs to another run")
    if maintenance_row is not None:
        if maintenance_row.get("checkpoint", record.stem) != record.stem:
            raise ValueError("restore mapping does not own the expected checkpoint and refs")
        if (
            "record_sha256" in maintenance_row
            and hashlib.sha256(payload).hexdigest() != maintenance_row["record_sha256"]
        ):
            raise ValueError("published restore record changed; retain checkout and inspect")
    confirm = preservation._validate(root, value, published_path=record, retain_object_progress=scoped)
    if confirm is None:
        raise ValueError("published restore object proof was not established")
    return record, value, confirm


def _capture_transaction_binding(
    root: Path, run: dict[str, Any], record: Path, value: dict[str, Any],
) -> dict:
    checkout = root / run["worktree_path"]
    info = require_local_metadata(checkout)
    branch = run.get("worktree_branch") or _git(checkout, "symbolic-ref", "--short", "HEAD").decode().strip()
    if not stat.S_ISDIR(info.st_mode) or value["branch"] != branch:
        raise ValueError("capture transaction checkout or branch identity differs")
    payload = preservation.read_restore_payload(root, record)
    if decode_evidence(payload) != value:
        raise ValueError("capture transaction restore record changed")
    return {
        "owner": run["id"], "original": run["worktree_path"], "branch": value["branch"],
        "checkout": [info.st_dev, info.st_ino],
        "record": record.relative_to(root).as_posix(), "record_sha256": hashlib.sha256(payload).hexdigest(),
    }


def _interrupted_captures(row: dict) -> dict:
    proofs = row.setdefault("interrupted_captures", {})
    if not isinstance(proofs, dict):
        raise TypeError("unknown interrupted capture evidence")
    return proofs


def _retire_checkpoint(
    root: Path, progress: dict[str, Any], run: dict[str, Any], row: dict[str, Any],
    retained: list[dict],
) -> ValidatedRestore:
    checkpoint = row.get("checkpoint")
    if not isinstance(checkpoint, str):
        raise TypeError("missing capture checkpoint ownership")
    run_id = run["id"]
    verified = _validated_record(root, run_id, row.get("record"), maintenance_row=row, scoped=True)
    binding = None
    if run.get("worktree_path"):
        _guard(root, run)
        if (root / run["worktree_path"]).is_dir():
            binding = _capture_transaction_binding(root, run, verified[0], verified[1])
    other_ids = {
        key
        for owner, other in progress["runs"].items()
        if owner != run_id
        for key in [other.get("checkpoint"), *other.get("superseded", [])]
        if isinstance(key, str)
    }
    retire_published_checkpoint(root, checkpoint, other_ids, transaction_binding=binding, record=verified[1])
    proofs = row.get("interrupted_captures", {})
    for old in row.get("superseded", [])[:]:
        if not binding or not isinstance(proofs, dict) or not isinstance(proofs.get(old), dict):
            retained.append({"run_id": run_id, "path": f".ai-task/cleanup/captures/{old}",
                             "reason": "superseded capture retained: missing producer binding"})
            continue
        try:
            verified[2]()
            retire_redundant_checkpoint(root, old, binding["checkout"], verified[1], other_ids | {checkpoint},
                                        expected_proof=proofs[old])
            row["superseded"].remove(old)
            del proofs[old]
        except (ValueError, OSError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
            retained.append({"run_id": run_id, "path": f".ai-task/cleanup/captures/{old}",
                             "reason": f"superseded capture retained: {exc}"})
    if not proofs:
        row.pop("interrupted_captures", None)
    row.pop("checkpoint", None)
    row.pop("reason", None)
    row.pop("checkpoint_retirement_blocked", None)
    row["checkpoint_retired_at"] = now()
    return verified


def _reconcile_released_capture(
    root: Path, run: dict[str, Any], row: dict[str, Any], progress: dict[str, Any], *, dry_run: bool
) -> None:
    run_id = run["id"]
    checkpoint = row.get("checkpoint")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id) or not isinstance(checkpoint, str) or row.get("superseded"):
        raise ValueError("released checkout has ambiguous capture ownership")
    original = f".ai-task/worktrees/{run_id}"
    directory = root / ".ai-task/runs" / run_id
    if row.get("original") != original or any(p.is_symlink() for p in (directory, directory.parent, directory.parent.parent, (root / original).parent)):
        raise ValueError("released checkout has no exact managed path")
    creation_path = directory / "worktree-creation.json"
    removal_path = directory / "worktree-removal.json"
    creation, _ = _read_creation_receipt(creation_path)
    removal_bytes = read_local_regular_file(removal_path, _RECEIPT_MAX_BYTES)
    removal = json.loads(removal_bytes)
    if (
        creation is None or creation.get("schema_version") != 1 or creation.get("phase") != "ready"
        or creation.get("rollback") != "not_attempted"
        or creation.get("id") != run_id or creation.get("task_id") != run.get("task_id")
        or creation.get("worktree_path") != original
        or not isinstance(creation.get("worktree_branch"), str)
        or not isinstance(creation.get("directory_identity"), list)
        or len(creation["directory_identity"]) != 2
        or not all(type(value) is int for value in creation["directory_identity"])
        or not isinstance(removal, dict) or removal.get("version") != 1
        or removal.get("run_id") != run_id or removal.get("original") != original
        or removal.get("phase") != "removed" or pid_alive(removal.get("removal_pid"))
    ):
        raise ValueError("released checkout needs matching creation and completed removal receipts")
    capture_identity = creation["directory_identity"]
    confirmed_creation = None
    if "observed_directory_identity" in removal or "creation_receipt_sha256" in removal:
        observed = removal.get("observed_directory_identity")
        confirmed_creation = read_local_regular_file(creation_path, _RECEIPT_MAX_BYTES)
        if (
            not isinstance(creation.get("stable_directory_identity"), dict)
            or json.loads(confirmed_creation) != creation
            or hashlib.sha256(confirmed_creation).hexdigest() != removal.get("creation_receipt_sha256")
            or not isinstance(observed, list) or len(observed) != 2
            or any(type(part) is not int for part in observed) or observed[1] != capture_identity[1]
        ):
            raise ValueError("observed mount identity is not bound to the creation receipt; retain checkpoint")
        capture_identity = observed
    folder = root / ".ai-task/preserved" / run_id
    if folder.is_symlink() or folder.parent.is_symlink():
        raise ValueError("symlinked preservation owner")
    relative = row.get("record")
    if relative is None:
        records = list(islice(folder.glob("*.json"), 2))
        if len(records) != 1:
            raise ValueError("released checkpoint needs one unambiguous preserved restore record")
        relative = records[0].relative_to(root).as_posix()
    record_path, record, _confirm = _validated_record(
        root, run_id, relative,
        maintenance_row={key: row[key] for key in ("record_sha256",) if key in row},
    )
    if record["branch"] != creation["worktree_branch"]:
        raise ValueError("creation receipt and preserved branch disagree")
    other_ids = {
        key for owner, other in progress["runs"].items() if owner != run_id
        for key in [other.get("checkpoint"), *other.get("superseded", [])]
        if isinstance(key, str)
    }
    with _state_lock(root, timeout_seconds=min(1, worktree_operation_timeout())):
        state = load_state(root)
        current = state["runs"].get(run_id)
        if not isinstance(current, dict) or current.get("worktree_path") or _reason(root, state, current):
            raise ValueError("run ownership or protection changed during capture reconciliation")
        if decode_evidence(preservation.read_restore_payload(root, record_path)) != record:
            raise ValueError("restore record changed during capture reconciliation")
        if confirmed_creation is not None and (
            read_local_regular_file(creation_path, _RECEIPT_MAX_BYTES) != confirmed_creation
            or read_local_regular_file(removal_path, _RECEIPT_MAX_BYTES) != removal_bytes
        ):
            raise ValueError("worktree mount evidence changed during capture reconciliation")
        registrations = _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0")
        checkout = root / original
        if (
            os.path.lexists(checkout)
            or b"worktree " + os.fsencode(checkout) in registrations
            or b"branch refs/heads/" + os.fsencode(record["branch"]) in registrations
        ):
            raise ValueError("checkout path or branch is still in use; retain checkpoint")
        retire_redundant_checkpoint(
            root, checkpoint, capture_identity, record, other_ids, dry_run=dry_run,
        )


def _retained_proof_binding(checkout: Path, original: str, payload: bytes) -> dict[str, Any]:
    source = require_local_metadata(checkout)
    return {
        "version": 1, "record_sha256": hashlib.sha256(payload).hexdigest(),
        "original": original, "identity": [source.st_dev, source.st_ino],
    }


def _require_published_payload(root: Path, record_path: Path, payload: bytes) -> None:
    if preservation.read_restore_payload(root, record_path) != payload:
        raise ValueError("published restore record changed after capture; retain the original checkout")


def _remove_finalized(
    root: Path, run: dict[str, Any], row: dict[str, Any],
    verified_restore: ValidatedRestore | None = None,
    *, maintenance_lock: WorktreeMaintenanceLease,
) -> dict[str, Any]:
    record_path, record, confirm = verified_restore or _validated_record(
        root, run["id"], row.get("record"), maintenance_row=row, scoped=True,
    )
    _guard(root, run)
    checkout = root / run["worktree_path"]
    receipt = root / ".ai-task/runs" / run["id"] / "worktree-verified.json"
    payload = preservation.read_restore_payload(root, record_path)
    if decode_evidence(payload) != record:
        raise ValueError("restore record changed before retained content verification")
    binding = _retained_proof_binding(checkout, run["worktree_path"], payload)
    verified: dict[str, list[int]] = {}
    if os.path.lexists(receipt):
        saved = json.loads(read_local_regular_file(receipt, 16 * 1024 * 1024))
        if not isinstance(saved, dict) or any(saved.get(key) != value for key, value in binding.items()):
            raise ValueError("retained content proof belongs to a different checkout or restore record")
        verified = saved.get("files")
        if not isinstance(verified, dict) or any(
            not isinstance(value, list) or len(value) != 6
            or not all(type(item) is int for item in value) for value in verified.values()
        ):
            raise ValueError("unknown retained content proof")

    def verify_current() -> None:
        previous_count = len(verified)
        try:
            verify_preserved_checkout(checkout, record, verified=verified, before_final_check=confirm)
        except (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired):
            _write_json_atomic(receipt, {**binding, "files": verified})
            if len(verified) > previous_count:
                note_worktree_proof_progress()
            raise
        current = require_local_metadata(checkout)
        if [current.st_dev, current.st_ino] != binding["identity"]:
            raise ValueError("checkout changed during retained content verification")
        _require_published_payload(root, record_path, payload)
        _write_json_atomic(receipt, {**binding, "files": verified})
        _guard(root, run)
        preservation.require_restore_refs(root, record)
        branch = _git(checkout, "symbolic-ref", "HEAD").rstrip(b"\n")
        if branch != b"refs/heads/" + os.fsencode(record["branch"]):
            raise ValueError("checkout branch changed after preservation")

    error = remove_run_worktree(
        root, run, force=True, before_native=verify_current,
        before_spawn=lambda: preservation.confirm_restore_mapping(root, record_path, payload, record),
    )
    if error:
        raise ValueError(
            f"preserved at {row['record']}; removal refused: {error}"
        )
    # A legacy run can omit the branch. Keep the original state for the
    # pre-removal guard and use the proven branch once its checkout is gone.
    run["worktree_branch"] = record["branch"]
    released = release_run_worktree(root, run, _maintenance_lock=maintenance_lock)
    try:
        receipt.unlink(missing_ok=True)
    except OSError as exc:
        return {"record": row["record"], **released, "proof_retained": str(exc)}
    return {"record": row["record"], **released}


def _dead_remover(receipt: dict[str, Any]) -> None:
    pid = receipt.get("removal_pid")
    if os.name != "posix" or type(pid) is not int or pid <= 1 or "process_cleanup_warning" in receipt:
        raise ValueError("native removal has no supported, verifiable POSIX process witness")
    for inspect in (os.kill, os.killpg):
        try:
            inspect(pid, 0)
        except ProcessLookupError:
            continue
        except (OSError, OverflowError) as exc:
            raise ValueError("native remover or its process group cannot be verified dead") from exc
        raise ValueError("native remover or its process group is still alive")


def _failed_native_removal(receipt: dict[str, Any]) -> bool:
    return (
        (type(receipt.get("exit_code")) is int and receipt["exit_code"] != 0)
        or receipt.get("failure") in ("TimeoutExpired", "InterruptedError", "KeyboardInterrupt", "OSError", "ValueError")
    )


def _linked_checkout(root: Path, checkout: Path, branch: str, base: str) -> tuple[str, bytes, bytes, tuple[int, int]]:
    common = root / ".git"
    if not stat.S_ISDIR(require_local_metadata(common).st_mode):
        raise ValueError("native recovery requires direct local Git storage")
    listed = _git(root, "worktree", "list", "--porcelain", "-z")
    marker = b"worktree " + os.fsencode(checkout)
    matches = [entry.split(b"\0") for entry in listed.split(b"\0\0") if entry.split(b"\0", 1)[0] == marker]
    if matches != [[marker, b"HEAD " + base.encode(), b"branch refs/heads/" + os.fsencode(branch)]]:
        raise ValueError("checkout has no exact unlocked Git registration")
    pointer = read_local_regular_file(checkout / ".git", _RECEIPT_MAX_BYTES)
    match = re.fullmatch(rb"gitdir: ([^\r\n\x00]+)\r?\n?", pointer)
    if not match:
        raise ValueError("checkout .git pointer is unsupported")
    path = Path(os.fsdecode(match[1]))
    gitdir = path if path.is_absolute() else checkout / path
    gitdir = Path(os.path.abspath(gitdir))
    if gitdir.parent != common / "worktrees" or any(
        location.is_symlink() for location in (common, common / "worktrees", gitdir, gitdir / "gitdir")
    ):
        raise ValueError("checkout .git pointer belongs to foreign Git metadata")
    identity = require_local_metadata(gitdir)
    if not stat.S_ISDIR(identity.st_mode):
        raise ValueError("checkout Git administration is not a local directory")
    operations = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "rebase-apply", "rebase-merge",
                  "sequencer", "BISECT_START")
    if active := next((name for name in operations if os.path.lexists(gitdir / name)), None):
        raise ValueError(f"checkout has a paused Git operation ({active}); retain for inspection")
    reverse = read_local_regular_file(gitdir / "gitdir", _RECEIPT_MAX_BYTES)
    if reverse.rstrip(b"\r\n") != os.fsencode(checkout / ".git"):
        raise ValueError("Git registration pointer does not own this checkout")
    if read_local_regular_file(gitdir / "commondir", _RECEIPT_MAX_BYTES).rstrip(b"\r\n") != b"../..":
        raise ValueError("checkout administration points to foreign Git storage")
    if _git(checkout, "rev-parse", "--absolute-git-dir").strip() != os.fsencode(gitdir):
        raise ValueError("Git resolved a different checkout registration")
    if reason := _git_lock_barrier(checkout, common, branch):
        raise ValueError(reason)
    return str(gitdir), pointer, reverse, (identity.st_dev, identity.st_ino)


def _missing_worktree_admin(expected: Path) -> bool:
    if not stat.S_ISDIR(require_local_metadata(expected.parent.parent).st_mode):
        return False
    try:
        parent = require_local_metadata(expected.parent)
    except FileNotFoundError:
        return True
    if not stat.S_ISDIR(parent.st_mode):
        return False
    try:
        require_local_metadata(expected)
    except FileNotFoundError:
        return True
    return False


def _dangling_worktree_pointer(root: Path, path: Path, run_id: str) -> dict[str, Any] | None:
    marker = path / ".git"
    expected = root / ".git/worktrees" / run_id
    if not os.path.lexists(marker) or not _missing_worktree_admin(expected):
        return None
    info = require_local_metadata(marker)
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o111
            or not 0 < info.st_size <= _RECEIPT_MAX_BYTES):
        return None
    worktree_operation_timeout(bytes_count=info.st_size)
    contents = read_local_regular_file(marker, _RECEIPT_MAX_BYTES, expected=info)
    prefix = b"gitdir: " + os.fsencode(expected)
    if contents not in (prefix, prefix + b"\n", prefix + b"\r\n"):
        return None
    if not _missing_worktree_admin(expected):
        return None
    return {"sha256": hashlib.sha256(contents).hexdigest(), "inode": info.st_ino,
            "mode": info.st_mode, "mtime_ns": info.st_mtime_ns}


def _confirm_unregistered(root: Path, checkout: Path, branch: str, base: str) -> None:
    common = root / ".git"
    if not stat.S_ISDIR(require_local_metadata(common).st_mode):
        raise ValueError("unregistered recovery requires direct local Git storage")
    if _git(root, "rev-parse", "--absolute-git-dir").strip() != os.fsencode(common):
        raise ValueError("Git resolved a different repository")
    registrations = _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0")
    if (
        b"worktree " + os.fsencode(checkout) in registrations
        or b"branch refs/heads/" + os.fsencode(branch) in registrations
    ):
        raise ValueError("checkout path or branch still has a Git registration")
    if os.path.lexists(checkout / ".git") and _dangling_worktree_pointer(root, checkout, checkout.name) is None:
        raise ValueError("unregistered checkout has an unproved Git pointer")
    if reason := _git_lock_barrier(root, common, branch):
        raise ValueError(reason)
    if _git(root, "rev-parse", "--verify", "refs/heads/" + branch).strip() != base.encode():
        raise ValueError("unregistered checkout branch changed after preservation")


def _prove_ignored_finder_metadata(root: Path, record: dict[str, Any], keep: list[str]) -> None:
    leaf = Path(_FINDER_METADATA)
    declared = [preservation._safe_relative(value) for value in keep]
    if any(leaf.is_relative_to(path) or path.is_relative_to(leaf) for path in declared):
        raise ValueError("Finder metadata overlaps a declared keep_ignored path")
    if (
        _FINDER_METADATA in record.get("intent_to_add", [])
        or any(_git(root, "ls-tree", "-z", record[key], "--", _FINDER_METADATA)
               for key in ("base", "index_tree", "work_tree", "results_tree"))
    ):
        raise ValueError("Finder metadata is tracked or preserved as a result")
    ignore_entry = _git(root, "ls-tree", "-z", record["work_tree"], "--", ".gitignore")
    if not ignore_entry:
        ignore_entry = _git(root, "ls-tree", "-z", record["results_tree"], "--", ".gitignore")
    # Git reads ignore rules from the actual root .gitignore, never its index
    # version. Replay the captured working rule in isolation because Git has
    # already deleted the original checkout's .gitignore along with its index.
    with tempfile.TemporaryDirectory(prefix="ai-task-removal-ignore-") as temporary:
        probe = Path(temporary)
        git_dir = f"--git-dir={probe / '.git'}"
        work_tree = f"--work-tree={probe}"
        _git(probe, git_dir, work_tree, "init", "--quiet", "--template=")
        if ignore_entry:
            match = re.fullmatch(rb"100(?:644|755) blob ([0-9a-f]{40}|[0-9a-f]{64})\t\.gitignore\0", ignore_entry)
            if match is None:
                raise ValueError("cannot establish the original Git ignore rule")
            oid = match[1].decode()
            size = int(_git(root, "cat-file", "-s", oid))
            if size > _FINDER_MAX_BYTES:
                raise ValueError("original Git ignore rules exceed recovery bound")
            worktree_operation_timeout(bytes_count=size)
            rules = _git(root, "cat-file", "blob", oid)
            if len(rules) != size:
                raise ValueError("original Git ignore rule size changed")
            (probe / ".gitignore").write_bytes(rules)
        try:
            ignored = _git(probe, git_dir, work_tree, "-c", f"core.excludesFile={os.devnull}",
                           "check-ignore", "-z", "--no-index", "--stdin", data=os.fsencode(leaf) + b"\0")
        except ValueError as exc:
            raise ValueError("cannot establish that Finder metadata was ignored by Git") from exc
        if ignored != os.fsencode(leaf) + b"\0":
            raise ValueError("cannot establish that Finder metadata was ignored by Git")


def _unregistered_residue(
    root: Path, path: Path, creation: dict[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if problem := worktree_creation_identity_error(root, path, creation, registration_removed=True):
        raise ValueError(problem)
    metadata = None
    pointer = None
    with os.scandir(path) as entries:
        for entry in entries:
            worktree_operation_timeout(1)
            if entry.name == ".git":
                pointer = _dangling_worktree_pointer(root, path, creation["id"])
                if pointer is None:
                    raise ValueError("unregistered checkout has an unproved Git pointer")
                continue
            if entry.name != _FINDER_METADATA or metadata is not None:
                raise ValueError("unregistered checkout contains unknown paths")
            info = require_local_metadata(Path(entry.path))
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o111:
                raise ValueError("Finder metadata is not an ordinary local regular file")
            if info.st_size > _FINDER_MAX_BYTES:
                raise ValueError("Finder metadata exceeds recovery byte bound")
            worktree_operation_timeout(bytes_count=info.st_size)
            payload = read_local_regular_file(Path(entry.path), _FINDER_MAX_BYTES, expected=info)
            metadata = {
                "size": info.st_size, "sha256": hashlib.sha256(payload).hexdigest(),
                "inode": info.st_ino, "mode": info.st_mode, "mtime_ns": info.st_mtime_ns,
            }
    if problem := worktree_creation_identity_error(root, path, creation, registration_removed=True):
        raise ValueError(problem)
    return metadata, pointer


def _retire_unregistered_checkout(
    root: Path, checkout: Path, creation: dict[str, Any], record: dict[str, Any],
    recovery_path: Path, binding: dict[str, Any], recovered: dict[str, Any] | None,
    keep: list[str], admit: Callable[..., None], *, dry_run: bool,
) -> tuple[str, str, Callable[[], None] | None]:
    """Advance a read-only inspection or a journaled, non-recursive directory move."""
    evidence_dir = root / _REMOVAL_EVIDENCE
    if os.path.lexists(evidence_dir) and not stat.S_ISDIR(require_local_metadata(evidence_dir).st_mode):
        raise ValueError("native recovery evidence root is not a local directory")
    token = uuid.uuid4().hex if recovered is None else recovered.get("evidence_id")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token):
        raise ValueError("unregistered recovery has no exact evidence identity")
    evidence = evidence_dir / (binding["run_id"] + "-" + token)
    moved = os.path.lexists(evidence)
    # A missing source can be reconciled only when the exact moved directory
    # and its bounded snapshot still exist. Two paths indicate substitution.
    if moved == os.path.lexists(checkout) or (moved and recovered is None):
        raise ValueError("unregistered recovery needs one exact checkout or preserved evidence directory")
    if recovered is not None and recovered["phase"] == "removed" and not moved:
        raise ValueError("unregistered recovery evidence was replaced")
    admit(absent_ok=moved)
    snapshot = _unregistered_residue(root, evidence if moved else checkout, creation)
    metadata, pointer = snapshot
    if metadata is not None:
        _prove_ignored_finder_metadata(root, record, keep)
    journal = {
        **binding, "phase": "retiring", "contents_verified": True, "mode": "unregistered",
        "evidence_id": token, "metadata": metadata,
    }
    if pointer is not None:
        journal["dangling_pointer"] = pointer
    expected_journal = journal if recovered is None else {**journal, "phase": recovered["phase"]}
    if recovered is not None and recovered != expected_journal:
        raise ValueError("unregistered recovery receipt or remaining contents changed")
    relative = evidence.relative_to(root).as_posix() if moved or not dry_run else ""
    if dry_run:
        if moved:
            status = "already_recovered" if recovered["phase"] == "removed" else "reconciled_absence"
        else:
            status = "eligible"
        return status, relative, None
    if not moved:
        evidence_dir.mkdir(mode=0o700, exist_ok=True)
        if not stat.S_ISDIR(require_local_metadata(evidence_dir).st_mode):
            raise ValueError("native recovery evidence root is not a local directory")
        if recovered is None:
            _write_json_atomic(recovery_path, journal, create_only=True)
        try:
            with _state_lock(root, timeout_seconds=min(1, worktree_operation_timeout())):
                admit()
                if (
                    os.path.lexists(evidence)
                    or json.loads(read_local_regular_file(recovery_path, _RECEIPT_MAX_BYTES)) != expected_journal
                    or _unregistered_residue(root, checkout, creation) != snapshot
                ):
                    raise ValueError("unregistered recovery evidence or source changed before retirement")
                # Move the whole identified directory. A late unknown file
                # stays in evidence and withholds completion.
                os.rename(checkout, evidence)
        except StateLockTimeoutError as exc:
            raise ValueError("delivery state is busy; inspect this recovery again") from exc
    admit(absent_ok=True)
    if (
        os.path.lexists(checkout)
        or _unregistered_residue(root, evidence, creation) != snapshot
        or json.loads(read_local_regular_file(recovery_path, _RECEIPT_MAX_BYTES)) != expected_journal
    ):
        raise ValueError("unregistered recovery did not retain the exact original directory")
    terminal = {**journal, "phase": "removed"}
    if recovered is not None and recovered["phase"] == "removed":
        status = "already_recovered"
    else:
        _write_json_atomic(recovery_path, terminal)
        status = "reconciled_absence" if moved else "recovered"
    terminal_bytes = read_local_regular_file(recovery_path, _RECEIPT_MAX_BYTES)
    if json.loads(terminal_bytes) != terminal:
        raise ValueError("unregistered recovery receipt changed after retirement")

    def confirm_retirement() -> None:
        if (
            not stat.S_ISDIR(require_local_metadata(evidence_dir).st_mode)
            or _unregistered_residue(root, evidence, creation) != snapshot
            or read_local_regular_file(recovery_path, _RECEIPT_MAX_BYTES) != terminal_bytes
        ):
            raise ValueError("unregistered recovery receipt or quarantined directory changed before state release")

    return status, relative, confirm_retirement


def _recover_removal(
    root: Path, progress: dict[str, Any], run_id: str, report: dict[str, Any],
    *, config: dict[str, Any], max_entries: int, max_seconds: float,
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError("invalid removal recovery run identity")
    if os.name != "posix":
        raise ValueError("native removal recovery requires POSIX process groups")
    directory = root / ".ai-task/runs" / run_id
    original = f".ai-task/worktrees/{run_id}"
    checkout = root / original
    if any(path.is_symlink() for path in (directory, directory.parent, directory.parent.parent, checkout, checkout.parent)):
        raise ValueError("removal recovery requires exact local checkout and receipt paths")
    prior_path = directory / "worktree-removal.json"
    creation_path = directory / "worktree-creation.json"
    recovery_path = directory / "worktree-removal-recovery.json"
    followup_path = directory / "worktree-unregistered-recovery.json"
    prior_bytes = read_local_regular_file(prior_path, _RECEIPT_MAX_BYTES)
    prior = json.loads(prior_bytes)
    if (
        not isinstance(prior, dict) or type(prior.get("version")) is not int or prior["version"] != 1
        or prior.get("phase") != "needs_inspection" or prior.get("run_id") != run_id
        or prior.get("original") != original or prior.get("contents_verified") is not False
        or not _failed_native_removal(prior)
    ):
        raise ValueError("expected an exact failed native removal receipt")
    _dead_remover(prior)
    state = load_state(root)
    run = state["runs"].get(run_id)
    row = progress["runs"].get(run_id)
    if (
        not isinstance(run, dict) or run.get("id") != run_id or not isinstance(row, dict)
        or not isinstance(run.get("task_id"), str) or not run["task_id"]
    ):
        raise ValueError("native removal has no recorded checkout owner and preservation row")
    if reason := _reason(root, state, run):
        raise ValueError(reason)
    if row.get("phase") not in {"blocked", "finalized", "recovered"} or row.get("checkpoint") or row.get("original") != original or not re.fullmatch(
        r"[0-9a-f]{64}", str(row.get("record_sha256", "")),
    ):
        raise ValueError("native removal has no immutable restore record digest")
    creation_bytes = read_local_regular_file(creation_path, _RECEIPT_MAX_BYTES)
    creation = json.loads(creation_bytes)
    branch = run.get("worktree_branch")
    if (
        not isinstance(creation, dict) or type(creation.get("schema_version")) is not int or creation["schema_version"] != 1
        or creation.get("phase") != "ready" or creation.get("rollback") != "not_attempted"
        or creation.get("id") != run_id or creation.get("task_id") != run.get("task_id")
        or creation.get("worktree_path") != original or creation.get("worktree_branch") != branch
        or not isinstance(branch, str) or not branch.startswith(RUN_BRANCH_NAMESPACE)
    ):
        raise ValueError("creation receipt does not establish exact checkout ownership")
    binding = {
        "version": 1, "run_id": run_id, "original": original, "record": row.get("record"),
        "record_sha256": row["record_sha256"], "prior_sha256": hashlib.sha256(prior_bytes).hexdigest(),
        "creation_sha256": hashlib.sha256(creation_bytes).hexdigest(),
    }
    report["recovery"] = {"run_id": run_id, "old_process_joined": True, "record": binding["record"]}
    selected_keep = _keep_paths(config, run)

    def current_owner(current_state: dict[str, Any], *, absent_ok: bool = False) -> dict[str, Any]:
        current = current_state["runs"].get(run_id)
        if not isinstance(current, dict) or any(
            current.get(key) != run.get(key) for key in ("id", "task_id", "status", "pid", "worktree_branch")
        ) or current.get("worktree_path") not in ((None, original) if absent_ok else (original,)):
            raise ValueError("checkout ownership changed during explicit recovery")
        if reason := _reason(root, current_state, current):
            raise ValueError(reason)
        return current

    def confirm_absence() -> None:
        if os.path.lexists(checkout) or b"worktree " + os.fsencode(checkout) in _git(
            root, "worktree", "list", "--porcelain", "-z",
        ).split(b"\0"):
            raise ValueError("native recovery did not establish an absent checkout and Git registration")

    def finish(*, recheck: Callable[[dict[str, Any]], None] | None = None) -> None:
        confirm_absence()
        latest = load_state(root)
        current = current_owner(latest, absent_ok=True)
        if report["dry_run"]:
            return
        if current.get("worktree_path") == original:
            def still_owns(state: dict[str, Any]) -> bool:
                current_owner(state, absent_ok=True)
                if recheck is not None:
                    recheck(state)
                return True

            clear_run_ownership_field(current, "worktree_path")
            save_state(root, latest, if_current=still_owns)
        elif recheck is not None:
            recheck(latest)
        if row.get("phase") != "recovered":
            row.pop("reason", None)
            row.pop("reconciliation_blocked", None)
            row.update(phase="recovered", recovery_receipt=recovery_path.relative_to(root).as_posix())
            _write_json_atomic(root / _PROGRESS, progress)

    with bounded_worktree_operations(max_seconds, max_entries):
        record_path, record, confirm = _validated_record(root, run_id, binding["record"], maintenance_row=row)
        if record["branch"] != branch:
            raise ValueError("restore record branch does not match the exact checkout owner")
        keep = list(dict.fromkeys(record["keep_ignored"] + selected_keep))
        recovered = None
        recovered_bytes = None
        if os.path.lexists(recovery_path):
            recovered_bytes = read_local_regular_file(recovery_path, _RECEIPT_MAX_BYTES)
            recovered = json.loads(recovered_bytes)
            if (
                not isinstance(recovered, dict) or type(recovered.get("version")) is not int
                or any(recovered.get(key) != value for key, value in binding.items())
                or recovered.get("contents_verified") is not True
            ):
                raise ValueError("previous explicit native recovery needs inspection; no repeat removal")

        retry_path = recovery_path
        retry_receipt = None
        retry_bytes = None
        retirement_binding = binding
        marker = checkout / ".git"
        unregistered_residue = checkout.is_dir() and (
            not os.path.lexists(marker) or _dangling_worktree_pointer(root, checkout, run_id) is not None
        )
        followup_exists = os.path.lexists(followup_path)
        if followup_exists or (
            unregistered_residue and recovered is not None and recovered.get("mode") is None
            and recovered.get("phase") in {"removing", "needs_inspection"}
        ):
            if (
                recovered is None or recovered_bytes is None or recovered.get("mode") is not None
                or recovered.get("phase") not in {"removing", "needs_inspection"}
                or (recovered["phase"] == "needs_inspection" and not _failed_native_removal(recovered))
            ):
                raise ValueError("unregistered recovery has no exact registered retry receipt")
            _dead_remover(recovered)
            retry_receipt, retry_bytes = recovered, recovered_bytes
            retirement_binding = {**binding, "retry_sha256": hashlib.sha256(retry_bytes).hexdigest()}
            recovery_path, recovered = followup_path, None
            if followup_exists:
                recovered = json.loads(read_local_regular_file(recovery_path, _RECEIPT_MAX_BYTES))
                if (
                    not isinstance(recovered, dict) or recovered.get("mode") != "unregistered"
                    or type(recovered.get("version")) is not int or recovered.get("contents_verified") is not True
                    or any(recovered.get(key) != value for key, value in retirement_binding.items())
                ):
                    raise ValueError("unregistered recovery receipt does not bind its registered retry")

        def confirm_bound_evidence() -> None:
            confirm()
            if (
                read_local_regular_file(prior_path, _RECEIPT_MAX_BYTES) != prior_bytes
                or read_local_regular_file(creation_path, _RECEIPT_MAX_BYTES) != creation_bytes
                or hashlib.sha256(preservation.read_restore_payload(root, record_path)).hexdigest() != binding["record_sha256"]
            ):
                raise ValueError("checkout recovery evidence changed before retirement")
            _dead_remover(prior)
            if retry_receipt is not None:
                if read_local_regular_file(retry_path, _RECEIPT_MAX_BYTES) != retry_bytes:
                    raise ValueError("registered retry receipt changed before state release")
                _dead_remover(retry_receipt)
            preservation.require_restore_refs(root, record)

        def confirm_current_policy(current: dict[str, Any]) -> None:
            from ai_task.policy import read_policy

            latest_config = read_policy(root).get("cleanup", {})
            if (
                latest_config.get("maintain_terminal_worktrees", True) is not True
                or latest_config.get("remove_worktree_on_complete", True) is not True
                or set(_keep_paths(latest_config, current)) != set(selected_keep)
            ):
                raise ValueError("checkout retention policy changed before native recovery")

        unregistered = (
            retry_receipt is not None
            or (recovered is not None and recovered.get("mode") == "unregistered")
            or (recovered is None and unregistered_residue)
        )
        if unregistered:
            if recovered is not None and recovered.get("phase") not in {"retiring", "removed"}:
                raise ValueError("previous unregistered recovery needs inspection")
            if creation.get("stable_directory_identity") is not None or any(
                key in prior for key in ("observed_directory_identity", "creation_receipt_sha256")
            ):
                observed = prior.get("observed_directory_identity")
                original_identity = creation.get("directory_identity")
                if (
                    prior.get("creation_receipt_sha256") != binding["creation_sha256"]
                    or not isinstance(observed, list) or len(observed) != 2
                    or any(type(part) is not int for part in observed)
                    or not isinstance(original_identity, list) or len(original_identity) != 2
                    or original_identity[1] != observed[1]
                    or (creation.get("stable_directory_identity") is None and original_identity != observed)
                ):
                    raise ValueError("native removal receipt does not bind the checkout creation identity")

            def confirm_unregistered_owner(latest: dict[str, Any], *, absent_ok: bool = False) -> None:
                current = current_owner(latest, absent_ok=absent_ok)
                if any(
                    owner_id != run_id and isinstance(owner, dict)
                    and (owner.get("worktree_path") == original or owner.get("worktree_branch") == branch)
                    for owner_id, owner in latest["runs"].items()
                ):
                    raise ValueError("another run claims the checkout path or branch")
                if not report["dry_run"]:
                    confirm_current_policy(current)
                _confirm_unregistered(root, checkout, branch, record["base"])

            def admit_unregistered(*, absent_ok: bool = False) -> None:
                confirm_bound_evidence()
                confirm_unregistered_owner(load_state(root), absent_ok=absent_ok)

            def confirm_release(latest: dict[str, Any]) -> None:
                if os.path.lexists(checkout):
                    raise ValueError("unregistered checkout path reappeared before state release")
                confirm_unregistered_owner(latest, absent_ok=True)
                confirm_bound_evidence()
                confirm_retirement()

            status, evidence, confirm_retirement = _retire_unregistered_checkout(
                root, checkout, creation, record, recovery_path, retirement_binding, recovered,
                keep, admit_unregistered, dry_run=report["dry_run"],
            )
            if status != "eligible":
                finish(recheck=confirm_release if confirm_retirement is not None else None)
            report["recovery"].update(status=status, git_registered=False)
            if evidence:
                report["recovery"]["evidence"] = evidence
            if status == "recovered":
                report["removed"].append({"run_id": run_id, "record": binding["record"], "branch_kept": branch})
            return report

        if recovered is not None:
            if recovered.get("mode") is not None or recovered.get("phase") not in {"removing", "needs_inspection", "removed"}:
                raise ValueError("previous explicit native recovery needs inspection; no repeat removal")
            _dead_remover(recovered)
            phase = recovered["phase"]
            if phase != "removed":
                confirm_absence()
                if not report["dry_run"]:
                    recovered.update(phase="removed", reconciled_from_phase=phase)
                    _write_json_atomic(recovery_path, recovered)
            finish()
            report["recovery"]["status"] = "already_recovered" if phase == "removed" else "reconciled_absence"
            return report
        if row.get("phase") == "recovered" or run.get("worktree_path") != original or not checkout.is_dir():
            raise ValueError("native recovery requires the original existing checkout")

        def check_creation_identity() -> None:
            if identity_problem := worktree_creation_identity_error(root, checkout, creation):
                raise ValueError(f"checkout identity changed: {identity_problem}")

        if not (checkout / ".git").is_file() or (checkout / ".git").is_symlink():
            raise ValueError("missing or unsupported checkout .git pointer; retain for inspection")
        registration = _linked_checkout(root, checkout, branch, record["base"])
        check_creation_identity()
        require_local_worktree(root, checkout, deadline=time.monotonic() + worktree_operation_timeout(), preserve=True)

        def verify_admission(*, prepared: bool = False) -> None:
            confirm_bound_evidence()
            check_creation_identity()
            if (
                (not prepared and os.path.lexists(recovery_path))
                or _linked_checkout(root, checkout, branch, record["base"]) != registration
            ):
                raise ValueError("checkout recovery evidence changed before native removal")

        contents, recheck_index_and_paths = verify_preserved_checkout(
            checkout, record, allow_missing_files=True, before_final_check=verify_admission,
            keep_ignored=keep,
        )
        current_owner(load_state(root))
        report["recovery"].update(status="eligible", git_registered=True, **contents)
        if report["dry_run"]:
            return report

        def before_spawn() -> None:
            verify_admission(prepared=True)
            confirm_current_policy(current_owner(load_state(root)))
            check_creation_identity()
            recheck_index_and_paths()

        journal = {**binding, "phase": "removing", "contents_verified": True, **contents}
        error = _run_worktree_removal(
            root, checkout, recovery_path, journal, force=True, operation="recover-removal", before_spawn=before_spawn,
        )
        if error:
            raise ValueError(error)
        _dead_remover(journal)
        finish()
        report["recovery"]["status"] = "recovered"
        report["removed"].append({"run_id": run_id, "record": binding["record"], "branch_kept": branch})
        return report


def _keep_paths(config: dict[str, Any], run: dict[str, Any]) -> list[str]:
    keep = config.get("keep_ignored", [])
    run_keep = run.get("keep_ignored", [])
    if not isinstance(keep, list) or not all(isinstance(value, str) for value in keep):
        raise ValueError("cleanup.keep_ignored must be a list of required result paths")
    if not isinstance(run_keep, list) or not all(isinstance(value, str) for value in run_keep):
        raise ValueError("run keep_ignored must be a list")
    return list(dict.fromkeys(keep + run_keep))


def maintain_worktrees(root: Path, policy: dict[str, Any], **kwargs) -> dict[str, Any]:
    """Serialize maintenance without holding the delivery state lock."""
    require_legacy(root)
    dry_recovery = kwargs.get("recover_removal") is not None and kwargs.get("dry_run")
    try:
        with worktree_maintenance_lock(root, read_only=bool(dry_recovery)) as lease:
            return _maintain_worktrees(root, policy, maintenance_lock=lease, **kwargs)
    except WorktreeMaintenanceBusy as exc:
        return {"removed": [], "reconciled": [], "retained": [{"reason": str(exc)}], "continuation": None}


def _maintain_worktrees(
    root: Path, policy: dict[str, Any], *, maintenance_lock: WorktreeMaintenanceLease, max_runs: int = 1,
    max_entries: int = 10000, max_seconds: float = 10,
    dry_run: bool = False, retry_run: str | None = None, run_id: str | None = None,
    resume_progress: bool = False, retire_reviewed: bool = False,
    recover_removal: str | None = None,
    before_remove: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """A bounded pass; immutable evidence outlives checkout and run pruning."""
    if (
        not 1 <= max_runs <= 100 or not 1 <= max_entries <= 100000
        or not math.isfinite(max_seconds) or not 0 < max_seconds <= 30
    ):
        raise ValueError("maintenance bounds: 1..100 runs, 1..100000 entries, 0..30 seconds")
    report: dict[str, Any] = {
        "removed": [], "reconciled": [], "retained": [], "dry_run": dry_run,
        "freed": {"bytes": 0, "known": False}, "scanned": 0,
        "skipped": [], "skipped_count": 0, "resumed": [],
        "checkpoint_retired": [],
    }
    config = policy.get("cleanup", {})
    if config.get("maintain_terminal_worktrees", True) is not True or config.get("remove_worktree_on_complete", True) is not True:
        report["retained"].append({"reason": "worktree maintenance disabled by project policy"})
        return report
    progress_path = root / _PROGRESS
    progress = load_worktree_progress(root)
    if recover_removal is not None:
        if run_id is not None or retry_run is not None:
            raise ValueError("--recover-removal selects an exact owner independently of other selectors")
        return _recover_removal(
            root, progress, recover_removal, report, config=config, max_entries=max_entries, max_seconds=max_seconds,
        )
    state = load_state(root)
    for key, row in progress["runs"].items():
        run = state["runs"].get(key)
        if run is not None and _legacy_validation_bound(row):
            # Older passes flattened validation timeouts into inspection barriers.
            row["phase"] = "finalizing" if run.get("worktree_path") else "removed"
            row.pop("checkpoint_retirement_blocked")
    checkout_candidates = {
        key for key, run in state.get("runs", {}).items() if run.get("worktree_path")
    }
    checkpoint_candidates = {
        key for key, row in progress["runs"].items()
        if key in state.get("runs", {}) and row.get("checkpoint")
    }
    all_candidates = sorted(
        checkout_candidates | checkpoint_candidates,
        key=lambda key: (key <= progress.get("cursor", ""), key),
    )
    candidate_set = set(all_candidates)
    phase_rank = {
        "finalizing": 0,
        "finalized": 1,
        "capturing": 2,
        "attempting": 3,
        "retry": 4,
        "queued": 5,
    }
    priority = sorted(
        (
            key for key, row in progress["runs"].items()
            if key in candidate_set and row.get("phase") in phase_rank
        ),
        key=lambda key: (phase_rank[progress["runs"][key]["phase"]], key),
    )
    if run_id is not None:
        leading = priority if resume_progress else []
        candidates = leading + (
            [run_id] if run_id in candidate_set and run_id not in leading else []
        )
        if resume_progress:
            leading_set = set(candidates)
            candidates.extend(key for key in all_candidates if key not in leading_set)
    else:
        prioritized = set(priority)
        candidates = priority + [key for key in all_candidates if key not in prioritized]
    rotate_yielded = retry_run is None and (run_id is None or resume_progress)
    yielded = progress.get("yielded_run")
    if rotate_yielded and yielded in candidates:
        following = candidates.index(yielded) + 1
        candidates = candidates[following:] + candidates[:following]
    if retry_run:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", retry_run):
            raise ValueError("invalid retry run identity")
        if retry_run not in candidate_set and not os.path.lexists(
            root / ".ai-task/runs" / retry_run / "worktree-creation.json"
        ):
            raise ValueError("retry requires a run with recorded checkout or checkpoint ownership")
        candidates = [retry_run]
        if not dry_run:
            previous = progress["runs"].get(retry_run, {})
            if previous.get("released_capture_blocked") or previous.get("reconciliation_blocked"):
                pass  # The selected owner must reach reconciliation before it can clear this refusal.
            elif previous.get("phase") == "checkpoint_blocked":
                previous["phase"] = "finalizing"
                previous.pop("checkpoint_retirement_blocked", None)
            elif (
                previous.get("phase") in {"attempting", "blocked"}
                and state["runs"].get(retry_run, {}).get("worktree_path")
                and not os.path.lexists(root / ".ai-task/runs" / retry_run / "worktree-removal.json")
            ):
                if previous.get("record") and not previous.get("checkpoint"):
                    previous["phase"] = "finalized"
                elif previous.get("record") and previous.get("checkpoint"):
                    previous["phase"] = "finalizing"
                elif isinstance(previous.get("checkpoint"), str) and capture_publication_exists(
                    root, previous["checkpoint"],
                ):
                    previous["phase"] = "capturing"
                else:
                    previous["phase"] = "retry"
                if previous.get("phase") == "retry" and previous.get("checkpoint"):
                    previous.setdefault("superseded", []).append(previous.pop("checkpoint"))
    deadline = time.monotonic() + max_seconds
    actions = 0
    first_yield = None
    general_candidates = checkout_candidates - set(priority)
    # The main loop below reuses the name `run_id`; keep the caller's
    # selection for the receipt-only pass after it.
    direct_selection = run_id if run_id is not None else retry_run
    budget_entries = (
        max(max_entries, 100)
        if direct_selection is not None and direct_selection not in state["runs"]
        else max_entries
    )

    def skipped(run_key: str, reason: str) -> None:
        report["skipped_count"] += 1
        if len(report["skipped"]) < 20:
            report["skipped"].append({"run_id": run_key, "reason": reason})

    with bounded_worktree_operations(max_seconds, budget_entries) as budget:
        for run_id in candidates[:max_entries]:
            if time.monotonic() >= deadline:
                break
            report["scanned"] += 1
            if run_id in general_candidates:
                progress["cursor"] = run_id
            run = state["runs"].get(run_id)
            if run is None:
                continue
            row = progress["runs"].get(run_id, {})
            if (retire_reviewed and not dry_run and run.get("status") == "needs_review"
                and run.get("verdict") in {"split", "escalate"} and run.get("worktree_path")):
                try:
                    _retire_review_attempt(root, run_id, run["verdict"])
                except (ValueError, TypeError, OSError, StateLockTimeoutError) as exc:
                    report["retained"].append({"run_id": run_id, "reason": str(exc)})
                    skipped(run_id, str(exc))
                    continue
                state = load_state(root)
                run = state["runs"][run_id]
            reason = _reason(root, state, run)
            if reason:
                report["retained"].append({"run_id": run_id, "reason": reason})
                skipped(run_id, reason)
                continue
            worktree_path = run.get("worktree_path")
            checkout_present = bool(
                worktree_path and row.get("phase") in {"attempting", "blocked"}
                and (root / str(worktree_path)).exists()
            )
            retry_reconciliation = (
                not dry_run and retry_run == run_id and (
                    (not worktree_path and row.get("released_capture_blocked") and row.get("checkpoint"))
                    or (worktree_path and not checkout_present and row.get("reconciliation_blocked"))
                )
            )
            reason = None if retry_reconciliation else worktree_inspection_reason(row, checkout_present=checkout_present)
            if reason:
                retained = {"run_id": run_id, "reason": reason}
                if row.get("checkpoint") and (row.get("phase") == "checkpoint_blocked" or row.get("released_capture_blocked")):
                    retained["path"] = f".ai-task/cleanup/captures/{row['checkpoint']}"
                if not dry_run and row.get("phase") == "attempting" and checkout_present:
                    row.update(phase="blocked", reason=reason)
                    progress["runs"][run_id] = row
                report["retained"].append(retained)
                skipped(run_id, reason)
                continue
            if not run.get("worktree_path") and row.get("phase") not in {"finalizing", "removed", "checkpoint_blocked"}:
                if actions >= max_runs:
                    report.setdefault("pending", []).append({"run_id": run_id, "reason": "capture reconciliation queued"})
                    break
                actions += 1
                try:
                    _reconcile_released_capture(root, run, row, progress, dry_run=dry_run)
                    if dry_run:
                        report.setdefault("candidates", []).append(run_id)
                    else:
                        row.pop("checkpoint")
                        row.pop("reason", None)
                        row.pop("released_capture_blocked", None)
                        row.update(phase="removed", checkpoint_retired_at=now())
                        _write_json_atomic(progress_path, progress)
                        report["checkpoint_retired"].append(run_id)
                except (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired):
                    report.setdefault("pending", []).append({"run_id": run_id, "reason": "capture proof reached maintenance bound; retry with a larger allowance"})
                except StateLockTimeoutError:
                    report.setdefault("pending", []).append({"run_id": run_id, "reason": "run state is busy; retry capture reconciliation"})
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    reason = f"released checkpoint retained: {exc}"
                    if not dry_run:
                        row.update(released_capture_blocked=True, reason=reason)
                        _write_json_atomic(progress_path, progress)
                    report["retained"].append({"run_id": run_id, "reason": reason})
                    skipped(run_id, reason)
                continue
            if actions >= max_runs:
                reason = "maintenance action quota reached; resumes on the next pass"
                if not dry_run:
                    row = {**row, "reason": reason}
                    if run.get("worktree_path"):
                        row["original"] = run["worktree_path"]
                    if row.get("phase") not in phase_rank:
                        row["phase"] = "queued"
                    progress["runs"][run_id] = row
                report.setdefault("pending", []).append({"run_id": run_id, "reason": reason})
                break
            try:
                if dry_run:
                    if run.get("worktree_path"):
                        _guard(root, run)
                    actions += 1
                    report.setdefault("candidates", []).append(run_id)
                    continue
                resumed_finalization = (
                    row.get("phase") in {"finalizing", "removed"} and bool(row.get("checkpoint"))
                )
                verified_restore = None
                if resumed_finalization:
                    actions += 1
                    report["resumed"].append(run_id)
                    original_phase = row["phase"]
                    verified_restore = _retire_checkpoint(root, progress, run, row, report["retained"])
                    row["phase"] = "removed" if original_phase == "removed" else "finalized"
                    progress["runs"][run_id] = row
                    _write_json_atomic(progress_path, progress)
                    report["checkpoint_retired"].append(run_id)
                    if original_phase == "removed" or not run.get("worktree_path"):
                        continue
                if row.get("phase") == "finalized":
                    # Validation and release of this checkpoint are work on the
                    # same owner. Time, entry and byte limits still apply.
                    if not resumed_finalization:
                        actions += 1
                    if run_id not in report["resumed"]:
                        report["resumed"].append(run_id)
                    path = root / str(run.get("worktree_path", ""))
                    if path.exists() or path.is_symlink():
                        result = _remove_finalized(root, run, row, verified_restore, maintenance_lock=maintenance_lock)
                        row.pop("reason", None)
                        row.update(
                            phase="removed", branch_kept=result["branch_kept"]
                        )
                        save_state(root, state)
                        report["removed"].append({
                            "run_id": run_id,
                            "record": result["record"],
                            "branch_kept": result["branch_kept"],
                            "branch_deleted": result["branch_deleted"],
                        })
                        if result.get("proof_retained"):
                            report["retained"].append({
                                "run_id": run_id,
                                "reason": f"retained content proof cleanup refused: {result['proof_retained']}",
                            })
                        continue
                    if _reconcile_removed(root, run, row, maintenance_lock):
                        report["reconciled"].append(run_id)
                        save_state(root, state)
                        continue
                if row.get("phase") in {"attempting", "blocked"}:
                    actions += 1
                    report["resumed"].append(run_id)
                    try:
                        reconciled = not dry_run and _reconcile_removed(root, run, row, maintenance_lock)
                    except PublishedRestoreBound:
                        raise
                    except (ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError):
                        # A failed restore/registration check needs inspection.
                        # Do not repeat Git validation on each ordinary wave.
                        row["reconciliation_blocked"] = True
                        raise
                    if reconciled:
                        report["reconciled"].append(run_id)
                        save_state(root, state)
                        continue
                    report["retained"].append({"run_id": run_id, "reason": row.get("reason", "interrupted maintenance; inspect explicitly before --retry-run")})
                    continue
                actions += 1
                if row.get("phase") in phase_rank:
                    report["resumed"].append(run_id)
                _guard(root, run)
                keep = _keep_paths(config, run)
                # Persist before capture so SIGKILL cannot cause repeated snapshots.
                if row.get("phase") != "capturing":
                    row = {"started_at": now(), "original": run["worktree_path"], "checkpoint": uuid.uuid4().hex,
                           "superseded": row.get("superseded", []),
                           "interrupted_captures": row.get("interrupted_captures", {})}
                _interrupted_captures(row).pop(row["checkpoint"], None)
                row["phase"] = "attempting"
                progress["runs"][run_id] = row
                _write_json_atomic(progress_path, progress)

                def verify_lifecycle(record_path: Path, attempt=run, outcome=row) -> None:
                    if before_remove is not None:
                        with external_worktree_verification():
                            before_remove(record_path)
                    _guard(root, attempt)
                    # Preservation published one immutable record immediately
                    # before this callback. Persist its exact restore mapping.
                    outcome["record"] = record_path.relative_to(root).as_posix()
                    _write_json_atomic(progress_path, progress)

                def finalize_checkpoint(
                    record_path: Path, checkpoint: str, payload: bytes, captured_files: dict[str, list[int]],
                    attempt=run, outcome=row,
                ) -> dict[str, Any]:
                    _require_published_payload(root, record_path, payload)
                    outcome.update(
                        phase="finalizing",
                        record=record_path.relative_to(root).as_posix(),
                        record_sha256=hashlib.sha256(payload).hexdigest(),
                        checkpoint=checkpoint,
                    )
                    progress["runs"][attempt["id"]] = outcome
                    _write_json_atomic(progress_path, progress)
                    proof = root / ".ai-task/runs" / attempt["id"] / "worktree-verified.json"
                    if not os.path.lexists(proof):
                        binding = _retained_proof_binding(root / attempt["worktree_path"], attempt["worktree_path"], payload)
                        cached = {**binding, "files": captured_files}
                        if len(json.dumps(cached).encode()) < 15 * 1024 * 1024:
                            _write_json_atomic(proof, cached)
                    restored = _retire_checkpoint(root, progress, attempt, outcome, report["retained"])
                    outcome["phase"] = "finalized"
                    _write_json_atomic(progress_path, progress)
                    report["checkpoint_retired"].append(attempt["id"])
                    return _remove_finalized(root, attempt, outcome, restored, maintenance_lock=maintenance_lock)

                result = preserve_run_worktree(
                    root,
                    run,
                    keep,
                    before_remove=verify_lifecycle,
                    after_publish=finalize_checkpoint,
                    checkpoint=row["checkpoint"],
                    _interrupted=row["interrupted_captures"],
                    _maintenance_lock=maintenance_lock,
                )
                row.pop("reason", None)
                row.update(phase="removed", record=result["record"], branch_kept=result["branch_kept"])
                save_state(root, state)
                report["removed"].append({"run_id": run_id, "record": result["record"], "branch_kept": result["branch_kept"], "branch_deleted": result["branch_deleted"]})
            except (ValueError, OSError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                receipt = root / ".ai-task/runs" / run_id / "worktree-removal.json"
                budget_reached = isinstance(
                    exc, (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired),
                )
                phase = row.get("phase")
                if isinstance(exc, PublishedRestoreBound):
                    row["reason"] = str(exc) + "; resumes on the next pass"
                    progress["runs"][run_id] = row
                    if rotate_yielded and first_yield is None:
                        first_yield = progress["yielded_run"] = run_id
                    report.setdefault("pending", []).append({"run_id": run_id, "reason": row["reason"]})
                    continue
                if phase in {"finalizing", "removed", "finalized"} and budget_reached and not os.path.lexists(receipt):
                    row["reason"] = "preservation finalization bound reached; resumes on the next pass"
                    if phase == "finalized" and str(exc) == "worktree maintenance entry bound reached":
                        row["reason"] += "; a large checkout may need cleanup --maintain --run-id with higher --max-entries"
                    progress["runs"][run_id] = row
                    if rotate_yielded and first_yield is None:
                        first_yield = progress["yielded_run"] = run_id
                    report.setdefault("pending", []).append({"run_id": run_id, "reason": row["reason"]})
                    continue
                if phase in {"finalizing", "removed"} and row.get("checkpoint"):
                    row.update(phase="checkpoint_blocked", checkpoint_retirement_blocked=True, reason=str(exc))
                    progress["runs"][run_id] = row
                    report["retained"].append({
                        "run_id": run_id,
                        "path": f".ai-task/cleanup/captures/{row.get('checkpoint', '')}",
                        "reason": str(exc),
                    })
                    continue
                # Native removal always gets an inspection barrier, even on timeout.
                if phase != "finalized" and (
                    budget_reached or (time.monotonic() >= deadline and "deadline" in str(exc))
                ) and not os.path.lexists(receipt):
                    row.update(phase="capturing", reason="capture bound reached; resumes on the next pass")
                    row.setdefault("checkpoint", uuid.uuid4().hex)
                    progress["runs"][run_id] = row
                    if rotate_yielded and first_yield is None:
                        first_yield = progress["yielded_run"] = run_id
                    report.setdefault("pending", []).append({"run_id": run_id, "reason": row["reason"]})
                    continue
                row.update(phase="blocked", reason=str(exc))
                progress["runs"][run_id] = row
                report["retained"].append({"run_id": run_id, "reason": str(exc)})
            finally:
                if not dry_run:
                    _write_json_atomic(progress_path, progress)
        # reconcile ready receipts whose run row never appeared.
        # A refusal or interruption between preparation and the durable
        # publish leaves an owned checkout with producer evidence and no run
        # row; the barrier chain in _receipt_only_barrier replaces the run-row
        # guards, and preservation keeps any unique content before release.
        # Review rework: the scan is windowed by a persisted cursor so an
        # earlier directory cannot hide a receipt pass after pass, an explicit
        # --run-id/--retry-run selection bypasses the cursor, and the whole
        # proof chain is re-established immediately before destructive removal
        # (a lock that appears after the snapshot keeps the checkout).
        report["receipt_only_scanned"] = 0
        report["receipt_entries_examined"] = 0
        run_scanned = report["scanned"]
        receipt_cursor = "" if direct_selection is not None else str(
            progress.get("receipts_cursor", "")
        )
        stopped_early = None
        if direct_selection is not None:
            traversal = [] if direct_selection in state["runs"] else [direct_selection]
        else:
            try:
                traversal = _receipt_window(root, state["runs"], receipt_cursor, max_entries)
            except (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired):
                traversal = []
                stopped_early = "receipt inventory reached its maintenance bound"
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                traversal = []
                stopped_early = f"cannot inspect receipt-owned checkout candidates: {exc}"
                report["retained"].append({"reason": stopped_early})
        examined = 0
        last_examined = receipt_cursor
        for rid in traversal:
            if examined >= max_entries:
                stopped_early = "entry limit reached"
                break
            if time.monotonic() >= deadline:
                stopped_early = "deadline reached"
                break
            examined += 1
            report["receipt_entries_examined"] = examined
            try:
                pseudo, barrier = _receipt_only_barrier(root, state, rid)
            except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
                pseudo, barrier = None, f"receipt inspection failed: {exc}"
            if pseudo is None and barrier is None:
                last_examined = rid
                continue  # not a receipt-only candidate: run row, or no receipt
            report["scanned"] += 1
            report["receipt_only_scanned"] += 1
            if pseudo is None:
                last_examined = rid
                report["retained"].append({"run_id": rid, "reason": barrier})
                skipped(rid, barrier)
                continue
            if dry_run:
                last_examined = rid
                report.setdefault("candidates", []).append(rid)
                continue
            if actions >= max_runs:
                report.setdefault("pending", []).append({
                    "run_id": rid,
                    "reason": "maintenance action quota reached; resumes on the next pass",
                })
                stopped_early = "action quota reached"
                break
            actions += 1
            last_examined = rid
            try:
                keep = _keep_paths(config, pseudo)
                result = preserve_run_worktree(
                    root,
                    pseudo,
                    keep,
                    receipt_owned=True,
                    before_remove=lambda _record, original=pseudo: _receipt_recheck(root, original),
                    _maintenance_lock=maintenance_lock,
                )
            except (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired) as exc:
                # A ready creation receipt can retry pre-publication assessment.
                # A published record or a native removal journal needs inspection.
                if ((not isinstance(exc, preservation.ReceiptAssessmentBound) and os.path.lexists(root / ".ai-task/preserved" / rid))
                    or os.path.lexists(root / ".ai-task/runs" / rid / "worktree-removal.json")):
                    report["retained"].append({"run_id": rid, "reason": str(exc)})
                else:
                    report.setdefault("pending", []).append({"run_id": rid, "reason": "prepared checkout assessment reached its bound"})
                continue
            except (ValueError, OSError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
                report["retained"].append({"run_id": rid, "reason": str(exc)})
                skipped(rid, str(exc))
                continue
            report["removed"].append({
                "run_id": rid,
                "owner": "creation_receipt",
                "record": result["record"],
                "branch_kept": result["branch_kept"],
                "branch_deleted": result["branch_deleted"],
            })
        if direct_selection is None:
            new_cursor = last_examined if stopped_early else ""
            if not dry_run:
                progress["receipts_cursor"] = new_cursor
            report["receipt_scan_continuation"] = {
                "cursor": new_cursor,
                "examined": examined,
                "bounded": stopped_early is not None,
                "stopped_early": stopped_early,
                "limit": max_entries,
            }
        else:
            report["receipt_scan_continuation"] = {
                "cursor": None,
                "examined": examined,
                "bounded": stopped_early is not None,
                "stopped_early": stopped_early,
                "limit": max_entries,
                "selection": direct_selection,
            }
    report["committed_proof_batches"] = budget.get("committed_batches", 0)
    report["continuation"] = progress["cursor"]
    report["scan_continuation"] = {
        "cursor": progress["cursor"],
        "bounded": len(candidates) > run_scanned or report["receipt_scan_continuation"]["bounded"],
        "limit": max_entries,
    }
    report["retained_count"] = len(report["retained"])
    report["retained"] = report["retained"][:100]
    if not dry_run:
        if rotate_yielded and actions and first_yield is None:
            progress.pop("yielded_run", None)
        progress["outcome"] = report
        _write_json_atomic(progress_path, progress)
    return report
