"""Compact opt-in delivery measurement, using run records rather than activity scans."""

from __future__ import annotations

import datetime as dt
import re
import statistics
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ai_task._shared import app_path, die
from ai_task.decisions import _delivery_timestamp, delivery_health, released_task_runs
from ai_task.delivery_timing import (
    _member_wave_gate_evidence,
    accepted_stage_timing,
    verify_evidence,
)
from ai_task.delivery_timing import clip_interval as _clip
from ai_task.delivery_timing import interval as _interval
from ai_task.delivery_timing import interval_union as _union
from ai_task.policy import read_config, read_policy
from ai_task.state import _state_lock, _write_json_atomic, load_state, read_json


def engagement_path(root: Path) -> Path:
    return app_path(root) / "engagement.json"


def _runs(state: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(run, id=key) for key, run in state.get("runs", {}).items()
            if isinstance(run, dict) and run.get("status") != "dry_run"]


def _timing_runs(state: dict[str, Any]) -> list[dict[str, Any]]:
    runs = _runs(state)
    seen = {run["id"] for run in runs}
    history = state.get("run_timing") or {}
    for run_id, record in sorted(history.items()):
        if (
            run_id not in seen
            and isinstance(record, dict)
            and record.get("status") != "dry_run"
        ):
            runs.append(dict(record, id=run_id))
    return runs


def accepted_commit_timing(root: Path, state: dict, run: dict, sha: str) -> dict:
    """Measure the accepted Git commit across all recorded attempts of this task."""
    if run.get("verdict") != "approve" or not re.fullmatch(r"[0-9a-fA-F]{7,64}", sha):
        die("--accepted-commit requires an approved run and a Git commit SHA")
    commit = subprocess.run(
        ["git", "show", "-s", "--no-notes", "--no-show-signature", "--format=%H%n%cI",
         f"{sha}^{{commit}}", "--"],
        cwd=root, capture_output=True, text=True, timeout=10, check=False,
    )
    if commit.returncode:
        die(f"cannot resolve accepted commit {sha}")
    full_sha, committed_at = commit.stdout.strip().splitlines()
    previous = run.get("accepted_commit")
    if previous:
        if previous["sha"] != full_sha:
            die("this run already records a different accepted commit")
        return previous
    starts = [_delivery_timestamp(r.get("started_at")) for r in _timing_runs(state)
              if r.get("task_id") == run["task_id"]]
    first = min(starts) if starts and all(starts) else None
    interval = _interval(first.isoformat() if first else None, committed_at)
    return {"sha": full_sha, "committed_at": committed_at,
            "first_started_at": first.isoformat() if first else None,
            "calendar_seconds": (interval[1] - interval[0]).total_seconds() if interval else None}


def start_engagement(
    root: Path, state: dict[str, Any], *, head: str, session_id: str,
    as_of: dt.datetime, new: bool = False,
) -> dict[str, Any]:
    """Resume preserves origin; only an explicit new engagement replaces it."""
    with _state_lock(root):
        saved = read_json(engagement_path(root), {})
        saved = _started(saved, state, head, session_id, as_of, new)
        _write_json_atomic(engagement_path(root), saved)
        return saved


def _started(saved: dict, state: dict, head: str, session_id: str, as_of: dt.datetime, new: bool) -> dict:
    if not saved or new:
        runs = _runs(state)
        baseline = [r for r in released_task_runs(runs)
                    if _delivery_timestamp(r["completed_at"]) <= as_of]
        released = {r["task_id"] for r in baseline}
        undated = {r["task_id"] for r in runs if isinstance(r.get("task_id"), str)
                   and r.get("status") == "done" and r.get("verdict") == "approve"
                   and _delivery_timestamp(r.get("completed_at")) is None}
        saved = {
            "schema_version": 1, "started_at": as_of.isoformat(),
            "timezone": str(as_of.tzinfo), "initial_head": head,
            "baseline_released_ids": sorted(released),
            "baseline_undated_approved_ids": sorted(undated),
            "carry_in_run_ids": sorted(r["id"] for r in runs if r.get("task_id") not in released),
            "sessions": {}, "waits": [], "releases": {}, "first_three_reported_at": None,
        }
    saved["sessions"].setdefault(session_id, as_of.isoformat())
    return saved


