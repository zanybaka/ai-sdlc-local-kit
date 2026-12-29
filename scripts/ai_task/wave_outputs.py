"""Revalidate a published project output for one ordinary, guaranteed idle window."""

from __future__ import annotations

import hashlib
import json
import time
from contextvars import ContextVar
from pathlib import Path

from ai_task import (
    generation_queue,
    runtime_state,
    tree_archive,
    wave_retirement,
    writer_barrier,
)
from ai_task.generation_files import after_removal, entry
from ai_task.generation_pages import read_frame
from ai_task.issuance import _check, _digest, state_lock_v2
from ai_task.local_storage import (
    decode_evidence,
    open_local_regular_file,
    read_local_regular_file,
)
from ai_task.maintenance_budget import BudgetExceeded, charge_metadata
from ai_task.project_mode import WORKTREE_PASS_BYTES, LifecycleError, _private, present
from ai_task.project_outputs import _registry
from ai_task.publication import _relative, _retained_files
from ai_task.worktree_lock import worktree_maintenance_lock

_current = ContextVar("ordinary_output", default=None)


def _frame_charge(size):
    charge_metadata(size)
    return True


def _remaining(batch, row, cursor):
    """Read the entire remaining set before a new grant, including after process loss."""
    project = batch.store.project
    proof = row["identity"]
    pages = proof["pages"]
    records = pages["records"]
    _check(0 < records <= batch.entries, f"reserve at least {records} entries for output verification")
    batch.entries -= records
    path = project.directory / proof["manifest"]
    raw = read_local_regular_file(path, WORKTREE_PASS_BYTES, expected=_private(path))
    _check(hashlib.sha256(raw).hexdigest() == proof["sha256"], "output manifest changed")
    _retained_files(raw, row["policy"]["sha256"])
    expected = decode_evidence(raw)
    expected["."] = proof["directory"]
    removed = {}
    pending = cursor.get("pending")
    first = cursor.get("confirmed", 0)
    _check(len(expected) == records and type(first) is int and 0 <= first <= records,
           "invalid published output progress")
    live = []
    position = {"offset": 0, "digest": pages["first"]}
    pages_path = path.with_suffix(".pages")
    with open_local_regular_file(pages_path, expected=_private(pages_path)) as stream:
        for i in range(records):
            _check(time.monotonic() < batch.deadline, "output verification deadline")
            if i == first and cursor:
                _check(cursor["next"] == position, "output continuation changed")
            record, position = read_frame(stream.fileno(), position, pages["pages_version"], _frame_charge)
            identity = record["identity"]
            _check(expected.pop(record["name"]) == identity, "output entry differs from manifest")
            if i < first:
                removed = after_removal(record)
                continue
            if i == first and pending is not None:
                _check(pending == {"name": record["name"], "digest": cursor["next"]["digest"]},
                       "output intent changed")
                with entry(project.root, row, record, batch.deadline, recovering=True, recheck=True) as probe:
                    if probe[2]:
                        removed = after_removal(record)
                        continue
            if len(identity) == 8:
                _check(0 <= identity[4] <= batch.payload, "insufficient output verification bytes")
                batch.payload -= identity[4]
            with entry(project.root, row, record, batch.deadline, removed=removed):
                live.append(record)
    _check(not expected and position["digest"] is None, "incomplete output manifest")
    if not live:
        _check(not present(project.root / row["path"]), "output reappeared")
    return live


def _check_path(store, row, deadline):
    from ai_task.v2_inventory import _canonical

    root = store.project.root
    path = row["path"]
    key = _canonical(path)
    _check(_relative(path).parts[0].casefold() != ".ai-task" and key == row["canonical"],
           "protected or aliased output root")

    def disjoint(other):
        other = _canonical(_relative(other).as_posix())
        return not (other == key or key.startswith(other + "/") or other.startswith(key + "/"))

    for item in _registry(root)["outputs"].values():
        _check(all(disjoint(name) for name in item["generations"]), "legacy output retained")
    with store._transaction(write=False, deadline=deadline) as db:
        inputs = db.execute("""SELECT DISTINCT json_extract(policy,'$.source'), json_extract(policy,'$.manifest')
                               FROM resources WHERE kind IN ('project-output','artifact') AND status!='released'""")
        for source, manifest in inputs:
            charge_metadata(len(source) + len(manifest))
            _check(disjoint(source) and disjoint(manifest), "output still used as a producer input")
    tree_archive.reject_unsafe_git(root, deadline=deadline, allow_shared=True)
    _check(not tree_archive.git(root, "ls-files", "-z", "--", ":(icase,literal)" + path, deadline=deadline)
           and not tree_archive.git(root, "ls-tree", "-z", "HEAD", "--", ":(literal)" + path, deadline=deadline),
           "Git owns output path")


