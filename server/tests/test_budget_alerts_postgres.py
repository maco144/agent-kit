"""Budget alerts on a real Postgres: one broken rule next to healthy ones, and a run that finishes during a check.

SQLite hides both: it keeps the alert records despite the rollback, and the tests share one connection.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import worker
from app.budgets import evaluate_budgets
from app.database import Base
from app.models import AlertChannel, AlertFiring, AlertRule, Budget
from tests.conftest import needs_postgres, new_org
from tests.test_budgets import NOW, active, snapshot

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
    """A budget over its limit that has not alerted yet, with rules that notify one channel."""
    org, _ = await new_org(db)
    channel = AlertChannel(org_id=org.id, name="hook", type="webhook")
    budget = Budget(org_id=org.id, name="daily", period="daily", limit_usd=0.0)
    db.add_all([channel, budget])
    await db.flush()
    rules = {name: AlertRule(org_id=org.id, name=name, type="budget_exceeded", config={"budget_id": "*"},
                             channel_ids=[UNREADABLE if name == "broken" else channel.id]) for name in rule_names}
    db.add_all(rules.values())
    await db.commit()
    return budget, rules


async def firing_states(sessions, rule: AlertRule) -> list[str]:
    async with sessions() as db:
        return list(await db.scalars(select(AlertFiring.state).where(AlertFiring.rule_id == rule.id)))


async def test_a_broken_rule_does_not_repeat_or_block_the_others(sessions, sent, caplog):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "first", "broken", "last")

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


async def test_a_run_that_finishes_during_the_check_is_still_counted(sessions, sent, monkeypatch):
    async with sessions() as db:
        budget, _ = await add_tripped_budget(db, "rule")
        budget.limit_usd = 1.0
        run = active(budget.org_id, 1.25, NOW)
        db.add(run)
        await db.commit()

    async def check() -> list[tuple[float, bool]]:
        async with sessions() as db:
            statuses = await evaluate_budgets(budget.org_id, db, NOW)
            await db.commit()
        return [(status.spent_usd, status.tripped) for status in statuses]

    assert await check() == [(1.25, True)]

    execute = AsyncSession.execute
    finished = []

    async def finish_after_first_spend_query(self, statement, *args, **kwargs):
        result = await execute(self, statement, *args, **kwargs)
        if not finished and "agent_metric_snapshots" in str(statement):
            finished.append(run.run_id)
            async with sessions() as other:  # as ingest does: both changes in one commit
                other.add(snapshot(budget.org_id, 1.25, NOW))
                await other.delete(run)
                await other.commit()
        return result

    monkeypatch.setattr(AsyncSession, "execute", finish_after_first_spend_query)
    assert await check() == [(1.25, True)]
    assert finished == [run.run_id]
    assert await check() == [(1.25, True)]
    assert sent == [("rule", "firing")]
