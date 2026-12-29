"""Private, isolated process for a fixed installed trial. No public admission."""

from __future__ import annotations

import os
import socket
import sys
import time
from contextlib import ExitStack
from pathlib import Path

if __name__ == "__main__":
    if not (sys.platform == "darwin" and sys.flags.isolated and sys.flags.no_site
            and sys.flags.dont_write_bytecode and not sys.flags.optimize
            and (len(sys.argv) == 1 or sys.argv[1:] in (["--status-trial"], ["--outputs-trial"])
                 or (len(sys.argv) == 5 and sys.argv[1] == "--git-trial"))
            and 500_000 <= os.getuid() == os.geteuid() < 1_000_000):
        raise SystemExit(2)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ai_task import (
    mac_coordinator,
    profile_commands,
    profile_git,
    profile_queries,
    profile_volume,
)
from ai_task import profile_channel as ch
from ai_task import profile_owner as host
from ai_task.local_storage import decode_evidence
from ai_task.profile_cli import (
    OUTPUT_REVISIONS,
    Command,
    output_init,
    output_sequence,
    queue_commands,
    queue_init,
)
from ai_task.profile_receipts import Ledger
from ai_task.profile_scope import _require
from ai_task.project_mode import LifecycleError


def _unavailable(*_):
    raise LifecycleError("independent assessment unavailable")


def _resume(root, project, resume):
    _require(type(resume) is dict and resume.keys() == {"binding", "database", "manifest"}
             and host._digest(resume["database"]) and host._digest(resume["manifest"])
             and type(resume["binding"]) is str and 0 < len(resume["binding"]) <= 16384,
             "invalid status evidence")
    raw = resume["binding"].encode()
    marker = decode_evidence(raw)
    _require(ch._encode(marker) == raw and marker.keys() == {
        "root", "directory", "storage", "git", "database", "locks", "project", "epoch",
        "generation", "mode", "phase", "min_writer", "profile",
    }, "invalid status binding")
    host._same(marker, marker | {"root": str(root), "project": project, "epoch": 1, "generation": 1,
                                 "mode": "v2", "phase": "ready", "min_writer": 2, "profile": 1})
    return resume


def _status(scope, coordinator, project, deadline, resume):
    """Keep the one read pending until the owner acknowledges it and ends the batch."""
    remote = scope._platform
    host.require_endpoint(scope)
    context, reply = remote._exchange({"state": "ready"}, deadline)
    _require(reply.get("state") == "command", "missing status command")
    request = Command.parse(reply["request"])
    host._same(reply, context | {"state": "command", "request": request.body()})
    _require(request.project == project and request.admission == 2 and request.epoch == request.revision == 1
             and request.argv == ("lifecycle", "status"), "unexpected status request")
    digest, evidence = request.digest().hex(), resume.copy()
    coordinator.check(request)
    coordinator.ledger.available(request)
    coordinator.pending = True
    result = profile_commands.resumed_status(coordinator.root, scope, request, resume,
                                             lambda: host.require_endpoint(scope))
    coordinator.check(request)
    _require(type(result) is dict and request.digest().hex() == digest and resume == evidence,
             "status command changed")
    context, reply = remote._exchange({"state": "result", "request": digest,
                                       "result": result, "replay": False}, deadline)
    host._same(reply, context | {"state": "received"})
    context, reply = remote._exchange({"state": "ready"}, deadline)
    host._same(reply, context | {"state": "done"})
    _require(scope._operations is coordinator and coordinator.pending is True
             and scope._ledger is coordinator.ledger and not coordinator.ledger.pins
             and remote.retained is None, "lost status operation")
    coordinator.pending = False


def _drive(scope, coordinator, project, admission, deadline, plan=None, *, outputs_only=False):
    remote = scope._platform
    initial = None
    outputs = ()
    queue = ()
    seen = []
    for step in range(129 if plan is None else 2):
        host.require_endpoint(scope)
        context, reply = remote._exchange({"state": "ready"}, deadline)
        if reply.get("state") == "done":
            _require(plan is None and (not outputs_only or outputs or queue)
                     and (not queue or step == len(queue))
                     and (not outputs or step == len(outputs)), "incomplete trial")
            host._same(reply, context | {"state": "done"})
            return
        command = Command.parse(reply["request"])
        host._same(reply, context | {"state": "command", "request": command.body()})
        _require(command.project == project and command.admission == admission and command.epoch == 1,
                 "foreign installed request")
        if step == 0 and plan is None and queue_init(command.argv):
            _require(outputs_only and admission == 1, "output installation required")
            queue = queue_commands(project, command.argv[-1])
            coordinator.output_queue = True
            coordinator.output_inspection = profile_queries.Plan(coordinator.root, "OPEN-001", "one", command.argv[-1])
        if step == 0 and plan is None and output_init(command.argv):
            _require(admission == 1, "expected fresh managed project")
            outputs = output_sequence(command.argv[-1])
            coordinator.output_inspection = profile_queries.Plan(coordinator.root, "OPEN-001", "one", command.argv[-1])
        _require(not outputs_only or bool(outputs or queue), "output package requires managed initialization")
        if queue:
            _require(step < len(queue) and command == queue[step], "unexpected queue command")
        elif outputs:
            _require(step < len(outputs) and command.argv == outputs[step]
                     and command.revision == OUTPUT_REVISIONS[step]
                     and (command == seen[-1] if step == len(outputs) - 1
                          else all(previous.operation != command.operation for previous in seen)),
                     "unexpected managed publication request")
            seen.append(command)
        elif plan is None:
            _require(command.argv in (profile_commands._INIT, ("plan", "--json", "--auto-batch"),
                                      ("lifecycle", "status")), "unsupported installed request")
        else:
            expected = profile_commands._INIT if step == 0 else ("run", plan.task, "--isolated", "--run-id", plan.run)
            _require(command.argv == expected and command.revision == 0 and command.operation != initial,
                     "unexpected Git trial request")
            initial = command.operation
        digest = command.digest().hex()
        try:
            result = coordinator.dispatch(command, lambda: host.require_endpoint(scope))
        except profile_commands._Retained as retained:
            if type(retained) is not profile_commands._Retained or plan is None or step != 1:
                raise
            fields = retained.fields.copy()
            _require(coordinator._retained is retained and coordinator.pending is True and coordinator.checkout is not None
                     and getattr(remote, "retained", None) is None
                     and command.digest().hex() == digest == fields.get("request")
                     and fields.keys() == {"request", "candidate"} and host._digest(fields["candidate"]),
                     "unconfirmed retained command")
            context, reply = remote._exchange({"state": "retaining", **fields}, deadline)
            host._same(reply, context | {"state": "stop_held", **fields})
            remote.retained = fields
            context, reply = remote._exchange({"state": "ready"}, deadline)
            host._same(reply, context | {"state": "done"})
            _require(coordinator.pending is True and command.digest().hex() == digest,
                     "retained command changed")
            return
        _require(plan is None or step == 0, "protected result unavailable")
        replay = coordinator.ledger.replay if command.argv == profile_commands._INIT else False
        context, reply = remote._exchange({"state": "result", "request": digest,
                                           "result": result, "replay": replay}, deadline)
        host._same(reply, context | {"state": "received"})
    raise LifecycleError("command budget exhausted")


