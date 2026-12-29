"""Low-level project boundary shared by CLI dispatch and storage."""

from __future__ import annotations

import io
import json
import os
import re
import stat
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import IO, Any

import tomllib

from ai_task.local_storage import (
    _directory_on_apfs,
    decode_evidence,
    read_local_regular_file,
    require_local_metadata,
)

STATE_SCHEMA = 1
WORKTREE_PASS_BYTES = 128 * 1024 * 1024


class LifecycleError(RuntimeError):
    """No effect is authorized after this failure."""


class LinkedStateConflict(LifecycleError):
    """Registration evidence for a refusal. Never selects a state or returns a project."""

    def __init__(self, root: Path, checkouts: list[Path]):
        super().__init__("second state in linked worktree, inspect before writing")
        self.root = root
        self.checkouts = tuple(sorted(checkouts))


@dataclass(frozen=True)
class Project:
    root: Path
    common: Path | None
    mode: str = "legacy"
    project_id: str = ""
    epoch: int = 0
    generation: int = 0
    binding: str = ""
    worktrees: bool = False
    profiled: bool = False

    @property
    def directory(self) -> Path:
        return self.root / ".ai-task" / "lifecycle"

    @property
    def database(self) -> Path:
        return self.directory / "journal.sqlite3"

    @property
    def guard(self) -> Path:
        if self.common:
            return self.common / "ai-task-lifecycle.json"
        return self.root / ".ai-task" / "config.toml"


def present(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _pointer(path: Path, prefix: str = "") -> Path:
    raw = os.fsdecode(read_local_regular_file(path, 16384))
    match = re.fullmatch(prefix + r"([^\r\n\x00]+)\r?\n?", raw)
    if not match:
        raise LifecycleError("invalid Git registration")
    value = Path(os.path.abspath(path.parent / match[1]))
    if value.resolve() != value:
        raise LifecycleError("aliased Git registration")
    return value


def _checkout_project(start: Path) -> tuple[Path, Project]:
    here = start.resolve()
    if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        raise LifecycleError("ambiguous Git environment, use a checkout without Git directory overrides")
    # --repo beneath a Git root must not create another coordinator.
    checkout = next((p for p in (here, *here.parents) if present(p / ".git")), here)
    marker = checkout / ".git"
    if not present(marker):
        parent = next((p for p in here.parents if present(p / ".ai-task" / "lifecycle")), here)
        return here, Project(parent, None)
    if marker.is_symlink():
        raise LifecycleError("linked Git directory requires inspection")
    if marker.is_dir():
        if present(marker / "commondir"):
            raise LifecycleError("unsupported common Git directory")
        return checkout, Project(checkout, marker)
    admin = _pointer(marker, "gitdir: ")
    common = _pointer(admin / "commondir")
    if (admin.parent != common / "worktrees" or common.name != ".git"
            or _pointer(admin / "gitdir") != marker or not common.is_dir()
            or present(common / "commondir")):
        raise LifecycleError("no reciprocal worktree registration")
    return checkout, Project(common.parent, common)


def standalone_supervision(start: Path) -> bool:
    """Only self-test can run without a coordinator. Keep damaged bindings visible."""
    try:
        checkout, project = _checkout_project(start)
        primary = project.root / ".ai-task"
        return (project.common is not None and checkout != project.root
                and not present(checkout / ".ai-task") and not present(project.guard)
                and not primary.is_symlink() and not present(primary / "state.json")
                and not present(project.directory) and not present(primary / "policy-hashes.json"))
    except LifecycleError:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        raise LifecycleError("cannot verify Git checkout for self-test") from exc


def _coordinator(start: Path) -> Project:
    checkout, project = _checkout_project(start)
    if project.common and checkout != project.root:
        app = checkout / ".ai-task"
        if (not present(project.root / ".ai-task" / "state.json")
                or present(app / "state.json") or present(app / "lifecycle")):
            raise LifecycleError("missing coordinator or second state in linked worktree")
    return project


def _identity(path: Path) -> list[str]:
    info = require_local_metadata(path)
    if not stat.S_ISDIR(info.st_mode):
        raise LifecycleError("invalid project directory")
    if sys.platform == "darwin":
        identity = _directory_on_apfs(path)
        if not identity:
            raise LifecycleError("no stable APFS directory identity")
        return identity
    return [str(info.st_dev), str(info.st_ino)]


def _private(path: Path, *, directory: bool = False) -> os.stat_result:
    info = require_local_metadata(path)
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if (not valid or not hasattr(os, "geteuid") or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)):
        raise LifecycleError("unsafe lifecycle ownership, file type or permissions")
    return info


