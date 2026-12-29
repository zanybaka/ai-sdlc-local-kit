"""Advisory continuation inventory. No runtime refresh, leases, packets or dispatch."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path

from ai_task._shared import pid_alive
from ai_task.backlog import (
    Task,
    archive_id_sources,
    parse_backlog,
    parse_backlog_blocks,
    task_metadata,
)
from ai_task.delivery_timing import checkpoint_for_run, wave_checkpoint_delivery_stage
from ai_task.local_storage import (
    decode_evidence,
    linked_worktree_registration,
    read_local_regular_file,
    worktree_creation_identity_error,
)
from ai_task.policy import VERIFY_POLICY_RECEIPT_LIMIT, loads_policy_toml
from ai_task.project_mode import (
    LifecycleError,
    LinkedStateConflict,
    Project,
    ordinary_waves,
    present,
    validate_state_payload,
    working_v2,
)
from ai_task.retention import accepted_run
from ai_task.runs import WORKTREE_PASS_BYTES, planned_branch
from ai_task.state import (
    STATE_META_BASE_KEY,
    STATE_SCHEMA,
    requested_root,
    selected_root,
    state_path,
)
from ai_task.state_files import _fingerprint, alternate_state_audit
from ai_task.verify import (
    _GIT_CHECKOUT_OVERRIDES,
    VERIFY_RECEIPT_ID,
    _configured_verify_report,
    _receipt_from_runs,
    configured_verify_recipe_digest,
    observe_verify_receipt_inputs,
    resolve_verify_inputs,
    resolve_verify_profile,
    verify_input_environment,
    verify_profile_commands,
    verify_profile_preparation,
    verify_profiles,
    verify_settings,
)

_ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError)
_OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_ACTIVE = {"running", "paused", "waiting_quota", "fixing", "needs_recovery", "needs_review"}


_TERMINAL = {"done", "stopped", "failed", "superseded", "quota_blocked", "backend_unusable"}


def _git(cwd: Path, *args: str, data: bytes | None = None, allow_one: bool = False) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *args],
        cwd=cwd, env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
                      "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": ""},
        input=data or b"", timeout=10, capture_output=True, check=False,
    )
    if result.returncode == 1 and allow_one:
        return b""
    result.check_returncode()
    return result.stdout


def _changes(cwd: Path) -> dict:
    # As in configured_verify_checkout, never invoke a project clean filter.
    entries = _git(cwd, "ls-files", "-s", "-v", "-z").split(b"\0")
    paths = []
    for entry in filter(None, entries):
        if not entry.startswith(b"H ") or entry.startswith(b"H 160000 "):
            raise ValueError("hidden, unmerged or submodule entries")
        paths.append(entry.split(b"\t", 1)[1])
    filters = _git(cwd, "config", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$", allow_one=True)
    if paths and filters:
        drivers = {key.removeprefix(b"filter.").rsplit(b".", 1)[0] for key in filters.splitlines()}
        attrs = _git(cwd, "check-attr", "--stdin", "-z", "filter", data=b"\0".join(paths) + b"\0")
        if drivers.intersection(attrs.split(b"\0")[2::3]):
            raise ValueError("filtered checkout")
    rows = _git(cwd, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all").split(b"\0")
    return {"staged": sum(row[:1] not in (b"", b" ", b"?") for row in rows),
            "unstaged": sum(row[1:2] not in (b"", b" ", b"?") for row in rows),
            "untracked": sum(row.startswith(b"??") for row in rows)}


def _checkout(root: Path, run: dict, branch: str, head: str, *, imported: bool = False) -> dict:
    rid = run["id"]
    rel = f".ai-task/worktrees/{rid}"
    if run.get("worktree_path") != rel or run.get("worktree_branch") != branch:
        raise ValueError("foreign checkout")
    cwd = root / rel
    admin, files = linked_worktree_registration(root, cwd)
    if files[admin / "HEAD"].strip() != f"ref: refs/heads/{branch}".encode() or (admin / "locked").exists():
        raise ValueError("branch mismatch or locked checkout")
    directory = root / ".ai-task" / "runs" / rid
    if directory.resolve() != directory:
        raise ValueError("redirected run directory")
    if os.path.lexists(directory / "worktree-removal.json"):
        raise ValueError("removal receipt with a live checkout")
    path = directory / "worktree-creation.json"
    raw = read_local_regular_file(path, 16384) if os.path.lexists(path) else None
    transferred = False
    if imported:
        from ai_task.migration import imported_creation

        transferred = imported_creation(root, cwd, raw)
    if raw is not None:
        receipt = decode_evidence(raw)
        if (receipt.get("phase") != "ready" or receipt.get("schema_version") != 1
                or any(receipt.get(k) != run[k] for k in ("id", "task_id", "worktree_path", "worktree_branch"))
                or (not transferred and worktree_creation_identity_error(root, cwd, receipt))):
            raise ValueError("unconfirmed creation")
    changes = _changes(cwd)
    if transferred and not imported_creation(root, cwd, read_local_regular_file(path, 16384)):
        raise ValueError("transferred checkout changed during inspection")
    if linked_worktree_registration(root, cwd) != (admin, files) or _git(cwd, "rev-parse", "HEAD").decode().strip() != head:
        raise ValueError("checkout changed during inspection")
    return changes


def _state(root: Path) -> dict:
    if ((root / ".ai-task").is_symlink() or os.path.lexists(root / ".ai-task/lifecycle")
            or state_path(root).lstat().st_nlink != 1):
        raise ValueError("redirected runtime")
    state = decode_evidence(read_local_regular_file(state_path(root), WORKTREE_PASS_BYTES))
    if STATE_META_BASE_KEY in state or any(key.startswith("lifecycle_") for key in state):
        raise ValueError("mixed legacy and lifecycle state")
    _validate_inventory(root, state)
    return state


def _validate_inventory(root: Path, state: dict) -> None:
    if (type(state.get("schema_version")) is not int or state["schema_version"] != STATE_SCHEMA or not isinstance(state.get("review_queue"), list)
            or not isinstance(state.get("leases"), dict) or not isinstance(state.get("runs"), dict)
            or not alternate_state_audit(root, max_entries=10000, checked_state=state)["safe_for_mutation"]):
        raise ValueError("ambiguous state")
    for rid, run in state["runs"].items():
        if (not VERIFY_RECEIPT_ID.fullmatch(rid) or run.get("id") != rid
                or not VERIFY_RECEIPT_ID.fullmatch(run.get("task_id", ""))
                or not all(isinstance(run.get(key), (str, type(None))) for key in
                           ("status", "verdict", "verify_status", "worktree_branch", "worktree_path"))):
            raise ValueError("ambiguous run")


def _check_issuances(store, runs: dict, issues: list[str]) -> None:
    """Check earlier attempts as well as the publication's head."""
    from ai_task import state_index
    from ai_task.resource_journal import _row, canonical_json

    with store._transaction(write=False) as db:
        if db.execute("SELECT 1 FROM operations WHERE phase NOT IN ('confirmed','cancelled')").fetchone():
            issues.append("unfinished_operation")
        if db.execute("SELECT count(*) FROM state_runs").fetchone()[0] != len(runs):
            raise LifecycleError("unmatched indexed issuance")
        if db.execute("SELECT count(*) FROM plans").fetchone()[0] != len(runs):
            issues.append("unconfirmed_plan")
        for rid, run in runs.items():
            op = _row(db.execute("SELECT * FROM operations WHERE operation_id=?", (run["transition_id"],)).fetchone())
            decision = db.execute("SELECT * FROM acceptances WHERE run=?", (rid,)).fetchone()
            state_index.check_record(db, store.project, op, dict(decision) if decision else None)
            if rid != run["id"] or canonical_json(state_index._record(op)) != canonical_json(run):
                raise LifecycleError("stale issuance projection")
            packet = _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (op["resource_id"],)).fetchone())
            plan = db.execute("SELECT * FROM plans WHERE run=? AND attempt='1'", (rid,)).fetchone()
            if (not plan or plan["dry_run"] not in (0, 1)
                    or dict(plan, dry_run=bool(plan["dry_run"])) != packet["policy"]["plan"]):
                raise LifecycleError("plan differs from confirmed issuance")


