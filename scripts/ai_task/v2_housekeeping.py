"""One v2 close pass. Only the writer barrier and its live host grant can release data."""

from __future__ import annotations

import math
import os
import re
import time
from contextlib import ExitStack
from dataclasses import dataclass, field

from ai_task import (
    generation_queue,
    state_index,
    tree_archive,
    v2_inventory,
    wave_outputs,
    writer_barrier,
)
from ai_task.generation_guard import check_retention
from ai_task.generation_release import (
    EFFECT_TRANSACTIONS,
    HANDOFF_TRANSACTIONS,
    REPORT_TRANSACTIONS,
    Budget,
)
from ai_task.issuance import (
    _check,
    _digest,
    read_issue_config,
    read_issue_policy,
    state_lock_v2,
)
from ai_task.maintenance_budget import (
    BudgetExceeded,
    MaintenanceBudget,
    maintenance_budget,
)
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    ordinary_waves,
    present,
)
from ai_task.resource_journal import Journal, _require_open, _row
from ai_task.run_acceptance import authorize_generation, indexed_acceptance
from ai_task.tree_release import release_worktree
from ai_task.worktree_lock import (
    WorktreeMaintenanceBusy,
    WorktreeMaintenanceLease,
    worktree_maintenance_lock,
)
from ai_task.writer_barrier import seal_for_preservation

_PRIORITY = ("ownership_barrier", "eligible_residue", "unregistered_producer_output",
             "inspection_required", "unresolved_lower_bound", "clean")
# Reserve a whole archive, including the private Git directory. Its inner
# bounds also cover repeat proofs, Git storage, objects and the restored copy.
_TREE_ENTRIES = 2 * tree_archive._LIMIT + 1  # Checkout, Git admin directory and registration marker.
_TREE_GIT = 256
_WAVE_TREE_SECONDS = 180
_RESERVE_AUDIT_SECONDS = 30
# Five archive steps each guard entry, intent, producer and confirmation.
# Include restore proofs, the native operation and final handoff.
_TREE_TRANSACTIONS = 256
_TREE_SECONDS = 1.25 + _TREE_ENTRIES / 10000 + WORKTREE_PASS_BYTES / (128 * 1024**2)
_NEEDS_PROFILE = "release requires an isolation profile with continuous exclusive control"
_DEFERRED = "maintenance deferred until wave or close"


def _progress():
    return {"checked": 0, "confirmed": 0, "released": 0, "known_freed_bytes": 0, "state_bytes": 0}


def deferred(phase: str) -> dict:
    """Report an event without opening a journal, scanning files or asserting cleanliness."""
    if type(phase) is not str or phase not in ("terminal", "adoption"):
        raise ValueError("expected terminal or adoption event")
    usage = dict.fromkeys(("metadata_bytes", "metadata_reads", "sqlite_bytes", "transactions", "sqlite_steps",
                           "git_calls", "runs", "audit_entries", "audit_bytes"), 0)
    health = {"status": "unresolved_lower_bound", "complete": False, "lower_bound": True,
              "eligible_leftovers": 0, "retained": 0, "blocked_resources": [], "reasons": [_DEFERRED],
              "next_action": "ai-task housekeeping --phase wave"}
    return {"mode": "v2", "phase": phase, "read_only": True, "deferred": True, "changed": False,
            "progress": _progress(), "usage": usage, **health, "cleanup_health": health,
            "close_status": "cleanup_health_blocker", "close_blocker": _DEFERRED}


def _release_supported(store: Journal) -> bool:
    from ai_task import mac_coordinator

    return mac_coordinator.active() and mac_coordinator.require(store.project.root).covers(store.project)


def _handoff(store: Journal, db, *, unknown: bool) -> bool:
    """The first isolated run retains two unknown rows until the real grant checks them again."""
    from ai_task import mac_coordinator

    if not mac_coordinator.active():
        return not unknown
    scope = mac_coordinator.require(store.project.root)
    if scope.current is not None or len(mac_coordinator._writers(scope, db)) != (2 if unknown else 0):
        return False
    return scope.outputs_only or db.execute("""
        SELECT 1 FROM writer_sessions w JOIN resources r USING(resource_id)
        WHERE w.kind='worker' AND r.kind='worktree' AND r.epoch=w.epoch AND w.epoch=?
          AND r.resource_id=? AND r.producer=?
    """, (store.project.epoch, scope.tree, scope.run)).fetchone() is not None


def _closing_command(store: Journal, db) -> bool:
    """Only the live coordinator's exact close may have its own result outstanding."""
    from ai_task import profile_commands

    pending = db.execute("SELECT * FROM profile_commands WHERE result IS NULL").fetchone()
    access = profile_commands._current.get()
    if pending is None:
        return not (access is not None and access.coordinator.pending)
    if type(access) is not profile_commands._Access:
        return False
    owner, command = access.coordinator, access.request
    return (owner.active is access and owner.pending and owner.initial == store.project
            and (owner.queue_close(command) if owner.output_queue else command.argv == profile_commands._CLOSE)
            and tuple(pending) == (
                command.revision, command.operation, command.project, command.epoch,
                command.admission, command.digest().hex(), None))


