"""Legacy maintenance only. V2 uses v2_housekeeping and its own diagnostics."""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from ai_task._shared import now
from ai_task.artifacts import _safe_path, artifact_audit
from ai_task.legacy_artifacts import adopt_legacy_artifacts
from ai_task.local_storage import require_local_metadata
from ai_task.project_mode import require_legacy
from ai_task.review_queue import reconcile_review_queue
from ai_task.state import (
    StateLockTimeoutError,
    _state_lock,
    _state_public_view,
    _write_json_atomic,
    load_state,
    state_path,
)
from ai_task.storage import storage_audit
from ai_task.worktree_inventory import read_worktree_inventory, save_worktree_inventory
from ai_task.worktree_lock import WorktreeMaintenanceBusy
from ai_task.worktree_maintenance import maintain_worktrees

_OUTCOME = ".ai-task/cleanup/housekeeping.json"
_REFUSALS = (ValueError, TypeError, OSError, KeyError, subprocess.SubprocessError, StateLockTimeoutError)
_BOUNDS = (TimeoutError, subprocess.TimeoutExpired, StateLockTimeoutError, WorktreeMaintenanceBusy)
_DETAIL_LIMIT = 20
_CONTINUE = "continue with `ai-task housekeeping --phase wave` at the next boundary"
_AUDIT = "inspect with `ai-task storage audit`"
_INSPECT = {
    "review_queue": "check review queue ownership with the project owner before retrying",
    "legacy": "inspect legacy ownership with `ai-task artifacts adopt-legacy --dry-run`",
    "worktrees": "inspect checkout and receipts with `ai-task cleanup --maintain --dry-run`",
    "worktree_caches": "inspect the exact generation with `ai-task worktree-cache preview --run-id <run-id>`",
    "accepted_successors": "inspect predecessor and accepted successor with `ai-task storage audit`",
    "temporary": "inspect the registered owner with `ai-task artifacts audit`",
    "project_outputs": "inspect producer ownership with `ai-task project-outputs audit`",
    "run_history": "inspect run ownership with `ai-task run-history audit`",
    "storage": _AUDIT,
}
_EXPECTED_RETENTION = {
    "active, pending acceptance or unknown run", "live run process",
    "pending review/acceptance queue", "pinned/protected/pending acceptance",
    "task lease remains", "checkout/recovery ownership remains",
    "recovery-owned run has no retired accepted successor", "pinned/protected/pending review",
    "final evidence, unregistered temporary/unknown roots and recovery history retained",
    "no supported old scope producer manifest; unknown material retained",
    "artifact retention disabled; legacy adoption skipped", "worktree maintenance disabled by project policy",
    "finish review or recovery first; run is not terminal", "run process is still alive",
    "explicit keep, pin or pending acceptance", "pending review queue",
    "review-owned cache requires explicit eviction", "cache retained for an existing preservation checkpoint",
    "task lease remains; finish its owner before checkout release",
    "creation receipt's creator process is still alive",
    "ordinary maintenance retains final/protected/preserved evidence",
    "retention disabled; choose [artifacts] retention_enabled explicitly", "protected result",
    "pinned/protected/unknown metadata", "not expired", "terminal scratch grace period has not expired",
}


def _inspection_key(row: dict[str, Any]) -> tuple[str, ...]:
    reason = re.sub(r"timed out after [0-9.]+ seconds", "timed out", row["reason"])
    return row["stage"], row.get("run_id", ""), row.get("path", ""), reason


def _prior_inspections(saved: dict[str, Any]) -> set[tuple[str, ...]]:
    outcome = saved.get("outcome")
    summary = outcome.get("wave_summary") if isinstance(outcome, dict) else None
    rows = summary.get("blockers") if isinstance(summary, dict) else None
    if not isinstance(rows, list):
        return set()
    return {
        _inspection_key(row) for row in rows[:_DETAIL_LIMIT]
        if isinstance(row, dict) and all(isinstance(row.get(key), str) for key in ("stage", "reason"))
        and all(isinstance(row.get(key, ""), str) for key in ("run_id", "path"))
    }


