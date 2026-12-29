"""Retire only recorded worker heads. Publish durable history roots before removing names."""

from __future__ import annotations

import re

from ai_task import archive_retirement as archives
from ai_task import issuance, tree_archive, tree_release, worktree_finalization
from ai_task.issuance import _check, _digest, state_lock_v2
from ai_task.local_storage import read_local_regular_file
from ai_task.maintenance_budget import charge_metadata
from ai_task.project_mode import present
from ai_task.resource_journal import _encode, _row
from ai_task.runs import planned_branch

ACTION = "retire-branches"
_PREFIX = "refs/ai-task/retained-commits/"
_MAIN = "refs/heads/main"
_ZERO = "0" * 40


def _item(scan, rid):
    row = scan.rows[rid]
    ref = row["ref"]
    run = row["producer"]
    _check(row["kind"] == "worktree" and row["status"] == "released" and row["policy"].get("workflow") is True
           and ref == row["identity"]["ref"] == "refs/heads/" + planned_branch(row["policy"]["task"], run)
           and ref.startswith("refs/heads/ai-task/") and not re.search(r"\s", ref),
           "unconfirmed worker branch ownership")
    if rid in scan.finalized:
        source = worktree_finalization.ACTION
        op = scan.operations[rid, source, 1]
        worktree_finalization.check_operation(scan.project, row, op)
        proof = op["preconditions"]
    else:
        source = archives.ACTION
        proof = scan.retired_archives[rid]
        _check(proof["run"] == run and proof["revision"] == row["revision"], "archive owner changed")
    _check(proof["ref"] == ref and re.fullmatch("[0-9a-f]{40}", proof["head"]), "branch receipt changed")
    return {"run": run, "ref": ref, "head": proof["head"], "revision": row["revision"],
            "source": source, "proof": _digest([row, proof])}


def validate(scan):
    seen = set()
    for rid, item in scan.retired_branches.items():
        ref = item["ref"].casefold()
        _check(ref not in seen and item["retained_ref"] in (_MAIN, _PREFIX + item["head"])
               and re.fullmatch("[0-9a-f]{64}", item["reflog"])
               and item == dict(_item(scan, rid), retained_ref=item["retained_ref"], reflog=item["reflog"]),
               "invalid branch retirement evidence")
        seen.add(ref)
    _check(sum(row["kind"] == "worktree" and row["ref"].casefold() in seen for row in scan.rows.values())
           == len(seen), "reused worker branch name")


def _reachable(project, items, deadline):
    _check(not any(present(project.common / name) for name in ("info/grafts", "shallow", "objects/info/alternates")),
           "unsupported local history")
    heads = {item["head"] for item in items if item["retained_ref"] == _MAIN}
    if heads:
        # One traversal even for many issuances sharing an integration checkpoint.
        raw = tree_archive.git(project.root, "rev-list", "--max-count=1", "--stdin",
                               data=("\n".join(sorted(heads)) + "\n^" + _MAIN + "\n").encode(), deadline=deadline)
        _check(not raw, "retired worker commit no longer reachable from main")


def _private(items):
    return {i["retained_ref"]: i["head"] for i in items if i["retained_ref"] != _MAIN}


def expected(scan, raw):
    """Replace original names only after the workflow has checked both original receipts."""
    seen = {line.split(b" ")[0].decode() for line in raw.splitlines()}
    pending = scan.branch_intent["runs"] if scan.branch_intent else {}
    scan.branch_refs = seen
    _reachable(scan.project, scan.retired_branches.values(), scan.meter.deadline)
    for rid, item in scan.retired_branches.items():
        ref, target, head = item["ref"], item["retained_ref"], item["head"]
        _check(scan.branches.pop(ref) == head, "retired branch changed")
        if rid in pending and ref in seen:
            scan.branches[ref] = head
            if target not in seen:
                continue
        if target != _MAIN:
            scan.branches[target] = head


def check_refs(scan):
    """Read-only consumers still verify every original name and every replacement."""
    if not scan.retired_branches:
        return
    project, deadline = scan.project, scan.meter.deadline
    items = scan.retired_branches.values()
    _reachable(project, items, deadline)
    expected_refs = _private(items)
    raw = tree_archive.git(project.root, "for-each-ref", "--format=%(refname) %(objectname) %(symref)",
                           "--count=" + str(len(expected_refs) + 1), _PREFIX, deadline=deadline)
    charge_metadata(len(raw))
    _check(sorted(raw.splitlines()) == sorted(f"{ref} {oid} ".encode() for ref, oid in expected_refs.items())
           and not any(present(project.common / item["ref"]) for item in items),
           "retired branch or retained commit changed")


