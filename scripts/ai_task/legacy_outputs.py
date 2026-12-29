
from __future__ import annotations

import os
import re
import stat
import time
from pathlib import Path

from ai_task import (
    migration,
    migration_copy,
    migration_linked,
    migration_plan,
    project_mode,
    project_outputs,
    tree_archive,
    wave_retirement,
)
from ai_task.artifacts import _safe_path, _timestamp
from ai_task.generation_guard import _keep_ignored
from ai_task.issuance import _check, read_issue_config
from ai_task.project_mode import LifecycleError
from ai_task.publication import _relative
from ai_task.resource_journal import Journal, canonical_json

_UNAVAILABLE = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError)


def _verify(project, record, backup, deadline):
    migration_copy._check(deadline)
    _check(project.mode == "v2" and project.generation == 2 and not project.profiled
           and record["binding"] == project.binding
           and canonical_json(migration._active_record(project)) == canonical_json(record)
           and backup.root == project.root / migration._CONTROL / "legacy"
           and migration._digest(backup.files) == record["source"], "unverified legacy backup")


def _below(files, name):
    prefix = name + "/"
    return {k[len(prefix):]: v for k, v in files.items() if k.startswith(prefix)}


def _tree(path, files, mode, deadline, *, published=None):
    info = path.lstat()
    identity = project_outputs._directory_identity(info)
    _check(stat.S_IMODE(info.st_mode) == mode and path.resolve(strict=True) == path,
           "legacy root changed")
    _check(migration_copy.manifest(path, deadline=deadline, skip_control=False) == files,
           "legacy contents changed")
    if published is not None:
        # The registry loses subsecond ordering. A change in the publication
        # second may already be a user's edit before the migration snapshot.
        stamp = _timestamp(published)
        start = int(stamp.timestamp()) * 10**9
        _check(stamp.microsecond == 0 and 0 < start <= time.time_ns(), "invalid legacy publication time")
        versions = {}
        for name in (".", *files):
            migration_copy._check(deadline)
            entry = (path / name).lstat()
            # Returning the original directory from quarantine changes only
            # its ctime. All children retain both timestamps.
            times = [entry.st_mtime_ns]
            if name != ".":
                times.append(entry.st_ctime_ns)
            _check(max(times) < start, "legacy generation changed during or after publication")
            versions[name] = [entry.st_dev, entry.st_ino, entry.st_mode, entry.st_size, *times]
    witness = next((name for name, row in files.items() if row["kind"] == "file"), None)
    _check(witness, "no regular file to verify idle directory")
    wave_retirement.check_handles(path, witness, deadline)
    migration_copy._same(info, path.lstat())
    item = {"path": str(path), "files": files, "identity": identity}
    if published is not None:
        item["version"] = migration._digest(versions)
    return item


def temporary(project, record, backup, deadline):
    """Match the exact restore targets created by migration_copy and the displaced app."""
    try:
        _verify(project, record, backup, deadline)
        control = backup.root.parent
        work = control / record["work"]
        _check(re.fullmatch("[0-9a-f]{32}", record["work"]), "invalid migration stage")
        project_mode._private(work, directory=True)
        app = _below(backup.files, ".ai-task")
        copies = [
            _tree(control / "legacy.restore", backup.files, 0o700, deadline),
            _tree(control / "saved-legacy", app, backup.files[".ai-task"]["mode"], deadline),
            _tree(work / ".ai-task.restore", app, 0o700, deadline),
        ]
        for name, row in record.get("linked", {}).items():
            if row["external"]:
                source = migration_linked._backup(control, Path(name))
                project_mode._private(source, directory=True)
                files = migration_linked._files(source, row, deadline)
                copies.append(_tree(source.with_name(source.name + ".restore"), files, 0o700, deadline))
        return copies
    except _UNAVAILABLE as exc:
        raise LifecycleError("unverified migration copies") from exc


def _claims(project, record, backup, deadline, *, in_place=False):
    root = project.root
    tree_archive.reject_unsafe_git(root, deadline=deadline, allow_shared=in_place)
    live = migration_plan._Inventory(root, deadline)
    claims = set()
    for repo in ((live,) if in_place else (live, backup)):
        for command in (("ls-files", "-z"), ("ls-tree", "-r", "--name-only", "-z", "HEAD")):
            claims.update(os.fsdecode(name) for name in repo.git(*command).split(b"\0") if name)
    for name in record.get("linked", {}):
        if Path(name).is_relative_to(root):
            claims.add(Path(name).relative_to(root).as_posix())
    claims.update(backup.registry(migration_plan._ARTIFACTS))
    for row in backup.registry(migration_plan._ARCHIVES).values():
        claims.update(row.get("owner_links", []))
    store = Journal(root)
    _check(store.project == project, "project changed")
    with store._transaction(write=False, deadline=deadline) as db:
        claims.update(row[0] for row in db.execute("SELECT path FROM resources WHERE status!='released'"))
        for source, manifest in db.execute("""SELECT json_extract(policy,'$.source'), json_extract(policy,'$.manifest')
                                              FROM resources WHERE kind IN ('project-output','artifact')"""):
            claims.update((_relative(source).as_posix(), _relative(manifest).as_posix()))
    return {Path(migration_copy._key(name)) for name in claims}


