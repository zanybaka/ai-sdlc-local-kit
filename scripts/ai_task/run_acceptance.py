"""Record v2 review decisions. Host approvals always retain the checkout."""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from collections.abc import Callable

from ai_task import issuance as issue
from ai_task import state_index
from ai_task.artifacts import _validate_artifact_owner, _validate_owner_files
from ai_task.local_storage import (
    decode_evidence,
    linked_worktree_registration,
    read_local_regular_file,
)
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    _identity,
    _private,
    present,
    validate_state_payload,
)
from ai_task.resource_journal import Journal, _sync_directory, canonical_json
from ai_task.state import _write_json_atomic, state_path
from ai_task.worktree_lock import WorktreeMaintenanceLease, worktree_maintenance_lock
from ai_task.writer_barrier import require_writers_open

_KEY = "lifecycle_acceptances"


def _require(ok, reason="unverified acceptance transition"):
    if not ok:
        raise LifecycleError(reason)


def _stamp(value: str) -> dt.datetime:
    try:
        result = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise LifecycleError("invalid completion timestamp") from exc
    _require(result.utcoffset() == dt.timedelta(0) and result <= dt.datetime.now(dt.timezone.utc),
             "expected past UTC completion")
    return result


def issuance_state(state: dict) -> dict:
    """Only issuance owns the append-only run projection."""
    return {k: v for k, v in state.items() if k not in (_KEY, "lifecycle_runtime")}


def _decision(row) -> dict:
    return {"issuance": row["issuance"], "transition_id": row["transition_id"], "epoch": row["epoch"],
            "completed_at": row["completed_at"], "status": "done", "verdict": "approve"}


def check_acceptances(store: Journal, state: dict, *, retry: str | None = None) -> None:
    """Bind the whole overlay to the latest receipt, including the empty projection."""
    decisions = state.get(_KEY, {})
    _require(isinstance(decisions, dict) and (decisions or _KEY not in state))
    with store._transaction(write=False) as db:
        last = db.execute("SELECT * FROM acceptances ORDER BY rowid DESC LIMIT 1").fetchone()
        if last is None:
            _require(not decisions)
            return
        _require(last["epoch"] == store.project.epoch)
        if last["phase"] == "intent":
            _require(retry == last["run"], "acceptance pending, retry original decision")
            if retry in decisions:
                _require(canonical_json(decisions[retry]) == canonical_json(_decision(last)))
            decisions = {k: v for k, v in decisions.items() if k != retry}
            _require(issue._digest(decisions) == last["before_hash"])
        else:
            _require(issue._digest(decisions) == last["after_hash"])


def _reviewed(store: Journal, state: dict, run_id: str) -> dict:
    run = state["runs"].get(run_id)
    _require(not (run and run.get("workflow")), "worker run requires the workflow review and acceptance")
    _require(run_id not in state.get("lifecycle_runtime", {}).get("state", {}).get("runs", {}),
             "returned manual issuance cannot be accepted")
    _require(run and run.get("status") == "prepared" and run["id"] == run_id, "missing prepared run")
    _require(not state.get("leases") and not state.get("review_queue")
             and not state.get("pins") and not state.get("pending_acceptance")
             and not present(store.project.root / ".ai-task/artifact-lifecycle.json"),
             "protected run or unresolved legacy registry")
    _validate_artifact_owner(store.project, state, run)
    with store._transaction(write=False) as db:
        _require(not db.execute("SELECT 1 FROM run_pins WHERE run=?", (run_id,)).fetchone(), "run pinned")
    return run


def pin_run(store: Journal, run_id: str, *, clear: bool) -> dict:
    """Pin surviving contents. Never override another protection source."""
    project = store.project
    with worktree_maintenance_lock(project.root, create=False), issue.state_lock_v2(project):
        state = issue.read_state_v2(project)
        issue.check_state_anchor(store, state)
        run = state["runs"].get(run_id)
        _require(run and run.get("id") == run_id, "missing run")
        _validate_artifact_owner(project, state, run)
        with store._transaction() as db:
            row = db.execute("SELECT issuance FROM run_pins WHERE run=?", (run_id,)).fetchone()
            _require(row is None or row[0] == run["transition_id"], "conflicting pin ownership")
            if clear:
                db.execute("DELETE FROM run_pins WHERE run=?", (run_id,))
            elif row is None:
                db.execute("INSERT INTO run_pins VALUES(?,?)", (run_id, run["transition_id"]))
        return {"run_id": run_id, "pinned": not clear}


def _private_transition(value: str) -> None:
    # Only the original internal coordinator writes UUID4 decisions.
    _require(type(value) is str and re.fullmatch(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}", value),
             "expected private acceptance, retain host worktree")


