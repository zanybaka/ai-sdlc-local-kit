"""Offline, one generation per confirmed plan. Never edit the original publication registry."""

from __future__ import annotations

import os
import re
import stat
import time
from itertools import pairwise
from pathlib import Path

from ai_task import (
    inplace_access,
    inplace_history,
    issuance,
    legacy_outputs,
    legacy_reserve,
    legacy_retirement,
    migration,
    migration_copy,
    migration_plan,
    project_outputs,
    wave_retirement,
)
from ai_task.artifacts import _safe_path, _timestamp
from ai_task.generation_guard import _keep_ignored
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.migration import _digest, _move, _require
from ai_task.project_mode import LifecycleError, _identity, _private, present
from ai_task.publication import _relative
from ai_task.resource_journal import _publish, _sync_directory, canonical_json

_BASE = "output-retirements"
_FINDER = ".DS_Store"
_ERRORS = (LifecycleError, OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError)


def _base(project):
    return project.root / migration._CONTROL / _BASE


def _packing(project, key):
    # A failed trial belongs only to its generation. Never overwrite another trial.
    return _base(project) / ("packing-" + _digest(key))


def _registry(root, deadline):
    inventory = migration_plan._Inventory(root, deadline)
    for name in (migration_plan._OUTPUTS, migration_plan._ARTIFACTS, migration_plan._ARCHIVES):
        if present(root / name):
            raw = inplace_history._raw(root / name)
            inventory.files[name] = {"kind": "file", "sha256": issuance._hash(raw)}
    registry = inventory.registry(migration_plan._OUTPUTS)
    _require(registry and set(inventory.record(migration_plan._OUTPUTS)) == {"version", "outputs"},
             "missing or ambiguous legacy output registry")
    return inventory, registry


def _context(store, record, deadline):
    project, root = store.project, store.project.root
    state = legacy_retirement._idle(store, deadline)
    control = root / migration._CONTROL
    trial = control / "trial-state.json"
    _require(issuance._hash(read_local_regular_file(trial, migration_plan.WORKTREE_PASS_BYTES,
                                                     expected=_private(trial))) == record["source"],
             "legacy trial recovery changed")
    summary = inplace_access.inspect(project, deadline=deadline)
    _require(summary and not summary["dispatch_blockers"], "ambiguous in-place history")
    policy = issuance.read_issue_config(root).get("default_policy", "default")
    settings, identity = issuance.read_issue_policy(root, policy, detect_stacks=False)
    inventory, registry = _registry(root, deadline)
    claims = legacy_outputs._claims(project, record, inventory, deadline, in_place=True)
    _require(not present(project.common / "index.lock") and not present(project.common / "config.lock"),
             "Git metadata busy")
    context = {"migration": record["plan"], "binding": project.binding, "state": state,
               "policy": list(identity), "history": summary["digest"],
               "head": legacy_retirement.backup_head(root, deadline),
               "git": issuance._hash(issuance._input(project.common / "config", 1024**2)),
               "claims": _digest(sorted(map(str, claims)))}
    return context, settings, inventory, registry, claims


def _finder(path, budget=None):
    item = path / _FINDER
    if not present(item):
        return None
    info = budget.watch(item) if budget else item.lstat()
    if budget:
        budget.payload(info.st_size)
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unverified Finder entry")
    return [*migration_copy._fingerprint(info),
            issuance._hash(read_local_regular_file(item, 16 * 1024**2, expected=info))]


def _scan(path, deadline, budget=None):
    with migration_copy._guard(), migration_copy._directory(path, deadline) as fd:
        files = migration_copy._scan(fd, deadline, False, retain_finder=True, budget=budget)
        gid, provenance = migration_copy._metadata(fd)
        _require(len(files) <= 20000, "oversized legacy generation")
        versions = {}
        for name in files:
            migration_copy._check(deadline)
            _require(not {".git", ".ai-task"}.intersection(name.casefold().split("/")),
                     "protected project metadata")
            st = budget.watch(path / name) if budget else (path / name).lstat()
            versions[name] = list(migration_copy._fingerprint(st))
        return files, versions, [gid, provenance.hex()]


