"""The owner holds the controller channel. Neither the client nor the
coordinator can choose the next request or finalize the admission.
"""

from __future__ import annotations

import hashlib
import os
import select
import socket
import subprocess
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from ai_task import profile_channel as ch
from ai_task import profile_cli
from ai_task import profile_disk as disk
from ai_task import profile_owner as host
from ai_task import profile_owner_writes as git
from ai_task import profile_queries as queries
from ai_task.profile_cli import Command, CommandOwner, response
from ai_task.profile_receipt_copy import ReceiptCopy, _Status
from ai_task.profile_scope import ProfileScope, _require

if TYPE_CHECKING:
    from ai_task.profile_git import Step

_Start = Callable[[socket.socket, Command, float], subprocess.Popen]


@dataclass(frozen=True)
class Guest:
    """One installed observer and a separate, preallocated diagnostic disk."""

    peer: socket.socket
    launcher_pid: int
    generation: str
    runtime: Path
    out: Path
    pin: disk.Pin
    journal: Path

    def check(self, root: Path) -> None:
        from ai_task import profile_launch, writer_barrier
        from ai_task.project_mode import present

        host._prepare(self.peer)
        ch._idle(self.peer)
        _require(ch._number(self.launcher_pid) and self.launcher_pid != os.getpid()
                 and self.generation == writer_barrier._identity(self.launcher_pid)
                 and type(self.pin) is disk.Pin and not present(self.journal)
                 and self.journal.resolve() == self.journal and self.journal.is_absolute()
                 and not self.journal.is_relative_to(self.runtime.parent)
                 and not self.journal.is_relative_to(root.parents[2])
                 and self.runtime.parent != root.parents[2], "unavailable guest slot")
        profile_launch.vm(self.runtime, self.out, self.pin.nonce)
        disk.verify(self.out, self.pin.nonce, self.pin, written=False)


@dataclass(frozen=True)
class GitChannels:
    """One trusted launcher, four fixed pairs and an independent inspection per effect."""

    directory: Path
    launcher_pid: int
    launchers: tuple[socket.socket, ...]
    coordinators: tuple[socket.socket, ...]
    commands: Callable[[Step], git.GitCommand]
    observe: Callable[[git.GitCommand, str], dict]

    guest: Guest | None = None

    def __post_init__(self):
        peers = (*self.launchers, *self.coordinators)
        _require(len(self.launchers) == len(self.coordinators) == 4
                 and len({s.fileno() for s in peers}) == 8, "wrong Git channels")
        if self.guest is not None:
            _require(type(self.guest) is Guest and self.guest.launcher_pid != self.launcher_pid
                     and self.guest.peer.fileno() not in {p.fileno() for p in peers}, "shared guest channel")
            host._prepare(self.guest.peer)
        for peer in peers:
            host._prepare(peer)

    def close(self):
        with ExitStack() as stack:
            if self.guest is not None:
                stack.callback(self.guest.peer.close)
            for peer in (*self.launchers, *self.coordinators):
                stack.callback(peer.close)


def _output_result(position: int, reply: dict, previous: list[dict], reads: list[bool]) -> None:
    """Only acknowledge the two fixed publications and a second independent inventory."""
    body = reply["result"]
    _require(reply["replay"] is False and len(previous) == position and position in range(5),
             "unexpected output replay")
    if position == 0:
        host._same(body, {})
        return
    if position in (1, 2):
        rid, oid = body["resource_id"], body["operation_id"]
        path = f"out/v{position}"
        used = {value["result"][key] for value in previous[1:] for key in ("resource_id", "operation_id")}
        _require(bool(ch._identifier(rid) and ch._identifier(oid)) and rid != oid and not used.intersection((rid, oid)),
                 "conflicting publication identifiers")
        host._same(body, {"resource_id": rid, "operation_id": oid, "path": path, "generation": position,
                          "name": "build", "current_target": path})
        return
    writing = position == 3
    health = {"status": "clean", "complete": True, "lower_bound": False, "eligible_leftovers": 0,
              "next_action": "none", "reasons": [], "retained": 1, "blocked_resources": []}
    usage, progress = body["usage"], body["progress"]
    _require(reads == [True, True] and type(usage) is dict and type(progress) is dict
             and usage.keys() == {"metadata_bytes", "metadata_reads", "sqlite_bytes", "transactions", "sqlite_steps",
                                  "git_calls", "runs", "audit_entries", "audit_bytes"}
             and progress.keys() == {"checked", "confirmed", "released", "known_freed_bytes", "state_bytes"}
             and all(ch._number(n, 0) for n in (*usage.values(), *progress.values()))
             and usage["git_calls"] == 2 and usage["audit_entries"] > 0
             and progress["released"] == int(writing)
             and (usage["runs"] > 0 if writing else not any(progress.values()) and not usage["runs"]),
             "unconfirmed output inventory")
    host._same(body, {"mode": "v2", "epoch": 1, "phase": "close", "read_only": not writing,
                      **health, "cleanup_health": health, "changed": writing, "progress": progress,
                      "usage": usage, "close_status": "clean", "model_calls": 0})


