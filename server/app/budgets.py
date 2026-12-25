"""
Fleet budgets: calendar-period spend ceilings for matching agents.

Spend = metric snapshots in the current UTC period + cost of unfinished runs active in it,
so a runaway run counts before it finishes and a silent one keeps counting: its money is
spent. evaluate_budgets() reconciles each budget's
tripped state and fires / resolves budget_exceeded alerts on transitions only.

A transition is recorded for every rule before anything is sent. Until its message is out, a firing
is "pending" (then "firing") or "resolving" (then "resolved"); the worker retries only those.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ActiveRunCache, AgentMetricSnapshot, AlertFiring, AlertRule, Budget
from app.runs import active_since

logger = logging.getLogger("agentkit.cloud.budgets")

PERIODS = ("daily", "weekly", "monthly")
Unsent = list[tuple[AlertRule, AlertFiring]]


def period_start(period: str, now: datetime) -> datetime:
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "daily":
        return day
    if period == "weekly":
        return day - timedelta(days=day.weekday())
    if period == "monthly":
        return day.replace(day=1)
    raise ValueError(f"unknown period {period!r}")


def period_end(period: str, start: datetime) -> datetime:
    if period == "daily":
        return start + timedelta(days=1)
    if period == "weekly":
        return start + timedelta(days=7)
    if period == "monthly":
        return start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    raise ValueError(f"unknown period {period!r}")


def matches(budget: Budget, project: str, agent_name: str) -> bool:
    return budget.project in ("*", project) and budget.agent_name in ("*", agent_name)


@dataclass
class BudgetStatus:
    budget: Budget
    spent_usd: float
    remaining_usd: float
    tripped: bool
    period_start: datetime
    resets_at: datetime


async def budget_status(budget: Budget, db: AsyncSession, now: datetime) -> BudgetStatus:
    start = period_start(budget.period, now)

    snapshots = select(func.coalesce(func.sum(AgentMetricSnapshot.cost_usd), 0.0)).where(
        AgentMetricSnapshot.org_id == budget.org_id,
        AgentMetricSnapshot.bucket >= start,
    )
    in_flight = select(func.coalesce(func.sum(ActiveRunCache.cost_so_far_usd), 0.0)).where(
        ActiveRunCache.org_id == budget.org_id,
        active_since(start),
    )
    if budget.project != "*":
        snapshots = snapshots.where(AgentMetricSnapshot.project == budget.project)
        in_flight = in_flight.where(ActiveRunCache.project == budget.project)
    if budget.agent_name != "*":
        snapshots = snapshots.where(AgentMetricSnapshot.agent_name == budget.agent_name)
        in_flight = in_flight.where(ActiveRunCache.agent_name == budget.agent_name)

    spent = float((await db.execute(snapshots)).scalar_one()) + float((await db.execute(in_flight)).scalar_one())
    return BudgetStatus(
        budget=budget,
        spent_usd=spent,
        remaining_usd=max(0.0, budget.limit_usd - spent),
        tripped=bool(budget.enabled) and spent >= budget.limit_usd,
        period_start=start,
        resets_at=period_end(budget.period, start),
    )


async def evaluate_budgets(
    org_id: str, db: AsyncSession, now: datetime | None = None
) -> list[BudgetStatus]:
    """Compute live status for every budget in the org and reconcile trip state + alerts."""
    current = now or datetime.utcnow()
    budgets = (await db.execute(select(Budget).where(Budget.org_id == org_id).order_by(Budget.created_at))).scalars().all()
    statuses = [await budget_status(b, db, current) for b in budgets]

    unsent: Unsent = []
    for status in statuses:
        budget = status.budget
        stale_trip = budget.tripped_at is not None and budget.tripped_at < status.period_start
        if status.tripped and (budget.tripped_at is None or stale_trip):
            budget.tripped_at = current
            unsent += await _record_trip(status, db)
        elif not status.tripped and budget.tripped_at is not None:
            budget.tripped_at = None
            unsent += await _record_close(org_id, budget.id, db, any_tripped=any(s.tripped for s in statuses))
    await _send_all(unsent, db)
    return statuses


async def resolve_budget_alerts(
    org_id: str, budget_id: str, db: AsyncSession, any_tripped: bool = False
) -> None:
    """Resolve alerts for one budget; wildcard rules resolve only when no budget is tripped."""
    await _send_all(await _record_close(org_id, budget_id, db, any_tripped), db)


async def evaluate_all_budgets(db: AsyncSession, now: datetime | None = None) -> None:
    """Background worker entry point: every org with a budget."""
    org_ids = (await db.execute(select(Budget.org_id).distinct())).scalars().all()
    for org_id in org_ids:
        try:
            async with db.begin_nested():  # one org's failure rolls back only that org
                await evaluate_budgets(org_id, db, now)
        except Exception as exc:
            logger.warning("Budget evaluation failed for org %s: %s", org_id, exc)


async def retry_unsent_alerts(db: AsyncSession) -> None:
    """Send the budget alerts that failed. Only the worker calls this: two callers could send one twice."""
    unsent = AlertFiring.state.in_(("pending", "resolving"))
    for firing_id in (await db.scalars(select(AlertFiring.id).where(unsent).order_by(AlertFiring.fired_at))).all():
        # Locked and read again: a request may have closed the budget since
        row = (await db.execute(
            select(AlertRule, AlertFiring)
            .join(AlertFiring, AlertFiring.rule_id == AlertRule.id)
            .where(AlertFiring.id == firing_id, unsent)
            .with_for_update(of=AlertFiring)
            .execution_options(populate_existing=True)
        )).one_or_none()
        if row is not None:
            rule, firing = row
            if firing.state == "pending" and not _notifies(rule, firing.context["budget_id"]):
                await db.delete(firing)  # muted or changed since: it stays quiet, also after an unmute
            else:
                await _send(rule, firing, db)
        await db.commit()  # one at a time: a later failure must not undo the record of a sent alert


async def _record_trip(status: BudgetStatus, db: AsyncSession) -> Unsent:
    budget = status.budget
    context = {
        "budget_id": budget.id,
        "budget_name": budget.name,
        "project": budget.project,
        "agent_name": budget.agent_name,
        "period": budget.period,
        "limit_usd": budget.limit_usd,
        "spent_usd": round(status.spent_usd, 6),
        "resets_at": status.resets_at.isoformat(),
        "type": "budget_exceeded",
    }
    await _drop_pending(budget.org_id, budget.id, db)  # from the previous period
    unsent = [(rule, AlertFiring(rule_id=rule.id, org_id=rule.org_id, state="pending", context=context))
              for rule in await _rules(budget.org_id, db) if _notifies(rule, budget.id)]
    db.add_all(firing for _, firing in unsent)
    return unsent


async def _record_close(org_id: str, budget_id: str, db: AsyncSession, any_tripped: bool) -> Unsent:
    from app.alerting.evaluator import _active_firings

    await _drop_pending(org_id, budget_id, db)  # never announced, so there is nothing to resolve
    unsent: Unsent = []
    for rule in await _rules(org_id, db):
        target = rule.config.get("budget_id")
        if target == budget_id or (target == "*" and not any_tripped):
            unsent += [(rule, firing) for firing in await _active_firings(rule.id, db)]
    for _, firing in unsent:
        firing.state = "resolving"
        firing.resolved_at = datetime.utcnow()
    return unsent


async def _drop_pending(org_id: str, budget_id: str, db: AsyncSession) -> None:
    # The lock waits for a retry in progress: a firing it just sent is no longer pending
    pending = await db.scalars(
        select(AlertFiring).where(AlertFiring.org_id == org_id, AlertFiring.state == "pending").with_for_update()
    )
    for firing in pending.all():
        if firing.context["budget_id"] == budget_id:
            await db.delete(firing)


async def _send_all(unsent: Unsent, db: AsyncSession) -> None:
    await db.flush()  # if recording fails, it fails here: nothing is sent and the whole transition is retried
    for rule, firing in unsent:
        await _send(rule, firing, db)


async def _send(rule: AlertRule, firing: AlertFiring, db: AsyncSession) -> None:
    """Send what the firing still owes. If this fails, nothing was sent and the firing stays unsent."""
    from app.alerting.dispatch import dispatch_alert
    from app.alerting.evaluator import _get_active_firing, rule_savepoint

    async with rule_savepoint(rule, db):
        if firing.state == "resolving":
            firing.state = "resolved"
        elif await _get_active_firing(rule.id, db) is None:
            firing.state = "firing"
        else:
            await db.delete(firing)  # another budget already set off this rule
            return
        await dispatch_alert(rule, firing, event=f"alert.{firing.state}", db=db)


def _notifies(rule: AlertRule, budget_id: str) -> bool:
    muted = rule.muted_until is not None and rule.muted_until > datetime.utcnow()
    return rule.enabled and not muted and rule.config.get("budget_id") in (budget_id, "*")


async def _rules(org_id: str, db: AsyncSession) -> list[AlertRule]:
    result = await db.execute(
        select(AlertRule).where(
            AlertRule.org_id == org_id,
            AlertRule.type == "budget_exceeded",
            AlertRule.enabled == True,  # noqa: E712
        )
    )
    return list(result.scalars().all())


async def evaluate_after_ingest(org_id: str, db: AsyncSession) -> None:
    """Called after an ingest commit. Never raises."""
    try:
        await evaluate_budgets(org_id, db)
        await db.commit()
    except Exception as exc:
        logger.warning("Budget evaluation after ingest failed for org %s: %s", org_id, exc)
        await db.rollback()
