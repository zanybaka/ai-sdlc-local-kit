
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

from ai_task import issuance, state_index
from ai_task.local_storage import read_local_regular_file
from ai_task.migration_copy import manifest
from ai_task.project_mode import LifecycleError, Project, _binding, _identity, _private
from ai_task.resource_journal import (
    Journal,
    _connect,
    _initialize_database,
    _prepare,
    _publish,
    _sync_directory,
    _validate_journal,
    canonical_json,
)
from ai_task.state import _read_state_unlocked, _write_json_atomic

_LOCKS = ("state.lock", "cleanup/worktree-maintenance.lock")
_GENERATED = {"lifecycle", "lifecycle/current.json", "lifecycle/journal.sqlite3", "state.json"}


def _require(ok, reason="unrepresentable v2 changes, retain the v2 backup"):
    if not ok:
        raise LifecycleError(reason)


@contextmanager
def _projection(work: Path, project: Project, deadline: float):
    try:
        _require(math.isfinite(deadline) and time.monotonic() < deadline, "migration deadline expired")
        _require(work.resolve() == work and work.is_relative_to(project.root / ".git/.ai-task-transition"),
                 "migration needs a separate private work directory")
        _private(work / ".ai-task", directory=True)
        yield
        _require(time.monotonic() < deadline, "migration deadline expired")
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError, RecursionError, SystemExit) as exc:
        raise LifecycleError("unverified migration projection, retain both versions") from exc


def _files(app: Path, deadline: float) -> dict:
    return manifest(app, deadline=deadline, skip_control=False)


def _legacy(root: Path) -> dict:
    raw = issuance.read_state_v2(Project(root, None))
    _require(not any(key.startswith("lifecycle_") or key == "__state_base" for key in raw),
             "mixed legacy and v2 state")
    reader = _read_state_unlocked(root)
    _require(canonical_json(raw) == canonical_json({k: reader[k] for k in raw}),
             "legacy state defaults alter persisted values")
    return raw


def _layout(before: dict) -> dict:
    expected = dict(before)
    for name in ("runs", "cleanup"):
        expected.setdefault(name, {"kind": "dir", "mode": 0o700, "size": 0, "sha256": ""})
        _require(expected[name]["kind"] == "dir", "missing migration directory")
    for name in _LOCKS:
        entry = {"kind": "file", "mode": 0o600, "size": 0, "sha256": issuance._hash(b"")}
        if name in before:
            _require(dict(before[name], mode=0o600) == entry, "invalid legacy lock")
        expected[name] = entry
    expected.pop("state.json")
    return expected


