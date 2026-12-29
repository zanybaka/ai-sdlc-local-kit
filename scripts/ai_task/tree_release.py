"""Preserve, reconstruct and release one accepted v2 checkout under a continuous grant."""

from __future__ import annotations

import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ai_task import state_index, tree_archive
from ai_task.issuance import (
    _check,
    _digest,
    _hash,
    _verify_receipt,
    read_issue_config,
    read_issue_policy,
    state_lock_v2,
)
from ai_task.local_storage import (
    decode_evidence,
    linked_worktree_registration,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.maintenance_budget import current_budget
from ai_task.preservation import _safe_relative
from ai_task.project_mode import LifecycleError, _identity, _private, present
from ai_task.resource_journal import _row, _sync_directory, canonical_json
from ai_task.run_acceptance import indexed_acceptance
from ai_task.worktree_maintenance import _keep_paths, _reason
from ai_task.writer_barrier import Preservation

_STEPS = ("objects", "refs", "receipt", "restore", "remove")
_CAPTURE_REFS = 4096


def _equal(left, right, message: str) -> None:
    _check(canonical_json(left) == canonical_json(right), message)


def _require_results(source: Path, keep: list[str]) -> None:
    for name in keep:
        path = source / _safe_relative(name)
        _check(path != source and path.parent.resolve() == path.parent and present(path),
               "declared ignored result missing or aliased")


def _storage(common: Path, deadline: float) -> None:
    """Stay on the common local volume. Git reads and writes objects, refs and reflogs."""
    device = common.stat().st_dev
    pending = [common / "objects", common / "refs"]
    if present(common / "logs"):
        pending.append(common / "logs")
    remaining = 100000
    while pending:
        folder = pending.pop()
        info = require_local_metadata(folder)
        _check(stat.S_ISDIR(info.st_mode) and info.st_dev == device and not os.path.ismount(folder),
               "redirected Git storage")
        with os.scandir(folder) as entries:
            for entry in entries:
                remaining -= 1
                _check(remaining >= 0 and time.monotonic() < deadline, "Git storage inspection bound")
                item = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(item.st_mode):
                    pending.append(Path(entry.path))
                else:
                    _check(item.st_dev == device and stat.S_ISREG(item.st_mode) and item.st_nlink == 1
                           and not entry.name.endswith(".lock"), "aliased Git data or lock")


def _locks(common: Path, admin: Path, ref: str, operation_id: str | None) -> None:
    """Git owns its prepared archive locks only inside the ref transaction."""
    for directory in (common, admin):
        if directory == admin and not present(directory):
            continue
        with os.scandir(directory) as entries:
            for index, item in enumerate(entries):
                _check(index < 4096 and not item.name.endswith(".lock") and item.name != "locked",
                       "Git lock or oversized administrative directory")
    _check(not present(common / (ref + ".lock")), "Git branch lock")
    if operation_id:
        base = common / "refs/ai-task/preserved" / operation_id
        for name in ("head.lock", "tree.lock"):
            _check(not present(base / name), "archive ref lock")


def _check_mounts(root: Path) -> None:
    """Linux bind mounts may alias unrelated data on the very same device."""
    if sys.platform == "darwin":
        return  # Local APFS only. Per-entry device and directory checks still apply.
    _check(sys.platform == "linux", "mount verification unavailable")
    with Path("/proc/self/mountinfo").open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    _check(raw.endswith(b"\n") and len(raw) <= 1024 * 1024, "incomplete mount table")
    prefix = os.fsencode(root) + b"/"
    for line in raw.split(b"\n")[:-1]:
        fields = line.split(b" ")
        _check(len(fields) >= 10 and b"-" in fields and fields[4].startswith(b"/"), "invalid mount table")
        mount = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), fields[4])
        _check(not mount.startswith(prefix), "nested mount under project")


