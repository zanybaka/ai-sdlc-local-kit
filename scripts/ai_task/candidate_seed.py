"""Legacy implementation. V2 does not admit --seed-from or the seed command.

A rework verdict leaves the rejected attempt's worktree disposable: the review
findings reach the next packet, but its unintegrated bytes do not. This module
turns the preservation record of a finished attempt into an explicit, verified
handoff:

- ``ai-task run <task> --seed-from <run> --seed-base <sha>`` seeds the retry
  worktree right after creation, before the backend launches.
- ``ai-task seed <source-run> --into <run> --base <sha>`` applies the same
  handoff to a managed run worktree that already exists, and a repeated call
  verifies the seeded state instead of writing twice.

The caller names both the rejected source attempt and the intended base. The
source must be terminal, unaccepted and unowned by a live worker; the
destination must literally be ``.ai-task/worktrees/<run>`` — an unresolved
managed path with no symlinked component, shared Git storage, a registered
non-main worktree root and the expected run branch — on the declared base with
a clean index and tree (porcelain plus hidden skip-worktree/assume-valid
flags). The candidate delta is measured from the lineage merge-base of the
recorded source base and the destination base, so committed, staged, unstaged
and untracked content all carry. Intent-to-add flags are semantic index state,
not working changes: a flag with observed raw bytes in the work tree plans a
separate write through the same guards, while a flag without bytes stays a
ghost flag on an absent file. Results the source checkout ignored cross only
when the declared ``keep_ignored`` selection covers them — the rest stay
inside the record, recoverable via worktree-restore and named in the receipt.
The unstaged change set is the semantic ``work_changed`` list the record
captured under the source's own Git filters and index flags — clean CRLF
checkouts never look changed — while the transferred bytes stay the raw
preserved ones.

Every overlap where main advanced under the candidate's paths is a refusal
that names the conflicting paths — nothing is overwritten. A whole-plan
preflight validates all write and deletion targets before the first mutation:
symlinked or non-directory ancestors, foreign bytes at targets, and prefix
conflicts refuse precisely; only then do index and file changes run through
the guarded restore primitives. When a fresh worktree base moved past the
recorded base the candidate is applied on top of it; the source itself is
snapshotted through ``preserve_run_worktree`` before apply so its evidence
stays recoverable.

Every successful apply leaves an immutable ``seed-handoff.json`` receipt in the
destination run directory carrying source/base/content provenance. A repeat
call re-derives the expected state from the record and either confirms a no-op
or refuses precisely. A seed is never applied automatically, never touches the
main index, and never follows a source whose task already landed an accepted
successor (the stale-seed guard).
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from ai_task._shared import now, pid_alive
from ai_task.local_storage import require_local_git, require_local_metadata
from ai_task.preservation import (
    _RESTORE_STREAM_BYTES,
    _git,
    _intent_to_add_paths,
    _restore_blobs,
    _restore_large_blob,
    _safe_relative,
    preserve_run_worktree,
)
from ai_task.retention import accepted_run
from ai_task.runs import (
    planned_branch,
    run_branch_name,
    run_sort_key,
    worktree_operation_timeout,
)
from ai_task.state import load_state, save_state
from ai_task.worktree_maintenance import _validated_record

SEED_RECEIPT = "seed-handoff.json"
_SEED_KIND = "candidate-seed"
_HEX = re.compile(r"[0-9a-f]{40,64}\Z")
_TERMINAL = {"done", "failed", "dry_run", "backend_unusable", "superseded"}
_CONFLICT_LIMIT = 20


def _refuse(message: str) -> None:
    raise ValueError(f"candidate seed refused: {message}")


def _listing(root: Path, tree: str, *, blobs_only: bool) -> dict[str, tuple[bytes, bytes, int]]:
    """Flatten a tree into ``{path: (mode, oid, size)}``.

    Record trees (index/work/results) contain only regular-file and symlink
    blobs; base and destination trees may also carry gitlinks, which compare
    like any other entry but can never be written by a seed.
    """

    entries: dict[str, tuple[bytes, bytes, int]] = {}
    data = _git(
        root, "--no-replace-objects", "ls-tree", "-r", "-l", "-z", tree,
        timeout=worktree_operation_timeout(),
    )
    for entry in data.split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        fields = meta.split()
        mode, kind, oid = fields[0], fields[1], fields[2]
        size = int(fields[3]) if len(fields) > 3 and fields[3] != b"-" else 0
        if blobs_only and (kind != b"blob" or mode not in (b"100644", b"100755", b"120000")):
            raise ValueError("preserved record carries an unsupported tree entry")
        entries[os.fsdecode(name)] = (mode, oid, size)
    return entries


def _record_versions(root: Path, run_id: str) -> list[str]:
    directory = root / ".ai-task" / "preserved" / run_id
    if directory.is_symlink() or not directory.is_dir():
        return []
    return sorted(
        path.stem
        for path in directory.iterdir()
        if path.suffix == ".json" and path.is_file() and not path.is_symlink()
    )


def _load_seed_record(
    root: Path, run_id: str, version: str | None,
) -> tuple[Path, dict[str, Any], str]:
    versions = _record_versions(root, run_id)
    if version is None:
        if not versions:
            raise LookupError("no preserved record")
        if len(versions) > 1:
            _refuse(
                f"source run {run_id} has {len(versions)} preserved records; "
                f"name one with --record ({', '.join(versions)})"
            )
        version = versions[0]
    if version not in versions:
        _refuse(
            f"preserved record {version!r} not found for source run {run_id}; "
            f"available: {', '.join(versions) or 'none'}"
        )
    relative = f".ai-task/preserved/{run_id}/{version}.json"
    record_path, record, _confirm = _validated_record(root, run_id, relative)
    return record_path, record, version


def _check_source(state: dict[str, Any], source_run_id: str, task_id: str) -> dict[str, Any]:
    run = state.get("runs", {}).get(source_run_id)
    if run is None:
        _refuse(f"unknown source run {source_run_id}; name a run of this repository")
    if str(run.get("task_id")) != task_id:
        _refuse(
            f"source run {source_run_id} belongs to task {run.get('task_id')}, "
            f"not {task_id}; seeds never cross tasks"
        )
    if run.get("status") not in _TERMINAL:
        _refuse(
            f"source run {source_run_id} is {run.get('status')}; finish its verdict "
            "and retirement before seeding from it"
        )
    if pid_alive(run.get("pid")):
        _refuse(f"source run {source_run_id} still has a live worker (pid {run.get('pid')})")
    successor = run.get("accepted_successor_run_id")
    if isinstance(successor, str) and successor:
        _refuse(
            f"source run {source_run_id} was superseded by accepted run {successor}; "
            "seeding would reintroduce integrated-and-rejected content"
        )
    accepted = [
        other
        for other in state.get("runs", {}).values()
        if other.get("task_id") == task_id and accepted_run(other)
    ]
    accepted.sort(key=run_sort_key)
    if accepted:
        _refuse(
            f"task {task_id} already landed accepted run {accepted[-1].get('id')}; "
            "the old seed is stale — restore its worktree manually if it is still needed"
        )
    return run


def preflight_candidate_seed(
    root: Path,
    *,
    source_run_id: str,
    destination_task_id: str,
    declared_base: str,
    record_version: str | None = None,
    state: dict[str, Any] | None = None,
) -> None:
    """Cheap source-side seed admission BEFORE a retry worktree exists.

    Runs exactly the seed checks that need no destination checkout: the base
    format, the source run's own admission, and the seed-record situation.
    A refusal here happens before ``prepare_run_worktree``, so a rejected
    retry leaves no owned-but-unregistered checkout behind. The full
    ``apply_candidate_seed`` keeps every check; this preflight only front-loads
    the state-side subset and raises the same ValueError messages. A source
    whose checkout is still present keeps its auto-preservation path: only a
    source with neither a record nor a checkout refuses here.
    """
    require_local_git(root)
    if not _HEX.fullmatch(declared_base):
        _refuse(f"declared base {declared_base!r} is not a full commit id")
    state = state if state is not None else load_state(root)
    source_run = _check_source(state, source_run_id, destination_task_id)
    try:
        _load_seed_record(root, source_run_id, record_version)
    except LookupError:
        relative = source_run.get("worktree_path")
        if (
            not isinstance(relative, str)
            or not relative
            or not (root / relative).is_dir()
        ):
            _refuse(
                f"source run {source_run_id} has no preserved record and no worktree "
                "left to snapshot; the candidate content is gone"
            )


def _preserve_source_if_needed(
    root: Path,
    state: dict[str, Any],
    source_run: dict[str, Any],
    keep_ignored: Iterable[str],
) -> bool:
    """Snapshot and retire a still-present source checkout; return True when done."""

    run_id = str(source_run["id"])
    if _record_versions(root, run_id):
        return False
    relative = source_run.get("worktree_path")
    if not isinstance(relative, str) or not relative or not (root / relative).is_dir():
        _refuse(
            f"source run {run_id} has no preserved record and no worktree left to "
            "snapshot; the candidate content is gone"
        )
    keep = list(dict.fromkeys([*keep_ignored, *source_run.get("keep_ignored", [])]))
    try:
        preserve_run_worktree(root, source_run, keep)
    except ValueError as exc:
        _refuse(f"source run {run_id} could not be preserved before seeding: {exc}")
    # The preserve pass retires the checkout and rewrites run ownership fields;
    # persist immediately so a later refusal never leaves state claiming a dead
    # checkout.
    save_state(root, state)
    return True


def _check_destination(
    root: Path,
    destination_worktree: Path,
    destination_run_id: str,
    destination_task_id: str,
    state: dict[str, Any],
) -> Path:
    """Prove the destination is the owned managed checkout before any write.

    Mirrors the ownership invariants of ``preservation._owned_checkout``:
    literal (unresolved) managed path, no symlinked managed component, shared
    Git storage, registered non-main worktree root and expected run branch.
    """

    managed = root / ".ai-task" / "worktrees" / destination_run_id
    for component in (root / ".ai-task", managed.parent, managed):
        if component.is_symlink():
            _refuse(
                f"managed destination component {component.relative_to(root)} is "
                "a symlink; a seed never writes through managed paths"
            )
    if os.path.realpath(destination_worktree) != os.path.realpath(managed):
        _refuse(
            f"destination {destination_worktree} is not the managed worktree "
            f".ai-task/worktrees/{destination_run_id}"
        )
    if not managed.is_dir():
        _refuse(f"destination worktree .ai-task/worktrees/{destination_run_id} is missing")

    destination_run = state.get("runs", {}).get(destination_run_id)
    if destination_run is not None:
        if pid_alive(destination_run.get("pid")):
            _refuse(f"destination run {destination_run_id} has a live worker")
        claimed = destination_run.get("worktree_path")
        if claimed != f".ai-task/worktrees/{destination_run_id}":
            _refuse(
                f"destination run {destination_run_id} does not own the managed "
                f"worktree (claims {claimed!r})"
            )

    require_local_git(root, checkout=managed)
    common = _git(
        managed, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).decode().strip()
    root_common = _git(
        root, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).decode().strip()
    if Path(common).resolve() != Path(root_common).resolve():
        _refuse("destination checkout belongs to a foreign Git repository")
    if _git(managed, "rev-parse", "--show-toplevel").decode().strip() != str(
        managed.resolve()
    ):
        _refuse("destination path is not the root of a registered checkout")
    registered = False
    for entry in _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0"):
        if entry.startswith(b"worktree " + os.fsencode(str(managed.resolve())) + b"\0"):
            registered = True
            if any(line.startswith(b"locked") for line in entry.split(b"\0")):
                _refuse("destination checkout is locked; unlock it explicitly")
            break
    if not registered:
        _refuse("destination checkout is not registered with this repository")

    expected_branch = (
        run_branch_name(destination_run)
        if destination_run is not None
        else planned_branch(destination_task_id, destination_run_id)
    )
    if expected_branch:
        try:
            actual = _git(managed, "symbolic-ref", "--short", "HEAD").decode().strip()
        except ValueError:
            _refuse("destination checkout has a detached HEAD, not a managed run branch")
        if actual != expected_branch:
            _refuse(
                f"destination checkout is on branch {actual}, not the managed "
                f"{expected_branch}"
            )
    return managed


def _porcelain_paths(worktree: Path) -> list[str]:
    data = _git(
        worktree, "status", "--porcelain", "-z",
        "--untracked-files=all", "--no-renames",
        timeout=worktree_operation_timeout(),
    )
    return [os.fsdecode(entry[3:]) for entry in data.split(b"\0") if entry]


def _flagged_index_paths(worktree: Path) -> list[str]:
    """Index entries hidden from porcelain status (skip-worktree, assume-valid)."""

    data = _git(
        worktree, "ls-files", "-v", "-z", timeout=worktree_operation_timeout()
    )
    return [
        os.fsdecode(entry[2:])
        for entry in data.split(b"\0")
        if entry and entry[0:1] != b"H"
    ]


def _covered(path: str, declared: list[str]) -> bool:
    """The project-owned keep_ignored selection: exact path or under a declared dir."""

    return any(path == key or path.startswith(key + "/") for key in declared)


def _plan(
    root: Path,
    record: dict[str, Any],
    destination_head: str,
    keep_ignored: Iterable[str],
) -> dict[str, Any]:
    # The handoff base is where the source lineage diverged from the retry's
    # base — never the source HEAD itself, which already contains candidate
    # commits. Without it, committed candidate content never reaches the plan.
    try:
        handoff = _git(
            root, "merge-base", record["base"], destination_head,
            timeout=worktree_operation_timeout(),
        ).decode().strip()
    except ValueError:
        _refuse(
            f"source base {record['base']} and destination base {destination_head} "
            "share no lineage; recreate the retry on a related base"
        )
    handoff_listing = _listing(root, handoff, blobs_only=False)
    index_listing = _listing(root, record["index_tree"], blobs_only=True)
    work_listing = _listing(root, record["work_tree"], blobs_only=True)
    results_listing = _listing(root, record["results_tree"], blobs_only=True)
    destination_listing = _listing(root, destination_head, blobs_only=False)
    ita = [str(name) for name in record.get("intent_to_add", [])]

    declared = sorted(
        {
            _safe_relative(item).as_posix().rstrip("/")
            for item in (*keep_ignored, *(record.get("keep_ignored") or []))
        }
    )
    # Preservation ownership is recoverability, not a transfer authorization:
    # untracked candidate files always carry, but results the source checkout
    # ignored cross only when the caller (policy keep_ignored) or the source
    # run declared them. The rest stays inside the immutable record,
    # recoverable via restore. ignored_results is the source-side
    # classification captured at preservation time; the destination's own
    # ignore rules are never consulted. A record written before that field
    # existed cannot prove which results were source-ignored, so a non-empty
    # results tree is an ambiguous handoff and refuses.
    if "ignored_results" in record:
        ignored = set(record["ignored_results"])
    elif results_listing:
        _refuse(
            f"preserved record of source run {record.get('run_id')} has results "
            "but no source ignored classification (it predates the "
            "ignored_results field); re-preserve the run or recover it with "
            "worktree-restore instead of seeding"
        )
    else:
        ignored = set()
    results = {
        path: entry
        for path, entry in results_listing.items()
        if path not in ignored or _covered(path, declared)
    }
    retained = sorted(set(results_listing) - set(results))

    # Index and working deltas both measure against the handoff base: staged
    # covers committed candidate content plus later staging; work covers the
    # final bytes on disk. The working change set is the source checkout's own
    # Git semantics recorded at preservation time (content/mode under the
    # source's attributes and index flags), not a raw tree diff: a preserved
    # work_tree keeps exact raw bytes, so a clean CRLF checkout would falsely
    # differ from its normalized index_tree. Transferred bytes still come from
    # the raw trees. A record predating the field cannot prove that
    # distinction; when its raw index and work trees already disagree the
    # handoff is ambiguous and refuses instead of guessing with filters.
    staged = {
        path
        for path in set(index_listing) | set(handoff_listing)
        if index_listing.get(path) != handoff_listing.get(path)
    }
    if "work_changed" in record:
        work_changed = set(record["work_changed"])
    elif work_listing != index_listing:
        _refuse(
            f"preserved record of source run {record.get('run_id')} cannot prove "
            "source working changes (it predates the work_changed field); "
            "re-preserve the run or recover it with worktree-restore instead "
            "of seeding"
        )
    else:
        work_changed = set()
    ita_paths = set(ita)
    # Intent-to-add flags stay out of the semantic index/work sets by design,
    # but their preserved working bytes are real candidate content: they plan
    # as separate write operations through the same guards. A flag without
    # observed bytes keeps its ghost semantics: flag restored, no file.
    ita_content = {path: work_listing[path] for path in ita_paths & set(work_listing)}

    file_targets: dict[str, tuple[bytes, bytes, int]] = {}
    for path in staged | work_changed:
        content = work_listing.get(path, results.get(path))
        if content is not None:
            file_targets[path] = content
    file_targets.update(ita_content)
    for path, entry in results.items():
        file_targets.setdefault(path, entry)
    absent = {
        path
        for path in staged | work_changed
        if path not in file_targets and path not in ita_paths
    }

    conflicts: list[str] = []
    for path in sorted(staged | work_changed):
        # The candidate's final content is its working or retained bytes when
        # present, else its staged entry (a staged-kept deletion); compare that
        # end state against what main moved the path to.
        final = file_targets.get(path, index_listing.get(path))
        if (
            destination_listing.get(path) != handoff_listing.get(path)
            and final != destination_listing.get(path)
        ):
            conflicts.append(path)
    for path in sorted(results):
        # A results path already covered by the index/work delta (for example
        # a `git rm --cached` file retained on disk) needs no second conflict.
        if (
            path not in staged
            and path not in work_changed
            and path in destination_listing
            and destination_listing[path] != results[path]
        ):
            conflicts.append(path)
    for path in ita:
        if path in destination_listing:
            # Git can only mark an untracked path intent-to-add: a tracked
            # destination entry can never carry the flag, so the apply would
            # write the rest of the plan and then fail verification. A
            # tracked path refuses regardless of byte equality.
            conflicts.append(path)
        elif path in file_targets and (
            destination_listing.get(path) != handoff_listing.get(path)
            and file_targets[path] != destination_listing.get(path)
        ):
            # A present ITA file is a planned write like a staged change:
            # refuse only where main moved the path to different content.
            conflicts.append(path)

    index_entries = dict(destination_listing)
    for path in staged:
        if path in index_listing:
            index_entries[path] = index_listing[path]
        else:
            index_entries.pop(path, None)
    return {
        "handoff": handoff,
        "handoff_listing": handoff_listing,
        "destination_listing": destination_listing,
        "index_entries": index_entries,
        "staged": staged,
        "work_changed": work_changed,
        "file_targets": file_targets,
        "results_count": len(results),
        "retained": retained,
        "absent": absent,
        "ita": ita,
        "conflicts": sorted(set(conflicts)),
        "expected_status_paths": staged | work_changed | set(results) | ita_paths,
    }


def _index_info_lines(
    plan: dict[str, Any],
    destination_listing: dict[str, tuple[bytes, bytes, int]],
    oid_length: int,
) -> bytes:
    lines: list[bytes] = []
    staged: set[str] = plan["staged"]
    index_entries: dict[str, tuple[bytes, bytes, int]] = plan["index_entries"]
    removals = sorted(path for path in staged if path not in index_entries)
    additions = sorted(path for path in staged if path in index_entries)
    for path in additions:
        mode, oid, _ = index_entries[path]
        lines.append(mode + b" " + oid + b"\t" + os.fsencode(path))
    for path in removals:
        if path in destination_listing:
            lines.append(b"0 " + b"0" * oid_length + b"\t" + os.fsencode(path))
    return b"".join(line + b"\0" for line in lines)


def _expected_index_tree(
    root: Path, destination_head: str, index_info: bytes,
) -> str:
    with tempfile.TemporaryDirectory(prefix="ai-task-seed-") as temp:
        index_file = os.path.join(temp, "index")
        _git(root, "read-tree", destination_head, index=index_file)
        if index_info:
            _git(root, "update-index", "-z", "--index-info", data=index_info, index=index_file)
        return _git(root, "write-tree", index=index_file).decode().strip()


def _identical_target(
    root: Path, worktree: Path, path: str, target: Path,
    entry: tuple[bytes, bytes, int] | None,
) -> bool:
    """True when existing bytes already equal the planned candidate content."""

    if entry is None:
        return False
    mode, oid, _size = entry
    if mode == b"120000":
        content = _git(
            root, "--no-replace-objects", "cat-file", "blob", oid.decode(),
            timeout=worktree_operation_timeout(),
        )
        return target.is_symlink() and os.fsencode(os.readlink(target)) == content
    if target.is_symlink() or not target.is_file():
        return False
    if bool(target.stat().st_mode & 0o111) != (mode == b"100755"):
        return False
    digest = _git(
        worktree, "hash-object", "--no-filters", "--", path,
        timeout=worktree_operation_timeout(),
    ).strip()
    return digest == oid


def _check_dir_descendants(worktree: Path, target: Path, path: str, absent: set[str]) -> None:
    """Every byte under a directory the plan replaces must be a planned deletion."""

    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        for name in [*filenames, *(d for d in dirnames if (Path(dirpath) / d).is_symlink())]:
            child = (Path(dirpath) / name).relative_to(worktree).as_posix()
            if child not in absent:
                _refuse(
                    f"candidate path {path} holds foreign content at {child}; "
                    "a seed never removes undeclared bytes"
                )


def _preflight(root: Path, worktree: Path, plan: dict[str, Any]) -> None:
    """Validate every write and deletion target before the first mutation.

    Whole-plan boundary: symlinked or non-directory ancestors must be planned
    removals themselves, foreign bytes at any target refuse the seed, and a
    directory may only be replaced when all its content is a planned deletion.
    """

    absent: set[str] = plan["absent"]
    file_targets: dict[str, tuple[bytes, bytes, int]] = plan["file_targets"]
    ita = set(plan["ita"])
    destination_listing = plan["destination_listing"]
    for path in sorted(absent | set(file_targets) | ita):
        try:
            rel = _safe_relative(path)
        except ValueError as exc:
            _refuse(f"preserved candidate carries an unsafe path: {exc}")
        target = worktree / rel
        ancestor = worktree
        for part in rel.parts[:-1]:
            ancestor = ancestor / part
            name = ancestor.relative_to(worktree).as_posix()
            try:
                info = ancestor.lstat()
            except FileNotFoundError:
                break  # missing ancestors are created by the restore
            if stat.S_ISLNK(info.st_mode):
                if name in absent:
                    continue  # candidate replaces the symlink with a directory
                _refuse(
                    f"candidate path {path} crosses symlinked {name}; "
                    "a seed never writes through managed or foreign links"
                )
            if not stat.S_ISDIR(info.st_mode):
                if name in absent:
                    continue  # file→directory transition removes the blocker
                _refuse(
                    f"candidate path {path} conflicts with {name}, which is not a directory"
                )
        if not os.path.lexists(target):
            continue
        if path in ita and path not in file_targets:
            # A ghost flag carries no working bytes: anything at its path,
            # even an empty directory, is foreign content.
            _refuse(f"candidate ghost path {path} carries foreign content")
        if target.is_dir() and not target.is_symlink():
            _check_dir_descendants(worktree, target, path, absent)
            continue
        if path in absent:
            if path not in destination_listing:
                _refuse(
                    f"undeclared content at {path}; a seed never deletes foreign bytes"
                )
            continue
        if path not in destination_listing and not _identical_target(
            root, worktree, path, target, file_targets.get(path)
        ):
            _refuse(
                f"undeclared content at {path}; a seed never overwrites foreign bytes"
            )


def _remove_empty_tree(path: Path) -> None:
    """Remove a directory and its empty descendants, deepest first."""

    for dirpath, _dirnames, _filenames in os.walk(path, topdown=False):
        os.rmdir(dirpath)


def _apply_files(
    root: Path,
    worktree: Path,
    file_targets: dict[str, tuple[bytes, bytes, int]],
    absent: set[str],
) -> None:
    planned = sorted(absent | set(file_targets))
    for path in planned:
        target = worktree / _safe_relative(path)
        if os.path.lexists(target) and (target.is_symlink() or target.is_file()):
            target.unlink()
    for path in sorted(planned, key=lambda item: item.count("/"), reverse=True):
        target = worktree / _safe_relative(path)
        if target.is_dir() and not target.is_symlink():
            _remove_empty_tree(target)

    objects: dict[bytes, tuple[int, list[tuple[bytes, Path]]]] = {}
    for path, (mode, oid, size) in file_targets.items():
        objects.setdefault(oid, (size, []))[1].append((mode, _safe_relative(path)))
    batch: dict[bytes, tuple[int, list[tuple[bytes, Path]]]] = {}
    byte_count = 0
    for oid, (size, paths) in objects.items():
        if size > _RESTORE_STREAM_BYTES:
            _restore_large_blob(root, worktree, oid, size, paths)
            continue
        if batch and (byte_count + size > 16 * 1024 * 1024 or len(batch) >= 512):
            _restore_blobs(root, worktree, batch)
            batch.clear()
            byte_count = 0
        batch[oid] = (size, paths)
        byte_count += size
    if batch:
        _restore_blobs(root, worktree, batch)


def _verify_state(
    root: Path,
    worktree: Path,
    plan: dict[str, Any],
    expected_tree: str,
) -> None:
    actual_tree = _git(
        worktree, "write-tree", timeout=worktree_operation_timeout()
    ).decode().strip()
    if actual_tree != expected_tree:
        raise ValueError("staged index does not match the seeded candidate")
    actual_ita = sorted(_intent_to_add_paths(worktree))
    if actual_ita != sorted(plan["ita"]):
        raise ValueError("intent-to-add flags do not match the seeded candidate")
    for path, (mode, oid, _size) in sorted(plan["file_targets"].items()):
        target = worktree / _safe_relative(path)
        if not os.path.lexists(target):
            raise ValueError(f"seeded file {path} is missing")
        if mode == b"120000":
            if not target.is_symlink():
                raise ValueError(f"seeded path {path} is not a symlink")
            content = _git(
                root, "--no-replace-objects", "cat-file", "blob", oid.decode(),
                timeout=worktree_operation_timeout(),
            )
            if os.fsencode(os.readlink(target)) != content:
                raise ValueError(f"seeded symlink {path} points elsewhere")
            continue
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"seeded path {path} has an unexpected kind")
        if bool(target.stat().st_mode & 0o111) != (mode == b"100755"):
            raise ValueError(f"seeded file {path} has an unexpected mode")
        digest = _git(
            worktree, "hash-object", "--no-filters", "--", path,
            timeout=worktree_operation_timeout(),
        ).strip()
        if digest != oid:
            raise ValueError(f"seeded file {path} has different content")
    for path in sorted(plan["absent"]):
        target = worktree / _safe_relative(path)
        # A directory may legitimately remain where the candidate removed a
        # file: it now only carries other planned candidate paths.
        if os.path.lexists(target) and (target.is_symlink() or target.is_file()):
            raise ValueError(f"seeded deletion {path} still exists")
    for path in sorted(set(plan["ita"]) - set(plan["file_targets"])):
        # A ghost flag carries no working bytes, so its path must stay
        # absent: a file, symlink or directory there is foreign content the
        # seed never planted.
        if os.path.lexists(worktree / _safe_relative(path)):
            raise ValueError(f"seeded ghost path {path} carries content")
    expected_paths = set(plan["expected_status_paths"])
    foreign = [p for p in _porcelain_paths(worktree) if p not in expected_paths]
    if foreign:
        shown = ", ".join(sorted(foreign)[:_CONFLICT_LIMIT])
        raise ValueError(f"destination carries unrelated changes: {shown}")
    hidden = [
        p for p in _flagged_index_paths(worktree) if p not in expected_paths
    ]
    if hidden:
        shown = ", ".join(sorted(hidden)[:_CONFLICT_LIMIT])
        raise ValueError(
            "destination hides flagged index entries "
            f"(skip-worktree/assume-unchanged): {shown}"
        )


def _write_receipt(destination_run_dir: Path, receipt: dict[str, Any]) -> bool:
    """Exclusive-create the immutable receipt; False when it already exists."""

    require_local_metadata(destination_run_dir)
    path = destination_run_dir / SEED_RECEIPT
    if path.is_symlink():
        _refuse("seed receipt path is a symlink")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o444)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(receipt, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    return True


def _read_receipt(destination_run_dir: Path) -> dict[str, Any] | None:
    path = destination_run_dir / SEED_RECEIPT
    if path.is_symlink():
        _refuse("seed receipt path is a symlink")
    if not path.is_file():
        return None
    require_local_metadata(path)
    if path.stat().st_size > 256 * 1024:
        _refuse("oversized seed receipt")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if receipt.get("kind") != _SEED_KIND or receipt.get("version") != 1:
        _refuse(f"{path} is not a {SEED_RECEIPT} receipt")
    return receipt


def _seed_packet_note(source_run_id: str, result: dict[str, Any]) -> str:
    note = (
        "\n## Candidate seed\n"
        f"This worktree was seeded with the preserved candidate of rejected attempt "
        f"{source_run_id} (record {result['record_version']}, source base "
        f"{result['source_base']}) onto base {result['destination_base']}. Its staged, "
        "unstaged, intent-to-add and untracked files carry that content; repair it "
        "instead of restarting from the base."
    )
    retained = result.get("paths", {}).get("retained") or []
    if retained:
        note += (
            f"\n{len(retained)} undeclared ignored file(s) stayed inside the "
            "preservation record — recover them via worktree-restore if needed, "
            "they were not copied here."
        )
    return note


def apply_candidate_seed(
    root: Path,
    *,
    source_run_id: str,
    destination_run_id: str,
    declared_base: str,
    destination_task_id: str,
    destination_worktree: Path,
    destination_run_dir: Path,
    record_version: str | None = None,
    keep_ignored: Iterable[str] = (),
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Apply a rejected run's preserved candidate into a fresh run worktree.

    Raises ``ValueError`` for every refusal; the caller surfaces it unchanged.
    Mutates ``state`` when the source attempt is auto-preserved (the caller
    persists or the preserve path already saved). Returns a small dict with the
    receipt path, applied provenance and path counts.
    """

    require_local_git(root)
    if not _HEX.fullmatch(declared_base):
        _refuse(f"declared base {declared_base!r} is not a full commit id")
    state = state if state is not None else load_state(root)
    managed = _check_destination(
        root, destination_worktree, destination_run_id, destination_task_id, state
    )
    destination_head = _git(
        managed, "rev-parse", "HEAD", timeout=worktree_operation_timeout()
    ).decode().strip()
    if destination_head != declared_base:
        _refuse(
            f"destination base is {destination_head}, not the declared {declared_base}; "
            "recreate the retry at the intended base or pass the current base"
        )

    existing = _read_receipt(destination_run_dir)
    source_run = _check_source(state, source_run_id, destination_task_id)
    if existing is None:
        # A clean destination check precedes the source retirement: nothing
        # irreversible happens while an ordinary refusal is still possible.
        dirty = _porcelain_paths(managed)
        flagged = _flagged_index_paths(managed)
        if dirty or flagged:
            shown = ", ".join(
                sorted(set(dirty) | set(flagged))[:_CONFLICT_LIMIT]
            )
            detail = (
                f"hidden index flags on {', '.join(sorted(flagged)[:_CONFLICT_LIMIT])}"
                if flagged and not dirty
                else shown
            )
            _refuse(
                f"destination worktree is not clean ({detail}); "
                "clean it or recreate the retry"
            )
        # Preserve the source checkout before it retires; when a record already
        # exists this is a no-op, when nothing exists it refuses.
        _preserve_source_if_needed(root, state, source_run, keep_ignored)
    try:
        record_path, record, version = _load_seed_record(root, source_run_id, record_version)
    except LookupError:
        if existing is not None:
            _refuse(
                f"source record for {source_run_id} was already retired; verify the "
                "destination manually or recreate the retry"
            )
        _refuse(f"source run {source_run_id} produced no preserved record")
    if existing is not None:
        return _repeat_apply(
            root,
            receipt=existing,
            record=record,
            record_version=version,
            source_run_id=source_run_id,
            destination_run_id=destination_run_id,
            destination_worktree=managed,
            destination_run_dir=destination_run_dir,
            declared_base=declared_base,
            destination_head=destination_head,
            keep_ignored=keep_ignored,
        )

    plan = _plan(root, record, destination_head, keep_ignored)
    if plan["conflicts"]:
        shown = ", ".join(plan["conflicts"][:_CONFLICT_LIMIT])
        _refuse(
            f"destination base {destination_head} already changed candidate paths: {shown}. "
            f"Resolve the overlap or recreate the retry at the recorded base {record['base']}"
        )
    _preflight(root, managed, plan)

    index_info = _index_info_lines(
        plan, plan["destination_listing"], len(destination_head)
    )
    expected_tree = _expected_index_tree(root, destination_head, index_info)

    try:
        _git(managed, "read-tree", destination_head)
        if index_info:
            _git(
                managed, "update-index", "-z", "--index-info",
                data=index_info,
            )
        _apply_files(root, managed, plan["file_targets"], plan["absent"])
        for path in plan["ita"]:
            target = managed / _safe_relative(path)
            placeholder = not target.exists() and not target.is_symlink()
            if placeholder:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            try:
                _git(managed, "--literal-pathspecs", "add", "-N", "-f", "--", path)
            finally:
                if placeholder and target.exists():
                    target.unlink()
        _verify_state(root, managed, plan, expected_tree)
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        _refuse(
            f"apply did not complete: {exc}; the destination may be partially "
            "seeded — clean it or recreate the retry"
        )

    receipt = {
        "version": 1,
        "kind": _SEED_KIND,
        "applied_at": now(),
        "source_run_id": source_run_id,
        "source_branch": record.get("branch"),
        "source_record": str(record_path.relative_to(root)),
        "record_version": version,
        "source_base": record["base"],
        "handoff_base": plan["handoff"],
        "source_index_tree": record["index_tree"],
        "source_work_tree": record["work_tree"],
        "source_results_tree": record["results_tree"],
        "destination_run_id": destination_run_id,
        "destination_base": destination_head,
        "declared_base": declared_base,
        "paths": {
            "staged": len(plan["staged"]),
            "work": len(plan["work_changed"]),
            "files": len(plan["file_targets"]),
            "results": plan["results_count"],
            "intent_to_add": len(plan["ita"]),
            "retained": plan["retained"],
        },
    }
    if not _write_receipt(destination_run_dir, receipt):
        raced = _read_receipt(destination_run_dir)
        if raced is None:
            _refuse("seed receipt vanished during apply")
        return _repeat_apply(
            root,
            receipt=raced,
            record=record,
            record_version=version,
            source_run_id=source_run_id,
            destination_run_id=destination_run_id,
            destination_worktree=managed,
            destination_run_dir=destination_run_dir,
            declared_base=declared_base,
            destination_head=destination_head,
            keep_ignored=keep_ignored,
        )
    return {
        "status": "applied",
        "receipt": str((destination_run_dir / SEED_RECEIPT).relative_to(root)),
        "record_version": version,
        "source_record": receipt["source_record"],
        "source_base": record["base"],
        "handoff_base": plan["handoff"],
        "destination_base": destination_head,
        "paths": receipt["paths"],
    }


