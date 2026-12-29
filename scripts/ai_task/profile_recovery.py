"""There is no native witness, client entry point or writer here. Only an
independent installation may attest shutdown and compare sealed versions.
A migration or an interrupted publication needs its own continuity proof.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol

from ai_task import profile_channel as channel
from ai_task import profile_disk as disk
from ai_task import profile_owner as host
from ai_task import profile_registry as registry
from ai_task import profile_scope as ps
from ai_task.local_storage import decode_evidence
from ai_task.profile_cli import Command
from ai_task.profile_receipts import HeldOriginals, _held_originals, _pin
from ai_task.project_mode import _private
from ai_task.resource_journal import canonical_json


@dataclass(frozen=True)
class Snapshot:
    """Fingerprints of Git, the project journal and the complete retained file set."""

    epoch: int
    generation: int
    revision: int
    git: str
    journal: str
    files: str


@dataclass(frozen=True)
class Checkpoint:
    """Protected before attachment, extended before any simulated effect."""

    interval: ps.Interval
    environment: str
    before: Snapshot
    request: channel.Request | None = None
    after: Snapshot | None = None

    def digest(self) -> str:
        return hashlib.sha256(canonical_json(asdict(self))).hexdigest()


@dataclass(frozen=True)
class Fence:
    challenge: str
    environment: str
    revocation: ps.Revocation
    restart_denied: bool
    old_descriptor_denied: bool


@dataclass(frozen=True)
class Barrier:
    """Use writer_barrier.barrier_status on sealed storage, plus pending project rows.

    Active counts every writer session outside closed/stopped. Unresolved
    counts project intents independently of the protected owner receipt.
    A diagnostic status alone never proves revocation.
    """

    id: int
    epoch: int
    revision: int
    phase: str
    active: int
    owner: str | None
    reason: str | None
    resource_id: str | None
    resource_revision: int | None
    operation_id: str | None
    operation_revision: int | None
    operation_hash: str | None
    unresolved: int

    def require_open(self, epoch: int) -> None:
        ps._require(channel._number(self.revision, 0), "invalid project barrier revision")
        expected = Barrier(id=1, phase="open", active=0, epoch=epoch, revision=self.revision,
                           owner=None, resource_id=None, resource_revision=None, reason=None,
                           operation_id=None, operation_revision=None, operation_hash=None, unresolved=0)
        ps._require(canonical_json(asdict(self)) == canonical_json(asdict(expected)),
                    "unresolved project barrier")


@dataclass(frozen=True)
class Inspection:
    """Independent measurements after fencing, including all pending operations.

    The effect witness binds the entire checkpoint, including the exact
    command, both snapshots and the old interval. It is separate from the
    operation acknowledgement in the protected owner journal.
    """

    challenge: str
    actual: Snapshot
    root_marker: tuple[str, int, int] | None
    git_marker: tuple[str, int, int] | None
    barrier: Barrier
    operations: tuple[tuple[str, str], ...]
    effect: str | None


class _Fencing(registry.Authority, Protocol):
    def fence(self, previous: ps.Interval, challenge: str, deadline: float) -> Fence:
        """Forbid restart first. Prove the old environment and all access stopped."""
        ...


class Witness(_Fencing, Protocol):
    def checkpoint(self, previous: ps.Interval, deadline: float) -> Checkpoint: ...

    def inspect(self, fence: Fence, deadline: float) -> Inspection:
        """Revalidate the fence and independently read the sealed storage."""
        ...

    def resolve(self, fence: Fence, plan: Checkpoint, observed: Inspection, outcome: str, deadline: float) -> None:
        """Compare all evidence atomically. Only record the outcome, never run the command."""
        ...


def _snapshot(state: Snapshot) -> None:
    ps._require(type(state) is Snapshot and channel._number(state.epoch) and channel._number(state.generation)
                and channel._number(state.revision, 0)
                and all(type(value) is str and re.fullmatch("[0-9a-f]{64}", value)
                        for value in (state.git, state.journal, state.files)), "invalid sealed versions")


def _check(plan: Checkpoint, previous: ps.Interval) -> None:
    ps._require(type(plan) is Checkpoint and ps._matches(plan.interval, previous)
                and type(plan.environment) is str and bool(plan.environment.strip()), "wrong recovery checkpoint")
    before, after, request = plan.before, plan.after, plan.request
    _snapshot(before)
    if request is None:
        ps._require(after is None, "missing recovery intent")
        return
    _snapshot(after)
    binding = previous.registration
    ps._require(type(request) is channel.Request and request.action == "retry"
                and request.project == binding.project_id and request.admission == binding.admission
                and request.epoch == before.epoch == after.epoch and before.generation == after.generation
                and request.revision == before.revision < after.revision and before.journal != after.journal,
                "invalid recovery intent")


def _reconcile(plan: Checkpoint, inspection: Inspection, challenge: str) -> Inspection:
    ps._require(type(inspection) is Inspection and inspection.challenge == challenge,
                "stale recovery inspection")
    actual = inspection.actual
    _snapshot(actual)
    marker = (plan.interval.registration.project_id, actual.epoch, actual.generation)
    for observed in (inspection.root_marker, inspection.git_marker):
        ps._require(type(observed) is tuple and observed == marker
                    and channel._number(observed[1]) and channel._number(observed[2]),
                    "inconsistent project markers")
    ps._require(type(inspection.barrier) is Barrier, "missing project barrier")
    inspection.barrier.require_open(actual.epoch)
    if plan.request is None:
        ps._require(actual == plan.before and inspection.operations == () and inspection.effect is None,
                    "unexplained project changes")
        return inspection
    if actual == plan.before and inspection.effect is None:
        outcome = "cancelled"
    elif actual == plan.after and inspection.effect == plan.digest():
        outcome = "confirmed"
    else:
        raise ps.LifecycleError("ambiguous operation effect, retain data")
    digest = plan.request.digest().hex()
    terminal = ((digest, outcome),)
    ps._require(inspection.operations in (((digest, "pending"),), terminal), "unresolved journal operations")
    return replace(inspection, operations=terminal)


def _fence(slot: registry._Registry, witness: _Fencing, previous: ps.Interval,
           deadline: float) -> tuple[registry.Anchor, Fence]:
    project = previous.registration.project_id
    pin = slot._verify(project, deadline)
    ps._require(pin.phase == "open" and ps._matches(previous, ps.Interval(pin.registration, pin.nonce)),
                "stale recovery interval")
    challenge = secrets.token_hex(32)
    fence = witness.fence(previous, challenge, deadline)
    ps._require(type(fence) is Fence and fence.challenge == challenge
                and fence.restart_denied is True and fence.old_descriptor_denied is True,
                "old environment access unconfirmed")
    ps._require_revocation(fence.revocation, previous)
    slot._history(pin, deadline)
    return pin, fence


@registry._storage_errors()
def _recover(slot: registry._Registry, witness: Witness, previous: ps.Interval, deadline: float) -> Snapshot:
    project = previous.registration.project_id
    pin, fence = _fence(slot, witness, previous, deadline)
    challenge = fence.challenge
    plan = witness.checkpoint(previous, deadline)
    _check(plan, previous)
    ps._require(fence.environment == plan.environment, "wrong recovery environment")
    ps._time_left(deadline)
    observed = witness.inspect(fence, deadline)
    terminal = _reconcile(plan, observed, challenge)
    slot._verify(project, deadline, pin)
    if observed != terminal:
        witness.resolve(fence, plan, observed, terminal.operations[0][1], deadline)
    ps._time_left(deadline)
    current = witness.checkpoint(previous, deadline)
    _check(current, previous)
    ps._require(current == plan, "recovery checkpoint changed")
    ps._time_left(deadline)
    final = witness.inspect(fence, deadline)
    ps._require(_reconcile(plan, final, challenge) == final == terminal, "unconfirmed recovery outcome")
    slot._history(pin, deadline)
    slot._seal(pin, deadline)
    return final.actual


@dataclass(frozen=True)
class TrialSuccessor:
    scope: ps.ProfileScope
    state: Snapshot

    def status(self, request: channel.Request) -> dict:
        ps._require(type(request) is channel.Request and request.action == "status"
                    and request.epoch == self.state.epoch and request.revision == self.state.revision,
                    "invalid successor request")
        self.scope.check(request.project, request.admission)
        return channel._response(request, self.state.revision, replay=False)


@contextmanager
def trial_successor(
    directory: Path, witness: Witness, previous: ps.Interval, *, deadline: float,
) -> Iterator[TrialSuccessor]:
    """Keep the same exclusive lock through recovery, reservation and shutdown."""
    ps._time_left(deadline)
    ps._require(ps._current.get() is None and type(previous) is ps.Interval
                and type(previous.registration) is ps.Registration, "invalid recovery request")
    project = previous.registration.project_id
    ps._require(type(project) is str and channel._identifier(project) is not None, "invalid recovery project")
    with registry.registry_platform(directory, witness) as slot:
        state = _recover(slot, witness, previous, deadline)
        with ps._open_on(slot, project, deadline=deadline, register=False) as scope:
            ps._require(scope.check(project, previous.registration.admission + 1) != previous.nonce,
                        "previous continuity reused")
            yield TrialSuccessor(scope, state)


@dataclass(frozen=True)
class HeldCheckpoint:
    """Protected by the installation after a successful retained readback.

    The authorization is the original issuance_pin bytes. Git and VM are
    receipt_digest values over the owner's original directory and file pins,
    including vm.rechecked. For the original init operation retain the digest
    returned by ReceiptCopy.seal, distinct from both the coordinator's source
    pins and the client's result hash. Never derive these from recovered files.
    """

    interval: ps.Interval
    environment: str
    authorization: bytes
    request: str
    candidate: str
    git: str
    vm: str
    disk: disk.Pin
    init: str
    init_operation: str


@dataclass(frozen=True)
class HeldPaths:
    git: Path
    vm: Path
    out: Path
    init: Path


class HeldWitness(_Fencing, Protocol):
    def held_checkpoint(self, previous: ps.Interval, deadline: float) -> HeldCheckpoint: ...

    def held_paths(self, fence: Fence, deadline: float) -> HeldPaths:
        """Revalidate the fence and expose only already sealed owner storage."""
        ...


def _read_receipts(path: Path, names: set[str], digest: str, deadline: float) -> dict:
    def directory():
        ps._require(path.resolve(strict=True) == path, "aliased held ledger")
        identity = registry._identity(_private(path, directory=True))
        with os.scandir(path) as entries:
            found = set()
            for entry in entries:
                ps._time_left(deadline)
                ps._require(entry.name in names, "unexpected held receipt")
                found.add(entry.name)
        ps._require(found == names, "missing held receipt")
        return identity

    initial = directory()
    pins = {}
    for name in sorted(names):
        ps._time_left(deadline)
        pins[name] = _pin(path / name)
    ps._require(directory() == initial and host.receipt_digest(initial, pins) == digest, "changed held ledger")
    records = {}
    for name, (_, _, raw) in pins.items():
        ps._time_left(deadline)
        records[name] = decode_evidence(raw)
        ps._require(canonical_json(records[name]) == raw, "noncanonical held evidence")
    return records


def _sha(value) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _initial_file_evidence(binding: str, files: dict, deadline: float) -> None:
    """Compare the init inventory to the original run marker without opening the project."""
    from ai_task import init, runs

    marker = decode_evidence(binding.encode())
    locks = ("state.lock", "cleanup/worktree-maintenance.lock")
    empty = {"inbox.jsonl", "decisions.jsonl", *locks,
             *(f"{name}/.gitkeep" for name in ("runs", "worktrees", "reports", "packets", "cleanup"))}
    pointer, journal = "lifecycle/current.json", "lifecycle/journal.sqlite3"
    required = empty | {pointer, journal, "config.toml", "state.json", "policies/default.toml", runs.POLICY_BASELINE_FILE}
    # Bootstrap sources vary by installation. Never consult a new checkout to infer their presence.
    allowed = required | set(init.BOOTSTRAP_DOCS) | set(init.BOOTSTRAP_SCRIPTS)
    ps._require(type(files) is dict and required <= files.keys() <= allowed, "incomplete held init inventory")
    empty_digest = hashlib.sha256(b"").hexdigest()
    inodes = set()
    for name, row in files.items():
        ps._time_left(deadline)
        ps._require(type(row) is list and len(row) == 4, "invalid held init file")
        ino, mode, changed, digest = row
        ps._require(type(ino) is int and ino > 0 and ino not in inodes
                    and type(mode) is int and 0 < mode <= 0o177777 and stat.S_ISREG(mode)
                    and type(changed) is int and host._digest(digest)
                    and (name in empty) == (digest == empty_digest), "invalid held init file")
        inodes.add(ino)
    ps._require(all(stat.S_IMODE(files[name][1]) == 0o600 for name in (*locks, journal, pointer))
                and str(files[journal][0]) == marker["database"]
                and files[pointer][3] == hashlib.sha256(binding.encode()).hexdigest(), "wrong held init project")
    for name, lock in zip(locks, marker["locks"], strict=True):
        ps._require(type(lock) is list and len(lock) == 3 and type(lock[0]) is int, "invalid held init lock")
        host._same(lock, [lock[0], files[name][0], files[name][2]])


def _verify_init(plan: HeldCheckpoint, paths: HeldPaths, deadline: float) -> dict:
    """Verify exactly the owner's init pair and its link to the subsequent pending run."""
    registration = plan.interval.registration
    request = Command(registration.project_id, 1, registration.admission, plan.init_operation, 0,
                      ("init", "--ownership", "own"))
    source = decode_evidence(plan.authorization)
    ps._require(request.operation != source["client"][1], "reused held init operation")
    intent, result = request.operation + ".intent", request.operation + ".result"
    records = _read_receipts(paths.init, {intent, result}, plan.init, deadline)
    host._same(records[intent], {
        "binding": {"request": request.body(), "continuity": plan.interval.nonce, "digest": request.digest().hex()},
        "before": {"roots": [registration.root, registration.common_git], "mode": "absent", "markers": []},
    })
    files = records[result]["evidence"]["files"]
    evidence = {"binding": _sha(source["binding"]), "files": files}
    host._same(records[result], {"intent": _sha(records[intent]), "result": {}, "evidence": evidence})
    _initial_file_evidence(source["binding"], files, deadline)
    return evidence


