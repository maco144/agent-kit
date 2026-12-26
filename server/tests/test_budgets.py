"""Fleet budgets: periods, spend, trip/close, alerts, API."""

from __future__ import annotations

import gzip
import json
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.budgets import budget_status, evaluate_budgets, period_end, period_start
from app.models import MAX_CALL_TOKENS, ActiveRunCache, AgentMetricSnapshot, AlertFiring, AlertRule, Budget
from tests.test_metrics import _headers, make_run_complete, make_run_error, make_run_start, make_turn_complete, ndjson_body


NOW = datetime(2026, 9, 16, 15, 30)  # a Wednesday


@pytest.mark.parametrize(("period", "start", "end"), [
    ("daily", datetime(2026, 9, 16), datetime(2026, 9, 17)),
    ("weekly", datetime(2026, 9, 14), datetime(2026, 9, 21)),
    ("monthly", datetime(2026, 9, 1), datetime(2026, 10, 1)),
])
def test_calendar_periods(period, start, end):
    assert period_start(period, NOW) == start
    assert period_end(period, start) == end


def test_monthly_period_rolls_over_year():
    start = period_start("monthly", datetime(2026, 12, 31, 23, 59))
    assert (start, period_end("monthly", start)) == (datetime(2026, 12, 1), datetime(2027, 1, 1))


def snapshot(org_id, cost, bucket, project="prod", agent="support"):
    return AgentMetricSnapshot(org_id=org_id, project=project, agent_name=agent, model="m", bucket=bucket,
                               runs_total=1, runs_success=1, runs_error=0, input_tokens=0, output_tokens=0,
                               cost_usd=cost, total_turns=1, total_duration_ms=1)


def active(org_id, cost, started_at, project="prod", agent="support", last_event_at=None):
    return ActiveRunCache(run_id=str(uuid.uuid4()), org_id=org_id, project=project, agent_name=agent,
                          model="m", started_at=started_at, cost_so_far_usd=cost, last_event_at=last_event_at)


async def make_budget(db, org_id, **fields):
    budget = Budget(org_id=org_id, name=fields.pop("name", "support daily"), period=fields.pop("period", "daily"),
                    limit_usd=fields.pop("limit_usd", 10.0), **fields)
    db.add(budget)
    await db.commit()
    return budget


async def test_spend_counts_period_snapshots_and_in_flight_runs(db, org_and_key):
    org, _ = org_and_key
    budget = await make_budget(db, org.id, project="prod", agent_name="*", limit_usd=10.0)
    db.add_all([
        snapshot(org.id, 3.0, NOW.replace(hour=1)),                    # counts
        snapshot(org.id, 2.0, NOW - timedelta(days=1)),                # previous period
        snapshot(org.id, 4.0, NOW.replace(hour=2), project="staging"), # other project
        active(org.id, 1.5, NOW - timedelta(minutes=10)),              # in flight
        active(org.id, 9.0, NOW - timedelta(days=1)),                  # silent since the previous period
        active(org.id, 0.5, NOW - timedelta(hours=3), last_event_at=NOW - timedelta(minutes=5)),  # long but active
    ])
    other_org = snapshot(str(uuid.uuid4()), 100.0, NOW.replace(hour=1))
    db.add(other_org)
    await db.commit()

    (status,) = await evaluate_budgets(org.id, db, NOW)

    assert status.budget.id == budget.id
    assert status.spent_usd == pytest.approx(5.0)
    assert status.remaining_usd == pytest.approx(5.0)
    assert status.tripped is False
    assert (status.period_start, status.resets_at) == (datetime(2026, 9, 16), datetime(2026, 9, 17))


