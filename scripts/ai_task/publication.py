"""Publish an explicitly declared tree to an unused path. Never remove a partial copy."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import stat
import sys
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from ai_task import generation_pages
from ai_task.local_storage import (
    _DATALESS,
    _check_evidence_shape,
    decode_evidence,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    Project,
    _private,
    present,
)
from ai_task.resource_journal import Journal, validate_step
from ai_task.resource_journal import canonical_json as _json
from ai_task.worktree_lock import worktree_maintenance_lock
from ai_task.writer_barrier import require_writers_open, writer_session


def _relative(value: str) -> Path:
    path = Path(value)
    if (not path.parts or path.is_absolute() or path.as_posix() != value or "\0" in value
            or ".." in path.parts or ".git" in value.casefold().split("/")):
        raise LifecycleError("noncanonical publication path")
    return path


def _manifest(root: Path, args: Any) -> dict:
    if not all((args.source, args.manifest, args.attempt, args.generation)):
        raise LifecycleError("v2 requires --source, --manifest, --attempt and --generation")
    source, manifest, target = map(_relative, (args.source, args.manifest, args.path))
    if any(unicodedata.normalize("NFD", part).casefold().startswith(".ai-task-stage-")
           for path in (source, manifest, target) for part in path.parts):
        raise LifecycleError("reserved publication staging path")
    if (source.parts[0].casefold() == ".ai-task" or manifest.parts[0].casefold() == ".ai-task"
            or target.is_relative_to(source) or source.is_relative_to(target)):
        raise LifecycleError("use a separate producer directory outside coordinator storage")
    path = root / manifest
    if path.resolve() != path or require_local_metadata(path).st_nlink != 1:
        raise LifecycleError("aliased producer manifest")
    files = decode_evidence(read_local_regular_file(path, WORKTREE_PASS_BYTES))
    aliases = set()
    for name, digest in files.items():
        key = unicodedata.normalize("NFD", _relative(name).as_posix()).casefold()
        if key in aliases or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise LifecycleError("ambiguous path or invalid SHA-256")
        aliases.add(key)
    if not files:
        raise LifecycleError("empty publication manifest")
    return files


def _id(info: os.stat_result) -> list:
    return [info.st_dev, info.st_ino, info.st_mode, getattr(info, "st_birthtime", None)]


@contextmanager
def _directory(root: Path, path: Path) -> Iterator[int]:
    """Pin each component. A renamed parent never redirects an open descriptor."""
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(root, flags)
    try:
        device = os.fstat(fd).st_dev
        for part in path.relative_to(root).parts:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            if info.st_dev != device or getattr(info, "st_flags", 0) & _DATALESS:
                raise LifecycleError("unsupported publication volume or placeholder")
        before = _id(os.fstat(fd))
        yield fd
        if path.resolve() != path or _id(require_local_metadata(path)) != before:
            raise LifecycleError("publication directory changed")
    finally:
        os.close(fd)


def _file(fd: int, name: str, info: os.stat_result, dest: int | None, expected: str) -> list:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o7000:
        raise LifecycleError("publication requires unaliased regular files")
    source = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    digest = hashlib.sha256()
    with os.fdopen(source, "rb") as stream:
        if _id(os.fstat(source)) != _id(info):
            raise LifecycleError("source changed before read")
        writer = None
        if dest is not None:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            writer = os.fdopen(os.open(name, flags, 0o700 if info.st_mode & 0o111 else 0o600, dir_fd=dest), "wb")
        try:
            remaining = info.st_size
            while remaining:
                chunk = stream.read(min(remaining, 1024 * 1024))
                if not chunk:
                    raise LifecycleError("short publication read")
                digest.update(chunk)
                if writer:
                    writer.write(chunk)
                remaining -= len(chunk)
            if digest.hexdigest() != expected or stream.read(1) or os.fstat(source).st_ctime_ns != info.st_ctime_ns:
                raise LifecycleError("content differs from producer manifest")
            if writer:
                writer.flush()
                os.fsync(writer.fileno())
                info = os.fstat(writer.fileno())
        finally:
            if writer:
                writer.close()
    return [*_id(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns, expected]


def _tree(fd: int, files: dict, dest: int | None = None) -> dict:
    """Compare every directory, including empty and undeclared children, with the input."""
    directories = {p.as_posix() for key in files for p in Path(key).parents}
    observed = {}

    def visit(src: int, dst: int | None, parent: Path) -> None:
        before = os.fstat(src)
        for name in sorted(os.listdir(src)):
            relative = parent / name
            key = relative.as_posix()
            info = os.stat(name, dir_fd=src, follow_symlinks=False)
            if info.st_dev != before.st_dev or getattr(info, "st_flags", 0) & _DATALESS:
                raise LifecycleError("unsupported publication entry")
            if key in files:
                observed[key] = _file(src, name, info, dst, files[key])
            elif key in directories and stat.S_ISDIR(info.st_mode):
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                child = os.open(name, flags, dir_fd=src)
                copy = None
                try:
                    if _id(os.fstat(child)) != _id(info):
                        raise LifecycleError("substituted publication directory")
                    if dst is not None:
                        os.mkdir(name, 0o700, dir_fd=dst)
                        copy = os.open(name, flags, dir_fd=dst)
                    observed[key] = _id(os.fstat(child if copy is None else copy))
                    visit(child, copy, relative)
                finally:
                    os.close(child)
                    if copy is not None:
                        os.close(copy)
            else:
                raise LifecycleError("undeclared or unsupported publication entry")
        if os.fstat(src).st_ctime_ns != before.st_ctime_ns:
            raise LifecycleError("directory changed during publication")
        if dst is not None:
            os.fsync(dst)

    visit(fd, dest, Path("."))
    if not files.keys() <= observed.keys():
        raise LifecycleError("incomplete publication tree")
    return observed


def _rename_primitive() -> tuple[Callable, int]:
    # sys/stdio.h RENAME_EXCL (Darwin) and linux/fs.h RENAME_NOREPLACE.
    function, flag = ("renameatx_np", 4) if sys.platform == "darwin" else ("renameat2", 1)
    rename = getattr(ctypes.CDLL(None, use_errno=True), function, None)
    if rename is None:
        raise LifecycleError("exclusive rename unavailable")
    return rename, flag


def _rename_exclusive(parent: int, source: str, target: str) -> None:
    rename, flag = _rename_primitive()
    if rename(parent, os.fsencode(source), parent, os.fsencode(target), flag) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    os.fsync(parent)


def _publish_bytes(project: Project, path: Path, data: bytes, *, retry: int = 0) -> None:
    with _directory(project.root, project.directory) as parent:
        temporary = path.name + (f".{retry}.tmp" if retry else ".tmp")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        _rename_exclusive(parent, temporary, path.name)


def _proof(project: Project, row: dict, op: dict, identity: list, manifest: bytes) -> dict:
    return {
        "project": project.project_id, "epoch": op["epoch"], "operation_id": op["operation_id"],
        "resource_id": row["resource_id"], "producer": row["producer"], "attempt": row["attempt"],
        "path": row["path"], "generation": row["generation"], "directory": identity,
        "intent": hashlib.sha256(_json(op["preconditions"])).hexdigest(),
        "manifest": op["operation_id"] + ".manifest.json", "sha256": hashlib.sha256(manifest).hexdigest(),
    }


def _retained_files(raw: bytes, expected: str) -> dict:
    """Use one reader for the initial publication and each later current switch."""
    if len(raw) > WORKTREE_PASS_BYTES:
        raise LifecycleError("retained manifest exceeds byte limit")
    entries = decode_evidence(raw)
    files = {key: record[-1] for key, record in entries.items() if isinstance(record, list) and len(record) == 8}
    if not files or hashlib.sha256(_json(files)).hexdigest() != expected:
        raise LifecycleError("retained manifest differs from producer input")
    return files


def _check_manifest_shape(files: dict) -> None:
    # Each file will have eight scalar fields, each directory four. Include
    # directory names and punctuation inside strings in the reader's budget.
    projected = dict.fromkeys(files, (0,) * 8)
    for key in files:
        for directory in Path(key).parents:
            if directory != Path("."):
                projected[directory.as_posix()] = (0,) * 4
    _check_evidence_shape(_json(projected), 10000, None)


def _readback(project: Project, path: Path, files: dict, row: dict, op: dict) -> dict:
    with _directory(project.root, path) as fd:
        entries = _tree(fd, files)
        observed = _json(entries)
        proof = _proof(project, row, op, _id(os.fstat(fd)), observed)
    # The receipt binds exact manifest bytes. JSON object order in the
    # receipt itself carries no authority.
    manifest = project.directory / proof["manifest"]
    receipt = project.directory / (op["operation_id"] + ".receipt.json")
    saved = decode_evidence(read_local_regular_file(receipt, 65536, expected=_private(receipt)))
    if "pages" in saved:
        pages, index = generation_pages.pages(entries, proof["directory"])
        page_file = manifest.with_suffix(".pages")
        if read_local_regular_file(page_file, len(pages), expected=_private(page_file)) != pages:
            raise LifecycleError("generation pages differ from publication")
        proof["pages"] = generation_pages.evidence(project.directory, proof["manifest"], index)
    if (_json(saved) != _json(proof)
            or read_local_regular_file(manifest, len(observed), expected=_private(manifest)) != observed):
        raise LifecycleError("publication receipt or manifest conflict")
    _retained_files(observed, row["policy"]["sha256"])
    return proof


def _stage(project: Project, source: int, files: dict, row: dict, op: dict, stage: Path, parent: int) -> dict:
    dst = os.open(stage.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if _id(os.fstat(dst)) != _id(_private(stage, directory=True)):
            raise LifecycleError("staging directory changed")
        entries = _tree(source, files, dst)
        observed = _json(entries)
        proof = _proof(project, row, op, _id(os.fstat(dst)), observed)
    finally:
        os.close(dst)
    os.fsync(parent)
    pages, index = generation_pages.pages(entries, proof["directory"])
    _publish_bytes(project, project.directory / proof["manifest"], observed)
    _publish_bytes(project, (project.directory / proof["manifest"]).with_suffix(".pages"), pages)
    proof["pages"] = generation_pages.evidence(project.directory, proof["manifest"], index)
    _publish_bytes(project, project.directory / (op["operation_id"] + ".receipt.json"), _json(proof))
    return proof


def _validate_publication(
    project: Project, row: dict, op: dict, head: dict | None, *, superseded: bool = False,
) -> None:
    phase = op["phase"]
    conditions = op["preconditions"]
    previous = conditions.get("previous")
    output = row["kind"] == "project-output"
    if previous is not None and (not output or not isinstance(previous, str)
                                 or not re.fullmatch("[0-9a-f]{32}", previous) or previous == row["resource_id"]):
        raise LifecycleError("invalid previous output")
    if (phase not in ("intent", "pending", "confirmed")
            or set(conditions) != {"absent", "previous", "policy"} or conditions["absent"] is not True
            or conditions["policy"] != hashlib.sha256(_json(row["policy"])).hexdigest()):
        raise LifecycleError("publication requires inspection")
    confirmed = phase == "confirmed"
    if output and (not head or head["name"] != row["policy"]["name"]
                   or head["producer"] != row["producer"] or head["root"] != row["policy"]["root"]
                   or (not superseded and head["current"] != (row["resource_id"] if confirmed else previous))
                   or (superseded and (not confirmed or not head["current"] or head["current"] == row["resource_id"]))
                   or (not confirmed and head["pending"] != row["resource_id"])):
        raise LifecycleError("current output changed")
    proof = (op["cursor"] or {}).get("proof")
    cursor = None
    revision = 1
    if phase != "intent":
        cursor = {"stage": ".ai-task-stage-" + op["operation_id"]}
        revision += 1
        if proof is not None:
            cursor["proof"] = proof
            revision += 1
        if confirmed and not proof:
            raise LifecycleError("missing publication proof")
    # Pending proof is checked against the directory and independent receipt
    # before rename. A confirmed operation also has both copies in SQLite.
    receipt = proof if confirmed else None
    validate_step(project, row, op, "publish", start=0, revision=revision + int(confirmed),
                  cursor=cursor, receipt=receipt, identity=receipt)


def _validate_previous(store: Journal, head: dict, policy: dict) -> None:
    previous = store.resource(head["current"])
    owner = previous["policy"]
    proof = previous["identity"]
    op = store.find_operation(head["current"], "publish", 1)
    if (not op or op["phase"] != "confirmed" or previous["kind"] != "project-output"
            or owner["producer"] != head["producer"]
            or _json(owner["parent"]) != _json(policy["parent"]) or owner["receipt_field"] != policy["receipt_field"]
            or (owner["companion"] is not None and not isinstance(owner["companion"], dict))
            or (owner["companion"] or {}).get("path") != (policy["companion"] or {}).get("path")
            or proof["manifest"] != op["operation_id"] + ".manifest.json"):
        raise LifecycleError("current output identity or receipt changed")
    _validate_publication(store.project, previous, op, head)
    # The producer may already be preparing a different source. Reconstruct the
    # prior file set from the retained manifest, then compare the entire tree.
    path = store.project.directory / proof["manifest"]
    raw = read_local_regular_file(path, WORKTREE_PASS_BYTES, expected=_private(path))
    if hashlib.sha256(raw).hexdigest() != proof["sha256"]:
        raise LifecycleError("current output manifest changed")
    files = _retained_files(raw, owner["sha256"])
    if _json(_readback(store.project, store.project.root / previous["path"], files, previous, op)) != _json(proof):
        raise LifecycleError("current output evidence changed")


def _publish(project: Project, args: Any, authorize: Callable[[dict], dict], writers: ExitStack) -> dict:
    from ai_task.issuance import check_state_anchor, read_state_v2, state_lock_v2

    store = Journal(project.root)
    if store.project != project:
        raise LifecycleError("stale project binding")
    require_writers_open(store)
    files = _manifest(project.root, args)
    target = project.root / args.path
    if not present(target):
        _rename_primitive()
        _check_manifest_shape(files)
        with _directory(project.root, project.root / args.source):
            pass

    def policy() -> dict:
        state = read_state_v2(project)
        check_state_anchor(store, state)
        owner = authorize(state)
        if project.generation == 2 and not project.profiled:
            from ai_task import inplace_access

            inplace_access.require_output(project, (args.path, args.source, owner.get("root", args.path)))
        return owner

    def check_authority() -> None:
        if (_json(policy()) != _json(owner) or _json(store.operation(oid)) != _json(op)
                or (head is not None and store.output_head(owner["name"]) != head)
                or _json(store.resource(rid)) != _json(row) or target.parent.resolve() != target.parent
                or _id(require_local_metadata(target.parent)) != rid_policy["parent"]):
            raise LifecycleError("publication authority changed")

    with _directory(project.root, target.parent) as parent, state_lock_v2(project):
        owner = policy()
        for item in owner.get("protected_evidence", ()):
            if not any(Path(path).is_relative_to(item) for path in files):
                raise LifecycleError("evidence absent from producer manifest")
        rid_policy = {**owner, "source": args.source, "manifest": args.manifest,
                      "sha256": hashlib.sha256(_json(files)).hexdigest(), "parent": _id(os.fstat(parent))}
        checked = store.output_head(owner["name"]) if owner["kind"] == "project-output" else None
    if checked and checked["current"] and store.resource(checked["current"])["path"] != args.path:
        _validate_previous(store, checked, rid_policy)

    # Reopen the parent before reserving anything. Keep this descriptor through
    # staging and rename so a transient refusal cannot strand an empty intent.
    with _directory(project.root, target.parent) as parent:
        if _id(os.fstat(parent)) != rid_policy["parent"]:
            raise LifecycleError("publication parent changed")
        with state_lock_v2(project):
            if _json(policy()) != _json(owner) or (owner["kind"] == "project-output" and store.output_head(owner["name"]) != checked):
                raise LifecycleError("publication authority changed")
            row = store.reserve(owner["producer"], args.attempt, owner["kind"], args.generation,
                                args.path, policy=rid_policy)
            rid = row["resource_id"]
            head = store.output_head(owner["name"]) if owner["kind"] == "project-output" else None
            if owner["kind"] == "project-output" and head is None:
                raise LifecycleError("missing output head")
            op = store.find_operation(rid, "publish", 1)
            if op is None:
                conditions = {"previous": head["current"] if head else None, "absent": True,
                              "policy": hashlib.sha256(_json(rid_policy)).hexdigest()}
                op = store.begin(rid, "publish", 1, epoch=project.epoch, revision=0, preconditions=conditions)
                row = store.resource(rid)
            _validate_publication(project, row, op, head)
            confirmed = op["phase"] == "confirmed"
            if confirmed and head and head["pending"] is not None:
                raise LifecycleError("current output changed")
            oid = op["operation_id"]
            stage = target.with_name(".ai-task-stage-" + oid)
            previous = head is not None and head["current"] is not None and not confirmed
            fresh = op["phase"] == "intent"
        # A recovered rename and a lost current switch are writes too. Close
        # after all descriptors and after the final journal acknowledgement.
        writers.enter_context(writer_session(store, rid, "publish"))
        if fresh:
            with state_lock_v2(project):
                check_authority()
                if present(target) or present(stage):
                    store.advance(oid, epoch=project.epoch, revision=op["revision"], phase="inspection",
                                  protection={"reason": "occupied publication path"})
                    raise LifecycleError("occupied publication path")
                op = store.advance(oid, epoch=project.epoch, revision=op["revision"], phase="pending",
                                   cursor={"stage": stage.name}, expected_operation=op)
                row = store.resource(rid)
                _validate_publication(project, row, op, head)

            with ExitStack() as stack:
                try:
                    source = stack.enter_context(_directory(project.root, project.root / args.source))
                    with state_lock_v2(project):
                        check_authority()
                        os.mkdir(stage.name, 0o700, dir_fd=parent)
                except (OSError, ValueError, LifecycleError):
                    # This process has not completed mkdir. Never infer absence
                    # from a missing directory on a later recovery attempt.
                    with state_lock_v2(project):
                        if (not present(stage) and not present(target)
                                and target.parent.resolve() == target.parent
                                and _id(require_local_metadata(target.parent)) == rid_policy["parent"]
                                and not any(present(project.directory / (oid + suffix))
                                            for suffix in (".manifest.json", ".receipt.json", ".manifest.pages",
                                                           ".manifest.pages.tmp",
                                                           ".manifest.json.tmp", ".receipt.json.tmp"))):
                            store.advance(oid, epoch=project.epoch, revision=op["revision"],
                                          phase="cancelled", receipt={"absent": True, "operation_id": oid},
                                          expected_operation=op)
                    raise
                proof = _stage(project, source, files, row, op, stage, parent)
            with state_lock_v2(project):
                op = store.advance(oid, epoch=project.epoch, revision=op["revision"], phase="pending",
                                   cursor={"stage": stage.name, "proof": proof}, expected_operation=op)
                row = store.resource(rid)
                _validate_publication(project, row, op, head)
        if not op["cursor"].get("proof"):
            with state_lock_v2(project):
                store.advance(oid, epoch=project.epoch, revision=op["revision"], phase="inspection",
                              protection={"reason": "unverified staging"})
            raise LifecycleError("incomplete staging, inspect before retry")
        if present(stage):
            if confirmed or present(target):
                raise LifecycleError("conflicting publication paths")
            if _json(_readback(project, stage, files, row, op)) != _json(op["cursor"]["proof"]):
                raise LifecycleError("unverified staging receipt")
            if _manifest(project.root, args) != files:
                raise LifecycleError("producer manifest changed")
            with state_lock_v2(project):
                check_authority()
                if _id(_private(stage, directory=True)) != op["cursor"]["proof"]["directory"]:
                    raise LifecycleError("staging directory changed")
                _rename_exclusive(parent, stage.name, target.name)
        elif not confirmed:
            # A prior rename may have succeeded before its directory sync failed.
            os.fsync(parent)
        proof = _readback(project, target, files, row, op)
        if _json(proof) != _json(op["cursor"]["proof"]):
            raise LifecycleError("unverified publication receipt")
    if _manifest(project.root, args) != files:
        raise LifecycleError("producer manifest changed")
    if previous:
        _validate_previous(store, head, rid_policy)
    with state_lock_v2(project):
        check_authority()
        if _id(require_local_metadata(target)) != proof["directory"]:
            raise LifecycleError("publication authority changed")
        if not confirmed:
            store.advance(oid, epoch=project.epoch, revision=op["revision"], phase="confirmed",
                          receipt=proof, status="live", identity=proof, expected_operation=op)
    result = {"resource_id": rid, "operation_id": oid, "path": args.path, "generation": args.generation}
    if head:
        result.update(name=owner["name"], current_target=args.path)
    return result


def publish(project: Project, args: Any, policy: Callable[[dict], dict]) -> dict:
    try:
        with worktree_maintenance_lock(project.root, create=False), ExitStack() as writers:
            return _publish(project, args, policy, writers)
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise LifecycleError("publication refused, inspect producer inputs and durable evidence") from exc