def _check_cwd(cwd: dict, path: Path, directory: list[str]) -> None:
    # st_dev is part of the old receipt only. APFS identities survive a remount.
    ps._require(type(cwd["device"]) is int and type(cwd["inode"]) is int and cwd["inode"] > 0
                and len(directory) == 3 and str(cwd["inode"]) == directory[1], "invalid held directory")
    host._same(cwd, {"path": str(path), "directory": directory, "inode": cwd["inode"], "device": cwd["device"]})


def _verify_git(plan: HeldCheckpoint, git: dict) -> set[int]:
    """Match the original command and four independent terminal waits without entering Git."""
    source = decode_evidence(plan.authorization)
    interval, binding = asdict(plan.interval), plan.interval.registration
    commands = git["plan"]["commands"]
    ps._require(canonical_json(source) == plan.authorization and type(commands) is list and len(commands) == 4,
                "incomplete held Git plan")
    host._same(git["plan"], {"interval": interval, "commands": commands,
                             "authorization": hashlib.sha256(plan.authorization).hexdigest()})
    row, operation = source["resource"], source["operation"]["operation_id"]
    task, run, base = row["policy"]["task"], row["producer"], row["policy"]["base"]
    request = Command(binding.project_id, 1, binding.admission, source["client"][1], 0,
                      ("run", task, "--isolated", "--run-id", run))
    ps._require(request.digest().hex() == plan.request and bool(channel._identifier(operation))
                and source["operation"]["phase"] == "pending" and row["kind"] == "worktree",
                "wrong held authorization")
    host._same(source["client"], [0, request.operation, binding.project_id, 1, binding.admission, plan.request, None])
    marker = decode_evidence(source["binding"].encode())
    ps._require(marker["project"] == binding.project_id and _sha(marker["directory"]) == binding.root
                and _sha(marker["git"]) == binding.common_git, "wrong held project")
    root = Path(marker["root"])
    tree = root / ".ai-task/worktrees" / run
    pids = set()
    for i, phase in enumerate(("ref", "registration", "index", "checkout")):
        command = commands[i]
        cwd = root if i < 2 else tree
        _check_cwd(command["cwd"], cwd, marker["directory"] if i < 2 else source["directory"])
        if i % 2:
            host._same(command["cwd"], commands[i - 1]["cwd"])
        step = _sha({"cwd": str(cwd), "operation": operation, "phase": phase, "base": base,
                     "ref": row["ref"], "tree": str(tree), "argv": command["operation"]})
        host._same(command["request"], {"operation": operation, "phase": phase, "plan": step})
        host._same(command["series"], {"task": task, "run": run, "base": base, "root": str(root),
                                       "runtime": str(root.parents[2] / "runtime")})
        before = git[f"{i}.before"]
        identity = before["identity"]
        pid, generation = identity["pid"], identity["generation"]
        ps._require(channel._number(pid) and pid not in pids and type(generation) is str and bool(generation)
                    and host._digest(command["operation"]),
                    "invalid held Git process")
        pids.add(pid)
        host._same(identity, {"role": "git", "interval": interval, "operation": command["operation"],
                              "plan": step, "cwd": command["cwd"], "pid": pid, "generation": generation})
        host._same(before, {"phase": "before", "identity": identity})
        if i == 0:
            host._same(git["0.prepared"], {"phase": "prepared", "identity": identity})
        host._same(git[f"{i}.after"], {"terminal": identity | {"state": "exited", "channels_closed": True,
                                                               "status": 0}, "evidence": _sha(command["after"])})
    return pids


