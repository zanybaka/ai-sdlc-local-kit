"""One checked v2 view for planning, dispatch and delivery.

The immutable issuance records stay where the resource journal put them.
Only the runtime overlay is editable. The current state index also serves as
the short-lived intent for a replacement, so a crash can expose only the
last confirmed state, the exact new bytes, or a retained conflict.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from ai_task import issuance, state, state_index, writer_barrier
from ai_task.local_storage import decode_evidence
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    Project,
    _private,
    resolve_project,
    state_version,
    validate_state_payload,
    working_v2,
)
from ai_task.resource_journal import (
    Journal,
    _require_open,
    _sync_directory,
    canonical_json,
)
from ai_task.worktree_lock import (
    WorktreeMaintenanceBusy,
    _current,
    worktree_maintenance_lock,
)

_KEY = "lifecycle_runtime"
_BOUND = ("id", "task_id", "packet", "worktree_path", "worktree_branch")
_RECEIPT = ("transition_id", "revision")


def _require(ok, reason="unverified workflow state"):
    if not ok:
        raise LifecycleError(reason)


def _encoded(payload: dict) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()


def _body(raw: dict) -> dict:
    if _KEY not in raw:
        return {"runs": {}}
    entry = raw[_KEY]
    _require(isinstance(entry, dict) and set(entry) == {"revision", "state"}
             and type(entry["revision"]) is int and entry["revision"] > 0)
    body = entry["state"]
    validate_state_payload(body)
    _require(not any(k.startswith("lifecycle_") or k == state.STATE_META_BASE_KEY for k in body))
    for key, attempt in body["runs"].items():
        issued = raw["runs"].get(key)
        if issued and not issued.get("workflow"):
            # A returned handoff remains an immutable issuance, never a worker.
            _require(issued["status"] == "prepared" and key not in raw.get("lifecycle_acceptances", {})
                     and attempt == dict(issued, status="superseded", superseded_at=attempt.get("superseded_at"),
                                         status_note=attempt.get("status_note"))
                     and all(isinstance(attempt.get(k), str) and attempt[k].strip()
                             for k in ("superseded_at", "status_note")), "invalid manual return")
            continue
        _require(issued and issued.get("status") == "prepared" and issued.get("workflow") is True
                 and "accepted_issuance" not in attempt and key not in raw.get("lifecycle_acceptances", {})
                 and all(canonical_json(issued[k]) == canonical_json(attempt.get(k)) for k in _BOUND + _RECEIPT),
                 "worker differs from original issuance")
    return body


def project_view(raw: dict) -> dict:
    """Build the public mutable view of a previously checked v2 snapshot."""
    body = _body(raw)
    runs = dict(raw["runs"])
    for key, decision in raw.get("lifecycle_acceptances", {}).items():
        issued = runs.get(key)
        _require(issued and not issued.get("workflow") and decision["issuance"] == issued["transition_id"],
                 "acceptance belongs to a different issuance")
        runs[key] = {**issued, "accepted_issuance": decision["issuance"],
                     **{k: decision[k] for k in ("status", "verdict", "completed_at")}}
    runs.update(body["runs"])
    view = {k: v for k, v in raw.items() if not k.startswith("lifecycle_")}
    view.update(body, runs=runs)
    return state._normalize_state_defaults(copy.deepcopy(view))


def returned_worker(attempt: dict) -> bool:
    """A retained pre-launch issuance has no runtime directory claim or backend."""
    return (attempt.get("workflow") is True and attempt.get("status") == "superseded"
            and "packet_resource" in attempt and "run_dir" not in attempt)


def stopped_launch(run: dict) -> bool:
    """An operator stop with no handoff, possibly superseded by an older CLI."""
    return (run.get("in_session") is True and run.get("status") in ("stopped", "superseded")
            and bool(run.get("finished_at")) and run.get("exit_code") is None
            and not run.get("worker_receipt_at") and not run.get("worker_result_at")
            and not any(run.get(k) for k in ("delivery_events", "worker_launched_at", "worker_progress_at",
                                             "worker_started_at", "verdict")) and run.get("command") == [])


def launch_identity(run: dict) -> dict:
    # Preserve the late-activity veto and the host's ability to acknowledge it.
    observations = {"notes", "late_worker_activity", "worker_ownership_pending", "worker_stopped_at"}
    return {k: v for k, v in run.items() if k not in observations}


def _next(raw: dict, view: dict, grants: set[str]) -> dict:
    validate_state_payload(view)
    before = project_view(raw)
    _require(view.keys() >= before.keys() and view["runs"].keys() == before["runs"].keys(),
             "workflow cannot remove state or create an unissued run")
    updated = {}
    previous = _body(raw)["runs"]
    for rid, attempt in view["runs"].items():
        original = before["runs"][rid]
        if rid not in previous:
            if canonical_json(attempt) == canonical_json(original):
                continue
            _require(rid in grants, "manual or interrupted issuance retained for inspection")
        else:
            if not raw["runs"][rid].get("workflow"):
                _require(canonical_json(attempt) == canonical_json(original), "manual return is immutable")
            if returned_worker(original):
                _require(canonical_json(attempt) == canonical_json(original), "interrupted worker return is immutable")
            if stopped_launch(original) and current() and current().generation == 1:
                _require(canonical_json(launch_identity(attempt)) == canonical_json(launch_identity(original)),
                         "stopped launch is immutable, retain the draft and use a new run id")
            if "failed_retention" in original:
                _require(all(original.get(k) == attempt.get(k) for k in (
                    "failed_retention", "status", "superseded_at", "status_note", "exit_code",
                    "final_message_sha256", "task_packet_sha256", "worker_note", "worker_receipt_at",
                    "worker_result_at", "finished_at",
                )), "retained failure changed")
            if "failed_retention" in attempt:
                check_failed_handoff(attempt)
            if "accepted_revision" in original:
                _require(all(original.get(k) == attempt.get(k) for k in
                             ("accepted_revision", "status", "verdict", "task_packet_sha256",
                              "final_message_sha256", "review_packet_sha256", "review_skills_sha256")),
                         "accepted attempt changed")
        if "accepted_revision" in attempt:
            _require(isinstance(attempt["accepted_revision"], str)
                     and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", attempt["accepted_revision"])
                     and attempt.get("status") == "done" and attempt.get("verdict") == "approve",
                     "incomplete workflow acceptance")
        updated[rid] = {**attempt, **{k: raw["runs"][rid][k] for k in _RECEIPT}}
    body = {**view, "runs": updated}
    result = {**raw, _KEY: {"revision": raw.get(_KEY, {}).get("revision", 0) + 1, "state": body}}
    _body(result)
    return result


@contextmanager
def maintenance(project: Project, timeout: float | None = None, *, read_only: bool = False) -> Iterator[None]:
    """Reuse wave admission's lease, or wait briefly behind another admission."""
    owner = _current.get()
    deadline = time.monotonic() + (state._state_lock_timeout_seconds() if timeout is None else timeout)
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(worktree_maintenance_lock(
                    project.root, held=owner.lease if owner else None, create=False, read_only=read_only,
                ))
                break
            except WorktreeMaintenanceBusy as exc:
                if time.monotonic() >= deadline:
                    raise LifecycleError("workflow busy, retry after maintenance") from exc
                time.sleep(0.05)
        yield


