"""Fence v2 producers before preservation."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from ai_task.claude_attempt import _process
from ai_task.maintenance_budget import barrier_reserve
from ai_task.project_mode import (
    LifecycleError,
    Project,
    ordinary_waves,
    present,
    resolve_project,
)
from ai_task.resource_journal import (
    Journal,
    _encode,
    _number,
    _require_open,
    _row,
    canonical_json,
)
from ai_task.worktree_lock import (
    WorktreeMaintenanceBusy,
    WorktreeMaintenanceLease,
    worktree_maintenance_lock,
)

_CHANNELS = {
    "issue": ("files",),
    "publish": ("files",),
    "git": ("files", "pipes", "hooks", "descendants"),
    "in-session": ("files", "handoff"),
    "worker": ("files", "pipes", "descendants"),
}


@dataclass(frozen=True)
class Writer:
    session_id: str
    resource_id: str | None
    epoch: int
    kind: str
    owner: str
    group_id: str
    channels: str


@dataclass(frozen=True)
class _GitSession:
    writer: Writer
    root: Path
    thread: int = field(default_factory=threading.get_ident)
    children: list[tuple[int, int | None, str | None]] = field(default_factory=list)

    def check(self, root: Path) -> None:
        if (self.thread != threading.get_ident() or self.writer.owner != _identity(os.getpid())
                or self.root != root.resolve()):
            raise LifecycleError("foreign Git writer session")


_git_session: ContextVar[_GitSession | None] = ContextVar("git_session", default=None)


def _identity(pid: int) -> str:
    try:
        started = _process(pid).generation
    except (OSError, ValueError, AttributeError) as exc:
        raise LifecycleError("unverified writer process identity") from exc
    return _encode({"pid": pid, "started": started})


@contextmanager
def _transition(store: Journal, *, coordination: bool, deadline: float | None = None) -> Iterator[sqlite3.Connection]:
    from ai_task.issuance import state_lock_v2

    with state_lock_v2(store.project, indexed=store.indexed), store._transaction(
        coordination=coordination, deadline=deadline,
    ) as db:
        yield db


def require_writers_open(store: Journal) -> None:
    with store._transaction(write=False) as db:
        _require_open(db)


def wave_group(session_id: str) -> str:
    """Distinguish new ordinary registrations from legacy random group IDs."""
    return uuid.uuid5(uuid.UUID(hex=session_id), "ordinary-wave-v1").hex


def _register(store: Journal, resource_id: str | None, kind: str) -> Writer:
    if kind not in _CHANNELS:
        raise LifecycleError("unknown writer")
    sid = uuid.uuid4().hex
    ordinary = resource_id is None and kind in ("worker", "git") and ordinary_waves(store.project)
    writer = Writer(sid, resource_id, store.project.epoch, kind, _identity(os.getpid()),
                    wave_group(sid) if ordinary else uuid.uuid4().hex, canonical_json(_CHANNELS[kind]).decode())
    with _transition(store, coordination=False) as db:
        if resource_id is not None and not db.execute(
            "SELECT 1 FROM resources WHERE resource_id=? AND epoch=? AND status IN ('reserved','live')",
            (resource_id, writer.epoch),
        ).fetchone():
            raise LifecycleError("stale writer resource")
        db.execute("""INSERT INTO writer_sessions(session_id,resource_id,epoch,kind,owner,group_id,channels,phase)
                   VALUES(:session_id,:resource_id,:epoch,:kind,:owner,:group_id,:channels,'open')""", vars(writer))
    return writer


def _session(db: sqlite3.Connection, writer: Writer) -> sqlite3.Row:
    _number(writer.epoch)
    row = db.execute("SELECT * FROM writer_sessions WHERE session_id=?", (writer.session_id,)).fetchone()
    if not row or any(type(row[key]) is not type(value) or row[key] != value for key, value in vars(writer).items()):
        raise LifecycleError("writer identity changed")
    return row


def require_git_writer(root: Path) -> bool:
    """A copied context cannot lend authority to another process, thread or checkout."""
    project = resolve_project(root, check_state=False)
    if root.resolve() != project.root:
        raise LifecycleError("Git writer needs the project coordinator")
    if project.mode == "legacy":
        return False
    active = _git_session.get()
    if active is None:
        raise LifecycleError("Git writer session required")
    active.check(root)
    store = Journal(root)
    with store._transaction(write=False) as db:
        _require_open(db)
        if (store.project != project or active.writer.epoch != project.epoch
                or _session(db, active.writer)["phase"] != "open"):
            raise LifecycleError("stale Git writer session")
    return True


def record_git_process(root: Path, pid: int, *, expected: str | None = None) -> None:
    """Observe the group launched by Git's supervisor. This never authorizes signalling."""
    active = _git_session.get()
    if active is None:
        if expected is not None:
            raise LifecycleError("unbound external Git writer")
        return
    active.check(root)
    try:
        identity = _identity(pid)
        pgid = os.getpgid(pid)
        if identity != _identity(pid):
            identity, pgid = None, None
    except (OSError, LifecycleError):
        # A short-lived child may already have exited while its descendants still write.
        identity, pgid = None, None
    if expected is not None and (identity != expected or pgid != pid):
        raise LifecycleError("unknown external Git writer")
    # Git may still be writing its registration. Commit observations at the join.
    # A crash before then leaves the pre-launch session open and blocks preservation.
    active.children.append((pid, pgid, identity))


