"""
Dollar ceilings that hold while model calls run in parallel.

A call is admitted only while everything spent plus the most every running call can still cost is under each
ceiling it counts against; otherwise it waits for a running call to settle. The last call admitted is then the
only one that can cross a ceiling, however many run at once.
"""

from __future__ import annotations

import asyncio
import math
import threading
from collections.abc import Awaitable, Callable
from datetime import datetime

from agent_kit.exceptions import BudgetExceededError

# Runs on several threads can share a fleet budget. Never held across an await.
_lock = threading.Lock()


class SpendLimit:
    """One ceiling and the spend counted against it. ``limit_usd=None`` counts without ever refusing."""

    def __init__(self, limit_usd: float | None = None, parent: SpendLimit | None = None) -> None:
        self.limit_usd = limit_usd
        self.parent = parent  # the calling run's ceiling: a child's spend counts there as it happens
        self.spent_usd = 0.0
        self.name: str | None = None  # set on fleet budgets
        self.resets_at: datetime | None = None
        self.in_flight: list[Admission] = []
        self.waiters: list[asyncio.Future[None]] = []  # calls waiting for a running one to end

    def chain(self) -> list[SpendLimit]:
        """This ceiling and those above it, outermost first."""
        return [*(self.parent.chain() if self.parent else []), self]

    @property
    def capped(self) -> bool:
        """This ceiling or one above it can refuse a call."""
        return any(s.limit_usd is not None for s in self.chain())

    @property
    def exhausted(self) -> bool:
        return self.limit_usd is not None and self.spent_usd >= self.limit_usd

    @property
    def full(self) -> bool:
        """The running calls may use up what is left."""
        return self.limit_usd is not None and self.spent_usd + sum(a.bound_usd for a in self.in_flight) >= self.limit_usd

    def charge(self, usd: float, unreported: Callable[[], bool] | None = None) -> None:
        self.spent_usd += usd

    def error(self, blocked: str | None = None) -> BudgetExceededError:
        return BudgetExceededError(
            scope="run" if self.name is None else "budget",
            limit_usd=self.limit_usd or 0.0,
            spent_usd=self.spent_usd,
            budget_name=self.name,
            resets_at=self.resets_at,
            blocked=blocked,
        )


class Admission:
    """A running call's hold on every ceiling it counts against."""

    def __init__(self, limits: list[SpendLimit], bound_usd: float, patience_s: float | None) -> None:
        self._limits = limits
        self.bound_usd = bound_usd  # the most the call can cost
        self.patience_s = patience_s  # how long it can take, retries included; None = no limit
        self.task = asyncio.current_task()
        for limit in limits:
            limit.in_flight.append(self)

    def settle(self, usd: float, unreported: Callable[[], bool] | None = None) -> None:
        """Replace the hold with the call's real cost. ``unreported``: the budget server hasn't received it yet."""
        with _lock:
            for limit in self._limits:
                limit.charge(usd, unreported)
        self.release()

    def release(self) -> None:
        """Drop the hold. Safe to call twice."""
        with _lock:
            limits, self._limits = self._limits, []
            waiters: list[asyncio.Future[None]] = []
            for limit in limits:
                limit.in_flight.remove(self)
                waiters += limit.waiters
                limit.waiters = []
        for waiter in waiters:
            try:
                waiter.get_loop().call_soon_threadsafe(_wake, waiter)
            except RuntimeError:  # its event loop is closed
                pass


def _wake(waiter: asyncio.Future[None]) -> None:
    if not waiter.done():
        waiter.set_result(None)


async def admit(
    limits: Callable[[], Awaitable[list[SpendLimit]]], bound_usd: float | None, patience_s: float | None
) -> Admission:
    """
    Hold room for one call under every ceiling, waiting for running calls to settle when there is none.

    ``bound_usd`` is the most the call can cost; None (unknown) keeps other calls out until it settles.
    ``patience_s`` is how long the call can take. Raises BudgetExceededError when a ceiling is reached, and
    when the running calls can't settle: all are overdue, or one is a stream the waiting task is reading.
    """
    while True:
        current = await limits()
        with _lock:
            for limit in current:
                if limit.exhausted:
                    raise limit.error()
            full = next((limit for limit in current if limit.full), None)
            if full is None:
                return Admission(current, math.inf if bound_usd is None else bound_usd, patience_s)
            if any(a.task is asyncio.current_task() for a in full.in_flight):
                raise full.error("one is a stream this task has not finished reading")
            waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            full.waiters.append(waiter)
            allowed = [a.patience_s for a in full.in_flight]
        longest = None if None in allowed else max(s for s in allowed if s is not None)
        try:
            await asyncio.wait_for(waiter, longest)
        except asyncio.TimeoutError:
            raise full.error(f"none finished within {longest:g}s") from None
        finally:
            with _lock:
                if waiter in full.waiters:
                    full.waiters.remove(waiter)
