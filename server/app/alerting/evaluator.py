"""Alert rule evaluator — condition checks and firing lifecycle management."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.alerting.dispatch import Message, commit_and_send, notify, prepare
from app.models import AgentMetricSnapshot, AlertFiring, AlertRule, Budget

logger = logging.getLogger("agentkit.cloud.alerts")

# Mirrors agent_kit.types.SEVERITY_ORDER (the server does not import the SDK)
SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}

# Their condition is checked every cycle, so an acknowledged alert stays active until it clears.
# The other types fire once per event or budget trip: a new one must alert even after an ack.
POLLED_TYPES = ("cost_anomaly", "error_rate")

# While their rule is muted or disabled, _notify holds their messages back until that is over.
HELD_TYPES = (*POLLED_TYPES, "circuit_breaker_open")

# What tells one circuit breaker from another. A rule keeps one alert per breaker; the alert's context names it.
BREAKER_KEYS = ("agent_name", "project", "resource")

# An alert that was held back and is still wanted: an acknowledged one no longer is.
HELD_ALERT = (AlertFiring.state == "firing", AlertFiring.held_event == "alert.firing")


# ---------------------------------------------------------------------------
# Background worker entry point
# ---------------------------------------------------------------------------


async def evaluate_all_rules(db: AsyncSession) -> None:
    """
    Check every polled rule (cost_anomaly, error_rate), and send what a mute held back. Commits per rule.
    Called by the background worker every 60 seconds.
    A muted rule is checked and recorded too; _notify holds its messages back.
    """
    rule_ids = await db.scalars(
        select(AlertRule.id).where(AlertRule.enabled == True, AlertRule.type.in_(HELD_TYPES))  # noqa: E712
    )
    for rule_id in rule_ids.all():
        # First, so it does not follow the rule's next alert; and apart, so a failure there does not repeat it
        await _with_locked_rule(rule_id, _held_resolved, db)
        await _with_locked_rule(rule_id, _check_condition, db)

    held_alerts = await db.execute(
        select(AlertFiring.rule_id, AlertFiring.id)
        .join(AlertRule, AlertRule.id == AlertFiring.rule_id)
        .where(AlertRule.type == "circuit_breaker_open", AlertRule.enabled == True, *HELD_ALERT)  # noqa: E712
        .order_by(AlertFiring.fired_at)
    )
    for rule_id, firing_id in held_alerts.all():
        # One by one: each is read again just before its send, and its breaker may have closed by then
        await _with_locked_rule(rule_id, partial(_held_alert, firing_id), db)


async def _with_locked_rule(
    rule_id: str, step: Callable[[AlertRule, AsyncSession], Awaitable[list[Message]]], db: AsyncSession
) -> None:
    """
    Run the step on the rule as it is now, not as it was when the cycle began, and send its messages.
    Until the commit, update_rule waits, so the step cannot open an alert for a config that is already replaced.
    """
    try:
        rule = await db.scalar(
            select(AlertRule)
            .where(AlertRule.id == rule_id, AlertRule.enabled == True)  # noqa: E712
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        messages = await step(rule, db) if rule else []
        await commit_and_send(messages, db)
        for message in messages:
            if message.event == "alert.firing":
                await commit_and_send(await _alert_sent(message, db), db)
    except Exception as exc:
        await db.rollback()  # only this step: the others are committed
        logger.warning("Rule %s evaluation failed: %s", rule_id, exc)


async def _alert_sent(alert: Message, db: AsyncSession) -> list[Message]:
    """
    Record that the worker's alert is out. If it was resolved during the send, the "resolved" message was left
    to us: sent earlier, it could arrive before the alert and leave an incident open.
    """
    firing = await db.scalar(
        select(AlertFiring)
        .where(AlertFiring.id == alert.payload["alert_id"])
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if firing is None:  # deleted with its rule
        return []
    firing.held_event = None
    if firing.state != "resolved":
        return []
    return [replace(alert, event="alert.resolved", payload={**alert.payload, "event": "alert.resolved"})]


async def _check_condition(rule: AlertRule, db: AsyncSession) -> list[Message]:
    if rule.type == "cost_anomaly":
        return await _eval_cost_anomaly(rule, db)
    if rule.type == "error_rate":
        return await _eval_error_rate(rule, db)
    return []  # circuit_breaker_open is event-driven; _held_alert sends what a mute held back


@asynccontextmanager
async def rule_savepoint(rule: AlertRule, db: AsyncSession) -> AsyncIterator[None]:
    """Log a rule's failure and undo only that rule: the alerts other rules sent stay recorded."""
    try:
        async with db.begin_nested():
            yield
    except Exception as exc:
        logger.warning("Rule %s evaluation failed: %s", rule.id, exc)


