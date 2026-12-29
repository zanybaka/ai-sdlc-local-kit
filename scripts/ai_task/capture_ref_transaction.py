"""Native capture-ref publication and retirement with exact prepared-lock ownership."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

from ai_task.local_storage import (
    open_local_regular_file,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.preservation import _git
from ai_task.project_mode import require_legacy, require_legacy_mode
from ai_task.runs import worktree_operation_timeout
from ai_task.state import _write_json_atomic

_CHECKPOINT = re.compile(r"[0-9a-f]{32}")
_OID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_MAX_RECEIPT = 4 * 1024 * 1024
_CHECKED_STATE: ContextVar[tuple[Path, Callable[[], None]] | None] = ContextVar("checked_capture_state", default=None)


@contextmanager
def _checked_capture_state(root: Path, confirm: Callable[[], None]) -> Iterator[None]:
    """Reuse the bounded ownership read only while its state lock is held."""
    token = _CHECKED_STATE.set((root, confirm))
    try:
        yield
    finally:
        _CHECKED_STATE.reset(token)


def _require_writer(root: Path) -> None:
    checked = _CHECKED_STATE.get()
    if checked is None or checked[0] != root:
        require_legacy(root)
    else:
        require_legacy_mode(root, strict_registration=True)
        checked[1]()


def _journal(root: Path, checkpoint: str, *, publication: bool = False) -> Path:
    if not _CHECKPOINT.fullmatch(checkpoint):
        raise ValueError("invalid capture checkpoint identity")
    folder = root / ".ai-task/cleanup/capture-ref-transactions"
    for path in (folder.parent.parent, folder.parent, folder):
        if os.path.lexists(path) and not stat.S_ISDIR(require_local_metadata(path).st_mode):
            raise ValueError("capture transaction journal is not in local directories")
    suffix = ".publish.json" if publication else ".json"
    return folder / (checkpoint + suffix)


def _fingerprint(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_size,
            info.st_nlink, info.st_mtime_ns, info.st_ctime_ns]


def _capture_family(root: Path, checkpoint: str) -> Path:
    common = root / ".git"
    if Path(os.fsdecode(_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())) != common:
        raise ValueError("capture transaction requires direct common Git storage")
    folder = common / "refs/ai-task/capture" / checkpoint
    for path in (common, folder.parent.parent.parent, folder.parent.parent, folder.parent, folder):
        if not stat.S_ISDIR(require_local_metadata(path).st_mode):
            raise ValueError("capture lock ancestry is not a local Git directory")
    return folder


def _lock_fingerprint(path: Path, *, content: bytes = b"") -> list[int]:
    info = require_local_metadata(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("capture lock is not an owned empty single-link regular file")
    if info.st_size != len(content) or (
        content and read_local_regular_file(path, len(content), expected=info) != content
    ):
        raise ValueError("capture lock contents changed or do not match native preparation")
    return _fingerprint(info)


def _lock_if_present(path: Path) -> list[int] | None:
    try:
        return _lock_fingerprint(path)
    except FileNotFoundError:
        return None


def _packed_source(root: Path) -> list[int] | None:
    path = root / ".git/packed-refs"
    try:
        info = require_local_metadata(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("indirect or nonregular packed-refs storage cannot establish lock ownership")
    return _fingerprint(info)


def _packed_scratch(path: Path) -> list[int | str] | None:
    try:
        info = require_local_metadata(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ValueError("packed-refs.new is a nonregular or foreign staging file")
    digest = hashlib.sha256()
    total = 0
    with open_local_regular_file(path, expected=info) as stream:
        while block := stream.read(1024 * 1024):
            worktree_operation_timeout(bytes_count=len(block), capture_metadata=True)
            total += len(block)
            digest.update(block)
    if total != info.st_size:
        raise ValueError("incomplete packed-refs.new read")
    return [*_fingerprint(info), digest.hexdigest()]


def capture_ref_values(root: Path, checkpoint: str, *, max_entries: int = 100000) -> dict[str, str]:
    prefix = f"refs/ai-task/capture/{checkpoint}/"
    rows = _git(root, "for-each-ref", f"--count={max_entries + 1}",
                "--format=%(refname) %(objectname) %(objecttype) %(symref)", prefix).decode().splitlines()
    if len(rows) > max_entries:
        raise ValueError("capture ref inspection entry bound reached")
    refs = {}
    for line in rows:
        worktree_operation_timeout()
        name, oid, kind, *symbolic = line.split()
        if symbolic or kind != "tree" or not re.fullmatch(re.escape(prefix) + r"[0-9]+", name):
            raise ValueError("capture ref is symbolic, foreign or no longer a tree")
        refs[name] = oid
    return refs


def _commands(checkpoint: str, refs: dict[str, str]) -> bytes:
    prefix = f"refs/ai-task/capture/{checkpoint}/"
    if not refs or any(
        not isinstance(name, str) or not re.fullmatch(re.escape(prefix) + r"[0-9]+", name)
        or not isinstance(oid, str) or not _OID.fullmatch(oid)
        for name, oid in refs.items()
    ):
        raise ValueError("capture transaction contains foreign or invalid refs")
    return b"".join(f"option no-deref\ndelete {name} {oid}\n".encode() for name, oid in refs.items())


def exact_ref_exists(root: Path, ref: str) -> bool:
    from ai_task.profile_queries import consult

    inspection = consult(root, ("show-ref", "--exists", ref), worktree_operation_timeout())
    if inspection is not None:
        code, _ = inspection
        return code == 0
    # for-each-ref omits broken refs and dangling symbolic aliases. The exact
    # existence query must distinguish those from a completed deletion.
    result = subprocess.run(
        ["git", "show-ref", "--exists", ref], cwd=root, capture_output=True,
        timeout=worktree_operation_timeout(), check=False,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"},
    )
    if result.returncode not in {0, 2}:
        raise ValueError("exact ref existence check unavailable; retain and inspect")
    return result.returncode == 0



def capture_pin_name(checkpoint: str) -> str:
    return f"refs/ai-task/capture-recovery/{checkpoint}"


def pin_capture_trees(root: Path, checkpoint: str, refs: dict[str, str]) -> tuple[str, str]:
    # Pin the exact temporary trees until native commit completes, including
    # the case where Git is killed between writing individual loose refs.
    _require_writer(root)
    name = capture_pin_name(checkpoint)
    tree = _git(root, "mktree", "-z", data=_pin_entries(refs)).decode().strip()
    current = capture_pin_value(root, name)
    if current is None:
        _git(root, "update-ref", "--no-deref", name, tree, "0" * len(tree))
    elif current != tree:
        raise ValueError("capture retirement pin differs from the journaled trees")
    return name, tree


def _pin_entries(refs: dict[str, str]) -> bytes:
    return b"".join(
        f"040000 tree {oid}\t{ref.rsplit('/', 1)[1]}\0".encode()
        for ref, oid in sorted(refs.items())
    )


def require_capture_pin(root: Path, checkpoint: str, refs: dict[str, str]) -> tuple[str, str]:
    name = capture_pin_name(checkpoint)
    tree = capture_pin_value(root, name)
    if tree is None or _git(root, "ls-tree", "-z", tree) != _pin_entries(refs):
        raise ValueError("exact aggregate capture pin is missing or changed")
    return name, tree


def capture_pin_value(root: Path, name: str, *, exact_absence: bool = True) -> str | None:
    entries = _git(root, "for-each-ref", "--count=2", "--format=%(refname) %(objectname) %(objecttype) %(symref)", name)
    fields = entries.decode().split()
    if not fields and (not exact_absence or not exact_ref_exists(root, name)):
        return None
    if len(fields) != 3 or fields[0] != name or fields[2] != "tree":
        raise ValueError("capture retirement pin is foreign, symbolic or unresolved")
    return fields[1]



def _fail_native(error) -> None:
    error.seek(0)
    diagnostic = error.read(16384).decode(errors="replace").strip()
    raise ValueError(diagnostic or "native capture ref transaction failed")


def _wait_native_pipe(selector: selectors.BaseSelector, deadline: float, allowance: float) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not selector.select(remaining):
        raise subprocess.TimeoutExpired("git update-ref", allowance)


def _exchange_native(native: subprocess.Popen[bytes], commands: bytes, expected: bytes) -> bool:
    """Send and read the protocol without sharing or blocking on the pipe."""
    allowance = worktree_operation_timeout()
    deadline = time.monotonic() + allowance
    writer, reader = native.stdin.fileno(), native.stdout.fileno()
    with selectors.DefaultSelector() as selector:
        selector.register(writer, selectors.EVENT_WRITE)
        pending = memoryview(commands)
        while pending:
            _wait_native_pipe(selector, deadline, allowance)
            try:
                pending = pending[os.write(writer, pending):]
            except BlockingIOError:
                continue
            except BrokenPipeError:
                return False
        selector.unregister(writer)
        selector.register(reader, selectors.EVENT_READ)
        reply = bytearray()
        while len(reply) < len(expected):
            _wait_native_pipe(selector, deadline, allowance)
            try:
                fragment = os.read(reader, len(expected) - len(reply))
            except BlockingIOError:
                continue
            reply.extend(fragment)
            if not fragment or not expected.startswith(reply):
                return False
    return True


def _join_native(
    native: subprocess.Popen[bytes], signal_group: Callable[[int], None], *, allow_abort: bool,
) -> int:
    native.stdin.close()
    if (exit_code := native.poll()) is not None:
        return exit_code
    if allow_abort:
        # Git may have opened a loose lock before registering it for signal
        # cleanup. Resume it with EOF so native prepare can unwind the lock.
        signal_group(signal.SIGCONT)
        with suppress(subprocess.TimeoutExpired):
            return native.wait(timeout=0.75)
        signal_group(signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            return native.wait(timeout=0.25)
    signal_group(signal.SIGKILL)
    return native.wait(timeout=5)


@contextmanager
def _native_capture_transaction(
    root: Path, commands: bytes, *, clean_abort: Callable[[], None] | None = None,
) -> Iterator[subprocess.Popen[bytes]]:
    with _native_ref_transaction(root, commands, confirm=lambda: _require_writer(root),
                                 clean_abort=clean_abort) as native:
        yield native


@contextmanager
def _native_ref_transaction(
    root: Path, commands: bytes, *, confirm: Callable[[], None],
    reason: str | None = None, clean_abort: Callable[[], None] | None = None,
) -> Iterator[subprocess.Popen[bytes]]:
    from ai_task.writer_barrier import record_git_process, require_git_writer

    v2 = require_git_writer(root)
    worktree_operation_timeout()
    options = ["--create-reflog", "-m", reason] if reason else []
    with tempfile.TemporaryFile() as error, subprocess.Popen(
        ["git", "update-ref", "--stdin", *options], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=error, start_new_session=True, bufsize=0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"},
    ) as native:
        def signal_group(signum: int) -> None:
            if v2 and native.poll() is not None:
                # The PGID can be reused after wait. Retain the uncertain session.
                return
            try:
                os.killpg(native.pid, signum)
            except ProcessLookupError:
                pass
            except PermissionError:
                # Darwin may report EPERM for a group containing only dead
                # children. Preserve the original outcome and join Git itself.
                if native.poll() is None:
                    native.send_signal(signum)

        commit_started = False
        try:
            record_git_process(root, native.pid)
            os.set_blocking(native.stdin.fileno(), False)
            os.set_blocking(native.stdout.fileno(), False)
            if not _exchange_native(native, b"start\n" + commands + b"prepare\n", b"start: ok\nprepare: ok\n"):
                native.wait(timeout=worktree_operation_timeout())
                _fail_native(error)
            # Git waits for the caller to persist the prepared receipt.
            yield native
            confirm()
            worktree_operation_timeout()
            commit_started = True
            if not _exchange_native(native, b"commit\n", b"commit: ok\n"):
                _fail_native(error)
            native.stdin.close()
            if native.wait(timeout=worktree_operation_timeout()):
                _fail_native(error)
        finally:
            try:
                exit_code = _join_native(native, signal_group, allow_abort=not commit_started)
                if exit_code == 0 and not commit_started and clean_abort is not None:
                    clean_abort()
            finally:
                # A reference-transaction hook may have left background children.
                signal_group(signal.SIGKILL)


def _transaction_hook_present(root: Path) -> bool:
    # Git cannot canonicalize /dev/null/reference-transaction. Resolve the
    # configured hook directory first, then test executability as Git does.
    raw = _git(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks")
    directory = Path(os.fsdecode(raw.removesuffix(b"\n")))
    if directory != Path(os.devnull):
        hook = directory / "reference-transaction"
        try:
            hook.stat()
        except FileNotFoundError:
            pass
        else:
            if os.access(hook, os.X_OK):
                return True
    # Also account for Git versions that can register hooks via config.
    configured = subprocess.run(
        ["git", "config", "--get-regexp", r"^hook\..*\.event$", "^reference-transaction$"],
        cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
        timeout=worktree_operation_timeout(),
    )
    return configured.returncode != 1


def require_inactive_transaction_hook(root: Path) -> None:
    if _transaction_hook_present(root):
        raise ValueError("reference-transaction hook present; retain refs for inspection")


def guarded_ref_update(root: Path, commands: bytes, confirm: Callable[[], None]) -> None:
    """Keep the named Git refs locked while confirming external ownership."""
    _require_writer(root)
    if os.name != "posix":
        raise ValueError("prepared ownership verification requires POSIX; retain refs")
    with _native_capture_transaction(root, commands):
        has_hook = _transaction_hook_present(root)
        confirm()
        # A committed hook runs outside our last check and can invalidate
        # the surviving files. Do not bypass repository hooks or send commit.
        if has_hook:
            raise ValueError("reference-transaction hook present; retain refs for inspection")


def delete_capture_refs(
    root: Path, checkpoint: str, refs: dict[str, str], binding: dict, *,
    recovering: bool = False, before_commit: Callable[[], None] | None = None,
) -> None:
    """Journal exact locks while Git can still attest to a successful prepare."""
    _require_writer(root)
    journal = _journal(root, checkpoint)
    if not recovering and os.path.lexists(journal):
        previous = read_capture_transaction(root, checkpoint)
        if not refs and previous["phase"] == "recovered":
            return
        if (
            previous["phase"] != "aborted" or previous["refs"] != refs
            or previous["binding"] != binding or capture_ref_values(root, checkpoint) != refs
            or abandoned_capture_locks(root, checkpoint, previous)
        ):
            raise ValueError("prepared capture transaction remains; inspect with storage capture-refs recover --dry-run")
    if not refs:
        return
    commands = _commands(checkpoint, refs)
    if os.name != "posix" or _git(root, "rev-parse", "--show-ref-format").strip() != b"files":
        if recovering:
            raise ValueError("capture lock recovery requires Git files refs on POSIX")
        if before_commit is not None:
            before_commit()
        _require_writer(root)
        _git(root, "update-ref", "--stdin", data=commands)
        return
    packed_source = _packed_source(root)
    if os.path.lexists(root / ".git/packed-refs.new"):
        raise ValueError("an existing packed-refs.new has no ownership in this native preparation")
    try:
        original_folder = _capture_family(root, checkpoint).lstat()
    except FileNotFoundError:
        # Packed-only refs may not have a loose namespace directory yet.
        # The native prepare will create one before we record its lock paths.
        original_folder = None
    receipt = None

    def clean_abort() -> None:
        if not recovering and receipt is not None:
            # Keep the pin and prepared identity until the next bounded pass.
            with suppress(ValueError, TypeError, OSError):
                if read_capture_transaction(root, checkpoint) == receipt:
                    _write_json_atomic(journal, {**receipt, "phase": "aborted"})

    with _native_capture_transaction(root, commands, clean_abort=clean_abort) as native:
        if recovering:
            require_inactive_transaction_hook(root)
        if capture_ref_values(root, checkpoint) != refs:
            raise ValueError("capture refs changed during native preparation")
        folder = _capture_family(root, checkpoint)
        prepared_folder = folder.lstat()
        if original_folder is not None and (original_folder.st_dev, original_folder.st_ino) != (
            prepared_folder.st_dev, prepared_folder.st_ino,
        ):
            raise ValueError("native capture lock directory changed")
        locks = {}
        for name in refs:
            worktree_operation_timeout()
            lock = name.rsplit("/", 1)[1] + ".lock"
            locks[lock] = _lock_fingerprint(folder / lock)
        if native.poll() is not None:
            raise ValueError("native Git exited after capture prepare")
        if _packed_source(root) != packed_source:
            raise ValueError("packed-refs storage identity changed during native preparation")
        packed_lock = _lock_if_present(root / ".git/packed-refs.lock")
        packed_scratch = _packed_scratch(root / ".git/packed-refs.new")
        if packed_scratch is not None and packed_lock is None:
            raise ValueError("packed-refs.new exists without its native companion lock")
        receipt = {"version": 1, "pid": native.pid, "checkpoint": checkpoint,
                   "binding": binding, "refs": refs, "locks": locks,
                   "packed_source": packed_source, "packed_lock": packed_lock,
                   "packed_scratch": packed_scratch, "phase": "prepared"}
        if len(json.dumps(receipt).encode()) > _MAX_RECEIPT // 2:
            raise ValueError("capture transaction evidence exceeds receipt bound")
        _write_json_atomic(journal, receipt)
        pin, pin_tree = pin_capture_trees(root, checkpoint, refs)
        if before_commit is not None:
            before_commit()
    if recovering:
        receipt["phase"] = "recovered"
        _write_json_atomic(journal, receipt)
    else:
        _git(root, "update-ref", "--no-deref", "-d", pin, pin_tree)
        journal.unlink()


def capture_publication_exists(root: Path, checkpoint: str) -> bool:
    return os.path.lexists(_journal(root, checkpoint, publication=True))


def capture_publication_recovery_reason(checkpoint: str) -> str:
    return (
        "prepared capture publication remains; inspect with storage capture-refs recover"
        f" --checkpoint {checkpoint} --dry-run"
    )


def finish_capture_publication(root: Path, checkpoint: str, receipt: dict) -> None:
    _require_writer(root)
    if read_capture_transaction(root, checkpoint, publication=True) != receipt:
        raise ValueError("numbered capture publication receipt changed")
    _journal(root, checkpoint, publication=True).unlink()


def publish_capture_ref(
    root: Path, checkpoint: str, ref: str, oid: str, binding: dict, *,
    recovering: bool = False,
) -> None:
    """Create exactly one numbered ref after recording native prepare evidence."""
    _require_writer(root)
    refs = {ref: oid}
    _commands(checkpoint, refs)
    journal = _journal(root, checkpoint, publication=True)
    if not recovering and os.path.lexists(journal):
        raise ValueError(capture_publication_recovery_reason(checkpoint))
    if os.path.lexists(_journal(root, checkpoint)):
        raise ValueError("capture has a pending retirement transaction")
    supported = os.name == "posix" and _git(root, "rev-parse", "--show-ref-format").strip() == b"files"
    current = capture_pin_value(root, ref, exact_absence=supported)
    if current is not None:
        if current == oid and not os.path.lexists(root / ".git" / (ref + ".lock")):
            return
        raise ValueError("numbered capture ref or lock already has a different identity")
    commands = f"option no-deref\ncreate {ref} {oid}\n".encode()
    if not supported:
        if recovering:
            raise ValueError("capture lock recovery requires Git files refs on POSIX")
        _require_writer(root)
        _git(root, "update-ref", "--stdin", data=commands)
        if capture_pin_value(root, ref, exact_absence=False) != oid:
            raise ValueError("numbered capture ref did not resolve to the published tree")
        return
    packed_source = _packed_source(root)
    receipt = None

    def clean_abort() -> None:
        if not recovering and receipt is not None:
            with suppress(ValueError, TypeError, OSError):
                if read_capture_transaction(root, checkpoint, publication=True) == receipt:
                    journal.unlink()

    with _native_capture_transaction(root, commands, clean_abort=clean_abort) as native:
        if recovering:
            require_inactive_transaction_hook(root)
        folder = _capture_family(root, checkpoint)
        lock = ref.rsplit("/", 1)[1] + ".lock"
        fingerprint = _lock_fingerprint(folder / lock, content=oid.encode() + b"\n")
        if native.poll() is not None:
            raise ValueError("native Git exited after capture prepare")
        if _packed_source(root) != packed_source:
            raise ValueError("packed-refs storage identity changed during native publication")
        receipt = {"version": 1, "pid": native.pid, "checkpoint": checkpoint,
                   "operation": "publish", "expected": "absent", "binding": binding,
                   "refs": refs, "locks": {lock: fingerprint}, "packed_source": packed_source,
                   "phase": "prepared"}
        _write_json_atomic(journal, receipt)
    if capture_pin_value(root, ref) != oid:
        raise ValueError("numbered capture ref did not resolve to the published tree")
    if not recovering:
        finish_capture_publication(root, checkpoint, receipt)


def read_capture_transaction(root: Path, checkpoint: str, *, publication: bool = False) -> dict:
    try:
        payload = read_local_regular_file(_journal(root, checkpoint, publication=publication), _MAX_RECEIPT)
    except FileNotFoundError as exc:
        raise ValueError("no prepared transaction receipt; legacy or ambiguous locks retained") from exc
    receipt = json.loads(payload)
    if (
        not isinstance(receipt, dict) or receipt.get("version") != 1 or receipt.get("checkpoint") != checkpoint
        or receipt.get("phase") not in {"prepared", "aborted", "recovered"}
        or type(receipt.get("pid")) is not int or not 0 < receipt["pid"] < 2**31
        or not isinstance(receipt.get("refs"), dict) or not isinstance(receipt.get("locks"), dict)
    ):
        raise ValueError("unknown prepared capture transaction receipt")
    _commands(checkpoint, receipt["refs"])
    if publication and (
        receipt.get("operation") != "publish" or receipt.get("expected") != "absent"
        or receipt["phase"] != "prepared" or len(receipt["refs"]) != 1
        or any(receipt.get(field) is not None for field in ("packed_lock", "packed_scratch"))
    ):
        raise ValueError("unknown numbered capture publication receipt")
    fingerprints = [*receipt["locks"].values()]
    for field in ("packed_source", "packed_lock"):
        if receipt.get(field) is not None:
            fingerprints.append(receipt[field])
    scratch = receipt.get("packed_scratch")
    if scratch is not None:
        if not isinstance(scratch, list) or len(scratch) != 9 or not isinstance(scratch[-1], str) or not re.fullmatch(r"[0-9a-f]{64}", scratch[-1]):
            raise ValueError("capture receipt lacks bounded packed-refs.new identity and digest")
        fingerprints.append(scratch[:8])
    if any(not isinstance(items, list) or len(items) != 8 or any(type(item) is not int for item in items)
           for items in fingerprints):
        raise ValueError("capture receipt lacks exact native lock fingerprints")
    if receipt["locks"].keys() != {name.rsplit("/", 1)[1] + ".lock" for name in receipt["refs"]}:
        raise ValueError("capture receipt lock and ref identities disagree")
    return receipt


def abandoned_capture_locks(
    root: Path, checkpoint: str, receipt: dict, *, compare_packed_source: bool = True,
) -> dict[Path, list[int | str]]:
    """Examine the complete selected batch before removing any lock."""
    if os.name != "posix":
        raise ValueError("capture lock recovery requires POSIX")
    for probe in (os.kill, os.killpg):
        try:
            probe(receipt["pid"], 0)
        except OSError as exc:
            if exc.errno != errno.ESRCH:
                raise ValueError("capture transaction process liveness cannot be proved") from exc
        else:
            raise ValueError("capture transaction process is alive or its PID was reused")
    found = {}
    try:
        folder = _capture_family(root, checkpoint)
    except FileNotFoundError:
        folder = None
    if folder is not None:
        with os.scandir(folder) as entries:
            for entry in entries:
                worktree_operation_timeout(1)
                if not entry.name.endswith(".lock"):
                    continue
                if entry.name not in receipt["locks"]:
                    raise ValueError("foreign lock in the selected capture batch")
                path = folder / entry.name
                content = b""
                if receipt.get("operation") == "publish":
                    oid = next(iter(receipt["refs"].values()))
                    content = oid.encode() + b"\n"
                fingerprint = _lock_fingerprint(path, content=content)
                if fingerprint != receipt["locks"][entry.name]:
                    raise ValueError("capture lock identity changed after native preparation")
                found[path] = fingerprint
    source = _packed_source(root)
    if compare_packed_source and source != receipt.get("packed_source"):
        raise ValueError("packed-refs storage changed since native preparation")
    packed = root / ".git/packed-refs.lock"
    scratch = root / ".git/packed-refs.new"
    scratch_fingerprint = _packed_scratch(scratch)
    fingerprint = _lock_if_present(packed)
    if scratch_fingerprint is not None:
        if fingerprint is None or scratch_fingerprint != receipt.get("packed_scratch"):
            raise ValueError("packed-refs.new identity or contents are foreign or changed")
        found[scratch] = scratch_fingerprint
    if fingerprint is not None:
        if fingerprint != receipt.get("packed_lock"):
            raise ValueError("packed-refs lock identity is foreign or changed")
        found[packed] = fingerprint
    return found


def clear_abandoned_capture_locks(selected: dict[Path, list[int | str]]) -> None:
    # The companion packed lock is last. Retain it until the exact loose
    # locks are cleared so an interruption cannot start a competing Git pack.
    for path, fingerprint in selected.items():
        worktree_operation_timeout(1)
        fd = os.open(path.parent, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
        try:
            opened = os.fstat(fd)
            current = path.parent.lstat()
            if (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                raise ValueError("capture lock directory changed during recovery")
            if len(fingerprint) == 9 and _packed_scratch(path) != fingerprint:
                raise ValueError("packed-refs.new identity or contents changed before recovery")
            if _fingerprint(os.stat(path.name, dir_fd=fd, follow_symlinks=False)) != fingerprint[:8]:
                raise ValueError("capture lock identity changed before removal")
            os.unlink(path.name, dir_fd=fd)
        finally:
            os.close(fd)


def mark_capture_transaction_recovered(root: Path, checkpoint: str, receipt: dict) -> None:
    _require_writer(root)
    _write_json_atomic(_journal(root, checkpoint), {**receipt, "phase": "recovered"})