def _release_proof(store, row, run, view):
    """Verify the original release independently of later retention decisions."""
    from ai_task import issuance
    from ai_task.project_mode import _identity, _private
    from ai_task.resource_journal import canonical_json

    project = store.project
    rid = row["resource_id"]
    issue = store.find_operation(rid, "issue", 1)
    op = store.find_operation(rid, "preserve", 1)
    accepted = run["status"] == "done" and run["verdict"] == "approve"
    if not accepted and view and op and ordinary_waves(project):
        from ai_task.worker_retirement import rework_proof, successor

        later = successor(view, run)
        proof = rework_proof(run, later)
        accepted = proof and proof == op["preconditions"].get("rework") and proof["revision"] == op["receipt"]["head"]
    if (not accepted or not issue or issue["phase"] != "confirmed" or not op or op["phase"] != "confirmed"
            or op["epoch"] != project.epoch or op["expected_revision"] != issue["revision"]
            or row["revision"] != issue["revision"] + 1):
        raise LifecycleError("unconfirmed worktree retirement")
    # The state index already binds the issued path, branch, resource and producer.
    original = dict(row, status="live", revision=issue["revision"])
    issuance._verify_receipt(store, original, issue, row["identity"])
    exit_file = project.directory / issue["operation_id"] / "exit.json"
    marker = read_local_regular_file(exit_file, 16384, expected=_private(exit_file))
    cursor = op["cursor"]
    archive = cursor["archive"]
    before = op["preconditions"]["inventory"]
    admin = project.common / "worktrees" / before["admin"]
    source = project.root / row["path"]
    if (issuance._hash(marker) != row["identity"]["exit"]
            or _identity(source.parent) != issue["preconditions"]["parent"]
            or admin.parent != project.common / "worktrees" or admin.name in (".", "..")
            or present(source) or present(admin)):
        raise LifecycleError("released worktree or registration changed")
    digest = issuance._digest(archive)
    removed = {"before": before, "after": {"checkout": False, "registration": False},
               "archive": digest, "restored": cursor["restored"]}
    if (cursor["pending"] is not None or cursor["done"]["remove"] != issuance._digest(removed)
            or any(cursor["done"][key] != digest for key in ("objects", "refs", "receipt", "restore"))
            or archive["operation_id"] != op["operation_id"] or archive["epoch"] != project.epoch
            or archive["resource_id"] != rid or archive["owner"] != run["id"]
            or archive["fingerprint"] != op["preconditions"]["fingerprint"] or archive["head"] != before["head"]
            or canonical_json(op["last_update"]["receipt"]) != canonical_json(op["receipt"])
            or canonical_json(op["receipt"]) != canonical_json({**archive, "released": True, "kind": "worktree"})):
        raise LifecycleError("invalid worktree retirement receipt")
    return op


def _released_tree(store, row: dict, run: dict, *, deadline: float, view=None, retired=None, branch_retired=False) -> str:
    from ai_task import archive_retirement, tree_archive
    from ai_task.project_mode import _identity

    project = store.project
    op = _release_proof(store, row, run, view)
    cursor = op["cursor"]
    archive = cursor["archive"]
    if retired is not None:
        archive_retirement.resume(project, retired, row, op, view, run, deadline, branch_retired=branch_retired)
        return archive["head"]
    target = project.directory / (op["operation_id"] + ".restored")
    if "retired_trial" not in cursor and (not present(target) or _identity(target) != cursor["restored"]):
        raise LifecycleError("missing or replaced worktree restoration")
    tree_archive.check_trial(project.root, archive, target, cursor, deadline=deadline)
    return archive["head"]


def _missing_tree(store, row, issued, run):
    from ai_task import external_worktrees, issuance, worker_retirement

    project = store.project
    key = issued["id"]
    path = project.root / row["path"]
    if present(path):
        return None
    admin = project.common / "worktrees" / key
    op = store.find_operation(row["resource_id"], "issue", 1)
    if (row["status"] != "live" or row["kind"] != "worktree" or row["producer"] != key
            or not op or op["phase"] != "confirmed" or row["path"] != issued["worktree_path"]
            or row["path"] != f".ai-task/worktrees/{key}" or path.resolve() != path
            or admin.resolve() != admin or present(admin)):
        raise LifecycleError("conflicting worktree identity or registration, preserve all copies")
    issuance._verify_receipt(store, row, op, row["identity"])
    item = {"run_id": key, "task_id": issued["task_id"], "status": run["status"],
            "resource_id": row["resource_id"], "path": row["path"], "verify_revision": None}
    if run.get("verify_checkout_receipt"):
        checkout = worker_retirement._verified(project.root, run)
        external_worktrees._owner(row["identity"], checkout)
        item["verify_revision"] = checkout["revision"]
    return item


def _compare_worktrees(filename, missing):
    """Read two columns only. CSV paths and commands are never followed."""
    from ai_task import issuance

    path = Path(filename)
    if not path.is_absolute():
        raise LifecycleError("expected an absolute worktree evidence path")
    rows = {item["run_id"]: item for item in missing}
    reader = csv.DictReader(io.StringIO(issuance._input(path, 4 * 1024**2).decode("utf-8-sig")), strict=True)
    try:
        fields = reader.fieldnames or []
        if not {"run_id", "commit"} <= set(fields) or len(fields) != len(set(fields)):
            raise LifecycleError("expected unique run_id and commit columns")
        for line in reader:
            item = rows.pop(line["run_id"], None)
            sha = line["commit"]
            if not item or None in line or None in line.values() or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", sha):
                raise LifecycleError("unexpected, duplicate or invalid worktree evidence")
            revision = item["verify_revision"]
            item["comparison"] = "no_verify" if not revision else "match" if sha == revision else "mismatch"
    except csv.Error as exc:
        raise LifecycleError("invalid worktree evidence CSV") from exc
    if rows or not missing:
        raise LifecycleError("expected the exact set of missing worktrees")


