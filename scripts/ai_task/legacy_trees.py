"""Read-only admission of historical worktrees in an offline retirement window."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import time
from pathlib import Path

from ai_task import (
    migration,
    migration_copy,
    migration_linked,
    migration_plan,
    tree_archive,
    tree_release,
    wave_retirement,
)
from ai_task.backlog import archive_id_sources, parse_backlog, parse_backlog_blocks
from ai_task.delivery_timing import checkpoint_for_run
from ai_task.issuance import (
    _check,
    _check_registrations,
    read_issue_config,
    read_issue_policy,
)
from ai_task.local_storage import read_local_regular_file
from ai_task.maintenance_budget import BudgetExceeded
from ai_task.project_mode import WORKTREE_PASS_BYTES, LifecycleError, present
from ai_task.retention import accepted_run
from ai_task.run_acceptance import _stamp
from ai_task.runs import bounded_worktree_operations, planned_branch


def _closed(root):
    from ai_task.v2_commands import _backlog_reader

    try:
        lines = _backlog_reader()
        tasks = parse_backlog(root, read_lines=lines)
        # A dependency may use a set of done IDs. Retirement needs a unique record.
        archives, cards = archive_id_sources(root)
        for path in archives:
            tasks.extend(parse_backlog_blocks(lines(path)))
        for path in cards:
            [task] = parse_backlog_blocks(lines(path))
            if task.id != path.stem:
                return set()
            tasks.append(task)
    except (OSError, ValueError, TypeError, SystemExit, LifecycleError):
        return set()
    done = set()
    seen = set()
    for task in tasks:
        if task.status == "x" and task.id not in seen:
            done.add(task.id)
        else:
            done.discard(task.id)
        seen.add(task.id)
    return done


def _accepted(root, path, row, backup, closed):
    rid = path.name
    _check(not row["state"], "secondary legacy journal")
    _check(not row["external"] and path.parent == root / ".ai-task/worktrees" and row.get("creation"),
           "no transferred ai-task creation receipt")
    state = backup.record(migration_plan._STATE)
    run = state["runs"].get(rid)
    _check(accepted_run(run), "missing completed approval or accepted commit")
    _check(run["task_id"] in closed, "task still open or completion unconfirmed")
    branch = planned_branch(run["task_id"], rid)
    relative = path.relative_to(root).as_posix()
    _check(run["id"] == rid and run["worktree_path"] == relative and run["worktree_branch"] == branch
           and row["ref"] == "refs/heads/" + branch, "ambiguous legacy checkout owner")
    claims = [other for other, item in state["runs"].items() if item.get("status") != "dry_run"
              and (item.get("worktree_branch") or planned_branch(item["task_id"], other)) == branch]
    _check(claims == [rid], "conflicting legacy checkout claim")
    receipt = f".ai-task/runs/{rid}/worktree-creation.json"
    creation = backup.record(receipt)
    _check(creation["phase"] == "ready" and creation["id"] == rid and creation["task_id"] == run["task_id"]
           and creation["worktree_path"] == relative and creation["worktree_branch"] == branch
           and not creation.get("process_cleanup_warning") and not creation.get("failure")
           and not present((root / receipt).with_name("worktree-removal.json"))
           and read_local_regular_file(root / receipt, 16384) == backup.read(receipt)
           and migration._matches_copy(root, path, backup.files[receipt]["sha256"], row["creation"]),
           "unconfirmed historical creation or replaced checkout")
    _stamp(run["completed_at"])
    accepted = run["accepted_commit"]["sha"]
    _check(len(accepted) == len(row["head"]) and not run.get("retired_at")
           and run.get("verify_status") in (None, "passed")
           and (run.get("exit_code") is None or (type(run["exit_code"]) is int and run["exit_code"] == 0))
           and all(r.get("status") in ("finished", "interrupted") for r in run.get("review_sessions", {}).values()),
           "conflicting completion evidence")
    checkpoint = checkpoint_for_run(state, rid)
    if checkpoint:
        _check(checkpoint["verdict_ready"] and checkpoint["verdict"] == "approve"
               and checkpoint["revision"] == accepted, "conflicting wave acceptance")
    for item, keys in ((creation, ("creator_pid", "creation_pid")),
                       (run, ("pid", "worker_pid", "sync_controller_pid", "native_resume_controller_pid"))):
        for key in keys:
            if item.get(key) is not None:
                wave_retirement._absent(item[key])
    if creation.get("creation_pid") is not None:
        wave_retirement._absent(creation["creation_pid"], group=True)
    _protections(root, path, backup, state, run)
    return accepted, backup.files[receipt]["sha256"]


def _protections(root, path, backup, state, run):
    from ai_task.resume_plan import _legacy_verify_confirmed

    _check(not state.get("pins") and not state.get("pending_acceptance"), "legacy state protected")
    for origin in (backup.root, root):
        reason = tree_release._reason(origin, state, run)
        if reason:
            raise LifecycleError(reason)
        _check(_legacy_verify_confirmed(origin, run), "unconfirmed historical Verify report")
        selected = read_issue_config(origin).get("default_policy", "default")
        policy, _ = read_issue_policy(origin, selected, detect_stacks=False)
        cleanup = policy.get("cleanup", {})
        _check(cleanup.get("maintain_terminal_worktrees", True) is True
               and cleanup.get("remove_worktree_on_complete", True) is True,
               "worktree maintenance disabled by project policy")
        tree_release._require_results(path, tree_release._keep_paths(cleanup, run))
    for item in backup.registry(migration_plan._ARCHIVES).values():
        _check(item.get("owner_run") != run["id"] or not (item.get("pinned") or item.get("protected")),
               "protected legacy archive")
        _check(not any((root / link).is_relative_to(path) for link in item.get("owner_links", [])),
               "retained archive link in checkout")


def _unchanged(backup, root, path, deadline):
    prefix = path.relative_to(root).as_posix() + "/"
    expected = {key[len(prefix):]: meta for key, meta in backup.files.items() if key.startswith(prefix)}
    _check(stat.S_IMODE(path.lstat().st_mode) == backup.files[prefix[:-1]]["mode"]
           and migration_copy.manifest(path, deadline=deadline, skip_control=False) == expected,
           "legacy checkout or Git metadata changed after migration")
    return expected


def _clean(path, head, files, deadline):
    """Match HEAD, stage and actual bytes without filters, stat caches or ignore rules."""
    git = migration_plan._Inventory(path, deadline).git
    _check(not git("rev-parse", "--shared-index-path").strip() and not git("ls-files", "--resolve-undo", "-z"),
           "split index or unresolved index history")
    history = git("ls-tree", "-r", "-t", "-z", head)
    stage = bytearray()
    known = {".git"}
    for entry in history.split(b"\0")[:-1]:
        migration_copy._check(deadline)
        fields, raw = entry.split(b"\t", 1)
        mode, kind, oid = fields.split()
        name = os.fsdecode(raw)
        meta = files.get(name)
        _check(meta and name not in known, "missing or ambiguous checkout entry")
        known.add(name)
        if kind == b"tree":
            _check(mode == b"040000" and meta["kind"] == "dir", "changed checkout directory")
            continue
        _check(kind == b"blob" and meta["kind"] == "file" and mode in (b"100644", b"100755")
               and bool(meta["mode"] & stat.S_IXUSR) == (mode == b"100755"),
               "unsupported checkout entry or changed mode")
        data = read_local_regular_file(path / name, WORKTREE_PASS_BYTES)
        _check(tree_archive._oid("blob", data).encode() == oid and hashlib.sha256(data).hexdigest() == meta["sha256"],
               "uncommitted checkout bytes")
        stage.extend(b"H " + mode + b" " + oid + b" 0\t" + raw + b"\0")
    _check(known == files.keys(), "untracked, ignored or unique checkout data")
    _check(git("ls-files", "-v", "--stage", "-z") == stage, "changed index, conflict or hidden checkout changes")


def _integrated(root, backup, ref, head, accepted, deadline):
    primary = migration_linked._head(backup.read(".git/HEAD"))
    _check(primary.startswith("ref: refs/heads/") and not primary.startswith("ref: refs/heads/ai-task/")
           and primary == migration_linked._head(read_local_regular_file(root / ".git/HEAD", 16384)),
           "unconfirmed primary integration branch")
    live = migration_plan._Inventory(root, deadline)
    refs = live.git("for-each-ref", "--format=%(refname) %(objectname) %(symref)", ref, primary[5:])
    direct = {name: oid for line in refs.splitlines() for name, oid, sym in [os.fsdecode(line).split(" ", 2)]
              if not sym}
    _check(direct.get(ref) == head and primary[5:] in direct, "indirect or changed Git ref")
    try:
        for inventory in (backup, live):
            inventory.git("merge-base", "--is-ancestor", head, accepted)
            inventory.git("merge-base", "--is-ancestor", accepted, "HEAD")
    except LifecycleError as exc:
        raise LifecycleError("unconfirmed Git integration of checkout or accepted commit") from exc


def _candidate(project, record, backup, name, deadline, closed):
    root, common, path = project.root, project.common, Path(name)
    try:
        migration_copy._check(deadline)
        row = record["linked"][name]
        accepted, receipt_hash = _accepted(root, path, row, backup, closed)
        admin = common / "worktrees" / row["admin"]
        ref, head = row["ref"], row["head"]
        _check(admin.parent == common / "worktrees" and migration_linked._location(admin) == path,
               "changed Git registration")
        tree_release._storage(common, deadline)
        tree_release._locks(common, admin, ref, None)
        tree_archive.reject_unsafe_git(root, deadline=deadline)
        _check(not any(present(common / key) for key in ("info/grafts", "shallow", "refs/replace",
                                                        *tree_archive._UNSUPPORTED)),
               "unsupported ancestry or in-progress Git operation")
        with bounded_worktree_operations(deadline - time.monotonic(), 4096):
            _check_registrations(root, ref, issued=(path, admin, head))
        tree_release._admin_evidence(admin, head, deadline)
        _unchanged(backup, root, admin, deadline)
        files = _unchanged(backup, root, path, deadline)
        _clean(path, head, files, deadline)
        wave_retirement.check_handles(path, ".git", deadline)
        wave_retirement.check_handles(common, "HEAD", deadline)
        _integrated(root, backup, ref, head, accepted, deadline)
        tree_release._locks(common, admin, ref, None)
        _unchanged(backup, root, admin, deadline)
        _unchanged(backup, root, path, deadline)
        _check(migration._matches_copy(root, path, receipt_hash, row["creation"]),
               "historical checkout replaced during inspection")
        migration_copy._check(deadline)
        return {"path": name, "admin": admin.name, "ref": ref, "head": head, "run_id": path.name}
    except BudgetExceeded as exc:
        raise LifecycleError("legacy checkout inspection budget exhausted") from exc
    except (AttributeError, LookupError, OSError, TypeError, ValueError, RecursionError, subprocess.SubprocessError) as exc:
        raise LifecycleError("unverified legacy checkout, retain for inspection") from exc


def candidates(project, record, backup, deadline):
    """The caller verifies all backup copies and excludes writers for the entire operation."""
    eligible, held = [], []
    closed = _closed(project.root) & _closed(backup.root)
    for name in sorted(record.get("linked", {})):
        migration_copy._check(deadline)
        try:
            eligible.append(_candidate(project, record, backup, name, deadline, closed))
        except LifecycleError as exc:
            held.append({"path": name, "reason": str(exc)})
    migration_copy._check(deadline)
    return eligible, held


def recheck(project, record, backup, candidate, deadline, *, closed=None):
    _check(isinstance(candidate, dict) and isinstance(candidate.get("path"), str), "invalid retirement candidate")
    if closed is None:
        closed = _closed(project.root) & _closed(backup.root)
    _check(candidate == _candidate(project, record, backup, candidate["path"], deadline, closed),
           "historical checkout differs from retirement plan")
