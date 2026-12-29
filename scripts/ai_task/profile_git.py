"""The installation fixes the project, interval, runtime, task and commit at both
ends. No client-supplied paths or argv. The coordinator's read-only Git queries
still need separate supervision before this can run in a protected session.
"""

from __future__ import annotations

import hashlib
import os
import re
import select
import socket
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ai_task import issuance, profile_channel, profile_launch, runs, writer_barrier
from ai_task.capture_ref_transaction import exact_ref_exists
from ai_task.local_storage import linked_worktree_registration
from ai_task.profile_children import Unconfirmed
from ai_task.profile_scope import Interval
from ai_task.profile_writers import Writers, _ControlLost, argv_digest, git_cwd
from ai_task.project_mode import WORKTREE_PASS_BYTES, LifecycleError, _identity, present
from ai_task.resource_journal import _sync_directory, canonical_json
from ai_task.state import _write_json_atomic

_PHASES = ("ref", "registration", "index", "checkout")


def _check(condition):
    if not condition:
        raise LifecycleError("unverified split Git issuance")


def _expect(peer, expected, deadline):
    _check(canonical_json(profile_channel._receive(peer, deadline)) == canonical_json(expected))


@dataclass(frozen=True)
class Plan:
    root: Path
    runtime: Path
    interval: Interval
    task: str
    run: str
    base: str

    def __post_init__(self):
        _check(self.root.resolve(strict=True) == self.root and self.runtime.resolve(strict=True) == self.runtime
               and self.runtime == self.root.parents[2] / "runtime"
               and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", self.run)
               and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", self.task)
               and re.fullmatch("[0-9a-f]{40}", self.base))

    @property
    def tree(self):
        return self.root / ".ai-task/worktrees" / self.run

    @property
    def ref(self):
        return "refs/heads/" + runs.planned_branch(self.task, self.run)


@dataclass(frozen=True)
class Step:
    plan: Plan
    operation: str
    phase: str

    def __post_init__(self):
        _check(self.phase in _PHASES and profile_channel._identifier(self.operation))

    @property
    def cwd(self):
        return self.plan.root if self.phase in ("ref", "registration") else self.plan.tree

    @property
    def staged(self):
        return self.plan.root / ".ai-task/lifecycle" / self.operation / "new-index"

    @property
    def args(self):
        return {
            "ref": ("update-ref", "--stdin", "--create-reflog", "-m", "ai-task:issue:" + self.operation),
            "registration": ("worktree", "add", "--quiet", "--no-checkout", str(self.plan.tree),
                             self.plan.ref.removeprefix("refs/heads/")),
            "index": ("read-tree", "--index-output=" + str(self.staged), "HEAD"),
            "checkout": ("checkout-index", "-a"),
        }[self.phase]

    @property
    def launch(self):
        return profile_launch.git(self.plan.root, self.args, cwd=self.cwd)

    @property
    def argv(self):
        return self.launch.argv

    def matches(self, argv, cwd, interval):
        return (argv == self.argv and cwd == self.cwd
                and canonical_json(interval) == canonical_json(asdict(self.plan.interval)))

    def digest(self):
        return issuance._digest({"cwd": str(self.cwd), "operation": self.operation, "phase": self.phase,
                                 "base": self.plan.base, "ref": self.plan.ref, "tree": str(self.plan.tree),
                                 "argv": argv_digest(self.argv)})

    def prepare(self, proc, control, identity, queue, deadline):
        """Keep the native transaction open across the coordinator's last check."""
        commands = f"start\noption no-deref\ncreate {self.plan.ref} {self.plan.base}\nprepare\n".encode()
        os.set_blocking(proc.stdin.fileno(), False)
        os.set_blocking(proc.stdout.fileno(), False)
        seen = _exchange(proc, control, queue, deadline, commands, b"start: ok\nprepare: ok\n")
        _check(seen == select.KQ_NOTE_EXEC)
        profile_channel._idle(control)
        profile_channel._send(control, {"state": "prepared", **identity}, deadline)
        events = queue.control([], 2, profile_channel._remaining(deadline))
        _check(len(events) == 1 and events[0].filter == select.KQ_FILTER_READ
               and events[0].ident == control.fileno())
        _expect(control, {"state": "commit", **identity}, deadline)
        profile_channel._idle(control)
        _check(not queue.control([], 1, 0))
        _check(not _exchange(proc, control, queue, deadline, b"commit\n", b"commit: ok\n"))
        proc.stdin.close()
        return seen