# ---------------------------------------------------------------------------
# Event-driven triggers (called from ingest handlers)
# ---------------------------------------------------------------------------


async def fire_circuit_breaker_open(
    org_id: str,
    agent_name: str,
    project: str,
    resource: str,
    failure_count: int,
    occurred_at: datetime,
    db: AsyncSession,
) -> None:
    """Trigger circuit_breaker_open alert when CB transitions to open."""
    rules = await _matching_cb_rules(org_id, agent_name, project, resource, db)
    breaker = {"agent_name": agent_name, "project": project, "resource": resource}
    for rule in rules:
        if not rule.enabled:
            await _reopen(rule, breaker, db)
            continue
        # The mute may have ended since the worker's last check
        await notify(await _held_resolved(rule, db), db)
        ctx = {**breaker, "failure_count": failure_count, "occurred_at": occurred_at.isoformat()}
        await notify(await _create_firing(rule, ctx, db), db)


async def resolve_circuit_breaker(
    org_id: str,
    agent_name: str,
    project: str,
    resource: str,
    db: AsyncSession,
) -> None:
    """Resolve this breaker's circuit_breaker_open alerts when it transitions to closed."""
    rules = await _matching_cb_rules(org_id, agent_name, project, resource, db)
    breaker = {"agent_name": agent_name, "project": project, "resource": resource}
    for rule in rules:
        await notify(await resolve_active_firings(rule, db, breaker), db)


async def fire_audit_integrity_failure(
    org_id: str,
    agent_name: str,
    project: str,
    run_id: str,
    db: AsyncSession,
) -> None:
    """Trigger audit_integrity_failure alert when chain verification fails."""
    now = datetime.utcnow()
    result = await db.execute(
        select(AlertRule).where(
            AlertRule.org_id == org_id,
            AlertRule.type == "audit_integrity_failure",
            AlertRule.enabled == True,  # noqa: E712
        )
    )
    rules = list(result.scalars().all())
    for rule in rules:
        if rule.muted_until and rule.muted_until > now:
            continue
        cfg = rule.config
        if not _matches_wildcard(cfg.get("agent_name", "*"), agent_name):
            continue
        if not _matches_wildcard(cfg.get("project", "*"), project):
            continue
        ctx = {"run_id": run_id, "agent_name": agent_name, "project": project}
        await notify(await _create_firing(rule, ctx, db), db)


async def fire_tool_output_flagged(
    org_id: str,
    agent_name: str,
    project: str,
    run_id: str,
    payload: dict,
    db: AsyncSession,
) -> None:
    """Trigger tool_output_flagged alerts when a scanner flags tool output at or above a rule's min_severity."""
    level = SEVERITY_ORDER.get(str(payload.get("max_severity", "")))
    if level is None:
        return
    now = datetime.utcnow()
    result = await db.execute(
        select(AlertRule).where(
            AlertRule.org_id == org_id,
            AlertRule.type == "tool_output_flagged",
            AlertRule.enabled == True,  # noqa: E712
        )
    )
    findings = [f for f in payload.get("findings") or [] if isinstance(f, dict)]
    for rule in result.scalars().all():
        if rule.muted_until and rule.muted_until > now:
            continue
        cfg = rule.config
        if not _matches_wildcard(cfg.get("agent_name", "*"), agent_name):
            continue
        if not _matches_wildcard(cfg.get("project", "*"), project):
            continue
        if level < SEVERITY_ORDER.get(cfg.get("min_severity", "high"), SEVERITY_ORDER["high"]):
            continue
        ctx = {
            "run_id": run_id,
            "agent_name": agent_name,
            "project": project,
            "tool_name": payload.get("tool_name", ""),
            "action": payload.get("action", ""),
            "max_severity": payload.get("max_severity"),
            "rules": sorted({str(f["rule"]) for f in findings if f.get("rule")}),
            "indicators": sorted({str(f["indicator"]) for f in findings if f.get("indicator")}),
        }
        await notify(await _create_firing(rule, ctx, db), db)