def _binding(project: Project, project_id: str, epoch: int, generation: int, *, profiled: bool = False) -> str:
    root, common = project.root, project.common
    _private(project.directory, directory=True)
    db = _private(project.database)
    locks = []
    for name in ("state.lock", "cleanup/worktree-maintenance.lock"):
        path = root / ".ai-task" / name
        try:
            info = _private(path)
        except (OSError, ValueError) as exc:
            raise LifecycleError(f"project lock unavailable: {name}") from exc
        if path.resolve() != path or info.st_size:
            raise LifecycleError("invalid project lock")
        locks.append([info.st_dev, info.st_ino, info.st_ctime_ns])
    return json.dumps({
        "root": str(root), "directory": _identity(root), "storage": _identity(project.directory),
        "git": _identity(common) if common else None, "database": str(db.st_ino),
        "locks": locks,
        "project": project_id, "epoch": epoch, "generation": generation,
        "mode": "v2", "phase": "ready", "min_writer": 2,
        **({"profile": 1} if profiled else {}),
    }, sort_keys=True, separators=(",", ":"))


def new_binding(project: Project) -> str:
    return _binding(project, uuid.uuid4().hex, 1, 1)


def _config(app: Path) -> dict:
    return tomllib.loads(read_local_regular_file(app / "config.toml", 1024 * 1024).decode())


def linked_admins(
    common: Path, *, allow_missing: bool = False, describe_conflicts: bool = False,
    include_linked: tuple[str, ...] = (),
) -> list[Path]:
    """Validate all Git registrations, including hidden directories."""
    registrations = common / "worktrees"
    accepted = {}
    if not include_linked and present(common / "ai-task-transition.json"):
        from ai_task.migration import accepted_states

        accepted = accepted_states(common)
    if not present(registrations):
        if accepted or include_linked:
            raise LifecycleError("missing linked worktree registration")
        return []
    before = require_local_metadata(registrations)
    if stat.S_ISLNK(before.st_mode):
        raise LifecycleError("unsafe Git worktree registrations")
    if not stat.S_ISDIR(before.st_mode):
        raise LifecycleError("no exact unlocked Git registration, worktrees is not a directory")
    admins = []
    conflicts = []
    registrations_to_check = []
    with os.scandir(registrations) as entries:
        for entry in entries:
            admin = Path(entry.path)
            info = require_local_metadata(admin)
            if entry.inode() != info.st_ino or info.st_dev != before.st_dev:
                raise LifecycleError("Git worktree registration changed during inspection")
            if entry.name == ".DS_Store" and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                continue
            if not stat.S_ISDIR(info.st_mode) or _pointer(admin / "commondir") != common:
                raise LifecycleError("invalid common Git registration")
            marker = _pointer(admin / "gitdir")
            if marker.name != ".git" or marker == common:
                raise LifecycleError("invalid reverse Git registration")
            if allow_missing and not present(marker.parent):
                # A missing legacy checkout has its own recovery and inspection path.
                continue
            try:
                target = _pointer(marker, "gitdir: ")
            except FileNotFoundError as exc:
                raise LifecycleError("checkout .git missing but the path still has a Git registration") from exc
            if target.parent != registrations:
                raise LifecycleError("checkout .git pointer belongs to foreign Git metadata")
            if target != admin:
                raise LifecycleError("inconsistent Git registration")
            linked_app = marker.parent / ".ai-task"
            if describe_conflicts or include_linked or accepted:
                if linked_app.is_symlink():
                    raise LifecycleError("unsafe linked runtime")
                registrations_to_check.append((admin, marker))
            state = linked_app / "state.json"
            has_state = present(state)
            if marker.parent in accepted:
                from ai_task.migration_linked import empty_state

                name, digest, in_place = accepted.pop(marker.parent)
                validate = empty_state
                if in_place:
                    from ai_task.inplace_history import secondary_state

                    validate = secondary_state
                if name != admin.name or not has_state or validate(state) != digest:
                    raise LifecycleError("historical linked worktree state changed")
                has_state = False
            if ((has_state and str(marker.parent) not in include_linked and (not describe_conflicts or allow_missing))
                    or present(linked_app / "lifecycle")):
                raise LifecycleError("second state in linked worktree, inspect before writing")
            if has_state and not include_linked:
                info = require_local_metadata(state)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise LifecycleError("unsafe second state in linked worktree")
                conflicts.append(marker.parent)
            admins.append(admin)
    after = require_local_metadata(registrations)
    if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
        raise LifecycleError("Git worktree registrations changed during inspection")
    if accepted:
        raise LifecycleError("missing historical worktree registration")
    if include_linked and sorted(str(marker.parent) for _, marker in registrations_to_check) != sorted(include_linked):
        raise LifecycleError("name every registered linked checkout exactly once")
    if conflicts:
        # Never describe a partial scan or unverified registrations as a known set.
        for admin, marker in registrations_to_check:
            if present(admin / "locked"):
                raise LifecycleError("locked Git registration, inspect before writing")
            for path in (admin / "HEAD", admin / "commondir", admin / "gitdir", marker):
                info = require_local_metadata(path)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise LifecycleError("unsafe Git registration")
        raise LinkedStateConflict(common.parent, conflicts)
    return admins


