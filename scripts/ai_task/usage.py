"""Native Codex/ZCode stage observations, separate from quota reservations.

Only numeric counters and explicit attribution survive parsing. The small SQLite
ledger is independent of run pruning; unique native sessions prevent counting an
import twice or attributing the same session to two stages.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ai_task._shared import app_path, now
from ai_task.local_storage import require_local_metadata

USAGE_STAGES = ("planning", "implementation", "independent_review")
USAGE_MAX_BYTES = 16 * 1024 * 1024
USAGE_MAX_ROWS = 10000
_COUNTERS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
             "output_tokens", "reasoning_output_tokens", "total_tokens", "model_requests")
_SELECTION_FIELDS = ("effective_model", "effective_effort")


class _UsageSelectionConflict(ValueError):
    """Two observations disagree on the effective provider selection."""


def _label(value: Any, *, model: bool = False) -> str | None:
    if value is None:
        return None
    pattern = r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,159}" if model else r"[A-Za-z0-9][A-Za-z0-9_.:@+-]{0,159}"
    if not isinstance(value, str) or not re.fullmatch(pattern, value):
        raise ValueError("usage metadata must be a short identifier, not free text or a path")
    return value


def _count(value: Any) -> int | None:
    if value is None:
        return None
    if type(value) is not int or value < 0 or value > 2**63 - 1:
        raise ValueError("usage counters must be non-negative integers")
    return value


def _read_source(path: Path) -> bytes:
    # O_NONBLOCK prevents an explicit import of a FIFO from hanging the caller.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    info = require_local_metadata(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("usage source must be a regular local file")
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > USAGE_MAX_BYTES:
            raise ValueError("usage source must be a regular file of at most 16 MiB")
        raw = stream.read(USAGE_MAX_BYTES + 1)
    if len(raw) > USAGE_MAX_BYTES:
        raise ValueError("usage source exceeded 16 MiB while reading")
    return raw


def parse_native_usage(raw: bytes, provider: str) -> dict[str, Any]:
    """Parse one complete CLI invocation, never text inside an assistant answer."""
    result: dict[str, Any] = {
        "native_session_id": None, "native_turn_id": None, "native_trace_id": None,
        "effective_model": None, "effective_effort": None, "cli_version": None,
        "source_last_at": None,
        "tokens": dict.fromkeys(_COUNTERS), "usage_status": "missing",
        "reason": "no native usage summary", "source_format": None,
    }
    text = raw.decode("utf-8")
    if provider == "codex":
        result["source_format"] = "codex-exec-jsonl"
        completions = []
        sessions = set()
        rollout_usage = None
        models = set()
        efforts = set()
        failed = False
        # records are LF-delimited only. str.splitlines() also
        # splits U+0085/U+2028/U+2029, which are legal characters inside JSON
        # string values, so a valid native record failed to import. One
        # optional trailing \r per record keeps CRLF files readable; a blank
        # line stays blank, and a malformed actual record still refuses.
        # Blank means supported JSON ASCII whitespace only (space, tab, CR):
        # a standalone U+0085/U+2028/U+2029 record is whitespace to
        # str.strip() but invalid JSON outside a string, so it refuses
        # instead of being silently skipped.
        for raw_line in text.split("\n"):
            line = raw_line.removesuffix("\r")
            if not line.strip(" \t\r"):
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise TypeError("Codex JSONL events must be objects")
            kind = event.get("type")
            payload = event.get("payload")
            if kind == "session_meta" and isinstance(payload, dict):
                sessions.add(_label(payload.get("id")))
                result["cli_version"] = _label(payload.get("cli_version"))
                result["source_format"] = "codex-rollout-jsonl"
            elif kind == "turn_context" and isinstance(payload, dict):
                models.add(_label(payload.get("model"), model=True))
                efforts.add(_label(payload.get("effort")))
            elif kind == "event_msg" and isinstance(payload, dict) and payload.get("type") == "token_count":
                info = payload.get("info")
                if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                    current = {key: _count(info["total_token_usage"].get(key)) for key in _COUNTERS}
                    if rollout_usage and any(current[k] is not None and rollout_usage[k] is not None
                                             and current[k] < rollout_usage[k] for k in _COUNTERS):
                        raise ValueError("cumulative Codex counters reset; import is ambiguous")
                    rollout_usage = current
                    result["source_last_at"] = event.get("timestamp")
            if kind == "thread.started":
                sessions.add(_label(event.get("thread_id")))
            elif kind == "turn.completed":
                completions.append(event.get("usage"))
            elif kind in {"turn.failed", "error"}:
                failed = True
        if len(sessions) > 1 or len(completions) > 1:
            raise ValueError("import exactly one Codex invocation, not combined sessions or turns")
        result["native_session_id"] = next(iter(sessions), None)
        if result["source_format"] == "codex-rollout-jsonl":
            if completions or len(models) > 1 or len(efforts) > 1:
                raise ValueError("Codex rollout mixes invocations or model/effort selections")
            result["effective_model"] = next(iter(models), None)
            result["effective_effort"] = next(iter(efforts), None)
            if rollout_usage is None:
                return result
            result["tokens"] = rollout_usage
            # A rollout is a snapshot and cannot prove that the session is over.
            result["usage_status"] = "partial"
            result["reason"] = "cumulative session snapshot; pass an observed finish boundary for completion"
            return result
        if not completions or not isinstance(completions[0], dict):
            return result
        usage = completions[0]
        result["tokens"] = {key: _count(usage.get(key)) for key in _COUNTERS}
        result["usage_status"] = "partial" if failed else "observed"
        result["reason"] = "failed invocation with reported counters" if failed else None
    elif provider == "zcode":
        result["source_format"] = "zcode-json"
        payload = json.loads(text)
        if not isinstance(payload, dict) or not isinstance(payload.get("response"), str):
            raise ValueError("ZCode source must be one native JSON response")
        result["native_session_id"] = _label(payload.get("sessionId"))
        result["native_turn_id"] = _label(payload.get("turnId"))
        # the trace id is part of the canonical invocation identity; the
        # database records carry it too, so one invocation never counts twice.
        result["native_trace_id"] = _label(payload.get("traceId"))
        # The final usage belongs to the last submission in multi-turn mode.
        # Context occupancy in projection.totalTokenCount is never spend.
        if payload.get("turnResponses") is not None:
            raise ValueError("multi-turn ZCode summaries cannot be attributed as one stage invocation")
        usage = payload.get("usage")
        if not isinstance(usage, dict) or usage.get("source") != "provider":
            return result
        names = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
                 "cached_input_tokens": "cacheReadTokens", "cache_write_input_tokens": "cacheWriteTokens",
                 "reasoning_output_tokens": "reasoningTokens", "total_tokens": "totalTokens",
                 "model_requests": "modelRequestCount"}
        result["tokens"] = {key: _count(usage.get(native)) for key, native in names.items()}
        result["usage_status"] = "observed"
        result["reason"] = None
    else:
        raise ValueError("usage supports Codex and ZCode only")
    tokens = result["tokens"]
    for subset, total in (("cached_input_tokens", "input_tokens"), ("reasoning_output_tokens", "output_tokens")):
        if tokens[subset] is not None and tokens[total] is not None and tokens[subset] > tokens[total]:
            raise ValueError("native token breakdown exceeds its total")
    if tokens["input_tokens"] is None or tokens["output_tokens"] is None:
        result["usage_status"] = "partial"
        result["reason"] = "native summary lacks input or output counters"
    if provider == "codex" and tokens["input_tokens"] is not None and tokens["output_tokens"] is not None:
        tokens["total_tokens"] = tokens["input_tokens"] + tokens["output_tokens"]
    return result


def _duration(started_at: str | None, finished_at: str | None) -> float | None:
    values = []
    for stamp in (started_at, finished_at):
        if stamp is None:
            values.append(None)
            continue
        try:
            parsed = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except (ValueError, TypeError, AttributeError):
            raise ValueError("usage timestamps need a timezone-aware ISO date") from None
        if parsed.utcoffset() is None:
            raise ValueError("usage timestamps need a timezone")
        values.append(parsed)
    if None in values:
        return None
    seconds = (values[1] - values[0]).total_seconds()
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("usage finish must follow start")
    return seconds


# a SQLite row LIMIT is not an execution bound — an ORDER BY still
# scans the whole table and a substring match still walks every row — and the
# connect ``timeout`` only bounds lock waits, not query work. Every capture,
# baseline read or report snapshot shares one deadline/VM-step budget across
# all of its connections (native schema, history window, per-turn requests,
# ledger lookups and alias validation alike). Interruption surfaces as
# sqlite3.OperationalError, which the callers already translate into
# incomplete/unknown evidence — never a fabricated result. An OS filesystem
# stall is outside SQLite's reach, so the local-metadata checks stay and no
# hard I/O deadline is claimed.
_SQLITE_DEADLINE_SECONDS = 2.0
_SQLITE_WORK_STEPS = 2_000_000
_SQLITE_PROGRESS_TICKS = 1000
_SQLITE_SCHEMA_LIMIT = 256
_SQLITE_COLUMN_LIMIT = 512


class _SqlBudget:
    """Shared deadline and VM-step cap for one capture/baseline read."""

    def __init__(self, seconds: float | None = None,
                 steps: int | None = None) -> None:
        # Module bounds resolve at construction so tests can pin them.
        self.deadline = time.monotonic() + (
            _SQLITE_DEADLINE_SECONDS if seconds is None else seconds
        )
        self.steps = _SQLITE_WORK_STEPS if steps is None else steps

    def remaining(self) -> float:
        return max(0.0, self.deadline - time.monotonic())

    def check(self) -> None:
        if self.steps <= 0 or time.monotonic() >= self.deadline:
            raise sqlite3.OperationalError(
                "bounded native usage read exhausted its deadline/work budget"
            )

    def handler(self) -> int:
        self.steps -= _SQLITE_PROGRESS_TICKS
        return (
            0
            if self.steps > 0 and time.monotonic() < self.deadline
            else 1
        )


def _database(root: Path, budget: _SqlBudget | None = None) -> sqlite3.Connection:
    directory = app_path(root) / "usage"
    path = directory / "usage.sqlite3"
    if app_path(root).is_symlink() or directory.is_symlink() or path.is_symlink():
        raise ValueError("usage storage must not be a symlink")
    directory.mkdir(parents=True, exist_ok=True)
    require_local_metadata(directory)
    if path.exists():
        require_local_metadata(path)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("usage storage must be a regular local file")
    finally:
        os.close(fd)
    timeout = min(1.0, budget.remaining()) if budget else 1.0
    db = sqlite3.connect(path, timeout=timeout)
    if budget:
        db.set_progress_handler(budget.handler, _SQLITE_PROGRESS_TICKS)
    # WAL lets the read-only report hold one consistent snapshot
    # transaction without starving a concurrent writer — a receipt fold
    # committed mid-report commits alongside the held read, which then sees
    # an honest before- or after-state, never a mix. Journal mode persists in
    # the file: the first uncontended connection sets it, and a connection
    # that loses the race simply proceeds — the busy timeout below keeps the
    # same rollback-journal serialization the writers already had.
    try:
        db.execute("PRAGMA journal_mode=WAL")
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc):
            raise
    db.execute("CREATE TABLE IF NOT EXISTS observations (id TEXT PRIMARY KEY, native_key TEXT UNIQUE, sample TEXT NOT NULL)")
    # alternate identity keys (session+turn, session+trace) persist
    # atomically with the observation, so a lookup by any jointly known alias
    # finds the same invocation in either ingestion order — not just the
    # canonical key that happened to be stored first.
    db.execute("CREATE TABLE IF NOT EXISTS observation_aliases (alias TEXT PRIMARY KEY, observation_id TEXT NOT NULL)")
    db.execute("CREATE INDEX IF NOT EXISTS observation_aliases_by_id ON observation_aliases(observation_id)")
    return db


def record_usage(root: Path, source: Path, *, provider: str, task_id: str,
                 stage: str, attempt_id: str, run_id: str | None = None,
                 session_id: str | None = None, requested_model: str | None = None,
                 requested_effort: str | None = None, cli_version: str | None = None,
                 started_at: str | None = None, finished_at: str | None = None,
                 exit_code: int | None = None, automatic: bool = False,
                 zcode_invocation: tuple[dict[str, Any], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Commit one observation atomically; replay is idempotent, relabeling fails."""
    if stage not in USAGE_STAGES or provider not in {"codex", "zcode"}:
        raise ValueError("unsupported usage stage or provider")
    labels = {key: _label(value, model=key == "requested_model") for key, value in {
        "task_id": task_id, "run_id": run_id, "attempt_id": attempt_id,
        "session_id": session_id, "requested_model": requested_model,
        "requested_effort": requested_effort, "cli_version": cli_version,
    }.items()}
    duration = _duration(started_at, finished_at)
    raw = b""
    try:
        raw = _read_source(source)
        parsed = parse_native_usage(raw, provider)
    except (OSError, ValueError, TypeError, UnicodeError):
        if not automatic:
            raise ValueError("source is unreadable, oversized, malformed or not a supported single invocation") from None
        parsed = {"tokens": dict.fromkeys(_COUNTERS), "native_session_id": None,
                  "native_turn_id": None, "native_trace_id": None,
                  "effective_model": None, "effective_effort": None,
                  "cli_version": None, "source_last_at": None, "source_format": None, "usage_status": "missing",
                  "reason": "native source unavailable or unsupported"}
    native_id = parsed["native_session_id"]
    if session_id and native_id and session_id != native_id:
        raise ValueError("session id does not match the native source")
    current_selection: dict[str, str | None] = {}
    if zcode_invocation is not None and provider == "zcode" and automatic:
        # A final JSON owns its counters and receipt. The exact current native
        # turn may add selection facts without creating another observation.
        try:
            effective_model, effective_effort = _zcode_final_selection(root, *zcode_invocation, parsed)
        except (OSError, ValueError, sqlite3.Error):
            pass  # The JSON receipt remains usable when database evidence is refused.
        else:
            if effective_model or effective_effort:
                current_selection = {
                    "effective_model": effective_model,
                    "effective_effort": effective_effort,
                }
                parsed.update(current_selection)
    if not native_id and not session_id and not automatic:
        raise ValueError("source has no session id; pass the observed --session-id")
    if parsed.get("source_last_at"):
        _duration(parsed["source_last_at"], finished_at)
    labels["session_id"] = native_id or labels["session_id"]
    if cli_version and parsed.get("cli_version") and cli_version != parsed["cli_version"]:
        raise ValueError("CLI version does not match the native source")
    if parsed["source_format"] == "codex-rollout-jsonl" and finished_at and parsed["tokens"]["input_tokens"] is not None and parsed["tokens"]["output_tokens"] is not None:
        parsed.update(usage_status="observed", reason=None)
    labels["cli_version"] = labels["cli_version"] or parsed.pop("cli_version", None)
    parsed.pop("cli_version", None)
    if exit_code not in {None, 0} and parsed["usage_status"] == "observed":
        parsed.update(usage_status="partial", reason="failed invocation with reported counters")
    slot = [provider, run_id or task_id, stage, attempt_id]
    key = hashlib.sha256(json.dumps(slot).encode()).hexdigest()
    digest = hashlib.sha256(raw).hexdigest() if raw else None
    alias_keys: list[str] = []
    if native_id:
        # the canonical invocation identity is the owned session
        # plus the turn when the producer records one, else the trace. Both
        # ingestion directions (final JSON first or database first) reconcile
        # through the same alias set, so one invocation never counts twice
        # regardless of observation order.
        session_turn = parsed["native_turn_id"]
        session_trace = parsed.get("native_trace_id")
        if session_turn:
            native_key = json.dumps([provider, native_id, session_turn])
            if session_trace:
                alias_keys.append(json.dumps([provider, native_id, f"trace:{session_trace}"]))
        elif session_trace:
            native_key = json.dumps([provider, native_id, f"trace:{session_trace}"])
        else:
            native_key = json.dumps([provider, native_id, None])
    else:
        # Caller labels cannot make the same unidentified payload new spend.
        native_key = json.dumps([provider, "source-sha256", digest]) if digest else None
    sample = {"schema_version": 1, "id": key, "provider": provider, "stage": stage,
              **labels, **parsed, "started_at": started_at, "finished_at": finished_at,
              "elapsed_seconds": duration, "exit_code": exit_code,
              "source_sha256": digest,
              "provenance": "native-cli-auto" if automatic else "native-cli-import",
              "counter_coverage": "complete",
              "monetary_cost": None, "quota_percentage": None}
    try:
        observed = _commit_observation(root, sample, native_key, alias_keys)
    except _UsageSelectionConflict:
        if not current_selection:
            raise
        # The previous transaction rolled back. Retry only without the
        # optional selection; identity and counter checks still apply.
        return _commit_observation(root, {**sample, **dict.fromkeys(_SELECTION_FIELDS)}, native_key, alias_keys)
    if current_selection:
        # This is returned to the capture caller, never persisted. A
        # canonical receipt can also contain earlier selection evidence.
        return {**observed, "_current_zcode_selection": current_selection}
    return observed


