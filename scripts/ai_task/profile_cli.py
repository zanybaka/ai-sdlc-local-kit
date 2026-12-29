"""Only an acknowledgement leaves the disposable client. A local socket alone
cannot authenticate the installation or authorize a project operation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import time
from dataclasses import dataclass

from ai_task import profile_channel as ch

_FIXED = {
    ("init", "--ownership", "own"), ("init", "--force"),
    ("plan", "--json", "--auto-batch"), ("lifecycle", "status"),
    ("lifecycle", "migrate", "--plan"), ("lifecycle", "migrate", "--from-config"),
    ("lifecycle", "rollback"), ("resume-plan", "--json"),
    ("housekeeping", "--phase", "close", "--json", "--max-seconds", "30"),
    ("storage", "audit", "--json"),
}
_NAME = re.compile("[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
_HASH = re.compile("[0-9a-f]{64}")


OUTPUTS = tuple(
    ("project-outputs", "publish", "--name", "build", "--path", f"out/v{i}", "--source", "source",
     "--manifest", "files.json", "--attempt", "build", "--generation", str(i))
    for i in (1, 2)
)
OUTPUT_REVISIONS = (0, 0, 1, 2, 2)
_OUTPUT_INIT = ("init", "--ownership", "own", "--managed-outputs")


_QUEUE_INIT = ("init", "--ownership", "own", "--managed-queue")
_BOUNDED_CLOSE = ("housekeeping", "--phase", "close", "--json", "--max-seconds", "30",
                  "--max-runs", "1", "--max-entries")
QUEUE_DRAIN = (*_BOUNDED_CLOSE, "4096")
QUEUE_CLOSE = (*_BOUNDED_CLOSE, "120000")


def _generation(name: str, i: int) -> tuple[str, ...]:
    bulk = name == "build" and i <= 2
    path = f"out/v{i}" if name == "build" else f"feed/v{i}"
    evidence = ("--evidence", f"{path}/item-000001") if bulk and i == 1 else ()
    return ("project-outputs", "publish", "--name", name, "--path", path,
            "--source", f"source-{i}" if bulk else "source",
            "--manifest", f"source-{i}.json" if bulk else "files.json",
            "--attempt", "build", "--generation", str(i), *evidence)


QUEUE_OUTPUTS = tuple(_generation(name, i) for name, count in (("build", 28), ("feed", 5))
                      for i in range(1, count + 1))
# 29 short releases, 3 checks and 17 removal slices of the flat tree,
# plus one bounded pass before the complete inventory and its two retries.
DRAIN_LIMIT = 50
FINAL_REVISION = len(QUEUE_OUTPUTS) + DRAIN_LIMIT


def queue_init(argv: tuple[str, ...]) -> bool:
    return argv[:-1] == _QUEUE_INIT and re.fullmatch("[0-9a-f]{40}", argv[-1]) is not None


def queue_sequence(base: str) -> tuple[tuple[str, ...], ...]:
    return ((*_QUEUE_INIT, base), *QUEUE_OUTPUTS, *((QUEUE_DRAIN,) * DRAIN_LIMIT),
            QUEUE_CLOSE, QUEUE_CLOSE, QUEUE_CLOSE)


def queue_commands(project: str, base: str) -> tuple[Command, ...]:
    return tuple(Command(project, 1, 1, f"{min(step, FINAL_REVISION + 2):032x}",
                         min(max(step - 2, 0), FINAL_REVISION), argv)
                 for step, argv in enumerate(queue_sequence(base), 1))


def output_init(argv: tuple[str, ...]) -> bool:
    return argv[:-1] == _OUTPUT_INIT and re.fullmatch("[0-9a-f]{40}", argv[-1]) is not None


def output_sequence(base: str) -> tuple[tuple[str, ...], ...]:
    close = ("housekeeping", "--phase", "close", "--json", "--max-seconds", "30")
    return ((*_OUTPUT_INIT, base), *OUTPUTS, close, close)


def _allowed(argv: tuple[str, ...]) -> bool:
    if (argv in _FIXED or argv in OUTPUTS or output_init(argv) or queue_init(argv)
            or argv in QUEUE_OUTPUTS or argv in (QUEUE_DRAIN, QUEUE_CLOSE)):
        return True
    match argv:
        case ("run", task, "--isolated" | "--dry-run", "--run-id", run):
            return bool(_NAME.fullmatch(task) and _NAME.fullmatch(run))
        case ("lifecycle", "migrate", "--apply", plan):
            return bool(_HASH.fullmatch(plan))
        case ("lifecycle", "accept", "--run-id", run) | ("verify", "--run-id", run) | ("review", run, "--no-codex"):
            return bool(_NAME.fullmatch(run))
    return False


@dataclass(frozen=True)
class Command:
    project: str
    epoch: int
    admission: int
    operation: str
    revision: int
    argv: tuple[str, ...]

    def __post_init__(self) -> None:
        ch._require(ch._identifier(self.project) and ch._identifier(self.operation)
                    and ch._number(self.epoch) and ch._number(self.admission) and ch._number(self.revision, 0)
                    and type(self.argv) is tuple and all(type(word) is str for word in self.argv)
                    and _allowed(self.argv), "unsupported profile request")

    def body(self) -> dict:
        return {"version": 1, "project": self.project, "epoch": self.epoch, "admission": self.admission,
                "operation": self.operation, "revision": self.revision,
                "command": self.argv[0], "args": list(self.argv[1:])}

    def digest(self) -> bytes:
        return hashlib.sha256(ch._encode(self.body())).digest()

    @classmethod
    def parse(cls, body: dict) -> Command:
        ch._require(type(body) is dict and body.keys() == {
            "version", "project", "epoch", "admission", "operation", "revision", "command", "args",
        } and type(body["version"]) is int and body["version"] == 1 and type(body["args"]) is list)
        return cls(body["project"], body["epoch"], body["admission"], body["operation"], body["revision"],
                   (body["command"], *body["args"]))

    def parse_args(self) -> argparse.Namespace:
        from ai_task.cli import build_parser

        # The private reservation selects the initial policy. Keep it out
        # of the ordinary parser, including ordinary coordinator syntax.
        argv = self.argv[:3] if output_init(self.argv) or queue_init(self.argv) else self.argv
        args = build_parser(profile_syntax=True).parse_args(argv)
        ch._require(args.repo is None and args.command == self.argv[0] and args._coordinator is True)
        return args


def exchange_deadline(command: Command, limit: float, initial: float | None = None) -> float:
    # Only the two bulk publications and the final full inventory can need
    # more than a minute. Neither the installed lease nor the cleanup budget changes.
    ch._remaining(limit)
    if command.argv in (*QUEUE_OUTPUTS[:2], QUEUE_CLOSE):
        return min(limit, time.monotonic() + 300)
    return initial if initial is not None else ch._exchange_deadline(limit)


class CommandOwner(ch.TrialOwner):
    _parse = staticmethod(Command.parse)
    _command_deadline = staticmethod(exchange_deadline)


def response(request: Command, result: dict, replay: bool) -> dict:
    ch._require(type(result) is dict and type(replay) is bool)
    digest = hashlib.sha256(ch._encode(result)).hexdigest()
    return {"operation": request.operation, "request": request.digest().hex(), "code": 1,
            "held": "simulation_only", "result_sha256": digest, "result": result, "replay": replay}


def trial(args: list[str]) -> int:
    """An unconfirmed or malformed reply cannot even acknowledge the trial."""
    from ai_task import runs

    try:
        with runs.without_model_commands():
            return _trial(args)
    except runs.LifecycleError:
        return 2


def _trial(args: list[str]) -> int:
    try:
        ch._require(os.name == "posix" and 3 <= len(args) <= 18 and len(args[0]) <= 1024)
        ch._require(len(args) <= 8 or tuple(args[2:]) in (*OUTPUTS, *QUEUE_OUTPUTS, QUEUE_DRAIN, QUEUE_CLOSE))
        limit = float(args[1])
        initial = ch._exchange_deadline(limit)
        body = json.loads(args[0], object_pairs_hook=ch._unique)
        ch._require(type(body) is dict and ch._encode(body).decode() == args[0])
        request = Command.parse(body)
        ch._require(request.argv == tuple(args[2:]))
        deadline = exchange_deadline(request, limit, initial)
        with socket.socket(fileno=0) as peer:
            peer.set_inheritable(False)
            ch._require(peer.family == socket.AF_UNIX and peer.type == socket.SOCK_STREAM)
            request.parse_args()
            ch._send(peer, request.body(), deadline)
            reply = ch._receive(peer, deadline)
            expected = response(request, reply.get("result"), reply.get("replay"))
            ch._require(ch._encode(reply) == ch._encode(expected))
            ch._remaining(deadline)
        # The private channel carries the report. Never echo arbitrary reports
        # or a simulated "clean" on the operator's untrusted terminal.
        del expected["result"]
        print(ch._encode(expected).decode(), flush=True)
        return 1
    except (ch.Refused, OSError, ValueError, OverflowError, RecursionError):
        return 2
