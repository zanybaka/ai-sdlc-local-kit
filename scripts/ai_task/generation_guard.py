"""Recheck producer authority without reading a whole generation or run history."""

from __future__ import annotations

import datetime as dt
import hashlib
import unicodedata
from pathlib import Path

from ai_task.artifacts import _timestamp
from ai_task.generation_pages import evidence
from ai_task.issuance import read_issue_config, read_issue_policy
from ai_task.local_storage import (
    decode_evidence,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.project_mode import LifecycleError, _private
from ai_task.project_outputs import _config, _generation_path, _read_companion_receipt
from ai_task.publication import _id, _relative, _validate_publication
from ai_task.resource_journal import Journal, canonical_json


def _published(store: Journal, row: dict, head: dict | None, *, superseded: bool) -> dict:
    project = store.project
    op = store.find_operation(row["resource_id"], "publish", 1)
    if not op or op["phase"] != "confirmed":
        raise LifecycleError("unconfirmed generation")
    _validate_publication(project, row, op, head, superseded=superseded)
    proof = row["identity"]
    oid = op["operation_id"]
    manifest = oid + ".manifest.json"
    receipt = project.directory / (oid + ".receipt.json")
    saved = decode_evidence(read_local_regular_file(receipt, 65536, expected=_private(receipt)))
    expected = {
        "project": project.project_id, "epoch": project.epoch, "operation_id": oid,
        "resource_id": row["resource_id"], "producer": row["producer"], "attempt": row["attempt"],
        "path": row["path"], "generation": row["generation"], "manifest": manifest,
        "intent": hashlib.sha256(canonical_json(op["preconditions"])).hexdigest(),
    }
    if (canonical_json(saved) != canonical_json(proof)
            or canonical_json(expected) != canonical_json({k: saved[k] for k in expected})
            or saved.get("pages") is None
            or canonical_json(evidence(project.directory, manifest, saved["pages"])) != canonical_json(saved["pages"])):
        raise LifecycleError("generation receipt or manifest changed")
    target = project.root / _relative(row["path"])
    owner = row["policy"]
    if (owner["kind"] != row["kind"] or owner["producer"] != row["producer"]
            or target.parent.resolve() != target.parent
            or _id(require_local_metadata(target.parent)) != owner["parent"]):
        raise LifecycleError("generation owner or parent changed")
    return op


def _keep_ignored(settings: dict, row: dict) -> None:
    keep = settings.get("cleanup", {}).get("keep_ignored", [])
    if not isinstance(keep, list):
        raise LifecycleError("invalid keep_ignored declaration")
    target = Path(unicodedata.normalize("NFD", row["path"]).casefold())
    for item in keep:
        if not isinstance(item, str) or not item or "\0" in item:
            raise LifecycleError("invalid keep_ignored path")
        path = Path(unicodedata.normalize("NFD", item).casefold())
        if (path.is_absolute() or ".." in path.parts or path.is_relative_to(target)
                or target.is_relative_to(path)):
            raise LifecycleError("generation covered by keep_ignored")


def _output(store: Journal, row: dict) -> None:
    root = store.project.root
    owner = row["policy"]
    name = owner["name"]
    if read_issue_config(root).get("default_policy", "default") != owner["policy"]:
        raise LifecycleError("output policy differs from active default")
    settings, identity = read_issue_policy(root, owner["policy"], detect_stacks=False)
    _keep_ignored(settings, row)
    config = _config(root, settings, name)
    declared = settings["project_outputs"]["outputs"][name]
    if (declared.get("reproducible") is not True or owner["policy_hash"] != identity[1]
            or declared.get("keep_generations") != owner["keep"] or owner["protected_evidence"] != []
            or owner["root"] != config["root"] or owner["producer"] != config["producer"]
            or owner["receipt_field"] != config["receipt_field"]):
        raise LifecycleError("generation protected or output policy changed")
    _generation_path(root, config, row["path"])
    head = store.output_head(name)
    if not head or not head["current"] or head["pending"]:
        raise LifecycleError("no settled current output")
    _published(store, row, head, superseded=True)
    # Follow the publisher's previous links. Generation numbers can have gaps.
    current = head["current"]
    newer = None
    for i in range(config["keep"]):
        if not current or current == row["resource_id"]:
            raise LifecycleError("generation retention")
        kept = store.resource(current)
        if (kept["kind"] != "project-output" or kept["policy"]["name"] != name
                or kept["generation"] <= row["generation"] or (newer is not None and kept["generation"] >= newer)):
            raise LifecycleError("conflicting output generation chain")
        op = _published(store, kept, head, superseded=i > 0)
        path = _generation_path(root, config, kept["path"])
        if _id(require_local_metadata(path)) != kept["identity"]["directory"]:
            raise LifecycleError("retained generation changed")
        if i == 0:
            companion = (_read_companion_receipt(root, config, kept["path"], strict=True)
                         if config["receipt_path"] else None)
            if canonical_json(companion) != canonical_json(kept["policy"]["companion"]):
                raise LifecycleError("current output companion changed")
        current = op["preconditions"]["previous"]
        newer = kept["generation"]


def check_retention(store: Journal, row: dict) -> None:
    """Additional run, acceptance, pin and local veto checks belong to the coordinator."""
    try:
        owner = row["policy"]
        if owner.get("reproducible") is not True:
            raise LifecycleError("generation not explicitly reproducible")
        if row["kind"] == "project-output":
            _output(store, row)
        elif row["kind"] == "artifact":
            root = store.project.root
            settings, _ = read_issue_policy(root, read_issue_config(root).get("default_policy", "default"), detect_stacks=False)
            _keep_ignored(settings, row)
            base = Path(".ai-task/runs") / owner["run_id"] / "tmp"
            path = _relative(row["path"])
            if (owner["run_id"] != row["producer"] or not path.is_relative_to(base) or path == base
                    or owner["retention"] != "temporary" or settings["artifacts"]["retention_enabled"] is not True
                    or _timestamp(owner["expires_at"]) > dt.datetime.now(dt.timezone.utc)):
                raise LifecycleError("temporary generation protected or unexpired")
            _published(store, row, None, superseded=False)
        else:
            raise LifecycleError("not a registered generation")
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        raise LifecycleError("generation policy or evidence unavailable") from exc