def _v2_report(project: Project, originals: set[str], *, evidence=None) -> dict:
    """Keep immutable imported history out of the workflow and Verify source maps."""
    from ai_task import (
        inplace_access,
        issuance,
        run_acceptance,
        runtime_state,
        state_index,
        writer_barrier,
    )
    from ai_task.resource_journal import Journal

    root = project.root
    if not working_v2(project) or not project.common or not project.worktrees:
        raise LifecycleError("resume-plan needs an ordinary v2 Git coordinator with worktrees")
    with runtime_state.maintenance(project, timeout=0, read_only=True):
        context = inplace_access.inspect(project, planning=True)
        store = Journal(root, timeout=0, indexed=True)
        if store.project != project:
            raise LifecycleError("stale project binding")
        # An in-flight writer can finish during Git inspection. Check the
        # publication and journal again without holding state across Git.
        with issuance.state_lock_v2(project, read_only=True):
            version = _fingerprint(project.database)
            raw = runtime_state._snapshot(store).state
            view = runtime_state.project_view(raw)
            history = raw.get("lifecycle_legacy", {})
            if ((project.generation == 2 and history.get("workflow") != "one-way-v1")
                    or (project.generation == 1 and "lifecycle_legacy" in raw)):
                raise LifecycleError("unconfirmed one-way migration")
            imported = history.get("runs", {})
            statuses = _TERMINAL | {"dry_run"}
            if context:
                if history.get("history") != context:
                    raise LifecycleError("unverified historical receipt")
                statuses.update(("needs_review", "needs_recovery"))
                # The historical queue is for display, never for a new worker.
                view["review_queue"] = [*view["review_queue"], *history.get("review_queue", [])]
            if ({rid.casefold() for rid in imported} & {rid.casefold() for rid in view["runs"]}
                    or any(run.get("status") not in statuses for run in imported.values())):
                raise LifecycleError("ambiguous legacy history")
            barrier = writer_barrier.barrier_status(store)
            issues = []
            if barrier["phase"] != "open" or barrier["active"]:
                issues.append("unresolved_writer")
            _check_issuances(store, raw["runs"], issues)
        sources = {rid: {"source": "legacy_history"} for rid in imported}
        released = {}
        deadline = time.monotonic() + 30
        if project.generation == 2:
            from ai_task import legacy_retirement, migration

            if present(legacy_retirement.folder(root)):
                record = migration._active_record(project)
                retired, _ = legacy_retirement.completed(project, record, deadline)
                for name in retired["trees"]:
                    rid = Path(name).name
                    if rid not in imported or root / imported[rid]["worktree_path"] != Path(name):
                        raise LifecycleError("unverified retired legacy attempt")
                    released[rid] = record["linked"][name]["head"]
                    sources[rid]["worktree_status"] = "released"
        from ai_task import archive_retirement, branch_retirement
        from ai_task.external_worktrees import retained_heads
        from ai_task.worktree_finalization import resume_heads

        finalized = resume_heads(store, raw, deadline)
        external = {} if finalized else retained_heads(store, raw, deadline)
        retired = archive_retirement.recorded(store)
        branches = branch_retirement.recorded(store, deadline)
        retired_runs = set()
        missing = []
        for rid, run in raw["runs"].items():
            sources[rid] = {"source": "v2"}
            for key in ("packet_resource", "log_resource"):
                resource = run[key]
                issuance.validate_run_file(store, store.resource(resource), store.find_operation(resource, "issue", 1))
            if run["worktree_resource"]:
                tree = store.resource(run["worktree_resource"])
                if tree["status"] == "released":
                    item = retired.pop(tree["resource_id"], None)
                    if item:
                        if rid in finalized:
                            raise LifecycleError("conflicting worktree retirement")
                        sources[rid]["archive_status"] = "retired"
                    branch = branches.pop(tree["resource_id"], None)
                    released[rid] = finalized.get(rid) or _released_tree(
                        store, tree, view["runs"][rid], deadline=deadline, view=view, retired=item,
                        branch_retired=branch is not None)
                    if branch:
                        if branch["run"] != rid or branch["head"] != released[rid]:
                            raise LifecycleError("conflicting branch retirement")
                        retired_runs.add(rid)
                        sources[rid].update(branch_status="retired", retained_ref=branch["retained_ref"])
                    sources[rid]["worktree_status"] = "released"
                elif rid in external:
                    # Reuse the absent registration and ref checks, never count a release.
                    released[rid] = external[rid]
                    sources[rid]["worktree_status"] = "external"
                elif context and (absent := _missing_tree(store, tree, run, view["runs"][rid])):
                    missing.append(absent)
                    sources[rid]["worktree_status"] = "missing"
                else:
                    run_acceptance._host_tree(store, run)
                sources[rid]["worktree_generation"] = tree["generation"]
        if retired or branches:
            raise LifecycleError("unmatched archive or branch retirement")
        if context:
            issues.extend(context["dispatch_blockers"])
        if evidence is not None:
            _compare_worktrees(evidence, missing)
        if missing:
            issues.append("missing_worktrees")
        review, corroborated, dependency = None, set(), None
        if context:
            from ai_task import history_dependency, history_reconciliation

            review, corroborated = history_reconciliation.reviewed(project, imported, context, deadline)
            if present(history_dependency.path(project)):
                dependency = history_dependency.current(project, context, inplace_access.cards_for_holds(root), deadline)
                review["dependency_only"] = {"task": dependency["task"], "affected": sorted(dependency["edges"])}
        report = _report(root, originals, state=view, history=imported, issues=issues, released=released,
                         retired_runs=retired_runs, held_tasks=set(context["blocked_tasks"]) if context else set(),
                         checked_holds=set((review or {}).get("checked_holds", ())),
                         corroborated=corroborated if review else None, dependency=dependency)
        if review:
            report["historical_review"] = dict(review, consistent_closed=report.pop("_consistent_closed"))
        if context:
            report["legacy_history"] = inplace_access.public(context)
        if external:
            report["external_worktrees"] = sorted(external)
        if missing:
            report["missing_worktrees"] = sorted(missing, key=lambda x: x["run_id"])
            if evidence is not None:
                report["worktree_comparison"] = dict(Counter(item["comparison"] for item in missing))
        for task in report["tasks"]:
            for attempt in task["attempts"]:
                attempt.update(sources[attempt["id"]])
                if attempt.get("worktree_status") in ("missing", "external"):
                    attempt["reuse_source"] = False
        with issuance.state_lock_v2(project, read_only=True):
            for item in missing:
                if present(root / item["path"]) or present(project.common / "worktrees" / item["run_id"]):
                    raise LifecycleError("missing worktree changed during inspection")
            state_index.check(store, allow_protected=True)
            if version != _fingerprint(project.database) or barrier != writer_barrier.barrier_status(store):
                raise LifecycleError("journal changed during inspection")
        return dict(report, mode="v2", generation=project.generation, epoch=project.epoch, writer_barrier=barrier)


