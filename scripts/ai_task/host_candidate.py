"""Read one ordinary v2 worktree result. No writer acknowledgement or release authority."""

from __future__ import annotations

import os
import re
import stat
import subprocess
import time
from pathlib import Path

from ai_task import (
    issuance,
    mac_coordinator,
    run_acceptance,
    state_index,
    tree_archive,
    tree_release,
    worktree_lock,
)
from ai_task.issuance import _check, _digest, _hash
from ai_task.local_storage import (
    linked_worktree_registration,
    read_local_regular_file,
    require_local_git,
    require_local_metadata,
)
from ai_task.maintenance_budget import charge_git, charge_metadata, maintenance_budget
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    _identity,
    _private,
    linked_admins,
    present,
    working_v2,
)
from ai_task.resource_journal import Journal, canonical_json
from ai_task.runs import bounded_worktree_operations
from ai_task.tree_archive import git


def _version(path: Path, *, parent: bool = False) -> tuple | None:
    charge_metadata(0)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if parent:
        # New ignored results and our own state publication can change a
        # parent directory's timestamps. Only bind the directory itself.
        _check(stat.S_ISDIR(info.st_mode), "redirected candidate directory")
        return info.st_dev, info.st_ino, info.st_mode
    _check(stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
           "unsupported candidate input")
    return tuple(tree_archive._identity(info))


def _watch(stamps: dict, path: Path) -> None:
    for parent in path.parents:
        if parent in stamps:
            break
        stamps[parent] = _version(parent, parent=True)
    version = _version(path)
    if path in stamps:
        previous = stamps[path]
        _check(previous == version or (version and previous == version[:3]), "candidate input changed")
    stamps[path] = version


def check_versions(versions: dict) -> None:
    """Recheck this call's opaque snapshot under state lock. No Git, file reads or locking."""
    try:
        _check(type(versions) is dict and versions.keys() == {"deadline", "entries"}
               and type(versions["entries"]) is tuple and 0 < len(versions["entries"]) <= 4096,
               "missing candidate versions")
        with maintenance_budget(deadline=versions["deadline"], max_metadata_reads=4096, max_git_calls=0) as meter:
            for path, version in versions["entries"]:
                _check(_version(path, parent=version is not None and len(version) == 3) == version,
                       "candidate version changed, inspect again")
            meter.check()
    except (AttributeError, OSError, TypeError, ValueError) as exc:
        raise LifecycleError("candidate versions unavailable, retain worktree") from exc


def _primary(common: Path, ref: str) -> str:
    primary = read_local_regular_file(common / "HEAD", 16384)
    match = re.fullmatch(rb"ref: (refs/heads/[^\0\r\n ]+)\n", primary)
    _check(match and match[1] != ref.encode(), "expected a distinct primary branch")
    return tree_archive._relative(match[1].decode()).as_posix()


def _inputs(store: Journal, run: dict, row: dict, op: dict) -> dict:
    """Record both existing and absent inputs before verifying the candidate."""
    project = store.project
    common = project.common
    app = project.root / ".ai-task"
    path = project.root / row["path"]
    stamps = {}
    for file in (
        project.guard, project.directory / "current.json", app / "state.lock",
        app / "cleanup/worktree-maintenance.lock", app / "config.toml",
        app / "policies" / (row["policy"]["policy"] + ".toml"),
        project.directory / op["operation_id"] / "exit.json", path / ".git",
        common, common / "worktrees", common / "HEAD", common / "config", common / "packed-refs",
        common / "refs/replace", common / "objects/info/alternates", common / "info/grafts",
        common / "shallow", common / "logs/HEAD",
    ):
        _watch(stamps, file)
    for kind in ("packet", "log", "worktree"):
        issue = store.find_operation(run[kind + "_resource"], "issue", 1)
        _watch(stamps, project.directory / f"issued-{issue['operation_id']}.json")
        if kind != "worktree":
            _watch(stamps, project.root / run[kind])
    admin, _ = linked_worktree_registration(project.root, path)
    for registration in linked_admins(common):
        for name in ("HEAD", "commondir", "gitdir", "locked"):
            _watch(stamps, registration / name)
    for folder in (common, admin):
        for name in ("index", "logs/HEAD", *tree_archive._UNSUPPORTED):
            _watch(stamps, folder / name)
        for name in ("index.lock", "HEAD.lock", "config.lock", "packed-refs.lock", "shallow.lock"):
            _watch(stamps, folder / name)
            _check(stamps[folder / name] is None, "Git lock active")
    for name in (_primary(common, row["ref"]), row["ref"]):
        _watch(stamps, common / name)
        _watch(stamps, common / "logs" / name)
        lock = common / (name + ".lock")
        _watch(stamps, lock)
        _check(stamps[lock] is None, "Git branch lock active")
    return stamps


