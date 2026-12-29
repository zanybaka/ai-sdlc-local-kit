"""Explicit, local preservation of one inactive disposable checkout."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import suppress
from pathlib import Path
from typing import Any

from ai_task._shared import pid_alive
from ai_task.local_storage import (
    LocalStorageBoundReached,
    decode_evidence,
    open_local_regular_file,
    read_local_regular_file,
    require_local_git,
    require_local_metadata,
    require_local_tree,
    require_local_worktree,
)
from ai_task.project_mode import require_legacy
from ai_task.runs import (
    WorktreeBudgetReached,
    release_run_worktree,
    remove_run_worktree,
    worktree_keep_reason,
    worktree_operation_timeout,
)
from ai_task.state import load_state
from ai_task.worktree_lock import WorktreeMaintenanceLease, worktree_maintenance_lock

RESTORE_RECORD_MAX_BYTES = 8 * 1024 * 1024

# Rebuildable directories that may be skipped during ignored-file collection.
_DISPOSABLE = {
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}


class ReceiptAssessmentBound(WorktreeBudgetReached):
    """This receipt-only attempt stopped before publishing a restore record."""


def _git(
    cwd: Path,
    *args: str,
    data: bytes | None = None,
    index: Path | None = None,
    timeout: float = 60,
) -> bytes:
    from ai_task.profile_queries import consult

    inspection = consult(cwd, args, min(timeout, worktree_operation_timeout()), index=index, data=data)
    if inspection is not None:
        code, result = inspection
        if code:
            raise ValueError("unconfirmed Git inspection")
        return result
    env = {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        input=data,
        capture_output=True,
        check=False,
        timeout=min(timeout, worktree_operation_timeout()),
    )
    if result.returncode:
        raise ValueError(
            (result.stderr or result.stdout).decode(errors="replace").strip()
            or "Git preservation command failed"
        )
    return result.stdout


def _verify_large_git_object(root: Path, oid: bytes, kind: bytes, size: int, error_message: str) -> None:
    """Hash the complete object using a bounded, owned streaming process."""
    timeout = worktree_operation_timeout()
    producer = subprocess.Popen(
        ["git", "-c", "core.bigFileThreshold=8m", "cat-file", kind.decode(), oid.decode()],
        cwd=root, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"},
    )
    timer = threading.Timer(timeout, producer.kill)
    timer.start()
    try:
        digest = hashlib.new("sha1" if len(oid) == 40 else "sha256", kind + b" " + str(size).encode() + b"\0")
        total = 0
        while chunk := producer.stdout.read(1024 * 1024):
            total += len(chunk)
            digest.update(chunk)
            worktree_operation_timeout()
        code = producer.wait(timeout=worktree_operation_timeout())
        if code or total != size or digest.hexdigest().encode() != oid:
            raise ValueError(error_message)
    finally:
        timer.cancel()
        timer.join()
        producer.stdout.close()
        if producer.poll() is None:
            producer.kill()
        producer.wait(timeout=5)


def _paths(data: bytes) -> list[str]:
    return [os.fsdecode(item) for item in data.split(b"\0") if item]


def _intent_to_add_paths(wt: Path) -> list[str]:
    """Return stage-zero intent-to-add paths without changing the real index."""
    visible = set(
        _paths(
            _git(
                wt,
                "diff",
                "--cached",
                "--name-only",
                "-z",
                "--ita-visible-in-index",
            )
        )
    )
    invisible = set(
        _paths(
            _git(
                wt,
                "diff",
                "--cached",
                "--name-only",
                "-z",
                "--ita-invisible-in-index",
            )
        )
    )
    return sorted(visible - invisible)


def _flagged_index_differs(wt: Path, name: str, mode: bytes, oid: bytes) -> bool:
    """Deliberate content/mode check for entries ``diff-files`` cannot see.

    skip-worktree and assume-valid flags hide working edits from index diffs;
    each flagged path is compared explicitly so a real change is never
    silently absent from the preserved change set.
    """

    path = wt / _safe_relative(name)
    if not os.path.lexists(path):
        return True
    current = path.lstat().st_mode
    if mode == b"120000":
        if not stat.S_ISLNK(current):
            return True
        actual = _git(
            wt,
            "hash-object",
            "--stdin",
            data=os.fsencode(os.readlink(path)),
        ).strip()
    elif mode in (b"100644", b"100755"):
        if not stat.S_ISREG(current):
            return True
        if bool(current & stat.S_IXUSR) != (mode == b"100755"):
            return True
        # File arguments go through the checkout's own filters, so a clean
        # CRLF working file still equals its normalized index blob.
        actual = _git(wt, "hash-object", "-t", "blob", "--", name).strip()
    else:
        return True
    return actual != oid


def _worktree_change_paths(wt: Path, exclude: Iterable[str] = ()) -> list[str]:
    """Index-vs-worktree changed paths under the checkout's own Git semantics.

    ``diff-files --name-only`` alone is stat-racy and reports clean converted
    files (for example checked-out CRLF) as dirty until the index is
    refreshed. A copy of the real index is refreshed instead, so the native
    content comparison reports only genuine content/mode changes while the
    real index keeps its exact bytes and flags. skip-worktree/assume-valid
    entries hide from ``diff-files`` and are compared deliberately.
    """

    flagged: dict[str, tuple[bytes, bytes, bytes]] = {}
    for record in _git(wt, "ls-files", "-s", "-v", "-z").split(b"\0"):
        if not record:
            continue
        info, name = record.split(b"\t", 1)
        tag, mode, oid, stage = info.split()
        if tag != b"H" or stage != b"0":
            flagged[os.fsdecode(name)] = (mode, oid, stage)
    git_dir = _git(wt, "rev-parse", "--absolute-git-dir").decode().strip()
    source_index = Path(git_dir) / "index"
    if not source_index.is_file():
        raise ValueError("checkout index is missing; cannot measure work changes")
    changed: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="preserve-index-") as temp:
        copy = Path(temp) / "index"
        shutil.copyfile(source_index, copy)
        try:
            _git(wt, "update-index", "--refresh", index=copy)
        except ValueError:
            # refresh exits nonzero on genuine differences but still updates
            # the copied stat info for every content-clean entry.
            pass
        changed = set(
            _paths(_git(wt, "diff-files", "--name-only", "-z", index=copy))
        )
    for name, (mode, oid, stage) in flagged.items():
        worktree_operation_timeout(1)
        if stage != b"0" or _flagged_index_differs(wt, name, mode, oid):
            changed.add(name)
    return sorted(changed - set(exclude))


def _safe_relative(value: str) -> Path:
    path = Path(value)
    if not value or path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        raise ValueError(f"unsafe retained path: {value!r}")
    return path


def _owned_checkout(
    root: Path, run: dict[str, Any], *, allow_missing: bool = False,
    receipt_owned: bool = False, state: dict | None = None,
) -> Path:
    run_id = str(run.get("id", ""))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError("invalid run id for preservation")
    expected = Path(".ai-task") / "worktrees" / run_id
    if run.get("worktree_path") != expected.as_posix():
        raise ValueError("preservation requires the run's exact managed checkout path")
    wt = root / expected
    require_local_worktree(root, wt, deadline=time.monotonic() + worktree_operation_timeout(), preserve=True)
    for path in (root / ".ai-task", wt.parent, wt):
        if path.is_symlink():
            raise ValueError("symlinked managed checkout paths cannot be preserved")
    if receipt_owned:
        # the caller validated a creation receipt (schema, exact
        # path/dev/inode identity, dead creator, no run row); that proof
        # replaces the run-status checks, and the Git barriers below apply.
        if allow_missing and not wt.exists():
            return wt
    else:
        if run.get("status") not in {"done", "failed", "dry_run", "backend_unusable", "superseded"}:
            raise ValueError("run is not terminal; finish review or recovery first")
        if pid_alive(run.get("pid")):
            raise ValueError("run process is still alive")
        if allow_missing and not wt.exists():
            return wt
    reason = worktree_keep_reason(root, run, force=True, local_checked=True, receipt_owned=receipt_owned)
    if reason:
        raise ValueError(reason)
    if not wt.is_dir():
        raise ValueError("managed checkout is missing")
    common = (
        _git(wt, "rev-parse", "--path-format=absolute", "--git-common-dir")
        .decode()
        .strip()
    )
    root_common = (
        _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        .decode()
        .strip()
    )
    if Path(common).resolve() != Path(root_common).resolve():
        raise ValueError("checkout belongs to a foreign Git repository")
    if _git(wt, "rev-parse", "--show-toplevel").strip() != os.fsencode(
        str(wt.resolve())
    ):
        raise ValueError("path is not a registered checkout root")
    for entry in _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0"):
        if entry.startswith(b"worktree " + os.fsencode(str(wt.resolve())) + b"\0"):
            if any(line.startswith(b"locked") for line in entry.split(b"\0")):
                raise ValueError(
                    "checkout is locked; unlock it explicitly before preservation"
                )
            break
    else:
        raise ValueError("checkout is not registered with this repository")
    latest = (load_state(root) if state is None else state).get("runs", {}).get(run_id)
    if latest is not None and any(
        latest.get(key) != run.get(key)
        for key in ("status", "pid", "worktree_path", "worktree_branch")
    ):
        raise ValueError(
            "run ownership or activity changed; reload its state before preservation"
        )
    if any(
        line.startswith(b"160000 ")
        for line in _git(wt, "ls-tree", "-r", "HEAD").splitlines()
    ):
        raise ValueError(
            "base contains submodules; retain their separate Git objects first"
        )
    return wt


def _identity(path: Path) -> tuple[int, ...] | None:
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    return (
        value.st_dev,
        value.st_ino,
        value.st_mode,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _preserved_tree(wt: Path, tree: str) -> dict[str, tuple[bytes, bytes]]:
    entries = {}
    for row in _git(wt, "ls-tree", "-r", "-z", tree).split(b"\0"):
        if not row:
            continue
        metadata, name = row.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        if kind != b"blob":
            raise ValueError("unsupported object in preserved checkout tree")
        entries[_safe_relative(os.fsdecode(name)).as_posix()] = (mode, oid)
    return entries


def _preserved_blob_matches(path: Path, mode: bytes, oid: bytes) -> bool:
    info = require_local_metadata(path)
    if stat.S_ISLNK(info.st_mode):
        if mode != b"120000":
            return False
        data = os.fsencode(os.readlink(path))
        size = len(data)
    elif stat.S_ISREG(info.st_mode):
        expected_mode = b"100755" if info.st_mode & stat.S_IXUSR else b"100644"
        if mode != expected_mode:
            return False
        data = None
        size = info.st_size
    else:
        return False
    worktree_operation_timeout(bytes_count=size)
    # Semgrep insecure-hash-algorithm-sha1 is a false positive: SHA-1 here recomputes the git
    # object id of a SHA-1 repository to compare it, it protects nothing.
    # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    digest = hashlib.sha1(usedforsecurity=False) if len(oid) == 40 else hashlib.sha256()
    digest.update(b"blob " + str(size).encode() + b"\0")
    if data is not None:
        digest.update(data)
    else:
        with open_local_regular_file(path, expected=info) as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                worktree_operation_timeout()
                digest.update(chunk)
    return digest.hexdigest().encode() == oid


def verify_preserved_checkout(
    wt: Path, record: dict[str, Any], *, verified: dict[str, list[int]] | None = None,
    allow_missing_files: bool = False,
    before_final_check: Callable[[], None] | None = None,
    keep_ignored: list[str] | None = None,
) -> tuple[dict[str, int], Callable[[], None]]:
    """Check current source and index against the immutable raw restore trees."""
    if _git(wt, "rev-parse", "HEAD").strip() != record["base"].encode():
        raise ValueError("checkout HEAD changed after preservation")
    intent = set(_intent_to_add_paths(wt))
    if intent != set(record.get("intent_to_add", ())):
        raise ValueError("checkout intent-to-add paths changed after preservation")
    original_index = _git(wt, "ls-files", "--stage", "-z")
    index = {}
    for row in original_index.split(b"\0"):
        if not row:
            continue
        meta, raw_name = row.split(b"\t", 1)
        mode, oid, stage = meta.split()
        name = os.fsdecode(raw_name)
        if stage != b"0":
            raise ValueError("checkout index conflicts after preservation")
        if name not in intent:
            index[name] = (mode, oid)
    if index != _preserved_tree(wt, record["index_tree"]):
        raise ValueError("checkout index changed after preservation")
    expected = _preserved_tree(wt, record["work_tree"])
    expected.update(_preserved_tree(wt, record["results_tree"]))
    identities: dict[str, Any] = {}
    _remember(wt, ".", identities)
    keep = record["keep_ignored"] if keep_ignored is None else keep_ignored
    def inventory() -> set[str]:
        paths = set(_paths(_git(wt, "ls-files", "--others", "--exclude-standard", "-z")))
        paths.update(_ignored_results(wt, keep, identities, allow_missing=allow_missing_files))
        paths.update(name for name in index.keys() | intent if os.path.lexists(wt / _safe_relative(name)))
        return paths

    actual = inventory()
    if not actual <= expected.keys() or (not allow_missing_files and actual != expected.keys()):
        raise ValueError("checkout paths changed after preservation")
    if verified is None:
        verified = {}
    for name, (mode, oid) in expected.items():
        if name not in actual:
            continue
        worktree_operation_timeout(1)
        path = wt / _safe_relative(name)
        for parent in path.parents:
            if parent == wt:
                break
            if parent.is_symlink():
                raise ValueError(f"symlink parent in retained path: {name}")
        _remember(wt, name, identities)
        current = identities[name]
        if current is None:
            raise ValueError(f"checkout path disappeared while checking: {name}")
        require_local_metadata(path)
        if verified.get(name) != list(current):
            if not _preserved_blob_matches(path, mode, oid):
                raise ValueError(f"checkout content changed after preservation: {name}")
            if _identity(path) != current:
                raise ValueError(f"checkout changed during retained content verification: {name}")
            verified[name] = list(current)
    def recheck_index_and_paths() -> None:
        if (
            inventory() != actual
            or _git(wt, "rev-parse", "HEAD").strip() != record["base"].encode()
            or set(_intent_to_add_paths(wt)) != intent
            or _git(wt, "ls-files", "--stage", "-z") != original_index
            or any(_identity(wt / name) != value for name, value in identities.items())
        ):
            raise ValueError("checkout changed during retained content verification")

    if before_final_check is not None:
        before_final_check()
        recheck_index_and_paths()
    elif _git(wt, "ls-files", "--stage", "-z") != original_index or any(
        _identity(wt / name) != value for name, value in identities.items()
    ):
        raise ValueError("checkout changed during retained content verification")
    return {"remaining_paths": len(actual), "missing_preserved_paths": len(expected) - len(actual)}, recheck_index_and_paths


def _remember(wt: Path, name: str, identities: dict[str, Any] | None) -> None:
    if identities is None:
        return
    path = wt / name
    for item in (path, *path.parents):
        key = item.relative_to(wt).as_posix()
        identities.setdefault(key, _identity(item))
        if item == wt:
            break


def _ignored_results(
    wt: Path, keep: list[str], identities: dict[str, Any] | None = None, *, allow_missing: bool = False,
) -> list[str]:
    declared = [_safe_relative(item).as_posix().rstrip("/") for item in keep]
    for item in declared:
        path = wt / item
        if not path.exists() and not path.is_symlink() and not allow_missing:
            raise ValueError(f"declared ignored result is missing: {item}")
    retained: list[str] = []

    def visit(name: str) -> None:
        worktree_operation_timeout(1)
        relative = _safe_relative(name)
        explicit = any(name == key or key.startswith(name + "/") for key in declared)
        covered = any(name == key or name.startswith(key + "/") for key in declared)
        path = wt / relative
        require_local_metadata(path)
        if relative.name == ".DS_Store" and not covered and stat.S_ISREG(path.lstat().st_mode):
            return
        disposable = (
            (relative.name in _DISPOSABLE or name == ".ai-task/cache")
            and path.is_dir()
            and not path.is_symlink()
        )
        if disposable and not explicit:
            return
        _remember(wt, name, identities)
        if path.is_symlink() or path.is_file():
            retained.append(name)
        elif path.is_dir():
            if os.path.lexists(path / ".git"):
                raise ValueError(f"nested Git repository in retained result: {name}")
            # Empty unknown directories contain no file data to preserve.
            with os.scandir(path) as children:
                for child in children:
                    visit(Path(child.path).relative_to(wt).as_posix())
        else:
            raise ValueError(f"unsupported ignored data: {name}")

    # --directory avoids traversing dependency bulk. Only ignored files are
    # candidates for cache exclusion; tracked/untracked work is always retained.
    for item in _paths(
        _git(
            wt,
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
            "-z",
        )
    ):
        visit(item.rstrip("/"))
    return retained


def _put_file(wt: Path, index: Path, name: str) -> None:
    worktree_operation_timeout(1)
    rel = _safe_relative(name)
    path = wt / rel
    require_local_metadata(path)
    # Refuse symlink ancestors and special files instead of reading outside the
    # checkout or treating a nested repository as a file.
    if any(
        parent.is_symlink()
        for parent in path.parents
        if parent != wt and wt in parent.parents
    ):
        raise ValueError(f"symlink parent in retained path: {name}")
    before = _identity(path)
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        git_mode = "120000"
        oid = _git(wt, "hash-object", "-w", "--stdin", data=os.fsencode(os.readlink(path))).strip()
    elif stat.S_ISREG(mode):
        worktree_operation_timeout(bytes_count=path.stat().st_size)
        git_mode = "100755" if mode & stat.S_IXUSR else "100644"
        oid = _git(wt, "-c", "core.bigFileThreshold=8m", "hash-object", "-w", "--no-filters", "--", name).strip()
    else:
        raise ValueError(
            f"unsupported retained path (directory, nested repository or special file): {name}"
        )
    if _identity(path) != before:
        raise ValueError(f"checkout changed while reading: {name}")
    _git(
        wt,
        "update-index",
        "-z",
        "--index-info",
        index=index,
        data=git_mode.encode() + b" " + oid + b"\t" + os.fsencode(name) + b"\0",
    )


def _snapshot(
    wt: Path, keep: list[str], temp: Path, identities: dict[str, Any] | None = None
) -> dict[str, Any]:
    require_local_worktree(wt.parents[2], wt, deadline=time.monotonic() + worktree_operation_timeout())
    _remember(wt, ".", identities)
    # Git can return the canonical empty-tree id without materializing it.
    _git(wt, "hash-object", "-w", "-t", "tree", "--stdin", data=b"")
    base = _git(wt, "rev-parse", "HEAD").decode().strip()
    intent_to_add = _intent_to_add_paths(wt)
    for name in intent_to_add:
        _safe_relative(name)
    staged = _git(wt, "write-tree").decode().strip()  # refuses conflicts
    # Semantic work changes ride the same source snapshot: the preserved trees
    # keep raw bytes, while this list records which tracked paths actually
    # differ under the checkout's own filters, flags and modes.
    work_changed = _worktree_change_paths(wt, exclude=intent_to_add)
    index = temp / "index"
    _git(wt, "read-tree", staged, index=index)
    for name in _paths(_git(wt, "ls-tree", "-r", "--name-only", "-z", staged)):
        path = wt / _safe_relative(name)
        _remember(wt, name, identities)
        if path.exists() or path.is_symlink():
            _put_file(wt, index, name)
        else:
            _git(wt, "update-index", "--force-remove", "--", name, index=index)
    # write-tree omits intent-to-add entries, so carry their working bytes into
    # the raw work tree explicitly while their index flags live in the record.
    for name in intent_to_add:
        path = wt / _safe_relative(name)
        _remember(wt, name, identities)
        if path.exists() or path.is_symlink():
            _put_file(wt, index, name)
        else:
            _git(wt, "update-index", "--force-remove", "--", name, index=index)
    work = _git(wt, "write-tree", index=index).decode().strip()
    _git(wt, "read-tree", "--empty", index=index)
    ignored_results = sorted(_ignored_results(wt, keep, identities))
    results = sorted(
        set(
            _paths(_git(wt, "ls-files", "--others", "--exclude-standard", "-z"))
            + ignored_results
        )
    )
    for name in results:
        _remember(wt, name, identities)
        _put_file(wt, index, name)
    retained = _git(wt, "write-tree", index=index).decode().strip()
    return {
        "base": base,
        "index_tree": staged,
        "work_tree": work,
        "results_tree": retained,
        "intent_to_add": intent_to_add,
        "ignored_results": ignored_results,
        "work_changed": work_changed,
    }


def require_restore_refs(root: Path, record: dict, *, timeout: float = 60) -> None:
    """Only direct refs in this exact generation can independently retain the commits."""
    names = {record["ref"] + "/" + key: record[key + "_commit"] for key in ("index", "work", "results")}
    rows = _git(root, "for-each-ref", "--count=4", "--format=%(refname) %(objectname) %(symref)",
                *names, timeout=timeout).decode().splitlines()
    if sorted(row.split() for row in rows) != sorted([name, oid] for name, oid in names.items()):
        raise ValueError("restore refs changed or became symbolic")


def confirm_restore_mapping(root: Path, path: Path, payload: bytes, record: dict) -> None:
    if read_restore_payload(root, path) != payload:
        raise ValueError("restore mapping changed during preservation; original retained")
    require_restore_refs(root, record)


def _validate(
    root: Path, record: dict[str, Any], *, deadline: float | None = None, blobs_verified: bool = False,
    published_path: Path | None = None, retain_object_progress: bool = True,
    object_progress_path: Path | None = None, object_progress_context: str | None = None,
) -> Callable[[], None] | None:
    local_deadline = min(deadline or float("inf"), time.monotonic() + worktree_operation_timeout())
    require_local_git(root, deadline=local_deadline)
    if published_path is not None:
        from ai_task.restore_objects import _local_store

        _local_store(root)

    def git(*args: str) -> bytes:
        remaining = 60 if deadline is None else deadline - time.monotonic()
        if remaining <= 0:
            raise WorktreeBudgetReached("preservation validation reached audit deadline")
        try:
            return _git(root, *args, timeout=min(remaining, 60))
        except subprocess.TimeoutExpired as exc:
            raise WorktreeBudgetReached("preservation validation reached audit deadline") from exc

    if not isinstance(record, dict):
        raise TypeError("invalid preservation record")
    for key in (
        "base",
        "index_tree",
        "work_tree",
        "results_tree",
        "index_commit",
        "work_commit",
        "results_commit",
    ):
        if not isinstance(record.get(key), str) or not re.fullmatch(
            r"[0-9a-f]{40}|[0-9a-f]{64}", record[key]
        ):
            raise ValueError(f"invalid preservation object id: {key}")
    if not isinstance(record.get("ref"), str):
        raise TypeError("invalid preservation ref")
    if not isinstance(record.get("branch"), str) or not record["branch"].startswith(
        "ai-task/"
    ):
        raise ValueError("invalid preserved checkout branch")
    if record.get("version") != 1:
        raise ValueError("unsupported preservation record version")
    intent_to_add = record.get("intent_to_add", [])
    if (
        not isinstance(intent_to_add, list)
        or not all(isinstance(name, str) for name in intent_to_add)
        or intent_to_add != sorted(set(intent_to_add))
    ):
        raise ValueError("invalid intent-to-add path list")
    for name in intent_to_add:
        _safe_relative(name)
    ignored_results = record.get("ignored_results", [])
    if (
        not isinstance(ignored_results, list)
        or not all(isinstance(name, str) for name in ignored_results)
        or ignored_results != sorted(set(ignored_results))
    ):
        raise ValueError("invalid ignored results path list")
    for name in ignored_results:
        _safe_relative(name)
    if ignored_results and not set(ignored_results) <= set(
        _paths(git("ls-tree", "-r", "--name-only", "-z", record["results_tree"]))
    ):
        raise ValueError("ignored results path is missing from preserved results")
    work_changed = record.get("work_changed")
    if work_changed is not None:
        if (
            not isinstance(work_changed, list)
            or not all(isinstance(name, str) for name in work_changed)
            or work_changed != sorted(set(work_changed))
        ):
            raise ValueError("invalid work-change path list")
        for name in work_changed:
            _safe_relative(name)
        # Every semantic work change names a staged source path: untracked
        # and ignored content live under results, intent-to-add in its own list.
        if work_changed and not set(work_changed) <= set(
            _paths(git("ls-tree", "-r", "--name-only", "-z", record["index_tree"]))
        ):
            raise ValueError("work-change path is missing from the preserved index")
    if not re.fullmatch(
        r"refs/ai-task/preserved/[A-Za-z0-9][A-Za-z0-9_.-]*/[0-9a-f]{32}", record["ref"]
    ):
        raise ValueError("invalid preservation ref")
    keys = ("index", "work", "results")
    commits = [record[key + "_commit"] for key in keys]
    observed = git(
        "rev-parse",
        *(commit + "^" for commit in commits),
        *(record["ref"] + "/" + key for key in keys),
        *(commit + "^{tree}" for commit in commits),
    ).decode().splitlines()
    if len(observed) != 9:
        raise ValueError("Git returned incomplete preservation identities")
    if observed[:3] != [record["base"]] * 3:
        raise ValueError("preservation base does not match restore record")
    if observed[3:6] != commits:
        raise ValueError("preservation ref does not match restore record")
    if observed[6:] != [record[key + "_tree"] for key in keys]:
        raise ValueError("preservation tree does not match restore record")
    require_restore_refs(root, record, timeout=max(.001, local_deadline - time.monotonic()))
    confirm = None
    if published_path is not None:
        from ai_task.restore_objects import verify_published_objects

        confirm = verify_published_objects(
            root, published_path, record, retain_progress=retain_object_progress,
            progress_path=object_progress_path, progress_context=object_progress_context,
        )
    else:
        # Recent Git checks the whole reference database by default. The
        # restore mapping owns exactly the three refs verified above.
        help_text = subprocess.run(
            ["git", "fsck", "-h"], cwd=root, capture_output=True, check=False,
            timeout=min(worktree_operation_timeout(), max(.001, local_deadline - time.monotonic())),
        )
        options = []
        if re.search(rb"--(?:\[no-\]|no-)?references\b", help_text.stdout + help_text.stderr):
            options.append("--no-references")
        if blobs_verified:
            options.append("--connectivity-only")
        git("fsck", *options, "--no-dangling", "--no-reflogs",
            *(record[key + "_commit"] for key in ("index", "work", "results")))
    for name in intent_to_add:
        # write-tree deliberately omits CE_INTENT_TO_ADD entries. The additive
        # path list is the durable flag; raw working bytes live in work_tree.
        if git("ls-tree", "-z", record["base"], "--", name) or git(
            "ls-tree", "-z", record["index_tree"], "--", name
        ):
            raise ValueError("intent-to-add path does not match preserved index")
    return confirm


def read_restore_payload(root: Path, path: Path) -> bytes:
    """Keep the original bytes for the published mapping's SHA-256 binding."""
    relative = path.relative_to(root)
    if ".." in relative.parts or relative.parts[:1] != (".ai-task",):
        raise ValueError("invalid restore record path")
    for parent in reversed(relative.parents):
        if (root / parent).is_symlink():
            raise ValueError("symlink in restore record path")
    return read_local_regular_file(path, RESTORE_RECORD_MAX_BYTES)


