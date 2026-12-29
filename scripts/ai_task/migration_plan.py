"""Read-only inventory of legacy sources. No record here grants resource rights."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import stat
import subprocess
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import tomllib

from ai_task import migration_copy, migration_linked, project_mode
from ai_task.local_storage import (
    decode_evidence,
    open_local_regular_file,
    read_local_regular_file,
    worktree_creation_identity_error,
)
from ai_task.maintenance_archives import _validate_item
from ai_task.maintenance_budget import BudgetExceeded
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    LinkedStateConflict,
    present,
    resolve_project,
    validate_state_payload,
)
from ai_task.runs import planned_branch
from ai_task.state import fcntl
from ai_task.verify import _GIT_CHECKOUT_OVERRIDES, VERIFY_RECEIPT_ID

_STATE = ".ai-task/state.json"
_LOCKS = {".ai-task/state.lock", ".ai-task/cleanup/worktree-maintenance.lock"}
_ARCHIVES = ".ai-task/cleanup/maintenance-archives.json"
_ARTIFACTS = ".ai-task/artifact-lifecycle.json"
_OUTPUTS = ".ai-task/cleanup/project-outputs.json"
_TERMINAL = {"done", "failed", "dry_run", "backend_unusable", "stopped", "superseded"}
_CLASSES = (
    "files", "directories", "runs", "dry_run_plans", "history", "refs", "worktrees", "receipts",
    "snapshots", "preserved", "artifacts", "archives", "outputs", "pins", "checkpoints", "alternates",
)


def _require(ok: object, reason: str) -> None:
    if not ok:
        raise LifecycleError(reason)


def _token(value: object) -> bool:
    return isinstance(value, str) and VERIFY_RECEIPT_ID.fullmatch(value) is not None


def _version(data: dict, key: str = "version") -> None:
    _require(type(data.get(key)) is int and data[key] == 1, "unknown legacy record version")


def _live(pid: int | None) -> bool:
    if pid is None:
        return False
    _require(type(pid) is int and pid > 0 and os.name == "posix", "unverifiable legacy process")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def legacy_directory(path: Path, *, offline: bool) -> int:
    # Old init used mkdir with the caller's umask. Only accept that layout
    # for the offline source. Full inventory still checks owner, ACL and flags.
    if offline:
        info = project_mode.require_local_metadata(path)
        if (stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
                and stat.S_IMODE(info.st_mode) == 0o755):
            return 0o755
    project_mode._private(path, directory=True)
    return 0o700


@dataclass
class _Inventory:
    root: Path
    deadline: float
    files: dict = field(default_factory=dict)
    refs: dict = field(default_factory=dict)
    bindings: dict = field(default_factory=dict)
    counts: Counter = field(default_factory=lambda: Counter(dict.fromkeys(_CLASSES, 0)))
    holds: set[str] = field(default_factory=set)
    blockers: set[str] = field(default_factory=set)
    conflicts: list[str] = field(default_factory=list)
    linked: dict = field(default_factory=dict)
    required: int = 0

    def remaining(self) -> float:
        seconds = self.deadline - time.monotonic()
        _require(math.isfinite(seconds) and seconds > 0, "migration plan deadline expired")
        return seconds

    def read(self, name: str) -> bytes:
        self.remaining()
        row = self.files.get(name)
        _require(row and row["kind"] == "file", "missing legacy metadata")
        raw = read_local_regular_file(self.root / name, WORKTREE_PASS_BYTES)
        _require(hashlib.sha256(raw).hexdigest() == row["sha256"], "legacy metadata changed during plan")
        return raw

    def record(self, name: str) -> dict:
        return decode_evidence(self.read(name), check_time=self.remaining)

    def git(self, *args: str) -> bytes:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1",
                   GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
        try:
            result = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", *args], cwd=self.root, env=env,
                timeout=self.remaining(), capture_output=True, stdin=subprocess.DEVNULL, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise BudgetExceeded("legacy Git inventory deadline expired") from exc
        except subprocess.SubprocessError as exc:
            raise LifecycleError("cannot verify Git metadata and objects") from exc
        _require(result.returncode == 0, "cannot verify Git metadata and objects")
        return result.stdout

    def check_git(self, common: Path, linked: tuple[str, ...] = ()) -> set[str]:
        markers = {name for name in self.files if name.lower().endswith("/.git")}
        checkouts = set()
        admins = project_mode.linked_admins(common, include_linked=linked)
        for admin in admins:
            self.remaining()
            marker = project_mode._pointer(admin / "gitdir")
            if linked and not marker.is_relative_to(self.root):
                continue
            _require(marker.is_relative_to(self.root), "external linked worktree outside migration boundary")
            _require(not present(admin / "locked"), "locked linked worktree")
            checkouts.add(marker.parent.relative_to(self.root).as_posix())
        self.counts["worktrees"] = len(admins)
        _require(markers == {path + "/.git" for path in checkouts}, "unregistered Git directory")
        self.check_storage()
        if linked:
            self.linked, extra = migration_linked.inspect(self, admins)
            self.required += extra
            self.holds.add("linked worktrees retained without resource authority")
        return checkouts

    def check_storage(self, *, shared_config_only: bool = False) -> None:
        forbidden = {
            ".git/objects/info/alternates", ".git/objects/info/http-alternates", ".git/info/grafts",
            ".git/shallow", ".git/modules", ".git/config.worktree", ".git/refs/replace",
        }
        _require(not any(present(self.root / name) for name in forbidden)
                 and not forbidden.intersection(name.casefold() for name in self.files) and not any(
            name.casefold().startswith(".git/") and name.casefold().endswith((".promisor", ".lock", "/config.worktree"))
            for name in self.files
        ), "Git storage is incomplete, indirect or busy")
        keys = self.git("config", "--no-includes", "--file", ".git/config", "-z", "--name-only", "--list")
        for key in keys.lower().split(b"\0"):
            if key == b"extensions.worktreeconfig" and shared_config_only:
                # The in-place scan already rejected every per-checkout file.
                # Git parses booleans. Reject duplicate or ambiguous declarations.
                value = self.git("config", "--no-includes", "--file", ".git/config", "--type=bool",
                                 "--get-all", "extensions.worktreeConfig")
                _require(value in (b"true\n", b"false\n"), "ambiguous Git worktree configuration")
                continue
            _require(not key.startswith((b"include.", b"includeif.", b"fsck.", b"extensions.partialclone"))
                     and not key.endswith((b".promisor", b".partialclonefilter"))
                     and key not in (b"core.worktree", b"extensions.worktreeconfig"),
                     "unsupported Git configuration for migration")
        self.git("fsck", "--full", "--no-dangling")
        raw = self.git("for-each-ref", "--format=%(refname) %(objectname) %(symref)")
        for line in raw.splitlines():
            name, oid, symbolic = os.fsdecode(line).split(" ", 2)
            _require(not name.startswith("refs/replace/") and (not symbolic or name.startswith("refs/remotes/")),
                     "unsupported Git ref indirection")
            self.refs[name] = oid
        self.counts["refs"] = len(self.refs)

    def check_config(self) -> dict:
        from ai_task.issuance import read_issue_policy

        config = tomllib.loads(self.read(".ai-task/config.toml").decode())
        _version(config, "schema_version")
        _require(type(config.get("worktrees_enabled")) is bool, "unrepresentable worktree configuration")
        name = config.get("default_policy", "default")
        policy, (_, digest) = read_issue_policy(self.root, name, detect_stacks=False)
        _require(digest == self.files[f".ai-task/policies/{name}.toml"]["sha256"], "policy changed during plan")
        if "schema_version" in policy:
            _version(policy, "schema_version")
        return policy

    def check_locks(self) -> None:
        names = _LOCKS.intersection(self.files)
        names.update(name for name in self.files if name.startswith(".ai-task/runs/")
                     and name.count("/") == 3 and name.endswith(("/review.lock", "/verify.lock")))
        for name in names:
            _require(self.files[name]["size"] == 0 and fcntl is not None, "invalid legacy lock")
            with open_local_regular_file(self.root / name) as handle:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise LifecycleError("legacy writer lock held") from exc
                info = os.fstat(handle.fileno())
                self.bindings[name] = [info.st_dev, info.st_ino, info.st_ctime_ns]

    def check_state(self) -> dict:
        state = self.record(_STATE)
        validate_state_payload(state)
        _require("__state_base" not in state and not any(k.startswith("lifecycle_") for k in state),
                 "mixed legacy and lifecycle state")
        self.counts["runs"] = len(state["runs"])
        timing = state.get("run_timing", {})
        _require(isinstance(timing, dict), "invalid compact run history")
        ids = (*timing, *state["runs"])
        _require(len({k.casefold() for k in ids}) == len(ids) and all(
            _token(rid) and isinstance(row, dict) and row.get("id") == rid for rid, row in timing.items()
        ), "invalid or overlapping compact run history")
        self.counts["history"] += len(timing)
        for name in self.files:
            if (name.lower().startswith(".ai-task/state") and name.count("/") == 1
                    and name not in (_STATE, ".ai-task/state.lock")):
                self.counts["alternates"] += 1
                _require(self.files[name]["sha256"] == self.files[_STATE]["sha256"],
                         "alternate state conflicts with primary")
                self.holds.add("alternate state copy retained")
        if state.get("leases") or state.get("quota_reservations"):
            self.blockers.add("outstanding legacy lease or reservation")
        if state.get("review_queue"):
            self.blockers.add("outstanding legacy review")
        for row in state.get("wave_checkpoints", {}).values():
            self.counts["checkpoints"] += 1 + len(row.get("history", []))
            if not row.get("verdict"):
                self.blockers.add("unresolved wave checkpoint")
        return state["runs"]

    def registry(self, name: str) -> dict:
        if name not in self.files:
            return {}
        data = self.record(name)
        _version(data)
        if name == _ARTIFACTS:
            pins = data.get("pins")
            _require(isinstance(pins, list) and all(map(_token, pins)), "invalid legacy artifact pins")
            self.counts["pins"] += len(pins)
        items = data.get("outputs" if name == _OUTPUTS else "items")
        _require(isinstance(items, dict) and all(isinstance(item, dict) for item in items.values()),
                 "invalid legacy registry")
        return items

    def check_registries(self, runs: dict, policy: dict) -> set[str]:
        from ai_task.project_outputs import _outputs

        owners = set()
        for name, kind in ((_ARTIFACTS, "artifacts"), (_ARCHIVES, "archives")):
            for path, item in self.registry(name).items():
                self.remaining()
                self.counts[kind] += 1
                _require(path in self.files and not item.get("cleanup"), "missing or partially removed legacy item")
                if name == _ARTIFACTS:
                    _require(item.get("producer") != "workspace-package-v1" and "archive_identity" not in item,
                             "workspace package needs original identity")
                    _require(item.get("kind") in {"temporary", "protected", "preserved"}
                             and item.get("run_id") in runs, "invalid legacy artifact owner or class")
                    owners.add(item["run_id"])
                    if item.get("source_ref"):
                        ref = self.refs.get(item["source_ref"])
                        _require(ref and ref in (item.get("source_commit"), item.get("source_blob")),
                                 "legacy artifact Git ref missing or changed")
                else:
                    _validate_item(path, item)
                    _require(path.startswith(".ai-task/maintenance/") and
                             all(link in self.files for link in item.get("owner_links", [])),
                             "invalid legacy archive location or link")
                    if item.get("owner_run"):
                        owners.add(item["owner_run"])
                    self.counts["pins"] += int(item.get("pinned", False))
        _, declared = _outputs(policy)
        for group, output in self.registry(_OUTPUTS).items():
            spec = declared.get(group)
            _require(isinstance(spec, dict) and spec.get("root") == output.get("root")
                     and spec.get("producer") == output.get("producer"),
                     "legacy output registration disagrees with policy")
            generations = output.get("generations")
            _require(isinstance(generations, dict) and output.get("current_target") in generations,
                     "unknown legacy output generation")
            for path, row in generations.items():
                self.remaining()
                self.counts["outputs"] += 1
                _require(isinstance(row, dict) and self.files.get(path, {}).get("kind") == "dir"
                         and Path(path).parent.as_posix() == output["root"] and not row.get("cleanup"),
                         "missing or partially removed legacy output")
                info = (self.root / path).lstat()
                _require(row.get("directory_identity") == [info.st_dev, info.st_ino]
                         and all(p in self.files and p.startswith(path + "/") for p in row["protected_evidence"]),
                         "legacy output identity or protection mismatch")
            receipt = output.get("current_receipt")
            if receipt is not None:
                _require(receipt["path"] == spec.get("receipt_path") and receipt["generation"] == output["current_target"]
                         and self.files[receipt["path"]]["sha256"] == receipt["sha256"],
                         "legacy output receipt mismatch")
        if self.counts["pins"]:
            self.holds.add("legacy pins retained")
        if any(self.counts[key] for key in ("artifacts", "archives", "outputs")):
            self.holds.add("legacy registry items retained")
        return owners

    def check_receipt(self, name: str, rid: str, run: dict) -> None:
        data = self.record(name)
        self.counts["receipts"] += 1
        path = f".ai-task/worktrees/{rid}"
        if name.endswith("/worktree-creation.json"):
            _version(data, "schema_version")
            _require(data.get("phase") == "ready" and data.get("id") == rid
                     and data.get("task_id") == run["task_id"] and data.get("worktree_path") == path
                     and not _live(data.get("creator_pid")), "incomplete legacy worktree creation")
            if path in self.files:
                _require(run.get("worktree_path") == path and data.get("worktree_branch") == run.get("worktree_branch")
                         and not worktree_creation_identity_error(self.root, self.root / path, data),
                         "legacy worktree identity mismatch")
            else:
                _require(f".ai-task/runs/{rid}/worktree-removal.json" in self.files, "missing legacy worktree")
        else:
            _version(data)
            _require(data.get("phase") == "removed" and data.get("run_id") == rid
                     and data.get("original") == path and path not in self.files and not run.get("worktree_path"),
                     "incomplete legacy worktree removal")
            digest = data.get("creation_receipt_sha256")
            if digest is not None:
                _require(digest == self.files[f".ai-task/runs/{rid}/worktree-creation.json"]["sha256"],
                         "legacy worktree removal receipt mismatch")

    def check_progress(self, name: str) -> None:
        data = self.record(name)
        _version(data)
        if name.endswith("run-history.json"):
            _require(isinstance(data.get("selected"), list) and data["selected"] == data.get("removed"),
                     "unfinished legacy history removal")
            self.counts["history"] += len(data["removed"])
            return
        _require(isinstance(data.get("runs"), dict), "invalid legacy operation ledger")
        for row in data["runs"].values():
            _require(isinstance(row, dict), "invalid legacy operation")
            if name.endswith("legacy-adoption.json"):
                _require(row.get("complete") is True, "unfinished legacy adoption")
            elif row.get("checkpoint") or row.get("phase") not in {"removed", "recovered"}:
                self.blockers.add("unfinished legacy worktree operation")

    def check_evidence(self, runs: dict, owners: set[str]) -> None:
        from ai_task.preservation import _validate
        from ai_task.run_snapshots import load_run_snapshot

        progress = {
            ".ai-task/cleanup/worktree-maintenance.json", ".ai-task/cleanup/legacy-adoption.json",
            ".ai-task/cleanup/run-history.json",
        }
        for name, row in self.files.items():
            self.remaining()
            if not name.startswith(".ai-task/") or (name.endswith("/.gitkeep") and row["size"] == 0
                                                     and name.count("/") == 2 and row["kind"] == "file"):
                continue
            parts = name.split("/")
            if name in progress:
                self.check_progress(name)
            elif name.startswith(".ai-task/cleanup/captures/") and len(parts) == 4:
                self.counts["checkpoints"] += 1
                self.blockers.add("unresolved legacy capture checkpoint")
            elif name.startswith(".ai-task/preserved/") and row["kind"] == "file":
                _require(len(parts) == 4 and name.endswith(".json"), "unknown preservation record")
                rid = parts[2]
                saved = self.record(name)
                _version(saved)
                _require(saved.get("run_id") == rid and saved.get("ref") == f"refs/ai-task/preserved/{rid}/{parts[3][:-5]}",
                         "legacy preservation identity mismatch")
                _validate(self.root, saved, deadline=self.deadline, blobs_verified=True)
                self.counts["preserved"] += 1
                owners.add(rid)
            elif len(parts) >= 3 and parts[1] == "runs":
                rid = parts[2]
                if len(parts) == 3:
                    self.counts["history"] += 1
                elif parts[3:] != ["packet.md"]:
                    owners.add(rid)
                if len(parts) == 4 and parts[3] in ("worktree-creation.json", "worktree-removal.json"):
                    _require(rid in runs, "orphan legacy worktree receipt")
                    self.check_receipt(name, rid, runs[rid])
                elif len(parts) == 4 and parts[3] == "input-snapshot.json":
                    snapshot = self.record(name)
                    _version(snapshot)
                    _require(snapshot == load_run_snapshot(self.root, name, deadline=self.deadline),
                             "inconsistent legacy snapshot")
                    self.counts["snapshots"] += 1
                elif len(parts) == 4 and parts[3].endswith("-recovery.json"):
                    self.blockers.add("legacy recovery requires inspection")
            elif name.endswith(".jsonl") and len(parts) == 2:
                self.counts["history"] += len(self.read(name).splitlines())
            elif len(parts) >= 3 and parts[1] in {"cleanup", "maintenance", "worktrees", "reports", "packets"}:
                if name not in (_ARCHIVES, _OUTPUTS) and name not in _LOCKS:
                    self.holds.add("legacy runtime data retained")
            elif len(parts) == 2 and parts[1] not in {
                "config.toml", "policies", "state.json", "state.lock", "policy-hashes.json",
                "docs", "scripts", "cleanup", "maintenance", "runs", "preserved", "worktrees", "packets", "reports",
                "artifact-lifecycle.json",
            }:
                self.holds.add("unclassified local data retained")
        if self.counts["history"] or self.counts["preserved"] or self.counts["snapshots"]:
            self.holds.add("legacy evidence and history retained")

    def check_runs(self, runs: dict, owners: set[str], trees: set[str]) -> None:
        for ref in self.refs:
            parts = ref.split("/")
            if ref.startswith(("refs/ai-task/", "refs/heads/ai-task/")):
                self.holds.add("legacy Git refs retained")
            if len(parts) >= 4 and parts[1] == "ai-task":
                owners.add(parts[3])
        for rid, run in runs.items():
            self.remaining()
            _require(_token(rid) and run.get("id") == rid and _token(run.get("task_id")),
                     "invalid legacy run identity")
            _require(run.get("status") in _TERMINAL and not _live(run.get("pid"))
                     and run.get("verify_status") != "verifying", "unfinished or unknown legacy run")
            if any(run.get(key) for key in ("pinned", "protected", "keep_worktree", "pending_acceptance")):
                self.holds.add("protected legacy runs retained")
            if run.get("pinned"):
                self.counts["pins"] += 1
            _require(not any(session.get("status") == "unfinished"
                             for session in run.get("review_sessions", {}).values()), "legacy review remains active")
            path = f".ai-task/worktrees/{rid}"
            tree = run.get("worktree_path")
            branch = run.get("worktree_branch")
            _require(tree in (None, path) and (branch is None or (branch.startswith("ai-task/")
                     and _token(branch.removeprefix("ai-task/")))),
                     "invalid or external legacy checkout")
            if run.get("run_dir") is not None:
                _require(run["run_dir"] == f".ai-task/runs/{rid}" and run["run_dir"] in self.files,
                         "missing or contradictory legacy run directory")
            if run["status"] == "dry_run":
                planned = planned_branch(run["task_id"], rid)
                traces = ("pid", "started_at", "finished_at", "completed_at", "scope_guard", "verdict",
                          "verify_status", "attempts", "exit_code", "cleared_ownership_fields", "worker_started_at",
                          "accepted_commit", "review_sessions", "delivery_events", "worker_result_at",
                          "worker_finished_at", "worker_receipt_at", "worktree_resource", "packet_resource",
                          "log_resource", "transition_id", "worker_pid")
                _require(rid not in owners and path not in self.files and branch in (None, planned)
                         and bool(tree) == bool(branch) and "refs/heads/" + planned not in self.refs
                         and all(run.get(key) is None for key in traces), "legacy dry_run has issuance evidence")
                self.counts["dry_run_plans"] += 1
            elif tree:
                _require(tree in trees and branch and "refs/heads/" + branch in self.refs,
                         "missing legacy worktree or branch")
                if self.linked:
                    _require(self.linked[str(self.root / tree)]["ref"] == "refs/heads/" + branch,
                             "legacy branch and linked checkout disagree")
            guard = run.get("scope_guard", {})
            if "snapshot_manifest" in guard or "snapshot_tree" in guard:
                name = f".ai-task/runs/{rid}/input-snapshot.json"
                _require(guard.get("snapshot_manifest") == name and guard.get("snapshot_tree") == self.record(name)["tree"],
                         "legacy scope snapshot mismatch")
        if runs:
            self.holds.add("legacy runs retained without resource authority")

    def inspect(self, *, transition: bool, reserve: bool, offline: bool = False, linked: tuple[str, ...] = ()) -> None:
        self.remaining()
        root = self.root
        _require(root == root.resolve() and not _GIT_CHECKOUT_OVERRIDES.intersection(os.environ),
                 "ambiguous migration root or Git environment")
        _require(transition or not present(root / ".git/.ai-task-transition"), "migration already in progress")
        try:
            if linked:
                _require(offline, "linked migration requires offline mode")
                project = project_mode._resolve(root)
                _require(project.root == root and project.common == root / ".git" and project.mode == "legacy",
                         "expected primary legacy checkout")
                project_mode.linked_admins(project.common, include_linked=linked)
                project_mode.validate_state(project)
            else:
                project = resolve_project(root, strict_registration=True, describe_conflicts=True)
        except LinkedStateConflict as conflict:
            # Even an empty second journal vetoes the operation. Only the primary
            # journal may be read, so stop before hashing the directory tree.
            from ai_task.resume_plan import _state

            primary = project_mode.Project(root, root / ".git")
            before = project_mode.state_version(primary)
            validate_state_payload(_state(root))
            _require(before == project_mode.state_version(primary), "legacy coordinator changed")
            self.conflicts = list(map(str, conflict.checkouts))
            self.blockers.add("second state in linked worktree")
            return
        _require(project.root == root and project.mode == "legacy" and project.common == root / ".git",
                 "migration requires the primary legacy Git checkout")
        _require(not present(project.common / "ai-task-transition.json"), "Git transition marker already present")
        legacy_directory(root / ".ai-task", offline=offline)
        self.bindings = {name: project_mode._identity(root / name) for name in (".", ".ai-task", ".git")}
        self.bindings[_STATE] = project_mode.state_version(project)
        self.files = migration_copy.manifest(root, deadline=self.deadline)
        # APFS may resolve an alternative spelling to the same entry. Never
        # classify it as unknown data while the runtime treats it as authoritative.
        reserved = {_ARTIFACTS, _ARCHIVES, _OUTPUTS, *_LOCKS, _STATE, ".ai-task", ".git",
                    ".ai-task/config.toml", ".ai-task/policies", ".ai-task/policy-hashes.json",
                    ".ai-task/runs", ".ai-task/cleanup", ".ai-task/worktrees", ".ai-task/preserved",
                    ".ai-task/cleanup/legacy-adoption.json", ".ai-task/cleanup/run-history.json",
                    ".ai-task/cleanup/worktree-maintenance.json", ".ai-task/cleanup/captures"}
        for path in reserved:
            _require(not present(root / path) or path in self.files, "ambiguous migration metadata spelling")
        for path in self.files:
            if path.casefold().startswith(".ai-task/runs/"):
                leaf = path.rsplit("/", 1)[1]
                if leaf.casefold() in {"worktree-creation.json", "worktree-removal.json", "input-snapshot.json",
                                        "review.lock", "verify.lock"}:
                    _require(leaf == leaf.casefold(), "ambiguous run evidence spelling")
        self.counts["files"] = sum(row["kind"] == "file" for row in self.files.values())
        self.counts["directories"] = len(self.files) - self.counts["files"]
        # The staging copy also needs its own trial restore.
        runtime = {name: row for name, row in self.files.items() if name.startswith(".ai-task/")}
        self.required = migration_copy.required_bytes(self.files) + migration_copy.required_bytes(runtime)
        self.check_locks()
        policy = self.check_config()
        runs = self.check_state()
        trees = self.check_git(project.common, linked)
        if reserve and shutil.disk_usage(root).free < self.required:
            self.blockers.add("insufficient space for backup and restoration")
        if trees and not linked:
            self.blockers.add("linked worktree restore bindings unsupported")
        owners = self.check_registries(runs, policy)
        self.check_evidence(runs, owners)
        self.check_runs(runs, owners, trees)
        _require(self.bindings[_STATE] == project_mode.state_version(project), "legacy state replaced during plan")
        self.remaining()

    def report(self) -> dict:
        result = {
            "source_mode": "legacy", "target_mode": "v2", "versions": {"state": 1, "min_writer": 2},
            "counts": dict(self.counts), "required_bytes": self.required,
            "blockers": sorted(self.blockers), "holds": sorted(self.holds),
            "conflicting_worktrees": self.conflicts, "manifest": self.files,
        }
        if self.linked:
            result["linked_worktrees"] = self.linked
        revision = [str(self.root), self.bindings, self.refs, result]
        result["plan_id"] = hashlib.sha256(json.dumps(revision, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return result


def plan(root: Path, *, deadline: float, _transition: bool = False, _reserve: bool = True,
         offline: bool = False, linked: tuple[str, ...] = ()) -> dict:
    """Only apply may skip its own control directory and already reserved backup space."""
    inventory = _Inventory(root, deadline)
    try:
        inventory.inspect(transition=_transition, reserve=_reserve, offline=offline, linked=linked)
    except LifecycleError as exc:
        inventory.blockers.add(str(exc))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            OverflowError, subprocess.SubprocessError, SystemExit):
        inventory.blockers.add("cannot verify complete legacy inventory")
    return inventory.report()


def check_restored_git(root: Path, restored: Path, *, deadline: float) -> None:
    """Compare Git's own interpretation, including staged versions and reachable objects."""
    source = _Inventory(root, deadline)
    copy = _Inventory(restored, deadline)
    copy.git("fsck", "--full", "--no-dangling")
    for command in (("for-each-ref", "--format=%(refname) %(objectname) %(symref)"),
                    ("ls-files", "--stage", "-z"), ("rev-parse", "--verify", "HEAD^{commit}")):
        _require(source.git(*command) == copy.git(*command), "restored Git reader disagrees")