def _issued(store: Journal, run_id: str, retry: bool) -> tuple[dict, dict, dict]:
    """Take state after maintenance, never hold state across a Git command."""
    project = store.project
    with issuance.state_lock_v2(project):
        state = issuance.read_state_v2(project)
        issuance.check_state_anchor(store, state, retry_acceptance=run_id if retry else None)
        run = run_acceptance._reviewed(store, state, run_id)
        rid = run["worktree_resource"]
        _check(rid and run["worktree_path"] == f".ai-task/worktrees/{run_id}", "expected an issued worktree")
        row = store.resource(rid)
        op = store.find_operation(rid, "issue", 1)
        _check(row["kind"] == "worktree" and row["status"] == "live" and row["producer"] == run_id
               and op and op["phase"] == "confirmed", "missing live worktree issuance")
        issuance._verify_receipt(store, row, op, row["identity"])
        policy = issuance.read_issue_config(project.root).get("default_policy", "default")
        _check(policy == row["policy"]["policy"] and re.fullmatch("[a-zA-Z0-9_-]+", policy),
               "active policy changed since issuance")
        raw = issuance._input(project.root / ".ai-task/policies" / f"{policy}.toml",
                              issuance.VERIFY_POLICY_RECEIPT_LIMIT)
        _check(_hash(raw) == row["policy"]["policy_hash"], "active policy changed since issuance")
        transition = store.operation(run["transition_id"])
        with store._transaction(write=False) as db:
            plan = db.execute("SELECT * FROM plans WHERE run=? AND attempt='1'", (run_id,)).fetchone()
            _check(plan and plan["dry_run"] == 0 and dict(plan, dry_run=False) == row["policy"]["plan"],
                   "plan differs from original issuance")
            prior = db.execute("SELECT * FROM acceptances WHERE run=?", (run_id,)).fetchone()
            _check(not prior or (prior["issuance"] == run["transition_id"] and prior["epoch"] == project.epoch),
                   "acceptance belongs to another issuance")
            # A matching intent may have published state just before a crash.
            # Its state index still belongs to the last confirmed publication.
            pending = prior and prior["phase"] == "intent"
            if not pending:
                state_index.verify(db, project)
            state_index.check_record(db, project, transition, dict(prior) if prior and not pending else None)
        return run, row, op


def _registration(store: Journal, row: dict, op: dict, commit: str, integrated: bool, deadline: float) -> str:
    root = store.project.root
    common = root / ".git"
    path, ref, base = root / row["path"], row["ref"], row["policy"]["base"]
    admin, pointers = linked_worktree_registration(root, path)
    marker = store.project.directory / op["operation_id"] / "exit.json"
    raw = read_local_regular_file(marker, 16384, expected=_private(marker))
    _check(path.resolve() == path and pointers[admin / "HEAD"] == f"ref: {ref}\n".encode()
           and op["preconditions"] == {"absent": True, "oid": base, "ref": ref, "parent": _identity(path.parent)}
           and row["identity"] == {"directory": _identity(path), "registration": _identity(admin),
                                   "oid": base, "ref": ref, "pointers": _hash(b"\0".join(pointers.values())),
                                   "exit": _hash(raw)}, "checkout or registration replaced")
    tree_release._locks(common, admin, ref, None)
    for folder in (common, admin):
        _check(not any(present(folder / name) for name in tree_archive._UNSUPPORTED),
               "unfinished or unsupported Git operation")
    _check(not present(common / "info/grafts") and not present(common / "shallow"),
           "unsupported Git ancestry")
    branch = _primary(common, ref)
    expected = commit if integrated else base
    refs = git(root, "for-each-ref", "--count=3", "--format=%(refname) %(objectname) %(symref)",
               ref, branch, "refs/replace", deadline=deadline)
    _check(sorted(refs.splitlines()) == sorted([f"{ref} {commit} ".encode(), f"{branch} {expected} ".encode()]),
           "unexpected Git refs or replacement")
    # The issuance helper uses its own deadline-aware Git calls. Reserve the
    # upper bound here, one symbolic-ref per checkout plus worktree list.
    for _ in range(2 * (2 + len(linked_admins(common)))):
        charge_git()
    issuance._check_registrations(root, ref, issued=(path, admin, commit))
    issuance._check_registrations(root, branch, issued=(root, common, expected))
    history = read_local_regular_file(common / "logs" / ref, 1024 * 1024)
    log = history.splitlines()
    step = f"{base} {commit} ".encode()
    _check(len(log) == 2 and log[0].startswith(f"{'0'*40} {base} ".encode())
           and log[0].endswith(b"\tai-task:issue:" + op["operation_id"].encode())
           and log[1].startswith(step), "branch differs from original issuance")
    if integrated:
        for name in ("HEAD", branch):
            latest = read_local_regular_file(common / "logs" / name, 4 * 1024**2).splitlines()[-1]
            _check(latest.startswith(step) and b"\tmerge " in latest and latest.endswith(b": Fast-forward"),
                   "expected a fast-forward from the issued base")
    return _digest({"primary": branch, "history": _hash(history)})


