"""Only the trusted installer can pin this directory, exclude untrusted writers
and attest the latest state across restarts. No native authority is selected.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import BinaryIO, Protocol

from ai_task import profile_scope as ps
from ai_task.local_storage import read_local_regular_file
from ai_task.project_mode import LifecycleError, _private, present
from ai_task.publication import _rename_exclusive
from ai_task.resource_journal import canonical_json

_MAX_RECORD = 1 << 20  # Per immutable file, including any close acknowledgement.


@dataclass(frozen=True)
class Anchor:
    registration: ps.Registration
    directory: tuple[int, int]
    phase: str = "fresh"
    nonce: str = ""
    file: tuple[int, int] | None = None
    confirmation: str = ""
    first_admission: int = 0
    history: str = ""
    confirmation_file: tuple[int, int] | None = None

    @property
    def name(self) -> str:
        return f"{self.registration.admission}.{self.phase}"

    @classmethod
    def from_dict(cls, data: dict) -> Anchor:
        """Decode the installed authority's pin without supplying missing history."""
        _require(type(data) is dict and "phase" in data)
        try:
            values = dict(data)
            values["registration"] = ps.Registration(**data["registration"])
            for name in ("directory", "file", "confirmation_file"):
                if data.get(name) is not None:
                    _require(type(data[name]) in (list, tuple))
                    values[name] = tuple(data[name])
            pin = cls(**values)
        except (KeyError, TypeError) as exc:
            raise LifecycleError("invalid registry pin") from exc
        _check_pin(pin, pin.registration.project_id)
        return pin


class Authority(Protocol):
    """Independent protection is mandatory. Never derive a pin from this slot."""

    def verify(self, project_id: str, deadline: float) -> Anchor:
        """Check installation, exclusive project binding, storage and external latest pin.

        Only attest fresh for a new private slot and a new sealed root. After
        closure, verify versions, barriers and unresolved operations before reuse.
        """
        ...

    def publish(self, previous: Anchor, current: Anchor, deadline: float) -> bool:
        """Compare and persist the new external pin atomically or refuse.

        The open pin forbids competing attachments across aliases. Advancing
        to closed requires independent confirmation of revocation and sealing.
        """
        ...

    def observe(self, nonce: str, deadline: float) -> ps.Control: ...
    def attach(self, interval: ps.Interval, deadline: float) -> None: ...
    def revoke(self, nonce: str) -> ps.Revocation: ...


def _require(ok: bool, message: str = "profile registry mismatch, retain data") -> None:
    if ok is not True:
        raise LifecycleError(message)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _pair(value) -> bool:
    return type(value) is tuple and len(value) == 2 and all(type(v) is int and v >= 0 for v in value)


def _check_pin(pin: Anchor, project_id: str) -> None:
    _require(type(pin) is Anchor and ps._valid(pin.registration, project_id)
             and _pair(pin.directory) and type(pin.nonce) is str and type(pin.phase) is str
             and type(pin.confirmation) is str and type(pin.first_admission) is int and type(pin.history) is str)
    if pin.phase == "closed":
        _require(re.fullmatch("[0-9a-f]{64}", pin.confirmation) is not None and _pair(pin.confirmation_file))
    else:
        _require(pin.confirmation == "" and pin.confirmation_file is None)
    if pin.phase == "fresh":
        _require(not pin.nonce and pin.file is None and pin.first_admission == 0 and not pin.history)
    else:
        _require(pin.phase in ("open", "closed") and _pair(pin.file)
                 and 1 <= pin.first_admission <= pin.registration.admission
                 and re.fullmatch("[0-9a-f]{64}", pin.history) is not None
                 and re.fullmatch("[0-9a-f]{64}", pin.nonce) is not None)


def _commitment(pin: Anchor, proof: bytes) -> str:
    # Reading the published pin must not suffice to reconstruct a lost reply.
    body = canonical_json(asdict(replace(pin, confirmation="")))
    return hashlib.sha256(b"profile-close-v1\0" + proof + body).hexdigest()


def _genesis(pin: Anchor, first: int) -> str:
    fresh = Anchor(replace(pin.registration, admission=first), pin.directory)
    return hashlib.sha256(b"profile-history-v1\0" + canonical_json(asdict(fresh))).hexdigest()


def _extend(history: str, name: str, info: os.stat_result, data: bytes) -> str:
    header = canonical_json([history, name, _identity(info), info.st_ctime_ns])
    return hashlib.sha256(header + b"\0" + data).hexdigest()


