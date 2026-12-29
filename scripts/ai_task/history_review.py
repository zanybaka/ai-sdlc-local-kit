
from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

from ai_task import (
    history_fingerprint,
    inplace_history,
    migration,
    migration_plan,
    tree_archive,
)
from ai_task.maintenance_budget import charge_metadata
from ai_task.project_mode import LifecycleError, present

# Dispatch remains blocked by inplace_access even after these inactive attempts
# have been inventoried. Storage operations require their own recovery evidence.
_FROZEN = {"needs_review", "needs_recovery", "quota_blocked", "pending_review_queue",
           "unfinished_review", "unresolved_checkpoint"}
_REF = re.compile(r"refs/(?:heads/ai-task|ai-task/(?:preserved|snapshots|capture|verification|"
                  r"artifacts|retirements|evidence))/[^ \r\n]+")
_MAX_ROOTS = 10000


def check_git(scan):
    from ai_task.local_storage import require_local_git

    require_local_git(scan.root, deadline=scan.meter.deadline)
    for name in ("objects/info/http-alternates", "info/grafts", "refs/replace"):
        if present(scan.project.common / name):
            raise LifecycleError("unsupported Git indirection, retain history")
    tree_archive.reject_unsafe_git(scan.root, deadline=scan.meter.deadline, allow_shared=True)


