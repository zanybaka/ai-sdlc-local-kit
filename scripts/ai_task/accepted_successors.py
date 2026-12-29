"""Retire superseded recovery ownership after an accepted successor exists."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from queue import Empty, Queue
from typing import Any

from ai_task._shared import now
from ai_task.artifacts import _registry as artifact_registry
from ai_task.artifacts import artifact_prune_keep_reasons
from ai_task.local_storage import (
    LocalStorageBoundReached,
    decode_evidence,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.maintenance_archives import detach_maintenance_archive_owner
from ai_task.policy import read_policy
from ai_task.preservation import _validate as validate_preservation
from ai_task.preservation import read_restore_payload
from ai_task.project_mode import require_legacy
from ai_task.retention import accepted_run, run_retention_state
from ai_task.run_history import _attempt_started, run_history_config
from ai_task.run_snapshots import load_run_snapshot
from ai_task.runs import (
    RUN_BRANCH_NAMESPACE,
    WorktreeBudgetReached,
    bounded_worktree_operations,
    run_branch_name,
    worktree_operation_timeout,
)
from ai_task.state import (
    _state_lock,
    _state_public_view,
    _write_json_atomic,
    load_state,
    state_path,
)
from ai_task.worktree_maintenance import (
    load_worktree_progress,
    worktree_inspection_reason,
)

_PROGRESS = ".ai-task/cleanup/accepted-successors.json"
_PRESERVATION_KINDS = ("index", "work", "results")
_PRESERVATION_RECORD = re.compile(r"[0-9a-f]{32}\.json")


def _git_refs(root: Path, prefix: str, deadline: float) -> list[dict[str, str]]:
    if time.monotonic() >= deadline:
        raise TimeoutError("accepted-successor cleanup deadline reached")
    completed = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname) %(objectname) %(symref)", prefix],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=max(0.001, deadline - time.monotonic()),
    )
    rows = []
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            raise ValueError(f"unsupported recovery ref in {prefix}")
        rows.append({"ref": parts[0], "oid": parts[1]})
    return rows


def _withdraw_refs(
    root: Path, refs: list[dict[str, str]], witness: tuple[str, str], *,
    marker: str | None = None, accepted_commit: str | None = None,
    confirm: Callable[[], None] | None = None,
) -> None:
    witness_ref, witness_oid = witness
    commands = [f"verify {witness_ref} {witness_oid}\n"]
    commands.extend(f"delete {row['ref']} {row['oid']}\n" for row in refs)
    if marker is not None:
        commands.append(f"create {marker} {accepted_commit}\n")
    refusal = f"release witness or recovery refs changed before retirement: {witness_ref}"
    worktree_operation_timeout()
    with subprocess.Popen(
        ["git", "update-ref", "--no-deref", "--stdin"], cwd=root,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as process:
        prepared: Queue[bool] = Queue(maxsize=1)

        def prepare() -> None:
            try:
                process.stdin.write("start\n" + "".join(commands) + "prepare\n")
                process.stdin.flush()
                status = process.stdout.readline() == "start: ok\n" and process.stdout.readline() == "prepare: ok\n"
            except OSError:
                status = False
            prepared.put(status)

        worker = threading.Thread(target=prepare, daemon=True)
        worker.start()
        try:
            if not prepared.get(timeout=worktree_operation_timeout()):
                raise ValueError(refusal)
            # Git's OID check also accepts a symbolic ref to the same object.
            # Check its type while the prepared transaction holds its lock.
            direct = subprocess.run(
                ["git", "symbolic-ref", "--quiet", witness_ref], cwd=root,
                capture_output=True, check=False, timeout=worktree_operation_timeout(),
            )
            if direct.returncode != 1:
                raise ValueError(refusal)
            if confirm is not None:
                confirm()
            output, _ = process.communicate("commit\n", timeout=worktree_operation_timeout())
            if process.returncode or output != "commit: ok\n":
                raise ValueError(refusal)
        except Empty as exc:
            raise WorktreeBudgetReached("release witness transaction reached its bound") from exc
        finally:
            if process.poll() is None:
                try:
                    if worker.is_alive():
                        raise WorktreeBudgetReached("release witness transaction is still preparing")
                    process.communicate("abort\n", timeout=worktree_operation_timeout())
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    process.terminate()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
            worker.join(timeout=1)


def _accepted_release_ref(root: Path, sha: str, deadline: float) -> tuple[str, str] | None:
    """Find a specific direct release ref and the observed commit it contains."""

    def inspect(*args: str) -> subprocess.CompletedProcess[str]:
        if time.monotonic() >= deadline:
            raise TimeoutError("accepted-successor cleanup deadline reached")
        return subprocess.run(
            ["git", *args],
            cwd=root,
            env={**os.environ, "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"},
            capture_output=True,
            text=True,
            check=False,
            timeout=max(0.001, deadline - time.monotonic()),
        )

    commit = inspect("cat-file", "-t", sha)
    if commit.returncode or commit.stdout.strip() != "commit":
        return None
    current = inspect("symbolic-ref", "--quiet", "HEAD")
    if current.returncode not in {0, 1}:
        return None
    branch = current.stdout.strip()
    prefixes = ["refs/remotes"]
    if branch.startswith("refs/heads/") and not branch.startswith(f"refs/heads/{RUN_BRANCH_NAMESPACE}"):
        prefixes.append(branch)
    reachable = inspect("for-each-ref", f"--contains={sha}", "--format=%(refname) %(objectname) %(symref)", *prefixes)
    if not reachable.returncode:
        for line in reachable.stdout.splitlines():
            worktree_operation_timeout()
            fields = line.split()
            if len(fields) == 2 and (fields[0] == branch or fields[0].startswith("refs/remotes/")):
                return fields[0], fields[1]
    return None


def _accepted_successors(state: dict[str, Any]) -> dict[str, tuple[dt.datetime, str]]:
    accepted: dict[str, tuple[dt.datetime, str]] = {}
    for run_id, run in state.get("runs", {}).items():
        if not isinstance(run, dict):
            continue
        task_id = str(run.get("task_id", ""))
        if not accepted_run(run) or not task_id:
            continue
        started = _attempt_started(run)
        if started is not None and (task_id not in accepted or started > accepted[task_id][0]):
            accepted[task_id] = (started, str(run_id))
    return accepted


def _protection_reason(
    state: dict[str, Any], run_id: str, run: dict[str, Any], successor_id: str
) -> str | None:
    if run_id == successor_id:
        return "accepted final remains compact"
    reason = run_retention_state(state, run_id).reason
    if reason:
        return reason
    marker = run.get("accepted_successor_run_id")
    if marker is not None and marker != successor_id:
        return "superseded attempt records a different accepted successor"
    return None


def _load_progress(root: Path) -> dict[str, Any]:
    path = root / _PROGRESS
    if not os.path.lexists(path):
        return {"version": 1, "runs": {}}
    value = json.loads(read_local_regular_file(path, 4 * 1024 * 1024))
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or not isinstance(value.get("runs"), dict)
        or not isinstance(value.get("cursor", ""), str)
    ):
        raise ValueError("unknown accepted-successor cleanup receipt")
    return value


def successor_prune_keep_reasons(root: Path) -> dict[str, str]:
    protected = {}
    reason = "accepted-successor retirement still owns this run"
    for run_id, plan in _load_progress(root)["runs"].items():
        if not isinstance(plan, dict) or plan.get("phase") not in (
            "planned", "preservation_retired", "refs_retired", "ownership_retired",
        ):
            continue
        protected[run_id] = reason
        successor_id = plan.get("successor_run_id")
        if isinstance(successor_id, str) and successor_id:
            protected[successor_id] = reason
    return protected


def accepted_successor_audit(
    root: Path,
    state: dict[str, Any],
    policy: dict[str, Any],
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
) -> dict[str, Any]:
    """Read-only bounded preview of accepted-successor ownership retirement."""
    if (
        not isinstance(max_entries, int)
        or not 1 <= max_entries <= 100000
        or not isinstance(max_seconds, (int, float))
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 30
    ):
        raise ValueError("accepted-successor bounds: 1..100000 entries and 0..30 seconds")
    config = run_history_config(policy)
    report: dict[str, Any] = {
        "enabled": config["retention_enabled"],
        "eligible": [],
        "protected": [],
        "complete": True,
        "lower_bound": False,
        "entries_scanned": 0,
        "next_action": (
            "continue `ai-task housekeeping --phase close`"
            if config["retention_enabled"]
            else "adopt or enable the project run-history policy"
        ),
    }
    if not config["retention_enabled"]:
        report["eligible_count"] = 0
        return report
    deadline = time.monotonic() + max_seconds
    successors = _accepted_successors(state)
    runs = {
        str(run_id): run
        for run_id, run in state.get("runs", {}).items()
        if isinstance(run, dict)
    }
    artifact_protection = artifact_prune_keep_reasons(root, runs)
    durable_commits: dict[str, bool] = {}
    progress = None
    worktree_rows = None
    worktree_error = None
    for run_id, run in sorted(state.get("runs", {}).items()):
        if report["entries_scanned"] >= max_entries or time.monotonic() >= deadline:
            report["complete"] = False
            break
        report["entries_scanned"] += 1
        if not isinstance(run, dict):
            report["protected"].append(
                {"run_id": str(run_id), "reason": "unknown run metadata"}
            )
            continue
        task_id = str(run.get("task_id", ""))
        successor = successors.get(task_id)
        if successor is None:
            continue
        successor_started, successor_id = successor
        if successor_id == run_id:
            continue
        reason = _protection_reason(state, str(run_id), run, successor_id)
        reason = reason or artifact_protection.get(str(run_id))
        started = _attempt_started(run)
        if reason is None and (started is None or started >= successor_started):
            reason = "no strictly newer accepted attempt"
        if (
            reason is None and run.get("recovery_retired_at")
            and run.get("accepted_successor_run_id") == successor_id
        ):
            if progress is None:
                progress = _load_progress(root)
            saved = progress["runs"].get(run_id)
            if not isinstance(saved, dict) or saved.get("phase") != "ownership_retired":
                continue
        if reason is None:
            if worktree_rows is None:
                try:
                    worktree_rows = load_worktree_progress(root)["runs"]
                except (OSError, ValueError, TypeError) as exc:
                    worktree_rows, worktree_error = {}, str(exc)
            row = worktree_rows.get(run_id, {})
            if worktree_error or not isinstance(row, dict):
                reason = worktree_error or "invalid worktree maintenance owner row"
            elif _checkpoint_pending(row):
                reason = worktree_inspection_reason(row, checkout_present=False) or (
                    "capture checkpoint must finish bounded retirement first"
                )
        if reason is None:
            commit = runs[successor_id]["accepted_commit"]["sha"]
            try:
                if commit not in durable_commits:
                    durable_commits[commit] = _accepted_release_ref(root, commit, deadline) is not None
            except (TimeoutError, subprocess.TimeoutExpired):
                report["complete"] = False
                break
            if not durable_commits[commit]:
                reason = "accepted commit has no independent release ref"
        if reason:
            report["protected"].append({"run_id": str(run_id), "reason": reason})
        else:
            report["eligible"].append(
                {
                    "run_id": str(run_id),
                    "task_id": task_id,
                    "successor_run_id": successor_id,
                }
            )
    report["lower_bound"] = not report["complete"]
    report["eligible_count"] = len(report["eligible"])
    return report


def _preservation_paths(root: Path, run_id: str) -> list[Path]:
    directory = root / ".ai-task/preserved" / run_id
    if not os.path.lexists(directory):
        return []
    if not stat.S_ISDIR(require_local_metadata(directory.parent).st_mode) or not stat.S_ISDIR(
        require_local_metadata(directory).st_mode
    ):
        raise ValueError("preservation owner directory is not a local directory")
    paths = []
    for path in directory.iterdir():
        worktree_operation_timeout(1)
        if not _PRESERVATION_RECORD.fullmatch(path.name):
            raise ValueError("unknown data in preservation owner directory")
        paths.append(path)
    return sorted(paths)


def _preservation_record(
    root: Path, run_id: str, path: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    worktree_operation_timeout()
    payload = read_restore_payload(root, path)
    record = decode_evidence(payload)
    if not isinstance(record, dict) or record.get("run_id") != run_id:
        raise ValueError("preservation record owner mismatch")
    expected_ref = f"refs/ai-task/preserved/{run_id}/{path.stem}"
    if record.get("ref") != expected_ref:
        raise ValueError("preservation record ref mismatch")
    return record, {
        "path": path.relative_to(root).as_posix(),
        "ref": expected_ref,
        "record_sha256": hashlib.sha256(payload).hexdigest(),
        "refs": [
            {"ref": f"{expected_ref}/{kind}", "oid": record[f"{kind}_commit"]}
            for kind in _PRESERVATION_KINDS
        ],
    }


def _prove_preservation(
    root: Path, run_id: str, path: Path, record: dict[str, Any], context: str, deadline: float,
) -> Callable[[], None]:
    try:
        confirm = validate_preservation(
            root, record, deadline=deadline, published_path=path,
            object_progress_path=root / ".ai-task/runs" / run_id / f"successor-object-proof-{path.stem}.json",
            object_progress_context=context,
        )
    except (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired) as exc:
        raise WorktreeBudgetReached(f"{path.name}: {exc}") from exc
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise ValueError(f"{path.name}: {exc}") from exc
    if confirm is None:
        raise ValueError(f"{path.name}: published restore object proof was not established")
    return confirm


def _plan_preservation(
    root: Path, run_id: str, deadline: float,
) -> list[dict[str, Any]]:
    prefix = f"refs/ai-task/preserved/{run_id}"
    paths = _preservation_paths(root, run_id)
    known = {f"{prefix}/{path.stem}/{kind}" for path in paths for kind in _PRESERVATION_KINDS}
    actual = {row["ref"]: row["oid"] for row in _git_refs(root, prefix, deadline)}
    if actual.keys() != known:
        raise ValueError("unknown, missing or changed preservation refs")
    records = []
    for path in paths:
        _, item = _preservation_record(root, run_id, path)
        if any(actual[row["ref"]] != row["oid"] for row in item["refs"]):
            raise ValueError(f"preservation refs changed: {path.name}")
        records.append(item)
    return records


def _plan_snapshot(
    root: Path, run_id: str, run: dict[str, Any], deadline: float
) -> dict[str, str] | None:
    ref = f"refs/ai-task/snapshots/{run_id}/scope-pre"
    refs = _git_refs(root, f"refs/ai-task/snapshots/{run_id}", deadline)
    guard = run.get("scope_guard")
    manifest_rel = (
        guard.get("snapshot_manifest")
        if isinstance(guard, dict) and isinstance(guard.get("snapshot_manifest"), str)
        else None
    )
    if not refs and manifest_rel is None:
        return None
    if len(refs) != 1 or refs[0]["ref"] != ref or manifest_rel is None:
        raise ValueError("snapshot ref and manifest ownership disagree")
    manifest = load_run_snapshot(root, manifest_rel)
    if manifest.get("run_id") != run_id or manifest.get("ref") != ref:
        raise ValueError("snapshot manifest owner mismatch")
    return {"manifest": manifest_rel, "ref": ref, "oid": str(manifest["tree"])}


def _plan_artifacts(
    root: Path, run_id: str, deadline: float
) -> tuple[dict[str, Any], list[dict[str, str]], dict[str, Any], list[dict[str, str]]]:
    registry = artifact_registry(root)
    if run_id in registry.get("pins", []):
        raise ValueError("run artifacts are explicitly pinned")
    removable: dict[str, Any] = {}
    allowed_refs: set[str] = set()
    retained_refs: set[str] = set()
    retained: dict[str, Any] = {}
    for path, item in registry["items"].items():
        if not isinstance(item, dict) or item.get("run_id") != run_id:
            continue
        if item.get("kind") == "protected":
            raise ValueError("protected run artifact remains")
        if item.get("kind") not in {"temporary", "preserved"}:
            raise ValueError("unknown run artifact kind")
        target = root / path
        if item.get("kind") == "temporary" and (target.exists() or target.is_symlink()):
            retained[path] = item
            # Scratch expiry is independent of recovery retirement. Keep its
            # producer proof until artifact cleanup, avoiding a circular gate.
            source_ref = item.get("source_ref")
            if isinstance(source_ref, str):
                allowed_refs.add(source_ref)
                retained_refs.add(source_ref)
            continue
        if item.get("kind") == "preserved" and not Path(path).is_relative_to(
            Path(".ai-task/preserved") / run_id
        ):
            raise ValueError("preserved artifact owner mismatch")
        source_ref = item.get("source_ref")
        if isinstance(source_ref, str):
            allowed_refs.add(source_ref)
        removable[path] = item
    refs = _git_refs(root, f"refs/ai-task/artifacts/{run_id}", deadline)
    for row in refs:
        if row["ref"] not in allowed_refs and not re.fullmatch(
            rf"refs/ai-task/artifacts/{re.escape(run_id)}/(?:scope-base|legacy-scope/[0-9a-f]{{40,64}})",
            row["ref"],
        ):
            raise ValueError("unknown run artifact ref")
    return removable, [row for row in refs if row["ref"] not in retained_refs], retained, [row for row in refs if row["ref"] in retained_refs]


def _require_branch_without_checkout(root: Path, ref: str, deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError("accepted-successor cleanup deadline reached")
    completed = subprocess.run(
        ["git", "worktree", "list", "--porcelain", "-z"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
        timeout=max(0.001, deadline - time.monotonic()),
    )
    if f"branch {ref}" in completed.stdout.split("\0"):
        raise ValueError(f"superseded branch is checked out: {ref}")


def _plan_branch(root: Path, run: dict[str, Any], deadline: float) -> dict[str, str] | None:
    branch = run_branch_name(run)
    if not branch:
        return None
    ref = f"refs/heads/{branch}"
    refs = _git_refs(root, ref, deadline)
    if not refs:
        return None
    if len(refs) != 1 or refs[0]["ref"] != ref:
        raise ValueError("run branch ownership is ambiguous")
    _require_branch_without_checkout(root, ref, deadline)
    return refs[0]


def _checkpoint_pending(row: dict[str, Any]) -> bool:
    return bool(row.get("checkpoint") or row.get("superseded"))


def _checkpoint_barrier(root: Path, run_id: str) -> bool:
    row = load_worktree_progress(root)["runs"].get(run_id)
    if isinstance(row, dict) and _checkpoint_pending(row):
        raise ValueError("capture checkpoint must finish bounded retirement first")
    return isinstance(row, dict)


def _retire_worktree_progress(root: Path, run_id: str) -> None:
    path = root / ".ai-task/cleanup/worktree-maintenance.json"
    if not path.exists():
        return
    require_local_metadata(path)
    if path.is_symlink() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("unsupported worktree maintenance progress")
    progress = json.loads(path.read_text())
    if not isinstance(progress, dict) or not isinstance(progress.get("runs"), dict):
        raise TypeError("unknown worktree maintenance progress")
    row = progress["runs"].get(run_id)
    if row is None:
        return
    if not isinstance(row, dict) or row.get("checkpoint") or row.get("superseded"):
        raise ValueError("capture checkpoint ownership changed before retirement")
    del progress["runs"][run_id]
    _write_json_atomic(path, progress)


def _make_plan(
    root: Path,
    run_id: str,
    run: dict[str, Any],
    successor_id: str,
    owners: dict[str, Any],
    deadline: float,
) -> dict[str, Any]:
    worktree_progress = _checkpoint_barrier(root, run_id)
    artifacts, artifact_refs, retained, retained_refs = _plan_artifacts(root, run_id, deadline)
    return {
        "run_id": run_id,
        "task_id": str(run.get("task_id", "")),
        "successor_run_id": successor_id,
        "phase": "planned",
        "planned_at": now(),
        "owners": owners,
        "transaction_id": uuid.uuid4().hex,
        "preservation": _plan_preservation(root, run_id, deadline),
        "snapshot": _plan_snapshot(root, run_id, run, deadline),
        "artifact_paths": list(artifacts),
        "artifact_items": artifacts,
        "artifact_refs": artifact_refs,
        "retained_artifacts": retained,
        "retained_artifact_refs": retained_refs,
        "branch": _plan_branch(root, run, deadline),
        "worktree_progress": worktree_progress,
    }


def _checked_refs(root: Path, prefix: str, expected: list[dict[str, str]], deadline: float) -> set[str]:
    allowed = {row["ref"]: row["oid"] for row in expected}
    present = set()
    for row in _git_refs(root, prefix, deadline):
        if allowed.get(row["ref"]) != row["oid"]:
            raise ValueError(f"new or changed recovery ref: {row['ref']}")
        present.add(row["ref"])
    return present


def _check_preservation_record(
    root: Path, run_id: str, path: Path, planned: dict[str, Any],
) -> dict[str, Any]:
    record, actual = _preservation_record(root, run_id, path)
    if any(
        planned.get(key) != value for key, value in actual.items()
        if key != "record_sha256" or key in planned
    ):
        raise ValueError(f"preservation record changed after planning: {path.name}")
    return record


def _marker_name(plan: dict[str, Any], operation: str) -> str:
    return f"refs/ai-task/retirements/{plan['run_id']}/{plan['transaction_id']}/{operation}"


def _transaction_markers(
    root: Path, plan: dict[str, Any], accepted_commit: str, deadline: float,
) -> set[str]:
    operations = ["owned-refs", *(Path(row["path"]).stem for row in plan["preservation"])]
    expected = [{"ref": _marker_name(plan, operation), "oid": accepted_commit} for operation in operations]
    return _checked_refs(root, f"refs/ai-task/retirements/{plan['run_id']}", expected, deadline)


def _revalidate_preservation(
    root: Path, plan: dict[str, Any], markers: set[str], deadline: float,
) -> set[str]:
    run_id = plan["run_id"]
    prefix = f"refs/ai-task/preserved/{run_id}"
    rows = plan["preservation"]
    directory = Path(".ai-task/preserved") / run_id
    for row in rows:
        path = Path(row["path"])
        ref = f"{prefix}/{path.stem}"
        if (
            path.parent != directory or not _PRESERVATION_RECORD.fullmatch(path.name)
            or row["ref"] != ref
            or [entry["ref"] for entry in row["refs"]] != [f"{ref}/{kind}" for kind in _PRESERVATION_KINDS]
        ):
            raise ValueError("preservation retirement plan has foreign record or ref ownership")
    planned_refs = [ref for row in rows for ref in row["refs"]]
    present_refs = _checked_refs(root, prefix, planned_refs, deadline)
    paths = {path.relative_to(root).as_posix(): path for path in _preservation_paths(root, run_id)}
    if plan.get("phase") != "planned":
        if paths or present_refs:
            raise ValueError("preservation ownership reappeared after retirement")
        return present_refs
    if paths.keys() - {row["path"] for row in rows}:
        raise ValueError("new preservation record after planning")
    for row in rows:
        worktree_operation_timeout()
        relative = row["path"]
        path = paths.get(relative)
        if path is not None:
            _check_preservation_record(root, run_id, path, row)
        expected = {ref["ref"] for ref in row["refs"]}
        remaining = expected & present_refs
        if _marker_name(plan, Path(relative).stem) in markers:
            if remaining:
                raise ValueError(f"preservation refs reappeared after retirement: {relative}")
        elif "record_sha256" in row and (path is None or remaining != expected):
            raise ValueError(f"preservation record or refs missing after planning: {relative}")
    return present_refs


def _owned_refs(plan: dict[str, Any]) -> list[dict[str, str]]:
    return [
        *plan.get("artifact_refs", []),
        *(row for row in (plan.get("snapshot"), plan.get("branch")) if isinstance(row, dict)),
    ]


def _revalidate_plan(root: Path, plan: dict[str, Any], branch_name: str, deadline: float) -> set[str]:
    """Reject ownership added or changed after the durable plan was written."""

    run_id = str(plan["run_id"])
    phase = plan.get("phase")
    refs_retired = phase in {"refs_retired", "ownership_retired"}
    snapshot = plan.get("snapshot")
    present = _checked_refs(
        root, f"refs/ai-task/snapshots/{run_id}",
        [snapshot] if isinstance(snapshot, dict) and not refs_retired else [], deadline,
    )
    artifact_refs = [] if refs_retired else plan.get("artifact_refs", [])
    present |= _checked_refs(
        root, f"refs/ai-task/artifacts/{run_id}", [*artifact_refs, *plan.get("retained_artifact_refs", [])], deadline,
    )
    branch = plan.get("branch")
    if isinstance(branch, dict):
        present |= _checked_refs(root, branch["ref"], [] if refs_retired else [branch], deadline)
        _require_branch_without_checkout(root, branch["ref"], deadline)
    elif branch_name:
        _checked_refs(root, f"refs/heads/{branch_name}", [], deadline)
    if _checkpoint_barrier(root, run_id) and not plan.get("worktree_progress"):
        raise ValueError("new worktree maintenance ownership after planning")
    registry = artifact_registry(root)
    if run_id in registry.get("pins", []):
        raise ValueError("run artifacts were pinned after cleanup planning")
    planned_paths = set(plan.get("artifact_paths", []))
    retained = plan.get("retained_artifacts", {})
    for path, item in retained.items():
        if registry["items"].get(path) != item:
            raise ValueError("temporary artifact changed during recovery retirement")
    current_paths = {
        path
        for path, item in registry["items"].items()
        if isinstance(item, dict) and item.get("run_id") == run_id
    }
    owned = current_paths - set(retained)
    if phase == "ownership_retired" and owned:
        raise ValueError("new run artifact ownership after cleanup retirement")
    if phase == "refs_retired":
        # The atomic registry write may have finished before the phase receipt.
        changed = not owned <= planned_paths
    else:
        changed = phase != "ownership_retired" and owned != planned_paths
    if changed:
        raise ValueError("run artifact ownership changed after cleanup planning")
    original_items = plan.get("artifact_items", {})
    for path in planned_paths:
        current = registry["items"].get(path)
        if current is None:
            continue
        if path not in owned or current.get("kind") == "protected":
            raise ValueError("run artifact ownership or protection changed after planning")
        if path in original_items and current != original_items[path]:
            raise ValueError("run artifact changed after cleanup planning")
    return present & {ref["ref"] for ref in _owned_refs(plan)}


def _save_plan(root: Path, progress: dict[str, Any], plan: dict[str, Any]) -> None:
    runs = {**progress["runs"], plan["run_id"]: dict(plan)}
    _write_json_atomic(root / _PROGRESS, {**progress, "runs": runs})
    progress["runs"] = runs


def _retire_preservation(
    root: Path, plan: dict[str, Any], present: set[str], context: str,
    witness: tuple[str, str], accepted_commit: str, deadline: float,
) -> None:
    run_id = plan["run_id"]
    for planned in plan["preservation"]:
        path = root / planned["path"]
        refs = [row for row in planned["refs"] if row["ref"] in present]
        confirm = None
        if refs and "record_sha256" in planned:
            record = _check_preservation_record(root, run_id, path, planned)
            confirm = _prove_preservation(root, run_id, path, record, context, deadline)
        if refs:
            try:
                _withdraw_refs(
                    root, refs, witness, marker=_marker_name(plan, path.stem),
                    accepted_commit=accepted_commit, confirm=confirm,
                )
            except WorktreeBudgetReached as exc:
                raise WorktreeBudgetReached(f"{path.name}: {exc}") from exc
        if os.path.lexists(path):
            _check_preservation_record(root, run_id, path, planned)
            path.unlink()
    directory = root / ".ai-task/preserved" / run_id
    if os.path.lexists(directory):
        if _preservation_paths(root, run_id):
            raise ValueError("unknown preservation data remains")
        directory.rmdir()


def _retire_artifact_registry(root: Path, run_id: str, plan: dict[str, Any]) -> None:
    registry = artifact_registry(root)
    for path in plan["artifact_paths"]:
        item = registry["items"].get(path)
        if item is None:
            continue
        if not isinstance(item, dict) or item.get("run_id") != run_id:
            raise ValueError("artifact registry owner changed before retirement")
        target = root / path
        if target.exists() or target.is_symlink():
            raise ValueError("run artifact still exists after recovery retirement")
        del registry["items"][path]
    _write_json_atomic(root / ".ai-task/artifact-lifecycle.json", registry)


def _owner_binding(run: dict[str, Any], successor: dict[str, Any]) -> dict[str, Any]:
    guard = run.get("scope_guard")
    return {
        "predecessor": {
            "id": run.get("id"),
            "task": run.get("task_id"),
            "attempt": run.get("created_at") or run.get("started_at"),
            "status": run.get("status"),
            "verdict": run.get("verdict"),
            "branch": run_branch_name(run),
            "snapshot": guard.get("snapshot_manifest") if isinstance(guard, dict) else None,
        },
        "successor": {
            "id": successor.get("id"),
            "task": successor.get("task_id"),
            "attempt": successor.get("created_at") or successor.get("started_at"),
            "commit": successor["accepted_commit"]["sha"],
        },
    }


def _retire_one(
    root: Path,
    state: dict[str, Any],
    progress: dict[str, Any],
    run_id: str,
    successor_id: str,
    deadline: float,
) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError("invalid predecessor run id")
    run = state["runs"][run_id]
    successor = state["runs"][successor_id]
    accepted_commit = successor["accepted_commit"]["sha"]
    saved = progress["runs"].get(run_id)
    owners = _owner_binding(run, successor)
    already_retired = (
        isinstance(saved, dict) and saved.get("phase") == "ownership_retired"
        and run.get("recovery_retired_at") and run.get("accepted_successor_run_id") == successor_id
    )
    if already_retired and run.get("worktree_branch") is None and isinstance(saved.get("owners"), dict):
        # The state write clears the explicitly recorded branch.
        owners["predecessor"]["branch"] = saved["owners"]["predecessor"]["branch"]
    context = hashlib.sha256(json.dumps([successor_id, owners], sort_keys=True).encode()).hexdigest()
    witness = _accepted_release_ref(root, accepted_commit, deadline)
    if witness is None:
        raise ValueError("accepted commit has no independent release ref")
    if saved is None:
        plan = _make_plan(root, run_id, run, successor_id, owners, deadline)
    elif not isinstance(saved, dict) or saved.get("run_id") != run_id or saved.get("phase") not in {
        "planned", "preservation_retired", "refs_retired", "ownership_retired",
    }:
        raise ValueError("unknown accepted-successor retirement plan")
    else:
        plan = dict(saved)
    if plan.get("successor_run_id") != successor_id:
        raise ValueError("accepted successor changed during recovery retirement")
    if plan.get("task_id") != run.get("task_id") or plan.get("owners", owners) != owners:
        raise ValueError("predecessor or accepted successor changed during recovery retirement")
    if "transaction_id" not in plan:
        plan["transaction_id"] = uuid.uuid4().hex
    if not re.fullmatch(r"[0-9a-f]{32}", plan["transaction_id"]):
        raise ValueError("unknown accepted-successor transaction identity")
    if saved is None or "transaction_id" not in saved:
        _save_plan(root, progress, plan)
    markers = _transaction_markers(root, plan, accepted_commit, deadline)
    owned_present = _revalidate_plan(root, plan, run_branch_name(run), deadline)
    present = _revalidate_preservation(root, plan, markers, deadline)
    owned_refs = _owned_refs(plan)
    owned_marker = _marker_name(plan, "owned-refs")
    if plan["phase"] in {"planned", "preservation_retired"}:
        if owned_marker in markers and (owned_present or plan["phase"] == "planned"):
            raise ValueError("unexpected owned refs after retirement")
        if (
            "owners" in plan and owned_marker not in markers
            and owned_present != {ref["ref"] for ref in owned_refs}
        ):
            raise ValueError("planned owned refs missing without a retirement receipt")
    if plan.get("phase") == "planned":
        _retire_preservation(root, plan, present, context, witness, accepted_commit, deadline)
        plan["phase"] = "preservation_retired"
        _save_plan(root, progress, plan)
    if plan.get("phase") == "preservation_retired":
        branch = plan.get("branch")
        refs = [ref for ref in owned_refs if ref["ref"] in owned_present]
        if refs:
            def confirm_branch() -> None:
                if isinstance(branch, dict):
                    _require_branch_without_checkout(root, branch["ref"], deadline)

            _withdraw_refs(
                root, refs, witness, marker=owned_marker,
                accepted_commit=accepted_commit, confirm=confirm_branch,
            )
        plan["phase"] = "refs_retired"
        _save_plan(root, progress, plan)
    if plan.get("phase") == "refs_retired":
        worktree_operation_timeout()
        _retire_artifact_registry(root, run_id, plan)
        if plan.get("worktree_progress"):
            _retire_worktree_progress(root, run_id)
        plan["detached_markers"] = detach_maintenance_archive_owner(
            root, run_id=run_id, task_id=str(run.get("task_id", ""))
        )
        plan["phase"] = "ownership_retired"
        _save_plan(root, progress, plan)
    if plan.get("phase") == "ownership_retired":
        _revalidate_plan(root, plan, run_branch_name(run), deadline)
        markers = _transaction_markers(root, plan, accepted_commit, deadline)
        _revalidate_preservation(root, plan, markers, deadline)
        if markers:
            _withdraw_refs(root, [{"ref": ref, "oid": accepted_commit} for ref in sorted(markers)], witness)
        if not already_retired:
            updated = {**run, "accepted_successor_run_id": successor_id, "recovery_retired_at": now()}
            updated.pop("worktree_branch", None)
            runs = {**state["runs"], run_id: updated}
            _write_json_atomic(state_path(root), _state_public_view({**state, "runs": runs}))
            state["runs"] = runs
        plan["phase"] = "finalized"
        plan["finalized_at"] = now()
        _save_plan(root, progress, plan)


def maintain_accepted_successors(
    root: Path,
    policy: dict[str, Any] | None = None,
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
    max_runs: int = 1,
) -> dict[str, Any]:
    """Retire bounded superseded ownership under an enabled project policy."""
    require_legacy(root)
    if not isinstance(max_runs, int) or not 1 <= max_runs <= 100:
        raise ValueError("accepted-successor max-runs must be 1..100")
    policy = policy or read_policy(root)
    deadline = time.monotonic() + max_seconds
    with _state_lock(root, timeout_seconds=min(1, max_seconds)):
        from ai_task.state_files import require_safe_state_ownership

        require_safe_state_ownership(root, action="accepted-successor cleanup")
        state = load_state(root)
        audit = accepted_successor_audit(
            root,
            state,
            policy,
            max_entries=max_entries,
            max_seconds=max(0.001, deadline - time.monotonic()),
        )
        progress = _load_progress(root)
        cursor = progress.get("cursor", "")
        eligible = audit["eligible"]
        ordered = [row for row in eligible if row["run_id"] > cursor] + [
            row for row in eligible if row["run_id"] <= cursor
        ]
        retired: list[str] = []
        retained: list[dict[str, str]] = []
        resumable: list[dict[str, str]] = []
        with bounded_worktree_operations(deadline - time.monotonic(), max_entries):
            for row in ordered[:max_runs]:
                if time.monotonic() >= deadline:
                    break
                run_id = row["run_id"]
                progress["cursor"] = run_id
                _write_json_atomic(root / _PROGRESS, progress)
                try:
                    _retire_one(root, state, progress, run_id, row["successor_run_id"], deadline)
                    retired.append(run_id)
                except (TimeoutError, WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired) as exc:
                    resumable.append({"run_id": run_id, "reason": str(exc)})
                    break  # Continue with the next owner on the next bounded pass.
                except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
                    retained.append({"run_id": run_id, "reason": str(exc)})
        pending = max(0, audit["eligible_count"] - len(retired))
        return {
            **audit,
            "retired": retired,
            "retired_count": len(retired),
            "retained": retained,
            "resumable": resumable,
            "pending": pending,
            "receipt": _PROGRESS,
        }
