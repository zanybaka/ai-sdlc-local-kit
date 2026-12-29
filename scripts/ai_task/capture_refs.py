"""Bounded inspection and explicit resolution of ownerless capture refs."""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ai_task import state as state_io
from ai_task._shared import now
from ai_task.capture_ref_transaction import (
    _checked_capture_state,
    abandoned_capture_locks,
    capture_pin_name,
    capture_pin_value,
    capture_publication_exists,
    capture_ref_values,
    clear_abandoned_capture_locks,
    delete_capture_refs,
    finish_capture_publication,
    guarded_ref_update,
    mark_capture_transaction_recovered,
    pin_capture_trees,
    publish_capture_ref,
    read_capture_transaction,
    require_capture_pin,
    require_inactive_transaction_hook,
)
from ai_task.capture_ref_transaction import (
    exact_ref_exists as _ref_exists,
)
from ai_task.local_storage import (
    decode_evidence,
    read_local_regular_file,
    require_local_git,
    require_local_metadata,
)
from ai_task.preservation import RESTORE_RECORD_MAX_BYTES, _git, _identity, _validate
from ai_task.project_mode import (
    LifecycleError,
    require_legacy_mode,
    validate_state_payload,
)
from ai_task.restore_objects import PublishedRestoreBound
from ai_task.runs import (
    WORKTREE_PASS_BYTES,
    bounded_worktree_operations,
    worktree_operation_timeout,
)
from ai_task.state import _state_lock, _write_json_atomic
from ai_task.state_files import require_safe_state_ownership
from ai_task.worktree_capture import validate_pending_publication
from ai_task.worktree_maintenance import (
    ValidatedRestore,
    _capture_transaction_binding,
    _guard,
    _reason,
    _validated_record,
)

_REF = re.compile(r"refs/ai-task/capture/([0-9a-f]{32})/[0-9]+")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PROGRESS = ".ai-task/cleanup/worktree-maintenance.json"
_STATE = ".ai-task/state.json"


def _path(root: Path, relative: str) -> Path:
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("inspection paths must be repository-relative")
    path = root / candidate
    for component in [*reversed(candidate.parents), candidate]:
        parent = root / component
        if os.path.lexists(parent):
            info = require_local_metadata(parent)
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("symlink barrier in capture metadata")
    return path


def _json(
    root: Path, relative: str, default: dict | None = None, *,
    limit: int = 4 * 1024 * 1024, max_entries: int = 10000,
) -> dict:
    path = _path(root, relative)
    try:
        info = require_local_metadata(path)
    except FileNotFoundError:
        if default is None:
            raise ValueError("required capture evidence is missing") from None
        return default
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit or (relative == _STATE and info.st_nlink != 1):
        raise ValueError("unsupported or oversized capture evidence")
    # The single bounded state snapshot has its own allowance. Charging it
    # against every resumed Git pass can permanently starve one large blob.
    worktree_operation_timeout(1, 0 if relative == _STATE else info.st_size, capture_metadata=True)
    raw = read_local_regular_file(path, limit, expected=info)
    worktree_operation_timeout()
    value = decode_evidence(raw, max_entries=max_entries, check_time=worktree_operation_timeout)
    worktree_operation_timeout()
    return value


def _owner_id(value: Any) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value))


def _valid_run(owner: str, run: Any) -> bool:
    return (
        _owner_id(owner) and isinstance(run, dict) and run.get("id") == owner
        and isinstance(run.get("status"), str) and bool(run["status"])
        and ("task_id" not in run or _owner_id(run["task_id"]))
        and (run.get("pid") is None or (type(run["pid"]) is int and 0 < run["pid"] < 2**31))
        and all(isinstance(run.get(key, False), bool)
                for key in ("pinned", "protected", "pending_acceptance", "keep_worktree"))
    )