# Evidence strength: a stronger observation supersedes a weaker compatible
# one (its counters, status and source format become the record), while a
# weaker observation replaying a stronger record changes nothing. Equal
# strength merges fill missing knowledge only — never a relabel.
_USAGE_STATUS_STRENGTH = {"missing": 0, "partial": 1, "observed": 2}

# Invocation attribution (which invocation ran the operation): task/attempt
# labels, the requested selection, timing and the exit result. These belong
# to one issued receipt and are never filled from another invocation's
# evidence, even when both name the same native operation.
_OWNER_FIELDS = (
    "run_id", "attempt_id", "requested_model", "requested_effort",
    "started_at", "finished_at", "exit_code",
)


def _measured_db_counter(value: Any) -> int | None:
    """A producer usage counter, or None when it cannot attest a measurement.

    The installed 0.17.3 producer normalizes an absent or non-finite usage
    field through its ``Wh`` normalization into the column's default zero, so
    a stored zero cannot distinguish "measured zero" from "usage unavailable"
. Only a positive value is a
    measurement; zero maps to unknown. ``model_request_count`` is exempt —
    it counts recorded events, not reported usage.
    """
    value = _count(value)
    return value or None


def _sample_identity_keys(sample: dict[str, Any]) -> set[str]:
    """Every jointly known identity key of an observation.

    A session plus turn, a session plus trace and a bare session each name
    the same invocation when they co-occur; the union is what lookups and
    the alias table persist. Distinct trace-only invocations share
    no key — they reconcile by trace alone, and a contradiction refuses.
    """
    session = sample.get("native_session_id")
    if not session:
        return set()
    provider = sample["provider"]
    keys: set[str] = set()
    if sample.get("native_turn_id"):
        keys.add(json.dumps([provider, session, sample["native_turn_id"]]))
    if sample.get("native_trace_id"):
        keys.add(json.dumps([provider, session, f"trace:{sample['native_trace_id']}"]))
    if not keys:
        keys.add(json.dumps([provider, session, None]))
    return keys


def _persist_identity(db: sqlite3.Connection, observation_id: str, keys: set[str]) -> None:
    for alias in keys:
        db.execute("INSERT OR IGNORE INTO observation_aliases VALUES (?, ?)", (alias, observation_id))


# every retained-ledger consumer — the atomic write-side
# reconciliation, the capture prefetch and the read-only report — decodes a
# stored row through this single boundary. A supported sample is a finite
# JSON object carrying the required identity, status and counter fields at
# their contract types plus the supported optional fields; anything else is
# incompatible or malformed historical evidence and produces a controlled
# ValueError — never a TypeError/AttributeError/KeyError escaping out of a
# consumer. Optional fields are validated when present; a present
# ``contributing_receipts`` list must hold complete issued-receipt facts.
_LEDGER_SAMPLE_OPTIONAL_TEXT = (
    "attempt_id", "session_id", "requested_model", "requested_effort",
    "cli_version", "native_turn_id", "native_trace_id", "source_last_at",
    "source_sha256", "provenance", "started_at", "finished_at", "reason",
)


def _ledger_sample(encoded: str | bytes) -> dict[str, Any]:
    """One retained observation, decoded and shape-validated before use."""
    malformed = "stored usage observation is not a supported sample"
    try:
        sample = json.loads(encoded)
    except ValueError:
        raise ValueError(malformed) from None
    if not isinstance(sample, dict):
        raise ValueError(malformed)  # noqa: TRY004 - callers catch ValueError as the controlled refusal
    for field in ("id", "provider", "stage", "task_id"):
        if not isinstance(sample.get(field), str):
            raise ValueError(malformed)  # noqa: TRY004 - callers catch ValueError as the controlled refusal
    for field in _LEDGER_SAMPLE_OPTIONAL_TEXT:
        if not isinstance(sample.get(field), (str, type(None))):
            raise ValueError(malformed)  # noqa: TRY004 - callers catch ValueError as the controlled refusal
    for field in ("run_id", "native_session_id", "effective_model",
                  "effective_effort", "source_format", "elapsed_seconds",
                  "exit_code", "usage_status", "tokens"):
        if field not in sample:
            raise ValueError(malformed)
    for field in ("run_id", "native_session_id", "effective_model",
                  "effective_effort", "source_format"):
        if not isinstance(sample[field], (str, type(None))):
            raise ValueError(malformed)  # noqa: TRY004 - callers catch ValueError as the controlled refusal
    for field in ("elapsed_seconds", "monetary_cost", "quota_percentage"):
        value = sample.get(field)
        if value is not None and type(value) is not int and (
                type(value) is not float or not math.isfinite(value)):
            raise ValueError(malformed)
    if (sample["exit_code"] is not None
            and type(sample["exit_code"]) is not int):
        raise ValueError(malformed)
    status = sample["usage_status"]
    if not isinstance(status, str) or status not in _USAGE_STATUS_STRENGTH:
        raise ValueError(malformed)
    tokens = sample["tokens"]
    if not isinstance(tokens, dict) or not set(tokens) <= set(_COUNTERS):
        raise ValueError(malformed)
    for value in tokens.values():
        _count(value)
    if sample.get("counter_coverage") not in (None, "complete", "subset"):
        raise ValueError(malformed)
    if (sample.get("schema_version") is not None
            and type(sample["schema_version"]) is not int):
        raise ValueError(malformed)
    if (sample.get("attribution_ambiguous") is not None
            and type(sample["attribution_ambiguous"]) is not bool):
        raise ValueError(malformed)
    receipts = sample.get("contributing_receipts")
    if receipts is not None:
        if not isinstance(receipts, list):
            raise ValueError(malformed)
        for receipt in receipts:
            if not isinstance(receipt, dict) or not isinstance(
                    receipt.get("id"), str):
                raise ValueError(malformed)  # noqa: TRY004 - callers catch ValueError as the controlled refusal
            for field in _OWNER_FIELDS:
                expected = int if field == "exit_code" else str
                if field not in receipt or (
                        receipt[field] is not None
                        and type(receipt[field]) is not expected):
                    raise ValueError(malformed)
    return sample


