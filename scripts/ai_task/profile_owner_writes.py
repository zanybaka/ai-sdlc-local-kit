"""Only the installed owner chooses the launches, observations and private
ledger. A coordinator cannot supply paths or the expected effects. A launcher
receipt never substitutes for the independent read or full revocation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import socket
import sqlite3
import stat
import sys
import time
from collections.abc import Callable
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from ai_task import profile_channel as ch
from ai_task import profile_launch, profile_registry
from ai_task import profile_owner as owner
from ai_task import profile_queries as queries
from ai_task import profile_scope as ps
from ai_task import profile_writers as writers
from ai_task import project_mode as mode
from ai_task import resource_journal as journal
from ai_task import writer_barrier as wb
from ai_task.claude_attempt import _native_files, _process
from ai_task.local_storage import (
    _apfs_volume,
    _local_entry,
    decode_evidence,
    linked_worktree_registration,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.profile_children import Unconfirmed
from ai_task.profile_commands import roots
from ai_task.profile_receipts import Ledger, _record
from ai_task.profile_scope import _require
from ai_task.project_mode import LifecycleError

if TYPE_CHECKING:
    from ai_task.profile_recovery import HeldCheckpoint

_PHASES = ("ref", "registration", "index", "checkout")


@dataclass(frozen=True)
class Pump:
    """Keep the original owner's observation channel live during one Git decision."""

    peer: socket.socket
    deadline: float
    receive: Callable[[GitWrites, float], None]
    guard: Callable[[], None]


def _project(root, binding):
    _require(roots(root) == (binding.root, binding.common_git), "changed issuance roots")
    marker = mode._binding(mode.Project(root, root / ".git"), binding.project_id, 1, 1, profiled=True)
    project = mode.Project(root, root / ".git", "v2", binding.project_id, 1, 1, marker, True, True)
    for path in (project.directory / "current.json", project.guard):
        _require(path.resolve(strict=True) == path and read_local_regular_file(
            path, 16384, expected=mode._private(path)) == marker.encode(), "wrong issuance marker")
    _require(project.database.resolve(strict=True) == project.database
             and not any(mode.present(Path(str(project.database) + suffix))
                         for suffix in ("-journal", "-wal", "-shm")), "uncertain issuance journal")
    return project


def issuance_pin(scope, command, plan, operation, deadline, *, fresh=False) -> bytes:
    """Read the actual pending checkout and its enclosing client intent in one snapshot."""
    scope._owner()
    binding = scope._interval.registration
    root = plan.root
    _require(bool(ch._identifier(operation))
             and ps._matches(plan.interval, scope._interval)
             and command.project == binding.project_id and command.admission == binding.admission
             and command.epoch == 1 and command.argv == ("run", plan.task, "--isolated", "--run-id", plan.run),
             "unexpected issuance binding")
    try:
        project = _project(root, binding)
        trace = project.directory / operation
        for path in (trace, plan.tree):
            _require(path.resolve(strict=True) == path, "aliased issuance directory")
            mode._private(path, directory=True)
            if fresh:
                _require(not any(path.iterdir()), "unexpected initial issuance files")
        with closing(journal._connect(project.database, min(1.0, ch._remaining(deadline)), write=False)) as db:
            journal._prepare(db)
            db.execute("BEGIN")
            journal._validate_journal(db, project)
            journal._require_open(db)
            sessions = db.execute("SELECT * FROM writer_sessions LIMIT 2").fetchall()
            _require(len(sessions) == 1 and not db.execute("SELECT 1 FROM writer_processes LIMIT 1").fetchone(),
                     "unexpected initial writer set")
            git = dict(sessions[0])
            _require(git["kind"] == "git" and git["phase"] == "open" and git["resource_id"] is None
                     and ch._identifier(git["session_id"]) and ch._identifier(git["group_id"])
                     and git["epoch"] == project.epoch and git["channels"] == journal.canonical_json(
                         wb._CHANNELS["git"]).decode(), "unexpected Git writer")
            active = (command.revision, command.operation, command.project, command.epoch, command.admission,
                      command.digest().hex(), None)
            rows = db.execute("SELECT * FROM profile_commands WHERE result IS NULL LIMIT 2")
            _require([tuple(r) for r in rows] == [active], "wrong pending client operation")
            op = journal._row(db.execute("SELECT * FROM operations WHERE operation_id=?", (operation,)).fetchone())
            row = journal._row(db.execute("SELECT * FROM resources WHERE resource_id=?",
                                          (op["resource_id"],)).fetchone())
            expected = (plan.run, "1", plan.tree.relative_to(root).as_posix(), 0)
            actual = db.execute("SELECT * FROM plans WHERE run=? AND attempt='1'", (plan.run,)).fetchone()
            _require(actual is not None and tuple(actual) == expected, "wrong issuance plan")
        journal.validate_step(project, row, op, "issue", start=0, revision=2, cursor={"stage": "creating"})
        _require(op["phase"] == "pending" and row["kind"] == "worktree" and row["attempt"] == "1"
                 and row["producer"] == plan.run and row["generation"] == 1 and row["ref"] == plan.ref
                 and row["path"] == expected[2] and row["policy"]["task"] == plan.task
                 and row["policy"]["base"] == plan.base and row["policy"]["retained"] is True,
                 "wrong reserved Git operation")
        owner._same(op["preconditions"], {"ref": plan.ref, "oid": plan.base, "absent": True,
                                         "parent": mode._identity(plan.tree.parent)})
        ps._time_left(deadline)
        return _record({"client": active, "operation": op, "resource": row, "binding": project.binding, "git": git,
                        "directory": mode._identity(plan.tree), "trace": mode._identity(trace)})
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
        raise LifecycleError("unconfirmed issuance journal") from exc


@dataclass(frozen=True)
class GitCommand:
    root: Path
    cwd: Path
    argv: tuple[str, ...]
    directory: bytes
    before: bytes
    after: bytes
    request: bytes | None
    prepared: bytes | None
    interval: bytes | None
    series: bytes | None

    @classmethod
    def capture(cls, launch: profile_launch.Launch, *, before: dict, after: dict, step, prepared: dict | None = None):
        from ai_task.profile_git import Step

        fixed = profile_launch.checked(launch, "git")
        _require(type(step) is Step and fixed == step.launch, "Git arguments outside owner plan")
        return cls._capture(fixed, before=before, after=after, step=step, prepared=prepared)

    @classmethod
    def _capture(cls, launch, *, before: dict, after: dict, step=None, prepared: dict | None = None):
        """Freeze both sides of the intended delta before receiving any registration."""
        argv = tuple(map(os.fspath, launch.argv))
        _require(launch.role == "git" and argv and Path(argv[0]).is_absolute()
                 and launch.cwd.is_relative_to(launch.root), "invalid Git launch")
        request = interval = series = None
        if step is not None:
            _require(launch.root == step.plan.root and launch.cwd == step.cwd
                     and (step.phase == "ref") == (prepared is not None), "wrong Git step")
            request = _record({"phase": step.phase, "operation": step.operation, "plan": step.digest()})
            interval = _record(owner.interval_wire(step.plan.interval))
            series = _record({"task": step.plan.task, "run": step.plan.run, "base": step.plan.base,
                              "root": str(step.plan.root), "runtime": str(step.plan.runtime)})
        else:
            _require(prepared is None, "missing Git transaction plan")
        return cls(launch.root, launch.cwd, argv, _record(writers.git_cwd(launch.cwd)),
                   _record(before), _record(after), request,
                   _record(prepared) if prepared is not None else None, interval, series)

    def pin(self):
        return {"operation": writers.argv_digest(self.argv), "cwd": json.loads(self.directory),
                "before": json.loads(self.before), "after": json.loads(self.after),
                "request": json.loads(self.request) if self.request else None,
                "series": json.loads(self.series) if self.series else None,
                "prepared": json.loads(self.prepared) if self.prepared else None}