def verify_held(plan: HeldCheckpoint, paths: HeldPaths, *, deadline: float) -> None:
    """Compare three sealed ledgers and the fixed result disk. Grants no authority."""
    ps._time_left(deadline)
    try:
        ps._require(type(plan) is HeldCheckpoint and type(plan.authorization) is bytes
                    and 0 < len(plan.authorization) <= 1 << 20 and type(plan.disk) is disk.Pin
                    and all(host._digest(v) for v in (plan.init, plan.git, plan.vm, plan.request, plan.candidate))
                    and type(paths) is HeldPaths and all(isinstance(p, Path) and p.is_absolute()
                                                         for p in (paths.init, paths.git, paths.vm, paths.out)),
                    "missing held evidence")
        _verify_init(plan, paths, deadline)
        names = {"plan", "0.prepared", "hold.intent", "hold.observed"}
        names.update(f"{i}.{phase}" for i in range(4) for phase in ("before", "after"))
        git = _read_receipts(paths.git, names, plan.git, deadline)
        pids = _verify_git(plan, git)
        vm = _read_receipts(paths.vm, {"vm.intent", "vm.observed", "vm.rechecked"}, plan.vm, deadline)
        intent = vm["vm.intent"]
        guest = intent["registration"]
        pin = plan.disk.digest()
        ps._require(guest["state"] == "registered" and guest["role"] == "vm" and guest["disk"] == pin
                    and channel._number(guest["pid"]) and guest["pid"] not in pids
                    and type(guest["generation"]) is str and bool(guest["generation"])
                    and host._digest(guest["operation"]) and host._digest(intent["writers"]), "wrong held VM binding")
        ino, birth = plan.disk.directory
        _check_cwd(guest["slot"], paths.out, [plan.disk.volume, str(ino), birth])
        host._same(guest["interval"], asdict(plan.interval))
        host._same(intent["pin"], asdict(plan.disk))
        receipt = guest | {"state": "exited", "channels_closed": True, "status": 0}
        host._same(vm["vm.observed"], {"intent": _sha(intent), "receipt": receipt, "revocation": "pending"})
        observed = _sha(vm["vm.observed"])
        host._same(vm["vm.rechecked"], {"observed": observed, "disk": pin})
        for name in ("hold.intent", "hold.observed"):
            host._same(git[name], {"request": plan.request, "candidate": plan.candidate, "vm": observed})
        ps._time_left(deadline)
        disk.verify(paths.out, plan.disk.nonce, plan.disk, written=True)
        ps._time_left(deadline)
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, RecursionError,
            channel.Refused, disk.Unconfirmed) as exc:
        raise ps.LifecycleError("invalid held recovery evidence, retain data") from exc


@dataclass(frozen=True)
class SealedProject:
    """Installation-owned view registered before detach, never rebuilt on remount."""

    root: Path
    manifest: str
    proofs: tuple[str, str, str]


@dataclass(frozen=True)
class HeldProcess:
    """One independently witnessed terminal wait for a registered process."""

    role: str
    pid: int
    generation: str
    operation: str
    status: int
    waited: bool
    channels_closed: bool


@dataclass(frozen=True)
class HeldRevocation:
    """Separate from a diagnostic Fence. There is no native issuer here."""

    challenge: str
    revocation: ps.Revocation
    package: str
    checkpoint: str
    manifest: str
    waits: bytes
    processes: tuple[HeldProcess, ...]
    launcher_waits_verified: bool
    descendants_stopped: bool
    virtualization_stopped: bool
    restart_denied: bool
    old_descriptor_denied: bool
    versions_retained: bool