# ---------------------------------------------------------------------------
# Polled evaluators
# ---------------------------------------------------------------------------


async def _eval_cost_anomaly(rule: AlertRule, db: AsyncSession) -> list[Message]:
    cfg = rule.config
    agent = cfg.get("agent_name", "*")
    window = int(cfg.get("window_minutes", 60))
    mode = cfg.get("mode", "absolute")

    since = datetime.utcnow() - timedelta(minutes=window)
    q = select(AgentMetricSnapshot).where(
        AgentMetricSnapshot.org_id == rule.org_id,
        AgentMetricSnapshot.bucket >= since,
    )
    if agent != "*":
        q = q.where(AgentMetricSnapshot.agent_name == agent)

    result = await db.execute(q)
    snaps = list(result.scalars().all())
    cost = sum(s.cost_usd for s in snaps)

    condition_met = False
    context: dict = {}

    if mode == "absolute":
        threshold = float(cfg.get("threshold_usd", 0))
        condition_met = cost > threshold
        context = {
            "cost_usd_in_window": round(cost, 6),
            "threshold_usd": threshold,
            "window_minutes": window,
            "agent_name": agent,
        }
    # relative mode (baseline comparison) deferred to a later iteration

    return await _update_firing_state(rule, condition_met, context, db)


async def _eval_error_rate(rule: AlertRule, db: AsyncSession) -> list[Message]:
    cfg = rule.config
    agent = cfg.get("agent_name", "*")
    window = int(cfg.get("window_minutes", 15))
    threshold_pct = float(cfg.get("threshold_pct", 10.0))
    min_runs = int(cfg.get("min_runs", 5))

    since = datetime.utcnow() - timedelta(minutes=window)
    q = select(AgentMetricSnapshot).where(
        AgentMetricSnapshot.org_id == rule.org_id,
        AgentMetricSnapshot.bucket >= since,
    )
    if agent != "*":
        q = q.where(AgentMetricSnapshot.agent_name == agent)

    result = await db.execute(q)
    snaps = list(result.scalars().all())
    total = sum(s.runs_total for s in snaps)
    errors = sum(s.runs_error for s in snaps)

    if total < min_runs:
        condition_met = False
    else:
        error_pct = errors / total * 100
        condition_met = error_pct > threshold_pct

    context = {
        "total_runs": total,
        "error_runs": errors,
        "error_rate_pct": round(errors / total * 100, 2) if total > 0 else 0.0,
        "threshold_pct": threshold_pct,
        "window_minutes": window,
        "agent_name": agent,
    }
    return await _update_firing_state(rule, condition_met, context, db)


# ---------------------------------------------------------------------------
# Firing lifecycle helpers
# They record a change and return its messages. The caller sends them, if it can after its commit.
# ---------------------------------------------------------------------------


async def _update_firing_state(
    rule: AlertRule, condition_met: bool, context: dict, db: AsyncSession
) -> list[Message]:
    existing = await _get_unresolved_firing(rule, db)
    if condition_met and existing is None:
        return await _create_firing(rule, context, db)
    if condition_met and existing.held_event and existing.state == "firing":  # an acked one needs no alert
        existing.context = context  # the numbers of now, not of when the problem began
        return await _notify(rule, existing, existing.held_event, db)
    if not condition_met and existing is not None:
        return await _resolve_firing(rule, existing, db)
    return []


async def _notify(rule: AlertRule, firing: AlertFiring, event: str, db: AsyncSession) -> list[Message]:
    """The event's message. While a rule of HELD_TYPES is muted or disabled, hold it for the first check after that."""
    if event == "alert.resolved" and firing.held_event == "alert.firing":
        firing.held_event = None  # nobody was told about the alert, or _alert_sent sends this after it
        return []
    muted = rule.muted_until and rule.muted_until > datetime.utcnow()
    if rule.type in HELD_TYPES and (muted or not rule.enabled):
        firing.held_event = event
        return []
    # The worker's alert stays held until _alert_sent: if the worker stops during the send, the next check repeats it
    by_worker = rule.type in POLLED_TYPES or firing.held_event == "alert.firing"
    messages = await prepare(rule, firing, event, db)
    firing.held_event = event if messages and event == "alert.firing" and by_worker else None
    return messages


