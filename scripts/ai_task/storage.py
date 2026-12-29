"""Legacy diagnostics only. V2 uses v2_commands. Bounded, read-only accounting for ai-task runtime storage."""

from __future__ import annotations

import datetime as dt
import json
import math
import os
import stat
import subprocess
import time
from collections import deque
from pathlib import Path
from typing import Any

from ai_task._shared import pid_alive
from ai_task.artifacts import (
    _eligible,
    _protected_runs,
    _registry,
    _safe_path,
    artifact_prune_keep_reasons,
    registered_temporary_root,
)
from ai_task.local_storage import require_local_metadata
from ai_task.policy import (
    STORAGE_BUDGET_DEFAULTS,
    load_toml,
    read_config,
    read_policy,
    render_policy_toml,
)
from ai_task.project_outputs import _outputs, project_output_audit
from ai_task.retention import run_retention_state
from ai_task.run_history import run_history_config
from ai_task.run_snapshots import snapshot_usage
from ai_task.runs import parse_iso8601
from ai_task.state import load_state, require_initialized, selected_root
from ai_task.worktree_inventory import (
    CONTINUE_WORKTREE_INVENTORY,
    MAX_CONSECUTIVE_PRESSURE_PASSES,
    WorktreeInventory,
    measure_worktree_pressure,
    read_worktree_inventory,
    sample_worktree_inventory,
)
from ai_task.worktree_maintenance import (
    _legacy_validation_bound,
    load_worktree_progress,
    worktree_inspection_reason,
)
from ai_task.worktree_maintenance import _reason as worktree_protection_reason

_NAMESPACES = {
    "usage": (".ai-task/usage", "ai-task usage report; retain calibration observations"),
    "runs": (".ai-task/runs", "ai-task prune --dry-run"),
    "worktrees": (".ai-task/worktrees", "ai-task cleanup --maintain"),
    "cleanup": (".ai-task/cleanup", "inspect cleanup continuation metadata"),
    "maintenance": (".ai-task/maintenance", "inspect or adopt the producer-owned archive"),
    "preserved": (".ai-task/preserved", "ai-task worktree-restore <record> <destination>"),
}


def _owner_class(state: dict[str, Any], run_id: str, namespace: str) -> str:
    run = state.get("runs", {}).get(run_id)
    if not isinstance(run, dict):
        return "unknown"
    resolved = run_retention_state(state, run_id)
    if pid_alive(run.get("pid")) or not resolved.terminal:
        return "active"
    if resolved.reason and resolved.reason != "checkout/recovery ownership remains":
        return "protected"
    if namespace == "worktrees" and run.get("worktree_path") == (
        f".ai-task/worktrees/{run_id}"
    ):
        return "protected" if state.get("leases", {}).get(str(run.get("task_id", ""))) else "eligible"
    # Run history, snapshots and preservation are evidence until a retention
    # policy gives a later task standing authorization to retire them.
    return "protected"


def _empty_namespace(path: str, action: str) -> dict[str, Any]:
    return {
        "path": path,
        "present": False,
        "sampled": False,
        "entries": 0,
        "files": 0,
        "bytes": 0,
        "complete": True,
        "lower_bound": False,
        "limit_reached": False,
        "symlinks": 0,
        "ownership": {"active": 0, "protected": 0, "eligible": 0, "unknown": 0},
        "ownership_bytes": {
            "active": 0, "protected": 0, "eligible": 0, "unknown": 0,
        },
        "next_action": action,
    }


