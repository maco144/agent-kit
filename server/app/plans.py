"""
Hosted plans: what each tier may do on agent-kit Cloud, and who may change an org's tier.

Only the operator (``agentkit-server set-tier``) or a payment (app/billing.py) changes a tier; a customer's own
key cannot. Limits apply to an org only after the operator switches them on (``agentkit-server limits <org> on``).
They are off for every org that existed before plans did, and the SDK and self-hosted servers stay unlimited.

A run counts in the calendar month (UTC) in which its first event arrives, and again in each later month it sends
events and after every EVENTS_PER_RUN events. Over the month's limit the events of a new run are refused. A run that
counted before but cannot count again still has FINISHING_EVENTS events to end and keep its audit.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import insert
from app.models import Organization, RunCount, RunUsage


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


async def set_tier(org: Organization, tier: str, db: AsyncSession, commit: bool = True) -> None:
    """For the operator CLI and payments (app/billing.py) only."""
    if tier not in PLANS:
        raise ValueError(f"unknown tier {tier!r}; one of {', '.join(TIERS)}")
    org.tier = tier
    if commit:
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


# A run counts again after this many events, so one run id cannot carry unlimited work
EVENTS_PER_RUN = 1_000
# Events that end a run or keep its audit. A run that counted before but cannot count again still gets this many
# of them, so it finishes and keeps its audit.
FINISHING = ("run_complete", "run_error", "audit_flush")
FINISHING_EVENTS = 100

SEEN, KNOWN, COUNTED, REFUSED = "seen", "known", "counted", "refused"


async def admit(raw: dict, org_id: str, limit: int | None, db: AsyncSession, events: int = 1) -> str:
    """
    SEEN, KNOWN or COUNTED to store the event, REFUSED to leave it out. With a limit, any event that names a run counts
    the run when it is new, in a new month, or past EVENTS_PER_RUN events since it last counted, unless the month is
    full. ``events`` is how many events the call stands for. Anything but SEEN holds the run's row and maybe the org's counter: commit soon.
    """
    run_id = raw.get("run_id") or ""
    if limit is None or not run_id:
        return SEEN
    month = month_of(datetime.utcnow())
    this_run = (RunCount.org_id == org_id, RunCount.run_id == run_id)
    await db.execute(insert(RunCount, db).values(org_id=org_id, run_id=run_id, events=0).on_conflict_do_nothing())
    run = (
        await db.execute(
            update(RunCount).where(*this_run).values(events=RunCount.events + events)
            .returning(RunCount.month, RunCount.events, RunCount.finishing)
        )
    ).one()
    if run.month == month and run.events <= EVENTS_PER_RUN:
        return KNOWN
    if await _count_run(org_id, month, limit, db):
        await db.execute(update(RunCount).where(*this_run).values(month=month, events=events, finishing=0))
        return COUNTED
    if run.month is not None and raw.get("event_type") in FINISHING and run.finishing + events <= FINISHING_EVENTS:
        await db.execute(update(RunCount).where(*this_run).values(finishing=RunCount.finishing + events))
        return KNOWN
    return REFUSED


async def _count_run(org_id: str, month: str, limit: int, db: AsyncSession) -> bool:
    await db.execute(insert(RunUsage, db).values(org_id=org_id, month=month, runs=0).on_conflict_do_nothing())
    # One statement, so parallel batches cannot both take the last run
    counted = await db.execute(
        update(RunUsage)
        .where(RunUsage.org_id == org_id, RunUsage.month == month, RunUsage.runs < limit)
        .values(runs=RunUsage.runs + 1)
    )
    return counted.rowcount == 1