@contextmanager
def _storage_errors() -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError) as exc:
        raise LifecycleError("profile registry busy or unavailable, retain data") from exc


class _Registry:
    """Keep the owner lock across reservation, access checks and revocation."""

    def __init__(self, directory: Path, fd: int, authority: Authority):
        self.directory = directory
        self.fd = fd
        self.authority = authority
        self.owner = os.getpid(), threading.current_thread()
        self.pin: Anchor | None = None
        self.last_closed: Anchor | None = None
        self.attaching = False
        self.stopping = False
        self.revoked = False

    def _owner(self) -> None:
        _require(self.fd >= 0 and self.owner == (os.getpid(), threading.current_thread()),
                 "inactive registry owner")

    def _directory(self, pin: Anchor) -> None:
        self._owner()
        _require(self.directory.resolve(strict=True) == self.directory
                 and _identity(_private(self.directory, directory=True)) == pin.directory
                 and _identity(os.fstat(self.fd)) == pin.directory)

    def _record(self, pin: Anchor, name: str) -> tuple[os.stat_result, bytes]:
        path = self.directory / name
        info = _private(path)
        data = canonical_json(asdict(pin))
        _require(_identity(info) == pin.file
                 and read_local_regular_file(path, len(data), expected=info) == data)
        self._directory(pin)
        return info, data

    def _history(self, pin: Anchor, deadline: float) -> str:
        # A stale pin may precede a gap. Refuse all newer or incomplete
        # generations, even when their opening receipt disappeared.
        first = pin.first_admission
        last = pin.registration.admission
        count = 0
        with os.scandir(self.fd) as files:
            for entry in files:
                ps._time_left(deadline)
                number, _, phase = entry.name.partition(".")
                _require(phase in ("open", "closed", "closed.confirmed")
                         and re.fullmatch("[1-9][0-9]*", number) is not None)
                admission = int(number)
                _require(first <= admission <= last, "unexpected profile interval")
                if admission == last and pin.phase == "open":
                    _require(phase == "open", "incomplete registry closure")
                count += 1
        closed = pin.phase == "closed"
        _require(count == 3 * (last - first) + (3 if closed else 1), "incomplete registry history")
        self._directory(pin)

        # A closed pin also commits to its own open record. During recovery
        # _verify checks the open record itself against the external pin.
        history = _genesis(pin, first)
        for generation in range(first, last + int(closed)):
            phases = ("open",) if generation == last else ("open", "closed", "closed.confirmed")
            for phase in phases:
                ps._time_left(deadline)
                name = f"{generation}.{phase}"
                path = self.directory / name
                info = _private(path)
                data = read_local_regular_file(path, _MAX_RECORD, expected=info)
                history = _extend(history, name, info, data)
        ps._time_left(deadline)
        _require(history == pin.history, "profile history changed")
        if not closed:
            return history
        history = _extend(history, pin.name, *self._record(pin, pin.name))
        return _extend(history, pin.name + ".confirmed", *self._confirmation(pin, deadline))

    def _confirmation(
        self, pin: Anchor, deadline: float, *, staged: tuple[BinaryIO, bytes] | None = None,
    ) -> tuple[os.stat_result, bytes]:
        name = pin.name + ".confirmed"
        prefix = canonical_json(asdict(pin)) + b"\n"
        if staged is not None:
            stream, proof = staged
            temporary = name + ".pending"
            ps._time_left(deadline)
            identity = pin.confirmation_file
            pending = self.directory / temporary
            info = _private(pending)
            _require(_identity(info) == identity and info.st_size == 0)
            stream.write(prefix + proof)
            stream.flush()
            os.fsync(stream.fileno())
            os.fsync(self.fd)
            self._directory(pin)
            info = _private(pending)
            _require(_identity(info) == identity and read_local_regular_file(
                pending, len(prefix) + 64, expected=info) == prefix + proof)
            ps._time_left(deadline)
            # Keep the pending link until the final name is durable. Either
            # two links or a leftover pending name fences the next owner.
            os.link(temporary, name, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)
            os.fsync(self.fd)
            self._directory(pin)
            for entry in (name, temporary):
                info = os.stat(entry, dir_fd=self.fd, follow_symlinks=False)
                _require(_identity(info) == identity and info.st_nlink == 2)
            ps._time_left(deadline)
            os.unlink(temporary, dir_fd=self.fd)
        else:
            # A crash before this sync can only restore the pending link.
            os.fsync(self.fd)
        path = self.directory / name
        info = _private(path)
        data = read_local_regular_file(path, len(prefix) + 64, expected=info)
        _require(_identity(info) == pin.confirmation_file and len(data) == len(prefix) + 64 and data.startswith(prefix)
                 and _commitment(pin, data[-64:]) == pin.confirmation, "invalid close confirmation")
        self._directory(pin)
        ps._time_left(deadline)
        return info, data

    @_storage_errors()
    def _verify(self, project_id: str, deadline: float, expected: Anchor | None = None) -> Anchor:
        self._owner()
        ps._time_left(deadline)
        pin = self.authority.verify(project_id, deadline)
        _check_pin(pin, project_id)
        _require(expected is None or pin == expected)
        self._directory(pin)
        if pin.phase == "fresh":
            with os.scandir(self.fd) as files:
                _require(next(files, None) is None, "registry slot already used")
        else:
            self._record(pin, pin.name)
        ps._time_left(deadline)
        return pin

    def _issue(self, before: Anchor, after: Anchor, deadline: float, proof: bytes | None, *,
               guard: Callable[[Anchor | None], None] | None = None) -> Anchor:
        # Keep every receipt. A partial write or lost confirmation leaves the
        # reserved name occupied. An old pin cannot overwrite that evidence.
        project = before.registration.project_id
        temporary = after.name + ".pending"
        _require(not present(self.directory / after.name), "registry receipt already exists")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        with os.fdopen(fd, "wb") as stream:
            after = replace(after, file=_identity(os.fstat(fd)))
            if proof is not None:
                after = replace(after, confirmation=_commitment(after, proof))
            _check_pin(after, project)
            data = canonical_json(asdict(after))
            _require(len(data) + 65 <= _MAX_RECORD, "registry record too large")
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        os.fsync(self.fd)
        self._record(after, temporary)
        ps._time_left(deadline)
        _rename_exclusive(self.fd, temporary, after.name)
        self._record(after, after.name)
        if before.phase != "fresh":
            self._verify(project, deadline, before)
        if guard is not None:
            guard(after)
        ps._time_left(deadline)
        _require(self.authority.publish(before, after, deadline), "registry publication unconfirmed")
        self._verify(project, deadline, after)
        if guard is not None:
            guard(after)
        return after

    @_storage_errors()
    def reserve(self, project_id: str, nonce: str, *, register: bool, deadline: float) -> ps.Registration:
        _require(self.pin is None and re.fullmatch("[0-9a-f]{64}", nonce) is not None)
        old = self._verify(project_id, deadline, self.last_closed)
        _require(old.phase != "open", "previous interval open")
        _require(register is (old.phase == "fresh"), "profile registration mismatch")
        registration = old.registration
        if old.phase == "closed":
            _require(nonce != old.nonce, "previous continuity reused")
            registration = replace(registration, admission=registration.admission + 1)
            first, history = old.first_admission, self._history(old, deadline)
        else:
            first, history = registration.admission, _genesis(old, registration.admission)
        ps._time_left(deadline)
        new = Anchor(registration, old.directory, "open", nonce, first_admission=first, history=history)
        self.pin = self._issue(old, new, deadline, None)
        return registration

    def _active(self, nonce: str) -> Anchor:
        self._owner()
        pin = self.pin
        _require(pin is not None and pin.phase == "open" and not self.stopping and pin.nonce == nonce)
        return pin

    def observe(self, nonce: str, deadline: float) -> ps.Control:
        pin = self._active(nonce)
        self._verify(pin.registration.project_id, deadline, pin)
        observation = self.authority.observe(nonce, deadline)
        self._verify(pin.registration.project_id, deadline, pin)
        return observation

    def attach(self, interval: ps.Interval, deadline: float) -> None:
        pin = self._active(interval.nonce)
        _require(not self.attaching and ps._matches(interval, ps.Interval(pin.registration, pin.nonce)))
        self.attaching = True
        self._verify(pin.registration.project_id, deadline, pin)
        self.authority.attach(interval, deadline)

    def revoke(self, nonce: str) -> ps.Revocation:
        # Loss of storage integrity must never suppress emergency revocation.
        pin = self._active(nonce)
        self.stopping = True
        proof = self.authority.revoke(nonce)
        ps._require_revocation(proof, ps.Interval(pin.registration, pin.nonce))
        self.revoked = True
        return proof

    @_storage_errors()
    def finish(self, interval: ps.Interval, deadline: float) -> bool:
        self._owner()
        pin = self.pin
        _require(pin is not None and self.revoked and self.attaching
                 and ps._matches(interval, ps.Interval(pin.registration, pin.nonce)))
        self.revoked = False
        self.pin = self._seal(pin, deadline)
        return True

    def _seal(self, pin: Anchor, deadline: float, *,
              guard: Callable[[Anchor | None], None] | None = None) -> Anchor:
        self._verify(pin.registration.project_id, deadline, pin)
        if guard is not None:
            guard(None)
        history = _extend(pin.history, pin.name, *self._record(pin, pin.name))
        closed = replace(pin, phase="closed", file=None, history=history)
        name = closed.name + ".confirmed"
        _require(not present(self.directory / name))
        # Pin the empty acknowledgement file before asking for confirmation.
        # Only a confirmed publication may write its unpredictable proof.
        fd = os.open(name + ".pending", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        with os.fdopen(fd, "wb") as stream:
            proof = secrets.token_hex(32).encode()
            closed = replace(closed, confirmation_file=_identity(os.fstat(fd)))
            issued = self._issue(pin, closed, deadline, proof, guard=guard)
            self._confirmation(issued, deadline, staged=(stream, proof))
        self.last_closed = issued
        return issued


@contextmanager
def registry_platform(directory: Path, authority: Authority) -> Iterator[_Registry]:
    """Lock one installed slot for exactly one owner session, including on failure."""
    if os.name != "posix":
        raise LifecycleError("profile registry unavailable")
    import fcntl

    with ExitStack() as stack:
        with _storage_errors():
            _require(directory.resolve(strict=True) == directory)
            info = _private(directory, directory=True)
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            _require(_identity(info) == _identity(os.fstat(fd)))
            platform = _Registry(directory, fd, authority)
        try:
            yield platform
        finally:
            platform.fd = -1


@_storage_errors()
def _finish_applied(slot: _Registry, pin: Anchor, check: Callable[[], None], *, deadline: float) -> Anchor:
    """Seal only an independently rechecked, detached first trial. Never issue an admission.

    The recovery owner supplies a repeatable, read-only check of the external
    evidence. Run it after each authority verification, including both sides
    of publication, before the unpredictable confirmation is written. Never
    repair an incomplete closure or turn a lost acknowledgement into success.
    """
    import fcntl

    ps._time_left(deadline)
    _require(type(slot) is _Registry and type(pin) is Anchor and type(pin.registration) is ps.Registration
             and callable(check) and ps._current.get() is None and pin.phase == "open"
             and pin.first_admission == pin.registration.admission == 1
             and slot.pin is None and slot.last_closed is None
             and not slot.attaching and not slot.stopping and not slot.revoked, "expected detached first trial")
    _check_pin(pin, pin.registration.project_id)
    fd, authority = slot.fd, slot.authority

    def owner():
        slot._directory(pin)
        _require(slot.fd == fd and slot.authority is authority and ps._current.get() is None,
                 "different registry owner")
        # A live descriptor alone does not prove that the owner still holds
        # the exclusive lock. A separate open must conflict even for reading.
        probe = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                raise LifecycleError("unlocked registry")
        finally:
            os.close(probe)
        ps._time_left(deadline)

    owner()
    slot._history(pin, deadline)
    original = _extend(pin.history, pin.name, *slot._record(pin, pin.name))
    # Consume this recovery slot even if an external call fails or re-enters.
    slot.pin = pin
    slot.stopping = True

    def guard(staged: Anchor | None):
        owner()
        _require(check() is None, "applied trial evidence unconfirmed")
        owner()
        _require(slot.pin is pin and slot.stopping and slot.last_closed is None
                 and _extend(pin.history, pin.name, *slot._record(pin, pin.name)) == original,
                 "changed opening receipt")
        if staged is None:
            slot._history(pin, deadline)
        else:
            # _history intentionally rejects this intermediate state. Accept
            # only this exact closure and the still-empty pinned proof file.
            temporary = staged.name + ".confirmed.pending"
            _require(set(os.listdir(fd)) == {pin.name, staged.name, temporary} and staged.history == original,
                     "unexpected staged closure")
            slot._record(staged, staged.name)
            info = _private(slot.directory / temporary)
            _require(_identity(info) == staged.confirmation_file and info.st_size == 0,
                     "changed pending confirmation")
        ps._time_left(deadline)

    closed = slot._seal(pin, deadline, guard=guard)
    # No more external callbacks. _history checks the opening receipt, the
    # exact closure, the committed proof and the absence of pending names.
    owner()
    _require(slot.last_closed is closed and closed.history == original and closed.phase == "closed")
    slot._record(pin, pin.name)
    slot._history(closed, deadline)
    slot.pin = closed
    return closed
