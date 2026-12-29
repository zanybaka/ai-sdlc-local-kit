"""Input proofs for one explicitly reusable command in a verify profile."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import selectors
import shutil
import signal
import stat
import subprocess
import time
from pathlib import Path
from typing import Any

from ai_task.state import StateLockTimeoutError, _read_state_unlocked, _state_lock
from ai_task.verify import (
    pipefail_shell,
    run_verify_commands,
    verify_profiles,
    verify_report_proof,
)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _file_hash(path: Path) -> str:
    if not path.is_file():
        raise ValueError("unavailable file")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _tree_hash(path: Path) -> str:
    mode = path.lstat().st_mode
    if stat.S_ISREG(mode):
        content = _file_hash(path)
    elif stat.S_ISDIR(mode) and path.name not in {".git", ".ai-task"}:
        content = [(child.name, _tree_hash(child)) for child in sorted(path.iterdir())]
    else:
        raise ValueError("unsupported file type")
    return _digest([mode, content])


def _strings(config: dict, key: str, *, allow_empty: bool = False) -> list[str]:
    values = config.get(key)
    if not isinstance(values, list) or not (allow_empty or values):
        raise ValueError("missing input declaration")
    if any(not isinstance(value, str) or not value for value in values):
        raise ValueError("invalid input declaration")
    return values


def _binary_hash(name: str) -> str:
    path = Path(name).resolve(strict=True)
    return _digest([name, str(path), path.stat().st_mode, _file_hash(path)])


_RUNNER_DIGEST = r"sha256:[0-9a-f]{64}"
_RUNNER_PROBE_TIMEOUT_SECONDS = 5
_RUNNER_PROBE_OUTPUT_BYTES = 72  # The digest and one optional LF.


def _probe_group_exited(pgid: int, timeout: float) -> bool:
    # Darwin may deny signaling a group of zombies. Require positive evidence
    # that all members have exited while the unreaped leader still owns the ID.
    if platform.system() != "Darwin":
        return False
    try:
        listing = subprocess.run(
            ["/bin/ps", "-A", "-o", "pid=,pgid=,state="],
            env={"LC_ALL": "C"}, stdin=subprocess.DEVNULL,
            capture_output=True, check=True, timeout=timeout,
        )
        states = {
            int(pid): state for pid, group, state in (line.split() for line in listing.stdout.splitlines())
            if int(group) == pgid
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return pgid in states and all(state.startswith(b"Z") for state in states.values())


def _stop_probe(process: subprocess.Popen) -> None:
    deadline = time.monotonic() + 1
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if not _probe_group_exited(process.pid, max(0, deadline - time.monotonic())):
            process.kill()
            raise
    finally:
        process.wait(timeout=max(0, deadline - time.monotonic()))


def _probe_runner(cwd: Path, config: dict, env: dict[str, str]) -> tuple[str, dict] | None:
    """Observe a trusted project's digest without inheriting terminal streams."""
    if "runner_digest_env" in config or os.name != "posix" or not hasattr(os, "waitid"):
        return None
    argv = _strings(config, "runner_digest_argv")
    path_entries = os.get_exec_path(env)
    if os.path.basename(argv[0]) != argv[0] or any(not os.path.isabs(p) for p in path_entries):
        return None
    executable = shutil.which(argv[0], path=os.pathsep.join(path_entries))
    if executable is None:
        return None
    identity = _binary_hash(executable)
    deadline = time.monotonic() + _RUNNER_PROBE_TIMEOUT_SECONDS
    process = None
    handlers = {}
    pending_signal = None

    def interrupted(signum: int, _frame: Any) -> None:
        # Popen can have started the child before returning the handle.
        # Defer cancellation through launch and cleanup, even if signaled twice.
        nonlocal pending_signal
        pending_signal = signum

    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            if signal.getsignal(sig) is None:
                return None
            handlers[sig] = signal.signal(sig, interrupted)
        if pending_signal is not None:
            return None
        process = subprocess.Popen(
            argv, executable=executable, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        if process.stdout is None:
            return None
        with process.stdout as output, selectors.DefaultSelector() as selector:
            selector.register(output, selectors.EVENT_READ)
            captured = bytearray()
            while pending_signal is None and (remaining := deadline - time.monotonic()) > 0:
                if not selector.select(min(0.05, remaining)):
                    continue
                chunk = os.read(output.fileno(), _RUNNER_PROBE_OUTPUT_BYTES + 1 - len(captured))
                if not chunk:
                    break
                captured.extend(chunk)
                if len(captured) > _RUNNER_PROBE_OUTPUT_BYTES:
                    return None
            else:
                return None
        digest = bytes(captured).removesuffix(b"\n").decode("ascii")
        if not re.fullmatch(_RUNNER_DIGEST, digest):
            return None
        # Keep the leader unreaped until cleanup so its process-group ID cannot be reused.
        while pending_signal is None and (remaining := deadline - time.monotonic()) > 0:
            exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if exited is not None:
                if exited.si_code != os.CLD_EXITED or exited.si_status or _binary_hash(executable) != identity:
                    return None
                return digest, {"argv_sha256": _digest(argv), "executable_sha256": identity}
            time.sleep(min(0.01, remaining))
        return None
    finally:
        try:
            if process is not None:
                _stop_probe(process)
        finally:
            for sig, handler in handlers.items():
                signal.signal(sig, handler)
            if pending_signal is not None:
                raise SystemExit(128 + pending_signal)


def _snapshot(
    cwd: Path, profile: str, commands: list[str], config: dict, env: dict[str, str] | None = None,
    inputs: dict[str, Any] | None = None,
) -> tuple[str, dict] | None:
    """Observe the live checkout, including untracked and ignored directory members."""
    try:
        shell = pipefail_shell()
        if (
            not shell
            or Path(shell).name != "bash"
            or os.getenv("BASH_ENV")
            or os.getenv("ENV")
            or any(key.startswith("BASH_FUNC_") for key in os.environ)
        ):
            return None
        git = subprocess.run(
            ["git", "rev-parse", "--show-toplevel", "HEAD"],
            cwd=cwd,
            capture_output=True,
            check=True,
            text=True,
            timeout=5,
        )
        top, revision = git.stdout.splitlines()
        if Path(top).resolve() != cwd or not re.fullmatch(
            r"[0-9a-f]{40}|[0-9a-f]{64}", revision
        ):
            return None
        paths = {}
        for group in ("sources", "tests", "dependencies"):
            paths[group] = {}
            declared = _strings(config, group)
            if group == "tests" and inputs:
                declared = list(dict.fromkeys([*declared, *inputs["test_paths"]]))
            for name in declared:
                path = cwd / name
                if (
                    Path(name).is_absolute()
                    or not Path(name).parts
                    or {".git", ".ai-task", ".."}.intersection(Path(name).parts)
                    or path.resolve(strict=True) != path
                ):
                    return None
                paths[group][name] = _tree_hash(path)
        effective_env = {**os.environ, **env} if env else dict(os.environ)
        if "runner_digest_argv" in config:
            probe = _probe_runner(cwd, config, effective_env)
            if probe is None:
                return None
            runner, producer = probe
            runner_source = {"runner_digest_probe": producer}
        else:
            runner_var = config.get("runner_digest_env")
            runner = os.environ.get(runner_var, "") if isinstance(runner_var, str) else ""
            if not re.fullmatch(_RUNNER_DIGEST, runner):
                return None
            runner_source = {"runner_digest_env": runner_var}
        # Relative PATH entries would resolve relative to the command's cwd, not the CLI's.
        if any(not os.path.isabs(entry) for entry in os.get_exec_path()):
            return None
        binaries = {}
        for name in _strings(config, "tools"):
            tool = shutil.which(name)
            if not tool or os.path.basename(name) != name:
                return None
            binaries[name] = _binary_hash(tool)
        names = _strings(config, "environment", allow_empty=True)
        environment = {name: effective_env[name] for name in [*names, "PATH"]}
        manifest = {
            "schema": 1,
            "profile": profile,
            "commands": commands,
            "preparation_commands": config.get("preparation_commands", []),
            "check": config["command"],
            "paths": paths,
            "tools": binaries,
            "shell": _binary_hash(shell),
            "platform": [platform.system(), platform.release(), platform.machine()],
            "runner": runner,
            **runner_source,
            "environment": sorted(environment),
            "environment_sha256": _digest(environment),
        }
        if inputs:
            manifest["required_verify_inputs"] = inputs
        if argv := _direct_worker_argv(config, commands):
            manifest["direct_argv"] = argv
        return revision, manifest
    except (KeyError, OSError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def _direct_worker_argv(config: object, commands: list[str]) -> list[str] | None:
    """Only opt into direct exec for an unambiguous, external argv recipe."""
    if not (
        isinstance(config, dict)
        and config.get("worker_check") is True
        and config.get("complete") is True
        and config.get("external_state") is False
        and config.get("mandatory_fresh") is False
    ):
        return None
    command = config.get("command")
    if not isinstance(command, str) or commands.count(command) != 1 or not re.fullmatch(
        r"[\w.+-]+(?: [\w./+:@=-]+)*", command, flags=re.ASCII
    ):
        return None
    argv = command.split(" ")
    tools = config.get("tools")
    return argv if isinstance(tools, list) and argv[0] in tools else None


def _worker_fingerprint(
    snapshot: tuple[str, dict], cwd: Path, env: dict[str, str] | None,
) -> str:
    # Direct execution gives worker-check and Verify the same environment.
    # Keep only a digest, including variables beyond the profile's human-visible
    # diagnostic allowlist; credentials and caller paths never enter the receipt.
    return _digest([snapshot[1], str(cwd), dict(os.environ) | (env or {})])


def worker_verify_fingerprints(
    cwd: Path, policy: dict, argv: list[str], run: dict,
) -> dict[str, tuple[str, str]]:
    """Observe opted-in inputs under the same checkout/environment as the command."""
    fingerprints = {}
    cwd = cwd.resolve()
    for profile, definition in verify_profiles(policy).items():
        if not isinstance(definition, dict):
            continue
        config = definition.get("reuse")
        commands = definition.get("commands")
        if not isinstance(commands, list) or any(not isinstance(command, str) for command in commands):
            continue
        commands = [command.strip() for command in commands if command.strip()]
        if _direct_worker_argv(config, commands) != argv:
            continue
        paths = run.get("verify_inputs") if definition.get("required_inputs") else None
        if definition.get("required_inputs") and not (
            isinstance(paths, dict) and isinstance(paths.get("test_paths"), list)
        ):
            continue
        config = {**config, "preparation_commands": definition.get("prepare_commands", [])}
        snapshot = _snapshot(cwd, profile, commands, config, inputs=paths)
        if snapshot:
            fingerprints[profile] = (snapshot[0], _worker_fingerprint(snapshot, cwd, None))
    return fingerprints


def _matching_worker_check(
    root: Path, run_id: str, profile: str, argv: list[str], fingerprint: str, checkout: str,
) -> tuple[str, str] | None:
    # The run snapshot at Verify startup predates preparation and preceding gates.
    # Read the latest claims under the same lock that publishes worker receipts.
    try:
        with _state_lock(root, timeout_seconds=0):
            run = _read_state_unlocked(root)["runs"].get(run_id) or {}
    except StateLockTimeoutError:
        return None
    events = run.get("delivery_events")
    if not isinstance(events, dict):
        return None
    digest = hashlib.sha256(b"\0".join(arg.encode() for arg in argv)).hexdigest()
    checks = [
        event for event in events.values() if isinstance(event, dict)
        and event.get("kind") == "worker-check" and event.get("command_hash") == digest
        and isinstance(event.get("started_at"), str)
    ]
    if not checks:
        return None
    last_start = max(event["started_at"] for event in checks)
    newest = [event for event in checks if event["started_at"] == last_start]
    if len(newest) != 1 or any(not event.get("finished_at") for event in checks):
        return None
    latest = newest[0]
    # An unfinished/newer check or failure masks the earlier pass. Old receipts
    # lack measured fingerprints and therefore cannot be promoted.
    if not (
        latest.get("finished_at")
        and type(latest.get("exit_code")) is int and latest["exit_code"] == 0
        and latest.get("outcome") == "success"
        and latest.get("candidate_drifted") is False
        and latest.get("execution_cwd") == checkout
        and isinstance(latest.get("event_id"), str)
    ):
        return None
    fingerprints = latest.get("verify_input_fingerprints")
    revision = latest.get("candidate_sha")
    if (isinstance(fingerprints, dict) and fingerprints.get(profile) == fingerprint
            and isinstance(revision, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision)):
        return latest["event_id"], revision
    return None


def _read_proof(root: Path, runs: dict, run_id: str) -> dict | None:
    record = runs.get(run_id)
    if (
        not isinstance(record, dict)
        or record.get("verify_status") != "passed"
        or record.get("status") == "superseded" or record.get("retired_at")
        or record.get("id") != run_id
        or not record.get("verify_proof_sha256")
    ):
        return None
    try:
        path = root / record["run_dir"] / "verify-report.md"
        if str(path.relative_to(root)) != record.get(
            "verify_report"
        ) or not stat.S_ISREG(path.lstat().st_mode):
            return None
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != record.get("verify_proof_sha256"):
            return None
        proof = verify_report_proof(raw)
        if not proof or proof.get("run") != run_id:
            return None
        return proof
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _origin(
    root: Path, runs: dict, source: str, target: str, manifest: dict
) -> dict | None:
    if (
        not runs[target].get("task_id")
        or runs.get(source, {}).get("task_id") != runs[target]["task_id"]
    ):
        return None
    proof = _read_proof(root, runs, source)
    if not proof or source == target or proof.get("manifest") != manifest:
        return None
    original = proof.get("origin_run")
    if not isinstance(original, str) or original == target:
        return None
    if original != source:
        expected = proof.get("origin_report_sha256")
        proof = _read_proof(root, runs, original)
        if not proof or proof.get("manifest") != manifest:
            return None
        if runs[original].get("verify_proof_sha256") != expected:
            return None
    if proof.get("origin_run") != original or proof.get("execution") != "fresh":
        return None
    revision = proof.get("revision")
    if not isinstance(revision, str) or not re.fullmatch(
        r"[0-9a-f]{40}|[0-9a-f]{64}", revision
    ):
        return None
    return proof


def _origin_is_current(
    root: Path, source: str, target: str, manifest: dict, origin: dict, report_hash: str,
) -> bool:
    try:
        with _state_lock(root, timeout_seconds=0):
            runs = _read_state_unlocked(root)["runs"]
            return (
                target in runs
                and runs.get(origin["run"], {}).get("verify_proof_sha256") == report_hash
                and _origin(root, runs, source, target, manifest) == origin
            )
    except StateLockTimeoutError:
        return False


def invalidate_failed_profile(runs: dict, task_id: str, profile: str) -> bool:
    """A later retry cannot resurrect an older pass by naming that run explicitly."""
    invalidated = False
    for run in runs.values():
        if (
            run.get("task_id") == task_id
            and run.get("verify_profile") == profile
            and run.get("verify_proof_sha256")
        ):
            run["verify_proof_sha256"] = ""
            invalidated = True
    return invalidated


def verify_with_proof(
    root: Path,
    cwd: Path,
    runs: dict,
    run_id: str,
    profile: str,
    commands: list[str],
    config: Any,
    source: str | None,
    *,
    env: dict[str, str] | None = None,
    inputs: dict[str, Any] | None = None,
    allow_worker_reuse: bool = True,
) -> tuple[list[dict], dict | None]:
    runner_options = {"env": env} if env else {}
    if not (
        isinstance(config, dict)
        and config.get("complete") is True
        and config.get("external_state") is False
        and config.get("mandatory_fresh") is False
        and commands.count(config.get("command")) == 1
    ):
        return run_verify_commands(commands, cwd=cwd, dry_run=False, **runner_options), None
    results = []
    proof = None
    argv = _direct_worker_argv(config, commands)
    live_runner = "runner_digest_argv" in config
    for command in commands:
        if command != config["command"]:
            results.extend(run_verify_commands([command], cwd=cwd, dry_run=False, **runner_options))
            continue
        before = _snapshot(cwd, profile, commands, config, env, inputs)
        earlier_passed = all(result.get("exit_code") == 0 for result in results)
        origin = (
            _origin(root, runs, source, run_id, before[1])
            if before and source and earlier_passed
            else None
        )
        if origin:
            report_hash = runs[origin["run"]]["verify_proof_sha256"]
            if live_runner and before != _snapshot(cwd, profile, commands, config, env, inputs):
                origin = None
                before = None
            elif not _origin_is_current(root, source, run_id, before[1], origin, report_hash):
                origin = None
        worker_check = None
        if (before and argv and earlier_passed and not origin and allow_worker_reuse
                and cwd.is_relative_to(root)):
            checkout = str(cwd.relative_to(root)) or "."
            fingerprint = _worker_fingerprint(before, cwd, env)
            match = _matching_worker_check(root, run_id, profile, argv, fingerprint, checkout)
            # Verify consults the live receipt after reobserving the inputs.
            if match:
                if before != _snapshot(cwd, profile, commands, config, env, inputs):
                    if live_runner:
                        before = None
                elif match == _matching_worker_check(root, run_id, profile, argv, fingerprint, checkout):
                    worker_check = match
        if worker_check:
            results.append({"command": command, "exit_code": 0, "worker_check_id": worker_check[0]})
        elif origin:
            results.append(
                {"command": command, "exit_code": 0, "reused_from": origin["run"]}
            )
        else:
            direct = {"direct_argv": argv} if argv else {}
            results.extend(run_verify_commands([command], cwd=cwd, dry_run=False, **runner_options, **direct))
        if before and (origin or worker_check or before == _snapshot(cwd, profile, commands, config, env, inputs)):
            revision, manifest = before
            proof = {
                "execution": "worker-check" if worker_check else "reused" if origin else "fresh",
                "run": run_id,
                "revision": revision,
                "origin_run": origin["run"] if origin else run_id,
                "origin_revision": origin["revision"] if origin else revision,
                "manifest": manifest,
            }
            if worker_check:
                proof["worker_check_id"], proof["origin_revision"] = worker_check
            if origin:
                proof["origin_report_sha256"] = runs[origin["run"]][
                    "verify_proof_sha256"
                ]
    if [r.get("command") for r in results] != commands or any(
        r.get("exit_code") != 0 or r.get("dry_run") for r in results
    ):
        proof = None
    return results, proof
