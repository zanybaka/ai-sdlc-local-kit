"""One private installed acceptance run. The ordinary CLI cannot enter this profile."""

from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from ai_task import mac_isolation as host
from ai_task import profile_owner, profile_scope
from ai_task import writer_barrier as wb
from ai_task.claude_attempt import _file_id, _native_files, _process
from ai_task.local_storage import read_local_regular_file
from ai_task.mac_generation import FlatGeneration
from ai_task.maintenance_budget import charge_metadata, current_budget
from ai_task.project_mode import (
    LifecycleError,
    Project,
    _private,
    present,
    resolve_project,
)
from ai_task.resource_journal import Journal, _row, canonical_json

_current: ContextVar[_Scope | None] = ContextVar("private_mac_acceptance", default=None)


def _require(ok, message="continuous Mac isolation unavailable, retain data"):
    if not ok:
        raise LifecycleError(message)


def _bootstrap(root: Path) -> tuple:
    """The trusted installer owns the runtime and starts exactly one fixed program."""
    installation = host._trusted_root(root)
    runtime = root.parent.parent / "runtime"
    # Only the isolated acceptance harness supplies this program and fixtures.py.
    # The kit omits both. Ordinary CLI runs never call this bootstrap.
    entry = runtime / "tests/mac_delivery_smoke.py"
    _require(sys.flags.isolated and sys.flags.dont_write_bytecode and not sys.flags.optimize
             and Path(sys.argv[0]) == entry and Path.cwd() == root.parent
             and Path(__file__) == runtime / "scripts/ai_task/mac_coordinator.py")
    for path in (entry.parent, entry, entry.parent / "fixtures.py", Path(__file__)):
        info = path.lstat()
        _require(stat.S_ISDIR(info.st_mode) if path == entry.parent else
                 stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        _require(info.st_uid == info.st_gid == 0 and not info.st_mode & 0o6022)
        host._without_acl(path)
    _require(os.environ["PATH"] == f"{runtime}/bin:{runtime}/python/bin:/usr/bin:/bin:/usr/sbin:/sbin"
             and os.environ["HOME"] == str(root.parent)
             and {k: v for k, v in os.environ.items() if k.startswith("GIT_")} == {
                 "GIT_EXEC_PATH": str(runtime / "bin"), "GIT_CONFIG_GLOBAL": os.devnull,
                 "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
             })
    project = resolve_project(root, strict_registration=True)
    _require(project.mode == "legacy" and project.common == root / ".git")
    _private(root, directory=True)
    host._without_acl(root)
    _require(not present(root.parent / "attempt"))
    # Reserve once, before the first privilege. Never recover a lost session.
    (root.parent / "coordinator").mkdir(mode=0o700)
    return installation


@dataclass
class _Scope:
    root: Path
    installation: tuple
    deadline: float
    owner: int = field(default_factory=os.getpid)
    thread: int = field(default_factory=threading.get_ident)
    nonce: str = field(default_factory=lambda: secrets.token_hex(32))
    valid: bool = True
    project: Project | None = None
    run: str = ""
    tree: str = ""
    proof: dict = field(default_factory=dict)
    current: _Release | None = None

    profile_owner: profile_scope.ProfileScope | None = None
    profile_nonce: str | None = None
    child_model_calls: int | None = None
    large: bool = False
    outputs_only: bool = False
    publications: list[tuple] = field(default_factory=list)
    managed: _Managed | None = None
    queue: _Queue | None = None
    handles: ExitStack = field(default_factory=ExitStack)
    flat: FlatGeneration | None = None
    prepared: tuple[subprocess.Popen, str] | None = None

    def _prepared_pid(self) -> int:
        child, identity = self.prepared
        pid = child.pid
        git = host._runtime(self.root) / "bin/git"
        _require(child.poll() is None and _process(pid).parent == self.owner
                 and wb._identity(pid) == identity
                 and _native_files(pid) == (_file_id(git.lstat()), _file_id(self.root.lstat()))
                 and child.poll() is None, "unverified archive Git process")
        return pid

    def invalidate(self) -> None:
        self.valid = False

    def _context(self, root: Path) -> None:
        _require(_current.get() is self and self.valid and root == self.root
                 and self.owner == os.getpid() and self.thread == threading.get_ident()
                 and time.monotonic() < self.deadline)

    def check(self, root: Path) -> None:
        try:
            self._context(root)
            if self.profile_owner is not None:
                owner = self.profile_owner
                registration = owner._interval.registration
                _require(owner.check(registration.project_id, registration.admission) == self.profile_nonce)
            if self.prepared is None:
                _require(host._trusted_root(root) == self.installation)
            else:
                pid = self._prepared_pid()
                _require(host._trusted_root(root, prepared=pid) == self.installation
                         and self._prepared_pid() == pid)
        except BaseException:
            self.invalidate()
            raise

    def continuity(self, root: Path) -> str:
        self.check(root)
        return self.nonce

    def remember(self, project: Project, rid: str, groups: dict, run_id: str) -> None:
        """Only finish_isolated calls this, under its final barrier transaction."""
        self._context(project.root)
        _require(not self.outputs_only and not self.proof and project.mode == "v2" and project.epoch == project.generation == 1
                 and run_id and rid and len(groups) == 2 and {g.kind for g in groups} == {"git", "worker"})
        for writer, processes in groups.items():
            _require(writer.epoch == project.epoch and len(processes) == (2 if writer.kind == "git" else 1)
                     and writer.resource_id == (rid if writer.kind == "worker" else None)
                     and all(p["session_id"] == writer.session_id and p["identity"] for p in processes))
        self.proof = {g: canonical_json(rows) for g, rows in groups.items()}
        self.project, self.tree, self.run = project, rid, run_id

    def accepts(self, project: Project, run_id: str) -> bool:
        self.check(project.root)
        return self.project == project and self.run == run_id and bool(self.proof)

    def covers(self, project: Project) -> bool:
        self.check(project.root)
        if self.queue is not None:
            if self.project != project or len(self.queue.entries) != 33:
                return False
            with _queue_check(project):
                return True
        if self.managed is not None:
            if self.project != project or len(self.managed.outputs) != 2:
                return False
            with _managed_check(project, 2):
                return True
        if self.outputs_only:
            return (self.profile_owner is None and self.large and self.project == project and not self.proof and self.flat is not None
                    and 30 <= len(self.publications) <= 33 and not self.run and not self.tree)
        return self.project == project and bool(self.proof)


def active() -> bool:
    return _current.get() is not None


def require(root: Path) -> _Scope:
    scope = _current.get()
    if scope is None:
        raise LifecycleError("private Mac coordinator required")
    scope.check(root)
    return scope


_DATA = b"managed output fixture\n"
_FILES = {"sub/data": hashlib.sha256(_DATA).hexdigest()}
_EFFECTS = ("sub/data", "sub", ".")


@dataclass
class _Managed:
    """Only this installed admission, its external init, two producers and one close."""

    coordinator: object
    remote: object
    inspection: object
    ledger: str
    source: bytes
    commands: list[tuple] = field(default_factory=list)
    outputs: list[tuple] = field(default_factory=list)
    preservation: str | None = None
    effects: int = 0
    released: bytes | None = None


def _installed_output(scope, project, *, queue):
    from ai_task import issuance, profile_cli, profile_queries, profile_volume
    from ai_task import profile_commands as commands

    owner = scope.profile_owner
    _require(owner is not None and owner is profile_scope._current.get() and profile_volume.native_path(scope.root))
    profile_owner.require_endpoint(owner)
    access = commands._current.get()
    _require(type(access) is commands._Access)
    controller, request = access.coordinator, access.request
    _require(type(controller) is commands.Coordinator and controller.owner is owner and owner._operations is controller
             and controller.active is access and controller.scope is scope and controller.initial == project
             and controller.root == scope.root == project.root and controller.checkout is None
             and controller.nonce == scope.profile_nonce == owner._interval.nonce and project.profiled
             and owner._ledger is controller.ledger and controller.ledger._notify == owner._platform.publish
             and owner._platform.interval is owner._interval and owner._platform.retained is None
             and owner._writes is owner._disk is owner._issuance is owner._issued_disk is None
             and controller.binding is owner._interval.registration and owner.admission == 1
             and profile_scope._valid(controller.binding, project.project_id)
             and not scope.proof and not scope.run and not scope.tree and scope.prepared is None
             and getattr(controller, "output_queue", False) is queue)
    controller.check(request)
    plan = controller.output_inspection
    _require(type(plan) is profile_queries.Plan and plan == profile_queries.Plan(scope.root, "OPEN-001", "one", plan.base))
    ledger = controller.ledger
    _require(len(ledger.pins) == 2)
    name = next(iter(ledger.pins))
    init = (profile_cli.queue_commands(project.project_id, plan.base)[0] if queue else
            commands.Command(project.project_id, 1, 1, name.removesuffix(".intent"), 0,
                             profile_cli.output_sequence(plan.base)[0]))
    evidence = ledger.latest(init.operation)
    _require(name == init.operation + ".intent" and request.operation != init.operation
             and json.loads(ledger.pins[name][2])["binding"] == {
                 "request": init.body(), "continuity": scope.profile_nonce, "digest": init.digest().hex()}
             and evidence["binding"] == commands._digest(project.binding)
             and _private(project.database).st_ino == evidence["files"]["lifecycle/journal.sqlite3"][0])
    for relative in ("config.toml", "policies/default.toml", "lifecycle/current.json"):
        path = project.root / ".ai-task" / relative
        info = path.lstat()
        data = issuance._input(path, 4 << 20)
        _require(evidence["files"][relative] == [info.st_ino, info.st_mode, info.st_ctime_ns,
                                                  hashlib.sha256(data).hexdigest()])
    digest = profile_owner.receipt_digest(ledger.directory, ledger.pins)
    return controller, request, plan, digest


def _managed_command(scope, project, revision):
    from ai_task import profile_cli, profile_commands

    controller, request, plan, digest = _installed_output(scope, project, queue=False)
    owner = scope.profile_owner
    _require(not scope.large and not scope.publications and scope.flat is scope.queue is None
             and request.revision == revision and request.argv == (*profile_cli.OUTPUTS, profile_commands._CLOSE)[revision]
             and (controller.pending is True or (revision == 2 and controller.pending is False)))
    managed = scope.managed
    if managed is None:
        _require(revision == 0 and not scope.outputs_only and scope.project is scope.current is None)
        managed = _Managed(controller, owner._platform, plan, digest, _managed_source(scope.root))
        scope.managed, scope.project, scope.outputs_only = managed, project, True
    _require(scope.outputs_only and scope.project == project and managed.coordinator is controller
             and managed.remote is owner._platform and managed.inspection == plan and managed.ledger == digest)
    key = (revision, request.operation, request.project, request.epoch, request.admission, request.digest().hex())
    if len(managed.commands) == revision:
        _require(request.operation not in {item[1] for item in managed.commands})
        managed.commands.append(key)
    _require(len(managed.commands) == revision + 1 and managed.commands[revision] == key)


def _managed_source(root):
    from ai_task import publication

    path = root / "files.json"
    _require(read_local_regular_file(path, 256) == json.dumps(_FILES).encode() and path.lstat().st_nlink == 1)
    with publication._directory(root, root / "source") as fd:
        _require((root / "source/sub/data").lstat().st_size == len(_DATA))
        return canonical_json([publication._id(os.fstat(fd)), publication._tree(fd, _FILES),
                               publication._id(path.lstat()), publication._id((root / "out").lstat())])


def _managed_rows(scope, db, count):
    from ai_task import profile_commands as commands
    from ai_task import publication

    managed = scope.managed
    controller = managed.coordinator
    keys = managed.commands
    access = commands._current.get()
    _require(type(access) is commands._Access and access is controller.active and access.coordinator is controller
             and keys and access.request.digest().hex() == keys[-1][-1])
    rows = db.execute("SELECT * FROM profile_commands ORDER BY revision LIMIT 4").fetchall()
    _require(len(keys) <= 3 and len(rows) == len(controller.confirmed) + int(controller.pending)
             and (len(rows) == len(keys) or (not controller.pending and len(rows) == 2 and len(keys) == 3)))
    for index, row in enumerate(rows):
        _require(tuple(row)[:-1] == keys[index])
        if controller.pending and index == len(keys) - 1:
            _require(row["result"] is None)
        else:
            _require(row["result"] is not None and controller.confirmed.get(row["operation"]) == commands._digest(tuple(row)))

    # Only the literal table names in this comprehension enter SQLite.
    # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
    _require(all(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None
                 for table in ("writer_processes", "plans", "state_runs", "run_pins", "acceptances",
                               "paused_preservations", "close_blocked")))
    resources = [_row(r) for r in db.execute("SELECT * FROM resources ORDER BY generation LIMIT 3")]
    sessions = db.execute("SELECT * FROM writer_sessions LIMIT 3").fetchall()
    heads = db.execute("SELECT * FROM output_heads LIMIT 2").fetchall()
    operations = [_row(r) for r in db.execute("SELECT * FROM operations LIMIT 4")]
    pubs = {op["resource_id"]: op for op in operations if op["action"] == "publish"}
    extra = [op for op in operations if op["action"] != "publish"]
    _require(len(resources) == len(sessions) == len(pubs) == count and len(heads) == min(count, 1)
             and len(extra) <= 1 and len(operations) == count + len(extra))
    barrier = wb._status(db)
    _require(barrier["active"] == 0 and barrier["epoch"] == 1)
    released = bool(count and resources[0]["status"] == "released")
    if extra or barrier["phase"] != "open":
        from ai_task import profile_queries

        _require(count == 2 and len(keys) == 3 and (controller.pending or released)
                 and (released or profile_queries._active.get() == (scope.profile_owner, managed.inspection)))
        _managed_barrier(scope, db, barrier, resources[0], extra, released)
    else:
        _require(not released and barrier["revision"] == 0 and scope.current is None and len(controller.confirmed) < 3
                 and managed.preservation is None and not managed.effects)
    records = []
    for i, resource in enumerate(resources):
        row = resource
        rid = row["resource_id"]
        op = pubs[rid]
        if i == 0 and released:
            row = dict(row, status="live", revision=row["revision"] - 1)
        _require(row["kind"] == "project-output" and row["generation"] == i + 1 and row["producer"] == "builder"
                 and row["path"] == f"out/v{i+1}" and row["attempt"] == "build" and heads[0]["pending"] is None
                 and op["phase"] == "confirmed" and op["preconditions"]["previous"] == (resources[0]["resource_id"] if i else None))
        publication._validate_publication(scope.project, row, op, heads[0], superseded=i + 1 < count)
        writer = next((w for w in sessions if w["resource_id"] == rid), None)
        _require(writer is not None and writer["kind"] == "publish" and writer["epoch"] == 1
                 and writer["phase"] == "closed" and writer["owner"] == wb._identity(scope.owner)
                 and all(type(writer[k]) is str and len(writer[k]) == 32
                         and not set(writer[k]) - set("0123456789abcdef") for k in ("session_id", "group_id"))
                 and writer["channels"] == canonical_json(wb._CHANNELS["publish"]).decode())
        records.append((rid, row, op, tuple(writer)))
    _require(canonical_json(records[:len(managed.outputs)]) == canonical_json(managed.outputs))
    return records, extra, barrier


def _managed_barrier(scope, db, state, first, extra, released):
    rid = first["resource_id"]
    managed = scope.managed
    if extra:
        op = extra[0]
        _require(op["preconditions"] == {"continuity": scope.nonce, "action": "release-generation",
                                         "publication": hashlib.sha256(canonical_json(first["identity"])).hexdigest()}
                 and op["cursor"]["confirmed"] == managed.effects and op["cursor"]["unknown"] == 0
                 and op["cursor"]["checked"] == len(_EFFECTS)
                 and managed.preservation in (None, op["operation_id"]))
    if released:
        _require(extra and state["phase"] == "open" and scope.current is None and managed.effects == len(_EFFECTS)
                 and managed.preservation == op["operation_id"] and op["cursor"]["pending"] is None
                 and managed.released in (None, canonical_json(op)))
        _require(op["phase"] == "confirmed" and op["action"] == "preserve" and op["resource_id"] == rid
                 and op["epoch"] == op["version"] == 1 and op["expected_revision"] == first["revision"] - 1
                 and state["revision"] == 4 + op["revision"] - op["expected_revision"])
        expected = {"operation_id": op["operation_id"], "epoch": 1, "resource_id": rid,
                    "kind": "project-output", "released": True, "owner": "builder",
                    "sha256": first["identity"]["sha256"], "confirmed": 3, "freed": len(_DATA), "unknown": 0}
        _require(canonical_json(op["receipt"]) == canonical_json(expected))
        managed.released = canonical_json(op)
        return
    _require(state["resource_id"] == rid and state["owner"] == wb._identity(scope.owner))
    wb._check_barrier(db, state)
    if scope.current is None:
        _require(not extra and state["phase"] == "held" and state["revision"] == 2
                 and state["operation_id"] is None and managed.preservation is None)
    else:
        _require(scope.current.rid == rid and state["phase"] == "sealed" and extra and op["phase"] == "pending"
                 and managed.effects < len(_EFFECTS) and op["cursor"]["pending"]["name"] == _EFFECTS[managed.effects])
        wb._check_operation(state, op)
        managed.preservation = op["operation_id"]


def _managed_files(project, records, extra):
    from ai_task import generation_pages, issuance, publication

    root = project.root
    _require(issuance.read_issue_config(root).get("default_policy", "default") == "default")
    expected = {Path(row["path"]).name for _, row, _, _ in records}
    if extra and extra[0]["phase"] == "confirmed":
        expected.remove("v1")
    with publication._directory(root, root / "out") as fd, os.scandir(fd) as entries:
        for entry in entries:
            _require(entry.name in expected)
            expected.remove(entry.name)
    _require(not expected)
    _, identity = issuance.read_issue_policy(root, "default", detect_stacks=False)
    for index, (_, row, op, _) in enumerate(records):
        policy = row["policy"]
        _require(policy["name"] == "build" and policy["source"] == "source" and policy["manifest"] == "files.json"
                 and policy["root"] == "out" and policy["producer"] == "builder" and policy["kind"] == row["kind"]
                 and policy["keep"] == 1 and policy["reproducible"] is True and policy["policy"] == "default"
                 and policy["sha256"] == hashlib.sha256(canonical_json(_FILES)).hexdigest()
                 and policy["policy_hash"] == identity[1] and policy["parent"] == publication._id((root / "out").lstat())
                 and policy["companion"] is policy["receipt_field"] is None and policy["protected_evidence"] == [])
        target = root / row["path"]
        if not index and extra and extra[0]["cursor"]["confirmed"]:
            # The first tree is partially or fully gone. Its original receipt,
            # manifest and page file must survive each effect and final replay.
            proof = row["identity"]
            prefix = project.directory / op["operation_id"]
            manifest = prefix.with_suffix(".manifest.json")
            raw = read_local_regular_file(manifest, 4096, expected=_private(manifest))
            _require(hashlib.sha256(raw).hexdigest() == proof["sha256"]
                     and publication._retained_files(raw, policy["sha256"]) == _FILES)
            pages, info = generation_pages.pages(json.loads(raw), proof["directory"])
            path = manifest.with_suffix(".pages")
            receipt = prefix.with_suffix(".receipt.json")
            _require(generation_pages.evidence(project.directory, manifest.name, info) == proof["pages"]
                     and read_local_regular_file(path, len(pages), expected=_private(path)) == pages
                     and read_local_regular_file(receipt, 4096, expected=_private(receipt)) == canonical_json(proof))
            if extra[0]["phase"] == "confirmed":
                path = project.directory / (extra[0]["operation_id"] + ".release.json")
                _require(not present(target) and read_local_regular_file(path, 4096, expected=_private(path))
                         == canonical_json(extra[0]["receipt"]))
        else:
            _require((target / "sub/data").lstat().st_size == len(_DATA)
                     and canonical_json(publication._readback(project, target, _FILES, row, op))
                     == canonical_json(row["identity"]))


@contextmanager
def _managed_check(project, revision):
    scope = require(project.root)
    try:
        _managed_command(scope, project, revision)
        yield scope
        scope.check(project.root)
    except (OSError, KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
        scope.invalidate()
        raise LifecycleError("unverified managed publication, retain data") from exc
    except BaseException:
        scope.invalidate()
        raise


def _managed_snapshot(scope, count):
    store = Journal(scope.root, indexed=True)
    _require(store.project == scope.project and scope.managed.source == _managed_source(scope.root))
    with store._transaction(write=False, deadline=scope.deadline) as db:
        records, extra, barrier = _managed_rows(scope, db, count)
    # No tree traversal or policy reads under a journal transaction.
    _managed_files(scope.project, records, extra)
    with store._transaction(write=False, deadline=scope.deadline) as db:
        _require(canonical_json(_managed_rows(scope, db, count)) == canonical_json((records, extra, barrier)))
    return records


def start_managed_outputs(project: Project) -> None:
    """Bind the first active publication intent to one new installed interval."""
    _require(require(project.root).managed is None)
    with _managed_check(project, 0) as scope:
        _require(scope.project == project and not scope.managed.outputs and scope.current is None
                 and host._installation(project) == scope.installation)
        host._fresh(Journal(scope.root), scope.deadline)
        _managed_snapshot(scope, 0)


def remember_managed_output(project: Project, rid: str) -> None:
    scope = require(project.root)
    _require(scope.managed is not None and len(scope.managed.outputs) < 2 and scope.current is None)
    revision = len(scope.managed.outputs)
    with _managed_check(project, revision):
        records = _managed_snapshot(scope, revision + 1)
        _require(records[-1][0] == rid)
        scope.managed.outputs.append(records[-1])


def verify_managed_outputs(project: Project) -> None:
    """Recheck the close before intent, during removal and on read-only replay."""
    scope = require(project.root)
    _require(scope.managed is not None and len(scope.managed.outputs) == 2)
    with _managed_check(project, 2):
        _managed_snapshot(scope, 2)


@dataclass
class _Queue:
    """One protected owner, fixed commands and a receipt for every completed turn."""

    controller: object
    remote: object
    plan: object
    ledger: str
    requests: tuple
    sources: dict
    entries: dict = field(default_factory=dict)
    heads: list = field(default_factory=list)
    checkpoints: dict = field(default_factory=dict)
    released: set = field(default_factory=set)
    revision: int = 0
    turn: int = -1


def _version(path):
    from ai_task.generation_pages import version

    charge_metadata(128)
    info = path.lstat()
    return (*version(info), info.st_mode, info.st_nlink)


def _source_pin(root, name, files, *, full):
    """The protected tree is never eligible. Its full contents are read at the boundaries."""
    from ai_task import publication

    path = root / name
    with publication._directory(root, path) as fd:
        pin = [_version(path)]
        if full:
            pin.append(hashlib.sha256(canonical_json(publication._tree(fd, files))).hexdigest())
        elif name == "source-1":
            pin.append(_version(path / "item-000001"))
        else:
            if name == "source":
                pin.append(_version(path / "sub"))
            pin.extend(_version(path / item) for item in sorted(files))
        return pin


def _queue_inputs(scope, requests):
    from ai_task import publication

    result = {}
    root = scope.root
    for request in requests[:3]:
        args = request.parse_args()
        path = root / args.manifest
        stamp = _version(path)
        files = publication._manifest(root, args)
        if args.source == "source-1":
            _require(2 <= len(files) <= 100001 and "item-000001" in files)
        elif args.source == "source-2":
            _require(set(files) == {f"item-{i:06}" for i in range(513)})
        else:
            _require(files.keys() == {"sub/data"} and (root / "source/sub/data").lstat().st_size <= 65536)
        full = _source_pin(root, args.source, files, full=True)
        quick = _source_pin(root, args.source, files, full=False)
        _require(stamp == _version(path) and full[0] == quick[0])
        result[args.source] = (path, stamp, files, full, quick)
        wb._check_time(scope.deadline)
    return result


@contextmanager
def _queue_check(project, *, publication=None, start=False):
    from ai_task import profile_cli

    scope = require(project.root)
    try:
        controller, request, plan, digest = _installed_output(scope, project, queue=True)
        _require(scope.managed is None and type(controller.pending) is bool)
        if start:
            _require(scope.queue is scope.current is scope.flat is scope.project is None and not scope.large
                     and not scope.outputs_only and not scope.publications and controller.pending)
            requests = profile_cli.queue_commands(project.project_id, plan.base)[1:-2]
            _require(request == requests[0] and host._installation(project) == scope.installation)
            host._fresh(Journal(scope.root), scope.deadline)
            scope.queue = _Queue(controller, scope.profile_owner._platform, plan, digest, requests,
                                 _queue_inputs(scope, requests))
            scope.outputs_only = scope.large = True
            scope.project = project
        queue = scope.queue
        _require(queue is not None and controller is queue.controller and plan == queue.plan and digest == queue.ledger
                 and queue.remote is scope.profile_owner._platform and scope.outputs_only and scope.large
                 and project == scope.project and request.revision < len(queue.requests)
                 and request == queue.requests[request.revision] and len(scope.publications) == len(queue.entries))
        if publication is not None:
            _require(controller.pending and request.revision == publication == len(queue.entries) < 33
                     and scope.current is None)
        else:
            _require(request.revision >= 33 and len(queue.entries) == 33 and scope.flat is not None)
        yield scope
        scope.check(scope.root)
    except (OSError, KeyError, ValueError, TypeError, IndexError, AttributeError) as exc:
        scope.invalidate()
        raise LifecycleError("unverified installed output queue, retain data") from exc
    except BaseException:
        scope.invalidate()
        raise


def _queue_history(scope, db):
    from ai_task import profile_commands as commands

    queue = scope.queue
    owner = queue.controller
    access = commands._current.get()
    _require(type(access) is commands._Access and access is owner.active and access.coordinator is owner)
    request = access.request
    count = len(owner.confirmed)
    _require(request == queue.requests[request.revision] and (count == request.revision or
             (not owner.pending and count == request.revision + 1 and request.revision >= 33)))
    rows = db.execute("SELECT * FROM profile_commands ORDER BY revision LIMIT 85").fetchall()
    _require(len(rows) == count + int(owner.pending) <= len(queue.requests))
    for i, row in enumerate(rows):
        command = queue.requests[i]
        _require(tuple(row)[:-1] == (i, command.operation, command.project, 1, 1, command.digest().hex()))
        if i == count:
            _require(row["result"] is None)
        else:
            _require(row["result"] is not None and owner.confirmed.get(command.operation) == commands._digest(tuple(row)))
    return request


def _queue_rows(scope, db, *, adding=None, ending=False):
    """Never infer a completed step from a later DB snapshot after losing the owner."""
    from ai_task import profile_queries, v2_inventory

    queue = scope.queue
    count = len(queue.entries) + int(adding is not None)
    request = _queue_history(scope, db)
    writers = _closed_outputs(scope, db, count)
    _require(writers[:len(scope.publications)] == scope.publications and all(
        # The tuple below fixes the four SQLite table names.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None
        for table in ("state_runs", "run_pins", "acceptances", "close_blocked")
    ) and not db.execute("SELECT 1 FROM generation_queue WHERE blocked IS NOT NULL").fetchone())
    v2_inventory.validate_queue(db)
    heads = list(map(tuple, db.execute("SELECT * FROM output_heads ORDER BY name LIMIT 3")))
    rows = db.execute("SELECT * FROM resources ORDER BY producer,generation LIMIT 34").fetchall()
    operations = db.execute("SELECT * FROM operations LIMIT 64").fetchall()
    published = {op["resource_id"]: op for op in operations if op["action"] == "publish"}
    preserves = {op["resource_id"]: op for op in operations if op["action"] == "preserve"}
    _require(len(published) == count and len(operations) == count + len(preserves) < 64)
    for row in rows:
        rid = row["resource_id"]
        if rid == adding:
            continue
        pinned, publish, _ = queue.entries[rid]
        if rid in queue.released:
            pinned = dict(pinned, status="released", revision=pinned["revision"] + 1, ready=0)
        _require(dict(row) == pinned and tuple(published[rid]) == publish, "changed publication")
    if adding is not None:
        _require(adding not in queue.entries and writers[-1][0] == rows[-1]["resource_id"] == adding
                 and len(heads) == (1 if count <= 28 else 2) and heads[-1][-2:] == (adding, None)
                 and heads[:-1] == queue.heads[:len(heads)-1])
    else:
        _require(heads == queue.heads)
    state = wb._status(db)
    _require(state["active"] == 0 and state["epoch"] == 1)
    target = state["resource_id"]
    sealed = state["phase"] == "sealed"
    if target is None:
        _require(state["phase"] == "open" and state["revision"] == queue.revision and scope.current is None)
    else:
        _require(count == 33 and request.revision >= 33 and queue.controller.pending and state["owner"] == wb._identity(scope.owner)
                 and profile_queries._active.get() == (scope.profile_owner, queue.plan)
                 and target in queue.entries and target not in queue.released and target not in
                 (writers[0][0], writers[27][0], writers[32][0]), "protected queue member")
        wb._check_barrier(db, state)
        if sealed:
            _require(scope.current is not None and scope.current.rid == target and target in preserves
                     and request.revision == queue.turn)
        else:
            _require(state["phase"] == "held" and state["revision"] == queue.revision + 2 and scope.current is None
                     and request.revision > queue.turn and (state["operation_id"] is None) == (target not in preserves))
            if target in preserves:
                wb._check_operation(state, _row(preserves[target]))
    _require(preserves.keys() == queue.checkpoints.keys() | ({target} if sealed else set()))
    paused = []
    for rid, op in preserves.items():
        if sealed and rid == target:
            continue
        _require(dict(op) == queue.checkpoints[rid])
        if rid not in queue.released and rid != target:
            paused.append((op["operation_id"], hashlib.sha256(canonical_json(_row(op))).hexdigest(), wb._identity(scope.owner)))
    _require(sorted(paused) == list(map(tuple, db.execute("SELECT * FROM paused_preservations ORDER BY operation_id LIMIT 31"))))
    if sealed:
        _queue_progress(scope, state, preserves[target], ending=ending)
    if adding is not None:
        return writers[-1], dict(rows[-1]), tuple(published[adding]), heads


def _queue_progress(scope, state, raw, *, ending):
    queue = scope.queue
    lease = scope.current
    rid = lease.rid
    op = _row(raw)
    wb._check_operation(state, op)
    row = queue.entries[rid][0]
    proof = json.loads(row["identity"])
    cursor = op["cursor"]
    prior = queue.checkpoints.get(rid)
    initial = json.loads(prior["cursor"]) if prior else {"confirmed": 0, "checked": 0}
    _require(op["version"] == 1 and (not prior or op["operation_id"] == prior["operation_id"])
             and op["preconditions"] == {"continuity": scope.nonce, "action": "release-generation",
                                         "publication": hashlib.sha256(canonical_json(proof)).hexdigest()}
             and cursor["unknown"] == 0 and cursor["confirmed"] == initial["confirmed"] + lease.effects
             and initial["checked"] <= cursor["checked"] <= min(initial["checked"] + 256, proof["pages"]["records"]))
    if not ending:
        _require(op["phase"] == "pending" and cursor["pending"]["name"] == lease.removing
                 and cursor["checked"] == proof["pages"]["records"])
        return
    _require(cursor["pending"] is None and (cursor["checked"] > initial["checked"] or lease.effects > 0))
    if op["phase"] == "confirmed":
        receipt = {"operation_id": op["operation_id"], "epoch": 1, "resource_id": rid,
                   "kind": "project-output", "released": True, "owner": row["producer"],
                   "sha256": proof["sha256"], "confirmed": proof["pages"]["records"],
                   "freed": cursor["freed"], "unknown": 0}
        _require(op["receipt"] == receipt and cursor["confirmed"] == receipt["confirmed"])
        queue.released.add(rid)
    else:
        _require(op["phase"] == "pending" and row["path"] == "out/v2" and cursor["confirmed"] < 514)
    queue.checkpoints[rid] = dict(raw)
    queue.revision = state["revision"] + 1


def _queue_versions(project, row):
    proof = json.loads(row["identity"])
    prefix = project.directory / proof["operation_id"]
    links = [prefix.with_suffix(suffix) for suffix in (".manifest.json", ".manifest.pages", ".receipt.json")]
    path = project.root / row["path"]
    if row["path"] == "out/v1":
        return links, [path, path / "item-000001"]
    if row["path"] == "out/v2":
        return links, []
    return links, [path, path / "sub", path / "sub/data"]


def _queue_files(scope, *, full=False):
    from ai_task import publication

    project, queue = scope.project, scope.queue
    for name, (path, stamp, files, digest, quick) in queue.sources.items():
        _require(stamp == _version(path) and quick == _source_pin(scope.root, name, files, full=False),
                 "output source changed")
        if full:
            _require(_source_pin(scope.root, name, files, full=True) == digest, "output source bytes changed")
    if len(queue.entries) >= 2:
        _require(scope.flat is not None)
        scope.flat.snapshot()
    expected = {"out": set(), "feed": set()}
    for rid, (row, _, versions) in queue.entries.items():
        wb._check_time(scope.deadline)
        links, targets = _queue_versions(project, row)
        _require(tuple(map(_version, links)) == versions[0], "publication receipt changed")
        path = project.root / row["path"]
        if rid in queue.released:
            op = queue.checkpoints[rid]
            receipt = project.directory / (op["operation_id"] + ".release.json")
            _require(not present(path) and read_local_regular_file(receipt, 4096, expected=_private(receipt))
                     == op["receipt"].encode(), "changed retired output")
            continue
        expected[path.parent.name].add(path.name)
        if scope.current is None or scope.current.rid != rid or not scope.current.effects:
            _require(tuple(map(_version, targets)) == versions[1], "publication target changed")
        if full and row["path"] == "out/v1":
            with publication._directory(project.root, path) as fd:
                tree = publication._tree(fd, queue.sources["source-1"][2])
                _require(hashlib.sha256(canonical_json(tree)).hexdigest() == json.loads(row["identity"])["sha256"])
    for directory, names in expected.items():
        with publication._directory(scope.root, scope.root / directory) as fd, os.scandir(fd) as entries:
            for entry in entries:
                _require(entry.name in names, "foreign queue member")
                names.remove(entry.name)
        _require(not names, "missing queue member")


def _queue_snapshot(scope, *, full=False, ending=False):
    store = Journal(scope.root, indexed=True)
    _require(store.project == scope.project)
    _queue_files(scope, full=full)
    with store._transaction(write=False, deadline=scope.deadline) as db:
        _queue_rows(scope, db, ending=ending)


def start_output_queue(project: Project) -> None:
    with _queue_check(project, publication=0, start=True) as scope:
        _queue_snapshot(scope)


def remember_queue_output(project: Project, rid: str) -> None:
    from ai_task import generation_guard, publication

    scope = require(project.root)
    _require(scope.queue is not None)
    queue = scope.queue
    index = len(queue.entries)
    with _queue_check(project, publication=index):
        store = Journal(scope.root, indexed=True)
        _require(store.project == project)
        with store._transaction(write=False, deadline=scope.deadline) as db:
            writer, raw, published, heads = _queue_rows(scope, db, adding=rid)
        row = _row(raw)
        policy = row["policy"]
        args = queue.requests[index].parse_args()
        path, _, files, _, _ = queue.sources[args.source]
        proof = row["identity"]
        head = store.output_head(args.name)
        op = generation_guard._published(store, row, head, superseded=False)
        previous = scope.publications[-1][0] if index not in (0, 28) else None
        _require(op["preconditions"]["previous"] == previous and policy["source"] == args.source
                 and policy["manifest"] == path.name and policy["name"] == args.name
                 and policy["sha256"] == hashlib.sha256(canonical_json(files)).hexdigest()
                 and policy["protected_evidence"] == (["item-000001"] if not index else [])
                 and policy["policy"] == "default" and policy["reproducible"] is True and policy["keep"] == 1
                 and policy["receipt_field"] is policy["companion"] is None)
        target = project.root / row["path"]
        _require(canonical_json(publication._readback(project, target, files, row, op)) == canonical_json(proof))
        links, targets = _queue_versions(project, raw)
        versions = tuple(map(_version, links)), tuple(map(_version, targets))
        if index == 1:
            scope.flat = FlatGeneration(scope.handles, scope.root, target, lambda: wb._check_time(scope.deadline),
                                        expected=files)
        queue.entries[rid] = raw, published, versions
        queue.heads = heads
        scope.publications.append(writer)
        _queue_snapshot(scope)


def verify_output_queue(project: Project) -> None:
    """Check all immutable receipts and all pauses before each sweep and replay."""
    from ai_task import profile_cli

    with _queue_check(project) as scope:
        request = scope.queue.controller.active.request
        final = request.argv == profile_cli.QUEUE_CLOSE
        if final:
            _require(len(scope.queue.released) == 30, "incomplete output queue")
        _queue_snapshot(scope, full=final and current_budget() is None and not scope.queue.controller.pending)


def start_outputs(root: Path) -> None:
    """Start before the first built-in publication. No worker may ever enter this session."""
    scope = require(root)
    _require(scope.outputs_only and scope.profile_owner is None and scope.managed is None
             and scope.project is None and not scope.proof and not scope.publications)
    store = Journal(root)
    _require(host._installation(store.project) == scope.installation)
    host._fresh(store, scope.deadline)
    scope.check(root)
    scope.project = store.project


def _closed_outputs(scope, db, count):
    _require(not db.execute("SELECT 1 FROM writer_processes LIMIT 1").fetchone()
             and not db.execute("SELECT 1 FROM plans LIMIT 1").fetchone()
             and len(db.execute("SELECT 1 FROM resources LIMIT 34").fetchall()) == count
             and len(db.execute("SELECT 1 FROM writer_sessions LIMIT 34").fetchall()) == count)
    rows = db.execute("""SELECT r.resource_id, w.session_id, w.group_id, r.path, r.generation,
                         w.owner, w.channels, r.producer FROM writer_sessions w JOIN resources r USING(resource_id)
                         WHERE w.kind='publish' AND w.phase='closed' AND r.kind='project-output'
                         AND w.epoch=r.epoch AND r.epoch=1 AND r.attempt='build'
                         ORDER BY r.producer, r.generation LIMIT 34""").fetchall()
    owner = wb._identity(scope.owner)
    channels = canonical_json(wb._CHANNELS["publish"]).decode()
    _require(len(rows) == count)
    for i, row in enumerate(rows, 1):
        item = ((f"out/v{i}", i, owner, channels, "builder") if i <= 28 else
                (f"feed/v{i-28}", i-28, owner, channels, "stream"))
        _require(tuple(row)[3:] == item)
    return [tuple(row)[:3] for row in rows]


def remember_output(root: Path, rid: str) -> None:
    scope = require(root)
    _require(scope.outputs_only and scope.profile_owner is None and scope.managed is None
             and scope.project is not None and not scope.proof and scope.current is None)
    store = Journal(root)
    _require(store.project == scope.project and len(scope.publications) < 33)
    with store._transaction(write=False, deadline=scope.deadline) as db:
        rows = _closed_outputs(scope, db, len(scope.publications) + 1)
        _require(rows[:-1] == scope.publications and rows[-1][0] == rid)
    scope.publications.append(rows[-1])


def watch_publication(root: Path) -> dict:
    """Prepare the fixed large trial at publication time, outside any close pass."""
    scope = require(root)
    _require(scope.large and scope.flat is None and scope.current is None
             and current_budget() is None
             and (len(scope.publications) == 2 if scope.outputs_only else bool(scope.proof)))
    scope.flat = FlatGeneration(scope.handles, root, root / "out/v2",
                                lambda: wb._check_time(scope.deadline))
    scope.check(root)
    return {"files": len(scope.flat.files), "bytes": scope.flat.bytes_read}


@contextmanager
def session(root: Path, *, deadline: float, large: bool = False) -> Iterator[_Scope]:
    _require(profile_scope._current.get() is None, "legacy entry inside profile")
    _require(not active() and math.isfinite(deadline) and time.monotonic() < deadline)
    try:
        scope = _Scope(root, _bootstrap(root), deadline, large=large)
        _require(type(large) is bool and (not large or sys.argv[1:] in (["large"], ["outputs"])))
        scope.outputs_only = large and sys.argv[1:] == ["outputs"]
    except (OSError, KeyError, ValueError, TypeError) as exc:
        raise LifecycleError("private installation unavailable") from exc
    with _activate(scope) as current:
        yield current


@contextmanager
def profile_session(root: Path, project_id: str, *, register: bool, deadline: float) -> Iterator[profile_scope.ProfileScope]:
    """Only the verified installation can attach. No legacy bootstrap or CLI fallback."""
    _require(not active() and profile_scope._current.get() is None)
    with (profile_scope.open_profile(project_id, register=register, deadline=deadline) as owner,
          _activate_profile(root, project_id, owner, deadline)):
        yield owner


@contextmanager
def _installed_profile_session(root: Path, project_id: str, *, endpoint: profile_owner.Endpoint,
                               register: bool, deadline: float) -> Iterator[profile_scope.ProfileScope]:
    """Private entry from the confined launcher. It must authenticate both peers."""
    _require(not active() and profile_scope._current.get() is None)
    with (profile_owner.coordinator(project_id, endpoint=endpoint, register=register, deadline=deadline) as owner,
          _activate_profile(root, project_id, owner, deadline)):
        yield owner


@contextmanager
def _activate_profile(root: Path, project_id: str, owner: profile_scope.ProfileScope, deadline: float) -> Iterator[None]:
    from ai_task.profile_commands import roots

    binding = owner._interval.registration
    nonce = owner.check(project_id, binding.admission)
    _require(roots(root) == (binding.root, binding.common_git), "wrong registered profile root")
    installation = host._trusted_root(root)
    scope = _Scope(root, installation, deadline, profile_nonce=nonce, profile_owner=owner)
    with _activate(scope):
        yield


@contextmanager
def _activate(scope: _Scope) -> Iterator[_Scope]:
    root = scope.root
    token = _current.set(scope)
    try:
        scope.check(root)
        yield scope
        scope.check(root)
    finally:
        scope.invalidate()
        _current.reset(token)
        scope.handles.close()


@contextmanager
def prepared_refs(root: Path, child: subprocess.Popen) -> Iterator[None]:
    """Only during the check between Git's prepare response and our commit request."""
    scope = _current.get()
    if scope is None:
        yield
        return
    _require(scope.prepared is None and scope.current is not None and scope.current.rid == scope.tree
             and child.args == [host._runtime(root) / "bin/git", "-c", "core.fsync=reference",
                                "update-ref", "--stdin"])
    scope.prepared = (child, wb._identity(child.pid))
    try:
        scope.check(root)
        yield
        scope.check(root)
    finally:
        scope.prepared = None


def _writers(scope, db):
    if scope.queue is not None:
        _require(len(scope.queue.entries) == 33 and scope.queue.controller.pending)
        _queue_rows(scope, db)
        return set()
    if scope.managed is not None:
        _require(len(scope.managed.outputs) == 2 and len(scope.managed.commands) == 3)
        _managed_rows(scope, db, 2)
        return set()
    if scope.outputs_only:
        _require(scope.profile_owner is None and not scope.proof and 30 <= len(scope.publications) <= 33
                 and _closed_outputs(scope, db, len(scope.publications)) == scope.publications)
        return set()
    limit = 30 if scope.large else 4
    sessions = db.execute("SELECT session_id, kind, phase FROM writer_sessions LIMIT ?", (limit + 1,)).fetchall()
    if scope.large:
        _require(len(sessions) == limit, "expected all 28 publications")
        published = db.execute("""SELECT r.resource_id, r.path, r.generation, w.owner, w.channels
                               FROM writer_sessions w JOIN resources r USING(resource_id)
                               WHERE w.kind='publish' AND w.phase='closed' AND r.kind='project-output'
                               AND w.epoch=r.epoch AND r.epoch=1 ORDER BY r.generation LIMIT 29""").fetchall()
        parent = wb._identity(scope.owner)
        _require(len(published) == 28 and all(
            path == f"out/v{i}" and generation == i and owner == parent
            and channels == canonical_json(wb._CHANNELS["publish"]).decode()
            for i, (_, path, generation, owner, channels) in enumerate(published, 1)
        ), "unexpected publication history")
    external = {sid for sid, kind, phase in sessions if kind != "publish" or phase != "closed"}
    _require(len(sessions) <= limit and external == {writer.session_id for writer in scope.proof},
             "unexpected writer session")
    _require(len(scope.proof) == 2 and len(db.execute("SELECT 1 FROM writer_processes LIMIT 4").fetchall()) == 3,
             "missing or unexpected writer processes")
    expected = set()
    for writer, proof in scope.proof.items():
        phase = wb._session(db, writer)["phase"]
        children = db.execute("SELECT * FROM writer_processes WHERE session_id=? LIMIT 4", (writer.session_id,))
        _require(phase in ("unknown", "stopped") and canonical_json(list(map(dict, children))) == proof,
                 "writer evidence changed")
        if phase == "unknown":
            expected.add(writer)
    return expected


def _verify_stopped(scope, project, deadline):
    if scope.queue is not None:
        verify_output_queue(project)
        wb._check_time(deadline)
        return
    if scope.managed is not None:
        verify_managed_outputs(project)
        wb._check_time(deadline)
        return
    store = Journal(project.root, indexed=True)
    _require(store.project == project)
    with store._transaction(write=False, deadline=deadline) as db:
        _require(not _writers(scope, db), "unconfirmed writers")


@contextmanager
def migration_access(root: Path, deadline: float) -> Iterator[_Scope]:
    scope = require(root)
    _require(not scope.outputs_only and not scope.proof and scope.current is None and time.monotonic() < deadline)
    yield scope
    scope.check(root)


@contextmanager
def inventory(project: Project, deadline: float) -> Iterator[_Scope]:
    scope = require(project.root)
    _require(scope.covers(project) and scope.current is None and time.monotonic() < deadline)
    _verify_stopped(scope, project, deadline)
    yield scope
    _verify_stopped(scope, project, deadline)
    scope.check(project.root)
    wb._check_time(deadline)


@dataclass
class _Release:
    scope: _Scope
    rid: str
    output: Path | None
    deadline: float
    expected: set
    seen: set = field(default_factory=set)
    effects: int = 0
    removing: str | None = None

    def _live(self):
        self.scope.check(self.scope.root)
        wb._check_time(self.deadline)
        _require(self.scope.current is self)

    def revoked(self, writer, processes):
        self._live()
        if (writer not in self.expected or writer in self.seen
                or self.scope.proof.get(writer) != canonical_json(processes)):
            return False
        self.seen.add(writer)
        return True

    def permanently_stopped(self, writer, processes):
        return (self.exclusive() and writer in self.seen
                and self.scope.proof.get(writer) == canonical_json(processes))

    def coordinator_absent(self, owner):
        return False

    def exclusive(self):
        self._live()
        return self.expected == self.seen

    def authorizes_release(self, rid):
        return self.exclusive() and rid == self.rid

    def continuity(self):
        _require(self.exclusive())
        return self.scope.nonce

    def admit_removal(self, rid, record):
        _require(self.authorizes_release(rid) and self.output is not None)
        if self.scope.queue is not None:
            _require(self.effects < 32)
            self.removing = record["name"]
            _verify_stopped(self.scope, self.scope.project, self.deadline)
            self.effects += 1
        if self.scope.managed is not None:
            managed = self.scope.managed
            _require(self.output == self.scope.root / "out/v1" and managed.outputs[0][0] == rid
                     and managed.effects < len(_EFFECTS) and _EFFECTS[managed.effects] == record["name"])
            _verify_stopped(self.scope, self.scope.project, self.deadline)
            managed.effects += 1
        if self.scope.large and self.output == self.scope.root / "out/v2":
            _require(self.scope.flat is not None)
            self.scope.flat.admit(record["name"], record["identity"])

    def generation_snapshot(self, rid):
        """Bounded to the small publication admitted by the fixed acceptance program."""
        _require(self.authorizes_release(rid) and self.output is not None)
        path = self.output
        if self.scope.large and path == self.scope.root / "out/v2":
            _require(self.scope.flat is not None and self.scope.flat.path == path)
            return self.scope.flat.snapshot()
        if not present(path):
            return "absent"
        digest = hashlib.sha256()
        for relative, allowed in (("", {"sub"}), ("sub", {"data"}), ("sub/data", None)):
            candidate = path / relative
            if not present(candidate):
                break
            info = candidate.lstat()
            charge_metadata(128)
            digest.update(canonical_json([relative, info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns]))
            if allowed is not None:
                _require(stat.S_ISDIR(info.st_mode))
                with os.scandir(candidate) as entries:
                    for entry in entries:
                        _require(entry.name in allowed)
            else:
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                digest.update(read_local_regular_file(candidate, 65536, expected=info))
        return digest.hexdigest()


@contextmanager
def release(project: Project, barrier: dict, deadline: float) -> Iterator[_Release]:
    scope = require(project.root)
    _require(scope.covers(project) and barrier["phase"] == "held"
             and barrier["revision"] >= (2 if scope.outputs_only else 3)
             and barrier["owner"] == wb._identity(os.getpid()))
    rid = barrier["resource_id"]
    if scope.queue is not None:
        _require(scope.current is None and scope.queue.controller.pending)
        _verify_stopped(scope, project, deadline)
    if scope.managed is not None:
        _require(barrier["revision"] == 2 and barrier["active"] == 0
                 and rid == scope.managed.outputs[0][0] and scope.current is None)
        _verify_stopped(scope, project, deadline)
    store = Journal(project.root, indexed=True)
    _require(store.project == project)
    with store._transaction(write=False, deadline=deadline) as db:
        wb._check_barrier(db, barrier)
        row = db.execute("SELECT kind, path, generation, producer FROM resources WHERE resource_id=?", (rid,)).fetchone()
        if row["kind"] == "worktree":
            _require(not scope.outputs_only and rid == scope.tree and row["producer"] == scope.run)
            output = None
        elif scope.outputs_only and row["producer"] == "stream":
            number = row["generation"]
            _require(row["kind"] == "project-output" and row["path"] == f"feed/v{number}"
                     and 1 <= number < len(scope.publications) - 28)
            output = project.root / row["path"]
        else:
            number = row["generation"]
            _require(row["kind"] == "project-output" and row["path"] == f"out/v{number}"
                     and (2 <= number <= 27 if scope.large else number == 1))
            output = project.root / row["path"]
        expected = _writers(scope, db)
        _require(len(expected) == barrier["active"] and len(expected) in (0, 2))
    lease = _Release(scope, rid, output, deadline, expected)
    if scope.queue is not None:
        scope.queue.turn = scope.queue.controller.active.request.revision
    # A new acquisition supersedes the last handoff. Its old lease must
    # survive context exit only through Preservation._reopen_after_exit.
    scope.current = lease
    try:
        yield lease
        _require(lease.exclusive())
        if scope.queue is not None:
            with _queue_check(project), store._transaction(write=False, deadline=deadline) as db:
                _queue_rows(scope, db, ending=True)
    except BaseException:
        scope.invalidate()
        raise


def finish_handoff(lease: wb.Isolation) -> None:
    scope = _current.get()
    if scope is not None and scope.current is lease:
        scope.current = None
