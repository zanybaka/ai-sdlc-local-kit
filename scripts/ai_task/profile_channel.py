
from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import select
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

_LIMIT = 1 << 20
_ID = re.compile("[0-9a-f]{32}")


class Refused(RuntimeError):
    """The caller must retain data and cannot report clean."""


def _require(condition, reason="invalid profile frame"):
    if not condition:
        raise Refused(reason)


def _remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    _require(math.isfinite(left) and left > 0, "profile deadline expired")
    return left


def _exchange_deadline(deadline: float) -> float:
    _remaining(deadline)
    return min(deadline, time.monotonic() + 60)


def _idle(peer: socket.socket) -> None:
    # EOF and pipelined commands both invalidate the current exchange.
    _require(not select.select([peer], [], [], 0)[0], "profile channel lost or busy")


def _encode(body: dict) -> bytes:
    return json.dumps(body, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()


def _send(peer: socket.socket, body: dict, deadline: float) -> None:
    data = _encode(body)
    _require(len(data) <= _LIMIT)
    peer.settimeout(_remaining(deadline))
    peer.sendall(len(data).to_bytes(4, "big") + data)


def _read(peer: socket.socket, size: int, deadline: float) -> bytes:
    data = bytearray()
    while len(data) < size:
        peer.settimeout(_remaining(deadline))
        # Darwin can silently omit SCM_RIGHTS with a zero-length control buffer.
        chunk, ancillary, flags, _ = peer.recvmsg(size - len(data), socket.CMSG_SPACE(4096),
                                                  getattr(socket, "MSG_CMSG_CLOEXEC", 0))
        for level, kind, content in ancillary:
            if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                for descriptor in array.array("i", content):
                    os.close(descriptor)
        _require(not ancillary and not flags & socket.MSG_CTRUNC, "unexpected ancillary data")
        _require(chunk, "incomplete profile frame")
        data.extend(chunk)
    return bytes(data)


def _unique(pairs):
    body = dict(pairs)
    _require(len(body) == len(pairs))
    return body


def _receive(peer: socket.socket, deadline: float) -> dict:
    size = int.from_bytes(_read(peer, 4, deadline), "big")
    _require(0 < size <= _LIMIT)
    data = _read(peer, size, deadline)
    try:
        body = json.loads(data.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise Refused("invalid profile JSON") from exc
    _require(type(body) is dict)
    return body


def _number(value, minimum=1):
    return type(value) is int and minimum <= value < 2**63 - 1


def _identifier(value):
    return isinstance(value, str) and _ID.fullmatch(value)


@dataclass(frozen=True)
class Request:
    project: str
    epoch: int
    admission: int
    operation: str
    revision: int
    action: str
    resource: str | None = None

    def __post_init__(self):
        _require(_identifier(self.project) and _identifier(self.operation)
                 and _number(self.epoch) and _number(self.admission) and _number(self.revision, 0))
        _require((self.action == "status" and self.resource is None)
                 or (self.action == "retry" and _identifier(self.resource)))

    def body(self) -> dict:
        args = {"action": self.action}
        if self.resource is not None:
            args["resource"] = self.resource
        return {"version": 1, "project": self.project, "epoch": self.epoch,
                "admission": self.admission, "operation": self.operation,
                "revision": self.revision, "command": "lifecycle", "args": args}

    def digest(self) -> bytes:
        return hashlib.sha256(_encode(self.body())).digest()

    @classmethod
    def parse(cls, body: dict) -> Request:
        _require(body.keys() == {"version", "project", "epoch", "admission", "operation",
                                 "revision", "command", "args"})
        _require(type(body["version"]) is int and body["version"] == 1 and body["command"] == "lifecycle")
        args = body["args"]
        _require(type(args) is dict and (args.keys() == {"action"}
                 or (args.keys() == {"action", "resource"} and args["resource"] is not None)))
        return cls(body["project"], body["epoch"], body["admission"], body["operation"],
                   body["revision"], args["action"], args.get("resource"))


def _response(request: Request, revision: int, *, replay: bool) -> dict:
    _require(_number(revision, 0))
    return {"operation": request.operation, "code": 1, "result": {"revision": revision},
            "held": "simulation_only", "replay": replay}


def client(peer: socket.socket, request: Request, deadline: float) -> dict:
    """Use the inherited endpoint once. Accept only a complete, explicitly held response."""
    with peer:
        peer.set_inheritable(False)
        _send(peer, request.body(), deadline)
        reply = _receive(peer, deadline)
        result = reply.get("result")
        _require(type(result) is dict and type(reply.get("replay")) is bool)
        expected = _response(request, result.get("revision"), replay=reply["replay"])
        _require(type(reply.get("code")) is int and reply == expected)
        if request.action == "status":
            _require(not reply["replay"] and result["revision"] == request.revision)
        else:
            _require(result["revision"] > request.revision)
        _remaining(deadline)
        return reply


def trial_client(args: list[str]) -> int:
    """Only echo a typed trial request on inherited local stdin. No project access."""
    try:
        _require(os.name == "posix" and len(args) == 2 and len(args[0]) <= _LIMIT)
        deadline = _exchange_deadline(float(args[1]))
        body = json.loads(args[0], object_pairs_hook=_unique)
        _require(type(body) is dict and _encode(body).decode() == args[0])
        request = Request.parse(body)
        with socket.socket(fileno=0) as peer:
            _require(peer.family == socket.AF_UNIX and peer.type == socket.SOCK_STREAM)
            reply = client(peer, request, deadline)
        print(_encode(reply).decode(), flush=True)
        return reply["code"]
    except (OSError, ValueError, OverflowError, RecursionError, Refused):
        return 2


class TrialCoordinator:
    """Model one live coordinator. Losing this object ends the trial."""

    def __init__(self, current: Callable[[], tuple[str, int, int]], revision: Callable[[], int],
                 simulate: Callable[[Request], int]):
        self.current = current
        self.revision = revision
        self.simulate = simulate
        self.lock = threading.Lock()
        self.receipts: dict[str, tuple[bytes, int | None]] = {}

    def check(self, request: Request) -> None:
        project, epoch, admission = self.current()
        _require(_number(epoch) and _number(admission) and project == request.project
                 and epoch == request.epoch and admission == request.admission, "profile binding changed")

    def dispatch(self, request: Request, check_channel: Callable[[], None]) -> dict:
        _require(self.lock.acquire(blocking=False), "coordinator busy")
        try:
            self.check(request)
            check_channel()
            digest = request.digest()
            previous = self.receipts.get(request.operation)
            if previous is not None:
                body, revision = previous
                _require(body == digest, "operation conflict")
                _require(revision is not None, "unconfirmed operation")
                return _response(request, revision, replay=True)
            observed = self.revision()
            _require(_number(observed, 0) and observed == request.revision, "stale revision")
            if request.action == "status":
                return _response(request, observed, replay=False)
            # A lost effect may predate the revision update. A fresh id does
            # not reconcile it. This trial has one writer and no recovery.
            _require(all(value is not None for _, value in self.receipts.values()), "unconfirmed operation")
            self.check(request)
            check_channel()
            self.receipts[request.operation] = (digest, None)
            revision = self.simulate(request)
            # A client may have gone away. Confirm from the live owner and
            # resource before acknowledging even a later replay.
            self.check(request)
            actual = self.revision()
            self.check(request)
            _require(_number(revision) and _number(actual) and actual == revision > observed,
                     "unconfirmed revision")
            response = _response(request, revision, replay=False)
            self.receipts[request.operation] = (digest, revision)
            return response
        finally:
            self.lock.release()


class _Coordinator(Protocol):
    def check(self, request: Request) -> None: ...
    def dispatch(self, request: Request, check_channel: Callable[[], None]) -> dict: ...


class TrialOwner:
    """The scenario driver keeps the control endpoint. No named listener or CLI fallback."""

    def __init__(self, coordinator: _Coordinator, approved: tuple[Request, ...], expires: float,
                 *, control: socket.socket | None = None):
        _remaining(expires)
        if control is not None:
            _require(control.family == socket.AF_UNIX and control.type == socket.SOCK_STREAM)
            control.set_inheritable(False)
        for request in approved:
            coordinator.check(request)
        self.coordinator = coordinator
        self.approved = frozenset(request.digest() for request in approved)
        self.expires = expires
        self.pid = os.getpid()
        self.busy = threading.Lock()
        if control is None:
            self._control, self._launcher = socket.socketpair()
        else:
            self._control, self._launcher = control, None

    def take_launcher(self) -> socket.socket:
        _require(self._launcher is not None and self.pid == os.getpid())
        launcher, self._launcher = self._launcher, None
        return launcher

    def close(self) -> None:
        if self._launcher is not None:
            self._launcher.close()
        self._control.close()

    def _check_control(self) -> None:
        try:
            _idle(self._control)
        except (OSError, ValueError, Refused):
            self.close()
            raise

    _parse = staticmethod(Request.parse)

    def _next(self, deadline: float) -> Request:
        _require(self._control.fileno() != -1, "control channel closed")
        try:
            body = _receive(self._control, deadline)
        except (OSError, Refused):
            # A truncated frame leaves no trustworthy boundary for another request.
            self.close()
            raise
        self._check_control()
        expected = self._parse(body)
        _require(expected.digest() in self.approved, "request outside profile session")
        self.coordinator.check(expected)
        self._check_control()
        _remaining(deadline)
        return expected

    def _command_deadline(self, expected: Request, limit: float, initial: float) -> float:
        return initial

    def serve(self, start: Callable[[socket.socket, Request, float], subprocess.Popen],
              deadline: float) -> dict:
        """Start one fixed trial client after checking the controller's exact request."""
        limit = min(self.expires, deadline)
        deadline = min(self.expires, _exchange_deadline(deadline))
        _require(self.pid == os.getpid() and self.busy.acquire(blocking=False), "profile owner busy")
        try:
            expected = self._next(deadline)
            deadline = min(limit, self._command_deadline(expected, limit, deadline))
            peer, child = socket.socketpair()
            with peer, child:
                process = start(child, expected, deadline)
                try:
                    child.close()

                    def check_channel():
                        _remaining(deadline)
                        self._check_control()
                        _idle(peer)

                    request = self._parse(_receive(peer, deadline))
                    _require(request.digest() == expected.digest(), "client request changed")
                    reply = self.coordinator.dispatch(request, check_channel)
                    self.coordinator.check(request)
                    check_channel()
                    _send(peer, reply, deadline)
                    _require(process.wait(timeout=_remaining(deadline)) == reply["code"], "client failed")
                    return reply
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)
        finally:
            self.busy.release()