def _inspection_action(stage: str, row: dict[str, Any]) -> str:
    if stage == "worktrees" and row.get("path", "").startswith(".ai-task/cleanup/captures/"):
        return "inspect capture ownership with `ai-task storage capture-refs inspect`"
    if stage == "worktrees" and row.get("run_id"):
        return "run `ai-task cleanup --maintain --dry-run --run-id <run-id>`; use `--retry-run <run-id>` after confirming ownership"
    if stage == "project_outputs" and row["reason"] == "unregistered producer output retained":
        return _INSPECT[stage] + "; send the path and known lower-bound bytes to Product"
    return _INSPECT[stage]


def _storage_findings(outcome: dict[str, Any]) -> Iterator[tuple[dict[str, Any], str]]:
    """Use the audit's existing observations without another filesystem walk."""
    captures = outcome["capture_checkpoints"]
    capture_action = "inspect capture ownership with `ai-task storage capture-refs inspect`"
    for row in captures["inspection_examples"]:
        owners = row["owners"]
        path = row["path"] if row["directory_present"] else row["refs"][0]["ref"]
        yield {"path": path, "reason": row["reason"],
               **({"run_id": owners[0]} if len(owners) == 1 else {})}, (
            capture_action + "; use `ai-task cleanup --maintain --retry-run <run-id>` after repair"
            if len(owners) == 1 else capture_action
        )
    for name, row in outcome["namespaces"].items():
        for item in row.get("inspection_examples", []):
            yield item, item["next_action"]
        if row.get("blocked_reason"):
            yield row.get("blocked", {"path": row["path"], "reason": row["blocked_reason"]}), (
                f"inspect this entry in the {name} namespace and verify its owner without following links"
            )
    for section in ("snapshot_refs", "preservation_refs", "registered_artifacts", "capture_checkpoints"):
        row = outcome[section]
        if row.get("blocked_reason"):
            yield {"path": row.get("prefix", {
                "registered_artifacts": ".ai-task/artifact-lifecycle.json",
                "capture_checkpoints": ".ai-task/cleanup/worktree-maintenance.json",
            }.get(section)), "reason": row["blocked_reason"]}, (
                capture_action if section == "capture_checkpoints" else _AUDIT
            )
    for row in outcome["snapshots"]["retained"]:
        yield row, "inspect the run's input-snapshot manifest and its Git refs"
    archives = outcome["maintenance_archives"]
    for row in archives["broken_owner_references"]:
        yield {"path": row["owner_link"], "reason": row["reason"]}, "inspect with `ai-task maintenance-archives audit`"
    for row in archives["unknown"]:
        yield {"path": row["path"], "reason": row["action"]}, "inspect with `ai-task maintenance-archives audit`"


def _previous(root: Path) -> dict[str, Any]:
    path = _safe_path(root, _OUTCOME)
    if not path.exists():
        return {"version": 1, "seen_retained": []}
    require_local_metadata(path)
    if path.stat().st_size > 256 * 1024:
        raise ValueError("housekeeping outcome exceeds 256 KiB; inspect before continuing")
    saved = json.loads(path.read_text())
    if not isinstance(saved, dict) or saved.get("version") != 1 or not isinstance(saved.get("seen_retained"), list):
        raise ValueError("unknown housekeeping outcome; retain for inspection")
    return saved


def _worktree_passes(
    root: Path, policy: dict[str, Any], *, drain: bool, phase: str, **limits: Any,
) -> Iterator[dict[str, Any]]:
    # Wave reporting returns to dispatch even under concurrent arrivals.
    # Final close can exhaust a stable backlog of any size.
    deadline = time.monotonic() + 120 if phase == "wave" else math.inf
    stalled: set[tuple] = set()
    while True:
        outcome = maintain_worktrees(root, policy, **limits)
        pending = outcome.get("pending", [])
        scan = outcome.get("scan_continuation", {})
        receipt = outcome.get("receipt_scan_continuation", {})
        if not drain or not (pending or scan.get("bounded")):
            yield outcome
            return
        if any(outcome.get(key) for key in (
            "removed", "reconciled", "checkpoint_retired", "committed_proof_batches",
        )):
            stalled.clear()
        else:
            position = (scan.get("cursor"), receipt.get("cursor"),
                        tuple((row.get("run_id"), row["reason"]) for row in pending))
            if position in stalled:
                outcome["drain_stop"] = "no further progress with the maximum slice allowance"
                yield outcome
                return
            stalled.add(position)
        seconds = min(30, deadline - time.monotonic())
        if seconds <= 0:
            outcome["drain_stop"] = "wave time allowance reached; continuation saved"
            yield outcome
            return
        yield outcome
        limits.update(max_entries=100000, max_seconds=seconds)