def _policy(root: Path) -> tuple[dict, str, str] | None:
    # Parse only local Verify settings, without backend discovery or probes.
    app = root / ".ai-task"
    try:
        config = loads_policy_toml(read_local_regular_file(app / "config.toml", VERIFY_POLICY_RECEIPT_LIMIT).decode())
        name = config.get("default_policy", "default")
        if not VERIFY_RECEIPT_ID.fullmatch(name) or (app / "policies").is_symlink():
            return None
        raw = read_local_regular_file(app / "policies" / f"{name}.toml", VERIFY_POLICY_RECEIPT_LIMIT)
        return loads_policy_toml(raw.decode()), name, hashlib.sha256(raw).hexdigest()
    except (*_ERRORS, SystemExit):
        return None


def _safe_verify_directory(root: Path, run: dict) -> bool:
    rid = run["id"]
    directory = root / ".ai-task" / "runs" / rid
    if (run.get("run_dir") != f".ai-task/runs/{rid}" or directory.resolve() != directory
            or not directory.is_dir()):
        return False
    return all(not os.path.lexists(path) or (
        not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1
    ) for path in (directory / "verify.lock", directory / "verify-report.md"))


def _verify_candidate(root: Path, task: Task, run: dict, state: dict, policy, row: dict, *,
                      historical: bool = False) -> None:
    rid = run["id"]
    if policy is None or not verify_settings(policy[0]).get("enabled", True):
        row["issues"].append("verify_policy_unavailable")
        return
    settings, name, digest = policy
    try:
        profile, _ = resolve_verify_profile(settings, task=task, run_record=None, cli_profile=None)
        recipe = configured_verify_recipe_digest(
            verify_profile_preparation(settings, profile), verify_profile_commands(settings, profile),
        )
        config = verify_profiles(settings)[profile]
    except SystemExit:
        row["issues"].append("verify_profile_unavailable")
        return
    row["expected_profile"] = profile
    row["policy"] = name
    if historical:
        # Display current policy only. Never resolve a recorded path or use
        # an imported receipt as proof for a new worker.
        if "required_inputs" not in config:
            row["inputs"] = None
        return
    if "required_inputs" in config and not run.get("verify_inputs"):
        row["select_inputs"] = True
        return
    try:
        inputs, _, _ = resolve_verify_inputs(profile, config, root / row["checkout"], run,
                                              test_paths=None, preparation_mode=None, replace=False)
        observed = observe_verify_receipt_inputs(config, inputs, verify_input_environment(inputs) if inputs else None)
    except SystemExit:
        row["select_inputs"] = True
        return
    if not VERIFY_RECEIPT_ID.fullmatch(profile) or not recipe or observed is None:
        row["issues"].append("verify_recipe_unavailable")
        return
    row["inputs"] = inputs
    if run.get("verify_status") == "passed" and run.get("verify_checkout_receipt") and not any(row["changes"].values()):
        proof = _receipt_from_runs(root, rid, 2, None, state["runs"])
        row["verify_current"] = (
            proof.get("status") == "passed" and proof["revision"] == row["head"]
            and proof["profile"] == profile and proof["policy"] == name and proof["policy_sha256"] == digest
            and proof["recipe_sha256"] == recipe and proof["inputs_sha256"] == observed[0]
        )


def _legacy_verify_confirmed(root: Path, run: dict) -> bool:
    """A retained report can corroborate history, never authorize proof reuse."""
    proof = run.get("verify_proof_sha256")
    receipt = run.get("verify_checkout_receipt")
    if not (proof or receipt or run.get("verify_report") or run.get("verify_status") in ("passed", "failed")):
        return True
    try:
        if not _safe_verify_directory(root, run):
            return False
        expected = [proof] if proof else []
        if receipt is not None:
            expected.append(receipt["report_sha256"])
        digest = hashlib.sha256(_configured_verify_report(root, run["id"], run)).hexdigest()
        return bool(expected) and all(sha == digest for sha in expected)
    except _ERRORS:
        return False


def _attempt(root: Path, task: Task, run: dict, refs: dict, base: str, state: dict, policy, *,
             historical_issues: list[str] | None = None, released: bool = False) -> dict:
    rid = run["id"]
    branch = planned_branch(run["task_id"], rid)
    head = None if "ambiguous_branch" in (historical_issues or ()) else refs.get(branch)
    row = {key: run.get(key) for key in ("id", "status", "verdict", "verify_status")}
    if run.get("status") == "dry_run":
        return {**row, "branch": run.get("worktree_branch"), "reuse_source": False}
    row["verify_profile"] = run.get("verify_profile")
    row.update(branch=run.get("worktree_branch") or (branch if head else None), head=head,
               changes=None, ahead=None, verify_current=False, issues=list(historical_issues or ()), accepted_commit=None)
    directory = root / ".ai-task" / "runs" / rid
    row["evidence"] = [str(path.relative_to(root)) for name in ("verify-report.md", "review-findings.md", "final.md")
                       if (path := directory / name).resolve() == path and path.is_file()]
    row["reuse_source"] = bool(
        not released and historical_issues is None and run.get("verify_status") == "passed" and run.get("verify_proof_sha256")
        and run.get("run_dir") == f".ai-task/runs/{rid}" and run.get("verify_report") in row["evidence"]
        and not run.get("retired_at") and run.get("status") != "superseded"
    )
    if row["reuse_source"]:
        try:
            digest = hashlib.sha256(_configured_verify_report(root, rid, run)).hexdigest()
            row["reuse_source"] = digest == run["verify_proof_sha256"]
        except _ERRORS:
            row["reuse_source"] = False
    if run.get("status") == "needs_review":
        if not _safe_verify_directory(root, run):
            row["issues"].append("unsafe_run_directory")
        for key in ("pid", "sync_controller_pid", "native_resume_controller_pid"):
            pid = run.get(key)
            if pid is not None and (type(pid) is not int or not 0 < pid < 2**31 or pid_alive(pid)):
                row["issues"].append("possible_live_writer")
                break
        if run.get("verdict") not in (None, "", "defer", "escalate", "approve", "rework", "split"):
            row["issues"].append("unknown_verdict")
    if not base:
        row["issues"].append("unknown_git")
        return row
    accepted = run.get("accepted_commit")
    if accepted:
        sha = accepted.get("sha") if isinstance(accepted, dict) else None
        if accepted_run(run) and _integrated(root, sha, base):
            row["accepted_commit"] = sha
        else:
            row["issues"].append("unconfirmed_acceptance")
    try:
        if head:
            row["ahead"] = int(_git(root, "rev-list", "--count", f"{base}..{head}"))
        if run.get("worktree_path") and not released:
            row["changes"] = _checkout(root, run, branch, head, imported=historical_issues is not None)
            row["checkout"] = run["worktree_path"]
            if run.get("status") == "needs_review" and (historical_issues is None or task.status == "x"):
                _verify_candidate(root, task, run, state, policy, row, historical=historical_issues is not None)
        elif run.get("status") in _ACTIVE or run.get("worktree_branch") not in (None, "", branch):
            row["issues"].append("no_isolated_candidate")
        checkpoint = checkpoint_for_run(state, rid)
        if checkpoint:
            row["checkpoint"] = wave_checkpoint_delivery_stage(checkpoint)
    except _ERRORS:
        row["issues"].append("unconfirmed_checkout_or_evidence")
    return row


