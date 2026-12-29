"""Verify, copy and discard matching dependency trees without following links."""

from __future__ import annotations

import hashlib
import os
import stat
from contextlib import contextmanager
from pathlib import Path

from ai_task import migration_copy as copy
from ai_task.migration import _digest, _require
from ai_task.project_mode import LifecycleError
from ai_task.resource_journal import _sync_directory


def _link(fd, name, info, reference=False):
    descriptor = os.open(name, os.O_RDONLY | os.O_SYMLINK, dir_fd=fd)
    try:
        copy._same(info, os.fstat(descriptor))
        gid, provenance = (None, b"") if reference else copy._metadata(descriptor)
        target = os.readlink(name, dir_fd=fd)
        copy._same(info, copy._entry(fd, name))
        _require(target and not target.startswith("/") and info.st_nlink == 1, "unsupported dependency link")
        return target, gid, provenance.hex()
    finally:
        os.close(descriptor)


def _links(entries, *, allowed=None):
    """Resolve solely against our inventory, including .. after another link."""
    for name, row in entries.items():
        if row[0] != "link":
            continue
        parts = []
        pending = list(reversed(name.split("/")))
        traversals = 0
        while pending:
            part = pending.pop()
            if part == "..":
                _require(parts, "dependency link leaves the tree")
                parts.pop()
            elif part not in ("", "."):
                target = entries.get("/".join([*parts, part]))
                _require(target, "broken dependency link")
                if target[0] == "link":
                    traversals += 1
                    _require(traversals <= 32, "cyclic or excessive dependency link")
                    pending.extend(reversed(target[2].split("/")))
                else:
                    _require(not pending or target[0] == "dir", "invalid dependency link")
                    parts.append(part)
        if allowed is not None:
            _require(allowed("/".join(parts)), "foreign dependency link")


@contextmanager
def _target(dst, name, mode, new):
    if dst is None:
        yield None
    else:
        with copy._child(dst, name, create=new) as directory:
            if new:
                os.fchmod(directory, mode)
            yield directory
            os.fsync(directory)


def _read(fd, name, info, deadline):
    """The read-only reference need not share the copies' OS metadata."""
    digest = hashlib.sha256()
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
        copy._same(info, os.fstat(stream.fileno()))
        while block := stream.read(1024**2):
            copy._check(deadline)
            digest.update(block)
        _require(stream.tell() == info.st_size)
        copy._same(info, os.fstat(stream.fileno()))
    return digest.hexdigest()


def contents(entries):
    """Keep the modes, names, link targets and content hashes of the unchanged primary."""
    return {name: row[:3] for name, row in entries.items()}


def scan(path: Path, deadline: float, *, destination: Path | None = None, partial=False, reference=False,
         completed: dict | None = None, observe=None, finder=None) -> dict:
    """Compare modes, all bytes, group and Darwin provenance. Reject unhandled metadata."""
    _require(not reference or destination is None)
    entries = {}
    writable = stat.S_IWUSR | stat.S_IXUSR

    def visit(src, dst, prefix):
        before = os.fstat(src)
        gid, stamp = (None, b"") if reference else copy._metadata(src)
        if observe and not prefix:
            observe(".", before, gid, stamp)
        seen = set()
        for name in sorted(os.listdir(src)):
            copy._check(deadline)
            key = copy._key(name)
            _require(key not in seen and key != ".git" and len(entries) < 200000,
                     "ambiguous or oversized dependencies")
            seen.add(key)
            source = copy._entry(src, name)
            mode = stat.S_IMODE(source.st_mode)
            relative = prefix + name
            if observe:
                observe(relative, source, None, b"")
            new = completed is None or relative not in completed
            _require(source.st_dev == before.st_dev, "dependency mount boundary")
            if finder and name == ".DS_Store":
                _require(destination is None and not reference and stat.S_ISREG(source.st_mode),
                         "expected independent Finder file")
                entries[relative] = finder(path / relative, source)
            elif stat.S_ISDIR(source.st_mode):
                _require(reference or mode & writable == writable, "read-only dependency directory")
                with copy._child(src, name) as child, _target(dst, name, mode, new) as output:
                    copy._same(source, os.fstat(child))
                    group, prov = (None, b"") if reference else copy._metadata(child)
                    entries[relative] = ["dir", mode, "", group, prov.hex()]
                    visit(child, output, relative + "/")
            elif stat.S_ISREG(source.st_mode) and (reference or source.st_nlink == 1):
                digest = (_read(src, name, source, deadline) if reference
                          else copy._file(src, dst if new else None, name, source, deadline, (gid, stamp)))
                entries[relative] = ["file", mode, digest, gid, stamp.hex(), source.st_size]
            elif stat.S_ISLNK(source.st_mode):
                target, group, prov = _link(src, name, source, reference)
                entries[relative] = ["link", mode, target, group, prov]
                if dst is not None and new:
                    os.symlink(target, name, dir_fd=dst)
            else:
                raise LifecycleError("hardlinked or unsupported dependency entry")
            copy._same(source, copy._entry(src, name))
        copy._same(before, os.fstat(src))
        copy._check(deadline)

    with copy._directory(path, deadline) as source:
        if destination is None:
            visit(source, None, "")
        else:
            if completed is None:
                destination.mkdir(mode=0o700)
            with copy._directory(destination, deadline) as output:
                visit(source, output, "")
                os.fsync(output)
            _sync_directory(destination.parent)
    if not partial:
        _links(entries)
        _require(any(row[0] == "file" for row in entries.values()), "no dependency files")
    return entries


def restore(source: Path, destination: Path, expected: str, deadline: float, *, completed=None):
    """Write only missing entries. A failed trial never permits deleting any source."""
    entries = scan(source, deadline, destination=destination, completed=completed)
    _require(_digest(entries) == expected == _digest(scan(destination, deadline)), "dependency restore differs")
    return entries


def discard(slot: Path, expected: dict, deadline: float):
    """Remove only matching entries from an already isolated committed slot."""
    remaining = scan(slot, deadline, partial=True)
    _require(expected.items() >= remaining.items(), "dependency slot changed")
    for relative in sorted(remaining, reverse=True):
        target = slot / relative
        row = remaining[relative]
        with copy._pin(target.parent, deadline) as parent:
            info = copy._entry(parent, target.name)
            _require(stat.S_IMODE(info.st_mode) == row[1])
            if row[0] == "dir":
                with copy._child(parent, target.name) as child:
                    copy._same(info, os.fstat(child))
                    copy._match_metadata(child, (row[3], bytes.fromhex(row[4])))
                os.rmdir(target.name, dir_fd=parent)
                continue
            if row[0] == "link":
                _require(stat.S_ISLNK(info.st_mode) and list(_link(parent, target.name, info)) == row[2:],
                         "dependency link changed")
            else:
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == row[5])
                digest = copy._file(parent, None, target.name, info, deadline, (row[3], bytes.fromhex(row[4])))
                _require(digest == row[2], "dependency file changed")
            copy._same(info, copy._entry(parent, target.name))
            os.unlink(target.name, dir_fd=parent)
    slot.rmdir()
    _sync_directory(slot.parent)