def _recorded_active_runs(root: Path, deadline: float, max_entries: int) -> int | None:
    """One bounded state snapshot. It cannot prove the absence of other writers."""
    from ai_task.local_storage import decode_evidence, read_local_regular_file
    from ai_task.project_mode import (
        WORKTREE_PASS_BYTES,
        LifecycleError,
        validate_state_payload,
    )
    from ai_task.resume_plan import _ACTIVE, _TERMINAL

    def check_time() -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError

    try:
        path = state_path(root)
        info = require_local_metadata(path)
        if info.st_nlink != 1:
            return None
        data = read_local_regular_file(path, WORKTREE_PASS_BYTES, expected=info)
        snapshot = decode_evidence(data, max_entries=max_entries, check_time=check_time)
        validate_state_payload(snapshot)
        runs = snapshot["runs"]
        if len(runs) > max_entries:
            return None
        active = 0
        for key, run in runs.items():
            status = run.get("status")
            if not key or run.get("id", key) != key:
                return None
            if status in _ACTIVE:
                active += 1
            elif status not in _TERMINAL and status != "dry_run":
                return None
        check_time()
        return active
    except (LifecycleError, OSError, TypeError, ValueError):
        return None


def _wave_hold(root: Path, phase: str, *, automatic: bool, deadline: float, max_entries: int) -> dict[str, Any]:
    """Legacy has no exclusive writer fence. Even an explicit window stays read-only."""
    window = not automatic and phase in {"wave", "close"}
    active = None
    if window:
        active = _recorded_active_runs(root, deadline, max_entries)
        reason = "legacy cannot confirm exclusive access or revoke outstanding writers"
        if active is None:
            reason = "run activity unknown. " + reason
        elif active:
            reason = f"recorded active runs = {active}. " + reason
        action = "retain all versions and inspect writer ownership before cleanup"
    else:
        reason = "cleanup deferred until an explicit wave or close window"
        action = _CONTINUE
    detail = {"stage": "wave_window", "reason": reason, "next_action": action}
    return {
        "phase": phase, "available": False, "changed": False, "deferred": True,
        "reason": reason, "known_freed_bytes": 0,
        "cleanup_health": {"status": "ownership_barrier" if window else "unresolved_lower_bound",
                           "complete": False, "eligible_leftovers": None, "next_action": action},
        "wave_summary": {
            "active_runs": active, "progress": {},
            "blockers": [{**detail, "repeated": False}] if window else [], "blocker_count": int(window),
            "resumable": [] if window else [detail], "resumable_count": int(not window),
        },
    }


