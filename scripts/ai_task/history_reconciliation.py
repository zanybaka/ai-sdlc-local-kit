"""Operator-reviewed historical closures. Never a source of Verify or release authority."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sys
import time
from collections import Counter
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from ai_task import inplace_access, issuance, runtime_state, writer_barrier
from ai_task.backlog import TASK_ID_TOKEN_RE
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.project_mode import LifecycleError, _private, present, working_v2
from ai_task.publication import _directory, _rename_exclusive
from ai_task.resource_journal import _sync_directory, canonical_json

_LIMIT = 4 * 1024 * 1024
_CONVENTIONAL = re.compile(
    r"(?:build|chore|ci|docs|feat|fix|perf|refactor|style|test)"
    r"(?:\((?P<scope>[A-Za-z0-9._/-]+)\))?!?: (?P<description>\S.*)"
)


def _check(ok, message):
    if not ok:
        raise LifecycleError(message)


def digest(value):
    return hashlib.sha256(canonical_json(value)).hexdigest()


def _load(path):
    _check(path.is_absolute() and path.resolve(strict=True) == path, "expected absolute local evidence path")
    return decode_evidence(read_local_regular_file(path, _LIMIT, expected=_private(path)), max_entries=100000)


def _path(project):
    return project.common / "ai-task-history-review.json"


def _saved(project):
    path = _path(project)
    if not present(path):
        return None
    data = _load(path)
    plan = data["plan"]
    _check(
        data["id"] == digest(plan)
        and plan["version"] == 1
        and data["seal"] == digest([data["id"], data["observed_at"]])
        and plan["binding"] == digest(project.binding),
        "unconfirmed historical review",
    )
    return data


def _record(path, value):
    data = canonical_json(value)
    _check(len(data) < _LIMIT // 2, "oversized review")
    # A crash between link and unlink would leave two names and invalidate _private.
    with _directory(path.parent, path.parent) as parent:
        temporary = f".{path.name}.{secrets.token_hex(12)}.tmp"
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            _rename_exclusive(parent, temporary, path.name)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)
            raise
    _check(_load(path) == value, "publication did not round-trip")


def _git_history(root, head, commits):
    """Match operator-selected revisions inside the current, local history only."""
    from ai_task.resume_plan import _git

    if not commits:
        return {}
    raw = _git(
        root, "log", "--no-notes", "--no-show-signature", "--max-count=50000", "--format=%H%x09%ct%x09%s", head
    )
    rows = {}
    for line in raw.split(b"\n"):
        if line:
            sha, stamp, subject = line.split(b"\t", 2)
            if sha.decode("ascii") in commits:
                rows[sha.decode("ascii")] = (int(stamp), subject.decode(errors="replace"))
    _check(set(rows) == commits, "reviewed revision outside bounded HEAD history")
    return rows


def _matches_task(title, task_id):
    match = _CONVENTIONAL.fullmatch(title)
    if match:
        scope, title = match.groups()
        if scope and TASK_ID_TOKEN_RE.fullmatch(scope):
            title = f"{scope}: {title}"
        separator = r"[\s:]"
    else:
        title = title.removeprefix("Merge ")
        separator = r"[^\w-]"
    first = re.split(separator, title, maxsplit=1)[0]
    if first != task_id:
        return False
    # A different ID immediately after the first makes inference ambiguous.
    second = re.search(r"\w[\w-]*", title[len(first):])
    return not second or second[0] == task_id or not TASK_ID_TOKEN_RE.fullmatch(second[0])


def _validate_commit(run, sha, git):
    original = (run.get("accepted_commit") or {}).get("sha")
    if original:
        _check(original == sha, "recorded acceptance revision differs")
        return
    stamp, title = git[sha]
    _check(
        _matches_task(title, run["task_id"])
        and datetime.fromisoformat(run["created_at"]).timestamp()
        <= stamp
        <= datetime.fromisoformat(run["completed_at"]).timestamp(),
        "unrelated historical revision",
    )


def _times(run, *fields):
    try:
        values = [datetime.fromisoformat(run[field]) for field in fields]
        _check(all(value.tzinfo for value in values), "missing historical time zone")
        return [value.timestamp() for value in values]
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise LifecycleError("invalid historical times") from exc


def _retired(history, evidence, git):
    """Only newly selected records can corroborate a closure after checkout retirement."""
    if "superseded" not in evidence:
        return set()
    ids = evidence["superseded"]
    _check(isinstance(ids, list) and ids and all(isinstance(rid, str) for rid in ids)
           and len(ids) == len(set(ids)) and set(ids) <= evidence["reports"].keys() & history.keys(),
           "expected distinct superseded report IDs")
    counts = Counter(run["task_id"] for run in history.values())
    for rid in ids:
        run = history[rid]
        _check(run["status"] == "superseded" and not run.get("accepted_commit")
               and type(run.get("exit_code")) is int and run["exit_code"] == 0 and not run.get("completed_at"),
               "expected a finished superseded attempt without recorded completion")
        start, finish, verdict, retired = _times(run, "created_at", "finished_at", "verdict_at", "superseded_at")
        _check(start <= finish <= verdict <= retired, "inconsistent superseded times")
        if rid in evidence["commits"]:
            # The later housekeeping timestamp is not an acceptance boundary.
            stamp, title = git[evidence["commits"][rid]]
            _check(counts[run["task_id"]] == 1 and not run.get("superseded_by")
                   and finish <= stamp <= verdict and _matches_task(title, run["task_id"]),
                   "ambiguous or unrelated superseded revision")
        else:
            _check(run.get("verdict") == "rework" and run.get("verify_status") == "failed",
                   "expected superseded rework")
    return set(ids)


def _reports(root, history, evidence, deadline, retired):
    from ai_task.resume_plan import _configured_verify_report, _safe_verify_directory

    reports = evidence["reports"]
    expected = {rid for rid, run in history.items() if run.get("verify_report")}
    _check(isinstance(reports, dict) and set(reports) == expected, "incomplete archive inventory")
    for rid in expected:
        writer_barrier._check_time(deadline)
        run = history[rid]
        _check(_safe_verify_directory(root, run), "unsafe legacy Verify path")
        data = _configured_verify_report(root, rid, run)
        sha = hashlib.sha256(data).hexdigest()
        _check(sha == reports[rid], "Verify report differs from archived digest")
        if "verify_proof_sha256" in run:
            _check(sha == run["verify_proof_sha256"], "original Verify digest differs")
        if "verify_checkout_receipt" in run:
            _check(sha == run["verify_checkout_receipt"]["report_sha256"], "original Verify receipt differs")
        if rid in evidence["commits"] or rid in retired:
            status = "passed" if rid in evidence["commits"] else "failed"
            header = data.decode().splitlines()[:7]
            _check(
                len(header) == 7
                and header[0] == "# ai-task verify report"
                and header[2] == "Profile: " + run["verify_profile"]
                and header[4] == "Status: " + status,
                "inconsistent historical Verify header",
            )


def _completed(run, git):
    accepted = run.get("accepted_commit") or {}
    created, started, finish, verdict, completed = _times(
        run, "created_at", "started_at", "finished_at", "verdict_at", "completed_at"
    )
    stamp, = _times(accepted, "committed_at")
    _check(
        run["status"] == "done" and type(run.get("exit_code")) is int and run["exit_code"] == 0
        and accepted.get("sha") in git and git[accepted["sha"]][0] == stamp
        and created <= started <= finish <= verdict < stamp <= completed,
        "expected recorded completion and matching Git time",
    )
    return created, stamp, completed


def _quota_stop(old, created):
    start, worker, result, receipt, finish = _times(
        old, "created_at", "worker_started_at", "worker_result_at", "worker_receipt_at", "finished_at"
    )
    _check(
        old["status"] == "quota_blocked" and type(old.get("exit_code")) is int and old["exit_code"] == 1
        and not any(old.get(key) for key in ("verdict", "verdict_at", "accepted_commit", "completed_at",
                                            "verify_status", "verify_report", "review_sessions", "pending_acceptance"))
        and start <= worker <= result <= receipt <= finish < created,
        "expected earlier finished quota stop without approval",
    )


def _post_commit(root, run, row, expected, stamp, completed):
    rid = run["id"]
    revision = run["accepted_commit"]["sha"]
    created, = _times(row, "created_at")
    branches = row["branches"]
    _check(
        row["member_task_ids"] == [run["task_id"]] and row["member_run_ids"] == [rid]
        and row["revision"] == revision and row["verdict"] is None and row["verdict_at"] is None
        and not row.get("invalidated_at") and not row.get("verdict_run_id") and stamp < created
        and set(branches) == {"independent_review", "full_checkpoint"},
        "expected one post-commit check on the recorded acceptance",
    )
    for name, branch in branches.items():
        start, end = _times(branch, "started_at", "finished_at")
        _check(branch["name"] == name and branch["status"] == "passed" and created <= start <= end <= completed,
               "expected both branches to pass before completion")
    full = branches["full_checkpoint"]
    command = full["command"]
    _check(
        type(full["exit_code"]) is int and full["exit_code"] == 0
        and type(full.get("invocation")) is int and full["invocation"] == 1
        and isinstance(command, list) and command and all(isinstance(arg, str) and arg for arg in command)
        and full["command_hash"] == hashlib.sha256(
            json.dumps(command, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest(),
        "inconsistent full checkpoint command",
    )
    review = branches["independent_review"]
    session = run["review_sessions"][review["session_id"]]
    name = f".ai-task/runs/{rid}/review-findings.md"
    _check(
        review["run_id"] == rid and review["evidence"] == name
        and review["review_session_status"] == session["status"] == "finished"
        and session["source"] == "wave-checkpoint" and session["revision"] == revision
        and _times(session, "started_at", "finished_at") == _times(review, "started_at", "finished_at"),
        "inconsistent post-commit review",
    )
    data = issuance._input(root / name, _LIMIT)
    _check(data.strip() and hashlib.sha256(data).hexdigest() == expected, "changed review findings")


def _checked_holds(root, history, evidence, summary, by_task, git, deadline):
    """Corroborate only checked cards. Keep every hold in the immutable dispatch inventory."""
    from ai_task import inplace_history, migration

    checks = evidence.get("post_commit_checks", {})
    quota = evidence.get("earlier_quota", [])
    _check(
        summary and not summary["dispatch_blockers"] and not evidence["sessions"]
        and set(summary["holds"]) <= {"needs_review", "quota_blocked", "unresolved_checkpoint"}
        and isinstance(checks, dict) and checks.keys() <= evidence["commits"].keys()
        and isinstance(quota, list) and all(isinstance(rid, str) for rid in quota)
        and len(quota) == len(set(quota)) and set(quota) <= history.keys()
        and ("post_commit_checks" not in evidence or checks) and ("earlier_quota" not in evidence or quota),
        "invalid historical hold selection",
    )
    raw = inplace_history._raw(root / migration._CONTROL / "saved-state.json")
    _check(hashlib.sha256(raw).hexdigest() == summary["state_sha256"], "changed historical source")
    source = inplace_history._decode(raw, deadline)
    _check(canonical_json(source["runs"]) == canonical_json(history), "different imported runs")
    tasks = _selected_tasks(history, evidence)
    _check(tasks <= by_task.keys() and tasks <= set(summary["blocked_tasks"]), "missing reviewed approval")
    allowed = {by_task[t]["id"] for t in tasks} | set(quota)
    for rid, run in history.items():
        if run["task_id"] in tasks and run["status"] != "dry_run":
            _check(rid in allowed, "additional attempt for selected closure")
    times = {t: _completed(by_task[t], git) for t in tasks}
    for rid in quota:
        old = history[rid]
        _quota_stop(old, times[old["task_id"]][0])
    pending = set(checks)
    for key, row in source.get("wave_checkpoints", {}).items():
        writer_barrier._check_time(deadline)
        members = set(row.get("member_task_ids", ()))
        members.update(history[rid]["task_id"] for rid in row.get("member_run_ids", ()) if rid in history)
        if not members & tasks:
            continue
        _check(len(members) == 1 and key == row["id"], "ambiguous historical checkpoint")
        task, = members
        run = by_task[task]
        created, stamp, completed = times[task]
        if (row.get("verdict") == "rework" and _times(row, "verdict_at")[0] < created
                and allowed.isdisjoint(row["member_run_ids"])):
            continue
        rid = run["id"]
        _check(rid in pending, "unreviewed or duplicate historical checkpoint")
        _post_commit(root, run, row, checks[rid], stamp, completed)
        pending.remove(rid)
    _check(not pending, "missing historical checkpoint")


def _selected_tasks(history, evidence):
    ids = (*evidence.get("post_commit_checks", ()), *evidence.get("earlier_quota", ()))
    return {history[rid]["task_id"] for rid in ids}


def _validated(root, history, evidence, deadline, *, summary=None):
    from ai_task.resume_plan import _GIT_CHECKOUT_OVERRIDES, _git

    fields = {"archive_sha256", "reports", "commits", "sessions"}
    _check(
        fields <= set(evidence) <= fields | {"superseded", "post_commit_checks", "earlier_quota"}
        and isinstance(evidence["reports"], dict)
        and re.fullmatch("[0-9a-f]{64}", evidence["archive_sha256"])
        and not _GIT_CHECKOUT_OVERRIDES.intersection(os.environ),
        "invalid history evidence or Git overrides",
    )
    commits = evidence["commits"]
    _check(
        isinstance(commits, dict)
        and set(commits) <= set(evidence["reports"])
        and all(re.fullmatch("(?:[0-9a-f]{40}|[0-9a-f]{64})", h) for h in commits.values()),
        "invalid acceptance revisions",
    )
    head = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
    git = _git_history(root, head, set(commits.values()))
    retired = _retired(history, evidence, git)
    _reports(root, history, evidence, deadline, retired)
    by_task = {}
    for rid, sha in commits.items():
        run = history[rid]
        _check(
            (run["status"] == "done" or rid in retired)
            and run.get("verdict") == "approve"
            and run.get("verify_status") == "passed"
            and run["task_id"] not in by_task
            and not run.get("verify_checkout_receipt")
            and not run.get("verify_proof_sha256"),
            "expected a unique prior approval without proof",
        )
        if rid not in retired:
            _validate_commit(run, sha, git)
        by_task[run["task_id"]] = run
    if "post_commit_checks" in evidence or "earlier_quota" in evidence:
        _checked_holds(root, history, evidence, summary, by_task, git, deadline)
    # Retain earlier rework verdicts. Only a later approved attempt can settle
    # the task, and only for the read-only list of already checked closures.
    corroborated = set(commits)
    for rid, run in history.items():
        later = by_task.get(run["task_id"])
        if rid in retired and rid not in commits:
            _check(later and later["status"] == "done"
                   and run.get("superseded_by", later["id"]) == later["id"]
                   and _times(run, "verdict_at")[0] <= _times(later, "created_at")[0],
                   "missing later approved attempt for superseded rework")
            corroborated.add(rid)
        elif (
            later
            and rid in evidence["reports"]
            and run["status"] == "failed"
            and run.get("verdict") == "rework"
            and run.get("verdict_at")
            and datetime.fromisoformat(run["verdict_at"]) <= datetime.fromisoformat(later["created_at"])
        ):
            corroborated.add(rid)
    _check(_git(root, "rev-parse", "--verify", "HEAD").decode().strip() == head, "HEAD changed")
    inferred = sorted(rid for rid in commits if not (history[rid].get("accepted_commit") or {}).get("sha"))
    return head, corroborated, inferred


def reviewed(project, history, summary, deadline):
    """No effect on dispatch, retention, review queue, native attempts or proof reuse."""
    saved = _saved(project)
    if not saved:
        return None, set()
    plan = saved["plan"]
    _check(plan["source"] == summary["state_sha256"], "different saved legacy history")
    evidence = plan["evidence"]
    _, confirmed, inferred = _validated(project.root, history, evidence, deadline, summary=summary)
    _check(_saved(project) == saved and inferred == plan["inferred"], "review changed during inspection")
    return {
        "plan_id": saved["id"],
        "approved": len(evidence["commits"]),
        "reports": len(evidence["reports"]),
        "inferred_revisions": len(inferred),
        "reviewed_sessions": len(evidence["sessions"]),
        **({"checked_holds": sorted(tasks)} if (tasks := _selected_tasks(history, evidence)) else {}),
        "verify_reuse": False,
    }, confirmed


def _boot():
    import subprocess
    import uuid

    def observe(*command):
        return subprocess.check_output(command, timeout=3, env={"LC_ALL": "C"})

    host = observe("/usr/sbin/ioreg", "-rd1", "-c", "IOPlatformExpertDevice")
    values = re.findall(rb'"IOPlatformUUID" = "([0-9a-fA-F-]+)"', host)
    _check(len(values) == 1, "unknown host identity")
    identity = uuid.UUID(values[0].decode())
    boot = uuid.UUID(observe("/usr/sbin/sysctl", "-n", "kern.bootsessionuuid").decode().strip())
    _check(identity.int and boot.int, "missing local boot evidence")
    return {"host": digest(identity.hex), "boot": boot.hex, "started": writer_barrier._boot_seconds()}


def _inventory(db, project, ids, *, finished=False):
    from ai_task import wave_retirement

    barrier = writer_barrier._status(db)
    _check(
        isinstance(ids, list)
        and len(ids) == len(set(ids)) <= 100
        and barrier["phase"] == "open"
        and barrier["active"] == (0 if finished else len(ids)),
        "unconfirmed writer set",
    )
    # This first recovery path intentionally excludes native activity and all
    # preservation operations. Never classify an arbitrary resource owner.
    for table in ("state_runs", "operations", "resources", "paused_preservations", "writer_processes"):
        # SQLite connection, and the table name comes only from the literals above.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        _check(db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None, "outside recovery scope")
    writers = []
    for sid in ids:
        row = db.execute("SELECT * FROM writer_sessions WHERE session_id=?", (sid,)).fetchone()
        _check(
            row
            and row["phase"] == ("stopped" if finished else "unknown")
            and row["kind"] == "worker"
            and row["epoch"] == project.epoch
            and row["resource_id"] is None
            and row["channels"] == canonical_json(writer_barrier._CHANNELS["worker"]).decode(),
            "unconfirmed ordinary worker",
        )
        fields = dict(row)
        del fields["phase"]
        writer = writer_barrier.Writer(**fields)
        if not finished:
            owner = decode_evidence(writer.owner.encode())
            wave_retirement._finished(writer, (), project=project)
            _check(
                owner["pid"] != os.getpid()
                and owner["started"][1] < 1000000
                and owner["started"][0] <= time.time(),
                "ambiguous worker identity",
            )
        writers.append(fields)
    return {"barrier": barrier, "writers": writers}


def _finish(db, project, receipt, current):
    plan = receipt["plan"]
    old = plan["origin"]
    info = _private(_path(project))
    _check(
        old["host"] == current["host"]
        and old["boot"] != current["boot"]
        and old["started"] <= receipt["observed_at"] <= info.st_birthtime
        and max(info.st_birthtime, info.st_mtime, info.st_ctime) < current["started"],
        "same boot or unverified host change, retain all workers",
    )
    # Persist the observation before the SQL commit. A witness alone has no
    # effect. Only the exact set of stopped rows completes the operation.
    path = project.common / ("ai-task-reboot-" + receipt["id"] + "-" + current["boot"] + ".json")
    witness = {"plan_id": receipt["id"], "observed": current, "seal": receipt["seal"]}
    if present(path):
        _check(_load(path) == witness, "conflicting reboot witness")
    else:
        _record(path, witness)
    for row in plan["inventory"]["writers"]:
        _check(
            decode_evidence(row["owner"].encode())["started"][0] <= receipt["observed_at"],
            "owner does not predate the witnessed reboot",
        )
        changed = db.execute(
            """UPDATE writer_sessions SET phase='stopped'
                                WHERE session_id=:session_id AND epoch=:epoch AND group_id=:group_id
                                AND kind='worker' AND owner=:owner AND phase='unknown' AND channels=:channels
                                AND resource_id IS NULL""",
            row,
        )
        _check(changed.rowcount == 1, "changed worker")
    _check(writer_barrier._status(db)["active"] == 0, "new writer before commit")


def _summary(saved, phase):
    plan = saved["plan"]
    evidence = plan["evidence"]
    return {
        "plan_id": saved["id"],
        "phase": phase,
        "source": plan["source"],
        "head": plan["head"],
        "sessions": evidence["sessions"],
        "archive_sha256": evidence["archive_sha256"],
        "reports": len(evidence["reports"]),
        "approvals": len(evidence["commits"]),
        **{k: evidence[k] for k in ("superseded", "post_commit_checks", "earlier_quota") if k in evidence},
        "inferred_revisions": len(plan["inferred"]),
        "verify_reuse": False,
    }


def _execute(store, args, deadline):
    project = store.project
    path = _path(project)
    summary = inplace_access.inspect(project, deadline=deadline, planning=True)
    _check(summary and not summary["dispatch_blockers"], "expected a confirmed in-place transition")
    from ai_task import history_dependency

    if getattr(args, "allow_dependency", None) is not None:
        return history_dependency.execute(store, args, summary, deadline)
    if args.rollback:
        _check(not present(history_dependency.path(project)), "revoke the dependency decision first")
    saved = _saved(project)
    _check(bool(args.evidence) == bool(args.plan or args.apply), "supply evidence for plan and apply only")
    if saved:
        _check(
            not args.plan and saved["id"] == (args.apply or args.finish or args.rollback),
            "different review already present",
        )
        evidence = saved["plan"]["evidence"]
        if args.apply:
            _check(_load(Path(args.evidence)) == evidence, "different evidence")
    else:
        _check(args.plan or args.apply, "missing historical review")
        evidence = _load(Path(args.evidence))
    with issuance.state_lock_v2(project, read_only=True):
        snapshot = runtime_state._snapshot(store)
        legacy = snapshot.state["lifecycle_legacy"]
        state = runtime_state.project_view(snapshot.state)
        _check(
            not state["runs"]
            and not state["leases"]
            and not state["review_queue"]
            and legacy["history"] == summary,
            "unexpected workflow activity or source",
        )
    # Revocation must remain possible when a reviewed report later disappears.
    if not args.rollback:
        head, _, inferred = _validated(project.root, legacy["runs"], evidence, deadline, summary=summary)
    origin = _boot()
    with issuance.state_lock_v2(project, read_only=bool(args.plan)):
        _check(
            runtime_state._snapshot(store).digest == snapshot.digest and _saved(project) == saved,
            "different state or review after inspection",
        )
        with store._transaction(write=bool(args.finish), deadline=deadline) as db:
            ids = evidence["sessions"]
            finished = bool(saved and ids and writer_barrier._status(db)["active"] == 0)
            inventory = _inventory(db, project, ids, finished=finished)
            if saved:
                before = saved["plan"]["inventory"]
                _check(
                    before == dict(inventory, barrier=dict(inventory["barrier"], active=len(ids)))
                    and saved["plan"]["source"] == summary["state_sha256"],
                    "changed review scope",
                )
                if finished:
                    _check(not args.rollback, "cannot undo a completed stop")
                    return _summary(saved, "stopped")
                if args.rollback:
                    # Preserve the exact pending record for independent audit.
                    backup = path.with_name(path.name + ".revoked-" + str(time.time_ns()))
                    _check(not present(backup), "duplicate rollback target")
                    path.rename(backup)
                    _sync_directory(project.common)
                    return _summary(saved, "revoked")
                if args.finish:
                    _check(
                        ids and snapshot.digest == saved["plan"]["state"],
                        "missing workers or changed workflow, inspect before retrying",
                    )
                    _finish(db, project, saved, origin)
                    return _summary(saved, "stopped")
                return _summary(saved, "recorded")

            plan = {
                "version": 1,
                "binding": digest(project.binding),
                "origin": origin,
                "head": head,
                "inferred": inferred,
                "source": summary["state_sha256"],
                "state": snapshot.digest,
                "evidence": evidence,
                "inventory": inventory,
            }
            saved = {"id": digest(plan), "plan": plan, "observed_at": int(time.time())}
            saved["seal"] = digest([saved["id"], saved["observed_at"]])
            if args.plan:
                return _summary(saved, "preview")
            _check(args.apply == saved["id"], "stale history plan")
            writer_barrier._check_time(deadline)
            _record(path, saved)
            return _summary(saved, "recorded")


def reconcile(store, args, deadline):
    project = store.project
    _check(
        sys.platform == "darwin"
        and working_v2(project)
        and project.generation == 2
        and project.common == project.root / ".git"
        and project.worktrees
        and not project.profiled
        and args.offline,
        "expected offline ordinary macOS in-place v2 recovery",
    )
    with runtime_state.maintenance(project, timeout=0, read_only=bool(args.plan)):
        return _execute(store, args, deadline)
