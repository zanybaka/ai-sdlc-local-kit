"""One owner-confirmed inventory of pre-wave in-place work. Never release old resources."""

from __future__ import annotations

import json
import re
import stat

from ai_task import issuance, runtime_state, wave_retirement, writer_barrier
from ai_task.issuance import _check, _digest
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.maintenance_budget import current_budget
from ai_task.project_mode import LifecycleError, _private, ordinary_waves, present
from ai_task.resource_journal import _encode, _row

ACTION = "retain-writers"


def _receipt(plan):
    return {"plan_id": _digest(plan), "scope": "retention-only", "owner_approved": True,
            "descendants_confirmed": False, "released": 0}


def record(db, project, stopped=None):
    """Check all stopped observations even when reading an older workflow."""
    from ai_task import writer_history
    if project.generation != 2:
        return None
    events = db.execute("SELECT * FROM operations WHERE action=? ORDER BY version LIMIT 3", (ACTION,)).fetchall()
    if not events:
        return None
    _check(len(events) <= 2 and ordinary_waves(project), "ambiguous historical writer receipt")
    if stopped is None:
        stopped = writer_history._evidence(db, "stopped")
    prior = None
    for event in events:
        prior = _verified(db, project, stopped, _row(event), prior)
    return prior


def _extension(prior, plan):
    _check(not prior.get("completed") and plan["original"] == _digest(prior)
           and plan["completed"] and set(plan["sessions"]) - set(plan["completed"]) == set(prior["sessions"])
           and prior["checkout_sessions"].items() <= plan["checkout_sessions"].items()
           and all(plan[k] == prior[k] for k in ("head", "policy", "state", "review", "previous"))
           and all(plan["baseline"][k] == prior["baseline"][k] for k in ("paths", "refs", "missing_links", "missing")),
           "changed original retention inventory")


def _verified(db, project, stopped, event, prior):
    from ai_task.history_reconciliation import _saved

    plan = event["preconditions"]
    receipt = _receipt(plan)
    ids = plan["sessions"]
    anchor = db.execute("SELECT * FROM resources WHERE resource_id=?", (plan["anchor"],)).fetchone()
    _check(anchor and anchor["status"] == "live" and anchor["kind"] == "worktree"
           and event["revision"] == event["expected_revision"] == anchor["revision"]
           and event["resource_id"] == min(plan["checkout_sessions"]) == plan["anchor"]
           and event["epoch"] == project.epoch == plan["epoch"] == anchor["epoch"]
           and event["phase"] == "confirmed" and event["version"] == (2 if prior else 1) and event["cursor"] is None
           and event["last_update"] is None and event["operation_id"] == receipt["plan_id"][:32]
           and event["receipt"] == receipt and plan["binding"] == _digest(project.binding)
           and ids and ids == sorted(set(ids)), "invalid retained writer receipt")
    if prior:
        _extension(prior, plan)
    else:
        _check("original" not in plan, "missing original retention")
    _check(stopped.keys() >= set(ids), "missing retained sessions")
    rows = {sid: stopped[sid] for sid in ids}
    old = _legacy(rows)
    _check(old and sorted(rows.keys() - old.keys()) == plan.get("completed", [])
           and any(r["kind"] == "git" for r, _ in old.values())
           and _digest(rows) == plan["observations"] and set(plan["checkout_sessions"].values()) == {s for s in rows if rows[s][0]["kind"] == "git"},
        "changed retained writer history")
    saved = _saved(project)
    _check(_digest(saved) == plan["review"] and _prior(saved, rows, stopped) == plan["previous"],
           "changed earlier historical review")
    return plan


def _prior(saved, rows, stopped):
    if not saved:
        return []
    expected = {item["session_id"]: (item, []) for item in saved["plan"]["inventory"]["writers"]}
    present_ids = expected.keys() & rows.keys()
    _check(not present_ids or present_ids == expected.keys(), "partial previous review")
    source = rows if present_ids else stopped
    _check(all(source.get(k) == pair for k, pair in expected.items()), "unconfirmed earlier review")
    return sorted(present_ids)


