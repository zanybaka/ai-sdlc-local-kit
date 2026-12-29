"""The sealed plan describes every rename. Before commit a retry puts the unchanged
directories back and rechecks admission. After commit only private staged bytes
can be removed. The migration anchor remains the source of the archive digest.
"""

from __future__ import annotations

import os
import re
import stat
from contextvars import ContextVar
from pathlib import Path

from ai_task import (
    issuance,
    legacy_reserve,
    migration,
    migration_copy,
    migration_linked,
    migration_plan,
    runtime_state,
    state_index,
    v2_inventory,
    wave_retirement,
    writer_barrier,
)
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.migration import _CONTROL, _digest, _move, _require
from ai_task.project_mode import _identity, _private, present
from ai_task.resource_journal import Journal, _publish, _sync_directory, canonical_json
from ai_task.worktree_lock import worktree_maintenance_lock

_access = ContextVar("legacy_retirement", default=None)
_FOLDER = "retirement"
_PACKING = ".packing-retirement"
_FILES = {"plan.json", "reserve.zip", "committed", "finished"}


def folder(root):
    return root / _CONTROL / _FOLDER


def guard(root):
    if _access.get() != root:
        _require(not present(folder(root).parent / "output-retirements/pending"),
                 "interrupted output retirement, repeat the same in-place output plan")
    base = folder(root)
    if present(base) and _access.get() != root:
        _private(base, directory=True)
        _require(present(base / "finished"), "interrupted retirement, repeat retire-legacy with the same plan")
        _receipt(base)


def _subtree(files, prefix):
    if not prefix:
        return files
    _require(files[prefix]["kind"] == "dir")
    return {k[len(prefix) + 1:]: v for k, v in files.items() if k.startswith(prefix + "/")}


def _manifest(path, deadline):
    return migration_copy.manifest(path, deadline=deadline, skip_control=False)


def _paths(project, record, trees, outputs):
    """Derive every source path again, never trust an arbitrary path in a journal."""
    root = project.root
    control = root / _CONTROL
    for name in trees:
        row = record["linked"][name]
        path = Path(name)
        _require(path.parent == root / ".ai-task/worktrees" and row.get("creation")
                 and not row["external"] and not row["state"])
        yield "admin", project.common / "worktrees" / row["admin"]
        yield "worktree", path
    for relative in outputs:
        path = root / relative
        _require(path.is_relative_to(root) and path.relative_to(root).as_posix() == relative
                 and ".." not in path.parts and len(Path(relative).parts) >= 2
                 and Path(relative).parts[0].casefold() not in (".git", ".ai-task"))
        yield "output", path
    _require(re.fullmatch("[0-9a-f]{32}", record["work"]))
    for path in (control / "legacy.restore", control / "saved-legacy", control / record["work"] / ".ai-task.restore"):
        yield "temporary", path
    for name, row in sorted(record.get("linked", {}).items()):
        if row["external"]:
            original = migration_linked._backup(control, Path(name))
            yield "temporary", original.with_name(original.name + ".restore")
    yield "original", control / "legacy"


def _expected(project, record, backup, kind, path):
    control = project.root / _CONTROL
    if kind == "original" or path == control / "legacy.restore":
        return backup.files
    if kind != "temporary":
        return _subtree(backup.files, path.relative_to(project.root).as_posix())
    if path.name.startswith("external-"):
        for name, row in record["linked"].items():
            source = migration_linked._backup(control, Path(name))
            if row["external"] and path == source.with_name(source.name + ".restore"):
                _private(source, directory=True)
                return migration_linked._files(source, row, backup.deadline)
        raise ValueError("unrecognized external trial")
    return _subtree(backup.files, ".ai-task")


def _targets(project, record, backup, plan):
    paths = _paths(project, record, plan["trees"], plan["outputs"])
    for i, ((kind, path), row) in enumerate(zip(paths, plan["targets"], strict=True)):
        _require(path.parent.resolve(strict=True) == path.parent and row["path"] == str(path)
                 and row["kind"] == kind, "retirement path changed")
        expected = _expected(project, record, backup, kind, path)
        _require(_digest(expected) == row["digest"])
        yield path, folder(project.root) / f"slot-{i}", row, expected