def _finish(store: Journal, writer: Writer, phase: str, git: _GitSession | None = None) -> None:
    if phase not in ("unknown", "closed"):
        raise LifecycleError("unsupported writer acknowledgement")
    if writer.owner != _identity(os.getpid()) or writer.epoch != store.project.epoch:
        raise LifecycleError("only the issuing process can acknowledge its writer")
    with _transition(store, coordination=True) as db:
        previous = _session(db, writer)["phase"]
        if previous == phase:
            return
        if previous != "open":
            raise LifecycleError("conflicting writer acknowledgement")
        if git is not None:
            db.executemany("INSERT INTO writer_processes VALUES(?,?,?,?)",
                           [(writer.session_id, *child) for child in git.children])
        db.execute("UPDATE writer_sessions SET phase=? WHERE session_id=?", (phase, writer.session_id))


def acknowledge_in_session(store: Journal, writer: Writer, *, closed_channels: tuple[str, ...]) -> None:
    """Only call after the issuing side has observed completion and flushed all channels."""
    if writer.kind != "in-session" or closed_channels != _CHANNELS["in-session"]:
        raise LifecycleError("missing in-session completion or channel acknowledgement")
    _finish(store, writer, "closed")


@contextmanager
def writer_session(store: Journal, resource_id: str | None, kind: str) -> Iterator[Writer]:
    """Caller owns maintenance. Commit before the first effect and release state for its duration."""
    writer = _register(store, resource_id, kind)
    git = _GitSession(writer, store.project.root) if kind == "git" else None
    token = _git_session.set(git) if git is not None else None
    phase = "unknown"
    try:
        yield writer
        if kind in ("issue", "publish"):
            phase = "closed"
    finally:
        if token is not None:
            _git_session.reset(token)
        # No PID means an explicit acknowledgement. Git may leave detached descendants.
        if kind != "in-session":
            _finish(store, writer, phase, git)


def _boot_seconds() -> int:
    import subprocess
    import sys

    if sys.platform != "darwin":
        raise LifecycleError("worker reboot reconciliation requires macOS")
    value = subprocess.check_output(
        ["/usr/sbin/sysctl", "-n", "kern.boottime"], timeout=3, env={"LC_ALL": "C"},
    )
    match = re.match(rb"\{ sec = ([0-9]+), usec = [0-9]+ \}", value)
    if not match or not 0 < int(match[1]) <= time.time():
        raise LifecycleError("unverified system boot time")
    return int(match[1])


def open_worker(db: sqlite3.Connection, project: Project) -> Writer | None:
    rows = db.execute("SELECT * FROM writer_sessions WHERE phase='open' LIMIT 2").fetchall()
    if (len(rows) != 1 or rows[0]["kind"] != "worker" or rows[0]["epoch"] != project.epoch
            or rows[0]["resource_id"] is not None
            or rows[0]["channels"] != canonical_json(_CHANNELS["worker"]).decode()
            or db.execute("SELECT 1 FROM writer_processes WHERE session_id=?", (rows[0]["session_id"],)).fetchone()):
        return None
    fields = dict(rows[0])
    del fields["phase"]
    return Writer(**fields)