def recorded(store, deadline):
    from ai_task.maintenance_budget import maintenance_budget
    from ai_task.v2_inventory import _Inventory

    if not store.latest_operation(ACTION):
        return {}
    with maintenance_budget(deadline=deadline, max_git_calls=512) as meter:
        scan = _Inventory(store, meter, 250000, 2 * 1024**3)
        scan.idle = True  # Active writers are reported separately by resume-plan.
        scan.journal()
        _check(not scan.problems, "incomplete retirement evidence")
        check_refs(scan)
        return scan.retired_branches


def enabled(root):
    settings = issuance.read_issue_config(root).get("branch_retirement", {})
    _check(isinstance(settings, dict) and settings.keys() <= {"automatic"}
           and type(settings.get("automatic", False)) is bool, "invalid branch retirement settings")
    return settings.get("automatic") is True and archives._settings(root).get("automatic") is True


def _select(scan, automatic, limit):
    settings = archives._settings(scan.root)
    selected, deferred = {}, 0
    for rid in reversed(scan.rows):
        if (rid not in scan.finalized and rid not in scan.retired_archives) or rid in scan.retired_branches:
            continue
        row = scan.rows[rid]
        policy = row["policy"]
        if automatic and (policy.get("branch_retirement") != _digest({"automatic": True})
                          or policy.get("archive_retirement") != _digest(settings)):
            continue
        if len(selected) >= min(limit, 100):
            deferred += 1
            continue
        item = _item(scan, rid)
        selected[rid] = item
    return selected, deferred


def _protect(scan, view, members, main):
    """Deleting a branch removes its reflog, which can be the last root after a reset."""
    config = tree_archive.git(scan.root, "config", "--list", "--name-only", "-z", deadline=scan.meter.deadline)
    charge_metadata(len(config))
    keys = config.lower().split(b"\0")
    aliases = tree_archive.git(scan.root, "for-each-ref", "--format=%(symref)",
                               f"--count={scan.max_entries + 1}", deadline=scan.meter.deadline)
    charge_metadata(len(aliases))
    targets = {target.lower() for target in aliases.splitlines() if target}
    _check(aliases.count(b"\n") <= scan.max_entries
           and not any(item["ref"].encode().lower() in targets for item in members.values()),
           "worker branch has a symbolic alias or too many refs")
    history = set()
    for rid, item in members.items():
        run = view["runs"][item["run"]]
        branch = item["ref"].removeprefix("refs/heads/")
        _check(run["worktree_branch"] == branch and not tree_release._reason(scan.root, view, run)
               and not tree_release._keep_paths(scan.policy["cleanup"], run)
               and not any(key.startswith(b"branch." + branch.lower().encode() + b".") for key in keys),
               "protected or configured worker branch")
        path = scan.project.common / "logs" / item["ref"]
        if scan.branch_intent and item["ref"] not in scan.branch_refs:
            _check(not present(path), "unexpected reflog after branch deletion")
            continue
        tree_archive._metadata(path, scan.project.common.stat().st_dev)
        data = read_local_regular_file(path, 1024**2, expected=scan.watch(path))
        issue = scan.operations[rid, "issue", 1]
        origin = b"ai-task:issue:" + issue["operation_id"].encode()
        _check(data.endswith(b"\n") and data.split(b"\n", 1)[0].partition(b"\t")[2] == origin,
               "worker branch lacks its original issuance reflog")
        previous = _ZERO
        for line in data.splitlines():
            old, new, actor = line.split(b" ", 2)
            _check(old.decode() == previous and re.fullmatch(rb"[a-f0-9]{40}", new)
                   and re.fullmatch(rb"[^\x00\t]+ <[^<>\x00]*> [0-9]+ [+-][0-9]{4}(?:\t[^\x00]*)?", actor),
                   "unrecognized branch reflog")
            previous = new.decode()
            history.add(previous)
        _check(previous == item["head"], "branch reflog differs from verified head")
        item["reflog"] = issuance._hash(data)
    roots = {main, *(item["head"] for item in members.values())}
    if history - roots:
        records = [*sorted(history - roots), *("^" + oid for oid in sorted(roots)), ""]
        extra = tree_archive.git(scan.root, "rev-list", "--max-count=1", "--stdin",
                                 data="\n".join(records).encode(), deadline=scan.meter.deadline)
        _check(not extra, "branch reflog retains a unique commit")