_verified_state: ContextVar[tuple[Project, tuple[int, ...]] | None] = ContextVar("verified_state", default=None)


def state_version(project: Project) -> tuple[int, ...]:
    try:
        info = require_local_metadata(project.root / ".ai-task/state.json")
    except (OSError, ValueError) as exc:
        raise LifecycleError("cannot verify local state.json") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise LifecycleError("state must be an unaliased regular file")
    if info.st_size > WORKTREE_PASS_BYTES:
        raise LifecycleError("unreadable project state, inspect state.json")
    return info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def validate_state(project: Project) -> None:
    path = project.root / ".ai-task" / "state.json"
    if not present(path) and project.mode == "legacy":
        if present(path.parent / "policy-hashes.json"):
            raise LifecycleError("existing project state missing, inspect before writing")
        return
    version = state_version(project)
    # An indexed reader has already proved the exact version's structure.
    # This cache never grants authority or skips a journal/protection check.
    if project.mode != "v2" or _verified_state.get() != (project, version):
        _validate_state_version(path, *version)


@lru_cache(maxsize=32)
def _validate_state_version(
    path: Path, device: int, inode: int, mode: int, ctime: int, mtime: int, size: int,
) -> None:
    # Remember only successful validation of this exact file version. Never
    # retain history or reuse state contents for ownership or mutation decisions.
    try:
        info = require_local_metadata(path)
        if (info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns, info.st_mtime_ns, info.st_size) != (
            device, inode, mode, ctime, mtime, size,
        ):
            raise LifecycleError("state changed before validation")
        state = decode_evidence(
            read_local_regular_file(path, WORKTREE_PASS_BYTES, expected=info), max_entries=100000,
        )
    except (OSError, ValueError, TypeError) as exc:
        raise LifecycleError("unreadable project state, inspect state.json") from exc
    validate_state_payload(state)


def validate_state_payload(state: object, *, archive: bool = False) -> None:
    """Check persisted structure before applying defaults or authorizing writes."""
    if not isinstance(state, dict) or "lifecycle_binding" in state:
        raise LifecycleError("invalid project state, inspect state.json")
    schema = state.get("schema_version", STATE_SCHEMA)
    if type(schema) is not int or schema != STATE_SCHEMA:
        raise LifecycleError("unknown state schema, inspect state.json")
    runs = state.get("runs")
    if archive and "schema_version" not in state and isinstance(runs, list):
        # Early exports retained an unversioned list. Never authorize a
        # runtime writer on that representation, or coerce it to an empty map.
        if not all(isinstance(row, dict) for row in runs):
            raise LifecycleError("invalid historical run in state.json")
    elif not isinstance(runs, dict) or not all(isinstance(row, dict) for row in runs.values()):
        raise LifecycleError("invalid or missing runs in state.json")
    for key in ("leases", "backend_cooldowns", "backend_credentials", "quota_reservations", "wave_checkpoints"):
        rows = state.get(key, {})
        if not isinstance(rows, dict) or not all(isinstance(row, dict) for row in rows.values()):
            raise LifecycleError(f"invalid {key} in state.json")
    for key in ("review_queue", "last_batch"):
        ids = state.get(key, [])
        if not isinstance(ids, list) or not all(isinstance(item, str) and item for item in ids):
            raise LifecycleError(f"invalid {key} in state.json")


