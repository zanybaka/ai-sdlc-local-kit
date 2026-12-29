
from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ai_task import (
    migration_copy,
    migration_linked,
    migration_plan,
    migration_shadow,
    project_mode,
    state_index,
)
from ai_task.local_storage import (
    decode_evidence,
    read_local_regular_file,
    stable_worktree_identity,
)
from ai_task.project_mode import (
    LifecycleError,
    Project,
    _identity,
    _private,
    present,
    resolve_project,
)
from ai_task.publication import _rename_primitive
from ai_task.resource_journal import Journal, _publish, _sync_directory, canonical_json
from ai_task.state import _write_json_atomic

_CONTROL = ".git/.ai-task-transition"
_ANCHOR = ".git/ai-task-transition.json"
_GUARD = ".git/ai-task-lifecycle.json"
_APP = ".ai-task"
_WORKFLOW = "one-way-v1"
_ACTIVE = "active-v2"


class _Lease(Protocol):
    def continuity(self, root: Path) -> str: ...


def _exclusive(root: Path, deadline: float):
    from ai_task import mac_coordinator

    if mac_coordinator.active():
        return mac_coordinator.migration_access(root, deadline)
    raise LifecycleError("migration needs continuous host exclusion of old and external writers")


def _require(ok, reason="unverified migration state, preserve all versions"):
    if not ok:
        raise LifecycleError(reason)


@dataclass(frozen=True)
class _Downtime:
    """The operator excludes external writes. This is never a cleanup or execution grant."""

    root: Path
    directory: list[str]
    git: list[str]

    def continuity(self, root: Path) -> str:
        _require(root == self.root and _identity(root) == self.directory
                 and _identity(root / ".git") == self.git, "offline checkout changed")
        return "operator-downtime-v1"

    def owner(self) -> dict:
        return {"lease": self.continuity(self.root), "root": str(self.root),
                "directory": self.directory, "git": self.git, "offline": 1, "workflow": _WORKFLOW}


def _offline(root: Path) -> _Downtime:
    from ai_task import mac_coordinator, profile_scope
    from ai_task.verify import _GIT_CHECKOUT_OVERRIDES

    _require(not mac_coordinator.active() and profile_scope._current.get() is None
             and project_mode._transition_access.get() is None, "cannot mix migration contexts")
    _require(not _GIT_CHECKOUT_OVERRIDES.intersection(os.environ)
             and not any(part.casefold() == ".ai-task-transition" for part in root.parts)
             and root.resolve(strict=True) == root and (root / ".git").resolve(strict=True) == root / ".git",
             "offline migration requires the primary checkout without Git overrides")
    return _Downtime(root, _identity(root), _identity(root / ".git"))


def _anchor(owner: dict, record: dict) -> str:
    phase = "offline" if "offline" in owner else "isolated"
    value = dict(owner, plan=record["plan"], control=record["control"], version=1, min_writer=2, phase=phase)
    if owner.get("workflow") == _WORKFLOW:
        # Bind the prepared input and output to this specific operation before
        # the first rename. The live v2 state may advance after activation.
        value["transfer"] = _digest({key: record[key] for key in
                                     ("source", "target", "binding", "work", "holds", "legacy_identity")})
        if record.get("linked"):
            value["linked"] = _digest(record["linked"])
    return canonical_json(value).decode()


def active_binding(project: Project) -> str:
    """Validate a completed manual transfer without scanning the live working tree."""
    from ai_task import legacy_retirement

    legacy_retirement.guard(project.root)
    record = _active_record(project)
    if record.get("work") == "in-place" and (expected := record["legacy_identity"].get("dependencies")):
        _require(_text(project.common / "ai-task-dependencies/finished") == expected,
                 "pre-migration dependency recovery receipt changed")
    if present(project.common / "ai-task-dependencies") or present(project.common / ".packing-dependencies"):
        from ai_task import dependency_retirement

        dependency_retirement.guard(project.root)
    return record["binding"]