def _trial(root: Path, peer: socket.socket, *, plan=None, peers=()) -> None:
    with ExitStack() as stack:
        for channel in peers:
            stack.enter_context(channel)
        if plan is None:
            _require(not peers, "unexpected Git channels")
        else:
            identities = [os.fstat(p.fileno()) for p in (peer, *peers)]
            _require(type(plan) is profile_queries.Plan and plan.root == root and not plan.operation
                     and type(peers) is tuple and len(peers) == 4
                     and len({(info.st_dev, info.st_ino) for info in identities}) == 5, "invalid installed Git trial")
            for channel in peers:
                host._prepare(channel)
                _require(channel.getpeername() in ("", b"") and channel.getsockname() in ("", b""),
                         "expected private Git pair")
                ch._idle(channel)
        _session(root, peer, plan, peers)


def _session(root, peer, plan, peers):
    status_only = sys.argv[1:] == ["--status-trial"]
    outputs_only = sys.argv[1:] == ["--outputs-trial"]
    _require(not (status_only or outputs_only) or (plan is None and not peers), "unexpected Git channels")
    if outputs_only:
        _require(profile_volume.outputs_only(root.parents[2] / "runtime"), "wrong output package")
    host._prepare(peer)
    start = ch._receive(peer, time.monotonic() + 30)
    project, admission, deadline = start["project"], start["admission"], start["deadline"]
    _require(ch._identifier(project) and ch._number(admission) and type(deadline) is float
             and 0 < deadline - time.monotonic() <= 3600, "invalid trial binding")
    expected = {"version": 1, "state": "start", "project": project, "deadline": deadline, "admission": admission}
    _require(not outputs_only or admission == 1, "expected fresh managed project")
    if status_only:
        _require(admission == 2, "expected second admission")
        expected["resume"] = _resume(root, project, start.get("resume"))
    host._same(start, expected)
    with mac_coordinator._installed_profile_session(
        root, project, endpoint=host.Endpoint(peer), register=not status_only, deadline=deadline,
    ) as scope:
        nonce = scope.check(project, admission)
        name = "receipts-2" if status_only else "receipts"
        ledger = Ledger.create(root.parent / "home" / name, project, admission, nonce,
                               publish=scope._platform.publish)
        checkout = None
        if plan is not None:
            target = profile_git.Plan(root, root.parents[2] / "runtime", scope._interval, plan.task, plan.run, plan.base)
            checkout = profile_git.Checkout(target, peers, deadline)
        coordinator = profile_commands.Coordinator(root, scope, ledger, _unavailable, checkout=checkout)
        if status_only:
            return _status(scope, coordinator, project, deadline, expected["resume"])
        _drive(scope, coordinator, project, admission, deadline, plan, outputs_only=outputs_only)


def _inherited(stack):
    channels = []
    for fd in range(3, 7):
        try:
            channels.append(stack.enter_context(socket.socket(fileno=fd)))
        except BaseException:
            os.closerange(fd, 7)
            raise
    return tuple(channels)


def main() -> int:
    try:
        with ExitStack() as stack:
            peers = _inherited(stack) if sys.argv[1:2] == ["--git-trial"] else ()
            root = Path.cwd() / "project"
            program = "runtime/scripts/ai_task/profile_worker.py"
            if not profile_volume.native_path(root) or Path(__file__) != root.parents[2] / program:
                return 2
            if profile_volume.outputs_only(root.parents[2] / "runtime") != (sys.argv[1:] == ["--outputs-trial"]):
                return 2
            os.umask(0o077)
            plan = profile_queries.Plan(root, *sys.argv[2:]) if peers else None
            with socket.socket(fileno=0) as peer:
                _trial(root, peer, plan=plan, peers=peers)
    except (OSError, KeyError, TypeError, ValueError, LifecycleError, ch.Refused):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
