"""Metadata-only refusal before explicit preservation/retention."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path, PosixPath
from typing import BinaryIO

from ai_task.maintenance_budget import bounded_deadline, charge_git, charge_metadata

# Darwin SDK sys/stat.h: SF_DATALESS is 0x40000000. Older Python versions
# omit the symbolic name; never infer placeholders from file size or names.
_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000 if sys.platform == "darwin" else 0)
_REBUILDABLE = {"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


class LocalStorageBoundReached(ValueError):
    """A local metadata check reached its time or entry allowance."""


def require_local_metadata(path: Path) -> os.stat_result:
    """Inspect ancestors before touching a possibly dataless directory."""
    if type(path) is PosixPath and path.is_absolute():
        # pathlib has already normalized separators. Slice its spelling instead
        # of allocating a Path and formatting it again for every parent. Keep
        # the distinct // anchor and inspect every component, including "..".
        name = str(path)
        end = len(path.anchor)
        while end < len(name):
            _local_entry(name[:end])
            end = name.find("/", end + 1)
            if end < 0:
                break
    else:
        for item in reversed(path.parents):
            _local_entry(item)
    return _local_entry(path)


@contextmanager
def open_local_regular_file(
    path: Path, *, expected: os.stat_result | None = None,
) -> Iterator[BinaryIO]:
    """Open a local file and reject substitution or change across the read."""
    expected = expected if expected is not None else require_local_metadata(path)
    if not stat.S_ISREG(expected.st_mode):
        raise ValueError("expected a local regular file")

    def fingerprint(info: os.stat_result) -> tuple[int, ...]:
        return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    baseline = fingerprint(expected)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        if fingerprint(os.fstat(fd)) != baseline:
            raise ValueError("local regular file changed before reading")
        yield stream
        if (
            fingerprint(os.fstat(fd)) != baseline
            or fingerprint(require_local_metadata(path)) != baseline
        ):
            raise ValueError("local file changed while reading")


def read_local_regular_file(
    path: Path, max_bytes: int, *, expected: os.stat_result | None = None,
) -> bytes:
    """Read bounded local metadata without following a substituted file or FIFO."""
    expected = expected if expected is not None else require_local_metadata(path)
    if expected.st_size > max_bytes:
        raise ValueError("expected a bounded local regular file")
    charge_metadata(expected.st_size + 1)
    with open_local_regular_file(path, expected=expected) as stream:
        data = stream.read(expected.st_size + 1)
    if len(data) != expected.st_size:
        raise ValueError("local file read did not match its observed size")
    return data


def _check_evidence_shape(raw: bytes, max_entries: int, check_time: Callable | None) -> None:
    # Each container or additional member needs an opener or comma. Counting
    # even inside strings gives a conservative bound before json allocates objects.
    remaining = min(2_000_000, 1024 * max_entries)
    for offset in range(0, len(raw), 65536):
        if check_time is not None:
            check_time()
        block = raw[offset:offset + 65536]
        remaining -= block.count(b"{") + block.count(b"[") + block.count(b",")
        if remaining < 0:
            raise ValueError("ownership evidence exceeds JSON structure bound")


def decode_evidence(raw: bytes, *, max_entries: int = 10000, check_time: Callable | None = None) -> dict:
    """Reject ambiguous ownership fields, including duplicate nested keys."""
    def unique(pairs: list[tuple]) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate key in ownership evidence")
        return result

    def invalid_number(_token: str) -> None:
        raise ValueError("invalid number in ownership evidence")

    _check_evidence_shape(raw, max_entries, check_time)
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=invalid_number)
    except RecursionError as exc:
        raise ValueError("ownership evidence exceeds nesting bound") from exc
    if not isinstance(value, dict):
        raise TypeError("expected an ownership evidence object")
    return value


@cache
def _fgetattrlist():
    try:
        getter = ctypes.CDLL(None, use_errno=True).fgetattrlist
    except AttributeError:
        return None
    getter.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_ulong)
    getter.restype = ctypes.c_int
    return getter


def _apfs_volume(fd: int) -> str | None:
    if sys.platform != "darwin" or (getter := _fgetattrlist()) is None:
        return None
    # Darwin sys/attr.h: attrlist with ATTR_VOL_INFO, UUID and FSTYPENAME.
    request = ctypes.create_string_buffer(struct.pack("=HHIIIII", 5, 0, 0, 0x80140000, 0, 0, 0))
    result = ctypes.create_string_buffer(256)
    if getter(fd, request, result, len(result), 0) != 0:
        return None
    length, = struct.unpack_from("=I", result)
    offset, size = struct.unpack_from("=iI", result, 20)
    start, end = 20 + offset, 20 + offset + size
    if not 28 <= start < end <= length <= len(result) or result[start:end] != b"apfs\x00":
        return None
    raw_uuid = result[4:20]
    return raw_uuid.hex() if any(raw_uuid) else None


def _directory_on_apfs(path: Path) -> list[str] | None:
    initial = require_local_metadata(path)
    if not stat.S_ISDIR(initial.st_mode) or not hasattr(initial, "st_birthtime"):
        return None

    def fingerprint(info: os.stat_result) -> tuple[int, int, float]:
        return info.st_dev, info.st_ino, info.st_birthtime

    known = fingerprint(initial)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        if fingerprint(os.fstat(fd)) != known:
            return None
        volume = _apfs_volume(fd)
        if volume is None or fingerprint(os.fstat(fd)) != known or fingerprint(require_local_metadata(path)) != known:
            return None
    finally:
        os.close(fd)
    return [volume, str(initial.st_ino), initial.st_birthtime.hex()]


def linked_worktree_registration(root: Path, checkout: Path) -> tuple[Path, dict[Path, bytes]]:
    """Read the exact local Git pointer and its reciprocal registration."""
    if checkout.parent != root / ".ai-task" / "worktrees":
        raise ValueError("checkout is outside the managed worktree directory")
    common = root / ".git"
    marker = checkout / ".git"
    pointer = read_local_regular_file(marker, 16384)
    match = re.fullmatch(rb"gitdir: ([^\r\n\x00]+)\r?\n?", pointer)
    if not match:
        raise ValueError("checkout .git pointer is unsupported")
    admin = Path(os.path.abspath(checkout / os.fsdecode(match[1])))
    if admin.parent != common / "worktrees" or any(
        path.is_symlink() for path in (checkout, *checkout.parents, common, admin.parent, admin)
        if path.is_relative_to(root)
    ):
        raise ValueError("checkout .git pointer belongs to foreign Git metadata")
    files = {path: read_local_regular_file(path, 16384) for path in (admin / "gitdir", admin / "commondir", admin / "HEAD")}
    reverse = files[admin / "gitdir"].rstrip(b"\r\n")
    shared = files[admin / "commondir"].rstrip(b"\r\n")
    if (
        not re.fullmatch(rb"[^\r\n\x00]+", reverse)
        or Path(os.path.abspath(admin / os.fsdecode(reverse))) != marker
        or shared != b"../.."
    ):
        raise ValueError("checkout has no reciprocal Git registration")
    return admin, {marker: pointer, **files}


def stable_worktree_identity(root: Path, checkout: Path) -> dict[str, object] | None:
    """Bind an APFS checkout and the reciprocal Git registration to their actual directories."""
    if sys.platform != "darwin":
        return None
    requested_root = Path(os.path.abspath(root))
    root = root.resolve()
    checkout = Path(os.path.abspath(checkout))
    if checkout.is_relative_to(requested_root):
        checkout = root / checkout.relative_to(requested_root)
    try:
        admin, files = linked_worktree_registration(root, checkout)
        directory = _directory_on_apfs(checkout)
        administration = _directory_on_apfs(admin)
        if directory is None or administration is None:
            return None
        if any(
            read_local_regular_file(path, 16384) != snapshot for path, snapshot in files.items()
        ):
            return None
    except (OSError, ValueError):
        return None
    return {"checkout": directory, "administration": administration,
            "registration": hashlib.sha256(b"\x00".join(files.values())).hexdigest()}


def worktree_creation_identity_error(
    root: Path, checkout: Path, receipt: dict[str, object], *, registration_removed: bool = False,
) -> str | None:
    info = require_local_metadata(checkout)
    original = receipt.get("directory_identity")
    if (
        not stat.S_ISDIR(info.st_mode) or not isinstance(original, list) or len(original) != 2
        or any(type(part) is not int for part in original) or original[1] != info.st_ino
    ):
        return "checkout directory identity changed; foreign replacement retained"
    stable = receipt.get("stable_directory_identity")
    if stable is None:
        if original[0] == info.st_dev:
            return None
        return "checkout directory identity changed; legacy receipt lacks stable APFS volume proof; retained for inspection"
    if registration_removed and isinstance(stable, dict):
        directory = _directory_on_apfs(checkout)
        if directory is not None and directory == stable.get("checkout"):
            return None
    if not registration_removed and isinstance(stable, dict) and stable == stable_worktree_identity(root, checkout):
        return None
    return "cannot establish checkout identity; APFS volume or Git registration proof differs; retained for inspection"


def _local_entry(path: str | Path) -> os.stat_result:
    info = os.lstat(path)
    if getattr(info, "st_flags", 0) & _DATALESS:
        raise ValueError(
            "cloud placeholder (SF_DATALESS); original retained, contents unverified; "
            "inspect provider/local availability before retrying explicitly"
        )
    return info


def require_local_tree(
    path: Path, *, deadline: float | None = None, max_entries: int = 100000,
    reject_symlinks: bool = False,
    ignored_rebuildable: bool = False,
) -> None:
    """Bound a metadata walk; incomplete or unreadable means unknown, not safe.

    Bounds are checked between filesystem calls; the OS may stall a metadata
    syscall. No downloads, content reads, provider moves or sync settings.
    """
    _inspect_tree(path, deadline, max_entries, reject_symlinks, ignored_rebuildable)


def _inspect_tree(
    path: Path, deadline: float | None, max_entries: int,
    reject_symlinks: bool, ignored_rebuildable: bool, *, preserve: bool = False,
) -> set[bytes]:
    deadline = min(deadline or float("inf"), time.monotonic() + 3)
    remaining = max_entries
    skipped: set[bytes] = set()

    def check_bound() -> None:
        if remaining <= 0 or time.monotonic() >= deadline:
            raise LocalStorageBoundReached("local metadata entry/deadline bound reached; retain original and inspect explicitly")

    check_bound()
    try:
        root_info = require_local_metadata(path)
    except FileNotFoundError:
        return skipped
    if reject_symlinks and stat.S_ISLNK(root_info.st_mode):
        raise ValueError("symlinked Git storage is unsupported; retain original")
    if not stat.S_ISDIR(root_info.st_mode):
        return skipped
    remaining -= 1
    directories = [str(path)]
    cache_dir = str(path / ".ai-task/cache")
    cache_candidates: dict[bytes, str] = {}
    while directories or cache_candidates:
        if not directories:
            # Git checks all candidate roots in one process and echoes the
            # ignored input paths. Tracked exceptions are checked separately.
            seconds = bounded_deadline(deadline) - time.monotonic()
            if seconds <= 0:
                raise LocalStorageBoundReached("local metadata deadline reached; retain original")
            charge_git()
            result = subprocess.run(
                ["git", "check-ignore", "--no-index", "-z", "--stdin"], cwd=path,
                input=b"\0".join(cache_candidates) + b"\0",
                capture_output=True, timeout=seconds, check=False,
            )
            if result.returncode not in (0, 1):
                raise ValueError("unknown cache ignore ownership; retain original")
            for name in result.stdout.split(b"\0"):
                if name:
                    if name not in cache_candidates:
                        raise ValueError("Git returned an unknown cache path; retain original")
                    del cache_candidates[name]
                    skipped.add(name[2:])  # remove the literal ./ input prefix
            directories.extend(cache_candidates.values())
            cache_candidates.clear()
            continue

        current = directories.pop()
        if time.monotonic() >= deadline:
            raise LocalStorageBoundReached("local metadata deadline reached; retain original")
        info = require_local_metadata(Path(current))
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("local directory changed during metadata check; retain original")
        # Check ancestors on descent, then check each file once.
        with os.scandir(current) as entries:
            for entry in entries:
                check_bound()
                info = _local_entry(entry.path)
                remaining -= 1
                if preserve and ((entry.name == ".git" and current != str(path))
                    or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode))):
                    raise ValueError(f"unsupported retained path (nested repository or special file): {entry.path}")
                if reject_symlinks and stat.S_ISLNK(info.st_mode):
                    raise ValueError("symlinked Git storage is unsupported; retain original")
                if not stat.S_ISDIR(info.st_mode):
                    continue
                if ignored_rebuildable and (entry.name in _REBUILDABLE or entry.path == cache_dir):
                    candidate = Path(entry.path)
                    for parent in candidate.parents:
                        rules = parent / ".gitignore"
                        if rules.exists():
                            require_local_metadata(rules)
                        if parent == path:
                            break
                    name = b"./" + os.fsencode(candidate.relative_to(path).as_posix())
                    cache_candidates[name] = entry.path
                else:
                    directories.append(entry.path)
    return skipped


def require_local_git(root: Path, *, deadline: float | None = None, checkout: Path | None = None) -> None:
    """Check storage before Git status/diff/fsck can implicitly read blobs."""
    if not _DATALESS:
        return  # No supported detector here; do not restrict ordinary Git layouts.
    storage = root / ".git"
    if not stat.S_ISDIR(require_local_metadata(storage).st_mode):
        raise ValueError("indirect Git storage is unsupported for local preservation; retain original")
    require_local_tree(storage, deadline=deadline, reject_symlinks=True)
    # Git alternates can escape the inspected object store.
    if (storage / "objects/info/alternates").exists():
        raise ValueError("alternate Git object storage is unsupported; retain original")
    if checkout is not None and checkout.exists():
        marker = checkout / ".git"
        info = require_local_metadata(marker)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            raise ValueError("unknown checkout Git storage; retain original")
        text = marker.read_text().strip()
        location = (checkout / text.removeprefix("gitdir: ")).resolve()
        if not text.startswith("gitdir: ") or not location.is_relative_to(storage.resolve() / "worktrees"):
            raise ValueError("foreign checkout Git storage; retain original")


def require_local_worktree(root: Path, checkout: Path, *, deadline: float | None = None, preserve: bool = False) -> None:
    """Inspect retained candidates and tracked files, not ignored cache bulk."""
    if not _DATALESS and not preserve:
        return
    deadline = min(deadline or float("inf"), time.monotonic() + 3)
    require_local_git(root, deadline=deadline, checkout=checkout)
    skipped = _inspect_tree(checkout, deadline, 100000, False, True, preserve=preserve)
    if not skipped or not _DATALESS:
        return
    remaining = bounded_deadline(deadline) - time.monotonic()
    if remaining <= 0:
        raise LocalStorageBoundReached("local metadata deadline reached; retain original")
    # Tracked entries inside an ignored rebuildable root still matter to status
    # and preservation. Listing the index does not read those file contents.
    charge_git()
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"], cwd=checkout,
        capture_output=True, timeout=remaining, check=False,
    )
    if result.returncode:
        raise ValueError("cannot read checkout status: tracked metadata unavailable; retain original")
    for count, name in enumerate(result.stdout.split(b"\0")):
        if count >= 100000 or time.monotonic() >= deadline:
            raise LocalStorageBoundReached("tracked metadata entry/deadline bound reached; retain original")
        parent = os.path.dirname(name)
        while parent:
            if parent in skipped:
                candidate = checkout / os.fsdecode(name)
                try:
                    require_local_metadata(candidate)
                except FileNotFoundError:
                    pass  # staged deletion or absent working file
                break
            parent = os.path.dirname(parent)