class GitWrites:
    """The owner consumes one private channel per child. Only the scope can close."""

    def __init__(self, scope: ps.ProfileScope, directory: Path, commands: tuple[GitCommand, ...], *,
                 launcher_pid: int, observe: Callable[[GitCommand, str], dict], authorization: bytes | None = None):
        scope._owner()
        _require(type(scope) is ps.ProfileScope and scope._active and type(scope._platform) is profile_registry._Registry,
                 "locked owner required for Git writes")
        self.scope = scope
        self.commands = commands
        self.index = 0
        self.busy = False
        self._pumping = False
        self.observe = observe
        self.deadline = scope._deadline
        self.interval = owner.interval_wire(scope._interval)
        self.authorization = hashlib.sha256(authorization).hexdigest() if authorization is not None else None
        self._source = authorization
        self._drained = None
        self._held = None
        self.seen = set()
        scope.track_writes(self)
        try:
            _require(type(commands) is tuple and bool(commands) and all(type(c) is GitCommand for c in commands)
                     and callable(observe) and ch._number(launcher_pid), "missing owner Git plan")
            self.launcher = launcher_pid, wb._identity(launcher_pid), _native_files(launcher_pid)[0]
            binding = scope._interval.registration
            for command in commands:
                _require(not directory.is_relative_to(command.root) and not command.root.is_relative_to(directory)
                         and roots(command.root) == (binding.root, binding.common_git), "wrong Git project or ledger")
            if any(c.request for c in commands):
                _require(all(c.request and c.interval == _record(self.interval)
                             and c.series == commands[0].series for c in commands),
                         "wrong Git interval")
                requests = [json.loads(c.request) for c in commands]
                _require(tuple(r["phase"] for r in requests) == _PHASES
                         and len({r["operation"] for r in requests}) == 1, "incomplete Git transaction")
            self.ledger = Ledger.create(directory, binding.project_id, binding.admission, scope._interval.nonce)
            self._publish("plan", self._plan())
        except BaseException:
            scope._active = False
            raise

    def _plan(self) -> dict:
        return {"interval": self.interval, "commands": [c.pin() for c in self.commands],
                "authorization": self.authorization}

    def _publish(self, name: str, record: dict) -> None:
        self.ledger.verify_closed()
        fd = os.open(self.ledger.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.ledger._publish(fd, name, _record(record))
        finally:
            os.close(fd)
        self.ledger.verify_closed()

    def verify(self, *, closing: bool) -> None:
        self.scope._owner()
        _require(not self.busy and (not closing or self.index == len(self.commands)), "incomplete Git writes")
        self.ledger.verify_closed()
        _require(_record(self._plan()) == self.ledger.pins["plan"][2], "Git plan changed")

    def writer_set(self, guest: dict, *, ended: bool = False, held: bool = False) -> str:
        """Veto a mismatched VM launch. Only the independent platform can attest revocation."""
        self.verify(closing=True)
        _require(self.scope._active and self.scope._writes is self and self._source is not None
                 and _hash(self._source) == self.authorization and len(self.commands) == len(_PHASES)
                 and guest["role"] == "vm" and guest["pid"] not in self.seen
                 and _record(guest["interval"]) == _record(self.interval), "unbound VM writer")
        try:
            source = json.loads(self._source)
            project = _project(self.commands[0].root, self.scope._interval.registration)
            _require(project.binding == source["binding"], "changed writer project")
            identities = []
            for i, command in enumerate(self.commands):
                identity = json.loads(self.ledger.pins[f"{i}.before"][2])["identity"]
                terminal = {"state": "exited", "channels_closed": True, "status": 0, **identity}
                owner._same(json.loads(self.ledger.pins[f"{i}.after"][2]), {
                    "terminal": terminal, "evidence": _hash(command.after),
                })
                identities.append(identity)
            _require(len(self.seen) == 4 and self.seen == {item["pid"] for item in identities},
                     "unconfirmed Git process set")
            trace = project.directory / source["operation"]["operation_id"]
            path = trace / "exit.json"
            raw = read_local_regular_file(path, 16384, expected=mode._private(path))
            _require(mode._identity(trace) == source["trace"] and path.resolve(strict=True) == path,
                     "changed Git exit trace")
            row = source["resource"]
            owner._same(decode_evidence(raw), {"operation_id": source["operation"]["operation_id"],
                        "directory": source["directory"], "ref": row["ref"], "oid": row["policy"]["base"],
                        "exit": 0, "writers": identities})
            with closing(journal._connect(project.database, min(1.0, ch._remaining(self.deadline)), write=False)) as db:
                journal._prepare(db)
                db.execute("BEGIN")
                journal._validate_journal(db, project)
                digest, candidate = _inventory(db, project, source, identities, guest, _hash(raw), ended, held)
            self.scope._checked_control()
            self._candidate = candidate
            return digest
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError) as exc:
            raise LifecycleError("unconfirmed writer inventory") from exc

    def hold(self, request: str, candidate: str, *, held: bool) -> None:
        disk = self.scope._disk
        _require(disk is not None and disk.pending and set(disk.ledger.pins) == {"vm.intent", "vm.observed"},
                 "missing VM observation")
        _require(("hold.intent" in self.ledger.pins) is held and "hold.observed" not in self.ledger.pins,
                 "unexpected barrier transition")
        try:
            disk._check_writers(ended=True, held=held)
            _require(candidate == self._candidate and request == json.loads(self._source)["client"][5],
                     "different held command")
            evidence = {"request": request, "candidate": candidate, "vm": disk._digest("vm.observed")}
            if held:
                _require(self._drained is not None and self._drained == self.ledger.pins["hold.intent"]
                         and self._drained[2] == _record(evidence), "unconfirmed drain")
            self._publish("hold.observed" if held else "hold.intent", evidence)
            disk._check_writers(ended=True, held=held)
            # A durable file alone cannot prove the check after its publication.
            if held:
                self._held = (self.ledger, self.ledger.pins.copy(), disk, disk.ledger, disk.ledger.pins.copy())
            else:
                self._drained = self.ledger.pins["hold.intent"]
        except Unconfirmed as exc:
            raise LifecycleError("unconfirmed held VM evidence") from exc

    def require_held(self, fields: dict) -> None:
        """Check the final coordinator message against the owner's live, read-only view."""
        _require(type(fields) is dict and fields.keys() == {"request", "candidate"}
                 and all(owner._digest(value) for value in fields.values()), "invalid held command")
        _require(self._held is not None and self.scope._active, "incomplete held observation")
        disk = self.scope._disk
        _require(disk is self._held[2] and disk._scope is self.scope, "changed held observation")
        try:
            disk._check_writers(ended=True, held=True)
        except Unconfirmed as exc:
            raise LifecycleError("unconfirmed held VM evidence") from exc
        self.verify_retained(rechecked=False)
        _require(fields == {"request": json.loads(self._source)["client"][5], "candidate": self._candidate},
                 "different held command")

    def verify_retained(self, *, rechecked: bool) -> None:
        """Only protected receipts are available after revocation."""
        ps._time_left(self.deadline)
        self.verify(closing=True)
        _require(self._held is not None and self.scope._writes is self and self._source is not None
                 and _hash(self._source) == self.authorization, "incomplete held observation")
        ledger, pins, disk, guest, observed = self._held
        _require(self.ledger is ledger and ledger.pins == pins and disk is self.scope._disk
                 and disk.ledger is guest and disk.pending is (not rechecked)
                 and ps._matches(disk.interval, self.scope._interval), "changed retained evidence")
        guest.verify_closed()
        _require(observed.keys() == {"vm.intent", "vm.observed"}
                 and all(guest.pins.get(k) == v for k, v in observed.items())
                 and json.loads(observed["vm.intent"][2])["registration"]["disk"] == disk.pin.digest()
                 and json.loads(observed["vm.observed"][2])["intent"] == disk._digest("vm.intent"),
                 "changed VM observation")
        expected = _record({"request": json.loads(self._source)["client"][5], "candidate": self._candidate,
                            "vm": disk._digest("vm.observed")})
        _require(self._drained == pins["hold.intent"] and pins["hold.intent"][2] == pins["hold.observed"][2]
                 == expected, "different held evidence")
        if rechecked:
            _require(guest.pins["vm.rechecked"][2] == _record({
                "observed": disk._digest("vm.observed"), "disk": disk.pin.digest(),
            }), "different VM recheck")
        else:
            _require(guest.pins == observed, "unexpected VM recheck")
        ps._time_left(self.deadline)

    def _check(self, command: GitCommand, phase: str, identity: dict) -> None:
        self.scope._checked_control(writer=self)
        expected = getattr(command, phase)
        _require(_record(self.observe(command, phase)) == expected, "unconfirmed Git effect")
        self.ledger.verify_closed()
        self.scope._checked_control(writer=self)
        self._process(command, phase, identity)

    def _process(self, command, phase, identity):
        parent, generation, gate = self.launcher
        _require(wb._identity(parent) == generation and _record(writers.git_cwd(command.cwd)) == command.directory,
                 "Git working directory or launcher changed")
        if phase != "after":
            pid = identity["pid"]
            cwd = identity["cwd"]
            executable, live = _native_files(pid)
            _require(_process(pid).parent == parent and os.getpgid(pid) == pid
                     and wb._identity(pid) == identity["generation"]
                     and live == [cwd["device"], cwd["inode"]] and (phase != "before" or executable == gate),
                     "unverified gated Git process")

    def observe_control(self) -> ps.Control:
        _require(self.busy and self._pumping, "observation outside Git decision")
        self.ledger.verify_closed()
        return self.scope._checked_control(writer=self)

    def _decision(self, coordinator, launcher, pump, deadline):
        while pump is not None:
            ready, _, _ = select.select([coordinator, pump.peer, launcher], [], [], ch._remaining(deadline))
            _require(len(ready) == 1 and launcher not in ready, "conflicting or lost Git channel")
            if coordinator in ready:
                break
            self._pumping = True
            try:
                pump.receive(self, deadline)
            finally:
                self._pumping = False
        return ch._receive(coordinator, deadline)

    def run(self, launcher: socket.socket, *, coordinator: socket.socket | None = None,
            pump: Pump | None = None) -> None:
        """Consume exactly one planned launch. Any uncertainty blocks this entire interval."""
        self.scope._owner()
        try:
            with launcher, coordinator if coordinator is not None else nullcontext(), owner._transport():
                self.scope._checked_control()
                _require(self.index < len(self.commands), "unexpected extra Git writer")
                _require(pump is None or (type(pump) is Pump and coordinator is not None
                         and len({pump.peer.fileno(), launcher.fileno(), coordinator.fileno()}) == 3),
                         "missing private observation channel")
                self.busy = True
                self._run(launcher, coordinator, self.commands[self.index], pump)
                self.index += 1
                self.busy = False
        except BaseException as exc:
            self.scope._active = False
            if isinstance(exc, Unconfirmed):
                raise LifecycleError("unconfirmed Git writer") from exc
            raise

    def _run(self, launcher, coordinator, command, pump):
        deadline = self.deadline if pump is None else min(self.deadline, pump.deadline)
        owner._prepare(launcher)
        ch._idle(launcher)
        opened = {"state": "opened", "interval": self.interval}
        request = json.loads(command.request) if command.request else None
        _require((request is None) == (coordinator is None), "wrong Git channel")
        if coordinator is not None:
            owner._prepare(coordinator)
            owner._same(ch._receive(coordinator, deadline), request)
            owner._same(ch._receive(coordinator, deadline), opened)
            ch._send(launcher, request, deadline)
        ch._send(launcher, opened, deadline)
        frame = ch._receive(launcher, deadline)
        pid = frame["pid"]
        _require(ch._number(pid) and pid not in self.seen, "repeated Git process")
        self.seen.add(pid)
        identity = {"interval": self.interval, "role": "git", "pid": pid, "generation": wb._identity(pid),
                    "operation": writers.argv_digest(command.argv), "cwd": json.loads(command.directory)}
        if request:
            identity["plan"] = request["plan"]
        owner._same(frame, {"state": "registered", **identity})
        self._process(command, "before", identity)
        name = str(self.index)
        for state, reply, phase in (("registered", "admitted", "before"), ("prepared", "commit", "prepared")):
            if phase == "prepared":
                if command.prepared is None:
                    break
                owner._same(ch._receive(launcher, deadline), {"state": state, **identity})
            decision = {"state": reply, **identity}
            if coordinator is not None:
                ch._send(coordinator, {"state": state, **identity}, deadline)
                owner._same(self._decision(coordinator, launcher, pump, deadline), decision)
                ch._idle(coordinator)
            self._publish(name + "." + phase, {"identity": identity, "phase": phase})
            self._check(command, phase, identity)
            ch._idle(launcher)
            if coordinator is not None:
                ch._idle(coordinator)
            if pump is not None:
                pump.guard()
                ch._idle(pump.peer)
            ch._send(launcher, decision, deadline)
        terminal = {"state": "exited", "status": 0, "channels_closed": True, **identity}
        owner._same(ch._receive(launcher, deadline), terminal)
        owner._eof(launcher, deadline)
        self._check(command, "after", identity)
        self._publish(name + ".after", {"terminal": terminal, "evidence": hashlib.sha256(command.after).hexdigest()})
        if coordinator is not None:
            ch._idle(coordinator)
            ch._send(coordinator, terminal, deadline)


