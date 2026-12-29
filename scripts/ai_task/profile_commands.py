"""There is no CLI entry to this object. The trial substitutes the platform,
guest and independent evaluators. No runtime setting selects those substitutes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager, redirect_stdout
from contextvars import ContextVar
from dataclasses import dataclass
from io import StringIO
from pathlib import Path, PosixPath
from typing import TYPE_CHECKING

from ai_task import (
    cli,
    init,
    issuance,
    mac_coordinator,
    mac_isolation,
    migration_commands,
    profile_cli,
    profile_scope,
    project_mode,
    resource_journal,
    runs,
    state_index,
    tree_archive,
    v2_commands,
    v2_housekeeping,
)
from ai_task.local_storage import (
    decode_evidence,
    open_local_regular_file,
    read_local_regular_file,
)
from ai_task.profile_cli import OUTPUTS, Command, output_init
from ai_task.profile_receipts import Ledger
from ai_task.project_mode import LifecycleError, Project, present, resolve_project
from ai_task.resource_journal import Journal, canonical_json

if TYPE_CHECKING:
    from ai_task.profile_recovery import (
        HeldCheckpoint,
        HeldPaths,
        HeldPreview,
        _HeldApply,
    )

_INIT = ("init", "--ownership", "own")
_CLOSE = ("housekeeping", "--phase", "close", "--json", "--max-seconds", "30")
_current: ContextVar[_Access | None] = ContextVar("profile_command", default=None)


def _require(ok: bool, reason: str = "unbound profile command") -> None:
    if ok is not True:
        raise LifecycleError(reason)


def _digest(data) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


def roots(root: Path) -> tuple[str, str]:
    """The installer pins these two opaque APFS identities before first init."""
    _require(root.resolve(strict=True) == root and (root / ".git").resolve(strict=True) == root / ".git")
    return _digest(project_mode._identity(root)), _digest(project_mode._identity(root / ".git"))


def _sealed_project(root, binding, source):
    """Only a physically read-only mount may use the immutable SQLite reader."""
    _require(isinstance(root, Path) and root.is_absolute() and os.statvfs(root).f_flag & os.ST_RDONLY != 0,
             "expected sealed profile root")
    return _bound_held_project(root, binding, source)


def _bound_held_project(root, binding, source):
    _require(roots(root) == (binding.root, binding.common_git), "different held root")
    marker = source["binding"]
    project = Project(root, root / ".git", "v2", binding.project_id, 1, 1, marker, True, True)
    original = decode_evidence(marker.encode())
    current = decode_evidence(project_mode._binding(project, binding.project_id, 1, 1, profiled=True).encode())
    # APFS may assign a fresh device number on remount. Keep the original UUID,
    # directory identities, inodes, lock ctimes and both durable markers exact.
    device = root.stat().st_dev
    initial = original["locks"][0][0]
    _require(type(initial) is int and all(lock[0] == device for lock in current["locks"]),
             "foreign held lock device")
    current["locks"] = [[initial, inode, changed] for _, inode, changed in current["locks"]]
    _require(canonical_json(current) == marker.encode(), "changed held project binding")
    for path in (project.directory / "current.json", project.guard):
        info = project_mode._private(path)
        _require(path.resolve(strict=True) == path and info.st_dev == device
                 and read_local_regular_file(path, 16384, expected=info) == marker.encode(),
                 "different held project marker")
    _require(project.database.resolve(strict=True) == project.database
             and project_mode._private(project.database).st_dev == device
             and not any(present(Path(str(project.database) + suffix)) for suffix in ("-journal", "-wal", "-shm")),
             "uncertain held project database")
    return project, initial


def _held_publication(db, project, source):
    row = source["resource"]
    plan = (row["producer"], "1", row["path"], 0)
    _require(list(map(tuple, db.execute("SELECT * FROM plans LIMIT 2"))) == [plan]
             and db.execute("SELECT count(*) FROM state_runs").fetchone()[0] == 1
             and db.execute("SELECT count(*) FROM resources").fetchone()[0] == 3
             and db.execute("SELECT count(*) FROM operations").fetchone()[0] == 4
             and not db.execute("SELECT 1 FROM operations WHERE phase != 'confirmed' LIMIT 1").fetchone(),
             "unexpected held issuance history")
    for table in ("acceptances", "paused_preservations", "output_heads", "close_blocked",
                  "run_pins", "generation_queue", "generation_owners"):
        # The loop enumerates a fixed tuple of SQLite tables.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        _require(not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(), "unexpected held project operation")
    head = state_index._head(db, project)
    _require(head["checkpoint"] is None, "unfinished held publication")
    return head


def _held_snapshot(db, project, initial, source):
    head = _held_publication(db, project, source)
    snapshot = state_index.snapshot(project)
    _require(head["digest"] == snapshot.digest
             and snapshot.version[0] == project.root.stat().st_dev
             and head["version"] == canonical_json((initial, *snapshot.version[1:])).decode(),
             "changed held state publication")
    _require(set(snapshot.state["runs"]) == {source["resource"]["producer"]}, "unexpected held runs")
    return snapshot


def _check_held_state(db, project, initial, source, original_state):
    snapshot = _held_snapshot(db, project, initial, source)
    row = source["resource"]
    prior = dict(snapshot.state, runs={})
    del prior["lifecycle_revision"], prior["lifecycle_transition"]
    raw = (json.dumps(prior, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
    _require(hashlib.sha256(raw).hexdigest() == original_state, "changed pre-issuance state")
    record = snapshot.state["runs"][row["producer"]]
    for kind in ("packet", "log"):
        rid = record[kind + "_resource"]
        item = resource_journal._row(db.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone())
        op = resource_journal._row(db.execute(
            "SELECT * FROM operations WHERE resource_id=? AND action='issue'", (rid,)).fetchone())
        _require(item["kind"] == kind and item["policy"] == row["policy"]
                 and op["phase"] == "confirmed", "wrong held issue")
        resource_journal._path(project, item["path"])
        identity = issuance._observe_file(project, item, op)
        path = project.directory / f"issued-{op['operation_id']}.json"
        receipt = decode_evidence(read_local_regular_file(path, 65536, expected=project_mode._private(path)))
        _require(canonical_json(receipt) == canonical_json({
            "project": project.project_id, "epoch": project.epoch, "resource_id": rid,
            "operation_id": op["operation_id"], "identity": identity,
        }), "wrong held file receipt")
        resource_journal.validate_step(
            project, item, op, "issue", start=0, revision=3, cursor={"stage": "creating"},
            receipt=receipt, identity=identity, protection={"reason": "retained", "release": False},
            later_revision=5 if kind == "packet" else None,
        )


def _check_held_checkout(project, source, after, deadline):
    """Rebuild the original trial's flat, regular-file manifest without invoking Git."""
    from ai_task.profile_owner_writes import _file

    row = source["resource"]
    tree = project.root / row["path"]
    _require(row["path"] == f".ai-task/worktrees/{row['producer']}" and tree.resolve(strict=True) == tree,
             "aliased held tree")
    ref = project.common / row["ref"]
    _require(row["ref"] == "refs/heads/" + runs.planned_branch(row["policy"]["task"], row["producer"])
             and not present(ref.with_name(ref.name + ".lock"))
             and _file(ref)[0] == (row["policy"]["base"] + "\n").encode(), "different held branch")
    admin = project.common / "worktrees" / row["producer"]
    stage = project.directory / source["operation"]["operation_id"] / "new-index"
    raw = _file(stage, project_mode.WORKTREE_PASS_BYTES)[0]
    _require(not present(admin / "locked") and not present(admin / "index.lock")
             and not present(stage.with_name("new-index.lock"))
             and _file(admin / "index", project_mode.WORKTREE_PASS_BYTES)[0] == raw
             and raw[:8] == b"DIRC\0\0\0\2"
             # The Git index v2 trailer here is a 20-byte SHA-1 checksum.
             # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
             and raw[-20:] == hashlib.sha1(raw[:-20], usedforsecurity=False).digest(), "different held Git index")
    files = []
    with os.scandir(tree) as entries:
        for entry in entries:
            profile_scope._time_left(deadline)
            if entry.name != ".git":
                _require(len(files) < 32768 and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", entry.name) is not None,
                         "unexpected held checkout entry")
                files.append(entry.name)
    manifest, index = hashlib.sha256(), hashlib.sha256()
    _require(int.from_bytes(raw[8:12], "big") == len(files), "wrong held index count")
    left, start = project_mode.WORKTREE_PASS_BYTES, 12
    for name in sorted(files):
        profile_scope._time_left(deadline)
        data, pin = _file(tree / name, left)
        left -= len(data)
        _require(not pin[3] & 0o111, "unexpected held executable")
        # The index entry stores the SHA-1 Git blob ID for this file.
        # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        oid = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest()
        # The trial uses a flat SHA-1 Git index v2, stage zero, no entry flags.
        end = start + (62 + len(name) + 8) // 8 * 8
        _require(end <= len(raw) - 20 and int.from_bytes(raw[start + 24:start + 28], "big") == 0o100644
                 and raw[start + 40:start + 60].hex() == oid
                 and int.from_bytes(raw[start + 60:start + 62], "big") == len(name)
                 and raw[start + 62:end] == name.encode().ljust(end - start - 62, b"\0"),
                 "different held index entry")
        start = end
        manifest.update(f"100644 blob {oid}\t{name}\0".encode())
        index.update(f"100644 {oid} 0\t{name}\0".encode())
    _require(manifest.hexdigest() == after["manifest"] == after["files"]
             and index.hexdigest() == after["index"] == after["staged"], "different held checkout contents")


