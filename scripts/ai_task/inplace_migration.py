"""No checkout, Git object, historical output, run directory or unknown file is
copied, renamed or granted a release right. Only the old state and empty
locks move, into a private, independently checked recovery directory.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import uuid
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from ai_task import (
    inplace_history,
    issuance,
    migration,
    migration_linked,
    migration_plan,
    migration_shadow,
    project_mode,
    v2_commands,
)
from ai_task.local_storage import (
    decode_evidence,
    open_local_regular_file,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.migration import _digest, _move, _require
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    Project,
    _identity,
    _private,
    present,
)
from ai_task.resource_journal import _initialize_database, _publish, _sync_directory
from ai_task.state import _write_json_atomic

_LOCKS = ("cleanup/worktree-maintenance.lock", "state.lock")
_STATE = "state.json"
_STAGE = ".git/.packing-in-place"
# Fixed-size overhead for a new empty journal, its initial transaction,
# locks, markers, and atomic updates of a bounded progress record.
_OVERHEAD = 2 * 1024 * 1024


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _metadata(path):
    info = require_local_metadata(path)
    _require(path.resolve() == path and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
             and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) in (0o600, 0o644, 0o640),
             "unsafe legacy state or lock")
    # Rename may change ctime. The same original inode, data and permissions
    # must remain observable on both sides of the move.
    return [info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_flags,
            info.st_size, info.st_mtime_ns]


def _pending_tracking(control, observed, expected):
    """Reconstruct the original plan only for UF_TRACKED lost on a saved inode."""
    pending = []
    for name in (_STATE, *_LOCKS):
        path = control / ("saved-" + Path(name).name)
        actual = observed["state"] if name == _STATE else observed["locks"][name]
        original = expected["state"] if name == _STATE else expected["locks"][name]
        if actual == original or not present(path):
            continue
        # Flags are field 5 in the existing on-disk stamp. Never mask them
        # on live inputs, or accept a change to any other field.
        _require(actual and original and not actual[5] & stat.UF_TRACKED
                 and [*actual[:5], actual[5] | stat.UF_TRACKED, *actual[6:]] == original,
                 "saved migration metadata changed")
        pending.append((path, actual.copy(), original))
        actual[5] = original[5]
    return pending


def _restore_tracking(path, observed, original):
    # Pin the verified file through the change. Python's chflags on Darwin
    # accepts only a path, which could resolve to a different file.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        _require(os.path.samestat(os.fstat(fd), path.lstat()) and _metadata(path) == observed,
                 "saved migration file changed before restoring UF_TRACKED")
        change = getattr(ctypes.CDLL(None), "fchflags", None)
        _require(change is not None and change(fd, ctypes.c_uint32(original[5])) == 0,
                 "cannot restore UF_TRACKED on saved migration file")
        os.fsync(fd)
        _require(_metadata(path) == original, "cannot verify restored migration metadata")
    finally:
        os.close(fd)


def _take_lock(stack, path):
    import fcntl

    stamp = _metadata(path)
    _require(not stamp[-2], "expected an empty lock")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    _require(os.path.samestat(os.fstat(fd), path.lstat()) and stamp == _metadata(path))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        raise LifecycleError("legacy writer lock held") from exc
    return stamp


def _registration(admin, checkout, refs):
    head = migration_linked._head(read_local_regular_file(admin / "HEAD", 16384))
    ref = head[5:] if head.startswith("ref: ") else ""
    oid = refs.get(ref) if ref else head
    _require(oid and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid), "unresolved Git checkout")
    index = admin / "index"
    _require(not present(admin / "locked") and not present(admin / "index.lock"), "busy Git registration")
    return {"ref": ref, "head": oid, "identity": _identity(checkout),
            "index": _hash(read_local_regular_file(index, WORKTREE_PASS_BYTES)) if present(index) else ""}


def _git(inventory, linked, stack, *, shared_config_only=False):
    root, common = inventory.root, inventory.root / ".git"
    admins = project_mode.linked_admins(common, include_linked=linked)
    _require(len(admins) == len(linked), "explicitly include every linked checkout")

    def scan(directory):
        inventory.remaining()
        with os.scandir(directory) as entries:
            for entry in entries:
                path = Path(entry.path)
                if path in (root / migration._CONTROL, root / _STAGE, common / "ai-task-dependencies",
                            common / ".packing-dependencies"):
                    continue
                _require(not entry.is_symlink(), "indirect Git storage")
                _require(entry.name.casefold() != "config.worktree", "per-worktree Git configuration present")
                if entry.is_dir(follow_symlinks=False):
                    scan(path)
                elif entry.name.lower().endswith((".lock", ".promisor")):
                    inventory.files[str(path.relative_to(root))] = {}

    scan(common)
    inventory.check_storage(shared_config_only=shared_config_only)
    primary = _registration(common, root, inventory.refs)
    used = {primary["ref"]}
    links = {}
    for admin in admins:
        inventory.remaining()
        path = migration_linked._location(admin)
        _require(path != root and not root.is_relative_to(path) and not path.is_relative_to(common)
                 and not any(path.is_relative_to(p) or Path(p).is_relative_to(path) for p in links)
                 and path.stat().st_dev == common.stat().st_dev, "overlapping or foreign checkout")
        if path.is_relative_to(root / ".ai-task"):
            _require(path.parent == root / ".ai-task/worktrees", "checkout overlaps the runtime")
        entry = _registration(admin, path, inventory.refs)
        if entry["ref"]:
            _require(entry["ref"] not in used, "multiple checkouts of the same branch")
            used.add(entry["ref"])
        files = (path / ".git", admin / "gitdir", admin / "commondir", admin / "HEAD")
        pointers = b"\x00".join(read_local_regular_file(p, 16384) for p in files)
        registration = {"checkout": entry["identity"], "administration": _identity(admin),
                        "registration": _hash(pointers)}
        app = path / ".ai-task"
        state = app / _STATE
        if present(app):
            _require(app.is_dir() and not app.is_symlink() and not any(
                p.name.casefold().startswith("state") and p.name not in (_STATE, "state.lock")
                for p in app.iterdir()), "ambiguous linked runtime")
            for name in _LOCKS:
                if present(app / name):
                    _take_lock(stack, app / name)
        digest = inplace_history.secondary_state(state) if present(state) else ""
        links[str(path)] = dict(entry, registration=registration, admin=admin.name, state=digest,
                                external=not path.is_relative_to(root))
    return _digest([primary, inventory.refs, _hash(read_local_regular_file(common / "config", 1024**2))]), links


def _layout(root, stack, record):
    app = root / ".ai-task"
    control = root / migration._CONTROL
    config = issuance.read_issue_config(root)
    _require(type(config.get("schema_version")) is int and config["schema_version"] == 1
             and type(config.get("worktrees_enabled")) is bool and "lifecycle_binding" not in config,
             "unsupported legacy configuration")
    _, policy = issuance.read_issue_policy(root, config.get("default_policy", "default"), detect_stacks=False)
    mode = migration_plan.legacy_directory(app, offline=True)
    config_hash = _hash(issuance._input(app / "config.toml", 1024**2))
    layout = {"mode": mode, "app": _identity(app), "config": config_hash, "policy": list(policy),
              "locks": {}, "dirs": {}}
    for name in ("runs", "cleanup"):
        path = app / name
        if present(path):
            info = require_local_metadata(path)
            _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                     and not info.st_mode & 0o022 and info.st_dev == app.stat().st_dev, "unsafe runtime directory")
        if record and not record["legacy_identity"]["dirs"][name]:
            if present(path):
                _private(path, directory=True)
            layout["dirs"][name] = None
        else:
            layout["dirs"][name] = _identity(path) if present(path) else None
    for name in _LOCKS:
        path = app / name
        saved = control / ("saved-" + path.name)
        if record and present(saved):
            stamp = _take_lock(stack, saved)
        elif record and not record["legacy_identity"]["locks"][name]:
            stamp = None
        else:
            stamp = _take_lock(stack, path) if present(path) else None
        layout["locks"][name] = stamp
    return layout


def _projection(old, history, plan):
    # Old attempts and queue entries are visible for review only. No pending
    # command or credential from the old coordinator becomes a v2 operation.
    _require(not any(key.startswith("lifecycle_") or key == "__state_base" for key in old),
             "mixed legacy and lifecycle state")
    empty = {"runs": {}, "review_queue": [], "leases": {}, "wave_checkpoints": {},
             "last_batch": [], "quota_reservations": {}, "backend_cooldowns": {}, "backend_credentials": {}}
    imported = {key: old[key] for key in empty if key in old}
    payload = dict(old, **empty)
    payload.pop("pinned_backend", None)
    payload["lifecycle_legacy"] = dict(imported, history=history, holds=history["holds"], plan_id=plan,
                                       source_sha256=history["state_sha256"], workflow=migration._WORKFLOW)
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    _require(len(raw) <= WORKTREE_PASS_BYTES, "in-place v2 state exceeds runtime limit")
    project_mode.validate_state_payload(decode_evidence(raw, max_entries=100000))
    return raw


def _inspect(root, deadline, linked, ceiling, stack, record=None):
    dependencies = root / ".git/ai-task-dependencies"
    previous = ""
    if present(dependencies) or present(root / ".git/.packing-dependencies"):
        from ai_task import dependency_retirement

        dependency_retirement.audit(root, deadline)
        previous = migration._text(dependencies / "finished")
    if record:
        _require(not present(root / _STAGE), "unexpected parallel in-place preparation")
    if not record:
        _require(not any(present(root / p) for p in (migration._ANCHOR, migration._CONTROL,
                 migration._GUARD, ".ai-task/lifecycle")), "existing migration or lifecycle markers")
    inventory = migration_plan._Inventory(root, deadline)
    layout = _layout(root, stack, record)
    git, links = _git(inventory, linked, stack, shared_config_only=True)
    origin = root / migration._CONTROL / "saved-state.json"
    if not record or not present(origin):
        origin = root / ".ai-task/state.json"
    stamp = _metadata(origin)
    raw = read_local_regular_file(origin, WORKTREE_PASS_BYTES)
    old = decode_evidence(raw, max_entries=100000, check_time=inventory.remaining)
    project_mode.validate_state_payload(old)
    history = inplace_history.inspect(root, state_path=origin, deadline=deadline)
    _require(history["state_sha256"] == _hash(raw) and stamp == _metadata(origin),
             "historical state changed during inspection")
    evidence = dict(layout, owner=migration._Downtime(root, _identity(root), _identity(root / ".git")).owner(),
                    history=_digest(history), linked=_digest(links), git=git, state=stamp, source=_hash(raw),
                    max_extra_bytes=ceiling, dependencies=previous, version="in-place-v1")
    pending = _pending_tracking(root / migration._CONTROL, evidence, record["legacy_identity"]) if record else []
    plan = _digest(evidence)
    data = _projection(old, history, plan)
    required = _OVERHEAD + len(raw) + len(data)
    free = shutil.disk_usage(root).free
    blockers = list(history["blockers"])
    remaining = _OVERHEAD if present(root / _STAGE) else required
    if (ceiling is not None and required > ceiling) or (not record and free < remaining):
        blockers.append("insufficient space for in-place state and verified recovery copy")
    _require(len(json.dumps(links, indent=2).encode()) < 48000, "too many linked receipts for transfer")
    inventory.remaining()
    report = {"source_mode": "legacy", "target_mode": "v2", "in_place": True, "plan_id": plan,
              "history": history, "holds": history["holds"], "blockers": blockers, "counts": history["counts"],
              "linked_worktrees": links, "required_bytes": required, "free_bytes": free, "max_extra_bytes": ceiling}
    return report, evidence, raw, data, pending


def _unoccupied(path, deadline):
    # Check only the file being moved. A recursive lsof would descend into
    # unrelated, possibly enormous, untouched checkout contents.
    with open_local_regular_file(path) as witness:
        result = subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-F0pf", str(path)], stdin=subprocess.DEVNULL, capture_output=True,
            env={"PATH": "/usr/bin:/bin:/usr/sbin"}, timeout=deadline.remaining(), check=False,
        )
        expected = f"p{os.getpid()}\0\nf{witness.fileno()}\0\n".encode()
        _require(result.returncode == 0 and not result.stderr and result.stdout == expected,
                 "open state or incomplete handle inspection")


def _prepare(session, plan, identity, raw, target):
    """Publish a complete, replayable control directory before touching a single live file."""
    control = session.control
    stage = session.root / _STAGE
    fresh = not present(stage)
    if fresh:
        stage.mkdir(mode=0o700)
    _private(stage, directory=True)
    record = {"phase": "copy", "owner": session.owner, "work": "in-place", "control": _identity(stage),
              "legacy_identity": identity, "plan": plan["plan_id"], "linked": plan["linked_worktrees"],
              "holds": _digest(plan["holds"]), "source": identity["source"], "target": _hash(target)}
    if fresh:
        _publish(stage / "trial-state.json", raw.decode())
        _publish(stage / "next-state.json", target.decode())
        for name in _LOCKS:
            _publish(stage / ("next-" + Path(name).name), "")
        _write_json_atomic(stage / "progress.json", record)
        _sync_directory(stage)
    # A complete interrupted preparation can be resumed. Never accumulate
    # large, unaccounted partial copies on repeated interruptions.
    _require(set(os.listdir(stage)) == {"progress.json", "trial-state.json", "next-state.json",
                                        "next-state.lock", "next-worktree-maintenance.lock"},
             "partial in-place preparation, preserve originals")
    saved = migration._text(stage / "progress.json").encode()
    _require(len(saved) < 61000 and decode_evidence(saved) == record, "invalid preparation receipt")
    for path, data in (("trial-state.json", raw), ("next-state.json", target),
                       ("next-state.lock", b""), ("next-worktree-maintenance.lock", b"")):
        file = stage / path
        _require(read_local_regular_file(file, WORKTREE_PASS_BYTES, expected=_private(file)) == data)
    session.check(session.root)
    _move(stage, control)
    session.record = record
    session.verify()


def _verify_original(session, raw, pending=()):
    control = session.control
    trial = control / "trial-state.json"
    _private(trial)
    _require(read_local_regular_file(trial, WORKTREE_PASS_BYTES) == raw, "trial restoration differs from source")
    # Read back through the normal bounded decoder as well as an exact byte comparison.
    inplace_history.read_state(trial, deadline=session.deadline)
    saved = control / "saved-state.json"
    path = saved if present(saved) else session.root / ".ai-task/state.json"
    _require(read_local_regular_file(path, WORKTREE_PASS_BYTES) == raw, "source state replaced")
    for file, observed, original in pending:
        _restore_tracking(file, observed, original)
    _require(_metadata(path) == session.record["legacy_identity"]["state"], "source state replaced")


def _install(session, target, stack):
    app = session.root / ".ai-task"
    control = session.control
    identity = session.record["legacy_identity"]
    for name in ("runs", "cleanup"):
        path = app / name
        if not present(path):
            _require(identity["dirs"][name] is None)
            path.mkdir(mode=0o700)
            _sync_directory(app)
    for name in _LOCKS:
        current = app / name
        saved = control / ("saved-" + current.name)
        pending = control / ("next-" + current.name)
        if identity["locks"][name] and not present(saved):
            _require(_metadata(current) == identity["locks"][name])
            _move(current, saved)
        if present(pending):
            _private(pending)
            _take_lock(stack, pending)
            _move(pending, current)
        else:
            _take_lock(stack, current)
        _private(current)
    state = app / _STATE
    original = control / "saved-state.json"
    pending = control / "next-state.json"
    if not present(original):
        _unoccupied(state, migration_plan._Inventory(session.root, session.deadline))
        _require(_metadata(state) == identity["state"])
        _move(state, original)
    if present(pending):
        _private(pending)
        _require(read_local_regular_file(pending, WORKTREE_PASS_BYTES) == target)
        _move(pending, state)
    _private(state)
    _require(read_local_regular_file(state, WORKTREE_PASS_BYTES) == target, "new state differs from plan")


@dataclass(frozen=True)
class _Staged(Project):
    """The journal is private until published. Its state and lock versions are already final."""

    stage: Path | None = None

    @property
    def directory(self):
        return self.stage


def _stage_journal(session):
    stage = session.control / "journal-next"
    fresh = not present(stage)
    if fresh:
        stage.mkdir(mode=0o700)
    _private(stage, directory=True)
    if not fresh:
        _require(set(os.listdir(stage)) == {"current.json", "journal.sqlite3"},
                 "incomplete in-place journal, inspect retained files")
    key = uuid.uuid4().hex if fresh else json.loads(migration._text(stage / "current.json"))["project"]
    _require(re.fullmatch("[0-9a-f]{32}", key))
    project = _Staged(session.root, session.project.common, mode="v2", epoch=1, generation=2,
                      project_id=key, stage=stage)
    if fresh:
        os.close(os.open(project.database, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    binding = project_mode._binding(project, project.project_id, 1, 2)
    if fresh:
        _initialize_database(project, binding)
        _publish(stage / "current.json", binding)
        _sync_directory(session.control)
    _require(set(os.listdir(stage)) == {"current.json", "journal.sqlite3"}
             and migration._text(stage / "current.json") == binding, "incomplete in-place journal")
    with migration_shadow._read_database(replace(project, binding=binding), session.deadline) as (db, _):
        migration_shadow._check_tables(db, 0)
    session.save("prepared", binding=binding, journal=stage.name)


def _publish_journal(session):
    record = session.record
    if record["phase"] == "prepared":
        session.publish(session.root / migration._ANCHOR, session.anchor())
        session.save("switching")
    _require(session.record["phase"] == "switching" and record["journal"] == "journal-next")
    staged = session.control / record["journal"]
    if present(staged):
        _private(staged, directory=True)
        _require(_identity(staged) == json.loads(record["binding"])["storage"], "staged journal changed")
        _move(staged, session.project.directory)
    session.publish(session.project.guard, record["binding"])
    session.verify()
    actual = project_mode.resolve_project(session.root, strict_registration=True)
    _require(actual.binding == record["binding"])
    with migration_shadow._read_database(actual, session.deadline) as (db, current):
        migration_shadow._check_tables(db, 0)
        _require(not current["runs"] and current["lifecycle_legacy"]["plan_id"] == record["plan"])
    return actual


def _match(record, plan_id, linked, ceiling):
    evidence = record["legacy_identity"]
    _require(record["work"] == "in-place" and record["plan"] == _digest(evidence) == plan_id
             and evidence["max_extra_bytes"] == ceiling and tuple(sorted(record["linked"])) == linked
             and evidence["source"] == record["source"] and evidence["linked"] == _digest(record["linked"]),
             "repeat the original in-place migration with its exact linked checkouts and space limit")


def _apply(session, plan_id, linked, ceiling):
    root, deadline = session.root, session.deadline
    record = session.record
    if record:
        _match(record, plan_id, linked, ceiling)
        if record["phase"] == migration._ACTIVE:
            _require(migration.active_binding(session.project) == record["binding"])
            raw = read_local_regular_file(session.control / "saved-state.json", WORKTREE_PASS_BYTES)
            _require(_hash(raw) == record["source"], "saved state changed")
            _verify_original(session, raw)
            project = project_mode.resolve_project(root, strict_registration=True)
            _require(project.binding == record["binding"])
            from ai_task import dependency_retirement, inplace_access

            inplace_access.inspect(project, deadline=deadline)
            dependency_retirement.audit(root, deadline)
            return project
        _require(record["phase"] in {"copy", "prepared", "switching"})
    with ExitStack() as stack:
        plan, identity, raw, target, pending = _inspect(root, deadline, linked, ceiling, stack, record)
        _require(plan_id == plan["plan_id"] and not plan["blockers"], "blocked or stale in-place plan")
        if not record:
            _unoccupied(root / ".ai-task/state.json", migration_plan._Inventory(root, deadline))
            _prepare(session, plan, identity, raw, target)
            record = session.record
        _require(record["target"] == _hash(target) and record["holds"] == _digest(plan["holds"]))
        _verify_original(session, raw, pending)
        session.verify()
        _install(session, target, stack)
        if record["phase"] == "copy":
            _stage_journal(session)
        actual = _publish_journal(session)
    # Live state now references only the transferred metadata. Before issuing
    # any work, confirm the original, every registration and the history again.
    with ExitStack() as stack:
        checked, _, _, _, pending = _inspect(root, deadline, linked, ceiling, stack, session.record)
        _require(checked["plan_id"] == plan_id and not checked["blockers"], "migration inputs changed")
        for name in _LOCKS:
            _take_lock(stack, root / ".ai-task" / name)
        _require(read_local_regular_file(root / ".ai-task/state.json", WORKTREE_PASS_BYTES) == target)
        _verify_original(session, raw, pending)
        _require(project_mode.resolve_project(root, strict_registration=True) == actual)
        session.save(migration._ACTIVE, active_directory=_identity(root / ".ai-task"))
    return actual


def execute(root, args, linked, deadline):
    ceiling = args.max_extra_bytes
    _require(ceiling is None or ceiling >= 0, "negative space limit")
    if args.plan:
        try:
            _require(not present(root / _STAGE), "incomplete in-place preparation, inspect the original plan")
            with ExitStack() as stack:
                report, *_ = _inspect(root, deadline, linked, ceiling, stack)
                return report
        except LifecycleError as exc:
            reason = str(exc)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
                OverflowError, subprocess.SubprocessError, SystemExit):
            reason = "cannot verify in-place transfer, inspect legacy metadata"
        return {"source_mode": "legacy", "target_mode": "v2", "in_place": True, "blockers": [reason],
                "holds": [], "plan_id": None, "required_bytes": None}
    _require(re.fullmatch("[0-9a-f]{64}", args.apply or ""), "exact in-place plan required")
    with migration._locked(root, deadline=deadline, offline=True) as session:
        project = _apply(session, args.apply, linked, ceiling)
        return dict(v2_commands._identity(project), phase=session.record["phase"], plan_id=args.apply)
