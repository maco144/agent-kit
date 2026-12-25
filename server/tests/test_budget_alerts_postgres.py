"""Budget alerts with one broken rule, and with two evaluations at the same moment, on a real Postgres.

SQLite keeps the alert records despite a rollback and has no row locks, which hides these bugs.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import budgets, worker
from app.database import Base
from app.models import AlertChannel, AlertFiring, AlertRule, Budget
from tests.conftest import needs_postgres, new_org
from tests.test_compliance_postgres import done_or_blocked, pause_after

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


async def evaluate(sessions, org_id: str) -> datetime | None:
    """What one request does; returns the tripped_at it reports."""
    async with sessions() as db:
        (status,) = await budgets.evaluate_budgets(org_id, db)
        await db.commit()
        return status.budget.tripped_at


async def test_a_late_evaluation_does_not_repeat_an_acknowledged_alert(sessions, sent, monkeypatch):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:  # only the late one stops, after it read the budget as not tripped
            reached, resume = pause_after(patch, budgets, "budget_status")
            late = tasks.create_task(evaluate(sessions, budget.org_id))
            await reached.wait()
        tripped_at = await evaluate(sessions, budget.org_id)
        async with sessions() as db:
            await db.execute(update(AlertFiring).where(AlertFiring.rule_id == rules["rule"].id).values(state="acked"))
            await db.commit()
        resume.set()

    assert sent == [("rule", "firing")]
    assert await firing_states(sessions, rules["rule"]) == ["acked"]
    assert late.result() == tripped_at is not None


@pytest.mark.parametrize("first_fails", [False, True])
async def test_two_evaluations_at_once_send_one_alert_even_if_the_first_fails(sessions, sent, monkeypatch, first_fails):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, budgets, "_claim")
            first = tasks.create_task(evaluate(sessions, budget.org_id))
            await reached.wait()
        second = tasks.create_task(evaluate(sessions, budget.org_id))
        assert await done_or_blocked(second, sessions) == "blocked"
        if first_fails:
            first.cancel()
        resume.set()

    assert first.cancelled() == first_fails
    assert sent == [("rule", "firing")]
    assert await firing_states(sessions, rules["rule"]) == ["firing"]