class RevocationWitness(HeldWitness, Protocol):
    def attest_held(self, previous: ps.Interval, challenge: str, deadline: float) -> HeldRevocation:
        """Independently attest the whole environment, including transferred access."""
        ...


def _check_generation(pid: int, generation: str) -> None:
    ps._require(type(generation) is str, "missing held process generation")
    started = decode_evidence(generation.encode())["started"]
    ps._require(type(started) is list and len(started) == 2 and channel._number(started[0])
                and channel._number(started[1], 0) and started[1] < 1000000
                and generation.encode() == canonical_json({"pid": pid, "started": started}),
                "wrong held process generation")


def _check_held_processes(proof: HeldRevocation, record: bytes, plan: HeldCheckpoint,
                          paths: HeldPaths, deadline: float) -> None:
    ps._require(type(proof.processes) is tuple and len(proof.processes) == 6,
                "incomplete held process evidence")
    names = {"plan", "0.prepared", "hold.intent", "hold.observed"}
    names.update(f"{i}.{phase}" for i in range(4) for phase in ("before", "after"))
    git = _read_receipts(paths.git, names, plan.git, deadline)
    vm = _read_receipts(paths.vm, {"vm.intent", "vm.observed", "vm.rechecked"}, plan.vm, deadline)
    coordinator = decode_evidence(record)
    pid, generation = coordinator["coordinator"]
    expected = [{"role": "coordinator", "pid": pid, "generation": generation, "operation": coordinator["operation"]},
                *(git[f"{i}.before"]["identity"] for i in range(4)), vm["vm.intent"]["registration"]]
    # The five historical launcher waits have no generation column. They
    # must be authenticated separately and cannot replace any writer's wait.
    launchers = {role: pid for role, pid, _ in json.loads(proof.waits)[4]}
    _check_generation(launchers["vm"], vm["vm.intent"]["launcher"])
    seen = set(launchers.values())
    roles = ("coordinator", "git", "git", "git", "git", "vm")
    for observed, registered, role in zip(proof.processes, expected, roles, strict=True):
        ps._require(type(observed) is HeldProcess and observed.role == registered["role"] == role
                    and channel._number(observed.pid, 2) and observed.pid < 2**31
                    and observed.pid == registered["pid"] and observed.pid not in seen
                    and type(observed.generation) is str and observed.generation == registered["generation"]
                    and host._digest(observed.operation) and observed.operation == registered["operation"]
                    and type(observed.status) is int and observed.status == 0
                    and observed.waited is True and observed.channels_closed is True, "wrong held writer wait")
        seen.add(observed.pid)
        _check_generation(observed.pid, observed.generation)


def verify_held_revocation(slot: registry._Registry, pin: registry.Anchor, plan: HeldCheckpoint,
                           paths: HeldPaths, sealed: SealedProject, trial: host.HeldTrial,
                           record: bytes, waits: bytes, *, deadline: float) -> None:
    """Validate a synthetic witness under the same open lock. Never close or admit.

    Only the installed authority supplies the independent evidence. Do not
    synthesize it from the stored waits, a time limit or a process inventory.
    """
    _attest_exits(slot, pin, plan, paths, sealed, trial, record, waits, deadline)
    _sealed(plan, paths, sealed, deadline)
    ps._time_left(deadline)


def _attest_exits(slot, pin, plan, paths, sealed, trial, record, waits, deadline):
    """Check prior exits only. Every caller must then independently inspect the current project."""
    ps._time_left(deadline)
    ps._require(ps._current.get() is None and type(slot) is registry._Registry and slot.pin is None
                and type(pin) is registry.Anchor and pin.phase == "open" and type(plan) is HeldCheckpoint
                and type(paths) is HeldPaths and type(sealed) is SealedProject
                and callable(getattr(slot.authority, "attest_held", None)), "missing independent held witness")
    with host._transport():
        slot._owner()
        previous = ps.Interval(pin.registration, pin.nonce)
        project = pin.registration.project_id
        slot._verify(project, deadline, pin)
        slot._history(pin, deadline)
        retained = host.retained_checkpoint(trial, record, waits)
        ps._require(ps._matches(trial.interval, previous) and ps._matches(plan.interval, previous)
                    and retained == plan and plan.disk.digest() == retained.disk.digest()
                    and trial.proofs == sealed.proofs, "different held installation evidence")
        ps._time_left(deadline)
        challenge = secrets.token_hex(32)
        proof = slot.authority.attest_held(previous, challenge, deadline)
        ps._time_left(deadline)
        ps._require(type(proof) is HeldRevocation and type(proof.challenge) is str and proof.challenge == challenge
                    and host._digest(proof.package) and proof.package == trial.package
                    and host._digest(proof.checkpoint) and proof.checkpoint == trial.checkpoint
                    and host._digest(proof.manifest) and proof.manifest == sealed.manifest
                    and type(proof.waits) is bytes and proof.waits == waits
                    and proof.launcher_waits_verified is True and proof.descendants_stopped is True
                    and proof.virtualization_stopped is True and proof.restart_denied is True
                    and proof.old_descriptor_denied is True and proof.versions_retained is True,
                    "independent held revocation unconfirmed")
        ps._require_revocation(proof.revocation, previous)
        _check_held_processes(proof, record, plan, paths, deadline)
        slot._verify(project, deadline, pin)
        slot._history(pin, deadline)


def _sealed(plan: HeldCheckpoint, paths: HeldPaths, sealed: SealedProject | None, deadline: float) -> None:
    verify_held(plan, paths, deadline=deadline)
    if sealed is None:
        return
    from ai_task.profile_commands import verify_held_project
    from ai_task.profile_owner_writes import held_manifest

    ps._require(type(sealed) is SealedProject and isinstance(sealed.root, Path) and sealed.root.is_absolute()
                and host._digest(sealed.manifest) and type(sealed.proofs) is tuple
                and len(sealed.proofs) == 3 and all(host._digest(item) for item in sealed.proofs),
                "missing independent installation evidence")
    expected = (paths.vm / "vm.observed", paths.git / "hold.observed", paths.vm / "vm.intent")
    ps._require(tuple(hashlib.sha256(_pin(path)[2]).hexdigest() for path in expected) == sealed.proofs,
                "different installation receipts")
    ps._require(os.statvfs(sealed.root).f_flag & os.ST_RDONLY != 0
                and held_manifest(sealed.root, deadline=deadline) == sealed.manifest,
                "changed project after detach")
    verify_held_project(sealed.root, plan, paths, deadline=deadline)
    ps._require(held_manifest(sealed.root, deadline=deadline) == sealed.manifest, "changed sealed project")
    ps._time_left(deadline)


@registry._storage_errors()
def inspect_held(directory: Path, witness: HeldWitness, previous: ps.Interval, *,
                 deadline: float, sealed: SealedProject | None = None) -> None:
    """Inspect under the original lock. Keep the interval open.

    Without a sealed view only external receipts and disk are checked.
    Neither inspection reconciles the command or permits a successor.
    """
    with _locked_held(directory, witness, previous, deadline, sealed):
        pass


