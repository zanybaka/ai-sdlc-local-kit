"""Read-only admission checks for ordinary v2 workers between waves."""

from __future__ import annotations

import datetime as dt
import re
import sqlite3
import subprocess
import time

from ai_task import (
    issuance,
    run_acceptance,
    runtime_state,
    state_index,
    tree_release,
    verify,
    worktree_lock,
)
from ai_task.artifacts import _validate_owner_files
from ai_task.delivery_timing import checkpoint_for_run
from ai_task.generation_pages import version
from ai_task.issuance import _check, _hash
from ai_task.local_storage import linked_worktree_registration
from ai_task.maintenance_budget import BudgetExceeded, charge_git, maintenance_budget
from ai_task.project_mode import (
    LifecycleError,
    _private,
    linked_admins,
    ordinary_waves,
    present,
    working_v2,
)
from ai_task.resource_journal import Journal, _require_open, canonical_json
from ai_task.retention import accepted_run
from ai_task.runs import bounded_worktree_operations
from ai_task.scheduling import unfinished_worker_check_count
from ai_task.tree_archive import git


def successor(view, run):
    """Use issuance order, never lexical IDs or an earlier acceptance of this task."""
    if run["status"] != "superseded" or run.get("verdict") != "rework" or "failed_retention" in run:
        return None
    later = sorted((r for r in view["runs"].values() if r["task_id"] == run["task_id"]
                    and r["revision"] > run["revision"]), key=lambda r: r["revision"])
    for item in later:
        if item["status"] == "done" and item.get("verdict") == "approve":
            return item
        if item["status"] != "superseded" or item.get("verdict") != "rework":
            break
    return None


def _review_time(value):
    stamp = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    _check(stamp.utcoffset() is not None, "missing review timezone")
    return stamp


def rework_proof(run, accepted):
    stamp = run_acceptance._stamp
    revision = run["verify_checkout_receipt"]["checkout"]["revision"]
    _check(run["status"] == "superseded" and run["verdict"] == "rework"
           and not any(run.get(k) for k in ("accepted_commit", "accepted_revision", "approved_revision", "completed_at"))
           and stamp(run["worker_receipt_at"]) <= stamp(run["verdict_at"]) <= stamp(run["superseded_at"])
           and any(s["status"] == "finished" and s["revision"] == revision
                   and stamp(run["worker_receipt_at"]) <= _review_time(s["started_at"])
                   <= _review_time(s["finished_at"]) <= stamp(run["verdict_at"])
                   for s in run["review_sessions"].values()), "unconfirmed rework review")
    if accepted is None:
        return None
    _check(run["task_id"] == accepted["task_id"] and run["revision"] < accepted["revision"]
           and run.get("superseded_by", accepted["id"]) == accepted["id"]
           and accepted["status"] == "done" and accepted["verdict"] == "approve"
           and accepted["accepted_revision"] == accepted["accepted_commit"]["sha"]
           and stamp(run["superseded_at"]) <= stamp(accepted["completed_at"]),
           "missing accepted successor")
    return {"revision": revision, "successor": accepted["id"], "issuance": accepted["transition_id"],
            "accepted_revision": accepted["accepted_revision"]}


