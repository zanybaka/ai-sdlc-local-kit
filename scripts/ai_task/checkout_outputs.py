"""Creation receipts for ordinary v2 checkout products. Never adopt existing paths."""

from __future__ import annotations

import os
import re
import stat
import sys
import time
from pathlib import Path

from ai_task import dependency_tree, issuance, migration_copy, tree_archive, verify
from ai_task.issuance import _check, _digest, _hash
from ai_task.local_storage import decode_evidence, read_local_regular_file
from ai_task.project_mode import LifecycleError, _private, present
from ai_task.publication import _directory, _relative
from ai_task.worktree_maintenance import _keep_paths

_ERRORS = (LifecycleError, OSError, ValueError, TypeError, KeyError, RecursionError)
_MAX_ENTRIES = 90000
_MAX_BYTES = 2 * 1024**3


def _recipe(root):
    recipe = issuance.read_issue_config(root).get("checkout_outputs")
    if recipe is None:
        return None
    _check(sys.platform == "darwin" and isinstance(recipe, dict)
           and set(recipe) == {"dependencies", "inputs", "builds", "verify_profile", "post_checkout_sha256"}
           and re.fullmatch("[0-9a-f]{64}", recipe["post_checkout_sha256"])
           and verify.VERIFY_RECEIPT_ID.fullmatch(recipe["verify_profile"]), "invalid checkout output recipe")
    for group in ("dependencies", "builds", "inputs"):
        names = recipe[group]
        _check(isinstance(names, list) and len(names) <= 128 and all(isinstance(n, str) for n in names)
               and len(set(names)) == len(names), "invalid checkout output paths")
        for name in names:
            parts = _relative(name).parts
            _check(len(parts) <= 32 and all(re.fullmatch(r"[a-zA-Z0-9_@.+-]+", part) for part in parts)
                   and not {".ai-task", "node_modules", "dist"}.intersection(p.casefold() for p in parts[:-1])
                   and (group == "inputs" or parts[-1] == ("node_modules" if group == "dependencies" else "dist")),
                   "unsupported checkout output path")
    _check("node_modules" in recipe["dependencies"] and {"package.json", "pnpm-lock.yaml"} <= set(recipe["inputs"]),
           "missing frozen pnpm inputs")
    return recipe


def _hook(tree, deadline):
    raw = tree_archive.git(tree, "rev-parse", "--path-format=absolute", "--git-path", "hooks", deadline=deadline)
    path = Path(os.fsdecode(raw.removesuffix(b"\n"))) / "post-checkout"
    _check(path.is_absolute() and os.access(path, os.X_OK), "post-checkout unavailable")
    _check(not present(path.with_name("post-index-change")), "additional checkout producer")
    tree_archive._check_config(tree, deadline, allow_shared=True)
    return _hash(issuance._input(path, 1024**2))


def _inputs(tree, recipe, revision, deadline, *, external=False):
    """Match declared bytes to Git. Never omit tracked content even if the index later changes."""
    paths = recipe["dependencies"] + recipe["builds"]
    listing = tree_archive.git(tree, "ls-tree", "-r", "-z", revision, deadline=deadline)
    tracked = {}
    for entry in listing.split(b"\0")[:-1]:
        fields, raw = entry.split(b"\t", 1)
        name = os.fsdecode(raw)
        tracked[name] = fields.split()
    index = tree_archive.git(tree, "ls-files", "-z", deadline=deadline)
    names = set(tracked) | {os.fsdecode(n) for n in index.split(b"\0")[:-1]}
    _check(len(names) <= 2 * tree_archive._LIMIT, "checkout input bound")
    attributes = tree_archive.git(tree, "check-attr", "--stdin", "-z", "filter", deadline=deadline,
                                  data=b"".join(os.fsencode(n) + b"\0" for n in tracked))
    values = attributes.split(b"\0")[2::3]
    _check(len(values) == len(tracked) and set(values) <= {b"unspecified", b"unset"},
           "additional checkout filter")
    roots = {name.casefold() for name in paths}
    if external:
        roots.add(".ds_store")
    ignored = tree_archive.git(tree, "check-ignore", "--no-index", "-z", "--stdin",
                               data=b"".join(os.fsencode(n + "/") + b"\0" for n in paths), deadline=deadline)
    _check(ignored.split(b"\0")[:-1] == [os.fsencode(n + "/") for n in paths], "checkout outputs must be ignored")
    for name in names:
        parts = name.casefold().split("/")
        _check(not any("/".join(parts[:n]) in roots for n in range(1, len(parts) + 1)), "tracked checkout output")
        if parts[-1] in ("package.json", "pnpm-workspace.yaml", ".npmrc", ".pnpmfile.cjs"):
            _check(name in recipe["inputs"], "undeclared pnpm input")
    inputs = {}
    for name in recipe["inputs"]:
        raw = issuance._input(tree / name, 8 * 1024**2)
        _check(tracked[name][1:] == [b"blob", tree_archive._oid("blob", raw).encode()], "checkout input changed")
        inputs[name] = _hash(raw)
    _check(any(Path(n).name == "post-checkout" and sha == recipe["post_checkout_sha256"]
               for n, sha in inputs.items()), "missing tracked post-checkout recipe")
    return _digest(inputs)


