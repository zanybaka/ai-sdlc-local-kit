"""Lossless v2 checkout capture. The owner journals the four idempotent effects."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import selectors
import stat
import subprocess
import sys
import time
import zlib
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from ai_task import project_mode
from ai_task import writer_barrier as wb
from ai_task.issuance import _check, _digest, _git_environment, _hash
from ai_task.local_storage import (
    decode_evidence,
    linked_worktree_registration,
    read_local_regular_file,
    require_local_metadata,
)
from ai_task.maintenance_budget import bounded_deadline, charge_git
from ai_task.project_mode import (
    WORKTREE_PASS_BYTES,
    LifecycleError,
    Project,
    _private,
    present,
)
from ai_task.publication import _directory, _publish_bytes, _relative, _rename_exclusive
from ai_task.resource_journal import canonical_json

Effect = Callable[[str, dict], AbstractContextManager[Callable[[], bool]]]
_SHORT_LIMIT = 1024
_GIT_SECONDS = 30
_LIMIT = 4 * _SHORT_LIMIT  # One source tree including directories. Git and restore bounds derive from this.
_BINDING = ("owner", "resource_id", "operation_id", "epoch")
_UNSUPPORTED = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "rebase-apply",
                "rebase-merge", "sequencer", "modules", "config.worktree", "index.lock", "info/sparse-checkout")


def _timeout(deadline: float) -> float:
    wb._check_time(deadline)
    return min(_GIT_SECONDS, max(0.001, deadline - time.monotonic()))


def git_env() -> dict:
    return {**_git_environment(), "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}


def git(cwd: Path, *args: str, deadline: float, data: bytes = b"") -> bytes:
    deadline = bounded_deadline(deadline)
    charge_git()
    try:
        result = subprocess.run(["git", *args], input=data, cwd=cwd, env=git_env(), timeout=_timeout(deadline),
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True)
    except (OSError, subprocess.SubprocessError) as exc:
        raise LifecycleError(f"Git {args[0]} failed or timed out, retain checkout") from exc
    wb._check_time(deadline)
    return result.stdout


def _check_config(cwd: Path, deadline: float, *, allow_shared: bool = False) -> bool:
    config = git(cwd, "config", "--list", "--name-only", "-z", deadline=deadline)
    keys = config.lower().split(b"\0")
    if allow_shared and b"extensions.worktreeconfig" in keys:
        # A second declaration, including one in a conditional include, is ambiguous.
        keys.remove(b"extensions.worktreeconfig")
        shared = True
    else:
        shared = False
    _check(not any(name.startswith((b"hook.", b"core.fsmonitor", b"core.sparsecheckout",
                                    b"extensions.worktreeconfig", b"extensions.partialclone",
                                    b"core.splitindex", b"core.worktree")) or name.endswith(b".promisor")
                   for name in keys), "unsupported Git configuration")
    return shared


def _shared_config(root: Path, deadline: float) -> str:
    """Only the common file may enable worktreeConfig. Keep all checkouts on that file."""
    common = root / ".git"
    config = common / "config"
    info = require_local_metadata(config)
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "unsafe shared Git configuration")
    value = git(root, "config", "--no-includes", "--file", ".git/config", "--type=bool",
                "--get-all", "extensions.worktreeConfig", deadline=deadline)
    _check(value in (b"true\n", b"false\n"), "ambiguous Git worktree configuration")
    for folder in (common, *project_mode.linked_admins(common)):
        wb._check_time(deadline)
        _check(not any(present(folder / name) for name in (
            "config.worktree", "config.worktree.lock", "config.lock", "index.lock", "HEAD.lock", "locked",
        )), "per-checkout Git configuration or lock")
    return _digest([_identity(info), _hash(read_local_regular_file(config, 1024 * 1024, expected=info))])


def reject_unsafe_git(root: Path, *, deadline: float, allow_shared: bool = False) -> str | None:
    common = root / ".git"
    _check(not present(common / "objects/info/alternates"), "external Git objects")
    shared = _shared_config(root, deadline) if _check_config(root, deadline, allow_shared=allow_shared) else None
    hook = git(root, "rev-parse", "--path-format=absolute", "--git-path", "hooks", deadline=deadline)
    directory = Path(os.fsdecode(hook.removesuffix(b"\n")))
    _check(directory == Path(os.devnull) or not present(directory / "reference-transaction"),
           "reference-transaction hook present")
    _check(git(root, "rev-parse", "--show-object-format", deadline=deadline) == b"sha1\n",
           "unsupported Git object format")
    return shared


def _grant(root: Path, binding: dict, source: Path | None = None) -> None:
    grant = wb._current_grant.get()
    _check(grant is not None and grant._store.project.root == root
           and all(grant._barrier.get(key) == binding[key] for key in _BINDING[1:]),
           "archive requires a live preservation operation")
    grant._check()
    row = grant._store.resource(binding["resource_id"])
    _check(row["kind"] == "worktree" and row["producer"] == binding["owner"]
           and (source is None or root / row["path"] == source), "unbound archive resource")


def _metadata(
    path: Path, device: int, attributes: dict | None = None, *, allow_symlink: bool = False,
) -> os.stat_result:
    info = require_local_metadata(path)
    _check(info.st_dev == device and not getattr(info, "st_flags", 0) and info.st_uid == os.geteuid()
           and not info.st_mode & 0o7000 and (stat.S_ISDIR(info.st_mode)
           or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
           or (allow_symlink and stat.S_ISLNK(info.st_mode) and info.st_nlink == 1)),
           "unsupported checkout entry or permissions")
    if sys.platform == "darwin":
        from ai_task.mac_isolation import _without_acl

        _without_acl(path)
        # Darwin can stamp even a new empty directory. Never strip or forge that
        # provenance. Require the exact same bytes on the independently restored entry.
        lib = ctypes.CDLL(None)
        name, buf = b"com.apple.provenance", ctypes.create_string_buffer(256)
        size = lib.listxattr(os.fsencode(path), buf, len(buf), 1)  # XATTR_NOFOLLOW
        if size:
            _check(size == len(name) + 1 and buf.value == name, "unsupported extended attributes")
            length = lib.getxattr(os.fsencode(path), name, buf, len(buf), 0, 1)
            _check(0 < length <= len(buf), "cannot read OS provenance")
            if attributes is not None:
                attributes[path] = _hash(buf.raw[:length])
    else:
        _check(hasattr(os, "listxattr") and not os.listxattr(path, follow_symlinks=False),
               "unsupported extended attributes or ACL")
    return info


def _identity(info: os.stat_result) -> list:
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_ctime_ns, info.st_mtime_ns]


def _oid(kind: str, data: bytes) -> str:
    # Git object IDs use the checked SHA-1 repository format.
    # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    digest = hashlib.sha1(f"{kind} {len(data)}\0".encode())
    digest.update(data)
    return digest.hexdigest()


def _scan(base: Path, *, deadline: float, restored: bool = False, checkout: bool = False,
          products: tuple[str, ...] = (), external_finder=False) -> tuple[dict, dict, dict]:
    """The live lease excludes writers. Reject links and record every directory, including empty ones."""
    files, blobs, identities = {}, {}, {}
    total = 0
    remaining = set(products)
    device = base.parent.lstat().st_dev

    def visit(path: Path) -> None:
        nonlocal total
        wb._check_time(deadline)
        name = path.relative_to(base).as_posix()
        attributes = {}
        info = _metadata(path, device, attributes)
        _check(len(files) < (_LIMIT * 6 if restored else _LIMIT)
               and len(path.relative_to(base).parts) <= 128, "archive entry/depth limit")
        identities[name] = _identity(info)
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            _check(not os.path.ismount(path), "mounted checkout directory")
            if not restored:
                _check(not all(present(path / entry) for entry in ("HEAD", "objects", "refs")),
                       "nested bare repository")
            files[name] = [mode, None, attributes.get(path)]
            with os.scandir(path) as entries:
                for entry in entries:
                    if not restored:
                        if checkout and path == base and entry.name == ".git":
                            continue
                        if external_finder and path == base and entry.name == ".DS_Store":
                            _check(entry.is_file(follow_symlinks=False), "replaced external Finder metadata")
                            continue
                        _check(entry.name.casefold() != ".git", "nested repository")
                        if remaining:
                            relative = (path / entry.name).relative_to(base).as_posix()
                            if relative in remaining:
                                _check(entry.is_dir(follow_symlinks=False), "replaced checkout output")
                                remaining.remove(relative)
                                continue
                    visit(path / entry.name)
            _check(_identity(path.lstat()) == identities[name], "directory changed during capture")
        else:
            total += info.st_size
            _check(total <= WORKTREE_PASS_BYTES * (3 if restored else 1), "archive byte limit")
            raw = read_local_regular_file(path, info.st_size, expected=info)
            oid = _oid("blob", raw)
            _check(blobs.setdefault(oid, raw) == raw, "conflicting Git object")
            files[name] = [mode, oid, attributes.get(path)]

    visit(base)
    _check(not remaining, "missing or aliased checkout output")
    return files, blobs, identities


def _valid_oid(oid: str) -> bool:
    return bool(re.fullmatch("[0-9a-f]{40}", oid))


def _inventory(cwd: Path, deadline: float, *, shared: bool = False) -> dict:
    """Read the actual index separately from HEAD. No checkout, filters or ignore patterns."""
    # includeIf.gitdir can enable a different fsmonitor in just one linked checkout.
    _check(_check_config(cwd, deadline, allow_shared=shared) == shared, "different worktree configuration")
    head = git(cwd, "rev-parse", "--verify", "HEAD^{commit}", deadline=deadline).decode().strip()
    _check(_valid_oid(head), "invalid HEAD")
    _check(not git(cwd, "rev-parse", "--shared-index-path", deadline=deadline).strip(), "split index")
    _check(not git(cwd, "ls-files", "--resolve-undo", "-z", deadline=deadline), "unresolved index history")
    history = git(cwd, "ls-tree", "-r", "-t", "-z", head, deadline=deadline)
    stage = git(cwd, "ls-files", "-v", "--stage", "-z", deadline=deadline)
    _check(history.count(b"\0") + stage.count(b"\0") <= 2 * _LIMIT, "Git entry limit")
    objects = {head: "commit"}
    tree = git(cwd, "rev-parse", "HEAD^{tree}", deadline=deadline).decode().strip()
    objects[tree] = "tree"
    for row in history.split(b"\0")[:-1]:
        fields, name = row.split(b"\t", 1)
        mode, kind, oid = fields.decode().split()
        _relative(os.fsdecode(name))
        _check((mode, kind) in (("100644", "blob"), ("100755", "blob"), ("040000", "tree")),
               "unsupported HEAD mode or submodule")
        objects[oid] = kind
    staged = set()
    for row in stage.split(b"\0")[:-1]:
        fields, name = row.split(b"\t", 1)
        flag, mode, oid, number = fields.decode().split()
        _relative(os.fsdecode(name))
        _check(number == "0" and flag == "H" and mode in ("100644", "100755"),
               "unsupported index stage, flags or submodule")
        staged.add(oid)
        objects[oid] = "blob"
    return {"head": head, "objects": objects, "staged": sorted(staged), "stage": _hash(stage)}


def _source(root: Path, source: Path, deadline: float) -> tuple[dict, dict]:
    from ai_task import wave_retirement

    config = reject_unsafe_git(root, deadline=deadline, allow_shared=True)
    with _directory(root, source):
        admin, pointers = linked_worktree_registration(root, source)
    _check(not any(present(admin / item) for item in _UNSUPPORTED), "unsupported in-progress Git state")
    device = root.lstat().st_dev
    # Native removal also discards this worktree's private metadata. The HEAD
    # reflog and commit message can contain unique bytes even for known OIDs.
    private, objects, private_ids = _scan(admin, deadline=deadline)
    marker = source / ".git"
    attributes = {}
    marker_info = _metadata(marker, device, attributes)
    marker_oid = _oid("blob", pointers[marker])
    _check(objects.setdefault(marker_oid, pointers[marker]) == pointers[marker], "registration object conflict")
    evidence = {"registration": [stat.S_IMODE(marker_info.st_mode), marker_oid, attributes.get(marker)]}
    for name, record in private.items():
        evidence[(Path("admin") / name).as_posix()] = record
    for path, data in pointers.items():
        if path != marker:
            _check(path.name in private and objects.get(private[path.name][1]) == data, "Git registration changed")
    _check("index" in private and private["index"][1] is not None, "invalid index entry")
    index_oid = private["index"][1]
    raw = objects[index_oid]
    # The DIRC index in this repository has a SHA-1 trailer.
    # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    _check(raw[:4] == b"DIRC" and raw[-20:] == hashlib.sha1(raw[:-20]).digest(), "invalid raw index")
    _check(int.from_bytes(raw[8:12], "big") <= 2 * _LIMIT, "Git index entry limit")
    registration = wave_retirement.products(root, source)
    products = ()
    if registration:
        recipe = registration["recipe"]
        products = (*recipe["dependencies"], *recipe["builds"])
    external = (registration or {}).get("external_restore", {})
    files, blobs, identities = _scan(source, deadline=deadline, checkout=True, products=products,
                                     external_finder=external.get("root_finder", False))
    for oid, data in objects.items():
        _check(blobs.setdefault(oid, data) == data, "administrative object conflict")
    info = _inventory(source, deadline, shared=config is not None)
    if registration:
        info["checkout_outputs"] = registration
    if config is not None:
        info["shared_config"] = config
    info.update(files=files, index=index_oid, evidence=evidence,
                metadata=_digest([_identity(marker_info), private_ids]), identities=_digest(identities),
                entries=len(files) + len(evidence),
                bytes=sum(len(blobs[oid]) for items in (files, evidence) for _, oid, _ in items.values() if oid))
    _check(info["bytes"] <= WORKTREE_PASS_BYTES, "checkout and Git metadata exceed archive byte limit")
    return info, blobs


def fingerprint(root: Path, source: Path, *, deadline: float) -> str:
    return _digest(_source(root, source, deadline)[0])


def _objects(root: Path, expected: dict, deadline: float) -> dict:
    """Check sizes before decoding, then hash the original object framing as well as payload."""
    _check(len(expected) <= 4 * _LIMIT and all(_valid_oid(oid) for oid in expected), "archive object limit or OID")
    request = b"".join(oid.encode() + b"\n" for oid in expected)
    headers = git(root, "cat-file", "--batch-check", data=request, deadline=deadline).splitlines()
    _check(len(headers) == len(expected), "missing Git object")
    sizes = {}
    for header, (oid, kind) in zip(headers, expected.items(), strict=True):
        prefix = f"{oid} {kind} ".encode()
        _check(header.startswith(prefix) and header[len(prefix):].isdigit(), "missing or invalid Git object")
        sizes[oid] = int(header[len(prefix):])
    _check(sum(sizes.values()) <= 2 * WORKTREE_PASS_BYTES, "archive object byte limit")
    batch = git(root, "cat-file", "--batch", data=request, deadline=deadline)
    results, offset = {}, 0
    for header, (oid, size) in zip(headers, sizes.items(), strict=True):
        wb._check_time(deadline)
        _check(batch.startswith(header + b"\n", offset), "Git object header changed")
        offset += len(header) + 1
        raw = batch[offset:offset + size]
        offset += size
        _check(batch[offset:offset + 1] == b"\n" and _oid(expected[oid], raw) == oid, "corrupt Git object")
        results[oid] = raw
        offset += 1
    _check(offset == len(batch), "unexpected object bytes")
    return results


def _archive(binding: dict, info: dict) -> tuple[dict, bytes, bytes, dict]:
    manifest = canonical_json({"version": 1, **binding, "source": info})
    _check(len(manifest) <= 4 * 1024 * 1024, "archive manifest too large")
    # The opaque blob names also keep staged-only objects reachable across Git GC.
    blobs = {oid for key in ("files", "evidence") for _, oid, _ in info[key].values() if oid}
    blobs.update([info["index"], _oid("blob", manifest), *info["staged"]])
    tree = b"".join(b"100644 " + oid.encode() + b"\0" + bytes.fromhex(oid) for oid in sorted(blobs))
    receipt = {**binding, "sha256": _hash(manifest), "fingerprint": _digest(info), "head": info["head"],
               "tree": _oid("tree", tree), "entries": info["entries"], "bytes": info["bytes"]}
    expected = {**info["objects"], **dict.fromkeys(blobs, "blob"), receipt["tree"]: "tree"}
    return receipt, manifest, tree, expected


def _pack(blobs: dict, tree: bytes, deadline: float) -> bytes:
    """One bounded unpack-objects invocation. Git pack v2, no deltas, SHA-1 repository."""
    pack = bytearray(b"PACK\0\0\0\2" + (len(blobs) + 1).to_bytes(4, "big"))
    for kind, entries in ((3, blobs.values()), (2, [tree])):
        for data in entries:
            wb._check_time(deadline)
            byte, size = (kind << 4) | (len(data) & 15), len(data) >> 4
            while size:
                pack.append(byte | 128)
                byte, size = size & 127, size >> 7
            pack.append(byte)
            pack.extend(zlib.compress(data, level=1))
    # Git requires the SHA-1 pack trailer in this object format.
    # nosemgrep: python.lang.security.insecure-hash-algorithms.insecure-hash-algorithm-sha1
    pack.extend(hashlib.sha1(pack).digest())
    return bytes(pack)


def _prefix(receipt: dict) -> str:
    name = receipt["operation_id"]
    _check(re.fullmatch("[0-9a-f]{32}", name) is not None, "invalid preservation operation")
    return "refs/ai-task/preserved/" + name + "/"


def _refs(root: Path, receipt: dict, deadline: float) -> bool:
    prefix = _prefix(receipt)
    refs = git(root, "for-each-ref", "--count=3", "--format=%(refname) %(objectname) %(symref)", prefix,
               deadline=deadline)
    if not refs:
        return False
    expected = "".join(f"{prefix}{key} {receipt[key]} \n" for key in ("head", "tree"))
    _check(refs == expected.encode(), "archive refs changed or incomplete")
    return True


def _pin(root: Path, receipt: dict, check: Callable[[], bool], deadline: float) -> None:
    prefix = _prefix(receipt)
    commands = "".join(f"option no-deref\ncreate {prefix}{key} {receipt[key]}\n" for key in ("head", "tree"))
    reject_unsafe_git(root, deadline=deadline, allow_shared=True)
    _check(not check(), "archive refs already confirmed")
    deadline = bounded_deadline(deadline)
    charge_git()
    from ai_task import mac_coordinator, mac_isolation

    binary = mac_isolation._runtime(root) / "bin/git" if mac_coordinator.active() else "git"
    with subprocess.Popen([binary, "-c", "core.fsync=reference", "update-ref", "--stdin"],
                          cwd=root, env=git_env(), stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0) as native:
        try:
            # One request below PIPE_BUF, and no hooks or other writers to inherit the pipes.
            request = f"start\n{commands}prepare\n".encode()
            _check(native.stdin.write(request) == len(request), "short prepare request")
            with selectors.DefaultSelector() as selector:
                selector.register(native.stdout, selectors.EVENT_READ)
                reply = b""
                while len(reply) < len(b"start: ok\nprepare: ok\n"):
                    _check(bool(selector.select(_timeout(deadline))), "archive prepare timed out")
                    chunk = native.stdout.read(64)
                    _check(bool(chunk), "archive prepare failed")
                    reply += chunk
            _check(reply == b"start: ok\nprepare: ok\n" and native.poll() is None, "archive prepare failed")
            with mac_coordinator.prepared_refs(root, native):
                _check(not check(), "archive authority changed after prepare")
            output, _ = native.communicate(b"commit\n", timeout=_timeout(deadline))
            _check(output == b"commit: ok\n" and native.returncode == 0, "archive ref commit failed")
        finally:
            if native.poll() is None:
                native.stdin.close()
                try:
                    native.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    native.kill()
                    native.wait(timeout=2)


def _path(root: Path, receipt: dict) -> Path:
    _prefix(receipt)
    parent = root / ".ai-task/lifecycle"
    _check(parent.resolve() == parent, "aliased archive storage")
    _private(parent, directory=True)
    return parent / (receipt["operation_id"] + ".tree.json")


def _readback(root: Path, receipt: dict, deadline: float) -> tuple[dict, dict]:
    path = _path(root, receipt)
    raw = read_local_regular_file(path, 4 * 1024 * 1024, expected=_private(path))
    _check(_hash(raw) == receipt["sha256"], "changed archive receipt")
    info = decode_evidence(raw)["source"]
    binding = {key: receipt[key] for key in _BINDING}
    expected, manifest, tree, kinds = _archive(binding, info)
    _check(manifest == raw and canonical_json(expected) == canonical_json(receipt), "archive binding mismatch")
    reject_unsafe_git(root, deadline=deadline, allow_shared=True)
    _check(_refs(root, receipt, deadline), "missing archive refs")
    objects = _objects(root, kinds, deadline)
    _check(objects[receipt["tree"]] == tree and objects[_oid("blob", raw)] == raw, "invalid archive mapping")
    return info, objects


def verify(root: Path, receipt: dict, *, deadline: float, source: Path | None = None) -> None:
    info, objects = _readback(root, receipt, deadline)
    if source is not None:
        actual, blobs = _source(root, source, deadline)
        _check(canonical_json(info) == canonical_json(actual) and all(objects[k] == v for k, v in blobs.items()),
               "sealed checkout changed")


def capture(root: Path, source: Path, binding: dict, *, deadline: float, effect: Effect) -> dict:
    _grant(root, binding, source)
    info, blobs = _source(root, source, deadline)
    receipt, manifest, tree, kinds = _archive({key: binding[key] for key in _BINDING}, info)
    path = _path(root, receipt)
    blobs[_oid("blob", manifest)] = manifest
    with effect("objects", receipt) as check:
        if not check():
            # A matching working file must not silently repair a missing HEAD/index object.
            _objects(root, info["objects"], deadline)
            data = _pack(blobs, tree, deadline)
            _check(not check(), "objects unexpectedly confirmed")
            git(root, "-c", "core.fsync=loose-object", "unpack-objects", "-q", data=data, deadline=deadline)
            del data
        objects = _objects(root, kinds, deadline)
        _check(all(objects[oid] == raw for oid, raw in blobs.items()) and objects[receipt["tree"]] == tree,
               "Git objects differ from sealed source")
        del objects, blobs
    with effect("refs", receipt) as check:
        if not check() and not _refs(root, receipt, deadline):
            _pin(root, receipt, check, deadline)
        _check(_refs(root, receipt, deadline), "missing archive refs")
    with effect("receipt", receipt) as check:
        if not check() and not present(path):
            _publish_bytes(Project(root, root / ".git"), path, manifest)
        with _directory(root, path.parent) as fd:
            os.fsync(fd)
        verify(root, receipt, deadline=deadline, source=source)
    return receipt


def _layout(info: dict, objects: dict) -> dict:
    """Self-contained shallow repository. Never run checkout or apply a filter."""
    layout = {}
    for name, (mode, oid, _) in info["files"].items():
        if name != ".":
            _relative(name)
        layout[name] = (mode, objects[oid] if oid else None)
    head = (info["head"] + "\n").encode()
    layout.update({
        ".git": (0o700, None), ".git/refs": (0o700, None), ".git/objects": (0o700, None),
        ".git/HEAD": (0o600, head), ".git/shallow": (0o600, head),
        ".git/ai-task-evidence": (0o700, None),
    })
    for name, (mode, oid, _) in info["evidence"].items():
        _relative(name)
        layout[_evidence_path(name)] = (mode, objects[oid] if oid else None)
    for oid, kind in info["objects"].items():
        raw = objects[oid]
        folder = ".git/objects/" + oid[:2]
        layout[folder] = (0o700, None)
        layout[folder + "/" + oid[2:]] = (0o444, zlib.compress(f"{kind} {len(raw)}\0".encode() + raw, 1))
    return layout


def _evidence_path(name: str) -> str:
    # Only the raw index participates in the restored repository. In particular
    # never install the old registration, refs or a reflog as active Git data.
    return ".git/index" if name == "admin/index" else ".git/ai-task-evidence/" + name


def _write_copy(stage: Path, layout: dict, deadline: float) -> None:
    directories = []
    for name in sorted(layout, key=lambda n: (n != ".", n)):
        wb._check_time(deadline)
        mode, raw = layout[name]
        path = stage / name
        if raw is None:
            path.mkdir(mode=0o700)
            directories.append(path)
        else:
            with path.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
    for directory in reversed(directories):
        wb._check_time(deadline)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, layout[directory.relative_to(stage).as_posix()][0])
            os.fsync(fd)
        finally:
            os.close(fd)


def _check_copy(target: Path, info: dict, objects: dict, deadline: float, *, checked: dict | None = None) -> str:
    files, blobs, identities = _scan(target, deadline=deadline, restored=True)
    layout = _layout(info, objects)
    _check(layout.keys() == files.keys(), "incomplete restore or changed metadata")
    for name, record in info["evidence"].items():
        _check(files[_evidence_path(name)] == record, "restored Git evidence differs")
    for name, (mode, expected) in layout.items():
        current, oid, _ = files[name]
        _check(mode == current and (blobs[oid] if oid else None) == expected, "restored bytes or modes differ")
        if name in info["files"]:
            _check(files[name] == info["files"][name], "restored file metadata differs")
    inventory = _inventory(target, deadline)
    _check(all(info[k] == v for k, v in inventory.items()), "cannot read restored HEAD or index")
    for oid, raw in _objects(target, inventory["objects"], deadline).items():
        _check(objects[oid] == raw, "restored history or staged object differs")
    if checked is not None:
        checked.update(identities)
    # Exclusive publication changes the directory's ctime.
    identities["."] = identities["."][:3]
    return _digest(identities)


def _proof(root: Path, receipt: dict, target: Path) -> Path:
    parent = _path(root, receipt).parent
    _check(target == parent / (receipt["operation_id"] + ".restored"), "unexpected recovery destination")
    return parent / (receipt["operation_id"] + ".restore.json")


def _match(path: Path, expected: bytes) -> None:
    _check(read_local_regular_file(path, len(expected), expected=_private(path)) == expected,
           "restore identity changed")


def check_restore(root: Path, receipt: dict, target: Path, *, deadline: float) -> None:
    proof = _proof(root, receipt, target)
    info, objects = _readback(root, receipt, deadline)
    identity = _check_copy(target, info, objects, deadline)
    _match(proof, canonical_json({**receipt, "restore": identity}))


def trial_proof(root: Path, receipt: dict, target: Path) -> str:
    """Pin the exact readback proof in the cursor while the trial still exists."""
    proof = _proof(root, receipt, target)
    value = decode_evidence(read_local_regular_file(proof, 16384, expected=_private(proof))).get("restore")
    _check(isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value), "invalid restoration proof")
    _match(proof, canonical_json({**receipt, "restore": value}))
    return value


def check_trial(root: Path, receipt: dict, target: Path, cursor: dict, *, deadline: float) -> None:
    """Verify a retained copy or a confirmed retirement with its original proof."""
    _proof(root, receipt, target)
    restored = cursor.get("restored")
    if "retired_trial" not in cursor:
        _check(present(target) and project_mode._identity(target) == restored, "restoration directory replaced")
        check_restore(root, receipt, target, deadline=deadline)
    else:
        parent = project_mode._identity(target.parent)
        _check(isinstance(restored, list) and len(restored) == len(parent)
               and restored[0] == parent[0] and isinstance(restored[1], str)
               and re.fullmatch("[1-9][0-9]{0,19}", restored[1])
               and (len(parent) == 2 or (isinstance(restored[2], str)
                    and re.fullmatch(r"0x1\.[0-9a-f]{13}p\+[0-9]+", restored[2])))
               and cursor["retired_trial"] == restored and not present(target)
               and not present(target.with_suffix(".restoring")), "unverified trial retirement")
        verify(root, receipt, deadline=deadline)
    if "trial_proof" in cursor or "retired_trial" in cursor:
        _check(trial_proof(root, receipt, target) == cursor.get("trial_proof"), "restoration proof changed")


def discard_trial(root: Path, receipt: dict, target: Path, cursor: dict, *, deadline: float) -> list[str]:
    """Retire only a verified trial during its original pending removal under exclusive control."""
    _grant(root, receipt)
    grant = wb._current_grant.get()
    grant.require_release(grant._store, receipt["resource_id"])
    op = grant._store.operation(receipt["operation_id"])
    pending = cursor.get("pending") or {}
    expected = pending.get("expected") or {}
    _check(op["phase"] == "pending" and canonical_json(op["cursor"]) == canonical_json(cursor)
           and pending.get("name") == "remove" and "retired_trial" not in cursor
           and canonical_json(cursor.get("archive")) == canonical_json(receipt)
           and expected.get("archive") == _digest(receipt) == cursor["done"].get("restore")
           and expected.get("restored") == cursor.get("restored"), "unconfirmed trial removal intent")
    grant._check_absence()
    proof = _proof(root, receipt, target)
    _check(present(target) and not present(target.with_suffix(".restoring"))
           and project_mode._identity(target) == cursor["restored"], "restoration directory replaced")
    info, objects = _readback(root, receipt, deadline)
    checked = {}
    identity = _check_copy(target, info, objects, deadline, checked=checked)
    _check(identity == cursor.get("trial_proof"), "restoration proof changed")
    _match(proof, canonical_json({**receipt, "restore": identity}))
    grant.require_release(grant._store, receipt["resource_id"])
    # Never discover removal targets during deletion. Every entry was matched
    # byte for byte against the layout before the first unlink.
    with _directory(root, target.parent) as parent:
        for name in sorted(checked, key=lambda n: Path(n).parts, reverse=True):
            wb._check_time(bounded_deadline(deadline))
            entry = target / name
            with _directory(root, entry.parent) as fd:
                grant._check()
                if entry != target:
                    directory = entry.parent.relative_to(target).as_posix()
                    _check(_identity(os.fstat(fd))[:3] == checked[directory][:3], "trial parent changed")
                before = checked[name]
                actual = _identity(os.stat(entry.name, dir_fd=fd, follow_symlinks=False))
                if stat.S_ISDIR(before[2]):
                    # Removing children changes size and timestamps.
                    _check(actual[:3] == before[:3], "trial directory changed")
                    os.rmdir(entry.name, dir_fd=fd)
                else:
                    _check(actual == before, "trial file changed")
                    os.unlink(entry.name, dir_fd=fd)
        os.fsync(parent)
    _check(not present(target), "trial directory remains")
    return cursor["restored"]


def restore(root: Path, receipt: dict, target: Path, *, deadline: float, effect: Effect) -> None:
    _grant(root, receipt)
    proof = _proof(root, receipt, target)
    stage = target.with_suffix(".restoring")
    info, objects = _readback(root, receipt, deadline)
    with effect("restore", receipt) as check, _directory(root, target.parent) as fd:
        if not check() and not present(target):
            if not present(proof):
                _check(not present(stage), "unconfirmed restore staging directory, retain for inspection")
                _write_copy(stage, _layout(info, objects), deadline)
                identity = _check_copy(stage, info, objects, deadline)
                _check(not check(), "restore unexpectedly confirmed")
                _publish_bytes(Project(root, root / ".git"), proof, canonical_json({**receipt, "restore": identity}))
            else:
                identity = _check_copy(stage, info, objects, deadline)
            _match(proof, canonical_json({**receipt, "restore": identity}))
            _check(not check(), "restore unexpectedly confirmed")
            _rename_exclusive(fd, stage.name, target.name)
        _check(not present(stage), "ambiguous restore staging directory")
        os.fsync(fd)
        check_restore(root, receipt, target, deadline=deadline)
