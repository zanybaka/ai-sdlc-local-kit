"""One explicit offline release of ignored dependency duplicates, with a retained restore."""

from __future__ import annotations

import hashlib
import os
import shutil
import sys
from contextlib import ExitStack
from contextvars import ContextVar
from pathlib import Path

from ai_task import (
    dependency_tree,
    inplace_access,
    inplace_history,
    inplace_migration,
    issuance,
    legacy_retirement,
    migration,
    migration_copy,
    migration_linked,
    migration_plan,
    project_mode,
    wave_retirement,
)
from ai_task.local_storage import (
    decode_evidence,
    linked_worktree_registration,
    read_local_regular_file,
    stable_worktree_identity,
)
from ai_task.migration import _digest, _move, _require
from ai_task.project_mode import LifecycleError, _identity, _private, present
from ai_task.resource_journal import Journal, _publish, canonical_json
from ai_task.worktree_lock import worktree_maintenance_lock

_access = ContextVar("dependency_retirement", default=None)
_BASE = ".git/ai-task-dependencies"
_STAGE = ".git/.packing-dependencies"
_FOLDER = "node_modules"
_INPUTS = ("package.json", "pnpm-lock.yaml", "package-lock.json", "yarn.lock")
_LIMIT = 4 * 1024**2


def _receipt(base, *, packing=False):
    _private(base, directory=True)
    file = base / "plan.json"
    plan = decode_evidence(read_local_regular_file(file, _LIMIT, expected=_private(file)), max_entries=100000)
    identifier = _digest(plan)
    _require(plan["version"] == 1 and plan["root"] == _identity(base.parent.parent)
             and plan["git"] == _identity(base.parent), "dependency plan belongs to another project")
    for marker in ("committed", "finished"):
        after = base / marker
        before = base / ("next-" + marker)
        _require(present(before) != present(after) and migration._text(after if present(after) else before) == identifier,
                 "dependency receipt changed")
    if present(base / "finished"):
        _require(set(os.listdir(base)) == {"finished", "committed", "reserve", "plan.json"})
    if not packing or present(base / "reserve"):
        _private(base / "reserve", directory=True)
    return plan


def guard(root):
    """Call before other lifecycle operations. Only the exact interrupted plan may resume."""
    if _access.get() == root:
        return
    _require(not present(root / _STAGE), "unfinished dependency reserve, preserve originals")
    base = root / _BASE
    if present(base):
        _require(present(base / "finished"), "interrupted dependency retirement, retry the same plan")
        _receipt(base)


def _reserve(base, plan, deadline):
    entries = dependency_tree.scan(base / "reserve", deadline)
    _require(_digest(entries) == plan["digest"], "dependency reserve differs")
    return entries


def audit(root, deadline):
    guard(root)
    base = root / _BASE
    if present(base):
        _reserve(base, _receipt(base), deadline)


def _git_inputs(directory, admin, deadline):
    """Check actual files, HEAD and all index stages, including hidden tracked paths."""
    _require(not present(admin / "index.lock") and not present(admin / "config.worktree"), "busy Git index")
    git = migration_plan._Inventory(directory, deadline).git
    index = issuance._input(admin / "index", project_mode.WORKTREE_PASS_BYTES)
    head = migration_linked._head(issuance._input(admin / "HEAD", 16384))
    oid = git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
    _require(len(oid) == 40, "unsupported dependency Git format")
    names = {name for name in _INPUTS if present(directory / name)}
    _require("package.json" in names and len(names) == 2, "one package manifest and one lockfile required")
    inputs = {}
    for name in sorted(names):
        data = issuance._input(directory / name, project_mode.WORKTREE_PASS_BYTES)
        _require(data, "empty package input")
        # Git ls-tree and the index require the SHA-1 blob ID of these exact bytes.
        # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
        inputs[name] = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
    for listing in (git("ls-tree", "-z", "HEAD"), git("ls-files", "--stage", "-z")):
        found = {}
        for record in listing.split(b"\0"):
            if not record:
                continue
            fields, raw = record.split(b"\t", 1)
            key = migration_copy._key(os.fsdecode(raw).split("/")[0])
            _require(key != _FOLDER, "tracked dependency path")
            if key in _INPUTS:
                mode, middle, last = fields.decode().split()
                _require(mode in ("100644", "100755") and key.encode() == raw and key not in found
                         and (middle == "blob" or last == "0"), "ambiguous package input")
                found[key] = last if middle == "blob" else middle
        _require(found == inputs, "package inputs differ from Git or index")
    _require(git("check-ignore", "--no-index", "--", _FOLDER + "/") == b"node_modules/\n",
             "dependency directory is not ignored")
    return {"head": head, "oid": oid, "inputs": inputs, "index": hashlib.sha256(index).hexdigest()}