def verify_held_project(root: Path, plan: HeldCheckpoint, paths: HeldPaths, *, deadline: float) -> None:
    """Diagnostic after verify_held, under the same independent fence. No session or grant."""
    from ai_task import profile_channel
    from ai_task import profile_owner_writes as git
    from ai_task import profile_recovery as recovery

    profile_scope._time_left(deadline)
    _require(profile_scope._current.get() is None and _current.get() is None
             and type(plan) is recovery.HeldCheckpoint and type(paths) is recovery.HeldPaths,
             "expected sealed held inspection")
    try:
        names = {"plan", "0.prepared", "hold.intent", "hold.observed"}
        names.update(f"{i}.{phase}" for i in range(4) for phase in ("before", "after"))
        records = recovery._read_receipts(paths.git, names, plan.git, deadline)
        recovery._verify_git(plan, records)
        vm = recovery._read_receipts(paths.vm, {"vm.intent", "vm.observed", "vm.rechecked"}, plan.vm, deadline)
        held = {"request": plan.request, "candidate": plan.candidate, "vm": _digest(vm["vm.observed"])}
        _require(records["hold.observed"] == records["hold.intent"] == held, "different held receipt")
        identities = [records[f"{i}.before"]["identity"] for i in range(4)]
        source = decode_evidence(plan.authorization)
        binding = plan.interval.registration
        project, initial = _sealed_project(root, binding, source)
        op = source["operation"]["operation_id"]
        trace = project.directory / op
        _require(trace.resolve(strict=True) == trace and project_mode._identity(trace) == source["trace"],
                 "different held Git trace")
        path = trace / "exit.json"
        raw = read_local_regular_file(path, 16384, expected=project_mode._private(path))
        row = source["resource"]
        _require(canonical_json(decode_evidence(raw)) == canonical_json({
            "operation_id": op, "directory": source["directory"], "ref": row["ref"], "oid": row["policy"]["base"],
            "exit": 0, "writers": identities,
        }), "different held Git exit")
        evidence = recovery._verify_init(plan, paths, deadline)
        with open_local_regular_file(project.database, expected=project_mode._private(project.database)) as stream:
            _require(stream.read(20)[18:] == b"\x01\x01", "unsupported held journal mode")
            with closing(sqlite3.connect(project.database.as_uri() + "?mode=ro&immutable=1",
                                         uri=True, timeout=0, isolation_level=None)) as db:
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                db.execute("PRAGMA query_only=ON")
                db.execute("PRAGMA temp_store=MEMORY")
                resource_journal._prepare(db)
                db.execute("BEGIN")
                resource_journal._validate_journal(db, project)
                digest, candidate = git._inventory(db, project, source, identities, vm["vm.intent"]["registration"],
                                                    hashlib.sha256(raw).hexdigest(), ended=True, held=True)
                _require(digest == vm["vm.intent"]["writers"] and candidate == plan.candidate,
                         "different held writer or candidate")
                _check_held_state(db, project, initial, source, evidence["files"]["state.json"][3])
        _check_held_checkout(project, source, records["plan"]["commands"][3]["after"], deadline)
        _require(evidence["binding"] == _digest(project.binding), "different held init binding")
        for name, expected in evidence["files"].items():
            if name in {"state.json", "lifecycle/journal.sqlite3"}:
                continue
            profile_scope._time_left(deadline)
            path = root / ".ai-task" / name
            info = path.lstat()
            actual = [info.st_ino, info.st_mode, info.st_ctime_ns, hashlib.sha256(
                issuance._input(path, 4 << 20)).hexdigest()]
            _require(actual == expected, "changed held init file")
        _require(_sealed_project(root, binding, source) == (project, initial), "changed held project")
        profile_scope._time_left(deadline)
    except (OSError, sqlite3.Error, TypeError, KeyError, ValueError, IndexError, AttributeError,
            profile_channel.Refused) as exc:
        raise LifecycleError("unconfirmed sealed project, retain data") from exc


def _held_copy(db, *, active=True):
    """Refuse a file-backed journal, attachments or temporary objects shadowing main."""
    _require(type(db) is sqlite3.Connection and db.in_transaction is active and db.row_factory is sqlite3.Row,
             "expected an isolated held transaction")
    databases = list(map(tuple, db.execute("PRAGMA database_list")))
    _require(databases in ([(0, "main", "")], [(0, "main", ""), (1, "temp", "")])
             and db.execute("PRAGMA journal_mode").fetchone()[0] == "memory"
             and (len(databases) == 1 or not db.execute("SELECT 1 FROM temp.sqlite_master LIMIT 1").fetchone()),
             "expected only a memory copy")


