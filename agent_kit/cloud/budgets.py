"""
BudgetGuard — enforce agent-kit Cloud fleet budgets in-process.

Fetches /v1/budgets/status for an agent at most every ``refresh_interval_s`` and adds
this process's spend the server hasn't received, so one process can't overshoot between
refreshes. Agent runs hold room for each model call (see agent_kit.spend), so parallel
runs sharing a guard pass a budget by at most one call. If status can't be fetched the
guard fails open unless ``fail_closed``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import httpx

from agent_kit.exceptions import BudgetExceededError
from agent_kit.spend import SpendLimit

if TYPE_CHECKING:
    from agent_kit.cloud.reporter import CloudReporter

logger = logging.getLogger("agent_kit.cloud")

_STATUS_PATH = "/v1/budgets/status"


class _FleetLimit(SpendLimit):
    """One fleet budget: the server's figure plus this process's spend missing from it."""

    def __init__(self) -> None:
        super().__init__(0.0)
        self._tripped = False
        self._charges: list[tuple[float, Callable[[], bool] | None]] = []

    @property
    def exhausted(self) -> bool:
        return self._tripped or super().exhausted

    def charge(self, usd: float, unreported: Callable[[], bool] | None = None) -> None:
        super().charge(usd, unreported)
        if usd > 0:
            self._charges.append((usd, unreported))

    def forget_reported(self) -> None:
        """Before a fetch: drop the charges its answer will include. ``spent_usd`` stands until update()."""
        self._charges = [c for c in self._charges if c[1] is not None and c[1]()]

    def update(self, budget: dict[str, Any]) -> None:
        self.limit_usd = float(budget.get("limit_usd") or 0.0)
        self.spent_usd = float(budget.get("spent_usd") or 0.0) + sum(usd for usd, _ in self._charges)
        self.name = str(budget.get("name") or budget.get("id") or "budget")
        self.resets_at = _parse_time(budget.get("resets_at"))
        self._tripped = bool(budget.get("tripped"))


@dataclass
class _Entry:
    fetched_at: float
    limits: list[SpendLimit]


class BudgetGuard:
    def __init__(
        self,
        reporter: CloudReporter,
        refresh_interval_s: float = 30.0,
        fail_closed: bool = False,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._reporter = reporter
        self._refresh_interval_s = refresh_interval_s
        self._fail_closed = fail_closed
        self._http = http_client
        self._entries: dict[tuple[str, str], _Entry] = {}
        self._limits: dict[str, _FleetLimit] = {}  # by budget id: agents under one budget share it
        self._lock = asyncio.Lock()

    async def check(self, agent_name: str, project: str) -> None:
        """Raise BudgetExceededError if any budget covering this agent is exhausted."""
        for limit in await self.limits(agent_name, project):
            if limit.exhausted:
                raise limit.error()

    async def limits(self, agent_name: str, project: str) -> list[SpendLimit]:
        """The budgets covering this agent; none when status is unavailable and the guard fails open."""
        entry = await self._current(agent_name, project)
        if entry is not None:
            return entry.limits
        if self._fail_closed:
            raise BudgetExceededError(scope="budget", limit_usd=0.0, spent_usd=0.0)
        return []

    def record_spend(self, agent_name: str, project: str, usd: float) -> None:
        """Count spend that the server's status doesn't include yet."""
        entry = self._entries.get((project, agent_name))
        if entry is not None and usd > 0:
            for limit in entry.limits:
                limit.charge(usd)

    async def _current(self, agent_name: str, project: str) -> _Entry | None:
        key = (project, agent_name)
        entry = self._entries.get(key)
        if entry is not None and time.monotonic() - entry.fetched_at < self._refresh_interval_s:
            return entry
        async with self._lock:
            entry = self._entries.get(key)
            if entry is not None and time.monotonic() - entry.fetched_at < self._refresh_interval_s:
                return entry
            for known in self._limits.values():
                known.forget_reported()
            budgets = await self._fetch(agent_name, project)
            if budgets is None:
                return entry  # keep the last known status, retry on the next check
            limits: list[SpendLimit] = []
            for budget in budgets:
                limit = self._limits.setdefault(str(budget.get("id") or budget.get("name")), _FleetLimit())
                limit.update(budget)
                limits.append(limit)
            fresh = _Entry(fetched_at=time.monotonic(), limits=limits)
            self._entries[key] = fresh
            return fresh

    async def _fetch(self, agent_name: str, project: str) -> list[dict[str, Any]] | None:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(5.0))
        try:
            resp = await self._http.get(
                f"{self._reporter.base_url}{_STATUS_PATH}",
                params={"project": project, "agent_name": agent_name},
                headers={"Authorization": f"Bearer {self._reporter.api_key}"},
            )
            resp.raise_for_status()
            budgets = resp.json().get("budgets", [])
            return [b for b in budgets if isinstance(b, dict)]
        except Exception as exc:
            logger.debug("agent-kit Cloud: budget status unavailable: %s", exc)
            return None


def _parse_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
