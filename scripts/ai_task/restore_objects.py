"""Bounded, resumable integrity proof for a published restore mapping."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ai_task.local_storage import (
    LocalStorageBoundReached,
    decode_evidence,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.preservation import (
    _git,
    _safe_relative,
    _verify_large_git_object,
    read_restore_payload,
)
from ai_task.runs import (
    WorktreeBudgetReached,
    note_worktree_proof_progress,
    worktree_operation_timeout,
)
from ai_task.state import _write_json_atomic

_OBJECT = re.compile(rb"[a-f0-9]{40}|[a-f0-9]{64}")
_BATCH_SIZE = 128
_BATCH_BYTES = 8 * 1024 * 1024
_KINDS = {b"040000": b"tree", b"100644": b"blob", b"100755": b"blob", b"120000": b"blob"}


class PublishedRestoreBound(WorktreeBudgetReached):
    """The published object's proof can continue on the next pass."""


def _objects(root: Path, record: dict[str, Any]) -> list[tuple[bytes, bytes]]:
    owned: dict[bytes, bytes] = {}

    def add(oid: bytes, kind: bytes) -> None:
        if not _OBJECT.fullmatch(oid):
            raise ValueError("published restore tree contains an invalid Git object id")
        previous = owned.get(oid)
        if previous is None:
            owned[oid] = kind
        elif previous != kind:
            raise ValueError("published restore tree uses conflicting Git object types")

    base = record["base"]
    for name in ("base", "index_commit", "work_commit", "results_commit"):
        add(record[name].encode(), b"commit")
    base_tree = _git(root, "rev-parse", base + "^{tree}").strip().decode()
    for tree in dict.fromkeys((base_tree, record["index_tree"], record["work_tree"], record["results_tree"])):
        add(tree.encode(), b"tree")
        entries = _git(root, "ls-tree", "-rtz", tree)
        for entry in entries.split(b"\0"):
            if not entry:
                continue
            worktree_operation_timeout()
            metadata, name = entry.split(b"\t", 1)
            _safe_relative(os.fsdecode(name))
            mode, kind, oid = metadata.split()
            if _KINDS.get(mode) != kind:
                raise ValueError("published restore tree contains unsupported Git objects")
            add(oid, kind)
    return sorted(owned.items())