def _active_record(project: Project) -> dict:
    try:
        root = project.root
        control = root / _CONTROL
        _require(not any(part.casefold() == ".ai-task-transition" for part in root.parts),
                 "isolated migration coordinator required, preserve all versions")
        _require(project.common == root / ".git" and present(root / _ANCHOR)
                 and present(project.guard) and present(project.directory),
                 "incomplete migration, preserve all versions and inspect the original plan")
        _private(control, directory=True)
        record = decode_evidence(_text(control / "progress.json").encode())
        _require(record.get("phase") == _ACTIVE, "unfinished or trial migration, preserve all versions")
        owner = _Downtime(root, _identity(root), _identity(project.common)).owner()
        if record.get("work") == "in-place":
            _require(migration_plan.legacy_directory(root / _APP, offline=True) == record["legacy_identity"]["mode"],
                     "in-place runtime permissions changed")
        else:
            _private(root / _APP, directory=True)
        _require(canonical_json(record["owner"]) == canonical_json(owner)
                 and record["control"] == _identity(control)
                 and record["active_directory"] == _identity(root / _APP)
                 and isinstance(record["binding"], str)
                 and _text(root / _ANCHOR) == _anchor(owner, record),
                 "migration receipt changed, preserve all versions")
        return record
    except (OSError, KeyError, TypeError, ValueError, RecursionError) as exc:
        raise LifecycleError("unverified migration, preserve all versions") from exc


def _stage_receipts(root: Path, work: Path, source: dict, links: dict) -> dict:
    """Bind the exact ready receipt to its staged directory before the swap.

    The copied .git points to the original administration directory. The
    copied checkout itself gets a new inode that survives the atomic rename.
    """
    result = {}
    for name, row in links.items():
        path = Path(name)
        key = f".ai-task/runs/{path.name}/worktree-creation.json"
        if path.parent == root / _APP / "worktrees" and key in source:
            identity = stable_worktree_identity(root, path)
            _require(identity and identity["checkout"] == row["identity"] and source[key]["size"] <= 16384,
                     "unconfirmed historical creation receipt")
            identity["checkout"] = _identity(work / path.relative_to(root))
            result[name] = dict(row, creation=_digest([source[key]["sha256"], identity]))
        else:
            result[name] = row
    return result


def _matches_copy(root: Path, path: Path, digest: str, expected: str) -> bool:
    identity = stable_worktree_identity(root, path)
    return identity is not None and _digest([digest, identity]) == expected


def imported_creation(root: Path, checkout: Path, raw: bytes | None) -> bool:
    """Read-only receipt for an imported checkout. Never authorizes a new owner."""
    record = _active_record(Project(root, root / ".git"))
    expected = record.get("linked", {}).get(str(checkout), {}).get("creation")
    if expected is None:
        return False
    if raw is None or not _matches_copy(root, checkout, hashlib.sha256(raw).hexdigest(), expected):
        raise ValueError("unconfirmed transferred checkout")
    return True


def accepted_states(common: Path) -> dict:
    """Only the exact anchored transfer can recognize historical state files."""
    root = common.parent
    control = root / _CONTROL
    _private(control, directory=True)
    record = decode_evidence(_text(control / "progress.json").encode())
    if not record.get("linked"):
        return {}
    check = project_mode._transition_access.get()
    if check is not None and record["phase"] == "switching":
        _require(check(root))
    else:
        _require(record["phase"] == _ACTIVE and record["active_directory"] == _identity(root / _APP))
    owner = _Downtime(root, _identity(root), _identity(common)).owner()
    _require(record["owner"] == owner and record["control"] == _identity(control)
             and _text(root / _ANCHOR) == _anchor(owner, record), "historical registration receipt changed")
    return {Path(path): (row["admin"], row["state"], record.get("work") == "in-place")
            for path, row in record["linked"].items() if row["state"]}


