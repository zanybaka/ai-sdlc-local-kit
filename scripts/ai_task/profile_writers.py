"""The trusted launcher supplies immutable programs and fixed commands, never
client arguments. This witnesses a child, not authorization or revocation
of the volume. The owner must independently verify its end of the data
channel, confinement of handles, storage and all other writers.
"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import select
import socket
import subprocess
import sys
import threading
from contextlib import ExitStack, closing
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from ai_task import profile_channel as channel
from ai_task import profile_disk, profile_launch
from ai_task import profile_scope as scope
from ai_task.claude_attempt import _native_files
from ai_task.profile_children import Children, Exit, Unconfirmed
from ai_task.project_mode import LifecycleError, _identity

if TYPE_CHECKING:
    from ai_task.profile_queries import Plan

# Only this isolated bootstrap runs before registration. A lost launcher
# closes the sole copy of the gate. The target never inherits it.
_GATE = """
import os, select, sys
os.umask(0o077)
gate = int(sys.argv[1])
os.write(1, b'R')
if not select.select([gate], [], [], float(sys.argv[2]))[0] or os.read(gate, 1) != b'G':
    os._exit(125)
os.close(gate)
if sys.argv[3]:
    import fcntl
    sources = tuple(map(int, sys.argv[3].split(",")))
    if len(sources) != 4 or len(set(sources)) != 4 or min(sources) < 3:
        os._exit(125)
    copies = [fcntl.fcntl(fd, fcntl.F_DUPFD, 7) for fd in sources]
    for fd in sources:
        os.close(fd)
    for slot, fd in enumerate(copies, 3):
        os.dup2(fd, slot, inheritable=True)
        os.close(fd)
