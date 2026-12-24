"""
Dollar ceilings that hold while model calls run in parallel.

A call is admitted only while everything spent plus the most every running call can still cost is under each
ceiling it counts against; otherwise it waits for a running call to settle. The last call admitted is then the
only one that can cross a ceiling, however many run at once.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable
from datetime import datetime

from agent_kit.exceptions import BudgetExceededError


class SpendLimit:
    """One ceiling and the spend counted against it. ``limit_usd=None`` counts without ever refusing."""

    def __init__(self, limit_usd: float | None = None, parent: SpendLimit | None = None) -> None:
        self.limit_usd = limit_usd
        self.parent = parent  # the calling run's ceiling: a child's spend counts there as it happens
        self.spent_usd = 0.0
        self.name: str | None = None  # set on fleet budgets
        self.resets_at: datetime | None = None
        self.in_flight: list[float] = []  # the most each running call can cost
        self.settled = asyncio.Event()  # set, and replaced, whenever a running call ends

    def chain(self) -> list[SpendLimit]:
        """This ceiling and those above it, outermost first."""
        return [*(self.parent.chain() if self.parent else []), self]

    @property
    def exhausted(self) -> bool:
        return self.limit_usd is not None and self.spent_usd >= self.limit_usd

    @property
    def full(self) -> bool:
        """The running calls may use up what is left."""
        return self.limit_usd is not None and self.spent_usd + sum(self.in_flight) >= self.limit_usd

    def charge(self, usd: float, unreported: Callable[[], bool] | None = None) -> None:
        self.spent_usd += usd

    def error(self, waited_s: float | None = None) -> BudgetExceededError:
        return BudgetExceededError(
            scope="run" if self.name is None else "budget",
            limit_usd=self.limit_usd or 0.0,
            spent_usd=self.spent_usd,
            budget_name=self.name,
            resets_at=self.resets_at,
            waited_s=waited_s,
        )


class Admission:
    """A running call's hold on every ceiling it counts against."""

    def __init__(self, limits: list[SpendLimit], bound_usd: float) -> None:
        self._limits = limits
        self._bound_usd = bound_usd
        for limit in limits:
            limit.in_flight.append(bound_usd)

    def settle(self, usd: float, unreported: Callable[[], bool] | None = None) -> None:
        """Replace the hold with the call's real cost. ``unreported``: the budget server hasn't received it yet."""
        for limit in self._limits:
            limit.charge(usd, unreported)
        self.release()

    def release(self) -> None:
        """Drop the hold. Safe to call twice."""
        limits, self._limits = self._limits, []
        for limit in limits:
            limit.in_flight.remove(self._bound_usd)
            limit.settled.set()
            limit.settled = asyncio.Event()


async def admit(
    limits: Callable[[], Awaitable[list[SpendLimit]]], bound_usd: float | None, patience_s: float | None
) -> Admission:
    """
    Hold room for one call under every ceiling, waiting for running calls to settle when there is none.

    ``bound_usd`` is the most the call can cost; None (unknown) keeps other calls out until it settles.
    Raises BudgetExceededError when a ceiling is reached, or when no running call settles in ``patience_s``.
    """
    while True:
        current = await limits()
        for limit in current:
            if limit.exhausted:
                raise limit.error()
        full = next((limit for limit in current if limit.full), None)
        if full is None:
            return Admission(current, math.inf if bound_usd is None else bound_usd)
        try:
            await asyncio.wait_for(full.settled.wait(), patience_s)
        except asyncio.TimeoutError:
            raise full.error(waited_s=patience_s) from None