def _scan_namespace(
    root: Path,
    state: dict[str, Any],
    name: str,
    budget: dict[str, int],
    deadline: float,
    registered: dict[str, dict[str, Any]] | None = None,
    maintenance: dict[str, Any] | None = None,
    maintenance_error: str | None = None,
    worktrees_enabled: bool = True,
    artifact_protections: dict[str, str] | None = None,
    observed: dict[str, int] | None = None,
) -> dict[str, Any]:
    relative, action = _NAMESPACES[name]
    result = _empty_namespace(relative, action)
    if name == "worktrees":
        result["checkout_ownership"] = dict.fromkeys(result["ownership"], 0)
    if time.monotonic() >= deadline:
        result.update(present=None, complete=False, lower_bound=True, limit_reached=True)
        return result
    try:
        target = _safe_path(root, relative, allow_leaf_symlink=True)
        if not target.exists() and not target.is_symlink():
            result["sampled"] = True
            return result
        result["present"] = True
        require_local_metadata(target)
        mode = target.lstat().st_mode
        if stat.S_ISLNK(mode) or not stat.S_ISDIR(mode):
            result.update(complete=False, lower_bound=True, symlinks=1)
            result["blocked_reason"] = "namespace root is not a local directory"
            return result
    except (OSError, ValueError) as exc:
        result.update(complete=False, lower_bound=True)
        result["blocked_reason"] = str(exc)
        return result

    owners: dict[str, str] = {}
    inspections: dict[str, dict[str, Any]] = {}
    pending = deque([(target, "")])
    while pending:
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            result.update(complete=False, lower_bound=True, limit_reached=True)
            break
        directory, inherited_owner = pending.popleft()
        result["sampled"] = True
        inspected = directory
        try:
            _safe_path(root, directory.relative_to(root).as_posix())
            if not stat.S_ISDIR(require_local_metadata(directory).st_mode):
                result.update(complete=False, lower_bound=True)
                result.setdefault("blocked", {
                    "path": directory.relative_to(root).as_posix(),
                    "reason": "namespace directory changed before traversal",
                })
                continue
            with os.scandir(directory) as entries:
                for entry in entries:
                    if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                        result.update(complete=False, lower_bound=True, limit_reached=True)
                        pending.clear()
                        break
                    budget["remaining"] -= 1
                    result["entries"] += 1
                    path = Path(entry.path)
                    inspected = path
                    require_local_metadata(path)
                    info = entry.stat(follow_symlinks=False)
                    owner = inherited_owner or entry.name
                    if owner not in owners:
                        owners[owner] = (
                            _owner_class(state, owner, name)
                            if name in {"runs", "worktrees", "preserved"}
                            else "unknown"
                        )
                        if name == "worktrees" and owners[owner] == "eligible":
                            if not worktrees_enabled or worktree_protection_reason(
                                root, state, state["runs"][owner], artifact_protections=artifact_protections,
                            ):
                                owners[owner] = "protected"
                            elif not stat.S_ISDIR(info.st_mode):
                                owners[owner] = "unknown"
                            elif maintenance_error or not isinstance((maintenance or {}).get(owner, {}), dict):
                                owners[owner] = "unknown"
                                result.update(complete=False, lower_bound=True)
                                result.setdefault("blocked", {"path": relative, "reason": maintenance_error or "invalid worktree maintenance owner row"})
                            elif (reason := worktree_inspection_reason(
                                (maintenance or {}).get(owner, {}), checkout_present=True,
                            )):
                                owners[owner] = "blocked"
                                if len(inspections) < 20:
                                    inspections[owner] = _worktree_inspection(owner, reason, observed_bytes=0)
                        ownership = owners[owner]
                        if name == "worktrees" and stat.S_ISDIR(info.st_mode):
                            counts = result["checkout_ownership"]
                            counts[ownership] = counts.get(ownership, 0) + 1
                            run = state["runs"].get(owner, {})
                            created = parse_iso8601(str(run.get("created_at") or run.get("started_at") or ""))
                            if created and created.tzinfo:
                                stamp = created.astimezone(dt.timezone.utc).isoformat()
                                if "oldest_known_created_at" not in result or stamp < result["oldest_known_created_at"]:
                                    result["oldest_known_created_at"] = stamp
                        result["ownership"][ownership] = result["ownership"].get(ownership, 0) + 1
                    ownership = owners[owner]
                    relative_path = path.relative_to(root)
                    registered_owner = next((registered[key] for ancestor in (relative_path, *relative_path.parents)
                        if registered and (key := ancestor.as_posix()) in registered), None)
                    if registered_owner is not None:
                        registered_owner["present"] = True
                        if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                            registered_owner["bytes"] += info.st_size
                    if stat.S_ISLNK(info.st_mode):
                        result["symlinks"] += 1
                        result["bytes"] += info.st_size
                        if registered_owner is None:
                            result.update(complete=False, lower_bound=True)
                            result.setdefault("blocked", {
                                "path": relative_path.as_posix(),
                                "reason": "unregistered symlink retained without traversal",
                            })
                    elif stat.S_ISDIR(info.st_mode):
                        pending.append((path, owner))
                    elif stat.S_ISREG(info.st_mode):
                        result["files"] += 1
                        result["bytes"] += info.st_size
                    else:
                        result.update(complete=False, lower_bound=True)
                        result.setdefault("blocked", {
                            "path": relative_path.as_posix(),
                            "reason": "special object retained without traversal",
                        })
                    if stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                        if observed is not None:
                            observed[path.relative_to(target).as_posix()] = info.st_size
                        byte_counts = result["ownership_bytes"]
                        byte_counts[ownership] = byte_counts.get(ownership, 0) + info.st_size
                        if owner in inspections:
                            inspections[owner]["bytes"] += info.st_size
        except (OSError, ValueError) as exc:
            result.update(complete=False, lower_bound=True)
            result.setdefault("blocked", {
                "path": inspected.relative_to(root).as_posix(), "reason": str(exc),
            })
    if "blocked" in result:
        result["blocked_reason"] = result["blocked"]["reason"]
    if inspections:
        result["inspection_examples"] = [
            {**row, "bytes_lower_bound": not result["complete"]} for row in inspections.values()
        ]
    return result


def _worktree_inspection(run_id: str, reason: str, *, observed_bytes: int | None) -> dict[str, Any]:
    return {
        "run_id": run_id, "path": f".ai-task/worktrees/{run_id}", "reason": reason, "bytes": observed_bytes,
        "next_action": "inspect with `ai-task cleanup --maintain --dry-run --run-id <run-id>`; use `--retry-run <run-id>` after repair",
    }