def _integrated(root: Path, sha: str | None, base: str) -> bool:
    if not base or not isinstance(sha, str) or not _OID.fullmatch(sha):
        return False
    try:
        _git(root, "merge-base", "--is-ancestor", sha, base)
    except _ERRORS:
        return False
    return True


def _stage(task: Task, attempts: list[dict], parts: list[str], blockers: list[str], remaining: str) -> str:
    if not task.is_open:
        return {"x": "accepted", "~": "deferred", "c": "canceled"}[task.status.lower()]
    pending = [a for a in attempts if a["status"] in _ACTIVE]
    if len(pending) == 1 and pending[0]["verdict"] in ("defer", "escalate"):
        return "waiting"
    if blockers:
        return "unknown"
    if pending:
        attempt = pending[0]
        if attempt["status"] != "needs_review":
            return attempt["status"]
        if attempt.get("checkpoint"):
            return attempt["checkpoint"]
        if attempt["verdict"] in ("rework", "split") or attempt["verify_status"] == "failed":
            return "rework"
        if remaining:
            return "partial"
        if attempt["verify_status"] == "verifying":
            return "verifying"
        # Legacy per-run verdicts do not bind an approved SHA.
        if attempt["verdict"] == "approve":
            return "reconcile_approval"
        if attempt.get("select_inputs"):
            return "select_inputs"
        return "review" if attempt["verify_current"] else "verify"
    if parts or remaining or any(a["ahead"] or any((a["changes"] or {}).values()) for a in attempts):
        return "partial"
    return "unknown"


def _closed(tasks: list[Task], disputed: set[str]) -> set[str]:
    """Count only consistent closures, including their transitive predecessors."""
    pending = {}
    for task in tasks:
        if task.status != "x" or task.id in disputed:
            continue
        lines = task.block.splitlines()
        if (any(task_metadata(lines, key) for key in ("Remaining DoD", "Blocked by"))
                or _ambiguous(lines)):
            continue
        pending[task.id] = set(task.depends_on)
    closed = set()
    while ready := {key for key, deps in pending.items() if deps <= closed}:
        closed.update(ready)
        for key in ready:
            del pending[key]
    return closed


def _ambiguous(lines: list[str]) -> bool:
    return any(sum(line.startswith(key + ":") for line in lines) > 1 for key in
               ("Remaining DoD", "Blocked by", "Return when", "Depends on", "Verify"))


