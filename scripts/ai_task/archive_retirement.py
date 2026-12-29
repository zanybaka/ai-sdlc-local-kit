"""End internal archive retention after ordinary v2 worktree and writer retirement."""

from __future__ import annotations

import os
import re
import time

from ai_task import (
    checkout_outputs,
    external_worktrees,
    issuance,
    runtime_state,
    tree_archive,
    tree_release,
    wave_retirement,
    worker_retirement,
    writer_barrier,
    writer_history,
)
from ai_task.issuance import _check, _digest, _hash, state_lock_v2
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.maintenance_budget import maintenance_budget
from ai_task.project_mode import (
    LifecycleError,
    _private,
    linked_admins,
    ordinary_waves,
    present,
)
from ai_task.publication import _directory
from ai_task.resource_journal import Journal, _encode, _row, canonical_json
from ai_task.worktree_lock import worktree_maintenance_lock

ACTION = "retire-archives"
_LIMIT = 10
_SECONDS = 180


def _receipt(plan):
    count = "branches" if "main" in plan else "archives"
    return {"plan_id": _digest(plan), count: len(plan["runs"]), "approval": plan["approval"]}


def history(project, operations, *, recovery=False, action=ACTION):
    """One event per group, anchored to a terminal resource like finalize-writers."""
    branches = action == "retire-branches"
    kind = "branch" if branches else "archive"
    decisions, members, pending = {}, {}, None
    for op in operations:
        if op["action"] != action:
            continue
        plan = op["preconditions"]
        proof = _receipt(plan)
        key = proof["plan_id"]
        anchor = min(plan["runs"])
        _check(project.generation == 1 and ordinary_waves(project) and plan["version"] == op["version"] == 1
               and plan["project"] == project.project_id and plan["epoch"] == op["epoch"] == project.epoch
               and plan["binding"] == _digest(project.binding) and plan["approval"] in ("wave", "owner")
               and op["operation_id"] == key[:32] and op["resource_id"] == anchor
               and op["expected_revision"] == op["revision"] == plan["runs"][anchor]["revision"]
               and op["cursor"] is None and op["last_update"] is None
               and ("main" in plan) == branches and 0 < len(plan["runs"]) <= (100 if branches else _LIMIT)
               and not members.keys() & plan["runs"].keys(), f"invalid {kind} decision")
        if op["phase"] == "intent":
            _check(recovery and pending is None and op["receipt"] is None,
                   f"interrupted {kind} retirement, inspect lifecycle {action} --plan ({key})")
            pending = plan
        else:
            _check(op["phase"] == "confirmed" and canonical_json(op["receipt"]) == canonical_json(proof),
                   f"invalid {kind} receipt")
            decisions[key] = plan
        members.update(plan["runs"])
    return decisions, members, pending


def recorded(store):
    with store._transaction(write=False) as db:
        events = db.execute("SELECT * FROM operations WHERE action=?", (ACTION,))
        return history(store.project, map(_row, events))[1]


def _binding(row, op):
    archive = op["cursor"]["archive"]
    _check(row["kind"] == "worktree" and row["status"] == "released" and row["policy"].get("workflow") is True
           and op["phase"] == "confirmed" and op["resource_id"] == row["resource_id"] == archive["resource_id"]
           and op["operation_id"] == archive["operation_id"] and op["epoch"] == row["epoch"] == archive["epoch"]
           and op["cursor"]["retired_trial"] == op["cursor"]["restored"]
           and op["cursor"]["trial_proof"] and row["producer"] == archive["owner"]
           and row["ref"].startswith("refs/heads/ai-task/"), "unconfirmed ordinary preservation")
    return {"run": row["producer"], "revision": row["revision"], "ref": row["ref"], "head": archive["head"],
            "preservation": op["operation_id"], "proof": _digest([row, op]), "manifest": archive["sha256"],
            "tree": archive["tree"], "trial": op["cursor"]["trial_proof"]}


def _files(project, item):
    base = project.directory
    prefix = item["preservation"]
    return (base / (prefix + ".tree.json"), base / (prefix + ".restore.json"))


def _file_identity(path):
    info = _private(path)
    _check(tree_archive._identity(tree_archive._metadata(path, path.parent.stat().st_dev))
           == tree_archive._identity(info), "archive metadata changed")
    return info