def _exchange(proc, control, queue, deadline, send, expected):
    """Fixed small pipe writes. Never wait for Git while authority loss is pending."""
    _check(len(send) <= select.PIPE_BUF and os.write(proc.stdin.fileno(), send) == len(send))
    reader = proc.stdout.fileno()
    queue.control([select.kevent(reader, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)], 0, 0)
    seen = 0
    while expected:
        events = queue.control([], 3, profile_channel._remaining(deadline))
        _check(events)
        for event in events:
            if event.filter == select.KQ_FILTER_READ and event.ident == control.fileno():
                raise _ControlLost("Git control interrupted")
            _check(not event.flags & (select.KQ_EV_ERROR | select.KQ_EV_EOF))
            if event.filter == select.KQ_FILTER_PROC:
                _check(event.ident == proc.pid and event.fflags == select.KQ_NOTE_EXEC)
                seen |= event.fflags
            else:
                _check(event.filter == select.KQ_FILTER_READ and event.ident == reader)
                data = os.read(reader, len(expected))
                _check(data and expected.startswith(data))
                expected = expected[len(data):]
    queue.control([select.kevent(reader, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_DELETE)], 0, 0)
    return seen


def serve(plan: Plan, peers: tuple[socket.socket, ...], deadline: float):
    """Preserve the receipt-only interface used by the coordinator trial."""
    return tuple(receipt for receipt, _ in serve_with_waits(plan, peers, deadline))


def serve_with_waits(plan: Plan, peers: tuple[socket.socket, ...], deadline: float):
    """Report each verified child exit and its exact invocation to the trusted installer."""
    with ExitStack() as stack:
        for peer in peers:
            stack.enter_context(peer)
        _check(len(peers) == len(_PHASES))
        operation = None
        receipts = []
        for phase, peer in zip(_PHASES, peers, strict=True):
            request = profile_channel._receive(peer, deadline)
            if operation is None:
                operation = request.get("operation")
            step = Step(plan, operation, phase)
            _check(request == {"phase": phase, "operation": operation, "plan": step.digest()})
            launch = step.launch
            receipt = Writers(peer, deadline).git(launch, step=step)
            receipts.append((receipt, argv_digest(launch.argv)))
        return tuple(receipts)


def _manifest(plan):
    """This experiment admits only regular flat files from a small fresh tree."""
    raw = issuance._git(plan.root, "ls-tree", "-r", "-z", plan.base)
    _check(raw.endswith(b"\0"))
    files = {}
    index = bytearray()
    for entry in raw[:-1].split(b"\0"):
        match = re.fullmatch(rb"100644 blob ([0-9a-f]{40})\t([a-zA-Z0-9][a-zA-Z0-9._-]*)", entry)
        _check(match)
        oid, name = match.groups()
        _check(name.lower() not in files)
        files[name.lower()] = name.decode(), oid.decode()
        index.extend(b"100644 " + oid + b" 0\t" + name + b"\0")
    return dict(files.values()), bytes(index)


def _content(plan, files):
    _check(set(os.listdir(plan.tree)) == {".git", *files})
    left = WORKTREE_PASS_BYTES
    for name, oid in files.items():
        path = plan.tree / name
        raw = issuance._input(path, left)
        left -= len(raw)
        # Match the SHA-1 blob ID emitted by Git ls-tree for the checkout.
        # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        digest = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False)
        _check(digest.hexdigest() == oid and not path.lstat().st_mode & 0o111)


@contextmanager
def _issuance(plan, operation, deadline):
    """The target directory and journal id only exist when Checkout.issue is reached."""
    from ai_task import profile_owner as host
    from ai_task import profile_queries as queries
    from ai_task import profile_scope as ps

    active = queries._active.get()
    if active is None:
        _check(ps._current.get() is None)
        yield
        return
    scope, read = active
    host.require_endpoint(scope)
    _check(read == queries.Plan(plan.root, plan.task, plan.run, plan.base)
           and ps._matches(scope._interval, plan.interval) and profile_channel._identifier(operation))
    stage = replace(read, operation=operation)
    context, reply = scope._platform._exchange({"state": "issuing", "plan": stage.binding(),
                                                "operation": operation}, deadline)
    host._same(reply, context | {"state": "reserved", "plan": stage.binding()})
    token = queries._active.set((scope, stage))
    try:
        yield
        host.require_endpoint(scope)
        context, reply = scope._platform._exchange({"state": "issued", "plan": stage.binding()}, deadline)
        host._same(reply, context | {"state": "verified", "plan": stage.binding()})
    finally:
        queries._active.reset(token)


