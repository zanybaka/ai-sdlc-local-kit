"""Bounded reconciliation and lifecycle updates for the persisted review queue."""

from __future__ import annotations

import time
from typing import Any

_PROGRESS_KEY = "review_queue_reconciliation"
_REVIEW_OWNING_STATUSES = frozenset(
    {"running", "paused", "waiting_quota", "fixing", "needs_recovery", "needs_review"}
)


def retired_handoff(run: dict[str, Any]) -> bool:
    return bool(run.get("retired_at") and run.get("verdict") in {"split", "escalate"})


def _invalidate_progress(state: dict[str, Any]) -> None:
    state.pop(_PROGRESS_KEY, None)


def enqueue_review_run(state: dict[str, Any], run_id: str) -> None:
    """Keep exactly one queue entry for a run entering review."""
    queue = state.setdefault("review_queue", [])
    state["review_queue"] = [key for key in queue if key != run_id]
    state["review_queue"].append(run_id)
    _invalidate_progress(state)


def remove_review_run(state: dict[str, Any], run_id: str) -> int:
    """Remove every queue entry owned by one lifecycle transition."""
    queue = state.setdefault("review_queue", [])
    kept = [key for key in queue if key != run_id]
    removed = len(queue) - len(kept)
    if removed:
        state["review_queue"] = kept
        _invalidate_progress(state)
    return removed


def _owns_review(run: Any) -> bool:
    return isinstance(run, dict) and run.get("status") in _REVIEW_OWNING_STATUSES


def reconcile_review_queue(
    state: dict[str, Any], *, max_entries: int, deadline: float
) -> dict[str, Any]:
    """Repair a bounded prefix and persist enough progress to resume safely."""
    if max_entries < 1:
        raise ValueError("review queue reconciliation needs at least one entry")
    queue = state.setdefault("review_queue", [])
    if not isinstance(queue, list):
        queue = []
        state["review_queue"] = queue

    raw_progress = state.get(_PROGRESS_KEY)
    progress = raw_progress if isinstance(raw_progress, dict) else {}
    cursor = progress.get("cursor", 0)
    saved_seen = progress.get("seen", [])
    if (
        not isinstance(cursor, int)
        or cursor < 0
        or cursor > len(queue)
        or not isinstance(saved_seen, list)
        or any(not isinstance(key, str) for key in saved_seen)
        or len(saved_seen) != cursor
        or queue[:cursor] != saved_seen
    ):
        cursor = 0
        saved_seen = []

    seen = set(saved_seen)
    scanned = 0
    repaired = 0
    runs = state.get("runs", {})
    if not isinstance(runs, dict):
        runs = {}

    while cursor < len(queue) and scanned < max_entries and time.monotonic() < deadline:
        run_id = queue[cursor]
        scanned += 1
        if (
            not isinstance(run_id, str)
            or run_id in seen
            or not _owns_review(runs.get(run_id))
        ):
            queue.pop(cursor)
            repaired += 1
            continue
        seen.add(run_id)
        cursor += 1

    pending = cursor < len(queue)
    if pending:
        state[_PROGRESS_KEY] = {"cursor": cursor, "seen": queue[:cursor]}
    else:
        state.pop(_PROGRESS_KEY, None)
    progress_changed = raw_progress != state.get(_PROGRESS_KEY)
    return {
        "scanned": scanned,
        "repaired": repaired,
        "pending": len(queue) - cursor if pending else 0,
        "continuation": "next bounded pass" if pending else None,
        "state_changed": bool(repaired or progress_changed),
    }
