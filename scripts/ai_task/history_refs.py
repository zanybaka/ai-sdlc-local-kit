"""Read-only cross-check of legacy manifests, private refs and their Git object bytes."""

from __future__ import annotations

import os
import re
import stat
from contextlib import contextmanager

from ai_task import tree_archive
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.maintenance_budget import BudgetExceeded, charge_metadata
from ai_task.migration_plan import _require, _token
from ai_task.preservation import RESTORE_RECORD_MAX_BYTES
from ai_task.project_mode import WORKTREE_PASS_BYTES, LifecycleError, present
from ai_task.publication import _directory
from ai_task.run_snapshots import _MAX_INPUT_BYTES, _MAX_MANIFEST_BYTES

_SNAP = "refs/ai-task/snapshots/"
_SAVE = "refs/ai-task/preserved/"
_PARTS = ("index", "work", "results")


@contextmanager
def _inspect(scan, label):
    try:
        yield
    except BudgetExceeded:
        raise
    except (OSError, ValueError, TypeError, KeyError, LifecycleError) as exc:
        scan.problem(f"historical {label}: {exc}")


def _read(scan, path, limit):
    scan.debit()
    with _directory(scan.root, path.parent):
        info = scan.watch(path)
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "aliased legacy manifest")
        scan.payload(info.st_size)
        data = decode_evidence(read_local_regular_file(path, limit, expected=info))
    _require(type(data.get("version")) is int and data["version"] == 1, "unsupported record version")
    return data


def _oid(value):
    _require(isinstance(value, str) and tree_archive._valid_oid(value), "invalid object identity")
    return value


def _children(scan, path):
    scan.watch(path)
    with _directory(scan.root, path) as fd, os.scandir(fd) as entries:
        for entry in entries:
            scan.debit()
            yield path / entry.name


def _records(scan, runs, expected, commits):
    base = scan.root / ".ai-task/preserved"
    if not present(base):
        return
    for folder in _children(scan, base):
        rid = folder.name
        with _inspect(scan, f"preservation {rid}"):
            if rid == ".gitkeep":
                info = scan.watch(folder)
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_size, "invalid placeholder")
                continue
            _require(_token(rid) and rid in runs, "unknown run")
            for path in _children(scan, folder):
                ref = f"{_SAVE}{rid}/{path.stem}"
                with _inspect(scan, ref):
                    _require(re.fullmatch(r"[a-f0-9]{32}\.json", path.name), "invalid record name")
                    record = _read(scan, path, RESTORE_RECORD_MAX_BYTES)
                    _require(record["run_id"] == rid and record["ref"] == ref, "wrong preservation owner")
                    branch = record["branch"]
                    _require(isinstance(branch, str) and branch.startswith("ai-task/") and _token(branch[8:])
                             and isinstance(runs[rid], dict) and runs[rid].get("worktree_branch") in (None, branch), "wrong preservation branch")
                    base_oid = _oid(record["base"])
                    commits.add(base_oid)
                    for part in _PARTS:
                        commit = _oid(record[part + "_commit"])
                        _oid(record[part + "_tree"])
                        expected[f"{ref}/{part}"] = commit
                        commits.add(commit)
                    yield ref, record


def _objects(scan, kind, ids):
    """Bound each batch before reading it and rehash Git framing, including packed objects."""
    if not ids:
        return
    deadline = scan.meter.deadline
    request = b"".join(oid.encode() + b"\n" for oid in ids)
    headers = tree_archive.git(scan.root, "cat-file", "--batch-check", data=request, deadline=deadline)
    charge_metadata(len(headers))
    group, total = [], 0
    for oid, header in zip(ids, headers.splitlines(), strict=True):
        scan.debit()
        prefix = f"{oid} {kind} ".encode()
        if not header.startswith(prefix) or not header[len(prefix):].isdigit():
            scan.problem(f"missing or invalid historical {kind} {oid}")
            continue
        size = int(header[len(prefix):])
        _require(size <= WORKTREE_PASS_BYTES, "oversized historical Git object")
        if total + size > WORKTREE_PASS_BYTES:
            yield from _batch(scan, kind, group)
            group, total = [], 0
        scan.payload(size)
        group.append((oid, size, header + b"\n"))
        total += size
    if group:
        yield from _batch(scan, kind, group)


def _batch(scan, kind, group):
    request = b"".join(oid.encode() + b"\n" for oid, _, _ in group)
    raw = tree_archive.git(scan.root, "cat-file", "--batch", data=request, deadline=scan.meter.deadline)
    offset = 0
    for oid, size, header in group:
        _require(raw.startswith(header, offset), "Git object header changed")
        offset += len(header)
        data = raw[offset:offset + size]
        offset += size
        _require(raw[offset:offset + 1] == b"\n" and tree_archive._oid(kind, data) == oid,
                 f"corrupt historical {kind} {oid}")
        offset += 1
        yield oid, data
    _require(offset == len(raw), "unexpected Git object bytes")


