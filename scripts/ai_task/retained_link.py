"""One independent receipt per detached external checkout from an in-place migration."""

from __future__ import annotations

import os
import re
from pathlib import Path

from ai_task import (
    external_worktrees,
    issuance,
    runtime_state,
    tree_release,
    wave_retirement,
    writer_barrier,
)
from ai_task.history_reconciliation import _load, _record
from ai_task.issuance import _check, _digest, _hash
from ai_task.local_storage import read_local_regular_file
from ai_task.maintenance_budget import current_budget
from ai_task.project_mode import _identity, present
from ai_task.resource_journal import _sync_directory, canonical_json
from ai_task.worktree_lock import worktree_maintenance_lock


def _reserve(scan, base, bundle, archive):
    _check(base.is_absolute() and base.resolve(strict=True) == base, "expected absolute external backup directory")
    external_worktrees._separate(scan.root, base)
    path = base / "SHA256SUMS"
    raw = read_local_regular_file(path, 1024**2, expected=external_worktrees._file(scan, path))
    files = {}
    for name, suffix in ((bundle, ".bundle"), (archive, ".tar.zst")):
        relative = Path(name)
        _check(relative.as_posix() == name and not relative.is_absolute() and ".." not in relative.parts
               and name.endswith(suffix) and len(name.splitlines()) == 1 and "\n" not in name, "expected relative backup file")
        sums = re.findall(rb"^([0-9a-f]{64}) [ *]" + re.escape(os.fsencode(name)) + rb"$", raw, re.M)
        _check(len(sums) == 1, "missing or ambiguous backup checksum")
        info = external_worktrees._file(scan, base / name)
        files[name] = [sums[0].decode(), info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    return {"backup": str(base), "directory": _identity(base), "checksums": _hash(raw), "files": files}


def _absent(scan, checkout, admin, row):
    for missing in (checkout, admin):
        scan.watch(next(parent for parent in missing.parents if present(parent)))
    _check(not present(checkout) and not present(admin) and checkout.resolve() == checkout
           and admin.resolve() == admin, "external checkout or registration reappeared")
    tree_release._locks(scan.project.common, admin, row["ref"], None)


def observe(scan, checkout, admin, row):
    """Only account for a missing import. Never change the frozen baseline or issue a release."""
    path = scan.project.common / f"ai-task-retained-link-{_digest(str(checkout))}.json"
    requested = scan.link_request and scan.link_request.checkout == str(checkout)
    previous = present(path)
    if not requested and not previous:
        return False
    _check(scan.frozen and str(checkout) not in scan.baseline["missing_links"] and row["external"]
           and not checkout.is_relative_to(scan.root) and checkout.is_absolute() and checkout.name != ".git"
           and not row["ref"].startswith("refs/heads/ai-task/") and not row["state"]
           and admin.parent == scan.project.common / "worktrees" and admin.name == row["admin"],
           "expected a previously present external checkout")
    _absent(scan, checkout, admin, row)
    saved = None
    if previous:
        scan.watch(path)
        saved = _load(path)
    if requested:
        args = scan.link_request
        base, bundle, archive = Path(args.backup), args.bundle, args.archive
    else:
        body = saved["plan"]
        base, bundle, archive = Path(body["reserve"]["backup"]), body["bundle"], body["archive"]
    reserve = _reserve(scan, base, bundle, archive)
    plan = {"action": "reconcile-link", "epoch": scan.project.epoch, "binding": _digest(scan.project.binding),
            "checkout": str(checkout), "migration": _digest(row), "head": row["head"],
            "bundle": bundle, "archive": archive, "reserve": reserve}
    receipt = {"id": _digest(plan), "plan": plan, "restored": True, "released": 0}
    if previous:
        _check(canonical_json(saved) == canonical_json(receipt), "external checkout retention changed")
    if requested:
        _check(scan.link_plan is None, "duplicate historical checkout")
        scan.link_plan = path, receipt, previous, admin, row
    return True


def _idle(scan):
    with scan.store._transaction(write=False) as db:
        status = writer_barrier._status(db)
    _check(status["phase"] == "open" and not status["reason"] and not status["active"], "active writer")
    wave_retirement.check_idle_state(runtime_state.project_view(runtime_state._snapshot(scan.store).state))


def reconcile(store, args, deadline):
    from ai_task import v2_inventory

    project = store.project
    _check(project.generation == 2 and wave_retirement.enabled(project) and not project.profiled,
           "in-place v2 guaranteed downtime required")
    _check(bool(args.restored) == (args.apply is not None), "confirm independent restore with --restored on apply")
    with worktree_maintenance_lock(project.root, create=False):
        scan = v2_inventory._Inventory(store, current_budget(), 250000, 2 * 1024**3)
        scan.idle = True
        scan.link_request = args
        with issuance.state_lock_v2(project, indexed=True):
            _idle(scan)
        scan.reconcile()
        _check(scan.link_plan and not scan.problems and not scan.paused, "unresolved inventory or unknown link")
        path, receipt, previous, admin, row = scan.link_plan
        _check(args.apply in (None, receipt["id"]), "link plan changed, inspect again")
        checkout = Path(args.checkout)
        pointers = [b"gitdir: " + os.fsencode(admin), os.fsencode(checkout / ".git"), b"../..", row["head"].encode()]
        record = {"head": row["head"], "index": row["index"],
                  "pointers": _hash(b"\0".join(value + b"\n" for value in pointers))}
        external_worktrees._restore(scan, receipt["plan"]["reserve"], {admin.name: record},
                                    detached=(checkout.name, admin.name))
        wave_retirement.check_handles(project.common, "HEAD", deadline, retained_history=True)
        changed = not previous and args.apply is not None
        with issuance.state_lock_v2(project, indexed=True):
            _idle(scan)
            scan.check_state()
            _check(not scan.problems, "inventory changed during restore")
            for item in reversed(scan.versions):
                scan.watch(item)
            _absent(scan, checkout, admin, row)
            _check(present(path) == previous, "retention decision changed")
            if changed:
                _record(path, receipt)
            elif args.apply is not None:
                _sync_directory(path.parent)
        return {"plan_id": receipt["id"], "checkout": args.checkout, "head": row["head"],
                "checksums": receipt["plan"]["reserve"]["checksums"], "changed": changed,
                "applied": previous or changed, "released": 0}
