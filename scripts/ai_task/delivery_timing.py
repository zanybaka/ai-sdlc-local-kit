"""Reviewer receipts and overlap-safe accounting for one accepted change."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

from ai_task._shared import die, now
from ai_task.decisions import _delivery_timestamp, _record_verdict
from ai_task.review_queue import retired_handoff
from ai_task.runs import (
    awaiting_worker,
    find_run,
    late_worker_activity,
    record_phase_timing,
)
from ai_task.state import (
    _read_state_unlocked,
    _state_lock,
    _write_json_atomic,
    state_path,
)

DELIVERY_EVENT_ACTIONS = {
    "worker": frozenset({"launch", "result"}),
    "worker-check": frozenset({"start", "finish"}),
    "handoff": frozenset({"observed"}),
    "push": frozenset({"success", "failed", "denied", "unverified"}),
    "ci": frozenset({"success", "failure", "cancelled"}),
}

WAVE_CHECKPOINT_BRANCHES = ("independent_review", "full_checkpoint")
WAVE_CHECKPOINT_TERMINAL = frozenset({"passed", "failed", "canceled"})
WAVE_CHECKPOINT_STATUSES = frozenset({"pending", "running", *WAVE_CHECKPOINT_TERMINAL})


def _timestamp(value: str | None, label: str) -> tuple[str, dt.datetime]:
    stamp = value or now()
    try:
        parsed = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        die(f"{label} needs a timezone-aware ISO timestamp")
    if parsed.utcoffset() is None:
        die(f"{label} needs a timezone-aware ISO timestamp")
    return stamp, parsed


def _candidate_revision(value: str) -> str:
    revision = value.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{40,64}", revision):
        die("wave checkpoint candidate revision must be a full Git SHA")
    return revision


def _checkpoint_branch(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "status": "pending",
        "started_at": None,
        "finished_at": None,
        "evidence": None,
    }


def wave_checkpoint_view(checkpoint: dict[str, Any]) -> dict[str, Any]:
    """Stable public view with fan-in readiness derived from current branches."""
    branches = checkpoint.get("branches") if isinstance(checkpoint.get("branches"), dict) else {}
    normalized = {
        name: dict(branches.get(name) or _checkpoint_branch(name))
        for name in WAVE_CHECKPOINT_BRANCHES
    }
    statuses = {name: branch.get("status") for name, branch in normalized.items()}
    terminal = all(status in WAVE_CHECKPOINT_TERMINAL for status in statuses.values())
    verdict_ready = (
        not checkpoint.get("invalidated_at")
        and terminal
        and all(status == "passed" for status in statuses.values())
    )
    failed = [name for name, status in statuses.items() if status in {"failed", "canceled"}]
    repair = None
    if terminal and failed:
        repair = {
            "candidate_revision": checkpoint.get("revision"),
            "branches": [
                {
                    "name": name,
                    "status": normalized[name].get("status"),
                    "evidence": normalized[name].get("evidence"),
                    "reason": normalized[name].get("reason"),
                }
                for name in failed
            ],
        }
    return {
        **checkpoint,
        "branches": normalized,
        "terminal": terminal,
        "verdict_ready": verdict_ready,
        "failed_branches": failed,
        "repair_matrix": repair,
    }


def wave_checkpoint_views(state: dict[str, Any]) -> list[dict[str, Any]]:
    checkpoints = state.get("wave_checkpoints") or {}
    if not isinstance(checkpoints, dict):
        return []
    return [
        wave_checkpoint_view(item)
        for _, item in sorted(checkpoints.items())
        if isinstance(item, dict)
    ]


def checkpoint_for_run(state: dict[str, Any], run_id: str) -> dict[str, Any] | None:
    matches = [
        item
        for item in wave_checkpoint_views(state)
        if run_id in item.get("member_run_ids", [])
    ]
    if not matches:
        return None
    return max(
        matches,
        key=lambda item: (
            item.get("verdict") is None,
            _delivery_timestamp(item.get("created_at"))
            or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
            int(item.get("generation", 0)),
            str(item.get("id") or ""),
        ),
    )


def wave_checkpoint_delivery_stage(checkpoint: dict[str, Any]) -> str:
    view = wave_checkpoint_view(checkpoint)
    if view.get("verdict") in {"approve", "rework"}:
        return f"wave_{view['verdict']}"
    branches = view["branches"]
    if view["verdict_ready"]:
        return "verdict_ready"
    if view["terminal"] and view["failed_branches"]:
        return "wave_gate_failed"
    review = branches["independent_review"]["status"]
    full = branches["full_checkpoint"]["status"]
    if review == "running" and full == "running":
        return "wave_gates_running"
    if review == "running":
        return "independent_review_running"
    if full == "running":
        return "full_checkpoint_running"
    if review == "pending" and full == "passed":
        return "independent_review_pending"
    if full == "pending" and review == "passed":
        return "full_checkpoint_pending"
    return "wave_gate_pending"


def _invalidate_wave_checkpoint(
    state: dict[str, Any],
    checkpoint: dict[str, Any],
    *,
    stamp: str,
    date: dt.datetime,
    reason: str,
    enforce_time: bool,
) -> None:
    """Invalidate the pair and close every still-active receipt and branch."""
    for name, branch in checkpoint.get("branches", {}).items():
        if branch.get("status") != "running":
            continue
        started = _delivery_timestamp(branch.get("started_at"))
        if started is not None and date < started:
            die(f"wave invalidation precedes {name} branch start")
    review = checkpoint.get("branches", {}).get("independent_review", {})
    if review.get("status") == "running":
        run = state.get("runs", {}).get(review.get("run_id"))
        receipt = (run or {}).get("review_sessions", {}).get(review.get("session_id"))
        if isinstance(run, dict) and receipt and receipt.get("status") == "unfinished":
            _apply_review_session(
                run,
                review["session_id"],
                "interrupt",
                revision=checkpoint.get("revision"),
                stamp=stamp,
                date=date,
                source="wave-checkpoint-invalidation",
                enforce_time=enforce_time,
            )
    checkpoint["invalidated_at"] = stamp
    checkpoint["invalidation_reason"] = reason
    for branch in checkpoint.get("branches", {}).values():
        if branch.get("status") in {"pending", "running"}:
            branch.update(status="canceled", finished_at=stamp, reason=reason)


def start_wave_checkpoint(
    root: Path,
    checkpoint_id: str,
    revision: str,
    member_task_ids: list[str],
    member_run_ids: list[str],
    *,
    replace_candidate: bool = False,
    at: str | None = None,
) -> dict[str, Any]:
    """Create or explicitly replace one immutable wave candidate."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", checkpoint_id):
        die("wave checkpoint id must be a stable token")
    revision = _candidate_revision(revision)
    tasks = sorted({item.strip() for item in member_task_ids if item.strip()})
    runs = sorted({item.strip() for item in member_run_ids if item.strip()})
    if not tasks or not runs:
        die("wave checkpoint needs member task ids and run ids")
    stamp, date = _timestamp(at, "wave checkpoint start")
    with _state_lock(root):
        state = _read_state_unlocked(root)
        missing = [run_id for run_id in runs if run_id not in state.get("runs", {})]
        if missing:
            die(f"wave checkpoint names unknown run ids: {', '.join(missing)}")
        if any(retired_handoff(state["runs"][rid]) for rid in runs):
            die("wave checkpoint cannot claim a retired review attempt")
        bound_tasks = {
            str(state["runs"][run_id].get("task_id") or "") for run_id in runs
        }
        if bound_tasks != set(tasks):
            die("wave checkpoint task ids must exactly match its member runs")
        checkpoints = state.setdefault("wave_checkpoints", {})
        for other_id, other in checkpoints.items():
            if (
                other_id != checkpoint_id
                and isinstance(other, dict)
                and other.get("verdict") is None
                and set(runs).intersection(other.get("member_run_ids", []))
            ):
                die(f"member run already belongs to unresolved wave checkpoint: {other_id}")
        existing = checkpoints.get(checkpoint_id)
        bound = set(runs) | set((existing or {}).get("member_run_ids", []))
        accepted = any(state["runs"].get(rid, {}).get("accepted_revision") for rid in bound)
        if accepted and (not existing or replace_candidate or existing.get("revision") != revision
                         or existing.get("member_run_ids") != runs or existing.get("member_task_ids") != tasks):
            die("cannot replace an accepted workflow candidate")
        if existing:
            same = (
                existing.get("revision") == revision
                and existing.get("member_task_ids") == tasks
                and existing.get("member_run_ids") == runs
            )
            if same and not replace_candidate:
                return wave_checkpoint_view(existing)
            if not replace_candidate:
                die("wave checkpoint id already binds another candidate; use --replace-candidate")
            used_revisions = {
                str(item.get("revision") or "")
                for item in [existing, *(existing.get("history") or [])]
                if isinstance(item, dict)
            }
            if revision in used_revisions:
                die("replacement candidate must use a revision not seen by this checkpoint")
            _invalidate_wave_checkpoint(
                state,
                existing,
                stamp=stamp,
                date=date,
                reason="candidate_replaced",
                enforce_time=at is not None,
            )
            archived = copy.deepcopy(existing)
            history = list(existing.get("history") or [])
            archived.pop("history", None)
            history.append(archived)
            generation = int(existing.get("generation", 1)) + 1
        else:
            history = []
            generation = 1
        checkpoint = {
            "id": checkpoint_id,
            "generation": generation,
            "revision": revision,
            "member_task_ids": tasks,
            "member_run_ids": runs,
            "created_at": stamp,
            "branches": {
                name: _checkpoint_branch(name) for name in WAVE_CHECKPOINT_BRANCHES
            },
            "history": history,
            "verdict": None,
            "verdict_at": None,
        }
        checkpoints[checkpoint_id] = checkpoint
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), state)
        return wave_checkpoint_view(checkpoint)


# Opt-in worker-check contract: a project declares its check
# selection, preparation mode and authorized broad-check boundaries in
# [worker_check]. The declaration reaches the worker packet and annotates each
# worker-check record; a broad invocation outside the authorized boundary gets
# a preflight response, and an unknown argv stays unclassified instead of being
# certified. Every shape is project-declared - there is no built-in classifier.
WORKER_CHECK_CLASSIFICATIONS = (
    "addressed",
    "allowed_broad",
    "unauthorized_broad",
    "unclassified",
)
WORKER_CHECK_BROAD_MODES = ("warn", "refuse")


def _worker_check_shape_list(raw: Any, key: str) -> list[list[str]]:
    if not isinstance(raw, list):
        die(f"[worker_check] {key} must be a list of argv prefix lists")
    shapes: list[list[str]] = []
    for item in raw:
        if (
            not isinstance(item, list)
            or not item
            or any(not isinstance(part, str) or not part.strip() for part in item)
        ):
            die(
                f"[worker_check] {key} entries must be non-empty argv prefix "
                "lists of strings"
            )
        shapes.append([part.strip() for part in item])
    return shapes


def worker_check_contract(policy: dict[str, Any]) -> dict[str, Any] | None:
    """Normalized [worker_check] declaration, or None when the project has none.

    ``selection`` and ``preparation`` are project-owned free text carried into
    the worker packet. ``addressed``, ``allowed_broad`` and ``known_broad`` are
    argv prefix lists the project recognizes. ``on_unauthorized_broad`` chooses
    the preflight response for a known broad shape outside the authorized
    boundary: "warn" (default) annotates and warns, "refuse" exits before the
    command runs. An absent or empty table means no contract at all, so a
    project without the declaration records checks exactly as before.
    """
    raw = policy.get("worker_check")
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, dict):
        die("[worker_check] must be a TOML table")
    mode = str(raw.get("on_unauthorized_broad") or "warn").strip().lower()
    if mode not in WORKER_CHECK_BROAD_MODES:
        die('[worker_check] on_unauthorized_broad must be "warn" or "refuse"')
    return {
        "selection": str(raw.get("selection") or "").strip(),
        "preparation": str(raw.get("preparation") or "").strip(),
        "on_unauthorized_broad": mode,
        "addressed": _worker_check_shape_list(raw.get("addressed", []), "addressed"),
        "allowed_broad": _worker_check_shape_list(
            raw.get("allowed_broad", []), "allowed_broad"
        ),
        "known_broad": _worker_check_shape_list(
            raw.get("known_broad", []), "known_broad"
        ),
    }


def classify_worker_command(
    contract: dict[str, Any] | None, argv: list[str]
) -> str | None:
    """Declared boundary the check argv matches, or None without a contract.

    Prefix match on the executed argv against the project's own shapes, most
    specific declarations first: the addressed selection, then the authorized
    broad boundary, then the declared broad forms. Anything else is
    "unclassified" - never silently certified as a declared check.
    """
    if contract is None:
        return None
    for classification, key in (
        ("addressed", "addressed"),
        ("allowed_broad", "allowed_broad"),
        ("unauthorized_broad", "known_broad"),
    ):
        if any(argv[: len(shape)] == shape for shape in contract.get(key, [])):
            return classification
    return "unclassified"


