"""Current circuit breaker states. Each provider an agent uses in a project has its own breaker."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CircuitBreakerEvent

# A breaker without any event for this long is ignored: its process has most likely stopped.
STALE_AFTER = timedelta(days=7)
# Worst first. Ingest stores any state a client sends: an unknown one (2) must not pass for closed.
_STATE_RANK = {"open": 0, "half_open": 1, "closed": 3}


def worst_state(states: set[str]) -> str:
    return min(states, key=lambda s: (_STATE_RANK.get(s, 2), s), default="closed")


async def breaker_states(
    org_id: str, db: AsyncSession, project: str | None = None
) -> dict[tuple[str, str], str]:
    """The worst latest state of each (agent_name, project): the latest event per provider, then the worst."""
    q = select(CircuitBreakerEvent).where(
        CircuitBreakerEvent.org_id == org_id,
        CircuitBreakerEvent.occurred_at >= datetime.utcnow() - STALE_AFTER,
    )
    if project:
        q = q.where(CircuitBreakerEvent.project == project)
    result = await db.execute(q.order_by(CircuitBreakerEvent.occurred_at))
    latest = {(ev.agent_name, ev.project, ev.resource): ev.new_state for ev in result.scalars()}
    states: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (agent_name, proj, _), state in latest.items():
        states[(agent_name, proj)].add(state)
    return {key: worst_state(s) for key, s in states.items()}
