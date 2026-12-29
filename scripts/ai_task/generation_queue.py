"""Fair, bounded selection. A ticket never confers authority over the named path."""

from __future__ import annotations

import sqlite3

from ai_task.project_mode import LifecycleError
from ai_task.resource_journal import Journal, _number
from ai_task.writer_barrier import _check_time

_OTHER = {"artifact": "project-output", "project-output": "artifact"}


def _tick(db: sqlite3.Connection) -> int:
    stamp = db.execute("SELECT tick FROM generation_clock WHERE id=1").fetchone()
    if not stamp or type(stamp[0]) is not int or not 0 <= stamp[0] < 2**63 - 1:
        raise LifecycleError("invalid generation clock")
    db.execute("UPDATE generation_clock SET tick=tick+1 WHERE id=1")
    return stamp[0] + 1


def enqueue(db: sqlite3.Connection, rid: str, kind: str, producer: str) -> None:
    ticket = _tick(db)
    db.execute("INSERT INTO generation_queue VALUES(?,?,?,?,NULL)", (rid, kind, producer, ticket))
    db.execute("INSERT INTO generation_owners VALUES(?,?,?) ON CONFLICT(kind,producer) DO NOTHING",
               (kind, producer, ticket))


def _drop_empty(db: sqlite3.Connection, kind: str, producer: str) -> None:
    db.execute("""DELETE FROM generation_owners WHERE kind=? AND producer=? AND NOT EXISTS
               (SELECT 1 FROM generation_queue WHERE kind=? AND producer=? AND blocked IS NULL)""",
               (kind, producer, kind, producer))


def retire(db: sqlite3.Connection, rid: str, kind: str, producer: str) -> None:
    if db.execute("DELETE FROM generation_queue WHERE resource_id=? AND kind=? AND producer=?",
                  (rid, kind, producer)).rowcount != 1:
        raise LifecycleError("missing generation queue owner")
    _drop_empty(db, kind, producer)


def head(store: Journal, *, deadline: float) -> int:
    _check_time(deadline)
    with store._transaction(write=False, deadline=deadline) as db:
        return db.execute("SELECT tick FROM generation_clock WHERE id=1").fetchone()[0]


def _eligible(db: sqlite3.Connection, first: str, ceiling: int, outputs_only: bool):
    # Filter protected generations before rotating an owner. The release guard
    # still validates the current policy and every witness after selection.
    return db.execute("""SELECT q.producer, q.resource_id, q.kind FROM generation_queue q
                JOIN resources r USING(resource_id) JOIN generation_owners o
                ON o.kind=q.kind AND o.producer=q.producer
                WHERE o.ticket<=? AND q.ticket<=? AND q.blocked IS NULL
                AND (?=0 OR q.kind='project-output')
                AND NOT EXISTS (SELECT 1 FROM output_heads WHERE current=q.resource_id OR pending=q.resource_id)
                AND json_extract(r.policy, '$.reproducible')=1
                AND COALESCE(json_array_length(r.policy,'$.protected_evidence'),0)=0
                AND ((q.kind='project-output' AND (json_extract(r.policy,'$.keep')=1 OR (
                    SELECT COUNT(*) FROM resources newer WHERE newer.producer=q.producer
                    AND newer.kind=q.kind AND newer.status='live' AND newer.generation>r.generation
                    AND json_extract(newer.policy,'$.name')=json_extract(r.policy,'$.name')
                ) >= json_extract(r.policy,'$.keep'))) OR (q.kind='artifact' AND EXISTS (
                    SELECT 1 FROM acceptances a WHERE a.run=q.producer AND a.phase='confirmed'
                    AND COALESCE(julianday(a.completed_at),0) + 1 <= julianday('now')
                    AND COALESCE(julianday(json_extract(r.policy,'$.expires_at')),0) <= julianday('now')
                    AND NOT EXISTS (SELECT 1 FROM run_pins WHERE run=a.run))))
                ORDER BY (q.kind=?) DESC, o.ticket, q.ticket LIMIT 1""", (ceiling, ceiling, int(outputs_only), first)).fetchone()


