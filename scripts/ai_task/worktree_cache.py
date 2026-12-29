"""Reclaim checkout-local pnpm generations published by configured preparation."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from ai_task import state as state_io
from ai_task._shared import die, now, pid_alive
from ai_task.artifacts import _safe_path, artifact_prune_keep_reason
from ai_task.local_storage import (
    _DATALESS,
    linked_worktree_registration,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.project_mode import require_legacy
from ai_task.runs import RUN_BRANCH_NAMESPACE
from ai_task.state_files import require_safe_state_ownership
from ai_task.verify import verify_profiles
from ai_task.worktree_lock import worktree_maintenance_lock
from ai_task.worktree_maintenance import (
    _failed_native_removal,
    _keep_paths,
    _receipt_guard,
    load_worktree_progress,
)

_REGISTRY = ".ai-task/cleanup/worktree-caches.json"
_REGISTRY_LIMIT = 4 * 1024 * 1024
_QUARANTINE = ".ai-task/cleanup/worktree-cache-quarantine"
_OUTPUT = "node_modules"
_PRODUCER = "pnpm-frozen-install-v1"
_REBUILDS = {
    "corepack pnpm install --frozen-lockfile --prefer-offline",
    "corepack pnpm install --frozen-lockfile --offline",
    "corepack pnpm install --frozen-lockfile",
}
_TERMINAL = {"done", "failed", "dry_run", "backend_unusable", "superseded"}
_REFUSALS = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, state_io.StateLockTimeoutError)


def cache_recipe(policy: dict[str, Any]) -> dict[str, str] | None:
    cleanup = policy.get("cleanup", {})
    profile = cleanup.get("worktree_cache_prepare_profile", "")
    if profile == "":
        return None
    if not isinstance(profile, str):
        raise TypeError("cleanup.worktree_cache_prepare_profile must name a Verify profile")
    definition = verify_profiles(policy).get(profile)
    preparation = definition.get("prepare_commands") if isinstance(definition, dict) else None
    if not isinstance(preparation, list) or len(preparation) != 1 or (
        not isinstance(preparation[0], str) or preparation[0] not in _REBUILDS
    ):
        raise ValueError("cache producer requires one supported frozen pnpm Verify preparation command")
    return {"producer": _PRODUCER, "output": _OUTPUT, "profile": profile, "rebuild": preparation[0]}


def _supported() -> bool:
    return (
        os.rename in os.supports_dir_fd and os.scandir in os.supports_fd
        and hasattr(os, "O_NOFOLLOW") and state_io.fcntl is not None
    )


def _registry(root: Path) -> dict[str, Any]:
    try:
        value = json.loads(read_local_regular_file(_safe_path(root, _REGISTRY), _REGISTRY_LIMIT))
    except FileNotFoundError:
        return {"version": 1, "cursor": "", "runs": {}}
    if not isinstance(value, dict) or value.get("version") != 1 or not (
        isinstance(value.get("cursor"), str) and isinstance(value.get("runs"), dict)
    ):
        raise ValueError("unknown worktree cache registry")
    return value


def _write(root: Path, registry: dict[str, Any]) -> None:
    if len(json.dumps(registry, indent=2, ensure_ascii=False).encode()) >= _REGISTRY_LIMIT:
        raise ValueError("worktree cache metadata exceeds its size bound")
    state_io._write_json_atomic(_safe_path(root, _REGISTRY), registry)


def _identity(info: os.stat_result) -> list[int]:
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected an owned local cache or checkout directory")
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)]


def _identity_at(path: Path) -> list[int] | None:
    try:
        return _identity(require_local_metadata(path))
    except FileNotFoundError:
        return None


def _stamp(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _published_stamp(output: Path) -> list[list[int]]:
    stamp = [_stamp(require_local_metadata(output))]
    for marker in (".modules.yaml", ".pnpm/lock.yaml"):
        info = require_local_metadata(_safe_path(output, marker))
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("pnpm installation marker is not a local regular file")
        stamp.append(_stamp(info))
    return stamp


def _seconds(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("worktree cache maintenance reached its deadline")
    return remaining


def _git(checkout: Path, deadline: float, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_ALLOW_PROTOCOL="")
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *args],
        cwd=checkout, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        check=False, timeout=_seconds(deadline),
    )
    if result.returncode not in ok:
        raise ValueError("could not establish Git ownership of checkout cache")
    return result


def _run(state: dict[str, Any], run_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}", run_id):
        raise ValueError("invalid worktree cache run id")
    run = state["runs"].get(run_id)
    if not isinstance(run, dict) or run.get("id") != run_id or not run.get("task_id") or (
        run.get("run_dir") != f".ai-task/runs/{run_id}"
    ):
        raise ValueError("cache requires one exact managed run owner")
    return run


def _checkout(root: Path, state: dict[str, Any], run: dict[str, Any], deadline: float) -> tuple[Path, dict]:
    run_id = run["id"]
    path = f".ai-task/worktrees/{run_id}"
    if run.get("worktree_path") != path:
        raise ValueError("cache requires the run's exact managed checkout path")
    for other_id, other in state["runs"].items():
        _seconds(deadline)
        if other_id != run_id and isinstance(other, dict) and other.get("worktree_path") == path:
            raise ValueError("checkout cache has ambiguous run ownership")
    checkout = _safe_path(root, path)
    common = _safe_path(root, ".git")
    _identity(require_local_metadata(common))
    admin, files = linked_worktree_registration(root, checkout)
    if not stat.S_ISREG(require_local_metadata(_safe_path(admin, "index")).st_mode):
        raise ValueError("checkout index is not a local regular file")
    branch = run.get("worktree_branch")
    if not isinstance(branch, str) or not branch.startswith(RUN_BRANCH_NAMESPACE) or (
        files[admin / "HEAD"].rstrip(b"\r\n") != b"ref: refs/heads/" + os.fsencode(branch)
    ):
        raise ValueError("checkout branch differs from the exact recorded owner")
    listing = _git(root, deadline, "worktree", "list", "--porcelain", "-z").stdout
    expected = b"worktree " + os.fsencode(checkout)
    matches = [
        entry.split(b"\0") for entry in listing.split(b"\0\0")
        if entry.split(b"\0", 1)[0] == expected
    ]
    if len(matches) != 1 or len(matches[0]) != 3 or (
        matches[0][2] != b"branch refs/heads/" + os.fsencode(branch)
    ):
        raise ValueError("checkout must have one unlocked Git registration")
    for lock in (admin / "index.lock", admin / "HEAD.lock", common / "packed-refs.lock",
                 common / f"refs/heads/{branch}.lock"):
        if os.path.lexists(lock):
            raise ValueError("checkout Git lock is present")
    return checkout, {
        "path": path, "branch": branch, "checkout": _identity(require_local_metadata(checkout)),
        "admin": _identity(require_local_metadata(admin)),
    }


def _output_guard(checkout: Path, deadline: float) -> None:
    # HEAD catches a staged deletion. A case-insensitive pathspec covers index
    # entries on case-insensitive filesystems as well as forced additions.
    top = _git(checkout, deadline, "ls-tree", "-z", "--name-only", "HEAD").stdout.split(b"\0")
    if any(os.fsdecode(path).casefold() == _OUTPUT for path in top) or _git(
        checkout, deadline, "ls-files", "-z", "--cached", "--", f":(top,icase,literal){_OUTPUT}",
    ).stdout:
        raise ValueError("cache intersects a tracked or staged path")
    if _git(checkout, deadline, "check-ignore", "--no-index", "-q", "--", _OUTPUT + "/", ok=(0, 1)).returncode:
        raise ValueError("designated cache path is outside Git's ignored output")
    if _git(
        checkout, deadline, "ls-files", "-z", "--others", "--exclude-standard", "--directory",
        "--no-empty-directory", "--", _OUTPUT,
    ).stdout:
        raise ValueError("cache intersects unignored work")


def begin_cache_preparation(
    root: Path, policy: dict[str, Any], run_id: str, cwd: Path, profile: str, command: str,
) -> dict | None:
    """Hold the producer's Verify lock and mark a known generation in use."""
    require_legacy(root)
    recipe = cache_recipe(policy)
    if not recipe or not _supported() or (profile, command) != (recipe["profile"], recipe["rebuild"]):
        return None
    deadline = time.monotonic() + 2
    with state_io._state_lock(root, timeout_seconds=.1):
        state = state_io.load_state(root)
        run = _run(state, run_id)
        checkout, binding = _checkout(root, state, run, deadline)
        if checkout != cwd:
            return None
        _output_guard(checkout, deadline)
        registry = _registry(root)
        previous = registry["runs"].get(run_id)
        output = _safe_path(checkout, _OUTPUT)
        identity = _identity_at(output)
        if previous is not None and (not isinstance(previous, dict) or previous.get("move")):
            return None
        if identity is not None and (
            not previous or previous.get("recipe") != recipe or previous.get("owner") != binding
            or previous.get("identity") != identity
        ):
            return None  # Pre-existing material has no producer attestation.
        if previous:
            previous["preparing"] = True
            _write(root, registry)
        return {"owner": binding, "recipe": recipe, "previous_identity": identity}


