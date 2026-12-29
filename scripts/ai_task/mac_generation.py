"""Monitor one fixed, flat APFS fixture under continuous private host exclusion."""

from __future__ import annotations

import hashlib
import os
import select
import stat
from contextlib import ExitStack, closing
from pathlib import Path

from ai_task.generation_files import _count, _metadata
from ai_task.maintenance_budget import charge_metadata
from ai_task.project_mode import LifecycleError, present
from ai_task.publication import _directory, _id
from ai_task.resource_journal import canonical_json


def _require(ok):
    if not ok:
        raise LifecycleError("flat publication changed or unobservable, retain data")


class FlatGeneration:
    """A bounded set of read-only descriptors, never a substitute for isolation.

    Admission requires the exact 513-file fixture. Keep the handles across pauses.
    Each committed effect consumes the tail of the authenticated lexical order.
    The admission check in generation_files still validates the actual manifest.
    """

    def __init__(self, stack: ExitStack, root: Path, path: Path, check_time, *, expected: dict | None = None):
        _require(expected is None or len(expected) == 513)
        self.path = path
        self.pending = None
        self.failed = False
        self.gone = False
        self.files = []
        self.bytes_read = 0
        self.prefixes = [hashlib.sha256(b"").digest()]
        self.queue = stack.enter_context(closing(select.kqueue()))
        with _directory(root, path) as fd:
            self.directory = os.dup(fd)
            stack.callback(os.close, self.directory)
        self.identity = _id(os.fstat(self.directory))
        self.version = self._directory_version()
        _count(self.directory, 513)
        self.flags = (select.KQ_NOTE_DELETE | select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND
                      | select.KQ_NOTE_ATTRIB | select.KQ_NOTE_LINK | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE)
        for index in range(513):
            check_time()
            name = f"item-{index:06}"
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
            stack.callback(os.close, fd)
            _require(not self.queue.control([select.kevent(
                fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=self.flags,
            )], 0, 0))
            info = os.fstat(fd)
            _metadata(fd)
            charge_metadata(256)
            data = name.encode("ascii") if expected is None else None
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_dev == self.identity[0]
                     and info.st_size <= 65536)
            actual = os.read(fd, info.st_size + 1)
            digest = hashlib.sha256(actual).hexdigest()
            _require(len(actual) == info.st_size and (actual == data if expected is None else digest == expected.get(name)))
            self.bytes_read += len(actual)
            record = [*_id(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns, digest]
            self.files.append((fd, name, record))
            self.prefixes.append(hashlib.sha256(self.prefixes[-1] + canonical_json([name, record])).digest())
        self.snapshot()

    def _directory_version(self):
        charge_metadata(256)
        _metadata(self.directory)
        info = os.fstat(self.directory)
        _require(_id(info) == self.identity and os.path.samestat(self.path.lstat(), info))
        return [*self.identity, info.st_ctime_ns, info.st_mtime_ns]

    def admit(self, name, identity):
        _require(self.pending is None and not self.gone)
        self.snapshot()
        if self.files:
            fd, expected, record = self.files[-1]
            _require(name == expected and identity == record)
            self.pending = fd
        else:
            _require(name == "." and identity == self.identity)
            _require(not self.queue.control([select.kevent(
                self.directory, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=self.flags,
            )], 0, 0))
            self.pending = self.directory

    def snapshot(self):
        # Reading the queue consumes evidence. Never retry a failed read as
        # if an empty queue proved an unchanged generation.
        _require(not self.failed)
        self.failed = True
        result = self._snapshot()
        self.failed = False
        return result

    def _snapshot(self):
        events = self.queue.control(None, 2, 0)
        if self.gone:
            _require(not events and not present(self.path))
            return "absent"
        if self.pending is not None:
            _require(len(events) == 1 and events[0].filter == select.KQ_FILTER_VNODE
                     and not events[0].flags & (select.KQ_EV_ERROR | select.KQ_EV_EOF)
                     and events[0].ident == self.pending
                     and events[0].fflags in (select.KQ_NOTE_DELETE, select.KQ_NOTE_DELETE | select.KQ_NOTE_LINK))
        if self.pending == self.directory:
            _require(not self.files and not present(self.path))
            self.gone = True
            self.pending = None
            return "absent"
        current = self._directory_version()
        if self.pending is None:
            _require(not events and current == self.version)
        else:
            fd, name, _ = self.files[-1]
            _require(fd == self.pending and os.fstat(fd).st_nlink == 0 and not present(self.path / name))
            self.files.pop()
            self.prefixes.pop()
            self.pending = None
            self.version = current
        _count(self.directory, len(self.files))
        return hashlib.sha256(self.prefixes[-1] + canonical_json(current)).hexdigest()
