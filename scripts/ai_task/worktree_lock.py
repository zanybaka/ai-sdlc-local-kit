"""Serialize checkout preservation, release and disposable cache eviction."""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from ai_task import state as state_io
from ai_task.local_storage import require_local_metadata
from ai_task.project_mode import LifecycleError


class WorktreeMaintenanceBusy(ValueError):
    """Another process owns the nonblocking checkout-maintenance lock."""


@dataclass
class WorktreeMaintenanceLease:
    root: Path
    read_only: bool
    active: bool = True


@dataclass(frozen=True)
class _Owner:
    lease: WorktreeMaintenanceLease
    pid: int
    thread: int
    path: Path
    read_only: bool
    identity: os.stat_result

    def check(self) -> None:
        current = require_local_metadata(self.path)
        if (not os.path.samestat(self.identity, current) or current.st_nlink != 1
                or current.st_ctime_ns != self.identity.st_ctime_ns):
            raise ValueError("maintenance lock was replaced or changed")


_current: ContextVar[_Owner | None] = ContextVar("worktree_lock", default=None)


@contextmanager
def worktree_maintenance_lock(
    root: Path, *, read_only: bool = False, held: WorktreeMaintenanceLease | None = None,
    create: bool = True,
) -> Iterator[WorktreeMaintenanceLease]:
    """Lock before the state lock. An internal caller can pass its live lease."""
    path = root / ".ai-task/cleanup/worktree-maintenance.lock"
    if held is not None:
        context = _current.get()
        if (context is None or context.lease is not held or context.pid != os.getpid()
                or context.thread != threading.get_ident() or context.path != path
                or not held.active or held.root != root or (context.read_only and not read_only)):
            raise ValueError("invalid checkout maintenance lock ownership")
        context.check()
        yield held
        context.check()
        return
    if any(item.is_symlink() for item in (path, path.parent, path.parent.parent)):
        raise ValueError("symlinked maintenance lock is unsupported")
    if not read_only and create:
        path.parent.mkdir(parents=True, exist_ok=True)
    if not stat.S_ISDIR(require_local_metadata(path.parent).st_mode):
        raise ValueError("maintenance lock parent is not a local directory")
    flags = os.O_RDONLY if read_only else os.O_RDWR
    if not read_only and create:
        flags |= os.O_CREAT
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        info = os.fstat(fd)
        current = require_local_metadata(path)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino):
            raise ValueError("maintenance lock is not an unchanged local regular file")
        try:
            if state_io.fcntl is not None:
                state_io.fcntl.flock(fd, state_io.fcntl.LOCK_EX | state_io.fcntl.LOCK_NB)
            elif state_io.msvcrt is not None:
                state_io.msvcrt.locking(fd, state_io.msvcrt.LK_NBLCK, 1)
            else:
                raise ValueError("maintenance locking unavailable; retain checkout")
        except OSError as exc:
            raise WorktreeMaintenanceBusy("another worktree maintenance pass is busy") from exc
        lease = WorktreeMaintenanceLease(root, read_only)
        owner = _Owner(lease, os.getpid(), threading.get_ident(), path, read_only, info)
        token = _current.set(owner)
        try:
            owner.check()
            yield lease
            owner.check()
        finally:
            lease.active = False
            _current.reset(token)
            if state_io.fcntl is not None:
                state_io.fcntl.flock(fd, state_io.fcntl.LOCK_UN)
            else:
                state_io.msvcrt.locking(fd, state_io.msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


@contextmanager
def wave_start_lock(root: Path, policy: dict) -> Iterator[Callable[[], None]]:
    """Serialize admission only until the run claim becomes visible."""
    from ai_task import runtime_state

    settings = policy.get("storage", {})
    if runtime_state.current() is None and not {"wave_task_bytes", "wave_reserve_bytes"}.intersection(settings):
        yield lambda: None
        return
    deadline = time.monotonic() + 5
    with ExitStack() as locks:
        while True:
            try:
                locks.enter_context(worktree_maintenance_lock(root))
                break
            except WorktreeMaintenanceBusy as exc:
                if time.monotonic() >= deadline:
                    raise LifecycleError("wave admission busy, retry after the current start or maintenance") from exc
                time.sleep(0.05)
            except (OSError, ValueError) as exc:
                raise LifecycleError(f"cannot lock wave admission: {exc}") from exc
        owner = _current.get()
        if owner is None:
            raise LifecycleError("wave admission owner unavailable")
        yield owner.check
        try:
            locks.close()
        except (OSError, ValueError) as exc:
            raise LifecycleError(f"wave admission lost: {exc}") from exc