@contextmanager
def _locked_held(directory: Path, witness: HeldWitness, previous: ps.Interval,
                 deadline: float, sealed: SealedProject | None, *,
                 receipts: tuple[HeldOriginals, bytes, bytes] | None = None):
    ps._time_left(deadline)
    ps._require(ps._current.get() is None and type(previous) is ps.Interval
                and type(previous.registration) is ps.Registration
                and bool(channel._identifier(previous.registration.project_id))
                and all(callable(getattr(witness, name, None)) for name in ("fence", "held_checkpoint", "held_paths")),
                "invalid held interval or witness")
    project = previous.registration.project_id
    with registry.registry_platform(directory, witness) as slot:
        baseline = None if receipts is None else _held_originals(*receipts, deadline=deadline)
        pin, fence = _fence(slot, witness, previous, deadline)
        slot._verify(project, deadline, pin)
        plan = witness.held_checkpoint(previous, deadline)
        ps._require(type(plan) is HeldCheckpoint and ps._matches(plan.interval, previous)
                    and type(plan.environment) is str and bool(plan.environment.strip())
                    and plan.environment == fence.environment, "missing original held checkpoint")
        previous_paths = None
        for _ in range(2):
            ps._time_left(deadline)
            paths = witness.held_paths(fence, deadline)
            ps._require(previous_paths is None or previous_paths == paths, "changed held paths")
            previous_paths = paths
            _sealed(plan, paths, sealed, deadline)
            current = witness.held_checkpoint(previous, deadline)
            ps._require(type(current) is HeldCheckpoint and current == plan and ps._matches(current.interval, previous)
                        and current.disk.digest() == plan.disk.digest(), "held checkpoint changed")
            slot._verify(project, deadline, pin)
            slot._history(pin, deadline)
            ps._time_left(deadline)
        # The last registry verification calls the witness. No external
        # callback may intervene between this final complete read and return.
        _sealed(plan, paths, sealed, deadline)
        yield slot, pin, plan, paths, baseline


@dataclass(frozen=True)
class HeldPreview:
    """Fingerprints only. Never a replacement database, command receipt or admission."""

    request: str
    candidate: str
    project_manifest: str
    original_database: str
    before: str
    after: str


def _preview_versions(plan: HeldCheckpoint, paths: HeldPaths, sealed: SealedProject, deadline: float,
                      *, successor: bool = False) -> tuple[HeldPreview, bytes | None]:
    from ai_task import profile_owner_writes as writers
    from ai_task import project_mode
    from ai_task.local_storage import read_local_regular_file

    ps._time_left(deadline)
    binding = plan.interval.registration
    source = decode_evidence(plan.authorization)
    root = sealed.root
    project = project_mode.Project(root, root / ".git", "v2", binding.project_id, 1, 1, source["binding"], True, True)
    operation = source["operation"]["operation_id"]
    ps._require(bool(channel._identifier(operation)) and os.statvfs(root).f_flag & os.ST_RDONLY != 0,
                "sealed issuance required")
    state = root / ".ai-task/state.json"
    raw = read_local_regular_file(state, project_mode.WORKTREE_PASS_BYTES)
    candidate = decode_evidence(raw, max_entries=100000)["runs"][source["resource"]["producer"]]
    ps._require(type(candidate) is dict and _sha(candidate) == plan.candidate, "different preview candidate")
    receipt = project.directory / f"issued-{operation}.json"
    tree = hashlib.sha256(_pin(receipt)[2]).hexdigest()
    git = tuple(decode_evidence(_pin(paths.git / f"{index}.before")[2])["identity"] for index in range(4))
    vm = decode_evidence(_pin(paths.vm / "vm.intent")[2])
    database = read_local_regular_file(project.database, 64 << 20, expected=_private(project.database))
    before, after = writers.trial_database_versions(
        database, plan, candidate, identities=(*git, vm["registration"]), writers=vm["writers"],
        tree_receipt=tree, deadline=deadline,
    )
    ps._require(host._digest(before) and host._digest(after) and before != after, "unverified preview versions")
    _sealed(plan, paths, sealed, deadline)
    preview = HeldPreview(plan.request, plan.candidate, sealed.manifest, hashlib.sha256(database).hexdigest(),
                          before, after)
    if not successor:
        return preview, None
    from ai_task.profile_commands import _commit_successor_rows

    with closing(sqlite3.connect(":memory:", isolation_level=None, cached_statements=0, timeout=0)) as db:
        db.deserialize(database)
        db.row_factory = sqlite3.Row
        db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
        if hasattr(sqlite3, "SQLITE_DBCONFIG_DEFENSIVE"):
            db.setconfig(sqlite3.SQLITE_DBCONFIG_DEFENSIVE, True)
        image = _commit_successor_rows(db, plan, candidate, preview, manifest=sealed.manifest,
                                       identities=(*git, vm["registration"]), writers=vm["writers"],
                                       tree_receipt=tree, deadline=deadline)
    return preview, image


@dataclass(frozen=True)
class HeldStorage:
    """Installer response for an isolated copy. The external pin is independent of these files."""

    challenge: str
    previous: str
    intent: bytes | None
    image: bytes | None
    readback: bytes | None
    remounted: bool


class SuccessorWitness(RevocationWitness, Protocol):
    def read_storage(self, trial: host.HeldTrial, challenge: str, deadline: float) -> HeldStorage:
        """Check the latest external pin and read the complete isolated store.

        Only attest remounted in a fresh reader after normal detach and separate
        read-only reattachment, with the original writer excluded.
        """
        ...

    def preserve(self, trial: host.HeldTrial, observed: HeldStorage, phase: str, data: bytes, deadline: float) -> bool:
        """Compare and append once outside the project. Sync file, directory and external pin."""
        ...


