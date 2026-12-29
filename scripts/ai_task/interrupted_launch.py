"""Owner-reviewed retention of ordinary launches. No acceptance or release."""

from __future__ import annotations

import json
import time

from ai_task import (
    issuance,
    runtime_state,
    tree_archive,
    v2_inventory,
    wave_retirement,
    writer_barrier,
    writer_history,
)
from ai_task.interrupted_writers import _absent, _check
from ai_task.issuance import _digest, _hash
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.maintenance_budget import current_budget
from ai_task.project_mode import WORKTREE_PASS_BYTES, LifecycleError, _private, present
from ai_task.resource_journal import _encode, _row, canonical_json
from ai_task.run_acceptance import _stamp
from ai_task.run_snapshots import load_run_snapshot

_ACTION = "retain-launch"


def _attempt(issued, run):
    _check(issued.get("workflow") is True and issued["status"] == "prepared"
           and run["transition_id"] == issued["transition_id"] and issued["worktree_resource"]
           and not any(run.get(k) for k in ("worker_ownership_pending", "delivery_events", "review_sessions",
                                            "pending_acceptance", "worker_receipt_at", "worker_launched_at",
                                            "worker_progress_at", "worker_started_at",
                                            "accepted_revision", "worker_result_at", "detached", "verdict"))
           and all(run.get(k) is None for k in ("pid", "sync_controller_pid", "native_resume_controller_pid")),
           "expected an interrupted launch without worker activity")
    if runtime_state.returned_worker(run):
        _check(run == dict(issued, status="superseded", superseded_at=run["superseded_at"],
                           status_note=run["status_note"]) and run["status_note"].strip())
    else:
        _check(runtime_state.stopped_launch(run) and run["run_dir"] == ".ai-task/runs/" + issued["id"]
               and _stamp(run["started_at"]) <= _stamp(run["finished_at"]))
        if run["status"] == "stopped":
            _check(run["status_note"] == "in-session run stopped by the operator")
        else:
            _check(_stamp(run["finished_at"]) <= _stamp(run["superseded_at"]))
        if run.get("late_worker_activity"):
            _check(run.get("worker_ownership_pending") is False
                   and _stamp(run["late_worker_activity"]["at"]) <= _stamp(run.get("worker_stopped_at")))


def _receipt(plan):
    return {"plan_id": _digest(plan), "scope": "retention-only", "owner_approved": True,
            "descendants_confirmed": False, "released": 0}


def holds(db, project, raw):
    """Only these exact attempts may be inventoried without a successful handoff."""
    if project.generation != 1 or project.profiled:
        return {}
    result = {}
    seen = set()
    attempts = runtime_state._body(raw)["runs"]
    for entry in db.execute("SELECT * FROM operations WHERE action=?", (_ACTION,)):
        op = _row(entry)
        plan = op["preconditions"]
        receipt = _receipt(plan)
        key = receipt["plan_id"]
        item = db.execute("SELECT * FROM resources WHERE resource_id=?", (op["resource_id"],)).fetchone()
        _check(item and item["status"] == "live" and item["kind"] == "worktree"
               and op["expected_revision"] == op["revision"] == item["revision"]
               and op["epoch"] == project.epoch == item["epoch"] and plan["binding"] == _digest(project.binding)
               and op["version"] == 1 and op["operation_id"] == key[:32] and op["phase"] == "confirmed"
               and op["cursor"] is None and op["last_update"] is None and op["receipt"] == receipt
               and op["resource_id"] == min(v["resource"] for v in plan["runs"].values()),
               "invalid launch retention receipt")
        for name, info in plan["runs"].items():
            run = attempts[name]
            issued = raw["runs"][name]
            _attempt(issued, run)
            _check(name not in result and info["resource"] == issued["worktree_resource"]
                   and info["attempt"] == _digest(runtime_state.launch_identity(run)), "changed retained launch")
            for session in info["sessions"]:
                sid = session["session_id"]
                _check(sid not in seen and writer_barrier._session(
                    db, writer_barrier.Writer(**session))["phase"] == "unknown", "changed launch writer")
                seen.add(sid)
                rows = db.execute("SELECT pid,pgid,identity FROM writer_processes WHERE session_id=? ORDER BY rowid",
                                  (sid,)).fetchall()
                expected = info["children"] if session["kind"] == "git" else []
                _check(canonical_json(list(map(tuple, rows))) == canonical_json(expected), "changed Git observations")
            if not info["children"]:
                # An older issue only sealed the checkout PID. Never manufacture a birth time.
                wave_retirement._absent(info["creation_pid"])
                wave_retirement._absent(info["creation_pid"], group=True)
            result[name] = info
    return result