class _CaptureState:
    """Share one charged canonical read across all checkpoints in this operation."""

    def __init__(self, root: Path, max_entries: int):
        self.root = root
        self.identity = _identity(_path(root, _STATE))
        self.value = _json(root, _STATE, limit=WORKTREE_PASS_BYTES, max_entries=max_entries)
        try:
            validate_state_payload(self.value)
        except LifecycleError as exc:
            raise ValueError("invalid capture state") from exc
        runs = self.value["runs"]
        queue = self.value.get("review_queue")
        leases = self.value.get("leases")
        if (
            "schema_version" not in self.value or queue is None or leases is None
            or len(runs) + len(queue) + len(leases) > max_entries
            or any(not _valid_run(owner, run) for owner, run in runs.items())
            or any(not _owner_id(owner) for owner in queue)
            or any(not _owner_id(task) or not isinstance(lease, dict) or not _owner_id(lease.get("run_id"))
                   or (lease["run_id"] in runs and runs[lease["run_id"]].get("task_id") != task)
                   for task, lease in leases.items())
        ):
            raise ValueError("unknown or oversized capture ownership schema")
        self.confirm()

    def confirm(self) -> None:
        worktree_operation_timeout()
        if self.identity is None or _identity(_path(self.root, _STATE)) != self.identity:
            raise ValueError("canonical state changed during capture inspection")

    def check_ownership(self, action: str) -> None:
        require_legacy_mode(self.root, strict_registration=True)
        self.confirm()
        require_safe_state_ownership(self.root, action=action, checked_state=self.value)
        self.confirm()


@contextmanager
def _capture_writer(root: Path, max_entries: int):
    with _maintenance_lock(root), _state_lock(root, timeout_seconds=1):
        snapshot = _CaptureState(root, max_entries)
        with _checked_capture_state(root, snapshot.confirm):
            yield snapshot


def _bounds(entries: int, seconds: float) -> None:
    if not 1 <= entries <= 100000 or not math.isfinite(seconds) or not 0 < seconds <= 30:
        raise ValueError("capture inspection bounds: 1..100000 entries, 0..30 seconds")


def _evidence(root: Path, checkpoint: str, max_entries: int, state: dict) -> dict:
    progress = _json(root, _PROGRESS, {"version": 1, "runs": {}}, max_entries=max_entries)
    if type(progress.get("version")) is not int or progress["version"] != 1 or not isinstance(progress.get("runs"), dict):
        raise ValueError("unknown capture ownership schema")
    owners = []
    rows = progress["runs"]
    if len(rows) + len(state["runs"]) > max_entries:
        raise ValueError("ownership inspection entry bound reached")
    for owner, row in rows.items():
        worktree_operation_timeout(1)
        if not _owner_id(owner) or not isinstance(row, dict) or not isinstance(row.get("superseded", []), list):
            raise TypeError("invalid checkpoint ownership row")
        checkpoints = row.get("superseded", [])
        phase = row.get("phase")
        if phase not in {"capturing", "attempting", "finalizing", "checkpoint_blocked",
                         "finalized", "blocked", "queued", "removed", "recovered", "retry"}:
            raise ValueError("unknown checkpoint ownership phase")
        if phase in {"capturing", "attempting", "finalizing", "checkpoint_blocked"} and "checkpoint" not in row:
            raise ValueError("incomplete active checkpoint ownership")
        if "checkpoint" in row:
            checkpoints = [row["checkpoint"], *checkpoints]
        interrupted = row.get("interrupted_captures", {})
        if (
            len(checkpoints) > max_entries
            or any(not isinstance(key, str) or not re.fullmatch(r"[0-9a-f]{32}", key) for key in checkpoints)
            or not isinstance(interrupted, dict) or not interrupted.keys() <= set(checkpoints)
            or ("record" in row and (not isinstance(row["record"], str) or not re.fullmatch(
                rf"\.ai-task/preserved/{re.escape(owner)}/[0-9a-f]{{32}}\.json", row["record"],
            )))
        ):
            raise ValueError("invalid checkpoint ownership evidence")
        direct = checkpoint in checkpoints
        record = row.get("record")
        # A record path is a lead, never sufficient proof of producer ownership.
        record_match = isinstance(record, str) and Path(record).stem == checkpoint
        if direct or record_match:
            run = state["runs"].get(owner)
            protection = _reason(root, state, run) if isinstance(run, dict) else "owner run is missing"
            owners.append({"run_id": owner, "source": "progress" if direct else "restore-record lead",
                           "phase": row.get("phase"), "record": record, "protection": protection})
    staging = _path(root, f".ai-task/cleanup/captures/{checkpoint}")
    record = _path(root, f".ai-task/cleanup/captures/{checkpoint}/record.json")
    database = _path(root, f".ai-task/cleanup/captures/{checkpoint}/capture.sqlite")
    preservation = []
    store = _path(root, ".ai-task/preserved")
    if store.exists():
        with os.scandir(store) as children:
            for child in children:
                worktree_operation_timeout(1)
                if child.is_file(follow_symlinks=False):
                    continue
                if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", child.name):
                    raise ValueError("unknown preservation owner path")
                candidate = f".ai-task/preserved/{child.name}/{checkpoint}.json"
                if _path(root, candidate).exists():
                    value = _json(root, candidate, limit=RESTORE_RECORD_MAX_BYTES)
                    if value.get("run_id") != child.name:
                        raise ValueError("preservation ownership lead is inconsistent")
                    preservation.append(candidate)
                    if not any(item["run_id"] == child.name for item in owners):
                        run = state["runs"].get(child.name)
                        owners.append({"run_id": child.name, "source": "preservation-record lead",
                                       "record": candidate, "protection": _reason(root, state, run)
                                       if isinstance(run, dict) else "owner run is missing"})
    return {"owners": owners, "directory_present": staging.exists(), "record_present": record.exists(),
            "producer_database_present": database.exists(), "preservation_records": preservation}


