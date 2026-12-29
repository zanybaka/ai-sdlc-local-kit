"""One read-only reconciliation under the caller's maintenance lock.

A directory mtime cannot prove that a descendant stayed unchanged across
calls. Never resume from an old audit cursor. A partial observation gives
only a lower bound. Release queues have their own authenticated continuations.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import stat
import unicodedata
from collections import Counter
from contextlib import nullcontext
from pathlib import Path

from ai_task import issuance, state_index, tree_archive, writer_barrier
from ai_task.artifacts import _timestamp
from ai_task.generation_files import _verify_file
from ai_task.generation_guard import _keep_ignored, _published
from ai_task.generation_pages import read_frame, version
from ai_task.local_storage import (
    _DATALESS,
    decode_evidence,
    linked_worktree_registration,
    open_local_regular_file,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.maintenance_budget import (
    BudgetExceeded,
    charge_metadata,
    maintenance_budget,
)
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    _identity,
    _private,
    ordinary_waves,
    present,
)
from ai_task.project_outputs import _config, _outputs, _read_companion_receipt
from ai_task.publication import (
    _directory,
    _id,
    _relative,
    _retained_files,
)
from ai_task.resource_journal import Journal, _row, canonical_json
from ai_task.run_acceptance import _stamp, check_host_receipt
from ai_task.worktree_lock import worktree_maintenance_lock
from ai_task.writer_barrier import _check_operation

_ERRORS = (LifecycleError, OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RecursionError)
_SUMMARY_LIMIT = 32
_APP_FILES = {
    "config.toml", "policy-hashes.json", "state.json", "state.lock",
    "inbox.jsonl", "decisions.jsonl", "engagement.json",
}
_APP_DIRS = {"docs", "scripts", "policies", "runs", "worktrees", "lifecycle", "packets", "reports", "cleanup"}


def _require(ok, reason):
    if not ok:
        raise LifecycleError(reason)


def _version(info: os.stat_result) -> tuple:
    return (*version(info), info.st_mode, info.st_nlink)


def _canonical(name):
    return unicodedata.normalize("NFD", name).casefold()


def finished_writers(store, *, deadline, inventory_only=False, external_only=False):
    """Return whether a reused PID restricts this window to retention only."""
    from ai_task import wave_retirement

    reused = False
    groups = writer_barrier._external_groups(store, deadline, None)
    # One process can register both a worker and its Git commands. Match the
    # entire recorded identity, never just the PID or a different incarnation.
    owners = Counter(w.owner for w, _ in groups if w.kind == "worker") if external_only else {}
    for writer, children in groups:
        if wave_retirement._finished(writer, children, project=store.project, external_only=external_only,
                                     paired_worker=owners.get(writer.owner) == 1,
                                     inventory_deadline=deadline if inventory_only else None):
            reused = True
    return reused


def validate_queue(db: sqlite3.Connection, *, ordinary=False) -> None:
    """Check both directions before selection and again during the final inventory.

    An owner's ticket can outlive the generation that earned it. Only a
    surviving ticket with the same number must point to the same owner.
    """
    close = db.execute("SELECT next_kind,last_owner FROM close_clock WHERE id=1").fetchone()
    _require(close and close[0] in ("worktree", "generation") and type(close[1]) is int
             and (close[1] == 0 or db.execute(
                 "SELECT 1 FROM acceptances WHERE rowid=? AND phase='confirmed'", (close[1],),
             ).fetchone() or (ordinary and db.execute(
                 "SELECT 1 FROM resources WHERE rowid=? AND kind='worktree' AND json_extract(policy,'$.workflow')=1",
                 (close[1],),
             ).fetchone())), "invalid close clock")
    clock = db.execute("SELECT tick,next_kind FROM generation_clock WHERE id=1").fetchone()
    _require(clock and clock[1] in ("artifact", "project-output") and type(clock[0]) is int
             and 0 <= clock[0] < 2**63 - 1, "invalid generation clock")
    _require(not db.execute("""
        SELECT 1 FROM generation_queue q LEFT JOIN resources r USING(resource_id)
        LEFT JOIN generation_owners o ON o.kind=q.kind AND o.producer=q.producer
        WHERE r.resource_id IS NULL OR r.status!='live' OR q.kind NOT IN ('artifact','project-output')
           OR r.producer!=q.producer OR r.kind!=q.kind OR (q.blocked IS NULL AND o.ticket IS NULL)
           OR typeof(q.ticket)!='integer' OR q.ticket NOT BETWEEN 1 AND ? LIMIT 1
    """, (clock[0],)).fetchone(), "invalid generation queue binding or ticket")
    _require(not db.execute("""
        SELECT 1 FROM generation_owners o LEFT JOIN generation_queue q USING(ticket)
        WHERE typeof(o.ticket)!='integer' OR o.ticket NOT BETWEEN 1 AND ?
           OR q.kind!=o.kind OR q.producer!=o.producer OR NOT EXISTS (
              SELECT 1 FROM generation_queue g WHERE g.kind=o.kind AND g.producer=o.producer
              AND g.blocked IS NULL) LIMIT 1
    """, (clock[0],)).fetchone(), "invalid generation owner or ticket")
    _require(not db.execute("""
        SELECT 1 FROM resources r WHERE status!='released' AND status='live'
          AND kind IN ('artifact','project-output')
          AND NOT EXISTS (SELECT 1 FROM generation_queue WHERE resource_id=r.resource_id) LIMIT 1
    """).fetchone(), "missing generation queue entry")


class _Inventory:
    def __init__(self, store, meter, max_entries, max_bytes):
        self.store = store
        self.project = store.project
        self.root = self.project.root
        self.app = self.root / ".ai-task"
        self.lifecycle = self.project.directory
        self.meter = meter
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self.entries = self.size = self.retained = self.eligible = 0
        self.worktrees = []
        self.worker_trees = []
        self.live_workers = set()
        self.retained_workers = set()
        self.launch_preview = None
        self.launch_holds = {}
        self.reworks = {}
        self.external = {}
        self.adopting = None
        self.frozen = set()
        self.baseline = {}
        self.link_request = self.link_plan = None
        self.finalized = set()
        self.branch_recovery = False
        self.branch_intent = None
        self.branch_decisions = {}
        self.retired_branches = {}
        self.archive_recovery = False
        self.archive_intent = None
        self.retired_archives = {}
        self.archive_decisions = {}
        self.creation_pids = {}
        self.reviewed = set()
        self.candidates = []
        self.worker_after = None
        self.rechecks = {}
        self.checkout_holds = {}
        self.held = []
        self.omitted = 0
        self.problems = {}
        self.legacy_output_retirement = {}
        self.history_review = None
        self.versions = {}
        self.generation_files = {}
        self.known = {self.project.database, self.lifecycle / "current.json"}
        self.branches = {}
        self.admins = {}
        self.heads = {}
        self.rows = {}
        self.operations = {}
        self.accepted = {}
        self.host_runs = set()
        self.pins = {}
        self.queue = {}
        self.blocked = {}
        self.issuances = {}
        self.paused = {}
        self.idle = False

    def problem(self, reason, status="inspection_required"):
        self.problems.setdefault(status, []).append(reason)

    def hold(self, path, kind, reason):
        """Bound the operator summary even when a large queue has no release grant."""
        if self.project.profiled:
            return
        if len(self.held) >= _SUMMARY_LIMIT:
            self.omitted += 1
            return
        self.held.append({"path": path, "kind": kind, "reason": reason})

    def checkout_report(self):
        if not self.checkout_holds:
            return {}
        holds = list(self.checkout_holds.values())
        return {"checkout_holds": holds[:_SUMMARY_LIMIT], "checkout_holds_omitted": max(0, len(holds) - _SUMMARY_LIMIT)}

    def retention_reason(self, row):
        rid, run = row["resource_id"], row["producer"]
        if details := self.checkout_holds.get(rid):
            return ". ".join([*details["reasons"], details["next_action"]])
        if rid in self.frozen:
            return "historical checkout, excluded from release"
        if rid in self.external:
            return "external reserve, pin retained" if run in self.pins else "external reserve, branch retained"
        if rid in self.paused:
            return "release paused"
        if rid in self.blocked:
            return "release blocked, inspect evidence"
        if row["kind"] == "project-output":
            policy = row["policy"]
            if self.heads[policy["name"]]["current"] == rid:
                return "current generation"
            if policy["protected_evidence"]:
                return "protected evidence"
            if policy.get("reproducible") is not True:
                return "reproduction not confirmed"
            return "generation retained by policy"
        if row["kind"] in ("packet", "log"):
            return "run evidence"
        if run in self.host_runs:
            return "host acceptance does not revoke write access"
        if run in self.pins:
            return "pinned run"
        if row["policy"].get("workflow") is True:
            return "worker or Git write access not independently revoked"
        if run not in self.accepted:
            return "run not accepted"
        return "retention conditions not met"

    def report(self):
        complete = not self.problems
        if self.eligible:
            self.problem("eligible resources remain", "eligible_residue")
        order = ("ownership_barrier", "eligible_residue", "unregistered_producer_output",
                 "inspection_required", "unresolved_lower_bound")
        return {
            "status": next((key for key in order if key in self.problems), "clean"),
            "complete": complete, "lower_bound": not complete, "eligible_leftovers": self.eligible,
            **({"retired_branches": len(self.retired_branches)} if self.retired_branches and complete else {}),
            **({"retired_archives": len(self.retired_archives)} if self.retired_archives and complete else {}),
            **({"external_worktrees": len(self.external) - len(self.finalized),
                "finalized_worktrees": len(self.finalized)} if self.external and complete else {}),
            **({"retained_history": {"trees": len(self.frozen), "missing": self.baseline["missing"],
                                   "present": self.baseline["present"],
                                   "legacy_missing": len(self.baseline["missing_links"])}} if self.frozen else {}),
            "eligible_worktrees": self.worktrees, "retained": self.retained, **self.rechecks,
            **({"legacy_output_retirement": self.legacy_output_retirement} if self.legacy_output_retirement else {}),
            **self.checkout_report(),
            **({"held_resources": self.held, "held_omitted": self.omitted} if self.held else {}),
            "blocked_resources": sorted(self.blocked.keys() | {
                rid for rid, item in self.queue.items() if item["blocked"] is not None
            }),
            **({"history_review": self.history_review.report}
               if self.history_review and self.history_review.report else {}),
            "checked_entries": self.entries, "checked_bytes": self.size,
            "reasons": [reason for key in order for reason in self.problems.get(key, ())],
        }

    def debit(self):
        self.meter.check()
        if self.entries >= self.max_entries:
            raise BudgetExceeded(f"inventory entry limit {self.max_entries}, need at least {self.entries + 1}")
        self.entries += 1

    def payload(self, size):
        if self.size + size > self.max_bytes:
            raise BudgetExceeded(f"inventory byte limit {self.max_bytes}, need at least {self.size + size}")
        self.size += size

    def watch(self, path):
        self.meter.check()
        info = require_local_metadata(path)
        version = _version(info)
        _require(self.versions.setdefault(path, version) == version, "inventory changed")
        return info

    def children(self, directory):
        self.watch(directory)
        with _directory(self.root, directory) as fd, os.scandir(fd) as entries:
            for entry in entries:
                self.debit()
                path = directory / entry.name
                info = self.watch(path)
                _require(entry.inode() == info.st_ino and info.st_dev == os.fstat(fd).st_dev
                         and (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)),
                         "unsafe inventory entry")
                yield path, info
        self.watch(directory)

    def journal(self):
        """Read a bounded snapshot. No Git or filesystem traversal in the transaction."""
        with self.store._transaction(write=False, deadline=self.meter.deadline) as db:
            try:
                validate_queue(db, ordinary=not self.project.profiled)
                if not self.project.profiled:
                    prior = db.execute("""SELECT r.resource_id FROM resources r JOIN close_clock c
                                          ON c.last_owner=r.rowid WHERE c.id=1 AND r.kind='worktree'""").fetchone()
                    self.worker_after = prior[0] if prior else None
            except LifecycleError as exc:
                self.problem(str(exc))
            barrier = db.execute("SELECT resource_id, phase, reason FROM writer_barrier WHERE phase!='open'").fetchone()
            if barrier:
                reason = barrier["reason"] or "inspect interrupted operation"
                self.problem(f"{barrier['resource_id']}: writer barrier {barrier['phase']}: {reason}")
            if not self.idle and db.execute(
                "SELECT 1 FROM writer_sessions WHERE phase NOT IN ('closed','stopped') LIMIT 1"
            ).fetchone():
                self.problem("unconfirmed writers")
            for table, key, target in (
                ("resources", "resource_id", self.rows),
                ("output_heads", "name", self.heads),
                ("acceptances", "run", self.accepted),
                ("run_pins", "run", self.pins),
                ("generation_queue", "resource_id", self.queue),
                ("close_blocked", "resource_id", self.blocked),
            ):
                order = " ORDER BY rowid" if table == "resources" else ""
                # The table tuple and both SQLite ordering clauses are literals.
                # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
                for row in db.execute(f"SELECT * FROM {table}{order}"):
                    self.debit()
                    target[row[key]] = _row(row) if table == "resources" else dict(row)
            plans = {}
            pauses = {}
            for entry in db.execute("SELECT operation_id,digest FROM paused_preservations"):
                self.debit()
                pauses[entry["operation_id"]] = entry["digest"]
            for raw in db.execute("SELECT * FROM operations"):
                self.debit()
                op = _row(raw)
                self.operations[op["resource_id"], op["action"], op["version"]] = op
                if op["action"] == "finalize-worktrees":
                    _require(op["version"] == 1 and op["phase"] == "confirmed", "invalid finalization")
                    self.finalized.add(op["resource_id"])
                if op["operation_id"] in pauses:
                    row = self.rows[op["resource_id"]]
                    _check_operation({
                        "operation_id": op["operation_id"], "resource_id": row["resource_id"],
                        "epoch": self.project.epoch, "resource_revision": row["revision"],
                        "operation_revision": op["revision"], "operation_hash": pauses.pop(op["operation_id"]),
                    }, op)
                    _require(op["phase"] == "pending" and op["version"] == 1
                             and row["status"] == "live" and row["kind"] in ("artifact", "project-output")
                             and op["cursor"]["pending"] is None
                             and op["preconditions"]["action"] == "release-generation"
                             and op["preconditions"]["publication"] == issuance._digest(row["identity"]),
                             "invalid generation pause")
                    self.paused[row["resource_id"]] = op["cursor"]
                elif op["action"] in ("retire-archives", "retire-branches"):
                    continue  # Checked as complete groups below.
                elif op["phase"] not in ("confirmed", "cancelled"):
                    self.problem(f"unfinished {op['action']} {op['operation_id']}")
                elif op["action"] == "record-run":
                    run = op["preconditions"]["delta"]["id"]
                    _require(run not in self.issuances, "duplicate run issuance")
                    state_index.check_record(db, self.project, op, self.accepted.get(run))
                    self.issuances[run] = op["operation_id"]
                    plans[run] = self.rows[op["resource_id"]]["policy"]["plan"]
            if db.execute("SELECT count(*) FROM state_runs").fetchone()[0] != len(self.issuances):
                self.problem("orphaned state run index")
            if pauses:
                self.problem("orphaned generation pause")
            for row in db.execute("SELECT * FROM plans"):
                self.debit()
                if row["dry_run"] not in (0, 1) or dict(row, dry_run=bool(row["dry_run"])) != plans.pop(row["run"], None):
                    self.problem("plan differs from confirmed issuance")
            if plans:
                self.problem("missing run plan")
        from ai_task import archive_retirement

        self.archive_decisions, self.retired_archives, self.archive_intent = archive_retirement.history(
            self.project, self.operations.values(), recovery=self.archive_recovery)
        self.branch_decisions, self.retired_branches, self.branch_intent = archive_retirement.history(
            self.project, self.operations.values(), recovery=self.branch_recovery, action="retire-branches")
        if self.retired_branches:
            from ai_task import branch_retirement

            branch_retirement.validate(self)
        for rid in self.retired_archives:
            _require(rid not in self.finalized and self.rows[rid]["status"] == "released"
                     and self.rows[rid]["kind"] == "worktree" and (rid, "preserve", 1) in self.operations,
                     "unmatched archive retirement")
        for item in (*self.accepted.values(), *self.pins.values()):
            if self.issuances.get(item["run"]) != item["issuance"]:
                self.problem("conflicting acceptance or pin")
        for item in self.accepted.values():
            if item["phase"] != "confirmed":
                self.problem("acceptance pending")
            elif item["transition_id"][12:13] == "5":
                self.host_runs.add(item["run"])
        for rid, item in self.blocked.items():
            self.problem(f"{rid} requires retry: {item['reason']}")
        for rid, item in self.queue.items():
            if item["blocked"] is not None:
                self.problem(f"{rid} requires retry: {item['blocked']}")

    def resource(self, resource_id):
        return self.rows[resource_id]

    def find_operation(self, resource_id, action, version):
        # Reuse the producer's validator without reopening SQLite for every packet.
        return self.operations.get((resource_id, action, version))

    def git(self):
        from ai_task import profile_cli, profile_commands, profile_queries

        raw = profile_queries.output_refs(self.root, deadline=self.meter.deadline)
        if raw is not None:
            charge_metadata(len(raw))
            expected = {(1, "out/v1"), (2, "out/v2")}
            access = profile_commands._current.get()
            if type(access) is profile_commands._Access and access.coordinator.output_queue:
                owner = access.coordinator
                _require(owner.active is access and owner.initial == self.project and owner.root == self.root
                         and owner.queue_close(access.request), "unbound output queue inventory")
                expected = {(int(argv[13]), argv[5]) for argv in profile_cli.QUEUE_OUTPUTS}
            # The fixed owner query can prove absence only. Even one ref
            # conflicts with a fresh project that issued no worktrees.
            _require(self.project.profiled and self.project.common == self.root / ".git"
                     and self.project.generation == self.project.epoch == 1 and not self.issuances
                     and len(self.rows) == len(expected)
                     and all(r["kind"] == "project-output" for r in self.rows.values())
                     and {(r["generation"], r["path"]) for r in self.rows.values()} == expected,
                     "unexpected installed project outputs")
            _require(not raw, "unexpected Git refs in output profile")
            return raw
        if not self.project.common:
            return b""
        raw = tree_archive.git(self.root, "for-each-ref", f"--count={self.max_entries + 1}",
                               "--format=%(refname) %(objectname) %(symref)", "refs/ai-task",
                               "refs/heads/ai-task", deadline=self.meter.deadline)
        charge_metadata(len(raw))
        return raw

    def refs(self, raw):
        if self.retired_archives:
            from ai_task.archive_retirement import check_objects

            check_objects(self.root, self.retired_archives.values(), self.meter.deadline)
        if self.retired_branches:
            from ai_task import branch_retirement

            branch_retirement.expected(self, raw)
        seen = set()
        for line in raw.splitlines():
            self.debit()
            ref, oid, link = line.decode().split(" ")
            if (self.history_review and not link and ref not in self.branches
                    and self.history_review.historical_ref(ref, oid)):
                seen.add(ref)
                continue
            if self.adopting and not link and ref not in self.branches:
                from ai_task.history_review import _REF

                _require(_REF.fullmatch(ref), "unsupported historical ref")
                self.baseline["refs"][ref] = oid
                self.branches[ref] = oid
            if link or ref not in self.branches or self.branches[ref] not in (None, oid):
                self.problem("unknown or conflicting Git ref")
            seen.add(ref)
        if self.branches.keys() - seen:
            self.problem("missing Git ref")
        common = self.project.common
        if not common:
            return
        # Git can omit broken loose refs from for-each-ref without a nonzero
        # exit. Bind the physical names as well as the resolved ref map.
        self.watch(common)
        if present(common / "packed-refs"):
            self.watch(common / "packed-refs")
        for base in (common / "refs/ai-task", common / "refs/heads/ai-task"):
            if not present(base):
                if present(base.parent):
                    self.watch(base.parent)
                continue
            todo = [base]
            while todo:
                for path, info in self.children(todo.pop()):
                    if stat.S_ISDIR(info.st_mode):
                        todo.append(path)
                    elif path.relative_to(common).as_posix() not in seen:
                        self.problem("unresolved loose Git ref")
        admins = [common]
        if present(common / "worktrees"):
            admins.extend(path for path, info in self.children(common / "worktrees") if stat.S_ISDIR(info.st_mode))
        for admin in admins:
            head = admin / "HEAD"
            if self.idle and admin != common and admin not in self.admins:
                self.problem("unaccounted Git worktree registration")
            raw_head = read_local_regular_file(head, 16384, expected=self.watch(head)).rstrip(b"\r\n")
            if admin in self.admins and self.admins[admin] in self.branches:
                _require(raw_head == b"ref: " + self.admins[admin].encode(), "changed checkout HEAD")
            if raw_head.startswith(b"ref: refs/heads/ai-task/") and self.admins.get(admin) != raw_head[5:].decode():
                self.problem("conflicting Git worktree registration")

    def release(self, row):
        rid = row["resource_id"]
        op = self.operations[rid, "preserve", 1]
        receipt = op["receipt"]
        _require(op["phase"] == "confirmed" and receipt["released"] is True
                 and receipt["kind"] == row["kind"] and receipt["owner"] == row["producer"]
                 and receipt["operation_id"] == op["operation_id"] and receipt["resource_id"] == rid
                 and receipt["epoch"] == self.project.epoch and op["expected_revision"] + 1 == row["revision"],
                 "invalid retirement")
        prefix = op["operation_id"]
        if row["kind"] == "worktree":
            archive = op["cursor"]["archive"]
            target = self.lifecycle / (prefix + ".restored")
            _require(receipt == {**archive, "released": True, "kind": "worktree"}, "invalid restore")
            if rid in self.retired_archives:
                from ai_task import archive_retirement

                archive_retirement.observe(self, row, op)
                return
            for key in ("head", "tree"):
                self.branches[tree_archive._prefix(archive) + key] = archive[key]
            self.branches[row["ref"]] = archive["head"]
            for suffix in (".tree.json", ".restore.json"):
                path = self.lifecycle / (prefix + suffix)
                self.watch(path)
                self.known.add(path)
            if "retired_trial" not in op["cursor"]:
                self.watch(target)
                self.known.add(target)
                self.scan_restore(target)
            tree_archive.check_trial(self.root, archive, target, op["cursor"], deadline=self.meter.deadline)
        else:
            path = self.lifecycle / (prefix + ".release.json")
            self.known.add(path)
            self.watch(path)
            _require(receipt["sha256"] == row["identity"]["sha256"]
                     and read_local_regular_file(path, 65536, expected=_private(path)) == canonical_json(receipt),
                     "release receipt changed")

    def scan_restore(self, path):
        for child, info in self.children(path):
            if stat.S_ISDIR(info.st_mode):
                self.scan_restore(child)
            else:
                self.payload(info.st_size)

    def issue(self, row, op, path):
        rid = row["resource_id"]
        oid = op["operation_id"]
        proof = self.lifecycle / f"issued-{oid}.json"
        self.known.add(proof)
        self.watch(proof)
        if row["kind"] != "worktree":
            self.payload(self.watch(path).st_size)
            issuance.validate_run_file(self, row, op)
            return False
        trace = self.lifecycle / oid
        self.known.add(trace)
        observed = {}
        for child, info in self.children(trace):
            _require(child.name in (*issuance.TRACE_FILES, "exit.json")
                     and stat.S_ISREG(info.st_mode), "unknown checkout evidence")
            if self.idle and child.name != "exit.json":
                self.payload(info.st_size)
                _require(info.st_nlink == 1, "shared checkout evidence")
                observed[child.name] = issuance._hash(read_local_regular_file(child, WORKTREE_PASS_BYTES, expected=info))
        identity = row["identity"]
        marker = trace / "exit.json"
        raw = read_local_regular_file(marker, 16384, expected=_private(marker))
        _require(issuance._hash(raw) == identity["exit"], "checkout evidence changed")
        if self.idle and row["status"] == "released":
            self.creation_pids[rid] = decode_evidence(raw).get("creation_pid")
        if self.idle and (set(observed) != set(issuance.TRACE_FILES)
                          or observed != decode_evidence(raw).get("trace_sha256")):
            self.problem(f"{oid}: missing or changed checkout creation evidence")
        original = row if row["status"] == "live" else dict(row, status="live", revision=op["revision"])
        issuance._verify_receipt(self, original, op, identity)
        if row["status"] == "released" and rid not in self.finalized:
            self.release(row)
            return False
        if rid in self.external:
            from ai_task.external_worktrees import _placement

            _placement(self, row)
            self.branches[row["ref"]] = self.external[rid]["head"]
            return False
        if rid in self.frozen and not present(path):
            from ai_task.external_worktrees import _absent

            _absent(self, row)
            return False
        self.watch(path)
        admin, pointers = linked_worktree_registration(self.root, path)
        for pointer in pointers:
            self.watch(pointer)
        _require(identity["directory"] == _identity(path) and identity["registration"] == _identity(admin)
                 and identity["ref"] == row["ref"] and identity["pointers"] == issuance._hash(b"\0".join(pointers.values())),
                 "checkout changed")
        self.admins[admin] = row["ref"]
        if rid in self.frozen:
            self.retained_workers.add(rid)
            return False
        self.branches[row["ref"]] = None
        if row["policy"].get("workflow") is True:
            if not self.project.profiled and rid not in self.blocked and row["producer"] not in self.pins:
                self.worker_trees.append(rid)
            self.live_workers.add(rid)
            return False
        if row["producer"] in self.host_runs:
            self.problem(f"{rid}: host acceptance retains the original worktree", "ownership_barrier")
            return False
        cleanup = self.policy["cleanup"]
        ready = (row["producer"] in self.accepted and row["producer"] not in self.pins
                 and cleanup.get("maintain_terminal_worktrees") is True
                 and cleanup.get("remove_worktree_on_complete") is True)
        if ready:
            self.worktrees.append(rid)
        return ready

    def check_host_reports(self, row):
        from ai_task.host_delivery import evidence

        run = row["producer"]
        directory = self.app / "runs" / _relative(run)
        _require(directory.parent == self.app / "runs", "unsafe host report directory")
        reports = (directory / "host-verify.json", directory / "host-review.json")
        for report in reports:
            self.payload(self.watch(report).st_size)
        check_host_receipt(self.accepted[run], evidence(directory)[3])
        self.known.update(reports)

    def generation(self, row, op, path):
        owner = row["policy"]
        head = self.heads[owner["name"]] if row["kind"] == "project-output" else None
        current = head is not None and head["current"] == row["resource_id"]
        if head and not current:
            _require(head["current"] and self.rows[head["current"]]["generation"] > row["generation"],
                     "current output is older than its published successor")
        prefix = op["operation_id"]
        manifest = self.lifecycle / (prefix + ".manifest.json")
        receipt = self.lifecycle / (prefix + ".receipt.json")
        for evidence in (receipt, manifest, manifest.with_suffix(".pages")):
            self.watch(evidence)
            self.known.add(evidence)
        original = row if row["status"] == "live" else dict(row, status="live", revision=op["revision"])
        _published(self, original, head, superseded=head is not None and not current)
        if row["status"] == "released":
            self.release(row)
            return False
        self.verify_generation(path, row)
        try:
            _keep_ignored(self.policy, row)
            protected = False
        except LifecycleError as exc:
            if str(exc) != "generation covered by keep_ignored":
                raise
            protected = True
        if head:
            _require(owner["policy_hash"] == self.policy_hash and owner["policy"] == self.selected,
                     "output policy changed")
            config = self.configs[owner["name"]]
            _require(path.parent == config["target"] and owner["producer"] == config["producer"]
                     and owner["keep"] == config["keep"], "output owner changed")
            if current and config["receipt_path"]:
                companion = self.root / config["receipt_path"]
                self.watch(companion)
                self.known.add(companion)
                _require(owner["companion"] == _read_companion_receipt(self.root, config, row["path"], strict=True),
                         "output companion changed")
            return (not protected and owner.get("reproducible") is True and not owner["protected_evidence"]
                    and row["resource_id"] not in self.kept)
        run = row["producer"]
        _require(path.is_relative_to(self.app / "runs" / run / "tmp") and owner["run_id"] == run,
                 "artifact owner changed")
        _require(owner["transition"] == self.issuances.get(run), "unknown artifact issuance")
        return (not protected and owner.get("reproducible") is True and owner["retention"] == "temporary"
                and self.policy["artifacts"]["retention_enabled"] is True and run not in self.pins
                and run not in self.host_runs and run in self.accepted and owner["transition"] == self.accepted[run]["issuance"]
                and _timestamp(owner["expires_at"]) <= self.now
                and _stamp(self.accepted[run]["completed_at"]) + dt.timedelta(hours=24) < self.now)

    def subtract_confirmed(self, proof, cursor, expected):
        """A paused effect removes exactly a verified prefix of the published pages."""
        pages = proof["pages"]
        count = cursor["confirmed"]
        _require(type(count) is int and 0 <= count < pages["records"] == len(expected) + 1
                 and type(cursor["checked"]) is int and 0 <= cursor["checked"] <= pages["records"]
                 and (not count or cursor["checked"] == pages["records"]), "invalid generation progress")

        def reserve(size):
            charge_metadata(size)
            return True

        position = {"offset": 0, "digest": pages["first"]}
        path = (self.lifecycle / proof["manifest"]).with_suffix(".pages")
        with open_local_regular_file(path, expected=_private(path)) as stream:
            for _ in range(count):
                self.debit()
                record, position = read_frame(stream.fileno(), position, pages["pages_version"], reserve)
                _require(expected.pop(record["name"]) == record["identity"], "foreign generation page")
        _require(canonical_json(position) == canonical_json(cursor["next"]), "generation continuation changed")

    def verify_generation(self, path, row):
        proof = row["identity"]
        _require(_id(self.watch(path)) == proof["directory"]
                 and _id(self.watch(path.parent)) == row["policy"]["parent"], "generation replaced")
        manifest = self.lifecycle / proof["manifest"]
        raw = read_local_regular_file(manifest, WORKTREE_PASS_BYTES, expected=_private(manifest))
        _require(issuance._hash(raw) == proof["sha256"], "manifest changed")
        _retained_files(raw, row["policy"]["sha256"])
        expected = decode_evidence(raw, check_time=self.meter.check)
        if row["resource_id"] in self.paused:
            self.subtract_confirmed(proof, self.paused[row["resource_id"]], expected)
        todo = [(path, "")]
        while todo:
            directory, prefix = todo.pop()
            parent = self.watch(directory)
            observed = {}
            with _directory(self.root, directory) as fd, os.scandir(fd) as entries:
                _require(_version(os.fstat(fd)) == _version(parent), "generation parent changed")
                for item in entries:
                    self.debit()
                    name = item.name
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    key = prefix + name
                    identity = expected.pop(key)
                    _require(info.st_dev == parent.st_dev and item.inode() == info.st_ino
                             and not getattr(info, "st_flags", 0) & _DATALESS
                             and _id(info) == identity[:4], "generation entry changed")
                    if stat.S_ISDIR(info.st_mode):
                        child = directory / name
                        _require(len(identity) == 4 and _version(self.watch(child)) == _version(info),
                                 "unexpected generation directory")
                        todo.append((child, key + "/"))
                    else:
                        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe generation file")
                        observed[name] = self.verify_at(fd, name, info, identity)
            self.watch(directory)
            self.generation_files[directory] = observed
        _require(not expected, "generation entry missing")

    def verify_at(self, parent, name, info, identity):
        """Keep lookups relative to the same pinned parent, including the check after EOF."""
        self.payload(info.st_size)
        baseline = _version(info)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            self.check_file(os.fstat(fd), baseline)
            _verify_file(fd, identity, self.meter.deadline)
            self.check_file(os.fstat(fd), baseline)
            self.check_file(os.stat(name, dir_fd=parent, follow_symlinks=False), baseline)
        finally:
            os.close(fd)
        return baseline

    @staticmethod
    def check_file(info, baseline):
        _require(not getattr(info, "st_flags", 0) & _DATALESS and _version(info) == baseline,
                 "generation file changed during inventory")

    def recheck_generation(self, directory, observed):
        parent = self.watch(directory)
        with _directory(self.root, directory) as fd:
            _require(_version(os.fstat(fd)) == _version(parent), "generation parent changed")
            for name, baseline in observed.items():
                self.meter.check()
                self.check_file(os.stat(name, dir_fd=fd, follow_symlinks=False), baseline)
        self.watch(directory)

    def resources(self):
        for rid, row in self.rows.items():
            self.meter.check()
            try:
                path = self.root / _relative(row["path"])
                kind = row["kind"]
                live = row["status"] == "live"
                _require(live or row["status"] == "released", "unfinished resource")
                _require(row["epoch"] == self.project.epoch, "foreign resource epoch")
                if live:
                    self.known.add(path)
                _require(row["canonical"] == _canonical(row["path"])
                         and row["canonical_ref"] == (_canonical(row["ref"]) if row["ref"] else None),
                         "conflicting canonical resource claim")
                generation = kind in ("artifact", "project-output")
                op = self.operations[rid, "publish" if generation else "issue", 1]
                if not live and op["phase"] == "cancelled" and op["receipt"]["absent"] is True:
                    continue
                _require(op["phase"] == "confirmed", "unconfirmed resource")
                if generation:
                    ready = self.generation(row, op, path)
                else:
                    _require(kind in ("log", "packet", "worktree"), "unknown resource kind")
                    _require(row["producer"] in self.issuances, "missing run transition")
                    ready = self.issue(row, op, path)
                if ready:
                    self.eligible += 1
                    self.hold(row["path"], kind, "eligible, awaiting verified release")
                elif live:
                    self.retained += 1
                    if kind == "worktree" and row["producer"] in self.host_runs:
                        # The checkout and registration were verified independently
                        # of its review. A broken report still keeps the checkout.
                        try:
                            self.check_host_reports(row)
                        except BudgetExceeded as exc:
                            self.hold(row["path"], kind, str(exc))
                            raise
                    if not self.project.profiled:
                        self.hold(row["path"], kind, self.retention_reason(row))
                    if rid in self.paused:
                        self.problem(f"{rid}: paused release remains protected")
            except BudgetExceeded:
                raise
            except _ERRORS as exc:
                reason = str(exc) if isinstance(exc, LifecycleError) else "missing or invalid evidence"
                self.problem(f"{rid}: {reason}")
                self.hold(row["path"], row["kind"], reason)

    def outputs(self):
        self.kept = set()
        self.configs = {}
        enabled, outputs = _outputs(self.policy)
        if not enabled and outputs:
            self.problem("disabled output ownership requires inspection")
            return
        for name in outputs:
            self.debit()
            config = self.configs[name] = _config(self.root, self.policy, name)
            head = self.heads.get(name)
            if head:
                _require(head["canonical"] == _canonical(config["root"]) and head["root"] == config["root"]
                         and head["producer"] == config["producer"], "conflicting output claim")
                current = head["current"]
                _require(not head["pending"], "pending output")
                for _ in range(config["keep"]):
                    if not current:
                        break
                    row = self.rows[current]
                    _require(row["status"] == "live" and row["policy"]["name"] == name
                             and current not in self.kept, "conflicting current output")
                    self.kept.add(current)
                    current = self.operations[current, "publish", 1]["preconditions"]["previous"]
        _require(self.heads.keys() <= self.configs.keys(), "unrecognized output policy")

    def inplace(self, record):
        """Account for retained registrations without claiming ownership of their contents."""
        from ai_task import inplace_access, inplace_outputs, migration_linked

        # Only the read-only legacy side of a bound retention inventory may
        # attribute a reused PID to a start after migration. The old trees
        # are never candidates, and current writers have their own checks.
        summary = inplace_access.inspect(self.project, deadline=self.meter.deadline, planning=bool(self.frozen))
        _require(summary, "missing in-place transfer receipt")
        if self.history_review:
            self.history_review.begin(self, summary, record.get("linked", {}))
        completed_outputs = inplace_outputs.audit(self, record)
        for reason in summary["holds"]:
            if reason == "interrupted_output_cleanup" and completed_outputs:
                continue
            if self.frozen and reason in {"needs_review", "pending_review_queue", "quota_blocked"}:
                self.hold(reason, "legacy", "prior tasks retained, dispatch restrictions unchanged")
                continue
            if self.history_review and self.history_review.frozen(reason):
                continue
            self.problem(f"legacy history: {reason}", "ownership_barrier")
        for key in summary["blocked_tasks"]:
            self.hold(key, "task", "legacy attempt pending inspection")
        for relative in summary["output_roots"]:
            self.hold(relative, "project-output", "retained legacy registry")
        saved = self.project.common / ".ai-task-transition/saved-state.json"
        trial = saved.with_name("trial-state.json")
        for path in (saved, trial):
            self.payload(self.watch(path).st_size)
            self.hold(str(path.relative_to(self.root)), "state", "legacy state and trial recovery")
            self.retained += 1
        _require(issuance._hash(read_local_regular_file(trial, WORKTREE_PASS_BYTES, expected=_private(trial)))
                 == record["source"], "in-place trial restore differs from original state")
        if present(self.project.common / "ai-task-dependencies"):
            from ai_task import dependency_retirement

            dependency_retirement.audit(self.root, self.meter.deadline)
            self.hold(".git/ai-task-dependencies", "dependencies", "verified dependency reserve")
            self.retained += 1
        for name, row in record.get("linked", {}).items():
            self.debit()
            checkout = Path(name)
            admin = self.project.common / "worktrees" / _relative(row["admin"])
            ref = row["ref"]
            if self.frozen and row["external"]:
                from ai_task import retained_link

                if retained_link.observe(self, checkout, admin, row):
                    self.hold(name, "worktree", "detached external checkout retained in verified backup")
                    self.retained += 1
                    continue
            if self.frozen and not present(checkout) and not present(admin):
                if self.adopting:
                    self.baseline["missing_links"].append(name)
                _require(name in self.baseline["missing_links"], "missing historical registration")
                continue
            _require(name not in self.baseline.get("missing_links", ()), "registration reappeared")
            head = "ref: " + ref if ref else row["head"]
            if self.frozen and row["external"] and ref and not ref.startswith("refs/heads/ai-task/"):
                current = migration_linked._head(read_local_regular_file(admin / "HEAD", 16384,
                                                                         expected=self.watch(admin / "HEAD")))
                if current == row["head"]:
                    head, ref = current, ""  # Same historical revision, now detached.
            _require(admin.name == row["admin"] and admin not in self.admins
                     and migration_linked._location(admin) == checkout and _identity(checkout) == row["identity"]
                     and migration_linked._head(read_local_regular_file(admin / "HEAD", 16384)) == head,
                     "changed historical worktree registration")
            self.admins[admin] = ref
            if ref.startswith("refs/heads/ai-task/"):
                _require(ref not in self.branches, "conflicting historical branch")
                self.branches[ref] = row["head"]
            if not row["external"]:
                _require(checkout not in self.known and checkout.parent == self.app / "worktrees",
                         "conflicting historical checkout")
                self.known.add(checkout)
            self.watch(checkout)
            self.hold(name, "worktree", "retained in place, no release authority")
            self.retained += 1

    def historical(self):
        from ai_task import migration

        record = migration._active_record(self.project)
        if record.get("work") == "in-place":
            self.inplace(record)
            return

        # A resumed task can have the same packet name as its predecessor.
        # Only pass a path after verifying its new owner and exact bytes.
        packets = frozenset(path.relative_to(self.root).as_posix() for path in self.known
                            if path.parent == self.app / "packets")
        companions = frozenset((name, config["receipt_path"]) for name, config in self.configs.items()
                               if config["receipt_path"] and name in self.heads
                               and self.root / config["receipt_path"] in self.known)
        history = migration.legacy_inventory(self.project, deadline=self.meter.deadline, current_packets=packets,
                                             current_companions=companions,
                                             debit=self.debit, payload=self.payload)
        for ref, oid in history["refs"].items():
            self.debit()
            _require(ref not in self.branches and oid, "conflicting historical Git ref")
            self.branches[ref] = oid
        for name, ref in history["admins"].items():
            self.debit()
            admin = self.project.common / "worktrees" / _relative(name)
            _require(admin.parent == self.project.common / "worktrees" and admin not in self.admins,
                     "conflicting historical Git registration")
            self.admins[admin] = ref
        for relative, kind in history["paths"].items():
            path = self.root / _relative(relative)
            _require(path not in self.known and path.parent not in (self.app, self.root),
                     "conflicting historical resource")
            self.watch(path)
            self.known.add(path)
            self.hold(relative, kind, "verified legacy evidence")
            self.retained += 1
        for path in history["external"]:
            self.hold(path, "worktree", "verified external legacy checkout")
            self.retained += 1

    def evidence(self, path, digest):
        self.meter.check()
        _require(path not in self.known and path.resolve() == path, "conflicting workflow evidence")
        info = self.watch(path)
        self.payload(info.st_size)
        _require(info.st_nlink == 1 and issuance._hash(
            read_local_regular_file(path, WORKTREE_PASS_BYTES, expected=info)
        ) == digest, f"changed workflow evidence: {path.name}")
        self.known.add(path)
        self.hold(path.relative_to(self.root).as_posix(), "workflow", "verified run evidence")
        self.retained += 1

    def snapshot(self, directory, scope):
        from ai_task.run_snapshots import load_run_snapshot

        path = directory / "input-snapshot.json"
        relative = path.relative_to(self.root).as_posix()
        _require(scope["snapshot_manifest"] == relative, "foreign scope snapshot")
        self.payload(self.watch(path).st_size)
        value = load_run_snapshot(self.root, relative, validate_git=False)
        _require(value["tree"] == scope["snapshot_tree"] and value["ref"] not in self.branches
                 and [item["path"] for item in value["entries"]] == scope["captured"],
                 "input snapshot differs from worker launch")
        # A single metered tree query also checks the sizes of referenced blobs.
        listing = tree_archive.git(self.root, "ls-tree", "-rlz", value["tree"], deadline=self.meter.deadline)
        charge_metadata(len(listing))
        observed = {}
        for line in listing.split(b"\0"):
            if line:
                self.debit()
                meta, name = line.split(b"\t", 1)
                mode, kind, blob, size = meta.split()
                _require(kind == b"blob" and name not in observed, "invalid snapshot tree")
                observed[name] = (mode.decode(), blob.decode(), int(size))
        _require(observed == {os.fsencode(e["path"]): (e["mode"], e["blob"], e["size"])
                              for e in value["entries"]}, "snapshot contents changed")
        self.branches[value["ref"]] = value["tree"]
        self.known.add(path)
        self.hold(relative, "snapshot", "verified launch snapshot")
        self.retained += 1

    def supplemental(self, directory, run):
        """Keep known operator notes and logged checks. They never prove acceptance."""
        from ai_task.cli import _worker_check_log_rel

        paths = []
        for name in ("review-findings.md", "preparation.md"):
            if present(directory / name):
                paths.append(directory / name)
        for key, event in run["delivery_events"].items():
            if event["kind"] != "worker-check":
                continue
            check = event["event_id"]
            _require(key == "worker-check:" + check and event.get("finished_at"), "unfinished worker check")
            if event.get("output_retained") is True:
                relative = _worker_check_log_rel(run["id"], run, check)
                _require(event["output_log"] == relative, "foreign worker check log")
                paths.append(self.root / relative)
            else:
                _require(not event.get("output_log"), "unconfirmed worker check log")
        for path in paths:
            _require(path.parent == directory and path not in self.known and path.resolve() == path,
                     "conflicting supplemental evidence")
            info = self.watch(path)
            self.payload(info.st_size)
            _require(info.st_nlink == 1, "shared supplemental evidence")
            data = read_local_regular_file(path, WORKTREE_PASS_BYTES, expected=info)
            if path.name == "review-findings.md":
                header = data.decode().splitlines()[:6]
                _require(f"Run: {run['id']}" in header and f"Task: {run['task_id']}" in header,
                         "foreign review findings")
            self.known.add(path)
            self.hold(path.relative_to(self.root).as_posix(), "workflow", "supplemental evidence, no receipt digest")
            self.retained += 1

    def retained_worker(self, row, run, body, checkout, *, launch=False):
        from ai_task import worker_retirement

        key, revision = run["id"], checkout["revision"]
        external = row["resource_id"] in self.external
        _require(row["status"] == ("released" if row["resource_id"] in self.finalized else "live")
                 and row["policy"].get("workflow") is True
                 and row["path"] == run["worktree_path"] and row["ref"] in self.branches
                 and (launch or external or (row["policy"]["policy"] == self.selected
                                   and row["policy"]["policy_hash"] == self.policy_hash)),
                 "unconfirmed retained checkout")
        if launch:
            _require(not external and row["status"] == "live" and row["policy"]["base"] == revision,
                     "unexpected interrupted checkout")
        elif "failed_retention" in run:
            from ai_task import runtime_state

            runtime_state.check_failed_handoff(run)
            receipt = run["failed_retention"]
            _require(receipt["issuance"] == run["transition_id"] and receipt["reason"].strip(),
                     "unconfirmed failed retention")
        elif run["status"] == "superseded":
            worker_retirement.rework_proof(run, None)
        else:
            _require(external or key in self.pins, "missing run pin")
            checkpoint = worker_retirement.checkpoint_for_run(body, key)
            # One review already rechecks Verify and ancestry for every member.
            review = issuance._digest(checkpoint) if checkpoint else None
            if review not in self.reviewed:
                worker_retirement._reviewed(self.root, body, run, self.meter.deadline)
                tree_archive.git(self.root, "merge-base", "--is-ancestor", run["accepted_revision"], "HEAD",
                                 deadline=self.meter.deadline)
                if review:
                    self.reviewed.add(review)
        if external:
            _require(revision == self.branches[row["ref"]], "external checkout revision changed")
            return
        tree = self.root / row["path"]
        admin, _ = linked_worktree_registration(self.root, tree)
        if "failed_retention" in run:
            identity = [n for info in (tree.stat(), admin.stat()) for n in (info.st_dev, info.st_ino)]
            _require(identity == checkout["identity"], "retained failure registration changed")
        # This is an in-place hold. Release still rejects every *.lock in
        # the common directory, including persistent application mutexes.
        common = self.project.common
        self.watch(common)
        self.watch(admin)
        for directory in (common, admin):
            with os.scandir(directory) as entries:
                for entry in entries:
                    self.debit()
                    _require(entry.name != "locked" and not (
                        entry.name.endswith(".lock") and (directory == admin or entry.name in {
                            "HEAD.lock", "index.lock", "config.lock", "packed-refs.lock", "shallow.lock",
                            "ORIG_HEAD.lock", "FETCH_HEAD.lock", "config.worktree.lock",
                        })), "Git lock on retained checkout")
        _require(not present(common / (row["ref"] + ".lock")), "Git branch lock")
        head = tree_archive.git(tree, "rev-parse", "HEAD", "HEAD^{tree}", deadline=self.meter.deadline)
        _require(head == f"{revision}\n{checkout['tree']}\n".encode(), "retained checkout revision changed")
        self.branches[row["ref"]] = revision
        self.retained_workers.add(row["resource_id"])

    def workflow(self, raw, *, external_only=False):
        from ai_task import runtime_state, wave_retirement, worker_retirement

        body = runtime_state._body(raw)
        _require(not body.get("leases") and not body.get("review_queue"), "workflow still active")
        packets = {}
        reworks = {}
        for key, issued in sorted(raw["runs"].items(), key=lambda pair: pair[1]["revision"]):
            if not issued.get("workflow"):
                continue
            run = body["runs"][key]
            row = self.rows[issued["worktree_resource"]]
            if row["resource_id"] in self.frozen:
                continue
            if external_only and row["resource_id"] not in self.external:
                continue
            wave_retirement.check_review_idle(run)
            # Only a checked in-place hold can yield the task alias to a later issuance.
            previous = packets.get(run["task_id"])
            if previous:
                prior = raw["runs"][previous["id"]]
                _require(prior["revision"] < issued["revision"]
                         and (prior["worktree_resource"] in self.retained_workers
                              or prior["worktree_resource"] in self.external
                              or prior["worktree_resource"] in reworks),
                         "ambiguous task packet ownership")
            if key in self.launch_holds:
                from ai_task.interrupted_launch import retain_checkout

                retain_checkout(self, issued, run, row, packets)
                continue
            failed = "failed_retention" in run
            _require(row["producer"] == key and self.issuances[key] == run["transition_id"]
                     and (run["status"] == "superseded" or (
                         run["status"] == "done" and run["verdict"] == "approve"
                         and run["accepted_revision"] == run["accepted_commit"]["sha"]))
                     and type(run["exit_code"]) is int and run["exit_code"] == (1 if failed else 0)
                     and run.get("in_session") is True
                     and all(run.get(k) is None for k in ("pid", "sync_controller_pid", "native_resume_controller_pid")),
                     "unconfirmed workflow completion")
            handoff = run["delivery_events"]["handoff:worker-done"]
            _require(handoff["action"] == "observed" and handoff["at"]
                     and handoff["at"] == run["worker_receipt_at"], "unconfirmed worker handoff")
            directory = self.app / "runs" / _relative(key)
            _require(directory.parent == self.app / "runs" and run["run_dir"] == f".ai-task/runs/{key}",
                     "foreign workflow directory")
            _require(run["final_message"] == f"{run['run_dir']}/final.md", "foreign run evidence")
            self.evidence(directory / "final.md", run["final_message_sha256"])
            if failed:
                # This hold never grants release or acceptance. Verify and review
                # files without corresponding receipts remain unknown.
                self.retained_worker(row, run, body, run["failed_retention"]["checkout"])
                # Only the handoff knows whether it used this mutex. A later
                # stop may update worker_stopped_at without ever taking it.
                if "review_lock" in handoff:
                    _require(handoff["review_lock"] is True
                             and _stamp(run["worker_stopped_at"]) >= _stamp(handoff["at"]),
                             "unconfirmed worker stop")
                    lock = directory / "review.lock"
                    _private(lock)
                    self.evidence(lock, issuance._hash(b""))
            else:
                _require(run["review_packet"] == f"{run['run_dir']}/review-packet.md"
                         and run["verify_report"] == f"{run['run_dir']}/verify-report.md", "foreign run evidence")
                self.evidence(directory / "review-packet.md", run["review_packet_sha256"])
                self.evidence(directory / "verify-report.md", run["verify_checkout_receipt"]["report_sha256"])
                self.evidence(directory / "review-skills.json", run["review_skills_sha256"])
                checkout = worker_retirement._verified(self.root, run)
                rid = row["resource_id"]
                if rid in self.retired_archives:
                    from ai_task import archive_retirement

                    archive_retirement.check_run(self.retired_archives[rid], body, run)
                if (run["status"] == "superseded" or rid in self.external
                        or (key in self.pins and row["status"] == "live")):
                    ordinary = ordinary_waves(self.project)
                    later = worker_retirement.successor(body, run) if ordinary else None
                    if rid in self.external or row["status"] == "live":
                        self.retained_worker(row, run, body, checkout)
                    else:
                        _require(later and self.branches[row["ref"]] == checkout["revision"]
                                 and self.operations[rid, "preserve", 1]["preconditions"]["rework"]
                                 == worker_retirement.rework_proof(run, later), "unconfirmed rework archive")
                    if later and rid not in self.external and (row["status"] == "released" or later["id"] not in self.pins):
                        reworks[rid] = worker_retirement.rework_proof(run, later)
                for name in ("review.lock", "verify.lock"):
                    self.evidence(directory / name, issuance._hash(b""))
            self.supplemental(directory, run)
            scope = run["scope_guard"]
            if "snapshot_manifest" in scope:
                self.snapshot(directory, scope)
            packets[run["task_id"]] = run
        if external_only:
            return
        for task, latest in packets.items():
            path = self.app / "packets" / _relative(task + ".md")
            _require(path.parent == self.app / "packets", "foreign task packet")
            digest = latest["task_packet_sha256"]
            if latest["id"] in self.launch_holds:
                from ai_task.interrupted_launch import packet_digest

                digest = packet_digest(self, path, body, latest)
            self.evidence(path, digest)
        if self.launch_holds:
            from ai_task.interrupted_launch import other_packets

            other_packets(self, body, packets)
        self.reworks = reworks

    def finder(self, path, info):
        """Finder can recreate its private view metadata while operators inspect a hold."""
        if (not self.idle or self.history_review or path.name != ".DS_Store"
                or path.parent not in (self.app, self.app / "worktrees")
                or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 20 <= info.st_size <= 1024**2):
            return False
        self.payload(info.st_size)
        data = read_local_regular_file(path, 1024**2, expected=info)
        if data[:8] != b"\0\0\0\1Bud1" or data[8:12] != data[16:20]:
            return False
        self.hold(path.relative_to(self.root).as_posix(), "metadata", "retained Finder metadata")
        self.retained += 1
        return True

    def namespaces(self):
        from ai_task.retained_history import opaque

        for path, info in self.children(self.app):
            if self.finder(path, info):
                continue
            if path.name.casefold().startswith("state") and path.name not in _APP_FILES:
                from ai_task import inplace_history

                if (self.history_review and path.name == inplace_history._AUDIT
                        and self.history_review.summary["counts"].get("audits") == 1):
                    self.history_review.retain(self, path, "historical audit")
                else:
                    self.problem("alternate state metadata", "ownership_barrier")
            elif path.name not in (_APP_DIRS if stat.S_ISDIR(info.st_mode) else _APP_FILES):
                if path.name not in _APP_FILES | _APP_DIRS and opaque(self, path, info):
                    continue
                if self.history_review and path.name not in _APP_FILES | _APP_DIRS:
                    self.history_review.classify(self, path, info, "runtime")
                else:
                    self.problem("unknown runtime entry")
        for path, _ in self.children(self.lifecycle):
            if path not in self.known:
                self.problem("unknown lifecycle evidence")
        for namespace in ("cleanup", "worktrees", "runs", "packets", "reports"):
            base = self.app / namespace
            if not present(base):
                continue
            todo = [base]
            parents = {part for path in self.known if path.is_relative_to(base) for part in path.parents}
            while todo:
                for path, info in self.children(todo.pop()):
                    if path in self.known or self.finder(path, info):
                        continue
                    if stat.S_ISREG(info.st_mode):
                        if path == base / ".gitkeep" and info.st_size == 0:
                            continue
                        if path == self.app / "cleanup/worktree-maintenance.lock":
                            continue
                    elif path in parents or (namespace == "runs" and path.name == "tmp" and path.parent in parents):
                        todo.append(path)
                        continue
                    if namespace != "worktrees" and path.parent == base and opaque(self, path, info):
                        continue
                    if self.history_review:
                        self.history_review.classify(self, path, info, namespace)
                        continue
                    self.problem(f"unknown {namespace} entry")
                    self.hold(path.relative_to(self.root).as_posix(), "unknown", f"unknown {namespace} entry")
        for config in self.configs.values():
            path = config["target"]
            if not present(path):
                # The producer may not yet have created any of its output
                # hierarchy. Pin the nearest existing ancestor, then confirm
                # its first missing child is still absent under that watch.
                _require(self.root in path.parents, "output outside project")
                while path.parent != self.root and not present(path.parent):
                    self.meter.check()
                    path = path.parent
                parent = self.watch(path.parent)
                with _directory(self.root, path.parent) as fd:
                    _require(_version(os.fstat(fd)) == _version(parent) and not present(path),
                             "output hierarchy changed")
                continue
            for child, _ in self.children(path):
                if child not in self.known:
                    self.problem("unregistered output", "unregistered_producer_output")
                    self.hold(child.relative_to(self.root).as_posix(), "unknown", "unregistered output")

    def check_state(self):
        # A normal user's pending reviews and leases protect data, but do
        # not prevent a read-only list of holdings. Never certify the scan.
        vetoes = state_index.check(self.store, allow_protected=not self.project.profiled)
        if vetoes:
            reason = "protected state: " + ",".join(vetoes)
            _require(set(vetoes) <= {"review_queue", "leases", "runtime_writers"}, reason)
            self.problem(reason, "ownership_barrier")

    def worker_rechecks(self, raw=None):
        """Describe completed workers for a future pass. Never populate a release queue."""
        from ai_task import runtime_state
        from ai_task.scheduling import unfinished_worker_check_count

        cleanup = self.policy["cleanup"]
        if (not self.worker_trees or cleanup.get("maintain_terminal_worktrees") is not True
                or cleanup.get("remove_worktree_on_complete") is not True):
            return {}
        if raw is None:
            expected = self.watch(self.app / "state.json")
            self.payload(expected.st_size)
            raw = runtime_state._snapshot(self.store, expected=expected).state
        active = runtime_state._body(raw)
        reviews = set(active.get("review_queue", []))
        leases = active.get("leases", {})
        leased = {lease.get("run_id") for lease in leases.values()}
        pending = []
        # Rotate before truncating the public summary. A held prefix, even one
        # longer than the report, must not monopolize every idle window.
        start = self.worker_trees.index(self.worker_after) + 1 if self.worker_after in self.worker_trees else 0
        for rid in self.worker_trees[start:] + self.worker_trees[:start]:
            self.meter.check()
            row = self.rows[rid]
            run = row["producer"]
            issued = raw["runs"][run]
            attempt = active["runs"].get(run, {})
            rework = self.reworks.get(rid)
            decision = active["runs"][rework["successor"]] if rework else attempt
            revision = decision.get("accepted_revision")
            if (unfinished_worker_check_count(attempt) or not revision
                    or decision.get("status") != "done" or decision.get("verdict") != "approve"
                    or type(attempt.get("exit_code")) is not int or attempt["exit_code"] != 0
                    or decision.get("accepted_commit", {}).get("sha") != revision
                    or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", revision)
                    or any(attempt.get(key) for key in ("pinned", "protected", "pending_acceptance", "keep_worktree"))
                    or run in reviews or run in leased or issued["task_id"] in leases
                    or row["policy"]["policy"] != self.selected or row["policy"]["policy_hash"] != self.policy_hash):
                continue
            _stamp(decision["completed_at"])
            _require(issued["worktree_resource"] == rid and attempt["worktree_path"] == row["path"]
                     and attempt["transition_id"] == self.issuances[run], "workflow issuance changed")
            pending.append({"path": row["path"], "run_id": run, "issuance": self.issuances[run],
                            "resource_id": rid, "accepted_revision": revision})
            if rework:
                pending[-1]["rework"] = rework
        self.candidates = pending
        return {"recheck_worktrees": pending[:_SUMMARY_LIMIT], "recheck_omitted": max(0, len(pending) - _SUMMARY_LIMIT)}

    def reconcile(self, *, retained_only=False):
        from ai_task import external_worktrees, runtime_state

        self.now = dt.datetime.now(dt.timezone.utc)
        with issuance.state_lock_v2(self.project, indexed=True):
            self.watch(self.project.database)
            self.watch(self.app / "state.json")
            self.check_state()
            self.journal()
            self.watch(self.app / "config.toml")
            self.selected = issuance.read_issue_config(self.root).get("default_policy", "default")
            self.policy, (_, self.policy_hash) = issuance.read_issue_policy(self.root, self.selected, detect_stacks=False)
            self.watch(self.app / "policies" / (self.selected + ".toml"))
            if self.idle:
                _require(self.policy["cleanup"].get("guaranteed_wave_downtime") is True, "downtime not enabled")
            inspect_external = (self.idle or external_worktrees.has_reserve(self.project)
                                or any(action == "retain-writers" for _, action, _ in self.operations))
            if inspect_external:
                expected = self.watch(self.app / "state.json")
                self.payload(expected.st_size)
                current = runtime_state._snapshot(self.store, expected=expected).state
        if self.history_review:
            from ai_task.history_review import check_git

            check_git(self)
        if inspect_external:
            external_worktrees.observe(self, current)
        raw = self.git()
        if self.project.generation == 2:
            from ai_task.retained_history import bind

            bind(self, current if inspect_external else None, raw)
        if self.archive_intent:
            self.archive_refs = {line.split(b" ")[0].decode() for line in raw.splitlines()}
        self.outputs()
        self.resources()
        reused = False
        if self.idle:
            if pending := self.archive_intent or self.branch_intent:
                _require(not writer_barrier._external_groups(
                    self.store, self.meter.deadline, issuance._digest(pending)[:32]),
                    "unresolved writer during retirement")
            elif self.launch_preview is not None:
                from ai_task.interrupted_launch import check_preview

                check_preview(self)
            else:
                reused = finished_writers(self.store, deadline=self.meter.deadline,
                                          inventory_only=not self.history_review and not self.eligible,
                                          external_only=bool(self.adopting))
            if self.project.generation == 1 and not self.project.profiled:
                from ai_task.interrupted_launch import holds

                if any(action == "retain-launch" for _, action, _ in self.operations):
                    with self.store._transaction(write=False) as db:
                        self.launch_holds = holds(db, self.project, current)
                if self.launch_preview is not None:
                    self.launch_holds.update(self.launch_preview["runs"])
            try:
                self.workflow(current)
            except BudgetExceeded:
                raise
            except _ERRORS as exc:
                # Missing ancillary receipts block clean. They grant no
                # authority over files. Other accepted checkouts still go
                # through all independent admission and preservation checks.
                self.problem(str(exc) if isinstance(exc, LifecycleError) else "unverified workflow evidence")
            if self.project.generation == 2:
                self.historical()
        for rid in sorted(self.live_workers - self.retained_workers):
            self.problem(f"{rid}: worker checkout retained without proof of writer exit", "ownership_barrier")
        if self.history_review:
            _require(self.history_review.summary, "missing verified history for in-place review")
        self.namespaces()
        self.refs(raw)
        if self.history_review:
            self.history_review.finish(self)
        if retained_only:
            # Use the already charged opening snapshot before the expensive
            # handle walk. The locked closing snapshot must agree independently.
            self.worker_rechecks(current)
            _require(not self.candidates, "extended close refused, retain release candidates")
            _require(self.retained_workers and not self.eligible,
                     "extended close requires retained worktrees without eligible resources")
        if self.idle and not self.problems and not self.eligible and self.reworks:
            self.worker_rechecks(current)
            if self.candidates:
                self.problem("worker checkout awaiting preservation", "ownership_barrier")
        if self.idle and not self.problems and not self.eligible:
            from ai_task import wave_retirement

            wave_retirement.check_handles(self.project.common, "HEAD", self.meter.deadline, retained_history=bool(self.frozen))
            if self.retained_workers:
                base = self.app / "worktrees"
                witness = self.root / self.rows[min(self.retained_workers)]["path"] / ".git"
                wave_retirement.check_handles(base, witness.relative_to(base), self.meter.deadline,
                                              retained_inventory=True, retained_history=bool(self.frozen))
            for name in ("runs", "packets"):
                base = self.app / name
                witness = next((path for path in self.known if path.is_relative_to(base) and path.is_file()), None)
                if witness:
                    wave_retirement.check_handles(base, witness.relative_to(base), self.meter.deadline,
                                                  retained_history=bool(self.frozen))
        _require(self.git() == raw, "Git refs changed during inventory")
        with issuance.state_lock_v2(self.project, indexed=True):
            self.check_state()
            _require(issuance.read_issue_policy(self.root, self.selected, detect_stacks=False)[1][1] == self.policy_hash,
                     "policy changed during inventory")
            rechecks = self.worker_rechecks()
            _require(not (retained_only and self.candidates), "extended close refused, retain release candidates")
            _require(not (reused and self.candidates and not self.adopting), "worker PID reused, retain release candidates")
            # Children first. In particular, recheck the outer journal and
            # authority versions after every observed file and directory.
            for path in reversed(self.versions):
                if path in self.generation_files:
                    self.recheck_generation(path, self.generation_files[path])
                self.watch(path)
            self.meter.check()
            self.rechecks = rechecks


def _protected_inventory(project, deadline):
    """Only a host controlling every writer can certify a consistent interval.

    The preservation-only profile has no such inventory lease. A file lock
    and a repeated metadata walk cannot exclude uncooperative writers.
    """
    from ai_task import mac_coordinator

    if mac_coordinator.active():
        return mac_coordinator.inventory(project, deadline)
    return nullcontext(None)


def audit(store: Journal, *, deadline: float, max_entries: int, max_bytes: int = 16 * 1024**2,
          candidates: list | None = None, idle_lock=None, history_review: str | None = None,
          retained_only: bool = False, completed: list | None = None) -> dict:
    """Caller owns the maintenance lock. No queue, checkpoint or release writes."""
    with maintenance_budget(deadline=deadline, max_git_calls=512) as meter:
        scan = _Inventory(store, meter, max_entries, max_bytes)
        try:
            certified = False
            if retained_only:
                _require(idle_lock is not None and candidates is None and history_review is None,
                         "extended inventory requires a protected close")
            if history_review is not None:
                from ai_task.history_review import Review

                _require(idle_lock is not None and candidates is None, "history review requires a protected close")
                scan.history_review = Review(history_review)
            if idle_lock is not None:
                from ai_task import wave_retirement

                with worktree_maintenance_lock(store.project.root, held=idle_lock, create=False):
                    _require(wave_retirement.enabled(store.project), "downtime not enabled")
                    scan.idle = True
                    scan.reconcile(retained_only=retained_only)
                    if completed is not None:
                        completed.append(scan)
                    certified = True
            else:
                with _protected_inventory(store.project, meter.deadline) as lease:
                    scan.reconcile()
                    certified = lease is not None and lease.covers(store.project) is True
            if not certified:
                scan.problem("no protected inventory interval, retain data", "unresolved_lower_bound")
            # Only the fully rechecked inventory may seed a wave. The public
            # summary is intentionally shorter and never grants authority.
            if candidates is not None:
                meter.check()
                candidates.extend(scan.candidates)
        except BudgetExceeded as exc:
            scan.problem(str(exc), "unresolved_lower_bound")
        except _ERRORS as exc:
            if meter.exhausted:
                scan.problem(meter.exhausted, "unresolved_lower_bound")
            else:
                scan.problem(str(exc) if isinstance(exc, LifecycleError) else "inventory conflict or unavailable evidence")
        return scan.report()
