"""Alert rule evaluator — condition checks and firing lifecycle management."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentMetricSnapshot, AlertFiring, AlertRule

logger = logging.getLogger("agentkit.cloud.alerts")

# Mirrors agent_kit.types.SEVERITY_ORDER (the server does not import the SDK)
SEVERITY_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}

# Their condition is checked every cycle, so an acknowledged alert stays active until it clears.
# The other types fire once per event or budget trip: a new one must alert even after an ack.
POLLED_TYPES = ("cost_anomaly", "error_rate")

# While their rule is muted, _notify holds their messages back until after the mute.
HELD_TYPES = (*POLLED_TYPES, "circuit_breaker_open")


# ---------------------------------------------------------------------------
# Background worker entry point
# ---------------------------------------------------------------------------


async def evaluate_all_rules(db: AsyncSession) -> None:
    """
    Evaluate all polled alert rules (cost_anomaly, error_rate).
    Called by the background worker every 60 seconds.
    circuit_breaker_open and audit_integrity_failure are event-driven.
    A muted rule is checked and recorded too; _notify holds its messages back.
    """
    result = await db.execute(
        select(AlertRule).where(AlertRule.enabled == True)  # noqa: E712
    )
    rules = list(result.scalars().all())

    for rule in rules:
        # First, so it does not follow the rule's next alert; and apart, so a failure there does not repeat it
        async with rule_savepoint(rule, db):
            await _send_held_resolved(rule, db)
        async with rule_savepoint(rule, db):
            if rule.type == "cost_anomaly":
                await _eval_cost_anomaly(rule, db)
            elif rule.type == "error_rate":
                await _eval_error_rate(rule, db)
            # circuit_breaker_open + audit_integrity_failure are event-driven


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
    for rule in rules:
        await _send_held_resolved(rule, db)  # the mute may have ended since the worker's last check
        ctx = {
            "agent_name": agent_name,
            "project": project,
            "resource": resource,
            "failure_count": failure_count,
            "occurred_at": occurred_at.isoformat(),
        }
        await _create_firing(rule, ctx, db)


async def resolve_circuit_breaker(
    org_id: str,
    agent_name: str,
    project: str,
    resource: str,
    db: AsyncSession,
) -> None:
    """Resolve circuit_breaker_open alerts when CB transitions to closed."""
    rules = await _matching_cb_rules(org_id, agent_name, project, resource, db)
    for rule in rules:
        await resolve_active_firings(rule, db)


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
        await _create_firing(rule, ctx, db)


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
        await _create_firing(rule, ctx, db)


# ---------------------------------------------------------------------------
# Polled evaluators
# ---------------------------------------------------------------------------


async def _eval_cost_anomaly(rule: AlertRule, db: AsyncSession) -> None:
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

    await _update_firing_state(rule, condition_met, context, db)


async def _eval_error_rate(rule: AlertRule, db: AsyncSession) -> None:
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
    await _update_firing_state(rule, condition_met, context, db)


# ---------------------------------------------------------------------------
# Firing lifecycle helpers
# ---------------------------------------------------------------------------


async def _update_firing_state(
    rule: AlertRule, condition_met: bool, context: dict, db: AsyncSession
) -> None:
    existing = await _get_unresolved_firing(rule, db)
    if condition_met and existing is None:
        await _create_firing(rule, context, db)
    elif condition_met and existing.held_event and existing.state == "firing":  # an acked one needs no alert
        existing.context = context  # the numbers of now, not of when the problem began
        await _notify(rule, existing, existing.held_event, db)
    elif not condition_met and existing is not None:
        await _resolve_firing(rule, existing, db)


async def _notify(rule: AlertRule, firing: AlertFiring, event: str, db: AsyncSession) -> None:
    """Send the event. While a rule of HELD_TYPES is muted, hold it: the first check after the mute sends it."""
    from app.alerting.dispatch import dispatch_alert

    if event == "alert.resolved" and firing.held_event == "alert.firing":
        firing.held_event = None  # nobody was told about the alert
    elif rule.type in HELD_TYPES and rule.muted_until and rule.muted_until > datetime.utcnow():
        firing.held_event = event
    else:
        firing.held_event = None
        await dispatch_alert(rule, firing, event=event, db=db)


async def _send_held_resolved(rule: AlertRule, db: AsyncSession) -> None:
    result = await db.execute(
        select(AlertFiring).where(
            AlertFiring.rule_id == rule.id,
            AlertFiring.state == "resolved",
            AlertFiring.held_event.is_not(None),
        )
    )
    for firing in result.scalars().all():
        await _notify(rule, firing, "alert.resolved", db)


async def _create_firing(
    rule: AlertRule, context: dict, db: AsyncSession
) -> AlertFiring | None:
    """Create a new AlertFiring if none already active (deduplication)."""
    existing = await _get_unresolved_firing(rule, db)
    if existing is not None:
        return None  # deduplicated

    firing = AlertFiring(
        rule_id=rule.id,
        org_id=rule.org_id,
        state="firing",
        fired_at=datetime.utcnow(),
        context=context,
    )
    db.add(firing)
    await db.flush()  # assign ID before dispatch
    await _notify(rule, firing, "alert.firing", db)
    return firing


async def _resolve_firing(
    rule: AlertRule, firing: AlertFiring, db: AsyncSession
) -> None:
    """
    Mark a firing as resolved; a muted rule of HELD_TYPES sends the message after the mute.
    audit_integrity_failure and tool_output_flagged never auto-resolve.
    """
    if rule.type in ("audit_integrity_failure", "tool_output_flagged"):
        return

    firing.state = "resolved"
    firing.resolved_at = datetime.utcnow()
    await _notify(rule, firing, "alert.resolved", db)


async def _get_unresolved_firing(rule: AlertRule, db: AsyncSession) -> AlertFiring | None:
    """The firing that stops a new one. For polled rules, an acknowledged firing counts too."""
    if rule.type not in POLLED_TYPES:
        return await _get_active_firing(rule.id, db)
    # Only the newest: before acks counted here, each ack left an older row that never got a resolved_at
    result = await db.execute(
        select(AlertFiring)
        .where(AlertFiring.rule_id == rule.id)
        .order_by(AlertFiring.fired_at.desc())
        .limit(1)
    )
    newest = result.scalar_one_or_none()
    return newest if newest is not None and newest.resolved_at is None else None


async def resolve_active_firings(rule: AlertRule, db: AsyncSession) -> None:
    """Resolve every active firing: one left behind would suppress the rule's next alert."""
    for firing in await _active_firings(rule.id, db):
        await _resolve_firing(rule, firing, db)