def _match(path, row, expected, deadline, *, partial=False):
    _require(_identity(path) == row["identity"] and stat.S_IMODE(path.lstat().st_mode) == row["mode"],
             "retirement directory identity changed")
    actual = _manifest(path, deadline)
    _require(all(expected.get(k) == v for k, v in actual.items()) if partial else actual == expected,
             "retirement contents changed, preserve all copies")
    return actual


def _removable(path, files):
    parents = {path.parent, *((path / name).parent for name in files)}
    for parent in parents:
        _require(os.access(parent, os.W_OK | os.X_OK, follow_symlinks=False),
                 "cannot retire a read-only directory, keep the original and backup")


def _idle(store, deadline):
    project = store.project
    _require(wave_retirement.enabled(project), "guaranteed project downtime required")
    with issuance.state_lock_v2(project, indexed=True, read_only=True):
        state_index.check(store)
        snapshot = runtime_state._snapshot(store)
        wave_retirement.check_idle_state(runtime_state.project_view(snapshot.state))
        _require(writer_barrier.barrier_status(store)["phase"] == "open", "writer barrier is not open")
        with store._transaction(write=False, deadline=deadline) as db:
            _require(not db.execute("SELECT 1 FROM writer_sessions WHERE phase='open'").fetchone(),
                     "writer session still active")
    v2_inventory.finished_writers(store, deadline=deadline)
    return snapshot.digest


def _build(store, record, deadline):
    from ai_task import legacy_outputs, legacy_trees

    project = store.project
    root = project.root
    state = _idle(store, deadline)
    control = root / _CONTROL
    backup = migration_plan._Inventory(control / "legacy", deadline)
    _private(backup.root, directory=True)
    backup.files = _manifest(backup.root, deadline)
    _require(_digest(backup.files) == record["source"], "legacy backup changed")
    temporary = legacy_outputs.temporary(project, record, backup, deadline)
    trees, held = legacy_trees.candidates(project, record, backup, deadline)
    outputs, other = legacy_outputs.candidates(project, record, backup, deadline)
    links = sorted(item["path"] for item in trees)
    generations = sorted(Path(item["path"]).relative_to(root).as_posix() for item in outputs)
    paths = list(_paths(project, record, links, generations))
    _require({item["path"] for item in temporary} == {str(p) for k, p in paths if k == "temporary"},
             "trial copy set changed")
    targets = []
    for kind, path in paths:
        _require(path.resolve(strict=True) == path and not any(
            path.is_relative_to(p) or p.is_relative_to(path) for _, p in paths[:len(targets)]
        ), "overlapping retirement paths")
        expected = _expected(project, record, backup, kind, path)
        row = {"kind": kind, "path": str(path), "identity": _identity(path), "digest": _digest(expected),
               "size": sum(v["size"] for v in expected.values()), "mode": stat.S_IMODE(path.lstat().st_mode)}
        _match(path, row, expected, deadline)
        _removable(path, expected)
        targets.append(row)
    plan = {"version": 1, "migration": record["plan"], "binding": project.binding, "state": state,
            "trees": links, "outputs": generations, "targets": targets,
            "head": backup_head(root, deadline), "held": sorted(held + other, key=lambda x: x["path"])}
    _require(len(canonical_json(plan)) <= 8 * 1024**2, "retirement plan too large")
    return plan, backup, trees, outputs


def backup_head(root, deadline):
    return migration_plan._Inventory(root, deadline).git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()


def _receipt(base):
    _private(base, directory=True)
    path = base / "plan.json"
    plan = decode_evidence(read_local_regular_file(path, 8 * 1024**2, expected=_private(path)), max_entries=100000)
    identifier = _digest(plan)
    for marker in ("committed", "finished"):
        before, after = base / ("next-" + marker), base / marker
        _require(present(before) != present(after) and migration._text(after if present(after) else before) == identifier,
                 "retirement receipt changed")
    _require(not present(base / "finished") or present(base / "committed"))
    return plan