def _other_issuances(scan, created):
    """Match the remaining issuances against distinct post-upgrade groups."""
    from ai_task import writer_history

    with scan.store._transaction(write=False) as db:
        covered = {rid for plan in writer_history.verified(db, scan.project).values()
                   for rid in plan["checkout_sessions"]}
        others = writer_history._evidence(db, "unknown")
    _check(not covered.intersection(scan.frozen) and covered <= set(created.values()),
           "overlap with a released wave")
    pending = {pid: rid for pid, rid in created.items() if rid not in covered}
    following = set(pending.values())
    owners = {item["owner"] for item, _ in others.values()
              if item["kind"] == "worker" and item["session_id"] not in scan.adopting}
    for sid, (item, children) in others.items():
        if sid in scan.adopting or item["kind"] != "git":
            continue
        _check(item["owner"] in owners and len(children) == 2, "unconfirmed new Git group")
        pid = max(children, key=lambda p: json.loads(p["identity"])["started"])["pid"]
        _check(pid in pending and scan.rows[pending.pop(pid)]["policy"].get("workflow") is True,
               "unmatched post-upgrade Git issuance")
    _check(not pending, "unassigned checkout issuance")
    return following


def _legacy(rows):
    selected = {}
    old, current = set(), set()
    for sid, (item, children) in rows.items():
        historical = item["group_id"] != writer_barrier.wave_group(sid)
        if historical:
            _check(item["kind"] in ("git", "worker"), "unsupported old writer")
            selected[sid] = (item, children)
        identities = old if historical else current
        for value in (item["owner"], *(child["identity"] for child in children)):
            _check(isinstance(value, str), "unconfirmed historical process")
            identities.add(_encode(decode_evidence(value.encode())))
    _check(old.isdisjoint(current), "overlapping historical and current writers")
    return selected


def _hold_reasons(body, run):
    """Describe missing evidence without granting a review, acceptance or release."""
    from ai_task import worker_retirement
    from ai_task.scheduling import unfinished_worker_check_count

    reasons = []
    unfinished = unfinished_worker_check_count(run)
    if unfinished:
        reasons.append(f"unfinished worker checks: {unfinished}")
    if run.get("status") != "superseded" or run.get("verdict") != "rework" or "failed_retention" in run:
        return reasons
    revision = (run.get("verify_checkout_receipt") or {}).get("checkout", {}).get("revision")
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", revision):
        return [*reasons, "missing Verify revision for rework"]
    try:
        worker_retirement.rework_proof(run, None)
    except (LifecycleError, AttributeError, KeyError, TypeError, ValueError):
        pass
    else:
        return reasons
    checkpoint = worker_retirement.checkpoint_for_run(body, run["id"])
    if checkpoint and checkpoint.get("verdict") == "rework":
        branch = checkpoint["branches"]["independent_review"]
        reviewer = body["runs"].get(branch.get("run_id"), {})
        session = reviewer.get("review_sessions", {}).get(branch.get("session_id"), {})
        wave = checkpoint.get("revision")
        if (isinstance(wave, str) and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", wave)
                and wave != revision and reviewer.get("id") in checkpoint["member_run_ids"]
                and branch.get("status") in ("passed", "failed") and session.get("status") == "finished"
                and session.get("revision") == wave and session.get("source") == "wave-checkpoint"):
            return [*reasons, f"wave review covers {wave}, missing rework review for checkout {revision}"]
    return [*reasons, f"missing rework review for checkout {revision}"]