def _tracked(path: Path, head: str, deadline: float, versions: dict) -> None:
    """Compare raw tracked bytes and index. No status, diff, filters or ignore traversal."""
    inventory = tree_archive._inventory(path, deadline)
    _check(inventory["head"] == head, "checkout HEAD changed")
    contents = tree_archive._objects(path, inventory["objects"], deadline)
    entries = git(path, "ls-tree", "-r", "-z", head, deadline=deadline).split(b"\0")
    _check(not entries.pop() and len(entries) <= tree_archive._SHORT_LIMIT, "unsupported tracked tree")
    expected = bytearray()
    remaining = WORKTREE_PASS_BYTES
    for entry in entries:
        tree_archive._timeout(deadline)
        fields, raw = entry.split(b"\t", 1)
        mode, kind, oid = fields.decode().split()
        _check(kind == "blob" and mode in ("100644", "100755"), "unsupported tracked entry")
        expected.extend(f"H {mode} {oid} 0\t".encode() + raw + b"\0")
        relative = tree_archive._relative(os.fsdecode(raw))
        file = path / relative
        _check(relative.parts[0].casefold() != ".ai-task" and file.resolve() == file,
               "protected or aliased tracked entry")
        _watch(versions, file)
        info = require_local_metadata(file)
        _check(info.st_nlink == 1 and bool(info.st_mode & stat.S_IXUSR) == (mode == "100755")
               and read_local_regular_file(file, remaining, expected=info) == contents[oid],
               "tracked contents differ from commit")
        remaining -= info.st_size
    _check(_hash(expected) == inventory["stage"], "index differs from commit")


def _git_inputs(root: Path, path: Path, deadline: float) -> None:
    issuance._git_environment()
    _check(all(os.environ.get(key, os.devnull) == os.devnull for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"))
           and not any(key.startswith("GIT_TRACE") or key in ("GIT_EXTERNAL_DIFF", "GIT_EXEC_PATH")
                       for key in os.environ), "unsupported Git overrides")
    require_local_git(root, checkout=path, deadline=deadline)
    common = root / ".git"
    tree_release._storage(common, deadline)
    issuance._input(common / "config", 1024 * 1024)
    if present(common / "packed-refs"):
        issuance._input(common / "packed-refs", 4 * 1024 * 1024)
    names = git(root, "config", "--local", "--no-includes", "--list", "--name-only", "-z", deadline=deadline)
    _check(not any(name.startswith((b"include.", b"includeif.")) for name in names.lower().split(b"\0")),
           "external project Git configuration")
    tree_archive.reject_unsafe_git(root, deadline=deadline)


def observe(store: Journal, run_id: str, commit: str, *, deadline: float, integrated: bool,
            retry: bool = False, versions: dict | None = None) -> dict:
    """Caller owns maintenance. Only a single nonempty SHA-1 commit and exact FF are supported.

    The observation excludes untracked files. It cannot certify quiescence, even
    when both reads agree. Keep the worktree and all unresolved writer records.
    Pass an empty versions dict for check_versions before each publication.
    The caller checks mutable state and journal transitions independently.
    """
    project = store.project
    root = project.root
    owner = worktree_lock._current.get()
    _check(versions is None or (type(versions) is dict and not versions), "expected empty candidate versions")
    _check(owner and working_v2(project) and project.worktrees and project.common == root / ".git"
           and not mac_coordinator.active(), "ordinary v2 worktree under maintenance lock required")
    _check(type(run_id) is str and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", run_id)
           and type(commit) is str and tree_archive._valid_oid(commit) and type(integrated) is type(retry) is bool,
           "expected run and full commit ID")
    try:
        with (
            worktree_lock.worktree_maintenance_lock(root, read_only=True, held=owner.lease),
            maintenance_budget(deadline=deadline) as meter,
            bounded_worktree_operations(meter.deadline - time.monotonic(), 4096),
        ):
            meter.check()
            deadline = meter.deadline
            run, row, op = _issued(store, run_id, retry)
            base = row["policy"]["base"]
            _check(commit != base, "no change from issued base")
            path = root / row["path"]
            stamps = _inputs(store, run, row, op)
            _git_inputs(root, path, deadline)
            branch = _registration(store, row, op, commit, integrated, deadline)
            objects = tree_archive._objects(root, {base: "commit", commit: "commit"}, deadline)
            headers = objects[commit].partition(b"\n\n")[0].split(b"\n")
            _check(re.fullmatch(rb"tree [0-9a-f]{40}", headers[0])
                   and headers[0] != objects[base].split(b"\n", 1)[0]
                   and [h for h in headers if h.startswith(b"parent ")] == [f"parent {base}".encode()],
                   "expected one direct nonempty commit from issued base")
            _tracked(root, commit if integrated else base, deadline, stamps)
            _tracked(path, commit, deadline, stamps)
            _check(_registration(store, row, op, commit, integrated, deadline) == branch
                   and canonical_json(_issued(store, run_id, retry)) == canonical_json((run, row, op)),
                   "issuance or registration changed while inspecting")
            candidate = _digest({"project": project.binding, "branch": branch, "run": run,
                                 "issue": op, "commit": commit, "raw": _hash(objects[commit])})
            result = {"run_id": run_id, "task_id": run["task_id"], "commit": commit, "candidate": candidate}
            snapshot = {"deadline": deadline, "entries": tuple(stamps.items())}
            check_versions(snapshot)
        if versions is not None:
            versions.update(snapshot)
        return result
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        raise LifecycleError("unverified local candidate, retain worktree") from exc