def _pairs(db, project):
    writer_history.verified(db, project)
    barrier = writer_barrier._status(db)
    _check(barrier["phase"] == "open" and not barrier["operation_id"] and not barrier["owner"]
           and not barrier["reason"] and barrier["epoch"] == project.epoch
           and not db.execute("SELECT 1 FROM operations WHERE phase!='confirmed' LIMIT 1").fetchone()
           and not db.execute("SELECT 1 FROM paused_preservations LIMIT 1").fetchone()
           and not db.execute("SELECT 1 FROM acceptances WHERE phase='intent' LIMIT 1").fetchone())
    opened = writer_history._evidence(db, "open")
    rows = {**opened, **writer_history._evidence(db, "unknown")}
    _check(len(rows) == barrier["active"])
    workers, git = {}, {}
    for sid, (fields, children) in rows.items():
        writer = writer_barrier.Writer(**fields)
        _absent(fields)
        wave_retirement._finished(writer, children)
        _check(writer.epoch == project.epoch and writer.channels == canonical_json(writer_barrier._CHANNELS[writer.kind]).decode()
               and writer.group_id == writer_barrier.wave_group(sid), "foreign launch session")
        owners = workers if writer.kind == "worker" else git
        _check(writer.owner not in owners, "ambiguous launch owner")
        owners[writer.owner] = sid
    return rows, opened, workers, git


def _pair(db, rows, opened, workers, git, marker, returned, stat, resource, boot, initialized):
    pid = marker["creation_pid"]
    wave_retirement._absent(pid)
    wave_retirement._absent(pid, group=True)
    sealed = marker.get("launch")
    if sealed is not None:
        owner = sealed["owner"]
        _check(git.get(owner) == sealed["git"] and workers.get(owner) == sealed["worker"])
    else:
        # Before the exit receipt included sessions, the only persisted child
        # of an open Git registration was the checkout PID in that receipt.
        matches = [owner for owner, sid in git.items() if any(p["pid"] == pid for p in rows[sid][1])]
        if not matches and returned:
            matches = [owner for owner, sid in git.items() if sid in opened and not rows[sid][1]]
            _check(len(opened) == 2, "ambiguous interrupted pair")
        _check(len(matches) == 1, "ambiguous Git issuance")
        owner = matches[0]
    _check(owner in workers and owner in git, "missing launch writer")
    worker, group = workers[owner], git[owner]
    # The checkout directory is created under maintenance after both
    # registrations. An earlier launch cannot borrow a later writer.
    seconds, micros = json.loads(owner)["started"]
    created = float.fromhex(marker["directory"][2])
    _check(initialized < seconds + micros / 1_000_000 < created <= stat.st_birthtime <= time.time()
           and not seconds < boot <= created
           and json.loads(owner)["pid"] != pid, "launch owner conflicts with checkout creation")
    pair = db.execute("SELECT session_id FROM writer_sessions WHERE rowid >= "
                      "(SELECT rowid FROM writer_sessions WHERE session_id=?) ORDER BY rowid LIMIT 2",
                      (worker,)).fetchall()
    # A handled write failure unwinds both contexts. The resulting two
    # unknown registrations still need both original Git observations below.
    # An open Git session can only be nested inside an open worker.
    _check((group not in opened or (worker in opened and returned))
           and (sealed is not None or [r[0] for r in pair] == [worker, group]),
           "unconfirmed launch pair")
    children = [list(row) for row in db.execute(
        "SELECT pid,pgid,identity FROM writer_processes WHERE session_id=? ORDER BY rowid", (group,))]
    if sealed is not None:
        _check(not children if group in opened else children == sealed["children"])
        children = sealed["children"]
    if children:
        _check(len(children) == 2 and children[1][0] == pid and children[0][0] != pid)
        previous = json.loads(owner)["started"]
        for number, pgid, identity in children:
            _absent({"owner": identity})
            child = json.loads(identity)
            seconds, micros = child["started"]
            _check(number == pgid == child["pid"] and number != json.loads(owner)["pid"]
                   and child["started"] > previous and created < seconds + micros / 1_000_000
                   and seconds + micros / 1_000_000 <= stat.st_birthtime and not created < boot <= seconds, "ambiguous Git child")
            wave_retirement._absent(pgid, group=True)
            previous = child["started"]
    else:
        _check(sealed is None and group in opened, "missing Git observations")
        # update-ref may have left descendants even if the checkout group
        # is gone. An older exit record has no PID for this first group.
        _check(max(stat.st_birthtime, stat.st_mtime) < boot,
               "missing Git group history, reboot macOS before reconciling this older launch")
        for other, sid in git.items():
            if sid != group and not rows[sid][1]:
                seconds, micros = json.loads(other)["started"]
                _check(seconds + micros / 1_000_000 > created and other in workers,
                       "ambiguous earlier Git owner")
        # Require a bijection in issuance order. An empty replay or manual
        # registration cannot replace the original issuance pair.
        issued = [r[0] for r in db.execute(
            "SELECT resource_id FROM resources WHERE kind='worktree' ORDER BY rowid")]
        material = [r[0] for r in db.execute(
            "SELECT session_id FROM writer_sessions s WHERE kind='git' AND (phase='open' OR "
            "EXISTS (SELECT 1 FROM writer_processes p WHERE p.session_id=s.session_id)) ORDER BY rowid")]
        _check(len(issued) == len(material) and dict(zip(issued, material, strict=True)).get(resource) == group,
               "ambiguous older Git registration")
    return {"sessions": [rows[worker][0], rows[group][0]], "creation_pid": pid, "children": children}