def _issued(store, candidate):
    project = store.project
    with issuance.state_lock_v2(project, indexed=True, read_only=True):
        snapshot = runtime_state._snapshot(store)
        view = runtime_state.project_view(snapshot.state)
        key = candidate["run_id"]
        run = view["runs"][key]
        _check(not unfinished_worker_check_count(run), "unfinished worker check, retain worktree")
        accepted = run
        extra = {}
        if run["status"] == "superseded":
            accepted = successor(view, run)
            _check(accepted and ordinary_waves(project), "missing accepted successor")
            extra["rework"] = rework_proof(run, accepted)
            later = issuance.validate_run_transition(store, snapshot.state, store.operation(accepted["transition_id"]))
            _check(later.get("workflow") is True and later["id"] == accepted["id"]
                   and not any(accepted.get(k) for k in ("pinned", "protected", "keep_worktree")),
                   "protected or unconfirmed successor")
        op = store.operation(run["transition_id"])
        issued = issuance.validate_run_transition(store, snapshot.state, op)
        rid = issued["worktree_resource"]
        _check(issued.get("workflow") is True and issued["id"] == key and rid
               and issued["worktree_path"] == f".ai-task/worktrees/{key}" and candidate == {
                   "run_id": key, "path": issued["worktree_path"], "resource_id": rid,
                   "issuance": issued["transition_id"], "accepted_revision": accepted["accepted_revision"], **extra,
               }, "candidate differs from worker issuance or acceptance")
        _check(not any(run.get(k) for k in ("pinned", "protected", "pending_acceptance", "keep_worktree")),
               "worker is protected")
        row = store.resource(rid)
        with store._transaction(write=False) as db:
            from ai_task.retained_history import record

            _require_open(db)
            history = record(db, project)
            _check(not history or rid not in history["checkout_sessions"], "historical worktree retained")
            state_index.verify(db, project)
            state_index.check_record(db, project, op, None)
            plan = db.execute("SELECT * FROM plans WHERE run=? AND attempt='1'", (key,)).fetchone()
            _check(plan and plan["dry_run"] == 0 and dict(plan, dry_run=False) == row["policy"]["plan"],
                   "plan differs from worker issuance")
            _check(not db.execute("SELECT 1 FROM run_pins WHERE run IN (?,?) OR issuance IN (?,?)",
                                  (key, accepted["id"], issued["transition_id"], accepted["transition_id"])).fetchone(),
                   "worker pinned")
            _check(not db.execute("SELECT 1 FROM close_blocked WHERE resource_id=?", (rid,)).fetchone(),
                   "worktree release blocked")
        _validate_owner_files(store, issued)
        run_acceptance._host_tree(store, issued)
        return view, row, snapshot.digest


def _verified(root, run):
    # Recheck the accepted commit. Later edits to files and index need preservation.
    receipt = run[verify.VERIFY_CHECKOUT_RECEIPT]
    checkout = receipt["checkout"]
    digest = _hash(verify._configured_verify_report(root, run["id"], run))
    _check(run["verify_status"] == "passed" and not run.get("retired_at")
           and receipt["schema_version"] == 1 and receipt["run_id"] == run["id"]
           and receipt["task_id"] == run["task_id"] and receipt["profile"] == run["verify_profile"]
           and canonical_json(receipt["attempt"]) == canonical_json(verify.configured_verify_attempt(run))
           and receipt["report_sha256"] == digest
           and (not receipt["require_proof"] or run["verify_proof_sha256"] == digest)
           and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", checkout["revision"]),
           "missing Verify for accepted attempt")
    return checkout


def _reviewed(root, view, run, deadline):
    key, revision = run["id"], run["accepted_revision"]
    checkpoint = checkpoint_for_run(view, key)
    if checkpoint:
        members = checkpoint["member_run_ids"]
        review = checkpoint["branches"]["independent_review"]
        _check(checkpoint["verdict_ready"] and checkpoint["verdict"] == "approve"
               and set(checkpoint["member_task_ids"]) == {view["runs"][k]["task_id"] for k in members}
               and checkpoint["revision"] == revision and review["run_id"] in members,
               "unconfirmed wave checkpoint")
        sessions = [view["runs"][review["run_id"]]["review_sessions"][review["session_id"]]]
    else:
        members = [key]
        _check(run["approved_revision"] == revision, "approved revision changed")
        sessions = run["review_sessions"].values()
    _check(any(s["status"] == "finished" and s["revision"] == revision for s in sessions),
           "missing independent review of accepted revision")
    for member in members:
        attempt = view["runs"][member]
        _check(accepted_run(attempt) and attempt["accepted_revision"] == attempt["accepted_commit"]["sha"] == revision
               and type(attempt["exit_code"]) is int and attempt["exit_code"] == 0,
               "worker acceptance incomplete")
        run_acceptance._stamp(attempt["completed_at"])
        checkout = _verified(root, attempt)
        if checkpoint:
            git(root, "merge-base", "--is-ancestor", checkout["revision"], revision, deadline=deadline)
        else:
            _check(checkout["revision"] == revision, "Verify revision changed")
    return run[verify.VERIFY_CHECKOUT_RECEIPT]["checkout"]