class Review:
    def __init__(self, selection: str):
        self.selection = selection
        self.paths = {}
        self.refs = {}
        self.summary = None
        self.unresolved = {}
        self.operations = {}
        self.missing_records = set()
        self.ledger = {}
        self.cutoff = 0
        self.runs = {}
        self.tasks = set()
        self.report = None

    def begin(self, scan, summary, linked):
        if not scan.idle or scan.project.profiled or summary["dispatch_blockers"]:
            raise LifecycleError("unresolved transfer or writer, retain history")
        self.summary = summary
        # Only the sealed source identifies historical runs. A name in a
        # reviewed list must never absorb extra files of an active v2 run.
        control = scan.root / migration._CONTROL
        self.cutoff = scan.watch(control / "trial-state.json").st_ctime_ns
        source = control / "saved-state.json"
        scan.payload(scan.watch(source).st_size)
        data = inplace_history.read_state(source, deadline=scan.meter.deadline)
        self.runs = data["runs"]
        self.tasks = {v["task_id"] for v in self.runs.values()}
        self._progress(scan)
        for rid, run in self.runs.items():
            scan.debit()
            self._checkout(scan, rid, run, linked)

    def _checkout(self, scan, rid, run, linked):
        original = f".ai-task/worktrees/{rid}"
        folder = scan.app / "runs" / rid
        creation = folder / "worktree-creation.json"
        removal = folder / "worktree-removal.json"
        row = self.ledger.get(rid, {})
        registered = str(scan.root / original) in linked
        removed = present(removal)
        consistent = (registered == bool(run.get("worktree_path"))
                      and (not registered or run.get("worktree_path") == original)
                      and not (registered and removed)
                      and (not present(creation) or registered or removed)
                      and (row.get("phase") not in {"removed", "recovered"} or removed))
        if run.get("run_dir") and not present(folder):
            self.unresolved[run["run_dir"]] = "missing run directory"
            scan.problem("missing historical run directory", "ownership_barrier")
        if registered:
            branch = run.get("worktree_branch")
            consistent &= bool(branch) and linked[str(scan.root / original)]["ref"] == "refs/heads/" + branch
        if removed:
            scan.payload(scan.watch(removal).st_size)
            receipt = inplace_history._decode(inplace_history._raw(removal), scan.meter.deadline)
            consistent &= receipt.get("original") == original
            if "restore_record" in receipt:
                consistent &= bool(row.get("record")) and row["record"] == receipt["restore_record"]
            if "creation_receipt_sha256" in receipt:
                if present(creation):
                    scan.payload(scan.watch(creation).st_size)
                    consistent &= hashlib.sha256(inplace_history._raw(creation)).hexdigest() == receipt["creation_receipt_sha256"]
                else:
                    consistent = False
        if present(creation):
            scan.payload(scan.watch(creation).st_size)
            receipt = inplace_history._decode(inplace_history._raw(creation), scan.meter.deadline)
            consistent &= receipt.get("worktree_path") == original
            if registered:
                consistent &= receipt.get("worktree_branch") == run.get("worktree_branch")
        if not consistent:
            self.unresolved[original] = "registration or receipt"
            scan.problem("conflicting historical checkout or receipt", "ownership_barrier")

    def _progress(self, scan):
        # The transfer receipt binds bytes, not completion of those operations.
        for name in ("worktree-maintenance.json", "run-history.json", "legacy-adoption.json"):
            path = scan.app / "cleanup" / name
            if not present(path):
                continue
            scan.debit()
            scan.payload(scan.watch(path).st_size)
            data = inplace_history._decode(inplace_history._raw(path), scan.meter.deadline)
            migration_plan._version(data)
            if name == "run-history.json":
                if (not isinstance(data.get("selected"), list) or data["selected"] != data.get("removed")
                        or data.get("pending")):
                    scan.problem("unfinished legacy history removal", "ownership_barrier")
            else:
                if name == "worktree-maintenance.json":
                    self.ledger = data["runs"]
                for rid, row in data["runs"].items():
                    scan.debit()
                    if name == "legacy-adoption.json":
                        if row.get("complete") is not True:
                            scan.problem("unfinished legacy adoption", "ownership_barrier")
                    elif row.get("checkpoint") or row.get("phase") not in {"removed", "recovered"}:
                        scan.problem("unfinished worktree maintenance ledger", "ownership_barrier")
                        self.operations[rid] = row.get("phase")
                    if name == "worktree-maintenance.json":
                        if rid not in self.runs or row.get("original") != f".ai-task/worktrees/{rid}":
                            scan.problem("unverified worktree ledger owner", "ownership_barrier")
                        if "record" in row:
                            self._record(scan, rid, row)
                        elif row.get("phase") in {"removed", "recovered"} or "record_sha256" in row:
                            self.missing_records.add(rid)
                            scan.problem("no verified restoration mapping", "ownership_barrier")

            self.retain(scan, path, "operation ledger")
            scan.known.add(path)

    def _record(self, scan, rid, row):
        path = Path(row["record"])
        if (not migration_plan._token(rid) or path.parent != Path(".ai-task/preserved") / rid
                or not re.fullmatch("[0-9a-f]{32}[.]json", path.name)):
            raise LifecycleError("unbound historical preservation record")
        file = scan.root / path
        scan.debit()
        if not present(file):
            self.missing_records.add(rid)
            scan.problem("missing historical preservation record", "ownership_barrier")
            return
        from ai_task.local_storage import read_local_regular_file
        from ai_task.publication import _directory

        with _directory(scan.root, file.parent):
            info = scan.watch(file)
        scan.payload(info.st_size)
        if not row.get("record_sha256") or info.st_nlink != 1:
            scan.problem("unverified historical preservation record")
            return
        data = read_local_regular_file(file, 8 * 1024**2, expected=info)
        if hashlib.sha256(data).hexdigest() != row["record_sha256"]:
            scan.problem("changed historical preservation record", "ownership_barrier")

    def classify(self, scan, path, info, group):
        parent = scan.app / group
        regular = stat.S_ISREG(info.st_mode)
        # Age is only a veto. Admission also requires the sealed identity or
        # a passive evidence type and the operator's exact reviewed digest.
        admitted = False
        if group == "runs":
            admitted = path.parent == parent and path.name in self.runs and stat.S_ISDIR(info.st_mode)
            if admitted:
                from ai_task.publication import _directory

                with _directory(scan.root, path) as fd, os.scandir(fd) as entries:
                    for entry in entries:
                        scan.debit()
                        if entry.name.casefold().endswith("-recovery.json"):
                            scan.problem("legacy recovery requires inspection", "ownership_barrier")
                            self.unresolved[str((path / entry.name).relative_to(scan.root))] = "recovery"
        elif group == "packets":
            admitted = path.parent == parent and regular and path.suffix == ".md" and path.stem in self.tasks
        elif group == "reports":
            admitted = path.parent == parent and regular and path.suffix in {".md", ".html", ".txt"}
        elif group == "runtime":
            admitted = ((regular and path.suffix in {".md", ".log", ".txt", ".stderr", ".stdout", ".patch"})
                        or (path.name == "preserved" and stat.S_ISDIR(info.st_mode)))
        if path.name == ".DS_Store" and regular and path.parent in (scan.app, parent):
            from ai_task.local_storage import open_local_regular_file

            scan.payload(8)
            with open_local_regular_file(path, expected=info) as stream:
                admitted = stream.read(8) == b"\x00\x00\x00\x01Bud1"
        if not admitted or info.st_ctime_ns >= self.cutoff:
            name = path.relative_to(scan.root).as_posix()
            self.unresolved[name] = group
            scan.problem(f"unverified {group} history")
            scan.hold(name, "unknown", "no verified historical owner")
            return
        self.retain(scan, path, group)

    def retain(self, scan, path: Path, group: str):
        if self.summary is None:
            raise LifecycleError("history review requires protected in-place inventory")
        name = path.relative_to(scan.root).as_posix()
        if name in self.paths or len(self.paths) + len(self.refs) >= _MAX_ROOTS:
            raise LifecycleError("ambiguous or oversized history inventory")
        self.paths[name] = group
        scan.hold(name, "history", "retain, no release authority")

    def historical_ref(self, ref, oid):
        if (not _REF.fullmatch(ref) or not re.fullmatch("[0-9a-f]{40}|[0-9a-f]{64}", oid)
                or ref in self.refs or len(self.paths) + len(self.refs) >= _MAX_ROOTS):
            return False
        self.refs[ref] = oid
        return True

    def _objects(self, scan):
        if not self.refs:
            return
        names = sorted(self.refs)
        raw = tree_archive.git(scan.root, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                               deadline=scan.meter.deadline,
                               data="".join(self.refs[name] + "\n" for name in names).encode())
        charge_metadata(len(raw))
        for ref, line in zip(names, raw.decode().splitlines(), strict=True):
            oid, kind = line.split()
            if (oid != self.refs[ref] or kind not in {"tree", "commit", "blob"}
                    or (ref.startswith("refs/heads/") and kind != "commit")):
                raise LifecycleError("unresolved historical Git object")

    def finish(self, scan):
        if self.summary is None:
            raise LifecycleError("in-place history was not verified")
        from ai_task import history_refs

        self._objects(scan)
        history_refs.check(scan, self.runs, self.refs)
        details = history_fingerprint.fingerprint(
            scan.root, sorted(self.paths), deadline=scan.meter.deadline,
            max_entries=scan.max_entries - scan.entries, max_bytes=scan.max_bytes - scan.size)
        if details.keys() != self.paths.keys():
            raise LifecycleError("incomplete retained inventory")
        for path, row in details.items():
            scan.entries += row["entries"]
            scan.payload(row["bytes"])
            row["group"] = self.paths[path]
        body = {"version": 1, "binding": scan.project.binding, "epoch": scan.project.epoch,
                "policy": scan.policy_hash, "history": self.summary, "paths": details, "refs": self.refs,
                "retirements": scan.legacy_output_retirement, "unresolved": self.unresolved,
                "unfinished_operations": self.operations, "missing_records": sorted(self.missing_records)}
        token = migration._digest(body)
        confirmed = token == self.selection
        self.report = {"matched": confirmed, "paths": len(details), "refs": len(self.refs),
                       "missing_records": len(self.missing_records),
                       "unresolved": len(self.unresolved), "unfinished_operations": len(self.operations),
                       "blocked_tasks": len(self.summary["blocked_tasks"]),
                       "holds": self.summary["holds"], "delivery_unchanged": True}
        if self.selection == "plan":
            self.report["sha256"] = token
            self.report["inventory"] = body
            scan.problem("review exact retained inventory before close", "ownership_barrier")
        elif not confirmed:
            scan.problem("retained inventory changed, review a new plan", "ownership_barrier")
        else:
            scan.retained += len(details) + len(self.refs)
        scan.meter.check()

    def frozen(self, reason):
        return reason in _FROZEN