def _remaining(project, item, archive):
    digests = (item["manifest"], _hash(canonical_json({**archive, "restore": item["trial"]})))
    for path, version, digest in zip(_files(project, item), item["files"], digests, strict=True):
        if present(path):
            info = _file_identity(path)
            _check(tree_archive._identity(info) == version
                   and _hash(read_local_regular_file(path, 4 * 1024**2, expected=info)) == digest,
                   "archive file changed after planning")
            yield path, info


def observe(scan, row, op):
    rid = row["resource_id"]
    item = scan.retired_archives[rid]
    _check(_binding(row, op).items() <= item.items(), "archive owner or preservation changed")
    recovering = scan.archive_intent and rid in scan.archive_intent["runs"]
    if recovering:
        for path, _ in _remaining(scan.project, item, op["cursor"]["archive"]):
            scan.watch(path)
            scan.known.add(path)
        # Git may have stopped between loose-ref updates. Only surviving
        # exact names and OIDs from the committed intent are admissible.
        prefix = tree_archive._prefix(op["cursor"]["archive"])
        for key in ("head", "tree"):
            if prefix + key in scan.archive_refs:
                scan.branches[prefix + key] = item[key]
    # The ordinary namespace and refs scans reject every reappearing copy.
    scan.branches[row["ref"]] = item["head"]


def check_run(item, view, run):
    accepted = worker_retirement.successor(view, run) or run
    _check(accepted["status"] == "done" and accepted["verdict"] == "approve"
           and accepted["accepted_revision"] == accepted["accepted_commit"]["sha"] == item["accepted_revision"]
           and accepted["transition_id"] == item["acceptance"] and accepted["id"] == item["accepted"]
           and run["transition_id"] == item["issuance"] and run["id"] == item["run"]
           and run["verify_checkout_receipt"]["checkout"]["revision"] == item["head"]
           and run["verify_checkout_receipt"]["checkout"]["tree"] == item["source_tree"],
           "archive acceptance changed")


def check_objects(root, items, deadline):
    queries, expected = [], []
    for item in items:
        head = item["head"]
        queries.extend([head, head + "^{tree}"])
        expected.extend([head + " commit", item["source_tree"] + " tree"])
    data = ("\n".join(queries) + "\n").encode()
    raw = tree_archive.git(root, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                           data=data, deadline=deadline)
    _check(raw.decode().splitlines() == expected, "missing or changed retained commits or trees")


def resume(project, item, row, op, view, run, deadline, *, branch_retired=False):
    _check(_binding(row, op).items() <= item.items(), "inconsistent archive receipt")
    check_run(item, view, run)
    check_objects(project.root, [item], deadline)
    raw = tree_archive.git(project.root, "for-each-ref", "--count=2",
                           "--format=%(refname) %(objectname) %(objecttype) %(symref)",
                           row["ref"], tree_archive._prefix(op["cursor"]["archive"]), deadline=deadline)
    expected = b"" if branch_retired else f"{row['ref']} {item['head']} commit \n".encode()
    _check(raw == expected and not any(present(p) for p in _files(project, item))
           and not any(present(project.directory / (item["preservation"] + suffix))
                       for suffix in (".restored", ".restoring")), "retired archive or branch changed")


def _build_info(data):
    try:
        value = decode_evidence(data)
    except (ValueError, TypeError) as exc:
        raise LifecycleError("unrecognized build information") from exc
    fields = {"fileNames", "fileInfos", "fileIdsList", "root", "resolvedRoot", "options", "referencedMap",
              "semanticDiagnosticsPerFile", "emitDiagnosticsPerFile", "affectedFilesPendingEmit",
              "emitSignatures", "latestChangedDtsFile", "outSignature", "version"}
    _check(value.keys() <= fields and isinstance(value.get("version"), str)
           and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value["version"]), "unknown TypeScript build information")
    if value.keys() == {"root", "version"}:
        # Build mode without incremental checking records only the root source paths.
        names = value["root"]
        _check(isinstance(names, list) and names and all(isinstance(n, str) and n.startswith(("./", "../"))
                                                        for n in names), "unknown TypeScript build information")
        return _hash(data)
    names, infos = value.get("fileNames"), value.get("fileInfos")
    _check(isinstance(names, list) and names and all(isinstance(n, str) and n for n in names)
           and isinstance(infos, list) and len(infos) == len(names)
           and all((isinstance(entry, str) and entry) or (isinstance(entry, dict)
                   and entry.keys() <= {"version", "signature", "affectsGlobalScope", "impliedFormat"}
                   and isinstance(entry.get("version"), str)) for entry in infos),
           "unknown TypeScript build information")
    return _hash(data)