def worker_check_broad_message(contract: dict[str, Any], argv: list[str]) -> str:
    """Actionable response for a broad invocation outside the declared boundary."""
    parts = [
        (
            f"worker-check `{shlex.join(argv)}` is a broad invocation outside "
            "this project's declared check selection"
        )
    ]
    if contract.get("selection"):
        parts.append(f"declared selection: {contract['selection']}")
    hints = []
    for label, key in (
        ("an addressed check", "addressed"),
        ("an authorized broad check", "allowed_broad"),
    ):
        shapes = contract.get(key) or []
        if shapes:
            hints.append(f"{label} ({'; '.join(shlex.join(s) for s in shapes)})")
    hints.append("or ask the owner to extend [worker_check] in the project policy")
    parts.append("run " + ", ".join(hints))
    return "; ".join(parts)


def worker_check_receipt(
    root: Path, run_id: str, check_id: str, command_hash: str
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Stored check entry and its run, before policy loading or classification.

    A completed check with the same argv replays its original terminal record
    before the current declaration is loaded, classified or refused; the same
    check id under a different argv is refused before the producer runs. The
    run record comes back so the caller can bind the wrapper to the policy
    selected at dispatch.
    """
    with _state_lock(root):
        state = _read_state_unlocked(root)
        run = find_run(state, run_id)
        events = run.get("delivery_events")
        entry = (
            events.get(f"worker-check:{check_id}") if isinstance(events, dict) else None
        )
    if (
        entry is not None
        and command_hash
        and entry.get("command_hash") != command_hash
    ):
        die("worker check id already refers to another command")
    return entry, run


def record_delivery_event(
    root: Path,
    run_id: str,
    kind: str,
    event_id: str,
    action: str,
    *,
    at: str | None = None,
    sha: str | None = None,
    outcome: str | None = None,
    exit_code: int | None = None,
    command_hash: str | None = None,
    started_at: str | None = None,
    output_log: str | None = None,
    output_retained: bool | None = None,
    output_expired: bool | None = None,
    tail_lines: int | None = None,
    candidate_sha: str | None = None,
    candidate_dirty: bool | None = None,
    candidate_dirty_after: bool | None = None,
    candidate_drifted: bool | None = None,
    execution_cwd: str | None = None,
    verify_input_fingerprints: dict[str, str] | None = None,
    classification: str | None = None,
    contract: dict[str, Any] | None = None,
    claim_check_start: bool = False,
) -> dict:
    """Record one observed delivery boundary; replaying it is idempotent."""
    if kind not in DELIVERY_EVENT_ACTIONS or action not in DELIVERY_EVENT_ACTIONS[kind]:
        die(f"unsupported delivery event: {kind} {action}")
    if not event_id.strip():
        die("delivery event needs a stable id")
    stamp = at or now()
    try:
        date = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        die("delivery event time needs a timezone-aware ISO timestamp")
    if date.utcoffset() is None:
        die("delivery event time needs a timezone-aware ISO timestamp")
    if started_at is not None:
        started = _delivery_timestamp(started_at)
        if started is None:
            die("delivery event start needs a timezone-aware ISO timestamp")
        if started > date:
            die("delivery event start follows its terminal observation")
    sha = sha.lower() if sha else None
    if sha and not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
        die("delivery event revision must be a Git SHA")
    candidate_sha = candidate_sha.lower() if candidate_sha else None
    if candidate_sha and not re.fullmatch(r"[0-9a-fA-F]{7,64}", candidate_sha):
        die("check candidate revision must be a Git SHA")
    if kind == "ci" and not sha:
        die("terminal CI event needs the checked Git SHA")
    if kind == "push" and action == "success" and not sha:
        die("successful push event needs the published Git SHA")
    if kind == "worker-check" and action == "finish":
        if outcome is not None and outcome not in {"success", "failure", "cancelled"}:
            die("worker check outcome must be success, failure or cancelled")
        if exit_code is not None and not isinstance(exit_code, int):
            die("worker check exit code must be an integer")
    if classification is not None:
        if kind != "worker-check":
            die("a check classification is recorded only on worker-check events")
        if classification not in WORKER_CHECK_CLASSIFICATIONS:
            die(
                "worker check classification must be one of "
                + ", ".join(WORKER_CHECK_CLASSIFICATIONS)
            )
    if contract is not None:
        if kind != "worker-check":
            die("a check contract is recorded only on worker-check events")
        if not isinstance(contract, dict):
            die("worker check contract must be the normalized declaration table")

    with _state_lock(root):
        state = _read_state_unlocked(root)
        run = find_run(state, run_id)
        events = run.setdefault("delivery_events", {})
        key = f"{kind}:{event_id}"
        entry = events.get(key)
        if kind == "worker-check":
            if action == "start":
                if entry:
                    if at is not None and entry.get("started_at") != stamp:
                        die("worker check already has a different start")
                    if command_hash and entry.get("command_hash") != command_hash:
                        die("worker check id already refers to another command")
                    if claim_check_start:
                        if entry.get("finished_at"):
                            return entry
                        die("worker check id already started; inspect it or use a new id for an intentional retry")
                    if (
                        classification
                        and entry.get("classification")
                        and entry["classification"] != classification
                    ):
                        die("worker check id already refers to another classification")
                    if (
                        contract is not None
                        and entry.get("contract") is not None
                        and entry["contract"] != contract
                    ):
                        die("worker check id already refers to another contract")
                    return entry
                if claim_check_start and run.get("in_session") and not awaiting_worker(run):
                    late_worker_activity(run, "worker-check:start")
                    state["updated_at"] = now()
                    _write_json_atomic(state_path(root), state)
                    die("late worker activity: check refused, reconcile the in-session worker")
                entry = {
                    "kind": kind,
                    "event_id": event_id,
                    "started_at": stamp,
                    "finished_at": None,
                    "outcome": None,
                    "exit_code": None,
                    "command_hash": command_hash,
                }
                if classification is not None:
                    entry["classification"] = classification
                if contract is not None:
                    entry["contract"] = contract
                events[key] = entry
            else:
                if not entry:
                    die("worker check has no recorded start")
                if entry.get("finished_at"):
                    if at is not None and entry["finished_at"] != stamp:
                        die("worker check already has a different end")
                    if outcome is not None and entry.get("outcome") != outcome:
                        die("worker check already has a different outcome")
                    if exit_code is not None and entry.get("exit_code") != exit_code:
                        die("worker check already has a different outcome")
                    if (
                        classification is not None
                        and entry.get("classification") is not None
                        and entry["classification"] != classification
                    ):
                        die("worker check already has a different classification")
                    if (
                        contract is not None
                        and entry.get("contract") is not None
                        and entry["contract"] != contract
                    ):
                        die("worker check already has a different contract")
                    return entry
                started = _delivery_timestamp(entry.get("started_at"))
                if started is None or date < started:
                    die("worker check end precedes its start")
                if (
                    classification is not None
                    and entry.get("classification") is not None
                    and entry["classification"] != classification
                ):
                    die("worker check already has a different classification")
                if (
                    contract is not None
                    and entry.get("contract") is not None
                    and entry["contract"] != contract
                ):
                    die("worker check already has a different contract")
                entry["finished_at"] = stamp
                entry["outcome"] = outcome
                entry["exit_code"] = exit_code
                if output_log is not None:
                    entry["output_log"] = output_log
                if output_retained is not None:
                    entry["output_retained"] = output_retained
                if output_expired is not None:
                    entry["output_expired"] = output_expired
                if tail_lines is not None:
                    entry["tail_lines"] = tail_lines
                if candidate_sha is not None:
                    entry["candidate_sha"] = candidate_sha
                if candidate_dirty is not None:
                    entry["candidate_dirty"] = candidate_dirty
                if candidate_dirty_after is not None:
                    entry["candidate_dirty_after"] = candidate_dirty_after
                if candidate_drifted is not None:
                    entry["candidate_drifted"] = candidate_drifted
                if execution_cwd is not None:
                    entry["execution_cwd"] = execution_cwd
                if verify_input_fingerprints:
                    entry["verify_input_fingerprints"] = verify_input_fingerprints
                if classification is not None:
                    entry["classification"] = classification
                if contract is not None:
                    entry["contract"] = contract
        else:
            candidate = {
                "kind": kind,
                "event_id": event_id,
                "action": action,
                "at": stamp,
                "sha": sha,
            }
            for field, value in (
                ("started_at", started_at),
                ("outcome", outcome),
                ("exit_code", exit_code),
                ("command_hash", command_hash),
                ("output_log", output_log),
                ("output_retained", output_retained),
                ("output_expired", output_expired),
                ("tail_lines", tail_lines),
                ("candidate_sha", candidate_sha),
                ("candidate_dirty", candidate_dirty),
                ("candidate_dirty_after", candidate_dirty_after),
                ("candidate_drifted", candidate_drifted),
                ("execution_cwd", execution_cwd),
            ):
                if value is not None:
                    candidate[field] = value
            if entry:
                if at is None and all(
                    entry.get(field) == candidate.get(field)
                    for field in (
                        "kind", "event_id", "action", "sha", "outcome",
                        "exit_code", "command_hash", "started_at",
                    )
                ):
                    return entry
                if entry != candidate:
                    die("delivery event id already refers to different evidence")
                return entry
            events[key] = candidate
            entry = candidate
            if kind == "worker" and action == "launch":
                run["worker_started_at"] = stamp
            elif kind == "worker" and action == "result":
                run["worker_result_at"] = stamp
            elif kind == "handoff":
                run["worker_receipt_at"] = stamp
        if kind in {"worker", "worker-check"} and run.get("in_session") and not awaiting_worker(run):
            late_worker_activity(run, f"{kind}:{action}")
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), state)
        return entry


def confirm_local_only_release(root: Path, run_id: str, *, at: str | None = None) -> dict:
    """Confirm that an accepted run intentionally has no publication or CI stage."""
    stamp = at or now()
    if _delivery_timestamp(stamp) is None:
        die("local-only confirmation needs a timezone-aware ISO timestamp")
    with _state_lock(root):
        state = _read_state_unlocked(root)
        run = find_run(state, run_id)
        if not isinstance(run.get("accepted_commit"), dict):
            die("local-only release needs an accepted commit")
        if any(
            event.get("kind") in {"push", "ci"}
            for event in (run.get("delivery_events") or {}).values()
        ):
            die("remote release evidence already exists for this run")
        existing = run.get("release_observation")
        candidate = {"mode": "local-only", "confirmed_at": stamp}
        if existing:
            if at is None and existing.get("mode") == "local-only":
                return existing
            if existing != candidate:
                die("run already has a different release observation")
            return existing
        run["release_observation"] = candidate
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), state)
        return candidate


def record_review_session(
    root: Path,
    run_id: str,
    session_id: str,
    action: str,
    *,
    revision: str | None = None,
    at: str | None = None,
    source: str = "teamlead",
) -> dict:
    """One id per uninterrupted reviewer interval. Replayed boundaries are idempotent."""
    stamp, date = _timestamp(at, "review time")
    revision = revision.lower() if revision else None
    if revision and not re.fullmatch(r"[0-9a-fA-F]{7,64}", revision):
        die("review revision must be a Git SHA (omit it for an uncommitted diff)")
    with _state_lock(root):
        state = _read_state_unlocked(root)
        run = find_run(state, run_id)
        entry = _apply_review_session(
            run,
            session_id,
            action,
            revision=revision,
            stamp=stamp,
            date=date,
            source=source,
            enforce_time=at is not None,
        )
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), state)
        return entry


def _apply_review_session(
    run: dict[str, Any],
    session_id: str,
    action: str,
    *,
    revision: str | None,
    stamp: str,
    date: dt.datetime,
    source: str,
    enforce_time: bool,
) -> dict[str, Any]:
    if not session_id.strip():
        die("review session needs a stable id")
    sessions = run.setdefault("review_sessions", {})
    entry = sessions.get(session_id)
    if entry and revision and entry.get("revision") and entry["revision"] != revision:
        die("review session id already refers to another revision")
    if action == "start":
        if entry:
            if enforce_time and date != _delivery_timestamp(entry["started_at"]):
                die("review session already has a different start")
            return entry
        entry = {
            "started_at": stamp,
            "finished_at": None,
            "status": "unfinished",
            "revision": revision,
            "source": source,
        }
        sessions[session_id] = entry
    else:
        if not entry:
            die("review session has no recorded start")
        status = {"finish": "finished", "interrupt": "interrupted"}[action]
        if entry["status"] == status:
            if enforce_time and date != _delivery_timestamp(entry["finished_at"]):
                die("review session already has a different end")
            return entry
        if entry["status"] != "unfinished":
            die("review session already ended; use a new id for a resumed reviewer")
        if date < dt.datetime.fromisoformat(entry["started_at"].replace("Z", "+00:00")):
            die("review end precedes its start")
        entry.update(finished_at=stamp, status=status)
        if revision:
            entry["revision"] = revision
    return entry


def record_wave_checkpoint_review(
    root: Path,
    checkpoint_id: str,
    action: str,
    session_id: str,
    *,
    revision: str,
    run_id: str,
    at: str | None = None,
    evidence: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Atomically bind the canonical review receipt to the wave review branch."""
    revision = _candidate_revision(revision)
    stamp, date = _timestamp(at, "wave review event")
    branch_status = {
        "start": "running",
        "pass": "passed",
        "fail": "failed",
        "cancel": "canceled",
    }.get(action)
    if branch_status is None:
        die("wave review action must be start, pass, fail or cancel")
    with _state_lock(root):
        state = _read_state_unlocked(root)
        checkpoint = state.get("wave_checkpoints", {}).get(checkpoint_id)
        if not isinstance(checkpoint, dict):
            die(f"unknown wave checkpoint: {checkpoint_id}")
        if checkpoint.get("revision") != revision:
            die("stale wave review result: candidate revision changed")
        if run_id not in checkpoint.get("member_run_ids", []):
            die("wave review run is not a checkpoint member")
        run = find_run(state, run_id)
        receipt_action = "start" if action == "start" else "interrupt" if action == "cancel" else "finish"
        receipt = _apply_review_session(
            run,
            session_id,
            receipt_action,
            revision=revision,
            stamp=stamp,
            date=date,
            source="wave-checkpoint",
            enforce_time=at is not None,
        )
        branch = checkpoint["branches"]["independent_review"]
        if action == "start":
            if branch.get("status") == "running":
                if branch.get("run_id") == run_id and branch.get("session_id") == session_id:
                    return wave_checkpoint_view(checkpoint)
                die("independent review branch is already running")
            if branch.get("status") != "pending":
                die("independent review branch already ended")
            branch.update(
                status="running",
                started_at=stamp,
                run_id=run_id,
                session_id=session_id,
                evidence=evidence,
            )
        else:
            if branch.get("status") != "running":
                die("independent review branch is not running")
            if branch.get("run_id") != run_id or branch.get("session_id") != session_id:
                die("wave review terminal event does not match its start")
            if action == "cancel":
                _invalidate_wave_checkpoint(
                    state,
                    checkpoint,
                    stamp=stamp,
                    date=date,
                    reason=reason or "independent_review_canceled",
                    enforce_time=at is not None,
                )
            else:
                branch.update(status=branch_status, finished_at=stamp)
                if reason is not None:
                    branch["reason"] = reason
            if evidence is not None:
                branch["evidence"] = evidence
            branch["review_session_status"] = receipt.get("status")
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), state)
        return wave_checkpoint_view(checkpoint)


