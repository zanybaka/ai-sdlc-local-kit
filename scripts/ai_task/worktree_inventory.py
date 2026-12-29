"""Bounded worktree discovery and live storage samples for housekeeping."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ai_task.artifacts import _safe_path
from ai_task.local_storage import (
    _DATALESS,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.state import _state_lock, _write_json_atomic

_PATH = ".ai-task/worktrees"
_CHECKPOINT = ".ai-task/cleanup/worktree-inventory.json"
_CHECKPOINT_BYTES = 8 * 1024 * 1024
_MAX_PATHS = 4096
_PAGE_SIZE = 128
_MAX_REPLAY = 100000
MAX_CONSECUTIVE_PRESSURE_PASSES = 2
CONTINUE_WORKTREE_INVENTORY = "continue `ai-task housekeeping --phase close`, then inspect `ai-task storage audit`"
WorktreeObservation = tuple[int, int, int, list[int]]  # device, inode, logical bytes, parent generation


def _generation(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _relative(value: Any) -> bool:
    if not isinstance(value, str) or not value or len(value) > 1024 or "\x00" in value:
        return False
    try:
        # Bound the serialized checkpoint even for names that need escaping.
        if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > 768:
            return False
    except UnicodeEncodeError:
        return False
    path = Path(value)
    return (
        not path.is_absolute() and not path.drive and "." not in value.split("/")
        and ".." not in path.parts and path.as_posix() == value
    )


def _valid_frame(frame: Any) -> bool:
    if not isinstance(frame, list) or len(frame) != 4:
        return False
    name, offset, anchor, generation = frame
    return (
        (name == "" or _relative(name))
        and type(offset) is int and 0 <= offset <= _MAX_REPLAY
        and isinstance(anchor, str) and len(anchor) == (32 if offset else 0)
        and isinstance(generation, list) and len(generation) in {0, 4}
        and all(type(part) is int for part in generation)
    )


@dataclass
class WorktreeInventory:
    """Saved positions select work. Saved sizes only rank paths for a fresh stat."""

    root_generation: list[int] = field(default_factory=list)
    frontier: list[list[Any]] = field(default_factory=list)
    witnesses: dict[str, int] = field(default_factory=dict)
    version_read: list[int] | None = None
    error: str | None = None
    changed: bool = False
    pressure_passes: int = 0


def read_worktree_inventory(root: Path) -> WorktreeInventory:
    try:
        path = _safe_path(root, _CHECKPOINT)
        info = require_local_metadata(path)
        document = json.loads(read_local_regular_file(path, _CHECKPOINT_BYTES, expected=info))
        generation, frontier, witnesses = (document[key] for key in ("root", "frontier", "witnesses"))
        pressure_passes = document.get("pressure_passes", 0)
        if (
            document.get("version") != 1
            or not isinstance(generation, list) or len(generation) not in {0, 4}
            or (not generation and (frontier or witnesses))
            or not all(type(part) is int for part in generation)
            or type(pressure_passes) is not int or not 0 <= pressure_passes <= MAX_CONSECUTIVE_PRESSURE_PASSES
            or not isinstance(frontier, list) or len(frontier) > _MAX_PATHS
            or not all(_valid_frame(frame) for frame in frontier)
            or len({frame[0] for frame in frontier}) != len(frontier)
            or not isinstance(witnesses, dict) or len(witnesses) > _MAX_PATHS
            or not all(_relative(name) and type(size) is int and size >= 0 for name, size in witnesses.items())
        ):
            return WorktreeInventory(error="worktree inventory checkpoint has an unsupported format")
        return WorktreeInventory(generation, frontier, witnesses, _generation(info), pressure_passes=pressure_passes)
    except FileNotFoundError:
        return WorktreeInventory()
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return WorktreeInventory(error=f"worktree inventory checkpoint could not be read: {exc}")


def save_worktree_inventory(root: Path, inventory: WorktreeInventory, deadline: float) -> None:
    if not inventory.changed or inventory.error or time.monotonic() >= deadline:
        return
    with _state_lock(root, timeout_seconds=0):
        path = _safe_path(root, _CHECKPOINT)
        try:
            current = _generation(require_local_metadata(path))
        except FileNotFoundError:
            current = None
        if current == inventory.version_read and time.monotonic() < deadline:
            _write_json_atomic(path, {
                "version": 1, "root": inventory.root_generation,
                "frontier": inventory.frontier, "witnesses": inventory.witnesses,
                "pressure_passes": inventory.pressure_passes,
            })


@contextmanager
def _directory(root: Path, name: str, deadline: float) -> Iterator[int]:
    """Pin each directory component, including the managed namespace."""
    require_local_metadata(root)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    try:
        for component in (*Path(_PATH).parts, *Path(name).parts):
            if time.monotonic() >= deadline:
                raise TimeoutError("worktree inventory reached its deadline")
            expected = os.stat(component, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(expected.st_mode):
                raise ValueError("worktree directory path changed or became a symlink")
            if getattr(expected, "st_flags", 0) & _DATALESS:
                raise ValueError("cloud placeholder directory retained without traversal")
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if _generation(os.fstat(fd)) != _generation(expected):
                raise ValueError("worktree directory changed before traversal")
        yield fd
    finally:
        os.close(fd)


def _observation(info: os.stat_result, parent_generation: list[int]) -> WorktreeObservation:
    if getattr(info, "st_flags", 0) & _DATALESS:
        raise ValueError("cloud placeholder entry retained without traversal")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
        raise ValueError("special entry retained without traversal")
    return info.st_dev, info.st_ino, info.st_size, parent_generation


def _descriptors_supported() -> bool:
    return os.scandir in os.supports_fd and {os.open, os.stat} <= os.supports_dir_fd


def _assembly_allowance(remaining: int) -> int:
    return min(remaining, max(1, remaining // 8))


def _check_witnesses(
    root: Path, witnesses: dict[str, int], current: dict[str, WorktreeObservation],
    budget: dict[str, int], deadline: float,
) -> None:
    for name in sorted(witnesses, key=witnesses.__getitem__, reverse=True):
        if budget["remaining"] <= 0 or time.monotonic() >= deadline - .002:
            break
        if name in current:
            continue
        budget["remaining"] -= 1
        parent, _, leaf = name.rpartition("/")
        try:
            with _directory(root, parent, deadline) as fd:
                generation = _generation(os.fstat(fd))
                current[name] = _observation(os.stat(leaf, dir_fd=fd, follow_symlinks=False), generation)
        except TimeoutError:
            break
        except (OSError, ValueError):
            witnesses.pop(name)


def _qualified_observations(
    root: Path, current: dict[str, WorktreeObservation], budget: dict[str, int], deadline: float,
) -> dict[str, WorktreeObservation]:
    """Reopen named parents after sampling and keep only their same generation."""
    groups: dict[str, dict[str, WorktreeObservation]] = {}
    for path, observation in current.items():
        parent = path.rpartition("/")[0]
        groups.setdefault(parent, {})[path] = observation
    qualified = {}
    ordered = sorted(
        groups.items(), key=lambda group: sum(value[2] for value in group[1].values()), reverse=True,
    )
    for parent, files in ordered:
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            break
        budget["remaining"] -= 1
        try:
            with _directory(root, parent, deadline) as fd:
                generation = _generation(os.fstat(fd))
        except (OSError, ValueError):
            continue
        qualified.update({path: value for path, value in files.items() if value[3] == generation})
    return qualified


def _pressure_report(files: dict[str, WorktreeObservation]) -> dict[str, Any]:
    # Case-only renames and hard links can make one inode accessible by more
    # than one sampled spelling. Count only its smallest observed size.
    by_identity: dict[tuple[int, int], int] = {}
    for device, inode, size, _ in files.values():
        identity = device, inode
        by_identity[identity] = min(size, by_identity.get(identity, size))
    return {
        "available": True,
        "logical_bytes": sum(by_identity.values()),
        "measured_paths": len(files),
        "measured_file_identities": len(by_identity),
    }


def measure_worktree_pressure(
    root: Path, fresh: dict[str, int], budget: dict[str, int], deadline: float,
) -> dict[str, Any]:
    """Measure fresh scan candidates in a separate, bounded no-follow sample."""
    if fresh and not _descriptors_supported():
        return {"available": False, "reason": "safe directory descriptor traversal is unavailable"}
    paths = {path: size for path, size in fresh.items() if _relative(path)}
    current: dict[str, WorktreeObservation] = {}
    parents = len({path.rpartition("/")[0] for path in paths})
    reserve = max(_assembly_allowance(budget["remaining"]), min(parents, budget["remaining"] // 2))
    budget["remaining"] -= reserve
    check_deadline = (time.monotonic() + deadline * 4) / 5
    _check_witnesses(root, paths, current, budget, check_deadline)
    budget["remaining"] += reserve
    qualified = _qualified_observations(root, current, budget, deadline)
    return {
        **_pressure_report(qualified),
        "unmeasured_paths": len(fresh.keys() - qualified.keys()),
    }


def _replay(
    entries: Iterator[os.DirEntry], offset: int, anchor: str, replay: dict[str, int], deadline: float,
) -> bool:
    last = ""
    for _ in range(offset):
        if replay["remaining"] <= 0 or time.monotonic() >= deadline:
            raise TimeoutError("unmeasured directory prefix reached the replay bound")
        entry = next(entries, None)
        if entry is None:
            return False
        last = entry.name
        replay["remaining"] -= 1
    return _anchor(last) == anchor


def _anchor(name: str) -> str:
    return hashlib.blake2b(os.fsencode(name), digest_size=16).hexdigest() if name else ""


def _discover_page(
    root: Path, frame: list[Any], budget: dict[str, int], replay: dict[str, int],
    deadline: float, frontier_slots: int,
) -> tuple[list[Any] | None, list[list[Any]], dict[str, WorktreeObservation], str | None]:
    name, offset, anchor, generation = frame
    children: list[list[Any]] = []
    files: dict[str, WorktreeObservation] = {}
    reason = None
    with _directory(root, name, deadline) as fd:
        before = _generation(os.fstat(fd))
        if generation != before:
            offset, anchor = 0, ""
        with os.scandir(fd) as entries:
            if not _replay(entries, offset, anchor, replay, deadline):
                return [name, 0, "", before], [], {}, "directory order changed during pagination"
            for _ in range(min(_PAGE_SIZE, budget["remaining"])):
                if time.monotonic() >= deadline - .002:
                    reason = "worktree inventory reached its deadline"
                    break
                entry = next(entries, None)
                if entry is None:
                    offset = 0
                    break
                if offset >= _MAX_REPLAY or len(children) >= frontier_slots:
                    reason = "worktree inventory reached its directory cursor or frontier limit"
                    break
                budget["remaining"] -= 1
                offset += 1
                anchor = _anchor(entry.name)
                path = f"{name}/{entry.name}" if name else entry.name
                if not _relative(path):
                    reason = "worktree entry cannot be represented in the bounded inventory"
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        children.append([path, 0, "", []])
                    else:
                        files[path] = _observation(info, before)
                except (OSError, ValueError) as exc:
                    reason = str(exc)
        # Check the named directory again to catch a moved open descriptor.
        with _directory(root, name, deadline) as reopened:
            if _generation(os.fstat(reopened)) != before:
                return [name, 0, "", []], [], {}, "directory changed during pagination"
    return ([name, offset, anchor, before] if offset else None), children, files, reason


def sample_worktree_inventory(
    root: Path, inventory: WorktreeInventory, fresh: dict[str, int],
    budget: dict[str, int], deadline: float,
) -> dict[str, Any]:
    """Continue bounded discovery while counting only distinct current observations."""
    if inventory.error:
        return {"available": False, "reason": inventory.error}
    if not _descriptors_supported():
        return {"available": False, "reason": "safe directory descriptor traversal is unavailable"}
    try:
        with _directory(root, "", deadline) as fd:
            generation = _generation(os.fstat(fd))
    except (OSError, ValueError) as exc:
        return {"available": False, "reason": str(exc)}
    before = budget["remaining"]
    # The ordinary namespace scan supplies ranking only. Every contributing
    # file needs its own no-follow stat in the pressure pass.
    candidates = inventory.witnesses | {
        path: size for path, size in fresh.items() if _relative(path)
    }
    current: dict[str, WorktreeObservation] = {}
    reserve = _assembly_allowance(before)
    budget["remaining"] -= reserve
    check_deadline = (time.monotonic() + deadline * 4) / 5
    # Leave room to recheck earlier observations. Measuring the next page
    # first avoids spending the witness allowance on the same paths twice.
    discovery_allowance = budget["remaining"]
    if candidates:
        discovery_allowance = min(discovery_allowance, max(1, discovery_allowance // 2))
    discovery = {"remaining": discovery_allowance}
    discovery_deadline = (time.monotonic() + check_deadline) / 2 if candidates else check_deadline
    frontier = deque(inventory.frontier if generation == inventory.root_generation else [])
    if not frontier:
        frontier.append(["", 0, "", []])
    replay = {"remaining": _MAX_REPLAY}
    pages = 0
    reason = None
    while frontier and discovery["remaining"] > 0 and time.monotonic() < discovery_deadline:
        frame = frontier.popleft()
        try:
            continuation, children, files, issue = _discover_page(
                root, frame, discovery, replay, discovery_deadline, _MAX_PATHS - len(frontier) - 1,
            )
        except TimeoutError as exc:
            frontier.append(frame)
            reason = str(exc)
            break
        except (OSError, ValueError) as exc:
            reason = str(exc)
            # A renamed, removed or refused directory will be rediscovered
            # in the next cycle if it becomes available again.
            continue
        pages += 1
        reason = issue or reason
        frontier.extend(children)
        if continuation is not None:
            frontier.append(continuation)
        current.update(files)
        if not children and not files and continuation == frame:
            break  # A full frontier or unchanged cursor must yield.
    budget["remaining"] -= discovery_allowance - discovery["remaining"]
    _check_witnesses(root, candidates, current, budget, check_deadline)
    budget["remaining"] += reserve
    qualified = _qualified_observations(root, current, budget, deadline - .002)
    try:
        with _directory(root, "", deadline) as fd:
            if _generation(os.fstat(fd)) != generation:
                return {"available": False, "reason": "worktree namespace changed during sampling"}
    except (OSError, ValueError) as exc:
        return {"available": False, "reason": str(exc)}
    witnesses = candidates | {
        path: size for path, (_, _, size, _) in qualified.items()
    }
    inventory.witnesses = dict(sorted(witnesses.items(), key=lambda row: row[1], reverse=True)[:_MAX_PATHS])
    inventory.frontier = list(frontier)
    inventory.root_generation = generation
    inventory.changed = pages > 0 or budget["remaining"] != before
    return {
        **_pressure_report(qualified),
        "unmeasured_paths": len((fresh.keys() | candidates.keys() | current.keys()) - qualified.keys()),
        "saved_paths_not_measured": len(inventory.witnesses.keys() - qualified.keys()),
        "pending_directories": len(frontier),
        "next_directory": f"{_PATH}/{frontier[0][0]}".rstrip("/") if frontier else None,
        "next_entry_offset": frontier[0][1] if frontier else None,
        "replayed_names": _MAX_REPLAY - replay["remaining"],
        "reason": reason or (
            "bounded inventory still has queued directories" if frontier
            else "the discovery cycle ended; paths outside the live sample remain unmeasured"
        ),
        "next_action": CONTINUE_WORKTREE_INVENTORY,
    }