@dataclass(frozen=True)
class Checkout:
    plan: Plan
    peers: tuple[socket.socket, ...]
    deadline: float

    def issue(self, store, row, op, trace, journal, timeout, confirm, confirm_inputs):
        plan = self.plan
        deadline = min(self.deadline, time.monotonic() + timeout)
        with ExitStack() as stack:
            for peer in self.peers:
                stack.enter_context(peer)
            _check(len(self.peers) == len(_PHASES) and store.project.root == plan.root
                   and store.project.project_id == plan.interval.registration.project_id
                   and row["ref"] == plan.ref and row["producer"] == plan.run
                   and row["policy"]["task"] == plan.task and row["policy"]["base"] == plan.base
                   and plan.root / row["path"] == plan.tree)
            try:
                with _issuance(plan, op["operation_id"], deadline):
                    self._create(store, op, trace, journal, deadline, confirm, confirm_inputs)
            except (profile_channel.Refused, Unconfirmed) as exc:
                raise LifecycleError("unconfirmed Git writer") from exc

    def _create(self, store, op, trace, journal, deadline, confirm, confirm_inputs):
        plan, operation = self.plan, op["operation_id"]
        files, index = _manifest(plan)
        reason = "ai-task:issue:" + operation
        registration = index_identity = None
        receipts = []

        def observe(phase):
            confirm_inputs()
            _check(canonical_json(store.operation(operation)) == canonical_json(op))
            _check(_identity(plan.tree) == journal["directory"]
                   and _identity(plan.tree.parent) == op["preconditions"]["parent"]
                   and issuance._git(plan.root, "rev-parse", "--verify", "HEAD^{commit}") == (plan.base + "\n").encode())
            if phase == "ref":
                confirm()
                _check(not exact_ref_exists(plan.root, plan.ref))
                return
            issuance._verify_branch(plan.root, plan.ref, plan.base, reason)
            if phase == "registration":
                confirm()
                return
            admin, pointers = linked_worktree_registration(plan.root, plan.tree)
            issuance._check_registrations(plan.root, plan.ref, issued=(plan.tree, admin, plan.base))
            _check((_identity(admin), pointers) == registration)
            if phase != "done":
                _check(os.listdir(plan.tree) == [".git"])
            if phase in ("index", "publish"):
                _check(not present(admin / "index") and (phase == "publish" or not present(step.staged)))
            else:
                _check(issuance._input(admin / "index", WORKTREE_PASS_BYTES) == index_identity)
                _check(issuance._git(plan.tree, "ls-files", "--stage", "-z") == index)
                if phase == "done":
                    _content(plan, files)

        def record(name, data):
            _write_json_atomic(trace / name, data, create_only=True)
            _sync_directory(trace)

        for phase, peer in zip(_PHASES, self.peers, strict=True):
            step = Step(plan, operation, phase)
            profile_channel._send(peer, {"phase": phase, "operation": operation, "plan": step.digest()}, deadline)
            interval = asdict(plan.interval)
            profile_channel._send(peer, {"state": "opened", "interval": interval}, deadline)
            message = profile_channel._receive(peer, deadline)
            pid, generation = message.get("pid"), message.get("generation")
            identity = {"role": "git", "pid": pid, "generation": generation, "operation": argv_digest(step.argv),
                        "interval": interval, "plan": step.digest(), "cwd": git_cwd(step.cwd)}
            _check(message == {"state": "registered", **identity} and profile_channel._number(pid)
                   and type(generation) is str and all(previous["pid"] != pid for previous in receipts))
            writer_barrier.record_git_process(plan.root, pid, expected=generation)
            record(phase + "-intent.json", identity)
            observe(phase)
            profile_channel._send(peer, {"state": "admitted", **identity}, deadline)
            if phase == "ref":
                _expect(peer, {"state": "prepared", **identity}, deadline)
                record("prepared.json", identity)
                observe(phase)
                profile_channel._send(peer, {"state": "commit", **identity}, deadline)
            _expect(peer, {"state": "exited", "status": 0, "channels_closed": True, **identity}, deadline)
            peer.settimeout(profile_channel._remaining(deadline))
            _check(peer.recv(1) == b"")
            if phase == "registration":
                admin, pointers = linked_worktree_registration(plan.root, plan.tree)
                registration = _identity(admin), pointers
            if phase == "index":
                # Never replace a live index. Publish a verified private copy
                # with an exclusive link only after Git has actually exited.
                admin, pointers = linked_worktree_registration(plan.root, plan.tree)
                _check((_identity(admin), pointers) == registration and not present(admin / "index"))
                index_identity = issuance._input(step.staged, WORKTREE_PASS_BYTES)
                _check(issuance._git(plan.tree, "ls-files", "--stage", "-z", index=step.staged) == index)
                record("publish-intent.json", identity)
                observe("publish")
                _check(issuance._input(step.staged, WORKTREE_PASS_BYTES) == index_identity)
                issuance._publish_file(admin / "index", index_identity)
                _sync_directory(admin)
            record(phase + "-exit.json", identity)
            receipts.append(identity)
        observe("done")
        record("exit.json", {**journal, "exit": 0, "writers": receipts})