def _prepare_files(app: Path, before: dict):
    _layout(before)
    for name in ("runs", "cleanup"):
        if name not in before:
            (app / name).mkdir(mode=0o700)
    for name in _LOCKS:
        path = app / name
        if name in before:
            with path.open("rb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                os.fsync(stream.fileno())
        else:
            _publish(path, "")


def _identity_after_swap(shadow: Project, target: Project, key: str | None = None) -> Project:
    # Only the .ai-task parent changes. The locks, storage and database
    # retain their original identities across a same-volume directory rename.
    profiled = key is not None
    if key is None:
        key = uuid.uuid4().hex
    _require(re.fullmatch("[0-9a-f]{32}", key), "invalid migration profile identity")
    marker = json.loads(_binding(shadow, key, 1, 2, profiled=profiled))
    marker.update(root=str(target.root), directory=_identity(target.root))
    return replace(shadow, mode="v2", project_id=key, epoch=1, generation=2, profiled=profiled,
                   binding=canonical_json(marker).decode())


@contextmanager
def _read_database(project: Project, deadline: float):
    _private(project.database)
    with closing(_connect(project.database, 0, write=False)) as db:
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        _prepare(db)
        db.execute("BEGIN")
        _validate_journal(db, project)
        head = state_index._verified_head(db, project, allow_protected=True)
        snapshot = state_index.snapshot(project)
        _require(snapshot.digest == head["digest"], "migration state differs from journal")
        yield db, snapshot.state


def build(project: Project, work: Path, plan: dict, *, deadline: float, project_id: str | None = None,
          workflow: str | None = None) -> str:
    """Fill an independent verified legacy copy. Nothing in it grants imported ownership."""
    app = work / ".ai-task"
    with _projection(work, project, deadline):
        _require(project.mode == "legacy" and project.common == project.root / ".git"
                 and not plan["blockers"] and re.fullmatch("[0-9a-f]{64}", plan["plan_id"]),
                 "invalid legacy migration plan")
        before = {k.removeprefix(".ai-task/"): v for k, v in plan["manifest"].items() if k.startswith(".ai-task/")}
        _require(_files(app, deadline) == before and "lifecycle" not in before, "legacy shadow differs from plan")
        config = issuance.read_issue_config(work)
        _require(type(config["schema_version"]) is int and config["schema_version"] == 1
                 and type(config["worktrees_enabled"]) is bool and "lifecycle_binding" not in config,
                 "unsupported legacy configuration")
        issuance.read_issue_policy(work, config.get("default_policy", "default"), detect_stacks=False)
        old = _legacy(work)
        imported = {"runs": old["runs"], "holds": plan["holds"], "plan_id": plan["plan_id"],
                    "source_sha256": issuance._digest(before)}
        if workflow is not None:
            _require(project_id is None and workflow == "one-way-v1", "unknown migration workflow")
            imported["workflow"] = workflow
        _prepare_files(app, before)
        _write_json_atomic(app / "state.json", dict(old, runs={}, lifecycle_legacy=imported))
        shadow = Project(work, project.common, worktrees=config["worktrees_enabled"])
        shadow.directory.mkdir(mode=0o700)
        os.close(os.open(shadow.database, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        shadow = _identity_after_swap(shadow, project, project_id)
        _initialize_database(shadow, shadow.binding)
        _publish(shadow.directory / "current.json", shadow.binding)
        _sync_directory(app)
        with _read_database(shadow, deadline) as (_, current):
            history = current.pop("lifecycle_legacy")
            _require(not current["runs"] and canonical_json(history) == canonical_json(imported)
                     and canonical_json(dict(current, runs=history["runs"])) == canonical_json(old),
                     "incomplete migration state")
        _require({k: v for k, v in _files(app, deadline).items() if k not in _GENERATED} == _layout(before),
                 "legacy evidence changed during import")
        return shadow.binding


class _Reader(Journal):
    """Reuse the issuance validators on one read-only snapshot behind the writer barrier."""

    def __init__(self, project: Project, db: sqlite3.Connection):
        self.project = project
        self.db = db

    def _transaction(self, *, write=True):
        _require(not write)
        return nullcontext(self.db)


def _check_tables(db: sqlite3.Connection, n: int) -> None:
    # Each dry run has one log, one packet, two issue operations and one
    # state publication. Reject even an extra reservation without any files.
    for table, count in (("plans", n), ("state_runs", n), ("resources", 2 * n), ("operations", 3 * n)):
        # Only literal table names enter SQL. Counts are compared in Python.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        _require(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == count)
    for table in ("run_pins", "acceptances", "output_heads", "close_blocked", "paused_preservations",
                  "generation_queue", "generation_owners", "writer_processes"):
        # Only the fixed empty-table list above supplies SQLite identifiers.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        _require(not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone())
    _require(db.execute("SELECT 1 FROM writer_barrier WHERE phase='open' AND revision=0 AND reason IS NULL").fetchone()
             and db.execute("SELECT 1 FROM generation_clock WHERE tick=0 AND next_kind='project-output'").fetchone()
             and db.execute("SELECT 1 FROM close_clock WHERE last_owner=0 AND next_kind='worktree'").fetchone())
    _require(not db.execute("""SELECT 1 FROM writer_sessions WHERE kind!='issue' OR phase!='closed'
                            OR resource_id IS NOT NULL OR epoch!=1 OR channels!='["files"]' LIMIT 1""").fetchone())
    writers = db.execute("SELECT count(*) FROM writer_sessions").fetchone()[0]
    _require(writers >= n and (n or not writers))


def _dry_run(store: _Reader, current: dict, key: str, run: dict, generated: set) -> set[str]:
    _require(run["status"] == "dry_run" and key == run["id"] and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", key))
    op = store.operation(run["transition_id"])
    _require(op["phase"] == "confirmed")
    state_index.check_record(store.db, store.project, op, None)
    issued = issuance.validate_run_transition(store, current, op)
    _require(canonical_json(run) == canonical_json(issued))
    plan = store.db.execute("SELECT * FROM plans WHERE run=? AND dry_run=1", (key,)).fetchone()
    _require(plan)
    paths = {f"runs/{key}"}
    for kind in ("log", "packet"):
        row = store.resource(run[kind + "_resource"])
        _require(row["producer"] == key and row["kind"] == kind and row["ready"] == 0
                 and row["ref"] is None and row["parent"] is None
                 and canonical_json(dict(plan, dry_run=True)) == canonical_json(row["policy"]["plan"]))
        evidence = store.find_operation(row["resource_id"], "issue", 1)
        issuance.validate_run_file(store, row, evidence)
        generated.add(f"lifecycle/issued-{evidence['operation_id']}.json")
        paths.add(run[kind].removeprefix(".ai-task/"))
    return paths


def require_exportable_state(before: dict) -> None:
    _require(not any(name.casefold().startswith("state") and "/" not in name
                     and name not in ("state.json", "state.lock") for name in before),
             "alternate legacy state cannot represent new runs")


def _exportable(store: _Reader, current: dict, old: dict, before: dict, live: dict, deadline: float) -> set[str]:
    imported = current["lifecycle_legacy"]
    _require(imported["source_sha256"] == issuance._digest(before)
             and set(imported) == {"source_sha256", "holds", "plan_id", "runs"})
    unchanged = {k: v for k, v in current.items()
                 if k not in ("lifecycle_legacy", "lifecycle_revision", "lifecycle_transition")}
    _require(canonical_json(dict(unchanged, runs=imported["runs"])) == canonical_json(old))
    runs = current["runs"]
    _check_tables(store.db, len(runs))
    _require(current.get("lifecycle_revision", 0) == len(runs))
    if runs:
        issuance.check_state_anchor(store, current)
    else:
        _require("lifecycle_revision" not in current and "lifecycle_transition" not in current)
    paths, generated = set(), set(_GENERATED)
    if runs:
        require_exportable_state(before)
    ids = {key.casefold() for key in (*old["runs"], *old.get("run_timing", {}))}
    for key, run in runs.items():
        _require(time.monotonic() < deadline and key.casefold() not in ids)
        ids.add(key.casefold())
        paths.update(_dry_run(store, current, key, run, generated))
    expected = _layout(before)
    _require(not paths.intersection(before) and live.keys() == expected.keys() | paths | generated)
    _require(all(live[name] == entry for name, entry in expected.items()))
    return paths


def _write_export(work: Path, project: Project, old: dict, before: dict, runs: dict, deadline: float):
    app = work / ".ai-task"
    if "runs" not in before:
        (app / "runs").mkdir(mode=0o700)
    for key, run in runs.items():
        _require(time.monotonic() < deadline, "migration deadline expired")
        target = app / "runs" / key
        target.mkdir(mode=0o700)
        for kind in ("log", "packet"):
            source = project.root / run[kind]
            data = read_local_regular_file(source, issuance.WORKTREE_PASS_BYTES, expected=_private(source))
            issuance._publish_file(target / source.name, data)
    _sync_directory(app / "runs")
    exported = {key: dict(run, run_dir=f".ai-task/runs/{key}") for key, run in runs.items()}
    merged = dict(old, runs={**old["runs"], **exported})
    _write_json_atomic(app / "state.json", merged)
    with (app / "state.json").open("rb") as stream:
        os.fchmod(stream.fileno(), before["state.json"]["mode"])
        os.fsync(stream.fileno())
    _sync_directory(app)
    _require(canonical_json(_legacy(work)) == canonical_json(merged))


def export_legacy(project: Project, work: Path, original: Path, *, deadline: float) -> None:
    """Extend a fresh copy of the original .ai-task only with fully replayable dry runs."""
    app = work / ".ai-task"
    with _projection(work, project, deadline):
        _require(project.mode == "v2" and project.generation == 2 and project.epoch == 1
                 and project.common == project.root / ".git" and original.name == ".ai-task"
                 and not app.is_relative_to(original) and not original.is_relative_to(app))
        live = _files(project.root / ".ai-task", deadline)
        before = _files(original, deadline)
        _require(before == _files(app, deadline), "rollback staging differs from legacy backup")
        old = _legacy(work)
        _require(project.binding == _binding(project, project.project_id, project.epoch, project.generation,
                                             profiled=project.profiled))
        for marker in (project.guard, project.directory / "current.json"):
            _require(read_local_regular_file(marker, 16384, expected=_private(marker)) == project.binding.encode())
        with _read_database(project, deadline) as (db, current):
            paths = _exportable(_Reader(project, db), current, old, before, live, deadline)
        if paths:
            _write_export(work, project, old, before, current["runs"], deadline)
            if "runs" not in before:
                paths.add("runs")
            actual = _files(app, deadline)
            expected = {**before, **{name: live[name] for name in paths}, "state.json": actual["state.json"]}
            _require(actual["state.json"]["mode"] == before["state.json"]["mode"] and actual == expected)
        _require(before == _files(original, deadline) and live == _files(project.root / ".ai-task", deadline),
                 "source changed during rollback")


def check_restored(root: Path, source: Project, *, deadline: float) -> None:
    """Open restored records as historical evidence. Never reissue live inode-based rights."""
    if source.mode == "legacy":
        _require(canonical_json(_legacy(root)) == canonical_json(_legacy(source.root)),
                 "restored legacy reader disagrees")
        return
    restored = replace(source, root=root, common=root / ".git")
    for marker in (restored.guard, restored.directory / "current.json"):
        _require(read_local_regular_file(marker, 16384, expected=_private(marker)) == source.binding.encode())
    _private(restored.database)
    with closing(_connect(restored.database, 0, write=False)) as db:
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        _prepare(db)
        db.execute("BEGIN")
        _validate_journal(db, restored)
        head = state_index._head(db, restored, allow_protected=True)
        snapshot = state_index.snapshot(restored)
        _require(head["checkpoint"] is None and head["digest"] == snapshot.digest)
        _require(canonical_json(snapshot.state) == canonical_json(state_index.snapshot(source).state))
        store = _Reader(restored, db)
        runs = snapshot.state["runs"]
        _check_tables(db, len(runs))
        for key, run in runs.items():
            _require(time.monotonic() < deadline and run["id"] == key and run["status"] == "dry_run")
            op = store.operation(run["transition_id"])
            state_index.check_record(db, restored, op, None)
            _require(canonical_json(run) == canonical_json(issuance.validate_run_transition(store, snapshot.state, op)))
            for kind in ("log", "packet"):
                row = store.resource(run[kind + "_resource"])
                evidence = store.find_operation(row["resource_id"], "issue", 1)
                _require(row["path"] == f".ai-task/runs/{key}/" + Path(run[kind]).name
                         and row["path"] == run[kind] and row["kind"] == kind)
                path = root / row["path"]
                data = read_local_regular_file(path, issuance.WORKTREE_PASS_BYTES, expected=_private(path))
                _require(issuance._hash(data) == row["identity"]["sha256"] == evidence["preconditions"]["sha256"])
                issuance._verify_receipt(store, row, evidence, row["identity"])
