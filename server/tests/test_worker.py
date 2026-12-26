"""The background evaluation loop: one implementation, used by the worker container and main.py."""

from __future__ import annotations

import asyncio
import contextlib
import logging

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import worker
from app.database import Base
from app.models import AlertChannel, AlertRule, Budget
from tests.conftest import needs_postgres, new_org
from tests.test_compliance import add_runs, audit_run


class _Session:
    """Hands the worker the test session without closing it."""

    def __init__(self, session):
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _session_factory(monkeypatch, db):
    """Point the worker at the test database (conftest's session)."""
    monkeypatch.setattr(worker, "SessionLocal", lambda: _Session(db))


async def test_run_cycle_evaluates_rules_budgets_and_retention(monkeypatch):
    called: list[str] = []

    def recorder(name):
        async def inner(db):
            called.append(name)
        return inner

    monkeypatch.setattr("app.alerting.evaluator.evaluate_all_rules", recorder("rules"))
    monkeypatch.setattr("app.budgets.evaluate_all_budgets", recorder("budgets"))
    monkeypatch.setattr("app.budgets.retry_unsent_alerts", recorder("unsent"))
    monkeypatch.setattr("app.compliance.retention.purge_expired", recorder("retention"))

    await worker.run_cycle()

    assert called == ["rules", "budgets", "unsent", "retention"]


async def test_run_forever_logs_errors_and_keeps_going(monkeypatch, caplog):
    attempts: list[int] = []

    async def boom(db):
        attempts.append(1)
        raise RuntimeError("db down")

    monkeypatch.setattr("app.alerting.evaluator.evaluate_all_rules", boom)

    with caplog.at_level(logging.WARNING, logger="agentkit.cloud.worker"):
        task = asyncio.create_task(worker.run_forever(cycle_seconds=0.01))
        await asyncio.sleep(0.08)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert len(attempts) >= 2  # the loop survived the first failure
    assert any("db down" in r.getMessage() for r in caplog.records)


async def test_a_rule_that_fails_to_flush_does_not_stop_the_cycle(monkeypatch, db):
    import uuid

    from app.models import CloudEventLog

    org_a, org_b = str(uuid.uuid4()), str(uuid.uuid4())
    db.add_all([
        AlertRule(org_id=org_a, name="broken", type="cost_anomaly"),
        AlertRule(org_id=org_b, name="healthy", type="cost_anomaly"),
        Budget(org_id=org_b, name="daily", period="daily", limit_usd=10.0),
    ])
    await db.commit()

    evaluated: list[str] = []

    async def eval_rule(rule, session):
        if rule.name == "broken":
            session.add(CloudEventLog(event_id=str(uuid.uuid4()), org_id=rule.org_id, run_id="r",
                                      agent_name=None, project="p", event_type="x", payload={}))
            await session.flush()  # NOT NULL agent_name: IntegrityError
        evaluated.append(rule.name)
        return []

    async def eval_budgets(org_id, session, now=None):
        evaluated.append(f"budgets:{org_id}")

    monkeypatch.setattr("app.alerting.evaluator._eval_cost_anomaly", eval_rule)
    monkeypatch.setattr("app.budgets.evaluate_budgets", eval_budgets)

    await worker.run_cycle()

    assert "healthy" in evaluated and f"budgets:{org_b}" in evaluated


@needs_postgres
@pytest.mark.parametrize("failing_step, alerts", [
    ("app.budgets.evaluate_all_budgets", ["cost"]),
    ("app.compliance.signing.sign", ["cost", "budget"]),  # the purge
])
async def test_a_later_step_that_fails_does_not_send_alerts_again(monkeypatch, postgres_url, failing_step, alerts):
    """On Postgres: SQLite keeps the alert records despite the rollback, which hides the bug."""
    engine = create_async_engine(postgres_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, "SessionLocal", sessions)
    sent: list[str] = []
    failures: list[str] = []

    async def send(channel, event, payload):
        sent.append(payload["rule_name"])

    async def fail(*args):
        failures.append(failing_step)
        raise RuntimeError("broken")

    monkeypatch.setattr("app.alerting.dispatch.send_to_channel", send)
    monkeypatch.setattr(failing_step, fail)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            org, _ = await new_org(db)
            org.audit_retention_days = 7
            channel = AlertChannel(org_id=org.id, name="hook", type="webhook")
            db.add(channel)
            await db.flush()
            db.add_all([
                Budget(org_id=org.id, name="daily", period="daily", limit_usd=0.0),
                AlertRule(org_id=org.id, name="cost", type="cost_anomaly", config={"threshold_usd": -1},
                          channel_ids=[channel.id]),
                AlertRule(org_id=org.id, name="budget", type="budget_exceeded", config={"budget_id": "*"},
                          channel_ids=[channel.id]),
            ])
            await add_runs(db, audit_run(org.id, completed_days_ago=10))

        for _ in range(2):
            with contextlib.suppress(RuntimeError):  # run_forever logs it
                await worker.run_cycle()
    finally:
        await engine.dispose()

    assert len(failures) == 2
    assert sent == alerts
