"""One bounded pass over an issued generation under an exclusive writer grant."""

from __future__ import annotations

import hashlib
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

from ai_task.generation_files import absent, after_removal, entry
from ai_task.generation_guard import check_retention
from ai_task.generation_pages import read_frame
from ai_task.local_storage import read_local_regular_file
from ai_task.maintenance_budget import bounded_deadline, current_budget
from ai_task.project_mode import LifecycleError, _private, present
from ai_task.publication import _directory, _id, _publish_bytes
from ai_task.resource_journal import canonical_json
from ai_task.run_acceptance import authorize_generation
from ai_task.writer_barrier import Preservation

# Each new leaf requires intent, admission and confirmation. A complete
# handoff also writes the receipt and rechecks authorization once more.
EFFECT_TRANSACTIONS = 3
HANDOFF_TRANSACTIONS = 15
REPORT_TRANSACTIONS = 8


@dataclass(frozen=True)
class Budget:
    deadline: float
    checks: int = 256
    effects: int = 32
    bytes_limit: int = 64 * 1024 * 1024
    frame_bytes_limit: int = 8 * 1024 * 1024
    on_checkpoint: Callable[[dict], None] | None = None

    def __post_init__(self):
        if not math.isfinite(self.deadline) or any(
            type(n) is not int or n <= 0 for n in (self.checks, self.effects, self.bytes_limit, self.frame_bytes_limit)
        ):
            raise LifecycleError("positive generation budgets and finite deadline required")


def _key(op: dict) -> dict:
    return {name: op[name] for name in ("operation_id", "epoch", "revision")}


def _size(record: dict) -> int:
    return record["identity"][4] if len(record["identity"]) == 8 else 0


def _remove(parent: int, name: str, record: dict) -> None:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    identity = record["identity"]
    if _id(info) != identity[:4]:
        raise LifecycleError("generation entry replaced after admission")
    if len(identity) == 4:
        os.rmdir(name, dir_fd=parent)
    else:
        if info.st_nlink != 1 or info.st_ctime_ns != identity[6]:
            raise LifecycleError("generation file changed after admission")
        os.unlink(name, dir_fd=parent)