@registry._storage_errors()
def stage_held(directory: Path, witness: SuccessorWitness, trial: host.HeldTrial, originals: HeldOriginals,
               record: bytes, waits: bytes, sealed: SealedProject, *, deadline: float) -> str:
    """Advance one external artifact under the open registry lock. Never install it or grant admission."""
    ps._require(type(trial) is host.HeldTrial and type(sealed) is SealedProject
                and type(originals) is HeldOriginals and trial.proofs == sealed.proofs
                and all(callable(getattr(witness, name, None)) for name in
                        ("attest_held", "read_storage", "preserve")), "independent installer required")
    try:
        for path in (originals.checkpoint, originals.waits):
            ps._require(all(isinstance(p, Path) and p.is_absolute() and ".." not in p.parts
                            for p in (sealed.root, directory, path))
                        and not path.is_relative_to(sealed.root) and not path.is_relative_to(directory),
                        "originals must be external")
        with _locked_held(directory, witness, trial.interval, deadline, sealed,
                          receipts=(originals, record, waits)) as (slot, pin, plan, paths, baseline):
            verify_held_revocation(slot, pin, plan, paths, sealed, trial, record, waits, deadline=deadline)
            preview, image = _preview_versions(plan, paths, sealed, deadline, successor=True)
            ps._require(type(image) is bytes, "missing isolated successor")
            digest = hashlib.sha256(image).hexdigest()
            evidence = _sha([trial.checkpoint, trial.waits, plan.git, plan.vm, plan.init, plan.disk.digest()])
            intent = held_intent(trial, preview, image_digest=digest, evidence_digest=evidence)

            def observe() -> tuple[HeldStorage, str]:
                ps._time_left(deadline)
                challenge = secrets.token_hex(32)
                slot._verify(pin.registration.project_id, deadline, pin)
                result = witness.read_storage(trial, challenge, deadline)
                ps._require(type(result) is HeldStorage and type(result.challenge) is str
                            and result.challenge == challenge and type(result.remounted) is bool,
                            "unconfirmed external store")
                phase = held_phase(trial, preview, image_digest=digest, evidence_digest=evidence,
                                   intent=result.intent, image=result.image, readback=result.readback,
                                   previous=result.previous)
                ps._require(result.previous == phase and (result.image is None or result.image == image),
                            "unconfirmed external phase")
                # No authority callback between the last store observation and the local checks.
                slot._record(pin, pin.name)
                slot._history(pin, deadline)
                _sealed(plan, paths, sealed, deadline)
                ps._require(_held_originals(originals, record, waits, deadline=deadline) == baseline,
                            "original installation records changed")
                ps._time_left(deadline)
                return result, phase

            observed, phase = observe()
            if phase == "rechecked":
                return phase
            if phase == "absent":
                target, payload = "intent", intent
            elif phase == "intent":
                target, payload = "image", image
            else:
                ps._require(phase == "image" and observed.remounted, "independent reattachment required")
                target, payload = "rechecked", held_readback(intent, observed.image, preview.after)
            ps._require(witness.preserve(trial, observed, target, payload, deadline) is True,
                        "unconfirmed external publication")
            _, confirmed = observe()
            ps._require(confirmed == target, "external phase did not advance exactly once")
            return confirmed
    except (AttributeError, IndexError, KeyError, TypeError, RecursionError, sqlite3.Error, channel.Refused) as exc:
        raise ps.LifecycleError("unconfirmed successor, retain original and all copies") from exc


@registry._storage_errors()
def preview_held(directory: Path, witness: HeldWitness, trial: host.HeldTrial, record: bytes, waits: bytes,
                 sealed: SealedProject, *, deadline: float) -> HeldPreview:
    """Exercise the exact command and barrier delta in memory under one owner lock.

    No CLI entry, writable volume, slot closure or installation grant. A passive
    inspection alone cannot stand in for the independent revocation witness.
    """
    ps._require(type(trial) is host.HeldTrial and type(sealed) is SealedProject
                and trial.proofs == sealed.proofs and callable(getattr(witness, "attest_held", None)),
                "independent held trial proof required")
    try:
        with _locked_held(directory, witness, trial.interval, deadline, sealed) as (slot, pin, plan, paths, _):
            verify_held_revocation(slot, pin, plan, paths, sealed, trial, record, waits, deadline=deadline)
            return _preview_versions(plan, paths, sealed, deadline)[0]
    except (AttributeError, IndexError, KeyError, TypeError, RecursionError, channel.Refused) as exc:
        raise ps.LifecycleError("unconfirmed preview, retain data") from exc


def held_intent(trial: host.HeldTrial, preview: HeldPreview, *, image_digest: str, evidence_digest: str) -> bytes:
    """Describe a separate synthetic image. The installer must independently pin all four inputs."""
    ps._require(type(trial) is host.HeldTrial and type(preview) is HeldPreview
                and type(trial.interval) is ps.Interval and type(trial.interval.registration) is ps.Registration,
                "missing held intent inputs")
    binding = trial.interval.registration
    ps._require(ps._valid(binding, binding.project_id) and binding.admission == 1
                and bool(channel._identifier(binding.project_id)) and type(trial.init_operation) is str
                and bool(channel._identifier(trial.init_operation)) and type(trial.proofs) is tuple
                and len(trial.proofs) == 3, "invalid held intent binding")
    fingerprints = (trial.interval.nonce, trial.run_request, trial.coordinator_argv, trial.package,
                    trial.checkpoint, trial.waits, *trial.proofs, preview.request, preview.candidate,
                    preview.project_manifest, preview.original_database, preview.before, preview.after,
                    image_digest, evidence_digest)
    ps._require(all(host._digest(value) for value in fingerprints) and trial.run_request == preview.request
                and preview.before != preview.after and image_digest != preview.original_database,
                "conflicting held intent")
    raw = canonical_json({
        "kind": "held-image-intent-v1", "trial": asdict(trial), "preview": asdict(preview),
        "image": image_digest, "evidence": evidence_digest,
        "requires": ["open-registry-unchanged", "independent-revocation", "original-project-sealed",
                     "protected-intent-first", "separate-image-only", "independent-readback"],
    })
    ps._require(len(raw) <= 16384, "oversized held intent")
    return raw


def _held_image_digest(image: bytes) -> str:
    ps._require(type(image) is bytes and 512 <= len(image) <= 64 << 20, "invalid held image size")
    size = int.from_bytes(image[16:18], "big")
    size = 65536 if size == 1 else size
    ps._require(image[:16] == b"SQLite format 3\0" and image[18:20] == b"\x01\x01"
                and 512 <= size <= 65536 and size & (size - 1) == 0
                and size * int.from_bytes(image[28:32], "big") == len(image)
                and size - image[20] >= 480 and image[21:24] == bytes((64, 32, 32))
                and int.from_bytes(image[56:60], "big") == 1 and image[100] in (5, 13),
                "invalid held SQLite image")
    return hashlib.sha256(image).hexdigest()


def _readback_bytes(intent: bytes, digest: str, after: str) -> bytes:
    return canonical_json({"kind": "held-image-readback-v1", "intent": hashlib.sha256(intent).hexdigest(),
                           "image": digest, "after": after})


def held_readback(intent: bytes, image: bytes, after: str) -> bytes:
    """Format the independent reader's observation. Header checks alone cannot attest SQLite contents."""
    ps._require(type(intent) is bytes and 0 < len(intent) <= 16384 and host._digest(after), "invalid held readback")
    digest = _held_image_digest(image)
    with host._transport():
        data = decode_evidence(intent)
        fields = data["trial"]
        wire = fields["interval"]
        interval = ps.Interval(ps.Registration(**wire["registration"]), wire["nonce"])
        fields.update(interval=interval, proofs=tuple(fields["proofs"]))
        preview = HeldPreview(**data["preview"])
        ps._require(intent == held_intent(host.HeldTrial(**fields), preview, image_digest=digest,
                                          evidence_digest=data["evidence"]) and after == preview.after,
                    "wrong held image or readback")
    return _readback_bytes(intent, digest, after)


def held_phase(trial: host.HeldTrial, preview: HeldPreview, *, image_digest: str, evidence_digest: str,
               intent: bytes | None, image: bytes | None, readback: bytes | None, previous: str) -> str:
    """Classify immutable observations against installer pins. No repair, publication or grant.

    Only confirmed absence is None. A separately protected prior phase detects a lost suffix.
    A recovered snapshot may contain several more steps, but never a gap or a different prefix.
    """
    phases = ("absent", "intent", "image", "rechecked")
    ps._require(type(previous) is str and previous in phases, "unknown prior held phase")
    expected = held_intent(trial, preview, image_digest=image_digest, evidence_digest=evidence_digest)
    phase = 0
    if intent is not None:
        ps._require(type(intent) is bytes and intent == expected, "conflicting held intent bytes")
        phase = 1
    if image is not None:
        ps._require(phase == 1, "held image without intent")
        ps._require(_held_image_digest(image) == image_digest, "conflicting held image")
        phase = 2
    if readback is not None:
        ps._require(phase == 2 and type(readback) is bytes
                    and readback == _readback_bytes(expected, image_digest, preview.after), "unconfirmed held readback")
        phase = 3
    ps._require(phase >= phases.index(previous), "lost prior held evidence")
    return phases[phase]