def inspect_capture_refs(
    root: Path, *, ref: str | None = None, max_entries: int = 10000, max_seconds: float = 3,
) -> dict:
    """Return metadata only; an incomplete owner search cannot authorize mutation."""
    _bounds(max_entries, max_seconds)
    if ref is not None and not _REF.fullmatch(ref):
        raise ValueError("select an exact capture ref")
    report: dict[str, Any] = {"entries": [], "complete": True, "read_only": True}
    with bounded_worktree_operations(max_seconds, max_entries):
        try:
            require_local_git(root, deadline=time.monotonic() + worktree_operation_timeout())
            lines = _git(root, "for-each-ref", f"--count={max_entries + 1}",
                         "--format=%(refname) %(objectname) %(objecttype) %(symref)", ref or "refs/ai-task/capture/").splitlines()
            if len(lines) > max_entries:
                report.update(complete=False, reason="capture ref entry bound reached")
            cache = {}
            try:
                snapshot = _CaptureState(root, max_entries) if lines else None
            except (ValueError, TypeError, OSError):
                snapshot = None
                report["complete"] = False
            for line in lines[:max_entries]:
                fields = line.decode().split()
                name, oid, kind = fields[:3]
                if ref is not None and name != ref:
                    continue
                match = _REF.fullmatch(name)
                item = {"ref": name, "oid": oid, "object_type": kind, "status": "retained"}
                report["entries"].append(item)
                if len(fields) > 3:
                    item.update(symbolic_target=fields[3], reason="symbolic capture ref; inspect its producer explicitly")
                elif match is None:
                    item["reason"] = "unrecognized capture ref; inspect its producer explicitly"
                else:
                    checkpoint = match[1]
                    if snapshot is None:
                        item.update(checkpoint=checkpoint, reason="ownership evidence unavailable or inspection bound reached")
                        continue
                    if checkpoint not in cache:
                        try:
                            worktree_operation_timeout(1)
                            cache[checkpoint] = _evidence(root, checkpoint, max_entries, snapshot.value)
                            snapshot.confirm()
                        except (ValueError, TypeError, OSError, subprocess.SubprocessError):
                            cache[checkpoint] = {"evidence_error": "ownership evidence unavailable or inspection bound reached; inspect metadata barriers and retry capture-refs inspect"}
                    if "evidence_error" in cache[checkpoint]:
                        item.update(checkpoint=checkpoint, reason=cache[checkpoint]["evidence_error"])
                        report["complete"] = False
                        continue
                    item.update(checkpoint=checkpoint, **cache[checkpoint])
                    owners = item["owners"]
                    item["reason"] = (
                        "multiple ownership leads; reconcile producer evidence"
                        if len(owners) > 1 else
                        "recorded producer or checkpoint remains; use cleanup --maintain after inspection"
                        if owners or item["directory_present"] else
                        "no recorded producer; adopt validated preservation evidence or explicitly discard this exact ref"
                    )
            if ref is not None and not report["entries"] and _ref_exists(root, ref):
                report["entries"].append({"ref": ref, "oid": None, "object_type": "unknown", "status": "retained",
                                          "reason": "exact ref exists but cannot resolve; inspect broken or dangling symbolic ownership"})
                report["complete"] = False
        except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
            report.update(complete=False, reason=type(exc).__name__ + ": capture evidence unavailable or inspection bound reached")
    return report


