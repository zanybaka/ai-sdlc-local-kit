"""Public Git delivery on the verified v2 coordinator."""

from __future__ import annotations

import copy
import json
import re
import subprocess
import time
from contextlib import nullcontext

from ai_task import runtime_state
from ai_task._shared import die, pid_alive
from ai_task.delivery_timing import checkpoint_for_run
from ai_task.project_mode import LifecycleError
from ai_task.state import load_state, requested_root
from ai_task.verify import configured_verify_receipt
from ai_task.workspace_worker_checks import check_candidate_identity


def dispatch(project, args) -> None:
    from ai_task import cli

    # Some parsers use "command" for a remainder (notably release and worker-check).
    # Resolve handlers by identity, never authorize a process by a positional string.
    readers = {cli.dor_cmd, cli.backlog_order_cmd, cli.parallel_plan_cmd, cli.executor_cmd,
               cli.verify_receipt_cmd, cli.scenario_check_cmd, cli.index_preflight_cmd}
    files = {cli.note, cli.packet_refresh, cli.cooldown_cmd, cli.pin_cmd, cli.review_session_cmd,
             cli.delivery_event_cmd, cli.worker_event_cmd, cli.decision_log_cmd, cli.decision_result_cmd,
             cli.decision_check_overrides_cmd, cli.decision_reflect_cmd, cli.decision_ingest_cmd,
             cli.decision_analytics_cmd, cli.retro_cmd, cli.usage_cmd}
    processes = {cli.plan, cli.run, cli.wait_runs, cli.watch_run, cli.worker_done_cmd, cli.status,
                 cli.review, cli.verify_cmd, cli.verdict_cmd, cli.complete, cli.wave_checkpoint_cmd,
                 cli.release_cmd, cli.worker_check_cmd, cli.pause_run, cli.stop_run, cli.resume_run, cli.session_resume_cmd,
                 cli.supersede_run, cli.quota_cmd, cli.quota_probe_cmd, cli.report_cmd,
                 cli.policy_cmd}
    if (project.mode != "v2" or project.profiled or not project.worktrees or not project.common
            or requested_root(args.repo) != project.root):
        die("command disabled for v2 outside the primary Git project with worktrees")
    if args.func is cli.self_test_cmd:
        # The supervision fixture only writes to its own private temporary directory.
        cli.self_test_supervision()
        with runtime_state.workflow(project):
            cli._self_test_project(args)
        return
    workspace = args.func is cli.worker_check_cmd and args.workspace_receipt
    # Plain plan enters publication itself after validating the backlog.
    # Bulk can execute quota commands and needs the full worker guard.
    diagnostic = (args.func is cli.status
                  or (args.func is cli.wave_checkpoint_cmd and args.wave_action == "status")
                  or (args.func is cli.quota_cmd and (
                      args.quota_action in ("status", "stats", "doctor", "setup-statusline")
                      or (args.quota_action == "calibrate" and not args.apply)))
                  or (args.func is cli.policy_cmd and (
                      args.action in ("path", "show", "backends") or (args.action == "sync" and args.dry_run))))
    if (workspace or diagnostic or args.func in readers or (args.func is cli.plan and not args.bulk)
            or (args.func is cli.decision_analytics_cmd and args.format in ("text", "json"))):
        kind = None
    elif args.func in files or (args.func is cli.release_cmd and args.release_action == "local-only"):
        kind = "publish"
    elif args.func in processes:
        kind = "worker"
    else:
        die("legacy command disabled for v2, use lifecycle status or housekeeping --phase wave --json")
    if args.func is cli.status:
        # Even text status and per-attempt views must not wake a provider.
        args.no_provider_probes = True
    if getattr(args, "retire_attempt", False):
        die("retain this attempt for review, v2 does not retire a worktree during a verdict")
    if getattr(args, "seed_from", None):
        die("retained candidate needs a verified source before reuse in v2")
    with runtime_state.workflow(project, workspace_reader=workspace):
        if (args.func is cli.supersede_run and (args.reason or "").strip() and args.by is None
                and args.manual_issuance is None and args.retain_failed_revision is None):
            # An interrupted append blocks ordinary producers until its evidence is checked.
            from ai_task import issuance
            from ai_task.resource_journal import Journal

            with runtime_state.maintenance(project):
                store = Journal(project.root)
                if store.project != project:
                    raise LifecycleError("stale worker project")
                try:
                    issuance.reconcile_worker_intent(store, args.run_id)
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                    raise LifecycleError("cannot verify interrupted issuance, retain the checkout") from exc
        with runtime_state.producer(kind) if kind else nullcontext() as writer:
            args.func(args)
        if args.func is cli.complete:
            _window(project, args.run_id, writer)


