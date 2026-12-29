"""Issue v2 run resources. No worker starts or release authority here."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import tomllib

from ai_task import runs
from ai_task.backlog import dor_gaps_for_root, enforce_dor_gaps, parse_backlog
from ai_task.capture_ref_transaction import _native_ref_transaction, exact_ref_exists
from ai_task.decisions import enforce_risk_confirm
from ai_task.local_storage import (
    decode_evidence,
    linked_worktree_registration,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.packets import packet_text
from ai_task.policy import (
    VERIFY_POLICY_RECEIPT_LIMIT,
    _validate_policy,
    loads_policy_toml,
)
from ai_task.preservation import _git
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    Project,
    _identity,
    _private,
    linked_admins,
    present,
    resolve_project,
    validate_state_payload,
)
from ai_task.resource_journal import (
    Journal,
    _number,
    _row,
    _sync_directory,
    canonical_json,
    validate_step,
)
from ai_task.state import (
    StateLockTimeoutError,
    _lock_file,
    _write_json_atomic,
    _write_physical,
    state_lock_path,
    state_path,
)
from ai_task.worktree_lock import worktree_maintenance_lock
from ai_task.writer_barrier import require_writers_open, writer_session

_ISSUE_REVISION = {"intent": 1, "pending": 2, "confirmed": 3}
_PACKET_REVISION = _ISSUE_REVISION["confirmed"]
_GIT_OVERRIDES = {
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_REPLACE_REF_BASE",
    "GIT_GRAFT_FILE", "GIT_SHALLOW_FILE", "GIT_IMPLICIT_WORK_TREE", "GIT_CONFIG",
    "GIT_CONFIG_PARAMETERS", "GIT_QUARANTINE_PATH",
}


def _git_environment() -> dict[str, str]:
    # Desktop clients supply credential and HTTP helpers through numbered
    # configuration entries. Neither can redirect the checkout or its index.
    count = os.environ.get("GIT_CONFIG_COUNT", "0")
    if (_GIT_OVERRIDES.intersection(os.environ) or not re.fullmatch(r"[0-9]{1,4}", count)
            or any(not os.environ.get(f"GIT_CONFIG_KEY_{n}", "").lower().startswith(("credential.", "http."))
                   for n in range(int(count)))):
        raise LifecycleError("ambiguous Git environment, use a checkout without Git overrides")
    return {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1"}


@contextmanager
def state_lock_v2(project: Project, *, indexed: bool = False, read_only: bool = False) -> Iterator[None]:
    """Take after the maintenance lock. Never wait for Git while holding state."""
    if project.mode != "v2" or resolve_project(project.root, check_state=not indexed, strict_registration=True) != project:
        raise LifecycleError("stale project binding")
    with ExitStack() as locks:
        try:
            locks.enter_context(_lock_file(state_lock_path(project.root), 0, strict=True,
                                           create=False, read_only=read_only))
        except StateLockTimeoutError as exc:
            raise LifecycleError("state lock busy") from exc
        except (OSError, ValueError) as exc:
            raise LifecycleError("state lock unavailable") from exc
        if resolve_project(project.root, check_state=not indexed, strict_registration=True) != project:
            raise LifecycleError("state binding changed")
        yield


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _digest(value: dict) -> str:
    return _hash(canonical_json(value))


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise LifecycleError(message)


def read_state_v2(project: Project) -> dict:
    raw = read_local_regular_file(state_path(project.root), WORKTREE_PASS_BYTES)
    state = decode_evidence(raw, max_entries=100000)
    validate_state_payload(state)
    return state


def _input(path: Path, limit: int) -> bytes:
    _check(path.resolve() == path, "aliased configuration or policy")
    info = require_local_metadata(path)
    _check(info.st_nlink == 1, "hardlinked configuration or policy")
    return read_local_regular_file(path, limit, expected=info)


def read_issue_config(root: Path) -> dict:
    return tomllib.loads(_input(root / ".ai-task/config.toml", 1024 * 1024).decode())


def read_issue_policy(root: Path, policy_name: str, *, detect_stacks: bool = True) -> tuple[dict, tuple[str, str]]:
    _check(isinstance(policy_name, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]+", policy_name)),
           "invalid policy name")
    data = _input(root / ".ai-task/policies" / f"{policy_name}.toml", VERIFY_POLICY_RECEIPT_LIMIT)
    settings = _validate_policy(root if detect_stacks else None, policy_name, loads_policy_toml(data.decode()))
    return settings, (policy_name, _hash(data))


def _file_identity(path: Path, size: int) -> dict:
    info = _private(path)
    return {"parent": _identity(path.parent), "inode": info.st_ino,
            "sha256": _hash(read_local_regular_file(path, size, expected=info))}


def _publish_file(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent) as staged:
        staged.write(data)
        staged.flush()
        os.fsync(staged.fileno())
        os.link(staged.name, path)
    _sync_directory(path.parent)


def _advance(store: Journal, op: dict, phase: str, **fields) -> dict:
    return store.advance(op["operation_id"], epoch=op["epoch"], revision=op["revision"],
                         phase=phase, expected_operation=op, **fields)


def _inspect(store: Journal, op: dict, reason: str) -> None:
    if op["phase"] in ("intent", "pending"):
        _advance(store, op, "inspection", protection={"reason": reason})
    raise LifecycleError(reason)


def _receipt(store: Journal, op: dict, identity: dict) -> dict:
    return {"project": store.project.project_id, "epoch": op["epoch"],
            "resource_id": op["resource_id"], "operation_id": op["operation_id"],
            "identity": identity}


def _validate_issue(store: Journal, row: dict, op: dict, *, recorded: bool = False) -> None:
    phase = op["phase"]
    _check(phase in _ISSUE_REVISION, "issuance requires inspection")
    confirmed = phase == "confirmed"
    policy = row["policy"]
    _check(row["generation"] == 1 and row["attempt"] == "1"
           and op["preconditions"].get("absent") is True
           and type(policy.get("confirm_risk")) is bool and policy.get("retained") is True
           and type(policy["plan"]["dry_run"]) is bool and policy["plan"]["run"] == row["producer"]
           and policy["plan"]["attempt"] == row["attempt"], "invalid original issuance policy or intent")
    identity = row["identity"] if confirmed else None
    receipt = _receipt(store, op, identity) if confirmed else None
    _check(canonical_json(op["receipt"]) == canonical_json(receipt),
           "run evidence differs from the original issuance")
    # Only the packet also owns the later record-run transition.
    later = None
    if recorded and row["kind"] == "packet":
        transition = store.find_operation(row["resource_id"], "record-run", 1)
        _check(transition is not None and transition["phase"] in ("intent", "confirmed"), "missing packet transition")
        later = _PACKET_REVISION + 1 + int(transition["phase"] == "confirmed")
    validate_step(store.project, row, op, "issue", start=0, revision=_ISSUE_REVISION[phase],
                  cursor=None if phase == "intent" else {"stage": "creating"},
                  receipt=receipt, identity=identity, later_revision=later,
                  protection={"reason": "retained", "release": False} if confirmed else None)


def _issue(
    store: Journal, row: dict, expected: dict,
    create: Callable[[dict], None], observe: Callable[[dict], dict],
) -> dict:
    """Only a successful producer publishes a receipt. A retry never guesses."""
    op = store.begin(row["resource_id"], "issue", 1, epoch=row["epoch"], revision=0,
                     preconditions=expected)
    _validate_issue(store, store.resource(row["resource_id"]), op)
    path = store.project.directory / f"issued-{op['operation_id']}.json"
    if op["phase"] == "intent":
        op = _advance(store, op, "pending", cursor={"stage": "creating"})
        _validate_issue(store, store.resource(row["resource_id"]), op)
        try:
            create(op)
            receipt = _receipt(store, op, observe(op))
        except (OSError, ValueError, LifecycleError, subprocess.SubprocessError) as exc:
            _inspect(store, op, f"{row['kind']} creation failed ({type(exc).__name__}), inspect retained data")
        _write_json_atomic(path, receipt, create_only=True)
    if op["phase"] == "pending":
        # A previous producer may have linked the receipt just before stopping.
        _sync_directory(path.parent)
    try:
        actual = decode_evidence(read_local_regular_file(path, 65536, expected=_private(path)))
        identity = observe(op)
        proof = _receipt(store, op, identity)
        _check(canonical_json(actual) == canonical_json(proof), "issuance evidence mismatch")
    except (OSError, ValueError, TypeError, LifecycleError, subprocess.SubprocessError):
        _inspect(store, op, "missing or conflicting issuance receipt, inspect retained data")
    if op["phase"] == "confirmed":
        _check(canonical_json(op["receipt"]) == canonical_json(proof),
               "resource differs from confirmed issuance")
    else:
        _advance(store, op, "confirmed", receipt=proof, status="live", identity=identity,
                 protection={"reason": "retained", "release": False})
    return identity


def _observe_file(project: Project, row: dict, evidence: dict) -> dict:
    path = project.root / row["path"]
    _check(path.resolve() == path and path.is_relative_to(project.root), "aliased run evidence")
    _private(path.parent, directory=True)
    parent = path.parent.parent if row["kind"] == "packet" else path.parent
    expected = evidence["preconditions"]
    _check(_identity(parent) == expected["parent"], "run evidence replaced")
    found = _file_identity(path, WORKTREE_PASS_BYTES)
    _check(found["sha256"] == expected["sha256"], "run evidence replaced")
    return found


def _verify_receipt(store: Journal, row: dict, evidence: dict, identity: dict) -> None:
    _validate_issue(store, row, evidence, recorded=True)
    proof = _receipt(store, evidence, identity)
    receipt = store.project.directory / f"issued-{evidence['operation_id']}.json"
    actual = decode_evidence(read_local_regular_file(receipt, 65536, expected=_private(receipt)))
    _check(canonical_json(actual) == canonical_json(proof) == canonical_json(evidence["receipt"]),
           "run evidence differs from the original issuance")


def validate_run_file(store: Journal, row: dict, evidence: dict) -> dict:
    """Recheck a confirmed packet or log before using its run directory."""
    _check(row["kind"] in ("packet", "log") and row["status"] == "live"
           and evidence is not None and evidence["phase"] == "confirmed"
           and evidence["resource_id"] == row["resource_id"] and evidence["action"] == "issue"
           and evidence["epoch"] == store.project.epoch, "unconfirmed run evidence")
    identity = _observe_file(store.project, row, evidence)
    _verify_receipt(store, row, evidence, identity)
    return identity


def _issue_file(store: Journal, row: dict, data: bytes) -> dict:
    path = store.project.root / row["path"]
    new_directory = row["kind"] == "packet"
    parent = path.parent.parent if new_directory else path.parent
    expected = {"absent": True, "sha256": _hash(data), "parent": _identity(parent)}

    def create(_op: dict) -> None:
        if new_directory:
            path.parent.mkdir(mode=0o700)
            _sync_directory(parent)
        _private(path.parent, directory=True)
        _publish_file(path, data)

    return _issue(store, row, expected, create, lambda op: _observe_file(store.project, row, op))


def _verify_branch(root: Path, ref: str, oid: str, reason: str) -> None:
    actual = _git(root, "for-each-ref", "--count=2", "--format=%(refname) %(objectname) %(symref)", ref)
    _check(actual == f"{ref} {oid} \n".encode(), "branch identity changed")
    origin = _git(root, "reflog", "show", "-1", "--format=%H %gs", ref)
    _check(origin == f"{oid} {reason}\n".encode(), "branch has no matching operation")


def _check_registrations(root: Path, ref: str, *, issued: tuple[Path, Path, str] | None = None) -> None:
    """Unborn symbolic HEADs claim a branch even when its ref does not exist."""
    def key(name: bytes) -> str:
        return unicodedata.normalize("NFD", os.fsdecode(name)).casefold()

    match = key(ref.encode())

    def overlaps(name: bytes) -> bool:
        other = key(name)
        return match == other or match.startswith(other + "/") or other.startswith(match + "/")

    common = root / ".git"
    admins = [common, *linked_admins(common)]
    heads = []
    for admin in admins:
        _check(admin.resolve() == admin, "aliased Git administration directory")
        raw = read_local_regular_file(admin / "HEAD", 16384).rstrip(b"\r\n")
        if raw.startswith(b"ref: "):
            name = "HEAD" if admin == common else f"worktrees/{admin.name}/HEAD"
            resolved = _git(root, "symbolic-ref", name).rstrip(b"\r\n")
            if overlaps(raw[5:]) or overlaps(resolved):
                heads.append(admin)
        else:
            _check(bool(re.fullmatch(rb"[0-9a-f]{40}|[0-9a-f]{64}", raw)), "unrecognized Git HEAD")
    records = _git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0")
    _check(len(records) == len(admins) + 1 and not records[-1], "incomplete Git worktree inventory")
    owners = [record for record in records for field in record.split(b"\0")
              if field.startswith(b"branch ") and overlaps(field[7:])]
    if issued is None:
        _check(not owners and not heads, "branch held by another checkout")
    else:
        path, admin, base = issued
        wanted = b"worktree " + os.fsencode(path) + f"\0HEAD {base}\0branch {ref}".encode()
        _check(owners == [wanted] and heads == [admin], "ambiguous or locked worktree registration")


TRACE_FILES = ("process.json", "worktree-create.stdout.log", "worktree-create.stderr.log")


def _issue_tree(store: Journal, row: dict, base: str, timeout: float,
                confirm_inputs: Callable[[], None], *, checkout=None) -> None:
    project = store.project
    root, ref = project.root, row["ref"]
    path = root / row["path"]
    branch = ref.removeprefix("refs/heads/")
    expected = {"absent": True, "oid": base, "ref": ref, "parent": _identity(path.parent)}

    def create(op: dict) -> None:
        reason = "ai-task:issue:" + op["operation_id"]
        _check(not present(path) and not exact_ref_exists(root, ref), "checkout or branch exists")
        _check_registrations(root, ref)
        path.mkdir(mode=0o700)
        _sync_directory(path.parent)
        directory = _identity(path)
        trace = project.directory / op["operation_id"]
        trace.mkdir(mode=0o700)
        _sync_directory(trace.parent)
        journal = {"operation_id": op["operation_id"], "directory": directory, "ref": ref, "oid": base}

        def confirm() -> None:
            _check(canonical_json(store.operation(op["operation_id"])) == canonical_json(op), "issuance intent changed")
            confirm_inputs()
            _check(_identity(path.parent) == expected["parent"] and _identity(path) == directory,
                   "checkout changed before issuance")
            _check(not any(path.iterdir()), "unexpected checkout contents")
            _check(_git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip() == base,
                   "base changed during issuance")
            _check_registrations(root, ref)

        if checkout is not None:
            checkout.issue(store, row, op, trace, journal, timeout, confirm, confirm_inputs)
            return

        commands = f"option no-deref\ncreate {ref} {base}\n".encode()
        with _native_ref_transaction(root, commands, confirm=confirm, reason=reason):
            _check(not exact_ref_exists(root, ref), "prepared branch conflicts")

        def admit() -> None:
            confirm()
            _verify_branch(root, ref, base, reason)

        from ai_task import checkout_outputs

        deadline = time.monotonic() + timeout
        recipe = checkout_outputs.before_checkout(root, row, deadline)
        code = runs._owned_worktree_process(
            root, ["git", "worktree", "add", str(path), branch], timeout,
            trace / "process.json", journal, "create", before_spawn=admit, exclusive_logs=True,
            git_env=_git_environment(),
        )
        # The issue receipt already binds exit.json. Seal the exact files
        # produced by this invocation before publishing that receipt.
        exit_record = {**journal, "exit": code}
        if row["policy"].get("workflow") and project.generation == 1 and not project.profiled:
            from ai_task import state, writer_barrier

            # A kill during record-run precedes the Git session's finally.
            # Seal its observations with the original checkout receipt.
            session = writer_barrier._git_session.get()
            worker = state._workflow.get().writer
            session.check(root)
            _check(worker.kind == "worker" and worker.owner == session.writer.owner, "foreign launch writer")
            exit_record["launch"] = {"worker": worker.session_id, "git": session.writer.session_id,
                                     "owner": worker.owner, "children": session.children}
        if code == 0:
            if recipe is not None:
                exit_record["checkout_outputs"] = checkout_outputs.after_checkout(path, row, recipe, deadline)
            exit_record["trace_sha256"] = {
                name: _hash(_input(trace / name, WORKTREE_PASS_BYTES)) for name in TRACE_FILES
            }
        _write_json_atomic(trace / "exit.json", exit_record, create_only=True)
        _sync_directory(trace)
        _check(code == 0 and not journal.get("process_cleanup_warning"), "Git or checkout hook failed")
        _check(_identity(path) == directory, "checkout replaced while creating")

    def observe(op: dict) -> dict:
        confirm_inputs()
        return _observe_tree(project, row, op)

    _issue(store, row, expected, create, observe)


def _observe_tree(project: Project, row: dict, op: dict) -> dict:
    root, ref = project.root, row["ref"]
    path = root / row["path"]
    expected = op["preconditions"]
    base = expected["oid"]
    _verify_branch(root, ref, base, "ai-task:issue:" + op["operation_id"])
    marker = project.directory / op["operation_id"] / "exit.json"
    raw = read_local_regular_file(marker, 16384, expected=_private(marker))
    exit_row = decode_evidence(raw)
    directory = _identity(path)
    _check(exit_row.get("operation_id") == op["operation_id"] and type(exit_row.get("exit")) is int
           and exit_row["exit"] == 0 and expected["ref"] == ref and row["policy"]["base"] == base
           and exit_row.get("ref") == ref and exit_row.get("oid") == base
           and "process_cleanup_warning" not in exit_row and exit_row.get("directory") == directory
           and _identity(path.parent) == expected["parent"], "invalid producer evidence")
    admin, pointers = linked_worktree_registration(root, path)
    _check(pointers[admin / "HEAD"] == f"ref: {ref}\n".encode(), "wrong checkout branch")
    _check_registrations(root, ref, issued=(path, admin, base))
    return {"directory": directory, "registration": _identity(admin), "oid": base,
            "ref": ref, "pointers": _hash(b"\0".join(pointers.values())), "exit": _hash(raw)}


def _run_delta(run_id: str, task: str, dry_run: bool, tree_path: str | None,
               packet: str, log: str, worktree: str | None, *, workflow: bool = False) -> dict:
    directory = f".ai-task/runs/{run_id}"
    return {
        "id": run_id, "task_id": task, "status": "dry_run" if dry_run else "prepared",
        "packet": f"{directory}/packet.md", "packet_resource": packet,
        "log": f"{directory}/issuance.log", "log_resource": log,
        "worktree_path": tree_path, "worktree_branch": runs.planned_branch(task, run_id) if tree_path else None,
        "worktree_resource": worktree, **({"workflow": True} if workflow else {}),
    }


def _validate_delta(db: sqlite3.Connection, project: Project, packet: dict, record: dict) -> None:
    """Derive the permitted delta from the original plan before writing a recovered intent."""
    run_id = packet["producer"]
    policy = packet["policy"]
    plan = policy["plan"]
    dry_run = plan["dry_run"]
    tree = project.worktrees and not dry_run
    task = policy["task"]
    _check(type(dry_run) is bool and type(policy["confirm_risk"]) is bool and isinstance(task, str)
           and plan["run"] == run_id and plan["attempt"] == "1"
           and packet["kind"] == "packet" and packet["status"] == "live"
           and packet["path"] == record["packet"], "state differs from packet or plan")
    expected = _run_delta(run_id, task, dry_run, plan["path"] if tree else None,
                          packet["resource_id"], record["log_resource"], record["worktree_resource"] if tree else None,
                          workflow=policy.get("workflow") is True)
    _check(canonical_json(expected) == canonical_json(record), "state differs from issued run")
    for kind in (("log", "worktree") if tree else ("log",)):
        row = _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (record[kind + "_resource"],)).fetchone())
        released = kind == "worktree" and row["status"] == "released"
        if released:
            from ai_task.worktree_finalization import ACTION, check_operation

            final = db.execute("SELECT * FROM operations WHERE resource_id=? AND action=? AND version=1",
                               (row["resource_id"], ACTION)).fetchone()
            if final:
                check_operation(project, row, _row(final))
        if released and not final:
            proof = db.execute("""SELECT * FROM operations WHERE resource_id=?
                               AND action='preserve' AND phase='confirmed' AND expected_revision=?
                               ORDER BY rowid DESC LIMIT 1""", (row["resource_id"], row["revision"] - 1)).fetchone()
            _check(proof is not None, "missing worktree retirement")
            receipt = _row(proof)["receipt"]
            _check(receipt.get("released") is True and receipt.get("kind") == kind
                   and receipt.get("operation_id") == proof["operation_id"]
                   and receipt.get("resource_id") == row["resource_id"] and receipt.get("owner") == run_id,
                   "conflicting worktree retirement")
        _check(row["kind"] == kind and row["producer"] == run_id and (row["status"] == "live" or released)
               and row["path"] == record["worktree_path" if kind == "worktree" else kind]
               and (kind != "worktree" or row["ref"] == "refs/heads/" + record["worktree_branch"])
               and canonical_json(row["policy"]) == canonical_json(policy), "state differs from issued resource")


def validate_run_transition(store: Journal, state: dict, op: dict, *, anchor: bool = False) -> dict:
    """Validate both sides of one append, even when later runs have been recorded."""
    from ai_task.run_acceptance import issuance_state

    state = issuance_state(state)
    problem = "state differs from journal"
    _check(op is not None and op["phase"] in ("intent", "confirmed"), problem)
    confirmed = op["phase"] == "confirmed"
    expected = op["preconditions"]
    revision, following = expected["revision"], expected["next_revision"]
    _number(revision, 0)
    _number(following)
    _check(following == revision + 1 and set(expected) == {
        "before", "revision", "next_revision", "delta", "previous_transition",
    }, problem)
    record = expected["delta"]
    rid = op["resource_id"]
    transition = op["operation_id"]
    run_id = record["id"]
    with store._transaction(write=False) as db:
        packet = _row(db.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone())
        _validate_delta(db, store.project, packet, record)
    result = {**record, "transition_id": transition, "revision": following}
    actual = state["runs"].get(run_id)
    current = state.get("lifecycle_revision", 0)
    _number(current, 0)
    if actual is None:
        _check(not confirmed and revision == current and state.get("lifecycle_transition") == expected["previous_transition"],
               problem)
        prior = state
    else:
        _check(canonical_json(actual) == canonical_json(result) and following <= current, problem)
        if anchor or not confirmed:
            _check(current == following and state.get("lifecycle_transition") == transition, problem)
        # record-run only appends. Rebuild the old prefix for historical
        # replay so its receipt is compared to the state it actually wrote.
        preceding = {}
        for key, run in state["runs"].items():
            _number(run["revision"])
            if run["revision"] < following:
                preceding[key] = run
        prior = {**state, "runs": preceding}
        if revision:
            prior.update(lifecycle_revision=revision, lifecycle_transition=expected["previous_transition"])
        else:
            prior.pop("lifecycle_revision", None)
            prior.pop("lifecycle_transition", None)
    if revision:
        _check(any(run["revision"] == revision and run["transition_id"] == expected["previous_transition"]
                   for run in prior["runs"].values()), problem)
    else:
        _check(expected["previous_transition"] is None and not prior["runs"], problem)
    _check(_digest(prior) == expected["before"], problem)
    receipt = None
    if actual is not None:
        after = {**prior, "runs": {**prior["runs"], run_id: result},
                 "lifecycle_transition": transition, "lifecycle_revision": following}
        if current == following:
            _check(canonical_json(after) == canonical_json(state), problem)
        if confirmed:
            receipt = {"transition_id": transition, "after": _digest(after), "revision": following}
            _check(canonical_json(op["receipt"]) == canonical_json(receipt), problem)
    # Packet issuance consumes begin, pending and confirmation. Recording
    # the run adds one intent and one confirmation to the packet revision.
    validate_step(store.project, packet, op, "record-run", start=_PACKET_REVISION,
                  revision=_PACKET_REVISION + 1 + int(confirmed), receipt=receipt)
    return result


def check_state_anchor(store: Journal, state: dict, run_id: str | None = None, *,
                       retry_acceptance: str | None = None) -> None:
    """Block other writers until a lost state publication is reconciled."""
    from ai_task.run_acceptance import check_acceptances

    check_acceptances(store, state, retry=retry_acceptance)
    op = store.latest_operation("record-run")
    if isinstance(store, Journal) and not store.project.profiled:
        from ai_task.runtime_state import verify_source

        verify_source(store, state, op, retry_acceptance)
    if store.project.generation == 2:
        from ai_task import state_index

        # Until the first record-run, the initial publication alone binds
        # the imported history. Later records cover it in their prefix hash.
        if op is None:
            state_index.check(store, allow_protected=True)
        imported = state.get("lifecycle_legacy")
        _check(isinstance(imported, dict) and isinstance(imported.get("runs"), dict), "unverified legacy import")
        history = (*imported["runs"], *state.get("run_timing", {}))
        if run_id:
            _check(all(run_id.casefold() != key.casefold() for key in history),
                   "run id already retained in legacy history")
    if op is None:
        _check(not state["runs"] and "lifecycle_revision" not in state and "lifecycle_transition" not in state,
               "missing state anchor")
        return
    if op["phase"] != "confirmed":
        _check(run_id and op["phase"] == "intent" and op["preconditions"]["delta"]["id"] == run_id,
               "unresolved state transition, retry its original run")
    validate_run_transition(store, state, op, anchor=True)


def _checked_state_after(state: dict, result: dict) -> dict:
    """Apply the next reader's byte and structure bounds to the exact writer format."""
    after = {**state, "runs": {**state["runs"], result["id"]: result},
             "lifecycle_revision": result["revision"], "lifecycle_transition": result["transition_id"]}
    raw = (json.dumps(after, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode()
    _check(len(raw) <= WORKTREE_PASS_BYTES, "updated state would exceed the reader byte limit")
    validate_state_payload(decode_evidence(raw, max_entries=100000))
    return after


def _record_run(store: Journal, state: dict, record: dict) -> dict:
    from ai_task import state_index
    from ai_task.run_acceptance import issuance_state

    project, run_id, resource_id = store.project, record["id"], record["packet_resource"]
    # This locked publication also covers recovery of an interrupted manual issuance.
    if record["status"] != "dry_run":
        from ai_task.runtime_state import project_view
        from ai_task.scheduling import worker_ownership_hold

        if hold := worker_ownership_hold(project_view(state), record["task_id"]):
            raise LifecycleError(hold)
    actual = state["runs"].get(run_id)
    op = store.find_operation(resource_id, "record-run", 1)
    if op is None:
        _check(actual is None, "run id already recorded")
        rev = state.get("lifecycle_revision", 0)
        expected = {"before": _digest(issuance_state(state)), "revision": rev, "next_revision": rev + 1,
                    "delta": record, "previous_transition": state.get("lifecycle_transition")}
        op = store.begin(resource_id, "record-run", 1, epoch=project.epoch,
                         revision=_PACKET_REVISION, preconditions=expected)
    expected = op["preconditions"]
    _check(canonical_json(expected["delta"]) == canonical_json(record), "state delta differs from intent")
    transition = op["operation_id"]
    result = validate_run_transition(store, state, op)
    if op["phase"] == "confirmed":
        return result

    def before_replace() -> None:
        _check(canonical_json(store.operation(transition)) == canonical_json(op)
               and _digest(read_state_v2(project)) == _digest(state), "state changed before publication")

    if actual is None:
        after = _checked_state_after(state, result)
        from ai_task.state import _workflow

        write = _write_physical if _workflow.get() is not None else _write_json_atomic
        write(state_path(project.root), after, before_replace=before_replace)
    # Recovery also crosses the rename durability boundary before acknowledgement.
    _sync_directory(state_path(project.root).parent)
    publication = state_index.snapshot(project)
    persisted = publication.state
    try:
        _check(run_id in persisted["runs"], "missing recorded run")
        validate_run_transition(store, persisted, op, anchor=True)
    except LifecycleError:
        _inspect(store, op, "state transition or delta differs from intent")
    _check(canonical_json(persisted.get("lifecycle_runtime")) == canonical_json(state.get("lifecycle_runtime")),
           "workflow changed during publication")
    _check(canonical_json(persisted.get("lifecycle_acceptances")) == canonical_json(state.get("lifecycle_acceptances")),
           "acceptance changed during publication")
    _advance(store, op, "confirmed", publication=publication,
             receipt={"transition_id": transition, "after": _digest(issuance_state(persisted)),
                      "revision": result["revision"]})
    return result


def reconcile_worker_intent(store: Journal, run_id: str) -> None:
    """Finish only the interrupted append under maintenance. Never grant a launch."""
    op = store.latest_operation("record-run")
    if not op or op["phase"] != "intent":
        return
    require_writers_open(store)
    _git_environment()
    with state_lock_v2(store.project):
        state = read_state_v2(store.project)
        check_state_anchor(store, state, run_id)
        record = op["preconditions"]["delta"]
        _check(op["epoch"] == store.project.epoch and record["packet_resource"] == op["resource_id"]
               and record["id"] == run_id and record.get("workflow") is True
               and record["status"] == "prepared" and record["worktree_resource"]
               and run_id not in state.get("lifecycle_runtime", {}).get("state", {}).get("runs", {}),
               "expected an interrupted worker issuance")
        risk = store.resource(op["resource_id"])["policy"]["confirm_risk"]
    with ExitStack() as writers:
        _confirm_replay(store, writers, state, op, risk)


def _replay_run(store: Journal, args: argparse.Namespace, writers: ExitStack) -> dict | None:
    from ai_task.run_acceptance import issuance_state

    """Reconcile the recorded delta and original evidence before looking at a new HEAD."""
    project = store.project
    with state_lock_v2(project):
        state = read_state_v2(project)
        check_state_anchor(store, state, args.run_id)
        current = state["runs"].get(args.run_id)
        _check(args.run_id not in state.get("lifecycle_runtime", {}).get("state", {}).get("runs", {}),
               "run already handed off, use a new run id")
        if current is None:
            op = store.latest_operation("record-run")
            if op is None or op["phase"] == "confirmed":
                return None
            _check(op["phase"] == "intent" and op["preconditions"]["before"] == _digest(issuance_state(state)),
                   "state differs from the original publication intent")
        else:
            op = store.operation(current.get("transition_id"))
        _check(op["action"] == "record-run" and op["epoch"] == project.epoch,
               "unexpected run transition")
        record = op["preconditions"]["delta"]
        _check(not record.get("workflow") and record["id"] == args.run_id and record["task_id"] == args.task
               and (record["status"] == "dry_run") == args.dry_run
               and record["packet_resource"] == op["resource_id"], "changed run request")

    return _confirm_replay(store, writers, state, op, args.confirm_risk)


def _confirm_replay(store: Journal, writers: ExitStack, state: dict, op: dict, confirm_risk: bool) -> dict:
    project = store.project
    record = op["preconditions"]["delta"]
    # Reject incompatible requests during read-only validation. A Git query
    # or a lost state transition requires a session before the first effect.
    for kind in ("packet", "log", "worktree"):
        rid = record[kind + "_resource"]
        if not rid and kind == "worktree":
            continue
        row = store.resource(rid)
        evidence = store.find_operation(rid, "issue", 1)
        _check(row["producer"] == record["id"] and row["kind"] == kind and row["status"] == "live"
               and row["policy"]["confirm_risk"] is confirm_risk and evidence is not None
               and evidence["phase"] == "confirmed" and evidence["epoch"] == project.epoch,
               "run no longer matches issuance")
        if kind == "worktree":
            path = project.root / row["path"]
            _check(path.resolve() == path and path.is_relative_to(project.root), "aliased run evidence")
            writers.enter_context(writer_session(store, None, "git"))
            identity = _observe_tree(project, row, evidence)
            _verify_receipt(store, row, evidence, identity)
        else:
            validate_run_file(store, row, evidence)
    if not record["worktree_resource"]:
        writers.enter_context(writer_session(store, None, "issue"))
    with state_lock_v2(project):
        _check(_digest(read_state_v2(project)) == _digest(state)
               and canonical_json(store.operation(op["operation_id"])) == canonical_json(op),
               "state changed during reconciliation")
        return _record_run(store, state, record)


def _prepare(store: Journal, args: argparse.Namespace, writers: ExitStack, *,
             checkout=None, prompt: str | None = None, named_worker: bool = False) -> dict:
    project, run_id = store.project, args.run_id
    root = project.root
    _check(bool(args.task and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", run_id or "")),
           "v2 issuance requires an explicit task and a stable --run-id")
    _check(prompt is not None or (args.backend == "auto" and not any(
        getattr(args, name) for name in (
            "wait", "no_provider_probes", "take_lease", "bulk", "no_bulk_check", "autonomous",
            "risk_ack", "seed_from", "seed_base", "seed_record", "codex_model", "codex_effort",
            "devin_model",
            "zcode_model", "zcode_effort", "policy",
        )
    )), "worker options are unavailable during v2 issuance")
    if prompt is None and (replayed := _replay_run(store, args, writers)) is not None:
        return replayed
    tasks = parse_backlog(root)
    task = next((task for task in tasks if task.id == args.task and task.is_open), None)
    _check(task is not None and task.agent != "human", "expected an open task available to agents")
    if project.generation == 2 and not project.profiled:
        from ai_task import inplace_access, project_mode

        if project_mode._transition_access.get() is not None:
            _check(args.dry_run is True and not args.issue_only, "only an isolated trial dry run is allowed")
        else:
            # Recheck the receipt under maintenance. Manual issuance keeps the absence check.
            inplace_access.require_task(project, task, worker=named_worker)
    enforce_dor_gaps(dor_gaps_for_root(root, open_only=False, task_id=task.id))
    config = read_issue_config(root)
    policy_name = args.policy or config.get("default_policy", "default")
    policy, identity = read_issue_policy(root, policy_name)
    timeout = float(config.get("worktree_creation_timeout_seconds", 300))
    _check(math.isfinite(timeout) and timeout > 0, "invalid worktree timeout")
    if not args.dry_run:
        from ai_task.backlog import archived_done_ids
        from ai_task.runtime_state import project_view
        from ai_task.scheduling import (
            blocks_new_attempt,
            delivery_dependencies,
            wave_active,
            wave_capacity,
        )

        # Exact manual replays returned above. Every new checkout must
        # reserve a distinct task and wait for accepted dependencies.
        with state_lock_v2(project):
            view = project_view(read_state_v2(project))
            active = wave_active(view)
            _check(run_id not in view["runs"], "run already issued, inspect retained attempt")
            for existing in view["runs"].values():
                if existing["task_id"] == task.id and blocks_new_attempt(existing):
                    raise LifecycleError(f"task already issued, inspect retained attempt {existing['id']} "
                                         f"({existing['status']}) before retrying")
            _check(set(task.depends_on) <= delivery_dependencies(tasks, view, archived_done_ids(root)),
                   "unfinished task dependencies")
        _check(wave_capacity(root, policy, 1, active=active)["allowed"] == 1,
               "wave storage blocked: check free space, active runs and the project reserve before starting")
        enforce_risk_confirm(task, policy, args.confirm_risk, risk_ack=getattr(args, "risk_ack", None))
    packet = (prompt if prompt is not None else packet_text(root, task, policy, [])).encode()
    mode = "dry-run" if args.dry_run else "worker" if prompt is not None else "issue-only"
    log = f"{run_id} {task.id} {mode}\n".encode()
    rel, branch = runs.planned_worktree(root, task, run_id)
    run_dir = root / ".ai-task/runs" / run_id
    tree = project.worktrees and not args.dry_run
    # One session spans the first Git query, ref transaction (including its
    # hooks), checkout, packet/log and the final durable state publication.
    if tree:
        _check(not any((run.get("worktree_branch") or "").casefold() == branch.casefold()
                       for run in view["runs"].values()), "worker branch name already issued, choose a distinct run ID")
        writers.enter_context(writer_session(store, None, "git"))
    base = _git(root, "rev-parse", "--verify", "HEAD^{commit}").decode().strip() if tree else None
    # Journal ids are 32 hexadecimal characters. Size the final state before
    # reserving resources and repeat with the assigned ids before replacement.
    placeholder = "0" * 32
    record = _run_delta(run_id, task.id, args.dry_run, rel if tree else None,
                        placeholder, placeholder, placeholder if tree else None, workflow=prompt is not None)
    with state_lock_v2(project):
        state = read_state_v2(project)
        check_state_anchor(store, state, run_id)
        from ai_task.runtime_state import project_view

        _check(task.id not in project_view(state).get("leases", {}), "task is leased")
        _check(run_id not in state.get("review_queue", []), "run is under review")
        _checked_state_after(state, {**record, "transition_id": placeholder,
                                     "revision": state.get("lifecycle_revision", 0) + 1})
        plan = store.plan(run_id, "1", rel if project.worktrees else run_dir / "packet.md", args.dry_run)
    policy_key = {"task": task.id, "policy": identity[0], "policy_hash": identity[1],
                  "confirm_risk": args.confirm_risk, "plan": plan, "base": base, "retained": True}
    if prompt is not None:
        policy_key["workflow"] = True
        settings = config.get("archive_retirement")
        if (project.generation == 1 and not project.profiled and isinstance(settings, dict)
                and settings.get("automatic") is True and all(type(value) is bool for value in settings.values())):
            policy_key["archive_retirement"] = _digest(settings)
            branches = config.get("branch_retirement")
            if isinstance(branches, dict) and branches.keys() == {"automatic"} and branches["automatic"] is True:
                policy_key["branch_retirement"] = _digest(branches)
    packet_row = store.reserve(run_id, "1", "packet", 1, run_dir / "packet.md", policy=policy_key)
    log_row = store.reserve(run_id, "1", "log", 1, run_dir / "issuance.log", policy=policy_key)
    tree_row = store.reserve(run_id, "1", "worktree", 1, rel, policy=policy_key,
                             ref=f"refs/heads/{branch}") if tree else None
    runs_parent = _identity(run_dir.parent)
    if not tree:
        # Local issuance starts writing files only after journal reservation.
        writers.enter_context(writer_session(store, None, "issue"))
    packet_identity = _issue_file(store, packet_row, packet)
    log_identity = _issue_file(store, log_row, log)
    state_hash = _digest(state)

    def confirm_inputs() -> None:
        _check(_digest(read_state_v2(project)) == state_hash, "state changed while issuing run")
        _private(run_dir, directory=True)
        _check(_identity(run_dir.parent) == runs_parent
               and _file_identity(root / packet_row["path"], len(packet)) == packet_identity
               and _file_identity(root / log_row["path"], len(log)) == log_identity,
               "run evidence changed while issuing run")
        policy_path = root / ".ai-task/policies" / f"{policy_name}.toml"
        _check(_hash(_input(policy_path, VERIFY_POLICY_RECEIPT_LIMIT)) == identity[1]
               and read_issue_config(root) == config, "policy changed while issuing run")

    if tree:
        _issue_tree(store, tree_row, base, timeout, confirm_inputs, checkout=checkout)
    record.update(packet_resource=packet_row["resource_id"], log_resource=log_row["resource_id"],
                  worktree_resource=tree_row["resource_id"] if tree else None)
    with state_lock_v2(project):
        confirm_inputs()
        return _record_run(store, state, record)


def issue_worker(project: Project, args: argparse.Namespace, *, task_id: str, run_id: str, prompt: str) -> dict:
    """Issue once to the registered caller. A retry never inherits launch authority."""
    from ai_task import runtime_state, state

    _check(project == runtime_state.require_producer() and state._workflow.get().writer.kind == "worker"
           and project.worktrees and not project.profiled
           and not args.dry_run and not args.issue_only and isinstance(prompt, str) and prompt,
           "expected ordinary workflow issuance")
    _git_environment()
    request = argparse.Namespace(**{**vars(args), "task": task_id, "run_id": run_id})
    try:
        with runtime_state.maintenance(project), ExitStack() as writers:
            store = Journal(project.root)
            _check(store.project == project, "stale project binding")
            with state_lock_v2(project):
                runtime_state._snapshot(store)
            record = _prepare(store, request, writers, prompt=prompt,
                              named_worker=getattr(args, "task", None) == task_id)
            state._workflow.get().grants.add(run_id)
            return record
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise LifecycleError("worker issuance unavailable, inspect retained data") from exc


def issue_run(project: Project, args: argparse.Namespace, *, checkout=None) -> dict:
    if checkout is not None:
        from ai_task.profile_git import Checkout

        _check(type(checkout) is Checkout and checkout.plan.root == project.root
               and checkout.plan.interval.registration.project_id == project.project_id
               and checkout.plan.run == args.run_id and checkout.plan.task == args.task
               and project.worktrees and not args.dry_run, "unexpected profile checkout")
    if project.profiled and project.generation == 2:
        from ai_task.profile_transition import require_write

        require_write(project, args=args)
    _check(project.mode == "v2" and (args.issue_only or args.dry_run), "worker launch is unavailable")
    _git_environment()
    try:
        store = Journal(project.root)
        _check(store.project == project, "stale project binding")
        store.check()
        with worktree_maintenance_lock(project.root, create=False), ExitStack() as writers:
            require_writers_open(store)
            return _prepare(store, args, writers, checkout=checkout)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        raise LifecycleError("run issuance unavailable, inspect retained data") from exc
