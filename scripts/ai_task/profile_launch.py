"""Only the trusted installation selects the root and Git operation. The caller
must verify the protected package and bind this invocation to the interval.
An argv digest, directory or Launch object alone grants no project access.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ai_task import profile_confinement, profile_volume
from ai_task.profile_children import Unconfirmed
from ai_task.project_mode import LifecycleError

if TYPE_CHECKING:
    from ai_task.profile_queries import Plan


@dataclass(frozen=True)
class Launch:
    root: Path
    role: str
    argv: tuple[str, ...]
    cwd: Path
    variables: tuple[tuple[str, str], ...]

    @property
    def env(self) -> dict[str, str]:
        return dict(self.variables)


def _environment(runtime: Path) -> dict[str, str]:
    return {
        "GIT_EXEC_PATH": str(runtime / "bin"), "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
    }


def coordinator(root: Path, *, issuance: Plan | None = None, status_only: bool = False) -> Launch:
    """One installed worker, stdin socket, no client arguments or inherited environment."""
    if type(status_only) is not bool or (status_only and issuance is not None):
        raise Unconfirmed("unexpected status launch")
    command = profile_confinement.entry(root, role="status" if status_only else "coordinator")
    runtime = root.parents[2] / "runtime"
    try:
        outputs = profile_volume.outputs_only(runtime)
    except LifecycleError as exc:
        raise Unconfirmed("unverified coordinator package") from exc
    if outputs and (status_only or issuance is not None):
        raise Unconfirmed("unexpected output coordinator role")
    entry = runtime / "scripts/ai_task/profile_worker.py"
    if entry.resolve(strict=True) != entry or not entry.is_file():
        raise Unconfirmed("missing installed coordinator")
    env = _environment(runtime)
    env.update(HOME=str(root.parent / "home"), TMPDIR=str(root.parent / "home"),
               PATH=f"{runtime}/bin:{runtime}/python/bin:/usr/bin:/bin:/usr/sbin:/sbin")
    argv = (*command, "-I", "-B", "-S", str(entry))
    if outputs:
        argv += ("--outputs-trial",)
    if status_only:
        argv += ("--status-trial",)
    if issuance is not None:
        from ai_task.profile_queries import Plan

        if (type(issuance) is not Plan or issuance.root != root or issuance.operation != ""
                or type(issuance.base) is not str):
            raise Unconfirmed("unexpected coordinator Git plan")
        # Pin the order of the four inherited roles in this mode. Descriptor
        # numbers in the launcher are transient and never become client input.
        argv += ("--git-trial", issuance.task, issuance.run, issuance.base)
    return Launch(root, "coordinator", argv, root.parent, tuple(env.items()))


def _tree(root: Path, path: Path) -> bool:
    return path.parent == root / ".ai-task/worktrees" and bool(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", path.name))


def _fixed(root: Path, args: tuple[str, ...], cwd: Path) -> bool:
    if type(args) is not tuple or not all(type(a) is str for a in args):
        return False
    match args:
        case ("update-ref", "--stdin", "--create-reflog", "-m", reason):
            return cwd == root and bool(re.fullmatch(r"ai-task:issue:[0-9a-f]{32}", reason))
        case ("worktree", "add", "--quiet", "--no-checkout", target, branch):
            tree = Path(target)
            suffix = tree.name.split("-")[-1][:8]
            return (cwd == root and str(tree) == target and _tree(root, tree)
                    and bool(re.fullmatch(r"ai-task/[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}-" + re.escape(suffix), branch)))
        case ("read-tree", output, "HEAD"):
            prefix = "--index-output=" + str(root / ".ai-task/lifecycle") + "/"
            return _tree(root, cwd) and bool(re.fullmatch(re.escape(prefix) + r"[0-9a-f]{32}/new-index", output))
        case ("checkout-index", "-a"):
            return _tree(root, cwd)
        case _:
            return False


def git(root: Path, args: tuple[str, ...], *, cwd: Path | None = None) -> Launch:
    """Admit only the four planned issuance steps, bound to project or fresh worktree."""
    work = root if cwd is None else cwd
    if not _fixed(root, args, work):
        raise Unconfirmed("unsupported profile Git operation")
    command = profile_confinement.entry(root, role="git")
    runtime = root.parents[2] / "runtime"
    try:
        if profile_volume.outputs_only(runtime):
            raise Unconfirmed("output package has no Git writers")
    except (OSError, LifecycleError) as exc:
        raise Unconfirmed("unverified Git package") from exc
    env = _environment(runtime)
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
    return Launch(root, "git", (*command, *args), work, tuple(env.items()))


def checked(launch: Launch, role: str, *, issuance: Plan | None = None, status_only: bool = False) -> Launch:
    """Rebuild the invocation. Never execute the supplied strings or environment."""
    if (type(launch) is not Launch or launch.role != role or role not in ("git", "coordinator")
            or type(status_only) is not bool or ((issuance is not None or status_only) and role != "coordinator")):
        raise Unconfirmed("wrong profile launch role")
    try:
        # The sandbox prefix is exactly sandbox-exec -p PROFILE TARGET.
        expected = (coordinator(launch.root, issuance=issuance, status_only=status_only) if role == "coordinator"
                    else git(launch.root, launch.argv[4:], cwd=launch.cwd))
        if (expected == launch and expected.cwd.resolve(strict=True) == expected.cwd
                and expected.root.resolve(strict=True) == expected.root):
            return expected
    except (OSError, ValueError, LifecycleError) as exc:
        raise Unconfirmed("profile launch unavailable") from exc
    raise Unconfirmed("changed profile launch")


def vm(runtime: Path, out: Path, nonce: str) -> Launch:
    from ai_task.project_mode import _private

    root = runtime.parent
    if (re.fullmatch(r"/private/(var|tmp)/aitask-disk-[0-9a-f]{16}", str(root)) is None
            or runtime.name != "runtime" or runtime.resolve(strict=True) != runtime
            or out.parent.parent != root / "private" or out.name != "out"
            or re.fullmatch(r"[0-9a-f]{16}", out.parent.name) is None
            or out.resolve(strict=True) != out or not re.fullmatch("[0-9a-f]{32}", nonce)):
        raise Unconfirmed("foreign guest slot")
    _private(out, directory=True)
    runner = runtime / "vz-runner"
    media = (runner, runtime / "kernel", runtime / "initrd")
    with os.scandir(runtime) as entries:
        if {entry.name for entry in entries} != {path.name for path in media}:
            raise Unconfirmed("unexpected guest package")
    for path in media:
        if path.resolve(strict=True) != path or not path.is_file() or path.lstat().st_nlink != 1:
            raise Unconfirmed("untrusted guest package")
    # The owner authenticates the package and disk independently. Only the
    # already created medium needs data writes. Never allow creation or removal.
    rules = profile_confinement._rules(runtime, runner, out, installer=True)
    disk = profile_confinement._literal(out / "result.raw")
    rules += f'(allow file-write-data (literal {disk}))\n'
    rules += '(allow mach-lookup (xpc-service-name "com.apple.Virtualization.VirtualMachine"))\n'
    command = (profile_confinement.SANDBOX, "-p", rules, *map(str, media), str(out), nonce)
    return Launch(root, "vm", command, runtime, ())