def record_wave_checkpoint_branch(
    root: Path,
    checkpoint_id: str,
    branch_name: str,
    action: str,
    *,
    revision: str,
    at: str | None = None,
    evidence: str | None = None,
    reason: str | None = None,
    command: list[str] | None = None,
    command_hash: str | None = None,
    exit_code: int | None = None,
    command_seconds: float | None = None,
) -> dict[str, Any]:
    """Record the full-checkpoint command or cancel either branch."""
    if branch_name not in WAVE_CHECKPOINT_BRANCHES:
        die(f"unknown wave checkpoint branch: {branch_name}")
    if branch_name == "independent_review":
        die("use wave-checkpoint review for independent review events")
    status = {"start": "running", "pass": "passed", "fail": "failed", "cancel": "canceled"}.get(action)
    if status is None:
        die("wave branch action must be start, pass, fail or cancel")
    revision = _candidate_revision(revision)
    stamp, date = _timestamp(at, "wave checkpoint branch event")
    with _state_lock(root):
        state = _read_state_unlocked(root)
        checkpoint = state.get("wave_checkpoints", {}).get(checkpoint_id)
        if not isinstance(checkpoint, dict):
            die(f"unknown wave checkpoint: {checkpoint_id}")
        if checkpoint.get("revision") != revision:
            die("stale wave checkpoint result: candidate revision changed")
        branch = checkpoint["branches"][branch_name]
        previous = branch.get("status")
        if action == "start":
            if previous == "running":
                die(f"{branch_name} branch is already running")
            if previous != "pending":
                die(f"{branch_name} branch already ended")
            if branch.get("retry_command") is not None and (
                list(command or []) != branch["retry_command"]
                or command_hash != branch["retry_command_hash"]
            ):
                die("full retry must execute the original required command unchanged")
            branch.update(
                status="running",
                started_at=stamp,
                invocation=len(checkpoint.get("full_attempts") or []) + 1,
                command=list(command or []),
                command_hash=command_hash,
                evidence=evidence,
            )
        elif action == "cancel":
            if previous in WAVE_CHECKPOINT_TERMINAL:
                if previous == "canceled":
                    return wave_checkpoint_view(checkpoint)
                die(f"{branch_name} branch already ended")
            started = _delivery_timestamp(branch.get("started_at"))
            if started is not None and date < started:
                die("wave branch end precedes its start")
            _invalidate_wave_checkpoint(
                state,
                checkpoint,
                stamp=stamp,
                date=date,
                reason=reason or "full_checkpoint_canceled",
                enforce_time=at is not None,
            )
        else:
            if previous != "running":
                die(f"{branch_name} branch is not running")
            started = _delivery_timestamp(branch.get("started_at"))
            if started is None or date < started:
                die("wave branch end precedes its start")
            if command_hash and branch.get("command_hash") != command_hash:
                die("wave checkpoint command changed before its terminal result")
            branch.update(status=status, finished_at=stamp, exit_code=exit_code)
            if evidence is not None:
                branch["evidence"] = evidence
            if reason is not None:
                branch["reason"] = reason
            if command_seconds is not None:
                if not math.isfinite(command_seconds) or command_seconds < 0:
                    die("wave checkpoint command duration must be non-negative")
                branch["command_seconds"] = round(command_seconds, 3)
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), state)
        return wave_checkpoint_view(checkpoint)


def record_wave_checkpoint_verdict(
    root: Path,
    checkpoint_id: str,
    *,
    expected_generation: int,
    revision: str,
    verdict: str,
    run_id: str,
    phase_started: str,
    reflection: str = "",
) -> dict[str, Any]:
    """CAS the fan-in verdict onto exactly the candidate that was reviewed."""
    if verdict not in {"approve", "rework"}:
        die("wave checkpoint verdict must be approve or rework")
    revision = _candidate_revision(revision)
    with _state_lock(root):
        state = _read_state_unlocked(root)
        checkpoint = state.get("wave_checkpoints", {}).get(checkpoint_id)
        if not isinstance(checkpoint, dict):
            die(f"unknown wave checkpoint: {checkpoint_id}")
        if (
            checkpoint.get("revision") != revision
            or int(checkpoint.get("generation", 0)) != expected_generation
        ):
            die("wave checkpoint candidate changed before verdict; re-read status")
        view = wave_checkpoint_view(checkpoint)
        if verdict == "approve" and not view["verdict_ready"]:
            die("wave checkpoint is not ready for approve")
        if verdict == "rework" and not view["terminal"]:
            die("wave checkpoint needs both branches terminal before rework")
        member_ids = list(checkpoint.get("member_run_ids", []))
        if run_id not in member_ids:
            die("verdict run is not a wave checkpoint member")
        missing = [member for member in member_ids if member not in state.get("runs", {})]
        if missing:
            die("wave checkpoint member runs are unavailable: " + ", ".join(missing))
        if verdict == "approve":
            from ai_task import runtime_state

            if runtime_state.current() is not None:
                from ai_task.wave_delivery import require_finished

                for member in member_ids:
                    require_finished(state["runs"][member], revision)
        verdict_at = now()
        for member in member_ids:
            _record_verdict(state["runs"][member], verdict, verdict_at, reflection, checkpoint=checkpoint)
        trigger = state["runs"][run_id]
        if reflection:
            trigger["verdict_reflection"] = reflection
        record_phase_timing(trigger, "verdict", phase_started)
        checkpoint["verdict"] = verdict
        checkpoint["verdict_at"] = verdict_at
        checkpoint["verdict_run_id"] = run_id
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), state)
        return wave_checkpoint_view(checkpoint)


def interval(start: Any, end: Any) -> tuple[dt.datetime, dt.datetime] | None:
    left, right = _delivery_timestamp(start), _delivery_timestamp(end)
    return (left, right) if left is not None and right is not None and left <= right else None


def interval_union(spans: list[tuple[dt.datetime, dt.datetime]]) -> float:
    total = 0.0
    end = None
    for left, right in sorted(spans):
        total += max(0.0, (right - max(left, end or left)).total_seconds())
        end = max(right, end or right)
    return round(total, 3)


def clip_interval(span: tuple[dt.datetime, dt.datetime], left: dt.datetime, right: dt.datetime) -> list:
    start, end = max(span[0], left), min(span[1], right)
    return [(start, end)] if start <= end else []


_GATE_PROVENANCE_FIELDS = (
    "checkpoint_id",
    "generation",
    "revision",
    "invocation",
    "run_id",
)


