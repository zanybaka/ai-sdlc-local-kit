"""Bounded detection and explicit recovery for alternate ``state.json`` files."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

from ai_task._shared import app_path, now
from ai_task.local_storage import decode_evidence
from ai_task.project_mode import LifecycleError, require_legacy, validate_state_payload
from ai_task.state import (
    _state_lock,
    _write_json_atomic,
    require_initialized,
    selected_root,
    state_path,
)

_MAX_STATE_BYTES = 4 * 1024 * 1024
_MAX_AUDIT_ENTRIES = 10000
_MAX_AUDIT_SECONDS = 30.0
# The mutation gate proves ownership safety in two bounded passes: the default
# interactive scan first, then a single escalation to the audit's own supported
# envelope before it reports exhaustion.
_GATE_AUDIT_ENTRIES = _MAX_AUDIT_ENTRIES
_GATE_AUDIT_SECONDS = _MAX_AUDIT_SECONDS
_OWNERSHIP_KEYS = ("runs", "review_queue", "leases")
_NUMBERED_COPY = re.compile(r"^\s*\(\d+\)\s*$")
_COPY_MARKERS = ("conflict", "conflicted", "copy", "duplicate", "backup")
_RECEIPT = ".ai-task/cleanup/state-files.json"


def _recognized_name(name: str) -> bool:
    lowered = name.casefold()
    if lowered == "state.json" or not lowered.endswith(".json"):
        return False
    stem = lowered[:-5]
    if not stem.startswith("state"):
        return False
    suffix = stem[len("state") :]
    return bool(
        suffix
        and (
            _NUMBERED_COPY.fullmatch(suffix)
            or any(marker in suffix for marker in _COPY_MARKERS)
        )
    )


def _relative(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _selected_path(root: Path, raw: str) -> Path:
    candidate = Path(raw)
    if candidate.is_absolute() or ".." in candidate.parts:
        raise ValueError("state-file path must be repository-relative")
    path = root / candidate
    if path.parent != app_path(root) or not _recognized_name(path.name):
        raise ValueError("path is not a recognized alternate state file under .ai-task")
    return path


def _fingerprint(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _ownership_view(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: payload.get(key) for key in _OWNERSHIP_KEYS}


def _summary(payload: dict[str, Any]) -> dict[str, Any]:
    runs = payload.get("runs")
    review = payload.get("review_queue")
    leases = payload.get("leases")
    return {
        "schema_version": payload.get("schema_version"),
        "runs": len(runs) if isinstance(runs, dict) else None,
        "review_queue": len(review) if isinstance(review, list) else None,
        "leases": len(leases) if isinstance(leases, dict) else None,
    }


def _bounded_payload(path: Path, *, state_schema: bool = True) -> dict[str, Any]:
    info = path.stat(follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode):
        return {"status": "symlink", "size_bytes": info.st_size}
    if not stat.S_ISREG(info.st_mode):
        return {"status": "unsupported", "size_bytes": info.st_size}
    if info.st_size > _MAX_STATE_BYTES:
        return {"status": "oversized", "size_bytes": info.st_size}
    try:
        fd = os.open(
            path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or (
                opened.st_dev, opened.st_ino
            ) != (info.st_dev, info.st_ino):
                return {"status": "changed", "size_bytes": info.st_size}
            raw = stream.read(_MAX_STATE_BYTES + 1)
    except OSError as exc:
        return {"status": "unreadable", "size_bytes": info.st_size, "error": str(exc)}
    if len(raw) != info.st_size:
        return {"status": "changed", "size_bytes": len(raw)}
    digest = hashlib.sha256(raw).hexdigest()
    try:
        payload = decode_evidence(raw)
    except (ValueError, TypeError):
        return {"status": "malformed", "size_bytes": len(raw), "sha256": digest}
    if not state_schema:
        return {"status": "valid", "payload": payload}
    try:
        validate_state_payload(payload)
    except LifecycleError:
        return {
            "status": "unrecognized_schema",
            "size_bytes": len(raw),
            "sha256": digest,
        }
    return {
        "status": "valid",
        "size_bytes": len(raw),
        "sha256": digest,
        "payload": payload,
        "schema_summary": _summary(payload),
        "ownership": _ownership_view(payload),
    }


def _public_row(root: Path, path: Path, canonical: dict[str, Any]) -> dict[str, Any]:
    info = path.stat(follow_symlinks=False)
    parsed = _bounded_payload(path)
    row: dict[str, Any] = {
        "path": _relative(root, path),
        "size_bytes": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "status": parsed["status"],
        "schema_summary": parsed.get("schema_summary"),
        "canonical_divergence": None,
        "affects_ownership": True,
        "next_action": "preserve the alternate and compare ownership with the project owner",
    }
    if parsed["status"] == "valid" and canonical.get("status") == "valid":
        ownership_changed = parsed["ownership"] != canonical["ownership"]
        row["canonical_divergence"] = {
            "same_bytes": parsed.get("sha256") == canonical.get("sha256"),
            "schema_version_changed": (
                parsed["schema_summary"].get("schema_version")
                != canonical["schema_summary"].get("schema_version")
            ),
            "ownership_changed": ownership_changed,
            "run_count_delta": (
                (parsed["schema_summary"].get("runs") or 0)
                - (canonical["schema_summary"].get("runs") or 0)
            ),
            "review_queue_count_delta": (
                (parsed["schema_summary"].get("review_queue") or 0)
                - (canonical["schema_summary"].get("review_queue") or 0)
            ),
        }
        row["affects_ownership"] = ownership_changed
    elif parsed["status"] == "valid":
        row["canonical_divergence"] = {"canonical_status": canonical.get("status")}
    return row


def alternate_state_audit(
    root: Path,
    *,
    max_entries: int = 256,
    max_seconds: float = 1,
    checked_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect immediate ``.ai-task`` entries without following links or exposing content."""
    if (
        not isinstance(max_entries, int)
        or not 1 <= max_entries <= _MAX_AUDIT_ENTRIES
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= _MAX_AUDIT_SECONDS
    ):
        raise ValueError("state-file audit bounds: 1..10000 entries and 0..30 seconds")
    deadline = time.monotonic() + max_seconds
    canonical_path = state_path(root)
    canonical_before = _fingerprint(canonical_path)
    if canonical_before is None:
        canonical = {"status": "missing"}
    elif checked_state is None:
        canonical = _bounded_payload(canonical_path)
    elif canonical_before[2] > _MAX_STATE_BYTES:
        # A capture snapshot must not relax the alternate-ledger barrier.
        canonical = {"status": "oversized"}
    else:
        canonical = {"status": "valid", "schema_summary": _summary(checked_state),
                     "ownership": _ownership_view(checked_state)}
    entries: list[dict[str, Any]] = []
    scanned = 0
    complete = True
    interrupted = False
    directory = app_path(root)
    if directory.exists():
        try:
            with os.scandir(directory) as children:
                for child in children:
                    if scanned >= max_entries or time.monotonic() >= deadline:
                        complete = False
                        break
                    scanned += 1
                    if not _recognized_name(child.name):
                        continue
                    path = Path(child.path)
                    try:
                        entries.append(_public_row(root, path, canonical))
                    except FileNotFoundError:
                        complete = False
                        interrupted = True
        except OSError:
            complete = False
            interrupted = True
    canonical_raced = canonical_before != _fingerprint(canonical_path)
    complete = complete and time.monotonic() < deadline
    if canonical_raced:
        complete = False
        for row in entries:
            row["affects_ownership"] = True
            row["canonical_divergence"] = {"canonical_changed_during_scan": True}
    barriers = sum(bool(row["affects_ownership"]) for row in entries)
    if complete and barriers == 0:
        next_action = "none"
    elif barriers:
        next_action = (
            "preserve all copies and check ownership with the project owner. "
            "In a legacy project only, inspect each reported path with "
            "`ai-task state-files inspect --path <path>`"
        )
        if not complete:
            next_action += "; scan incomplete — more entries may exist beyond the bound"
    else:
        next_action = (
            "bounded scan incomplete; ownership proof is a lower bound — retry "
            "the scan once writes stop. In a legacy project only, use "
            "`ai-task state-files audit --max-entries 10000 --max-seconds 30`. "
            "If still incomplete, retain all copies for owner review"
        )
    return {
        "read_only": True,
        "entries_scanned": scanned,
        "complete": complete,
        "scan_interrupted": interrupted,
        "lower_bound": not complete,
        "canonical": {
            "path": ".ai-task/state.json",
            "status": canonical.get("status"),
            "schema_summary": canonical.get("schema_summary"),
            "changed_during_scan": canonical_raced,
        },
        "alternates": entries,
        "alternate_count": len(entries),
        "ownership_barriers": barriers,
        "safe_for_mutation": complete and barriers == 0,
        "next_action": next_action,
    }


