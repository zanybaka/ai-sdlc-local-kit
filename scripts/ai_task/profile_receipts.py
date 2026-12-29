"""External receipts for one protected trial interval, outside both project trees.

The owner keeps the exact pins in memory. Its loss forbids reopening this
ledger or resuming a transition. No native installation is enabled here.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PosixPath
from typing import TYPE_CHECKING

from ai_task import profile_channel as ch
from ai_task import profile_scope as ps
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.profile_cli import Command, output_init, queue_init
from ai_task.profile_registry import _identity, _storage_errors
from ai_task.profile_scope import _require
from ai_task.project_mode import _private
from ai_task.publication import _rename_exclusive
from ai_task.resource_journal import canonical_json

if TYPE_CHECKING:
    from ai_task.profile_recovery import HeldPreview

_LIMIT = 1 << 20


def _record(value: dict, *, empty: bool = False) -> bytes:
    _require(type(value) is dict and (empty or bool(value)), "missing profile evidence")
    data = canonical_json(value)
    _require(len(data) <= _LIMIT, "oversized profile evidence")
    return data


def _pin(path: Path) -> tuple[tuple[int, int], int, bytes]:
    info = _private(path)
    raw = read_local_regular_file(path, _LIMIT, expected=info)
    return _identity(info), info.st_ctime_ns, raw


@dataclass(frozen=True)
class HeldOriginals:
    """Installer-selected paths in the unprivileged witness's protected storage."""

    checkpoint: Path
    waits: Path


@_storage_errors()
def _held_originals(originals: HeldOriginals, record: bytes, waits: bytes, *, deadline: float) -> tuple:
    """Compare both receipts to independently authenticated bytes under the owner's lock.

    The installer must keep these paths outside the project. For a root-only
    wait log it supplies a private sealed copy and rechecks the source itself.
    Comparing the returned pair across checks also detects same-byte replacements.
    """
    _require(os.name == "posix" and os.getuid() == os.geteuid() != 0 and type(originals) is HeldOriginals
             and type(record) is bytes and 0 < len(record) <= _LIMIT and type(waits) is bytes
             and 0 < len(waits) <= 8192 and (type(deadline) is float or ch._number(deadline)),
             "invalid held original receipts")
    pair = ((originals.checkpoint, "held-checkpoint", record), (originals.waits, "wait-evidence", waits))

    def metadata(path, name, data):
        ps._time_left(deadline)
        _require(type(path) is PosixPath and path.is_absolute() and ".." not in path.parts
                 and path.name == name, "wrong held receipt path")
        parent = _private(path.parent, directory=True)
        info = _private(path)
        _require(info.st_size == len(data) and path.resolve(strict=True) == path, "wrong held receipt storage")
        return (_identity(info), info.st_ctime_ns, info.st_mtime_ns, getattr(info, "st_birthtime_ns", None),
                path, _identity(parent), parent.st_ctime_ns, getattr(parent, "st_birthtime_ns", None))

    before = tuple(metadata(*item) for item in pair)
    _require(before[0][0] != before[1][0], "aliased held receipts")
    for (path, _, data), pin in zip(pair, before, strict=True):
        ps._time_left(deadline)
        _require(_pin(path) == (*pin[:2], data), "changed held original receipt")
    _require(tuple(metadata(*item) for item in pair) == before, "held receipts changed during verification")
    ps._time_left(deadline)
    return before


def _external(argv: tuple[str, ...]) -> bool:
    return (output_init(argv) or queue_init(argv) or argv == ("init", "--ownership", "own")
            or argv == ("lifecycle", "rollback")
            or argv[:3] == ("lifecycle", "migrate", "--apply")
            or (argv[0] == "run" and argv[2] == "--dry-run"))


