"""Bounded lifecycle for explicitly producer-owned project output generations."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import time
from pathlib import Path
from typing import Any

from ai_task._shared import die, now
from ai_task.artifacts import _clean_temporary, _safe_path
from ai_task.local_storage import (
    decode_evidence,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.project_mode import LifecycleError, Project, require_legacy
from ai_task.state import (
    _state_lock,
    _write_json_atomic,
    require_initialized,
    selected_root,
)

_REGISTRY = ".ai-task/cleanup/project-outputs.json"
_MAX_RECEIPT_BYTES = 1024 * 1024


def _registry(root: Path) -> dict[str, Any]:
    path = _safe_path(root, _REGISTRY)
    if not path.exists():
        return {"version": 1, "outputs": {}}
    value = json.loads(read_local_regular_file(path, 4 * 1024 * 1024))
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or not isinstance(value.get("outputs"), dict)
    ):
        raise ValueError("unknown project output metadata; retain output")
    return value


def _outputs(policy: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    section = policy.get("project_outputs", {})
    if not isinstance(section, dict):
        raise TypeError("[project_outputs] must be a table")
    enabled = section.get("enabled", True)
    if not isinstance(enabled, bool):
        raise TypeError("project_outputs.enabled must be a boolean")
    outputs = section.get("outputs", {})
    if not isinstance(outputs, dict):
        raise TypeError("[project_outputs.outputs] must be a table")
    return enabled, outputs


def _roots_overlap(root: Path, first: Path, second: Path) -> bool:
    if first.is_relative_to(second) or second.is_relative_to(first):
        return True
    # Git paths preserve case even on filesystems where distinct spellings
    # can address the same directory. Check existing ancestors by identity.
    for directory, other in ((first, second), (second, first)):
        for ancestor in (other, *other.parents):
            if ancestor == root:
                break
            try:
                if directory.samefile(ancestor):
                    return True
            except FileNotFoundError:
                continue
    return False


def _require_disjoint_roots(
    root: Path, target: Path, name: str, outputs: dict[str, Any],
) -> None:
    for other_name, other in outputs.items():
        if other_name == name or not isinstance(other, dict) or not isinstance(other.get("root"), str):
            continue
        other_path = Path(other["root"])
        if other_path.is_absolute() or ".." in other_path.parts or other_path == Path("."):
            continue
        if _roots_overlap(root, target, root / other_path):
            raise ValueError(f"project output roots overlap: {name} and {other_name}")


def _config(root: Path, policy: dict[str, Any], name: str) -> dict[str, Any]:
    enabled, outputs = _outputs(policy)
    if not enabled:
        raise ValueError("project output retention is disabled by policy")
    item = outputs.get(name)
    if not isinstance(item, dict):
        raise TypeError(f"unknown project output policy: {name}")
    producer = item.get("producer")
    relative = item.get("root")
    keep = item.get("keep_generations", 1)
    if not isinstance(producer, str) or not producer or len(producer) > 128:
        raise ValueError("project output producer is required")
    if not isinstance(relative, str):
        raise TypeError("project output root is required")
    path = Path(relative)
    if path in {Path("."), Path("")} or path.parts[0] == ".ai-task":
        raise ValueError("project output root must be a project child outside .ai-task")
    target = _safe_path(root, path.as_posix())
    _require_disjoint_roots(root, target, name, outputs)
    if not isinstance(keep, int) or isinstance(keep, bool) or not 1 <= keep <= 100:
        raise ValueError("project output keep_generations must be 1..100")
    receipt_path = item.get("receipt_path")
    receipt_field = item.get("receipt_generation_field")
    if receipt_path is not None or receipt_field is not None:
        if not isinstance(receipt_path, str) or not isinstance(receipt_field, str) or not receipt_field:
            raise ValueError("declare both project output receipt_path and receipt_generation_field")
        receipt = Path(receipt_path)
        if receipt.parent != path or receipt.as_posix() != receipt_path or ".." in receipt.parts:
            raise ValueError("receipt_path must be an immediate child of the declared output root")
    return {
        "producer": producer, "root": path.as_posix(), "target": target, "keep": keep,
        "receipt_path": receipt_path, "receipt_field": receipt_field,
    }


def _generation_path(root: Path, config: dict[str, Any], relative: str) -> Path:
    target = _safe_path(root, relative)
    parent = Path(relative).parent.as_posix()
    if parent != config["root"] or Path(relative).name in {"", ".", ".."}:
        raise ValueError("project output generation must be an immediate child of its declared root")
    return target


def _directory_identity(info: os.stat_result) -> list[int]:
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("expected a local generation directory")
    return [info.st_dev, info.st_ino]


def _require_published_directory(target: Path, row: dict[str, Any]) -> None:
    identity = row.get("directory_identity")
    if identity is None:
        raise ValueError("unverified legacy publication; retain until the producer republishes it")
    if _directory_identity(require_local_metadata(target)) != identity:
        raise ValueError("published directory identity changed; retain replacement")


def publish_project_output(
    root: Path,
    policy: dict[str, Any],
    *,
    name: str,
    path: str,
    evidence: list[str] | None = None,
) -> dict[str, Any]:
    """Publish one producer generation before retention can own older copies."""
    require_legacy(root)
    config = _config(root, policy, name)
    target = _generation_path(root, config, path)
    info = require_local_metadata(target)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("publish a local generation directory, never a symlink")
    protected: list[str] = []
    for relative in evidence or []:
        candidate = _safe_path(root, relative)
        if not candidate.is_relative_to(target):
            raise ValueError("protected evidence must be inside the published generation")
        item_info = require_local_metadata(candidate)
        if stat.S_ISLNK(item_info.st_mode) or not (
            stat.S_ISREG(item_info.st_mode) or stat.S_ISDIR(item_info.st_mode)
        ):
            raise ValueError("protected evidence must be a local file or directory")
        protected.append(Path(relative).as_posix())
    registry = _registry(root)
    _require_disjoint_roots(root, config["target"], name, registry["outputs"])
    output = registry["outputs"].setdefault(
        name,
        {"producer": config["producer"], "root": config["root"], "generations": {}},
    )
    if not isinstance(output, dict) or not isinstance(output.get("generations"), dict):
        raise TypeError("unknown project output registry row")
    if output.get("producer") != config["producer"] or output.get("root") != config["root"]:
        raise ValueError("project output policy changed ownership; inspect before publishing")
    if path == config["receipt_path"]:
        raise ValueError("the companion receipt cannot also be a published generation")
    sequence = output.get("next_sequence", 1)
    if not isinstance(sequence, int) or isinstance(sequence, bool) or sequence < 1:
        raise TypeError("unknown project output publication sequence")
    identity = _directory_identity(info)
    if any(
        other_path != path and isinstance(other, dict) and other.get("directory_identity") == identity
        for other_path, other in output["generations"].items()
    ):
        raise ValueError("generation directory was already published under a different path")
    row = output["generations"].setdefault(path, {})
    if not isinstance(row, dict):
        raise TypeError("unknown project output generation metadata")
    row["published_at"] = now()
    row["sequence"] = sequence
    row["protected_evidence"] = sorted(set(protected))
    if _directory_identity(require_local_metadata(target)) != identity:
        raise ValueError("project output directory changed during publication")
    row["directory_identity"] = identity
    row.pop("cleanup", None)
    output["next_sequence"] = sequence + 1
    output["current_target"] = path
    output.pop("current_receipt", None)
    output["updated_at"] = now()
    _write_json_atomic(root / _REGISTRY, registry)
    return {"name": name, "current_target": path, "registered": len(output["generations"])}


def _read_companion_receipt(
    root: Path, config: dict[str, Any], generation: str, *, strict: bool = False,
) -> dict[str, Any]:
    relative = config["receipt_path"]
    target = _safe_path(root, relative)
    info = require_local_metadata(target)
    if info.st_nlink != 1:
        raise ValueError("companion receipt must have one filesystem owner")
    payload = read_local_regular_file(target, _MAX_RECEIPT_BYTES, expected=info)
    value = decode_evidence(payload) if strict else json.loads(payload)
    if not isinstance(value, dict) or value.get(config["receipt_field"]) != generation:
        raise ValueError("companion receipt does not name the current generation")
    return {
        "path": relative, "generation": generation, "bytes": len(payload),
        "sha256": hashlib.sha256(payload).hexdigest(), "identity": [info.st_dev, info.st_ino],
    }


def _require_current_generation(
    root: Path, config: dict[str, Any], output: dict[str, Any], path: str,
) -> None:
    if not isinstance(output, dict) or not isinstance(output.get("generations", {}), dict):
        raise TypeError("unknown project output registry metadata")
    if output.get("producer") != config["producer"] or output.get("root") != config["root"]:
        raise ValueError("policy and registry ownership disagree")
    if not isinstance(path, str) or output.get("current_target") != path:
        raise ValueError("receipt binding requires the current published generation")
    row = output.get("generations", {}).get(path)
    if not isinstance(row, dict):
        raise TypeError("no verified current generation registration")
    _require_published_directory(_generation_path(root, config, path), row)


def bind_project_output_receipt(
    root: Path, policy: dict[str, Any], *, name: str, path: str,
) -> dict[str, Any]:
    """Bind the producer's final, local companion bytes to the current publication."""
    require_legacy(root)
    config = _config(root, policy, name)
    if config["receipt_path"] is None:
        raise ValueError("declare an exact companion receipt before binding")
    registry = _registry(root)
    _require_disjoint_roots(root, config["target"], name, registry["outputs"])
    output = registry["outputs"].get(name, {})
    _require_current_generation(root, config, output, path)
    receipt = _read_companion_receipt(root, config, path)
    _require_current_generation(root, config, output, path)
    if output.get("current_receipt") != receipt:
        output["current_receipt"] = receipt
        _write_json_atomic(root / _REGISTRY, registry)
    return {"name": name, "current_target": path, "receipt": receipt["path"]}