def _writer_rows(db, source, identities, guest, ended, held):
    """Reconstruct the original writer set from one snapshot, without project I/O."""
    clients = db.execute("SELECT * FROM profile_commands ORDER BY revision LIMIT 2")
    _require([list(item) for item in clients] == [source["client"]], "changed VM command intent")
    git = source["git"] | {"phase": "unknown"}
    rid = source["resource"]["resource_id"]
    sessions = list(map(dict, db.execute("SELECT * FROM writer_sessions ORDER BY kind LIMIT 3")))
    _require(len(sessions) == 2 and sessions[0] == git, "changed Git writer session")
    worker = sessions[1]
    _require(worker["kind"] == "worker" and worker["resource_id"] == rid and worker["epoch"] == git["epoch"]
             and ch._identifier(worker["session_id"]) and ch._identifier(worker["group_id"])
             and worker["group_id"] != git["group_id"]
             and worker["owner"] == git["owner"] and worker["phase"] == ("unknown" if ended else "open")
             and worker["channels"] == journal.canonical_json(wb._CHANNELS["worker"]).decode(),
             "unconfirmed VM writer session")
    expected = [(session["session_id"], item["pid"], item["pid"], item["generation"])
                for session, group in ((git, identities), (worker, [guest])) for item in group]
    actual = db.execute("SELECT * FROM writer_processes ORDER BY rowid LIMIT 6")
    _require(list(map(tuple, actual)) == expected, "different Git or VM process inventory")
    barrier = wb._status(db)
    phase = ("held", 2, "writer revocation unconfirmed") if held else ("draining", 1, None)
    _require((not held or ended) and (barrier["phase"], barrier["revision"], barrier["reason"]) == phase
             and barrier["active"] == 2 and barrier["operation_id"] is None
             and barrier["operation_hash"] is None and barrier["operation_revision"] is None
             and barrier["owner"] == git["owner"] and barrier["resource_id"] == rid
             and wb._check_barrier(db, barrier)["producer"] == source["resource"]["producer"],
             "unconfirmed VM barrier")
    op = journal._row(db.execute("SELECT * FROM operations WHERE operation_id=?",
                                 (source["operation"]["operation_id"],)).fetchone())
    row = journal._row(db.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone())
    _require(op["phase"] == "confirmed" and op["preconditions"] == source["operation"]["preconditions"],
             "unconfirmed VM worktree")
    initial = barrier | {"phase": "draining", "revision": 1, "reason": None}
    return {"git": git, "worker": worker | {"phase": "open"}, "processes": expected,
            "barrier": initial, "operation": op, "resource": row}