def reconcile_worker(project: Project, session: str, deadline: float) -> dict:
    """Recover the missing finally after reboot. Never attest descendant exit."""
    from ai_task import issuance, runtime_state, wave_retirement

    if not re.fullmatch("[0-9a-f]{32}", session) or project.generation != 1 or project.profiled:
        raise LifecycleError("expected one ordinary v2 worker session")
    boot = _boot_seconds()
    with runtime_state.maintenance(project, timeout=0), issuance.state_lock_v2(project):
        if not wave_retirement.enabled(project):
            raise LifecycleError("expected an ordinary macOS worker during guaranteed downtime")
        store = Journal(project.root)
        if store.project != project:
            raise LifecycleError("stale worker project")
        state = runtime_state.project_view(runtime_state._snapshot(store).state)
        if state["leases"] or any(run.get("status") not in {"done", "stopped", "failed", "superseded",
                "dry_run", "backend_unusable", "needs_review"} for run in state["runs"].values()):
            raise LifecycleError("unfinished worker attempt")
        with store._transaction(deadline=deadline) as db:
            writer = open_worker(db, project)
            if writer is None or writer.session_id != session:
                raise LifecycleError("expected a single interrupted workflow worker")
            wave_retirement._finished(writer, ())
            owner = json.loads(writer.owner)
            if owner["pid"] == os.getpid() or owner["started"][0] >= boot or owner["started"][1] >= 1_000_000:
                raise LifecycleError("worker does not predate this boot")
            db.execute("UPDATE writer_sessions SET phase='unknown' WHERE session_id=?", (session,))
    return {"session": session, "phase": "unknown", "maintenance_hold": True}


def _status(db: sqlite3.Connection) -> dict:
    row = db.execute("SELECT * FROM writer_barrier WHERE id=1").fetchone()
    active = db.execute("SELECT COUNT(*) FROM writer_sessions WHERE phase NOT IN ('closed','stopped')").fetchone()[0]
    return dict(row, active=active)


def barrier_status(store: Journal) -> dict:
    """Diagnostic only. A durable phase cannot confer the live isolation lease."""
    from ai_task.writer_history import verified

    with store._transaction(write=False) as db:
        status = _status(db)
        receipts = verified(db, store.project)
        if receipts:
            status["historical"] = sum(len(plan["sessions"]) for plan in receipts.values())
        pending = db.execute("SELECT * FROM operations WHERE action IN ('retire-archives','retire-branches') AND phase='intent'").fetchone()
        if pending:
            from ai_task.archive_retirement import history
            from ai_task.issuance import _digest

            action = pending["action"]
            key = "pending_branch_plan" if action == "retire-branches" else "pending_archive_plan"
            status[key] = _digest(history(store.project, [_row(pending)], recovery=True, action=action)[2])
        return status


def _request(
    store: Journal, rid: str, owner: str, deadline: float | None, *, operation_id: str | None = None,
    epoch: int | None = None, revision: int | None = None,
) -> dict:
    with _transition(store, coordination=True, deadline=deadline) as db:
        resource = _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone())
        if resource["epoch"] != store.project.epoch or resource["status"] != "live" or not resource["identity"]:
            raise LifecycleError("barrier needs a live resource")
        current = _status(db)
        if current["phase"] == "open":
            _require_open(db)
            # These decisions require an open barrier to reconcile or clear.
            # Reject before the stop request, including paused-operation resume.
            if db.execute("SELECT 1 FROM acceptances WHERE phase='intent'").fetchone():
                raise LifecycleError("acceptance pending, retry original decision")
            if resource["kind"] in ("artifact", "worktree") and db.execute(
                "SELECT 1 FROM run_pins WHERE run=?", (resource["producer"],),
            ).fetchone():
                raise LifecycleError("run pinned")
            if db.execute("SELECT 1 FROM generation_queue WHERE resource_id=? AND blocked IS NOT NULL",
                          (rid,)).fetchone():
                raise LifecycleError("generation not eligible for a turn")
        if operation_id is not None:
            _number(epoch)
            _number(revision)
            if current["phase"] == "open":
                paused = db.execute("SELECT digest FROM paused_preservations WHERE operation_id=?",
                                    (operation_id,)).fetchone()
                if paused is None:
                    raise LifecycleError("unbound or stale preservation recovery")
                db.execute("""UPDATE writer_barrier SET phase='draining', resource_id=?, resource_revision=?,
                           owner=?, revision=revision+1, operation_id=?, operation_revision=?, operation_hash=?
                           WHERE id=1""", (rid, resource["revision"], owner, operation_id, revision, paused["digest"]))
                db.execute("DELETE FROM paused_preservations WHERE operation_id=?", (operation_id,))
                current = _status(db)
            if (operation_id, epoch, revision) != (current["operation_id"], current["epoch"], current["operation_revision"]):
                raise LifecycleError("unbound or stale preservation recovery")
            op = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone())
            _check_operation(current, op)
        elif epoch is not None or revision is not None:
            raise LifecycleError("missing preservation operation")
        if current["phase"] != "open":
            if (current["resource_id"], current["resource_revision"]) != (rid, resource["revision"]):
                raise LifecycleError("another resource owns the writer barrier")
            return current
        if db.execute("""SELECT 1 FROM operations JOIN paused_preservations USING(operation_id)
                      WHERE resource_id=?""", (rid,)).fetchone():
            raise LifecycleError("paused preservation requires exact recovery")
        db.execute("""UPDATE writer_barrier SET phase='draining', resource_id=?, resource_revision=?,
                   owner=?, revision=revision+1 WHERE id=1""", (rid, resource["revision"], owner))
        return _status(db)