def _audit_companion_receipt(
    root: Path, config: dict[str, Any], output: dict[str, Any], name: str,
    report: dict[str, Any], budget: dict[str, int], deadline: float,
) -> None:
    relative = config["receipt_path"]
    current = output.get("current_target")
    if relative is None or current is None:
        return
    if budget["remaining"] <= 0 or time.monotonic() >= deadline:
        report["complete"] = False
        return
    budget["remaining"] -= 1
    item = {"name": name, "path": relative}
    try:
        _require_current_generation(root, config, output, current)
        observed = _read_companion_receipt(root, config, current)
        _require_current_generation(root, config, output, current)
        item["bytes"] = observed["bytes"]
    except (OSError, ValueError, TypeError) as exc:
        reason = str(exc)
    else:
        if output.get("current_receipt") == observed:
            report["known_bytes"] += observed["bytes"]
            report["protected"].append({**item, "reason": "bound current producer receipt"})
            return
        reason = "companion receipt changed or has no current binding"
    report["unknown_lower_bound_bytes"] += item.get("bytes", 0)
    report["unknown"].append({
        **item, "reason": reason,
        "next_action": "inspect the current generation and bind the producer's final receipt again",
    })


def _scan_tree(
    root: Path,
    target: Path,
    *,
    budget: dict[str, int],
    deadline: float,
) -> dict[str, Any]:
    result = {"entries": 0, "files": 0, "bytes": 0, "complete": True, "barrier": None}
    pending = [target]
    while pending:
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            result["complete"] = False
            break
        current = pending.pop()
        budget["remaining"] -= 1
        result["entries"] += 1
        try:
            info = require_local_metadata(current)
            if stat.S_ISLNK(info.st_mode):
                result.update(complete=False, barrier="symlink retained without traversal")
                continue
            if stat.S_ISREG(info.st_mode):
                result["files"] += 1
                result["bytes"] += info.st_size
                continue
            if not stat.S_ISDIR(info.st_mode):
                result.update(complete=False, barrier="special object retained without traversal")
                continue
            with os.scandir(current) as entries:
                for entry in entries:
                    if (
                        budget["remaining"] <= len(pending)
                        or time.monotonic() >= deadline
                    ):
                        result["complete"] = False
                        break
                    pending.append(Path(entry.path))
        except (OSError, ValueError) as exc:
            result.update(complete=False, barrier=str(exc))
    return result