def _held_delta(db, plan, candidate, identities, writers, tree_receipt):
    from ai_task import profile_channel as channel
    from ai_task import profile_owner as host
    from ai_task import profile_owner_writes as git
    from ai_task.profile_recovery import HeldCheckpoint

    _require(type(plan) is HeldCheckpoint and type(plan.authorization) is bytes and 0 < len(plan.authorization) <= 1 << 20
             and type(candidate) is dict and _digest(candidate) == plan.candidate
             and type(identities) is tuple and len(identities) == 5 and all(type(i) is dict for i in identities)
             and host._digest(writers) and host._digest(tree_receipt), "missing held trial evidence")
    source = decode_evidence(plan.authorization)
    binding = plan.interval.registration
    marker = decode_evidence(source["binding"].encode())
    row, pending = source["resource"], source["operation"]
    request = Command(binding.project_id, 1, binding.admission, source["client"][1], 0,
                      ("run", row["policy"]["task"], "--isolated", "--run-id", row["producer"]))
    _require(canonical_json(source) == plan.authorization and profile_scope._valid(binding, binding.project_id)
             and binding.admission == 1 and host._digest(plan.interval.nonce)
             and request.digest().hex() == plan.request and request.operation != plan.init_operation
             and marker["project"] == binding.project_id and _digest(marker["directory"]) == binding.root
             and _digest(marker["git"]) == binding.common_git and source["git"]["phase"] == "open"
             and source["git"]["kind"] == "git" and row["kind"] == "worktree" and pending["phase"] == "pending",
             "wrong held trial authorization")
    host._same(source["client"], [0, request.operation, binding.project_id, 1, binding.admission, plan.request, None])
    # Construct a value for the SQL validators only. Never resolve or open this path.
    root = Path(marker["root"])
    project = Project(root, root / ".git", "v2", binding.project_id, 1, 1, source["binding"], True, True)
    resource_journal._validate_journal(db, project)
    resource_journal.validate_step(project, row, pending, "issue", start=0, revision=2, cursor={"stage": "creating"})
    _held_publication(db, project, source)
    transition, decision = state_index._heads(db, 1)
    _require(transition is not None and decision is None and candidate["worktree_resource"] == row["resource_id"]
             and candidate["id"] == row["producer"] and candidate["task_id"] == row["policy"]["task"]
             and candidate["revision"] == 1, "different held run")
    host._same(candidate, state_index._record(transition))
    for index, item in enumerate(identities):
        _require(item["role"] == ("git" if index < 4 else "vm") and channel._number(item["pid"])
                 and type(item["generation"]) is str and bool(item["generation"]), "invalid held process")
        host._same(item["interval"], host.interval_wire(plan.interval))
    _require(len({item["pid"] for item in identities}) == 5 and identities[-1]["disk"] == plan.disk.digest(),
             "unexpected held guest")
    rows = git._writer_rows(db, source, identities[:4], identities[4], ended=True, held=True)
    host._same(rows["operation"]["preconditions"], pending["preconditions"])
    actual = rows["resource"]
    host._same(actual, row | {"status": "live", "revision": 3, "identity": actual["identity"],
                              "protection": {"reason": "retained", "release": False}})
    _require(actual["identity"]["directory"] == source["directory"]
             and git._writer_digest(rows, tree_receipt, plan.candidate) == writers, "different held inventory")
    return source["client"][:-1], canonical_json(candidate).decode()


def _held_updates(key, encoded):
    return (
        ("""UPDATE profile_commands SET result=? WHERE revision=? AND operation=?
            AND project=? AND epoch=? AND admission=? AND body=? AND result IS NULL""", (encoded, *key), 1),
        ("UPDATE writer_sessions SET phase='stopped' WHERE phase='unknown'", (), 2),
        ("""UPDATE writer_barrier SET phase='open', revision=3, reason=NULL,
            owner=NULL, resource_id=NULL, resource_revision=NULL
            WHERE id=1 AND phase='held' AND revision=2""", (), 1),
    )


def _resolve_held_rows(db: sqlite3.Connection, plan: HeldCheckpoint, candidate: dict, *,
                       identities: tuple[dict, ...], writers: str, tree_receipt: str, deadline: float) -> None:
    """Rehearse the four row changes on a private memory copy. Never commit or grant access.

    The caller verifies the sealed project, revocation and original owner ledgers.
    Identities are the four ordered Git registrations followed by the guest.
    The external writer-set digest binds their rows and the original tree receipt.
    """
    from ai_task import profile_channel

    try:
        profile_scope._time_left(deadline)
        _require(profile_scope._current.get() is None and _current.get() is None, "active profile")
        _held_copy(db)
        key, encoded = _held_delta(db, plan, candidate, identities, writers, tree_receipt)
        profile_scope._time_left(deadline)
        before = db.total_changes
        db.execute("SAVEPOINT resolve_held")
        try:
            for sql, args, count in _held_updates(key, encoded):
                _require(db.execute(sql, args).rowcount == count, "lost held update")
            _require(db.total_changes == before + 4, "unexpected held changes")
            profile_scope._time_left(deadline)
            db.execute("RELEASE resolve_held")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK TO resolve_held")
                db.execute("RELEASE resolve_held")
            raise
    except (sqlite3.Error, TypeError, KeyError, ValueError, IndexError, AttributeError,
            profile_channel.Refused) as exc:
        raise LifecycleError("unconfirmed held transaction, retain data") from exc


@contextmanager
def _successor_reader(data: bytes, project: Project, deadline: float):
    """Validate a committed rollback-mode image on a query-only memory connection."""
    from ai_task import profile_owner_writes as git

    profile_scope._time_left(deadline)
    _require(type(data) is bytes and 512 <= len(data) <= 64 << 20 and data[:16] == b"SQLite format 3\0"
             and data[18:20] == b"\x01\x01" and int.from_bytes(data[56:60], "big") == 1,
             "invalid successor image")
    page_size = int.from_bytes(data[16:18], "big")
    _require((65536 if page_size == 1 else page_size) * int.from_bytes(data[28:32], "big") == len(data),
             "incomplete successor image")
    with closing(sqlite3.connect(":memory:", timeout=0, isolation_level=None, cached_statements=0)) as reader:
        reader.deserialize(data)
        reader.row_factory = sqlite3.Row
        reader.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        reader.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        reader.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 << 20)
        reader.execute("PRAGMA trusted_schema=OFF")
        reader.execute("PRAGMA temp_store=MEMORY")
        reader.execute("PRAGMA query_only=ON")
        reader.execute("BEGIN")
        _require(reader.execute("PRAGMA query_only").fetchone()[0] == 1 and reader.serialize() == data,
                 "different serialized successor")
        reader.set_authorizer(git._trial_sql)
        resource_journal._validate_journal(reader, project)
        yield reader
    profile_scope._time_left(deadline)


def _read_successor(data: bytes, project: Project, expected: str, deadline: float) -> None:
    """Reopen only the committed bytes. An in-transaction observation is insufficient."""
    from ai_task import profile_owner_writes as git

    with _successor_reader(data, project, deadline) as reader:
        _require(git._trial_version(reader, deadline) == expected, "different committed successor")


