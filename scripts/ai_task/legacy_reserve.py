"""A compact, independently readable copy of the exact pre-transition primary tree."""

from __future__ import annotations

import hashlib
import os
import stat
import time
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path

from ai_task import migration_copy, migration_plan
from ai_task.local_storage import open_local_regular_file
from ai_task.migration import _digest, _require
from ai_task.project_mode import WORKTREE_PASS_BYTES, LifecycleError, _private
from ai_task.resource_journal import _sync_directory


@contextmanager
def _reader(path):
    try:
        with (open_local_regular_file(path, expected=_private(path)) as stream,
              zipfile.ZipFile(stream, "r") as archive):
            yield archive
    except LifecycleError:
        raise
    except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error) as exc:
        raise LifecycleError("unreadable legacy reserve, retain data") from exc


def _copy(source, size, deadline, output=None):
    digest = hashlib.sha256()
    while size:
        migration_copy._check(deadline)
        block = source.read(min(size, 1024**2))
        _require(block, "short legacy reserve entry")
        size -= len(block)
        digest.update(block)
        if output is not None:
            output.write(block)
    _require(not source.read(1), "legacy reserve entry grew")
    return digest.hexdigest()


class Reserve(migration_plan._Inventory):
    """The original migration digest binds names, modes, lengths and file hashes."""

    def read(self, name):
        row = self.files[name]
        _require(row["kind"] == "file" and row["size"] <= WORKTREE_PASS_BYTES)
        self.remaining()
        with _reader(self.root) as archive:
            _require(archive.getinfo(name).file_size == row["size"])
            data = archive.read(name)
        _require(len(data) == row["size"] and hashlib.sha256(data).hexdigest() == row["sha256"])
        return data


def write(backup, target):
    """Publish nothing until every source byte has matched the original manifest."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(target, flags, 0o600), "wb") as stream:
        with zipfile.ZipFile(stream, "w") as archive:
            for name, row in sorted(backup.files.items()):
                backup.remaining()
                directory = row["kind"] == "dir"
                item = zipfile.ZipInfo(name + "/" if directory else name)
                item.external_attr = ((stat.S_IFDIR if directory else stat.S_IFREG) | row["mode"]) << 16
                item.compress_type = zipfile.ZIP_DEFLATED
                item.file_size = row["size"]
                if directory:
                    archive.writestr(item, b"")
                    continue
                with (open_local_regular_file(backup.root / name) as source,
                      archive.open(item, "w") as dest):
                    _require(_copy(source, row["size"], backup.deadline, dest) == row["sha256"],
                             "legacy source changed during compaction")
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(target.parent)


def verify(path, record, deadline, budget=None):
    inventory = Reserve(path, deadline)
    with _reader(path) as archive:
        for item in archive.infolist():
            inventory.remaining()
            name = item.filename.removesuffix("/")
            _require(name and item.orig_filename == item.filename and not name.startswith("/")
                     and all(part not in ("", ".", "..") for part in name.split("/"))
                     and name not in inventory.files, "ambiguous reserve entry")
            mode = item.external_attr >> 16
            directory = item.is_dir()
            _require(stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode))
            _require(not directory or item.file_size == 0)
            if budget:
                budget.debit()
                budget.payload(item.file_size)
            with archive.open(item) as source:
                digest = _copy(source, item.file_size, deadline)
            inventory.files[name] = {"kind": "dir" if directory else "file", "mode": stat.S_IMODE(mode),
                                     "size": item.file_size, "sha256": "" if directory else digest}
    _require(_digest(inventory.files) == record["source"], "reserve does not match the migration")
    return inventory


def restore(backup, destination: Path):
    """Restore only to a new private directory. Never follow the archived Git pointers."""
    _require(destination.is_absolute() and destination.parent.resolve(strict=True) == destination.parent)
    _private(destination.parent, directory=True)
    destination.mkdir(mode=0o700)
    with _reader(backup.root) as archive:
        for name, row in sorted(backup.files.items()):
            backup.remaining()
            target = destination / name
            if row["kind"] == "dir":
                target.mkdir(mode=0o700)
                continue
            with (archive.open(name) as source, open(target, "xb") as output):
                _require(_copy(source, row["size"], backup.deadline, output) == row["sha256"])
                os.fchmod(output.fileno(), row["mode"])
        for name, row in sorted(backup.files.items(), reverse=True):
            if row["kind"] == "dir":
                (destination / name).chmod(row["mode"])
    _require(time.monotonic() < backup.deadline and migration_copy.manifest(
        destination, deadline=backup.deadline, skip_control=False) == backup.files,
        "independent recovery differs from the original project")
