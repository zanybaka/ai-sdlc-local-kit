"""One maintenance call owns all metadata reads, journal scans and Git invocations."""

from __future__ import annotations

import math
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path


class BudgetExceeded(ValueError):
    """Stop the pass even if a lower layer translates an earlier refusal."""


class MaintenanceBudget:
    def __init__(self, deadline: float, limits: dict[str, int]):
        if (type(deadline) not in (int, float) or not math.isfinite(deadline)
                or any(type(n) is not int or n < 0 for n in limits.values())):
            raise ValueError("finite maintenance deadline and nonnegative integer limits required")
        self.deadline = deadline
        self.exhausted: str | None = None
        self._limits = limits
        self._used = dict.fromkeys(limits, 0)
        self._sqlite_bytes = 0
        self._peak_steps = 0
        self._validation_steps = None
        self._peak_bytes = 0
        self._peak_reads = 0

    def usage(self) -> dict[str, int]:
        """SQLite bytes are the estimated journal share of metadata_bytes."""
        return dict(self._used, sqlite_bytes=self._sqlite_bytes)

    def remaining(self, key: str) -> int:
        return self._limits[key] - self._used[key]

    def _transaction_cost(self, path: Path) -> dict[str, int]:
        # Size both required database scans. Allow another 64 KiB for
        # journal growth and headroom over the observed validation costs.
        return {
            "transactions": 1,
            "metadata_bytes": 2 * (path.stat().st_size + 65536) + max(65536, 2 * self._peak_bytes),
            "metadata_reads": max(32, 2 * self._peak_reads),
            "sqlite_steps": max(8192, 2 * self._peak_steps),
        }

    def checkout_shortages(self, path: Path, transactions: int, *, ordinary: bool) -> list[str]:
        self.check()
        costs = self._transaction_cost(path)
        # Each connection runs the same integrity and FK scans once. Keep
        # the peak plus a second variable workload (at least the original
        # 8192-step floor). Never discount an unmeasured validation.
        if ordinary and self._validation_steps is not None:
            costs["sqlite_steps"] = self._peak_steps + max(8192, self._peak_steps - self._validation_steps)
        return [f"{key} remaining {self.remaining(key)}, need {transactions * unit} "
                f"({transactions} x {unit}, capacity {self.remaining(key) // unit})"
                for key, unit in costs.items() if self.remaining(key) < transactions * unit]

    def journal_capacity(self, path: Path, *, extra_bytes: int = 0, extra_reads: int = 0) -> int:
        """Admission estimate only. Every actual charge still uses the shared limits."""
        self.check()
        extra = {"metadata_bytes": extra_bytes, "metadata_reads": extra_reads}
        return min((self.remaining(key) - extra.get(key, 0)) // unit
                   for key, unit in self._transaction_cost(path).items())

    def check(self) -> None:
        if not self.exhausted and time.monotonic() >= self.deadline:
            self.exhausted = "maintenance deadline expired"
        if self.exhausted:
            raise BudgetExceeded(self.exhausted)

    def _charge(self, **costs: int) -> None:
        self.check()
        for key, amount in costs.items():
            if amount < 0:
                raise ValueError("negative maintenance cost")
            required = self._used[key] + amount
            if required > self._limits[key]:
                self.exhausted = f"maintenance {key} limit {self._limits[key]}, need at least {required}"
                raise BudgetExceeded(self.exhausted)
        for key, amount in costs.items():
            self._used[key] += amount

    def _scan(self, size: int) -> None:
        # The schema validator runs both integrity_check and foreign_key_check.
        # Reserve two database lengths even if SQLite serves pages from cache.
        self._charge(metadata_bytes=2 * size)
        self._sqlite_bytes += 2 * size

    def _progress(self) -> bool:
        # SQLite resets its instruction interval for each statement. A coarser
        # handler could miss every short statement in an entire transaction.
        if self.exhausted:
            return True
        self._used["sqlite_steps"] += 1
        if self._used["sqlite_steps"] >= self._limits["sqlite_steps"]:
            self.exhausted = f"maintenance sqlite_steps limit {self._limits['sqlite_steps']} reached"
        elif time.monotonic() >= self.deadline:
            self.exhausted = "maintenance deadline expired"
        return self.exhausted is not None


_active: ContextVar[MaintenanceBudget | None] = ContextVar("maintenance_budget", default=None)


def current_budget() -> MaintenanceBudget | None:
    return _active.get()