def _resumed_report(db, project, initial, request):
    from ai_task import writer_barrier

    sessions = db.execute("SELECT kind,phase FROM writer_sessions ORDER BY kind LIMIT 3")
    barrier = writer_barrier._status(db)
    _require(list(map(tuple, sessions)) == [("git", "stopped"), ("worker", "stopped")]
             and tuple(db.execute("SELECT * FROM writer_barrier").fetchone())
             == (1, 1, 3, None, None, None, None, None, None, "open", None) and barrier["active"] == 0,
             "unconfirmed resumed barrier")
    transition, decision = state_index._heads(db, 1)
    _require(transition is not None and decision is None, "expected one unaccepted run")
    record = state_index._record(transition)
    tree = resource_journal._row(db.execute(
        "SELECT * FROM resources WHERE resource_id=?", (record["worktree_resource"],)).fetchone())
    snapshot = _held_snapshot(db, project, initial, {"resource": tree})
    _require(canonical_json(snapshot.state["runs"]) == canonical_json({record["id"]: record})
             and snapshot.state["lifecycle_transition"] == transition["operation_id"]
             and snapshot.state["lifecycle_revision"] == record["revision"] == 1
             and "lifecycle_acceptances" not in snapshot.state and record["status"] == "prepared",
             "changed resumed state or run")
    for row in db.execute("SELECT * FROM resources"):
        resource = resource_journal._row(row)
        _require(resource["status"] == "live" and resource["producer"] == record["id"]
                 and canonical_json(resource["protection"]) == canonical_json({"reason": "retained", "release": False}),
                 "expected retained run resources")
    rows = db.execute("SELECT * FROM profile_commands LIMIT 2").fetchall()
    _require(len(rows) == 1 and rows[0]["operation"] != request.operation, "unexpected profile command history")
    run = Command(project.project_id, 1, 1, rows[0]["operation"], 0,
                  ("run", record["task_id"], "--isolated", "--run-id", record["id"]))
    _require(tuple(rows[0]) == (0, run.operation, run.project, 1, 1, run.digest().hex(), canonical_json(record).decode()),
             "different resumed run result")
    return dict(v2_commands._identity(project), writer_barrier=barrier)


def resumed_status(root: Path, scope: profile_scope.ProfileScope, request: Command,
                   resume: dict, check_channel: Callable[[], None]) -> dict:
    """Read the retained run in admission two. The installer authenticates the full manifest on both sides.

    No on-disk SQLite connection, command intent, acceptance or release authority.
    """
    from ai_task import profile_channel, profile_owner

    try:
        _require(type(root) is PosixPath and root.is_absolute() and type(scope) is profile_scope.ProfileScope
                 and scope is profile_scope._current.get() and _current.get() is None and type(request) is Command
                 and request.argv == ("lifecycle", "status") and request.epoch == request.revision == 1
                 and request.admission == scope.admission == 2 and callable(check_channel),
                 "expected second admission status")
        binding = scope._interval.registration
        _require(profile_scope._valid(binding, request.project) and type(resume) is dict
                 and resume.keys() == {"binding", "database", "manifest"}
                 and type(resume["binding"]) is str and 0 < len(resume["binding"]) <= 16384
                 and profile_owner._digest(resume["database"]) and profile_owner._digest(resume["manifest"]),
                 "invalid status pins")
        pins, body = resume.copy(), Command.parse(request.body()).digest()

        def observe():
            _require(check_channel() is None and mac_coordinator.require(root).profile_owner is scope
                     and scope._interval.registration is binding and scope._writes is None and scope._disk is None
                     and scope._issuance is None and _current.get() is None and request.digest() == body
                     and resume == pins, "lost status continuity")
            project, initial = _bound_held_project(root, binding, pins)
            path = project.database
            info = project_mode._private(path)
            _apply_target(project, (info.st_dev, info.st_ino))
            data = read_local_regular_file(path, 64 << 20, expected=info)
            _require(hashlib.sha256(data).hexdigest() == pins["database"], "changed resumed database")
            with _successor_reader(data, project, scope._deadline) as db:
                report = _resumed_report(db, project, initial, request)
            return report, info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns

        first = observe()
        _require(observe() == first, "changed resumed status")
        return first[0]
    except (OSError, sqlite3.Error, TypeError, KeyError, ValueError, IndexError, AttributeError,
            profile_channel.Refused) as exc:
        raise LifecycleError("unconfirmed resumed profile, retain data") from exc


def _commit_successor_rows(db: sqlite3.Connection, plan: HeldCheckpoint, candidate: dict, preview: HeldPreview, *,
                           manifest: str, identities: tuple[dict, ...], writers: str,
                           tree_receipt: str, deadline: float) -> bytes:
    """Commit a single synthetic successor on a dedicated, freshly deserialized memory connection.

    The caller owns the connection, supplies independently verified evidence and
    discards this copy on any failure, including a failed readback after commit.
    Never open a project, publish bytes, close its interval or grant admission.
    Replay on the same connection or its output is refused. Preventing reuse of
    the original input on a second connection needs a separate external owner.
    """
    from ai_task import profile_owner as host
    from ai_task import profile_owner_writes as git
    from ai_task import profile_recovery as recovery

    try:
        profile_scope._time_left(deadline)
        _require(profile_scope._current.get() is None and _current.get() is None
                 and type(plan) is recovery.HeldCheckpoint and type(preview) is recovery.HeldPreview
                 and all(host._digest(value) for value in (preview.request, preview.candidate, preview.project_manifest,
                                                          preview.original_database, preview.before, preview.after))
                 and preview.before != preview.after and preview.request == plan.request
                 and preview.candidate == plan.candidate == _digest(candidate)
                 and host._digest(manifest) and preview.project_manifest == manifest, "wrong held preview")
        # Reject file connections and an existing transaction before even taking a write lock.
        _held_copy(db, active=False)
        _require(db.total_changes == 0, "expected a fresh successor")
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 << 20)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA foreign_keys=ON")
        size = db.execute("PRAGMA page_size").fetchone()[0] * db.execute("PRAGMA page_count").fetchone()[0]
        _require(512 <= size <= 64 << 20 and db.execute("PRAGMA trusted_schema").fetchone()[0] == 0
                 and db.execute("PRAGMA temp_store").fetchone()[0] == 2
                 and db.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "unsafe successor connection")
        db.execute("BEGIN IMMEDIATE")
        try:
            _held_copy(db)
            original = db.serialize()
            _require(len(original) == size and hashlib.sha256(original).hexdigest() == preview.original_database,
                     "different original database")
            del original
            marker = decode_evidence(plan.authorization)["binding"]
            project = Project(Path("."), None, "v2", plan.interval.registration.project_id, 1, 1, marker, True, True)
            resource_journal._validate_journal(db, project)
            _require(git._trial_version(db, deadline) == preview.before
                     and git._trial_version(db, deadline, result=canonical_json(candidate).decode()) == preview.after,
                     "different successor versions")
            _resolve_held_rows(db, plan, candidate, identities=identities, writers=writers,
                               tree_receipt=tree_receipt, deadline=deadline)
            _require(db.in_transaction and db.total_changes == 4, "unexpected successor write")
            resource_journal._validate_journal(db, project)
            _require(git._trial_version(db, deadline) == preview.after, "different successor delta")
            profile_scope._time_left(deadline)
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        _require(not db.in_transaction, "unconfirmed successor commit")
        data = db.serialize()
        _read_successor(data, project, preview.after, deadline)
        return data
    except (sqlite3.Error, TypeError, KeyError, ValueError, IndexError, AttributeError) as exc:
        raise LifecycleError("unconfirmed successor copy, retain original") from exc


def _apply_target(project, identity, *, writing=False):
    """Metadata only. Closing a second descriptor could drop SQLite's process locks."""
    path = project.database
    info = project_mode._private(path)
    journal = path.with_name(path.name + "-journal")
    _require(path.resolve(strict=True) == path and (info.st_dev, info.st_ino) == identity
             and not any(present(Path(str(path) + suffix)) for suffix in ("-wal", "-shm"))
             and present(journal) is writing
             and (not writing or project_mode._private(journal).st_dev == info.st_dev)
             and not any(p.name.startswith(path.name + "-") and p != journal for p in path.parent.iterdir()),
             "changed held database or pending sidecar")
    return info


