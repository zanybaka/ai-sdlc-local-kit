"""Separate commands for the live Mac coordinator and a manual migration window."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sqlite3
import subprocess
import time
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import tomllib

from ai_task import (
    cli,
    issuance,
    mac_coordinator,
    mac_isolation,
    migration,
    migration_plan,
    project_mode,
    run_acceptance,
    v2_commands,
)
from ai_task.project_mode import LifecycleError, Project, present, resolve_project
from ai_task.resource_journal import Journal


def _check(ok, reason="unsupported isolated command"):
    if not ok:
        raise LifecycleError(reason)


def _run_options(args: argparse.Namespace) -> None:
    _check(args.task and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", args.run_id or ""),
           "expected an explicit task and stable --run-id")
    _check(args.isolated != args.dry_run and args.backend == "auto")
    allowed = {"task", "command", "repo", "func", "backend", "run_id", "isolated", "dry_run", "_coordinator"}
    _check(all(value is None or value is False for key, value in vars(args).items() if key not in allowed),
           "worker options are unavailable during isolated issuance")


def _accept(project: Project, run_id: str, scope) -> dict:
    _check(scope.accepts(project, run_id) is True, "no completed isolated issuance for this decision")
    store = Journal(project.root)
    _check(store.project == project, "acceptance project changed")
    with store._transaction(write=False) as db:
        prior = db.execute("SELECT completed_at FROM acceptances WHERE run=?", (run_id,)).fetchone()
    # Preserve the original timestamp after loss of the acknowledgement.
    stamp = prior[0] if prior else dt.datetime.now(dt.timezone.utc).isoformat()
    scope.check(project.root)
    return run_acceptance.accept_run(store, run_id, completed_at=stamp)


def _read_transition(root: Path, args: argparse.Namespace, deadline: float) -> None:
    with migration._locked(root, deadline) as session:
        phase = session.record.get("phase")
        _check(phase in ("migrated", "written", "returned"), "transition needs isolated recovery")
        project = session.validate(phase == "returned")
        if args.command == "lifecycle" and args.action == "status":
            v2_commands.dispatch(root, args)
        elif args.command == "resume-plan" and args.json and project.mode == "legacy":
            cli.resume_plan_cmd(args)
        else:
            raise LifecycleError("only verified transition reads and recovery are available")


def _configured_plan(root: Path, deadline: float, *, offline: bool = False, linked: tuple[str, ...] = ()) -> dict:
    """Bind the request to the same config bytes that apply checks in the plan."""
    name = ".ai-task/config.toml"

    def read() -> bytes:
        try:
            return issuance._input(root / name, 1024 * 1024)
        except RuntimeError as exc:
            raise LifecycleError("unsafe migration configuration") from exc

    raw = read()
    try:
        request = tomllib.loads(raw.decode()).get("lifecycle")
    except (ValueError, RecursionError) as exc:
        raise LifecycleError("invalid migration configuration") from exc
    _check(request == {"target_mode": "v2"}, 'expected only target_mode = "v2" in [lifecycle]')
    report = migration_plan.plan(root, deadline=deadline, offline=offline, linked=linked)
    config = report.pop("manifest").get(name)
    # A conflicting linked checkout vetoes the plan before the file inventory.
    bound = config.get("sha256") == hashlib.sha256(raw).hexdigest() if config else bool(report["blockers"])
    _check(bound and read() == raw, "migration configuration changed during planning")
    return report


def _command(root: Path, args: argparse.Namespace, scope) -> dict | None:
    deadline = time.monotonic() + 120
    command = args.command
    action = args.action if command == "lifecycle" else None
    if getattr(scope, "outputs_only", False):
        _check(command in ("init", "project-outputs", "housekeeping", "storage") or action == "status")
    if action == "migrate":
        if args.from_config:
            return _configured_plan(root, deadline)
        if args.plan:
            return migration.preview(root, deadline=deadline)
        return v2_commands._identity(migration.apply(root, args.apply, deadline=deadline))
    if action == "rollback":
        return v2_commands._identity(migration.rollback(root, deadline=deadline))
    if command == "run":
        _run_options(args)
    if present(root / migration._CONTROL) or present(root / migration._ANCHOR):
        if command == "run" and args.dry_run:
            return migration.first_dry_run(root, args.task, args.run_id, deadline=deadline)
        _read_transition(root, args, deadline)
        return None

    if command == "init":
        cli.init_repo(args, new_mode="v2")
        return None
    if action == "status":
        v2_commands.dispatch(root, args)
        return None
    if command == "resume-plan" and args.json:
        _check(resolve_project(root, strict_registration=True).mode == "legacy", "resume requires legacy")
        cli.resume_plan_cmd(args)
        return None

    if ((command == "housekeeping" and args.phase == "close" and args.json)
            or (command == "storage" and args.storage_action == "audit" and args.json)):
        _check(v2_commands.dispatch(root, args), "maintenance requires v2")
        return None

    project = resolve_project(root, strict_registration=True)
    _check(project.mode == "v2" and project.generation == 1, "expected a fresh v2 project")
    if action == "accept":
        return _accept(project, args.run_id, scope)
    if command == "run" and args.isolated:
        return mac_isolation.finish_isolated(project, args.task, args.run_id, deadline=deadline)
    if command == "project-outputs" and args.project_output_action == "publish":
        cli._v2_dispatch(project, args)
        return None
    raise LifecycleError("unsupported isolated command")


def dispatch(root: Path, args: argparse.Namespace) -> None:
    """Parse-time visibility confers no authority. Recheck the live scope and its exact primary."""
    try:
        scope = mac_coordinator.require(root)
        _check(project_mode._coordinator(root).root == root, "expected the isolated primary checkout")
        scope.check(root)
        args.repo = str(root)
        # A lost lease must not publish even a buffered clean report.
        with redirect_stdout(StringIO()) as output:
            result = _command(root, args, scope)
        scope.check(root)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False))
        else:
            print(output.getvalue(), end="")
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise LifecycleError("isolated operation refused, inspect retained data") from exc


def _offline_command(root: Path, args: argparse.Namespace) -> dict:
    deadline = time.monotonic() + 120
    migration._offline(root)
    primary = project_mode._coordinator(root)
    _check(primary.root == root and primary.common == root / ".git", "primary Git checkout required")
    if args.command == "lifecycle" and args.action == "retire-dependencies":
        from ai_task import dependency_retirement

        _check(args.max_extra_bytes is None or args.max_extra_bytes > 0, "positive space limit required")
        return dependency_retirement.execute(root, args, deadline)
    if project_mode.present(root / ".git/ai-task-dependencies") or project_mode.present(root / ".git/.packing-dependencies"):
        from ai_task import dependency_retirement

        dependency_retirement.guard(root)
    if args.command == "lifecycle" and args.action == "retire-legacy":
        from ai_task import legacy_retirement

        return legacy_retirement.execute(root, args, deadline)
    _check(args.command == "lifecycle" and args.action == "migrate", "only a one-way migration is supported")
    linked = tuple(sorted(getattr(args, "include_linked", ())))
    if args.in_place:
        from ai_task import inplace_migration

        _check(not args.from_config, "in-place migration needs an explicit plan or apply")
        return inplace_migration.execute(root, args, linked, deadline)
    _check(args.max_extra_bytes is None, "--max-extra-bytes requires --in-place")
    if args.from_config:
        return _configured_plan(root, deadline, offline=True, linked=linked)
    if args.plan:
        return migration.preview(root, deadline=deadline, offline=True, linked=linked)
    _check(re.fullmatch("[0-9a-f]{64}", args.apply or ""), "exact migration plan required")
    with migration._locked(root, deadline, offline=True) as session:
        session.linked = linked
        project = session.apply(args.apply)
        return dict(v2_commands._identity(project), phase=session.record["phase"], plan_id=args.apply)


def offline(args: argparse.Namespace) -> None:
    """A manual window never enters a coordinator, profile, worker or maintenance command."""
    _check(args.repo and args.repo.strip(), "offline migration requires an explicit --repo")
    try:
        root = Path(args.repo).expanduser().resolve(strict=True)
        result = _offline_command(root, args)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        raise LifecycleError("offline migration refused, preserve all copies for inspection") from exc
