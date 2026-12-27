"""Alerts on a real Postgres: one broken rule next to healthy ones, a run that finishes during a check,
two evaluations at the same moment, and a rule that changes while it is checked.

SQLite keeps the alert records despite a rollback and has no row locks, which hides these bugs.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import case, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import budgets, worker
from app.alerting import dispatch, evaluator
from app.budgets import evaluate_budgets
from app.database import Base
from app.models import AlertChannel, AlertFiring, AlertRule, AuditRun, Budget, Organization
from app.routers import alerts as alerts_router
from app.routers import budgets as budgets_router
from app.routers import ingest as ingest_router
from app.schemas import AckFiringRequest, UpdateRuleRequest
from tests.conftest import needs_postgres, new_org
from tests.test_budgets import NOW, active, snapshot
from tests.test_compliance_postgres import done_or_blocked, pause_after
from tests.test_metrics import make_circuit_state_change, ndjson_body
from tests.test_tool_output_flagged import flagged_event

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
        assert await firing_states(sessions, rules["broken"]) == ["pending"]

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
        assert await firing_states(sessions, rules["broken"]) == ["resolving"]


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


async def cycle(db, sent, *changes: tuple) -> list[tuple[str, str]]:
    """Apply (object, field, value) changes, run the worker twice and return what it sent."""
    for obj, field, value in changes:
        setattr(obj, field, value)
    await db.commit()
    sent.clear()
    for _ in range(2):
        await worker.run_cycle()
    return sorted(sent)


async def test_only_the_rule_that_failed_is_retried(sessions, sent):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "healthy", "broken")
        broken, working = rules["broken"], rules["healthy"].channel_ids

        assert await cycle(db, sent) == [("healthy", "firing")]
        assert await cycle(db, sent, (broken, "channel_ids", working)) == [("broken", "firing")]

        # The same for "resolved". The old alert is closed at once, so it does not block the next one
        assert await cycle(db, sent, (broken, "channel_ids", [UNREADABLE]),
                           (budget, "limit_usd", 100.0)) == [("healthy", "resolved")]
        assert await cycle(db, sent, (budget, "limit_usd", 0.0)) == [("healthy", "firing")]
        await cycle(db, sent, (broken, "channel_ids", working))
        assert sent == [("broken", "resolved"), ("broken", "firing")]  # in this order: the budget is over its limit
        assert await cycle(db, sent) == []

        # A disabled rule sends no late "resolved" either
        await cycle(db, sent, (broken, "channel_ids", [UNREADABLE]), (budget, "limit_usd", 100.0))
        assert await cycle(db, sent, (broken, "channel_ids", working), (broken, "enabled", False)) == []
        assert await firing_states(sessions, broken) == ["resolved"] * 2


async def test_a_rule_disabled_during_its_alert_alerts_again_once_enabled(sessions, sent):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")
        rule = rules["rule"]
        assert await cycle(db, sent) == [("rule", "firing")]

        # The budget closes while the rule is disabled: the alert closes too, without a message
        assert await cycle(db, sent, (rule, "enabled", False), (budget, "limit_usd", 100.0)) == []
        assert await firing_states(sessions, rule) == ["resolved"]

        # A trip while the rule is disabled leaves no alert behind
        assert await cycle(db, sent, (budget, "limit_usd", 0.0)) == []
        assert await firing_states(sessions, rule) == ["resolved"]

        assert await cycle(db, sent, (budget, "limit_usd", 100.0), (rule, "enabled", True)) == []
        assert await cycle(db, sent, (budget, "limit_usd", 0.0)) == [("rule", "firing")]


async def test_an_alert_that_never_went_out_is_dropped_when_the_budget_closes(sessions, sent):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "healthy", "broken")
        await cycle(db, sent)
        assert await cycle(db, sent, (budget, "limit_usd", 100.0)) == [("healthy", "resolved")]
        assert await cycle(db, sent, (rules["broken"], "channel_ids", rules["healthy"].channel_ids)) == []
        assert await firing_states(sessions, rules["broken"]) == []


async def test_a_rule_made_or_unmuted_over_the_limit_stays_quiet(sessions, sent):
    later, past = datetime.utcnow() + timedelta(hours=1), datetime(2026, 1, 1)
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "healthy", "muted", "broken")
        muted, broken, working = rules["muted"], rules["broken"], rules["healthy"].channel_ids
        assert await cycle(db, sent, (muted, "muted_until", later)) == [("healthy", "firing")]

        db.add(AlertRule(org_id=budget.org_id, name="new", type="budget_exceeded", config={"budget_id": "*"},
                         channel_ids=working))
        assert await cycle(db, sent, (muted, "muted_until", past)) == []

        # A rule that failed and was then muted counts as unmuted too
        assert await cycle(db, sent, (broken, "muted_until", later), (broken, "channel_ids", working)) == []
        assert await cycle(db, sent, (broken, "muted_until", past)) == []


async def test_a_retry_does_not_repeat_a_notification_that_went_out(sessions, sent):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")
        rule, working = rules["rule"], rules["rule"].channel_ids

        # The second channel fails: the first must not hear about the alert twice
        assert await cycle(db, sent, (rule, "channel_ids", [*working, UNREADABLE])) == []
        assert await cycle(db, sent, (rule, "channel_ids", working)) == [("rule", "firing")]

        # The database fails right after the message went out: its count no longer fits the column
        firing = (await db.scalars(select(AlertFiring).where(AlertFiring.rule_id == rule.id))).one()
        assert await cycle(db, sent, (firing, "notifications_sent", 2**31 - 1),
                           (budget, "limit_usd", 100.0)) == [("rule", "resolved")]
        assert await firing_states(sessions, rule) == ["resolved"]


async def test_a_lost_connection_does_not_repeat_or_lose_an_alert(sessions, sent, monkeypatch):
    async with sessions() as db:
        await add_tripped_budget(db, "first", "second", "last")

    async def send_and_disconnect(channel, event, payload):
        sent.append(payload["rule_name"])
        if len(sent) == 1:
            async with sessions() as other:
                await other.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                                         " WHERE datname = current_database() AND pid <> pg_backend_pid()"))

    monkeypatch.setattr("app.alerting.dispatch.send_to_channel", send_and_disconnect)
    for _ in range(3):
        await worker.run_cycle()
    assert sorted(sent) == ["first", "last", "second"]


async def test_nothing_is_sent_until_the_trip_is_recorded(sessions, sent, monkeypatch):
    async with sessions() as db:
        await add_tripped_budget(db, "first", "last")
        calls, notifies = [], budgets._notifies

        def fail_once(rule, budget_id):
            calls.append(rule.name)
            if len(calls) == 2:
                raise RuntimeError("short database error")
            return notifies(rule, budget_id)

        monkeypatch.setattr(budgets, "_notifies", fail_once)
        await worker.run_cycle()
        assert sent == []
        assert await cycle(db, sent) == [("first", "firing"), ("last", "firing")]


async def test_a_rule_for_any_budget_still_alerts_once_after_a_retry(sessions, sent):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "healthy", "broken")
        db.add(Budget(org_id=budget.org_id, name="second", period="daily", limit_usd=0.0))
        assert await cycle(db, sent) == [("healthy", "firing")]

        # The first budget closes, but the second is still over its limit
        assert await cycle(db, sent, (budget, "limit_usd", 100.0)) == []
        assert await cycle(db, sent, (rules["broken"], "channel_ids", rules["healthy"].channel_ids)) == [("broken", "firing")]


async def evaluate(sessions, org_id: str) -> datetime | None:
    """What one request does; returns the tripped_at it reports for the first budget."""
    async with sessions() as db:
        status, *_ = await budgets.evaluate_budgets(org_id, db)
        await db.commit()
        return status.budget.tripped_at


async def trip_another_budget(sessions, org_id: str) -> None:
    async with sessions() as db:
        db.add(Budget(org_id=org_id, name="another", period="daily", limit_usd=0.0))
        await db.commit()
    await evaluate(sessions, org_id)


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


async def test_two_budgets_that_trip_at_once_send_one_alert(sessions, sent, monkeypatch):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")
    send, committed, go_on = budgets._send, asyncio.Event(), asyncio.Event()

    async def wait_and_send(*args) -> None:
        committed.set()
        await go_on.wait()
        await send(*args)

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:  # the first has recorded its trip, but sent nothing yet
            patch.setattr(budgets, "_send", wait_and_send)
            first = tasks.create_task(evaluate(sessions, budget.org_id))
            await committed.wait()
        with monkeypatch.context() as patch:  # the second found no active firing, and has not committed its own
            reached, resume = pause_after(patch, budgets, "_owes_resolved")
            tasks.create_task(trip_another_budget(sessions, budget.org_id))
            await reached.wait()
        go_on.set()
        state = await done_or_blocked(first, sessions)
        resume.set()

    assert sent == [("rule", "firing")]
    assert await firing_states(sessions, rules["rule"]) == ["firing"]
    assert state == "blocked"


async def test_a_slow_channel_does_not_hold_up_other_requests(sessions, sent, monkeypatch):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(evaluate(sessions, budget.org_id))
            await reached.wait()
        second = tasks.create_task(trip_another_budget(sessions, budget.org_id))
        state = await done_or_blocked(second, sessions)
        resume.set()

    assert state == "done"
    assert sent == [("rule", "firing")]


async def test_deleting_a_budget_keeps_the_alert_of_one_that_trips_meanwhile(sessions, sent, monkeypatch):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")
        org = await db.get(Organization, budget.org_id)

    async def delete() -> None:
        async with sessions() as db:
            await budgets_router.delete_budget(budget.id, org, db)

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:  # it has seen no other budget over its limit
            reached, resume = pause_after(patch, budgets_router, "_evaluate")
            tasks.create_task(delete())
            await reached.wait()
        await trip_another_budget(sessions, budget.org_id)
        resume.set()

    assert sent == [("rule", "firing")]
    assert await firing_states(sessions, rules["rule"]) == ["firing"]


async def test_a_rule_can_be_deleted_while_its_alert_is_closed(sessions, sent, monkeypatch):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")
        await evaluate(sessions, budget.org_id)
        org = await db.get(Organization, budget.org_id)
        budget.limit_usd = 100.0
        await db.commit()

    async def delete() -> None:
        async with sessions() as db:
            await alerts_router.delete_rule(rules["rule"].id, org, db)

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:  # it has locked the rule, but not its firing yet
            reached, resume = pause_after(patch, budgets, "_rules")
            tasks.create_task(evaluate(sessions, budget.org_id))
            await reached.wait()
        deletion = tasks.create_task(delete())
        assert await done_or_blocked(deletion, sessions) == "blocked"
        resume.set()  # a deletion that holds the firing now would be a deadlock

    assert await firing_states(sessions, rules["rule"]) == []


async def change_config(sessions, rule: AlertRule, config: dict) -> None:
    async with sessions() as db:
        await alerts_router.update_rule(rule.id, UpdateRuleRequest(config=config), Organization(id=rule.org_id), db)


async def add_open_budget_alert(sessions) -> tuple[Budget, Budget, AlertRule]:
    """A tripped budget whose rule has alerted, and a second budget under its limit."""
    async with sessions() as db:
        old, rules = await add_tripped_budget(db, "rule")
        rule = rules["rule"]
        rule.config = {"budget_id": old.id}
        new = Budget(org_id=old.org_id, name="new", period="daily", limit_usd=100.0)
        db.add(new)
        await db.commit()
    await evaluate(sessions, old.org_id)
    return old, new, rule


async def set_limit(sessions, budget: Budget, limit_usd: float) -> None:
    async with sessions() as db:
        await db.execute(update(Budget).where(Budget.id == budget.id).values(limit_usd=limit_usd))
        await db.commit()
    await evaluate(sessions, budget.org_id)


async def test_a_rule_pointed_at_another_budget_alerts_for_that_one(sessions, sent, monkeypatch):
    old, new, rule = await add_open_budget_alert(sessions)
    assert sent == [("rule", "firing")]

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(change_config(sessions, rule, {"budget_id": new.id}))
            await reached.wait()
        trip = tasks.create_task(set_limit(sessions, new, 0.0))
        state = await done_or_blocked(trip, sessions)  # it needs the rule: the slow channel must not keep it locked
        resume.set()

    assert state == "done"
    assert sent == [("rule", "firing"), ("rule", "resolved"), ("rule", "firing")]
    await set_limit(sessions, old, 100.0)  # the old budget no longer concerns the rule
    assert len(sent) == 3
    async with sessions() as db:
        firings = await db.scalars(select(AlertFiring).where(AlertFiring.rule_id == rule.id))
        assert {f.context["budget_id"]: f.state for f in firings} == {old.id: "resolved", new.id: "firing"}


async def test_an_alert_stays_open_while_the_new_config_covers_its_tripped_budget(sessions, sent):
    old, new, rule = await add_open_budget_alert(sessions)
    await change_config(sessions, rule, {"budget_id": "*"})
    assert await firing_states(sessions, rule) == ["firing"]

    # The alert names the old budget, but now only the new one keeps it open
    await set_limit(sessions, new, 0.0)
    await set_limit(sessions, old, 100.0)
    assert sent == [("rule", "firing")]
    await change_config(sessions, rule, {"budget_id": old.id})
    assert sent == [("rule", "firing"), ("rule", "resolved")]
    await set_limit(sessions, old, 0.0)
    assert sent == [("rule", "firing"), ("rule", "resolved"), ("rule", "firing")]


async def test_a_disabled_budget_rule_closes_its_alert_without_a_message(sessions, sent):
    _, new, rule = await add_open_budget_alert(sessions)
    async with sessions() as db:
        await db.execute(update(AlertRule).values(enabled=False))
        await db.commit()
    await change_config(sessions, rule, {"budget_id": new.id})
    assert sent == [("rule", "firing")]
    assert await firing_states(sessions, rule) == ["resolved"]


async def acknowledge(sessions, rule: AlertRule) -> None:
    async with sessions() as db:
        firing_id = await db.scalar(select(AlertFiring.id).where(AlertFiring.rule_id == rule.id))
        await alerts_router.ack_firing(firing_id, AckFiringRequest(), Organization(id=rule.org_id), db)


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("close", ["limit", "delete", "config"])
async def test_an_acknowledged_budget_alert_is_resolved_when_its_budget_closes(sessions, sent, close, enabled):
    old, new, rule = await add_open_budget_alert(sessions)
    await acknowledge(sessions, rule)
    async with sessions() as db:
        await db.execute(update(AlertRule).where(AlertRule.id == rule.id).values(enabled=enabled))
        await db.commit()

    if close == "limit":
        await set_limit(sessions, old, 100.0)
    elif close == "delete":
        async with sessions() as db:
            await budgets_router.delete_budget(old.id, Organization(id=old.org_id), db)
    else:
        await change_config(sessions, rule, {"budget_id": new.id})
    await worker.run_cycle()

    assert await firing_states(sessions, rule) == ["resolved"]
    assert sent == [("rule", "firing"), *([("rule", "resolved")] if enabled else [])]  # a disabled rule sends nothing


async def test_an_acknowledged_alert_for_any_budget_waits_until_none_is_over(sessions, sent):
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")
    rule = rules["rule"]
    await evaluate(sessions, budget.org_id)
    await acknowledge(sessions, rule)
    await trip_another_budget(sessions, budget.org_id)  # an acknowledged alert does not stop a new one

    await set_limit(sessions, budget, 100.0)
    assert sorted(await firing_states(sessions, rule)) == ["acked", "firing"]
    async with sessions() as db:
        await db.execute(update(Budget).where(Budget.org_id == budget.org_id).values(limit_usd=100.0))
        await db.commit()
    await evaluate(sessions, budget.org_id)

    assert await firing_states(sessions, rule) == ["resolved", "resolved"]
    assert sent == [("rule", "firing"), ("rule", "firing"), ("rule", "resolved"), ("rule", "resolved")]


async def test_a_budget_that_closes_during_a_config_change_sends_one_resolved(sessions, sent, monkeypatch):
    old, new, rule = await add_open_budget_alert(sessions)

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:  # the evaluation has locked the rule, but not its firing yet
            reached, resume = pause_after(patch, budgets, "_rules")
            tasks.create_task(set_limit(sessions, old, 100.0))
            await reached.wait()
        change = tasks.create_task(change_config(sessions, rule, {"budget_id": new.id}))
        assert await done_or_blocked(change, sessions) == "blocked"
        resume.set()  # a config change that holds the firing now would be a deadlock

    assert sent == [("rule", "firing"), ("rule", "resolved")]
    assert await firing_states(sessions, rule) == ["resolved"]


async def test_a_config_change_closes_a_budget_alert_whose_count_is_being_saved(sessions, sent):
    _, new, rule = await add_open_budget_alert(sessions)

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks, sessions() as db:
        await db.execute(update(AlertFiring).values(notifications_sent=2))  # as notify does, without the rule's lock
        change = tasks.create_task(change_config(sessions, rule, {"budget_id": new.id}))
        state = await done_or_blocked(change, sessions)
        await db.commit()

    assert state == "blocked"  # a skipped alert would stay open
    assert sent == [("rule", "firing"), ("rule", "resolved")]
    assert await firing_states(sessions, rule) == ["resolved"]


async def test_an_error_rate_rule_can_be_deleted_while_its_config_changes(sessions, sent, monkeypatch):
    """Both lock the rule before its firing: in another order they would deadlock."""
    async with sessions() as db:
        budget, rules = await add_tripped_budget(db, "rule")
        rule, org = rules["rule"], await db.get(Organization, budget.org_id)
        rule.type = "error_rate"
        db.add(AlertFiring(rule_id=rule.id, org_id=org.id))
        await db.commit()

    async def delete() -> None:
        async with sessions() as db:
            await alerts_router.delete_rule(rule.id, org, db)

    async with asyncio.timeout(30):
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, alerts_router, "resolve_for_new_config")
            changing = asyncio.create_task(change_config(sessions, rule, {"threshold_pct": 5}))
            await reached.wait()
        deleting = asyncio.create_task(delete())
        assert await done_or_blocked(deleting, sessions) == "blocked"
        resume.set()
        errors = await asyncio.gather(changing, deleting, return_exceptions=True)

    assert not [error for error in errors if isinstance(error, DBAPIError)]
    assert await firing_states(sessions, rule) == []


async def test_a_delete_does_not_deadlock_with_an_evaluation_of_the_same_org(sessions, sent, monkeypatch):
    async with sessions() as db:
        doomed, _ = await add_tripped_budget(db, "healthy", "broken")  # every trip in the org locks the unsent alert
        await evaluate(sessions, doomed.org_id)
        older = Budget(org_id=doomed.org_id, name="older", period="daily", limit_usd=100.0,
                       created_at=doomed.created_at - timedelta(days=1))
        db.add(older)
        await db.commit()

    async def delete() -> None:
        async with sessions() as db:
            await budgets_router.delete_budget(doomed.id, Organization(id=doomed.org_id), db)

    async def evaluate_both() -> dict[str, bool]:
        async with sessions() as db:
            return {s.budget.id: s.tripped for s in await evaluate_budgets(doomed.org_id, db)}

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            evaluated, delete_now = pause_after(patch, budgets_router, "_evaluate")
            deletion = tasks.create_task(delete())
            await evaluated.wait()
        async with sessions() as db:  # the next evaluation trips the older budget, then closes the other
            await db.execute(update(Budget).values(limit_usd=case((Budget.id == older.id, 0.0), else_=100.0)))
            await db.commit()
        with monkeypatch.context() as patch:
            tripped, go_on = pause_after(patch, budgets, "_record_trip")
            evaluation = tasks.create_task(evaluate_both())
            await tripped.wait()
        delete_now.set()
        assert await done_or_blocked(deletion, sessions) == "blocked"
        go_on.set()

    assert evaluation.result() == {older.id: True, doomed.id: False}
    async with sessions() as db:
        (left,) = await db.scalars(select(Budget))
    assert left.id == older.id and left.tripped_at is not None
    assert sent == [("healthy", "firing")]  # not resolved: the older budget is over its limit


OLD, NEW = ({"agent_name": name, "threshold_usd": 1.0} for name in ("old-agent", "new-agent"))


async def add_cost_rules(db, *names: str) -> dict[str, AlertRule]:
    """Cost rules for the old agent. Both agents are over the threshold."""
    budget, rules = await add_tripped_budget(db, *names)
    for rule in rules.values():
        rule.type, rule.config = "cost_anomaly", OLD
    for config in (OLD, NEW):
        spent = snapshot(budget.org_id, 5.0, datetime.utcnow())
        spent.agent_name = config["agent_name"]
        db.add(spent)
    await db.commit()
    return rules


async def alerts(sessions, rule: AlertRule) -> list[tuple[str, str]]:
    async with sessions() as db:
        firings = await db.scalars(select(AlertFiring).where(AlertFiring.rule_id == rule.id)
                                   .order_by(AlertFiring.fired_at))
        return [(firing.context["agent_name"], firing.state) for firing in firings]


async def test_rules_changed_during_a_worker_cycle_alert_for_the_new_config(sessions, sent, monkeypatch):
    async with sessions() as db:
        rules = await add_cost_rules(db, "one", "two")

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:  # the cycle has loaded both rules and sends the first one's alert
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(worker.run_cycle())
            await reached.wait()
        [(first, _)] = sent
        [second] = rules.keys() - {first}
        for name in (first, second):
            change = tasks.create_task(change_config(sessions, rules[name], NEW))
            assert await done_or_blocked(change, sessions) == "done"  # the slow channel does not hold it up
        assert sent == [(first, "firing")]  # "resolved" waits: it must not arrive before the alert
        resume.set()

    assert await alerts(sessions, rules[first]) == [("old-agent", "resolved")]
    assert await alerts(sessions, rules[second]) == [("new-agent", "firing")]
    for _ in range(2):
        await worker.run_cycle()
    assert await alerts(sessions, rules[first]) == [("old-agent", "resolved"), ("new-agent", "firing")]
    assert sent == [(first, "firing"), (first, "resolved"), (second, "firing"), (first, "firing")]


async def test_a_config_change_waits_for_the_check_of_the_old_config(sessions, sent, monkeypatch):
    async with sessions() as db:
        rule = (await add_cost_rules(db, "rule"))["rule"]

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, evaluator, "_eval_cost_anomaly")
            tasks.create_task(worker.run_cycle())
            await reached.wait()
        change = tasks.create_task(change_config(sessions, rule, NEW))
        assert await done_or_blocked(change, sessions) == "blocked"
        resume.set()

    assert await alerts(sessions, rule) == [("old-agent", "resolved")]
    await worker.run_cycle()
    assert await alerts(sessions, rule) == [("old-agent", "resolved"), ("new-agent", "firing")]
    assert sorted(sent) == [("rule", "firing")] * 2 + [("rule", "resolved")]


async def test_an_alert_is_not_lost_if_the_worker_stops_while_it_sends(sessions, sent, monkeypatch):
    async with sessions() as db:
        rule = (await add_cost_rules(db, "rule"))["rule"]

    async with asyncio.timeout(30):
        with monkeypatch.context() as patch:
            reached, _ = pause_after(patch, dispatch, "send_to_channel")
            stopped = asyncio.create_task(worker.run_cycle())
            await reached.wait()
            stopped.cancel()
            await asyncio.wait([stopped])
        sent.clear()
        for _ in range(2):
            await worker.run_cycle()

    assert sent == [("rule", "firing")]
    assert await alerts(sessions, rule) == [("old-agent", "firing")]


async def test_a_cost_rule_that_failed_alerts_once_it_works(sessions, sent):
    async with sessions() as db:
        rules = await add_cost_rules(db, "healthy", "broken")
        assert await cycle(db, sent) == [("healthy", "firing")]
        assert await alerts(sessions, rules["broken"]) == []
        assert await cycle(db, sent, (rules["broken"], "channel_ids", rules["healthy"].channel_ids)) == [("broken", "firing")]


def breaker_firing(rule: AlertRule, agent: str) -> AlertFiring:
    return AlertFiring(rule_id=rule.id, org_id=rule.org_id,
                       context={"agent_name": agent, "project": "p", "resource": "r"})


async def ingest(sessions, org_id: str, *events: dict) -> None:
    """POST /v1/events"""
    async def body() -> bytes:
        return ndjson_body(list(events))

    request = SimpleNamespace(body=body, headers={"content-encoding": "gzip"})
    async with sessions() as db:
        await ingest_router.ingest_events(request, Organization(id=org_id), db)


def breaker(state: str, agent: str = "a") -> dict:
    event = make_circuit_state_change("run", "", state, agent=agent)
    return {**event, "project": "p", "payload": {**event["payload"], "resource": "r"}}


async def delete_rule(sessions, rule: AlertRule) -> None:
    async with sessions() as db:
        await alerts_router.delete_rule(rule.id, Organization(id=rule.org_id), db)


async def add_breaker_rule(sessions, *firings: str, agent: str = "a") -> AlertRule:
    """A circuit breaker rule, with an open alert for each of these agents."""
    async with sessions() as db:
        _, rules = await add_tripped_budget(db, "rule")
        rule = rules["rule"]
        rule.type, rule.config = "circuit_breaker_open", {"agent_name": agent}
        db.add_all(breaker_firing(rule, name) for name in firings)
        await db.commit()
        return rule


@pytest.mark.parametrize("change", ["config", "delete"])
@pytest.mark.parametrize("new_state", ["open", "closed"])
async def test_a_breaker_rule_changes_or_goes_while_ingest_sends(sessions, sent, monkeypatch, new_state, change):
    rule = await add_breaker_rule(sessions, *(["a"] if new_state == "closed" else []))

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(ingest(sessions, rule.org_id, breaker(new_state)))
            await reached.wait()
        changing = tasks.create_task(
            delete_rule(sessions, rule) if change == "delete" else change_config(sessions, rule, {"agent_name": "b"}))
        assert await done_or_blocked(changing, sessions) == "done"  # the slow channel does not hold it up
        assert len(sent) == 1  # "resolved" waits: it must not arrive before the alert
        resume.set()

    if change == "delete":
        assert await alerts(sessions, rule) == []
        assert sent == [("rule", "firing" if new_state == "open" else "resolved")]
        return
    assert sent == [("rule", "firing"), ("rule", "resolved")][new_state == "closed":]
    assert await alerts(sessions, rule) == [("a", "resolved")]
    sent.clear()
    await ingest(sessions, rule.org_id, breaker("open", "b"))  # nothing old blocks the new config's first alert
    assert sent == [("rule", "firing")]
    assert await alerts(sessions, rule) == [("a", "resolved"), ("b", "firing")]


@pytest.mark.parametrize("change", ["config", "delete"])
@pytest.mark.parametrize("rule_type", ["tool_output_flagged", "audit_integrity_failure"])
async def test_an_event_rule_changes_or_goes_while_its_alert_is_sent(sessions, sent, monkeypatch, rule_type, change):
    async with sessions() as db:
        _, rules = await add_tripped_budget(db, "rule")
        rule = rules["rule"]
        rule.type, rule.config = rule_type, {"agent_name": "a"}
        run = AuditRun(org_id=rule.org_id, run_id="run", agent_name="a", project="p", final_root_hash="", event_count=0)
        db.add(run)  # without an audit log, so it fails verification
        await db.commit()
    monkeypatch.setattr("app.database.SessionLocal", sessions)
    trigger = (ingest(sessions, rule.org_id, flagged_event("a")) if rule_type == "tool_output_flagged"
               else ingest_router._verify_run_background("run", rule.org_id))

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(trigger)
            await reached.wait()
        assert await alerts(sessions, rule) == [("a", "firing")]
        changing = tasks.create_task(
            delete_rule(sessions, rule) if change == "delete" else change_config(sessions, rule, {"agent_name": "b"}))
        assert await done_or_blocked(changing, sessions) == "done"
        resume.set()

    assert sent == [("rule", "firing")]
    assert await alerts(sessions, rule) == ([] if change == "delete" else [("a", "firing")])  # it never auto-resolves


async def test_a_breaker_that_opens_during_a_config_change_is_checked_against_the_new_config(sessions, sent, monkeypatch):
    rule = await add_breaker_rule(sessions)
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, alerts_router, "resolve_for_new_config")
            tasks.create_task(change_config(sessions, rule, {"agent_name": "b"}))
            await reached.wait()
        opening = tasks.create_task(ingest(sessions, rule.org_id, breaker("open", "a"), breaker("open", "b")))
        assert await done_or_blocked(opening, sessions) == "blocked"
        resume.set()

    assert await alerts(sessions, rule) == [("b", "firing")]
    assert sent == [("rule", "firing")]


async def test_a_batch_sends_its_breaker_messages_in_order_after_it_is_stored(sessions, sent, monkeypatch):
    rule = await add_breaker_rule(sessions)
    refused = {**breaker("open"), "payload": {"resource": "r", "new_state": UNREADABLE}}
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(ingest(
                sessions, rule.org_id, breaker("open"), breaker("closed"), refused, breaker("open")))
            await reached.wait()
        assert await alerts(sessions, rule) == [("a", "resolved"), ("a", "firing")]
        resume.set()

    assert sent == [("rule", "firing"), ("rule", "resolved"), ("rule", "firing")]


async def test_a_broken_breaker_rule_does_not_stop_the_others(sessions, sent):
    async with sessions() as db:
        _, rules = await add_tripped_budget(db, "first", "broken", "last")
        for rule in rules.values():
            rule.type, rule.config = "circuit_breaker_open", {"agent_name": "a"}
        await db.commit()

    await ingest(sessions, rule.org_id, breaker("open"))
    assert sorted(sent) == [("first", "firing"), ("last", "firing")]
    assert await alerts(sessions, rules["broken"]) == []


@pytest.mark.parametrize(("event", "closes", "repeated"), [
    (breaker("open"), False, "firing"), (breaker("open"), True, "resolved"), (flagged_event("a"), False, "firing"),
], ids=["breaker", "closed breaker", "flagged"])
async def test_the_worker_takes_over_an_alert_only_if_ingest_stopped(
    sessions, sent, monkeypatch, event, closes, repeated
):
    rule = await add_breaker_rule(sessions)
    async with sessions() as db:
        await db.execute(update(AlertRule).values(type="circuit_breaker_open" if "circuit" in event["event_type"]
                                                  else "tool_output_flagged"))
        await db.commit()
    async with asyncio.timeout(30):
        with monkeypatch.context() as patch:
            reached, _ = pause_after(patch, dispatch, "send_to_channel")
            stopped = asyncio.create_task(ingest(sessions, rule.org_id, event))
            await reached.wait()
        if closes:
            await ingest(sessions, rule.org_id, breaker("closed"))
        await worker.run_cycle()
        assert sent == [("rule", "firing")]  # ingest is still sending it
        stopped.cancel()
        await asyncio.wait([stopped])

        async with sessions() as db:
            await db.execute(update(AlertFiring).values(fired_at=datetime.utcnow() - evaluator.SENDING_LIMIT))
            await db.commit()
        sent.clear()
        for _ in range(2):
            await worker.run_cycle()

    assert sent == [("rule", repeated)]
    assert await alerts(sessions, rule) == [("a", "resolved" if closes else "firing")]


@pytest.mark.parametrize("change", ["delete", "mute", "acknowledge"])
async def test_an_alert_that_waits_behind_a_slow_one_is_sent_only_if_still_wanted(sessions, sent, monkeypatch, change):
    rule = await add_breaker_rule(sessions, agent="*")
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(ingest(sessions, rule.org_id, breaker("open", "a"), breaker("open", "b")))
            await reached.wait()
        if change == "delete":
            await delete_rule(sessions, rule)
        async with sessions() as db:
            if change == "mute":
                await db.execute(update(AlertRule).values(muted_until=datetime.utcnow() + timedelta(hours=1)))
            if change == "acknowledge":
                await db.execute(update(AlertFiring).values(state="acked", acked_at=NOW))
            await db.commit()
        resume.set()
    assert sent == [("rule", "firing")]

    async with sessions() as db:  # the mute ends
        await db.execute(update(AlertRule).values(muted_until=None))
        await db.execute(update(AlertFiring).values(fired_at=datetime.utcnow() - evaluator.SENDING_LIMIT))
        await db.commit()
    await worker.run_cycle()
    assert len(sent) == (2 if change == "mute" else 1)


async def test_a_slow_breaker_message_does_not_lose_the_close_of_another_breaker(sessions, sent, monkeypatch):
    rule = await add_breaker_rule(sessions, "a", "b", agent="*")

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(ingest(sessions, rule.org_id, breaker("closed", "a")))
            await reached.wait()
        state = await done_or_blocked(tasks.create_task(ingest(sessions, rule.org_id, breaker("closed", "b"))), sessions)
        resume.set()

    assert state == "done"
    assert sorted(await alerts(sessions, rule)) == [("a", "resolved"), ("b", "resolved")]
    assert sent == [("rule", "resolved")] * 2


async def test_the_worker_does_not_repeat_a_held_message_that_ingest_is_sending(sessions, sent, monkeypatch):
    rule = await add_breaker_rule(sessions)
    async with sessions() as db:
        db.add(AlertFiring(rule_id=rule.id, org_id=rule.org_id, state="resolved", held_event="alert.resolved"))
        await db.commit()

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, dispatch, "send_to_channel")
            tasks.create_task(ingest(sessions, rule.org_id, breaker("open")))
            await reached.wait()
        state = await done_or_blocked(tasks.create_task(worker.run_cycle()), sessions)
        resume.set()

    assert state == "done"
    assert sent == [("rule", "resolved"), ("rule", "firing")]


async def add_held_breaker_alert(sessions) -> AlertRule:
    """A breaker rule whose mute is over, with an alert that the mute held back."""
    rule = await add_breaker_rule(sessions, "a")
    async with sessions() as db:
        await db.execute(update(AlertFiring).values(held_event="alert.firing"))
        await db.commit()
    return rule


@pytest.mark.parametrize("change", ["close", "config"])
@pytest.mark.parametrize(("module", "name"), [(dispatch, "send_to_channel"), (evaluator, "_alert_sent")])
async def test_a_held_breaker_alert_that_ends_while_it_is_sent_is_resolved_after_it(
    sessions, sent, monkeypatch, module, name, change
):
    """Also in the moment that the worker has the alert locked, to record that it is out."""
    rule = await add_held_breaker_alert(sessions)
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        with monkeypatch.context() as patch:
            reached, resume = pause_after(patch, module, name)
            tasks.create_task(worker.run_cycle())
            await reached.wait()
        ends = tasks.create_task(
            ingest(sessions, rule.org_id, breaker("closed")) if change == "close" else change_config(sessions, rule, {"agent_name": "b"}))
        if name == "send_to_channel":
            assert await done_or_blocked(ends, sessions) == "done"  # the slow channel does not hold it up
        else:
            await asyncio.sleep(0.2)  # it finds the alert locked
            assert not ends.done()
        resume.set()

    assert await alerts(sessions, rule) == [("a", "resolved")]
    await worker.run_cycle()
    assert sent == [("rule", "firing"), ("rule", "resolved")]


@pytest.mark.parametrize("change", ["close", "config"])
async def test_a_breaker_alert_that_is_being_acknowledged_is_still_resolved(sessions, sent, change):
    rule = await add_held_breaker_alert(sessions)
    await worker.run_cycle()
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks, sessions() as db:
        await db.execute(update(AlertFiring).where(AlertFiring.rule_id == rule.id).values(state="acked", acked_at=NOW))
        ends = tasks.create_task(
            ingest(sessions, rule.org_id, breaker("closed")) if change == "close" else change_config(sessions, rule, {"agent_name": "b"}))
        await asyncio.sleep(0.2)  # it finds the alert locked
        assert not ends.done()
        await db.commit()

    assert await alerts(sessions, rule) == [("a", "resolved")]
    assert sent == [("rule", "firing"), ("rule", "resolved")]


async def test_an_acknowledgement_does_not_overwrite_a_resolve_at_the_same_moment(sessions, sent):
    rule = await add_held_breaker_alert(sessions)
    await worker.run_cycle()

    async def mute(until: datetime) -> None:
        async with sessions() as db:
            await db.execute(update(AlertRule).where(AlertRule.id == rule.id).values(muted_until=until))
            await db.commit()

    async def acknowledge() -> int:
        async with sessions() as db:
            firing_id = await db.scalar(select(AlertFiring.id).where(AlertFiring.rule_id == rule.id))
            with pytest.raises(HTTPException) as refused:
                await alerts_router.ack_firing(firing_id, AckFiringRequest(), Organization(id=rule.org_id), db)
            return refused.value.status_code

    await mute(datetime.utcnow() + timedelta(hours=1))
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks, sessions() as db:
        await evaluator.resolve_circuit_breaker(rule.org_id, "a", "p", "r", db)
        await db.flush()  # resolved, but not committed: an unlocked read still finds "firing"
        ack = tasks.create_task(acknowledge())
        assert await done_or_blocked(ack, sessions) == "blocked"
        await db.commit()

    assert ack.result() == 409
    assert await alerts(sessions, rule) == [("a", "resolved")]
    async with asyncio.timeout(30), sessions() as db:  # once resolved, an acknowledgement takes no lock
        await db.execute(select(AlertFiring).where(AlertFiring.rule_id == rule.id).with_for_update())
        assert await acknowledge() == 409
    await mute(datetime.utcnow())
    await worker.run_cycle()
    assert sent == [("rule", "firing"), ("rule", "resolved")]  # the message that the mute held back


async def test_a_held_breaker_alert_is_not_lost_if_the_worker_stops_while_it_sends(sessions, sent, monkeypatch):
    rule = await add_held_breaker_alert(sessions)
    async with asyncio.timeout(30):
        with monkeypatch.context() as patch:
            reached, _ = pause_after(patch, dispatch, "send_to_channel")
            stopped = asyncio.create_task(worker.run_cycle())
            await reached.wait()
            stopped.cancel()
            await asyncio.wait([stopped])
        sent.clear()
        for _ in range(2):
            await worker.run_cycle()

    assert sent == [("rule", "firing")]
    assert await alerts(sessions, rule) == [("a", "firing")]


@pytest.mark.parametrize("rule_type", ["cost_anomaly", "circuit_breaker_open"])
async def test_a_held_alert_acknowledged_while_the_worker_reads_it_is_not_sent(sessions, sent, rule_type):
    if rule_type == "cost_anomaly":
        async with sessions() as db:
            rule = (await add_cost_rules(db, "rule"))["rule"]
            db.add(AlertFiring(rule_id=rule.id, org_id=rule.org_id, context={"agent_name": "old-agent"},
                               held_event="alert.firing"))
            await db.commit()
    else:
        rule = await add_held_breaker_alert(sessions)

    async with asyncio.timeout(30), sessions() as db:
        firing = await db.scalar(select(AlertFiring).with_for_update())  # what ack_firing locks
        firing.state, firing.acked_at = "acked", NOW
        firing.context = {**firing.context, "ack_comment": "on it"}
        await db.flush()
        cycle = asyncio.create_task(worker.run_cycle())
        assert await done_or_blocked(cycle, sessions) == "blocked"
        await db.commit()
        await cycle

    assert sent == []
    async with sessions() as db:
        firing = await db.scalar(select(AlertFiring))
        assert (firing.state, firing.context["ack_comment"]) == ("acked", "on it")
