"""A private launcher resolves operation names against its own approved plan.
The coordinator never supplies the target program or a host path. Even a
successful read requires a fresh confirmation of the admission.
"""

from __future__ import annotations

import base64
import os
import re
import selectors
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from ai_task import profile_channel as ch
from ai_task import profile_confinement as confinement
from ai_task import profile_owner as host
from ai_task import profile_scope as ps
from ai_task.profile_scope import _require
from ai_task.profile_writers import git_cwd
from ai_task.project_mode import LifecycleError
from ai_task.runs import planned_branch

_LIMIT = 512 << 10
_OUTPUT_REFS = ("for-each-ref", "--count=1", "--format=%(refname) %(objectname) %(symref)",
                "refs/ai-task", "refs/heads/ai-task")


@dataclass(frozen=True)
class Plan:
    root: Path
    task: str
    run: str
    base: str
    operation: str = ""

    def __post_init__(self):
        _require(self.root.is_absolute() and ".." not in self.root.parts and all(
            type(name) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", name)
            for name in (self.task, self.run)) and bool(re.fullmatch(r"[0-9a-f]{40}", self.base))
                 and bool(re.fullmatch(r"(?:[0-9a-f]{32})?", self.operation)),
            "invalid Git inspection plan")

    def binding(self) -> str:
        import hashlib

        return hashlib.sha256(ch._encode([self.task, self.run, self.base, self.operation])).hexdigest()

    def calls(self):
        tree = self.root / ".ai-task/worktrees" / self.run
        ref = "refs/heads/" + planned_branch(self.task, self.run)
        return {
            "head": (self.root, ("rev-parse", "--verify", "HEAD^{commit}")),
            "format": (self.root, ("check-ref-format", ref)),
            "symbolic": (self.root, ("symbolic-ref", "--quiet", "--no-recurse", ref)),
            "current": (self.root, ("symbolic-ref", "HEAD")),
            "linked": (self.root, ("symbolic-ref", f"worktrees/{self.run}/HEAD")),
            "trees": (self.root, ("worktree", "list", "--porcelain", "-z")),
            "branch": (self.root, ("for-each-ref", "--count=2", "--format=%(refname) %(objectname) %(symref)", ref)),
            "origin": (self.root, ("reflog", "show", "-1", "--format=%H %gs", ref)),
            "exists": (self.root, ("show-ref", "--exists", ref)),
            "files": (self.root, ("ls-tree", "-r", "-z", self.base)),
            "index": (tree, ("ls-files", "--stage", "-z")),
            **({"output_refs": (self.root, _OUTPUT_REFS)} if not self.operation else {}),
        }

    @property
    def staged(self):
        _require(bool(self.operation), "missing issuance operation")
        return self.root / ".ai-task/lifecycle" / self.operation / "new-index"

    def select(self, cwd: Path, args: tuple[str, ...], index: Path | None = None) -> str:
        if index is not None:
            _require((cwd, args) == self.calls()["index"] and index == self.staged,
                     "unapproved temporary index")
            return "staged"
        for name, pair in self.calls().items():
            if pair == (cwd, args):
                return name
        raise LifecycleError("unapproved Git inspection")

    def execute(self, name: str, deadline: float) -> tuple[int, bytes]:
        _require(type(name) is str and (name in self.calls() or name == "staged"), "unknown Git inspection")
        cwd, args = self.calls()["index" if name == "staged" else name]
        runtime = self.root.parents[2] / "runtime"
        binary = runtime / "bin/git"
        # Require the immutable installed Git, then narrow the sandbox to reads.
        confinement.entry(self.root, role="git")
        rules = confinement._rules(runtime, binary, self.root, installer=True)
        env = {"GIT_EXEC_PATH": str(binary.parent), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1",
               "GIT_NO_LAZY_FETCH": "1"}
        if name == "staged":
            _require(self.staged.resolve(strict=True) == self.staged and self.staged.is_file(), "unverified index")
            env["GIT_INDEX_FILE"] = str(self.staged)
        before = git_cwd(cwd)
        _require(os.getuid() == os.geteuid() != 0 and deadline > time.monotonic(), "inspection unavailable")
        with subprocess.Popen([confinement.SANDBOX, "-p", rules, binary, *args], cwd=cwd,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, close_fds=True) as process:
            try:
                output = _collect(process, deadline)
                code = process.wait(timeout=ch._remaining(deadline))
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
        _require(git_cwd(cwd) == before and time.monotonic() < deadline, "Git inspection changed")
        _require((code == 0 and not output[1]) or (name == "exists" and code == 2 and not output[0])
                 or (name == "symbolic" and code == 1 and not any(output)),
                 "Git inspection failed")
        if name == "head":
            _require(output[0] == (self.base + "\n").encode(), "unexpected Git HEAD")
        return code, output[0]


