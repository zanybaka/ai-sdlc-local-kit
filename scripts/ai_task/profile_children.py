"""The trusted launcher alone creates and reaps each fixed child. These receipts
do not cover grandchildren, inherited handles, VM shutdown or storage. Never
use them alone as a fence or reopen a lost launcher's interval from a file.
"""

from __future__ import annotations

import math
import os
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from ai_task.claude_attempt import _process
from ai_task.resource_journal import _encode


class Unconfirmed(RuntimeError):
    """The old interval must stay on hold."""


@dataclass(frozen=True)
class Exit:
    role: str
    pid: int
    code: int
    generation: str | None = None


def _refuse(message: str) -> None:
    raise Unconfirmed(message)


class Children:
    """One supervisor, no transfer of process handles and no competing waiters."""

    def __init__(self, roles: tuple[str, ...]):
        if (os.name != "posix" or type(roles) is not tuple or not roles
                or not all(type(role) is str and role for role in roles) or len(set(roles)) != len(roles)):
            raise Unconfirmed("expected a fixed list of unique roles")
        self._roles = roles
        self._parent = os.getpid(), threading.current_thread()
        self._children: dict[str, tuple[subprocess.Popen, int]] = {}
        self._generations: dict[str, str] = {}
        self._exits: dict[str, Exit] = {}
        self._closed = self._starting = self._lost = False

    def _check(self) -> None:
        if self._lost or self._parent != (os.getpid(), threading.current_thread()) or self._starting:
            raise Unconfirmed("child supervision lost")

    def start(self, role: str, launch: Callable[[], subprocess.Popen]) -> subprocess.Popen:
        self._check()
        if self._closed or role not in self._roles or role in self._children:
            raise Unconfirmed("unreserved child")
        self._starting = True
        try:
            process = launch()
            if (type(process) is not subprocess.Popen or process.returncode is not None
                    or process.pid <= 0 or any(pid == process.pid for _, pid in self._children.values())):
                _refuse("invalid child handle")
            self._children[role] = process, process.pid
            return process
        except BaseException:
            self._lost = True
            raise
        finally:
            self._starting = False

    def bind(self, role: str) -> str:
        """Pin a gated child before allowing its first effect. Any gap is terminal."""
        self._check()
        try:
            if self._closed or role not in self._children:
                _refuse("child registration lost")
            process, pid = self._children[role]
            info = _process(pid)
            generation = _encode({"pid": pid, "started": info.generation})
            if (info.parent != os.getpid() or process.pid != pid or process.returncode is not None
                    or self._generations.setdefault(role, generation) != generation):
                _refuse("child identity lost")
            return generation
        except BaseException as exc:
            self._lost = True
            if isinstance(exc, OSError):
                raise Unconfirmed("child registration failed") from exc
            raise

    def stop_admission(self) -> None:
        self._check()
        self._closed = True

    def collect(self, role: str, deadline: float) -> Exit:
        self._check()
        if not self._closed or role not in self._children or not math.isfinite(deadline):
            raise Unconfirmed("unconfirmed child set")
        if role in self._exits:
            return self._exits[role]
        process, pid = self._children[role]
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or process.pid != pid or process.returncode is not None:
                    _refuse("child exit not witnessed")
                # Popen.wait() may report success on ECHILD. Only a terminal
                # status consumed directly by this launcher counts.
                observed, status = os.waitpid(pid, os.WNOHANG)
                if observed == pid and (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
                    process.returncode = os.waitstatus_to_exitcode(status)
                    receipt = Exit(role, pid, process.returncode, self._generations.get(role))
                    self._exits[role] = receipt
                    return receipt
                if observed:
                    _refuse("nonterminal child status")
                time.sleep(min(0.02, remaining))
        except BaseException as exc:
            self._lost = True
            if isinstance(exc, OSError):
                raise Unconfirmed("child wait failed") from exc
            raise

    def exits(self) -> tuple[Exit, ...]:
        self._check()
        if not self._closed or self._exits.keys() != set(self._roles):
            raise Unconfirmed("incomplete exit receipts")
        return tuple(self._exits[role] for role in self._roles)