def _alias_label(value: Any) -> bool:
    """Whether the value is one stored short identity (never raises)."""
    if not isinstance(value, str):
        return False
    try:
        _label(value)
    except ValueError:
        return False
    return True


def _stored_identity_alias(alias: str) -> bool:
    """The canonical JSON identity-key grammar the alias writers persist.

    ``_persist_identity`` only ever stores ``json.dumps`` of a
    three-element key ``[provider, session, third]``: one of the two
    supported providers, a ``_label`` session id and a third element that
    is ``None``, a ``_label`` turn id or ``"trace:"`` plus a ``_label``
    native trace id. The ``"trace:"`` marker is persisted syntax outside
    the identity bound, so the third label spans up to 6 + 160 characters
    — a 155..160-char native trace stores a 161..166-char label and still
    names the writer's own key. The marker strips exactly once: a native
    trace that itself looks prefix-shaped is the producer's opaque
    identity, validated whole and never recursively peeled. That emission
    is the whole grammar — a UNION of the writers' actual forms, not a
    reserved vocabulary: ``"source-sha256"`` and ``"trace:"``-shaped values
    are ordinary ``_label`` identities the same writers persist as opaque
    session or turn names (an unidentified source's digest, a session
    literally named ``source-sha256``, a turn literally named ``trace:``),
    so a marker-shaped string can never be claimed exclusively for one
    meaning. The check is total over arbitrary decoded JSON:
    a malformed element is a controlled refusal here, never an unhandled
    error type escaping into a consumer. A required element is non-NULL,
    and re-encoding must reproduce the stored bytes exactly: an equivalent
    JSON with other spacing, a different shape, a wrong element type or a
    missing/extra part is not a supported alias and refuses rather than
    being silently trusted — a silently dropped alias can hide a receipt
    tombstone and let a folded receipt spend again.
    """
    if not isinstance(alias, str):
        return False
    try:
        key = json.loads(alias)
    except ValueError:
        return False
    if not isinstance(key, list) or len(key) != 3:
        return False
    provider, session, third = key
    if not isinstance(provider, str) or provider not in {"codex", "zcode"}:
        return False
    if not _alias_label(session):
        return False
    valid_third = (
        third is None
        or _alias_label(third)
        # Beyond the ordinary bound only the writers' trace form is legal:
        # the "trace:" marker plus a complete _label trace id.
        or (isinstance(third, str) and third.startswith("trace:")
            and _alias_label(third[6:]))
    )
    if not valid_third:
        return False
    return json.dumps([provider, session, third]) == alias


# SQLite TEXT functions stop at the first NUL byte, so
# ``length``/``substr``/GLOB certify only the pre-NUL prefix — a stored
# cell can hold a valid-looking prefix plus hidden junk or an unbounded
# tail while every TEXT-side check passes. Every text cell a consumer
# trusts is projected through this byte-aware boundary instead: the true
# byte length is measured on the BLOB image, and only a genuine TEXT cell
# inside the bound is materialized as its complete bytes. The Python side
# decodes those complete bytes strictly, so a NUL-suffixed whole value can
# never be trusted as its valid prefix. One boundary is reused wherever
# the ledger/native projections below read a trusted text cell.
def _bounded_cell_sql(column: str, limit: int) -> str:
    """SQL projecting a complete bounded TEXT cell as bytes, else NULL."""
    return (
        f"CASE WHEN typeof({column})='text' "
        f"AND length(CAST({column} AS BLOB)) <= {limit} "
        f"THEN CAST({column} AS BLOB) END"
    )


def _bounded_cell_ok_sql(column: str, limit: int, *, nullable: bool = False) -> str:
    """SQL flag: ``column`` is a complete bounded TEXT cell (or NULL)."""
    check = (
        f"typeof({column})='text' "
        f"AND length(CAST({column} AS BLOB)) <= {limit}"
    )
    return f"({column} IS NULL OR ({check}))" if nullable else f"({check})"


def _cell_text(value: Any) -> str | None:
    """Decode a complete bounded cell projected by ``_bounded_cell_sql``.

    The projection yields the cell's full bytes or NULL; anything else is
    unsupported storage and the decode is strict UTF-8 — a controlled
    ValueError, never a truncated prefix or an unhandled error type.
    """
    if value is None:
        return None
    if not isinstance(value, bytes):
        raise TypeError("stored usage cell is not supported text")
    try:
        return value.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("stored usage cell is not valid UTF-8") from None


def _canonical_id(
    db: sqlite3.Connection, row_id: str, limit: int
) -> str | None:
    """A live observation id behind a candidate id, following receipt tombstones.

    A folded legacy split leaves ``receipt:<issued id>`` pointing at the
    canonical operation; aliases persisted for a folded row also keep their
    stale target. Each hop is an exact-key lookup bounded by the candidate
    count, and a cycle or dead end resolves to None rather than fabricating
    an owner.
    """
    seen: set[str] = set()
    current = row_id
    for _ in range(limit):
        if current in seen:
            return None
        seen.add(current)
        # A tombstoned receipt keeps its row (its original attribution stays
        # readable) but resolves to the canonical operation, so the redirect
        # is checked before liveness. The target is a complete bounded cell —
        # a NUL-truncated prefix can never name the canonical operation.
        redirect = db.execute(
            f"SELECT {_bounded_cell_ok_sql('observation_id', 160)}, "
            f"{_bounded_cell_sql('observation_id', 160)} "
            "FROM observation_aliases WHERE alias = ?",
            (f"receipt:{current}",),
        ).fetchone()
        if redirect is not None:
            target = _cell_text(redirect[1])
            if not redirect[0] or not _alias_label(target):
                raise ValueError("usage ledger alias is malformed or oversized")
            current = target
            continue
        if db.execute(
            "SELECT 1 FROM observations WHERE id = ?", (current,)
        ).fetchone():
            return current
        return None
    return None


def _find_observations(
    db: sqlite3.Connection, key: str, identity: set[str]
) -> list[tuple[str, int, dict[str, Any]]]:
    """Every observation sharing the id or any persisted identity alias.

    Bounded by construction: the identity set is at most three keys per
    observation, each match is an exact-key lookup, and candidate ids resolve
    through receipt tombstones to live rows. Live rows are deduplicated and
    returned in insertion (rowid) order, so the earliest issued receipt — a
    stored fact, not a lexicographic hash order — is the deterministic
    canonical operation owner.
    """
    candidates = {key}
    if identity:
        placeholders = ",".join("?" for _ in identity)
        ordered = sorted(identity)
        # A row claiming this identity whose stored id or alias target is
        # outside the complete-cell bound is malformed evidence — refusing is
        # honest; silently skipping could admit the invocation's spend twice.
        for ok, raw in db.execute(
            f"SELECT {_bounded_cell_ok_sql('id', 160)}, "
            f"{_bounded_cell_sql('id', 160)} FROM observations "
            f"WHERE native_key IN ({placeholders})",
            ordered,
        ):
            cell = _cell_text(raw)
            if not ok or not _alias_label(cell):
                raise ValueError("usage ledger identity is malformed or oversized")
            candidates.add(cell)
        for ok, raw in db.execute(
            f"SELECT {_bounded_cell_ok_sql('observation_id', 160)}, "
            f"{_bounded_cell_sql('observation_id', 160)} "
            f"FROM observation_aliases WHERE alias IN ({placeholders})",
            ordered,
        ):
            cell = _cell_text(raw)
            if not ok or not _alias_label(cell):
                raise ValueError("usage ledger identity is malformed or oversized")
            candidates.add(cell)
    found: dict[str, tuple[int, str]] = {}
    for row_id in candidates:
        canonical = _canonical_id(db, row_id, len(candidates) + 2)
        if canonical is None or canonical in found:
            continue
        row = db.execute(
            f"SELECT rowid, {_bounded_cell_ok_sql('sample', 16384)}, "
            f"{_bounded_cell_sql('sample', 16384)} "
            "FROM observations WHERE id = ?",
            (canonical,),
        ).fetchone()
        if row is None:
            continue
        if not row[1]:
            raise ValueError("usage ledger observation is malformed or oversized")
        found[canonical] = (row[0], _cell_text(row[2]))
    return sorted(
        (
            (row_id, rowid, _ledger_sample(encoded))
            for row_id, (rowid, encoded) in found.items()
        ),
        key=lambda item: item[1],
    )


def _tombstone_receipt(
    db: sqlite3.Connection, row_id: str, canonical_id: str
) -> None:
    """Retain a folded receipt's issued id as a direct redirect.

    The ledger keeps exactly one canonical operation row; the folded row's
    issued id stays resolvable as ``receipt:<id>`` evidence pointing at it —
    an alias a counter never counts twice and a reader resolves to the
    canonical record. A contested redirect refuses.
    """
    alias = f"receipt:{row_id}"
    existing = db.execute(
        f"SELECT {_bounded_cell_ok_sql('observation_id', 160)}, "
        f"{_bounded_cell_sql('observation_id', 160)} "
        "FROM observation_aliases WHERE alias = ?",
        (alias,),
    ).fetchone()
    if existing is not None and (
            not existing[0] or _cell_text(existing[1]) != canonical_id):
        raise ValueError("usage observation identity is contested")
    db.execute(
        "INSERT OR IGNORE INTO observation_aliases VALUES (?, ?)",
        (alias, canonical_id),
    )