def _attempts_at_release(task_id: str, runs: list[dict], end: dt.datetime) -> list[dict]:
    return [r for r in runs if r.get("task_id") == task_id
            and (_delivery_timestamp(r.get("started_at") or r.get("created_at")) or end) <= end
            and (_delivery_timestamp(r.get("completed_at")) or end) <= end]


def _attempts_as_of(task_id: str, runs: list[dict], end: dt.datetime) -> list[dict]:
    """Attempts visible by report time, including repairs after first approval."""
    return [
        run for run in runs
        if run.get("task_id") == task_id
        and (_delivery_timestamp(run.get("started_at") or run.get("created_at")) or end) <= end
    ]


# Row keys holding [start, end] interval pairs, serialized into saved
# releases so normal history compaction keeps the measured boundaries.
_INTERVAL_ROW_KEYS = ("_post", "_verify", "_cycle", "_gate", "_gate_full")


def _accepted_source(record: dict, attempts: list[dict]) -> dict:
    accepted_runs = [run for run in attempts if isinstance(run.get("accepted_commit"), dict)]
    return max(
        accepted_runs,
        key=lambda run: _delivery_timestamp(run["accepted_commit"].get("committed_at"))
        or dt.datetime.min.replace(tzinfo=dt.timezone.utc),
        default=record,
    )


def _saved_verify_attempts(timing: dict | None) -> dict[str, dict]:
    if not isinstance(timing, dict):
        return {}
    return {
        str(item["run_id"]): item
        for item in timing.get("verify_attempts") or []
        if isinstance(item, dict) and item.get("run_id")
    }


def _attempt_has_verify_evidence(run: dict) -> bool:
    cell = (run.get("phase_timing") or {}).get("verify") or {}
    return isinstance(cell.get("elapsed_seconds"), (int, float)) or bool(
        cell.get("intervals")
    )


def _saved_attempt_record(timing: dict, run_id: str, task_id: str | None) -> dict:
    record: dict[str, Any] = {
        "id": run_id,
        "task_id": task_id,
        "_saved_timing": True,
    }
    workers = [
        item
        for item in timing.get("workers") or []
        if isinstance(item, dict) and str(item.get("run_id")) == str(run_id)
    ]
    if workers:
        record["attempts"] = [
            {
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
            }
            for item in workers
        ]
    sessions = {}
    for item in timing.get("review_sessions") or []:
        if not isinstance(item, dict) or str(item.get("run_id")) != str(run_id):
            continue
        session_id = item.get("session_id")
        if session_id:
            sessions[session_id] = {
                key: item[key]
                for key in ("started_at", "finished_at", "status", "revision", "source")
                if key in item
            }
    if sessions:
        record["review_sessions"] = sessions
    verify = _saved_verify_attempts(timing).get(str(run_id))
    if verify:
        record["phase_timing"] = {
            "verify": {
                "elapsed_seconds": verify.get("recorded_command_seconds"),
                "intervals": verify.get("intervals") or [],
                "intervals_partial": bool(verify.get("intervals_partial")),
            }
        }
    starts = [
        stamp
        for item in workers
        if (stamp := _delivery_timestamp(item.get("started_at"))) is not None
    ]
    starts.extend(
        stamp
        for item in (verify or {}).get("intervals") or []
        if isinstance(item, dict)
        and (stamp := _delivery_timestamp(item.get("started_at"))) is not None
    )
    if starts:
        record["started_at"] = min(starts).isoformat()
        record["created_at"] = record["started_at"]
    ends = [
        stamp
        for item in workers
        if (stamp := _delivery_timestamp(item.get("finished_at"))) is not None
    ]
    if ends:
        record["finished_at"] = max(ends).isoformat()
    return record


