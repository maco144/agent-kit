"""Alert notification dispatch — Slack, PagerDuty, webhook, email."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import smtplib
from dataclasses import dataclass
from datetime import datetime
from email.message import EmailMessage
from typing import TYPE_CHECKING, Any

import httpx
from sqlalchemy import select, update

if TYPE_CHECKING:
    from app.models import AlertChannel, AlertFiring, AlertRule

logger = logging.getLogger("agentkit.cloud.alerts")

_PAGERDUTY_URL = "https://events.pagerduty.com/v2/enqueue"


# ---------------------------------------------------------------------------
# Public interface
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Message:
    """One notification, complete: the rule may change or be deleted before it is sent."""
    channels: list[AlertChannel]
    event: str
    payload: dict[str, Any]


async def prepare(rule: AlertRule, firing: AlertFiring, event: str, db: Any) -> list[Message]:
    """The message for the rule's channels; none if it has no channels."""
    channels = await rule_channels(rule, db)
    return [Message(channels, event, _build_payload(rule, firing, event))] if channels else []


async def commit_and_send(messages: list[Message], db: Any) -> None:
    """Commit first: no lock is held during a slow send, and nothing goes out that is not recorded."""
    await db.commit()  # if this fails, nothing was sent and the caller can try again
    await notify(messages, db)
    await db.commit()


async def rule_channels(rule: AlertRule, db: Any) -> list[AlertChannel]:
    """The channels attached to the rule that still exist in its organization."""
    from app.models import AlertChannel

    channels = []
    for ch_id in rule.channel_ids or []:
        result = await db.execute(select(AlertChannel).where(AlertChannel.id == ch_id, AlertChannel.org_id == rule.org_id))
        channel = result.scalar_one_or_none()
        if channel is not None:
            channels.append(channel)
    return channels


async def notify(messages: list[Message], db: Any) -> None:
    """Send each message to its channels, then count the successes. A failure is logged, never raised."""
    from app.models import AlertFiring

    counts = []
    for message in messages:
        sent = 0
        for channel in message.channels:
            try:
                await send_to_channel(channel, message.event, message.payload)
                sent += 1
            except Exception as exc:
                logger.warning("Channel %s (%s) dispatch failed: %s", channel.id, channel.type, exc)
        if sent:
            counts.append((message.payload["alert_id"], sent))

    for alert_id, sent in counts:
        try:
            async with db.begin_nested():
                await db.execute(update(AlertFiring).where(AlertFiring.id == alert_id)
                                 .values(notifications_sent=AlertFiring.notifications_sent + sent))
        except Exception as exc:
            logger.warning("Notification count of alert %s was not saved: %s", alert_id, exc)


async def send_to_channel(channel: AlertChannel, event: str, payload: dict) -> None:
    """Dispatch a single notification to a channel. May raise on failure."""
    if channel.type == "slack":
        await _send_slack(channel.config, event, payload)
    elif channel.type == "pagerduty":
        await _send_pagerduty(channel.config, event, payload)
    elif channel.type == "webhook":
        await _send_webhook(channel.config, event, payload)
    elif channel.type == "email":
        await _send_email(channel.config, event, payload)


async def send_test_notification(channel: AlertChannel) -> None:
    """Send a test notification on channel creation. May raise on failure."""
    payload = {
        "event": "alert.test",
        "rule_name": "Test Notification",
        "type": "test",
        "agent_name": "*",
        "project": "*",
        "fired_at": datetime.utcnow().isoformat(),
        "context": {"message": "This is a test notification from agent-kit Cloud."},
    }
    await send_to_channel(channel, "alert.test", payload)


# ---------------------------------------------------------------------------
# Per-channel implementations
# ---------------------------------------------------------------------------


async def _send_slack(config: dict, event: str, payload: dict) -> None:
    webhook_url = config.get("webhook_url", "")
    if not webhook_url:
        raise ValueError("Slack channel missing webhook_url")

    color = "#d9534f" if event == "alert.firing" else "#5cb85c"
    status_label = "ALERT" if event == "alert.firing" else ("RESOLVED" if event == "alert.resolved" else "TEST")

    fields = {"Type": payload.get("type", ""), "Agent": payload.get("agent_name", "*"),
              "Project": payload.get("project", "*")}
    if payload.get("type") == "circuit_breaker_open":
        fields["Resource"] = _breaker_resource(payload)

    body = {
        "attachments": [{
            "color": color,
            "blocks": [
                {
                    "type": "section",
                    "text": {
                        "type": "mrkdwn",
                        "text": f"*[agent-kit] {status_label}: {_slack_text(payload.get('rule_name', 'Alert'))}*",
                    },
                },
                {
                    "type": "section",
                    "fields": [
                        {"type": "mrkdwn", "text": f"*{label}:* {_slack_code(value)}"} for label, value in fields.items()
                    ],
                },
            ],
        }],
    }

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(webhook_url, json=body)
        resp.raise_for_status()


async def _send_pagerduty(config: dict, event: str, payload: dict) -> None:
    # `integration_key` is accepted for channels created from older docs.
    routing_key = config.get("routing_key") or config.get("integration_key", "")
    if not routing_key:
        raise ValueError("PagerDuty channel missing routing_key")

    severity = config.get("severity", "error")
    dedup_key = payload.get("alert_id", payload.get("rule_name", ""))

    if event == "alert.resolved":
        body: dict[str, Any] = {
            "routing_key": routing_key,
            "dedup_key": dedup_key,
            "event_action": "resolve",
        }
    else:
        summary = f"[agent-kit] {payload.get('rule_name', '')} — {payload.get('type', '')}"
        if breaker := _breaker_name(payload):
            summary += f" ({breaker})"
        body = {
            "routing_key": routing_key,
            "dedup_key": dedup_key,
            "event_action": "trigger",
            "payload": {
                "summary": summary,
                "severity": severity,
                "source": "agent-kit",
                "custom_details": payload,
            },
        }

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(_PAGERDUTY_URL, json=body)
        resp.raise_for_status()