async def test_trip_sets_tripped_at_and_fires_matching_alerts(db, org_and_key):
    org, _ = org_and_key
    budget = await make_budget(db, org.id, agent_name="support", limit_usd=5.0)
    specific = AlertRule(org_id=org.id, name="support budget", type="budget_exceeded",
                         config={"budget_id": budget.id}, channel_ids=[])
    wildcard = AlertRule(org_id=org.id, name="any budget", type="budget_exceeded",
                         config={"budget_id": "*"}, channel_ids=[])
    unrelated = AlertRule(org_id=org.id, name="other budget", type="budget_exceeded",
                          config={"budget_id": str(uuid.uuid4())}, channel_ids=[])
    db.add_all([specific, wildcard, unrelated, snapshot(org.id, 6.0, NOW.replace(hour=9))])
    await db.commit()

    (status,) = await evaluate_budgets(org.id, db, NOW)
    await db.commit()
    await evaluate_budgets(org.id, db, NOW)  # already tripped: no duplicate firings
    await db.commit()

    assert status.tripped is True
    await db.refresh(budget)
    assert budget.tripped_at == NOW
    firings = (await db.execute(select(AlertFiring).where(AlertFiring.org_id == org.id))).scalars().all()
    assert sorted(f.rule_id for f in firings) == sorted([specific.id, wildcard.id])
    context = next(f.context for f in firings if f.rule_id == specific.id)
    assert context["budget_name"] == "support daily"
    assert context["limit_usd"] == 5.0
    assert context["spent_usd"] == pytest.approx(6.0)
    assert context["resets_at"] == "2026-09-17T00:00:00"


async def test_period_rollover_closes_and_resolves(db, org_and_key):
    org, _ = org_and_key
    budget = await make_budget(db, org.id, limit_usd=5.0)
    rule = AlertRule(org_id=org.id, name="r", type="budget_exceeded", config={"budget_id": "*"}, channel_ids=[])
    db.add_all([rule, snapshot(org.id, 6.0, NOW.replace(hour=9))])
    await db.commit()
    await evaluate_budgets(org.id, db, NOW)
    await db.commit()

    (status,) = await evaluate_budgets(org.id, db, NOW + timedelta(days=1))
    await db.commit()

    assert status.tripped is False
    await db.refresh(budget)
    assert budget.tripped_at is None
    firing = (await db.execute(select(AlertFiring).where(AlertFiring.rule_id == rule.id))).scalar_one()
    assert firing.state == "resolved"


async def test_raising_the_limit_or_disabling_closes(db, org_and_key):
    org, _ = org_and_key
    raised = await make_budget(db, org.id, name="raised", limit_usd=5.0)
    disabled = await make_budget(db, org.id, name="disabled", limit_usd=5.0)
    db.add(snapshot(org.id, 6.0, NOW.replace(hour=9)))
    await db.commit()
    await evaluate_budgets(org.id, db, NOW)
    await db.commit()

    raised.limit_usd = 50.0
    disabled.enabled = False
    await db.commit()
    statuses = {s.budget.name: s for s in await evaluate_budgets(org.id, db, NOW)}
    await db.commit()

    assert statuses["raised"].tripped is False and statuses["disabled"].tripped is False
    await db.refresh(raised)
    await db.refresh(disabled)
    assert raised.tripped_at is None and disabled.tripped_at is None


async def test_budget_exceeded_is_a_valid_alert_rule_type(client):
    resp = await client.post("/v1/alerts/rules", json={
        "name": "budgets", "type": "budget_exceeded", "config": {"budget_id": "*"}, "channel_ids": [],
    })
    assert resp.status_code == 201


async def test_budget_crud_and_validation(client):
    created = await client.post("/v1/budgets", json={"name": "support", "period": "daily", "limit_usd": 25,
                                                      "project": "prod", "agent_name": "support"})
    assert created.status_code == 201
    budget = created.json()
    assert (budget["limit_usd"], budget["spent_usd"], budget["tripped"]) == (25.0, 0.0, False)
    assert budget["resets_at"] > budget["period_start"]

    assert (await client.post("/v1/budgets", json={"name": "x", "period": "hourly", "limit_usd": 1})).status_code == 400
    assert (await client.post("/v1/budgets", json={"name": "x", "period": "daily", "limit_usd": 0})).status_code == 400

    listed = (await client.get("/v1/budgets")).json()["budgets"]
    assert [b["id"] for b in listed] == [budget["id"]]

    patched = await client.patch(f"/v1/budgets/{budget['id']}", json={"limit_usd": 40, "enabled": False})
    assert (patched.json()["limit_usd"], patched.json()["enabled"]) == (40.0, False)
    assert (await client.patch(f"/v1/budgets/{budget['id']}", json={"period": "yearly"})).status_code == 400

    assert (await client.delete(f"/v1/budgets/{budget['id']}")).status_code == 204
    assert (await client.get("/v1/budgets")).json()["budgets"] == []
    assert (await client.delete(f"/v1/budgets/{budget['id']}")).status_code == 404