def _writer_digest(rows, receipt, candidate):
    return _hash(_record(rows | {"receipt": receipt, "candidate": candidate}))


def _inventory(db, project, source, identities, guest, exit_hash, ended, held):
    rows = _writer_rows(db, source, identities, guest, ended, held)
    op, row = rows["operation"], rows["resource"]
    rid = row["resource_id"]
    tree = project.root / source["resource"]["path"]
    admin, pointers = linked_worktree_registration(project.root, tree)
    ref = source["resource"]["ref"]
    _require(mode._identity(tree) == source["directory"]
             and mode._identity(tree.parent) == op["preconditions"]["parent"]
             and pointers[admin / "HEAD"] == f"ref: {ref}\n".encode(), "changed VM worktree")
    identity = {"directory": source["directory"], "registration": mode._identity(admin),
                "ref": ref, "oid": op["preconditions"]["oid"], "exit": exit_hash,
                "pointers": _hash(b"\0".join(pointers.values()))}
    proof = {"project": project.project_id, "epoch": project.epoch, "resource_id": rid,
             "operation_id": op["operation_id"], "identity": identity}
    protection = {"reason": "retained", "release": False}
    journal.validate_step(project, row, op, "issue", start=0, revision=3, cursor={"stage": "creating"},
                          receipt=proof, identity=identity, protection=protection)
    owner._same(row, source["resource"] | {"revision": 3, "status": "live", "identity": identity,
                                           "protection": protection})
    path = project.directory / f"issued-{op['operation_id']}.json"
    _require(path.resolve(strict=True) == path, "aliased issuance receipt")
    receipt = read_local_regular_file(path, 65536, expected=mode._private(path))
    owner._same(decode_evidence(receipt), proof)
    candidate = _candidate(db, project, row)
    return _writer_digest(rows, _hash(receipt), candidate), candidate


def _candidate(db, project, tree):
    """Reconstruct only the first isolated run from the owner's read-only snapshot."""
    from ai_task import issuance

    state = issuance.read_state_v2(project)
    record = state["runs"][tree["producer"]]
    _require(len(state["runs"]) == 1 and not state.get("lifecycle_acceptances")
             and state["lifecycle_revision"] == 1 and record["revision"] == 1
             and state["lifecycle_transition"] == record["transition_id"]
             and record["worktree_resource"] == tree["resource_id"], "different held run")
    op = journal._row(db.execute("SELECT * FROM operations WHERE operation_id=?",
                                 (record["transition_id"],)).fetchone())
    packet = journal._row(db.execute("SELECT * FROM resources WHERE resource_id=?",
                                     (record["packet_resource"],)).fetchone())
    expected = op["preconditions"]
    _require(op["phase"] == "confirmed", "unconfirmed held run")
    prior = dict(state, runs={})
    del prior["lifecycle_revision"], prior["lifecycle_transition"]
    owner._same(expected, {"before": issuance._digest(prior), "delta": expected["delta"],
                           "revision": 0, "next_revision": 1, "previous_transition": None})
    issuance._validate_delta(db, project, packet, expected["delta"])
    owner._same(record, expected["delta"] | {"transition_id": op["operation_id"], "revision": 1})
    proof = {"transition_id": op["operation_id"], "after": issuance._digest(state), "revision": 1}
    journal.validate_step(project, packet, op, "record-run", start=3, revision=5, receipt=proof)
    return _hash(_record(record))


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