def _collect(process, deadline):
    output = [bytearray(), bytearray()]
    with selectors.DefaultSelector() as selector:
        for index, file in enumerate((process.stdout, process.stderr)):
            selector.register(file, selectors.EVENT_READ, index)
        while selector.get_map():
            for key, _ in selector.select(ch._remaining(deadline)):
                data = os.read(key.fd, 65536)
                if data:
                    output[key.data].extend(data)
                    _require(sum(map(len, output)) <= _LIMIT, "Git result too large")
                else:
                    selector.unregister(key.fileobj)
    return tuple(map(bytes, output))


def answer(plan: Plan, name: str, deadline: float) -> dict:
    code, data = plan.execute(name, deadline)
    return {"state": "inspected", "name": name, "code": code, "data": base64.b64encode(data).decode()}


def request(scope: ps.ProfileScope, plan: Plan, cwd: Path, args: tuple[str, ...],
            deadline: float, index: Path | None = None) -> tuple[int, bytes]:
    host.require_endpoint(scope)
    name = plan.select(cwd, args, index)
    limit = min(deadline, scope._deadline)
    context, reply = scope._platform._exchange({"state": "inspect", "name": name, "plan": plan.binding()}, limit)
    code, encoded = reply["code"], reply["data"]
    _require(type(code) is int and (code == 0 or (name == "exists" and code == 2) or (name == "symbolic" and code == 1))
             and type(encoded) is str, "invalid Git reply")
    host._same(reply, context | {"state": "inspected", "name": name, "code": code, "data": encoded})
    data = base64.b64decode(encoded, validate=True)
    _require(len(data) <= _LIMIT and (code == 0 or not data), "invalid Git output")
    host.require_endpoint(scope)
    ch._remaining(limit)
    return code, data

_active: ContextVar[tuple | None] = ContextVar("profile_git_inspection", default=None)


@contextmanager
def route(scope: ps.ProfileScope, plan: Plan):
    from ai_task.profile_commands import roots

    host.require_endpoint(scope)
    binding = scope._interval.registration
    _require(_active.get() is None and roots(plan.root) == (binding.root, binding.common_git),
             "wrong inspection binding")
    token = _active.set((scope, plan))
    try:
        yield
        host.require_endpoint(scope)
    finally:
        _active.reset(token)


def consult(cwd, args, timeout, *, index=None, data=None) -> tuple[int, bytes] | None:
    if (active := _active.get()) is None:
        return None
    scope, plan = active
    _require(data is None and scope is ps._current.get(), "invalid inspection input")
    return request(scope, plan, cwd, args, time.monotonic() + timeout, index)


def output_refs(root: Path, *, deadline: float) -> bytes | None:
    """Ask the installed owner for the first conflicting ref. Only local callers may fall back to Git."""
    from ai_task.maintenance_budget import bounded_deadline, charge_git

    current = ps._current.get()
    if (active := _active.get()) is None:
        _require(current is None or type(current._platform) is not host._Remote, "missing owner inspection route")
        return None
    scope, plan = active
    _require(scope is current and type(plan) is Plan and not plan.operation, "invalid output inspection")
    charge_git()
    with host._transport():
        code, raw = request(scope, plan, root, _OUTPUT_REFS, bounded_deadline(deadline))
        _require(code == 0, "output inspection failed")
        return raw