class Ledger:
    """Keep an incomplete operation on hold even when its client disappears."""

    def __init__(self, path: Path, project: str, admission: int, continuity: str):
        _require(os.name == "posix" and path.is_absolute() and path.resolve() == path
                 and bool(ch._identifier(project)) and ch._number(admission)
                 and type(continuity) is str and bool(continuity.strip()), "invalid profile ledger")
        self.owner = os.getpid(), threading.current_thread()
        self.path = path
        self.project = project
        self.admission = admission
        self.continuity = continuity
        self.busy = threading.Lock()
        self._guard_fd: int | None = None
        self.pending = False
        self._root: Path | None = None
        self.replay = False
        self._notify: Callable[[Ledger, str], None] | None = None
        self.pins: dict[str, tuple[tuple[int, int], int, bytes]] = {}
        # Only create a fresh slot. A new owner cannot infer safety from disk.
        with _storage_errors():
            path.mkdir(mode=0o700)
            self.directory = _identity(_private(path, directory=True))
            fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    @classmethod
    def create(cls, path: Path, project: str, admission: int, continuity: str,
               *, publish: Callable[[Ledger, str], None] | None = None) -> Ledger:
        ledger = cls(path, project, admission, continuity)
        ledger._notify = publish
        return ledger

    @_storage_errors()
    def require_binding(self, root: Path, project: str, admission: int, continuity: str) -> None:
        scope = ps._current.get()
        _require(scope is not None and self.owner == (os.getpid(), threading.current_thread())
                 and type(admission) is int and self.admission == admission and project == self.project
                 and scope.check(project, admission) == continuity == self.continuity
                 and root.resolve(strict=True) == root and not root.is_relative_to(self.path)
                 and not self.path.is_relative_to(root) and self._root in (None, root),
                 "wrong external ledger binding")
        if self._guard_fd is None:
            self.verify_closed()
        else:
            self._verify(self._guard_fd)
        _require(self._root is not None or not self.pins, "nonempty initial external ledger")
        scope.bind_receipts(self)
        self._root = root

    @_storage_errors()
    def verify_closed(self) -> None:
        _require(self.owner == (os.getpid(), threading.current_thread()) and not self.busy.locked()
                 and not self.pending, "external ledger unresolved, retain data")
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self._verify(fd)
        finally:
            os.close(fd)

    @_storage_errors()
    def _verify(self, fd: int) -> None:
        _require(self.path.resolve(strict=True) == self.path
                 and _identity(_private(self.path, directory=True)) == _identity(os.fstat(fd)) == self.directory
                 and set(os.listdir(fd)) == self.pins.keys(), "external receipt directory changed")
        for name, pin in self.pins.items():
            _require(_pin(self.path / name) == pin, "external receipt changed")

    @contextmanager
    def _guard(self, request: Command) -> Iterator[int]:
        scope = ps._current.get()
        if scope is not None or self._root is not None:
            _require(scope is not None and scope._ledger is self and self._root is not None,
                     "external ledger outside its admission")
            self.require_binding(self._root, self.project, self.admission, self.continuity)
        _require(type(request) is Command and request.project == self.project and request.admission == self.admission
                 and self.owner == (os.getpid(), threading.current_thread())
                 and self.busy.acquire(blocking=False), "foreign or busy profile ledger")
        try:
            _require(not self.pending, "unconfirmed external operation, retain data")
            with _storage_errors():
                fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                self._verify(fd)
                self._guard_fd = fd
                yield fd
                self._verify(fd)
            finally:
                self._guard_fd = None
                os.close(fd)
        finally:
            self.busy.release()

    @_storage_errors()
    def _publish(self, fd: int, name: str, data: bytes) -> None:
        self._verify(fd)
        temporary = name + ".pending"
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        with os.fdopen(handle, "wb") as stream:
            identity = _identity(os.fstat(handle))
            stream.write(data)
            stream.flush()
            os.fsync(handle)
        os.fsync(fd)
        _rename_exclusive(fd, temporary, name)
        pinned = _pin(self.path / name)
        _require(pinned[0] == identity and pinned[2] == data, "external receipt publication failed")
        self.pins[name] = pinned
        self._verify(fd)
        if self._notify is not None:
            self._notify(self, name)
            self._verify(fd)

    def latest(self, operation: str) -> dict:
        """Verify a transition read without creating an intent or allowing a nested write."""
        scope = ps._current.get()
        _require(scope is not None and scope._ledger is self and self._root is not None,
                 "external ledger outside its admission")
        self.require_binding(self._root, self.project, self.admission, self.continuity)
        _require(not self.busy.locked(), "profile ledger busy")
        self.verify_closed()
        return self._latest(operation)

    def previous(self, operation: str) -> dict:
        """Inspect the preceding transition only under the current owner's lock."""
        _require(self.owner == (os.getpid(), threading.current_thread()) and self._guard_fd is not None
                 and bool(ch._identifier(operation)), "external receipt outside owner lock")
        self._verify(self._guard_fd)
        return self._latest(operation)

    def _latest(self, operation: str) -> dict:
        _require(bool(ch._identifier(operation)), "invalid receipt id")
        intent, result = operation + ".intent", operation + ".result"
        _require(intent in self.pins and next(reversed(self.pins), None) == result,
                 "missing or stale prior external receipt")
        prior = json.loads(self.pins[result][2])
        _require(prior["intent"] == hashlib.sha256(self.pins[intent][2]).hexdigest(),
                 "external intent mismatch")
        return prior["evidence"]

    def available(self, request: Command) -> None:
        """Other command types cannot reuse an external operation id."""
        with self._guard(request):
            _require(request.operation + ".intent" not in self.pins, "external operation conflict")

    def run(self, request: Command, *, check: Callable[[], None], before: Callable[[], dict],
            effect: Callable[[], dict], confirm: Callable[[dict], dict]) -> dict:
        with self._guard(request) as fd:
            self.replay = False
            _require(_external(request.argv), "not an external operation")
            check()
            intent, result = request.operation + ".intent", request.operation + ".result"
            binding = {"request": request.body(), "continuity": self.continuity,
                       "digest": request.digest().hex()}
            if intent in self.pins:
                saved = self.pins[intent][2]
                record = json.loads(saved)
                _require(canonical_json(record["binding"]) == canonical_json(binding) and result in self.pins,
                         "external operation conflict")
                prior = json.loads(self.pins[result][2])
                check()
                _require(prior["intent"] == hashlib.sha256(saved).hexdigest()
                         and _record(confirm(record["before"])) == canonical_json(prior["evidence"]),
                         "external result changed, retain data")
                check()
                self.replay = True
                return prior["result"]

            initial = _record(before())
            check()
            saved = _record({"binding": binding, "before": json.loads(initial)})
            self.pending = True
            self._publish(fd, intent, saved)
            check()
            self._verify(fd)
            report = _record(effect(), empty=True)
            check()
            evidence = _record(confirm(json.loads(initial)))
            check()
            self._publish(fd, result, _record({"intent": hashlib.sha256(saved).hexdigest(),
                                              "evidence": json.loads(evidence), "result": json.loads(report)}))
            self.pending = False
            check()
            return json.loads(report)