@contextmanager
def _maintenance_lock(root: Path):
    path = _path(root, ".ai-task/cleanup/worktree-maintenance.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+b") as handle:
        if state_io.fcntl is not None:
            state_io.fcntl.flock(handle.fileno(), state_io.fcntl.LOCK_EX | state_io.fcntl.LOCK_NB)
        elif state_io.msvcrt is not None:
            state_io.msvcrt.locking(handle.fileno(), state_io.msvcrt.LK_NBLCK, 1)
        else:
            raise ValueError("maintenance locking unavailable")
        try:
            yield
        finally:
            if state_io.fcntl is not None:
                state_io.fcntl.flock(handle.fileno(), state_io.fcntl.LOCK_UN)
            else:
                state_io.msvcrt.locking(handle.fileno(), state_io.msvcrt.LK_UNLCK, 1)


def _blobs(root: Path, tree: str, *, capture: bool = False) -> set[bytes]:
    """Walk bounded tree metadata, without fetching or printing file contents."""
    pending = [tree]
    seen = set()
    blobs = set()
    while pending:
        oid = pending.pop()
        if oid in seen:
            continue
        seen.add(oid)
        worktree_operation_timeout(1)
        size = int(_git(root, "cat-file", "-s", oid))
        if size > 4 * 1024 * 1024:
            raise ValueError("tree metadata exceeds inspection byte bound")
        worktree_operation_timeout(bytes_count=size, capture_metadata=True)
        for entry in _git(root, "ls-tree", "-z", oid).split(b"\0"):
            if not entry:
                continue
            worktree_operation_timeout(1)
            meta, name = entry.split(b"\t", 1)
            mode, kind, child = meta.split()
            if capture and (mode != b"100644" or kind != b"blob" or name != child):
                raise ValueError("capture tree is not a recognized raw-blob batch")
            if kind == b"blob":
                blobs.add(child)
            elif kind == b"tree":
                pending.append(child.decode())
            elif kind != b"commit":
                raise ValueError("unsupported preservation object")
    return blobs


def _survivor(root: Path, relative: str, oid: str, state: dict) -> list[tuple[str, str]]:
    path = Path(relative)
    if len(path.parts) != 4 or path.parts[:2] != (".ai-task", "preserved") or not re.fullmatch(r"[0-9a-f]{32}\.json", path.name):
        raise ValueError("select an exact immutable preservation record")
    record = _json(root, relative, limit=RESTORE_RECORD_MAX_BYTES)
    owner = path.parts[2]
    if record.get("run_id") != owner or record.get("ref") != f"refs/ai-task/preserved/{owner}/{path.stem}":
        raise ValueError("preservation record ownership mismatch")
    run = state.get("runs", {}).get(owner)
    if not isinstance(run, dict) or _reason(root, state, run):
        raise ValueError("preservation owner is unknown, active or protected")
    _validate(root, record, deadline=time.monotonic() + worktree_operation_timeout())
    needed = _blobs(root, oid, capture=True)
    available = set()
    for key in ("index", "work", "results"):
        available.update(_blobs(root, record[key + "_tree"]))
    if not needed <= available:
        raise ValueError("capture contains bytes absent from the durable preservation")
    survivors = [(record["ref"] + "/" + key, record[key + "_commit"]) for key in ("index", "work", "results")]
    for name, commit in survivors:
        listed = _git(root, "for-each-ref", "--count=2", "--format=%(refname) %(objectname) %(symref)", name).decode().splitlines()
        if [line.split() for line in listed] != [[name, commit]]:
            raise ValueError("preservation survivor ref is changed or symbolic")
    return survivors


