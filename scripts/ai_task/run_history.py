"""Legacy only. Unavailable in ordinary v2. Standing, bounded retention for terminal run history."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from ai_task._shared import now
from ai_task.artifacts import _safe_path, artifact_prune_keep_reasons
from ai_task.local_storage import require_local_metadata
from ai_task.policy import read_config, read_policy, render_policy_toml
from ai_task.project_mode import require_legacy
from ai_task.retention import accepted_run, run_retention_state
from ai_task.runs import parse_iso_timestamp, remove_run_artifacts, run_reference_time
from ai_task.state import (
    _state_lock,
    _state_public_view,
    _write_json_atomic,
    load_state,
    selected_root,
    state_path,
)

_PROGRESS = ".ai-task/cleanup/run-history.json"
_DEFAULTS: dict[str, Any] = {
    "retention_enabled": True,
    "max_age_days": 7,
    "grace_hours": 24,
    "keep_last_per_task": 1,
    "include_failed": False,
}
_TERMINAL = {"done", "dry_run"}


def run_history_config(policy: dict[str, Any]) -> dict[str, Any]:
    """Only an explicit retention gate authorizes whole-run cleanup."""
    raw = policy.get("run_history")
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise TypeError("[run_history] must be a table")
    config = {
        **_DEFAULTS, "retention_enabled": False, **raw,
        "legacy_missing": "retention_enabled" not in raw,
    }
    if not isinstance(config["retention_enabled"], bool):
        raise TypeError("run_history.retention_enabled must be true or false")
    for key, low, high in (
        ("max_age_days", 1, 3650),
        ("grace_hours", 1, 24 * 365),
        ("keep_last_per_task", 1, 1000),
    ):
        value = config[key]
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise ValueError(f"run_history.{key} must be {low}..{high}")
    if not isinstance(config["include_failed"], bool):
        raise TypeError("run_history.include_failed must be true or false")
    return config


def _ref_exists(root: Path, ref: str, deadline: float) -> bool:
    if time.monotonic() >= deadline:
        raise TimeoutError("run-history audit deadline reached")
    result = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", ref],
        cwd=root,
        check=False,
        timeout=max(.001, deadline - time.monotonic()),
    )
    if result.returncode not in {0, 1}:
        raise subprocess.SubprocessError(f"cannot inspect {ref}")
    return result.returncode == 0


def _directory_bytes(path: Path, budget: dict[str, int], deadline: float) -> tuple[int, bool]:
    if not path.exists() and not path.is_symlink():
        return 0, True
    require_local_metadata(path)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("run directory is not a local directory")
    total = 0
    pending = [path]
    while pending:
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            return total, False
        directory = pending.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                    return total, False
                budget["remaining"] -= 1
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise ValueError("symlink in run history retained for inspection")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
                else:
                    raise ValueError("special object in run history retained for inspection")
    return total, True


def _attempt_started(run: dict[str, Any]) -> dt.datetime | None:
    raw = run.get("created_at") or run.get("started_at")
    if isinstance(raw, str):
        try:
            return parse_iso_timestamp(raw)
        except (ValueError, OverflowError):
            pass
    return None


def _accepted_superseded(
    state: dict[str, Any], run: dict[str, Any]
) -> bool:
    if not run_retention_state(state, str(run.get("id", ""))).accepted_superseded:
        return False
    successor = state["runs"][run["accepted_successor_run_id"]]
    started = _attempt_started(run)
    successor_started = _attempt_started(successor)
    return started is not None and successor_started is not None and started < successor_started


def _base_reason(
    root: Path,
    state: dict[str, Any],
    run_id: str,
    run: dict[str, Any],
    artifact_protection: dict[str, str],
    deadline: float,
) -> str | None:
    statuses = set(_TERMINAL)
    superseded = _accepted_superseded(state, run)
    if (run.get("accepted_successor_run_id") or run.get("recovery_retired_at")) and not superseded:
        return "accepted-successor record does not establish a newer acceptance"
    if run.get("status") == "failed" and (run.get("retired_at") or superseded):
        statuses.add("failed")
    if run.get("status") == "backend_unusable" and superseded:
        statuses.add("backend_unusable")
    if run.get("status") == "superseded" and superseded:
        statuses.add("superseded")
    if run.get("status") not in statuses:
        return "active, pending or unsupported run state"
    reason = run_retention_state(state, run_id).reason
    if reason:
        return reason
    if run_id in artifact_protection:
        return artifact_protection[run_id]
    preserved = root / ".ai-task/preserved" / run_id
    if preserved.exists() or preserved.is_symlink():
        return "recovery-owned preservation remains until accepted-successor cleanup"
    if _ref_exists(root, f"refs/ai-task/preserved/{run_id}", deadline):
        return "recovery-owned preservation ref remains until accepted-successor cleanup"
    scope_guard = run.get("scope_guard")
    if (
        not superseded and isinstance(scope_guard, dict)
        and scope_guard.get("snapshot_manifest")
    ) or _ref_exists(root, f"refs/ai-task/snapshots/{run_id}/scope-pre", deadline):
        return "recovery-owned input snapshot remains until accepted-successor cleanup"
    return None


def run_history_audit(
    root: Path,
    state: dict[str, Any],
    policy: dict[str, Any],
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
) -> dict[str, Any]:
    """Read-only exact ownership preview with bounded byte accounting."""
    if (
        not isinstance(max_entries, int)
        or not 1 <= max_entries <= 100000
        or not isinstance(max_seconds, (int, float))
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 30
    ):
        raise ValueError("run-history bounds: 1..100000 entries and 0..30 seconds")
    config = run_history_config(policy)
    deadline = time.monotonic() + max_seconds
    budget = {"remaining": max_entries}
    runs = state.get("runs", {})
    if not isinstance(runs, dict):
        raise TypeError("state runs must be a table")
    artifact_protection = artifact_prune_keep_reasons(
        root, {key: value for key, value in runs.items() if isinstance(value, dict)}
    )
    from ai_task.accepted_successors import successor_prune_keep_reasons
    from ai_task.artifacts import _registry

    artifact_protection.update(successor_prune_keep_reasons(root))
    registry = _registry(root)
    temporary_owners = {
        item.get("run_id") for item in registry["items"].values()
        if isinstance(item, dict) and item.get("kind") == "temporary"
    }
    now_utc = dt.datetime.now(dt.timezone.utc)
    age_cutoff = now_utc - dt.timedelta(days=config["max_age_days"])
    grace_cutoff = now_utc - dt.timedelta(hours=config["grace_hours"])
    candidates: list[tuple[dt.datetime, str]] = []
    protected: dict[str, str] = {}
    rows: dict[str, dict[str, Any]] = {}
    complete = True

    for run_id, raw in sorted(runs.items()):
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            complete = False
            break
        budget["remaining"] -= 1
        if not isinstance(raw, dict):
            protected[run_id] = "unknown run metadata"
            continue
        reason = _base_reason(root, state, run_id, raw, artifact_protection, deadline)
        if reason is None and run_id in temporary_owners:
            reason = "registered temporary output remains; continue artifact cleanup after expiry"
        reference = run_reference_time(raw)
        superseded = _accepted_superseded(state, raw)
        if reason is None and raw.get("status") == "failed" and not config["include_failed"] and not superseded:
            reason = "failed-run inclusion disabled by policy"
        if reason is None and reference is None:
            reason = "missing terminal reference time"
        if reason is None and not superseded and (reference >= age_cutoff or reference >= grace_cutoff):
            reason = "within age or grace retention window"
        if reason:
            protected[run_id] = reason
        else:
            candidates.append((reference, run_id))  # type: ignore[arg-type]
        rows[run_id] = {"task_id": str(raw.get("task_id", "")), "reference": reference}

    by_task: dict[str, list[tuple[bool, dt.datetime, str]]] = {}
    for run_id, raw in runs.items():
        if not isinstance(raw, dict) or raw.get("status") not in _TERMINAL | {"failed", "backend_unusable"}:
            continue
        reference = run_reference_time(raw)
        if reference is not None and not _accepted_superseded(state, raw):
            by_task.setdefault(str(raw.get("task_id", "")), []).append(
                (accepted_run(raw), reference, run_id)
            )
    keep_ids: set[str] = set()
    for items in by_task.values():
        items.sort(reverse=True)
        keep_ids.update(run_id for _, _, run_id in items[: config["keep_last_per_task"]])

    eligible: list[dict[str, Any]] = []
    for _, run_id in sorted(candidates):
        raw = runs[run_id]
        if run_id in keep_ids:
            protected[run_id] = (
                "per-task keep-last accepted final" if accepted_run(raw) else "per-task keep-last"
            )
            continue
        run_dir_rel = str(raw.get("run_dir") or f".ai-task/runs/{run_id}")
        expected = Path(".ai-task/runs") / run_id
        if Path(run_dir_rel) != expected:
            protected[run_id] = "unexpected run directory ownership"
            continue
        try:
            known_bytes, measured = _directory_bytes(
                _safe_path(root, run_dir_rel), budget, deadline
            )
        except (OSError, ValueError) as exc:
            protected[run_id] = str(exc)
            continue
        eligible.append(
            {
                "run_id": run_id,
                "task_id": str(raw.get("task_id", "")),
                "status": str(raw.get("status", "")),
                "known_bytes": known_bytes,
                "bytes_complete": measured,
                "snapshot_ref_remains": False,  # Eligibility already ruled out a live snapshot.
            }
        )
        if not measured:
            complete = False
            break

    return {
        "version": 1,
        "entries_scanned": max_entries - budget["remaining"],
        "enabled": config["retention_enabled"],
        "legacy_missing": config["legacy_missing"],
        "policy": {key: config[key] for key in _DEFAULTS},
        "eligible": eligible if config["retention_enabled"] else [],
        "would_be_eligible": eligible if not config["retention_enabled"] else [],
        "protected": [
            {"run_id": run_id, "reason": reason}
            for run_id, reason in sorted(protected.items())
        ],
        "eligible_count": len(eligible) if config["retention_enabled"] else 0,
        "known_eligible_bytes": sum(row["known_bytes"] for row in eligible),
        "complete": complete,
        "lower_bound": not complete,
        "next_action": (
            "ai-task run-history maintain"
            if config["retention_enabled"] and eligible
            else (
                "ai-task run-history adopt-policy --from-template"
                if not config["retention_enabled"]
                else "none"
            )
        ),
    }


def run_history_maintain(
    root: Path,
    policy: dict[str, Any],
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
    max_runs: int = 1,
) -> dict[str, Any]:
    require_legacy(root)
    if not isinstance(max_runs, int) or not 1 <= max_runs <= 100:
        raise ValueError("run-history max-runs must be 1..100")
    with _state_lock(root, timeout_seconds=min(1, max_seconds)):
        from ai_task.state_files import require_safe_state_ownership

        require_safe_state_ownership(root, action="run-history cleanup")
        state = load_state(root)
        audit = run_history_audit(
            root, state, policy, max_entries=max_entries, max_seconds=max_seconds
        )
        selected = audit["eligible"][:max_runs]
        receipt_path = _safe_path(root, _PROGRESS)
        receipt = {
            "version": 1,
            "updated_at": now(),
            "policy": audit["policy"],
            "selected": [row["run_id"] for row in selected],
            "removed": [],
            "pending": max(0, audit["eligible_count"] - len(selected)),
        }
        _write_json_atomic(receipt_path, receipt)
        for row in selected:
            run_id = row["run_id"]
            if run_id not in state.get("runs", {}):
                continue
            remove_run_artifacts(root, state, run_id, preserve_timing=True)
            receipt["removed"].append(run_id)
            _write_json_atomic(state_path(root), _state_public_view(state))
            _write_json_atomic(receipt_path, receipt)
        return {
            **audit,
            "removed": receipt["removed"],
            "removed_count": len(receipt["removed"]),
            "pending": receipt["pending"],
            "receipt": _PROGRESS,
        }


def adopt_run_history_policy(root: Path, *, from_template: bool) -> dict[str, Any]:
    require_legacy(root)
    if not from_template:
        raise ValueError("run-history adoption requires --from-template")
    config = read_config(root)
    policy_name = str(config.get("default_policy", "default"))
    path = root / ".ai-task/policies" / f"{policy_name}.toml"
    policy = read_policy(root)
    current = policy.get("run_history")
    if current not in (None, {}, {"retention_enabled": False}):
        raise ValueError("custom run-history policy retained; inspect before adoption")
    policy["run_history"] = dict(_DEFAULTS)
    path.write_text(render_policy_toml(policy), encoding="utf-8")
    return {"adopted": True, "path": str(path.relative_to(root)), "policy": dict(_DEFAULTS)}


def run_history_command(args: Any) -> None:
    root = selected_root(args.repo)
    action = args.run_history_action
    if action == "adopt-policy":
        result = adopt_run_history_policy(root, from_template=args.from_template)
    elif action == "audit":
        result = run_history_audit(
            root,
            load_state(root),
            read_policy(root, args.policy),
            max_entries=args.max_entries,
            max_seconds=args.max_seconds,
        )
    else:
        result = run_history_maintain(
            root,
            read_policy(root, args.policy),
            max_entries=args.max_entries,
            max_seconds=args.max_seconds,
            max_runs=args.max_runs,
        )
    print(json.dumps(result, indent=2, ensure_ascii=False))
