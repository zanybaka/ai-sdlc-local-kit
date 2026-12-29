"""One disposable Mac installation, one private v2 issuance and one VZ guest.

The trusted installer reserves a fresh, login-less UID and supplies the only
coordinator and an immutable runtime. The guest sees only its empty output
directory. Process inventories can veto this arrangement, never establish it.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from ai_task import issuance
from ai_task import writer_barrier as wb
from ai_task.issuance import _check
from ai_task.local_storage import (
    decode_evidence,
    linked_worktree_registration,
    read_local_regular_file,
)
from ai_task.project_mode import LifecycleError, Project, _identity, _private, present
from ai_task.resource_journal import Journal, canonical_json

_CONFIG = (
    rb"\[core\]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n"
    rb"\tlogallrefupdates = true\n(?:\tignorecase = true\n)?(?:\tprecomposeunicode = true\n)?"
    rb"\[user\]\n\tname = [a-zA-Z0-9 ._-]+\n\temail = [a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+\n"
)


def _without_acl(path: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    get = libc.acl_get_link_np
    get.restype = ctypes.c_void_p
    ctypes.set_errno(0)
    acl = get(os.fsencode(path), 0x100)  # Darwin ACL_TYPE_EXTENDED
    if acl:
        libc.acl_free(ctypes.c_void_p(acl))
        raise LifecycleError("isolation ACL present")
    _check(ctypes.get_errno() == errno.ENOENT, "cannot verify isolation ACL")
    path.lstat()


class ProcessMismatch(LifecycleError):
    """Report only counts from the failed observation. Never re-query for evidence."""

    def __init__(self, selector: int, size: int, pids, expected: set[int]):
        super().__init__("unaccounted coordinator processes")
        width = ctypes.sizeof(ctypes.c_int)
        self.summary = {"inventory": "effective" if selector == 4 else "real", "expected": len(expected)}
        if size <= 0 or size % width or size >= ctypes.sizeof(pids):
            self.summary["incomplete"] = True
        else:
            observed = set(pids[:size // width])
            self.summary.update(extra=len(observed - expected), missing=len(expected - observed),
                                duplicates=size // width - len(observed))


def _sole_coordinator(base: Path, *, deadline: float | None = None, prepared: int | None = None) -> None:
    import grp
    import pwd

    uid = os.getuid()
    _check(500_000 <= uid <= 999_999 and uid == os.geteuid() == os.getgid() == os.getegid(),
           "dedicated coordinator required")
    try:
        user = pwd.getpwuid(uid)
    except KeyError as exc:
        raise LifecycleError("missing coordinator account") from exc
    _check(user.pw_name == "aitask" + base.name.removeprefix("aitask-")
           and user.pw_uid == user.pw_gid == uid and user.pw_dir == str(base / "home")
           and user.pw_shell == "/usr/bin/false", "unexpected coordinator account")
    try:
        grp.getgrgid(uid)
    except KeyError:
        pass
    else:
        raise LifecycleError("coordinator GID already assigned")
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    until = min(deadline, time.monotonic() + 20) if deadline is not None else None

    expected = {os.getpid()}
    if prepared is not None:
        _check(prepared > 0 and prepared != os.getpid() and deadline is None, "invalid ref transaction")
        expected.add(prepared)

    while True:
        for selector in (4, 5):  # PROC_UID_ONLY, PROC_RUID_ONLY
            pids = (ctypes.c_int * 8)()
            size = lib.proc_listpids(selector, uid, pids, ctypes.sizeof(pids))
            if size != len(expected) * ctypes.sizeof(ctypes.c_int) or set(pids[:len(expected)]) != expected:
                break
        else:
            break
        remaining = until - time.monotonic() if until is not None else 0
        if not remaining > 0:
            raise ProcessMismatch(selector, size, pids, expected)
        time.sleep(min(0.1, remaining))
    if until is not None:
        wb._check_time(until)


def _installation(project: Project, *, deadline: float | None = None) -> tuple:
    root = project.root
    _check(sys.platform == "darwin" and project.mode == "v2" and project.worktrees
           and project.common == root / ".git" and project.epoch == project.generation == 1,
           "unsupported isolation profile")
    return _trusted_root(root, deadline=deadline)


def _trusted_entries(parents: tuple[Path, ...], files: tuple[Path, ...], device: int) -> None:
    for path in (*parents, *files):
        info = path.lstat()
        valid = stat.S_ISREG(info.st_mode) and info.st_nlink == 1 if path in files else stat.S_ISDIR(info.st_mode)
        _check(valid and info.st_uid == info.st_gid == 0 and not info.st_mode & 0o6022
               and info.st_dev == device, "untrusted runtime")
        _without_acl(path)


def _trusted_observer(runtime: Path, device: int) -> None:
    # The isolated acceptance harness supplies the issuance observer.
    # The kit omits it. Keep the trust checks mandatory for that profile.
    observer = runtime / "tests/mac_observer"
    _trusted_entries((observer.parent, observer), (observer / "sitecustomize.py",), device)
    # The import search must also exclude stale bytecode and binary extensions.
    with os.scandir(observer) as entries:
        _check(all(entry.name == "sitecustomize.py" for entry in entries), "ambiguous issue observer")


def _runtime(root: Path) -> Path:
    from ai_task.profile_volume import native_path

    base = root.parents[2] if native_path(root) else root.parent.parent
    return base / "runtime"


def _trusted_root(root: Path, *, deadline: float | None = None, prepared: int | None = None) -> tuple:
    from ai_task import profile_scope

    if (owner := profile_scope._current.get()) is not None:
        from ai_task.profile_volume import verify

        return verify(root, owner, deadline=deadline)
    _check(sys.platform == "darwin" and re.fullmatch(r"/private/var/aitask-[a-f0-9]{16}/private/project", str(root)) is not None,
           "unsupported isolation profile")
    private, base = root.parent, root.parent.parent
    _sole_coordinator(base, deadline=deadline, prepared=prepared)
    runtime = base / "runtime"
    interpreter = runtime / "python/bin/python3"
    binary = interpreter.resolve(strict=True)
    _check(binary.parent == interpreter.parent and Path(sys.executable) in (interpreter, binary)
           and (not interpreter.is_symlink() or interpreter.readlink() == Path(binary.name))
           and Path(__file__) == runtime / "scripts/ai_task/mac_isolation.py",
           "coordinator outside trusted runtime")
    info = base.lstat()
    _check(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o750
           and info.st_uid == 0 and info.st_gid == os.getgid(), "unsafe installation permissions")
    _without_acl(base)
    _check(_private(private, directory=True).st_gid == os.getgid(), "unsafe coordinator group")
    _without_acl(private)
    home = base / "home"
    info = home.lstat()
    _check(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
           and info.st_uid == info.st_gid and info.st_uid in (0, os.getuid()), "unsafe coordinator home")
    _without_acl(home)
    device = base.parent.stat().st_dev
    for path in (base, private, home, root):
        with os.scandir(path.parent) as entries:
            for index, entry in enumerate(entries):
                _check(index < 4096, "profile parent exceeds inspection bound")
                if entry.name == path.name:
                    break
            else:
                raise LifecycleError("aliased profile")
        _check(path.lstat().st_dev == device, "aliased profile")
    from ai_task import mac_coordinator

    files = (runtime / "bin/git", runtime / "bin/ai-task", runtime / "scripts/ai-task.py", Path(__file__),
             runtime / "vz-runner", runtime / "kernel", runtime / "initrd", binary)
    parents = (runtime, runtime / "bin", runtime / "scripts", runtime / "scripts/ai_task",
               runtime / "python", interpreter.parent)
    _trusted_entries(parents, files, device)
    if mac_coordinator.active():
        _trusted_observer(runtime, device)
    return (home.lstat().st_ino, *(_identity(p) for p in (base, runtime, private, root, root / ".git")))


def _fresh(store: Journal, deadline: float) -> None:
    with store._transaction(write=False, deadline=deadline) as db:
        state = wb._status(db)
        _check(state["phase"] == "open" and state["revision"] == 0 and all(
            # The fresh-project check uses a fixed tuple of SQLite tables.
            # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None
            for table in ("plans", "resources", "operations", "writer_sessions", "writer_processes")
        ), "requires a fresh project without prior writers")
    root = store.project.root
    common = root / ".git"
    device = root.parent.stat().st_dev
    pending = [root]
    while pending:
        wb._check_time(deadline)
        path = pending.pop()
        info = path.lstat()
        _check(info.st_uid == os.getuid() and info.st_dev == device, "foreign project entry")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())
        else:
            _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "aliased project entry")
    _check(re.fullmatch(_CONFIG, read_local_regular_file(common / "config", 4096)) is not None
           and not any(present(common / name) for name in (
               "objects/info/alternates", "objects/info/http-alternates", "worktrees", "config.worktree",
           )) and all(p.name.endswith(".sample") for p in (common / "hooks").iterdir()),
           "requires a clean local Git configuration")


@contextmanager
def _child(
    runtime: Path, args: list, deadline: float, *, probe: str | None = None,
) -> Iterator[tuple[subprocess.Popen, str]]:
    wb._check_time(deadline)
    home = str(runtime.parent / "private/attempt")
    env = {"HOME": home, "TMPDIR": home, "PATH": f"{runtime}/bin:{runtime}/python/bin:/usr/bin:/bin",
           "GIT_EXEC_PATH": str(runtime / "bin"),
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           "PYTHONNOUSERSITE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    if probe is not None:
        _check(args[0] == runtime / "bin/ai-task", "unexpected observer target")
        env.update(PYTHONPATH=str(runtime / "tests/mac_observer"), AI_TASK_OBSERVE_ISSUE=probe)
    with subprocess.Popen(
        args, cwd=runtime, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if probe is not None or args[0] == runtime / "vz-runner" else subprocess.DEVNULL,
        close_fds=True, start_new_session=True,
    ) as child:
        try:
            yield child, wb._identity(child.pid)
        finally:
            if child.poll() is None:
                child.kill()  # Only this unreaped direct child.
                child.wait(timeout=5)


_REFUSALS = {
    f"vz-runner refused at {stage}".encode(): f"vz-runner refused at {stage}" for stage in (
        "canonical path", "file type", "output directory identity", "slot contents", "output type",
        "output open", "hash init", "hash read", "output read", "output changed", "launch deadline",
        "read-only image", "result disk", "configuration", "guest launch", "running shares", "guest shutdown",
        "share identity", "share detach", "serial write close", "serial read close", "guest result",
        "session close", "receipt", "guest error", "arguments", "slot name", "virtualization",
        "timeout", "forced stop",
    )
}


def _join(child: subprocess.Popen, deadline: float, *, probe: str | None = None) -> bytes:
    wb._check_time(deadline)
    stdout, stderr = child.communicate(timeout=deadline - time.monotonic())
    wb._check_time(deadline)
    if child.returncode and child.args[0].name == "vz-runner" and stderr:
        for line in stderr.split(b"\n"):
            if line in _REFUSALS:
                raise LifecycleError(_REFUSALS[line])
    _check(child.returncode == 0, f"isolated {child.args[0].name} exited with code {child.returncode}")
    if probe is not None:
        _check(stderr == f"OBSERVED {probe} {child.pid} {os.getpid()} 0\n".encode(), "missing issue observation")
    return stdout


def _issuance(store: Journal, result: dict) -> tuple[Path, bytes]:
    project = store.project
    transition = store.operation(result["transition_id"])
    observed = issuance.validate_run_transition(store, issuance.read_state_v2(project), transition, anchor=True)
    _check(transition["phase"] == "confirmed" and canonical_json(result) == canonical_json(observed),
           "unconfirmed CLI issuance")
    rid = result["worktree_resource"]
    row = store.resource(rid)
    op = store.find_operation(rid, "issue", 1)
    _check(op is not None and op["phase"] == "confirmed", "unconfirmed checkout")
    tree = project.root / row["path"]
    _check(tree.resolve(strict=True) == tree and tree.parent == project.root / ".ai-task/worktrees",
           "aliased checkout")
    admin, pointers = linked_worktree_registration(project.root, tree)
    identity = row["identity"]
    _check(_identity(tree) == identity["directory"] and _identity(admin) == identity["registration"]
           and hashlib.sha256(b"\0".join(pointers.values())).hexdigest() == identity["pointers"],
           "checkout registration changed")
    issuance._verify_receipt(store, row, op, identity)
    return tree, canonical_json([row, op, transition])


def _git_group(store: Journal, owner: str, deadline: float) -> tuple:
    groups = wb._external_groups(store, deadline, None)
    _check(len(groups) == 1, "unexpected Git writers")
    writer, children = groups[0]
    _check(writer.kind == "git" and writer.owner == owner and writer.resource_id is None
           and len(children) == 2 and len({c["pid"] for c in children}) == 2, "foreign Git session")
    for child in children:
        identity = decode_evidence((child["identity"] or "").encode())
        _check(child["pgid"] == child["pid"] == identity["pid"] and identity["started"],
               "unverified Git child")
    return groups[0]


@dataclass
class _Lease:
    store: Journal
    installation: tuple
    result: dict
    evidence: bytes
    output: list
    held: dict
    groups: dict
    deadline: float
    thread: int = field(default_factory=threading.get_ident)
    consumed: bool = False
    acknowledged: set = field(default_factory=set)

    def revoked(self, writer: wb.Writer, processes: tuple[dict, ...]) -> bool:
        if writer in self.acknowledged or self.groups.get(writer) != processes:
            return False
        self.acknowledged.add(writer)
        return True

    def coordinator_absent(self, owner: str) -> bool:
        return False

    def exclusive(self) -> bool:
        wb._check_time(self.deadline)
        if (_current.get() is not self or self.thread != threading.get_ident()
                or self.held["owner"] != wb._identity(os.getpid()) or not self.consumed
                or self.acknowledged != self.groups.keys() or _installation(self.store.project) != self.installation):
            return False
        tree, evidence = _issuance(self.store, self.result)
        with self.store._transaction(write=False, deadline=self.deadline) as db:
            if db.execute("SELECT COUNT(*) FROM writer_sessions").fetchone()[0] != len(self.groups):
                return False
            for writer, expected in self.groups.items():
                rows = db.execute("SELECT * FROM writer_processes WHERE session_id=?", (writer.session_id,))
                if wb._session(db, writer)["phase"] != "unknown" or tuple(map(dict, rows)) != expected:
                    return False
        return evidence == self.evidence and _identity(tree / "out") == self.output


_current: ContextVar[_Lease | None] = ContextVar("mac_isolation", default=None)


@contextmanager
def _access(project: Project, barrier: dict, deadline: float) -> Iterator[_Lease]:
    lease = _current.get()
    if (lease is None or lease.consumed or lease.store.project != project or lease.deadline != deadline
            or canonical_json(barrier) != canonical_json(lease.held)):
        raise LifecycleError("exclusive writer isolation unavailable")
    lease.consumed = True
    yield lease


def _launch(project: Project, task: str, run_id: str, deadline: float) -> _Lease:
    wb._check_time(deadline)
    from ai_task.profile_volume import native_path

    # This local path reaps its own Git and VZ children. A distinct owner
    # requires independently supervised writers before the first reservation.
    _check(not native_path(project.root), "independent profile writer unavailable")
    installation = _installation(project)
    from ai_task import mac_coordinator

    scope = mac_coordinator.require(project.root) if mac_coordinator.active() else None
    _check(scope is None or not scope.outputs_only, "built-in publication session cannot issue a worker")
    store = Journal(project.root)
    _check(store.project == project, "stale isolation binding")
    _fresh(store, deadline)
    # A concurrent caller can also observe an empty journal. Reserve this
    # installation exactly once, including across a crash before CLI startup.
    runtime = _runtime(project.root)
    attempt = project.root.parent / "attempt"
    attempt.mkdir(mode=0o700)
    command = [runtime / "bin/ai-task", "--repo", project.root, "run", task, "--issue-only", "--run-id", run_id]
    # The parent selects observation inside an existing, verified scope.
    # No child output or environment value can create that scope.
    observation = {"probe": secrets.token_hex(16)} if scope is not None else {}
    if project.profiled:
        # A CLI child has no authority to open the protected journal. Only
        # the active coordinator may issue the owner's exact run request.
        from ai_task.profile_commands import issue

        owner = wb._identity(os.getpid())
        result = issue(project, task, run_id)
    else:
        with _child(runtime, command, deadline, **observation) as (cli, owner):
            result = decode_evidence(_join(cli, deadline, **observation))
        if scope is not None:
            _check(mac_coordinator.require(project.root) is scope, "issue observer scope changed")
            scope.child_model_calls = 0
    _check(result["id"] == run_id and result["task_id"] == task and result["status"] == "prepared"
           and result["revision"] == 1, "foreign CLI response")
    _check(_installation(project) == installation, "isolation changed during issuance")
    with wb._maintenance(project):
        tree, evidence = _issuance(store, result)
        git, processes = _git_group(store, owner, deadline)
        rid = result["worktree_resource"]
        with wb.writer_session(store, rid, "worker") as worker:
            # A crash during spawn may leave a writable guest without an observed PID.
            draining = wb._request(store, rid, worker.owner, deadline)
            _check(draining["phase"] == "draining" and draining["revision"] == 1
                   and draining["owner"] == worker.owner and draining["active"] == 2, "lost VM barrier")
            out = tree / "out"
            out.mkdir(mode=0o700)
            output = _identity(out)
            nonce = secrets.token_hex(16)
            args = [runtime / "vz-runner", runtime / "kernel", runtime / "initrd", out, nonce]
            with _child(runtime, args, deadline) as (runner, identity):
                child = {"session_id": worker.session_id, "pid": runner.pid, "pgid": os.getpgid(runner.pid), "identity": identity}
                with wb._transition(store, coordination=True, deadline=deadline) as db:
                    wb._check_barrier(db, draining)
                    _check(wb._session(db, worker)["phase"] == "open" and child["pgid"] == runner.pid,
                           "unverified VM runner")
                    db.execute("INSERT INTO writer_processes VALUES(:session_id,:pid,:pgid,:identity)", child)
                _check(runner.poll() is None, "lost VM runner")
                _check(_join(runner, deadline) == f"STOPPED {nonce}\n".encode(), "missing VM revocation")
            _check(_installation(project, deadline=deadline) == installation, "isolation changed after VM exit")
    held = dict(draining, phase="held", revision=2, reason="writer revocation unconfirmed")
    return _Lease(store, installation, result, evidence, output, held,
                  {git: processes, worker: (child,)}, deadline)


@contextmanager
def run_isolated(project: Project, task: str, run_id: str, *, deadline: float) -> Iterator[tuple[dict, wb.Preservation]]:
    """Issue once. Only a live coordinator with the runner's private reply can seal."""
    try:
        lease = _launch(project, task, run_id, deadline)
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        raise LifecycleError("isolated launch failed, retain project data") from exc
    token = _current.set(lease)
    try:
        with wb.seal_for_preservation(lease.store, lease.result["worktree_resource"], deadline=deadline) as grant:
            yield dict(lease.result), grant
    finally:
        _current.reset(token)