def retry(store: Journal, resource_id: str, *, deadline: float) -> dict:
    """Clear a preflight refusal only. Interrupted effects require exact recovery."""
    with (
        maintenance_budget(deadline=deadline),
        worktree_maintenance_lock(store.project.root, create=False),
        state_lock_v2(store.project, indexed=True),
    ):
        state_index.check(store)
        with store._transaction(deadline=deadline) as db:
            removed = db.execute("DELETE FROM close_blocked WHERE resource_id=?", (resource_id,)).rowcount
        if not removed:
            generation_queue.retry(store, resource_id, deadline=deadline)
    return {"mode": "v2", "resource_id": resource_id, "retry": True}


@dataclass
class _Pass:
    store: Journal
    meter: MaintenanceBudget
    deadline: float
    entries: int
    payload: int
    reasons: list[str] = field(default_factory=list)
    progress: dict = field(default_factory=_progress)
    attempts: int = 0
    waiting: bool = False
    candidates: list = field(default_factory=list)
    previous_usage: dict = field(default_factory=dict)
    reserve_audit: bool = False
    history_review: str | None = None
    retained_only: bool = False
    completing: writer_barrier.Writer | None = None
    ended: int = 0
    archive_due: bool = False
    archive_result: dict | None = None
    branch_due: bool = False
    branch_result: dict | None = None

    def _window(self, db, *, writing: bool, observed=None) -> None:
        """Under maintenance and state locks. A live proof never replaces the release grant."""
        project = self.store.project
        if not db.execute("""SELECT 1 FROM writer_barrier WHERE id=1 AND epoch=? AND phase='open'
                           AND reason IS NULL""", (project.epoch,)).fetchone():
            raise LifecycleError("writer barrier active, retain project data")
        unknown = db.execute("SELECT 1 FROM writer_sessions WHERE phase='unknown' LIMIT 1").fetchone() is not None
        if (db.execute("SELECT 1 FROM writer_sessions WHERE phase='open' LIMIT 1").fetchone()
                or (unknown and not writing and observed is None)
                or (observed is not None and observed != v2_inventory._version(project.database.stat()))
                or (writing and not _handoff(self.store, db, unknown=unknown))):
            raise LifecycleError("unconfirmed writers, retain data")
        if (db.execute("SELECT 1 FROM acceptances WHERE phase='intent' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM output_heads WHERE pending IS NOT NULL LIMIT 1").fetchone()
                or db.execute("""SELECT 1 FROM operations WHERE phase NOT IN ('confirmed','cancelled')
                               AND operation_id NOT IN (SELECT operation_id FROM paused_preservations)
                               LIMIT 1""").fetchone()
                or (project.profiled and project.generation == 1 and not _closing_command(self.store, db))):
            raise LifecycleError("unconfirmed operation, retain data")
        # A pause is a complete, verified prefix, never an in-flight effect.
        for paused in db.execute("SELECT operation_id,digest FROM paused_preservations"):
            self.meter.check()
            if self.entries == 0:
                raise BudgetExceeded("insufficient entries to verify paused releases")
            self.entries -= 1
            op = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (paused[0],)).fetchone())
            row = _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (op["resource_id"],)).fetchone())
            writer_barrier._check_operation({
                "operation_id": paused[0], "resource_id": row["resource_id"], "epoch": project.epoch,
                "resource_revision": row["revision"], "operation_revision": op["revision"],
                "operation_hash": paused[1],
            }, op)
            if (op["phase"] != "pending" or op["version"] != 1 or op["cursor"]["pending"] is not None
                    or op["preconditions"]["action"] != "release-generation"
                    or op["preconditions"]["publication"] != _digest(row["identity"])
                    or row["status"] != "live" or row["kind"] not in ("artifact", "project-output")):
                raise LifecycleError("unconfirmed generation pause")
        if writing and not _release_supported(self.store):
            raise LifecycleError(_NEEDS_PROFILE)

    def _tree(self, last: int, ceiling: int) -> dict | None:
        with self.store._transaction(write=False) as db:
            row = db.execute("""SELECT a.rowid AS ticket,r.resource_id,r.kind,r.producer
                FROM acceptances a JOIN resources r ON r.producer=a.run
                WHERE a.rowid>? AND a.rowid<=? AND a.phase='confirmed'
                AND r.kind='worktree' AND r.status='live'
                AND NOT EXISTS (SELECT 1 FROM run_pins WHERE run=a.run)
                AND NOT EXISTS (SELECT 1 FROM close_blocked WHERE resource_id=r.resource_id)
                ORDER BY a.rowid LIMIT 1""", (last, ceiling)).fetchone()
        return dict(row) if row else None

    def _generation(self, ceiling: int) -> dict | None:
        return generation_queue.take(self.store, ceiling=ceiling, deadline=self.deadline, eligible_only=True)

    def _preflight(self, turn: dict) -> bool:
        rid = turn["resource_id"]
        row = self.store.resource(rid)
        if (row["kind"] != turn["kind"] or row["producer"] != turn["producer"]
                or row["status"] != "live" or row["epoch"] != self.store.project.epoch):
            raise LifecycleError("conflicting release queue ownership")
        if row["kind"] == "worktree":
            owner = row["producer"]
            run = indexed_acceptance(self.store, state_index.projection(self.store, owner), owner)
            if run["worktree_resource"] != rid:
                raise LifecycleError("checkout owner differs from issued worktree")
            root = self.store.project.root
            policy = read_issue_config(root).get("default_policy", "default")
            settings, identity = read_issue_policy(root, policy, detect_stacks=False)
            cleanup = settings["cleanup"]
            if (cleanup["maintain_terminal_worktrees"] is not True
                    or cleanup["remove_worktree_on_complete"] is not True):
                return False
            if identity != (row["policy"]["policy"], row["policy"]["policy_hash"]):
                raise LifecycleError("worktree maintenance policy changed")
        else:
            policy = row["policy"]
            if not policy.get("reproducible") or policy.get("protected_evidence"):
                return False
            if row["kind"] == "project-output":
                head = self.store.output_head(policy["name"])
                if head and rid in (head["current"], head["pending"]):
                    return False
            else:
                with self.store._transaction(write=False) as db:
                    if (not db.execute("SELECT 1 FROM acceptances WHERE run=?", (row["producer"],)).fetchone()
                            or db.execute("SELECT 1 FROM run_pins WHERE run=?", (row["producer"],)).fetchone()):
                        return False
            try:
                authorize_generation(self.store, row)
                check_retention(self.store, row)
            except LifecycleError as exc:
                if str(exc) in {"generation retention", "temporary generation protected or unexpired",
                                "temporary data still protected", "generation covered by keep_ignored"}:
                    return False
                raise
        return True

    def _admit(self, turn: dict) -> bool:
        rid = turn["resource_id"]
        try:
            return self._preflight(turn)
        except LifecycleError as exc:
            self.meter.check()
            reason = str(exc)[:512]
            if turn["kind"] == "worktree":
                with self.store._transaction(deadline=self.deadline) as db:
                    db.execute("INSERT INTO close_blocked VALUES(?,?)", (rid, reason))
            else:
                generation_queue.block(self.store, turn, reason, deadline=self.deadline)
            self.reasons.append(f"{rid}: {reason}")
            return False

    def _release_tree(self, rid: str, lock: WorktreeMaintenanceLease, *, large: bool = True) -> None:
        # The idle window fingerprints both trees before selecting the smaller reservation.
        entries = _TREE_ENTRIES if large else 2 * tree_archive._SHORT_LIMIT + 1
        project = self.store.project
        missing = self.meter.checkout_shortages(project.database, _TREE_TRANSACTIONS,
                                                ordinary=project.generation == 1 and not project.profiled)
        for key, left, need in (
            ("entries", self.entries, entries), ("bytes", self.payload, WORKTREE_PASS_BYTES),
            ("Git calls", self.meter.remaining("git_calls"), _TREE_GIT),
            ("seconds", self.deadline - time.monotonic(), _TREE_SECONDS),
        ):
            if left < need:
                missing.append(f"{key} remaining {round(left, 3)}, need {need}")
        if missing:
            self.reasons.append(f"{rid}: before worktree capture reserve " + ", ".join(missing))
            return
        self.entries -= entries
        self.payload -= WORKTREE_PASS_BYTES
        grant = None
        receipt = None
        try:
            with seal_for_preservation(self.store, rid, deadline=self.deadline, held=lock) as grant:
                release_worktree(grant)
        finally:
            if grant is not None and (receipt := grant.confirmed_receipt) is not None:
                self.progress["confirmed"] += 1
                self.progress["checked"] += receipt["entries"]
        # A confirmed operation can still fail the final retirement proof.
        # Credit the checkout only after the barrier has reopened.
        if receipt is None:
            raise LifecycleError("unconfirmed worktree retirement")
        self.progress["known_freed_bytes"] += receipt["bytes"]
        self.progress["released"] += 1

    def _release_generation(self, turn: dict, lock: WorktreeMaintenanceLease, authorization: int) -> None:
        rid = turn["resource_id"]
        # Four authorization passes (seal, start, admission and handoff),
        # ten setup transactions, and one emergency surrender to held.
        reserve = 4 * authorization + 11 + HANDOFF_TRANSACTIONS + REPORT_TRANSACTIONS
        available = self.meter.journal_capacity(self.store.project.database) - reserve
        if available < EFFECT_TRANSACTIONS:
            self.reasons.append(f"{rid}: before generation release reserve {reserve + EFFECT_TRANSACTIONS} "
                                "journal transactions with metadata")
            return
        partial = {}
        budget = Budget(self.deadline, checks=min(256, self.entries // 2),
                        effects=min(32, self.entries // 2, available // EFFECT_TRANSACTIONS),
                        bytes_limit=self.payload, on_checkpoint=partial.update)
        try:
            result = generation_queue.release_turn(self.store, rid, budget=budget, held=lock)
            partial = result
        finally:
            for key in ("confirmed", "checked"):
                self.progress[key] += partial.get(key, 0)
            self.progress["known_freed_bytes"] += partial.get("freed", 0)
        self.entries -= budget.checks + budget.effects
        self.payload -= result["bytes_read"]
        self.progress["released"] += int(result["complete"])
        if not (result["confirmed"] or result["checked"] or result["complete"]):
            reason = result["reason"] or "no confirmed progress, inspect generation cursor"
            self.reasons.append(f"{rid}: {reason}")
            if not result.get("reserve_limited"):
                with state_lock_v2(self.store.project, indexed=True):
                    with self.store._transaction(write=False) as db:
                        self._window(db, writing=True)
                    generation_queue.block(self.store, turn, reason, deadline=self.deadline)
        elif result["reason"]:
            self.reasons.append(f"{rid}: {result['reason']}")

    def _ready(self) -> bool:
        # State revalidation itself can persist a checkpoint. Screen the project first.
        with os.scandir(self.store.project.root / ".ai-task") as children:
            for entry in children:
                self.meter.check()
                if self.entries == 0:
                    return False
                self.entries -= 1
                if entry.name.casefold().startswith("state") and entry.name not in ("state.json", "state.lock"):
                    self.reasons.append("alternate state metadata")
                    return False
        try:
            with self.store._transaction(write=False) as db:
                v2_inventory.validate_queue(db)
                self._window(db, writing=True)
        except LifecycleError as exc:
            self.reasons.append(str(exc))
            return False
        return True

    def sweep(self, lock: WorktreeMaintenanceLease, max_runs: int) -> None:
        project = self.store.project
        with state_lock_v2(project, indexed=True), self.store._transaction(write=False) as db:
            first, last = db.execute("SELECT next_kind,last_owner FROM close_clock WHERE id=1").fetchone()
            ceiling = db.execute("SELECT COALESCE(MAX(rowid),0) FROM acceptances").fetchone()[0]
            tick = db.execute("SELECT tick FROM generation_clock WHERE id=1").fetchone()[0]
        # Wrap once at the original bookmark. A new owner never moves either ceiling.
        wrap = last
        for _ in range(max_runs):
            if self.entries < 3 or not self.payload or self.deadline - time.monotonic() < 0.1:
                break
            with state_lock_v2(project, indexed=True):
                state_index.check(self.store)
                with self.store._transaction(write=False) as db:
                    self._window(db, writing=True)
                if self.entries < 3:
                    break
                turn = self._generation(tick) if first == "generation" else None
                if not turn:
                    turn = self._tree(last, ceiling)
                    if not turn and wrap:
                        last, ceiling, wrap = 0, wrap, 0
                        turn = self._tree(last, ceiling)
                    if not turn and first == "worktree":
                        turn = self._generation(tick)
                if not turn:
                    break
                self.entries -= 1
                self.attempts += 1
                tree = turn["kind"] == "worktree"
                if tree:
                    last = turn["ticket"]
                first = "generation" if tree else "worktree"
                with self.store._transaction(deadline=self.deadline) as db:
                    db.execute("UPDATE close_clock SET next_kind=?, last_owner=? WHERE id=1", (first, last))
                before = self.meter.remaining("transactions")
                if not self._admit(turn):
                    continue
                authorization = before - self.meter.remaining("transactions")
            if tree:
                self._release_tree(turn["resource_id"], lock)
            else:
                self._release_generation(turn, lock, authorization)

    def _bookmark(self, rid):
        # Ordinary projects have no acceptance queue for workflow runs.
        # Their close clock points at the last worktree ticket attempted.
        with state_lock_v2(self.store.project, indexed=True), self.store._transaction() as db:
            _require_open(db)
            db.execute("""UPDATE close_clock SET last_owner=(SELECT rowid FROM resources
                          WHERE resource_id=? AND kind='worktree') WHERE id=1""", (rid,))

    def _stage(self, meter):
        if self.meter is meter:
            return
        for key, amount in self.meter.usage().items():
            self.previous_usage[key] = self.previous_usage.get(key, 0) + amount
        self.meter = meter

    def _audit(self, lock, *, candidates=None, finish=False):
        project = self.store.project
        # A downtime observation covers this exact scan only. It never grants
        # the write path authority over an unknown writer or another session.
        observed = None
        if not project.profiled and not lock.read_only:
            from ai_task import wave_retirement

            if wave_retirement.enabled(project):
                observed = v2_inventory._version(project.database.stat())
        # Each inventory verifies all reserves. Keep its extra allowance
        # separate from generation removal and checkout capture.
        entries, payload = (250000, 2 * 1024**3) if self.reserve_audit else (self.entries, self.payload)
        completed = [] if (observed is not None and (finish or candidates is not None)
                           and not self.history_review and not self.retained_only and ordinary_waves(project)) else None
        result = v2_inventory.audit(self.store, deadline=self.meter.deadline, max_entries=entries,
                                    max_bytes=payload, candidates=candidates,
                                    **({"retained_only": True} if self.retained_only else {}),
                                    **({"history_review": self.history_review} if self.history_review else {}),
                                    **({"completed": completed} if completed is not None else {}),
                                    idle_lock=lock if observed is not None else None)
        if result["status"] == "clean":
            with state_lock_v2(project, indexed=True), self.store._transaction(write=False) as db:
                self._window(db, writing=False, observed=observed)
            if completed and not self.reasons and not completed[0].candidates:
                from ai_task.writer_history import finish_wave

                self.ended = finish_wave(completed[0], self.completing, after_release=finish)
                scan = completed[0]
                self.branch_due = not scan.pins and not scan.paused and not scan.live_workers and any(
                    row["kind"] == "worktree" and "branch_retirement" in row["policy"]
                    and rid not in scan.retired_branches for rid, row in scan.rows.items())
                self.archive_due = not scan.pins and not scan.paused and not scan.live_workers and any(
                    row["kind"] == "worktree" and "archive_retirement" in row["policy"]
                    and rid not in scan.finalized and rid not in scan.retired_archives
                    for rid, row in scan.rows.items())
        return result

    def _workers(self, result, lock, max_runs, max_git_calls, *, whole_wave):
        """One fixed set under maintenance. Explicitly limited calls keep their shared meter."""
        from ai_task import wave_retirement

        refusals = {}
        entries, payload = self.entries, self.payload
        max_runs -= self.attempts
        queue = self.candidates[:max_runs]
        end = self.meter.deadline
        audit_seconds = _RESERVE_AUDIT_SECONDS if self.reserve_audit else 16
        if whole_wave:
            # One immutable ceiling, including the final inventory. Do not
            # replenish from the queue or extend this ceiling after a hold.
            end += _WAVE_TREE_SECONDS * len(queue) + audit_seconds
        else:
            self.entries -= result["checked_entries"]
            self.payload -= result["checked_bytes"]
        for candidate in queue:
            limit = min(end - audit_seconds, time.monotonic() + _WAVE_TREE_SECONDS) if whole_wave else self.deadline
            # Charge integrity_check and foreign_key_check for every connection.
            # Allow for the growing journal, independently of the payload limit.
            size = self.store.project.database.stat().st_size
            # The source is re-read and the independent trial includes Git objects.
            # Keep explicit short passes inside their existing shared budget.
            allowance = _wave_allowance(size) if whole_wave else min(4 * 1024**3, 512 * 1024**2 + 2 * size * 512)
            with worktree_maintenance_lock(self.store.project.root, held=lock, create=False):
                try:
                    # State locks revalidate all linked Git registrations.
                    # Budget up to 512 metadata reads per transaction in a
                    # dedicated turn. Short calls keep their shared limit.
                    # A retained in-place journal still pays integrity and FK
                    # checks on every connection. Only dedicated turns with
                    # a verified retained set can use the larger reservation.
                    steps = _wave_steps(size, whole_wave=whole_wave, retained=bool(result.get("retained_history")))
                    with maintenance_budget(deadline=limit, max_git_calls=max_git_calls, max_sqlite_steps=steps,
                                            max_metadata_reads=512 * 512 if whole_wave else 65536,
                                            max_metadata_bytes=allowance) as meter:
                        self._stage(meter)
                        meter.check()
                        if whole_wave:
                            self.entries, self.payload = entries, payload
                        self.deadline = limit
                        if len(self.candidates) > max_runs:
                            self._bookmark(candidate["resource_id"])
                        self.attempts += 1
                        options = {"retained_history": True} if whole_wave and result.get("retained_history") else {}
                        with wave_retirement.admitted(self.store, candidate, lock, limit, **options) as window:
                            _check(whole_wave or not window.large,
                                   "large checkout needs a dedicated wave pass without time or entry overrides")
                            self._release_tree(candidate["resource_id"], lock, large=window.large)
                except (LifecycleError, OSError, ValueError, TypeError, KeyError) as exc:
                    reason = "incomplete worker evidence" if isinstance(exc, (KeyError, TypeError)) else str(exc)
                    self.reasons.append(f"{candidate['path']}: {reason}")
                    refusals[candidate["path"]] = reason
                    # A spent local allowance cannot tell us whether we crossed
                    # the durable barrier. Stop unless a fresh read proves open.
                    with maintenance_budget(deadline=min(end, time.monotonic() + 1), max_git_calls=0,
                                            max_transactions=1) as check:
                        self._stage(check)
                        barrier = writer_barrier.barrier_status(self.store)
                    if barrier["phase"] != "open":
                        operation = barrier.get("operation_id") or candidate["resource_id"]
                        raise LifecycleError(
                            f"{candidate['path']}: outcome unknown, inspect preservation {operation}"
                        ) from exc
        if self.progress["released"]:
            if whole_wave:
                self.entries, self.payload = entries, payload
            with maintenance_budget(deadline=min(end, time.monotonic() + audit_seconds), max_git_calls=max_git_calls) as meter:
                self._stage(meter)
                updated = self._audit(lock, finish=True)
                for key in ("checked_entries", "checked_bytes"):
                    updated[key] += result[key]
                result = updated
        for item in result.get("held_resources", []):
            if item["path"] in refusals:
                item["reason"] = refusals[item["path"]]
        return result

    def run(self, lock, *, read_only: bool, max_runs: int, phase: str, whole_wave: bool = False) -> dict | None:
        if not self.entries or self.deadline - time.monotonic() < 0.01:
            raise BudgetExceeded("reserve at least one entry and 0.01 seconds for inventory")
        project = self.store.project
        with state_lock_v2(project, indexed=True):
            if not read_only:
                # Do not keep a writer waiting on a lock while we wait for it.
                # The next explicit window starts all admission checks afresh.
                with self.store._transaction(write=False, deadline=self.deadline) as db:
                    self.waiting = db.execute(
                        "SELECT 1 FROM writer_sessions WHERE phase NOT IN ('closed','stopped') "
                        "AND phase='open' LIMIT 1"
                    ).fetchone() is not None
                    if not self.waiting and not project.profiled:
                        # A detached worker can outlive its dispatch command.
                        # Read only the bound active flag, never walk history.
                        # This hint can only defer. The release path
                        # still verifies the full index after _window.
                        head = db.execute("SELECT veto FROM state_publication WHERE id=1").fetchone()
                        self.waiting = bool(head and {"runtime_writers", "leases"} & set(head[0].split(",")))
                if self.waiting:
                    return {"status": "ownership_barrier", "complete": False, "lower_bound": True,
                            "eligible_leftovers": 0, "retained": 0, "checked_entries": 0, "checked_bytes": 0,
                            "reasons": ["unconfirmed writers, maintenance deferred"]}
            supported = _release_supported(self.store) is True
            if self.retained_only and supported:
                raise LifecycleError("extended close cannot use a release grant")
            ready = not read_only and not self.history_review and supported and self._ready()
            if ready:
                checked = state_index.recheck(self.store, max_bytes=min(self.payload, state_index.PAGE))
                self.progress["state_bytes"] = checked
                self.payload -= checked
                self.entries = max(0, self.entries - int(checked > 0))
                state_index.check(self.store)
        if ready:
            self.sweep(lock, max_runs)
        ordinary = not read_only and phase == "wave" and not supported and not project.profiled
        if ordinary and max_runs:
            wave_outputs.sweep(self, lock, max_runs, whole_wave=whole_wave)
            if whole_wave and project.generation == 2:
                from ai_task import inplace_outputs, migration, wave_retirement

                if (present(inplace_outputs._base(project)) and wave_retirement.enabled(project)
                        and migration._active_record(project).get("work") == "in-place"):
                    # Finish the existing work budget before opening the dedicated
                    # read-only scan. The enclosing maintenance lock stays held.
                    self.meter.check()
                    self.reserve_audit = True
                    return None
        return self._inspect(lock, ordinary=ordinary, supported=supported, max_runs=max_runs)

    def _inspect(self, lock, *, ordinary, supported, max_runs):
        project = self.store.project
        result = self._audit(lock, candidates=self.candidates if ordinary else None)
        if self.candidates:
            from ai_task import wave_retirement

            if not max_runs or not wave_retirement.enabled(project):
                self.candidates.clear()
            else:
                with self.store._transaction(write=False) as db:
                    v2_inventory.validate_queue(db, ordinary=True)
        if result["eligible_leftovers"] and not supported:
            from ai_task import wave_retirement

            if not wave_retirement.enabled(project):
                self.reasons.append(_NEEDS_PROFILE)
        return result

    def report(self, audit: dict, *, phase: str, read_only: bool) -> dict:
        reasons = list(dict.fromkeys([*self.reasons, *audit["reasons"]]))
        complete = audit["complete"] is True and audit["lower_bound"] is False
        residue = audit["eligible_leftovers"]
        statuses = {audit["status"]}
        if self.meter.exhausted or time.monotonic() >= self.meter.deadline:
            complete = False
            if (reason := self.meter.exhausted or "maintenance deadline expired") not in reasons:
                reasons.append(reason)
        if not complete:
            statuses.add("unresolved_lower_bound")
        if residue:
            statuses.add("eligible_residue")
        blocked = audit.get("blocked_resources", [])
        if blocked or not statuses <= set(_PRIORITY) or (reasons and statuses == {"clean"}):
            statuses.add("inspection_required")
        status = next(item for item in _PRIORITY if item in statuses)
        clean = status == "clean"
        action = "none" if clean else "ai-task storage audit"
        if status == "unresolved_lower_bound" or (status == "eligible_residue" and not self.reasons):
            action = "ai-task housekeeping --phase close"
            if residue and not self.store.project.profiled and _NEEDS_PROFILE not in reasons:
                action = "ai-task housekeeping --phase wave"
        if _NEEDS_PROFILE in reasons and status == "eligible_residue":
            action = "retain data until an isolation profile can authorize release"
        if "no protected inventory interval, retain data" in reasons and status == "unresolved_lower_bound":
            action = "retain data until a protected inventory is available"
        if (blocked and status != "ownership_barrier" and isinstance(blocked[0], str)
                and re.fullmatch("[0-9a-f]{32}", blocked[0])):
            action = f"after inspection and repair run ai-task lifecycle retry --resource {blocked[0]}"
        if self.waiting:
            action = f"wait for writers to finish, then run ai-task housekeeping --phase {phase}"
        if self.history_review and not self.waiting and not clean:
            action = "inspect retained history and unresolved evidence during guaranteed downtime"
        health = {"status": status, "complete": complete, "lower_bound": not complete, "eligible_leftovers": residue,
                  "next_action": action, "reasons": reasons, "retained": audit["retained"],
                  "blocked_resources": blocked}
        usage = {k: v + self.previous_usage.get(k, 0) for k, v in self.meter.usage().items()}
        outcome = {
            "mode": "v2", "epoch": self.store.project.epoch, "phase": phase,
            "read_only": read_only or bool(self.history_review) or self.retained_only,
            **health, "cleanup_health": health, "changed": bool(self.ended) or any(self.progress.values()),
            "progress": self.progress,
            "usage": dict(usage, runs=self.attempts, audit_entries=audit["checked_entries"],
                          audit_bytes=audit["checked_bytes"]),
            "close_status": "clean" if clean else "cleanup_health_blocker",
        }
        if self.ended:
            outcome["writer_holds_ended"] = self.ended
        if self.branch_result:
            outcome["branch_retirement"] = self.branch_result
            outcome["changed"] |= bool(self.branch_result["retired"])
        if "retired_branches" in audit:
            outcome["retired_branches"] = audit["retired_branches"]
        if self.archive_result:
            outcome["archive_retirement"] = self.archive_result
            outcome["changed"] |= bool(self.archive_result["retired"])
        if "retired_archives" in audit:
            outcome["retired_archives"] = audit["retired_archives"]
        if "external_worktrees" in audit:
            outcome["external_worktrees"] = audit["external_worktrees"]
            outcome["finalized_worktrees"] = audit["finalized_worktrees"]
        if "retained_history" in audit:
            outcome["retained_history"] = audit["retained_history"]
        if "history_review" in audit:
            outcome["history_review"] = audit["history_review"]
        if "legacy_output_retirement" in audit:
            outcome["legacy_output_retirement"] = audit["legacy_output_retirement"]
        if "recheck_worktrees" in audit:
            outcome.update(recheck_worktrees=audit["recheck_worktrees"], recheck_omitted=audit["recheck_omitted"])
        if "checkout_holds" in audit:
            outcome.update(checkout_holds=audit["checkout_holds"], checkout_holds_omitted=audit["checkout_holds_omitted"])
        if "held_resources" in audit:
            outcome.update(held_resources=audit["held_resources"], held_omitted=audit["held_omitted"])
        if self.waiting:
            outcome.update(deferred=True, read_only=True)
        if not clean:
            outcome["close_blocker"] = reasons[0] if reasons else status
        return outcome


def preserve_rework(root, args, started):
    """One named checkout in an ordinary dedicated wave window. No bulk authority."""
    from pathlib import Path

    from ai_task import runtime_state, wave_retirement, writer_history
    from ai_task.resume_plan import _released_tree

    apply = args.apply
    _check(bool(args.owner_approved) == bool(args.restored) == (apply is not None),
           "confirm --owner-approved and --restored on apply only")
    backup = Path(args.backup)
    deadline = started + _WAVE_TREE_SECONDS
    with worktree_maintenance_lock(root, create=False) as lock:
        with maintenance_budget(deadline=deadline, max_git_calls=512):
            store = Journal(root, indexed=True, timeout=0)
            project = store.project
            _check(project.generation == 1 and not project.profiled and project.root == root
                   and wave_retirement.enabled(project), "ordinary first-generation v2 downtime required")
            with state_lock_v2(project, indexed=True):
                snapshot = runtime_state._snapshot(store)
                view = runtime_state.project_view(snapshot.state)
                run = view["runs"][args.run_id]
                rid = snapshot.state["runs"][args.run_id]["worktree_resource"]
                row = store.resource(rid)
                _check(run["status"] == "superseded" and row["producer"] == args.run_id, "expected rework")
                if row["status"] == "released":
                    from ai_task.archive_retirement import recorded

                    op = store.find_operation(rid, "preserve", 1)
                    _check(apply and op and op["preconditions"].get("restore_plan") == apply, "different release")
                    retired = recorded(store).get(rid)
            if row["status"] == "released":
                from ai_task.branch_retirement import recorded as retired_branches

                _released_tree(store, row, run, deadline=deadline, view=view, retired=retired,
                               branch_retired=rid in retired_branches(store, deadline))
                return {"plan_id": apply, "run_id": args.run_id, "changed": False, "released": 0}
            candidates = []
            v2_inventory.audit(store, deadline=deadline, max_entries=30000, max_bytes=256 * 1024**2,
                               candidates=candidates, idle_lock=lock)
            matches = [c for c in candidates if c["resource_id"] == rid and c.get("rework")]
            _check(len(matches) == 1, "no eligible reviewed rework, check idle inventory")
            with store._transaction(write=False) as db:
                v2_inventory.validate_queue(db, ordinary=True)
                journal = writer_history._snapshot(db)
            size = project.database.stat().st_size
        with (
            maintenance_budget(deadline=deadline, max_git_calls=512, max_metadata_reads=512 * 512,
                               max_metadata_bytes=_wave_allowance(size)) as meter,
            wave_retirement.admitted(store, matches[0], lock, deadline, backup=backup) as window,
        ):
            _check(window.digest == snapshot.digest, "workflow changed during inspection")
            with store._transaction(write=False) as db:
                _check(journal == writer_history._snapshot(db), "journal changed during inspection")
            plan = dict(matches[0], project=project.project_id, epoch=project.epoch, state=window.digest,
                        journal=journal, fingerprint=window.fingerprint, backup=window.external,
                        registered=window.registration["installation"]["dependencies"],
                        head=tree_archive.git(root, "rev-parse", "HEAD", deadline=deadline).decode().strip())
            plan_id = _digest(plan)
            if apply is None:
                return dict(plan, plan_id=plan_id, changed=False, released=0)
            _check(apply == plan_id, "restore plan changed, inspect again")
            window.plan_id = plan_id
            turn = _Pass(store, meter, deadline, 30000, 256 * 1024**2)
            turn._release_tree(rid, lock, large=True)
            _check(turn.progress["released"] == 1, ", ".join(turn.reasons))
            return dict(plan, plan_id=plan_id, changed=True, released=1, progress=turn.progress)


def _wave_steps(size, *, whole_wave, retained):
    if not whole_wave or not retained:
        return 50_000_000
    return min(256_000_000, 50_000_000 + (size // 4096) * _TREE_TRANSACTIONS * 1024)


def _wave_allowance(size):
    return min(4 * 1024**3, 20 * WORKTREE_PASS_BYTES + 2 * size * 512)


def close(
    store: Journal, *, deadline: float, max_entries: int, max_runs: int,
    phase: str, max_bytes: int = 256 * 1024**2, max_git_calls: int = 512, read_only: bool = False,
    whole_wave: bool = False, history_review: str | None = None, retained_only: bool = False,
    completing: writer_barrier.Writer | None = None,
) -> dict:
    """Drain one bounded sweep, then audit the resulting state in one protected interval."""
    if (type(deadline) not in (int, float) or not math.isfinite(deadline) or type(read_only) is not bool
            or type(whole_wave) is not bool
            or any(type(n) is not int or n < 0 for n in (max_entries, max_runs, max_bytes, max_git_calls))):
        raise ValueError("finite deadline and nonnegative integer limits required")
    if type(phase) is not str or phase not in ("wave", "close", "terminal", "adoption"):
        raise ValueError("unknown maintenance phase")
    if retained_only and (phase != "close" or read_only or history_review is not None or whole_wave):
        raise ValueError("extended inventory requires a dedicated close")
    if history_review is not None and (phase != "close" or read_only or whole_wave
                                       or not re.fullmatch("plan|[0-9a-f]{64}", history_review)):
        raise ValueError("history review requires a protected close")
    if phase in ("terminal", "adoption"):
        return dict(deferred(phase), epoch=store.project.epoch)
    with ExitStack() as locks:
        try:
            with maintenance_budget(deadline=deadline, max_git_calls=max_git_calls) as meter:
                now = time.monotonic()
                work_end = now + (meter.deadline - now) * 0.8
                current = _Pass(store, meter, work_end, max_entries, max_bytes,
                                history_review=history_review, retained_only=retained_only, completing=completing)
                lock = locks.enter_context(worktree_maintenance_lock(
                    store.project.root, read_only=read_only, create=False,
                ))
                result = current.run(lock, read_only=read_only, max_runs=max_runs, phase=phase, whole_wave=whole_wave)
                if current.candidates and not whole_wave:
                    result = current._workers(result, lock, max_runs, max_git_calls, whole_wave=False)
            if result is None:
                with maintenance_budget(deadline=time.monotonic() + _RESERVE_AUDIT_SECONDS,
                                        max_git_calls=max_git_calls) as meter:
                    current._stage(meter)
                    result = current._inspect(lock, ordinary=True, supported=False, max_runs=max_runs)
            if current.candidates and whole_wave:
                result = current._workers(result, lock, max_runs, max_git_calls, whole_wave=True)
            if (whole_wave and phase == "wave" and not read_only and current.archive_due
                    and max_runs > current.attempts and not store.project.profiled):
                from ai_task import archive_retirement

                result = archive_retirement.finish(current, lock, result, max_runs - current.attempts, max_git_calls)
            if (whole_wave and phase == "wave" and not read_only and current.branch_due
                    and max_runs > current.attempts and not store.project.profiled):
                from ai_task import archive_retirement

                result = archive_retirement.finish(current, lock, result, max_runs - current.attempts, max_git_calls,
                                                   branches=True)
            locks.close()
        except (BudgetExceeded, LifecycleError, WorktreeMaintenanceBusy, OSError, ValueError, TypeError,
                KeyError, AttributeError, IndexError, RecursionError) as exc:
            status = "inspection_required"
            if (isinstance(exc, BudgetExceeded) or current.meter.exhausted
                    or (current.progress["state_bytes"] and str(exc) == "state version needs verification")):
                status = "unresolved_lower_bound"
            if isinstance(exc, (LifecycleError, BudgetExceeded, WorktreeMaintenanceBusy)):
                reason = str(exc)
            else:
                reason = "invalid or unavailable maintenance evidence"
            result = {"status": status, "reasons": [reason], "eligible_leftovers": 0, "retained": 0,
                      "checked_entries": 0, "checked_bytes": 0, "lower_bound": True, "complete": False}
        return current.report(result, phase=phase, read_only=read_only)
