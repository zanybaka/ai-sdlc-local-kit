"""Read-only evidence for retained paths during a caller-guaranteed offline window."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path, PureWindowsPath

from ai_task.migration_copy import _check, _directory, _entry, _key
from ai_task.project_mode import LifecycleError


def _version(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_uid, info.st_gid,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_flags", 0))


def _same(info: os.stat_result, expected: tuple) -> None:
    if _version(info) != expected:
        raise LifecycleError("retained history changed during inspection")


def _exact(fd: int, expected: str) -> None:
    # Darwin can open the same path under a different spelling. Avoid listing
    # unrelated siblings of the selected roots just to verify their names.
    if sys.platform == "darwin":
        import fcntl

        actual = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
        if (actual if os.path.isabs(expected) else os.path.basename(actual)) != os.fsencode(expected):
            raise LifecycleError("ambiguous retained history path")


@contextmanager
def _opened(parent: int, name: str, expected: tuple, *, directory: bool, exact: bool) -> Iterator[int]:
    flags = os.O_NOFOLLOW | os.O_RDONLY | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
    fd = os.open(name, flags, dir_fd=parent)
    try:
        _same(os.fstat(fd), expected)
        if exact:
            _exact(fd, name)
        yield fd
        _same(os.fstat(fd), expected)
    finally:
        os.close(fd)


def _paths(paths: list[str], deadline: float) -> None:
    keys = []
    for path in paths:
        _check(deadline)
        if (not isinstance(path, str) or "\0" in path or "\\" in path
                or PureWindowsPath(path).drive or any(part in ("", ".", "..") for part in path.split("/"))):
            raise LifecycleError("invalid retained history path")
        keys.append(tuple(map(_key, path.split("/"))))
    for left, right in pairwise(sorted(keys)):
        if left == right[:len(left)]:
            raise LifecycleError("overlapping or ambiguous retained history paths")


@dataclass(slots=True)
class _Node:
    version: tuple
    children: dict[str, _Node] | None = None


@dataclass
class _Scan:
    deadline: float
    entries: int
    remaining: int
    device: int
    uid: int

    def observe(self, parent: int, name: str) -> os.stat_result:
        _check(self.deadline)
        info = _entry(parent, name)
        if info.st_dev != self.device or info.st_uid != self.uid:
            raise LifecycleError("foreign owner or device in retained history")
        return info

    def file(self, fd: int, size: int) -> bytes:
        digest = hashlib.sha256()
        while size:
            _check(self.deadline)
            data = os.read(fd, min(size, 1024 * 1024))
            if not data:
                raise LifecycleError("short retained history read")
            digest.update(data)
            size -= len(data)
        if os.read(fd, 1):
            raise LifecycleError("retained history file grew")
        return digest.digest()

    def visit(self, parent: int, name: str, children: dict, *, selected: bool = False) -> bytes:
        if self.entries <= 0:
            raise LifecycleError("retained history entry limit exceeded")
        self.entries -= 1
        info = self.observe(parent, name)
        node = children[name] = _Node(_version(info))
        digest = hashlib.sha256(str(node.version).encode("ascii"))
        if stat.S_ISDIR(info.st_mode):
            node.children = {}
            with _opened(parent, name, node.version, directory=True, exact=selected) as fd:
                members = {}
                with os.scandir(fd) as entries:
                    for entry in entries:
                        key = _key(entry.name)
                        if key in members:
                            raise LifecycleError("ambiguous retained history member")
                        members[key] = (entry.name.encode(), self.visit(fd, entry.name, node.children))
                for raw, child in sorted(members.values()):
                    digest.update(len(raw).to_bytes(4, "big") + raw + child)
        elif stat.S_ISREG(info.st_mode) or (not selected and stat.S_ISLNK(info.st_mode)):
            if not 0 <= info.st_size <= self.remaining:
                raise LifecycleError("retained history byte limit exceeded")
            self.remaining -= info.st_size
            if stat.S_ISREG(info.st_mode):
                with _opened(parent, name, node.version, directory=False, exact=selected) as fd:
                    digest.update(self.file(fd, info.st_size))
            else:
                target = os.readlink(os.fsencode(name), dir_fd=parent)
                if len(target) != info.st_size:
                    raise LifecycleError("retained history link changed")
                digest.update(hashlib.sha256(target).digest())
        else:
            raise LifecycleError("unsupported retained history entry")
        return digest.digest()

    def select(self, parent: int, parts: list[str], observed: dict) -> bytes:
        name = parts[0]
        if len(parts) == 1:
            return self.visit(parent, name, observed, selected=True)
        info = self.observe(parent, name)
        if not stat.S_ISDIR(info.st_mode):
            raise LifecycleError("unsupported retained history ancestor")
        node = observed.setdefault(name, _Node(_version(info), {}))
        with _opened(parent, name, node.version, directory=True, exact=True) as fd:
            return self.select(fd, parts[1:], node.children)

    def verify(self, parent: int, observed: dict) -> None:
        # A write to an earlier file need not change its containing directory.
        # Recheck every name and version after reading the last selected tree.
        for name, node in observed.items():
            _same(self.observe(parent, name), node.version)
            if node.children:
                with _opened(parent, name, node.version, directory=True, exact=False) as fd:
                    self.verify(fd, node.children)


def fingerprint(root: Path, paths: list[str], *, deadline: float, max_entries: int, max_bytes: int) -> dict[str, dict]:
    """Count each selected name once, including hard links and opaque link text."""
    if (root.anchor != "/" or ".." in root.parts or not isinstance(paths, list)
            or type(max_entries) is not int or type(max_bytes) is not int
            or len(paths) > max_entries or max_bytes < 0):
        raise LifecycleError("invalid retained history scope or limits")
    try:
        _paths(paths, deadline)
        with _directory(root, deadline) as fd:
            _exact(fd, str(root))
            info = os.fstat(fd)
            if info.st_uid != os.geteuid():
                raise LifecycleError("foreign retained history root")
            scan = _Scan(deadline, max_entries, max_bytes, info.st_dev, info.st_uid)
            observed, result = {}, {}
            for path in paths:
                entries, remaining = scan.entries, scan.remaining
                digest = scan.select(fd, path.split("/"), observed)
                sha256 = hashlib.sha256(b"history-v1\0" + path.encode() + b"\0" + digest)
                result[path] = {"sha256": sha256.hexdigest(), "entries": entries - scan.entries,
                                "bytes": remaining - scan.remaining}
            scan.verify(fd, observed)
            _same(os.fstat(fd), _version(info))
            return result
    except (OSError, ValueError, RecursionError, NotImplementedError) as exc:
        raise LifecycleError("cannot verify retained history") from exc