@contextmanager
def _maintenance(project: Project, *, held: WorktreeMaintenanceLease | None = None) -> Iterator[None]:
    try:
        with worktree_maintenance_lock(project.root, held=held, create=False):
            yield
    except WorktreeMaintenanceBusy as exc:
        raise LifecycleError("writer barrier busy") from exc


def request_barrier(store: Journal, resource_id: str) -> dict:
    """Persist the stop request. Writers can still report completion while draining."""
    with _maintenance(store.project):
        return _request(store, resource_id, _identity(os.getpid()), None)


class Isolation(Protocol):
    """The host must account for the entire scope, including escaped descendants."""

    def exclusive(self) -> bool: ...

    def coordinator_absent(self, owner: str) -> bool: ...

    def revoked(self, writer: Writer, processes: tuple[dict, ...]) -> bool: ...


def _exclusive_access(
    project: Project, barrier: dict, deadline: float,
) -> AbstractContextManager[Isolation]:
    from contextlib import nullcontext

    from ai_task import mac_coordinator, wave_outputs, wave_retirement
    from ai_task.mac_isolation import _access

    if mac_coordinator.active():
        return mac_coordinator.release(project, barrier, deadline)
    window = wave_retirement.current(project, barrier["resource_id"])
    if window is None:
        window = wave_outputs.current(project, barrier["resource_id"])
    if window is not None:
        return nullcontext(window)
    return _access(project, barrier, deadline)


def _check_time(deadline: float) -> None:
    if not math.isfinite(deadline) or time.monotonic() >= deadline:
        raise LifecycleError("writer barrier deadline expired")


def _check_barrier(db: sqlite3.Connection, expected: dict) -> sqlite3.Row:
    resource = db.execute(
        """SELECT producer FROM resources WHERE resource_id=:resource_id AND epoch=:epoch
           AND revision=:resource_revision AND status='live'""", expected,
    ).fetchone()
    if not resource or canonical_json(_status(db)) != canonical_json(expected):
        raise LifecycleError("writer barrier changed, retry")
    return resource


def _change(
    store: Journal, expected: dict, phase: str, reason: str | None, deadline: float | None, *, owner: str | None = None,
) -> dict:
    with _transition(store, coordination=True, deadline=deadline) as db:
        _check_barrier(db, expected)
        db.execute("""UPDATE writer_barrier SET phase=?, reason=?, owner=COALESCE(?,owner),
                   revision=revision+1 WHERE id=1""", (phase, reason, owner))
        return _status(db)


def _external_groups(store: Journal, deadline: float, operation_id: str | None) -> list[tuple[Writer, tuple[dict, ...]]]:
    from ai_task.writer_history import verified

    groups = []
    with store._transaction(write=False, deadline=deadline) as db:
        verified(db, store.project)
        if (db.execute("""SELECT 1 FROM operations WHERE phase NOT IN ('confirmed','cancelled')
                       AND operation_id IS NOT ? AND operation_id NOT IN
                       (SELECT operation_id FROM paused_preservations) LIMIT 1""", (operation_id,)).fetchone()
                or db.execute("SELECT 1 FROM acceptances WHERE phase='intent'").fetchone()):
            raise LifecycleError("unreconciled operation")
        for item in db.execute("SELECT * FROM writer_sessions WHERE phase NOT IN ('closed','stopped')"):
            _check_time(deadline)
            row = dict(item)
            phase = row.pop("phase")
            writer = Writer(**row)
            if (phase != "unknown" or writer.kind not in ("git", "worker") or writer.epoch != store.project.epoch
                    or writer.channels != canonical_json(_CHANNELS[writer.kind]).decode()):
                raise LifecycleError("unconfirmed writers, retain data")
            children = db.execute("SELECT * FROM writer_processes WHERE session_id=?", (writer.session_id,))
            groups.append((writer, tuple(map(dict, children))))
    return groups