async def test_status_endpoint_scopes_to_agent(client):
    for body in [
        {"name": "org", "period": "monthly", "limit_usd": 500},
        {"name": "support", "period": "daily", "limit_usd": 20, "agent_name": "support"},
        {"name": "billing", "period": "daily", "limit_usd": 20, "agent_name": "billing"},
        {"name": "staging", "period": "daily", "limit_usd": 20, "project": "staging"},
        {"name": "off", "period": "daily", "limit_usd": 20, "enabled": False},
    ]:
        assert (await client.post("/v1/budgets", json=body)).status_code == 201

    resp = await client.get("/v1/budgets/status", params={"project": "prod", "agent_name": "support"})

    assert sorted(b["name"] for b in resp.json()["budgets"]) == ["org", "support"]


def _events(run_id: str, cost: float) -> bytes:
    now = datetime.utcnow().isoformat()
    base = {"run_id": run_id, "agent_name": "support", "project": "prod", "occurred_at": now}
    events = [
        {**base, "event_id": str(uuid.uuid4()), "event_type": "run_start", "payload": {"model": "claude-opus-5"}},
        {**base, "event_id": str(uuid.uuid4()), "event_type": "turn_complete",
         "payload": {"input_tokens": 1, "output_tokens": 1, "cost_usd": cost}},
    ]
    return gzip.compress("\n".join(json.dumps(e) for e in events).encode())


