"""End ordinary worktree holds after retirement. No authority to release or signal."""

from __future__ import annotations

import hashlib
import json
import os
import time

from ai_task import (
    external_worktrees,
    issuance,
    runtime_state,
    tree_archive,
    v2_inventory,
    wave_retirement,
    worktree_finalization,
    writer_barrier,
)
from ai_task.issuance import _check, _digest
from ai_task.local_storage import read_local_regular_file
from ai_task.maintenance_budget import current_budget
from ai_task.project_mode import LifecycleError, linked_admins, ordinary_waves
from ai_task.resource_journal import _encode, _row, canonical_json
from ai_task.worktree_lock import worktree_maintenance_lock

ACTION = "finalize-writers"


def _evidence(db, phase):
    rows = {}
    for row in db.execute("SELECT * FROM writer_sessions WHERE phase=? ORDER BY session_id", (phase,)):
        item = dict(row)
        del item["phase"]
        rows[row["session_id"]] = (item, [])
    for child in db.execute("""SELECT p.* FROM writer_processes p JOIN writer_sessions s USING(session_id)
                               WHERE s.phase=? ORDER BY session_id,p.pid""", (phase,)):
        rows[child["session_id"]][1].append(dict(child))
    return rows


def _receipt(plan):
    return {"plan_id": _digest(plan), "scope": "released-worktrees", "descendants_confirmed": False,
            "owner_approved": plan["approval"] == "owner"}


def verified(db, project):
    """Check the partition of terminal ordinary sessions, including original child observations."""
    if not ordinary_waves(project):
        return {}
    from ai_task import retained_history

    stopped = _evidence(db, "stopped")
    retained = retained_history.record(db, project, stopped)
    if retained:
        for sid in set(retained["sessions"]) - set(retained["previous"]):
            stopped.pop(sid)
    if stopped and project.generation == 2:
        # A previous offline history review has its own receipt. Only its
        # exact observations can be excluded from wave accounting.
        from ai_task.history_reconciliation import _saved

        if saved := _saved(project):
            for fields in saved["plan"]["inventory"]["writers"]:
                _check(stopped.pop(fields["session_id"], None) == (fields, []), "historical writer changed")
    receipts = {}
    covered = set()
    for raw in db.execute("SELECT * FROM operations WHERE action=? ORDER BY rowid", (ACTION,)):
        op = _row(raw)
        plan = op["preconditions"]
        receipt = _receipt(plan)
        key = receipt["plan_id"]
        anchor = db.execute("SELECT * FROM resources WHERE resource_id=?", (op["resource_id"],)).fetchone()
        _check(anchor and anchor["status"] == "released" and anchor["kind"] == "worktree"
               and anchor["epoch"] == op["epoch"] == plan["epoch"] == project.epoch
               and plan.get("generation", 1) == project.generation
               and plan["binding"] == _digest(project.binding) and plan["project"] == project.project_id
               and plan["approval"] in ("wave", "owner") and plan["anchor"] == op["resource_id"]
               and op["revision"] == op["expected_revision"] == anchor["revision"]
               and op["version"] == plan["sequence"] == len(receipts) + 1 and op["phase"] == "confirmed"
               and op["operation_id"] == key[:32] and op["cursor"] is None and op["last_update"] is None
               and canonical_json(receipt) == canonical_json(op["receipt"]), "invalid writer history receipt")
        ids = plan["sessions"]
        _check(ids and ids == sorted(set(ids)) and stopped.keys() >= set(ids), "missing writer history")
        if project.generation == 2:
            _check(all(stopped[sid][0]["group_id"] == writer_barrier.wave_group(sid) for sid in ids),
                   "unconfirmed pre-existing writer group")
        mapping = plan["checkout_sessions"]
        _check(not covered.intersection(mapping) and len(mapping) == plan["git"]
               and set(mapping.values()) == {sid for sid in ids if stopped[sid][0]["kind"] == "git"},
               "ambiguous writer history coverage")
        covered.update(mapping)
        _check(_digest({sid: stopped.pop(sid) for sid in ids}) == plan["observations"], "writer history changed")
        receipts[key] = plan
    if stopped and not receipts and project.generation == 1:
        # A host lease can permanently stop its own non-workflow writers.
        # Its existing preservation receipt is independent of ordinary waves.
        isolated = db.execute("""SELECT 1 FROM resources r JOIN operations o USING(resource_id)
            WHERE r.kind='worktree' AND r.status='released' AND o.action='preserve' AND o.phase='confirmed'
            AND json_extract(o.receipt,'$.released')=1 AND r.epoch=o.epoch AND r.epoch=?
            AND NOT EXISTS (SELECT 1 FROM resources WHERE kind='worktree' AND json_extract(policy,'$.workflow')=1)
            LIMIT 1""", (project.epoch,)).fetchone()
        if isolated:
            return {}
    _check(not stopped, "missing writer history receipt")
    if receipts:
        released = {r[0] for r in db.execute(
            "SELECT resource_id FROM resources WHERE kind='worktree' AND status='released' AND epoch=?",
            (project.epoch,))}
        _check(covered <= released, "missing retired writer resource")
    return receipts


