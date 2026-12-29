"""One checked v2 publication. Recovery reads a stable file in fixed-size pages."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass

from ai_task.local_storage import (
    decode_evidence,
    open_local_regular_file,
    read_local_regular_file,
)
from ai_task.maintenance_budget import charge_metadata
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    Project,
    _verified_state,
    ordinary_apfs_device,
    state_version,
    validate_state_payload,
)
from ai_task.resource_journal import Journal, _row, canonical_json

PAGE = 65536
_VETOES = ("leases", "review_queue", "pins", "pending_acceptance")


def _digest(data) -> str:
    return hashlib.sha256(canonical_json(data)).hexdigest()


def _fold(previous: str, data: bytes) -> str:
    for start in range(0, len(data), PAGE):
        previous = hashlib.sha256(previous.encode() + data[start:start + PAGE]).hexdigest()
    return previous


@dataclass(frozen=True)
class Snapshot:
    state: dict
    version: tuple[int, ...]
    digest: str


def snapshot(project: Project, *, expected: os.stat_result | None = None) -> Snapshot:
    """A budgeted reader must pin the file version it charged before reading."""
    version = state_version(project)
    path = project.root / ".ai-task/state.json"
    raw = read_local_regular_file(path, WORKTREE_PASS_BYTES) if expected is None else read_local_regular_file(
        path, WORKTREE_PASS_BYTES, expected=expected,
    )
    state = decode_evidence(raw, max_entries=100000)
    validate_state_payload(state)
    if state_version(project) != version:
        raise LifecycleError("state changed during publication")
    return Snapshot(state, version, _fold("", raw))


def _heads(db: sqlite3.Connection, epoch: int, *, confirmed: bool = False) -> tuple[dict | None, dict | None]:
    latest = db.execute("""SELECT * FROM operations WHERE action='record-run' AND (?=0 OR phase='confirmed')
                          ORDER BY rowid DESC LIMIT 1""", (confirmed,)).fetchone()
    decision = db.execute("""SELECT * FROM acceptances WHERE ?=0 OR phase='confirmed'
                            ORDER BY rowid DESC LIMIT 1""", (confirmed,)).fetchone()
    for row in (latest, decision):
        if row and (row["phase"] != "confirmed" or row["epoch"] != epoch):
            raise LifecycleError("pending or stale state transition")
    return _row(latest) if latest else None, dict(decision) if decision else None


def install(
    db: sqlite3.Connection, project: Project, publication: Snapshot, *, epoch: int,
    issuance: dict | None = None, accepted: str | None = None, runtime: bool = False,
) -> None:
    """Commit this index and the exact operation confirmation together."""
    state = publication.state
    if state_version(project) != publication.version:
        raise LifecycleError("state replaced before confirmation")
    latest, decision = _heads(db, epoch)
    if issuance is not None:
        run = issuance["preconditions"]["delta"]["id"]
        if (canonical_json(issuance) != canonical_json(latest)
                or state["lifecycle_transition"] != issuance["operation_id"]):
            raise LifecycleError("state issuance changed before confirmation")
        db.execute("INSERT INTO state_runs VALUES(?,?,?,NULL)",
                   (run, issuance["operation_id"], _digest([issuance, state["runs"][run]])))
    elif accepted is not None:
        proof = _digest([decision, state["lifecycle_acceptances"][accepted]])
        if (not decision or decision["run"] != accepted
                or db.execute("""UPDATE state_runs SET acceptance=? WHERE run=? AND issuance=?
                              AND acceptance IS NULL""", (proof, accepted, decision["issuance"])).rowcount != 1):
            raise LifecycleError("state decision changed before confirmation")
    elif not runtime and (latest or decision or state["runs"] or "lifecycle_acceptances" in state
          or "lifecycle_transition" in state or "lifecycle_revision" in state):
        raise LifecycleError("expected an empty initial state")
    active = state.get("lifecycle_runtime", {}).get("state", {})
    vetoes = [key for key in _VETOES if state.get(key) or active.get(key)]
    if any(run.get("status") in ("running", "paused", "fixing", "waiting_quota")
           for run in active.get("runs", {}).values()):
        vetoes.append("runtime_writers")
    if project.generation == 2:
        imported = state.get("lifecycle_legacy")
        if (not isinstance(imported, dict) or not isinstance(imported.get("runs"), dict)
                or not isinstance(imported.get("holds"), list)):
            raise LifecycleError("unverified legacy import")
        if ((imported["runs"] or imported["holds"])
                and (project.profiled or imported.get("workflow") != "one-way-v1")):
            vetoes.append("lifecycle_legacy")
    veto = ",".join(vetoes)
    version = canonical_json(publication.version).decode()
    anchor = _digest([latest, decision, epoch, publication.digest, version, veto])
    db.execute("INSERT OR REPLACE INTO state_publication VALUES(1,?,?,?,?,?,NULL)",
               (epoch, version, publication.digest, anchor, veto))


def _check_delta(db: sqlite3.Connection, project: Project, op: dict) -> None:
    from ai_task import issuance as issue

    packet = _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (op["resource_id"],)).fetchone())
    try:
        issue._validate_delta(db, project, packet, op["preconditions"]["delta"])
        issue.validate_step(project, packet, op, "record-run", start=issue._PACKET_REVISION,
                            revision=issue._PACKET_REVISION + 2, receipt=op["receipt"])
    except (AttributeError, KeyError, TypeError) as exc:
        raise LifecycleError("invalid indexed run ownership") from exc


def check_record(db: sqlite3.Connection, project: Project, op: dict, decision: dict | None) -> None:
    """Verify one historical run and its optional decision during an inventory."""
    from ai_task.run_acceptance import _decision

    _check_delta(db, project, op)
    proof = db.execute("SELECT * FROM state_runs WHERE issuance=?", (op["operation_id"],)).fetchone()
    run = _record(op)
    if (not proof or op["phase"] != "confirmed" or run["id"] != proof["run"]
            or run["packet_resource"] != op["resource_id"] or proof["proof"] != _digest([op, run])
            or (decision is None) != (proof["acceptance"] is None)):
        raise LifecycleError("state differs from indexed issuance")
    if decision and (decision["issuance"] != op["operation_id"] or decision["phase"] != "confirmed"
                     or decision["run"] != run["id"] or decision["epoch"] != project.epoch
                     or proof["acceptance"] != _digest([decision, _decision(decision)])):
        raise LifecycleError("state differs from indexed decision")


def _record(op: dict) -> dict:
    try:
        expected = op["preconditions"]
        return {**expected["delta"], "transition_id": op["operation_id"], "revision": expected["next_revision"]}
    except (KeyError, TypeError) as exc:
        raise LifecycleError("malformed indexed issuance") from exc


def _head(db: sqlite3.Connection, project: Project, *, allow_protected: bool = False,
          confirmed: bool = False) -> sqlite3.Row:
    row = db.execute("SELECT * FROM state_publication WHERE id=1").fetchone()
    latest, decision = _heads(db, project.epoch, confirmed=confirmed)
    if (not row or row["epoch"] != project.epoch
            or row["anchor"] != _digest([latest, decision, project.epoch, row["digest"], row["version"], row["veto"]])):
        raise LifecycleError("state index differs from confirmed transitions")
    if row["veto"] and not allow_protected:
        raise LifecycleError("protected state: " + row["veto"])
    if latest:
        accepted = db.execute("SELECT * FROM acceptances WHERE issuance=? AND (?=0 OR phase='confirmed')",
                              (latest["operation_id"], confirmed)).fetchone()
        check_record(db, project, latest, dict(accepted) if accepted else None)
    return row


def matches_publication(project: Project, row: sqlite3.Row, version: tuple[int, ...]) -> bool:
    if row["version"] == canonical_json(version).decode():
        return True
    if ordinary_apfs_device(project) != version[0]:
        return False
    saved = json.loads(row["version"])
    if (not isinstance(saved, list) or not saved or type(saved[0]) is not int or saved[0] <= 0
            or row["version"] != canonical_json((saved[0], *version[1:])).decode()):
        return False
    # The read-only path must also work with a protected review queue. Never
    # re-anchor or clear a checkpoint. Verify every byte against the old digest.
    current = snapshot(project)
    return current.version == version and current.digest == row["digest"]


def _verified_head(db: sqlite3.Connection, project: Project, *, allow_protected: bool = False) -> sqlite3.Row:
    row = _head(db, project, allow_protected=allow_protected)
    version = state_version(project)
    if row["checkpoint"] is not None or not matches_publication(project, row, version):
        raise LifecycleError("state version needs verification")
    if not allow_protected:
        _verified_state.set((project, version))
    return row


def verify(db: sqlite3.Connection, project: Project) -> str:
    return _verified_head(db, project)["digest"]


def _reader(store: Journal) -> Journal:
    if store.indexed:
        return store
    reader = Journal(store.source, timeout=store.timeout, indexed=True)
    if reader.project != store.project:
        raise LifecycleError("stale project binding")
    return reader


def check(store: Journal, *, allow_protected: bool = False) -> list[str]:
    """Read only, under the caller's state lock, including the final clean check."""
    with _reader(store)._transaction(write=False) as db:
        row = _verified_head(db, store.project, allow_protected=allow_protected)
        return row["veto"].split(",") if row["veto"] else []


