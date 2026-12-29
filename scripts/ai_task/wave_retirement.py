"""One ordinary checkout in an explicitly guaranteed idle interval.

The operator excludes external writes. Process and file observations are
additional vetoes only. Never attest permanent shutdown or grant another run.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar

from ai_task import (
    checkout_outputs,
    claude_attempt,
    issuance,
    runtime_state,
    state_index,
    tree_archive,
    tree_release,
    writer_barrier,
)
from ai_task.issuance import _check
from ai_task.local_storage import decode_evidence, linked_worktree_registration
from ai_task.project_mode import LifecycleError, working_v2
from ai_task.worktree_lock import worktree_maintenance_lock

_current = ContextVar("ordinary_wave_retirement", default=None)


def enabled(project):
    if sys.platform != "darwin" or not working_v2(project) or not project.common or not project.worktrees:
        return False
    name = issuance.read_issue_config(project.root).get("default_policy", "default")
    policy, _ = issuance.read_issue_policy(project.root, name, detect_stacks=False)
    return policy["cleanup"].get("guaranteed_wave_downtime") is True


def _absent(pid, *, group=False):
    _check(type(pid) is int and 1 < pid < 2**31, "unknown writer identity")
    try:
        if group:
            os.killpg(pid, 0)
        else:
            os.kill(pid, 0)
    except ProcessLookupError:
        return
    raise LifecycleError("writer or process group still present")


def _process_rows(options, deadline):
    writer_barrier._check_time(deadline)
    try:
        result = subprocess.run(
            ["/bin/ps", *options],
            env={"LC_ALL": "C", "TZ": "UTC"}, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, encoding="ascii", check=True,
            timeout=min(1, deadline - time.monotonic()),
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise LifecycleError("unverified worker start time") from exc
    writer_barrier._check_time(deadline)
    _check(not result.returncode and not result.stderr, "unverified worker start time")
    return result.stdout.splitlines()


def _confirm_later(state, stamp, started):
    try:
        birth = dt.datetime.strptime(stamp.strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=dt.timezone.utc)
    except ValueError as exc:
        raise LifecycleError("unverified worker start time") from exc
    _check(state[0] in "IRSUT"
           and birth.strftime("%a %b %e %H:%M:%S %Y").split() == stamp.split()
           and birth.timestamp() <= time.time(), "unverified worker start time")
    _check(started < birth.timestamp(), "worker PID still present, no later start confirmed")


def _later_process(pid, started, deadline):
    """macOS may deny libproc access to a system process that reused a worker PID."""
    rows = _process_rows(["-p", str(pid), "-o", "pid=,state=,lstart="], deadline)
    fields = rows[0].split(maxsplit=2) if len(rows) == 1 else []
    _check(len(fields) == 3 and fields[0] == str(pid), "unverified worker start time")
    _confirm_later(fields[1], fields[2], started)


def _boot_seconds():
    try:
        return writer_barrier._boot_seconds()
    except (OSError, subprocess.SubprocessError) as exc:
        raise LifecycleError("unverified system boot time") from exc


def _later_git_child(pid, started, deadline, *, require_leader=False):
    """A later PID alone cannot exclude surviving members of Git's group."""
    writer_barrier._check_time(deadline)
    boot = _boot_seconds()
    _check(boot <= started[0] and started[1] < 1_000_000, "unverified Git start time")
    try:
        _absent(pid, group=True)
        occupied = False
    except (LifecycleError, PermissionError):
        occupied = True

    # Read PID and PGID together. A group without its leader, any other
    # member, or disagreement with the group probe keeps the hold.
    rows = _process_rows(["-A", "-o", "pid=,pgid=,state=,lstart="], deadline)
    seen = set()
    for row in rows:
        fields = row.split(maxsplit=3)
        _check(len(fields) == 4 and fields[0].isdecimal() and fields[1].isdecimal(),
               "incomplete Git process table")
        number, group = map(int, fields[:2])
        _check(number not in seen and number > 0 and group > 0, "ambiguous Git process table")
        seen.add(number)
        if number == pid:
            _check(occupied == (group == pid) and (occupied or not require_leader),
                   "conflicting Git group observations")
            _confirm_later(fields[2], fields[3], started[0])
        else:
            _check(group != pid, "Git process group still has members")
    _check({1, os.getpid(), pid} <= seen, "incomplete Git process table")
    writer_barrier._check_time(deadline)