def _reconcile_sample(old: dict[str, Any], sample: dict[str, Any]) -> dict[str, Any]:
    """Merge a compatible observation into the stored one, or refuse.

    Jointly known identity fields — including the effective selection once
    known — and counter axes must agree wherever both sides know them; a
    contradiction is a relabel and raises atomically. Missing knowledge on
    the stored side is filled from the new evidence (compatible
    partial→complete enrichment without new spend): native identity,
    effective selection and counters are operation evidence any correlated
    observation may attest, while invocation attribution (requested
    selection and timing) fills only from a proven receipt of the SAME
    invocation — the same run and attempt — so another invocation's labels
    never rewrite a historical receipt. A strictly stronger new observation
    also supersedes status, reason and source format; a weaker one leaves
    the record untouched beyond field fills.
    """
    conflict = "usage observation conflicts with an existing session or attempt"
    for field in ("native_session_id", "native_turn_id", "native_trace_id"):
        old_value, new_value = old.get(field), sample.get(field)
        if old_value is not None and new_value is not None and old_value != new_value:
            raise ValueError(conflict)
    for field in ("provider", "task_id", "stage"):
        if old[field] != sample[field]:
            raise ValueError(conflict)
    for field in _SELECTION_FIELDS:
        old_value, new_value = old.get(field), sample.get(field)
        if old_value is not None and new_value is not None and old_value != new_value:
            raise _UsageSelectionConflict(conflict)
    # source_sha256 is provenance of the stored source file, not part of the
    # canonical invocation identity: the same invocation observed through
    # different serializations (a turn-bearing JSON, a trace-only JSON, the
    # native database) legitimately carries different digests. For
    # unidentified sources the digest is the native key itself, so equality
    # is inherent and needs no separate contradiction check.
    if old.get("source_sha256") is None:
        old["source_sha256"] = sample.get("source_sha256")
    # a recorded terminal-request SUBSET refines to a verified
    # COMPLETE snapshot of the same operation (same native identity, proven
    # above) when the complete set covers every previously known axis — the
    # complete value replaces the subset one, it never adds on top. An
    # overall "partial" label alone licenses nothing: same-coverage
    # differences, a smaller complete value and every closed contradiction
    # still refuse, and unknown constituents stay unknown. Completeness is
    # reconciled PER AXIS: when the complete snapshot cannot attest an axis
    # at all (one unmeasured constituent makes the whole axis unknown), an
    # earlier subset sum is retired rather than inherited as the completed
    # operation's measured axis — so both observation orders on the
    # identical final database agree.
    old_coverage = old.get("counter_coverage") or "complete"
    new_coverage = sample.get("counter_coverage") or "complete"
    replace: set[str] = set()
    for axis in _COUNTERS:
        old_value, new_value = old["tokens"].get(axis), sample["tokens"].get(axis)
        if new_value is None:
            if old_coverage == "subset" and new_coverage == "complete":
                old["tokens"][axis] = None
            continue
        if old_value is None or old_value == new_value:
            continue
        if old_coverage == "subset" and new_coverage == "complete" and new_value > old_value:
            replace.add(axis)
        else:
            raise ValueError(conflict)
    for axis in _COUNTERS:
        if old_coverage == "complete" and new_coverage == "subset":
            # A partial read never stands in for the completed operation's
            # measured axis either: its subset sum is neither a fill for a
            # gap the complete snapshot could not attest nor a new total.
            continue
        if old["tokens"].get(axis) is None or axis in replace:
            old["tokens"][axis] = sample["tokens"].get(axis)
    old["counter_coverage"] = (
        "complete"
        if "complete" in {old_coverage, new_coverage}
        else "subset"
    )
    for field in ("native_session_id", "native_turn_id", "native_trace_id",
                  "cli_version", "effective_model", "effective_effort"):
        if old.get(field) is None:
            old[field] = sample.get(field)
    same_invocation = (
        old.get("run_id") is not None
        and old.get("run_id") == sample.get("run_id")
        and old.get("attempt_id") == sample.get("attempt_id")
    )
    if same_invocation:
        for field in ("requested_model", "requested_effort",
                      "started_at", "finished_at"):
            if old.get(field) is None:
                old[field] = sample.get(field)
    old["elapsed_seconds"] = _duration(old.get("started_at"), old.get("finished_at"))
    if _USAGE_STATUS_STRENGTH.get(sample["usage_status"], 0) > _USAGE_STATUS_STRENGTH.get(old["usage_status"], 0):
        old["usage_status"] = sample["usage_status"]
        old["reason"] = sample.get("reason")
        old["source_format"] = sample.get("source_format")
    return old


def _commit_observation(
    root: Path,
    sample: dict[str, Any],
    native_key: str | None,
    alias_keys: list[str] | None = None,
    budget: _SqlBudget | None = None,
) -> dict[str, Any]:
    """Commit one observation atomically; replay is idempotent, relabeling fails.

    ``alias_keys`` carries the alternate identity keys the other ingestion
    direction (final JSON or native database) computes for the same
    invocation. The whole set is persisted with the observation so a later
    observation carrying only the other alias still resolves to this row. A single bounded lookup runs inside the write transaction, so
    matching, merging and alias persistence are atomic.
    """
    key = sample["id"]
    identity = ({native_key} | set(alias_keys or ())) - {None}
    budget = budget or _SqlBudget()
    db = _database(root, budget)
    try:
        for _ in range(2):
            try:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    budget.check()
                    found = _find_observations(db, key, identity)
                    result = None
                    survivor_id = None
                    survivor_receipt: dict[str, Any] = {}
                    folded: list[tuple[str, dict[str, Any]]] = []
                    for row_id, _rowid, old in found:
                        if (len(found) == 1
                                and row_id == key and old["source_format"] == "codex-rollout-jsonl"
                                and sample["source_format"] == "codex-rollout-jsonl"
                                and old["usage_status"] == "partial"
                                and all(old[k] == sample[k] for k in ("native_session_id", "task_id", "stage", "effective_model", "effective_effort"))
                                and all(value is None or (sample["tokens"][k] is not None and sample["tokens"][k] >= value)
                                        for k, value in old["tokens"].items())):
                            db.execute("UPDATE observations SET sample = ? WHERE id = ?", (json.dumps(sample, sort_keys=True), key))
                            _persist_identity(db, key, identity | _sample_identity_keys(sample))
                            return sample
                        if result is None:
                            # The earliest issued receipt is the deterministic
                            # canonical owner — insertion order, never a
                            # lexicographic hash choice.
                            survivor_receipt = {
                                "id": row_id,
                                **{field: old.get(field) for field in _OWNER_FIELDS},
                            }
                            result = _reconcile_sample(old, sample)
                            survivor_id = row_id
                            continue
                        # Two stored rows name one invocation — possible for
                        # data recorded before the alias union existed. Fold
                        # the duplicate's knowledge into the survivor and
                        # tombstone its row: the issued receipt id stays
                        # resolvable with its own original attribution (the
                        # row is kept) while resolving to the canonical
                        # operation for counting.
                        folded.append((
                            row_id,
                            {
                                "id": row_id,
                                **{field: old.get(field) for field in _OWNER_FIELDS},
                            },
                        ))
                        result = _reconcile_sample(result, old)
                    if result is not None:
                        if folded:
                            # Every contributing receipt's original caller
                            # fields are retained as issued evidence —
                            # receipt facts are distinct from the operation's
                            # attribution, and a merge never rewrites them.
                            # Receipts that disagree on ownership mark the
                            # operation's attribution ambiguous — recorded
                            # explicitly, never resolved silently to
                            # whichever physical row happened to be first.
                            contributing = [
                                survivor_receipt,
                                *(receipt for _, receipt in folded),
                                {
                                    "id": key,
                                    **{
                                        field: sample.get(field)
                                        for field in _OWNER_FIELDS
                                    },
                                },
                            ]
                            receipts = list(result.get("contributing_receipts") or [])
                            known_ids = {receipt["id"] for receipt in receipts}
                            for receipt in contributing:
                                if receipt["id"] not in known_ids:
                                    receipts.append(receipt)
                                    known_ids.add(receipt["id"])
                            result["contributing_receipts"] = receipts
                            for field in _OWNER_FIELDS:
                                known = {
                                    receipt.get(field)
                                    for receipt in contributing
                                } - {None}
                                if len(known) > 1:
                                    result[field] = None
                                    result["attribution_ambiguous"] = True
                            result["elapsed_seconds"] = _duration(
                                result.get("started_at"), result.get("finished_at")
                            )
                        db.execute("UPDATE observations SET sample = ? WHERE id = ?",
                                   (json.dumps(result, sort_keys=True), survivor_id))
                        _persist_identity(
                            db, survivor_id, identity | _sample_identity_keys(result)
                        )
                        for row_id, _old in folded:
                            _tombstone_receipt(db, row_id, survivor_id)
                        return result
                    db.execute("INSERT INTO observations VALUES (?, ?, ?)",
                               (key, native_key, json.dumps(sample, sort_keys=True)))
                    _persist_identity(db, key, identity)
                    return sample
            except sqlite3.IntegrityError:
                # A concurrent writer committed a row for the same identity
                # first; the retry finds and replays it instead of duplicating.
                continue
    finally:
        db.close()
    raise ValueError("usage observation identity is contested")


def _is_current_zcode_partial(sample: dict[str, Any], run_id: str, attempt_id: str) -> bool:
    turn_id = sample.get("native_turn_id")
    return bool(
        turn_id
        and sample.get("provenance") == "native-db-partial"
        and sample.get("run_id") == run_id
        and sample.get("attempt_id") == f"{attempt_id}-turn-{turn_id}"
    )


def capture_worker_usage(root: Path, run: dict[str, Any], backend: dict[str, Any],
                         attempt: dict[str, Any] | None = None) -> None:
    """Best effort at every terminal worker boundary, including failed attempts."""
    command = Path(str(backend.get("command", ""))).name
    provider = "zcode" if backend.get("json_response_key") else command
    if provider not in {"codex", "zcode"} or run.get("in_session"):
        return
    item = attempt or run
    attempt_id = (f"native-resume-{run['native_resume_attempt']}" if run.get("native_resume_attempt")
                  else f"worker-{len(run.get('attempts', [])) or 1}")
    # empty final stdout does not mean no provider work. A quota,
    # auth or interrupted ZCode attempt can end with empty stdout while the
    # run-owned native database already holds its model requests; the database
    # evidence then replaces the zero-information missing observation instead
    # of stacking on it.
    if provider == "zcode":
        run.pop("selection_mismatch", None)
        stdout_bytes = b""
        try:
            # The shared bounded no-follow regular-file reader: a FIFO,
            # symlink or oversized stdout never blocks or allocates here —
            # it is treated as empty and the database path decides.
            stdout_bytes = _read_source(root / str(item.get("stdout", "")))
        except (OSError, ValueError):
            pass
        if not stdout_bytes.strip():
            try:
                sample = capture_zcode_native_db_usage(root, run, item, attempt_id)
            except (OSError, ValueError, sqlite3.Error):
                item["usage_observation"] = {
                    "id": None, "status": "unavailable",
                    "reason": "native database evidence refused",
                }
            else:
                # The canonical receipt can belong to an earlier attempt.
                # Attach evidence only when the receipt belongs to this one.
                if sample is not None and _is_current_zcode_partial(sample, str(run["id"]), attempt_id):
                    item["usage_observation"] = {
                        "id": sample["id"], "status": sample["usage_status"],
                    }
                    _record_selection_resolution(run, sample)
                else:
                    item["usage_observation"] = {"id": None, "status": "unavailable"}
            return
    owned_session = (
        (run.get("provider_session") or {}).get("id")
        if isinstance(run.get("provider_session"), dict)
        else None
    )
    try:
        sample = record_usage(
            root, root / str(item.get("stdout", "")), provider=provider,
            task_id=str(run["task_id"]), run_id=str(run["id"]), stage="implementation",
            # a per-invocation ZCode selection is the sample's
            # requested selection; the argv-derived fields stay None for zcode,
            # so the run's requested fields carry it. Effective model/effort
            # still come only from native evidence.
            # the owned session id rides every capture, so a final JSON
            # naming another session is refused by the existing validator
            # instead of being recorded under this run.
            attempt_id=attempt_id,
            session_id=owned_session,
            requested_model=item.get("model") or run.get("requested_model"),
            requested_effort=item.get("effort") or run.get("requested_effort"),
            started_at=(item.get("started_at") if attempt else run.get("worker_started_at") or run.get("started_at")),
            finished_at=(item.get("finished_at") if attempt else run.get("worker_finished_at") or run.get("finished_at")),
            exit_code=item.get("exit_code") if type(item.get("exit_code")) is int else None,
            automatic=True,
            zcode_invocation=(run, item) if provider == "zcode" else None,
        )
        item["usage_observation"] = {"id": sample["id"], "status": sample["usage_status"]}
        # A resolved selection mismatch needs a proven CURRENT receipt of
        # this exact run: a replay merged into another run's canonical
        # operation carries that operation's evidence, not this attempt's.
        current_selection = sample.get("_current_zcode_selection")
        if (current_selection and sample.get("attempt_id") == attempt_id
                and sample.get("run_id") == str(run.get("id"))):
            _record_selection_resolution(run, current_selection)
    except (OSError, ValueError, sqlite3.Error):
        item["usage_observation"] = {"id": None, "status": "unavailable"}