def _integration(root, row, run, checkout, deadline):
    common = root / ".git"
    tree = root / row["path"]
    admin, _ = linked_worktree_registration(root, tree)
    tree_release._locks(common, admin, row["ref"], None)
    _check(not present(common / "info/grafts") and not present(common / "shallow"), "unsupported Git ancestry")
    commit = checkout["revision"]
    identity = [n for info in (tree.stat(), admin.stat()) for n in (info.st_dev, info.st_ino)]
    _check(checkout["identity"] == identity and git(tree, "rev-parse", "HEAD", "HEAD^{tree}", deadline=deadline)
           == f"{commit}\n{checkout['tree']}\n".encode(), "verified worker checkout changed")
    # Reserve one symbolic-ref per checkout plus the worktree list.
    for _ in range(2 + len(linked_admins(common))):
        charge_git()
    issuance._check_registrations(root, row["ref"], issued=(tree, admin, commit))
    git(root, "merge-base", "--is-ancestor", run["accepted_revision"], "HEAD", deadline=deadline)


def check_candidate(store: Journal, candidate: dict, *, deadline: float) -> dict:
    """Recheck a worker under maintenance. This grants no authority to remove it.

    Writer exit (including unknown sessions), exclusion and preservation require
    independent proof before any effect. This observation only checks acceptance.
    """
    try:
        project = store.project
        owner = worktree_lock._current.get()
        _check(owner and working_v2(project) and project.worktrees and project.common == project.root / ".git",
               "ordinary worker and maintenance lock required")
        with (
            worktree_lock.worktree_maintenance_lock(project.root, held=owner.lease, read_only=True),
            maintenance_budget(deadline=deadline) as meter,
            bounded_worktree_operations(meter.deadline - time.monotonic(), 4096),
        ):
            meter.check()
            journal = version(_private(project.database))
            view, row, digest = _issued(store, candidate)
            run = view["runs"][candidate["run_id"]]
            accepted = successor(view, run) or run
            checkout = _reviewed(project.root, view, accepted, meter.deadline)
            if accepted is not run:
                _check(run.get("in_session") is True and type(run["exit_code"]) is int and run["exit_code"] == 0,
                       "incomplete rework attempt")
                checkout = _verified(project.root, run)
            _integration(project.root, row, accepted, checkout, meter.deadline)
            with issuance.state_lock_v2(project, indexed=True, read_only=True):
                selected = issuance.read_issue_config(project.root).get("default_policy", "default")
                policy, (_, current) = issuance.read_issue_policy(project.root, selected, detect_stacks=False)
                _check(selected == row["policy"]["policy"] and current == row["policy"]["policy_hash"]
                       and policy["cleanup"]["maintain_terminal_worktrees"] is True
                       and policy["cleanup"]["remove_worktree_on_complete"] is True, "worker cleanup policy changed")
                reason = tree_release._reason(project.root, view, run)
                if reason:
                    raise LifecycleError(reason)
                keep = tree_release._keep_paths(policy["cleanup"], run)
                tree_release._require_results(project.root / row["path"], keep)
                with store._transaction(write=False) as db:
                    _check(state_index.verify(db, project) == digest, "worker state changed")
                _check(version(_private(project.database)) == journal, "worker journal changed during inspection")
            meter.check()
            return run
    except BudgetExceeded as exc:
        raise LifecycleError(str(exc)) from exc
    except (AttributeError, LookupError, OSError, RecursionError, TypeError, ValueError, sqlite3.Error,
            subprocess.SubprocessError, SystemExit) as exc:
        raise LifecycleError("unverified worker candidate, retain worktree") from exc