def _attempts_with_saved(record: dict, attempts: list[dict]) -> list[dict]:
    source = _accepted_source(record, attempts)
    timing = source.get("accepted_timing") or record.get("accepted_timing")
    if not isinstance(timing, dict):
        return list(attempts)
    attempt_ids = {str(run.get("id") or "") for run in attempts}
    task_id = record.get("task_id") or next(
        (run.get("task_id") for run in attempts if run.get("task_id")), None
    )
    merged = list(attempts)
    for run_id in sorted(
        str(item) for item in timing.get("run_ids") or [] if item is not None
    ):
        if run_id and run_id not in attempt_ids:
            merged.append(_saved_attempt_record(timing, run_id, task_id))
    return merged


def _reported_stages(
    record: dict,
    attempts: list[dict],
    expected: int,
    checkpoints: list[dict] | None = None,
    *,
    root: Path | None = None,
    policy: dict | None = None,
    member_runs: list[dict] | None = None,
    publication_cutoff: dt.datetime | None = None,
) -> dict:
    source = _accepted_source(record, attempts)
    merged_attempts = _attempts_with_saved(record, attempts)
    return accepted_stage_timing(
        source.get("accepted_commit"),
        merged_attempts,
        expected,
        checkpoints,
        root=root,
        policy=policy,
        member_runs=member_runs,
        publication_cutoff=publication_cutoff,
    )


def _gate_span_sets(
    task_id: str,
    attempts: list[dict],
    checkpoints: list[dict] | None,
    accepted_commit: dict | None,
) -> tuple[list, list, list]:
    """Per-run recorded gate invocations to exclude from task verify, plus the
    accepted group's full and combined gate spans for engagement unions."""
    evidence = _member_wave_gate_evidence(
        attempts, checkpoints, accepted_commit, task_id=task_id
    )
    window = _interval(
        (accepted_commit or {}).get("first_started_at"),
        (accepted_commit or {}).get("committed_at"),
    )

    def clipped(branch: dict) -> list:
        span = _interval(branch.get("started_at"), branch.get("finished_at"))
        if not span:
            return []
        return _clip(span, *window) if window else [span]

    gate_full: list = []
    gate: list = []
    for row in evidence["accepted"]:
        for branch in row["_full_branches"]:
            spans = clipped(branch)
            gate_full.extend(spans)
            gate.extend(spans)
        gate.extend(clipped(row["_review_branch"]))
    return evidence["full_invocations_by_run"], gate_full, gate


def _verify_cells(
    attempts: list[dict],
    exclude: dict[str, list] | None,
    retained: dict[str, dict] | None = None,
) -> tuple[float, int, list, int]:
    """Task-scoped verify command total, gap counts, and dated spans."""
    command_seconds = 0.0
    missing_commands = 0
    spans: list = []
    gaps = 0
    live_ids = {str(run.get("id") or "") for run in attempts}
    for run in attempts:
        seconds, run_spans, run_gaps, _gate_owned = verify_evidence(
            run, exclude=(exclude or {}).get(run["id"])
        )
        if seconds is None:
            missing_commands += 1
        else:
            command_seconds += seconds
        spans.extend(run_spans)
        gaps += run_gaps
    for run_id, cell in (retained or {}).items():
        if str(run_id) in live_ids:
            continue
        pseudo_run = {
            "id": run_id,
            "phase_timing": {
                "verify": {
                    "elapsed_seconds": cell.get("recorded_command_seconds"),
                    "intervals": cell.get("intervals") or [],
                    "intervals_partial": bool(cell.get("intervals_partial")),
                }
            },
        }
        seconds, run_spans, run_gaps, _gate_owned = verify_evidence(
            pseudo_run, exclude=(exclude or {}).get(run_id)
        )
        if seconds is None:
            missing_commands += 1
        else:
            command_seconds += seconds
        spans.extend(run_spans)
        gaps += run_gaps
    return command_seconds, missing_commands, spans, gaps