def _reused_owner(kind, owner, deadline):
    """Return True when the observation only permits retention."""
    _check(kind == "worker" or deadline is not None, "writer still present")
    if deadline is not None:
        writer_barrier._check_time(deadline)
    boot = _boot_seconds()
    pid, (started, micros) = owner["pid"], owner["started"]
    _check(micros < 1_000_000, "unverified owner start time")
    if started >= boot:
        _check(kind == "worker" and deadline is not None, "writer still present")
        _later_process(pid, started, deadline)
        return True

    try:
        current = json.loads(writer_barrier._identity(pid))
    except LifecycleError as exc:
        if deadline is None or not isinstance(exc.__cause__, claude_attempt.ProcessInfoUnavailable):
            raise
        # ps reports whole seconds. A start in the boot second is ambiguous.
        _later_process(pid, boot, deadline)
        return True
    seconds, micros = current["started"]
    _check(boot < seconds and 0 <= micros < 1_000_000
           and seconds * 1_000_000 + micros <= time.time_ns() // 1000, "writer still present")
    if deadline is not None:
        writer_barrier._check_time(deadline)
    # Only the existing native worker proof can be used outside inventory.
    return kind == "git"


def _finished(writer, processes, *, project=None, inventory_deadline=None, require_leader=False,
              external_only=False, paired_worker=False):
    _check(writer.kind in ("worker", "git") and writer.resource_id is None,
           "unexpected writer outside ordinary delivery")
    _check(re.fullmatch("[0-9a-f]{32}", writer.session_id) and re.fullmatch("[0-9a-f]{32}", writer.group_id)
           and (writer.kind == "git" or not processes), "unconfirmed writer registration")
    for raw in [writer.owner, *(child["identity"] for child in processes)]:
        _check(isinstance(raw, str), "unconfirmed writer identity")
        identity = decode_evidence(raw.encode())
        birth = identity.get("started")
        _check(set(identity) == {"pid", "started"} and type(identity["pid"]) is int
               and 1 < identity["pid"] < 2**31 and isinstance(birth, list) and len(birth) == 2
               and all(type(n) is int and n >= 0 for n in birth) and birth[0] > 0,
               "unconfirmed writer identity")
    owner = json.loads(writer.owner)
    reused = False
    if owner["pid"] == os.getpid():
        _check(writer.owner == writer_barrier._identity(os.getpid()), "ambiguous current writer")
    else:
        try:
            _absent(owner["pid"])
        except (LifecycleError, PermissionError):
            # Keep the Git session owner check separate from its children.
            if sys.platform != "darwin" or project is None:
                raise
            if project.generation == 1:
                if not working_v2(project):
                    raise
            else:
                from ai_task.project_mode import ordinary_waves

                # Only external evidence. Never allow this observation to grant release.
                if not (external_only and inventory_deadline is not None
                        and (writer.kind == "worker" or (paired_worker and processes))
                        and ordinary_waves(project)):
                    raise
            if project.generation != 1 and writer.kind == "git":
                # The worker owner is also checked independently. Still require
                # every Git child and its entire process group below.
                started, micros = owner["started"]
                _check(micros < 1_000_000, "unverified owner start time")
                _later_process(owner["pid"], max(started, _boot_seconds()), inventory_deadline)
                reused = True
            else:
                reused = _reused_owner(writer.kind, owner, inventory_deadline)
    for child in processes:
        identity = json.loads(child["identity"])
        pid = identity["pid"]
        _check(type(child["pgid"]) is int and type(child["pid"]) is int
               and child["pgid"] == child["pid"] == pid, "unknown Git process")
        try:
            _absent(pid)
        except (LifecycleError, PermissionError):
            if inventory_deadline is None or sys.platform != "darwin" or project is None:
                raise
            if project.generation == 1:
                if not working_v2(project):
                    raise
            else:
                from ai_task.project_mode import ordinary_waves

                if not external_only or not ordinary_waves(project):
                    raise
            _later_git_child(pid, identity["started"], inventory_deadline, require_leader=require_leader)
            reused = True
        else:
            _absent(pid, group=True)
    return reused


def check_review_idle(attempt):
    _check(not attempt.get("worker_ownership_pending"), "late worker activity awaiting a confirmed stop")
    _check(not attempt.get("pending_acceptance") and all(
        session["status"] in ("finished", "interrupted") and session["finished_at"]
        for session in attempt.get("review_sessions", {}).values()
    ), "pending acceptance or unfinished review")


def check_idle_state(state, *, launch_holds=()):
    _check(not state["leases"] and not state["review_queue"], "other work pending")
    for attempt in state["runs"].values():
        check_review_idle(attempt)
        _check(attempt.get("status") in {"done", "stopped", "failed", "superseded", "dry_run",
                                         "backend_unusable"}, "unfinished work in wave")
        for key in ("pid", "sync_controller_pid", "native_resume_controller_pid"):
            if attempt.get(key) is not None:
                _absent(attempt[key])
        if attempt.get("in_session") and attempt.get("id") not in launch_holds:
            handoff = attempt["delivery_events"]["handoff:worker-done"]
            _check(handoff["action"] == "observed" and handoff["at"]
                   and handoff["at"] == attempt["worker_receipt_at"], "missing worker handoff")


def _retained_handles(output, directory, control, fd):
    """Only the witnessed file and read descriptors on the container itself."""
    pid = None
    count = 0
    pending = False
    if not output.endswith(b"\0\n"):
        return False
    expected = os.fsencode(directory / control)
    for record in output[:-2].split(b"\0\n"):
        if re.fullmatch(rb"p[1-9][0-9]*", record):
            if pending:
                return False
            pid = record[1:]
            pending = True
            continue
        fields = record.split(b"\0")
        if not pid or len(fields) != 4 or not re.fullmatch(rb"f[0-9]+", fields[0]) or fields[1] != b"ar":
            return False
        pending = False
        if pid == str(os.getpid()).encode() and fields[0] == f"f{fd}".encode():
            if fields[2:] != [b"tREG", b"n" + expected]:
                return False
            count += 1
        elif fields[2:] != [b"tDIR", b"n" + os.fsencode(directory)]:
            return False
    return count == 1 and not pending


def check_handles(directory, control, deadline, *, retained_inventory=False, generated=False, retained_history=False):
    """Require the probe to see our open control, and only that descriptor."""
    writer_barrier._check_time(deadline)
    aggregate = retained_inventory and retained_history
    with (directory / control).open("rb") as witness:
        # A full retained inventory or one registered workspace may need
        # more than 30 seconds. Neither can extend the caller's deadline.
        remaining = deadline - time.monotonic()
        writer_barrier._check_time(deadline)
        try:
            result = subprocess.run(
                ["/usr/sbin/lsof", "-nP", "-F0pfatn" if aggregate else "-F0pf", "+D", str(directory)],
                env={"PATH": "/usr/bin:/bin:/usr/sbin"}, stdin=subprocess.DEVNULL,
                capture_output=True, check=False,
                timeout=remaining if retained_inventory or generated else min(remaining, 10 if retained_history else 3),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise LifecycleError("open file inspection unavailable") from exc
        # macOS returns 1 for a partial match when other files have no handles.
        expected = f"p{os.getpid()}\0\nf{witness.fileno()}\0\n".encode()
        confirmed = (_retained_handles(result.stdout, directory, control, witness.fileno())
                     if aggregate else result.stdout == expected)
        _check(result.returncode in (0, 1) and not result.stderr and confirmed,
               "open file or incomplete handle inspection")
    writer_barrier._check_time(deadline)


class _Window:
    retained_history = False

    def __init__(self, store, candidate, lock, deadline):
        from ai_task.worker_retirement import check_candidate

        self.store = store
        self.lock = lock
        self.rid = candidate["resource_id"]
        self.token = uuid.uuid4().hex
        self.deadline = deadline
        self.run = check_candidate(store, candidate, deadline=deadline)
        self.rework = candidate.get("rework")
        self.accepted = candidate["accepted_revision"]
        self.root = store.project.root
        self.source = self.root / candidate["path"]
        self.admin, _ = linked_worktree_registration(self.root, self.source)
        with issuance.state_lock_v2(store.project, indexed=True):
            raw = runtime_state._snapshot(store)
            self.digest = raw.digest
            self.state = runtime_state.project_view(raw.state)
            _check(self.state["runs"][self.run["id"]] == self.run, "stale accepted attempt")
            self.run = {**self.run, "worktree_resource": raw.state["runs"][self.run["id"]]["worktree_resource"]}
            retained = {}
            if store.project.generation == 1 and any(runtime_state.stopped_launch(r) or runtime_state.returned_worker(r)
                                                     for r in self.state["runs"].values()):
                from ai_task.interrupted_launch import holds

                with store._transaction(write=False) as db:
                    retained = holds(db, store.project, raw.state)
            check_idle_state(self.state, launch_holds=retained)
        self.groups = writer_barrier._external_groups(store, deadline, None)
        for writer, children in self.groups:
            _finished(writer, children, project=store.project)
        tree_release._storage(self.root / ".git", deadline)
        self.revision = self.run["verify_checkout_receipt"]["checkout"]["revision"]
        tree_release._admin_evidence(self.admin, self.revision, deadline)
        self.registration = checkout_outputs.registration(store, self.run)

    def inspect(self, backup=None):
        deadline = self.deadline
        self.backup = backup
        self.external = None
        self.plan_id = None
        if backup is not None:
            _check(checkout_outputs.registration(self.store, self.run, external=True) == self.registration,
                   "checkout output registration changed")
            _check(self.rework and self.registration, "expected registered rework with accepted successor")
        if self.registration:
            self.external = checkout_outputs.check(self.source, self.registration, self.revision, deadline,
                                                   external=backup)
        info, _ = tree_archive._source(self.root, self.source, deadline)
        # A short shared pass cannot budget the extra proof scans admitted by
        # the extended archive. Exclude the standalone registration marker.
        self.large = bool(self.registration) or max(len(info["files"]), len(info["evidence"]) - 1) > tree_archive._SHORT_LIMIT
        tree_archive._objects(self.root, info["objects"], deadline)
        self.fingerprint = issuance._digest(info)
        start = time.monotonic()
        self.check_source()
        if self.registration:
            reserve = tree_release._removal_seconds(info, info["checkout_outputs"]) + 1
            now = time.monotonic()
            _check(deadline - now >= now - start + reserve, "insufficient time for repeat checkout inspection")

    def check_trial(self, target):
        check_handles(target, ".git/HEAD", self.deadline, generated=bool(self.registration),
                      retained_history=self.retained_history)

    def check_source(self):
        from ai_task.worker_retirement import _verified

        check_handles(self.source, ".git", self.deadline, generated=bool(self.registration),
                      retained_history=self.retained_history)
        check_handles(self.root / ".git", "HEAD", self.deadline, retained_history=self.retained_history)
        _verified(self.root, self.run)
        if self.rework:
            from ai_task.worker_retirement import _reviewed

            _reviewed(self.root, self.state, self.state["runs"][self.rework["successor"]], self.deadline)
        tree_archive.git(self.root, "merge-base", "--is-ancestor", self.accepted,
                         "HEAD", deadline=self.deadline)
        _check(tree_archive.fingerprint(self.root, self.source, deadline=self.deadline) == self.fingerprint,
               "worker changed during idle checks")
        if self.registration:
            _check(checkout_outputs.registration(self.store, self.run, external=self.backup is not None) == self.registration,
                   "checkout output registration changed")
            _check(checkout_outputs.check(self.source, self.registration, self.revision, self.deadline,
                                          external=self.backup) == self.external, "external restore changed")

    def exclusive(self):
        with worktree_maintenance_lock(self.root, held=self.lock, create=False):
            return _current.get() is self and time.monotonic() < self.deadline

    def continuity(self):
        return self.token

    def authorizes_release(self, rid):
        return self.rid == rid and (self.backup is None or self.plan_id is not None) and self.exclusive()

    def revoked(self, writer, processes):
        _finished(writer, processes, project=self.store.project)
        return (writer, processes) in self.groups

    def coordinator_absent(self, owner):
        return False

    def projection(self, store, owner, full):
        _check(store is self.store and self.run["id"] == owner and self.exclusive(), "different worker")
        if full:
            _check(runtime_state._snapshot(store).digest == self.digest, "accepted state changed")
        with store._transaction(write=False) as db:
            _check(state_index.verify(db, store.project) == self.digest, "accepted publication changed")
        return self.state


def products(root, source):
    window = _current.get()
    if window is not None and window.root == root and window.source == source:
        if window.external:
            return dict(window.registration, external_restore=window.external)
        return window.registration
    return None


def current(project, rid):
    window = _current.get()
    if window is not None:
        _check(window.store.project == project and window.authorizes_release(rid), "wrong wave window")
    return window


@contextmanager
def admitted(store, candidate, lock, deadline, *, backup=None, retained_history=False):
    _check(enabled(store.project) and _current.get() is None, "wave downtime not authorized")
    window = _Window(store, candidate, lock, deadline)
    window.retained_history = retained_history
    token = _current.set(window)
    try:
        window.inspect(backup)
        yield window
    finally:
        _current.reset(token)


def recover_worker(root, run_id, parent):
    """Export a verified, released checkout to a fresh directory outside the project."""
    import tempfile
    from pathlib import Path

    from ai_task.archive_retirement import recorded
    from ai_task.resource_journal import Journal
    from ai_task.resume_plan import _released_tree

    root, parent = Path(root).resolve(strict=True), Path(parent).resolve(strict=True)
    _check(not parent.is_relative_to(root), "choose a recovery location outside the project")
    deadline = time.monotonic() + 60
    with worktree_maintenance_lock(root, read_only=True, create=False):
        store = Journal(root, indexed=True, timeout=0)
        project = store.project
        _check(working_v2(project) and not project.profiled, "ordinary v2 recovery required")
        with issuance.state_lock_v2(project, indexed=True, read_only=True):
            raw = runtime_state._snapshot(store).state
            view = runtime_state.project_view(raw)
            run = view["runs"][run_id]
            rid = raw["runs"][run_id]["worktree_resource"]
            row = store.resource(rid)
            _check(row["status"] == "released" and row["producer"] == run_id and row["kind"] == "worktree",
                   "no confirmed worktree retirement")
            _check(rid not in recorded(store), "internal archive retired, check resume-plan for the commit and use independent copies")
        _released_tree(store, row, run, deadline=deadline, view=view)
        receipt = store.find_operation(rid, "preserve", 1)["cursor"]["archive"]
        info, objects = tree_archive._readback(root, receipt, deadline)
        target = Path(tempfile.mkdtemp(prefix="ai-task-recovery-", dir=parent)) / "checkout"
        tree_archive._write_copy(target, tree_archive._layout(info, objects), deadline)
        tree_archive._check_copy(target, info, objects, deadline)
        return target