_transition_access: ContextVar[Callable[[Path], bool] | None] = ContextVar("transition_access", default=None)


def working_v2(project: Project) -> bool:
    if project.mode != "v2" or project.profiled or project.epoch != 1:
        return False
    if project.generation == 1:
        return True
    from ai_task.migration import active_binding

    return project.generation == 2 and _transition_access.get() is None and active_binding(project) == project.binding


def ordinary_waves(project: Project) -> bool:
    if project.profiled:
        return False
    if project.generation == 1:
        return True
    from ai_task.migration import _active_record

    return working_v2(project) and _active_record(project).get("work") == "in-place"


def ordinary_apfs_device(project: Project) -> int | None:
    """Only ordinary generation-one projects use this remount check."""
    if sys.platform != "darwin" or project.generation != 1 or project.profiled:
        return None
    return _private(project.directory, directory=True).st_dev


def _remounted_binding(project: Project, marker: dict, expected: str) -> str:
    """Preserve the journal's original stamp only for a common APFS renumbering."""
    if sys.platform != "darwin" or marker.get("generation") != 1 or "profile" in marker:
        return expected
    recorded = marker.get("locks")
    if not isinstance(recorded, list) or len(recorded) != 2 or not all(
        isinstance(row, list) and len(row) == 3 and type(row[0]) is int and row[0] > 0 for row in recorded
    ):
        return expected
    live = json.loads(expected)
    # _identity already verified the APFS volume UUID and directory identity.
    # Both lock files must still reside on that volume, with exact inode and ctime.
    device = _private(project.directory, directory=True).st_dev
    if (recorded[0][0] != recorded[1][0] or live["directory"][0] != live["storage"][0]
            or any(row[0] != device for row in live["locks"])):
        return expected
    for row in live["locks"]:
        row[0] = recorded[0][0]
    return json.dumps(live, sort_keys=True, separators=(",", ":"))