def _check_evidence(value: str) -> None:
    _require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value),
             "expected canonical SHA256 of host evidence")


def _host_transition(run: dict, evidence: str, completed_at: str, before: str) -> str:
    decision = {"host": 1, "run": run["id"], "evidence_sha256": evidence,
                "completed_at": completed_at, "before": before}
    return uuid.uuid5(uuid.UUID(run["transition_id"]), issue._digest(decision)).hex


def check_host_receipt(row, evidence_sha256: str) -> None:
    """Check the decision binding. The caller verifies ownership, epoch and phase separately."""
    _check_evidence(evidence_sha256)
    _stamp(row["completed_at"])
    _require(type(row["issuance"]) is str and re.fullmatch("[0-9a-f]{32}", row["issuance"])
             and type(row["before_hash"]) is str and re.fullmatch("[0-9a-f]{64}", row["before_hash"]))
    run = {"id": row["run"], "transition_id": row["issuance"]}
    expected = _host_transition(run, evidence_sha256, row["completed_at"], row["before_hash"])
    _require(row["transition_id"] == expected, "host acceptance evidence differs")


def _host_tree(store: Journal, run: dict) -> None:
    """Recheck the original registration without running Git or requiring an unchanged tip."""
    project = store.project
    rid = run["worktree_resource"]
    _require(rid and project.worktrees and not project.profiled, "expected ordinary issued worktree")
    row = store.resource(rid)
    op = store.find_operation(rid, "issue", 1)
    _require(row["kind"] == "worktree" and row["status"] == "live" and row["producer"] == run["id"]
             and op and op["phase"] == "confirmed", "expected live issued worktree")
    with store._transaction(write=False) as db:
        _require(not db.execute("SELECT 1 FROM writer_sessions WHERE resource_id=? AND kind='worker'",
                                (rid,)).fetchone(), "isolated worktree requires private acceptance")
    path = project.root / row["path"]
    admin, pointers = linked_worktree_registration(project.root, path)
    marker = project.directory / op["operation_id"] / "exit.json"
    raw = read_local_regular_file(marker, 16384, expected=_private(marker))
    exit_row = decode_evidence(raw)
    base = row["policy"]["base"]
    directory = _identity(path)
    _require(type(exit_row.get("creation_pid")) is int and exit_row["creation_pid"] > 0
             and "writers" not in exit_row and _identity(path.parent) == op["preconditions"]["parent"]
             and pointers[admin / "HEAD"] == f"ref: {row['ref']}\n".encode(), "unexpected checkout producer")
    issue._verify_receipt(store, row, op, {
        "directory": directory, "registration": _identity(admin), "oid": base, "ref": row["ref"],
        "pointers": issue._hash(b"\0".join(pointers.values())), "exit": issue._hash(raw),
    })


def accepted_run(store: Journal, state: dict, run_id: str) -> dict:
    return _confirmed(store, state, run_id, None)


def _confirmed(store: Journal, state: dict, run_id: str, evidence: str | None) -> dict:
    issue.check_state_anchor(store, state)
    run = _reviewed(store, state, run_id)
    with store._transaction(write=False) as db:
        row = db.execute("SELECT * FROM acceptances WHERE run=?", (run_id,)).fetchone()
    _require(row is not None and row["phase"] == "confirmed" and row["epoch"] == store.project.epoch
             and row["issuance"] == run["transition_id"]
             and canonical_json(state.get(_KEY, {}).get(run_id)) == canonical_json(_decision(row)))
    if evidence is None:
        _stamp(row["completed_at"])
        _private_transition(row["transition_id"])
    else:
        check_host_receipt(row, evidence)
    return {**run, "status": "done", "verdict": "approve", "completed_at": row["completed_at"]}


def accept_run(store: Journal, run_id: str, *, completed_at: str) -> dict:
    """Record an explicit decision. Called only by the internal test coordinator."""
    _stamp(completed_at)
    return _accept(store, run_id, completed_at, None, None)


def accept_host_run(store: Journal, run_id: str, *, evidence_sha256: str, held: WorktreeMaintenanceLease,
                    recheck: Callable[[], None] | None = None) -> dict:
    """Record the caller's verified integration. No release or revocation is implied."""
    from ai_task import mac_coordinator

    _check_evidence(evidence_sha256)
    _require(held is not None and not store.indexed and not store.project.profiled and not mac_coordinator.active(),
             "expected ordinary issuance under maintenance")
    return _accept(store, run_id, None, evidence_sha256, held, recheck)


