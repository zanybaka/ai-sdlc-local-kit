"""One journal transaction ends a verified external hold. No archive or Git writes."""

from __future__ import annotations

import re
from pathlib import Path

from ai_task import external_worktrees as external
from ai_task import runtime_state, tree_archive, wave_retirement, writer_barrier
from ai_task.issuance import _check, _digest
from ai_task.project_mode import present
from ai_task.resource_journal import canonical_json

ACTION = "finalize-worktrees"


def recover(store, deadline):
    # A read-only connection cannot roll back a hot SQLite journal after a crash.
    if present(Path(str(store.project.database) + "-journal")):
        with store._transaction(deadline=deadline):
            pass


def check_writers(scan):
    """Prove historical owner exit only for the already absent external group."""
    deadline = scan.meter.deadline
    _check(scan.external and not scan.finalized, "expected external worktrees awaiting finalization")
    for rid in scan.external:
        external._absent(scan, scan.rows[rid])
    for writer, children in writer_barrier._external_groups(scan.store, deadline, None):
        # A reused Git child PID must lead a new singleton group. This proves
        # exit of the historical writer only for already absent external trees.
        wave_retirement._finished(writer, children, project=scan.project, inventory_deadline=deadline,
                                  require_leader=True)


def _main(scan):
    # Keep the original main contract. Fall back only on an unambiguous master checkout.
    main = "refs/heads/main"
    if not tree_archive.git(scan.root, "for-each-ref", "--count=1", "--format=%(refname)", main,
                            deadline=scan.meter.deadline):
        _check(tree_archive.git(scan.root, "symbolic-ref", "HEAD", deadline=scan.meter.deadline)
               == b"refs/heads/master\n", "expected a local main branch or checked-out master")
        main = "refs/heads/master"
    _check(not present(scan.project.common / (main + ".lock")), "main is locked")
    raw = tree_archive.git(scan.root, "for-each-ref", "--count=2",
                           "--format=%(objectname) %(objecttype) %(refname) %(symref)", main,
                           deadline=scan.meter.deadline)
    _check(re.fullmatch(rb"[0-9a-f]{40} commit " + main.encode() + rb" \n", raw), "expected a local main branch")
    return raw[:40].decode()


def integration(scan, main, head):
    """git cherry omits merges. Require coverage of every non-ancestor commit."""
    def git(*args):
        return tree_archive.git(scan.root, *args, deadline=scan.meter.deadline).splitlines()

    unique = git("rev-list", "--max-count=10001", head, "^" + main)
    if not unique:
        return "ancestor"
    if len(unique) <= 10000 and sorted(git("cherry", main, head)) == sorted(b"- " + oid for oid in unique):
        return "equivalent"
    return "exception"


def _check_objects(scan):
    queries = []
    expected = []
    for item in scan.external.values():
        head = item["head"]
        queries.extend([head, head + "^{tree}"])
        expected.extend([head + " commit", item["tree"] + " tree"])
    data = ("\n".join(queries) + "\n").encode()
    raw = tree_archive.git(scan.root, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                           data=data, deadline=scan.meter.deadline)
    _check(raw.decode().splitlines() == expected, "missing or changed retained commits or trees")


def _plan(switch, main, state, classifications, attempts):
    runs = switch["runs"]
    _check(re.fullmatch("[a-f0-9]{40}", main) and re.fullmatch("[a-f0-9]{64}", state)
           and classifications.keys() == runs.keys()
           and set(classifications.values()) <= {"ancestor", "equivalent", "exception"},
           "invalid finalization evidence")
    return {
        "version": 1, "project": switch["project"], "epoch": switch["epoch"], "state": state,
        "original_plan_id": switch["original"], "retirement_plan_id": _digest(switch),
        "backup": switch["reserve"]["backup"], "checksums": switch["reserve"]["checksums"], "main": main,
        "runs": {key: {"task": attempts[key]["task_id"], "status": attempts[key]["status"],
                       "failed_retention": "failed_retention" in attempts[key],
                       "ref": item["ref"], "head": item["head"], "resource": item["resource"],
                       "issuance": item["issuance"], "integration": classifications[key], "pin": item["pin"]}
                 for key, item in runs.items()},
        "end_pins": sorted(key for key, item in runs.items() if item["pin"] is not None),
        "accept_equivalent": sorted(key for key, value in classifications.items() if value == "equivalent"),
        "accept_exceptions": sorted(key for key, value in classifications.items() if value == "exception"),
        "requires_owner_approval": True, "requires_independent_preservation": True,
    }


def _confirm(args, plan):
    apply = args.apply is not None
    _check(not apply or args.apply == _digest(plan), "worktree plan changed, inspect again")
    _check(bool(args.owner_approved) == bool(args.data_preserved) == apply,
           "confirm --owner-approved and --data-preserved on apply only")
    for field in ("end_pins", "accept_equivalent", "accept_exceptions"):
        values = getattr(args, field)
        _check((sorted(values.split(",")) if values is not None else []) == (plan[field] if apply else []),
               f"expected exact --{field.replace('_', '-')} run list on apply only")


def _terms(plan, key):
    return {"plan_id": _digest(plan), "main": plan["main"], "state": plan["state"],
            "retirement_plan_id": plan["retirement_plan_id"], **plan["runs"][key]}


def _receipt(op, key):
    return {"operation_id": op["operation_id"], "resource_id": op["resource_id"], "owner": key,
            "epoch": op["epoch"], "kind": "worktree", "released": True, "owner_approved": True,
            "data_preserved": True, "terms": _digest(op["preconditions"])}


