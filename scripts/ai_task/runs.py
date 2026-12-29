"""Runs domain for the ai-task CLI.

The lifecycle module coordinates finalization and reaping. It calls
notification helpers from notify.py and records decisions through
the journal helpers in decisions.py.

Run operations also use the project mode, local storage, review queue
and state helpers.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import IO, Any

import tomllib

from ai_task._shared import app_path, die, now, pid_alive
from ai_task.backlog import TASK_RE, Task, risk_gates
from ai_task.local_storage import (
    LocalStorageBoundReached,
    read_local_regular_file,
    require_local_git,
    require_local_metadata,
    require_local_worktree,
    stable_worktree_identity,
    worktree_creation_identity_error,
)
from ai_task.policy import (
    AUTH_WORDS,
    CLAUDE_SANDBOX_ALLOWED_DOMAINS,
    CLAUDE_SANDBOX_CACHE_ENV,
    CLAUDE_SANDBOX_STACKS_APPLIED_KEY,
    CODEX_WORKER_SANDBOX_KEY,
    DEFAULT_AUTH_FIX_HINTS,
    LIMIT_WORDS,
    sandbox_stack_extra,
)
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    open_legacy_output,
    prepare_backend_logs,
    require_legacy,
    require_workflow_writer,
    write_legacy_output,
)
from ai_task.review_queue import remove_review_run
from ai_task.scheduling import (
    broad_scope_words_present,
    predict_task_files,
    task_block_body,
)
from ai_task.state import _write_json_atomic, clear_run_ownership_field
from ai_task.worktree_lock import WorktreeMaintenanceLease, worktree_maintenance_lock

_WORKTREE_BUDGET: ContextVar[dict[str, Any] | None] = ContextVar("worktree_budget", default=None)
_PHASE_PROVENANCE_FIELDS = frozenset(
    {"checkpoint_id", "generation", "revision", "invocation", "run_id"}
)
_WORKER_CHECK_CONTRACT_FIELDS = (
    "selection",
    "preparation",
    "on_unauthorized_broad",
    "addressed",
    "allowed_broad",
    "known_broad",
)


class WorktreeBudgetReached(ValueError):
    """A read-only capture may resume after using its current allowance."""


class WorktreeBeforeSpawnRefusal(ValueError):
    """The final trusted pre-spawn admission refused before invoking Git."""


@contextmanager
def bounded_worktree_operations(max_seconds: float, max_entries: int):
    """Apply one cooperative budget to preservation and native checkout release."""
    token = _WORKTREE_BUDGET.set({"deadline": time.monotonic() + max_seconds, "duration": max_seconds,
                                  "remaining": max_entries, "bytes": WORKTREE_PASS_BYTES})
    try:
        yield _WORKTREE_BUDGET.get()
    finally:
        _WORKTREE_BUDGET.reset(token)


@contextmanager
def external_worktree_verification():
    """Exclude a caller-supplied inspection from the CLI maintenance allowance."""
    budget = _WORKTREE_BUDGET.get()
    started = time.monotonic()
    token = _WORKTREE_BUDGET.set(None)
    try:
        yield
    finally:
        _WORKTREE_BUDGET.reset(token)
        if budget is not None:
            budget["deadline"] += time.monotonic() - started


def note_worktree_proof_progress() -> None:
    budget = _WORKTREE_BUDGET.get()
    if budget is not None:
        budget["committed_batches"] = budget.get("committed_batches", 0) + 1


def worktree_operation_timeout(entries: int = 0, bytes_count: int = 0, *, capture_metadata: bool = False) -> float:
    budget = _WORKTREE_BUDGET.get()
    if budget is None:
        return 60
    remaining = budget["deadline"] - time.monotonic()
    # Git reads a single oversized blob as a stream. Give that native operation
    # an otherwise unused byte allowance and keep its normal wall-clock deadline.
    charge = min(bytes_count, WORKTREE_PASS_BYTES)
    if entries > budget["remaining"]:
        raise WorktreeBudgetReached("worktree maintenance entry bound reached")
    # Recovery must still be able to stream one full-pass Git object after
    # proving ownership. Share the deadline and entry count across both pools.
    pool = "capture_metadata" if capture_metadata else "bytes"
    if charge > budget.setdefault(pool, WORKTREE_PASS_BYTES) or remaining <= 0:
        raise WorktreeBudgetReached("worktree maintenance entry/byte/deadline bound reached")
    budget["remaining"] -= entries
    budget[pool] -= charge
    return min(60, remaining)

def _require_removal_time() -> None:
    budget = _WORKTREE_BUDGET.get()
    if budget and worktree_operation_timeout() < min(2, budget["duration"] / 4):
        raise WorktreeBudgetReached("capture complete; reserve native removal for the next pass")


# The run --wait supervision loop polls the child process / log mtimes every
# `poll_interval` seconds. 2s in production; a test/tuning knob lets the CLI
# suite poll fast (e.g. 0.01) so --wait tests no longer pay the 2s-per-poll floor.
POLL_INTERVAL_ENV = "AI_TASK_POLL_INTERVAL_SECONDS"
DEFAULT_POLL_INTERVAL_SECONDS = 2.0


BLOCKED_WORDS = (
    "workspace trust required",
    "waiting for approval",
    "waiting for your approval",
    "approve this",
    "permission denied",
    "do you trust",
    "press enter to continue",
    "(y/n)",
    "waiting for user",
)

# Backlog `Agent:` field → backend preference order. `auto` uses policy routing.
AGENT_BACKEND_ORDER: dict[str, list[str]] = {
    "claude": ["claude"],
    "cursor": ["cursor_codex", "cursor_auto"],
    "codex": ["codex"],
    "cursor_codex": ["cursor_codex"],
    "cursor_auto": ["cursor_auto"],
    "devin": ["devin"],
    "zcode": ["zcode"],
    "human": [],
}

# Cursor API pool resets on monthly billing cycle; do not auto-clear cooldown on timer.
CURSOR_COOLDOWN_BACKENDS = frozenset({"cursor_codex", "cursor_auto"})
DEFAULT_AUTO_BACKEND_ORDER = ["claude"]
# Grace before a `running` run with no recorded pid is treated as orphaned:
# a just-launched run persists status="running" a few ms before
# its backend pid is captured, so do not reap pid-less runs younger than this.
ORPHAN_PIDLESS_GRACE_SECONDS = 60


DURATION_RE = re.compile(r"^(\d+)\s*([dhms])$", re.IGNORECASE)


def parse_duration_spec(text: str) -> dt.timedelta:
    normalized = text.strip().lower().replace(" ", "")
    match = DURATION_RE.fullmatch(normalized)
    if not match:
        die(f"invalid duration: {text} (use e.g. 7d, 24h, 30m)")
    amount = int(match.group(1))
    unit = match.group(2)
    seconds = {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
    return dt.timedelta(seconds=amount * seconds)


def parse_iso_timestamp(raw: str) -> dt.datetime:
    value = raw.strip()
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def run_reference_time(run: dict[str, Any]) -> dt.datetime | None:
    for key in ("finished_at", "completed_at", "created_at"):
        raw = run.get(key)
        if isinstance(raw, str) and raw.strip():
            return parse_iso_timestamp(raw)
    return None


def run_sort_key(run: dict[str, Any]) -> dt.datetime:
    created = run.get("created_at")
    if isinstance(created, str) and created.strip():
        try:
            return parse_iso_timestamp(created)
        except (ValueError, TypeError):
            pass
    ref = run_reference_time(run)
    if ref is not None:
        return ref
    return dt.datetime.min.replace(tzinfo=dt.timezone.utc)


def _supervision_poll_interval_seconds() -> float:
    """Seconds the run --wait supervision loop sleeps between polls.

    Reads ``AI_TASK_POLL_INTERVAL_SECONDS``. Falls back to the 2.0s
    default on a missing/blank/invalid value so production behavior is unchanged;
    negative values clamp to 0.0. This is a test/tuning knob — the CLI suite sets
    it to a small value so --wait tests don't pay the 2s-per-poll wall.
    """
    raw = os.environ.get(POLL_INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_POLL_INTERVAL_SECONDS
    try:
        interval = float(raw)
    except ValueError:
        return DEFAULT_POLL_INTERVAL_SECONDS
    if interval < 0:
        return 0.0
    return interval


def worktrees_enabled(config: dict[str, Any]) -> bool:
    return bool(config.get("worktrees_enabled", False))


def is_git_repository(root: Path) -> bool:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        return completed.returncode == 0
    except OSError:
        return False


def sanitize_git_branch_component(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._/-]+", "-", value).strip("./-")
    return cleaned or "task"


RUN_BRANCH_NAMESPACE = "ai-task/"


def planned_branch(task_id: str, run_id: str) -> str:
    """Branch name a run's worktree uses. Derivable from the run record alone."""
    short = run_id.split("-")[-1][:8]
    return f"{RUN_BRANCH_NAMESPACE}{sanitize_git_branch_component(task_id)}-{short}"


def planned_worktree(root: Path, task: Task, run_id: str) -> tuple[str, str]:
    branch = planned_branch(task.id, run_id)
    rel_path = f".ai-task/worktrees/{run_id}"
    return rel_path, branch


def run_branch_name(run: dict[str, Any]) -> str:
    """The run's branch: the recorded one, else derived from the record.

    A record whose `worktree_branch` was cleared (a removed worktree, a healed
    stale path) can still own a live ref, so the name has to survive the field.
    Only names in the `ai-task/` namespace are ever returned.
    """
    branch = str(run.get("worktree_branch", "") or "")
    if not branch:
        run_id = str(run.get("id", "") or "")
        task_id = str(run.get("task_id", "") or "")
        if run_id and task_id:
            branch = planned_branch(task_id, run_id)
    return branch if branch.startswith(RUN_BRANCH_NAMESPACE) else ""


def prepare_run_worktree(
    root: Path,
    config: dict[str, Any],
    task: Task,
    run_id: str,
) -> tuple[Path, str, str]:
    require_legacy(root)
    if not worktrees_enabled(config):
        return root.resolve(), "", ""
    if not is_git_repository(root):
        die("worktrees_enabled requires a git repository")
    rel_path, branch = planned_worktree(root, task, run_id)
    wt_path = (root / rel_path).resolve()
    if Path(run_id).name != run_id or wt_path.parent != root.resolve() / ".ai-task" / "worktrees":
        die("worktree creation requires a direct child of .ai-task/worktrees")
    if wt_path.exists() or wt_path.is_symlink():
        die(f"worktree path already exists: {rel_path}")
    timeout = float(config.get("worktree_creation_timeout_seconds", 300))
    if not math.isfinite(timeout) or timeout <= 0:
        die("worktree_creation_timeout_seconds must be a finite positive number")
    journal_path = app_path(root) / "runs" / run_id / "worktree-creation.json"
    if journal_path.exists():
        die(f"worktree creation already journaled for {run_id}; inspect cleanup first")
    journal = {
        "schema_version": 1, "id": run_id, "task_id": task.id,
        "worktree_path": rel_path, "worktree_branch": branch,
        "created_at": now(), "creator_pid": os.getpid(),
        "phase": "creating", "rollback": "not_attempted",
    }
    _write_json_atomic(journal_path, journal)
    try:
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive directory creation avoids claiming a concurrent foreign
        # path. Git accepts an existing empty destination.
        wt_path.mkdir()
        identity = wt_path.stat()
        journal["directory_identity"] = [identity.st_dev, identity.st_ino]
        _write_json_atomic(journal_path, journal)
        _create_worktree_process(root, wt_path, branch, timeout, journal_path, journal)
        if journal.get("process_cleanup_warning"):
            die("worktree process-tree cleanup could not be verified; inspect creation receipt")
        copy_ignored_agents_md(root, wt_path)
        if (stable := stable_worktree_identity(root, wt_path)) is not None:
            current = wt_path.lstat()
            if (current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino):
                die("worktree directory changed during creation; inspect creation receipt")
            journal["stable_directory_identity"] = stable
        journal.update(phase="ready", finished_at=now())
        _write_json_atomic(journal_path, journal)
    except BaseException as exc:
        # Git may have registered a checkout, run a hook, or left only a
        # partial directory. None of those is proof that its contents are
        # disposable. Keep the branch and residue for explicit recovery.
        journal.update(
            phase="needs_recovery", failure=type(exc).__name__,
            rollback="retained_for_inspection", finished_at=now(),
        )
        _write_json_atomic(journal_path, journal)
        if isinstance(exc, subprocess.TimeoutExpired):
            die(f"worktree creation timed out after {timeout:g}s; retained creation receipt for {run_id}")
        raise
    return wt_path, rel_path, branch


def _create_worktree_process(
    root: Path, wt_path: Path, branch: str, timeout: float,
    journal_path: Path, journal: dict[str, Any],
) -> None:
    code = _owned_worktree_process(
        root, ["git", "worktree", "add", "-b", branch, str(wt_path)], timeout,
        journal_path, journal, "create",
    )
    if code:
        die(f"git worktree add failed (exit {code}); see {journal_path.parent.name}/worktree-create.stderr.log")