def _products(tree, recipe, group, deadline, *, finder=None):
    """Scan without following links. Resolve pnpm links only in the combined workspace inventory."""
    entries, stamps = {}, {}
    total = 0
    device = tree.stat().st_dev
    packages = {str(Path(n).parent) for n in recipe["inputs"] if Path(n).name == "package.json"} - {"."}
    roots = recipe[group]
    for name in packages | set(roots):
        for parent in Path(name).parents:
            if parent != Path("."):
                entries[str(parent)] = ["dir"]
        entries[name] = ["dir"]

    def observe(relative, info, gid, provenance):
        nonlocal total
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
        _check(info.st_dev == device and len(stamps) < _MAX_ENTRIES and total <= _MAX_BYTES
               and len(Path(relative).parts) <= 128, "generated checkout output exceeds inspection bounds")
        stamps[str(Path(folder) / relative)] = [tree_archive._identity(info), gid, provenance.hex()]

    for folder in roots:
        path = tree / folder
        with _directory(tree, path):
            rows = dependency_tree.scan(path, deadline, partial=True, observe=observe, finder=finder)
            if finder:
                entries[folder] = ["dir", stat.S_IMODE(path.stat().st_mode), path.stat().st_gid, stamps[folder][2]]
        _check(rows and any(item[0] != "dir" for item in rows.values()), "empty checkout output")
        for name, item in rows.items():
            _check(group == "dependencies" or item[0] != "link", "link in build output")
            if Path(name).name == "HEAD":
                _check(not all(str(Path(name).parent / sibling) in rows for sibling in ("objects", "refs")),
                       "nested bare repository in output")
            entries[f"{folder}/{name}"] = item
    dependency_tree._links(entries, allowed=lambda target: target in packages or any(
        target.startswith(folder + "/") for folder in roots))
    result = {"digest": _digest([entries, stamps]), "entries": len(stamps), "bytes": total}
    if finder:
        result.update(contents=_digest(entries), finder=sum(Path(name).name == ".DS_Store" for name in entries))
        if group == "dependencies":
            paths = ("node_modules/.vite", "node_modules/.vite-temp")
            cache = {name: item for name, item in entries.items()
                     if any(name == p or name.startswith(p + "/") for p in paths)}
            if cache:
                parents = (*paths, "node_modules/.vite/vitest")
                outputs = [p for p in cache if re.fullmatch(r"node_modules/\.vite/vitest/[0-9a-f]{40}/results\.json", p)]
                _check(len(outputs) == 1 and len(cache) == 5 and cache[outputs[0]][0] == "file"
                       and all(cache[p][0] == "dir" for p in (*parents, outputs[0].rsplit("/", 1)[0])),
                       "unrecognized Vitest cache")
                result["vitest"] = {"entries": len(cache), "bytes": cache[outputs[0]][5],
                                    "sha256": cache[outputs[0]][2]}
    return result


def before_checkout(root, row, deadline):
    if not row["policy"].get("workflow"):
        return None
    try:
        recipe = _recipe(root)
        if recipe is None:
            return None
        _check(_hook(root, deadline) == recipe["post_checkout_sha256"], "unexpected post-checkout")
        return recipe
    except _ERRORS:
        return {}


def after_checkout(tree, row, recipe, deadline):
    """Called only for the successful Git producer admitted on an empty directory."""
    try:
        _check(recipe and _hook(tree, deadline) == recipe["post_checkout_sha256"], "unexpected post-checkout")
        inputs = _inputs(tree, recipe, row["policy"]["base"], deadline)
        return {"recipe": _digest(recipe), "resource": row["resource_id"], "owner": row["producer"],
                "inputs": inputs, "dependencies": _products(tree, recipe, "dependencies", deadline)}
    except _ERRORS:
        return {"unverified": True}


