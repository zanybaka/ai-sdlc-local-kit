"""Current, run-owned Claude launch evidence for optional compact status."""

from __future__ import annotations

import ctypes
import datetime as dt
import hashlib
import json
import mmap
import os
import re
import shutil
import stat
import struct
import sys
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, NamedTuple

from ai_task._shared import now
from ai_task.policy import CLAUDE_HEADLESS_SETTINGS

CLAUDE_ATTEMPT_BINDING = "claude_attempt_binding"
CLAUDE_ATTEMPT_STATUS_LIMIT = 64
_NATIVE_SIZE_LIMIT = 512 * 1024 * 1024
_JOURNAL_PREFIX_BYTES = 64 * 1024
_JOURNAL_PREFIX_LINES = 8
_JOURNAL_IDENTITY_FIELDS = {
    "type",
    "sessionId",
    "cwd",
    "timestamp",
    "uuid",
    "isSidechain",
}
_MACH_O_MAGICS = {
    b"\xca\xfe\xba\xbe",
    b"\xca\xfe\xba\xbf",
    b"\xbe\xba\xfe\xca",
    b"\xbf\xba\xfe\xca",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
}


class _Process(NamedTuple):
    generation: tuple[int, ...]
    parent: int


@lru_cache(maxsize=1)
def _darwin_libproc() -> ctypes.CDLL:
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    lib.proc_pidinfo.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    ]
    lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    lib.proc_listchildpids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    return lib


class ProcessInfoUnavailable(OSError):
    """libproc returned no record. A partial or contradictory record stays an error."""


def _darwin_info(pid: int, flavor: int, size: int) -> bytes:
    result = ctypes.create_string_buffer(size)
    count = _darwin_libproc().proc_pidinfo(pid, flavor, 0, result, size)
    if count == 0:
        raise ProcessInfoUnavailable("process information unavailable")
    if count != size:
        raise OSError("process information unavailable")
    return result.raw


def _process(pid: int) -> _Process:
    if not 0 < pid < 2**31:
        raise ValueError("invalid process id")
    if sys.platform == "darwin":
        # PROC_PIDTBSDINFO / proc_bsdinfo from the macOS SDK. An unfamiliar
        # size, missing birth time, or zombie fails closed.
        data = _darwin_info(pid, 3, 136)
        status, _, actual_pid, parent = struct.unpack_from("=4I", data, 4)
        started = struct.unpack_from("=2Q", data, 120)
        if status in {0, 5} or actual_pid != pid or not started[0]:
            raise OSError("process unavailable")
        return _Process(started, parent)
    proc = Path(f"/proc/{pid}")
    with (proc / "stat").open("rb") as stream:
        fields = stream.read(4096).rsplit(b") ", 1)[-1].split()
    if len(fields) < 20 or fields[0] in {b"Z", b"X", b"x"}:
        raise OSError("process unavailable")
    with Path("/proc/sys/kernel/random/boot_id").open("rb") as stream:
        boot = uuid.UUID(stream.read(37).strip().decode("ascii"))
    return _Process((boot.int, proc.stat().st_ino, int(fields[19])), int(fields[1]))


def _native_child(wrapper: int) -> int:
    if sys.platform == "darwin":
        children = (ctypes.c_int * 2)()
        count = _darwin_libproc().proc_listchildpids(
            wrapper, children, ctypes.sizeof(children)
        )
        if count == 1:
            return int(children[0])
    else:
        with Path(f"/proc/{wrapper}/task/{wrapper}/children").open("rb") as stream:
            children = stream.read(64).split()
        if len(children) == 1:
            return int(children[0])
    raise OSError("native child is missing or ambiguous")


def _file_id(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino]


def _native_files(pid: int) -> tuple[list[int], list[int]]:
    if sys.platform == "darwin":
        path = ctypes.create_string_buffer(4096)
        if _darwin_libproc().proc_pidpath(pid, path, len(path)) <= 0:
            raise OSError("process executable unavailable")
        exe = Path(os.fsdecode(path.value))
        # PROC_PIDVNODEPATHINFO starts with the current directory vnode and
        # its vinfo_stat. Read its kernel device and inode, even after rename.
        vnode = _darwin_info(pid, 9, 2352)
        cwd = list(struct.unpack_from("=I4xQ", vnode))
    else:
        exe = Path(f"/proc/{pid}/exe")
        cwd = _file_id(Path(f"/proc/{pid}/cwd").stat())
    return _file_id(exe.stat()), cwd