def _contents(info, objects, listing, allowed):
    """Compare every staged path (including flags), tracked blob and executable bit."""
    files = info["files"]
    stage = bytearray()
    tracked, folders, staged = set(), {"."}, set()
    for entry in listing.split(b"\0")[:-1]:
        fields, raw = entry.split(b"\t", 1)
        mode, kind, oid = fields.decode().split()
        name = os.fsdecode(raw)
        if kind == "tree":
            folders.add(name)
            continue
        _check(kind == "blob" and mode in ("100644", "100755") and name in files
               and files[name][1] == oid and bool(files[name][0] & 0o100) == (mode == "100755"),
               "unique worktree change, retain archive")
        tracked.add(name)
        staged.add(oid)
        stage.extend(b"H " + fields.replace(b" blob ", b" ") + b" 0\t" + raw + b"\0")
    _check(_hash(stage) == info["stage"] and sorted(staged) == info["staged"]
           and info["evidence"]["admin/index"][1] == info["index"], "unique staged change, retain archive")
    _check({name for name, record in files.items() if record[1] is None} == folders,
           "unknown directory, retain archive")
    extra = files.keys() - folders - tracked
    _check(extra <= set(allowed), "unregistered file, retain archive")
    generated = {}
    for name in sorted(extra):
        data = objects[files[name][1]]
        _check(len(data) <= 4 * 1024**2 and not files[name][0] & 0o111, "unexpected build information")
        generated[name] = _build_info(data)
    return generated


def _candidate(scan, view, row, settings, automatic):
    from ai_task.resume_plan import _release_proof

    rid = row["resource_id"]
    op = scan.operations[rid, "preserve", 1]
    run = view["runs"][row["producer"]]
    accepted = worker_retirement.successor(view, run) or run
    root, deadline = scan.root, scan.meter.deadline
    cleanup = scan.policy["cleanup"]
    _check((row["policy"]["policy"], row["policy"]["policy_hash"]) == (scan.selected, scan.policy_hash)
           and not any(tree_release._reason(root, view, owner) or tree_release._keep_paths(cleanup, owner)
                       for owner in (run, accepted)), "protected worker or policy changed")
    checkpoint = worker_retirement.checkpoint_for_run(view, accepted["id"])
    review = _digest(checkpoint) if checkpoint else ("run", accepted["id"])
    if review not in scan.reviewed:
        worker_retirement._reviewed(root, view, accepted, deadline)
        tree_archive.git(root, "merge-base", "--is-ancestor", accepted["accepted_revision"], "HEAD", deadline=deadline)
        scan.reviewed.add(review)
    checkout = worker_retirement._verified(root, run)
    external_worktrees._owner(row["identity"], checkout)
    item = dict(_binding(row, op), issuance=run["transition_id"], accepted=accepted["id"], source_tree=checkout["tree"],
                acceptance=accepted["transition_id"], accepted_revision=accepted["accepted_revision"])
    check_run(item, view, run)
    check_objects(root, [item], deadline)
    archive = _release_proof(scan, row, run, view)["cursor"]["archive"]
    _check(not present(scan.project.common / "logs" / tree_archive._prefix(archive)),
           "unexpected private archive reflog")
    # The complete inventory just verified the retired restore trial and
    # its original raw-index readback against this same immutable manifest.
    info, objects = tree_archive._readback(root, archive, deadline)
    pointers = ("registration", "admin/gitdir", "admin/commondir", "admin/HEAD")
    _check(_hash(b"\0".join(objects[info["evidence"][name][1]] for name in pointers)) == row["identity"]["pointers"],
           "archived Git registration changed")
    registration = checkout_outputs.registration(scan, dict(run, worktree_resource=rid),
                                                 external="restore_plan" in op["preconditions"])
    outputs = dict(info.get("checkout_outputs", {}))
    external = outputs.pop("external_restore", None)
    _check((registration or {}) == outputs and bool(external) == ("restore_plan" in op["preconditions"]),
           "checkout output evidence changed")
    listing = tree_archive.git(root, "ls-tree", "-r", "-t", "-z", item["head"], deadline=deadline)
    allowed = checkout_outputs.cache_paths(outputs["recipe"]) if outputs and settings.get("typescript_build_info") else ()
    generated = _contents(info, objects, listing, allowed)
    if automatic or "archive_retirement" in row["policy"] or "generated_files" in run["verify_checkout_receipt"]:
        _check(generated == run["verify_checkout_receipt"].get("generated_files", {}), "cache differs from Verify")
    return dict(item, generated=generated, index=info["index"], stage=info["stage"],
                files=[tree_archive._identity(_file_identity(p)) for p in _files(scan.project, item)])