def _trees(scan, pending):
    trees, blobs = {}, set()
    while pending:
        following = set()
        for oid, raw in _objects(scan, "tree", pending):
            items = trees[oid] = {}
            offset, previous = 0, b""
            while offset < len(raw):
                scan.debit()
                end = raw.index(b"\0", offset)
                mode, name = raw[offset:end].split(b" ", 1)
                key = name + (b"/" if mode == b"40000" else b"")
                _require(mode in (b"40000", b"100644", b"100755", b"120000")
                         and name not in (b"", b".", b"..", b".git") and b"/" not in name
                         and previous < key and name not in items, "invalid historical Git tree")
                child = _oid(raw[end + 1:end + 21].hex())
                items[name] = (mode, child)
                (following if mode == b"40000" else blobs).add(child)
                previous, offset = key, end + 21
        pending = following - trees.keys()
    return trees, {oid: len(data) for oid, data in _objects(scan, "blob", blobs)}


def _snapshot(scan, snapshot, guard, trees, sizes):
    rows = []
    stack = [(b"", snapshot["tree"])]
    while stack:
        prefix, tree = stack.pop()
        _require(not prefix or trees[tree], "empty snapshot subtree")
        for name, (mode, oid) in trees[tree].items():
            scan.debit()
            if mode == b"40000":
                stack.append((prefix + name + b"/", oid))
            else:
                _require(mode != b"120000" and sizes[oid] <= _MAX_INPUT_BYTES, "unsupported snapshot file")
                rows.append({"path": os.fsdecode(prefix + name), "mode": mode.decode(), "blob": oid, "size": sizes[oid]})
    rows.sort(key=lambda item: item["path"])
    _require(snapshot["entries"] == rows and all(type(e["size"]) is int for e in snapshot["entries"])
             and type(snapshot["logical_bytes"]) is int and snapshot["logical_bytes"] == sum(e["size"] for e in rows),
             "snapshot manifest differs from Git tree")
    if "captured" in guard:
        _require(isinstance(guard["captured"], list) and sorted(guard["captured"]) == [e["path"] for e in rows],
                 "snapshot capture list changed")


def check(scan, runs: dict, refs: dict[str, str]) -> None:
    expected, snapshots, commits = {}, {}, set()
    for rid, run in runs.items():
        scan.debit()
        with _inspect(scan, f"snapshot {rid}"):
            _require(_token(rid) and isinstance(run, dict) and run["id"] == rid, "unknown run")
            guard = run.get("scope_guard", {})
            path = scan.root / ".ai-task/runs" / rid / "input-snapshot.json"
            _require(isinstance(guard, dict), "invalid scope guard")
            if not (present(path) or "snapshot_manifest" in guard or "snapshot_tree" in guard):
                continue
            ref = f"{_SNAP}{rid}/scope-pre"
            _require(guard["snapshot_manifest"] == path.relative_to(scan.root).as_posix(), "wrong snapshot path")
            expected[ref] = _oid(guard["snapshot_tree"])
            record = _read(scan, path, _MAX_MANIFEST_BYTES)
            _require(record["run_id"] == rid and record["kind"] == "scope-pre"
                     and record["ref"] == ref and record["tree"] == expected[ref], "wrong snapshot identity")
            snapshots[ref] = record, guard
    records = []
    with _inspect(scan, "preservation directory"):
        records.extend(_records(scan, runs, expected, commits))
    for ref, oid in expected.items():
        if refs.get(ref) != oid:
            scan.problem(f"missing or changed historical ref {ref}")
    for ref in refs:
        if ref.startswith((_SNAP, _SAVE)) and ref not in expected:
            scan.problem(f"unbound historical ref {ref}")
    if not commits and not snapshots:
        return
    with _inspect(scan, "Git objects"):
        roots = {record["tree"] for record, _ in snapshots.values()}
        identities = {}
        for oid, raw in _objects(scan, "commit", commits):
            headers = raw.split(b"\n\n", 1)[0].split(b"\n")
            _require(headers[0].startswith(b"tree "), "invalid commit tree header")
            tree = _oid(headers[0][5:].decode())
            roots.add(tree)
            identities[oid] = tree, [line[7:].decode() for line in headers if line.startswith(b"parent ")]
        for ref, record in records:
            for part in _PARTS:
                if identities.get(record[part + "_commit"]) != (record[part + "_tree"], [record["base"]]):
                    scan.problem(f"historical parent or tree mismatch {ref}/{part}")
        trees, sizes = _trees(scan, roots)
        for ref, (record, guard) in snapshots.items():
            with _inspect(scan, ref):
                _snapshot(scan, record, guard, trees, sizes)
