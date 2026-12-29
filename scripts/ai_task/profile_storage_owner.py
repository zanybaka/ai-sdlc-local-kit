"""The trusted installer measures the release, holds both gates and creates the
socket pairs before dropping privileges. It must seal and detach independently
on *every* exit. Neither a client acknowledgement nor this module reports clean.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import time
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path

if __name__ == "__main__":
    if not (sys.platform == "darwin" and sys.flags.isolated and sys.flags.no_site
            and sys.flags.dont_write_bytecode and not sys.flags.optimize and len(sys.argv) == 1
            and 500_000 <= os.getuid() == os.geteuid() < 1_000_000):
        raise SystemExit(2)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai_task import profile_channel as ch
from ai_task import (
    profile_cli,
    profile_commands,
    profile_confinement,
    profile_launch,
    profile_queries,
    profile_receipt_copy,
    profile_receipts,
    profile_registry,
    profile_volume,
    profile_writers,
    runs,
)
from ai_task import profile_owner as host
from ai_task import profile_scope as ps
from ai_task import writer_barrier as wb
from ai_task.claude_attempt import _process
from ai_task.profile_children import Unconfirmed
from ai_task.profile_exchange import Batch
from ai_task.profile_scope import _require
from ai_task.project_mode import LifecycleError, _identity, _private, present


def managed_client_rules(runtime: Path) -> str:
    """The client inherits one anonymous data channel and no checkout access."""
    binary, blank = runtime / "python/bin/python3", runtime / "blank"
    _require(runtime.is_absolute() and runtime.name == "runtime"
             and blank.is_dir() and blank.resolve(strict=True) == blank
             and all(path.is_file() and path.resolve(strict=True) == path for path in (
                 runtime / "managed-outputs.v1", runtime / "bin/ai-task", binary, runtime / "scripts/ai-task.py",
             )), "expected physical managed client package")
    rules = profile_confinement._rules(runtime, binary, blank, installer=True)
    return rules + '(allow process-exec (literal "/bin/bash"))\n'


def client_argv(runtime: Path, command: profile_cli.Command, deadline: float) -> tuple[str, ...]:
    ps._time_left(deadline)
    _require(type(command) is profile_cli.Command and runtime.is_absolute(), "invalid managed output client")
    return ("/bin/bash", "--noprofile", "--norc", "-p", str(runtime / "bin/ai-task"), "--profile-trial",
            ch._encode(command.body()).decode(), str(deadline), *command.argv)


def _requests(project: str, base: str, mode: str) -> tuple[profile_cli.Command, ...]:
    if mode == "pair":
        return tuple(profile_cli.Command(project, 1, 1, f"{op:032x}", revision, argv)
                     for op, revision, argv in zip((1, 2, 3, 4, 4), profile_cli.OUTPUT_REVISIONS,
                                                   profile_cli.output_sequence(base), strict=True))
    _require(mode == "queue", "unsupported managed output plan")
    commands = profile_cli.queue_commands(project, base)
    _require(type(commands) is tuple and len(commands) == 87 and commands[-3] == commands[-2] == commands[-1]
             and all(type(c) is profile_cli.Command and c.project == project and c.epoch == c.admission == 1
                     for c in commands), "invalid managed output queue")
    return commands


def _controller(peer, requests, deadline):
    for request in requests:
        host._same(ch._receive(peer, deadline), {"ready": request.digest().hex()})
        ch._send(peer, request.body(), deadline)
    host._same(ch._receive(peer, deadline), {"held": "simulation_only", "count": len(requests)})
    host._eof(peer, deadline)


def _launcher(root, channel, peer, deadline):
    launch = profile_launch.coordinator(root)
    result = profile_writers.Writers(channel, deadline).run(launch, peer=peer)
    _require(result.role == "coordinator" and result.code == 0 and result.generation is not None
             and peer.fileno() == channel.fileno() == -1, "unconfirmed coordinator exit")
    evidence = ch._encode([{"role": result.role, "pid": result.pid, "generation": result.generation,
                            "operation": profile_writers.argv_digest(launch.argv), "status": result.code,
                            "waited": True, "channels_closed": True}])
    _require(0 < len(evidence) <= 4096 and os.write(1, evidence) == len(evidence), "lost coordinator wait")


def _installer_peer(peer: socket.socket, parent: int) -> None:
    host._prepare(peer)
    uid, gid = ctypes.c_uint32(), ctypes.c_uint32()
    # Darwin sys/un.h, SOL_LOCAL / LOCAL_PEERPID. All pairs were created
    # by the same root installer before the independent roles were spawned.
    _require(parent == os.getppid() and parent > 1 and not peer.getsockname() and not peer.getpeername()
             and ctypes.CDLL(None).getpeereid(peer.fileno(), ctypes.byref(uid), ctypes.byref(gid)) == 0
             and uid.value == 0 and peer.getsockopt(0, 2) == parent and parent == os.getppid(),
             "expected the installer's private endpoint")


def _channels(stack, fds, *, bootstrap=None):
    parent = os.getppid()
    checked = (*fds, bootstrap.fileno()) if bootstrap is not None else fds
    _require(all(type(fd) is int and 3 <= fd < 2**31 for fd in (fds if bootstrap is not None else fds[1:]))
             and len(set(checked)) == len(checked)
             and len({profile_registry._identity(os.fstat(fd)) for fd in checked}) == len(checked),
             "duplicate installer endpoint")
    peers = tuple(stack.enter_context(socket.socket(fileno=fd)) for fd in fds)
    for peer in peers:
        _installer_peer(peer, parent)
    return peers


def _runtime(root: Path) -> Path:
    _require(sys.platform == "darwin" and sys.flags.isolated and sys.flags.no_site and not sys.flags.optimize
             and sys.flags.dont_write_bytecode and 500_000 <= os.getuid() == os.geteuid() == os.getgid()
             == os.getegid() < 1_000_000 and profile_volume.native_path(root), "unsupported owner installation")
    runtime = root.parents[2] / "runtime"
    _require(Path(__file__) == runtime / "scripts/ai_task/profile_storage_owner.py"
             and Path(sys.executable) == runtime / "python/bin/python3" and Path.cwd() == runtime / "blank"
             and profile_volume.outputs_only(runtime), "wrong owner package")
    managed_client_rules(runtime)
    for path in (runtime, runtime / "blank", Path(sys.executable), Path(__file__), runtime / "bin/ai-task"):
        info = path.lstat()
        _require(info.st_uid == info.st_gid == 0 and not info.st_mode & 0o6022
                 and path.resolve(strict=True) == path, "untrusted owner package")
    return runtime


def _exchange(peer, request, expected, deadline):
    ch._idle(peer)
    ch._send(peer, request, deadline)
    host._same(ch._receive(peer, deadline), expected)
    ch._idle(peer)


def _check_client(process, command, reply):
    expected = profile_cli.response(command, reply["result"], False)
    host._same(reply, expected)
    del expected["result"]
    data = ch._encode(expected) + b"\n"
    _require(process.returncode == 1 and process.stdout is not None, "missing held client")
    fd = process.stdout.fileno()
    os.set_blocking(fd, False)
    _require(os.read(fd, len(data) + 1) == data and os.read(fd, 1) == b"", "unconfirmed client reply")


class _Clients(Batch):
    def __init__(self, requests, plan, target, controller, installer, observe):
        super().__init__(requests, self._client, controller, root=plan.root, receipts=target, inspection=plan)
        self.runtime = plan.root.parents[2] / "runtime"
        self.installer = installer
        self.observe = observe
        self.received = []
        self.client_ms = []
        self.child = None

    def _client(self, peer, command, deadline):
        _require(self.child is None and command == self.requests[self.position]
                 and self.position == len(self.received), "overlapping or unexpected client")
        rules = managed_client_rules(self.runtime)
        argv = client_argv(self.runtime, command, deadline)
        self.started_ns = time.monotonic_ns()
        self.child = subprocess.Popen([profile_confinement.SANDBOX, "-p", rules, *argv], env={},
                                      cwd=self.runtime / "blank", stdin=peer, stdout=subprocess.PIPE, close_fds=True)
        return self.child

    def advance(self, scope, writer, launcher, deadline, sequence, context):
        if self.position == len(self.requests):
            sequence = super().advance(scope, writer, launcher, deadline, sequence, context)
            ch._send(self.controller, {"held": "simulation_only", "count": self.position}, deadline)
            return sequence
        command = self.requests[self.position]
        ch._send(self.controller, {"ready": command.digest().hex()}, deadline)
        try:
            sequence = super().advance(scope, writer, launcher, deadline, sequence, context)
            _check_client(self.child, command, self.results[-1])
            self.client_ms.append((time.monotonic_ns() - self.started_ns + 999_999) // 1_000_000)
        finally:
            child, self.child = self.child, None
            if child is not None:
                if child.stdout is not None:
                    child.stdout.close()
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
        self._observe(deadline)
        return sequence

    def _observe(self, deadline):
        _require(self.position == len(self.results) == len(self.received) + 1, "missing output observation")
        self.received.append(self.results[-1]["result_sha256"])
        # The independent installer may hash an entire tree. The one-use
        # client has exited. Only the installed interval bounds this phase.
        if self.observe is not None:
            self.observe(self.position, tuple(json.loads(ch._encode(self.results))))
        if self.position < len(self.requests) and self.requests[self.position] == self.requests[self.position - 1]:
            _exchange(self.installer, {"action": "snapshot", "received": self.received},
                      {"snapshot": self.received}, deadline)
        ps._time_left(deadline)

    def complete(self):
        _require(self.finished and not self.stopped_held and self.child is None
                 and self.position == len(self.requests) == len(self.results) == len(self.client_ms)
                 and self.received == [reply["result_sha256"] for reply in self.results],
                 "incomplete installed batch")
        for request, reply in zip(self.requests, self.results, strict=True):
            host._same(reply, profile_cli.response(request, reply["result"], False))


def _registration(project, raw):
    binding = json.loads(raw, object_pairs_hook=ch._unique)
    _require(type(binding) is dict and binding.keys() == {"root", "common_git", "volume", "installation"}
             and ch._identifier(binding["volume"]) and ch._identifier(project)
             and all(host._digest(binding[key]) for key in ("root", "common_git", "installation")),
             "invalid installation binding")
    return ps.Registration(project_id=project, **binding, journal=secrets.token_hex(32), profile_version=1, admission=1)


def _directories(paths):
    result = []
    for path in paths:
        info = path.lstat()
        _require(stat.S_ISDIR(info.st_mode), "missing owner directory")
        result.append((info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid))
    return result


class _Authority:
    """The issuer confirms every immutable pin and independently witnesses detach."""

    def __init__(self, stamp, secure, launcher_pid, batch, channels, deadline):
        self.stamp = stamp
        self.secure = secure
        self.slot = secure / "registry"
        self.batch = batch
        self.installer = batch.installer
        self.channels = channels
        self.deadline = deadline
        self.root = batch.root
        self.launcher_pid = launcher_pid
        self.operation = profile_writers.argv_digest(profile_launch.coordinator(self.root).argv)
        self.attached = self.stopped = False
        self.bound = None
        self.files = {}
        self.paths = (self.root.parents[2], batch.runtime, self.root, self.root / ".git",
                      secure.parent, secure, self.slot)
        self.layout = _directories(self.paths)
        self.pin = profile_registry.Anchor(stamp, profile_registry._identity(_private(self.slot, directory=True)))
        self._match()
        _require(not present(self.root / ".ai-task") and set(os.listdir(secure)) == {"registry"}
                 and not os.listdir(self.slot), "expected unused owner slot")
        self._store(self.pin, deadline)

    def _match(self):
        _require(not self.stopped and self.layout == _directories(self.paths)
                 and profile_commands.roots(self.root) == (self.stamp.root, self.stamp.common_git),
                 "changed installed project")

    def _store(self, pin, deadline):
        profile_registry._check_pin(pin, self.stamp.project_id)
        _require(all(profile_receipts._pin(self.secure / ("pin-" + phase)) == saved
                     for phase, saved in self.files.items()), "earlier pin changed")
        body = ch._encode(asdict(pin))
        name = "pin-" + pin.phase
        directory = os.open(self.secure, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            _require(os.path.samestat(_private(self.secure, directory=True), os.fstat(directory)),
                     "unbound issuer directory")
            fd = os.open(name, os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as stream:
                _require(stream.write(body) == len(body), "short pin write")
                stream.flush()
                os.fsync(stream.fileno())
            os.fsync(directory)
        finally:
            os.close(directory)
        path = self.secure / name
        saved = profile_receipts._pin(path)
        _require(saved[2] == body, "changed owner pin")
        _exchange(self.installer, {"action": "record", "phase": pin.phase, "hash": hashlib.sha256(body).hexdigest()},
                  {"ack": pin.phase}, deadline)
        _require(profile_receipts._pin(path) == saved, "pin replaced during confirmation")
        self.files[pin.phase] = saved

    def verify(self, project_id, deadline):
        ch._idle(self.installer)
        ps._time_left(deadline)
        _require(project_id == self.stamp.project_id and self.pin.registration == self.stamp
                 and profile_receipts._pin(self.secure / ("pin-" + self.pin.phase)) == self.files[self.pin.phase],
                 "issuer pin changed")
        if self.stopped:
            _require(all(profile_receipts._pin(self.secure / ("pin-" + phase)) == saved
                         for phase, saved in self.files.items()), "detached owner history changed")
        return self.pin

    def publish(self, previous, current, deadline):
        _require(self.verify(self.stamp.project_id, deadline) == previous and current.registration == self.stamp
                 and (previous.phase, current.phase) in (("fresh", "open"), ("open", "closed"))
                 and self.stopped is (current.phase == "closed"), "unconfirmed issuer transition")
        self._store(current, deadline)
        self.pin = current
        return True

    def _interval(self):
        return ps.Interval(self.stamp, self.pin.nonce)

    def observe(self, nonce, deadline):
        pin = self.verify(self.stamp.project_id, deadline)
        _require(pin.phase == "open" and pin.nonce == nonce and (not self.attached or self.bound is not None),
                 "inactive issuer interval")
        self._match()
        return ps.Control(self._interval(), self.attached, True, True, True, True, True)

    def _check_process(self, pid, generation):
        _require(_process(self.launcher_pid).parent == os.getppid() and _process(pid).parent == self.launcher_pid
                 and os.getpgid(pid) == pid and wb._identity(pid) == generation, "coordinator changed")

    def bind_writer(self, interval, pid, generation, operation, deadline):
        ps._time_left(deadline)
        _require(self.bound is None and ps._matches(interval, self._interval())
                 and operation == self.operation, "unregistered coordinator")
        self._check_process(pid, generation)
        self.bound = (pid, generation)
        return True

    def attach(self, interval, deadline):
        ps._time_left(deadline)
        _require(ps._matches(interval, self._interval()) and self.bound is not None and not self.attached,
                 "unregistered issuer interval")
        self._check_process(*self.bound)
        self._match()
        self.attached = True

    def _copies(self):
        names = {self.batch.requests[0].operation + ext for ext in (".intent", ".result")}
        source = self.root.parent / "home/receipts"
        target = self.secure / "copy"
        _require(profile_receipt_copy._names(source) == profile_receipt_copy._names(target) == names and all(
            profile_receipts._pin(source / name)[2] == profile_receipts._pin(target / name)[2] for name in names
        ), "lost original receipts")

    def revoke(self, nonce):
        _require(self.attached and self.pin.nonce == nonce and self.bound is not None
                 and all(channel.fileno() == -1 for channel in self.channels), "incomplete shutdown")
        self.verify(self.stamp.project_id, self.deadline)
        self._match()
        self.batch.complete()
        self._copies()
        proof = secrets.token_hex(32)
        _exchange(self.installer, {"action": "detach", "challenge": proof, "coordinator": list(self.bound),
                                   "operation": self.operation, "received": self.batch.received},
                  {"detached": proof, "volume": self.stamp.volume, "launcher": self.launcher_pid,
                   "no_guest": True, "exclusive": True, "sealed": True}, self.deadline)
        _require(not os.access(self.root, os.R_OK), "unsealed output project")
        self.stopped = True
        return ps.Revocation(self._interval(), exclusive_through_detach=True, writers_stopped=True,
                             vms_stopped=True, flushed=True, channels_closed=True, handles_revoked=True,
                             volume_detached=True, storage_sealed=True)

    def verify_receipts(self, interval, digest, deadline):
        ps._time_left(deadline)
        _require(self.stopped and ps._matches(interval, self._interval()), "unconfirmed detached interval")
        target = self.secure / "copy"
        pins = {name: profile_receipts._pin(target / name) for name in profile_receipt_copy._names(target)}
        return host.receipt_digest(profile_registry._identity(_private(target, directory=True)), pins) == digest


def _run_owner(plan, requests, inputs, channels, deadline, observe, metrics):
    secure, raw, pid = inputs
    root = plan.root
    stamp = _registration(requests[0].project, raw)
    issuer = Path(secure)
    _require(re.fullmatch(r"/private/var/aitask-issuer-[0-9a-f]{16}/protected", secure) is not None
             and issuer.resolve(strict=True) == issuer and root.stat().st_dev != issuer.stat().st_dev
             and _identity(root)[0] == stamp.volume and _identity(root / ".git")[0] == stamp.volume,
             "wrong issuer storage")
    for gate in (issuer.parent, root.parents[2]):
        info = gate.lstat()
        _require(info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o710
                 and 1_000_000 <= info.st_gid < 1_700_000, "unverified access gate")
    _require(issuer.parent.stat().st_gid != root.parents[2].stat().st_gid, "shared issuer gate")
    profile_receipt_copy._storage(root, issuer, issuer / "registry")
    _require(_process(int(pid)).parent == os.getppid() and int(pid) != os.getpid(), "wrong coordinator launcher")
    _private(issuer, directory=True)
    installer, writer, launcher, controller = channels
    batch = _Clients(requests, plan, issuer / "copy", controller, installer, observe)
    authority = _Authority(stamp, issuer, int(pid), batch, channels[1:], deadline)
    host.serve(authority.slot, authority, stamp.project_id, register=True, deadline=deadline,
               writer=writer, launcher=launcher, batch=batch)
    batch.complete()
    _require(authority.stopped and authority.verify(stamp.project_id, deadline).phase == "closed",
             "unconfirmed final closure")
    if metrics is None:
        report = _measurements(batch)
    else:
        report = metrics(tuple(json.loads(ch._encode(batch.results))), list(batch.client_ms))
    _require(type(report) is dict, "missing installation measurements")
    ch._send(installer, {"action": "finished", "received": batch.received, "metrics": report}, deadline)


def _plan_digest(requests):
    return hashlib.sha256(ch._encode([request.body() for request in requests])).hexdigest()


def _measurements(batch):
    """Only confirmed observations, with the original held client status."""
    reports = [reply["result"] for request, reply in zip(batch.requests, batch.results, strict=True)
               if request.argv[0] == "housekeeping"]
    _require(reports and len(batch.client_ms) == len(batch.requests)
             and all(type(r["model_calls"]) is int and r["model_calls"] == 0 for r in reports),
             "unconfirmed command measurements")
    return {"plan": _plan_digest(batch.requests), "held": "simulation_only",
            "client_ms": list(batch.client_ms), "models": 0,
            "git_calls": [r["usage"]["git_calls"] for r in reports],
            **{name: [r["progress"][key] for r in reports] for name, key in (
                ("released", "released"), ("checked", "checked"), ("confirmed", "confirmed"),
                ("freed", "known_freed_bytes"))}}


def _serve(role, root, requests, base, inputs, channels, deadline, observe=None, metrics=None):
    plan = profile_queries.Plan(root, "OPEN-001", "one", base)
    if role == "control":
        _controller(channels[0], requests, deadline)
    elif role == "launcher":
        _launcher(root, *channels, deadline)
    else:
        _require(role == "owner", "unknown installed role")
        _run_owner(plan, requests, inputs, channels, deadline, observe, metrics)


def main(role: str, root: Path, project: str, base: str, extra: list[str], *,
         deadline: float, observe, metrics, mode: str = "queue") -> None:
    """Entry for the measured installer's private roles only. No listener or project discovery."""
    try:
        with ExitStack() as stack, host._transport(), runs.without_model_commands():
            _require(type(deadline) is float and 0 < deadline - time.monotonic() <= 3600
                     and type(extra) is list and all(type(value) is str for value in extra)
                     and len(extra) == {"control": 0, "launcher": 1, "owner": 6}.get(role)
                     and callable(observe) and callable(metrics), "invalid installation role")
            _runtime(root)
            descriptors = extra[3:] if role == "owner" else extra
            channels = _channels(stack, (0, *map(int, descriptors)))
            requests = _requests(project, base, mode)
            _serve(role, root, requests, base, extra[:3], channels, deadline, observe, metrics)
    except (Unconfirmed, subprocess.SubprocessError, OverflowError) as exc:
        raise LifecycleError("unconfirmed managed output session, retain data") from exc