os.execv(sys.argv[4], sys.argv[4:])
"""
# Darwin sys/event.h. NOTE_EXITSTATUS requests the native wait status in data.
_EXITSTATUS = 0x04000000
# scripts/ai-task-macos/runner.m emits these after checking the actual
# delegate callbacks and both serial channels, before its nonce-bound reply.
_GUEST = (
    b"running shares=0 disks=2\nguestDidStopVirtualMachine stopped=1\n"
    b"VZWRITER serial=closed\nrunning shares=0 disks=1\nguestDidStopVirtualMachine stopped=1\n"
    b"VZDENIED serial=closed\n"
)


def _require(condition, reason: str) -> None:
    if not condition:
        raise Unconfirmed(reason)


def argv_digest(argv) -> str:
    """Both parties independently pin the exact arguments before the gate opens."""
    return hashlib.sha256(channel._encode([os.fspath(arg) for arg in argv])).hexdigest()


def _channels(stack, peers, *reserved):
    if type(peers) in (tuple, list):
        for peer in peers:
            if isinstance(peer, socket.socket):
                stack.callback(peer.close)
    _require(type(peers) is tuple and len(peers) == 4 and all(
        type(peer) is socket.socket and peer.fileno() >= 3 and peer.family == socket.AF_UNIX
        and peer.type == socket.SOCK_STREAM and not peer.getsockname() and not peer.getpeername()
        for peer in peers
    ), "expected four private Git channels")
    sockets = peers + reserved
    fds = tuple(sock.fileno() for sock in sockets)
    _require(len(set(fds)) == len(fds), "duplicate Git channel")
    # dup() preserves the open file description, including O_NONBLOCK.
    # Probe the dedicated endpoints before either side starts using them.
    blocking = tuple(map(os.get_blocking, fds))
    for i, fd in enumerate(fds):
        try:
            os.set_blocking(fd, not blocking[i])
            _require(all(os.get_blocking(other) == blocking[j] for j, other in enumerate(fds) if i != j),
                     "aliased Git channel")
        finally:
            os.set_blocking(fd, blocking[i])
    for peer in peers:
        peer.set_inheritable(False)


def _binding(interval, argv, challenges):
    body = {"interval": interval, "operation": argv_digest(argv), "channels": challenges}
    return {"state": "git-bound", "digest": hashlib.sha256(channel._encode(body)).hexdigest()}


def bind_git_peers(control: socket.socket, peers: tuple[socket.socket, ...], interval: scope.Interval,
                   argv: tuple[str, ...], deadline: float) -> None:
    """Owner side, immediately after opened. Keep all endpoints only on success."""
    from ai_task.profile_git import _PHASES

    try:
        with ExitStack() as stack:
            stack.callback(control.close)
            _channels(stack, peers, control)
            _require(type(interval) is scope.Interval and type(argv) is tuple and len(argv) >= 4
                     and argv[-4] == "--git-trial", "unexpected Git trial binding")
            challenges = [{"phase": phase, "nonce": secrets.token_hex(32)} for phase in _PHASES]
            for peer, challenge in zip(peers, challenges, strict=True):
                channel._idle(peer)
                channel._send(peer, challenge, deadline)
            expected = _binding(asdict(interval), argv, challenges)
            _require(channel._encode(channel._receive(control, deadline)) == channel._encode(expected),
                     "wrong Git channel binding")
            for peer in peers:
                channel._idle(peer)
            channel._send(control, expected | {"state": "git-confirmed"}, deadline)
            stack.pop_all()
    except (OSError, ValueError, channel.Refused, Unconfirmed) as exc:
        raise LifecycleError("unconfirmed Git channels") from exc


def _confirm_git_peers(control, peers, interval, argv, deadline):
    from ai_task.profile_git import _PHASES

    challenges = []
    seen = set()
    for peer, phase in zip(peers, _PHASES, strict=True):
        ready, _, _ = select.select([peer, control], [], [], channel._remaining(deadline))
        _require(ready == [peer], "lost Git binding channel")
        body = channel._receive(peer, deadline)
        nonce = body.get("nonce")
        _require(body == {"phase": phase, "nonce": nonce} and type(nonce) is str
                 and bool(re.fullmatch("[0-9a-f]{64}", nonce)) and nonce not in seen,
                 "different Git channel")
        seen.add(nonce)
        challenges.append(body)
    expected = _binding(interval, argv, challenges)
    channel._idle(control)
    channel._send(control, expected, deadline)
    _require(channel._encode(channel._receive(control, deadline))
             == channel._encode(expected | {"state": "git-confirmed"}), "Git channels refused")
    for peer in peers:
        channel._idle(peer)
        peer.setblocking(True)


def git_cwd(cwd: Path) -> dict:
    """The owner and launcher derive this independently before admitting Git."""
    _require(cwd.resolve(strict=True) == cwd, "aliased Git directory")
    before = cwd.lstat()
    directory = _identity(cwd)
    _require(os.path.samestat(before, cwd.lstat()), "Git directory changed")
    return {"path": str(cwd), "directory": directory, "device": before.st_dev, "inode": before.st_ino}


def _verify_cwd(pid: int, cwd: Path, expected: dict) -> None:
    _require(_native_files(pid)[1] == [expected["device"], expected["inode"]]
             and git_cwd(cwd) == expected, "gated Git directory changed")


def _opened(control: socket.socket, deadline: float) -> dict:
    frame = channel._receive(control, deadline)
    try:
        body = frame["interval"]
        binding = scope.Registration(**body["registration"])
        interval = scope.Interval(binding, body["nonce"])
    except (KeyError, TypeError) as exc:
        raise Unconfirmed("missing writer interval") from exc
    _require(frame == {"state": "opened", "interval": asdict(interval)}
             and channel._identifier(binding.project_id) and scope._valid(binding, binding.project_id)
             and type(interval.nonce) is str and re.fullmatch("[0-9a-f]{64}", interval.nonce),
             "invalid writer interval")
    channel._idle(control)
    return body


def _watch(queue, pid: int) -> None:
    flags = select.KQ_NOTE_EXEC | select.KQ_NOTE_FORK | select.KQ_NOTE_EXIT | _EXITSTATUS
    change = select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=flags)
    queue.control([change], 0, 0)


class _ControlLost(Unconfirmed):
    pass


def _terminal(queue, pid: int, deadline: float, *, seen: int = 0) -> int:
    # Darwin coalesces events. Even a fork that has already exited vetoes
    # this direct-only profile. A census at the end cannot detect that case.
    expected = select.KQ_NOTE_EXEC | select.KQ_NOTE_EXIT | _EXITSTATUS
    # Framework Python may exec its interpreter again. Darwin coalesces
    # exec notifications too, so no count of them establishes image trust.
    while True:
        events = queue.control([], 1, channel._remaining(deadline))
        _require(len(events) == 1, "writer event missing")
        event = events[0]
        if event.filter == select.KQ_FILTER_READ:
            raise _ControlLost("writer control interrupted")
        _require(event.ident == pid and event.filter == select.KQ_FILTER_PROC
                 and not event.flags & select.KQ_EV_ERROR, "writer watch lost")
        _require(not event.fflags & select.KQ_NOTE_FORK, "unaccounted writer descendant")
        _require(event.fflags and not event.fflags & ~expected, "unexpected writer event")
        seen |= event.fflags
        if seen & select.KQ_NOTE_EXIT:
            _require(seen == expected and event.flags & select.KQ_EV_EOF, "unconfirmed writer image or exit")
            return os.waitstatus_to_exitcode(event.data)


def _vm_failure(stream) -> str:
    """Preserve only a bounded, known stage. No guest text or stop authority."""
    from ai_task.mac_isolation import _REFUSALS

    fd = stream.fileno()
    os.set_blocking(fd, False)
    data = os.read(fd, 4097)
    if len(data) <= 4096 and data.endswith(b"\n") and os.read(fd, 1) == b"":
        for line in data.split(b"\n"):
            if line in _REFUSALS:
                return "writer exit unconfirmed, " + _REFUSALS[line]
    return "writer exit unconfirmed"


def _output(stream, expected: bytes) -> None:
    fd = stream.fileno()
    os.set_blocking(fd, False)
    _require(os.read(fd, len(expected) + 1) == expected and os.read(fd, 1) == b"",
             "missing or unexpected writer output")
    stream.close()


def _discard(process: subprocess.Popen) -> None:
    # Failure cleanup only. Never report a receipt from Popen.wait/poll.
    if process.stdin is not None:
        process.stdin.close()
    process.stdout.close()
    process.stderr.close()
    try:
        # The control channel has already closed. Give a trusted parent a
        # bounded chance to reap any unexpected descendant before cleanup.
        process.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


class Writers:
    """One-use witness. Takes ownership of both supplied endpoints."""

    def __init__(self, control: socket.socket, deadline: float):
        self._control = control
        self._deadline = deadline
        self._owner = os.getpid(), threading.current_thread()

    def run(self, launch: profile_launch.Launch, *, peer: socket.socket, issuance: Plan | None = None,
            git_peers: tuple[socket.socket, ...] = (), status_only: bool = False) -> Exit:
        """Consume the coordinator channel and, for an approved plan, four Git endpoints."""
        with peer, self._control, ExitStack() as stack:
            if issuance is not None or git_peers != ():
                try:
                    _channels(stack, git_peers, peer, self._control)
                except OSError as exc:
                    raise Unconfirmed("invalid Git endpoints") from exc
                _require(issuance is not None, "missing Git plan")
            plan = profile_launch.checked(launch, "coordinator", issuance=issuance, status_only=status_only)
            _require(peer.family == socket.AF_UNIX and peer.type == socket.SOCK_STREAM
                     and peer.fileno() != self._control.fileno(), "unsupported coordinator")
            return self._run("coordinator", plan.argv, plan.cwd, peer, plan.env, git_peers=git_peers)

    def git(self, launch: profile_launch.Launch, *, step=None) -> Exit:
        """Observe one confined Git command selected by the installation."""
        with self._control:
            plan = profile_launch.checked(launch, "git")
            _require(plan.argv[4:6] != ("update-ref", "--stdin") or step is not None,
                     "missing prepared Git transaction")
            return self._run("git", plan.argv, plan.cwd, None, plan.env, step=step)

    def vm(self, runtime: Path, out: Path, *, nonce: str, pin: profile_disk.Pin) -> Exit:
        with self._control:
            _require(channel._identifier(nonce), "invalid VM request")
            launch = profile_launch.vm(runtime, out, nonce)
            profile_disk.verify(out, nonce, pin, written=False)
            reply = f"DISK-STOPPED {nonce}\n".encode()
            return self._run("vm", launch.argv, runtime, None, {}, reply, _GUEST, out=out, disk=pin)

    def _run(self, role, args, cwd, peer, env, stdout=b"", stderr=b"", *, step=None, out=None, disk=None,
             git_peers=()) -> Exit:
        control, deadline = self._control, self._deadline
        _require(sys.platform == "darwin" and os.getuid() == os.geteuid() != 0
                 and self._owner == (os.getpid(), threading.current_thread())
                 and control.family == socket.AF_UNIX and control.type == socket.SOCK_STREAM
                 and Path(args[0]).is_absolute() and cwd.is_absolute()
                 and env.keys() <= {"HOME", "PATH", "TMPDIR", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_NOSYSTEM",
                                    "GIT_EXEC_PATH", "GIT_TERMINAL_PROMPT", "GIT_NO_REPLACE_OBJECTS",
                                    "GIT_NO_LAZY_FETCH"},
                 "unsupported writer launch")
        control.set_inheritable(False)
        try:
            interval = _opened(control, deadline)
            if git_peers:
                _require(role == "coordinator" and args[-4] == "--git-trial", "unexpected Git endpoints")
                _confirm_git_peers(control, git_peers, interval, args, deadline)
            descriptors = tuple(sock.fileno() for sock in git_peers)
            directory = git_cwd(cwd) if role == "git" else None
            slot = git_cwd(out) if out is not None else None
            if step is not None:
                from ai_task.profile_git import Step
                _require(role == "git" and type(step) is Step and step.matches(args, cwd, interval),
                         "unexpected Git plan")
            interactive = step is not None and step.phase == "ref"
            stdin = peer if peer is not None else (subprocess.PIPE if interactive else subprocess.DEVNULL)
            children = Children((role,))
            with ExitStack() as stack:
                queue = stack.enter_context(closing(select.kqueue()))
                read, write = os.pipe()
                gate = stack.enter_context(os.fdopen(read, "rb", buffering=0))
                release = stack.enter_context(os.fdopen(write, "wb", buffering=0))

                verified = False

                def close_failed_control():
                    if not verified:
                        control.close()
                        release.close()
                        if isinstance(sys.exc_info()[1], _ControlLost):
                            proc.kill()

                def launch():
                    process = subprocess.Popen(
                        [sys.executable, "-I", "-B", "-S", "-c", _GATE, str(read),
                         str(channel._remaining(deadline)), ",".join(map(str, descriptors)), *args],
                        cwd=cwd, stdin=stdin,
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True, pass_fds=(read, *descriptors),
                        env=env, start_new_session=True,
                    )
                    stack.callback(_discard, process)
                    stack.callback(close_failed_control)
                    return process

                proc = children.start(role, launch)
                gate.close()
                if peer is not None:
                    peer.close()
                for sock in git_peers:
                    sock.close()
                _require(select.select([proc.stdout], [], [], channel._remaining(deadline))[0]
                         and os.read(proc.stdout.fileno(), 1) == b"R", "writer gate unavailable")
                generation = children.bind(role)
                _watch(queue, proc.pid)
                _require(children.bind(role) == generation and os.getpgid(proc.pid) == proc.pid,
                         "writer changed before registration")
                identity = {"pid": proc.pid, "generation": generation, "role": role,
                            "interval": interval, "operation": argv_digest(args)}
                if directory is not None:
                    _verify_cwd(proc.pid, cwd, directory)
                    identity["cwd"] = directory
                if slot is not None:
                    identity["slot"] = slot
                    identity["disk"] = disk.digest()
                if step is not None:
                    identity["plan"] = step.digest()
                channel._idle(control)
                channel._send(control, {"state": "registered", **identity}, deadline)
                reply = channel._receive(control, deadline)
                _require(channel._encode(reply) == channel._encode({"state": "admitted", **identity}),
                         "writer registration refused")
                _require(children.bind(role) == generation and os.getpgid(proc.pid) == proc.pid,
                         "writer changed after registration")
                if directory is not None:
                    _verify_cwd(proc.pid, cwd, directory)
                if slot is not None:
                    _require(profile_launch.vm(cwd, out, args[-1]).argv == args and git_cwd(out) == slot,
                             "guest slot changed before admission")
                    profile_disk.verify(out, args[-1], disk, written=False)
                children.stop_admission()
                # Monitor control even for a blocked writer. The prepared
                # Git transaction alone expects one more owner decision.
                watch = select.kevent(control, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)
                queue.control([watch], 0, 0)
                channel._idle(control)
                channel._remaining(deadline)
                _require(release.write(b"G") == 1, "writer gate lost")
                release.close()
                if interactive:
                    seen = step.prepare(proc, control, identity, queue, deadline)
                    status = _terminal(queue, proc.pid, deadline, seen=seen)
                else:
                    status = _terminal(queue, proc.pid, deadline)
                receipt = children.collect(role, deadline)
                _require(receipt.generation == generation and receipt.code == status, "writer exit unconfirmed")
                if status != 0:
                    raise Unconfirmed(_vm_failure(proc.stderr) if role == "vm" else "writer exit unconfirmed")
                _output(proc.stdout, stdout)
                _output(proc.stderr, stderr)
                if slot is not None:
                    _require(git_cwd(out) == slot, "guest slot changed during command")
                    profile_disk.verify(out, args[-1], disk, written=True)
                verified = True
            channel._idle(control)
            channel._send(control, {"state": "exited", **identity,
                                    "status": receipt.code, "channels_closed": True}, deadline)
            return receipt
        except (OSError, LifecycleError, channel.Refused) as exc:
            raise Unconfirmed("writer supervision interrupted") from exc
