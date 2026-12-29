"""The public installation has no source witness. A test supplies it separately
from the simulated profile and coordinator on a disposable Git checkout.
"""

from __future__ import annotations

import json
import math
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from ai_task import (
    mac_coordinator,
    migration,
    migration_commands,
    migration_plan,
    project_mode,
    state_index,
    v2_commands,
)
from ai_task.profile_cli import Command
from ai_task.profile_receipts import Ledger
from ai_task.profile_scope import ProfileScope
from ai_task.project_mode import (
    LifecycleError,
    Project,
    _identity,
    present,
    resolve_project,
)


@dataclass(frozen=True)
class Source:
    project: str
    admission: int
    interval: str
    lease: str
    root: tuple[str, ...]
    common_git: tuple[str, ...]
    original: bool
    all_checkouts: bool
    exclusive_since_capture: bool
    no_prior_handles: bool
    old_writers_excluded: bool


_current: ContextVar[migration._Session | None] = ContextVar("profile_transition", default=None)
_authorized: ContextVar[migration._Profile | None] = ContextVar("profile_transition_request", default=None)


@dataclass
class _Effect:
    session: migration._Session
    owner: Transition
    request: Command
    action: str
    issuing: Project | None = None
    consumed: bool = False
    active: bool = True


_effect: ContextVar[_Effect | None] = ContextVar("profile_transition_effect", default=None)


def _source(root: Path) -> Source:
    raise LifecycleError("legacy source exclusion unavailable, retain both versions")


def _require(ok: bool, reason: str = "unverified transition, retain both versions") -> None:
    if ok is not True:
        raise LifecycleError(reason)


def check_profile(root: Path, project: str) -> None:
    """A profiled v2 marker requires its active, locked transition even if the control files vanished."""
    session = _current.get()
    _require(session is not None and session.root == root and session.profile is not None
             and session.profile is _authorized.get() and session.profile.project == project,
             "inactive migration profile")
    session.verify()


def require_effect(session: migration._Session, *actions: str) -> _Effect:
    """An active reader or a stale copy of its context cannot publish a phase."""
    effect = _effect.get()
    _require(effect is not None and effect.active and not effect.owner.polling
             and effect.session is session is _current.get() and session.profile is not None
             and session.profile is _authorized.get() and effect.action in actions, "inactive transition effect")
    request, ledger = effect.request, effect.owner.ledger
    name = request.operation + ".intent"
    _require(ledger.pending and ledger._guard_fd is not None and next(reversed(ledger.pins), None) == name
             and request.operation == session.profile.operation and request.digest().hex() == session.profile.body,
             "missing transition intent")
    ledger._verify(ledger._guard_fd)
    binding = json.loads(ledger.pins[name][2])["binding"]
    _require(binding == {"request": request.body(), "continuity": ledger.continuity,
                         "digest": session.profile.body}, "wrong transition intent")
    return effect


def _arguments(effect: _Effect, args) -> None:
    expected = vars(effect.request.parse_args())
    actual = vars(args)
    _require(actual.keys() == expected.keys()
             and all(type(actual[key]) is type(value) and actual[key] == value for key, value in expected.items()),
             "dry run arguments changed")


@contextmanager
def issuing(session: migration._Session, project: Project, args):
    effect = require_effect(session, "write")
    _require(effect.issuing is None and not effect.consumed and session.record["phase"] == "writing"
             and project.profiled and project.generation == 2 and project.project_id == effect.request.project)
    _arguments(effect, args)
    effect.issuing = project
    try:
        yield
        _require(effect.consumed, "missing dry run")
    finally:
        effect.issuing = None


def require_write(project: Project, *, args=None) -> None:
    session = _current.get()
    _require(session is not None, "inactive transition writer")
    effect = require_effect(session, "write")
    _require(effect.issuing == project and session.record["phase"] == "writing", "inactive dry run")
    if args is not None:
        _require(not effect.consumed, "repeated dry run")
        _arguments(effect, args)
        effect.consumed = True
    _require(effect.consumed, "dry run has not started")
    session.verify()


def require_request(root: Path, profile: migration._Profile | None) -> None:
    """Do not let the older coordinator enter before the first profile intent exists."""
    _require(profile is not None and profile is _authorized.get() and mac_coordinator.require(root).root == root,
             "profile request required")
    profile.check()