def housekeeping_pass(
    root: Path, policy: dict[str, Any], *, phase: str = "wave",
    max_seconds: float = 16, max_entries: int | None = None,
    max_runs: int | None = None,
    run_id: str | None = None, drain_worktrees: bool = False, _automatic: bool = False,
) -> dict[str, Any]:
    """Run bounded standing cleanup; enabled run retention authorizes history pruning."""
    from ai_task.policy import wave_windows_enabled
    from ai_task.project_mode import require_legacy_mode

    require_legacy_mode(root)
    delivery_boundary = phase in {"terminal", "wave"}
    worktree_entries = 30000 if max_entries is None and delivery_boundary else max_entries
    worktree_runs = 3 if max_runs is None and delivery_boundary else max_runs
    max_entries = 10000 if max_entries is None else max_entries
    max_runs = 1 if max_runs is None else max_runs
    worktree_entries = max_entries if worktree_entries is None else worktree_entries
    worktree_runs = min(100, max_entries) if phase == "close" else (
        max_runs if worktree_runs is None else worktree_runs
    )
    if (phase not in {"adoption", "terminal", "wave", "close"}
        or not math.isfinite(max_seconds) or not 0 < max_seconds <= 30
        or not 2 <= max_entries <= 100000 or not 1 <= max_runs <= 100):
        raise ValueError("housekeeping bounds: 0..30 seconds, 2..100000 entries, 1..100 runs")
    if wave_windows_enabled(root, policy):
        return _wave_hold(root, phase, automatic=_automatic,
                          deadline=time.monotonic() + max_seconds, max_entries=max_entries)
    from ai_task.state_files import require_safe_state_ownership

    require_legacy(root)
    require_safe_state_ownership(root, action="housekeeping")
    deadline = time.monotonic() + max_seconds
    _previous(root)  # Fail closed before changing data if our own metadata is unknown.
    report: dict[str, Any] = {
        "phase": phase, "removed_worktrees": [], "pending_worktrees": [], "removed_temporary_roots": [],
        "removed_temporary_files": 0, "known_freed_bytes": 0,
        "worktree_bytes_known": False, "adopted": 0, "reconciled": 0,
        "retained": [], "continuation": {}, "worktree_scanned": 0,
        "worktree_entry_allowance": worktree_entries, "worktree_owner_allowance": worktree_runs,
        "worktree_pending_count": 0,
        "worktree_skipped": 0, "resumed_worktrees": [],
        "review_queue_scanned": 0, "review_queue_repaired": 0,
        "review_queue_pending": 0,
        "removed_history_runs": [], "history_pending": 0,
        "retired_successor_ownership": [], "successor_pending": 0,
        "removed_project_outputs": [], "project_output_bytes": 0,
        "removed_worktree_caches": [], "worktree_cache_bytes": 0,
        "storage_warnings": [], "storage_pressure": None, "cleanup_health": {
            "status": "unresolved_lower_bound", "eligible_leftovers": 0,
            "complete": False, "next_action": "run `ai-task storage audit`",
        },
    }
    residue: dict[str, Any] = {"count": None, "by_owner": None, "count_complete": False,
        "logical_bytes": None, "bytes_complete": False, "oldest_known_created_at": None}
    blockers: dict[tuple[str, ...], dict[str, Any]] = {}
    resumable: list[dict[str, Any]] = []
    checkpoint_retirements = project_files = legacy_manifests = 0
    cache_inspection_required = False

    def finding(stage: str, row: dict[str, Any], *, action: str | None = None, resume: bool = False) -> None:
        detail = {"stage": stage, "reason": str(row["reason"]).replace(f"{root}/", "")[:512]}
        detail.update({key: row[key] for key in ("run_id", "path", "bytes", "bytes_lower_bound") if key in row})
        detail["next_action"] = action or (_CONTINUE if resume else _inspection_action(stage, detail))
        if resume:
            resumable.append(detail)
        else:
            blockers[_inspection_key(detail)] = detail

    def remaining(cap: float) -> float:
        return min(cap, max(0.0, deadline - time.monotonic()))

    def retain(stage: str, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            report["retained"].append({"stage": stage, **{
                key: row[key] for key in ("run_id", "path", "reason") if key in row
            }})
            reason = row["reason"]
            if reason in _EXPECTED_RETENTION or reason.startswith("task lease remains (held by run "):
                continue
            finding(stage, row, resume=reason.startswith("assessment interrupted; continuation retained:"))

    for stage in (
        "review_queue", "legacy", "worktree_caches", "worktrees", "accepted_successors", "temporary",
        "project_outputs", "run_history", "storage"
    ):
        if stage == "worktree_caches" and not policy.get("cleanup", {}).get("worktree_cache_prepare_profile"):
            continue
        seconds = remaining(10 if stage == "worktrees" else 3)
        if seconds <= 0:
            report["continuation"][stage] = "next bounded pass; shared deadline reached"
            finding(stage, {"reason": "shared housekeeping deadline reached before this stage"}, resume=True)
            continue
        try:
            if stage == "review_queue":
                with _state_lock(root, timeout_seconds=min(.1, seconds)):
                    state = load_state(root)
                    outcome = reconcile_review_queue(
                        state,
                        max_entries=max_entries,
                        deadline=time.monotonic() + remaining(3),
                    )
                    if outcome["state_changed"]:
                        _write_json_atomic(state_path(root), _state_public_view(state))
                report["review_queue_scanned"] = outcome["scanned"]
                report["review_queue_repaired"] = outcome["repaired"]
                report["review_queue_pending"] = outcome["pending"]
                report["continuation"][stage] = outcome["continuation"]
                if outcome["pending"]:
                    finding(stage, {"reason": "review queue scan reached its maintenance bound"}, resume=True)
            elif stage == "legacy":
                with _state_lock(root, timeout_seconds=min(.1, seconds)):
                    seconds = remaining(3)
                    if seconds <= 0:
                        raise TimeoutError("shared housekeeping deadline reached")
                    outcome = adopt_legacy_artifacts(root, policy,
                        max_entries=min(100, max_entries), max_seconds=seconds)
                report["adopted"] = len(outcome["adopted"])
                legacy_manifests = len(outcome.get("snapshot_manifests", []))
                pending = outcome.get("next_snapshot", {})
                report["continuation"][stage] = {
                    "run": outcome.get("continuation"), "snapshots": dict(list(pending.items())[:20]),
                    "pending_snapshot_runs": len(pending),
                }
                for rid in list(pending)[:_DETAIL_LIMIT]:
                    finding(stage, {"run_id": rid, "reason": "legacy snapshot assessment is incomplete"}, resume=True)
                if outcome.get("assessment_bounded"):
                    finding(stage, {"reason": "legacy assessment reached its time or entry bound"}, resume=True)
            elif stage == "worktree_caches":
                from ai_task.worktree_cache import maintain_worktree_caches

                outcome = maintain_worktree_caches(
                    root, policy, max_entries=worktree_entries, max_seconds=seconds,
                    max_runs=worktree_runs, run_id=run_id, apply=True,
                )
                report["removed_worktree_caches"] = outcome["removed"]
                report["worktree_cache_bytes"] = outcome["freed"]["bytes"]
                report["continuation"][stage] = None
                if not outcome["inventory_complete"]:
                    report["continuation"][stage] = "next bounded worktree cache pass"
                    for row in outcome["pending"] or [{"reason": "worktree cache scan reached its maintenance bound"}]:
                        finding(stage, row, resume=True)
                cache_inspection_required = any(row.get("quarantine_path") for row in outcome["retained"])
            elif stage == "worktrees":
                # Preservation saves state itself; never retain the state lock here.
                started = time.monotonic()
                for outcome in _worktree_passes(root, policy, drain=drain_worktrees, phase=phase,
                    max_runs=worktree_runs, max_entries=worktree_entries, max_seconds=seconds,
                    run_id=run_id, resume_progress=run_id is not None, retire_reviewed=True):
                    report["worktree_passes"] = report.get("worktree_passes", 0) + 1
                    report["removed_worktrees"].extend(outcome["removed"])
                    report["worktree_scanned"] += outcome.get("scanned", 0)
                    report["worktree_skipped"] += outcome.get("skipped_count", 0)
                    report["resumed_worktrees"] = list(dict.fromkeys(
                        [*report["resumed_worktrees"], *outcome.get("resumed", [])]
                    ))[:20]
                    report["reconciled"] += len(outcome.get("reconciled", []))
                    checkpoint_retirements += len(outcome.get("checkpoint_retired", []))
                    retain(stage, outcome.get("retained", []))
                if drain_worktrees:
                    deadline += max(0, time.monotonic() - started - seconds)
                report["pending_worktrees"] = outcome.get("pending", [])[:20]
                report["worktree_pending_count"] = len(outcome.get("pending", []))
                report["continuation"][stage] = outcome.get(
                    "scan_continuation", outcome.get("continuation")
                )
                stop = outcome.get("drain_stop", "")
                if stop:
                    report["worktree_drain_stop"] = stop
                stalled = stop.startswith("no further progress")
                for row in report["pending_worktrees"]:
                    finding(stage, {**row, "reason": stop + ": " + row["reason"]} if stalled else row, resume=not stalled)

                scan = outcome.get("scan_continuation", {})
                receipt_scan = outcome.get("receipt_scan_continuation", {})
                stopped = receipt_scan.get("stopped_early")
                if scan.get("bounded") and not report["pending_worktrees"] and not (stopped or "").startswith("cannot inspect"):
                    finding(stage, {"reason": stop or stopped or "worktree scan reached its maintenance bound"}, resume=not stalled)
            elif stage == "temporary":
                with _state_lock(root, timeout_seconds=min(.1, seconds)):
                    seconds = remaining(3)
                    if seconds <= 0:
                        raise TimeoutError("shared housekeeping deadline reached")
                    outcome = artifact_audit(root, load_state(root), policy,
                        max_entries=max_entries, max_seconds=seconds,
                        clean=True, inventory=False)
                report["removed_temporary_roots"] = outcome["removed"]
                report["removed_temporary_files"] = outcome["freed"]["files"]
                report["known_freed_bytes"] = outcome["freed"]["bytes"]
                report["reconciled"] += len(outcome.get("reconciled", []))
                report["continuation"][stage] = outcome.get("continuation")
                refused = {row.get("path") for row in outcome["retained"]}
                for path in outcome["partial"]:
                    if path not in refused:
                        finding(stage, {"path": path, "reason": "temporary cleanup reached its maintenance bound"}, resume=True)
                if not outcome.get("registry_complete", True):
                    finding(stage, {"reason": "artifact registry scan reached its maintenance bound"}, resume=True)
            elif stage == "accepted_successors":
                from ai_task.accepted_successors import maintain_accepted_successors

                outcome = maintain_accepted_successors(
                    root,
                    policy,
                    max_entries=max_entries,
                    max_seconds=seconds,
                    max_runs=min(100, max_entries) if phase == "close" else max_runs,
                )
                report["retired_successor_ownership"] = outcome["retired"]
                report["successor_pending"] = outcome["pending"]
                report["continuation"][stage] = (
                    "next bounded pass" if outcome["pending"] else None
                )
                for row in outcome["resumable"]:
                    finding(stage, row, resume=True)
                handled = set(outcome["retired"]) | {
                    row["run_id"] for key in ("retained", "resumable") for row in outcome[key]
                }
                for row in outcome["eligible"]:
                    if row["run_id"] not in handled:
                        finding(stage, {"run_id": row["run_id"], "reason": "successor retirement is queued for a bounded pass"}, resume=True)
                        break
                if not outcome["complete"]:
                    finding(stage, {"reason": "successor eligibility scan reached its maintenance bound"}, resume=True)
                for row in outcome["protected"]:
                    if row["reason"] in {
                        "accepted commit has no independent release ref",
                        "superseded attempt records a different accepted successor", "unknown artifact metadata",
                    }:
                        finding(stage, row)
            elif stage == "run_history":
                from ai_task.run_history import run_history_maintain

                outcome = run_history_maintain(
                    root,
                    policy,
                    max_entries=max_entries,
                    max_seconds=seconds,
                    max_runs=min(100, max_entries) if phase == "close" else max_runs,
                )
                report["removed_history_runs"] = outcome["removed"]
                report["history_pending"] = outcome["pending"]
                report["continuation"][stage] = (
                    "next bounded pass" if outcome["pending"] else None
                )
                if outcome["pending"]:
                    rid = next(row["run_id"] for row in outcome["eligible"] if row["run_id"] not in outcome["removed"])
                    finding(stage, {"run_id": rid, "reason": "eligible run history is queued for a bounded pass"}, resume=True)
                if not outcome["complete"]:
                    finding(stage, {"reason": "run-history scan reached its maintenance bound"}, resume=True)
            elif stage == "project_outputs":
                from ai_task.project_outputs import maintain_project_outputs

                with _state_lock(root, timeout_seconds=min(.1, seconds)):
                    outcome = maintain_project_outputs(
                        root,
                        policy,
                        max_entries=max_entries,
                        max_seconds=seconds,
                        max_generations=min(100, max_entries)
                        if phase == "close"
                        else max_runs,
                    )
                report["removed_project_outputs"] = outcome["removed"]
                report["project_output_bytes"] = outcome["freed"]["bytes"]
                project_files = outcome["freed"]["files"] + outcome["freed"].get("symlinks", 0)
                report["known_freed_bytes"] += outcome["freed"]["bytes"]
                report["continuation"][stage] = (
                    outcome["next_action"]
                    if outcome["eligible_remaining"] or outcome["unknown"]
                    else None
                )
                for row in outcome["unknown"]:
                    finding(stage, row, resume=row["reason"] == "bounded scan incomplete")
                for row in outcome["blocked"]:
                    finding(stage, row)
                blocked_generations = {row["generation"] for row in outcome["blocked"]}
                for path in outcome["partial"]:
                    if path not in blocked_generations:
                        finding(stage, {"path": path, "reason": "project output cleanup reached its maintenance bound"}, resume=True)
                if outcome["next_eligible"]:
                    finding(stage, {"path": outcome["next_eligible"], "reason": "eligible project output is queued for a bounded pass"}, resume=True)
                if not outcome["complete"] and not (outcome["unknown"] or outcome["partial"]):
                    finding(stage, {"reason": "project output scan reached its maintenance bound"}, resume=True)
            else:
                worktree_inventory = read_worktree_inventory(root)
                outcome = storage_audit(
                    root, load_state(root), policy,
                    max_entries=max_entries, max_seconds=seconds,
                    worktree_inventory=worktree_inventory,
                )
                report["storage_warnings"] = outcome["budget_warnings"][:20]
                report["storage_pressure"] = outcome["storage_pressure"]
                pressure = outcome["storage_pressure"]["worktrees"]
                namespace = outcome["namespaces"]["worktrees"]
                residue = {
                    "count": sum(namespace["checkout_ownership"].values()), "by_owner": namespace["checkout_ownership"],
                    "count_complete": namespace["complete"], "logical_bytes": pressure.get("logical_bytes"),
                    "bytes_complete": pressure["complete"],
                    "oldest_known_created_at": namespace.get("oldest_known_created_at"),
                }
                report["cleanup_health"] = outcome["cleanup_health"]
                report["storage_lower_bound"] = outcome["lower_bound"]
                inventory = outcome["namespaces"]["worktrees"].get("inventory")
                if inventory:
                    report["worktree_inventory"] = inventory
                report["continuation"][stage] = (
                    None if outcome["complete"] else
                    pressure["next_action"] if inventory and inventory["available"] and not pressure["complete"]
                    else "run `ai-task storage audit` with a larger bound"
                )
                findings = list(_storage_findings(outcome))
                for row, action in findings:
                    finding(stage, row, action=action)
                for row in outcome["project_outputs"]["unknown"]:
                    finding("project_outputs", row, resume=row["reason"] == "bounded scan incomplete")
                if (findings or outcome["project_outputs"]["unknown"]) and not (inventory and inventory["available"]):
                    report["continuation"][stage] = "inspect the reported storage and producer ownership findings"
                elif not outcome["complete"]:
                    finding(stage, {"reason": "inventory reached its time or entry bound; counts are lower bounds"},
                        action=report["continuation"][stage], resume=True)
                save_worktree_inventory(root, worktree_inventory, deadline)
            if stage != "worktrees":
                retain(stage, outcome.get("retained", []))
        except _BOUNDS as exc:
            report["continuation"][stage] = "next bounded pass; stage timed out or was busy"
            finding(stage, {"reason": str(exc)}, resume=True)
        except _REFUSALS as exc:
            retain(stage, [{"reason": str(exc)}])
            report["continuation"][stage] = _INSPECT[stage]

    # Keep compact facts here; detailed restore maps and cursors stay in the
    # existing cleaner records. Cursor/timestamp churn never creates a notice.
    if report["cleanup_health"]["status"] == "clean":
        if cache_inspection_required:
            report["cleanup_health"].update(status="inspection_required", next_action=_INSPECT["worktree_caches"])
        elif report["continuation"].get("worktree_caches"):
            report["cleanup_health"].update(status="unresolved_lower_bound", complete=False, next_action=_CONTINUE)
    report["retained"] = list({json.dumps(row, sort_keys=True): row for row in report["retained"]}.values())
    report["retained_count"] = len(report["retained"])
    report["retained"] = report["retained"][:20]
    report["removed_worktree_count"] = len(report["removed_worktrees"])
    report["removed_worktrees"] = report["removed_worktrees"][:20]
    report["removed_temporary_root_count"] = len(report["removed_temporary_roots"])
    report["removed_temporary_roots"] = report["removed_temporary_roots"][:20]
    progress = {
        "adopted_legacy_files": report["adopted"],
        "published_legacy_manifests": legacy_manifests,
        "removed_worktree_caches": len(report["removed_worktree_caches"]),
        "worktree_cache_bytes": report["worktree_cache_bytes"],
        "removed_worktrees": report["removed_worktree_count"],
        "retired_capture_checkpoints": checkpoint_retirements,
        "reconciled_records": report["reconciled"],
        "repaired_review_queue_entries": report["review_queue_repaired"],
        "retired_successor_ownership": len(report["retired_successor_ownership"]),
        "removed_temporary_roots": report["removed_temporary_root_count"],
        "removed_temporary_files": report["removed_temporary_files"],
        "removed_project_outputs": len(report["removed_project_outputs"]),
        "removed_project_output_files": project_files,
        "removed_history_runs": len(report["removed_history_runs"]),
        "known_freed_bytes": report["known_freed_bytes"],
    }
    with _state_lock(root, timeout_seconds=.1):
        saved = _previous(root)
        previous = _prior_inspections(saved)
        ordered = sorted(blockers, key=lambda key: key not in previous)
        report["wave_summary"] = {
            "worktrees_remaining": residue,
            "progress": {key: count for key, count in progress.items() if count},
            "resumable": resumable[:_DETAIL_LIMIT],
            "resumable_count": len(resumable),
            "blockers": [
                {**blockers[key], "repeated": key in previous} for key in ordered[:_DETAIL_LIMIT]
            ],
            "blocker_count": len(blockers),
        }
        seen = saved["seen_retained"]
        seen_storage = saved.get("seen_storage_warnings", [])
        report["new_retained"] = []
        for row in report["retained"]:
            stable = dict(row)
            stable["reason"] = re.sub(r"timed out after [0-9.]+ seconds", "timed out", str(row.get("reason", "")))
            key = hashlib.sha256(json.dumps(stable, sort_keys=True).encode()).hexdigest()
            if key not in seen:
                report["new_retained"].append(row)
                seen.append(key)
        report["new_storage_warnings"] = []
        for warning in report["storage_warnings"]:
            # Bounded samples can fluctuate without changing the budget finding.
            stable_warning = re.sub(
                r"(incomplete pressure inventory observed |"
                r"^storage worktrees budget exceeded in \.ai-task/worktrees: measured lower bound |"
                r"^storage total budget exceeded: known lower bound )\d+"
                r"( (?:logical )?bytes (?:against|>) )",
                r"\g<1>unmeasured\2",
                warning,
            )
            key = hashlib.sha256(stable_warning.encode()).hexdigest()
            if key not in seen_storage:
                report["new_storage_warnings"].append(warning)
                seen_storage.append(key)
        report["changed"] = bool(report["wave_summary"]["progress"]
            or report["new_retained"] or report["new_storage_warnings"])
        _write_json_atomic(_safe_path(root, _OUTCOME), {
            "version": 1, "updated_at": now(), "seen_retained": seen[-1000:],
            "seen_storage_warnings": seen_storage[-1000:], "outcome": report,
        })
    return report


def automatic_housekeeping(root: Path, policy: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Maintenance uncertainty never invalidates a task release or dispatch."""
    from ai_task import runtime_state

    if runtime_state.current() is not None:
        # A terminal event for one member does not open a window for its peers.
        return {"changed": False, "deferred": True, "reason": "waiting for the wave maintenance window"}
    try:
        return housekeeping_pass(root, policy, _automatic=True, **kwargs)
    except _REFUSALS as exc:
        reason = str(exc)
        detail = {"stage": "housekeeping", "reason": reason.replace(f"{root}/", "")[:512]}
        can_resume = isinstance(exc, _BOUNDS)
        detail["next_action"] = _CONTINUE if can_resume else (
            "preserve all copies and review the saved housekeeping outcome with the project owner"
        )
        return {"changed": False, "available": False, "reason": reason, "wave_summary": {
            "progress": {}, "resumable": [detail] if can_resume else [],
            "resumable_count": int(can_resume),
            "blockers": [] if can_resume else [{**detail, "repeated": False}],
            "blocker_count": int(not can_resume),
        }}