def _confirm_owner(previous: str, owner: str, lease: Isolation) -> None:
    if previous == owner:
        return
    try:
        identity = json.loads(previous)
        pid, started = identity["pid"], identity["started"]
    except (TypeError, KeyError, ValueError) as exc:
        raise LifecycleError("invalid coordinator identity") from exc
    if (type(pid) is not int or not 0 < pid < 2**31 or not isinstance(started, list) or not started
            or any(type(n) is not int or n < 0 for n in started)):
        raise LifecycleError("invalid coordinator identity")
    try:
        _identity(pid)
    except LifecycleError:
        # A failed lookup alone cannot distinguish absence from missing access.
        if lease.coordinator_absent(previous) is True:
            return
    raise LifecycleError("prior coordinator still present, PID reused or absence unverified")


def _check_operation(barrier: dict, op: dict) -> None:
    phase = op["phase"]
    steps = op["revision"] - op["expected_revision"]
    update = None if phase == "intent" else {
        "epoch": op["epoch"], "revision": op["revision"] - 1, "phase": phase, "status": None,
        "cursor": op["cursor"] if phase == "pending" else None,
        "receipt": op["receipt"], "identity": None, "protection": None,
    }
    if (op["operation_id"] != barrier["operation_id"] or op["action"] != "preserve"
            or op["resource_id"] != barrier["resource_id"] or op["epoch"] != barrier["epoch"]
            or op["expected_revision"] != barrier["resource_revision"]
            or op["revision"] != barrier["operation_revision"]
            or phase not in ("intent", "pending", "confirmed") or steps < 1
            or (phase == "intent") != (steps == 1)
            or (phase == "confirmed") != (op["receipt"] is not None)
            or (op["cursor"] is not None) != (phase == "pending" or steps > 2)
            or canonical_json(update) != canonical_json(op["last_update"])
            or hashlib.sha256(canonical_json(op)).hexdigest() != barrier["operation_hash"]):
        raise LifecycleError("conflicting preservation operation")