def publish_cache_preparation(root: Path, run_id: str, token: dict) -> None:
    """Publish only after the actual configured producer exited successfully."""
    require_legacy(root)
    deadline = time.monotonic() + 2
    with state_io._state_lock(root, timeout_seconds=.1):
        state = state_io.load_state(root)
        checkout, binding = _checkout(root, state, _run(state, run_id), deadline)
        if binding != token["owner"]:
            raise ValueError("checkout changed during cache preparation")
        _output_guard(checkout, deadline)
        output = _safe_path(checkout, _OUTPUT)
        identity = _identity_at(output)
        if identity is None or token["previous_identity"] not in (None, identity):
            return
        registry = _registry(root)
        if (registry["runs"].get(run_id) or {}).get("move"):
            return
        registry["runs"][run_id] = {
            "owner": binding, "recipe": token["recipe"], "identity": identity,
            "stamp": _published_stamp(output), "published_at": now(),
        }
        _write(root, registry)


def _owner_guard(
    root: Path, state: dict[str, Any], run: dict[str, Any], policy: dict[str, Any], explicit: bool,
) -> None:
    run_id = run["id"]
    review_owned = run["status"] == "needs_review" or run_id in state["review_queue"]
    if run["status"] not in _TERMINAL and not (explicit and run["status"] == "needs_review"):
        raise ValueError("review-owned cache requires explicit eviction" if review_owned else "cache owner is active")
    if review_owned and not explicit:
        raise ValueError("review-owned cache requires explicit eviction")
    if any(pid_alive(run.get(key)) for key in ("pid", "sync_controller_pid")):
        raise ValueError("cache owner has a live process")
    if run.get("task_id") in state["leases"] or any(
        isinstance(lease, dict) and lease.get("run_id") == run_id for lease in state["leases"].values()
    ):
        raise ValueError("cache owner has a task lease")
    if run.get("keep_worktree") or (reason := artifact_prune_keep_reason(root, run, run_id)):
        raise ValueError("cache owner is pinned or protected" if run.get("keep_worktree") else reason)
    for entry in _keep_paths(policy["cleanup"], run):
        path = Path(entry)
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise ValueError("unknown protected checkout path")
        if path.parts[0].casefold() == _OUTPUT:
            raise ValueError("cache intersects a protected checkout path")
    if run.get("worktree_path"):
        _receipt_guard(root, run, allow_removal_recovery=True)
    receipt = _safe_path(root, f"{run['run_dir']}/worktree-removal.json")
    try:
        removal = json.loads(read_local_regular_file(receipt, 16384))
    except FileNotFoundError:
        return
    if (
        not isinstance(removal, dict) or removal.get("version") != 1 or removal.get("run_id") != run_id
        or removal.get("original") != f".ai-task/worktrees/{run_id}"
        or removal.get("phase") not in {"needs_inspection", "removed"}
        or (removal.get("phase") == "needs_inspection" and not _failed_native_removal(removal))
        or (removal.get("phase") == "removed" and run.get("worktree_path"))
        or removal.get("process_cleanup_warning") or pid_alive(removal.get("removal_pid"))
    ):
        raise ValueError("native removal may still own the checkout")