def _current(root, output, deadline, budget=None):
    """Preserve the exact nonempty head. Some producers also bind each file in their receipt."""
    key = output["current_target"]
    target = root / _relative(key)
    project_outputs._require_published_directory(target, output["generations"][key])
    receipt = output["current_receipt"]
    companion = root / _relative(receipt["path"])
    if budget:
        budget.watch(companion)
        budget.watch(target)
    raw = read_local_regular_file(companion, project_outputs._MAX_RECEIPT_BYTES)
    _require(issuance._hash(raw) == receipt["sha256"], "current producer receipt changed")
    value = decode_evidence(raw)
    files, versions, metadata = _scan(target, deadline, budget)
    _require(any(item["size"] for item in files.values()), "current generation has no payload")
    if {"inputs", "outputs", "state"}.intersection(value):
        _require(value.get("state") == "ready", "current producer receipt is not ready")
    if {"inputs", "outputs"}.intersection(value):
        for section in ("inputs", "outputs"):
            rows = value.get(section)
            _require(isinstance(rows, list) and rows, "incomplete current producer manifest")
            declared = {}
            for row in rows:
                migration_copy._check(deadline)
                _require(isinstance(row, dict) and set(row) == {"path", "sha256"},
                         "invalid current producer manifest")
                name = (Path(section) / _relative(row["path"])).as_posix()
                _require(name not in declared, "duplicate current producer file")
                declared[name] = row["sha256"]
            observed = {name: item["sha256"] for name, item in files.items()
                        if name.startswith(section + "/") and item["kind"] == "file"}
            _require(declared == observed, f"current {section} differ from producer hashes")
    return _digest([files, versions, metadata, _finder(target, budget), migration_copy._fingerprint(target.lstat())])


def _cursor(key, row):
    cursor = row.get("cleanup")
    _require(isinstance(cursor, dict) and set(cursor) == {"version", "stack", "blocked"}
             and cursor["version"] == 2 and cursor["blocked"] == [], "missing or blocked cleanup receipt")
    stack = cursor["stack"]
    _require(isinstance(stack, list) and 1 <= len(stack) <= 64 and stack[0] == key
             and all(_relative(b).parent == _relative(a) for a, b in pairwise(stack)),
             "ambiguous cleanup receipt")


def _candidate(project, settings, inventory, config, claims, key, row, reviewed):
    root, deadline = project.root, inventory.deadline
    _cursor(key, row)
    _keep_ignored(settings, {"path": key})
    path = project_outputs._generation_path(root, config, key)
    project_outputs._require_published_directory(path, row)
    canonical = Path(migration_copy._key(key))
    _require(not any(c.is_relative_to(canonical) or canonical.is_relative_to(c) for c in claims),
             "generation claimed by Git or another resource")
    _require(inventory.git("check-ignore", "--", key), "legacy generation is not ignored")
    identity = _identity(path)
    with migration_copy._directory(project.root / migration._CONTROL, deadline) as control:
        expected = migration_copy._metadata(control)
    with migration_copy._directory(path, deadline) as source:
        _require(migration_copy._metadata(source) == expected, "different recovery group or OS provenance")
    files, versions, metadata = _scan(path, deadline)
    witness = next((name for name, item in files.items() if item["kind"] == "file"), None)
    _require(witness, "no remaining file to verify idle generation")
    stamp = _timestamp(row["published_at"])
    start = int(stamp.timestamp()) * 10**9
    _require(stamp.microsecond == 0 and 0 < start <= time.time_ns(), "invalid publication timestamp")
    # The producer registered the root identity. Its cleanup and the retained
    # Finder file can update that root's times. No such proof covers subtrees.
    same_second = {"file": 0, "dir": 0}
    for name, entry in files.items():
        _, _, _, _, _, changed, modified, *_ = versions[name]
        _require(max(changed, modified) < start + 10**9, f"{entry['kind']} changed after publication: {name}")
        same_second[entry["kind"]] += int(max(changed, modified) >= start)
    _require(not any(same_second.values()) or reviewed, "data in publication second needs explicit timestamp review")
    legacy_retirement._removable(path, files)
    wave_retirement.check_handles(path, witness, deadline)
    project_outputs._require_published_directory(path, row)
    return {"path": key, "identity": identity, "mode": stat.S_IMODE(path.stat().st_mode),
            "metadata": metadata, "versions": versions, "finder": _finder(path),
            "same_second": same_second["file"], "same_second_dirs": same_second["dir"], "source": _digest(files),
            "size": sum(item["size"] for item in files.values())}, files


