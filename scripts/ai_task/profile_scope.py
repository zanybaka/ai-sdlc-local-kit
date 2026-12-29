
from __future__ import annotations

import math
import os
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from ai_task.project_mode import LifecycleError

if TYPE_CHECKING:
    from ai_task.profile_disk import _Observation
    from ai_task.profile_receipts import Ledger


@dataclass(frozen=True)
class Registration:
    """Opaque identities from protected storage, never paths supplied by the client."""

    project_id: str
    installation: str
    volume: str
    root: str
    common_git: str
    journal: str
    profile_version: int
    admission: int


@dataclass(frozen=True)
class Interval:
    registration: Registration
    nonce: str


@dataclass(frozen=True)
class Control:
    interval: Interval
    attached: bool
    installation_verified: bool
    registry_current: bool
    mode_matches: bool
    exclusive_since_reservation: bool
    handles_confined: bool


@dataclass(frozen=True)
class Revocation:
    interval: Interval
    exclusive_through_detach: bool
    writers_stopped: bool
    vms_stopped: bool
    flushed: bool
    channels_closed: bool
    handles_revoked: bool
    volume_detached: bool
    storage_sealed: bool


class _Operations(Protocol):
    pending: bool


class _Writes(Protocol):
    authorization: str | None

    def verify(self, *, closing: bool) -> None: ...

    def verify_retained(self, *, rechecked: bool) -> None: ...

    def writer_set(self, guest: dict, *, ended: bool = False, held: bool = False) -> str: ...


class _Observer(Protocol):
    def observe(self, nonce: str, deadline: float) -> Control:
        """Independently attest the entire interval. Any gap is permanent."""
        ...


class _Platform(_Observer, Protocol):
    """The installation owns enforcement across processes, including between calls."""

    def reserve(self, project_id: str, nonce: str, *, register: bool, deadline: float) -> Registration:
        """Lock before access. Persist an open interval or refuse, including on aliases.

        Registration requires a fresh closed root. An unresolved interval blocks
        all successors, even if its process lock disappears.
        """
        ...

    def attach(self, interval: Interval, deadline: float) -> None:
        """Recheck the reservation atomically and admit only the coordinator."""
        ...

    def revoke(self, nonce: str) -> Revocation:
        """Fence the interval even on partial attach or timeout. Use a bounded stop."""
        ...

    def finish(self, interval: Interval, deadline: float) -> bool:
        """Atomically confirm the sealed interval, mark closed and release the lock."""
        ...


def _trusted_profile_platform() -> _Platform:
    # No ordinary installation proves continuous isolation or independent revocation.
    raise LifecycleError("protected profile unavailable, retain data")


def _require(condition: bool, message: str) -> None:
    if condition is not True:
        raise LifecycleError(message)


def _time_left(deadline: float) -> None:
    _require(math.isfinite(deadline) and time.monotonic() < deadline, "profile deadline expired")


def _valid(binding: Registration, project_id: str) -> bool:
    return (
        type(binding) is Registration and binding.project_id == project_id
        and all(type(value) is str and value.strip() for value in (
            binding.project_id, binding.installation, binding.volume, binding.root,
            binding.common_git, binding.journal,
        ))
        and type(binding.profile_version) is int and binding.profile_version == 1
        and type(binding.admission) is int and binding.admission > 0
    )


def _matches(actual: Interval, expected: Interval) -> bool:
    # Dataclass equality alone accepts True for generation 1.
    return (type(actual) is Interval and type(actual.nonce) is str and actual == expected
            and _valid(actual.registration, expected.registration.project_id))


def _require_revocation(proof: Revocation, interval: Interval) -> None:
    _require(type(proof) is Revocation and _matches(proof.interval, interval)
             and proof.exclusive_through_detach is True
             and proof.writers_stopped is True and proof.vms_stopped is True
             and proof.flushed is True and proof.channels_closed is True
             and proof.handles_revoked is True and proof.volume_detached is True
             and proof.storage_sealed is True, "profile revocation unconfirmed")


_current: ContextVar[ProfileScope | None] = ContextVar("profile_owner", default=None)


