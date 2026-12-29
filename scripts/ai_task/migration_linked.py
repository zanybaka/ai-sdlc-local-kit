"""Read-only admission and independent restores of explicitly named legacy checkouts."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path

from ai_task import migration_copy, project_mode
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.project_mode import LifecycleError, present
from ai_task.resource_journal import canonical_json


def _check(condition, reason="unverified linked checkout, preserve all copies"):
    if not condition:
        raise LifecycleError(reason)


def _digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def empty_state(path: Path) -> str:
    """A second project or any nonempty/unknown field must still block migration."""
    info = project_mode.require_local_metadata(path)
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not path.parent.is_symlink())
    raw = read_local_regular_file(path, 16384, expected=info)
    state = decode_evidence(raw)
    project_mode.validate_state_payload(state)
    for key, value in state.items():
        if key == "schema_version":
            continue
        if key in {"created_at", "updated_at"} and isinstance(value, str):
            continue
        if key in {"last_batch", "review_queue"} and value == []:
            continue
        if key in {"runs", "backend_cooldowns", "backend_credentials", "quota_reservations",
                   "leases", "wave_checkpoints", "run_timing"} and value == {}:
            continue
        raise LifecycleError("nonempty or unrecognized secondary state, preserve both journals")
    return hashlib.sha256(raw).hexdigest()


def _location(admin):
    path = project_mode._pointer(admin / "gitdir").parent
    _check(not present(admin / "locked") and not present(admin / "config.worktree")
           and read_local_regular_file(admin / "commondir", 16384).strip() == b"../.."
           and project_mode._pointer(path / ".git", "gitdir: ") == admin)
    return path


def _head(raw):
    # Git accepts whitespace after "ref:" that a literal comparison would
    # miss. Only compare canonical local ref names or detached object IDs.
    _check(re.fullmatch(rb"(?:ref: refs/heads/[^\x00-\x20\x7f]+|[a-f0-9]{40}(?:[a-f0-9]{24})?)\n?", raw),
           "noncanonical Git HEAD, preserve linked worktrees")
    return raw.removesuffix(b"\n").decode()


def inspect(inventory, admins):
    """All registrations were matched to the exact operator list before this call."""
    root = inventory.root
    primary = _head(inventory.read(".git/HEAD"))
    links = {}
    extra = 0
    device = root.stat().st_dev
    for admin in admins:
        inventory.remaining()
        path = _location(admin)
        _check(path != root and not root.is_relative_to(path) and not path.is_relative_to(root / ".git")
               and not any(path.is_relative_to(other) or Path(other).is_relative_to(path) for other in links),
               "overlapping linked worktrees")
        external = not path.is_relative_to(root)
        state = path / ".ai-task/state.json"
        digest = empty_state(state) if present(state) else ""
        _check(path.stat().st_dev == device, "linked checkout on a different filesystem")
        if external:
            files = migration_copy.manifest(path, deadline=inventory.deadline, skip_control=False)
            _check(not any(p.lower().endswith("/.git") for p in files), "nested external checkout")
            extra += migration_copy.required_bytes(files)
            inventory.counts["files"] += sum(row["kind"] == "file" for row in files.values())
            inventory.counts["directories"] += sum(row["kind"] == "dir" for row in files.values())
        else:
            rel = path.relative_to(root)
            if rel.parts[0].casefold() == ".ai-task":
                _check(rel.parts[:2] == (".ai-task", "worktrees") and len(rel.parts) == 3,
                       "unsupported nested worktree location")
            prefix = rel.as_posix() + "/"
            files = {k[len(prefix):]: v for k, v in inventory.files.items() if k.startswith(prefix)}
        _check(".git" in files and files.get(".ai-task/state.json", {}).get("sha256", "") == digest)
        _check(not any(name.count("/") == 1 and name.casefold().startswith(".ai-task/state")
                       and name not in {".ai-task/state.json", ".ai-task/state.lock"} for name in files),
               "alternate linked state requires inspection")
        type(inventory)(path, inventory.deadline, files=files).check_locks()
        head = _head(inventory.read(f".git/worktrees/{admin.name}/HEAD"))
        if head.startswith("ref: refs/heads/"):
            ref = head[5:]
            oid = inventory.refs.get(ref)
            _check(oid and primary != head and not any(other["ref"] == ref for other in links.values()),
                   "ambiguous or missing linked worktree branch")
        else:
            ref, oid = "", head
        _check(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid))
        links[str(path)] = {
            "admin": admin.name, "external": external, "state": digest, "digest": _digest(files),
            "identity": project_mode._identity(path), "mode": stat.S_IMODE(path.stat().st_mode),
            "ref": ref, "head": oid,
        }
    # Reserve room for the rest of the 64 KiB progress record, including
    # indentation. Fail before publishing a record its reader cannot open.
    encoded = json.dumps({"linked": links}, ensure_ascii=False, indent=2).encode()
    _check(len(encoded) < 48000, "linked worktree evidence exceeds receipt limit")
    decode_evidence(encoded, max_entries=8000)
    return links, extra


def _backup(control, path):
    return control / ("external-" + hashlib.sha256(os.fsencode(path)).hexdigest())


def _files(path: Path, row, deadline, budget=None):
    files = migration_copy.manifest(path, deadline=deadline, skip_control=False, budget=budget)
    _check(_digest(files) == row["digest"], "linked checkout changed, preserve all copies")
    return files


def _live(path, row, deadline, budget=None):
    _check(project_mode._identity(path) == row["identity"] and stat.S_IMODE(path.stat().st_mode) == row["mode"],
           "linked checkout replaced")
    return _files(path, row, deadline, budget)


def copy_and_restore(session):
    """Read HEAD and staged versions via the restored administration directory.

    The exact copies keep the original .git pointers as evidence. Never follow
    them from the restore, or Git would silently open the original index.
    """
    from ai_task.migration_plan import _Inventory

    source = _Inventory(session.root, session.deadline)
    trial = _Inventory(session.control / "legacy.restore", session.deadline)
    for name, row in session.record.get("linked", {}).items():
        path = Path(name)
        if row["external"]:
            backup = _backup(session.control, path)
            migration_copy.copy_verified(path, backup, _live(path, row, session.deadline),
                                         deadline=session.deadline, skip_control=False)
            restore = backup.with_name(backup.name + ".restore")
        else:
            restore = trial.root / path.relative_to(session.root)
        _files(restore, row, session.deadline)
        admin = Path(".git/worktrees") / row["admin"]
        _check(_location(session.root / admin) == path)
        for command in (("rev-parse", "--verify", "HEAD^{commit}"), ("ls-files", "--stage", "-z")):
            before = source.git(f"--git-dir={session.root / admin}", f"--work-tree={path}", *command)
            after = trial.git(f"--git-dir={trial.root / admin}", f"--work-tree={restore}", *command)
            _check(before == after, "restored linked Git reader disagrees")
            if command[0] == "rev-parse":
                _check(after.strip().decode() == row["head"])


def check_external(session, *, live):
    for name, row in session.record.get("linked", {}).items():
        if row["external"]:
            path = Path(name)
            backup = _backup(session.control, path)
            if live:
                _live(path, row, session.deadline)
            for copy in (backup, backup.with_name(backup.name + ".restore")):
                project_mode._private(copy, directory=True)
                _files(copy, row, session.deadline)


def audit(root, backup, links, current_packets, budget: migration_copy.ScanBudget, *, retired, current_companions):
    """Match only known imported objects, leaving unclassified data to the normal audit."""
    from ai_task import migration_plan
    from ai_task.maintenance_budget import charge_git, charge_metadata

    paths, refs, admins, external = {}, {}, {}, []
    historical = backup.files
    live = migration_plan._Inventory(root, backup.deadline)

    def retain(relative, kind):
        backup.remaining()
        path = root / relative
        _check(path.resolve(strict=True) == path and path.is_relative_to(root) and path != root,
               "invalid retained legacy path")
        expected = historical[relative]
        info = path.lstat()
        _check(stat.S_IMODE(info.st_mode) == expected["mode"], "legacy permissions changed")
        if expected["kind"] == "dir":
            prefix = relative + "/"
            files = {k[len(prefix):]: v for k, v in historical.items() if k.startswith(prefix)}
            _check(migration_copy.manifest(path, deadline=backup.deadline, skip_control=False, budget=budget) == files,
                   f"retained legacy directory changed: {relative}")
        else:
            budget.debit()
            budget.payload(info.st_size)
            data = read_local_regular_file(path, project_mode.WORKTREE_PASS_BYTES, expected=info)
            _check(hashlib.sha256(data).hexdigest() == expected["sha256"], f"legacy file changed: {relative}")
        if kind:
            paths[relative] = kind

    for key in (migration_plan._OUTPUTS, migration_plan._ARCHIVES):
        if key in historical:
            retain(key, "registry")
    for group, output in backup.registry(migration_plan._OUTPUTS).items():
        receipt = output.get("current_receipt")
        if receipt is not None and (group, receipt["path"]) not in current_companions:
            _check(historical[receipt["path"]]["sha256"] == receipt["sha256"], "legacy receipt changed")
            retain(receipt["path"], "receipt")
        for path in output["generations"]:
            if path not in retired.get("outputs", ()):
                retain(path, "project-output")
    for path in backup.registry(migration_plan._ARCHIVES):
        retain(path, "archive")
    for rid, run in backup.record(migration_plan._STATE)["runs"].items():
        for rel, kind in ((f".ai-task/runs/{rid}", "run"), (f".ai-task/packets/{run['task_id']}.md", "packet")):
            # A current, independently verified task packet owns this live
            # path. The historical bytes remain covered by all three copies.
            if kind == "packet" and rel in current_packets:
                continue
            if rel in historical and rel not in paths:
                retain(rel, kind)
        # retain() has matched the entire live run against the verified
        # backup. Derive the expected ref from that backup even if the live
        # ref has since disappeared. The inventory compares both directions.
        guard = run.get("scope_guard", {})
        manifest = f".ai-task/runs/{rid}/input-snapshot.json"
        if manifest in historical or "snapshot_manifest" in guard or "snapshot_tree" in guard:
            _check(guard.get("snapshot_manifest") == manifest and manifest in historical,
                   "unbound historical snapshot")
            budget.debit()
            budget.payload(historical[manifest]["size"])
            snapshot = backup.record(manifest)
            ref = f"refs/ai-task/snapshots/{rid}/scope-pre"
            _check(snapshot["run_id"] == rid and snapshot["ref"] == ref and snapshot["kind"] == "scope-pre"
                   and snapshot["tree"] == guard.get("snapshot_tree"), "historical snapshot changed")
            refs[ref] = snapshot["tree"]

    if links:
        charge_git()
        raw = live.git("for-each-ref", "--format=%(refname) %(objectname) %(symref)", "refs/heads")
        charge_metadata(len(raw))
        current = {name: oid for line in raw.splitlines() for name, oid, sym in [os.fsdecode(line).split(" ", 2)]
                   if not sym}
        primary = _head(read_local_regular_file(root / ".git/HEAD", 16384))
        registered = set(project_mode.linked_admins(root / ".git"))
        for name, row in links.items():
            path = Path(name)
            admin = root / ".git/worktrees" / row["admin"]
            if name in retired.get("trees", ()):
                _check(admin not in registered and row["ref"] and current.get(row["ref"]) == row["head"],
                       "retired historical branch changed")
                refs[row["ref"]] = row["head"]
                continue
            _check(admin in registered and _location(admin) == path, "historical Git registration changed")
            retain(admin.relative_to(root).as_posix(), None)
            if row["external"]:
                _live(path, row, backup.deadline, budget)
                original = _backup(backup.root.parent.parent if retired else backup.root.parent, path)
                for copy in ((original,) if retired else (original, original.with_name(original.name + ".restore"))):
                    project_mode._private(copy, directory=True)
                    _files(copy, row, backup.deadline, budget)
                external.append(name)
            else:
                rel = path.relative_to(root).as_posix()
                retain(rel, "worktree" if rel.startswith(".ai-task/worktrees/") else None)
            ref = row["ref"]
            admins[row["admin"]] = ref or None
            if ref:
                _check(primary != "ref: " + ref and current.get(ref) == row["head"],
                       "historical branch changed")
                if ref.startswith("refs/heads/ai-task/"):
                    refs[ref] = row["head"]
    return {"paths": paths, "refs": refs, "admins": admins, "external": external}