def _snapshot(store: Journal, *, expected: os.stat_result | None = None) -> state_index.Snapshot:
    current = state_index.snapshot(store.project) if expected is None else state_index.snapshot(
        store.project, expected=expected,
    )
    with store._transaction(write=False) as db:
        row = state_index._verified_head(db, store.project, allow_protected=True)
        _require(current.digest == row["digest"] and current.version == state_version(store.project),
                 "workflow differs from the confirmed publication")
        _require(set(row["veto"].split(",")) <= {"", "leases", "review_queue", "runtime_writers"},
                 "protected project state, inspect lifecycle status")
    issuance.check_state_anchor(store, current.state)
    return current


def verify_source(store: Journal, raw: dict, op: dict | None, retry: str | None) -> None:
    """An issuance/acceptance may append to, never adopt or drop, the runtime.

    At a lost rename the current file might include the pending append. Undo
    only that append in memory to compare the previous confirmed bytes. The
    issuance and acceptance validators separately check the exact new delta.
    """
    pending = op is not None and op["phase"] == "intent"
    with store._transaction(write=False) as db:
        head = state_index._head(db, store.project, allow_protected=True, confirmed=True)
        _require(head["checkpoint"] is None, "pending state verification or workflow publication")
        if state_index.matches_publication(store.project, head, state_version(store.project)):
            return
        decision = db.execute("SELECT run FROM acceptances WHERE phase='intent'").fetchone()
    prior = dict(raw)
    if pending:
        expected = op["preconditions"]
        rid = expected["delta"]["id"]
        if rid in raw["runs"]:
            prior["runs"] = {k: v for k, v in raw["runs"].items() if k != rid}
            if expected["revision"]:
                prior.update(lifecycle_revision=expected["revision"],
                             lifecycle_transition=expected["previous_transition"])
            else:
                prior.pop("lifecycle_revision", None)
                prior.pop("lifecycle_transition", None)
    elif decision and decision["run"] == retry:
        remaining = {k: v for k, v in raw.get("lifecycle_acceptances", {}).items() if k != retry}
        if remaining:
            prior["lifecycle_acceptances"] = remaining
        else:
            prior.pop("lifecycle_acceptances", None)
    else:
        raise LifecycleError("state version needs verification")
    _require(state_index._fold("", _encoded(prior)) == head["digest"],
             "pending publication differs from confirmed source")