def recheck(store: Journal, *, max_bytes: int = PAGE) -> int:
    """Re-establish byte equality with a confirmed publication. Never adopt new bytes."""
    store = _reader(store)
    project = store.project
    with store._transaction(write=False) as db:
        head = _head(db, project)
        version = state_version(project)
        encoded = canonical_json(version).decode()
        if head["version"] == encoded and head["checkpoint"] is None:
            return 0
    size = version[-1]
    if size != json.loads(head["version"])[-1]:
        raise LifecycleError("state size differs from confirmed publication")
    offset, previous = 0, ""
    if head["checkpoint"] is not None:
        saved = decode_evidence(head["checkpoint"].encode())
        if "runtime" in saved:
            raise LifecycleError("pending workflow publication")
        if saved.get("version") == encoded:
            offset, previous = saved.get("offset"), saved.get("previous")
            if (type(offset) is not int or not 0 < offset < size or offset % PAGE
                    or not isinstance(previous, str) or len(previous) != 64
                    or saved.get("seal") != _digest([head["anchor"], encoded, offset, previous])):
                raise LifecycleError("invalid state verification checkpoint")
    remaining = size - offset
    if type(max_bytes) is not int or max_bytes < min(PAGE, remaining):
        raise LifecycleError(f"next state verification needs {min(PAGE, remaining)} bytes")
    amount = remaining if remaining <= max_bytes else max_bytes // PAGE * PAGE
    charge_metadata(amount)
    with open_local_regular_file(project.root / ".ai-task/state.json") as stream:
        stream.seek(offset)
        data = stream.read(amount)
    if len(data) != amount:
        raise LifecycleError("incomplete state verification read")
    offset += amount
    previous = _fold(previous, data)
    with store._transaction(revalidating=True, coordination=True) as db:
        if _head(db, project) != head or state_version(project) != version:
            raise LifecycleError("state changed during verification")
        if offset == size:
            if previous != head["digest"]:
                raise LifecycleError("state bytes differ from confirmed publication")
            anchor = _digest([*_heads(db, project.epoch), project.epoch, previous, encoded, head["veto"]])
            db.execute("UPDATE state_publication SET version=?,anchor=?,checkpoint=NULL", (encoded, anchor))
        else:
            checkpoint = {"version": encoded, "offset": offset, "previous": previous,
                          "seal": _digest([head["anchor"], encoded, offset, previous])}
            db.execute("UPDATE state_publication SET checkpoint=?", (canonical_json(checkpoint).decode(),))
    return amount


def projection(store: Journal, owner: str) -> dict:
    """Reconstruct only one accepted run, using proofs captured after full validation."""
    from ai_task.run_acceptance import _decision

    with _reader(store)._transaction(write=False) as db:
        digest = verify(db, store.project)
        row = db.execute("SELECT * FROM acceptances WHERE run=?", (owner,)).fetchone()
        if not row or db.execute("SELECT 1 FROM run_pins WHERE run=?", (owner,)).fetchone():
            raise LifecycleError("missing acceptance, conflicting owner or pinned run")
        op = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (row["issuance"],)).fetchone())
        check_record(db, store.project, op, dict(row))
    return {"runs": {owner: _record(op)}, "lifecycle_acceptances": {owner: _decision(row)}, "state_digest": digest}