_HELD_ENTRIES = 4096
_HELD_BYTES = 64 << 20
_HELD_DEPTH = 32


def _held_content(fd: int, size: int, deadline: float) -> str:
    digest = hashlib.sha256()
    while size:
        ps._time_left(deadline)
        data = os.read(fd, min(size, 1 << 20))
        _require(bool(data), "short held file")
        digest.update(data)
        size -= len(data)
    _require(not os.read(fd, 1), "held file grew")
    return digest.hexdigest()


def _held_scan(root: Path, deadline: float, *, applying: bool = False) -> tuple[int, str] | tuple[int, str, str]:
    import fcntl

    from ai_task import migration_copy as storage
    from ai_task.generation_files import _count

    # The outer gate permits search only. Never open its siblings or enumerate it.
    initial = require_local_metadata(root)
    _require(stat.S_ISDIR(initial.st_mode), "missing held project")
    device = initial.st_dev
    volume = None
    seen = set()
    remaining = _HELD_BYTES
    digest = hashlib.sha256(b"ai-task-held-v1\n")
    project = mode.Project(root, root / ".git")
    projected = hashlib.sha256(b"ai-task-held-apply-v1\n")
    binding_paths = {project.guard, project.directory / "current.json"}
    markers = {}
    storage_id = database_id = None

    def visit(path: Path, parent: int | None, info: os.stat_result, depth: int) -> None:
        nonlocal remaining, volume, storage_id, database_id
        ps._time_left(deadline)
        directory = stat.S_ISDIR(info.st_mode)
        _require(len(seen) < _HELD_ENTRIES and depth <= _HELD_DEPTH
                 and info.st_dev == device and info.st_ino > 0 and info.st_ino not in seen
                 and info.st_birthtime > 0 and info.st_uid == os.geteuid() and not info.st_mode & 0o7022
                 and (directory or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                                    and 0 <= info.st_size <= remaining)), "unsupported held entry or bound")
        seen.add(info.st_ino)
        name = path if parent is None else path.name
        flags = os.O_RDONLY | os.O_NONBLOCK | (os.O_NOFOLLOW_ANY if parent is None else os.O_NOFOLLOW)
        fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
        try:
            storage._same(info, os.fstat(fd))
            physical = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
            actual = _apfs_volume(fd)
            _require(physical == os.fsencode(path) and actual is not None and volume in (None, actual),
                     "unconfirmed held APFS path")
            volume = actual
            metadata = storage._metadata(fd)
            content = None
            if directory:
                names = {}
                with os.scandir(fd) as entries:
                    for entry in entries:
                        ps._time_left(deadline)
                        key = storage._key(entry.name)
                        _require(key not in names and len(names) + len(seen) < _HELD_ENTRIES,
                                 "ambiguous or oversized held directory")
                        names[key] = entry.name
                _count(fd, len(names))
                if applying and path == project.directory:
                    _require(stat.S_IMODE(info.st_mode) == 0o700
                             and not any(key.startswith("journal.sqlite3-") for key in names),
                             "unsafe held journal directory or sidecar")
                    storage_id = [actual, str(info.st_ino), info.st_birthtime.hex()]
                for child in sorted(names.values()):
                    current = storage._entry(fd, child)
                    if parent is None and child in (".git", ".ai-task"):
                        _require(stat.S_ISDIR(current.st_mode), "wrong held control directory")
                    visit(path / child, fd, current, depth + 1)
                if parent is None:
                    _require(all(names.get(k) == k for k in (".git", ".ai-task")), "incomplete held project")
            else:
                remaining -= info.st_size
                content = _held_content(fd, info.st_size, deadline)
                if applying and path == project.database:
                    _require(stat.S_IMODE(info.st_mode) == 0o600 and info.st_size > 0, "unsafe held journal")
                    database_id = str(info.st_ino)
                if applying and path in binding_paths:
                    _require(stat.S_IMODE(info.st_mode) == 0o600 and 0 < info.st_size <= 16384,
                             "unsafe held journal binding")
                    raw = os.pread(fd, info.st_size, 0)
                    _require(_hash(raw) == content, "changed held journal binding")
                    markers[path] = raw
            storage._match_metadata(fd, metadata)
            storage._same(info, os.fstat(fd))
            storage._same(info, os.stat(name, dir_fd=parent, follow_symlinks=False))
            # Device numbers may change on remount. Reads may change access time.
            identity = (str(path.relative_to(root)), actual, info.st_ino, info.st_birthtime.hex(),
                        info.st_uid, info.st_gid, info.st_mode, info.st_nlink)
            row = (*identity, info.st_size, info.st_mtime_ns, info.st_ctime_ns, metadata[1].hex(), content)
            digest.update(journal.canonical_json(row) + b"\n")
            if applying:
                # Mask only across calls. Within this call even the database
                # and the parent timestamps must agree in both complete scans.
                if path == project.database:
                    row = (*identity, None, None, None, metadata[1].hex(), None)
                elif path == project.directory:
                    row = (*identity, info.st_size, None, None, metadata[1].hex(), None)
                projected.update(journal.canonical_json((row, getattr(info, "st_birthtime_ns", None))) + b"\n")
        finally:
            os.close(fd)

    visit(root, None, initial, 0)
    if applying:
        _require(database_id is not None and storage_id is not None and markers.keys() == binding_paths
                 and len(set(markers.values())) == 1, "incomplete held journal binding")
        binding = decode_evidence(markers[project.guard])
        _require(binding.get("database") == database_id and binding.get("storage") == storage_id,
                 "different held journal or directory")
        return device, digest.hexdigest(), projected.hexdigest()
    return device, digest.hexdigest()


def held_manifest(root: Path, *, deadline: float) -> str:
    """Compare two complete reads of a stopped trial, including Git and ignored files.

    Only the independent installer can fence writers and preserve the original
    digest outside the project. Equality never authorizes release or cleanup.
    """
    return _compare_held_scans(root, deadline, _held_scan)


def held_apply_manifest(root: Path, *, deadline: float) -> str:
    """Pin the complement of an in-place SQLite update on the stopped synthetic project.

    Run before opening SQLite and after closing it. Closing a second descriptor
    can drop POSIX locks held by the same process. The installer must compare
    both digests, verify the exact database versions and fence all writers.
    """
    return _compare_held_scans(root, deadline, lambda path, end: _held_scan(path, end, applying=True))


def _compare_held_scans(root: Path, deadline: float, scan: Callable) -> str:
    _require(sys.platform == "darwin" and isinstance(root, Path) and root.anchor == "/"
             and root.name and ".." not in root.parts and type(deadline) is float, "invalid held inspection")
    ps._time_left(deadline)
    try:
        for ancestor in reversed(root.parents):
            _require(stat.S_ISDIR(_local_entry(ancestor).st_mode), "aliased held project")
        first = scan(root, deadline)
        ps._time_left(deadline)
        _require(scan(root, deadline) == first, "held project changed during inspection")
        ps._time_left(deadline)
        return first[-1]
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        raise LifecycleError("unconfirmed held project, retain data") from exc