def require_safe_state_ownership(root: Path, *, action: str, checked_state: dict[str, Any] | None = None) -> None:
    canonical_path = state_path(root)
    # The gate is one ownership proof spanning both passes, not per-pass
    # verdicts: canonical identity is pinned before the screen and verified
    # again at the final decision, so a rewrite landing in the gap between
    # passes — invisible to either pass-local changed_during_scan flag —
    # cannot clear a stale caller snapshot. _fingerprint compares (dev, ino,
    # size, mtime_ns): an atomic save lands on a new inode and an in-place
    # write moves size or nanosecond mtime, so every observed write differs.
    canonical_baseline = _fingerprint(canonical_path)
    # Capture callers pin and confirm their own descriptor-checked snapshot
    # around this scan. Never reopen it through the small audit reader.
    options = {} if checked_state is None else {"checked_state": checked_state}
    report = alternate_state_audit(root, **options)
    if (
        not report["complete"]
        and not report["ownership_barriers"]
        and not report["canonical"]["changed_during_scan"]
    ):
        # An incomplete screen without an observed barrier is a lower bound,
        # not a refusal: re-prove inside the audit's supported envelope so
        # unrelated .ai-task history cannot force manual relocation. An
        # observed canonical race is different: callers may already hold a
        # state snapshot the race just invalidated, so another audit pass can
        # never clear it — the gate must refuse and let the caller retry.
        report = alternate_state_audit(
            root,
            max_entries=_GATE_AUDIT_ENTRIES,
            max_seconds=_GATE_AUDIT_SECONDS,
            **options,
        )
    canonical_changed = _fingerprint(canonical_path) != canonical_baseline
    if report["safe_for_mutation"] and not canonical_changed:
        return
    barriers = report["ownership_barriers"]
    if barriers:
        detail = "alternate state metadata can affect ownership decisions"
        if not report["complete"]:
            detail += "; the bounded scan is also incomplete (a lower bound)"
            if report["canonical"]["changed_during_scan"]:
                detail += " and the canonical state.json changed during the scan"
        raise ValueError(
            f"{action} retained: {detail}; preserve all copies and pause changes. "
            "Ask the project owner to compare the alternate files with "
            ".ai-task/state.json and verify ownership before retrying"
        )
    if report["canonical"]["changed_during_scan"]:
        incomplete_reason = "the canonical state.json changed during the scan"
    elif canonical_changed:
        incomplete_reason = (
            "the canonical state.json changed between the bounded audit "
            "passes of the same gate"
        )
    elif report["scan_interrupted"]:
        incomplete_reason = (
            "an .ai-task entry vanished or the directory could not be scanned "
            "during the audit"
        )
    elif report["entries_scanned"] >= _GATE_AUDIT_ENTRIES:
        incomplete_reason = (
            f"the supported {_GATE_AUDIT_ENTRIES}-entry scan bound was reached"
        )
    else:
        incomplete_reason = (
            f"the bounded scan stopped after {report['entries_scanned']} "
            "visited entries"
        )
    raise ValueError(
        f"{action} retained: {incomplete_reason}, so alternate-state ownership "
        "proof is incomplete (a lower bound with no conflict observed); retry "
        "the command once writes stop. If the scan stays incomplete, "
        "preserve all copies and ask the project owner to check access, "
        "entry count and ownership in .ai-task"
    )