def _owned_worktree_process(
    root: Path, command: list[str], timeout: float, journal_path: Path,
    journal: dict[str, Any], operation: str, *, before_spawn: Callable[[], None] | None = None,
    exclusive_logs: bool = False, git_env: dict[str, str] | None = None,
) -> int:
    """Bound Git and its checkout hook to one owned process group."""
    from ai_task.writer_barrier import record_git_process, require_git_writer

    v2 = require_git_writer(root)
    process = None
    launch_entered = False
    handlers = {}
    pending_signal = None
    stdout_path = journal_path.parent / f"worktree-{operation}.stdout.log"
    stderr_path = journal_path.parent / f"worktree-{operation}.stderr.log"

    def interrupted(signum: int, _frame: Any) -> None:
        nonlocal pending_signal
        if process is None:
            # Popen may have created the child before returning its handle.
            # Defer cancellation until assignment makes cleanup possible.
            pending_signal = signum
            return
        raise InterruptedError(f"worktree {operation} interrupted by signal {signum}")

    def check_logs() -> None:
        for log_path in (stdout_path, stderr_path):
            require_local_metadata(log_path.parent)
            if log_path.is_symlink():
                raise ValueError("symlinked worktree process log is unsupported; retain original")
            if log_path.exists():
                require_local_metadata(log_path)

    try:
        if os.name != "posix":
            # Without a Job Object a hook may detach before taskkill can
            # find its parent. Relative hook paths can appear only after
            # checkout, and conditional includes can change at the target
            # branch/gitdir. Neither has a verifiable pre-launch hook set.
            include_code, _ = git_text(root, "config", "--includes", "--name-only", "--get-regexp", r"^includeif\.")
            if include_code != 1:
                die("bounded worktree creation with conditional Git includes is unsupported on Windows")
            hook_code, configured_hooks = git_text(root, "config", "--path", "--get", "core.hooksPath")
            if hook_code not in (0, 1) or (hook_code == 0 and not os.path.isabs(configured_hooks)):
                die("bounded worktree creation requires a verified default or absolute core.hooksPath on Windows")
            code, hook_dir = git_text(root, "rev-parse", "--git-path", "hooks")
            hooks = root / hook_dir
            if code or any(
                (hooks / (name + suffix)).is_file()
                for name in ("post-checkout", "post-index-change", "reference-transaction")
                for suffix in ("", ".exe")
            ):
                die("bounded worktree creation with installed Git hooks requires POSIX process groups")
        check_logs()
        # Non-main-thread callers cannot install handlers; KeyboardInterrupt
        # and timeout cleanup still use the same finally path.
        try:
            for sig in (signal.SIGTERM, signal.SIGINT):
                handlers[sig] = signal.signal(sig, interrupted)
        except ValueError:
            pass
        # Files avoid pipe inheritance deadlocks and unbounded output in RAM.
        mode = "xb" if exclusive_logs else "wb"
        with stdout_path.open(mode) as out, stderr_path.open(mode) as err:
            if before_spawn is not None:
                before_spawn()
                timeout = min(timeout, worktree_operation_timeout())
            launch_entered = True
            try:
                process = subprocess.Popen(
                    command,
                    cwd=root, stdout=out, stderr=err, env=git_env,
                    start_new_session=os.name == "posix",
                )
            except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
                # POSIX Popen reports these exec/setup errors before the
                # requested executable can run. Other launch failures retain
                # the unknown-outcome receipt.
                if before_spawn is not None and os.name == "posix":
                    raise WorktreeBeforeSpawnRefusal(str(exc)) from exc
                raise
            journal["creation_pid" if operation == "create" else "removal_pid"] = process.pid
            record_git_process(root, process.pid)
            _write_json_atomic(journal_path, journal)
            if pending_signal is not None:
                interrupted(pending_signal, None)
            code = process.wait(timeout=timeout)
        return code
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        if before_spawn is not None and not launch_entered:
            raise WorktreeBeforeSpawnRefusal(str(exc)) from exc
        raise
    finally:
        try:
            for sig in handlers:
                signal.signal(sig, signal.SIG_IGN)
            if process is not None:
                if process.poll() is None and sys.platform == "darwin":
                    # Diagnose a hung owned process before terminating it. Keep
                    # potentially sensitive samples out of normal CLI output.
                    for diagnostic in (["lsof", "-p", str(process.pid), "-d", "cwd"], ["sample", str(process.pid), "2"]):
                        try:
                            subprocess.run(diagnostic, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                if os.name == "posix":
                    def signal_group(signum: int) -> None:
                        # Reaping the leader can free its numeric group id.
                        # Leave unconfirmed v2 descendants behind the barrier.
                        if not v2 or process.poll() is None:
                            os.killpg(process.pid, signum)

                    try:
                        signal_group(signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        journal["process_cleanup_warning"] = "SIGTERM process-group permission denied"
                        if process.poll() is None:
                            process.terminate()
                    time.sleep(0.05)
                    try:
                        signal_group(signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    except PermissionError:
                        # macOS can return EPERM for a group containing only
                        # dead children. Keep the original failure and expose
                        # uncertainty rather than claiming a verified join.
                        journal["process_cleanup_warning"] = "SIGKILL process-group permission denied"
                        if process.poll() is None:
                            process.kill()
                elif process.poll() is None:
                    killed = subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True, timeout=10, check=False,
                    )
                    if killed.returncode:
                        journal["process_cleanup_warning"] = "taskkill process-tree termination failed"
                process.wait(timeout=10)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)


def worktree_creation_inventory(root: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    """Reconcile creation receipts, state, Git and disk without adopting residue."""
    root = root.resolve()
    base = app_path(root) / "worktrees"
    rows: dict[str, dict[str, Any]] = {}
    runs = state.get("runs", {})
    journal_root = app_path(root) / "runs"
    for path in sorted(journal_root.glob("*/worktree-creation.json")):
        receipt_rel = str(path.relative_to(root))
        rows[receipt_rel] = {"ownership": "invalid_receipt", "worktree_path": receipt_rel}
        try:
            record = json.loads(read_local_regular_file(path, 16384))
            rid = path.parent.name
            rel = f".ai-task/worktrees/{rid}"
            if record.get("schema_version") != 1 or record.get("id") != rid or record.get("worktree_path") != rel:
                continue
            target = root / rel
            problem = worktree_creation_identity_error(root, target, record) if os.path.lexists(target) else None
            rows[rel] = {
                "run_id": rid, "worktree_path": rel, "ownership": "unknown_foreign" if problem else "journaled",
                "phase": record.get("phase"), "rollback": record.get("rollback"),
                "creator_alive": pid_alive(record.get("creator_pid")) if record.get("phase") == "creating" else False,
                "state_recorded": rid in runs,
            }
            if problem:
                rows[rel]["ownership_error"] = problem
            rows.pop(receipt_rel)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
    for rid, run in runs.items():
        rel = run.get("worktree_path")
        if rel:
            row = rows.setdefault(rel, {"run_id": rid, "worktree_path": rel, "ownership": "state_only"})
            row["state_recorded"] = True
            row["state_matches"] = row.get("run_id") == rid
    code, output = git_text(root, "worktree", "list", "--porcelain", "-z")
    registered = {}
    if code == 0:
        for block in output.split("\0\0"):
            fields = block.split("\0")
            if fields and fields[0].startswith("worktree "):
                registered[fields[0][9:]] = fields
    else:
        rows[".ai-task/worktrees"] = {
            "worktree_path": ".ai-task/worktrees", "ownership": "inspection_error",
            "inspection_error": "cannot list Git worktrees; recovery refused",
        }
    try:
        children = list(base.iterdir()) if base.is_dir() else []
    except OSError:
        children = []
        rows[".ai-task/worktrees"] = {
            "worktree_path": ".ai-task/worktrees", "ownership": "inspection_error",
            "inspection_error": "cannot inspect worktree directory; recovery refused",
        }
    for child in children:
        if not child.is_dir() and not child.is_symlink():
            continue
        rel = str(child.relative_to(root))
        rows.setdefault(rel, {"worktree_path": rel, "ownership": "unknown_foreign"})
    for absolute in registered:
        candidate = Path(absolute)
        if candidate.parent == base:
            rel = str(candidate.relative_to(root))
            rows.setdefault(rel, {"worktree_path": rel, "ownership": "unknown_foreign"})
    for row in rows.values():
        path = root / row["worktree_path"]
        fields = registered.get(str(path), [])
        row.update(
            directory_present=path.exists() or path.is_symlink(),
            git_registered=bool(fields) if code == 0 else None,
            git_locked=any(f == "locked" or f.startswith("locked ") for f in fields),
        )
        if code != 0:
            row["inspection_error"] = "cannot list Git worktrees; recovery refused"
    return sorted(rows.values(), key=lambda row: row["worktree_path"])


def copy_ignored_agents_md(root: Path, wt_path: Path) -> None:
    """Give a run's worktree the root shared-rules files git ignores.

    A public repository keeps the canon AGENTS.md and AGENTS.conventions.md as
    local copies listed in .gitignore, so `git worktree add` does not bring them
    and the run would work without rules its packet tells it to follow. Only an
    ignored copy is copied: a tracked one is already in the worktree, and an
    untracked one that is not ignored could be committed by the run.
    """
    for name in ("AGENTS.md", "AGENTS.conventions.md"):
        src = root / name
        dest = wt_path / name
        if not src.is_file() or dest.exists():
            continue
        ignored = subprocess.run(
            ["git", "check-ignore", "-q", name],
            cwd=root,
            capture_output=True,
            check=False,
        )
        if ignored.returncode == 0:
            shutil.copyfile(src, dest)


def resolve_run_cwd(root: Path, run: dict[str, Any]) -> Path:
    rel = str(run.get("worktree_path", "") or "")
    if rel:
        return (root / rel).resolve()
    return root.resolve()


def remove_run_worktree(
    root: Path, run: dict[str, Any], *, force: bool = False,
    before_native: Callable[[], None] | None = None,
    before_spawn: Callable[[], None] | None = None,
) -> str | None:
    require_legacy(root)
    rel = str(run.get("worktree_path", "") or "")
    if not rel:
        return None
    wt_path = root / rel
    run_id = str(run.get("id") or Path(rel).name)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id) or rel != f".ai-task/worktrees/{run_id}":
        return "removal requires exact managed run ownership"
    if wt_path.is_symlink() or wt_path.parent.is_symlink():
        return "symlinked checkout is unsupported; retain original"
    receipt = root / ".ai-task/runs" / run_id / "worktree-removal.json"
    creation = receipt.with_name("worktree-creation.json")
    stable_creation: tuple[bytes, dict[str, Any]] | None = None
    try:
        if any(path.is_symlink() for path in (receipt, receipt.parent, receipt.parent.parent, root / ".ai-task")):
            return "symlinked removal receipt is unsupported; retain original"
        if receipt.exists():
            previous = json.loads(read_local_regular_file(receipt, 16384))
            if not isinstance(previous, dict) or previous.get("phase") != "removed" or wt_path.exists():
                return "prior removal receipt exists; inspect remaining checkout, Git registration and restore records before explicitly clearing that receipt"
        if wt_path.exists() and os.path.lexists(creation):
            try:
                creation_bytes = read_local_regular_file(creation, 16384)
                record = json.loads(creation_bytes)
            except (OSError, ValueError) as exc:
                return f"creation receipt requires inspection: {exc}"
            if (
                not isinstance(record, dict)
                or record.get("schema_version") != 1
                or record.get("id") != run_id
                or record.get("phase") != "ready"
                or record.get("worktree_path") != rel
            ):
                return "creation receipt ownership requires inspection; retain checkout"
            if problem := worktree_creation_identity_error(root, wt_path, record):
                return f"creation receipt ownership requires inspection: {problem}"
            if record.get("stable_directory_identity") is not None:
                stable_creation = creation_bytes, record
        require_local_worktree(root, wt_path, deadline=time.monotonic() + worktree_operation_timeout())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        if before_native is not None and isinstance(
            exc, (WorktreeBudgetReached, LocalStorageBoundReached, subprocess.TimeoutExpired)
        ):
            raise
        return str(exc)
    if not wt_path.exists():
        clear_run_ownership_field(run, "worktree_path")
        run.pop("worktree_branch", None)
        return None
    journal = {"version": 1, "run_id": run_id, "original": rel, "phase": "removing", "contents_verified": False}
    try:
        require_local_metadata(receipt.parent)
    except FileNotFoundError:
        pass  # the atomic writer creates missing legacy run directories
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if before_native is not None:
        before_native()
    from ai_task.workspace_worker_checks import preserve_workspace_checks

    try:
        retained_checks = preserve_workspace_checks(root, run_id, run)
    except (OSError, ValueError) as exc:
        if before_native is not None and isinstance(exc, (WorktreeBudgetReached, LocalStorageBoundReached)):
            raise
        return f"workspace check evidence requires inspection; retain checkout: {exc}"
    if retained_checks:
        run["workspace_worker_check_receipts"] = retained_checks
    confirm_native = before_spawn
    if stable_creation is not None:
        creation_bytes, record = stable_creation
        try:
            observed = require_local_metadata(wt_path)
        except (ValueError, OSError) as exc:
            return f"cannot recheck checkout before native removal: {exc}"
        identity = [observed.st_dev, observed.st_ino]
        journal.update(creation_receipt_sha256=hashlib.sha256(creation_bytes).hexdigest(), observed_directory_identity=identity)

        def confirm_native() -> None:
            current = require_local_metadata(wt_path)
            if (
                [current.st_dev, current.st_ino] != identity
                or read_local_regular_file(creation, 16384) != creation_bytes
                or worktree_creation_identity_error(root, wt_path, record)
            ):
                raise ValueError("checkout or creation receipt changed before native removal; retained for inspection")
            if before_spawn is not None:
                before_spawn()

    try:
        error = _run_worktree_removal(root, wt_path, receipt, journal, force=force, operation="remove", before_spawn=confirm_native)
    except WorktreeBeforeSpawnRefusal as exc:
        return str(exc)
    if error:
        return error
    clear_run_ownership_field(run, "worktree_path")
    # The branch ref outlives its checkout. Release it separately.
    return None


def _run_worktree_removal(
    root: Path, path: Path, receipt: Path, journal: dict[str, Any], *, force: bool, operation: str,
    before_spawn: Callable[[], None] | None = None,
) -> str | None:
    """Run one already-admitted native removal and retain its own receipt."""
    _require_removal_time()
    cmd = ["git", "worktree", "remove", str(path)]
    if force:
        cmd.append("--force")

    prepared = None
    prepared_bytes = (json.dumps(journal, indent=2, ensure_ascii=False) + "\n").encode() if before_spawn else b""

    def owns_prepared_receipt() -> bool:
        if prepared is None:
            return False
        try:
            info = require_local_metadata(receipt)
            return (info.st_dev, info.st_ino) == prepared and read_local_regular_file(receipt, 16384, expected=info) == prepared_bytes
        except (ValueError, OSError):
            return False

    def admit() -> None:
        if not owns_prepared_receipt():
            raise ValueError("prepared removal recovery receipt changed before Git dispatch")
        if before_spawn is not None:
            before_spawn()
        _require_removal_time()

    retain_receipt = before_spawn is None
    try:
        if before_spawn is None:
            _write_json_atomic(receipt, journal)
            timeout = min(30, worktree_operation_timeout())
            code = _owned_worktree_process(root, cmd, timeout, receipt, journal, operation)
        else:
            try:
                prepared = _write_json_atomic(receipt, journal, create_only=True)
                timeout = min(30, worktree_operation_timeout())
            except (ValueError, OSError) as exc:
                raise WorktreeBeforeSpawnRefusal(str(exc)) from exc
            retain_receipt = True
            code = _owned_worktree_process(root, cmd, timeout, receipt, journal, operation, before_spawn=admit)
        if code or journal.get("process_cleanup_warning"):
            journal.update(phase="needs_inspection", exit_code=code)
            return f"removal incomplete; inspect {receipt.relative_to(root)} and remaining checkout; no automatic retry"
        journal["phase"] = "removed"
    except WorktreeBeforeSpawnRefusal:
        retain_receipt = False
        if owns_prepared_receipt():
            receipt.unlink()
        raise
    except (subprocess.TimeoutExpired, InterruptedError, KeyboardInterrupt, OSError, ValueError) as exc:
        journal.update(phase="needs_inspection", failure=type(exc).__name__)
        if isinstance(exc, KeyboardInterrupt):
            raise
        return f"removal stopped ({type(exc).__name__}); inspect {receipt.relative_to(root)} and remaining checkout; no automatic retry"
    finally:
        if retain_receipt:
            _write_json_atomic(receipt, journal)
    return None


def worktree_dirty_paths(root: Path, run: dict[str, Any]) -> list[str]:
    """Uncommitted paths inside a run's worktree.

    Untracked files count as dirty: per the run release contract the teamlead
    commits, not the implement run, so work that never reached a commit is the
    norm rather than an anomaly, and it is exactly what a sweep must not
    discard. Ignored entries are excluded — `.ai-task/` lives inside the
    worktree and is not work. Returns an empty list when the run owns no
    worktree, the directory is gone, or git cannot read it: absence of evidence
    is not treated as dirt, and the commits-ahead guard still applies.
    """
    rel = str(run.get("worktree_path", "") or "")
    if not rel:
        return []
    wt_path = root / rel
    if not wt_path.is_dir():
        return []
    completed = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"],
        cwd=wt_path,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return []
    dirty: set[str] = set()
    for line in (completed.stdout or "").splitlines():
        if len(line) < 4:
            continue
        if line[:2] == "!!":
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"')
        if path:
            dirty.add(path)
    return sorted(dirty)


def git_text(cwd: Path, *args: str) -> tuple[int, str]:
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=worktree_operation_timeout(),
    )
    output = (completed.stdout or completed.stderr or "").strip()
    return completed.returncode, output


