"""Resumable raw checkout capture for bounded terminal maintenance passes."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from ai_task.capture_ref_transaction import (
    capture_publication_exists,
    capture_publication_recovery_reason,
    capture_ref_values,
    guarded_ref_update,
    publish_capture_ref,
)
from ai_task.local_storage import decode_evidence, require_local_metadata
from ai_task.preservation import (
    _DISPOSABLE,
    _git,
    _identity,
    _intent_to_add_paths,
    _safe_relative,
    _verify_large_git_object,
    _worktree_change_paths,
    read_restore_payload,
    require_restore_refs,
)
from ai_task.project_mode import require_legacy
from ai_task.runs import (
    WorktreeBudgetReached,
    note_worktree_proof_progress,
    worktree_operation_timeout,
)


def _source(wt: Path, *, staged: str | None = None) -> tuple[dict[str, Any], dict[str, bytes]]:
    if staged is None:
        staged = _git(wt, "write-tree").decode().strip()
    lists = {
        "work": _git(wt, "ls-tree", "-r", "--name-only", "-z", staged),
        "results": _git(wt, "ls-files", "--others", "--exclude-standard", "-z"),
        "ignored": _git(wt, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"),
    }
    intent_to_add = _intent_to_add_paths(wt)
    anchor = {
        "base": _git(wt, "rev-parse", "HEAD").decode().strip(),
        "index_tree": staged,
        "intent_to_add": intent_to_add,
        "branch": _git(wt, "symbolic-ref", "--short", "HEAD").decode().strip(),
        "inventory": {key: hashlib.sha256(value).hexdigest() for key, value in lists.items()},
        "checkout": list(_identity(wt)[:2]),
        # The semantic change set is part of the anchor: a resumed pass
        # refuses a checkout whose tracked content moved, and the published
        # record keeps the list the seed planner trusts.
        "work_changed": _worktree_change_paths(wt, exclude=intent_to_add),
    }
    return anchor, lists


def _identity_text(path: Path) -> str:
    return json.dumps(_identity(path), separators=(",", ":"))


def _index_identity(wt: Path) -> str:
    path = Path(os.fsdecode(_git(wt, "rev-parse", "--path-format=absolute", "--git-path", "index").strip()))
    if not stat.S_ISREG(require_local_metadata(path).st_mode):
        raise ValueError("capture index is not a local regular file")
    return _identity_text(path)


def _require_publication_index(wt: Path, expected: str | None) -> None:
    if expected is None or _index_identity(wt) != expected:
        raise ValueError("capture publication index changed; retain checkout and inspect")


def _capture_tree_entries(blobs: set[bytes]) -> bytes:
    return b"".join(b"100644 blob " + oid + b"\t" + oid + b"\0" for oid in sorted(blobs))


def _checkpoint_files(directory: Path) -> dict:
    info = require_local_metadata(directory)
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("unverified capture checkpoint directory")
    result = {"directory": [info.st_dev, info.st_ino]}
    for name in ("capture.sqlite", "index"):
        identity = _identity(directory / name)
        if not identity or not stat.S_ISREG(identity[2]):
            raise ValueError("missing regular checkpoint file")
        result[name] = list(identity)
    return result


def _refs_digest(refs: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(refs, sort_keys=True).encode()).hexdigest()


def _publication_identity(wt: Path, directory: Path, anchor: str, batch: tuple) -> dict:
    info = require_local_metadata(directory / "capture.sqlite")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("capture checkpoint database is not a regular file")
    generation = require_local_metadata(directory)
    if not stat.S_ISDIR(generation.st_mode):
        raise ValueError("capture checkpoint generation is not a directory")
    return {
        "owner": wt.name, "original": f".ai-task/worktrees/{wt.name}",
        "checkout": json.loads(anchor)["checkout"],
        "generation": [generation.st_dev, generation.st_ino, info.st_dev, info.st_ino],
        "anchor_sha256": hashlib.sha256(anchor.encode()).hexdigest(),
        "batch": list(batch),
    }


def validate_pending_publication(wt: Path, directory: Path, receipt: dict) -> None:
    """Prove the exact staged batch and unchanged source before clearing a lock."""
    database = directory / "capture.sqlite"
    if not stat.S_ISREG(require_local_metadata(database).st_mode):
        raise ValueError("missing regular capture publication checkpoint database")
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
        deadline = time.monotonic() + worktree_operation_timeout()
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        db.execute("PRAGMA trusted_schema=OFF")
        batches = db.execute("SELECT first_row,last_row,tree,index_identity FROM publication LIMIT 2").fetchall()
        source = db.execute("SELECT anchor FROM source LIMIT 2").fetchall()
        if len(batches) != 1 or len(source) != 1:
            raise ValueError("capture generation has no exact staged publication")
        row, = batches
        first, last, tree, index_identity = row
        anchor, = source[0]
        ref = f"refs/ai-task/capture/{directory.name}/{first}"
        if receipt["refs"] != {ref: tree} or receipt["binding"] != _publication_identity(wt, directory, anchor, row):
            raise ValueError("capture publication checkpoint or batch identity changed")
        saved = json.loads(anchor)
        current, _ = _source(wt, staged=saved["index_tree"])
        _require_publication_index(wt, index_identity)
        if current != {key: value for key, value in saved.items() if key != "keep"}:
            raise ValueError("capture publication checkout changed")
        rows = db.execute(
            "SELECT f.rowid,f.path,f.oid,i.identity FROM files f LEFT JOIN identities i ON i.path=f.path"
            " WHERE f.rowid BETWEEN ? AND ? ORDER BY f.rowid LIMIT 129", (first, last),
        ).fetchall()
        if not rows or len(rows) > 128 or rows[0][0] != first or rows[-1][0] != last:
            raise ValueError("capture publication batch rows changed")
        for _, name, _, identity in rows:
            worktree_operation_timeout(1)
            if _identity_text(wt / _safe_relative(os.fsdecode(name))) != identity:
                raise ValueError("capture publication source path changed")
        blobs = {oid for _, _, oid, _ in rows if oid is not None}
        if not blobs or _git(wt, "ls-tree", "-z", tree) != _capture_tree_entries(blobs):
            raise ValueError("capture publication tree disagrees with staged batch")


class CheckoutCapture:
    """Commit captured paths and their temporary Git roots together per batch."""

    def __init__(self, root: Path, wt: Path, directory: Path, keep: list[str]):
        require_legacy(root)
        self.root = root
        self.wt = wt
        self.directory = directory
        self.ref = f"refs/ai-task/capture/{directory.name}"
        if capture_publication_exists(root, directory.name):
            raise ValueError(capture_publication_recovery_reason(directory.name))
        self.keep = [_safe_relative(name).as_posix() for name in keep]
        for name in self.keep:
            if not os.path.lexists(wt / name):
                raise ValueError(f"declared ignored result is missing: {name}")
        for item in directory.iterdir():
            if not stat.S_ISREG(require_local_metadata(item).st_mode):
                raise ValueError("unsupported capture checkpoint file")
        self.db = sqlite3.connect(directory / "capture.sqlite", timeout=0)
        try:
            self.generation = (_identity(directory)[:2], _identity(directory / "capture.sqlite")[:2])
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("CREATE TABLE IF NOT EXISTS source (anchor TEXT)")
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS publication"
                    " (first_row INTEGER, last_row INTEGER, tree TEXT, index_identity TEXT)"
                )
                existing = self.db.execute("SELECT anchor FROM source").fetchone()
                pending = self.db.execute("SELECT index_identity FROM publication LIMIT 1").fetchone()
                staged = None
                if pending:
                    _require_publication_index(wt, pending[0] if existing else None)
                    # The exact staged tree is already known. write-tree
                    # would replace the original index file even on a retry.
                    staged = json.loads(existing[0])["index_tree"]
                anchor, lists = _source(wt, staged=staged)
                anchor["keep"] = self.keep
                self.anchor = anchor
                if existing:
                    self._check_anchor(json.loads(existing[0]))
                else:
                    self._initialize(lists)
        except BaseException:
            self.db.close()
            raise

    def _check_anchor(self, saved: dict[str, Any]) -> None:
        if saved != self.anchor:
            raise ValueError("checkout changed since capture started; retain and inspect")

    def _initialize(self, lists: dict[str, bytes]) -> None:
        self.db.execute("CREATE TABLE files (path BLOB PRIMARY KEY, kind TEXT, mode TEXT, oid BLOB)")
        self.db.execute("CREATE INDEX pending ON files(mode)")
        self.db.execute("CREATE TABLE blobs (oid BLOB PRIMARY KEY, verified INTEGER DEFAULT 0)")
        self.db.execute("CREATE INDEX unchecked ON blobs(verified)")
        staged = _git(self.wt, "ls-tree", "-r", "-z", self.anchor["index_tree"])
        self.db.executemany("INSERT OR IGNORE INTO blobs(oid) VALUES (?)",
            ((line.split(b"\t", 1)[0].split()[2],) for line in staged.split(b"\0") if line))
        self.db.execute("CREATE TABLE identities (path BLOB PRIMARY KEY, identity TEXT)")
        for kind, names in lists.items():
            self.db.executemany("INSERT OR IGNORE INTO files(path,kind) VALUES (?,?)",
                ((name.rstrip(b"/"), kind) for name in names.split(b"\0") if name))
        self.db.executemany("INSERT OR IGNORE INTO files(path,kind) VALUES (?,'work')",
            ((os.fsencode(name),) for name in self.anchor["intent_to_add"]))
        self.db.execute("INSERT INTO source VALUES (?)", (json.dumps(self.anchor),))

    def _remember(self, path: Path, identity: str) -> None:
        self.db.execute("INSERT OR IGNORE INTO identities VALUES (?,?)",
            (os.fsencode(path.relative_to(self.wt)), identity))

    def _inspect(self, name: bytes, kind: str, parents: set[Path], identity: tuple[int, ...] | None):
        relative = _safe_relative(os.fsdecode(name))
        path = self.wt / relative
        for parent in path.parents:
            if parent in parents:
                break
            if parent.is_symlink():
                raise ValueError(f"symlink parent in retained path: {relative}")
            self._remember(parent, _identity_text(parent))
            parents.add(parent)
            if parent == self.wt:
                break
        if identity is None:
            if kind == "work":
                return path, "-", 0
            raise ValueError(f"checkout changed during capture: {relative}")
        require_local_metadata(path)
        mode = identity[2]
        if kind == "ignored":
            name_text = relative.as_posix()
            explicit = any(key == name_text or key.startswith(name_text + "/") for key in self.keep)
            covered = any(key == name_text or name_text.startswith(key + "/") for key in self.keep)
            if not explicit and stat.S_ISDIR(mode) and (
                relative.name in _DISPOSABLE or relative.as_posix() == ".ai-task/cache"
            ):
                return path, "-", 0
            if not covered and relative.name == ".DS_Store" and stat.S_ISREG(mode):
                return path, "-", 0
            if stat.S_ISDIR(mode):
                if os.path.lexists(path / ".git"):
                    raise ValueError(f"nested Git repository in retained result: {relative}")
                return path, "directory", 0
        if stat.S_ISLNK(mode):
            return path, "120000", 0
        if stat.S_ISREG(mode):
            return path, "100755" if mode & stat.S_IXUSR else "100644", identity[3]
        raise ValueError(f"unsupported retained path (directory, nested repository or special file): {relative}")

    def _batch(self, pending: list[tuple[int, bytes, str]]) -> None:
        parents: set[Path] = set()
        updates = []
        regular = []
        size = 0
        argument_bytes = 0
        for number, name, kind in pending:
            path = self.wt / _safe_relative(os.fsdecode(name))
            original = _identity(path)
            path, mode, length = self._inspect(name, kind, parents, original)
            argument_bytes += len(name) + 1
            if updates and (size + length > 8 * 1024 * 1024 or argument_bytes > 16000):
                break
            try:
                worktree_operation_timeout(1, length)
            except WorktreeBudgetReached:
                if updates:
                    break
                raise
            size += length
            before = json.dumps(original, separators=(",", ":"))
            self._remember(path, before)
            oid = None
            if mode == "directory":
                with os.scandir(path) as children:
                    self.db.executemany("INSERT OR IGNORE INTO files(path,kind) VALUES (?,'ignored')",
                        ((name + b"/" + os.fsencode(entry.name),) for entry in children))
            elif mode == "120000":
                oid = _git(self.wt, "hash-object", "-w", "--stdin", data=os.fsencode(os.readlink(path))).strip()
            elif mode != "-":
                regular.append(os.fsdecode(name))
            updates.append([mode, oid, number, path, before])
        # Git hashes raw files in one process and reuses existing blobs. Paths
        # arrive as separate arguments so newlines and leading dashes are safe.
        config = ("-c", "core.bigFileThreshold=8m") if size > 8 * 1024 * 1024 else ()
        hashes = iter(_git(self.wt, *config, "hash-object", "-w", "--no-filters", "--", *regular).splitlines() if regular else [])
        for row in updates:
            mode, _, _, path, before = row
            if mode in {"100755", "100644"}:
                row[1] = next(hashes)
            if _identity_text(path) != before:
                raise ValueError(f"checkout changed while reading: {path.relative_to(self.wt)}")
        blobs = {row[1] for row in updates if row[1]}
        if blobs:
            self.db.executemany("INSERT OR IGNORE INTO blobs(oid) VALUES (?)", ((oid,) for oid in blobs))
            tree = _git(self.wt, "mktree", "-z", data=_capture_tree_entries(blobs)).decode().strip()
            self.db.execute("INSERT INTO publication VALUES (?,?,?,?)",
                            (updates[0][2], updates[-1][2], tree, _index_identity(self.wt)))
        self.db.executemany("UPDATE files SET mode=?,oid=? WHERE rowid=?", (row[:3] for row in updates))

    def _publish_batch(self) -> None:
        batches = self.db.execute("SELECT first_row,last_row,tree,index_identity FROM publication LIMIT 2").fetchall()
        if not batches:
            return
        if len(batches) != 1:
            raise ValueError("capture checkpoint has multiple pending publications")
        batch, = batches
        first, _, oid, index_identity = batch
        _require_publication_index(self.wt, index_identity)
        anchor, = self.db.execute("SELECT anchor FROM source").fetchone()
        binding = _publication_identity(self.wt, self.directory, anchor, batch)
        try:
            publish_capture_ref(self.root, self.directory.name, f"{self.ref}/{first}", oid, binding)
        except (WorktreeBudgetReached, subprocess.TimeoutExpired) as exc:
            if capture_publication_exists(self.root, self.directory.name):
                raise ValueError(capture_publication_recovery_reason(self.directory.name)) from exc
            raise
        with self.db:
            self.db.execute("DELETE FROM publication")

    def _verify_blobs(self) -> None:
        # hash-object reuses an existing object without reading it back. Verify
        # the raw bytes of each distinct staged or captured blob before release.
        while rows := self.db.execute("SELECT oid FROM blobs WHERE verified=0 LIMIT 128").fetchall():
            requested = b"".join(oid + b"\n" for (oid,) in rows)
            metadata = _git(self.wt, "cat-file", "--batch-check", data=requested).splitlines()
            selected = []
            total = 0
            for (oid,), header in zip(rows, metadata, strict=True):
                fields = header.split()
                if len(fields) != 3 or fields[:2] != [oid, b"blob"]:
                    raise ValueError("captured Git blob is missing or invalid")
                size = int(fields[2])
                if selected and total + size > 8 * 1024 * 1024:
                    break
                try:
                    worktree_operation_timeout(1, size)
                except WorktreeBudgetReached:
                    if selected:
                        break
                    raise
                selected.append((oid, size, header))
                total += size
            if len(selected) == 1 and total > 8 * 1024 * 1024:
                self._verify_large_blob(selected[0][0], total)
                with self.db:
                    self.db.execute("UPDATE blobs SET verified=1 WHERE oid=?", (selected[0][0],))
                note_worktree_proof_progress()
                continue
            data = _git(self.wt, "cat-file", "--batch", data=b"".join(oid + b"\n" for oid, _, _ in selected))
            offset = 0
            for oid, size, header in selected:
                if not data.startswith(header + b"\n", offset):
                    raise ValueError("captured Git blob header mismatch")
                offset += len(header) + 1
                digest = hashlib.new("sha1" if len(oid) == 40 else "sha256", f"blob {size}\0".encode())
                digest.update(memoryview(data)[offset:offset + size])
                offset += size + 1
                if digest.hexdigest().encode() != oid:
                    raise ValueError("captured Git blob failed content verification; original retained")
            with self.db:
                self.db.executemany("UPDATE blobs SET verified=1 WHERE oid=?", ((oid,) for oid, _, _ in selected))

            note_worktree_proof_progress()

    def _verify_large_blob(self, oid: bytes, size: int) -> None:
        _verify_large_git_object(self.wt, oid, b"blob", size, "captured Git blob failed content verification; original retained")

    def incomplete_proof(self) -> dict:
        """Bind an interrupted database-only capture to its original generation."""
        proof = _database_proof(self.root, self.directory)
        if (tuple(proof["directory"][:2]), tuple(proof["database"][:2])) != self.generation:
            raise ValueError("interrupted capture generation changed")
        return proof

    def snapshot(self) -> dict[str, Any]:
        # A previous pass may have committed the rows without publishing their
        # pin. Finish this exact batch before selecting any new paths.
        self._publish_batch()
        while pending := self.db.execute(
            "SELECT rowid,path,kind FROM files WHERE mode IS NULL ORDER BY rowid LIMIT 128"
        ).fetchall():
            with self.db:
                self._batch(pending)
            note_worktree_proof_progress()
            self._publish_batch()
        self._verify_blobs()
        _git(self.wt, "hash-object", "-w", "-t", "tree", "--stdin", data=b"")
        snapshot = {key: self.anchor[key] for key in ("base", "index_tree", "intent_to_add")}
        index = self.directory / "index"
        for key, condition in (("work_tree", "kind='work'"), ("results_tree", "kind!='work'")):
            _git(self.wt, "read-tree", "--empty", index=index)
            # Semgrep sqlalchemy-execute-raw-query is a false positive: this is sqlite3, and the
            # appended condition is one of two literals from the tuple above.
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            entries = self.db.execute("SELECT mode,oid,path FROM files WHERE oid IS NOT NULL AND " + condition)
            data = b"".join(mode.encode() + b" " + oid + b"\t" + path + b"\0" for mode, oid, path in entries)
            _git(self.wt, "update-index", "-z", "--index-info", data=data, index=index)
            snapshot[key] = _git(self.wt, "write-tree", index=index).decode().strip()
        snapshot["ignored_results"] = sorted(
            os.fsdecode(path)
            for (path,) in self.db.execute(
                "SELECT path FROM files WHERE kind='ignored' AND oid IS NOT NULL"
            )
        )
        snapshot["work_changed"] = list(self.anchor["work_changed"])
        files = _checkpoint_files(self.directory)
        if (tuple(files["directory"]), tuple(files["capture.sqlite"][:2])) != self.generation:
            raise ValueError("capture generation changed before publication")
        refs = capture_ref_values(self.root, self.directory.name)
        snapshot["capture"] = {"files": files, "refs_sha256": _refs_digest(refs)}
        return snapshot

    def verify(self) -> None:
        anchor, _ = _source(self.wt)
        if anchor != {key: value for key, value in self.anchor.items() if key != "keep"}:
            raise ValueError("checkout changed during preservation; retained version kept")
        for n, (raw, identity) in enumerate(self.db.execute("SELECT path,identity FROM identities")):
            if n % 128 == 0:
                worktree_operation_timeout()
            if _identity_text(self.wt / os.fsdecode(raw)) != identity:
                raise ValueError(f"checkout changed during preservation: {os.fsdecode(raw)}")

    def verified_files(self) -> dict[str, list[int]]:
        """Return captured byte identities after verify has checked the source."""
        return {
            os.fsdecode(path): json.loads(identity)
            for path, identity in self.db.execute(
                "SELECT f.path, i.identity FROM files f JOIN identities i ON i.path=f.path WHERE f.oid IS NOT NULL"
            )
        }


def _require_covered_batches(root: Path, staging: Path, refs: dict[str, str], record: dict) -> None:
    if not refs:
        return
    available = set()
    for key in ("index_tree", "work_tree", "results_tree"):
        listing = _git(root, "ls-tree", "-rz", record[key])
        worktree_operation_timeout(bytes_count=len(listing))
        for entry in listing.split(b"\0"):
            if entry:
                worktree_operation_timeout(1)
                _, kind, oid = entry.split(b"\t", 1)[0].split()
                if kind == b"blob":
                    available.add(oid)
    # Each numbered tree starts at the producer's first row and spans at
    # most 128 rows. Rebuild the exact Git tree ID without a process per ref.
    batches = sorted((int(name.rsplit("/", 1)[1]), tree) for name, tree in refs.items())
    with closing(sqlite3.connect((staging / "capture.sqlite").as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        deadline = time.monotonic() + worktree_operation_timeout()
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        for i, (start, tree) in enumerate(batches):
            worktree_operation_timeout(1)
            if not 0 < start < 2**63 - 128:
                raise ValueError("invalid capture batch number")
            stop = min(start + 128, batches[i + 1][0]) if i + 1 < len(batches) else start + 128
            rows = db.execute("SELECT oid FROM files WHERE rowid>=? AND rowid<? AND oid IS NOT NULL", (start, stop))
            blobs = {oid for (oid,) in rows}
            if not blobs or not blobs <= available:
                raise ValueError("capture pins bytes absent from preservation")
            raw = b"".join(b"100644 " + oid + b"\0" + bytes.fromhex(oid.decode()) for oid in sorted(blobs))
            digest = hashlib.new("sha1" if len(tree) == 40 else "sha256", f"tree {len(raw)}\0".encode() + raw)
            if digest.hexdigest() != tree:
                raise ValueError("numbered capture ref differs from the preserved batch")


def _database_proof(root: Path, staging: Path) -> dict:
    directory = _identity(staging)
    database = _identity(staging / "capture.sqlite")
    if not directory or not stat.S_ISDIR(directory[2]) or not database or not stat.S_ISREG(database[2]):
        raise ValueError("missing capture database or directory")
    if any(entry.name != "capture.sqlite" for entry in staging.iterdir()):
        raise ValueError("unbound files in interrupted capture")
    return {"directory": list(directory), "database": list(database),
            "refs_sha256": _refs_digest(capture_ref_values(root, staging.name))}


def retire_published_checkpoint(
    root: Path, checkpoint: str, other_ids: set[str], *,
    expected_refs: bytes | None = None, survivor: dict | None = None,
    database_proof: dict | None = None,
    transaction_binding: dict | None = None, record: dict | None = None,
) -> None:
    """Remove one disposable checkpoint after immutable preservation validates."""
    require_legacy(root)
    if not re.fullmatch(r"[0-9a-f]{32}", checkpoint):
        raise ValueError("invalid capture checkpoint identity")
    if checkpoint in other_ids:
        raise ValueError("another run references this checkpoint")
    if capture_publication_exists(root, checkpoint):
        raise ValueError("prepared capture publication remains; recover it before retirement")
    parent = root / ".ai-task/cleanup/captures"
    staging = parent / checkpoint
    for path in (root / ".ai-task", parent.parent, parent):
        if path.is_symlink():
            raise ValueError("symlinked capture checkpoint parent")
    entries = {}
    directory_identity = _identity(staging)
    if os.path.lexists(staging):
        if not stat.S_ISDIR(require_local_metadata(staging).st_mode):
            raise ValueError("unverified capture checkpoint directory")
        for path in staging.iterdir():
            if (
                path.name not in {"capture.sqlite", "index", "record.json"}
                or not stat.S_ISREG(require_local_metadata(path).st_mode)
            ):
                raise ValueError("unknown files in capture checkpoint")
            entries[path] = _identity(path)
    prefix = f"refs/ai-task/capture/{checkpoint}"
    refs = _git(
        root,
        "for-each-ref",
        "--format=%(refname) %(objectname) %(objecttype) %(symref)",
        prefix + "/",
    )
    if expected_refs is not None and refs != expected_refs:
        raise ValueError("capture refs changed during proof; retain checkpoint")
    commands = []
    selected = {}
    for line in refs.splitlines():
        ref, oid, kind, *symbolic = line.split()
        if (
            symbolic or kind != b"tree"
            or not re.fullmatch(re.escape(prefix.encode()) + rb"/[0-9]+", ref)
        ):
            raise ValueError("unrecognized capture checkpoint ref")
        commands.append(b"option no-deref\ndelete " + ref + b" " + oid + b"\n")
        selected[ref.decode()] = oid.decode()
    if directory_identity is None and not selected:
        return

    def confirm() -> None:
        if _identity(staging) != directory_identity or any(_identity(p) != value for p, value in entries.items()):
            raise ValueError("capture checkpoint changed during retirement")
        if record is not None:
            proof = record.get("capture")
            if (
                not isinstance(proof, dict) or proof.get("files") != _checkpoint_files(staging)
                or (selected and proof.get("refs_sha256") != _refs_digest(selected))
            ):
                raise ValueError("unproved capture directory or numbered refs; retain checkpoint")
            path = root / ".ai-task/preserved" / record["run_id"] / (checkpoint + ".json")
            payload = read_restore_payload(root, path)
            if (
                not os.path.samefile(staging / "record.json", path) or decode_evidence(payload) != record
                or (transaction_binding and hashlib.sha256(payload).hexdigest() != transaction_binding["record_sha256"])
            ):
                raise ValueError("capture does not own this published record")
            require_restore_refs(root, record)
        elif survivor is not None and expected_refs is not None and database_proof is not None:
            if (
                set(entries) != {staging / "capture.sqlite"}
                or database_proof["directory"] != list(directory_identity)
                or database_proof["database"] != list(entries[staging / "capture.sqlite"])
                or database_proof["refs_sha256"] != _refs_digest(selected)
            ):
                raise ValueError("interrupted capture changed during retirement")
            version = survivor["ref"].rsplit("/", 1)[1]
            path = root / ".ai-task/preserved" / survivor["run_id"] / (version + ".json")
            if decode_evidence(read_restore_payload(root, path)) != survivor:
                raise ValueError("surviving restore mapping changed")
            require_restore_refs(root, survivor)
        else:
            raise ValueError("capture retirement lacks a validated preservation mapping")

    confirm()
    _require_covered_batches(root, staging, selected, record or survivor)
    if transaction_binding is not None and survivor is None:
        from ai_task.capture_ref_transaction import delete_capture_refs

        delete_capture_refs(root, checkpoint, selected, transaction_binding, before_commit=confirm)
    elif commands:
        mapping = record or survivor
        for key in ("index", "work", "results"):
            oid = mapping[key + "_commit"]
            commands.append(f"option no-deref\nupdate {mapping['ref']}/{key} {oid} {oid}\n".encode())
        guarded_ref_update(root, b"".join(commands), confirm)
    confirm()
    for path, identity in entries.items():
        if _identity(staging)[:2] != directory_identity[:2] or _identity(path) != identity:
            raise ValueError("capture entry changed before removal")
        path.unlink()
    if directory_identity is not None:
        staging.rmdir()


def retire_redundant_checkpoint(
    root: Path, checkpoint: str, identity: list[int], record: dict[str, Any], other_ids: set[str], *,
    dry_run: bool = False, expected_proof: dict | None = None,
) -> None:
    """Prove a released checkout's capture is covered by a validated restore record."""
    require_legacy(root)
    if not re.fullmatch(r"[0-9a-f]{32}", checkpoint) or checkpoint in other_ids:
        raise ValueError("capture checkpoint identity is invalid or shared")
    _require_unlocked_capture(root, checkpoint)
    staging = root / ".ai-task/cleanup/captures" / checkpoint
    prefix = f"refs/ai-task/capture/{checkpoint}/"
    refs = _git(root, "for-each-ref", "--format=%(refname) %(objectname) %(objecttype) %(symref)", prefix)
    if not os.path.lexists(staging) and not refs:
        return
    for path in (root / ".ai-task", staging.parent.parent, staging.parent, staging):
        if not stat.S_ISDIR(require_local_metadata(path).st_mode):
            raise ValueError("capture checkpoint directory is not local")
    database = staging / "capture.sqlite"
    if not stat.S_ISREG(require_local_metadata(database).st_mode):
        raise ValueError("capture checkpoint has no regular producer database")
    proof = _database_proof(root, staging)
    if expected_proof is not None and expected_proof != proof:
        raise ValueError("superseded capture generation or refs changed")
    before = _identity(database)
    trees: dict[str, dict[bytes, tuple[bytes, bytes, bytes]]] = {}
    available: set[bytes] = set()
    for name in ("index", "work", "results"):
        entries = _git(root, "ls-tree", "-rtz", record[name + "_tree"])
        worktree_operation_timeout(bytes_count=len(entries))
        tree = trees[name] = {}
        for entry in entries.split(b"\0"):
            if entry:
                worktree_operation_timeout(1)
                meta, path = entry.split(b"\t", 1)
                mode, kind, oid = meta.split()
                tree[path] = (mode, kind, oid)
                if kind == b"blob":
                    available.add(oid)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        deadline = time.monotonic() + worktree_operation_timeout()
        db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        anchors = db.execute("SELECT anchor FROM source LIMIT 2").fetchall()
        if len(anchors) != 1:
            raise ValueError("capture has no unique source anchor")
        anchor = json.loads(anchors[0][0])
        if (
            not isinstance(anchor, dict) or anchor.get("checkout") != identity
            or any(key not in anchor or anchor[key] != record.get(key)
                   for key in ("branch", "base", "index_tree", "intent_to_add", "work_changed"))
            or anchor.get("keep") != record.get("keep_ignored")
        ):
            raise ValueError("capture source does not match the preserved checkout")
        for path, kind, mode, oid in db.execute("SELECT path,kind,mode,oid FROM files"):
            worktree_operation_timeout(1)
            if kind not in {"work", "results", "ignored"} or not isinstance(path, bytes):
                raise ValueError("capture has an unknown file row")
            saved = trees["work" if kind == "work" else "results"].get(path)
            if mode == "-" and oid is None and saved is None:
                continue
            if mode is None and oid is None and saved is not None:
                continue  # No bytes captured yet and the path survives.
            if mode == "directory" and oid is None and saved and saved[1] == b"tree":
                continue
            if not isinstance(mode, str) or not isinstance(oid, bytes) or saved != (mode.encode(), b"blob", oid):
                raise ValueError("different file versions: capture contains a path, mode or file version absent from preservation")
        for (oid,) in db.execute("SELECT oid FROM blobs"):
            worktree_operation_timeout(1)
            if oid not in available:
                raise ValueError("capture database points to bytes absent from preservation")
    for line in refs.splitlines():
        ref, tree, kind, *symbolic = line.split()
        if symbolic or kind != b"tree" or not re.fullmatch(re.escape(prefix.encode()) + rb"[0-9]+", ref):
            raise ValueError("unrecognized capture checkpoint ref")
        entries = _git(root, "ls-tree", "-z", tree.decode())
        worktree_operation_timeout(bytes_count=len(entries))
        for entry in entries.split(b"\0"):
            if entry:
                worktree_operation_timeout(1)
                meta, path = entry.split(b"\t", 1)
                mode, kind, oid = meta.split()
                if mode != b"100644" or kind != b"blob" or path != oid or oid not in available:
                    raise ValueError("capture pins bytes absent from preservation")
    if _identity(database) != before:
        raise ValueError("capture database changed during proof; retain checkpoint")
    if not dry_run:
        retire_published_checkpoint(root, checkpoint, other_ids, expected_refs=refs, survivor=record,
                                    database_proof=proof)


def _require_unlocked_capture(root: Path, checkpoint: str) -> None:
    if capture_publication_exists(root, checkpoint):
        raise ValueError("prepared capture publication remains; recover it before retirement")
    common = Path(os.fsdecode(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()))
    folder = common / "refs/ai-task/capture" / checkpoint
    for path in (common, folder.parent.parent.parent, folder.parent.parent, folder.parent, folder):
        try:
            if not stat.S_ISDIR(require_local_metadata(path).st_mode):
                raise ValueError("capture lock ancestry is not a local Git directory")
        except FileNotFoundError:
            return
    with os.scandir(folder) as entries:
        for entry in entries:
            worktree_operation_timeout(1)
            if entry.name.endswith(".lock"):
                raise ValueError("unproved capture lock; retain checkpoint and earlier refs")