def _journal(db, scan, exclude=None):
    barrier = writer_barrier._status(db)
    _check(barrier["phase"] == "open" and not barrier["active"] and not barrier["reason"]
           and not db.execute("SELECT 1 FROM output_heads WHERE pending IS NOT NULL").fetchone(),
           "active writer or pending publication")
    covered = {rid for plan in writer_history.verified(db, scan.project).values() for rid in plan["checkout_sessions"]}
    _check(covered == {rid for rid, row in scan.rows.items() if row["kind"] == "worktree"},
           "missing writer history for released checkout")
    return writer_history._snapshot(db, exclude_intent=exclude)


def _settings(root):
    settings = issuance.read_issue_config(root).get("archive_retirement", {})
    _check(isinstance(settings, dict) and settings.keys() <= {"automatic", "typescript_build_info"}
           and all(type(value) is bool for value in settings.values()), "invalid archive retirement settings")
    return settings


def _context(scan, automatic):
    project = scan.project
    _check(not scan.problems and not scan.eligible and not scan.candidates and not scan.paused
           and not scan.pins and not linked_admins(project.common)
           and all(row["status"] == "released" or row["kind"] in ("packet", "log") for row in scan.rows.values()),
           "archive retirement requires a clean idle inventory without pins")
    cleanup = scan.policy["cleanup"]
    _check(cleanup["maintain_terminal_worktrees"] is True and cleanup["remove_worktree_on_complete"] is True
           and not any(present(project.common / name) for name in ("info/grafts", "shallow")),
           "maintenance disabled or unsupported Git history")
    with state_lock_v2(project, indexed=True):
        snapshot = runtime_state._snapshot(scan.store)
        view = runtime_state.project_view(snapshot.state)
        wave_retirement.check_idle_state(view)
        with scan.store._transaction(write=False) as db:
            scan.watch(project.database)
            pending = scan.archive_intent or scan.branch_intent
            journal = _journal(db, scan, _digest(pending)[:32] if pending else None)
    deadline = scan.meter.deadline
    tree_release._storage(project.common, deadline)
    tree_archive.reject_unsafe_git(scan.root, deadline=deadline, allow_shared=True)
    wave_retirement.check_handles(project.directory, "current.json", deadline)
    for row in scan.rows.values():
        if row["kind"] == "worktree":
            external_worktrees._absent(scan, row)
    return view, {"version": 1, "project": project.project_id, "epoch": project.epoch,
                  "binding": _digest(project.binding), "journal": journal, "state": snapshot.digest,
                  "policy": scan.policy_hash, "config": _hash(issuance._input(scan.app / "config.toml", 1024**2)),
                  "head": writer_history._head(scan), "approval": "wave" if automatic else "owner"}


def _effects(scan, plan):
    """The intent excludes new writers. Git locks every surviving branch while dropping only the two private refs."""
    project = scan.project
    deadline = scan.meter.deadline
    commands = []
    for rid, item in plan["runs"].items():
        archive = scan.operations[rid, "preserve", 1]["cursor"]["archive"]
        prefix = tree_archive._prefix(archive)
        commands.append(f"verify {item['ref']} {item['head']}")
        _check(not present(project.common / "logs" / prefix), "unexpected private archive reflog")
        for key in ("head", "tree"):
            ref = prefix + key
            if not scan.archive_intent or ref in scan.archive_refs:
                commands.append(f"delete {ref} {archive[key]}")
            else:
                commands.append(f"verify {ref} {'0' * 40}")
    tree_archive.git(scan.root, "-c", "core.fsync=reference", "update-ref", "--no-deref", "--stdin",
                     data=("\n".join(commands) + "\n").encode(), deadline=deadline)
    for rid in plan["runs"]:
        archive = scan.operations[rid, "preserve", 1]["cursor"]["archive"]
        _check(not tree_archive._refs(scan.root, archive, deadline), "private refs remain")
    with state_lock_v2(project, indexed=True), scan.store._transaction(
        coordination=True, deadline=deadline,
    ) as db:
        key = _digest(plan)[:32]
        intent = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (key,)).fetchone())
        _check(history(project, [intent], recovery=True)[2] == plan and _journal(db, scan, key) == plan["journal"],
               "archive intent or journal changed")
        scan.watch(scan.app / "config.toml")
        scan.watch(scan.app / "policies" / (scan.selected + ".toml"))
        with _directory(scan.root, project.directory) as fd:
            for rid, item in plan["runs"].items():
                archive = scan.operations[rid, "preserve", 1]["cursor"]["archive"]
                for path, info in _remaining(project, item, archive):
                    scan.meter.check()
                    _check(tree_archive._identity(os.stat(path.name, dir_fd=fd, follow_symlinks=False))
                           == tree_archive._identity(info), "substituted archive")
                    os.unlink(path.name, dir_fd=fd)
            os.fsync(fd)
        _check(db.execute("""UPDATE operations SET phase='confirmed',receipt=?
                             WHERE operation_id=? AND phase='intent'""", (_encode(_receipt(plan)), key)).rowcount == 1,
               "archive confirmation failed")