async def _held_resolved(rule: AlertRule, db: AsyncSession) -> list[Message]:
    result = await db.execute(
        select(AlertFiring).where(
            AlertFiring.rule_id == rule.id,
            AlertFiring.state == "resolved",
            AlertFiring.held_event.is_not(None),
        )
        .with_for_update(key_share=True, skip_locked=True)  # locked: ingest is sending it right now
        .execution_options(populate_existing=True)  # clearing a stale held_event would save nothing, and send it again
    )
    return [m for firing in result.scalars().all() for m in await _notify(rule, firing, "alert.resolved", db)]


async def _held_alert(firing_id: str, rule: AlertRule, db: AsyncSession) -> list[Message]:
    """A breaker's alert that a mute held back, if the breaker is still open and nobody acknowledged it."""
    firing = await db.scalar(
        select(AlertFiring).where(AlertFiring.id == firing_id, *HELD_ALERT).execution_options(populate_existing=True)
    )
    return await _notify(rule, firing, "alert.firing", db) if firing else []


async def _reopen(rule: AlertRule, breaker: dict, db: AsyncSession) -> None:
    """
    A disabled rule records no new alert. But if this breaker's alert closed while the rule was disabled, and nobody
    was told yet, it is open again: "resolved" would be wrong once the rule is enabled.
    """
    if await _active_firings(rule.id, db, breaker, acked=True):
        return
    firing = await db.scalar(
        select(AlertFiring)
        .where(AlertFiring.rule_id == rule.id, AlertFiring.state == "resolved",
               AlertFiring.held_event == "alert.resolved", *_of_breaker(breaker))
        .order_by(AlertFiring.fired_at.desc())
        .limit(1)
        .with_for_update(key_share=True, skip_locked=True)  # locked: "resolved" is being sent right now
        .execution_options(populate_existing=True)
    )
    if firing is not None:
        firing.state = "acked" if firing.acked_at else "firing"  # still acknowledged: it must not block a new alert
        firing.resolved_at = firing.held_event = None


async def _create_firing(rule: AlertRule, context: dict, db: AsyncSession) -> list[Message]:
    """Create a new AlertFiring if none already active (deduplication); for a breaker, none of that breaker."""
    existing = await _get_unresolved_firing(rule, db, context if rule.type == "circuit_breaker_open" else None)
    if existing is not None:
        return []  # deduplicated

    firing = AlertFiring(
        rule_id=rule.id,
        org_id=rule.org_id,
        state="firing",
        fired_at=datetime.utcnow(),
        context=context,
    )
    db.add(firing)
    await db.flush()  # the message needs its ID
    return await _notify(rule, firing, "alert.firing", db)


async def _resolve_firing(rule: AlertRule, firing: AlertFiring, db: AsyncSession) -> list[Message]:
    """
    Mark a firing as resolved; a muted or disabled rule of HELD_TYPES sends the message later.
    audit_integrity_failure and tool_output_flagged never auto-resolve.
    """
    if rule.type in ("audit_integrity_failure", "tool_output_flagged"):
        return []

    firing.state = "resolved"
    firing.resolved_at = datetime.utcnow()
    return await _notify(rule, firing, "alert.resolved", db)


async def _get_unresolved_firing(
    rule: AlertRule, db: AsyncSession, breaker: dict | None = None
) -> AlertFiring | None:
    """The firing that stops a new one. For polled rules, an acknowledged firing counts too."""
    if rule.type not in POLLED_TYPES:
        return await _get_active_firing(rule.id, db, breaker)
    # Only the newest: before acks counted here, each ack left an older row that never got a resolved_at
    result = await db.execute(
        select(AlertFiring)
        .where(AlertFiring.rule_id == rule.id)
        .order_by(AlertFiring.fired_at.desc())
        .limit(1)
    )
    newest = result.scalar_one_or_none()
    return newest if newest is not None and newest.resolved_at is None else None


async def resolve_active_firings(rule: AlertRule, db: AsyncSession, breaker: dict | None = None) -> list[Message]:
    """
    Resolve every open alert of a circuit breaker rule, or only those of the breaker. One left behind would suppress
    the next alert or, if it is acknowledged, leave its PagerDuty incident open.
    """
    # Ingest keeps a firing locked while it sends that it is resolved. Leave it to ingest: waiting would hold up
    # a PATCH behind a slow webhook, and then send the same message again.
    # The worker locks a held alert too, but only for a moment, to record that it is out. Try again then: a close that
    # is skipped never comes back. No plain wait for the lock: two requests could deadlock.
    for _ in range(20):
        held = {firing.id for firing in await _active_firings(rule.id, db, breaker, acked=True) if firing.held_event}
        firings = await _active_firings(rule.id, db, breaker, acked=True, unless_locked=True)
        if held <= {firing.id for firing in firings}:
            break
        await asyncio.sleep(0.05)
    return [m for firing in firings for m in await _resolve_firing(rule, firing, db)]


