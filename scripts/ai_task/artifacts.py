"""Bounded retention of declared reproducible temporary data.

No call from status or finalize. Records, receipts and unknown data stay put.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from ai_task._shared import die, pid_alive
from ai_task.local_storage import (
    decode_evidence,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.project_mode import LifecycleError, Project, require_legacy
from ai_task.retention import run_retention_state
from ai_task.state import (
    _write_json_atomic,
    load_state,
    require_initialized,
    selected_root,
)

_REGISTRY = ".ai-task/artifact-lifecycle.json"
_PACKAGE_PRODUCER = "workspace-package-v1"
_TERMINAL_GRACE_PRODUCERS = {"scope-pre-v1", "legacy-scope-pre-v1", _PACKAGE_PRODUCER}


def workspace_package_identity(path: Path) -> tuple[os.stat_result, list[int]]:
    info = require_local_metadata(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("package scratch must be a local regular archive")
    return info, [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def workspace_package_paths(run_id: str, attempt: str, check: str) -> tuple[str, str]:
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", run_id)
        or not all(re.fullmatch(r"[0-9a-f]{64}", part) for part in (attempt, check))
    ):
        raise ValueError("invalid package run, attempt or check identity")
    owner = f".ai-task/runs/{run_id}"
    return (
        f"{owner}/tmp/worker-packages/{attempt}/{check}.archive",
        f"{owner}/workspace-checks/{attempt}/{check}.json",
    )


def register_workspace_package(
    root: Path, run_id: str, attempt: str, check: str, identity: list[int],
) -> None:
    """Publish an already admitted package and durable receipt under the state lock."""
    require_legacy(root)
    relative, receipt = workspace_package_paths(run_id, attempt, check)
    registry = _registry(root)
    items = registry["items"]
    row = {
        "run_id": run_id, "kind": "temporary", "reproducible": True,
        "duplicate_of": None, "producer": _PACKAGE_PRODUCER, "attempt": attempt,
        "check": check, "archive_identity": identity,
        "receipt_sha256": hashlib.sha256(read_local_regular_file(_safe_path(root, receipt), 65536)).hexdigest(),
    }
    if relative in items:
        existing = items[relative]
        if not isinstance(existing, dict) or any(existing.get(key) != value for key, value in row.items()):
            raise ValueError("package artifact registration already has a different owner or receipt")
        return  # Keep the original expiry on an interrupted handoff retry.
    if any(Path(relative).is_relative_to(other) or Path(other).is_relative_to(relative) for other in items):
        raise ValueError("package artifact conflicts with an existing registration")
    expiry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)
    items[relative] = {**row, "expires_at": expiry.isoformat()}
    _write_json_atomic(root / _REGISTRY, registry)


def _validate_workspace_package(root: Path, path: str, item: dict[str, Any]) -> None:
    parts = [item.get(key) for key in ("run_id", "attempt", "check")]
    if not all(isinstance(part, str) for part in parts):
        raise ValueError("unknown package artifact ownership")
    relative, receipt = workspace_package_paths(*parts)
    if path != relative:
        raise ValueError("package artifact path does not match the producer receipt")
    if hashlib.sha256(read_local_regular_file(_safe_path(root, receipt), 65536)).hexdigest() != item.get("receipt_sha256"):
        raise ValueError("package artifact receipt changed")
    info, identity = workspace_package_identity(_safe_path(root, path))
    if info.st_nlink != 1 or identity != item.get("archive_identity"):
        raise ValueError("package scratch changed; retain for inspection")


def register_scope_artifacts(
    root: Path, state: dict[str, Any], run: dict[str, Any], policy: dict[str, Any],
    run_cwd: Path,
) -> None:
    """Pin a committed baseline before declaring its identical scratch copies.

    Dirty launch inputs are unique evidence and are deliberately not registered.
    This producer never interprets arbitrary tmp contents as disposable.
    """
    require_legacy(root)
    guard = run.get("scope_guard", {})
    directory = guard.get("snapshot_dir")
    if directory != "tmp/scope-pre":
        return
    from ai_task.local_storage import require_local_git

    deadline = time.monotonic() + 3
    require_local_git(root, deadline=deadline, checkout=run_cwd if run_cwd != root else None)

    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=run_cwd, timeout=max(.001, deadline - time.monotonic()),
            stderr=subprocess.DEVNULL,
        ).decode().strip()

    base = git("rev-parse", "HEAD")
    ref = f"refs/ai-task/artifacts/{run['id']}/scope-base"
    registry = _registry(root)
    for relative in guard.get("captured", [])[:256]:
        if time.monotonic() >= deadline:
            break
        path = f"{run['run_dir']}/{directory}/{relative}"
        target = _safe_path(root, path)
        require_local_metadata(target)
        try:
            blob = git("rev-parse", f"{base}:{relative}")
            if git("hash-object", "--no-filters", str(target)) != blob:
                continue
        except subprocess.CalledProcessError:
            continue
        # Expected-old-value publication never replaces another owner's ref.
        existing = subprocess.run(
            ["git", "rev-parse", "--verify", ref], cwd=run_cwd,
            capture_output=True, text=True, timeout=max(.001, deadline-time.monotonic()),
            check=False,
        )
        if existing.returncode == 0:
            if existing.stdout.strip() != base:
                raise ValueError("scope baseline ref changed")
        else:
            git("update-ref", ref, base, "")
        if any(Path(path).is_relative_to(other) or Path(other).is_relative_to(path) for other in registry["items"]):
            continue  # producer retries never unpin or reset an operator choice
        expiry = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=24)
        registry["items"][path] = {
            "run_id": run["id"], "kind": "temporary", "reproducible": True,
            "expires_at": expiry.isoformat(), "duplicate_of": None,
            "producer": "scope-pre-v1", "source_ref": ref, "source_commit": base,
            "source_path": relative, "source_blob": blob,
        }
    _write_json_atomic(root / _REGISTRY, registry)


def _registry(root: Path) -> dict[str, Any]:
    path = _safe_path(root, _REGISTRY)
    if not path.exists():
        return {"version": 1, "items": {}, "pins": []}
    value = json.loads(read_local_regular_file(path, 4 * 1024 * 1024))
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or not isinstance(value.get("items"), dict)
        or not isinstance(value.get("pins"), list)
    ):
        raise ValueError("unknown artifact metadata; retain it for inspection")
    return value


def _safe_path(root: Path, relative: str, *, allow_leaf_symlink: bool = False) -> Path:
    path = Path(relative)
    if (
        not relative
        or path.is_absolute()
        or ".." in path.parts
        or path.as_posix() != relative
    ):
        raise ValueError("artifact path must be a canonical repository-relative path")
    target = root / path
    for parent in (target, *target.parents):
        if parent == root:
            break
        if parent == target and allow_leaf_symlink:
            continue
        if parent.is_symlink():
            raise ValueError("symlinked artifact paths are protected")
    return target


def _timestamp(raw: str) -> dt.datetime:
    value = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("expiry must include a timezone")
    return value.astimezone(dt.timezone.utc)


def _run_reason(root: Path, state: dict[str, Any], run_id: str) -> str | None:
    resolved = run_retention_state(state, run_id)
    if resolved.reason:
        return resolved.reason
    run = state["runs"][run_id]
    if run.get("status") not in {"done", "dry_run"} and not resolved.accepted_superseded:
        return "recovery-owned run has no retired accepted successor"
    receipt = root / ".ai-task/runs" / str(run.get("id", "")) / "worktree-creation.json"
    if os.path.lexists(receipt):
        try:
            data = json.loads(read_local_regular_file(receipt, 16384))
        except (OSError, ValueError):
            return "creation recovery receipt requires inspection"
        if not isinstance(data, dict) or data.get("phase") not in {
            "ready",
            "rolled_back",
        }:
            return "creation recovery receipt requires inspection"
    return None


def _protected_runs(registry: dict[str, Any]) -> set[str]:
    return set(registry["pins"]) | {
        item["run_id"]
        for item in registry["items"].values()
        if isinstance(item, dict)
        and item.get("kind") == "protected"
        and isinstance(item.get("run_id"), str)
    }


def artifact_prune_keep_reasons(root: Path, runs: dict[str, Any]) -> dict[str, str]:
    """Read protection metadata once for an entire explicit prune selection."""
    try:
        protected = _protected_runs(_registry(root))
    except (ValueError, OSError, TypeError):
        return dict.fromkeys(runs, "unknown artifact metadata")
    return {
        run_id: "pinned/protected/pending acceptance"
        for run_id, run in runs.items()
        if run_id in protected
        or pid_alive(run.get("pid"))
        or any(run.get(key) for key in ("pinned", "protected", "pending_acceptance"))
    }


def artifact_prune_keep_reason(
    root: Path, run: dict[str, Any], run_id: str
) -> str | None:
    return artifact_prune_keep_reasons(root, {run_id: run}).get(run_id)


def register_artifact(
    root: Path,
    state: dict[str, Any],
    *,
    run_id: str,
    path: str,
    kind: str,
    expires_at: str | None = None,
    reproducible: bool = False,
    duplicate_of: str | None = None,
) -> None:
    require_legacy(root)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError("invalid run id")
    run = state.get("runs", {}).get(run_id)
    if run is None:
        raise ValueError("run not found")
    target = _safe_path(root, path)
    if not (target.is_file() or target.is_dir()):
        raise ValueError(
            "register regular files or explicitly reproducible temporary subtrees"
        )
    if kind not in {"temporary", "preserved", "protected"}:
        raise ValueError("unknown artifact kind")
    if kind == "preserved":
        expected = Path(".ai-task/preserved") / run_id
        if target.parent != root / expected or target.suffix != ".json":
            raise ValueError("expected this run's preserved JSON")
        if not duplicate_of:
            raise ValueError("preserved expiry needs a separate surviving duplicate")
        _duplicate(root, path, duplicate_of)
    else:
        expected = Path(".ai-task/runs") / run_id
        if not Path(path).is_relative_to(expected):
            raise ValueError("expected this run's artifact path")
        if kind == "temporary" and (
            not Path(path).is_relative_to(expected / "tmp")
            or Path(path) == expected / "tmp"
        ):
            raise ValueError(
                "only explicitly reproducible files/subtrees under runs/<run-id>/tmp/ are disposable"
            )
    if kind != "protected":
        if not expires_at:
            raise ValueError("explicit expiry required; no retention age default")
        _timestamp(expires_at)
        if kind == "temporary" and not reproducible:
            raise ValueError("temporary files require --reproducible")
    registry = _registry(root)
    if kind != "protected" and any(
        other != path
        and (Path(path).is_relative_to(other) or Path(other).is_relative_to(path))
        for other in registry["items"]
    ):
        raise ValueError(
            "overlapping artifact registrations; retain or choose distinct roots"
        )
    registry["items"][path] = {
        "run_id": run_id,
        "kind": kind,
        "expires_at": expires_at,
        "reproducible": reproducible,
        "duplicate_of": duplicate_of,
    }
    _write_json_atomic(root / _REGISTRY, registry)


def _duplicate(
    root: Path, path: str, other: str, deadline: float | None = None
) -> dict[str, Any]:
    # Reuse the exact preservation validation; never compare/hash the workspace.
    from ai_task.preservation import _identity, _validate, read_restore_payload

    records = []
    digests = []
    targets = [_safe_path(root, name) for name in (path, other)]
    identities = {name: _identity(_safe_path(root, name))
                  for name in (path, other, _REGISTRY, ".ai-task/state.json")}
    if targets[0] == targets[1] or os.path.samefile(*targets):
        raise ValueError("duplicate must be a separate restore record")
    for target in targets:
        if (
            not target.is_relative_to(root / ".ai-task/preserved")
            or target.suffix != ".json"
        ):
            raise ValueError("duplicate must be inside the preservation store")
        payload = read_restore_payload(root, target)
        digests.append(hashlib.sha256(payload).digest())
        record = decode_evidence(payload)
        expected_ref = f"refs/ai-task/preserved/{target.parent.name}/{target.stem}"
        if (
            record.get("ref") != expected_ref
            or record.get("run_id") != target.parent.name
        ):
            raise ValueError("restore record path and ownership disagree")
        _validate(root, record, deadline=deadline)
        records.append(record)
    keys = ("base", "index_tree", "work_tree", "results_tree")
    if (
        any(records[0][key] != records[1][key] for key in keys)
        or records[0]["ref"] == records[1]["ref"]
    ):
        raise ValueError(
            "restore records are not independently pinned equivalent copies"
        )
    return {**records[0], "_survivor": records[1], "_identities": identities, "_digests": digests, "_other": other}


def _retire_duplicate(root: Path, path: str, record: dict, deadline: float) -> None:
    from ai_task.capture_ref_transaction import guarded_ref_update
    from ai_task.preservation import (
        _identity,
        read_restore_payload,
        require_restore_refs,
    )
    from ai_task.runs import bounded_worktree_operations

    identities = record["_identities"]
    survivor = record["_survivor"]

    def confirm_files() -> None:
        for name, expected in identities.items():
            if expected is None or _identity(_safe_path(root, name)) != expected:
                raise ValueError("preservation mapping or ownership changed; retain duplicate")

    def confirm() -> None:
        for mapping in (record, survivor):
            require_restore_refs(root, mapping)
        for name, digest in zip((path, record["_other"]), record["_digests"], strict=True):
            if hashlib.sha256(read_restore_payload(root, _safe_path(root, name))).digest() != digest:
                raise ValueError("preservation mapping bytes changed; retain duplicate")
        confirm_files()

    commands = []
    for key in ("index", "work", "results"):
        commit = survivor[key + "_commit"]
        commands.extend(("option no-deref", f"update {survivor['ref']}/{key} {commit} {commit}",
                         "option no-deref", f"delete {record['ref']}/{key} {record[key + '_commit']}"))
    with bounded_worktree_operations(deadline - time.monotonic(), 1):
        guarded_ref_update(root, ("\n".join(commands) + "\n").encode(), confirm)
        require_restore_refs(root, survivor)
        confirm_files()

    # Never unlink the public pathname after checking it. Move the entry
    # into a private directory on the same volume and check what we got.
    # Rename can move ctime. Check both file contents as well.
    target = _safe_path(root, path)
    private = Path(tempfile.mkdtemp(prefix=".retiring-", dir=target.parent))
    isolated = private / target.name
    try:
        target.rename(isolated)
        other = _safe_path(root, record["_other"])
        if (
            (_identity(isolated) or ())[:-1] != identities[path][:-1]
            or [hashlib.sha256(read_restore_payload(root, p)).digest() for p in (isolated, other)] != record["_digests"]
        ):
            raise ValueError(f"replacement retained at {isolated.relative_to(root)}; inspect before retry")
        isolated.unlink()
    finally:
        if not os.path.lexists(isolated):
            private.rmdir()


def registered_temporary_root(path: str, item: Any) -> bool:
    """Pure declaration recognition; callers budget filesystem validation."""
    if not isinstance(item, dict) or item.get("kind") != "temporary" or item.get("reproducible") is not True:
        return False
    relative = Path(path)
    expected = Path(".ai-task/runs") / str(item.get("run_id")) / "tmp"
    return bool(not relative.is_absolute() and ".." not in relative.parts
        and relative.as_posix() == path and relative != expected and relative.is_relative_to(expected))


def _inventory(root: Path, max_entries: int, deadline: float) -> dict[str, Any]:
    result: dict[str, Any] = {"entries": 0, "files": 0, "bytes": 0, "symlinks": 0, "complete": True}
    usage = {path: {"bytes": 0, "present": False, "complete": False}
             for path, item in _registry(root)["items"].items() if registered_temporary_root(path, item)}
    result["registered_usage"] = usage
    # Narrow runtime roots only: never traverse source, worktrees or Git objects.
    pending = [root / ".ai-task" / key for key in ("runs", "preserved", "cache")]
    while pending:
        directory = pending.pop()
        try:
            _safe_path(root, directory.relative_to(root).as_posix())
            if not directory.exists():
                continue
            require_local_metadata(directory)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if result["entries"] >= max_entries or time.monotonic() >= deadline:
                        result["complete"] = False
                        return result
                    result["entries"] += 1
                    info = entry.stat(follow_symlinks=False)
                    require_local_metadata(Path(entry.path))
                    relative = Path(entry.path).relative_to(root)
                    for ancestor in (relative, *relative.parents):
                        if (key := ancestor.as_posix()) in usage:
                            _safe_path(root, key)
                            usage[key]["present"] = True
                            if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                                usage[key]["bytes"] += info.st_size
                            break
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    elif stat.S_ISREG(info.st_mode):
                        result["files"] += 1
                        result["bytes"] += info.st_size
                    elif stat.S_ISLNK(info.st_mode):
                        result["symlinks"] += 1
                        result["bytes"] += info.st_size
                    else:
                        result["complete"] = False
                        result.setdefault("blocked_reason", "special object retained without traversal")
        except (OSError, ValueError) as exc:
            result["complete"] = False
            result.setdefault("blocked_reason", str(exc))
    for row in usage.values():
        row["complete"] = result["complete"] and row["present"]
    return result


def _eligible(
    root: Path,
    state: dict[str, Any],
    registry: dict[str, Any],
    enabled: bool,
    path: str,
    item: Any,
    deadline: float,
    protected_runs: set[str],
) -> dict[str, Any] | None:
    items = registry["items"]
    if not isinstance(item, dict):
        raise TypeError("unknown artifact metadata")
    run_id = item.get("run_id")
    run = state.get("runs", {}).get(run_id)
    reason = _run_reason(root, state, str(run_id))
    if run_id in state.get("review_queue", []):
        reason = "pending review/acceptance queue"
    if run_id in protected_runs:
        reason = "pinned/protected/unknown metadata"
    if not enabled:
        reason = "retention disabled; choose [artifacts] retention_enabled explicitly"
    if item.get("kind") == "protected":
        reason = "protected result"
    if reason:
        raise ValueError(reason)
    if not isinstance(item.get("expires_at"), str):
        raise TypeError("legacy/missing expiry metadata")
    if _timestamp(item.get("expires_at", "")) >= dt.datetime.now(dt.timezone.utc):
        raise ValueError("not expired")
    producer = item.get("producer")
    if producer in _TERMINAL_GRACE_PRODUCERS:
        terminal = run.get("completed_at") or run.get("finished_at")
        if not isinstance(terminal, str):
            raise ValueError("automatic artifact missing terminal timestamp")
        if _timestamp(terminal) + dt.timedelta(hours=24) >= dt.datetime.now(dt.timezone.utc):
            raise ValueError("terminal scratch grace period has not expired")
    if producer == _PACKAGE_PRODUCER:
        _validate_workspace_package(root, path, item)
    if producer in {"scope-pre-v1", "legacy-scope-pre-v1"}:
        from ai_task.local_storage import require_local_git

        require_local_git(root, deadline=deadline)
        def git(*args: str) -> str:
            return subprocess.check_output(
                ["git", *args], cwd=root, stderr=subprocess.DEVNULL,
                timeout=max(.001, deadline-time.monotonic()),
            ).decode().strip()
        if item.get("producer") == "legacy-scope-pre-v1":
            blob = item.get("source_blob", "")
            if not isinstance(blob, str) or not re.fullmatch(r"[0-9a-f]{40,64}", blob):
                raise ValueError("invalid legacy blob identity")
            expected_ref = f"refs/ai-task/artifacts/{run_id}/legacy-scope/{blob}"
            if item.get("source_ref") != expected_ref or git("rev-parse", expected_ref) != blob or git("cat-file", "-t", expected_ref) != "blob":
                raise ValueError("legacy scratch blob is no longer pinned")
            guard = run.get("scope_guard", {})
            relative = item.get("source_path")
            if not isinstance(guard, dict) or guard.get("snapshot_dir", "scope-pre") != "scope-pre" or relative not in guard.get("captured", []) or relative not in guard.get("files", []) or path != f".ai-task/runs/{run_id}/scope-pre/{relative}":
                raise ValueError("legacy producer manifest changed; retain snapshot")
        else:
            expected_ref = f"refs/ai-task/artifacts/{run_id}/scope-base"
            if item.get("source_ref") != expected_ref or git("rev-parse", expected_ref) != item.get("source_commit"):
                raise ValueError("committed scratch baseline is no longer pinned")
            if git("rev-parse", f"{expected_ref}:{item['source_path']}") != item.get("source_blob"):
                raise ValueError("scratch baseline blob changed")
        scratch = _safe_path(root, path)
        require_local_metadata(scratch)
        if git("hash-object", "--no-filters", str(scratch)) != item.get("source_blob"):
            raise ValueError("scratch copy changed; retain unique bytes")
    target = _safe_path(root, path)
    require_local_metadata(target)
    if not (target.is_file() or (item.get("kind") == "temporary" and target.is_dir())):
        raise ValueError("missing or unsupported artifact")
    if item.get("kind") == "temporary":
        expected = Path(".ai-task/runs") / str(run_id) / "tmp"
        if item.get("producer") == "legacy-scope-pre-v1":
            expected = Path(".ai-task/runs") / str(run_id) / "scope-pre"
        if (
            not Path(path).is_relative_to(expected)
            or item.get("reproducible") is not True
        ):
            raise ValueError("legacy/unknown temporary eligibility")
    elif item.get("kind") == "preserved":
        if Path(path).parent != Path(".ai-task/preserved") / str(run_id):
            raise ValueError("preserved artifact ownership does not match run")
        # The survivor is never eligible in this same operation.
        other = item.get("duplicate_of", "")
        if other in items:
            raise ValueError("surviving copy must remain outside retention selection")
        return _duplicate(root, path, other, deadline)
    else:
        raise ValueError("legacy/unknown artifact kind")


def _clean_temporary(
    root: Path,
    target: Path,
    deadline: float,
    budget: dict[str, int],
    freed: dict[str, int],
    progress: dict[str, Any] | None = None,
) -> bool:
    """Incremental owned-root cleanup: one registry row, bounded unlink work."""

    progress = progress if progress is not None else {}
    relative = target.relative_to(root).as_posix()
    stack = progress.setdefault("stack", [relative])
    blocked = progress.setdefault("blocked", [])
    if not isinstance(stack, list) or not isinstance(blocked, list) or len(stack) > 64 or len(blocked) > 1000:
        raise ValueError("unknown/excessive cleanup continuation")
    if blocked and progress.get("version", 1) == 1:
        # Old cleaners stopped at nested links. Reclassify only those exact
        # entries once; special objects and changed parents still need inspection.
        for child in list(blocked):
            if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                return False
            if not isinstance(child, str) or not Path(child).is_relative_to(relative) or child == relative:
                raise ValueError("blocked continuation escapes owned root")
            budget["remaining"] -= 1
            leaf = _safe_path(root, child, allow_leaf_symlink=True)
            try:
                info = require_local_metadata(leaf)
            except FileNotFoundError:
                blocked.remove(child)
                continue
            if stat.S_ISLNK(info.st_mode):
                blocked.remove(child)
        progress["version"] = 2
        if not blocked:
            stack[:] = [relative]
    if blocked:
        return False
    progress["version"] = 2
    while stack and budget["remaining"] > 0 and time.monotonic() < deadline:
        current = stack[-1]
        if not Path(current).is_relative_to(relative):
            raise ValueError("cleanup continuation escapes owned root")
        path = _safe_path(root, current, allow_leaf_symlink=current != relative)
        budget["remaining"] -= 1
        try:
            info = require_local_metadata(path)
        except FileNotFoundError:
            stack.pop()  # unlink/rmdir completed before interrupted metadata save
            continue
        if stat.S_ISREG(info.st_mode) or (current != relative and stat.S_ISLNK(info.st_mode)):
            path.unlink()
            if stat.S_ISLNK(info.st_mode):
                freed["symlinks"] = freed.get("symlinks", 0) + 1
            else:
                freed["files"] += 1
            freed["bytes"] += info.st_size
            stack.pop()
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("unsupported temporary object")
        descended = False
        with os.scandir(path) as entries:
            for entry in entries:
                if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                    return False
                budget["remaining"] -= 1
                child = Path(entry.path).relative_to(root).as_posix()
                if child in blocked:
                    continue
                child_info = entry.stat(follow_symlinks=False)
                if not (stat.S_ISLNK(child_info.st_mode) or stat.S_ISREG(child_info.st_mode) or stat.S_ISDIR(child_info.st_mode)):
                    if len(blocked) >= 1000:
                        raise ValueError("too many protected children; inspect temporary root")
                    blocked.append(child)
                    continue
                if len(stack) >= 64:
                    raise ValueError("temporary subtree depth exceeds bound")
                stack.append(child)
                descended = True
                break
        if descended:
            continue
        if any(Path(child).is_relative_to(current) for child in blocked):
            stack.pop()
        else:
            path.rmdir()
            stack.pop()
    return not stack and not blocked


def _retire_scratch_ref(
    root: Path, path: str, items: dict[str, Any], state: dict[str, Any], deadline: float,
    enabled: bool, protected_runs: set[str],
) -> None:
    """Finish the producer-ref side of cleanup, including a missing-root retry."""
    item = items[path]
    if not enabled:
        raise ValueError("retention disabled; choose [artifacts] retention_enabled explicitly")
    reason = _run_reason(root, state, item["run_id"])
    if reason or item["run_id"] in protected_runs:
        raise ValueError(reason or "pinned/protected/unknown metadata")
    source_ref = item.get("source_ref")
    if (
        run_retention_state(state, item["run_id"]).accepted_superseded
        and item.get("producer") in {"scope-pre-v1", "legacy-scope-pre-v1"}
        and isinstance(source_ref, str)
        and source_ref.startswith(f"refs/ai-task/artifacts/{item['run_id']}/")
        and not any(other != path and isinstance(row, dict) and row.get("source_ref") == source_ref for other, row in items.items())
    ):
        expected = item.get("source_commit") or item.get("source_blob")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{40,64}", expected):
            raise ValueError("unknown scratch producer ref identity")
        expected_ref = (
            f"refs/ai-task/artifacts/{item['run_id']}/scope-base"
            if item["producer"] == "scope-pre-v1" else
            f"refs/ai-task/artifacts/{item['run_id']}/legacy-scope/{expected}"
        )
        if source_ref != expected_ref:
            raise ValueError("unknown scratch producer ref ownership")
        current = subprocess.run(["git", "rev-parse", "--verify", "--quiet", source_ref], cwd=root,
            capture_output=True, text=True, check=False, timeout=max(.001, deadline-time.monotonic()))
        if current.returncode == 1:
            return  # Ref deletion completed before the registry write was interrupted.
        if current.returncode != 0:
            raise subprocess.SubprocessError("cannot inspect scratch producer ref")
        if current.stdout.strip() != expected:
            raise ValueError("scratch producer ref changed; retain ownership for inspection")
        subprocess.run(["git", "update-ref", "-d", source_ref, expected], cwd=root,
                       capture_output=True, check=True, timeout=max(.001, deadline-time.monotonic()))


def _remove_candidate(
    root: Path,
    path: str,
    items: dict[str, Any],
    protected_runs: set[str],
    latest_state: dict[str, Any],
    deadline: float,
    budget: dict[str, int],
    report: dict[str, Any],
    validated_record: dict[str, Any] | None,
) -> None:
    # Operator keeps terminal artifacts free of external writers, as in preservation.
    item = items[path]
    if (
        _run_reason(root, latest_state, item["run_id"])
        or item["run_id"] in protected_runs
        or item["run_id"] in latest_state.get("review_queue", [])
    ):
        raise ValueError("run protection/activity changed; rerun audit")
    target = _safe_path(root, path)
    require_local_metadata(target)
    if item.get("producer") in _TERMINAL_GRACE_PRODUCERS:
        _eligible(root, latest_state, {"items": items}, True, path, item, deadline, protected_runs)
    if item["kind"] == "preserved":
        if validated_record is None:
            raise ValueError("missing duplicate validation")
        _retire_duplicate(root, path, validated_record, deadline)
        complete = True
    else:
        complete = _clean_temporary(root, target, deadline, budget, report["freed"], item.setdefault("cleanup", {}))
    if complete:
        # Recovery retirement can leave a producer ref alive solely for this
        # scratch. Release it only after its last registered copy has gone.
        _retire_scratch_ref(root, path, items, latest_state, deadline, True, protected_runs)
        report["removed"].append(path)
        del items[path]
    else:
        report["partial"].append(path)
        if item.get("cleanup", {}).get("blocked"):
            report["retained"].append({"path": path, "reason": "special objects retained; cleanup continuation stopped"})


class _CleanupOwnershipChanged(ValueError):
    """The pass must stop without publishing any stale registry progress."""


def _cleanup_generation(root: Path) -> tuple:
    from ai_task.preservation import _identity

    return tuple(_identity(_safe_path(root, name)) for name in (_REGISTRY, ".ai-task/state.json"))


def artifact_audit(
    root: Path,
    state: dict[str, Any],
    policy: dict[str, Any],
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
    clean: bool = False,
    inventory: bool = True,
) -> dict[str, Any]:
    require_legacy(root)
    if (
        not 1 <= max_entries <= 100000
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 30
    ):
        raise ValueError("audit bounds: 1..100000 entries and 0..30 seconds")
    deadline = time.monotonic() + max_seconds
    # CLI and housekeeping hold the state lock. A Git hook can still write
    # around it. Bind the entire pass before reading pins or selecting items.
    generation = _cleanup_generation(root) if clean else None
    registry = _registry(root)
    config = policy.get("artifacts", {})
    enabled = config.get("retention_enabled") is True
    from ai_task.run_snapshots import snapshot_usage

    inventory_deadline = min(deadline, time.monotonic() + max_seconds / 3)
    report = {
        "retention_enabled": enabled,
        "inventory": _inventory(
            root, max_entries, inventory_deadline
        ) if inventory else {"entries": 0, "files": 0, "bytes": 0, "complete": False, "skipped": True},
        "eligible": [],
        "retained": [],
        "removed": [],
        "partial": [],
        "freed": {"files": 0, "bytes": 0},
        "warnings": [],
        "action": "Historical only, unavailable in ordinary v2: ai-task artifacts clean --yes",
        "scope": "runtime files plus known run-input manifests; worktrees excluded; Git store size is repo-wide",
        "registry_entries": 0,
        "registry_complete": True,
    }
    report["snapshots"] = snapshot_usage(
        root,
        state,
        max_entries=max_entries,
        deadline=min(deadline, time.monotonic() + max_seconds / 3),
    )
    # Bound metadata processing independently of the unrelated runtime inventory.
    items = registry["items"]
    if inventory and len(items) > max_entries:
        raise ValueError(
            "artifact metadata exceeds audit entry bound; raise --max-entries"
        )
    protected_runs = _protected_runs(registry)
    latest_state = load_state(root) if clean else state
    budget = {"remaining": max_entries}
    stale = False

    def confirm_generation() -> None:
        nonlocal stale
        try:
            if _cleanup_generation(root) == generation:
                return
        except (OSError, ValueError):
            pass
        stale = True
        report["registry_complete"] = False
        reason = "artifact registry or state changed during cleanup; progress not saved, rerun audit"
        report["warnings"].append(reason)
        raise _CleanupOwnershipChanged(reason)

    # Cheap reproducible bulk must progress even if a preserved Git graph cannot
    # be validated within this call's bound. No daemon or new scheduling state.
    candidates = sorted(
        items.items(),
        key=lambda pair: (
            not (isinstance(pair[1], dict) and pair[1].get("kind") == "temporary")
        ),
    )
    if not inventory:
        cursor = registry.get("cursor", "")
        candidates.sort(key=lambda pair: (pair[0] <= cursor, pair[0]))
        report["registry_complete"] = len(candidates) <= max_entries
        candidates = candidates[:max_entries]
    for path, item in candidates:
        if time.monotonic() >= deadline:
            report["inventory"]["complete"] = False
            report["registry_complete"] = False
            break
        report["registry_entries"] += 1
        try:
            if clean:
                confirm_generation()
            if clean and not inventory:
                registry["cursor"] = path
                if isinstance(item, dict) and item.get("kind") != "temporary":
                    report["retained"].append({"path": path, "reason": "ordinary maintenance retains final/protected/preserved evidence"})
                    continue
            # Repair removal interrupted before the registry was saved. Missing
            # entries are not counted as files/bytes freed by this invocation.
            if clean and isinstance(item, dict) and item.get("kind") == "temporary" and not _safe_path(root, path).exists():
                _retire_scratch_ref(root, path, items, latest_state, deadline, enabled, protected_runs)
                del items[path]
                report.setdefault("reconciled", []).append(path)
                continue
            validated_record = _eligible(
                root, state, registry, enabled, path, item, deadline, protected_runs
            )
            if clean and enabled:
                confirm_generation()
            report["eligible"].append(path)
            if clean and enabled:
                _remove_candidate(
                    root,
                    path,
                    items,
                    protected_runs,
                    latest_state,
                    deadline,
                    budget,
                    report,
                    validated_record,
                )
        except _CleanupOwnershipChanged as exc:
            report["retained"].append({"path": path, "reason": str(exc)})
            break
        except (
            ValueError,
            OSError,
            TypeError,
            KeyError,
            subprocess.SubprocessError,
        ) as exc:
            report["retained"].append({"path": path, "reason": str(exc)})
    for key in ("bytes", "files"):
        warning_limit = config.get("budget_" + key, 0)
        if (
            isinstance(warning_limit, int)
            and warning_limit > 0
            and (
                report["inventory"][key]
                + (
                    report["snapshots"]["unique_bytes"]
                    if key == "bytes"
                    else report["snapshots"]["unique_files"]
                )
            )
            > warning_limit
        ):
            report["warnings"].append(
                f"{key} budget exceeded by runtime plus unique snapshot evidence; "
                "Historical only, unavailable in ordinary v2: preview artifacts audit, then choose registered cleanup or separate whole-run pruning"
            )
    if time.monotonic() >= deadline:
        report["inventory"]["complete"] = False
    if not report["inventory"]["complete"] and inventory:
        report["warnings"].append(
            "bounded inventory incomplete; counts are lower bounds; only validated registered artifacts may be cleaned"
        )
    if not report["snapshots"]["complete"]:
        report["warnings"].append(
            "bounded snapshot usage incomplete; logical, duplicate and unique counts are lower bounds"
        )
    if clean and enabled and not stale:
        try:
            confirm_generation()
            if report["removed"] or report["partial"] or report.get("reconciled") or not inventory:
                _write_json_atomic(root / _REGISTRY, registry, before_replace=confirm_generation)
        except _CleanupOwnershipChanged:
            pass  # The warning and incomplete registry are already in the report.
    report["cleanup_entries"] = max_entries - budget["remaining"]
    report["continuation"] = registry.get("cursor") if not inventory and not stale else None
    return report


def _validate_artifact_owner(project: Project, state: dict, run: dict) -> None:
    from ai_task.issuance import validate_run_transition
    from ai_task.resource_journal import Journal

    store = Journal(project.root)
    transition = store.find_operation(run["packet_resource"], "record-run", 1)
    if not transition or transition["phase"] != "confirmed":
        raise LifecycleError("run transition differs from journal")
    validate_run_transition(store, state, transition)
    _validate_owner_files(store, run)


def _validate_owner_files(store, run: dict) -> None:
    from ai_task.issuance import validate_run_file

    directory = Path(".ai-task/runs") / run["id"]
    for kind, filename in (("packet", "packet.md"), ("log", "issuance.log")):
        row = store.resource(run[kind + "_resource"])
        op = store.find_operation(row["resource_id"], "issue", 1)
        if (row["kind"] != kind or row["producer"] != run["id"]
                or row["path"] != run[kind] or row["path"] != (directory / filename).as_posix()):
            raise LifecycleError("artifact owner differs from issued run")
        validate_run_file(store, row, op)


def artifact_command_v2(project: Project, args: Any) -> None:
    from ai_task.publication import publish

    def policy(state: dict) -> dict:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.run_id):
            raise LifecycleError("invalid artifact run")
        run = state["runs"].get(args.run_id)
        if not run or run.get("id") != args.run_id:
            raise LifecycleError("unknown artifact run")
        _validate_artifact_owner(project, state, run)
        expected = Path(".ai-task/runs") / args.run_id / "tmp"
        path = Path(args.path)
        if (not path.is_relative_to(expected) or path == expected or args.duplicate_of
                or args.kind not in ("temporary", "protected")):
            raise LifecycleError("expected a new artifact under this run's tmp directory")
        if args.kind == "temporary" and not (args.reproducible and args.expires_at):
            raise LifecycleError("temporary artifacts need explicit expiry and reproducibility")
        if args.expires_at:
            _timestamp(args.expires_at)
        return {
            "kind": "artifact", "producer": args.run_id, "run_id": args.run_id,
            "transition": run["transition_id"],
            "retention": args.kind, "expires_at": args.expires_at, "reproducible": args.reproducible,
        }

    if args.artifact_action != "register":
        raise LifecycleError("v2 only supports artifact registration")
    print(json.dumps(publish(project, args, policy)))


def artifact_command(args: Any) -> None:
    from ai_task.state import _state_lock

    root = selected_root(args.repo)
    require_initialized(root)
    try:
        with _state_lock(root):
            _artifact_command_locked(args, root)
    except (ValueError, OSError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        die(f"artifact operation refused: {exc}")


def _artifact_command_locked(args: Any, root: Path) -> None:
    from ai_task.policy import load_toml, read_config, read_policy

    state = load_state(root)
    if args.artifact_action == "snapshot-restore":
        run = state.get("runs", {}).get(args.run_id)
        guard = run.get("scope_guard") if isinstance(run, dict) else None
        manifest = guard.get("snapshot_manifest") if isinstance(guard, dict) else None
        if not isinstance(manifest, str):
            raise ValueError("run has no content-addressed input snapshot")
        if manifest != f".ai-task/runs/{args.run_id}/input-snapshot.json":
            raise ValueError("run snapshot manifest owner mismatch")
        from ai_task.run_snapshots import restore_run_snapshot

        restored = restore_run_snapshot(root, manifest, Path(args.destination).resolve())
        print(
            f"Restored {len(restored['entries'])} snapshot path(s): {args.destination}"
        )
    elif args.artifact_action == "adopt-legacy":
        from ai_task.legacy_artifacts import adopt_legacy_artifacts
        result = adopt_legacy_artifacts(root, read_policy(root), max_entries=args.max_entries,
            max_seconds=args.max_seconds, dry_run=args.dry_run, reassess_run=args.reassess_run)
        print(json.dumps(result, indent=2))
    elif args.artifact_action == "adopt-policy":
        selected = str(read_config(root).get("default_policy", "default"))
        policy_file = _safe_path(root, f".ai-task/policies/{selected}.toml")
        require_local_metadata(policy_file)
        policy = load_toml(policy_file)
        config = policy.setdefault("artifacts", {})
        if config.get("retention_enabled") is True:
            print("Standing artifact policy already adopted; no changes.")
            return
        if not args.from_template:
            raise ValueError("existing false may be a deliberate opt-out; use --from-template only for an unchanged old template")
        if set(config) - {"retention_enabled", "budget_bytes", "budget_files"} or any(config.get(key, 0) != 0 for key in ("budget_bytes", "budget_files")):
            raise ValueError("custom artifact policy retained; edit deliberately")
        config["retention_enabled"] = True
        from ai_task.policy import render_policy_toml
        policy_file.write_text(render_policy_toml(policy), encoding="utf-8")
        print("Standing artifact policy adopted; no data removed.")
    elif args.artifact_action == "pin":
        if args.run_id not in state.get("runs", {}):
            raise ValueError("run not found")
        registry = _registry(root)
        pins = set(registry["pins"])
        pins.discard(args.run_id) if args.clear else pins.add(args.run_id)
        registry["pins"] = sorted(pins)
        _write_json_atomic(root / _REGISTRY, registry)
        print("Artifact pin updated.")
    elif args.artifact_action == "register":
        register_artifact(
            root,
            state,
            run_id=args.run_id,
            path=args.path,
            kind=args.kind,
            expires_at=args.expires_at,
            reproducible=args.reproducible,
            duplicate_of=args.duplicate_of,
        )
        print("Artifact registered; no data removed.")
    else:
        maintenance = args.artifact_action == "maintain"
        clean = args.artifact_action in {"clean", "maintain"}
        if clean:
            from ai_task.state_files import require_safe_state_ownership

            require_safe_state_ownership(root, action="artifact cleanup")
        if clean and not maintenance and not args.yes:
            raise ValueError("Historical only, unavailable in ordinary v2: cleanup requires --yes; preview with artifacts audit")
        result = artifact_audit(
            root,
            state,
            read_policy(root),
            max_entries=args.max_entries,
            max_seconds=args.max_seconds,
            clean=clean,
            inventory=not maintenance,
        )
        print(json.dumps(result, indent=2))