def _preview(db, project, raw):
    rows, opened, workers, git = _pairs(db, project)
    retained = holds(db, project, raw)
    body = runtime_state._body(raw)
    runs, selected = {}, set()
    boot = wave_retirement._boot_seconds()
    initialized = _private(project.directory, directory=True).st_birthtime
    for key, run in body["runs"].items():
        if key in retained or not (runtime_state.returned_worker(run) or runtime_state.stopped_launch(run)):
            continue
        issued = raw["runs"][key]
        _attempt(issued, run)
        rid = issued["worktree_resource"]
        op = _row(db.execute("SELECT * FROM operations WHERE resource_id=? AND action='issue' AND version=1",
                             (rid,)).fetchone())
        marker = project.directory / op["operation_id"] / "exit.json"
        stat = _private(marker)
        data = read_local_regular_file(marker, WORKTREE_PASS_BYTES, expected=stat)
        _check(_hash(data) == op["receipt"]["identity"]["exit"], "checkout receipt changed")
        pair = _pair(db, rows, opened, workers, git, decode_evidence(data), runtime_state.returned_worker(run),
                     stat, rid, boot, initialized)
        ids = {w["session_id"] for w in pair["sessions"]}
        _check(selected.isdisjoint(ids), "overlapping launch writers")
        selected.update(ids)
        runs[key] = dict(pair, resource=rid, attempt=_digest(runtime_state.launch_identity(run)))
    _check(opened.keys() <= selected, "unrelated open writer")
    wave_retirement.check_idle_state(runtime_state.project_view(raw), launch_holds=retained.keys() | runs.keys())
    return {"binding": _digest(project.binding), "journal": writer_history._snapshot(db),
            "runs": runs, "open": sorted(opened)}


def check_preview(scan):
    with scan.store._transaction(write=False) as db:
        _check(_digest(_preview(db, scan.project, scan.preview_state)) == scan.launch_preview["initial"],
               "writer plan changed during inspection")