def _report(root: Path, originals: set[str], *, state: dict | None = None, history: dict | None = None,
            issues: list[str] | None = None, released: dict[str, str] | None = None,
            retired_runs=(), held_tasks: set[str] | None = None, corroborated: set[str] | None = None,
            dependency: dict | None = None, checked_holds: set[str] | None = None) -> dict:
    tasks = parse_backlog(root)
    archive = [task for paths in archive_id_sources(root) for path in paths
               for task in parse_backlog_blocks(path.read_text(encoding="utf-8").splitlines())
               if task.status in ("x", "c")]
    known = {t.id for t in tasks + archive}
    if len(known) != len(tasks) + len(archive):
        raise ValueError("duplicate task")
    issues = list(issues or ())
    fingerprint = _fingerprint(state_path(root))
    history = history or {}
    if state is None:
        try:
            state = _state(root)
        except _ERRORS:
            state = {"runs": {}, "leases": {}, "review_queue": []}
            issues.append("missing_or_ambiguous_state")
    else:
        _validate_inventory(root, dict(state, runs={**history, **state["runs"]}))
    base, refs, registrations, aliases = None, {}, [], set()
    try:
        if (_GIT_CHECKOUT_OVERRIDES.intersection(os.environ) or (root / ".git").is_symlink()
                or not (root / ".git").is_dir()):
            raise ValueError("not a coordinator")
        base = _git(root, "rev-parse", "--verify", "HEAD").decode().strip()
        names = _git(root, "for-each-ref", "--format=%(refname:strip=2) %(objectname) %(symref)",
                     "refs/heads/ai-task/", "refs/heads/codex/integration-*")
        for line in names.decode().splitlines():
            branch, oid, alias = line.split(" ", 2)
            refs[branch] = oid
            if alias:
                aliases.add(branch)
        registrations = _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    except _ERRORS:
        base = None
        issues.append("unknown_git")
    policy = _policy(root) if base else None
    runs = {**history, **state["runs"]}
    released = released or {}
    if released:
        fields = {field for record in registrations for field in record.split(b"\0")}
        for rid, head in released.items():
            path = root / runs[rid]["worktree_path"]
            branch = runs[rid]["worktree_branch"]
            expected = None if rid in retired_runs else head
            if (not base or refs.get(branch) != expected or branch in aliases
                    or os.path.lexists(path) or b"worktree " + os.fsencode(path) in fields
                    or f"branch refs/heads/{branch}".encode() in fields):
                raise LifecycleError("conflicting registration or branch after worktree release")
            if rid in retired_runs:
                # The attempt reports its historical head and ahead count only after verification.
                refs[branch] = head
    real = {rid: run for rid, run in runs.items() if run.get("status") != "dry_run"}
    grouped = defaultdict(list)
    paths = Counter(run.get("worktree_path") for run in real.values() if run.get("worktree_path"))
    for run in runs.values():
        grouped[run["task_id"]].append(run)
    queue = Counter(state["review_queue"])
    if queue.keys() - runs.keys():
        issues.append("orphan_review")
    leases = {key: value for key, value in state["leases"].items()
              if value.get("run_id") not in runs or value.get("run_id") in real}
    inconsistent = defaultdict(list)
    checked = {t.id for t in tasks + archive if t.status == "x"}
    # A reviewed closure can explain a historical hold, never clear a dispatch
    # restriction. Open dependents still need the ordinary admission decision.
    reviewed = (checked & (checked_holds or set())) - {run["task_id"] for run in state["runs"].values()}
    for task_id in (held_tasks or set()) - reviewed:
        inconsistent[task_id].append("retained_legacy_attempt")
    historical_issues = {}
    if history:
        claims = Counter(r.get("worktree_branch") or planned_branch(r["task_id"], rid) for rid, r in real.items())
        for rid, run in history.items():
            if rid not in real:
                continue
            problems = []
            if not _legacy_verify_confirmed(root, run) and not (
                corroborated and rid in corroborated and run["task_id"] in checked
            ):
                problems.append("unconfirmed_legacy_verify")
            branch = planned_branch(run["task_id"], rid)
            # Distinct issuance IDs can produce the same short Git name.
            if branch in refs and (run.get("worktree_branch") != branch or claims[branch] > 1):
                problems.append("ambiguous_branch")
            historical_issues[rid] = problems
            if problems:
                inconsistent[run["task_id"]].extend(problems)
    for task_id, lease in leases.items():
        owner = real.get(lease.get("run_id"))
        if owner and owner["task_id"] != task_id:
            inconsistent[owner["task_id"]].append("foreign_lease")
    for rid, run in real.items():
        if run.get("worker_ownership_pending"):
            inconsistent[run["task_id"]].append("late_worker_activity")
        if run.get("status") not in _ACTIVE | _TERMINAL:
            inconsistent[run["task_id"]].append("unknown_run_status")
        if rid in queue and run.get("status") not in _ACTIVE:
            inconsistent[run["task_id"]].append("stale_review_entry")
    if leases.keys() - known:
        issues.append("orphan_lease")
    registered_paths = {os.fsencode(root / rel) for rel in paths if rel.startswith(".ai-task/worktrees/")}
    unmatched = []
    for entry in filter(None, registrations):
        fields = entry.split(b"\0")
        path = fields[0].removeprefix(b"worktree ")
        if path != os.fsencode(root) and path not in registered_paths:
            name = next((f[18:] for f in fields if f.startswith(b"branch refs/heads/")), b"detached")
            unmatched.append(os.fsdecode(name))
    rows = []
    questions = defaultdict(list)
    active = {r["task_id"] for r in real.values() if r.get("status") in _ACTIVE}
    disputed = active | leases.keys() | inconsistent.keys()
    ordinary = _closed(tasks + archive, disputed)
    dispatch = _closed(tasks + archive, disputed | reviewed) if reviewed else ordinary
    consistent = ordinary
    if dependency:
        # Keep the interrupted prerequisite disputed. Only its approved
        # dependents may use the closure, subject to all other disputes.
        allowed = set(dependency["edges"])
        consistent = ordinary | (_closed(tasks + archive, disputed - {dependency["task"]}) & allowed)
    done = consistent if not issues else set()
    for task in tasks + [t for t in archive if t.id in disputed or t.id in originals
                         or (t.status == "x" and t.id not in done and not issues)]:
        lines = task.block.splitlines()
        blockers = [*issues, *inconsistent.get(task.id, [])]
        attempts, previews = [], []
        for run in grouped[task.id]:
            if task.status in ("x", "c") and run.get("status") not in _ACTIVE:
                continue
            attempt = _attempt(root, task, run, refs, base, state, policy,
                               historical_issues=historical_issues.get(run["id"]), released=run["id"] in released)
            if run.get("status") == "dry_run":
                previews.append(attempt)
                continue
            attempts.append(attempt)
            blockers.extend(attempt["issues"])
            if paths[run.get("worktree_path")] > 1 or queue[run["id"]] > 1:
                blockers.append("duplicate_claim")
        owners = [a["id"] for a in attempts if a["status"] in _ACTIVE]
        if any(a["status"] == "needs_review" and a["id"] not in queue for a in attempts):
            blockers.append("missing_review_entry")
        if not task.is_open and owners:
            blockers.append("pending_on_closed_card")
        if len(owners) > 1:
            blockers.append("multiple_attempts")
        if task.id in leases:
            lease = leases[task.id]
            if owners != [lease.get("run_id")] or any(a["status"] == "needs_review" for a in attempts):
                blockers.append("unresolved_lease")
        parts = [a["accepted_commit"] for a in attempts if a["accepted_commit"]]
        for line in lines:
            if task.is_open and line.startswith("Accepted part:"):
                sha = line.split(":", 1)[1].strip().partition(" ")[0]
                if _integrated(root, sha, base):
                    parts.append(sha)
                else:
                    blockers.append("unconfirmed_part")
        if _ambiguous(lines):
            blockers.append("ambiguous_metadata")
        remaining = task_metadata(lines, "Remaining DoD")
        stage = _stage(task, attempts, parts, blockers, remaining)
        if task.status == "x" and task.id not in done:
            stage = "disputed"
            blockers.append("closure_unconfirmed")
        wait = task_metadata(lines, "Blocked by")
        if wait and task.is_open and not blockers:
            stage = "waiting"
        resolved = (dispatch if task.is_open else ordinary) if not issues else set()
        if dependency and not issues and task.id in dependency["edges"]:
            resolved = done | {dependency["task"]}
        missing = [dep for dep in task.depends_on if dep not in resolved]
        blockers.extend(f"depends_on:{dep}" for dep in missing)
        if wait:
            blockers.append(wait)
        if task.is_open:
            question = task_metadata(lines, "Owner question")
            if task.agent == "human":
                blockers.append("manual_only")
            if question:
                recommendation = task_metadata(lines, "Recommendation") or "Keep this task on hold until confirmed."
                questions[(question, recommendation)].append(task.id)
                blockers.append("owner_decision")
        condition = task_metadata(lines, "Return when")
        if not condition and missing:
            condition = "Confirm closure of " + ", ".join(missing)
        rows.append({"id": task.id, "stage": stage, "attempts": attempts + previews, "has_attempt": bool(attempts), "accepted_parts": sorted(set(parts)),
                     "remaining_dod": remaining or None, "depends_on": list(task.depends_on),
                     "blockers": sorted(set(blockers)), "return_when": condition or None, "waiting_for": missing,
                     "priority": task.priority,
                     "progress_recorded": bool(task_metadata(lines, "Progress"))})
    if not issues and base and (
        _fingerprint(state_path(root)) != fingerprint or policy != _policy(root)
        or _git(root, "rev-parse", "--verify", "HEAD").decode().strip() != base
    ):
        raise ValueError("state or base changed")
    return {"read_only": True, "base": base, "issues": issues, "tasks": rows,
            **({"_consistent_closed": len(consistent)} if corroborated is not None else {}),
            "manual_ids": [t.id for t in tasks if t.is_open and t.agent == "human"],
            "questions": [{"question": q, "recommendation": r, "ids": ids} for (q, r), ids in questions.items()],
            "unmatched_worktrees": sorted(unmatched),
            "unmatched_runs": sorted(rid for rid, r in real.items() if r["task_id"] not in known),
            "unmatched_branches": sorted(refs.keys() - {planned_branch(r["task_id"], rid) for rid, r in real.items()})}


