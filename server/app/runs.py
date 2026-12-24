"""Run lookups. A run id is unique only within its organization, so every lookup takes both."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ActiveRunCache, AuditRun


async def find_run(org_id: str, run_id: str, db: AsyncSession) -> AuditRun | None:
    result = await db.execute(select(AuditRun).where(AuditRun.org_id == org_id, AuditRun.run_id == run_id))
    return result.scalar_one_or_none()


async def find_active_run(org_id: str, run_id: str, db: AsyncSession) -> ActiveRunCache | None:
    result = await db.execute(
        select(ActiveRunCache).where(ActiveRunCache.org_id == org_id, ActiveRunCache.run_id == run_id)
    )
    return result.scalar_one_or_none()