class _Pass:
    def __init__(self, grant: Preservation, budget: Budget):
        self.grant = grant
        self.store = grant._store
        self.rid = grant._barrier["resource_id"]
        self.budget = budget
        self.deadline = bounded_deadline(min(grant._deadline, budget.deadline))
        self.row = self.store.resource(self.rid)
        self.project = self.store.project
        self.read = 0
        self.frame_bytes = 0
        self.reason = None
        self.authorization = 0
        self.reserve_limited = False

    def _authorize(self):
        meter = current_budget()
        before = meter.remaining("transactions") if meter else 0
        self.grant.require_release(self.store, self.rid)
        if canonical_json(self.store.resource(self.rid)) != canonical_json(self.row):
            raise LifecycleError("generation authority changed")
        authorize_generation(self.store, self.row)
        check_retention(self.store, self.row)
        if meter:
            self.authorization = max(self.authorization, before - meter.remaining("transactions"))

    def _snapshot(self) -> str:
        """Only the isolated profile can attest the whole immutable remainder."""
        attest = getattr(self.grant._lease, "generation_snapshot", None)
        value = attest(self.rid) if callable(attest) else None
        if not isinstance(value, str) or not value.strip() or len(value) > 256:
            raise LifecycleError("unverified generation snapshot")
        return value

    def _unchanged(self):
        if self.cursor["snapshot"] != self._snapshot():
            raise LifecycleError("generation snapshot changed")

    def _start(self):
        self._authorize()
        proof = self.row["identity"]
        self.pages = proof["pages"]
        conditions = {"continuity": self.grant.continuity(), "action": "release-generation",
                      "publication": hashlib.sha256(canonical_json(proof)).hexdigest()}
        oid = self.grant._barrier["operation_id"]
        if oid is None:
            self.op = self.grant.begin(1, epoch=self.row["epoch"], revision=self.row["revision"],
                                       preconditions=conditions)
        else:
            self.op = self.store.operation(oid)
            if canonical_json(self.op["preconditions"]) != canonical_json(conditions):
                raise LifecycleError("generation release intent changed")
        first = {"offset": 0, "digest": self.pages["first"]}
        self.cursor = self.op["cursor"] or {
            "audit": first, "next": first, "pending": None,
            "snapshot": self._snapshot(),
            "checked": 0, "confirmed": 0, "freed": 0, "unknown": 0,
        }
        if self.cursor["pending"] is None or self.cursor.get("reconciling"):
            self._unchanged()
        self.initial = self.cursor.copy()

    def _save(self):
        self.op = self.grant.advance(**_key(self.op), phase="pending", cursor=self.cursor)
        if self.budget.on_checkpoint:
            self.budget.on_checkpoint({key: self.cursor[key] - self.initial[key]
                                       for key in ("checked", "confirmed", "freed")})

    def _fits(self, size: int, *, audit: bool) -> bool:
        # Keep a share for a ready effect and the final durable checkpoint.
        limit = self.budget.bytes_limit
        if audit and self.cursor["pending"] is None and size <= limit // 2:
            limit //= 2
        if self.read + size > limit:
            self.reason = f"next file requires {size} bytes of available generation budget"
            return False
        if time.monotonic() >= self.deadline - 0.05:
            self.reason = "generation checkpoint reserve reached"
            return False
        self.read += size
        return True

    def _debit(self, amount: int) -> bool:
        if self.frame_bytes + amount > self.budget.frame_bytes_limit:
            self.reason = f"pass needs at least {self.frame_bytes + amount} generation frame bytes"
            return False
        self.frame_bytes += amount
        return True

    def _audit(self, fd: int, removed: dict) -> bool:
        cursor = self.cursor
        for _ in range(self.budget.checks):
            if cursor["audit"]["digest"] is None:
                break
            frame = read_frame(fd, cursor["audit"], self.pages["pages_version"], self._debit)
            if frame is None:
                break
            record, position = frame
            if not self._fits(_size(record), audit=True):
                break
            with entry(self.project.root, self.row, record, self.deadline, removed=removed):
                pass
            cursor["audit"] = position
            if cursor["pending"] is None:
                cursor["checked"] += 1
        self._unchanged()
        self._save()
        return cursor["audit"]["digest"] is None

    def _effect(self, fd: int) -> bool:
        cursor = self.cursor
        meter = current_budget()
        if meter:
            reserve = EFFECT_TRANSACTIONS + HANDOFF_TRANSACTIONS + self.authorization + REPORT_TRANSACTIONS
            capacity = meter.journal_capacity(self.project.database)
            if capacity < reserve:
                self.reason = f"maintenance transactions or metadata reserve for {reserve} journal checks"
                # Pause requires two checks, an exit check and two handoff
                # transactions. Never pause across an unresolved intent.
                if cursor["pending"] is not None or capacity < 5 + REPORT_TRANSACTIONS:
                    raise LifecycleError(self.reason)
                self.reserve_limited = True
                return False
        frame = read_frame(fd, cursor["next"], self.pages["pages_version"], self._debit)
        if frame is None:
            return False
        record, position = frame
        size = _size(record)
        pending = {"name": record["name"], "digest": cursor["next"]["digest"]}
        recovering = cursor["pending"] is not None
        if recovering and cursor["pending"] != pending:
            raise LifecycleError("unexpected generation intent")
        # A missing leaf consumes no payload budget. Restoring that budget on
        # every call is necessary to reconcile a large suffix in small passes.
        missing_before = False
        if recovering:
            with entry(self.project.root, self.row, record, self.deadline, recovering=True, recheck=True) as probe:
                missing_before = probe[2]
            if not missing_before:
                self._unchanged()
        if not self._fits(0 if missing_before else size, audit=False):
            return False
        with entry(self.project.root, self.row, record, self.deadline, recovering=recovering) as (parent, name, missing):
            if missing != missing_before:
                raise LifecycleError("generation recovery observation changed")
            # An absence observed before the intent can never become our own
            # effect on retry. Pin and verify the exact target before admission.
            if not recovering:
                cursor["pending"] = pending
                self._save()
            self.grant.require_release(self.store, self.rid)
            if missing:
                # No receipt exists. Count only a verified absence after
                # checking every remaining entry under the original lease.
                if "reconciling" not in cursor:
                    cursor.update(reconciling=True, audit=position, snapshot=self._snapshot())
                if not self._audit(fd, after_removal(record)):
                    return False
                cursor.pop("reconciling")
            else:
                if "reconciling" in cursor:
                    raise LifecycleError("missing generation entry reappeared")
                if time.monotonic() >= self.deadline - 0.05:
                    raise LifecycleError("generation release deadline")
                # The intent commit is an external boundary. Verify the whole
                # chain still names this pinned parent before touching it.
                with entry(self.project.root, self.row, record, self.deadline, recheck=True) as (actual, _, _):
                    if not os.path.samestat(os.fstat(parent), os.fstat(actual)):
                        raise LifecycleError("generation parent moved after admission")
                    admit = getattr(self.grant._lease, "admit_removal", None)
                    if admit is not None:
                        admit(self.rid, record)
                    _remove(parent, name, record)
            os.fsync(parent)
            if not absent(parent, name):
                raise LifecycleError("generation effect not observed")
        cursor.update(pending=None, next=position, snapshot=self._snapshot())
        cursor["confirmed"] += 1
        cursor["freed"] += 0 if missing else size
        cursor["unknown"] += int(missing)
        self._save()
        return True

    def _finish(self):
        if self.cursor["confirmed"] != self.pages["records"] or self.cursor["pending"] is not None:
            raise LifecycleError("incomplete generation cursor")
        target = self.project.root / self.row["path"]
        with _directory(self.project.root, target.parent) as parent:
            if _id(os.fstat(parent)) != self.row["policy"]["parent"] or not absent(parent, target.name):
                raise LifecycleError("generation absence not verified")
        receipt = {
            "operation_id": self.op["operation_id"], "epoch": self.op["epoch"], "resource_id": self.rid,
            "kind": self.row["kind"], "released": True, "owner": self.row["producer"],
            "sha256": self.row["identity"]["sha256"],
            **{name: self.cursor[name] for name in ("confirmed", "freed", "unknown")},
        }
        path = self.project.directory / (self.op["operation_id"] + ".release.json")
        raw = canonical_json(receipt)
        if not present(path) and self.op["phase"] != "confirmed":
            # Never take ownership of an interrupted temporary file. The
            # next attempt uses a new, journaled name and exclusive creation.
            retry = self.cursor.get("receipt_attempts", 0)
            self.cursor["receipt_attempts"] = retry + 1
            self._save()
            _publish_bytes(self.project, path, raw, retry=retry)
        if read_local_regular_file(path, len(raw), expected=_private(path)) != raw:
            raise LifecycleError("generation release receipt changed")
        with _directory(self.project.root, self.project.directory) as directory:
            os.fsync(directory)
        if self.op["phase"] != "confirmed":
            self.op = self.grant.advance(**_key(self.op), phase="confirmed", receipt=receipt)
        self.grant.complete(**_key(self.op), receipt=receipt)

    def run(self) -> dict:
        if time.monotonic() >= self.deadline:
            raise LifecycleError("generation deadline expired")
        self._start()
        cursor = self.cursor
        path = (self.project.directory / self.row["identity"]["manifest"]).with_suffix(".pages")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            fd = stream.fileno()
            if cursor["pending"] is None and cursor["audit"]["digest"] is not None:
                self._audit(fd, {})
            if cursor["pending"] is not None or cursor["audit"]["digest"] is None:
                if cursor["checked"] != self.pages["records"]:
                    raise LifecycleError("incomplete generation audit")
                self._authorize()
                for _ in range(self.budget.effects):
                    if cursor["next"]["digest"] is None or not self._effect(fd):
                        break
        complete = cursor["next"]["digest"] is None
        if complete:
            self._finish()
        elif cursor["pending"] is None:
            self.grant.pause(**_key(self.op))
        return {
            "resource_id": self.rid, **_key(self.op), "complete": complete,
            "cursor": cursor, "bytes_read": self.read, "frame_bytes_read": self.frame_bytes, "reason": self.reason,
            "reserve_limited": self.reserve_limited,
            **{name: cursor[name] - self.initial[name] for name in ("checked", "confirmed", "freed", "unknown")},
        }


def verify_retirement(grant: Preservation) -> None:
    """Recheck the sealed receipt under the outer host fence before freeing the path."""
    attempt = _Pass(grant, Budget(grant._deadline))
    attempt._authorize()
    op = attempt.store.operation(grant._barrier["operation_id"])
    path = attempt.project.directory / (op["operation_id"] + ".release.json")
    receipt = canonical_json(op["receipt"])
    if (op["phase"] != "confirmed" or op["cursor"]["pending"] is not None
            or op["cursor"]["snapshot"] != attempt._snapshot()
            or read_local_regular_file(path, len(receipt), expected=_private(path)) != receipt):
        raise LifecycleError("generation handoff differs from confirmed release")


def release(grant: Preservation, *, budget: Budget) -> dict:
    if not getattr(grant, "generation_release", False):
        raise LifecycleError("generation requires retention preflight")
    try:
        return _Pass(grant, budget).run()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise LifecycleError("generation release interrupted, inspect durable cursor") from exc
