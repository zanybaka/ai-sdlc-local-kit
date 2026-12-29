"""Read-only index-snapshot preflight for caller-declared paths.

An opted-in project runner that builds its evidence snapshot from the Git
index (for example ``git write-tree``) gets an incomplete tree when a
required path is untracked or only intent-to-add: ``write-tree`` silently
omits intent-to-add entries and anything not staged. This diagnostic
explains that mismatch BEFORE an expensive check runs. It never stages,
resets or otherwise changes the caller's index:

- every Git read runs under ``GIT_OPTIONAL_LOCKS=0``, so Git cannot take the
  optional index lock for a stat-refresh write either;
- working bytes are hashed with ``git hash-object`` without ``-w``, which
  computes the object id without storing it;
- working bytes are never substituted for the staged candidate a declared
  path needs - partial staging is reported as index state, not repaired.
"""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

# Read-only env: GIT_OPTIONAL_LOCKS=0 makes git skip every optional lock
# (index stat refresh included); GIT_NO_LAZY_FETCH/GIT_NO_REPLACE_OBJECTS
# match preservation._git so a lazy fetch or a replace ref can never change
# what this check observes; GIT_LITERAL_PATHSPECS keeps declared paths exact,
# so a file literally named ``*.txt`` or ``:(literal)a.txt`` is not reparsed
# as pathspec magic.
_GIT_ENV = {
    "GIT_LITERAL_PATHSPECS": "1",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
}

# Index modes that carry file bytes an index-tree snapshot can embed
# (regular, executable, symlink). 160000 is a gitlink commit pointer and
# 040000 entries are sparse-checkout directory markers - neither is file
# content.
_FILE_MODES = {"100644", "100755", "120000"}
_GITLINK_MODE = "160000"
_TREE_MODES = {"040000", "40000"}


def _git(cwd: Path, *args: str, data: bytes | None = None, timeout: float = 30) -> bytes:
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        input=data,
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if completed.returncode:
        raise ValueError(
            (completed.stderr or completed.stdout).decode(errors="replace").strip()
            or "Git index-preflight command failed"
        )
    return completed.stdout


def _paths(data: bytes) -> list[str]:
    return [os.fsdecode(item) for item in data.split(b"\0") if item]


def _safe_relative(value: str) -> Path:
    path = Path(value)
    if (
        not value
        or path.is_absolute()
        or ".." in path.parts
        or ".git" in path.parts
        or path.as_posix() != value
    ):
        raise ValueError(f"unsafe declared path: {value!r}")
    return path


def _index_entries(cwd: Path, rel: str) -> list[tuple[str, str, int]]:
    """Stage entries for exactly ``rel`` (mode, oid, stage), read-only.

    ``rel + "/"`` is kept as well: a sparse-checkout directory marker is
    stored under that name and is a non-file index state for ``rel``.
    """
    out = _git(cwd, "ls-files", "-s", "-z", "--", rel)
    entries: list[tuple[str, str, int]] = []
    for raw in out.split(b"\0"):
        if not raw:
            continue
        meta, name = raw.split(b"\t", 1)
        if os.fsdecode(name) not in {rel, rel + "/"}:
            continue
        mode, oid, stage = meta.split()
        entries.append((mode.decode(), oid.decode(), int(stage)))
    return entries


def _head_entry(cwd: Path, rel: str, has_head: bool) -> tuple[str, str] | None:
    """(mode, oid) of ``rel`` in HEAD, None when absent or in a tree slot."""
    if not has_head:
        return None
    out = _git(cwd, "ls-tree", "-z", "HEAD", "--", rel)
    for raw in out.split(b"\0"):
        if not raw:
            continue
        meta, name = raw.split(b"\t", 1)
        if os.fsdecode(name) != rel:
            continue
        mode, kind, oid = meta.split()
        return (mode.decode(), oid.decode() if kind == b"blob" else "")
    return None


def _worktree(cwd: Path, rel: str) -> dict[str, Any]:
    """Kind and content id of the working path; hashing never stores objects."""
    path = cwd / rel
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return {"kind": "missing", "oid": None}
    if stat.S_ISLNK(mode):
        oid = _git(
            cwd, "hash-object", "-t", "blob", "--stdin",
            data=os.fsencode(os.readlink(path)),
        ).decode().strip()
        return {"kind": "symlink", "oid": oid}
    if stat.S_ISREG(mode):
        # No -w: the object id is computed, never written to the object store.
        oid = _git(cwd, "hash-object", "-t", "blob", "--no-filters", "--", rel).decode().strip()
        return {"kind": "file", "oid": oid}
    if stat.S_ISDIR(mode):
        return {"kind": "directory", "oid": None}
    return {"kind": "special", "oid": None}


