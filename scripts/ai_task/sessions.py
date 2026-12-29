"""Run-bound native session retention and explicit continuation, never latest-session guessing."""
from __future__ import annotations

import copy
import json
import os
import re
import signal
import sqlite3
import subprocess
from contextlib import ExitStack, nullcontext
from pathlib import Path

from ai_task._shared import die, now, pid_alive
from ai_task.runs import resolve_run_cwd
from ai_task.state import (
    _state_lock,
    _state_public_view,
    _write_json_atomic,
    load_state,
    state_path,
)
from ai_task.zcode import cleanup_zcode_home


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def owned_run_directory(root: Path, run: dict) -> Path:
    ident = str(run.get("id", ""))
    path = root / str(run.get("run_dir", ""))
    if not ident or Path(ident).name != ident or path != root / ".ai-task/runs" / ident or path.resolve() != path:
        raise ValueError("unowned native session directory")
    return path


def _zcode_ids(root: Path, run: dict) -> list[str]:
    home = owned_run_directory(root, run) / "zcode-home"
    marker = home / ".ai-task-owned"
    db = home / ".zcode/cli/db/db.sqlite"
    if (home.is_symlink() or marker.is_symlink() or not marker.is_file()
            or marker.read_text() != "zcode-run-home-v1" or db.resolve() != db or not db.is_file()):
        return []
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=1) as conn:
        return [row[0] for row in conn.execute(
            "SELECT id FROM session WHERE directory=? AND parent_id IS NULL AND time_deleted IS NULL LIMIT 2",
            (str(resolve_run_cwd(root, run)),))]


def capture_provider_session(root: Path, run: dict, backend: dict, *, preserve_bound: bool = False) -> None:
    """Capture only native identity, not prompts, credentials, titles or latest-session guesses."""
    provider = Path(str(backend.get("command", ""))).name
    if provider not in {"zcode", "devin"}:
        return
    try:
        directory = owned_run_directory(root, run)
        if provider == "zcode":
            candidates = _zcode_ids(root, run)
        else:
            export = root / str(run.get("native_session_export") or str((directory / "devin-session.json").relative_to(root)))
            _require(export.parent == directory, "unowned native export")
            _require(export.resolve() == export and export.is_file(), "missing bounded native export")
            with export.open("rb") as stream:
                raw = stream.read(16 * 1024 * 1024 + 1)
            _require(len(raw) <= 16 * 1024 * 1024, "oversized native export")
            payload = json.loads(raw)
            candidate = payload.get("session_id")
            candidates = [candidate] if isinstance(candidate, str) else []
        _require(len(candidates) == 1 and isinstance(candidates[0], str)
                 and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", candidates[0])),
                 "missing or ambiguous native session identity")
        prior_id = run.get("provider_session", {}).get("id")
        if preserve_bound and prior_id and candidates[0] != prior_id:
            run["provider_session_mismatch"] = True
            run["status"] = "needs_recovery"
            run["status_note"] = "native continuation returned another session identity; inspect before recovery"
            _require(False, "native session identity changed")
        run["provider_session"] = {"provider": provider, "id": candidates[0],
                                   "cwd": str(resolve_run_cwd(root, run)), "captured_at": now()}
        if provider == "devin":
            run["provider_session"]["export"] = str(export.relative_to(root))
        run.pop("provider_session_capture_error", None)
    except (OSError, ValueError, sqlite3.Error, TypeError, AttributeError):
        if preserve_bound and provider == "devin" and run.get("provider_session", {}).get("id"):
            run["provider_session_capture_error"] = "current attempt export unavailable; retained prior binding only"
            return
        run["provider_session"] = {"provider": provider, "available": False,
                                   "reason": "native session identity unavailable; no latest-session fallback"}