def _group(root, settings, name, output, backup, deadline):
    config = project_outputs._config(root, settings, name)
    spec = settings["project_outputs"]["outputs"][name]
    _check(settings["project_outputs"].get("enabled") is True
           and set(spec) <= {"root", "producer", "keep_generations", "reproducible",
                             "receipt_path", "receipt_generation_field"}
           and spec.get("keep_generations") == config["keep"] and spec.get("reproducible", True) is True,
           "missing or disabled legacy rotation policy")
    current = output["current_target"]
    rows = output["generations"]
    _check(set(output) - {"current_receipt"} == {"producer", "root", "current_target", "generations",
                                                  "next_sequence", "updated_at"}, "unknown output metadata")
    project_outputs._require_current_generation(root, config, output, current)
    receipt = (project_outputs._read_companion_receipt(root, config, current, strict=True)
               if config["receipt_path"] else None)
    _check(canonical_json(output.get("current_receipt")) == canonical_json(receipt),
           "unverified legacy companion receipt")
    sequences = set()
    aliases = set()
    for path, row in rows.items():
        migration_copy._check(deadline)
        key = migration_copy._key(path)
        _check(_relative(path).parent.as_posix() == config["root"] and ".ai-task" not in key.split("/")
               and key not in aliases
               and set(row) - ({"cleanup"} if backup is None and path != current else set())
               == {"directory_identity", "published_at", "sequence", "protected_evidence"}
               and isinstance(row["published_at"], str) and isinstance(row["protected_evidence"], list)
               and type(row["sequence"]) is int
               and row["sequence"] > 0 and row["sequence"] not in sequences, "ambiguous legacy publication")
        sequences.add(row["sequence"])
        aliases.add(key)
    _check(type(output["next_sequence"]) is int and output["next_sequence"] == max(sequences) + 1
           and rows[current]["sequence"] == max(sequences), "ambiguous current output")
    kept = sorted(rows, key=lambda p: rows[p]["sequence"], reverse=True)[:config["keep"]]
    for path in kept:
        target = project_outputs._generation_path(root, config, path)
        project_outputs._require_published_directory(target, rows[path])
        if backup is None:  # Retained in place. No authority to remove a kept generation.
            _check("cleanup" not in rows[path], "retained generation has interrupted cleanup")
            continue
        _check(stat.S_IMODE(target.lstat().st_mode) == backup.files[path]["mode"]
               and migration_copy.manifest(target, deadline=deadline, skip_control=False) == _below(backup.files, path),
               "retained generation changed")
    return config, kept, "reproducible" in spec


def _candidate(root, settings, config, path, row, backup, claims, deadline, explicit):
    _keep_ignored(settings, {"path": path})
    target = project_outputs._generation_path(root, config, path)
    project_outputs._require_published_directory(target, row)
    key = Path(migration_copy._key(path))
    _check(not any(other.is_relative_to(key) or key.is_relative_to(other) for other in claims),
           "Git, another resource or a producer input owns this path")
    if not explicit:
        # Older declarations identified reproducible ignored generations
        # through publication and rotation policy before the flag existed.
        for repo in (backup, migration_plan._Inventory(root, deadline)):
            _check(repo.git("check-ignore", "--", path) != b"", "legacy output is not ignored")
    files = _below(backup.files, path)
    _check(not any({".git", ".ai-task"}.intersection(name.casefold().split("/")) for name in files),
           "protected project metadata")
    return _tree(target, files, backup.files[path]["mode"], deadline, published=row["published_at"])


def candidates(project, record, backup, deadline, *, _target=None):
    """Require the original publication, current policy and unchanged recoverable bytes."""
    try:
        _verify(project, record, backup, deadline)
        registry = backup.registry(migration_plan._OUTPUTS)
        if not registry:
            return [], []
        _check(set(backup.record(migration_plan._OUTPUTS)) == {"version", "outputs"},
               "unknown legacy registry metadata")
        root = project.root
        live = migration_plan._Inventory(root, deadline, files=backup.files)
        for key in (migration_plan._OUTPUTS, ".ai-task/config.toml"):
            _safe_path(root, key)
            live.read(key)
        name = read_issue_config(root).get("default_policy", "default")
        live.read(f".ai-task/policies/{name}.toml")
        settings = live.check_config()
        claims = _claims(project, record, backup, deadline)
        eligible, held = [], []
        for name, output in registry.items():
            try:
                config, kept, explicit = _group(root, settings, name, output, backup, deadline)
            except (LifecycleError, *_UNAVAILABLE) as exc:
                held.extend({"path": str(root / path), "reason": str(exc)} for path in output["generations"])
                continue
            for path, row in output["generations"].items():
                migration_copy._check(deadline)
                if _target is not None and str(root / path) != _target:
                    continue
                if path in kept or row["protected_evidence"]:
                    reason = project_outputs._protected_generation_reason(path == output["current_target"],
                                                                        row["protected_evidence"])
                else:
                    try:
                        eligible.append(_candidate(root, settings, config, path, row, backup, claims, deadline, explicit))
                        continue
                    except (LifecycleError, *_UNAVAILABLE) as exc:
                        reason = str(exc)
                held.append({"path": str(root / path), "reason": reason})
        migration_copy._check(deadline)
        return eligible, held
    except _UNAVAILABLE as exc:
        raise LifecycleError("unverified legacy publication") from exc


def recheck(project, record, backup, candidate, deadline):
    _check(isinstance(candidate, dict) and isinstance(candidate.get("path"), str), "invalid legacy candidate")
    eligible, _ = candidates(project, record, backup, deadline, _target=candidate["path"])
    _check(any(canonical_json(item) == canonical_json(candidate) for item in eligible),
           "legacy output changed or protected")