def current_git_branch(cwd: Path) -> str | None:
    code, output = git_text(cwd, "symbolic-ref", "--short", "HEAD")
    return output if code == 0 and output and output != "HEAD" else None


def cleanup_default_branch(root: Path) -> str | None:
    branch = current_git_branch(root)
    if branch:
        return branch
    code, output = git_text(root, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return output if code == 0 and output else None


def cleanup_worktree_branch(root: Path, run: dict[str, Any]) -> str | None:
    branch = str(run.get("worktree_branch", "") or "")
    if branch:
        return branch
    rel = str(run.get("worktree_path", "") or "")
    if not rel:
        return None
    return current_git_branch(root / rel)


def cleanup_branch_ahead_count(
    root: Path, run: dict[str, Any]
) -> tuple[int | None, str, str, str]:
    base = cleanup_default_branch(root) or ""
    branch = cleanup_worktree_branch(root, run) or ""
    if not base:
        return None, base, branch, "default branch could not be determined"
    if not branch:
        return None, base, branch, "worktree branch could not be determined"
    code, output = git_text(root, "rev-list", "--count", f"{base}..{branch}")
    if code != 0:
        return None, base, branch, output or "git rev-list failed"
    try:
        return int(output), base, branch, ""
    except ValueError:
        return None, base, branch, f"unexpected git rev-list output: {output}"


def worktree_keep_reason(
    root: Path, run: dict[str, Any], *, force: bool = False, local_checked: bool = False,
    receipt_owned: bool = False,
) -> str | None:
    """Why a run's worktree must survive a sweep, or None when it is disposable.

    Only an inactive terminal checkout on its recorded run branch is eligible.
    Its branch preserves committed work independently of the checkout.
    Explicit `force` can discard uncommitted work, but does not
    turn a live, review, detached or foreign checkout into a disposable one.

    ``receipt_owned`` covers a checkout owned by a validated
    creation receipt with no run row at all: the receipt's own proof (dead
    creator, exact identity, no run record) replaces the run-status checks,
    and every Git-level barrier below still applies unchanged.
    """
    rel = str(run.get("worktree_path", "") or "")
    wt_path = root / rel if rel else None
    if wt_path is None or not wt_path.exists():
        return None
    try:
        if not local_checked:
            require_local_worktree(root, wt_path, deadline=time.monotonic() + worktree_operation_timeout())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if not receipt_owned:
        status = run.get("status")
        if status not in {"done", "failed", "dry_run", "backend_unusable", "superseded"}:
            return f"run status {status or 'unknown'} is not terminal; finish review or recovery first"
        if pid_alive(run.get("pid")):
            return "run process is still alive; stop or finish it before removing the worktree"
    branch = current_git_branch(wt_path)
    if not branch or not git_branch_exists(root, branch):
        return "cannot verify a named branch for the checkout; retain its commits before removal"
    if not branch.startswith(RUN_BRANCH_NAMESPACE):
        return f"checkout branch {branch} is outside the run namespace; keeping the worktree"
    recorded_branch = str(run.get("worktree_branch", "") or "")
    if recorded_branch and recorded_branch != branch:
        return f"checkout branch {branch} differs from recorded branch {recorded_branch}; keeping the worktree"
    status_code, status_output = git_text(
        wt_path, "--no-optional-locks", "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"
    )
    if status_code != 0:
        return "cannot read checkout status; keeping the worktree"
    if status_output and not force:
        dirty = status_output.splitlines()
        shown = ", ".join(dirty[:5])
        if len(dirty) > 5:
            shown += f" (+{len(dirty) - 5} more)"
        return (
            f"uncommitted changes in {rel}: {shown}; "
            "commit or move the work, or pass --force to discard it"
        )
    index_code, index_output = git_text(wt_path, "ls-files", "--stage")
    if index_code != 0:
        return "cannot inspect checkout index ownership; keeping the worktree"
    if any(line.startswith("160000 ") for line in index_output.splitlines()):
        return "checkout contains submodules; preserve their separate Git objects before removal"
    return None


def git_branch_exists(root: Path, branch: str) -> bool:
    if not branch:
        return False
    code, _ = git_text(root, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
    return code == 0


def delete_git_branch(root: Path, branch: str, *, force: bool = False) -> str | None:
    code, output = git_text(root, "branch", "-D" if force else "-d", branch)
    return None if code == 0 else (output or "git branch delete failed")


def release_run_worktree(
    root: Path, run: dict[str, Any], *, force: bool = False,
    receipt_owned: bool = False,
    _maintenance_lock: WorktreeMaintenanceLease | None = None,
) -> dict[str, str]:
    """Remove a run's worktree and, when it is safe, its branch.

    The checkout guard passes here as well as at the command boundary. Git's
    own refusal remains in effect unless the operator supplies `force`. The `force`
    argument here is the operator's `--force`: it decides whether a branch with
    commits the base does not have is deleted anyway.

    Returns `error`, `branch`, `branch_deleted` and `branch_kept` (the reason,
    when the ref survives). Commits ahead are counted before the removal, since
    resolving an unrecorded branch name needs the worktree.
    """
    require_legacy(root)
    with ExitStack() as stack:
        try:
            stack.enter_context(worktree_maintenance_lock(root, held=_maintenance_lock))
        except (ValueError, OSError) as exc:
            return {"error": str(exc), "branch": str(run.get("worktree_branch", "")), "branch_deleted": "", "branch_kept": ""}
        return _release_run_worktree(root, run, force=force, receipt_owned=receipt_owned)


def _release_run_worktree(
    root: Path, run: dict[str, Any], *, force: bool, receipt_owned: bool,
) -> dict[str, str]:
    try:
        require_local_git(root, deadline=time.monotonic() + worktree_operation_timeout())
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return {"error": str(exc), "branch": str(run.get("worktree_branch", "")), "branch_deleted": "", "branch_kept": ""}
    keep_reason = worktree_keep_reason(root, run, force=force, receipt_owned=receipt_owned)
    if keep_reason:
        return {"error": keep_reason, "branch": str(run.get("worktree_branch", "")), "branch_deleted": "", "branch_kept": ""}
    branch = str(cleanup_worktree_branch(root, run) or "")
    ahead, base, _branch, reason = cleanup_branch_ahead_count(root, run)
    result = {"error": "", "branch": branch, "branch_deleted": "", "branch_kept": ""}
    keep_reason = worktree_keep_reason(root, run, force=force, receipt_owned=receipt_owned)
    if keep_reason:
        result["error"] = keep_reason
        return result
    error = remove_run_worktree(root, run, force=force)
    if error:
        result["error"] = error
        return result
    if not branch:
        run.pop("worktree_branch", None)
        return result
    if not branch.startswith(RUN_BRANCH_NAMESPACE):
        # Refs this tool did not create are never candidates for deletion.
        run["worktree_branch"] = branch
        result["branch_kept"] = "outside the run namespace"
        return result
    if not git_branch_exists(root, branch):
        run.pop("worktree_branch", None)
        return result
    # Kept branches are written back: when the worktree was already gone,
    # `remove_run_worktree` took its missing-path branch and cleared the field.
    if not force and (ahead is None or ahead > 0):
        result["branch_kept"] = (
            f"cannot verify commits ahead ({reason})"
            if ahead is None
            else f"{ahead} commit(s) ahead of {base}"
        )
        run["worktree_branch"] = branch
        return result
    delete_error = delete_git_branch(root, branch, force=force)
    if delete_error:
        result["branch_kept"] = delete_error
        run["worktree_branch"] = branch
        return result
    result["branch_deleted"] = branch
    run.pop("worktree_branch", None)
    return result


def cooldown_config(policy: dict[str, Any]) -> dict[str, Any]:
    return policy.get("cooldown", {})


def cooldown_active(info: dict[str, Any]) -> bool:
    until = info.get("cooldown_until")
    if not until:
        return True
    expires = parse_iso8601(str(until))
    if expires is None:
        return True
    return dt.datetime.now(dt.timezone.utc) < expires


def backend_cooled_down(name: str, info: dict[str, Any] | None) -> bool:
    """Whether routing should skip this backend. Cursor backends stay blocked until manual clear."""
    if not info:
        return False
    if name in CURSOR_COOLDOWN_BACKENDS:
        return True
    return cooldown_active(info)


def set_backend_cooldown(
    state: dict[str, Any],
    name: str,
    policy: dict[str, Any],
    reason: str,
    run_id: str | None = None,
    *,
    from_active_attempt: bool = False,
) -> None:
    if not name:
        return
    seconds = int(cooldown_config(policy).get("default_seconds", 1800) or 1800)
    until = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=seconds)).replace(
        microsecond=0
    )
    until_iso = until.isoformat()
    cooldowns = state.setdefault("backend_cooldowns", {})
    existing = cooldowns.get(name)
    if existing and cooldown_active(existing):
        existing_expiry = parse_iso8601(str(existing.get("cooldown_until")))
        if existing_expiry is not None and until <= existing_expiry:
            return
        if not from_active_attempt:
            return
    cooldowns[name] = {
        "reason": reason,
        "checked_at": now(),
        "cooldown_until": until_iso,
        "run_id": run_id,
    }


def clear_backend_cooldown(state: dict[str, Any], name: str) -> None:
    state.get("backend_cooldowns", {}).pop(name, None)


def run_elapsed_seconds(run: dict[str, Any]) -> float | None:
    """Wall-clock seconds from started_at/created_at to finished_at (or now)."""
    started = parse_iso8601(str(run.get("started_at") or run.get("created_at") or ""))
    if started is None:
        return None
    finished = parse_iso8601(str(run.get("finished_at") or "")) or dt.datetime.now(
        dt.timezone.utc
    )
    return max(0.0, (finished - started).total_seconds())


def agent_preferred_backends(task: Task, policy: dict[str, Any]) -> list[str] | None:
    """None = use default auto routing; [] = human/manual only."""
    agent = (task.agent or "auto").strip().lower()
    if not agent or agent == "auto":
        return None
    routing = policy.get("routing", {})
    agent_map = routing.get("agent_map")
    if isinstance(agent_map, dict) and agent in agent_map:
        value = agent_map[agent]
        if isinstance(value, list):
            return [str(name) for name in value]
        return [str(value)]
    if agent == "codex" and "default_source" not in routing:
        return ["cursor_codex"]
    if agent in AGENT_BACKEND_ORDER:
        return list(AGENT_BACKEND_ORDER[agent])
    die(
        f"unknown Agent: {agent} on task {task.id} (use auto, claude, cursor, codex, devin, zcode, or human)"
    )
    return None  # unreachable