def resume_command(run: dict, backend: dict, prompt: str, *, export: Path | None = None) -> list[str]:
    command = list(run.get("initial_command") or run.get("command") or [])
    flag = "--prompt" if Path(str(backend.get("command", ""))).name == "zcode" else "-p"
    if (not command or Path(str(command[0])).name != Path(str(backend.get("command", ""))).name
            or command.count(flag) != 1 or command.index(flag) != len(command) - 2
            or any(arg.split("=")[0] in {"--continue", "-c", "--resume", "-r", "--cloud"} for arg in command[:-2])):
        raise ValueError("unsupported saved native command recipe")
    if export is not None:
        _require(command.count("--export") == 1, "unsupported saved native export recipe")
        index = command.index("--export") + 1
        _require(index < len(command) - 2, "missing saved native export path")
        command[index] = str(export)
    position = command.index(flag)
    command[position + 1] = prompt
    command[position:position] = ["--resume", run["provider_session"]["id"]]
    return command


def native_resume(root: Path, run_id: str, policy: dict, prompt: str, *, dry_run: bool = False, timeout: int = 3600,
                  confirm_risk: bool = False, risk_ack: str | None = None) -> dict:
    from ai_task.backlog import (
        archived_done_ids,
        dor_gaps_for_root,
        enforce_dor_gaps,
        parse_backlog,
        risk_gates,
    )
    from ai_task.decisions import enforce_risk_confirm
    from ai_task.lifecycle import acquire_task_lease, backend_env
    from ai_task.runs import cooldown_active
    from ai_task.scheduling import (
        done_dependency_ids,
        wave_active,
        wave_capacity,
        worker_ownership_hold,
    )
    from ai_task.usage import zcode_native_db_baseline
    from ai_task.worktree_lock import wave_start_lock

    with ExitStack() as rollback, (nullcontext() if dry_run else wave_start_lock(root, policy)), _state_lock(root):
        state = load_state(root)
        run = state.get("runs", {}).get(run_id)
        if not isinstance(run, dict) or run.get("status") not in {"quota_blocked", "backend_unusable", "failed"} or pid_alive(run.get("pid")):
            die("native continuation requires an inactive blocked/failed run")
        if hold := worker_ownership_hold(state, run["task_id"]):
            die(hold)
        # The terminal record above is outside wave_active. Reserve one
        # additional start, even though it will reuse the existing checkout.
        if not dry_run and not wave_capacity(root, policy, 1, active=wave_active(state))["allowed"]:
            die("wave storage blocked: check free space, active runs and the project reserve before resuming")
        if run.get("provider_session_mismatch"):
            die("native continuation session identity mismatch requires inspection")
        backend = policy.get("backends", {}).get(run.get("backend"), {})
        provider = Path(str(backend.get("command", ""))).name
        if provider not in {"zcode", "devin"} or not backend.get("enabled"):
            die("native continuation supports enabled ZCode/Devin only")
        if run.get("backend") in policy.get("routing", {}).get("disabled_backends", []):
            die("native continuation refuses a routing-disabled backend")
        tasks = parse_backlog(root)
        task = next((t for t in tasks if t.id == run.get("task_id")), None)
        lease = state.get("leases", {}).get(run.get("task_id"), {})
        if task is None or not task.is_open or (lease and lease.get("run_id") != run_id):
            die("native continuation requires an open task with no conflicting lease")
        enforce_dor_gaps(dor_gaps_for_root(root, open_only=False, task_id=task.id))
        gates = risk_gates(task, policy)
        if task.agent == "human":
            die("native continuation refuses Agent: human")
        recorded_approval = bool(run.get("risk_confirmed") and gates == run.get("review_gates"))
        enforce_risk_confirm(task, policy, confirm_risk or recorded_approval,
                             risk_ack=risk_ack, root=None if dry_run else root, state=state)
        if (any(dep not in done_dependency_ids(tasks, archived_done_ids(root)) for dep in task.depends_on)
                or any(other.get("task_id") == task.id and other.get("id") != run_id
                       and other.get("status") in {"running", "paused", "waiting_quota", "needs_review", "needs_recovery", "fixing"}
                       for other in state.get("runs", {}).values())):
            die("native continuation refuses unfinished dependencies or another active/review/recovery attempt")
        cooldown = state.get("backend_cooldowns", {}).get(run.get("backend"))
        if state.get("pinned_backend") not in {None, run.get("backend")} or (cooldown and cooldown_active(cooldown)):
            die("native continuation refuses conflicting pin or active provider cooldown")
        if not prompt.strip() or not 1 <= timeout <= 86400:
            die("native continuation needs a prompt and timeout between1and86400seconds")
        # snapshot the original terminal record before ANY
        # admission/claim mutation so an unstarted continuation can restore
        # the exact pre-call state — nothing this failed invocation touched
        # survives, including a recovered binding or refreshed session
        # evidence (the ownership ledger keeps those recoverable).
        prior_run = copy.deepcopy(run)
        try:
            directory = owned_run_directory(root, run)
            cwd = resolve_run_cwd(root, run)
            _require("worktree_path" not in run.get("cleared_ownership_fields", {})
                     and not (directory / "worktree-removal.json").exists(), "original checkout was released or entered removal recovery")
            if not cwd.is_dir() or (run.get("worktree_path") and (
                root / str(run["worktree_path"]) != root / ".ai-task/worktrees" / run_id or cwd != root / str(run["worktree_path"]))):
                _require(False, "original worktree unavailable")
            if str(run.get("credentials_cleanup", "")).startswith("refused"):
                _require(False, "credential cleanup barrier requires inspection")
            prior = run.get("provider_session", {}).copy()
            _require(not prior.get("cwd") or prior["cwd"] == str(cwd), "original native session workspace changed")
            bound_export = prior.get("export")
            if provider == "devin" and bound_export:
                run["native_session_export"] = bound_export
            capture_provider_session(root, run, backend)
            session = run.get("provider_session", {})
            if not session.get("id") or session.get("cwd") != str(cwd) or (prior.get("id") and prior["id"] != session["id"]):
                _require(False, "original native session unavailable or changed")
            recovered = None
            if provider == "zcode":
                from ai_task.zcode import zcode_setup_problem
                problem = zcode_setup_problem(backend)
                if problem:
                    _require(False, problem)
                binding = (run.get("zcode_binding") or {}).get("selection")
                if not (isinstance(binding, dict) and binding):
                    from ai_task.zcode import zcode_retained_binding

                    binding = recovered = zcode_retained_binding(directory)
                if not (isinstance(binding, dict) and binding):
                    _require(
                        False,
                        "native continuation cannot recover the original "
                        "launch selection from run-owned evidence (the run "
                        "predates full-binding provenance); start a fresh "
                        "run rather than rebind a drifted seed default",
                    )
                from ai_task.zcode import zcode_binding_drift_problem

                drift = zcode_binding_drift_problem(backend, binding)
                if drift:
                    _require(False, drift)
                backend = {**backend, "zcode_binding_selection": binding}
            if "--cloud" in (run.get("command") or []):
                _require(False, "native continuation supports local sessions only")
            number = len(run.get("native_continuations", [])) + 1
            native_export = directory / f"native-resume-{number}-devin.json" if provider == "devin" else None
            _require(native_export is None or not native_export.exists(), "native continuation export already exists")
            command = resume_command(run, backend, prompt, export=native_export)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            die(str(exc))
        if dry_run:
            return {"run_id": run_id, "provider": provider, "session_id": session["id"], "cwd": str(cwd), "command": command}
        if os.name != "posix":
            die("native continuation execution requires POSIX process-group ownership; dry-run is available")
        stdout = directory / f"native-resume-{number}-stdout.log"
        stderr = directory / f"native-resume-{number}-stderr.log"
        if stdout.exists() or stderr.exists():
            die("native continuation log already exists; inspect prior interrupted attempt")
        if recovered is not None:
            # The retained run-owned configuration was the sole binding
            # evidence and the env rebuild below deletes it: persist the
            # recovered selection on the run record first, while the record
            # still carries its original terminal status, streams, diagnosis
            # and history. Inside the existing state lock — never save_state.
            run["zcode_binding"] = {
                "selection": binding,
                "requested": run.get("zcode_selection"),
                "source": "run-owned-config",
            }
            _write_json_atomic(state_path(root), _state_public_view(state))
        # The record this invocation last committed before the claim, when
        # one committed at all: the recovered-binding write above also
        # persisted every earlier pre-claim mutation (the refreshed session
        # binding), so the durable record is exactly this snapshot. Without
        # that write only `prior_run` is on disk.
        durable_record = copy.deepcopy(run) if recovered is not None else None
        # All fallible local preparation finishes inside the lock and before
        # the claim: the rebuilt environment — including the run-owned
        # credential namespace — and the exclusive log generation. A failure
        # here leaves the original terminal record untouched: no lease, no
        # continuation entry, no half-copied credentials.
        env: dict[str, str] | None = None
        out = err = None
        baseline: dict | None = None
        try:
            try:
                env = backend_env(backend, root=root, run_dir=directory)
                out = stdout.open("x")
                err = stderr.open("x")
                if provider == "zcode":
                    # watermark the retained run-owned
                    # native database inside this same preparation/publish
                    # sequence — after the environment rebuild proved the
                    # run-owned home marker, before the continuation claim
                    # publishes RUNNING/lease and before the child launches.
                    # Only turns absent from this baseline may later import
                    # as this continuation's work; the prior attempt's
                    # baseline stays preserved in the continuation record.
                    # The bounded read-only capture never turns an
                    # unreadable database into a verified empty one.
                    baseline = zcode_native_db_baseline(root, run)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                die(str(exc))
        except BaseException:
            for stream in (out, err):
                if stream is not None:
                    stream.close()
            if out is not None:
                stdout.unlink(missing_ok=True)
            if err is not None:
                stderr.unlink(missing_ok=True)
            # Only a SUCCEEDED preparation left this attempt's fresh copied
            # namespace for the caller to remove: a refused environment
            # build already compensated its own mutations inside the
            # builder, and any older retained namespace must stay byte-
            # identical. The native session store,
            # marker, durable binding and original terminal history stay.
            if env is not None:
                cleanup_zcode_home(root, run)
            raise

        def compensate(exc_type, _exc, _traceback):
            # A lock can fail its final identity check after the claim was
            # published. Decide ownership on disk after BOTH locks release.
            if exc_type is not None:
                _drop_unstarted_continuation_claim(
                    root, run_id, number, prior_run,
                    env_built=env is not None, stdout=stdout, stderr=stderr,
                    out=out, err=err, durable_record=durable_record,
                )

        rollback.push(compensate)
        run.setdefault("initial_command", list(run["command"]))
        if not run.get("attempts"):
            run["attempts"] = [{"backend": run["backend"], "started_at": run.get("worker_started_at") or run.get("started_at"),
                                "finished_at": run.get("worker_finished_at") or run.get("finished_at"),
                                "stdout": run.get("stdout"), "stderr": run.get("stderr"), "exit_code": run.get("exit_code"),
                                "provider_error": run.get("provider_error")}]
        run["native_resume_attempt"] = number
        run["native_resume_controller_pid"] = os.getpid()
        run.setdefault("native_continuations", []).append({"number": number, "started_at": now(), "session_id": session["id"],
            "prior_status": run["status"], "prior_stdout": run.get("stdout"), "prior_stderr": run.get("stderr"),
            "prior_provider_error": run.get("provider_error"), "prior_status_note": run.get("status_note"),
            "prior_usage_observation": run.get("usage_observation"), "prior_exit_status_path": run.get("exit_status_path"),
            "risk_confirmed": confirm_risk or recorded_approval, "risk_ack": risk_ack})
        if baseline is not None:
            # The resumed invocation's own pre-launch watermark replaces the
            # run-level baseline for capture, while the prior attempt's
            # baseline stays bound to the prior attempt history it belonged
            # to — old attribution is never overwritten by this launch.
            run["native_continuations"][-1]["prior_native_db_baseline"] = run.get("native_db_baseline")
            run["native_continuations"][-1]["native_db_baseline"] = baseline
            run["native_db_baseline"] = baseline
        if native_export is not None:
            run["native_session_export"] = str(native_export.relative_to(root))
        run.pop("exit_status_path", None)
        run.pop("worker_finished_at", None)
        run.pop("finished_at", None)
        # Same generation rule as the streams above: the ended attempt's exit
        # code is its fact, kept in attempts[]/native_continuations. A running
        # continuation has no exit yet, so exit-gated limit classification
        # must not inherit the old nonzero code.
        run.pop("exit_code", None)
        run["worker_started_at"] = now()
        run["pid"] = None
        # The prior terminal diagnosis described the ended attempt, not this
        # running continuation; its evidence stays in attempts/receipts and the
        # continuation's prior_* fields, and the note describes what is running
        # now rather than a failure this attempt has not produced.
        run.pop("provider_error", None)
        run.update(status="running", status_note=f"native continuation {number} running; prior terminal diagnosis kept in native_continuations",
                   command=command, stdout=str(stdout.relative_to(root)), stderr=str(stderr.relative_to(root)))
        run.pop("verify_proof_sha256", None)
        run["verify_status"] = "pending"
        run["verdict"] = None
        run.pop("usage_observation", None)
        acquire_task_lease(state, run["task_id"], run_id, run["backend"])
        _write_json_atomic(state_path(root), _state_public_view(state))
    process = None
    try:
        process = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        if _publish_continuation_pid(root, run_id, number, process.pid):
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                code = 124
        else:
            code = 130
    except KeyboardInterrupt:
        code = 130
    except (OSError, ValueError):
        code = 127
    finally:
        for stream in (out, err):
            if stream is not None:
                stream.close()
        if process is not None:
            # This new session's process group is owned solely by this invocation.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait(timeout=5)
        cleanup_zcode_home(root, run)
    return _finish_continuation(root, run_id, number, code, policy)