def _protected_generation_reason(current: bool, evidence: list[Any]) -> str:
    if current:
        return "current manifest target"
    if evidence:
        return "protected evidence"
    return "generation retention"


def project_output_audit(
    root: Path,
    policy: dict[str, Any],
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
) -> dict[str, Any]:
    if (
        not 1 <= max_entries <= 100000
        or not math.isfinite(max_seconds)
        or not 0 < max_seconds <= 30
    ):
        raise ValueError("project output audit bounds: 1..100000 entries and 0..30 seconds")
    deadline = time.monotonic() + max_seconds
    budget = {"remaining": max_entries}
    enabled, configured = _outputs(policy)
    registry = _registry(root)
    report: dict[str, Any] = {
        "enabled": enabled,
        "configured": len(configured),
        "registered_generations": 0,
        "eligible": [],
        "protected": [],
        "pending_measurement": [],
        "unknown": [],
        "known_bytes": 0,
        "unknown_lower_bound_bytes": 0,
        "complete": True,
        "lower_bound": False,
        "entries_scanned": 0,
        "next_action": "declare producer ownership or run `ai-task project-outputs maintain`",
    }
    if not enabled:
        report["next_action"] = "enable [project_outputs] after choosing project ownership"
        return report
    for name in sorted(configured):
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            report["complete"] = False
            break
        try:
            config = _config(root, policy, name)
            _require_disjoint_roots(root, config["target"], name, registry["outputs"])
        except (OSError, ValueError, TypeError) as exc:
            report["unknown"].append({"name": name, "reason": str(exc)})
            report["complete"] = False
            continue
        output = registry["outputs"].get(name, {})
        if not isinstance(output, dict) or not isinstance(output.get("generations", {}), dict):
            report["unknown"].append({"name": name, "reason": "unknown registry metadata"})
            report["complete"] = False
            continue
        if output and (output.get("producer") != config["producer"] or output.get("root") != config["root"]):
            report["unknown"].append({"name": name, "reason": "policy and registry ownership disagree"})
            report["complete"] = False
            continue
        generations = output.get("generations", {})
        current = output.get("current_target")
        ordered = sorted(
            generations,
            key=lambda path: (
                generations[path].get("sequence", 0),
                str(generations[path].get("published_at", "")),
                path,
            )
            if isinstance(generations[path], dict)
            else (0, "", path),
            reverse=True,
        )
        kept = set(ordered[: config["keep"]])
        for path in ordered:
            if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                report["complete"] = False
                break
            budget["remaining"] -= 1
            row = generations[path]
            report["registered_generations"] += 1
            if not isinstance(row, dict) or not isinstance(row.get("protected_evidence", []), list):
                report["unknown"].append({"name": name, "path": path, "reason": "unknown generation metadata"})
                report["complete"] = False
                continue
            evidence = row.get("protected_evidence", [])
            protected = path == current or path in kept or bool(evidence)
            try:
                target = _generation_path(root, config, path)
                if not target.exists() and not target.is_symlink():
                    scan = {"entries": 0, "bytes": 0, "complete": True, "barrier": None}
                    missing = True
                else:
                    _require_published_directory(target, row)
                    scan = _scan_tree(root, target, budget=budget, deadline=deadline)
                    _require_published_directory(target, row)
                    missing = False
            except (OSError, ValueError) as exc:
                scan = {"entries": 0, "bytes": 0, "complete": False, "barrier": str(exc)}
                missing = False
            report["known_bytes"] += int(scan["bytes"])
            item = {"name": name, "path": path, "bytes": scan["bytes"]}
            if missing:
                item["reason"] = (
                    "protected generation path is missing; retain its registration" if protected
                    else "registered generation is missing; reconcile metadata"
                )
                report["protected" if protected else "eligible"].append(item)
            elif not scan["complete"]:
                report["complete"] = False
                item["bytes_complete"] = False
                if scan["barrier"]:
                    item["reason"] = scan["barrier"]
                    report["unknown"].append(item)
                elif protected:
                    item["reason"] = _protected_generation_reason(path == current, evidence)
                    report["protected"].append(item)
                else:
                    item["reason"] = "bounded scan incomplete"
                    report["pending_measurement"].append(item)
            elif protected:
                item["reason"] = _protected_generation_reason(path == current, evidence)
                report["protected"].append(item)
            else:
                report["eligible"].append(item)
        _audit_companion_receipt(root, config, output, name, report, budget, deadline)
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            report["complete"] = False
            continue
        output_root = config["target"]
        if output_root.exists() or output_root.is_symlink():
            try:
                root_info = require_local_metadata(output_root)
                if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
                    report["unknown"].append(
                        {
                            "name": name,
                            "path": config["root"],
                            "reason": "declared output root is a symlink or unsupported object",
                        }
                    )
                    report["complete"] = False
                    continue
                registered = set(generations)
                with os.scandir(output_root) as entries:
                    for entry in entries:
                        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
                            report["complete"] = False
                            break
                        budget["remaining"] -= 1
                        relative = Path(entry.path).relative_to(root).as_posix()
                        if relative in registered or (
                            current is not None and relative == config["receipt_path"]
                        ):
                            continue
                        scan = _scan_tree(root, Path(entry.path), budget=budget, deadline=deadline)
                        report["unknown_lower_bound_bytes"] += int(scan["bytes"])
                        report["unknown"].append(
                            {"name": name, "path": relative, "bytes": scan["bytes"],
                             "reason": "unregistered producer output retained"}
                        )
                        if not scan["complete"]:
                            report["complete"] = False
            except (OSError, ValueError) as exc:
                report["unknown"].append({"name": name, "path": config["root"], "reason": str(exc)})
                report["complete"] = False
    report["entries_scanned"] = max_entries - budget["remaining"]
    report["lower_bound"] = not report["complete"]
    if report["unknown"]:
        report["next_action"] = "inspect unknown output and hand unregistered producer growth to Product"
    return report