def _apply_held_rows(permit: _HeldApply, *, deadline: float) -> str:
    """One in-place synthetic transaction under the installer's exclusive fence.

    The registry owner must exclude every other opener and preserve both images.
    Never open a caller-selected database, replay a commit, repair a sidecar or
    grant admission. Even a failed readback may follow a durable commit. Only a
    separate sealed inspection can resolve that outcome. Return the observed file
    hash, not an assertion that SQLite reproduced an in-memory page layout.
    """
    from ai_task import profile_channel, profile_recovery
    from ai_task import profile_owner_writes as git

    try:
        profile_scope._time_left(deadline)
        _require(type(permit) is profile_recovery._HeldApply and profile_scope._current.get() is None
                 and _current.get() is None and permit.claim(deadline) is None, "missing held apply permit")
        plan, preview, original = permit.plan, permit.preview, permit.original
        root, identity = permit.root, permit.identity
        _require(type(plan) is profile_recovery.HeldCheckpoint and type(preview) is profile_recovery.HeldPreview
                 and type(root) is PosixPath and root.is_absolute() and ".." not in root.parts
                 and type(identity) is tuple and len(identity) == 2 and all(type(i) is int for i in identity)
                 and type(original) is bytes and 512 <= len(original) <= 64 << 20 and original[18:20] == b"\x01\x01"
                 and hashlib.sha256(original).hexdigest() == preview.original_database
                 and type(permit.image) is bytes and 512 <= len(permit.image) <= 64 << 20,
                 "different held apply evidence")
        # Replay against the independently preserved bytes first, including the
        # candidate, five identities and the expected complete logical delta.
        with closing(sqlite3.connect(":memory:", isolation_level=None, cached_statements=0, timeout=0)) as copy:
            copy.row_factory = sqlite3.Row
            copy.deserialize(original)
            copy.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            image = _commit_successor_rows(copy, plan, permit.candidate, preview, manifest=preview.project_manifest,
                                           identities=permit.identities, writers=permit.writers,
                                           tree_receipt=permit.tree_receipt, deadline=deadline)
            _require(image == permit.image, "different preserved successor")
        binding = plan.interval.registration
        source = decode_evidence(plan.authorization)
        project, _ = _bound_held_project(root, binding, source)
        path = project.database
        info = _apply_target(project, identity)
        _require(read_local_regular_file(path, 64 << 20, expected=info) == original,
                 "apply requires the unchanged original")
        profile_scope._time_left(deadline)
        with closing(resource_journal._connect(path, 0, write=True)) as db:
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 << 20)
            if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
                db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            _apply_target(project, identity)
            resource_journal._prepare(db)
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA cache_spill=OFF")
            db.execute("BEGIN EXCLUSIVE")
            try:
                _require(list(map(tuple, db.execute("PRAGMA database_list"))) == [(0, "main", str(path))]
                         # PRAGMA names come only from the literal settings pairs below.
                         # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                         and all(db.execute(f"PRAGMA {name}").fetchone()[0] == value for name, value in (
                             ("journal_mode", "delete"), ("fullfsync", 1), ("synchronous", 2),
                             ("trusted_schema", 0), ("foreign_keys", 1), ("temp_store", 2), ("cache_spill", 0)))
                         and db.serialize() == original, "unconfirmed exclusive held transaction")
                db.set_authorizer(git._trial_sql)
                key, encoded = _held_delta(db, plan, permit.candidate, permit.identities,
                                           permit.writers, permit.tree_receipt)
                _require(git._trial_version(db, deadline) == preview.before
                         and git._trial_version(db, deadline, result=encoded) == preview.after,
                         "different held apply versions")
                _require(permit.check(deadline) is None, "held apply fence lost")
                current = _apply_target(project, identity)
                _require((current.st_size, current.st_mtime_ns, current.st_ctime_ns)
                         == (info.st_size, info.st_mtime_ns, info.st_ctime_ns), "held journal changed under lock")
                profile_scope._time_left(deadline)
                for sql, args, count in _held_updates(key, encoded):
                    _require(db.execute(sql, args).rowcount == count, "lost held update")
                resource_journal._validate_journal(db, project)
                _require(db.in_transaction and db.total_changes == 4 and git._trial_version(db, deadline) == preview.after,
                         "different in-place held delta")
                _apply_target(project, identity, writing=True)
                profile_scope._time_left(deadline)
                db.set_authorizer(None)
                db.execute("COMMIT")
            except BaseException:
                db.set_authorizer(None)
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            _require(not db.in_transaction, "unconfirmed held commit")
        _apply_target(project, identity)
        resource_journal._sync_directory(path.parent)
        observed = _apply_target(project, identity)
        data = read_local_regular_file(path, 64 << 20, expected=observed)
        _read_successor(data, project, preview.after, deadline)
        current = _apply_target(project, identity)
        _require((current.st_size, current.st_mtime_ns, current.st_ctime_ns)
                 == (observed.st_size, observed.st_mtime_ns, observed.st_ctime_ns), "unstable committed journal")
        profile_scope._time_left(deadline)
        return hashlib.sha256(data).hexdigest()
    except (OSError, sqlite3.Error, TypeError, KeyError, ValueError, IndexError, AttributeError,
            profile_channel.Refused) as exc:
        raise LifecycleError("unconfirmed held apply, retain all copies") from exc


def _initial_files(project: Project) -> dict:
    """Confirm the fresh scaffold, including the baseline init writes best-effort."""
    root = project.root
    app = root / ".ai-task"
    empty = {"inbox.jsonl", "decisions.jsonl", "state.lock", "cleanup/worktree-maintenance.lock",
             *(f"{name}/.gitkeep" for name in ("runs", "worktrees", "reports", "packets", "cleanup"))}
    expected = empty | {"config.toml", "state.json", "policies/default.toml", runs.POLICY_BASELINE_FILE,
                        "lifecycle/current.json", "lifecycle/journal.sqlite3"}
    for source, dest in init.bootstrap_doc_targets(root) + init.bootstrap_script_targets(root):
        if source.is_file():
            expected.add(dest.relative_to(app).as_posix())
    files = {}
    for name in sorted(expected):
        path = app / name
        _require(present(path), "missing initial profile file")
        info = path.lstat()
        data = issuance._input(path, 4 << 20)
        _require(not data if name in empty else bool(data), "incomplete initial profile")
        files[name] = [info.st_ino, info.st_mode, info.st_ctime_ns, hashlib.sha256(data).hexdigest()]
    _require(runs.read_policy_baseline(root) == runs.policy_baseline_hashes(root),
             "unverified initial policy")
    return files


@dataclass(frozen=True)
class _Access:
    coordinator: Coordinator
    request: Command


def check_profile(root: Path, project: str, *, initializing: bool = False) -> None:
    """Recheck the owner on marker resolution, including direct handler calls."""
    access = _current.get()
    _require(type(access) is _Access and access.coordinator.active is access)
    owner, command = access.coordinator, access.request
    _require(owner.root == root and project == command.project and (not initializing or owner._initial_command(command)))
    # Child Git and VM processes can still be active inside a transaction.
    # Recheck their confinement via the owner, not an idle-process inventory.
    owner.scope._context(root)
    owner.check_owner(command)


