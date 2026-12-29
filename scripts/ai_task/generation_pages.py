"""A seekable, authenticated postorder of the producer's exact manifest."""

from __future__ import annotations

import hashlib
import os
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from ai_task.local_storage import decode_evidence
from ai_task.project_mode import LifecycleError, _private
from ai_task.resource_journal import canonical_json

# A frame contains one local path and the identity and fanout of its ancestors.
# Build once while the producer already has the complete tree in memory.
MAX_FRAME = 128 * 1024


def version(info: os.stat_result) -> list:
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def pages(entries: dict, directory: list) -> tuple[bytes, dict]:
    paths = {Path(key): value for key, value in entries.items()}
    fanout = Counter(path.parent for path in paths)
    seen = Counter()
    paths[Path(".")] = directory
    frames = []
    digest = None
    # Reverse lexical order by components puts children before their parent
    # and keeps each subtree contiguous, even for names like a, a.b and a/z.
    for path in sorted(paths, key=lambda p: p.parts):
        parents = [[paths[p], fanout[p], seen[p]] for p in path.parents]
        if path.parts:
            seen[path.parent] += 1
            parents[0][2] += 1
        frame = canonical_json({"name": path.as_posix(), "identity": paths[path],
                                "count": fanout[path], "parents": parents, "next": digest}) + b"\n"
        if len(frame) > MAX_FRAME:
            raise LifecycleError("publication entry exceeds generation page limit")
        frames.append(len(frame).to_bytes(4, "big") + frame)
        digest = hashlib.sha256(frame).hexdigest()
    return b"".join(reversed(frames)), {"records": len(frames), "first": digest}


def evidence(directory: Path, manifest: str, index: dict) -> dict:
    path = directory / manifest
    return {**index, "manifest_version": version(_private(path)),
            "pages_version": version(_private(path.with_suffix(".pages")))}


def read_frame(
    fd: int, position: dict, expected: list, debit: Callable[[int], bool],
) -> tuple[dict, dict] | None:
    if version(os.fstat(fd)) != expected:
        raise LifecycleError("generation pages replaced")
    start = position["offset"]
    if not debit(4):
        return None
    length = int.from_bytes(os.pread(fd, 4, start), "big")
    if not 0 < length <= MAX_FRAME:
        raise LifecycleError("invalid generation frame length")
    if not debit(length):
        return None
    frame = os.pread(fd, length, start + 4)
    if len(frame) != length or hashlib.sha256(frame).hexdigest() != position["digest"]:
        raise LifecycleError("generation page differs from publication")
    record = decode_evidence(frame)
    return record, {"offset": start + 4 + length, "digest": record["next"]}