def _completion_scope(root: Path):
    from ai_task.mac_coordinator import require

    return require(root)


def finish_isolated(project: Project, task: str, run_id: str, *, deadline: float) -> dict:
    """Hand off one completed guest to a continuously isolated coordinator.

    The Git and worker sessions stay unknown until a subsequent release verifies
    this exact evidence. Reopening admits review and publication only. Neither
    the database nor the return value contains a transferable stop certificate.
    """
    scope = _completion_scope(project.root)
    committed = False
    try:
        scope.check(project.root)
        lease = _launch(project, task, run_id, deadline)
        store = lease.store
        rid = lease.result["worktree_resource"]
        _check(store.project == project and lease.result["id"] == run_id and lease.result["task_id"] == task
               and lease.held["resource_id"] == rid and lease.held["owner"] == wb._identity(os.getpid()),
               "foreign isolated launch")
        with wb._maintenance(project):
            # _launch leaves the actual stop request in draining. Only the
            # original owner may move that exact request to the held state.
            draining = dict(lease.held, phase="draining", reason=None, revision=1)
            held = wb._change(store, draining, "held", "writer revocation unconfirmed", deadline)
            groups = wb._external_groups(store, deadline, None)
            token = _current.set(lease)
            try:
                with _access(project, held, deadline) as proof:
                    for writer, observations in groups:
                        _check(proof.revoked(writer, observations), "unconfirmed isolated writer")
                    _check(proof.exclusive(), "isolated completion evidence changed")
            finally:
                _current.reset(token)
            scope.check(project.root)
            with wb._transition(store, coordination=True, deadline=deadline) as db:
                _check(wb._check_barrier(db, held)["producer"] == run_id, "isolated run changed")
                _check(db.execute("SELECT COUNT(*) FROM writer_sessions").fetchone()[0] == len(lease.groups),
                       "isolated session set changed")
                for writer, observations in lease.groups.items():
                    children = db.execute("SELECT * FROM writer_processes WHERE session_id=?", (writer.session_id,))
                    _check(wb._session(db, writer)["phase"] == "unknown"
                           and tuple(map(dict, children)) == observations, "isolated session changed")
                db.execute("""UPDATE writer_barrier SET phase='open', revision=revision+1, reason=NULL,
                              owner=NULL, resource_id=NULL, resource_revision=NULL WHERE id=1""")
                scope.remember(project, rid, lease.groups, run_id)
        scope.check(project.root)
        committed = True
        return dict(lease.result)
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        raise LifecycleError("isolated completion failed, retain project data") from exc
    finally:
        if not committed:
            scope.invalidate()
