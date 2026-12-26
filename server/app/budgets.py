"""
Fleet budgets: calendar-period spend ceilings for matching agents.

Spend = metric snapshots in the current UTC period + cost of unfinished runs active in it,
so a runaway run counts before it finishes and a silent one keeps counting: its money is
spent. A run that goes on after a reset counts there only with what it spent since.
evaluate_budgets() reconciles each budget's tripped state and fires / resolves
budget_exceeded alerts on transitions only.

A transition is committed for every rule before anything is sent. A firing that still owes its message
is "pending" (then "firing") or "resolving" (then "resolved"); the worker retries only those.

Locks are taken in one order, or two requests could block each other: budgets, rules (by id), firings.
None is held while a message is sent.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from app.models import ActiveRunCache, AgentMetricSnapshot, AlertFiring, AlertRule, Budget
from app.runs import active_since

logger = logging.getLogger("agentkit.cloud.budgets")

PERIODS = ("daily", "weekly", "monthly")
UNSENT = ("pending", "resolving")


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

    finished_cost = AgentMetricSnapshot.cost_usd + AgentMetricSnapshot.budget_shift_usd
    snapshots = select(func.coalesce(func.sum(finished_cost), 0.0)).where(
        AgentMetricSnapshot.org_id == budget.org_id,
        AgentMetricSnapshot.bucket >= start,
    )
    in_flight = select(func.coalesce(func.sum(ActiveRunCache.unbooked_cost_usd), 0.0)).where(
        ActiveRunCache.org_id == budget.org_id,
        active_since(start),
    )
    if budget.project != "*":
        snapshots = snapshots.where(AgentMetricSnapshot.project == budget.project)
        in_flight = in_flight.where(ActiveRunCache.project == budget.project)
    if budget.agent_name != "*":
        snapshots = snapshots.where(AgentMetricSnapshot.agent_name == budget.agent_name)
        in_flight = in_flight.where(ActiveRunCache.agent_name == budget.agent_name)

    # One statement sees one moment: between two, a run that finishes would be in neither sum.
    total = select(snapshots.scalar_subquery() + in_flight.scalar_subquery())
    spent = float((await db.execute(total)).scalar_one())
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
    """Compute live status for every budget in the org and reconcile trip state + alerts. Commits."""
    current = now or datetime.utcnow()
    # Claimed in this order: a request that claims two of them in another order would deadlock
    ordered = select(Budget).where(Budget.org_id == org_id).order_by(Budget.created_at, Budget.id)
    budgets = (await db.scalars(ordered)).all()
    statuses = [await budget_status(b, db, current) for b in budgets]

    claimed: list[BudgetStatus] = []
    for status in statuses:
        budget = status.budget
        stale_trip = budget.tripped_at is not None and budget.tripped_at < status.period_start
        if status.tripped and (budget.tripped_at is None or stale_trip):
            if await _claim(budget, current, db):
                claimed.append(status)
        elif not status.tripped and budget.tripped_at is not None:
            if await _claim(budget, None, db):
                claimed.append(status)

    unsent: list[AlertFiring] = []
    if claimed:
        rules = await _rules(org_id, db)
        for status in claimed:
            if status.tripped:
                unsent += await _record_trip(status, rules, db)
            else:
                unsent += await _record_close(org_id, status.budget.id, rules, db)
    await _commit_and_send(unsent, db)
    return statuses


async def _claim(budget: Budget, tripped_at: datetime | None, db: AsyncSession) -> bool:
    """Set tripped_at, unless another request changed it since this one read it: then that one alerts.

    Do not commit before the alerts are recorded: a failed evaluation must undo the claim too, or they are lost.
    On Postgres, a second request waits here until the first commits or rolls back.
    """
    claimed = await db.scalar(
        update(Budget)
        .where(Budget.id == budget.id, Budget.tripped_at.is_not_distinct_from(budget.tripped_at))
        .values(tripped_at=tripped_at)
        .returning(Budget.id)
        .execution_options(synchronize_session="fetch")  # updates only a budget that was really claimed
    )
    if claimed is None:  # report what the other request set; None if it deleted the budget
        stored = await db.scalar(select(Budget.tripped_at).where(Budget.id == budget.id))
        set_committed_value(budget, "tripped_at", stored)
    return claimed is not None


async def resolve_budget_alerts(org_id: str, budget_id: str, db: AsyncSession) -> None:
    """Resolve alerts for one budget; wildcard rules resolve only when no budget is tripped. Commits."""
    await _commit_and_send(await _record_close(org_id, budget_id, await _rules(org_id, db), db), db)


async def evaluate_all_budgets(db: AsyncSession, now: datetime | None = None) -> None:
    """Background worker entry point: every org with a budget."""
    org_ids = (await db.execute(select(Budget.org_id).distinct())).scalars().all()
    for org_id in org_ids:
        try:
            await evaluate_budgets(org_id, db, now)
        except Exception as exc:
            await db.rollback()  # only this org: the others are committed
            logger.warning("Budget evaluation failed for org %s: %s", org_id, exc)


async def retry_unsent_alerts(db: AsyncSession) -> None:
    """Background worker entry point: send the budget alerts that failed, oldest first."""
    unsent = select(AlertFiring.id).where(AlertFiring.state.in_(UNSENT)).order_by(AlertFiring.fired_at)
    for firing_id in (await db.scalars(unsent)).all():
        await _send(firing_id, db)


async def _record_trip(status: BudgetStatus, rules: list[AlertRule], db: AsyncSession) -> list[AlertFiring]:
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
    firings = [AlertFiring(rule_id=rule.id, org_id=rule.org_id, state="pending", context=context)
               for rule in rules if _notifies(rule, budget.id)]
    db.add_all(firings)
    return firings


async def _record_close(org_id: str, budget_id: str, rules: list[AlertRule], db: AsyncSession) -> list[AlertFiring]:
    from app.alerting.evaluator import _active_firings

    await _drop_pending(org_id, budget_id, db)  # never announced, so there is nothing to resolve
    # Read while the rules are locked: a budget that tripped meanwhile may count on the alert that is already open
    tripped = select(Budget.id).where(Budget.org_id == org_id, Budget.tripped_at.is_not(None))
    any_tripped = (await db.scalars(tripped.limit(1))).first() is not None
    firings: list[AlertFiring] = []
    for rule in rules:
        target = rule.config.get("budget_id")
        if target == budget_id or (target == "*" and not any_tripped):
            firings += await _active_firings(rule.id, db)
    for firing in firings:
        firing.state = "resolving"
        firing.resolved_at = datetime.utcnow()
    return firings


async def _drop_pending(org_id: str, budget_id: str, db: AsyncSession) -> None:
    # Locked: a firing that is being sent right now is no longer pending once the lock is free
    pending = await db.scalars(
        select(AlertFiring)
        .where(AlertFiring.org_id == org_id, AlertFiring.state == "pending")
        .order_by(AlertFiring.id)
        .with_for_update()
    )
    for firing in pending.all():
        if firing.context["budget_id"] == budget_id:
            await db.delete(firing)


async def _commit_and_send(firings: list[AlertFiring], db: AsyncSession) -> None:
    await db.commit()  # if this fails, nothing was sent and the whole transition can be repeated
    for firing_id in [f.id for f in firings]:
        await _send(firing_id, db)


async def _send(firing_id: str, db: AsyncSession) -> None:
    """
    Send what a firing still owes. If its rule fails, nothing was sent and the firing stays unsent.
    The new state is committed first: a crash right after it can lose the message, but never repeats it.
    """
    from app.alerting.dispatch import Message, commit_and_send, prepare
    from app.alerting.evaluator import _get_active_firing, rule_savepoint

    # Locked and read again: another process may have sent it or closed the budget.
    # The rule too: of two budgets that set it off at once, the second must see the first one's firing.
    row = (await db.execute(
        select(AlertRule, AlertFiring)
        .join(AlertFiring, AlertFiring.rule_id == AlertRule.id)
        .where(AlertFiring.id == firing_id, AlertFiring.state.in_(UNSENT))
        .with_for_update(of=[AlertRule, AlertFiring], key_share=True)
        .execution_options(populate_existing=True)
    )).one_or_none()
    if row is None:
        await db.commit()  # the rule may be locked all the same
        return
    rule, firing = row
    messages: list[Message] = []
    async with rule_savepoint(rule, db):
        if firing.state == "resolving":
            firing.state = "resolved"
            messages = await prepare(rule, firing, "alert.resolved", db) if rule.enabled else []
        elif not _notifies(rule, firing.context["budget_id"]) or await _get_active_firing(rule.id, db):
            await db.delete(firing)  # muted or changed since, or another budget already set off this rule
        elif not await _owes_resolved(rule.id, db):  # else it waits: the older message goes first
            firing.state = "firing"
            messages = await prepare(rule, firing, "alert.firing", db)
    await commit_and_send(messages, db)


async def _owes_resolved(rule_id: str, db: AsyncSession) -> bool:
    resolving = select(AlertFiring.id).where(AlertFiring.rule_id == rule_id, AlertFiring.state == "resolving")
    return (await db.scalars(resolving.limit(1))).first() is not None


def _notifies(rule: AlertRule, budget_id: str) -> bool:
    muted = rule.muted_until is not None and rule.muted_until > datetime.utcnow()
    return rule.enabled and not muted and rule.config.get("budget_id") in (budget_id, "*")


async def _rules(org_id: str, db: AsyncSession) -> list[AlertRule]:
    """
    The org's budget rules, locked until the next commit. Disabled ones too: their open alert must close with
    its budget, or it blocks the first alert after the rule is enabled again. _notifies keeps them out of a trip.
    """
    result = await db.execute(
        select(AlertRule)
        .where(AlertRule.org_id == org_id, AlertRule.type == "budget_exceeded")
        .order_by(AlertRule.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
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