def _capture_guard(progress: dict, run_id: str) -> None:
    row = progress.get(run_id, {})
    if not isinstance(row, dict):
        raise TypeError("unknown preservation checkpoint ownership")
    if row.get("checkpoint") or row.get("phase") in {"capturing", "attempting", "finalizing"}:
        raise ValueError("cache retained for an existing preservation checkpoint")


@contextmanager
def _directory(name: str | Path, *, parent: int | None = None, identity: list[int] | None = None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if identity is not None and _identity(os.fstat(fd)) != identity:
            raise ValueError("cache or checkout directory was replaced")
        yield fd
    finally:
        os.close(fd)


def _empty_cache(
    fd: int, relative: Path, device: int, deadline: float, budget: list[int], freed: dict[str, int],
) -> None:
    if len(relative.parts) > 64:
        raise ValueError("cache directory depth exceeds the cleanup bound")
    with os.scandir(fd) as entries:
        for entry in entries:
            _seconds(deadline)
            if budget[0] <= 0:
                raise TimeoutError("worktree cache maintenance reached its entry bound")
            budget[0] -= 1
            if entry.name.casefold() == ".git":
                raise ValueError("nested Git data requires inspection")
            info = entry.stat(follow_symlinks=False)
            if info.st_dev != device or getattr(info, "st_flags", 0) & _DATALESS:
                raise ValueError("cache contains non-local data")
            if stat.S_ISDIR(info.st_mode):
                identity = _identity(info)
                with _directory(entry.name, parent=fd, identity=identity) as child_fd:
                    _empty_cache(child_fd, relative / entry.name, device, deadline, budget, freed)
                if _identity(os.stat(entry.name, dir_fd=fd, follow_symlinks=False)) != identity:
                    raise ValueError("cache child directory was replaced")
                os.rmdir(entry.name, dir_fd=fd)
                continue
            if stat.S_ISLNK(info.st_mode):
                target = os.readlink(entry.name, dir_fd=fd)
                # pnpm's local relative links are deleted as entries. Absolute
                # or checkout-escaping links can never belong to this contract.
                link = Path(os.path.normpath(relative / target))
                if link.is_absolute() or ".." in link.parts:
                    raise ValueError("foreign symlink in cache requires inspection")
            elif not stat.S_ISREG(info.st_mode):
                raise ValueError("unknown cache entry requires inspection")
            if _stamp(os.stat(entry.name, dir_fd=fd, follow_symlinks=False)) != _stamp(info):
                raise ValueError("cache entry changed during cleanup")
            os.unlink(entry.name, dir_fd=fd)
            freed["entries"] += 1
            freed["bytes"] += info.st_size


def _move_record(row: dict) -> dict | None:
    move = row.get("move")
    if move is None:
        return None
    if not isinstance(move, dict) or not isinstance(move.get("name"), str) or not (
        re.fullmatch(r"[a-f0-9]{32}", move["name"]) and move.get("phase") in {"moving", "deleting"}
    ):
        raise ValueError("unknown cache eviction journal")
    return move


def _evict(
    root: Path, checkout: Path | None, row: dict, registry: dict, deadline: float, budget: list[int],
    freed: dict[str, int], progress: dict, run_id: str,
) -> None:
    move = _move_record(row)
    quarantine = _safe_path(root, _QUARANTINE)
    quarantine.mkdir(parents=True, mode=0o700, exist_ok=True)
    require_local_metadata(quarantine)
    if not move:
        move = row["move"] = {"name": uuid.uuid4().hex, "phase": "moving"}
        _write(root, registry)
    name = move["name"]
    target = _safe_path(quarantine, name)
    expected = row["identity"]
    with _directory(quarantine) as quarantine_fd:
        saved = _identity_at(target)
        if saved is not None and saved != expected:
            raise ValueError("quarantined cache directory was replaced")
        if move["phase"] == "moving":
            if saved is None:
                if checkout is None or _published_stamp(_safe_path(checkout, _OUTPUT)) != row["stamp"]:
                    raise ValueError("cache changed before quarantine")
                _capture_guard(progress, run_id)
                _output_guard(checkout, deadline)
                with (
                    _directory(checkout, identity=row["owner"]["checkout"]) as checkout_fd,
                    _directory(_OUTPUT, parent=checkout_fd, identity=expected),
                ):
                    _seconds(deadline)
                    os.rename(_OUTPUT, name, src_dir_fd=checkout_fd, dst_dir_fd=quarantine_fd)
                if _identity_at(target) != expected:
                    raise ValueError(f"cache replaced during quarantine; inspect {_QUARANTINE}/{name}")
            move["phase"] = "deleting"
            _write(root, registry)
        elif saved is None:
            return  # Final rmdir completed before receipt retirement.
        with _directory(name, parent=quarantine_fd, identity=expected) as fd:
            _empty_cache(fd, Path(_OUTPUT), expected[0], deadline, budget, freed)
        if _identity_at(target) != expected:
            raise ValueError("quarantined cache directory was replaced")
        os.rmdir(name, dir_fd=quarantine_fd)


def maintain_worktree_caches(
    root: Path, policy: dict[str, Any], *, max_entries: int = 30000, max_seconds: float = 10,
    max_runs: int = 1, run_id: str | None = None, apply: bool = False, explicit: bool = False,
) -> dict:
    require_legacy(root)
    if not math.isfinite(max_seconds) or not 0 < max_seconds <= 30 or (
        not 1 <= max_entries <= 100000 or not 1 <= max_runs <= 100
    ):
        raise ValueError("cache bounds require up to 30 seconds, 100000 entries and 100 owners")
    if explicit and run_id is None:
        raise ValueError("explicit cache eviction requires one exact run id")
    report = {
        "eligible": [], "removed": [], "retained": [], "pending": [],
        "freed": {"entries": 0, "bytes": 0}, "byte_basis": "logical bytes unlinked this pass",
        "inventory_complete": True,
    }
    recipe = cache_recipe(policy)
    if not recipe or not _supported():
        if explicit:
            raise ValueError("cache eviction is disabled by policy or unsupported on this platform")
        if recipe:
            report["retained"].append({"reason": "safe checkout cache eviction is unsupported on this platform"})
        return report
    deadline = time.monotonic() + max_seconds
    if apply:
        require_safe_state_ownership(root, action="worktree cache eviction")
    state_lock_path = _safe_path(root, ".ai-task/state.lock")
    maintenance_lock = worktree_maintenance_lock(root) if apply else nullcontext()
    state_lock = state_io._state_lock(root, lock_path=state_lock_path, timeout_seconds=0) if apply else nullcontext()
    with maintenance_lock, state_lock:
        registry = _registry(root)
        state = state_io.load_state(root)
        progress = load_worktree_progress(root)["runs"]
        rows = registry["runs"]
        cursor = registry["cursor"]
        selection = [run_id] if run_id is not None else sorted(rows, key=lambda value: (value <= cursor, value))
        budget = [max_entries]
        attempted = 0
        for owner in selection:
            if time.monotonic() >= deadline or budget[0] <= 0 or attempted >= max_runs:
                report["inventory_complete"] = False
                break
            before = None
            try:
                budget[0] -= 1
                run = _run(state, owner)
                row = rows.get(owner)
                if row is None:
                    if explicit:
                        raise ValueError("no published cache generation for this run")
                    continue
                if not isinstance(row, dict) or row.get("recipe") != recipe or row.get("preparing"):
                    raise ValueError("no successful cache preparation under the current producer contract")
                before = {"run_id": owner, "path": f".ai-task/worktrees/{owner}/{_OUTPUT}", **recipe}
                move = _move_record(row)
                if move:
                    before["quarantine_path"] = f"{_QUARANTINE}/{move['name']}"
                if move and move.get("blocked") and not (apply and explicit):
                    raise ValueError(f"interrupted cache requires inspection: {move['blocked']}")
                _owner_guard(root, state, run, policy, explicit)
                checkout = None
                if run.get("worktree_path"):
                    checkout, binding = _checkout(root, state, run, deadline)
                    if binding != row.get("owner"):
                        raise ValueError("published cache checkout was replaced")
                moving_source = move is None or (
                    move["phase"] == "moving" and not os.path.lexists(root / _QUARANTINE / move["name"])
                )
                if moving_source:
                    if checkout is None:
                        raise ValueError("published cache checkout is missing")
                    _capture_guard(progress, owner)
                    output = _safe_path(checkout, _OUTPUT)
                    if _identity_at(output) != row.get("identity") or _published_stamp(output) != row.get("stamp"):
                        raise ValueError("published cache directory was replaced or changed")
                    _output_guard(checkout, deadline)
                report["eligible"].append(before)
                attempted += 1
                if apply:
                    verify_lock = _safe_path(root, f"{run['run_dir']}/verify.lock")
                    with state_io._state_lock(root, lock_path=verify_lock, timeout_seconds=0):
                        try:
                            _evict(root, checkout, row, registry, deadline, budget, report["freed"], progress, owner)
                        except (TimeoutError, subprocess.TimeoutExpired):
                            raise
                        except _REFUSALS as exc:
                            if move := _move_record(row):
                                before["quarantine_path"] = f"{_QUARANTINE}/{move['name']}"
                                move["blocked"] = str(exc)[:512]
                                _write(root, registry)
                            raise
                        report["removed"].append(owner)
                        del rows[owner]
                        _write(root, registry)
            except (TimeoutError, subprocess.TimeoutExpired) as exc:
                report["pending"].append({**(before or {"run_id": owner}), "reason": str(exc)})
                report["inventory_complete"] = False
                break
            except _REFUSALS as exc:
                report["retained"].append({**(before or {"run_id": owner}), "reason": str(exc)})
            if apply and run_id is None:
                registry["cursor"] = owner
        if apply and run_id is None and selection and registry["cursor"] != cursor:
            _write(root, registry)
    return report


def worktree_cache_command(args: Any) -> None:
    from ai_task.policy import read_policy

    root = state_io.selected_root(args.repo)
    state_io.require_initialized(root)
    if args.cache_action == "evict" and not args.yes:
        die("apply cache eviction with --yes; use worktree-cache preview first")
    try:
        report = maintain_worktree_caches(
            root, read_policy(root, args.policy), run_id=args.run_id, explicit=True,
            apply=args.cache_action == "evict", max_seconds=args.max_seconds, max_entries=args.max_entries,
        )
    except _REFUSALS as exc:
        die(f"worktree cache refused: {exc}")
    print(json.dumps(report, indent=2))
