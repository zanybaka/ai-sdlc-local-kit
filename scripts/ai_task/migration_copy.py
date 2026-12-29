"""Private copies for a migration under the caller's exclusive writer barrier."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import math
import os
import shutil
import stat
import sys
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from functools import cache
from pathlib import Path
from typing import NamedTuple

from ai_task.local_storage import _DATALESS
from ai_task.maintenance_budget import BudgetExceeded
from ai_task.project_mode import LifecycleError
from ai_task.publication import _rename_exclusive

_CONTROL = ".ai-task-transition"


class ScanBudget(NamedTuple):
    debit: Callable[[], None]
    payload: Callable[[int], None]


def _check(deadline: float) -> None:
    if not math.isfinite(deadline) or time.monotonic() >= deadline:
        raise LifecycleError("migration copy deadline expired")


def _key(value: str) -> str:
    value.encode("utf-8")
    return unicodedata.normalize("NFD", value).casefold()


def _canonical(path: Path) -> Path:
    path = path.absolute()
    if sys.platform != "darwin":
        raise LifecycleError("unsupported migration metadata platform")
    if path.anchor != "/" or ".." in path.parts:
        raise LifecycleError("unsupported migration path")
    if path.parts[1:2] in (("var",), ("tmp",)):
        return Path("/private") / path.relative_to("/")
    return path


@contextmanager
def _guard() -> Iterator[None]:
    try:
        yield
    except BudgetExceeded:
        raise
    except (OSError, ValueError, RecursionError, NotImplementedError) as exc:
        if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise LifecycleError("insufficient space during migration copy, retain all copies") from exc
        raise LifecycleError("cannot verify migration copy, retain all copies for inspection") from exc


@cache
def _darwin() -> ctypes.CDLL:
    lib = ctypes.CDLL(None, use_errno=True)
    try:
        lib.acl_get_fd_np.restype = ctypes.c_void_p
        lib.flistxattr.restype = lib.fgetxattr.restype = ctypes.c_ssize_t
        lib.acl_free.argtypes = [ctypes.c_void_p]
    except AttributeError as exc:
        raise LifecycleError("unavailable migration metadata checks") from exc
    return lib


def _metadata(fd: int) -> tuple[int, bytes]:
    """Accept only OS provenance shared byte for byte by all three trees."""
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or getattr(info, "st_flags", None) != 0 or info.st_mode & 0o7000:
        raise LifecycleError("unsupported migration owner, flags or permissions")
    lib = _darwin()
    ctypes.set_errno(0)
    acl = lib.acl_get_fd_np(fd, 0x100)  # Darwin ACL_TYPE_EXTENDED
    if acl:
        lib.acl_free(acl)
        raise LifecycleError("unsupported migration ACL")
    if ctypes.get_errno() != errno.ENOENT:
        raise LifecycleError("cannot verify migration ACL")

    # Darwin may stamp every new entry. Never write or remove OS attributes.
    name = b"com.apple.provenance"
    buf = ctypes.create_string_buffer(256)
    size = lib.flistxattr(fd, buf, len(buf), 0x20)  # XATTR_SHOWCOMPRESSION
    if size == 0:
        return info.st_gid, b""
    if size != len(name) + 1 or buf.raw[:size] != name + b"\0":
        raise LifecycleError("unsupported or unreadable migration attributes")
    length = lib.fgetxattr(fd, name, buf, len(buf), 0, 0)
    if not 0 < length <= len(buf):
        raise LifecycleError("cannot read migration provenance")
    return info.st_gid, buf.raw[:length]


def _match_metadata(fd: int, expected: tuple[int, bytes]) -> None:
    if _metadata(fd) != expected:
        raise LifecycleError("migration group or OS provenance differs")


def _fingerprint(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_ctime_ns, info.st_mtime_ns, info.st_gid, info.st_uid, info.st_flags)


def _same(info: os.stat_result, current: os.stat_result) -> None:
    if _fingerprint(current) != _fingerprint(info):
        raise LifecycleError("migration entry changed during traversal")


def _entry(parent: int, name: str) -> os.stat_result:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if getattr(info, "st_flags", 0) & _DATALESS:
        raise LifecycleError("unsupported migration placeholder")
    return info


@contextmanager
def _pin(path: Path, deadline: float) -> Iterator[int]:
    """Pin each component, including ancestors above the project boundary."""
    _check(deadline)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            _check(deadline)
            before = _entry(fd, part)
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if not os.path.samestat(before, os.fstat(fd)):
                raise LifecycleError("migration ancestor replaced")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _directory(path: Path, deadline: float) -> Iterator[int]:
    with _pin(path, deadline) as fd:
        yield fd
        with _pin(path, deadline) as current:
            if not os.path.samestat(os.fstat(fd), os.fstat(current)):
                raise LifecycleError("migration directory replaced")
            _check(deadline)


def _file(
    src: int, dst: int | None, name: str, info: os.stat_result, deadline: float, metadata: tuple[int, bytes],
    budget: ScanBudget | None = None,
) -> str:
    if budget:
        budget.payload(info.st_size)
    digest = hashlib.sha256()
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=src), "rb") as reader:
        _same(info, os.fstat(reader.fileno()))
        _match_metadata(reader.fileno(), metadata)
        writer = nullcontext()
        if dst is not None:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            writer = os.fdopen(os.open(name, flags, 0o600, dir_fd=dst), "wb")
        with writer as output:
            remaining = info.st_size
            while remaining:
                _check(deadline)
                data = reader.read(min(1024 * 1024, remaining))
                if not data:
                    raise LifecycleError("short migration read")
                remaining -= len(data)
                digest.update(data)
                if output:
                    output.write(data)
            if reader.read(1):
                raise LifecycleError("migration file grew")
            _same(info, os.fstat(reader.fileno()))
            if output:
                output.flush()
                os.fchmod(output.fileno(), stat.S_IMODE(info.st_mode))
                os.fsync(output.fileno())
    return digest.hexdigest()


@contextmanager
def _child(parent: int, name: str, *, create: bool = False) -> Iterator[int]:
    if create:
        os.mkdir(name, 0o700, dir_fd=parent)
    fd = os.open(name, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
        _same(os.fstat(fd), _entry(parent, name))
    finally:
        os.close(fd)


def _scan(source: int, deadline: float, skip_control: bool, target: int | None = None,
          *, budget: ScanBudget | None = None, retain_finder: bool = False) -> dict:
    observed = {}
    device = os.fstat(source).st_dev
    metadata = _metadata(source)
    if target is not None:
        _match_metadata(target, metadata)

    def visit(src: int, dst: int | None, prefix: str) -> None:
        before = os.fstat(src)
        aliases = set()
        with os.scandir(src) as entries:
            for entry in entries:
                _check(deadline)
                if budget:
                    budget.debit()
                name = entry.name
                key = _key(name)
                if key in aliases:
                    raise LifecycleError("ambiguous migration path")
                aliases.add(key)
                info = _entry(src, name)
                mode = stat.S_IMODE(info.st_mode)
                directory = stat.S_ISDIR(info.st_mode)
                if (info.st_dev != device or mode & 0o7000 or info.st_uid != os.geteuid()
                        or not (directory or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1))):
                    raise LifecycleError("unsupported or aliased migration entry")
                if retain_finder and target is None and not prefix and name == ".DS_Store" and not directory:
                    # In-place output retirement leaves this file in its original directory.
                    continue
                if skip_control and prefix == ".git/" and key == _CONTROL:
                    if not directory or name != _CONTROL:
                        raise LifecycleError("unsafe migration control directory")
                    continue
                path = prefix + name
                if directory:
                    observed[path] = {"kind": "dir", "mode": mode, "size": 0, "sha256": ""}
                    with _child(src, name) as child:
                        _same(info, os.fstat(child))
                        _match_metadata(child, metadata)
                        with _child(dst, name, create=True) if dst is not None else nullcontext() as copy:
                            visit(child, copy, path + "/")
                            if copy is not None:
                                os.fchmod(copy, mode)
                                os.fsync(copy)
                else:
                    digest = _file(src, dst, name, info, deadline, metadata, budget)
                    observed[path] = {"kind": "file", "mode": mode, "size": info.st_size, "sha256": digest}
                _same(info, _entry(src, name))
        _same(before, os.fstat(src))
        _check(deadline)

    visit(source, target, "")
    return observed


def manifest(root: Path, *, deadline: float, skip_control: bool = True, budget: ScanBudget | None = None) -> dict:
    """Inventory the primary checkout, including Git and ignored data."""
    if budget:
        budget.debit()  # The root itself is not a child of any scanned directory.
    with _guard(), _directory(_canonical(root), deadline) as source:
        return _scan(source, deadline, skip_control, budget=budget)


def required_bytes(expected: dict) -> int:
    """Estimate content and a metadata block per entry for two independent trees."""
    return 2 * (4096 + sum(4096 + row["size"] for row in expected.values()))


def _verify(actual: dict, expected: dict) -> None:
    if actual != expected:
        raise LifecycleError("migration paths, modes or content changed")


def _private(fd: int) -> None:
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise LifecycleError("migration destination must be private")


def _exists(parent: int, name: str) -> bool:
    try:
        _entry(parent, name)
    except FileNotFoundError:
        return False
    return True


def _publish(parent: int, name: str, source: int, expected: dict, deadline: float, skip_control: bool) -> None:
    if not _exists(parent, name):
        # A partial stage stays private for inspection. Never merge into a previously
        # published tree or guess the ownership of a stage left by a dead process.
        stage = ".ai-task-copy-" + uuid.uuid4().hex
        with _child(parent, stage, create=True) as dst:
            _private(dst)
            _verify(_scan(source, deadline, skip_control, dst), expected)
            os.fsync(dst)
            _verify(_scan(dst, deadline, False), expected)
        _check(deadline)
        _rename_exclusive(parent, stage, name)
    os.fsync(parent)


def copy_verified(
    root: Path, target: Path, expected: dict, *, deadline: float, skip_control: bool = True,
) -> None:
    """Publish a snapshot and restore from it into a separate private sibling."""
    with _guard():
        root, target = _canonical(root), _canonical(target)
        source_key = Path(_key(str(root)))
        for output in (target, target.with_name(target.name + ".restore")):
            key = Path(_key(str(output)))
            if (source_key.is_relative_to(key)
                    or (key.is_relative_to(source_key) and not (
                        skip_control and output.parent.is_relative_to(root / ".git" / _CONTROL)
                    ))):
                raise LifecycleError("migration copy overlaps source")
        _verify(manifest(root, deadline=deadline, skip_control=skip_control), expected)
        trial = target.name + ".restore"
        with _directory(target.parent, deadline) as parent:
            snapshot_exists = _exists(parent, target.name)
            trial_exists = _exists(parent, trial)
            if trial_exists and not snapshot_exists:
                raise LifecycleError("restore without migration snapshot, inspect before retry")
            missing = 2 - snapshot_exists - trial_exists
            if shutil.disk_usage(parent).free < missing * (required_bytes(expected) // 2):
                raise LifecycleError("insufficient space for migration copy and restore")
            with _directory(root, deadline) as source:
                metadata = _metadata(source)
                _publish(parent, target.name, source, expected, deadline, skip_control)
            with _child(parent, target.name) as snapshot:
                _private(snapshot)
                _match_metadata(snapshot, metadata)
                if snapshot_exists and not trial_exists:
                    _verify(_scan(snapshot, deadline, False), expected)
                _publish(parent, trial, snapshot, expected, deadline, False)
                with _child(parent, trial) as restored:
                    _private(restored)
                    _match_metadata(restored, metadata)
                    _verify(_scan(restored, deadline, False), expected)
                _verify(_scan(snapshot, deadline, False), expected)
            with _directory(root, deadline) as source:
                _match_metadata(source, metadata)
                _verify(_scan(source, deadline, skip_control), expected)