def _audit_absent_worktree_inspections(
    root: Path, state: dict[str, Any], namespace: dict[str, Any], progress: dict[str, Any],
    budget: dict[str, int], deadline: float, artifact_protections: dict[str, str],
) -> None:
    for run_id, row in progress.items():
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            namespace.update(complete=False, lower_bound=True)
            return
        budget["remaining"] -= 1
        run = state.get("runs", {}).get(run_id)
        if not isinstance(row, dict) or not isinstance(run, dict) or Path(run_id).name != run_id or run_id in {"", ".", ".."}:
            continue
        path = f".ai-task/worktrees/{run_id}"
        registered_path = run.get("worktree_path")
        original = row.get("original", registered_path)
        if registered_path not in (None, "", path) or (registered_path != path and original != path):
            continue
        if registered_path and os.path.lexists(root / path):
            continue  # The namespace traversal owns any observed checkout and its bytes.
        reason = worktree_inspection_reason(row, checkout_present=False)
        if not reason or worktree_protection_reason(root, state, run, artifact_protections=artifact_protections):
            continue
        if original != path:
            reason = "recorded maintenance path conflicts with the managed checkout"
        ownership = namespace["ownership"]
        ownership["blocked"] = ownership.get("blocked", 0) + 1
        examples = namespace.setdefault("inspection_examples", [])
        if len(examples) < 20:
            examples.append({**_worktree_inspection(run_id, reason, observed_bytes=None), "bytes_lower_bound": True})


def _refs(
    root: Path,
    state: dict[str, Any],
    prefix: str,
    deadline: float,
) -> dict[str, Any]:
    result = {
        "prefix": prefix,
        "count": 0,
        "complete": True,
        "lower_bound": False,
        "ownership": {"active": 0, "protected": 0, "eligible": 0, "unknown": 0},
        "bytes": None,
        "scope": "ref count only; referenced objects are shared in the repository Git store",
    }
    if time.monotonic() >= deadline:
        result.update(complete=False, lower_bound=True)
        return result
    try:
        completed = subprocess.run(
            ["git", "for-each-ref", "--format=%(refname)", prefix],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
            timeout=max(0.001, deadline - time.monotonic()),
        )
        for ref in completed.stdout.splitlines():
            parts = ref.split("/")
            run_id = parts[3] if len(parts) > 3 else ""
            owner = (
                "protected"
                if prefix.endswith("/preserved")
                else _owner_class(state, run_id, "snapshots")
            )
            result["count"] += 1
            result["ownership"][owner] += 1
    except subprocess.TimeoutExpired:
        result.update(complete=False, lower_bound=True)
    except (OSError, subprocess.SubprocessError) as exc:
        result.update(complete=False, lower_bound=True)
        result["blocked_reason"] = str(exc)
    return result


_LARGER_STORAGE_AUDIT = "run `ai-task storage audit` with a larger time or entry bound"
_MANUAL_WORKTREE_MEASUREMENT = "inspect .ai-task/worktrees with a separate filesystem usage measurement"


def _budget_warnings(
    policy: dict[str, Any], values: dict[str, int], pressure: dict[str, dict[str, Any]],
) -> list[str]:
    config = policy.get("storage", {})
    warnings: list[str] = []
    for name, value in values.items():
        key = f"{name}_budget_bytes"
        limit = config.get(key)
        if limit == 0:
            warnings.append(
                f"storage {name} budget is disabled by an explicit zero; "
                "review budget settings in the project policy"
            )
        elif isinstance(limit, int) and limit > 0 and value > limit:
            if name == "worktrees":
                warnings.append(
                    f"storage worktrees budget exceeded in .ai-task/worktrees: measured lower bound "
                    f"{value} logical bytes > {limit}; run `ai-task storage audit`, "
                    "then continue safe bounded cleanup"
                )
            else:
                warnings.append(
                    f"storage {name} budget exceeded: known lower bound {value} bytes > {limit}; "
                    "run `ai-task storage audit`, then continue safe bounded cleanup"
                )
        elif name in pressure and not pressure[name]["complete"] and isinstance(limit, int) and limit > 0:
            scope = "worktrees budget undetermined in .ai-task/worktrees" if name == "worktrees" else "total budget undetermined"
            warnings.append(
                f"storage {scope}: incomplete pressure inventory observed {value} logical bytes against {limit}; "
                f"{pressure[name]['next_action']}"
            )
    return warnings