def _context(root, before, deadline):
    project = project_mode.resolve_project(root, check_state=False)
    _require(project.root == root and project.common == root / ".git", "primary Git checkout required")
    config = issuance.read_issue_config(root)
    policy, proof = issuance.read_issue_policy(root, config.get("default_policy", "default"), detect_stacks=False)
    _require(config.get("worktrees_enabled") is True, "worktrees are disabled")
    record = {}
    if before:
        _require(project.mode == "legacy" and not present(root / migration._CONTROL)
                 and not present(root / ".git/.packing-in-place"),
                 "before-migration requires intact legacy project")
        state = None
        history = inplace_history.inspect(root, deadline=deadline)
    else:
        _require(project.mode == "v2" and project.generation == 2
                 and policy["cleanup"].get("retire_dependencies") is True, "dependency retirement disabled")
        record = migration._active_record(project)
        _require(record["work"] == "in-place", "requires migration in place")
        state = legacy_retirement._idle(Journal(root, indexed=True, timeout=0), deadline)
        history = inplace_access.inspect(project, deadline=deadline)
    _require(history and not history["blockers"], "legacy writer or history requires inspection")
    return _digest([config, proof, state, history, record]), record.get("linked", {})


def _links(root, linked):
    _require(linked, "name the registered worktrees")
    admins = project_mode.linked_admins(root / ".git", include_linked=tuple(linked))
    return {str(migration_linked._location(admin)): admin for admin in admins}


def _checkout(root, path, admin, imported, inputs, deadline):
    _require(path.parent == root / ".ai-task/worktrees", "outside the managed worktree directory")
    _require(not present(path / ".ai-task/state.json"), "secondary journal retained")
    _require(linked_worktree_registration(root, path)[0] == admin, "inconsistent registration")
    registration = stable_worktree_identity(root, path)
    _require(registration, "unverified checkout registration")
    git = _git_inputs(path, admin, deadline)
    if imported is not None:
        row = imported.get(str(path))
        _require(row and row["registration"] == registration and not row["external"] and not row["state"]
                 and row["head"] == git["oid"] and row["admin"] == admin.name, "checkout changed since transfer")
    _require(git["inputs"] == inputs, "different dependency inputs")
    deps = path / _FOLDER
    _require(deps.resolve(strict=True) == deps and deps.stat().st_dev == root.stat().st_dev
             and os.access(deps, os.W_OK | os.X_OK), "unavailable dependency directory")
    wave_retirement.check_handles(path, ".git", deadline)
    return {"path": str(path), "git": git, "registration": registration, "directory": _identity(deps)}


def _limit(required, root, limit):
    _require((limit is None or (type(limit) is int and limit >= required)) and shutil.disk_usage(root).free >= required,
             "insufficient space for verified dependency recovery")


def _build(root, linked, before, registry, deadline):
    context, imported = _context(root, before, deadline)
    links = _links(root, linked)
    primary = _git_inputs(root, root / ".git", deadline)
    template = dependency_tree.contents(dependency_tree.scan(root / _FOLDER, deadline, reference=True))
    entries = {}
    targets, held = [], []
    for name in linked:
        path = Path(name)
        try:
            candidate = _checkout(root, path, links[name], None if before else imported, primary["inputs"], deadline)
            observed = dependency_tree.scan(path / _FOLDER, deadline)
            _require(dependency_tree.contents(observed) == template, "different dependency contents")
            _require(not entries or observed == entries, "different dependency recovery metadata")
            entries = observed
            targets.append(candidate)
        except (OSError, ValueError, LifecycleError) as exc:
            held.append({"path": name, "reason": str(exc) if isinstance(exc, LifecycleError) else "unverified copy"})
    if len(targets) < 2:
        held.extend({"path": row["path"], "reason": "one copy required for recovery"} for row in targets)
        targets = []
    size = sum(row[5] for row in entries.values() if row[0] == "file")
    plan = {"version": 1, "root": _identity(root), "git": _identity(root / ".git"), "context": context,
            "linked": linked, "primary": primary, "registry": registry, "digest": _digest(entries), "before": before,
            "targets": targets, "held": held, "reserve_bytes": size}
    length = len(canonical_json(plan))
    # Room for recovery, rounding of each file, directories, receipts and private slots.
    plan["required_bytes"] = (size + length + 8192 * (len(entries) + len(targets) + 16)) if targets else 0
    _require(len(canonical_json(plan)) <= _LIMIT, "dependency receipt too large")
    return plan