def _file(path: Path, limit: int = 16384):
    info = require_local_metadata(path)
    _require(path.resolve(strict=True) == path and info.st_nlink == 1, "aliased Git evidence")
    raw = read_local_regular_file(path, limit, expected=info)
    return raw, (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mode, _hash(raw))


class GitObservations:
    """Independent expectations for a fresh flat checkout. Never execute client-supplied Git."""

    def __init__(self, inspection: queries.Plan, deadline: float):
        _require(type(inspection) is queries.Plan and not inspection.operation, "unexpected Git observation plan")
        ps._time_left(deadline)
        self.inspection = inspection
        self.deadline = deadline
        self.commands_by_phase = {}
        self.pins = {}
        self.pending = []
        self.failed = False

    def _query(self, name: str) -> bytes:
        code, result = self.inspection.execute(name, self.deadline)
        _require(code == 0, "missing owner Git observation")
        return result

    def _start(self, step):
        plan = step.plan
        scope = ps._current.get()
        binding = plan.interval.registration
        _require(type(scope) is ps.ProfileScope and type(scope._platform) is profile_registry._Registry
                 and ps._matches(plan.interval, scope._interval)
                 and self.inspection == queries.Plan(plan.root, plan.task, plan.run, plan.base),
                 "different Git observation plan")
        scope.check(binding.project_id, binding.admission)
        _require(roots(plan.root) == (binding.root, binding.common_git), "changed Git observation root")
        self.scope = scope
        self.plan = plan
        self.inspection = replace(self.inspection, operation=step.operation)
        self.admin = plan.root / ".git/worktrees" / plan.run
        self.ref = plan.root / ".git" / plan.ref
        self.lock = self.ref.with_name(self.ref.name + ".lock")
        self.log = plan.root / ".git/logs" / plan.ref
        self.reason = "ai-task:issue:" + step.operation
        self.initial = self._query("current")
        _require(re.fullmatch(rb"refs/heads/[^\x00\r\n]+\n", self.initial) is not None
                 and self.initial.strip() != plan.ref.encode(), "invalid initial branch")
        self.main = f"worktree {plan.root}\0HEAD {plan.base}\0branch ".encode() + self.initial[:-1] + b"\0\0"
        self.linked = f"worktree {plan.tree}\0HEAD {plan.base}\0branch {plan.ref}\0\0".encode()
        self.files = {}
        index = bytearray()
        manifest = self._query("files")
        _require(manifest.endswith(b"\0"), "empty Git manifest")
        for entry in manifest[:-1].split(b"\0"):
            match = re.fullmatch(rb"100644 blob ([0-9a-f]{40})\t([a-zA-Z0-9][a-zA-Z0-9._-]*)", entry)
            _require(match is not None and match[2].lower() not in self.files, "unsupported Git manifest")
            oid, name = match.groups()
            self.files[name.lower()] = name, oid
            index.extend(b"100644 " + oid + b" 0\t" + name + b"\0")
        self.manifest = _hash(manifest)
        self.index = _hash(bytes(index))

    def _expected(self, *, prepared=False, ref=False, registered=False, staged=False, indexed=False, checkout=False):
        plan = self.plan
        return {"head": plan.base, "manifest": self.manifest, "lock": plan.base if prepared else None,
                "ref": plan.base if ref else None, "reason": self.reason if ref else None,
                "trees": _hash(self.main + (self.linked if registered else b"")),
                "staged": self.index if staged else None, "index": self.index if indexed else None,
                "files": self.manifest if checkout else None}

    def commands(self, step) -> GitCommand:
        """Pin the complete expected sequence before any child is admitted."""
        from ai_task.profile_git import Step

        number = len(self.commands_by_phase)
        _require(type(step) is Step and not self.failed and number < len(_PHASES) and step.phase == _PHASES[number],
                 "unexpected Git command order")
        if number == 0:
            self._start(step)
        self.scope._owner()
        _require(self.scope._active and step.plan == self.plan and step.operation == self.inspection.operation,
                 "changed Git operation")
        prior = {"ref": number > 0, "registered": number > 1, "staged": number > 2, "indexed": number > 2}
        after = prior | {("ref", "registered", "staged", "checkout")[number]: True}
        command = GitCommand.capture(step.launch, step=step, before=self._expected(**prior),
                                     prepared=self._expected(prepared=True) if number == 0 else None,
                                     after=self._expected(**after))
        self.commands_by_phase[step.phase] = command
        self.pending.extend((command, phase) for phase in (
            ("before", "prepared", "after") if number == 0 else ("before", "after")))
        return command

    def _fixed(self, path: Path, limit: int = 16384) -> bytes:
        value, pin = _file(path, limit)
        _require(self.pins.setdefault(path, pin) == pin, "owner Git evidence changed")
        return value

    def _reference(self, prepared, published):
        base, ref = self.plan.base, self.plan.ref
        if prepared:
            raw = self._fixed(self.lock)
            _require(raw == (base + "\n").encode(), "wrong prepared Git ref")
        else:
            _require(not mode.present(self.lock), "unexpected Git lock")
        if not published:
            _require(not mode.present(self.ref) and not mode.present(self.log)
                     and self.inspection.execute("exists", self.deadline)[0] == 2, "Git ref already present")
            return None, None
        raw = self._fixed(self.ref)
        _require(raw == (base + "\n").encode() and self.pins[self.lock][:2] == self.pins[self.ref][:2]
                 and self._query("branch") == f"{ref} {base} \n".encode(), "unconfirmed Git ref publication")
        log = self._fixed(self.log)
        _require(log.startswith(("0" * 40 + " " + base + " ").encode()) and log.count(b"\n") == 1
                 and log.endswith(("\t" + self.reason + "\n").encode())
                 and self._query("origin") == f"{base} {self.reason}\n".encode(), "unconfirmed Git reflog")
        return raw[:-1].decode(), log.rsplit(b"\t", 1)[1][:-1].decode()

    def _registration(self, registered):
        tree, admin = self.plan.tree, self.admin
        if not registered:
            _require(not mode.present(admin) and not mode.present(tree / ".git"), "unexpected linked checkout")
            return
        actual, files = linked_worktree_registration(self.plan.root, tree)
        directory = mode._identity(admin)
        _require(actual == admin and self.pins.setdefault(admin, directory) == directory
                 and not mode.present(admin / "locked") and self._query("linked") == (self.plan.ref + "\n").encode(),
                 "different Git registration")
        expected = {tree / ".git": f"gitdir: {admin}\n", admin / "gitdir": f"{tree}/.git\n",
                    admin / "commondir": "../..\n", admin / "HEAD": f"ref: {self.plan.ref}\n"}
        for path, target in expected.items():
            _require(files[path] == self._fixed(path) == target.encode(), "changed Git registration")

    def _indexes(self, staged, indexed):
        source, live = self.inspection.staged, self.admin / "index"
        for path in (source, live):
            _require(not mode.present(path.with_name(path.name + ".lock")), "unfinished Git index")
        _require(mode.present(source) is staged and mode.present(live) is indexed, "unexpected Git index")
        if not staged:
            return None, None
        private = self._fixed(source, mode.WORKTREE_PASS_BYTES)
        stage = _hash(self._query("staged"))
        if not indexed:
            return stage, None
        _require(self._fixed(live, mode.WORKTREE_PASS_BYTES) == private, "different published Git index")
        return stage, _hash(self._query("index"))

    def _checkout(self, registered, complete):
        expected = {".git"} if registered else set()
        if complete:
            expected.update(name.decode() for name, _ in self.files.values())
        tree = self.plan.tree
        _require(set(os.listdir(tree)) == expected, "unexpected Git checkout contents")
        if not complete:
            return None
        actual = hashlib.sha256()
        left = mode.WORKTREE_PASS_BYTES
        for name, oid in self.files.values():
            ps._time_left(self.deadline)
            data, pin = _file(tree / name.decode(), left)
            left -= len(data)
            # Recreate the Git blob ID from the manifest. The manifest digest uses SHA-256.
            # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
            blob = hashlib.sha1(f"blob {len(data)}\0".encode() + data, usedforsecurity=False).hexdigest().encode()
            _require(not pin[3] & 0o111 and blob == oid, "different Git checkout file")
            actual.update(b"100644 blob " + blob + b"\t" + name + b"\0")
        _require(set(os.listdir(tree)) == expected, "Git checkout changed during observation")
        return actual.hexdigest()

    def observe(self, command: GitCommand, phase: str) -> dict:
        _require(not self.failed and len(self.commands_by_phase) == 4 and bool(self.pending)
                 and self.pending[0] == (command, phase), "unexpected Git observation")
        self.failed = True
        self.scope._owner()
        _require(self.scope._active and ps._matches(self.plan.interval, self.scope._interval), "inactive Git observation")
        ps._time_left(self.deadline)
        item = command.pin()["request"]["phase"]
        number = _PHASES.index(item)
        completed = number + int(phase == "after")
        registered = completed >= 2
        prepared = phase == "prepared"
        ref, reason = self._reference(prepared, completed >= 1)
        self._registration(registered)
        staged, live = self._indexes(completed >= 3, number == 3)
        contents = self._checkout(registered, completed == 4)
        head = self._query("head")
        _require(self._query("current") == self.initial, "initial Git branch changed")
        actual = {"head": head[:-1].decode(), "manifest": _hash(self._query("files")),
                  "lock": self._fixed(self.lock)[:-1].decode() if prepared else None, "ref": ref, "reason": reason,
                  "trees": _hash(self._query("trees")), "staged": staged, "index": live, "files": contents}
        _require(_record(actual) == getattr(command, phase), "different Git observation")
        ps._time_left(self.deadline)
        self.pending.pop(0)
        self.failed = False
        return actual