# the producer schema pinned from the retained CLI 0.17.1 native
# database (tables model_usage and turn_usage). The reader verifies these
# columns before importing and reads allowlisted columns only: never message
# or part content, never raw_usage_json or provider_metadata_json, never
# credential namespaces.
_ZCODE_DB_TABLES = {
    "model_usage": (
        "id", "session_id", "turn_id", "provider_id", "model_id", "variant",
        "status", "input_tokens", "output_tokens", "reasoning_tokens",
        "cache_creation_input_tokens", "cache_read_input_tokens",
        "computed_total_tokens", "error_code",
    ),
    "turn_usage": (
        "session_id", "turn_id", "trace_id", "status", "model_request_count",
        "input_tokens", "output_tokens", "reasoning_tokens",
        "cache_creation_input_tokens", "cache_read_input_tokens",
        "computed_total_tokens", "error_code",
    ),
}
_ZCODE_DB_TURN_LIMIT = 16
# finite input/read budgets. Model requests of one turn, the history
# window and the pre-launch identity baseline are read under explicit caps;
# beyond the cap the affected axis/attribution stays explicitly unknown,
# never silently complete or silently current.
_ZCODE_DB_REQUEST_LIMIT = 1024
_ZCODE_DB_BASELINE_LIMIT = 1024
# The history window is a fixed read budget, not a value that grows with the
# ledger: at most this many recorded rows are skipped while looking for the
# newest unrecorded turns; anything older stays explicitly unimported.
_ZCODE_DB_SKIP_LIMIT = 256

# every selected cell is bounded before Python materializes it.
# SQLite types are dynamic, so a nominally numeric column can hold a large
# TEXT/BLOB; only genuine INTEGER cells are projected (an integer is at most
# 8 bytes by nature) while NULL stays a valid "unreported" marker. Text
# columns come through the same byte-aware cell boundary as identities. A non-integer,
# non-NULL counter cell is malformed evidence and refuses the read — the
# bound is enforced in SQL, never after a payload reaches memory.
_ZCODE_DB_COUNTER_COLUMNS = (
    "input_tokens", "output_tokens", "reasoning_tokens",
    "cache_creation_input_tokens", "cache_read_input_tokens",
    "computed_total_tokens",
)


def _bounded_counter_sql(columns: tuple[str, ...]) -> str:
    return ", ".join(
        f"CASE WHEN typeof({column})='integer' THEN {column} END AS {column}"
        for column in columns
    )


def _counters_ok_sql(columns: tuple[str, ...]) -> str:
    return " AND ".join(
        f"({column} IS NULL OR typeof({column})='integer')" for column in columns
    )


def _zcode_db_state(root: Path, run: dict[str, Any]) -> str | Path:
    """Verified state of the run-owned native database.

    Three outcomes, and the baseline treats them differently:

    - ``"missing"``: every walked component is verified absent — a COMPLETE
      empty history the pre-launch baseline may legitimately record.
    - ``"refused"``: a symlink, a path outside the run-owned home, a special
      file, a cloud placeholder or an unverifiable path component — never a
      complete baseline, so nothing it shadows can attest current work.
    - ``Path``: a verified local-owned regular database file.

    ``require_local_metadata`` uses ``lstat`` on every component, so a
    symlinked directory or file is refused here rather than silently
    followed. Metadata calls can stall in the OS; that is reported as
    refused, never as verified absence.
    """
    run_id = str(run.get("id", ""))
    if not run_id or Path(run_id).name != run_id:
        return "refused"
    directory = root / str(run.get("run_dir", ""))
    expected = root.resolve() / ".ai-task" / "runs" / run_id
    try:
        if directory.is_symlink() or directory.resolve() != expected:
            return "refused"
    except OSError:
        return "refused"
    home = directory / "zcode-home"
    db_path = home / ".zcode" / "cli" / "db" / "db.sqlite"
    for part in (
        home, home / ".zcode", home / ".zcode/cli",
        home / ".zcode/cli/db", db_path,
    ):
        try:
            info = require_local_metadata(part)
        except FileNotFoundError:
            return "missing"
        except (OSError, ValueError):
            return "refused"
        if part == db_path:
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                return "refused"
        elif stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return "refused"
    return db_path


def _zcode_native_db_path(root: Path, run: dict[str, Any]) -> Path | None:
    """The verified run-owned database, or None when missing or refused."""
    state = _zcode_db_state(root, run)
    return state if isinstance(state, Path) else None


def _zcode_effective_input(input_tokens: int | None, cache_write: int | None,
                           cache_read: int | None) -> int:
    """The producer's effective input for its computed total.

    Verified in the installed CLI 0.17.3 source
    (sha256 6b84e928…fb0ea): ``computed_total_tokens`` falls back to
    ``input + output`` where the input term is ``input_tokens`` when it is
    positive, else ``cache_creation + cache_read``. Reasoning tokens are
    not added on top by the producer's own formula, so they are not part
    of the contradiction floor.
    """
    if input_tokens:
        return input_tokens
    return (cache_write or 0) + (cache_read or 0)


def _zcode_db_tokens(row: dict[str, Any]) -> dict[str, int | None]:
    """The producer's turn summary mapped onto the ledger counters.

    ``computed_total_tokens`` maps to ``total_tokens`` only when it does not
    contradict the request-level counters, so context occupancy is never
    imported as spend and an inconsistent producer total stays unknown.
    """
    tokens: dict[str, int | None] = {
        "input_tokens": _measured_db_counter(row.get("input_tokens")),
        "cached_input_tokens": _measured_db_counter(row.get("cache_read_input_tokens")),
        "cache_write_input_tokens": _measured_db_counter(row.get("cache_creation_input_tokens")),
        "output_tokens": _measured_db_counter(row.get("output_tokens")),
        "reasoning_output_tokens": _measured_db_counter(row.get("reasoning_tokens")),
        "total_tokens": _measured_db_counter(row.get("computed_total_tokens")),
        "model_requests": _count(row.get("model_request_count")),
    }
    if (
        tokens["total_tokens"] is not None
        and tokens["output_tokens"] is not None
        and tokens["total_tokens"] < _zcode_effective_input(
            tokens["input_tokens"],
            tokens["cache_write_input_tokens"],
            tokens["cached_input_tokens"],
        ) + tokens["output_tokens"]
    ):
        tokens["total_tokens"] = None
    return tokens


def _recorded_turn_traces(
    root: Path, owned: str, budget: _SqlBudget
) -> tuple[set[str], set[str]]:
    """Turn and trace identities the ledger already recorded for one session.

    The final-JSON evidence and the database evidence of one invocation share
    the owned session; a turn row whose id or trace is already recorded is the
    same invocation and never imports twice. The read is bounded and
    ownership-scoped: only samples carrying this session's
    exact stored marker are fetched, each cell is substring-bounded, the row
    cap is the ledger's own, and the query runs under the shared capture
    budget — an exhausted budget refuses instead of silently pretending no
    turn was recorded. An oversized ledger shortens this prefetch, not
    correctness — the atomic identity reconciliation in
    ``_commit_observation`` still matches every row.
    """
    turns: set[str] = set()
    traces: set[str] = set()
    marker = f'"native_session_id": "{owned}"'
    db = _database(root, budget)
    try:
        rows = db.execute(
            f"SELECT {_bounded_cell_ok_sql('sample', 16384)}, "
            f"{_bounded_cell_sql('sample', 16384)} FROM observations "
            "WHERE instr(sample, ?) > 0 LIMIT ?",
            (marker, USAGE_MAX_ROWS + 1),
        ).fetchall()
    except sqlite3.OperationalError:
        # The shared budget interrupting must refuse the capture, never
        # pretend nothing was recorded.
        raise
    except sqlite3.Error:
        return turns, traces
    finally:
        db.close()
    for ok, encoded in rows:
        if not ok:
            # A matched row outside the complete-cell bound cannot attest
            # its turn set; skipping only shortens this prefetch, never
            # correctness — the atomic identity reconciliation in
            # ``_commit_observation`` still refuses the malformed row.
            continue
        # A matched row claims this session's evidence: it must decode as a
        # supported sample through the shared boundary, or the read refuses —
        # silently skipping it could re-import an already recorded turn.
        sample = _ledger_sample(_cell_text(encoded))
        if sample.get("native_session_id") != owned:
            continue
        if sample.get("native_turn_id"):
            turns.add(str(sample["native_turn_id"]))
        if sample.get("native_trace_id"):
            traces.add(str(sample["native_trace_id"]))
    return turns, traces


def _tokens_from_model_rows(rows: list[Any]) -> dict[str, int | None] | None:
    """Attributable counters from terminal model requests, or None.

    Used when the turn summary is unfinished: its zero defaults are not
    measurements. Only rows the trace reconciliation accepted
    reach here. Completeness is per axis: an axis sums only when
    every accepted request reports that counter — one NULL constituent makes
    the axis unknown, never a partial sum presented as the total. A request
    whose own computed total under-reports its producer-defined constituents
    untrusts the total axis for the whole turn.
    """
    terminal = list(rows)
    if not terminal:
        return None
    axes = {
        "input_tokens": "input_tokens",
        "cached_input_tokens": "cache_read_input_tokens",
        "cache_write_input_tokens": "cache_creation_input_tokens",
        "output_tokens": "output_tokens",
        "reasoning_output_tokens": "reasoning_tokens",
        "total_tokens": "computed_total_tokens",
    }
    tokens: dict[str, int | None] = dict.fromkeys(_COUNTERS)
    for axis, column in axes.items():
        values = [_measured_db_counter(row[column]) for row in terminal]
        if all(value is not None for value in values):
            tokens[axis] = sum(values)
    for row in terminal:
        computed = _count(row["computed_total_tokens"])
        output = _count(row["output_tokens"])
        if computed is None or output is None:
            continue
        floor = _zcode_effective_input(
            _count(row["input_tokens"]),
            _count(row["cache_creation_input_tokens"]),
            _count(row["cache_read_input_tokens"]),
        ) + output
        if computed < floor:
            tokens["total_tokens"] = None
            break
    tokens["model_requests"] = len(terminal)
    return tokens