def legacy_inventory(project: Project, *, deadline: float, current_packets: frozenset[str] = frozenset(),
                     current_companions: frozenset = frozenset(),
                     debit: Callable[[], None] = lambda: None, payload: Callable[[int], None] = lambda _: None) -> dict:
    """Revalidate imported evidence for accounting. No imported object grants release rights."""
    if project.generation != 2:
        return {"paths": {}, "admins": {}, "refs": {}, "external": []}
    record = _active_record(project)
    _require(project.mode == "v2" and not project.profiled and record["binding"] == project.binding)
    control = project.root / _CONTROL
    budget = migration_copy.ScanBudget(debit, payload)
    from ai_task import legacy_retirement

    retired = {}
    _require(not present(control / legacy_retirement._PACKING), "unfinished legacy reserve, inspect the packing stage")
    if present(legacy_retirement.folder(project.root)):
        retired, backup = legacy_retirement.completed(project, record, deadline, budget)
    else:
        backup = migration_plan._Inventory(control / "legacy", deadline)
        _private(backup.root, directory=True)
        backup.files = migration_copy.manifest(backup.root, deadline=deadline, skip_control=False, budget=budget)
        _require(_digest(backup.files) == record["source"], "legacy backup changed, retain imported evidence")
        restored = control / "legacy.restore"
        _private(restored, directory=True)
        _require(migration_copy.manifest(restored, deadline=deadline, skip_control=False, budget=budget) == backup.files,
                 "legacy trial restore changed, retain imported evidence")
        saved = control / "saved-legacy"
        _require(migration_plan.legacy_directory(saved, offline=True) == backup.files[_APP]["mode"]
                 and migration_copy.manifest(saved, deadline=deadline, skip_control=False, budget=budget)
                 == {p.removeprefix(".ai-task/"): v for p, v in backup.files.items() if p.startswith(".ai-task/")},
                 "retained original changed, inspect legacy evidence")
    for name, row in record.get("linked", {}).items():
        if "creation" in row and name not in retired.get("trees", ()):
            key = f".ai-task/runs/{Path(name).name}/worktree-creation.json"
            _require(_matches_copy(project.root, Path(name), backup.files[key]["sha256"], row["creation"]),
                     "historical checkout identity changed")
    return migration_linked.audit(project.root, backup, record.get("linked", {}), current_packets, budget,
                                  retired=retired, current_companions=current_companions)


def _digest(data) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


def _outside(files: dict) -> dict:
    return {k: v for k, v in files.items() if k not in (_APP, _GUARD, _ANCHOR) and not k.startswith(_APP + "/")}


def _text(path: Path) -> str:
    _private(path)
    return read_local_regular_file(path, 65536).decode()


def _move(source: Path, target: Path) -> None:
    """Atomic no-replace across directories on the same local filesystem."""
    rename, flag = _rename_primitive()
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    src = os.open(source.parent, flags)
    try:
        dst = os.open(target.parent, flags)
        try:
            if rename(src, os.fsencode(source.name), dst, os.fsencode(target.name), flag):
                raise LifecycleError("cannot switch migration entries without replacement")
            os.fsync(dst)
            os.fsync(src)
        finally:
            os.close(dst)
    finally:
        os.close(src)


@dataclass(frozen=True)
class _Profile:
    project: str
    admission: int
    ledger: str
    operation: str
    body: str
    check: Callable[[], None]


