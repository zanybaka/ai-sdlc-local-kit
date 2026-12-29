"""Legacy only. Unavailable in ordinary v2. Explicit lifecycle for producer-owned recovery archives under maintenance."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from ai_task._shared import die, now, pid_alive
from ai_task.artifacts import _clean_temporary, _safe_path
from ai_task.local_storage import (
    open_local_regular_file,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.project_mode import require_legacy
from ai_task.state import (
    _state_lock,
    _write_json_atomic,
    load_state,
    require_initialized,
    selected_root,
)

_REGISTRY = ".ai-task/cleanup/maintenance-archives.json"
_ARCHIVE_ROOT = Path(".ai-task/maintenance")
_DECISIONS = {"retained", "accepted", "expired"}
_TERMINAL = {"done", "dry_run", "failed", "backend_unusable"}
_MARKER_NAMES = {"RETAINED-ARTIFACTS", "RETAINED-ARTIFACTS.json"}


def _registry(root: Path) -> dict[str, Any]:
    path = _safe_path(root, _REGISTRY)
    if not path.exists():
        return {"version": 1, "items": {}}
    value = json.loads(read_local_regular_file(path, 4 * 1024 * 1024))
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or not isinstance(value.get("items"), dict)
    ):
        raise ValueError("unknown maintenance archive metadata; retain for inspection")
    return value


def _archive_path(root: Path, relative: str) -> Path:
    path = Path(relative)
    if path == _ARCHIVE_ROOT or not path.is_relative_to(_ARCHIVE_ROOT):
        raise ValueError("maintenance archive must be a child of .ai-task/maintenance")
    return _safe_path(root, path.as_posix())


def _marker_path(root: Path, relative: str) -> Path:
    path = Path(relative)
    if (
        path.name not in _MARKER_NAMES
        or not path.is_relative_to(Path(".ai-task/runs"))
    ):
        raise ValueError("owner link must be a run RETAINED-ARTIFACTS marker")
    return _safe_path(root, path.as_posix())


def _timestamp(value: str) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("archive creation time must include a timezone")
    return parsed.astimezone(dt.timezone.utc)


def _validate_item(path: str, item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise TypeError("unknown maintenance archive item")
    required = ("producer", "content_id", "created_at", "purpose", "decision")
    if any(not isinstance(item.get(key), str) or not item[key] for key in required):
        raise ValueError("maintenance archive metadata is incomplete")
    if item["decision"] not in _DECISIONS:
        raise ValueError("unknown maintenance archive retention decision")
    _timestamp(item["created_at"])
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9:_.+-]{0,255}", item["content_id"]):
        raise ValueError("invalid maintenance archive content identity")
    if not isinstance(item.get("owner_links", []), list):
        raise TypeError("maintenance archive owner links must be a list")
    if not isinstance(item.get("protected", False), bool) or not isinstance(
        item.get("pinned", False), bool
    ):
        raise TypeError("maintenance archive protection flags must be booleans")
    if item.get("owner_task") is None and item.get("owner_run") is None:
        raise ValueError("maintenance archive needs a task or run owner")
    if item.get("owner_task") is not None and not isinstance(item["owner_task"], str):
        raise ValueError("invalid maintenance archive task owner")
    if item.get("owner_run") is not None and not isinstance(item["owner_run"], str):
        raise ValueError("invalid maintenance archive run owner")
    return item


def _marker_archives(path: Path) -> list[str]:
    text = read_local_regular_file(path, 1024 * 1024).decode("utf-8")
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return [line.strip() for line in text.splitlines() if line.strip()]
    if not isinstance(value, dict) or value.get("version") != 1:
        raise ValueError("unknown RETAINED-ARTIFACTS marker")
    archives = value.get("archives")
    if not isinstance(archives, list) or not all(isinstance(row, str) for row in archives):
        raise ValueError("unknown RETAINED-ARTIFACTS marker")
    return archives


def _write_marker(path: Path, archives: list[str]) -> None:
    if archives:
        _write_json_atomic(path, {"version": 1, "archives": sorted(set(archives))})
    elif path.exists():
        path.unlink()


def _sync_owner_links(root: Path, path: str, item: dict[str, Any], *, remove: bool) -> None:
    for relative in item.get("owner_links", []):
        marker = _marker_path(root, relative)
        archives = _marker_archives(marker) if marker.exists() else []
        if remove:
            archives = [row for row in archives if row != path]
        elif path not in archives:
            archives.append(path)
        marker.parent.mkdir(parents=True, exist_ok=True)
        _write_marker(marker, archives)


def detach_maintenance_archive_owner(
    root: Path, *, run_id: str, task_id: str
) -> dict[str, int]:
    """Detach a superseded run marker without deleting recovery archives."""
    require_legacy(root)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError("invalid maintenance archive run owner")
    marker_rel = f".ai-task/runs/{run_id}/RETAINED-ARTIFACTS.json"
    marker = _marker_path(root, marker_rel)
    linked = _marker_archives(marker) if marker.exists() else []
    registry = _registry(root)
    detached = 0
    for path, raw in registry["items"].items():
        item = _validate_item(path, raw)
        if item.get("owner_run") != run_id and marker_rel not in item.get(
            "owner_links", []
        ):
            continue
        item["owner_links"] = [
            value for value in item.get("owner_links", []) if value != marker_rel
        ]
        if item.get("owner_run") == run_id:
            item["owner_run"] = None
            item["owner_task"] = item.get("owner_task") or task_id
        detached += 1
    _write_json_atomic(root / _REGISTRY, registry)
    stale = len([path for path in linked if path not in registry["items"]])
    _write_marker(marker, [])
    return {"detached": detached, "stale": stale}


def register_maintenance_archive(
    root: Path,
    state: dict[str, Any],
    *,
    path: str,
    producer: str,
    content_id: str,
    purpose: str,
    owner_task: str | None = None,
    owner_run: str | None = None,
    created_at: str | None = None,
    decision: str = "retained",
    duplicate_of: str | None = None,
    protected: bool = False,
    pinned: bool = False,
    owner_links: list[str] | None = None,
    adopted: bool = False,
) -> None:
    """Atomically register producer metadata before deriving owner markers."""
    require_legacy(root)
    target = _archive_path(root, path)
    info = require_local_metadata(target)
    if stat.S_ISLNK(info.st_mode) or not (
        stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
    ):
        raise ValueError("register a local regular file or directory, never a symlink")
    if owner_run is not None and owner_run not in state.get("runs", {}):
        raise ValueError("maintenance archive run owner does not exist")
    if not producer or len(producer) > 128 or not purpose or len(purpose) > 1000:
        raise ValueError("maintenance archive producer and recovery purpose are required")
    links = list(owner_links or [])
    if owner_run and not links:
        links = [f".ai-task/runs/{owner_run}/RETAINED-ARTIFACTS.json"]
    for link in links:
        _marker_path(root, link)
    registry = _registry(root)
    if path in registry["items"]:
        raise ValueError("maintenance archive is already registered")
    item = {
        "producer": producer,
        "owner_task": owner_task,
        "owner_run": owner_run,
        "content_id": content_id,
        "created_at": created_at or now(),
        "purpose": purpose,
        "protected": protected,
        "pinned": pinned,
        "decision": decision,
        "duplicate_of": duplicate_of,
        "owner_links": sorted(set(links)),
        "source": "adopted" if adopted else "producer",
    }
    _validate_item(path, item)
    if duplicate_of is not None:
        _archive_path(root, duplicate_of)
    registry["items"][path] = item
    _write_json_atomic(root / _REGISTRY, registry)
    _sync_owner_links(root, path, item, remove=False)


def _owner_reason(state: dict[str, Any], item: dict[str, Any]) -> str | None:
    if item.get("protected") or item.get("pinned"):
        return "archive is protected or pinned"
    run_id = item.get("owner_run")
    if not run_id:
        return None
    run = state.get("runs", {}).get(run_id)
    if not isinstance(run, dict):
        return "archive run owner is missing"
    if pid_alive(run.get("pid")) or run.get("status") not in _TERMINAL:
        return "archive owner is active or recovery-owned"
    if run_id in state.get("review_queue", []) or any(
        run.get(key) for key in ("pinned", "protected", "pending_acceptance")
    ):
        return "archive owner is pending or protected"
    return None


def _eligibility(
    root: Path,
    state: dict[str, Any],
    items: dict[str, Any],
    path: str,
    item: Any,
) -> str | None:
    item = _validate_item(path, item)
    reason = _owner_reason(state, item)
    if reason:
        return reason
    if item["decision"] not in {"accepted", "expired"}:
        return "archive retention decision is not accepted or expired"
    duplicate = item.get("duplicate_of")
    if not isinstance(duplicate, str) or duplicate == path:
        return "archive is the only recorded recovery copy"
    survivor = items.get(duplicate)
    try:
        survivor = _validate_item(duplicate, survivor)
    except (ValueError, TypeError):
        return "surviving recovery copy is not registered"
    if survivor["content_id"] != item["content_id"]:
        return "surviving recovery copy has a different content identity"
    survivor_path = _archive_path(root, duplicate)
    try:
        survivor_info = require_local_metadata(survivor_path)
    except (OSError, ValueError):
        return "surviving recovery copy is missing or unavailable"
    if stat.S_ISLNK(survivor_info.st_mode) or not (
        stat.S_ISREG(survivor_info.st_mode) or stat.S_ISDIR(survivor_info.st_mode)
    ):
        return "surviving recovery copy is unsupported"
    target = _archive_path(root, path)
    if target.is_relative_to(survivor_path) or survivor_path.is_relative_to(target):
        return "archive and survivor paths overlap"
    if target.exists() or target.is_symlink():
        try:
            info = require_local_metadata(target)
        except (OSError, ValueError) as exc:
            return str(exc)
        if stat.S_ISLNK(info.st_mode) or not (
            stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
        ):
            return "archive is a symlink or unsupported object"
    return None


def _archive_manifest(path: Path, deadline: float) -> dict[str, tuple[int, str | None]]:
    """Fingerprint regular file bytes, paths and modes within fixed proof bounds."""
    manifest: dict[str, tuple[int, str | None]] = {}
    pending = [path]
    while pending:
        if time.monotonic() >= deadline:
            raise ValueError("archive duplicate proof reached its deadline")
        item = pending.pop()
        info = require_local_metadata(item)
        digest = None
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(item) as children:
                for child in children:
                    if len(manifest) + len(pending) >= 99999 or time.monotonic() >= deadline:
                        raise ValueError("archive duplicate proof reached its entry or time bound")
                    pending.append(Path(child.path))
        elif stat.S_ISREG(info.st_mode):
            digest = _archive_file_digest(item, info, deadline)
        else:
            raise ValueError("archive duplicate proof requires regular files and directories")
        manifest[item.relative_to(path).as_posix()] = (info.st_mode, digest)
    return manifest


def _archive_file_digest(path: Path, info: os.stat_result, deadline: float) -> str:
    digest = hashlib.sha256()
    with open_local_regular_file(path, expected=info) as stream:
        while time.monotonic() < deadline:
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
        else:
            raise ValueError("archive duplicate proof reached its deadline")
    return digest.hexdigest()


def _prove_archive_duplicate(
    root: Path, target: Path, item: dict[str, Any], deadline: float,
) -> dict[str, Any]:
    survivor = _archive_path(root, item["duplicate_of"])
    survivor_info = require_local_metadata(survivor)
    surviving = _archive_manifest(survivor, deadline)
    survivor_hash = hashlib.sha256(json.dumps(surviving, sort_keys=True).encode()).hexdigest()
    proof = item.get("duplicate_proof")
    target_identity = None
    if os.path.lexists(target):
        info = require_local_metadata(target)
        target_identity = [info.st_dev, info.st_ino]
        if any(target.samefile(parent) for parent in (survivor, *survivor.parents) if parent.is_relative_to(root)):
            raise ValueError("archive and survivor are the same or overlapping objects")
        if any(survivor.samefile(parent) for parent in target.parents if parent.is_relative_to(root)):
            raise ValueError("archive and survivor are overlapping objects")
        candidate = _archive_manifest(target, deadline)
    elif not isinstance(proof, dict):
        raise ValueError("missing archive has no recorded duplicate cleanup proof")
    else:
        candidate = {}
        target_identity = proof.get("target_identity")
    observed = {
        "target_identity": target_identity,
        "survivor_identity": [survivor_info.st_dev, survivor_info.st_ino],
        "survivor_hash": survivor_hash,
    }
    if proof is None:
        if candidate != surviving:
            raise ValueError("surviving recovery copy does not match archive contents")
    elif proof != observed or any(surviving.get(name) != info for name, info in candidate.items()):
        raise ValueError("archive or surviving recovery contents changed during cleanup")
    return observed


def _discover_markers(
    root: Path,
    budget: dict[str, int],
    deadline: float,
) -> tuple[list[tuple[str, str]], bool]:
    found: list[tuple[str, str]] = []
    runs = root / ".ai-task/runs"
    if not runs.exists():
        return found, True
    complete = True
    try:
        require_local_metadata(runs)
        with os.scandir(runs) as entries:
            for entry in entries:
                if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                    complete = False
                    break
                budget["remaining"] -= 1
                if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                    continue
                for name in _MARKER_NAMES:
                    marker = Path(entry.path) / name
                    if not marker.exists():
                        continue
                    if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                        complete = False
                        break
                    budget["remaining"] -= 1
                    for archive in _marker_archives(marker):
                        found.append((marker.relative_to(root).as_posix(), archive))
    except (OSError, ValueError):
        complete = False
    return found, complete


def maintenance_archive_audit(
    root: Path,
    state: dict[str, Any],
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
) -> dict[str, Any]:
    if (
        not 1 <= max_entries <= 100000
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 30
    ):
        raise ValueError("maintenance archive audit bounds: 1..100000 entries and 0..30 seconds")
    deadline = time.monotonic() + max_seconds
    budget = {"remaining": max_entries}
    registry = _registry(root)
    report: dict[str, Any] = {
        "registered": 0,
        "eligible": [],
        "retained": [],
        "unknown": [],
        "broken_owner_references": [],
        "complete": True,
        "lower_bound": False,
        "next_action": "inspect unknown archives, then use maintenance-archives adopt or clean --yes",
    }
    items = registry["items"]
    for path, item in sorted(items.items()):
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            report["complete"] = False
            break
        budget["remaining"] -= 1
        report["registered"] += 1
        try:
            reason = _eligibility(root, state, items, path, item)
        except (OSError, ValueError, TypeError) as exc:
            reason = str(exc)
        if reason:
            report["retained"].append({"path": path, "reason": reason})
        else:
            report["eligible"].append(path)
        if isinstance(item, dict):
            for relative in item.get("owner_links", []):
                try:
                    marker = _marker_path(root, relative)
                    if not marker.exists() or path not in _marker_archives(marker):
                        report["broken_owner_references"].append(
                            {"owner_link": relative, "archive": path, "reason": "registered owner link is missing the archive"}
                        )
                except (OSError, ValueError) as exc:
                    report["broken_owner_references"].append(
                        {"owner_link": str(relative), "archive": path, "reason": str(exc)}
                    )
    archive_root = root / _ARCHIVE_ROOT
    if report["complete"] and (archive_root.exists() or archive_root.is_symlink()):
        try:
            info = require_local_metadata(archive_root)
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                report["complete"] = False
                report["unknown"].append(
                    {
                        "path": _ARCHIVE_ROOT.as_posix(),
                        "action": "maintenance root is a symlink or unsupported object",
                    }
                )
            else:
                with os.scandir(archive_root) as entries:
                    for entry in entries:
                        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                            report["complete"] = False
                            break
                        budget["remaining"] -= 1
                        relative = Path(entry.path).relative_to(root).as_posix()
                        if not any(
                            Path(path) == Path(relative)
                            or Path(path).is_relative_to(Path(relative))
                            for path in items
                        ):
                            report["unknown"].append(
                                {
                                    "path": relative,
                                    "action": "inspect and adopt explicitly; retained by default",
                                }
                            )
        except (OSError, ValueError) as exc:
            report["complete"] = False
            report["unknown"].append({"path": _ARCHIVE_ROOT.as_posix(), "action": str(exc)})
    markers, markers_complete = _discover_markers(root, budget, deadline)
    if not markers_complete:
        report["complete"] = False
    for marker, archive in markers:
        if archive not in items or not (_archive_path(root, archive).exists()):
            report["broken_owner_references"].append(
                {"owner_link": marker, "archive": archive, "reason": "owner link points to missing or unregistered archive"}
            )
    report["lower_bound"] = not report["complete"]
    report["entries_scanned"] = max_entries - budget["remaining"]
    return report


def clean_maintenance_archive(
    root: Path,
    state: dict[str, Any],
    *,
    path: str,
    max_entries: int = 10000,
    max_seconds: float = 3,
) -> dict[str, Any]:
    require_legacy(root)
    if (
        not 1 <= max_entries <= 100000
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 30
    ):
        raise ValueError("maintenance archive cleanup bounds: 1..100000 entries and 0..30 seconds")
    deadline = time.monotonic() + max_seconds
    registry = _registry(root)
    items = registry["items"]
    if path not in items:
        raise ValueError("maintenance archive is not registered")
    item = _validate_item(path, items[path])
    reason = _eligibility(root, state, items, path, item)
    if reason:
        raise ValueError(reason)
    target = _archive_path(root, path)
    proof = _prove_archive_duplicate(root, target, item, deadline)
    if item.get("duplicate_proof") is None:
        item["duplicate_proof"] = proof
        _write_json_atomic(root / _REGISTRY, registry)
        _prove_archive_duplicate(root, target, item, deadline)
    budget = {"remaining": max_entries}
    freed = {"files": 0, "bytes": 0}
    complete = True
    if target.exists() or target.is_symlink():
        complete = _clean_temporary(
            root,
            target,
            deadline,
            budget,
            freed,
            item.setdefault("cleanup", {}),
        )
    if complete:
        _sync_owner_links(root, path, item, remove=True)
        del items[path]
    _write_json_atomic(root / _REGISTRY, registry)
    return {
        "path": path,
        "removed": complete,
        "partial": not complete,
        "freed": freed,
        "entries": max_entries - budget["remaining"],
        "continuation": None if complete else item.get("cleanup"),
    }


def maintenance_archive_command(args: Any) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    try:
        with _state_lock(root):
            state = load_state(root)
            action = args.maintenance_archive_action
            if action == "audit":
                print(json.dumps(maintenance_archive_audit(
                    root, state, max_entries=args.max_entries, max_seconds=args.max_seconds
                ), indent=2))
                return
            if action in {"register", "adopt"}:
                register_maintenance_archive(
                    root,
                    state,
                    path=args.path,
                    producer=args.producer,
                    content_id=args.content_id,
                    purpose=args.purpose,
                    owner_task=args.owner_task,
                    owner_run=args.owner_run,
                    created_at=args.created_at,
                    decision=args.decision,
                    duplicate_of=args.duplicate_of,
                    protected=args.protected,
                    pinned=args.pinned,
                    owner_links=args.owner_link,
                    adopted=action == "adopt",
                )
                print("Maintenance archive registered; no data removed.")
                return
            from ai_task.state_files import require_safe_state_ownership

            require_safe_state_ownership(root, action="maintenance archive cleanup")
            _require_confirmation(args.yes)
            print(json.dumps(clean_maintenance_archive(
                root,
                state,
                path=args.path,
                max_entries=args.max_entries,
                max_seconds=args.max_seconds,
            ), indent=2))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        die(f"maintenance archive operation refused: {exc}")


def _require_confirmation(confirmed: bool) -> None:
    if not confirmed:
        raise ValueError("maintenance archive cleanup requires --yes")