def _queue_result(command: Command, reply: dict, previous: list[dict], reads: list[bool]) -> None:
    position, body = len(previous), reply["result"]
    first = len(profile_cli.QUEUE_OUTPUTS) + 1
    final = profile_cli.FINAL_REVISION + 1
    _require(reply["replay"] is False and position <= final + 2, "unexpected queue replay")
    if position == 0:
        host._same(body, {})
        return
    if position < first:
        rid, oid = body["resource_id"], body["operation_id"]
        used = {value["result"][key] for value in previous[1:] for key in ("resource_id", "operation_id")}
        _require(bool(ch._identifier(rid) and ch._identifier(oid)) and rid != oid and not used.intersection((rid, oid)),
                 "conflicting queue identifiers")
        argv = profile_cli.QUEUE_OUTPUTS[position - 1]
        host._same(body, {"resource_id": rid, "operation_id": oid, "path": argv[5], "generation": int(argv[13]),
                          "name": argv[3], "current_target": argv[5]})
        return
    usage, progress = body["usage"], body["progress"]
    released = sum(r["result"]["progress"]["released"] for r in previous[first:])
    _require(type(usage) is dict and type(progress) is dict
             and usage.keys() == {"metadata_bytes", "metadata_reads", "sqlite_bytes", "transactions", "sqlite_steps",
                                  "git_calls", "runs", "audit_entries", "audit_bytes"}
             and progress.keys() == {"checked", "confirmed", "released", "known_freed_bytes", "state_bytes"}
             and all(ch._number(n, 0) for n in (*usage.values(), *progress.values()))
             and all(reads) and usage["git_calls"] == len(reads) <= 2 and usage["runs"] <= 1
             and progress["released"] <= 1 and released + progress["released"] <= 30,
             "invalid queue counters")
    health = body["cleanup_health"]
    _require(type(health) is dict and health.keys() == {"status", "complete", "lower_bound", "eligible_leftovers",
             "next_action", "reasons", "retained", "blocked_resources"}
             and all(ch._number(health[k], 0) and health[k] <= len(profile_cli.QUEUE_OUTPUTS)
                     for k in ("retained", "eligible_leftovers"))
             and type(health["reasons"]) is list and all(type(r) is str and r for r in health["reasons"]),
             "invalid queue health")
    clean = health["status"] == "clean"
    expected = {"mode": "v2", "epoch": 1, "phase": "close", "read_only": position > final,
                **health, "cleanup_health": health, "changed": any(progress.values()), "progress": progress,
                "usage": usage, "close_status": "clean" if clean else "cleanup_health_blocker", "model_calls": 0}
    if position >= final:
        _require(command.argv == profile_cli.QUEUE_CLOSE and released == 30 and reads == [True, True]
                 and not any(progress.values()) and not usage["runs"] and usage["audit_entries"] > 0 and clean,
                 "missing complete queue inventory")
    else:
        _require(command.argv == profile_cli.QUEUE_DRAIN and (released == 30 or any(
            progress[key] for key in ("released", "checked", "confirmed"))), "queue stalled")
    if clean:
        _require(released + progress["released"] == 30 and reads == [True, True] and usage["audit_entries"] > 0,
                 "premature queue closure")
        host._same(health, {"status": "clean", "complete": True, "lower_bound": False, "eligible_leftovers": 0,
                            "next_action": "none", "reasons": [], "retained": 3, "blocked_resources": []})
    else:
        _require(health["status"] in ("eligible_residue", "unresolved_lower_bound")
                 and health["blocked_resources"] == [] and health["next_action"] == "ai-task housekeeping --phase close"
                 and health["lower_bound"] is (health["status"] == "unresolved_lower_bound")
                 and health["complete"] is (health["status"] == "eligible_residue"), "queue requires inspection")
        expected["close_blocker"] = health["reasons"][0] if health["reasons"] else health["status"]
    host._same(body, expected)