def check_operation(project, row, op):
    """Also used by the state index, which checks individual issuances."""
    start = op["expected_revision"]
    _check(row["kind"] == "worktree" and row["status"] == "released" and op["phase"] == "confirmed"
           and op["preconditions"]["resource"] == row["resource_id"], "invalid finalized resource")
    receipt = _receipt(op, row["producer"])
    update = {"epoch": project.epoch, "revision": start + 1, "phase": "confirmed", "status": None,
              "cursor": None, "receipt": receipt, "identity": None, "protection": None}
    _check(op["resource_id"] == row["resource_id"] and op["action"] == ACTION and op["version"] == 1
           and op["epoch"] == row["epoch"] == project.epoch and op["revision"] == row["revision"] == start + 2
           and op["cursor"] is None and canonical_json([op["receipt"], op["last_update"]])
           == canonical_json([receipt, update]), "changed finalization operation")


def _publish(scan, plan):
    store = scan.store
    with store._transaction(deadline=scan.meter.deadline) as db:
        scan.watch(scan.project.database)
        for key, item in plan["runs"].items():
            rid = item["resource"]
            row = scan.rows[rid]
            epoch = row["epoch"]
            op = store._begin(db, rid, ACTION, 1, epoch=epoch, revision=row["revision"],
                              preconditions=_terms(plan, key))
            op = store._advance(db, op["operation_id"], epoch=epoch, revision=op["revision"],
                                phase="confirmed", receipt=_receipt(op, key))
            _check(db.execute("""UPDATE resources SET status='released', ready=0
                                 WHERE resource_id=? AND status='live' AND kind='worktree' AND revision=?""",
                              (rid, op["revision"])).rowcount == 1, "external worktree changed")
            check_operation(scan.project, dict(row, status="released", revision=op["revision"]), op)
            if item["pin"] is not None:
                _check(db.execute("DELETE FROM run_pins WHERE run=? AND issuance=?",
                                  (key, item["issuance"])).rowcount == 1, "run pin changed")


def observe(scan, current):
    """Rebuild both former decisions from the issuance and historical pin, without either directory."""
    path = scan.project.common / external._RETIREMENT
    scan.watch(path)
    saved = external._load(path)
    switch = saved["plan"]
    runs = switch["runs"]
    _check(0 < len(runs) <= 50 and {r["resource"] for r in runs.values()} == scan.finalized,
           "incomplete external finalization")
    records = {key: {"head": r["head"], "ref": r["ref"]} for key, r in runs.items()}
    rebuilt = external._bind_records(scan, current, records, switch["reserve"])
    rebuilt = external._replacement(scan, rebuilt, published=True)
    _check(canonical_json(saved) == canonical_json(external._decision(rebuilt)), "compact receipt changed")
    terms = {}
    for key, item in runs.items():
        rid = item["resource"]
        op = scan.operations[rid, ACTION, 1]
        check_operation(scan.project, scan.rows[rid], op)
        terms[key] = op["preconditions"]
    first = next(iter(terms.values()))
    plan = _plan(rebuilt, first["main"], first["state"], {k: v["integration"] for k, v in terms.items()},
                 runtime_state._body(current)["runs"])
    for key, actual in terms.items():
        _check(canonical_json(actual) == canonical_json(_terms(plan, key)), "finalization plan changed")
    _check(not any(present(scan.project.common / name) for name in ("info/grafts", "shallow")),
           "unsupported local history")
    _check_objects(scan)
    tree_archive.git(scan.root, "merge-base", "--is-ancestor", plan["main"], _main(scan), deadline=scan.meter.deadline)
    return plan


def prepare(scan, snapshot, args):
    """Use the archive only until the entire journal transaction commits."""
    view = runtime_state.project_view(snapshot.state)
    wave_retirement.check_idle_state(view)
    if scan.finalized:
        plan = observe(scan, snapshot.state)
        external._validate_bound(scan, snapshot)
    else:
        path = scan.project.common / external._RETIREMENT
        scan.watch(path)
        saved = external._load(path)
        base = Path(saved["plan"]["reserve"]["backup"])
        bound = external._validate(scan, snapshot, base, final=True)
        switch = external._replacement(scan, bound, published=True)
        _check(canonical_json(saved) == canonical_json(external._decision(switch)), "compact receipt changed")
        _check_objects(scan)
        main = _main(scan)
        by_head = {r["head"] for r in switch["runs"].values()}
        classes = {head: integration(scan, main, head) for head in by_head}
        plan = _plan(switch, main, snapshot.digest, {k: classes[r["head"]] for k, r in switch["runs"].items()},
                     view["runs"])
    _confirm(args, plan)
    if not scan.finalized:
        external._verify_archive(scan, switch)
        check_writers(scan)
    external._refs(scan)
    if not scan.finalized:
        _check(_main(scan) == plan["main"], "main changed during verification")
    return plan


def resume_heads(store, raw, deadline):
    from ai_task.maintenance_budget import maintenance_budget
    from ai_task.v2_inventory import _Inventory

    if not store.latest_operation(ACTION):
        return {}
    with maintenance_budget(deadline=deadline, max_git_calls=512) as meter:
        scan = _Inventory(store, meter, 250000, 2 * 1024**3)
        scan.idle = True
        scan.journal()
        observe(scan, raw)
        for rid in scan.finalized:
            row = scan.rows[rid]
            scan.issue(row, scan.operations[rid, "issue", 1], scan.root / row["path"])
        _check(not scan.problems, "unconfirmed finalization evidence")
        return {scan.rows[rid]["producer"]: item["head"] for rid, item in scan.external.items()}