def _intent_to_add_paths(cwd: Path) -> set[str]:
    """Stage-zero paths Git still treats as intent-to-add (no real blob).

    Same diff pair ``preservation._intent_to_add_paths`` uses: an
    intent-to-add entry is visible in ``git diff --cached`` only under
    ``--ita-visible-in-index``. Kept as a local copy so the preflight env
    (``GIT_OPTIONAL_LOCKS=0``) applies - the preservation ``_git`` must allow
    writes for its own job. ``--no-renames`` keeps this a pure name
    enumeration: rename scoring would read blob contents and could fatal on
    a missing staged object before the missing-object verdict runs.
    """
    visible = set(
        _paths(_git(
            cwd, "diff", "--cached", "--name-only", "--no-renames", "-z",
            "--ita-visible-in-index",
        ))
    )
    invisible = set(
        _paths(_git(
            cwd, "diff", "--cached", "--name-only", "--no-renames", "-z",
            "--ita-invisible-in-index",
        ))
    )
    return visible - invisible


def _object_kind(cwd: Path, oid: str) -> str | None:
    """Object type for ``oid`` in the local store, None when absent.

    ``git cat-file -t`` is a pure read under ``GIT_NO_LAZY_FETCH=1``: a
    missing object is reported, never fetched, never written.
    """
    completed = subprocess.run(
        ["git", "cat-file", "-t", oid],
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        capture_output=True,
        check=False,
        timeout=30,
    )
    if completed.returncode:
        return None
    return completed.stdout.decode().strip()


def _ignored(cwd: Path, rel: str) -> bool:
    # check-ignore cannot parse literal pathspec magic and re-parses magic
    # prefixes even via --stdin; status porcelain under the preflight env
    # reports the ignore state of the exact literal path as ``!!``.
    out = subprocess.run(
        ["git", "status", "--porcelain", "-z", "--ignored=matching", "--", rel],
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        capture_output=True,
        check=False,
        timeout=30,
    ).stdout
    return any(entry.startswith(b"!! ") for entry in out.split(b"\0"))


def _needs_literal_pathspec(rel: str) -> bool:
    """True when ``rel`` collides with Git pathspec magic or glob chars."""
    return rel.startswith(":") or any(ch in rel for ch in "*?[\\")


def _stage_remedy(rel: str, ignored: bool = False) -> str:
    """Owner-side staging remedy: one shell-quoted literal path argument."""
    quoted = shlex.quote(rel)
    force = "-f " if ignored else ""
    if _needs_literal_pathspec(rel):
        return f"git --literal-pathspecs add {force}-- {quoted}"
    return f"git add {force}-- {quoted}"


def _checkout_remedy(rel: str) -> str:
    quoted = shlex.quote(rel)
    if _needs_literal_pathspec(rel):
        return f"git --literal-pathspecs checkout HEAD -- {quoted}"
    return f"git checkout HEAD -- {quoted}"