def _publish_record(root: Path, wt: Path, temp: Path, record_path: Path, record: dict[str, Any]) -> None:
    """Publish one immutable restore mapping and pin its three trees atomically."""
    partial = temp / "record.json"
    record["ref"] = f"refs/ai-task/preserved/{record['run_id']}/{record_path.stem}"
    if not os.path.lexists(partial):
        for key in ("index", "work", "results"):
            record[key + "_commit"] = _git(wt, "-c", "user.name=ai-task preservation",
                "-c", "user.email=ai-task@example.invalid", "commit-tree", record[key + "_tree"],
                "-p", record["base"], "-m", "Private attempt preservation").decode().strip()
        with tempfile.NamedTemporaryFile(mode="w", dir=temp, delete=False, encoding="utf-8") as stream:
            json.dump(record, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(stream.name, partial)
    # Apply the consumer bound before creating refs, including on a resumed capture.
    saved = decode_evidence(read_restore_payload(root, partial))
    if any(saved.get(key) != value for key, value in record.items()):
        raise ValueError("capture checkpoint disagrees with its restore record")
    for key in ("index_commit", "work_commit", "results_commit"):
        if not isinstance(saved.get(key), str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", saved[key]):
            raise ValueError("invalid capture checkpoint commit")
    record.update(saved)
    if not _git(root, "for-each-ref", "--count=1", record["ref"]):
        from ai_task.capture_ref_transaction import exact_ref_exists

        commands = []
        for key in ("index", "work", "results"):
            name = record["ref"] + "/" + key
            if exact_ref_exists(root, name):
                raise ValueError("preservation name already exists or is symbolic; retain checkout")
            commands.append(f"option no-deref\ncreate {name} {record[key + '_commit']}\n")
        _git(root, "update-ref", "--no-deref", "--stdin", data="".join(commands).encode())
    require_restore_refs(root, record)
    if not record_path.exists():
        os.link(partial, record_path)
        directory_fd = os.open(record_path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def _resume_preservation(
    root: Path, wt: Path, run: dict[str, Any], keep: list[str], directory: Path,
    checkpoint: str, before_remove: Callable[[Path], None] | None,
    after_publish: Callable[[Path, str, bytes, dict[str, list[int]]], dict[str, Any]] | None,
    maintenance_lock: WorktreeMaintenanceLease,
    interrupted: dict | None,
) -> dict[str, Any]:
    from ai_task.worktree_capture import CheckoutCapture, retire_published_checkpoint

    staging = root / ".ai-task/cleanup/captures" / checkpoint
    for path in (staging.parent, staging):
        if path.is_symlink():
            raise ValueError("symlinked capture checkpoint is unsupported")
        path.mkdir(mode=0o700, exist_ok=True)
        require_local_metadata(path)
    capture = CheckoutCapture(root, wt, staging, keep)
    record_path = directory / (checkpoint + ".json")
    try:
        record = {"version": 1, "run_id": run["id"], "branch": capture.anchor["branch"], "keep_ignored": keep}
        try:
            record.update(capture.snapshot())
        except ValueError:
            if interrupted is not None:
                # Without an exact producer binding a retry keeps this generation.
                with suppress(ValueError, OSError, subprocess.SubprocessError):
                    interrupted[checkpoint] = capture.incomplete_proof()
            raise
        _publish_record(root, wt, staging, record_path, record)
        published_payload = read_restore_payload(root, record_path)
        if decode_evidence(published_payload) != record:
            raise ValueError("published restore record differs from captured checkout")
        if after_publish is None:
            _validate(root, record, blobs_verified=True)
        if before_remove:
            before_remove(record_path)
        confirm_restore_mapping(root, record_path, published_payload, record)
        capture.verify()
        verified_files = capture.verified_files() if after_publish is not None else {}
    finally:
        capture.db.close()
    if after_publish is not None:
        return after_publish(record_path, checkpoint, published_payload, verified_files)
    retire_published_checkpoint(root, checkpoint, set(), record=record)
    run["worktree_branch"] = record["branch"]
    error = remove_run_worktree(
        root, run, force=True,
        before_spawn=lambda: confirm_restore_mapping(root, record_path, published_payload, record),
    )
    if error:
        raise ValueError(f"preserved at {record_path.relative_to(root)}; removal refused: {error}")
    return {
        "record": record_path.relative_to(root).as_posix(),
        **release_run_worktree(root, run, _maintenance_lock=maintenance_lock),
    }


def preserve_run_worktree(
    root: Path, run: dict[str, Any], keep: list[str],
    *, before_remove: Callable[[Path], None] | None = None,
    after_publish: Callable[[Path, str, bytes, dict[str, list[int]]], dict[str, Any]] | None = None,
    checkpoint: str | None = None,
    receipt_owned: bool = False,
    _maintenance_lock: WorktreeMaintenanceLease | None = None,
    _interrupted: dict | None = None,
) -> dict[str, Any]:
    """Persist and validate an immutable version, then remove only its checkout."""
    require_legacy(root)
    with worktree_maintenance_lock(root, held=_maintenance_lock) as lease:
        return _preserve_run_worktree(
            root, run, keep, before_remove=before_remove, after_publish=after_publish,
            checkpoint=checkpoint, receipt_owned=receipt_owned, maintenance_lock=lease, interrupted=_interrupted,
        )


def _preserve_run_worktree(
    root: Path, run: dict[str, Any], keep: list[str], *,
    before_remove: Callable[[Path], None] | None,
    after_publish: Callable[[Path, str, bytes, dict[str, list[int]]], dict[str, Any]] | None,
    checkpoint: str | None, receipt_owned: bool, maintenance_lock: WorktreeMaintenanceLease, interrupted: dict | None,
) -> dict[str, Any]:
    wt = _owned_checkout(root, run, allow_missing=not receipt_owned, receipt_owned=receipt_owned)
    directory = root / ".ai-task" / "preserved" / str(run["id"])
    require_local_tree(directory)
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("preservation directory cannot be a symlink")
    if not wt.exists():
        if receipt_owned:
            raise ValueError("receipt-owned checkout disappeared before preservation")
        versions = []
        branches = set()
        for path in sorted(directory.glob("*.json")):
            record = decode_evidence(read_restore_payload(root, path))
            if record.get("run_id") != run["id"]:
                raise ValueError("retained record belongs to another run")
            _validate(root, record)
            branches.add(record["branch"])
            versions.append(path.relative_to(root).as_posix())
        if not versions:
            raise ValueError(
                "checkout is missing and no validated restore record exists"
            )
        if not run.get("worktree_branch"):
            if len(branches) != 1:
                raise ValueError(
                    "retained versions disagree on checkout branch; resolve ownership first"
                )
            run["worktree_branch"] = branches.pop()
        released = release_run_worktree(root, run, receipt_owned=receipt_owned, _maintenance_lock=maintenance_lock)
        return {"record": ", ".join(versions), **released}
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not receipt_owned:
        # Promotion must precede the capture of ignored checkout results.
        from ai_task.workspace_worker_checks import preserve_workspace_checks

        preserve_workspace_checks(root, str(run["id"]), run, packages_only=True, keep=keep)
    if checkpoint is not None:
        if not re.fullmatch(r"[0-9a-f]{32}", checkpoint):
            raise ValueError("invalid capture checkpoint")
        return _resume_preservation(
            root, wt, run, keep, directory, checkpoint, before_remove, after_publish, maintenance_lock, interrupted,
        )
    version = uuid.uuid4().hex
    record_path = directory / (version + ".json")
    with tempfile.TemporaryDirectory(prefix="preserve-", dir=directory) as temporary:
        temp = Path(temporary)
        try:
            record: dict[str, Any] = {
                "version": 1,
                "run_id": run["id"],
                "branch": _git(wt, "symbolic-ref", "--short", "HEAD").decode().strip(),
                "keep_ignored": keep,
            }
            record.update(_snapshot(wt, keep, temp))
        except (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired) as exc:
            if receipt_owned:
                raise ReceiptAssessmentBound(str(exc)) from exc
            raise
        _publish_record(root, wt, temp, record_path, record)
        payload = read_restore_payload(root, record_path)
        if decode_evidence(payload) != record:
            raise ValueError("published restore record differs from captured checkout")
        _validate(root, record)
        _owned_checkout(root, run, receipt_owned=receipt_owned)
        if (
            _git(wt, "symbolic-ref", "--short", "HEAD").decode().strip()
            != record["branch"]
        ):
            raise ValueError("checkout branch changed during preservation")
        identities: dict[str, Any] = {}
        # Re-read the real files immediately before destructive removal. A failed
        # write, cancellation, changed source or retry leaves the checkout intact.
        if _snapshot(wt, keep, temp, identities) != {
            key: record[key]
            for key in (
                "base",
                "index_tree",
                "work_tree",
                "results_tree",
                "intent_to_add",
                "ignored_results",
                "work_changed",
            )
        }:
            raise ValueError(
                "checkout changed during preservation; retained version kept, retry explicitly"
            )
        expected_results = sorted(
            _paths(
                _git(root, "ls-tree", "-r", "--name-only", "-z", record["results_tree"])
            )
        )
        actual_results = sorted(
            set(
                _paths(_git(wt, "ls-files", "--others", "--exclude-standard", "-z"))
                + _ignored_results(wt, keep)
            )
        )
        if (
            actual_results != expected_results
            or _git(wt, "write-tree").decode().strip() != record["index_tree"]
            or _git(wt, "rev-parse", "HEAD").decode().strip() != record["base"]
            or _intent_to_add_paths(wt) != record["intent_to_add"]
        ):
            raise ValueError(
                "checkout changed after preservation; retained version kept"
            )
        if before_remove is not None:
            before_remove(record_path)
        confirm_restore_mapping(root, record_path, payload, record)
        run["worktree_branch"] = record["branch"]
        # Verify identities after capture, Git queries and the final lifecycle
        # guard. Keep the inactive checkout free of arbitrary external writers.
        if any(_identity(wt / name) != value for name, value in identities.items()):
            raise ValueError(
                "checkout changed during preservation; retained version kept"
            )
        error = remove_run_worktree(
            root, run, force=True,
            before_spawn=lambda: confirm_restore_mapping(root, record_path, payload, record),
        )
        if error:
            raise ValueError(
                f"preserved at {record_path.relative_to(root)}; removal refused: {error}"
            )
    # Never infer branch force from preservation; unique commits keep their ref.
    released = release_run_worktree(root, run, receipt_owned=receipt_owned, _maintenance_lock=maintenance_lock)
    return {"record": record_path.relative_to(root).as_posix(), **released}


def restore_preserved_worktree(
    root: Path, record_path: Path, destination: Path
) -> None:
    """Restore to a new detached checkout, leaving existing paths untouched."""
    # macOS can spell the repository prefix as /var or /private/var.
    # Preserve the lexical path below the repository for the symlink checks.
    require_legacy(root)
    if not record_path.is_relative_to(root) and len(record_path.parents) >= 4:
        prefix = record_path.parents[3]
        if prefix.resolve() == root.resolve():
            record_path = root / record_path.relative_to(prefix)
    require_local_metadata(record_path)
    require_local_git(root)
    store = (root / ".ai-task" / "preserved").resolve()
    if (
        (root / ".ai-task" / "preserved").is_symlink()
        or not record_path.resolve().is_relative_to(store)
        or record_path.is_symlink()
    ):
        raise ValueError(
            "restore record must be inside this repository's preservation store"
        )
    record = decode_evidence(read_restore_payload(root, record_path))
    _validate(root, record, published_path=record_path, retain_object_progress=False)
    try:
        destination.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise ValueError("restore destination already exists") from exc
    _git(
        root,
        "worktree",
        "add",
        "--detach",
        "--no-checkout",
        str(destination),
        record["base"],
    )
    _git(destination, "read-tree", record["index_tree"])
    objects: dict[bytes, tuple[int, list[tuple[bytes, Path]]]] = {}
    for tree in (record["work_tree"], record["results_tree"]):
        listing = _git(root, "--no-replace-objects", "ls-tree", "-r", "-l", "-z", tree)
        for entry in listing.split(b"\0"):
            if not entry:
                continue
            meta, name = entry.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            if kind != b"blob" or mode not in (b"100644", b"100755", b"120000"):
                raise ValueError("unsupported preserved tree entry")
            relative = _safe_relative(os.fsdecode(name))
            objects.setdefault(oid, (int(size), []))[1].append((mode, relative))

    batch = {}
    byte_count = 0
    for oid, (size, paths) in objects.items():
        if size > _RESTORE_STREAM_BYTES:
            _restore_large_blob(root, destination, oid, size, paths)
            continue
        if batch and (byte_count + size > 16 * 1024 * 1024 or len(batch) >= 512):
            _restore_blobs(root, destination, batch)
            batch.clear()
            byte_count = 0
        batch[oid] = (size, paths)
        byte_count += size
    if batch:
        _restore_blobs(root, destination, batch)
    for name in record.get("intent_to_add", []):
        path = destination / _safe_relative(name)
        _git(destination, "update-index", "--force-remove", "--", name)
        placeholder = not path.exists() and not path.is_symlink()
        if placeholder:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        try:
            _git(destination, "--literal-pathspecs", "add", "-N", "-f", "--", name)
        finally:
            if placeholder and path.exists():
                path.unlink()


_RESTORE_STREAM_BYTES = 1024 * 1024


def _restore_path(destination: Path, relative: Path) -> Path:
    if any((destination / parent).is_symlink() for parent in relative.parents):
        raise ValueError("symlink ancestor in preserved tree")
    path = destination / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _blob_hash(oid: bytes, size: int):
    import hashlib

    algorithm = "sha1" if len(oid) == 40 else "sha256"
    return hashlib.new(algorithm, b"blob " + str(size).encode() + b"\0")


def _restore_large_blob(
    root: Path, destination: Path, oid: bytes, size: int, paths: list[tuple[bytes, Path]],
) -> None:
    """Stream Git directly into the first output and keep its verified descriptor for copies."""
    import hashlib

    if any(mode == b"120000" for mode, _ in paths):
        raise ValueError("oversized symlink target in preserved tree")
    first_mode, first_relative = paths[0]
    first_path = _restore_path(destination, first_relative)
    source = first_path.open("x+b")
    identity = os.fstat(source.fileno())
    verified = False
    try:
        with source:
            result = subprocess.run(
                ["git", "--no-replace-objects", "cat-file", "blob", oid.decode()], cwd=root,
                stdin=subprocess.DEVNULL, stdout=source, stderr=subprocess.PIPE,
                timeout=worktree_operation_timeout(), check=False,
            )
            if result.returncode:
                raise ValueError(result.stderr.decode(errors="replace").strip() or "Git could not read preserved blob")
            source.seek(0)
            digest = hashlib.file_digest(source, lambda: _blob_hash(oid, size))
            if os.fstat(source.fileno()).st_size != size or digest.hexdigest().encode() != oid:
                raise ValueError("preserved blob content does not match its object id")
            verified = True
            first_path.chmod(0o755 if first_mode == b"100755" else 0o644)
            for mode, relative in paths[1:]:
                path = _restore_path(destination, relative)
                with path.open("xb") as stream:
                    source.seek(0)
                    shutil.copyfileobj(source, stream, length=_RESTORE_STREAM_BYTES)
                path.chmod(0o755 if mode == b"100755" else 0o644)
    finally:
        if not verified and os.path.lexists(first_path) and os.path.samestat(identity, first_path.lstat()):
            first_path.unlink()


def _restore_blobs(
    root: Path, destination: Path, objects: dict[bytes, tuple[int, list[tuple[bytes, Path]]]],
) -> None:
    """Read each small raw blob once from Git even when many paths share it."""
    import io

    data = _git(root, "--no-replace-objects", "cat-file", "--batch", data=b"\n".join(objects) + b"\n")
    with io.BytesIO(data) as raw:
        for oid, (size, paths) in objects.items():
            if raw.readline(128) != oid + b" blob " + str(size).encode() + b"\n":
                raise ValueError("preserved blob is missing or has an unexpected size")
            content = raw.read(size)
            digest = _blob_hash(oid, size)
            digest.update(content)
            if raw.read(1) != b"\n" or digest.hexdigest().encode() != oid:
                raise ValueError("preserved blob content does not match its object id")
            for mode, relative in paths:
                path = _restore_path(destination, relative)
                if mode == b"120000":
                    path.symlink_to(os.fsdecode(content))
                    continue
                with path.open("xb") as stream:
                    stream.write(content)
                path.chmod(0o755 if mode == b"100755" else 0o644)
