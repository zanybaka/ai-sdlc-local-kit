"""The installer compares its trusted release before pinning the protected copy.
The launcher must verify that same pin *before* starting the coordinator.
No observation here can establish exclusivity, attest a child or close a lease.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import stat
import struct
import sys
import time
from pathlib import Path

from ai_task import mac_isolation as host
from ai_task import profile_scope as ps
from ai_task import writer_barrier as wb
from ai_task.issuance import _check
from ai_task.local_storage import (
    _fgetattrlist,
    open_local_regular_file,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.project_mode import LifecycleError, _identity
from ai_task.resource_journal import canonical_json

_LAYOUT = re.compile(r"/private/var/aitask-path-[a-f0-9]{16}/private/[a-f0-9]{16}/project")
_CORE = ("bin/git", "bin/ai-task", "scripts/ai-task.py", "scripts/ai_task/mac_isolation.py",
         "scripts/ai_task/profile_volume.py", "scripts/ai_task/mac_coordinator.py",
         "vz-runner", "kernel", "initrd")
_GUEST = ("vz-runner", "kernel", "initrd")
_MARKER = "managed-outputs.v1"
_ROLE = b"ai-task-managed-outputs-v1\n"
_OUTPUT_CORE = (*(name for name in _CORE if name not in _GUEST), _MARKER,
                "scripts/ai_task/profile_worker.py", "scripts/ai_task/profile_commands.py",
                "scripts/ai_task/profile_cli.py", "scripts/ai_task/profile_launch.py",
                "scripts/ai_task/profile_queries.py", "scripts/ai_task/v2_housekeeping.py")


def native_path(root: Path) -> bool:
    """Select the layout only. This never selects a platform or grants access."""
    return _LAYOUT.fullmatch(str(root)) is not None


def _digest(data) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


def _mount(path: Path) -> None:
    # Darwin sys/attr.h: ATTR_VOL_INFO | ATTR_VOL_MOUNTPOINT | ATTR_VOL_MOUNTFLAGS.
    # statvfs.f_flag does not expose MNT_IGNORE_OWNERSHIP on Darwin.
    getter = _fgetattrlist()
    _check(getter is not None, "volume information unavailable")
    request = ctypes.create_string_buffer(struct.pack("=HHIIIII", 5, 0, 0, 0x80005000, 0, 0, 0))
    result = ctypes.create_string_buffer(2048)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _check(getter(fd, request, result, len(result), 0) == 0, "cannot inspect mount")
        length, offset, size, flags = struct.unpack_from("=IiII", result)
        start = 4 + offset
        _check(16 <= start < start + size <= length <= len(result)
               and result[start:start + size] == os.fsencode(path) + b"\0"
               and flags & 0x1000 and not flags & 0x00200001,
               "expected a local writable private mount with ownership")
    finally:
        os.close(fd)


def _directory(path: Path, uid: int, gid: int, mode: int, device: int) -> list:
    import fcntl

    info = require_local_metadata(path)
    _check(stat.S_ISDIR(info.st_mode) and info.st_uid == uid and info.st_gid == gid
           and stat.S_IMODE(info.st_mode) == mode and info.st_dev == device, "unsafe profile directory")
    host._without_acl(path)
    # The gate grants search only. Its exact spelling is also checked in
    # F_GETPATH on every accessible child, without enumerating /private/var.
    if uid == os.geteuid() or mode & 0o004:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            actual = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0]
            _check(actual == os.fsencode(path) and os.path.samestat(info, os.fstat(fd)),
                   "aliased profile directory")
        finally:
            os.close(fd)
    return [str(path), info.st_ino, info.st_birthtime.hex()]


def _account(worker: int, device: int) -> list:
    import grp
    import pwd

    _check(type(worker) is int and 500_000 <= worker <= 999_999, "invalid coordinator")
    user = pwd.getpwuid(worker)
    home = Path(user.pw_dir)
    _check(user.pw_uid == user.pw_gid == worker and user.pw_shell == "/usr/bin/false"
           and re.fullmatch(r"/private/var/aitask-[a-f0-9]{16}/home", user.pw_dir)
           and user.pw_name == "aitask" + home.parent.name.removeprefix("aitask-"),
           "unexpected profile account")
    try:
        grp.getgrgid(worker)
    except KeyError:
        pass
    else:
        raise LifecycleError("coordinator GID already assigned")
    parent = _directory(home.parent, 0, 0, 0o700, device)
    # The outer installer verifies the inaccessible account home before launch.
    return [worker, user.pw_name, user.pw_dir, parent]


def _worker_group(worker: int, gate: Path) -> int:
    import grp

    group = gate.lstat().st_gid
    _check(1_000_000 <= group < 1_700_000 and worker == os.geteuid() == os.getuid() == os.getgid() == os.getegid(),
           "wrong coordinator credentials")
    try:
        grp.getgrgid(group)
    except KeyError:
        pass
    else:
        raise LifecycleError("assigned profile group")
    # Darwin os.getgroups() may report directory memberships instead of the
    # supplementary groups in the current process credentials.
    groups = (ctypes.c_uint32 * 16)()
    count = ctypes.CDLL(None, use_errno=True).getgroups(len(groups), groups)
    _check(1 <= count <= len(groups) and set(groups[:count]) == {worker, group},
           "unexpected coordinator groups")
    return group


def _stamp(info: os.stat_result) -> tuple:
    return info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _marked(runtime: Path) -> bool:
    """Reserve the marker namespace even on case-insensitive APFS."""
    marked = guest = False
    with os.scandir(runtime) as entries:
        for index, entry in enumerate(entries):
            _check(index < 65_535, "runtime exceeds entry bound")
            name = entry.name.casefold()
            if name.startswith("managed-outputs"):
                _check(not marked and entry.name == _MARKER, "ambiguous output package")
                marked = True
            guest |= name in _GUEST
    _check(not (marked and guest), "mixed runtime package")
    return marked


def outputs_only(runtime: Path) -> bool:
    """Identify a complete package, never infer an output role from absent media.

    The installer must still compare the entire measured release before pinning
    it. This check alone neither verifies an interpreter nor grants admission.
    """
    try:
        marked = _marked(runtime)
        for name in (_OUTPUT_CORE if marked else _CORE):
            info = (runtime / name).lstat()
            _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0,
                   "invalid runtime component")
        if marked:
            path = runtime / _MARKER
            info = require_local_metadata(path)
            _check(info.st_uid == info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o444
                   and info.st_dev == runtime.lstat().st_dev and info.st_nlink == 1
                   and read_local_regular_file(path, len(_ROLE), expected=info) == _ROLE,
                   "invalid output package marker")
            host._without_acl(path)
        return marked
    except (OSError, ValueError) as exc:
        raise LifecycleError("incomplete or ambiguous runtime package") from exc


def _manifest(runtime: Path, device: int, deadline: float) -> str:
    """Pin all imports, native libraries and images, including directory contents."""
    pending = [runtime]
    remaining = 2 << 30
    rows = []
    while pending:
        wb._check_time(deadline)
        path = pending.pop()
        info = require_local_metadata(path)
        _check(info.st_uid == info.st_gid == 0 and info.st_dev == device
               and not info.st_mode & 0o6022, "unsafe runtime entry")
        host._without_acl(path)
        value = None
        if stat.S_ISDIR(info.st_mode):
            with os.scandir(path) as entries:
                for entry in entries:
                    _check(len(pending) + len(rows) < 65_535, "runtime exceeds entry bound")
                    pending.append(Path(entry.path))
        elif stat.S_ISLNK(info.st_mode):
            link = path.readlink()
            _check(not link.is_absolute() and ".." not in link.parts
                   and path.resolve(strict=True).is_relative_to(runtime), "runtime link outside installation")
            value = str(link)
        else:
            remaining -= info.st_size
            _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and remaining >= 0,
                   "aliased or oversized runtime file")
            digest = hashlib.sha256()
            with open_local_regular_file(path, expected=info) as stream:
                while data := stream.read(1 << 20):
                    wb._check_time(deadline)
                    digest.update(data)
            value = digest.hexdigest()
        _check(_stamp(path.lstat()) == _stamp(info), "runtime changed during inspection")
        rows.append((str(path.relative_to(runtime)), _stamp(info), value))
    return _digest(sorted(rows))


def _core(runtime: Path, device: int) -> list:
    marked = outputs_only(runtime)
    interpreter = runtime / "python/bin/python3"
    binary = interpreter.resolve(strict=True)
    _check(binary.parent == interpreter.parent and
           (not interpreter.is_symlink() or interpreter.readlink() == Path(binary.name)), "foreign interpreter")
    parents = (runtime, runtime / "bin", runtime / "scripts", runtime / "scripts/ai_task",
               runtime / "python", interpreter.parent)
    names = _OUTPUT_CORE if marked else _CORE
    files = (*(runtime / name for name in names), binary)
    host._trusted_entries(parents, files, device)
    _check(sys.flags.isolated and sys.flags.dont_write_bytecode and not sys.flags.optimize
           and Path(sys.executable) in (interpreter, binary)
           and Path(__file__) == runtime / "scripts/ai_task/profile_volume.py"
           and Path(host.__file__) == runtime / "scripts/ai_task/mac_isolation.py",
           "coordinator outside installed runtime")
    _check(os.environ.get("PATH") == f"{runtime}/bin:{runtime}/python/bin:/usr/bin:/bin:/usr/sbin:/sbin"
           and {k: v for k, v in os.environ.items() if k.startswith("GIT_")} == {
               "GIT_EXEC_PATH": str(runtime / "bin"), "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
           }, "foreign Git runtime")
    stamps = [_stamp(p.lstat()) for p in (*parents, *files, interpreter)]
    return [_MARKER, *stamps] if marked else stamps


def _inspect(root: Path, worker: int, deadline: float, *, manifest: str | None = None,
             coordinator: bool = False) -> tuple:
    _check(sys.platform == "darwin" and native_path(root), "unsupported profile volume")
    wb._check_time(deadline)
    area, mount, gate = root.parents[:3]
    runtime = gate / "runtime"
    system = gate.parent.stat().st_dev
    account = _account(worker, system)
    group = _worker_group(worker, gate)
    entry = _directory(gate, 0, group, 0o710, system)
    device = mount.lstat().st_dev
    _check(device != system, "missing separate profile device")
    directories = [_directory(p, 0, 0, 0o755, device) for p in (mount, area)]
    paths = (root, root / ".git", area / "attempt", area / "home")
    directories.extend(_directory(p, worker, worker, 0o700, device) for p in paths)
    _mount(mount)
    volume = _identity(mount)[0]
    system_uuid = _identity(runtime)[0]
    # The verified runtime, gate and its trusted parent share st_dev.
    # Do not open /private/var for enumeration from the sandbox.
    _check(volume != system_uuid, "wrong profile device")
    roots = [_identity(p) for p in paths[:2]]
    _check(all(identity[0] == volume for identity in roots), "wrong project volume")
    core = _core(runtime, system)
    if coordinator:
        _check((core[0] == _MARKER) == (sys.argv[1:] == ["--outputs-trial"]), "wrong coordinator role")
    if manifest is None:
        manifest = _manifest(runtime, system, deadline)
        _check(_core(runtime, system) == core, "runtime changed during measurement")
    wb._check_time(deadline)
    binding = {
        "installation": _digest([1, system_uuid, entry, account, directories, core, manifest]),
        "volume": volume, "root": _digest(roots[0]), "common_git": _digest(roots[1]),
    }
    return binding, manifest, device, group


def pin(root: Path, worker: int) -> dict[str, str]:
    """Measure as the unprivileged worker. Only the installer may register a pin."""
    return _inspect(root, worker, time.monotonic() + 60)[0]


def _endpoint(owner: ps.ProfileScope) -> None:
    try:
        from ai_task.profile_owner import require_endpoint
    except ImportError as exc:
        raise LifecycleError("owner endpoint unavailable") from exc
    require_endpoint(owner)


def verify(root: Path, owner: ps.ProfileScope, *, deadline: float | None = None) -> tuple:
    """Repeat all mutable observations under the same independently checked owner."""
    from ai_task import mac_coordinator

    _check(type(owner) is ps.ProfileScope and owner is ps._current.get(), "missing profile owner")
    interval = owner._interval
    binding = interval.registration
    _check(ps._valid(binding, binding.project_id), "invalid profile registration")
    _endpoint(owner)
    nonce = owner.check(binding.project_id, binding.admission)
    limit = owner._deadline if deadline is None else min(deadline, owner._deadline)
    # Full content check once per coordinator after the launcher check. Root
    # ownership and the outer owner's uninterrupted protection are mandatory
    # even when reusing the digest within the very same active interval.
    current = mac_coordinator._current.get()
    manifest = None
    if current is not None:
        current._context(root)
        _check(current.profile_owner is owner and current.profile_nonce == nonce,
               "profile interval changed")
        manifest = current.installation[0]
    try:
        actual, manifest, device, group = _inspect(root, os.geteuid(), limit, manifest=manifest, coordinator=True)
    except (OSError, KeyError, ValueError, AttributeError) as exc:
        raise LifecycleError("profile inspection failed") from exc
    _check(all(getattr(binding, k) == v for k, v in actual.items()), "profile registration mismatch")
    _check(owner.check(binding.project_id, binding.admission) == nonce and owner._interval == interval,
           "lost profile owner")
    wb._check_time(limit)
    return manifest, interval, device, group