def _snapshot(db, *, exclude_intent=None, prior_sessions=frozenset()):
    digest = hashlib.sha256()
    for query in (
        "SELECT * FROM writer_barrier", "SELECT * FROM writer_sessions ORDER BY rowid",
        "SELECT * FROM writer_processes ORDER BY rowid", "SELECT * FROM state_publication",
        "SELECT * FROM state_runs ORDER BY rowid", "SELECT * FROM operations ORDER BY rowid",
        "SELECT * FROM resources ORDER BY rowid", "SELECT * FROM acceptances ORDER BY rowid",
        "SELECT * FROM plans ORDER BY rowid", "SELECT * FROM run_pins ORDER BY rowid",
        "SELECT * FROM close_clock", "SELECT * FROM generation_clock", "SELECT * FROM output_heads ORDER BY rowid",
        "SELECT * FROM generation_queue ORDER BY rowid", "SELECT * FROM generation_owners ORDER BY rowid",
        "SELECT * FROM paused_preservations ORDER BY rowid", "SELECT * FROM close_blocked ORDER BY rowid",
    ):
        digest.update(query.encode())
        for row in db.execute(query):
            if exclude_intent and query == "SELECT * FROM operations ORDER BY rowid" and row["operation_id"] == exclude_intent:
                continue
            values = tuple(row)
            if prior_sessions and query == "SELECT * FROM writer_sessions ORDER BY rowid" and row["session_id"] in prior_sessions:
                _check(row["phase"] == "stopped" and row.keys()[-1] == "phase", "invalid original retention")
                values = (*values[:-1], "unknown")
            digest.update(canonical_json(values))
    return digest.hexdigest()