async def resolve_for_new_config(rule: AlertRule, config: dict, db: AsyncSession) -> list[Message]:
    """Resolve what is open for the rule's old config. Call it before the rule changes, with the rule locked."""
    if rule.type == "circuit_breaker_open":
        return await resolve_active_firings(rule, db)  # the old breaker's close may no longer match the rule
    if rule.type == "budget_exceeded":
        return await _resolve_replaced_budgets(rule, config.get("budget_id"), db)
    if rule.type in POLLED_TYPES:
        firing = await _get_unresolved_firing(rule, db)
        if firing is not None:
            return await _resolve_firing(rule, firing, db)
    return []


async def _resolve_replaced_budgets(rule: AlertRule, target: str | None, db: AsyncSession) -> list[Message]:
    """
    Resolve the alerts that the new target does not cover. One for a covered budget that is still over its limit
    stays open: it is true, and the rule would not alert again before that budget's next trip.
    """
    tripped = await db.scalars(select(Budget.id).where(Budget.org_id == rule.org_id, Budget.tripped_at.is_not(None)))
    covered = {budget_id for budget_id in tripped if target in (budget_id, "*")}
    messages: list[Message] = []
    # Locked firings too: a budget's is locked only while its count is saved, never during a send
    for firing in await _active_firings(rule.id, db):
        if firing.context.get("budget_id") not in covered:
            messages += await _resolve_firing(rule, firing, db)
    return messages if rule.enabled else []  # a disabled budget rule sends nothing


def _of_breaker(breaker: dict) -> list:
    return [AlertFiring.context[key].as_string() == breaker[key] for key in BREAKER_KEYS]


async def _active_firings(
    rule_id: str, db: AsyncSession, breaker: dict | None = None, acked: bool = False, unless_locked: bool = False
) -> list[AlertFiring]:
    """
    Newest first; with a breaker, only its own; with acked, also those that are acknowledged but not resolved.
    Two requests that fire a rule at the same moment can leave several.
    """
    query = (
        select(AlertFiring)
        .where(AlertFiring.rule_id == rule_id, AlertFiring.state.in_(("firing", "acked") if acked else ("firing",)))
        .order_by(AlertFiring.fired_at.desc())
        .execution_options(populate_existing=True)  # the worker may have sent it since this session read it
    )
    if acked:
        query = query.where(AlertFiring.resolved_at.is_(None))
    if breaker is not None:
        # In the query, not afterwards: locking another breaker's firing would make that breaker's close skip it
        query = query.where(*_of_breaker(breaker))
    if unless_locked:
        query = query.with_for_update(key_share=True, skip_locked=True)
    result = await db.execute(query)
    return list(result.scalars().all())


async def _get_active_firing(rule_id: str, db: AsyncSession, breaker: dict | None = None) -> AlertFiring | None:
    """The newest active firing."""
    return next(iter(await _active_firings(rule_id, db, breaker)), None)


async def _matching_cb_rules(
    org_id: str,
    agent_name: str,
    project: str,
    resource: str,
    db: AsyncSession,
) -> list[AlertRule]:
    """Muted and disabled rules too: no later event would close their alerts. _notify holds the messages back."""
    result = await db.execute(
        select(AlertRule).where(AlertRule.org_id == org_id, AlertRule.type == "circuit_breaker_open")
    )
    rules = list(result.scalars().all())
    matched = []
    for rule in rules:
        cfg = rule.config
        if not _matches_wildcard(cfg.get("agent_name", "*"), agent_name):
            continue
        if cfg.get("project") and not _matches_wildcard(cfg["project"], project):
            continue
        if cfg.get("resource") and not _matches_wildcard(cfg["resource"], resource):
            continue
        matched.append(rule)
    return matched


def _matches_wildcard(pattern: str, value: str) -> bool:
    return pattern == "*" or pattern == value
