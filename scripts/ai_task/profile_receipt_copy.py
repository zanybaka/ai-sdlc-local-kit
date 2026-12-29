"""The installer supplies both paths and protects the owner's separate directory.
Only the owner reads the source and computes the pins it expects to survive
detach. A publication acknowledgement never authorizes recovery after a gap.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path

from ai_task import profile_owner as host
from ai_task import profile_scope as ps
from ai_task.local_storage import decode_evidence
from ai_task.profile_cli import Command
from ai_task.profile_receipts import Ledger, _external, _pin
from ai_task.profile_registry import Anchor, _identity, _storage_errors
from ai_task.profile_scope import _require
from ai_task.project_mode import _private, present
from ai_task.resource_journal import canonical_json


def _storage(root: Path, parent: Path, registry: Path) -> None:
    from ai_task.mac_isolation import _without_acl
    from ai_task.profile_volume import native_path

    _require(native_path(root) and parent.resolve(strict=True) == parent
             and parent.stat().st_dev == registry.stat().st_dev != root.stat().st_dev
             and not parent.is_relative_to(registry), "receipt storage must be outside the project volume")
    gate = parent.parent.lstat()
    _require(gate.st_uid == 0 and gate.st_mode & 0o7777 == 0o710
             and 1_000_000 <= gate.st_gid < 1_700_000 and gate.st_gid != root.parents[2].lstat().st_gid,
             "missing independent receipt protection")
    _without_acl(parent.parent)
    _without_acl(parent)


def _names(path: Path) -> set[str]:
    names = set()
    with os.scandir(path) as entries:
        for entry in entries:
            _require(len(names) < 256, "receipt count exceeds batch limit")
            names.add(entry.name)
    return names


@dataclass(frozen=True)
class _Status:
    """Installer-selected second command. Nothing from the client selects this path."""

    command: Command
    binding: str
    database: str
    manifest: str

    def __post_init__(self):
        request = self.command
        _require(type(request) is Command and request == Command(request.project, 1, 2, f"{3:032x}", 1,
                                                                ("lifecycle", "status"))
                 and type(self.binding) is str and 0 < len(self.binding) <= 16384
                 and host._digest(self.database) and host._digest(self.manifest), "wrong resumed status")
        with host._transport():
            marker = decode_evidence(self.binding.encode())
            _require(canonical_json(marker) == self.binding.encode() and marker["project"] == request.project
                     and type(marker["locks"]) is list and len(marker["locks"]) == 2
                     and all(type(lock) is list and len(lock) == 3 for lock in marker["locks"]),
                     "wrong status binding")

    def result(self, body, replay):
        _require(replay is False, "unexpected status replay")
        host._same(body, {
            "mode": "v2", "project": self.command.project, "epoch": 1, "generation": 1,
            "writer_barrier": {"id": 1, "epoch": 1, "revision": 3, "resource_id": None,
                               "resource_revision": None, "owner": None, "operation_id": None,
                               "operation_revision": None, "operation_hash": None, "phase": "open",
                               "reason": None, "active": 0},
        })


def _previous(home: Path, status: _Status, opening: Anchor):
    """Snapshot the original pair before and through status. Never substitute it for owner evidence."""
    from ai_task import profile_channel

    directory = home / "receipts"
    identity = _identity(_private(directory, directory=True))
    names = _names(directory)
    operation = next((name[:-7] for name in names if name.endswith(".intent")), "")
    intent, result = operation + ".intent", operation + ".result"
    _require(names == {intent, result} and bool(profile_channel._identifier(operation))
             and operation != status.command.operation and identity[0] == home.stat().st_dev,
             "missing previous init pair")
    pins = {name: _pin(directory / name) for name in names}
    binding = opening.registration
    request = Command(binding.project_id, 1, 1, operation, 0, ("init", "--ownership", "own"))
    raw = canonical_json({
        "binding": {"request": request.body(), "continuity": opening.nonce, "digest": request.digest().hex()},
        "before": {"roots": [binding.root, binding.common_git], "mode": "absent", "markers": []},
    })
    evidence = decode_evidence(pins[result][2])["evidence"]
    expected = {"binding": hashlib.sha256(canonical_json(status.binding)).hexdigest(), "files": evidence["files"]}
    result_data = {"intent": hashlib.sha256(raw).hexdigest(), "result": {}, "evidence": expected}
    _require(pins[intent][2] == raw and pins[result][2] == canonical_json(result_data)
             and type(evidence["files"]) is dict and bool(evidence["files"])
             and _identity(_private(directory, directory=True)) == identity and _names(directory) == names,
             "different prior init receipts")
    return identity, pins


class ReceiptCopy:
    """One bounded batch, one immutable source history and one independent copy."""

    @_storage_errors()
    def __init__(self, root: Path, target: Path, registry: Path, interval: ps.Interval, *, status: _Status | None = None):
        from ai_task.profile_commands import roots

        self.interval = interval
        binding = interval.registration
        _storage(root, target.parent, registry)
        self.parent = _identity(_private(target.parent, directory=True))
        self.status = status
        self.completed = False
        self.source = root.parent / "home" / ("receipts" if status is None else "receipts-2")
        self.home = _identity(_private(self.source.parent, directory=True))
        _require(root.resolve(strict=True) == root and roots(root) == (binding.root, binding.common_git)
                 and self.home[0] == root.stat().st_dev and self.source.parent.resolve(strict=True) == self.source.parent
                 and not present(self.source) and not target.is_relative_to(root.parent)
                 and not root.parent.is_relative_to(target), "unexpected receipt layout")
        if status is not None:
            with host._transport():
                _require(type(status) is _Status and status.command.project == binding.project_id
                         and binding.admission == 2, "foreign status receipt")
                self.opening = Anchor.from_dict(decode_evidence(_pin(registry / "1.open")[2]))
                _require(self.opening.phase == "open" and self.opening.registration == replace(binding, admission=1)
                         and self.opening.nonce != interval.nonce, "foreign first interval")
                self.previous = _previous(self.source.parent, status, self.opening)
        self.copy = Ledger.create(target, binding.project_id, binding.admission, interval.nonce)
        self.directory = None
        self.pins = {}
        self.sealed: str | None = None
        self.pending: str | None = None
        self.active: Command | None = None

    @_storage_errors()
    def _read(self, new: str | None = None) -> str:
        """Read only fixed filenames. Compare directory and every previously observed pin."""
        path = self.source
        _require(self.sealed is None and path.resolve(strict=True) == path
                 and _identity(_private(path.parent, directory=True)) == self.home,
                 "coordinator receipt path changed")
        directory = _identity(_private(path, directory=True))
        _require(self.directory in (None, directory) and directory[0] == self.home[0],
                 "coordinator receipt directory changed")
        self.directory = directory
        names = set(self.pins)
        if new is not None:
            _require(new not in names, "repeated publication")
            names.add(new)
        _require(_names(path) == names, "unexpected coordinator receipts")
        for name in names:
            pin = _pin(path / name)
            _require(pin[0][0] == directory[0] and (name == new or pin == self.pins[name]),
                     "coordinator receipt changed")
            if name == new:
                self.pins[name] = pin
        _require(_identity(_private(path, directory=True)) == directory and _names(path) == names,
                 "coordinator receipt directory changed")
        if self.status is not None:
            with host._transport():
                _require(_previous(path.parent, self.status, self.opening) == self.previous,
                         "prior init receipts changed")
        return host.receipt_digest(directory, self.pins)

    @_storage_errors()
    def _verify_copy(self) -> str:
        _require(_identity(_private(self.copy.path.parent, directory=True)) == self.parent,
                 "owner receipt storage changed")
        self.copy.verify_closed()
        _require(self.pins.keys() == self.copy.pins.keys()
                 and all(self.copy.pins[k][2] == pin[2] for k, pin in self.pins.items()),
                 "owner receipts do not match")
        return host.receipt_digest(self.copy.directory, self.copy.pins)

    def begin(self, request: Command) -> None:
        _require(self.active is None and self.pending is None, "unfinished receipt exchange")
        if self.status is not None:
            _require(request is self.status.command and not self.completed, "unexpected second command")
        self._read()
        self._verify_copy()
        self.active = request
        self.replay = request.operation + ".intent" in self.pins
        if self.replay:
            _require(_external(request.argv), "operation reused")
            self._intent(request, self.pins[request.operation + ".intent"][2])
        elif _external(request.argv):
            self.pending = request.operation + ".intent"

    def _intent(self, request: Command, data: bytes) -> None:
        record = json.loads(data)
        before = record["before"]
        _require(type(before) is dict and bool(before) and data == canonical_json({
            "binding": {"request": request.body(), "continuity": self.interval.nonce,
                        "digest": request.digest().hex()}, "before": before,
        }), "unbound external intent")
        if request.argv[0] == "init":
            registration = self.interval.registration
            host._same(before, {"roots": [registration.root, registration.common_git],
                                "mode": "absent", "markers": []})

    @_storage_errors()
    def publish(self, request: Command, name: str, digest: str) -> None:
        _require(self.active is request and type(name) is str and name == self.pending
                 and host._digest(digest), "unexpected external receipt")
        _require(self._read(name) == digest, "wrong coordinator receipt pins")
        raw = self.pins[name][2]
        if name.endswith(".intent"):
            self._intent(request, raw)
            following = request.operation + ".result"
        else:
            record = json.loads(raw)
            intent = self.pins[request.operation + ".intent"][2]
            _require(type(record["result"]) is dict and type(record["evidence"]) is dict and record["evidence"]
                     and raw == canonical_json({"intent": hashlib.sha256(intent).hexdigest(),
                                               "evidence": record["evidence"], "result": record["result"]}),
                     "unbound external result")
            following = None
        fd = os.open(self.copy.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.copy._publish(fd, name, raw)
        finally:
            os.close(fd)
        self._verify_copy()
        _require(self._read() == digest, "source changed during receipt copy")
        self.pending = following

    def complete(self, request: Command, result: dict, replay: bool) -> None:
        _require(self.active is request and self.pending is None, "missing receipt publication")
        self._read()
        self._verify_copy()
        if self.status is not None:
            self.status.result(result, replay)
            self.completed = True
        if _external(request.argv):
            prior = self.pins[request.operation + ".result"][2]
            _require(self.replay is replay, "wrong receipt replay")
            host._same(json.loads(prior)["result"], result)
        self.active = None

    def seal(self, interval: ps.Interval, source_digest: str) -> str:
        """After independent exit, before revoke. Retain the owner's digest only."""
        _require(ps._matches(interval, self.interval) and self.active is None and self.pending is None
                 and (self.status is None or self.completed)
                 and self._read() == source_digest, "unconfirmed final coordinator receipts")
        self.sealed = self._verify_copy()
        return self.sealed

    def verify(self, interval: ps.Interval, digest: str) -> None:
        """After revocation the source directory must never be touched again."""
        _require(ps._matches(interval, self.interval) and self.sealed is not None
                 and self.sealed == digest == self._verify_copy(), "unconfirmed protected receipt copy")