def _task_row(
    release: dict,
    runs: list[dict],
    tasks: dict,
    origin: dt.datetime,
    checkpoints: list[dict] | None = None,
    *,
    root: Path | None = None,
    policy: dict | None = None,
    member_runs: list[dict] | None = None,
) -> dict:
    end = _delivery_timestamp(release["completed_at"])
    attempts = _attempts_with_saved(
        release, _attempts_at_release(release["task_id"], runs, end)
    )
    starts = [_delivery_timestamp(r.get("started_at") or r.get("created_at")) for r in attempts]
    start = min(starts) if starts and all(starts) else None
    task = tasks.get(release["task_id"])
    source = _accepted_source(release, attempts)
    accepted_commit = source.get("accepted_commit") or release.get("accepted_commit")
    gate_exclude, gate_full, gate = _gate_span_sets(
        release["task_id"], attempts, checkpoints, accepted_commit
    )
    post = []
    missing_post = 0
    for run in attempts:
        interval = _interval(run.get("finished_at"), run.get("completed_at") or run.get("verdict_at"))
        if interval:
            post.append(interval)
        else:
            missing_post += 1
    retained_verify = _saved_verify_attempts(
        source.get("accepted_timing") or release.get("accepted_timing")
    )
    command_seconds, missing_commands, verify, missing_verify = _verify_cells(
        attempts, gate_exclude, retained=retained_verify
    )
    profile = release.get("verify_profile") or "unknown"
    return {
        "task_id": release["task_id"], "released_at": release["completed_at"],
        "accepted_commit": release.get("accepted_commit"),
        "accepted_timing": _reported_stages(
            release,
            attempts,
            len(attempts),
            checkpoints,
            root=root,
            policy=policy,
            member_runs=member_runs,
        ),
        "size": task.size if task else "unknown", "verify_profile": profile,
        "attempts": len(attempts), "reworks": sum(r.get("verdict") == "rework" for r in attempts),
        "preexisting_attempts": sum(stamp is not None and stamp < origin for stamp in starts),
        "full_cycle_calendar_seconds": (end - start).total_seconds() if start is not None else None,
        "engagement_cycle_calendar_seconds": (end - max(start, origin)).total_seconds() if start is not None else None,
        "post_worker_calendar_union_seconds": _union(post) if post else None,
        "post_worker_unmeasured_attempts": missing_post,
        "verify_recorded_command_seconds": round(command_seconds, 3) if not missing_commands else None,
        "verify_calendar_union_seconds": _union(verify) if verify else None,
        "verify_partial": bool(missing_verify or missing_commands),
        "_post": post, "_verify": verify, "_cycle": [(start, end)] if start is not None else [],
        "_gate": gate, "_gate_full": gate_full,
    }


def _release_rows(
    saved: dict,
    state: dict,
    tasks: list,
    as_of: dt.datetime,
    *,
    root: Path | None = None,
    policy: dict | None = None,
) -> list[dict]:
    origin = _delivery_timestamp(saved["started_at"])
    known = {task.id: task for task in tasks}
    rows = {}
    runs = _timing_runs(state)
    checkpoints = [
        item
        for item in (state.get("wave_checkpoints") or {}).values()
        if isinstance(item, dict)
    ]
    by_task = {}
    for run in runs:
        by_task.setdefault(run.get("task_id"), []).append(run)
    for task_id, raw in saved.get("releases", {}).items():
        row = dict(raw)
        for key in _INTERVAL_ROW_KEYS:
            row[key] = [pair for a, b in row.get(key, []) if (pair := _interval(a, b)) is not None]
        end = _delivery_timestamp(row["released_at"])
        attempts = _attempts_with_saved(
            row, _attempts_at_release(task_id, by_task.get(task_id, []), end)
        )
        expected_attempts = int(row.get("attempts") or 0)
        reconstructible = all(
            not attempt.get("_saved_timing") or _attempt_has_verify_evidence(attempt)
            for attempt in attempts
        )
        if (
            expected_attempts
            and len(attempts) == expected_attempts
            and reconstructible
        ):
            # Every released attempt is still available, so the task-scoped
            # verify evidence can be re-derived consistently — healing rows
            # saved before a late gate link existed. Partial membership keeps
            # the checkpointed spans: they are the retained evidence of
            # attempts that can no longer be re-derived.
            exclude, _gate_full, _gate = _gate_span_sets(
                task_id, attempts, checkpoints, row.get("accepted_commit")
            )
            command_seconds, missing_commands, verify, gaps = _verify_cells(
                attempts, exclude
            )
            row["_verify"] = verify
            row["verify_recorded_command_seconds"] = (
                round(command_seconds, 3) if not missing_commands else None
            )
            row["verify_calendar_union_seconds"] = _union(verify) if verify else None
            row["verify_partial"] = bool(gaps or missing_commands)
        row["accepted_timing"] = _reported_stages(
            row,
            attempts,
            row["attempts"],
            checkpoints,
            root=root,
            policy=policy,
            member_runs=runs,
        )
        rows[task_id] = row
    for release in released_task_runs(runs):
        task_id = release["task_id"]
        if task_id not in rows and task_id not in saved["baseline_released_ids"] and task_id not in saved.get("baseline_undated_approved_ids", []) and origin <= _delivery_timestamp(release["completed_at"]) <= as_of:
            rows[task_id] = _task_row(
                release,
                by_task[task_id],
                known,
                origin,
                checkpoints,
                root=root,
                policy=policy,
                member_runs=runs,
            )
    for task_id, row in rows.items():
        attempts = _attempts_with_saved(
            row, _attempts_as_of(task_id, by_task.get(task_id, []), as_of)
        )
        row["accepted_timing"] = _reported_stages(
            row,
            attempts,
            max(int(row.get("attempts", 0)), len(attempts)),
            checkpoints,
            root=root,
            policy=policy,
            member_runs=runs,
            publication_cutoff=as_of,
        )
        source = _accepted_source(row, attempts)
        if source is not row:
            row["accepted_commit"] = source["accepted_commit"]
        accepted_commit = source.get("accepted_commit") or row.get("accepted_commit")
        _exclude, gate_full, gate = _gate_span_sets(
            task_id, attempts, checkpoints, accepted_commit
        )
        if gate or gate_full or not row.get("_gate"):
            row["_gate"], row["_gate_full"] = gate, gate_full
    return sorted((row for row in rows.values() if _delivery_timestamp(row["released_at"]) <= as_of),
                  key=lambda row: (_delivery_timestamp(row["released_at"]), row["task_id"]))