def _admin_evidence(admin: Path, head: str, deadline: float) -> str:
    """Native removal also deletes the worktree-specific Git directory."""
    entries = {}
    folders = [admin]
    device = admin.parent.stat().st_dev
    for folder in folders:
        with os.scandir(folder) as children:
            for child in children:
                path = Path(child.path)
                name = path.relative_to(admin).as_posix()
                info = tree_archive._metadata(path, device)
                _check(time.monotonic() < deadline,
                       "unsupported Git metadata or inspection deadline")
                if name in {"logs", "refs", "refs/worktree"} and stat.S_ISDIR(info.st_mode):
                    folders.append(path)
                else:
                    _check(name in {"gitdir", "commondir", "HEAD", "index", "logs/HEAD", "ORIG_HEAD", "COMMIT_EDITMSG"}
                           and stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                           "unknown or unsafe checkout administration data")
                entries[name] = [info.st_ino, info.st_size, info.st_ctime_ns]
    if "COMMIT_EDITMSG" in entries:
        message = read_local_regular_file(admin / "COMMIT_EDITMSG", 1024 * 1024)
        committed = tree_archive.git(admin, "cat-file", "commit", head, deadline=deadline)
        _check(committed.partition(b"\n\n")[2] == message, "unpublished commit message")
    # A reset or detached checkout may leave the last reference to a commit
    # in the private administration directory. Keep that checkout intact.
    history = set()
    if "ORIG_HEAD" in entries:
        history.add(read_local_regular_file(admin / "ORIG_HEAD", 128).strip())
    if "logs/HEAD" in entries:
        for line in read_local_regular_file(admin / "logs/HEAD", 1024 * 1024).splitlines():
            old, new, _ = line.split(b" ", 2)
            history.update((old, new))
    history.difference_update((b"0" * 40, head.encode()))
    if history:
        _check(len(history) <= 1024 and all(re.fullmatch(rb"[0-9a-f]{40}", oid) for oid in history),
               "unsupported checkout history")
        extra = tree_archive.git(admin, "rev-list", "--max-count=1", "--stdin",
                                 data=b"\n".join([*sorted(history), b"^" + head.encode(), b""]), deadline=deadline)
        _check(not extra, "checkout reflog retains a unique commit")
    return _digest(entries)


def _removal_seconds(archive, registration):
    entries, size = archive["entries"], archive["bytes"]
    _check(type(entries) is int and 0 <= entries <= 100000 and type(size) is int and 0 <= size <= 128 * 1024**2,
           "checkout exceeds native removal bound")
    if registration:
        # Git also removes products verified separately from the archive.
        restored = registration.get("external_restore")
        groups = [(restored or registration["installation"])["dependencies"]]
        if restored and restored["root_finder"]:
            entries += 1
            size += restored["root_finder_bytes"]
        if "build" in registration:
            groups.append(registration["build"]["builds"])
        for item in groups:
            entries += item["entries"]
            size += item["bytes"]
    required = 0.25 + entries / 10000 + size / (128 * 1024**2)
    _check(required <= tree_archive._GIT_SECONDS, "checkout exceeds Git removal timeout")
    return required