@dataclass
class _Session:
    project: Project
    lease: _Lease
    deadline: float
    lock: int
    owner: dict
    record: dict
    profile: _Profile | None = None
    linked: tuple[str, ...] = ()

    @property
    def root(self):
        return self.project.root

    @property
    def control(self):
        return self.root / _CONTROL

    def check(self, root: Path) -> bool:
        _require(root == self.root and time.monotonic() < self.deadline, "wrong migration root or deadline")
        if self.profile is not None:
            self.profile.check()
        _require(os.path.samestat(os.fstat(self.lock), root.lstat())
                 and self.owner["lease"] == self.lease.continuity(root), "migration isolation lost")
        return True

    def files(self, root: Path):
        self.check(self.root)
        return migration_copy.manifest(root, deadline=self.deadline, skip_control=root == self.root)

    def verify(self):
        self.check(self.root)
        _private(self.control, directory=True)
        _require(_identity(self.control) == self.record["control"])
        _require(decode_evidence(_text(self.control / "progress.json").encode()) == self.record)
        if self.record["phase"] not in ("copy", "prepared"):
            _require(_text(self.root / _ANCHOR) == self.anchor())

    def _writing(self, *actions: str):
        if self.profile is not None:
            from ai_task.profile_transition import require_effect

            return require_effect(self, *actions)
        return None

    def anchor(self):
        return _anchor(self.owner, self.record)

    def save(self, phase: str, **fields):
        self._writing("migrate", "write", "rollback")
        self.check(self.root)
        path = self.control / "progress.json"
        if self.record:
            self.verify()
        else:
            _require(not present(path))
        next_record = dict(self.record, **fields, owner=self.owner, phase=phase)
        if self.profile is not None:
            next_record.update(operation=self.profile.operation, body=self.profile.body)
        _write_json_atomic(path, next_record)
        _sync_directory(self.control)
        self.record = next_record
        self.verify()

    def prepare(self, plan_id: str):
        self._writing("migrate")
        offline = isinstance(self.lease, _Downtime)
        result = migration_plan.plan(self.root, deadline=self.deadline, _transition=True,
                                     _reserve=not self.record, offline=offline, linked=self.linked)
        _require(result["plan_id"] == plan_id and not result["blockers"], "blocked or stale migration plan")
        if not self.record:
            self.check(self.root)
            self.control.mkdir(mode=0o700)
            _sync_directory(self.control.parent)
            links = {"linked": result["linked_worktrees"]} if self.linked else {}
            self.save("copy", plan=plan_id, control=_identity(self.control), source=_digest(result["manifest"]), **links)
        source = result["manifest"]
        _require(self.record["source"] == _digest(source))
        _require(self.record.get("linked") == result.get("linked_worktrees"))
        backup = self.control / "legacy"
        migration_copy.copy_verified(self.root, backup, source, deadline=self.deadline)
        if self.linked:
            migration_linked.copy_and_restore(self)
        self.read_restore(self.project, "legacy")
        work = self.stage(backup)
        self.check(self.root)
        binding = migration_shadow.build(self.project, work, result, deadline=self.deadline,
                                         project_id=self.profile.project if self.profile else None,
                                         workflow=_WORKFLOW if offline else None)
        replay = migration_plan.plan(self.root, deadline=self.deadline, _transition=True, _reserve=False,
                                     offline=offline, linked=self.linked)
        _require(replay["plan_id"] == plan_id and not replay["blockers"], "legacy changed during migration")
        proofs = {}
        if self.linked:
            proofs["linked"] = _stage_receipts(self.root, work, source, self.record["linked"])
        self.save("prepared", work=work.name, binding=binding, holds=_digest(result["holds"]),
                  legacy_identity=self.legacy_identity(),
                  target=_digest(self.files(work / _APP)), **proofs)

    def legacy_identity(self) -> str:
        inventory = migration_plan._Inventory(self.root, self.deadline)
        inventory.files = self.files(self.root)
        migration_plan.legacy_directory(self.root / _APP, offline=isinstance(self.lease, _Downtime))
        inventory.check_locks()
        return _digest([_identity(self.root / _APP), project_mode.state_version(self.project), inventory.bindings])

    def read_restore(self, project: Project, name: str):
        restored = self.control / (name + ".restore")
        self.verify()
        migration_plan.check_restored_git(self.root, restored, deadline=self.deadline)
        migration_shadow.check_restored(restored, project, deadline=self.deadline)

    def stage(self, backup: Path) -> Path:
        self._writing("migrate", "rollback")
        self.verify()
        work = self.control / uuid.uuid4().hex
        work.mkdir(mode=0o700)
        _sync_directory(self.control)
        app = backup / _APP
        self.check(self.root)
        migration_copy.copy_verified(app, work / _APP, self.files(app), deadline=self.deadline, skip_control=False)
        return work

    def publish(self, target: Path, content: str):
        self._writing("migrate")
        if not present(target):
            tmp = self.control / uuid.uuid4().hex
            _publish(tmp, content)
            self.check(self.root)
            _move(tmp, target)
        _require(_text(target) == content)

    def snapshot(self, reverse: bool):
        key = "v2" if reverse else "legacy"
        backup = self.control / key
        expected = self.files(backup)
        _require(_digest(expected) == self.record["reverse" if reverse else "source"])
        _require(expected == self.files(self.control / (key + ".restore")))
        if self.linked:
            migration_linked.check_external(self, live=self.record["phase"] != _ACTIVE)
        if self.record["phase"] != _ACTIVE:
            _require(_outside(expected) == _outside(self.files(self.root)), "project changed outside the transition")
        return backup

    def switch(self, reverse: bool):
        self._writing("rollback" if reverse else "migrate")
        rec = self.record
        self.verify()
        source = self.snapshot(reverse)
        work = rec["work"]
        _require(re.fullmatch("[0-9a-f]{32}", work))
        stage = self.control / work
        _private(stage, directory=True)
        saved = self.control / ("saved-v2" if reverse else "saved-legacy")
        guard = self.root / _GUARD
        app = self.root / _APP
        candidate = stage / _APP
        if isinstance(self.lease, _Downtime):
            legacy = self.control / "legacy" / _APP
            mode = migration_plan.legacy_directory(legacy, offline=True)
            original = saved if present(saved) else app
            replacement = candidate if present(candidate) else app
            _private(original if reverse else replacement, directory=True)
            _require(migration_plan.legacy_directory(replacement if reverse else original, offline=True) == mode)
        if not present(saved):
            if not reverse:
                _require(self.legacy_identity() == rec["legacy_identity"], "stale legacy identity")
            else:
                self.validate(False)
            _require(self.files(source / _APP) == self.files(app))
            _require(_digest(self.files(candidate)) == rec["target"])
            self.verify()
            _move(app, saved)
        _require(self.files(source / _APP) == self.files(saved))
        if present(candidate):
            _require(_digest(self.files(candidate)) == rec["target"])
            self.verify()
            _move(candidate, app)
        _require(_digest(self.files(app)) == rec["target"])
        self.verify()
        if reverse:
            old_guard = self.control / "saved-guard"
            if not present(old_guard):
                _require(_text(guard) == rec["binding"])
                _move(guard, old_guard)
            _require(not present(guard) and _text(old_guard) == rec["binding"])
        else:
            self.publish(guard, rec["binding"])
        self.validate(reverse)
        if isinstance(self.lease, _Downtime):
            # Recheck the independent copy and all non-runtime paths after publication.
            self.snapshot(reverse)
            _require(self.files(source / _APP) == self.files(saved), "retained source changed during switch")
            _require(not reverse and _digest(self.files(app)) == rec["target"])
            self.save(_ACTIVE, active_directory=_identity(app))
            return
        self.save("returned" if reverse else "migrated")

    def validate(self, reverse: bool):
        self.verify()
        actual = resolve_project(self.root, strict_registration=True)
        if reverse:
            _require(actual == self.project and _digest(self.files(self.root / _APP)) == self.record["target"])
        else:
            if isinstance(self.lease, _Downtime):
                _private(self.root / _APP, directory=True)
            _require(actual.mode == "v2" and actual.binding == self.record["binding"])
            if self.profile is not None:
                _require(actual.project_id == self.profile.project, "migration project changed")
            state_index.check(Journal(self.root), allow_protected=True)
            history = state_index.snapshot(actual).state["lifecycle_legacy"]
            _require(history["plan_id"] == self.record["plan"] and _digest(history["holds"]) == self.record["holds"])
            if isinstance(self.lease, _Downtime):
                _require(history.get("workflow") == _WORKFLOW and actual.generation == 2 and not actual.profiled)
                from ai_task import legacy_retirement

                retired = {}
                if present(legacy_retirement.folder(self.root)):
                    retired, _ = legacy_retirement.completed(actual, self.record, self.deadline)
                for name, row in self.record.get("linked", {}).items():
                    if "creation" in row and name not in retired.get("trees", ()):
                        receipt = self.root / _APP / "runs" / Path(name).name / "worktree-creation.json"
                        digest = hashlib.sha256(read_local_regular_file(receipt, 16384)).hexdigest()
                        _require(_matches_copy(self.root, Path(name), digest, row["creation"]),
                                 "transferred worktree identity changed")
            if self.record["phase"] == "migrated":
                _require(_digest(self.files(self.root / _APP)) == self.record["target"])
        return actual

    def apply(self, plan_id: str):
        _require(self.record.get("work") != "in-place", "repeat the original in-place migration command")
        effect = self._writing("migrate")
        if effect is not None:
            _require(effect.request.argv == ("lifecycle", "migrate", "--apply", plan_id))
        if self.record:
            _require(self.record["plan"] == plan_id, "different migration in progress")
            _require(tuple(sorted(self.record.get("linked", {}))) == self.linked,
                     "repeat the exact linked worktree list")
        if not self.record or self.record["phase"] == "copy":
            self.prepare(plan_id)
        if self.record["phase"] == "prepared":
            _require(self.legacy_identity() == self.record["legacy_identity"], "stale legacy identity")
            self.publish(self.root / _ANCHOR, self.anchor())
            self.save("switching")
        if self.record["phase"] == "switching":
            self.switch(False)
        if isinstance(self.lease, _Downtime):
            _require(self.record["phase"] == _ACTIVE and active_binding(self.project) == self.record["binding"],
                     "unfinished or trial migration, preserve all versions")
            self.check_legacy_backup()
        else:
            _require(self.record["phase"] in ("migrated", "written"), "transition needs isolated recovery")
        return self.validate(False)

    def first_write(self, args):
        from ai_task import issuance

        _require(not isinstance(self.lease, _Downtime), "the offline window cannot issue work")
        effect = self._writing("write")
        if effect is not None:
            from ai_task import profile_transition

            profile_transition._arguments(effect, args)
        _require(args.command == "run" and args.dry_run is True and not args.issue_only
                 and not getattr(args, "isolated", False), "only a dry run can be exported")
        _require(self.record.get("phase") == "migrated", "first write already attempted")
        project = self.validate(False)
        _require(_digest(self.files(self.root / _APP)) == self.record["target"])
        self.save("writing")
        if effect is None:
            result = issuance.issue_run(project, args)
        else:
            with profile_transition.issuing(self, project, args):
                result = issuance.issue_run(project, args)
        self.validate(False)
        self.save("written")
        return result

    def check_legacy_backup(self):
        from ai_task import legacy_retirement

        if present(legacy_retirement.folder(self.root)):
            # validate() checks the compressed reserve against the original anchor.
            legacy_retirement.guard(self.root)
            return
        original = self.snapshot(False)
        _require(migration_plan.legacy_directory(original / _APP, offline=True)
                 == migration_plan.legacy_directory(self.control / "saved-legacy", offline=True)
                 and self.files(original / _APP) == self.files(self.control / "saved-legacy"),
                 "retained legacy changed")

    def rollback(self):
        self._writing("rollback")
        _require(not isinstance(self.lease, _Downtime), "manual migration is one way")
        if self.record["phase"] in ("migrated", "writing", "written"):
            self.verify()
            live = self.files(self.root)
            self.save("export", reverse=_digest(live))
        if self.record["phase"] == "export":
            live = self.files(self.root)
            _require(_digest(live) == self.record["reverse"], "changed v2, preserve both versions")
            migration_copy.copy_verified(self.root, self.control / "v2", live, deadline=self.deadline)
            original = self.snapshot(False)
            project = self.validate(False)
            self.read_restore(project, "v2")
            work = self.stage(original)
            self.check(self.root)
            migration_shadow.export_legacy(project, work, original / _APP, deadline=self.deadline)
            _require(self.files(self.root) == live)
            self.save("returning", work=work.name, target=_digest(self.files(work / _APP)))
        if self.record["phase"] == "returning":
            self.switch(True)
        _require(self.record["phase"] == "returned", "complete the interrupted migration before rollback")
        return self.validate(True)