def _classify(scan, main, members):
    heads = {item["head"] for item in members.values()}
    if not heads:
        return 0
    raw = tree_archive.git(scan.root, "rev-list", "--max-count=10001", *sorted(heads), "^" + main,
                           deadline=scan.meter.deadline)
    charge_metadata(len(raw))
    commits = set(raw.decode().splitlines())
    _check(len(commits) <= 10000, "worker history exceeds inspection bound")
    for item in members.values():
        head = item["head"]
        item["retained_ref"] = _PREFIX + head if head in commits else _MAIN
    return len(commits)


def _update(scan, commands):
    tree_archive.git(scan.root, "-c", "core.fsync=reference", "update-ref", "--no-deref", "--stdin",
                     data=("\n".join(commands) + "\n").encode(), deadline=scan.meter.deadline)


def _effects(scan, plan):
    project, deadline = scan.project, scan.meter.deadline
    items = plan["runs"].values()
    roots = _private(items)
    present_refs = getattr(scan, "branch_refs", set(scan.branches))
    main = f"verify {_MAIN} {plan['main']}"
    missing = roots.keys() - present_refs
    # Git can stop between loose-ref renames. No delete is attempted until
    # a separate durable transaction has published every required root.
    if missing:
        _update(scan, [main, *(f"verify {i['ref']} {i['head']}" for i in items if i["ref"] in present_refs),
                       *(f"create {ref} {roots[ref]}" for ref in sorted(missing))])
    commands = [main, *(f"verify {ref} {head}" for ref, head in roots.items())]
    for item in items:
        ref = item["ref"]
        commands.append(f"delete {ref} {item['head']}" if ref in present_refs else f"verify {ref} {_ZERO}")
    _update(scan, commands)
    scan.retired_branches.update(plan["runs"])
    check_refs(scan)
    _check(not tree_archive.git(scan.root, "for-each-ref", "--count=1", *(item["ref"] for item in items),
                                deadline=deadline), "worker branch remains")
    with state_lock_v2(project, indexed=True), scan.store._transaction(coordination=True, deadline=deadline) as db:
        key = _digest(plan)[:32]
        intent = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (key,)).fetchone())
        _check(archives.history(project, [intent], recovery=True, action=ACTION)[2] == plan
               and archives._journal(db, scan, key) == plan["journal"], "branch intent or journal changed")
        scan.watch(scan.app / "config.toml")
        scan.watch(scan.app / "policies" / (scan.selected + ".toml"))
        _check(db.execute("""UPDATE operations SET phase='confirmed',receipt=?
                             WHERE operation_id=? AND phase='intent'""",
                          (_encode(archives._receipt(plan)), key)).rowcount == 1, "branch confirmation failed")


def run(scan, *, apply=None, automatic=False, limit=100):
    scan.idle = True
    scan.branch_recovery = not automatic
    scan.reconcile()
    _check(not automatic or enabled(scan.root), "automatic branch retirement disabled")
    pending = scan.branch_intent
    view, context = archives._context(scan, pending["approval"] == "wave" if pending else automatic)
    main = worktree_finalization._main(scan)
    _check(tree_archive.git(scan.root, "symbolic-ref", "HEAD", deadline=scan.meter.deadline)
           == b"refs/heads/main\n" and main == context["head"]["commit"], "check out local main")
    if apply in scan.branch_decisions and not pending:
        return {"plan_id": apply, "changed": False, "retired": 0}
    if pending:
        members, deferred = {rid: dict(item) for rid, item in pending["runs"].items()}, 0
    else:
        members, deferred = _select(scan, automatic, limit)
    _protect(scan, view, members, main)
    count = _classify(scan, main, members)
    plan = dict(context, main=main, runs=members, unique_commits=count)
    key = _digest(plan)
    _check(not pending or pending == plan, "interrupted branch plan changed")
    _check(apply is None or apply == key, "branch plan changed, inspect again")
    result = dict(plan, plan_id=key, deferred=deferred, changed=False, retired=0,
                  interrupted=bool(pending), read_only=apply is None and not automatic)
    if not members or result["read_only"]:
        return result
    archives._publish(scan, plan, key, action=ACTION, effects=_effects)
    return dict(result, changed=True, retired=len(members))
