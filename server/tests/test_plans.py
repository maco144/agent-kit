"""Hosted plans: a monthly run limit, off until the operator switches it on, and a tier only the operator or a payment
changes."""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from sqlalchemy import select

from app import cli, plans
from app.models import AuditEvent, AuditRun, Organization
from tests.conftest import client_for, new_org
from tests.test_ingest import build_audit_chain, make_audit_flush_event, make_run_start_event, ndjson_body


@pytest.fixture(autouse=True)
def two_free_runs(monkeypatch):
    monkeypatch.setitem(plans.PLANS, "free", plans.Plan(monthly_runs=2, price_cents=None))


def _event(event_type: str, run_id: str, payload: dict | None = None) -> dict:
    return {**make_run_start_event(run_id), "event_type": event_type, "payload": payload or {}}


async def post(client, *events):
    return await client.post("/v1/events", content=ndjson_body(list(events)), headers={"Content-Encoding": "gzip"})


async def _limits_on(db, org: Organization) -> None:
    org.limits_on = True
    await db.commit()


async def test_limits_are_off_for_an_org_until_switched_on(client):
    for _ in range(4):
        resp = await post(client, make_run_start_event(str(uuid.uuid4())))
        assert (resp.status_code, resp.json()["refused"]) == (202, 0)


async def test_new_runs_are_refused_over_the_limit_while_open_runs_finish(client, db, org_and_key):
    org = org_and_key[0]
    await _limits_on(db, org)
    org_id = org.id
    open_runs = [str(uuid.uuid4()), str(uuid.uuid4())]
    for run_id in open_runs:
        assert (await post(client, make_run_start_event(run_id))).status_code == 202

    third = str(uuid.uuid4())
    refused = await post(client, make_run_start_event(third), _event("turn_complete", third, {"cost_usd": 0.1}))
    assert refused.status_code == 402
    assert "limit of 2 runs" in refused.json()["detail"]

    # The runs already counted still send turns, finish and keep their audit
    chain = build_audit_chain(3)
    done = await post(
        client,
        _event("turn_complete", open_runs[0], {"cost_usd": 0.1, "input_tokens": 1, "output_tokens": 1}),
        make_audit_flush_event(open_runs[0], chain),
        _event("run_complete", open_runs[0], {"total_turns": 1}),
        make_run_start_event(third),
    )
    assert (done.status_code, done.json()["accepted"], done.json()["refused"]) == (202, 3, 1)

    db.expire_all()
    runs = (await db.execute(select(AuditRun.run_id).where(AuditRun.org_id == org_id))).scalars().all()
    assert sorted(runs) == sorted(open_runs)
    events = (await db.execute(select(AuditEvent).where(AuditEvent.run_id == open_runs[0]))).scalars().all()
    assert len(events) == 3
    assert await plans.runs_this_month(org_id, db) == 2


async def test_a_repeated_or_later_event_does_not_count_a_run_twice(client, db, org_and_key):
    await _limits_on(db, org_and_key[0])
    run_id = str(uuid.uuid4())
    start = make_run_start_event(run_id)
    for event in (start, start, _event("turn_complete", run_id), _event("run_complete", run_id)):
        assert (await post(client, event)).status_code == 202
    assert await plans.runs_this_month(org_and_key[0].id, db) == 1


async def test_another_org_is_unaffected(client, db, org_and_key):
    await _limits_on(db, org_and_key[0])
    other, key = await new_org(db, "Other")
    other.limits_on = True
    await db.commit()
    for _ in range(2):
        await post(client, make_run_start_event(str(uuid.uuid4())))
    assert (await post(client, make_run_start_event(str(uuid.uuid4())))).status_code == 402

    async with client_for(key) as theirs:
        assert (await post(theirs, make_run_start_event(str(uuid.uuid4())))).status_code == 202
    assert await plans.runs_this_month(other.id, db) == 1


async def test_a_higher_plan_has_a_higher_limit(client, db, org_and_key):
    org = org_and_key[0]
    await _limits_on(db, org)
    for _ in range(2):
        await post(client, make_run_start_event(str(uuid.uuid4())))
    await plans.set_tier(org, "enterprise", db)  # unlimited
    assert (await post(client, make_run_start_event(str(uuid.uuid4())))).status_code == 202


async def test_runs_count_per_month():
    assert plans.month_of(datetime(2026, 12, 31, 23, 59)) == "2026-12"
    assert plans.month_of(datetime(2027, 1, 1)) == "2027-01"


async def test_the_operator_cli_sets_the_tier_and_limits(db, monkeypatch, capsys):
    from tests.conftest import _TestSession

    monkeypatch.setattr(cli, "SessionLocal", _TestSession)
    org, _ = await new_org(db, "CLI Org")
    await db.commit()

    assert await cli.change_tier(org.id, "pro") == 0
    assert await cli.switch_limits(org.id, True) == 0
    assert await cli.change_tier("missing", "pro") == 2
    db.expire_all()
    await db.refresh(org)
    assert (org.tier, org.limits_on) == ("pro", True)
    with pytest.raises(ValueError):
        await plans.set_tier(org, "diamond", db)


async def test_an_event_of_another_type_does_not_open_a_way_past_the_limit(client, db, org_and_key):
    await _limits_on(db, org_and_key[0])
    for _ in range(2):
        await post(client, make_run_start_event(str(uuid.uuid4())))
    sneaky = str(uuid.uuid4())
    assert (await post(client, _event("circuit_state_change", sneaky, {"new_state": "open"}))).status_code == 402
    assert (await post(client, make_run_start_event(sneaky))).status_code == 402
    assert await plans.runs_this_month(org_and_key[0].id, db) == 2


async def test_one_run_id_cannot_carry_unlimited_work(client, db, org_and_key, monkeypatch):
    monkeypatch.setattr(plans, "EVENTS_PER_RUN", 3)
    monkeypatch.setattr(plans, "FINISHING_EVENTS", 2)  # events
    await _limits_on(db, org_and_key[0])
    run_id = str(uuid.uuid4())
    turn = _event("turn_complete", run_id, {"cost_usd": 0.1})
    # Three events per count, two runs a month: the seventh event needs a third count
    for _ in range(6):
        assert (await post(client, turn)).status_code == 202
    assert await plans.runs_this_month(org_and_key[0].id, db) == 2
    assert (await post(client, turn)).status_code == 402
    # A run that counted before still finishes, within a bound
    for _ in range(2):
        assert (await post(client, _event("run_complete", run_id, {"total_turns": 1}))).status_code == 202
    assert (await post(client, _event("run_complete", run_id, {"total_turns": 1}))).status_code == 402