@dataclass(frozen=True)
class HeldInstallation:
    """One response from the independent installer in the disposable APFS trial.

    Application is bound to the previously checked RO image. Only the installer
    can store its separate intent and backup, consume the attempt before RW
    attachment and attest that the writer exited before the next RO inspection.
    """

    challenge: str
    action: str
    storage: HeldStorage
    original: bytes
    intent: bytes
    exclusive: bool
    fresh_process: bool
    access_confined: bool
    original_retained: bool


@dataclass
class _HeldApply:
    """Single-use call frame. Never pass this object to the witness or a CLI client."""

    root: Path
    plan: HeldCheckpoint
    preview: HeldPreview
    candidate: dict
    identities: tuple
    writers: str
    tree_receipt: str
    original: bytes
    image: bytes
    identity: tuple[int, int]
    slot: registry._Registry
    pin: registry.Anchor
    deadline: float
    verify: Callable[[], None]
    state: str = "fresh"

    def _require(self, deadline: float, phase: str) -> None:
        ps._time_left(deadline)
        ps._require(_applying.get() is self and self.state == phase and deadline == self.deadline
                    and ps._current.get() is None, "inactive held application")
        self.slot._owner()

    def claim(self, deadline: float) -> None:
        self._require(deadline, "fresh")
        self.state = "claimed"

    def check(self, deadline: float) -> None:
        self._require(deadline, "claimed")
        self.state = "checking"
        self.verify()
        self._require(deadline, "checking")
        self.state = "checked"


_applying = ContextVar("_applying", default=None)


def _disposable(root: Path, action: str) -> None:
    from ai_task.profile_volume import native_path

    ps._require(isinstance(root, Path) and native_path(root) and os.getuid() == os.geteuid()
                == os.getgid() == os.getegid() and 500000 <= os.getuid() < 1000000,
                "not a disposable trial installation")
    gate = root.parents[2]
    area = root.parent
    gid = gate.lstat().st_gid
    ps._require(root.resolve(strict=True) == root and 1000000 <= gid < 1700000
                and all(p.lstat().st_uid == 0 and 1000000 <= p.lstat().st_gid < 1700000
                        and stat.S_IMODE(p.lstat().st_mode) == 0o710 for p in (gate, area))
                and (area.lstat().st_gid != gid) is (action == "apply")
                and area.stat().st_dev != gate.stat().st_dev
                and bool(os.statvfs(root).f_flag & os.ST_RDONLY) is (action != "apply"),
                "unconfirmed trial gate or mount")


def _application_record(trial, plan, sealed, storage, original, stable):
    ps._require(type(storage) is HeldStorage and storage.previous == "rechecked"
                and type(storage.intent) is bytes and type(storage.image) is bytes and type(original) is bytes
                and 512 <= len(original) <= 64 << 20 and host._digest(stable), "missing held application data")
    preview = HeldPreview(**decode_evidence(storage.intent)["preview"])
    evidence = _sha([trial.checkpoint, trial.waits, plan.git, plan.vm, plan.init, plan.disk.digest()])
    ps._require(preview.candidate == plan.candidate and preview.project_manifest == sealed.manifest
                and hashlib.sha256(original).hexdigest() == preview.original_database
                and held_phase(trial, preview, image_digest=_held_image_digest(storage.image),
                               evidence_digest=evidence, intent=storage.intent, image=storage.image,
                               readback=storage.readback, previous=storage.previous) == "rechecked",
                "unconfirmed prior staging")
    return preview, canonical_json({"kind": "held-apply-v1", "retained": preview.original_database,
                                    "unchanged": stable, "receipt": hashlib.sha256(storage.readback).hexdigest(),
                                    "checkpoint": trial.checkpoint, "waits": trial.waits})


def _install_rows(slot, pin, plan, paths, root, preview, proof, verify, deadline):
    from ai_task import profile_commands, project_mode
    from ai_task.local_storage import read_local_regular_file

    source = decode_evidence(plan.authorization)
    operation = source["operation"]["operation_id"]
    ps._require(bool(channel._identifier(operation)), "missing pending operation")
    raw = read_local_regular_file(root / ".ai-task/state.json", project_mode.WORKTREE_PASS_BYTES)
    candidate = decode_evidence(raw, max_entries=100000)["runs"][source["resource"]["producer"]]
    lifecycle = root / ".ai-task/lifecycle"
    receipt = hashlib.sha256(_pin(lifecycle / f"issued-{operation}.json")[2]).hexdigest()
    git = tuple(decode_evidence(_pin(paths.git / f"{index}.before")[2])["identity"] for index in range(4))
    vm = decode_evidence(_pin(paths.vm / "vm.intent")[2])
    identity = registry._identity(_private(lifecycle / "journal.sqlite3"))
    permit = _HeldApply(root, plan, preview, candidate, (*git, vm["registration"]), vm["writers"],
                        receipt, proof.original, proof.storage.image, identity, slot, pin, deadline, verify)
    token = _applying.set(permit)
    try:
        result = profile_commands._apply_held_rows(permit, deadline=deadline)
        permit._require(deadline, "checked")
        ps._require(host._digest(result) and result != preview.original_database, "missing held commit")
        return result
    finally:
        permit.state = "expired"
        _applying.reset(token)