def _accept(store: Journal, run_id: str, completed_at: str | None, evidence: str | None,
            held: WorktreeMaintenanceLease | None, recheck: Callable[[], None] | None = None) -> dict:
    project = store.project

    def result(snapshot: dict) -> dict:
        confirmed = _confirmed(store, snapshot, run_id, evidence)
        if recheck is not None:
            recheck()
        return confirmed

    with worktree_maintenance_lock(project.root, held=held, create=False), issue.state_lock_v2(project):
        if evidence is not None:
            require_writers_open(store)
        state = issue.read_state_v2(project)
        issue.check_state_anchor(store, state, retry_acceptance=run_id)
        run = _reviewed(store, state, run_id)
        if evidence is not None:
            _host_tree(store, run)
        decisions = state.get(_KEY, {})
        if recheck is not None:
            recheck()
        with store._transaction() as db:
            prior = db.execute("SELECT * FROM acceptances WHERE run=?", (run_id,)).fetchone()
            if prior is None:
                _require(run_id not in decisions)
                before = issue._digest(decisions)
                if evidence is None:
                    transition = uuid.uuid4().hex
                else:
                    completed_at = dt.datetime.now(dt.timezone.utc).isoformat()
                    transition = _host_transition(run, evidence, completed_at, before)
                db.execute("INSERT INTO acceptances VALUES(?,?,?,?,?,?,NULL,'intent')",
                           (run_id, transition, run["transition_id"], project.epoch, completed_at, before))
                prior = db.execute("SELECT * FROM acceptances WHERE run=?", (run_id,)).fetchone()
            _require(prior["issuance"] == run["transition_id"] and prior["epoch"] == project.epoch)
            if evidence is None:
                _private_transition(prior["transition_id"])
                _require(prior["completed_at"] == completed_at)
            else:
                check_host_receipt(prior, evidence)
        if prior["phase"] == "confirmed":
            return result(state)
        updated = {**decisions, run_id: _decision(prior)}
        after = {**state, _KEY: updated}
        raw = (json.dumps(after, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
        _require(len(raw) <= WORKTREE_PASS_BYTES)
        validate_state_payload(decode_evidence(raw, max_entries=100000))

        def check() -> None:
            _require(canonical_json(issue.read_state_v2(project)) == canonical_json(state))
            if evidence is not None:
                _host_tree(store, _reviewed(store, state, run_id))
            with store._transaction(write=False) as db:
                current = db.execute("SELECT * FROM acceptances WHERE run=?", (run_id,)).fetchone()
                _require(current == prior)
            if recheck is not None:
                recheck()

        if run_id not in decisions:
            _write_json_atomic(state_path(project.root), after, before_replace=check)
        _sync_directory(state_path(project.root).parent)
        publication = state_index.snapshot(project)
        actual = publication.state
        _require(canonical_json(actual) == canonical_json(after))
        if evidence is not None:
            _host_tree(store, _reviewed(store, actual, run_id))
        if recheck is not None:
            recheck()
        with store._transaction() as db:
            _require(db.execute("SELECT * FROM acceptances WHERE run=?", (run_id,)).fetchone() == prior)
            db.execute("UPDATE acceptances SET after_hash=?,phase='confirmed' WHERE run=?",
                       (issue._digest(updated), run_id))
            state_index.install(db, project, publication, epoch=project.epoch, accepted=run_id)
        return result(actual)


def indexed_acceptance(store: Journal, state: dict, run_id: str) -> dict:
    """Check all live evidence for a single verified projection."""
    run = state["runs"][run_id]
    decision = state[_KEY][run_id]
    _private_transition(decision["transition_id"])
    _require(run["status"] == "prepared" and decision["issuance"] == run["transition_id"]
             and not present(store.project.root / ".ai-task/artifact-lifecycle.json"),
             "protected run or unresolved legacy registry")
    _validate_owner_files(store, run)
    _require(canonical_json(state) == canonical_json(state_index.projection(store, run_id)))
    _stamp(decision["completed_at"])
    return {**run, "status": "done", "verdict": "approve", "completed_at": decision["completed_at"]}


def authorize_generation(store: Journal, row: dict) -> None:
    """Check under the live grant at each boundary. No old registry grants ownership."""
    _require(not present(store.project.root / ".ai-task/artifact-lifecycle.json"), "protected generation")
    if row["kind"] == "artifact":
        state = state_index.projection(store, row["producer"])
        run = indexed_acceptance(store, state, row["producer"])
        _require(row["policy"]["transition"] == run["transition_id"]
                 and _stamp(run["completed_at"]) + dt.timedelta(hours=24) < dt.datetime.now(dt.timezone.utc),
                 "temporary data still protected")
    else:
        _require(row["kind"] == "project-output")
        state_index.check(store)
