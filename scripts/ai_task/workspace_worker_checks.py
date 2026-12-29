"""Worker-owned check evidence for an isolated detached Codex checkout."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from typing import Any

from ai_task import project_mode
from ai_task._shared import die, now, pid_alive
from ai_task.artifacts import (
    register_workspace_package,
    workspace_package_identity,
    workspace_package_paths,
)
from ai_task.decisions import _delivery_timestamp
from ai_task.local_storage import (
    linked_worktree_registration,
    read_local_regular_file,
    require_local_metadata,
    worktree_creation_identity_error,
)
from ai_task.policy import read_policy
from ai_task.project_mode import (
    require_legacy,
    require_legacy_mode,
    require_workflow_writer,
)
from ai_task.retention import run_retention_state
from ai_task.runs import find_run, worktree_operation_timeout
from ai_task.state import (
    StateLockTimeoutError,
    _read_state_unlocked,
    _state_lock,
    _write_json_atomic,
)

RECEIPT_BYTES = 65_536
MAX_CHECKS = 128
LOG_BUDGET = 64 * 1024 * 1024
_PACKAGE_EXTENSIONS = {".archive", ".diagnostics"}


def check_candidate_identity(
    root: Path, run_record: dict[str, Any], *, exact_worktree: bool = False,
    bounded: bool = False, propagate_interrupt: bool = False,
) -> dict[str, Any]:
    """Bind a check receipt to the worktree revision it tested.

    The bounded identity is the checkout's HEAD commit and whether the tree
    carries uncommitted edits — never a whole-workspace hash. Outside a git
    repository, or for a repository with no commits yet, the identity stays
    explicitly unknown instead of being invented.
    """
    identity: dict[str, Any] = {"candidate_sha": None, "candidate_dirty": None}
    worktree = str(run_record.get("worktree_path") or "")
    cwd = root / worktree if worktree else root
    env = {key: value for key, value in os.environ.items() if not (exact_worktree and key.startswith("GIT_"))}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    args = ["--show-toplevel", "HEAD"] if exact_worktree else ["HEAD"]
    try:
        head = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", *args],
            capture_output=True, text=True, check=True, timeout=_check_git_timeout(bounded), env=env,
        )
        lines = head.stdout.splitlines()
        if exact_worktree and (len(lines) != 2 or Path(lines[0]).resolve() != cwd):
            return identity
        identity["candidate_sha"] = lines[-1].strip() if lines else None
        status = subprocess.run(
            ["git", "-C", str(cwd), "status", "--porcelain", "--untracked-files=normal"],
            capture_output=True, text=True, check=True, timeout=_check_git_timeout(bounded),
            env=env,
        )
        identity["candidate_dirty"] = bool(status.stdout.strip())
    except KeyboardInterrupt:
        # Only worker-check owns a cancellation verdict for this observation.
        if propagate_interrupt:
            raise
    except (
        OSError,
        subprocess.SubprocessError,
        StopIteration,
        TypeError,
        ValueError,
    ):
        # A failed probe leaves the corresponding evidence unknown.
        pass
    return identity


def _check_git_timeout(bounded: bool) -> float:
    return min(10, worktree_operation_timeout()) if bounded else 10


def _workspace_run(root: Path, run_id: str) -> dict:
    """Read the live attempt without registering a coordinator writer from the checkout."""
    from ai_task import issuance, run_acceptance, runtime_state, writer_barrier
    from ai_task.resource_journal import Journal

    project = runtime_state.current()
    if project is None:
        require_workflow_writer(root)
        return find_run(_read_state_unlocked(root), run_id)
    if project.root != root:
        raise ValueError("foreign worker project")
    with runtime_state.maintenance(project, read_only=True), issuance.state_lock_v2(project, read_only=True):
        store = Journal(root)
        writer_barrier.require_writers_open(store)
        raw = runtime_state._snapshot(store).state
        view = runtime_state.project_view(raw)
        run = find_run(view, run_id)
        lease = view["leases"].get(run["task_id"], {})
        # A native Codex process keeps the same lease with or without run --wait.
        if (store.project != project or run.get("status") != "running" or run.get("in_session")
                or lease.get("run_id") != run_id or not run.get("transition_id")):
            raise ValueError("expected an active workspace worker lease")
        op = store.operation(run["transition_id"])
        issued = issuance.validate_run_transition(store, raw, op)
        if op["phase"] != "confirmed" or not issued.get("workflow") or issued["id"] != run_id:
            raise ValueError("expected the original worker issuance")
        run_acceptance._host_tree(store, issued)
        return run


def _checkout_path(root: Path, run_id: str, run: dict[str, Any]) -> Path:
    rel = f".ai-task/worktrees/{run_id}"
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", run_id)
        or run.get("in_session")
        or run.get("worktree_path") != rel
        or run.get("run_dir") != f".ai-task/runs/{run_id}"
    ):
        raise ValueError("workspace receipts require an owned detached Codex worktree")
    checkout = root / rel
    if checkout.resolve() != checkout or not checkout.is_dir():
        raise ValueError("managed checkout identity is unavailable")
    return checkout


def _checkout(root: Path, run_id: str, run: dict[str, Any]) -> Path:
    checkout = _checkout_path(root, run_id, run)
    rel = run["worktree_path"]
    creation_path = _directory(root, ".ai-task", "runs", run_id, "worktree-creation.json")
    creation = json.loads(read_local_regular_file(creation_path, 16384))
    if not isinstance(creation, dict) or (
        creation.get("id"), creation.get("worktree_path"), creation.get("phase")
    ) != (run_id, rel, "ready"):
        raise ValueError("managed checkout creation receipt is unavailable")
    if problem := worktree_creation_identity_error(root, checkout, creation):
        raise ValueError(problem)
    if creation.get("stable_directory_identity") is None:
        linked_worktree_registration(root, checkout)
    return checkout


def _attempt_id(run_id: str, run: dict[str, Any]) -> str | None:
    started = run.get("worker_started_at") or run.get("started_at")
    stdout = run.get("stdout")
    if (
        run.get("backend") != "codex" or _delivery_timestamp(started) is None
        or not isinstance(stdout, str) or not stdout
    ):
        return None
    return hashlib.sha256(json.dumps([run_id, started, stdout]).encode()).hexdigest()


def _binding(root: Path, run_id: str) -> tuple[dict, Path, str]:
    from ai_task import runtime_state

    run = _workspace_run(root, run_id)
    # The v2 receipt was checked against the resource, never synthesized in runs/.
    checkout = (_checkout_path if runtime_state.current() else _checkout)(root, run_id, run)
    if (attempt := _attempt_id(run_id, run)) is None:
        raise ValueError("workspace check needs the current attempt identity")
    return run, checkout, attempt


def _directory(base: Path, *parts: str) -> Path:
    directory = base.joinpath(*parts)
    if directory.resolve() != directory:
        raise ValueError("symlinked workspace check directory is unsupported")
    return directory


def _known_attempts(run_id: str, run: dict[str, Any]) -> set[str]:
    return {
        attempt for raw in (run, *(run.get("attempts") or [])) if isinstance(raw, dict)
        if (attempt := _attempt_id(run_id, raw)) is not None
    }


def _command_hash(command: list[str]) -> str:
    return hashlib.sha256(b"\0".join(part.encode() for part in command)).hexdigest()


def package_recipe_matches(policy: dict[str, Any], command: list[str]) -> bool:
    settings = policy.get("worker_check")
    return isinstance(settings, dict) and settings.get("package_argv") == command


def _validate_package(receipt: dict[str, Any]) -> None:
    package = receipt["package"]
    if not isinstance(package, dict) or set(package) != {
        "version", "argv", "archive_slot", "platform", "wrapper_pid", "wrapper_group",
    }:
        raise ValueError("invalid package claim")
    argv = package.get("argv")
    platform_id = package.get("platform")
    slot = package.get("archive_slot")
    group = package.get("wrapper_group")
    if (
        package.get("version") != 1
        or type(package.get("wrapper_pid")) is not int or package["wrapper_pid"] <= 1
        or (group is not None and (type(group) is not int or group <= 1))
        or receipt.get("candidate_dirty") is not False
        or not isinstance(argv, list) or not argv
        or not all(isinstance(part, str) and "\x00" not in part for part in argv)
        or sum(len(part.encode()) + 1 for part in argv) > RECEIPT_BYTES // 4
        or _command_hash(argv) != receipt["command_hash"]
        or not isinstance(platform_id, list) or len(platform_id) != 2
        or not all(isinstance(part, str) and 0 < len(part) <= 64 for part in platform_id)
        or (slot is not None and (not isinstance(slot, list) or len(slot) != 2 or not all(type(part) is int for part in slot)))
    ):
        raise ValueError("invalid package input receipt or archive slot")


def _validate_receipt(
    receipt: Any, run_id: str, attempt: str, check_id: str, command_hash: str | None = None,
) -> dict[str, Any]:
    if not isinstance(receipt, dict) or any(receipt.get(key) != value for key, value in {
        "kind": "worker-check", "event_id": check_id, "run_id": run_id,
        "workspace_attempt": attempt, "provenance": "workspace_advisory",
    }.items()):
        raise ValueError("invalid or stale workspace worker-check receipt")
    stored_hash = receipt.get("command_hash")
    if not isinstance(stored_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", stored_hash):
        raise ValueError("invalid workspace worker-check command hash")
    if command_hash is not None and stored_hash != command_hash:
        raise ValueError("worker check id already refers to another command")
    start = _delivery_timestamp(receipt.get("started_at"))
    candidate = receipt.get("candidate_sha")
    if (
        start is None
        or not isinstance(candidate, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", candidate)
        or receipt.get("execution_cwd") != f".ai-task/worktrees/{run_id}"
    ):
        raise ValueError("invalid workspace worker-check start time or checkout revision")
    if receipt.get("finished_at") is not None:
        finish = _delivery_timestamp(receipt["finished_at"])
        code = receipt.get("exit_code")
        outcome = receipt.get("outcome")
        if (
            finish is None or finish < start or type(code) is not int
            or not isinstance(outcome, str) or outcome not in {"success", "failure", "cancelled"}
            or (outcome == "success") != (code == 0)
            or type(receipt.get("output_retained")) is not bool
        ):
            raise ValueError("invalid workspace worker-check result")
    if "package" in receipt:
        _validate_package(receipt)
    return receipt


def _write_log(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=".workspace-check.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _read_worker_file(path: Path, max_bytes: int) -> bytes:
    info = require_local_metadata(path)
    if info.st_nlink != 1 or path.resolve() != path:
        raise ValueError("workspace worker-check evidence must be a single local file")
    data = read_local_regular_file(path, max_bytes, expected=info)
    if path.resolve() != path:
        raise ValueError("workspace worker-check evidence moved during preservation")
    return data


def preserve_workspace_checks(
    root: Path, run_id: str, run: dict[str, Any], *, packages_only: bool = False,
    keep: list[str] | None = None,
) -> list[str]:
    """Retain worker-owned evidence before checkout cleanup without granting Verify credit."""
    require_legacy_mode(root)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", run_id):
        return []
    rel = f".ai-task/worktrees/{run_id}"
    if run.get("worktree_path") != rel or not os.path.lexists(root / rel / ".ai-task/workspace-checks"):
        return []
    require_legacy(root)
    checkout = _checkout(root, run_id, run)
    base = _directory(checkout, ".ai-task", "workspace-checks")
    allowed_attempts = _known_attempts(run_id, run)
    sources = sorted(islice(base.iterdir(), MAX_CHECKS + 1))
    if len(sources) > MAX_CHECKS:
        raise ValueError("workspace worker-check collection reached its entry bound")
    names = []
    remaining_entries = 2 * MAX_CHECKS
    remaining = LOG_BUDGET
    for directory in sources:
        worktree_operation_timeout(entries=1)
        attempt = directory.name
        if attempt not in allowed_attempts or _directory(base, attempt) != directory or not directory.is_dir():
            raise ValueError("unrecognized workspace worker-check attempt")
        entries = sorted(islice(directory.iterdir(), remaining_entries + 1))
        if len(entries) > remaining_entries:
            raise ValueError("workspace worker-check collection reached its entry bound")
        remaining_entries -= len(entries)
        entry_names = {entry.name for entry in entries}
        package_stems = {entry.stem for entry in entries if entry.suffix in _PACKAGE_EXTENSIONS
                         and re.fullmatch(r"[0-9a-f]{64}", entry.stem)}
        if any(f"{stem}.json" not in entry_names for stem in package_stems):
            raise ValueError("workspace package output has no claim")
        if packages_only and not package_stems:
            continue
        destination = _directory(root, ".ai-task", "runs", run_id, "workspace-checks", attempt)
        destination.mkdir(parents=True, exist_ok=True)
        for file in entries:
            if re.fullmatch(r"[0-9a-f]{64}\.json", file.name):
                if packages_only and file.stem not in package_stems:
                    continue
                path, consumed = _preserve_workspace_check(
                    root, checkout, run, attempt, file, destination, remaining,
                    has_package_files=file.stem in package_stems, promote=packages_only, keep=keep,
                )
                remaining -= consumed
                names.append(path.relative_to(root).as_posix())
            elif re.fullmatch(r"[0-9a-f]{64}\.log", file.name) and file.with_suffix(".json").name not in entry_names:
                raise ValueError("workspace worker-check output has no claim")
    return names


def _preserve_workspace_check(
    root: Path, checkout: Path, run: dict[str, Any], attempt: str,
    source: Path, destination: Path, remaining: int,
    *, has_package_files: bool,
    promote: bool, keep: list[str] | None,
) -> tuple[Path, int]:
    run_id = run["id"]
    receipt = json.loads(_read_worker_file(source, RECEIPT_BYTES))
    check_id = receipt.get("event_id") if isinstance(receipt, dict) else None
    if not isinstance(check_id, str) or hashlib.sha256(check_id.encode()).hexdigest() != source.stem:
        raise ValueError("workspace worker-check receipt name does not match its ID")
    entry = _validate_receipt(receipt, run_id, attempt, check_id).copy()
    if has_package_files and "package" not in entry:
        raise ValueError("workspace package output has no package claim")
    if promote and "package" in entry and os.path.lexists(source.with_suffix(".archive")):
        _require_producer_exit(run_id, run, entry)
    local_log = source.with_suffix(".log")
    has_log = os.path.lexists(local_log)
    if entry.get("output_retained") is True and not has_log:
        raise ValueError("claimed workspace worker-check output is missing")
    entry["output_log"] = None
    entry["output_retained"] = False
    entry.pop("verify_input_fingerprints", None)
    consumed = 0
    if has_log:
        data = _read_worker_file(local_log, remaining)
        consumed = len(data)
        worktree_operation_timeout(entries=1, bytes_count=consumed)
        target_log = destination / local_log.name
        _preserve_output(target_log, data, exact="package" in entry)
        entry["output_log"] = target_log.relative_to(root).as_posix()
        entry["output_retained"] = True
    target = destination / source.name
    if "package" in entry:
        unique = source.with_suffix(".diagnostics")
        if os.path.lexists(unique):
            data = _read_worker_file(unique, remaining - consumed)
            consumed += len(data)
            worktree_operation_timeout(entries=1, bytes_count=len(data))
            target_unique = target.with_suffix(".diagnostics")
            _preserve_output(target_unique, data, exact=True)
            entry["package_evidence"] = target_unique.relative_to(root).as_posix()
        try:
            if promote:
                _publish_package(root, checkout, run_id, attempt, source, target, entry, keep=keep or [])
            else:
                _confirm_package_handoff(root, source, target, entry)
        except (OSError, ValueError, StateLockTimeoutError) as exc:
            if not os.path.lexists(target):
                _write_json_atomic(target, {**entry, "package_handoff": {"status": "inspection_required"}}, create_only=True)
            if isinstance(exc, StateLockTimeoutError):
                raise ValueError(str(exc)) from exc  # noqa: TRY004 - expose the existing maintenance refusal
            raise
    else:
        _write_json_atomic(target, entry)
    return target, consumed


def _preserve_output(target: Path, data: bytes, *, exact: bool) -> None:
    if exact and os.path.lexists(target):
        if _read_worker_file(target, len(data)) != data:
            raise ValueError("existing durable package output differs from this check")
        return
    _write_log(target, data)


def _save_package_receipt(target: Path, entry: dict[str, Any], handoff: dict[str, Any]) -> None:
    if os.path.lexists(target):
        previous = json.loads(_read_worker_file(target, RECEIPT_BYTES))
        if not isinstance(previous, dict):
            raise ValueError("existing package receipt has a different owner")
        prior_handoff = previous.pop("package_handoff", None)
        if previous != entry or prior_handoff not in ({"status": "inspection_required"}, handoff):
            raise ValueError("existing package receipt differs from this check")
        if prior_handoff == handoff:
            return
        _write_json_atomic(target, {**entry, "package_handoff": handoff})
        return
    _write_json_atomic(target, {**entry, "package_handoff": handoff}, create_only=True)


def _confirm_package_handoff(root: Path, source: Path, target: Path, entry: dict[str, Any]) -> None:
    if os.path.lexists(source.with_suffix(".archive")):
        raise ValueError("publish the workspace package before removing this checkout")
    if entry["package"]["archive_slot"] is None:
        _save_package_receipt(target, entry, {"status": "not_allocated"})
        return
    kept = json.loads(_read_worker_file(target, RECEIPT_BYTES))
    handoff = kept.get("package_handoff") if isinstance(kept, dict) else None
    if not isinstance(handoff, dict) or handoff.get("status") != "published":
        raise ValueError("owned package archive has no durable handoff")
    relative, _ = workspace_package_paths(entry["run_id"], entry["workspace_attempt"], source.stem)
    if handoff.get("archive") != relative:
        raise ValueError("durable package handoff points outside its archive slot")
    info, identity = workspace_package_identity(_directory(root, *Path(relative).parts))
    if info.st_nlink != 1 or identity != handoff.get("identity"):
        raise ValueError("durable package archive changed before checkout release")
    _save_package_receipt(target, entry, handoff)


def _guard_package_capture(root: Path, run_id: str) -> None:
    from ai_task.worktree_maintenance import load_worktree_progress

    row = load_worktree_progress(root)["runs"].get(run_id, {})
    if not isinstance(row, dict):
        raise TypeError("unknown worktree capture ownership")
    checkpoint = row.get("checkpoint")
    if (
        row.get("record") or (checkpoint is not None and (
            not isinstance(checkpoint, str) or not re.fullmatch(r"[0-9a-f]{32}", checkpoint)
            or os.path.lexists(root / ".ai-task/cleanup/captures" / checkpoint)
        ))
    ):
        raise ValueError("worktree capture already started; retain its package inventory")


def _require_producer_exit(run_id: str, run: dict[str, Any], entry: dict[str, Any]) -> None:
    if pid_alive(run.get("pid")) or pid_alive(entry["package"]["wrapper_pid"]):
        raise ValueError("package handoff requires an inactive owned run and worker check")
    if entry.get("finished_at") is not None and run.get("status") != "stopped":
        return
    group = entry["package"]["wrapper_group"]
    if (
        not hasattr(os, "killpg") or not run.get("detached") or group is None or group != run.get("pid")
        or entry["workspace_attempt"] != _attempt_id(run_id, run)
    ):
        raise ValueError("interrupted package has no matching detached process group")
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return
    raise ValueError("interrupted package process group remains alive")


def _publish_package(
    root: Path, checkout: Path, run_id: str, attempt: str, source: Path, target: Path,
    entry: dict[str, Any], *, keep: list[str],
) -> None:
    package = entry["package"]
    archive = source.with_suffix(".archive")
    relative, receipt_rel = workspace_package_paths(run_id, attempt, source.stem)
    if target != root / receipt_rel:
        raise ValueError("package receipt path does not match the owned check")
    if not os.path.lexists(archive):
        _confirm_package_handoff(root, source, target, entry)
        return
    with _state_lock(root, timeout_seconds=min(1, worktree_operation_timeout())):
        state = _read_state_unlocked(root)
        run = state["runs"].get(run_id)
        if (
            not isinstance(run, dict)
            or (not run_retention_state(state, run_id).terminal and run.get("status") != "stopped")
            or _checkout(root, run_id, run) != checkout or attempt not in _known_attempts(run_id, run)
        ):
            raise ValueError("package handoff requires an inactive owned run and worker check")
        stopped = run.get("status") == "stopped"
        _require_producer_exit(run_id, run, entry)
        policy = read_policy(root, run.get("worker_check_policy"))
        if not package_recipe_matches(policy, package["argv"]):
            raise ValueError("package command is no longer authorized by the run policy")
        if entry.get("finished_at") is None:
            identity = check_candidate_identity(root, run, exact_worktree=True, bounded=True)
            same_inputs = identity == {"candidate_sha": entry["candidate_sha"], "candidate_dirty": False}
        else:
            same_inputs = entry.get("candidate_dirty_after") is False and entry.get("candidate_drifted") is False
        if not same_inputs:
            raise ValueError("package build input changed; retain the archive for inspection")
        _guard_package_capture(root, run_id)
        from ai_task.worktree_maintenance import _keep_paths

        if any(archive.is_relative_to(checkout / path) for path in keep + _keep_paths(policy.get("cleanup", {}), run)):
            raise ValueError("package archive is explicitly retained by the checkout")
        payload = _directory(root, *Path(relative).parts)
        has_target = os.path.lexists(payload)
        # A same-device hard link publishes without overwriting a foreign path.
        # The source stays in place until the receipt and registry are durable.
        info, identity = workspace_package_identity(archive)
        expected_links = 2 if has_target else 1
        if identity[:2] != package["archive_slot"] or info.st_nlink != expected_links:
            raise ValueError("package archive no longer matches the original output slot")
        if has_target and workspace_package_identity(payload)[1] != identity:
            raise ValueError("durable package path already has different data")
        if not has_target:
            payload.parent.mkdir(parents=True, exist_ok=True)
            os.link(archive, payload, follow_symlinks=False)
        if workspace_package_identity(payload)[1] != identity:
            raise ValueError("package archive changed during publication")
        _save_package_receipt(target, entry, {
            "status": "published", "archive": relative, "identity": identity,
            "outcome": entry.get("outcome", "cancelled" if stopped else "interrupted"),
        })
        register_workspace_package(root, run_id, attempt, source.stem, identity)
        if workspace_package_identity(archive)[1] != identity:
            raise ValueError("package archive changed before releasing workspace scratch")
        archive.unlink()


class WorkspaceCheck:
    """Exclusive claims in the writable checkout, with advisory provenance."""

    def __init__(
        self, root: Path, run_id: str, check_id: str, command_hash: str, *, packaged: bool = False,
    ) -> None:
        self.root = root
        self.run_id = run_id
        self.check_id = check_id
        self.command_hash = command_hash
        self.packaged = packaged
        if not check_id or len(check_id.encode()) > 256 or "\x00" in check_id:
            die("workspace check ID is empty or too large")
        try:
            self.run, checkout, self.attempt = _binding(root, run_id)
            self.directory = _directory(checkout, ".ai-task", "workspace-checks", self.attempt)
        except (OSError, ValueError) as exc:
            die(f"workspace worker-check refused: {exc}")
        if self.run.get("status") != "running" or Path.cwd().resolve() != checkout:
            die("workspace check must run from its current detached checkout")
        name = hashlib.sha256(check_id.encode()).hexdigest()
        self.path = self.directory / f"{name}.json"
        self.log = self.directory / f"{name}.log"

    def require_checkout(self, cwd: Path) -> None:
        latest, checkout, attempt = _binding(self.root, self.run_id)
        if (latest.get("status") != "running" or cwd != checkout
                or Path.cwd().resolve() != checkout or attempt != self.attempt):
            raise ValueError("workspace check no longer belongs to this attempt")
        _directory(checkout, ".ai-task", "workspace-checks", attempt)

    @contextmanager
    def open_log(self, cwd: Path, path: Path):
        """Only open the exclusive log of this attempt inside its issued checkout."""
        self.require_checkout(cwd)
        if path != self.log:
            raise ValueError("unexpected workspace log")
        with project_mode._pinned_parent(self.directory, create=False) as parent:
            fd = os.open(path.name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            with os.fdopen(fd, "r+b", buffering=0) as stream:
                if not os.path.samestat(os.fstat(fd), project_mode._output_identity(path, parent)):
                    raise ValueError("workspace output changed")
                yield stream

    def recorded(self) -> dict[str, Any] | None:
        try:
            data = read_local_regular_file(self.path, RECEIPT_BYTES)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            die(f"workspace worker-check receipt refused: {exc}")
        try:
            receipt = _validate_receipt(json.loads(data), self.run_id, self.attempt, self.check_id, self.command_hash)
        except (ValueError, UnicodeError) as exc:
            die(f"invalid workspace worker-check receipt: {exc}")
        if ("package" in receipt) != self.packaged:
            die("worker check id already refers to another package mode")
        return receipt

    def start(
        self, *, classification: str, contract: dict[str, Any] | None,
        candidate_sha: str, candidate_dirty: bool | None, package_argv: list[str] | None = None,
    ) -> dict[str, Any]:
        receipt = {
            "kind": "worker-check", "event_id": self.check_id, "command_hash": self.command_hash,
            "run_id": self.run_id, "workspace_attempt": self.attempt, "provenance": "workspace_advisory",
            "started_at": now(), "classification": classification, "contract": contract,
            "candidate_sha": candidate_sha, "candidate_dirty": candidate_dirty,
            "execution_cwd": self.run["worktree_path"],
        }
        if self.packaged:
            receipt["package"] = {
                "version": 1, "argv": package_argv, "archive_slot": None,
                "platform": [sys.platform, platform.machine()], "wrapper_pid": os.getpid(),
                "wrapper_group": os.getpgrp() if hasattr(os, "getpgrp") else None,
            }
            _validate_package(receipt)
        try:
            latest, _, attempt = _binding(self.root, self.run_id)
            if latest.get("status") != "running" or attempt != self.attempt:
                die("workspace worker-check attempt changed before claim")
            _directory(self.root, *self.directory.relative_to(self.root).parts)
            _write_json_atomic(self.path, receipt, create_only=True)
        except FileExistsError:
            previous = self.recorded()
            if previous and previous.get("finished_at"):
                return previous
            die("workspace worker-check ID is running or interrupted; use a fresh ID for an intentional retry")
        except (OSError, ValueError) as exc:
            die(f"workspace worker-check claim refused: {exc}")
        if os.path.lexists(self.log):
            die("workspace worker-check log already exists; inspect it before an intentional retry")
        return receipt

    def prepare_package(self, started: dict[str, Any]) -> dict[str, str]:
        """Allocate one exclusive local archive slot before admitting the producer."""
        self.require_checkout(Path.cwd())
        archive = self.path.with_suffix(".archive")
        diagnostics = self.path.with_suffix(".diagnostics")
        if self.recorded() != started or os.path.lexists(diagnostics):
            raise ValueError("package workspace claim changed before allocation")
        with archive.open("xb") as file:
            info = os.fstat(file.fileno())
        updated = {**started, "package": {
            **started["package"], "archive_slot": [info.st_dev, info.st_ino],
        }}
        _write_json_atomic(self.path, updated)
        started.update(updated)
        return {
            "AI_TASK_PACKAGE_SCRATCH": str(archive),
            "AI_TASK_PACKAGE_EVIDENCE": str(diagnostics),
        }

    def finish(self, started: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
        if self.recorded() != started:
            die("workspace worker-check claim changed before receipt publication")
        try:
            if _binding(self.root, self.run_id)[2] != self.attempt:
                die("workspace worker-check attempt changed before receipt publication")
            result = _validate_receipt(
                {**started, **values, "finished_at": now()}, self.run_id, self.attempt,
                self.check_id, self.command_hash,
            )
            _write_json_atomic(self.path, result)
        except (OSError, ValueError) as exc:
            die(f"workspace worker-check result retained in its checkout: {exc}")
        return result
