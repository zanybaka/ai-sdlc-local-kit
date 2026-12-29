"""Issue and retire one private clone and its detached verification trees."""

from __future__ import annotations

import os
import re
import stat
import time
import uuid
from pathlib import Path

from ai_task import project_mode, tree_archive
from ai_task.external_results import _scan, _unused, _witness
from ai_task.issuance import _check
from ai_task.local_storage import read_local_regular_file


def _git(ledger, path, *args):
    return tree_archive.git(path, "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                            *args, deadline=ledger.budget.deadline).strip()


def _members(ledger, base):
    return [ledger.rows[token] for token in base["trees"]]


def issue(ledger, args):
    root, path = ledger.project.root, Path(args.path)
    _check(ledger.project.common and args.task.strip() and len(args.tree) <= 16, "expected a local Git project")
    paths = [path, *map(Path, args.tree)]
    group = uuid.uuid4().hex
    for target in paths:
        ledger.check_path(target)
        _check(not project_mode.present(target), "new checkout needs an absent path")
        token = uuid.uuid4().hex
        ledger.rows[token] = {"id": token, "path": str(target), "task": args.task, "producer": "results clone",
                              "purpose": "isolated verification", "kind": "checkout", "group": group,
                              "created": time.time(), "keep_seconds": 0, "pinned": False, "state": "creating"}
    rows = [r for r in ledger.rows.values() if r.get("group") == group]
    base = rows[0]
    base["trees"] = [r["id"] for r in rows[1:]]
    ledger.save()
    for target in paths:
        target.mkdir(mode=0o700)
    _git(ledger, root, "clone", "--template=", "--no-local", "--no-tags", "--single-branch", "--", str(root), str(path))
    for target in paths[1:]:
        _git(ledger, path, "worktree", "add", "--detach", str(target), "HEAD")
    common = path / ".git"
    base["common"] = project_mode._identity(common)
    for row in rows:
        checkout = Path(row["path"])
        scan = _scan(checkout, ledger.budget, git=True)
        row.update(witness=_witness(scan), state="pending", directory=project_mode._identity(checkout))
        if row is not base:
            row["pointer"] = scan["nodes"][".git"]
    base["static"] = _static(ledger, path)
    ledger.save()
    return {"id": base["id"], "trees": base["trees"]}


def _static(ledger, path):
    """Allow Git's mutable HEAD, index, commit messages, reflogs and loose objects only."""
    common = path / ".git"
    scan = _scan(common, ledger.budget, git=True)
    records = {}
    for name, (info, value) in scan["nodes"].items():
        _check(not stat.S_ISLNK(info[2]) and not name.endswith((".lock", "/locked")), "Git lock or link")
        if stat.S_ISDIR(info[2]):
            continue
        if re.fullmatch(r"objects/[a-f0-9]{2}/[a-f0-9]{38}", name):
            continue
        if re.fullmatch(r"(?:worktrees/[^/]+/)?(?:HEAD|index|COMMIT_EDITMSG|logs/HEAD)", name):
            continue
        records[name] = value
    return records


def _clean(ledger, checkout, scan):
    _check(not _git(ledger, checkout, "status", "--porcelain=v1", "--ignored", "--untracked-files=all"),
           "local or ignored data")
    _git(ledger, checkout, "diff-index", "--cached", "--quiet", "HEAD", "--")
    files = set()
    for entry in _git(ledger, checkout, "ls-tree", "-rz", "HEAD").split(b"\0"):
        if not entry:
            continue
        header, name = entry.split(b"\t", 1)
        mode, kind, oid = header.split()
        name = os.fsdecode(name)
        info, _ = scan["nodes"][name]
        _check(kind == b"blob" and mode in (b"100644", b"100755") and stat.S_ISREG(info[2])
               and stat.S_IMODE(info[2]) == int(mode, 8) & 0o777
               and scan["blobs"][name] == oid,
               "unverified working bytes or mode")
        files.add(name)
        files.update(p.as_posix() for p in Path(name).parents)
    _check(all(name in files or name == "." or name.split("/")[0] == ".git" for name in scan["nodes"]),
           "extra working files or directories")


def _prove(ledger, base):
    root = ledger.project.root
    path = Path(base["path"])
    common = path / ".git"
    _check(project_mode._identity(common) == base["common"] and not common.is_symlink(),
           "clone database changed")
    members = _members(ledger, base)
    expected = [str(Path(row["path"])) for row in members]
    admins = project_mode.linked_admins(common, include_linked=tuple(expected))
    _check(len(admins) == len(expected), "unknown worktree consumer")
    static = _static(ledger, path)
    _check(static == base["static"], "Git configuration, branches or registration changed")
    tree_archive.reject_unsafe_git(path, deadline=ledger.budget.deadline)
    _check(_git(ledger, root, "rev-parse", "HEAD").decode() == base["accepted"], "accepted revision changed")
    for repo in (root, path):
        _git(ledger, repo, "fsck", "--full", "--no-dangling")
    inventory = _git(ledger, path, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
    _check(not project_mode.present(root / ".git/objects/info/alternates"), "shared project database")
    retained = _git(ledger, root, "rev-list", "--objects", "--no-object-names", "--branches", "--tags")
    _check(set(inventory.splitlines()) <= set(retained.splitlines()), "original Git history needs durable refs")
    scans = {}
    for row in [*members, base]:
        target = Path(row["path"])
        ledger.check_path(target, same=row)
        _check(not row["pinned"] and not row.get("intent") and project_mode._identity(target) == row["directory"],
               "pinned, interrupted or replaced checkout")
        scan = _scan(target, ledger.budget, git=True)
        _check(not scan["shared"], "shared files")
        for name in scan["nodes"]:
            ledger.budget.charge()
            tree_archive._metadata(target / name, scan["identity"][0])
        if row is not base:
            _check(scan["nodes"][".git"] == row["pointer"], "checkout pointer changed")
        admin = common if row is base else project_mode._pointer(target / ".git", "gitdir: ")
        message = admin / "COMMIT_EDITMSG"
        if project_mode.present(message):
            draft = read_local_regular_file(message, 1024**2)
            _check(draft.strip() == _git(ledger, target, "log", "-1", "--format=%B"), "uncommitted message")
        _clean(ledger, target, scan)
        _unused(target, scan, ledger.budget)
        if row["id"] == base["result"]:
            _check(_git(ledger, target, "rev-parse", "HEAD") == base["original"].encode()
                   and _git(ledger, target, "rev-parse", "HEAD^{tree}") ==
                   _git(ledger, root, "rev-parse", "HEAD^{tree}"), "different accepted result")
        scans[row["id"]] = scan
    return scans


def accept(ledger, args):
    base = ledger.rows[args.id]
    _check(base.get("state") in ("pending", "accepted") and "trees" in base and
           args.result in [args.id, *base["trees"]], "expected issued clone and result")
    original = _git(ledger, Path(ledger.rows[args.result]["path"]), "rev-parse", "HEAD")
    base.update(accepted=args.revision, result=args.result, original=original.decode())
    scans = _prove(ledger, base)
    for token, scan in scans.items():
        ledger.rows[token].update(state="accepted", witness=_witness(scan))
    ledger.save()
    return {"id": args.id, "order": [*base["trees"], args.id]}


def verify(ledger, base):
    scans = _prove(ledger, base)
    _check(all(_witness(scan) == ledger.rows[token]["witness"] for token, scan in scans.items()),
           "checkout changed since acceptance")
    return scans


def retire(ledger, base):
    path = Path(base["path"])
    removed = []
    for row in _members(ledger, base):
        verify(ledger, base)
        target = Path(row["path"])
        admin = project_mode._pointer(target / ".git", "gitdir: ")
        base["removing"] = {"id": row["id"], "admin": str(admin)}
        ledger.save()
        _git(ledger, path, "worktree", "remove", "--", str(target))
        reconcile(ledger, base)
        removed.append(row["id"])
    scans = verify(ledger, base)
    ledger.discard(base, path, scans[base["id"]])
    return [*removed, base["id"]]


def reconcile(ledger, base):
    step = base["removing"]
    row, admin = ledger.rows[step["id"]], Path(step["admin"])
    target = Path(row["path"])
    if project_mode.present(target) and project_mode.present(admin):
        verify(ledger, base)
        del base["removing"]
    else:
        _check(not project_mode.present(target) and not project_mode.present(admin), "incomplete Git removal")
        base["trees"].remove(row["id"])
        del ledger.rows[row["id"]]
        del base["removing"]
        prefix = "worktrees/" + admin.name + "/"
        base["static"] = {k: v for k, v in base["static"].items() if not k.startswith(prefix)}
        base["witness"] = _witness(_prove(ledger, base)[base["id"]])
    ledger.save()
    return {"remaining": [*base["trees"], base["id"]]}
