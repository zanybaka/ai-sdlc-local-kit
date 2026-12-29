"""Reconcile interrupted commands during downtime. Never certify descendants."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import time

from ai_task import (
    inplace_access,
    issuance,
    runtime_state,
    state_index,
    wave_retirement,
    writer_barrier,
)
from ai_task.project_mode import LifecycleError
from ai_task.resource_journal import canonical_json


def _check(condition, reason="unverified interrupted writer, retain project data"):
    if not condition:
        raise LifecycleError(reason)


def _absent(row):
    # Refuse even a recycled PID. No signals other than the existence check.
    owner = json.loads(row["owner"])
    _check(isinstance(owner, dict) and set(owner) == {"pid", "started"}
           and canonical_json(owner).decode() == row["owner"])
    started = owner["started"]
    _check(isinstance(started, list) and len(started) == 2 and all(type(n) is int for n in started)
           and started[0] > 0 and 0 <= started[1] < 1_000_000
           and started[0] * 1_000_000 + started[1] <= time.time_ns() // 1000)
    wave_retirement._absent(owner["pid"])


def candidates(db, project, state, *, allow_git):
    _check(sys.platform == "darwin" and project.generation == 2 and not project.profiled
           and project.mode == "v2" and project.worktrees and project.common)
    wave_retirement.check_idle_state(state)
    barrier = writer_barrier._status(db)
    _check(barrier["phase"] == "open" and not barrier["operation_id"] and not barrier["owner"])
    _check(not db.execute("SELECT 1 FROM operations WHERE phase!='confirmed' LIMIT 1").fetchone()
           and not db.execute("SELECT 1 FROM paused_preservations LIMIT 1").fetchone())
    changes = []
    for row in db.execute("SELECT * FROM writer_sessions WHERE phase NOT IN ('closed','stopped') ORDER BY session_id"):
        kind, phase, sid = row["kind"], row["phase"], row["session_id"]
        _check(row["epoch"] == project.epoch and row["resource_id"] is None
               and re.fullmatch("[0-9a-f]{32}", sid) and re.fullmatch("[0-9a-f]{32}", row["group_id"])
               and kind in ("worker", "git", "publish")
               and row["channels"] == canonical_json(writer_barrier._CHANNELS[kind]).decode())
        if phase == "unknown" and (kind == "worker" or (kind == "git" and allow_git)):
            continue
        _check((kind, phase) in (("worker", "open"), ("publish", "unknown"))
               and not db.execute("SELECT 1 FROM writer_processes WHERE session_id=?", (sid,)).fetchone())
        _absent(row)
        changes.append(dict(row))
    _check(changes, "no interrupted writers to reconcile")
    return changes


def transition(db, project, state, digest, *, allow_git, apply):
    rows = candidates(db, project, state, allow_git=allow_git)
    plan = hashlib.sha256(canonical_json([project.project_id, project.epoch, digest, rows])).hexdigest()
    workers = sum(r["kind"] == "worker" for r in rows)
    if apply is not None:
        _check(apply == plan, "writer plan changed, inspect again")
        for row in rows:
            _absent(row)
            # Only the file-only channel is closed. This is not a successful publication.
            target = "unknown" if row["kind"] == "worker" else "closed"
            changed = db.execute(
                "UPDATE writer_sessions SET phase=? WHERE session_id=? AND phase=? AND epoch=? AND owner=?",
                (target, row["session_id"], row["phase"], project.epoch, row["owner"]),
            )
            _check(changed.rowcount == 1)
    return {"plan_id": plan, "workers_retained": workers, "file_channels": len(rows) - workers,
            "applied": apply is not None, "maintenance_authorized": False}


def reconcile(store, args, deadline):
    project = store.project
    if project.generation == 1:
        from ai_task import interrupted_launch

        return interrupted_launch.reconcile(store, args, deadline)
    _check(not args.owner_approved, "owner approval only applies to ordinary interrupted launches")
    with runtime_state.maintenance(project, timeout=0), issuance.state_lock_v2(project, indexed=True):
        _check(inplace_access.inspect(project, deadline=deadline, planning=True), "expected in-place v2")
        state_index.check(store)
        snapshot = runtime_state._snapshot(store)
        raw = snapshot.state
        state = runtime_state.project_view(raw)
        with store._transaction(write=args.apply is not None, deadline=deadline) as db:
            # Use this transaction. Opening and closing a second descriptor can drop POSIX locks.
            pages = db.execute("PRAGMA page_count").fetchone()[0]
            size = db.execute("PRAGMA page_size").fetchone()[0]
            _check(hasattr(db, "serialize") and pages * size <= 64 * 1024 * 1024, "cannot fingerprint journal")
            digest = [snapshot.digest, hashlib.sha256(db.serialize()).hexdigest()]
            return transition(db, project, state, digest, apply=args.apply,
                              allow_git=bool(raw.get("lifecycle_acceptances") or raw.get("lifecycle_runtime")))