def _describe(scan, current, body, plan):
    """Look at every copy even if normal workflow verification stops at an earlier run."""
    for rid, row in scan.rows.items():
        if row["kind"] != "worktree" or row["status"] != "live" or not row["policy"].get("workflow"):
            continue
        scan.meter.check()
        key = row["producer"]
        run = body["runs"].get(key)
        if not run or run.get("status") not in ("superseded", "done"):
            continue
        reasons = _hold_reasons(body, run)
        if not reasons:
            continue
        _check(row["path"] == f".ai-task/worktrees/{key}" and current["runs"][key]["worktree_resource"] == rid,
               "unconfirmed checkout binding")
        preview = "ai-task lifecycle finalize-writers --retain-existing"
        if plan and rid in plan["checkout_sessions"]:
            action = "already retained, keep the original evidence in place"
        elif scan.adopting and rid in scan.counts["checkout_sessions"]:
            action = "selected for retention only, keep the original evidence in place"
        elif plan and plan.get("completed"):
            action = "keep in place, outside the historical retention decision"
        elif plan or scan.adopting:
            action = ("keep in place. Only for completed work in the original inventory, preview "
                      f"{preview} --include-completed --plan")
        else:
            action = f"keep in place. If pre-wave groups exist, inspect {preview} --plan"
        scan.checkout_holds[rid] = {"path": row["path"], "reasons": reasons, "next_action": action}


def bind(scan, current, raw):
    """Bind immutable prior attempts. Newly issued resources never join this set."""
    from ai_task import writer_history

    if scan.project.generation != 2:
        return
    with scan.store._transaction(write=False) as db:
        plan = record(db, scan.project)
    if not plan and not scan.adopting:
        if current and ordinary_waves(scan.project):
            _describe(scan, current, runtime_state._body(current), plan)
        return
    refs = {ref: oid for ref, oid, link in (line.decode().split(" ") for line in raw.splitlines()) if not link}
    following = set()
    additional = set()
    if plan and not scan.adopting:
        scan.frozen = set(plan["checkout_sessions"])
        scan.baseline = plan["baseline"]
    else:
        created = {}
        for rid, row in scan.rows.items():
            if row["kind"] != "worktree":
                continue
            op = scan.operations[rid, "issue", 1]
            path = scan.lifecycle / op["operation_id"] / "exit.json"
            data = read_local_regular_file(path, 16384, expected=_private(path))
            _check(issuance._hash(data) == row["identity"]["exit"], "checkout evidence changed")
            pid = json.loads(data)["creation_pid"]
            _check(pid not in created, "ambiguous checkout creation")
            created[pid] = rid
        manual = set()
        selected = {}
        for item, children in scan.adopting.values():
            if item["kind"] != "git":
                continue
            _check(len(children) == 2, "expected both Git children")
            pid = max(children, key=lambda p: json.loads(p["identity"])["started"])["pid"]
            _check(pid in created, "missing original checkout issuance")
            rid = created.pop(pid)
            selected[rid] = pid
            scan.frozen.add(rid)
            if not scan.rows[rid]["policy"].get("workflow"):
                manual.add(rid)
        _check(scan.frozen, "missing historical trees")
        following = _other_issuances(scan, created)
        # Inspect outstanding later trees in place for this non-releasing pass.
        # The default receipt excludes them. Normal checks apply on the next pass.
        scan.frozen.update(following)
        scan.counts = writer_history._inspect(
            scan.project, scan.adopting, scan.meter.deadline, None,
            selected, manual=manual,
        )
        additional = {rid for rid, sid in scan.counts["checkout_sessions"].items()
                      if sid in getattr(scan, "completed", ())}
        _check(bool(additional) == bool(getattr(scan, "completed", ())), "missing completed checkout")
        _check(set(selected) - additional, "missing pre-wave checkout")
    body = runtime_state._body(current)
    _describe(scan, current, body, plan)
    summary = {}
    for rid in sorted(scan.frozen):
        row = scan.rows[rid]
        key = row["producer"]
        run = body["runs"][key]
        issued = current["runs"][key]
        _check(row["kind"] == "worktree" and row["status"] == "live"
               and key == run["id"] and rid == issued["worktree_resource"]
               and run["transition_id"] == scan.issuances[key] and row["path"] == f".ai-task/worktrees/{key}"
               and run["status"] in ("done", "superseded")
               and (issued.get("workflow") or run["status"] == "superseded")
               and not any(run.get(k) for k in ("pid", "sync_controller_pid", "native_resume_controller_pid",
                                               "pending_acceptance", "protected", "pinned", "keep_worktree")),
               "unfinished historical attempt")
        exists = present(scan.root / row["path"])
        head = refs.get(row["ref"])
        _check(not exists or head, "missing retained branch")
        proof = run.get("verify_checkout_receipt") or {}
        revision = proof.get("checkout", {}).get("revision")
        _check(not revision or not head or revision == head, f"{row['path']}: changed historical revision")
        if rid in following or rid in additional:
            _check(issued.get("workflow") is True and exists and revision == head and head
                   and run["verify_status"] == "passed" and run["exit_code"] == 0
                   and run["verdict"] == ("approve" if run["status"] == "done" else "rework"),
                   "unfinished intervening checkout")
        if rid not in following:
            summary[rid] = [_digest(row), _digest(issued), _digest(run), head, exists, rid in scan.external]
        if head:
            scan.branches[row["ref"]] = head
        scan.known.add(scan.app / "runs" / key)
    if scan.adopting and plan:
        _check(_digest({rid: summary[rid] for rid in plan["checkout_sessions"]}) == plan["baseline"]["runs"],
               "original retained worktrees changed")
    if scan.adopting:
        scan.baseline = {"runs": _digest(summary), "paths": {}, "refs": {}, "missing_links": [],
                         "missing": sum(not v[4] and not v[5] for v in summary.values()),
                         "present": sum(v[4] for v in summary.values())}
    _check(_digest(summary) == scan.baseline["runs"], "retained worktree inventory changed")
    if not scan.adopting:
        for ref, head in scan.baseline["refs"].items():
            _check(ref not in scan.branches and refs.get(ref) == head, "retained ref changed")
            scan.branches[ref] = head