def _drop_unstarted_continuation_claim(
    root: Path,
    run_id: str,
    number: int,
    prior: dict,
    *,
    env_built: bool,
    stdout: Path,
    stderr: Path,
    out,
    err,
    durable_record: dict | None = None,
) -> None:
    """Undo a continuation claim whose child never spawned.

    Called when the publish sequence (claim mutations + lease + atomic
    write) failed or was interrupted. Ownership is decided FIRST under the
    same state lock that serializes continuation admission, and every
    affected resource — this attempt's unused logs and its fresh copied
    credential namespace — is removed only while that lock is still held:
    no cleanup before the ownership decision and none after its protection
    is released. A record that carries a competing or replacement claim for
    this number — in flight or already finished — keeps its credentials,
    logs, lease, state and child untouched, and any other record shape this
    invocation did not write is preserved unverified.

    Whether the real atomic write actually committed is decided from DISK:
    a write that raised before os.replace left the original record, a
    commit followed by an interrupt left the claim durable — and only in
    the latter case is the last committed terminal snapshot restored and
    this invocation's own lease released. Both decisions use ONE positive
    snapshot: the admission snapshot (``prior``), or — when the
    recovered-binding write ran — the record as it stood at that commit
    (``durable_record``), which legitimately carries the recovered
    selection and the refreshed provider-session evidence. Restoring the
    older ``prior`` there would discard a committed durable write while
    the env rebuild had already deleted the retained configuration it was
    recovered from, leaving the session uncontinuable. When the claim is
    absent the record must still POSITIVELY be that same snapshot, so
    number absence alone attests nothing — a replacement claim committed
    under a different number, an unknown live controller and an operator
    transition all keep the failed number absent, and every such record is
    preserved with its resources. The retained session store, marker and
    history stay byte-identical.
    """
    for stream in (out, err):
        if stream is not None:
            stream.close()
    with _state_lock(root):
        state = load_state(root)
        run = state.get("runs", {}).get(run_id)
        terminal = durable_record if durable_record is not None else prior
        if (
            isinstance(run, dict)
            and run.get("status") == "running"
            and run.get("native_resume_attempt") == number
            and run.get("native_resume_controller_pid") == os.getpid()
        ):
            task_id = str(run.get("task_id", ""))
            lease = state.get("leases", {}).get(task_id, {})
            state["runs"][run_id] = terminal
            if lease.get("run_id") == run_id:
                state["leases"].pop(task_id, None)
            _write_json_atomic(state_path(root), _state_public_view(state))
        else:
            if run != terminal:
                return
        # The ownership decision above is final for this lock hold: the
        # resources below are this invocation's exclusive leftovers — a
        # competing admission cannot interleave until the lock releases.
        stdout.unlink(missing_ok=True)
        stderr.unlink(missing_ok=True)
        if env_built:
            cleanup_zcode_home(root, terminal)


