"""The owner supplies an exclusive slot and binds the VM nonce to its interval.
These snapshots cannot authenticate the writer, attest shutdown, exclude an
open descriptor or authorize recovery. No failure removes or repairs data.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path

from ai_task.local_storage import _apfs_volume
from ai_task.profile_children import Unconfirmed
from ai_task.project_mode import LifecycleError, _private
from ai_task.resource_journal import canonical_json

_NAME = "result.raw"
_SIZE = 1 << 20
_MARK = b"firstlate"


@dataclass(frozen=True)
class Pin:
    """Keep the original in the trusted owner. A digest alone confers no rights."""

    nonce: str
    path: str
    uid: int
    volume: str
    directory: tuple[int, str]
    file: tuple[int, str]

    def digest(self) -> str:
        return hashlib.sha256(canonical_json(asdict(self))).hexdigest()


def _check(condition: bool) -> None:
    if not condition:
        raise Unconfirmed("unconfirmed VM result disk")


def _node(path: Path, fd: int, *, directory: bool):
    import fcntl

    from ai_task.mac_isolation import _without_acl

    before = os.fstat(fd)
    _without_acl(path)
    info = _private(path, directory=directory)
    actual = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
    volume = _apfs_volume(fd)
    _check(actual == os.fsencode(path) and volume is not None and info.st_ino > 0 and info.st_birthtime > 0)
    identity = (info.st_ino, info.st_birthtime.hex())

    # st_dev is meaningful within this observation only. The APFS UUID,
    # inode and birth time must survive the independently attested remount.
    def snapshot(item):
        return (item.st_dev, item.st_ino, item.st_birthtime, item.st_uid, item.st_mode, item.st_nlink,
                item.st_size, item.st_ctime_ns, item.st_mtime_ns)

    _check(snapshot(before) == snapshot(info) == snapshot(os.fstat(fd)))
    return volume, identity, snapshot(info)


def _contents(fd: int, *, empty: bool) -> None:
    with os.scandir(fd) as entries:
        if not empty:
            _check(next(entries).name == _NAME)
        _check(next(entries, None) is None)


def _disk(out: Path, nonce: str, pin: Pin | None, written: bool) -> Pin:
    try:
        _check(sys.platform == "darwin" and isinstance(out, Path) and out.is_absolute()
               and type(nonce) is str and re.fullmatch("[0-9a-f]{32}", nonce) is not None
               and out.resolve(strict=True) == out)
        path = out / _NAME
        with ExitStack() as stack:
            parent = os.open(out, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, parent)
            volume, directory, _ = _node(out, parent, directory=True)
            creating = pin is None
            _contents(parent, empty=creating)
            if creating:
                flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
            else:
                _private(path)
                flags = os.O_RDONLY
            fd = os.open(_NAME, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
            stack.callback(os.close, fd)
            file_volume, file, _ = _node(path, fd, directory=False)
            _check(volume == file_volume and os.fstat(parent).st_dev == os.fstat(fd).st_dev)
            actual = Pin(nonce, str(path), os.geteuid(), volume, directory, file)
            expected = _MARK + bytes(_SIZE - len(_MARK)) if written else bytes(_SIZE)
            if creating:
                _check(os.write(fd, expected) == _SIZE)
                os.fsync(fd)
                os.fsync(parent)
            else:
                _check(pin == actual and pin.digest() == actual.digest())
            _contents(parent, empty=False)
            slot = _node(out, parent, directory=True)
            disk = _node(path, fd, directory=False)
            _check(slot[:2] == (volume, directory) and disk[:2] == (volume, file)
                   and os.fstat(fd).st_size == _SIZE and os.pread(fd, _SIZE + 1, 0) == expected)
            _contents(parent, empty=False)
            _check(disk == _node(path, fd, directory=False) and slot == _node(out, parent, directory=True))
            return actual
    except (OSError, ValueError, TypeError, AttributeError, LifecycleError, StopIteration) as exc:
        raise Unconfirmed("VM result disk unavailable") from exc


def prepare(out: Path, nonce: str) -> Pin:
    """Create and sync one zeroed MiB exclusively in an existing empty private slot."""
    return _disk(out, nonce, None, False)


def verify(out: Path, nonce: str, pin: Pin, *, written: bool) -> None:
    """Compare every byte to the expected stage. Caller must independently fence writers."""
    _check(type(pin) is Pin and type(written) is bool)
    _disk(out, nonce, pin, written)


class _Observation:
    """Single-use owner evidence. Never reopen a lost or interrupted observation."""

    def __init__(self, journal: Path, interval, runtime: Path, out: Path, pin: Pin, intent: dict):
        from ai_task import profile_registry, profile_scope
        from ai_task.profile_receipts import Ledger

        binding = interval.registration
        self._scope = profile_scope._current.get()
        if self._scope is not None:
            _check(type(self._scope) is profile_scope.ProfileScope
                   and type(self._scope._platform) is profile_registry._Registry
                   and profile_scope._matches(interval, self._scope._interval)
                   and self._scope.check(binding.project_id, binding.admission) == interval.nonce)
        _check(not journal.is_relative_to(runtime) and not journal.is_relative_to(out))
        _private(journal.parent, directory=True)
        self.ledger = Ledger.create(journal, binding.project_id, binding.admission, interval.nonce)
        self.interval, self.out, self.pin = interval, out, pin
        self.pending = True
        if self._scope is not None:
            self._scope.track_disk(self)
            if self._scope._writes is not None:
                intent = intent | {"writers": self._scope._writes.writer_set(intent["registration"])}
        self._publish("vm.intent", intent)

    def _check_writers(self, *, ended: bool, held: bool = False) -> None:
        from ai_task.local_storage import decode_evidence

        if self._scope is not None and self._scope._writes is not None:
            self.ledger.verify_closed()
            intent = decode_evidence(self.ledger.pins["vm.intent"][2])
            actual = self._scope._writes.writer_set(intent["registration"], ended=ended, held=held)
            _check(actual == intent["writers"])
            if ended:
                verify(self.out, self.pin.nonce, self.pin, written=True)

    def _publish(self, name: str, record: dict) -> None:
        self.ledger.verify_closed()
        fd = os.open(self.ledger.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.ledger._publish(fd, name, canonical_json(record))
        finally:
            os.close(fd)
        self.ledger.verify_closed()

    def _digest(self, name: str) -> str:
        return hashlib.sha256(self.ledger.pins[name][2]).hexdigest()

    def require_rechecked(self, interval) -> None:
        """A missing callback or a caught inspection failure must leave the registry open."""
        from ai_task import profile_scope

        _check(self.pending is False and self._scope is None
               and profile_scope._matches(interval, self.interval)
               and set(self.ledger.pins) == {"vm.intent", "vm.observed", "vm.rechecked"})
        self.ledger.verify_closed()
        verify(self.out, self.pin.nonce, self.pin, written=True)

    def after_revoke(self, interval) -> None:
        """Only inside the original owner's before_finish callback, after independent revoke.

        The platform must keep a sealed read path. Missing access leaves the
        observation pending. This receipt never grants access or closes a scope.
        """
        from ai_task import profile_scope

        scope = self._scope
        _check(self.pending and scope is not None and profile_scope._matches(interval, self.interval))
        scope._owner()
        platform = scope._platform
        _check(not scope._active and platform.revoked and platform.stopping
               and profile_scope._matches(scope._interval, self.interval)
               and set(self.ledger.pins) == {"vm.intent", "vm.observed"})
        self._scope = None  # A failed post-revocation inspection cannot be retried on restored bytes.
        platform._verify(interval.registration.project_id, scope._deadline, platform.pin)
        self.ledger.verify_closed()
        verify(self.out, self.pin.nonce, self.pin, written=True)
        profile_scope._time_left(scope._deadline)
        self._publish("vm.rechecked", {"observed": self._digest("vm.observed"), "disk": self.pin.digest()})
        self.pending = False


def observe(peer, interval, launcher_pid: int, runtime: Path, out: Path, nonce: str, pin: Pin, deadline: float,
            *, journal: Path, bind_writer=None) -> _Observation:
    """The owner provides a fresh external journal and handles terminal wait,
    package protection and revocation. A diagnostic without a registered
    owner can only leave pending evidence. For an authorized four-step Git
    trial, bind_writer(pid: int, generation: str, deadline: float) records
    the still-gated writer and returns None. Only the owner admits it.
    """
    from ai_task import profile_channel as channel
    from ai_task import profile_launch, profile_scope, profile_writers, writer_barrier
    from ai_task.claude_attempt import _process
    from ai_task.profile_owner import _prepare, interval_wire

    with peer:
        _prepare(peer)
        _check(channel._number(launcher_pid) and launcher_pid != os.getpid())
        _check(type(interval) is profile_scope.Interval and type(interval.registration) is profile_scope.Registration
               and channel._identifier(interval.registration.project_id)
               and profile_scope._valid(interval.registration, interval.registration.project_id)
               and type(interval.nonce) is str and re.fullmatch("[0-9a-f]{64}", interval.nonce))
        channel._remaining(deadline)
        launch = profile_launch.vm(runtime, out, nonce)
        launcher = writer_barrier._identity(launcher_pid)
        verify(out, nonce, pin, written=False)
        slot = profile_writers.git_cwd(out)
        binding = interval_wire(interval)
        channel._idle(peer)
        channel._send(peer, {"state": "opened", "interval": binding}, deadline)
        registration = channel._receive(peer, deadline)
        pid = registration.get("pid")
        _check(channel._number(pid) and _process(pid).parent == launcher_pid)
        expected = {"state": "registered", "role": "vm", "pid": pid,
                    "generation": writer_barrier._identity(pid), "interval": binding,
                    "operation": profile_writers.argv_digest(launch.argv), "slot": slot, "disk": pin.digest()}
        _check(channel._encode(expected) == channel._encode(registration))
        if bind_writer is not None:
            from ai_task import profile_owner_writes, profile_registry

            scope = profile_scope._current.get()
            _check(type(scope) is profile_scope.ProfileScope and type(scope._platform) is profile_registry._Registry)
            scope._owner()
            writes = scope._writes
            platform = scope._platform
            generation = expected["generation"]
            _check(callable(bind_writer) and type(generation) is str and generation
                   and type(deadline) is float and deadline <= scope._deadline
                   and type(writes) is profile_owner_writes.GitWrites and writes.scope is scope
                   and writes.authorization is not None and len(writes.commands) == len(writes.seen) == 4
                   and all(command.request for command in writes.commands) and pid not in writes.seen)

            def recheck():
                _check(scope._platform is platform and scope._writes is writes and scope._disk is None
                       and profile_scope._matches(scope._interval, interval)
                       and scope.check(interval.registration.project_id, interval.registration.admission) == interval.nonce)
                writes.verify(closing=True)
                _check(profile_launch.vm(runtime, out, nonce) == launch and profile_writers.git_cwd(out) == slot)
                verify(out, nonce, pin, written=False)
                _check(_process(pid).parent == launcher_pid and os.getpgid(pid) == pid
                       and writer_barrier._identity(pid) == generation and writer_barrier._identity(launcher_pid) == launcher)
                channel._remaining(deadline)
                channel._idle(peer)

            recheck()
            try:
                _check(bind_writer(pid, generation, deadline) is None)
                recheck()
            except BaseException:
                # The coordinator may have persisted the PID even if its reply was lost.
                scope._active = False
                raise
        observation = _Observation(journal, interval, runtime, out, pin, {
            "registration": expected, "pin": asdict(pin), "launcher": launcher,
        })
        _check(profile_launch.vm(runtime, out, nonce) == launch)
        verify(out, nonce, pin, written=False)
        observation._check_writers(ended=False)
        _check(_process(pid).parent == launcher_pid and writer_barrier._identity(pid) == expected["generation"]
               and (bind_writer is None or os.getpgid(pid) == pid)
               and writer_barrier._identity(launcher_pid) == launcher)
        observation.ledger.verify_closed()
        channel._idle(peer)
        channel._send(peer, expected | {"state": "admitted"}, deadline)
        receipt = channel._receive(peer, deadline)
        _check(channel._encode(receipt) == channel._encode(
            expected | {"state": "exited", "channels_closed": True, "status": 0}))
        peer.settimeout(channel._remaining(deadline))
        _check(peer.recv(1) == b"")
        verify(out, nonce, pin, written=True)
        observation._check_writers(ended=False)
        observation._publish("vm.observed", {"intent": observation._digest("vm.intent"),
                                              "receipt": receipt, "revocation": "pending"})
        channel._remaining(deadline)
        return observation