def _worktree_pressure(
    root: Path, namespace: dict[str, Any], paths: dict[str, int],
    inventory: WorktreeInventory | None, advance: bool,
    budget: dict[str, int], deadline: float,
) -> dict[str, Any]:
    # A complete fresh directory listing can still exceed the remaining
    # allowance for qualifying its path hints and their distinct parents.
    required = len(paths) + len({path.rpartition("/")[0] for path in paths})
    capacity = budget["remaining"]
    can_sample = capacity >= 2 and time.monotonic() < deadline
    needs_pages = namespace["limit_reached"] or required > capacity
    sample = None
    if inventory and inventory.error:
        namespace["inventory"] = {"available": False, "reason": inventory.error}
    elif advance and can_sample and needs_pages:
        sample = sample_worktree_inventory(root, inventory, paths, budget, deadline)
        namespace["inventory"] = sample

    measured = sample if sample and sample["available"] else measure_worktree_pressure(root, paths, budget, deadline)
    if not can_sample and (paths or not namespace["complete"]):
        measured.update(available=False, reason="the entry or time bound left no capacity for worktree pressure checks")
    complete = namespace["complete"] and measured["available"] and not measured.get("unmeasured_paths")
    resumable = measured["available"] and can_sample and (
        (sample and sample["available"] and sample["pending_directories"] > 0)
        or (not sample and not (inventory and inventory.error) and needs_pages)
    )
    pressure = {
        key: value for key, value in measured.items()
        if key in {"available", "reason", "logical_bytes", "measured_paths",
                   "measured_file_identities", "unmeasured_paths"}
    }
    if not complete and "reason" not in pressure:
        if sample and not sample["available"]:
            pressure["reason"] = sample["reason"]
        elif inventory and inventory.error:
            pressure["reason"] = inventory.error
        elif namespace.get("blocked_reason"):
            pressure["reason"] = namespace["blocked_reason"]
        else:
            pressure["reason"] = "the bounded pass left worktree paths unmeasured"
    if complete:
        action = "none"
    elif resumable:
        action = CONTINUE_WORKTREE_INVENTORY
    elif can_sample and not measured["available"]:
        action = _MANUAL_WORKTREE_MEASUREMENT
    else:
        action = _LARGER_STORAGE_AUDIT
    pressure.update(complete=complete, lower_bound=not complete, next_action=action)
    return pressure


def _sample_project_outputs(
    root: Path, policy: dict[str, Any], budget: dict[str, int],
    entry_share: int, time_share: float, deadline: float,
) -> dict[str, Any]:
    remaining_seconds = deadline - time.monotonic()
    if budget["remaining"] > 0 and remaining_seconds > 0:
        report = project_output_audit(
            root, policy, max_entries=min(entry_share, budget["remaining"]),
            max_seconds=min(time_share, remaining_seconds),
        )
        budget["remaining"] -= report["entries_scanned"]
        return {**report, "sampled": True}
    enabled, configured = _outputs(policy)
    return {
        "enabled": enabled, "configured": len(configured), "sampled": False,
        "registered_generations": 0, "eligible": [], "protected": [], "unknown": [],
        "pending_measurement": [],
        "known_bytes": 0, "unknown_lower_bound_bytes": 0, "complete": False,
        "lower_bound": True, "entries_scanned": 0,
        "next_action": "run `ai-task project-outputs audit`",
    }


def _registered_artifacts(
    root: Path,
    state: dict[str, Any],
    policy: dict[str, Any],
    budget: dict[str, int],
    deadline: float,
) -> dict[str, Any]:
    result = {
        "eligible": 0,
        "protected": 0,
        "entries": 0,
        "complete": True,
        "lower_bound": False,
        "bytes": 0,
        "rows": [],
        "scope": "ownership rows only; bytes are already included under runs/preserved",
        "next_action": "ai-task artifacts maintain",
    }
    try:
        registry = _registry(root)
        protected = _protected_runs(registry)
        enabled = policy.get("artifacts", {}).get("retention_enabled") is True
        for path, item in sorted(registry["items"].items()):
            if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                result.update(complete=False, lower_bound=True)
                break
            budget["remaining"] -= 1
            result["entries"] += 1
            row = {"path": path, "run_id": item.get("run_id") if isinstance(item, dict) else None,
                   "bytes": 0, "present": False, "known_root": False}
            result["rows"].append(row)
            if registered_temporary_root(path, item):
                try:
                    _safe_path(root, path)
                    row["known_root"] = True
                except ValueError:
                    pass
            try:
                _eligible(
                    root, state, registry, enabled, path, item, deadline, protected
                )
                result["eligible"] += 1
                row.update(ownership="eligible", reason=None, next_action="ai-task artifacts maintain")
            except (ValueError, TypeError, OSError, KeyError, subprocess.SubprocessError) as exc:
                result["protected"] += 1
                row.update(ownership="protected", reason=str(exc), next_action="retain; " + str(exc))
    except (ValueError, TypeError, OSError, KeyError) as exc:
        result.update(complete=False, lower_bound=True)
        result["blocked_reason"] = str(exc)
    return result