@contextmanager
def _locked(root: Path, deadline: float, *, profile: _Profile | None = None,
            offline: bool = False) -> Iterator[_Session]:
    from ai_task import profile_scope

    if profile is not None or profile_scope._current.get() is not None:
        from ai_task.profile_transition import require_request

        require_request(root, profile)
    _require(math.isfinite(deadline) and time.monotonic() < deadline and root.resolve() == root)
    project = project_mode._coordinator(root)
    _require(project.root == root and project.common == root / ".git", "primary Git checkout required")
    _require(not offline or profile is None, "offline profile crossover")
    with (nullcontext(_offline(root)) if offline else _exclusive(root, deadline)) as lease:
        import fcntl

        lock = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            identity = lease.continuity(root)
            _require(isinstance(identity, str) and identity, "isolation unavailable")
            owner = {"lease": identity, "root": str(root), "directory": _identity(root), "git": _identity(project.common)}
            if offline:
                owner = lease.owner()
            if profile is not None:
                owner.update(profile=profile.project, admission=profile.admission, ledger=profile.ledger)
            session = _Session(project, lease, deadline, lock, owner, {}, profile)
            session.check(root)
            if present(session.control):
                _private(session.control, directory=True)
                session.record = decode_evidence(_text(session.control / "progress.json").encode())
                _require(canonical_json(session.record["owner"]) == canonical_json(owner), "migration isolation history lost")
                session.verify()
            else:
                _require(not present(root / _ANCHOR), "migration records missing")
            access = project_mode._transition_access.set(session.check)
            try:
                yield session
                session.verify()
            finally:
                project_mode._transition_access.reset(access)
        except (OSError, ValueError, KeyError, TypeError, RecursionError, sqlite3.Error, subprocess.SubprocessError) as exc:
            raise LifecycleError("migration busy or incomplete, retain all copies for inspection") from exc
        finally:
            os.close(lock)


def apply(root: Path, plan_id: str, *, deadline: float) -> Project:
    _require(re.fullmatch("[0-9a-f]{64}", plan_id), "exact migration plan required")
    with _locked(root, deadline) as session:
        return session.apply(plan_id)


def rollback(root: Path, *, deadline: float) -> Project:
    with _locked(root, deadline) as session:
        _require(session.record, "no migration to reverse")
        try:
            return session.rollback()
        except (LifecycleError, OSError, ValueError, KeyError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
            raise LifecycleError(f"rollback blocked: {exc}. Preserve v2 and inspect {session.control}") from exc


def preview(root: Path, *, deadline: float, offline: bool = False, linked: tuple[str, ...] = ()) -> dict:
    report = migration_plan.plan(root, deadline=deadline, offline=offline, linked=linked)
    report.pop("manifest")
    return report


def first_dry_run(root: Path, task: str, run_id: str, *, deadline: float) -> dict:
    """Exercise one representable write. Failure after intent permits only isolated recovery."""
    from ai_task import cli

    with _locked(root, deadline) as session:
        args = cli.build_parser().parse_args(["--repo", str(root), "run", task, "--dry-run", "--run-id", run_id])
        return session.first_write(args)