def _report(plan, phase, changed=False):
    return {"phase": phase, "plan_id": _digest(plan), "changed": changed, "held": plan["held"],
            "worktrees": [row["path"] for row in plan["targets"]],
            "released": len(plan["targets"]) if changed else 0, "required_bytes": plan["required_bytes"],
            "reserve_bytes": plan["reserve_bytes"] if plan["targets"] else 0,
            "planned_payload_bytes": max(0, len(plan["targets"]) - 1) * plan["reserve_bytes"]}


def _slots(base, plan):
    for i, row in enumerate(plan["targets"]):
        yield Path(row["path"]) / _FOLDER, base / f"slot-{i}", row


def _remaining(stage, plan, deadline):
    """Only whole independently verified entries can count toward a resumed copy."""
    _require(_receipt(stage, packing=True) == plan and not present(stage / "committed"),
             "incomplete dependency receipt, inspect originals")
    names = {"plan.json", "next-committed", "next-finished", "reserve"}
    for _, slot, _ in _slots(stage, plan):
        names.add(slot.name)
        _private(slot, directory=True)
        _require(not os.listdir(slot), "unexpected staging data, inspect originals")
    _require(set(os.listdir(stage)) <= names, "unknown dependency staging data")
    if not present(stage / "reserve"):
        return None, plan["required_bytes"]
    copied = dependency_tree.scan(stage / "reserve", deadline, partial=True)
    if _digest(copied) == plan["digest"]:
        return copied, 0
    expected = dependency_tree.scan(Path(plan["targets"][0]["path"]) / _FOLDER, deadline)
    _require(_digest(expected) == plan["digest"] and expected.items() >= copied.items(),
             "incomplete or changed dependency data, inspect originals")
    remaining = sum(8192 + (row[5] if row[0] == "file" else 0)
                    for name, row in expected.items() if name not in copied)
    return copied, remaining


def _prepare(root, plan, deadline, limit):
    stage = root / _STAGE
    if present(stage):
        copied, needed = _remaining(stage, plan, deadline)
        _limit(needed, root, limit)
    else:
        copied, needed = None, plan["required_bytes"]
        _limit(needed, root, limit)
        stage.mkdir(mode=0o700)
        _publish(stage / "plan.json", canonical_json(plan).decode())
        for marker in ("next-committed", "next-finished"):
            _publish(stage / marker, _digest(plan))
        for _, slot, _ in _slots(stage, plan):
            slot.mkdir(mode=0o700)
    if needed:
        original = Path(plan["targets"][0]["path"]) / _FOLDER
        dependency_tree.restore(original, stage / "reserve", plan["digest"], deadline, completed=copied)
    _require(_receipt(stage) == plan and not present(stage / "committed"), "incomplete dependency reserve")
    _reserve(stage, plan, deadline)
    _move(stage, root / _BASE)


def _check_sources(root, plan, deadline):
    """The preview is never a standing permission. Check the Git and writer proofs again."""
    before = plan["before"]
    context, imported = _context(root, before, deadline)
    _require(context == plan["context"], "changed dependency context")
    links = _links(root, plan["linked"])
    _require(plan["primary"] == _git_inputs(root, root / ".git", deadline), "changed primary index")
    wave_retirement.check_handles(root / ".git", "HEAD", deadline)
    for row in plan["targets"]:
        name = row["path"]
        _require(row == _checkout(root, Path(name), links[name], None if before else imported,
                                  plan["primary"]["inputs"], deadline), "changed dependency checkout")


def _stage(base, plan, expected, deadline):
    """Before commitment each complete top-level entry exists in the source or its private slot."""
    for directory, slot, _ in _slots(base, plan):
        _private(slot, directory=True)
        source = dependency_tree.scan(directory, deadline, partial=True)
        staged = dependency_tree.scan(slot, deadline, partial=True)
        _require(not (source.keys() & staged.keys()) and expected == (source | staged),
                 "dependency data changed during staging")
        for name in sorted(os.listdir(directory)):
            migration_copy._check(deadline)
            _require(name in source)
            _move(directory / name, slot / name)
        _require(not os.listdir(directory) and dependency_tree.scan(slot, deadline) == expected,
                 "staged dependency tree changed")
    _require(_receipt(base) == plan and _reserve(base, plan, deadline) == expected)
    _move(base / "next-committed", base / "committed")