def before_verify(root, tree, profile):
    try:
        recipe = _recipe(root)
        if recipe and profile == recipe["verify_profile"] and recipe["builds"]:
            for name in recipe["builds"]:
                with _directory(tree, (tree / name).parent):
                    _check(not present(tree / name), "pre-existing build")
            return recipe
    except _ERRORS:
        pass
    return None


def cache_paths(recipe):
    return tuple(str(Path(name).with_name("tsconfig.tsbuildinfo")) for name in recipe["builds"])


def fresh_caches(root, tree, recipe):
    """Only the registered fresh build may produce an automatically disposable cache."""
    settings = issuance.read_issue_config(root).get("archive_retirement")
    if settings != {"automatic": True, "typescript_build_info": True}:
        return ()
    return tuple(name for name in cache_paths(recipe) if not present(tree / name))


def cache_hashes(tree, names):
    try:
        return {name: _hash(issuance._input(tree / name, 4 * 1024**2)) for name in names if present(tree / name)}
    except _ERRORS:
        return {}


def after_verify(tree, recipe, receipt, transition):
    try:
        evidence = receipt["recipe_evidence"]
        _check(all(step["outcome"] == "fresh" for step in evidence["steps"]), "reused build")
        return {"recipe": _digest(recipe), "transition": transition, "checkout": receipt["checkout"],
                "producer": _digest(evidence), "report": receipt["report_sha256"],
                "builds": _products(tree, recipe, "builds", time.monotonic() + 60)}
    except _ERRORS:
        return {"unverified": True}


def registration(store, run, *, external=False):
    root = store.project.root
    row = store.resource(run["worktree_resource"])
    issue = store.find_operation(row["resource_id"], "issue", 1)
    marker = store.project.directory / issue["operation_id"] / "exit.json"
    raw = read_local_regular_file(marker, 16384, expected=_private(marker))
    _check(_hash(raw) == row["identity"]["exit"], "checkout producer changed")
    installed = decode_evidence(raw).get("checkout_outputs")
    if installed is None:
        return None
    recipe = _recipe(root)
    _check(recipe and installed.get("recipe") == _digest(recipe) and installed.get("resource") == row["resource_id"]
           and installed.get("owner") == run["id"] == row["producer"] and row["path"] == run["worktree_path"],
           "unconfirmed checkout output producer")
    policy, identity = issuance.read_issue_policy(root, row["policy"]["policy"], detect_stacks=False)
    paths = recipe["dependencies"] + recipe["builds"]
    if external:
        paths.append(".DS_Store")
    for keep in _keep_paths(policy["cleanup"], run):
        key = migration_copy._key(keep)
        _check(not any(Path(key).is_relative_to(name.lower()) or Path(name.lower()).is_relative_to(key)
                       for name in paths), "protected checkout output")
    receipt = run["verify_checkout_receipt"]
    result = {"recipe": recipe, "installation": installed}
    if recipe["builds"]:
        build = receipt.get("checkout_outputs", {})
        proof = receipt.get("recipe_evidence")
        _check(proof and (proof["policy"], proof["policy_sha256"]) == identity
               and verify._verify_recipe_evidence_current(root, proof, verify._configured_verify_report(root, run["id"], run),
                                                         receipt["require_proof"])
               and receipt["profile"] == recipe["verify_profile"] and build.get("recipe") == _digest(recipe)
               and build["transition"] == run["transition_id"] and build["checkout"] == receipt["checkout"]
               and build["producer"] == _digest(proof) and build["report"] == receipt["report_sha256"]
               and all(step["outcome"] == "fresh" for step in proof["steps"]), "unconfirmed Verify build")
        result["build"] = build
    return result


def check(tree, registration, revision, deadline, *, external=None):
    recipe = registration["recipe"]
    installed = registration["installation"]
    _check(_hook(tree, deadline) == recipe["post_checkout_sha256"], "post-checkout changed")
    _check(_inputs(tree, recipe, revision, deadline, external=external is not None) == installed["inputs"],
           "pnpm inputs changed")
    if external is None:
        _check(_products(tree, recipe, "dependencies", deadline) == installed["dependencies"],
               "installed dependencies changed")
    if recipe["builds"]:
        _check(_products(tree, recipe, "builds", deadline) == registration["build"]["builds"],
               "Verify build changed")

    if external is not None:
        return _compare_restore(tree, recipe, external, deadline, installed["dependencies"])