def _select(scan, view, settings, automatic, limit, run_id):
    meter = scan.meter
    blocked, deferred = {}, 0
    members = {}
    # New waves must progress even with a long prefix of retained results.
    for rid, row in reversed(scan.rows.items()):
        if (row["kind"] != "worktree" or rid in scan.finalized or rid in scan.retired_archives
                or (run_id is not None and row["producer"] != run_id)
                or (automatic and row["policy"].get("archive_retirement") != _digest(settings))):
            continue
        # One possible checkpoint review plus readback, tree comparison,
        # integration recheck, update-ref and verification of every deletion.
        run = view["runs"][row["producer"]]
        accepted = worker_retirement.successor(view, run) or run
        checkpoint = worker_retirement.checkpoint_for_run(view, accepted["id"])
        ancestry = len(checkpoint["member_run_ids"]) if checkpoint and _digest(checkpoint) not in scan.reviewed else 0
        if len(members) >= min(limit, _LIMIT) or meter.remaining("git_calls") < 16 + ancestry + len(members):
            deferred += 1
            continue
        try:
            members[rid] = _candidate(scan, view, row, settings, automatic)
        except LifecycleError as exc:
            blocked[row["producer"]] = str(exc)
    return members, blocked, deferred


def _publish(scan, plan, key, *, action=ACTION, effects=_effects):
    store, meter, project = scan.store, scan.meter, scan.project
    _check(writer_history._head(scan) == plan["head"], "integration changed")
    remaining = sum(version[3] + 1 for item in plan["runs"].values() for version in item.get("files", ()))
    pending = scan.archive_intent or scan.branch_intent
    _check(meter.remaining("git_calls") >= 1 + len(plan["runs"])
           and meter.journal_capacity(project.database, extra_bytes=remaining) >= (1 if pending else 2),
           "insufficient budget for retirement confirmation")
    with state_lock_v2(project, indexed=True):
        for path in reversed(scan.versions):
            scan.watch(path)
        if not pending:
            with store._transaction(deadline=meter.deadline) as db:
                _check(_journal(db, scan) == plan["journal"], "journal changed")
                anchor = min(plan["runs"])
                revision = plan["runs"][anchor]["revision"]
                db.execute("""INSERT INTO operations(operation_id,resource_id,action,version,epoch,
                              expected_revision,revision,preconditions) VALUES(?,?,?,1,?,?,?,?)""",
                           (key[:32], anchor, action, project.epoch, revision, revision, _encode(plan)))
    try:
        effects(scan, plan)
    except (OSError, LifecycleError, ValueError) as exc:
        raise LifecycleError(f"retirement interrupted ({exc}), inspect lifecycle {action} --plan ({key})") from exc