class Batch:
    """One trusted controller, a fixed order and a new socket for every command."""

    def __init__(self, requests: tuple[Command, ...], start_client: _Start, controller: socket.socket,
                 *, root: Path, receipts: Path, inspection: queries.Plan | None = None,
                 checkout: GitChannels | None = None, resume: dict[str, str] | None = None):
        _require(type(requests) is tuple and 0 < len(requests) <= 128 and callable(start_client)
                 and all(type(command) is Command for command in requests), "invalid private command batch")
        self._status = None
        if resume is not None:
            _require(type(resume) is dict and resume.keys() == {"binding", "database", "manifest"}
                     and len(requests) == 1 and checkout is None and inspection is None,
                     "expected one status without Git")
            self._status = _Status(requests[0], **resume)
        self.inspection = inspection
        self.checkout = checkout
        self.root, self.target = root, receipts
        self.requests = requests
        self.start_client = start_client
        self.controller = controller
        self.finished = False
        self.retained = None
        self.manifest: str | None = None
        self.stopped_held = False
        self.started = False
        self.position = 0
        self.results: list[dict] = []
        self._outputs: tuple | None = None

    def output_batch(self, project: str, register: bool, admission: int) -> tuple | None:
        """Bind even a single output command to the entire fresh trial, including its retry."""
        requests, plan = self.requests, self.inspection
        if not (any(profile_cli.output_init(c.argv) or profile_cli.queue_init(c.argv)
                    or c.argv[0] in ("project-outputs", "housekeeping")
                    for c in requests) or (plan is not None and self.checkout is None)):
            return None
        if profile_cli.queue_init(requests[0].argv):
            _require(register is True and admission == 1 and self._status is None and self.checkout is None
                     and type(plan) is queries.Plan and plan.root == self.root and not plan.operation
                     and (plan.task, plan.run) == ("OPEN-001", "one")
                     and requests == profile_cli.queue_commands(project, plan.base), "invalid output queue")
            return plan, requests
        _require(register is True and admission == 1 and self._status is None and self.checkout is None
                 and type(plan) is queries.Plan and plan.root == self.root and not plan.operation
                 and (plan.task, plan.run) == ("OPEN-001", "one")
                 and tuple(c.argv for c in requests) == profile_cli.output_sequence(plan.base)
                 and tuple(c.revision for c in requests) == profile_cli.OUTPUT_REVISIONS
                 and all(c.project == project and c.epoch == c.admission == 1 for c in requests)
                 and len({c.operation for c in requests[:4]}) == 4 and requests[3] == requests[4],
                 "invalid installed output batch")
        return plan, requests

    def check_output_head(self, scope: ProfileScope, deadline: float) -> None:
        from ai_task.profile_commands import roots

        binding = scope._interval.registration
        scope._checked_control()
        _require(self._outputs is not None and self._outputs == self.output_batch(
            binding.project_id, True, binding.admission), "missing installed output plan")
        plan = self._outputs[0]
        identities = (binding.root, binding.common_git)
        _require(roots(plan.root) == identities, "output installation changed")
        code, data = plan.execute("head", deadline)
        _require(type(code) is int and code == 0 and data == (plan.base + "\n").encode()
                 and roots(plan.root) == identities, "output base changed")
        scope._checked_control()

    def _check_status(self, scope, registry, deadline):
        from ai_task import profile_commands, profile_registry
        from ai_task.local_storage import read_local_regular_file
        from ai_task.project_mode import _private

        status = self._status
        scope.check(status.command.project, 2)
        slot = scope._platform
        binding = scope._interval.registration
        _require(type(slot) is profile_registry._Registry and slot.directory == registry,
                 "missing installation owner")
        pin = slot.pin
        _require(type(pin) is profile_registry.Anchor and pin.phase == "open" and pin.first_admission == 1
                 and pin.registration == binding and pin.nonce == scope._interval.nonce,
                 "missing first profile admission")
        slot._record(pin, pin.name)
        slot._history(pin, deadline)
        project, _ = profile_commands._bound_held_project(self.root, binding, {"binding": status.binding})
        raw = read_local_regular_file(project.database, 64 << 20, expected=_private(project.database))
        _require(hashlib.sha256(raw).hexdigest() == status.database
                 and git.held_manifest(self.root, deadline=deadline) == status.manifest,
                 "different resumed project")

    def start(self, scope: ProfileScope, peer: socket.socket, project: str, register: bool, deadline: float,
              registry: Path) -> None:
        status = self._status
        _require(not self.started and not self.finished and register is (status is None)
                 and scope.admission == (1 if register else 2)
                 and self._outputs == self.output_batch(project, register, scope.admission)
                 and all(command.project == project and command.admission == scope.admission
                         and command.epoch == 1 for command in self.requests),
                 "unregistered command batch")
        self.started = True
        self.scope = scope
        self.deadline = deadline
        host._prepare(self.controller)
        frame = {"version": 1, "state": "start", "project": project,
                 "deadline": deadline, "admission": scope.admission}
        if status is not None:
            _require(self.requests == (status.command,) and self.checkout is None and self.inspection is None,
                     "changed status batch")
            with host._transport():
                self._check_status(scope, registry, deadline)
            frame["resume"] = {"binding": status.binding, "database": status.database, "manifest": status.manifest}
        self.receipts = ReceiptCopy(self.root, self.target, registry, scope._interval, status=status)
        ch._send(peer, frame, deadline)

    def advance(self, scope: ProfileScope, writer: socket.socket, launcher: socket.socket,
                deadline: float, sequence: int, context: dict) -> int:
        _require(self.started and self.scope is scope and not self.finished and not self.stopped_held
                 and deadline == self.deadline, "wrong command interval")
        scope._checked_control()
        _require(self._outputs == self.output_batch(scope._interval.registration.project_id,
                                                   self._status is None, scope.admission),
                 "changed installed output batch")
        if self._outputs is not None:
            _require(self.position == len(self.results) and self.retained is None
                     and scope._writes is None and scope._disk is None, "unfinished output command")
        if self._status is not None:
            _require(self.requests == (self._status.command,) and self.checkout is None and self.inspection is None
                     and self.position in (0, 1) and len(self.results) == self.position, "changed status command")
        if self.position == len(self.requests):
            if self._outputs is not None:
                self.check_output_head(scope, deadline)
            ch._idle(self.controller)
            ch._idle(launcher)
            ch._send(writer, context | {"state": "done"}, deadline)
            if self.retained is None:
                self.finished = True
            else:
                scope._writes.require_held(self.retained)
                self.stopped_held = True
            return sequence
        expected = self.requests[self.position]
        bridge = _Bridge(scope, writer, launcher, sequence, context, expected, deadline, self.inspection,
                         self.receipts, self.checkout if expected.argv[0] == "run" else None)
        if self._outputs is not None:
            bridge.output_history = self.results
            bridge.queue = profile_cli.queue_init(self.requests[0].argv)
        admission = CommandOwner(bridge, (expected,), deadline, control=self.controller)
        result = admission.serve(self.start_client, deadline)
        if bridge.retained is not None:
            _require(not bridge.completed and self.position + 1 == len(self.requests)
                     and self.retained is None, "unexpected final hold")
            scope._writes.require_held(bridge.retained)
            host._same(result, response(expected, {"retained": True}, False))
            self.retained = bridge.retained
        else:
            _require(bridge.completed, "client returned without confirmation")
        self.results.append(result)
        self.position += 1
        return bridge.sequence