def resolve_capture_ref(
    root: Path, *, ref: str, expected: str, action: str, yes: bool,
    record: str | None = None, reason: str | None = None,
    max_entries: int = 10000, max_seconds: float = 10,
) -> dict:
    """Journal one explicit decision, then CAS-delete just its inspected ref."""
    require_legacy_mode(root, strict_registration=True)
    _bounds(max_entries, max_seconds)
    match = _REF.fullmatch(ref)
    if match is None or not _OID.fullmatch(expected) or action not in {"adopt", "discard"}:
        raise ValueError("exact capture ref, expected object and supported action required")
    if not yes or (action == "adopt" and not record) or (action == "discard" and (not reason or not 10 <= len(reason.strip()) <= 500)):
        raise ValueError("resolution needs --yes and --record or an explicit --reason (10..500 characters)")
    receipt_path = ".ai-task/cleanup/capture-refs/" + hashlib.sha256(ref.encode()).hexdigest() + ".json"
    decision = {"version": 1, "ref": ref, "oid": expected, "action": action, "record": record, "reason": reason}
    with bounded_worktree_operations(max_seconds, max_entries), _capture_writer(root, max_entries) as snapshot:
        snapshot.check_ownership("capture ref resolution")
        require_local_git(root, deadline=time.monotonic() + worktree_operation_timeout())
        previous = _json(root, receipt_path, {})
        if previous and any(previous.get(key) != value for key, value in decision.items()):
            raise ValueError("existing capture resolution differs; retain for inspection")
        if previous and previous.get("phase") not in {"planned", "retired"}:
            raise ValueError("unknown capture resolution phase; retain for inspection")
        progress_identity = _identity(_path(root, _PROGRESS))
        evidence = _evidence(root, match[1], max_entries, snapshot.value)
        if evidence["owners"] or evidence["directory_present"]:
            raise ValueError("recorded ownership or checkpoint remains; use existing maintenance protections")
        current = _git(root, "for-each-ref", "--count=2", "--format=%(refname) %(objectname) %(objecttype) %(symref)", ref).splitlines()
        exact = [line.decode().split() for line in current if line.split()[0].decode() == ref]
        if not exact:
            if _ref_exists(root, ref):
                raise ValueError("capture name still exists with an unresolved identity; retain and inspect")
            if previous.get("phase") in {"planned", "retired"}:
                if previous["phase"] != "retired":
                    previous.update(phase="retired", retired_at=now())
                    _write_json_atomic(_path(root, receipt_path), previous)
                return {"ref": ref, "oid": expected, "status": "already_retired"}
            raise ValueError("capture ref is absent without a matching resolution receipt")
        if exact != [[ref, expected, "tree"]]:
            raise ValueError("capture ref identity or type changed; retain and inspect")
        if previous.get("phase") == "retired":
            raise ValueError("retired capture ref reappeared; retain for inspection")
        survivors = []
        if action == "adopt":
            record_identity = _identity(_path(root, str(record)))
            survivors = _survivor(root, str(record), expected, snapshot.value)
        decision.update(phase="planned", decided_at=previous.get("decided_at", now()), survivors=survivors)
        _write_json_atomic(_path(root, receipt_path), decision)
        planned_identity = _identity(_path(root, receipt_path))
        # Git's verify command compares resolved object ids even in no-deref
        # mode. Reassert the unchanged value instead: a last-moment alias with
        # that same oid becomes a direct durable pin, never a target update.
        commands = b"".join(f"option no-deref\nupdate {name} {oid} {oid}\n".encode() for name, oid in survivors)
        commands += f"option no-deref\ndelete {ref} {expected}\n".encode()

        def confirm() -> None:
            snapshot.check_ownership("capture ref resolution")
            if (
                _evidence(root, match[1], max_entries, snapshot.value) != evidence
                or _identity(_path(root, _PROGRESS)) != progress_identity
            ):
                raise ValueError("capture ownership or checkpoint changed after planning")
            if action == "adopt" and (record_identity is None or _identity(_path(root, str(record))) != record_identity):
                raise ValueError("preservation mapping changed during capture adoption")
            if action == "adopt" and _reason(root, snapshot.value, snapshot.value["runs"][Path(record).parts[2]]):
                raise ValueError("preservation owner protection changed during capture adoption")
            if (
                _json(root, receipt_path) != {**decision, "survivors": [list(pair) for pair in survivors]}
                or _identity(_path(root, receipt_path)) != planned_identity
            ):
                raise ValueError("capture decision changed during preparation")
            snapshot.confirm()

        guarded_ref_update(root, commands, confirm)
        decision.update(phase="retired", retired_at=now())
        _write_json_atomic(_path(root, receipt_path), decision)
        return {"ref": ref, "oid": expected, "status": "retired", "action": action}



