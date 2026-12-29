"""Verify-profile domain for the ai-task CLI.

`[verify]` policy readers, verify-profile resolution (including the web-e2e
keyword heuristic), the pipefail-aware profile command runner, and the
verify report writer. The `verify` command shell stays in the entrypoint:
tests monkeypatch ``at.run_verify_commands`` / ``at.verify_profile_commands``,
so the shell must keep resolving those names through the entrypoint globals
(the functions themselves live here; no package-internal caller bypasses the
patch).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, NotRequired, TypedDict

from ai_task._shared import app_path, die
from ai_task.backlog import Task, task_metadata
from ai_task.local_storage import open_local_regular_file, read_local_regular_file
from ai_task.policy import VERIFY_POLICY_RECEIPT_LIMIT
from ai_task.project_mode import open_legacy_output, require_legacy_execution
from ai_task.state import state_path

WEB_UI_VERIFY_KEYWORDS = (
    "web",
    "ui",
    "frontend",
    "front-end",
    "playwright",
    "e2e",
    "end-to-end",
    "browser",
    "streamlit",
    "gradio",
    "nicegui",
    "htmx",
    "react",
    "vue",
    "svelte",
    "dashboard",
    "landing page",
    "webpack",
    "vite",
    "next.js",
    "nextjs",
    "spa",
)

PROOF_HEADER = "\n## Verification input proof\n\n```json\n"
VERIFY_CHECKOUT_RECEIPT = "verify_checkout_receipt"
VERIFY_AUXILIARY = "verify_auxiliary"
VERIFY_REPORT = "verify-report.md"
VERIFY_AUXILIARY_REPORT = "verify-auxiliary-report.md"
VERIFY_AUXILIARY_TOKEN = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
_VERIFY_REPORT_HEADER = "# ai-task verify report"
VERIFY_RECEIPT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}")
_SHA256 = re.compile(r"[a-f0-9]{64}")
_GIT_OID = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_VERIFY_REPORT_LIMIT = 4 * 1024 * 1024
_RECEIPT_MAX_STEPS = 64
_RECEIPT_MAX_ENVIRONMENT = 16
_RECEIPT_MAX_INPUT_LENGTH = 1024
_GIT_CHECKOUT_OVERRIDES = {
    "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_REPLACE_REF_BASE",
}


class VerifyCandidate(TypedDict):
    task_id: str
    revision: str
    tree: str
    policy_sha256: str
    inputs_sha256: str | None
    recipe_sha256: NotRequired[str]


def parse_verify_candidate(raw: str) -> VerifyCandidate:
    """Parse the opt-in caller's bounded expected Verify inputs."""
    try:
        value = json.loads(raw) if len(raw) <= 2048 else None
    except (ValueError, RecursionError):
        value = None
    required = {"task_id", "revision", "tree", "policy_sha256", "inputs_sha256"}
    if not isinstance(value, dict) or not required <= value.keys() <= required | {"recipe_sha256"}:
        die("invalid expected Verify candidate")
    formats = {"task_id": VERIFY_RECEIPT_ID, "revision": _GIT_OID, "tree": _GIT_OID,
               "policy_sha256": _SHA256, "inputs_sha256": _SHA256}
    if "recipe_sha256" in value:
        formats["recipe_sha256"] = _SHA256
    for key, pattern in formats.items():
        item = value[key]
        if key == "inputs_sha256" and item is None:
            continue
        if not isinstance(item, str) or not pattern.fullmatch(item):
            die("invalid expected Verify candidate")
    return VerifyCandidate(**value)


def managed_verify_run(run: dict[str, Any], run_id: str, task_id: str) -> bool:
    """Check registration before the guarded path trusts any stored path."""
    return bool(
        VERIFY_RECEIPT_ID.fullmatch(run_id) and run.get("id") == run_id
        and run.get("task_id") == task_id and not run.get("retired_at")
        and run.get("status") in {"needs_review", "completed", "done"}
        and run.get("worktree_path") == f".ai-task/worktrees/{run_id}"
        and run.get("run_dir") == f".ai-task/runs/{run_id}"
    )


def parse_verify_command_runner(raw: str) -> list[str]:
    """Accept only a bounded argv prefix from the trusted CLI caller."""
    try:
        value = json.loads(raw) if len(raw) <= 8192 else None
    except (ValueError, RecursionError):
        value = None
    if (not isinstance(value, list) or not 1 <= len(value) <= 32
            or any(not isinstance(arg, str) or not 1 <= len(arg) <= 4096 or "\0" in arg for arg in value)
            or not Path(value[0]).is_absolute()):
        die("invalid Verify command runner argv")
    return value