class _Bridge:
    """Serve control checks while a single client is waiting for its reply."""

    def __init__(self, scope, writer, launcher, sequence, context, expected, deadline, inspection, receipts, checkout=None):
        self.inspection = inspection
        self.checkout = checkout
        self.writes = None
        self.issued = False
        self.prepared_run = False
        self.guest_observed = False
        self.scope = scope
        self.writer = writer
        self.launcher = launcher
        self.sequence = sequence
        self.context = context
        self.expected = expected
        self.output_reads: list[bool] = []
        self.queue = False
        self.output_history: list[dict] | None = None
        self.deadline = deadline
        self.receipts = receipts
        self.completed = False
        self.retained = None

    def check(self, command: Command) -> None:
        _require(type(command) is Command and command.digest() == self.expected.digest(), "unexpected command")
        ch._idle(self.launcher)
        self.scope.check(command.project, command.admission)
        ch._idle(self.launcher)

    def dispatch(self, command: Command, check_channel: Callable[[], None]) -> dict:
        try:
            return self._dispatch(command, check_channel)
        finally:
            if self.checkout is not None:
                self.checkout.close()

    def _dispatch(self, command: Command, check_channel: Callable[[], None]) -> dict:
        self.check(command)
        check_channel()
        self._channel = check_channel
        deadline = profile_cli.exchange_deadline(command, self.deadline)
        self.receipts.begin(self.expected)
        check_channel()
        ch._send(self.writer, self.context | {"state": "command", "request": self.expected.body()}, deadline)
        while True:
            if self.writes is not None and self.writes.index < 4:
                index = self.writes.index
                channel = self.checkout.coordinators[index]
                launcher = self.checkout.launchers[index]
                ready, _, _ = select.select([self.writer, channel, self.launcher, launcher], [], [],
                                             ch._remaining(deadline))
                _require(len(ready) == 1 and ready[0] in (self.writer, channel), "lost Git channel")
                if channel in ready:
                    self.check(command)
                    check_channel()
                    self.writes.run(launcher, coordinator=channel,
                                    pump=git.Pump(self.writer, deadline, self.receive, self._guard))
                    continue
            reply = self.receive(None, deadline)
            if reply is not None:
                return reply

    def _guard(self):
        ch._idle(self.launcher)
        self._channel()

    def _control(self, writes):
        self._guard()
        proof = self.scope._checked_control() if writes is None else writes.observe_control()
        self._guard()
        return proof

    def _plan(self, *, output_refs=False):
        from ai_task.profile_commands import _CLOSE, roots

        plan = self.inspection
        binding = self.scope._interval.registration
        _require(type(plan) is queries.Plan and roots(plan.root) == (binding.root, binding.common_git),
                 "unexpected Git request")
        if output_refs:
            position = len(self.output_history) if self.output_history is not None else -1
            if self.queue:
                final = profile_cli.FINAL_REVISION + 1
                valid = (len(profile_cli.QUEUE_OUTPUTS) < position <= final + 2 and self.expected.argv ==
                         (profile_cli.QUEUE_DRAIN if position < final else profile_cli.QUEUE_CLOSE))
            else:
                valid = position in (3, 4) and self.expected.argv == _CLOSE
            _require(valid and self.checkout is None and self.writes is None
                     and self.scope._writes is None and self.scope._disk is None and not plan.operation
                     and binding.admission == 1 and self.output_history is not None
                     and len(self.output_reads) < 2,
                     "unexpected output inspection")
        else:
            _require(self.expected.argv == ("run", plan.task, "--isolated", "--run-id", plan.run),
                     "unexpected Git request")
        return plan

    def _begin(self, frame, context, deadline):
        from ai_task.profile_git import Plan, Step

        channels = self.checkout
        source = self._plan()
        _require(type(channels) is GitChannels and not source.operation and not self.issued
                 and self.writes is None, "unexpected Git issue")
        from ai_task.profile_volume import native_path

        _require(self.prepared_run or (channels.guest is None and not native_path(source.root)),
                 "missing run approval")
        operation = frame["operation"]
        _require(bool(ch._identifier(operation)), "wrong issuance id")
        stage = replace(source, operation=operation)
        host._same(frame, context | {"state": "issuing", "operation": operation, "plan": stage.binding()})
        plan = Plan(source.root, source.root.parents[2] / "runtime", self.scope._interval,
                    source.task, source.run, source.base)
        args = (self.scope, self.expected, plan, operation, deadline)
        pin = git.issuance_pin(*args, fresh=True)

        def observe(command, phase):
            _require(git.issuance_pin(*args) == pin, "issuance journal changed")
            observation = channels.observe(command, phase)
            _require(git.issuance_pin(*args) == pin, "issuance changed during observation")
            return observation

        steps = tuple(Step(plan, operation, phase) for phase in git._PHASES)
        commands = tuple(channels.commands(step) for step in steps)
        for command, step in zip(commands, steps, strict=True):
            _require(type(command) is git.GitCommand and command.argv == step.argv and command.cwd == step.cwd
                     and command.pin()["request"] == {"phase": step.phase, "operation": operation,
                                                      "plan": step.digest()}, "changed Git plan")
        self.writes = git.GitWrites(self.scope, channels.directory, commands,
                                    launcher_pid=channels.launcher_pid, observe=observe, authorization=pin)
        self.inspection = stage
        self._args, self._pin = args, pin
        return {"state": "reserved", "plan": stage.binding()}

    def _finish(self, frame, context):
        plan = self._plan()
        _require(self.writes is not None and self.writes.index == 4 and not self.issued,
                 "incomplete Git sequence")
        host._same(frame, context | {"state": "issued", "plan": plan.binding()})
        self.writes.verify(closing=True)
        _require(git.issuance_pin(*self._args) == self._pin, "unconfirmed final issuance journal")
        self.issued = True
        self.inspection = replace(plan, operation="")
        return {"state": "verified", "plan": plan.binding()}

    def _preflight(self, frame, context):
        plan = self._plan()
        fields = {"request": self.expected.digest().hex(), "plan": plan.binding()}
        host._same(frame, context | {"state": "preflight", **fields})
        _require(not plan.operation and not self.prepared_run and self.scope._writes is None
                 and self.scope._disk is None and type(self.checkout) is GitChannels
                 and type(self.checkout.guest) is Guest, "missing dedicated guest")
        for peer in (*self.checkout.coordinators, *self.checkout.launchers):
            ch._idle(peer)
        self.checkout.guest.check(plan.root)
        self.prepared_run = True
        return {"state": "prepared_run", **fields}

    def _bind(self, fields, deadline):
        # Recording the still-gated PID can trigger read-only owner checks.
        # Nothing else may interleave with registration.
        for _ in range(1024):
            frame = ch._receive(self.writer, deadline)
            challenge = frame["challenge"]
            _require(host._digest(challenge), "invalid guest challenge")
            self.sequence += 1
            context = host._message(self.scope._interval, self.sequence, challenge)
            ch._idle(self.writer)
            proof = self._control(None)
            if frame.get("state") == "bound_guest":
                host._same(frame, context | {"state": "bound_guest", **fields})
                return context
            host._same(frame, context | {"state": "check"})
            ch._send(self.writer, context | {"state": "checked", "control": asdict(proof)}, deadline)
        raise ch.Refused("guest registration budget exhausted")

    def _guest(self, frame, context, deadline):
        request = self.expected.digest().hex()
        host._same(frame, context | {"state": "guest", "request": request})
        _require(self.prepared_run and self.issued and not self.guest_observed and self.scope._disk is None
                 and self.writes is self.scope._writes and self.writes is not None, "unexpected guest")
        guest = self.checkout.guest
        guest.check(self._plan().root)
        self.writes.verify(closing=True)
        bound = {}

        def register(pid, generation, until):
            _require(not bound and until == deadline, "guest registered twice")
            fields = {"request": request, "pid": pid, "generation": generation}
            self._control(None)
            ch._send(self.writer, context | {"state": "register_guest", **fields}, until)
            bound.update(self._bind(fields, until) | fields)
            self._control(None)

        observation = disk.observe(guest.peer, self.scope._interval, guest.launcher_pid, guest.runtime,
                                   guest.out, guest.pin.nonce, guest.pin, deadline, journal=guest.journal,
                                   bind_writer=register)
        _require(bool(bound) and observation is self.scope._disk and observation.pending,
                 "unconfirmed guest registration")
        self._control(None)
        self.guest_observed = True
        ch._send(self.writer, bound | {"state": "observed_guest"}, deadline)

    def receive(self, writes: git.GitWrites | None, deadline: float) -> dict | None:
        """Consume exactly one frame in the original sequence. Nested calls may only observe."""
        frame = ch._receive(self.writer, deadline)
        challenge = frame["challenge"]
        _require(host._digest(challenge), "invalid bridge challenge")
        self.sequence += 1
        context = host._message(self.scope._interval, self.sequence, challenge)
        ch._idle(self.writer)
        state = frame.get("state")
        _require(writes is None or (writes is self.writes and state in ("check", "inspect")),
                 "unexpected nested command")
        proof = self._control(writes)
        if state == "check":
            host._same(frame, context | {"state": "check"})
            outcome = {"state": "checked", "control": asdict(proof)}
        elif state == "retaining":
            _require(self.guest_observed and self.writes is self.scope._writes and self.writes is not None
                     and self.retained is None and not self.completed, "unexpected held exit")
            fields = {"request": self.expected.digest().hex(), "candidate": frame["candidate"]}
            host._same(frame, context | {"state": "retaining", **fields})
            self.writes.require_held(fields)
            report = {"retained": True}
            self.receipts.complete(self.expected, report, False)
            self._control(None)
            self.writes.require_held(fields)
            ch._send(self.writer, context | {"state": "stop_held", **fields}, deadline)
            self.retained = fields
            return response(self.expected, report, False)
        elif state == "result":
            command = self.expected
            _require(self.checkout is None and "--isolated" not in command.argv,
                     "protected result before independent revocation")
            reply = response(command, frame["result"], frame["replay"])
            host._same(frame, context | {"state": "result", "request": command.digest().hex(),
                                         "result": reply["result"], "replay": reply["replay"]})
            if self.output_history is not None:
                if self.queue:
                    _queue_result(command, reply, self.output_history, self.output_reads)
                else:
                    _output_result(len(self.output_history), reply, self.output_history, self.output_reads)
            self.receipts.complete(command, reply["result"], reply["replay"])
            self._control(writes)
            ch._send(self.writer, context | {"state": "received"}, deadline)
            self.completed = True
            return reply
        else:
            if state == "preflight":
                outcome = self._preflight(frame, context)
            elif state == "guest":
                self._guest(frame, context, deadline)
                return None
            elif state == "inspect":
                name = frame["name"]
                plan = self._plan(output_refs=name == "output_refs")
                host._same(frame, context | {"state": "inspect", "name": name, "plan": plan.binding()})
                outcome = queries.answer(plan, name, deadline)
                if name == "output_refs":
                    self.output_reads.append(outcome["code"] == 0 and outcome["data"] == "")
            elif state == "published":
                name, digest = frame["name"], frame["receipts"]
                host._same(frame, context | {"state": "published", "name": name, "receipts": digest})
                self.receipts.publish(self.expected, name, digest)
                outcome = {"state": "copied", "name": name, "receipts": digest}
            elif state == "issuing":
                outcome = self._begin(frame, context, deadline)
            elif state in ("holding", "held"):
                _require(self.issued and self.writes is self.scope._writes and self.writes is not None,
                         "missing supervised checkout")
                _require(self.checkout.guest is None or self.guest_observed, "missing guest observation")
                fields = {"request": self.expected.digest().hex(), "candidate": frame["candidate"]}
                host._same(frame, context | {"state": state, **fields})
                self.writes.hold(**fields, held=state == "held")
                outcome = {"state": "retained" if state == "held" else "hold", **fields}
            else:
                _require(state == "issued", "unsupported profile frame")
                outcome = self._finish(frame, context)
            self._control(writes)
        ch._send(self.writer, context | outcome, deadline)
        return None