def _target(root, plan, registry):
    path = _relative(plan["path"])
    output = registry[plan["name"]]
    _require(path.parent.as_posix() == output["root"] and path.parts[0].casefold() != ".ai-task"
             and plan["path"] != output["current_target"]
             and output["generations"][plan["path"]]["protected_evidence"] == [],
             "retirement path no longer authorized")
    _cursor(plan["path"], output["generations"][plan["path"]])
    target = root / path
    _require(target.parent.resolve(strict=True) == target.parent, "indirect generation parent")
    return target


def _retained(target, plan, budget=None):
    if not plan["finder"]:
        _require(not present(target), "removed generation reappeared")
    else:
        _require(_identity(target) == plan["identity"] and os.listdir(target) == [_FINDER]
                 and _finder(target, budget) == plan["finder"], "retained generation changed")


def _completed(project, record, registry, deadline, *, budget=None, restore=None, heads=None):
    base = _base(project)
    finished, verified = set(), []
    if heads is None:
        heads = {}
    if not present(base):
        return finished
    _private(base, directory=True)
    for folder in sorted(base.iterdir()):
        migration_copy._check(deadline)
        if re.fullmatch("packing-[0-9a-f]{64}", folder.name):
            _private(folder, directory=True)
            if budget:
                budget.problem("unfinished output packing, retain originals")
            continue
        if folder.name == "pending" and budget is None and restore is None:
            continue
        _require(re.fullmatch("[0-9a-f]{64}", folder.name), "unconfirmed legacy output retirement")
        plan = legacy_retirement._read(folder, record, folder.name)
        _require(set(os.listdir(folder)) == legacy_retirement._FILES, "unfinished legacy retirement")
        target = _target(project.root, plan, registry)
        _require(plan["path"] not in finished, "duplicate retirement receipt")
        if budget and plan["finder"]:
            budget.debit()
        _retained(target, plan, budget)
        if restore is None:
            name = plan["name"]
            if name not in heads:
                heads[name] = _current(project.root, registry[name], deadline, budget)
            _require(heads[name] == plan["current"], "current generation changed since retirement")
        archive = folder / "reserve.zip"
        _private(archive)
        if budget:
            for marker in (folder, *(folder / name for name in legacy_retirement._FILES)):
                budget.debit()
                budget.watch(marker)
        if budget or restore is not None:
            reserve = legacy_reserve.verify(archive, plan, deadline, budget)
            if restore is not None:
                verified.append((plan, reserve))
        finished.add(plan["path"])
    if restore is not None:
        _require(verified, "no completed recovery archives")
        restore.mkdir(mode=0o700)
        for plan, reserve in verified:
            destination = restore / plan["path"]
            destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            legacy_reserve.restore(reserve, destination)
            destination.chmod(plan["mode"])
    return finished


def _build(project, source, finished, reviewed, supplied=None, *, heads=None, report_only=False):
    context, settings, inventory, registry, claims = source
    root, deadline = project.root, inventory.deadline
    picked, files, held = {}, {}, []
    remaining = 0
    for name, output in sorted(registry.items()):
        migration_copy._check(deadline)
        rows = output["generations"]
        remaining += sum("cleanup" in row and key not in finished for key, row in rows.items())
        try:
            config, kept, _ = legacy_outputs._group(root, settings, name, output, None, deadline)
            _require(config["receipt_path"], "missing current legacy receipt")
            project_outputs._require_disjoint_roots(root, config["target"], name, registry)
            current = heads[name] if heads and name in heads else _current(root, output, deadline)
        except _ERRORS as exc:
            held.append({"path": output["root"], "reason": str(exc)})
            continue
        for extra in sorted(os.listdir(config["target"])):
            key = config["root"] + "/" + extra
            if key not in rows and key != config["receipt_path"]:
                held.append({"path": key, "reason": "unregistered legacy output"})
        for key, row in sorted(rows.items(), key=lambda pair: pair[1]["sequence"]):
            if key in finished:
                continue
            if key in kept or row["protected_evidence"]:
                reason = project_outputs._protected_generation_reason(key == output["current_target"],
                                                                        row["protected_evidence"])
            elif picked or report_only:
                reason = "outside this bounded pass"
            else:
                try:
                    stage = _packing(project, key)
                    if present(stage):
                        _private(stage, directory=True)
                        _require(supplied and set(os.listdir(stage)) == {
                            "reserve.zip", "plan.json", "next-committed", "next-finished"
                        } and _digest(legacy_retirement._receipt(stage)) == supplied,
                            "interrupted output packing or trial restore, preserve original and inspect staging")
                    candidate, files = _candidate(project, settings, inventory, config, claims, key, row, reviewed)
                    picked = dict(candidate, name=name, current=current)
                    continue
                except _ERRORS as exc:
                    reason = str(exc)
            held.append({"path": key, "reason": reason})
    migration_copy._check(deadline)
    plan = dict(context, **picked, version=1, reviewed=reviewed, remaining=remaining, held=held)
    _require(len(canonical_json(plan)) <= 8 * 1024**2, "legacy generation plan too large")
    return plan, files