def maintain_project_outputs(
    root: Path,
    policy: dict[str, Any],
    *,
    max_entries: int = 10000,
    max_seconds: float = 3,
    max_generations: int = 1,
) -> dict[str, Any]:
    require_legacy(root)
    if not 1 <= max_generations <= 100:
        raise ValueError("project output max-generations must be 1..100")
    from ai_task.state_files import require_safe_state_ownership

    require_safe_state_ownership(root, action="project output cleanup")
    started = time.monotonic()
    audit = project_output_audit(
        root, policy, max_entries=max_entries, max_seconds=max_seconds
    )
    deadline = time.monotonic() + max(0.0, max_seconds - (time.monotonic() - started))
    budget = {"remaining": max(0, max_entries - audit["entries_scanned"])}
    registry = _registry(root)
    removed: list[str] = []
    partial: list[str] = []
    blocked: list[dict[str, str]] = []
    freed = {"files": 0, "bytes": 0}
    for candidate in audit["eligible"][:max_generations]:
        name, path = candidate["name"], candidate["path"]
        config = _config(root, policy, name)
        _require_disjoint_roots(root, config["target"], name, registry["outputs"])
        output = registry["outputs"][name]
        row = output["generations"].get(path)
        if not isinstance(row, dict):
            continue
        if output.get("current_target") == path or row.get("protected_evidence"):
            raise ValueError("project output protection changed; rerun audit")
        target = _generation_path(root, config, path)
        complete = True
        if target.exists() or target.is_symlink():
            _require_published_directory(target, row)
            complete = _clean_temporary(
                root, target, deadline, budget, freed, row.setdefault("cleanup", {})
            )
        if complete:
            del output["generations"][path]
            removed.append(path)
        else:
            partial.append(path)
            cleanup = row["cleanup"]
            if cleanup.get("version") == 2 and cleanup.get("blocked"):
                blocked.append({"path": cleanup["blocked"][0], "generation": path,
                                "reason": "special object retained; generation cleanup stopped"})
        _write_json_atomic(root / _REGISTRY, registry)
        if budget["remaining"] <= 0 or time.monotonic() >= deadline:
            break
    return {
        "removed": removed,
        "partial": partial,
        "blocked": blocked,
        "freed": freed,
        "eligible_remaining": max(0, len(audit["eligible"]) - len(removed)),
        "next_eligible": next((row["path"] for row in audit["eligible"]
                               if row["path"] not in removed and row["path"] not in partial), None),
        "unknown": audit["unknown"][:20],
        "complete": audit["complete"] and not partial,
        "next_action": audit["next_action"],
    }