def _finish(base, plan, expected, deadline):
    _require(present(base / "committed") and _receipt(base) == plan and _reserve(base, plan, deadline) == expected)
    paths = list(_slots(base, plan))
    allowed = {"plan.json", "committed", "next-finished", "reserve", *(slot.name for _, slot, _ in paths)}
    _require(set(os.listdir(base)) <= allowed)
    for directory, slot, row in paths:
        _require(_identity(directory) == row["directory"] and not os.listdir(directory), "dependency path reused")
        if present(slot):
            _private(slot, directory=True)
            dependency_tree.discard(slot, expected, deadline)
    _move(base / "next-finished", base / "finished")


def _export(root, plan, target, limit, deadline):
    _require(target.is_absolute() and target.parent.resolve(strict=True) == target.parent
             and not present(target) and not any(target.is_relative_to(p) for p in (root, *map(Path, plan["linked"]))),
             "restore to a new absolute destination outside the project")
    _private(target.parent, directory=True)
    _limit(plan["required_bytes"], target.parent, limit)
    entries = dependency_tree.restore(root / _BASE / "reserve", target, plan["digest"], deadline)
    return {"phase": "restored", "destination": str(target), "entries": len(entries)}


def _execute(root, args, deadline, locks):
    base = root / _BASE
    before = bool(args.before_migration)
    linked = sorted(map(str, args.include_linked))
    _require(sys.platform == "darwin" and args.offline and bool(linked)
             and all(Path(name).is_absolute() and str(Path(name)) == name and ".." not in Path(name).parts
                     for name in linked), "explicit offline checkout list required")
    limit = args.max_extra_bytes
    registry = None
    if not present(base / "finished"):
        # Inspect the complete Git layout and lock secondary journals for this window.
        registry = _digest(inplace_migration._git(migration_plan._Inventory(root, deadline), tuple(linked), locks))
    if present(base):
        _require(not present(root / _STAGE))
        plan = _receipt(base)
        _require(linked == plan["linked"] and (args.apply is None or args.apply == _digest(plan)),
                 "repeat the exact dependency retirement plan")
        if present(base / "finished"):
            _reserve(base, plan, deadline)
            if args.restore_into:
                _require(before == (project_mode.resolve_project(root, check_state=False).mode == "legacy"))
                return _export(root, plan, Path(args.restore_into), limit, deadline)
            return _report(plan, "finished")
        if args.plan:
            return _report(plan, "interrupted")
        _require(before == plan["before"] and args.apply, "repeat the interrupted dependency apply")
        _require(plan["registry"] == registry, "changed dependency registration or journals")
    else:
        _require(not args.restore_into, "no dependency reserve")
        plan = _build(root, linked, before, registry, deadline)
        if args.plan:
            if present(root / _STAGE):
                _, remaining = _remaining(root / _STAGE, plan, deadline)
                return dict(_report(plan, "interrupted"), required_bytes=remaining)
            _limit(plan["required_bytes"], root, limit)
            return _report(plan, "planned")
        _require(args.apply == _digest(plan), "stale dependency retirement plan")
        if not plan["targets"]:
            return _report(plan, "held")
        _prepare(root, plan, deadline, limit)
    expected = _reserve(base, plan, deadline)
    _check_sources(root, plan, deadline)
    if not present(base / "committed"):
        primary = dependency_tree.scan(root / _FOLDER, deadline, reference=True)
        _require(dependency_tree.contents(primary) == dependency_tree.contents(expected),
                 "primary dependency source changed")
        _stage(base, plan, expected, deadline)
        _check_sources(root, plan, deadline)
    _finish(base, plan, expected, deadline)
    audit(root, deadline)
    return _report(plan, "finished", True)


def execute(root: Path, args, deadline: float) -> dict:
    """Hold the same nonblocking maintenance locks as migration and wave retirement."""
    import fcntl

    with ExitStack() as locks:
        descriptor = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        locks.callback(os.close, descriptor)
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locks.callback(_access.reset, _access.set(root))
        _require(root.resolve(strict=True) == root and (root / ".git").resolve(strict=True) == root / ".git")
        project = project_mode.resolve_project(root, check_state=False)
        _require(project.root == root and project.common == root / ".git"
                 and bool(args.before_migration) == (project.mode == "legacy"),
                 "use --before-migration only for a legacy primary")
        if not args.before_migration or present(root / ".ai-task/cleanup/worktree-maintenance.lock"):
            locks.enter_context(worktree_maintenance_lock(root, create=False, read_only=not args.apply))
        if args.before_migration and present(root / ".ai-task/state.lock"):
            inplace_migration._take_lock(locks, root / ".ai-task/state.lock")
        return _execute(root, args, deadline, locks)