def _report(plan, phase, *, changed=False, reserve_bytes=0):
    return {"phase": phase, "plan_id": _digest(plan), "changed": changed,
            "outputs": [plan["path"]] if "path" in plan else [], "worktrees": [],
            "held": plan["held"], "remaining": plan["remaining"] - int(phase == "finished"),
            "released": int(changed), "planned_payload_bytes": plan.get("size", 0), "reserve_bytes": reserve_bytes,
            "reviewed_timestamps": plan["reviewed"], "publication_second_files": plan.get("same_second", 0),
            "publication_second_directories": plan.get("same_second_dirs", 0),
            "retained_finder": bool(plan.get("finder")), "manifest_sha256": plan.get("source")}


def _verify(path, plan, reserve, *, partial=False):
    deadline = reserve.deadline
    _require(_identity(path) == plan["identity"] and stat.S_IMODE(path.stat().st_mode) == plan["mode"]
             and _finder(path) == plan["finder"], "generation identity, permissions or Finder entry changed")
    files, versions, metadata = _scan(path, deadline)
    _require(metadata == plan["metadata"] and (partial or len(files) == len(reserve.files)),
             "legacy generation contents changed")
    for name, item in files.items():
        # A committed removal changes its parents' times and link counts.
        # The slot may only shrink, with the original directory identities.
        fields = 3 if partial and item["kind"] == "dir" else None
        _require(reserve.files.get(name) == item and versions[name][:fields] == plan["versions"][name][:fields],
                 "legacy generation entry changed")
    witness = next((name for name, entry in files.items() if entry["kind"] == "file"), None)
    if witness:
        wave_retirement.check_handles(path, witness, deadline)
    return files


def _pack(project, target, plan, files, deadline):
    base = _base(project)
    if not present(base):
        base.mkdir(mode=0o700)
        _sync_directory(base.parent)
    stage, pending = _packing(project, plan["path"]), base / "pending"
    if not present(stage):
        stage.mkdir(mode=0o700)
        _publish(stage / "plan.json", canonical_json(plan).decode())
        for marker in ("next-committed", "next-finished"):
            _publish(stage / marker, _digest(plan))
        legacy_reserve.write(migration_plan._Inventory(target, deadline, files=files), stage / "reserve.zip")
    _require(set(os.listdir(stage)) == {"reserve.zip", "plan.json", "next-committed", "next-finished"}
             and legacy_retirement._receipt(stage) == plan, "incomplete output packing, retain originals")
    reserve = legacy_reserve.verify(stage / "reserve.zip", plan, deadline)
    _verify(target, plan, reserve)
    # A nonempty archive is insufficient. Verify a complete separate extraction,
    # including Unix modes, group and Darwin provenance, before touching the source.
    trial = stage / "trial"
    legacy_reserve.restore(reserve, trial)
    with migration_copy._directory(trial, deadline) as fd:
        group, stamp = migration_copy._metadata(fd)
        _require([group, stamp.hex()] == plan["metadata"], "trial recovery metadata differs")
    legacy_retirement._discard(trial, {"identity": _identity(trial), "mode": 0o700}, files, deadline)
    _move(stage, pending)