def _resolve(start: Path) -> Project:
    project = _coordinator(start)
    if project.common and present(project.common / ".packing-in-place"):
        raise LifecycleError("incomplete in-place preparation, inspect the original plan")
    transfer = None
    if (any(part.casefold() == ".ai-task-transition" for part in project.root.parts)
            or (project.common and present(project.common / ".ai-task-transition"))
            or (project.common and present(project.common / "ai-task-transition.json"))):
        check = _transition_access.get()
        if check is None:
            from ai_task.migration import active_binding

            transfer = active_binding(project)
        elif not check(project.root):
            raise LifecycleError("isolated migration coordinator required, preserve both versions")
    app = project.root / ".ai-task"
    if app.is_symlink():
        raise LifecycleError("unsafe .ai-task directory")
    if not present(project.directory):
        if transfer is not None:
            raise LifecycleError("migration lifecycle pointer missing")
        if project.common and present(project.guard):
            raise LifecycleError("lifecycle pointer missing")
        if present(app / "config.toml"):
            if (app / "config.toml").is_symlink():
                raise LifecycleError("policy not found in trusted configuration, config.toml is a symbolic link")
            config = _config(app)
            if "lifecycle_binding" in config:
                raise LifecycleError("lifecycle pointer missing")
            version = config.get("schema_version", 1)
            if not config or type(version) is not int or version != 1:
                raise LifecycleError("unknown or empty project configuration")
        return project

    _private(project.directory, directory=True)
    pointer = project.directory / "current.json"
    _private(pointer)
    marker = decode_evidence(read_local_regular_file(pointer, 16384))
    key = marker.get("project")
    epoch, generation = marker.get("epoch"), marker.get("generation")
    if (not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key)
            or any(type(n) is not int or n < 1 for n in (epoch, generation))):
        raise LifecycleError("invalid lifecycle identity")
    profiled = "profile" in marker
    if profiled:
        if generation == 1:
            from ai_task.profile_commands import check_profile
        elif generation == 2:
            from ai_task.profile_transition import check_profile
        else:
            raise LifecycleError("unsupported profile generation")

        check_profile(project.root, key)
    if transfer is not None:
        if generation != 2 or epoch != 1 or profiled:
            raise LifecycleError("migration does not match the project generation")
    elif generation == 2:
        check = _transition_access.get()
        if check is None or not check(project.root):
            raise LifecycleError("migrated generation requires its original transition")
    expected = _binding(project, key, epoch, generation, profiled=profiled)
    if transfer is not None and transfer != expected:
        raise LifecycleError("migration binding differs from the active project")
    config = _config(app)
    if project.common:
        _private(project.guard)
        guard = read_local_regular_file(project.guard, 16384).decode()
        if "lifecycle_binding" in config:
            raise LifecycleError("Git binding needs reconciliation")
    else:
        _private(project.guard)
        guard = config.get("lifecycle_binding")
    stored = json.dumps(marker, sort_keys=True, separators=(",", ":"))
    if stored != expected and stored == guard:
        expected = _remounted_binding(project, marker, expected)
    if stored != expected or guard != expected:
        raise LifecycleError("lifecycle markers disagree or writer version is unsupported")
    enabled = config.get("worktrees_enabled")
    if (type(config.get("schema_version")) is not int or config["schema_version"] != 1
            or type(enabled) is not bool or (enabled and not project.common)
            or not stat.S_ISREG(require_local_metadata(app / "state.json").st_mode)):
        raise LifecycleError("incomplete v2 initialization")
    return Project(project.root, project.common, "v2", key, epoch, generation, expected, enabled, profiled)


def resolve_project(
    root: Path, *, check_state: bool = True, strict_registration: bool = False,
    describe_conflicts: bool = False,
) -> Project:
    try:
        project = _resolve(root)
        if project.common and (check_state or strict_registration):
            try:
                linked_admins(
                    project.common, allow_missing=project.mode == "legacy" and not strict_registration,
                    describe_conflicts=(describe_conflicts and strict_registration and check_state
                                        and project.mode == "legacy" and root == project.root),
                )
            except (OSError, ValueError) as exc:
                raise LifecycleError("no exact unlocked Git registration, inspect worktree metadata") from exc
        if check_state:
            validate_state(project)
        return project
    except LifecycleError:
        raise
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        raise LifecycleError("cannot verify lifecycle binding, inspect project metadata") from exc


def resolve_indexed_project(root: Path) -> Project:
    """Keep legacy checks. The v2 caller must check the index under the state lock."""
    try:
        project = resolve_project(root, check_state=False, strict_registration=True)
        if project.mode == "legacy":
            validate_state(project)
        else:
            state_version(project)
        return project
    except (OSError, ValueError, TypeError) as exc:
        raise LifecycleError("cannot verify lifecycle binding, inspect project metadata") from exc


def require_workflow_writer(root: Path) -> None:
    """Only non-destructive delivery operations may use a registered v2 writer."""
    from ai_task import runtime_state

    if runtime_state.current() is None:
        require_legacy(root)
        return
    project = runtime_state.require_producer()
    if project.root != root.resolve() or resolve_project(root, strict_registration=True) != project:
        raise LifecycleError("stale workflow writer or foreign project")


def require_legacy_execution(*directories: Path) -> None:
    """Check the producer and every output before spawning or opening a file."""
    from ai_task import runtime_state

    if runtime_state.current() is not None:
        project = runtime_state.require_producer()
        for location in dict.fromkeys(directories):
            canonical = location.resolve()
            if (not canonical.is_relative_to(project.root)
                    or resolve_project(canonical, check_state=False, strict_registration=True) != project):
                raise LifecycleError("producer outside the registered workflow")
        return
    for location in dict.fromkeys(directories):
        if resolve_project(location, check_state=False).mode != "legacy":
            raise LifecycleError("legacy producer refused, use the project coordinator")