# These are actions for an operator. None is a new worker assignment.
_ACTIONS = {
    "review": ("reviewer", "Review the verified candidate and unresolved findings."),
    "reconcile_approval": ("teamlead", "Locate the approved change in HEAD and check evidence before repeating Verify."),
    "select_inputs": ("teamlead", "Confirm the required test selection and preparation mode before Verify."),
    "verify": ("teamlead", "Confirm permissions, candidate and inputs before configured Verify."),
    "rework": ("teamlead", "Inspect findings and repair the candidate before fresh affected checks."),
    "partial": ("teamlead", "Reconcile accepted changes and confirm the remaining DoD."),
    "prerequisite": ("teamlead", "Check the prerequisite, prior work and readiness before any assignment."),
    "unknown": ("teamlead", "Reconcile missing evidence and ownership. Do not redispatch."),
}


def _reconciliation(rows: list[dict], originals: set[str]) -> dict | None:
    choices = []
    for row in rows:
        if originals and row["id"] not in originals:
            continue
        pending = [a for a in row["attempts"] if a["status"] in _ACTIVE]
        approved = [a for a in pending if a["verdict"] == "approve"]
        candidates = [a for a in pending if a["status"] == "needs_review" and not a["verdict"]]
        if approved:
            rank, reason, runs = 0, "approve recorded, integration unconfirmed", approved
        elif {"multiple_attempts", "duplicate_claim", "unresolved_lease"}.intersection(row["blockers"]):
            rank, reason, runs = 1, "unresolved ownership", pending
        elif candidates:
            rank, reason, runs = 2, "candidate awaiting verdict", candidates
        elif (row["return_when"] and "manual_only" not in row["blockers"]
              and row["stage"] not in ("accepted", "canceled", "deferred")
              and (row["progress_recorded"] or row["has_attempt"] or row["remaining_dod"]
                   or row["accepted_parts"] or row["stage"] == "waiting")):
            rank, reason, runs = 3, "return when " + row["return_when"], []
        else:
            continue
        item = {"id": row["id"], "reason": reason, "run_ids": [a["id"] for a in runs],
                "blockers": row["blockers"]}
        choices.append((rank, row["priority"], row["id"], item))
    return min(choices)[-1] if choices else None


def _scope(report: dict, originals: set[str]) -> set[str]:
    tasks = {r["id"]: r for r in report["tasks"]}
    if not originals:
        return set(tasks)
    selected = set(originals)
    todo = list(originals)
    while todo:
        key = todo.pop()
        for dep in tasks.get(key, {}).get("waiting_for", []):
            if dep not in selected:
                selected.add(dep)
                todo.append(dep)
    return selected


def _plan(report: dict, originals: set[str], scope: set[str]) -> None:
    tasks = {r["id"]: r for r in report["tasks"]}
    if originals:
        report["questions"] = [{**item, "ids": [key for key in item["ids"] if key in scope]}
                               for item in report.get("questions", []) if scope.intersection(item["ids"])]
        report["manual_ids"] = sorted(scope.intersection(report.get("manual_ids", [])))
        closed = sorted(i for i in originals if i in tasks and tasks[i]["stage"] == "accepted")
        report["originals"] = {"ids": sorted(originals), "closed": closed, "count": len(closed),
                               "missing": sorted(originals - tasks.keys())}
    # Propagate available leaves only through fully reachable dependencies.
    # A cycle, missing card or deferred sibling cannot open unrelated work.
    eligible = [r for r in tasks.values() if r["stage"] in _ACTIONS
                and all(b.startswith("depends_on:") for b in r["blockers"])]
    leaves = {r["id"]: {r["id"]} for r in eligible if not r["blockers"]}
    for _ in range(len(eligible)):
        additions = {r["id"]: set().union(*(leaves[dep] for dep in r["waiting_for"]))
                     for r in eligible if r["id"] not in leaves and r["waiting_for"]
                     and all(dep in leaves for dep in r["waiting_for"])}
        if not additions:
            break
        leaves.update(additions)
    needed = defaultdict(set)
    for goal in eligible:
        if originals and goal["id"] not in originals:
            continue
        if goal["has_attempt"] or goal["accepted_parts"] or goal["remaining_dod"] or goal["progress_recorded"]:
            for key in leaves.get(goal["id"], ()):
                needed[key].add(goal["id"])
    actions = []
    for key, targets in needed.items():
        row = tasks[key]
        stage = row["stage"]
        if stage == "unknown" and not row["has_attempt"] and not row["progress_recorded"]:
            stage = "prerequisite"
        owner, action = _ACTIONS[stage]
        actions.append({"id": key, "stage": stage, "for": sorted(targets), "owner": owner, "action": action})
    actions.sort(key=lambda a: (list(_ACTIONS).index(a["stage"]), tasks[a["id"]]["priority"], a["id"]))
    report["order"] = actions
    report["handoff"] = None
    if not actions:
        report["reconcile"] = _reconciliation(report["tasks"], scope)
        return
    first = actions[0]
    row = tasks[first["id"]]
    pending = [a for a in row["attempts"] if a["status"] in _ACTIVE]
    candidates = pending or [a for a in row["attempts"] if a["status"] != "dry_run"]
    attempt = candidates[0] if len(candidates) == 1 else {}
    handoff = {**first, "run_id": attempt.get("id"), "head": attempt.get("head"),
               "attempt_ids": [a["id"] for a in row["attempts"]],
               "checkout": attempt.get("checkout"), "changes": attempt.get("changes"),
               "remaining_dod": row["remaining_dod"], "accepted_parts": row["accepted_parts"],
               "evidence": attempt.get("evidence", [])}
    if "source" in attempt:
        handoff["source"] = attempt["source"]
    if attempt.get("worktree_status") in ("released", "external"):
        handoff["worktree_status"] = attempt["worktree_status"]
    if retained := [a["id"] for a in row["attempts"] if a.get("source") == "legacy_history"]:
        handoff["legacy_attempt_ids"] = retained
    if first["stage"] in ("select_inputs", "verify", "review"):
        sources = [a["id"] for a in row["attempts"] if a["reuse_source"] and a != attempt
                   and a["verify_profile"] == attempt["expected_profile"]]
        handoff["verify"] = {
            "profile": attempt["expected_profile"], "policy": attempt["policy"],
            "inputs": attempt.get("inputs"), "selection_required": first["stage"] == "select_inputs",
            "compare_with": sources[0] if first["stage"] == "verify" and len(sources) == 1 else None,
        }
    report["handoff"] = handoff