def _read(base, record, supplied=None):
    plan = _receipt(base)
    _require(plan["version"] == 1 and plan["migration"] == record["plan"] and plan["binding"] == record["binding"]
             and (supplied is None or _digest(plan) == supplied), "different or damaged retirement plan")
    return plan


def completed(project, record, deadline, budget=None):
    """Verify the archive before suppressing any live historical inventory obligation."""
    base = folder(project.root)
    plan = _read(base, record)
    _require(set(os.listdir(base)) == _FILES, "incomplete retirement, retain data")
    backup = legacy_reserve.verify(base / "reserve.zip", record, deadline, budget)
    for path, _, _, _ in _targets(project, record, backup, plan):
        _require(not present(path), "retired path reappeared, preserve it")
    return plan, backup


def _restore_slots(project, record, backup, plan):
    # Reverse the admin-first order, so a registration never points at a missing tree.
    for path, slot, row, expected in reversed(list(_targets(project, record, backup, plan))):
        _require(present(path) != present(slot), "ambiguous interrupted rename, retain both versions")
        if present(slot):
            _match(slot, row, expected, backup.deadline)
            _move(slot, path)


def _stage(store, record, plan, backup, trees, outputs):
    from ai_task import legacy_outputs, legacy_trees

    project = store.project
    base = folder(project.root)
    deadline = backup.deadline
    closed = legacy_trees._closed(project.root) & legacy_trees._closed(backup.root)
    for candidate in trees:
        legacy_trees.recheck(project, record, backup, candidate, deadline, closed=closed)
    for candidate in outputs:
        legacy_outputs.recheck(project, record, backup, candidate, deadline)
    wave_retirement.check_handles(project.common, "HEAD", deadline)
    _require(_idle(store, deadline) == plan["state"] and backup_head(project.root, deadline) == plan["head"])
    staged = list(_targets(project, record, backup, plan))
    for path, slot, row, expected in staged:
        _match(path, row, expected, deadline)
        _move(path, slot)
    for path, slot, row, expected in staged:
        _require(not present(path))
        _match(slot, row, expected, deadline)
    _require(_read(base, record, _digest(plan)) == plan)
    legacy_reserve.verify(base / "reserve.zip", record, deadline)
    _move(base / "next-committed", base / "committed")


def _discard(path, row, expected, deadline):
    """Only descendants proven in the original snapshot, in private same-volume slots."""
    actual = _match(path, row, expected, deadline, partial=True)
    for relative in sorted(actual, reverse=True):
        target = path / relative
        entry = actual[relative]
        with migration_copy._pin(target.parent, deadline) as parent:
            info = migration_copy._entry(parent, target.name)
            _require(stat.S_IMODE(info.st_mode) == entry["mode"])
            if entry["kind"] == "dir":
                os.rmdir(target.name, dir_fd=parent)
            else:
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == entry["size"])
                digest = migration_copy._file(parent, None, target.name, info, deadline, migration_copy._metadata(parent))
                _require(digest == entry["sha256"], "changed retirement entry")
                migration_copy._same(info, migration_copy._entry(parent, target.name))
                os.unlink(target.name, dir_fd=parent)
    _require(_identity(path) == row["identity"])
    path.rmdir()
    _sync_directory(path.parent)


def _finish(store, record, plan, backup):
    project, deadline = store.project, backup.deadline
    base = folder(project.root)
    _require(_idle(store, deadline) == plan["state"] and backup_head(project.root, deadline) == plan["head"])
    wave_retirement.check_handles(project.common, "HEAD", deadline)
    targets = list(_targets(project, record, backup, plan))
    _require(set(os.listdir(base)) <= (_FILES | {"next-finished"} | {slot.name for _, slot, _, _ in targets}))
    for path, slot, row, expected in targets:
        _require(not present(path), "retired path reappeared, preserve it")
        if present(slot):
            _match(slot, row, expected, deadline, partial=True)
    for _, slot, row, expected in targets:
        if present(slot):
            _discard(slot, row, expected, deadline)
    _move(base / "next-finished", base / "finished")