def engagement_snapshot(
    saved: dict[str, Any], state: dict[str, Any], tasks: list, *,
    as_of: dt.datetime, session_id: str | None = None,
    root: Path | None = None, policy: dict | None = None,
) -> dict[str, Any]:
    """Read-only facts; first-three window ends at the third unique completion."""
    origin = _delivery_timestamp(saved.get("started_at"))
    if origin is None:
        return {"available": False, "reason": "engagement not started"}
    rows = _release_rows(saved, state, tasks, as_of, root=root, policy=policy)
    baseline_end = _delivery_timestamp(rows[2]["released_at"]) if len(rows) >= 3 else None

    def window(selected: list[dict], end: dt.datetime) -> dict:
        seconds = max(0.0, (end - origin).total_seconds())
        session = _delivery_timestamp(saved["sessions"].get(session_id))
        post = [i for row in selected for i in row["_post"]]
        verify = [i for row in selected for i in row["_verify"]]
        cycles = [i for row in selected for i in row["_cycle"]]
        gate = [i for row in selected for i in row.get("_gate", [])]
        gate_full = [i for row in selected for i in row.get("_gate_full", [])]
        gate_ids = sorted(
            {
                checkpoint_id
                for row in selected
                for checkpoint_id in (
                    (row.get("accepted_timing") or {}).get("wave_gate_timing") or {}
                ).get("checkpoint_ids", [])
            }
        )
        attempts = [r for r in _runs(state) if r.get("task_id") not in saved["baseline_released_ids"]
                    and r.get("task_id") not in saved.get("baseline_undated_approved_ids", [])
                    and (_delivery_timestamp(r.get("started_at") or r.get("created_at")) or end) <= end]
        new_attempts = [r for r in attempts if (start := _delivery_timestamp(r.get("started_at") or r.get("created_at"))) is not None and start >= origin]
        reworks = [_delivery_timestamp(r.get("verdict_at") or r.get("completed_at")) for r in attempts if r.get("verdict") == "rework"]
        waits = []
        kinds = {}
        missing = 0
        for wait in saved["waits"]:
            interval = _interval(wait.get("started_at"), wait.get("ended_at") or end.isoformat())
            if interval is None:
                missing += 1
                continue
            clipped = _clip(interval, origin, end)
            waits.extend(clipped)
            kinds.setdefault(wait["kind"], []).extend(clipped)
        return {
            "released_ids": [r["task_id"] for r in selected], "ended_at": end.isoformat(),
            "calendar_seconds": seconds,
            "tasks_per_calendar_hour": round(len(selected) * 3600 / seconds, 4) if seconds else None,
            "session_calendar_seconds": max(0.0, (end - max(session, origin)).total_seconds()) if session and session <= end else None,
            "attempts": sum(r["attempts"] for r in selected), "reworks": sum(r["reworks"] for r in selected),
            "attempt_count_scope": "full cycles of released tasks; observed_attempts also includes unresolved tasks",
            "observed_attempts": len(attempts), "new_attempts": len(new_attempts),
            "observed_reworks": sum(stamp is not None and stamp <= end for stamp in reworks),
            "reworks_with_unknown_outcome_date": sum(stamp is None for stamp in reworks),
            "attempts_with_unknown_start": sum(_delivery_timestamp(r.get("started_at") or r.get("created_at")) is None for r in attempts),
            "preexisting_attempts": sum(r["preexisting_attempts"] for r in selected),
            "full_cycle_calendar_union_seconds": _union(cycles) if cycles else None,
            "cycle_partial": any(not r["_cycle"] for r in selected),
            "cycle_in_engagement_calendar_union_seconds": _union([part for i in cycles for part in _clip(i, origin, end)]) if cycles else None,
            "cycle_in_session_calendar_union_seconds": _union([part for i in cycles for part in _clip(i, max(session, origin), end)]) if cycles and session and session <= end else None,
            "post_worker_calendar_union_seconds": _union(post) if post else None,
            "timing_scope": "full cycles of released tasks, including carry-in",
            "post_worker_in_engagement_calendar_union_seconds": _union([part for i in post for part in _clip(i, origin, end)]) if post else None,
            "post_worker_in_session_calendar_union_seconds": _union([part for i in post for part in _clip(i, max(session, origin), end)]) if post and session and session <= end else None,
            "post_worker_unmeasured_attempts": sum(r["post_worker_unmeasured_attempts"] for r in selected),
            "verify_calendar_union_seconds": _union(verify) if verify else None,
            "verify_in_engagement_calendar_union_seconds": _union([part for i in verify for part in _clip(i, origin, end)]) if verify else None,
            "verify_in_session_calendar_union_seconds": _union([part for i in verify for part in _clip(i, max(session, origin), end)]) if verify and session and session <= end else None,
            "verify_recorded_command_seconds": sum(r["verify_recorded_command_seconds"] or 0 for r in selected) if selected and all(r["verify_recorded_command_seconds"] is not None for r in selected) else None,
            "verify_partial": any(r["verify_partial"] for r in selected),
            "wave_gate_checkpoint_ids": gate_ids,
            "wave_gate_calendar_union_seconds": _union(gate) if gate else None,
            "wave_gate_full_checkpoint_calendar_union_seconds": _union(gate_full) if gate_full else None,
            "explicit_wait_calendar_union_seconds": _union(waits),
            "explicit_wait_by_kind_seconds": {kind: _union(items) for kind, items in kinds.items()},
            "waits_unmeasured": missing,
            "tasks": [{k: v for k, v in row.items() if not k.startswith("_")} for row in selected],
        }

    comparisons = []
    for key in sorted({(r["size"], r["verify_profile"]) for r in rows[3:]}):
        if "unknown" in key:
            continue
        groups = [[r["full_cycle_calendar_seconds"] for r in group if (r["size"], r["verify_profile"]) == key and r["full_cycle_calendar_seconds"] is not None] for group in (rows[:3], rows[3:])]
        if all(groups):
            comparisons.append({"size": key[0], "verify_profile": key[1],
                                "baseline_tasks": len(groups[0]), "subsequent_tasks": len(groups[1]),
                                "baseline_median_cycle_calendar_seconds": statistics.median(groups[0]),
                                "subsequent_median_cycle_calendar_seconds": statistics.median(groups[1])})
    return {
        "available": True, "started_at": saved["started_at"], "timezone": saved["timezone"],
        "initial_head": saved["initial_head"], "baseline_released_ids": saved["baseline_released_ids"],
        "baseline_undated_approved_ids": saved.get("baseline_undated_approved_ids", []),
        "carry_in_run_ids": saved["carry_in_run_ids"],
        "first_three_report_due": baseline_end is not None and not saved["first_three_reported_at"],
        "first_three_reported_at": saved["first_three_reported_at"],
        "baseline": window(rows[:3], baseline_end) if baseline_end else None,
        "observations": window(rows, as_of), "comparisons": comparisons,
        "delivery_health": delivery_health(state, tasks, as_of=as_of),
        "basis": "calendar, not active work; waits only when explicitly recorded; unrecorded activity and waits unknown; command seconds sum invocations, calendar intervals union overlaps",
    }