def _local_identity(path: Path, mode: int) -> tuple[int, ...] | None:
    try:
        info = require_local_metadata(path)
    except FileNotFoundError:
        return None
    if stat.S_IFMT(info.st_mode) != mode:
        raise ValueError("unsupported or foreign Git object storage")
    if mode == stat.S_IFDIR:
        return info.st_dev, info.st_ino
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _local_store(root: Path) -> tuple[Path, tuple[int, ...]]:
    if any(os.environ.get(name) for name in ("GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                                              "GIT_QUARANTINE_PATH", "GIT_COMMON_DIR", "GIT_DIR")):
        raise ValueError("overridden Git object storage is unsupported for a published restore proof")
    common = root / ".git"
    resolved = os.fsdecode(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n"))
    if _local_identity(common, stat.S_IFDIR) is None or Path(resolved).resolve() != common.resolve():
        raise ValueError("published restore requires direct local Git object storage")
    store = common / "objects"
    identity = _local_identity(store, stat.S_IFDIR)
    if identity is None:
        raise ValueError("published restore Git object storage is missing")
    info = store / "info"
    if _local_identity(info, stat.S_IFDIR) and any(os.path.lexists(info / key) for key in ("alternates", "http-alternates")):
        raise ValueError("alternate Git object storage is unsupported for a published restore proof")
    return store, identity


def _store_signature(root: Path, graph: list[tuple[bytes, bytes]]) -> str:
    store, identity = _local_store(root)
    pack = store / "pack"
    packs = {}
    if _local_identity(pack, stat.S_IFDIR):
        with os.scandir(pack) as entries:
            for entry in entries:
                worktree_operation_timeout(1)
                packs[entry.name] = _local_identity(Path(entry.path), stat.S_IFREG)
    prefixes: dict[bytes, tuple[int, ...] | None] = {}
    loose = {}
    for oid, _ in graph:
        worktree_operation_timeout()
        prefix = oid[:2]
        directory = store / prefix.decode()
        if prefix not in prefixes:
            prefixes[prefix] = _local_identity(directory, stat.S_IFDIR)
        if prefixes[prefix]:
            found = _local_identity(directory / oid[2:].decode(), stat.S_IFREG)
            if found:
                loose[oid.decode()] = found
    return hashlib.sha256(json.dumps((identity, packs, loose), sort_keys=True).encode()).hexdigest()


def _check_batch(root: Path, requested: list[tuple[bytes, bytes]]) -> int:
    queries = b"".join(oid + b"\n" for oid, _ in requested)
    metadata = _git(root, "cat-file", "--batch-check", data=queries).splitlines()
    chosen = []
    total = 0
    if len(metadata) != len(requested):
        raise ValueError("published restore Git metadata response has the wrong size")
    for (oid, kind), header in zip(requested, metadata, strict=True):
        fields = header.split()
        if len(fields) != 3 or fields[:2] != [oid, kind] or not fields[2].isdigit():
            raise ValueError("published restore Git object is missing or invalid")
        size = int(fields[2])
        if chosen and total + size > _BATCH_BYTES:
            break
        try:
            worktree_operation_timeout(1, size)
        except WorktreeBudgetReached:
            if chosen:
                break
            raise
        if size > _BATCH_BYTES:
            _verify_large_git_object(root, oid, kind, size, "published restore Git object failed content verification")
            return 1
        chosen.append((oid, kind, size, header))
        total += size
    response = _git(root, "cat-file", "--batch", data=b"".join(oid + b"\n" for oid, _, _, _ in chosen))
    offset = 0
    for oid, kind, size, header in chosen:
        if not response.startswith(header + b"\n", offset):
            raise ValueError("published restore Git object header mismatch")
        start = offset + len(header) + 1
        offset = start + size + 1
        if response[offset - 1:offset] != b"\n":
            raise ValueError("published restore Git object body is incomplete")
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256", kind + b" " + str(size).encode() + b"\0")
        digest.update(memoryview(response)[start:offset - 1])
        if digest.hexdigest().encode() != oid:
            raise ValueError("published restore Git object failed content verification")
    if offset != len(response):
        raise ValueError("unexpected data in published restore Git object response")
    return len(chosen)


def verify_published_objects(
    root: Path, record_path: Path, record: dict[str, Any], *, retain_progress: bool = True,
    progress_path: Path | None = None, progress_context: str | None = None,
) -> Callable[[], None]:
    """Validate only objects the exact restore needs, retaining bounded progress."""
    receipt = None
    if retain_progress:
        receipt = progress_path or root / ".ai-task/runs" / record["run_id"] / "worktree-object-proof.json"
        for directory in (receipt.parent.parent.parent, receipt.parent.parent, receipt.parent):
            _local_identity(directory, stat.S_IFDIR)
    payload = read_restore_payload(root, record_path)
    if decode_evidence(payload) != record:
        raise ValueError("published restore record changed before object verification")
    try:
        _local_store(root)
        graph = _objects(root, record)
        storage = _store_signature(root, graph)
        binding = {"version": 1, "record_sha256": hashlib.sha256(payload).hexdigest(), "storage": storage}
        if progress_context is not None:
            binding["context"] = progress_context
        count = 0
        if receipt is not None and os.path.lexists(receipt):
            saved = json.loads(read_local_regular_file(receipt, 4096))
            if not isinstance(saved, dict) or saved.get("version") != 1 or type(saved.get("verified_objects")) is not int:
                raise ValueError("unknown published restore object proof")
            if all(saved.get(key) == value for key, value in binding.items()):
                count = saved["verified_objects"]
                if not 0 <= count <= len(graph):
                    raise ValueError("published restore object proof exceeds exact graph")
        while count < len(graph):
            count += _check_batch(root, graph[count:count + _BATCH_SIZE])
            if receipt is not None:
                _write_json_atomic(receipt, {**binding, "verified_objects": count})
                note_worktree_proof_progress()
    except (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired) as exc:
        reason = "published restore object validation reached its bound"
        if progress_path is None and str(exc) == "worktree maintenance entry bound reached":
            reason += "; a large restore may need cleanup --maintain --run-id with higher --max-entries"
        raise PublishedRestoreBound(reason) from exc

    def confirm() -> None:
        try:
            storage_changed = _store_signature(root, graph) != storage
        except (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired) as exc:
            raise PublishedRestoreBound("published restore object confirmation reached its bound") from exc
        if storage_changed:
            raise PublishedRestoreBound("published restore storage changed; its objects need rechecking")
        if read_restore_payload(root, record_path) != payload:
            raise ValueError("published restore record changed; retain the original checkout")

    confirm()
    return confirm