def take(store: Journal, *, ceiling: int, deadline: float, eligible_only: bool = False,
         outputs_only: bool = False) -> dict | None:
    """One indexed turn per owner per sweep, including suspended continuations."""
    _number(ceiling, 0)
    _check_time(deadline)
    with store._transaction(deadline=deadline) as db:
        tick, first = db.execute("SELECT tick,next_kind FROM generation_clock WHERE id=1").fetchone()
        if first not in _OTHER or tick < ceiling:
            raise LifecycleError("invalid generation sweep")
        if eligible_only or outputs_only:
            row = _eligible(db, first, ceiling, outputs_only)
            if row is None:
                return None
            name, rid, kind = row
        else:
            for kind in (first, _OTHER[first]):
                owner = db.execute("""SELECT producer FROM generation_owners
                                   WHERE kind=? AND ticket<=? ORDER BY ticket LIMIT 1""", (kind, ceiling)).fetchone()
                if owner:
                    break
            else:
                return None
            name = owner[0]
            entry = db.execute("""SELECT resource_id FROM generation_queue WHERE kind=? AND producer=?
                               AND blocked IS NULL ORDER BY ticket LIMIT 1""", (kind, name)).fetchone()
            if entry is None:
                raise LifecycleError("empty generation turn")
            rid = entry[0]
        new = _tick(db)
        db.execute("UPDATE generation_clock SET next_kind=? WHERE id=1", (_OTHER[kind],))
        db.execute("UPDATE generation_owners SET ticket=? WHERE kind=? AND producer=?", (new, kind, name))
        db.execute("UPDATE generation_queue SET ticket=? WHERE resource_id=?", (new, rid))
        return {"resource_id": rid, "ticket": new, "kind": kind, "producer": name}


def block(store: Journal, turn: dict, reason: str, *, deadline: float) -> None:
    """A rejected preflight is retried only after explicit inspection."""
    if not reason:
        raise LifecycleError("missing generation blocker")
    with store._transaction(deadline=deadline) as db:
        if db.execute("""UPDATE generation_queue SET blocked=:reason WHERE resource_id=:resource_id
                      AND ticket=:ticket AND kind=:kind AND producer=:producer AND blocked IS NULL""",
                      dict(turn, reason=reason[:512])).rowcount != 1:
            raise LifecycleError("superseded generation turn")
        _drop_empty(db, turn["kind"], turn["producer"])


def retry(store: Journal, rid: str, *, deadline: float) -> None:
    with store._transaction(deadline=deadline) as db:
        row = db.execute("SELECT kind,producer FROM generation_queue WHERE resource_id=? AND blocked IS NOT NULL",
                         (rid,)).fetchone()
        if row is None:
            raise LifecycleError("no suspended generation")
        retire(db, rid, *row)
        enqueue(db, rid, *row)


def release_turn(store: Journal, rid: str, *, budget, held=None) -> dict:
    """Preflight without stopping the project. Recheck all witnesses inside the grant."""
    from ai_task.generation_release import release
    from ai_task.maintenance_budget import maintenance_budget
    from ai_task.writer_barrier import seal_for_preservation

    with maintenance_budget(deadline=budget.deadline) as meter:
        try:
            op = store.find_operation(rid, "preserve", 1)
            args = {k: op[k] for k in ("operation_id", "epoch", "revision")} if op else {}
            with seal_for_preservation(
                store, rid, deadline=meter.deadline, generation_release=True, held=held, **args,
            ) as grant:
                result = release(grant, budget=budget)
        except (ValueError, LifecycleError) as exc:
            if meter.exhausted:
                raise LifecycleError(meter.exhausted) from exc
            raise
        return dict(result, usage=meter.usage())
