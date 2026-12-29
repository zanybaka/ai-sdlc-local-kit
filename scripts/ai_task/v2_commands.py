"""Public v2 maintenance entry points. Never fall back after selecting v2."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path

from ai_task import engagement, issuance, project_mode, state_index, writer_barrier
from ai_task.backlog import (
    archived_done_ids,
    dor_gaps_for_root,
    enforce_dor_gaps,
    parse_backlog,
    risk_gates,
)
from ai_task.decisions import delivery_health
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.maintenance_budget import maintenance_budget
from ai_task.project_mode import LifecycleError, _private, present
from ai_task.resource_journal import Journal, canonical_json
from ai_task.state import _write_json_atomic
from ai_task.tree_archive import git
from ai_task.worktree_lock import worktree_maintenance_lock


def _emit(payload: dict) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)


def _identity(project) -> dict:
    return {"mode": project.mode, "project": project.project_id,
            "epoch": project.epoch, "generation": project.generation}


def _backlog_reader():
    # Read before taking writer locks. Reuse identical bytes across the
    # readiness and dependency checks and bound the whole preview.
    remaining = 32 * 1024 * 1024
    cache = {}

    def lines(path):
        nonlocal remaining
        if path not in cache:
            if len(cache) >= 10000:
                raise LifecycleError("v2 backlog exceeds preview file limit")
            data = issuance._input(path, min(remaining, 4 * 1024 * 1024))
            remaining -= len(data)
            cache[path] = data.decode("utf-8").splitlines()
        return cache[path]

    return lines


def _preview_backlog(root, args):
    lines = _backlog_reader()
    tasks = parse_backlog(root, read_lines=lines)
    if args.command == "status":
        return tasks, set()
    if args.strict:
        enforce_dor_gaps(dor_gaps_for_root(root, open_only=True, read_lines=lines))
    return tasks, archived_done_ids(root, read_lines=lines)


def _plan_preview(root, args, state, barrier, tasks, archived, *, retained_git=False, admissible):
    from ai_task.scheduling import (
        blocked_by_dependencies,
        eligible_tasks,
        owner_only_open_tasks,
        resolve_wave_batch_size,
        wave_active,
        wave_capacity,
    )

    if (args.bulk or args.no_bulk_check or args.backend != "auto"
            or (args.batch is not None and args.batch < 1)):
        raise LifecycleError("v2 plan supports preview only, use a positive batch and no dispatch options")
    if barrier.get("pending_branch_plan"):
        raise LifecycleError("interrupted branch retirement, inspect lifecycle retire-branches --plan")
    if barrier.get("pending_archive_plan"):
        raise LifecycleError("interrupted archive retirement, inspect lifecycle retire-archives --plan")
    if barrier["phase"] != "open" or (barrier["active"] and not retained_git):
        raise LifecycleError("writer barrier blocks planning, inspect lifecycle status")
    name = issuance.read_issue_config(root).get("default_policy", "default")
    policy, _ = issuance.read_issue_policy(root, name, detect_stacks=False)
    # A prepared checkout already belongs to its producer. An accepted run
    # alone cannot mark a dependency done in the backlog.
    assigned = {r["task_id"] for r in state["runs"].values() if r["status"] == "prepared" or (r["status"] == "done" and not r.get("accepted_revision"))}
    eligible = [t for t in eligible_tasks(tasks, state, policy, autonomous=True, extra_done_ids=archived)
                if t.id not in assigned and t.id in admissible]
    size, reasoning = resolve_wave_batch_size(explicit_batch=args.batch, auto_batch=args.auto_batch,
                                              policy=policy, eligible_count=len(eligible))
    capacity = wave_capacity(root, policy, size, active=wave_active(state))
    size = capacity["allowed"]
    if capacity["status"] in ("blocked", "reduced"):
        reasoning = f"storage_{capacity['status']}"
    return {
        "wave_capacity": capacity,
        "preview_only": True, "batch_size": size, "batch_reasoning": reasoning, "eligible_count": len(eligible),
        "batch": [{"id": t.id, "title": t.title, "priority": t.priority, "size": t.size,
                   "review_gates": risk_gates(t, policy)} for t in eligible[:size]],
        "blocked_by_deps": blocked_by_dependencies(tasks, state, extra_done_ids=archived),
        "owner_only_task_ids": [t.id for t in owner_only_open_tasks(tasks)],
    }


def _status_preview(tasks, args, state):
    if args.task is not None or args.current_attempt or args.require_report:
        raise LifecycleError("v2 status does not support routing, attempt or report options")
    backlog = {name: [t.id for t in tasks if t.status == mark]
               for name, mark in (("open", " "), ("deferred", "~"), ("done", "x"))}
    runs = []
    for record in state["runs"].values():
        # project_view has already joined the verified manual decision to the issuance.
        item = {k: record[k] for k in ("id", "task_id", "status", "verdict", "completed_at") if k in record}
        if record.get("backend"):
            item.update({k: record[k] for k in (
                "backend", "worktree_path", "worktree_branch", "run_dir", "stdout", "stderr", "final_message",
                "verify_status", "verify_report", "accepted_revision", "pid",
                "requested_model", "requested_effort", "requested_from", "requested_effort_from",
                "model", "effort", "model_source", "model_mismatch",
            ) if k in record})
            if record.get("in_session"):
                from ai_task.runs import worker_activity_view

                item.update(worker_activity_view(record))
                if record.get("worker_ownership_pending"):
                    item["signals"] = ["late_worker_activity"]
        runs.append(item)
    return {
        "provider_probes": False, "runs": runs, "delivery_health": delivery_health(state, tasks),
        "backlog": {"counts": {name: len(ids) for name, ids in backlog.items()},
                    **{name + "_ids": ids for name, ids in backlog.items()}},
    }


def preview(project, args) -> None:
    """Project a verified journal snapshot. Do not issue packets, probe providers or reconcile state."""
    # A supervised trial can preview its own initial plan. It cannot enter
    # ordinary delivery or use an active project's relaxed read of held writers.
    trial_plan = (project.profiled and project.mode == "v2" and project.generation == 1
                  and project.epoch == 1 and args.command == "plan")
    if trial_plan:
        from ai_task.profile_commands import check_profile

        check_profile(project.root, project.project_id)
    if ((not trial_plan and not project_mode.working_v2(project)) or args.command not in ("plan", "status")
            or not getattr(args, "json", False) or args.policy is not None):
        raise LifecycleError("working v2 projects support plan --json and status --json with the active policy")
    root = project.root
    try:
        from ai_task import inplace_access

        tasks, archived = _preview_backlog(root, args)
        with worktree_maintenance_lock(root, read_only=True, create=False), ExitStack() as locks:
            legacy = inplace_access.inspect(project, planning=True)
            if args.command == "plan":
                # Git evidence must be read outside the state lock.
                admissible = {t.id for t in inplace_access.available(tasks, legacy, project)}
            locks.enter_context(issuance.state_lock_v2(project, indexed=True))
            store = Journal(root, indexed=True, timeout=0)
            if store.project != project:
                raise LifecycleError("stale project binding")
            from ai_task import runtime_state

            protected = state_index.check(store, allow_protected=not trial_plan)
            state = issuance.read_state_v2(project)
            issuance.check_state_anchor(store, state)
            runtime = state.get("lifecycle_runtime")
            has_acceptance = bool(state.get("lifecycle_acceptances"))
            state = runtime_state.project_view(state)
            if protected and not (runtime and set(protected) <= {"leases", "review_queue", "runtime_writers"}):
                raise LifecycleError("protected state prevents preview")
            barrier = writer_barrier.barrier_status(store)
            if args.command == "plan":
                retained_git = False
                if barrier["active"] and not project.profiled:
                    # A retained Git checkout prevents release. The preview only
                    # reads the backlog and state and cannot authorize a writer.
                    with store._transaction(write=False) as db:
                        retained_git = db.execute(
                            "SELECT count(*) FROM writer_sessions WHERE phase NOT IN ('closed','stopped') "
                            "AND (kind='worker' OR (kind='git' AND ?)) AND phase='unknown' AND epoch=?",
                            (bool(has_acceptance or runtime), project.epoch),
                        ).fetchone()[0] == barrier["active"]
                        if not retained_git and legacy and not protected:
                            from ai_task.interrupted_writers import candidates

                            candidates(db, project, state, allow_git=bool(has_acceptance or runtime))
                            retained_git = True
                result = _plan_preview(root, args, state, barrier, tasks, archived, retained_git=retained_git,
                                       admissible=admissible)
                if retained_git:
                    result["maintenance_hold"] = "Writer exit unconfirmed, retain original worktrees"
            else:
                result = _status_preview(tasks, args, state)
                if barrier["active"] and project.generation == 1 and not project.profiled:
                    with store._transaction(write=False) as db:
                        worker = writer_barrier.open_worker(db, project)
                    if worker:
                        result["open_worker_session"] = worker.session_id
            if legacy:
                result["legacy_history"] = inplace_access.public(legacy)
            state_index.check(store, allow_protected=not trial_plan)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise LifecycleError("cannot read v2 project snapshot") from exc
    _emit(dict(_identity(project), read_only=True, writer_barrier=barrier, **result))


_EXTERNAL_COMMANDS = ("reconcile-link", "reconcile-worktrees", "retire-worktrees-backup", "finalize-worktrees")


def _command(store: Journal, args, deadline: float, *, retained_only=False) -> None:
    project = store.project
    if args.command == "lifecycle" and args.action == "status":
        from ai_task import inplace_access

        # A coordinator can inspect an isolated trial before activation.
        # Only the public status path has a confirmed transition to report.
        legacy = None
        if project_mode._transition_access.get() is None:
            legacy = inplace_access.inspect(project, deadline=deadline, planning=True)
        with issuance.state_lock_v2(project, indexed=True):
            protected = state_index.check(store, allow_protected=project.generation == 2)
            status = dict(_identity(project), writer_barrier=writer_barrier.barrier_status(store))
            if legacy:
                status["legacy_history"] = inplace_access.public(legacy)
            if protected:
                status["protected"] = protected
        _emit(status)
        return

    if args.command == "lifecycle" and args.action == "reconcile-history":
        from ai_task.history_reconciliation import reconcile

        _emit(reconcile(store, args, deadline))
        return

    if args.command == "lifecycle" and args.action in _EXTERNAL_COMMANDS:
        if args.action == "reconcile-link":
            from ai_task.retained_link import reconcile
        else:
            from ai_task.external_worktrees import reconcile

        _emit(reconcile(store, args, deadline))
        return

    if args.command == "lifecycle" and args.action == "finalize-writers":
        from ai_task.writer_history import finalize

        _emit(finalize(store, args, deadline))
        return

    if args.command == "lifecycle" and args.action == "reconcile-writers":
        from ai_task.interrupted_writers import reconcile

        _emit(reconcile(store, args, deadline))
        return

    if args.command == "lifecycle" and args.action == "reconcile-worker":
        _emit(writer_barrier.reconcile_worker(project, args.session, deadline))
        return

    if args.command == "lifecycle" and args.action in ("host-candidate", "host-accept"):
        from ai_task.host_delivery import handoff

        _emit(handoff(project, args, deadline=deadline))
        return

    from ai_task import v2_housekeeping

    if args.command == "lifecycle":
        if args.action != "retry" or not re.fullmatch("[0-9a-f]{32}", args.resource):
            raise LifecycleError("retry needs one exact v2 resource id")
        _emit(v2_housekeeping.retry(store, args.resource, deadline=deadline))
        return
    root = project.root
    name = issuance.read_issue_config(root).get("default_policy", "default")
    if getattr(args, "policy", None) not in (None, name):
        raise LifecycleError("v2 maintenance requires the active policy")
    if args.command == "engagement":
        _engagement(store, args, deadline, name)
        return
    audit = args.command == "storage"
    if not audit and args.phase is None:
        raise LifecycleError("planned maintenance requires an explicit --phase")
    review = getattr(args, "history_review", None)
    if review is not None:
        if (audit or args.phase != "close" or project.profiled or project.generation != 2 or not args.json
                or not re.fullmatch("plan|[0-9a-f]{64}", review)):
            raise LifecycleError("--history-review needs an ordinary in-place v2 close --json and plan or SHA256")
        from ai_task import migration, wave_retirement

        if not wave_retirement.enabled(project) or migration._active_record(project).get("work") != "in-place":
            raise LifecycleError("history review requires guaranteed downtime after in-place migration")
    limit = 2000000 if review else 250000
    entries = args.max_entries if args.max_entries is not None else (500000 if review else 30000)
    runs = 3 if getattr(args, "max_runs", None) is None else args.max_runs
    if not (1 if audit else 2) <= entries <= limit or not 1 <= runs <= 100:
        raise LifecycleError("maintenance bounds exceeded")
    wave = not audit and args.phase == "wave" and not project.profiled
    payload = getattr(args, "max_bytes", None)
    if review:
        if payload is None:
            payload = 16 * 1024**3
        if type(payload) is not int or not 1 <= payload <= 16 * 1024**3:
            raise LifecycleError("invalid history review byte budget")
    elif payload is not None and (audit or args.phase != "close" or project.profiled
                                or type(payload) is not int or not 1 <= payload <= 4 * 1024**3):
        raise LifecycleError("--max-bytes requires an ordinary v2 close and a budget of 1..4294967296 bytes")
    result = v2_housekeeping.close(store, deadline=deadline, max_entries=entries,
                                   **({"retained_only": True} if retained_only else {}),
                                   **({"history_review": review} if review else {}),
                                   **({"max_bytes": payload} if payload is not None else {}),
                                   max_runs=entries if wave and args.max_runs is None else runs,
                                   phase="wave" if audit else args.phase, read_only=audit,
                                   whole_wave=wave and args.max_seconds is None and args.max_entries is None)
    if audit:
        result["read_only"] = True
    if not review and not retained_only:
        from ai_task import external_results

        external_results.boundary(project, result, "audit" if audit else args.phase,
                                  automatic=wave and all(limit is None for limit in
                                      (args.max_seconds, args.max_entries, args.max_runs)),
                                  deadline=deadline if args.max_seconds is not None else None,
                                  entries=args.max_entries, size=payload)
    _emit(result)


def dispatch(root: Path, args) -> bool:
    """Return False only for a verified legacy command with a legacy handler."""
    started = time.monotonic()
    seconds = getattr(args, "max_seconds", None)
    review = getattr(args, "history_review", None) is not None
    if seconds is None:
        seconds = 180 if review else 16
    try:
        # Keep the pre-existing non-strict legacy lifecycle diagnostics.
        if args.command == "lifecycle":
            project = project_mode.resolve_project(root, check_state=False)
            if project.mode == "legacy":
                if args.action != "status":
                    raise LifecycleError(f"{args.action} requires a v2 project")
                _emit(_identity(project_mode.resolve_project(root)))
                return True
        if review and (not math.isfinite(seconds) or not 0 < seconds <= 180):
            raise LifecycleError("history review needs a finite duration in (0, 180]")
        extended = not review and args.command == "housekeeping" and args.phase == "close" and seconds > 30
        limit = 180 if extended else 30
        if not review and (not math.isfinite(seconds) or not 0 < seconds <= limit):
            raise LifecycleError(f"maintenance needs a finite duration in (0, {limit}]")
        if args.command == "lifecycle" and args.action == "finalize-writers":
            seconds = 180  # One full inventory of already released resources.
        if args.command == "lifecycle" and args.action in ("retire-archives", "retire-branches"):
            from ai_task.archive_retirement import command

            _emit(command(root, args, started))
            return True
        if args.command == "lifecycle" and args.action in _EXTERNAL_COMMANDS:
            seconds = 3600  # Independent trial of up to 50 archives. No file removal.
        if args.command == "lifecycle" and args.action == "preserve-rework":
            from ai_task.v2_housekeeping import preserve_rework

            _emit(preserve_rework(root, args, started))
            return True
        deadline = started + seconds
        with maintenance_budget(deadline=deadline, max_git_calls=512):
            project = project_mode.resolve_indexed_project(root)
            if extended:
                from ai_task import wave_retirement

                if project.generation != 1 or not wave_retirement.enabled(project):
                    raise LifecycleError("extended close requires ordinary v2 worktrees and guaranteed downtime")
            if project.mode == "legacy":
                if args.command == "lifecycle":
                    raise LifecycleError("project mode changed")
                return False
            store = Journal(root, indexed=True, timeout=0)
            if store.project != project:
                raise LifecycleError("stale project binding")
            if (args.command != "housekeeping" or args.phase != "wave" or project.profiled
                    or args.max_seconds is not None or args.max_entries is not None):
                _command(store, args, deadline, retained_only=extended)
                return True
        # Ordinary wave cleanup meters its inventory and each sealed operation
        # separately. An explicit --max-seconds still bounds their total.
        _command(store, args, deadline)
        return True
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise LifecycleError(f"maintenance refused: {exc}") from exc


def _saved(path: Path) -> dict:
    if not present(path):
        return {}
    raw = read_local_regular_file(path, 4 * 1024 * 1024, expected=_private(path))
    data = decode_evidence(raw, max_entries=100000)
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1 or not data.get("started_at"):
        raise LifecycleError("unknown engagement format")
    return data


def _save(store: Journal, path: Path, saved: dict, previous: bytes) -> None:
    def guard():
        writer_barrier.require_writers_open(store)
        state_index.check(store)
        if canonical_json(_saved(path)) != previous:
            raise LifecycleError("engagement changed")

    if len(json.dumps(saved, ensure_ascii=False, indent=2).encode()) >= 4 * 1024 * 1024:
        raise LifecycleError("engagement exceeds readback limit")
    _write_json_atomic(path, saved, before_replace=guard)


def _engagement(store: Journal, args, deadline: float, name: str) -> None:
    """Analytics reads the full history once. Maintenance itself never uses that projection."""
    from ai_task.v2_housekeeping import deferred

    project = store.project
    root = project.root
    stamp = dt.datetime.now().astimezone()
    path = engagement.engagement_path(root)
    tasks = parse_backlog(root)
    status = args.action == "status"
    with worktree_maintenance_lock(root, read_only=True):
        if args.action == "start":
            head = git(root, "rev-parse", "--verify", "HEAD", deadline=deadline).decode().strip()
        policy, _ = issuance.read_issue_policy(root, name, detect_stacks=False)
        with issuance.state_lock_v2(project, indexed=True):
            state_index.check(store)
            state = issuance.read_state_v2(project)
            issuance.check_state_anchor(store, state)
            if "lifecycle_runtime" in state:
                from ai_task import runtime_state

                state = runtime_state.project_view(state)
            for run_id, decision in state.get("lifecycle_acceptances", {}).items():
                state["runs"][run_id].update({k: decision[k] for k in ("status", "verdict", "completed_at")})
            saved = _saved(path)
            previous = canonical_json(saved)
            if args.action == "start":
                saved = engagement._started(saved, state, head, args.session_id, stamp, args.new)
            result = engagement._measure(root, saved, state, args, tasks, policy, stamp, True)
            if not status:
                _save(store, path, saved, previous)
    if args.action in {"start", "report"}:
        # A report can follow a single task while other writers are still active.
        result["housekeeping"] = deferred("adoption" if args.action == "start" else "terminal")
    if args.action == "report" and result["first_three_report_due"]:
        with worktree_maintenance_lock(root, read_only=True), issuance.state_lock_v2(project, indexed=True):
            latest = _saved(path)
            if latest.get("started_at") != result["started_at"] or latest.get("first_three_reported_at"):
                result.update(first_three_report_due=False, first_three_reported_at=latest.get("first_three_reported_at"))
            else:
                writer_barrier.require_writers_open(store)
                state_index.check(store)
                _emit(result)
                previous = canonical_json(latest)
                latest["first_three_reported_at"] = dt.datetime.now().astimezone().isoformat()
                _save(store, path, latest, previous)
                return
    _emit(result)