def opaque(scan, path, info):
    """Account for an old opaque root without claiming ownership of its contents."""
    if not scan.frozen:
        return False
    relative = str(path.relative_to(scan.app))
    identity = [info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), info.st_birthtime.hex()]
    paths = scan.baseline["paths"]
    if scan.adopting:
        paths[relative] = identity
    if relative not in paths:
        return False
    _check(paths[relative] == identity, "historical path replaced")
    scan.hold(".ai-task/" + relative, "retained", "historical, contents outside release scope")
    scan.retained += 1
    return True


def _supplement(db, prior, pending):
    """Prove that ONLY the original retention happened since the first plan."""
    from ai_task import writer_history

    original = set(prior["sessions"])
    _check(pending and not prior.get("completed") and not _legacy(pending)
           and writer_history._snapshot(db, exclude_intent=_digest(prior)[:32], prior_sessions=original)
           == prior["journal"], "intervening journal change, preserve all copies")
    stopped = writer_history._evidence(db, "stopped")
    return {**pending, **{sid: stopped[sid] for sid in original}}


def _publish(db, project, plan, rows):
    from ai_task import writer_history

    pending = writer_history._evidence(db, "unknown")
    version = 1
    selected = rows
    if "original" in plan:
        prior = record(db, project)
        _check(prior and _digest(prior) == plan["original"], "missing original plan")
        selected = pending
        pending = _supplement(db, prior, pending)
        version = 2
    old = _legacy(pending)
    _check(writer_history._snapshot(db) == plan["journal"] and old
           and (pending if plan.get("completed") else old) == rows
           and sorted(rows.keys() - old.keys()) == plan.get("completed", []), "historical writer set changed")
    changed = db.executemany("UPDATE writer_sessions SET phase='stopped' WHERE session_id=? AND phase='unknown'",
                            [(sid,) for sid in selected])
    _check(changed.rowcount == len(selected), "historical writer changed")
    receipt = _receipt(plan)
    db.execute("""INSERT INTO operations(operation_id,resource_id,action,version,epoch,expected_revision,
                  revision,preconditions,phase,receipt)
                  SELECT ?,resource_id,?,?,epoch,revision,revision,?,'confirmed',? FROM resources
                  WHERE resource_id=? AND kind='worktree' AND status='live'""",
               (receipt["plan_id"][:32], ACTION, version, _encode(plan), _encode(receipt), plan["anchor"]))
    _check(record(db, project) == plan, "unconfirmed historical writer decision")
    writer_history.verified(db, project)