def _worktree(cwd: Path) -> list[int]:
    directory = cwd.lstat()
    git = (cwd / ".git").lstat()
    if not stat.S_ISDIR(directory.st_mode) or not (
        stat.S_ISDIR(git.st_mode) or stat.S_ISREG(git.st_mode)
    ):
        raise OSError("worktree identity unavailable")
    return [
        *_file_id(directory),
        getattr(directory, "st_birthtime_ns", 0),
        *_file_id(git),
        getattr(git, "st_birthtime_ns", 0),
        git.st_ctime_ns if stat.S_ISREG(git.st_mode) else 0,
    ]


def _bundled_recipe(command: list[str]) -> bool:
    args = command[:-1]
    if (
        len(args) != 12
        or args[:2] != ["claude", "--model"]
        or args[3] != "--effort"
        or args[5:11]
        != [
            "--print",
            "--permission-mode",
            "auto",
            "--permission-prompts",
            "none",
            "--settings",
        ]
    ):
        return False
    if any(not args[i] or args[i].startswith("-") for i in (2, 4)):
        return False
    settings = json.loads(args[-1])
    if (
        not isinstance(settings, dict)
        or settings.keys() != CLAUDE_HEADLESS_SETTINGS.keys()
    ):
        return False
    # The bundled sandbox may carry stack additions, but the identity adapter
    # requires its existing sandbox and the fixed settings env.
    sandbox = settings["sandbox"]
    baseline = CLAUDE_HEADLESS_SETTINGS["sandbox"]
    return (
        all(
            settings[key] == CLAUDE_HEADLESS_SETTINGS[key]
            for key in ("permissions", "env")
        )
        and isinstance(sandbox, dict)
        and all(
            sandbox.get(key) is baseline[key]
            for key in (
                "enabled",
                "failIfUnavailable",
                "allowUnsandboxedCommands",
            )
        )
    )