def _finder(path, info, base, provenance, deadline):
    """Only for a separately restored snapshot. Bind Finder flags and raw attributes too."""
    import ctypes

    from ai_task.mac_isolation import _without_acl

    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid()
           and not info.st_mode & 0o7000 and info.st_flags in (0, stat.UF_HIDDEN),
           "unsafe Finder metadata")
    _without_acl(path)
    lib = migration_copy._darwin()
    buf = ctypes.create_string_buffer(512)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        fd = stream.fileno()
        migration_copy._same(info, os.fstat(fd))
        size = lib.flistxattr(fd, buf, len(buf), 0x20)
        _check(size >= 0, "cannot inspect Finder attributes")
        attrs = {}
        for name in buf.raw[:size].split(b"\0")[:-1]:
            _check(name in (b"com.apple.FinderInfo", b"com.apple.provenance"), "unsupported Finder attribute")
            length = lib.fgetxattr(fd, name, buf, len(buf), 0, 0)
            _check(length > 0, "cannot read Finder attribute")
            attrs[name.decode()] = buf.raw[:length].hex()
    with migration_copy._directory(path.parent, deadline) as parent:
        stamp = migration_copy._metadata(parent)[1].hex()
    provenance[path.relative_to(base).as_posix()] = (attrs.pop("com.apple.provenance", None), stamp, info.st_size)
    raw = read_local_regular_file(path, 1024**2, expected=info)
    _check(len(raw) >= 20 and raw[:8] == b"\0\0\0\1Bud1" and raw[8:12] == raw[16:20],
           "unrecognized Finder metadata")
    return ["file", stat.S_IMODE(info.st_mode), _hash(raw), info.st_gid, info.st_flags, attrs]


def _compare_restore(tree, recipe, backup, deadline, registered):
    from ai_task.external_worktrees import _separate
    from ai_task.local_storage import linked_worktree_registration

    root = tree.parents[2]
    _check(backup.is_absolute() and backup.resolve(strict=True) == backup
           and not backup.is_relative_to(root) and not root.is_relative_to(backup),
           "choose a separate absolute restore directory")
    _separate(root, backup)
    admin, _ = linked_worktree_registration(root, tree)
    for path in (tree, admin):
        _separate(path, backup / path.relative_to(root))
    products = (*recipe["dependencies"], *recipe["builds"])

    def snapshot(base):
        source, control = base / tree.relative_to(root), base / admin.relative_to(root)
        with migration_copy._directory(source, deadline), migration_copy._directory(control, deadline):
            marker = source / ".git"
            note = source / ".DS_Store"
            provenance = {}

            def observe(path, stat_info):
                return _finder(path, stat_info, source, provenance, deadline)

            finder = observe(note, note.lstat()) if present(note) else None
            deps = _products(source, recipe, "dependencies", deadline, finder=observe)
            builds = _products(source, recipe, "builds", deadline, finder=observe) if recipe["builds"] else {}
            files, _, ids = tree_archive._scan(source, deadline=deadline, checkout=True, products=products,
                                               external_finder=bool(finder))
            private, _, private_ids = tree_archive._scan(control, deadline=deadline)
            attrs = {}
            info = tree_archive._metadata(marker, source.stat().st_dev, attrs)
            pointer = read_local_regular_file(marker, 16384, expected=info)
            content = _digest([files, private, deps["contents"], builds.get("contents"), finder,
                               stat.S_IMODE(info.st_mode), attrs.get(marker), _hash(pointer)])
            identity = _digest([ids, private_ids, tree_archive._identity(info), deps, builds, provenance,
                                tree_archive._identity(note.lstat()) if finder else None])
            return content, identity, deps, bool(finder), provenance

    content, source, deps, finder, original = snapshot(root)
    restored, copy, _, _, recovered = snapshot(backup)
    _check_finder_provenance(original, recovered)
    _check(content == restored, "independent restore differs from checkout or Git administration")
    added = sum(row[2] for path, row in original.items() if path != ".DS_Store")
    cache = deps.get("vitest", {"entries": 0, "bytes": 0})
    _check(deps["finder"] and deps["finder"] == len(original) - int(finder)
           and deps["entries"] == registered["entries"] + deps["finder"] + cache["entries"]
           and deps["bytes"] == registered["bytes"] + added + cache["bytes"],
           "dependency counts or sizes differ beyond Finder metadata and Vitest results")
    return {"contents": content, "source": source, "restore": copy, "root_finder": finder,
            "root_finder_bytes": original[".DS_Store"][2] if finder else 0,
            "dependencies": deps, "location": _hash(os.fsencode(backup))}


def _check_finder_provenance(original, recovered):
    _check(original.keys() == recovered.keys(), "different Finder file set")
    for path, (before, _, _) in original.items():
        after, parent, _ = recovered[path]
        _check(before == after or (before is None and after and after == parent),
               "Finder provenance lost or changed")