def zcode_native_db_baseline(root: Path, run: dict[str, Any]) -> dict[str, Any]:
    """Bounded pre-launch watermark of the run-owned native database.

    The launcher stores the returned dict on the run record (and per attempt)
    before dispatch. Turn/trace identities already present are historical:
    capture may preserve them, but never with the new attempt's timing, exit
    or selection labels. A missing database is a COMPLETE empty baseline (a
    fresh run-owned home legitimately has none); an unreadable, unsupported
    or oversized one is ``complete=False``, which capture treats as "nothing
    provably current" — a baseline that cannot be read must not silently
    promote old rows to the current invocation.
    """
    baseline: dict[str, Any] = {
        "turns": [], "traces": [], "complete": False, "captured_at": now(),
    }
    # only a VERIFIED absent database is a complete empty
    # baseline; a refused path (symlink, special, cloud, unverifiable) is not.
    state = _zcode_db_state(root, run)
    if state == "missing":
        baseline["complete"] = True
        return baseline
    if not isinstance(state, Path):
        return baseline
    budget = _SqlBudget()
    try:
        con = sqlite3.connect(
            f"{state.as_uri()}?mode=ro",
            uri=True,
            timeout=min(1.0, budget.remaining()),
        )
        con.set_progress_handler(budget.handler, _SQLITE_PROGRESS_TICKS)
        try:
            budget.check()
            # One consistent read transaction: schema enumeration and the
            # identity window see the same snapshot (WAL-aware — mode=ro
            # still joins the WAL protocol, unlike immutable=1).
            con.execute("BEGIN")
            tables = {
                name
                for (name,) in con.execute(
                    "SELECT substr(name,1,161) FROM sqlite_master WHERE type='table' LIMIT ?",
                    (_SQLITE_SCHEMA_LIMIT + 1,),
                )
            }
            if len(tables) <= _SQLITE_SCHEMA_LIMIT and "turn_usage" in tables:
                columns = {
                    row[0]
                    for row in con.execute(
                        "SELECT substr(name,1,161) FROM pragma_table_info('turn_usage') LIMIT ?",
                        (_SQLITE_COLUMN_LIMIT + 1,),
                    )
                }
                if len(columns) <= _SQLITE_COLUMN_LIMIT and {
                    "turn_id", "trace_id", "started_at"
                } <= columns:
                    budget.check()
                    # Cells come through the shared byte-aware boundary and
                    # are identity-validated on their complete bytes: an
                    # oversized or malformed identity is never retained or
                    # logged — it only makes the baseline incomplete.
                    rows = con.execute(
                        f"SELECT {_bounded_cell_sql('turn_id', 160)}, "
                        f"{_bounded_cell_sql('trace_id', 160)}, "
                        f"{_bounded_cell_ok_sql('turn_id', 160)}, "
                        f"{_bounded_cell_ok_sql('trace_id', 160, nullable=True)} "
                        "FROM turn_usage WHERE turn_id IS NOT NULL "
                        "ORDER BY started_at DESC, turn_id DESC LIMIT ?",
                        (_ZCODE_DB_BASELINE_LIMIT + 1,),
                    ).fetchall()
                    complete = len(rows) <= _ZCODE_DB_BASELINE_LIMIT
                    for turn_cell, trace_cell, turn_ok, trace_ok in rows[
                        :_ZCODE_DB_BASELINE_LIMIT
                    ]:
                        if not (turn_ok and trace_ok):
                            complete = False
                            continue
                        try:
                            turn_id = _label(_cell_text(turn_cell))
                            trace_id = _label(_cell_text(trace_cell))
                        except ValueError:
                            complete = False
                            continue
                        baseline["turns"].append(turn_id)
                        if trace_id:
                            baseline["traces"].append(trace_id)
                    baseline["complete"] = complete
        finally:
            con.close()
    except (OSError, sqlite3.Error):
        pass
    return baseline


def _zcode_db_baseline(
    run: dict[str, Any], item: dict[str, Any]
) -> tuple[set[str], set[str], bool]:
    """The validated pre-launch baseline, or unusable when absent/ambiguous.

    Consumption re-verifies the production contract: a baseline that cannot
    hold a strictly bounded set of short valid identities — whatever its
    stored ``complete`` flag claims — attests nothing.
    """
    baseline = item.get("native_db_baseline")
    if not isinstance(baseline, dict):
        baseline = run.get("native_db_baseline")
    if (
        not isinstance(baseline, dict)
        or baseline.get("complete") is not True
        or not isinstance(baseline.get("turns"), list)
        or not isinstance(baseline.get("traces"), list)
        or len(baseline["turns"]) > _ZCODE_DB_BASELINE_LIMIT
        or len(baseline["traces"]) > _ZCODE_DB_BASELINE_LIMIT
    ):
        return set(), set(), False
    try:
        turns = {_label(turn) for turn in baseline["turns"]}
        traces = {_label(trace) for trace in baseline["traces"]}
    except ValueError:
        return set(), set(), False
    # Membership evidence is positive: every baseline member must be an
    # actual valid identity — a null or unlabellable entry attests nothing
    # and invalidates the baseline rather than silently becoming an empty
    # membership check.
    if None in turns or None in traces:
        return set(), set(), False
    return turns, traces, True


@contextmanager
def _zcode_usage_snapshot(db_path: Path, budget: _SqlBudget) -> Iterator[sqlite3.Connection | None]:
    """Use one bounded, WAL-aware snapshot of the verified producer tables."""
    con = sqlite3.connect(
        f"{db_path.as_uri()}?mode=ro", uri=True, timeout=min(1.0, budget.remaining()),
    )
    con.set_progress_handler(budget.handler, _SQLITE_PROGRESS_TICKS)
    con.row_factory = sqlite3.Row
    try:
        budget.check()
        con.execute("BEGIN")
        tables = {
            name
            for (name,) in con.execute(
                "SELECT substr(name,1,161) FROM sqlite_master WHERE type='table' LIMIT ?",
                (_SQLITE_SCHEMA_LIMIT + 1,),
            )
        }
        if len(tables) > _SQLITE_SCHEMA_LIMIT:
            raise ValueError("native database schema enumeration exceeded its bound")
        if set(_ZCODE_DB_TABLES) - tables:
            yield None
            return
        for table, required in _ZCODE_DB_TABLES.items():
            columns = {
                row[0]
                for row in con.execute(
                    "SELECT substr(name,1,161) FROM pragma_table_info(?) LIMIT ?",
                    (table, _SQLITE_COLUMN_LIMIT + 1),
                )
            }
            if len(columns) > _SQLITE_COLUMN_LIMIT:
                raise ValueError(
                    f"native database schema unsupported: {table} "
                    "column enumeration exceeded its bound"
                )
            if missing := [column for column in required if column not in columns]:
                raise ValueError(
                    f"native database schema unsupported: {table} lacks "
                    f"{', '.join(missing)}"
                )
        budget.check()
        yield con
    finally:
        con.close()


def _unique_zcode_selection(
    selections: set[tuple[str | None, str | None, str | None]],
) -> tuple[str | None, str | None]:
    if len(selections) != 1:
        return None, None
    provider_id, model_id, variant = next(iter(selections))
    if provider_id is None or model_id is None:
        return None, None
    # Validate each piece before joining so a missing id never becomes text.
    return _label(f"{_label(provider_id)}/{_label(model_id)}", model=True), _label(variant) if variant else None


def _zcode_final_selection(
    root: Path, run: dict[str, Any], item: dict[str, Any], final: dict[str, Any],
) -> tuple[str | None, str | None]:
    session = run.get("provider_session")
    owned = session.get("id") if isinstance(session, dict) else None
    trace = final.get("native_trace_id")
    if not owned or owned != final.get("native_session_id") or not trace:
        return None, None
    old_turns, old_traces, baseline_ok = _zcode_db_baseline(run, item)
    if not baseline_ok or trace in old_traces:
        return None, None
    db_path = _zcode_native_db_path(root, run)
    if db_path is None:
        return None, None
    with _zcode_usage_snapshot(db_path, _SqlBudget()) as con:
        if con is None:
            return None, None
        turns = con.execute(
            f"SELECT {_bounded_cell_sql('turn_id', 160)} FROM turn_usage "
            "WHERE session_id COLLATE BINARY = ? AND trace_id COLLATE BINARY = ? LIMIT 2",
            (owned, trace),
        ).fetchall()
        if len(turns) != 1:
            return None, None
        turn = _label(_cell_text(turns[0][0]))
        declared_turn = final.get("native_turn_id")
        if not turn or turn in old_turns or (declared_turn is not None and declared_turn != turn):
            return None, None
        rows = con.execute(
            f"SELECT {_bounded_cell_sql('provider_id', 160)}, {_bounded_cell_sql('model_id', 160)}, "
            f"{_bounded_cell_sql('variant', 160)}, {_bounded_cell_sql('status', 32)}, "
            f"{_bounded_cell_ok_sql('variant', 160, nullable=True)} FROM model_usage "
            "WHERE session_id COLLATE BINARY = ? AND turn_id COLLATE BINARY = ? "
            "AND trace_id COLLATE BINARY = ? LIMIT ?",
            (owned, turn, trace, _ZCODE_DB_REQUEST_LIMIT + 1),
        ).fetchall()
        if len(rows) > _ZCODE_DB_REQUEST_LIMIT:
            return None, None
        selections = set()
        for provider_id, model_id, variant, status, variant_ok in rows:
            if not variant_ok or _cell_text(status) not in {"completed", "error"}:
                return None, None
            selections.add((_cell_text(provider_id), _cell_text(model_id), _cell_text(variant)))
        return _unique_zcode_selection(selections)


