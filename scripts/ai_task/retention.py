"""Canonical state protections shared by bounded retention consumers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ai_task._shared import pid_alive


@dataclass(frozen=True)
class RunRetention:
    terminal: bool
    accepted_superseded: bool
    reason: str | None


def accepted_run(run: Any) -> bool:
    if not isinstance(run, dict):
        return False
    commit = run.get("accepted_commit")
    sha = commit.get("sha") if isinstance(commit, dict) else None
    return bool(
        run.get("status") == "done" and run.get("verdict") == "approve"
        and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40,64}", sha)
    )


def run_retention_state(state: dict[str, Any], run_id: str) -> RunRetention:
    run = state.get("runs", {}).get(run_id)
    if not isinstance(run, dict):
        return RunRetention(False, False, "unknown run metadata")
    terminal = run.get("status") in {"done", "dry_run", "failed", "backend_unusable", "superseded"}
    successor_id = run.get("accepted_successor_run_id")
    successor = state.get("runs", {}).get(successor_id) if isinstance(successor_id, str) else None
    superseded = bool(
        terminal and run.get("recovery_retired_at") and successor_id != run_id
        and run.get("task_id") and isinstance(successor, dict)
        and successor.get("task_id") == run["task_id"]
        and accepted_run(successor)
    )
    reason = None
    if not terminal:
        reason = "active, pending acceptance or unknown run"
    elif pid_alive(run.get("pid")):
        reason = "live run process"
    elif run_id in state.get("review_queue", []):
        reason = "pending review/acceptance queue"
    elif any(run.get(key) for key in ("pinned", "protected", "pending_acceptance", "keep_worktree")):
        reason = "pinned/protected/pending acceptance"
    elif any(isinstance(lease, dict) and lease.get("run_id") == run_id for lease in state.get("leases", {}).values()):
        reason = "task lease remains"
    elif run.get("worktree_path"):
        reason = "checkout/recovery ownership remains"
    return RunRetention(terminal, superseded, reason)