def retain_checkout(scan, issued, run, row, packets):
    key, task = run["id"], run["task_id"]
    info = scan.launch_holds[key]
    pending = scan.launch_preview and key in scan.launch_preview["runs"]
    _check(row["producer"] == key and row["resource_id"] == info["resource"]
           and scan.issuances[key] == run["transition_id"] and key not in scan.pins,
           "conflicting interrupted checkout")
    root = scan.root
    tree = root / row["path"]
    base = row["policy"]["base"]
    oid = tree_archive.git(tree, "rev-parse", "HEAD^{tree}", deadline=scan.meter.deadline).strip().decode()
    scan.retained_worker(row, run, None, {"revision": base, "tree": oid}, launch=True)
    directory = scan.app / "runs" / key
    path = directory / "input-snapshot.json"
    if pending:
        policy = issuance._input(scan.app / "policies" / (scan.selected + ".toml"), WORKTREE_PASS_BYTES)
        _check(scan.selected == row["policy"]["policy"] and row["policy"]["policy_hash"] in (
            scan.policy_hash, _hash(policy.replace(b"[cleanup]\nguaranteed_wave_downtime = true\n", b"[cleanup]\n", 1))),
            "launch policy changed beyond downtime")
        packet = issuance._input(root / issued["packet"], WORKTREE_PASS_BYTES)
        alias = packet.partition(b"\n\n## Observed worker timing\n")[0]
        _check(alias and alias != packet, "missing original launch packet")
        info.update(checkout=tree_archive.fingerprint(root, tree, deadline=scan.meter.deadline),
                    packet=_hash(alias), snapshot=None)
        if present(path):
            relative = path.relative_to(root).as_posix()
            snapshot = load_run_snapshot(root, relative, validate_git=False)
            info["snapshot"] = {"snapshot_manifest": relative, "snapshot_tree": snapshot["tree"],
                                "captured": [entry["path"] for entry in snapshot["entries"]]}
        if runtime_state.stopped_launch(run):
            _check(info["packet"] == run["task_packet_sha256"] and all(
                run["scope_guard"].get(k) == v for k, v in (info["snapshot"] or {}).items())
                and bool(info["snapshot"]) == ("snapshot_manifest" in run["scope_guard"]))
    if info["snapshot"]:
        scan.snapshot(directory, info["snapshot"])
    packets[task] = dict(run, task_packet_sha256=info["packet"])


def _publish(db, project, raw, plan):
    for info in plan["runs"].values():
        for session in info["sessions"]:
            sid = session["session_id"]
            if sid not in plan["open"]:
                continue
            if session["kind"] == "git":
                db.executemany("INSERT INTO writer_processes VALUES(?,?,?,?)",
                               [(sid, *child) for child in info["children"]])
            _check(db.execute("UPDATE writer_sessions SET phase='unknown' WHERE session_id=? AND phase='open'",
                              (sid,)).rowcount == 1)
    receipt = _receipt(plan)
    anchor = min(info["resource"] for info in plan["runs"].values())
    db.execute("""INSERT INTO operations(operation_id,resource_id,action,version,epoch,expected_revision,
                  revision,preconditions,phase,receipt)
                  SELECT ?,resource_id,?,1,epoch,revision,revision,?,'confirmed',? FROM resources
                  WHERE resource_id=? AND kind='worktree' AND status='live'""",
               (receipt["plan_id"][:32], _ACTION, _encode(plan), _encode(receipt), anchor))
    _check(holds(db, project, raw).keys() >= plan["runs"].keys(), "missing launch retention receipt")


def reconcile(store, args, deadline):
    try:
        return _reconcile(store, args, deadline)
    except (AttributeError, IndexError, KeyError, TypeError, RecursionError, OverflowError) as exc:
        raise LifecycleError("unverified interrupted writer evidence") from exc