def capture_zcode_native_db_usage(
    root: Path, run: dict[str, Any], item: dict[str, Any], attempt_id: str
) -> dict[str, Any] | None:
    """Import bounded partial evidence from the run-owned native database.

    One ledger observation per owned turn. Attribution is exact: rows are
    read only for the session id this run already owns, and the
    ledger's native key keeps a same-session continuation from double-counting
    or attributing another turn. Missing, unsupported, ambiguous or conflicting
    evidence stays explicit; nothing is invented from timestamps or ids.
    Only turns and traces absent from the pre-launch baseline are the current
    invocation's work; everything else is preserved with historical
    attribution and never receives this attempt's labels.
    """
    session = run.get("provider_session")
    owned = session.get("id") if isinstance(session, dict) else None
    if not owned:
        return None
    db_path = _zcode_native_db_path(root, run)
    if db_path is None:
        return None
    # one shared deadline/step budget covers schema enumeration, the
    # history window, every per-turn request read and the ledger lookups.
    budget = _SqlBudget()
    with _zcode_usage_snapshot(db_path, budget) as con:
        if con is None:
            return None
        # the bounded window reads the NEWEST turns first, so
        # a current missing-final turn never starves behind recorded history.
        # The read budget is a fixed constant — the turn cap plus a bounded
        # recorded-skip allowance — and does not grow with recorded history;
        # rows beyond it stay explicitly unimported (the truncation note
        # below), never silently attributed. Identity cells are
        # byte-bounded on their true length and label-validated on their
        # complete decoded value, so an oversized or NUL-tainted cell can
        # never reach memory as a trusted prefix.
        window = _ZCODE_DB_TURN_LIMIT + _ZCODE_DB_SKIP_LIMIT + 1
        # the whole projection is bounded before Python materializes a
        # cell — identities and status come through the shared byte-aware
        # boundary (complete true bytes, validated below), counters project
        # only genuine integers (anything else refuses via counters_ok) and
        # the unused session/error columns are not selected at all.
        turn_scalars = ("model_request_count", *_ZCODE_DB_COUNTER_COLUMNS)
        # Semgrep sqlalchemy-execute-raw-query is a false positive: this is sqlite3, the SQL text
        # is built from constant column names only, and every value is bound through "?".
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
        turn_rows = con.execute(
            f"SELECT {_bounded_cell_sql('turn_id', 160)} AS turn_id, "
            f"{_bounded_cell_sql('trace_id', 160)} AS trace_id, "
            f"{_bounded_cell_sql('status', 32)} AS status, "
            + _bounded_counter_sql(turn_scalars) + ", "
            f"{_bounded_cell_ok_sql('turn_id', 160)} AS turn_ok, "
            f"{_bounded_cell_ok_sql('trace_id', 160, nullable=True)} AS trace_ok, "
            "(" + _counters_ok_sql(turn_scalars) + ") AS counters_ok "
            "FROM turn_usage WHERE session_id = ? AND turn_id IS NOT NULL "
            "ORDER BY started_at DESC, turn_id DESC LIMIT ?",
            (owned, window),
        ).fetchall()
        truncated = len(turn_rows) > _ZCODE_DB_TURN_LIMIT + _ZCODE_DB_SKIP_LIMIT
        turn_rows = turn_rows[: _ZCODE_DB_TURN_LIMIT + _ZCODE_DB_SKIP_LIMIT]
        turn_rows.reverse()
        decoded_rows = []
        for row in turn_rows:
            if not row["turn_ok"] or not row["trace_ok"]:
                # An unattestable identity refuses the import rather than
                # silently skipping or truncating it.
                raise ValueError("native turn identity is invalid or oversized")
            try:
                turn_id = _label(_cell_text(row["turn_id"]))
                trace_id = _label(_cell_text(row["trace_id"]))
            except ValueError:
                raise ValueError(
                    "native turn identity is invalid or oversized") from None
            if turn_id is None:
                raise ValueError("native turn identity is invalid or oversized")
            decoded_rows.append({
                **dict(row), "turn_id": turn_id,
                "trace_id": trace_id, "status": _cell_text(row["status"]),
            })
        turn_rows = decoded_rows
        budget.check()
        recorded_turns, recorded_traces = _recorded_turn_traces(root, str(owned), budget)
        # session ownership is not invocation ownership. Only turns
        # and traces absent from the pre-launch baseline are this attempt's
        # work; baseline rows, recorded rows and every row read without a
        # usable baseline keep historical attribution and never receive this
        # attempt's labels.
        baseline_turns, baseline_traces, baseline_ok = _zcode_db_baseline(run, item)
        # Recorded rows are skipped before the new-import cap; the newest
        # unrecorded turns up to the cap import, the rest stay unimported.
        unrecorded = [
            row for row in turn_rows
            if row["turn_id"] not in recorded_turns
            and not (row["trace_id"] is not None and row["trace_id"] in recorded_traces)
        ]
        if len(unrecorded) > _ZCODE_DB_TURN_LIMIT:
            truncated = True
        import_turns = {row["turn_id"] for row in unrecorded[-_ZCODE_DB_TURN_LIMIT:]}

        stage = "implementation"
        base_labels = {
            "task_id": _label(run["task_id"]),
            "run_id": _label(str(run["id"])),
            "session_id": _label(str(owned)),
        }
        last_sample: dict[str, Any] | None = None
        current_sample: dict[str, Any] | None = None
        for row in turn_rows:
            turn_id = row["turn_id"]
            trace_id = row["trace_id"]
            already_recorded = (
                turn_id in recorded_turns
                or (trace_id is not None and trace_id in recorded_traces)
            )
            if not already_recorded and turn_id not in import_turns:
                continue
            current = (
                not already_recorded
                and baseline_ok
                and turn_id not in baseline_turns
                and (trace_id is None or trace_id not in baseline_traces)
            )
            if not row["counters_ok"]:
                raise ValueError("native turn counters are malformed or oversized")
            budget.check()
            # Same false positive as the turn query above: constant column names, values bound.
            # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query
            model_rows = con.execute(
                f"SELECT {_bounded_cell_sql('provider_id', 160)} AS provider_id, "
                f"{_bounded_cell_sql('model_id', 160)} AS model_id, "
                f"{_bounded_cell_sql('variant', 160)} AS variant, "
                f"{_bounded_cell_sql('status', 32)} AS status, "
                + _bounded_counter_sql(_ZCODE_DB_COUNTER_COLUMNS) + ", "
                f"{_bounded_cell_sql('trace_id', 160)} AS trace_id, "
                "(" + _counters_ok_sql(_ZCODE_DB_COUNTER_COLUMNS) + ") AS counters_ok "
                "FROM model_usage WHERE session_id = ? AND turn_id = ? "
                "ORDER BY started_at, id LIMIT ?",
                (owned, turn_id, _ZCODE_DB_REQUEST_LIMIT + 1),
            ).fetchall()
            requests_truncated = len(model_rows) > _ZCODE_DB_REQUEST_LIMIT
            model_rows = [
                {
                    **dict(model_row),
                    "provider_id": _cell_text(model_row["provider_id"]),
                    "model_id": _cell_text(model_row["model_id"]),
                    "variant": _cell_text(model_row["variant"]),
                    "status": _cell_text(model_row["status"]),
                    "trace_id": _cell_text(model_row["trace_id"]),
                }
                for model_row in model_rows[:_ZCODE_DB_REQUEST_LIMIT]
            ]
            if any(not model_row["counters_ok"] for model_row in model_rows):
                raise ValueError("native model counters are malformed or oversized")
            # the selection and counters reconcile only with records on
            # the turn's own trace; terminal statuses (completed or a real
            # provider error) carry legitimate partial evidence, a still
            # running record attests nothing.
            if trace_id:
                on_trace = [r for r in model_rows if r["trace_id"] == trace_id]
                excluded = [r for r in model_rows if r["trace_id"] != trace_id]
            else:
                on_trace = []
                excluded = list(model_rows)
            terminal_rows = [r for r in on_trace if r["status"] in {"completed", "error"}]
            running_rows = [r for r in on_trace if r["status"] not in {"completed", "error"}]
            selections = {
                (r["provider_id"], r["model_id"], r["variant"]) for r in terminal_rows
            }
            effective_model = None
            effective_effort = None
            if not requests_truncated:
                effective_model, effective_effort = _unique_zcode_selection(selections)
            reason = (
                "no final native JSON; counters and selection from the run-owned "
                "native database (partial evidence)"
            )
            conflicts = False
            if selections and len(selections) > 1:
                conflicts = True
            if excluded or running_rows:
                conflicts = True
            # reconcile the summary against the terminal request
            # evidence regardless of the summary's status. Terminal requests
            # are the attributable source — a summary that under-reports them
            # (zero defaults, partial rows) never outweighs confirmed work —
            # and without terminal requests the summary's own recorded values
            # are the only explainable source: zeros on a completed summary,
            # unknown on an unfinished one.
            if requests_truncated:
                # the bounded request read cannot attest the turn's
                # counters or selection; every summed axis stays unknown.
                tokens = dict.fromkeys(_COUNTERS)
            elif terminal_rows:
                tokens = _tokens_from_model_rows(terminal_rows)
            elif row["status"] == "completed":
                tokens = _zcode_db_tokens(dict(row))
            else:
                tokens = dict.fromkeys(_COUNTERS)
            # a CLOSED turn whose terminal request rows were all read
            # within the bound is a verified COMPLETE snapshot of the same
            # operation and may replace an earlier terminal-request SUBSET.
            # A still-running turn or a truncated read is a subset only —
            # the overall "partial" status never by itself licenses growth.
            closed = row["status"] in {"completed", "error", "cancelled"}
            counter_coverage = (
                "complete"
                if closed and not running_rows and not requests_truncated
                else "subset"
            )
            if requests_truncated:
                reason += (
                    "; the turn's model records exceeded the bounded read, "
                    "so its counters and selection stay unknown"
                )
            if conflicts:
                reason += (
                    "; conflicting or non-terminal model records (other traces "
                    "or still running) are excluded and do not attest a selection"
                )
            if truncated:
                reason += (
                    "; older turns beyond the bounded read stay unimported"
                )
            if current:
                attempt_label = f"{attempt_id}-turn-{turn_id}"
                started_at = (
                    item.get("started_at") if item is not run
                    else run.get("worker_started_at") or run.get("started_at")
                )
                finished_at = (
                    item.get("finished_at") if item is not run
                    else run.get("worker_finished_at") or run.get("finished_at")
                )
                exit_code = item.get("exit_code") if type(item.get("exit_code")) is int else None
                requested_model = (
                    _label(run.get("requested_model"), model=True)
                    if run.get("requested_model") else None
                )
                requested_effort = (
                    _label(run.get("requested_effort"))
                    if run.get("requested_effort") else None
                )
                provenance = "native-db-partial"
            else:
                # recorded or pre-baseline/ambiguous turns keep
                # historical attribution — the current attempt's timing, exit
                # and selection labels are never theirs. The merge below only
                # fills what the stored observation still lacks.
                attempt_label = f"native-history-turn-{turn_id}"
                started_at = finished_at = exit_code = None
                requested_model = requested_effort = None
                provenance = "native-db-historical"
                if not already_recorded:
                    reason += (
                        "; the turn is not bound to this invocation's "
                        "baseline, so attribution stays historical"
                    )
            # The slot binds the TURN identity, not the enumeration position:
            # a repeated observation of the same attempt replays per turn, and
            # a later capture that imports an older turn never collides with
            # the earlier capture's first slot.
            slot = ["zcode", str(run["id"]), stage, attempt_label]
            key = hashlib.sha256(json.dumps(slot).encode()).hexdigest()
            # the canonical key is the trace when the producer records
            # one (both ingestion directions carry it), with the turn key as
            # the alias — one invocation counts once in either order.
            if trace_id:
                native_key = json.dumps([
                    "zcode", _label(str(owned)), f"trace:{_label(str(trace_id))}",
                ])
                alias_keys = [json.dumps(["zcode", _label(str(owned)), _label(str(turn_id))])]
            else:
                native_key = json.dumps(["zcode", _label(str(owned)), _label(str(turn_id))])
                alias_keys = []
            last_sample = _commit_observation(root, {
                "schema_version": 1, "id": key, "provider": "zcode", "stage": stage,
                **base_labels,
                "attempt_id": _label(attempt_label),
                "requested_model": requested_model,
                "requested_effort": requested_effort,
                "cli_version": None,
                "native_session_id": _label(str(owned)),
                "native_turn_id": _label(str(turn_id)),
                "native_trace_id": _label(str(trace_id)) if trace_id else None,
                "effective_model": effective_model,
                "effective_effort": effective_effort,
                "source_last_at": None,
                "tokens": tokens,
                "usage_status": "partial",
                "reason": reason,
                "source_format": "zcode-native-db",
                "started_at": started_at,
                "finished_at": finished_at,
                "elapsed_seconds": _duration(started_at, finished_at),
                "exit_code": exit_code,
                "source_sha256": None,
                "provenance": provenance,
                "counter_coverage": counter_coverage,
                "monetary_cost": None, "quota_percentage": None,
            }, native_key, alias_keys, budget=budget)
            if _is_current_zcode_partial(last_sample, str(run["id"]), attempt_id):
                current_sample = last_sample
        return current_sample or last_sample