TEAMLEAD_MARKERS = ("CODEX_THREAD_ID", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")


def teamlead_host() -> tuple[str | None, str]:
    """Markers are hints, not authentication or permission evidence."""
    worker = os.environ.get("AI_TASK_WORKER_BACKEND")
    if worker:
        return (worker if worker in {"claude", "codex"} else None), "worker executor"
    codex = bool(os.environ.get("CODEX_THREAD_ID"))
    claude = bool(os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"))
    if codex and claude:
        return None, "conflicting teamlead markers; using policy order"
    if codex:
        return "codex", "Codex teamlead"
    if claude:
        return "claude", "Claude Code teamlead"
    return None, "unknown teamlead; using policy order"


def default_backend_order(task: Task, policy: dict[str, Any]) -> tuple[list[str], str]:
    routing = policy.get("routing", {})
    key = "simple_order" if task.size.upper() == "S" and not risk_gates(task, policy) else "default_order"
    order = list(routing.get(key, routing.get("default_order", DEFAULT_AUTO_BACKEND_ORDER)))
    if routing.get("default_source", "policy") != "host":
        return order, "project policy"
    # A custom order is itself an explicit project choice. Set default_source=policy
    # to deliberately keep the bundled [claude] order even from a Codex session.
    if order != DEFAULT_AUTO_BACKEND_ORDER:
        return order, "project routing order"
    host, reason = teamlead_host()
    return ([host] if host else order), reason


def primary_backend_names(task: Task, policy: dict[str, Any]) -> list[str]:
    routing = policy.get("routing", {})
    backends = policy.get("backends", {})
    disabled = set(routing.get("disabled_backends", []))
    preferred = agent_preferred_backends(task, policy)
    if preferred is not None:
        base = preferred
    else:
        base, _ = default_backend_order(task, policy)
    return [
        name
        for name in base
        if name not in disabled and backends.get(name, {}).get("enabled", False)
    ]


def is_in_session_backend(backend: dict[str, Any]) -> bool:
    """The teamlead's own subagent executes the run; ai-task launches nothing."""
    return bool(backend.get("in_session", False))


def backend_available(backend: dict[str, Any]) -> bool:
    if is_in_session_backend(backend):
        return True
    return bool(shutil.which(str(backend.get("command", ""))))


def supervision_config(policy: dict[str, Any]) -> dict[str, Any]:
    return policy.get("supervision", {})


EXECUTOR_MODES = ("headless", "in_session")
DEFAULT_EXECUTOR_ASK_ABOVE_TASKS = 3
DEFAULT_IN_SESSION_TIMEOUT_SECONDS = 7200


def executor_config(policy: dict[str, Any]) -> dict[str, Any]:
    config = policy.get("executor", {})
    return config if isinstance(config, dict) else {}


def in_session_timeout_seconds(policy: dict[str, Any] | None) -> int:
    """Seconds an in-session run may wait for worker-done before it is reaped (0 = never)."""
    value = executor_config(policy or {}).get(
        "in_session_timeout_seconds", DEFAULT_IN_SESSION_TIMEOUT_SECONDS
    )
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return DEFAULT_IN_SESSION_TIMEOUT_SECONDS


def in_session_backend_for_host(host: str | None) -> str | None:
    """The in-session backend matching the teamlead host, or None when unknown."""
    return f"{host}_subagent" if host in {"claude", "codex"} else None


def executor_choice(
    policy: dict[str, Any],
    *,
    tasks: int,
    waves: int,
    named: str | None = None,
    no_questions: bool = False,
    host: str | None = None,
    decisions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve current request, persistent project choice, then built-in default.

    An explicit policy default is current project state and beats historical
    journal rows. Only rows explicitly marked scope=project are persistent;
    unscoped legacy rows and engagement overrides never become standing choices.
    Batch counts remain diagnostic. Confirmation requires an explicit opt-in.
    This selects a mode, not a backend/vendor or an access authorization.
    """
    config = executor_config(policy)
    saved = None
    for row in reversed(decisions or []):
        if not isinstance(row, dict) or not isinstance(row.get("signals"), dict):
            continue
        if row["signals"].get("scope") != "project":
            continue
        choice = row.get("choice")
        if choice in {f"executor:{mode}" for mode in EXECUTOR_MODES}:
            saved = row
            break
    if "default" in config:
        default, source = config["default"], "policy"
        if default not in EXECUTOR_MODES:
            die('[executor] default must be "headless" or "in_session"; correct the project setting')
    elif saved:
        default, source = saved["choice"].split(":", 1)[1], "decision"
    else:
        default, source = "headless", "default"
    confirm = config.get("confirm", False)
    if not isinstance(confirm, bool):
        die("[executor] confirm must be true or false")
    try:
        threshold = int(config.get("ask_above_tasks", DEFAULT_EXECUTOR_ASK_ABOVE_TASKS))
    except (TypeError, ValueError):
        threshold = DEFAULT_EXECUTOR_ASK_ABOVE_TASKS
    large = waves > 1 or tasks > threshold
    if named is not None and named not in EXECUTOR_MODES:
        die('named executor must be "headless" or "in_session"')
    mode = named or default
    selection_source = "request" if named else source
    ask = confirm and not named and not no_questions
    backend = in_session_backend_for_host(host) if mode == "in_session" else None
    if ask:
        reason = f"project explicitly enables executor confirmation; recommend {default}"
    elif named:
        reason = "mode named in the current request; standing project choice unchanged"
    else:
        reason = f"{source} choice reused; batch size does not require confirmation"
    if no_questions:
        reason += "; current intent forbids questions"
    return {
        "mode": mode,
        "recommended": default,
        "source": "intent" if no_questions and not named else selection_source,
        "selection_source": selection_source,
        "decision_id": saved.get("id") if saved and selection_source == "decision" else None,
        "scope": "engagement" if named else "project" if source != "default" else "default",
        "confirmation_required": confirm,
        "capability_ready": mode != "in_session" or backend is not None,
        "ask": ask,
        "large_batch": large,
        "ask_above_tasks": threshold,
        "tasks": tasks,
        "waves": waves,
        "in_session_backend": backend,
        "reason": reason,
    }


# Keep the headless JSON schema independent of the host's stop attestations.
WORKER_OUTCOMES = ("success", "failure", "limited")
IN_SESSION_OUTCOMES = (*WORKER_OUTCOMES, "partial")
IN_SESSION_LIMIT_SIGNALS = ("rate_limit", "quota_exhausted")


def awaiting_worker(run: dict[str, Any]) -> bool:
    # A timeout can still receive the original answer. A stopped partial
    # handoff is final even though both states need recovery.
    return run.get("status") in {"running", "paused"} or (
        run.get("status") == "needs_recovery" and not run.get("worker_stopped_at")
    )


def late_worker_activity(run: dict[str, Any], action: str) -> None:
    run["late_worker_activity"] = {"action": action, "at": now()}
    run["worker_ownership_pending"] = True


def worker_activity_view(run: dict[str, Any]) -> dict[str, Any]:
    """The same bounded evidence in both v2 status views."""
    view = {key: run[key] for key in (
        "worker_progress_at", "worker_stopped_at", "limit_signal",
        "late_worker_activity", "worker_ownership_pending",
    ) if key in run}
    if run.get("worker_ownership_pending"):
        view["worker_reconciliation"] = f"ai-task worker-event {run['id']} stopped"
    return view


WORKER_REPORT_SCHEMA_FILE = "worker-done.schema.json"
WORKER_REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["outcome", "final_answer", "note"],
    "properties": {
        "outcome": {
            "type": "string",
            "enum": list(WORKER_OUTCOMES),
            "description": (
                "success: the task is done and its checks pass. failure: the task "
                "is not done, for any reason, a refused or failing command included. "
                "limited: only when the model service itself stopped you with a "
                "usage or rate limit."
            ),
        },
        "final_answer": {
            "type": "string",
            "description": (
                "Markdown report for the reviewer: what changed, which checks ran "
                "and their result, what is left."
            ),
        },
        "note": {
            "type": "string",
            "description": "One short line with the cause of a failure or a limit; empty on success.",
        },
    },
}


def write_worker_report_schema(output_dir: Path) -> Path:
    """Write the worker-done schema next to the run's final answer."""
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / WORKER_REPORT_SCHEMA_FILE
    text = json.dumps(WORKER_REPORT_SCHEMA, indent=2) + "\n"
    if not path.is_file() or path.read_text(encoding="utf-8") != text:
        write_legacy_output(path, text)
    return path


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_home_hook_trust_args(home: Path | None = None) -> list[str]:
    """`-c hooks.state={...}` with the saved trust of `$CODEX_HOME/hooks.json`.

    The worker runs with --ignore-user-config, so Codex loads `$CODEX_HOME/hooks.json`
    but not the trust that `scripts/register-codex-hooks.py` saved in config.toml,
    and skips the hooks as untrusted. Codex reads hooks.state from the -c layer
    too (codex-rs/hooks/src/config_rules.rs), so the worker gets the trust of the
    home hooks file and nothing else of the personal config: no trust for hooks a
    project carries in its own .codex folder, no model, MCP servers or notify.
    No file, no entries, or a broken config: [] and Codex skips the hooks.
    """
    home = home or codex_home()
    try:
        data = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return []
    state = data.get("hooks", {}).get("state", {})
    if not isinstance(state, dict):
        return []
    prefixes = {f"{home / 'hooks.json'}:", f"{home.resolve() / 'hooks.json'}:"}
    entries = []
    for key in sorted(state):
        value = state[key]
        if not isinstance(value, dict) or not any(key.startswith(p) for p in prefixes):
            continue
        fields = []
        if isinstance(value.get("trusted_hash"), str):
            fields.append(f"trusted_hash={json.dumps(value['trusted_hash'])}")
        if isinstance(value.get("enabled"), bool):
            fields.append(f"enabled={'true' if value['enabled'] else 'false'}")
        if fields:
            entries.append(f"{json.dumps(key)}={{{', '.join(fields)}}}")
    if not entries:
        return []
    return ["-c", "hooks.state={" + ", ".join(entries) + "}"]


def codex_project_trust_args(run_cwd: Path) -> list[str]:
    """`-c projects={...}` marking the run directory trusted.

    A Codex worker in workspace-write finds no trust entry for its directory and
    writes `[projects."<repository root>"] trust_level = "trusted"` into the
    personal config.toml, --ignore-user-config or not (thread_processor.rs). Codex
    looks the project up in the merged map, the -c layer included, by the working
    directory first, so this entry gives the same trust without the write.
    """
    key = json.dumps(str(run_cwd.resolve()))
    return ["-c", f'projects={{{key}={{trust_level="trusted"}}}}']


def codex_sandbox_args(run_cwd: Path, stacks: list[str]) -> list[str]:
    """`-c` arguments that fit the workspace-write sandbox to the stacks.

    workspace-write refuses the caches under the home folder (uv, pip, npm,
    DerivedData) and has no network. The worker gets what the Claude worker has:
    caches under `.ai-task/cache/` of the run directory, absolute because Codex
    knows no working directory for an environment value; network only to the
    allowed domains, through the managed proxy that Codex starts when
    `features.network_proxy` carries a domain list and the sandbox allows network
    (codex-rs/core/src/config/network_config.rs); and the writable folders of the
    stacks, with `~` expanded, since Codex takes absolute roots only.
    """
    base = run_cwd.resolve()
    domains = list(CLAUDE_SANDBOX_ALLOWED_DOMAINS)
    roots: list[str] = []
    for stack in stacks:
        extra = sandbox_stack_extra(stack)
        for domain in extra.get("network", {}).get("allowedDomains", []):
            if domain not in domains:
                domains.append(domain)
        for path in extra.get("filesystem", {}).get("allowWrite", []):
            resolved = str(Path(path).expanduser())
            if resolved not in roots:
                roots.append(resolved)
    env = ", ".join(
        f"{name}={json.dumps(str(base / rel))}" for name, rel in CLAUDE_SANDBOX_CACHE_ENV.items()
    )
    allow = ", ".join(f"{json.dumps(domain)}=\"allow\"" for domain in domains)
    args = [
        "-c", "sandbox_workspace_write.network_access=true",
        "-c", f"features.network_proxy={{enabled=true, mode=\"full\", domains={{{allow}}}}}",
        "-c", f"shell_environment_policy.set={{{env}}}",
    ]
    if roots:
        listed = ", ".join(json.dumps(root) for root in roots)
        args.extend(["-c", f"sandbox_workspace_write.writable_roots=[{listed}]"])
    return args


_model_guard: ContextVar[list[int] | None] = ContextVar("model_guard", default=None)


@contextmanager
def without_model_commands() -> Iterator[list[int]]:
    """Count and reject backend dispatch on the synchronous maintenance path."""
    counts = [0]
    token = _model_guard.set(counts)
    try:
        yield counts
        if counts[0]:
            raise LifecycleError("model command attempted during maintenance")
    finally:
        _model_guard.reset(token)


def backend_command(
    backend: dict[str, Any],
    prompt: str,
    *,
    workspace: Path | None = None,
    output_dir: Path | None = None,
    run_cwd: Path | None = None,
) -> list[str]:
    guard = _model_guard.get()
    if guard is not None:
        guard[0] += 1
        raise LifecycleError("no model commands during maintenance")
    command = str(backend.get("command", ""))
    args = [str(arg) for arg in backend.get("args", [])]
    args.extend(str(arg) for arg in backend.get("extra_args", []))
    prompt_arg = str(backend.get("prompt_arg", ""))
    result = [command]
    # Preserve pre-capability Cursor recipes while allowing wrappers/custom CLIs.
    workspace_arg = backend.get("workspace_arg", "--workspace" if command == "cursor-agent" else "")
    target = run_cwd if run_cwd is not None else workspace
    if target is not None and workspace_arg:
        result.extend([str(workspace_arg), str(target)])
    result.extend(args)
    if backend.get("hook_trust_from_home"):
        result.extend(codex_home_hook_trust_args())
    if run_cwd is not None and backend.get("trust_run_directory"):
        result.extend(codex_project_trust_args(run_cwd))
    if run_cwd is not None and backend.get(CODEX_WORKER_SANDBOX_KEY):
        stacks = backend.get(CLAUDE_SANDBOX_STACKS_APPLIED_KEY)
        result.extend(codex_sandbox_args(run_cwd, list(stacks) if isinstance(stacks, list) else []))
    if output_dir is not None and backend.get("output_schema_arg"):
        schema = write_worker_report_schema(output_dir)
        result.extend([str(backend["output_schema_arg"]), str(schema)])
    if output_dir is not None and backend.get("output_last_message_arg"):
        result.extend([str(backend["output_last_message_arg"]), str(output_dir / "final.md")])
    if output_dir is not None and Path(command).name == "devin" and "--export" not in result:
        result.extend(["--export", str(output_dir / "devin-session.json")])
    if prompt_arg:
        result.extend([prompt_arg, prompt])
    elif not backend.get("stdin_prompt", True):
        result.append(prompt)
    return result


def backend_input(backend: dict[str, Any], prompt: str) -> str | None:
    if backend.get("stdin_prompt", True):
        return prompt
    return None


def run_age_seconds(run: dict[str, Any]) -> float | None:
    started = parse_iso8601(str(run.get("started_at") or run.get("created_at")))
    if started is None:
        return None
    return (dt.datetime.now(dt.timezone.utc) - started).total_seconds()



SCOPE_SNAPSHOT_DIR = "tmp/scope-pre"
SCOPE_GUARD_MAX_EDITS = 200
SCOPE_ACK_CHOICE = "scope_ack"

SCOPE_SENSITIVE_FILES = (".gitmodules", ".ai-task/config.toml")
SCOPE_SENSITIVE_GLOBS = (".ai-task/policies/*.toml",)
SENSITIVE_EDITS_CHOICE = "sensitive_file_edits"


def scope_guard_config(policy: dict[str, Any]) -> dict[str, Any]:
    section = policy.get("scope_guard", {})
    return section if isinstance(section, dict) else {}


def scope_guard_enabled(policy: dict[str, Any]) -> bool:
    return bool(scope_guard_config(policy).get("enabled", True))


def scope_guard_mode(policy: dict[str, Any]) -> str:
    mode = str(scope_guard_config(policy).get("mode", "warn")).strip().lower()
    return mode if mode in {"warn", "require_ack"} else "warn"


def scope_guard_task_files(policy: dict[str, Any]) -> list[str]:
    raw = scope_guard_config(policy).get("task_files", ["BACKLOG.md"])
    if not isinstance(raw, list):
        return ["BACKLOG.md"]
    files: list[str] = []
    for item in raw:
        rel = str(item).strip()
        if not rel:
            continue
        path = Path(rel)
        # Policy is operator-owned, but keep snapshots inside the working tree.
        if path.is_absolute() or ".." in path.parts:
            continue
        files.append(rel)
    return files


def sensitive_file_hashes(
    run_cwd: Path,
    files: tuple[str, ...] = SCOPE_SENSITIVE_FILES,
    globs: tuple[str, ...] = SCOPE_SENSITIVE_GLOBS,
) -> dict[str, str]:
    """SHA-256 per existing sensitive control file, keyed by relative path."""
    paths: list[Path] = [run_cwd / rel for rel in files]
    for pattern in globs:
        paths.extend(sorted(run_cwd.glob(pattern)))
    hashes: dict[str, str] = {}
    for path in paths:
        try:
            if not path.is_file():
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            continue
        hashes[path.relative_to(run_cwd).as_posix()] = digest
    return hashes


def capture_scope_snapshot(
    run_dir: Path, run_cwd: Path, policy: dict[str, Any]
) -> dict[str, Any]:
    """Capture configured task files in one content-addressed Git tree.

    Returns the guard manifest stored on the run record: the files configured at
    launch plus the subset that existed and was snapshotted, and the sensitive
    control-file hashes. Best-effort — a snapshot failure falls
    back to the legacy physical copy rather than failing the launch.
    """
    if not scope_guard_enabled(policy):
        return {"files": [], "captured": []}
    files = scope_guard_task_files(policy)
    root = run_dir.parents[2]
    require_workflow_writer(root)
    try:
        from ai_task.run_snapshots import capture_run_snapshot

        snapshot = capture_run_snapshot(root, run_dir.name, run_cwd, files)
        return {
            "snapshot_manifest": (
                Path(".ai-task/runs") / run_dir.name / "input-snapshot.json"
            ).as_posix(),
            "snapshot_tree": snapshot["tree"],
            "files": files,
            "captured": [item["path"] for item in snapshot["entries"]],
            "sensitive": sensitive_file_hashes(run_cwd),
        }
    except LifecycleError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError):
        # Compatibility fallback for a non-Git or temporarily unavailable
        # repository. It remains visible to bounded legacy adoption.
        pass
    require_workflow_writer(root)
    captured: list[str] = []
    for rel in files:
        src = run_cwd / rel
        try:
            if not src.is_file():
                continue
            dest = run_dir / SCOPE_SNAPSHOT_DIR / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            captured.append(rel)
        except OSError:
            continue
    return {
        "snapshot_dir": SCOPE_SNAPSHOT_DIR,
        "files": files,
        "captured": captured,
        "sensitive": sensitive_file_hashes(run_cwd),
    }


def _split_backlog_scope_segments(
    lines: list[str],
) -> tuple[dict[str, str], list[str]]:
    """Split task-file lines into {task_id: block_text} plus non-task lines.

    Same block boundaries as parse_backlog_blocks: a task block runs from its
    checkbox line until the next checkbox line or `## ` section heading. Blank
    lines outside blocks are dropped so whitespace reflow never flags.

    Generated-index awareness: a one-liner index entry
    (``- [x] [ID](backlog/tasks/ID.md) Title``) counts as that task's
    single-line block, so the run's own checkbox flip in the regenerated
    BACKLOG.md stays in scope while a foreign entry change still flags. The
    generated marker line (content hash changes on every regeneration) is
    ignored entirely.
    """
    from ai_task.backlog_store import INDEX_TASK_LINE_RE, is_marker_line

    blocks: dict[str, str] = {}
    other: list[str] = []
    current_id: str | None = None
    current: list[str] = []

    def flush() -> None:
        nonlocal current_id, current
        if current_id is not None:
            blocks[current_id] = "\n".join(current).strip()
        current_id = None
        current = []

    for line in lines:
        match = TASK_RE.match(line)
        if match:
            flush()
            current_id = match.group("id")
            current = [line]
            continue
        index_match = INDEX_TASK_LINE_RE.match(line)
        if index_match:
            flush()
            blocks[index_match.group("id")] = line.rstrip()
            continue
        if is_marker_line(line):
            flush()
            continue
        if line.startswith("## "):
            flush()
            other.append(line.rstrip())
            continue
        if current_id is not None:
            current.append(line)
        elif line.strip():
            other.append(line.rstrip())
    flush()
    return blocks, other


def _clip_scope_detail(text: str, limit: int = 160) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _line_count_map(lines: list[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for line in lines:
        counts[line] = counts.get(line, 0) + 1
    return counts


def backlog_out_of_scope_edits(
    pre_text: str, post_text: str, task_id: str, *, path: str = "BACKLOG.md"
) -> list[dict[str, Any]]:
    """Edits outside the run's own task block between two task-file versions.

    In scope (never flagged): any change confined to the `task_id` block — the
    checkbox flip, DOD notes, the block's own lines. Flagged: foreign task
    blocks added/modified/removed, `## ` sections added/removed, and any other
    non-task content change (preamble text). A file with no task blocks (a
    non-backlog task file) therefore flags every changed line.
    """
    if pre_text == post_text:
        return []
    pre_blocks, pre_other = _split_backlog_scope_segments(pre_text.splitlines())
    post_blocks, post_other = _split_backlog_scope_segments(post_text.splitlines())
    edits: list[dict[str, Any]] = []

    def add(kind: str, *, tid: str | None = None, detail: str = "") -> None:
        entry: dict[str, Any] = {"path": path, "kind": kind}
        if tid:
            entry["task_id"] = tid
        if detail:
            entry["detail"] = _clip_scope_detail(detail)
        edits.append(entry)

    def first_line(block: str) -> str:
        return block.splitlines()[0] if block else ""

    for tid, block in post_blocks.items():
        if tid == task_id:
            continue
        pre_block = pre_blocks.get(tid)
        if pre_block is None:
            add("task_added", tid=tid, detail=first_line(block))
        elif pre_block != block:
            add("task_modified", tid=tid, detail=first_line(block))
    for tid, block in pre_blocks.items():
        if tid != task_id and tid not in post_blocks:
            add("task_removed", tid=tid, detail=first_line(block))
    pre_counts = _line_count_map(pre_other)
    post_counts = _line_count_map(post_other)
    for line, count in post_counts.items():
        if count > pre_counts.get(line, 0):
            add(
                "section_added" if line.startswith("## ") else "content_added",
                detail=line,
            )
    for line, count in pre_counts.items():
        if count > post_counts.get(line, 0):
            add(
                "section_removed" if line.startswith("## ") else "content_removed",
                detail=line,
            )
    return edits


def sensitive_file_edits_between(
    pre_hashes: dict[str, Any], post_hashes: dict[str, str]
) -> list[dict[str, Any]]:
    """Changed/added/removed sensitive control files between launch and finalize."""
    edits: list[dict[str, Any]] = []
    for rel, digest in post_hashes.items():
        pre = pre_hashes.get(rel)
        if pre is None:
            edits.append({"path": rel, "kind": "file_added"})
        elif str(pre) != digest:
            edits.append({"path": rel, "kind": "file_modified"})
    for rel in pre_hashes:
        if rel not in post_hashes:
            edits.append({"path": rel, "kind": "file_removed"})
    return sorted(edits, key=lambda edit: str(edit["path"]))


# Persistent policy-hash baseline. The in-run
# sensitive watch above only sees edits between launch and finalize; a policy
# edited *between* runs (merged PR, manual agent session) is loaded silently at
# the next run/verify with nothing to diff against. The baseline at
# .ai-task/policy-hashes.json closes that window: written on `init` and
# `policy sync` (the operator's review point), checked at `run` / `verify` /
# `plan --bulk` entry. A mismatch warns loudly naming the drifted files and
# auto-logs a `policy_baseline_drift` decision row (deduped while the drift
# fingerprint is unchanged), but never blocks. Residual: policy stays
# operator-owned — this catches agent/PR drift between syncs, not a malicious
# operator, who can rewrite the baseline file too.
POLICY_BASELINE_FILE = "policy-hashes.json"
POLICY_BASELINE_FILES = (".ai-task/config.toml",)
POLICY_BASELINE_GLOBS = (".ai-task/policies/*.toml",)
POLICY_DRIFT_CHOICE = "policy_baseline_drift"


def policy_baseline_path(root: Path) -> Path:
    return app_path(root) / POLICY_BASELINE_FILE


def policy_baseline_hashes(root: Path) -> dict[str, str]:
    """Hashes of the config-as-code files loaded at run/verify/refresh."""
    return sensitive_file_hashes(
        root, files=POLICY_BASELINE_FILES, globs=POLICY_BASELINE_GLOBS
    )


def read_policy_baseline(root: Path) -> dict[str, str] | None:
    """Stored baseline hashes, or None when absent/unreadable (legacy repo)."""
    try:
        payload = json.loads(policy_baseline_path(root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    hashes = payload.get("hashes") if isinstance(payload, dict) else None
    if not isinstance(hashes, dict):
        return None
    return {str(rel): str(digest) for rel, digest in hashes.items()}


def write_policy_baseline(root: Path) -> dict[str, str]:
    """Record current policy/config hashes as the reviewed baseline."""
    hashes = policy_baseline_hashes(root)
    payload = {"updated_at": now(), "hashes": hashes}
    path = policy_baseline_path(root)
    try:
        _write_json_atomic(path, payload)
    except OSError:
        pass  # best-effort: the check degrades to the missing-baseline notice
    return hashes


def main_tree_tracked_dirty(root: Path) -> set[str]:
    """Tracked-dirty paths on the MAIN working tree via `git status --porcelain`.

    Excludes untracked (`??`) and ignored (`!!`) entries; for a rename
    (`old -> new`) the new path is returned. Uses subprocess directly rather
    than the `git_text` helper, whose `.strip()` on the whole output eats the
    leading space of the first porcelain line (` M f` -> `M f`) and corrupts the
    two-column XY status code.
    """
    completed = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return set()
    dirty: set[str] = set()
    for line in (completed.stdout or "").splitlines():
        if len(line) < 4:
            continue
        if line[:2] in ("??", "!!"):
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"')
        if path:
            dirty.add(path)
    return dirty


def read_detached_exit_status(root: Path, run: dict[str, Any]) -> int | None:
    """Read a detached run's exit-status sidecar, if present.

    The POSIX detached launch wraps the backend in a shell that writes its exit
    code to this sidecar before exiting, so a gone pid guarantees the file is
    already flushed. Returns the integer exit code, or None when the run has no
    sidecar path, the file is missing/unreadable, or its contents are not an
    integer — a genuine kill/crash where the wrapper never got to write it, which
    keeps the needs_recovery fallback.
    """
    rel = run.get("exit_status_path")
    if not rel:
        return None
    path = Path(str(rel))
    path = path if path.is_absolute() else root / path
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def recognized_quota(provider_error: dict[str, Any] | None) -> bool:
    """Whether the recognized provider envelope is a quota exhaustion.

    The typed envelope is authoritative on its own: recognized current nonzero
    quota evidence classifies as a limit even when an existing initialized
    policy predates the ``limit exhausted`` pattern, so no owner-side sync is
    required. Callers keep their own exit and current-attempt gates.
    """
    return bool(provider_error and provider_error.get("kind") == "quota_exhausted")


def detect_limit(log_text: str, backend: dict[str, Any]) -> bool:
    patterns = [
        str(item).lower() for item in backend.get("limit_patterns", LIMIT_WORDS)
    ]
    lowered = log_text.lower()
    return any(pattern in lowered for pattern in patterns)


def detect_blocked(log_text: str, policy: dict[str, Any]) -> bool:
    patterns = [
        str(item).lower()
        for item in supervision_config(policy).get("blocked_patterns", BLOCKED_WORDS)
    ]
    lowered = log_text.lower()
    return any(pattern in lowered for pattern in patterns)


def detect_auth_failure(log_text: str, backend: dict[str, Any]) -> bool:
    """Whether this attempt's output says the backend is unauthenticated.

    Same shape as ``detect_limit`` (substring match, per-backend ``auth_patterns``
    override), different meaning: the backend cannot work on this host at all, so
    the attempt is an operator-configuration fault rather than a task failure.
    Callers gate this on a nonzero-exit attempt — a run that merely *mentions*
    authentication while succeeding is not credential-dead.
    """
    patterns = [str(item).lower() for item in backend.get("auth_patterns", AUTH_WORDS)]
    lowered = log_text.lower()
    return any(pattern in lowered for pattern in patterns)


# the Devin CLI's terminal empty-response envelope, recorded from
# devin 3000.14.30821. On this failure devin exits 1 with exactly this stderr:
#
#   Error: Agent error: The model ended its turn without a response. Send a
#   message to continue.: {
#     "cognition.ai/errorKind": "empty_response",
#     "cognition.ai/retryable": true
#   }
#
# Only a COMPLETE typed envelope counts, and only as the last terminal frame of
# stderr: a truncated or embedded JSON mention, a fenced documentation example,
# or an older empty-response frame superseded by another terminal error is not
# this failure.
_DEVIN_AGENT_ERROR_PREFIX = "Error: Agent error: "
_FENCE_MARKER_RE = re.compile(r"^\s*```")


def _terminal_agent_error_envelope(stderr_text: str) -> dict[str, Any] | None:
    """JSON payload of the last unfenced ``Error:`` frame, or None.

    The Devin CLI prints its terminal agent error as the last stderr frame, so
    an earlier ``Error:`` line — including an older empty_response — is stale
    evidence, and a frame inside a fenced code block is quoted documentation,
    not the process's own report. The frame must carry a complete JSON object
    and be the final stderr content; anything else stays unclassified.
    """
    in_fence = False
    last_error_at = -1
    offset = 0
    for line in stderr_text.splitlines(keepends=True):
        if _FENCE_MARKER_RE.match(line):
            in_fence = not in_fence
        elif not in_fence and line.startswith("Error:"):
            last_error_at = offset
        offset += len(line)
    if last_error_at < 0:
        return None
    tail = stderr_text[last_error_at:]
    line = tail.split("\n", 1)[0]
    if not line.startswith(_DEVIN_AGENT_ERROR_PREFIX):
        return None
    brace = line.find("{")
    if brace < 0:
        return None
    try:
        payload, end = json.JSONDecoder().raw_decode(tail, brace)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or tail[end:].strip():
        return None
    return payload


def detect_provider_error(stderr_text: str, backend: dict[str, Any]) -> dict[str, Any] | None:
    """Bounded provider-error evidence for a nonzero-exit attempt.

    Today this recognizes two envelopes, read from the attempt's stderr only —
    stdout that merely prints a signature is not the provider's terminal
    report:

    - the Devin empty-response envelope above: a devin run can
      end this way before any tool call or after finished edits and tests — an
      absent final message proves nothing about the work in the worktree;
    - the ZCode provider business-error frame below: the
      observed weekly/monthly quota exhaustion arrives as
      ``ProviderBusinessError: [1310][Weekly/Monthly Limit Exhausted...]`` and
      matched no generic limit pattern, so the run previously read as a task
      failure while a useful candidate already existed.

    Returns ``{"kind", "source", ...}`` or None; envelope fields the provider
    does not supply stay absent, and an unknown value stays explicitly unknown
    (never an invented false). Callers gate the call on a nonzero exit and
    keep their own precedence (quota and auth still classify first); provider
    metadata is never a retry or fallback trigger.
    """
    command = Path(str(backend.get("command", ""))).name
    if command == "devin":
        envelope = _terminal_agent_error_envelope(stderr_text)
        if envelope is None or envelope.get("cognition.ai/errorKind") != "empty_response":
            return None
        retryable = envelope.get("cognition.ai/retryable")
        return {
            "kind": "empty_response",
            "retryable": retryable if isinstance(retryable, bool) else None,
            "source": "devin_cli_stderr",
        }
    if command == "zcode":
        return _zcode_provider_error(stderr_text)
    return None


_ZCODE_BUSINESS_ERROR_RE = re.compile(
    r"^ProviderBusinessError: \[([^\]]*)\]\[([^\]]*)\]\[([^\]]*)\]"
)
_ZCODE_QUOTA_MESSAGE_RE = re.compile(r"limit exhausted", re.IGNORECASE)
_ZCODE_RESET_RE = re.compile(
    r"limit will reset at (?P<reset>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})"
    r"(?P<timezone>\s*(?:Z|[+-]\d{2}:?\d{2}))?",
    re.IGNORECASE,
)


def _zcode_provider_error(stderr_text: str) -> dict[str, Any] | None:
    """Structured ZCode business-error evidence from stderr, or None.

    Any well-formed ``ProviderBusinessError`` frame counts as the terminal
    provider report; a message carrying the quota signature classifies as
    ``quota_exhausted``, any other code stays ``provider_business_error`` so
    the original code, message and request id are preserved without claiming
    quota. The reset is recorded only when the message reports one, and its
    timezone is the provider's text — UNKNOWN when absent.
    """
    envelope: dict[str, Any] | None = None
    for line in stderr_text.splitlines():
        match = _ZCODE_BUSINESS_ERROR_RE.match(line)
        if match:
            envelope = {
                "code": match.group(1),
                "message": match.group(2),
                "request_id": match.group(3),
            }
    if envelope is None:
        return None
    reset_match = _ZCODE_RESET_RE.search(envelope["message"])
    if reset_match:
        envelope["reset"] = reset_match.group("reset")
        reported_timezone = (reset_match.group("timezone") or "").strip()
        envelope["reset_timezone"] = reported_timezone or "UNKNOWN"
    kind = (
        "quota_exhausted"
        if _ZCODE_QUOTA_MESSAGE_RE.search(envelope["message"])
        else "provider_business_error"
    )
    return {"kind": kind, **envelope, "source": "zcode_cli_stderr"}


def provider_error_note(
    name: str, provider_error: dict[str, Any], exit_code: int
) -> str:
    """Operator line for a run whose backend died on a provider error envelope."""
    if provider_error.get("kind") == "empty_response":
        retryable = provider_error.get("retryable")
        hint = (
            "retryable"
            if retryable is True
            else "not retryable" if retryable is False else "retryability unknown"
        )
        head = (
            f"provider error on {name}: the model ended its turn without a response "
            f"({provider_error.get('kind')}, {hint}, exit {exit_code}). "
        )
    else:
        # non-empty-response envelopes keep their own evidence in
        # the note. A quota_exhausted envelope normally stops in the
        # quota_blocked branch before reaching this note; the generic shape
        # stays truthful for any other business error and for direct callers.
        head = f"provider error on {name} (exit {exit_code}"
        if provider_error.get("code"):
            head += f", provider code {provider_error['code']}"
        if provider_error.get("message"):
            head += f": {provider_error['message']}"
        head += "). "
    return (
        f"{head}The "
        "attempt may hold usable candidate work: inspect the run logs and "
        "worktree. Keep the checkout and inspect lifecycle status. A retained candidate "
        "still passes the configured verify and independent review before "
        "acceptance; a fresh attempt launches under the owner-chosen model. "
        "No automatic retry or verdict is taken from this."
    )


def backend_auth_fix(backend: dict[str, Any]) -> str:
    """Operator instruction for re-authenticating a backend."""
    hint = str(backend.get("auth_fix", "") or "").strip()
    if hint:
        return hint
    command = str(backend.get("command", "") or "")
    return DEFAULT_AUTH_FIX_HINTS.get(
        command, f"authenticate the `{command or 'backend'}` CLI on this host"
    )


def auth_failure_reason(name: str, backend: dict[str, Any], log_text: str = "") -> str:
    """One actionable line: which backend, what happened, what to do."""
    excerpt = first_auth_error_line(log_text)
    detail = f" ({excerpt})" if excerpt else ""
    return (
        f"{name} is not authenticated on this host{detail}; "
        f"fix: {backend_auth_fix(backend)}"
    )


def first_auth_error_line(log_text: str, limit: int = 160) -> str:
    """First log line that matched an auth pattern, trimmed for operator output."""
    lowered_patterns = [str(item).lower() for item in AUTH_WORDS]
    for line in log_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if any(pattern in lowered for pattern in lowered_patterns):
            return stripped[:limit]
    return ""


def mark_backend_credential_dead(
    state: dict[str, Any],
    name: str,
    backend: dict[str, Any],
    reason: str,
    run_id: str | None = None,
) -> dict[str, Any] | None:
    """Remember that a backend is unusable until an operator authenticates it.

    Separate from ``backend_cooldowns`` on purpose: a cooldown is a
    timer that expires on its own, while a credential failure stays until someone
    logs in. Cleared by a successful attempt on the same backend, or by
    ``ai-task cooldown clear <backend> --force``.
    """
    if not name:
        return None
    entry = {
        "status": "credential_dead",
        "reason": reason,
        "fix": backend_auth_fix(backend),
        "detected_at": now(),
        "run_id": run_id,
    }
    state.setdefault("backend_credentials", {})[name] = entry
    return entry


def backend_credential_dead(state: dict[str, Any], name: str) -> dict[str, Any] | None:
    info = state.get("backend_credentials", {}).get(name)
    if isinstance(info, dict) and info.get("status") == "credential_dead":
        return info
    return None


def clear_backend_credentials(state: dict[str, Any], name: str) -> None:
    state.get("backend_credentials", {}).pop(name, None)


def collect_run_log_paths(
    run: dict[str, Any], root: Path, keys: tuple[str, ...] = ("stdout", "stderr")
) -> list[Path]:
    paths: list[Path] = []
    for key in keys:
        rel = run.get(key)
        if rel:
            path = Path(str(rel))
            paths.append(path if path.is_absolute() else root / path)
    for attempt in run.get("attempts", []):
        for key in keys:
            rel = attempt.get(key)
            if rel:
                path = Path(str(rel))
                paths.append(path if path.is_absolute() else root / path)
    run_dir = run.get("run_dir")
    if run_dir:
        base = root / str(run_dir)
        if base.is_dir():
            for key in keys:
                paths.extend(sorted(base.glob(f"*-{key}.log")))
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved in seen or not path.exists():
            continue
        seen.add(resolved)
        unique.append(path)
    return unique


def read_run_logs(run: dict[str, Any], root: Path, tail_chars: int = 8000) -> str:
    text = ""
    for path in collect_run_log_paths(run, root):
        text += path.read_text(encoding="utf-8", errors="replace")[-tail_chars:]
    return text


def read_run_stderr(run: dict[str, Any], root: Path, tail_chars: int = 8000) -> str:
    """Stderr-only tail of a run's logs.

    The provider terminal envelope is a stderr signal; stdout that merely
    prints the same signature is the attempt's own output, not the provider's
    report. Classifiers of stderr envelopes must never see the merged stream.
    """
    text = ""
    for path in collect_run_log_paths(run, root, keys=("stderr",)):
        text += path.read_text(encoding="utf-8", errors="replace")[-tail_chars:]
    return text


def log_latest_mtime(paths: list[Path]) -> float | None:
    mtimes = [path.stat().st_mtime for path in paths if path.exists()]
    return max(mtimes) if mtimes else None


def parse_iso8601(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def compute_idle_seconds(run: dict[str, Any], root: Path) -> int | None:
    """Seconds since last run log growth, or since start when no logs exist yet."""
    if run.get("status") not in {"running", "paused"}:
        return None
    now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
    paths = collect_run_log_paths(run, root)
    last_mtime = log_latest_mtime(paths)
    if last_mtime is not None:
        return max(0, int(now_ts - last_mtime))
    started = parse_iso8601(str(run.get("started_at") or run.get("created_at")))
    if started is not None:
        return max(0, int(now_ts - started.timestamp()))
    return None


def format_run_activity_line(analysis: dict[str, Any], policy: dict[str, Any]) -> str:
    idle = analysis.get("idle_seconds")
    if idle is None:
        return "activity: no log files yet"
    stall_timeout = int(supervision_config(policy).get("stall_timeout_seconds", 0) or 0)
    minutes, seconds = divmod(int(idle), 60)
    silent = f"silent {minutes}m {seconds}s" if minutes else f"silent {seconds}s"
    signals = analysis.get("signals", [])
    if "stalled" in signals:
        threshold = (
            f" (stall threshold {stall_timeout // 60}m)" if stall_timeout else ""
        )
        return f"activity: {silent}{threshold} — stalled"
    if stall_timeout > 0 and idle < stall_timeout:
        return f"activity: {silent} (stall at {stall_timeout // 60}m)"
    return f"activity: {silent}"


def analyze_supervision(
    run: dict[str, Any],
    root: Path,
    policy: dict[str, Any],
    backends: dict[str, Any],
) -> dict[str, Any]:
    log_text = read_run_logs(run, root)
    backend = backends.get(str(run.get("backend", "")), {})
    signals: list[str] = []
    limit_exit = not backend.get("limit_requires_error") or run.get("exit_code") not in (None, 0)
    # Same stderr boundary as terminal classification: once the
    # provider's typed envelope reports the failure, a limit-looking line in
    # ordinary worker stdout is not a usage-limit signal.
    # Top-level streams belong to the current attempt, including a native
    # continuation. Limit classification reads only those streams:
    # attempts[] and the run-directory glob are history, which stays available
    # to activity/blocked analysis and audit but can never re-block a healthy
    # current attempt or refresh a cooldown from an ended one.
    current_logs = {key: run.get(key) for key in ("stdout", "stderr")}
    stderr_text = read_run_stderr(current_logs, root)
    current_text = read_run_logs(current_logs, root)
    provider_error = detect_provider_error(stderr_text, backend)
    limit_text = stderr_text if provider_error else current_text
    # No active attempt for limit supervision: while a live
    # synchronous controller owns the run and the backend pid is absent or
    # already dead (startup, fallback, post-exit before terminal save), the
    # top-level streams identify an ENDED attempt. Its limit text is that
    # attempt's fact — its owner classifies it at the terminal boundary — and
    # a status sweep must never turn it into a live signal or re-arm a
    # cooldown. Each owner key counts on its own (a dead owner cannot mask a
    # live one), a live backend child keeps genuine current limit detection,
    # and a dead controller restores ordinary recovery and classification.
    controller_live = any(
        isinstance(owner, int) and pid_alive(owner) is True
        for owner in (
            run.get("sync_controller_pid"),
            run.get("native_resume_controller_pid"),
        )
    )
    attempt_live = pid_alive(run.get("pid")) is True
    no_active_attempt = controller_live and not attempt_live
    if limit_text and limit_exit and not no_active_attempt:
        if recognized_quota(provider_error):
            limited = not detect_auth_failure(limit_text, backend)
        else:
            limited = detect_limit(limit_text, backend)
        if limited:
            signals.append("limit")
    if log_text and detect_blocked(log_text, policy):
        signals.append("blocked_on_user")
    idle_seconds = compute_idle_seconds(run, root)
    sup = supervision_config(policy)
    stall_timeout = int(sup.get("stall_timeout_seconds", 0) or 0)
    # Output cadence varies by backend. Require both sustained silence and
    # unconfirmed PID liveness for this signal. The recorded PID may belong
    # to the detached wrapper. A live PID alone cannot prove progress.
    alive = pid_alive(run.get("pid"))
    if (
        stall_timeout > 0
        and run.get("status") in {"running", "paused"}
        and idle_seconds is not None
        and alive is not True
    ):
        started = parse_iso8601(str(run.get("started_at") or run.get("created_at")))
        if started is not None:
            run_seconds = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
            if idle_seconds >= stall_timeout and run_seconds >= stall_timeout:
                signals.append("stalled")
    return {
        "signals": signals,
        "log_bytes": len(log_text),
        "idle_seconds": idle_seconds,
    }


def apply_supervision(
    run: dict[str, Any],
    root: Path,
    policy: dict[str, Any],
    backends: dict[str, Any],
) -> dict[str, Any]:
    analysis = analyze_supervision(run, root, policy, backends)
    run["supervision"] = analysis
    signals = analysis.get("signals", [])
    if "limit" in signals:
        run["status_note"] = "limit detected in logs"
    elif "blocked_on_user" in signals:
        run["status_note"] = "blocked_on_user pattern in logs"
    elif "stalled" in signals:
        run["status_note"] = "stalled: no log growth within stall_timeout_seconds"
    return analysis


@contextmanager
def _backend_logs(
    cwd: Path, stdout_path: Path, stderr_path: Path, stdout: IO[Any] | None, stderr: IO[Any] | None,
    truncate_prepared: bool,
) -> Iterator[tuple[IO[Any], IO[Any]]]:
    # A rejected stream still belongs to the caller. Even close() can write to it.
    out, err = prepare_backend_logs(
        cwd, stdout_path, stderr_path, stdout, stderr, truncate_prepared=truncate_prepared,
    )
    with out, err:
        yield out, err


def wait_subprocess_with_supervision(
    command: list[str],
    *,
    cwd: Path,
    prompt_input: str | None,
    stdout_path: Path,
    stderr_path: Path,
    policy: dict[str, Any],
    stall_timeout: int,
    auto_stop: bool,
    env: dict[str, str] | None = None,
    on_start: Callable[[int], bool | None] | None = None,
    prepared_stdout: IO[Any] | None = None,
    prepared_stderr: IO[Any] | None = None,
    truncate_prepared: bool = False,
) -> subprocess.CompletedProcess[str]:
    with _backend_logs(
        cwd, stdout_path, stderr_path, prepared_stdout, prepared_stderr, truncate_prepared,
    ) as (stdout, stderr):
        process = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.PIPE if prompt_input is not None else None,
            stdout=stdout,
            stderr=stderr,
            text=True,
            env=env,
        )
        if on_start is not None and on_start(process.pid) is False:
            process.kill()
            return subprocess.CompletedProcess(command, process.wait(timeout=5))
        if prompt_input is not None and process.stdin is not None:
            process.stdin.write(prompt_input)
            process.stdin.close()
        poll_interval = _supervision_poll_interval_seconds()
        last_mtime: float | None = None
        last_growth = dt.datetime.now(dt.timezone.utc)
        while True:
            returncode = process.poll()
            if returncode is not None:
                return subprocess.CompletedProcess(command, returncode)
            if stall_timeout > 0:
                mtimes = [stdout_path.stat().st_mtime, stderr_path.stat().st_mtime]
                current = max(mtimes)
                if last_mtime is None or current > last_mtime:
                    last_mtime = current
                    last_growth = dt.datetime.now(dt.timezone.utc)
                elif (
                    dt.datetime.now(dt.timezone.utc) - last_growth
                ).total_seconds() >= stall_timeout:
                    if auto_stop:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                    return subprocess.CompletedProcess(command, 124)
            time.sleep(poll_interval)


def run_attempt_capturing_pid(
    command: list[str],
    *,
    cwd: Path,
    prompt_input: str | None,
    stdout_path: Path,
    stderr_path: Path,
    env: dict[str, str] | None = None,
    on_start: Callable[[int], bool | None] | None = None,
    prepared_stdout: IO[Any] | None = None,
    prepared_stderr: IO[Any] | None = None,
    truncate_prepared: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run a waited backend attempt synchronously while exposing its child pid.

    Mirrors the old ``subprocess.run`` non-stall path but uses ``Popen`` so the
    backend pid can be persisted at launch; the call still blocks
    until the process exits, so behaviour is otherwise unchanged. A caller may
    hand over already-open log streams prepared inside its own guarded
    prelaunch boundary: ownership transfers after pair validation and the
    stream is used verbatim — never closed-and-reopened, so no second open can
    fail after ownership was assumed.
    """
    with _backend_logs(
        cwd, stdout_path, stderr_path, prepared_stdout, prepared_stderr, truncate_prepared,
    ) as (stdout, stderr):
        process = subprocess.Popen(
            command,
            cwd=cwd,
            stdin=subprocess.PIPE if prompt_input is not None else None,
            stdout=stdout,
            stderr=stderr,
            text=True,
            env=env,
        )
        if on_start is not None and on_start(process.pid) is False:
            process.kill()
            return subprocess.CompletedProcess(command, process.wait(timeout=5))
        if prompt_input is not None and process.stdin is not None:
            process.stdin.write(prompt_input)
            process.stdin.close()
        returncode = process.wait()
    return subprocess.CompletedProcess(command, returncode)


# Run statuses that ``wait-runs`` keeps polling on. ``waiting_quota`` is an active
# *wait* state: with --resume-on-quota the run is still in flight and
# will be re-launched after the window resets; without it the caller still waits.
def quota_resume_attempts_used(run: dict[str, Any]) -> int:
    return int(run.get("resume_attempts", 0) or 0)


def build_resume_receipt(
    run: dict[str, Any],
    task: Task,
    *,
    reason: str,
    resume_after: str | None,
    quota_window: str | None,
    attempts_remaining: int,
    files_changed: bool,
    diff_summary: str,
) -> dict[str, Any]:
    """Compact, human-auditable record of why a paused run may be re-tried.

    Captures what task was in flight, why it paused, whether files changed in the
    worktree, how many auto-resume attempts remain, and the justification for
    another Claude attempt — written into the run record so the decision is visible
    in the stored receipt. To inspect retry timing, use ``status --json --current-attempt``
    for resume_after, quota_window and resume_attempts_remaining.
    """
    justification = (
        "same packet + worktree, lease retained; quota/limit is a transient wait, "
        f"not a code defect; {attempts_remaining} auto-resume attempt(s) remain"
    )
    if attempts_remaining <= 0:
        justification = (
            "auto-resume budget exhausted; leaving waiting_quota for operator review "
            "(raise resume_max_attempts, wait, or allow a non-Claude fallback)"
        )
    return {
        "recorded_at": now(),
        "task_id": task.id,
        "task_title": task.title,
        "reason": reason,
        "paused_status": run.get("status"),
        "resume_after": resume_after,
        "quota_window": quota_window,
        "attempts_remaining": max(0, attempts_remaining),
        "files_changed": files_changed,
        "diff_summary_head": (
            diff_summary.splitlines()[0] if diff_summary else "(no diff)"
        ),
        "justification": justification,
    }


def append_run_log_note(root: Path, run: dict[str, Any], message: str) -> None:
    """Append a one-line operational note to the run's stdout log (best-effort)."""
    rel = run.get("stdout")
    if not rel:
        return
    path = Path(str(rel))
    target = path if path.is_absolute() else root / path
    try:
        with open_legacy_output(target, append=True) as handle:
            handle.write(f"\n[ai-task {now()}] {message}\n")
    except (OSError, LifecycleError):
        pass


# Statuses ``wait-runs`` keeps polling. ``waiting_quota`` is an active *wait* state:
# the run paused on quota/limit and (with --resume-on-quota) will be
# re-launched after the window resets — so wait-runs keeps waiting rather than
# treating it as inactive/failed.
ACTIVE_WAIT_RUN_STATUSES = frozenset({"running", "paused", "waiting_quota"})


def wait_run_row(run: dict[str, Any]) -> dict[str, Any]:
    row = {
        "id": run.get("id"),
        "task_id": run.get("task_id"),
        "status": run.get("status"),
        "signals": list(run.get("signals", [])),
        "status_note": run.get("status_note"),
    }
    if run.get("status") == "waiting_quota":
        row["resume_after"] = run.get("resume_after")
        row["quota_window"] = run.get("quota_window")
        row["resume_attempts_remaining"] = run.get("resume_attempts_remaining")
    if run.get("worktree_path"):
        row["worktree_path"] = run.get("worktree_path")
    return row


def wait_run_rows(
    snapshot: dict[str, Any], run_ids: list[str]
) -> tuple[list[dict[str, Any]], list[str]]:
    by_id = {
        str(run.get("id")): run
        for run in snapshot.get("runs", [])
        if run.get("id") is not None
    }
    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for run_id in run_ids:
        run = by_id.get(run_id)
        if run is None:
            missing.append(run_id)
            continue
        rows.append(wait_run_row(run))
    return rows, missing


def emit_wait_runs_json(
    *, ok: bool, rows: list[dict[str, Any]], missing: list[str], timeout: bool
) -> None:
    print(
        json.dumps(
            {
                "ok": ok,
                "runs": rows,
                "missing": missing,
                "timeout": timeout,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def print_wait_run_rows(rows: list[dict[str, Any]]) -> None:
    for row in rows:
        signals = row.get("signals", [])
        signal_text = ",".join(signals) if signals else "-"
        parts = [
            str(row.get("id")),
            f"task_id={row.get('task_id')}",
            f"status={row.get('status')}",
            f"signals={signal_text}",
            f"status_note={row.get('status_note') or '-'}",
        ]
        if row.get("worktree_path"):
            parts.append(f"worktree_path={row.get('worktree_path')}")
        print("  ".join(parts))


def _waiting_quota_task(state: dict[str, Any], run: dict[str, Any]) -> Task:
    """A minimal Task for receipt-building from a run record (id/title only)."""
    return Task(
        id=str(run.get("task_id", "")),
        title=str(run.get("task_title", "")),
        status=" ",
        phase="",
        index=0,
        block="",
        priority="",
        size="",
        depends_on=(),
        agent="",
    )


GIT_HISTORY_COMMITS = 200


def git_tracked_files(root: Path) -> list[str]:
    """Tracked file paths for hint-to-file mapping; empty outside git repos."""
    code, output = git_text(root, "ls-files")
    if code != 0 or not output:
        return []
    return [
        line.strip().replace("\\", "/") for line in output.splitlines() if line.strip()
    ]


def git_recent_commit_files(
    root: Path, limit: int = GIT_HISTORY_COMMITS
) -> list[tuple[str, list[str]]]:
    """Recent history as (subject, changed files); empty outside git repos."""
    code, output = git_text(
        root, "log", f"-{limit}", "--no-merges", "--name-only", "--format=%x1e%s"
    )
    if code != 0 or not output:
        return []
    commits: list[tuple[str, list[str]]] = []
    for chunk in output.split("\x1e"):
        lines = [line.strip() for line in chunk.strip().splitlines()]
        if not lines or not lines[0]:
            continue
        commits.append((lines[0], [line for line in lines[1:] if line]))
    return commits


def enrich_signals_with_predictions(
    root: Path,
    tasks: list[Task],
    signals: dict[str, dict[str, Any]],
) -> None:
    """Attach predicted touched-file sets to scope signals.

    When a task has no explicit path tokens but predictions found concrete
    targets (component hints, git history), the task is no longer treated as
    broad-scope: the old planner serialized exactly these tasks.
    """
    tracked = git_tracked_files(root)
    history = git_recent_commit_files(root)
    for task in tasks:
        sig = signals[task.id]
        body = task_block_body(task)
        prediction = predict_task_files(body, tracked_files=tracked, history=history)
        sig["predicted_files"] = prediction["predicted_files"]
        sig["file_prediction"] = prediction["sources"]
        sig["component_hints"] = prediction["component_hints"]
        if (
            sig.get("scope_broad")
            and prediction["predicted_files"]
            and not broad_scope_words_present(body)
        ):
            sig["scope_broad"] = False
            sig["scope_inferred"] = "predicted files narrow the scope"


def find_run(state: dict[str, Any], run_id: str) -> dict[str, Any]:
    runs = state.get("runs", {})
    if run_id not in runs:
        die(f"run not found: {run_id}")
    return runs[run_id]


def collect_git_diff_summary(cwd: Path) -> str:
    """Working tree, staged, and untracked paths (untracked are omitted by plain git diff)."""
    sections: list[str] = []
    for label, cmd in (
        ("Working tree", ["git", "diff", "--stat"]),
        ("Staged", ["git", "diff", "--cached", "--stat"]),
    ):
        completed = subprocess.run(
            cmd, cwd=cwd, text=True, capture_output=True, check=False
        )
        body = (completed.stdout or "").strip()
        if body:
            sections.append(f"{label}:\n{body}")
    untracked = subprocess.run(
        ["git", "ls-files", "--others", "--exclude-standard"],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=False,
    )
    other = (untracked.stdout or "").strip()
    if other:
        sections.append("Untracked:\n" + other)
    return "\n\n".join(sections) if sections else "(no diff)"


# Orchestration phases that have a CLI entry point and run AFTER the implement
# run against an existing run record. The run's own wall-clock is
# the implement phase; these are the overhead on top of it.
ORCHESTRATION_PHASES = ("verify", "review", "verdict")


def record_phase_timing(
    run: dict[str, Any],
    phase: str,
    started: str,
    provenance: dict[str, str] | None = None,
) -> None:
    """Accumulate per-phase timing onto ``run["phase_timing"][phase]``.

    Each phase command (verify/review/verdict) runs AFTER the implement run, so
    its elapsed wall-clock is pure orchestration overhead. ``started`` is the
    ISO stamp captured when the command began; the finish stamp is ``now()``.

    Repeats (a rework loop re-runs verify/review) ACCUMULATE: ``elapsed_seconds``
    sums across invocations and ``runs`` counts them, so a task that needed three
    review rounds shows its true total orchestration cost rather than the last
    round only. ``first_started_at`` / ``last_finished_at`` bracket the span.
    Additive: legacy runs without ``phase_timing`` simply gain the dict.
    """
    finished = now()
    start_dt = parse_iso8601(started)
    finish_dt = parse_iso8601(finished)
    elapsed = (
        max(0.0, (finish_dt - start_dt).total_seconds())
        if start_dt is not None and finish_dt is not None
        else 0.0
    )
    timing = run.setdefault("phase_timing", {})
    if not isinstance(timing, dict):
        timing = {}
        run["phase_timing"] = timing
    cell = timing.get(phase)
    if not isinstance(cell, dict):
        cell = {"elapsed_seconds": 0.0, "runs": 0, "first_started_at": started}
        timing[phase] = cell
    cell["intervals_partial"] = bool(cell.get("intervals_partial")) or (
        len(cell.get("intervals", [])) < int(cell.get("runs", 0))
        or (bool(cell.get("elapsed_seconds")) and not cell.get("intervals"))
    )
    cell["elapsed_seconds"] = round(
        float(cell.get("elapsed_seconds", 0.0)) + elapsed, 3
    )
    cell["runs"] = int(cell.get("runs", 0)) + 1
    cell.setdefault("first_started_at", started)
    cell["last_finished_at"] = finished
    # Keep exact invocation intervals for overlap-safe engagement measurement.
    # The accumulated fields above retain their existing command-time contract.
    if start_dt is not None and finish_dt is not None and finish_dt >= start_dt:
        entry = {"started_at": started, "finished_at": finished}
        if provenance:
            bounded = {
                key: str(value)
                for key, value in provenance.items()
                if key in _PHASE_PROVENANCE_FIELDS and value is not None
            }
            if bounded:
                entry["provenance"] = bounded
        cell.setdefault("intervals", []).append(entry)
    else:
        cell["intervals_partial"] = True


def phase_overhead_components(
    runs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Sum implement + per-phase orchestration elapsed across ``runs``.

    Returns ``{"implement_seconds", "phases": {phase: {seconds, runs_present}},
    "any_timing": bool}``. ``implement_seconds`` is the summed run wall-clock
    (the implement phase). Each orchestration phase carries its summed elapsed
    and how many runs in the window recorded that phase — so a phase that never
    ran (or predates the field) is distinguishable from one measured as 0.
    """
    implement = 0.0
    phases: dict[str, dict[str, Any]] = {
        phase: {"seconds": 0.0, "runs_present": 0} for phase in ORCHESTRATION_PHASES
    }
    any_timing = False
    for run in runs:
        if not isinstance(run, dict):
            continue
        elapsed = run_elapsed_seconds(run)
        if elapsed is not None:
            implement += elapsed
        timing = run.get("phase_timing")
        if not isinstance(timing, dict):
            continue
        for phase in ORCHESTRATION_PHASES:
            cell = timing.get(phase)
            if not isinstance(cell, dict):
                continue
            seconds = cell.get("elapsed_seconds")
            if not isinstance(seconds, (int, float)):
                continue
            phases[phase]["seconds"] += float(seconds)
            phases[phase]["runs_present"] += 1
            any_timing = True
    return {
        "implement_seconds": round(implement, 3),
        "phases": phases,
        "any_timing": any_timing,
    }


def post_worker_timing(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Calendar time after worker completion, without claiming active review."""
    elapsed = 0.0
    outside_cli = 0.0
    measured = 0
    missing = 0
    partial = False
    for run in runs:
        try:
            start = parse_iso_timestamp(run["finished_at"])
            end = parse_iso_timestamp(run.get("completed_at") or run["verdict_at"])
        except (KeyError, ValueError, TypeError, AttributeError):
            missing += 1
            continue
        seconds = (end - start).total_seconds()
        if seconds < 0:
            missing += 1
            continue
        measured += 1
        elapsed += seconds
        partial |= not bool(run.get("completed_at"))
        timing = run.get("phase_timing")
        cli = 0.0
        for phase in ORCHESTRATION_PHASES:
            cell = timing.get(phase) if isinstance(timing, dict) else None
            value = cell.get("elapsed_seconds") if isinstance(cell, dict) else None
            if not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                partial = True
                continue
            cli += value
        if cli > seconds:
            partial = True
        outside_cli += max(0.0, seconds - cli)
    return {
        "elapsed_seconds": round(elapsed, 3) if measured or not runs else None,
        "outside_cli_seconds": round(outside_cli, 3) if measured or not runs else None,
        "runs_measured": measured, "runs_unmeasured": missing,
        "partial": partial or bool(missing),
        "basis": "sum of per-attempt calendar intervals; includes external review, documentation and waits; overlapping runs are not de-duplicated",
        "activity_attribution": "unmeasured",
    }


def overhead_ratio_cell(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Preserve the command-time ratio and expose its incomplete coverage.

    review measures packet creation; external review is outside the CLI timer.
    Post-worker calendar time is reported separately and is not active work time.
    """
    comp = phase_overhead_components(runs)
    if not comp["any_timing"]:
        return {
            "unmeasured": "no phase timing (verify/review/verdict elapsed not recorded)",
            "post_worker": post_worker_timing(runs),
        }
    implement = float(comp["implement_seconds"])
    components: dict[str, Any] = {}
    orchestration = 0.0
    partial = False
    for phase in ORCHESTRATION_PHASES:
        cell = comp["phases"][phase]
        if cell["runs_present"] == 0:
            components[phase] = {"unmeasured": "phase never timed in window"}
            partial = True
            continue
        seconds = round(float(cell["seconds"]), 3)
        components[phase] = {"seconds": seconds, "runs_present": cell["runs_present"]}
        orchestration += float(cell["seconds"])
    result: dict[str, Any] = {
        "implement_seconds": round(implement, 3),
        "orchestration_seconds": round(orchestration, 3),
        "components": components,
        # review times packet creation; the external review itself is not timed.
        "partial": True,
        "command_timing_partial": partial,
        "scope": "cli_commands_only",
        "post_worker": post_worker_timing(runs),
    }
    if implement <= 0:
        result["ratio"] = None
        result["unmeasured"] = "no implement elapsed (run wall-clock missing)"
    else:
        result["ratio"] = round(orchestration / implement, 4)
    return result


PRUNE_STATUSES = frozenset({"done", "dry_run"})


def clear_leases_for_run(state: dict[str, Any], run_id: str) -> None:
    leases = state.setdefault("leases", {})
    for task_id, lease in list(leases.items()):
        if str(lease.get("run_id", "")) == run_id:
            leases.pop(task_id, None)


def _compact_run_timing(run: dict[str, Any], run_id: str) -> dict[str, Any]:
    record: dict[str, Any] = {"id": run_id}
    for key in (
        "task_id",
        "status",
        "verdict",
        "verdict_at",
        "created_at",
        "started_at",
        "finished_at",
        "completed_at",
        "worker_started_at",
        "worker_result_at",
        "worker_receipt_at",
        "worker_finished_at",
        "worker_timing_version",
        "in_session",
        "quota_blocked_reason",
        "exit_code",
        "verify_profile",
    ):
        if run.get(key) is not None:
            record[key] = run[key]
    accepted_commit = run.get("accepted_commit")
    if isinstance(accepted_commit, dict):
        record["accepted_commit"] = {
            key: accepted_commit[key]
            for key in ("sha", "committed_at", "first_started_at", "calendar_seconds")
            if key in accepted_commit
        }
    accepted_timing = run.get("accepted_timing")
    if isinstance(accepted_timing, dict):
        record["accepted_timing"] = {
            key: copy.deepcopy(accepted_timing[key])
            for key in (
                "sha",
                "run_ids",
                "calendar_seconds",
                "stage_calendar_seconds",
                "workers",
                "review_sessions",
                "verify_recorded_command_seconds",
                "verify_attempts",
                "worker_local_checks",
                "covered_seconds",
                "overlap_seconds",
                "uncovered_seconds",
                "uncovered_classification",
                "missing_evidence",
                "wave_gate_timing",
                "delivery_followup",
            )
            if key in accepted_timing
        }
    attempts = run.get("attempts")
    if isinstance(attempts, list):
        record["attempts"] = [
            {
                key: item[key]
                for key in ("started_at", "finished_at", "resumed")
                if key in item
            }
            for item in attempts
            if isinstance(item, dict)
        ]
    review_sessions = run.get("review_sessions")
    if isinstance(review_sessions, dict):
        record["review_sessions"] = {
            session_id: {
                key: entry[key]
                for key in (
                    "started_at",
                    "finished_at",
                    "status",
                    "revision",
                    "source",
                )
                if key in entry
            }
            for session_id, entry in review_sessions.items()
            if isinstance(entry, dict)
        }
    phase_timing = run.get("phase_timing")
    if isinstance(phase_timing, dict):
        phases: dict[str, Any] = {}
        for phase, cell in phase_timing.items():
            if not isinstance(cell, dict):
                continue
            compact = {
                key: cell[key]
                for key in (
                    "elapsed_seconds",
                    "runs",
                    "first_started_at",
                    "last_finished_at",
                    "intervals_partial",
                )
                if key in cell
            }
            intervals = []
            for item in cell.get("intervals") or []:
                if not isinstance(item, dict):
                    continue
                interval = {
                    "started_at": item.get("started_at"),
                    "finished_at": item.get("finished_at"),
                }
                provenance = item.get("provenance")
                if isinstance(provenance, dict):
                    bounded = {
                        key: str(value)
                        for key, value in provenance.items()
                        if key in _PHASE_PROVENANCE_FIELDS and value is not None
                    }
                    if bounded:
                        interval["provenance"] = bounded
                intervals.append(interval)
            if intervals or "intervals" in cell:
                compact["intervals"] = intervals
            phases[phase] = compact
        if phases:
            record["phase_timing"] = phases
    events = run.get("delivery_events")
    if isinstance(events, dict):
        projected_events = {}
        for key, event in events.items():
            if not isinstance(event, dict):
                continue
            projected = {
                field: event[field]
                for field in (
                    "kind",
                    "event_id",
                    "action",
                    "at",
                    "sha",
                    "started_at",
                    "finished_at",
                    "outcome",
                    "exit_code",
                    "command_hash",
                    "classification",
                    # the compact proof keeps the evidence contract of
                    # an evidence-bearing check: what was retained, the tested
                    # revision and the honest raw-output availability.
                    "output_log",
                    "output_retained",
                    "output_expired",
                    "tail_lines",
                    "candidate_sha",
                    "candidate_dirty",
                    "candidate_dirty_after",
                    "candidate_drifted",
                    "execution_cwd",
                )
                if field in event
            }
            contract = event.get("contract")
            if isinstance(contract, dict):
                projected["contract"] = {
                    field: copy.deepcopy(contract[field])
                    for field in _WORKER_CHECK_CONTRACT_FIELDS
                    if field in contract
                }
            projected_events[key] = projected
        record["delivery_events"] = projected_events
    observation = run.get("release_observation")
    if isinstance(observation, dict):
        record["release_observation"] = {
            key: observation[key]
            for key in ("mode", "confirmed_at")
            if key in observation
        }
    provider_error = run.get("provider_error")
    if isinstance(provider_error, dict):
        record["provider_error"] = {
            key: provider_error[key]
            for key in ("kind", "retryable", "source", "exit_code", "stderr")
            if key in provider_error
        }
    return record


def remove_run_artifacts(
    root: Path,
    state: dict[str, Any],
    run_id: str,
    *,
    preserve_timing: bool = False,
) -> dict[str, Any] | None:
    require_legacy(root)
    run = state.get("runs", {}).get(run_id)
    if not run:
        return None
    run_dir_rel = str(run.get("run_dir", "") or "")
    if run_dir_rel:
        from ai_task.artifacts import _safe_path

        if (
            not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id)
            or run_dir_rel != f".ai-task/runs/{run_id}"
        ):
            raise ValueError("whole-run removal requires its exact managed run directory")
        run_dir = _safe_path(root, run_dir_rel)
        if run_dir.is_dir():
            shutil.rmtree(run_dir)
        elif run_dir.exists():
            raise ValueError("whole-run removal requires a real directory")
    state["runs"].pop(run_id)
    if preserve_timing:
        compact = _compact_run_timing(run, run_id)
        # removing the run removes its raw check logs with it. The
        # compact proof keeps the attribution and states the raw output's
        # expiry explicitly instead of silently claiming retained output.
        events = compact.get("delivery_events")
        if isinstance(events, dict):
            for event in events.values():
                if (
                    isinstance(event, dict)
                    and event.get("output_retained")
                    and event.get("output_log")
                ):
                    event["output_expired"] = True
        state.setdefault("run_timing", {})[run_id] = compact
    clear_leases_for_run(state, run_id)
    remove_review_run(state, run_id)
    try:
        from ai_task.run_snapshots import delete_run_snapshot_ref

        delete_run_snapshot_ref(root, run_id)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Explicit whole-run prune may leave a private ref for later repair;
        # never broaden prune into forced Git metadata deletion.
        pass
    return run


def heal_stale_worktree_record(root: Path, run: dict[str, Any]) -> bool:
    """Clear worktree fields when the directory they name is gone.

    Returns True when the record was healed. The clearing itself is delegated
    to `remove_run_worktree`, whose missing-path branch already does exactly
    this - but only after the existence check here, because that function
    removes a worktree that IS there. Nothing else clears the field, so a
    worktree removed by any route the tool did not take (an operator's own
    `git worktree remove`, a deleted checkout, a moved repo) leaves a record
    that `select_prune_run_ids` refuses forever.
    """
    rel = str(run.get("worktree_path", "") or "")
    if not rel or (root / rel).exists():
        return False
    remove_run_worktree(root, run)
    return True


def select_prune_run_ids(
    state: dict[str, Any],
    *,
    root: Path,
    run_id: str | None,
    older_than: dt.timedelta | None,
    keep_last: int | None,
    include_failed: bool,
) -> tuple[list[str], list[str], list[str]]:
    """Ids to prune, ids skipped for a live worktree, ids whose record healed."""
    statuses = set(PRUNE_STATUSES)
    if include_failed:
        statuses.add("failed")
    runs = state.get("runs", {})
    eligible = [rid for rid, run in runs.items() if run.get("status") in statuses]
    # Heal before filtering, so the worktree question below is about a real
    # directory rather than a leftover field. Scoped to prunable statuses:
    # a live run's cwd must not be re-pointed underneath it.
    healed = [rid for rid in eligible if heal_stale_worktree_record(root, runs[rid])]
    skipped_worktrees: list[str] = []
    if run_id:
        if run_id not in runs:
            die(f"run not found: {run_id}")
        if runs[run_id].get("status") not in statuses:
            die(
                f"run {run_id} has status {runs[run_id].get('status')}; "
                f"prune only supports {sorted(statuses)}"
            )
        eligible = [run_id]
    if older_than is not None:
        cutoff = dt.datetime.now(dt.timezone.utc) - older_than
        eligible = [
            rid
            for rid in eligible
            if (ref := run_reference_time(runs[rid])) is not None and ref < cutoff
        ]
    if keep_last is not None:
        if keep_last < 0:
            die("--keep-last must be zero or positive")
        if keep_last > 0:
            by_task: dict[str, list[tuple[dt.datetime, str]]] = {}
            min_time = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
            for rid in eligible:
                task_id = str(runs[rid].get("task_id", ""))
                ref = run_reference_time(runs[rid]) or min_time
                by_task.setdefault(task_id, []).append((ref, rid))
            keep_ids: set[str] = set()
            for items in by_task.values():
                items.sort(key=lambda item: item[0], reverse=True)
                for _, rid in items[:keep_last]:
                    keep_ids.add(rid)
            eligible = [rid for rid in eligible if rid not in keep_ids]
    for rid in list(eligible):
        if runs[rid].get("worktree_path"):
            skipped_worktrees.append(rid)
    eligible = [rid for rid in eligible if rid not in skipped_worktrees]
    return sorted(eligible), sorted(skipped_worktrees), sorted(healed)


def prune_old_cleanup_reports(
    root: Path, *, older_than: dt.timedelta, dry_run: bool
) -> list[str]:
    require_legacy(root)
    cleanup_dir = app_path(root) / "cleanup"
    if not cleanup_dir.is_dir():
        return []
    cutoff = dt.datetime.now(dt.timezone.utc) - older_than
    removed: list[str] = []
    for path in sorted(cleanup_dir.glob("cleanup-*.json")):
        mtime = dt.datetime.fromtimestamp(path.stat().st_mtime, tz=dt.timezone.utc)
        if mtime >= cutoff:
            continue
        rel = str(path.relative_to(root))
        if not dry_run:
            path.unlink(missing_ok=True)
        removed.append(rel)
    return removed