def _reconcile(store, args, deadline):
    project = store.project
    _check(wave_retirement.enabled(project), "ordinary macOS v2 guaranteed downtime required")
    _check(bool(args.owner_approved) == (args.apply is not None), "confirm --owner-approved on apply only")
    with runtime_state.maintenance(project, timeout=0):
        with issuance.state_lock_v2(project, indexed=True):
            snapshot = runtime_state._snapshot(store)
            with store._transaction(write=False) as db:
                plan = _preview(db, project, snapshot.state)
                if not plan["runs"]:
                    receipts = [_row(r)["receipt"]["plan_id"] for r in db.execute(
                        "SELECT * FROM operations WHERE action=?", (_ACTION,))]
                    _check(args.apply in receipts, "no interrupted launches to retain")
                    return {"plan_id": args.apply, "changed": False, "released": 0, "applied": True,
                            "maintenance_authorized": False, "owner_approved": True, "descendants_confirmed": False}
        plan["initial"] = _digest(plan)
        scan = v2_inventory._Inventory(store, current_budget(), 250000, 2 * 1024**3)
        scan.idle = True
        scan.launch_preview = plan
        scan.preview_state = snapshot.state
        scan.reconcile()
        _check(not scan.problems and not scan.eligible and not scan.candidates,
               "incomplete launch inventory: " + ", ".join(scan.report()["reasons"]))
        plan.update(state=snapshot.digest, policy=scan.policy_hash, head=writer_history._head(scan),
                    config=_hash(issuance._input(scan.app / "config.toml", 1024 * 1024)))
        receipt = _receipt(plan)
        if args.apply is not None:
            _check(receipt["plan_id"] == args.apply, "writer plan changed, inspect again")
            for info in plan["runs"].values():
                path = project.root / scan.rows[info["resource"]]["path"]
                _check(tree_archive.fingerprint(project.root, path, deadline=deadline) == info["checkout"],
                       "checkout changed during inspection")
            _check(writer_history._head(scan) == plan["head"], "HEAD changed")
            with issuance.state_lock_v2(project, indexed=True):
                _check(runtime_state._snapshot(store).digest == snapshot.digest, "state changed")
                with store._transaction(deadline=deadline) as db:
                    for path in reversed(scan.versions):
                        scan.watch(path)
                    _check(_digest(_preview(db, project, snapshot.state)) == plan["initial"], "writers changed")
                    _publish(db, project, snapshot.state, plan)
    return {**receipt, "owner_approved": args.apply is not None, "runs": sorted(plan["runs"]), "open_sessions": len(plan["open"]),
            "missing_git_observations": sorted(k for k, v in plan["runs"].items() if not v["children"]),
            "maintenance_authorized": False, "changed": args.apply is not None, "applied": args.apply is not None}


def packet_digest(scan, path, body, run):
    """A later text plan may have replaced the task alias, never the issued packet."""
    task_id = run["task_id"]
    info = scan.launch_holds[run["id"]]
    digest = info["packet"]
    if task_id in body.get("last_batch", []):
        actual = read_local_regular_file(path, WORKTREE_PASS_BYTES, expected=scan.watch(path))
        scan.payload(len(actual))
        if _hash(actual) != digest:
            order, expected = _planned(scan, body, task_id)
            # The installed template may have changed since the old plan.
            # Accept its sealed prefix with only the exact planning order replaced.
            issued = issuance._input(scan.root / run["packet"], WORKTREE_PASS_BYTES)
            original = issued.partition(b"\n\n## Observed worker timing\n")[0]
            before, separator, after = original.partition(b"\nBackend order: ")
            _check(separator and _hash(original) == digest, "unconfirmed task packet")
            planned = before + separator + ", ".join(order).encode() + b"\n" + after.partition(b"\n")[2]
            _check(actual in (planned, expected),
                   "unverified replacement task packet")
            digest = _hash(actual)
    if scan.launch_preview and run["id"] in scan.launch_preview["runs"]:
        info["alias"] = digest
    return digest


def _planned(scan, body, task_id):
    from ai_task import backlog, lifecycle, packets
    from ai_task.v2_commands import _backlog_reader

    tasks = backlog.parse_backlog(scan.root, read_lines=_backlog_reader())
    selected = [task for task in tasks if task.id == task_id and task.is_open and task.agent != "human"]
    _check(len(selected) == 1, "unverified planned task")
    task = selected[0]
    order = lifecycle.choose_backend_order(task, scan.policy, "auto", body, scan.root, no_provider_probes=True)
    return order, packets.packet_text(scan.root, task, scan.policy, order).encode()


def other_packets(scan, body, issued):
    """Only deterministic files from the same saved auto-batch can accompany a retained run."""
    from ai_task.publication import _relative

    planned = {}
    for task in body.get("last_batch", []):
        if task in issued:
            continue
        scan.debit()
        path = scan.app / "packets" / _relative(task + ".md")
        _check(path.parent == scan.app / "packets", "foreign planned task")
        _, expected = _planned(scan, body, task)
        planned[task] = _hash(expected)
        scan.evidence(path, planned[task])
    if scan.launch_preview:
        scan.launch_preview["planned_packets"] = planned