def configured_verify_checkout(root: Path, run: dict[str, Any], cwd: Path) -> dict[str, Any] | None:
    """Observe the registered checkout and its clean tracked Git candidate."""
    path = root / (run.get("worktree_path") or "")
    if path != cwd or _GIT_CHECKOUT_OVERRIDES.intersection(os.environ):
        return None
    env = {
        **os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "",
    }

    def git(directory: Path, *args: str, ok: tuple[int, ...] = (0,), data: bytes | None = None) -> bytes:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *args],
            cwd=directory, env=env, input=data, stdin=subprocess.DEVNULL if data is None else None,
            capture_output=True, check=False, timeout=10,
        )
        if result.returncode not in ok:
            raise ValueError("unexpected Git probe result")
        return result.stdout

    try:
        if not cwd.is_relative_to(root) or cwd.resolve(strict=True) != cwd:
            return None
        top, common, admin, revision, tree = os.fsdecode(git(
            cwd, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir",
            "--absolute-git-dir", "HEAD", "HEAD^{tree}",
        )).splitlines()
        if Path(top) != cwd or not (_GIT_OID.fullmatch(revision) and _GIT_OID.fullmatch(tree)):
            return None
        if cwd != root and Path(common).resolve() != Path(os.fsdecode(git(
            root, "rev-parse", "--path-format=absolute", "--git-common-dir",
        )).rstrip("\n")).resolve():
            return None
        entries = git(cwd, "ls-files", "-s", "-v", "-z").rstrip(b"\0").split(b"\0")
        paths = []
        for entry in filter(None, entries):
            # Status skips assume-unchanged and skip-worktree entries.
            if not entry.startswith(b"H "):
                return None
            name = entry.split(b"\t", 1)[1]
            paths.append(name)
            if entry.startswith(b"H 160000 "):
                submodule = cwd / os.fsdecode(name)
                if submodule.is_symlink() or (submodule.exists() and any(submodule.iterdir())):
                    # A populated submodule may have its own filters. Its
                    # checkout needs separate inspection before it is trusted.
                    return None
        filters = git(cwd, "config", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$", ok=(0, 1))
        if filters and paths:
            drivers = {key.removeprefix(b"filter.").rsplit(b".", 1)[0] for key in filters.splitlines()}
            attributes = git(cwd, "check-attr", "--stdin", "-z", "filter", data=b"\0".join(paths) + b"\0")
            if drivers.intersection(attributes.split(b"\0")[2::3]):
                return None
        if git(cwd, "status", "--porcelain", "-z", "--untracked-files=normal", "--ignore-submodules=none"):
            return None
        registration = b"worktree " + os.fsencode(cwd.as_posix()) + b"\0HEAD " + revision.encode() + b"\0"
        if not any(row.startswith(registration) and b"\0prunable" not in row for row in
                   git(root, "worktree", "list", "--porcelain", "-z").split(b"\0\0")):
            return None
        worktree_info, admin_info = cwd.stat(), Path(admin).stat()
    except (IndexError, OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return None
    return {
        "revision": revision, "tree": tree,
        "identity": [worktree_info.st_dev, worktree_info.st_ino, admin_info.st_dev, admin_info.st_ino],
    }


def configured_verify_attempt(run: dict[str, Any]) -> list[Any]:
    """Use the worker launch and attempt history already recorded on the run."""
    attempts = run.get("attempts")
    return [run.get("started_at"), run.get("worker_started_at"), len(attempts) if isinstance(attempts, list) else 0]


def _configured_verify_runs(root: Path) -> dict[str, Any]:
    from ai_task import runtime_state
    from ai_task.state import load_state

    if runtime_state.current() is not None:
        return load_state(root)["runs"]
    with open_local_regular_file(state_path(root)) as state:
        return json.load(state)["runs"]


def _configured_verify_report(root: Path, run_id: str, run: dict[str, Any], *, auxiliary: bool = False) -> bytes:
    report = app_path(root) / "runs" / run_id / (VERIFY_AUXILIARY_REPORT if auxiliary else VERIFY_REPORT)
    if run.get("verify_report") != str(report.relative_to(root)) or report.parent.resolve(strict=True) != report.parent:
        raise ValueError("Verify report is outside its registered run directory")
    return read_local_regular_file(report, _VERIFY_REPORT_LIMIT)


def verify_report_proof(data: bytes) -> dict[str, Any] | None:
    """Read the final input-proof block of a report whose digest was checked."""
    _, header, contents = data.decode().rpartition(PROOF_HEADER)
    if not header or not contents.endswith("\n```\n"):
        return None
    proof = json.loads(contents[:-5])
    return proof if isinstance(proof, dict) else None


def _configured_verify_origin(
    root: Path, runs: dict[str, Any], run_id: str, report: bytes,
) -> str | None:
    """A reused Verify receipt depends on the one fresh report it consumed."""
    proof = verify_report_proof(report)
    if not proof or proof.get("run") != run_id:
        raise ValueError("missing Verify reuse proof")
    if proof.get("execution") == "worker-check":
        return None
    origin_id = proof.get("origin_run")
    digest = proof.get("origin_report_sha256")
    if not (
        proof.get("execution") == "reused" and isinstance(origin_id, str)
        and VERIFY_RECEIPT_ID.fullmatch(origin_id) and origin_id != run_id and _is_sha256(digest)
    ):
        raise ValueError("unsupported Verify origin")
    origin = runs.get(origin_id, {})
    if (
        origin.get("id") != origin_id or origin.get("task_id") != runs[run_id].get("task_id")
        or origin.get("verify_status") != "passed" or origin.get("status") == "superseded"
        or origin.get("retired_at") or origin.get("verify_proof_sha256") != digest
        or hashlib.sha256(_configured_verify_report(root, origin_id, origin)).hexdigest() != digest
    ):
        raise ValueError("Verify origin is no longer current")
    return origin_id


def _configured_verify_read_binding(run: dict[str, Any], auxiliary: bool) -> object:
    if auxiliary:
        identity = ("id", "task_id", "status", "retired_at", "run_dir", "worktree_path")
        return [*(run.get(key) for key in identity), configured_verify_attempt(run), run.get(VERIFY_AUXILIARY)]
    return {key: value for key, value in run.items() if key != VERIFY_AUXILIARY}


def configured_verify_receipt(
    root: Path, run_id: str, *, schema_version: int = 1, auxiliary_token: str | None = None,
) -> dict[str, Any]:
    """Read the receipt for one explicit run without refreshing delivery state."""
    return _receipt_from_runs(root, run_id, schema_version, auxiliary_token)


def _receipt_from_runs(
    root: Path, run_id: str, schema_version: int, auxiliary_token: str | None,
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inventory callers pin state across all receipts. Single reads recheck it here."""
    unavailable: dict[str, Any] = {"schema_version": schema_version, "status": "unavailable"}
    if not VERIFY_RECEIPT_ID.fullmatch(run_id):
        return unavailable
    unavailable["run_id"] = run_id
    if schema_version not in (1, 2):
        return unavailable
    auxiliary = auxiliary_token is not None
    try:
        runs = snapshot if snapshot is not None else _configured_verify_runs(root)
        run = runs.get(run_id, {})
        observed = run.get(VERIFY_AUXILIARY, {}) if auxiliary else run
        if auxiliary and observed.get("token") != auxiliary_token:
            return unavailable
        receipt = observed.get(VERIFY_CHECKOUT_RECEIPT)
        task_id, profile = run.get("task_id"), observed.get("verify_profile")
        if (
            not isinstance(receipt, dict) or receipt.get("schema_version") != 1
            or run.get("id") != run_id or receipt.get("run_id") != run_id
            or observed.get("verify_status") != "passed"
            or run.get("status") == "superseded" or run.get("retired_at")
            or not all(isinstance(value, str) and VERIFY_RECEIPT_ID.fullmatch(value) for value in (task_id, profile))
            or (receipt.get("task_id"), receipt.get("profile")) != (task_id, profile)
            or receipt.get("attempt") != configured_verify_attempt(run)
        ):
            return unavailable
        digest = receipt.get("report_sha256")
        if receipt.get("require_proof") and (auxiliary or digest != observed.get("verify_proof_sha256")):
            return unavailable
        report_data = _configured_verify_report(root, run_id, observed, auxiliary=auxiliary)
        if hashlib.sha256(report_data).hexdigest() != digest:
            return unavailable
        cwd = root / (run.get("worktree_path") or "")
        checkout = configured_verify_checkout(root, run, cwd)
        if checkout is None or checkout != receipt.get("checkout"):
            return unavailable
        recipe = {}
        origin_id = None
        if schema_version == 2:
            recipe = receipt.get("recipe_evidence")
            if not _verify_recipe_evidence_current(root, recipe, report_data, receipt.get("require_proof")):
                return unavailable
            if any(step["outcome"] == "validated_reuse" for step in recipe["steps"]):
                origin_id = _configured_verify_origin(root, runs, run_id, report_data)
        latest = snapshot if snapshot is not None else _configured_verify_runs(root)
        if _configured_verify_read_binding(latest.get(run_id, {}), auxiliary) != (
            _configured_verify_read_binding(run, auxiliary)
        ):
            return unavailable
        if origin_id and _configured_verify_read_binding(latest.get(origin_id, {}), False) != (
            _configured_verify_read_binding(runs[origin_id], False)
        ):
            return unavailable
    except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
        return unavailable
    return {
        **unavailable, "status": "passed", "task_id": task_id, "profile": profile,
        "revision": checkout["revision"], "tree": checkout["tree"], **recipe,
    }


def _receipt_json_digest(value: Any) -> str:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _recipe_digest(steps: list[dict[str, str]]) -> str:
    return _receipt_json_digest([
        "ai-task.verify-recipe.v2", [[step["phase"], step["command_sha256"]] for step in steps],
    ])


def configured_verify_recipe_digest(preparation: list[str], commands: list[str]) -> str | None:
    if not commands or len(preparation) + len(commands) > _RECEIPT_MAX_STEPS:
        return None
    return _recipe_digest([
        _verify_recipe_step(phase, command)
        for phase, entries in (("preparation", preparation), ("verification", commands))
        for command in entries
    ])


def _verify_recipe_step(phase: str, command: str) -> dict[str, str]:
    return {"phase": phase, "command_sha256": hashlib.sha256(command.encode("utf-8")).hexdigest()}


def _is_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256.fullmatch(value) is not None


def _recipe_evidence_line(evidence: dict[str, Any]) -> str:
    return f"Recipe evidence SHA-256: {_receipt_json_digest(evidence)}"


def _verify_recipe_evidence_current(root: Path, evidence: Any, report: bytes, has_reuse_proof: bool) -> bool:
    if not isinstance(evidence, dict) or set(evidence) != {
        "policy", "policy_sha256", "recipe_sha256", "inputs_sha256", "steps",
    }:
        return False
    name = evidence["policy"]
    steps = evidence["steps"]
    if not (
        isinstance(name, str) and VERIFY_RECEIPT_ID.fullmatch(name)
        and _is_sha256(evidence["policy_sha256"])
        and (evidence["inputs_sha256"] is None or _is_sha256(evidence["inputs_sha256"]))
        and isinstance(steps, list) and 1 <= len(steps) <= _RECEIPT_MAX_STEPS
    ):
        return False
    verification_started = False
    for step in steps:
        if not (
            isinstance(step, dict) and set(step) == {"phase", "command_sha256", "outcome"}
            and _is_sha256(step["command_sha256"])
        ):
            return False
        if step["phase"] == "verification":
            verification_started = True
            if step["outcome"] == "fresh" or (step["outcome"] == "validated_reuse" and has_reuse_proof is True):
                continue
        elif step["phase"] == "preparation" and not verification_started and step["outcome"] == "fresh":
            continue
        return False
    if not verification_started or evidence["recipe_sha256"] != _recipe_digest(steps):
        return False
    # This line is in the report header, ahead of any command output.
    header = f"{_VERIFY_REPORT_HEADER}\n\n{_recipe_evidence_line(evidence)}\n"
    if not report.startswith(header.encode("utf-8")):
        return False
    path = app_path(root) / "policies" / f"{name}.toml"
    return path.parent.resolve(strict=True) == path.parent and hashlib.sha256(
        read_local_regular_file(path, VERIFY_POLICY_RECEIPT_LIMIT),
    ).hexdigest() == evidence["policy_sha256"]


def observe_verify_receipt_inputs(
    profile: dict[str, Any], inputs: dict[str, Any] | None, env: dict[str, str] | None,
) -> tuple[str | None, frozenset[str]] | None:
    """Return the bounded effective-input fingerprint, or refuse unproved scope."""
    environment = {}
    if "receipt_inputs" in profile:
        declaration = profile["receipt_inputs"]
        if not isinstance(declaration, dict) or set(declaration) != {"environment"}:
            return None
        environment = declaration["environment"]
        if not isinstance(environment, dict) or not 1 <= len(environment) <= _RECEIPT_MAX_ENVIRONMENT:
            return None
    observed = []
    for name, allowed in sorted(environment.items()):
        if not (
            re.fullmatch(r"[A-Z_][A-Z0-9_]{0,63}", name)
            and isinstance(allowed, list) and len(allowed) <= _RECEIPT_MAX_ENVIRONMENT
            and all(isinstance(value, str) and len(value) <= _RECEIPT_MAX_INPUT_LENGTH for value in allowed)
            and len(allowed) == len(set(allowed))
        ):
            return None
        value = env[name] if env and name in env else os.environ.get(name)
        if value is not None and value not in allowed:
            return None
        observed.append([name, value])
    selection = None
    if inputs:
        if len(inputs["test_paths"]) > _RECEIPT_MAX_STEPS:
            return None
        selection = [inputs["test_paths"], inputs["preparation_mode"]]
    digest = _receipt_json_digest(["ai-task.verify-inputs.v2", selection, observed]) if selection or observed else None
    return digest, frozenset(environment)


def configured_verify_recipe_evidence(
    policy_identity: tuple[str, str], preparation: list[str], commands: list[str],
    results: list[dict[str, Any]], proof: dict[str, Any] | None,
    observed_inputs: tuple[str | None, frozenset[str]],
) -> dict[str, Any] | None:
    """Describe the resolved commands whose passing outcomes Verify observed."""
    policy_name, policy_sha256 = policy_identity
    count = len(preparation) + len(commands)
    if not (VERIFY_RECEIPT_ID.fullmatch(policy_name) and commands and count == len(results) <= _RECEIPT_MAX_STEPS):
        return None
    inputs_sha256, environment_names = observed_inputs
    steps = []
    for index, (command, result) in enumerate(zip([*preparation, *commands], results, strict=True)):
        phase = "preparation" if index < len(preparation) else "verification"
        if (
            result.get("command") != command or result.get("phase", "verification") != phase
            or type(result.get("exit_code")) is not int or result["exit_code"] != 0 or result.get("dry_run")
        ):
            return None
        worker_check = result.get("worker_check_id")
        earlier_run = result.get("reused_from")
        if worker_check and not (
            phase == "verification" and not earlier_run and proof and proof.get("execution") == "worker-check"
        ):
            return None
        if earlier_run and not (
            phase == "verification" and proof and proof.get("execution") == "reused"
            and environment_names.issubset(proof.get("manifest", {}).get("environment", []))
        ):
            return None
        steps.append({
            **_verify_recipe_step(phase, command),
            "outcome": "validated_reuse" if worker_check or earlier_run else "fresh",
        })
    return {
        "policy": policy_name, "policy_sha256": policy_sha256,
        "recipe_sha256": _recipe_digest(steps), "inputs_sha256": inputs_sha256, "steps": steps,
    }


def task_context_suggests_web_e2e(task: Task | None) -> bool:
    if not task:
        return False
    text = task.block.lower()
    return any(keyword in text for keyword in WEB_UI_VERIFY_KEYWORDS)


def verify_settings(policy: dict[str, Any]) -> dict[str, Any]:
    raw = policy.get("verify", {})
    return raw if isinstance(raw, dict) else {}


def verify_profiles(policy: dict[str, Any]) -> dict[str, Any]:
    profiles = verify_settings(policy).get("profiles", {})
    return profiles if isinstance(profiles, dict) else {}


def task_verify_profile(task: Task | None) -> str:
    if not task:
        return ""
    block_lines = task.block.splitlines()
    return task_metadata(block_lines, "Verify").strip().lower()


def resolve_verify_profile(
    policy: dict[str, Any],
    *,
    task: Task | None,
    run_record: dict[str, Any] | None,
    cli_profile: str | None,
) -> tuple[str, str]:
    """Return (profile_name, resolution_source)."""
    settings = verify_settings(policy)
    profiles = verify_profiles(policy)
    if cli_profile:
        name = cli_profile.strip().lower()
        source = "cli"
    elif run_record and str(run_record.get("verify_profile", "") or "").strip():
        name = str(run_record["verify_profile"]).strip().lower()
        source = "run"
    elif task_verify_profile(task):
        name = task_verify_profile(task)
        source = "task_verify"
    elif (
        task
        and task_context_suggests_web_e2e(task)
        and "web-e2e" in profiles
        and not task_verify_profile(task)
    ):
        name = "web-e2e"
        source = "task_context"
    else:
        name = str(settings.get("default_profile", "none") or "none").strip().lower()
        source = "policy_default"
    if name not in profiles:
        known = ", ".join(sorted(profiles)) or "(none)"
        die(f"unknown verify profile: {name} (known: {known})")
    return name, source


def verify_profile_commands(policy: dict[str, Any], profile_name: str) -> list[str]:
    profile = verify_profiles(policy).get(profile_name, {})
    if not isinstance(profile, dict):
        die(f"invalid verify profile config: {profile_name}")
    commands = profile.get("commands", [])
    if not isinstance(commands, list):
        die(f"verify profile {profile_name} commands must be a list")
    return [str(cmd).strip() for cmd in commands if str(cmd).strip()]


def verify_profile_preparation(policy: dict[str, Any], profile_name: str) -> list[str]:
    """Explicit project-owned runtime preparation; no implicit installer or model call."""
    commands = verify_profiles(policy).get(profile_name, {}).get("prepare_commands", [])
    if not isinstance(commands, list) or any(not isinstance(c, str) or not c.strip() for c in commands):
        die(f"verify profile {profile_name} prepare_commands must contain non-empty command strings")
    return [c.strip() for c in commands]


def _verify_input_declaration(raw: object) -> dict[str, list[str]]:
    if not isinstance(raw, dict) or set(raw) != {"test_paths", "preparation_modes"}:
        die("Verify required_inputs must declare test_paths and preparation_modes")
    for key, values in raw.items():
        if not isinstance(values, list) or not values or any(
            not isinstance(value, str) or not value or len(value) > 1024 for value in values
        ) or len(set(values)) != len(values):
            die(f"Verify required_inputs.{key} must be a nonempty list of distinct strings")
    for name in raw["test_paths"]:
        path = PurePosixPath(name)
        if (
            path.is_absolute() or not path.parts or path.as_posix() != name
            or set(path.parts) & {"..", ".git", ".ai-task"}
            or not re.fullmatch(r"[\w./-]+", name) or name.startswith("-")
        ):
            die("Verify required_inputs.test_paths must be normalized repo-relative paths")
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", mode) for mode in raw["preparation_modes"]):
        die("Verify required_inputs.preparation_modes must be simple names")
    return {key: sorted(values) for key, values in raw.items()}


def verify_test_path_available(cwd: Path, name: str) -> bool:
    try:
        selected = (cwd / name).resolve(strict=True)
        return selected.is_relative_to(cwd) and (selected.is_file() or selected.is_dir())
    except (OSError, RuntimeError):
        return False


def resolve_verify_inputs(
    profile: str, recipe: dict[str, Any], cwd: Path, run: dict[str, Any] | None,
    *, test_paths: list[str] | None, preparation_mode: str | None, replace: bool,
) -> tuple[dict[str, Any] | None, str, bool]:
    """Return a validated run/profile binding, invocation origin, and replacement status."""
    explicit = test_paths is not None or preparation_mode is not None
    if "required_inputs" not in recipe:
        if explicit or replace:
            die("Verify input options require a profile with required_inputs")
        return None, "", False
    if run is None:
        die("Verify profiles with required_inputs need --run-id")
    declaration = _verify_input_declaration(recipe["required_inputs"])
    fingerprint = hashlib.sha256(json.dumps(declaration, sort_keys=True).encode()).hexdigest()
    saved = run.get("verify_inputs")
    if explicit:
        if not test_paths or preparation_mode is None:
            die("provide both --select-test and --preparation-mode for required Verify inputs")
        origin = "cli"
    else:
        if replace:
            die("--replace-inputs needs an explicit test selection and preparation mode")
        if not isinstance(saved, dict) or not saved:
            die("Verify inputs are required: supply --select-test and --preparation-mode")
        test_paths = saved.get("test_paths")
        preparation_mode = saved.get("preparation_mode")
        origin = "recorded"
    binding = {
        "profile": profile,
        "declaration_sha256": fingerprint,
        "test_paths": test_paths,
        "preparation_mode": preparation_mode,
    }
    changed = saved is not None and saved != binding
    if changed and not replace:
        die("Verify inputs differ from the recorded run/profile selection; use --replace-inputs with both inputs")
    if not (
        isinstance(test_paths, list) and test_paths
        and all(isinstance(path, str) and path in declaration["test_paths"] for path in test_paths)
        and len(test_paths) == len(set(test_paths))
        and preparation_mode in declaration["preparation_modes"]
    ):
        die("Verify test selection or preparation mode is outside the profile declaration")
    for name in test_paths:
        if not verify_test_path_available(cwd, name):
            die(f"declared Verify test path is unavailable in the run checkout: {name}")
    return binding, origin, changed


def verify_input_environment(inputs: dict[str, Any]) -> dict[str, str]:
    return {
        "AI_TASK_VERIFY_TEST_PATHS": json.dumps(inputs["test_paths"]),
        "AI_TASK_VERIFY_PREPARATION_MODE": inputs["preparation_mode"],
    }


def pipefail_shell() -> str | None:
    """Locate a POSIX shell that supports ``set -o pipefail`` for verify steps.
    """
    if os.name == "nt":
        return None
    for name in ("bash", "zsh"):
        path = shutil.which(name)
        if path:
            return path
    return None


# Shell names whose `-c <command>` argument starts a NEW shell without pipefail.
NESTED_PIPE_WRAPPER_SHELLS = frozenset({"bash", "sh", "zsh"})
# A single `|` (pipe or `|&`), not `||` (logical or).
_SINGLE_PIPE_RE = re.compile(r"(?<!\|)\|(?!\|)")
# Short-option cluster containing `c` (`-c`, `-lc`, `-ec`, ...), not long options.
_DASH_C_CLUSTER_RE = re.compile(r"-[A-Za-z]*c[A-Za-z]*")


def _shell_c_inners(
    tokens: list[str], positions: set[int] | None = None
) -> list[tuple[str, bool]]:
    """(inner_command, pipefail_flag) for each `<shell> -c <inner>` in tokens.

    Walks the shared `sh|bash|zsh ... -c` wrapper shape: option flags are
    skipped (the option-argument of `-o`/`+o` goes with them), an operand
    before `-c` means a script-file invocation, not a wrapper. pipefail_flag
    is True only when the LAST pipefail option-argument enables it: `+o
    pipefail` or a re-toggle disables it again and must not count as
    protection. ``positions`` restricts which token
    indexes may start a wrapper; the default scans every position (the
    profile-command consumer's preexisting contract).
    """
    pairs: list[tuple[str, bool]] = []
    for index, token in enumerate(tokens):
        if positions is not None and index not in positions:
            continue
        if token.rsplit("/", 1)[-1] not in NESTED_PIPE_WRAPPER_SHELLS:
            continue
        rest = tokens[index + 1 :]
        inner: str | None = None
        pipefail = False
        pos = 0
        while pos < len(rest):
            arg = rest[pos]
            if _DASH_C_CLUSTER_RE.fullmatch(arg):
                if pos + 1 < len(rest):
                    inner = rest[pos + 1]
                break
            if arg in ("-o", "+o"):
                if pos + 1 < len(rest):
                    name = rest[pos + 1].strip().lower()
                    if name == "pipefail":
                        pipefail = arg == "-o"
                    elif name == "nopipefail":
                        pipefail = arg == "+o"
                pos += 2  # skip the option name consumed by -o/+o
                continue
            if arg.startswith("-") and len(arg) > 1:
                pos += 1  # other option flag
                continue
            break  # operand before -c: a script-file invocation, not a wrapper
        if inner is not None:
            pairs.append((inner, pipefail))
    return pairs


def nested_shell_pipe_command(command: str) -> str | None:
    """Return the inner command when ``command`` nests a pipe in a sub-shell.
    """
    try:
        tokens = shlex.split(command)
    except ValueError:
        return None
    for inner, _ in _shell_c_inners(tokens):
        if not inner or "pipefail" in inner:
            continue
        if _SINGLE_PIPE_RE.search(inner):
            return inner
    return None


def warn_nested_shell_pipes(
    settings: dict[str, Any], profile_name: str, commands: list[str]
) -> None:
    """Flag profile commands whose pipes hide inside a nested shell wrapper.

    Policy knob ``[verify] nested_shell_pipe``: ``"warn"`` (default) prints a
    warning per offending command; ``"fail"`` additionally refuses to run the
    profile.
    """
    flagged = [
        (command, inner)
        for command in commands
        if (inner := nested_shell_pipe_command(command)) is not None
    ]
    if not flagged:
        return
    for command, inner in flagged:
        print(
            f"warning: verify profile {profile_name}: nested shell wrapper hides "
            f"a pipe from pipefail: {command}\n"
            f"  the inner shell runs `{inner}` without pipefail, so a failing "
            "inner pipe stage cannot fail this step; de-nest the command (write "
            "it flat, e.g. `cd web && npm run build 2>&1 | tail -5`) or start "
            "the inner command with `set -o pipefail;`",
            file=sys.stderr,
        )
    mode = str(settings.get("nested_shell_pipe", "warn") or "warn").strip().lower()
    if mode == "fail":
        die(
            f"verify profile {profile_name} nests pipes inside shell wrappers; "
            'refusing to run (nested_shell_pipe = "fail" in [verify])'
        )


# Output shorteners whose own exit code replaces the producer's when a worker
# wraps a check as `sh -c '<check> | tail'`.
PIPE_OUTPUT_SHORTENERS = frozenset({"tail", "head"})
WORKER_CHECK_PIPE_MODES = frozenset({"off", "warn", "fail"})

# --- Closed worker-check pipe grammar -----------------------
#
# The recognizer proves exactly ONE form — and nothing else. The known
# unsafe shape is:
#
# * outer argv EXACTLY `<sh|bash|zsh> -c SCRIPT` — a bare or path-qualified
#   shell name and the literal flag `-c`, no other option or operand
#   (`-o`/`+o` state, `-n` noexec, `--help`/`--version`
#   termination and option operands like `--rcfile` all differ in whether
#   the producer is even reached, so every option is declined);
# * SCRIPT exactly TWO flat literal stages `PRODUCER | TERMINAL` joined by a
#   single `|` — bare literal words separated by space/TAB only — where the
#   TERMINAL stage's lead word resolves by basename to `tail`/`head`
#   (a `|&` pipe, a third stage like `... | tail | setopt
#   pipefail`, redirections, background `&`, operators and expansions are
#   all declined; reserved control words, state-changing
#   stage leads and any other whitespace decline too).
#
# Everything else that touches a shell or a launcher declines as
# "unclassified": visibly unknown, never claimed safe, never refused — the
# check runs with its own argv and status. Launcher argv (``env``, ``nice``,
# ``timeout`` and friends) is never scanned past argv[0]: option operands
# like `env -S '<split string>'` are data, not a command position, so a
# shell-shaped token or a `|` anywhere after a launcher only earns an
# unclassified report. "safe" means only: no shell `-c`
# invocation at all, or an inner with no `|`, or the proven flat two-stage
# literal pipeline whose terminal stage is not a shortener.
_ENV_ASSIGN_RE = re.compile(r"[A-Za-z_]\w*=")
# Stage lead words that assign or mutate shell state make the whole command
# a state-changing form the grammar declines (`false | set -o pipefail`
# really toggles zsh's owning-shell pipefail; `setopt`/`unsetopt` do the
# same when a pipeline's last component keeps zsh's owning shell).
_STATE_CHANGING_WORDS = frozenset(
    {
        ".", "break", "builtin", "cd", "command", "continue", "declare",
        "disown", "eval", "exec", "exit", "export", "fg", "bg", "jobs",
        "kill", "let", "local", "logout", "noglob", "readonly", "return",
        "set", "setopt", "shift", "source", "time", "trap", "typeset",
        "umask", "unset", "unsetopt", "wait",
    }
)
# Reserved words of the supported shells — the bounded lexical class of
# bash `compgen -k` and zsh `$reswords`. A reserved word in stage-lead
# position is control structure, not a command lead: zsh `repeat 0
# PRODUCER | tail` runs the producer zero times and returns tail's success
# without ever reaching it, so the grammar declines every member and never
# interprets its semantics. Punctuation reswords (`{ } ! [[ ]]`)
# already decline via _FLAT_FORBIDDEN_RE; reswords that also mutate shell
# state (export/declare/typeset/readonly/local/time) live in
# _STATE_CHANGING_WORDS.
_RESERVED_WORDS = frozenset(
    {
        "case", "coproc", "do", "done", "elif", "else", "end", "esac",
        "fi", "float", "for", "foreach", "function", "if", "in",
        "integer", "nocorrect", "repeat", "select", "then", "until",
        "while",
    }
)
_WORKER_CHECK_LAUNCHERS = frozenset(
    {"env", "command", "exec", "nohup", "nice", "stdbuf", "timeout"}
)
# Everything outside two flat literal stages declines the command:
# separators and statements, `( )`/`{ }` groups, substitutions, negation,
# escapes, `||`, and every `&`/`<`/`>` (backgrounding,
# `|&`, `>&`/`>|` redirections) and glob/expansion character.
_FLAT_FORBIDDEN_RE = re.compile(r"[;\n(){}$`!\\&<>*?[\]~]|\|\|")


def _shell_code(inner: str) -> str:
    """``inner`` with quoted literals, escapes and comments blanked to spaces.

    Recognition runs on this masked form so only real syntax counts:
    `echo "set -o pipefail"` or `# a | tail` is data, not code.
    """
    out = list(inner)
    i, n, quote = 0, len(inner), ""
    while i < n:
        ch = inner[i]
        if quote:
            out[i] = " "
            if ch == quote:
                quote = ""
            elif ch == "\\" and quote == '"' and i + 1 < n:
                out[i + 1] = " "
                i += 1
        elif ch in "'\"":
            out[i] = " "
            quote = ch
        elif ch == "\\" and i + 1 < n:
            out[i] = out[i + 1] = " "
            i += 1
        elif ch == "#" and (i == 0 or inner[i - 1] in " \t\n;|&("):
            j = i
            while j < n and inner[j] != "\n":
                out[j] = " "
                j += 1
            i = j - 1
        i += 1
    return "".join(out)


def _pipefail_inner_verdict(inner: str) -> str:
    """Closed verdict for one ``-c`` inner: unsafe / unclassified / safe.

    ``"unsafe"``: exactly two flat literal stages whose terminal stage is a
    literal ``tail``/``head`` — warn or refuse. ``"safe"``: no pipe anywhere
    in the command, or the proven two-stage literal pipeline whose terminal
    stage is not a shortener. ``"unclassified"``: a pipe exists but the
    command uses syntax outside the closed grammar — reported as unknown,
    never claimed safe, never refused.
    """
    if "|" not in inner:
        return "safe"
    code = _shell_code(inner)
    if code != inner:
        # Masking removed quoting, escapes or comments: the text the grammar
        # would see is not the text the shell runs — decline.
        return "unclassified"
    if _FLAT_FORBIDDEN_RE.search(code):
        return "unclassified"
    stages = code.split("|")
    if len(stages) != 2:
        # Extra stages — `x | tail | setopt pipefail` — are declined rather
        # than interpreted.
        return "unclassified"
    leads: list[str] = []
    for stage in stages:
        if any(ch.isspace() and ch not in " \t" for ch in stage):
            # Space and TAB are the grammar's only separators. A shell
            # keeps CR/VT/FF/NBSP inside the word (`tail\r` is a missing
            # command, reached and failed) while Python's wider whitespace
            # split would invent a terminal shortener — decline first
            # With only space/TAB left, split() below is exact.
            return "unclassified"
        words = stage.split()
        if not words:
            return "unclassified"
        lead = words[0]
        name = lead.rsplit("/", 1)[-1]
        if (
            _ENV_ASSIGN_RE.match(lead)
            or name in _STATE_CHANGING_WORDS
            or name in _RESERVED_WORDS
            or name in _WORKER_CHECK_LAUNCHERS
        ):
            return "unclassified"
        leads.append(name)
    if leads[1] in PIPE_OUTPUT_SHORTENERS:
        return "unsafe"
    return "safe"


def worker_check_pipe_verdict(command: list[str]) -> tuple[str, str | None]:
    """Bounded classification of a worker-check argv shell wrapper.

    `worker-check RUN unit -- sh -c 'pytest -q | tail -20'` starts a shell
    WITHOUT pipefail: the pipeline returns tail's exit status and a failing
    check records as success. Returns ``(verdict, inner)``
    where verdict is ``"unsafe"`` for exactly the bare ``<sh|bash|zsh> -c``
    two-stage literal ``PRODUCER | tail``/``head`` form, ``"unclassified"``
    for a shell or launcher argv the closed grammar cannot prove (reported
    as unknown, never claimed safe, never refused — the check runs with its
    own argv and status) and ``"safe"`` when no shell ``-c`` invocation or
    pipe is involved at all. Only argv[0] is inspected: a shell-shaped
    string passed to ``printf`` or any other program is data, not an
    invocation, and launcher operands are never scanned past.
    """
    if not command:
        return "safe", None
    name = command[0].rsplit("/", 1)[-1]
    if name in NESTED_PIPE_WRAPPER_SHELLS:
        if len(command) == 3 and command[1] == "-c":
            inner = command[2]
            # Shells can still consume this operand as option text. It has
            # not been established as a script, so do not prove its pipeline.
            if inner.startswith(("-", "+")) and "|" in inner:
                return "unclassified", inner
            return _pipefail_inner_verdict(inner), inner
        # Any option or operand beyond the exact `-c SCRIPT` form is
        # unprovable: a `-c` cluster with a pipe-bearing operand is reported
        # visibly unclassified, anything else stays untouched.
        for index, arg in enumerate(command[1:], start=1):
            if _DASH_C_CLUSTER_RE.fullmatch(arg) and index + 1 < len(command):
                inner = command[index + 1]
                if "|" in inner:
                    return "unclassified", inner
        return "safe", None
    # Launcher options like `env -S '<split string>'` make operand
    # positions unprovable — never scan past them into data.
    if name in _WORKER_CHECK_LAUNCHERS and any(
        "|" in token or token.rsplit("/", 1)[-1] in NESTED_PIPE_WRAPPER_SHELLS
        for token in command[1:]
    ):
        return "unclassified", shlex.join(command)
    return "safe", None


def worker_check_pipe_mode(policy: dict[str, Any]) -> str:
    """Opt-in worker-check command diagnostics from ``[verify] worker_check_pipe``.

    ``"off"`` (default) preserves arbitrary worker-check argv exactly;
    ``"warn"`` prints a precise warning for the known unsafe test-to-tail
    wrapper; ``"fail"`` refuses it before the check runs. An unrecognized
    value degrades to ``"warn"``: a typo must not silently disable a
    diagnostic the project asked for.
    """
    mode = str(
        verify_settings(policy).get("worker_check_pipe", "off") or "off"
    ).strip().lower()
    return mode if mode in WORKER_CHECK_PIPE_MODES else "warn"


def run_verify_commands(
    commands: list[str], *, cwd: Path, dry_run: bool, env: dict[str, str] | None = None,
    direct_argv: list[str] | None = None,
    command_runner: list[str] | None = None,
) -> list[dict[str, Any]]:
    if direct_argv is not None and len(commands) != 1:
        raise ValueError("direct Verify argv requires exactly one command")
    results: list[dict[str, Any]] = []
    shell_exe = None if direct_argv is not None or command_runner is not None else pipefail_shell()
    child_env = {**os.environ, **env} if env else None
    for command in commands:
        if dry_run:
            results.append({"command": command, "exit_code": 0, "dry_run": True})
            continue
        require_legacy_execution(cwd)
        argv = [*command_runner, command] if command_runner is not None else direct_argv
        if argv is not None:
            try:
                completed = subprocess.run(
                    argv, cwd=cwd, env=child_env, stdin=subprocess.DEVNULL,
                    text=True, capture_output=True, check=False,
                )
            except OSError as exc:
                results.append({"command": command, "exit_code": 127, "stderr_tail": str(exc)})
                continue
        elif shell_exe:
            # Pipefail contract: a failing stage of any pipe written in the
            # profile command itself fails the step. Pipes nested
            # inside a `bash -c`/`sh -c`/`zsh -c` wrapper run in an inner shell
            # WITHOUT pipefail and are NOT covered — warn_nested_shell_pipes
            # flags that shape before execution.
            completed = subprocess.run(
                [shell_exe, "-o", "pipefail", "-c", command],
                cwd=cwd,
                env=child_env,
                text=True,
                capture_output=True,
                check=False,
            )
        else:
            completed = subprocess.run(
                command,
                cwd=cwd,
                env=child_env,
                # Semgrep subprocess-shell-true is accepted: verify commands are shell strings
                # by contract, written by the repository owner in its own ai-task profile; this is the fallback when
                # no pipefail shell is found.
                # nosemgrep: subprocess-shell-true
                shell=True,
                text=True,
                capture_output=True,
                check=False,
            )
        results.append(
            {
                "command": command,
                "exit_code": completed.returncode,
                "pipefail": bool(shell_exe),
                "stdout_tail": (completed.stdout or "")[-2000:],
                "stderr_tail": (completed.stderr or "")[-2000:],
            }
        )
    return results


def write_verify_report(path: Path, payload: dict[str, Any]) -> str:
    lines = [
        _VERIFY_REPORT_HEADER,
        "",
        f"Profile: {payload.get('profile')}",
        f"Resolution: {payload.get('resolution', 'unknown')}",
        f"Status: {payload.get('status')}",
        f"Cwd: {payload.get('cwd')}",
        f"Generated: {payload.get('generated_at')}",
        "",
    ]
    if payload.get("warning"):
        lines.extend([payload["warning"], ""])
    if payload.get("recipe_evidence"):
        lines.insert(2, _recipe_evidence_line(payload["recipe_evidence"]))
    if payload.get("inputs"):
        lines.extend(["Required inputs (" + payload["inputs_origin"] + ")", ""])
        lines.append("Test paths: " + json.dumps(payload["inputs"]["test_paths"]))
        lines.append("Preparation mode: " + payload["inputs"]["preparation_mode"])
        lines.append("")
    if payload.get("reuse_requested") and not any(item.get("reused_from") for item in payload["results"]):
        lines.extend(["Executed fresh. The requested run supplied no eligible matching proof.", ""])
    for item in payload.get("results", []):
        lines.append(f"## `{item.get('command')}`")
        lines.append(f"exit_code: {item.get('exit_code')}")
        if item.get("phase"):
            lines.append(f"Phase: {item['phase']}")
        if item.get("worker_check_id"):
            lines.append(f"Reused passing worker-check: {item['worker_check_id']}")
        if item.get("reused_from"):
            lines.append(f"Reused passing result from run: {item['reused_from']}")
        if item.get("stdout_tail"):
            lines.append("```text")
            lines.append(str(item.get("stdout_tail")).rstrip())
            lines.append("```")
        if item.get("stderr_tail"):
            lines.append("stderr:")
            lines.append("```text")
            lines.append(str(item.get("stderr_tail")).rstrip())
            lines.append("```")
        lines.append("")
    report = "\n".join(lines).rstrip() + "\n"
    if payload.get("proof"):
        report += PROOF_HEADER + json.dumps(payload["proof"], indent=2, sort_keys=True) + "\n```\n"
    data = report.encode()
    with open_legacy_output(path, binary=True) as stream:
        stream.write(data)
    return hashlib.sha256(data).hexdigest()