async def resolve_for_new_config(rule: AlertRule, db: AsyncSession) -> None:
    """Resolve what is open for the rule's old config. Call it before the rule changes."""
    if rule.type == "circuit_breaker_open":
        await resolve_active_firings(rule, db)  # the old breaker's close may no longer match the rule
    elif rule.type in POLLED_TYPES:
        firing = await _get_unresolved_firing(rule, db)
        if firing is not None:
            await _resolve_firing(rule, firing, db)


async def _active_firings(rule_id: str, db: AsyncSession) -> list[AlertFiring]:
    """Newest first. Two requests that fire a rule at the same moment can leave several."""
    result = await db.execute(
        select(AlertFiring)
        .where(AlertFiring.rule_id == rule_id, AlertFiring.state == "firing")
        .order_by(AlertFiring.fired_at.desc())
    )
    return list(result.scalars().all())


async def _get_active_firing(rule_id: str, db: AsyncSession) -> AlertFiring | None:
    """The newest active firing."""
    return next(iter(await _active_firings(rule_id, db)), None)


async def _matching_cb_rules(
    org_id: str,
    agent_name: str,
    project: str,
    resource: str,
    db: AsyncSession,
) -> list[AlertRule]:
    now = datetime.utcnow()
    result = await db.execute(
        select(AlertRule).where(
            AlertRule.org_id == org_id,
            AlertRule.type == "circuit_breaker_open",
            AlertRule.enabled == True,  # noqa: E712
        )
    )
    rules = list(result.scalars().all())
    matched = []
    for rule in rules:
        if rule.muted_until and rule.muted_until > now:
            continue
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
