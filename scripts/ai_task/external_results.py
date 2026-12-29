"""Private, explicitly issued external results for manual and ordinary waves."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
import stat
import subprocess
import sys
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path

from ai_task import dependency_tree, project_mode, wave_retirement
from ai_task.issuance import _check, _digest
from ai_task.local_storage import (
    decode_evidence,
    open_local_regular_file,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.project_mode import LifecycleError, _identity, _private, present
from ai_task.publication import _rename_exclusive
from ai_task.resource_journal import _publish, _sync_directory

_LIMIT = 16 * 1024**2
_KINDS = ("evidence", "pilot", "acceptance", "dependency", "checkout")
_ERRORS = (LifecycleError, OSError, ValueError, KeyError, TypeError, RecursionError, subprocess.SubprocessError)


def _home():
    return Path.home() / ".ai-task-results"


def _parts(path):
    return tuple(unicodedata.normalize("NFD", part).casefold() for part in Path(path).parts)


def _overlap(a, b):
    left, right = _parts(a), _parts(b)
    length = min(len(left), len(right))
    return left[:length] == right[:length]


def _owner(project):
    return _digest([str(project.root), _identity(project.root), _identity(project.common) if project.common else None,
                    project.binding])


class Budget:
    def __init__(self, seconds=60, entries=200000, size=32 * 1024**3):
        _check(0 < seconds <= 600 and 0 < entries <= 2000000 and 0 < size <= 512 * 1024**3, "invalid audit limits")
        self.deadline = time.monotonic() + seconds
        self.entries = entries
        self.size = size


    def remaining(self):
        self.charge()
        return self.deadline - time.monotonic()

    def charge(self, entries=0, size=0):
        self.entries -= entries
        self.size -= size
        _check(self.entries >= 0 and self.size >= 0 and time.monotonic() < self.deadline, "inventory limit reached")


def _version(info):
    return [info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_birthtime", None), info.st_nlink]


def _scan(path, budget, *, git=False, seen=None):
    """Hash regular files once per visit. Never follow links, even inside a bundle."""
    _check(path.is_absolute() and ".." not in path.parts and path.parent.resolve(strict=True) == path.parent,
           "expected a physical absolute path")
    device = require_local_metadata(path.parent).st_dev
    nodes, links, blobs = {}, {}, {}
    counted = set()
    total = unique = 0

    def visit(item):
        nonlocal total, unique
        budget.charge(1)
        name = item.relative_to(path).as_posix()
        info = require_local_metadata(item)
        _check(info.st_dev == device and info.st_uid == os.geteuid()
               and (git or item.name.casefold() not in (".git", ".ai-task")), "foreign entry or repository")
        mode = info.st_mode
        if stat.S_ISDIR(mode):
            with os.scandir(item) as children:
                for child in children:
                    visit(item / child.name)
            kind, value = "dir", ""
        elif stat.S_ISREG(mode):
            budget.charge(size=info.st_size)
            digest = hashlib.sha256()
            # Match raw Git blobs without starting one Git process per file.
            blob = hashlib.sha1(f"blob {info.st_size}\0".encode(), usedforsecurity=False) if git else None
            with open_local_regular_file(item, expected=info) as stream:
                while block := stream.read(1024**2):
                    budget.charge()
                    digest.update(block)
                    if blob is not None:
                        blob.update(block)
                _check(stream.tell() == info.st_size, "file size changed")
            if blob is not None:
                blobs[name] = blob.hexdigest().encode()
            kind, value = "file", digest.hexdigest()
            key = info.st_dev, info.st_ino
            total += info.st_size
            if key not in counted and (seen is None or key not in seen):
                unique += info.st_size
                counted.add(key)
        elif stat.S_ISLNK(mode) and item != path:
            kind, value = "link", os.readlink(item)
            _check(not os.path.isabs(value), "absolute link")
        else:
            raise LifecycleError("unsupported object or symbolic root")
        _check(_version(require_local_metadata(item)) == _version(info), "changed during audit")
        nodes[name] = [_version(info), value]
        links[name] = [kind, stat.S_IMODE(mode), value]

    visit(path)
    dependency_tree._links(links)
    if seen is not None:
        seen.update(counted)
    return {"fingerprint": _digest(nodes), "identity": nodes["."][0], "bytes": total, "unique": unique,
            "shared": any(v[0][-1] != 1 and not stat.S_ISDIR(v[0][2]) for v in nodes.values()),
            "contents": _digest(links), "nodes": nodes, "blobs": blobs}


def _witness(scan):
    fields = {key: scan[key] for key in ("identity", "fingerprint", "bytes", "contents", "shared")}
    fields["entries"] = len(scan["nodes"])
    return fields


class Ledger:
    def __init__(self, project, data, budget):
        self.project = project
        self.key = _owner(project)
        self.data = data
        self.config = data["projects"].get(self.key)
        self.budget = budget
        self.validated = False

    def connect(self, previous=None):
        anchor = _digest([str(self.project.root), _identity(self.project.root),
                          _identity(self.project.common) if self.project.common else None])
        if previous is not None:
            old = self.data["projects"][previous]
            _check(old["anchor"] == anchor and self.config is None and project_mode.working_v2(self.project)
                   and old["manual"] and not any(r.get("intent") or r.get("removing") or r.get("trial")
                                                for r in old["rows"].values()),
                   "reconnect requires the original idle project and a fresh v2 binding")
            self.config = self.data["projects"].pop(previous)
            self.config.update(manual=False, allow=[], wave=False)
            self.data["projects"][self.key] = self.config
            self.save()
        if self.config is None:
            self.config = {"rows": {}, "allow": [], "budget": 0, "wave": False,
                           "anchor": anchor, "manual": self.project.mode == "legacy"}
            self.data["projects"][self.key] = self.config
            self.save()
        return {"project": self.key, **{k: self.config[k] for k in ("allow", "wave", "budget")}}

    @property
    def rows(self):
        _check(self.config is not None, "connect this project first")
        return self.config["rows"]

    def save(self):
        path = _home() / "ledger.json"
        _check(_owner(self.project) == self.key, "project identity changed")
        payload = json.dumps({"body": self.data, "digest": _digest(self.data)}, sort_keys=True)
        _check(len(payload) <= _LIMIT, "ledger full, preserve results")
        stage = path.with_name(uuid.uuid4().hex)
        _publish(stage, payload)
        os.replace(stage, path)
        _sync_directory(path.parent)

    def _claims(self):
        for config in self.data["projects"].values():
            for row in config["rows"].values():
                self.budget.charge()
                for key in ("path", "intent", "trial"):
                    if row.get(key):
                        yield row, row[key]

    def check_path(self, path, *, same=None):
        self.budget.charge()
        _check(path.is_absolute() and path.parent.resolve(strict=True) == path.parent and ".." not in path.parts
               and not _overlap(path, self.project.root) and not _overlap(path, _home())
               and not any(part.casefold() in (".git", ".ai-task") for part in path.parts), "unsafe external path")
        if same is not None and str(path) == same["path"]:
            if not self.validated:
                paths = sorted(_parts(claim) for _, claim in self._claims())
                for first, second in itertools.pairwise(paths):
                    self.budget.charge()
                    _check(second[:len(first)] != first, "overlapping claims")
                self.validated = True
            return
        for row, claim in self._claims():
            if row is not same:
                _check(not _overlap(path, claim), "external claim overlaps another result")

    def register(self, args):
        path = Path(args.path)
        existing = next((r for r in self.rows.values() if r["path"] == str(path)), None)
        self.check_path(path, same=existing)
        scan = _scan(path, self.budget, git=args.kind == "checkout")
        _check(all(0 < len(value.strip()) <= 256 for value in (args.task, args.producer, args.purpose))
               and args.keep_seconds >= 0, "missing provenance or invalid retention")
        request = {"path": str(path), "kind": args.kind, "producer": args.producer, "purpose": args.purpose,
                       "task": args.task, "keep_seconds": args.keep_seconds, "reproducible": args.reproducible,
                       "witness": _witness(scan)}
        if existing:
            _check(all(existing.get(k) == v for k, v in request.items()), "changed registration, preserve both")
            if args.pin and not existing["pinned"]:
                existing["pinned"] = True
                self.save()
            return existing
        token = uuid.uuid4().hex
        row = dict(request, id=token, pinned=args.pin, created=time.time(), state="pending")
        self.rows[token] = row
        self.save()
        return row

    def publication(self, path):
        self.check_path(path)
        raw = read_local_regular_file(path, 16384)
        roles = decode_evidence(raw)
        _check(set(roles) == {"current", "startup", "rollback"}, "incomplete pilot publication")
        producer = self.rows[roles["current"]]["producer"]
        for token in roles.values():
            row = self.rows[token]
            _check(row["kind"] == "pilot" and row["producer"] == producer and not row.get("intent")
                   and self.observe(row)[1] is None, "unverified pilot role")
        return {"producer": producer, "roles": roles, "path": str(path), "digest": hashlib.sha256(raw).hexdigest()}

    def publish(self, args):
        receipt = self.publication(Path(args.receipt))
        _check(receipt["roles"]["current"] == args.id, "publication did not select this build")
        self.config.setdefault("publications", {})[receipt["producer"]] = receipt
        self.rows[args.id]["state"] = "published"
        self.save()
        return receipt

    def retention(self, row, publications):
        if row.get("intent") or row.get("removing") or row.get("trial"):
            return "interrupted operation, inspect"
        if row["pinned"]:
            return "pinned"
        if row["kind"] not in self.config["allow"]:
            return "policy disabled"
        if time.time() < row["created"] + row["keep_seconds"]:
            return "minimum age"
        if row["kind"] == "checkout":
            if row["state"] != "accepted":
                return row["state"]
            if "trees" not in row:
                return "linked consumer"
            from ai_task import result_copies

            result_copies.verify(self, row)
            return None
        if row["kind"] == "dependency":
            if not row.get("source"):
                return "permanent reserve"
            _outside_checkout(Path(row["path"]))
            _source, scan = self.source(row["source"])
            _check(scan["contents"] == row["witness"]["contents"], "reserve differs")
            return None
        if not row["reproducible"]:
            return "unique"
        if row["kind"] == "acceptance" and row["state"] == "finished":
            return None
        if row["kind"] == "pilot" and row["state"] == "published":
            name = row["producer"]
            receipt = self.config["publications"][name]
            if name not in publications:
                publications[name] = self.publication(Path(receipt["path"]))
            _check(receipt == publications[name], "publication changed")
            return next((role for role, token in receipt["roles"].items() if token == row["id"]), None)
        return row["state"]

    def source(self, token):
        row = self.rows[token]
        _check(row["kind"] == "dependency" and not row.get("source") and not row.get("intent"),
               "expected a permanent reserve")
        path = Path(row["path"])
        scan, reason = self.observe(row)
        _check(not reason, "reserve changed")
        _outside_checkout(path)
        return path, scan

    def duplicate(self, args):
        _path, source = self.source(args.of)
        row = self.rows[args.id]
        _check(row["kind"] == "dependency" and args.id != args.of and not row.get("intent")
               and not any(r.get("source") == args.id for r in self.rows.values())
               and not any(r["source"] == args.id for r in self.config.get("copies", {}).values()),
               "cannot compact a reserve in use")
        scan, reason = self.observe(row)
        _check(not reason and scan["contents"] == source["contents"], "different dependency contents")
        _outside_checkout(Path(row["path"]))
        row.update(source=args.of, state="duplicate")
        self.save()
        return {"source": args.of, "duplicate": args.id, "bytes": scan["bytes"]}

    def reference(self, args):
        _path, scan = self.source(args.of)
        _check(args.task.strip() and len(args.task) <= 256, "missing snapshot task")
        token = _digest([args.task, args.of, args.snapshot])
        self.config.setdefault("copies", {})[token] = {"source": args.of, "task": args.task,
                                                       "snapshot": args.snapshot, "times": {}}
        self.save()
        return {"id": token, "stored_once": scan["bytes"]}

    def restore(self, token, target):
        self.check_path(target)
        _check(not present(target), "restore needs an absent target")
        copy = self.config["copies"][token]
        path, scan = self.source(copy["source"])
        _copy_verified(path, target, scan, copy["times"], self.budget)
        return {"restored": token, "bytes": scan["bytes"]}

    def compact(self, row, scan):
        path = Path(row["path"])
        _outside_checkout(path)
        source, base = self.source(row["source"])
        _unused(source, base, self.budget)
        expected = _metadata(path, scan, self.budget)
        times = {key: value[0][6] for key, value in scan["nodes"].items()}
        trial = path.with_name(".trial-" + uuid.uuid4().hex)
        self.check_path(trial)
        _check(_metadata(source, base, self.budget) == expected, "different dependency metadata")
        row["trial"] = str(trial)
        self.save()
        restored = _copy_verified(source, trial, base, times, self.budget)
        row["trial_witness"] = _witness(restored)
        self.save()
        _erase(trial, restored, self.budget)
        del row["trial"], row["trial_witness"]
        self.save()
        _check(not self.observe(row)[1], "snapshot changed after trial")
        self.config.setdefault("copies", {})[row["id"]] = {
            "source": row["source"], "task": row["task"], "snapshot": row["path"], "times": times,
        }

    def finish(self, row):
        _check(row["kind"] == "acceptance" and not row.get("intent") and not self.observe(row)[1],
               "expected unchanged acceptance package")
        if row["state"] == "pending":
            row.update(state="finished", finished=time.time())
            self.save()
        return {"id": row["id"], "finished": row["finished"]}

    def recover(self, row):
        if row.get("trial"):
            trial = Path(row["trial"])
            self.check_path(trial, same=row)
            if present(trial):
                scan = _scan(trial, self.budget)
                _check(_witness(scan) == row.get("trial_witness") and not self.observe(row)[1],
                       "incomplete trial, preserve separately before retry")
                _unused(trial, scan, self.budget)
                _erase(trial, scan, self.budget)
            del row["trial"]
            row.pop("trial_witness", None)
            self.save()
            return {"trial_recovered": row["id"]}
        if row.get("removing"):
            from ai_task import result_copies

            return result_copies.reconcile(self, row)
        path, stage = Path(row["path"]), Path(row["intent"])
        self.check_path(path, same=row)
        self.check_path(stage, same=row)
        _check(path.parent == stage.parent and not row.get("trees"), "inspect interrupted result")
        if present(stage):
            _check(not present(path), "destination occupied")
            scan = _scan(stage, self.budget, git=row["kind"] == "checkout")
            _unused(stage, scan, self.budget)
            scan["identity"][7] = row["witness"]["identity"][7]
            scan["fingerprint"] = _digest(scan["nodes"])
            _check(_witness(scan) == row["witness"], "partial result, inspect retained files")
            fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            try:
                _rename_exclusive(fd, stage.name, path.name)
            finally:
                os.close(fd)
        restored = _scan(path, self.budget, git=row["kind"] == "checkout")
        witness = _witness(restored)
        original = restored["identity"][7]
        restored["identity"][7] = row["witness"]["identity"][7]
        _check(_digest(restored["nodes"]) == row["witness"]["fingerprint"], "result changed")
        restored["identity"][7] = original
        row.update(witness=witness, pinned=True)
        del row["intent"]
        self.save()
        return {"recovered": row["id"], "pinned": True}

    def observe(self, row, seen=None):
        path = Path(row["path"])
        self.check_path(path, same=row)
        scan = _scan(path, self.budget, git=row["kind"] == "checkout", seen=seen)
        reason = "changed" if _witness(scan) != row["witness"] else None
        if scan["shared"]:
            reason = "shared file"
        return scan, reason

    def audit(self, inspect=()):
        items, groups, publications = [], {}, {}
        seen = set()
        complete = True
        for row in self.rows.values():
            if self.budget.entries <= 0 or self.budget.size < 0 or time.monotonic() >= self.budget.deadline:
                complete = False
                break
            item = {key: row[key] for key in ("id", "kind", "path", "task", "producer", "purpose", "state", "pinned")}
            try:
                if row.get("trees") is not None:
                    item["order"] = [*row["trees"], row["id"]]
                if row.get("removing"):
                    item["interrupted"] = row["removing"]["id"]
                    complete = False
                if row.get("intent") or row.get("trial"):
                    item["stage"] = row.get("intent") or row["trial"]
                    complete = False
                    stage = Path(item["stage"])
                    if present(stage):
                        pending = _scan(stage, self.budget, git=row["kind"] == "checkout", seen=seen)
                        item["stage_bytes"] = pending["unique"]
                        groups["interrupted"] = groups.get("interrupted", 0) + pending["unique"]
                scan, reason = self.observe(row, seen)
                item["bytes"] = scan["unique"]
                groups[row["kind"]] = groups.get(row["kind"], 0) + scan["unique"]
                reason = reason or self.retention(row, publications)
                if not reason:
                    _unused(Path(row["path"]), scan, self.budget)
                item["reason"] = reason or "eligible"
            except FileNotFoundError:
                item["reason"] = "missing"
                complete = False
            except _ERRORS as exc:
                item["reason"] = str(exc) if isinstance(exc, LifecycleError) else "unverified"
                complete = False
            items.append(item)
        for raw in inspect:
            path = Path(raw)
            item = {"path": raw, "reason": "unregistered, no authority"}
            try:
                self.check_path(path)
                item["bytes"] = _scan(path, self.budget, git=True, seen=seen)["unique"]
                groups["unknown"] = groups.get("unknown", 0) + item["bytes"]
            except _ERRORS:
                complete = False
                item["reason"] = "unknown or overlapping, skipped"
            items.append(item)
        report = {"project": self.key, "complete": complete, "groups": groups, "items": items, "bytes": sum(groups.values())}
        prior = self.config.get("baseline", {})
        report["growth"] = {k: groups.get(k, 0) - prior.get(k, 0) for k in sorted(groups.keys() | prior.keys())}
        report["budget"] = self.config["budget"]
        report["exceeded"] = bool(report["budget"] and report["bytes"] > report["budget"])
        report["skipped"] = len(self.rows) + len(inspect) - sum("bytes" in item for item in items)
        report["retained"] = sum(item["reason"] != "eligible" for item in items)
        report["plan"] = _digest([self.config, report])
        return report

    def maintain(self, plan, *, before=None):
        if before is None:
            before = self.audit()
        _check(before["plan"] == plan, "plan changed, audit again")
        removed = []
        for item in before["items"]:
            if item["reason"] != "eligible":
                continue
            row = self.rows[item["id"]]
            if row["kind"] == "checkout":
                from ai_task import result_copies

                removed.extend(result_copies.retire(self, row))
                continue
            path = Path(row["path"])
            scan, reason = self.observe(row)
            _check(not reason and not self.retention(row, {}), "eligibility changed")
            _unused(path, scan, self.budget)
            if row["kind"] == "dependency":
                self.compact(row, scan)
            self.discard(row, path, scan)
            removed.append(row["id"])
        after = self.audit() if removed else before
        if after["complete"] and self.config.get("baseline") != after["groups"]:
            self.config["baseline"] = after["groups"]
            self.save()
        return {"before": before, "removed": removed, "after": after,
                "delta": after["bytes"] - before["bytes"] if before["complete"] and after["complete"] else None}

    def discard(self, row, path, scan):
        entries, size = 2 * len(scan["nodes"]), scan["bytes"]
        checks = []
        if row["kind"] == "dependency":
            checks.append(row["source"])
        if row["kind"] == "pilot":
            checks.extend(self.config["publications"][row["producer"]]["roles"].values())
        for token in checks:
            witness = self.rows[token]["witness"]
            entries += witness["entries"]
            size += witness["bytes"]
        _check(self.budget.entries >= entries and self.budget.size >= size,
               "insufficient inventory budget to isolate result")
        stage = path.with_name(".retiring-" + uuid.uuid4().hex)
        self.check_path(stage)
        row["intent"] = str(stage)
        self.save()
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            _check(_version(path.lstat()) == scan["identity"], "path changed before isolation")
            _rename_exclusive(fd, path.name, stage.name)
            staged = _scan(stage, self.budget, git=row["kind"] == "checkout")
            # An exclusive rename changes the root ctime only.
            expected = scan["nodes"]
            expected["."][0][7] = staged["identity"][7]
            _check(staged["nodes"] == expected, "isolated result changed, preserve it")
            _unused(stage, staged, self.budget)
            if row["kind"] == "dependency":
                self.source(row["source"])
            if row["kind"] == "pilot":
                receipt = self.config["publications"][row["producer"]]
                _check(self.publication(Path(receipt["path"])) == receipt, "launch assignment changed during isolation")
            _erase(stage, staged, self.budget)
            os.fsync(fd)
        finally:
            os.close(fd)
        del self.rows[row["id"]]
        self.save()


def _outside_checkout(path):
    _check(path.is_dir() and not any(present(parent / ".git") or present(parent / ".ai-task")
                                   for parent in path.parents), "dependency inside a working tree")


def _metadata(path, scan, budget):
    from ai_task import migration_copy

    _check(sys.platform == "darwin", "restore metadata requires macOS")
    budget.charge(len(scan["nodes"]), scan["bytes"])
    with migration_copy._directory(path, budget.deadline) as fd:
        group, stamp = migration_copy._metadata(fd)
    entries = dependency_tree.scan(path, budget.deadline)
    return _digest([group, stamp.hex(), scan["contents"], entries])


def _copy_verified(source, target, scan, times, budget):
    before = _metadata(source, scan, budget)
    budget.charge(len(scan["nodes"]), scan["bytes"])
    dependency_tree.scan(source, budget.deadline, destination=target)
    target.chmod(stat.S_IMODE(scan["identity"][2]))
    for name in sorted(scan["nodes"], key=lambda n: len(Path(n).parts), reverse=True):
        budget.charge()
        stamp = times.get(name, scan["nodes"][name][0][6])
        os.utime(target / name, ns=(stamp, stamp), follow_symlinks=False)
    restored = _scan(target, budget)
    _check(all(info[0][6] == times.get(name, scan["nodes"][name][0][6])
               for name, info in restored["nodes"].items()) and before == _metadata(target, restored, budget),
           "trial bytes or metadata differ")
    return restored


def _unused(path, scan, budget):
    _check(sys.platform == "darwin", "native handle checks require macOS")
    if stat.S_ISREG(scan["identity"][2]):
        from ai_task.inplace_migration import _unoccupied

        _unoccupied(path, budget)
    else:
        control = next((name for name, (info, _) in scan["nodes"].items() if stat.S_ISREG(info[2])), None)
        _check(control, "no handle witness")
        wave_retirement.check_handles(path, control, budget.deadline, generated=True)


def _erase(stage, scan, budget):
    budget.charge(len(scan["nodes"]))
    for name in sorted(scan["nodes"], key=lambda n: len(Path(n).parts), reverse=True):
        path = stage / name
        info = scan["nodes"][name][0]
        current = _version(require_local_metadata(path))
        if stat.S_ISDIR(info[2]):
            _check(current[:5] == info[:5], "changed directory")
            path.rmdir()
        else:
            _check(current == info, "changed file")
            path.unlink()


def _read(path):
    saved = decode_evidence(read_local_regular_file(path, _LIMIT, expected=_private(path)))
    data = saved["body"]
    _check(data["version"] == 2 and saved["digest"] == _digest(data), "unsupported or damaged results journal")
    return data


@contextmanager
def _ledger(project, budget, *, create=False, write=False):
    import fcntl

    home = _home()
    if create:
        home.mkdir(mode=0o700, exist_ok=True)
    _check(home.resolve() == home and not _overlap(home, project.root), "unsafe results directory")
    _private(home, directory=True)
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        path = home / "ledger.json"
        if create and not present(path):
            data = {"version": 2, "projects": {}}
        else:
            data = _read(path)
        yield Ledger(project, data, budget)
    finally:
        os.close(fd)


def execute(project, args):
    _check(not project.profiled, "external results unavailable for isolated profiles")
    action = args.result_action
    budget = Budget(args.seconds, args.entries, args.bytes)
    with _ledger(project, budget, create=action == "connect", write=action != "audit") as ledger:
        if action == "connect":
            return ledger.connect(args.previous)
        _check(ledger.config is not None, "connect this project first")
        if action == "audit":
            return ledger.audit(args.inspect)
        if action == "policy":
            _check(args.budget >= 0, "negative budget")
            ledger.config.update(allow=sorted(set(args.allow)), budget=args.budget, wave=args.wave)
            ledger.save()
            return ledger.connect()
        if action == "publish":
            return ledger.publish(args)
        if action in ("clone", "accept-git"):
            from ai_task import result_copies

            return result_copies.issue(ledger, args) if action == "clone" else result_copies.accept(ledger, args)
        if action == "reference":
            return ledger.reference(args)
        if action == "duplicate":
            return ledger.duplicate(args)
        if action == "restore":
            return ledger.restore(args.id, Path(args.target))
        if action == "finish":
            return ledger.finish(ledger.rows[args.id])
        if action in ("maintain", "recover"):
            _check(args.idle, "guarantee downtime first")
            with _idle(project):
                if action == "recover":
                    return ledger.recover(ledger.rows[args.id])
                return ledger.maintain(args.apply)
        if action == "register":
            return ledger.register(args)
        row = ledger.rows[args.id]
        row["pinned"] = action == "pin"
        ledger.save()
        return {"id": args.id, "pinned": row["pinned"]}


def command(root, args):
    try:
        project = project_mode.resolve_project(root, check_state=False)
        _check(project.root == root and root.is_dir(), "use the primary project root")
        print(json.dumps(execute(project, args)))
    except _ERRORS as exc:
        reason = str(exc) if isinstance(exc, LifecycleError) else type(exc).__name__
        raise LifecycleError(f"external results unavailable, preserve data: {reason}") from exc


def add_parser(sub):
    parser = sub.add_parser("results", help="Account for explicitly issued external results")
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--entries", type=int, default=200000)
    parser.add_argument("--bytes", type=int, default=32 * 1024**3)
    parser.set_defaults(func=command)
    actions = parser.add_subparsers(dest="result_action", required=True)
    actions.add_parser("connect").add_argument("--previous")
    policy = actions.add_parser("policy")
    policy.add_argument("--allow", choices=["pilot", "acceptance", "dependency", "checkout"], action="append", default=[])
    clone = actions.add_parser("clone")
    clone.add_argument("path")
    clone.add_argument("--task", required=True)
    clone.add_argument("--tree", action="append", default=[])
    accept = actions.add_parser("accept-git")
    accept.add_argument("id")
    accept.add_argument("--result", required=True)
    accept.add_argument("--revision", required=True)
    duplicate = actions.add_parser("duplicate")
    duplicate.add_argument("id")
    duplicate.add_argument("--of", required=True)
    reference = actions.add_parser("reference")
    reference.add_argument("snapshot")
    reference.add_argument("--of", required=True)
    reference.add_argument("--task", required=True)
    restore = actions.add_parser("restore")
    restore.add_argument("id")
    restore.add_argument("target")
    policy.add_argument("--budget", type=int, default=0)
    policy.add_argument("--wave", action="store_true")
    publish = actions.add_parser("publish")
    publish.add_argument("id")
    publish.add_argument("--receipt", required=True)
    maintain = actions.add_parser("maintain")
    maintain.add_argument("--apply", required=True)
    maintain.add_argument("--idle", action="store_true")
    actions.add_parser("audit").add_argument("--inspect", action="append", default=[])
    register = actions.add_parser("register")
    register.add_argument("kind", choices=_KINDS)
    register.add_argument("path")
    for field in ("task", "producer", "purpose"):
        register.add_argument("--" + field, required=True)
    register.add_argument("--keep-seconds", type=int, default=0)
    register.add_argument("--reproducible", action="store_true")
    register.add_argument("--pin", action="store_true")
    recover = actions.add_parser("recover")
    recover.add_argument("id")
    recover.add_argument("--idle", action="store_true")
    for name in ("pin", "unpin", "finish"):
        actions.add_parser(name).add_argument("id")


@contextmanager
def _idle(project):
    from ai_task import issuance, runtime_state, writer_barrier
    from ai_task.resource_journal import Journal
    from ai_task.worktree_lock import worktree_maintenance_lock

    _check(project_mode.resolve_project(project.root, check_state=False) == project, "project changed")
    if project.mode == "legacy":
        app = project.root / ".ai-task"
        markers = ("config.toml", "policies", "policy-hashes.json", "state.json", "state.lock",
                   "runs", "packets", "worktrees", "lifecycle", "inbox.jsonl", "decisions.jsonl")
        _check(not present(app) or (app.is_dir() and not app.is_symlink()
                                   and not any(present(app / name) for name in markers)),
               "inspect legacy or incomplete runtime before cleanup")
        yield
        return
    _check(project_mode.ordinary_waves(project) and wave_retirement.enabled(project),
           "ordinary project with guaranteed wave downtime required")
    store = Journal(project.root, indexed=True, timeout=0)
    _check(store.project == project, "different project")
    with worktree_maintenance_lock(project.root, create=False), issuance.state_lock_v2(project, indexed=True):
        wave_retirement.check_idle_state(runtime_state.project_view(runtime_state._snapshot(store).state))
        with store._transaction() as db:
            status = writer_barrier._status(db)
            _check(not status["active"] and not status["reason"] and status["phase"] == "open"
                   and not db.execute("SELECT 1 FROM operations WHERE phase NOT IN ('confirmed','cancelled') LIMIT 1").fetchone()
                   and not db.execute("SELECT 1 FROM acceptances WHERE phase='intent' LIMIT 1").fetchone()
                   and not db.execute("SELECT 1 FROM output_heads WHERE pending IS NOT NULL LIMIT 1").fetchone(),
                   "unconfirmed writers or operations")
            yield


def boundary(project, outcome, phase, *, automatic=False, deadline=None, entries=None, size=None):
    """Keep local paths out of shared wave reports. Never invalidate accepted work."""
    if project.profiled:
        return
    try:
        if not present(_home() / "ledger.json"):
            return
        seconds = min(60, deadline - time.monotonic()) if deadline is not None else (60 if automatic else 5)
        budget = Budget(seconds, 200000 if entries is None else min(entries, 200000),
                        32 * 1024**3 if size is None else min(size, 32 * 1024**3))
        with _ledger(project, budget, write=automatic) as ledger:
            if ledger.config is None:
                return
            before = ledger.audit()
            after = before
            report = {"phase": phase, "before": before["groups"], "growth": before["growth"],
                      "budget": before["budget"], "applied": False, "removed": 0}
            if automatic and phase == "wave" and ledger.config["wave"] and outcome.get("close_status") == "clean":
                original = set(ledger.rows)
                try:
                    with _idle(project):
                        result = ledger.maintain(before["plan"], before=before)
                except _ERRORS as exc:
                    report["deferred"] = str(exc) if isinstance(exc, LifecycleError) else "inspect external results"
                    # Only persisted checkpoints count after a partial pass.
                    persisted = Ledger(project, _read(_home() / "ledger.json"), budget)
                    after = persisted.audit()
                    count = len(original - set(persisted.rows))
                    report.update(removed=count, applied=bool(count),
                                  delta=after["bytes"] - before["bytes"] if before["complete"] and after["complete"] else None)
                    outcome["changed"] |= bool(count)
                else:
                    after = result["after"]
                    report.update(applied=True, removed=len(result["removed"]), delta=result["delta"])
                    outcome["changed"] |= bool(result["removed"])
            reasons = {}
            for item in after["items"]:
                reason = item["reason"]
                reasons[reason] = reasons.get(reason, 0) + 1
            report.update(after=after["groups"], complete=after["complete"], retained=after["retained"],
                          skipped=after["skipped"], reasons=reasons, exceeded=after["exceeded"])
    except _ERRORS:
        report = {"phase": phase, "complete": False, "reason": "external inventory or idle window unavailable"}
    outcome["external_results"] = report
    if not report["complete"] or report.get("reasons", {}).get("eligible") or report.get("deferred"):
        report["next_action"] = "inspect ai-task results audit and retry in guaranteed downtime"
        if phase in ("close", "wave"):
            if outcome.get("close_status") == "clean":
                for health in (outcome, outcome["cleanup_health"]):
                    health.update(status="inspection_required", next_action=report["next_action"],
                                  complete=report["complete"], lower_bound=not report["complete"],
                                  reasons=["external results require inspection"])
            outcome["close_status"] = "cleanup_health_blocker"