def _report(plan, phase, changed=False):
    return {"phase": phase, "plan_id": _digest(plan), "changed": changed,
            "worktrees": plan["trees"], "outputs": plan["outputs"], "held": plan["held"],
            "temporary": [r["path"] for r in plan["targets"] if r["kind"] == "temporary"],
            "released": len(plan["trees"]) + len(plan["outputs"]) if changed else 0,
            "planned_payload_bytes": sum(r["size"] for r in plan["targets"] if r["kind"] in ("worktree", "output"))}


def _execute(store, args, deadline):
    project = store.project
    root = project.root
    base = folder(root)
    record = migration._active_record(project)
    if getattr(args, "in_place_outputs", False):
        from ai_task import inplace_outputs

        return inplace_outputs.execute(store, record, args, deadline)
    _require(not getattr(args, "reviewed_timestamps", False), "timestamp review requires --in-place-outputs")
    _require(record.get("work") != "in-place", "in-place migration preserves historical working copies")
    _require(project.generation == 2 and not project.profiled and project.binding == record["binding"],
             "retirement requires an active one-way migration")
    if present(base):
        plan = _read(base, record, args.apply)
        if present(base / "finished"):
            plan, archive = completed(project, record, deadline)
            if args.restore_into:
                target = Path(args.restore_into)
                _require(all(not target.is_relative_to(p) for p in (root, *map(Path, record.get("linked", {})))),
                         "restore outside the project and linked checkouts")
                legacy_reserve.restore(archive, target)
                return {"phase": "restored", "destination": str(target), "entries": len(archive.files)}
            return _report(plan, "finished")
        if args.plan:
            return _report(plan, "interrupted")
        _require(args.apply and not args.restore_into, "repeat the exact interrupted retirement")
        archive = legacy_reserve.verify(base / "reserve.zip", record, deadline)
        _require(_idle(store, deadline) == plan["state"])
        if not present(base / "committed"):
            wave_retirement.check_handles(project.common, "HEAD", deadline)
            _restore_slots(project, record, archive, plan)
    if not present(base / "committed"):
        _require(not args.restore_into, "no compacted reserve")
        plan, backup, trees, outputs = _build(store, record, deadline)
        if args.plan:
            return _report(plan, "planned")
        _require(args.apply == _digest(plan), "stale retirement plan, preserve all copies")
        if not present(base):
            stage = base.parent / _PACKING
            if present(stage):
                _private(stage, directory=True)
            else:
                stage.mkdir(mode=0o700)
                _publish(stage / "plan.json", canonical_json(plan).decode())
                # Prepare both immutable receipts before moving any source.
                for marker in ("next-committed", "next-finished"):
                    _publish(stage / marker, _digest(plan))
                legacy_reserve.write(backup, stage / "reserve.zip")
            _require(set(os.listdir(stage)) == {"next-committed", "next-finished", "plan.json", "reserve.zip"}
                     and _read(stage, record, args.apply) == plan, "incomplete packing stage, inspect retained files")
            legacy_reserve.verify(stage / "reserve.zip", record, deadline)
            _move(stage, base)
        _stage(store, record, plan, backup, trees, outputs)
    archive = legacy_reserve.verify(base / "reserve.zip", record, deadline)
    _finish(store, record, plan, archive)
    completed(project, record, deadline)
    return _report(plan, "finished", True)


def execute(root, args, deadline):
    # Serialize against both another migration and wave maintenance. Keep the
    # state lock short and never hold it across Git, compression or recovery.
    import fcntl

    fd = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with worktree_maintenance_lock(root, create=False, read_only=bool(args.plan or args.restore_into)):
            token = _access.set(root)
            try:
                return _execute(Journal(root, indexed=True, timeout=0), args, deadline)
            finally:
                _access.reset(token)
    finally:
        os.close(fd)