def retain(store, apply, deadline, *, include=False):
    from ai_task import v2_inventory, writer_history
    from ai_task.history_reconciliation import _saved

    project = store.project
    _check(project.generation == 2, "requires in-place migration")
    saved = _saved(project)
    with issuance.state_lock_v2(project, indexed=True):
        snapshot = runtime_state._snapshot(store)
        wave_retirement.check_idle_state(runtime_state.project_view(snapshot.state))
        with store._transaction(write=False) as db:
            prior = record(db, project)
            writer_history.verified(db, project)
            barrier = writer_barrier._status(db)
            all_rows = writer_history._evidence(db, "unknown")
            _check(barrier["phase"] == "open" and not barrier["reason"] and barrier["active"] == len(all_rows),
                   "active writer, wait for downtime")
            extend = prior and include and not prior.get("completed")
            if extend:
                all_rows = _supplement(db, prior, all_rows)
            rows = _legacy(all_rows)
            previous = _prior(saved, rows, writer_history._evidence(db, "stopped"))
            journal = writer_history._snapshot(db)
    if prior and not extend:
        key = prior.get("original", _digest(prior)) if not include else _digest(prior)
        _check(not rows and (include or "original" in prior or not prior.get("completed"))
               and apply in (None, key), "different prior writer decision")
        return {"plan_id": key, "changed": False, "ended": 0, "released": 0,
                "remaining": len(all_rows), "read_only": True}
    _check(rows, "no pre-wave sessions")
    scan = v2_inventory._Inventory(store, current_budget(), 250000, 2 * 1024**3)
    scan.idle = True
    scan.completed = sorted(all_rows.keys() - rows.keys()) if include else []
    _check(not include or scan.completed, "no intervening wave to retain")
    if include:
        rows = all_rows
    scan.adopting = rows
    scan.reconcile()
    _check(not scan.problems, next(iter(scan.report()["reasons"]), "unconfirmed historical inventory"))
    _check(not scan.pins and not scan.paused and not scan.eligible, "pinned or pending resources")
    plan = {"binding": _digest(project.binding), "epoch": project.epoch, "state": snapshot.digest,
            "journal": journal, "review": _digest(saved), "previous": previous, "sessions": sorted(rows), "anchor": min(scan.counts["checkout_sessions"]),
            "observations": _digest(rows), "head": writer_history._head(scan), "baseline": scan.baseline,
            "policy": scan.policy_hash, **scan.counts}
    if include:
        plan["completed"] = scan.completed
    count = len(rows)
    if extend:
        plan["original"] = _digest(prior)
        _extension(prior, plan)
        count = len(scan.completed)
    key = _digest(plan)
    _check(apply in (None, key), "historical plan changed, inspect again")
    with issuance.state_lock_v2(project, indexed=True):
        scan.check_state()
        _check(wave_retirement.enabled(project) and _saved(project) == saved, "retention authority changed")
        for path in reversed(scan.versions):
            scan.watch(path)
        if apply:
            with store._transaction(deadline=deadline) as db:
                scan.watch(project.database)
                _publish(db, project, plan, rows)
    offset = len(prior["sessions"]) if extend else 0
    selected = plan["checkout_sessions"].keys() - (prior["checkout_sessions"].keys() if extend else set())
    paths = sorted(scan.rows[rid]["path"] for rid in selected)
    limit = v2_inventory._SUMMARY_LIMIT
    return {"plan_id": key, "changed": bool(apply), "read_only": not apply, "released": 0,
            "ended": count if apply else 0, "remaining": len(all_rows) - offset - (count if apply else 0),
            "selected_worktrees": paths[:limit], "selected_worktrees_omitted": max(0, len(paths) - limit),
            **scan.checkout_report(),
            "retained": len(plan["checkout_sessions"]), "selected": count, "workers": plan["workers"] - (prior["workers"] if extend else 0),
            "pre_wave": count - len(scan.completed), "completed": len(scan.completed),
            "git": plan["git"] - (prior["git"] if extend else 0),
            "children": plan["children"] - (prior["children"] if extend else 0), "missing": scan.baseline["missing"]}