def _run(scan, *, apply=None, automatic=False, limit=_LIMIT, run_id=None):
    store, project = scan.store, scan.project
    _check(project.generation == 1 and wave_retirement.enabled(project), "ordinary first-generation v2 downtime required")
    scan.idle = True
    scan.archive_recovery = not automatic
    scan.reconcile()
    settings = _settings(project.root)
    scan.watch(scan.app / "config.toml")
    _check(not automatic or settings.get("automatic") is True, "automatic archive retirement disabled")
    if automatic and (scan.pins or scan.paused or scan.candidates or scan.live_workers
                      or any(row["status"] != "released" and row["kind"] not in ("packet", "log")
                             for row in scan.rows.values()) or writer_barrier.barrier_status(store)["active"]):
        return None
    if scan.archive_intent:
        automatic_approval = scan.archive_intent["approval"] == "wave"
    else:
        automatic_approval = automatic
    view, context = _context(scan, automatic_approval)
    if run_id is not None:
        _check(run_id in view["runs"] and (not scan.archive_intent or scan.archive_intent.get("run_id") == run_id),
               "unknown worker or pending group decision")
        context["run_id"] = run_id
    if apply in scan.archive_decisions and not scan.archive_intent:
        _check(scan.archive_decisions[apply].get("run_id") == run_id, "archive selection changed")
        return {"plan_id": apply, "changed": False, "retired": 0}
    blocked = {}
    deferred = 0
    if scan.archive_intent:
        plan = scan.archive_intent
        if "run_id" in plan:
            context["run_id"] = plan["run_id"]
        _check(plan == dict(context, runs=plan["runs"]), "interrupted archive plan changed")
    else:
        members, blocked, deferred = _select(scan, view, settings, automatic, limit, run_id)
        plan = dict(context, runs=members)
    key = _digest(plan)
    _check(apply is None or apply == key, "archive plan changed, inspect again")
    result = dict(plan, plan_id=key, blocked=blocked, deferred=deferred, changed=False, retired=0,
                  interrupted=bool(scan.archive_intent), read_only=apply is None and not automatic)
    if not plan["runs"] or result["read_only"]:
        return result
    _publish(scan, plan, key)
    return dict(result, changed=True, retired=len(plan["runs"]))


def command(root, args, started):
    from ai_task.v2_inventory import _Inventory

    _check(bool(args.owner_approved) == (args.apply is not None), "confirm --owner-approved on apply only")
    _check(not args.recover_journal or args.run_id is None, "journal recovery cannot select a worker")
    deadline = started + _SECONDS
    with worktree_maintenance_lock(root, create=False), maintenance_budget(deadline=deadline, max_git_calls=512) as meter:
        store = Journal(root, indexed=True, timeout=0)
        _check(store.project.generation == 1 and wave_retirement.enabled(store.project),
               "ordinary first-generation v2 downtime required")
        project_journal = store.project.database.with_suffix(".sqlite3-journal")
        rollback = present(project_journal)
        if rollback and (args.apply is not None or args.recover_journal):
            # A hot rollback journal needs a writable connection, even with a pending intent.
            with state_lock_v2(store.project, indexed=True), store._transaction(coordination=True, deadline=deadline):
                _check(not present(project_journal), "journal recovery incomplete")
        if args.recover_journal:
            return {"journal_recovered": rollback, "retired": 0}
        scan = _Inventory(store, meter, 250000, 2 * 1024**3)
        if args.action == "retire-branches":
            from ai_task import branch_retirement

            return branch_retirement.run(scan, apply=args.apply)
        return _run(scan, apply=args.apply, run_id=args.run_id)


def finish(current, lock, result, limit, max_git_calls, *, branches=False):
    """One bounded batch after writer settlement in an unrestricted idle wave."""
    from ai_task import branch_retirement
    from ai_task.v2_inventory import _Inventory

    store = current.store
    if (store.project.generation != 1 or result["status"] != "clean" or current.reasons
            or not wave_retirement.enabled(store.project) or not _settings(store.project.root).get("automatic")):
        return result
    if branches and not branch_retirement.enabled(store.project.root):
        return result
    with maintenance_budget(deadline=time.monotonic() + _SECONDS, max_git_calls=max_git_calls) as meter:
        current._stage(meter)
        scan = _Inventory(store, meter, current.entries, current.payload)
        select = branch_retirement.run if branches else _run
        decision = select(scan, automatic=True, limit=limit)
        result["checked_entries"] += scan.entries
        result["checked_bytes"] += scan.size
        if decision is None:
            return result
        if branches:
            current.branch_result = {k: decision[k] for k in ("plan_id", "retired", "deferred", "unique_commits")}
        else:
            current.archive_result = {k: decision[k] for k in ("plan_id", "retired", "blocked", "deferred")}
        if decision["changed"]:
            current.attempts += decision["retired"]
            updated = current._audit(lock)
            for key in ("checked_entries", "checked_bytes"):
                updated[key] += result[key]
            return updated
        return result
