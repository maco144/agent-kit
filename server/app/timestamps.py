"""Timestamps are stored as UTC without a timezone, so every one from outside is converted first."""

from __future__ import annotations

from datetime import datetime, timezone


def naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def parse_utc(text: str) -> datetime:
    """Parse ISO 8601 text; without an offset it is taken as UTC."""
    return naive_utc(datetime.fromisoformat(text))