def require_finished(run: dict, revision: str | None = None) -> None:
    """Only a successful worker or an already accepted sibling can pass the gate."""
    accepted = (revision and run.get("status") == "done" and run.get("verdict") == "approve"
                and run.get("accepted_revision") == revision)
    if (run.get("worker_ownership_pending") or (run.get("status") != "needs_review" and not accepted)
            or run.get("exit_code") != 0 or pid_alive(run.get("pid"))):
        die(f"worker has not finished successfully: {run.get('id')}")


def reviewed_candidate(root, state: dict, run_id: str) -> str:
    """Bind the final review to the revision containing each verified worker commit."""
    checkpoint = checkpoint_for_run(state, run_id)
    if checkpoint:
        if not checkpoint["verdict_ready"]:
            die("wave needs passing review and full checks on the same candidate")
        revision = checkpoint["revision"]
        members = checkpoint["member_run_ids"]
    else:
        members = [run_id]
        receipt = configured_verify_receipt(root, run_id)
        revision = receipt.get("revision")
        sessions = state["runs"][run_id].get("review_sessions", {})
        if not revision or not any(item.get("status") == "finished" and item.get("revision") == revision
                                   for item in sessions.values()):
            die("v2 approval needs a verified revision and an independent review-session on it")
    if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", revision or ""):
        die("v2 approval needs a full commit id")
    for member in members:
        run = state["runs"].get(member, {})
        require_finished(run, revision)
        receipt = configured_verify_receipt(root, member)
        if (not run.get("transition_id") or receipt.get("status") != "passed"
                or receipt.get("task_id") != run.get("task_id")):
            die(f"missing current configured Verify for {member}")
        result = subprocess.run(
            ["git", "--no-replace-objects", "merge-base", "--is-ancestor", receipt["revision"], revision],
            cwd=root, capture_output=True, timeout=10, check=False,
        )
        if result.returncode:
            die(f"reviewed candidate does not include verified attempt {member}")
    return revision


def approval_snapshot(state: dict, run_id: str) -> tuple:
    """Compare the same checkpoint and its evidence under the final state lock."""
    checkpoint = checkpoint_for_run(state, run_id)
    members = checkpoint["member_run_ids"] if checkpoint else [run_id]
    keys = ("transition_id", "revision", "worker_ownership_pending", "status", "exit_code", "pid", "verdict", "verdict_at", "verify_status",
            "verify_checkout_receipt", "review_sessions", "approved_revision", "accepted_revision")
    attempts = [{key: state["runs"].get(member, {}).get(key) for key in keys} for member in members]
    return copy.deepcopy((checkpoint, attempts))


def accept(root, state: dict, run_id: str, supplied: str | None) -> str:
    run = state["runs"][run_id]
    checkpoint = checkpoint_for_run(state, run_id)
    if (run.get("verdict") != "approve" or (checkpoint and checkpoint.get("verdict") != "approve")):
        die("v2 completion requires an approved verdict")
    revision = reviewed_candidate(root, state, run_id)
    if not checkpoint and run.get("approved_revision") != revision:
        die("reviewed candidate changed after approval")
    head = check_candidate_identity(root, {}, exact_worktree=True, bounded=True)
    if head["candidate_sha"] != revision or (supplied and supplied != revision):
        die("integrate the reviewed candidate before complete, or review the new revision")
    return revision


def _window(project, run_id: str, writer=None) -> None:
    """The last accepted member opens the normal, bounded between-wave window."""
    from ai_task import v2_housekeeping
    from ai_task.resource_journal import Journal

    try:
        state = load_state(project.root)
        checkpoint = checkpoint_for_run(state, run_id)
        members = checkpoint["member_run_ids"] if checkpoint else [run_id]
        waiting = any(not state["runs"][rid].get("accepted_revision") for rid in members)
        if waiting or any(run.get("status") in {"running", "paused", "waiting_quota", "fixing"}
                          for run in state["runs"].values()):
            result = dict(v2_housekeeping.deferred("terminal"), phase="wave", deferred=True,
                          reason="awaiting wave completion or an active worker")
        else:
            store = Journal(project.root, indexed=True, timeout=0)
            if store.project != project:
                print("Housekeeping: " + json.dumps({"close_status": "cleanup_health_blocker",
                                                    "reason": "project changed before maintenance"}))
                return
            result = v2_housekeeping.close(store, phase="wave", deadline=time.monotonic() + 16,
                                           max_entries=30000, max_runs=30000, whole_wave=True, completing=writer)
    except (OSError, ValueError, LifecycleError, KeyError) as exc:
        result = {"close_status": "cleanup_health_blocker", "changed": False, "reason": str(exc)}
    from ai_task import external_results

    deferred = result.get("deferred")
    external_results.boundary(project, result, "terminal" if deferred else "wave", automatic=not deferred)
    print("Housekeeping: " + json.dumps(result, ensure_ascii=False))