def _native_session_executable(path: Path) -> list[int] | None:
    """Read the embedded option declaration only for a platform-native file."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or not 4 <= info.st_size <= _NATIVE_SIZE_LIMIT
        ):
            return None
        magic = handle.read(4)
        accepted = _MACH_O_MAGICS if sys.platform == "darwin" else {b"\x7fELF"}
        if magic not in accepted:
            return None
        with mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as data:
            option = data.find(b"--session-id <uuid>")
            if (
                option < 0
                or data.find(
                    b"Use a specific session ID for the conversation",
                    option,
                    option + 256,
                )
                < 0
            ):
                return None
        return _file_id(info)


def prepare_claude_attempt(
    run: dict[str, Any],
    backend_name: str,
    command: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    detached: bool = False,
) -> list[str]:
    """Give a supported direct launch a fresh session ID before it is published."""
    run.pop(CLAUDE_ATTEMPT_BINDING, None)
    if backend_name != "claude" or sys.platform not in {"darwin", "linux"}:
        return command
    try:
        if not _bundled_recipe(command) or env.get("CLAUDE_CODE_PROJECT_DIR_NAME"):
            return command
        encoded = re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
        if not str(cwd).isascii() or len(encoded) > 200:
            return command
        config = env.get("CLAUDE_CONFIG_DIR")
        config_dir = Path(config) if config else Path(env["HOME"]) / ".claude"
        executable = shutil.which(command[0], path=env.get("PATH", os.defpath))
        if (
            not config_dir.is_absolute()
            or executable is None
            or not Path(executable).is_absolute()
            or cwd.resolve() != cwd
        ):
            return command
        native_path = Path(executable).resolve(strict=True)
        executable_identity = _native_session_executable(native_path)
        if executable_identity is None:
            return command
        session = str(uuid.uuid4())
        journal = config_dir / "projects" / encoded / f"{session}.jsonl"
        try:
            journal.lstat()
        except FileNotFoundError:
            pass
        else:
            return command
        run[CLAUDE_ATTEMPT_BINDING] = {
            "session": session,
            "cwd": str(cwd),
            "worktree": _worktree(cwd),
            "executable": executable_identity,
            "journal": str(journal),
            "detached": detached,
            "prepared_ns": time.time_ns(),
        }
        return [str(native_path), *command[1:-1], "--session-id", session, command[-1]]
    except (OSError, RuntimeError, ValueError, KeyError):
        return command


def bind_claude_process(run: dict[str, Any], pid: int) -> None:
    """Publish this process birth identity in the same state update as its PID."""
    claim = run.get(CLAUDE_ATTEMPT_BINDING)
    if claim is not None:
        try:
            claim["process"] = [claim["session"], pid, now(), *_process(pid).generation]
        except (OSError, ValueError, AttributeError, KeyError):
            pass


def _journal_metadata(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key not in _JOURNAL_IDENTITY_FIELDS:
            continue
        if key in result:
            raise ValueError("ambiguous Claude journal fields")
        result[key] = value
    return result


def _journal_confirms(journal: Path, session: str, cwd: Path, prepared_ns: int) -> bool:
    """Check only the first primary user row in one bounded fresh journal prefix."""
    fd = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        born = getattr(info, "st_birthtime_ns", info.st_mtime_ns)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or min(born, info.st_mtime_ns) < prepared_ns
        ):
            return False
        raw = os.read(fd, _JOURNAL_PREFIX_BYTES)
        start = 0
        for _ in range(_JOURNAL_PREFIX_LINES):
            end = raw.find(b"\n", start)
            if end < 0:
                return False
            row = json.loads(raw[start:end], object_pairs_hook=_journal_metadata)
            start = end + 1
            if not isinstance(row, dict):
                return False
            if row.get("type") != "user":
                continue
            timestamp = dt.datetime.fromisoformat(
                row["timestamp"].replace("Z", "+00:00")
            )
            if timestamp.tzinfo is None:
                return False
            stamp = timestamp.timestamp()
            return (
                row.get("isSidechain") is False
                and row.get("sessionId") == session
                and row.get("cwd") == str(cwd)
                and str(uuid.UUID(row["uuid"])) == row["uuid"]
                # Claude timestamps are rounded to the millisecond.
                and (prepared_ns // 1_000_000) / 1000
                <= stamp
                <= (info.st_mtime_ns + 1_000_000) / 1e9
                and _file_id(journal.lstat()) == _file_id(info)
            )
        return False
    finally:
        os.close(fd)


def claude_attempt_status(
    root: Path, run: dict[str, Any], *, probe: bool
) -> dict[str, Any]:
    """Project only validated identity from an exact, bounded native source."""
    unknown = {
        "status": "unknown",
        "wait": {"status": "unknown", "reason": "no_typed_host_event"},
    }
    if run.get("status") not in {"running", "paused"}:
        return {**unknown, "reason": "inactive_run"}
    if run.get("backend") != "claude" or run.get("in_session"):
        return {**unknown, "reason": "unsupported_backend_or_mode"}
    claim = run.get(CLAUDE_ATTEMPT_BINDING)
    if not isinstance(claim, dict):
        return {**unknown, "reason": "no_owned_launch"}
    if claim.get("quota_generation") != run.get("quota_resume_generation"):
        return {**unknown, "reason": "process_unproven"}
    if not probe:
        return {**unknown, "reason": "status_budget_exhausted"}
    pid = run.get("pid")
    process = claim.get("process")
    if type(pid) is not int or not isinstance(process, list) or len(process) < 4:
        return {**unknown, "reason": "process_unproven"}
    try:
        owner = _process(pid)
        if (
            process[:2] != [claim["session"], pid]
            or list(owner.generation) != process[3:]
        ):
            return {**unknown, "reason": "process_unproven"}
        started_at = dt.datetime.fromisoformat(process[2])
        if started_at.utcoffset() != dt.timedelta(0):
            return {**unknown, "reason": "process_unproven"}
        native_pid = _native_child(pid) if claim["detached"] else pid
        native = _process(native_pid)
        if native_pid != pid and native.parent != pid:
            return {**unknown, "reason": "process_unproven"}
        executable, native_cwd = _native_files(native_pid)
        if executable != claim["executable"]:
            return {**unknown, "reason": "process_unproven"}
        cwd = Path(claim["cwd"])
        expected_cwd = (root / (run.get("worktree_path") or ".")).resolve()
        worktree = _worktree(cwd)
        if (
            cwd != expected_cwd
            or native_cwd != worktree[:2]
            or worktree != claim["worktree"]
        ):
            return {**unknown, "reason": "worktree_unproven"}
        session = str(uuid.UUID(claim["session"], version=4))
        journal = Path(claim["journal"])
        prepared_ns = claim.get("prepared_ns")
        if (
            session != claim["session"]
            or journal.name != f"{session}.jsonl"
            or type(prepared_ns) is not int
            or prepared_ns <= 0
        ):
            return {**unknown, "reason": "session_unproven"}
        try:
            confirmed = _journal_confirms(journal, session, cwd, prepared_ns)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            confirmed = False
        if not confirmed:
            return {**unknown, "reason": "session_unproven"}
        if _process(native_pid) != native or _process(pid) != owner:
            return {**unknown, "reason": "process_unproven"}
    except (OSError, RuntimeError, KeyError, TypeError, ValueError, AttributeError):
        return {**unknown, "reason": "evidence_unavailable"}
    return {
        "status": "proven",
        "provider": "claude",
        "attempt_id": session,
        "session_id": session,
        "cwd": str(cwd),
        "pid": native_pid,
        "started_at": started_at.isoformat(),
        "worktree_identity": hashlib.sha256(
            json.dumps(worktree).encode("ascii")
        ).hexdigest(),
        "wait": unknown["wait"],
    }
