"""Resolve a single registered entry below pinned, checked parents."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import stat
import struct
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ai_task.local_storage import _DATALESS, _apfs_volume, _fgetattrlist
from ai_task.project_mode import LifecycleError
from ai_task.publication import _directory, _id, _relative


def _count(fd: int, expected: int) -> None:
    # Darwin sys/attr.h ATTR_DIR_ENTRYCOUNT excludes . and .. on APFS. Exact
    # fanout plus one verified lookup per published child proves set equality.
    if sys.platform == "darwin" and _apfs_volume(fd):
        request = ctypes.create_string_buffer(struct.pack("=HHIIIII", 5, 0, 0, 0, 2, 0, 0))
        result = ctypes.create_string_buffer(8)
        if _fgetattrlist()(fd, request, result, len(result), 0) != 0:
            raise LifecycleError("unavailable directory count")
        if struct.unpack("=II", result.raw) != (8, expected):
            raise LifecycleError("generation directory contents changed")
    else:
        raise LifecycleError("release needs stable directory counts on a supported volume")


def _metadata(fd: int) -> None:
    info = os.fstat(fd)
    if (info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in (0o600, 0o700)
            or getattr(info, "st_flags", 0) & _DATALESS):
        raise LifecycleError("unsupported generation metadata")
    if sys.platform != "darwin":
        raise LifecycleError("unsupported generation volume")
    libc = ctypes.CDLL(None, use_errno=True)
    names = ctypes.create_string_buffer(1024)
    size = libc.flistxattr(fd, names, len(names), 0)
    # APFS adds the system provenance attribute to new local files.
    if size < 0 or names.raw[:size] not in (b"", b"com.apple.provenance\0"):
        raise LifecycleError("unexpected generation attributes")
    acl = libc.acl_get_fd_np
    acl.restype = ctypes.c_void_p
    result = acl(fd, 0x100)  # ACL_TYPE_EXTENDED
    if result:
        libc.acl_free(ctypes.c_void_p(result))
        raise LifecycleError("unexpected generation ACL")
    if ctypes.get_errno() != errno.ENOENT:
        raise LifecycleError("unverified generation ACL")


def _verify_file(fd: int, identity: list, deadline: float) -> None:
    info = os.fstat(fd)
    expected = [*_id(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or expected != identity[:-1]:
        raise LifecycleError("generation file replaced or aliased")
    digest = hashlib.sha256()
    remaining = info.st_size
    while remaining:
        if time.monotonic() >= deadline:
            raise LifecycleError("generation verification deadline")
        chunk = os.read(fd, min(remaining, 1024 * 1024))
        if not chunk:
            raise LifecycleError("short generation read")
        digest.update(chunk)
        remaining -= len(chunk)
    after = os.fstat(fd)
    if (digest.hexdigest() != identity[-1] or os.read(fd, 1)
            or after.st_nlink != 1 or after.st_ctime_ns != info.st_ctime_ns):
        raise LifecycleError("generation content changed")


def _open(stack: ExitStack, parent: int, name: str, identity: list, directory: bool) -> int:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if (_id(info) != identity[:4] or info.st_dev != os.fstat(parent).st_dev
            or getattr(info, "st_flags", 0) & _DATALESS
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        raise LifecycleError("generation entry changed")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
    stack.callback(os.close, fd)
    if _id(os.fstat(fd)) != identity[:4]:
        raise LifecycleError("generation entry changed during open")
    _metadata(fd)
    return fd


def absent(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return True
    return False


@contextmanager
def entry(
    root: Path, row: dict, record: dict, deadline: float, *,
    removed: dict | None = None, recovering: bool = False, recheck: bool = False,
) -> Iterator[tuple[int, str, bool]]:
    """Audit the original tree or an exact remainder. Only the intended leaf may be missing."""
    target = root / _relative(row["path"])
    relative = Path(".") if record["name"] == "." else _relative(record["name"])
    with _directory(root, target.parent) as base, ExitStack() as stack:
        parent = base
        if _id(os.fstat(parent)) != row["policy"]["parent"]:
            raise LifecycleError("generation parent changed")
        name = target.name
        missing = False
        for path, (identity, count, live) in reversed(list(zip(relative.parents, record["parents"], strict=True))):
            parent = _open(stack, parent, name, identity, True)
            name = relative.parts[len(path.parts)]
            if recovering and path == relative.parent:
                missing = absent(parent, name)
            expected = live - int(missing) if removed is None else removed.get(path.as_posix(), count)
            _count(parent, expected)
        if not relative.parts and recovering:
            missing = absent(parent, name)
        if not missing:
            identity = record["identity"]
            directory = len(identity) == 4
            fd = _open(stack, parent, name, identity, directory)
            if directory:
                _count(fd, 0 if removed is None else removed.get(record["name"], record["count"]))
            elif not recheck:
                _verify_file(fd, identity, deadline)
        yield parent, name, missing


def after_removal(record: dict) -> dict:
    """Only ancestors of the last postorder entry can be partially depleted."""
    return {
        path.as_posix(): live - int(i == 0)
        for i, (path, (_, _, live)) in enumerate(zip(Path(record["name"]).parents, record["parents"], strict=True))
    }
