"""These endpoints belong to a protected launcher. No command, environment
variable, socket name or caller-selected descriptor installs an endpoint.
A terminal wait for the coordinator does not attest the rest of the platform.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import socket
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from ai_task import profile_channel as ch
from ai_task import profile_registry as registry
from ai_task import profile_scope as ps
from ai_task.profile_scope import _require
from ai_task.project_mode import LifecycleError

if TYPE_CHECKING:
    from ai_task.profile_exchange import Batch


class Authority(registry.Authority, Protocol):
    """The installation binds a confined process and independently checks its ledger."""

    def bind_writer(self, interval: ps.Interval, pid: int, generation: str, operation: str, deadline: float) -> bool: ...

    def verify_receipts(self, interval: ps.Interval, digest: str, deadline: float) -> bool:
        """Check the protected ledger and absence of pending work after revocation."""
        ...


@dataclass(frozen=True)
class Endpoint:
    """One inherited socket selected exclusively by the verified installation."""

    peer: socket.socket


def interval_wire(interval: ps.Interval) -> dict:
    return asdict(interval)


def receipt_digest(directory: tuple[int, int], pins: dict) -> str:
    """Compare the exact directory and file pins without sending contents or paths."""
    rows = [[name, identity, changed, hashlib.sha256(raw).hexdigest()]
            for name, (identity, changed, raw) in sorted(pins.items())]
    return hashlib.sha256(ch._encode({"directory": directory, "receipts": rows})).hexdigest()


def _same(actual: dict, expected: dict) -> None:
    # Preserve the distinction between true, 1 and 1.0 at all nesting levels.
    _require(ch._encode(actual) == ch._encode(expected), "wrong owner exchange, retain data")


@contextmanager
def _transport():
    try:
        yield
    except (OSError, ch.Refused, ValueError, RecursionError, KeyError, TypeError) as exc:
        raise LifecycleError("unconfirmed owner exchange, retain data") from exc


def _prepare(peer: socket.socket) -> None:
    _require(peer.family == socket.AF_UNIX and peer.type == socket.SOCK_STREAM, "private channel required")
    peer.set_inheritable(False)


def _eof(peer: socket.socket, deadline: float) -> None:
    peer.settimeout(ch._remaining(deadline))
    _require(peer.recv(1) == b"", "unexpected trailing owner frame")


def _digest(value: str) -> bool:
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


def _interval(body: dict, project: str) -> ps.Interval:
    interval = ps.Interval(ps.Registration(**body["registration"]), body["nonce"])
    _require(ps._valid(interval.registration, project) and _digest(interval.nonce), "invalid owner binding")
    _same(body, interval_wire(interval))
    return interval


def _message(interval: ps.Interval, sequence: int, challenge: str) -> dict:
    return {"version": 1, "interval": interval_wire(interval), "sequence": sequence, "challenge": challenge}


class _Remote:
    """Observation only. The coordinator cannot reserve, revoke or finish."""

    def __init__(self, peer: socket.socket, interval: ps.Interval):
        self.peer = peer
        self.interval = interval
        self.sequence = 0
        self.retained = None

    def _exchange(self, request: dict, deadline: float) -> tuple[dict, dict]:
        self.sequence += 1
        context = _message(self.interval, self.sequence, secrets.token_hex(32))
        ch._idle(self.peer)
        ch._send(self.peer, context | request, deadline)
        return context, ch._receive(self.peer, deadline)

    def observe(self, nonce: str, deadline: float) -> ps.Control:
        _require(nonce == self.interval.nonce, "wrong admission")
        with _transport():
            context, reply = self._exchange({"state": "check"}, deadline)
            control = reply["control"]
            _same(reply, context | {"state": "checked", "control": control})
            binding = _interval(control["interval"], self.interval.registration.project_id)
            proof = ps.Control(**(control | {"interval": binding}))
            ch._idle(self.peer)
            return proof

    def publish(self, ledger, name: str) -> None:
        scope = ps._current.get()
        _require(scope is not None and scope._platform is self and scope._ledger is ledger
                 and scope._active, "receipt outside active interval")
        scope._owner()
        scope._active = False
        digest = receipt_digest(ledger.directory, ledger.pins)
        with _transport():
            context, reply = self._exchange({"state": "published", "name": name, "receipts": digest},
                                            scope._deadline)
            _same(reply, context | {"state": "copied", "name": name, "receipts": digest})
            ch._idle(self.peer)
        scope._active = True

    def quiesce(self, scope: ps.ProfileScope, deadline: float) -> None:
        if self.retained is None:
            scope._verify_operations()
            terminal = {"state": "quiesced"}
        else:
            _require(type(self.retained) is dict and set(self.retained) == {"request", "candidate"}
                     and all(_digest(value) for value in self.retained.values())
                     and scope._operations is not None and scope._operations.pending is True
                     and scope._ledger is not None, "missing held command")
            scope._ledger.verify_closed()
            terminal = {"state": "quiesced_held", **self.retained}
        ledger = scope._ledger
        _require(ledger is not None and scope._operations is not None, "missing coordinator receipts")
        digest = receipt_digest(ledger.directory, ledger.pins)
        with _transport():
            context, reply = self._exchange(terminal | {"receipts": digest}, deadline)
            _same(reply, context | {"state": "awaiting_exit"})


def require_endpoint(scope: ps.ProfileScope) -> None:
    """Check the live protected link before relying on local installation facts."""
    _require(type(scope) is ps.ProfileScope and type(scope._platform) is _Remote, "protected owner link required")
    scope.check(scope._interval.registration.project_id, scope.admission)


@contextmanager
def coordinator(project_id: str, *, endpoint: Endpoint, register: bool, deadline: float) -> Iterator[ps.ProfileScope]:
    ps._validate_open(project_id, register, deadline)
    _require(type(endpoint) is Endpoint, "protected owner link required")
    with endpoint.peer as peer:
        with _transport():
            _prepare(peer)
            offer = ch._receive(peer, deadline)
            interval = _interval(offer["interval"], project_id)
            _same(offer, {"version": 1, "state": "admitted", "pid": os.getpid(),
                          "register": register, "interval": interval_wire(interval)})
        remote = _Remote(peer, interval)
        scope = ps.ProfileScope(remote, interval, deadline)
        token = ps._current.set(scope)
        try:
            scope._active = True
            require_endpoint(scope)
            yield scope
            require_endpoint(scope)
            scope._active = False
            remote.quiesce(scope, deadline)
        finally:
            scope._active = False
            ps._current.reset(token)


def _requests(scope: ps.ProfileScope, writer: socket.socket, launcher: socket.socket, deadline: float,
              batch: Batch | None) -> str:
    sequence = 0
    while True:
        sequence += 1
        body = ch._receive(writer, deadline)
        challenge = body["challenge"]
        _require(_digest(challenge), "invalid owner challenge")
        context = _message(scope._interval, sequence, challenge)
        ch._idle(writer)
        ch._idle(launcher)
        if batch is not None and body.get("state") == "ready":
            _same(body, context | {"state": "ready"})
            _require(sequence > 1, "premature client admission")
            sequence = batch.advance(scope, writer, launcher, deadline, sequence, context)
            continue
        if body.get("state") in ("quiesced", "quiesced_held"):
            if body["state"] == "quiesced_held":
                _require(batch is not None and batch.stopped_held and not batch.finished
                         and batch.retained is not None and scope._writes is not None,
                         "missing retained batch")
                scope._writes.require_held(batch.retained)
                terminal = {"state": "quiesced_held", **batch.retained}
            else:
                _require(batch is None or batch.finished, "incomplete client batch")
                terminal = {"state": "quiesced"}
            digest = body["receipts"]
            _require(sequence > 1 and _digest(digest), "missing ledger evidence")
            _same(body, context | terminal | {"receipts": digest})
            scope._checked_control()
            ch._send(writer, context | {"state": "awaiting_exit"}, deadline)
            _eof(writer, deadline)
            return digest
        _same(body, context | {"state": "check"})
        proof = scope._checked_control()
        ch._idle(launcher)
        ch._send(writer, context | {"state": "checked", "control": asdict(proof)}, deadline)


def serve(directory: Path, authority: Authority, project_id: str, *, register: bool, deadline: float,
          writer: socket.socket, launcher: socket.socket, batch: Batch | None = None) -> None:
    """Consume both endpoints. Return only after a fully confirmed durable close."""
    identity = {}
    digest = None
    outputs = None

    def reserved(interval: ps.Interval) -> None:
        nonlocal outputs
        expected = None
        if batch is not None:
            outputs = batch.output_batch(project_id, register, interval.registration.admission)
            if outputs is not None:
                from ai_task import profile_launch, profile_writers

                batch._outputs = outputs
                expected = profile_writers.argv_digest(profile_launch.coordinator(batch.root).argv)
            runs = [cmd for cmd in batch.requests if cmd.argv[0] == "run"]
            guest = batch.checkout.guest if batch.checkout is not None else None
            if runs or guest is not None:
                plan = batch.inspection
                _require(guest is not None and plan is not None and not plan.operation and len(runs) == 1
                         and len(batch.requests) == 2 and batch.requests[0].argv == ("init", "--ownership", "own")
                         and runs[0].argv == ("run", plan.task, "--isolated", "--run-id", plan.run)
                         and runs[0].operation != batch.requests[0].operation
                         and all(c.project == project_id and c.admission == interval.registration.admission
                                 and c.revision == 0 and c.epoch == 1 for c in batch.requests)
                         and batch.checkout.launcher_pid != os.getpid(), "incomplete installed Git batch")
        ch._idle(launcher)
        ch._send(launcher, {"state": "opened", "interval": interval_wire(interval)}, deadline)
        if batch is not None and register is False:
            from ai_task import profile_launch, profile_writers

            _require(getattr(batch, "_status", None) is not None and batch.checkout is None and batch.inspection is None
                     and interval.registration.admission == 2, "wrong status launcher")
            expected = profile_writers.argv_digest(profile_launch.coordinator(batch.root, status_only=True).argv)
        if batch is not None and batch.checkout is not None and batch.checkout.guest is not None:
            from ai_task import profile_launch, profile_writers

            plan = batch.inspection
            _require(plan is not None and plan.root == batch.root and not plan.operation,
                     "missing launcher plan")
            batch.checkout.guest.check(plan.root)
            argv = profile_launch.coordinator(batch.root, issuance=plan).argv
            expected = profile_writers.argv_digest(argv)
            profile_writers.bind_git_peers(launcher, batch.checkout.coordinators, interval, argv, deadline)
        registration = ch._receive(launcher, deadline)
        pid, generation = registration["pid"], registration["generation"]
        _require(ch._number(pid) and pid != os.getpid() and type(generation) is str
                 and bool(generation.strip()), "invalid coordinator identity")
        operation = registration["operation"]
        _require(_digest(operation) and expected in (None, operation), "invalid coordinator operation")
        identity.update(pid=pid, generation=generation, role="coordinator", operation=operation)
        _same(registration, {"state": "registered", "interval": interval_wire(interval), **identity})
        ch._idle(launcher)
        _require(authority.bind_writer(interval, pid, generation, operation, deadline), "coordinator not confined")

    def close_channels() -> None:
        with ExitStack() as stack:
            stack.callback(launcher.close)
            stack.callback(writer.close)
            if batch is not None:
                stack.callback(batch.controller.close)
                if batch.checkout is not None:
                    stack.callback(batch.checkout.close)

    def before_finish(interval: ps.Interval) -> None:
        _require(digest is not None, "missing receipt digest")
        if batch is not None:
            batch.receipts.verify(interval, digest)
        _require(authority.verify_receipts(interval, digest, deadline), "unconfirmed external receipts")
        if batch is not None:
            batch.receipts.verify(interval, digest)

    def before_retained(interval: ps.Interval) -> None:
        _require(batch is not None and batch.stopped_held and not batch.finished
                 and batch.retained is not None and scope._disk is not None, "unconfirmed held terminal")
        before_finish(interval)
        scope._disk.after_revoke(interval)
        before_finish(interval)

    with _transport(), ExitStack() as channels:
        # Cover refusal before _open_on installs its before_revoke callback.
        channels.callback(close_channels)
        ps._validate_open(project_id, register, deadline)
        _prepare(writer)
        _prepare(launcher)
        _require(writer.fileno() != launcher.fileno() and callable(getattr(authority, "bind_writer", None))
                 and callable(getattr(authority, "verify_receipts", None)), "protected launcher required")
        with (registry.registry_platform(directory, authority) as platform,
              ps._open_on(platform, project_id, register=register, deadline=deadline,
                          reserved=reserved, before_revoke=close_channels, before_finish=before_finish,
                          before_retained=before_retained) as scope):
            binding = interval_wire(scope._interval)
            if outputs is not None:
                batch.check_output_head(scope, deadline)
            ch._idle(writer)
            ch._idle(launcher)
            ch._send(launcher, {"state": "admitted", "interval": binding, **identity}, deadline)
            if batch is not None:
                batch.start(scope, writer, project_id, register, deadline, directory)
            ch._send(writer, {"version": 1, "state": "admitted", "pid": identity["pid"],
                              "register": register, "interval": binding}, deadline)
            digest = _requests(scope, writer, launcher, deadline, batch)
            writer.close()
            _same(ch._receive(launcher, deadline), {"state": "exited", **identity,
                  "interval": binding, "status": 0, "channels_closed": True})
            _eof(launcher, deadline)
            launcher.close()
            if batch is not None:
                scope._checked_control()
                if outputs is not None:
                    _require(batch._outputs == outputs and batch.finished and not batch.stopped_held
                             and batch.retained is None and batch.position == len(batch.results) == len(outputs[1]),
                             "incomplete installed output batch")
                    batch.check_output_head(scope, deadline)
                digest = batch.receipts.seal(scope._interval, digest)
                if batch.checkout is not None and batch.checkout.guest is not None:
                    _require(batch.stopped_held and not batch.finished and scope._writes is not None,
                             "guest trial must retain the candidate")
                    scope._writes.require_held(batch.retained)
                    from ai_task.profile_owner_writes import held_manifest

                    batch.manifest = held_manifest(batch.root, deadline=deadline)
                    scope._checked_control()
                    scope._writes.require_held(batch.retained)


@dataclass(frozen=True)
class HeldTrial:
    """Independent expectations from the installer, never from a recovered checkout."""

    interval: ps.Interval
    init_operation: str
    run_request: str
    coordinator_argv: str
    package: str
    checkpoint: str
    waits: str
    proofs: tuple[str, str, str]


def retained_checkpoint(trial: HeldTrial, record: bytes, waits: bytes):
    """Decode a protected installation record. No fence, project access or admission.

    The installer must authenticate the complete wait log and the original
    checkpoint digest independently. A caller-supplied log cannot prove exit.
    """
    import json

    from ai_task import profile_disk, profile_recovery
    from ai_task.local_storage import decode_evidence
    from ai_task.resource_journal import canonical_json

    with _transport():
        _require(type(trial) is HeldTrial and type(trial.interval) is ps.Interval
                 and type(trial.interval.registration) is ps.Registration
                 and ch._identifier(trial.init_operation) and type(record) is bytes and 0 < len(record) <= 1 << 20
                 and type(waits) is bytes and 0 < len(waits) <= 8192
                 and all(_digest(value) for value in (trial.checkpoint, trial.package, trial.run_request,
                                                       trial.coordinator_argv, trial.interval.nonce, trial.waits))
                 and hashlib.sha256(waits).hexdigest() == trial.waits
                 and hashlib.sha256(record).hexdigest() == trial.checkpoint, "unverified installation record")
        bound = trial.interval.registration
        _require(ch._identifier(bound.project_id) and ps._valid(bound, bound.project_id)
                 and bound.admission == 1, "wrong held trial")
        project, package, proofs, digest, processes = json.loads(waits)
        _require(type(proofs) is list and len(proofs) == 3 and all(_digest(value) for value in proofs)
                 and tuple(proofs) == trial.proofs and type(processes) is list and len(processes) == 5, "incomplete launcher waits")
        identities = [pid for _, pid, _ in processes]
        _require(all(ch._number(pid, 2) and pid < 2**31 for pid in identities)
                 and len(set(identities)) == 5, "unconfirmed launcher identity")
        roles = ("launcher", "control", "git", "vm", "owner")
        _same([project, package, digest, processes], [bound.project_id, trial.package, trial.checkpoint,
              [[role, pid, 0] for role, pid in zip(roles, identities, strict=True)]])
        data = decode_evidence(record)
        info = data["checkpoint"]
        pid, generation = data["coordinator"]
        _require(type(generation) is str and type(info) is dict, "malformed retained writer")
        owner = decode_evidence(generation.encode())
        started = owner["started"]
        _require(ch._number(pid, 2) and pid < 2**31 and pid not in identities
                 and type(started) is list and len(started) == 2 and ch._number(started[0])
                 and ch._number(started[1], 0) and started[1] < 1000000
                 and generation.encode() == canonical_json({"pid": pid, "started": started}),
                 "invalid retained coordinator")
        source = bytes.fromhex(info["authorization"])
        authorization = decode_evidence(source)
        _require(source == canonical_json(authorization) and authorization["git"]["owner"] == generation
                 and all(_digest(value) for value in (info["candidate"], info["git"], info["vm"], data["init"])),
                 "wrong retained writer")
        disk = info["disk"]
        pin = profile_disk.Pin(**(disk | {key: tuple(disk[key]) for key in ("file", "directory")}))
        expected = {"interval": interval_wire(trial.interval), "environment": bound.installation,
                    "authorization": source.hex(), "request": trial.run_request, "candidate": info["candidate"],
                    "git": info["git"], "vm": info["vm"], "disk": asdict(pin)}
        _require(record == ch._encode({"checkpoint": expected, "init": data["init"],
                 "coordinator": [pid, generation], "operation": trial.coordinator_argv}),
                 "changed retained registration")
        return profile_recovery.HeldCheckpoint(trial.interval, bound.installation, source, trial.run_request,
                                               info["candidate"], info["git"], info["vm"], pin, data["init"],
                                               trial.init_operation)
