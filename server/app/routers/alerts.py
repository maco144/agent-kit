"""GET|POST|PATCH|DELETE /v1/alerts/* — rule and channel management, firing history."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.alerting.dispatch import commit_and_send
from app.alerting.evaluator import resolve_for_new_config
from app.auth import get_current_org
from app.database import get_db
from app.models import AlertChannel, AlertFiring, AlertRule, Organization
from app.schemas import (
    AckFiringRequest,
    AlertChannelSchema,
    AlertFiringSchema,
    AlertRuleSchema,
    CreateChannelRequest,
    CreateChannelResponse,
    CreateRuleRequest,
    UpdateRuleRequest,
)
from app.timestamps import naive_utc

router = APIRouter(prefix="/v1/alerts", tags=["alerts"])

_VALID_CHANNEL_TYPES = {"email", "slack", "pagerduty", "webhook"}
_VALID_RULE_TYPES = {
    "circuit_breaker_open", "cost_anomaly", "error_rate", "audit_integrity_failure", "budget_exceeded",
    "tool_output_flagged",
}
_VALID_SEVERITIES = ("low", "medium", "high", "critical")


def _validate_rule_config(rule_type: str, config: dict) -> None:
    if rule_type == "tool_output_flagged" and config.get("min_severity", "high") not in _VALID_SEVERITIES:
        raise HTTPException(
            status_code=400,
            detail=f"min_severity must be one of: {list(_VALID_SEVERITIES)}",
        )


# ---------------------------------------------------------------------------
# Channels
# ---------------------------------------------------------------------------


@router.get("/channels")
async def list_channels(
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> dict:
    result = await db.execute(
        select(AlertChannel)
        .where(AlertChannel.org_id == org.id)
        .order_by(AlertChannel.created_at)
    )
    rows = list(result.scalars().all())
    return {"channels": [AlertChannelSchema.model_validate(r) for r in rows]}


@router.post("/channels", status_code=status.HTTP_201_CREATED)
async def create_channel(
    body: CreateChannelRequest,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> CreateChannelResponse:
    if body.type not in _VALID_CHANNEL_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid channel type. Must be one of: {sorted(_VALID_CHANNEL_TYPES)}",
        )

    channel = AlertChannel(
        org_id=org.id,
        name=body.name,
        type=body.type,
        config=body.config,
    )
    db.add(channel)
    await db.commit()
    await db.refresh(channel)

    # Attempt test notification
    test_sent = False
    try:
        from app.alerting.dispatch import send_test_notification
        await send_test_notification(channel)
        test_sent = True
    except Exception as exc:
        import logging
        logging.getLogger("agentkit.cloud.alerts").warning(
            "Test notification failed for channel %s: %s", channel.id, exc
        )

    return CreateChannelResponse(
        channel=AlertChannelSchema.model_validate(channel),
        test_sent=test_sent,
    )


@router.post("/channels/{channel_id}/test", status_code=status.HTTP_200_OK)
async def test_channel(
    channel_id: str,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> dict:
    channel = await _get_channel_or_404(channel_id, org.id, db)
    try:
        from app.alerting.dispatch import send_test_notification
        await send_test_notification(channel)
        return {"sent": True}
    except Exception as exc:
        return {"sent": False, "error": str(exc)}


@router.delete("/channels/{channel_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_channel(
    channel_id: str,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> None:
    channel = await _get_channel_or_404(channel_id, org.id, db)
    await db.delete(channel)
    await db.commit()


# ---------------------------------------------------------------------------
# Rules
# ---------------------------------------------------------------------------


@router.get("/rules")
async def list_rules(
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> dict:
    result = await db.execute(
        select(AlertRule)
        .where(AlertRule.org_id == org.id)
        .order_by(AlertRule.created_at)
    )
    rows = list(result.scalars().all())
    return {"rules": [AlertRuleSchema.model_validate(r) for r in rows]}


@router.post("/rules", status_code=status.HTTP_201_CREATED)
async def create_rule(
    body: CreateRuleRequest,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> AlertRuleSchema:
    if body.type not in _VALID_RULE_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid rule type. Must be one of: {sorted(_VALID_RULE_TYPES)}",
        )
    _validate_rule_config(body.type, body.config)

    # Verify referenced channels exist
    for ch_id in body.channel_ids:
        ch = await _get_channel_or_404(ch_id, org.id, db)
        _ = ch  # validate exists

    rule = AlertRule(
        org_id=org.id,
        name=body.name,
        type=body.type,
        config=body.config,
        enabled=body.enabled,
        channel_ids=body.channel_ids,
    )
    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return AlertRuleSchema.model_validate(rule)


@router.get("/rules/{rule_id}")
async def get_rule(
    rule_id: str,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> AlertRuleSchema:
    rule = await _get_rule_or_404(rule_id, org.id, db)
    return AlertRuleSchema.model_validate(rule)


@router.patch("/rules/{rule_id}")
async def update_rule(
    rule_id: str,
    body: UpdateRuleRequest,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> AlertRuleSchema:
    # Locked: the worker may be checking the old config right now, and must not open an alert for it afterwards
    rule = await _get_rule_or_404(rule_id, org.id, db, lock=True)

    if body.config is not None:
        _validate_rule_config(rule.type, body.config)
    for ch_id in body.channel_ids or []:
        await _get_channel_or_404(ch_id, org.id, db)

    # First, so a request that also changes the config sends nothing during its own mute (budget rules still do)
    if body.muted_until is not None:
        rule.muted_until = naive_utc(body.muted_until)
    # Enabling comes before the message below, disabling after it: held back, it would go to the new channels
    if body.enabled:
        rule.enabled = True

    # An alert for the old config would block the first one for the new config.
    # Resolve it before changing the rule: the message names the old agent and goes to the old channels.
    messages = []
    if body.config is not None and body.config != rule.config:
        messages = await resolve_for_new_config(rule, body.config, db)

    if body.name is not None:
        rule.name = body.name
    if body.config is not None:
        rule.config = body.config
    if body.enabled is not None:
        rule.enabled = body.enabled
    if body.channel_ids is not None:
        rule.channel_ids = body.channel_ids
    rule.updated_at = datetime.utcnow()

    await commit_and_send(messages, db)
    return AlertRuleSchema.model_validate(rule)


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_rule(
    rule_id: str,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> None:
    rule = await _get_rule_or_404(rule_id, org.id, db, lock=True)  # before its firings, as the worker does
    # Cascade: delete all firings for this rule
    firings_result = await db.execute(
        select(AlertFiring).where(AlertFiring.rule_id == rule.id)
    )
    for firing in firings_result.scalars().all():
        await db.delete(firing)
    await db.delete(rule)
    await db.commit()


# ---------------------------------------------------------------------------
# Firings
# ---------------------------------------------------------------------------


@router.get("/firing")
async def list_firings(
    state: str | None = Query(None, pattern="^(pending|firing|resolving|resolved|acked)$"),
    rule_id: str | None = Query(None),
    from_: datetime | None = Query(None, alias="from"),
    to: datetime | None = Query(None),
    limit: int = Query(50, ge=1, le=500),
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> dict:
    q = select(AlertFiring).where(AlertFiring.org_id == org.id)
    if state:
        q = q.where(AlertFiring.state == state)
    if rule_id:
        q = q.where(AlertFiring.rule_id == rule_id)
    if from_:
        q = q.where(AlertFiring.fired_at >= from_)
    if to:
        q = q.where(AlertFiring.fired_at <= to)
    q = q.order_by(AlertFiring.fired_at.desc()).limit(limit)

    result = await db.execute(q)
    rows = list(result.scalars().all())
    return {"firings": [AlertFiringSchema.model_validate(r) for r in rows]}


@router.post("/firing/{firing_id}/ack", status_code=status.HTTP_200_OK)
async def ack_firing(
    firing_id: str,
    body: AckFiringRequest,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> AlertFiringSchema:
    query = select(AlertFiring).where(AlertFiring.id == firing_id, AlertFiring.org_id == org.id)
    # Locked: it may be resolving right now, and "acked" must not overwrite that.
    # Only while it fires: the evaluator skips a resolved firing that is locked, as one whose message is being sent
    firing = await db.scalar(query.where(AlertFiring.state == "firing").with_for_update())
    if firing is None:
        state = await db.scalar(query.with_only_columns(AlertFiring.state))
        if state is None:
            raise HTTPException(status_code=404, detail=f"Firing '{firing_id}' not found.")
        raise HTTPException(status_code=409, detail=f"Firing is already '{state}', cannot ack.")

    firing.state = "acked"
    firing.acked_at = datetime.utcnow()
    if body.comment:
        ctx = dict(firing.context or {})
        ctx["ack_comment"] = body.comment
        firing.context = ctx
    await db.commit()
    return AlertFiringSchema.model_validate(firing)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_channel_or_404(channel_id: str, org_id: str, db: AsyncSession) -> AlertChannel:
    result = await db.execute(
        select(AlertChannel).where(
            AlertChannel.id == channel_id,
            AlertChannel.org_id == org_id,
        )
    )
    channel = result.scalar_one_or_none()
    if channel is None:
        raise HTTPException(status_code=404, detail=f"Channel '{channel_id}' not found.")
    return channel


async def _get_rule_or_404(rule_id: str, org_id: str, db: AsyncSession, lock: bool = False) -> AlertRule:
    query = select(AlertRule).where(AlertRule.id == rule_id, AlertRule.org_id == org_id)
    # key_share: ingest holds a foreign-key lock on the rule while it sends a new alert; do not wait for that
    result = await db.execute(query.with_for_update(key_share=True) if lock else query)
    rule = result.scalar_one_or_none()
    if rule is None:
        raise HTTPException(status_code=404, detail=f"Rule '{rule_id}' not found.")
    return rule