def _verdict(
    cwd: Path,
    rel: str,
    entries: list[tuple[str, str, int]],
    head: tuple[str, str] | None,
    worktree: dict[str, Any],
    ita: set[str],
    ignored: bool,
) -> dict[str, Any]:
    """Decide what an index-tree snapshot carries for one declared path."""
    record: dict[str, Any] = {
        "path": rel,
        "head": {"mode": head[0], "oid": head[1]} if head else None,
        "worktree": worktree,
    }
    stages = sorted({stage for _, _, stage in entries})
    stage0 = next(((m, o) for m, o, s in entries if s == 0), None)
    if any(stage != 0 for stage in stages):
        record["index"] = {"state": "unmerged", "stages": stages}
        record["snapshot"] = {"included": False, "oid": None}
        record["satisfied"] = False
        record["note"] = (
            f"unresolved merge stages {stages}; git write-tree fails for the "
            "whole index until the conflict is resolved"
        )
        record["remedy"] = "resolve the merge conflict, then re-run this preflight"
        return record
    if stage0 and rel in ita:
        record["index"] = {"state": "intent_to_add", "oid": stage0[1]}
        record["snapshot"] = {"included": False, "oid": None}
        record["satisfied"] = False
        record["note"] = (
            "intent-to-add entry carries no content; an index snapshot omits it"
        )
        record["remedy"] = _stage_remedy(rel)
        return record
    if stage0:
        mode, oid = stage0
        if mode == _GITLINK_MODE:
            record["index"] = {"state": "gitlink", "mode": mode, "oid": oid}
            record["snapshot"] = {"included": False, "oid": None}
            record["satisfied"] = False
            record["note"] = (
                "index entry is a gitlink (submodule commit pointer); an "
                "index snapshot embeds the pointer, not file content"
            )
            record["remedy"] = (
                "declare the concrete file paths inside the submodule, "
                "or drop the declaration"
            )
            return record
        if mode in _TREE_MODES:
            record["index"] = {"state": "sparse_directory", "mode": mode, "oid": oid}
            record["snapshot"] = {"included": False, "oid": None}
            record["satisfied"] = False
            record["note"] = (
                "index entry is a sparse-checkout directory marker, not a "
                "file blob; an index snapshot embeds a tree, not file content"
            )
            record["remedy"] = "declare file paths only"
            return record
        if mode not in _FILE_MODES:
            record["index"] = {"state": "unsupported_mode", "mode": mode, "oid": oid}
            record["snapshot"] = {"included": False, "oid": None}
            record["satisfied"] = False
            record["note"] = (
                f"index mode {mode} is not a regular file, executable or "
                "symlink entry; no file-content check is defined for it"
            )
            record["remedy"] = "declare file paths only"
            return record
        kind = _object_kind(cwd, oid)
        if kind != "blob":
            state = "missing_object" if kind is None else "wrong_object_type"
            record["index"] = {"state": state, "mode": mode, "oid": oid}
            record["snapshot"] = {"included": False, "oid": None}
            record["satisfied"] = False
            if kind is None:
                record["note"] = (
                    f"index references blob {oid[:12]} which is absent from "
                    "the local object store; git write-tree aborts and this "
                    "check does not fetch"
                )
                record["remedy"] = (
                    f"restore the blob ({_stage_remedy(rel)} or fetch it), "
                    "then re-run this preflight"
                )
            else:
                record["note"] = (
                    f"index references {oid[:12]} which is a {kind}, not a "
                    "blob; an index snapshot cannot carry it as file content"
                )
                record["remedy"] = "repair the index entry or drop the declaration"
            return record
        record["index"] = {"state": "staged", "mode": mode, "oid": oid}
        record["snapshot"] = {"included": True, "oid": oid}
        record["satisfied"] = True
        if worktree["kind"] == "missing":
            record["note"] = (
                "snapshot carries staged content; the file is deleted in the worktree"
            )
        elif worktree["oid"] is not None and worktree["oid"] != oid:
            record["note"] = (
                f"partially staged: the snapshot carries staged blob {oid[:12]}, "
                f"not working bytes {worktree['oid'][:12]}"
            )
        elif head and head[1] == oid:
            record["note"] = "staged content matches HEAD"
        else:
            record["note"] = "snapshot carries staged content matching the worktree"
        return record
    record["index"] = {"state": "absent"}
    record["snapshot"] = {"included": False, "oid": None}
    if worktree["kind"] in {"file", "symlink"}:
        record["satisfied"] = False
        record["note"] = (
            "untracked"
            + (" (ignored)" if ignored else "")
            + " content exists only in the worktree; an index snapshot omits it"
        )
        record["remedy"] = _stage_remedy(rel, ignored)
    elif worktree["kind"] == "missing":
        record["satisfied"] = False
        if head:
            if head[0] == "040000":
                record["note"] = "declared path is a directory in HEAD, not a file"
                record["remedy"] = "declare file paths only"
            else:
                record["note"] = (
                    "removed in index and missing in the worktree; an index snapshot omits it"
                )
                record["remedy"] = (
                    f"restore it ({_checkout_remedy(rel)}) or drop the declaration"
                )
        else:
            record["note"] = "missing: not in HEAD, index or worktree"
            record["remedy"] = "create it and stage it, or fix the declared path"
    else:
        record["satisfied"] = False
        record["note"] = f"declared path is a {worktree['kind']}, not a file"
        record["remedy"] = "declare file paths only"
    return record


def index_preflight(repo: Path, paths: Iterable[str]) -> dict[str, Any]:
    """Inspect declared required paths against HEAD/index/worktree state.

    Returns a report dict. ``status`` is ``"ok"`` when every declared path
    will be present with real content in an index-tree snapshot, else
    ``"unsatisfied"``. Pure read: no index write, no object write.
    """
    toplevel = _git(repo, "rev-parse", "--show-toplevel").decode().strip()
    cwd = Path(toplevel).resolve()
    declared = sorted({_safe_relative(str(item)).as_posix() for item in paths})
    if not declared:
        raise ValueError("index-preflight needs at least one declared path")
    completed = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD"],
        cwd=cwd,
        env={**os.environ, **_GIT_ENV},
        capture_output=True,
        check=False,
        timeout=30,
    )
    head_sha = completed.stdout.decode().strip() if completed.returncode == 0 else None
    ita = _intent_to_add_paths(cwd)
    records = [
        _verdict(
            cwd,
            rel,
            _index_entries(cwd, rel),
            _head_entry(cwd, rel, head_sha is not None),
            _worktree(cwd, rel),
            ita,
            _ignored(cwd, rel),
        )
        for rel in declared
    ]
    unsatisfied = [record["path"] for record in records if not record["satisfied"]]
    return {
        "repo": str(cwd),
        "head": head_sha,
        "status": "unsatisfied" if unsatisfied else "ok",
        "declared": len(records),
        "unsatisfied": unsatisfied,
        "paths": records,
    }