def _intent(head, digest: str) -> str:
    return canonical_json({"runtime": 1, "after": digest,
                           "seal": state_index._digest([head["anchor"], digest])}).decode()


def _recover(store: Journal, *, expected: str | None = None) -> None:
    """Resolve the rename boundary only for the bytes named by the intent."""
    project = store.project
    with store._transaction(write=False) as db:
        head = state_index._head(db, project, allow_protected=True)
        checkpoint = head["checkpoint"]
        if checkpoint is None and expected is None:
            return
        _require(isinstance(checkpoint, str), "workflow intent missing")
        digest = decode_evidence(checkpoint.encode()).get("after")
        _require(isinstance(digest, str) and _intent(head, digest) == checkpoint
                 and (expected is None or expected == digest), "unresolved state verification")
    _sync_directory(state.state_path(project.root).parent)
    after = state_index.snapshot(project)
    _require(after.digest == digest or (expected is None and after.digest == head["digest"]
             and state_index.matches_publication(project, head, after.version)),
             "state differs from both sides of workflow publication, retain all copies")
    project_view(after.state)
    with store._transaction() as db:
        _require(state_index._head(db, project, allow_protected=True) == head, "workflow intent changed")
        state_index.install(db, project, after, epoch=project.epoch, runtime=True)


class _Session:
    def __init__(self, project: Project):
        self.project = project
        self.owner = os.getpid(), threading.get_ident()
        self.writer = None
        self.held = False
        self.grants: set[str] = set()

    def check(self, root: Path) -> None:
        _require(self.owner == (os.getpid(), threading.get_ident()) and root == self.project.root,
                 "foreign workflow session")

    @contextmanager
    def locked(self, root: Path, timeout: float | None = None) -> Iterator[None]:
        self.check(root)
        _require(not self.held, "nested workflow state lock")
        with maintenance(self.project, timeout), issuance.state_lock_v2(self.project):
            self.held = True
            try:
                yield
            finally:
                self.held = False

    @contextmanager
    def run_lock(self, root: Path, path: Path, timeout: float | None) -> Iterator[None]:
        """Verify and review serialize per run. Never hold the state lock over a tool."""
        project = require_producer()
        self.check(root)
        rid = path.parent.name
        _require(path.parent == root / ".ai-task/runs" / rid
                 and path.name in ("verify.lock", "review.lock")
                 and path.parent.resolve() == path.parent, "unexpected runtime lock")
        with self.locked(root):
            raw = _snapshot(Journal(root)).state
            record = _body(raw)["runs"].get(rid)
            _require(record and record.get("run_dir") == path.parent.relative_to(root).as_posix(),
                     "unregistered attempt lock")
            _require(project.generation != 1 or not stopped_launch(record), "stopped launch is immutable")
            packet = Journal(root).resource(raw["runs"][rid]["packet_resource"])
            _require(issuance._identity(path.parent) == packet["identity"]["parent"],
                     "replaced run directory")
            before = _private(path.parent, directory=True)
        with state._lock_file(path, timeout if timeout is not None else state._state_lock_timeout_seconds(),
                              strict=True):
            _require(require_producer() == project and path.parent.resolve() == path.parent
                     and os.path.samestat(before, _private(path.parent, directory=True)),
                     "run directory changed before taking the lock")
            yield

    def read(self, root: Path) -> dict:
        self.check(root)
        if not self.held:
            with self.locked(root):
                return self.read(root)
        return project_view(_snapshot(Journal(root)).state)

    def guard_merge(self, latest: dict, incoming: dict, merged: dict) -> None:
        # A stale full record may supply telemetry, never replace another
        # launch, resurrect a lease or undo a terminal acceptance.
        base = incoming.get(state.STATE_META_BASE_KEY)
        _require(isinstance(base, dict), "missing workflow base")
        for group in ("leases", "runs"):
            for key, old in base.get(group, {}).items():
                current = latest[group].get(key)
                edit = incoming[group].get(key)
                if old in (current, edit) or current == edit:
                    continue
                if group == "leases":
                    _require(merged[group].get(key) == current, "concurrent lease change")
                else:
                    _require(current and edit and all(
                        old.get(k) == current.get(k) or old.get(k) == edit.get(k) or current.get(k) == edit.get(k)
                        for k in ("status", "pid", "verdict", "accepted_revision")
                    ), "concurrent workflow update")

    def publish(self, view: dict) -> None:
        project = require_producer()
        _require(self.held, "workflow write outside state lock")
        store = Journal(project.root)
        prior = _snapshot(store)
        after = _next(prior.state, view, self.grants)
        raw = _encoded(after)
        _require(len(raw) <= WORKTREE_PASS_BYTES, "workflow state exceeds reader limit")
        validate_state_payload(decode_evidence(raw, max_entries=100000))
        digest = state_index._fold("", raw)
        with store._transaction() as db:
            head = state_index._verified_head(db, project, allow_protected=True)
            _require(head["digest"] == prior.digest and state_version(project) == prior.version)
            checkpoint = _intent(head, digest)
            db.execute("UPDATE state_publication SET checkpoint=? WHERE id=1", (checkpoint,))

        def verify() -> None:
            require_producer()
            with store._transaction(write=False) as db:
                row = state_index._head(db, project, allow_protected=True)
                _require(row["checkpoint"] == checkpoint and row["anchor"] == head["anchor"]
                         and state_version(project) == prior.version, "state changed before publication")

        state._write_physical(state.state_path(project.root), after, before_replace=verify)
        _recover(store, expected=digest)