def _applied_receipts(preview: HeldPreview, intent: bytes, application: bytes, result: bytes,
                      observations: tuple[bytes, bytes], *, checkpoint: str, waits: str) -> str:
    """Bind the installer's protected apply result to two exact observations.

    The installer must authenticate the intent, compare the unchanged tree and
    witness two separate read-only mounts. This digest confers no authority.
    """
    from ai_task import profile_owner as host
    from ai_task import profile_recovery as recovery

    _require(type(preview) is recovery.HeldPreview and host._digest(checkpoint) and host._digest(waits)
             and type(intent) is bytes and 0 < len(intent) <= 16384
             and type(application) is bytes and 0 < len(application) <= 8192
             and type(result) is bytes and 0 < len(result) <= 8192
             and type(observations) is tuple and len(observations) == 2
             and all(type(raw) is bytes and raw == result for raw in observations),
             "missing or conflicting held observations")
    with host._transport():
        staged = decode_evidence(intent)
        fields = staged["trial"]
        wire = fields["interval"]
        interval = host._interval(wire, wire["registration"]["project_id"])
        trial = host.HeldTrial(**(fields | {"interval": interval, "proofs": tuple(fields["proofs"])}))
        _require(trial.checkpoint == checkpoint and trial.waits == waits
                 and intent == recovery.held_intent(trial, preview, image_digest=staged["image"],
                                                    evidence_digest=staged["evidence"]),
                 "different held image intent")
        readback = recovery._readback_bytes(intent, staged["image"], preview.after)
        unchanged = decode_evidence(application)["unchanged"]
        _require(host._digest(unchanged) and application == canonical_json({
            "kind": "held-apply-v1", "retained": preview.original_database, "unchanged": unchanged,
            "receipt": hashlib.sha256(readback).hexdigest(), "checkpoint": checkpoint, "waits": waits,
        }), "different held application")
        observed = decode_evidence(result)
        database, manifest = observed["database"], observed["manifest"]
        _require(host._digest(database) and database != preview.original_database
                 and host._digest(manifest) and manifest != preview.project_manifest
                 and result == canonical_json({"intent": hashlib.sha256(application).hexdigest(),
                                               "database": database, "manifest": manifest, "after": preview.after}),
                 "unconfirmed held result")
        return hashlib.sha256(result).hexdigest()