def _check_receipt(barrier: dict, producer: str, receipt: dict | None) -> None:
    if (not isinstance(receipt, dict) or receipt.get("owner") != producer
            or type(receipt.get("epoch")) is not int or receipt["epoch"] != barrier["epoch"]
            or receipt.get("resource_id") != barrier["resource_id"]
            or receipt.get("operation_id") != barrier["operation_id"]
            or not isinstance(receipt.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", receipt["sha256"])):
        raise LifecycleError("invalid preservation receipt")


_current_grant: ContextVar[Preservation | None] = ContextVar("preservation", default=None)


class Preservation:
    """Authority for a single operation while the coordinator holds the live lease."""

    def __init__(self, store: Journal, barrier: dict, lease: Isolation, deadline: float):
        self._store = store
        self._barrier = barrier
        self._lease = lease
        self._deadline = deadline
        self._thread = threading.get_ident()
        self._active = True
        self._confirmed: bytes | None = None
        self.confirmed_receipt: dict | None = None
        self._release: tuple[str, str] | None = None
        self._paused = False
        self._observed: tuple[tuple[Writer, tuple[dict, ...]], ...] = ()
        self.generation_release = False

    def continuity(self) -> str:
        """A host must attest continuous control across calls. No on-disk substitute."""
        self._check()
        attest = getattr(self._lease, "continuity", None)
        token = attest() if callable(attest) else None
        if not isinstance(token, str) or not token.strip() or len(token) > 256:
            raise LifecycleError("unverified isolation continuity")
        return token

    def require_release(self, store: Journal, rid: str) -> None:
        """Preserving bytes alone never authorizes removing the source."""
        self._check()
        permits = getattr(self._lease, "authorizes_release", None)
        if (store is not self._store or rid != self._barrier["resource_id"]
                or not callable(permits) or permits(rid) is not True):
            raise LifecycleError("release requires explicit isolated control")
        token = self.continuity()
        with store._transaction(write=False, deadline=self._deadline) as db:
            _check_barrier(db, self._barrier)
            row = db.execute("SELECT kind FROM resources WHERE resource_id=?", (rid,)).fetchone()
            if (row["kind"] not in ("artifact", "worktree", "project-output")
                    or db.execute("SELECT 1 FROM output_heads WHERE current=? OR pending=?", (rid, rid)).fetchone()):
                raise LifecycleError("protected resource")
            if row["kind"] != "worktree" and not db.execute(
                "SELECT 1 FROM generation_queue WHERE resource_id=? AND blocked IS NULL", (rid,),
            ).fetchone():
                raise LifecycleError("generation not eligible for a turn")
            if row["kind"] != "project-output" and db.execute(
                "SELECT 1 FROM run_pins JOIN resources ON producer=run WHERE resource_id=?", (rid,),
            ).fetchone():
                raise LifecycleError("run pinned")
            if self._barrier["operation_id"] is not None:
                op = self._operation(db, self._barrier["operation_id"], self._barrier["epoch"],
                                     self._barrier["operation_revision"])
                if op["preconditions"].get("continuity") != token:
                    raise LifecycleError("isolation continuity changed")
        if self._release not in (None, (row["kind"], token)):
            raise LifecycleError("release authority changed")
        self._release = row["kind"], token

    def _release_boundary(self) -> None:
        if self._release is None:
            raise LifecycleError("release was never admitted")
        self.require_release(self._store, self._barrier["resource_id"])

    def _check_absence(self) -> None:
        row = self._store.resource(self._barrier["resource_id"])
        if present(self._store.project.root / row["path"]):
            raise LifecycleError("release target still present")

    def pause(self, operation_id: str, *, epoch: int, revision: int) -> None:
        """Yield only between reconciled generation batches, never mid-effect."""
        self._release_boundary()
        with self._step() as (db, _):
            op = self._operation(db, operation_id, epoch, revision)
            if (op["phase"] != "pending" or self._release[0] == "worktree"
                    or not op["cursor"] or op["cursor"].get("pending") is not None):
                raise LifecycleError("unsafe preservation pause")
            self._confirmed = canonical_json(op)
            self._paused = True

    def _check(self) -> None:
        _check_time(self._deadline)
        if (not self._active or _current_grant.get() is not self or self._barrier["phase"] != "sealed"
                or self._thread != threading.get_ident()
                or self._barrier["owner"] != _identity(os.getpid()) or self._lease.exclusive() is not True):
            raise LifecycleError("writer isolation lost")
        _check_time(self._deadline)

    @contextmanager
    def _step(self) -> Iterator[tuple[sqlite3.Connection, str]]:
        self._check()
        with _transition(self._store, coordination=True, deadline=self._deadline) as db:
            producer = _check_barrier(db, self._barrier)["producer"]
            yield db, producer
            updated = _status(db)
        self._barrier = updated

    def _bind(self, db: sqlite3.Connection, op: dict) -> None:
        digest = hashlib.sha256(canonical_json(op)).hexdigest()
        db.execute("""UPDATE writer_barrier SET operation_id=?, operation_revision=?, operation_hash=?,
                   revision=revision+1 WHERE id=1""", (op["operation_id"], op["revision"], digest))
        _check_operation(_status(db), op)

    def begin(self, version: int, *, epoch: int, revision: int, preconditions: dict) -> dict:
        with self._step() as (db, _):
            if self._barrier["operation_id"] is not None or revision != self._barrier["resource_revision"]:
                raise LifecycleError("preservation already started or stale resource revision")
            op = self._store._begin(db, self._barrier["resource_id"], "preserve", version,
                                    epoch=epoch, revision=revision, preconditions=preconditions)
            if op["phase"] != "intent" or op["revision"] != revision + 1:
                raise LifecycleError("expected a fresh preservation intent")
            self._bind(db, op)
            return op

    def _operation(self, db: sqlite3.Connection, operation_id: str, epoch: int, revision: int) -> dict:
        _number(epoch)
        _number(revision)
        op = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (operation_id,)).fetchone())
        _check_operation(self._barrier, op)
        if (op["epoch"], op["revision"]) != (epoch, revision):
            raise LifecycleError("stale preservation epoch or revision")
        return op

    def advance(
        self, operation_id: str, *, epoch: int, revision: int, phase: str,
        cursor: dict | None = None, receipt: dict | None = None,
    ) -> dict:
        with self._step() as (db, producer):
            op = self._operation(db, operation_id, epoch, revision)
            if phase == "confirmed":
                if cursor is not None:
                    raise LifecycleError("unexpected cursor at preservation confirmation")
                _check_receipt(self._barrier, producer, receipt)
            elif phase != "pending" or receipt is not None:
                raise LifecycleError("unsupported preservation transition")
            updated = self._store._advance(db, operation_id, epoch=epoch, revision=revision, phase=phase,
                                           cursor=cursor, receipt=receipt, expected_operation=op)
            self._bind(db, updated)
        if phase == "confirmed":
            self.confirmed_receipt = updated["receipt"]
        return updated

    def complete(self, operation_id: str, *, epoch: int, revision: int, receipt: dict) -> None:
        """Supply the producer's independent readback. Reopen only on a clean exit."""
        if isinstance(receipt, dict) and "released" in receipt:
            self._release_boundary()
            if receipt["released"] is not True or receipt.get("kind") != self._release[0]:
                raise LifecycleError("conflicting release receipt")
            self._check_absence()
        with self._step() as (db, producer):
            op = self._operation(db, operation_id, epoch, revision)
            _check_receipt(self._barrier, producer, receipt)
            if op["phase"] != "confirmed" or canonical_json(op["receipt"]) != canonical_json(receipt):
                raise LifecycleError("preservation receipt differs from operation")
            confirmed = canonical_json(op)
        self._confirmed = confirmed

    def _verify_handoff(self) -> None:
        """Release requires a host fence outliving the individual writer session."""
        final = Preservation(self._store, self._barrier, self._lease, self._deadline)
        final._release = self._release
        token = _current_grant.set(final)
        try:
            final._release_boundary()
            if not self._paused:
                final._check_absence()
                if self._release[0] == "worktree":
                    from ai_task.tree_release import verify_retirement

                    verify_retirement(final)
                elif self.generation_release:
                    from ai_task.generation_release import verify_retirement

                    verify_retirement(final)
                final._release_boundary()
        finally:
            final._active = False
            _current_grant.reset(token)

    def _reopen_after_exit(self) -> None:
        """Maintenance is held until the host's continuous fence and receipt are checked."""
        state = self._barrier
        _check_time(self._deadline)
        if (self._active or self._thread != threading.get_ident()
                or state["owner"] != _identity(os.getpid()) or state["phase"] != "sealed"):
            raise LifecycleError("unverified preservation owner")
        stopped = []
        if self._release is not None:
            self._verify_handoff()
            # A temporary loss of access proves nothing about the next interval.
            # Require a separate, final host attestation for this exact group.
            terminal = getattr(self._lease, "permanently_stopped", None)
            if not self._paused and callable(terminal):
                for writer, observations in self._observed:
                    _check_time(self._deadline)
                    if terminal(writer, tuple(map(dict, observations))) is True:
                        stopped.append((writer, observations))
        with _transition(self._store, coordination=True, deadline=self._deadline) as db:
            producer = _check_barrier(db, state)["producer"]
            op = self._operation(db, state["operation_id"], state["epoch"], state["operation_revision"])
            if canonical_json(op) != self._confirmed:
                raise LifecycleError("preservation changed before reopening")
            if self._paused:
                db.execute("INSERT INTO paused_preservations VALUES(?,?,?)",
                           (op["operation_id"], state["operation_hash"], state["owner"]))
            else:
                _check_receipt(state, producer, op["receipt"])
                if op["receipt"].get("released") is True:
                    for writer, observations in stopped:
                        session = _session(db, writer)
                        rows = db.execute("SELECT * FROM writer_processes WHERE session_id=?", (writer.session_id,))
                        if session["phase"] != "unknown" or tuple(map(dict, rows)) != observations:
                            raise LifecycleError("writer changed since revocation")
                        db.execute("UPDATE writer_sessions SET phase='stopped' WHERE session_id=?", (writer.session_id,))
                if op["receipt"].get("released") is True and db.execute(
                    """UPDATE resources SET status='released', revision=revision+1, ready=0
                                  WHERE resource_id=:resource_id AND epoch=:epoch AND revision=:resource_revision
                                  AND status='live' AND kind=:kind AND NOT EXISTS
                                  (SELECT 1 FROM output_heads WHERE current=:resource_id OR pending=:resource_id)""",
                    dict(state, kind=op["receipt"]["kind"]),
                ).rowcount != 1:
                    raise LifecycleError("lost release binding")
                if op["receipt"].get("released") is True and op["receipt"]["kind"] != "worktree":
                    from ai_task.generation_queue import retire

                    retire(db, state["resource_id"], op["receipt"]["kind"], producer)
            db.execute("""UPDATE writer_barrier SET phase='open', revision=revision+1, reason=NULL,
                       owner=NULL, resource_id=NULL, resource_revision=NULL, operation_id=NULL,
                       operation_revision=NULL, operation_hash=NULL WHERE id=1""")
            updated = _status(db)
        self._barrier = updated