def _publish_continuation_pid(root: Path, run_id: str, number: int, pid: int) -> bool:
    with _state_lock(root):
        state = load_state(root)
        run = state.get("runs", {}).get(run_id, {})
        if (run.get("native_resume_attempt") != number or run.get("native_resume_controller_pid") != os.getpid()
                or run.get("status") != "running"
                or state.get("leases", {}).get(run.get("task_id"), {}).get("run_id") != run_id):
            return False
        run["pid"] = pid
        _write_json_atomic(state_path(root), _state_public_view(state))
        return True


def _finish_continuation(root: Path, run_id: str, number: int, code: int, policy: dict) -> dict:
    """Join the current owner atomically; intervening operator transitions win."""
    from ai_task.lifecycle import finalize_detached_run, release_task_lease
    from ai_task.usage import capture_worker_usage

    with _state_lock(root):
        state = load_state(root)
        run = state.get("runs", {}).get(run_id, {})
        if run.get("native_resume_attempt") != number or run.get("native_resume_controller_pid") != os.getpid():
            return {"run_id": run_id, "status": "needs_recovery", "exit_code": code or 1,
                    "reason": "native attempt ownership changed; logs retained, state untouched"}
        backend = policy.get("backends", {}).get(run.get("backend"), {})
        run["worker_finished_at"] = now()
        run.pop("native_resume_controller_pid", None)
        run["pid"] = None
        attempt = run["native_continuations"][-1]
        attempt.update(finished_at=now(), exit_code=code, stdout=run["stdout"], stderr=run["stderr"],
                       native_export=run.get("native_session_export"))
        worker_attempt = {
            "backend": run["backend"], "resumed": True, "session_id": attempt["session_id"],
            "started_at": attempt["started_at"], "finished_at": attempt["finished_at"],
            "stdout": run["stdout"], "stderr": run["stderr"], "exit_code": code,
        }
        if attempt.get("native_db_baseline") is not None:
            worker_attempt["native_db_baseline"] = attempt["native_db_baseline"]
        run["attempts"].append(worker_attempt)
        run["exit_code"] = code
        capture_worker_usage(root, run, backend, worker_attempt)
        observation = worker_attempt.setdefault("usage_observation", None)
        if observation is not None:
            run["usage_observation"] = observation
        lease = state.get("leases", {}).get(run["task_id"], {})
        owns_lease = lease.get("run_id") == run_id
        if run.get("status") in {"running", "paused"} and owns_lease:
            finalize_detached_run(root, state, run, code, policy)
        else:
            capture_provider_session(root, run, backend, preserve_bound=True)
            cleanup_zcode_home(root, run)
            if run.get("status") in {"running", "paused"}:
                run["status"] = "needs_recovery"
                run["status_note"] = "native continuation lost its task lease; inspect before recovery"
            if owns_lease:
                release_task_lease(state, run["task_id"])
        _write_json_atomic(state_path(root), _state_public_view(state))
        return {"run_id": run_id, "status": run["status"], "session_id": attempt["session_id"], "exit_code": code}
