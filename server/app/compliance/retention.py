"""
Audit retention: per-org limit, legal holds, and purge with signed receipts.

Nothing is deleted unless the org has set a limit. Only audit runs and their events are purged; metrics retention is separate. Every
deleted run leaves a DeletionReceipt signed with the active signing key, written in
the same transaction as the deletion.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.compliance import signing
from app.models import AuditEvent, AuditRun, DeletionReceipt, LegalHold, Organization

logger = logging.getLogger("agentkit.cloud.compliance")

MAX_RETENTION_DAYS = 2555  # 7 years
RECEIPT_FIELDS = (
    "run_id", "org_id", "project", "agent_name", "final_root_hash", "event_count",
    "chain_origin", "started_at", "completed_at", "deleted_at", "reason",
)


def effective_retention(org: Organization) -> tuple[int | None, str]:
    """The org's limit in days and where it comes from; None keeps audit data until a limit is set."""
    if org.audit_retention_days:
        return org.audit_retention_days, "override"
    return None, "default"


def receipt_fields(receipt: DeletionReceipt) -> dict[str, Any]:
    """The exact fields a receipt's signature covers."""
    values: dict[str, Any] = {}
    for name in RECEIPT_FIELDS:
        value = getattr(receipt, name)
        values[name] = value.isoformat() if isinstance(value, datetime) else value
    return values


async def lock_org(org_id: str, db: AsyncSession) -> Organization | None:
    """Re-read the org and lock its row until the transaction ends.

    A purge and a new legal hold both do this first, so one always sees what the other did.
    key_share makes it FOR NO KEY UPDATE: rows that reference the org, such as arriving runs, need not wait.
    """
    return await db.get(Organization, org_id, populate_existing=True, with_for_update={"key_share": True})


async def purge_expired(db: AsyncSession, now: datetime | None = None, batch_size: int = 500) -> int:
    """Delete expired, unheld audit runs org by org; one transaction per org batch."""
    current = now or datetime.utcnow()
    total = 0
    # Plain ids: a rollback expires every loaded object, so an org held across one can't be read
    with_limit = select(Organization.id).where(Organization.audit_retention_days.is_not(None))
    for org_id in (await db.execute(with_limit)).scalars().all():
        try:
            org = await lock_org(org_id, db)  # before the limit and the holds are read
            if org is None:  # deleted since the ids were read
                continue
            total += await _purge_org(org, db, current, batch_size)
            await db.commit()
        except Exception:
            logger.exception("Audit purge failed for org %s", org_id)  # first: the rollback can fail too
            await db.rollback()
    return total


async def _purge_org(org: Organization, db: AsyncSession, now: datetime, batch_size: int) -> int:
    days, _ = effective_retention(org)
    if days is None:
        return 0
    holds = (
        await db.execute(select(LegalHold).where(LegalHold.org_id == org.id, LegalHold.released_at.is_(None)))
    ).scalars().all()
    held_projects = {h.project for h in holds if h.project}
    held_runs = {h.run_id for h in holds if h.run_id}

    q = (
        select(AuditRun)
        .where(
            AuditRun.org_id == org.id,
            # completed_at is what the sender claims; a run is also kept that long after it was received
            AuditRun.created_at < now - timedelta(days=days),
            func.coalesce(AuditRun.completed_at, AuditRun.created_at) < now - timedelta(days=days),
        )
        .order_by(AuditRun.created_at)
        .limit(batch_size)
    )
    if held_projects:
        q = q.where(AuditRun.project.not_in(held_projects))
    if held_runs:
        q = q.where(AuditRun.run_id.not_in(held_runs))
    runs = (await db.execute(q)).scalars().all()

    for run in runs:
        receipt = DeletionReceipt(
            org_id=org.id,
            run_id=run.run_id,
            project=run.project,
            agent_name=run.agent_name,
            final_root_hash=run.final_root_hash,
            event_count=run.event_count,
            chain_origin=run.chain_origin,
            started_at=run.started_at,
            completed_at=run.completed_at,
            deleted_at=now,
            reason="retention",
            kid="",
            signature="",
        )
        receipt.kid, receipt.signature = await signing.sign(db, signing.canonical_bytes(receipt_fields(receipt)))
        db.add(receipt)
        await db.execute(delete(AuditEvent).where(AuditEvent.org_id == org.id, AuditEvent.run_id == run.run_id))
        await db.delete(run)
    return len(runs)