def _inspect(project, rows, deadline, completing, created, *, manual=None):
    retaining = manual is not None
    paired = {item["owner"] for item, _ in rows.values() if item["kind"] == "worker"}
    standalone = set()
    boot = wave_retirement._boot_seconds()
    owners = set()
    children = set()
    git = set()
    checkouts = {}
    by_pid = {pid: rid for rid, pid in created.items()}
    _check(len(by_pid) == len(created) and all(type(pid) is int for pid in by_pid),
           "ambiguous worktree creation PID")
    for fields, processes in rows.values():
        writer = writer_barrier.Writer(**fields)
        _check(writer.epoch == project.epoch and writer.kind in ("worker", "git")
               and writer.channels == canonical_json(writer_barrier._CHANNELS[writer.kind]).decode(),
               "unconfirmed ordinary writer")
        wave_retirement._finished(writer, processes, project=project, inventory_deadline=deadline,
                                  require_leader=not retaining, external_only=retaining, paired_worker=writer.owner in paired)
        for raw in (writer.owner, *(p["identity"] for p in processes)):
            identity = json.loads(raw)
            seconds, micros = identity["started"]
            _check(raw == _encode(identity) and micros < 1_000_000
                   and seconds * 1_000_000 + micros <= time.time_ns() // 1000, "ambiguous writer birth")
        owner = json.loads(writer.owner)
        _check(owner["pid"] != os.getpid() or writer == completing, "current writer still present")
        pair = (writer.kind, writer.owner)
        _check(pair not in owners, "duplicate writer owner")
        owners.add(pair)
        if writer.kind == "git":
            git.add(writer.owner)
            _check(len(processes) == 2 and len({p["pid"] for p in processes}) == 2,
                   "incomplete Git group observations")
            # The ref transaction finishes before the checkout process starts.
            first, last = sorted(processes, key=lambda p: json.loads(p["identity"])["started"])
            _check(json.loads(first["identity"])["started"] < json.loads(last["identity"])["started"]
                   and last["pid"] in by_pid, "Git group differs from checkout creation")
            checkout = by_pid.pop(last["pid"])
            if retaining and checkout in manual:
                _check(writer.owner not in paired, "ambiguous manual issuance")
                standalone.add(writer.owner)
            checkouts[checkout] = writer.session_id
            for child in processes:
                raw = child["identity"]
                birth = json.loads(raw)["started"]
                _check(raw not in children and child["pid"] not in (os.getpid(), owner["pid"])
                       and birth > owner["started"] and not owner["started"][0] < boot <= birth[0],
                       "ambiguous Git child")
                children.add(raw)
    _check(all(("worker", owner) in owners for owner in git - standalone)
           and not children.intersection(owner for _, owner in owners), "unpaired Git owner or overlapping group")
    _check(not by_pid, "missing Git group for checkout")
    return {"workers": len(paired), "git": len(git), "children": len(children),
            "checkout_sessions": checkouts}


def _publish(db, plan, rows):
    _check(_snapshot(db) == plan["journal"] and _evidence(db, "unknown") == rows, "writer snapshot changed")
    changed = db.executemany("UPDATE writer_sessions SET phase='stopped' WHERE session_id=? AND phase='unknown'",
                             [(sid,) for sid in rows])
    _check(changed.rowcount == len(rows), "writer group changed")
    # This is an audit event on a terminal resource. It has no resource transition.
    receipt = _receipt(plan)
    db.execute("""INSERT INTO operations(operation_id,resource_id,action,version,epoch,expected_revision,
                  revision,preconditions,phase,receipt)
                  SELECT ?,resource_id,?,?,epoch,revision,revision,?,'confirmed',? FROM resources
                  WHERE resource_id=? AND kind='worktree' AND status='released'""",
               (receipt["plan_id"][:32], ACTION, plan["sequence"], _encode(plan), _encode(receipt), plan["anchor"]))


def _head(scan):
    path = scan.project.common / "HEAD"
    ref = read_local_regular_file(path, 16384, expected=scan.watch(path))
    oid = tree_archive.git(scan.root, "rev-parse", "--verify", "HEAD^{commit}", deadline=scan.meter.deadline)
    return {"commit": oid.strip().decode(), "reference": issuance._hash(ref)}


def _decide(scan, *, apply=None, automatic=False, completing=None):
    project, store, deadline = scan.project, scan.store, scan.meter.deadline
    trees = {rid: row for rid, row in scan.rows.items() if row["kind"] == "worktree" and rid not in scan.frozen}
    _check(scan.idle and not scan.problems and not scan.eligible and not scan.candidates and not scan.paused
           and not scan.pins and trees and _settled(scan)
           and all(row["status"] == "released" or row["kind"] in ("packet", "log")
                   or row["resource_id"] in scan.frozen for row in scan.rows.values())
           and all(row["policy"].get("workflow") is True for row in trees.values()),
           "need a clean inventory with all ordinary worktrees released")
    for row in trees.values():
        external_worktrees._absent(scan, row)
    with issuance.state_lock_v2(project, indexed=True):
        snapshot = runtime_state._snapshot(store)
        wave_retirement.check_idle_state(runtime_state.project_view(snapshot.state))
        with store._transaction(write=False) as db:
            scan.watch(project.database)
            barrier = writer_barrier._status(db)
            rows = _evidence(db, "unknown")
            _check(barrier["phase"] == "open" and not barrier["reason"] and barrier["active"] == len(rows)
                   and not db.execute("SELECT 1 FROM output_heads WHERE pending IS NOT NULL").fetchone(),
                   "active writer or pending publication")
            receipts = verified(db, project)
            journal = _snapshot(db)
    covered = {rid for plan in receipts.values() for rid in plan["checkout_sessions"]}
    _check(covered <= trees.keys(), "missing released checkout")
    if not rows:
        _check(covered == trees.keys(), "missing writer history for released checkout")
        _check(apply is None or apply in receipts, "unknown writer plan")
        return {"changed": False, "ended": 0, "applied": apply is not None, "plan_id": apply,
                "remaining": 0, "read_only": apply is None}
    # An embedded caller can own multiple commands. Only the exact
    # completing command has surrendered its hold. Defer the whole set
    # without changing the outcome of the independent resource audit.
    legacy = any(item["group_id"] != writer_barrier.wave_group(sid) for sid, (item, _) in rows.items())
    if automatic and (legacy or scan.finalized - covered or any(
        json.loads(item["owner"])["pid"] == os.getpid() and writer_barrier.Writer(**item) != completing
        for sid, (item, _) in rows.items()
    )):
        return {"changed": False, "ended": 0, "remaining": len(rows)}
    _check(project.generation == 1 or not legacy, "unconfirmed pre-existing writer group")
    created = {rid: scan.creation_pids[rid] for rid in trees.keys() - covered}
    counts = _inspect(project, rows, deadline, completing, created)
    plan = {"project": project.project_id, "generation": project.generation, "epoch": project.epoch,
            "binding": _digest(project.binding), "journal": journal, "state": snapshot.digest,
            "policy": scan.policy_hash, "selected": scan.selected,
            "config": issuance._hash(issuance._input(scan.app / "config.toml", 1024 * 1024)),
            "head": _head(scan), "anchor": min(trees),
            "worktrees": len(trees), "finalized_worktrees": len(scan.finalized),
            "sessions": sorted(rows), "observations": _digest(rows), "sequence": len(receipts) + 1,
            "approval": "wave" if automatic else "owner", **counts}
    receipt = _receipt(plan)
    _check(apply is None or apply == receipt["plan_id"], "writer plan changed, inspect again")
    changed = automatic or apply is not None
    _check(_settled(scan) and _head(scan) == plan["head"], "Git changed during inspection")
    with issuance.state_lock_v2(project, indexed=True):
        scan.check_state()
        _check(not scan.problems and wave_retirement.enabled(project), "downtime or publication changed")
        for path in reversed(scan.versions):
            scan.watch(path)
        if changed:
            with store._transaction(deadline=deadline) as db:
                scan.watch(project.database)
                _publish(db, plan, rows)
                _check(verified(db, project)[receipt["plan_id"]] == plan, "writer receipt mismatch")
    return {**plan, **receipt, "owner_approved": changed and not automatic, "read_only": not changed,
            "changed": changed, "applied": changed, "ended": len(rows) if changed else 0,
            "remaining": 0 if changed else len(rows)}


def _settled(scan):
    admins = set(linked_admins(scan.project.common))
    return admins == set(scan.admins) if scan.frozen else not admins


def finalize(store, args, deadline):
    project = store.project
    _check(ordinary_waves(project) and wave_retirement.enabled(project),
           "ordinary native or in-place macOS v2 guaranteed downtime required")
    include = bool(getattr(args, "include_completed", False))
    _check(not include or getattr(args, "retain_existing", False), "requires --retain-existing")
    _check(bool(args.owner_approved) == (args.apply is not None), "confirm --owner-approved on apply only")
    with worktree_maintenance_lock(project.root, create=False):
        if args.apply is not None:
            with issuance.state_lock_v2(project, indexed=True):
                worktree_finalization.recover(store, deadline)
        if getattr(args, "retain_existing", False):
            from ai_task.retained_history import retain

            return retain(store, args.apply, deadline, include=include)
        scan = v2_inventory._Inventory(store, current_budget(), 250000, 2 * 1024**3)
        scan.idle = True
        try:
            scan.reconcile()
            return _decide(scan, apply=args.apply)
        except (AttributeError, IndexError, RecursionError) as exc:
            raise LifecycleError("unavailable writer history") from exc


def finish_wave(scan, completing, *, after_release):
    # A pass over migrated reserves can finish without a native checkout.
    # There is then no release receipt to anchor a writer decision.
    if not any(row["kind"] == "worktree" and rid not in scan.frozen for rid, row in scan.rows.items()):
        return 0
    if not after_release:
        # A later wave window may finish post-release commands or resume
        # an interrupted audit. An external finalization needs an owner plan.
        with scan.store._transaction(write=False) as db:
            if not db.execute("SELECT 1 FROM writer_sessions WHERE phase='unknown'").fetchone():
                return 0
            covered = {rid for plan in verified(db, scan.project).values() for rid in plan["checkout_sessions"]}
            if scan.finalized - covered:
                return 0
    if (scan.pins or scan.paused or scan.candidates or scan.live_workers or not _settled(scan)
            or any(row["kind"] == "worktree" and row["policy"].get("workflow") is not True
                   and row["resource_id"] not in scan.frozen for row in scan.rows.values())
            or any(row["status"] != "released" and row["kind"] not in ("packet", "log")
                   and row["resource_id"] not in scan.frozen for row in scan.rows.values())):
        return 0
    return _decide(scan, automatic=True, completing=completing)["ended"]
