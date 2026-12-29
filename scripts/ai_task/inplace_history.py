"""Read-only admission of historical evidence for an in-place migration.

Legacy metadata never confers a v2 lease or a right to reclaim a resource.
The caller owns the downtime window and the state and maintenance locks.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from ai_task import migration_copy, migration_plan, project_mode
from ai_task.local_storage import (
    decode_evidence,
    open_local_regular_file,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.migration_plan import _require, _token
from ai_task.project_mode import WORKTREE_PASS_BYTES, LifecycleError, present
from ai_task.resource_journal import canonical_json
from ai_task.state import fcntl

_AUDIT = "state-files-final-audit.json"
_PENDING = {"needs_review", "needs_recovery", "quota_blocked"}
_PID_FIELDS = ("pid", "worker_pid", "sync_controller_pid", "native_resume_controller_pid")
READ_DENIED = "history read denied"


def _raw(path: Path, limit: int = WORKTREE_PASS_BYTES) -> bytes:
    info = require_local_metadata(path)
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path,
             "aliased legacy metadata")
    return read_local_regular_file(path, limit, expected=info)


def _decode(raw: bytes, deadline: float) -> dict:
    def check_time():
        migration_copy._check(deadline)

    data = decode_evidence(raw, max_entries=100000, check_time=check_time)
    check_time()
    return data


def _validate(state: dict) -> None:
    project_mode.validate_state_payload(state)
    _require("__state_base" not in state and not any(k.startswith("lifecycle_") for k in state),
             "mixed legacy and lifecycle state")


def read_state(path: Path, *, deadline: float) -> dict:
    migration_copy._check(deadline)
    data = _decode(_raw(path), deadline)
    _validate(data)
    return data


def secondary_state(path: Path) -> str:
    """A previous batch selection is inert. Any work or other control data vetoes admission."""
    _require(path.parent.name == ".ai-task" and path.name == "state.json", "invalid secondary state path")
    with os.scandir(path.parent) as entries:
        for entry in entries:
            if entry.name.casefold().startswith("state"):
                _require(entry.name in ("state.json", "state.lock"), "alternate linked state")
    raw = _raw(path, 16384)
    state = decode_evidence(raw)
    _validate(state)
    for key, value in state.items():
        if key == "schema_version" or (key in ("created_at", "updated_at") and isinstance(value, str)):
            continue
        if key == "last_batch" and all(map(_token, value)):
            continue
        if key == "review_queue" and value == []:
            continue
        _require(key in {"runs", "backend_cooldowns", "backend_credentials", "quota_reservations",
                         "leases", "wave_checkpoints", "run_timing"} and value == {},
                 "nonempty or unrecognized secondary state")
    return hashlib.sha256(raw).hexdigest()


def _audit(data: dict) -> None:
    # Validate the historical report shape only. Never trust its old ownership decision.
    expected = {"read_only", "entries_scanned", "complete", "lower_bound", "canonical", "alternates",
                "alternate_count", "ownership_barriers", "safe_for_mutation", "next_action"}
    canonical = data.get("canonical")
    _require(set(data) - {"scan_interrupted"} == expected and data["read_only"] is True
             and isinstance(canonical, dict) and canonical.get("path") == ".ai-task/state.json"
             and set(canonical) <= {"path", "status", "schema_summary", "changed_during_scan"}
             and isinstance(data["alternates"], list) and data["alternate_count"] == len(data["alternates"])
             and all(type(data[k]) is int and data[k] >= 0
                     for k in ("entries_scanned", "alternate_count", "ownership_barriers"))
             and type(data.get("scan_interrupted", False)) is bool and isinstance(data["next_action"], str)
             and all(type(data[k]) is bool for k in ("complete", "lower_bound", "safe_for_mutation")),
             "unsupported historical state audit")


def _idle(row: dict, *, activated: int | None = None, deadline: float = 0) -> None:
    for key in _PID_FIELDS:
        pid = row.get(key)
        if pid is None:
            continue
        _require(type(pid) is int and 1 < pid < 2**31, "invalid legacy PID")
        try:
            live = migration_plan._live(pid)
        except PermissionError as error:
            # macOS can deny signal 0 even for a protected process of the
            # current user. Treat the slot as occupied, never as absent.
            if error.errno != errno.EPERM:
                raise
            live = True
        if live:
            # Only a terminal attempt's own PID can be compared on replay.
            # Controllers, reviews and incomplete operations still veto access.
            _require(activated is not None and activated > 0 and key == "pid"
                     and row.get("status") in migration_plan._TERMINAL, "live or unknown legacy writer")
            from ai_task.wave_retirement import _later_process

            _later_process(pid, activated, deadline)


def _check_lock(path: Path) -> None:
    if not present(path):
        return
    info = require_local_metadata(path)
    _require(info.st_size == 0 and info.st_nlink == 1 and fcntl is not None, "invalid legacy lock")
    with open_local_regular_file(path, expected=info) as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)


def _relative(name: str) -> Path:
    path = Path(name)
    _require(path.parts and not path.is_absolute() and ".." not in path.parts and path.as_posix() == name
             and path.parts[0].casefold() not in {".ai-task", ".git"}
             and not any(ord(c) < 32 for c in name), "invalid historical output path")
    return path


@dataclass
class _History:
    root: Path
    deadline: float
    activated: int | None = None
    counts: Counter = field(default_factory=Counter)
    holds: set[str] = field(default_factory=set)
    blocked: set[str] = field(default_factory=set)
    dispatch: set[str] = field(default_factory=set)
    outputs: set[str] = field(default_factory=set)
    hashes: dict[str, str] = field(default_factory=dict)

    def metadata(self, name: str) -> bytes:
        migration_copy._check(self.deadline)
        path = self.root / ".ai-task" / name
        raw = _raw(path)
        self.hashes[name] = hashlib.sha256(raw).hexdigest()
        return raw

    def alternates(self) -> None:
        app = self.root / ".ai-task"
        with os.scandir(app) as entries:
            for entry in entries:
                migration_copy._check(self.deadline)
                name = entry.name
                if not name.casefold().startswith("state") or name in ("state.json", "state.lock"):
                    continue
                raw = self.metadata(name)
                if name == _AUDIT:
                    _audit(_decode(raw, self.deadline))
                    self.counts["audits"] += 1
                else:
                    self.counts["alternates"] += 1
                    self.dispatch.add("conflicting_state")

    def receipt(self, run: dict, operation: str, final: str) -> None:
        rid = run["id"]
        name = f"runs/{rid}/worktree-{operation}.json"
        if not present(self.root / ".ai-task" / name):
            return
        data = _decode(self.metadata(name), self.deadline)
        self.counts["receipts"] += 1
        if data.get("phase") != final or data.get("process_cleanup_warning"):
            # A completed receipt's PID can have been recycled years ago.
            # A writer in an unfinished operation must be known to have exited.
            for key in ("creator_pid", "creation_pid", "removal_pid"):
                _idle({"pid": data.get(key)})
            self.holds.add("unfinished_worktree_operation")
            self.blocked.add(run["task_id"])
        if operation == "creation":
            matched = data.get("id") == rid and data.get("task_id") == run["task_id"]
        else:
            matched = data.get("run_id") == rid
        if not matched:
            self.dispatch.add("ambiguous_worktree_receipt")

    def attempt(self, rid: str, run: dict) -> None:
        migration_copy._check(self.deadline)
        task = run.get("task_id")
        status = run.get("status")
        _require(_token(rid) and rid == run.get("id") and _token(task), "unknown legacy run identity")
        _require(status in migration_plan._TERMINAL | _PENDING and run.get("verify_status") != "verifying",
                 "unfinished or unknown legacy writer")
        _idle(run, activated=self.activated, deadline=self.deadline)
        _require(run.get("run_dir") in (None, f".ai-task/runs/{rid}")
                 and run.get("worktree_path") in (None, f".ai-task/worktrees/{rid}"),
                 "unrecognized legacy run directory")
        folder = self.root / ".ai-task/runs" / rid
        if present(folder):
            _require(folder.resolve() == folder and stat.S_ISDIR(require_local_metadata(folder).st_mode),
                     "invalid legacy run directory")
            for name in ("review.lock", "verify.lock"):
                _check_lock(folder / name)
            self.receipt(run, "creation", "ready")
            self.receipt(run, "removal", "removed")
        if status in _PENDING:
            self.holds.add(status)
            self.blocked.add(task)
        if run.get("pending_acceptance"):
            self.holds.add("pending_acceptance")
            self.blocked.add(task)
        for review in run.get("review_sessions", {}).values():
            _idle(review)
            if review.get("status") not in {"finished", "interrupted"}:
                self.blocked.add(task)
                self.holds.add("unfinished_review")
        self.counts[status] += 1

    def checkpoint(self, row: dict, runs: dict) -> None:
        _idle(row)
        for branch in row.get("branches", {}).values():
            _idle(branch)
            _require(branch.get("status") != "running", "running legacy checkpoint")
        if row.get("verdict") in {"approve", "rework"}:
            return
        self.counts["unresolved_checkpoints"] += 1
        self.holds.add("unresolved_checkpoint")
        ids = row.get("member_run_ids", [])
        tasks = row.get("member_task_ids", [])
        _require(isinstance(ids, list) and isinstance(tasks, list)
                 and all(map(_token, ids + tasks)), "invalid legacy checkpoint")
        owners = {runs[rid]["task_id"] for rid in ids if rid in runs}
        self.blocked.update(owners)
        self.blocked.update(tasks)
        if not owners or any(rid not in runs for rid in ids) or (tasks and set(tasks) != owners):
            self.dispatch.add("ambiguous_checkpoint")

    def attempts(self, state: dict) -> None:
        _require(not state.get("leases") and not state.get("quota_reservations"),
                 "outstanding legacy lease or reservation")
        runs = state["runs"]
        timing = state.get("run_timing", {})
        _require(isinstance(timing, dict) and all(_token(k) and isinstance(v, dict) and v.get("id") == k
                                                for k, v in timing.items()), "invalid compact run history")
        _require(len({key.casefold() for key in (*runs, *timing)}) == len(runs) + len(timing),
                 "ambiguous legacy run identity")
        for rid, run in runs.items():
            self.attempt(rid, run)
        queue = state.get("review_queue", [])
        self.counts.update(runs=len(runs), review_queue=len(queue), run_timing=len(timing))
        if queue:
            self.holds.add("pending_review_queue")
        for rid in queue:
            if rid in runs:
                self.blocked.add(runs[rid]["task_id"])
            else:
                self.dispatch.add("orphan_review")
        for row in state.get("wave_checkpoints", {}).values():
            self.checkpoint(row, runs)

    def registries(self) -> None:
        # Keep the exact legacy metadata. None of these old cleanup cursors
        # can become a v2 deletion plan or evidence of completed recovery.
        for name in ("artifact-lifecycle.json", "cleanup/maintenance-archives.json",
                     "cleanup/worktree-maintenance.json", "cleanup/legacy-adoption.json",
                     "cleanup/run-history.json", "cleanup/state-files.json"):
            if present(self.root / ".ai-task" / name):
                self.metadata(name)
                self.counts["retained_registries"] += 1

    def publications(self) -> None:
        name = "cleanup/project-outputs.json"
        if not present(self.root / ".ai-task" / name):
            return
        data = _decode(self.metadata(name), self.deadline)
        migration_plan._version(data)
        for output in data["outputs"].values():
            root = _relative(output["root"])
            self.outputs.add(str(root))
            receipt = output.get("current_receipt")
            if receipt is not None:
                self.outputs.add(str(_relative(receipt["path"])))
            generations = output["generations"]
            _require(output["current_target"] in generations, "unknown legacy current generation")
            for path, row in generations.items():
                migration_copy._check(self.deadline)
                _require(_relative(path).parent == root and isinstance(row, dict), "unknown legacy output owner")
                self.counts["outputs"] += 1
                if "cleanup" in row:
                    self.counts["unfinished_outputs"] += 1
                    self.holds.add("interrupted_output_cleanup")


def inspect(root: Path, state: dict | None = None, *, deadline: float,
            state_path: Path | None = None, activated: int | None = None) -> dict:
    """Return a compact, reproducible decision. Never emit raw legacy data or select a journal."""
    report = _History(root, deadline, activated)
    blockers = []
    digest = ""
    try:
        migration_copy._check(deadline)
        _require((root / ".ai-task").resolve() == root / ".ai-task",
                 "invalid history source")
        raw = _raw(state_path or root / ".ai-task/state.json")
        digest = hashlib.sha256(raw).hexdigest()
        source = _decode(raw, deadline)
        _validate(source)
        if state is not None:
            _require(canonical_json(source) == canonical_json(state), "legacy state changed")
        report.attempts(source)
        report.alternates()
        report.registries()
        report.publications()
        migration_copy._check(deadline)
    except LifecycleError as exc:
        blockers.append(str(exc))
    except PermissionError:
        blockers.append(READ_DENIED)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
        blockers.append("cannot verify complete legacy history")
    return {
        "state_sha256": digest,
        "digest": hashlib.sha256(canonical_json([digest, report.hashes])).hexdigest(),
        "counts": dict(report.counts),
        "blocked_tasks": sorted(report.blocked),
        "output_roots": sorted(report.outputs),
        "dispatch_blockers": sorted(report.dispatch),
        "holds": sorted(report.holds | report.dispatch),
        "blockers": blockers,
    }