def _capture_checkpoints(
    root: Path,
    state: dict[str, Any],
    budget: dict[str, int],
    deadline: float,
    progress: dict[str, Any],
    progress_error: str | None,
    worktrees_enabled: bool,
    artifact_protections: dict[str, str],
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "entries": [],
        "inspection_examples": [],
        "eligible": 0,
        "protected": 0,
        "blocked": 0,
        "unknown": 0,
        "complete": True,
        "lower_bound": False,
        "entries_scanned": 0,
        "next_action": "ai-task storage capture-refs inspect; use cleanup --maintain for recorded owners",
    }
    if progress_error:
        result.update(complete=False, lower_bound=True, blocked_reason=progress_error)
        return result
    owners: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for run_id, row in progress.items():
        if not isinstance(row, dict):
            result.update(complete=False, lower_bound=True)
            result.setdefault("blocked_reason", "invalid checkpoint owner row")
            continue
        for checkpoint in [row.get("checkpoint"), *row.get("superseded", [])]:
            if isinstance(checkpoint, str):
                owners.setdefault(checkpoint, []).append((str(run_id), row))
    found: dict[str, dict[str, Any]] = {}
    captures = root / ".ai-task/cleanup/captures"
    try:
        if captures.exists() or captures.is_symlink():
            require_local_metadata(captures)
            if captures.is_symlink() or not captures.is_dir():
                result.update(
                    complete=False,
                    lower_bound=True,
                    blocked_reason="capture checkpoint root is not a local directory",
                )
                return result
            for child in captures.iterdir():
                if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                    result.update(complete=False, lower_bound=True)
                    break
                budget["remaining"] -= 1
                result["entries_scanned"] += 1
                require_local_metadata(child)
                found[child.name] = {
                    "path": child.relative_to(root).as_posix(),
                    "directory_present": True,
                    "symlink": child.is_symlink(),
                    "ref_present": False,
                }
    except (OSError, ValueError) as exc:
        result.update(complete=False, lower_bound=True)
        result.setdefault("blocked_reason", str(exc))
    if time.monotonic() < deadline:
        try:
            completed = subprocess.run(
                ["git", "for-each-ref", f"--count={max(1, budget['remaining'] + 1)}",
                 "--format=%(refname) %(objectname) %(objecttype)", "refs/ai-task/capture"],
                cwd=root,
                capture_output=True,
                text=True,
                check=True,
                timeout=max(0.001, deadline - time.monotonic()),
            )
            for line in completed.stdout.splitlines():
                if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                    result.update(complete=False, lower_bound=True)
                    break
                budget["remaining"] -= 1
                result["entries_scanned"] += 1
                ref, oid, kind = line.split()
                parts = ref.split("/")
                checkpoint = parts[3] if len(parts) > 4 else ""
                row = found.setdefault(
                    checkpoint,
                    {
                        "path": f".ai-task/cleanup/captures/{checkpoint}",
                        "directory_present": False,
                        "symlink": False,
                        "ref_present": False,
                    },
                )
                row["ref_present"] = True
                row.setdefault("refs", []).append({"ref": ref, "oid": oid, "object_type": kind})
        except subprocess.TimeoutExpired:
            result.update(complete=False, lower_bound=True)
        except (OSError, subprocess.SubprocessError) as exc:
            result.update(complete=False, lower_bound=True)
            result.setdefault("blocked_reason", str(exc))
    else:
        result.update(complete=False, lower_bound=True)
    for checkpoint, item in sorted(found.items()):
        owned = owners.get(checkpoint, [])
        item["checkpoint"] = checkpoint
        item["owners"] = [run_id for run_id, _ in owned]
        if item["symlink"] or len(owned) != 1:
            status = "unknown" if not owned else "blocked"
            item["reason"] = (
                "checkpoint has no recorded owner"
                if not owned
                else "checkpoint has multiple recorded owners or a symlink barrier"
            )
        else:
            run_id, row = owned[0]
            run = state.get("runs", {}).get(run_id)
            if not isinstance(run, dict):
                status = "unknown"
                item["reason"] = "capture checkpoint has no recorded run"
            elif not worktrees_enabled or (protection := worktree_protection_reason(
                root, state, run, artifact_protections=artifact_protections,
            )):
                status = "protected"
                item["reason"] = protection if worktrees_enabled else "worktree maintenance disabled by project policy"
            elif reason := worktree_inspection_reason(row, checkout_present=False):
                status = "blocked"
                item["reason"] = reason
            elif (
                row.get("phase") in {"finalizing", "removed"} or _legacy_validation_bound(row)
                or (isinstance(run, dict) and not run.get("worktree_path") and row.get("checkpoint") == checkpoint)
            ):
                status = "eligible"
                item["reason"] = "immutable preservation is published; continue maintenance"
            else:
                status = "protected"
                item["reason"] = "capture is still required by resumable preservation"
        item["status"] = status
        result[status] += 1
        if status in {"blocked", "unknown"} and len(result["inspection_examples"]) < 20:
            result["inspection_examples"].append(item)
        if len(result["entries"]) < 100:
            result["entries"].append(item)
    if result["blocked"] or result["unknown"]:
        result.update(complete=False, lower_bound=True)
    return result


