
from __future__ import annotations

import hashlib
import re
import subprocess
import time
from datetime import datetime

from ai_task import history_reconciliation as review
from ai_task import (
    inplace_access,
    inplace_history,
    issuance,
    migration,
    runtime_state,
    writer_barrier,
)
from ai_task.backlog import TASK_ID_TOKEN_RE, task_metadata
from ai_task.history_reconciliation import _check, digest
from ai_task.project_mode import LifecycleError, present
from ai_task.publication import _directory, _rename_exclusive
from ai_task.runs import planned_branch


def path(project):
    return project.common / "ai-task-history-dependency.json"


def _saved(project):
    if not present(path(project)):
        return None
    record = review._load(path(project))
    _check(
        record["id"] == digest(record["plan"])
        and record["plan"]["binding"] == digest(project.binding),
        "unconfirmed dependency decision",
    )
    return record


def _attempts(source, task, evidence):
    runs = [r for r in source["runs"].values() if r["task_id"] == task]
    _check(
        len(runs) == 2
        and task not in source.get("leases", {})
        and all(
            r["id"] not in source.get("review_queue", [])
            and not r.get("pending_acceptance")
            and not r.get("review_sessions")
            for r in runs
        ),
        "expected two attempts without other holds",
    )
    old, approved = sorted(runs, key=lambda r: datetime.fromisoformat(r["created_at"]))
    _check(
        old["status"] == "needs_recovery"
        and not old.get("verdict")
        and not old.get("verify_report")
        and not old.get("verify_status")
        and not old.get("accepted_commit")
        and not old.get("completed_at")
        and approved["id"] in evidence["commits"]
        and approved["status"] == "done"
        and approved.get("verdict") == "approve"
        and approved.get("verify_status") == "passed"
        and datetime.fromisoformat(old["created_at"])
        <= datetime.fromisoformat(old["finished_at"])
        < datetime.fromisoformat(approved["created_at"])
        <= datetime.fromisoformat(approved["completed_at"]),
        "expected a later reviewed approval after interrupted work",
    )
    return old, approved


def _artifacts(root, task, old, approved, revision):
    from ai_task.resume_plan import _git

    changes = old.get("uncommitted_changes")
    if changes:
        match = re.fullmatch(r"Untracked:\n((?:[a-zA-Z0-9_-]+/)*node_modules)", changes)
        _check(
            match and _git(root, "check-ignore", "--no-index", "--", match[1] + "/"),
            "interrupted work contains unreviewed changes",
        )
    registrations = _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0")
    for run in (old, approved):
        rid = run["id"]
        branch = planned_branch(task, rid)
        tree = root / ".ai-task/worktrees" / rid
        _check(
            run.get("worktree_branch") in (None, branch)
            and not present(tree)
            and b"worktree " + bytes(tree) not in registrations
            and not _git(
                root, "for-each-ref", "--format=%(refname)", "refs/heads/" + branch
            ),
            "retained worktree or branch",
        )
    folder = root / ".ai-task/runs" / old["id"]
    _check(folder.resolve(strict=True) == folder, "aliased interruption evidence")
    _check(
        {p.name for p in folder.iterdir()} == {"packet.md", "stdout.log", "stderr.log"}
        and not issuance._input(folder / "stdout.log", review._LIMIT)
        and not issuance._input(folder / "stderr.log", review._LIMIT),
        "inspect interrupted output first",
    )
    packet = issuance._input(folder / "packet.md", review._LIMIT)
    _check(
        packet
        and packet
        == issuance._input(
            root / ".ai-task/runs" / approved["id"] / "packet.md", review._LIMIT
        ),
        "different task packets",
    )
    name = f"tasks/{task}-report.md"
    data = issuance._input(root / name, review._LIMIT)
    oid = _git(root, "hash-object", "--stdin", data=data)
    _check(
        data
        and oid
        == _git(root, "rev-parse", "--verify", revision + ":" + name)
        == _git(root, "rev-parse", "--verify", "HEAD:" + name),
        "different delivery report",
    )
    return {
        "packet": hashlib.sha256(packet).hexdigest(),
        "report": hashlib.sha256(data).hexdigest(),
    }