class _Release:
    def __init__(self, grant: Preservation):
        self.grant = grant
        self.store = grant._store
        self.deadline = grant._deadline
        self.rid = grant._barrier["resource_id"]
        grant.require_release(self.store, self.rid)
        self.root = self.store.project.root
        _check_mounts(self.root)
        self.common = self.root / ".git"
        self.row = self.store.resource(self.rid)
        self.owner = self.row["producer"]
        self.ref = self.row["ref"]
        self.source = self.root / self.row["path"]
        _check(self.store.project.worktrees and self.row["kind"] == "worktree"
               and self.row["status"] == "live" and self.row["ready"] == 0
               and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", self.owner)
               and self.row["path"] == f".ai-task/worktrees/{self.owner}"
               and self.source.resolve() == self.source and self.ref.startswith("refs/heads/"),
               "expected a live issued worktree")
        self.issue = self.store.find_operation(self.rid, "issue", 1)
        _check(self.issue is not None and self.issue["phase"] == "confirmed", "missing worktree issuance")
        self.issuer = self.issue["operation_id"]
        self.op = None
        self.continuity = grant.continuity()
        self.authority = self._authority(full=True)
        _storage(self.common, self.deadline)
        oid = grant._barrier["operation_id"]
        if oid is None:
            self.admin, _ = linked_worktree_registration(self.root, self.source)
            self.inventory = self._inventory(True)
            fingerprint = tree_archive.fingerprint(self.root, self.source, deadline=self.deadline)
            self._guard()
            self.op = grant.begin(
                1, epoch=self.row["epoch"], revision=self.row["revision"],
                preconditions={"continuity": self.continuity, "inventory": self.inventory,
                               "fingerprint": fingerprint, "authority": self.authority,
                               **({"rework": self.window.rework} if self.window and self.window.rework else {}),
                               **({"restore_plan": self.window.plan_id} if self.window and self.window.external else {})},
            )
        else:
            self.op = self.store.operation(oid)
            expected = self.op["preconditions"]
            _check(self.op["version"] == 1 and self.continuity == expected["continuity"]
                   and expected["authority"] == self.authority, "preservation authority or continuity changed")
            self.inventory = expected["inventory"]
            self.admin = self.common / "worktrees" / self.inventory["admin"]
            _check(self.admin.parent == self.common / "worktrees" and self.admin.name not in (".", ".."),
                   "invalid preserved registration")
        self.binding = {"owner": self.owner, "resource_id": self.rid,
                        "operation_id": self.op["operation_id"], "epoch": self.op["epoch"]}
        self.target = self.store.project.directory / (self.op["operation_id"] + ".restored")
        self.cursor = self.op["cursor"] or {"done": {}, "pending": None}

    def _authority(self, *, full: bool) -> str:
        """Check witnesses independent of the checkout, including after native removal."""
        from ai_task import wave_retirement

        store, row = self.store, self.row
        self.window = wave_retirement.current(store.project, self.rid)
        with state_lock_v2(store.project, indexed=True):
            _verify_receipt(store, row, self.issue, row["identity"])
            state = (self.window.projection(store, self.owner, full) if self.window
                     else state_index.projection(store, self.owner))
            registry = self.root / ".ai-task/artifact-lifecycle.json"
            if present(registry):
                pins = decode_evidence(read_local_regular_file(registry, 4 * 1024 * 1024))
                _check(isinstance(pins["items"], dict) and all(isinstance(item, dict)
                       for item in pins["items"].values()), "invalid artifact protection")
            # Reconstruct the issuance and independent decision at admission
            # and before destructive action. Between them both state and
            # decision must have the same digest, even for a resumed intent.
            if full:
                self.run_record = self.window.run if self.window else indexed_acceptance(store, state, self.owner)
            run = self.run_record
            _check(run["worktree_resource"] == self.rid and run["worktree_path"] == row["path"]
                   and self.ref == "refs/heads/" + run["worktree_branch"]
                   and ((run["status"] == "done" and run["verdict"] == "approve")
                        or (self.window and self.window.rework and run["status"] == "superseded"
                            and run["verdict"] == "rework" and self.window.revision == self.window.rework["revision"])),
                   "checkout has no corresponding acceptance")
            reason = _reason(self.root, state, run)
            if reason:
                raise LifecycleError(reason)
            leases = state.get("leases", {})
            _check(run["task_id"] not in leases and all(lease.get("run_id") != self.owner for lease in leases.values()),
                   "checkout lease remains")
            selected = read_issue_config(self.root).get("default_policy", "default")
            policy, identity = read_issue_policy(self.root, selected, detect_stacks=False)
            cleanup = policy["cleanup"]
            if self.window:
                _check(cleanup.get("guaranteed_wave_downtime") is True, "wave downtime disabled")
            _check(cleanup.get("maintain_terminal_worktrees") is True
                   and cleanup.get("remove_worktree_on_complete") is True
                   and identity == (row["policy"]["policy"], row["policy"]["policy_hash"]),
                   "worktree maintenance disabled or policy changed")
            self.keep = _keep_paths(cleanup, run)
            with store._transaction(write=False, deadline=self.deadline) as db:
                current = _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (self.rid,)).fetchone())
                original = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (self.issuer,)).fetchone())
                _equal(current, row, "worktree ownership or protection changed")
                _equal(original, self.issue, "issuance changed")
                if self.window:
                    decision = self.window.digest
                else:
                    decision = dict(db.execute("SELECT * FROM acceptances WHERE run=?", (self.owner,)).fetchone())
                records = db.execute("""SELECT * FROM resources WHERE producer=? AND kind='artifact'
                                     AND status!='released' LIMIT 1025""", (self.owner,))
                for index, item in enumerate(records):
                    artifact = _row(item)
                    _check(index < 1024 and artifact["status"] == "live" and not artifact["protection"]
                           and artifact["policy"].get("retention") == "temporary"
                           and artifact["policy"].get("transition") == run["transition_id"],
                           "protected or unverified run artifact")
        marker = store.project.directory / self.issuer / "exit.json"
        _check(_hash(read_local_regular_file(marker, 16384, expected=_private(marker))) == row["identity"]["exit"]
               and _identity(self.source.parent) == self.issue["preconditions"]["parent"],
               "checkout producer or parent changed")
        return _digest({"state": state, "row": row, "issue": self.issue, "decision": decision})

    def _inventory(self, exists: bool) -> dict:
        _locks(self.common, self.admin, self.ref, self.op["operation_id"] if self.op else None)
        config = tree_archive.reject_unsafe_git(self.root, deadline=self.deadline, allow_shared=True)
        # Include the issued branch and request one extra row to detect truncation.
        refs = tree_archive.git(self.root, "for-each-ref", f"--count={_CAPTURE_REFS + 2}",
                                "--format=%(refname) %(objectname) %(objecttype) %(symref)", self.ref, "refs/ai-task/capture",
                                deadline=self.deadline).splitlines()
        _check(len(refs) <= _CAPTURE_REFS + 1, "checkpoint reference bound exceeded")
        branch = [line for line in refs if line.startswith(self.ref.encode() + b" ")]
        _check(len(branch) == 1 and branch[0].endswith(b" commit "), "lost or symbolic issued branch")
        head = branch[0].split()[1].decode("ascii")
        registrations = tree_archive.git(self.root, "worktree", "list", "--porcelain", "-z",
                                         deadline=self.deadline).split(b"\0\0")
        wanted = b"worktree " + os.fsencode(self.source)
        owners = [record for record in registrations if wanted in record.split(b"\0")
                  or b"branch " + self.ref.encode() in record.split(b"\0")]
        _check(owners == ([wanted + f"\0HEAD {head}\0branch {self.ref}".encode()] if exists else []),
               "checkout has a conflicting or live registration")
        evidence = {"head": head, "refs": _hash(b"\n".join(refs)), "admin": self.admin.name,
                    "others": _hash(b"\0\0".join(record for record in registrations if record not in owners))}
        if config is not None:
            evidence["shared_config"] = config
        if exists:
            _require_results(self.source, self.keep)
            admin, pointers = linked_worktree_registration(self.root, self.source)
            identity = self.row["identity"]
            _check(self.admin == admin and identity["directory"] == _identity(self.source)
                   and identity["registration"] == _identity(admin) and identity["ref"] == self.ref
                   and identity["pointers"] == _hash(b"\0".join(pointers.values())),
                   "checkout or Git registration replaced")
            evidence["metadata"] = _admin_evidence(admin, head, self.deadline)
        return evidence

    def _guard(self, *, prepared: bool = False, full: bool = False) -> None:
        self.grant.require_release(self.store, self.rid)
        _check(self.grant.continuity() == self.continuity and self.authority == self._authority(full=full),
               "preservation authority or continuity changed")
        _locks(self.common, self.admin, self.ref, None if prepared or not self.op else self.op["operation_id"])
        self.grant.require_release(self.store, self.rid)

    def _advance(self, **fields) -> None:
        op = self.op
        self.op = self.grant.advance(op["operation_id"], epoch=op["epoch"], revision=op["revision"], **fields)

    def _progress(self, **fields) -> None:
        cursor = {**self.cursor, **fields}
        self._advance(phase="pending", cursor=cursor)
        self.cursor = cursor

    @contextmanager
    def _effect(self, name: str, expected: dict) -> Iterator[Callable[[], bool]]:
        """Replay the same prefix read-only. Only the exact pending action may write."""
        if name != "remove":
            _check(expected["fingerprint"] == self.op["preconditions"]["fingerprint"],
                   "source changed before capture")
        done = self.cursor["done"]
        previous = name in done
        digest = _digest(expected)
        if previous:
            _check(done[name] == digest, "conflicting effect replay")
        else:
            pending = {"name": name, "expected": expected}
            _check(len(done) < len(_STEPS) and name == _STEPS[len(done)]
                   and set(done) == set(_STEPS[:len(done)]), "out of order release step")
            if self.cursor["pending"] is None:
                self._guard()
                self._progress(pending=pending)
            else:
                _equal(self.cursor["pending"], pending, "changed release effect")

        def check() -> bool:
            self._guard(prepared=name == "refs")
            return previous

        self._guard()
        yield check
        if not previous:
            self._guard()
            fields = {"restored": _identity(self.target)} if name == "restore" else {}
            if self.window and name == "restore":
                fields["trial_proof"] = tree_archive.trial_proof(self.root, expected, self.target)
            self._progress(done={**done, name: digest}, pending=None, **fields)

    def _proof(self, archive: dict, *, exists: bool) -> None:
        _check(archive["head"] == self.inventory["head"]
               and archive["fingerprint"] == self.op["preconditions"]["fingerprint"],
               "archive does not match the sealed checkout")
        _equal({key: archive[key] for key in self.binding}, self.binding, "foreign recovery archive")
        tree_archive.check_trial(self.root, archive, self.target, self.cursor, deadline=self.deadline)
        if exists:
            tree_archive.verify(self.root, archive, deadline=self.deadline, source=self.source)
            _equal(self._inventory(True), self.inventory, "checkout, branch or checkpoint changed")
        else:
            _check(not present(self.source) and not present(self.admin), "checkout or registration still present")
            expected = {key: value for key, value in self.inventory.items() if key != "metadata"}
            _equal(self._inventory(False), expected, "branch or checkpoint changed after native removal")
            if "retired_trial" not in self.cursor:
                _require_results(self.target, self.keep)
        self._guard(full=True)

    def _native_remove(self) -> None:
        """Only the live pending removal can consume the sealed checkout."""
        op = self.store.operation(self.op["operation_id"])
        _equal(op, self.op, "changed removal authorization")
        _check(op["phase"] == "pending" and op["cursor"]["pending"]["name"] == "remove",
               "no native removal intent")
        archive = op["cursor"]["archive"]
        _check(op["cursor"]["pending"]["expected"]["archive"] == _digest(archive),
               "native removal archive changed")
        meter = current_budget()
        before = meter.usage() if meter else {}
        self._proof(archive, exists=True)
        if self.window:
            self.window.check_trial(self.target)
            self.window.check_source()
            self._guard(full=True)
        _check_mounts(self.root)
        if meter:
            # Three restore proofs remain (after Git, confirmation and handoff).
            # The live-source proof above also reads the checkout itself.
            after = meter.usage()
            payload = after["metadata_bytes"] - before["metadata_bytes"] - (after["sqlite_bytes"] - before["sqlite_bytes"])
            reads = after["metadata_reads"] - before["metadata_reads"]
            capacity = meter.journal_capacity(self.store.project.database, extra_bytes=3 * payload, extra_reads=3 * reads)
            git_left = meter.remaining("git_calls")
            _check(capacity >= 80 and git_left >= 96,
                   "insufficient journal or Git reserve for native removal and handoff "
                   f"(journal capacity {capacity}/80, Git calls {git_left}/96)")
        # Reserve time to reap the bounded Git process and record the result.
        from ai_task.wave_retirement import products

        required = _removal_seconds(archive, products(self.root, self.source) if self.window else None)
        end = min(self.deadline, meter.deadline if meter else self.deadline) - 1
        _check(end - time.monotonic() >= required, "insufficient time for bounded native removal")
        tree_archive.git(self.root, "worktree", "remove", "--force", "--", str(self.source), deadline=end)
        if self.window:
            self._proof(archive, exists=False)
            self.window.check_trial(self.target)
            identity = tree_archive.discard_trial(self.root, archive, self.target, self.cursor, deadline=self.deadline)
            self._progress(retired_trial=identity)

    def run(self) -> dict:
        present_at_entry = present(self.source)
        if present_at_entry:
            _check("remove" not in self.cursor["done"], "checkout replaced after removal")
            _equal(self._inventory(True), self.inventory, "checkout, branch or checkpoint changed")
            archive = tree_archive.capture(self.root, self.source, self.binding, deadline=self.deadline, effect=self._effect)
            _check(archive["fingerprint"] == self.op["preconditions"]["fingerprint"],
                   "source changed during preservation")
            if "archive" not in self.cursor:
                self._progress(archive=archive)
            _equal(archive, self.cursor["archive"], "preserved archive changed")
            tree_archive.restore(self.root, archive, self.target, deadline=self.deadline, effect=self._effect)
            _storage(self.common, self.deadline)
            _equal(self._inventory(True), self.inventory, "checkout changed before removal intent")
        else:
            _check("remove" in self.cursor["done"] or (self.cursor["pending"] or {}).get("name") == "remove",
                   "checkout disappeared without removal intent")
            archive = self.cursor["archive"]

        expected = {"before": self.inventory, "after": {"checkout": False, "registration": False},
                    "archive": _digest(archive), "restored": self.cursor["restored"]}
        with self._effect("remove", expected) as check:
            if present_at_entry:
                _check(not check(), "checkout reappeared after release")
                self._native_remove()
            _sync_directory(self.source.parent)
            if present(self.admin.parent):
                _sync_directory(self.admin.parent)
            _sync_directory(self.common)
            self._proof(archive, exists=False)
        receipt = {**archive, "released": True, "kind": "worktree"}
        if self.op["phase"] != "confirmed":
            self._advance(phase="confirmed", receipt=receipt)
            self._proof(archive, exists=False)
        self.grant.complete(self.op["operation_id"], epoch=self.op["epoch"],
                            revision=self.op["revision"], receipt=receipt)
        return receipt


def verify_retirement(grant: Preservation) -> None:
    """Reconstruct evidence at the commit boundary, without replaying any effects."""
    _check(grant._barrier.get("operation_id") is not None, "missing retirement binding")
    attempt = _Release(grant)
    op = attempt.op
    _check(op["phase"] == "confirmed" and "remove" in attempt.cursor["done"]
           and attempt.cursor["pending"] is None, "incomplete worktree removal")
    archive = attempt.cursor["archive"]
    _equal(op["receipt"], {**archive, "released": True, "kind": "worktree"}, "changed retirement receipt")
    attempt._proof(archive, exists=False)


def release_worktree(grant: Preservation) -> dict:
    """The caller must hold seal_for_preservation through clean context exit."""
    try:
        return _Release(grant).run()
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise LifecycleError("unverified worktree release, inspect retained evidence") from exc
