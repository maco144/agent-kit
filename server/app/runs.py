"""Run lookups. A run id is unique only within its organization, so every lookup takes both."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ActiveRunCache, AuditRun

_ACTIVE_WINDOW = timedelta(hours=1)


def is_active(now: datetime) -> ColumnElement[bool]:
    """In-progress runs whose last activity, or start when there is none yet, is within the last hour."""
    return func.coalesce(ActiveRunCache.last_event_at, ActiveRunCache.started_at) >= now - _ACTIVE_WINDOW


async def find_run(org_id: str, run_id: str, db: AsyncSession) -> AuditRun | None:
    result = await db.execute(select(AuditRun).where(AuditRun.org_id == org_id, AuditRun.run_id == run_id))
    return result.scalar_one_or_none()


async def find_active_run(
    org_id: str, run_id: str, db: AsyncSession, lock: bool = False
) -> ActiveRunCache | None:
    """With lock, the latest committed row, which no parallel request can change until this one commits."""
    query = select(ActiveRunCache).where(ActiveRunCache.org_id == org_id, ActiveRunCache.run_id == run_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await db.execute(query)).scalar_one_or_none()


def active_since(cutoff: datetime) -> ColumnElement[bool]:
    """In-progress runs whose last turn, or start when there is none yet, is at or after the cutoff."""
    return func.coalesce(ActiveRunCache.last_event_at, ActiveRunCache.started_at) >= cutoff
