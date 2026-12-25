"""Timestamps are stored as UTC without a timezone, so every one from outside is converted first."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

logger = logging.getLogger("agentkit.cloud.timestamps")


def naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def parse_utc(text: str) -> datetime:
    """Parse ISO 8601 text; without an offset it is taken as UTC."""
    return naive_utc(datetime.fromisoformat(text))


def parse_utc_or_now(value: object) -> datetime:
    """Like parse_utc, but the current time when the value is not a readable timestamp."""
    try:
        return parse_utc(value)  # type: ignore[arg-type]
    except (ValueError, TypeError, OverflowError):
        if value:
            logger.warning("Unreadable timestamp %.60r: using the arrival time", value)
        return datetime.utcnow()