def _print(report: dict) -> None:
    print("Read only. No dispatch. HEAD", report["base"] or "unknown")
    if (barrier := report.get("writer_barrier")) and (barrier.get("historical") or barrier["active"]):
        print("Writer holds", barrier["active"], "historical sessions", barrier.get("historical", 0))
    compact = "holds" in report
    if report["issues"]:
        print("Inspection issues", *report["issues"])
    for item in report.get("missing_worktrees", []):
        print("Missing worktree", item["task_id"], item["run_id"], item["verify_revision"] or "no Verify",
              item.get("comparison", "not compared"))
    if retained := report.get("legacy_history"):
        print("Retained legacy history", retained["counts"], *retained["holds"])
        if retained["blocked_tasks"]:
            print("Held tasks", *retained["blocked_tasks"])
        if decision := report.get("historical_review", {}).get("dependency_only"):
            print("Dependency only", decision["task"], "for", *decision["affected"])
    if original := report.get("originals"):
        print("Closed originals", original["count"], "of", len(original["ids"]),
              *([] if compact else original["closed"]))
        if original["missing"]:
            print("Unknown originals", len(original["missing"]) if compact else ", ".join(original["missing"]))
    if step := report.get("handoff"):
        targets = step["for"]
        reason = targets[0] if len(targets) == 1 else f"{len(targets)} goals"
        why = [] if targets == [step["id"]] else ["for", reason]
        print("Next", step["owner"], step["id"], step["stage"], *why, step["action"])
        if step.get("legacy_attempt_ids"):
            print("Legacy history", *step["legacy_attempt_ids"])
        if step.get("worktree_status") == "released":
            print("Released worktree", step["run_id"], step["head"])
        elif step.get("worktree_status") == "external":
            print("External worktree backup", step["run_id"], step["head"])
        elif step["run_id"] and step.get("source") != "legacy_history":
            print("Candidate", step["run_id"], step["head"] or "unknown", step["checkout"] or "unknown",
                  step["changes"] or "changes unknown")
        if step["accepted_parts"]:
            print("Accepted parts", len(step["accepted_parts"]) if compact else ", ".join(step["accepted_parts"]))
        print("Remaining DoD", step["remaining_dod"] or "unknown")
        if step["evidence"]:
            print("Evidence", *step["evidence"])
        if check := step.get("verify"):
            print("Verify profile", check["profile"], "policy", check["policy"])
            if check["inputs"]:
                print("Inputs", check["inputs"]["preparation_mode"], *check["inputs"]["test_paths"])
            if check["compare_with"]:
                print("Compare proof with", check["compare_with"])
    elif "handoff" in report:
        print("No available closure. Reconcile holds before any dispatch.")
        if item := report.get("reconcile"):
            print("Inspect", item["id"], *item["run_ids"][:2], item["reason"], *item["blockers"][:2])
    for item in report.get("questions", []):
        ids = item["ids"]
        label = f"{ids[0]} and {len(ids) - 1} more" if compact and len(ids) > 1 else ", ".join(ids)
        print("Owner decision", label, item["question"], item["recommendation"])
    groups = {"Manual tasks": "manual_ids", "Unmatched runs": "unmatched_runs",
              "Unmatched branches": "unmatched_branches", "Unmatched worktrees": "unmatched_worktrees"}
    if compact:
        holds = report["holds"]
        summary = [f"{label} {len(report[key])}" for label, key in groups.items() if report.get(key)]
        if holds:
            summary.append(f"Held {len(holds)}")
        if summary:
            print(" | ".join(summary), "| details in --json")
        return
    for label, key in groups.items():
        if report.get(key):
            print(label, *report[key])
    print("Task counts", report["counts"])
    if report.get("order"):
        print("Closure order", *(item["id"] for item in report["order"]))
    for row in report["tasks"]:
        if row["stage"] in {"accepted", "canceled"} and not row["attempts"]:
            continue
        print(row["id"], row["stage"], "| remaining DoD", row["remaining_dod"] or "unknown",
              "| accepted parts", *row["accepted_parts"], "| blockers", *row["blockers"],
              "| return when", row["return_when"] or "unknown")
        for a in row["attempts"]:
            label = "Legacy history" if a.get("source") == "legacy_history" else " "
            if a.get("worktree_status") == "released":
                label = "Released worktree"
            elif a.get("worktree_status") == "external":
                label = "External worktree backup"
            if a["status"] == "dry_run":
                print(label, a["id"], "dry_run (preview only)")
                continue
            print(label, a["id"], a["status"], a["branch"], a["head"], "ahead", a["ahead"],
                  "changes", a["changes"], "verify", a["verify_status"], "verdict", a["verdict"])


def describe_linked_conflict(args: argparse.Namespace, error: LinkedStateConflict) -> bool:
    """Format the refusal only. Do not inspect runs in linked checkouts or enter planning."""
    try:
        root = Path(args.repo).expanduser().absolute()
        if root != error.root or root.resolve() != root or _GIT_CHECKOUT_OVERRIDES.intersection(os.environ):
            return False
        before = _fingerprint(state_path(root))
        validate_state_payload(_state(root))
        if before != _fingerprint(state_path(root)):
            return False
    except (*_ERRORS, RuntimeError):
        return False
    check = "Preserve all journals. Check the coordinator, registrations, runs, leases and review queues."
    if args.json:
        print(json.dumps({
            "read_only": True, "status": "conflict", "issues": ["second_state_in_linked_worktree"],
            "coordinator": str(root), "conflicting_worktrees": list(map(str, error.checkouts)),
            "inspection": check, "handoff": None, "order": [], "tasks": [],
        }))
    else:
        print("Read only. Disputed state. No dispatch.", str(error))
        for checkout in error.checkouts:
            print("Conflicting journal", json.dumps(str(state_path(checkout))))
        print(check)
    return True


def resume_plan_cmd(args: argparse.Namespace, *, project: Project | None = None) -> None:
    originals = set(args.original_id)
    root = project.root if project else selected_root(args.repo)
    if root != requested_root(args.repo):
        raise LifecycleError("resume-plan requires the primary checkout")
    evidence = getattr(args, "worktree_evidence", None)
    if evidence is not None and (not project or project.generation != 2):
        raise LifecycleError("worktree comparison requires an in-place v2 project")
    try:
        report = _v2_report(project, originals, evidence=evidence) if project else _report(root, originals)
    except LifecycleError:
        raise
    except (*_ERRORS, SystemExit, RuntimeError) as exc:
        if project:
            raise LifecycleError("cannot verify v2 inventory, preserve all copies") from exc
        report = {"read_only": True, "issues": ["invalid_or_ambiguous_inventory"], "tasks": [], "base": None}
    report["counts"] = dict(Counter(r["stage"] for r in report["tasks"]))
    if args.closure_first or args.handoff or originals:
        scope = _scope(report, originals)
        _plan(report, originals, scope)
    if args.handoff:
        report["holds"] = [{k: row[k] for k in ("id", "stage", "blockers", "return_when")}
                           for row in report.pop("tasks") if row["id"] in scope
                           and (row["blockers"] or row["stage"] not in _ACTIONS.keys() | {"accepted", "canceled"})]
        report.pop("order")
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        _print(report)