@contextmanager
def _legacy_parent(path: Path, *, create: bool) -> Iterator[int | None]:
    """Pin each ancestor without following redirected output directories."""
    parent = path.absolute().parent
    # macOS returns /var/... for temporary directories. Start traversal at
    # the system's canonical location, never at an application-defined alias.
    if sys.platform == "darwin" and parent.parts[1:2] in (("var",), ("tmp",)):
        parent = Path("/private") / parent.relative_to("/")
    require_legacy_execution(parent)
    from ai_task import runtime_state

    project = runtime_state.current()
    if project is not None:
        app = project.root / ".ai-task"
        relative = parent.relative_to(app) if parent.is_relative_to(app) else None
        if (path != app / "inbox.jsonl"
                and (not relative or relative.parts[:1] not in (("runs",), ("packets",), ("reports",)))):
            raise LifecycleError("unexpected workflow output location")
        if (relative.parts[:1] == ("runs",) and len(relative.parts) == 2
                and path.name in ("packet.md", "issuance.log", "worktree-creation.json")):
            raise LifecycleError("cannot overwrite issued evidence")
    with _pinned_parent(parent, create=create) as fd:
        yield fd


@contextmanager
def _pinned_parent(parent: Path, *, create: bool) -> Iterator[int | None]:
    """Pin each ancestor of a separately authorized output without following links."""
    if ".." in parent.parts or parent.resolve() != parent:
        raise LifecycleError("aliased producer directory")
    if os.name == "nt":
        # Windows has no dir_fd. Check canonical parents before and after open.
        if create:
            parent.mkdir(parents=True, exist_ok=True)
        yield None
        return
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(parent.anchor, flags)
    try:
        for component in parent.parts[1:]:
            try:
                child = os.open(component, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                os.mkdir(component, 0o700, dir_fd=fd)
                child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if not os.path.samestat(os.fstat(fd), parent.lstat()):
            raise LifecycleError("producer directory replaced")
        yield fd
    finally:
        os.close(fd)


def _output_identity(path: Path, parent: int | None) -> os.stat_result:
    info = os.stat(path if parent is None else path.name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise LifecycleError("producer needs a regular output file with one link")
    return info


def check_legacy_output(path: Path, stream: IO[Any], *, prior: os.stat_result | None = None) -> None:
    """Revalidate the actual child descriptor against the current directory entry."""
    try:
        with _legacy_parent(path, create=False) as parent:
            actual = os.fstat(stream.fileno())
            if (not stream.writable() or actual.st_nlink != 1 or (prior and not os.path.samestat(prior, actual))
                    or not os.path.samestat(actual, _output_identity(path, parent))):
                raise LifecycleError("producer output descriptor mismatch")
    except (OSError, ValueError) as exc:
        raise LifecycleError("producer output unavailable") from exc


def open_legacy_output(
    path: Path, *, binary: bool = False, readback: bool = False, exclusive: bool = False,
    append: bool = False, parents: bool = False, pending_log: bool = False,
) -> IO[Any]:
    """Open without truncation. An existing file must still have its original, sole name."""
    with _legacy_parent(path, create=parents) as parent:
        try:
            prior = _output_identity(path, parent)
        except FileNotFoundError:
            prior = None
        flags = os.O_RDWR if readback else os.O_WRONLY
        if exclusive or prior is None:
            flags |= os.O_CREAT | os.O_EXCL
        if append:
            flags |= os.O_APPEND
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path if parent is None else path.name, flags, 0o600, dir_fd=parent)
        try:
            mode = "r+b" if readback else ("wb" if binary or pending_log else ("a" if append else "w"))
            buffering = 0 if readback or pending_log else -1
            stream = os.fdopen(fd, mode, buffering=buffering, encoding=None if "b" in mode else "utf-8")
        except BaseException:
            os.close(fd)
            raise
        try:
            check_legacy_output(path, stream, prior=prior)
            if not append and not pending_log and prior is not None:
                os.ftruncate(fd, 0)
            return stream
        except BaseException:
            stream.close()
            raise


def _check_log_stream(path: Path, stream: IO[Any], *, truncate: bool) -> None:
    """Only accept standard streams whose buffer writes to the validated descriptor."""
    try:
        raw = stream.buffer if type(stream) is io.TextIOWrapper else stream
        if type(raw) in (io.BufferedWriter, io.BufferedRandom):
            raw = raw.raw
        if type(raw) is not io.FileIO or io.FileIO.fileno(raw) != stream.fileno():
            raise LifecycleError("producer output descriptor mismatch")
        check_legacy_output(path, stream)
        if os.name == "posix":
            import fcntl

            # dup2 can change the access mode without changing the inode or
            # the Python wrapper's cached writable() result.
            access = fcntl.fcntl(stream.fileno(), fcntl.F_GETFL) & os.O_ACCMODE
            if access not in (os.O_WRONLY, os.O_RDWR):
                raise LifecycleError("producer output descriptor mismatch")
        if truncate and type(stream) is not io.FileIO:
            raise LifecycleError("producer needs unbuffered logs before truncation")
    except (OSError, ValueError) as exc:
        raise LifecycleError("producer output unavailable") from exc


def admit_backend_logs(
    cwd: Path, stdout_path: Path, stderr_path: Path, stdout: IO[Any], stderr: IO[Any],
    *, truncate_stdout: bool = True, truncate_stderr: bool = True,
) -> None:
    """Recheck the entire pair before either truncation or a caller's first flush."""
    require_legacy_execution(cwd)
    _check_log_stream(stdout_path, stdout, truncate=truncate_stdout)
    _check_log_stream(stderr_path, stderr, truncate=truncate_stderr)
    if os.path.samestat(os.fstat(stdout.fileno()), os.fstat(stderr.fileno())):
        raise LifecycleError("producer needs separate output files")
    for stream, truncate in ((stdout, truncate_stdout), (stderr, truncate_stderr)):
        if truncate:
            os.ftruncate(stream.fileno(), 0)
        else:
            # Empty accepted buffers now, before the child or an on_start callback
            # can redirect a descriptor that will later be closed by the runner.
            stream.flush()


def prepare_backend_logs(
    cwd: Path, stdout_path: Path, stderr_path: Path, stdout: IO[Any] | None = None,
    stderr: IO[Any] | None = None, *, defer: bool = False, truncate_prepared: bool = False,
) -> tuple[IO[Any], IO[Any]]:
    """Check both destinations before creation. On refusal leave borrowed streams alone."""
    require_legacy_execution(cwd)
    if stdout_path.absolute() == stderr_path.absolute():
        raise LifecycleError("producer needs separate output files")
    for path, stream in ((stdout_path, stdout), (stderr_path, stderr)):
        if stream is not None:
            _check_log_stream(path, stream, truncate=truncate_prepared)
        else:
            with _legacy_parent(path, create=False) as parent:
                try:
                    _output_identity(path, parent)
                except FileNotFoundError:
                    pass
    with ExitStack() as opened:
        out = stdout if stdout is not None else opened.enter_context(open_legacy_output(stdout_path, pending_log=True))
        err = stderr if stderr is not None else opened.enter_context(open_legacy_output(stderr_path, pending_log=True))
        if not defer:
            admit_backend_logs(
                cwd, stdout_path, stderr_path, out, err,
                truncate_stdout=stdout is None or truncate_prepared,
                truncate_stderr=stderr is None or truncate_prepared,
            )
        opened.pop_all()
        return out, err


def write_legacy_output(path: Path, text: str, *, parents: bool = False) -> None:
    with open_legacy_output(path, parents=parents) as stream:
        stream.write(text)


def require_legacy_mode(root: Path, *, strict_registration: bool = False) -> None:
    """For readers and primitives with a separate bounded state validator."""
    project = resolve_project(root, check_state=False, strict_registration=strict_registration)
    if project.mode != "legacy" or project.root != root.resolve():
        raise LifecycleError("legacy writer refused, use the project coordinator")


def require_legacy(root: Path) -> None:
    """Direct writers need a supported state and the primary checkout."""
    project = resolve_project(root, strict_registration=True)
    if project.mode != "legacy" or project.root != root.resolve():
        raise LifecycleError("legacy writer refused, use the project coordinator")