_TRIAL_UPDATES = {
    "profile_commands": {"result"},
    "writer_sessions": {"phase"},
    "writer_barrier": {"phase", "revision", "reason", "owner", "resource_id", "resource_revision"},
}
_TRIAL_HEADER = ("user_version", "schema_version", "application_id", "encoding", "page_size")


def _trial_sql(action, name, arg, database, source):
    """Only direct reads and the memory resolver's bounded savepoint are needed."""
    allowed = (
        action == sqlite3.SQLITE_SELECT
        or (action == sqlite3.SQLITE_READ and (
            database == "main" or (database is None and arg == "")
            or (database == "temp" and name in ("sqlite_master", "sqlite_temp_master"))))
        or (action == sqlite3.SQLITE_FUNCTION and arg == "count")
        or (action == sqlite3.SQLITE_PRAGMA and (
            (arg is None and name in (*_TRIAL_HEADER, "database_list", "journal_mode", "foreign_key_check",
                                      "trusted_schema", "temp_store", "foreign_keys"))
            or (name, arg) == ("integrity_check", "1")))
        or (action == sqlite3.SQLITE_SAVEPOINT and arg == "resolve_held")
        or (action == sqlite3.SQLITE_UPDATE and database == "main" and arg in _TRIAL_UPDATES.get(name, ()))
    )
    return sqlite3.SQLITE_OK if allowed and source is None else sqlite3.SQLITE_DENY


def _trial_version(db, deadline, *, result=None):
    """Hash all SQL values, including implicit rowids. Optionally project the expected delta without SQL."""
    # SQLite PRAGMA names come only from the constant _TRIAL_HEADER tuple.
    # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
    header = [db.execute(f"PRAGMA {name}").fetchone()[0] for name in _TRIAL_HEADER]
    digest = hashlib.sha256(journal.canonical_json(["held-journal-v1", header]) + b"\n")
    tables = [sql.split()[2] for sql in journal._PROFILE_SCHEMA if sql.startswith("CREATE TABLE ")]
    changes = []
    remaining = 65536
    for table in ("sqlite_schema", *sorted(tables)):
        digest.update(journal.canonical_json(table) + b"\n")
        # Table names come from literal _PROFILE_SCHEMA DDL and sqlite_schema.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        for row in db.execute(f'SELECT rowid AS _rowid, * FROM main."{table}" ORDER BY rowid'):
            ps._time_left(deadline)
            remaining -= 1
            _require(remaining >= 0 and all(v is None or type(v) in (str, int) for v in row),
                     "unsupported held journal data")
            fields = dict(row)
            if result is not None and table in _TRIAL_UPDATES:
                if table == "profile_commands":
                    _require(fields["revision"] == 0 and fields["result"] is None, "expected pending command")
                    fields["result"] = result
                elif table == "writer_sessions":
                    _require(fields["phase"] == "unknown", "expected unconfirmed writer")
                    fields["phase"] = "stopped"
                else:
                    _require(fields["phase"] == "held" and fields["revision"] == 2, "expected held barrier")
                    fields.update(phase="open", revision=3, owner=None, reason=None,
                                  resource_id=None, resource_revision=None)
                changes.append(fields.get("kind", table))
            digest.update(journal.canonical_json(fields) + b"\n")
    if result is not None:
        _require(sorted(changes) == ["git", "profile_commands", "worker", "writer_barrier"],
                 "different held journal delta")
    return digest.hexdigest()