def check_failed_handoff(run: dict) -> None:
    """Only retain an explicit worker result followed by a failed handoff and supersession."""
    from ai_task.run_acceptance import _stamp

    events = run.get("delivery_events", {})
    result = events.get("worker:result", {})
    handoff = events.get("handoff:worker-done", {})
    # worker-event --at accepts a local offset. Coordinator times are UTC.
    try:
        observed = dt.datetime.fromisoformat(result["at"].replace("Z", "+00:00"))
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise LifecycleError("missing worker result time") from exc
    _require(run.get("status") == "superseded" and run.get("in_session") is True
             and type(run.get("exit_code")) is int and run["exit_code"] == 1
             and all(run.get(k) is None for k in ("pid", "sync_controller_pid", "native_resume_controller_pid"))
             and not any(run.get(k) for k in (
                 "verdict", "verdict_at", "accepted_commit", "accepted_revision", "approved_revision",
                 "completed_at", "pending_acceptance", "review_sessions", "review_packet",
                 "verify_status", "verify_checkout_receipt", "retired_at",
             ))
             and run.get("final_message") == f".ai-task/runs/{run['id']}/final.md"
             and isinstance(run.get("status_note"), str) and run["status_note"].strip()
             and (result.get("kind"), result.get("event_id"), result.get("action")) == ("worker", "result", "result")
             and (handoff.get("kind"), handoff.get("event_id"), handoff.get("action"))
             == ("handoff", "worker-done", "observed")
             and result.get("at") == run.get("worker_result_at")
             and handoff.get("at") == run.get("worker_receipt_at")
             and observed.utcoffset() is not None
             and _stamp(run.get("started_at")) <= observed <= _stamp(handoff.get("at"))
             <= _stamp(run.get("finished_at")) <= _stamp(run.get("superseded_at")),
             "expected a superseded in-session failure with worker result and final handoff")


def retain_failed(run_id: str, revision: str, reason: str) -> None:
    """Bind the operator's independently checked tip without changing the prior outcome."""
    from ai_task import run_acceptance, verify

    project = require_producer()
    session = state._workflow.get()
    store = Journal(project.root)
    with session.locked(project.root):
        snapshot = _snapshot(store)
        raw = snapshot.state
        issued = raw["runs"].get(run_id)
        view = project_view(raw)
        _require(issued and issued.get("workflow") and not view["leases"] and not view["review_queue"],
                 "expected an idle issued workflow")
        run = view["runs"][run_id]
        check_failed_handoff(run)
        run_acceptance._validate_artifact_owner(project, raw, issued)
        run_acceptance._host_tree(store, issued)
    # Never wait for Git with the state lock held. Recheck before publication.
    checkout = verify.configured_verify_checkout(project.root, run, project.root / issued["worktree_path"])
    _require(checkout and checkout["revision"] == revision, "expected the exact clean failed checkout")
    with session.locked(project.root):
        _require(_snapshot(store).digest == snapshot.digest, "workflow changed during retention")
        run_acceptance._host_tree(store, issued)
        final = issuance._input(project.root / run["final_message"], WORKTREE_PASS_BYTES)
        _require(final and issuance._hash(final) == run.get("final_message_sha256"), "changed worker final")
        receipt = {"issuance": issued["transition_id"], "checkout": checkout, "reason": reason}
        if "failed_retention" in run:
            _require(run["failed_retention"] == receipt, "different failure retention already recorded")
            return
        run["failed_retention"] = receipt
        session.publish(view)