def _exact_retirement_binding(binding: dict, owner: str, checkpoint: str) -> None:
    digest = binding.get("record_sha256")
    if (
        binding.get("record") != f".ai-task/preserved/{owner}/{checkpoint}.json"
        or binding.get("original") != f".ai-task/worktrees/{owner}"
        or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        raise ValueError("prepared capture transaction lacks its exact restore identity")


def _capture_restore_proof(
    root: Path, binding: dict, checkpoint: str, refs: dict[str, str], *, dry_run: bool,
) -> ValidatedRestore:
    record_path, record, confirm = _validated_record(
        root, binding["owner"], binding["record"],
        maintenance_row={"checkpoint": checkpoint, "record_sha256": binding["record_sha256"]},
        scoped=not dry_run,
    )
    if record["branch"] != binding.get("branch"):
        raise ValueError("capture transaction and immutable restore branch differ")
    available = set().union(*(_blobs(root, record[key + "_tree"]) for key in ("index", "work", "results")))
    for oid in set(refs.values()):
        if not _blobs(root, oid, capture=True) <= available:
            raise ValueError("capture bytes are absent from the validated restore mapping")

    def check_survival() -> None:
        confirm()
        for key in ("index", "work", "results"):
            name = record["ref"] + "/" + key
            entries = _git(root, "for-each-ref", "--count=2", "--format=%(refname) %(objectname) %(symref)", name)
            if entries.decode().split() != [name, record[key + "_commit"]]:
                raise ValueError("restoration ref changed or became symbolic")

    check_survival()
    return record_path, record, check_survival


def _captured_restore_bound(result: dict, exc: PublishedRestoreBound) -> dict:
    return {**result, "status": "validation_pending",
            "reason": f"{exc}; use bounded --yes passes to continue immutable restore verification"}


def _recover_capture_publication(
    root: Path, checkpoint: str, *, dry_run: bool, max_entries: int, snapshot: _CaptureState,
) -> dict:
    receipt = read_capture_transaction(root, checkpoint, publication=True)
    if os.path.lexists(_path(root, f".ai-task/cleanup/capture-ref-transactions/{checkpoint}.json")):
        raise ValueError("publication and retirement both claim the capture checkpoint")
    binding = receipt.get("binding")
    owner = binding.get("owner") if isinstance(binding, dict) else None
    if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", owner):
        raise ValueError("prepared capture publication has no exact owner")
    state = snapshot.value
    run = state.get("runs", {}).get(owner)
    progress = _json(root, _PROGRESS)
    row = progress.get("runs", {}).get(owner, {})
    original = f".ai-task/worktrees/{owner}"
    if not isinstance(run, dict) or _reason(root, state, run):
        raise ValueError("capture publication checkout owner is missing, active or protected")
    if (
        row.get("checkpoint") != checkpoint or row.get("original") != original or row.get("record")
        or row.get("phase") not in {"attempting", "capturing", "blocked"}
        or binding.get("original") != original or run.get("worktree_path") != original
    ):
        raise ValueError("maintenance no longer records the exact pending capture generation")
    leads = _evidence(root, checkpoint, max_entries, state)["owners"]
    if len(leads) != 1 or leads[0]["run_id"] != owner:
        raise ValueError("capture publication has ambiguous producer ownership")
    locks = abandoned_capture_locks(root, checkpoint, receipt)
    _guard(root, run, state=state)
    ref, oid = next(iter(receipt["refs"].items()))
    current = capture_pin_value(root, ref)
    if current not in {None, oid}:
        raise ValueError("numbered capture ref changed after native preparation")
    directory = _path(root, f".ai-task/cleanup/captures/{checkpoint}")
    try:
        validate_pending_publication(root / original, directory, receipt)
    except sqlite3.Error as exc:
        raise ValueError("could not read exact staged capture publication") from exc
    result = {
        "checkpoint": checkpoint, "run_id": owner, "operation": "publish", "refs": receipt["refs"],
        "read_only": dry_run, "locks": sorted(path.relative_to(root / ".git").as_posix() for path in locks),
        "status": "ready" if current is None else "already_committed",
    }
    snapshot.confirm()
    if dry_run:
        return result
    if (
        read_capture_transaction(root, checkpoint, publication=True) != receipt
        or capture_pin_value(root, ref) != current
        or abandoned_capture_locks(root, checkpoint, receipt) != locks
    ):
        raise ValueError("capture publication evidence changed before recovery")
    require_inactive_transaction_hook(root)
    snapshot.check_ownership("capture publication recovery")
    clear_abandoned_capture_locks(locks)
    if current is None:
        publish_capture_ref(root, checkpoint, ref, oid, binding, recovering=True)
        receipt = read_capture_transaction(root, checkpoint, publication=True)
    row["phase"] = "capturing"
    row.pop("reason", None)
    _write_json_atomic(_path(root, _PROGRESS), progress)
    finish_capture_publication(root, checkpoint, receipt)
    return {**result, "status": "recovered"}


def recover_capture_transaction(
    root: Path, *, checkpoint: str, yes: bool, dry_run: bool,
    max_entries: int = 10000, max_seconds: float = 10,
) -> dict:
    """Resume one prepared capture publication or retirement under its owner."""
    require_legacy_mode(root, strict_registration=True)
    _bounds(max_entries, max_seconds)
    if yes == dry_run:
        raise ValueError("capture recovery requires exactly one of --dry-run or --yes")
    with bounded_worktree_operations(max_seconds, max_entries), _capture_writer(root, max_entries) as snapshot:
        snapshot.check_ownership("capture transaction recovery")
        # A late refusal at aggregate pin retirement would leave the
        # numbered refs already deleted. Refuse before any recovery writes.
        require_inactive_transaction_hook(root)
        if capture_publication_exists(root, checkpoint):
            return _recover_capture_publication(root, checkpoint, dry_run=dry_run,
                                                max_entries=max_entries, snapshot=snapshot)
        receipt = read_capture_transaction(root, checkpoint)
        if receipt["phase"] == "aborted":
            raise ValueError("native preparation aborted cleanly; resume ordinary cleanup for the owning run")
        binding = receipt.get("binding")
        if not isinstance(binding, dict):
            raise TypeError("prepared transaction lacks its checkout and restore binding")
        owner = binding.get("owner")
        if not isinstance(owner, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", owner):
            raise ValueError("prepared capture transaction has no exact owner")
        _exact_retirement_binding(binding, owner, checkpoint)
        refs = capture_ref_values(root, checkpoint, max_entries=max_entries)
        if refs != receipt["refs"] and (refs or any(_ref_exists(root, name) for name in receipt["refs"])):
            raise ValueError("capture refs switched, partially changed or became unresolved; original pin retained")

        def current_locks():
            return abandoned_capture_locks(root, checkpoint, receipt, compare_packed_source=bool(refs))

        locks = current_locks()
        result = {"checkpoint": checkpoint, "run_id": owner, "refs": receipt["refs"], "read_only": dry_run,
                  "locks": sorted(path.relative_to(root / ".git").as_posix() for path in locks)}
        state = snapshot.value
        run = state.get("runs", {}).get(owner)

        active_pin = capture_pin_value(root, capture_pin_name(checkpoint))
        if receipt["phase"] == "recovered" and (refs or locks):
            raise ValueError("recovered capture refs or locks reappeared")
        if receipt["phase"] == "recovered" and active_pin is None:
            return {**result, "status": "already_recovered"}
        if not isinstance(run, dict) or _reason(root, state, run):
            raise ValueError("capture transaction checkout owner is missing, active or protected")

        if receipt["phase"] == "recovered":
            name, tree = require_capture_pin(root, checkpoint, receipt["refs"])
            try:
                _, _, survival = _capture_restore_proof(root, binding, checkpoint, receipt["refs"], dry_run=dry_run)
            except PublishedRestoreBound as exc:
                return _captured_restore_bound(result, exc)
            snapshot.confirm()
            if dry_run:
                return {**result, "status": "completed_pin_retained"}

            def confirm_recovered_pin() -> None:
                survival()
                snapshot.check_ownership("capture recovery pin retirement")

            guarded_ref_update(root, f"option no-deref\ndelete {name} {tree}\n".encode(), confirm_recovered_pin)
            return {**result, "status": "already_recovered"}

        progress = _json(root, _PROGRESS)
        row = progress.get("runs", {}).get(owner, {})
        if (
            row.get("checkpoint") != checkpoint or row.get("record") != binding["record"]
            or row.get("phase") not in {"finalizing", "checkpoint_blocked", "removed"}
        ):
            raise ValueError("maintenance no longer records this published checkpoint for its owner")
        evidence = _evidence(root, checkpoint, max_entries, state)
        if len(evidence["owners"]) != 1 or evidence["owners"][0]["run_id"] != owner:
            raise ValueError("capture transaction has ambiguous producer ownership")
        if not run.get("worktree_path"):
            raise ValueError("capture transaction checkout no longer has its original owner")
        _guard(root, run, state=state, owned_capture_packed_lock=root / ".git/packed-refs.lock" in locks)
        try:
            record_path, record, survival = _capture_restore_proof(
                root, binding, checkpoint, receipt["refs"], dry_run=dry_run,
            )
        except PublishedRestoreBound as exc:
            return _captured_restore_bound(result, exc)

        def check_survival() -> None:
            snapshot.check_ownership("capture transaction recovery")
            if _evidence(root, checkpoint, max_entries, state) != evidence:
                raise ValueError("capture ownership changed during recovery")
            if _capture_transaction_binding(root, run, record_path, record) != binding:
                raise ValueError("capture transaction checkout or immutable restore identity changed")
            survival()
            snapshot.confirm()

        if _capture_transaction_binding(root, run, record_path, record) != binding:
            raise ValueError("capture transaction checkout or immutable restore identity changed")
        if not refs:
            name, tree = require_capture_pin(root, checkpoint, receipt["refs"])
        snapshot.confirm()
        if dry_run:
            return {**result, "status": "ready" if refs else "already_committed"}
        require_inactive_transaction_hook(root)
        if refs:
            name, tree = pin_capture_trees(root, checkpoint, receipt["refs"])
        if capture_ref_values(root, checkpoint, max_entries=max_entries) != refs:
            raise ValueError("capture refs switched before recovery")
        if not refs and any(_ref_exists(root, ref) for ref in receipt["refs"]):
            raise ValueError("capture ref reappeared with an unresolved identity")
        if current_locks() != locks:
            raise ValueError("selected capture lock identities changed before recovery")
        require_inactive_transaction_hook(root)
        snapshot.check_ownership("capture transaction recovery")
        clear_abandoned_capture_locks(locks)
        if refs:
            delete_capture_refs(root, checkpoint, refs, binding, recovering=True, before_commit=check_survival)
        else:
            mark_capture_transaction_recovered(root, checkpoint, receipt)
        guarded_ref_update(root, f"option no-deref\ndelete {name} {tree}\n".encode(), check_survival)
        return {**result, "status": "recovered"}