def trial_database_versions(data: bytes, plan: HeldCheckpoint, candidate: dict, *, identities: tuple[dict, ...],
                            writers: str, tree_receipt: str, deadline: float) -> tuple[str, str]:
    """Rehearse the held transaction in memory. Neither hash grants authority to write or release."""
    from ai_task import profile_commands, profile_recovery

    try:
        ps._time_left(deadline)
        _require(type(data) is bytes and 512 <= len(data) <= 64 << 20 and data[:16] == b"SQLite format 3\0"
                 and data[18:20] == b"\x01\x01" and int.from_bytes(data[56:60], "big") == 1,
                 "expected a rollback-mode UTF-8 held database")
        size = int.from_bytes(data[16:18], "big")
        _require((65536 if size == 1 else size) * int.from_bytes(data[28:32], "big") == len(data),
                 "incomplete held database")
        _require(type(plan) is profile_recovery.HeldCheckpoint and type(plan.authorization) is bytes
                 and 0 < len(plan.authorization) <= 1 << 20, "missing held checkpoint")
        encoded = _record(candidate)
        _require(_hash(encoded) == plan.candidate, "changed held result")
        marker = decode_evidence(plan.authorization)["binding"]
        project = mode.Project(Path("."), None, "v2", plan.interval.registration.project_id, 1, 1, marker, True, True)
        with closing(sqlite3.connect(":memory:", timeout=0, isolation_level=None, cached_statements=0)) as db:
            db.deserialize(data)
            db.row_factory = sqlite3.Row
            db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
            db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 << 20)
            if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
                db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            db.set_authorizer(_trial_sql)
            _require(db.execute("PRAGMA trusted_schema").fetchone()[0] == 0
                     and db.execute("PRAGMA temp_store").fetchone()[0] == 2
                     and db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
                     and db.execute("PRAGMA journal_mode").fetchone()[0] == "memory", "unsafe held copy")
            journal._validate_journal(db, project)
            before = _trial_version(db, deadline)
            expected = _trial_version(db, deadline, result=encoded.decode())
            profile_commands._resolve_held_rows(db, plan, candidate, identities=identities, writers=writers,
                                                tree_receipt=tree_receipt, deadline=deadline)
            _require(db.in_transaction and db.total_changes == 4, "unexpected held transaction")
            journal._validate_journal(db, project)
            after = _trial_version(db, deadline)
            _require(after == expected and before != after, "unexpected held database delta")
            ps._time_left(deadline)
            return before, after
    except (sqlite3.Error, TypeError, KeyError, ValueError, IndexError, AttributeError) as exc:
        raise LifecycleError("unconfirmed held database versions, retain data") from exc


if TYPE_CHECKING:
    from ai_task.profile_recovery import HeldPreview


def _inspect_applied_rows(data, project, source, plan, preview, deadline):
    """Compare every logical row on a query-only memory snapshot of the remounted file."""
    with closing(sqlite3.connect(":memory:", timeout=0, isolation_level=None, cached_statements=0)) as db:
        db.deserialize(data)
        db.row_factory = sqlite3.Row
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 4 << 20)
        if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
            db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        _require(db.execute("PRAGMA query_only").fetchone()[0] == 1 and db.serialize() == data,
                 "different applied database bytes")
        db.set_authorizer(_trial_sql)
        journal._validate_journal(db, project)
        _require(_trial_version(db, deadline) == preview.after, "different applied journal version")
        # A reversed pair of logical pins must never classify an untouched hold as applied.
        commands = db.execute("SELECT * FROM profile_commands LIMIT 2").fetchall()
        _require(len(commands) == 1 and type(commands[0]["result"]) is str
                 and _hash(commands[0]["result"].encode()) == plan.candidate, "missing applied result")
        owner._same([*tuple(commands[0])[:-1], None], source["client"])
        sessions = db.execute("SELECT kind,phase FROM writer_sessions ORDER BY kind LIMIT 3")
        _require(list(map(tuple, sessions)) == [("git", "stopped"), ("worker", "stopped")]
                 and tuple(db.execute("SELECT * FROM writer_barrier").fetchone())
                 == (1, 1, 3, None, None, None, None, None, None, "open", None), "unconfirmed applied barrier")


def inspect_applied_journal(root: Path, plan: HeldCheckpoint, preview: HeldPreview, *, deadline: float) -> str:
    """Inspect an already sealed read-only mount against the installer's protected preview.

    The caller verifies the original records and the rest of the tree under the same lock.
    A physical digest is only an observation. Never resume, publish or grant access here.
    """
    from ai_task import profile_commands, profile_recovery

    try:
        ps._time_left(deadline)
        _require(ps._current.get() is None and profile_commands._current.get() is None
                 and type(plan) is profile_recovery.HeldCheckpoint and type(preview) is profile_recovery.HeldPreview
                 and type(plan.interval) is ps.Interval and type(plan.interval.registration) is ps.Registration
                 and type(plan.authorization) is bytes and 0 < len(plan.authorization) <= 1 << 20,
                 "missing applied journal evidence")
        binding = plan.interval.registration
        source = decode_evidence(plan.authorization)
        _require(ps._valid(binding, binding.project_id) and binding.admission == 1
                 and bool(ch._identifier(binding.project_id)) and _record(source) == plan.authorization
                 and all(owner._digest(value) for value in (plan.interval.nonce, plan.request, plan.candidate,
                     preview.request, preview.candidate, preview.project_manifest, preview.original_database,
                     preview.before, preview.after)) and preview.before != preview.after
                 and (plan.request, plan.candidate) == (preview.request, preview.candidate),
                 "wrong applied journal binding")
        operation = source["client"][1]
        _require(bool(ch._identifier(operation)) and operation != plan.init_operation, "wrong applied operation")
        owner._same(source["client"], [0, operation, binding.project_id, 1, 1, plan.request, None])

        def metadata():
            ps._time_left(deadline)
            project, _ = profile_commands._sealed_project(root, binding, source)
            files = (project.guard, project.directory / "current.json", project.database)
            info = [mode._private(path) for path in files]
            pins = [(f.st_dev, f.st_ino, f.st_ctime_ns, f.st_mtime_ns, f.st_size) for f in info]
            return project, pins, info[-1]

        project, pins, original = metadata()
        data = read_local_regular_file(project.database, _HELD_BYTES, expected=original)
        digest = profile_recovery._held_image_digest(data)
        _require(digest != preview.original_database, "original journal still held")
        _inspect_applied_rows(data, project, source, plan, preview, deadline)
        ps._time_left(deadline)
        _require(read_local_regular_file(project.database, _HELD_BYTES, expected=original) == data
                 and metadata()[:2] == (project, pins), "applied journal changed during inspection")
        ps._time_left(deadline)
        return digest
    except (OSError, sqlite3.Error, TypeError, KeyError, ValueError, IndexError, AttributeError,
            ch.Refused, RecursionError, OverflowError) as exc:
        raise LifecycleError("unconfirmed applied journal, retain data") from exc