def managed_policy(root: Path, project: str) -> str:
    check_profile(root, project, initializing=True)
    argv = _current.get().request.argv
    queue = profile_cli.queue_init(argv)
    if not (output_init(argv) or queue):
        return ""
    other = ('\n[project_outputs.outputs.feed]\nproducer = "stream"\nroot = "feed"\n'
             'reproducible = true\nkeep_generations = 1\n') if queue else ""
    return ('\n[project_outputs.outputs.build]\nproducer = "builder"\nroot = "out"\n'
            'reproducible = true\nkeep_generations = 1\n') + other


def issue(project: Project, task: str, run_id: str) -> dict:
    """Issue on the coordinator thread. Never transfer access to a CLI child."""
    check_profile(project.root, project.project_id)
    access = _current.get()
    _require(access.request.argv == ("run", task, "--isolated", "--run-id", run_id))
    access.coordinator.check(access.request)
    args = access.request.parse_args()
    args.isolated, args.issue_only = False, True
    return issuance.issue_run(project, args)


class _Retained(LifecycleError):
    """Only the fixed Git trial may stop normally with the command still pending."""

    def __init__(self, fields: dict[str, str]):
        _require(type(fields) is dict and fields.keys() == {"request", "candidate"} and all(
            type(value) is str and re.fullmatch("[0-9a-f]{64}", value) for value in fields.values()
        ), "invalid retained command")
        super().__init__("protected run held for independent revocation")
        self.fields = fields.copy()


def _hold_run(owner, store, request, result, *, checkout=None):
    """Freeze a supervised run for inspection. No publication or reopening here."""
    from ai_task import profile_owner as host
    from ai_task import writer_barrier as wb

    host.require_endpoint(owner)
    with wb._maintenance(store.project):
        draining = wb.barrier_status(store)
        _require(draining["phase"] == "draining" and draining["revision"] == 1
                 and draining["resource_id"] == result["worktree_resource"]
                 and draining["owner"] == wb._identity(os.getpid()), "expected supervised writer drain")
        mac_isolation._issuance(store, result)
        fields = {"request": request.digest().hex(), "candidate": _digest(result)}
        context, reply = owner._platform._exchange({"state": "holding", **fields}, owner._deadline)
        host._same(reply, context | {"state": "hold", **fields})
        wb._change(store, draining, "held", "writer revocation unconfirmed", owner._deadline)
        context, reply = owner._platform._exchange({"state": "held", **fields}, owner._deadline)
        host._same(reply, context | {"state": "retained", **fields})
    # Full revocation includes detaching the volume. This coordinator cannot
    # write a result in that interval, even if the VM itself has exited.
    if checkout is not None:
        raise _Retained(fields)
    raise LifecycleError("protected run held for independent revocation")


def _preflight(owner, checkout, request):
    from ai_task import profile_channel as ch
    from ai_task import profile_owner as host
    from ai_task import profile_queries

    host.require_endpoint(owner)
    target = checkout.plan
    plan = profile_queries.Plan(target.root, target.task, target.run, target.base)
    fields = {"request": request.digest().hex(), "plan": plan.binding()}
    for channel in checkout.peers:
        ch._idle(channel)
    context, reply = owner._platform._exchange({"state": "preflight", **fields}, checkout.deadline)
    host._same(reply, context | {"state": "prepared_run", **fields})
    for channel in checkout.peers:
        ch._idle(channel)
    host.require_endpoint(owner)
    return plan


def _guest(owner, store, request, result):
    """Reserve one worker and bind its gated process before the owner admits it."""
    from ai_task import profile_owner as host
    from ai_task import writer_barrier as wb

    host.require_endpoint(owner)
    deadline = owner._deadline
    rid = result["worktree_resource"]
    fields = {"request": request.digest().hex()}
    with wb._maintenance(store.project):
        mac_isolation._issuance(store, result)
        with wb.writer_session(store, rid, "worker") as writer:
            barrier = wb._request(store, rid, writer.owner, deadline)
            _require(barrier["phase"] == "draining" and barrier["revision"] == 1
                     and barrier["active"] == 2 and barrier["owner"] == writer.owner,
                     "unexpected guest barrier")
            context, reply = owner._platform._exchange({"state": "guest", **fields}, deadline)
            pid, generation = reply["pid"], reply["generation"]
            _require(type(pid) is int and 1 < pid < 2**31 and pid != os.getpid()
                     and type(generation) is str and bool(generation), "invalid guest identity")
            fields.update(pid=pid, generation=generation)
            host._same(reply, context | {"state": "register_guest", **fields})

            def gated():
                _require(wb._identity(pid) == generation and os.getpgid(pid) == pid
                         and wb._identity(pid) == generation, "guest process changed")

            with wb._transition(store, coordination=True, deadline=deadline) as db:
                _require(wb._check_barrier(db, barrier)["producer"] == result["id"]
                         and wb._session(db, writer)["phase"] == "open" and not db.execute(
                             "SELECT 1 FROM writer_processes WHERE session_id=? OR pid=? LIMIT 1",
                             (writer.session_id, pid)).fetchone(), "unexpected guest writer")
                gated()
                db.execute("INSERT INTO writer_processes VALUES(?,?,?,?)", (writer.session_id, pid, pid, generation))
            gated()
            context, reply = owner._platform._exchange({"state": "bound_guest", **fields}, deadline)
            host._same(reply, context | {"state": "observed_guest", **fields})


@dataclass(frozen=True)
class Assessment:
    """The independent runner binds the decision to the inspected candidate."""

    stage: str
    candidate: str
    verdict: str
    report_sha256: str