def _bounded_interval_provenance(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {
        field: str(raw[field])
        for field in _GATE_PROVENANCE_FIELDS
        if raw.get(field) is not None
    }


def _same_gate_invocation(entry: dict[str, Any], invocation: dict[str, Any]) -> bool:
    actual = _bounded_interval_provenance(entry.get("provenance"))
    expected = _bounded_interval_provenance(invocation.get("provenance"))
    if not actual or not expected:
        return False
    return all(
        expected.get(field) is not None and actual.get(field) == expected.get(field)
        for field in _GATE_PROVENANCE_FIELDS
    )


def verify_attempt_evidence(
    run: dict, exclude: list | None = None
) -> dict[str, Any]:
    cell = (run.get("phase_timing") or {}).get("verify", {})
    seconds = cell.get("elapsed_seconds")
    if not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds < 0:
        seconds = None
    stamps = cell.get("intervals") or []
    gaps = int(not stamps or bool(cell.get("intervals_partial")) or cell.get("runs", 0) > len(stamps))
    spans = []
    excluded = []
    intervals = []
    for stamp in stamps:
        if not isinstance(stamp, dict):
            gaps += 1
            continue
        entry = {
            "started_at": stamp.get("started_at"),
            "finished_at": stamp.get("finished_at"),
        }
        provenance = _bounded_interval_provenance(stamp.get("provenance"))
        if provenance:
            entry["provenance"] = provenance
        intervals.append(entry)
        span = interval(entry["started_at"], entry["finished_at"])
        if not span:
            gaps += 1
            continue
        if exclude and any(
            _same_gate_invocation(entry, invocation) for invocation in exclude
        ):
            excluded.append(span)
        else:
            spans.append(span)
    task_seconds = seconds
    if task_seconds is not None and excluded:
        task_seconds = max(
            0.0,
            round(
                task_seconds
                - sum((end - start).total_seconds() for start, end in excluded),
                3,
            ),
        )
    return {
        "recorded_command_seconds": seconds,
        "task_scoped_command_seconds": task_seconds,
        "intervals": intervals,
        "task_spans": spans,
        "gate_owned_spans": excluded,
        "gaps": gaps,
    }


def verify_evidence(
    run: dict, exclude: list | None = None
) -> tuple[float | None, list, int, list]:
    """Configured command total, dated intervals, gaps, and gate-owned spans.

    ``exclude`` carries explicit full-checkpoint invocation provenance for the
    wave gate generations this run belongs to. Only a verify interval carrying
    the same checkpoint, generation, revision, invocation and member run
    identity is the gate invocation observed through the verify command.
    Boundary equality, nesting and overlap never establish that identity, so
    coincident task verify invocations remain task-scoped and legacy intervals
    without provenance keep their association unknown.
    """
    evidence = verify_attempt_evidence(run, exclude=exclude)
    return (
        evidence["task_scoped_command_seconds"],
        evidence["task_spans"],
        evidence["gaps"],
        evidence["gate_owned_spans"],
    )


def _worker_spans(run: dict) -> list[tuple[Any, Any, str]]:
    attempts = run.get("attempts")
    if attempts:
        return [(item.get("started_at"), item.get("finished_at"), "backend invocation") for item in attempts]
    if attempts == []:
        return [(None, None, "unfinished backend invocation")] if run.get("pid") else []
    if run.get("quota_blocked_reason") and run.get("exit_code") is None and not run.get("pid"):
        return []
    if run.get("worker_started_at"):
        return [(
            run["worker_started_at"],
            run.get("worker_result_at") or run.get("worker_finished_at"),
            "backend invocation",
        )]
    if run.get("in_session"):
        if not run.get("worker_timing_version"):
            finish = None if run.get("status") == "needs_recovery" else run.get("finished_at")
            return [(run.get("started_at"), finish, "legacy in-session interval")]
        return [(None, None, "in-session launch or result unavailable")]
    return [(run.get("started_at"), run.get("finished_at"), "recorded dispatch to observed outcome")]


def _overlap_seconds(spans: list) -> float:
    """Time with two or more simultaneous observed intervals, including parallel reviewers."""
    events = sorted((stamp, delta) for start, end in spans for stamp, delta in ((start, 1), (end, -1)))
    previous = None
    active = 0
    overlap = 0.0
    for stamp, delta in events:
        if previous is not None and active >= 2:
            overlap += (stamp - previous).total_seconds()
        active += delta
        previous = stamp
    return round(overlap, 3)


# Opt-in closure-descendant contract: a project that lands a
# closure-metadata commit after both gates passed on its candidate declares,
# in [closure], the typed metadata such a descendant may change and the
# guards whose recorded receipts must pass bound to the accepted revision.
# The declaration names typed roles - backlog task files or an inline
# backlog file, the generated index, an optional changelog and optional
# member task reports through the [handoff] contract - never an arbitrary
# path prefix: a source or config file under a declared directory is not
# metadata, and without the declaration every differing accepted commit
# stays unproven and keeps the "differs from gated candidate" missing
# evidence.
CLOSURE_GUARD_KINDS = frozenset({"ci", "worker-check"})
CLOSURE_REPORT_PATTERNS = frozenset({"{task_id}.md", "{task_id}-report.md"})
_DESCENDANT_GIT_TIMEOUT = 10
_DESCENDANT_MAX_DELTA = 4096
_DESCENDANT_MAX_BLOB = 4 * 1024 * 1024
_DESCENDANT_REGULAR_MODES = frozenset({"100644", "100755"})
_DESCENDANT_CLOSURE_KEYS = frozenset(
    {"backlog_tasks", "backlog_index", "changelog", "task_reports", "guards"}
)
_DESCENDANT_PROGRESS_PREFIX = "Progress:"
_CHANGELOG_UNRELEASED = "## Unreleased"
_CHANGELOG_ID_RE = re.compile(r"\b([A-Z][A-Z0-9-]*-\d+)\b")


def _closure_path(
    value: Any, key: str, *, allow_dir: bool
) -> tuple[str | None, str | None]:
    """Normalized bounded repo-relative path, or a problem string."""
    if not isinstance(value, str) or not value.strip():
        return None, f"{key} must be a non-empty repository-relative path"
    text = value.strip().replace("\\", "/")
    directory = text.endswith("/")
    if directory and not allow_dir:
        return None, f"{key} must name a file, not a directory"
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if (
        text.startswith("/")
        or not parts
        or any(part == ".." for part in parts)
    ):
        return None, f"{key} must name a bounded path inside the repository"
    return "/".join(parts) + ("/" if directory else ""), None


def _normalize_closure(raw: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Normalized [closure] table and a problem string, or (None, None)."""
    if raw is None or raw == {}:
        return None, None
    if not isinstance(raw, dict):
        return None, "must be a TOML table"
    unknown = sorted(
        str(key) for key in raw if key not in _DESCENDANT_CLOSURE_KEYS
    )
    if unknown:
        return None, f"unsupported keys: {', '.join(unknown)}"
    normalized: dict[str, Any] = {}
    for key in ("backlog_tasks", "backlog_index", "changelog"):
        value = raw.get(key)
        if value is None:
            normalized[key] = None
            continue
        path, problem = _closure_path(
            value,
            key,
            allow_dir=key == "backlog_tasks"
        )
        if problem is not None:
            return None, problem
        normalized[key] = path
    task_reports = raw.get("task_reports", False)
    if not isinstance(task_reports, bool):
        return None, "task_reports must be a boolean"
    normalized["task_reports"] = task_reports
    roles = [
        normalized[key] for key in ("backlog_tasks", "backlog_index", "changelog")
    ]
    if not any(roles) and not task_reports:
        return None, "no closure metadata roles declared"
    files = [path for path in roles if path and not path.endswith("/")]
    if len(files) != len(set(files)):
        return None, "one file path may not hold two closure roles"
    guards = raw.get("guards", [])
    if not isinstance(guards, list):
        return None, "guards must be a list of tables"
    normalized_guards: list[dict[str, str]] = []
    for entry in guards:
        if not isinstance(entry, dict):
            return None, "guards entries must be tables"
        extra = sorted(
            str(key)
            for key in entry
            if key not in {"kind", "event_id", "command_hash"}
        )
        if extra:
            return None, (
                "guard entries accept only kind, event_id and command_hash: "
                + ", ".join(extra)
            )
        kind = str(entry.get("kind") or "")
        if kind not in CLOSURE_GUARD_KINDS:
            return None, 'guard kind must be "ci" or "worker-check"'
        guard = {"kind": kind}
        if kind == "ci":
            if entry.get("command_hash") is not None:
                return None, "command_hash selects only worker-check guards"
            if not entry.get("event_id"):
                return None, "a ci guard needs an exact event_id selector"
        else:
            if not entry.get("command_hash"):
                return None, "a worker-check guard needs a command_hash selector"
            guard["command_hash"] = str(entry["command_hash"])
        if entry.get("event_id") is not None:
            guard["event_id"] = str(entry["event_id"])
        normalized_guards.append(guard)
    normalized["guards"] = normalized_guards
    return normalized, None


def closure_descendant_contract(policy: dict[str, Any]) -> dict[str, Any] | None:
    """Normalized [closure] declaration, or None when the project has none.

    Typed roles only: ``backlog_tasks`` names one inline backlog file or a
    directory of ``<TASK-ID>.md`` task files, ``backlog_index`` and
    ``changelog`` name exact files, and ``task_reports`` enables member task
    reports through the ``[handoff]`` report contract. ``guards`` entries
    name a receipt kind with an unambiguous selector: ``event_id`` for ci,
    ``command_hash`` (and optionally ``event_id``) for worker-check.
    """
    contract, problem = _normalize_closure((policy or {}).get("closure"))
    if problem is not None:
        die(f"[closure] {problem}")
    return contract


def _git_descendant(
    root: Path, args: list[str], *, binary: bool = False, local_history: bool = False,
    timeout: float = _DESCENDANT_GIT_TIMEOUT,
) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=root,
            capture_output=True,
            text=not binary,
            timeout=timeout,
            check=False,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"} if local_history else None,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _descendant_delta(raw: str) -> list[dict[str, str]] | None:
    """Parse `git diff --raw -z` output into bounded delta entries."""
    entries: list[dict[str, str]] = []
    tokens = raw.split("\0")
    index = 0
    while index < len(tokens):
        header = tokens[index]
        index += 1
        if not header:
            continue
        if not header.startswith(":") or index >= len(tokens):
            return None
        parts = header[1:].split(" ")
        if len(parts) != 5:
            return None
        path = tokens[index]
        index += 1
        if not path:
            return None
        entries.append(
            {
                "path": path,
                "status": parts[4],
                "old_mode": parts[0],
                "new_mode": parts[1],
                "old_sha": parts[2],
                "new_sha": parts[3],
            }
        )
    return entries


def _descendant_guard_label(guard: dict[str, str]) -> str:
    selectors = ", ".join(
        f"{key}={guard[key]}"
        for key in ("event_id", "command_hash")
        if guard.get(key)
    )
    return f"{guard['kind']}({selectors})" if selectors else guard["kind"]


def _descendant_receipt_state(
    event: dict[str, Any], kind: str, committed_at: dt.datetime | None
) -> tuple[str, str | None]:
    """(pass | fail | incomplete, precise reason) for one guard receipt.

    A missing field is never a passing false: a receipt that did not observe
    cleanliness, an exit code or its own boundary times is "incomplete",
    while a recorded value that contradicts the claim is "fail" - a ci
    success with a nonzero exit code, a worker check whose candidate was
    dirty or drifted, or an observation ordered before the accepted commit
    it claims to cover. Only the receipt's own recorded times are compared:
    a ci event keeps its single observed ``at``, a worker check its
    ``started_at``/``finished_at`` pair; equality with the accepted commit
    time is valid, and no execution is manufactured.
    """
    if kind == "ci":
        action = event.get("action")
        if action is None:
            return "incomplete", "ci event has no recorded action"
        if action != "success":
            return "fail", f"ci event recorded action {action!r}"
        code = event.get("exit_code")
        if isinstance(code, int) and code != 0:
            return "fail", f"ci success contradicts exit code {code}"
        observed = _delivery_timestamp(event.get("at"))
        if observed is None:
            return "incomplete", "ci event observation time unrecorded"
        started_raw = event.get("started_at")
        if started_raw is not None:
            started = _delivery_timestamp(started_raw)
            if started is None:
                return "incomplete", "ci event start time unrecorded"
            if started > observed:
                return "fail", "ci observation precedes its recorded start"
        if committed_at is not None and observed < committed_at:
            return "fail", "ci observation predates the accepted commit"
        return "pass", None
    finished = _delivery_timestamp(event.get("finished_at"))
    if finished is None:
        return "incomplete", "worker-check has no finished observation"
    started = _delivery_timestamp(event.get("started_at"))
    if started is None:
        return "incomplete", "worker-check has no started observation"
    if started > finished:
        return "fail", "worker-check finished before its recorded start"
    if committed_at is not None and finished < committed_at:
        return "fail", "worker-check completed before the accepted commit"
    outcome = event.get("outcome")
    if outcome != "success":
        if outcome is None:
            return "incomplete", "worker-check outcome unrecorded"
        return "fail", f"worker-check recorded outcome {outcome!r}"
    code = event.get("exit_code")
    if not isinstance(code, int) or isinstance(code, bool):
        return "incomplete", "worker-check exit code unrecorded"
    if code != 0:
        return "fail", f"worker-check success contradicts exit code {code}"
    for flag in ("candidate_dirty", "candidate_dirty_after", "candidate_drifted"):
        observed = event.get(flag)
        if observed is True:
            return "fail", f"worker-check {flag} recorded true"
        if observed is not False:
            return "incomplete", f"worker-check {flag} unobserved"
    return "pass", None


def _descendant_bound_receipts(
    guard: dict[str, str], accepted_sha: str, member_runs: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Recorded receipts matching the declared guard on the accepted revision.

    Only the stored events of the member runs count: a ci receipt binds
    through its recorded ``sha``, a worker-check receipt through the
    ``candidate_sha`` the wrapper observed before running. Selector and
    revision mismatches leave the guard without bound evidence.
    """
    bound: list[dict[str, Any]] = []
    for run in member_runs:
        events = run.get("delivery_events") or {}
        values = (
            events.values()
            if isinstance(events, dict)
            else events
            if isinstance(events, list)
            else []
        )
        run_id = str(run.get("id") or "")
        for event in values:
            if not isinstance(event, dict) or event.get("kind") != guard["kind"]:
                continue
            if guard.get("event_id") is not None and (
                event.get("event_id") != guard["event_id"]
            ):
                continue
            if guard["kind"] == "worker-check":
                if guard.get("command_hash") is not None and (
                    event.get("command_hash") != guard["command_hash"]
                ):
                    continue
                if str(event.get("candidate_sha") or "").lower() != accepted_sha:
                    continue
            elif str(event.get("sha") or "").lower() != accepted_sha:
                continue
            bound.append({"run_id": run_id, "event": event})
    return bound


def _descendant_fan_in(fan_in: dict[str, Any] | None) -> tuple[str, str | None]:
    """Ordering verdict for the fan-in facts: ok / unproven / unavailable.

    The approve verdict must be known and recorded no later than the
    accepted commit, and every recorded branch invocation must finish no
    later than that approval; the two current branch records must exist and
    record "passed". Missing times are unavailable, inverted order is
    unproven; equality is valid on both ends.
    """
    if not isinstance(fan_in, dict):
        return "unavailable", "fan-in verdict facts unavailable"
    if fan_in.get("verdict") != "approve":
        verdict = fan_in.get("verdict")
        return (
            "unproven",
            f"fan-in verdict {verdict!r} does not approve the gated candidate",
        )
    verdict_at = _delivery_timestamp(fan_in.get("verdict_at"))
    if verdict_at is None:
        return "unavailable", "fan-in approval time unavailable"
    committed_at = _delivery_timestamp(fan_in.get("committed_at"))
    if committed_at is None:
        return "unavailable", "accepted commit time unavailable"
    if verdict_at > committed_at:
        return "unproven", "fan-in approval follows the accepted commit"
    branches = fan_in.get("branches")
    if not isinstance(branches, list) or not branches:
        return "unavailable", "wave gate branch records unavailable"
    current_names = set()
    for branch in branches:
        if not isinstance(branch, dict):
            continue
        name = str(branch.get("name") or "branch")
        if branch.get("current"):
            current_names.add(name)
            if branch.get("status") != "passed":
                return "unproven", (
                    f"gate branch {name} recorded "
                    f"{branch.get('status')!r}, not passed"
                )
        finished = _delivery_timestamp(branch.get("finished_at"))
        if finished is None:
            return "unavailable", f"gate branch {name} finish time unavailable"
        if finished > verdict_at:
            return "unproven", (
                f"gate branch {name} finished after the fan-in approval"
            )
    missing_names = [
        name for name in WAVE_CHECKPOINT_BRANCHES if name not in current_names
    ]
    if missing_names:
        return "unavailable", (
            "wave gate branch records unavailable: " + ", ".join(missing_names)
        )
    return "ok", None


def _descendant_blob_size(
    root: Path, sha: str, path: str
) -> tuple[int | None, str | None]:
    result = _git_descendant(root, ["cat-file", "-s", f"{sha}:{path}"])
    if result is None or result.returncode != 0:
        return None, f"{path}: blob at {sha[:12]} unavailable"
    try:
        return int(str(result.stdout).strip()), None
    except ValueError:
        return None, f"{path}: blob size at {sha[:12]} unavailable"


def _descendant_text_blob(
    root: Path, sha: str, path: str
) -> tuple[str | None, str | None, str | None]:
    """Bounded UTF-8 text of one blob: (text, status, reason)."""
    size, problem = _descendant_blob_size(root, sha, path)
    if problem is not None:
        return None, "unavailable", problem
    if size is not None and size > _DESCENDANT_MAX_BLOB:
        return (
            None,
            "unproven",
            f"{path}: exceeds the {_DESCENDANT_MAX_BLOB}-byte proof bound",
        )
    blob = _git_descendant(
        root, ["cat-file", "blob", f"{sha}:{path}"], binary=True
    )
    if blob is None or blob.returncode != 0:
        return None, "unavailable", f"{path}: blob at {sha[:12]} unavailable"
    try:
        return blob.stdout.decode("utf-8"), None, None
    except UnicodeDecodeError:
        return None, "unproven", f"{path}: not a UTF-8 closure metadata file"


def _closure_report_layout(
    contract: dict[str, Any],
    member_task_ids: set[str],
    policy: dict[str, Any] | None,
) -> tuple[set[str], str | None, bool]:
    """Member report paths, the report directory prefix and layout support."""
    if not contract.get("task_reports"):
        return set(), None, True
    from ai_task.packets import handoff_config, task_report_relpath

    handoff = handoff_config(policy or {})
    directory = str(handoff.get("task_report_dir", "tasks")).strip() or "tasks"
    directory = directory.replace("\\", "/").strip("/") or "tasks"
    pattern = str(handoff.get("task_report_pattern", "{task_id}.md"))
    supported = pattern in CLOSURE_REPORT_PATTERNS
    paths = (
        {task_report_relpath(task_id, policy or {}) for task_id in member_task_ids}
        if supported
        else set()
    )
    return paths, directory + "/", supported


def _closure_path_role(
    path: str,
    contract: dict[str, Any],
    report_paths: set[str],
    report_dir: str | None,
    report_supported: bool,
) -> tuple[str | None, str | None]:
    """Typed closure role for one delta path, or the refusal reason."""
    if contract.get("backlog_index") == path:
        return "backlog_index", None
    if contract.get("changelog") == path:
        return "changelog", None
    tasks = contract.get("backlog_tasks")
    if tasks and not tasks.endswith("/") and path == tasks:
        return "inline_backlog", None
    if path in report_paths:
        return "task_report", None
    if tasks and tasks.endswith("/") and path.startswith(tasks):
        return "backlog_task_file", None
    if report_dir and path.startswith(report_dir):
        if not contract.get("task_reports"):
            return None, f"{path}: task reports are not a declared closure role"
        if not report_supported:
            return None, (
                f"{path}: the [handoff] task_report_pattern is not a "
                "recognized report layout"
            )
        return None, f"{path}: not a member task report path"
    return None, f"{path}: not a declared closure metadata path"


def _closure_mask_tasks(
    text: str, member_task_ids: set[str]
) -> tuple[list[str], dict[str, str], str | None]:
    """Only the status character inside each task record header is masked;
    the Progress line directly below a member task title is the only
    droppable byte. Every other byte - separator whitespace, a Progress
    line under a non-member title, Context, DoD, titles, dependencies and
    body text - must survive unchanged. A recognized header boundary must
    carry its own Task Context and Task DOD sections in order, so a
    task-looking line that lacks them is an ambiguous layout, never body
    text and never a status record, and a task id with more than one
    record is ambiguous evidence, never silently merged.
    """
    from ai_task.backlog import TASK_RE

    lines = text.split("\n")
    headers = [
        index for index, line in enumerate(lines) if TASK_RE.match(line)
    ]
    statuses: dict[str, str] = {}
    for position, index in enumerate(headers):
        match = TASK_RE.match(lines[index])
        task_id = match.group("id")
        if task_id in statuses:
            return [], {}, f"task {task_id} has more than one record"
        statuses[task_id] = match.group("status")
        end = (
            headers[position + 1]
            if position + 1 < len(headers)
            else len(lines)
        )
        body = lines[index + 1 : end]
        context_at = next(
            (at for at, row in enumerate(body) if row == "Task Context"), None
        )
        dod_at = next(
            (at for at, row in enumerate(body) if row == "Task DOD"), None
        )
        if context_at is None:
            return [], {}, (
                f"task {task_id} record has no Task Context section"
            )
        if dod_at is None:
            return [], {}, f"task {task_id} record has no Task DOD section"
        if context_at > dod_at:
            return [], {}, (
                f"task {task_id} record sections are out of order"
            )

    normalized: list[str] = []
    below_id: str | None = None
    for line in lines:
        match = TASK_RE.match(line)
        if match:
            normalized.append(
                line[: match.start("status")]
                + "?"
                + line[match.end("status") :]
            )
            below_id = match.group("id")
            continue
        if (
            below_id in member_task_ids
            and line.startswith(_DESCENDANT_PROGRESS_PREFIX)
        ):
            below_id = None
            continue
        below_id = None
        normalized.append(line)
    return normalized, statuses, None


def _closure_task_delta(
    path: str,
    old: str,
    new: str,
    member_task_ids: set[str],
    *,
    stem: str | None,
) -> tuple[str, str | None]:
    old_norm, old_status, problem = _closure_mask_tasks(old, member_task_ids)
    if problem is None:
        new_norm, new_status, problem = _closure_mask_tasks(
            new, member_task_ids
        )
    if problem is not None:
        return "unproven", f"{path}: {problem}"
    if stem is not None:
        if set(old_status) != {stem} or set(new_status) != {stem}:
            return "unproven", f"{path}: not a single-task file for {stem}"
        if stem not in member_task_ids:
            return (
                "unproven",
                f"{path}: task {stem} is not a checkpoint member",
            )
    else:
        if set(old_status) != set(new_status):
            return "unproven", f"{path}: the task set changed"
        foreign = sorted(
            task_id
            for task_id in old_status
            if old_status[task_id] != new_status[task_id]
            and task_id not in member_task_ids
        )
        if foreign:
            return "unproven", (
                f"{path}: non-member task status changed ({', '.join(foreign)})"
            )
    if old_norm != new_norm:
        return "unproven", (
            f"{path}: content beyond task status and Progress changed"
        )
    return "ok", None


def _closure_index_delta(
    path: str, old: str, new: str, member_task_ids: set[str]
) -> tuple[str, str | None]:
    from ai_task.backlog_store import INDEX_TASK_LINE_RE, is_marker_line

    def mask(
        text: str,
    ) -> tuple[list[str], dict[str, str], str | None]:
        lines: list[str] = []
        statuses: dict[str, str] = {}
        for line in text.split("\n"):
            if is_marker_line(line):
                continue
            match = INDEX_TASK_LINE_RE.match(line)
            if match:
                task_id = match.group("id")
                if task_id in statuses:
                    return [], {}, (
                        f"index task {task_id} has more than one entry"
                    )
                statuses[task_id] = match.group("status")
                lines.append(
                    line[: match.start("status")]
                    + "?"
                    + line[match.end("status") :]
                )
            else:
                lines.append(line)
        return lines, statuses, None

    old_norm, old_status, problem = mask(old)
    if problem is None:
        new_norm, new_status, problem = mask(new)
    if problem is not None:
        return "unproven", f"{path}: {problem}"
    if set(old_status) != set(new_status):
        return "unproven", f"{path}: the index task set changed"
    foreign = sorted(
        task_id
        for task_id in old_status
        if old_status[task_id] != new_status[task_id]
        and task_id not in member_task_ids
    )
    if foreign:
        return "unproven", (
            f"{path}: non-member index entry changed ({', '.join(foreign)})"
        )
    if old_norm != new_norm:
        return "unproven", (
            f"{path}: index content beyond member status changed"
        )
    return "ok", None


def _closure_changelog_delta(
    path: str, old: str, new: str, member_task_ids: set[str]
) -> tuple[str, str | None]:
    """Additions inside the existing ``## Unreleased`` section only: every
    original line stays in order and each added entry leads with a member
    task id."""
    old_lines = old.split("\n")
    new_lines = new.split("\n")
    if _CHANGELOG_UNRELEASED not in old_lines:
        return "unproven", f"{path}: no '## Unreleased' section to extend"
    start = old_lines.index(_CHANGELOG_UNRELEASED) + 1
    end = next(
        (
            index
            for index in range(start, len(old_lines))
            if old_lines[index].startswith("## ")
        ),
        len(old_lines),
    )
    head, tail = old_lines[:start], old_lines[end:]
    if (
        new_lines[: len(head)] != head
        or new_lines[len(new_lines) - len(tail) :] != tail
    ):
        return "unproven", f"{path}: content outside the Unreleased section changed"
    region = new_lines[len(head) : len(new_lines) - len(tail)]
    old_region = old_lines[start:end]
    pos = 0
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in region:
        if pos < len(old_region) and line == old_region[pos]:
            pos += 1
            if current:
                blocks.append(current)
                current = []
        elif line.strip():
            current.append(line)
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    if pos != len(old_region):
        return "unproven", f"{path}: Unreleased content was removed or reordered"
    for block in blocks:
        entries = [line for line in block if line.lstrip().startswith("- ")]
        if not entries:
            return "unproven", (
                f"{path}: Unreleased addition is not a changelog entry"
            )
        for line in entries:
            tokens = _CHANGELOG_ID_RE.findall(line)
            if not tokens or tokens[0] not in member_task_ids:
                return "unproven", (
                    f"{path}: Unreleased entry does not lead with a member "
                    "task id"
                )
    return "ok", None


def _descendant_entry_check(
    root: Path,
    gated: str,
    accepted: str,
    entry: dict[str, str],
    role: str,
    member_task_ids: set[str],
) -> tuple[str, str | None]:
    """(ok|unproven|unavailable, reason) for one typed delta entry."""
    path = entry["path"]
    if entry["status"] not in {"A", "M"}:
        return "unproven", (
            f"{path}: delta status {entry['status']} is not a permitted "
            "file change"
        )
    if role == "task_report":
        if entry["new_mode"] != "100644":
            return "unproven", (
                f"{path}: task report is not a non-executable regular file"
            )
    elif entry["new_mode"] not in _DESCENDANT_REGULAR_MODES:
        return "unproven", (
            f"{path}: non-regular delta entry (mode {entry['new_mode']})"
        )
    if entry["status"] == "M" and entry["old_mode"] != entry["new_mode"]:
        return "unproven", f"{path}: file mode changed in the accepted delta"
    if role == "backlog_task_file":
        name = path.rsplit("/", 1)[-1]
        if not name.endswith(".md"):
            return "unproven", f"{path}: not a backlog task file"
    if role == "task_report":
        size, problem = _descendant_blob_size(root, accepted, path)
        if problem is not None:
            return "unavailable", problem
        if size is not None and size > _DESCENDANT_MAX_BLOB:
            return "unproven", (
                f"{path}: exceeds the {_DESCENDANT_MAX_BLOB}-byte proof bound"
            )
        return "ok", None
    if entry["status"] == "A":
        return "unproven", f"{path}: adds a new {role} file"
    old_text, status, reason = _descendant_text_blob(root, gated, path)
    if status is not None:
        return status, reason
    new_text, status, reason = _descendant_text_blob(root, accepted, path)
    if status is not None:
        return status, reason
    if role == "backlog_task_file":
        return _closure_task_delta(
            path, old_text, new_text, member_task_ids,
            stem=path.rsplit("/", 1)[-1][: -len(".md")],
        )
    if role == "inline_backlog":
        return _closure_task_delta(
            path, old_text, new_text, member_task_ids, stem=None
        )
    if role == "backlog_index":
        return _closure_index_delta(path, old_text, new_text, member_task_ids)
    if role == "changelog":
        return _closure_changelog_delta(
            path, old_text, new_text, member_task_ids
        )
    return "unproven", f"{path}: unsupported closure role {role}"


def accepted_descendant_proof(
    root: Path | None,
    gated_revision: str | None,
    accepted_sha: str,
    contract: dict[str, Any] | None,
    member_runs: list[dict[str, Any]],
    *,
    declaration_problem: str | None = None,
    fan_in: dict[str, Any] | None = None,
    member_task_ids: list[str] | None = None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Bounded Git-delta proof for a tested-candidate/accepted-commit pair.

    Returns relationship evidence with ``status`` "proven" only when the
    fan-in facts are complete and ordered (branch finishes <= approve
    verdict <= accepted commit), the accepted commit is a Git descendant of
    the gated candidate, every delta entry is a typed closure metadata
    change attributable to checkpoint members, and every declared guard has
    a recorded passing receipt bound to the accepted SHA. "unproven" means
    an evaluated fact refused the proof (inverted ordering, unrelated
    ancestry, undeclared or non-member path, non-regular or mode-changing
    entry, content outside the allowed fields, recorded bound receipt that
    did not pass or was dirty); "unavailable" means a prerequisite is absent
    and nothing is claimed. ``missing`` names each precise component instead
    of a blanket flag.
    """
    proof: dict[str, Any] = {
        "status": "unavailable",
        "gated_revision": gated_revision,
        "accepted_sha": accepted_sha,
        "changed_paths": [],
        "guards": [],
        "missing": [],
    }
    missing: list[str] = proof["missing"]
    gated = str(gated_revision or "").lower()
    accepted = str(accepted_sha or "").lower()
    if root is None:
        missing.append("repository path unavailable for the Git delta proof")
        return proof
    if not re.fullmatch(r"[0-9a-f]{40,64}", gated):
        missing.append("gated candidate revision is not a full Git SHA")
        return proof
    if not re.fullmatch(r"[0-9a-f]{40,64}", accepted):
        missing.append("accepted commit is not a full Git SHA")
        return proof
    if declaration_problem is not None:
        missing.append(f"closure declaration invalid: {declaration_problem}")
        return proof
    if contract is None:
        missing.append("project [closure] declaration unavailable")
        return proof
    declared_guards = contract.get("guards") or []
    roles = [
        contract.get(key)
        for key in ("backlog_tasks", "backlog_index", "changelog")
    ]
    if not any(roles) and not contract.get("task_reports"):
        missing.append("no closure metadata roles declared for the accepted delta")
        return proof
    if not declared_guards:
        missing.append("no closure guards declared for the accepted revision")
        return proof
    fan_state, fan_reason = _descendant_fan_in(fan_in)
    if fan_state != "ok":
        proof["status"] = "unproven" if fan_state == "unproven" else "unavailable"
        missing.append(fan_reason or "fan-in ordering unavailable")
        return proof
    committed_at = _delivery_timestamp(fan_in.get("committed_at"))
    ancestry = _git_descendant(
        root, ["merge-base", "--is-ancestor", gated, accepted]
    )
    if ancestry is None or ancestry.returncode not in (0, 1):
        missing.append("Git ancestry check unavailable for the accepted commit")
        return proof
    if ancestry.returncode != 0:
        proof["status"] = "unproven"
        missing.append(
            f"accepted commit is not a descendant of gated candidate {gated}"
        )
        return proof
    diff = _git_descendant(
        root, ["diff", "--raw", "-z", "--no-renames", f"{gated}..{accepted}"]
    )
    if diff is None or diff.returncode != 0:
        missing.append(
            "Git delta between gated candidate and accepted commit unavailable"
        )
        return proof
    entries = _descendant_delta(diff.stdout)
    if entries is None:
        missing.append("Git delta attribution unavailable for the accepted commit")
        return proof
    if len(entries) > _DESCENDANT_MAX_DELTA:
        missing.append(
            f"accepted-commit delta exceeds the {_DESCENDANT_MAX_DELTA}-entry proof bound"
        )
        return proof
    proof["changed_paths"] = entries
    member_ids = {str(item) for item in member_task_ids or []}
    report_paths, report_dir, report_supported = _closure_report_layout(
        contract, member_ids, policy
    )
    tasks_dir = contract.get("backlog_tasks") or ""
    if (
        tasks_dir.endswith("/")
        and report_dir is not None
        and tasks_dir == report_dir
    ):
        missing.append(
            "task report directory overlaps declared backlog task files"
        )
        return proof
    refused: list[str] = []
    unavailable: list[str] = []
    for entry in entries:
        path = entry["path"]
        role, reason = _closure_path_role(
            path, contract, report_paths, report_dir, report_supported
        )
        if role is None:
            refused.append(reason or f"{path}: not a declared closure metadata path")
            continue
        entry["role"] = role
        status, problem = _descendant_entry_check(
            root, gated, accepted, entry, role, member_ids
        )
        if status == "ok":
            continue
        (refused if status == "unproven" else unavailable).append(
            problem or f"{path}: closure check failed"
        )
    for guard in declared_guards:
        label = _descendant_guard_label(guard)
        bound = _descendant_bound_receipts(guard, accepted, member_runs)
        if not bound:
            unavailable.append(
                f"guard {label}: no receipt bound to accepted {accepted}"
            )
            continue
        passing = None
        failing = None
        incomplete = None
        for row in bound:
            state, reason = _descendant_receipt_state(
                row["event"], guard["kind"], committed_at
            )
            if state == "pass" and passing is None:
                passing = row
            elif state == "fail" and failing is None:
                failing = reason
            elif state == "incomplete" and incomplete is None:
                incomplete = reason
        if passing is not None:
            view = {
                "kind": guard["kind"],
                "event_id": passing["event"].get("event_id"),
                "run_id": passing["run_id"],
            }
            if guard["kind"] == "worker-check":
                view["command_hash"] = passing["event"].get("command_hash")
            proof["guards"].append(view)
        elif failing is not None:
            refused.append(f"guard {label}: {failing}")
        else:
            unavailable.append(
                f"guard {label}: "
                f"{incomplete or 'bound receipts lack a finished clean observation'}"
            )
    if refused:
        proof["status"] = "unproven"
        missing.extend(refused)
        missing.extend(unavailable)
    elif unavailable:
        missing.extend(unavailable)
    else:
        proof["status"] = "proven"
    return proof


def _member_wave_gate_evidence(
    attempts: list[dict[str, Any]],
    checkpoints: list[dict[str, Any]] | None,
    accepted: dict[str, Any] | None,
    *,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Member-linked wave gate generations for one accepted task.

    Membership is resolved per immutable generation: a legal candidate
    replacement may change the member set, so a generation links to the task
    only through its own member run ids or member task ids; task ids survive
    retries, late linkage and predecessor runs removed by normal history
    compaction. Only the current generation can gate the accepted record: it
    binds the accepted commit SHA, or it carries the fan-in approve verdict
    recorded before that commit. Earlier generations stay superseded evidence
    without granting acceptance.
    """
    accepted = accepted or {}
    accepted_sha = str(accepted.get("sha") or "").lower()
    committed_at = _delivery_timestamp(accepted.get("committed_at"))
    attempt_ids = {str(run.get("id") or "") for run in attempts}
    task_ids = {str(run.get("task_id") or "") for run in attempts}
    if task_id:
        task_ids.add(str(task_id))
    accepted_rows: list[dict[str, Any]] = []
    superseded_rows: list[dict[str, Any]] = []
    full_spans_by_run: dict[str, list[tuple[dt.datetime, dt.datetime]]] = {}
    full_invocations_by_run: dict[str, list[dict[str, Any]]] = {}
    for raw in checkpoints or []:
        if not isinstance(raw, dict):
            continue
        generations = [*(raw.get("history") or []), raw]
        for index, generation in enumerate(generations):
            if not isinstance(generation, dict):
                continue
            run_ids = {str(item) for item in generation.get("member_run_ids", [])}
            member_tasks = {
                str(item) for item in generation.get("member_task_ids", [])
            }
            if not (attempt_ids & run_ids or task_ids & member_tasks):
                continue
            view = wave_checkpoint_view(generation)
            full_branches = [
                *generation.get("full_attempts", []),
                view["branches"]["full_checkpoint"],
            ]
            row = {
                "checkpoint_id": generation.get("id") or raw.get("id"),
                "generation": int(generation.get("generation") or 0),
                "revision": generation.get("revision"),
                "verdict": generation.get("verdict"),
                "verdict_at": generation.get("verdict_at"),
                "invalidated_at": generation.get("invalidated_at"),
                "member_task_ids": sorted(member_tasks),
                "member_run_ids": sorted(run_ids),
                "branches": view["branches"],
                "_full_branches": full_branches,
                "_review_branch": view["branches"]["independent_review"],
            }
            for branch in full_branches:
                span = interval(branch.get("started_at"), branch.get("finished_at"))
                invocation = branch.get("invocation")
                for run_id in run_ids:
                    if span:
                        full_spans_by_run.setdefault(run_id, []).append(span)
                    if invocation is not None:
                        full_invocations_by_run.setdefault(run_id, []).append(
                            {
                                "span": span,
                                "provenance": {
                                    "checkpoint_id": generation.get("id") or raw.get("id"),
                                    "generation": generation.get("generation"),
                                    "revision": generation.get("revision"),
                                    "invocation": invocation,
                                    "run_id": run_id,
                                },
                            }
                        )
            verdict_at = _delivery_timestamp(generation.get("verdict_at"))
            gates = bool(accepted_sha) and (
                str(generation.get("revision") or "").lower() == accepted_sha
                or (
                    generation.get("verdict") == "approve"
                    and (verdict_at is None or committed_at is None or verdict_at <= committed_at)
                )
            )
            if (
                index == len(generations) - 1
                and gates
                and not generation.get("invalidated_at")
            ):
                accepted_rows.append(row)
            else:
                superseded_rows.append(row)
    return {
        "accepted": accepted_rows,
        "superseded": superseded_rows,
        "full_spans_by_run": full_spans_by_run,
        "full_invocations_by_run": full_invocations_by_run,
    }


def _gate_candidate_row(row: dict[str, Any], accepted_sha: str) -> dict[str, Any]:
    return {
        "checkpoint_id": row["checkpoint_id"],
        "generation": row["generation"],
        "revision": row.get("revision"),
        "verdict": row.get("verdict"),
        "verdict_at": row.get("verdict_at"),
        "invalidated_at": row.get("invalidated_at"),
        "member_task_ids": row.get("member_task_ids", []),
        "member_run_ids": row.get("member_run_ids", []),
        "same_candidate": str(row.get("revision") or "").lower() == accepted_sha,
        "descendant": row.get("descendant"),
        "branches": {
            name: {
                "status": branch.get("status"),
                "started_at": branch.get("started_at"),
                "finished_at": branch.get("finished_at"),
            }
            for name, branch in row["branches"].items()
        },
    }


def _wave_gate_timing(
    accepted: dict[str, Any],
    evidence: dict[str, Any],
    window: tuple[dt.datetime, dt.datetime] | None,
    *,
    root: Path | None = None,
    policy: dict[str, Any] | None = None,
    member_runs: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[tuple[dt.datetime, dt.datetime]]]:
    accepted_sha = str(accepted.get("sha") or "").lower()
    superseded = [
        _gate_candidate_row(row, accepted_sha) for row in evidence["superseded"]
    ]
    descendant_contract, contract_problem = _normalize_closure(
        (policy or {}).get("closure")
    )

    def not_applicable(reason: str) -> tuple[dict[str, Any], list]:
        return {
            "applicable": False,
            "checkpoint_ids": [],
            "candidate_revisions": [],
            "same_candidate": None,
            "accepted_candidates": [],
            "superseded_candidates": superseded,
            "calendar_union_seconds": None,
            "overlap_seconds": None,
            "full_checkpoint_command_seconds": None,
            "full_checkpoint_calendar_union_seconds": None,
            "independent_review_calendar_union_seconds": None,
            "partial": True,
            "missing_evidence": [reason],
        }, []

    if not accepted_sha:
        return not_applicable("accepted candidate SHA unavailable")
    if not evidence["accepted"]:
        reason = (
            "wave checkpoints linked to this task did not gate the accepted commit"
            if evidence["superseded"]
            else "wave checkpoint state unavailable or not applicable"
        )
        return not_applicable(reason)

    full_spans: list[tuple[dt.datetime, dt.datetime]] = []
    review_spans: list[tuple[dt.datetime, dt.datetime]] = []
    command_seconds: list[float] = []
    missing: list[str] = []
    full_invocations = 0
    for row in evidence["accepted"]:
        label = row["checkpoint_id"]
        for branch in row["_full_branches"]:
            full_invocations += 1
            span = interval(branch.get("started_at"), branch.get("finished_at"))
            if span is None:
                missing.append(f"{label}/full_checkpoint: terminal interval unavailable")
            else:
                full_spans.extend(clip_interval(span, *window) if window else [span])
            seconds = branch.get("command_seconds")
            if isinstance(seconds, (int, float)) and math.isfinite(seconds) and seconds >= 0:
                command_seconds.append(float(seconds))
            else:
                missing.append(f"{label}/full_checkpoint: command duration unavailable")
        branch = row["_review_branch"]
        span = interval(branch.get("started_at"), branch.get("finished_at"))
        if span is None:
            missing.append(f"{label}/independent_review: terminal interval unavailable")
        else:
            review_spans.extend(clip_interval(span, *window) if window else [span])
        if str(row.get("revision") or "").lower() != accepted_sha:
            member_ids = {str(item) for item in row.get("member_run_ids") or []}
            members = [
                run
                for run in (member_runs or [])
                if str(run.get("id") or "") in member_ids
            ]
            branch_records = [
                {
                    "name": name,
                    "status": branch.get("status"),
                    "finished_at": branch.get("finished_at"),
                    "current": True,
                }
                for name, branch in row["branches"].items()
            ]
            branch_records.extend(
                {
                    "name": "full_checkpoint",
                    "status": branch.get("status"),
                    "finished_at": branch.get("finished_at"),
                    "current": False,
                }
                for branch in row["_full_branches"][:-1]
            )
            proof = accepted_descendant_proof(
                root,
                row.get("revision"),
                accepted_sha,
                descendant_contract,
                members,
                declaration_problem=contract_problem,
                fan_in={
                    "verdict": row.get("verdict"),
                    "verdict_at": row.get("verdict_at"),
                    "committed_at": accepted.get("committed_at"),
                    "branches": branch_records,
                },
                member_task_ids=row.get("member_task_ids"),
                policy=policy,
            )
            row["descendant"] = proof
            if proof["status"] != "proven":
                missing.extend(
                    f"{label}: accepted commit differs from gated candidate "
                    f"{row.get('revision')} ({component})"
                    for component in proof["missing"]
                    or ["descendant proof incomplete"]
                )
    gate_spans = full_spans + review_spans
    return {
        "applicable": True,
        "checkpoint_ids": sorted({row["checkpoint_id"] for row in evidence["accepted"]}),
        "candidate_revisions": [row.get("revision") for row in evidence["accepted"]],
        "same_candidate": all(
            str(row.get("revision") or "").lower() == accepted_sha
            for row in evidence["accepted"]
        ),
        "accepted_candidates": [
            _gate_candidate_row(row, accepted_sha) for row in evidence["accepted"]
        ],
        "superseded_candidates": superseded,
        "calendar_union_seconds": interval_union(gate_spans) if gate_spans else None,
        "overlap_seconds": _overlap_seconds(gate_spans) if gate_spans else None,
        "full_checkpoint_command_seconds": (
            round(sum(command_seconds), 3)
            if len(command_seconds) == full_invocations
            else None
        ),
        "full_checkpoint_calendar_union_seconds": (
            interval_union(full_spans) if full_spans else None
        ),
        "independent_review_calendar_union_seconds": (
            interval_union(review_spans) if review_spans else None
        ),
        "partial": bool(missing),
        "missing_evidence": missing,
    }, full_spans


def accepted_stage_timing(
    accepted: dict | None,
    attempts: list[dict],
    expected_attempts: int,
    checkpoints: list[dict[str, Any]] | None = None,
    *,
    root: Path | None = None,
    policy: dict[str, Any] | None = None,
    member_runs: list[dict[str, Any]] | None = None,
    publication_cutoff: dt.datetime | None = None,
) -> dict:
    """Elapsed coverage of the accepted Git window, retaining the evidence for each attempt.

    ``root`` and ``policy`` enable the bounded closure-descendant proof for a
    gated candidate that differs from the accepted commit; without them the
    difference is reported unavailable, never silently cleared. Guard
    receipts are searched on ``member_runs`` (the generation's member runs);
    it defaults to ``attempts``.
    """
    accepted = accepted or {}
    window = interval(accepted.get("first_started_at"), accepted.get("committed_at"))
    groups: dict[str, list] = {
        "first_worker": [],
        "repeat_worker": [],
        "configured_verify": [],
        "independent_review": [],
        "required_full_checkpoint": [],
    }
    measured = set()
    workers, reviewers, missing = [], [], []
    if not window:
        missing.append("accepted commit or dispatch window unavailable")
    if len(attempts) != expected_attempts:
        missing.append("historical attempts unavailable")
    gate_evidence = _member_wave_gate_evidence(attempts, checkpoints, accepted)
    verify_seconds = []
    verify_attempts = []
    unknown_order = len(attempts) != expected_attempts
    last = dt.datetime.max.replace(tzinfo=dt.timezone.utc)
    worker_order = []
    for run in attempts:
        run_id = run["id"]
        dispatch = _delivery_timestamp(run.get("started_at"))
        if window and dispatch and dispatch > window[1]:
            continue
        for index, (start, finish, source) in enumerate(_worker_spans(run)):
            stamp = _delivery_timestamp(start)
            if window and stamp and stamp > window[1]:
                continue
            worker_order.append(
                (
                    stamp or dispatch or last,
                    run_id,
                    index,
                    {
                        "run_id": run_id,
                        "started_at": start,
                        "finished_at": finish,
                        "basis": source,
                    },
                )
            )
            if not (stamp or dispatch):
                unknown_order = True
        attempt_evidence = verify_attempt_evidence(
            run,
            exclude=gate_evidence["full_invocations_by_run"].get(run["id"]),
        )
        seconds = attempt_evidence["task_scoped_command_seconds"]
        spans = attempt_evidence["task_spans"]
        gaps = attempt_evidence["gaps"]
        gate_owned = attempt_evidence["gate_owned_spans"]
        verify_attempts.append(
            {
                "run_id": run_id,
                "recorded_command_seconds": attempt_evidence[
                    "recorded_command_seconds"
                ],
                "intervals": attempt_evidence["intervals"],
                "intervals_partial": bool(gaps),
            }
        )
        if seconds is not None:
            verify_seconds.append(seconds)
        if gaps:
            missing.append(f"{run_id}: configured verify intervals missing or partial")
        if window and (spans or gate_owned):
            for span in spans:
                groups["configured_verify"].extend(clip_interval(span, *window))
            measured.add("configured_verify")
        sessions = run.get("review_sessions") or {}
        if not sessions:
            missing.append(f"{run_id}: no independent reviewer timing")
        for session_id, entry in sessions.items():
            span = interval(entry.get("started_at"), entry.get("finished_at"))
            reviewers.append(
                {
                    "run_id": run_id,
                    "session_id": session_id,
                    **entry,
                    "calendar_seconds": interval_union([span]) if span else None,
                }
            )
            if not span:
                missing.append(f"{run_id}/{session_id}: no measured reviewer end")
            elif window:
                groups["independent_review"].extend(clip_interval(span, *window))
                measured.add("independent_review")
    for index, (_, _, _, worker) in enumerate(sorted(worker_order)):
        span = interval(worker["started_at"], worker["finished_at"])
        workers.append({**worker, "calendar_seconds": interval_union([span]) if span else None})
        if span and window:
            group = "repeat_worker" if index else "first_worker"
            groups[group].extend(clip_interval(span, *window))
            measured.add(group)
        elif not span:
            missing.append(f"{worker['run_id']}: worker interval unavailable")
    wave_gate_timing, checkpoint_spans = _wave_gate_timing(
        accepted,
        gate_evidence,
        window,
        root=root,
        policy=policy,
        member_runs=attempts if member_runs is None else member_runs,
    )
    if checkpoint_spans:
        groups["required_full_checkpoint"].extend(checkpoint_spans)
        measured.add("required_full_checkpoint")
    missing.extend(wave_gate_timing["missing_evidence"] if wave_gate_timing["applicable"] else [])
    if unknown_order:
        missing.append("first and repeat worker attribution uncertain")
    totals = {name: interval_union(spans) if name in measured else None for name, spans in groups.items()}
    all_spans = [span for group in groups.values() for span in group]
    covered = interval_union(all_spans)
    if unknown_order:
        totals.update(first_worker=None, repeat_worker=None)
    elif len(workers) == 1 and window:
        totals["repeat_worker"] = 0.0
    result = {
        "sha": accepted.get("sha"),
        "run_ids": sorted(r["id"] for r in attempts),
        "calendar_seconds": accepted.get("calendar_seconds"),
        "stage_calendar_seconds": totals,
        "workers": workers,
        "review_sessions": reviewers,
        "verify_attempts": verify_attempts,
        "verify_recorded_command_seconds": round(sum(verify_seconds), 3) if verify_seconds else None,
        "worker_local_checks": "included in worker intervals; separate duration unknown",
        "covered_seconds": covered if window else None,
        "overlap_seconds": _overlap_seconds(all_spans) if window else None,
        "uncovered_seconds": round((window[1] - window[0]).total_seconds() - covered, 3) if window else None,
        "uncovered_classification": "unknown, not waiting",
        "missing_evidence": missing,
        "wave_gate_timing": wave_gate_timing,
    }
    result["delivery_followup"] = delivery_followup_timing(
        accepted, attempts, root=root, member_runs=member_runs, publication_cutoff=publication_cutoff,
    )
    return result


def _delivery_events(run: dict, kind: str) -> list[dict]:
    raw = run.get("delivery_events") or {}
    values = raw.values() if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    return [item for item in values if isinstance(item, dict) and item.get("kind") == kind]


def _point(entry: dict) -> dt.datetime | None:
    return _delivery_timestamp(entry.get("at"))


def _span_cell(spans: list[tuple[dt.datetime, dt.datetime]]) -> float | None:
    return interval_union(spans) if spans else None


def result_receipt_interval(
    result: dt.datetime | None, receipt: dt.datetime | None
) -> tuple[dt.datetime, dt.datetime] | None:
    """The measured result-to-receipt span, or None without one.

    Both endpoints come from stored run facts; an unknown endpoint or a
    receipt preceding the result yields no span. The caller reports that as
    explicit partial evidence, never as zero, idle, quota wait or model
    reasoning, and never adds this nested interval to a wider total.
    """
    if result is None or receipt is None or receipt < result:
        return None
    return (result, receipt)


def result_receipt_provenance(
    result: dt.datetime | None,
    receipt: dt.datetime | None,
    source: str,
) -> dict[str, str]:
    """Why the result-to-receipt interval is measured or not.

    ``source`` names the observed worker endpoint the interval starts from:
    worker_result_at, worker_finished_at, or a recorded
    worker:result event. A generic run
    finished_at alone never becomes the start.
    """
    if result is None and receipt is None:
        return {
            "state": "unknown",
            "reason": (
                "worker result and receipt endpoints missing; interval not derived "
                "(a generic finished_at is not a worker endpoint)"
            ),
        }
    if result is None:
        return {
            "state": "unknown",
            "reason": (
                "worker result endpoint missing: no worker_result_at, "
                "worker_finished_at or worker:result event; the "
                "generic finished_at is not a worker endpoint"
            ),
        }
    if receipt is None:
        return {
            "state": "unknown",
            "reason": "worker receipt endpoint missing; interval not derived",
        }
    if receipt < result:
        return {
            "state": "partial",
            "reason": "receipt precedes result; endpoints kept as observed, no interval derived",
        }
    return {
        "state": "measured",
        "basis": (
            f"observed worker endpoint ({source}) through "
            "worker_receipt_at; coordinator activity inside the interval is unknown"
        ),
    }


def _publication_events(
    runs: list[dict], cutoff: dt.datetime | None,
) -> list[tuple[dt.datetime, dict, dict]]:
    return sorted(
        (
            (pushed, owner, event)
            for owner in runs
            for event in _delivery_events(owner, "push")
            if event.get("action") == "success" and (pushed := _point(event)) is not None
            and (cutoff is None or pushed <= cutoff)
            and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", str(event.get("sha") or ""))
        ),
        key=lambda entry: (entry[0], str(entry[1].get("id") or ""), str(entry[2].get("event_id") or "")),
    )


def _publication_match(
    candidates: list[tuple[dt.datetime, dict, dict]],
    sha: str,
    accepted_at: dt.datetime | None,
    root: Path | None,
    proofs: dict[tuple[str, str], int | None],
    deadline: float,
) -> tuple[tuple[dt.datetime, dict, dict] | None, str | None]:
    if accepted_at is None:
        return None, "acceptance time unavailable"
    unavailable = unrelated = earlier = exhausted = False
    for pushed, owner, event in candidates:
        published = event["sha"].lower()
        if pushed < accepted_at:
            earlier = True
            continue
        if sha == published:
            return (pushed, owner, event), None
        if root is None or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
            continue
        pair = sha, published
        if pair not in proofs:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                exhausted = True
                continue
            proof = _git_descendant(
                root, ["merge-base", "--is-ancestor", *pair], local_history=True, timeout=remaining,
            )
            proofs[pair] = proof.returncode if proof is not None else None
        if proofs[pair] == 0:
            return (pushed, owner, event), None
        if proofs[pair] == 1:
            unrelated = True
        else:
            unavailable = True
    if exhausted:
        return None, "local Git ancestry inspection reached its time bound"
    if unavailable:
        return None, "local Git ancestry unavailable for a publication candidate"
    if unrelated:
        return None, "no observed publication contains the accepted commit"
    if earlier:
        return None, "no successful matching publication at or after acceptance"
    return None, "no observed successful publication for the accepted commit"


def _terminal_ci_events(
    events: list[dict], sha: str, pushed: dt.datetime, cutoff: dt.datetime | None,
) -> list[dict]:
    return sorted(
        (
            event for event in events
            if str(event.get("sha") or "").lower() == sha
            and event.get("action") in DELIVERY_EVENT_ACTIONS["ci"]
            and (terminal_at := _point(event)) is not None and terminal_at >= pushed
            and (cutoff is None or terminal_at <= cutoff)
        ),
        key=_point,
    )


def delivery_followup_timing(
    accepted: dict | None, attempts: list[dict], *,
    root: Path | None = None, member_runs: list[dict] | None = None,
    publication_cutoff: dt.datetime | None = None,
) -> dict:
    """Observed handoffs and post-commit timing without inventing missing waits."""
    accepted = accepted or {}
    ordered = sorted(
        attempts,
        key=lambda run: _delivery_timestamp(run.get("started_at") or run.get("created_at"))
        or dt.datetime.max.replace(tzinfo=dt.timezone.utc),
    )
    all_checks: list[tuple[dt.datetime, dt.datetime]] = []
    all_handoffs: list[tuple[dt.datetime, dt.datetime]] = []
    all_accepted_push: list[tuple[dt.datetime, dt.datetime]] = []
    all_ci: list[tuple[dt.datetime, dt.datetime]] = []
    all_repairs: list[tuple[dt.datetime, dt.datetime]] = []
    missing: list[str] = []
    rows: list[dict] = []
    accepted_sha = str(accepted.get("sha") or "").lower()
    accepted_at = _delivery_timestamp(accepted.get("committed_at"))
    candidates = _publication_events(
        [*(member_runs or []), *attempts], publication_cutoff,
    ) if root is not None else []
    ancestry: dict[tuple[str, str], int | None] = {}
    ancestry_deadline = time.monotonic() + _DESCENDANT_GIT_TIMEOUT
    accepted_push_observed = accepted_ci_observed = False
    starts = [
        (run, _delivery_timestamp(run.get("started_at") or run.get("created_at")))
        for run in ordered
    ]

    for run in ordered:
        run_id = str(run.get("id") or "unknown")
        check_rows = []
        check_spans = []
        for event in sorted(
            _delivery_events(run, "worker-check"),
            key=lambda item: str(item.get("event_id")),
        ):
            span = interval(event.get("started_at"), event.get("finished_at"))
            check_rows.append({
                "event_id": event.get("event_id"),
                "started_at": event.get("started_at"),
                "finished_at": event.get("finished_at"),
                "outcome": event.get("outcome"),
                "exit_code": event.get("exit_code"),
                "command_hash": event.get("command_hash"),
                "output_log": event.get("output_log"),
                "output_retained": event.get("output_retained"),
                "output_expired": event.get("output_expired"),
                "tail_lines": event.get("tail_lines"),
                "candidate_sha": event.get("candidate_sha"),
                "candidate_dirty": event.get("candidate_dirty"),
                "candidate_dirty_after": event.get("candidate_dirty_after"),
                "candidate_drifted": event.get("candidate_drifted"),
                "execution_cwd": event.get("execution_cwd"),
                "classification": event.get("classification"),
                "contract": event.get("contract"),
                "calendar_seconds": interval_union([span]) if span else None,
            })
            if span:
                check_spans.append(span)
                all_checks.append(span)
            else:
                missing.append(f"{run_id}: worker-local check interval incomplete")
        if not check_rows:
            missing.append(f"{run_id}: worker-local check intervals unavailable")

        worker_events = _delivery_events(run, "worker")
        launched = _delivery_timestamp(run.get("worker_started_at")) or next(
            (_point(event) for event in worker_events if event.get("action") == "launch"),
            None,
        )
        result = _delivery_timestamp(run.get("worker_result_at")) or _delivery_timestamp(
            run.get("worker_finished_at")
        )
        if result is None and run.get("attempts"):
            result = _delivery_timestamp(run["attempts"][-1].get("finished_at"))
        if result is None and not run.get("worker_timing_version"):
            result = _delivery_timestamp(run.get("finished_at"))
        if result is None:
            result = next(
                (_point(event) for event in worker_events if event.get("action") == "result"),
                None,
            )
        handoff_events = sorted(
            (event for event in _delivery_events(run, "handoff") if _point(event)),
            key=_point,
        )
        handoff = next(
            (_point(event) for event in handoff_events if result and _point(event) >= result),
            None,
        )
        handoff_span = (result, handoff) if result and handoff else None
        if handoff_span:
            all_handoffs.append(handoff_span)
        else:
            missing.append(f"{run_id}: worker result to handoff unavailable")
        # the receipt boundary is its own cell, never summed into
        # the wider result-to-handoff stage or any total (the interval nests
        # inside it whenever the handoff was observed at or after the receipt).
        # Review rework: the start must be an observed WORKER endpoint — the
        # explicit result or finish stamp, or a recorded
        # worker:result event — named in the provenance. A generic finished_at
        # alone leaves the start unknown, and the legacy result-to-handoff
        # chain above keeps its own separate fallbacks untouched.
        receipt_start = _delivery_timestamp(run.get("worker_result_at"))
        receipt_start_source = "worker_result_at"
        if receipt_start is None:
            receipt_start = _delivery_timestamp(run.get("worker_finished_at"))
            receipt_start_source = "worker_finished_at"
        if receipt_start is None:
            receipt_start = next(
                (point for event in worker_events if event.get("action") == "result"
                 and (point := _point(event)) is not None),
                None,
            )
            receipt_start_source = "worker:result event"
        receipt = _delivery_timestamp(run.get("worker_receipt_at"))
        receipt_span = result_receipt_interval(receipt_start, receipt)
        receipt_provenance = result_receipt_provenance(
            receipt_start, receipt, receipt_start_source
        )

        push_events = sorted(
            (event for event in _delivery_events(run, "push")
             if publication_cutoff is None or (_point(event) or publication_cutoff) <= publication_cutoff),
            key=lambda event: _point(event) or dt.datetime.max.replace(tzinfo=dt.timezone.utc),
        )
        ci_events = _delivery_events(run, "ci")
        publication_rows = [
            {
                "event_id": event.get("event_id"),
                "started_at": event.get("started_at"),
                "terminal_at": event.get("at"),
                "outcome": event.get("action"),
                "exit_code": event.get("exit_code"),
                "sha": event.get("sha"),
            }
            for event in push_events
        ]
        ci_rows = []
        seen_sha: set[str] = set()
        for push in push_events:
            sha = str(push.get("sha") or "").lower()
            pushed = _point(push)
            if push.get("action") != "success" or not sha or not pushed or sha in seen_sha:
                continue
            seen_sha.add(sha)
            terminals = _terminal_ci_events(ci_events, sha, pushed, publication_cutoff)
            if not terminals:
                missing.append(f"{run_id}/{sha}: terminal CI unavailable")
                terminals = [None]
            for terminal_index, terminal in enumerate(terminals):
                terminal_at = _point(terminal) if terminal else None
                ci_span = (pushed, terminal_at) if terminal_at else None
                if ci_span:
                    all_ci.append(ci_span)
                repair_run = repair_at = retry_at = None
                repair_span = None
                if terminal and terminal.get("action") == "failure" and terminal_at:
                    later_terminal = next(
                        (_point(item) for item in terminals[terminal_index + 1:] if _point(item)),
                        None,
                    )
                    repair = next(
                        ((candidate, start) for candidate, start in starts if start and start >= terminal_at),
                        None,
                    )
                    if repair:
                        repair_run = str(repair[0].get("id") or "unknown")
                        repair_at = repair[1]
                        repair_span = (terminal_at, repair_at)
                        all_repairs.append(repair_span)
                    elif later_terminal:
                        retry_at = later_terminal
                    else:
                        missing.append(f"{run_id}/{sha}: repair dispatch unavailable")
                ci_rows.append({
                    "event_id": terminal.get("event_id") if terminal else None,
                    "sha": sha,
                    "pushed_at": push.get("at"),
                    "terminal_at": terminal.get("at") if terminal else None,
                    "conclusion": terminal.get("action") if terminal else None,
                    "exit_code": terminal.get("exit_code") if terminal else None,
                    "push_to_terminal_ci_seconds": interval_union([ci_span]) if ci_span else None,
                    "retry_terminal_at": retry_at.isoformat() if retry_at else None,
                    "repair_run_id": repair_run,
                    "repair_dispatched_at": repair_at.isoformat() if repair_at else None,
                    "ci_failure_to_repair_dispatch_seconds": interval_union([repair_span]) if repair_span else None,
                })

        run_accepted = run.get("accepted_commit") or {}
        run_sha = str(run_accepted.get("sha") or "").lower()
        run_accepted_at = _delivery_timestamp(run_accepted.get("committed_at"))
        accepted_push_span = publication_link = None
        if run_sha and (run.get("release_observation") or {}).get("mode") != "local-only":
            matching_push, reason = _publication_match(
                candidates if root is not None else _publication_events([run], publication_cutoff),
                run_sha, run_accepted_at, root, ancestry, ancestry_deadline,
            )
            if matching_push and run_accepted_at:
                pushed, owner, push = matching_push
                published_sha = push["sha"].lower()
                terminals = _terminal_ci_events(
                    _delivery_events(owner, "ci"), published_sha, pushed, publication_cutoff,
                )
                accepted_push_span = run_accepted_at, pushed
                all_accepted_push.append(accepted_push_span)
                all_ci.extend((pushed, _point(event)) for event in terminals)
                publication_link = {
                    "accepted_sha": run_sha,
                    "published_sha": published_sha,
                    "owner_run_id": owner.get("id"),
                    "push_event_id": push.get("event_id"),
                    "pushed_at": push.get("at"),
                    "relation": "exact" if run_sha == published_sha else "ancestor",
                    "terminal_ci": [
                        {"sha": event["sha"], "event_id": event.get("event_id"),
                         "at": event.get("at"), "conclusion": event["action"]}
                        for event in terminals
                    ],
                }
                if not terminals:
                    missing.append(f"{run_id}/{published_sha}: terminal CI unavailable")
                if run_sha == accepted_sha:
                    accepted_push_observed = True
                    accepted_ci_observed |= bool(terminals)
            else:
                missing.append(f"{run_id}/{run_sha}: accepted SHA publication unavailable ({reason})")

        rows.append({
            "run_id": run_id,
            "created_at": run.get("created_at"),
            "worker_launched_at": launched.isoformat() if launched else None,
            "worker_checks": check_rows,
            "worker_check_calendar_union_seconds": _span_cell(check_spans),
            "worker_result_at": result.isoformat() if result else None,
            "worker_receipt_at": receipt.isoformat() if receipt else None,
            "worker_result_to_receipt_started_at": receipt_start.isoformat() if receipt_start else None,
            "worker_result_to_receipt_seconds": (
                interval_union([receipt_span]) if receipt_span else None
            ),
            "worker_result_to_receipt_provenance": receipt_provenance,
            "handoff_at": handoff.isoformat() if handoff else None,
            "worker_result_to_handoff_seconds": interval_union([handoff_span]) if handoff_span else None,
            "accepted_commit": run_accepted or None,
            "release_observation": run.get("release_observation"),
            "publication_attempts": publication_rows,
            "publication_link": publication_link,
            "accepted_to_push_seconds": interval_union([accepted_push_span]) if accepted_push_span else None,
            "ci_attempts": ci_rows,
        })

    local_only = any(
        (run.get("release_observation") or {}).get("mode") == "local-only"
        and str((run.get("accepted_commit") or {}).get("sha") or "").lower()
        == accepted_sha
        for run in ordered
    )
    if accepted_sha and accepted_at and not accepted_push_observed and not local_only:
        missing.append("accepted SHA publication unavailable")
    observed = all_checks + all_handoffs + all_accepted_push + all_ci + all_repairs
    return {
        "attempts": rows,
        "task_calendar_union_seconds": {
            "worker_local_checks": _span_cell(all_checks),
            "worker_result_to_handoff": _span_cell(all_handoffs),
            "accepted_sha_to_push": _span_cell(all_accepted_push),
            "push_to_terminal_ci": _span_cell(all_ci),
            "ci_failure_to_repair_dispatch": _span_cell(all_repairs),
        },
        "waiting_calendar_union_seconds": interval_union(all_ci),
        "waiting_basis": "observed successful push to terminal CI only",
        "publication_applicability": (
            "observed" if accepted_push_observed else "not_applicable" if local_only else "unknown"
        ),
        "required_ci_applicability": (
            "observed" if accepted_ci_observed else "not_applicable" if local_only else "unknown"
        ),
        "deployment_applicability": "separate_optional_stage",
        "observed_calendar_union_seconds": interval_union(observed),
        "not_additive": (
            "category totals union parallel and repeated intervals; "
            "worker-local checks remain nested in worker time"
        ),
        "unknown_evidence": list(dict.fromkeys(missing)),
    }


def retry_full_checkpoint(root: Path, checkpoint_id: str, revision: str, *, reason: str, evidence: str) -> dict:
    """Re-arm a failed command only after observed same-candidate input preparation."""
    from ai_task.local_storage import read_local_regular_file

    revision = _candidate_revision(revision)
    if not reason.strip():
        die("full retry needs an explicit changed-input reason")
    path = root / evidence
    try:
        if path.resolve(strict=True) != path or not path.is_relative_to(root):
            die("unsafe full retry evidence path")
        raw = read_local_regular_file(path, 65536)
        proof = json.loads(raw)
        prepared = _delivery_timestamp(proof.get("prepared_at"))
        if (proof.get("revision") != revision or proof.get("status") != "passed"
                or proof.get("joined") is not True or proof.get("cleanup") != []
                or not isinstance(proof.get("changed_input"), str) or not proof["changed_input"].strip()
                or prepared is None):
            die("full retry requires complete preparation evidence")
    except (OSError, ValueError, TypeError, AttributeError):
        die("full retry needs bounded regular JSON preparation evidence for the candidate")
    with _state_lock(root):
        state = _read_state_unlocked(root)
        checkpoint = state.get("wave_checkpoints", {}).get(checkpoint_id)
        if not isinstance(checkpoint, dict) or checkpoint.get("revision") != revision:
            die("stale full retry candidate")
        branch = checkpoint["branches"]["full_checkpoint"]
        review = checkpoint["branches"]["independent_review"]
        run = state.get("runs", {}).get(review.get("run_id"), {})
        receipt = run.get("review_sessions", {}).get(review.get("session_id"), {})
        if (checkpoint.get("invalidated_at") or checkpoint.get("verdict") not in (None, "rework")
                or branch.get("status") != "failed" or review.get("status") != "passed"
                or receipt.get("status") != "finished" or receipt.get("revision") != revision):
            die("full retry requires failed full and completed passing same-candidate review")
        finished = _delivery_timestamp(branch.get("finished_at"))
        if finished is None or prepared < finished or prepared > _delivery_timestamp(now()):
            die("preparation evidence predates the failed full checkpoint")
        try:
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True, timeout=5).strip()
            dirty = subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=all"], cwd=root, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            die("cannot establish clean full retry candidate")
        if head != revision or dirty.strip():
            die("full retry requires the exact clean candidate; code changes need fresh affected review")
        if not branch.get("command") or not branch.get("command_hash"):
            die("full retry needs the original required command binding")
        checkpoint.setdefault("full_attempts", []).append(copy.deepcopy(branch))
        checkpoint["branches"]["full_checkpoint"] = _checkpoint_branch("full_checkpoint")
        checkpoint["branches"]["full_checkpoint"].update(
            retry_command=list(branch["command"]), retry_command_hash=branch["command_hash"])
        checkpoint.setdefault("full_retry_inputs", []).append({"at": now(), "reason": reason,
            "evidence": evidence, "sha256": hashlib.sha256(raw).hexdigest()})
        checkpoint["verdict"] = None
        checkpoint["verdict_at"] = None
        checkpoint.pop("verdict_run_id", None)
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), state)
        return wave_checkpoint_view(checkpoint)
