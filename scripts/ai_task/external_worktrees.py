"""Operator-confirmed external retention after manual Git removal. Never a release grant."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

from ai_task import issuance, runtime_state, tree_archive, tree_release, wave_retirement
from ai_task.history_reconciliation import _load, _record
from ai_task.issuance import _check, _digest, _hash
from ai_task.local_storage import (
    decode_evidence,
    linked_worktree_registration,
    open_local_regular_file,
    read_local_regular_file,
)
from ai_task.maintenance_budget import charge_git, current_budget
from ai_task.project_mode import LifecycleError, _identity, linked_admins, present
from ai_task.resource_journal import _sync_directory, canonical_json
from ai_task.worktree_lock import worktree_maintenance_lock

_RECEIPT = "ai-task-external-worktrees.json"
_RETIREMENT = "ai-task-external-worktrees-retirement.json"
_LIMIT = 1024**2


def _file(scan, path):
    info = scan.watch(path)
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve(strict=True) == path,
           "expected separate local backup file")
    return info


def _separate(left, right):
    for parent, child in ((left, right), (right, left)):
        _check(not any(parent.samefile(p) for p in (child, *child.parents)), "backup directories overlap")


def _manifest(scan, base):
    _check(base.is_absolute() and base.resolve(strict=True) == base, "expected independent external backup directory")
    _separate(scan.root, base)
    raw, sums = [read_local_regular_file(base / name, _LIMIT, expected=_file(scan, base / name))
                 for name in ("records.json", "SHA256SUMS")]
    records = decode_evidence(raw)
    _check(0 < len(records) <= 50, "expected 1 to 50 removed worktrees")
    for key, record in records.items():
        _check(re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._-]*", key) and isinstance(record, dict)
               and set(record) == {"ref", "head"} and isinstance(record["ref"], str) and isinstance(record["head"], str)
               and re.fullmatch("[0-9a-f]{40}", record["head"]), "invalid worktree record")
        if not record["ref"].startswith("refs/heads/"):
            record["ref"] = "refs/heads/" + record["ref"]
    files = {}
    for line in sums.decode().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64}) [ *](.+)", line)
        _check(match and len(files) < 512, "invalid SHA256SUMS")
        sha, name = match.groups()
        path = Path(name)
        _check(not path.is_absolute() and ".." not in path.parts and path.as_posix() not in files
               and path.as_posix() != "SHA256SUMS", "ambiguous backup path")
        info = _file(scan, base / path)
        files[path.as_posix()] = [sha, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    if "records.json" in files:
        _check(files["records.json"][0] == _hash(raw), "records checksum mismatch")
    _check(sum(name.endswith(".bundle") for name in files) == 1
           and sum(name.endswith(".tar.zst") for name in files) == len(records), "missing bundle or worktree archive")
    return records, {"backup": str(base), "directory": _identity(base), "records": _hash(raw),
                     "checksums": _hash(sums), "files": files}


def _git(scratch, meter, *args):
    # No local templates, inherited Git overrides, credentials or hooks. Never check out project code.
    charge_git()
    result = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=scratch,
                            env={"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1",
                                 "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ALLOW_PROTOCOL": "file"},
                            stdin=subprocess.DEVNULL, capture_output=True, check=False,
                            timeout=max(0.01, min(180, meter.deadline - time.monotonic())))
    _check(result.returncode == 0, "cannot restore Git bundle or index")
    return result.stdout


def _tree(scratch, meter, head):
    expected = {}
    for line in _git(scratch, meter, "ls-tree", "-r", "-z", head).split(b"\0"):
        if line:
            header, name = line.split(b"\t", 1)
            mode, kind, oid = header.split()
            _check(kind == b"blob", "unsupported submodule in external checkout")
            expected[os.fsdecode(name)] = (mode, oid.decode())
    return expected


def _archive(scan, scratch, stream, pending, *, detached=None):
    try:
        from compression import zstd
    except ImportError as exc:
        raise LifecycleError("external retention needs Python 3.14 with zstd") from exc

    try:
        with zstd.open(stream, "rb") as source:
            _members(scan, scratch, source, pending, detached=detached)
    except zstd.ZstdError as exc:
        raise LifecycleError("invalid zstd stream in external backup") from exc


def _members(scan, scratch, source, pending, *, detached=None):
    def member(raw):
        name = raw.removeprefix("./")
        if detached is None or name.startswith(".git/worktrees/"):
            return name
        checkout, admin = detached
        first, sep, tail = name.partition("/")
        _check(first == checkout or name == "._" + checkout, "unexpected external checkout path")
        return ".ai-task/worktrees/" + (admin if first == checkout else "._" + admin) + sep + tail

    key = None
    markers, names, paired = {}, set(), set()
    directories, regular = set(), set()
    total = 0
    # Only the index goes to disk, under a fixed name in our temporary bare repo.
    # No archive name, symlink or Git pointer is ever used to open a restore path.
    with tarfile.open(fileobj=source, mode="r|", stream=True) as tar:
        for entry in tar:
            scan.meter.check()
            name = member(entry.name)
            parts = name.split("/")
            total += entry.size
            _check(len(names) < 250000 and total <= 16 * 1024**3 and len(parts) >= 3
                   and parts[:2] in ([".ai-task", "worktrees"], [".git", "worktrees"])
                   and not {"", ".", ".."}.intersection(parts) and name not in names,
                   "unexpected or duplicate tar member")
            names.add(name)
            _check(len(parts) == 3 or name.rpartition("/")[0] in directories, "missing or unsafe parent in tar")
            if parts[-1].startswith("._"):
                # macOS tar emits metadata even before the two top-level directories.
                real = parts[-1][2:]
                _check(entry.isfile() and real and not real.startswith("._") and 8 <= entry.size <= 16 * _LIMIT
                       and tar.extractfile(entry).read(8) == bytes.fromhex("0005160700020000"),
                       "invalid AppleDouble companion")
                paired.add("/".join([*parts[:-1], real]))
                continue
            if key is None:
                key = parts[2]
                _check(key in pending, "foreign or duplicate worktree archive")
                record = pending.pop(key)
                head = record["head"]
                expected = _tree(scratch, scan.meter, head)
                tracked = expected.copy()
            _check(parts[2] == key, "mixed worktree archive")
            if entry.isdir():
                directories.add(name)
            if entry.isfile():
                regular.add(name)
            if entry.islnk():
                target = member(entry.linkname)
                _check(target in regular and target.startswith("/".join(parts[:3]) + "/"),
                       "unresolved archived hard link")
            relative = "/".join(parts[3:])
            admin = parts[0] == ".git"
            if (admin and relative in ("gitdir", "commondir", "HEAD", "index")) or (not admin and relative == ".git"):
                _check(entry.isfile() and entry.size <= (64 * _LIMIT if relative == "index" else 16384),
                       "invalid archived Git metadata")
                markers[relative] = tar.extractfile(entry).read()
            elif not admin and relative in tracked:
                mode, oid = tracked.pop(relative)
                link = mode == b"120000"
                _check(entry.issym() if link else entry.isfile() and bool(entry.mode & 0o100) == (mode == b"100755"),
                       "tracked file type changed")
                data = os.fsencode(entry.linkname) if link else None
                length = len(data) if link else entry.size
                blob = hashlib.sha1(f"blob {length}\0".encode(), usedforsecurity=False)
                if link:
                    blob.update(data)
                else:
                    streamed = tar.extractfile(entry)
                    for block in iter(lambda f=streamed: f.read(_LIMIT), b""):
                        scan.meter.check()
                        blob.update(block)
                _check(blob.hexdigest() == oid, "archived tracked file differs from Git")
            else:
                _check(entry.isdir() or entry.isfile() or entry.issym() or entry.islnk(), "unexpected tar file type")
        for _ in iter(lambda: source.read(_LIMIT), b""):
            scan.meter.check()
    _check(paired <= names, "orphaned AppleDouble companion")
    _check(key and not tracked and len(markers) == 5, "incomplete worktree archive")
    pointers = b"\0".join(markers[name] for name in (".git", "gitdir", "commondir", "HEAD"))
    if detached:
        _check(_hash(markers["index"]) == record["index"], "archived index differs from migration")
    expected_head = head.encode() if detached else b"ref: " + record["ref"].encode()
    _check(_hash(pointers) == record["pointers"] and markers["HEAD"].rstrip() == expected_head,
           "archived Git registration differs from issuance")
    (scratch / "index").write_bytes(markers["index"])
    for line in _git(scratch, scan.meter, "ls-files", "-v", "--stage", "-z").split(b"\0"):
        if line:
            header, raw = line.split(b"\t", 1)
            path = os.fsdecode(raw)
            _check(path in expected, "foreign entry in archived index")
            mode, oid = expected.pop(path)
            _check(header == b"H " + mode + b" " + oid.encode() + b" 0", "archived index differs from Git")
    _check(not expected, "incomplete archived index")
    if not detached:  # Migration binds the exact commit and raw index instead of a separate tree ID.
        _check(_git(scratch, scan.meter, "rev-parse", head + "^{tree}").strip().decode() == record["tree"],
               "restored tree differs from recorded checkout")


def _checksums(scan, backup):
    base = Path(backup["backup"])
    for name, (digest, *_) in backup["files"].items():
        path = base / name
        sha = hashlib.sha256()
        with open_local_regular_file(path, expected=_file(scan, path)) as stream:
            for block in iter(lambda: stream.read(_LIMIT), b""):
                scan.meter.check()
                sha.update(block)
        _check(sha.hexdigest() == digest, "external backup checksum mismatch")


def _restore(scan, backup, records, *, detached=None):
    base = Path(backup["backup"])
    _checksums(scan, backup)
    with tempfile.TemporaryDirectory(dir=Path("/tmp").resolve()) as temp:
        scratch = Path(temp)
        _check(not scratch.is_relative_to(scan.root) and not scratch.is_relative_to(base), "unsafe restore directory")
        _git(scratch, scan.meter, "init", "--bare", "--template=")
        bundle = next(base / name for name in backup["files"] if name.endswith(".bundle"))
        heads = _git(scratch, scan.meter, "bundle", "unbundle", str(bundle)).splitlines()
        for row in records.values():
            if detached:
                _check(any(line.startswith(row["head"].encode() + b" refs/heads/") for line in heads),
                       "missing detached commit in Git bundle")
            else:
                _check(heads.count(f"{row['head']} {row['ref']}".encode()) == 1, "missing or changed Git bundle branch")
        _git(scratch, scan.meter, "fsck", "--full", "--no-dangling", *(r["head"] for r in records.values()))
        pending = records.copy()
        for name in backup["files"]:
            if name.endswith(".tar.zst"):
                path = base / name
                with open_local_regular_file(path, expected=_file(scan, path)) as stream:
                    _archive(scan, scratch, stream, pending, detached=detached)
        _check(not pending, "incomplete worktree reserve")


def _owner(identity, checkout):
    device, tree, admin_device, registration = checkout["identity"]
    _check(device == admin_device and str(tree) == identity["directory"][1]
           and str(registration) == identity["registration"][1], "issued worktree or registration replaced")


def _bind(scan, current, base):
    return _bind_records(scan, current, *_manifest(scan, base))


def _bind_records(scan, current, records, backup):
    project = scan.project
    body = runtime_state._body(current)
    for key, record in records.items():
        _check(key in current["runs"] and key in body["runs"], "backup does not name an issued worker")
        issued = current["runs"][key]
        rid = issued["worktree_resource"]
        row = scan.rows[rid]
        pin = scan.pins.get(key)
        if rid in scan.finalized:
            # Reconstruct the issuance exactly. Any later pin protects surviving data independently.
            op = scan.operations[rid, "finalize-worktrees", 1]
            _check(row["status"] == "released" and op["expected_revision"] == scan.operations[rid, "issue", 1]["revision"],
                   "finalized issuance changed")
            row = dict(row, status="live", revision=op["expected_revision"])
            pin = op["preconditions"]["pin"]
        run = body["runs"][key]
        if getattr(scan, "before_removal", False):
            _check(not any(run.get(k) for k in ("pinned", "protected", "keep_worktree", "pending_acceptance")),
                   "worker is protected")
        proof = run.get("failed_retention", run.get("verify_checkout_receipt"))
        _check(isinstance(proof, dict) and isinstance(proof.get("checkout"), dict),
               "missing original Verify or retained failure checkout")
        checkout = proof["checkout"]
        _owner(row["identity"], checkout)
        _check(row["kind"] == "worktree" and row["status"] == "live" and issued.get("workflow") is True
               and row["producer"] == key == run["id"] and row["epoch"] == project.epoch
               and row["ref"] == record["ref"] == row["identity"]["ref"] and record["ref"].startswith("refs/heads/ai-task/")
               and row["path"] == f".ai-task/worktrees/{key}" and checkout["revision"] == record["head"]
               and scan.issuances[key] == run["transition_id"] and key not in scan.host_runs
               and rid not in scan.paused and rid not in scan.blocked and rid not in scan.external,
               "unconfirmed external worktree ownership or revision")
        record.update(resource=rid, row=_digest(row), issuance=scan.issuances[key], pointers=row["identity"]["pointers"],
                      tree=checkout["tree"], pin=pin, decision=_digest(run))
        scan.external[rid] = record
    return {"version": 1, "project": project.project_id, "epoch": project.epoch, "binding": _digest(project.binding),
            "reserve": backup, "runs": records}


def _placement(scan, row):
    if not getattr(scan, "before_removal", False):
        _absent(scan, row)
        return None
    tree = scan.root / row["path"]
    admin, pointers = linked_worktree_registration(scan.root, tree)
    live = scan.external[row["resource_id"]]
    _check(live["pin"] is None and admin == scan.project.common / "worktrees" / row["producer"]
           and _identity(tree) == row["identity"]["directory"]
           and _identity(admin) == row["identity"]["registration"]
           and _hash(b"\0".join(pointers.values())) == live["pointers"],
           "pinned or changed live worktree")
    tree_release._locks(scan.project.common, admin, row["ref"], None)
    return tree, admin, live["head"]


def _absent(scan, row):
    tree = scan.root / row["path"]
    admin = scan.project.common / "worktrees" / row["producer"]
    for path in (tree, admin):
        scan.watch(path.parent if present(path.parent) else path.parent.parent)
        _check(not present(path), "external worktree or registration reappeared")
    tree_release._locks(scan.project.common, admin, row["ref"], None)


def _decision(plan):
    saved = {"plan": plan, "id": _digest(plan), "restored": True}
    if "original" in plan:
        saved["owner_approved"] = True
    return saved


def _bundle(reserve):
    hashes = [item[0] for name, item in reserve["files"].items() if name.endswith(".bundle")]
    _check(len(hashes) == 1, "expected one original bundle")
    return hashes[0]


def _replacement(scan, plan, *, published):
    path = scan.project.common / _RECEIPT
    scan.watch(path)
    original = _load(path)
    old = original["plan"]["reserve"]
    new = plan["reserve"]
    # Rebuild the entire first decision from today's issuance, pins and run history.
    # Only its physical files cease to be required after atomic publication.
    _check(canonical_json(original) == canonical_json(_decision(dict(plan, reserve=old))),
           "original external retention decision changed")
    _check(old["records"] == new["records"] and _bundle(old) == _bundle(new),
           "keep the original records and Git bundle")
    if not published:
        base, compact = Path(old["backup"]), Path(new["backup"])
        _, observed = _manifest(scan, base)
        _check(canonical_json(observed) == canonical_json(old), "original external backup changed")
        _separate(base, compact)
        _checksums(scan, old)
    return dict(plan, original=original["id"], original_backup=old["backup"])


def observe(scan, current):
    if getattr(scan, "finalized", None):
        from ai_task.worktree_finalization import observe as finalized

        finalized(scan, current)
        return
    retirement = scan.project.common / _RETIREMENT
    retired = present(retirement)
    path = retirement if retired else scan.project.common / _RECEIPT
    if not retired and not present(path):
        return
    scan.watch(path)
    try:
        receipt = _load(path)
        plan = _bind(scan, current, Path(receipt["plan"]["reserve"]["backup"]))
        if retired:
            plan = _replacement(scan, plan, published=True)
        _check(canonical_json(receipt) == canonical_json(_decision(plan)),
               "external retention proof changed")
    except (ValueError, KeyError, TypeError, OSError, AttributeError) as exc:
        raise LifecycleError("unavailable external retention proof or backup") from exc


def _refs(scan):
    project = scan.project
    if scan.retired_branches:
        from ai_task.branch_retirement import check_refs

        check_refs(scan)
    refs = {row["ref"]: row["head"] for rid, row in scan.external.items() if rid not in scan.retired_branches}
    raw = tree_archive.git(project.root, "for-each-ref", "--count=51", "--format=%(refname) %(objectname) %(symref)",
                           *(row["ref"] for row in scan.external.values()), deadline=scan.meter.deadline)
    _check(len({row["ref"] for row in scan.external.values()}) == len(scan.external)
           and sorted(raw.splitlines()) == sorted(
        f"{ref} {head} ".encode() for ref, head in refs.items()), "missing or changed retained branch")
    admins = linked_admins(project.common)
    issued = {scan.rows[rid]["ref"]: _placement(scan, scan.rows[rid]) for rid in scan.external}
    # With just the coordinator, check the entire worker namespace once.
    for ref in refs if admins else ("refs/heads/ai-task",):
        for _ in range(2 + len(admins)):
            charge_git()
        issuance._check_registrations(project.root, ref, issued=issued.get(ref))


def _validate(scan, snapshot, base, *, final=False):
    plan = _bind(scan, snapshot.state, base)
    _validate_bound(scan, snapshot, final=final)
    return plan


def _validate_bound(scan, snapshot, *, final=False):
    from ai_task import v2_inventory

    project = scan.project
    if final:
        from ai_task.worktree_finalization import check_writers

        check_writers(scan)
    else:
        wave_retirement.check_idle_state(runtime_state._body(snapshot.state))
        v2_inventory.finished_writers(scan.store, deadline=scan.meter.deadline, inventory_only=True,
                                      external_only=True)
    _check(not present(project.common / "info/grafts") and not present(project.common / "shallow"),
           "unsupported local history")
    scan.watch(project.common)
    for rid in scan.external:
        row = scan.rows[rid]
        op = scan.operations[rid, "issue", 1]
        scan.issue(row, op, project.root / row["path"])
        key = row["producer"]
        for kind, filename in (("packet", "packet.md"), ("log", "issuance.log")):
            owner = snapshot.state["runs"][key][kind + "_resource"]
            item = scan.rows[owner]
            _check(item["producer"] == key and item["kind"] == kind and item["path"] == f".ai-task/runs/{key}/{filename}",
                   "foreign issuance evidence")
            scan.issue(item, scan.operations[owner, "issue", 1], project.root / item["path"])
    _refs(scan)
    scan.workflow(snapshot.state, external_only=True)
    _check(not scan.problems, "unconfirmed journal or worktree evidence")
    wave_retirement.check_handles(project.common, "HEAD", scan.meter.deadline, retained_inventory=True)


def has_reserve(project):
    return project.common is not None and present(project.common / _RECEIPT)


def retained_heads(store, raw, deadline):
    """Report a checked reserve separately from missing or released worktrees."""
    from ai_task.maintenance_budget import maintenance_budget
    from ai_task.v2_inventory import _Inventory

    if not has_reserve(store.project):
        return {}
    with maintenance_budget(deadline=deadline, max_git_calls=512) as meter:
        scan = _Inventory(store, meter, 250000, 2 * 1024**3)
        scan.idle = True
        scan.journal()
        observe(scan, raw)
        _check(scan.external and not scan.finalized, "unconfirmed external retention")
        for rid in scan.external:
            scan.issue(scan.rows[rid], scan.operations[rid, "issue", 1], scan.root / scan.rows[rid]["path"])
        _refs(scan)
        _check(not scan.problems, "unconfirmed external worktree evidence")
        for path in reversed(scan.versions):
            scan.watch(path)
        return {scan.rows[rid]["producer"]: item["head"] for rid, item in scan.external.items()}


def _live_files(scan):
    files = {}
    device = scan.root.stat().st_dev
    pending = []
    for rid in scan.external:
        tree, admin, _ = _placement(scan, scan.rows[rid])
        pending.extend((tree, admin))
        wave_retirement.check_handles(tree, ".git", scan.meter.deadline, retained_inventory=True)
    while pending:
        path = pending.pop()
        scan.debit()
        scan.watch(path)
        # Reject ACLs, flags, resource forks and unknown xattrs. As for the independent
        # restore, the operator still needs to compare OS provenance separately.
        info = tree_archive._metadata(path, device, allow_symlink=True)
        _check(len(files) < 250000, "live worktree entry limit")
        if stat.S_ISDIR(info.st_mode):
            kind, data = "directory", None
            with os.scandir(path) as entries:
                for child in entries:
                    scan.meter.check()
                    _check(len(pending) + len(files) < 250000, "too many live worktree entries")
                    pending.append(Path(child.path))
        elif stat.S_ISLNK(info.st_mode):
            kind, data = "link", os.readlink(path)
        else:
            _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsupported live file")
            with open_local_regular_file(path, expected=info) as stream:
                kind, data = "file", _contents(scan, stream)
        files[path.relative_to(scan.root).as_posix()] = (kind, stat.S_IMODE(info.st_mode), data)
    return files


def _contents(scan, stream):
    result = hashlib.sha256()
    for block in iter(lambda: stream.read(_LIMIT), b""):
        scan.meter.check()
        result.update(block)
    return result.digest()


def _compare_live(scan, plan):
    # _restore already checked structure, pointers and tracked blobs. Match also ignored paths.
    from compression import zstd

    files = _live_files(scan)
    reserve = plan["reserve"]
    for name in reserve["files"]:
        if not name.endswith(".tar.zst"):
            continue
        path = Path(reserve["backup"]) / name
        with (open_local_regular_file(path, expected=_file(scan, path)) as stream,
              zstd.open(stream, "rb") as source, tarfile.open(fileobj=source, mode="r|", stream=True) as tar):
            for entry in tar:
                scan.meter.check()
                if entry.name.rpartition("/")[2].startswith("._"):
                    continue
                if entry.isfile():
                    kind, data = "file", _contents(scan, tar.extractfile(entry))
                elif entry.issym():
                    kind, data = "link", entry.linkname
                else:
                    _check(entry.isdir(), "unsupported live archive member")
                    kind, data = "directory", None
                _check(files.pop(entry.name.removeprefix("./"), None) == (kind, stat.S_IMODE(entry.mode), data),
                       "backup differs from live worktree")
    _check(not files, "files missing from worktree backup")


def _verify_archive(scan, plan):
    try:
        _restore(scan, plan["reserve"], plan["runs"])
    except (ImportError, EOFError, tarfile.TarError, OSError, ValueError, subprocess.SubprocessError) as exc:
        raise LifecycleError("cannot verify backup, check Git, tar.zst and Python zstd support") from exc


def reconcile(store, args, deadline):
    try:
        return _reconcile(store, args, deadline)
    except (OSError, KeyError, TypeError, IndexError, AttributeError, RecursionError) as exc:
        raise LifecycleError("unavailable external backup or incomplete worktree evidence") from exc


def _reconcile(store, args, deadline):
    from ai_task import v2_inventory, worktree_finalization

    project = store.project
    _check(wave_retirement.enabled(project) and not project.profiled, "ordinary macOS v2 guaranteed downtime required")
    before = bool(getattr(args, "before_removal", False))
    _check(not before or (args.action == "reconcile-worktrees" and args.plan and args.apply is None),
           "before-removal is plan only")
    final = args.action == worktree_finalization.ACTION
    if not final:
        _check(bool(args.restored) == (args.apply is not None), "confirm independent restore with --restored on apply")
        base = Path(args.backup)
    retire = args.action == "retire-worktrees-backup"
    if retire:
        _check(bool(args.owner_approved) == (args.apply is not None), "confirm --owner-approved on apply only")
    retirement = project.common / _RETIREMENT
    path = retirement if retire else project.common / _RECEIPT
    with worktree_maintenance_lock(project.root, create=False):
        _check(final or retire or not present(retirement), "use retire-worktrees-backup to verify the compact backup")
        scan = v2_inventory._Inventory(store, current_budget(), 250000, 2 * 1024**3)
        scan.idle = True
        scan.before_removal = before
        with issuance.state_lock_v2(project, indexed=True):
            if final and args.apply is not None:
                worktree_finalization.recover(store, deadline)
            scan.watch(project.database)
            scan.watch(scan.app / "state.json")
            scan.check_state()
            scan.journal()
            _check(not scan.problems and not scan.paused, "resolve interrupted maintenance before reconciliation")
            snapshot = runtime_state._snapshot(store)
        if final:
            plan = worktree_finalization.prepare(scan, snapshot, args)
            changed = not scan.finalized and args.apply is not None
            with issuance.state_lock_v2(project, indexed=True):
                scan.check_state()
                for item in reversed(scan.versions):
                    scan.watch(item)
                if changed:
                    worktree_finalization._publish(scan, plan)
            return {**plan, "plan_id": _digest(plan), "worktrees": len(scan.external),
                    "applied": bool(scan.finalized) or changed, "changed": changed,
                    "released": len(scan.external) if changed else 0}
        _check(not scan.finalized, "use finalize-worktrees to verify final retention")
        plan = _validate(scan, snapshot, base)
        previous = present(path)
        _check(not before or not previous, "external decision already exists")
        if retire:
            plan = _replacement(scan, plan, published=previous)
        saved = _decision(plan)
        if previous:
            scan.watch(path)
            _check(canonical_json(_load(path)) == canonical_json(saved), "existing external retention decision differs")
        plan_id = saved["id"]
        _check(args.apply is None or args.apply == plan_id, "worktree plan changed, inspect again")
        _verify_archive(scan, plan)
        if before:
            _compare_live(scan, plan)
            for rid in scan.external:
                tree = scan.root / scan.rows[rid]["path"]
                wave_retirement.check_handles(tree, ".git", deadline, retained_inventory=True)
            wave_retirement.check_handles(project.common, "HEAD", scan.meter.deadline, retained_inventory=True)
        # No Git calls under the state lock. Recheck the live refs after the independent trial.
        _refs(scan)
        with issuance.state_lock_v2(project, indexed=True):
            scan.check_state()
            for item in reversed(scan.versions):
                scan.watch(item)
            if args.apply is not None and not previous:
                _record(path, saved)
            elif args.apply is not None:
                # The first command might have stopped just after the exclusive rename.
                _sync_directory(path.parent)
        return {"plan_id": plan_id, "worktrees": len(scan.external),
                **({"before_removal": True, "read_only": True} if before else {}),
                **({"original_plan_id": plan["original"], "original_backup": plan["original_backup"],
                    "backup": str(base), "checksums": plan["reserve"]["checksums"]} if retire else {}),
                "pinned": sum(r["pin"] is not None for r in scan.external.values()),
                "runs": sorted(plan["runs"]), "applied": previous or args.apply is not None,
                "changed": not previous and args.apply is not None, "released": 0}
