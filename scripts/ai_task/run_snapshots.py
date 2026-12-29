"""Content-addressed run input snapshots backed by private Git tree refs."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from ai_task.local_storage import read_local_regular_file, require_local_git
from ai_task.project_mode import require_legacy, require_workflow_writer
from ai_task.state import _write_json_atomic

_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
_MAX_INPUT_BYTES = 64 * 1024 * 1024
_OID_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def _git(
    cwd: Path,
    *args: str,
    data: bytes | None = None,
    index: Path | None = None,
    timeout: float = 30,
) -> bytes:
    env = os.environ.copy()
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    completed = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        input=data,
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if completed.returncode:
        raise ValueError(
            (completed.stderr or completed.stdout).decode(errors="replace").strip()
            or "Git snapshot command failed"
        )
    return completed.stdout


def _safe_relative(value: str) -> Path:
    path = Path(value)
    if (
        not value
        or path.is_absolute()
        or ".." in path.parts
        or ".git" in path.parts
        or path.as_posix() != value
    ):
        raise ValueError(f"unsafe snapshot path: {value!r}")
    return path


def _manifest_relative(run_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", run_id):
        raise ValueError("invalid snapshot run id")
    return f".ai-task/runs/{run_id}/input-snapshot.json"


def _snapshot_ref(run_id: str) -> str:
    _manifest_relative(run_id)
    return f"refs/ai-task/snapshots/{run_id}/scope-pre"


def publish_run_snapshot(
    root: Path,
    run_id: str,
    entries: list[dict[str, Any]],
    *,
    cwd: Path | None = None,
) -> dict[str, Any]:
    """Publish one immutable manifest and per-run ref for existing Git blobs."""
    require_workflow_writer(root)
    cwd = cwd or root
    require_local_git(root, checkout=cwd if cwd != root else None)
    normalized = sorted(entries, key=lambda item: str(item.get("path", "")))
    if len(normalized) > 10000:
        raise ValueError("snapshot entry count exceeds 10000")
    seen: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="run-snapshot-") as temporary:
        index = Path(temporary) / "index"
        _git(cwd, "read-tree", "--empty", index=index)
        for item in normalized:
            path = str(item.get("path", ""))
            _safe_relative(path)
            if path in seen:
                raise ValueError("duplicate snapshot path")
            seen.add(path)
            blob = str(item.get("blob", ""))
            mode = str(item.get("mode", ""))
            size = item.get("size")
            if (
                not _OID_RE.fullmatch(blob)
                or mode not in {"100644", "100755"}
                or not isinstance(size, int)
                or size < 0
                or size > _MAX_INPUT_BYTES
            ):
                raise ValueError("invalid snapshot entry")
            if _git(cwd, "cat-file", "-t", blob).strip() != b"blob":
                raise ValueError("snapshot blob is missing")
            if int(_git(cwd, "cat-file", "-s", blob).strip()) != size:
                raise ValueError("snapshot blob size changed")
            _git(
                cwd,
                "update-index",
                "--add",
                "--cacheinfo",
                mode,
                blob,
                path,
                index=index,
            )
        tree = _git(cwd, "write-tree", index=index).decode().strip()
    ref = _snapshot_ref(run_id)
    existing = subprocess.run(
        ["git", "rev-parse", "--verify", ref],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if existing.returncode == 0:
        if existing.stdout.strip() != tree:
            raise ValueError("run snapshot ref already points at different input")
    else:
        _git(cwd, "update-ref", ref, tree, "")
    manifest = {
        "version": 1,
        "run_id": run_id,
        "kind": "scope-pre",
        "ref": ref,
        "tree": tree,
        "logical_bytes": sum(int(item["size"]) for item in normalized),
        "entries": normalized,
    }
    path = root / _manifest_relative(run_id)
    _write_json_atomic(path, manifest)
    return manifest


def capture_run_snapshot(
    root: Path, run_id: str, run_cwd: Path, files: list[str]
) -> dict[str, Any]:
    """Hash configured launch inputs once and publish a reconstructable tree."""
    require_workflow_writer(root)
    entries: list[dict[str, Any]] = []
    for relative in files:
        path = run_cwd / _safe_relative(relative)
        if not path.is_file() or path.is_symlink():
            continue
        before = path.stat()
        if before.st_size > _MAX_INPUT_BYTES:
            raise ValueError("snapshot input exceeds 64 MiB bound")
        content = path.read_bytes()
        after = path.stat()
        if (
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
        ):
            raise ValueError("snapshot input changed while reading")
        blob = _git(
            run_cwd,
            "hash-object",
            "-w",
            "--no-filters",
            "--stdin",
            data=content,
        ).decode().strip()
        entries.append(
            {
                "path": relative,
                "blob": blob,
                "mode": "100755" if before.st_mode & stat.S_IXUSR else "100644",
                "size": len(content),
            }
        )
    return publish_run_snapshot(root, run_id, entries, cwd=run_cwd)


def _manifest_path(root: Path, relative: str) -> Path:
    rel = _safe_relative(relative)
    path = root / rel
    if not rel.is_relative_to(Path(".ai-task/runs")) or path.is_symlink():
        raise ValueError("snapshot manifest must belong to a run")
    return path


def load_run_snapshot(
    root: Path, manifest_relative: str, *, validate_git: bool = True, deadline: float | None = None,
) -> dict[str, Any]:
    path = _manifest_path(root, manifest_relative)
    value = json.loads(read_local_regular_file(path, _MAX_MANIFEST_BYTES))
    if (
        not isinstance(value, dict)
        or value.get("version") != 1
        or value.get("kind") != "scope-pre"
        or value.get("ref") != _snapshot_ref(str(value.get("run_id", "")))
        or not _OID_RE.fullmatch(str(value.get("tree", "")))
        or not isinstance(value.get("entries"), list)
    ):
        raise ValueError("unknown run snapshot manifest")
    expected_path = _manifest_relative(str(value["run_id"]))
    if manifest_relative != expected_path:
        raise ValueError("snapshot manifest path and owner disagree")
    entries = value["entries"]
    if not all(isinstance(item, dict) for item in entries):
        raise ValueError("invalid snapshot entry")
    if entries != sorted(entries, key=lambda item: str(item.get("path", ""))):
        raise ValueError("snapshot entries are not canonical")
    seen: set[str] = set()
    logical = 0
    for item in entries:
        name = str(item.get("path", ""))
        _safe_relative(name)
        if name in seen:
            raise ValueError("duplicate snapshot path")
        seen.add(name)
        if (
            not _OID_RE.fullmatch(str(item.get("blob", "")))
            or item.get("mode") not in {"100644", "100755"}
            or not isinstance(item.get("size"), int)
            or not 0 <= item["size"] <= _MAX_INPUT_BYTES
        ):
            raise ValueError("invalid snapshot entry")
        logical += item["size"]
    if value.get("logical_bytes") != logical:
        raise ValueError("snapshot logical byte total changed")
    if validate_git:
        require_local_git(root, deadline=deadline)

        def git(*args: str) -> bytes:
            seconds = 30 if deadline is None else min(30, deadline - time.monotonic())
            if seconds <= 0:
                raise TimeoutError("snapshot validation deadline reached")
            return _git(root, *args, timeout=seconds)

        if git("rev-parse", "--verify", value["ref"]).decode().strip() != value["tree"]:
            raise ValueError("snapshot ref does not match manifest")
        listed: dict[str, tuple[str, str]] = {}
        for raw in git("ls-tree", "-r", "-z", value["tree"]).split(b"\0"):
            if not raw:
                continue
            meta, name = raw.split(b"\t", 1)
            mode, kind, oid = meta.split()
            if kind != b"blob":
                raise ValueError("snapshot tree contains a non-blob")
            listed[os.fsdecode(name)] = (mode.decode(), oid.decode())
        expected = {
            str(item["path"]): (str(item["mode"]), str(item["blob"]))
            for item in entries
        }
        if listed != expected:
            raise ValueError("snapshot tree does not match manifest")
        checked: set[str] = set()
        for item in entries:
            blob = str(item["blob"])
            if blob in checked:
                continue
            checked.add(blob)
            if int(git("cat-file", "-s", blob).strip()) != item["size"]:
                raise ValueError("snapshot blob size does not match manifest")
    return value


def read_run_snapshot_file(root: Path, manifest_relative: str, relative: str) -> bytes:
    manifest = load_run_snapshot(root, manifest_relative)
    item = next(
        (entry for entry in manifest["entries"] if entry["path"] == relative), None
    )
    if item is None:
        return b""
    return _git(root, "cat-file", "blob", item["blob"])


def restore_run_snapshot(
    root: Path, manifest_relative: str, destination: Path
) -> dict[str, Any]:
    require_legacy(root)
    manifest = load_run_snapshot(root, manifest_relative)
    if destination.exists() or destination.is_symlink():
        raise ValueError("snapshot restore destination already exists")
    destination.mkdir(parents=True)
    for item in manifest["entries"]:
        path = destination / _safe_relative(item["path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(_git(root, "cat-file", "blob", item["blob"]))
        path.chmod(0o755 if item["mode"] == "100755" else 0o644)
    return manifest


def delete_run_snapshot_ref(root: Path, run_id: str) -> None:
    """Delete only this run's ref; shared blobs remain pinned by other refs."""
    require_legacy(root)
    ref = _snapshot_ref(run_id)
    current = subprocess.run(
        ["git", "rev-parse", "--verify", ref],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if current.returncode == 0:
        _git(root, "update-ref", "-d", ref, current.stdout.strip())


def snapshot_usage(
    root: Path,
    state: dict[str, Any],
    *,
    max_entries: int,
    deadline: float,
) -> dict[str, Any]:
    """Bounded manifest-only usage: logical, unique and repeated input bytes."""
    if not 1 <= max_entries <= 100000 or not math.isfinite(deadline):
        raise ValueError("invalid snapshot usage bound")
    result: dict[str, Any] = {
        "snapshots": 0,
        "files": 0,
        "unique_files": 0,
        "duplicate_files": 0,
        "logical_bytes": 0,
        "unique_bytes": 0,
        "duplicate_bytes": 0,
        "complete": True,
        "scope": "known run input manifests; Git object storage reported repo-wide",
    }
    seen: dict[str, int] = {}
    steps = 0
    for run_id, run in sorted(state.get("runs", {}).items()):
        if time.monotonic() >= deadline or steps >= max_entries:
            result["complete"] = False
            break
        guard = run.get("scope_guard") if isinstance(run, dict) else None
        manifest_rel = guard.get("snapshot_manifest") if isinstance(guard, dict) else None
        if not isinstance(manifest_rel, str):
            continue
        steps += 1
        if manifest_rel != _manifest_relative(run_id):
            result["complete"] = False
            result.setdefault("retained", []).append(
                {"run_id": run_id, "reason": "snapshot manifest owner mismatch"}
            )
            continue
        try:
            manifest = load_run_snapshot(root, manifest_rel, validate_git=False)
        except (ValueError, OSError, TypeError, json.JSONDecodeError) as exc:
            result["complete"] = False
            result.setdefault("retained", []).append(
                {"run_id": run_id, "reason": str(exc)}
            )
            continue
        result["snapshots"] += 1
        for item in manifest["entries"]:
            if time.monotonic() >= deadline or steps >= max_entries:
                result["complete"] = False
                break
            steps += 1
            size = int(item["size"])
            result["files"] += 1
            result["logical_bytes"] += size
            if item["blob"] in seen:
                result["duplicate_files"] += 1
                result["duplicate_bytes"] += size
            else:
                seen[item["blob"]] = size
                result["unique_files"] += 1
                result["unique_bytes"] += size
        if not result["complete"]:
            break
    if time.monotonic() < deadline:
        try:
            raw = _git(root, "count-objects", "-v", timeout=max(0.001, deadline - time.monotonic())).decode()
            values = {}
            for line in raw.splitlines():
                key, _, value = line.partition(": ")
                if value.isdigit():
                    values[key] = int(value)
            result["git_object_store_bytes"] = 1024 * sum(
                values.get(key, 0) for key in ("size", "size-pack", "size-garbage")
            )
        except (ValueError, OSError, subprocess.SubprocessError):
            result["git_object_store_bytes"] = None
    else:
        result["git_object_store_bytes"] = None
    result["remaining_unique_evidence_bytes"] = result["unique_bytes"]
    result["entries"] = steps
    return result