def return_prepared(run_id: str, manual_receipt: str | None, reason: str, stamp: str) -> None:
    """Release scheduling only. Keep the issuance, original files and every protection."""
    from ai_task import run_acceptance
    from ai_task.quota import release_quota_reservation
    from ai_task.scheduling import worker_ownership_hold

    project = require_producer()
    session = state._workflow.get()
    store = Journal(project.root)
    with session.locked(project.root):
        raw = _snapshot(store).state
        issued = raw["runs"].get(run_id)
        worker = manual_receipt is None
        prepared = issued and issued["status"] == "prepared" and run_id not in raw.get("lifecycle_acceptances", {})
        if worker:
            _require(prepared and issued.get("workflow") is True, "expected an interrupted worker issuance")
        else:
            _require(prepared and not issued.get("workflow") and issued["transition_id"] == manual_receipt,
                     "expected the exact unaccepted manual issuance")
        view = project_view(raw)
        if run_id in _body(raw)["runs"]:
            attempt = view["runs"][run_id]
            _require(attempt == dict(issued, status="superseded", superseded_at=attempt.get("superseded_at"),
                                     status_note=reason), "different handoff already recorded")
            return
        task = issued["task_id"]
        if worker and (hold := worker_ownership_hold(view, task)):
            raise LifecycleError(hold)
        _require(task not in view.get("leases", {}) and run_id not in view.get("review_queue", [])
                 and not view.get("pending_acceptance") and not view.get("pins"), "protected task")
        with store._transaction(write=False) as db:
            _require(not db.execute("SELECT 1 FROM run_pins WHERE run=? OR issuance=?",
                                    (run_id, issued["transition_id"])).fetchone(), "issuance pinned")
        try:
            run_acceptance._validate_artifact_owner(project, raw, issued)
            run_acceptance._host_tree(store, issued)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise LifecycleError("cannot verify prepared issuance, retain the checkout") from exc
        if worker and run_id in view.get("quota_reservations", {}):
            reservation = view["quota_reservations"][run_id]
            _require(isinstance(reservation, dict) and reservation.get("run_id") == run_id
                     and reservation.get("task_id") == task, "conflicting quota reservation")
            release_quota_reservation(view, run_id)
        view["runs"][run_id] = dict(issued, status="superseded", superseded_at=stamp, status_note=reason)
        session.grants.add(run_id)
        try:
            session.publish(view)
        finally:
            session.grants.discard(run_id)


def current() -> Project | None:
    session = state._workflow.get()
    if session is None:
        return None
    session.check(session.project.root)
    return session.project


def require_producer() -> Project:
    project = current()
    session = state._workflow.get()
    _require(project is not None and session.writer is not None, "workflow producer required")
    store = Journal(project.root)
    with store._transaction(write=False) as db:
        _require_open(db)
        _require(store.project == project and writer_barrier._session(db, session.writer)["phase"] == "open",
                 "stale workflow producer")
    return project


@contextmanager
def workflow(project: Project, *, workspace_reader: bool = False) -> Iterator[None]:
    _require(current() is None and working_v2(project)
             and project == resolve_project(project.root, strict_registration=True),
             "expected ordinary v2 project")
    if project.generation != 1:
        with (maintenance(project, read_only=workspace_reader),
              issuance.state_lock_v2(project, read_only=workspace_reader)):
            raw = issuance.read_state_v2(project)
            _require(project.generation == 2 and raw.get("lifecycle_legacy", {}).get("workflow") == "one-way-v1",
                     "working migration not confirmed")
    token = state._workflow.set(_Session(project))
    try:
        yield
    finally:
        state._workflow.reset(token)


@contextmanager
def producer(kind: str) -> Iterator[writer_barrier.Writer]:
    project = current()
    session = state._workflow.get()
    _require(project and kind in ("worker", "publish") and session.writer is None, "expected workflow producer")
    with maintenance(project):
        store = Journal(project.root)
        _require(store.project == project)
        with issuance.state_lock_v2(project):
            _recover(store)
            _snapshot(store)
        lease = writer_barrier.writer_session(store, None, kind)
        session.writer = lease.__enter__()
    try:
        yield session.writer
    finally:
        session.writer = None
        with maintenance(project):
            lease.__exit__(*sys.exc_info())