def engagement_command(
    root: Path, args: Any, tasks: list, *, defer_notification: bool = False,
) -> dict:
    """Mutations are explicit and locked; reporting never pauses delivery."""
    stamp = dt.datetime.now().astimezone()
    state = load_state(root)
    if args.action == "start":
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, timeout=10, check=False)
        if head.returncode:
            die("engagement start requires a readable initial HEAD")
        start_engagement(root, state, head=head.stdout.strip(), session_id=args.session_id, as_of=stamp, new=args.new)
    policy = None
    if args.action in {"wait", "report"}:
        # Read the selected policy once so the report can evaluate the
        # closure-descendant proof; a project without a policy file keeps
        # the legacy "repository context unavailable" evidence.
        selected = getattr(args, "policy", None) or str(
            read_config(root).get("default_policy", "default")
        )
        if (app_path(root) / "policies" / f"{selected}.toml").exists():
            policy = read_policy(root, getattr(args, "policy", None))
    with _state_lock(root):
        saved = read_json(engagement_path(root), {})
        result = _measure(root, saved, state, args, tasks, policy, stamp, defer_notification)
        if args.action in {"report", "wait"}:
            _write_json_atomic(engagement_path(root), saved)
        return result


def _measure(root, saved, state, args, tasks, policy, stamp, defer_notification) -> dict:
    if args.action in {"wait", "report"} and not saved:
        die("start an engagement first")
    if args.action == "wait":
        dates = [args.started_at, args.ended_at or stamp.isoformat()]
        if not _interval(*dates) or any(dt.datetime.fromisoformat(value.replace("Z", "+00:00")).tzinfo is None for value in dates):
            die("wait needs ordered timezone-aware dates")
        wait = {"kind": args.kind, "started_at": args.started_at, "ended_at": args.ended_at}
        saved["waits"] = [w for w in saved["waits"] if (w["kind"], w["started_at"]) != (args.kind, args.started_at)]
        saved["waits"].append(wait)
    result = engagement_snapshot(saved, state, tasks, as_of=stamp, session_id=getattr(args, "session_id", None), root=root, policy=policy)
    if args.action == "report" and result["first_three_report_due"] and not defer_notification:
        saved["first_three_reported_at"] = stamp.isoformat()
    if args.action == "report":
        observed = _release_rows(saved, state, tasks, stamp, root=root, policy=policy)
        saved["releases"] = {}
        for row in observed:
            stored = dict(row)
            for key in _INTERVAL_ROW_KEYS:
                stored[key] = [[a.isoformat(), b.isoformat()] for a, b in row[key]]
            saved["releases"][row["task_id"]] = stored
    return result


def _emit_engagement_report(root: Path, result: dict, emit: Callable[[dict], None]) -> None:
    if not result["first_three_report_due"]:
        emit(result)
        return
    # Housekeeping runs between collection and emission. Recheck the marker in
    # case another reporter emitted the notification or a new engagement began.
    path = engagement_path(root)
    with _state_lock(root):
        saved = read_json(path, {})
        same_engagement = saved.get("started_at") == result["started_at"]
        reported_at = saved.get("first_three_reported_at") if same_engagement else None
        if not same_engagement or reported_at:
            emit({**result, "first_three_report_due": False, "first_three_reported_at": reported_at})
            return
        emit(result)
        saved["first_three_reported_at"] = dt.datetime.now().astimezone().isoformat()
        _write_json_atomic(path, saved)