@contextmanager
def seal_for_preservation(
    store: Journal, resource_id: str, *, deadline: float, operation_id: str | None = None,
    epoch: int | None = None, revision: int | None = None, generation_release: bool = False,
    held: WorktreeMaintenanceLease | None = None,
) -> Iterator[Preservation]:
    """A recovery must name the exact durable operation, epoch and current revision."""
    _check_time(deadline)
    with _maintenance(store.project, held=held), barrier_reserve(store.project.database) as surrender:
        if generation_release:
            from ai_task.generation_guard import check_retention
            from ai_task.issuance import state_lock_v2
            from ai_task.run_acceptance import authorize_generation

            with state_lock_v2(store.project, indexed=store.indexed):
                row = store.resource(resource_id)
                authorize_generation(store, row)
                check_retention(store, row)
                _check_time(deadline)
        owner = _identity(os.getpid())
        barrier = _request(store, resource_id, owner, deadline, operation_id=operation_id, epoch=epoch, revision=revision)
        if operation_id is None:
            if barrier["operation_id"] is not None:
                raise LifecycleError("interrupted preservation requires reconciliation")
            if barrier["phase"] == "sealed":
                # The deadline may have expired between acquiring the grant
                # and binding the first intent. A retry still has to re-prove
                # exclusivity, prior-owner absence and all writer revocations.
                with store._transaction(write=False, deadline=deadline) as db:
                    _check_barrier(db, barrier)
                    if db.execute("""SELECT 1 FROM operations WHERE resource_id=?
                                  AND action='preserve' LIMIT 1""", (resource_id,)).fetchone():
                        raise LifecycleError("interrupted preservation requires reconciliation")
        if barrier["owner"] == owner:
            barrier = _change(store, barrier, "held", "writer revocation unconfirmed", deadline)
        groups = _external_groups(store, deadline, operation_id)
        _check_time(deadline)
        grant = None
        finished = False
        try:
            with _exclusive_access(store.project, barrier, deadline) as lease:
                _check_time(deadline)
                _confirm_owner(barrier["owner"], owner, lease)
                for writer, observations in groups:
                    _check_time(deadline)
                    if lease.revoked(writer, tuple(map(dict, observations))) is not True:
                        raise LifecycleError("unconfirmed writers, retain data")
                if lease.exclusive() is not True:
                    raise LifecycleError("exclusive writer isolation unavailable")
                barrier = _change(store, barrier, "sealed", None, deadline, owner=owner)
                grant = Preservation(store, barrier, lease, deadline)
                grant._observed = tuple(groups)
                grant.generation_release = generation_release
                token = _current_grant.set(grant)
                try:
                    grant._check()
                    yield grant
                    grant._check()
                    if grant._confirmed is not None and grant._release is not None:
                        grant._release_boundary()
                        if not grant._paused:
                            grant._check_absence()
                    finished = True
                finally:
                    grant._active = False
                    _current_grant.reset(token)
            if not finished:
                raise LifecycleError("profile suppressed a preservation failure")
            if grant._confirmed is not None:
                grant._reopen_after_exit()
        finally:
            if grant is not None:
                from ai_task.mac_coordinator import finish_handoff

                finish_handoff(grant._lease)
            if grant is not None and grant._barrier["phase"] != "open":
                # Even an expired caller must surrender the grant. Never wait for another writer.
                with surrender():
                    release = Journal(store.source, timeout=0, indexed=store.indexed)
                    if release.project != store.project:
                        raise LifecycleError("binding changed during preservation")
                    _change(release, grant._barrier, "held", "isolation ended", None)
