"""
Hosted plans: what each tier may do on agent-kit Cloud, and who may change an org's tier.

Only the operator (``agentkit-server set-tier``) or a payment (app/billing.py) changes a tier; a customer's own
key cannot. Limits apply to an org only after the operator switches them on (``agentkit-server limits <org> on``).
They are off for every org that existed before plans did, and the SDK and self-hosted servers stay unlimited.

A run counts once, in the calendar month (UTC) in which its first event arrives. Over the month's limit the events of
a new run are refused; a run that was already counted keeps sending turns, finishes, and keeps its audit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import insert
from app.models import CloudEventLog, Organization, RunUsage


@dataclass(frozen=True)
class Plan:
    monthly_runs: int | None  # None: unlimited
    price_cents: int | None  # USD a month through Square checkout; None: not sold there


# Placeholders until the real ones are set. The one place limits and prices live.
PLANS: dict[str, Plan] = {
    "free": Plan(monthly_runs=1_000, price_cents=None),
    "pro": Plan(monthly_runs=100_000, price_cents=4_900),
    "enterprise": Plan(monthly_runs=None, price_cents=None),
}
TIERS = tuple(PLANS)


def month_of(now: datetime) -> str:
    return now.strftime("%Y-%m")


async def set_tier(org: Organization, tier: str, db: AsyncSession) -> None:
    """For the operator CLI and payments only. Commits."""
    if tier not in PLANS:
        raise ValueError(f"unknown tier {tier!r}; one of {', '.join(TIERS)}")
    org.tier = tier
    await db.commit()


def run_limit(org: Organization) -> int | None:
    """This month's run limit for the org, or None when it has none."""
    if not org.limits_on:
        return None
    return PLANS.get(org.tier, PLANS["free"]).monthly_runs


async def runs_this_month(org_id: str, db: AsyncSession, now: datetime | None = None) -> int:
    month = month_of(now or datetime.utcnow())
    runs = await db.scalar(select(RunUsage.runs).where(RunUsage.org_id == org_id, RunUsage.month == month))
    return runs or 0


SEEN, COUNTED, REFUSED = "seen", "counted", "refused"


async def admit(raw: dict, org_id: str, limit: int | None, db: AsyncSession) -> str:
    """
    SEEN or COUNTED to store the event, REFUSED to leave it out. With a limit, the first event of any type that names
    a run counts the run, unless the month is full. COUNTED holds the org's counter row: commit soon.
    """
    run_id = raw.get("run_id") or ""
    if limit is None or not run_id:
        return SEEN
    seen = await db.scalar(select(exists().where(CloudEventLog.org_id == org_id, CloudEventLog.run_id == run_id)))
    if seen:
        return SEEN
    month = month_of(datetime.utcnow())
    await db.execute(insert(RunUsage, db).values(org_id=org_id, month=month, runs=0).on_conflict_do_nothing())
    # One statement, so parallel batches cannot both take the last run
    counted = await db.execute(
        update(RunUsage)
        .where(RunUsage.org_id == org_id, RunUsage.month == month, RunUsage.runs < limit)
        .values(runs=RunUsage.runs + 1)
    )
    return COUNTED if counted.rowcount == 1 else REFUSED