def _roots(root: Path, owner: ProfileScope) -> tuple[tuple[str, ...], tuple[str, ...]]:
    registration = owner._interval.registration
    common = root / ".git"
    _require(root.resolve(strict=True) == root and common.resolve(strict=True) == common)
    keys = _identity(root), _identity(common)
    _require((registration.root, registration.common_git) == tuple(map(migration._digest, keys)),
             "wrong registered migration root")
    return tuple(keys[0]), tuple(keys[1])


def _revision(project: Project) -> int:
    if project.mode == "legacy":
        return 0
    revision = state_index.snapshot(project).state.get("lifecycle_revision", 0)
    _require(type(revision) is int and revision >= 0)
    return revision


def _retained(session: migration._Session, name: str) -> None:
    backup = session.snapshot(name == "v2")
    _require(session.files(session.control / ("saved-" + name)) == session.files(backup / ".ai-task"))
    if name == "v2":
        _require(migration._text(session.control / "saved-guard") == session.record["binding"])


def _evidence(session: migration._Session, project: Project) -> dict:
    return {"phase": session.record["phase"], "progress": migration._digest(session.record),
            "project": v2_commands._identity(project), "live": migration._digest(session.files(session.root))}


class Transition:
    """The owner selects the project and two independent intervals before parsing commands."""

    def __init__(self, root: Path, project: str, scope: ProfileScope, ledger: Ledger, *, deadline: float):
        self.root = root
        self.scope = scope
        self.ledger = ledger
        self.deadline = deadline
        _require(type(scope) is ProfileScope and type(ledger) is Ledger
                 and math.isfinite(deadline) and time.monotonic() < deadline)
        interval = scope.check(project, scope.admission)
        keys = _roots(root, scope)
        ledger.require_binding(root, project, scope.admission, interval)
        self.coordinator = mac_coordinator.require(root)
        lease = self.coordinator.continuity(root)
        self.binding = Source(project, scope.admission, interval, lease, *keys, True, True, True, True, True)
        self.pending = False
        self.polling = False
        self.lock = threading.Lock()
        scope.track_pending(self)

    def check(self, request: Command) -> None:
        expected = self.binding
        _require(type(request) is Command and request.epoch == 1 and request.project == expected.project
                 and request.admission == expected.admission and time.monotonic() < self.deadline,
                 "incorrect profile transition request")
        _require(not self.pending, "migration isolation history lost")
        self.pending = True
        self.ledger.require_binding(self.root, request.project, request.admission, expected.interval)
        _require(mac_coordinator.require(self.root) is self.coordinator
                 and self.coordinator.continuity(self.root) == expected.lease,
                 "migration isolation history lost")
        source = _source(self.root)
        _require(type(source) is Source and type(source.admission) is int and source == expected
                 and source.original is True and source.all_checkouts is True
                 and source.exclusive_since_capture is True and source.no_prior_handles is True
                 and source.old_writers_excluded is True
                 and _roots(self.root, self.scope) == (expected.root, expected.common_git)
                 and time.monotonic() < self.deadline,
                 "legacy source exclusion unconfirmed")
        self.pending = False

    def _outside(self, check_channel):
        _require(not self.polling, "nested transition callback")
        self.polling = True
        try:
            with ExitStack() as stack:
                for key in (_current, _authorized, _effect, project_mode._transition_access):
                    stack.callback(key.reset, key.set(None))
                check_channel()
        finally:
            self.polling = False

    def dispatch(self, request: Command, check_channel: Callable[[], None]) -> dict:
        _require(self.lock.acquire(blocking=False), "profile transition busy")
        try:
            result = self._dispatch(request, check_channel)
            self._outside(check_channel)
            self.check(request)
            return result
        finally:
            self.lock.release()

    def _dispatch(self, request, check_channel):
        terminal = None
        session = None

        def check():
            _require(not self.polling, "inactive transition callback")
            # Once the terminal phase is durable, the owner must independently
            # finish verification even if there is no client to acknowledge it.
            if (session is None or terminal is None or session.record.get("phase") != terminal
                    or session.record.get("operation") != request.operation):
                self._outside(check_channel)
            self.check(request)

        check()
        args = request.parse_args()
        action = args.action if args.command == "lifecycle" else None
        if self.ledger.pins and not present(self.root / migration._CONTROL):
            self.pending = True
            raise LifecycleError("transition metadata lost")
        if action == "migrate" and not args.apply:
            self.ledger.available(request)
            _require(request.revision == 0, "stale legacy revision")
            result = (migration_commands._configured_plan(self.root, self.deadline) if args.from_config
                      else migration.preview(self.root, deadline=self.deadline))
            check()
            return result
        if action == "status" and not present(self.root / migration._CONTROL):
            self.ledger.available(request)
            project = resolve_project(self.root, strict_registration=True)
            _require(project.mode == "legacy" and request.revision == 0)
            check()
            return v2_commands._identity(project)
        if args.command == "run":
            migration_commands._run_options(args)
            _require(args.dry_run is True)
            action = "write"
        _require(action in ("status", "migrate", "write", "rollback"), "unsupported transition command")

        ledger = migration._digest([self.binding.interval, self.ledger.directory])
        profile = migration._Profile(request.project, request.admission, ledger, request.operation,
                                     request.digest().hex(), check)
        with ExitStack() as stack:
            # Ledger.run checks the operation id before opening either project
            # version. Keep one migration lock through the published result.
            def acquire():
                nonlocal session
                if session is None:
                    stack.callback(_authorized.reset, _authorized.set(profile))
                    session = stack.enter_context(migration._locked(self.root, self.deadline, profile=profile))
                    stack.callback(_current.reset, _current.set(session))

            def last(*, reading=False):
                verified = False
                try:
                    acquire()
                    phase = session.record.get("phase")
                    _require(phase in ("migrated", "written", "returned"))
                    project = session.validate(phase == "returned")
                    _retained(session, "legacy")
                    if phase == "returned":
                        _retained(session, "v2")
                    evidence = _evidence(session, project)
                    previous = self.ledger.latest if reading else self.ledger.previous
                    _require(previous(session.record["operation"]) == evidence,
                             "previous transition unconfirmed")
                    verified = True
                    return project, evidence
                finally:
                    if not verified:
                        self.pending = True

            if action == "status":
                self.ledger.available(request)
                project, _ = last(reading=True)
                _require(_revision(project) == request.revision)
                check()
                return v2_commands._identity(project)

            def before():
                if action == "migrate":
                    acquire()
                    _require(not session.record and not self.ledger.pins and request.revision == 0,
                             "expected fresh legacy source")
                    plan = migration_plan.plan(self.root, deadline=self.deadline)
                    _require(not plan["blockers"] and args.apply == plan["plan_id"],
                             "blocked or stale migration plan")
                    return {"owner": session.owner, "mode": "legacy", "plan_id": args.apply,
                            "source": migration._digest(plan["manifest"])}
                _require(bool(self.ledger.pins), "expected migrated project")
                project, evidence = last()
                phases = ("migrated",) if action == "write" else ("migrated", "written")
                _require(session.record.get("phase") in phases, "transition needs recovery")
                _require(_revision(project) == request.revision, "stale transition revision")
                return {"owner": session.owner, "mode": "v2", "plan_id": session.record["plan"],
                        "source": session.record["source"], "binding": migration._digest(project.binding),
                        "live": evidence["live"], "progress": evidence["progress"]}

            def effect():
                nonlocal terminal
                terminal = {"migrate": "migrated", "write": "written", "rollback": "returned"}[action]
                permit = _Effect(session, self, request, action)
                token = _effect.set(permit)
                try:
                    if action == "write":
                        return session.first_write(args)
                    project = session.apply(args.apply) if action == "migrate" else session.rollback()
                    return v2_commands._identity(project)
                finally:
                    permit.active = False
                    _effect.reset(token)

            def confirm(initial):
                if not self.ledger.pending:
                    last()
                progress = session.record
                phase = {"migrate": "migrated", "write": "written", "rollback": "returned"}[action]
                _require(progress.get("phase") == phase and initial["owner"] == session.owner
                         and progress["operation"] == request.operation and progress["body"] == profile.body
                         and initial["plan_id"] == progress["plan"] and initial["source"] == progress["source"])
                project = session.validate(action == "rollback")
                _retained(session, "legacy")
                if action != "migrate":
                    _require(initial["binding"] == migration._digest(progress["binding"]))
                if action == "rollback":
                    _require(initial["live"] == progress["reverse"])
                    _retained(session, "v2")
                if action == "write":
                    state = state_index.snapshot(project).state
                    run = state["runs"][args.run_id]
                    _require(run["task_id"] == args.task and run["status"] == "dry_run"
                             and run["revision"] == _revision(project) == request.revision + 1)
                return _evidence(session, project)

            return self.ledger.run(request, check=check, before=before, effect=effect, confirm=confirm)
