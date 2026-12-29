"""Transactional resource ownership. No Git, traversal or deletion in a transaction."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import subprocess
import time
import unicodedata
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from ai_task.local_storage import decode_evidence
from ai_task.maintenance_budget import (
    bounded_deadline,
    journal_validation,
    sqlite_budget,
)
from ai_task.project_mode import (
    LifecycleError,
    Project,
    _private,
    new_binding,
    present,
    resolve_project,
    state_version,
)

_SCHEMA = (
    "CREATE TABLE project (id INTEGER PRIMARY KEY CHECK(id=1), binding TEXT NOT NULL)",
    """CREATE TABLE plans (
        run TEXT NOT NULL, attempt TEXT NOT NULL, path TEXT NOT NULL, dry_run INTEGER NOT NULL,
        PRIMARY KEY(run, attempt))""",
    """CREATE TABLE resources (
        resource_id TEXT PRIMARY KEY NOT NULL, producer TEXT NOT NULL, attempt TEXT NOT NULL,
        kind TEXT NOT NULL, generation INTEGER NOT NULL CHECK(generation>0),
        path TEXT NOT NULL, canonical TEXT NOT NULL, policy TEXT NOT NULL,
        parent TEXT REFERENCES resources(resource_id), ref TEXT, canonical_ref TEXT,
        epoch INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'reserved' CHECK(status IN ('reserved','live','sealed','released')),
        identity TEXT, protection TEXT, ready INTEGER NOT NULL DEFAULT 0,
        CHECK((ref IS NULL) = (canonical_ref IS NULL)),
        UNIQUE(producer,attempt,kind,generation))""",
    "CREATE UNIQUE INDEX occupied ON resources(canonical) WHERE status!='released'",
    "CREATE UNIQUE INDEX claimed_ref ON resources(canonical_ref) WHERE status!='released' AND canonical_ref IS NOT NULL",
    """CREATE TABLE output_heads (
        name TEXT PRIMARY KEY NOT NULL, producer TEXT NOT NULL, root TEXT NOT NULL,
        canonical TEXT UNIQUE NOT NULL, current TEXT REFERENCES resources(resource_id),
        pending TEXT REFERENCES resources(resource_id))""",
    """CREATE TABLE operations (
        operation_id TEXT PRIMARY KEY NOT NULL, resource_id TEXT NOT NULL REFERENCES resources(resource_id),
        action TEXT NOT NULL, version INTEGER NOT NULL CHECK(version>0), epoch INTEGER NOT NULL,
        expected_revision INTEGER NOT NULL, revision INTEGER NOT NULL, preconditions TEXT NOT NULL,
        phase TEXT NOT NULL DEFAULT 'intent', cursor TEXT, receipt TEXT, last_update TEXT,
        UNIQUE(resource_id,action,version))""",
    """CREATE UNIQUE INDEX one_pending ON operations(resource_id)
        WHERE phase NOT IN ('confirmed','cancelled')""",
    "CREATE INDEX operation_history ON operations(action)",
    """CREATE TABLE paused_preservations (
        operation_id TEXT PRIMARY KEY NOT NULL REFERENCES operations(operation_id),
        digest TEXT NOT NULL, owner TEXT NOT NULL)""",
    """CREATE TABLE acceptances (
        run TEXT PRIMARY KEY NOT NULL, transition_id TEXT UNIQUE NOT NULL,
        issuance TEXT UNIQUE NOT NULL REFERENCES operations(operation_id),
        epoch INTEGER NOT NULL, completed_at TEXT NOT NULL, before_hash TEXT NOT NULL,
        after_hash TEXT, phase TEXT NOT NULL CHECK(phase IN ('intent','confirmed')),
        CHECK((phase='intent') = (after_hash IS NULL)))""",
    "CREATE UNIQUE INDEX pending_acceptance ON acceptances(phase) WHERE phase='intent'",
    """CREATE TABLE state_publication (
        id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL, version TEXT NOT NULL,
        digest TEXT NOT NULL, anchor TEXT NOT NULL, veto TEXT NOT NULL, checkpoint TEXT)""",
    """CREATE TABLE state_runs (
        run TEXT PRIMARY KEY NOT NULL, issuance TEXT UNIQUE NOT NULL REFERENCES operations(operation_id),
        proof TEXT NOT NULL, acceptance TEXT)""",
    """CREATE TABLE close_clock (
        id INTEGER PRIMARY KEY CHECK(id=1), next_kind TEXT NOT NULL CHECK(next_kind IN ('worktree','generation')),
        last_owner INTEGER NOT NULL CHECK(last_owner>=0))""",
    "CREATE INDEX accepted_tree ON resources(producer) WHERE kind='worktree' AND status='live'",
    """CREATE TABLE close_blocked (
        resource_id TEXT PRIMARY KEY NOT NULL REFERENCES resources(resource_id), reason TEXT NOT NULL)""",
    """CREATE TABLE run_pins (
        run TEXT PRIMARY KEY NOT NULL, issuance TEXT UNIQUE NOT NULL REFERENCES operations(operation_id))""",
    """CREATE TABLE generation_queue (
        resource_id TEXT PRIMARY KEY NOT NULL REFERENCES resources(resource_id),
        kind TEXT NOT NULL, producer TEXT NOT NULL, ticket INTEGER UNIQUE NOT NULL, blocked TEXT)""",
    "CREATE INDEX generation_pick ON generation_queue(kind,producer,ticket) WHERE blocked IS NULL",
    """CREATE TABLE generation_owners (
        kind TEXT NOT NULL, producer TEXT NOT NULL, ticket INTEGER UNIQUE NOT NULL,
        PRIMARY KEY(kind,producer))""",
    "CREATE INDEX generation_turn ON generation_owners(kind,ticket)",
    """CREATE TABLE generation_clock (
        id INTEGER PRIMARY KEY CHECK(id=1), tick INTEGER NOT NULL, next_kind TEXT NOT NULL)""",
    """CREATE TABLE writer_sessions (
        session_id TEXT PRIMARY KEY NOT NULL, resource_id TEXT REFERENCES resources(resource_id),
        epoch INTEGER NOT NULL, kind TEXT NOT NULL, owner TEXT NOT NULL,
        group_id TEXT UNIQUE NOT NULL, channels TEXT NOT NULL,
        phase TEXT NOT NULL CHECK(phase IN ('open','closed','unknown','stopped')),
        CHECK(phase!='stopped' OR kind IN ('git','worker')),
        CHECK(phase!='closed' OR kind IN ('issue','publish','in-session')))""",
    "CREATE INDEX unconfirmed_writers ON writer_sessions(phase) WHERE phase NOT IN ('closed','stopped')",
    """CREATE TABLE writer_processes (
        session_id TEXT NOT NULL REFERENCES writer_sessions(session_id),
        pid INTEGER NOT NULL, pgid INTEGER, identity TEXT)""",
    "CREATE INDEX observed_processes ON writer_processes(session_id)",
    """CREATE TABLE writer_barrier (
        id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
        resource_id TEXT REFERENCES resources(resource_id), resource_revision INTEGER, owner TEXT,
        operation_id TEXT REFERENCES operations(operation_id),
        operation_revision INTEGER, operation_hash TEXT,
        phase TEXT NOT NULL DEFAULT 'open' CHECK(phase IN ('open','draining','held','sealed')),
        reason TEXT, CHECK((phase='open') = (resource_id IS NULL)),
        CHECK(phase!='open' OR operation_id IS NULL),
        CHECK((operation_id IS NULL) = (operation_revision IS NULL)),
        CHECK((operation_id IS NULL) = (operation_hash IS NULL)),
        CHECK((phase='open') = (owner IS NULL)), CHECK((phase='open') = (resource_revision IS NULL)))""",
)


_PROFILE_SCHEMA = (*_SCHEMA,
    """CREATE TABLE profile_commands (
        revision INTEGER PRIMARY KEY CHECK(revision>=0), operation TEXT UNIQUE NOT NULL,
        project TEXT NOT NULL, epoch INTEGER NOT NULL, admission INTEGER NOT NULL,
        body TEXT NOT NULL, result TEXT)""",
    "CREATE UNIQUE INDEX pending_command ON profile_commands((1)) WHERE result IS NULL",
)


def canonical_json(data: Any) -> bytes:
    """Keep JSON types distinct even inside arrays and nested receipts."""
    try:
        return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, TypeError, RecursionError) as exc:
        raise LifecycleError("invalid evidence") from exc


def _encode(data: dict) -> str:
    if not isinstance(data, dict) or not data or any(not isinstance(k, str) or not k.strip() for k in data):
        raise LifecycleError("nonempty evidence object required")
    encoded = canonical_json(data).decode()
    if len(encoded) > 1024 * 1024:
        raise LifecycleError("evidence too large, store a reference instead")
    return encoded


def _keys(*values: str) -> None:
    if any(not isinstance(s, str) or not s.strip() or s.strip() != s or "\0" in s for s in values):
        raise LifecycleError("nonempty canonical identifiers required")


def _number(value: int, minimum: int = 1) -> None:
    if type(value) is not int or not minimum <= value < 2**63 - 1:
        raise LifecycleError("invalid epoch, generation, version or revision")


def _path(project: Project, path: str | Path) -> tuple[str, str]:
    if not isinstance(path, (str, Path)):
        raise LifecycleError("expected a project path")
    _keys(str(path))
    candidate = project.root / path
    if (candidate == project.root or not candidate.is_relative_to(project.root)
            or ".." in candidate.parts or candidate.resolve() != candidate):
        raise LifecycleError("unsafe resource path")
    relative = candidate.relative_to(project.root).as_posix()
    canonical = unicodedata.normalize("NFD", relative).casefold()
    parts = canonical.split("/")
    if ".git" in parts or (parts[0] == ".ai-task" and (
        len(parts) < 3 or parts[1] not in ("runs", "packets", "worktrees", "artifacts")
        or parts[2] == ".gitkeep" or (parts[1] == "runs" and len(parts) < 4)
    )):
        raise LifecycleError("protected coordinator path")
    if present(candidate) and candidate.stat().st_nlink != 1 and not candidate.is_dir():
        raise LifecycleError("aliased resource")
    return relative, canonical


def _canonical_ref(project: Project, kind: str, ref: str) -> str:
    """Keep the original Git spelling for replay. Reserve its portable comparison key."""
    _keys(ref)
    if not project.common or not ref.startswith("refs/") or ref.count("/") < 2:
        raise LifecycleError("expected a fully qualified Git ref")
    if kind == "worktree":
        branch = ref.removeprefix("refs/heads/")
        if branch == ref or branch.startswith("-") or branch in ("HEAD", "@"):
            raise LifecycleError("expected a local branch ref")
    canonical = unicodedata.normalize("NFD", ref).casefold()
    if any(part.endswith(".lock") for part in canonical.split("/")):
        raise LifecycleError("unsafe Git lock alias")
    # Validate outside the SQLite transaction. Exit 1 means a direct or absent ref.
    try:
        ref.encode("utf-8")
        check = ("check-ref-format", ref)
        query = ("symbolic-ref", "--quiet", "--no-recurse", ref)
        inspection = None
        if project.profiled:
            from ai_task import profile_queries

            inspection = profile_queries.consult(project.root, check, 5)
        if inspection is not None:
            ambiguous = inspection != (0, b"") or profile_queries.consult(project.root, query, 5) != (1, b"")
        else:
            subprocess.run(["git", *check], cwd=project.root, check=True, capture_output=True, timeout=5)
            symbolic = subprocess.run(["git", *query], cwd=project.root, capture_output=True, timeout=5, check=False)
            ambiguous = symbolic.returncode != 1 or bool(symbolic.stderr)
        loose = project.common / ref
        aliased = loose.resolve() != loose
    except (OSError, UnicodeError, RuntimeError, subprocess.SubprocessError) as exc:
        raise LifecycleError("invalid or unverifiable Git ref") from exc
    if ambiguous or aliased:
        raise LifecycleError("symbolic or ambiguous Git ref")
    return canonical


def _require_available(db: sqlite3.Connection, column: str, key: str, *, outputs: bool = False) -> None:
    # Indexed lookups ignore released history. Only values come from the claim.
    if outputs and column == "canonical":
        exact = "SELECT 1 FROM output_heads WHERE canonical=?"
        below = "SELECT 1 FROM output_heads WHERE canonical>=? AND canonical<? LIMIT 1"
    elif not outputs and column == "canonical":
        exact = "SELECT 1 FROM resources WHERE canonical=? AND status!='released'"
        below = "SELECT 1 FROM resources WHERE canonical>=? AND canonical<? AND status!='released' LIMIT 1"
    elif not outputs and column == "canonical_ref":
        exact = "SELECT 1 FROM resources WHERE canonical_ref=? AND status!='released'"
        below = "SELECT 1 FROM resources WHERE canonical_ref>=? AND canonical_ref<? AND status!='released' LIMIT 1"
    else:
        raise LifecycleError("unsupported lookup")
    ancestors = [key, *(p.as_posix() for p in Path(key).parents if p != Path("."))]
    if any(db.execute(exact, (anchor,)).fetchone() for anchor in ancestors) or db.execute(
        below, (key + "/", key + "0"),
    ).fetchone():
        raise LifecycleError("overlapping resource claims")


def _claim_output(
    db: sqlite3.Connection, name: str, producer: str, path: str, canonical: str, generation: int,
) -> None:
    _keys(name)
    if "/" not in path:
        raise LifecycleError("missing output root")
    root = path.rsplit("/", 1)[0]
    key = canonical.rsplit("/", 1)[0]
    head = db.execute("SELECT * FROM output_heads WHERE name=?", (name,)).fetchone()
    if not head:
        _require_available(db, "canonical", key, outputs=True)
        _require_available(db, "canonical", key)
        db.execute("INSERT INTO output_heads VALUES(?,?,?,?,NULL,NULL)", (name, producer, root, key))
        return
    if head["pending"] or (head["producer"], head["root"]) != (producer, root):
        raise LifecycleError("pending publication or conflicting output ownership")
    if head["current"]:
        prior = db.execute("SELECT * FROM resources WHERE resource_id=?", (head["current"],)).fetchone()
        if not prior or prior["status"] != "live" or prior["generation"] >= generation:
            raise LifecycleError("stale generation or unavailable current output")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(path: Path, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(path.parent)


def _connect(path: Path, wait: float, *, write: bool) -> sqlite3.Connection:
    return sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                           timeout=wait, uri=True, isolation_level=None)


def _prepare(db: sqlite3.Connection) -> None:
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA fullfsync=ON")
    if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
        raise LifecycleError("unsupported journal mode")


def _initialize_database(project: Project, binding: str) -> None:
    """Create the initial publication inside an exclusively provisioned database."""
    from ai_task import state_index

    initial = state_index.snapshot(project)
    with closing(_connect(project.database, 0, write=True)) as db:
        _prepare(db)
        db.execute("BEGIN IMMEDIATE")
        db.execute("PRAGMA user_version=2")
        marker = json.loads(binding)
        for sql in (_PROFILE_SCHEMA if "profile" in marker and marker["generation"] == 1 else _SCHEMA):
            db.execute(sql)
        db.execute("INSERT INTO project VALUES (1,?)", (binding,))
        db.execute("INSERT INTO writer_barrier(id,epoch) VALUES (1,1)")
        db.execute("INSERT INTO generation_clock VALUES(1,0,'project-output')")
        db.execute("INSERT INTO close_clock VALUES(1,'worktree',0)")
        state_index.install(db, project, initial, epoch=1)
        db.commit()


def initialize_v2(project: Project, config: str, *, registered_project: str | None = None) -> None:
    """Finish an exclusively created new scaffold. Interrupted init requires inspection."""
    from ai_task import profile_scope

    if registered_project is None and profile_scope._current.get() is not None:
        raise LifecycleError("registered project required during profile session")
    if registered_project is not None:
        from ai_task import mac_coordinator, project_mode
        from ai_task.profile_commands import check_profile

        mac_coordinator.require(project.root)
        check_profile(project.root, registered_project, initializing=True)
    try:
        _publish(project.root / ".ai-task/state.lock", "")
        _publish(project.root / ".ai-task/cleanup/worktree-maintenance.lock", "")
        os.close(os.open(project.database, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        if registered_project is None:
            binding = new_binding(project)
        else:
            check_profile(project.root, registered_project, initializing=True)
            binding = project_mode._binding(project, registered_project, 1, 1, profiled=True)
        _initialize_database(project, binding)
        _publish(project.directory / "current.json", binding)
        if project.common:
            _publish(project.guard, binding)
        else:
            config += f"lifecycle_binding = {json.dumps(binding)}\n"
        _publish(project.root / ".ai-task" / "config.toml", config)
        _sync_directory(project.root)
        Journal(project.root).check()
    except (OSError, sqlite3.Error) as exc:
        raise LifecycleError("v2 initialization incomplete, inspect both markers") from exc


def _validate_journal(db: sqlite3.Connection, project: Project) -> None:
    schema = _PROFILE_SCHEMA if project.profiled and project.generation == 1 else _SCHEMA
    if (db.execute("PRAGMA user_version").fetchone()[0] != 2
            or sorted(row[0] for row in db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")) != sorted(schema)
            or [row[0] for row in db.execute("SELECT binding FROM project")] != [project.binding]
            or [row[0] for row in db.execute("SELECT epoch FROM writer_barrier WHERE id=1")] != [project.epoch]
            or [row[0] for row in db.execute("PRAGMA integrity_check(1)")] != ["ok"]
            or db.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise LifecycleError("invalid journal binding, schema or integrity")


def _row(result: sqlite3.Row | None) -> dict[str, Any]:
    if result is None:
        raise LifecycleError("unknown resource or operation")
    data = dict(result)
    for name in ("resource_id", "operation_id"):
        if name in data and (not isinstance(data[name], str) or not re.fullmatch("[0-9a-f]{32}", data[name])):
            raise LifecycleError("invalid journal identifier")
    for name in ("generation", "version", "epoch", "revision", "expected_revision"):
        if name in data:
            _number(data[name], 0 if name in ("revision", "expected_revision") else 1)
    for name in ("identity", "policy", "preconditions", "cursor", "receipt", "protection", "last_update"):
        if data.get(name) is not None:
            if not isinstance(data[name], str) or len(data[name]) > 1024 * 1024:
                raise LifecycleError("invalid journal evidence")
            try:
                data[name] = decode_evidence(data[name].encode())
            except (TypeError, ValueError) as exc:
                raise LifecycleError("invalid journal evidence") from exc
            _encode(data[name])
    return data


def validate_step(
    project: Project, row: dict, op: dict, action: str, *, start: int, revision: int,
    cursor: dict | None = None, receipt: dict | None = None, identity: dict | None = None,
    protection: dict | None = None, later_revision: int | None = None,
) -> None:
    """Bind the producer step to the resource and the exact durable advance request."""
    phase = op["phase"]
    confirmed = phase == "confirmed"
    status = "live" if identity is not None else None
    update = None if phase == "intent" else {
        "epoch": project.epoch, "revision": revision - 1, "phase": phase, "status": status,
        "cursor": None if confirmed else cursor, "receipt": receipt,
        "identity": identity, "protection": protection,
    }
    if (op["resource_id"] != row["resource_id"] or op["action"] != action or op["version"] != 1
            or op["expected_revision"] != start or op["revision"] != revision
            or row["revision"] != (revision if later_revision is None else later_revision)
            or op["epoch"] != project.epoch or row["epoch"] != project.epoch
            or canonical_json([op["cursor"], op["receipt"], op["last_update"]])
            != canonical_json([cursor, receipt, update])):
        raise LifecycleError("inconsistent journal operation or receipt")
    if action != "record-run" and (
        row["status"] != ("live" if confirmed else "reserved")
        or canonical_json([row["identity"], row["protection"]]) != canonical_json([identity, protection])
    ):
        raise LifecycleError("resource differs from issuance")


def _commit(db: sqlite3.Connection) -> None:
    db.commit()


def _require_open(db: sqlite3.Connection) -> None:
    if not db.execute("SELECT 1 FROM writer_barrier WHERE id=1 AND phase='open'").fetchone():
        raise LifecycleError("writer barrier active, retain project data")
    if db.execute("SELECT 1 FROM operations WHERE action='retire-branches' AND phase='intent' LIMIT 1").fetchone():
        raise LifecycleError("interrupted branch retirement, inspect lifecycle retire-branches --plan")
    if db.execute("SELECT 1 FROM operations WHERE action='retire-archives' AND phase='intent' LIMIT 1").fetchone():
        raise LifecycleError("interrupted archive retirement, inspect lifecycle retire-archives --plan")


class Journal:
    def __init__(self, root: Path, *, timeout: float = 1.0, indexed: bool = False):
        self.source = root.resolve()
        self.indexed = indexed
        self.project = self._resolve()
        if self.project.mode != "v2" or not math.isfinite(timeout) or not 0 <= timeout <= 5:
            raise LifecycleError("expected v2 project and bounded timeout")
        self.timeout = timeout

    def _resolve(self) -> Project:
        return resolve_project(self.source, check_state=not self.indexed, strict_registration=True)

    @contextmanager
    def _transaction(
        self, *, write: bool = True, coordination: bool = False, deadline: float | None = None,
        revalidating: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        project = self.project
        if write and project.profiled and project.generation == 2:
            from ai_task.profile_transition import require_write

            require_write(project)
        until = time.monotonic() + self.timeout
        if deadline is not None:
            until = min(until, deadline)
        try:
            version = state_version(project) if write else None
            if self._resolve() != project:
                raise LifecycleError("stale project binding")
            for suffix in ("-journal", "-wal", "-shm"):
                sidecar = Path(str(project.database) + suffix)
                if present(sidecar):
                    _private(sidecar)
            until = bounded_deadline(until)
            with (
                closing(_connect(project.database, max(0, until - time.monotonic()), write=write)) as db,
                sqlite_budget(db, project.database) as recheck,
            ):
                _prepare(db)
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                recheck()
                with journal_validation():
                    _validate_journal(db, project)
                if self.indexed and write and not revalidating:
                    from ai_task import state_index

                    state_index.verify(db, project)
                if write and not coordination:
                    _require_open(db)
                yield db
                if write:
                    # The project validator caches only successful state versions.
                    # Check linked registrations again and reject even a valid replacement.
                    if self._resolve() != project:
                        raise LifecycleError("binding changed before commit")
                    if state_version(project) != version:
                        raise LifecycleError("project state changed before commit")
                    if project.profiled and project.generation == 2:
                        require_write(project)
                    if deadline is not None and time.monotonic() >= deadline:
                        raise LifecycleError("writer barrier deadline expired")
                    # Only a nonnegative integer timeout in milliseconds enters this PRAGMA.
                    # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                    db.execute(f"PRAGMA busy_timeout={max(0, int((until - time.monotonic()) * 1000))}")
                    _commit(db)
        except (OSError, sqlite3.Error) as exc:
            raise LifecycleError("journal unavailable, corrupt, busy or conflicting") from exc

    def check(self) -> None:
        with self._transaction(write=False):
            pass

    def plan(self, run: str, attempt: str, path: str | Path, dry_run: bool) -> dict:
        _keys(run, attempt)
        relative, _ = _path(self.project, path)
        if type(dry_run) is not bool:
            raise LifecycleError("dry_run must be explicit")
        with self._transaction() as db:
            values = (run, attempt, relative, int(dry_run))
            db.execute("INSERT INTO plans VALUES (?,?,?,?) ON CONFLICT DO NOTHING", values)
            row = db.execute("SELECT * FROM plans WHERE run=? AND attempt=?", (run, attempt)).fetchone()
            if tuple(row) != values:
                raise LifecycleError("conflicting plan")
            return dict(row, dry_run=dry_run)

    def reserve(
        self, producer: str, attempt: str, kind: str, generation: int, path: str | Path,
        *, policy: dict, parent: str | None = None, ref: str | None = None,
    ) -> dict:
        _keys(producer, attempt, kind)
        _number(generation)
        if parent is not None:
            _keys(parent)
        if kind == "worktree" and (not self.project.worktrees or not ref):
            raise LifecycleError("worktrees unavailable or missing ref")
        canonical_ref = _canonical_ref(self.project, kind, ref) if ref is not None else None
        relative, canonical = _path(self.project, path)
        key = (producer, attempt, kind, generation)
        arguments = (relative, canonical, _encode(policy), parent, ref, canonical_ref)
        with self._transaction() as db:
            prior = db.execute(
                "SELECT * FROM resources WHERE producer=? AND attempt=? AND kind=? AND generation=?", key,
            ).fetchone()
            if prior:
                saved = _row(prior)
                if (prior["path"], prior["canonical"], _encode(saved["policy"]), prior["parent"],
                        prior["ref"], prior["canonical_ref"]) != arguments:
                    raise LifecycleError("resource key reused with changed parameters")
                return saved
            _require_available(db, "canonical", canonical)
            if kind == "project-output":
                _claim_output(db, policy.get("name"), producer, relative, canonical, generation)
            else:
                _require_available(db, "canonical", canonical, outputs=True)
            if canonical_ref is not None:
                _require_available(db, "canonical_ref", canonical_ref)
            rid = uuid.uuid4().hex
            db.execute(
                """INSERT INTO resources(resource_id,producer,attempt,kind,generation,path,canonical,
                   policy,parent,ref,canonical_ref,epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (rid, *key, *arguments, self.project.epoch),
            )
            if kind == "project-output":
                db.execute("UPDATE output_heads SET pending=? WHERE name=?", (rid, policy["name"]))
            return _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone())

    def output_head(self, name: str) -> dict | None:
        _keys(name)
        with self._transaction(write=False) as db:
            row = db.execute("SELECT * FROM output_heads WHERE name=?", (name,)).fetchone()
            return dict(row) if row else None

    def resource(self, resource_id: str) -> dict:
        _keys(resource_id)
        with self._transaction(write=False) as db:
            return _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (resource_id,)).fetchone())

    def operation(self, operation_id: str) -> dict:
        _keys(operation_id)
        with self._transaction(write=False) as db:
            return _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone())

    def find_operation(self, resource_id: str, action: str, version: int) -> dict | None:
        _keys(resource_id, action)
        _number(version)
        with self._transaction(write=False) as db:
            row = db.execute(
                "SELECT * FROM operations WHERE resource_id=? AND action=? AND version=?",
                (resource_id, action, version),
            ).fetchone()
            return _row(row) if row else None

    def latest_operation(self, action: str) -> dict | None:
        """Return the last admitted intent for this action, including unconfirmed work."""
        _keys(action)
        with self._transaction(write=False) as db:
            row = db.execute(
                "SELECT * FROM operations WHERE action=? ORDER BY rowid DESC LIMIT 1", (action,),
            ).fetchone()
            return _row(row) if row else None

    def begin(
        self, resource_id: str, action: str, version: int, *,
        epoch: int, revision: int, preconditions: dict,
    ) -> dict:
        if action == "preserve":
            raise LifecycleError("preservation requires a live writer barrier")
        with self._transaction() as db:
            return self._begin(
                db, resource_id, action, version, epoch=epoch, revision=revision, preconditions=preconditions,
            )

    def _begin(
        self, db: sqlite3.Connection, resource_id: str, action: str, version: int, *,
        epoch: int, revision: int, preconditions: dict,
    ) -> dict:
        _keys(resource_id, action)
        _number(version)
        _number(epoch)
        if epoch != self.project.epoch:
            raise LifecycleError("stale writer epoch")
        _number(revision, 0)
        params = _encode(preconditions)
        key = (resource_id, action, version)
        old = db.execute(
            "SELECT * FROM operations WHERE resource_id=? AND action=? AND version=?", key,
        ).fetchone()
        if old:
            saved = _row(old)
            if (old["epoch"], old["expected_revision"], _encode(saved["preconditions"])) != (epoch, revision, params):
                raise LifecycleError("conflicting intent")
            return saved
        # Preservation reads an issued resource. Its progress belongs to the operation.
        if action == "preserve":
            if not db.execute(
                """SELECT 1 FROM writer_barrier WHERE phase='sealed' AND resource_id=? AND epoch=?
                   AND resource_revision=? AND operation_id IS NULL""", (resource_id, epoch, revision),
            ).fetchone():
                raise LifecycleError("unbound preservation intent")
        elif db.execute(
            """UPDATE resources SET revision=revision+1 WHERE resource_id=? AND epoch=?
               AND revision=? AND status!='released'""", (resource_id, epoch, revision),
        ).rowcount != 1:
            raise LifecycleError("stale resource owner or revision")
        oid = uuid.uuid4().hex
        db.execute(
            """INSERT INTO operations(operation_id,resource_id,action,version,epoch,
               expected_revision,revision,preconditions) VALUES(?,?,?,?,?,?,?,?)""",
            (oid, *key, epoch, revision, revision + 1, params),
        )
        return _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (oid,)).fetchone())

    def advance(
        self, operation_id: str, *, epoch: int, revision: int, phase: str,
        cursor: dict | None = None, receipt: dict | None = None,
        status: str | None = None, identity: dict | None = None, protection: dict | None = None,
        expected_operation: dict | None = None,
        publication=None,
    ) -> dict:
        with self._transaction() as db:
            result = self._advance(
                db, operation_id, epoch=epoch, revision=revision, phase=phase,
                cursor=cursor, receipt=receipt, status=status, identity=identity,
                protection=protection, expected_operation=expected_operation,
            )
            if publication is not None:
                from ai_task import state_index

                state_index.install(db, self.project, publication, epoch=epoch, issuance=result)
            return result

    def _advance(
        self, db: sqlite3.Connection, operation_id: str, *, epoch: int, revision: int, phase: str,
        cursor: dict | None = None, receipt: dict | None = None,
        status: str | None = None, identity: dict | None = None, protection: dict | None = None,
        expected_operation: dict | None = None,
    ) -> dict:
        _keys(operation_id, phase)
        _number(epoch)
        if epoch != self.project.epoch:
            raise LifecycleError("stale writer epoch")
        _number(revision)
        if (phase not in ("pending", "inspection", "confirmed", "cancelled")
                or (phase in ("confirmed", "cancelled") and not receipt)
                or (phase == "inspection" and not protection)
                or (phase == "pending" and not cursor)
                or (status is not None and phase != "confirmed")
                or (identity is not None and status != "live")):
            raise LifecycleError("invalid operation phase or missing evidence")
        position, proof, observed, hold = (
            None if value is None else _encode(value) for value in (cursor, receipt, identity, protection)
        )
        update = _encode({"epoch": epoch, "revision": revision, "phase": phase, "status": status,
                              "cursor": cursor, "receipt": receipt, "identity": identity, "protection": protection})
        op = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone())
        if expected_operation is not None and canonical_json(op) != canonical_json(expected_operation):
            raise LifecycleError("operation changed before advance")
        if op["last_update"] and _encode(op["last_update"]) == update:
            return op
        if ((op["epoch"], op["revision"]) != (epoch, revision)
                or op["phase"] in ("confirmed", "cancelled")):
            raise LifecycleError("stale operation owner or revision")
        rid = op["resource_id"]
        resource = db.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone()
        current = resource["status"]
        if phase == "cancelled" and current == "reserved":
            if receipt.get("absent") is not True:
                raise LifecycleError("cancellation requires proven absence")
            status = "released"
        elif status is not None and (current != "reserved" or status != "live" or not observed):
            raise LifecycleError("unsupported or unproven resource transition")
        if resource["kind"] == "project-output" and current == "reserved" and status:
            conditions = op["preconditions"]
            if op["action"] != "publish" or "previous" not in conditions:
                raise LifecycleError("missing output publication intent")
            previous = conditions["previous"]
            if db.execute(
                "UPDATE output_heads SET current=?, pending=NULL WHERE pending=? AND current IS ?",
                (rid if status == "live" else previous, rid, previous),
            ).rowcount != 1:
                raise LifecycleError("output owner changed during publication")
        if op["action"] == "preserve":
            if (current != "live" or resource["revision"] != op["expected_revision"]
                    or status is not None or identity is not None or protection is not None
                    or not db.execute(
                        """SELECT 1 FROM writer_barrier WHERE phase='sealed' AND resource_id=?
                           AND epoch=? AND operation_id=? AND operation_revision=?""", (rid, epoch, operation_id, revision),
                    ).fetchone()):
                raise LifecycleError("stale preservation operation")
        elif db.execute(
            """UPDATE resources SET revision=revision+1, status=?, identity=COALESCE(?,identity),
                protection=COALESCE(?,protection) WHERE resource_id=? AND epoch=? AND revision=?""",
            (status or current, observed, hold, rid, epoch, revision),
        ).rowcount != 1:
            raise LifecycleError("stale operation")
        db.execute(
            """UPDATE operations SET revision=revision+1, phase=?, cursor=COALESCE(?,cursor),
               receipt=COALESCE(?,receipt),last_update=? WHERE operation_id=?""",
            (phase, position, proof, update, operation_id),
        )
        if status == "live" and resource["kind"] in ("project-output", "artifact"):
            from ai_task.generation_queue import enqueue

            enqueue(db, rid, resource["kind"], resource["producer"])
        return _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone())
