"""Incremental adoption of known old producers, never a recursive disk inventory."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from ai_task._shared import pid_alive
from ai_task.artifacts import (
    _protected_runs,
    _registry,
    _run_reason,
    _safe_path,
    _timestamp,
)
from ai_task.local_storage import (
    read_local_regular_file,
    require_local_git,
    require_local_metadata,
    worktree_creation_identity_error,
)
from ai_task.project_mode import require_legacy
from ai_task.retention import run_retention_state
from ai_task.run_snapshots import load_run_snapshot, publish_run_snapshot
from ai_task.state import _state_public_view, _write_json_atomic, load_state

_PROGRESS = ".ai-task/cleanup/legacy-adoption.json"
_ASSESSMENT_RETAINED = "final evidence, unregistered temporary/unknown roots and recovery history retained"


def _metadata(path: Path) -> list[int] | None:
    try:
        info = require_local_metadata(path)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("symlinked legacy path retained")
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size]


def _git(root: Path, deadline: float, *args: str) -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("legacy assessment deadline reached")
    return subprocess.check_output(
        ["git", *args], cwd=root, stderr=subprocess.DEVNULL, timeout=remaining,
    ).decode().strip()


def _read_progress(root: Path) -> dict[str, Any]:
    path = _safe_path(root, _PROGRESS)
    if not path.exists():
        return {"version": 1, "cursor": "", "runs": {}, "discovery": {}}
    require_local_metadata(path)
    if path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("legacy progress exceeds 4 MiB bound; retain for inspection")
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("runs"), dict):
        raise ValueError("unknown legacy adoption progress")
    return value


def _discover(root: Path, progress: dict[str, Any], deadline: float) -> tuple[list[str], int]:
    """Cache shallow names only; retained subtrees are never entered."""
    directory = _safe_path(root, ".ai-task/runs")
    identity = _metadata(directory)
    cache = progress.get("discovery", {})
    if cache.get("identity") == identity:
        return cache.get("names", []), 0
    names: list[str] = []
    progress.pop("discovery_warning", None)
    if identity is not None:
        with os.scandir(directory) as entries:
            for entry in entries:
                if len(names) >= 10000 or time.monotonic() >= deadline:
                    progress["discovery_warning"] = "shallow legacy discovery bound reached; unknown remainder retained for inspection"
                    break
                # Names, not their contents or symlink targets, establish the queue.
                names.append(entry.name)
    progress["discovery"] = {"identity": identity, "names": names}
    return names, len(names)


def _fingerprint(run: dict[str, Any] | None, directory: Path) -> str:
    value = {"run": run, "directory": _metadata(directory)}
    if isinstance(run, dict):
        guard = run.get("scope_guard", {})
        layout = guard.get("snapshot_dir", "scope-pre") if isinstance(guard, dict) else "scope-pre"
        if layout in {"scope-pre", "tmp/scope-pre"}:
            scope = _metadata(directory / layout)
            value["scope"] = scope[:2] if scope else None
        if isinstance(guard, dict) and "snapshot_manifest" in guard:
            value["published_snapshot"] = _metadata(directory / "input-snapshot.json")
        for name in ("worktree-creation.json", "worktree-removal.json"):
            value[name] = _metadata(directory / name)
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def _checkout(root: Path, state: dict[str, Any], run: dict[str, Any], deadline: float, dry_run: bool) -> str:
    """Normalize only a proven legacy owner; recovery remains with supported cleanup."""
    raw = run.get("worktree_path")
    if not raw:
        return "no recorded checkout; any receipt-only residue remains for inspection"
    expected = f".ai-task/worktrees/{run['id']}"
    if raw not in {expected, str(root / expected)}:
        return "foreign/noncanonical checkout path retained"
    wt = _safe_path(root, expected)
    if not wt.exists():
        return "missing checkout; cleanup --maintain reconciles only validated removal/restore receipts"
    require_local_metadata(wt)
    require_local_git(root, deadline=deadline, checkout=wt)
    branch = _git(wt, deadline, "symbolic-ref", "--short", "HEAD")
    if not branch.startswith("ai-task/") or run.get("worktree_branch") not in (None, "", branch):
        return "foreign/contradictory checkout branch retained"
    common = _git(wt, deadline, "rev-parse", "--path-format=absolute", "--git-common-dir")
    own_common = _git(root, deadline, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if Path(common).resolve() != Path(own_common).resolve():
        return "foreign Git checkout retained"
    listed = _git(root, deadline, "worktree", "list", "--porcelain", "-z")
    if "worktree " + str(wt.resolve()) + "\0" not in listed:
        return "unregistered checkout retained"
    for name in ("worktree-creation.json", "worktree-removal.json"):
        path = root / ".ai-task/runs" / run["id"] / name
        if not os.path.lexists(path):
            continue
        try:
            receipt = json.loads(read_local_regular_file(path, 16384))
        except (OSError, ValueError) as exc:
            return f"unsupported recovery receipt retained: {exc}"
        if name == "worktree-creation.json":
            if not isinstance(receipt, dict) or receipt.get("schema_version") != 1 or receipt.get("id") != run["id"] or receipt.get("worktree_path") != expected or receipt.get("phase") != "ready":
                return "incomplete/contradictory creation receipt retained; inspect before supported cleanup"
            if problem := worktree_creation_identity_error(root, wt, receipt):
                return f"creation receipt retained; {problem}"
        else:
            return "native removal receipt retained; cleanup --maintain owns validated recovery"
    if not dry_run:
        run.update(worktree_path=expected, worktree_branch=branch)
        # The artifact CLI owns the state lock for this whole bounded adoption.
        _write_json_atomic(root / ".ai-task/state.json", _state_public_view(state))
    return "validated legacy checkout; cleanup --maintain preserves results before release"


def _refuse(reason: str) -> None:
    raise ValueError(reason)


def adopt_legacy_artifacts(
    root: Path, policy: dict[str, Any], *, max_entries: int = 100,
    max_seconds: float = 3, dry_run: bool = False, reassess_run: str | None = None,
) -> dict[str, Any]:
    """Called under the existing artifact/state lock; never removes any files."""
    require_legacy(root)
    if not 2 <= max_entries <= 10000 or not math.isfinite(max_seconds) or not 0 < max_seconds <= 30:
        raise ValueError("legacy bounds: 2..10000 assessment steps and 0..30 seconds")
    deadline = time.monotonic() + max_seconds
    progress = _read_progress(root)
    state = load_state(root)
    registry = _registry(root)
    report: dict[str, Any] = {"dry_run": dry_run, "adopted": [], "candidates": [], "retained": [], "checkouts": [], "assessment_entries": 0, "discovery_entries": 0, "cached": 0}
    preview_blobs: dict[str, int] = {}
    preview_logical = 0
    preview_duplicate = 0
    if policy.get("artifacts", {}).get("retention_enabled") is not True:
        report["retained"].append({"reason": "artifact retention disabled; legacy adoption skipped"})
        return report
    names, report["discovery_entries"] = _discover(root, progress, deadline)
    if progress.get("discovery_warning"):
        report["retained"].append({"reason": progress["discovery_warning"]})
    if not dry_run:
        _write_json_atomic(root / _PROGRESS, progress)
    keys = set(names) | set(state.get("runs", {}))
    # Init places this marker in the runs directory. Old discovery caches can
    # still contain it, but it has no run or artifact ownership to assess.
    keys.discard(".gitkeep")
    cursor = progress.get("cursor", "")
    ordered = sorted(keys, key=lambda key: (key <= cursor, key))
    if reassess_run is not None:
        if reassess_run not in keys:
            raise ValueError("reassessment requires a known state or runtime-directory owner")
        progress["runs"].pop(reassess_run, None)
        ordered = [reassess_run]
    protected = _protected_runs(registry)

    def persist() -> None:
        if not dry_run:
            _write_json_atomic(root / _PROGRESS, progress)

    for run_id in ordered:
        # Leave a run step and one snapshot step before moving the cursor.
        # Otherwise preceding protected rows can consume every small pass.
        if report["assessment_entries"] + 2 > max_entries or time.monotonic() >= deadline:
            report["assessment_bounded"] = True
            break
        report["assessment_entries"] += 1
        progress["cursor"] = run_id
        row = progress["runs"].get(run_id, {})
        try:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
                _refuse("unknown runtime directory name retained")
            directory = _safe_path(root, f".ai-task/runs/{run_id}")
            run = state.get("runs", {}).get(run_id)
            fingerprint = _fingerprint(run, directory)
            guard_now = run.get("scope_guard") if isinstance(run, dict) else None
            if (
                row.get("fingerprint") == fingerprint
                and row.get("complete")
                and row.get("reason") == _ASSESSMENT_RETAINED
                and isinstance(guard_now, dict)
                and guard_now.get("snapshot_dir", "scope-pre") == "scope-pre"
                and not guard_now.get("snapshot_manifest")
            ):
                row = {"fingerprint": fingerprint, "next": 0, "complete": False}
                progress["runs"][run_id] = row
            if row.get("fingerprint") == fingerprint and row.get("complete"):
                report["cached"] += 1
                if row.get("reason"):
                    report["retained"].append({"run_id": run_id, "reason": row["reason"]})
                report["retained"].extend({"path": path, "reason": reason}
                    for path, reason in row.get("retained", {}).items())
                continue
            if row.get("fingerprint") != fingerprint:
                row = {"fingerprint": fingerprint, "next": 0, "complete": False}
                progress["runs"][run_id] = row
            if not isinstance(run, dict) or run.get("id") != run_id or run.get("run_dir") != f".ai-task/runs/{run_id}":
                _refuse("missing/contradictory state provenance; receipt-only or unknown content retained")
            for name in ("worktree-creation.json", "worktree-removal.json"):
                receipt = _safe_path(root, f".ai-task/runs/{run_id}/{name}")
                if receipt.exists() and require_local_metadata(receipt).st_size > 16384:
                    _refuse("oversized recovery receipt retained")
            # Check checkout protections independently of artifact eligibility.
            if run.get("status") in {"done", "failed", "dry_run", "backend_unusable"} and run_id not in protected and run_id not in state.get("review_queue", []) and not any(run.get(key) for key in ("pinned", "protected", "pending_acceptance", "keep_worktree")) and not pid_alive(run.get("pid")) and not state.get("leases", {}).get(str(run.get("task_id", ""))):
                report["checkouts"].append({"run_id": run_id, "reason": _checkout(root, state, run, deadline, dry_run)})
            reason = _run_reason(root, state, run_id)
            if reason or run_id in protected or run_id in state.get("review_queue", []):
                _refuse(reason or "pinned/protected/pending review")
            terminal = run.get("completed_at") or run.get("finished_at")
            if not isinstance(terminal, str):
                _refuse("missing terminal timestamp; unknown legacy material retained")
            expiry = (_timestamp(terminal) + dt.timedelta(hours=24)).isoformat()
            guard = run.get("scope_guard")
            if not isinstance(guard, dict) or guard.get("snapshot_dir", "scope-pre") != "scope-pre":
                _refuse("no supported old scope producer manifest; unknown material retained")
            captured, files = guard.get("captured"), guard.get("files")
            if not isinstance(captured, list) or not isinstance(files, list) or len(captured) > 256 or not all(isinstance(name, str) and name in files for name in captured):
                _refuse("contradictory old scope producer manifest retained")
            if "snapshot_manifest" in guard or "snapshot_tree" in guard:
                # The published snapshot owns these inputs. The remaining
                # physical files stay under their existing registry rules.
                if not run_retention_state(state, run_id).accepted_superseded:
                    manifest = f".ai-task/runs/{run_id}/input-snapshot.json"
                    if guard.get("snapshot_manifest") != manifest or not isinstance(guard.get("snapshot_tree"), str):
                        _refuse("published snapshot state has missing or mismatched provenance")
                    snapshot = load_run_snapshot(root, manifest, deadline=deadline)
                    if snapshot["tree"] != guard["snapshot_tree"] or sorted(captured) != [item["path"] for item in snapshot["entries"]]:
                        _refuse("published snapshot does not match the legacy scope guard")
                row.update(complete=True, reason=_ASSESSMENT_RETAINED)
                report["retained"].append({"run_id": run_id, "reason": _ASSESSMENT_RETAINED})
                continue
            require_local_git(root, deadline=deadline)
            for index in range(row.get("next", 0), len(captured)):
                if report["assessment_entries"] >= max_entries or time.monotonic() >= deadline:
                    break
                report["assessment_entries"] += 1
                relative = captured[index]
                relpath = f".ai-task/runs/{run_id}/scope-pre/{relative}"
                advance = True
                try:
                    source = Path(relative)
                    if source.is_absolute() or ".." in source.parts or source.as_posix() != relative:
                        _refuse("unsafe scope manifest path retained")
                    target = _safe_path(root, relpath)
                    info = require_local_metadata(target)
                    if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024 * 1024:
                        _refuse("unsupported/oversized legacy snapshot retained")
                    overlapping = next((
                        (other, item)
                        for other, item in registry["items"].items()
                        if Path(relpath).is_relative_to(other)
                        or Path(other).is_relative_to(relpath)
                    ), None)
                    blob = _git(root, deadline, "hash-object", "--no-filters", str(target))
                    if _git(root, deadline, "cat-file", "-t", blob) != "blob":
                        _refuse("scope snapshot has no surviving Git blob; unique input retained")
                    preview_logical += info.st_size
                    if blob in preview_blobs:
                        preview_duplicate += info.st_size
                    else:
                        preview_blobs[blob] = info.st_size
                    ref = f"refs/ai-task/artifacts/{run_id}/legacy-scope/{blob}"
                    if dry_run:
                        report["candidates"].append({"path": relpath, "bytes": info.st_size, "blob": blob})
                    else:
                        # Publishing an existing object stores no second snapshot.
                        try:
                            _git(root, deadline, "update-ref", ref, blob, "")
                        except subprocess.CalledProcessError:
                            if _git(root, deadline, "rev-parse", ref) != blob:
                                _refuse("legacy baseline ref changed")
                        if overlapping is None:
                            registry["items"][relpath] = {"run_id": run_id, "kind": "temporary", "reproducible": True, "expires_at": expiry, "producer": "legacy-scope-pre-v1", "source_ref": ref, "source_blob": blob, "source_path": relative}
                            _write_json_atomic(root / ".ai-task/artifact-lifecycle.json", registry)
                            report["adopted"].append(relpath)
                        row.setdefault("snapshot_entries", {})[relative] = {
                            "path": relative,
                            "blob": blob,
                            "mode": "100755" if info.st_mode & stat.S_IXUSR else "100644",
                            "size": info.st_size,
                        }
                except (TimeoutError, subprocess.TimeoutExpired) as exc:
                    advance = False
                    row["next"] = index
                    report["retained"].append({"path": relpath, "reason": f"assessment interrupted; continuation retained: {exc}"})
                    break
                except (ValueError, OSError, subprocess.SubprocessError) as exc:
                    report["retained"].append({"path": relpath, "reason": str(exc)})
                    row.setdefault("retained", {})[relpath] = str(exc)
                finally:
                    if advance:
                        row["next"] = index + 1
                    persist()
            if row["next"] >= len(captured):
                if not dry_run and captured:
                    entries = row.get("snapshot_entries", {})
                    if not isinstance(entries, dict) or any(
                        name not in entries for name in captured
                    ):
                        _refuse("legacy snapshot manifest is incomplete; retained")
                    snapshot = publish_run_snapshot(
                        root, run_id, [entries[name] for name in captured]
                    )
                    guard["snapshot_manifest"] = (
                        f".ai-task/runs/{run_id}/input-snapshot.json"
                    )
                    guard["snapshot_tree"] = snapshot["tree"]
                    _write_json_atomic(
                        root / ".ai-task/state.json", _state_public_view(state)
                    )
                    report.setdefault("snapshot_manifests", []).append(
                        guard["snapshot_manifest"]
                    )
                row["complete"] = True
                row["reason"] = _ASSESSMENT_RETAINED
                row["fingerprint"] = _fingerprint(run, directory)
                report["retained"].append({"run_id": run_id, "reason": row["reason"]})
        except (TimeoutError, subprocess.TimeoutExpired) as exc:
            row["complete"] = False
            progress["runs"][run_id] = row
            report["retained"].append({"run_id": run_id, "reason": f"assessment interrupted; continuation retained: {exc}"})
            break
        except (ValueError, OSError, TypeError, KeyError, subprocess.SubprocessError) as exc:
            row["complete"] = True
            row["reason"] = str(exc)
            progress["runs"][run_id] = row
            report["retained"].append({"run_id": run_id, "reason": str(exc)})
        finally:
            persist()
    report["continuation"] = progress.get("cursor")
    report["next_snapshot"] = {key: value.get("next", 0) for key, value in progress["runs"].items() if not value.get("complete")}
    report["preview"] = {
        "logical_bytes": preview_logical,
        "unique_bytes": sum(preview_blobs.values()),
        "duplicate_bytes": preview_duplicate,
        "candidate_files": len(report["candidates"]) if dry_run else len(preview_blobs),
        "bounded": True,
    }
    return report