def storage_audit(
    root: Path,
    state: dict[str, Any],
    policy: dict[str, Any],
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
    worktree_inventory: WorktreeInventory | None = None,
) -> dict[str, Any]:
    """Return bounded lower-bound accounting without changing or hydrating data."""
    if (
        not 1 <= max_entries <= 100000
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 30
    ):
        raise ValueError("storage audit bounds: 1..100000 entries and 0..30 seconds")
    deadline = time.monotonic() + max_seconds
    budget = {"remaining": max_entries}
    # Isolate the small producer/namespace reads from dependency trees. Unused
    # entries remain available, and no slice grants extra global entries.
    entry_share = max(1, max_entries // 12)
    time_share = max_seconds / 12
    project_outputs = _sample_project_outputs(
        root, policy, budget, entry_share, time_share, deadline
    )
    available = min(entry_share, budget["remaining"])
    registry_budget = {"remaining": available}
    registered_artifacts = _registered_artifacts(
        root, state, policy, registry_budget, min(deadline, time.monotonic() + time_share),
    )
    budget["remaining"] -= available - registry_budget["remaining"]
    registered = {row["path"]: row for row in registered_artifacts["rows"] if row["known_root"]}
    progress_error = None
    try:
        progress = load_worktree_progress(root)["runs"]
    except (OSError, ValueError, TypeError) as exc:
        progress, progress_error = {}, str(exc)
    cleanup = policy.get("cleanup", {})
    worktrees_enabled = all(cleanup.get(key, True) is True for key in (
        "maintain_terminal_worktrees", "remove_worktree_on_complete",
    ))
    artifact_protections = artifact_prune_keep_reasons(root, {
        run_id: run for run_id, run in state.get("runs", {}).items() if isinstance(run, dict)
    })
    inventory = worktree_inventory if worktree_inventory is not None else (
        read_worktree_inventory(root) if time.monotonic() < deadline else None
    )
    incremental = inventory is not None and (worktree_inventory is not None or inventory.version_read is not None)
    favor_pressure = worktree_inventory is not None and inventory.pressure_passes > 0 and not inventory.error
    worktree_paths: dict[str, int] = {}
    namespaces = {}
    for name in ("usage", "cleanup", "maintenance", "preserved", "runs", "worktrees"):
        if name == "worktrees":
            allowance = max(1, budget["remaining"] - entry_share)
            stop = deadline - time_share
        else:
            allowance = max(1, max_entries // 3) if name == "runs" else entry_share
            stop = min(deadline, time.monotonic() + (max_seconds / 4 if name == "runs" else time_share))
        available = min(allowance, budget["remaining"])
        is_worktree = name == "worktrees"
        if is_worktree and favor_pressure and available > 1:
            # Honor a bounded ownership probe before shifting capacity to
            # pressure. The checkpoint limits consecutive pressure passes.
            fresh_entries = max(1, available // 4)
            fresh_stop = min(stop, (time.monotonic() + stop * 2) / 3)
        else:
            fresh_entries, fresh_stop = available, stop
        slice_budget = {"remaining": fresh_entries}
        namespaces[name] = _scan_namespace(
            root, state, name, slice_budget, fresh_stop, registered, progress, progress_error,
            worktrees_enabled, artifact_protections, worktree_paths if is_worktree else None,
        )
        budget["remaining"] -= fresh_entries - slice_budget["remaining"]
    worktrees = namespaces["worktrees"]
    pressure = None
    if worktrees["limit_reached"]:
        # Ownership is already bounded here. A small reservation keeps
        # continuation from starving when later metadata uses all spare entries.
        available = budget["remaining"]
        allowance = min(available, entry_share)
        if favor_pressure:
            allowance = max(allowance, available - entry_share)
        pressure_budget = {"remaining": allowance}
        pressure = _worktree_pressure(root, worktrees, worktree_paths, inventory, incremental, pressure_budget, deadline)
        budget["remaining"] -= allowance - pressure_budget["remaining"]
    if worktrees_enabled and progress:
        available = min(entry_share, budget["remaining"])
        inspection_budget = {"remaining": available}
        _audit_absent_worktree_inspections(
            root, state, namespaces["worktrees"], progress, inspection_budget,
            min(deadline, time.monotonic() + time_share), artifact_protections,
        )
        budget["remaining"] -= available - inspection_budget["remaining"]
    for row in registered_artifacts["rows"]:
        namespace = "preserved" if row["path"].startswith(".ai-task/preserved/") else "runs"
        row["bytes_complete"] = row["known_root"] and row["present"] and namespaces[namespace]["complete"]
    if budget["remaining"] > 0 and time.monotonic() < deadline:
        snapshot = snapshot_usage(
            root,
            state,
            max_entries=budget["remaining"],
            deadline=deadline,
        )
        budget["remaining"] = max(0, budget["remaining"] - snapshot.get("entries", 0))
    else:
        snapshot = {
            "logical_bytes": 0, "unique_bytes": 0, "files": 0,
            "unique_files": 0, "complete": False,
            "git_object_store_bytes": None, "entries": 0,
        }
    snapshots = {
        "logical_bytes": snapshot["logical_bytes"],
        "unique_bytes": snapshot["unique_bytes"],
        "files": snapshot["files"],
        "unique_files": snapshot["unique_files"],
        "complete": snapshot["complete"],
        "lower_bound": not snapshot["complete"],
        "ownership": {"active": 0, "protected": 0, "eligible": 0, "unknown": 0},
        "next_action": "retain snapshot evidence and inspect ownership",
        "retained": snapshot.get("retained", [])[:20],
    }
    for run_id, run in state.get("runs", {}).items():
        guard = run.get("scope_guard") if isinstance(run, dict) else None
        if isinstance(guard, dict) and isinstance(guard.get("snapshot_manifest"), str):
            snapshots["ownership"][_owner_class(state, run_id, "snapshots")] += 1
    snapshot_refs = _refs(root, state, "refs/ai-task/snapshots", deadline)
    preservation_refs = _refs(root, state, "refs/ai-task/preserved", deadline)
    capture_checkpoints = _capture_checkpoints(
        root, state, budget, deadline, progress, progress_error, worktrees_enabled, artifact_protections,
    )
    if budget["remaining"] > 0 and time.monotonic() < deadline:
        from ai_task.maintenance_archives import maintenance_archive_audit

        maintenance_archives = maintenance_archive_audit(
            root,
            state,
            max_entries=budget["remaining"],
            max_seconds=max(0.001, deadline - time.monotonic()),
        )
        budget["remaining"] = max(
            0, budget["remaining"] - maintenance_archives["entries_scanned"]
        )
    else:
        maintenance_archives = {
            "registered": 0,
            "eligible": [],
            "retained": [],
            "unknown": [],
            "broken_owner_references": [],
            "complete": False,
            "lower_bound": True,
            "entries_scanned": 0,
            "next_action": "run `ai-task maintenance-archives audit`",
        }
    if budget["remaining"] > 0 and time.monotonic() < deadline:
        from ai_task.state_files import alternate_state_audit

        state_files = alternate_state_audit(
            root,
            max_entries=min(10000, budget["remaining"]),
            max_seconds=max(0.001, deadline - time.monotonic()),
        )
        budget["remaining"] = max(
            0, budget["remaining"] - state_files["entries_scanned"]
        )
    else:
        state_files = {
            "read_only": True,
            "entries_scanned": 0,
            "complete": False,
            "lower_bound": True,
            "canonical": {"path": ".ai-task/state.json", "status": "unknown"},
            "alternates": [],
            "alternate_count": 0,
            "ownership_barriers": 0,
            "safe_for_mutation": False,
            "next_action": "retain all copies and check state file ownership with the project owner",
        }
    if budget["remaining"] > 0 and time.monotonic() < deadline:
        from ai_task.accepted_successors import accepted_successor_audit

        accepted_successors = accepted_successor_audit(
            root,
            state,
            policy,
            max_entries=budget["remaining"],
            max_seconds=max(0.001, deadline - time.monotonic()),
        )
        accepted_successors["sampled"] = True
        budget["remaining"] = max(
            0, budget["remaining"] - accepted_successors["entries_scanned"]
        )
    else:
        accepted_successors = {
            "enabled": run_history_config(policy)["retention_enabled"],
            "sampled": False,
            "eligible": [],
            "protected": [],
            "eligible_count": 0,
            "complete": False,
            "lower_bound": True,
            "entries_scanned": 0,
            "next_action": "continue `ai-task housekeeping --phase close`",
        }
    if budget["remaining"] > 0 and time.monotonic() < deadline:
        from ai_task.run_history import run_history_audit

        run_history = run_history_audit(
            root,
            state,
            policy,
            max_entries=budget["remaining"],
            max_seconds=max(0.001, deadline - time.monotonic()),
        )
        run_history["sampled"] = True
        budget["remaining"] -= run_history["entries_scanned"]
    else:
        run_history = {
            "enabled": run_history_config(policy)["retention_enabled"],
            "sampled": False,
            "entries_scanned": 0,
            "eligible": [],
            "would_be_eligible": [],
            "protected": [],
            "eligible_count": 0,
            "known_eligible_bytes": 0,
            "complete": False,
            "lower_bound": True,
            "next_action": "run `ai-task run-history audit`",
        }
    if pressure is None:
        # A complete ownership scan keeps its normal allowance. Advisory
        # qualification then uses the capacity left by the existing report.
        pressure = _worktree_pressure(root, worktrees, worktree_paths, inventory, incremental, budget, deadline)
    worktrees["pressure"] = pressure
    if worktree_inventory is not None and not worktree_inventory.error:
        next_passes = 0
        if worktrees["limit_reached"]:
            next_passes = (
                worktree_inventory.pressure_passes - 1 if favor_pressure else MAX_CONSECUTIVE_PRESSURE_PASSES
            )
        if next_passes != worktree_inventory.pressure_passes:
            worktree_inventory.pressure_passes = next_passes
            worktree_inventory.changed = True
    known_total = sum(row["bytes"] for row in namespaces.values())
    budget_values = {
        "total": known_total,
        **{name: row["bytes"] for name, row in namespaces.items()},
        "snapshots": snapshots["unique_bytes"],
    }
    git_bytes = snapshot.get("git_object_store_bytes")
    if isinstance(git_bytes, int):
        budget_values["git_object_store"] = git_bytes
    budget_values["project_outputs"] = (
        project_outputs["known_bytes"]
        + project_outputs["unknown_lower_bound_bytes"]
    )
    budget_values["worktrees"] = pressure.get("logical_bytes", 0)
    budget_values["total"] += budget_values["worktrees"] - namespaces["worktrees"]["bytes"]
    total_complete = pressure["complete"] and all(row["complete"] for row in namespaces.values())
    total_pressure: dict[str, Any] = {
        "logical_bytes": budget_values["total"],
        "complete": total_complete, "lower_bound": not total_complete,
        "next_action": "none" if total_complete else _LARGER_STORAGE_AUDIT
        if pressure["complete"] else pressure["next_action"],
    }
    if not total_complete:
        total_pressure["reason"] = (
            "worktree pressure is incomplete" if not pressure["complete"]
            else "the bounded pass left other runtime namespaces incomplete"
        )
    storage_pressure = {
        "worktrees": pressure,
        "total": total_pressure,
    }
    budget_warnings = _budget_warnings(policy, budget_values, storage_pressure)
    complete = (
        all(row["complete"] for row in namespaces.values())
        and snapshots["complete"]
        and snapshot_refs["complete"]
        and preservation_refs["complete"]
        and registered_artifacts["complete"]
        and capture_checkpoints["complete"]
        and maintenance_archives["complete"]
        and state_files["complete"]
        and accepted_successors["complete"]
        and run_history["complete"]
        and project_outputs["complete"]
    )
    eligible = (
        namespaces["worktrees"]["ownership"]["eligible"]
        + registered_artifacts["eligible"]
        + capture_checkpoints["eligible"]
        + len(maintenance_archives["eligible"])
        + accepted_successors["eligible_count"]
        + run_history["eligible_count"]
        + len(project_outputs["eligible"])
    )
    if state_files["ownership_barriers"]:
        health = "ownership_barrier"
    elif eligible:
        health = "eligible_residue"
    elif project_outputs["unknown"]:
        health = "unregistered_producer_output"
    elif namespaces["worktrees"]["ownership"].get("blocked") or capture_checkpoints["blocked"]:
        health = "inspection_required"
    elif not complete:
        health = "unresolved_lower_bound"
    else:
        health = "clean"
    report = {
        "read_only": True,
        "entries_scanned": max_entries - budget["remaining"],
        "complete": complete,
        "lower_bound": not complete,
        "storage_pressure": storage_pressure,
        "namespaces": namespaces,
        "snapshots": snapshots,
        "snapshot_refs": snapshot_refs,
        "preservation_refs": preservation_refs,
        "registered_artifacts": registered_artifacts,
        "capture_checkpoints": capture_checkpoints,
        "maintenance_archives": maintenance_archives,
        "state_files": state_files,
        "accepted_successors": accepted_successors,
        "run_history": run_history,
        "project_outputs": project_outputs,
        "known_runtime_bytes": known_total,
        "git_object_store": {
            "bytes": snapshot.get("git_object_store_bytes"),
            "scope": "repository-wide; shared Git objects are not attributed exclusively to ai-task",
        },
        "budget_warnings": budget_warnings,
        "warnings": [
            *budget_warnings,
            *(
                [
                    (
                        "alternate state metadata can affect ownership decisions; "
                        "retain all copies and check state file ownership with the project owner"
                    )
                ]
                if state_files["ownership_barriers"]
                else []
            ),
            *(
                [
                    (
                        "unknown or unregistered project output is retained; "
                        "hand its producer and known lower-bound bytes to Product"
                    )
                ]
                if project_outputs["unknown"]
                else []
            ),
            *([] if complete else ["bounded storage inventory is incomplete; counts are lower bounds"]),
        ],
        "cleanup_health": {
            "status": health,
            "eligible_leftovers": eligible,
            "complete": complete,
            "next_action": (
                "preserve all copies and resolve ownership with the project owner"
                if health == "ownership_barrier"
                else "inspect project output ownership and hand unregistered producer growth to Product"
                if health == "unregistered_producer_output"
                else "inspect the named worktree or capture barrier"
                if health == "inspection_required"
                else pressure["next_action"]
                if worktrees["limit_reached"] and health == "unresolved_lower_bound" and not pressure["complete"]
                else "continue bounded housekeeping, then rerun `ai-task storage audit`"
                if health != "clean"
                else "none"
            ),
        },
    }
    return report


def storage_command(args: Any) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    if args.storage_action == "audit":
        print(
            json.dumps(
                storage_audit(
                    root,
                    load_state(root),
                    read_policy(root, args.policy),
                    max_entries=args.max_entries,
                    max_seconds=args.max_seconds,
                ),
                indent=2,
            )
        )
        return
    selected = str(read_config(root).get("default_policy", "default"))
    policy_file = _safe_path(root, f".ai-task/policies/{selected}.toml")
    require_local_metadata(policy_file)
    policy = load_toml(policy_file)
    config = policy.setdefault("storage", {})
    if not args.from_template:
        raise ValueError(
            "storage budget adoption requires --from-template; no data is removed"
        )
    changed = False
    for key, value in STORAGE_BUDGET_DEFAULTS.items():
        if config.get(key) in {None, 0}:
            config[key] = value
            changed = True
    if not changed:
        print("Finite storage budgets already adopted; no changes.")
        return
    policy_file.write_text(render_policy_toml(policy), encoding="utf-8")
    print("Finite storage budgets adopted; no data removed.")