def _discard(slot, plan, reserve):
    """Only sealed, already committed slot entries. Keep the original Finder file in its own directory."""
    deadline = reserve.deadline
    files = _verify(slot, plan, reserve, partial=True)
    for name, entry in sorted(files.items(), reverse=True):
        item = slot / name
        with migration_copy._pin(item.parent, deadline) as parent:
            info = migration_copy._entry(parent, item.name)
            if entry["kind"] == "dir":
                _require([info.st_dev, info.st_ino, info.st_mode] == plan["versions"][name][:3])
                os.rmdir(item.name, dir_fd=parent)
            else:
                _require(list(migration_copy._fingerprint(info)) == plan["versions"][name])
                actual = migration_copy._file(parent, None, item.name, info, deadline, migration_copy._metadata(parent))
                _require(actual == entry["sha256"], "changed retirement entry")
                migration_copy._same(info, migration_copy._entry(parent, item.name))
                os.unlink(item.name, dir_fd=parent)
    _require(_identity(slot) == plan["identity"] and _finder(slot) == plan["finder"])


def _apply(store, record, plan, source):
    context, settings, inventory, registry, _ = source
    deadline = inventory.deadline
    project, base = store.project, _base(store.project)
    pending = base / "pending"
    target = _target(project.root, plan, registry)
    slot = pending / "slot"
    reserve = legacy_reserve.verify(pending / "reserve.zip", plan, deadline)
    # The companion may change without changing the historical registry or Git.
    _, kept, _ = legacy_outputs._group(project.root, settings, plan["name"], registry[plan["name"]], None, deadline)
    _require(_current(project.root, registry[plan["name"]], deadline) == plan["current"],
             "current generation changed since planning")
    _require(plan["path"] not in kept and legacy_retirement._read(pending, record, _digest(plan)) == plan
             and all(plan[k] == v for k, v in context.items()), "retirement inputs changed")
    wave_retirement.check_handles(project.common, "HEAD", deadline)
    if not present(pending / "committed"):
        _require(present(target) != present(slot), "ambiguous output staging state")
        if present(target):
            _verify(target, plan, reserve)
            _move(target, slot)
        _verify(slot, plan, reserve)
        _require(not present(target), "output reappeared during staging")
        _move(pending / "next-committed", pending / "committed")
    if present(slot):
        _require(not present(target), "output reappeared after commit")
        reserve = legacy_reserve.verify(pending / "reserve.zip", plan, deadline)
        _discard(slot, plan, reserve)
        if plan["finder"]:
            _move(slot, target)
        else:
            slot.rmdir()
            _sync_directory(pending)
    _retained(target, plan)
    if not present(pending / "finished"):
        _move(pending / "next-finished", pending / "finished")
    _require(set(os.listdir(pending)) == legacy_retirement._FILES, "unexpected staging data")
    size = _private(pending / "reserve.zip").st_size
    _move(pending, base / _digest(plan))
    return _report(plan, "finished", changed=True, reserve_bytes=size)


def execute(store, record, args, deadline):
    project, base = store.project, _base(store.project)
    _require(record["work"] == "in-place" and project.binding == record["binding"]
             and project.generation == 2 and not project.profiled, "active in-place migration required")
    if present(base):
        _private(base, directory=True)
    args.reviewed_timestamps = bool(args.reviewed_timestamps)
    pending = base / "pending"
    if args.restore_into:
        _require(not args.reviewed_timestamps and present(base) and not present(pending),
                 "finished retirement required for recovery")
        target = Path(args.restore_into)
        _require(target.is_absolute() and target.parent.resolve(strict=True) == target.parent
                 and not present(target) and all(not target.is_relative_to(p)
                 for p in (project.root, *map(Path, record.get("linked", {})))), "new external directory required")
        _private(target.parent, directory=True)
        inplace_access.inspect(project, deadline=deadline)
        _, registry = _registry(project.root, deadline)
        done = _completed(project, record, registry, deadline, restore=target)
        return {"phase": "restored", "destination": str(target), "outputs": sorted(done)}
    source = _context(store, record, deadline)
    heads = {}
    finished = _completed(project, record, source[3], deadline, heads=heads)
    if present(pending):
        plan = legacy_retirement._read(pending, record, args.apply)
        if args.plan:
            return _report(plan, "interrupted")
        _require(args.apply and plan["reviewed"] == args.reviewed_timestamps,
                 "repeat the exact interrupted output plan")
    elif args.apply and re.fullmatch("[0-9a-f]{64}", args.apply) and present(base / args.apply):
        plan = legacy_retirement._read(base / args.apply, record, args.apply)
        _require(plan["reviewed"] == args.reviewed_timestamps, "different timestamp review mode")
        archive = base / args.apply / "reserve.zip"
        legacy_reserve.verify(archive, plan, deadline)
        latest, _ = _build(project, source, finished, plan["reviewed"], heads=heads, report_only=True)
        return dict(_report(plan, "finished", reserve_bytes=archive.stat().st_size),
                    remaining=latest["remaining"], held=latest["held"])
    else:
        plan, files = _build(project, source, finished, args.reviewed_timestamps, args.apply, heads=heads)
        if args.plan:
            result = _report(plan, "planned")
            if args.reviewed_timestamps:
                result["review_manifest"] = files
            return result
        _require("path" in plan and args.apply == _digest(plan), "stale or empty legacy output plan")
        _pack(project, _target(project.root, plan, source[3]), plan, files, deadline)
        source = _context(store, record, deadline)
    return _apply(store, record, plan, source)