@registry._storage_errors()
def install_held_trial(directory: Path, witness, trial: host.HeldTrial, originals: HeldOriginals,
                       record: bytes, waits: bytes, sealed: SealedProject, *, action: str, deadline: float) -> bytes:
    """One confined process per action, only on the synthetic installation.

    Prepare the external intent under RO, or apply under a fresh installer
    authorization, or confirm after detach under RO. Never seal the registry.
    The installer must retain all versions even on a lost response.
    """
    from ai_task import profile_owner_writes as writes

    ps._time_left(deadline)
    ps._require(_applying.get() is None and ps._current.get() is None and type(action) is str
                and action in ("prepare", "apply", "inspect") and type(trial) is host.HeldTrial
                and type(originals) is HeldOriginals and type(sealed) is SealedProject
                and trial.proofs == sealed.proofs and callable(getattr(witness, "installation", None)),
                "invalid synthetic application")
    root = sealed.root
    _disposable(root, action)
    with host._transport(), registry.registry_platform(directory, witness) as slot:
        for path in (originals.checkpoint, originals.waits):
            ps._require(isinstance(path, Path) and path.is_absolute() and ".." not in path.parts
                        and not path.is_relative_to(root) and not path.is_relative_to(directory),
                        "expected installer receipts")
        baseline = _held_originals(originals, record, waits, deadline=deadline)
        plan = host.retained_checkpoint(trial, record, waits)
        pin, fence = _fence(slot, witness, trial.interval, deadline)
        ps._require(fence.environment == plan.environment, "wrong application environment")
        paths = witness.held_paths(fence, deadline)
        ps._require(type(paths) is HeldPaths and all(isinstance(p, Path) and p.is_absolute()
                    and ".." not in p.parts and not p.is_relative_to(root) for p in
                    (directory, paths.init, paths.git, paths.vm, paths.out)), "external evidence required")
        verify_held(plan, paths, deadline=deadline)
        _attest_exits(slot, pin, plan, paths, sealed, trial, record, waits, deadline)
        stable = writes.held_apply_manifest(root, deadline=deadline)

        def verify_external():
            # Never open another descriptor for the project journal during a SQLite transaction.
            slot._record(pin, pin.name)
            slot._history(pin, deadline)
            verify_held(plan, paths, deadline=deadline)
            ps._require(_held_originals(originals, record, waits, deadline=deadline) == baseline,
                        "original installer records changed")

        def verify_project():
            _disposable(root, action)
            ps._require(writes.held_apply_manifest(root, deadline=deadline) == stable,
                        "changed data outside the authorized delta")
            verify_external()

        challenge = secrets.token_hex(32)
        proof = witness.installation(trial, action, challenge, deadline)
        ps._require(type(proof) is HeldInstallation and type(proof.challenge) is str
                    and proof.challenge == challenge and type(proof.action) is str and proof.action == action
                    and proof.exclusive is True and proof.fresh_process is True and proof.access_confined is True
                    and proof.original_retained is True and type(proof.storage) is HeldStorage
                    and proof.storage.challenge == challenge and proof.storage.remounted is True,
                    "missing installation control")
        preview, intent = _application_record(trial, plan, sealed, proof.storage, proof.original, stable)
        ps._require(type(proof.intent) is bytes and proof.intent == (b"" if action == "prepare" else intent),
                    "different application intent")
        verify_project()
        if action == "inspect":
            actual = writes.inspect_applied_journal(root, plan, preview, deadline=deadline)
            manifest = writes.held_manifest(root, deadline=deadline)
            ps._require(host._digest(actual) and actual != preview.original_database
                        and manifest != sealed.manifest, "unconfirmed application")
        else:
            ps._require(writes.held_manifest(root, deadline=deadline) == sealed.manifest,
                        "original held project changed")
            if action == "prepare":
                _sealed(plan, paths, sealed, deadline)
                expected, image = _preview_versions(plan, paths, sealed, deadline, successor=True)
                ps._require(expected == preview and image == proof.storage.image,
                            "different application preview")
                verify_project()
                return intent
            actual = _install_rows(slot, pin, plan, paths, root, preview, proof, verify_external, deadline)
            manifest = writes.held_manifest(root, deadline=deadline)
        verify_project()
        ps._time_left(deadline)
        return canonical_json({"intent": hashlib.sha256(intent).hexdigest(),
                               "database": actual, "manifest": manifest, "after": preview.after})


@dataclass(frozen=True)
class AppliedExit:
    """Independent installer observation after the writer and both later readers have exited."""

    challenge: str
    storage: HeldStorage
    backup: bytes
    application: bytes
    result: bytes
    inspections: tuple[bytes, bytes]
    stopped: tuple[int, int, int]
    detached: bool
    sealed: bool
    confined: bool
    terminal_waits: bool
    exclusive: bool


def _detached_trial(root: Path) -> None:
    from ai_task.profile_volume import native_path

    ps._require(isinstance(root, Path) and native_path(root) and os.getuid() == os.geteuid()
                == os.getgid() == os.getegid() and 500000 <= os.getuid() < 1000000,
                "not a disposable trial installation")
    gate = root.parents[2]
    info = gate.lstat()
    ps._require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o710
                and 1000000 <= info.st_gid < 1700000 and gate.resolve(strict=True) == gate,
                "unconfirmed trial gate")
    try:
        root.parents[1].lstat()
    except FileNotFoundError:
        return
    raise ps.LifecycleError("project still attached")


@registry._storage_errors()
def finish_applied_trial(directory: Path, witness, trial: host.HeldTrial, originals: HeldOriginals,
                         record: bytes, waits: bytes, sealed: SealedProject, *, deadline: float) -> registry.Anchor:
    """Seal only the first synthetic interval. Never attach a project or issue a second admission."""
    from ai_task.profile_receipts import _applied_receipts

    ps._time_left(deadline)
    ps._require(_applying.get() is None and ps._current.get() is None and type(trial) is host.HeldTrial
                and type(originals) is HeldOriginals and type(sealed) is SealedProject
                and trial.proofs == sealed.proofs and callable(getattr(witness, "applied_exit", None)),
                "independent applied exit required")
    _detached_trial(sealed.root)
    with host._transport(), registry.registry_platform(directory, witness) as slot:
        for path in (originals.checkpoint, originals.waits):
            ps._require(isinstance(path, Path) and path.is_absolute() and ".." not in path.parts
                        and not path.is_relative_to(sealed.root.parents[1]) and not path.is_relative_to(directory),
                        "expected installer receipts")
        baseline = _held_originals(originals, record, waits, deadline=deadline)
        plan = host.retained_checkpoint(trial, record, waits)
        pin, fence = _fence(slot, witness, trial.interval, deadline)
        ps._require(fence.environment == plan.environment, "wrong closure environment")
        paths = witness.held_paths(fence, deadline)
        verify_held(plan, paths, deadline=deadline)
        _attest_exits(slot, pin, plan, paths, sealed, trial, record, waits, deadline)
        expected = None

        def check() -> None:
            nonlocal expected
            ps._time_left(deadline)
            challenge = secrets.token_hex(32)
            exit_proof = witness.applied_exit(trial, challenge, deadline)
            ps._require(type(exit_proof) is AppliedExit and type(exit_proof.challenge) is str
                        and exit_proof.challenge == challenge and type(exit_proof.storage) is HeldStorage
                        and exit_proof.storage.challenge == challenge and exit_proof.storage.remounted is True
                        and exit_proof.detached is True and exit_proof.sealed is True and exit_proof.confined is True
                        and exit_proof.terminal_waits is True and exit_proof.exclusive is True
                        and type(exit_proof.stopped) is tuple and len(exit_proof.stopped) == 3
                        and all(channel._number(pid, 2) and pid < 2**31 for pid in exit_proof.stopped)
                        and len({*exit_proof.stopped, os.getpid()}) == 4, "incomplete application shutdown")
            stable = decode_evidence(exit_proof.application)["unchanged"]
            preview, intent = _application_record(trial, plan, sealed, exit_proof.storage, exit_proof.backup, stable)
            ps._require(intent == exit_proof.application, "wrong application for closure")
            result = _applied_receipts(preview, exit_proof.storage.intent, intent, exit_proof.result,
                                       exit_proof.inspections, checkpoint=trial.checkpoint, waits=trial.waits)
            current = (result, exit_proof.stopped)
            ps._require(expected is None or expected == current, "different application after detach")
            expected = current
            _detached_trial(sealed.root)
            slot._record(pin, pin.name)
            verify_held(plan, paths, deadline=deadline)
            ps._require(_held_originals(originals, record, waits, deadline=deadline) == baseline,
                        "changed installation during closure")

        check()
        return registry._finish_applied(slot, pin, check, deadline=deadline)