class ProfileScope:
    """Lives across client exits. It grants no writer or cleanup permissions."""

    def __init__(self, platform: _Observer, interval: Interval, deadline: float):
        self._platform = platform
        self._interval = interval
        self._deadline = deadline
        self._pid = os.getpid()
        self._thread = threading.current_thread()
        self._ledger: Ledger | None = None
        self._operations: _Operations | None = None
        self._writes: _Writes | None = None
        self._disk: _Observation | None = None
        self._issuance: tuple[_Writes, str] | None = None
        self._issued_disk: _Observation | None = None
        self._active = False

    @property
    def admission(self) -> int:
        return self._interval.registration.admission

    def _owner(self) -> None:
        _require(self._pid == os.getpid() and self._thread is threading.current_thread()
                 and _current.get() is self, "foreign profile owner")

    def _observe(self, *, attached: bool) -> Control:
        _time_left(self._deadline)
        proof = self._platform.observe(self._interval.nonce, self._deadline)
        _require(type(proof) is Control and _matches(proof.interval, self._interval)
                 and proof.attached is attached and proof.installation_verified is True
                 and proof.registry_current is True and proof.mode_matches is True
                 and proof.exclusive_since_reservation is True and proof.handles_confined is True,
                 "profile isolation lost")
        _time_left(self._deadline)
        return proof

    def check(self, project_id: str, admission: int) -> str:
        """Return the continuity id only to this live owner before an effect."""
        self._owner()
        _require(self._active, "inactive profile")
        _require(type(project_id) is str and project_id == self._interval.registration.project_id
                 and type(admission) is int and admission == self.admission, "wrong profile request")
        self._checked_control()
        return self._interval.nonce

    def _checked_control(self, *, writer: _Writes | None = None) -> Control:
        self._owner()
        _require(self._active, "inactive profile")
        self._active = False
        if writer is not None:
            _require(writer is self._writes, "unregistered Git writer")
        elif self._writes is not None:
            self._writes.verify(closing=False)
        proof = self._observe(attached=True)
        self._active = True
        return proof

    def _verify_operations(self) -> None:
        self._owner()
        if self._writes is not None:
            self._writes.verify(closing=True)
            _time_left(self._deadline)
        if self._operations is not None:
            _require(self._operations.pending is False, "unconfirmed project operation")
        if self._ledger is not None:
            self._ledger.verify_closed()
            _time_left(self._deadline)

    def bind_receipts(self, ledger: Ledger) -> None:
        """One external ledger for the whole interval, including after a client loss."""
        self._owner()
        _require(self._active and (self._ledger is None or ledger is self._ledger), "profile ledger changed")
        self._ledger = ledger

    def track_pending(self, source: _Operations) -> None:
        self._owner()
        _require(self._active and self._ledger is not None and source.pending is False
                 and self._operations is None, "coordinator already registered or unresolved")
        self._operations = source

    def track_writes(self, source: _Writes) -> None:
        self._owner()
        _require(self._active and self._writes is None and self._disk is None
                 and self._issuance is None, "Git plan already registered")
        self._writes = source
        if source.authorization is not None:
            self._issuance = (source, source.authorization)

    def track_disk(self, observation: _Observation) -> None:
        from ai_task.profile_disk import _Observation

        self._owner()
        _require(self._active and self._disk is None and self._issued_disk is None and type(observation) is _Observation
                 and observation.pending and _matches(observation.interval, self._interval),
                 "unregistered or duplicate VM observation")
        self._disk = observation
        if self._issuance is not None:
            self._issued_disk = observation

    def _require_issuance(self, issuance, disk) -> None:
        _require(self._issuance is issuance and self._issued_disk is disk, "changed issuance binding")
        if issuance is None:
            _require(self._writes is None or self._writes.authorization is None, "unregistered issuance")
        else:
            writes, authorization = issuance
            _require(self._writes is writes and writes.authorization == authorization, "changed Git issuance")
            _require(disk is not None and disk is self._disk, "Git issuance lacks VM confirmation")

    def _stop(self, platform: _Platform) -> None:
        self._active = False
        self._owner()
        proof = platform.revoke(self._interval.nonce)
        _require(platform is self._platform, "foreign profile platform")
        _require_revocation(proof, self._interval)


def _validate_open(project_id: str, register: bool, deadline: float) -> None:
    _require(_current.get() is None and type(project_id) is str
             and re.fullmatch("[0-9a-f]{32}", project_id) is not None
             and type(register) is bool, "invalid profile request")
    _time_left(deadline)


@contextmanager
def open_profile(project_id: str, *, deadline: float, register: bool = False) -> Iterator[ProfileScope]:
    """Only the owner opens this context. A failed interval requires separate recovery."""
    _validate_open(project_id, register, deadline)
    with _open_on(_trusted_profile_platform(), project_id, deadline=deadline, register=register) as scope:
        yield scope


@contextmanager
def _open_on(platform: _Platform, project_id: str, *, deadline: float, register: bool,
             reserved: Callable[[Interval], None] | None = None,
             before_revoke: Callable[[], None] | None = None,
             before_finish: Callable[[Interval], None] | None = None,
             before_retained: Callable[[Interval], None] | None = None) -> Iterator[ProfileScope]:
    _require(_current.get() is None, "active profile owner")
    _time_left(deadline)
    nonce = secrets.token_hex(32)
    binding = platform.reserve(project_id, nonce, register=register, deadline=deadline)
    interval = Interval(binding, nonce)
    scope = ProfileScope(platform, interval, deadline)
    token = _current.set(scope)
    try:
        try:
            _require(_valid(binding, project_id), "invalid profile registration")
            scope._observe(attached=False)
            if reserved is not None:
                reserved(interval)
                scope._observe(attached=False)
            platform.attach(interval, deadline)
            scope._active = True
            scope.check(project_id, binding.admission)
            yield scope
            issuance, disk = scope._issuance, scope._issued_disk
            scope._require_issuance(issuance, disk)
            scope.check(project_id, binding.admission)
            if issuance is not None:
                disk._check_writers(ended=True, held=True)
                if before_retained is not None:
                    issuance[0].verify_retained(rechecked=False)
        finally:
            try:
                if before_revoke is not None:
                    before_revoke()
            finally:
                scope._stop(platform)
        _time_left(deadline)
        scope._require_issuance(issuance, disk)
        if issuance is not None:
            # The choice is fixed before revocation. A callback can record
            # a sealed readback, never convert a held run into a close.
            if before_retained is not None:
                scope._verify_operations()
                issuance[0].verify_retained(rechecked=False)
                _time_left(deadline)
                before_retained(interval)
                _time_left(deadline)
                scope._require_issuance(issuance, disk)
                scope._verify_operations()
                disk.require_rechecked(interval)
                issuance[0].verify_retained(rechecked=True)
                _time_left(deadline)
            raise LifecycleError("protected run held for independent revocation")
        scope._verify_operations()
        if before_finish is not None:
            before_finish(interval)
            _time_left(deadline)
        if scope._disk is not None:
            scope._disk.require_rechecked(interval)
            _time_left(deadline)
        if before_finish is not None:
            scope._verify_operations()
        scope._require_issuance(issuance, disk)
        _require(platform.finish(interval, deadline), "profile closure unconfirmed")
    finally:
        _current.reset(token)