@contextmanager
def barrier_reserve(path: Path):
    """Keep the final transition to held inside the original limits, even on exhaustion."""
    budget = current_budget()
    if budget is None:
        yield nullcontext
        return
    budget.check()
    limits, deadline = budget._limits, budget.deadline
    costs = budget._transaction_cost(path)
    if any(budget.remaining(key) <= cost for key, cost in costs.items()):
        raise BudgetExceeded("maintenance transactions or metadata insufficient for barrier surrender")

    @contextmanager
    def surrender():
        # Only the failure path may spend the reserved slice. Preserve any
        # exhaustion for the enclosing operation and charge the same counters.
        budget._limits, budget.deadline = limits, deadline
        exhausted, budget.exhausted = budget.exhausted, None
        try:
            yield
        finally:
            budget.exhausted = exhausted or budget.exhausted

    budget._limits = {key: limit - costs.get(key, 0) for key, limit in limits.items()}
    budget.deadline -= min(0.1, max(0, deadline - time.monotonic()) / 8)
    try:
        yield surrender
    finally:
        budget._limits, budget.deadline = limits, deadline


@contextmanager
def maintenance_budget(
    *, deadline: float, max_metadata_bytes: int = 512 * 1024 * 1024, max_metadata_reads: int = 65536,
    max_transactions: int = 512, max_sqlite_steps: int = 50_000_000, max_git_calls: int = 64,
) -> Iterator[MaintenanceBudget]:
    requested = MaintenanceBudget(deadline, {
        "metadata_bytes": max_metadata_bytes, "metadata_reads": max_metadata_reads,
        "transactions": max_transactions, "sqlite_steps": max_sqlite_steps, "git_calls": max_git_calls,
    })
    if (budget := _active.get()) is not None:
        # A turn can impose a smaller allowance within a shared close pass.
        # Its reads and any exhaustion remain visible to the enclosing caller.
        previous = budget.deadline, budget._limits
        budget.deadline = min(deadline, budget.deadline)
        budget._limits = {key: min(budget._used[key] + cap, budget._limits[key])
                          for key, cap in requested._limits.items()}
        try:
            yield budget
        finally:
            budget.deadline, budget._limits = previous
        return
    token = _active.set(requested)
    try:
        yield requested
    finally:
        _active.reset(token)


def bounded_deadline(deadline: float) -> float:
    budget = _active.get()
    if budget is None:
        return deadline
    budget.check()
    return min(deadline, budget.deadline)


def charge_metadata(size: int) -> None:
    if (budget := _active.get()) is not None:
        budget._charge(metadata_reads=1, metadata_bytes=size)


def charge_git() -> None:
    if (budget := _active.get()) is not None:
        budget._charge(git_calls=1)


@contextmanager
def journal_validation():
    budget = current_budget()
    if budget is None:
        yield
        return
    before = budget.usage()["sqlite_steps"]
    yield
    cost = budget.usage()["sqlite_steps"] - before
    if budget._validation_steps is None or cost < budget._validation_steps:
        budget._validation_steps = cost


@contextmanager
def sqlite_budget(db: sqlite3.Connection, path: Path) -> Iterator[Callable[[], None]]:
    """Guard a fresh journal connection. Recheck its snapshot after BEGIN."""
    budget = _active.get()
    if budget is None:
        yield lambda: None
        return

    budget._charge(transactions=1)
    if budget._used["sqlite_steps"] >= budget._limits["sqlite_steps"]:
        budget.exhausted = f"maintenance sqlite_steps limit {budget._limits['sqlite_steps']} reached"
        raise BudgetExceeded(budget.exhausted)
    reserved = path.lstat().st_size
    budget._scan(reserved)

    def recheck() -> None:
        pages = db.execute("PRAGMA page_count").fetchone()[0]
        size = db.execute("PRAGMA page_size").fetchone()[0]
        budget._scan(max(0, pages * size - reserved))

    db.set_progress_handler(budget._progress, 1)
    before = budget.usage()
    try:
        yield recheck
    except sqlite3.Error as exc:
        if budget.exhausted:
            raise BudgetExceeded(budget.exhausted) from exc
        raise
    finally:
        db.set_progress_handler(None, 0)
        used = budget.usage()
        budget._peak_steps = max(budget._peak_steps, used["sqlite_steps"] - before["sqlite_steps"])
        budget._peak_reads = max(budget._peak_reads, used["metadata_reads"] - before["metadata_reads"])
        other = used["metadata_bytes"] - before["metadata_bytes"] - (used["sqlite_bytes"] - before["sqlite_bytes"])
        budget._peak_bytes = max(budget._peak_bytes, other)