def project_outputs_cmd_v2(project: Project, args: Any) -> None:
    from ai_task.issuance import read_issue_config, read_issue_policy
    from ai_task.publication import publish

    def policy(_state: dict) -> dict:
        root = project.root
        selected = args.policy or read_issue_config(root).get("default_policy", "default")
        settings, identity = read_issue_policy(root, selected, detect_stacks=False)
        config = _config(root, settings, args.name)
        reproducible = settings["project_outputs"]["outputs"][args.name].get("reproducible", False)
        if type(reproducible) is not bool:
            raise LifecycleError("expected boolean output reproducibility policy")
        target = _generation_path(root, config, args.path)
        if config["root"].split("/")[0].casefold() == ".ai-task":
            raise LifecycleError("protected output root")
        companion = None
        if config["receipt_path"]:
            companion = _read_companion_receipt(root, config, args.path, strict=True)
        protected = []
        for entry in args.evidence:
            item = _safe_path(root, entry)
            if not item.is_relative_to(target):
                raise LifecycleError("evidence outside output generation")
            protected.append(item.relative_to(target).as_posix())
        return {
            "kind": "project-output", "name": args.name, "policy": selected, "policy_hash": identity[1],
            "producer": config["producer"], "root": config["root"], "keep": config["keep"],
            **({"reproducible": True} if reproducible else {}),
            "receipt_field": config["receipt_field"], "companion": companion,
            "protected_evidence": sorted(set(protected)),
        }

    if args.project_output_action != "publish":
        raise LifecycleError("v2 only supports output publication")
    print(json.dumps(publish(project, args, policy)))


def project_output_command(args: Any) -> None:
    root = selected_root(args.repo)
    require_initialized(root)
    from ai_task.policy import read_policy

    policy = read_policy(root, getattr(args, "policy", None))
    try:
        action = args.project_output_action
        if action == "audit":
            print(json.dumps(project_output_audit(
                root, policy, max_entries=args.max_entries, max_seconds=args.max_seconds
            ), indent=2))
            return
        with _state_lock(root):
            if action == "publish":
                print(json.dumps(publish_project_output(
                    root, policy, name=args.name, path=args.path, evidence=args.evidence
                ), indent=2))
                return
            if action == "bind-receipt":
                print(json.dumps(bind_project_output_receipt(
                    root, policy, name=args.name, path=args.path,
                ), indent=2))
                return
            print(json.dumps(maintain_project_outputs(
                root, policy, max_entries=args.max_entries,
                max_seconds=args.max_seconds, max_generations=args.max_generations,
            ), indent=2))
    except (OSError, ValueError, TypeError, KeyError) as exc:
        die(f"project output operation refused: {exc}")