def _scope(project, summary, task, cards, deadline):
    from ai_task.resume_plan import _closed, _git

    _check(
        TASK_ID_TOKEN_RE.fullmatch(task)
        and task in summary["blocked_tasks"]
        and not summary["dispatch_blockers"]
        and set(summary["holds"]) <= {"needs_recovery", "pending_review_queue"},
        "unsupported historical hold",
    )
    root = project.root
    raw = inplace_history._raw(root / migration._CONTROL / "saved-state.json")
    _check(
        hashlib.sha256(raw).hexdigest() == summary["state_sha256"],
        "changed historical source",
    )
    source = inplace_history._decode(raw, deadline)
    base = review._saved(project)
    _check(
        base
        and base["plan"]["source"] == summary["state_sha256"]
        and not base["plan"]["evidence"]["sessions"],
        "expected a prior review without workers",
    )
    evidence = base["plan"]["evidence"]
    old, approved = _attempts(source, task, evidence)
    by_id = {card.id: card for card in cards}
    card = by_id.get(task)
    _check(
        len(by_id) == len(cards)
        and card
        and not card.depends_on
        and task in _closed([card], set())
        and card.title == old["task_title"] == approved["task_title"]
        and task_metadata(card.block.splitlines(), "Verify")
        == approved["verify_profile"]
        != "none",
        "expected one matching closed prerequisite",
    )
    direct = set(summary["blocked_tasks"])
    before = inplace_access.propagated(cards, direct)
    after = direct | inplace_access.propagated(cards, direct - {task})
    affected = sorted(before - after)
    _check(affected, "no affected dependents")
    head, _, inferred = review._validated(root, source["runs"], evidence, deadline)
    revision = evidence["commits"][approved["id"]]
    artifacts = _artifacts(root, task, old, approved, revision)
    _check(
        _git(root, "rev-parse", "--verify", "HEAD").decode().strip() == head,
        "HEAD changed during dependency inspection",
    )
    _check(
        review._saved(project) == base and inferred == base["plan"]["inferred"],
        "changed historical review",
    )
    writer_barrier._check_time(deadline)
    return head, {
        "version": 1,
        "binding": digest(project.binding),
        "source": summary["state_sha256"],
        "review": digest(base),
        "task": task,
        "card": digest(card.block),
        "interrupted": old["id"],
        "approved": approved["id"],
        "revision": revision,
        "profile": approved["verify_profile"],
        "artifacts": artifacts,
        "edges": {key: list(by_id[key].depends_on) for key in affected},
    }


def current(project, summary, cards, deadline):
    try:
        saved = _saved(project)
        if not saved:
            return None
        scope = saved["plan"]["scope"]
        _, expected = _scope(project, summary, scope["task"], cards, deadline)
        _check(
            expected == scope and _saved(project) == saved,
            "stale dependency decision, inspect before retrying",
        )
        return scope
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        subprocess.SubprocessError,
    ) as exc:
        raise LifecycleError(
            "unreadable dependency decision or evidence, inspect before retrying"
        ) from exc


def _result(record, phase):
    scope = record["plan"]["scope"]
    return {
        "phase": phase,
        "plan_id": record["id"],
        "task": scope["task"],
        "affected": sorted(scope["edges"]),
        "interrupted": scope["interrupted"],
        "approved": scope["approved"],
        "revision": scope["revision"],
        "profile": scope["profile"],
        "direct_hold": True,
        "verify_reuse": False,
    }


def execute(store, args, summary, deadline):
    project = store.project
    task = args.allow_dependency
    _check(
        not args.finish and args.evidence is None,
        "dependency review uses the existing historical evidence",
    )
    saved = _saved(project)
    if args.rollback:
        # Revocation must still work if artifacts disappear or new work has begun.
        with issuance.state_lock_v2(project):
            _check(
                saved
                and saved["id"] == args.rollback
                and saved["plan"]["scope"]["task"] == task
                and _saved(project) == saved,
                "different dependency decision",
            )
            name = path(project).name
            with _directory(project.common, project.common) as parent:
                _rename_exclusive(
                    parent, name, name + ".revoked-" + str(time.time_ns())
                )
            return _result(saved, "revoked")
    cards = inplace_access.cards_for_holds(project.root)
    head, scope = _scope(project, summary, task, cards, deadline)
    with issuance.state_lock_v2(project, read_only=bool(args.plan)):
        snapshot = runtime_state._snapshot(store)
        state = runtime_state.project_view(snapshot.state)
        _check(
            not state["runs"]
            and not state["leases"]
            and not state["review_queue"]
            and snapshot.state["lifecycle_legacy"]["history"] == summary
            and _saved(project) == saved,
            "expected unchanged pre-dispatch project",
        )
        with store._transaction(write=False, deadline=deadline) as db:
            inventory = review._inventory(db, project, [])
            plan = {
                "binding": digest(project.binding),
                "scope": scope,
                "head": head,
                "state": snapshot.digest,
                "inventory": inventory,
            }
            record = {"id": digest(plan), "plan": plan}
            _check(
                not saved or saved == record, "another dependency decision is active"
            )
            if args.plan:
                return _result(record, "recorded" if saved else "preview")
            _check(args.apply == record["id"], "stale dependency plan")
            if not saved:
                writer_barrier._check_time(deadline)
                review._record(path(project), record)
            return _result(record, "recorded")