def _review_roots(scan, registry):
    """Match the sealed scope, including the companion, and reject overlapping v2 claims."""
    roots = {item["root"] for item in registry.values()}
    receipts = {item["current_receipt"]["path"] for item in registry.values()}
    _require(sorted(roots | receipts) == scan.history_review.summary["output_roots"],
             "legacy output registration changed")
    protected = {Path(migration_copy._key(path)) for path in roots | {migration_plan._OUTPUTS}}
    parents = {part for path in protected for part in path.parents}

    def disjoint(relative):
        scan.meter.check()
        path = Path(migration_copy._key(relative))
        _require(path not in parents and path not in protected and protected.isdisjoint(path.parents),
                 "conflicting v2 claim on retained output")

    # The inventory has already loaded live v2 resources into known. Sources
    # and manifests are separate claims, even once the publication is retired.
    for path in scan.known:
        disjoint(path.relative_to(scan.project.root).as_posix())
    for head in scan.heads.values():
        disjoint(head["root"])
    for row in scan.rows.values():
        if row["kind"] in ("project-output", "artifact"):
            disjoint(row["policy"]["source"])
            disjoint(row["policy"]["manifest"])


def _review_generation(scan, config, key, row):
    root = scan.project.root
    path = project_outputs._generation_path(root, config, key)
    scan.watch(path)
    project_outputs._require_published_directory(path, row)
    for name in row["protected_evidence"]:
        scan.debit()
        evidence = _safe_path(root, name)
        _require(evidence.is_relative_to(path), "foreign protected legacy evidence")
        info = scan.watch(evidence)
        _require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode), "invalid protected legacy evidence")
    scan.history_review.retain(scan, path, "registered output")
    scan.known.add(path)


def audit(scan, record):
    """Report only fully verified reserves. Any missing, changed or unscanned archive still vetoes clean."""
    project = scan.project
    base = _base(project)
    review = getattr(scan, "history_review", None)
    registration = project.root / migration_plan._OUTPUTS
    if present(base):
        scan.watch(base)
    elif not review:
        return False
    elif not present(registration):
        _require(not review.summary["output_roots"], "missing legacy output registry")
        return False
    deadline = scan.meter.deadline
    if review:
        scan.watch(registration)
    _, registry = _registry(project.root, deadline)
    if review:
        _review_roots(scan, registry)
    heads = {}
    done = _completed(project, record, registry, deadline, budget=scan, heads=heads)
    remaining = 0
    for name, output in registry.items():
        config, kept, _ = legacy_outputs._group(project.root, scan.policy, name, output, None, deadline)
        _require(config["receipt_path"] and name not in scan.heads, "conflicting legacy output ownership")
        receipt = project.root / config["receipt_path"]
        scan.watch(receipt)
        if review:
            if name not in heads:
                _current(project.root, output, deadline, scan)
            review.retain(scan, receipt, "registered output")
        scan.known.add(receipt)
        for key, row in output["generations"].items():
            scan.debit()
            path = project.root / key
            if key in done:
                if present(path):
                    scan.watch(path)
                    scan.watch(path / _FINDER)
                    scan.known.add(path)
                    scan.hold(key, "project-output", "retired payload, Finder entry retained")
                continue
            remaining += int("cleanup" in row)
            if review:
                _review_generation(scan, config, key, row)
            elif key in kept:
                scan.watch(path)
                scan.known.add(path)
                scan.hold(key, "project-output", "current or retained legacy generation")
    if review:
        review.retain(scan, registration, "registered output")
    scan.known.add(registration)
    scan.legacy_output_retirement = {"verified": len(done), "remaining": remaining}
    return remaining == 0