async def test_ingest_trips_budget_and_patch_closes_it(client, db, org_and_key):
    org, _ = org_and_key
    budget = (await client.post("/v1/budgets", json={"name": "support", "period": "daily",
                                                      "limit_usd": 1.0, "agent_name": "support"})).json()
    rule = (await client.post("/v1/alerts/rules", json={"name": "b", "type": "budget_exceeded",
                                                         "config": {"budget_id": budget["id"]}, "channel_ids": []})).json()

    resp = await client.post("/v1/events", content=_events(str(uuid.uuid4()), 1.25),
                             headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"})
    assert resp.status_code == 202

    status = (await client.get("/v1/budgets/status", params={"project": "prod", "agent_name": "support"})).json()
    assert status["budgets"][0]["tripped"] is True
    assert status["budgets"][0]["spent_usd"] == pytest.approx(1.25)
    firing = (await db.execute(select(AlertFiring).where(AlertFiring.rule_id == rule["id"]))).scalar_one()
    assert firing.state == "firing"

    patched = (await client.patch(f"/v1/budgets/{budget['id']}", json={"limit_usd": 5.0})).json()
    assert patched["tripped"] is False
    await db.refresh(firing)
    assert firing.state == "resolved"


async def test_a_run_longer_than_an_hour_keeps_its_budget_tripped(client):
    run_id, agent = str(uuid.uuid4()), "long-agent"
    await client.post("/v1/budgets", json={"name": "b", "period": "monthly", "limit_usd": 1.0, "agent_name": agent})
    start = make_run_start(run_id, agent=agent)
    start["occurred_at"] = (datetime.utcnow() - timedelta(hours=2)).isoformat()

    await client.post("/v1/events", content=ndjson_body([start, make_turn_complete(run_id, agent=agent, cost_usd=1.25)]),
                      headers=_headers())

    (status,) = (await client.get("/v1/budgets")).json()["budgets"]
    assert (status["spent_usd"], status["tripped"]) == (1.25, True)


@pytest.mark.parametrize("finish", [make_run_complete, make_run_error])
async def test_a_silent_run_counts_until_the_period_resets_and_once_when_it_finishes(client, db, org_and_key, finish):
    org, _ = org_and_key
    run_id, agent = str(uuid.uuid4()), "silent-agent"
    budget = await make_budget(db, org.id, agent_name=agent, limit_usd=1.0)

    async def send(*events):
        resp = await client.post("/v1/events", content=ndjson_body(list(events)), headers=_headers())
        assert resp.json()["accepted"] == len(events)

    async def spent(now):
        status = await budget_status(budget, db, now)
        return status.spent_usd, status.tripped

    await send(make_run_start(run_id, agent=agent), make_turn_complete(run_id, agent=agent, cost_usd=1.25))
    run = (await db.execute(select(ActiveRunCache).where(ActiveRunCache.run_id == run_id))).scalar_one()
    today = period_start("daily", datetime.utcnow())
    run.started_at, run.last_event_at = today - timedelta(hours=1), today  # silent since the period's first moment
    await db.commit()

    reset = today + timedelta(days=1)
    assert await spent(reset - timedelta(seconds=1)) == (1.25, True)
    assert await spent(reset) == (0.0, False)

    finished = finish(run_id, agent=agent)
    finished["occurred_at"] = (today + timedelta(hours=23)).isoformat()
    await send(finished)
    assert await spent(reset - timedelta(seconds=1)) == (1.25, True)


class OvernightRun:
    """A run that spent money yesterday, in a daily budget and in one that also covers yesterday."""

    def __init__(self, client, db, org_id):
        self.client, self.db, self.org_id = client, db, org_id
        self.run_id, self.agent = str(uuid.uuid4()), "overnight-agent"
        self.today = period_start("daily", datetime.utcnow())
        self.last_turn = self.today - timedelta(hours=7)

    async def send(self, *events):
        resp = await self.client.post("/v1/events", content=ndjson_body(list(events)), headers=_headers())
        assert resp.json()["accepted"] == len(events)

    async def turn(self, cost):
        await self.send(make_turn_complete(self.run_id, agent=self.agent, cost_usd=cost))

    async def row(self):
        query = select(ActiveRunCache).where(ActiveRunCache.run_id == self.run_id)
        return (await self.db.execute(query.execution_options(populate_existing=True))).scalar_one()

    async def start_yesterday(self, cost, **row_values):
        self.daily = await make_budget(self.db, self.org_id, agent_name=self.agent, limit_usd=1.0)
        await self.send(make_run_start(self.run_id, agent=self.agent))
        await self.turn(cost)
        row = await self.row()
        row.started_at = row.last_event_at = self.last_turn
        for name, value in row_values.items():
            setattr(row, name, value)
        await self.db.commit()

    async def spent(self):
        """Since today's reset, whether that trips the budget, and since yesterday's reset."""
        today, both = [await budget_status(self.daily, self.db, day) for day in (self.today, self.last_turn)]
        return pytest.approx(today.spent_usd), today.tripped, pytest.approx(both.spent_usd)


@pytest.fixture
def overnight(client, db, org_and_key):
    return OvernightRun(client, db, org_and_key[0].id)


@pytest.mark.parametrize("row_values", [{}, {"last_event_at": None}])  # None: a row release 0.5.2 wrote
async def test_a_run_that_goes_on_after_a_reset_counts_only_its_new_spend(overnight, row_values):
    await overnight.start_yesterday(5.0, **row_values)
    assert await overnight.spent() == (0.0, False, 5.0)
    await overnight.turn(0.01)
    # A crashed run never reports its end: the budget stays like this until the next reset
    assert await overnight.spent() == (0.01, False, 5.01)
    await overnight.turn(0.02)
    assert await overnight.spent() == (0.03, False, 5.03)


@pytest.mark.parametrize("finish", [make_run_complete, make_run_error])
@pytest.mark.parametrize("new_turns", [[], [0.01]])
async def test_a_run_that_ends_after_a_reset_counts_once_on_the_days_it_spent(overnight, finish, new_turns):
    await overnight.start_yesterday(5.0)
    for cost in new_turns:
        await overnight.turn(cost)
    await overnight.send(finish(overnight.run_id, agent=overnight.agent))
    assert await overnight.spent() == (sum(new_turns), False, 5.0 + sum(new_turns))

    # Metrics and cost alerts still see the whole cost when the run ends
    snaps = (await overnight.db.execute(select(AgentMetricSnapshot).where(
        AgentMetricSnapshot.org_id == overnight.org_id).order_by(AgentMetricSnapshot.bucket))).scalars().all()
    assert [(s.runs_total, s.cost_usd) for s in snaps] == [(0, 0.0), (1, pytest.approx(5.0 + sum(new_turns)))]
    since = {"from": overnight.last_turn.isoformat()}
    (series,) = (await overnight.client.get("/v1/metrics/runs", params=since)).json()["series"]
    assert [point["runs_total"] for point in series["data"]] == [1]


async def check_a_finish_dated_yesterday(run: OvernightRun, finish, spent_yesterday: float) -> None:
    """The server receives a turn at 00:01. The client's clock is slow, so it dates the end of the run 23:59."""
    await run.start_yesterday(spent_yesterday)
    await run.turn(1.25)
    row = await run.row()
    row.last_event_at = last_turn = run.today + timedelta(minutes=1)
    await run.db.commit()
    expected = (1.25, True, spent_yesterday + 1.25)
    assert await run.spent() == expected

    finished = finish(run.run_id, agent=run.agent)
    finished["occurred_at"] = (run.today - timedelta(minutes=1)).isoformat()
    for _ in range(2):  # a resent event must not count again
        await run.send(finished)
        assert await run.spent() == expected

    (snap,) = (await run.db.execute(select(AgentMetricSnapshot).where(
        AgentMetricSnapshot.org_id == run.org_id, AgentMetricSnapshot.runs_total > 0))).scalars()
    assert (snap.bucket, snap.runs_total, snap.cost_usd) == (last_turn, 1, spent_yesterday + 1.25)
    # Both ends of the duration are on the client's clock
    assert snap.total_duration_ms == (run.today - timedelta(minutes=1) - run.last_turn) // timedelta(milliseconds=1)


@pytest.mark.parametrize("finish", [make_run_complete, make_run_error])
@pytest.mark.parametrize("spent_yesterday", [0.0, 5.0])
async def test_a_slow_client_clock_does_not_move_spend_to_yesterday(overnight, finish, spent_yesterday):
    await check_a_finish_dated_yesterday(overnight, finish, spent_yesterday)


async def test_a_correction_does_not_push_the_new_periods_spend_below_zero(overnight):
    await overnight.start_yesterday(5.0)
    await overnight.turn(0.01)
    row = await overnight.row()
    row.cost_so_far_usd -= 0.5  # a harness reports less than was estimated yesterday
    await overnight.db.commit()
    assert await overnight.spent() == (0.0, False, 5.0)
    await overnight.send(make_run_complete(overnight.run_id, agent=overnight.agent))
    assert await overnight.spent() == (0.0, False, 5.0)


@pytest.mark.parametrize(("finish", "turns_field"), [(make_run_complete, "total_turns"), (make_run_error, "turn_count")])
async def test_a_run_resumed_after_an_error_adds_its_new_turns(client, db, org_and_key, finish, turns_field):
    org, _ = org_and_key
    run_id, agent = str(uuid.uuid4()), "resumed-agent"
    await client.post("/v1/budgets", json={"name": "b", "period": "monthly", "limit_usd": 3.5,
                                           "project": "test", "agent_name": agent})

    async def spent_after(*events):
        for _ in range(2):  # a resent batch must not count again
            resp = await client.post("/v1/events", content=ndjson_body(list(events)), headers=_headers())
            assert resp.json()["accepted"] == len(events)
        (status,) = (await client.get("/v1/budgets")).json()["budgets"]
        return status["spent_usd"], status["tripped"]

    assert await spent_after(make_run_start(run_id, agent=agent), make_turn_complete(run_id, agent=agent, cost_usd=1.0),
                             make_run_error(run_id, agent=agent)) == (1.0, False)
    # Resumed: turns arrive without a new run_start
    assert await spent_after(make_turn_complete(run_id, agent=agent, cost_usd=2.0)) == (3.0, False)
    assert await spent_after(make_turn_complete(run_id, agent=agent, cost_usd=4.0)) == (7.0, True)
    assert await spent_after(finish(run_id, agent=agent, **{turns_field: 3})) == (7.0, True)

    assert (await db.execute(select(ActiveRunCache).where(ActiveRunCache.org_id == org.id))).first() is None
    snaps = (await db.execute(select(AgentMetricSnapshot).where(AgentMetricSnapshot.org_id == org.id))).scalars().all()
    assert {(s.project, s.agent_name, s.model) for s in snaps} == {("test", agent, "claude-sonnet-4-6")}
    assert sum(s.cost_usd for s in snaps) == pytest.approx(7.0)
    assert sum(s.total_turns for s in snaps) == 3  # the SDK reports the whole run's turns each time


@pytest.mark.parametrize("rule_enabled", [True, False])
async def test_delete_resolves_active_alerts(client, db, rule_enabled):
    budget = (await client.post("/v1/budgets", json={"name": "b", "period": "daily", "limit_usd": 0.5,
                                                      "agent_name": "support"})).json()
    rule = (await client.post("/v1/alerts/rules", json={"name": "r", "type": "budget_exceeded",
                                                         "config": {"budget_id": budget["id"]}, "channel_ids": []})).json()
    await client.post("/v1/events", content=_events(str(uuid.uuid4()), 1.0),
                      headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"})
    await client.patch(f"/v1/alerts/rules/{rule['id']}", json={"enabled": rule_enabled})

    await client.delete(f"/v1/budgets/{budget['id']}")

    firing = (await db.execute(select(AlertFiring).where(AlertFiring.rule_id == rule["id"]))).scalar_one()
    assert firing.state == "resolved"


async def test_budgets_require_auth():
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
        assert (await anon.get("/v1/budgets")).status_code == 401


IMPOSSIBLE = [
    *(("cost_usd", cost) for cost in ("Infinity", "-Infinity", "NaN", "1e999", '"inf"')),
    *((field, count) for field in ("input_tokens", "output_tokens") for count in ("-1", str(MAX_CALL_TOKENS + 1))),
]


@pytest.mark.parametrize("field, value, reconciliation", [
    *((field, value, flag) for field, value in IMPOSSIBLE for flag in (None, True)),
    *(("cost_usd", "-1.0", flag) for flag in (None, False, "true", 1)),  # only a correction may be negative
])
async def test_a_turn_with_an_impossible_number_is_skipped(client, field, value, reconciliation):
    await client.post("/v1/budgets", json={"name": "b", "period": "monthly", "limit_usd": 5.0})
    run_id, agent = str(uuid.uuid4()), "odd-number-agent"
    good, bad = (make_turn_complete(run_id, agent=agent, **{"cost_usd": 1.5, field: n}) for n in (3, -12345))
    if reconciliation is not None:
        bad["payload"]["reconciliation"] = reconciliation
    events = make_run_start(run_id, agent=agent), bad, good, make_run_complete(run_id, agent=agent)
    lines = "\n".join(json.dumps(e) for e in events)
    resp = await client.post("/v1/events", content=lines.replace("-12345", value).encode())
    assert (resp.status_code, resp.json()["accepted"]) == (202, 3)

    summary = (await client.get("/v1/metrics/summary")).json()
    expected = {"cost_usd": 1.5, "input_tokens": 100, "output_tokens": 50, field: 3}
    assert {name: summary[f"total_{name}"] for name in expected} == expected
    (budget,) = (await client.get("/v1/budgets")).json()["budgets"]
    assert (budget["spent_usd"], budget["tripped"]) == (expected["cost_usd"], False)


@pytest.mark.parametrize("correction, corrected", [(-1.0, 0.5), (-4.0, 0.0)])
async def test_a_negative_correction_lowers_only_its_own_run(client, correction, corrected):
    await client.post("/v1/budgets", json={"name": "b", "period": "monthly", "limit_usd": 3.0})
    other, run_id = str(uuid.uuid4()), str(uuid.uuid4())
    fix = make_turn_complete(run_id, input_tokens=0, output_tokens=0, cost_usd=correction)
    fix["payload"]["reconciliation"] = True  # as RunRecorder.complete sends it

    async def spent_after(*events):
        resp = await client.post("/v1/events", content=ndjson_body(list(events)), headers=_headers())
        assert resp.json()["accepted"] == len(events)
        (budget,) = (await client.get("/v1/budgets")).json()["budgets"]
        return budget["spent_usd"], budget["tripped"]

    assert await spent_after(make_run_start(other), make_turn_complete(other, cost_usd=2.0),
                             make_run_start(run_id), make_turn_complete(run_id, cost_usd=1.5)) == (3.5, True)
    assert await spent_after(fix) == (2.0 + corrected, False)
    assert await spent_after(fix) == (2.0 + corrected, False)  # a resent event does not count again
    assert await spent_after(make_run_complete(run_id), make_run_complete(other)) == (2.0 + corrected, False)
    assert (await client.get("/v1/metrics/summary")).json()["total_cost_usd"] == 2.0 + corrected