async def _send_webhook(config: dict, event: str, payload: dict) -> None:
    url = config.get("url", "")
    if not url:
        raise ValueError("Webhook channel missing url")

    secret: str | None = config.get("secret")
    extra_headers: dict = config.get("headers", {})

    body_bytes = json.dumps(payload).encode()
    headers: dict[str, str] = {"Content-Type": "application/json", **extra_headers}

    if secret:
        sig = hmac.new(secret.encode(), body_bytes, hashlib.sha256).hexdigest()
        headers["X-AgentKit-Signature"] = f"sha256={sig}"

    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, content=body_bytes, headers=headers)
                resp.raise_for_status()
            return
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(2.0 ** attempt)


async def _send_email(config: dict, event: str, payload: dict) -> None:
    """Send via SMTP when SMTP_HOST is set; otherwise log the message (dev/test)."""
    to_cfg = config.get("to", [])
    to: list[str] = [to_cfg] if isinstance(to_cfg, str) else list(to_cfg)
    if not to:
        raise ValueError("Email channel missing to")

    status = "ALERT" if event == "alert.firing" else ("RESOLVED" if event == "alert.resolved" else "TEST")
    source = _breaker_name(payload) or payload.get("agent_name", "*")
    subject = f"[agent-kit] {status}: {payload.get('type', '')} — {payload.get('rule_name', '')} ({source})"
    subject = " ".join(subject.split())  # a line break in a name would make the header invalid, and the email fail

    host = os.environ.get("SMTP_HOST", "")
    if not host:
        logger.info("Email [%s] to=%s subject=%r (SMTP_HOST unset — not sent)", event, to, subject)
        return

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.environ.get("SMTP_FROM", "agent-kit <alerts@localhost>")
    msg["To"] = ", ".join(to)
    msg.set_content(_email_body(event, payload))

    await asyncio.to_thread(_smtp_send, host, msg)


def _smtp_send(host: str, msg: EmailMessage) -> None:
    security = os.environ.get("SMTP_SECURITY", "starttls").lower()
    if security not in ("starttls", "ssl", "none"):
        raise ValueError(f"SMTP_SECURITY must be starttls, ssl, or none (got {security!r})")
    port = int(os.environ.get("SMTP_PORT") or (465 if security == "ssl" else 587))
    username = os.environ.get("SMTP_USERNAME", "")
    password = os.environ.get("SMTP_PASSWORD", "")

    smtp_cls = smtplib.SMTP_SSL if security == "ssl" else smtplib.SMTP
    with smtp_cls(host, port, timeout=10.0) as smtp:
        if security == "starttls":
            smtp.starttls()
        if username:
            smtp.login(username, password)
        smtp.send_message(msg)


def _email_body(event: str, payload: dict) -> str:
    lines = [
        f"Rule:    {payload.get('rule_name', '')}",
        f"Type:    {payload.get('type', '')}",
        f"Agent:   {_one_line(payload.get('agent_name', '*'))}",
        f"Project: {_one_line(payload.get('project', '*'))}",
        f"Event:   {event}",
        f"Fired:   {payload.get('fired_at', '')}",
    ]
    if payload.get("alert_id"):
        lines.append(f"Alert:   {payload['alert_id']}")
    context = payload.get("context") or {}
    if context:
        lines += ["", "Context:", json.dumps(context, indent=2, default=str)]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _breaker_name(payload: dict) -> str:
    """The breaker that a circuit breaker alert is about; empty for other alerts."""
    if payload.get("type") != "circuit_breaker_open":
        return ""
    names = (payload.get("agent_name", "*"), payload.get("project", "*"), _breaker_resource(payload))
    return " / ".join(map(_one_line, names))


def _breaker_resource(payload: dict) -> str:
    # An alert stored before its breaker's names were (PR #42) has no resource
    return (payload.get("context") or {}).get("resource", "unknown")


def _one_line(name: Any) -> str:
    """A name for people to read. It comes from ingested events: it may be empty or hold line breaks."""
    return " ".join(str(name).split()) or "unnamed"


def _slack_text(name: Any) -> str:
    """Escaped, so that no name can mention a channel or add a link."""
    return html.escape(_one_line(name), quote=False)


def _slack_code(value: Any) -> str:
    return "`" + _slack_text(value).replace("`", "'") + "`"


def _build_payload(rule: AlertRule, firing: AlertFiring, event: str) -> dict:
    # A breaker rule can have several open alerts: each names its own breaker, not the rule's "*".
    # An alert stored before its breaker's names were (PR #42) falls back to the rule's.
    names = {**(rule.config or {}), **(firing.context or {})} if rule.type == "circuit_breaker_open" else rule.config
    return {
        "event": event,
        "alert_id": firing.id,
        "rule_name": rule.name,
        "type": rule.type,
        "agent_name": names.get("agent_name", "*"),
        "project": names.get("project", "*"),
        "fired_at": firing.fired_at.isoformat() if firing.fired_at else "",
        # The ack comment is a note for the team, not for outside channels
        "context": {k: v for k, v in (firing.context or {}).items() if k != "ack_comment"},
    }