def _record_selection_resolution(run: dict[str, Any], sample: dict[str, Any]) -> None:
    """Record a verified requested-versus-effective selection mismatch.

    Compare each axis only when both the requested and effective value for
    that axis are known.
    """
    requested = run.get("requested_model")
    effective = sample.get("effective_model")
    requested_effort = run.get("requested_effort")
    effective_effort = sample.get("effective_effort")
    model_differs = (
        requested and effective
        and requested.removeprefix("account:") != effective.removeprefix("account:")
    )
    effort_differs = requested_effort and effective_effort and requested_effort != effective_effort
    if not (model_differs or effort_differs):
        return
    run["selection_mismatch"] = {
        "requested_model": requested,
        "effective_model": effective,
        "requested_effort": requested_effort,
        "effective_effort": effective_effort,
    }


def _resolve_receipt(row_id: str, redirects: dict[str, str]) -> str:
    """The end of a stored receipt-redirect chain, refusing a cycle."""
    canonical = row_id
    seen = {canonical}
    while canonical in redirects:
        target = redirects[canonical]
        if target in seen:
            raise ValueError("usage ledger receipt redirect is cyclic")
        seen.add(target)
        canonical = target
    return canonical


def usage_report(root: Path, *, provider: str | None = None, task_id: str | None = None) -> dict[str, Any]:
    """Bounded, read-only summary; missing counters never become measured zero."""
    path = app_path(root) / "usage" / "usage.sqlite3"
    samples = []
    redirects: dict[str, str] = {}
    truncated = False
    if app_path(root).is_symlink() or path.parent.is_symlink() or path.is_symlink():
        raise ValueError("usage storage must not be a symlink")
    if path.exists():
        if not stat.S_ISREG(require_local_metadata(path).st_mode):
            raise ValueError("usage storage must be a regular local file")
        # the report's whole readonly snapshot — the schema probe,
        # the alias validation and redirect scan, the sample read and every
        # row decode — shares one deadline/VM-step budget like the capture
        # and baseline reads. A LIMIT bounds rows, never work: a large
        # healthy table either finishes inside the bound or the report
        # refuses explicitly, never scanning unbounded and never reporting
        # a partial result as complete. Interruption surfaces as
        # sqlite3.OperationalError, the callers' controlled refusal.
        budget = _SqlBudget()
        db = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True,
                             timeout=min(1.0, budget.remaining()))
        db.set_progress_handler(budget.handler, _SQLITE_PROGRESS_TICKS)
        try:
            budget.check()
            # schema, redirect and sample reads describe ONE
            # consistent readonly snapshot inside a single bounded read
            # transaction — a receipt fold committed between them must never
            # mix a pre-fold redirect map with post-fold rows (the ledger is
            # WAL-journaled, so the held snapshot does not starve a writer).
            # The transaction is committed (rolled back on error) and the
            # connection closed whatever the outcome.
            with db:
                db.execute("BEGIN")
                # every issued receipt id stays resolvable. A folded
                # legacy split keeps its row with its own original attribution;
                # its ``receipt:<id>`` redirect names the canonical operation it
                # counts toward — exactly once, never once per receipt. A ledger
                # written before the aliases table existed simply has no
                # redirects: the read-only report stays compatible with that
                # schema and never creates or migrates the table just to read
                # historical evidence.
                has_aliases = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='observation_aliases'"
                ).fetchone() is not None
                if has_aliases:
                    # A stored alias is counted evidence: EVERY row must match
                    # a grammar the writers actually persist — a
                    # ``receipt:<issued id>`` tombstone or the canonical JSON
                    # identity key — or the report refuses instead of silently
                    # dropping it: a silently dropped tombstone lets the
                    # retained receipt spend again, and a malformed row can
                    # never be told apart from a corrupted one.
                    # Cells come through the shared byte-aware boundary: the
                    # true byte length is measured on the BLOB image, so a
                    # NUL-hidden suffix or an oversized value can never reach
                    # Python as a trusted prefix; TEXT affinity can turn a
                    # hostile number into an ordinary-looking short string,
                    # so types are checked explicitly. The redirect map keeps
                    # the first USAGE_MAX_ROWS validated receipt rows and
                    # stays honest about the rest.
                    for (a_ok, a_cell, t_ok, t_cell) in db.execute(
                        f"SELECT {_bounded_cell_ok_sql('alias', 512)}, "
                        f"{_bounded_cell_sql('alias', 512)}, "
                        f"{_bounded_cell_ok_sql('observation_id', 160)}, "
                        f"{_bounded_cell_sql('observation_id', 160)} "
                        "FROM observation_aliases"
                    ):
                        budget.check()
                        alias = _cell_text(a_cell)
                        target = _cell_text(t_cell)
                        if (not a_ok or not t_ok or alias is None
                                or not _alias_label(target)):
                            raise ValueError(
                                "usage ledger alias is malformed or oversized")
                        if alias.startswith("receipt:"):
                            if not _alias_label(alias[8:]):
                                raise ValueError(
                                    "usage ledger alias is malformed or oversized")
                            if len(redirects) < USAGE_MAX_ROWS:
                                redirects[alias[8:]] = target
                            else:
                                truncated = True
                        elif not _stored_identity_alias(alias):
                            raise ValueError(
                                "usage ledger alias is malformed or oversized")
                for ok, encoded in db.execute(
                    f"SELECT {_bounded_cell_ok_sql('sample', 16384)}, "
                    f"{_bounded_cell_sql('sample', 16384)} "
                    "FROM observations ORDER BY id LIMIT ?",
                    (USAGE_MAX_ROWS + 1,),
                ):
                    budget.check()
                    if len(samples) == USAGE_MAX_ROWS:
                        truncated = True
                        break
                    if not ok:
                        raise ValueError(
                            "usage ledger observation is malformed or oversized")
                    samples.append(_ledger_sample(_cell_text(encoded)))
        finally:
            db.close()
    live_ids = {sample["id"] for sample in samples}
    samples = [s for s in samples if (not provider or s["provider"] == provider) and (not task_id or s["task_id"] == task_id)]
    # A tombstoned receipt never counts, whatever scope its canonical
    # operation is reported under — its redirect resolves transitively to
    # the row that does count. A redirect cycle or a redirect naming a row
    # the bounded read never saw is invalid evidence and refuses; when the
    # read itself was truncated the missing target may simply be unfetched.
    for sample in samples:
        canonical = _resolve_receipt(sample["id"], redirects)
        if canonical != sample["id"] and canonical not in live_ids and not truncated:
            raise ValueError("usage ledger receipt redirect is unresolved")
        sample["canonical_id"] = canonical
    counted = [s for s in samples if s["canonical_id"] == s["id"]]
    # a canonical operation's contributing_receipts are issued
    # facts proving which folded rows it subsumes. A contributor that also
    # has a physical stored row must resolve — through however long a
    # tombstone chain — back to THIS operation before it counts: a lost,
    # renamed or contested tombstone can never silently let the retained
    # receipt spend again. A contributor with no stored row stays valid
    # (an incoming bridge receipt never had one), and a truncated read
    # leaves an unfetched target honestly unverified.
    for sample in counted:
        for receipt in sample.get("contributing_receipts") or ():
            receipt_id = receipt["id"]
            if receipt_id == sample["id"] or receipt_id not in live_ids:
                continue
            resolved = _resolve_receipt(receipt_id, redirects)
            if resolved != sample["id"] and (
                    resolved in live_ids or not truncated):
                raise ValueError("usage ledger receipt fold is contested")
    groups: dict[tuple, dict[str, Any]] = {}
    for sample in counted:
        selection = ("provider", "stage", "requested_model", "requested_effort", "effective_model", "effective_effort")
        key = tuple(sample.get(k) for k in selection)
        group = groups.setdefault(key, {
            **{k: sample.get(k) for k in selection},
            "samples": 0, "observed": 0, "partial": 0, "missing": 0,
            "known_token_sums": dict.fromkeys(_COUNTERS),
            "counter_samples": dict.fromkeys(_COUNTERS, 0), "known_elapsed_seconds": None,
            "timed_samples": 0, "failed_samples": 0,
            "monetary_cost": None, "quota_percentage": None,
        })
        group["samples"] += 1
        group[sample["usage_status"]] += 1
        group["failed_samples"] += sample["exit_code"] not in {None, 0}
        for counter, value in sample["tokens"].items():
            if value is not None:
                group["known_token_sums"][counter] = (group["known_token_sums"][counter] or 0) + value
                group["counter_samples"][counter] += 1
        if sample["elapsed_seconds"] is not None:
            group["known_elapsed_seconds"] = (group["known_elapsed_seconds"] or 0) + sample["elapsed_seconds"]
            group["timed_samples"] += 1
    measured_runs = {s["run_id"] for s in samples if s["run_id"]}
    unmeasured_runs = []
    legacy_coverage = "unknown"
    try:
        state = json.loads(_read_source(app_path(root) / "state.json"))
        runs = list(state.get("runs", {}).values())
        if len(runs) > USAGE_MAX_ROWS:
            truncated = True
        for run in runs[:USAGE_MAX_ROWS]:
            backend = str(run.get("backend", "")).removesuffix("_subagent")
            if (backend in {"codex", "zcode"} and (not provider or provider == backend)
                    and (not task_id or run.get("task_id") == task_id) and run.get("id") not in measured_runs):
                unmeasured_runs.append({"run_id": _label(run.get("id")), "task_id": _label(run.get("task_id")), "provider": backend})
        legacy_coverage = "current run ledger only; pruned history is unknown"
    except (OSError, ValueError, TypeError, AttributeError):
        legacy_coverage = "run ledger unavailable or unsupported"
    task_samples: dict[str, list[dict[str, Any]]] = {}
    for sample in counted:
        task_samples.setdefault(sample["task_id"], []).append(sample)
    tasks = []
    for identifier, rows in sorted(task_samples.items()):
        implementations = sum(s["stage"] == "implementation" for s in rows)
        tasks.append({"task_id": identifier, "implementation_invocations": implementations,
                      "repeat_implementation_invocations": max(0, implementations - 1),
                      "run_ids": sorted({s["run_id"] for s in rows if s["run_id"]}),
                      "accepted_delivery": "join with engagement report; invocation duration is not full-cycle time"})
    return {"schema_version": 1, "at": now(), "truncated": truncated,
            "scope": "recorded invocations only; unrecorded stages and historical runs are unknown",
            "stage_coverage": {stage: sum(s["stage"] == stage for s in counted) for stage in USAGE_STAGES},
            "groups": list(groups.values()), "observations": samples, "tasks": tasks,
            "unmeasured_runs": unmeasured_runs, "legacy_coverage": legacy_coverage,
            "calibration_ready": False, "note": "collection does not establish savings or change model policy"}