def _one(root: Path, raw_path: str) -> dict[str, Any]:
    path = _selected_path(root, raw_path)
    if not path.exists() and not path.is_symlink():
        raise ValueError("alternate state file not found")
    canonical = (
        _bounded_payload(state_path(root))
        if state_path(root).exists()
        else {"status": "missing"}
    )
    return _public_row(root, path, canonical)


def _receipt(root: Path) -> dict[str, Any]:
    path = root / _RECEIPT
    if not os.path.lexists(path):
        return {"version": 1, "events": []}
    parsed = _bounded_payload(path, state_schema=False)
    payload = parsed.get("payload")
    if (
        parsed["status"] != "valid"
        or not isinstance(payload, dict)
        or payload.get("version") != 1
        or not isinstance(payload.get("events"), list)
    ):
        raise ValueError("state-file recovery receipt is invalid; inspect before continuing")
    return payload


def _record(root: Path, receipt: dict[str, Any], event: dict[str, Any]) -> None:
    receipt["events"].append(event)
    receipt["events"] = receipt["events"][-100:]
    _write_json_atomic(root / _RECEIPT, receipt)


def adopt_alternate_state(root: Path, *, path: str, confirmed: bool) -> dict[str, Any]:
    require_legacy(root)
    if not confirmed:
        raise ValueError("state-file adoption requires --yes")
    with _state_lock(root):
        selected = _selected_path(root, path)
        receipt = _receipt(root)
        parsed = _bounded_payload(selected)
        payload = parsed.get("payload")
        if parsed["status"] != "valid" or not isinstance(payload, dict):
            raise ValueError("only a local, bounded, valid state object can be adopted")
        canonical = state_path(root)
        backup: str | None = None
        if canonical.exists():
            current = _bounded_payload(canonical)
            current_payload = current.get("payload")
            if current["status"] != "valid" or not isinstance(current_payload, dict):
                raise ValueError("canonical state is invalid; preserve and repair it before adoption")
            digest = str(current["sha256"])
            backup_path = root / ".ai-task/maintenance/state-files" / f"canonical-{digest[:16]}.json"
            if not backup_path.exists():
                _write_json_atomic(backup_path, current_payload)
            backup = _relative(root, backup_path)
        _write_json_atomic(canonical, payload)
        event = {
            "action": "adopt",
            "at": now(),
            "path": _relative(root, selected),
            "alternate_sha256": parsed.get("sha256"),
            "canonical_backup": backup,
        }
        _record(root, receipt, event)
        return {**event, "alternate_retained": True}


def discard_alternate_state(root: Path, *, path: str, confirmed: bool) -> dict[str, Any]:
    require_legacy(root)
    if not confirmed:
        raise ValueError("state-file removal requires --yes")
    with _state_lock(root):
        selected = _selected_path(root, path)
        if not selected.exists() and not selected.is_symlink():
            raise ValueError("alternate state file not found")
        parsed = _bounded_payload(selected)
        event = {
            "action": "discard",
            "at": now(),
            "path": _relative(root, selected),
            "status": parsed["status"],
            "sha256": parsed.get("sha256"),
        }
        _record(root, _receipt(root), event)
        selected.unlink()
        return event


def state_files_command(args: Any) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    action = args.state_files_action
    if action in {"audit", "doctor"}:
        result = alternate_state_audit(
            root, max_entries=args.max_entries, max_seconds=args.max_seconds
        )
    elif action == "inspect":
        result = _one(root, args.path)
    elif action == "adopt":
        result = adopt_alternate_state(root, path=args.path, confirmed=args.yes)
    else:
        result = discard_alternate_state(root, path=args.path, confirmed=args.yes)
    print(json.dumps(result, indent=2, ensure_ascii=False))
