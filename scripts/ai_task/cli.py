"""Command shells and argparse wiring for the ai-task CLI.

The closing step of the split of the old entrypoint: every `ai-task <command>` shell,
`build_parser` and `main` live here, and `scripts/ai-task.py` is a thin shim
that bootstraps sys.path and calls `main`. Domain logic lives in the sibling
modules; this file is dispatch, argument handling, and printing.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import IO, Any

# The ai-sdlc-local-kit checkout that hosts this package: scripts/ai_task/ -> parents[2].
# The entrypoint used Path(__file__).parent[.parent]; inside the package that
# is one level short.
PROFILE_ROOT = Path(__file__).resolve().parents[2]

from ai_task import backlog_store, project_mode, resource_journal
from ai_task._shared import APP_DIR, app_path, die, now, pid_alive
from ai_task.artifacts import (
    _safe_path,
    artifact_command,
    artifact_prune_keep_reasons,
    register_scope_artifacts,
)
from ai_task.backlog import (
    Task,
    archived_done_ids,
    collect_rebuild_invariant_reminders,
    dor_gaps_for_root,
    enforce_dor_gaps,
    format_rebuild_invariant_reminders,
    parse_backlog,
    print_dor_gaps,
    risk_gates,
)
from ai_task.claude_attempt import (
    CLAUDE_ATTEMPT_BINDING,
    bind_claude_process,
    prepare_claude_attempt,
)
from ai_task.claude_settings import claude_settings_canary, claude_settings_launch_block
from ai_task.codex_review import (
    codex_packet_section,
    codex_review_enabled,
    codex_review_line,
    run_codex_review_pass,
)
from ai_task.decisions import (
    SCENARIO_STALE_DAYS,
    VERDICT_VALUES,
    _record_verdict,
    _write_decision_file,
    analyze_parallel_batch,
    append_decision,
    apply_ingest_stub,
    auto_log_credential_dead_fallback,
    auto_log_limit_fallback_switch,
    auto_log_run_start_anomalies,
    build_reflect_suggestions,
    check_bulk_scenario_confirmed,
    check_parallel_overrides,
    decision_analytics,
    decisions_path,
    delivery_health,
    detect_parallel_plan_override,
    enforce_risk_confirm,
    find_latest_delivery_scenario,
    format_value_trend_markdown,
    maybe_auto_log_anomaly,
    merge_parallel_override_signals,
    new_decision_entry,
    operator_identity,
    propose_decision_ingest_stubs,
    read_decisions,
    resolve_decision_run_ids,
    retro_journal_credibility_note,
    retro_packet_text,
    write_factual_decision_reports,
)
from ai_task.index_preflight import index_preflight
from ai_task.init import (
    INFRA_STACKS,
    OWNERSHIP_CHOICES,
    PROFILE_CONFIG_EXAMPLE,
    copy_bootstrap_docs,
    copy_bootstrap_scripts,
    decide_ownership,
    default_config,
    default_verify_profile_for_repo,
    detect_repo_stacks,
    ensure_app_dir_excluded,
    foreign_migration_notice,
    legacy_bootstrap_copies,
    lint_runtime_advisories,
    missing_bootstrap_docs,
    missing_bootstrap_scripts,
    preflight_init,
    profile_config_path,
    quota_statusline_dispatcher_source_path,
    quota_statusline_helper_path,
    quota_statusline_project_settings_snippet,
    quota_statusline_shell_command,
    record_ownership,
    refresh_tracked_index_guard,
    stored_ownership,
)
from ai_task.lifecycle import (
    POLICY_BASELINE_FILE,
    acquire_task_lease,
    apply_scope_guard_at_finalize,
    apply_worker_report,
    backend_env,
    backends_health,
    build_status_snapshot,
    check_policy_baseline,
    choose_backend_order,
    enforce_main_tree_clean_at_finalize,
    enforce_scope_guard_ack,
    finalize_detached_run,
    mark_run_waiting_quota,
    print_operator_alerts,
    print_quota_status_summary,
    reap_orphaned_run,
    record_quota_telemetry,
    refresh_cooldowns,
    refresh_runs,
    release_task_lease,
    resume_quota_run,
    routing_task_for_status,
)
from ai_task.maintenance_archives import maintenance_archive_command
from ai_task.notify import notify_run_outcome
from ai_task.packets import (
    generate_packet,
    pending_inbox_notes,
    require_task_report,
    task_report_exists,
    task_report_relpath,
    warn_release_contract_gaps,
)
from ai_task.policy import (
    LIMIT_WORDS,
    NO_QUOTA_POOL,
    args_with_single_model,
    backend_quota_pool,
    bundled_template_policy,
    claude_permission_mode_report,
    collect_policy_drift,
    default_policy,
    load_toml,
    merge_policy_dicts,
    model_override_errors,
    policy_template_for_retention_rollout,
    print_policy_sync_report,
    read_config,
    read_policy,
    read_verify_policy,
    remove_worktree_on_complete,
    retention_rollout_plan,
    sync_model_overrides,
)
from ai_task.policy_edit import edit_policy_text, fallback_note
from ai_task.preservation import preserve_run_worktree, restore_preserved_worktree
from ai_task.quota import (
    QUOTA_CALIBRATION_SIZE_ORDER,
    ClaudeOAuthUnauthorizedError,
    _ordered_windows,
    _quota_window_view,
    active_quota_reservations,
    aggregate_quota_calibration,
    apply_quota_calibration_patch,
    backend_model_info,
    claude_login_expiry,
    claude_login_expiry_line,
    compact_quota_status,
    fetch_claude_oauth_usage_json,
    in_session_model_request,
    is_quota_gated_backend,
    load_quota_snapshot,
    model_info_text,
    model_matches_request,
    other_active_quota_run,
    parse_claude_cli_version,
    parse_known_quota_usage_windows,
    parse_limit_reset_after,
    quota_available_budget,
    quota_calibration_patch,
    quota_enabled,
    quota_fallback_candidates,
    quota_max_snapshot_age_seconds,
    quota_near_limit_threshold,
    quota_refresh,
    quota_refresh_enabled,
    quota_refresh_on_dispatch,
    quota_refresh_sources,
    quota_reserve_percentage,
    quota_reserved_total,
    quota_resume_after_from_status,
    quota_resume_max_attempts,
    quota_status,
    quota_statusline_global_command,
    quota_statusline_global_settings_snippet,
    quota_telemetry_summary,
    read_quota_refresh_state,
    release_quota_reservation,
    reservation_decision,
    resume_after_is_due,
    subagent_transcript_model,
    subagent_transcript_path,
    telemetry_quota_snapshot,
    try_acquire_quota_reservation,
)
from ai_task.resume_plan import describe_linked_conflict, resume_plan_cmd
from ai_task.review import (
    collect_git_changed_paths,
    detect_stacks_from_paths,
    detect_stacks_from_task_context,
    find_review_findings_path,
    load_review_registry,
    resolve_review_skills,
    review_planning_for_task,
)
from ai_task.review_queue import enqueue_review_run, remove_review_run, retired_handoff
from ai_task.runs import (
    ACTIVE_WAIT_RUN_STATUSES,
    BLOCKED_WORDS,
    EXECUTOR_MODES,
    IN_SESSION_LIMIT_SIGNALS,
    IN_SESSION_OUTCOMES,
    analyze_supervision,
    apply_supervision,
    auth_failure_reason,
    awaiting_worker,
    backend_auth_fix,
    backend_available,
    backend_command,
    backend_credential_dead,
    backend_input,
    capture_scope_snapshot,
    clear_backend_cooldown,
    clear_backend_credentials,
    collect_git_diff_summary,
    collect_run_log_paths,
    default_backend_order,
    detect_auth_failure,
    detect_blocked,
    detect_limit,
    detect_provider_error,
    emit_wait_runs_json,
    executor_choice,
    find_run,
    format_run_activity_line,
    git_branch_exists,
    is_git_repository,
    is_in_session_backend,
    late_worker_activity,
    main_tree_tracked_dirty,
    mark_backend_credential_dead,
    parse_duration_spec,
    planned_worktree,
    policy_baseline_path,
    prepare_run_worktree,
    print_wait_run_rows,
    provider_error_note,
    prune_old_cleanup_reports,
    quota_resume_attempts_used,
    recognized_quota,
    record_phase_timing,
    release_run_worktree,
    remove_run_artifacts,
    resolve_run_cwd,
    run_attempt_capturing_pid,
    run_branch_name,
    select_prune_run_ids,
    set_backend_cooldown,
    supervision_config,
    teamlead_host,
    wait_run_rows,
    wait_subprocess_with_supervision,
    worktree_creation_inventory,
    worktree_keep_reason,
    worktrees_enabled,
    write_policy_baseline,
)
from ai_task.scheduling import (
    autonomous_skip_reason,
    blocked_by_dependencies,
    eligible_tasks,
    format_owner_only_remaining,
    open_tasks_execution_order,
    owner_only_open_tasks,
    resolve_wave_batch_size,
    task_lease_message,
    unfinished_worker_check,
    warn_dependency_cycles,
    wave_active,
    wave_capacity,
    worker_ownership_hold,
)
from ai_task.state import (
    STATE_META_BASE_KEY,
    StateLockTimeoutError,
    _read_state_unlocked,
    _state_lock,
    _state_public_view,
    _write_json_atomic,
    default_state,
    load_state,
    requested_root,
    require_initialized,
    save_state,
    selected_root,
    state_path,
    write_json,
)
from ai_task.usage import (
    USAGE_STAGES,
    capture_worker_usage,
    record_usage,
    usage_report,
    zcode_native_db_baseline,
)
from ai_task.verify import (
    VERIFY_AUXILIARY,
    VERIFY_AUXILIARY_REPORT,
    VERIFY_AUXILIARY_TOKEN,
    VERIFY_CHECKOUT_RECEIPT,
    VERIFY_RECEIPT_ID,
    VERIFY_REPORT,
    VerifyCandidate,
    configured_verify_attempt,
    configured_verify_checkout,
    configured_verify_receipt,
    configured_verify_recipe_digest,
    configured_verify_recipe_evidence,
    managed_verify_run,
    observe_verify_receipt_inputs,
    parse_verify_candidate,
    parse_verify_command_runner,
    resolve_verify_inputs,
    resolve_verify_profile,
    run_verify_commands,
    verify_input_environment,
    verify_profile_commands,
    verify_profile_preparation,
    verify_profiles,
    verify_settings,
    verify_test_path_available,
    warn_nested_shell_pipes,
    worker_check_pipe_mode,
    worker_check_pipe_verdict,
    write_verify_report,
)
from ai_task.verify_reuse import (
    invalidate_failed_profile,
    verify_with_proof,
    worker_verify_fingerprints,
)
from ai_task.workspace_worker_checks import WorkspaceCheck, check_candidate_identity
from ai_task.zcode import (
    cleanup_zcode_home,
    zcode_launch_binding,
    zcode_selection_problem,
    zcode_setup_problem,
)


def _ensure_analytics_deps() -> None:
    """Auto-install analytics deps on first use (plotly, networkx, numpy)."""
    import importlib.util

    missing = [
        pkg
        for pkg in ("plotly", "networkx", "numpy")
        if importlib.util.find_spec(pkg) is None
    ]
    if not missing:
        return

    req = (PROFILE_ROOT / "requirements-analytics.txt").resolve()
    print(f"Installing analytics dependencies ({', '.join(missing)})…")
    result = subprocess.run(
        [sys.executable, "-m", "pip", "install", "-r", str(req), "-q"],
        check=False,
    )
    if result.returncode != 0:
        sys.exit(
            f"Failed to install analytics dependencies.\nRun manually: pip install -r {req}"
        )


def report_cmd(args: argparse.Namespace) -> None:
    """Generate a rich HTML analytics report via analytics.py."""
    root = selected_root(args.repo)
    require_initialized(root)
    analytics_script = PROFILE_ROOT / "scripts" / "analytics.py"
    if not analytics_script.exists():
        sys.exit(f"analytics.py not found at {analytics_script}. Update ai-sdlc-local-kit.")
    since = getattr(args, "since", None)
    last = getattr(args, "last", None)
    if since and last is not None:
        sys.exit(
            "error: --since and --last are mutually exclusive. "
            "Use --since for a time window (e.g. 7d, 2026-05-20) "
            "or --last for the N most recent runs (e.g. --last 10)."
        )
    out = (
        Path(args.output).resolve()
        if getattr(args, "output", None)
        else (app_path(root) / "reports" / "report.html")
    )
    _ensure_analytics_deps()
    cmd = [
        sys.executable,
        str(analytics_script),
        "--repo",
        str(root),
        "--output",
        str(out),
    ]
    if since:
        cmd += ["--since", since]
    if last is not None:
        cmd += ["--last", str(last)]
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        sys.exit(f"analytics.py exited with code {result.returncode}.")


def init_repo(args: argparse.Namespace, *, new_mode: str = "v2", registered_project: str | None = None) -> None:
    from ai_task import profile_scope

    if registered_project is None and profile_scope._current.get() is not None:
        raise project_mode.LifecycleError("profile init requires an external reservation")
    project = project_mode.resolve_project(requested_root(args.repo), strict_registration=True)
    root = project.root
    if registered_project is not None:
        from ai_task import mac_coordinator
        from ai_task.profile_commands import check_profile

        mac_coordinator.require(root)
        check_profile(root, registered_project, initializing=True)
        if (new_mode != "v2" or project.mode != "legacy" or project_mode.present(app_path(root))
                or type(registered_project) is not str or not re.fullmatch("[0-9a-f]{32}", registered_project)):
            raise project_mode.LifecycleError("expected a newly reserved project")
    path = app_path(root)
    created: list[Path] = []
    if project.mode == "v2":
        if new_mode != "v2":
            die("init cannot downgrade a v2 project")
        resource_journal.Journal(root).check()
        print("Existing v2 project verified. No files changed.")
        return
    fresh = not project_mode.present(path)
    if not fresh and new_mode == "v2":
        _migration_required(root)
    create_v2 = fresh and new_mode == "v2"
    if new_mode not in ("legacy", "v2"):
        die("unknown project mode")
    if (args.force and not fresh and getattr(args, "ownership", "auto") != "auto"
            and args.ownership != (stored_ownership(root) or "foreign")):
        die("check project ownership before initialization")
    if create_v2 and project.common is None and getattr(args, "worktrees", False):
        die("v2 worktrees require a Git project")

    if registered_project is not None:
        # A registered coordinator has no permission to spawn Git. Only
        # the owner's fresh, verified local Git fixture can enter here.
        if (project.common != root / ".git" or args.ownership != "own"
                or getattr(args, "no_worktrees", False)):
            raise project_mode.LifecycleError("unsupported installed profile init")
        enable_worktrees = True
    elif getattr(args, "no_worktrees", False):
        enable_worktrees = False
    else:
        enable_worktrees = bool(getattr(args, "worktrees", False)) or is_git_repository(
            root
        )

    # decide whose repository this is before anything is written,
    # so in a foreign one .ai-task/ is never visible to git, not even briefly.
    ownership_override = getattr(args, "ownership", "auto") or "auto"
    if registered_project is not None:
        from ai_task.init import RepoOwnership

        ownership = RepoOwnership("own", "set with --ownership own")
    else:
        ownership = decide_ownership(root, ownership_override)
    files = {
        path / "config.toml": default_config(root, enable_worktrees=enable_worktrees),
        path / "reports" / ".gitkeep": "",
        path / "worktrees" / ".gitkeep": "",
        path / "state.json": json.dumps(default_state(), indent=2) + "\n",
        path / "inbox.jsonl": "",
        path / "decisions.jsonl": "",
        path / "policies" / "default.toml": default_policy(
            default_verify_profile=default_verify_profile_for_repo(root)[0]
        ),
        path / "runs" / ".gitkeep": "",
        path / "packets" / ".gitkeep": "",
        path / "cleanup" / ".gitkeep": "",
    }
    if registered_project is not None:
        from ai_task.profile_commands import managed_policy

        files[path / "policies" / "default.toml"] += managed_policy(root, registered_project)
    preflight_init(root, [*files, policy_baseline_path(root)], foreign=ownership.mode == "foreign")
    exclude_action = (
        ensure_app_dir_excluded(root) if ownership.mode == "foreign" else None
    )

    if fresh:
        if create_v2:
            # Expose an undisputed v2 trace with the directory itself.
            with tempfile.TemporaryDirectory(dir=root, prefix=".ai-task-init-") as staging:
                scaffold = Path(staging) / APP_DIR
                scaffold.mkdir(mode=0o700)
                (scaffold / "lifecycle").mkdir(mode=0o700)
                if project_mode.present(path):
                    die("concurrent init detected, inspect before retry")
                scaffold.rename(path)
        else:
            path.mkdir(mode=0o700, parents=True, exist_ok=False)
        created.append(path)
    elif project_mode.resolve_project(root, strict_registration=True) != project:
        die("project changed during init, inspect before retry")

    for directory in [
        path / "policies",
        path / "runs",
        path / "packets",
        path / "cleanup",
        path / "worktrees",
        path / "reports",
    ]:
        if not directory.exists():
            directory.mkdir(parents=True)
            created.append(directory)

    if create_v2:
        config = files.pop(path / "config.toml")
    for file_path, content in files.items():
        if project_mode.present(file_path):
            continue
        with file_path.open("x", encoding="utf-8") as stream:
            stream.write(content)
        created.append(file_path)

    if create_v2:
        if registered_project is None:
            resource_journal.initialize_v2(project, config)
        else:
            mac_coordinator.require(root)
            resource_journal.initialize_v2(project, config, registered_project=registered_project)
        created.extend([path / "config.toml", project.directory])
    if ownership_override in ("own", "foreign") and (fresh or not args.force):
        record_ownership(root, ownership_override)

    bootstrap_created = copy_bootstrap_docs(root)
    created.extend(bootstrap_created)
    script_changes = copy_bootstrap_scripts(root)
    created.extend(dest for dest, _ in script_changes)

    # Policy-hash baseline: init is a reviewed state, record it.
    baseline_existed = policy_baseline_path(root).exists()
    write_policy_baseline(root)
    if not baseline_existed:
        created.append(policy_baseline_path(root))

    print(f"Initialized {APP_DIR} in {root}")
    print(f"Repository ownership: {ownership.mode} ({ownership.reason}).")
    if ownership.mode == "foreign":
        if exclude_action == "no-git":
            if create_v2:
                print("Adding Git requires explicit lifecycle binding reconciliation.")
            else:
                print(
                    f"Not a git repository: nothing to exclude. If it becomes one, "
                    f"exclude {APP_DIR}/ locally in .git/info/exclude."
                )
        else:
            state = "added to" if exclude_action == "added" else "already in"
            print(
                f"/{APP_DIR}/ {state} .git/info/exclude (local, never committed). "
                f"Do not add {APP_DIR} lines to .gitignore and do not commit any "
                f"{APP_DIR} file in this repository."
            )
        for line in foreign_migration_notice(root):
            print(line)
        if ownership.unconfigured:
            print(
                f"To mark your own repositories, copy {PROFILE_CONFIG_EXAMPLE} to "
                f"{profile_config_path()} and list them in own_remotes, or pass "
                "--ownership own on a fresh project."
            )
    else:
        print(
            f"Own repository: tracking {APP_DIR}/config.toml and policies/ "
            "stays your choice, as before."
        )
    if created:
        print("Created or refreshed:")
        for item in created:
            print(f"- {item.relative_to(root)}")
    else:
        print("No files changed.")
    if bootstrap_created:
        print("Bootstrap delivery docs copied from ai-sdlc-local-kit profile:")
        for item in bootstrap_created:
            print(f"- {item.relative_to(root)}")
    if script_changes:
        print("Bootstrap helper scripts vendored from ai-sdlc-local-kit profile:")
        for dest, action in script_changes:
            print(f"- {dest.relative_to(root)} ({action})")
    guard_change = refresh_tracked_index_guard(root) if registered_project is None else None
    if guard_change is not None:
        guard_dest, guard_action = guard_change
        guard_rel = guard_dest.relative_to(root)
        if guard_action == "unchanged":
            print(f"Tracked backlog index guard up to date: {guard_rel}")
        else:
            print(
                f"Tracked backlog index guard {guard_action}: {guard_rel} - "
                "TRACKED on purpose (CI checks out only tracked files). Commit "
                f"it and run `python3 {guard_rel} check` in this repo's CI."
            )
    legacy = legacy_bootstrap_copies(root)
    if legacy:
        print(
            "Bootstrap files live under .ai-task/. "
            "Files also exist at paths used by earlier versions of ai-task:"
        )
        for rel in legacy:
            print(f"- {rel}")
        print(
            "Check each file and its callers before changing it. The backlog store checks "
            "scripts/ before .ai-task/scripts/ for the registry helper."
        )
    verify_profile, verify_reason = default_verify_profile_for_repo(root)
    print(f"Verify default_profile: {verify_profile} ({verify_reason})")
    for advisory in lint_runtime_advisories(root):
        print(advisory)
    if verify_profile == "none":
        stacks = detect_repo_stacks(root) - INFRA_STACKS
        if len(stacks) > 1:
            print(
                "Mixed stacks detected: set default_profile in .ai-task/policies/default.toml "
                "(e.g. python-full, node-full; or uncomment and edit the fullstack-example "
                "composite profile in the template) or use Verify: per task before verify."
            )
        elif not stacks:
            print(
                "No stack markers: edit default_profile in .ai-task/policies/default.toml before verify."
            )
    if enable_worktrees:
        print("worktrees_enabled = true (git repository detected)")
    policy = read_policy(root)
    if not create_v2 and quota_enabled(policy):
        print(
            "Quota setup: helper vendored under .ai-task/scripts/. "
            "Run `ai-task quota setup-statusline --global` for global settings "
            "(recommended), or `ai-task quota setup-statusline --project` for "
            "repo-local settings, then `ai-task quota setup-statusline --check`."
        )
    if create_v2:
        print("Lifecycle v2. Next: ai-task plan --json.")
        if enable_worktrees and registered_project is None:
            print("Use ai-task run TASK to dispatch, or --issue-only for a manual handoff.")
        print("Retention details: ai-task housekeeping --phase close --json.")
    else:
        print("Next: ai-task plan")


def dor_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    tasks = parse_backlog(root)
    gaps = dor_gaps_for_root(
        root,
        open_only=not args.all_tasks,
        task_id=args.task_id,
    )
    registry = load_review_registry(root)
    open_tasks = [task for task in tasks if task.is_open]
    if args.task_id:
        open_tasks = [task for task in open_tasks if task.id == args.task_id]
    policy = read_policy(root, getattr(args, "policy", None))
    review_planning = [
        review_planning_for_task(root, task, registry, policy) for task in open_tasks
    ]
    # advisory reminders (not DoR gaps) for shared-contract changes whose
    # cross-cutting rebuild invariant is not yet imprinted into the task DoD.
    rebuild_reminders = collect_rebuild_invariant_reminders(
        tasks, open_only=True, task_id=args.task_id
    )
    if args.json:
        payload: dict[str, Any] = {
            "gaps": [gap.as_dict() for gap in gaps],
            "review_planning": review_planning,
            "rebuild_invariant_reminders": [rem.as_dict() for rem in rebuild_reminders],
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print_dor_gaps(gaps, as_json=False)
        for item in review_planning:
            missing = "yes" if item.get("review_skills_missing") else "no"
            print(
                f"Review plan {item['task_id']}: stacks={','.join(item.get('review_stack', [])) or 'none'} "
                f"risk={item.get('risk_class')} "
                f"status={item.get('review_skills_status')} missing_registry={missing}"
            )
    # Soft note (not a DoR gap): owner-only tasks are valid but autonomous runs skip
    # them, so a headless queue never dispatches them.
    owner_only_note = format_owner_only_remaining(open_tasks)
    if owner_only_note:
        print(owner_only_note, file=sys.stderr)
    # Soft note (not a DoR gap): shared-contract changes missing a rebuild invariant,
    # so a from-scratch rebuild does not silently drift.
    rebuild_note = format_rebuild_invariant_reminders(rebuild_reminders)
    if rebuild_note:
        print(rebuild_note, file=sys.stderr)
    if gaps:
        raise SystemExit(1)


def backlog_order_cmd(args: argparse.Namespace) -> None:
    _print_backlog_order(selected_root(args.repo), args, standalone=False)


def _print_backlog_order(root: Path, args: argparse.Namespace, *, standalone: bool) -> None:
    tasks = parse_backlog(root)
    warn_dependency_cycles(tasks)
    # on the file-per-task store, refuse to schedule a block that
    # never declared what the scheduler acts on. Reading a missing `Priority:`
    # as P2 made `backlog-order` report a value nobody wrote, and this is the
    # one place that runs with or without `.ai-task/`, so the gate belongs here
    # rather than behind `dor`.
    store_problems = backlog_store.block_problems(root)
    if store_problems:
        for problem in store_problems:
            print(problem, file=sys.stderr)
        die(
            "backlog store: open task blocks are missing metadata the scheduler "
            "acts on. Fix the blocks (or `backlog-store.py check` for the full "
            "list); nothing is scheduled on invented values."
        )
    if not standalone and app_path(root).exists():
        require_initialized(root)
        policy = read_policy(root, getattr(args, "policy", None))
        if getattr(args, "strict", False):
            enforce_dor_gaps(dor_gaps_for_root(root, open_only=True))
    else:
        policy = {"priority": {"order": ["P0", "P1", "P2", "P3"]}}
    ordered = open_tasks_execution_order(
        tasks, policy, extra_done_ids=archived_done_ids(root)
    )
    # Autonomous dispatch: drop owner-only (Agent: human) tasks from the queue and
    # surface them separately, so a headless runner drains Agent: auto work and never
    # picks an owner-only task.
    autonomous = getattr(args, "autonomous", False)
    owner_only_note = format_owner_only_remaining(ordered) if autonomous else None
    if autonomous:
        ordered = [task for task in ordered if autonomous_skip_reason(task) is None]
    if getattr(args, "json", False):
        print(
            json.dumps(
                [
                    {
                        "id": task.id,
                        "priority": task.priority,
                        "depends_on": list(task.depends_on),
                    }
                    for task in ordered
                ],
                indent=2,
            )
        )
        if owner_only_note:
            print(owner_only_note, file=sys.stderr)
        return
    if not ordered:
        print("No autonomous-eligible open tasks." if autonomous else "No open tasks.")
        if owner_only_note:
            print(owner_only_note, file=sys.stderr)
        return
    for task in ordered:
        deps = ", ".join(task.depends_on) if task.depends_on else "none"
        print(f"{task.id} [{task.priority}/{task.size}] depends: {deps}")
    if owner_only_note:
        print(owner_only_note, file=sys.stderr)


def _wave_limit(root, policy, state, size, reasoning, *, as_json):
    capacity = wave_capacity(root, policy, size, active=wave_active(state))
    status = capacity["status"]
    if status in ("blocked", "reduced"):
        reasoning = f"storage_{status}"
    if not as_json:
        print(f"Wave storage {status}: {capacity['allowed']}/{size} new tasks, "
              f"free bytes={capacity['free_bytes']}, reserve={capacity['reserve_bytes']}, "
              f"per task={capacity['per_task_bytes']}, active={capacity['active']}")
    return capacity["allowed"], reasoning, capacity


def _check_wave_start(root, policy, state):
    if not wave_capacity(root, policy, 1, active=wave_active(state))["allowed"]:
        die("wave storage blocked: check free space, active runs and the project reserve before starting")


def plan(args: argparse.Namespace) -> None:
    from ai_task import runtime_state

    root = selected_root(args.repo)
    require_initialized(root)
    local_plan = runtime_state.current() is not None and not getattr(args, "bulk", False)
    if local_plan and getattr(args, "strict", False):
        enforce_dor_gaps(dor_gaps_for_root(root, open_only=True))
    with runtime_state.producer("publish") if local_plan else contextlib.nullcontext():
        _plan_batch(args, root, local_plan=local_plan)


def _plan_batch(args: argparse.Namespace, root: Path, *, local_plan: bool) -> None:
    policy = read_policy(root, args.policy)
    if getattr(args, "bulk", False):
        # Bulk plan executes quota refresh sources from policy — check drift.
        check_policy_baseline(root, policy, phase="plan")
    if getattr(args, "bulk", False) and not getattr(args, "no_bulk_check", False):
        ok, reason = check_bulk_scenario_confirmed(root, policy=policy)
        if not ok:
            die(f"bulk scenario not confirmed: {reason}")
    state = load_state(root)
    tasks = parse_backlog(root)
    warn_dependency_cycles(tasks)
    if not local_plan and getattr(args, "strict", False):
        enforce_dor_gaps(dor_gaps_for_root(root, open_only=True))
    # A plan batch feeds packet generation and choose_backend_order, which cannot
    # dispatch an owner-only (Agent: human) task. Exclude them from EVERY plan batch,
    # not only --bulk/--autonomous: a pinned or
    # top-priority human task is skipped past instead of hard-failing the run-only
    # guard on plain `plan`, and the owner-only remainder is always surfaced separately
    # (`plan` has no explicit-id mode — that is `run <id>`, which stays addressable).
    eligible = eligible_tasks(
        tasks, state, policy, autonomous=True, extra_done_ids=archived_done_ids(root)
    )
    owner_only_note = format_owner_only_remaining(tasks)
    batch_size, batch_reasoning = resolve_wave_batch_size(
        explicit_batch=args.batch,
        auto_batch=getattr(args, "auto_batch", False),
        policy=policy,
        eligible_count=len(eligible),
    )
    batch_size, batch_reasoning, capacity = _wave_limit(
        root, policy, state, batch_size, batch_reasoning, as_json=getattr(args, "json", False),
    )
    selected = eligible[:batch_size]
    batch_out: list[dict[str, Any]] = []
    payload = {
        "batch_size": batch_size,
        "eligible_count": len(eligible),
        "batch_reasoning": batch_reasoning,
        "batch": batch_out,
        "wave_capacity": capacity,
    }
    if owner_only_note:
        print(owner_only_note, file=sys.stderr)
    if not selected:
        blocked = blocked_by_dependencies(
            tasks, state, extra_done_ids=archived_done_ids(root)
        )
        if getattr(args, "json", False):
            payload["blocked_by_deps"] = blocked
            payload["owner_only_task_ids"] = [task.id for task in owner_only_open_tasks(tasks)]
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return
        if blocked:
            print("Blocked by dependencies:")
            for item in blocked:
                print(f"- {item['id']}: waiting for {', '.join(item['waiting_for'])}")
        if capacity["status"] != "blocked":
            print("No eligible open tasks.")
        return
    if getattr(args, "bulk", False):
        quota_tasks = [
            task
            for task in selected
            if any(
                is_quota_gated_backend(name, policy)
                for name in choose_backend_order(
                    task, policy, args.backend, state, root, for_run=False
                )
            )
        ]
        if quota_tasks:
            refresh_result = maybe_refresh_quota_for_dispatch(
                root,
                policy,
                task_ids=[task.id for task in quota_tasks],
                phase="plan",
                state=state,
            )
            status = refresh_result.get("status")
            if (
                isinstance(status, dict)
                and status.get("available")
                and status.get("at_or_over_stop")
            ):
                die(
                    "Claude quota is at/over the reserve stop line after refresh; "
                    "wait for reset, reduce the Claude sub-wave, or use an allowed fallback"
                )
    registry = load_review_registry(root)
    state["last_batch"] = [task.id for task in selected]
    for task in selected:
        # A file-only publication must never spawn a provider recovery probe.
        backend_order = choose_backend_order(task, policy, args.backend, state, root, no_provider_probes=local_plan)
        packet = generate_packet(root, task, policy, backend_order, state)
        planning = review_planning_for_task(root, task, registry, policy)
        entry = {
            "id": task.id,
            "priority": task.priority,
            "size": task.size,
            "title": task.title,
            "packet": str(packet.relative_to(root)),
            "backends": backend_order,
            "review_gates": risk_gates(task, policy),
            **planning,
        }
        batch_out.append(entry)
        if not getattr(args, "json", False):
            print(f"{task.id} [{task.priority}/{task.size}] {task.title}")
            print(f"  packet: {packet.relative_to(root)}")
            print(
                f"  backends: {', '.join(backend_order) if backend_order else 'none enabled'}"
            )
            gates = entry["review_gates"]
            if gates:
                print(f"  review gates: {', '.join(gates)}")
            print(
                f"  review plan: stacks={','.join(planning.get('review_stack', [])) or 'none'} "
                f"status={planning.get('review_skills_status')}"
            )
            if planning.get("review_skills_missing"):
                print(f"  review registry: extend {planning.get('registry_hint')}")
    if getattr(args, "json", False):
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    save_state(root, state)


def _drop_unlaunched_detached_claim(
    root: Path, run_id: str, task_id: str
) -> None:
    """Undo a published detached claim whose child never spawned.

    The real atomic publish already committed when a failure or interrupt
    hit between it and a started child, so unlike a refused preparation the
    claim is durable: restore the pre-launch state by removing only THIS
    invocation's own run record, lease and quota reservation. A competing
    or replacement lease owner is preserved, and a run record that no
    longer carries our claim is left untouched.
    """
    with _state_lock(root):
        state = load_state(root)
        run = state.get("runs", {}).get(run_id)
        if (
            not isinstance(run, dict)
            or run.get("status") != "running"
            or run.get("pid") is not None
        ):
            # Not our claim (missing, finalized, or re-owned), or a durable
            # pid says a real child may exist — either way this is no longer
            # never-started compensation; the owner or reaper keeps it.
            return
        lease = state.get("leases", {}).get(task_id, {})
        from ai_task import runtime_state

        if runtime_state.current() is None:
            state["runs"].pop(run_id, None)
        else:
            run.update(status="failed", failure_reason="launch interrupted before child creation")
        if lease.get("run_id") == run_id:
            state["leases"].pop(task_id, None)
        release_quota_reservation(state, run_id)
        _write_json_atomic(state_path(root), _state_public_view(state))


def run(args: argparse.Namespace) -> None:
    with contextlib.ExitStack() as admission:
        _run_with_admission(args, admission)


def _run_with_admission(args: argparse.Namespace, admission: contextlib.ExitStack) -> None:
    from ai_task import runtime_state
    from ai_task.worktree_lock import wave_start_lock

    project = runtime_state.current()
    root = selected_root(args.repo)
    require_initialized(root)
    config = read_config(root)
    policy = read_policy(root, args.policy)
    no_provider_probes = getattr(args, "no_provider_probes", False)
    if no_provider_probes:
        backend = policy.get("backends", {}).get(args.backend, {})
        if (
            args.backend == "auto"
            or not isinstance(backend, dict)
            or backend.get("enabled") is not True
            or backend.get("in_session") is not True
            or backend.get("command") not in (None, "")
            or backend_quota_pool(args.backend, policy) != NO_QUOTA_POOL
        ):
            die(
                "--no-provider-probes requires an explicit --backend with an enabled "
                "in-session recipe, no command, and quota pool none"
            )
        if args.wait:
            die("--no-provider-probes prepares an in-session run without --wait")
    # the run binds the worker-check wrapper to the identity of the
    # policy selected at dispatch (name only, never the policy object).
    worker_check_policy = str(
        getattr(args, "policy", None) or config.get("default_policy", "default")
    )
    check_policy_baseline(root, policy, phase="delivery")
    # Bulk scenario guard: when --bulk is set and no specific task is named.
    if (
        getattr(args, "bulk", False)
        and not args.task
        and not getattr(args, "no_bulk_check", False)
    ):
        ok, reason = check_bulk_scenario_confirmed(root, policy=policy)
        if not ok:
            die(f"bulk scenario not confirmed: {reason}")
    if not args.dry_run:
        # Budgeted clients must see prior claims before refreshing leases or selecting a task.
        check_admission = admission.enter_context(wave_start_lock(root, policy))
    state = load_state(root)
    if not args.dry_run:
        _check_wave_start(root, policy, state)
    refresh_runs(root, state, policy, no_provider_probes=no_provider_probes)
    tasks = parse_backlog(root)
    # The default `run` (no explicit id) is headless/autonomous dispatch: it must not
    # pick an owner-only (Agent: human) task. An explicit `run <id>`
    # bypasses this gate — the operator addressed the task by name — and an owner-only
    # id then still meets the coordination-only refusal below/in choose_backend_order.
    from ai_task import inplace_access

    autonomous = getattr(args, "autonomous", False) or not args.task
    if args.task:
        selected = [task for task in tasks if task.id == args.task and task.is_open]
        if not selected:
            die(f"task not open in backlog: {args.task}")
        historical = inplace_access.inspect(project, planning=True)
        if not inplace_access.available(selected, historical, project):
            die("historical attempt held for inspection, see resume-plan")
    else:
        selected = eligible_tasks(
            tasks,
            state,
            policy,
            autonomous=autonomous,
            extra_done_ids=archived_done_ids(root),
        )[:1]
    if not selected:
        owner_only_note = format_owner_only_remaining(tasks) if autonomous else None
        if owner_only_note:
            die(f"no autonomous-eligible task matched the request; {owner_only_note}")
        die("no eligible task matched the request")
    task = selected[0]
    if project is not None:
        from ai_task.scheduling import delivery_dependencies

        done = delivery_dependencies(tasks, state, archived_done_ids(root))
        missing = [dep for dep in task.depends_on if dep not in done]
        if missing:
            die(f"waiting for acceptance of dependencies: {', '.join(missing)}")
    enforce_dor_gaps(dor_gaps_for_root(root, open_only=False, task_id=task.id))
    if task.agent == "human":
        die(f"task {task.id} has Agent: human (coordination only; do not ai-task run)")
    if hold := worker_ownership_hold(state, task.id):
        die(hold)
    lease_msg = task_lease_message(state, task.id, args.take_lease)
    if lease_msg:
        die(lease_msg)
    if project is not None and not args.dry_run:
        from ai_task.scheduling import blocks_new_attempt

        # A refused retry must not replace the interrupted launch packet.
        # Issuance checks again under the state lock.
        for prior in state["runs"].values():
            if prior["task_id"] == task.id and blocks_new_attempt(prior):
                die(f"task already issued, inspect retained attempt {prior['id']} ({prior['status']}) before retrying")
    if not args.dry_run:
        enforce_risk_confirm(
            task,
            policy,
            args.confirm_risk,
            risk_ack=getattr(args, "risk_ack", None),
            root=root,
            state=state,
        )
    # the retry may carry a rejected attempt's preserved candidate.
    seed_from = getattr(args, "seed_from", None)
    if not seed_from and (args.seed_base or args.seed_record):
        die("--seed-base/--seed-record require --seed-from")
    if seed_from:
        if args.dry_run:
            die("--seed-from never applies to a dry run")
        if not args.seed_base:
            die("--seed-from requires --seed-base <sha> naming the intended base commit")
        if getattr(args, "bulk", False) or not args.task:
            die("--seed-from names one retry; it cannot seed a task auto-selection")
        if not worktrees_enabled(config):
            die(
                "--seed-from requires worktrees_enabled; a candidate seed never "
                "lands in the main checkout"
            )
    if not no_provider_probes:
        refresh_cooldowns(root, state, policy)
    backend_order = choose_backend_order(
        task, policy, args.backend, state, root, confirm_risk=args.confirm_risk,
        no_provider_probes=no_provider_probes,
    )
    if not args.dry_run and any(is_quota_gated_backend(name, policy) for name in backend_order):
        maybe_refresh_quota_for_dispatch(
            root,
            policy,
            task_ids=[task.id],
            phase="delivery",
            state=state,
        )
    run_id = getattr(args, "run_id", None) or f"{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{task.id}-{uuid.uuid4().hex[:8]}"

    if not args.dry_run:
        _check_wave_start(root, policy, load_state(root))
    # include the latest review-findings.md (rework section) like
    # `packet refresh` does — the run-side rebuild used to drop it, so retry runs
    # after `verdict rework` were blind to review findings. Findings are KEPT
    # (never auto-cleared): the newest per-task review-findings.md keeps being
    # included until the task is approved/closed; a newer review supersedes it.
    # No-op for tasks that have no findings.
    packet = generate_packet(
        root,
        task,
        policy,
        backend_order,
        state,
        include_notes=True,
        include_rework=True,
    )
    backends = policy.get("backends", {})
    chosen_name = ""
    chosen_backend: dict[str, Any] = {}
    setup_failures: list[str] = []
    for name in backend_order:
        backend = backends.get(name, {})
        if not backend.get("enabled", False):
            continue
        if backend_available(backend):
            setup_problem = zcode_setup_problem(backend) if not args.dry_run else None
            if setup_problem:
                mark_backend_credential_dead(state, name, backend, setup_problem, run_id)
                setup_failures.append(f"{name}: {setup_problem}")
                continue
            chosen_name = name
            chosen_backend = backend
            break
        set_backend_cooldown(state, name, policy, "command unavailable")
    if not chosen_name:
        save_state(root, state)
        if setup_failures:
            die("backend-unusable: " + "; ".join(setup_failures) + ". No task attempt consumed.")
        die(f"no available backend in order: {', '.join(backend_order) or 'none'}")
    # In-session executor: the teamlead's own subagent does
    # the work, so ai-task records the run and launches nothing. There is no
    # process to wait on; the subagent reports through `worker-done`.
    in_session = is_in_session_backend(chosen_backend)
    if in_session and args.wait:
        die(
            f"backend {chosen_name} is an in-session executor: start the run without "
            "--wait, hand the packet to a fresh subagent, then record its outcome "
            "with `ai-task worker-done`"
        )
    # refuse a claude worker whose settings JSON this Claude Code would
    # drop (print mode ignores an invalid settings file without a word). Cached per
    # CLI version, so this costs about two seconds once per new version.
    if not args.dry_run and not in_session:
        blocked = claude_settings_launch_block(chosen_backend, root)
        if blocked:
            save_state(root, state)
            die(f"claude settings canary refused the run of {task.id}: {blocked}")

    # Quota admission control routing decision. When the chosen backend
    # is Claude and a pessimistic Size-based reservation would not fit the remaining
    # budget, prefer a non-Claude fallback (same candidates as limit fallback) before
    # blocking. The reservation itself is acquired atomically under the state lock
    # just before launch; here we record the routing fields and, for the detached
    # (non --wait) path, pick the backend to launch. The --wait loop owns its own
    # per-attempt reservation + fallback. Dry runs never reserve.
    quota_routing: dict[str, Any] = {
        "quota_required": None,
        "quota_available": None,
        "quota_blocked_reason": None,
    }
    if (
        not args.dry_run
        and quota_enabled(policy)
        and is_quota_gated_backend(chosen_name, policy)
    ):
        decision = reservation_decision(task, policy, quota_status(root, policy), state)
        quota_routing["quota_required"] = decision["required"]
        quota_routing["quota_available"] = decision["available"]
        if not decision["fits"]:
            fallback_name = next(
                iter(
                    quota_fallback_candidates(
                        task, policy, state, root, confirm_risk=args.confirm_risk
                    )
                ),
                None,
            )
            quota_routing["quota_blocked_reason"] = decision["blocked_reason"]
            if fallback_name and not args.wait and not in_session:
                # Detached launch: hand off to the cursor fallback now. An
                # in-session choice is explicit and never moves to another vendor.
                chosen_name = fallback_name
                chosen_backend = backends.get(fallback_name, {})
            elif not args.wait and (not fallback_name or in_session):
                # No fallback. If a reset time is derivable and auto-resume is enabled,
                # fall through so the run record + worktree are created and the
                # reservation block below records the recoverable waiting_quota state.
                # Otherwise this is a terminal quota_blocked here.
                # An in-session run never waits for auto-resume: resuming would
                # launch a headless worker.
                resume_after, _resume_window = quota_resume_after_from_status(
                    quota_status(root, policy), policy
                )
                if in_session or not (quota_resume_max_attempts(policy) > 0 and resume_after):
                    save_state(root, state)
                    die(
                        f"Claude quota-blocked for task {task.id}: "
                        f"required {decision['required']}% > available "
                        f"{decision['available']}% ({decision['blocked_reason']}). "
                        "Not failed work — wait for the window to reset, raise budget, "
                        "or allow a non-Claude fallback. See `ai-task quota status`."
                    )

    codex_model = getattr(args, "codex_model", None)
    codex_effort = getattr(args, "codex_effort", None)
    devin_model = getattr(args, "devin_model", None)
    zcode_model = getattr(args, "zcode_model", None)
    zcode_effort = getattr(args, "zcode_effort", None)
    zcode_selection: dict[str, str] | None = None
    if zcode_model is not None or zcode_effort is not None:
        zcode_selection = {}
        if zcode_model is not None:
            # the vendor configuration selects a provider and a
            # model separately (defaultModelSelection.{providerId, modelId}).
            # The caller names them in the combined provider/model form the
            # CLI itself reports; the split is at the last separator, and both
            # halves must be non-empty.
            provider, separator, model_id = str(zcode_model).rpartition("/")
            if not separator or not provider or not model_id:
                die(
                    f"invalid --zcode-model id: {zcode_model!r}; name it as "
                    "provider/model in the form the CLI reports "
                    "(e.g. account:zai-start-plan/GLM-5.3-Flash)"
                )
            zcode_selection["provider"] = provider
            zcode_selection["model"] = model_id
        if zcode_effort is not None:
            zcode_selection["effort"] = zcode_effort
    codex_selected = codex_model is not None or codex_effort is not None
    codex_option = "--codex-model" if codex_model is not None else "--codex-effort"
    if codex_selected and (devin_model is not None or zcode_selection is not None):
        die(f"{codex_option} cannot be combined with --devin-model or --zcode-model/--zcode-effort")
    if devin_model is not None and zcode_selection is not None:
        die("--devin-model cannot be combined with --zcode-model/--zcode-effort")
    if codex_selected:
        if chosen_name not in {"codex", "codex_subagent"}:
            die(f"{codex_option} requires a Codex worker; selected {chosen_name}")
        # The teamlead checks catalog availability. Keep the four families
        # version-independent and change only this dispatch's in-memory recipe.
        codex = backends.setdefault("codex", {})
        recipe = [*codex.get("args", []), *codex.pop("extra_args", [])]
        if codex_model is not None:
            if not re.fullmatch(r"gpt-[0-9]+(?:[.][0-9]+)*-(?:luna|terra|sol|astra)", codex_model):
                die(f"invalid --codex-model id: {codex_model!r}")
            recipe = args_with_single_model(recipe, codex_model)
        if codex_effort:
            # Codex applies repeated -c settings in argv order.
            recipe.extend(["-c", f'model_reasoning_effort="{codex_effort}"'])
        codex["args"] = recipe
    if devin_model is not None:
        # explicit caller-selected Devin model for this dispatch
        # only. Rewrites --model on the in-memory recipe; the policy file, its
        # defaults and other runs are untouched. The id is an opaque token, not
        # an effort flag, and never enters the prompt.
        if chosen_name != "devin":
            die(f"--devin-model requires a Devin worker; selected {chosen_name}")
        if in_session:
            die(
                "--devin-model requires the headless devin backend; "
                f"{chosen_name} is an in-session executor"
            )
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", devin_model):
            die(f"invalid --devin-model id: {devin_model!r}")
        devin_backend = backends["devin"]
        devin_backend["args"] = args_with_single_model(
            [*devin_backend.get("args", []), *devin_backend.pop("extra_args", [])],
            devin_model,
        )
    if zcode_selection is not None:
        # explicit caller-selected ZCode provider/model and native
        # effort for this dispatch only. The selection is written into the
        # run-owned copy of the provider configuration at launch; the seed, the
        # policy file and other runs stay untouched. The id is an opaque token
        # in the vendor's own combined format, never an argv flag, and never
        # enters the prompt. The seed-side preflight refuses a selection the
        # vendor configuration cannot carry before anything dispatches.
        if not chosen_backend.get("isolated_zcode_home"):
            die(f"--zcode-model/--zcode-effort require a ZCode worker; selected {chosen_name}")
        if in_session:
            die(
                "--zcode-model/--zcode-effort require the headless zcode backend; "
                f"{chosen_name} is an in-session executor"
            )
        if zcode_model is not None and (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}", zcode_model)
            or "/" not in zcode_model
        ):
            die(
                f"invalid --zcode-model id: {zcode_model!r}; name it as "
                "provider/model in the form the CLI reports "
                "(e.g. account:zai-start-plan/GLM-5.3-Flash)"
            )
        if zcode_effort is not None and not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", zcode_effort
        ):
            die(f"invalid --zcode-effort level: {zcode_effort!r}")
    # EVERY managed headless ZCode dispatch —
    # flagged or not, under the canonical name or a managed alias recipe —
    # validates the resolved full launch binding against the native
    # capability view before the run is published or a child spawns. The
    # managed-ZCode capability predicate, not the recipe's literal name,
    # decides: a selection the vendor would silently replace with a registry
    # fallback is an actionable refusal here, never a quiet substitution,
    # and a seed the vendor decode cannot carry refuses the same way. The
    # preflight runs once against the seed this launch will copy; the worker
    # then reads the run-owned write of the same binding.
    binding: dict[str, Any] | None = None
    if not in_session and chosen_backend.get("isolated_zcode_home"):
        problem = zcode_selection_problem(chosen_backend, zcode_selection or {})
        if problem:
            die(problem)
        if zcode_selection is not None:
            chosen_backend["zcode_selection"] = zcode_selection
        # record the FULL launch binding (requested fields plus the
        # seed's current selection) for every ZCode dispatch, so a later
        # continuation rebinds exactly what this launch ran instead of picking
        # up drifted seed values.
        binding = zcode_launch_binding(chosen_backend, zcode_selection)
        if binding is None:
            die(
                "ZCode selection cannot establish the launch binding: the "
                "seed's defaultModelSelection is missing or unreadable; "
                "configure the seed's model with ZCode's own configuration "
                "format, then re-login"
            )
        chosen_backend["zcode_binding_selection"] = binding

    packet_text = packet.read_text(encoding="utf-8")
    seed_note = ""

    def prompt_for_backend(name: str) -> str:
        return packet_text + worker_timing_packet_block(
            root, run_id, policy,
            workspace_receipt=name == "codex" and not is_in_session_backend(backends[name]) and worktrees_enabled(config),
        ) + seed_note

    prompt = prompt_for_backend(chosen_name)
    run_dir = app_path(root) / "runs" / run_id
    if project is None:
        project_mode.write_legacy_output(run_dir / "packet.md", prompt, parents=True)
    stdout_path = run_dir / "stdout.log"
    stderr_path = run_dir / "stderr.log"
    run_cwd = root.resolve()
    wt_rel = ""
    wt_branch = ""
    if args.dry_run:
        if worktrees_enabled(config):
            wt_rel, wt_branch = planned_worktree(root, task, run_id)
    else:
        if seed_from:
            # the state-and-record half of seed admission runs
            # BEFORE the retry checkout exists, so a rejected retry can no
            # longer leave an owned-but-unregistered worktree behind. The
            # destination-side checks stay in apply_candidate_seed below.
            from ai_task.candidate_seed import (
                _seed_packet_note,
                apply_candidate_seed,
                preflight_candidate_seed,
            )

            try:
                preflight_candidate_seed(
                    root,
                    source_run_id=seed_from,
                    destination_task_id=task.id,
                    declared_base=args.seed_base,
                    record_version=args.seed_record,
                    state=state,
                )
            except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
                die(str(exc))
        if project is None:
            run_cwd, wt_rel, wt_branch = prepare_run_worktree(root, config, task, run_id)
        else:
            from ai_task.issuance import issue_worker

            issued = issue_worker(project, args, task_id=task.id, run_id=run_id, prompt=prompt)
            wt_rel, wt_branch = issued["worktree_path"], issued["worktree_branch"]
            run_cwd = root / wt_rel
            packet = root / issued["packet"]
        if seed_from:
            try:
                seeded = apply_candidate_seed(
                    root,
                    state=state,
                    source_run_id=seed_from,
                    destination_run_id=run_id,
                    destination_task_id=task.id,
                    destination_worktree=run_cwd,
                    destination_run_dir=run_dir,
                    declared_base=args.seed_base,
                    record_version=args.seed_record,
                    keep_ignored=list(
                        policy.get("cleanup", {}).get("keep_ignored", []) or []
                    ),
                )
            except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
                die(str(exc))
            seed_note = _seed_packet_note(seed_from, seeded)
            prompt = prompt_for_backend(chosen_name)
            project_mode.write_legacy_output(run_dir / ("seed-prompt.md" if project else "packet.md"), prompt)
            print(
                f"seed: carried preserved candidate of {seed_from} "
                f"(record {seeded['record_version']}, base {seeded['source_base']}) into {wt_rel}"
            )
    workspace = run_cwd if wt_rel else None
    command = (
        []
        if in_session
        else backend_command(
            chosen_backend, prompt, workspace=workspace, output_dir=run_dir, run_cwd=run_cwd
        )
    )

    record = {
        "id": run_id,
        "task_id": task.id,
        "task_title": task.title,
        "backend": chosen_name,
        "backend_selection": (
            "explicit --backend" if args.backend != "auto" else
            "wave pin" if state.get("pinned_backend") else
            "task Agent" if task.agent != "auto" else default_backend_order(task, policy)[1]
        ),
        "final_message": (
            str((run_dir / "final.md").relative_to(root))
            if chosen_backend.get("output_last_message_arg") else None
        ),
        # Model and effort the backend launches with: the
        # teamlead reports them per stage, and the backend name alone does not
        # say which model wrote the code.
        **backend_model_info(chosen_backend),
        "backend_reasoning": chosen_backend.get("reasoning", ""),
        # Optional authorship: who launched this run. Informational;
        # legacy records without it aggregate as "unknown".
        "operator": operator_identity(),
        "status": "dry_run" if args.dry_run else "running",
        "worker_timing_version": 1,
        "created_at": now(),
        "started_at": None if args.dry_run else now(),
        "pid": None,
        "packet": str(packet.relative_to(root)),
        "run_dir": str(run_dir.relative_to(root)),
        "stdout": str(stdout_path.relative_to(root)),
        "stderr": str(stderr_path.relative_to(root)),
        "review_gates": risk_gates(task, policy),
        "risk_confirmed": bool(args.confirm_risk),
        "worktree_path": wt_rel or None,
        "worktree_branch": wt_branch or None,
        "command": command,
        "worker_check_policy": worker_check_policy,
        "quota_required": quota_routing["quota_required"],
        "quota_available": quota_routing["quota_available"],
        "quota_reserved": False,
        "quota_blocked_reason": quota_routing["quota_blocked_reason"],
    }
    if in_session:
        record["in_session"] = True
        record["final_message"] = str((run_dir / "final.md").relative_to(root))
        # the subagent is started with the model and effort of the
        # same vendor's headless backend; worker-done records what it ran on.
        record.update(in_session_model_request(policy, chosen_name))
    if codex_model is not None:
        record["requested_model"] = codex_model
        record["requested_from"] = "--codex-model"
        if not in_session:
            record["model_source"] = "requested"
    if codex_effort:
        record["requested_effort"] = codex_effort
        record["requested_effort_from"] = "--codex-effort"
    if seed_from:
        record["seed_handoff"] = {
            "source_run_id": seed_from,
            "source_record": seeded["source_record"],
            "source_base": seeded["source_base"],
            "destination_base": seeded["destination_base"],
        }
    if devin_model is not None:
        # the caller's requested id and its source beside the
        # effective (argv-derived) model above; `status --json` already carries
        # requested_model and model_source for a run.
        record["requested_model"] = devin_model
        record["requested_from"] = "--devin-model"
        record["model_source"] = "requested"
    if zcode_selection is not None:
        # the caller's requested selection and its sources. The
        # zcode argv carries no model override, so the effective model stays
        # unknown until native evidence supplies it: a written configuration or
        # a ready login never attests provider execution, and missing or
        # ambiguous runtime evidence stays unknown. The bound selection rides
        # the run record so a native continuation retains it.
        if zcode_model is not None:
            record["requested_model"] = zcode_model
            record["requested_from"] = "--zcode-model"
            record["model_source"] = "requested"
        if zcode_effort is not None:
            record["requested_effort"] = zcode_effort
            record["requested_effort_from"] = "--zcode-effort"
        record["zcode_selection"] = zcode_selection
    if binding is not None:
        # The full launch binding rides the run record beside the requested
        # fields: requested keeps what the caller typed, selection keeps what
        # the launch actually carried. Set for every admitted managed
        # ZCode launch, canonical name or alias recipe alike.
        record["zcode_binding"] = {"selection": binding, "requested": zcode_selection}
    state.setdefault("runs", {})[run_id] = record
    if not args.dry_run:
        # Pre-run task-file snapshot for the out-of-scope edit guard.
        try:
            record["scope_guard"] = capture_scope_snapshot(run_dir, run_cwd, policy)
        except OSError as exc:
            if project is None:
                raise
            raise project_mode.LifecycleError(
                f"cannot prepare the scope snapshot for {run_id}, retain the checkout and inspect the interrupted launch"
            ) from exc
        if project is not None:
            record["task_packet_sha256"] = hashlib.sha256(packet_text.encode()).hexdigest()
        try:
            if project is None:
                register_scope_artifacts(root, state, record, policy, run_cwd)
        except (OSError, ValueError, subprocess.SubprocessError):
            # Registration is best effort; uncertain scratch remains retained.
            pass
        if wt_rel:
            # Launch baseline of the MAIN tree's tracked-dirty paths so
            # pre-existing/operator main-tree dirt is not flagged as a
            # main-checkout leak at finalize. Worktree runs only.
            record["main_tree_pre_dirty"] = sorted(main_tree_tracked_dirty(root))
        auto_log_run_start_anomalies(
            root,
            policy,
            state,
            task,
            run_id,
            chosen_name,
            confirm_risk=bool(args.confirm_risk),
        )

    if args.dry_run:
        save_state(root, state)
        print(f"Dry run prepared {run_id}")
        print(f"backend: {chosen_name}")
        print(f"selection: {record['backend_selection']}")
        if model_line_text(record):
            print(f"model: {model_line_text(record)}")
        print(f"packet: {packet.relative_to(root)}")
        if wt_rel:
            print(f"worktree: branch {wt_branch} at {wt_rel}")
        if in_session:
            print("command: none (in-session subagent)")
            if in_session_spawn_text(record):
                print(in_session_spawn_text(record))
        else:
            print("command:", " ".join(command))
        return

    for warning in delivery_health(state, [task])["warnings"]:
        if warning["task_id"] == task.id:
            print(f"Delivery warning: {warning['message']}. {warning['recommendation']}")

    acquire_task_lease(state, task.id, run_id, chosen_name)

    # Quota telemetry: capture the pre-launch quota snapshot and decide
    # whether this run is part of a parallel wave. A wave is detected when, at launch,
    # any OTHER run is already holding a quota reservation or actively running on a
    # quota-gated backend — there is no per-run usage metadata to attribute spend, so
    # such samples are flagged confidence: low. Best-effort and inert without a fresh
    # quota source (the sample then degrades to partial). The sample itself is written
    # at each terminal point below.
    telemetry_pre_quota = (
        telemetry_quota_snapshot(quota_status(root, policy))
        if is_quota_gated_backend(chosen_name, policy) else None
    )
    telemetry_sample_kind = (
        "parallel" if other_active_quota_run(state, run_id, policy) else "single"
    )

    if devin_model is not None or zcode_selection is not None:
        # Flush the requested choice before launching a real worker.
        # V2 issuance previews reject worker model options.
        print(f"model: {model_line_text(record)}", flush=True)

    class WorkerOwnershipChanged(project_mode.LifecycleError):
        """A lost admission must never trigger dispatch to another backend."""

    def save_launch() -> None:
        # A waited fallback may follow an earlier publication by many minutes.
        # Compare with the locked reader, never the controller's original view.
        if not save_state(root, state, if_current=lambda latest: not worker_ownership_hold(latest, task.id)):
            raise WorkerOwnershipChanged(f"worker ownership changed before launch of {task.id}, inspect status")

    def publish_admission() -> None:
        save_launch()
        try:
            admission.close()
        except (OSError, ValueError, project_mode.LifecycleError) as exc:
            _drop_unlaunched_detached_claim(root, run_id, task.id)
            die(f"wave admission lost before launch: {exc}")

    if args.wait:
        record["status"] = "running"
        record["attempts"] = []
        # This process is the synchronous controller of every attempt below:
        # while it is alive, a concurrent status sweep must not
        # reap the startup, fallback or finalization intervals (a dead or
        # absent attempt pid is not an orphan while the controller owns the
        # run) nor release the task lease. Every terminal save below pops the
        # field, and a controller that dies mid-run leaves a dead pid here, so
        # genuine orphan recovery keeps working.
        record["sync_controller_pid"] = os.getpid()
        publish_admission()
        attempted: set[str] = set()
        # Resume time parsed from a real Claude limit message, used to
        # set waiting_quota for repos with no fresh quota snapshot. None until a
        # Claude attempt is limited and its text carries a parseable reset hint.
        limit_resume_after: str | None = None
        while True:
            # Limit-fallback order (unchanged) plus quota-fallback candidates so a
            # Claude-quota-blocked attempt can hand off to cursor even when Claude is
            # not in cooldown.
            attempt_order = choose_backend_order(
                task, policy, args.backend, state, root, confirm_risk=args.confirm_risk
            )
            for fb in quota_fallback_candidates(
                task, policy, state, root, confirm_risk=args.confirm_risk
            ):
                if fb not in attempt_order:
                    attempt_order.append(fb)
            attempt_name = next(
                (name for name in attempt_order if name not in attempted), None
            )
            if not attempt_name:
                break
            attempted.add(attempt_name)
            attempt_backend = backends.get(attempt_name, {})
            if not attempt_backend.get("enabled", False) or not backend_available(
                attempt_backend
            ):
                continue
            attempt_binding: dict[str, Any] | None = None
            if attempt_backend.get("isolated_zcode_home"):
                # a ZCode fallback attempt dispatches the
                # SAME bound selection this run was admitted with — propagated
                # because the fallback recipe never saw the flag path — and it
                # re-validates against the current capability view instead of
                # trusting the earlier admission blindly. A non-ZCode primary
                # left no recorded binding: this attempt resolves its own full
                # selection and persists it BEFORE its child spawns, so a later
                # continuation rebinds what this attempt actually ran — never a
                # different default borrowed from the drifted seed.
                recorded = (record.get("zcode_binding") or {}).get("selection")
                if isinstance(recorded, dict) and recorded:
                    attempt_binding = recorded
                    attempt_backend = {
                        **attempt_backend,
                        "zcode_binding_selection": attempt_binding,
                    }
                    attempt_problem = zcode_selection_problem(
                        attempt_backend, attempt_binding
                    )
                else:
                    attempt_binding = zcode_launch_binding(attempt_backend, None)
                    attempt_problem = zcode_selection_problem(
                        attempt_backend, attempt_binding or {}
                    )
                    if attempt_problem is None:
                        attempt_backend = {
                            **attempt_backend,
                            "zcode_binding_selection": attempt_binding,
                        }
                        record["zcode_binding"] = {
                            "selection": attempt_binding,
                            "requested": record.get("zcode_selection"),
                            "attempt_backend": attempt_name,
                        }
                        # Durable before the child: a crash after spawn must
                        # not leave the captured session unbound.
                        save_state(root, state)
                if attempt_problem:
                    print(
                        f"backend {attempt_name} unusable: {attempt_problem}",
                        file=sys.stderr,
                    )
                    continue
            # Quota admission control for a Claude attempt: reserve the
            # pessimistic Size budget atomically before launching. If it does not fit,
            # do not launch Claude — record the block and try the next (cursor)
            # attempt. Inert (reserved=False, available=None) without a fresh source.
            if is_quota_gated_backend(attempt_name, policy):
                reservation = try_acquire_quota_reservation(
                    root, policy, task, run_id, attempt_name
                )
                record["quota_required"] = reservation["required"]
                record["quota_available"] = reservation["available"]
                record["quota_reserved"] = reservation["reserved"]
                if reservation["reserved"]:
                    state.setdefault("quota_reservations", {})[run_id] = {
                        "run_id": run_id,
                        "task_id": task.id,
                        "size": task.size,
                        "backend": attempt_name,
                        "percentage": reservation["required"],
                        "created_at": now(),
                    }
                elif reservation["blocked_reason"] is not None:
                    record["quota_blocked_reason"] = reservation["blocked_reason"]
                    save_state(root, state)
                    continue
            attempt_stdout = run_dir / f"{attempt_name}-stdout.log"
            attempt_stderr = run_dir / f"{attempt_name}-stderr.log"
            attempt_prompt = prompt_for_backend(attempt_name)
            attempt_command = backend_command(
                attempt_backend, attempt_prompt, workspace=workspace, output_dir=run_dir,
                run_cwd=run_cwd,
            )
            sup = supervision_config(policy)
            stall_timeout = int(sup.get("stall_timeout_seconds", 0) or 0)
            auto_stop = bool(sup.get("auto_stop_on_stall", False))

            attempt_identity = {
                "backend": attempt_name,
                "command": attempt_command,
                "stdout": str(attempt_stdout.relative_to(root)),
                "stderr": str(attempt_stderr.relative_to(root)),
                **backend_model_info(attempt_backend),
            }

            attempt_spawned = False

            def capture_pid(pid: int, identity: dict[str, Any] = attempt_identity) -> None:
                # Persist the backend child pid so status/pid_alive and the orphan
                # reaper reflect reality if this --wait supervisor is killed mid-run.
                # The record stays "running" until the attempt exits.
                nonlocal attempt_spawned
                attempt_spawned = True
                record.update(identity)
                record["pid"] = pid
                bind_claude_process(record, pid)
                save_state(root, state)

            attempt_env: dict[str, str] | None = None
            prepared_stdout: IO[Any] | None = None
            prepared_stderr: IO[Any] | None = None
            attempt_baseline: dict[str, Any] | None = None
            attempt_started = now()
            try:
                # All fallible local preparation finishes before the child is
                # spawned: a failed environment build, attempt-log open or
                # native-baseline read/publish gets the same terminal
                # compensation as an unusable backend — this attempt releases
                # its quota reservation and hands the work to the next
                # candidate, never an orphan RUNNING record, lease or copied
                # credential namespace. A succeeded
                # environment build is its caller's credential responsibility:
                # the builder only self-compensates its OWN failures.
                attempt_env = backend_env(attempt_backend, root=root, run_dir=run_dir)
                prepared_stdout, prepared_stderr = project_mode.prepare_backend_logs(
                    run_cwd, attempt_stdout, attempt_stderr, defer=True,
                )
                if project is None:
                    project_mode.write_legacy_output(run_dir / "packet.md", attempt_prompt)
                elif attempt_prompt != prompt:
                    project_mode.write_legacy_output(run_dir / f"attempt-{len(attempted)}.md", attempt_prompt)
                attempt_command = prepare_claude_attempt(
                    record, attempt_name, attempt_command, run_cwd, attempt_env,
                )
                attempt_identity["command"] = attempt_command
                if attempt_backend.get("isolated_zcode_home"):
                    # the run-owned isolated home and its
                    # marker now exist — watermark the native database's turn
                    # and trace identities durably BEFORE this exact child
                    # launches. Only turns the baseline does not already name
                    # may later import as THIS attempt's work; an unreadable or
                    # oversized database stays an explicit incomplete baseline,
                    # never verified empty — the helper's ordinary incomplete
                    # result is unknown evidence, not a launch gate.
                    attempt_baseline = zcode_native_db_baseline(root, record)
                    record["native_db_baseline"] = attempt_baseline
                else:
                    # The baseline belongs to the invocation that took it: a
                    # non-native attempt never inherits a prior attempt's
                    # watermark.
                    record.pop("native_db_baseline", None)
                # publish the complete current invocation — exact
                # backend, command, streams, model binding, baseline and start
                # timing — in one durable write BEFORE the child exists. The
                # pid callback then only adds the pid to this same invocation,
                # so controller loss before or after it leaves a truthful
                # claim for orphan recovery.
                record.update(attempt_identity)
                record["worker_started_at"] = attempt_started
                record["pid"] = None
                save_launch()
            except (OSError, ValueError, KeyError, TypeError, project_mode.LifecycleError, KeyboardInterrupt) as exc:
                for stream in (prepared_stdout, prepared_stderr):
                    if stream is not None:
                        stream.close()
                if attempt_env is not None:
                    cleanup_zcode_home(root, record)
                if isinstance(exc, (KeyboardInterrupt, WorkerOwnershipChanged)):
                    # Neither a lost claim nor an operator interrupt is a
                    # provider fault. No fallback may run behind either.
                    record["status"] = "stopped"
                    record["status_note"] = (
                        str(exc) if isinstance(exc, WorkerOwnershipChanged) else
                        "stopped: operator interrupt during pre-dispatch "
                        "preparation; no backend child was launched"
                    )
                    record["finished_at"] = now()
                    record.pop("sync_controller_pid", None)
                    if state.get("leases", {}).get(task.id, {}).get("run_id") == run_id:
                        release_task_lease(state, task.id)
                    release_quota_reservation(state, run_id)
                    save_state(root, state)
                    if isinstance(exc, WorkerOwnershipChanged):
                        die(str(exc))
                    raise
                if is_quota_gated_backend(attempt_name, policy):
                    release_quota_reservation(state, run_id)
                    save_state(root, state)
                print(
                    f"backend {attempt_name} unusable: local environment "
                    f"preparation failed before dispatch: {exc}",
                    file=sys.stderr,
                )
                continue
            try:
                # The spawn is the boundary: a failure before Popen returns is
                # never-started preparation and compensates exactly like the
                # block above; once the child exists (on_start observed it),
                # its faults belong to the existing started-child recovery,
                # not to a never-started rewrite.
                if stall_timeout > 0:
                    completed = wait_subprocess_with_supervision(
                        attempt_command,
                        cwd=run_cwd,
                        prompt_input=backend_input(attempt_backend, attempt_prompt),
                        stdout_path=attempt_stdout,
                        stderr_path=attempt_stderr,
                        policy=policy,
                        stall_timeout=stall_timeout,
                        auto_stop=auto_stop,
                        env=attempt_env,
                        on_start=capture_pid,
                        prepared_stdout=prepared_stdout,
                        prepared_stderr=prepared_stderr,
                        truncate_prepared=True,
                    )
                else:
                    completed = run_attempt_capturing_pid(
                        attempt_command,
                        cwd=run_cwd,
                        prompt_input=backend_input(attempt_backend, attempt_prompt),
                        stdout_path=attempt_stdout,
                        stderr_path=attempt_stderr,
                        env=attempt_env,
                        on_start=capture_pid,
                        prepared_stdout=prepared_stdout,
                        prepared_stderr=prepared_stderr,
                        truncate_prepared=True,
                    )
            except (OSError, ValueError, project_mode.LifecycleError) as exc:
                if attempt_spawned:
                    raise
                # The child never started. Compensate like a refused local preparation.
                if attempt_env is not None:
                    cleanup_zcode_home(root, record)
                if is_quota_gated_backend(attempt_name, policy):
                    release_quota_reservation(state, run_id)
                    save_state(root, state)
                print(
                    f"backend {attempt_name} unusable: launch failed before "
                    f"dispatch: {exc}",
                    file=sys.stderr,
                )
                continue
            except KeyboardInterrupt:
                if attempt_spawned:
                    raise
                # Interrupt between the durable publish and the child's
                # existence: same honest terminal cancellation as an interrupt
                # during preparation — nothing ever ran.
                if attempt_env is not None:
                    cleanup_zcode_home(root, record)
                record["status"] = "stopped"
                record["status_note"] = (
                    "stopped: operator interrupt after launch publication; "
                    "no backend child was launched"
                )
                record["finished_at"] = now()
                release_task_lease(state, task.id)
                release_quota_reservation(state, run_id)
                record.pop("sync_controller_pid", None)
                save_state(root, state)
                raise
            finally:
                # The CLI still owns both unbuffered logs if the runner refused them.
                for stream in (prepared_stdout, prepared_stderr):
                    if stream is not None and not stream.closed:
                        stream.close()
            attempt_finished = now()
            record.pop(CLAUDE_ATTEMPT_BINDING, None)
            # A fallback may use another ZCode account/recipe in this same run.
            # No mutable home or copied credential survives the completed child.
            cleanup_zcode_home(root, record)
            log_text = ""
            for path in (attempt_stdout, attempt_stderr):
                log_text += path.read_text(encoding="utf-8", errors="replace")[-8000:]
            stderr_text = attempt_stderr.read_text(
                encoding="utf-8", errors="replace"
            )[-8000:]
            # Provider terminal error envelope: today the Devin
            # empty_response. It is a stderr signal, so the classifier sees the
            # attempt's stderr only — stdout that prints the same signature is
            # not the provider's report. Additive evidence on a nonzero exit,
            # and a retryable hint never triggers an automatic retry.
            provider_error = (
                detect_provider_error(stderr_text, attempt_backend)
                if completed.returncode != 0
                else None
            )
            # A recognized provider envelope is the authoritative terminal
            # report of this attempt: quota and auth patterns then count only
            # when stderr carries them too. Ordinary worker stdout ("429 tests
            # passed", a test "for not logged in users") must not invent a
            # cooldown or a credential-dead reroute; with no envelope the merged
            # log classifies exactly as before.
            classification_text = stderr_text if provider_error else log_text
            provider_quota = recognized_quota(provider_error)
            limited = (
                completed.returncode != 0 or not attempt_backend.get("limit_requires_error")
            ) and (
                detect_limit(classification_text, attempt_backend)
                or provider_quota
            )
            stalled = completed.returncode == 124
            blocked = detect_blocked(log_text, policy)
            # Credential-dead attempt: gated on a nonzero exit so a
            # run that merely mentions authentication while succeeding is never
            # reclassified. Not a task failure — the backend cannot work here.
            auth_failed = completed.returncode != 0 and detect_auth_failure(
                classification_text, attempt_backend
            )
            if provider_quota and auth_failed:
                limited = False
            record["attempts"].append(
                {
                    "backend": attempt_name,
                    **backend_model_info(attempt_backend),
                    # Per-attempt provenance: the full selection this attempt
                    # actually ran; absent for non-ZCode attempts.
                    **({"zcode_binding": attempt_binding} if attempt_binding else {}),
                    # The pre-launch native baseline bound to THIS attempt, so
                    # capture never relabels an earlier turn as its work.
                    **(
                        {"native_db_baseline": attempt_baseline}
                        if attempt_baseline is not None
                        else {}
                    ),
                    "command": attempt_command,
                    "exit_code": completed.returncode,
                    "limited": limited,
                    "stalled": stalled,
                    "blocked_on_user": blocked,
                    "auth_failed": auth_failed,
                    "provider_error": provider_error,
                    "stdout": str(attempt_stdout.relative_to(root)),
                    "stderr": str(attempt_stderr.relative_to(root)),
                    "started_at": attempt_started,
                    "finished_at": attempt_finished,
                }
            )
            # bind the owned native session identity before the
            # usage capture, so an attempt that ended without a final JSON can
            # still attribute its native database evidence to the exact session.
            from ai_task.sessions import capture_provider_session

            capture_provider_session(
                root, record, attempt_backend,
                preserve_bound=bool(record.get("native_resume_attempt")),
            )
            capture_worker_usage(root, record, attempt_backend, record["attempts"][-1])
            if stalled:
                record["status_note"] = (
                    "stalled: auto-stopped after stall_timeout_seconds"
                )
                if auto_stop:
                    record["status"] = "failed"
                    apply_scope_guard_at_finalize(root, policy, state, record)
                    release_quota_reservation(state, run_id)
                    record["finished_at"] = now()
                    record["exit_code"] = completed.returncode
                    # Quota telemetry: a stalled, auto-stopped run still
                    # consumed budget; record it with the stalled signal.
                    record_quota_telemetry(
                        root=root,
                        policy=policy,
                        run=record,
                        task=task,
                        backend=attempt_name,
                        backend_config=attempt_backend,
                        pre_quota=telemetry_pre_quota,
                        exit_status="failed",
                        stalled=True,
                        sample_kind=telemetry_sample_kind,
                        run_cwd=run_cwd,
                    )
                    # Terminal-without-verdict: a stalled+auto-stopped
                    # run never reaches `verdict`, so this is its only outcome ping.
                    notify_run_outcome(root, state, record)
                    record.pop("sync_controller_pid", None)
                    save_state(root, state)
                    die(record["status_note"])
            if limited:
                set_backend_cooldown(
                    state,
                    attempt_name,
                    policy,
                    "limit detected during waited run",
                    run_id,
                    from_active_attempt=True,
                )
                # Claude hit its limit — free its quota reservation before falling
                # back so the budget is available to other parallel runs.
                if is_quota_gated_backend(attempt_name, policy):
                    release_quota_reservation(state, run_id)
                    # Parse a reset hint from the limit text so a no-fallback outcome
                    # can become waiting_quota even with no quota snapshot.
                    parsed_resume = parse_limit_reset_after(log_text, policy)
                    if parsed_resume is not None:
                        limit_resume_after = parsed_resume
                    # Quota telemetry: a limited Claude attempt is a
                    # real sample (it consumed budget up to the limit). Record it now
                    # because the run may finish on a non-Claude fallback that is not
                    # otherwise sampled. exit_status=limited marks the limit signal.
                    record_quota_telemetry(
                        root=root,
                        policy=policy,
                        run={**record, "exit_code": completed.returncode},
                        task=task,
                        backend=attempt_name,
                        backend_config=attempt_backend,
                        pre_quota=telemetry_pre_quota,
                        exit_status="limited",
                        limited=True,
                        sample_kind=telemetry_sample_kind,
                        run_cwd=run_cwd,
                    )
                # The attempt has ended and the controller owns the run until
                # the next attempt publishes its own pid: the dead child pid
                # must not be observable as the run's live attempt.
                record["pid"] = None
                save_state(root, state)
                if provider_quota:
                    # Preserve the exhausted ZCode candidate as the terminal
                    # attempt. An earlier Claude reset cannot resume it.
                    record["exit_code"] = completed.returncode
                    limit_resume_after = None
                    break
                next_name = next(
                    (name for name in attempt_order if name not in attempted), None
                )
                if next_name:
                    auto_log_limit_fallback_switch(
                        root,
                        policy,
                        state,
                        task,
                        run_id,
                        from_backend=attempt_name,
                        to_backend=next_name,
                        limit_detected=True,
                    )
                continue
            if auth_failed:
                # Credential-dead attempt: remember the backend as
                # unusable, hand the work to the next backend in the chain, and
                # do NOT let this count as a task failure. An untyped limit
                # still takes precedence here because it implies authentication.
                auth_reason = auth_failure_reason(
                    attempt_name, attempt_backend, classification_text
                )
                mark_backend_credential_dead(
                    state, attempt_name, attempt_backend, auth_reason, run_id
                )
                # The attempt did zero work; free any budget it reserved so a
                # peer run can use it (mirrors the limit path).
                if is_quota_gated_backend(attempt_name, policy):
                    release_quota_reservation(state, run_id)
                # Same controller-owned interval as the limit branch above.
                record["pid"] = None
                save_state(root, state)
                # Recompute the chain AFTER the mark: marking a primary
                # credential-dead is what opens the fallback order, so the stale
                # pre-mark list would under-report the backend that actually
                # picks the work up (and mislabel the journal row).
                next_name = next(
                    (
                        name
                        for name in choose_backend_order(
                            task,
                            policy,
                            args.backend,
                            state,
                            root,
                            confirm_risk=args.confirm_risk,
                        )
                        if name not in attempted
                    ),
                    None,
                )
                print(f"backend unusable: {auth_reason}", file=sys.stderr)
                if next_name:
                    print(f"falling through to backend: {next_name}", file=sys.stderr)
                auto_log_credential_dead_fallback(
                    root,
                    policy,
                    state,
                    task,
                    run_id,
                    from_backend=attempt_name,
                    to_backend=next_name or "",
                    reason=auth_reason,
                )
                continue
            record["backend"] = attempt_name
            record.update(backend_model_info(attempt_backend))
            record["final_message"] = (
                str((run_dir / "final.md").relative_to(root))
                if attempt_backend.get("output_last_message_arg") else None
            )
            record["command"] = attempt_command
            record["stdout"] = str(attempt_stdout.relative_to(root))
            record["stderr"] = str(attempt_stderr.relative_to(root))
            record["exit_code"] = completed.returncode
            receipt = now()
            record["worker_started_at"] = record["attempts"][0]["started_at"]
            record["worker_result_at"] = attempt_finished
            record["worker_receipt_at"] = receipt
            record.setdefault("delivery_events", {})["handoff:run-wait"] = {
                "kind": "handoff",
                "event_id": "run-wait",
                "action": "observed",
                "at": receipt,
                "sha": None,
            }
            record["finished_at"] = receipt
            if completed.returncode == 0:
                # A clean attempt proves the credentials work.
                clear_backend_credentials(state, attempt_name)
            apply_supervision(record, root, policy, backends)
            record["status"] = "needs_review" if completed.returncode == 0 else "failed"
            if provider_error and record["status"] == "failed" and not stalled:
                # Bounded provider-error evidence: the run keeps
                # its real exit code and `failed` status — the attempt may have
                # produced a usable candidate, so nothing claims "no work".
                record["provider_error"] = {
                    **provider_error,
                    "exit_code": completed.returncode,
                    "stderr": str(attempt_stderr.relative_to(root)),
                }
                record["status_note"] = provider_error_note(
                    attempt_name, provider_error, completed.returncode
                )
            if completed.returncode == 0:
                # The worker-done report of a schema backend.
                apply_worker_report(
                    root, state, record, attempt_name, attempt_backend, policy
                )
            # Out-of-scope backlog edit guard at finalize.
            apply_scope_guard_at_finalize(root, policy, state, record)
            # Main-checkout leak guard: hard-fail if this worktree-isolated run
            # left NEW tracked edits on the MAIN checkout.
            enforce_main_tree_clean_at_finalize(
                root, state, policy, record, fatal=True
            )
            release_task_lease(state, task.id)
            release_quota_reservation(state, run_id)
            # Terminal-without-verdict: only the `failed` outcome is
            # terminal here — `needs_review` proceeds to verify/verdict and pings
            # later from verdict_cmd, so it must NOT ping now.
            if record["status"] == "failed":
                notify_run_outcome(root, state, record)
            # Terminal: the synchronous controller no longer owns the run.
            record.pop("sync_controller_pid", None)
            save_state(root, state)
            # Quota telemetry: record the completed run. Best-effort and
            # only sampled for quota-gated (Claude) backends — a cursor fallback that
            # finished after Claude was limited is recorded under the Claude limit
            # terminal above, not here.
            record_quota_telemetry(
                root=root,
                policy=policy,
                run=record,
                task=task,
                backend=attempt_name,
                backend_config=attempt_backend,
                pre_quota=telemetry_pre_quota,
                exit_status=record["status"],
                limited=limited,
                stalled=stalled,
                sample_kind=telemetry_sample_kind,
                run_cwd=run_cwd,
            )
            print(f"Finished {run_id}")
            print(f"backend: {attempt_name}")
            if model_line_text(record):
                print(f"model: {model_line_text(record)}")
            print(f"status: {record['status']}")
            scope_edits = record.get("out_of_scope_edits") or []
            if scope_edits:
                print(
                    f"out_of_scope_edits: {len(scope_edits)} backlog edit(s) outside "
                    f"{task.id}'s own task block — see `ai-task status --json --current-attempt` before merge-back"
                )
            sensitive_edits = record.get("sensitive_file_edits") or []
            if sensitive_edits:
                print(
                    f"sensitive_file_edits: {len(sensitive_edits)} control-file "
                    "edit(s) (.gitmodules / .ai-task config or policies) — see "
                    "`ai-task status --json --current-attempt` before merge-back"
                )
            if wt_rel:
                print(f"worktree: {wt_rel} (branch {wt_branch})")
            return
        record["finished_at"] = now()
        terminal_attempt = record["attempts"][-1] if record["attempts"] else {}
        terminal_provider_error = terminal_attempt.get("provider_error") or {}
        terminal_provider_quota = terminal_attempt.get("limited") and recognized_quota(
            terminal_provider_error
        )
        quota_blocked_terminal = bool(
            not record["attempts"] and record.get("quota_blocked_reason")
        )
        # Chain exhausted with a credential-dead backend in it: every
        # attempt was either unauthenticated or rate-limited, so nothing ran and the
        # task did not fail. Requires at least one auth failure — an all-limited run
        # keeps its existing waiting_quota/failed handling below.
        credential_dead_terminal = bool(record["attempts"]) and (
            any(attempt.get("auth_failed") for attempt in record["attempts"])
            and all(
                attempt.get("auth_failed") or attempt.get("limited")
                for attempt in record["attempts"]
            )
        )
        # Earliest safe resume time: a fresh quota snapshot's reset (preferred) or a
        # reset hint parsed from the Claude limit text. When one exists
        # and auto-resume is enabled, this is a recoverable wait, not a terminal
        # block/failure — record waiting_quota so wait-runs --resume-on-quota can
        # re-launch the same packet after reset (and limit-pattern cooldowns still
        # apply for repos with no quota snapshot).
        snapshot_resume, snapshot_window = (
            quota_resume_after_from_status(quota_status(root, policy), policy)
            if quota_blocked_terminal or limit_resume_after is not None else (None, None)
        )
        resume_after = snapshot_resume or limit_resume_after
        resume_window = snapshot_window or ("five_hour" if limit_resume_after else None)
        if (
            quota_resume_max_attempts(policy) > 0
            and resume_after is not None
            and (quota_blocked_terminal or limit_resume_after is not None)
        ):
            if quota_blocked_terminal:
                reason = (
                    f"quota reservation did not fit (required "
                    f"{record.get('quota_required')}% > available "
                    f"{record.get('quota_available')}%, {record.get('quota_blocked_reason')})"
                )
            else:
                reason = "Claude reported a usage limit on every waited attempt"
            status_note = (
                f"waiting_quota: {reason}; auto-resume after {resume_after} — "
                "active wait state, not a failed verdict"
            )
            mark_run_waiting_quota(
                root,
                state,
                policy,
                record,
                task,
                reason=reason,
                resume_after=resume_after,
                quota_window=resume_window,
                status_note=status_note,
            )
            record_quota_telemetry(
                root=root,
                policy=policy,
                run=record,
                task=task,
                backend=chosen_name,
                backend_config=chosen_backend,
                pre_quota=telemetry_pre_quota,
                exit_status="waiting_quota",
                blocked_reason=record.get("quota_blocked_reason"),
                limited=limit_resume_after is not None,
                sample_kind=telemetry_sample_kind,
                capture_post=False,
                capture_diffstat=False,
            )
            # Terminal (waiting_quota): release controller ownership; the
            # later resume publishes its own.
            record.pop("sync_controller_pid", None)
            save_state(root, state)
            die(str(record["status_note"]))
        if quota_blocked_terminal:
            # No attempt ran because Claude was quota-blocked and no fallback was
            # allowed/available, and no resume time is derivable. This is admission
            # control, not failed work: surface it as quota-blocked so
            # the teamlead waits, raises budget, or enables a fallback.
            record["status"] = "quota_blocked"
            record["status_note"] = (
                f"quota-blocked: required {record.get('quota_required')}% > available "
                f"{record.get('quota_available')}% "
                f"({record.get('quota_blocked_reason')}); not failed work — wait for "
                "the window to reset, raise budget, or allow a non-Claude fallback"
            )
        elif terminal_provider_quota or (
            record["attempts"]
            and all(
                attempt.get("limited") and (
                    backends.get(attempt["backend"], {}).get("limit_unavailable")
                    or Path(str(backends.get(attempt["backend"], {}).get("command", ""))).name == "codex"
                )
                for attempt in record["attempts"]
            )
        ):
            record["status"] = "quota_blocked"
            quota_note = (
                f"{'Codex' if record['attempts'][-1]['backend'] == 'codex' else record['attempts'][-1]['backend']} "
                "usage limit; backend cooldown active. Wait for backend availability "
                "or explicitly choose another backend. No task failure consumed."
            )
            # Keep the terminal attempt's diagnosis on the run for status
            # and history. The backend still owns the cooldown.
            if terminal_provider_quota:
                record["provider_error"] = {
                    **terminal_provider_error,
                    "exit_code": terminal_attempt["exit_code"],
                    "stderr": terminal_attempt["stderr"],
                }
                quota_note += (
                    f" Provider code {terminal_provider_error.get('code')}: "
                    f"{terminal_provider_error.get('message')}."
                )
                if terminal_provider_error.get("reset"):
                    quota_note += (
                        f" Provider-reported reset {terminal_provider_error['reset']} "
                        f"(timezone {terminal_provider_error.get('reset_timezone', 'UNKNOWN')}); "
                        "the backend cooldown follows its own authority."
                    )
            record["status_note"] = quota_note
        elif credential_dead_terminal:
            # Every backend in the chain was unauthenticated (or rate-limited) and
            # the chain is now exhausted. Refuse with the operator
            # fix — this is configuration, not a failed task, so it must not read
            # as one or consume the task's attempt budget.
            dead = [
                str(attempt.get("backend", ""))
                for attempt in record["attempts"]
                if attempt.get("auth_failed")
            ]
            fixes = "; ".join(
                dict.fromkeys(
                    f"{name}: "
                    f"{(backend_credential_dead(state, name) or {}).get('fix') or backend_auth_fix(backends.get(name, {}))}"
                    for name in dead
                    if name
                )
            )
            record["status"] = "backend_unusable"
            record["backend_unusable_reason"] = fixes
            record["status_note"] = (
                f"backend-unusable: no usable backend left in the chain — "
                f"{', '.join(dead)} not authenticated on this host; not failed work "
                f"and no task attempt consumed. Fix: {fixes}"
            )
        else:
            record["status"] = "failed"
            record["status_note"] = (
                "all available waited attempts were limited or unavailable"
            )
        # Limited attempts may have left partial edits behind.
        apply_scope_guard_at_finalize(root, policy, state, record)
        release_task_lease(state, task.id)
        release_quota_reservation(state, run_id)
        # Record admission blocks as partial samples. An earlier Claude attempt
        # already has its own sample when the run ends on a ZCode quota envelope.
        if record["status"] == "quota_blocked" and not terminal_provider_quota:
            record_quota_telemetry(
                root=root,
                policy=policy,
                run=record,
                task=task,
                backend=chosen_name,
                backend_config=chosen_backend,
                pre_quota=telemetry_pre_quota,
                exit_status="quota_blocked",
                blocked_reason=record.get("quota_blocked_reason"),
                sample_kind=telemetry_sample_kind,
                capture_post=False,
                capture_diffstat=False,
            )
        # Terminal-without-verdict: ping the `failed` outcome, and
        # `backend_unusable` — it is not a failure, but nothing resumes it either
        # (an operator must authenticate), so this is its only outcome ping.
        # `quota_blocked` still must NOT ping — it resumes (waiting_quota / re-run).
        if record["status"] in {"failed", "backend_unusable"}:
            notify_run_outcome(root, state, record)
        # Terminal: the synchronous controller no longer owns the run.
        record.pop("sync_controller_pid", None)
        save_state(root, state)
        die(str(record["status_note"]))

    # Background (detached) launch. Atomically reserve quota for a Claude launch
    # under the state lock — the authoritative overbook check. If the
    # budget was consumed by a peer since the routing gate, release the lease and
    # block rather than overbook. Inert without a fresh quota source.
    if is_quota_gated_backend(chosen_name, policy):
        reservation = try_acquire_quota_reservation(
            root, policy, task, run_id, chosen_name
        )
        record["quota_required"] = reservation["required"]
        record["quota_available"] = reservation["available"]
        record["quota_reserved"] = reservation["reserved"]
        if reservation["reserved"]:
            state.setdefault("quota_reservations", {})[run_id] = {
                "run_id": run_id,
                "task_id": task.id,
                "size": task.size,
                "backend": chosen_name,
                "percentage": reservation["required"],
                "created_at": now(),
            }
        elif reservation["blocked_reason"] is not None:
            record["quota_blocked_reason"] = reservation["blocked_reason"]
            # A derivable reset time + enabled auto-resume makes this a recoverable
            # wait (waiting_quota), so wait-runs --resume-on-quota can re-launch this
            # detached run after reset; the lease is retained for that re-launch.
            # Otherwise it stays quota_blocked.
            snapshot_resume, snapshot_window = quota_resume_after_from_status(
                quota_status(root, policy), policy
            )
            if (
                quota_resume_max_attempts(policy) > 0
                and snapshot_resume is not None
                and not in_session
            ):
                reason = (
                    f"quota reservation did not fit (required "
                    f"{reservation['required']}% > available "
                    f"{reservation['available']}%, {reservation['blocked_reason']})"
                )
                status_note = (
                    f"waiting_quota: {reason}; auto-resume after {snapshot_resume} — "
                    "active wait state, not a failed verdict"
                )
                mark_run_waiting_quota(
                    root,
                    state,
                    policy,
                    record,
                    task,
                    reason=reason,
                    resume_after=snapshot_resume,
                    quota_window=snapshot_window,
                    status_note=status_note,
                )
                record_quota_telemetry(
                    root=root,
                    policy=policy,
                    run=record,
                    task=task,
                    backend=chosen_name,
                    backend_config=chosen_backend,
                    pre_quota=telemetry_pre_quota,
                    exit_status="waiting_quota",
                    blocked_reason=reservation["blocked_reason"],
                    sample_kind=telemetry_sample_kind,
                    capture_post=False,
                    capture_diffstat=False,
                )
                save_state(root, state)
                die(str(record["status_note"]))
            record["status"] = "quota_blocked"
            record["status_note"] = (
                f"quota-blocked: required {reservation['required']}% > available "
                f"{reservation['available']}% ({reservation['blocked_reason']}); "
                "not failed work — wait, raise budget, or allow a non-Claude fallback"
            )
            release_task_lease(state, task.id)
            # Quota telemetry: partial sample for a detached launch that
            # was admission-control blocked before it could start (no post/diffstat).
            record_quota_telemetry(
                root=root,
                policy=policy,
                run=record,
                task=task,
                backend=chosen_name,
                backend_config=chosen_backend,
                pre_quota=telemetry_pre_quota,
                exit_status="quota_blocked",
                blocked_reason=reservation["blocked_reason"],
                sample_kind=telemetry_sample_kind,
                capture_post=False,
                capture_diffstat=False,
            )
            save_state(root, state)
            die(str(record["status_note"]))

    if in_session:
        record["status_note"] = (
            "awaiting in-session worker: hand the run's packet to a fresh subagent "
            "working in the run's worktree, then record its outcome with worker-done"
        )
        record["telemetry_pre_quota"] = telemetry_pre_quota
        record["telemetry_sample_kind"] = telemetry_sample_kind
        record["telemetry_size"] = task.size
        try:
            publish_admission()
        except OSError as exc:
            if project is None:
                raise
            raise project_mode.LifecycleError(
                f"cannot confirm in-session launch {run_id}, retain the checkout and inspect status before retrying"
            ) from exc
        record_quota_telemetry(
            root=root,
            policy=policy,
            run=record,
            task=task,
            backend=chosen_name,
            backend_config=chosen_backend,
            pre_quota=telemetry_pre_quota,
            exit_status="launched",
            sample_kind=telemetry_sample_kind,
            capture_post=False,
            capture_diffstat=False,
        )
        print(f"Started {run_id}")
        print(f"backend: {chosen_name} (in-session; no process launched)")
        print(f"packet: {run_dir / 'packet.md'}")
        print(f"workdir: {run_cwd}")
        if wt_rel:
            print(f"worktree: {wt_rel} (branch {wt_branch})")
        print(f"final answer: {root / record['final_message']}")
        if in_session_spawn_text(record):
            print(in_session_spawn_text(record))
        agent_hint = " --agent-id <agentId>" if chosen_name == "claude_subagent" else ""
        print(
            f"next: run `ai-task worker-event {run_id} launch`, then start the "
            "fresh subagent"
        )
        print(
            f"after its answer: run `ai-task worker-event {run_id} result`, then "
            f"`ai-task worker-done {run_id} --outcome success"
            f"{agent_hint} --final-file <path>`"
        )
        print(
            f"For a task failure use --outcome failure. While working use `ai-task worker-event {run_id} progress`. "
            "After a confirmed stop use --outcome partial --worker-stopped for recovery, "
            "or --outcome limited --worker-stopped --limit-signal rate_limit "
            "only for a provider rate limit (use quota_exhausted for exhausted quota)."
        )
        return

    prompt_input = backend_input(chosen_backend, prompt)
    stdin = subprocess.PIPE if prompt_input is not None else None
    # Capture the real backend exit code for this detached run. Once we
    # return the child reparents to init, so no ai-task process can waitpid it — its
    # completion is observed only by the orphan reaper, which previously defaulted
    # every clean detached run to needs_recovery/exit_code unknown. On POSIX, wrap the
    # backend in a tiny shell that writes its exit code to an `exit_status` sidecar in
    # the run dir before exiting; the reaper reads it to finalize needs_review (0) /
    # failed (nonzero) with the true code. The wrapper writes THEN exits, so a gone
    # pid guarantees the sidecar is already flushed (no race). Windows keeps the raw
    # command and no sidecar, so the reaper falls back to needs_recovery there.
    exit_status_path: Path | None = None
    if os.name != "nt":
        exit_status_path = run_dir / "exit_status"
    detached_env: dict[str, str] | None = None
    detached_stdout: Any = None
    detached_stderr: Any = None
    process: subprocess.Popen[bytes] | None = None
    try:
        # All fallible local preparation finishes before the run is
        # published: a failed environment build, log open or native-baseline
        # read leaves no durable record, no lease and no copied credential
        # namespace. A succeeded environment build is this
        # owner's credential responsibility — the builder only
        # self-compensates its OWN failures — and an operator interrupt
        # propagates after the same compensation.
        detached_env = backend_env(chosen_backend, root=root, run_dir=run_dir)
        detached_stdout, detached_stderr = project_mode.prepare_backend_logs(
            run_cwd, stdout_path, stderr_path, defer=True,
        )
        command = prepare_claude_attempt(
            record, chosen_name, command, run_cwd, detached_env,
            detached=exit_status_path is not None,
        )
        record["command"] = command
        launch_command = command
        if exit_status_path is not None:
            launch_command = [
                "/bin/sh",
                "-c",
                'rc=0; "$@" || rc=$?; printf %s "$rc" > "$0"; exit "$rc"',
                str(exit_status_path),
                *command,
            ]
        if chosen_backend.get("isolated_zcode_home"):
            # watermark the run-owned native database
            # after its isolated home and marker exist, and persist it durably
            # BEFORE this exact child launches — detached, stopped and error
            # finalization all read this same baseline when attributing turns.
            # An unreadable or oversized database stays an explicit incomplete
            # baseline, never verified empty — the helper's ordinary
            # incomplete result is unknown evidence, not a launch gate.
            record["native_db_baseline"] = zcode_native_db_baseline(root, record)
        # ONE durable publish of the complete claim while the
        # child still does not exist — backend/command/streams and the task
        # lease are already on the record; add the detached/sidecar metadata
        # the orphan reaper needs, the pre-launch quota snapshot
        # and the launch timing. The post-spawn write then only adds the pid.
        record["worker_started_at"] = now()
        # Mark the run detached so the reaper knows to read the sidecar and
        # stop/pause/resume signal the wrapper's process group (its recorded
        # pid is the shell).
        record["detached"] = True
        if exit_status_path is not None:
            record["exit_status_path"] = str(exit_status_path.relative_to(root))
        # Persist the pre-launch quota snapshot, wave classification, and Size
        # on the run record so the orphan reaper can pair them with the post
        # snapshot it takes when it observes this detached run finish,
        # finalizing a high-confidence cost sample. Only
        # meaningful for quota-gated launches; harmless otherwise.
        record["telemetry_pre_quota"] = telemetry_pre_quota
        record["telemetry_sample_kind"] = telemetry_sample_kind
        record["telemetry_size"] = task.size
        save_launch()
        with detached_stdout as stdout, detached_stderr as stderr:
            project_mode.admit_backend_logs(run_cwd, stdout_path, stderr_path, stdout, stderr)
            check_admission()
            process = subprocess.Popen(
                launch_command,
                cwd=run_cwd,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                start_new_session=(os.name != "nt"),
                env=detached_env,
            )
            # The pid joins the already-published invocation immediately, so
            # an orphan reaper can tell this live child apart from a stale one.
            record["pid"] = process.pid
            bind_claude_process(record, process.pid)
            save_state(root, state)
            admission.close()
            if prompt_input is not None and process.stdin is not None:
                process.stdin.write(prompt_input.encode("utf-8"))
                process.stdin.close()
    except (OSError, ValueError, KeyError, TypeError, project_mode.LifecycleError) as exc:
        if process is not None:
            # A spawned child's fault is started-child recovery, never a
            # never-started rewrite; keep its pid durable if the earlier
            # publish was the failing call.
            try:
                save_state(root, state)
            except OSError:
                pass
            raise
        for stream in (detached_stdout, detached_stderr):
            if stream is not None:
                stream.close()
        if detached_env is not None:
            cleanup_zcode_home(root, record)
        _drop_unlaunched_detached_claim(root, run_id, task.id)
        die(str(exc))
    except KeyboardInterrupt:
        if process is not None:
            raise
        for stream in (detached_stdout, detached_stderr):
            if stream is not None:
                stream.close()
        if detached_env is not None:
            cleanup_zcode_home(root, record)
        _drop_unlaunched_detached_claim(root, run_id, task.id)
        raise
    # Quota telemetry: a detached run is still in flight, so its
    # post-launch quota delta and diffstat are not yet known — record a partial
    # launch sample (pre snapshot + reservation) marked lifecycle=launched. The
    # authoritative completion sample (pre+post) is written later by the orphan
    # reaper when it observes this run finish.
    record_quota_telemetry(
        root=root,
        policy=policy,
        run=record,
        task=task,
        backend=chosen_name,
        backend_config=chosen_backend,
        pre_quota=telemetry_pre_quota,
        exit_status="launched",
        sample_kind=telemetry_sample_kind,
        capture_post=False,
        capture_diffstat=False,
    )
    print(f"Started {run_id}")
    print(f"backend: {chosen_name}")
    if model_line_text(record):
        print(f"model: {model_line_text(record)}")
    print(f"pid: {record['pid']}")
    print(f"packet: {packet.relative_to(root)}")
    if wt_rel:
        print(f"worktree: {wt_rel} (branch {wt_branch})")


def status(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    current_attempt = getattr(args, "current_attempt", False)
    if current_attempt and not getattr(args, "json", False):
        die("--current-attempt requires --json")
    policy = read_policy(root, args.policy)
    state = load_state(root)
    from ai_task import runtime_state

    read_only = runtime_state.current() is not None
    snapshot = build_status_snapshot(
        root,
        policy,
        state,
        read_only=read_only,
        task_id=getattr(args, "task", None),
        current_attempt=current_attempt,
        no_provider_probes=getattr(args, "no_provider_probes", False),
    )
    if not read_only:
        save_state(root, state)
    if getattr(args, "require_report", False):
        # Retired: a task report is written on demand, so a missing one
        # is not a gap. The flag stays accepted so existing scripts keep running.
        print(
            "status --require-report is retired: task reports are written on demand, "
            "so status no longer checks them",
            file=sys.stderr,
        )

    if getattr(args, "json", False):
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return

    summary = snapshot.get("summary", {})
    if summary:
        recovery_part = (
            f"needs_recovery={summary.get('needs_recovery_count', 0)} "
            if summary.get("needs_recovery_count", 0)
            else ""
        )
        print(
            "Summary: "
            f"running={summary.get('running_count', 0)} "
            f"failed={summary.get('failed_total', 0)} "
            f"needs_review={summary.get('needs_review_count', 0)} "
            f"{recovery_part}"
            f"leased={len(summary.get('leased_task_ids', []))}"
        )
        if any(
            summary.get(key, 0)
            for key in (
                "wave_checkpoint_running_count",
                "wave_checkpoint_failed_count",
                "wave_checkpoint_ready_count",
            )
        ):
            print(
                "Wave checkpoints: "
                f"running={summary.get('wave_checkpoint_running_count', 0)} "
                f"failed={summary.get('wave_checkpoint_failed_count', 0)} "
                f"ready={summary.get('wave_checkpoint_ready_count', 0)}"
            )
        blocked = summary.get("blocked_by_deps", [])
        if blocked:
            print("Blocked by dependencies:")
            for item in blocked:
                print(
                    f"- {item.get('id')}: waiting for {', '.join(item.get('waiting_for', []))}"
                )
    cycles = snapshot.get("dependency_cycles", [])
    if cycles:
        print("Dependency cycles (fix BACKLOG.md):")
        for cycle in cycles:
            print(f"- {cycle}")

    print_operator_alerts(snapshot)
    print_quota_status_summary(root, policy)

    runs = snapshot.get("runs", [])
    if not runs:
        print("No runs.")
    else:
        for run in runs:
            signals = run.get("signals", [])
            signal_text = f"  signals: {', '.join(signals)}" if signals else ""
            pid_note = ""
            alive = run.get("pid_alive")
            if alive is False:
                pid_note = "  pid: not alive"
            elif alive is True:
                pid_note = "  pid: alive"
            idle_note = ""
            idle_val = run.get("idle_seconds")
            if idle_val is not None:
                idle_note = f"  idle: {idle_val}s"
            model_text = model_info_text(run)
            model_note = f"  model: {model_text}" if model_text else ""
            delivery_stage = run.get("delivery_stage") or run.get("status")
            raw_status = (
                f" (run={run.get('status')})"
                if delivery_stage != run.get("status")
                else ""
            )
            print(
                f"{run.get('id')}  {delivery_stage}{raw_status}  {run.get('task_id')}  {run.get('backend')}"
                f"{model_note}{signal_text}{pid_note}{idle_note}"
            )
            if run.get("worker_ownership_pending"):
                print(f"  confirm the native worker stopped and preserve its work before {run['worker_reconciliation']}")
            if run.get("status_note"):
                print(f"  note: {run.get('status_note')}")
            if run.get("status") == "waiting_quota":
                # Active wait state, not a failed verdict.
                remaining = run.get("resume_attempts_remaining")
                window = run.get("quota_window") or "n/a"
                print(
                    f"  waiting_quota: resume_after={run.get('resume_after') or 'unknown'}"
                    f"  window={window}  attempts_remaining={remaining}"
                )
                print(
                    "  note: active wait (not failed); "
                    "use `wait-runs --resume-on-quota` to auto-resume after reset"
                )
            if run.get("status") == "needs_recovery":
                changes = str(run.get("uncommitted_changes") or "(no diff)")
                first = changes.splitlines()[0] if changes else "(no diff)"
                worktree = run.get("worktree_path") or "main working tree"
                print(f"  recover: re-run {run.get('task_id')} in {worktree}")
                print(f"  uncommitted: {first}")
    cooldowns = snapshot.get("backend_cooldowns", {})
    if cooldowns:
        print("\nBackend cooldowns:")
        for name, info in cooldowns.items():
            until = info.get("cooldown_until", "?")
            active = "active" if info.get("active") else "expired (probe on next run)"
            print(f"- {name}: {info.get('reason')} until {until} [{active}]")
    next_eligible = snapshot.get("backlog", {}).get("next_eligible")
    if next_eligible:
        print(
            f"\nNext eligible: {next_eligible.get('id')} "
            f"[{next_eligible.get('priority')}/{next_eligible.get('size')}] "
            f"{next_eligible.get('title')}"
        )


def wait_runs(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    interval = float(args.interval)
    timeout = float(args.timeout)
    if interval <= 0:
        die("--interval must be greater than zero")
    if timeout < 0:
        die("--timeout must be zero or positive")

    policy = read_policy(root, args.policy)
    resume_on_quota = bool(getattr(args, "resume_on_quota", False))
    deadline = time.monotonic() + timeout
    while True:
        state = load_state(root)
        snapshot = build_status_snapshot(root, policy, state, no_provider_probes=resume_on_quota)
        # Auto-resume pass (opt-in): for each target run that is waiting_quota and
        # whose resume_after has passed, probe Claude and re-launch the same packet
        # in the same worktree, reusing its lease. Each call consumes
        # at most one attempt; a failed probe re-arms, an exhausted budget leaves the
        # run waiting_quota so the loop cannot wake/retry forever.
        if resume_on_quota:
            target_ids = set(args.run_ids)
            due = [
                run_id for run_id, run in state.get("runs", {}).items()
                if run_id in target_ids and run.get("status") == "waiting_quota"
                and quota_resume_attempts_used(run) < quota_resume_max_attempts(policy)
                and resume_after_is_due(run.get("resume_after"))
            ]
            if due:
                save_state(root, state)
                for run_id in due:
                    run = state.get("runs", {}).get(run_id)
                    if run is not None:
                        policy = read_policy(root, args.policy)
                        outcome = resume_quota_run(root, state, policy, run, refresh_policy=lambda: read_policy(root, args.policy))
                        if outcome == "stale_quota_resume" and (hold := worker_ownership_hold(state, run["task_id"])):
                            die(hold)
            snapshot = build_status_snapshot(root, policy, state, no_provider_probes=True)
        save_state(root, state)
        rows, missing = wait_run_rows(snapshot, list(args.run_ids))
        if missing:
            if getattr(args, "json", False):
                emit_wait_runs_json(ok=False, rows=rows, missing=missing, timeout=False)
            else:
                print_wait_run_rows(rows)
            die(f"missing run id(s): {', '.join(missing)}")
        active = [row for row in rows if row.get("status") in ACTIVE_WAIT_RUN_STATUSES]
        # Without --resume-on-quota a waiting_quota run is still an active wait, but
        # there is nothing to drive it to completion here — surface a budget-exhausted
        # or non-resumable waiting_quota run as inactive so the caller does not block
        # forever (the resume loop, when enabled, owns re-launch).
        if not resume_on_quota:
            active = [row for row in active if row.get("status") != "waiting_quota"]
        else:
            # A waiting_quota run with no remaining auto-resume budget will never be
            # re-launched; stop treating it as active so wait-runs can exit.
            active = [
                row
                for row in active
                if not (
                    row.get("status") == "waiting_quota"
                    and (row.get("resume_attempts_remaining") or 0) <= 0
                )
            ]
        if not active:
            if getattr(args, "json", False):
                emit_wait_runs_json(ok=True, rows=rows, missing=[], timeout=False)
            else:
                print_wait_run_rows(rows)
            return
        if time.monotonic() >= deadline:
            if getattr(args, "json", False):
                emit_wait_runs_json(ok=False, rows=rows, missing=[], timeout=True)
            else:
                print_wait_run_rows(rows)
            die(
                f"timeout waiting for run id(s): {', '.join(str(row.get('id')) for row in active)}"
            )
        sleep_for = min(interval, max(0.0, deadline - time.monotonic()))
        if sleep_for > 0:
            time.sleep(sleep_for)


def parallel_plan_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root, getattr(args, "policy", None))
    state = load_state(root)
    tasks = parse_backlog(root)
    # parallel-plan schedules headless agent waves — an owner-only (Agent: human) task
    # can never be a wave member, so autonomous selection always excludes it.
    eligible = eligible_tasks(
        tasks, state, policy, autonomous=True, extra_done_ids=archived_done_ids(root)
    )
    owner_only_note = format_owner_only_remaining(tasks)
    if owner_only_note:
        print(owner_only_note, file=sys.stderr)
    batch_size, batch_reasoning = resolve_wave_batch_size(
        explicit_batch=args.batch,
        auto_batch=getattr(args, "auto_batch", False),
        policy=policy,
        eligible_count=len(eligible),
    )
    batch_size, batch_reasoning, capacity = _wave_limit(
        root, policy, state, batch_size, batch_reasoning, as_json=getattr(args, "json", False),
    )
    selected = eligible[:batch_size]
    if capacity["status"] == "blocked":
        analysis = {"strategy": "blocked", "waves": [], "reasoning": ["storage_blocked"],
                    "signals": {}, "collision_edges": [], "ask_user": False}
    elif not selected:
        die("no eligible tasks for parallel-plan")
    else:
        analysis = analyze_parallel_batch(root, selected, policy, state)
    analysis["wave_capacity"] = capacity
    analysis["batch_size"] = batch_size
    analysis["eligible_count"] = len(eligible)
    analysis["batch_reasoning"] = batch_reasoning
    if args.json:
        print(json.dumps(analysis, indent=2, ensure_ascii=False))
        return
    print(f"strategy: {analysis['strategy']}")
    for line in analysis["reasoning"]:
        print(f"- {line}")
    print("waves:")
    for wave in analysis["waves"]:
        print(f"  - {', '.join(wave)}")
    edges = analysis.get("collision_edges") or []
    if edges:
        print("collisions:")
        for edge in edges:
            pair = " x ".join(edge["tasks"])
            print(f"  - {pair}: {edge['reason']}")
    if analysis.get("ask_user"):
        print(f"ask_user: {analysis.get('ask_reason')}")


def scenario_check_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root)
    max_stale = getattr(args, "max_stale_days", None)
    ok, reason = check_bulk_scenario_confirmed(
        root, max_stale_days=max_stale, policy=policy
    )
    if getattr(args, "json", False):
        choice, at_raw = find_latest_delivery_scenario(root)
        print(
            json.dumps(
                {"ok": ok, "reason": reason, "choice": choice, "at": at_raw},
                ensure_ascii=False,
            )
        )
    else:
        print(f"{'OK' if ok else 'BLOCKED'}: {reason}")
    if not ok:
        raise SystemExit(1)


def decision_log_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    signals: dict[str, Any] = {}
    if getattr(args, "signals_json", None):
        try:
            signals = json.loads(args.signals_json)
        except json.JSONDecodeError as exc:
            die(f"invalid --signals-json: {exc}")
    task_ids = []
    if getattr(args, "task_ids", None):
        task_ids = [part.strip() for part in args.task_ids.split(",") if part.strip()]
    explicit_run_ids: list[str] = []
    if getattr(args, "run_ids", None):
        explicit_run_ids = [
            part.strip() for part in args.run_ids.split(",") if part.strip()
        ]
    state = load_state(root)
    run_ids = resolve_decision_run_ids(state, task_ids, explicit_run_ids)
    entry = new_decision_entry(
        phase=args.phase,
        choice=args.choice,
        task_ids=task_ids,
        run_ids=run_ids,
        signals=signals,
        reason=args.reason,
    )
    if str(args.phase).lower() == "parallel":
        policy = read_policy(root, getattr(args, "policy", None))
        override_info = detect_parallel_plan_override(root, entry, policy, state)
        if override_info:
            merge_parallel_override_signals(entry, override_info)
    append_decision(root, entry)
    if args.json:
        print(json.dumps(entry, indent=2, ensure_ascii=False))
    else:
        print(f"recorded decision {entry['id']} ({entry['phase']} / {entry['choice']})")


def decision_result_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    if args.result not in {"good", "bad", "unknown", "pending"}:
        die("result must be good, bad, unknown, or pending")
    entries = read_decisions(root)
    target: dict[str, Any] | None = None
    if args.decision_id:
        for entry in reversed(entries):
            if entry.get("id") == args.decision_id:
                target = entry
                break
    else:
        for entry in reversed(entries):
            if entry.get("result") == "pending":
                target = entry
                break
    if not target:
        die("decision not found")
    run_ids = target.get("run_ids") or []
    if not isinstance(run_ids, list):
        run_ids = []
    run_ids = [str(r) for r in run_ids if r]
    if args.result == "good" and not run_ids and not getattr(args, "force", False):
        print(
            "warning: marking good with empty run_ids — use --force to acknowledge",
            file=sys.stderr,
        )
    target["result"] = args.result
    target["reflection"] = (args.reflection or "").strip()
    target["reflected_at"] = now()
    path = decisions_path(root)
    lines = []
    for entry in entries:
        if entry.get("id") == target.get("id"):
            lines.append(json.dumps(target, ensure_ascii=False))
        else:
            lines.append(json.dumps(entry, ensure_ascii=False))
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    print(f"updated {target['id']} -> {args.result}")


def decision_check_overrides_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root, getattr(args, "policy", None))
    since: int | None = None
    if getattr(args, "since", None):
        since = max(1, int(parse_duration_spec(args.since).total_seconds() // 86400))
    apply = not getattr(args, "dry_run", False)
    report = check_parallel_overrides(root, policy, since_days=since, apply=apply)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return
    window = f"last {since} days" if since is not None else "all time"
    print(f"parallel decisions ({window}): {report['checked_parallel']} checked")
    print(f"overrides detected: {report['override_count']}")
    if apply:
        print(f"signals updated: {report['updated']}")
    else:
        print("dry-run: no files changed")
    for item in report.get("overrides", [])[:20]:
        print(
            f"- {item.get('decision_id')}: logged {item.get('logged_choice')} "
            f"vs plan {item.get('plan_strategy')} -> {item.get('suggest_choice')}"
        )


def decision_reflect_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    state = load_state(root)
    policy = read_policy(root, getattr(args, "policy", None))
    since: int | None = None
    if getattr(args, "since", None):
        since = max(1, int(parse_duration_spec(args.since).total_seconds() // 86400))
    analytics = decision_analytics(root, since_days=since, allow_partial=False)
    suggestions, strict_violation, any_empty_run_ids = build_reflect_suggestions(
        state, analytics["entries"], root=root, policy=policy
    )
    payload = {
        "analytics": analytics,
        "suggestions": suggestions,
        "strict_violation": strict_violation,
    }
    if any_empty_run_ids:
        print("warning: no run_ids — manual review required", file=sys.stderr)
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        if getattr(args, "strict", False) and strict_violation:
            raise SystemExit(1)
        return
    machine_block = analytics.get("machine")
    machine_note = ""
    if isinstance(machine_block, dict) and machine_block.get("total"):
        machine_note = f", {machine_block.get('total', 0)} machine rows"
    print(
        f"decisions: {analytics['total']} total, "
        f"{analytics['pending']} judgment pending{machine_note}"
    )
    for item in suggestions[:10]:
        suffix = " (no run_ids)" if item.get("empty_run_ids") else ""
        choice_hint = ""
        if item.get("parallel_plan_override"):
            choice_hint = f"; rename choice to {item.get('suggest_choice', 'override_parallel_plan')}"
        print(
            f"- {item['decision_id']}: {item['choice']}{choice_hint} -> suggest "
            f"{item['suggested_result']}{suffix} ({item['reason']})"
        )
    if getattr(args, "strict", False) and strict_violation:
        die("reflect --strict: pending would be good without run_ids on journal entry")


def decision_ingest_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    since = None
    if getattr(args, "since", None):
        since = max(1, int(parse_duration_spec(args.since).total_seconds() // 86400))
    apply = bool(getattr(args, "apply", False))
    confirm = bool(getattr(args, "confirm", False))
    if apply and not confirm:
        die("--apply requires --confirm (never silent backfill)")
    proposals = propose_decision_ingest_stubs(root, since_days=since)
    if apply:
        appended: list[dict[str, Any]] = []
        for stub in proposals:
            appended.append(apply_ingest_stub(root, stub))
        if args.json:
            print(
                json.dumps(
                    {"appended": appended, "count": len(appended)},
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            rel = decisions_path(root).relative_to(root)
            print(f"appended {len(appended)} ingest stub(s) to {rel}")
            for entry in appended:
                source_run_id = entry.get("signals", {}).get("source_run_id", "")
                print(
                    f"  {entry['id']} source_run_id={source_run_id} "
                    f"({entry['phase']} / {entry['choice']})"
                )
        return
    if args.json:
        print(
            json.dumps(
                {"proposed": proposals, "count": len(proposals), "dry_run": True},
                indent=2,
                ensure_ascii=False,
            )
        )
        return
    if not proposals:
        print(
            "no ingest stubs proposed (journal may already cover state.json anomalies)"
        )
        return
    print(
        f"proposed {len(proposals)} ingest stub(s) (dry-run; use --apply --confirm to append)"
    )
    for stub in proposals:
        source_run_id = stub.get("signals", {}).get("source_run_id", "")
        print(
            f"  source_run_id={source_run_id} {stub['phase']}/{stub['choice']} "
            f"run_ids={stub.get('run_ids')}"
        )
        print(json.dumps(stub, ensure_ascii=False))


def decision_analytics_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    since = None
    if getattr(args, "since", None):
        since = max(1, int(parse_duration_spec(args.since).total_seconds() // 86400))
    fmt = getattr(args, "format", "text") or "text"
    analytics = decision_analytics(root, since_days=since, allow_partial=fmt in ("text", "json"))
    # --trend prints only the value-trend read (text or JSON).
    if getattr(args, "trend", False):
        trend = analytics.get("value_trend")
        if not isinstance(trend, dict):
            print("no value trend (state.json absent — no delivery runs to roll up)")
            return
        if fmt == "json" or args.json:
            print(json.dumps(trend, indent=2, ensure_ascii=False))
            return
        print("\n".join(format_value_trend_markdown(trend)).lstrip("\n"))
        return
    if fmt == "json" or args.json:
        print(json.dumps(analytics, indent=2, ensure_ascii=False))
        return
    if fmt in {"md", "html"}:
        md_path, html_path = write_factual_decision_reports(
            root, analytics, since_days=since
        )
        if fmt == "md":
            print(md_path.read_text(encoding="utf-8"), end="")
        print(f"Wrote {md_path.relative_to(root)}")
        print(f"Wrote {html_path.relative_to(root)}")
        return
    print(
        f"total={analytics['total']} "
        f"judgment={analytics.get('judgment_total', analytics['total'])} "
        f"pending(judgment)={analytics['pending']}"
    )
    machine = analytics.get("machine")
    if isinstance(machine, dict) and machine.get("total"):
        print(
            f"machine rows={machine.get('total', 0)} "
            f"pending={machine.get('pending', 0)} "
            f"events={machine.get('events', machine.get('total', 0))} "
            "(telemetry, excluded from judgment metrics)"
        )
    by_operator = analytics.get("by_operator")
    if isinstance(by_operator, dict) and by_operator:
        print(
            "operators: "
            + " ".join(f"{name}={count}" for name, count in sorted(by_operator.items()))
        )
    for phase, counts in sorted(analytics["by_phase"].items()):
        print(f"{phase}: {counts}")
    delivery = analytics.get("delivery")
    if isinstance(delivery, dict):
        print(
            f"delivery runs={delivery.get('runs_in_window', 0)} rework_rate={delivery.get('rework_rate')}"
        )
    report = analytics.get("report")
    if isinstance(report, dict) and report.get("warnings"):
        print(f"warnings: {report['warnings']}")
    slo_violations = analytics.get("slo_violations", [])
    for v in slo_violations:
        print(f"SLO ALERT [{v['code']}]: {v['message']}")
        print(f"  -> {v['recommendation']}")


def retro_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    since: int | None = None
    if getattr(args, "since", None):
        since = max(1, int(parse_duration_spec(args.since).total_seconds() // 86400))
    reflect_args = argparse.Namespace(
        repo=args.repo,
        since=getattr(args, "since", None),
        json=False,
    )
    try:
        decision_reflect_cmd(reflect_args)
    except SystemExit:
        pass
    analytics = decision_analytics(root, since_days=since, allow_partial=False)
    md_path, html_path = write_factual_decision_reports(
        root, analytics, since_days=since
    )
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m")
    packet_dir = app_path(root) / "packets"
    packet_path = packet_dir / f"retro-{stamp}.md"
    packet = retro_packet_text(
        root,
        analytics,
        since_days=since,
        factual_md=md_path,
        factual_html=html_path,
        stamp=stamp,
    )
    _write_decision_file(root, packet_path, packet)
    print(f"Factual: {md_path.relative_to(root)}")
    print(f"Factual: {html_path.relative_to(root)}")
    print(f"Packet: {packet_path.relative_to(root)}")
    credibility = retro_journal_credibility_note(analytics)
    if credibility:
        print(credibility)
    print(
        "Next: open Cursor chat, load ai-task-retro, answer blocking questions, confirm new backlog task ids."
    )
    if getattr(args, "open", False):
        print(f"file://{md_path.resolve()}")
        print(f"file://{html_path.resolve()}")
        print(f"file://{packet_path.resolve()}")


def verdict_cmd(args: argparse.Namespace) -> None:
    from ai_task.delivery_timing import (
        checkpoint_for_run,
        record_wave_checkpoint_verdict,
    )

    root = selected_root(args.repo)
    require_initialized(root)
    phase_started = now()
    state = load_state(root)
    run_record = find_run(state, args.run_id)
    verdict = args.verdict.strip().lower()
    if getattr(args, "retire_attempt", False) and verdict != "rework":
        die("--retire-attempt requires verdict rework")
    if verdict not in VERDICT_VALUES:
        die(f"invalid verdict: {verdict} (use {', '.join(VERDICT_VALUES)})")
    if retired_handoff(run_record) and run_record.get("verdict") != verdict:
        die("review attempt already retired; its verdict is final")
    checkpoint = checkpoint_for_run(state, args.run_id)
    checkpoint_runs = [run_record]
    if checkpoint is not None and verdict in {"approve", "rework"}:
        if verdict == "approve" and not checkpoint["verdict_ready"]:
            pending = [
                name
                for name, branch in checkpoint["branches"].items()
                if branch.get("status") != "passed"
            ]
            die(
                "wave checkpoint is not ready for approve; pending or failed branches: "
                + ", ".join(pending)
            )
        if verdict == "rework" and not checkpoint["terminal"]:
            die("wave checkpoint needs both branches terminal before rework")
        missing_members = [
            run_id
            for run_id in checkpoint.get("member_run_ids", [])
            if run_id not in state.get("runs", {})
        ]
        if missing_members:
            die(
                "wave checkpoint member runs are unavailable: "
                + ", ".join(missing_members)
            )
        checkpoint_runs = [
            state["runs"][run_id]
            for run_id in checkpoint.get("member_run_ids", [])
        ]
    if verdict == "approve":
        from ai_task import runtime_state

        if runtime_state.current() is not None:
            from ai_task.wave_delivery import reviewed_candidate

            revision = reviewed_candidate(root, state, args.run_id)
            if checkpoint is None:
                run_record["approved_revision"] = revision
        # Merge-back gate: with [scope_guard] mode = "require_ack",
        # unacknowledged out-of-scope backlog edits block the approve verdict.
        policy = read_policy(root, getattr(args, "policy", None))
        for member in checkpoint_runs:
            enforce_scope_guard_ack(
                root,
                policy,
                member,
                str(member.get("id") or args.run_id),
                action="verdict approve",
            )
    reflection = (getattr(args, "reflection", "") or "").strip()
    if checkpoint is not None and verdict in {"approve", "rework"}:
        record_wave_checkpoint_verdict(
            root,
            checkpoint["id"],
            expected_generation=int(checkpoint.get("generation", 0)),
            revision=str(checkpoint.get("revision") or ""),
            verdict=verdict,
            run_id=args.run_id,
            phase_started=phase_started,
            reflection=reflection,
        )
        state = load_state(root)
        run_record = find_run(state, args.run_id)
    else:
        expected = {key: run_record.get(key) for key in (
            "status", "verdict", "verdict_at", "retired_at", "verdict_history", "review_sessions", "verify_checkout_receipt",
        )}
        _record_verdict(run_record, verdict, now(), reflection)
        if reflection:
            run_record["verdict_reflection"] = reflection
        record_phase_timing(run_record, "verdict", phase_started)
        def still_current(latest: dict) -> bool:
            current = latest["runs"].get(args.run_id)
            return (
                current is not None and all(current.get(key) == value for key, value in expected.items())
                and (verdict not in {"approve", "rework"} or checkpoint_for_run(latest, args.run_id) is None)
            )

        if not save_state(root, state, if_current=still_current):
            die("review ownership or verdict changed; read the current run before issuing a verdict")
    if getattr(args, "retire_attempt", False):
        from ai_task.worktree_maintenance import retire_rework_attempt
        try:
            retire_rework_attempt(root, args.run_id)
        except (ValueError, TypeError, OSError) as exc:
            die(f"attempt retirement refused: {exc}")
        state = load_state(root)
        run_record = find_run(state, args.run_id)
    # ai-task is the finalizer, so it sends the authoritative OUTCOME ping
    # (verify result + verdict + changed files) now that the verdict is recorded;
    # the Stop hook could not, it fires before verify/verdict exist.
    # notify_run_outcome stamps run_record["outcome_notified"] for dedupe:
    # a run that already pinged on a terminal-failure finalize path
    # skips here, and we persist the flag so a re-run verdict cannot re-ping.
    notify_run_outcome(root, state, run_record)
    if run_record.get("outcome_notified"):
        save_state(root, state)
    if verdict in {"rework", "split", "escalate"}:
        task_id = str(run_record.get("task_id", "") or "")
        maybe_auto_log_anomaly(
            root,
            read_policy(root, getattr(args, "policy", None)),
            phase="verdict",
            choice=verdict,
            task_ids=[task_id] if task_id else [],
            run_ids=[args.run_id],
            state=state,
            signals={"verdict": verdict, "run_status": run_record.get("status")},
            reason=f"verdict {verdict}",
        )
    print(f"verdict {verdict} recorded for {args.run_id}")
    if reflection:
        print(f"reflection: {reflection}")
    if getattr(args, "retire_attempt", False) or (verdict in {"split", "escalate"} and run_record.get("worktree_path")):
        from ai_task.housekeeping import automatic_housekeeping
        outcome = automatic_housekeeping(root, read_policy(root), phase="terminal", run_id=args.run_id)
        if outcome.get("changed"):
            print("Housekeeping: " + json.dumps(outcome))
        elif outcome.get("available") is False:
            print(f"Housekeeping retained: {outcome['reason']}")


def signal_run(args: argparse.Namespace, sig: signal.Signals, next_status: str) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    state = load_state(root)
    run_record = find_run(state, args.run_id)
    if run_record.get("in_session"):
        # No process belongs to an in-session run: stop closes the
        # record and frees the task; pause and resume happen in the host session.
        if next_status != "stopped":
            die(
                "in-session run has no process to pause or resume; control the "
                "subagent in the teamlead session"
            )
        if run_record.get("status") not in {"running", "paused"}:
            die(f"run {args.run_id} is {run_record.get('status')}, not active")
        _require_finished_checks(run_record)
        task_id = run_record["task_id"]
        lease = state.get("leases", {}).get(task_id)
        if lease and lease.get("run_id") != args.run_id:
            die("in-session stop refused, the task belongs to another run")
        run_record["status"] = "stopped"
        run_record["finished_at"] = now()
        run_record["status_note"] = "in-session run stopped by the operator"
        release_task_lease(state, task_id)
        release_quota_reservation(state, args.run_id)
        if not save_state(root, state, if_current=lambda latest: (
            latest["runs"].get(args.run_id) == state[STATE_META_BASE_KEY]["runs"][args.run_id]
            and latest.get("leases", {}).get(task_id) == lease
        )):
            die("worker activity changed during stop, inspect status")
        print(f"stopped: {args.run_id}")
        return
    pid = run_record.get("pid")
    if not isinstance(pid, int):
        die("run has no pid")
    if next_status == "running":
        others = {key: run for key, run in state["runs"].items() if key != args.run_id}
        _check_wave_start(root, read_policy(root), {**state, "runs": others})
    # Serialize SIGCONT with late observations. A stop or pause remains available.
    with _state_lock(root) if next_status == "running" else contextlib.nullcontext():
        if next_status == "running":
            latest = _read_state_unlocked(root)
            if latest["runs"].get(args.run_id) != run_record:
                die("run changed before resume, inspect status")
            if hold := worker_ownership_hold(latest, run_record["task_id"]):
                die(hold)
        _signal_pid(run_record, pid, sig)
    run_record["status"] = next_status
    if next_status == "stopped":
        run_record.pop(CLAUDE_ATTEMPT_BINDING, None)
    run_record["updated_at"] = now()
    save_state(root, state)
    print(f"{next_status}: {args.run_id}")


def _signal_pid(run_record: dict[str, Any], pid: int, sig: signal.Signals) -> None:
    try:
        # A detached run's recorded pid is the wrapper shell (a new-session group
        # leader), not the backend; signal its whole process group so
        # stop/pause/resume still reach the backend. Non-detached (--wait) runs keep
        # the byte-identical single-pid signal.
        if run_record.get("detached") and hasattr(os, "killpg"):
            os.killpg(os.getpgid(pid), sig)
        else:
            os.kill(pid, sig)
    except OSError as exc:
        die(f"failed to signal pid {pid}: {exc}")


def stop_run(args: argparse.Namespace) -> None:
    signal_run(args, signal.SIGTERM, "stopped")


def pause_run(args: argparse.Namespace) -> None:
    sig = getattr(signal, "SIGSTOP", None)
    if sig is None:
        die(
            "pause is not supported on this platform; use stop or backend-native controls"
        )
    signal_run(args, sig, "paused")


def session_resume_cmd(args: argparse.Namespace) -> None:
    from ai_task.sessions import native_resume
    root = selected_root(args.repo)
    require_initialized(root)
    result = native_resume(root, args.run_id, read_policy(root), args.prompt, dry_run=args.dry_run, timeout=args.timeout_seconds,
                           confirm_risk=args.confirm_risk, risk_ack=args.risk_ack)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("exit_code"):
        raise SystemExit(result["exit_code"])
    if not args.dry_run and result.get("status") != "needs_review":
        raise SystemExit(1)


def resume_run(args: argparse.Namespace) -> None:
    sig = getattr(signal, "SIGCONT", None)
    if sig is None:
        die("resume is not supported on this platform; restart with ai-task run")
    signal_run(args, sig, "running")


def model_line_text(record: dict[str, Any]) -> str:
    """``swe-2-high (requested via --devin-model)`` or plain model text; ``""`` unknown.

    Per-invocation model flags store their source in
    ``requested_from``; a policy source like ``backends.claude`` stays silent.
    """
    text = model_info_text(record)
    if not text:
        return ""
    requested_from = str(record.get("requested_from") or "")
    if requested_from.startswith("--"):
        return f"{text} (requested via {requested_from})"
    return text


def in_session_spawn_text(record: dict[str, Any]) -> str:
    """The line telling the teamlead how to start the subagent."""
    model = record.get("requested_model")
    effort = record.get("requested_effort")
    if not model and not effort:
        return ""
    parts = [f"model {model}"] if model else []
    if effort:
        parts.append(f"effort {effort}")
    source = record.get("requested_from") or "policy"
    if source == "--codex-model":
        effort_source = record.get("requested_effort_from") or "[backends.codex]"
        return f"subagent: {', '.join(parts)} (model from {source}, effort from {effort_source})"
    if record.get("requested_effort_from"):
        return f"subagent: {', '.join(parts)} (model from [{source}], effort from --codex-effort)"
    return (
        f"subagent: {', '.join(parts)} (from [{source}]); pass them as the Agent "
        "tool's model and effort"
    )


def worker_check_contract_packet_block(contract: dict[str, Any]) -> str:
    """The declared check selection the project wants carried into the packet.
    """
    lines = ["\n## Declared check selection", ""]
    selection = str(contract.get("selection") or "").strip()
    lines.append(
        f"Required selection: {selection}"
        if selection
        else "Required selection: unspecified (nothing is declared; do not "
        "derive a selection from the permitted shapes below)"
    )
    if contract.get("preparation"):
        lines.append(f"Preparation: {contract['preparation']}")
    for label, key in (
        ("Permitted addressed shapes (allowlist, not a checklist)", "addressed"),
        ("Permitted authorized broad shapes (allowlist, not a checklist)", "allowed_broad"),
    ):
        shapes = contract.get(key) or []
        rendered = (
            "; ".join(f"`{shlex.join(shape)}`" for shape in shapes)
            or "none declared"
        )
        lines.append(f"{label}: {rendered}")
    if contract["on_unauthorized_broad"] == "refuse":
        response = "is refused before it runs"
    else:
        response = "is recorded as `unauthorized_broad` with a warning"
    lines.append(
        "The required selection names what this task must check; the permitted "
        "shapes are an allowlist the worker-check wrapper matches against. An "
        "allowed command is not a request to execute it: run the required "
        "selection, and a permitted shape only when this task needs it. A broad "
        f"invocation outside the authorized boundary {response}. A command "
        "matching nothing stays unclassified and is never reported as a declared "
        "check. Required project source guards, configured Verify and the "
        "separately required group/full checkpoint keep their own authority; an "
        "authorized broad check keeps its authorization and runs through the "
        "same wrapper."
    )
    return "\n".join(lines) + "\n"


def worker_timing_packet_block(
    root: Path, run_id: str, policy: dict[str, Any] | None = None,
    *, workspace_receipt: bool = False,
) -> str:
    """Run-specific wrapper that records local checks while they execute."""
    from ai_task.delivery_timing import worker_check_contract

    executable = shlex.quote(str(PROFILE_ROOT / "bin" / "ai-task"))
    repo = shlex.quote(str(root))
    option = "--workspace-receipt " if workspace_receipt else ""
    block = f"""

## Observed worker timing

Run every local validation command through the timing wrapper below. Pick a stable,
short check id such as `unit`, `lint` or `build`; use a new id for an intentional retry.
The wrapper preserves the exit code. Ordinary checks stream unless you request a
preview. Workspace receipts capture output with a 20-line default preview. Repeating the
same completed id with the same command returns the recorded result without rerunning it.

```sh
{executable} --repo {repo} worker-check {option}{run_id} <check-id> -- <command> [args...]
```

For long output, keep the full check log and print a bounded preview followed by
the receipt. The wrapper preserves the exit code.

```sh
{executable} --repo {repo} worker-check {option}{run_id} <check-id> --tail <N> -- <command> [args...]
```

Do NOT wrap the check as `sh -c '<command> | tail'`: that pipeline returns
tail's exit code and a failing check reads as success. Inside a shell without
pipefail, save the status instead: `cmd > log 2>&1; s=$?; tail -n <N> log; exit $s`.

Evidence-bearing checks: a RED-before/GREEN-after repair claim
is reproducible only when both receipts retained their raw output. Run each
side with `--tail` under its own check id (for example `repair-red-1` and
`repair-green-1`); the full output stays in the run check log and each receipt
records the worktree revision it tested. A receipt without retained output is
never presented as a reproducible RED claim, and absent output alone never
implies a check did not run: the start and finish events prove the run, and
the receipt states `output_retained` explicitly.
"""
    if workspace_receipt:
        block += """
For this detached Codex attempt, run the wrapper from the prepared checkout.
`--workspace-receipt` stores full output and advisory evidence in that checkout;
the coordinator retains it before removal. Configured Verify runs independently.
If the coordinator switches the run to another backend, use its ordinary wrapper
without `--workspace-receipt`.
"""
    contract = worker_check_contract(policy) if policy else None
    if contract:
        block += worker_check_contract_packet_block(contract)
    return block


def in_session_model_record(
    run_record: dict[str, Any], *, agent_id: str, model: str, effort: str
) -> tuple[dict[str, Any], str]:
    """What worker-done records as the subagent's model and effort, and a note.

    The subagent's own transcript is the evidence: Claude Code writes the model
    that answered and the effort of every turn there. Without it the teamlead's
    report is taken, and without a report the requested values, marked as such.
    """
    requested_model = run_record.get("requested_model")
    requested_effort = run_record.get("requested_effort")
    note = ""
    if agent_id:
        path = subagent_transcript_path(agent_id)
        served = subagent_transcript_model(path) if path else None
        if served:
            result: dict[str, Any] = {
                "model": served["model"],
                "effort": served["effort"],
                "model_source": "transcript",
                "agent_id": agent_id,
            }
            if len(served["models_seen"]) > 1:
                result["models_seen"] = served["models_seen"]
            mismatch = []
            if not model_matches_request(served["model"], requested_model):
                mismatch.append(f"model {served['model']} instead of {requested_model}")
            if requested_effort and served["effort"] != requested_effort:
                mismatch.append(f"effort {served['effort']} instead of {requested_effort}")
            result["model_mismatch"] = "; ".join(mismatch) or None
            return result, result["model_mismatch"] or ""
        note = f"no readable transcript for subagent {agent_id}"
    if model or effort:
        return {
            "model": model or None,
            "effort": effort or None,
            "model_source": "reported",
            "agent_id": agent_id or None,
            "model_mismatch": None,
        }, note
    return {
        "model": requested_model,
        "effort": requested_effort,
        "model_source": "requested" if requested_model or requested_effort else None,
        "agent_id": agent_id or None,
        "model_mismatch": None,
    }, note


def worker_done_cmd(args: argparse.Namespace) -> None:
    """`ai-task worker-done` - record an in-session subagent's outcome.

    The in-session executor launches no process, so nothing observes the work
    finish. The teamlead reports what its subagent returned; this finalizes the
    run through the detached completion or recovery path. Only success
    proceeds to verification and independent review.
    """
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root, args.policy)
    run_record = find_run(load_state(root), args.run_id)
    if not run_record.get("in_session"):
        die(
            f"run {args.run_id} is not an in-session run; headless runs finalize "
            "when their process exits"
        )
    # Serialize final.md with another handoff or a review. A late observation
    # only updates state and must not create a mutex on an older terminal run.
    active = awaiting_worker(run_record)
    try:
        with contextlib.ExitStack() as locks:
            if active:
                lock = _safe_path(root, str(run_record["run_dir"]) + "/review.lock")
                locks.enter_context(_state_lock(root, lock_path=lock))
            _finish_in_session(root, args, policy, locked=active)
    except (ValueError, OSError, StateLockTimeoutError) as exc:
        die(f"worker handoff unavailable: {exc}")


def _validate_worker_outcome(args: argparse.Namespace) -> None:
    if args.outcome == "limited":
        if not args.worker_stopped or args.limit_signal not in IN_SESSION_LIMIT_SIGNALS:
            die("limited requires --worker-stopped and --limit-signal rate_limit|quota_exhausted "
                "from the provider. Use worker-event RUN progress while work continues")
        if any((args.note, args.final_file, args.final_text, args.agent_id, args.model, args.effort)):
            die("report a provider limit by signal only, without provider text or metadata")
    elif args.limit_signal:
        die("--limit-signal requires --outcome limited")
    if args.outcome == "partial":
        if not args.worker_stopped:
            die("partial requires --worker-stopped after preserving the work")
        if args.note:
            die("omit --note for partial work, keep a safe draft in the checkout or final answer")


def _require_finished_checks(run: dict[str, Any]) -> None:
    if unfinished_worker_check(run):
        die("unfinished worker check, confirm it stopped before recording its finish")


def _finish_in_session(root: Path, args: argparse.Namespace, policy: dict[str, Any], *, locked: bool) -> None:
    state = load_state(root)
    run_record = find_run(state, args.run_id)
    task_id = run_record["task_id"]
    lease = state.get("leases", {}).get(task_id)
    base = state[STATE_META_BASE_KEY]["runs"][args.run_id]

    def unchanged(latest: dict[str, Any]) -> bool:
        return (latest["runs"].get(args.run_id) == base
                and latest.get("leases", {}).get(task_id) == lease)

    if not awaiting_worker(run_record) or (lease and lease["run_id"] != args.run_id):
        late_worker_activity(run_record, "worker-done")
        if not save_state(root, state, if_current=unchanged):
            die("ownership changed, reconcile the native worker")
        die(f"run {args.run_id} is not awaiting an in-session worker, check late worker activity")
    if not locked:
        die("worker ownership changed before handoff, inspect and retry")
    _validate_worker_outcome(args)
    _require_finished_checks(run_record)
    if args.limit_signal:
        run_record["limit_signal"] = args.limit_signal
    final_rel = str(
        run_record.get("final_message") or Path(str(run_record["run_dir"])) / "final.md"
    )
    final_path = root / final_rel
    if args.final_file:
        source = Path(args.final_file).expanduser()
        if not source.is_absolute() and not source.is_file():
            # A path as `run` prints it relative to the repo, under --repo too.
            source = root / source
        if not source.is_file():
            die(f"final answer file not found: {args.final_file}")
        if source.resolve() != final_path.resolve():
            project_mode.write_legacy_output(final_path, source.read_text(encoding="utf-8", errors="replace"))
    elif args.final_text:
        project_mode.write_legacy_output(final_path, args.final_text)
    if args.outcome == "success" and not final_path.is_file():
        die(
            "a successful worker needs its final answer: pass --final-file or "
            f"--final-text, or have the subagent write {final_rel}"
        )
    run_record["final_message"] = final_rel if final_path.is_file() else None
    if run_record["final_message"] and "task_packet_sha256" in run_record:
        from ai_task import issuance

        # Bind the actual handoff, including a file left by the worker.
        run_record["final_message_sha256"] = hashlib.sha256(
            issuance._input(final_path, project_mode.WORKTREE_PASS_BYTES)
        ).hexdigest()
    model_fields, model_note = in_session_model_record(
        run_record, agent_id=args.agent_id, model=args.model, effort=args.effort
    )
    run_record.update(model_fields)
    if args.note:
        run_record["worker_note"] = args.note
    limited = args.outcome == "limited"
    stamp = now()
    run_record["worker_stopped_at"] = stamp
    handoff = run_record.setdefault("delivery_events", {}).setdefault("handoff:worker-done", {
        "kind": "handoff", "event_id": "worker-done", "action": "observed", "at": stamp, "sha": None,
    })
    if args.outcome == "failure":
        handoff["review_lock"] = True
    run_record["worker_receipt_at"] = handoff["at"]
    detail = f": {args.note}" if args.note else ""
    note = {
        "success": "in-session worker reported success; verify, review and verdict next",
        "failure": f"in-session worker reported failure{detail}",
        "partial": "worker stopped with partial work. Inspect and preserve the checkout before supersede",
        "limited": (
            f"in-session worker hit a usage limit{detail}; backend cooldown active. "
            "Wait for the window or explicitly choose another executor. No task "
            "failure consumed."
        ),
    }[args.outcome]
    if args.outcome == "partial":
        reap_orphaned_run(root, state, run_record, note, policy, no_provider_probes=True)
    else:
        finalize_detached_run(
            root, state, run_record, 0 if args.outcome == "success" else 1,
            policy, note=note, limited=limited,
        )
    if not save_state(root, state, if_current=unchanged):
        die("worker activity or ownership changed during handoff, inspect and retry")
    print(f"{run_record['status']}: {args.run_id}")
    if model_info_text(run_record):
        print(f"model: {model_info_text(run_record)} ({run_record.get('model_source')})")
    if model_note:
        print(f"warning: {model_note}")
    if run_record.get("final_message"):
        print(f"final answer: {run_record['final_message']}")
    print(f"note: {run_record['status_note']}")


def executor_cmd(args: argparse.Namespace) -> None:
    """`ai-task executor` - which executor mode a batch uses, and whether to ask."""
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root, args.policy)
    host, host_reason = teamlead_host()
    choice = executor_choice(
        policy,
        tasks=args.tasks,
        waves=args.waves,
        named=args.named,
        no_questions=args.no_questions,
        host=host,
        decisions=read_decisions(root),
    )
    choice["host"] = host
    choice["host_reason"] = host_reason
    if choice["mode"] == "in_session" and not choice["in_session_backend"]:
        choice["reason"] += (
            f"; {host_reason}: choose claude_subagent or codex_subagent explicitly"
        )
    if args.json:
        print(json.dumps(choice, ensure_ascii=False, indent=2))
        return
    print(f"mode: {choice['mode']} (source: {choice['source']})")
    if choice["ask"]:
        print(f"ask: yes, recommend {choice['recommended']}")
    else:
        print("ask: no")
    if choice["in_session_backend"]:
        print(f"in-session backend: {choice['in_session_backend']}")
    print(f"reason: {choice['reason']}")


def supersede_run(args: argparse.Namespace) -> None:
    """Close a stale run record delivered by a later run.

    Flips a lingering ``needs_recovery``/``failed`` record to a terminal
    ``superseded`` status so it stops counting toward ``needs_recovery_count``,
    releasing any lingering task lease and quota reservation. Refuses to touch a
    still-active run (running/paused) — stop it first.
    """
    root = selected_root(args.repo)
    require_initialized(root)
    if getattr(args, "retain_failed_revision", None) is not None:
        from ai_task import runtime_state

        if (not runtime_state.current() or args.manual_issuance is not None
                or args.by is not None or not (args.reason or "").strip()):
            die("failed retention requires ordinary v2, --reason and no --by or --manual-issuance")
        runtime_state.retain_failed(args.run_id, args.retain_failed_revision, args.reason.strip())
        print(f"Retained {args.run_id} at {args.retain_failed_revision} without acceptance. Check idle inventory.")
        return
    if getattr(args, "manual_issuance", None) is not None:
        from ai_task import runtime_state

        if not runtime_state.current() or args.by or not (args.reason or "").strip():
            die("manual return requires ordinary v2, --reason and no --by")
        runtime_state.return_prepared(args.run_id, args.manual_issuance, args.reason.strip(), now())
        print(f"Retained {args.run_id}. Use a new run id for the next attempt.")
        return
    state = load_state(root)
    run_record = find_run(state, args.run_id)
    prev = str(run_record.get("status", ""))
    _require_finished_checks(run_record)
    if run_record.get("worker_ownership_pending"):
        die("resolve late worker activity before superseding")
    if prev in {"running", "paused"}:
        die(f"run {args.run_id} is {prev}; stop the run first")
    from ai_task import runtime_state

    if runtime_state.current() is not None:
        if runtime_state.current().generation == 1 and runtime_state.stopped_launch(run_record):
            die("stopped launch is immutable, retain the draft and use a new run id")
        if (prev == "prepared" and run_record.get("workflow")) or runtime_state.returned_worker(run_record):
            if args.by is not None or not (args.reason or "").strip():
                die("interrupted worker return requires --reason and no --by")
            runtime_state.return_prepared(args.run_id, None, args.reason.strip(), now())
            print(f"Retained {args.run_id}. Use a new run id for the next attempt.")
            return
        if (prev in {"waiting_quota", "fixing"} or pid_alive(run_record.get("pid"))
                or (prev == "needs_review" and run_record.get("verdict") not in {"rework", "split", "escalate"})):
            die("finish the active worker and resolve its review before superseding")
        remove_review_run(state, args.run_id)
    run_record["status"] = "superseded"
    run_record["superseded_at"] = now()
    if getattr(args, "by", None):
        run_record["superseded_by"] = args.by
    if getattr(args, "reason", None):
        run_record["status_note"] = args.reason
    task_id = str(run_record.get("task_id", ""))
    if state.get("leases", {}).get(task_id, {}).get("run_id") == args.run_id:
        release_task_lease(state, task_id)
    release_quota_reservation(state, str(run_record.get("id", "")))
    save_state(root, state)
    print(f"Superseded {args.run_id} (was {prev})")


def note(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    entry = {
        "created_at": now(),
        "run_id": args.run_id,
        "task_id": getattr(args, "task_id", None) or "",
        "scope": args.scope,
        "message": args.message,
    }
    inbox = app_path(root) / "inbox.jsonl"
    try:
        with project_mode.open_legacy_output(inbox, append=True) as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        die(f"cannot append to {inbox}: {exc}")
    state = load_state(root)
    if args.run_id:
        run_record = find_run(state, args.run_id)
        run_record.setdefault("notes", []).append(entry)
        save_state(root, state)
    print(f"Recorded note in {inbox.relative_to(root)}")
    print(
        "Notes are not auto-injected into a running CLI process. Stop or start a new run to apply them."
    )


_VERIFY_GATE_ENV = {
    "checkpoint_id": "AI_TASK_WAVE_CHECKPOINT_ID",
    "generation": "AI_TASK_WAVE_GENERATION",
    "revision": "AI_TASK_WAVE_REVISION",
    "invocation": "AI_TASK_WAVE_CHECKPOINT_INVOCATION",
}


def _verify_gate_provenance(run_id: str | None) -> dict[str, str]:
    provenance = {
        field: os.environ[env_name]
        for field, env_name in _VERIFY_GATE_ENV.items()
        if os.environ.get(env_name)
    }
    if len(provenance) != len(_VERIFY_GATE_ENV) or not run_id:
        return {}
    provenance["run_id"] = str(run_id)
    return provenance


def _matches_wave_candidate(cwd: Path, revision: str) -> bool:
    identity = check_candidate_identity(cwd, {})
    return (
        identity["candidate_sha"] == revision.strip().lower()
        and identity["candidate_dirty"] is False
    )


def _verify_auxiliary_token(args: argparse.Namespace) -> str | None:
    token = getattr(args, "auxiliary_token", None)
    if getattr(args, "auxiliary", False):
        if token is None or not VERIFY_AUXILIARY_TOKEN.fullmatch(token):
            die("auxiliary Verify requires a valid --auxiliary-token")
    elif token is not None:
        die("--auxiliary-token requires --auxiliary")
    return token


def verify_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    policy, policy_identity = read_verify_policy(root, getattr(args, "policy", None))
    settings = verify_settings(policy)
    expected_raw = getattr(args, "expect_candidate", None)
    expected = parse_verify_candidate(expected_raw) if expected_raw is not None else None
    if _verify_auxiliary_token(args) and (
        not expected or _verify_gate_provenance(args.run_id).get("revision")
    ):
        die("auxiliary Verify requires an expected candidate outside of a wave gate")
    if not expected:
        check_policy_baseline(root, policy, phase="verify")
    runner_raw = getattr(args, "command_runner", None)
    command_runner = parse_verify_command_runner(runner_raw) if runner_raw is not None else None
    if command_runner and not expected:
        die("a Verify command runner requires an expected candidate")
    if expected and (not args.run_id or args.task_id or not args.profile
                     or args.skip or getattr(args, "reuse_from", None) or not settings.get("enabled", True)):
        die("expected Verify candidate requires a run, an explicit profile and fresh enabled Verify")
    inactive = ""
    if not settings.get("enabled", True):
        inactive = "verify disabled in policy"
    elif getattr(args, "skip", False):
        if not settings.get("allow_skip", False):
            die("verify skip is disabled (allow_skip = false in policy)")
        inactive = "verify skipped"

    if args.run_id and not args.dry_run:
        state = load_state(root)
        run_record = state["runs"].get(args.run_id) if inactive else find_run(state, args.run_id)
        if run_record:
            if not run_record.get("run_dir"):
                die("Verify requires a worker run. Retain the manual packet and use a new worker run id.")
            if expected:
                if not managed_verify_run(run_record, args.run_id, expected["task_id"]):
                    die("expected Verify run is not registered in its worktree")
                run_dir = root / run_record["run_dir"]
                if not run_dir.is_dir() or run_dir.resolve() != run_dir:
                    die("expected Verify run directory is unavailable")
            lock_path = root / str(run_record["run_dir"]) / "verify.lock"
            try:
                with _state_lock(root, timeout_seconds=0, lock_path=lock_path):
                    if inactive:
                        state = load_state(root)
                        current = find_run(state, args.run_id)
                        receipt = current.pop(VERIFY_CHECKOUT_RECEIPT, None)
                        proof = current.get("verify_proof_sha256")
                        if proof:
                            current["verify_proof_sha256"] = ""
                        if receipt is not None or proof:
                            save_state(root, state)
                    else:
                        _execute_configured_verify(args, root, policy, settings, policy_identity, expected, command_runner)
            except StateLockTimeoutError:
                die("Verify is already running for this run")
    elif not inactive:
        _execute_configured_verify(args, root, policy, settings, policy_identity, expected, command_runner)
    if inactive:
        print(inactive)


def verify_receipt_cmd(args: argparse.Namespace) -> None:
    print(json.dumps(configured_verify_receipt(
        selected_root(args.repo), args.run_id, schema_version=args.schema_version,
        auxiliary_token=_verify_auxiliary_token(args),
    )))


def _execute_configured_verify(
    args: argparse.Namespace, root: Path, policy: dict[str, Any], settings: dict[str, Any],
    policy_identity: tuple[str, str] | None,
    expected: VerifyCandidate | None = None,
    command_runner: list[str] | None = None,
) -> None:
    from ai_task import runtime_state

    project_mode.require_workflow_writer(root)
    phase_started = now()
    verify_provenance = _verify_gate_provenance(args.run_id)
    auxiliary_token = getattr(args, "auxiliary_token", None)
    auxiliary = auxiliary_token is not None
    state = load_state(root)
    run_record: dict[str, Any] | None = None
    task: Task | None = None
    if args.run_id:
        run_record = find_run(state, args.run_id)
        if retired_handoff(run_record):
            die("cannot verify a retired review attempt")
        if expected and not managed_verify_run(run_record, args.run_id, expected["task_id"]):
            die("expected Verify run is not registered in its worktree")
        if not expected and not args.dry_run and run_record.pop(VERIFY_CHECKOUT_RECEIPT, None) is not None:
            save_state(root, state)
        tasks = parse_backlog(root)
        task = next(
            (item for item in tasks if item.id == run_record.get("task_id")), None
        )
    elif args.task_id:
        tasks = parse_backlog(root)
        task = next((item for item in tasks if item.id == args.task_id), None)
        if not task:
            die(f"task not found: {args.task_id}")
    else:
        die("provide --run-id or --task-id")

    verification = run_record
    if auxiliary and run_record is not None:
        verification = run_record.get(VERIFY_AUXILIARY, {})
        if not isinstance(verification, dict):
            die("invalid auxiliary Verify state")

    profile_name, resolution = resolve_verify_profile(
        policy,
        task=task,
        run_record=run_record,
        cli_profile=getattr(args, "profile", None),
    )
    commands = verify_profile_commands(policy, profile_name)
    preparation = verify_profile_preparation(policy, profile_name)
    cwd = resolve_run_cwd(root, run_record) if run_record else root.resolve()
    wave_revision = verify_provenance.get("revision")
    if wave_revision and not _matches_wave_candidate(cwd, wave_revision):
        die("wave Verify requires the exact clean checkpoint candidate in its checkout")

    profile = verify_profiles(policy)[profile_name]
    inputs, inputs_origin, inputs_changed = resolve_verify_inputs(
        profile_name, profile, cwd, verification,
        test_paths=getattr(args, "verify_test_paths", None),
        preparation_mode=getattr(args, "preparation_mode", None),
        replace=getattr(args, "replace_inputs", False),
    )
    input_receipt = {"inputs": inputs, "inputs_origin": inputs_origin} if inputs else {}
    env = verify_input_environment(inputs) if inputs else None
    runner_options = {"env": env} if env else {}
    checkout = None
    approved_checkout = None
    expected_run = None
    if expected:
        if run_record is None:
            die("expected Verify candidate requires a run")
        checkout = configured_verify_checkout(root, run_record, cwd)
        approved_checkout = checkout
        expected_run = copy.deepcopy(run_record)
        declared_inputs = observe_verify_receipt_inputs(profile, inputs, env)
        recipe_digest = configured_verify_recipe_digest(preparation, commands)
        if (not recipe_digest or not checkout or not policy_identity or declared_inputs is None
                or not VERIFY_RECEIPT_ID.fullmatch(profile_name) or not VERIFY_RECEIPT_ID.fullmatch(policy_identity[0])
                or checkout["revision"] != expected["revision"] or checkout["tree"] != expected["tree"]
                or policy_identity[1] != expected["policy_sha256"] or declared_inputs[0] != expected["inputs_sha256"]
                or recipe_digest != expected.get("recipe_sha256", recipe_digest)):
            die("expected Verify candidate, policy or inputs do not match")

    def candidate_current(state_snapshot: dict[str, Any] | None = None) -> bool:
        if not expected:
            return True
        current_state = load_state(root) if state_snapshot is None else state_snapshot
        latest = current_state["runs"].get(args.run_id, {})
        _, current_policy = read_verify_policy(root, getattr(args, "policy", None))
        current_inputs = observe_verify_receipt_inputs(profile, inputs, env)
        return (latest == expected_run
                and current_policy == policy_identity and current_inputs is not None
                and current_inputs[0] == expected["inputs_sha256"]
                and (not inputs or all(verify_test_path_available(cwd, name) for name in inputs["test_paths"]))
                and approved_checkout == configured_verify_checkout(root, latest, cwd))

    def run_step(command: str) -> list[dict[str, Any]]:
        if not candidate_current():
            return [{"command": command, "exit_code": 1, "stderr_tail": "Expected Verify inputs changed before command"}]
        if command_runner is None:
            return run_verify_commands([command], cwd=cwd, dry_run=False, **runner_options)
        return run_verify_commands([command], cwd=cwd, dry_run=False, command_runner=command_runner, **runner_options)

    if expected and not candidate_current():
        die("expected Verify candidate, policy or inputs do not match")
    print(f"verify profile: {profile_name} ({resolution})")
    if args.dry_run and inputs:
        print(f"required inputs ({inputs_origin}): {json.dumps(inputs, sort_keys=True)}")
    warn_nested_shell_pipes(settings, profile_name, [*preparation, *commands])
    source = getattr(args, "reuse_from", None)
    allow_worker_reuse = not inputs_changed and bool(
        run_record and run_record.get("verify_status") not in {"failed", "verifying"}
    )
    if run_record and run_record.get("verify_status") in {"failed", "verifying"}:
        source = None
    if run_record and verification is not None and not args.dry_run and (
        expected or inputs or verification.get("verify_proof_sha256")
    ):
        # A rerun invalidates the old pass even if the new command is interrupted.
        verification.pop(VERIFY_CHECKOUT_RECEIPT, None)
        verification["verify_proof_sha256"] = ""
        verification["verify_status"] = "verifying"
        if auxiliary:
            verification["token"] = auxiliary_token
            run_record[VERIFY_AUXILIARY] = verification
            if not inputs:
                verification.pop("verify_inputs", None)
        if inputs:
            verification["verify_inputs"] = inputs
            verification["verify_profile"] = profile_name
            verification["verify_report"] = ""
        if inputs_changed and not auxiliary:
            invalidate_failed_profile(state["runs"], run_record.get("task_id", ""), profile_name)
            source = None
        if not save_state(root, state, if_current=candidate_current if expected else None):
            die("expected Verify candidate changed before admission")
        if expected:
            expected_run = copy.deepcopy(run_record)
            check_policy_baseline(root, policy, phase="verify")
    warning = ""
    if not commands and runtime_state.current() is not None:
        run_id = shlex.quote(args.run_id) if args.run_id else "RUN"
        warning = (
            "WARNING: no verification commands. This profile provides no receipt for v2 approval. "
            f"Choose a profile with relevant checks and run ai-task verify --run-id {run_id} --profile PROFILE. "
            f"Check ai-task verify-receipt --run-id {run_id} --json --schema-version 2 for passed and the candidate SHA."
        )
        print(warning)
    if not commands and not preparation:
        if not warning:
            print("no commands in profile")
        if run_record and not args.dry_run:
            status = "passed"
            payload = {
                "profile": profile_name,
                "resolution": resolution,
                "status": status,
                "warning": warning,
                "cwd": str(cwd),
                "generated_at": now(),
                "results": [],
                **input_receipt,
                "require_before_review": bool(
                    settings.get("require_before_review", True)
                ),
            }
            run_dir = root / str(run_record["run_dir"])
            report_path = run_dir / "verify-report.md"
            write_verify_report(report_path, payload)
            report_rel = str(report_path.relative_to(root))
            run_record["verify_profile"] = profile_name
            run_record["verify_status"] = status
            run_record["verify_report"] = report_rel
            record_phase_timing(
                run_record, "verify", phase_started, provenance=verify_provenance
            )
            save_state(root, state)
            if warning:
                print(f"Verify report: {report_rel}")
            else:
                print(f"verify {status}: {report_rel} (no commands)")
        return

    if args.dry_run:
        print("dry-run commands:")
        for command in preparation:
            print(f"- prepare: {command}")
        for command in commands:
            print(f"- {command}")
        return

    config = profile.get("reuse")
    if not expected and run_record and commands:
        checkout = configured_verify_checkout(root, run_record, cwd)
    attempt = configured_verify_attempt(run_record) if checkout else None
    observed_inputs = observe_verify_receipt_inputs(profile, inputs, env) if checkout and policy_identity else None
    proof = None
    prepared = []
    build_recipe = None
    fresh_caches = ()
    if checkout and not auxiliary and not command_runner and run_record.get("transition_id"):
        from ai_task import checkout_outputs

        if runtime_state.current() is not None:
            build_recipe = checkout_outputs.before_verify(root, cwd, profile_name)
            if build_recipe:
                fresh_caches = checkout_outputs.fresh_caches(root, cwd, build_recipe)
    cache_token = None
    cache_enabled = bool(
        not expected and run_record and preparation and policy.get("cleanup", {}).get("worktree_cache_prepare_profile")
    )
    if cache_enabled:
        from ai_task.worktree_cache import (
            begin_cache_preparation,
            publish_cache_preparation,
        )

        try:
            cache_token = begin_cache_preparation(root, policy, args.run_id, cwd, profile_name, preparation[0])
        except (OSError, ValueError, TypeError, subprocess.SubprocessError, StateLockTimeoutError) as exc:
            print(f"Verify cache publication unavailable: {exc}", file=sys.stderr)
    for command in preparation:
        batch = run_step(command)
        prepared.extend({**result, "phase": "preparation"} for result in batch)
        if any(result.get("exit_code", 1) != 0 for result in batch):
            break
    preparation_failed = any(item.get("exit_code", 1) != 0 for item in prepared)
    if cache_token and prepared and not preparation_failed:
        try:
            publish_cache_preparation(root, args.run_id, cache_token)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError, StateLockTimeoutError) as exc:
            print(f"Verify cache publication unavailable: {exc}", file=sys.stderr)
    if config:
        config = {**config, "preparation_commands": preparation}
    if preparation_failed:
        results = []
    elif expected:
        results = []
        for command in commands:
            results.extend(run_step(command))
            if results[-1].get("exit_code", 1) != 0:
                break
    elif run_record and config:
        results, proof = verify_with_proof(
            root, cwd, state["runs"], args.run_id, profile_name, commands, config, source,
            inputs=inputs, allow_worker_reuse=allow_worker_reuse, **runner_options,
        )
    else:
        results = run_verify_commands(commands, cwd=cwd, dry_run=False, **runner_options)
    results = [*prepared, *results]
    if expected and not candidate_current() and all(item.get("exit_code", 1) == 0 for item in results):
        results[-1] = {**results[-1], "exit_code": 1, "stderr_tail": "Expected Verify inputs changed during command"}
    failed = [item for item in results if item.get("exit_code", 1) != 0]
    if wave_revision and not failed and not _matches_wave_candidate(cwd, wave_revision):
        die("wave Verify checkout changed or became unavailable during the checkpoint")
    status = "passed" if not failed else "failed"
    if checkout and (failed or checkout != configured_verify_checkout(root, run_record, cwd)):
        checkout = None
    evidence = None
    if (
        checkout and policy_identity and observed_inputs is not None
        and observed_inputs == observe_verify_receipt_inputs(profile, inputs, env)
    ):
        evidence = configured_verify_recipe_evidence(
            policy_identity, preparation, commands, results, proof, observed_inputs,
        )
    if expected and status == "passed" and evidence is None:
        die("expected Verify candidate changed before receipt publication")
    payload = {
        "profile": profile_name,
        "resolution": resolution,
        "status": status,
        "cwd": str(cwd),
        "generated_at": now(),
        "results": results,
        "warning": warning,
        **input_receipt,
        "recipe_evidence": evidence,
        "proof": proof,
        "reuse_requested": bool(getattr(args, "reuse_from", None)),
        "require_before_review": bool(settings.get("require_before_review", True)),
    }

    report_label = "Verify report" if warning and not failed else f"verify {status}"
    if run_record and verification is not None:
        run_dir = root / str(run_record["run_dir"])
        report_path = run_dir / (VERIFY_AUXILIARY_REPORT if auxiliary else VERIFY_REPORT)
        pending_report = report_path.with_name(f".verify-report-{uuid.uuid4().hex}.md") if expected else report_path
        report_published = False

        def result_current(latest: dict[str, Any]) -> bool:
            nonlocal report_published
            if latest["runs"].get(args.run_id) != expected_run or (status == "passed" and not candidate_current(latest)):
                return False
            pending_report.replace(report_path)
            report_published = True
            return True

        try:
            report_digest = write_verify_report(pending_report, payload)
            if proof:
                verification["verify_proof_sha256"] = report_digest
            if failed and not auxiliary:
                invalidate_failed_profile(state["runs"], run_record.get("task_id", ""), profile_name)
            report_rel = str(report_path.relative_to(root))
            if checkout:
                verification[VERIFY_CHECKOUT_RECEIPT] = {
                    "schema_version": 1,
                    "run_id": args.run_id,
                    "task_id": run_record.get("task_id"),
                    "profile": profile_name,
                    "checkout": checkout,
                    "attempt": attempt,
                    "report_sha256": report_digest,
                    "require_proof": bool(proof),
                }
                if evidence is not None:
                    verification[VERIFY_CHECKOUT_RECEIPT]["recipe_evidence"] = evidence
                if build_recipe and status == "passed":
                    receipt = verification[VERIFY_CHECKOUT_RECEIPT]
                    receipt["checkout_outputs"] = checkout_outputs.after_verify(
                        cwd, build_recipe, receipt, run_record["transition_id"],
                    )
                    if fresh_caches:
                        receipt["generated_files"] = checkout_outputs.cache_hashes(cwd, fresh_caches)
            verification["verify_profile"] = profile_name
            verification["verify_status"] = status
            verification["verify_report"] = report_rel
            if not auxiliary:
                record_phase_timing(run_record, "verify", phase_started, provenance=verify_provenance)
            if not save_state(root, state, if_current=result_current if expected else None):
                die("expected Verify candidate changed before receipt publication")
        except OSError:
            if report_published:
                report_path.unlink(missing_ok=True)
            raise
        finally:
            if expected:
                pending_report.unlink(missing_ok=True)
        print(f"{report_label}: {report_rel}")
        if status == "failed" and not auxiliary:
            task_id = str(run_record.get("task_id", "") or "")
            maybe_auto_log_anomaly(
                root,
                policy,
                phase="verify",
                choice="verify_failed",
                task_ids=[task_id] if task_id else [],
                run_ids=[args.run_id],
                state=state,
                signals={
                    "profile": profile_name,
                    "resolution": resolution,
                    "failed_commands": [
                        item.get("command") for item in failed if item.get("command")
                    ],
                },
                reason=f"verify failed ({profile_name})",
            )
    else:
        report_path = app_path(root) / "verify-last.md"
        write_verify_report(report_path, payload)
        if failed and invalidate_failed_profile(state["runs"], args.task_id, profile_name):
            save_state(root, state)
        print(f"{report_label}: {report_path.relative_to(root)}")

    if failed:
        for item in failed:
            print(
                f"failed: {item.get('command')} (exit {item.get('exit_code')})",
                file=sys.stderr,
            )
        raise SystemExit(1)


def index_preflight_cmd(args: argparse.Namespace) -> None:
    """Explicit opt-in diagnostic for index-tree snapshot consumers.

    Plain Git helper: works in any checkout, needs no .ai-task init, and
    never writes to the index or the object store.
    """
    root = selected_root(args.repo)
    required = [str(item) for item in getattr(args, "require", []) or []]
    if not required:
        die("index-preflight needs at least one --require <path>", code=2)
    try:
        report = index_preflight(root, required)
    except ValueError as exc:
        die(str(exc), code=2)
    if getattr(args, "json", False):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        head = report.get("head") or "(unborn HEAD)"
        print(f"index preflight: {report['repo']} HEAD {head}")
        for record in report["paths"]:
            verdict = "ok  " if record["satisfied"] else "FAIL"
            state = record["index"]["state"].replace("_", "-")
            print(f"{verdict} {state:<14} {record['path']}")
            print(f"     {record['note']}")
            if record.get("remedy"):
                print(f"     remedy: {record['remedy']}")
        if report["status"] == "ok":
            print(f"ok: all {report['declared']} declared path(s) have staged content for an index snapshot")
        else:
            print(
                f"unsatisfied: {len(report['unsatisfied'])} of {report['declared']} "
                "declared path(s) would lack content in an index snapshot"
            )
    if report["status"] != "ok":
        raise SystemExit(1)


def review_session_cmd(args: argparse.Namespace) -> None:
    from ai_task.delivery_timing import record_review_session

    root = selected_root(args.repo)
    require_initialized(root)
    entry = record_review_session(root, args.run_id, args.session_id, args.action, revision=args.revision, at=args.at)
    print(json.dumps(entry))


def wave_checkpoint_cmd(args: argparse.Namespace) -> None:
    """Record and run the two branches of one immutable wave candidate."""
    from ai_task.delivery_timing import (
        record_wave_checkpoint_branch,
        record_wave_checkpoint_review,
        start_wave_checkpoint,
        wave_checkpoint_views,
    )

    root = selected_root(args.repo)
    require_initialized(root)
    action = args.wave_action
    if action == "start":
        view = start_wave_checkpoint(
            root,
            args.checkpoint_id,
            args.revision,
            args.task_ids,
            args.run_ids,
            replace_candidate=args.replace_candidate,
            at=args.at,
        )
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return
    if action == "status":
        state = load_state(root)
        views = wave_checkpoint_views(state)
        if args.checkpoint_id:
            views = [item for item in views if item.get("id") == args.checkpoint_id]
            if not views:
                die(f"unknown wave checkpoint: {args.checkpoint_id}")
            payload: Any = views[0]
        else:
            payload = views
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if action == "review":
        view = record_wave_checkpoint_review(
            root,
            args.checkpoint_id,
            args.review_action,
            args.session_id,
            revision=args.revision,
            run_id=args.run_id,
            at=args.at,
            evidence=args.evidence,
            reason=args.reason,
        )
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return
    if action == "retry-full":
        from ai_task.delivery_timing import retry_full_checkpoint
        view = retry_full_checkpoint(root, args.checkpoint_id, args.revision,
                                     reason=args.reason, evidence=args.evidence)
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return
    if action == "cancel":
        view = record_wave_checkpoint_branch(
            root,
            args.checkpoint_id,
            "full_checkpoint",
            "cancel",
            revision=args.revision,
            at=args.at,
            reason=args.reason,
        )
        print(json.dumps(view, ensure_ascii=False, indent=2))
        return
    command = list(args.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        die("wave-checkpoint full needs a command after --")
    if not _matches_wave_candidate(root, args.revision):
        die("wave-checkpoint full requires the exact clean candidate in its checkout")
    command_hash = hashlib.sha256(
        json.dumps(command, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    view = record_wave_checkpoint_branch(
        root,
        args.checkpoint_id,
        "full_checkpoint",
        "start",
        revision=args.revision,
        at=args.at,
        evidence=args.evidence,
        command=command,
        command_hash=command_hash,
    )
    branch = view["branches"]["full_checkpoint"]
    env = {
        **os.environ,
        "AI_TASK_WAVE_CHECKPOINT_ID": args.checkpoint_id,
        "AI_TASK_WAVE_GENERATION": str(view.get("generation") or ""),
        "AI_TASK_WAVE_REVISION": args.revision,
        "AI_TASK_WAVE_CHECKPOINT_INVOCATION": str(
            branch.get("invocation") or ""
        ),
    }
    started = time.monotonic()
    try:
        completed = subprocess.run(command, cwd=root, check=False, env=env)
    except KeyboardInterrupt:
        record_wave_checkpoint_branch(
            root,
            args.checkpoint_id,
            "full_checkpoint",
            "cancel",
            revision=args.revision,
            reason="interrupted",
        )
        raise SystemExit(130) from None
    except OSError as exc:
        record_wave_checkpoint_branch(
            root,
            args.checkpoint_id,
            "full_checkpoint",
            "fail",
            revision=args.revision,
            reason=f"command could not start: {exc}",
            command_hash=command_hash,
            command_seconds=time.monotonic() - started,
        )
        die(f"full checkpoint command could not start: {exc}")
    command_seconds = time.monotonic() - started
    reason = None
    if completed.returncode:
        reason = "command failed"
    elif not _matches_wave_candidate(root, args.revision):
        reason = "checkout changed or became unavailable during the checkpoint"
    view = record_wave_checkpoint_branch(
        root,
        args.checkpoint_id,
        "full_checkpoint",
        "fail" if reason else "pass",
        revision=args.revision,
        evidence=args.evidence,
        reason=reason,
        command_hash=command_hash,
        exit_code=completed.returncode,
        command_seconds=command_seconds,
    )
    print(json.dumps(view, ensure_ascii=False, indent=2))
    if completed.returncode:
        raise SystemExit(completed.returncode)
    if reason:
        die(reason)


def delivery_event_cmd(args: argparse.Namespace) -> None:
    from ai_task.delivery_timing import record_delivery_event

    root = selected_root(args.repo)
    require_initialized(root)
    entry = record_delivery_event(
        root,
        args.run_id,
        args.kind,
        args.event_id,
        args.action,
        at=args.at,
        sha=args.sha,
        outcome=args.outcome,
        exit_code=args.exit_code,
        command_hash=args.command_hash,
        started_at=args.started_at,
        classification=getattr(args, "classification", None),
    )
    print(json.dumps(entry))


def worker_event_cmd(args: argparse.Namespace) -> None:
    """Record an observation from the host without touching another run's lease."""
    from ai_task.delivery_timing import record_delivery_event

    root = selected_root(args.repo)
    require_initialized(root)
    with _state_lock(root):
        state = _read_state_unlocked(root)
        run = find_run(state, args.run_id)
        if not run.get("in_session"):
            die("worker-event is only needed for an in-session run")
        timed_event = args.action in {"launch", "result"} and awaiting_worker(run)
        if args.action == "stopped":
            if args.at or not run.get("worker_ownership_pending"):
                die("stopped requires a current confirmation after late activity")
            _require_finished_checks(run)
            run["worker_ownership_pending"] = False
            run["worker_stopped_at"] = now()
        elif not awaiting_worker(run):
            late_worker_activity(run, args.action)
        elif args.action == "progress":
            if args.at:
                die("progress records a current observation")
            run["worker_progress_at"] = now()
        if not timed_event:
            state["updated_at"] = now()
            _write_json_atomic(state_path(root), state)
            entry = {"action": args.action, "at": state["updated_at"],
                     "worker_ownership_pending": bool(run.get("worker_ownership_pending"))}
    if timed_event:
        entry = record_delivery_event(root, args.run_id, "worker", args.action, args.action, at=args.at)
    print(json.dumps(entry))


def _worker_check_argv(command: list[str]) -> tuple[list[str], int | None]:
    """Split worker-check's own options (``--tail N``) from the wrapped argv.

    Options live BEFORE the ``--`` separator; anything after it is the
    worker's command verbatim.
    """
    tail_lines: int | None = None
    pos = 0
    while pos < len(command):
        arg = command[pos]
        if arg == "--":
            pos += 1
            break
        if arg == "--tail":
            if pos + 1 >= len(command):
                die("worker-check --tail needs a positive line count")
            value: str = command[pos + 1]
            pos += 2
        elif arg.startswith("--tail="):
            value = arg.split("=", 1)[1]
            pos += 1
        else:
            break
        try:
            tail_lines = int(value)
        except ValueError:
            die(f"worker-check --tail needs a positive line count, got: {value}")
        if tail_lines is not None and tail_lines <= 0:
            die(f"worker-check --tail needs a positive line count, got: {value}")
    return command[pos:], tail_lines


def _worker_check_log_rel(
    run_id: str, run_record: dict[str, Any], check_id: str
) -> str:
    """Repo-relative path of a check's full-output log under the run dir.

    The display name is sanitized, but ids like `unit/a` / `unit:a` / `unit_a`
    would alias to the same file; a digest of the ORIGINAL id keeps every
    distinct check id on its own log, so one check's event can never point at
    another check's output.
    """
    rel = str(run_record.get("run_dir") or f"{APP_DIR}/runs/{run_id}")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", check_id).strip("._-") or "check"
    digest = hashlib.sha256(check_id.encode()).hexdigest()[:8]
    return f"{rel}/worker-check-{safe}-{digest}.log"


_WORKER_CHECK_PREVIEW_BYTES = 64 * 1024


def _print_worker_check(message: str, *, cancelled: bool, stderr: bool = False) -> None:
    """A broken console must not replace a cancellation or prevent its receipt."""
    stream = sys.stderr if stderr else sys.stdout
    try:
        print(message, file=stream, flush=cancelled)
    except (OSError, ValueError):
        if not cancelled:
            raise
        if stream is not None and (stream is sys.__stdout__ or stream is sys.__stderr__):
            # CPython exits 120 if shutdown retries a failed buffered flush.
            with contextlib.suppress(OSError, ValueError):
                stream.close()


def _write_worker_output(log: IO[bytes], chunk: bytes) -> None:
    """An unbuffered log can accept only part of a chunk."""
    pending = memoryview(chunk)
    while pending:
        written = log.write(pending)
        if not written or written < 0:
            raise OSError("worker-check log write made no progress")
        pending = pending[written:]


def _worker_pipe_bytes(out: IO[bytes]) -> int | None:
    """Return the readable byte count, or None for a closed Windows pipe."""
    if os.name == "posix":
        import array
        import fcntl
        import termios

        queued = array.array("i", [0])
        fcntl.ioctl(out.fileno(), termios.FIONREAD, queued)
        return queued[0]
    if os.name == "nt":
        import _winapi
        import msvcrt

        try:
            return _winapi.PeekNamedPipe(msvcrt.get_osfhandle(out.fileno()))[0]
        except OSError as exc:
            if getattr(exc, "winerror", None) == _winapi.ERROR_BROKEN_PIPE:
                return None
            raise
    raise OSError("cannot measure queued pipe bytes on this platform")


def _drain_cancelled_check(out: IO[bytes], log: IO[bytes]) -> None:
    # After the direct child exits, snapshot the unread length. A descendant
    # keeping the write end open cannot prolong cancellation.
    remaining = _worker_pipe_bytes(out) or 0
    while remaining > 0:
        chunk = out.read(min(65536, remaining))
        if not chunk:
            raise OSError("worker-check pipe ended before the queued bytes were read")
        _write_worker_output(log, chunk)
        remaining -= len(chunk)


def _run_worker_check(
    command: list[str], cwd: Path | None, *, stdin: int | None = None,
    env: dict[str, str] | None = None, log: IO[bytes] | None = None, workspace: WorkspaceCheck | None = None,
) -> tuple[int, str]:
    """Own the direct child through launch, optional capture and wait."""
    if workspace is not None:
        workspace.require_checkout(cwd or Path.cwd())
    else:
        project_mode.require_legacy_execution(cwd or Path.cwd())
    proc = None
    code = None
    phase = "launch"
    cancelled = False

    def interrupt(_signum: int, _frame: Any) -> None:
        nonlocal cancelled
        if cancelled:
            return
        cancelled = True
        # Popen may have started the child before returning its handle.
        # Defer through assignment and cleanup. A restarted POSIX read
        # must return even when a descendant still holds the write end.
        # Never unwind a read that may already have consumed a chunk.
        if phase == "capture" and log is not None and os.name == "posix":
            os.set_blocking(proc.stdout.fileno(), False)
        elif phase == "wait":
            raise KeyboardInterrupt

    handle_sigint = (
        threading.current_thread() is threading.main_thread()
        and signal.getsignal(signal.SIGINT) is signal.default_int_handler
    )
    try:
        if handle_sigint:
            signal.signal(signal.SIGINT, interrupt)
        if cancelled:
            return 130, "cancelled"
        proc = subprocess.Popen(
            command, cwd=cwd, stdin=stdin, env=env,
            stdout=subprocess.PIPE if log is not None else None,
            stderr=subprocess.STDOUT if log is not None else None,
            bufsize=0,
        )
        phase = "capture"
        if log is not None:
            while not cancelled:
                size = 65536
                if os.name == "nt":
                    # A blocking Windows pipe read can defer Python's SIGINT
                    # handler until every inherited writer closes.
                    available = _worker_pipe_bytes(proc.stdout)
                    if available is None:
                        break
                    if not available:
                        time.sleep(0.02)
                        continue
                    size = min(size, available)
                chunk = proc.stdout.read(size)
                if not chunk:
                    break
                _write_worker_output(log, chunk)
        phase = "wait"
        if not cancelled:
            code = proc.wait()
    except KeyboardInterrupt:
        cancelled = True
    except OSError as exc:
        if not cancelled:
            raise
        _print_worker_check(f"worker-check output incomplete: {exc}", cancelled=True, stderr=True)
    finally:
        phase = "cleanup"
        try:
            if proc is not None and code is None:
                proc.kill()
                proc.wait()
                if cancelled and log is not None:
                    try:
                        _drain_cancelled_check(proc.stdout, log)
                    except OSError as exc:
                        _print_worker_check(f"worker-check output incomplete: {exc}", cancelled=True, stderr=True)
        finally:
            if handle_sigint:
                signal.signal(signal.SIGINT, signal.default_int_handler)
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError as exc:
                    if not cancelled:
                        raise
                    _print_worker_check(f"worker-check output incomplete: {exc}", cancelled=True, stderr=True)
    if cancelled:
        return 130, "cancelled"
    return code, "success" if code == 0 else "failure"


def _worker_check_capture_tail(
    command: list[str], log_path: Path, cwd: Path | None = None, *, stdin: int | None = None,
    exclusive: bool = False, env: dict[str, str] | None = None, workspace: WorkspaceCheck | None = None,
) -> tuple[int, str, str, bool]:
    """Stream merged output to disk and read back only a bounded suffix."""
    if workspace is None:
        project_mode.require_legacy_execution(cwd or Path.cwd())
    outcome = None
    try:
        stream = (workspace.open_log(cwd or Path.cwd(), log_path) if workspace is not None else
                  project_mode.open_legacy_output(log_path, readback=True, exclusive=exclusive, parents=True))
        with stream as log:
            code, outcome = _run_worker_check(command, cwd, stdin=stdin, env=env, log=log, workspace=workspace)
            size = log.tell()
            truncated = size > _WORKER_CHECK_PREVIEW_BYTES
            log.seek(max(0, size - _WORKER_CHECK_PREVIEW_BYTES))
            preview = log.read(_WORKER_CHECK_PREVIEW_BYTES).decode("utf-8", "replace")
    except (OSError, ValueError) as exc:
        if outcome != "cancelled":
            raise
        _print_worker_check(f"worker-check output incomplete: {exc}", cancelled=True, stderr=True)
        return code, outcome, "", False
    return code, outcome, preview, truncated


def worker_check_cmd(args: argparse.Namespace) -> None:
    """Run one worker-local check and persist its observed outcome."""
    from ai_task import runtime_state
    from ai_task.delivery_timing import (
        classify_worker_command,
        record_delivery_event,
        worker_check_broad_message,
        worker_check_contract,
        worker_check_receipt,
    )

    root = selected_root(args.repo)
    require_initialized(root)
    command, tail_lines = _worker_check_argv(list(args.command))
    if tail_lines is None:
        tail_lines = getattr(args, "tail", None)
    if tail_lines is not None and tail_lines <= 0:
        die(f"worker-check --tail needs a positive line count, got: {tail_lines}")
    if not command:
        die("worker-check needs a command after --")
    packaged = getattr(args, "package_scratch", False)
    if packaged and (not args.workspace_receipt or args.policy):
        die("--package-scratch requires --workspace-receipt and the policy selected for the run")
    digest = hashlib.sha256(b"\0".join(part.encode() for part in command)).hexdigest()
    workspace = None
    if getattr(args, "workspace_receipt", False):
        workspace = WorkspaceCheck(root, args.run_id, args.check_id, digest, packaged=packaged)
        if tail_lines is None:
            tail_lines = 20
    # replay and check-id identity resolve before any policy
    # loading, diagnostic or refusal. A completed check with the same argv
    # returns its original terminal record; the same id under a different argv
    # is refused before the producer runs.
    recorded, run_record = (
        (workspace.recorded(), workspace.run) if workspace
        else worker_check_receipt(root, args.run_id, args.check_id, digest)
    )
    if recorded is not None and recorded.get("finished_at"):
        code = recorded.get("exit_code")
        _print_worker_check(json.dumps(recorded), cancelled=recorded.get("outcome") == "cancelled")
        raise SystemExit(code if isinstance(code, int) else 1)
    # An opt-in [worker_check] declaration classifies the command against
    # project-owned argv shapes. The wrapper binds the policy identity selected
    # at dispatch unless this invocation names another one; without the table
    # nothing is classified or refused.
    policy_name = getattr(args, "policy", None) or run_record.get(
        "worker_check_policy"
    )
    policy = read_policy(root, policy_name)
    if packaged:
        from ai_task.workspace_worker_checks import package_recipe_matches

        if not package_recipe_matches(policy, command):
            die("--package-scratch requires the exact [worker_check] package_argv recipe")
    # Opt-in bounded diagnostics on the same selected policy as
    # the declaration below: `sh -c '<check> | tail'` returns the shortener's
    # exit code, so the recorded outcome hides a failing check. Default "off"
    # keeps arbitrary argv untouched; "warn"/"fail" act only on the proven
    # unsafe shape and report anything the small grammar cannot prove as
    # unclassified — never claimed safe, never refused.
    pipe_mode = worker_check_pipe_mode(policy)
    if pipe_mode != "off":
        verdict, inner = worker_check_pipe_verdict(command)
        if verdict == "unsafe":
            message = (
                f"worker-check {args.check_id}: shell wrapper hides the check's "
                f"exit status: the inner shell runs `{inner}`, whose pipe "
                "returns the shortener's code, so a failing check reads as "
                "success. Use the packet command with --repo pointing at the primary checkout. "
                "Keep any --workspace-receipt flag. Add --tail <N> after a fresh check ID or, on a "
                "shell without pipefail, save the status: `cmd > log 2>&1; "
                "s=$?; tail -n <N> log; exit $s`"
            )
            if pipe_mode == "fail":
                die(
                    f"{message}\n"
                    'refusing to run (worker_check_pipe = "fail" in [verify])'
                )
            print(f"warning: {message}", file=sys.stderr)
        elif verdict == "unclassified":
            print(
                f"warning: worker-check {args.check_id}: the shell wrapper is "
                "outside the forms the pipe diagnostic can prove, so it runs "
                f"UNCLASSIFIED, not approved: `{inner}`",
                file=sys.stderr,
            )
    contract = worker_check_contract(policy)
    classification = classify_worker_command(contract, command)
    if classification == "unauthorized_broad":
        message = worker_check_broad_message(contract, command)
        if contract["on_unauthorized_broad"] == "refuse":
            die(f"refused: {message}")
        print(f"warning: {message}", file=sys.stderr)
    # the producer executes in the run's own checkout and the receipt
    # binds the PRE-command revision together with that checkout, so output
    # can never be stamped with another checkout or an ending revision.
    checkout = (
        root / str(run_record.get("worktree_path"))
        if run_record.get("worktree_path") else root
    )
    execution_cwd = (
        str(checkout.relative_to(root)) if checkout != root else "."
    )
    local_check = workspace if runtime_state.current() is not None else None
    if local_check is None:
        project_mode.require_legacy_execution(checkout)
    try:
        pre_identity = check_candidate_identity(
            root, run_record, exact_worktree=workspace is not None, propagate_interrupt=True,
        )
    except KeyboardInterrupt:
        # No check has been claimed and the command must not start.
        raise SystemExit(130) from None
    if workspace and pre_identity["candidate_sha"] is None:
        die("workspace worker-check requires the checkout revision")
    if packaged and pre_identity["candidate_dirty"] is not False:
        die("--package-scratch requires a clean checkout revision for reproducible inputs")
    started = (
        workspace.start(
            classification=classification, contract=contract,
            package_argv=command if packaged else None, **pre_identity,
        ) if workspace
        else record_delivery_event(
            root, args.run_id, "worker-check", args.check_id, "start",
            command_hash=digest, classification=classification, contract=contract,
            claim_check_start=True,
        )
    )
    if started.get("finished_at"):
        code = started.get("exit_code")
        _print_worker_check(json.dumps(started), cancelled=started.get("outcome") == "cancelled")
        raise SystemExit(code if isinstance(code, int) else 1)
    pre_fingerprints = {}
    output_log: str | None = None
    try:
        capturable_streams = tail_lines is not None or not (sys.stdout.isatty() or sys.stderr.isatty())
        if capturable_streams and workspace is None:
            pre_fingerprints = worker_verify_fingerprints(checkout, policy, command, run_record)
        input_stream = {"stdin": subprocess.DEVNULL} if pre_fingerprints else {}
        if workspace and packaged:
            input_stream["env"] = {**os.environ, **workspace.prepare_package(started)}
        if tail_lines is None:
            code, outcome = _run_worker_check(command, checkout, **input_stream)
        else:
            # Supported shortening: argv exec keeps the producer's
            # status, full output lands in the run check log, a bounded tail
            # reaches the worker transcript. stdout+stderr merge like `2>&1`.
            if workspace:
                log_rel = workspace.log.relative_to(root).as_posix()
            else:
                run_record = find_run(load_state(root), args.run_id)
                log_rel = _worker_check_log_rel(args.run_id, run_record, args.check_id)
            try:
                code, outcome, output, truncated = _worker_check_capture_tail(
                    command, root / log_rel, cwd=checkout, exclusive=workspace is not None,
                    workspace=local_check, **input_stream
                )
            finally:
                # A partial log is still evidence: the event points at it
                # whenever the file made it to disk, even on a failed capture.
                if (root / log_rel).exists():
                    output_log = log_rel
            lines = output.splitlines()
            shown = lines[-tail_lines:]
            if shown:
                _print_worker_check("\n".join(shown), cancelled=outcome == "cancelled")
            detail = (
                f"preview limited to the last {_WORKER_CHECK_PREVIEW_BYTES} bytes; "
                f"{len(shown)} output lines shown"
                if truncated else f"last {len(shown)} of {len(lines)} output lines shown"
            )
            label = "partial output" if outcome == "cancelled" else "full output"
            _print_worker_check(
                f"worker-check {args.check_id}: {detail}; {label} in {output_log}",
                cancelled=outcome == "cancelled", stderr=True,
            )
    except (KeyboardInterrupt, SystemExit) as exc:
        # An interrupted runner fingerprint probe exits with 128 + SIGINT.
        if isinstance(exc, SystemExit) and exc.code != 130:
            raise
        code, outcome = 130, "cancelled"
    except (OSError, ValueError) as exc:
        reason = "output incomplete" if output_log else "could not start"
        print(f"worker-check {reason}: {exc}", file=sys.stderr)
        code, outcome = 127, "failure"
    try:
        post_identity = check_candidate_identity(
            root, run_record, exact_worktree=workspace is not None, propagate_interrupt=True,
        )
    except KeyboardInterrupt:
        code, outcome = 130, "cancelled"
        post_identity = {"candidate_sha": None, "candidate_dirty": None}
    # drift is any observed identity change — a HEAD move or a
    # dirtiness transition (clean to dirty or the reverse). A dirty-to-dirty
    # pair with the same HEAD records no drift claim, and the receipt never
    # asserts content equality the bounded identity cannot establish.
    drifted = (
        pre_identity["candidate_sha"] is not None
        and post_identity["candidate_sha"] is not None
        and pre_identity["candidate_sha"] != post_identity["candidate_sha"]
    ) or (
        pre_identity["candidate_dirty"] is not None
        and post_identity["candidate_dirty"] is not None
        and pre_identity["candidate_dirty"] != post_identity["candidate_dirty"]
    )
    fingerprints = {}
    if code == 0 and not drifted and pre_fingerprints:
        try:
            after = worker_verify_fingerprints(checkout, policy, command, run_record)
        except (KeyboardInterrupt, SystemExit) as exc:
            if isinstance(exc, SystemExit) and exc.code != 130:
                raise
            code, outcome = 130, "cancelled"
        else:
            fingerprints = {profile: value[1] for profile, value in pre_fingerprints.items()
                            if after.get(profile) == value}
    result = dict(
        outcome=outcome,
        exit_code=code,
        output_log=output_log,
        # every receipt states explicitly whether raw output was
        # retained, so a receipt without a log can never read silently as a
        # reproducible RED claim, and absent output alone never implies the
        # check did not run — the start/finish events prove runs.
        output_retained=output_log is not None,
        **({"tail_lines": tail_lines} if tail_lines is not None else {}),
        # the tested candidate is the PRE-command revision of the
        # checkout the command actually ran in; a revision or dirtiness change
        # during the check is recorded as drift, never silently absorbed.
        candidate_sha=pre_identity["candidate_sha"],
        candidate_dirty=pre_identity["candidate_dirty"],
        candidate_drifted=drifted,
        candidate_dirty_after=post_identity["candidate_dirty"],
        execution_cwd=execution_cwd,
        verify_input_fingerprints=fingerprints,
        classification=classification,
        contract=contract,
    )
    finished = (
        workspace.finish(started, result) if workspace
        else record_delivery_event(root, args.run_id, "worker-check", args.check_id, "finish", **result)
    )
    _print_worker_check(json.dumps(finished), cancelled=finished.get("outcome") == "cancelled")
    if code:
        raise SystemExit(code)


def publish_workspace_packages_cmd(args: argparse.Namespace) -> None:
    """Keep package evidence after a detached worker stops with scratch on disk."""
    from ai_task.retention import run_retention_state
    from ai_task.runs import bounded_worktree_operations
    from ai_task.state_files import require_safe_state_ownership
    from ai_task.workspace_worker_checks import preserve_workspace_checks
    from ai_task.worktree_lock import worktree_maintenance_lock

    root = selected_root(args.repo)
    require_initialized(root)
    try:
        require_safe_state_ownership(root, action="workspace package publication")
        with worktree_maintenance_lock(root), bounded_worktree_operations(10, 1024):
            state = load_state(root)
            run = find_run(state, args.run_id)
            if not run_retention_state(state, args.run_id).terminal and run.get("status") != "stopped":
                die("workspace package publication requires an inactive owned run")
            receipts = preserve_workspace_checks(root, args.run_id, run, packages_only=True)
    except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
        die(f"workspace package publication refused: {exc}")
    print(json.dumps({"run_id": args.run_id, "receipts": receipts}))


def _release_push(
    command: list[str], cwd: Path, env: dict[str, str]
) -> tuple[int, str, dict[str, set[str]]]:
    updates: dict[str, set[str]] = {}
    remote = ""
    # Semgrep python36-compatibility-Popen1 is a false positive: Popen as a context manager is
    # missing only in Python 3.6, and ai-task never runs there.
    # nosemgrep: python.lang.compatibility.python36.python36-compatibility-Popen1
    with subprocess.Popen(
        [*command[:2], "--porcelain", *command[2:]],
        cwd=cwd, env=env, stdout=subprocess.PIPE, text=True, errors="replace",
    ) as process:
        try:
            assert process.stdout is not None
            for line in process.stdout:
                print(line, end="", flush=True)
                if line.startswith("To "):
                    remote = line[3:].rstrip("\n")
                    continue
                fields = line.split("\t", 2)
                if not remote or len(fields) != 3 or fields[0] not in {" ", "+", "*"}:
                    continue
                _, _, ref = fields[1].partition(":")
                if ref.startswith("refs/"):
                    updates.setdefault(remote, set()).add(ref)
            return process.wait(), now(), updates
        except KeyboardInterrupt:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise


def _observed_published_sha(
    git: str, cwd: Path, env: dict[str, str], updates: dict[str, set[str]], sha: str
) -> bool:
    for remote, refs in list(updates.items())[:4]:
        try:
            observed = subprocess.run(
                [git, "ls-remote", "--refs", "--", remote, *sorted(refs)[:128]],
                cwd=cwd, env={**env, "GIT_TERMINAL_PROMPT": "0"},
                timeout=5, capture_output=True, text=True, errors="replace", check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        except KeyboardInterrupt:
            return False
        if observed.returncode == 0 and any(
            line.partition("\t")[0] == sha and line.partition("\t")[2] in refs
            for line in observed.stdout.splitlines()
        ):
            return True
    return False


def _push_might_be_dry_run(args: list[str]) -> bool:
    # Treat a possible positive option as unverified even if the argv also
    # contains a negation. Git still interprets and executes the original argv.
    for arg in args:
        if arg == "--":
            break
        if arg.startswith("--") and "--dry-run".startswith(arg):
            return True
        if arg.startswith("-") and not arg.startswith("--") and "n" in arg[1:]:
            return True
    return False


def release_cmd(args: argparse.Namespace) -> None:
    """Run an authorized push or CI observer and record its real terminal boundary."""
    from ai_task.delivery_timing import (
        confirm_local_only_release,
        record_delivery_event,
    )

    root = selected_root(args.repo)
    require_initialized(root)
    state = load_state(root)
    run_record = find_run(state, args.run_id)
    accepted = run_record.get("accepted_commit")
    if not isinstance(accepted, dict) or not accepted.get("sha"):
        die("release observation needs complete --accepted-commit first")
    sha = str(accepted["sha"]).lower()
    if args.release_action == "local-only":
        if args.command:
            die("local-only takes no command")
        print(json.dumps(confirm_local_only_release(root, args.run_id)))
        return

    command = list(args.command)
    event_id_arg = args.event_id
    if event_id_arg is None and len(command) >= 2 and command[0] == "--event-id":
        event_id_arg = command[1]
        command = command[2:]
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        die(f"release {args.release_action} needs a command after --")
    if args.release_action == "push":
        if len(command) < 2 or Path(command[0]).name != "git" or command[1] != "push":
            die("release push only wraps the project's authorized git push command")
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if head.returncode or head.stdout.strip().lower() != sha:
            die("release push requires the accepted SHA to be the current HEAD")

    digest = hashlib.sha256(b"\0".join(part.encode() for part in command)).hexdigest()
    kind = "push" if args.release_action == "push" else "ci"
    existing_events = run_record.get("delivery_events") or {}
    attempt_number = 1 + sum(
        isinstance(event, dict) and event.get("kind") == kind
        for event in existing_events.values()
    )
    event_id = event_id_arg or f"{kind}-{attempt_number}"
    existing = existing_events.get(f"{kind}:{event_id}")
    if existing:
        if existing.get("command_hash") != digest:
            die("release event id already refers to another command")
        print(json.dumps(existing))
        code = existing.get("exit_code")
        if isinstance(code, int) and code:
            raise SystemExit(code)
        return

    started_at = now()
    env = dict(os.environ, AI_TASK_ACCEPTED_SHA=sha, AI_TASK_RUN_ID=args.run_id)
    finished_at = None
    updates: dict[str, set[str]] = {}
    try:
        if kind == "push":
            code, finished_at, updates = _release_push(command, root, env)
        else:
            completed = subprocess.run(command, cwd=root, env=env, check=False)
            code = completed.returncode
        action = "success" if code == 0 else ("failed" if kind == "push" else "failure")
        outcome = "success" if code == 0 else "failure"
    except KeyboardInterrupt:
        code = 130
        action = "failed" if kind == "push" else "cancelled"
        outcome = "cancelled"
    except OSError as exc:
        print(f"release command could not start: {exc}", file=sys.stderr)
        code = 127
        action = "failed" if kind == "push" else "failure"
        outcome = "failure"
    if kind == "push" and code == 0 and (
        _push_might_be_dry_run(command[2:])
        or not _observed_published_sha(command[0], root, env, updates, sha)
    ):
        action = "unverified"
        outcome = "unverified"
        print("git push exited 0 but publication of the accepted SHA is unverified", file=sys.stderr)
    entry = record_delivery_event(
        root,
        args.run_id,
        kind,
        event_id,
        action,
        at=finished_at,
        sha=sha,
        outcome=outcome,
        exit_code=code,
        command_hash=digest,
        started_at=started_at,
    )
    print(json.dumps(entry))
    if code:
        raise SystemExit(code)


def review(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    run = find_run(load_state(root), args.run_id)
    try:
        lock = _safe_path(root, str(run["run_dir"]) + "/review.lock")
        with _state_lock(root, lock_path=lock, timeout_seconds=0):
            _review_run(args, root)
    except (ValueError, OSError, subprocess.SubprocessError, StateLockTimeoutError) as exc:
        die(f"review unavailable: {exc}")


def _issued_review_diff(root: Path, run: dict, cwd: Path) -> tuple[str, list[str], str]:
    """Review the issued checkout from its original commit, even if main moved."""
    from ai_task import issuance, run_acceptance, runtime_state

    project = runtime_state.require_producer()
    store = resource_journal.Journal(root)
    if store.project != project or not run.get("transition_id"):
        die("review requires a verified worker issuance")
    op = store.operation(run["transition_id"])
    with issuance.state_lock_v2(project):
        issued = issuance.validate_run_transition(store, issuance.read_state_v2(project), op)
    if (op["phase"] != "confirmed" or not issued.get("workflow") or issued["id"] != run["id"]
            or cwd != root / issued["worktree_path"]):
        die("review requires the original worker checkout")
    run_acceptance._host_tree(store, issued)
    base = store.resource(issued["worktree_resource"])["policy"]["base"]
    env = issuance._git_environment()

    def git(*args: str) -> str:
        result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True,
                                text=True, errors="replace", timeout=15, check=False)
        if result.returncode:
            die(f"cannot verify review diff against issued base {base}")
        return result.stdout.rstrip("\n")

    head = git("rev-parse", "--verify", "HEAD^{commit}")
    git("merge-base", "--is-ancestor", base, head)
    sections = [f"Issued base: {base}\nWorker HEAD: {head}"]
    paths = set()
    for label, revisions in (("Committed", (base, head)), ("Staged", ("--cached", head)), ("Working tree", ())):
        names = git("diff", "--no-ext-diff", "--name-only", *revisions, "--")
        if names:
            paths.update(names.splitlines())
            stat = git("diff", "--no-ext-diff", "--stat", *revisions, "--")
            sections.append(f"{label}:\n{stat}")
    untracked = git("ls-files", "--others", "--exclude-standard")
    if untracked:
        paths.update(untracked.splitlines())
        sections.append("Untracked:\n" + untracked)
    return base, sorted(paths), "\n\n".join(sections)


def _review_run(args: argparse.Namespace, root: Path) -> None:
    from ai_task import runtime_state

    phase_started = now()
    policy = read_policy(root, getattr(args, "policy", None))
    state = load_state(root)
    run_record = find_run(state, args.run_id)
    if retired_handoff(run_record):
        die("cannot review a retired review attempt")
    if runtime_state.current() is not None:
        from ai_task.wave_delivery import require_finished

        require_finished(run_record)
    codex_only = bool(getattr(args, "codex_only", False))
    machine_result = getattr(args, "json", False)
    if machine_result and (not codex_only or args.dry_run):
        die("review --json requires --codex-only without --dry-run")
    if codex_only and getattr(args, "codex", None) is False:
        die("--codex-only and --no-codex contradict each other")
    task_id = str(run_record.get("task_id", "") or "")
    tasks = parse_backlog(root)
    task_matches = [task for task in tasks if task.id == task_id]
    task = task_matches[0] if task_matches else None
    verify_settings_block = verify_settings(policy)
    verify_required = verify_settings_block.get(
        "enabled", True
    ) and verify_settings_block.get("require_before_review", True)
    if not getattr(args, "dry_run", False) and not codex_only and verify_required:
        status = str(run_record.get("verify_status", "") or "")
        if status != "passed":
            die(
                f"run verify has not passed (ai-task verify --run-id {args.run_id}); "
                f"verify_status={status or 'unset'}"
            )
    review_dir = Path(root / str(run_record["run_dir"]))
    diff_cwd = resolve_run_cwd(root, run_record)
    registry = load_review_registry(root)
    issued_base = None
    if runtime_state.current() is not None:
        issued_base, changed_paths, diff_text = _issued_review_diff(root, run_record, diff_cwd)
    else:
        changed_paths = collect_git_changed_paths(diff_cwd)
    stacks = detect_stacks_from_paths(changed_paths, registry)
    stacks |= detect_stacks_from_task_context(task, registry)
    resolved = resolve_review_skills(
        registry,
        stacks=stacks,
        task=task,
        run_record=run_record,
        policy=policy,
        root=root,
        changed_paths=changed_paths,
    )
    skills_path = review_dir / "review-skills.json"
    skills_text = json.dumps(resolved, indent=2, ensure_ascii=False) + "\n"
    project_mode.write_legacy_output(skills_path, skills_text)
    if getattr(args, "dry_run", False):
        print(json.dumps(resolved, indent=2, ensure_ascii=False))
        return
    codex_summary = None
    if codex_review_enabled(policy, True if codex_only else getattr(args, "codex", None)):
        codex_summary = run_codex_review_pass(
            root,
            policy,
            run_record,
            run_dir=review_dir,
            run_cwd=diff_cwd,
            base=getattr(args, "codex_base", None) or issued_base,
            commit=getattr(args, "codex_commit", None),
        )
        run_record["codex_review"] = codex_summary
        if not machine_result:
            print(codex_review_line(codex_summary))
    if codex_only:
        save_state(root, state)
        if machine_result:
            result = {"run_id": args.run_id, "status": codex_summary["status"],
                      "target": codex_summary["target"], "findings": codex_summary.get("findings")}
            print(json.dumps(result))
            if result["status"] != "ok":
                raise SystemExit(1)
        return
    prompt_path = review_dir / "review-packet.md"
    if issued_base is None:
        diff_text = collect_git_diff_summary(diff_cwd)
    packet_rel = str(run_record["packet"]) if issued_base else ""
    if not issued_base and task:
        packet_rel = str(
            (app_path(root) / "packets" / f"{task_id}.md").relative_to(root)
        )
    verify_rel = str(run_record.get("verify_report", "") or "")
    changed_list = "\n".join(f"- {path}" for path in changed_paths) or "- (none)"
    prompt = f"""# ai-task review packet

Run: {args.run_id}
Task: {task_id} {run_record.get("task_title")}
Backend: {run_record.get("backend")}
Model: {model_info_text(run_record) or "(not recorded)"}
Review gates: {", ".join(run_record.get("review_gates", [])) or "requested"}

## Artifacts

- Task packet: `{packet_rel or "(missing)"}`
- Verify report: `{verify_rel or "(run verify first)"}`
- Review skills: `{skills_path.relative_to(root)}`
- Load skill: **ai-task-reviewer** plus stacks: {", ".join(resolved.get("skills", [])) or "none"}

## Changed files (run cwd)

{changed_list}

## Diff stat

```text
{diff_text}
```

{codex_packet_section(codex_summary)}The independent reviewer follows **ai-task-reviewer** in a fresh, read-only context.
Return findings or describe missing evidence to the coordinator. Do not write files.
The coordinator records the findings in `review-findings.md` in this run directory.
Only the teamlead records `verdict` after independent review.
"""
    project_mode.write_legacy_output(prompt_path, prompt)
    if issued_base is not None:
        run_record["review_packet_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
        run_record["review_skills_sha256"] = hashlib.sha256(skills_text.encode()).hexdigest()
    run_record["status"] = "needs_review"
    run_record["review_packet"] = str(prompt_path.relative_to(root))
    run_record["review_skills"] = resolved.get("skills", [])
    run_record["review_stack"] = resolved.get("stacks", [])
    run_record["review_skills_status"] = resolved.get("status")
    record_phase_timing(run_record, "review", phase_started)
    enqueue_review_run(state, args.run_id)
    save_state(root, state)
    print(f"Created review packet: {prompt_path.relative_to(root)}")
    print(f"Review skills: {skills_path.relative_to(root)}")
    if resolved.get("status") == "none-detected":
        print(
            "review skills: no stack skill matched these files (none-detected); "
            "run built-in /code-review or extend the registry"
        )
    if resolved.get("missing_skills"):
        print(
            "review skills absent from skills/: "
            f"{', '.join(resolved['missing_skills'])} "
            "(fallback: engineering:code-review or built-in /code-review)"
        )


def prune_runs(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    older_than: dt.timedelta | None = None
    if args.older_than:
        older_than = parse_duration_spec(args.older_than)
    if args.cleanup_reports and older_than is None:
        die("--cleanup-reports requires --older-than")

    if not args.dry_run and not args.yes:
        die("refusing to prune without --yes (use --dry-run to preview)")

    from ai_task.state_files import require_safe_state_ownership

    if not args.dry_run:
        try:
            require_safe_state_ownership(root, action="run prune")
        except ValueError as exc:
            die(str(exc))
    state = load_state(root)
    refresh_runs(root, state, read_policy(root))
    if args.dry_run:
        _prune_selected_runs(root, state, args, older_than)
        return
    try:
        with _state_lock(root):
            latest = load_state(root)
            # Only reuse the refreshed view when its source is still current.
            if _state_public_view(latest) == state.get(STATE_META_BASE_KEY):
                latest = state
            _prune_selected_runs(root, latest, args, older_than)
    except StateLockTimeoutError as exc:
        die(str(exc))


def _prune_selected_runs(
    root: Path, state: dict[str, Any], args: argparse.Namespace, older_than: dt.timedelta | None,
) -> None:
    run_ids, skipped_worktrees, healed_worktrees = select_prune_run_ids(
        state,
        root=root,
        run_id=args.run_id,
        older_than=older_than,
        keep_last=args.keep_last,
        include_failed=args.include_failed,
    )

    protected_artifacts = artifact_prune_keep_reasons(
        root, {candidate: state["runs"][candidate] for candidate in run_ids}
    )
    from ai_task.accepted_successors import successor_prune_keep_reasons

    try:
        protected_artifacts.update(successor_prune_keep_reasons(root))
    except (OSError, ValueError) as exc:
        die(f"cannot inspect accepted-successor retirement: {exc}")
    for candidate in list(run_ids):
        reason = protected_artifacts.get(candidate)
        if reason:
            print(f"Skipped protected artifacts for {candidate}: {reason}")
            run_ids.remove(candidate)

    if skipped_worktrees:
        print("Skipped runs whose worktree still exists (merge and remove it first):")
        for run_id in skipped_worktrees:
            run = state["runs"][run_id]
            print(f"- {run_id} ({run.get('worktree_branch', '?')})")
    if healed_worktrees:
        print("Cleared stale worktree_path (directory already gone):")
        for run_id in healed_worktrees:
            print(f"- {run_id}")
        # Persist here as well: a healed record can be held back by --keep-last
        # or --older-than, and the early return below would drop the repair.
        if not args.dry_run:
            state["updated_at"] = now()
            _write_json_atomic(state_path(root), _state_public_view(state))

    if not run_ids and not (args.cleanup_reports and older_than is not None):
        print("Nothing to prune.")
        return

    mode = "dry-run" if args.dry_run else "prune"
    if run_ids:
        # Dropping the record orphans any surviving ref, so name them first.
        # prune reports branches, it never deletes them.
        orphaned_branches = [
            (run_id, branch)
            for run_id in run_ids
            if (branch := run_branch_name(state["runs"][run_id]))
            and git_branch_exists(root, branch)
        ]
        if orphaned_branches:
            print(
                "Run branches retained. Inspect commits and delivery status before any cleanup:"
            )
            for run_id, branch in orphaned_branches:
                print(f"- {run_id} ({branch})")
        print(f"{mode}: {len(run_ids)} run record(s)")
        for run_id in run_ids:
            run = state["runs"][run_id]
            task_id = run.get("task_id", "?")
            status = run.get("status", "?")
            print(f"- {run_id} ({task_id}, {status})")
            if not args.dry_run:
                remove_run_artifacts(root, state, run_id)

    report_paths: list[str] = []
    if args.cleanup_reports and older_than is not None:
        report_paths = prune_old_cleanup_reports(
            root, older_than=older_than, dry_run=args.dry_run
        )
        if report_paths:
            label = (
                "cleanup reports (dry-run)"
                if args.dry_run
                else "cleanup reports removed"
            )
            print(f"{label}: {len(report_paths)}")
            for rel in report_paths:
                print(f"- {rel}")

    if not args.dry_run:
        state["updated_at"] = now()
        _write_json_atomic(state_path(root), _state_public_view(state))
        print("Prune complete.")
    elif run_ids or report_paths:
        print("Dry-run only; no files removed.")


def worktree_restore(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    try:
        restore_preserved_worktree(root, root / args.record, Path(args.destination).resolve())
    except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
        die(f"restore refused: {exc}")
    print(f"Restored checkout: {args.destination}")


def seed_cmd(args: argparse.Namespace) -> None:
    """Apply/verify a rejected attempt's preserved candidate in a run worktree."""
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root, getattr(args, "policy", None))
    state = load_state(root)
    run_id = str(args.into)
    run = state.get("runs", {}).get(run_id)
    if run is None:
        die(f"unknown destination run {run_id}")
    wt_rel = run.get("worktree_path")
    if not isinstance(wt_rel, str) or not wt_rel:
        die(f"run {run_id} has no managed worktree; create the retry with `run --seed-from`")
    if pid_alive(run.get("pid")):
        die(f"run {run_id} has a live worker; a seed never lands in a running worktree")
    if run.get("status") != "running":
        die(
            f"run {run_id} is {run.get('status')}; `seed` prepares the worktree of an "
            "in-session or pending run — use `run --seed-from` for a fresh retry"
        )
    run_dir = app_path(root) / "runs" / run_id
    from ai_task.candidate_seed import _seed_packet_note, apply_candidate_seed

    try:
        seeded = apply_candidate_seed(
            root,
            state=state,
            source_run_id=str(args.source_run_id),
            destination_run_id=run_id,
            destination_task_id=str(run.get("task_id") or ""),
            destination_worktree=root / wt_rel,
            destination_run_dir=run_dir,
            declared_base=str(args.base),
            record_version=getattr(args, "record", None),
            keep_ignored=list(policy.get("cleanup", {}).get("keep_ignored", []) or []),
        )
    except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
        die(str(exc))
    run["seed_handoff"] = {
        "source_run_id": str(args.source_run_id),
        "source_record": seeded["source_record"],
        "source_base": seeded["source_base"],
        "destination_base": seeded["destination_base"],
    }
    save_state(root, state)
    packet_path = run_dir / "packet.md"
    if seeded["status"] == "applied" and packet_path.is_file() and not packet_path.is_symlink():
        with project_mode.open_legacy_output(packet_path, append=True) as stream:
            stream.write(_seed_packet_note(str(args.source_run_id), seeded))
    if seeded["status"] == "noop":
        print(
            f"seed: {wt_rel} already carries the verified candidate of "
            f"{args.source_run_id}; no changes"
        )
        return
    paths = seeded.get("paths", {})
    print(
        f"seed: carried preserved candidate of {args.source_run_id} "
        f"(record {seeded['record_version']}, base {seeded['source_base']}) into {wt_rel}: "
        f"{paths.get('files', 0)} files, {paths.get('staged', 0)} staged, "
        f"{paths.get('intent_to_add', 0)} intent-to-add"
    )


def cleanup(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    mutates_ownership = not args.dry_run and (
        getattr(args, "maintain", False)
        or getattr(args, "preserve_dirty", False)
        or getattr(args, "remove_worktrees", False)
    )
    if mutates_ownership:
        from ai_task.state_files import require_safe_state_ownership

        try:
            require_safe_state_ownership(root, action="worktree cleanup")
        except ValueError as exc:
            die(str(exc))
    if getattr(args, "maintain", False):
        from ai_task.worktree_maintenance import maintain_worktrees
        if args.force or args.remove_worktrees or args.preserve_dirty or args.keep_ignored:
            die("--maintain cannot combine with destructive or manual cleanup options")
        if args.run_id and args.retry_run and args.run_id != args.retry_run:
            die("--run-id and --retry-run must select the same run")
        if args.recover_removal and (args.run_id or args.retry_run or args.max_runs != 1):
            die("--recover-removal requires exactly one owner and cannot combine with --run-id or --retry-run")
        try:
            outcome = maintain_worktrees(root, read_policy(root), max_runs=args.max_runs,
                max_entries=args.max_entries, max_seconds=args.max_seconds,
                dry_run=args.dry_run, retry_run=args.retry_run, run_id=args.run_id,
                recover_removal=args.recover_removal)
        except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
            die(f"worktree maintenance refused: {exc}")
        print(json.dumps(outcome, indent=2))
        return
    if getattr(args, "retry_run", None):
        die("--retry-run requires --maintain and prior inspection")
    if getattr(args, "recover_removal", None):
        die("--recover-removal requires --maintain")
    if getattr(args, "preserve_dirty", False):
        if not args.remove_worktrees or not args.run_id or args.force or args.dry_run:
            die("--preserve-dirty requires --remove-worktrees --run-id; incompatible with --force/--dry-run")
        state = load_state(root)
        run = state.get("runs", {}).get(args.run_id)
        if not run:
            die("unknown run id")
        if not run.get("worktree_path"):
            print("Checkout already removed; immutable restore records remain in .ai-task/preserved/")
            return
        try:
            result = preserve_run_worktree(root, run, args.keep_ignored)
        except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
            die(f"preservation refused: {exc}")
        save_state(root, state)
        print(f"Preserved: {result['record']}")
        print("Checkout removed.")
        if result["branch_kept"]:
            print(f"Branch kept: {result['branch']}: {result['branch_kept']}")
        return
    if getattr(args, "run_id", None) or getattr(args, "keep_ignored", []):
        die("--run-id requires --maintain or --preserve-dirty; --keep-ignored requires --preserve-dirty")
    cleanup_dir = app_path(root) / "cleanup"
    cleanup_dir.mkdir(parents=True, exist_ok=True)
    report = (
        cleanup_dir
        / f"cleanup-{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    )
    state = load_state(root)
    refresh_runs(root, state, read_policy(root))
    stale = [
        run_id
        for run_id, run in state.get("runs", {}).items()
        if run.get("status")
        in {
            "needs_review",
            "needs_recovery",
            "failed",
            "done",
            "dry_run",
            # Terminal and workless, but it can still own a worktree
            # from a detached launch — leaving it out would leak that worktree.
            "backend_unusable",
        }
    ]
    worktree_removals: list[dict[str, str]] = []
    inventory = worktree_creation_inventory(root, state)
    inspection_failed = any(row.get("inspection_error") for row in inventory)
    if getattr(args, "remove_worktrees", False) and not args.dry_run:
        force_cleanup = bool(getattr(args, "force", False))
        for run_id in stale:
            run = state.get("runs", {}).get(run_id, {})
            worktree_path = str(run.get("worktree_path", "") or "")
            if not worktree_path:
                continue
            keep_reason = (
                "cannot list Git worktrees; cleanup refused"
                if inspection_failed else worktree_keep_reason(root, run, force=force_cleanup)
            )
            if keep_reason:
                message = f"warning: skipped worktree for {run_id}: {keep_reason}"
                print(message)
                worktree_removals.append(
                    {
                        "run_id": run_id,
                        "worktree_path": worktree_path,
                        "error": message,
                    }
                )
                continue
            released = release_run_worktree(root, run, force=force_cleanup)
            entry = {
                "run_id": run_id,
                "worktree_path": worktree_path,
                "error": released["error"],
            }
            if released["branch_deleted"]:
                entry["branch_deleted"] = released["branch_deleted"]
            if released["branch_kept"]:
                entry["branch_kept"] = released["branch"]
                entry["branch_kept_reason"] = released["branch_kept"]
                print(
                    f"warning: kept branch {released['branch']} for {run_id}: "
                    f"{released['branch_kept']}; pass --force to delete it"
                )
            worktree_removals.append(entry)
        save_state(root, state)
    data = {
        "created_at": now(),
        "dry_run": args.dry_run,
        "stale_run_records": stale,
        "worktree_removals": worktree_removals,
        "worktree_inventory": worktree_creation_inventory(root, state),
        "message": "cleanup is conservative; it records candidates and never deletes source files automatically",
    }
    write_json(report, data)
    save_state(root, state)
    print(f"Cleanup report: {report.relative_to(root)}")
    for row in data["worktree_inventory"]:
        if row["ownership"] in {"unknown_foreign", "invalid_receipt", "inspection_error"} or (
            row["ownership"] == "journaled" and not row.get("state_recorded")
        ):
            print(f"- {row['worktree_path']}: {row['ownership']}; retained for inspection")
    if stale:
        print("Candidate run records:")
        for run_id in stale:
            print(f"- {run_id}")
    if worktree_removals:
        print("Worktree removals:")
        for item in worktree_removals:
            if not item["error"]:
                status = "removed"
            elif item["error"].startswith("warning: skipped"):
                status = "skipped"
            else:
                status = f"failed: {item['error']}"
            if item.get("branch_deleted"):
                status += f", branch {item['branch_deleted']} deleted"
            elif item.get("branch_kept"):
                status += f", branch {item['branch_kept']} kept"
            print(f"- {item['run_id']}: {status}")


def packet_refresh(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root, args.policy)
    state = load_state(root)
    tasks = parse_backlog(root)
    matches = [task for task in tasks if task.id == args.task_id]
    if not matches:
        die(f"task not found in backlog: {args.task_id}")
    task = matches[0]
    backend_order = choose_backend_order(task, policy, args.backend, state, root)
    packet = generate_packet(
        root,
        task,
        policy,
        backend_order,
        state,
        include_notes=True,
        include_rework=True,
    )
    notes = pending_inbox_notes(root, task.id, state)
    findings = find_review_findings_path(root, state, task.id)
    print(f"Refreshed packet: {packet.relative_to(root)}")
    if notes:
        print(f"Included {len(notes)} pending inbox note(s).")
    else:
        print("No pending inbox notes for this task.")
    if findings:
        print(f"Included rework from {findings.relative_to(root)}.")
    else:
        print("No review-findings.md found for this task (run review first).")


def cooldown_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    state = load_state(root)
    policy = read_policy(root, args.policy)
    action = getattr(args, "cooldown_action", None)
    if action == "clear":
        if not args.force:
            die(
                "cooldown clear requires --force (API limits may still apply; probe may re-arm)"
            )
        name = str(args.backend)
        if name not in policy.get("backends", {}):
            die(f"unknown backend: {name}")
        # A credential-dead mark is also cleared here — this is the
        # operator's "I have authenticated it" switch, and it is accepted even when
        # no timer cooldown exists, so a credential-dead backend is never stuck.
        credential = backend_credential_dead(state, name)
        if name not in state.get("backend_cooldowns", {}) and credential is None:
            die(f"no active cooldown or credential entry for backend: {name}")
        clear_backend_cooldown(state, name)
        clear_backend_credentials(state, name)
        save_state(root, state)
        print(
            f"warning: cleared cooldown for {name}; vendor rate limits may still apply",
            file=sys.stderr,
        )
        print(f"Cleared cooldown for {name}")
        if credential is not None:
            print(
                f"Cleared credential-dead mark for {name} "
                "(auto routing will dispatch to it again)"
            )
        return
    die("unknown cooldown action")


def pin_cmd(args: argparse.Namespace) -> None:
    """`ai-task pin` — pin one backend for the whole wave.

    The pin lives in state.json and overrides per-task `Agent:` routing for every
    subsequent run/plan until `pin --clear`. While pinned, limit and quota
    fallback are suppressed: an unavailable pinned backend fails or waits, it
    never substitutes another vendor.
    """
    root = selected_root(args.repo)
    require_initialized(root)
    state = load_state(root)
    policy = read_policy(root, args.policy)
    if args.clear:
        current = str(state.get("pinned_backend") or "")
        if not current:
            print("no backend pin set")
            return
        # save_state's three-way merge only writes incoming keys — a popped key
        # would silently survive, so clearing is an explicit null write.
        state["pinned_backend"] = None
        save_state(root, state)
        print("cleared backend pin; routing returns to Agent:/auto rules")
        return
    name = args.backend
    if not name:
        current = str(state.get("pinned_backend") or "")
        print(f"pinned backend: {current}" if current else "no backend pin set")
        return
    if name == "auto":
        # Reuse an existing wave choice. Resolve only once, before dispatch;
        # a new wave starts with pin --clear.
        if state.get("pinned_backend"):
            print(f"pinned backend: {state['pinned_backend']} (existing wave choice)")
            return
        task = routing_task_for_status(
            parse_backlog(root), state, policy, None,
            extra_done_ids=archived_done_ids(root),
        )
        if task is None:
            die("no eligible worker task to resolve a wave backend")
        order = choose_backend_order(task, policy, "auto", state, root)
        if not order:
            die("no usable wave backend. Inspect routing and backends in `ai-task status --json --current-attempt`")
        name = order[0]
        reason = "task Agent" if task.agent != "auto" else default_backend_order(task, policy)[1]
        print(f"selection: {reason}; first task: {task.id}")
    backends = policy.get("backends", {})
    if name not in backends:
        die(f"unknown backend: {name} (known: {', '.join(sorted(backends))})")
    if not backends[name].get("enabled", False):
        die(f"backend {name} is disabled in policy; enable it before pinning")
    state["pinned_backend"] = name
    save_state(root, state)
    if not backend_available(backends[name]):
        print(
            f"warning: pinned {name}, but its command is not available on PATH",
            file=sys.stderr,
        )
    print(
        f"pinned backend: {name} "
        "(applies to every run/plan until `ai-task pin --clear`)"
    )


def quota_cmd(args: argparse.Namespace) -> None:
    """`ai-task quota status` — report Claude quota windows and the reserve stop line.

    Reads only the configured snapshot source (no network, no nonconfigured
    services). Reports quota as unavailable when disabled or no fresh source.
    """
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root, args.policy)
    action = getattr(args, "quota_action", None)
    if action == "doctor":
        quota_doctor_cmd(args, root, policy)
        return
    if action == "setup-statusline":
        quota_setup_statusline_cmd(args, root, policy)
        return
    if action == "refresh":
        quota_refresh_cmd(args, root, policy)
        return
    if action == "stats":
        quota_stats_cmd(args, root, policy)
        return
    if action == "calibrate":
        quota_calibrate_cmd(args, root, policy)
        return
    if action != "status":
        die("unknown quota action")
    status = quota_status(root, policy)
    # Recent telemetry count + last sample time: exposed on the quota
    # status surface so an operator can see calibration data accumulating even when
    # the quota source itself is currently unavailable.
    status["telemetry"] = quota_telemetry_summary(root, policy)
    if getattr(args, "json", False):
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return
    telemetry = status.get("telemetry", {})
    if telemetry.get("available"):
        print(
            f"Telemetry: {telemetry.get('count', 0)} samples "
            f"(last {telemetry.get('last_sample_at') or '?'}; recent "
            f"{telemetry.get('recent_high_confidence', 0)} high / "
            f"{telemetry.get('recent_low_confidence', 0)} low confidence)"
        )
    if not status.get("enabled"):
        print("Quota supervision: disabled in policy ([quota] enabled = false).")
        return
    if not status.get("available"):
        reason = status.get("reason") or "no fresh quota source"
        print(f"Quota: unavailable ({reason}).")
        print(f"  source: {status.get('source')} at {status.get('source_path')}")
        print(
            "  limit-pattern detection and cooldowns continue; "
            "see docs/ai-task.md and run `ai-task quota setup-statusline --global`."
        )
        return
    age = status.get("age_seconds")
    age_note = f"{int(age)}s old" if isinstance(age, (int, float)) else "age unknown"
    print(
        f"Quota: available (source {status.get('source')}, {age_note}; "
        f"reserve {status.get('reserve_percentage')}% → stop line "
        f"{status.get('stop_line_percentage')}% used)"
    )
    for view in status.get("windows", []):
        flag = ""
        if view.get("at_or_over_stop"):
            flag = "  [AT/OVER STOP]"
        elif view.get("near_limit"):
            flag = "  [near limit]"
        resets = view.get("resets_at") or "?"
        print(
            f"- {view.get('window')}: used {view.get('used_percentage')}% "
            f"({view.get('remaining_before_stop')}% before stop, resets {resets})"
            f"{flag}"
        )


def quota_probe_payload() -> dict[str, Any]:
    """Live global quota read against built-in defaults; never touches disk.

    Uses an empty policy: every helper falls back to its default (reserve 5%,
    near-limit 85%, refresh timeout 10s). ``available`` is False with a
    ``reason`` when the token, endpoint, or response shape is missing.
    """
    policy: dict[str, Any] = {}
    reserve = quota_reserve_percentage(policy)
    near_limit_threshold = quota_near_limit_threshold(policy)
    payload: dict[str, Any] = {
        "available": False,
        "source": "claude_oauth",
        "reserve_percentage": reserve,
        "stop_line_percentage": max(0.0, 100.0 - reserve),
        "near_limit_start_threshold_percentage": near_limit_threshold,
        "captured_at": now(),
        "windows": [],
        "near_limit": False,
        "at_or_over_stop": False,
        "reason": None,
        "unauthorized": False,
        # When the headless claude.ai sign-in ends, default threshold.
        "login": claude_login_expiry(policy),
    }
    try:
        raw_output = fetch_claude_oauth_usage_json(policy)
    except ClaudeOAuthUnauthorizedError as exc:
        # Token stale (HTTP 401/403): the reason carries the open-the-app hint.
        payload["reason"] = str(exc)
        payload["unauthorized"] = True
        return payload
    except RuntimeError as exc:
        payload["reason"] = str(exc)
        return payload
    try:
        data = json.loads(raw_output)
    except json.JSONDecodeError:
        payload["reason"] = "usage endpoint returned invalid JSON"
        return payload
    windows = parse_known_quota_usage_windows(data) if isinstance(data, dict) else {}
    if not windows:
        payload["reason"] = "no known quota windows in usage endpoint response"
        return payload
    window_views = [
        _quota_window_view(window, reserve, near_limit_threshold)
        for window in _ordered_windows(windows)
    ]
    payload["available"] = True
    payload["windows"] = window_views
    payload["near_limit"] = any(view["near_limit"] for view in window_views)
    payload["at_or_over_stop"] = any(view["at_or_over_stop"] for view in window_views)
    return payload


def quota_probe_cmd(args: argparse.Namespace) -> None:
    """`ai-task quota probe` — live global quota read in a managed v2 Git project.

    From the primary checkout with worktrees enabled, resolves the
    Claude OAuth token via the env → credentials file → keychain chain,
    queries the usage endpoint, and assesses windows against the default 5%
    reserve. The probe uses a global threshold independent of project policy.
    """
    payload = quota_probe_payload()
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        if not payload["available"]:
            raise SystemExit(1)
        return
    login = payload["login"]
    login_line = f"Login: {'WARNING: ' if login.get('warn') else ''}"
    login_line += claude_login_expiry_line(login)
    if not payload["available"]:
        print(login_line)
        die(f"quota probe failed: {payload['reason']}")
    print(
        f"Quota probe: live (source {payload['source']}; "
        f"reserve {payload['reserve_percentage']}% → stop line "
        f"{payload['stop_line_percentage']}% used)"
    )
    for view in payload["windows"]:
        flag = ""
        if view.get("at_or_over_stop"):
            flag = "  [AT/OVER STOP]"
        elif view.get("near_limit"):
            flag = "  [near limit]"
        resets = view.get("resets_at") or "?"
        print(
            f"- {view.get('window')}: used {view.get('used_percentage')}% "
            f"({view.get('remaining_before_stop')}% before stop, resets {resets})"
            f"{flag}"
        )
    print(login_line)
    if payload["at_or_over_stop"]:
        print("Assessment: at/over the reserve stop line — do not fan out.")
    elif payload["near_limit"]:
        print("Assessment: near limit — fan out conservatively.")
    else:
        print("Assessment: headroom available — safe to fan out.")


def quota_setup_statusline_check(root: Path, policy: dict[str, Any]) -> dict[str, Any]:
    helper = quota_statusline_helper_path(root)
    status = quota_status(root, policy)
    return {
        "ok": bool(helper.is_file() and status.get("available")),
        "helper_path": str(helper),
        "helper_exists": helper.is_file(),
        "snapshot_path": status.get("source_path"),
        "quota": compact_quota_status(status),
        "project_command": quota_statusline_shell_command(root),
        "global_command": quota_statusline_global_command(),
    }


def quota_setup_statusline_cmd(
    args: argparse.Namespace, root: Path, policy: dict[str, Any]
) -> None:
    """Print or validate Claude Code statusLine wiring for quota snapshots."""
    mode_global = bool(getattr(args, "global_mode", False))
    mode_project = bool(getattr(args, "project_mode", False))
    if mode_global and mode_project:
        die("choose only one mode: --global or --project")
    if getattr(args, "check", False) and (mode_global or mode_project):
        die("--check is repo-scoped; do not combine it with --global/--project")
    if getattr(args, "check", False):
        result = quota_setup_statusline_check(root, policy)
        if getattr(args, "json", False):
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            helper_state = "ok" if result["helper_exists"] else "missing"
            quota = result.get("quota", {})
            quota_state = "fresh" if quota.get("available") else "unavailable"
            print(f"Quota statusLine helper: {helper_state} ({result['helper_path']})")
            print(
                f"Quota snapshot: {quota_state} ({result.get('snapshot_path')}; "
                f"{quota.get('reason') or 'fresh'})"
            )
            if not result["ok"]:
                print("Next step: install the recommended global statusLine wiring:")
                print("  ai-task quota setup-statusline --global")
                print("Then open Claude Code in this repo and re-run:")
                print("  ai-task quota setup-statusline --check")
        if not result["ok"]:
            raise SystemExit(1)
        return

    if mode_global:
        dispatcher = quota_statusline_dispatcher_source_path()
        print("Claude Code statusLine setup for ai-task quota supervision")
        print()
        print("Global settings snippet (recommended)")
        print(quota_statusline_global_settings_snippet())
        print()
        print("Install the dispatcher on PATH (example):")
        print('  mkdir -p "$HOME/.local/bin"')
        print(
            f'  ln -sf "{dispatcher}" '
            '"$HOME/.local/bin/ai-task-quota-statusline-dispatch.py"'
        )
        print('  chmod +x "$HOME/.local/bin/ai-task-quota-statusline-dispatch.py"')
        print()
        print(
            "This snippet is repo-agnostic and safe for global Cursor/Claude settings."
        )
        print("Validate from each target repo after Claude Code renders once:")
        print("  ai-task quota setup-statusline --check")
        return

    if mode_project:
        helper = quota_statusline_helper_path(root)
        print("Claude Code statusLine setup for ai-task quota supervision")
        print()
        print("Project-local settings snippet (this repo only)")
        print(quota_statusline_project_settings_snippet(root))
        print()
        print(f"Project helper command: {quota_statusline_shell_command(root)}")
        print(
            "Warning: this snippet is repo-specific and should stay in project-local settings."
        )
        if not helper.is_file():
            print(
                f"Helper is missing at {helper}. Check the matching kit version before restoring this helper."
            )
        print("Validate after Claude Code has rendered the status line:")
        print("  ai-task quota setup-statusline --check")
        return

    helper = quota_statusline_helper_path(root)
    print("Claude Code statusLine setup for ai-task quota supervision")
    print()
    print("Choose setup mode:")
    print("- Recommended global setup: ai-task quota setup-statusline --global")
    print(
        "- Project-local setup for this repo only: ai-task quota setup-statusline --project"
    )
    print()
    print("Use --global for ~/.claude/settings.json or ~/.cursor/cli-config.json.")
    print("Use --project only for repo-local settings.")
    print()
    if not helper.is_file():
        print(
            f"Helper is missing at {helper}. Check the matching kit version before restoring this helper."
        )
    print("Validate after Claude Code has rendered the status line:")
    print("  ai-task quota setup-statusline --check")


def quota_refresh_cmd(
    args: argparse.Namespace, root: Path, policy: dict[str, Any]
) -> None:
    """`ai-task quota refresh` — actively update the quota snapshot."""
    result = quota_refresh(root, policy, force=bool(getattr(args, "force", False)))
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if result.get("refreshed"):
        status = result.get("status", {})
        print(
            f"Quota snapshot refreshed from {result.get('source')} "
            f"at {result.get('snapshot_path')}"
        )
        windows = status.get("windows", []) if isinstance(status, dict) else []
        for view in windows:
            print(
                f"- {view.get('window')}: used {view.get('used_percentage')}% "
                f"({view.get('remaining_before_stop')}% before stop, "
                f"resets {view.get('resets_at') or '?'})"
            )
        return
    print(f"Quota refresh: no-op ({result.get('reason') or 'not refreshed'}).")
    attempts = result.get("attempts", [])
    if isinstance(attempts, list):
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            command = " ".join(str(part) for part in attempt.get("command", []))
            print(f"- {attempt.get('source')}: {attempt.get('reason')} ({command})")


def maybe_refresh_quota_for_dispatch(
    root: Path,
    policy: dict[str, Any],
    *,
    task_ids: list[str],
    phase: str,
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Refresh stale/missing quota before dispatch surfaces make decisions."""
    if not quota_enabled(policy) or not quota_refresh_on_dispatch(policy):
        return {"attempted": False, "reason": "refresh disabled or quota disabled"}
    before = quota_status(root, policy)
    if before.get("available"):
        return {
            "attempted": False,
            "reason": "snapshot already fresh",
            "status": before,
        }
    result = quota_refresh(root, policy)
    after = quota_status(root, policy)
    if after.get("available"):
        return {"attempted": True, "refreshed": True, "status": after, "result": result}
    reason = result.get("reason") or after.get("reason") or "no fresh quota source"
    maybe_auto_log_anomaly(
        root,
        policy,
        phase=phase,
        choice="quota_blind_dispatch",
        task_ids=task_ids,
        run_ids=[],
        state=state,
        signals={
            "before_reason": before.get("reason"),
            "after_reason": after.get("reason"),
            "refresh_result": result,
        },
        reason=f"quota source unavailable at dispatch: {reason}",
    )
    print(
        f"warning: quota refresh unavailable at dispatch ({reason}); "
        "Claude quota admission control remains blind",
        file=sys.stderr,
    )
    return {"attempted": True, "refreshed": False, "status": after, "result": result}


def _resolve_policy_path(root: Path, policy_name: str | None) -> Path:
    """Locate the policy TOML the same way `read_policy` selects it."""
    selected = policy_name or str(read_config(root).get("default_policy", "default"))
    return app_path(root) / "policies" / f"{selected}.toml"


def _fmt_pct(value: Any) -> str:
    """Format a percentage cell for plain output ('-' when absent)."""
    return "-" if value is None else f"{value:g}"


def _print_calibration_size_table(calibration: dict[str, Any]) -> None:
    print("Observed quota delta by Size: (high-confidence single-run samples)")
    print("  size  n   p50    p80    p95    current  recommended")
    for label, _ in QUOTA_CALIBRATION_SIZE_ORDER:
        block = calibration.get("by_size", {}).get(label, {})
        rec = block.get("recommended_percentage")
        rec_note = ""
        if rec is not None and not block.get("enough_for_recommendation"):
            rec_note = " (low n)"
        print(
            f"  {label:<5} {block.get('count', 0):<3} "
            f"{_fmt_pct(block.get('p50')):<6} {_fmt_pct(block.get('p80')):<6} "
            f"{_fmt_pct(block.get('p95')):<6} {_fmt_pct(block.get('current_percentage')):<8} "
            f"{_fmt_pct(rec)}{rec_note}"
        )


def quota_stats_cmd(
    args: argparse.Namespace, root: Path, policy: dict[str, Any]
) -> None:
    """`ai-task quota stats [--json]` — report observed quota deltas and recommendations.

    Advisory only: prints sample counts, p50/p80/p95 observed delta by `Size:` and by
    backend/model, the high/low confidence split, and current-vs-recommended
    reservations. Low-confidence (parallel/partial) samples are excluded from the
    percentiles by default; pass --include-low-confidence to fold them in (less
    trustworthy). Never writes policy.
    """
    include_low = bool(getattr(args, "include_low_confidence", False))
    calibration = aggregate_quota_calibration(
        root, policy, include_low_confidence=include_low
    )
    if getattr(args, "json", False):
        print(json.dumps(calibration, ensure_ascii=False, indent=2))
        return
    buckets = calibration.get("confidence_buckets", {})
    print(
        f"Quota telemetry: {calibration.get('total_samples', 0)} samples "
        f"({buckets.get('high_confidence', 0)} high-confidence, "
        f"{buckets.get('low_confidence', 0)} low-confidence"
        + (
            f", {buckets.get('single_run_without_delta', 0)} without usable delta"
            if buckets.get("single_run_without_delta")
            else ""
        )
        + ")"
    )
    if include_low:
        print("  (including low-confidence samples in percentiles — less trustworthy)")
    _print_calibration_size_table(calibration)
    by_model = calibration.get("by_model", {})
    if by_model:
        print("Observed quota delta by backend/model")
        for model_key, block in by_model.items():
            print(
                f"  {model_key}: n={block.get('count', 0)} "
                f"p50={_fmt_pct(block.get('p50'))} p80={_fmt_pct(block.get('p80'))} "
                f"p95={_fmt_pct(block.get('p95'))}"
            )
    min_samples = calibration.get("min_samples_for_apply")
    high_count = buckets.get("high_confidence", 0)
    if calibration.get("enough_for_apply"):
        print(
            f"Recommendations are advisory. {high_count} high-confidence samples "
            f"meet the {min_samples}-sample apply minimum; review before "
            "`quota calibrate --apply`."
        )
    else:
        print(
            f"Advisory only: {high_count}/{min_samples} high-confidence samples — "
            "below the apply minimum. Calibration is not proof after one unusual "
            "batch; keep the current defaults until more data accumulates."
        )


def quota_calibrate_cmd(
    args: argparse.Namespace, root: Path, policy: dict[str, Any]
) -> None:
    """`ai-task quota calibrate` — suggest (and optionally apply) reservation values.

    Default and `--dry-run`: print the conservative `[quota.reservations]` patch that
    observed telemetry would suggest (p95 rounded up, with a floor), without touching
    policy. `--apply`: write the patch, but only when high-confidence sample count
    meets `[quota] calibration_min_samples` (default 100), and always after creating a
    `<policy>.toml.bak` backup (the same backup path `policy sync` uses). Calibration
    is advisory; it never auto-applies and never overrides the operator's defaults.
    """
    apply = bool(getattr(args, "apply", False))
    as_json = bool(getattr(args, "json", False))
    # --dry-run is the default behavior; only --apply writes. Low-confidence samples
    # are never folded into an apply.
    calibration = aggregate_quota_calibration(
        root, policy, include_low_confidence=False
    )
    patch = quota_calibration_patch(calibration)
    min_samples = calibration.get("min_samples_for_apply")
    high_count = calibration.get("confidence_buckets", {}).get("high_confidence", 0)
    enough = bool(calibration.get("enough_for_apply"))
    result: dict[str, Any] = {
        "applied": False,
        "dry_run": not apply,
        "total_samples": calibration.get("total_samples", 0),
        "high_confidence_samples": high_count,
        "min_samples_for_apply": min_samples,
        "enough_for_apply": enough,
        "patch": patch,
        "recommendations": calibration.get("recommendations", {}),
        "advisory": (
            "Calibration is advisory. Do not treat one unusual batch as proof; "
            "review the per-size sample counts before applying."
        ),
    }

    if not apply:
        if as_json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        print("Calibration is advisory (dry-run): no policy changes written.")
        print(f"High-confidence samples: {high_count} (apply minimum {min_samples}).")
        if not patch:
            print(
                "Suggested [quota.reservations] patch: none — observed p95 matches "
                "the current values, or not enough per-size samples yet."
            )
        else:
            print("Suggested [quota.reservations] patch (p95 rounded up, floored):")
            for policy_key, change in patch.items():
                print(
                    f"  {policy_key} ({change.get('size')}): "
                    f"{change.get('from')} -> {change.get('to')}"
                )
            if not enough:
                print(
                    f"  NOTE: {high_count}/{min_samples} samples — `--apply` is "
                    "refused below the minimum. This is a preview, not proof."
                )
        return

    # --apply path: refuse below the configured minimum; never auto-apply on a thin,
    # possibly unusual batch.
    if not enough:
        die(
            f"refusing to apply calibration: only {high_count} high-confidence "
            f"samples (< {min_samples}). Calibration is advisory and must not be "
            "applied after one unusual batch. Set [quota] calibration_min_samples "
            "lower only if you understand the risk, or wait for more telemetry."
        )
    policy_path = _resolve_policy_path(root, getattr(args, "policy", None))
    if not policy_path.exists():
        die(f"policy not found: {policy_path}")
    if not patch:
        if as_json:
            result["reason"] = "no change"
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return
        print("Calibration: recommended values already match policy; nothing to apply.")
        return
    backup_path, fallback_reason = apply_quota_calibration_patch(policy_path, patch)
    result["applied"] = True
    result["backup_path"] = str(backup_path)
    result["policy_path"] = str(policy_path)
    # calibrate edits the policy in place like policy sync.
    result["edit_fallback_reason"] = fallback_reason
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print(f"Backup: {backup_path}")
    if fallback_reason:
        print(fallback_note(fallback_reason, backup_path))
    print("Applied advisory [quota.reservations] calibration:")
    for policy_key, change in patch.items():
        print(
            f"  {policy_key} ({change.get('size')}): "
            f"{change.get('from')} -> {change.get('to')}"
        )
    print(
        "These are advisory estimates from observed telemetry, not a guarantee; "
        "revert with the backup if a later batch shows they were too low."
    )


def statusline_settings_command(root: Path) -> str | None:
    """Best-effort probe for a statusLine settings command that feeds quota snapshots.

    Looks for a ``statusLine.command`` referencing the ai-task quota helper or
    dispatcher in project-local then global Claude settings (and the Cursor CLI
    config). Diagnostics only: unreadable or unexpected files are skipped.
    """
    candidates = (
        root / ".claude" / "settings.json",
        root / ".claude" / "settings.local.json",
        Path("~/.claude/settings.json").expanduser(),
        Path("~/.cursor/cli-config.json").expanduser(),
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        status_line = raw.get("statusLine") if isinstance(raw, dict) else None
        command = status_line.get("command") if isinstance(status_line, dict) else None
        if isinstance(command, str) and "ai-task-quota-statusline" in command:
            return command
    return None


def quota_doctor_report(root: Path, policy: dict[str, Any]) -> dict[str, Any]:
    """`quota doctor` payload: pass/fail per check with a one-line why.

    Explains why Claude quota admission control did or did not gate: [quota]
    policy switch, statusLine wiring (vendored helper + reachable dispatcher),
    snapshot freshness vs max_snapshot_age_seconds, last headless refresh
    attempt, active reservations vs current windows, and a dry
    ``reservation_decision`` view per Size:. Read-only — never shells out to
    refresh sources and never mutates state. ``blind`` is True when supervision
    is enabled but has no fresh source and headless refresh is unavailable: the
    silent state where waves run to 100% of the window with no pause.
    """
    checks: list[dict[str, Any]] = []

    section_present = isinstance(policy.get("quota"), dict)
    enabled = quota_enabled(policy)
    if not section_present:
        policy_why = (
            "policy has no [quota] section (created by an older ai-task), so quota "
            "supervision defaults to disabled; run `ai-task policy sync` to add "
            "the missing keys"
        )
    elif not enabled:
        policy_why = "[quota] enabled = false — admission control is off in policy"
    else:
        policy_why = "[quota] section present and enabled = true"
    checks.append(
        {"name": "policy", "ok": section_present and enabled, "why": policy_why}
    )

    # statusLine wiring: vendored repo helper + a reachable dispatcher (on PATH
    # or already wired as a settings statusLine command).
    helper = quota_statusline_helper_path(root)
    helper_exists = helper.is_file()
    dispatcher_name = quota_statusline_global_command()
    dispatcher_path = shutil.which(dispatcher_name)
    settings_command = statusline_settings_command(root)
    parts: list[str] = []
    if helper_exists:
        parts.append(f"helper vendored at {helper}")
    else:
        parts.append(f"helper missing at {helper} (compare with the matching kit release)")
    if dispatcher_path:
        parts.append(f"dispatcher on PATH at {dispatcher_path}")
    elif settings_command:
        parts.append(f"statusLine wired via settings command: {settings_command}")
    else:
        parts.append(
            f"dispatcher {dispatcher_name} not on PATH and no statusLine settings "
            "command found (run `ai-task quota setup-statusline --global`)"
        )
    checks.append(
        {
            "name": "statusline",
            "ok": bool(helper_exists and (dispatcher_path or settings_command)),
            "why": "; ".join(parts),
        }
    )

    # Snapshot path, freshness, age vs max_snapshot_age_seconds.
    snapshot = load_quota_snapshot(root, policy)
    max_age = quota_max_snapshot_age_seconds(policy)
    age = snapshot.get("age_seconds")
    age_note = f"{int(age)}s" if isinstance(age, (int, float)) else "unknown"
    if snapshot.get("available"):
        snapshot_why = (
            f"snapshot fresh at {snapshot.get('source_path')} "
            f"(age {age_note} <= max {max_age}s)"
        )
    else:
        snapshot_why = (
            f"{snapshot.get('reason') or 'no fresh quota source'} "
            f"at {snapshot.get('source_path')} (max age {max_age}s)"
        )
    checks.append(
        {"name": "snapshot", "ok": bool(snapshot.get("available")), "why": snapshot_why}
    )

    # Last headless refresh attempt result and source. Refresh counts as
    # unavailable when disabled, unconfigured, or its last attempt failed.
    refresh_enabled = quota_refresh_enabled(policy)
    sources = quota_refresh_sources(policy)
    refresh_state = read_quota_refresh_state(root)
    last_failed = bool(
        refresh_state is not None
        and not refresh_state.get("refreshed")
        and not refresh_state.get("available")
    )
    refresh_available = refresh_enabled and bool(sources) and not last_failed
    if not refresh_enabled:
        refresh_why = (
            "[quota] refresh_enabled = false — headless refresh cannot "
            "re-actualize a stale snapshot"
        )
    elif not sources:
        refresh_why = "no [quota] refresh_sources configured"
    elif refresh_state is None:
        refresh_why = f"no refresh attempt recorded yet (sources: {', '.join(sources)})"
    elif refresh_state.get("refreshed"):
        refresh_why = (
            f"last refresh at {refresh_state.get('at') or '?'} succeeded "
            f"via {refresh_state.get('source') or '?'}"
        )
    elif refresh_state.get("available"):
        refresh_why = (
            f"last refresh at {refresh_state.get('at') or '?'}: snapshot already fresh"
        )
    else:
        refresh_why = (
            f"last refresh at {refresh_state.get('at') or '?'} failed: "
            f"{refresh_state.get('reason') or 'unknown reason'}"
        )
        # Token-stale vs endpoint-down need different operator actions: a 401/403
        # is only fixable by opening the Claude Code app.
        if refresh_state.get("unauthorized"):
            refresh_why += (
                " — OAuth token stale; open the Claude Code app to refresh it"
            )
        else:
            refresh_why += " — endpoint or refresh source unreachable"
    checks.append({"name": "refresh", "ok": refresh_available, "why": refresh_why})

    # When the headless claude.ai sign-in ends. A stale login makes
    # `claude -p` fail while the interactive app still works, so the
    # date is shown here and fails below [quota] login_expiry_warn_days. Reads
    # `claude auth status` locally; an old CLI reports the expiry as unknown.
    login = claude_login_expiry(policy)
    checks.append(
        {"name": "login", "ok": bool(login["ok"]), "why": claude_login_expiry_line(login)}
    )

    # How the headless worker answers permission checks. The bundled
    # no-prompt mode needs Claude Code >= 2.1.319; an older CLI fails here instead
    # of failing every run on an unknown option. Reuses the version read above.
    permissions = claude_permission_mode_report(
        policy.get("backends", {}).get("claude", {}) or {},
        parse_claude_cli_version(login.get("cli_version")),
    )
    checks.append(
        {"name": "permissions", "ok": bool(permissions["ok"]), "why": permissions["why"]}
    )

    # Whether the local Claude Code still accepts that settings JSON.
    # Print mode drops a settings file that fails validation without a word, so the
    # write block and the sandbox would go while runs keep passing. Runs `claude
    # --settings <file> doctor` locally, no model call; always fresh here.
    settings_canary = claude_settings_canary(
        policy.get("backends", {}).get("claude", {}) or {}, root, use_cache=False
    )
    settings_why = settings_canary["why"]
    if settings_canary["ok"] and settings_canary.get("last_passed_version"):
        settings_why += f"; last pass recorded on {settings_canary['last_passed_version']}"
    checks.append(
        {"name": "settings", "ok": bool(settings_canary["ok"]), "why": settings_why}
    )

    # Active reservations vs current windows (informational; stale ones pruned).
    state = load_state(root)
    reservations = active_quota_reservations(state)
    reserved_total = round(quota_reserved_total(state), 3)
    status = quota_status(root, policy)
    window_notes = [
        f"{view.get('window')} {view.get('remaining_before_stop')}% before stop"
        for view in status.get("windows", [])
    ]
    windows_note = (
        f"; windows: {', '.join(window_notes)}" if window_notes else "; no window data"
    )
    if reservations:
        reservations_why = (
            f"{len(reservations)} active reservation(s) holding "
            f"{reserved_total}%{windows_note}"
        )
    else:
        reservations_why = f"no active reservations{windows_note}"
    checks.append({"name": "reservations", "ok": True, "why": reservations_why})

    # Effective stop line and what would gate right now: dry reservation_decision
    # per Size: (no state mutation, nothing reserved).
    available_budget = quota_available_budget(status, state)
    gating: list[dict[str, Any]] = []
    for label, size in (("S", "s"), ("M", "m"), ("L", "l"), ("unknown", "")):
        probe = Task(
            id=f"DOCTOR-{label}",
            title="quota doctor probe",
            status=" ",
            phase="",
            index=0,
            block="",
            priority="",
            size=size,
            depends_on=(),
            agent="auto",
        )
        gating.append(
            {"size": label, **reservation_decision(probe, policy, status, state)}
        )
    admission_active = bool(enabled and status.get("available"))
    if not enabled:
        admission_why = "admission control inactive: quota supervision disabled"
    elif not status.get("available"):
        admission_why = (
            "admission control inert: no fresh quota source, so nothing would "
            "gate right now (documented fail-open)"
        )
    else:
        gated = [item["size"] for item in gating if not item["fits"]]
        admission_why = (
            f"stop line {status.get('stop_line_percentage')}% used; available "
            f"budget {round(available_budget or 0.0, 3)}%"
            + (
                f"; would gate right now: {', '.join(gated)}"
                if gated
                else "; nothing would gate right now"
            )
        )
    checks.append({"name": "admission", "ok": admission_active, "why": admission_why})

    blind = bool(enabled and not status.get("available") and not refresh_available)
    return {
        "ok": all(check["ok"] for check in checks),
        "blind": blind,
        "enabled": enabled,
        "stop_line_percentage": status.get("stop_line_percentage"),
        "available_budget": (
            None if available_budget is None else round(available_budget, 3)
        ),
        "gating": gating,
        "login": login,
        "permissions": permissions,
        "settings_canary": settings_canary,
        "checks": checks,
    }


def quota_doctor_cmd(
    args: argparse.Namespace, root: Path, policy: dict[str, Any]
) -> None:
    """`ai-task quota doctor` — one-command diagnosis of quota admission control.

    Prints pass/fail per check with a one-line why plus the dry gating view per
    Size:. Exits non-zero only when supervision is enabled but blind (no fresh
    source and headless refresh unavailable), because that is the silent state
    where waves run to 100% of the window with no pause.
    """
    report = quota_doctor_report(root, policy)
    if getattr(args, "json", False):
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if report["blind"]:
            verdict = "ENABLED BUT BLIND — admission control cannot gate"
        elif not report["enabled"]:
            verdict = "quota supervision disabled — admission control off"
        elif report["ok"]:
            verdict = "quota admission control is active"
        else:
            verdict = "degraded — see failing checks below"
        print(f"Quota doctor: {verdict}")
        for check in report["checks"]:
            mark = "PASS" if check["ok"] else "FAIL"
            print(f"[{mark}] {check['name']}: {check['why']}")
        print("Reservation dry view (what would gate right now):")
        for item in report["gating"]:
            if not item["fits"]:
                outcome = f"would gate ({item['blocked_reason']})"
            elif report["available_budget"] is None:
                outcome = "would dispatch (quota-blind, nothing gates)"
            else:
                outcome = "would dispatch"
            print(f"- Size {item['size']}: requires {item['required']}% -> {outcome}")
        if report["blind"]:
            print(
                "Next step: restore a quota source — run `ai-task quota refresh`, "
                "then `ai-task quota setup-statusline --check`, and re-run "
                "`ai-task quota doctor`. If refresh keeps failing, check whether "
                "the vendor contract drifted "
                "(see docs/vendor-contract.md)."
            )
    if report["blind"]:
        raise SystemExit(1)


def _retention_rollout_receipt_path(root: Path, policy_name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", policy_name).strip("-") or "default"
    return app_path(root) / "cleanup" / f"policy-retention-rollout-{safe}.json"


def _print_retention_rollout(plan: dict[str, Any], *, dry_run: bool) -> None:
    verb = "would adopt" if dry_run else "adopted"
    print(f"Retention rollout ({verb}, version {plan['version']}):")
    legacy = plan["legacy_missing"]
    custom = plan["preserved_custom"]
    print(
        "  legacy missing: " + (", ".join(legacy) if legacy else "none")
    )
    print(
        "  explicit custom choices kept: "
        + (", ".join(custom) if custom else "none")
    )


def _record_retention_rollout(
    root: Path,
    policy_name: str,
    effective_policy: dict[str, Any],
    plan: dict[str, Any],
) -> None:
    """Write one anonymized, idempotent adoption receipt under runtime cleanup."""

    policy_path = app_path(root) / "policies" / f"{policy_name}.toml"
    storage = effective_policy.get("storage", {})
    storage_values = [
        value for value in storage.values() if isinstance(value, int)
    ] if isinstance(storage, dict) else []
    stable = {
        "schema_version": int(plan["version"]),
        "policy": policy_name,
        "adoption": "standing_bounded_retention",
        "legacy_missing": list(plan["legacy_missing"]),
        "preserved_custom_paths": list(plan["preserved_custom"]),
        "effective": {
            "run_history_enabled": effective_policy.get("run_history", {}).get(
                "retention_enabled"
            )
            is True,
            "project_outputs_enabled": effective_policy.get(
                "project_outputs", {}
            ).get("enabled")
            is True,
            "finite_storage_budgets": bool(storage_values)
            and all(value > 0 for value in storage_values),
        },
        "policy_sha256": hashlib.sha256(policy_path.read_bytes()).hexdigest(),
    }
    receipt_path = _retention_rollout_receipt_path(root, policy_name)
    try:
        previous = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        previous = None
    idempotence_keys = (
        "schema_version",
        "policy",
        "adoption",
        "effective",
        "policy_sha256",
    )
    if isinstance(previous, dict) and all(
        previous.get(key) == stable[key] for key in idempotence_keys
    ):
        _print_retention_rollout(plan, dry_run=False)
        print(f"Retention rollout receipt already current: {receipt_path.relative_to(root)}")
        return
    payload = {**stable, "updated_at": now()}
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = receipt_path.with_name(
        f".{receipt_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    )
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, receipt_path)
    _print_retention_rollout(plan, dry_run=False)
    print(f"Retention rollout receipt: {receipt_path.relative_to(root)}")


def policy_cmd(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    policy_path = app_path(root) / "policies" / f"{args.policy}.toml"
    if not policy_path.exists():
        die(f"policy not found: {args.policy}")
    if args.action == "path":
        print(policy_path)
        return
    if getattr(args, "adopt_retention", False) and args.action != "sync":
        die("--adopt-retention is valid only with `policy sync`")
    if args.action == "sync":
        local = load_toml(policy_path)
        override_errors = model_override_errors(local)
        if override_errors:
            die(f"policy {args.policy}: " + "\n  ".join(override_errors))
        profile = str(local.get("verify", {}).get("default_profile", "none"))
        bundled_template = bundled_template_policy(default_verify_profile=profile)
        rollout = retention_rollout_plan(local, bundled_template)
        adopt_retention = bool(getattr(args, "adopt_retention", False))
        template = policy_template_for_retention_rollout(
            bundled_template,
            local,
            adopt_retention=adopt_retention,
        )
        # A journal-only standing choice must survive adding the executor table
        # to an older policy. Current explicit policy values still win on sync.
        if "default" not in local.get("executor", {}):
            standing = executor_choice(local, tasks=1, waves=1, decisions=read_decisions(root))
            if standing["selection_source"] == "decision":
                template["executor"]["default"] = standing["mode"]
        force = bool(getattr(args, "force", False))
        merged, changes = merge_policy_dicts(template, local, force=force)
        drifts = collect_policy_drift(template, local, force=force)
        # a model_override is kept and reported on every sync, and the
        # bundled model it was checked against is recorded in the merged policy.
        overrides = sync_model_overrides(template, local, merged)
        changes += overrides.changes
        drifts += overrides.drifts
        warnings = overrides.warnings
        if rollout["legacy_missing"] and not adopt_retention:
            warnings.append(
                "bounded retention remains legacy-disabled for missing policy "
                "sections; review `ai-task policy sync --adopt-retention --dry-run`, "
                "then apply it to grant standing authorization"
            )
        if force and (changes or drifts or args.dry_run):
            print(
                "warning: --force overwrites bundled fields from template "
                "(local-only keys/backends and overridden recipe lists such as "
                "verify profile commands are kept)",
                file=sys.stderr,
            )
        if not changes and not drifts:
            print("Policy already in sync.")
            for warning in warnings:
                print(f"Warning: {warning}")
            if args.dry_run:
                if adopt_retention:
                    _print_retention_rollout(rollout, dry_run=True)
                return
            write_policy_baseline(root)
            if adopt_retention:
                _record_retention_rollout(root, args.policy, local, rollout)
            print(f"Policy baseline updated: {APP_DIR}/{POLICY_BASELINE_FILE}")
            return
        if args.dry_run:
            print_policy_sync_report(
                policy_path=policy_path,
                changes=changes,
                drifts=drifts,
                dry_run=True,
                force=force,
                warnings=warnings,
            )
            if adopt_retention:
                _print_retention_rollout(rollout, dry_run=True)
            return
        if not changes:
            write_policy_baseline(root)
            print_policy_sync_report(
                policy_path=policy_path,
                changes=changes,
                drifts=drifts,
                dry_run=False,
                force=force,
                warnings=warnings,
            )
            if adopt_retention:
                _record_retention_rollout(root, args.policy, local, rollout)
            print(f"Policy baseline updated: {APP_DIR}/{POLICY_BASELINE_FILE}")
            return
        backup_path = policy_path.with_suffix(".toml.bak")
        shutil.copy2(policy_path, backup_path)
        # edit the file text in place so comments and layout survive;
        # the full render is only the fallback, and the report says when it ran.
        edited, fallback_reason = edit_policy_text(
            policy_path.read_text(encoding="utf-8"),
            local,
            merged,
            default_policy(default_verify_profile=profile),
        )
        policy_path.write_text(edited, encoding="utf-8")
        write_policy_baseline(root)
        print(f"Backup: {backup_path}")
        if fallback_reason:
            print(fallback_note(fallback_reason, backup_path))
        print_policy_sync_report(
            policy_path=policy_path,
            changes=changes,
            drifts=drifts,
            dry_run=False,
            force=force,
            warnings=warnings,
        )
        if adopt_retention:
            _record_retention_rollout(root, args.policy, merged, rollout)
        print(f"Policy baseline updated: {APP_DIR}/{POLICY_BASELINE_FILE}")
        return
    if args.action == "show":
        print(policy_path.read_text(encoding="utf-8"))
        return
    policy = load_toml(policy_path)
    # `available` is binary-on-PATH; `usable` adds "and it can actually work"
    # — an unauthenticated backend used to read as plain available.
    for row in backends_health(policy, load_state(root)):
        line = (
            f"{row['name']}: enabled={'yes' if row['enabled'] else 'no'} "
            f"available={'yes' if row['available'] else 'no'} "
            f"usable={'yes' if row['usable'] else 'no'} command={row['command']}"
        )
        if not row["usable"] and row["unusable_reason"]:
            line += f" ({row['unusable_reason']})"
        if row["credential_dead"]:
            line += f" [fix: {row['fix']}]"
        print(line)


def watch_run(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    policy = read_policy(root, args.policy)
    state = load_state(root)
    backends = policy.get("backends", {})
    refresh_runs(root, state, policy)
    run_record = find_run(state, args.run_id)
    paths = collect_run_log_paths(run_record, root)
    if not paths:
        die(f"no log files for run {args.run_id}")

    def emit_tail(path: Path) -> None:
        rel = path.relative_to(root)
        print(f"=== {rel} ===")
        content = path.read_text(encoding="utf-8", errors="replace")
        lines = content.splitlines()
        for line in lines[-args.lines :]:
            print(line)

    for path in paths:
        emit_tail(path)
    analysis = apply_supervision(run_record, root, policy, backends)
    if analysis.get("signals"):
        print(f"signals: {', '.join(analysis['signals'])}")
    print(format_run_activity_line(analysis, policy))
    print("Pid alive is not semantic progress. Use IDE chat for interactive work.")

    if not args.follow:
        return

    offsets = {path: path.stat().st_size for path in paths}
    last_activity_line = format_run_activity_line(analysis, policy)
    try:
        while True:
            changed = False
            for path in paths:
                size = path.stat().st_size
                if size <= offsets[path]:
                    continue
                changed = True
                with path.open(encoding="utf-8", errors="replace") as handle:
                    handle.seek(offsets[path])
                    chunk = handle.read()
                    offsets[path] = size
                    if chunk:
                        rel = path.relative_to(root)
                        print(f"=== {rel} (new) ===")
                        print(chunk, end="" if chunk.endswith("\n") else "\n")
            analysis = apply_supervision(run_record, root, policy, backends)
            activity_line = format_run_activity_line(analysis, policy)
            if changed or activity_line != last_activity_line:
                if analysis.get("signals"):
                    print(f"signals: {', '.join(analysis['signals'])}")
                print(activity_line)
                last_activity_line = activity_line
            refresh_runs(root, state, policy)
            time.sleep(1)
    except KeyboardInterrupt:
        print("watch stopped")


def self_test_supervision() -> None:
    policy: dict[str, Any] = {
        "supervision": {"blocked_patterns": list(BLOCKED_WORDS)},
        "backends": {"test": {"limit_patterns": list(LIMIT_WORDS)}},
    }
    assert detect_blocked("Workspace Trust Required", policy)
    assert not detect_blocked("completed successfully", policy)
    assert detect_limit("rate limit exceeded", policy["backends"]["test"])
    # the live cursor-agent wording, and the negative control that
    # keeps an ordinary task failure reading as a task failure.
    assert detect_auth_failure(
        "Error: Authentication required. Please run 'agent login' first, "
        "or set CURSOR_API_KEY environment variable.",
        {},
    )
    assert not detect_auth_failure("Traceback: assertion failed in test_x", {})
    risky = Task(
        id="RISK-001",
        title="migration auth",
        status=" ",
        phase="",
        index=0,
        block="database migration",
        priority="P0",
        size="M",
        depends_on=(),
        agent="auto",
    )
    assert risk_gates(
        risky,
        {"review": {"high_priority": ["P0", "P1"], "require_for_risk_keywords": True}},
    )
    state: dict[str, Any] = {"runs": {}, "leases": {}, "quota_reservations": {}}
    acquire_task_lease(state, "RISK-001", "run-a", "claude")
    assert task_lease_message(state, "RISK-001", False)
    assert task_lease_message(state, "RISK-001", True) is None
    # Quota reservation acquire/release smoke check.
    state["runs"]["run-a"] = {"id": "run-a", "status": "running", "pid": os.getpid()}
    state["quota_reservations"]["run-a"] = {
        "run_id": "run-a",
        "task_id": "RISK-001",
        "percentage": 8.0,
    }
    assert quota_reserved_total(state) == 8.0
    release_quota_reservation(state, "run-a")
    assert quota_reserved_total(state) == 0.0
    # every file lives in a private temp directory. Fixed /tmp
    # paths let two self-tests (pytest -n auto workers, or a live self-test on
    # the same machine) unlink each other's log in the middle of the wait.
    with tempfile.TemporaryDirectory(prefix="ai-task-selftest-") as tmp_name:
        tmp = Path(tmp_name)
        log = tmp / "selftest.log"
        log.write_text("still working\n", encoding="utf-8")
        run = {
            "backend": "test",
            "status": "running",
            "started_at": now(),
            "stdout": str(log),
        }
        analysis = analyze_supervision(run, tmp, policy, policy["backends"])
        assert "blocked_on_user" not in analysis["signals"]

        script = tmp / "stall-test.sh"
        script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
        script.chmod(0o755)
        out = tmp / "stall-out.log"
        err = tmp / "stall-err.log"
        out.touch()
        completed = wait_subprocess_with_supervision(
            [str(script)],
            cwd=tmp,
            prompt_input=None,
            stdout_path=out,
            stderr_path=err,
            policy={
                "supervision": {"stall_timeout_seconds": 2, "auto_stop_on_stall": True}
            },
            stall_timeout=2,
            auto_stop=True,
        )
    assert completed.returncode == 124, completed.returncode
    print("self-test supervision: passed")


def self_test_cmd(args: argparse.Namespace) -> None:
    self_test_supervision()
    _self_test_project(args)


def _self_test_project(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    if app_path(root).exists():
        if not os.path.lexists(app_path(root) / "config.toml") and not os.path.lexists(app_path(root) / "policies"):
            print("self-test: local artifacts only; runtime is not initialized")
            return
        missing = missing_bootstrap_docs(root)
        if missing:
            print(
                "self-test warning: bootstrap delivery docs missing under this repo: "
                f"{', '.join(missing)}. Compare with docs/ in the matching kit release.",
                file=sys.stderr,
            )
        missing_scripts = missing_bootstrap_scripts(root)
        if missing_scripts:
            print(
                "self-test warning: bootstrap helper scripts missing under this "
                f"repo: {', '.join(missing_scripts)}. Compare with scripts/ in the matching kit release.",
                file=sys.stderr,
            )
        policy = read_policy(root)
        # Backend usability, reported without probing the dispatch
        # hot path: an enabled backend whose command is missing, or one remembered
        # as credential-dead, is named here with its fix so the chain is known
        # broken before a limit forces the fallback onto it.
        for row in backends_health(policy, load_state(root)):
            if not row["enabled"] or row["usable"]:
                continue
            fix = f" Fix: {row['fix']}." if row["fix"] else ""
            print(
                f"self-test warning: backend {row['name']} is enabled but not "
                f"usable — {row['unusable_reason']}.{fix} Auto routing skips it; "
                "a run that dies on it is reported as backend_unusable, not a "
                "task failure.",
                file=sys.stderr,
            )
        status = quota_status(root, policy)
        if quota_enabled(policy):
            helper = quota_statusline_helper_path(root)
            if not helper.is_file():
                print(
                    "self-test warning: Claude quota statusLine helper missing "
                    f"at {helper.relative_to(root)}. Check the matching kit release "
                    "before restoring the helper, then run `ai-task quota setup-statusline --global`.",
                    file=sys.stderr,
                )
            if status.get("available"):
                print("self-test quota source: fresh statusLine snapshot available.")
            else:
                reason = status.get("reason") or "no fresh quota source"
                print(
                    "self-test warning: Claude quota source unavailable "
                    f"({reason}); quota admission control is inactive until the "
                    "statusLine snapshot is fresh. Run "
                    "`ai-task quota setup-statusline --global` for setup instructions.",
                    file=sys.stderr,
                )


def complete(args: argparse.Namespace) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    from ai_task.state_files import require_safe_state_ownership

    try:
        require_safe_state_ownership(root, action="run completion")
    except ValueError as exc:
        die(str(exc))
    policy = read_policy(root, args.policy)
    state = load_state(root)
    run_record = find_run(state, args.run_id)
    if retired_handoff(run_record):
        die("cannot complete a retired review attempt")
    if run_record.get("worktree_path") and (
        run_record.get("status") in ACTIVE_WAIT_RUN_STATUSES
        or pid_alive(run_record.get("pid"))
    ):
        die("cannot complete a run whose worktree is still active; stop or finish the worker first")
    # Merge-back gate: with [scope_guard] mode = "require_ack",
    # unacknowledged out-of-scope backlog edits block complete.
    enforce_scope_guard_ack(root, policy, run_record, args.run_id, action="complete")
    task_id = str(run_record.get("task_id", "")).strip()
    if task_id:
        if getattr(args, "require_report", False):
            require_task_report(root, policy, task_id)
        release_gaps = warn_release_contract_gaps(root, policy, task_id)
        if release_gaps:
            print(
                "release contract reminder (check the reviewed commit):",
                file=sys.stderr,
            )
            for gap in release_gaps:
                print(f"  - {gap}", file=sys.stderr)
    from ai_task import runtime_state

    approval = None
    if runtime_state.current() is not None:
        from ai_task.wave_delivery import accept, approval_snapshot

        if run_record.get("accepted_revision"):
            if args.accepted_commit and args.accepted_commit != run_record["accepted_revision"]:
                die("attempt already accepted on another revision")
            print(f"Already done: {args.run_id}")
            return
        approval = approval_snapshot(state, args.run_id)
        args.accepted_commit = accept(root, state, args.run_id, args.accepted_commit)
        run_record["accepted_revision"] = args.accepted_commit
    if getattr(args, "accepted_commit", None):
        from ai_task.delivery_timing import accepted_stage_timing
        from ai_task.engagement import _timing_runs, accepted_commit_timing
        timing = accepted_commit_timing(root, state, run_record, args.accepted_commit)
        run_record["accepted_commit"] = timing
        if "accepted_timing" not in run_record:
            timing_runs = _timing_runs(state)
            attempts = [
                run for run in timing_runs
                if run.get("task_id") == task_id
            ]
            run_record["accepted_timing"] = accepted_stage_timing(
                timing,
                attempts,
                len(attempts),
                [
                    item
                    for item in state.get("wave_checkpoints", {}).values()
                    if isinstance(item, dict)
                ],
                root=root,
                policy=policy,
                member_runs=timing_runs,
            )
        seconds = timing["calendar_seconds"]
        elapsed = f"{seconds:g}s" if seconds is not None else "unknown"
        print(f"First dispatch to accepted commit {timing['sha']}: {elapsed}")
        stages = run_record["accepted_timing"]
        print("Recorded calendar seconds: " + json.dumps({
            **stages["stage_calendar_seconds"], "overlap": stages["overlap_seconds"],
            "uncovered": stages["uncovered_seconds"], "missing_evidence": stages["missing_evidence"],
        }))
    run_record["status"] = "done"
    run_record["completed_at"] = now()
    remove_review_run(state, args.run_id)
    lease = state.get("leases", {}).get(task_id)
    if lease and lease.get("run_id") == args.run_id:
        state["leases"].pop(task_id)
    from ai_task.policy import wave_windows_enabled
    force_release = (runtime_state.current() is None and bool(getattr(args, "force", False))
                     and not wave_windows_enabled(root, policy))
    remove_requested = getattr(args, "remove_worktree", False)
    release_checkout = bool(run_record.get("worktree_path")) and (
        remove_requested or remove_worktree_on_complete(policy)
    )
    def can_complete(latest):
        current = latest["runs"].get(args.run_id)
        if current is None or retired_handoff(current):
            return False
        if approval is not None and approval_snapshot(latest, args.run_id) != approval:
            die("approval changed before completion, review the current candidate")
        return True

    if not save_state(root, state, if_current=can_complete):
        die("cannot complete a missing or retired review attempt")
    if release_checkout and force_release:
        keep_reason = worktree_keep_reason(root, run_record, force=force_release)
        if keep_reason:
            print(f"worktree kept: {keep_reason}")
        else:
            released = release_run_worktree(root, run_record, force=force_release)
            if released["error"]:
                print(f"worktree remove warning: {released['error']}")
            else:
                print("worktree removed")
            if released["branch_deleted"]:
                print(f"branch removed: {released['branch_deleted']}")
            elif released["branch_kept"]:
                print(
                    f"branch kept: {released['branch']} ({released['branch_kept']}); "
                    "pass --force to delete it"
                )
        save_state(root, state)
    from ai_task.housekeeping import automatic_housekeeping
    if remove_requested and not force_release:
        # Legacy completion only. V2 checks persisted policy at the wave window.
        policy = {**policy, "cleanup": {**policy.get("cleanup", {}), "remove_worktree_on_complete": True}}
    outcome = automatic_housekeeping(root, policy, phase="terminal", run_id=args.run_id)
    if release_checkout and not force_release:
        if outcome.get("available") is False:
            print(f"worktree kept: housekeeping unavailable: {outcome['reason']}")
        for row in outcome.get("removed_worktrees", []):
            print(f"worktree removed; preserved: {row['record']}")
            if row.get("branch_deleted"):
                print(f"branch removed: {row['branch_deleted']}")
            elif row["branch_kept"]:
                print(f"branch kept: {run_record.get('worktree_branch', '')} ({row['branch_kept']})")
        for row in outcome.get("new_retained", []):
            if row["stage"] == "worktrees":
                print(f"worktree kept: {row['reason']}")
        for row in outcome.get("pending_worktrees", []):
            print(f"worktree preservation pending: {row['reason']}")
        if outcome.get("known_freed_bytes"):
            print(f"temporary bytes removed: {outcome['known_freed_bytes']}")
    elif outcome.get("changed"):
        print("Housekeeping: " + json.dumps(outcome))
    elif outcome.get("available") is False:
        print(f"Housekeeping retained: {outcome['reason']}")
    print(f"Marked done: {args.run_id}")
    if task_id:
        report_rel = task_report_relpath(task_id, policy)
        written = "present" if task_report_exists(root, task_id, policy) else "not written"
        print(f"Task report (on demand): {report_rel} ({written})")
    print(
        "Release contract: implement run supplies [x], the Progress line, and CHANGELOG; "
        "verify and independently review the commit, then integrate the approved revision before complete."
    )


def engagement_cmd(args: argparse.Namespace) -> None:
    from ai_task.engagement import _emit_engagement_report, engagement_command

    root = selected_root(args.repo)
    require_initialized(root)
    result = engagement_command(root, args, parse_backlog(root), defer_notification=True)
    if args.action in {"start", "report"}:
        from ai_task.housekeeping import automatic_housekeeping
        result["housekeeping"] = automatic_housekeeping(root, read_policy(root),
            phase="adoption" if args.action == "start" else "wave", drain_worktrees=args.action == "report")
    def emit(payload: dict) -> None:
        print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)

    if args.action == "report":
        _emit_engagement_report(root, result, emit)
    else:
        emit(result)


def housekeeping_cmd(args: argparse.Namespace) -> None:
    from ai_task.housekeeping import housekeeping_pass
    from ai_task.state import StateLockTimeoutError

    if getattr(args, "history_review", None) is not None:
        die("--history-review requires an in-place v2 close")
    if getattr(args, "max_bytes", None) is not None:
        die("--max-bytes requires v2 housekeeping --phase close")
    root = selected_root(args.repo)
    require_initialized(root)
    try:
        from ai_task.policy import wave_windows_enabled
        policy = read_policy(root, args.policy)
        if args.phase is None and wave_windows_enabled(root, policy):
            die("planned maintenance requires an explicit --phase")
        phase = args.phase or "wave"
        outcome = housekeeping_pass(root, policy, phase=phase,
            max_seconds=16 if args.max_seconds is None else args.max_seconds,
            max_entries=args.max_entries, max_runs=args.max_runs,
            drain_worktrees=phase in {"wave", "close"} and all(
                limit is None for limit in (args.max_seconds, args.max_entries, args.max_runs)
            ))
    except (ValueError, TypeError, OSError, KeyError, subprocess.SubprocessError, StateLockTimeoutError) as exc:
        die(f"housekeeping refused: {exc}")
    if args.phase == "close":
        health = outcome.get("cleanup_health", {})
        clean = health.get("status") == "clean" and health.get("eligible_leftovers") == 0
        outcome["close_status"] = "clean" if clean else "cleanup_health_blocker"
        if not clean:
            outcome["close_blocker"] = (
                "bounded cleanup did not reach zero eligible leftovers; "
                "continue the reported action before calling the lifecycle clean"
            )
    print(json.dumps(outcome, indent=2))


def storage_cmd(args: argparse.Namespace) -> None:
    from ai_task.storage import storage_command

    try:
        if args.storage_action == "capture-refs":
            from ai_task.capture_refs import (
                inspect_capture_refs,
                recover_capture_transaction,
                resolve_capture_ref,
            )

            root = selected_root(args.repo)
            require_initialized(root)
            if args.capture_action == "inspect":
                outcome = inspect_capture_refs(
                    root, ref=args.ref, max_entries=args.max_entries,
                    max_seconds=args.max_seconds,
                )
            elif args.capture_action == "recover":
                outcome = recover_capture_transaction(
                    root, checkpoint=args.checkpoint, yes=args.yes, dry_run=args.dry_run,
                    max_entries=args.max_entries, max_seconds=args.max_seconds,
                )
            else:
                outcome = resolve_capture_ref(
                    root, ref=args.ref, expected=args.expect,
                    action=args.capture_action, yes=args.yes,
                    record=getattr(args, "record", None),
                    reason=getattr(args, "reason", None),
                    max_entries=args.max_entries, max_seconds=args.max_seconds,
                )
            print(json.dumps(outcome, indent=2))
            return
        storage_command(args)
    except (ValueError, TypeError, OSError, KeyError, subprocess.SubprocessError) as exc:
        die(f"storage operation refused: {exc}")


def state_files_cmd(args: argparse.Namespace) -> None:
    from ai_task.state_files import state_files_command

    try:
        state_files_command(args)
    except (ValueError, TypeError, OSError, KeyError) as exc:
        die(f"state-file operation refused: {exc}")


def run_history_cmd(args: argparse.Namespace) -> None:
    from ai_task.run_history import run_history_command

    try:
        run_history_command(args)
    except (
        ValueError,
        TypeError,
        OSError,
        KeyError,
        TimeoutError,
        subprocess.SubprocessError,
    ) as exc:
        die(f"run-history operation refused: {exc}")


def project_outputs_cmd(args: argparse.Namespace) -> None:
    from ai_task.project_outputs import project_output_command

    project_output_command(args)


def usage_cmd(args: argparse.Namespace) -> None:
    """Collect native observations without launching a provider or estimating bills."""
    import sqlite3

    root = selected_root(args.repo)
    require_initialized(root)
    try:
        if args.usage_action == "report":
            result = usage_report(root, provider=args.provider, task_id=args.task_id)
        else:
            linked_run_id = args.run_id
            if linked_run_id:
                linked = find_run(load_state(root), linked_run_id)
                if linked.get("task_id") != args.task_id:
                    die("usage task id does not match the linked run")
                linked_run_id = str(linked["id"])
            result = record_usage(
                root, Path(args.source).expanduser(), provider=args.provider,
                task_id=args.task_id, stage=args.stage, attempt_id=args.attempt_id,
                run_id=linked_run_id, session_id=args.session_id,
                requested_model=args.requested_model, requested_effort=args.requested_effort,
                cli_version=args.cli_version, started_at=args.started_at,
                finished_at=args.finished_at, exit_code=args.exit_code,
            )
    except (OSError, ValueError, sqlite3.Error) as exc:
        die(f"usage operation refused: {exc}")
    print(json.dumps(result, ensure_ascii=False, indent=2))


class _OnceAction(argparse.Action):
    """Refuse a repeated option instead of silently keeping the last value."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            parser.error(f"{option_string} may be passed only once")
        setattr(namespace, self.dest, True if self.nargs == 0 else values)


def build_parser(*, profile_syntax: bool = False) -> argparse.ArgumentParser:
    from ai_task import mac_coordinator

    coordinator = profile_syntax or mac_coordinator.active()
    parser = argparse.ArgumentParser(
        prog="ai-task", description="Opt-in multi-agent backlog orchestrator"
    )
    parser.add_argument(
        "--repo", help="Repository root. Defaults to current git repository.",
        action=_OnceAction,
    )
    if coordinator:
        parser.allow_abbrev = False
        parser.set_defaults(_coordinator=True)
    from ai_task import external_results

    sub = parser.add_subparsers(dest="command", required=True)
    if not coordinator:
        external_results.add_parser(sub)
    usage_p = sub.add_parser("usage", help="Collect and report Codex/ZCode stage usage")
    usage_sub = usage_p.add_subparsers(dest="usage_action", required=True)
    usage_import = usage_sub.add_parser("import", help="Import one native invocation from an isolated stage")
    usage_import.add_argument("--provider", required=True, choices=("codex", "zcode"))
    usage_import.add_argument("--stage", required=True, choices=USAGE_STAGES)
    usage_import.add_argument("--source", required=True)
    usage_import.add_argument("--task-id", required=True)
    usage_import.add_argument("--attempt-id", required=True)
    usage_import.add_argument("--isolated-stage", action="store_true", required=True,
                              help="Confirm the source belongs entirely to this task and stage")
    for field in ("run-id", "session-id", "requested-model", "requested-effort", "cli-version", "started-at", "finished-at"):
        usage_import.add_argument(f"--{field}")
    usage_import.add_argument("--exit-code", type=int)
    usage_import.set_defaults(func=usage_cmd)
    usage_report_p = usage_sub.add_parser("report", help="Report known counters and missing stage coverage")
    usage_report_p.add_argument("--provider", choices=("codex", "zcode"))
    usage_report_p.add_argument("--task-id")
    usage_report_p.set_defaults(func=usage_cmd)

    lifecycle_p = sub.add_parser("lifecycle", help="Inspect resource journal mode")
    lifecycle_sub = lifecycle_p.add_subparsers(dest="action", required=True)
    lifecycle_sub.add_parser("status")
    if not coordinator:
        history = lifecycle_sub.add_parser("reconcile-history", allow_abbrev=False,
                                           help="Review archived Verify reports and stage a local reboot check")
        history.add_argument("--offline", action=_OnceAction, nargs=0, required=True)
        history.add_argument("--evidence", action=_OnceAction, metavar="FILE")
        history.add_argument("--allow-dependency", action=_OnceAction, metavar="TASK",
                             help="Review one closed prerequisite without releasing its own hold")
        operation = history.add_mutually_exclusive_group(required=True)
        operation.add_argument("--plan", action=_OnceAction, nargs=0)
        for action in ("apply", "finish", "rollback"):
            operation.add_argument("--" + action, action=_OnceAction, metavar="PLAN_SHA256")
        link = lifecycle_sub.add_parser("reconcile-link", allow_abbrev=False,
                                        help="Verify an archived detached external checkout after in-place migration")
        for field in ("checkout", "backup", "bundle", "archive"):
            link.add_argument("--" + field, required=True, action=_OnceAction)
        link.add_argument("--restored", action=_OnceAction, nargs=0)
        decision = link.add_mutually_exclusive_group(required=True)
        decision.add_argument("--plan", action=_OnceAction, nargs=0)
        decision.add_argument("--apply", action=_OnceAction, metavar="PLAN_SHA256")
        for action, description in (
            ("reconcile-worktrees", "Confirm retained external copies after manual Git removal"),
            ("retire-worktrees-backup", "Switch to an independently restored compact backup without deleting files"),
        ):
            removed = lifecycle_sub.add_parser(action, allow_abbrev=False, help=description)
            removed.add_argument("--backup", required=True, action=_OnceAction, metavar="DIRECTORY")
            removed.add_argument("--restored", action=_OnceAction, nargs=0)
            if action == "reconcile-worktrees":
                removed.add_argument("--before-removal", action=_OnceAction, nargs=0,
                                     help="Plan only. Check the full backup against all registered worktrees")
            if action == "retire-worktrees-backup":
                removed.add_argument("--owner-approved", action=_OnceAction, nargs=0,
                                     help="Confirm owner approval of this plan and all exclusions")
            decision = removed.add_mutually_exclusive_group(required=True)
            decision.add_argument("--plan", action=_OnceAction, nargs=0)
            decision.add_argument("--apply", action=_OnceAction, metavar="PLAN_SHA256")
        final = lifecycle_sub.add_parser("finalize-worktrees", allow_abbrev=False,
                                         help="End external retention in guaranteed downtime without deleting files")
        decision = final.add_mutually_exclusive_group(required=True)
        decision.add_argument("--plan", action=_OnceAction, nargs=0)
        decision.add_argument("--apply", action=_OnceAction, metavar="PLAN_SHA256")
        final.add_argument("--owner-approved", action=_OnceAction, nargs=0)
        final.add_argument("--data-preserved", action=_OnceAction, nargs=0,
                           help="Confirm independent preservation of important data outside both backups")
        for option in ("end-pins", "accept-equivalent", "accept-exceptions"):
            final.add_argument("--" + option, action=_OnceAction, metavar="RUN[,RUN...]")
        archives = lifecycle_sub.add_parser("retire-archives", allow_abbrev=False,
                                            help="Retire verified internal worktree archives during downtime")
        decision = archives.add_mutually_exclusive_group(required=True)
        decision.add_argument("--plan", action=_OnceAction, nargs=0)
        decision.add_argument("--apply", action=_OnceAction, metavar="PLAN_SHA256")
        decision.add_argument("--recover-journal", action=_OnceAction, nargs=0,
                              help="Allow SQLite crash recovery only, without applying an archive decision")
        archives.add_argument("--run-id", action=_OnceAction, help="Limit planning and application to one worker")
        archives.add_argument("--owner-approved", action=_OnceAction, nargs=0)
        branches = lifecycle_sub.add_parser("retire-branches", allow_abbrev=False,
                                            help="Retire worker branches after verified worktree retirement")
        decision = branches.add_mutually_exclusive_group(required=True)
        decision.add_argument("--plan", action=_OnceAction, nargs=0)
        decision.add_argument("--apply", action=_OnceAction, metavar="PLAN_SHA256")
        decision.add_argument("--recover-journal", action=_OnceAction, nargs=0)
        branches.add_argument("--owner-approved", action=_OnceAction, nargs=0)
        branches.set_defaults(run_id=None)
        restored = lifecycle_sub.add_parser("preserve-rework", allow_abbrev=False,
                                             help="Check one rework checkout against an independent restoration")
        restored.add_argument("--run-id", action=_OnceAction, required=True)
        restored.add_argument("--backup", action=_OnceAction, required=True, metavar="RESTORE_ROOT")
        decision = restored.add_mutually_exclusive_group(required=True)
        decision.add_argument("--plan", action=_OnceAction, nargs=0)
        decision.add_argument("--apply", action=_OnceAction, metavar="PLAN_SHA256")
        restored.add_argument("--owner-approved", action=_OnceAction, nargs=0)
        restored.add_argument("--restored", action=_OnceAction, nargs=0)
        history_writers = lifecycle_sub.add_parser("finalize-writers", allow_abbrev=False,
                                                    help="End writer holds after all worktrees have been released")
        decision = history_writers.add_mutually_exclusive_group(required=True)
        decision.add_argument("--plan", action=_OnceAction, nargs=0)
        decision.add_argument("--apply", action=_OnceAction, metavar="PLAN_SHA256")
        history_writers.add_argument("--retain-existing", action=_OnceAction, nargs=0,
                                     help="Retain pre-wave in-place history, never release its resources")
        history_writers.add_argument("--include-completed", action=_OnceAction, nargs=0,
                                     help="With --retain-existing, also retain the completed intervening wave")
        history_writers.add_argument("--owner-approved", action=_OnceAction, nargs=0)
        writers = lifecycle_sub.add_parser("reconcile-writers", allow_abbrev=False,
                                           help="Review interrupted writers during guaranteed downtime")
        writers.add_argument("--owner-approved", action=_OnceAction, nargs=0,
                             help="Confirm the listed ordinary launches have no surviving writers, retain all drafts")
        repair = writers.add_mutually_exclusive_group(required=True)
        repair.add_argument("--plan", action=_OnceAction, nargs=0)
        repair.add_argument("--apply", action=_OnceAction, metavar="PLAN_SHA256")
        interrupted = lifecycle_sub.add_parser("reconcile-worker", allow_abbrev=False,
                                              help="Retain one pre-reboot macOS worker as unconfirmed")
        interrupted.add_argument("--session", required=True, action=_OnceAction)
    retry = lifecycle_sub.add_parser("retry", help="Requeue one inspected, suspended v2 resource")
    retry.add_argument("--resource", required=True, action=_OnceAction)
    migrate = lifecycle_sub.add_parser("migrate", allow_abbrev=False)
    if coordinator:
        lifecycle_sub.add_parser("rollback", allow_abbrev=False)
    mode = migrate.add_mutually_exclusive_group(required=True)
    mode.add_argument("--plan", action=_OnceAction, nargs=0)
    mode.add_argument("--from-config", action=_OnceAction, nargs=0,
                      help="Preview the v2 request in .ai-task/config.toml without applying it")
    mode.add_argument("--apply", metavar="PLAN_ID", action=_OnceAction)
    if not coordinator:
        for action, help_text in (
            ("host-candidate", "Identify a local v2 worktree commit before integration"),
            ("host-accept", "Record an independently reviewed, fast-forwarded local commit and retain its worktree"),
        ):
            host = lifecycle_sub.add_parser(action, help=help_text, allow_abbrev=False)
            host.add_argument("--run-id", action=_OnceAction, required=True)
            host.add_argument("--commit", action=_OnceAction, required=True, help="Full Git commit ID")
            if action == "host-accept":
                host.add_argument("--review-sha256", action=_OnceAction, required=True,
                                  help="Approve the exact host-review.json digest received from the reviewer")
        deps = lifecycle_sub.add_parser("retire-dependencies", allow_abbrev=False,
                                        help="Remove verified duplicate dependencies during downtime")
        deps.add_argument("--offline", action=_OnceAction, nargs=0, required=True)
        deps.add_argument("--before-migration", action=_OnceAction, nargs=0,
                          help="Authorize this separate operation in a legacy checkout")
        deps.add_argument("--max-extra-bytes", type=int, action=_OnceAction)
        deps.add_argument("--include-linked", metavar="ABSOLUTE_CHECKOUT", action="append", required=True,
                          help="Repeat for every linked checkout. External copies remain untouched.")
        deps_mode = deps.add_mutually_exclusive_group(required=True)
        deps_mode.add_argument("--plan", action=_OnceAction, nargs=0)
        deps_mode.add_argument("--apply", metavar="PLAN_ID", action=_OnceAction)
        deps_mode.add_argument("--restore-into", metavar="NEW_DIRECTORY", action=_OnceAction)
        retire = lifecycle_sub.add_parser("retire-legacy", allow_abbrev=False,
                                          help="Plan or apply one verified retirement after migration")
        retire.add_argument("--offline", action=_OnceAction, nargs=0, required=True,
                            help="Confirm downtime in every checkout, including retries")
        retire.add_argument("--in-place-outputs", action=_OnceAction, nargs=0,
                            help="Archive one verified interrupted generation after migration in place")
        retire.add_argument("--reviewed-timestamps", action=_OnceAction, nargs=0,
                            help="Review and confirm exact files dated within the legacy publication second")
        choice = retire.add_mutually_exclusive_group(required=True)
        choice.add_argument("--plan", action=_OnceAction, nargs=0)
        choice.add_argument("--apply", metavar="PLAN_ID", action=_OnceAction)
        choice.add_argument("--restore-into", metavar="NEW_DIRECTORY", action=_OnceAction)
        migrate.add_argument("--offline", action=_OnceAction, nargs=0, required=True,
                                   help="Confirm all copies and external writers remain idle through completion or retry")
        migrate.add_argument("--in-place", action=_OnceAction, nargs=0,
                             help="Transfer only runtime metadata and keep historical files in place")
        migrate.add_argument("--max-extra-bytes", action=_OnceAction, type=int,
                             help="Limit extra migration space for --in-place. Repeat on apply and retry")
        migrate.add_argument("--include-linked", metavar="ABSOLUTE_CHECKOUT", action="append", default=[],
                             help="Preserve this linked checkout including any verified empty local state. "
                                  "Repeat for every linked checkout on both plan and apply.")
    if coordinator:
        accept = lifecycle_sub.add_parser("accept", allow_abbrev=False)
        accept.add_argument("--run-id", action=_OnceAction, required=True)
    lifecycle_p.set_defaults(func=lifecycle_cmd)

    init_p = sub.add_parser("init", help="Initialize .ai-task in the current repo")
    init_p.add_argument(
        "--force", action="store_true", help="Compatibility flag. Existing v2 projects are verified without changes."
    )
    init_p.add_argument(
        "--worktrees",
        action="store_true",
        help="Force worktrees_enabled = true (default: true when cwd is a git repo)",
    )
    init_p.add_argument(
        "--no-worktrees",
        action="store_true",
        help="Set worktrees_enabled = false even in a git repo",
    )
    init_p.add_argument(
        "--ownership",
        choices=OWNERSHIP_CHOICES,
        default="auto",
        help=(
            "Whose repository this is. auto: own when origin "
            "matches own_remotes in the profile config, foreign otherwise. "
            "foreign keeps .ai-task/ out of git through .git/info/exclude."
        ),
    )
    init_p.set_defaults(func=init_repo)

    engagement_p = sub.add_parser("engagement", help="Start/resume compact delivery measurement (JSON)")
    engagement_sub = engagement_p.add_subparsers(dest="action", required=True)
    for action in ("start", "status", "report", "wait"):
        command = engagement_sub.add_parser(action)
        command.add_argument("--session-id", required=action == "start", help="Stable identifier for this chat/session")
        if action == "start":
            command.add_argument("--new", action="store_true", help="Explicitly replace the previous engagement")
        if action == "wait":
            command.add_argument("--kind", choices=("quota", "access", "owner"), required=True)
            command.add_argument("--started-at", required=True)
            command.add_argument("--ended-at", help="Omit only for an ongoing recorded wait")
        command.set_defaults(func=engagement_cmd)

    dor_p = sub.add_parser(
        "dor", help="Check backlog Definition of Ready (metadata and deps)"
    )
    dor_p.add_argument("--task-id", help="Check one task id only")
    dor_p.add_argument(
        "--all-tasks", action="store_true", help="Include done and deferred tasks"
    )
    dor_p.add_argument("--json", action="store_true", help="Print gaps as JSON")
    dor_p.set_defaults(func=dor_cmd)

    order_p = sub.add_parser(
        "backlog-order",
        help="List open tasks in execution order (explicit-deps: deps, then priority, then file)",
    )
    order_p.add_argument("--policy")
    order_p.add_argument(
        "--strict",
        action="store_true",
        help="When .ai-task exists: exit 1 if any open task fails DoR",
    )
    order_p.add_argument(
        "--json", action="store_true", help="Print ordered task objects as JSON"
    )
    order_p.add_argument(
        "--autonomous",
        action="store_true",
        help="Headless dispatch: exclude Agent: human (owner-only) tasks; list them separately",
    )
    order_p.set_defaults(func=backlog_order_cmd)

    plan_p = sub.add_parser("plan", help="Prepare prioritized task packets")
    plan_batch = plan_p.add_mutually_exclusive_group()
    plan_batch.add_argument("--batch", type=int)
    plan_batch.add_argument(
        "--auto-batch",
        action="store_true",
        help="Use policy [batch].auto_target as wave size cap",
    )
    plan_p.add_argument("--backend", default="auto")
    plan_p.add_argument("--policy")
    plan_p.add_argument(
        "--strict",
        action="store_true",
        help="Exit 1 if any open task fails DoR (metadata lines, deps, P0/P1 Risk)",
    )
    plan_p.add_argument(
        "--json",
        action="store_true",
        help="Default v2 JSON preview omits review_stack and rejects --bulk",
    )
    plan_p.add_argument(
        "--bulk",
        action="store_true",
        help="Enforce delivery scenario handshake before planning",
    )
    plan_p.add_argument(
        "--no-bulk-check",
        action="store_true",
        help="Skip scenario handshake when --bulk is set (for testing or manual override)",
    )
    plan_p.add_argument(
        "--autonomous",
        action="store_true",
        help="Exclude Agent: human (owner-only) tasks from the batch; implied by --bulk",
    )
    plan_p.set_defaults(func=plan)

    parallel_p = sub.add_parser(
        "parallel-plan",
        help="Analyze batch for safe parallel waves (decision support for teamlead)",
    )
    parallel_batch = parallel_p.add_mutually_exclusive_group()
    parallel_batch.add_argument("--batch", type=int)
    parallel_batch.add_argument(
        "--auto-batch",
        action="store_true",
        help="Use policy [batch].auto_target as wave size cap",
    )
    parallel_p.add_argument("--policy")
    parallel_p.add_argument("--json", action="store_true")
    parallel_p.set_defaults(func=parallel_plan_cmd)

    decision_p = sub.add_parser(
        "decision", help="Teamlead decision journal for analytics"
    )
    decision_sub = decision_p.add_subparsers(dest="decision_action", required=True)
    dlog = decision_sub.add_parser("log", help="Append a decision record")
    dlog.add_argument("--phase", required=True)
    dlog.add_argument("--choice", required=True)
    dlog.add_argument("--reason", required=True)
    dlog.add_argument("--task-ids", help="Comma-separated task ids")
    dlog.add_argument("--run-ids", help="Comma-separated run ids")
    dlog.add_argument("--signals-json", help="JSON object with signals/evidence")
    dlog.add_argument("--json", action="store_true")
    dlog.set_defaults(func=decision_log_cmd)
    dresult = decision_sub.add_parser(
        "result", help="Set result and reflection on a decision"
    )
    dresult.add_argument(
        "decision_id", nargs="?", help="Decision id (default: latest pending)"
    )
    dresult.add_argument("result", choices=["good", "bad", "unknown", "pending"])
    dresult.add_argument("--reflection", default="")
    dresult.add_argument(
        "--force",
        action="store_true",
        help="Allow marking good when run_ids is empty (suppresses warning)",
    )
    dresult.set_defaults(func=decision_result_cmd)
    dreflect = decision_sub.add_parser(
        "reflect", help="Suggest results for pending decisions"
    )
    dreflect.add_argument("--since", metavar="DURATION", help="e.g. 7d")
    dreflect.add_argument("--json", action="store_true")
    dreflect.add_argument(
        "--strict",
        action="store_true",
        help="Exit non-zero if pending would be good without stored run_ids",
    )
    dreflect.set_defaults(func=decision_reflect_cmd)
    dcheck = decision_sub.add_parser(
        "check-overrides",
        help="Detect parallel-plan vs logged parallel choices",
    )
    dcheck.add_argument("--since", metavar="DURATION", help="e.g. 7d")
    dcheck.add_argument("--policy")
    dcheck.add_argument("--json", action="store_true")
    dcheck.add_argument(
        "--dry-run",
        action="store_true",
        help="Report overrides without updating decisions.jsonl",
    )
    dcheck.set_defaults(func=decision_check_overrides_cmd)
    danalytics = decision_sub.add_parser(
        "analytics", help="Aggregate decision outcomes"
    )
    danalytics.add_argument("--since", metavar="DURATION")
    danalytics.add_argument(
        "--trend",
        action="store_true",
        help="Print only the value trend across engagements/repos",
    )
    danalytics.add_argument(
        "--json", action="store_true", help="JSON to stdout (same as --format json)"
    )
    danalytics.add_argument(
        "--format",
        choices=["text", "json", "md", "html"],
        default="text",
        help="text, json, md (md+html files), or html (factual html+md files only)",
    )
    danalytics.set_defaults(func=decision_analytics_cmd)
    dingest = decision_sub.add_parser(
        "ingest",
        help="Propose judgment stubs from state.json (retries, verify fail, verdicts)",
    )
    dingest.add_argument("--since", metavar="DURATION", help="e.g. 30d")
    dingest.add_argument(
        "--dry-run",
        action="store_true",
        help="Print proposed stubs only (default when --apply is omitted)",
    )
    dingest.add_argument(
        "--apply",
        action="store_true",
        help="Append proposed stubs to decisions.jsonl (requires --confirm)",
    )
    dingest.add_argument(
        "--confirm",
        action="store_true",
        help="Acknowledge append; required with --apply",
    )
    dingest.add_argument("--json", action="store_true")
    dingest.set_defaults(func=decision_ingest_cmd)

    retro_p = sub.add_parser(
        "retro",
        help="Factual decision reports + retro packet for ai-task-retro",
    )
    retro_p.add_argument("--since", metavar="DURATION", help="e.g. 30d")
    retro_p.add_argument(
        "--open", action="store_true", help="Print file:// paths to reports and packet"
    )
    retro_p.set_defaults(func=retro_cmd)

    verdict_p = sub.add_parser(
        "verdict", help="Record delivery verdict on a run"
    )
    verdict_p.add_argument("run_id")
    verdict_p.add_argument("verdict", choices=list(VERDICT_VALUES))
    verdict_p.add_argument("--retire-attempt", action="store_true", help="Legacy flag. Ordinary v2 refuses this option and retains the attempt")
    verdict_p.add_argument(
        "--reflection", default="", help="Optional note stored on the run record"
    )
    verdict_p.set_defaults(func=verdict_cmd)

    run_p = sub.add_parser("run", help="Start an agent run for an eligible task")
    run_p.add_argument(
        "task", nargs="?", help="Task id. Defaults to highest-priority eligible task."
    )
    if coordinator:
        run_p.allow_abbrev = False
        run_p.add_argument("--isolated", action="store_true", help="Run the isolated Mac writer")
    run_p.add_argument("--backend", default="auto")
    run_p.add_argument(
        "--no-provider-probes", action="store_true",
        help="Prepare an explicit commandless in-session backend in quota pool none without provider calls",
    )
    run_p.add_argument("--codex-model", metavar="MODEL_ID", action=_OnceAction,
                       help="Versioned Luna, Terra, Sol or Astra id for this Codex dispatch only")
    run_p.add_argument("--codex-effort", choices=("low", "medium", "high"),
                       help="Set reasoning effort for this Codex worker dispatch")
    run_p.add_argument(
        "--devin-model",
        metavar="MODEL_ID",
        action=_OnceAction,
        help="Devin model id for this dispatch only (e.g. swe-2-high, swe-2-max); "
        "replaces --model in the effective argv without editing policy",
    )
    run_p.add_argument(
        "--zcode-model",
        metavar="MODEL_ID",
        action=_OnceAction,
        help="ZCode provider/model id for this dispatch only (e.g. "
        "account:zai-start-plan/GLM-5.3-Flash); written to the run-owned provider "
        "configuration without editing the seed or policy",
    )
    run_p.add_argument(
        "--zcode-effort",
        metavar="LEVEL",
        action=_OnceAction,
        help="ZCode native reasoning effort for this dispatch only (e.g. max); "
        "written to the run-owned provider configuration without editing the "
        "seed or policy",
    )
    run_p.add_argument("--policy")
    run_p.add_argument("--dry-run", action="store_true")
    run_p.add_argument("--issue-only", action="store_true",
                       help="Prepare a v2 run without starting a worker")
    run_p.add_argument("--run-id", action=_OnceAction,
                       help="Stable id for issuing or retrying one v2 run")
    run_p.add_argument(
        "--wait",
        action="store_true",
        help="Wait for completion and fall back on detected limit errors",
    )
    run_p.add_argument(
        "--confirm-risk",
        action="store_true",
        help="Allow run when review/risk gates match (P0/P1, risk keywords)",
    )
    run_p.add_argument(
        "--risk-ack",
        metavar="REASON",
        help=(
            "Clear risk-keyword gates only (not P0/P1 approval) with a logged "
            "reason; distinct from --confirm-risk"
        ),
    )
    run_p.add_argument(
        "--take-lease",
        action="store_true",
        help="Override an existing task lease held by another run",
    )
    run_p.add_argument(
        "--bulk",
        action="store_true",
        help="Enforce delivery scenario handshake before run; applies only when no specific task is given",
    )
    run_p.add_argument(
        "--no-bulk-check",
        action="store_true",
        help="Skip scenario handshake when --bulk is set",
    )
    run_p.add_argument(
        "--autonomous",
        action="store_true",
        help="Headless dispatch: exclude Agent: human tasks from default selection (implied when no task id is given); explicit run <id> is unaffected",
    )
    run_p.add_argument(
        "--seed-from",
        metavar="RUN_ID",
        help=(
            "Legacy flag unavailable in v2. Carry a rejected candidate into the "
            "fresh retry worktree; explicit, never automatic"
        ),
    )
    run_p.add_argument(
        "--seed-base",
        metavar="SHA",
        help="Required with --seed-from: the intended base commit of the fresh worktree",
    )
    run_p.add_argument(
        "--seed-record",
        metavar="VERSION",
        help="Preservation record version when the source attempt has several",
    )
    run_p.set_defaults(func=run)

    packet_p = sub.add_parser("packet", help="Regenerate task packets")
    packet_sub = packet_p.add_subparsers(dest="packet_action", required=True)
    refresh_p = packet_sub.add_parser(
        "refresh", help="Rebuild packet with pending inbox notes"
    )
    refresh_p.add_argument("task_id", help="Backlog task id")
    refresh_p.add_argument("--backend", default="auto")
    refresh_p.add_argument("--policy")
    refresh_p.set_defaults(func=packet_refresh)

    status_p = sub.add_parser("status", help="Show run and backend status")
    status_p.add_argument("--policy")
    status_p.add_argument(
        "--no-provider-probes", action="store_true",
        help="Skip provider calls. V2 status is already read-only",
    )
    status_p.add_argument(
        "--task", help="Backlog task id for routing hints (default: next eligible)"
    )
    status_p.add_argument(
        "--json", action="store_true", help="Compact default v2 preview without quota or supervision signals"
    )
    status_p.add_argument(
        "--current-attempt", action="store_true",
        help="Include bounded current Claude attempt evidence (requires --json)",
    )
    status_p.add_argument(
        "--require-report",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    status_p.set_defaults(func=status)

    wait_runs_p = sub.add_parser(
        "wait-runs",
        help="Wait until named detached runs are no longer running or paused",
    )
    wait_runs_p.add_argument(
        "run_ids", nargs="+", help="Run ids returned by ai-task run"
    )
    wait_runs_p.add_argument("--policy")
    wait_runs_p.add_argument(
        "--interval", type=float, default=30.0, help="Polling interval in seconds"
    )
    wait_runs_p.add_argument(
        "--timeout", type=float, default=3600.0, help="Maximum wait time in seconds"
    )
    wait_runs_p.add_argument(
        "--json", action="store_true", help="Print final run statuses as JSON"
    )
    wait_runs_p.add_argument(
        "--resume-on-quota",
        action="store_true",
        help=(
            "Keep waiting through waiting_quota: sleep until the window resets "
            "(+resume_margin_seconds), probe Claude, and re-launch the same packet "
            "in the same worktree up to the resume_max_attempts budget"
        ),
    )
    wait_runs_p.set_defaults(func=wait_runs)

    scenario_p = sub.add_parser(
        "scenario", help="Delivery scenario handshake helpers"
    )
    scenario_sub = scenario_p.add_subparsers(dest="scenario_action", required=True)
    scenario_check_p = scenario_sub.add_parser(
        "check",
        help=(
            "Resolve a fresh saved scenario, policy default or conservative wave_full "
            "for routine delivery (no authorization effect)"
        ),
    )
    scenario_check_p.add_argument(
        "--max-stale-days",
        type=int,
        default=None,
        help=(
            "Max age in days before scenario is considered stale "
            f"(default: policy [scenario] stale_days, {SCENARIO_STALE_DAYS})"
        ),
    )
    scenario_check_p.add_argument("--json", action="store_true")
    scenario_check_p.set_defaults(func=scenario_check_cmd)

    cooldown_p = sub.add_parser(
        "cooldown", help="Inspect or clear backend cooldown state"
    )
    cooldown_sub = cooldown_p.add_subparsers(dest="cooldown_action")
    cooldown_clear = cooldown_sub.add_parser(
        "clear", help="Remove a backend cooldown entry"
    )
    cooldown_clear.add_argument("backend", help="Backend name from policy")
    cooldown_clear.add_argument("--policy")
    cooldown_clear.add_argument(
        "--force",
        action="store_true",
        help="Required; does not bypass vendor rate limits",
    )
    cooldown_clear.set_defaults(func=cooldown_cmd)

    worker_done_p = sub.add_parser(
        "worker-done",
        help="Record an in-session subagent's outcome on its run",
    )
    worker_done_p.add_argument("run_id")
    worker_done_p.add_argument("--outcome", required=True, choices=IN_SESSION_OUTCOMES)
    worker_done_p.add_argument("--worker-stopped", action="store_true",
                               help="Host confirmed the worker stopped (required for partial and limited)")
    worker_done_p.add_argument("--limit-signal", choices=IN_SESSION_LIMIT_SIGNALS,
                               help="Provider signal for limited. Never pass a raw response or secret")
    worker_done_p.add_argument(
        "--agent-id",
        default="",
        help="Agent id the Agent tool returned; model and effort are read from that "
        "subagent's Claude Code transcript",
    )
    worker_done_p.add_argument(
        "--model", default="", help="Model the subagent ran on, when no transcript is read"
    )
    worker_done_p.add_argument(
        "--effort", default="", help="Reasoning effort, when no transcript is read"
    )
    worker_done_p.add_argument(
        "--final-file", default="", help="File holding the subagent's final answer"
    )
    worker_done_p.add_argument(
        "--final-text", default="", help="The subagent's final answer as text"
    )
    worker_done_p.add_argument("--note", default="", help="Short cause, e.g. for a failure")
    worker_done_p.add_argument("--policy")
    worker_done_p.set_defaults(func=worker_done_cmd)

    executor_p = sub.add_parser(
        "executor",
        help="Resolve request/project/default executor; batch size never prompts",
    )
    executor_p.add_argument("--tasks", type=int, default=1, help="Tasks in the batch")
    executor_p.add_argument("--waves", type=int, default=1, help="Waves in the batch")
    executor_p.add_argument(
        "--named",
        choices=list(EXECUTOR_MODES),
        help="Current engagement mode; never re-asked and never changes the standing project choice",
    )
    executor_p.add_argument(
        "--no-questions",
        action="store_true",
        help="Suppress explicit [executor] confirm opt-in; otherwise ordinary selection already needs no question",
    )
    executor_p.add_argument("--json", action="store_true")
    executor_p.add_argument("--policy")
    executor_p.set_defaults(func=executor_cmd)

    pin_p = sub.add_parser(
        "pin",
        help="Pin one backend for the whole wave (overrides Agent:, no fallback)",
    )
    pin_p.add_argument(
        "backend",
        nargs="?",
        help="Backend name, or auto to resolve the next task's worker once; omit to show the pin",
    )
    pin_p.add_argument(
        "--clear",
        action="store_true",
        help="Remove the wave-level backend pin",
    )
    pin_p.add_argument("--policy")
    pin_p.set_defaults(func=pin_cmd)

    quota_p = sub.add_parser(
        "quota", help="Inspect Claude subscription quota windows and reserve stop line"
    )
    quota_sub = quota_p.add_subparsers(dest="quota_action", required=True)
    quota_status_p = quota_sub.add_parser(
        "status",
        help="Report quota windows, used percent, reset, reserve stop line, freshness",
    )
    quota_status_p.add_argument("--policy")
    quota_status_p.add_argument(
        "--json", action="store_true", help="Machine-readable quota status"
    )
    quota_status_p.set_defaults(func=quota_cmd)

    quota_doctor_p = quota_sub.add_parser(
        "doctor",
        help="Explain why quota admission control did or did not gate (pass/fail per check)",
    )
    quota_doctor_p.add_argument("--policy")
    quota_doctor_p.add_argument(
        "--json", action="store_true", help="Machine-readable doctor report"
    )
    quota_doctor_p.set_defaults(func=quota_cmd)

    quota_probe_p = quota_sub.add_parser(
        "probe",
        help="Live global quota read from a primary v2 Git checkout with worktrees",
    )
    quota_probe_p.add_argument(
        "--json", action="store_true", help="Machine-readable probe result"
    )
    quota_probe_p.set_defaults(func=quota_probe_cmd)

    quota_setup_p = quota_sub.add_parser(
        "setup-statusline",
        help="Print statusLine setup or check the repository helper and quota availability",
    )
    quota_setup_p.add_argument("--policy")
    mode_group = quota_setup_p.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--global",
        dest="global_mode",
        action="store_true",
        help="Print repo-agnostic snippet for global settings (recommended)",
    )
    mode_group.add_argument(
        "--project",
        dest="project_mode",
        action="store_true",
        help="Print repo-local snippet with absolute --repo helper path",
    )
    quota_setup_p.add_argument(
        "--check",
        action="store_true",
        help="Validate helper presence and a fresh quota snapshot",
    )
    quota_setup_p.add_argument(
        "--json", action="store_true", help="Machine-readable setup check result"
    )
    quota_setup_p.set_defaults(func=quota_cmd)

    quota_refresh_p = quota_sub.add_parser(
        "refresh",
        help="Actively refresh the quota snapshot from configured headless sources",
    )
    quota_refresh_p.add_argument("--policy")
    quota_refresh_p.add_argument(
        "--force",
        action="store_true",
        help="Run a live-source refresh even when the current snapshot is fresh",
    )
    quota_refresh_p.add_argument(
        "--json", action="store_true", help="Machine-readable refresh result"
    )
    quota_refresh_p.set_defaults(func=quota_cmd)

    quota_stats_p = quota_sub.add_parser(
        "stats",
        help="Observed quota deltas (p50/p80/p95) by Size: and current vs recommended reservations",
    )
    quota_stats_p.add_argument("--policy")
    quota_stats_p.add_argument(
        "--json", action="store_true", help="Machine-readable calibration stats"
    )
    quota_stats_p.add_argument(
        "--include-low-confidence",
        action="store_true",
        help="Fold low-confidence (parallel/partial) samples into percentiles (less trustworthy)",
    )
    quota_stats_p.set_defaults(func=quota_cmd)

    quota_calibrate_p = quota_sub.add_parser(
        "calibrate",
        help="Suggest (or, with --apply, write) [quota.reservations] from observed telemetry",
    )
    quota_calibrate_p.add_argument("--policy")
    quota_calibrate_p.add_argument(
        "--json", action="store_true", help="Machine-readable calibration result"
    )
    quota_calibrate_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the suggested patch without writing (default behavior)",
    )
    quota_calibrate_p.add_argument(
        "--apply",
        action="store_true",
        help="Write the patch to policy (refused below [quota] calibration_min_samples; backs up first)",
    )
    quota_calibrate_p.set_defaults(func=quota_cmd)

    watch_p = sub.add_parser("watch", help="Tail run logs and show supervision signals")
    watch_p.add_argument("run_id")
    watch_p.add_argument("--lines", type=int, default=20)
    watch_p.add_argument(
        "--follow", action="store_true", help="Keep tailing until Ctrl+C"
    )
    watch_p.add_argument("--policy")
    watch_p.set_defaults(func=watch_run)

    test_p = sub.add_parser("self-test", help="Run built-in supervision checks")
    test_p.set_defaults(func=self_test_cmd)

    pause_p = sub.add_parser("pause", help="Pause a running process")
    pause_p.add_argument("run_id")
    pause_p.set_defaults(func=pause_run)

    stop_p = sub.add_parser("stop", help="Stop a running process")
    stop_p.add_argument("run_id")
    stop_p.set_defaults(func=stop_run)

    inventory_p = sub.add_parser("resume-plan", help="Inspect existing delivery without dispatch or state changes")
    inventory_p.add_argument("--worktree-evidence", action=_OnceAction, metavar="CSV",
                             help="Compare independently recovered run_id,commit pairs for absent v2 worktrees")
    inventory_p.add_argument("--json", action="store_true")
    inventory_p.add_argument("--closure-first", action="store_true", help="Rank existing work and necessary prerequisites")
    inventory_p.add_argument("--handoff", action="store_true", help="Show only the next step, holds and owner questions")
    inventory_p.add_argument("--original-id", action="append", default=[], metavar="ID",
                             help="Count closure against this original cohort and focus recommendations (repeatable)")
    inventory_p.set_defaults(func=resume_plan_cmd)

    resume_p = sub.add_parser("resume", help="Resume a paused process")
    resume_p.add_argument("run_id")

    native_resume_p = sub.add_parser("session-resume", help="Explicitly continue the same retained ZCode/Devin native session")
    native_resume_p.add_argument("run_id")
    native_resume_p.add_argument("--prompt", required=True)
    native_resume_p.add_argument("--dry-run", action="store_true")
    native_resume_p.add_argument("--timeout-seconds", type=int, default=3600)
    native_resume_p.add_argument("--confirm-risk", action="store_true", help="Reauthorize current risk gates explicitly")
    native_resume_p.add_argument("--risk-ack", help="Acknowledge keyword-only gates with a logged reason")
    native_resume_p.set_defaults(func=session_resume_cmd)
    resume_p.set_defaults(func=resume_run)

    sup_p = sub.add_parser(
        "supersede", help="Retain a stale attempt or an inspected, interrupted worker issuance"
    )
    sup_p.add_argument("run_id")
    sup_p.add_argument("--manual-issuance", help="Return an inspected --issue-only handoff by exact transition id")
    sup_p.add_argument("--retain-failed-revision", metavar="SHA",
                       help="Confirm the independently checked full commit of a superseded v2 failure for retention")
    sup_p.add_argument("--by", help="Run id that delivered the task instead")
    sup_p.add_argument("--reason", help="Why the stale record is closed")
    sup_p.set_defaults(func=supersede_run)

    note_p = sub.add_parser("note", help="Record a user note for active or future work")
    note_p.add_argument("message")
    note_p.add_argument("--run-id")
    note_p.add_argument(
        "--task-id", help="Backlog task id to attach note to (for next packet)"
    )
    note_p.add_argument(
        "--scope", choices=["queued", "running", "review", "future"], default="running"
    )
    note_p.set_defaults(func=note)

    verify_p = sub.add_parser(
        "verify", help="Run configured verify profile (lint/tests)",
        description=(
            "Managed v2 approval needs a current receipt for the candidate commit. "
            "An empty profile (including none) can exit 0 and allow packet creation without a receipt. "
            "Use --run-id RUN --profile PROFILE with verification commands, then check "
            "ai-task verify-receipt --run-id RUN --json --schema-version 2."
        ),
    )
    verify_p.add_argument(
        "--run-id", help="Run id (preferred; writes verify-report.md)"
    )
    verify_p.add_argument(
        "--task-id", help="Resolve profile from task block; cwd is repo root"
    )
    verify_p.add_argument("--profile", help="Override profile for this invocation")
    verify_p.add_argument(
        "--select-test", dest="verify_test_paths", action="append", metavar="PATH",
        help="Select an allowed test path for a profile with required_inputs (repeatable)",
    )
    verify_p.add_argument("--preparation-mode", help="Select a preparation mode declared by the profile")
    verify_p.add_argument(
        "--replace-inputs", action="store_true",
        help="Replace the recorded test selection and preparation mode with explicit inputs",
    )
    verify_p.add_argument("--reuse-from", metavar="RUN_ID", help="Compare an opted-in expensive check with a previous passing run")
    verify_p.add_argument("--expect-candidate", metavar="JSON", help="Require the exact clean worktree, policy and inputs for a fresh Verify")
    verify_p.add_argument("--command-runner", metavar="JSON", help="Trusted argv prefix for each guarded Verify command")
    verify_p.add_argument("--auxiliary", action="store_true", help="Keep guarded Verify separate from delivery evidence")
    verify_p.add_argument("--auxiliary-token", metavar="UUID", help="Bind an auxiliary Verify to the approved caller attempt")
    verify_p.add_argument("--policy")
    verify_p.add_argument(
        "--dry-run", action="store_true", help="Print profile and commands only"
    )
    verify_p.add_argument(
        "--skip",
        action="store_true",
        help="Skip verify (only if allow_skip = true in policy)",
    )
    verify_p.set_defaults(func=verify_cmd)

    verify_receipt_p = sub.add_parser(
        "verify-receipt", help="Read the exact checkout receipt from configured Verify",
    )
    verify_receipt_p.add_argument("--run-id", required=True, help="Exact run id")
    verify_receipt_p.add_argument("--json", action="store_true", help="Machine-readable receipt (default)")
    verify_receipt_p.add_argument("--auxiliary", action="store_true", help="Read the auxiliary Verify receipt")
    verify_receipt_p.add_argument("--auxiliary-token", metavar="UUID", help="Expected approved caller attempt for the auxiliary receipt")
    verify_receipt_p.add_argument(
        "--schema-version", type=int, choices=(1, 2), default=1, help="Request a receipt schema (default: 1)",
    )
    verify_receipt_p.set_defaults(func=verify_receipt_cmd)

    index_preflight_p = sub.add_parser(
        "index-preflight",
        help="Read-only diagnostic: explain what an index-tree snapshot carries for declared paths",
    )
    index_preflight_p.add_argument(
        "--require",
        dest="require",
        action="append",
        metavar="PATH",
        help="Repo-relative path the consumer's index snapshot must carry (repeatable)",
    )
    index_preflight_p.add_argument(
        "--json", action="store_true", help="Machine-readable report"
    )
    index_preflight_p.set_defaults(func=index_preflight_cmd)

    wave_p = sub.add_parser(
        "wave-checkpoint",
        help="Record concurrent review and full-checkpoint branches for one wave candidate",
    )
    wave_sub = wave_p.add_subparsers(dest="wave_action", required=True)
    wave_start = wave_sub.add_parser("start", help="Bind a stable id to an immutable candidate")
    wave_start.add_argument("checkpoint_id")
    wave_start.add_argument("--revision", required=True, help="Full candidate Git SHA")
    wave_start.add_argument("--task-ids", nargs="+", required=True)
    wave_start.add_argument("--run-ids", nargs="+", required=True)
    wave_start.add_argument("--replace-candidate", action="store_true")
    wave_start.add_argument("--at", help="Timezone-aware observed timestamp")
    wave_start.set_defaults(func=wave_checkpoint_cmd)

    wave_review = wave_sub.add_parser(
        "review", help="Record the existing independent reviewer as one wave branch"
    )
    wave_review.add_argument("checkpoint_id")
    wave_review.add_argument("review_action", choices=("start", "pass", "fail", "cancel"))
    wave_review.add_argument("session_id")
    wave_review.add_argument("--revision", required=True)
    wave_review.add_argument("--run-id", required=True)
    wave_review.add_argument("--at")
    wave_review.add_argument("--evidence")
    wave_review.add_argument("--reason")
    wave_review.set_defaults(func=wave_checkpoint_cmd)

    wave_full = wave_sub.add_parser(
        "full", help="Run the required full checkpoint without a shell"
    )
    wave_full.add_argument("checkpoint_id")
    wave_full.add_argument("--revision", required=True)
    wave_full.add_argument("--at", help="Observed branch start timestamp")
    wave_full.add_argument("--evidence")
    wave_full.add_argument("command", nargs="+")
    wave_full.set_defaults(func=wave_checkpoint_cmd)

    wave_retry = wave_sub.add_parser("retry-full", help="Re-arm failed full after proven same-candidate input preparation")
    wave_retry.add_argument("checkpoint_id")
    wave_retry.add_argument("--revision", required=True)
    wave_retry.add_argument("--reason", required=True)
    wave_retry.add_argument("--evidence", required=True)
    wave_retry.set_defaults(func=wave_checkpoint_cmd)

    wave_cancel = wave_sub.add_parser(
        "cancel", help="Cancel a pending or running full-checkpoint branch"
    )
    wave_cancel.add_argument("checkpoint_id")
    wave_cancel.add_argument("--revision", required=True)
    wave_cancel.add_argument("--at")
    wave_cancel.add_argument("--reason")
    wave_cancel.set_defaults(func=wave_checkpoint_cmd)

    wave_status = wave_sub.add_parser("status", help="Show current fan-in state")
    wave_status.add_argument("checkpoint_id", nargs="?")
    wave_status.set_defaults(func=wave_checkpoint_cmd)

    session_p = sub.add_parser("review-session", help="Record a boundary of a real independent reviewer session")
    session_p.add_argument("run_id")
    session_p.add_argument("action", choices=("start", "finish", "interrupt"))
    session_p.add_argument("session_id", help="Stable id for this uninterrupted review interval")
    session_p.add_argument("--revision", help="Reviewed commit SHA when known")
    session_p.add_argument("--at", help="Observed timezone-aware timestamp (default: now)")
    session_p.set_defaults(func=review_session_cmd)

    delivery_event_p = sub.add_parser(
        "delivery-event",
        help="Record observed worker-check, handoff, push and terminal-CI timing",
    )
    delivery_event_p.add_argument("run_id")
    delivery_event_p.add_argument(
        "kind", choices=("worker", "worker-check", "handoff", "push", "ci")
    )
    delivery_event_p.add_argument("event_id", help="Stable id for idempotent replay")
    delivery_event_p.add_argument(
        "action",
        choices=(
            "launch", "result", "start", "finish", "observed", "success",
            "failed", "denied", "failure", "cancelled",
        ),
    )
    delivery_event_p.add_argument(
        "--at", help="Observed timezone-aware timestamp (default: now)"
    )
    delivery_event_p.add_argument("--sha", help="Published or checked Git SHA")
    delivery_event_p.add_argument(
        "--outcome", choices=("success", "failure", "cancelled")
    )
    delivery_event_p.add_argument("--exit-code", type=int)
    delivery_event_p.add_argument("--command-hash")
    delivery_event_p.add_argument("--started-at")
    delivery_event_p.add_argument(
        "--classification",
        choices=("addressed", "allowed_broad", "unauthorized_broad", "unclassified"),
        help="Declared-boundary class of an imported worker-check event",
    )
    delivery_event_p.set_defaults(func=delivery_event_cmd)

    worker_event_p = sub.add_parser(
        "worker-event",
        help="Record in-session activity or resolve late activity after confirming stop",
    )
    worker_event_p.add_argument("run_id")
    worker_event_p.add_argument("action", choices=("launch", "result", "progress", "stopped"),
                                help="Use progress while working. Use stopped only to resolve late activity")
    worker_event_p.add_argument("--at", help="Observed timezone-aware timestamp")
    worker_event_p.set_defaults(func=worker_event_cmd)

    worker_check_p = sub.add_parser(
        "worker-check",
        help="Run a worker-local check and record its start, end and outcome",
        epilog="--tail N before -- keeps full output in the run check log and "
        "prints only the last N lines; the producer's exit code is preserved",
    )
    worker_check_p.add_argument("run_id")
    worker_check_p.add_argument("check_id", help="Stable id; use a new id for a retry")
    worker_check_p.add_argument("--policy")
    worker_check_p.add_argument(
        "--workspace-receipt", action="store_true",
        help="Keep advisory receipts in an isolated detached Codex checkout",
    )
    worker_check_p.add_argument(
        "--package-scratch", action="store_true",
        help="Give the policy-approved workspace packager one disposable archive output",
    )
    worker_check_p.add_argument(
        "--tail", type=int, metavar="N",
        help="Retain complete output and display its last N lines; preserve producer status",
    )
    worker_check_p.add_argument("command", nargs=argparse.REMAINDER)
    worker_check_p.set_defaults(func=worker_check_cmd)

    release_p = sub.add_parser(
        "release",
        help="Run and observe an authorized push or required CI, or confirm local-only",
    )
    release_p.add_argument("run_id")
    release_p.add_argument("release_action", choices=("push", "ci", "local-only"))
    release_p.add_argument("--event-id", help="Stable id for an idempotent replay")
    release_p.add_argument("command", nargs=argparse.REMAINDER)
    release_p.set_defaults(func=release_cmd)

    review_p = sub.add_parser("review", help="Create a review packet for a run")
    review_p.add_argument("run_id")
    review_p.add_argument("--policy")
    review_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Write and print review-skills.json from changed paths and task context without creating a packet or running Codex",
    )
    review_p.add_argument(
        "--codex",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Add (or skip) the codex exec review pass for this call; "
            "default: [review.codex] enabled in the policy"
        ),
    )
    review_p.add_argument(
        "--codex-only",
        action="store_true",
        help=(
            "Refresh review-skills.json, run the Codex pass and update findings and the run record. "
            "Keep the existing packet, run status and queue"
        ),
    )
    review_p.add_argument(
        "--json", action="store_true",
        help="With --codex-only, emit the pass status and findings count. Exit 0 only for ok, even with findings.",
    )
    codex_target = review_p.add_mutually_exclusive_group()
    codex_target.add_argument(
        "--codex-base", metavar="BRANCH", help="Compare against BRANCH instead of the original issued base SHA"
    )
    codex_target.add_argument(
        "--codex-commit",
        metavar="SHA",
        help="Review one commit instead of comparing against the issued base",
    )
    review_p.set_defaults(func=review)

    cleanup_p = sub.add_parser("cleanup", help="Legacy cleanup, unavailable for ordinary v2 delivery")
    cleanup_p.add_argument("--maintain", action="store_true", help="Bounded standing preserve-before-release maintenance")
    cleanup_p.add_argument("--max-runs", type=int, default=1)
    cleanup_p.add_argument("--max-entries", type=int, default=10000)
    cleanup_p.add_argument("--max-seconds", type=float, default=10)
    cleanup_p.add_argument("--retry-run", help="Retry one inspected maintenance barrier; native removal receipts still block retries")
    cleanup_p.add_argument("--recover-removal", metavar="RUN_ID",
                           help="Recover one exactly verified failed native removal; use --dry-run to inspect")
    cleanup_p.add_argument("--dry-run", action="store_true")
    cleanup_p.add_argument(
        "--remove-worktrees",
        action="store_true",
        help="Legacy only. Remove stale run worktrees",
    )
    cleanup_p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Legacy only. With --remove-worktrees, also remove worktrees that are guarded: "
            "uncommitted changes in the working tree, or a branch with commits "
            "ahead of the default branch. Discards that work"
        ),
    )
    cleanup_p.add_argument("--preserve-dirty", action="store_true", help="Privately preserve one terminal checkout before removing it")
    cleanup_p.add_argument("--run-id", help="Select a single run for maintenance or preservation; resumes a pending capture")
    cleanup_p.add_argument("--keep-ignored", action="append", default=[], help="Require this path, including otherwise skipped cache output; repeat as needed")
    cleanup_p.set_defaults(func=cleanup)

    restore_p = sub.add_parser("worktree-restore", help="Legacy restore, unavailable for ordinary v2 delivery")
    restore_p.add_argument("record", help="Restore record under .ai-task/preserved/")
    restore_p.add_argument("destination", help="New checkout directory (must not exist)")
    restore_p.set_defaults(func=worktree_restore)

    seed_p = sub.add_parser(
        "seed",
        help="Legacy only. Carry a rejected candidate into a run worktree",
    )
    seed_p.add_argument(
        "source_run_id",
        help="Rejected attempt run id with a preserved or preservable worktree",
    )
    seed_p.add_argument(
        "--into",
        required=True,
        metavar="RUN_ID",
        help="Destination run id; must own .ai-task/worktrees/<id>",
    )
    seed_p.add_argument(
        "--base",
        required=True,
        metavar="SHA",
        help="Declared base commit of the destination worktree",
    )
    seed_p.add_argument(
        "--record",
        metavar="VERSION",
        help="Preservation record version when the source has several",
    )
    seed_p.add_argument("--policy")
    seed_p.set_defaults(func=seed_cmd)

    upkeep_p = sub.add_parser("housekeeping", help="Maintain delivery storage and finish recoverable wave worktrees")
    upkeep_p.add_argument("--phase", choices=("adoption", "terminal", "wave", "close"))
    upkeep_p.add_argument("--policy")
    upkeep_p.add_argument("--max-seconds", type=float)
    if not coordinator:
        upkeep_p.add_argument("--history-review", action=_OnceAction, metavar="plan|SHA256",
                              help="inventory retained history for an explicit in-place v2 close without release")
        upkeep_p.add_argument("--max-bytes", type=int, action=_OnceAction,
                              help="explicit v2 close payload budget, 1..4294967296 bytes")
    upkeep_p.add_argument("--max-entries", type=int,
                          help="per-stage entry limit; worktrees receive 30000 at delivery boundaries by default")
    upkeep_p.add_argument("--max-runs", type=int,
                          help="per-stage owner limit; worktrees receive three at delivery boundaries by default")
    upkeep_p.add_argument("--json", action="store_true")
    upkeep_p.set_defaults(func=housekeeping_cmd)

    from ai_task.worktree_cache import worktree_cache_command

    cache_p = sub.add_parser("worktree-cache", help="Historical checkout cache commands, unavailable in ordinary v2")
    cache_sub = cache_p.add_subparsers(dest="cache_action", required=True)
    for action in ("preview", "evict"):
        cache_item = cache_sub.add_parser(action)
        cache_item.add_argument("--run-id", required=True)
        cache_item.add_argument("--policy")
        cache_item.add_argument("--max-seconds", type=float, default=10)
        cache_item.add_argument("--max-entries", type=int, default=30000)
        if action == "evict":
            cache_item.add_argument("--yes", action="store_true")
        cache_item.set_defaults(func=worktree_cache_command)

    storage_p = sub.add_parser(
        "storage", help="Use storage audit in ordinary v2. Other subcommands are historical"
    )
    storage_sub = storage_p.add_subparsers(dest="storage_action", required=True)
    item = storage_sub.add_parser("audit")
    item.add_argument("--policy")
    item.add_argument("--max-entries", type=int, default=10000)
    item.add_argument("--max-seconds", type=float, default=3)
    item.add_argument("--json", action="store_true")
    item.set_defaults(func=storage_cmd)
    item = storage_sub.add_parser("adopt-policy", help="Historical only, unavailable in ordinary v2")
    item.add_argument("--from-template", action="store_true")
    item.set_defaults(func=storage_cmd)

    capture = storage_sub.add_parser("capture-refs", help="Historical capture-ref resolution, unavailable in ordinary v2")
    capture_sub = capture.add_subparsers(dest="capture_action", required=True)
    for action in ("inspect", "adopt", "discard"):
        item = capture_sub.add_parser(action)
        item.add_argument("--ref", required=action != "inspect", help="Exact private capture ref")
        item.add_argument("--max-entries", type=int, default=10000)
        item.add_argument("--max-seconds", type=float, default=3 if action == "inspect" else 10)
        if action != "inspect":
            item.add_argument("--expect", required=True, help="Inspected object identity")
            item.add_argument("--yes", action="store_true")
        if action == "adopt":
            item.add_argument("--record", required=True, help="Immutable preservation record whose blobs survive")
        if action == "discard":
            item.add_argument("--reason", required=True, help="Explicit operator decision, 10..500 characters")
        item.set_defaults(func=storage_cmd)
    item = capture_sub.add_parser("recover", help="Resume one journaled native capture-ref transaction")
    item.add_argument("--checkpoint", required=True, help="Exact capture checkpoint identifier")
    item.add_argument("--max-entries", type=int, default=10000)
    item.add_argument("--max-seconds", type=float, default=10)
    mode = item.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--yes", action="store_true")
    item.set_defaults(func=storage_cmd)

    state_files_p = sub.add_parser(
        "state-files",
        help="Legacy diagnostic interface. Unavailable in ordinary v2",
    )
    state_files_sub = state_files_p.add_subparsers(
        dest="state_files_action", required=True
    )
    for action in ("audit", "doctor"):
        item = state_files_sub.add_parser(action)
        item.add_argument("--max-entries", type=int, default=256)
        item.add_argument("--max-seconds", type=float, default=1)
        item.add_argument("--json", action="store_true")
        item.set_defaults(func=state_files_cmd)
    item = state_files_sub.add_parser("inspect")
    item.add_argument("--path", required=True)
    item.set_defaults(func=state_files_cmd)
    for action in ("adopt", "discard"):
        item = state_files_sub.add_parser(action)
        item.add_argument("--path", required=True)
        item.add_argument("--yes", action="store_true")
        item.set_defaults(func=state_files_cmd)

    history_p = sub.add_parser(
        "run-history",
        help="Historical terminal-run retention, unavailable in ordinary v2",
    )
    history_sub = history_p.add_subparsers(
        dest="run_history_action", required=True
    )
    for action in ("audit", "maintain"):
        item = history_sub.add_parser(action)
        item.add_argument("--policy")
        item.add_argument("--max-entries", type=int, default=10000)
        item.add_argument("--max-seconds", type=float, default=3)
        item.add_argument("--max-runs", type=int, default=1)
        item.set_defaults(func=run_history_cmd)
    item = history_sub.add_parser("adopt-policy", help="Historical only, unavailable in ordinary v2")
    item.add_argument("--from-template", action="store_true")
    item.set_defaults(func=run_history_cmd)

    project_outputs_p = sub.add_parser(
        "project-outputs",
        help="Use publish in v2. Other project output operations are historical",
    )
    project_outputs_sub = project_outputs_p.add_subparsers(
        dest="project_output_action", required=True
    )
    for action in ("publish", "bind-receipt"):
        item = project_outputs_sub.add_parser(action)
        item.add_argument("--policy")
        item.add_argument("--name", required=True)
        item.add_argument("--path", required=True)
        if action == "publish":
            item.add_argument("--evidence", action="append", default=[])
            _publication_options(item)
        item.set_defaults(func=project_outputs_cmd)
    for action in ("audit", "maintain"):
        item = project_outputs_sub.add_parser(action)
        item.add_argument("--policy")
        item.add_argument("--max-entries", type=int, default=10000)
        item.add_argument("--max-seconds", type=float, default=3)
        if action == "maintain":
            item.add_argument("--max-generations", type=int, default=1)
        item.set_defaults(func=project_outputs_cmd)

    maintenance_p = sub.add_parser(
        "maintenance-archives",
        help="Historical recovery archives, unavailable in ordinary v2",
    )
    maintenance_sub = maintenance_p.add_subparsers(
        dest="maintenance_archive_action", required=True
    )
    item = maintenance_sub.add_parser("audit")
    item.add_argument("--max-entries", type=int, default=10000)
    item.add_argument("--max-seconds", type=float, default=3)
    item.add_argument("--json", action="store_true")
    item.set_defaults(func=maintenance_archive_command)
    for action in ("register", "adopt"):
        item = maintenance_sub.add_parser(action)
        item.add_argument("--path", required=True)
        item.add_argument("--producer", required=True)
        item.add_argument("--content-id", required=True)
        item.add_argument("--purpose", required=True)
        item.add_argument("--owner-task")
        item.add_argument("--owner-run")
        item.add_argument("--created-at")
        item.add_argument(
            "--decision", choices=("retained", "accepted", "expired"),
            default="retained",
        )
        item.add_argument("--duplicate-of")
        item.add_argument("--protected", action="store_true")
        item.add_argument("--pinned", action="store_true")
        item.add_argument("--owner-link", action="append", default=[])
        item.set_defaults(func=maintenance_archive_command)
    item = maintenance_sub.add_parser("clean")
    item.add_argument("--path", required=True)
    item.add_argument("--yes", action="store_true")
    item.add_argument("--max-entries", type=int, default=10000)
    item.add_argument("--max-seconds", type=float, default=3)
    item.set_defaults(func=maintenance_archive_command)

    artifacts_p = sub.add_parser("artifacts", help="Ordinary v2 supports register and pin here. For audits use storage audit")
    artifacts_sub = artifacts_p.add_subparsers(dest="artifact_action", required=True)
    for action in ("audit", "clean", "maintain", "adopt-policy", "adopt-legacy"):
        item = artifacts_sub.add_parser(action, help="Historical only, unavailable in ordinary v2")
        item.add_argument("--max-entries", type=int, default=10000)
        item.add_argument("--max-seconds", type=float, default=3)
        item.add_argument("--json", action="store_true")
        if action == "clean":
            item.add_argument("--yes", action="store_true")
        if action == "adopt-policy":
            item.add_argument("--from-template", action="store_true")
        if action == "adopt-legacy":
            item.set_defaults(max_entries=100)
            item.add_argument("--dry-run", action="store_true")
            item.add_argument("--reassess-run", help="Reassess one inspected legacy refusal without clearing cleanup barriers")
        item.set_defaults(func=artifact_command)
    item = artifacts_sub.add_parser("register")
    _publication_options(item)
    item.add_argument("--run-id", required=True)
    item.add_argument("--path", required=True, help="Repository-relative artifact path")
    item.add_argument("--kind", choices=("temporary", "preserved", "protected"), required=True)
    item.add_argument("--expires-at", help="Explicit UTC ISO timestamp")
    item.add_argument("--reproducible", action="store_true")
    item.add_argument("--duplicate-of", help="Separate surviving preservation JSON")
    item.set_defaults(func=artifact_command)
    item = artifacts_sub.add_parser(
        "publish-workspace-packages", help="Publish owned package scratch for one inactive detached worker",
    )
    item.add_argument("--run-id", required=True)
    item.set_defaults(func=publish_workspace_packages_cmd)
    item = artifacts_sub.add_parser("pin")
    item.add_argument("--run-id", required=True)
    item.add_argument("--clear", action="store_true")
    item.set_defaults(func=artifact_command)
    item = artifacts_sub.add_parser(
        "snapshot-restore", help="Historical snapshot restoration, unavailable in ordinary v2"
    )
    item.add_argument("--run-id", required=True)
    item.add_argument("destination", help="New destination directory")
    item.set_defaults(func=artifact_command)

    prune_p = sub.add_parser(
        "prune",
        help="Legacy prune, unavailable for ordinary v2 delivery",
    )
    prune_p.add_argument("--run-id", help="Prune one run id")
    prune_p.add_argument(
        "--older-than",
        metavar="DURATION",
        help="Prune runs finished before now-DURATION (e.g. 7d, 24h)",
    )
    prune_p.add_argument(
        "--keep-last",
        type=int,
        metavar="N",
        help="Per task_id, keep N newest prune-eligible runs",
    )
    prune_p.add_argument(
        "--include-failed",
        action="store_true",
        help="Also prune runs in failed status",
    )
    prune_p.add_argument(
        "--cleanup-reports",
        action="store_true",
        help="Remove cleanup-*.json older than --older-than",
    )
    prune_p.add_argument(
        "--dry-run", action="store_true", help="List targets without deleting"
    )
    prune_p.add_argument("--yes", action="store_true", help="Confirm destructive prune")
    prune_p.set_defaults(func=prune_runs)

    policy_p = sub.add_parser(
        "policy", help="Inspect or sync policy and backend availability"
    )
    policy_p.add_argument(
        "action",
        choices=["show", "path", "backends", "sync"],
        nargs="?",
        default="show",
    )
    policy_p.add_argument("--policy", default="default")
    policy_p.add_argument(
        "--dry-run",
        action="store_true",
        help="With sync: print merge diff without writing policy",
    )
    policy_p.add_argument(
        "--force",
        action="store_true",
        help="With sync: overwrite all bundled fields from template (local-only keys kept)",
    )
    policy_p.add_argument(
        "--adopt-retention",
        action="store_true",
        help=(
            "With sync: adopt missing bounded-retention sections and record an "
            "anonymized receipt; explicit local choices remain unchanged"
        ),
    )
    policy_p.set_defaults(func=policy_cmd)

    done_p = sub.add_parser("complete", help="Mark a run done in .ai-task state")
    done_p.add_argument("--accepted-commit", metavar="SHA",
                        help="Record calendar time from the task's first dispatch to its accepted Git commit")
    done_p.add_argument("run_id")
    done_p.add_argument("--policy")
    done_p.add_argument(
        "--remove-worktree",
        action="store_true",
        help=(
            "Legacy request. V2 defers cleanup to the wave window and respects "
            "persisted policy and worktree protections"
        ),
    )
    done_p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Legacy branch deletion option. In v2 this does not force "
            "deletion or override cleanup policy"
        ),
    )
    done_p.add_argument(
        "--require-report",
        action="store_true",
        help=(
            "Exit 1 when the task report (tasks/<TASK-ID>.md by default) is missing "
            "for this run's task. Reports are optional unless this flag is passed"
        ),
    )
    done_p.set_defaults(func=complete)

    report_p = sub.add_parser(
        "report",
        help="Generate rich HTML analytics report to .ai-task/reports/report.html",
    )
    report_p.add_argument("--output", metavar="FILE", help="Override output path.")
    report_p.add_argument(
        "--since",
        metavar="SPEC",
        default=None,
        help=(
            "Keep dated runs at or after cutoff (finished_at, then completed_at, then created_at). Keep the full backlog. "
            "SPEC: (1) relative — '7d', '24h', '30m'; "
            "(2) date only — 'YYYY-MM-DD' (00:00:00 UTC on that day); "
            "(3) ISO-8601 datetime — '2026-05-20T14:00:00Z' or '2026-05-20T14:00:00+03:00' "
            "(naive datetime treated as UTC). "
            "Mutually exclusive with --last."
        ),
    )
    report_p.add_argument(
        "--last",
        metavar="N",
        type=int,
        default=None,
        help=(
            "Keep up to N latest dated attempts, including retries, by created_at, "
            "falling back to finished_at then completed_at. Exclude undated runs. "
            "Mutually exclusive with --since."
        ),
    )
    report_p.set_defaults(func=report_cmd)

    return parser


def _publication_options(parser: argparse.ArgumentParser) -> None:
    for name in ("source", "manifest", "attempt", "generation"):
        parser.add_argument("--" + name, type=int if name == "generation" else str,
                            action=_OnceAction, help=f"v2 publication {name}")


def _migration_required(root: Path) -> None:
    if not project_mode.present(app_path(root)):
        die(f"project is not initialized. Run ai-task --repo {shlex.quote(str(root))} init")
    die(f"legacy project is read-only. Stop writes in every checkout, then plan migration with "
        f"ai-task --repo {shlex.quote(str(root))} lifecycle migrate --offline --plan")


def _v2_dispatch(project: project_mode.Project, args: argparse.Namespace) -> None:
    from ai_task import artifacts, issuance, project_outputs

    if args.func is resume_plan_cmd:
        return resume_plan_cmd(args, project=project)
    if (args.func in (plan, status) and args.json and not args.policy
            and not any(getattr(args, key, False) for key in ("current_attempt", "task", "require_report"))):
        from ai_task.v2_commands import preview

        return preview(project, args)
    if args.func is run and (getattr(args, "issue_only", False) or getattr(args, "dry_run", False)):
        print(json.dumps(issuance.issue_run(project, args)))
    elif args.command == "project-outputs" and getattr(args, "project_output_action", None) == "publish":
        project_outputs.project_outputs_cmd_v2(project, args)
    elif args.command == "artifacts" and getattr(args, "artifact_action", None) == "register":
        artifacts.artifact_command_v2(project, args)
    elif args.command == "artifacts" and getattr(args, "artifact_action", None) == "pin":
        from ai_task.run_acceptance import pin_run

        print(json.dumps(pin_run(resource_journal.Journal(project.root), args.run_id, clear=args.clear)))
    else:
        from ai_task.wave_delivery import dispatch

        dispatch(project, args)


def lifecycle_cmd(args: argparse.Namespace) -> None:
    from ai_task.v2_commands import dispatch

    root = requested_root(args.repo)
    dispatch(root, args)


def main(argv: list[str] | None = None) -> int:
    # This client must never discover a checkout or fall back to a project command.
    raw = sys.argv[1:] if argv is None else argv
    if raw and raw[0] == "--profile-trial":
        from ai_task.profile_cli import trial

        return trial(raw[1:])
    if raw and raw[0] == "--profile-trial-client":
        from ai_task.profile_channel import trial_client

        return trial_client(raw[1:])
    from ai_task import profile_scope

    if profile_scope._current.get() is not None:
        die("profile commands require the authorized channel")
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "results":
            from ai_task import external_results

            if args.func is not external_results.command:
                die("unknown external results handler")
            external_results.command(requested_root(args.repo), args)
            return 0
        if getattr(args, "_coordinator", False):
            from ai_task import migration_commands

            migration_commands.dispatch(requested_root(args.repo), args)
            return 0
        if getattr(args, "offline", False):
            from ai_task import migration_commands

            if "--offline" not in raw or not any(token == "--repo" or token.startswith("--repo=") for token in raw):
                die("manual migration requires explicit --repo and --offline")
            if args.command == "lifecycle" and args.action == "reconcile-history":
                from ai_task import v2_commands

                v2_commands.dispatch(requested_root(args.repo), args)
                return 0
            migration_commands.offline(args)
            return 0
        if (args.func in (housekeeping_cmd, engagement_cmd)
                or (args.func is storage_cmd and args.storage_action == "audit")):
            from ai_task.v2_commands import dispatch

            if dispatch(requested_root(args.repo), args):
                return 0
            _migration_required(requested_root(args.repo))
        if args.command == "self-test" and project_mode.standalone_supervision(requested_root(args.repo)):
            self_test_supervision()
            return 0
        # A standalone queue belongs to the requested checkout, even when
        # its Git coordinator is absent or has a different runtime mode.
        if (args.command == "backlog-order" and not getattr(args, "strict", False)
                and getattr(args, "policy", None) is None):
            checkout = requested_root(args.repo)
            if not project_mode.present(app_path(checkout)):
                _print_backlog_order(checkout, args, standalone=True)
                return 0
        if args.command not in ("init", "lifecycle"):
            # Default deny also covers future handlers that do not use selected_root.
            # Capture-ref commands validate the bounded canonical evidence themselves.
            separate_check = (
                args.command == "state-files" and args.state_files_action in ("audit", "doctor", "inspect")
            ) or (
                args.command == "storage" and getattr(args, "storage_action", None) == "capture-refs"
            )
            # Only stdout analytics can read a partially usable run history.
            # Keep full registration checks and validate state before reading decisions.
            stdout_analytics = args.func is decision_analytics_cmd and args.format in ("text", "json")
            project = project_mode.resolve_project(
                requested_root(args.repo), check_state=not (separate_check or stdout_analytics),
                strict_registration=not separate_check,
                describe_conflicts=args.func is resume_plan_cmd and args.repo is not None,
            )
            if project.mode != "legacy":
                _v2_dispatch(project, args)
                return 0
            diagnostics = (
                args.func in (resume_plan_cmd, backlog_order_cmd, dor_cmd, self_test_cmd, index_preflight_cmd)
                or (args.func is state_files_cmd and args.state_files_action in ("audit", "inspect"))
                or stdout_analytics
            )
            if not diagnostics:
                _migration_required(project.root)
        args.func(args)
    except project_mode.LifecycleError as exc:
        if (args.func is resume_plan_cmd and args.repo and isinstance(exc, project_mode.LinkedStateConflict)
                and describe_linked_conflict(args, exc)):
            return 1
        if args.func is worker_check_cmd and args.workspace_receipt:
            die(f"workspace worker-check refused: {exc}")
        die(str(exc))
    return 0