def _repeat_apply(
    root: Path,
    *,
    receipt: dict[str, Any],
    record: dict[str, Any],
    record_version: str,
    source_run_id: str,
    destination_run_id: str,
    destination_worktree: Path,
    destination_run_dir: Path,
    declared_base: str,
    destination_head: str,
    keep_ignored: Iterable[str],
) -> dict[str, Any]:
    """Verify an already-seeded destination against the same handoff."""

    for key, expected in (
        ("source_run_id", source_run_id),
        ("destination_run_id", destination_run_id),
        ("declared_base", declared_base),
        ("record_version", record_version),
    ):
        if receipt.get(key) != expected:
            _refuse(
                f"destination already carries a seed receipt with {key}="
                f"{receipt.get(key)!r}, not {expected!r}"
            )
    if destination_head != receipt.get("destination_base"):
        _refuse(
            f"destination base moved since the seed handoff "
            f"({receipt.get('destination_base')} → {destination_head})"
        )
    plan = _plan(root, record, destination_head, keep_ignored)
    if plan["conflicts"]:
        _refuse("the previously applied seed now conflicts with the destination")
    index_info = _index_info_lines(
        plan, plan["destination_listing"], len(destination_head)
    )
    expected_tree = _expected_index_tree(root, destination_head, index_info)
    try:
        _verify_state(root, destination_worktree, plan, expected_tree)
    except ValueError as exc:
        _refuse(
            f"destination changed after the seed handoff ({exc}); inspect "
            f"{destination_run_dir / SEED_RECEIPT} or recreate the retry"
        )
    return {
        "status": "noop",
        "receipt": str((destination_run_dir / SEED_RECEIPT).relative_to(root)),
        "record_version": record_version,
        "source_record": receipt.get("source_record"),
        "source_base": record["base"],
        "destination_base": destination_head,
        "paths": receipt.get("paths", {}),
    }
