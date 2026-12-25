"""One broken budget alert rule next to healthy ones, on a real Postgres.

SQLite keeps the alert records despite the rollback, which hides the bug.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import worker
from app.database import Base
from app.models import AlertChannel, AlertFiring, AlertRule, Budget
from tests.conftest import needs_postgres, new_org

pytestmark = needs_postgres

UNREADABLE = "\x00"  # Postgres refuses this channel id and aborts the transaction


@pytest.fixture
async def sessions(postgres_url, monkeypatch):
    """Sessions on an empty Postgres; the worker uses them too."""
    engine = create_async_engine(postgres_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, "SessionLocal", factory)
    yield factory
    await engine.dispose()


@pytest.fixture
def sent(monkeypatch) -> list[tuple[str, str]]:
    """(rule name, event) of every notification."""
    notifications: list[tuple[str, str]] = []

    async def send(channel, event, payload):
        notifications.append((payload["rule_name"], event.removeprefix("alert.")))

    monkeypatch.setattr("app.alerting.dispatch.send_to_channel", send)
    return notifications


async def add_tripped_budget(db, *rule_names: str) -> tuple[Budget, dict[str, AlertRule]]:
    """A budget over its limit that has not alerted yet, with rules that all notify one channel."""
    org, _ = await new_org(db)
    channel = AlertChannel(org_id=org.id, name="hook", type="webhook")
    budget = Budget(org_id=org.id, name="daily", period="daily", limit_usd=0.0)
    db.add_all([channel, budget])
    await db.flush()
    rules = {name: AlertRule(org_id=org.id, name=name, type="budget_exceeded", config={"budget_id": "*"},
                             channel_ids=[channel.id]) for name in rule_names}
    db.add_all(rules.values())
    await db.commit()
    return budget, rules


async def firing_states(sessions, rule: AlertRule) -> list[str]:
    async with sessions() as db:
        return list(await db.scalars(select(AlertFiring.state).where(AlertFiring.rule_id == rule.id)))


async def test_a_broken_rule_does_not_repeat_or_block_the_others(sessions, sent, caplog):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "first", "broken", "last")
        rules["broken"].channel_ids = [UNREADABLE]
        await db.commit()

        for _ in range(2):
            await worker.run_cycle()
        assert sorted(sent) == [("first", "firing"), ("last", "firing")]
        assert f"Rule {rules['broken'].id} evaluation failed" in caplog.text
        assert await firing_states(sessions, rules["broken"]) == []

        # The same when the budget reopens and one rule cannot send its resolved notification
        sent.clear()
        caplog.clear()
        db.add(AlertFiring(rule_id=rules["broken"].id, org_id=budget.org_id))
        budget.limit_usd = 100.0
        await db.commit()

        for _ in range(2):
            await worker.run_cycle()
        assert sorted(sent) == [("first", "resolved"), ("last", "resolved")]
        assert f"Rule {rules['broken'].id} evaluation failed" in caplog.text
        assert await firing_states(sessions, rules["broken"]) == ["firing"]


async def test_a_rule_with_two_active_firings_still_works(sessions, sent):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "first", "double", "last")
        db.add_all(AlertFiring(rule_id=rules["double"].id, org_id=budget.org_id, fired_at=datetime(2026, 1, day))
                   for day in (1, 2))
        await db.commit()

        for _ in range(2):
            await worker.run_cycle()
        assert sorted(sent) == [("first", "firing"), ("last", "firing")]  # "double" is already active

        sent.clear()
        budget.limit_usd = 100.0
        await db.commit()
        await worker.run_cycle()
        # Both were sent, so both are resolved: one left active would suppress the next alert
        assert sorted(sent) == [("double", "resolved")] * 2 + [("first", "resolved"), ("last", "resolved")]
        assert await firing_states(sessions, rules["double"]) == ["resolved"] * 2

        sent.clear()
        budget.limit_usd = 0.0
        await db.commit()
        await worker.run_cycle()
        assert sorted(sent) == [("double", "firing"), ("first", "firing"), ("last", "firing")]