class Coordinator:
    """One admission and one fresh issuance. Losing either owner ends the trial."""

    def __init__(self, root: Path, owner: profile_scope.ProfileScope, ledger: Ledger,
                 assess: Callable[[str, str], Assessment], *, checkout=None):
        _require(type(owner) is profile_scope.ProfileScope and type(ledger) is Ledger)
        self.root, self.owner, self.ledger, self.assess = root, owner, ledger, assess
        self.scope = mac_coordinator.require(root)
        self.binding = owner._interval.registration
        self.nonce = owner.check(self.binding.project_id, self.binding.admission)
        self.checkout = checkout
        self.output_inspection = None
        self.output_queue = False
        if checkout is not None:
            from ai_task import profile_git, profile_owner

            profile_owner.require_endpoint(owner)
            _require(type(checkout) is profile_git.Checkout and type(checkout.plan) is profile_git.Plan
                     and checkout.plan.root == root and checkout.plan.interval is owner._interval
                     and checkout.deadline == owner._deadline and len(checkout.peers) == 4,
                     "foreign installed Git plan")
        ledger.require_binding(root, self.binding.project_id, self.binding.admission, self.nonce)
        self.external = (ledger, ledger.path, ledger.directory)
        _require((self.binding.root, self.binding.common_git) == roots(root), "registration mismatch")
        self.lock = threading.Lock()
        self.active: _Access | None = None
        self.verified: Assessment | None = None
        self.reviewed: Assessment | None = None
        self.accepted: str | None = None
        self.initial: Project | None = None
        self.confirmed: dict[str, str] = {}
        self.pending = False
        self._retained: _Retained | None = None
        owner.track_pending(self)

    def check_owner(self, request: Command) -> None:
        _require(type(request) is Command and request.epoch == 1 and request.project == self.binding.project_id
                 and request.admission == self.binding.admission)
        _require(profile_scope._current.get() is self.owner, "profile continuity lost")
        _require((self.ledger, self.ledger.path, self.ledger.directory) == self.external)
        self.ledger.require_binding(self.root, request.project, request.admission, self.nonce)

    def check(self, request: Command) -> None:
        self.check_owner(request)
        _require(mac_coordinator.require(self.root) is self.scope)
        _require(roots(self.root) == (self.binding.root, self.binding.common_git), "profile root changed")

    def _initial_command(self, request: Command) -> bool:
        if self.output_inspection is None:
            return not self.output_queue and request.argv == _INIT
        from ai_task import profile_owner, profile_queries

        profile_owner.require_endpoint(self.owner)
        reserved = (request == profile_cli.queue_commands(request.project, self.output_inspection.base)[0]
                    if self.output_queue else output_init(request.argv))
        return (reserved and request.admission == 1 and request.revision == 0
                and self.checkout is None and not self.confirmed
                and self.output_inspection == profile_queries.Plan(self.root, "OPEN-001", "one", request.argv[-1]))

    def _project(self, request: Command) -> Project:
        project = resolve_project(self.root, strict_registration=True)
        _require(project.profiled and project.root == self.root and project.common == self.root / ".git"
                 and project.mode == "v2" and project.project_id == request.project
                 and project.epoch == request.epoch and project.generation == 1 and project.worktrees,
                 "registered v2 project required")
        _require(project == self.initial or (self.initial is None and self._initial_command(request)),
                 "profile binding changed")
        return project

    def _init(self, request, args, check_channel):
        def before():
            _require(not init.guard_applies(self.root) and not present(self.root / init.GUARD_REL),
                     "tracked guard requires separate review")
            project = resolve_project(self.root, strict_registration=True)
            _require(project.mode == "legacy" and project.root == self.root and project.common == self.root / ".git"
                     and not present(self.root / ".ai-task") and request.revision == 0, "expected empty registration")
            return {"roots": list(roots(self.root)), "mode": "absent", "markers": []}

        def effect():
            check_channel()
            self.check(request)
            args.repo = str(self.root)
            with redirect_stdout(StringIO()):
                cli.init_repo(args, new_mode="v2", registered_project=request.project)
            return {}

        def confirm(original):
            _require(original == {"roots": list(roots(self.root)), "mode": "absent", "markers": []})
            project = self._project(request)
            store = Journal(self.root)
            _require(store.project == project)
            state_index.check(store)
            with store._transaction(write=False) as db:
                for table in ("profile_commands", "plans", "resources", "operations", "writer_sessions",
                              "writer_processes", "acceptances", "output_heads", "state_runs"):
                    # This loop checks only the literal SQLite tables above.
                    # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                    _require(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None,
                             "initial project changed")
                _require(db.execute("SELECT 1 FROM writer_barrier WHERE phase='open' AND revision=0").fetchone()
                         is not None, "initial writer barrier changed")
            return {"binding": _digest(project.binding), "files": _initial_files(project)}

        result = self.ledger.run(request, check=lambda: self.check(request), before=before, effect=effect, confirm=confirm)
        self.initial = self._project(request)
        return result

    def _candidate(self, project: Project, run: str) -> str:
        _require(self.scope.accepts(project, run), "unconfirmed issuance")
        store = Journal(self.root)
        state = issuance.read_state_v2(project)
        issuance.check_state_anchor(store, state)
        record = state["runs"][run]
        tree, proof = mac_isolation._issuance(store, record)
        fingerprint = tree_archive.fingerprint(project.root, tree, deadline=self.scope.deadline)
        return _digest([self.nonce, run, proof.hex(), fingerprint])

    def _assessment(self, stage, project, run):
        _require(self.accepted is None, "candidate already accepted")
        if stage == "verify":
            self.verified = self.reviewed = None
            expected = "pass"
        else:
            self.reviewed = None
            expected = "approve"
        candidate = self._candidate(project, run)
        if stage == "review":
            _require(self.verified is not None and self.verified.candidate == candidate, "fresh Verify required")
        # The evaluator receives only the fingerprint. Even a direct handler
        # invoked from its callback must not inherit coordinator access.
        result = self._outside(self.assess, stage, candidate)
        _require(type(result) is Assessment and result.stage == stage and result.candidate == candidate
                 and result.verdict == expected and type(result.report_sha256) is str
                 and re.fullmatch("[0-9a-f]{64}", result.report_sha256) is not None
                 and self._candidate(project, run) == candidate, "candidate assessment failed")
        if stage == "verify":
            self.verified = result
        else:
            self.reviewed = result
        return {"run": run, "stage": stage, "verdict": expected, "report_sha256": result.report_sha256}

    def _authorize(self, project, run):
        candidate = self._candidate(project, run)
        _require(self.verified is not None and self.reviewed is not None
                 and self.verified.candidate == self.reviewed.candidate == candidate,
                 "fresh Verify and review required")
        return candidate

    def _read(self, project, args):
        if args.command in ("verify", "review"):
            return self._assessment(args.command, project, args.run_id)
        with redirect_stdout(StringIO()) as output:
            if args.command == "plan":
                v2_commands.preview(project, args)
            else:
                _require(v2_commands.dispatch(self.root, args))
        return json.loads(output.getvalue())

    def queue_close(self, request: Command) -> bool:
        if not self.output_queue or self.output_inspection is None or self.checkout is not None:
            return False
        commands = profile_cli.queue_commands(self.binding.project_id, self.output_inspection.base)
        index = min(len(self.confirmed) + 1, profile_cli.FINAL_REVISION + 1)
        return index > len(profile_cli.QUEUE_OUTPUTS) and request == commands[index]

    def _verify_outputs(self, project):
        if self.output_queue:
            mac_coordinator.verify_output_queue(project)
        else:
            mac_coordinator.verify_managed_outputs(project)

    def _managed_close(self, project, store, args, *, repeat):
        from ai_task import profile_queries

        _require(self.scope.outputs_only and self.scope.covers(project), "unconfirmed publications")
        with profile_queries.route(self.owner, self.output_inspection):
            if not repeat:
                return self._read(project, args)
            self._verify_outputs(project)
            result = self._recheck_close(store, queue=self.output_queue)
            self._verify_outputs(project)
            return result

    def _recheck_close(self, store, *, queue=False):
        # A historical clean report never certifies the current inventory.
        return v2_housekeeping.close(store, deadline=min(self.scope.deadline, time.monotonic() + 30),
                                     max_entries=120000 if queue else 30000, max_runs=1 if queue else 3,
                                     phase="close", read_only=True)

    def _history(self, store, intent=None):
        """Bound the read by the live owner's receipts plus one unexpected row."""
        expected = self.confirmed.copy()
        if intent is not None:
            expected[intent[1]] = _digest((*intent, None))
        try:
            with store._transaction(write=False, deadline=self.scope.deadline) as db:
                rows = db.execute("SELECT * FROM profile_commands ORDER BY revision LIMIT ?",
                                  (len(expected) + 1,)).fetchall()
            _require(len(rows) == len(expected) and all(
                row["revision"] == index and expected.get(row["operation"]) == _digest(tuple(row))
                for index, row in enumerate(rows)
            ), "profile command history changed")
            return {row["operation"]: row for row in rows}
        except BaseException:
            # A later repair of the visible row cannot restore continuity.
            self.pending = True
            raise

    def _route(self, request: Command, check_channel: Callable[[], None]) -> dict:
        _require(not self.pending, "unconfirmed profile operation")
        args = request.parse_args()
        if self.checkout is not None:
            plan = self.checkout.plan
            expected = _INIT if self.initial is None else ("run", plan.task, "--isolated", "--run-id", plan.run)
            _require(request.argv == expected and request.revision == 0, "unexpected Git trial request")
        managed = self.output_inspection is not None
        if self.output_queue:
            _require(managed and self.checkout is None, "missing owner queue")
            queue = profile_cli.queue_commands(request.project, self.output_inspection.base)
            index = 0 if self.initial is None else min(len(self.confirmed) + 1, profile_cli.FINAL_REVISION + 1)
            _require(request == queue[index], "unexpected queue order")
        publishing = request.argv in (profile_cli.QUEUE_OUTPUTS if self.output_queue else OUTPUTS)
        if args.command == "init":
            _require(self._initial_command(request) and (not managed or self.initial is None),
                     "unreserved initialization")
            return self._init(request, args, check_channel)
        self.ledger.available(request)
        project = self._project(request)
        store = Journal(self.root)
        _require(store.project == project)
        accepting = args.command == "lifecycle" and args.action == "accept"
        closing = (request.argv in (profile_cli.QUEUE_DRAIN, profile_cli.QUEUE_CLOSE)
                   if self.output_queue else request.argv == _CLOSE)
        running = args.command == "run" and args.isolated
        if managed:
            _require(self.checkout is None and self.initial == project and request.admission == 1
                     and (self.output_queue or (publishing and request.revision == OUTPUTS.index(request.argv))
                          or (closing and request.revision == 2)), "unexpected managed command")
        else:
            _require(not publishing, "unreserved publication")
        writing = running or accepting or closing or publishing
        _require(writing or args.command in ("verify", "review", "plan", "storage")
                 or request.argv == ("lifecycle", "status"), "unsupported command for fresh profile")
        previous = self._history(store).get(request.operation)
        key = (request.revision, request.operation, request.project, request.epoch, request.admission, request.digest().hex())
        if previous is not None:
            _require(tuple(previous)[:-1] == key, "profile operation conflict")
            if managed:
                count = profile_cli.FINAL_REVISION + 1 if self.output_queue else 3
                _require(closing and len(self.confirmed) == count, "unexpected managed repeat")
                return self._managed_close(project, store, args, repeat=True)
            if closing:
                return self._recheck_close(store)
            return {**json.loads(previous["result"]), "replay": True}
        _require(len(self.confirmed) == request.revision, "stale command revision")
        if not writing:
            return self._read(project, args)
        if running:
            from ai_task.profile_volume import native_path

            # Only the supervised trial can reach a native project. Its owner
            # must still acknowledge the exact plan before we write an intent.
            _require(self.checkout is not None or not native_path(project.root), "independent profile writer unavailable")
            _require(not self.scope.proof, "trial already issued")
        if accepting:
            _require(self.accepted is None, "candidate already accepted")
            candidate = self._authorize(project, args.run_id)
        if closing and managed:
            self._verify_outputs(project)
        if closing and not managed:
            _require(self.scope.covers(project), "unconfirmed guest")
            state = issuance.read_state_v2(project)
            _require(self.accepted is not None and self.scope.run in state.get("lifecycle_acceptances", {}),
                     "acceptance required")
            if store.resource(self.scope.tree)["status"] == "live":
                _require(self._authorize(project, self.scope.run) == self.accepted, "accepted candidate changed")
            else:
                return self._recheck_close(store)
        self.check(request)
        check_channel()
        self._history(store)
        self.pending = True
        if self.checkout is not None:
            inspection = _preflight(self.owner, self.checkout, request)
            self.check(request)
            check_channel()
            self._history(store)
        with store._transaction() as db:
            db.execute("INSERT INTO profile_commands VALUES (?,?,?,?,?,?,NULL)", key)
        self.check(request)
        check_channel()
        self._history(store, key)
        if running:
            from ai_task.profile_owner import _Remote

            if self.checkout is not None:
                from ai_task import profile_queries

                args.isolated, args.issue_only = False, True
                with profile_queries.route(self.owner, inspection):
                    result = issuance.issue_run(project, args, checkout=self.checkout)
                self._history(store, key)
                _guest(self.owner, store, request, result)
            else:
                result = mac_isolation.finish_isolated(project, args.task, args.run_id, deadline=self.scope.deadline)
            if type(self.owner._platform) is _Remote:
                try:
                    _hold_run(self.owner, store, request, result, checkout=self.checkout)
                except _Retained as retained:
                    # Check the NULL intent while dispatch still holds the
                    # command context. Its normal exit expects a saved result.
                    _require(type(retained) is _Retained and self.checkout is not None and self.pending is True,
                             "unexpected retained command")
                    self._history(store, key)
                    _require(key[-1] == request.digest().hex() and retained.fields == {
                        "request": key[-1], "candidate": _digest(result),
                    }, "retained command changed")
                    self._retained = retained
                    raise
        elif publishing:
            from ai_task import project_outputs

            if request.revision == 0:
                if self.output_queue:
                    mac_coordinator.start_output_queue(project)
                else:
                    mac_coordinator.start_managed_outputs(project)
            with redirect_stdout(StringIO()) as output:
                project_outputs.project_outputs_cmd_v2(project, args)
            result = json.loads(output.getvalue())
            if self.output_queue:
                mac_coordinator.remember_queue_output(project, result["resource_id"])
            else:
                mac_coordinator.remember_managed_output(project, result["resource_id"])
        elif managed:
            _require(closing)
            result = self._managed_close(project, store, args, repeat=False)
        elif accepting:
            _require(self._authorize(project, args.run_id) == candidate, "candidate changed before acceptance")
            result = migration_commands._accept(project, args.run_id, self.scope)
        else:
            _require(self._authorize(project, self.scope.run) == self.accepted, "candidate changed before closure")
            result = self._read(project, args)
        self.check(request)
        self._history(store, key)
        encoded = canonical_json(result).decode()
        with store._transaction() as db:
            _require(db.execute("""UPDATE profile_commands SET result=? WHERE revision=? AND operation=?
                                AND project=? AND epoch=? AND admission=? AND body=? AND result IS NULL""",
                                (encoded, *key)).rowcount == 1)
        self.confirmed[request.operation] = _digest((*key, encoded))
        self._history(store)
        if accepting:
            self.accepted = candidate
        self.pending = False
        if closing and managed:
            self._verify_outputs(project)
        return result

    def _outside(self, callback, *args):
        access = self.active
        self.active = None
        token = _current.set(None)
        try:
            return callback(*args)
        finally:
            _current.reset(token)
            self.active = access

    def dispatch(self, request: Command, check_channel: Callable[[], None]) -> dict:
        self.check(request)
        _require(_current.get() is None and self.lock.acquire(blocking=False), "profile coordinator busy")
        self.active = _Access(self, request)
        token = _current.set(self.active)
        try:
            self._outside(check_channel)
            if self.output_inspection is None:
                result = self._route(request, lambda: self._outside(check_channel))
            else:
                with runs.without_model_commands() as counts:
                    result = self._route(request, lambda: self._outside(check_channel))
                if request.argv in (_CLOSE, profile_cli.QUEUE_DRAIN, profile_cli.QUEUE_CLOSE):
                    result = {**result, "model_calls": counts[0]}
            self._outside(check_channel)
            self.check(request)
            if self.initial is not None:
                self._history(Journal(self.root))
            return result
        finally:
            self.active = None
            _current.reset(token)
            self.lock.release()