class _Window:
    """One exact producer and remainder under a continuously held maintenance lock."""

    def __init__(self, batch, lock, rid):
        self.lock = lock
        self.store = store = batch.store
        self.root = store.project.root
        self.rid = rid
        self.deadline = batch.deadline
        self.pending = None
        row = store.resource(rid)
        _check(row["kind"] == "project-output", "only published output generations")
        self.target = self.root / row["path"]
        operation = store.find_operation(rid, "preserve", 1)
        cursor = (operation or {}).get("cursor") or {}
        self.groups = writer_barrier._external_groups(store, self.deadline, operation and operation["operation_id"])
        for writer, children in self.groups:
            wave_retirement._finished(writer, children, project=store.project)
        _check_path(store, row, self.deadline)
        kept = store.resource(store.output_head(row["policy"]["name"])["current"])
        control = _remaining(batch, kept, {})
        newer = kept
        for _ in range(1, row["policy"]["keep"]):
            published = store.find_operation(newer["resource_id"], "publish", 1)
            newer = store.resource(published["preconditions"]["previous"])
            _remaining(batch, newer, {})
        self.records = _remaining(batch, row, cursor)
        # Bind the journal to this publication. Every new window rechecks
        # the full suffix above, regardless of earlier successful reads.
        self.key = _digest({"ordinary-output-v1": row["identity"]})
        self.index = 0
        if self.records:
            witness = next((r["name"] for r in self.records if len(r["identity"]) == 8), None)
            if witness is not None:
                wave_retirement.check_handles(self.target, witness, self.deadline)
            else:
                file = next(r["name"] for r in control if len(r["identity"]) == 8)
                wave_retirement.check_handles(self.target.parent, Path(kept["path"]).name + "/" + file, self.deadline)
        _check(wave_retirement.enabled(store.project), "downtime policy changed")

    def continuity(self):
        return self.key

    def exclusive(self):
        with worktree_maintenance_lock(self.root, held=self.lock, create=False):
            return _current.get() is self and time.monotonic() < self.deadline

    def authorizes_release(self, rid):
        return self.rid == rid and self.exclusive()

    def revoked(self, writer, processes):
        wave_retirement._finished(writer, processes, project=self.store.project)
        return (writer, processes) in self.groups

    def coordinator_absent(self, owner):
        wave_retirement._absent(json.loads(owner)["pid"])
        return True

    def generation_snapshot(self, rid):
        _check(self.authorizes_release(rid), "output window closed")
        if self.pending is not None:
            _check(not present(self.pending), "output removal not confirmed")
            self.pending = None
            self.index += 1
        return _digest({"publication": self.key, "remaining": len(self.records) - self.index})

    def admit_removal(self, rid, record):
        _check(self.authorizes_release(rid) and self.pending is None and self.records[self.index] == record,
               "unverified output effect")
        self.pending = self.target / record["name"]


def current(project, rid):
    window = _current.get()
    if window is not None:
        _check(window.store.project == project and window.authorizes_release(rid), "wrong output window")
    return window


def _output_turns(store, max_runs, whole_wave, ceiling):
    """Schedule only. Neither ticket nor class preference grants a release."""
    with store._transaction(write=False) as db:
        if not db.execute("""SELECT 1 FROM resources WHERE kind='worktree' AND status='live'
                             AND json_extract(policy, '$.workflow')=1 LIMIT 1""").fetchone():
            return max_runs
        if whole_wave and max_runs > 1:
            # One slot suffices for worker progress. Automatic calls have
            # independent worker budgets and still visit every candidate.
            return max_runs - 1
        if not generation_queue._eligible(db, "project-output", ceiling, outputs_only=True):
            return 0
    # When a single attempt or a shared deadline can exhaust the pass, yield
    # the next window before admission. Even a refusal consumes the turn.
    with store._transaction() as db:
        first = db.execute("SELECT next_kind FROM close_clock WHERE id=1").fetchone()[0]
        other = "generation" if first == "worktree" else "worktree"
        db.execute("UPDATE close_clock SET next_kind=? WHERE id=1", (other,))
    return 0 if first == "worktree" else max(1, max_runs - 1)


def sweep(batch, lock, max_runs, *, whole_wave):
    """At most one ordinary turn per producer. Reconcile a held output first."""
    from ai_task.v2_inventory import validate_queue

    store = batch.store
    with store._transaction(write=False) as db:
        if not db.execute("SELECT 1 FROM generation_queue WHERE kind='project-output' LIMIT 1").fetchone():
            return
        validate_queue(db, ordinary=True)
        status = writer_barrier._status(db)
        ceiling = db.execute("SELECT tick FROM generation_clock WHERE id=1").fetchone()[0]
    if not wave_retirement.enabled(store.project):
        return
    with state_lock_v2(store.project, indexed=True):
        wave_retirement.check_idle_state(runtime_state.project_view(runtime_state._snapshot(store).state))
        if status["phase"] == "open":
            max_runs = _output_turns(store, max_runs, whole_wave, ceiling)
    for _ in range(max_runs):
        if batch.entries < 3 or not batch.payload or time.monotonic() + 0.1 >= batch.deadline:
            return
        with state_lock_v2(store.project, indexed=True):
            if status["phase"] != "open":
                row = store.resource(status["resource_id"])
                if row["kind"] != "project-output":
                    return
                turn = row
            else:
                turn = generation_queue.take(store, ceiling=ceiling, deadline=batch.deadline, outputs_only=True)
                if not turn:
                    return
            batch.attempts += 1
            batch.entries -= 1
        rid = turn["resource_id"]
        path = store.resource(rid)["path"]
        try:
            with state_lock_v2(store.project, indexed=True):
                before = batch.meter.remaining("transactions")
                if not batch._preflight(turn):
                    if status["phase"] != "open":
                        return
                    continue
                cost = before - batch.meter.remaining("transactions")
            window = _Window(batch, lock, rid)
        except BudgetExceeded:
            raise
        except (LifecycleError, OSError, ValueError, TypeError, KeyError) as exc:
            reason = str(exc) if isinstance(exc, LifecycleError) else "unverified generation, retain data"
            batch.reasons.append(f"{path} ({rid}): {reason}")
            if status["phase"] != "open":
                return
            continue
        if batch.entries < 2 or not batch.payload or time.monotonic() + 0.1 >= batch.deadline:
            batch.reasons.append(f"{rid}: reserve time, entries and bytes for output removal")
            return
        token = _current.set(window)
        try:
            batch._release_generation(turn, lock, cost)
        finally:
            _current.reset(token)
        if status["phase"] != "open":
            return