def _admit(peer, stack):
    """One direct child of the installer, one approval and no inherited control in clients.

    The installer sends an absolute Darwin CLOCK_UPTIME_RAW deadline.
    Older system Python uses a process-local origin for time.monotonic().
    Never interpret an expired timestamp as a duration or renew it here.
    """
    parent = os.getppid()
    _installer_peer(peer, parent)
    ch._idle(peer)
    limit = time.monotonic() + 30
    challenge = {"version": 1, "pid": os.getpid(), "challenge": secrets.token_hex(32)}
    ch._send(peer, {"action": "bind", **challenge}, limit)
    frame = ch._receive(peer, limit)
    role, fds, deadline = frame["role"], frame["channels"], frame["deadline"]
    project, base, mode, area = (frame[key] for key in ("project", "base", "mode", "area"))
    _require(type(role) is str and type(fds) is list and len(fds) == {"owner": 4, "launcher": 2, "control": 1}.get(role)
             and type(deadline) is float and 0 < deadline - time.monotonic() <= 3600
             and type(area) is str and re.fullmatch("[0-9a-f]{16}", area) is not None
             and type(base) is str and re.fullmatch("[0-9a-f]{40}", base) is not None
             and type(project) is str and bool(ch._identifier(project)), "invalid installation approval")
    requests = _requests(project, base, mode)
    expected = {"action": "admit", **challenge, "role": role, "channels": fds, "deadline": deadline,
                "project": project, "base": base, "mode": mode, "area": area, "plan": _plan_digest(requests)}
    inputs = ()
    if role == "owner":
        issuer, launcher, binding = frame["issuer"], frame["launcher"], frame["binding"]
        _require(type(issuer) is str and re.fullmatch("[0-9a-f]{16}", issuer) is not None
                 and ch._number(launcher, 2) and launcher not in (os.getpid(), parent)
                 and type(binding) is dict, "missing owner binding")
        expected.update(issuer=issuer, launcher=launcher, binding=binding)
        inputs = (f"/private/var/aitask-issuer-{issuer}/protected", ch._encode(binding).decode(), launcher)
    host._same(frame, expected)
    root = Path(__file__).parents[3] / "private" / area / "project"
    channels = _channels(stack, fds, bootstrap=peer)
    # On Darwin a role using an inherited endpoint can change the PID
    # observed by its peer. Authenticate every endpoint before the installer
    # lets any role start using the work channels.
    limit = min(limit, deadline)
    ticket = hashlib.sha256(ch._encode(expected)).hexdigest()
    ch._idle(peer)
    ch._send(peer, {"ready": ticket}, limit)
    host._same(ch._receive(peer, limit), {"start": ticket})
    host._eof(peer, limit)
    _runtime(root)
    _require(os.getppid() == parent, "installer exited before admission")
    ps._time_left(deadline)
    return role, root, requests, base, inputs, channels, deadline


def _installed() -> int:
    """Measured executable only. The installer supplies all rights over private pairs."""
    try:
        with ExitStack() as stack, host._transport(), runs.without_model_commands():
            peer = stack.enter_context(socket.socket(fileno=0))
            approval = _admit(peer, stack)
            _serve(*approval)
        return 0
    except (LifecycleError, Unconfirmed, subprocess.SubprocessError, OverflowError):
        return 2


if __name__ == "__main__":
    raise SystemExit(_installed())
