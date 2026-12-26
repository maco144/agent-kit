"""Integration tests for the fleet dashboard metrics API."""

from __future__ import annotations

import gzip
import json
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import ActiveRunCache, AgentMetricSnapshot, CircuitBreakerEvent, CloudEventLog


# ---------------------------------------------------------------------------
# Helpers — reuse the NDJSON encoding from test_ingest.py pattern
# ---------------------------------------------------------------------------


def ndjson_body(events: list[dict]) -> bytes:
    ndjson = "\n".join(json.dumps(e) for e in events).encode()
    return gzip.compress(ndjson)


def _headers() -> dict[str, str]:
    return {"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"}


def make_run_start(run_id: str, model: str = "claude-sonnet-4-6", agent: str = "test-agent") -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "run_start",
        "run_id": run_id,
        "agent_name": agent,
        "project": "test",
        "occurred_at": datetime.utcnow().isoformat(),
        "payload": {"model": model, "prompt_hash": "abc123"},
    }


def make_turn_complete(run_id: str, agent: str = "test-agent", input_tokens: int = 100,
                       output_tokens: int = 50, cost_usd: float = 0.005) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "turn_complete",
        "run_id": run_id,
        "agent_name": agent,
        "project": "test",
        "occurred_at": datetime.utcnow().isoformat(),
        "payload": {
            "turn_index": 0,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": cost_usd,
            "duration_ms": 1200,
            "tool_names": [],
        },
    }


def make_run_complete(run_id: str, agent: str = "test-agent", total_turns: int = 1,
                      total_cost_usd: float = 0.005) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "run_complete",
        "run_id": run_id,
        "agent_name": agent,
        "project": "test",
        "occurred_at": datetime.utcnow().isoformat(),
        "payload": {
            "total_cost_usd": total_cost_usd,
            "total_tokens": 150,
            "total_turns": total_turns,
            "audit_root_hash": "0" * 64,
        },
    }


def make_run_error(run_id: str, agent: str = "test-agent", turn_count: int = 1) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "run_error",
        "run_id": run_id,
        "agent_name": agent,
        "project": "test",
        "occurred_at": datetime.utcnow().isoformat(),
        "payload": {
            "error_type": "ProviderError",
            "error_message": "rate limit exceeded",
            "turn_count": turn_count,
        },
    }


def make_circuit_state_change(run_id: str, prev: str, new: str, agent: str = "test-agent") -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "circuit_state_change",
        "run_id": run_id,
        "agent_name": agent,
        "project": "test",
        "occurred_at": datetime.utcnow().isoformat(),
        "payload": {
            "resource": "anthropic",
            "prev_state": prev,
            "new_state": new,
            "failure_count": 5,
        },
    }


# ---------------------------------------------------------------------------
# Pipeline unit tests — verify DB state after ingest
# ---------------------------------------------------------------------------


async def test_redelivered_batches_count_once(client, db, org_and_key):
    """The SDK resends a batch when the response is lost, even mid-run."""
    run_id = str(uuid.uuid4())
    agent = "resent-agent"
    first = [make_run_start(run_id, agent=agent), make_turn_complete(run_id, agent=agent, cost_usd=1.0)]
    for events in (first, [make_run_complete(run_id, agent=agent)]):
        for _ in range(2):
            resp = await client.post("/v1/events", content=ndjson_body(events), headers=_headers())
            assert resp.json()["accepted"] == len(events)

    snaps = await db.execute(select(AgentMetricSnapshot).where(AgentMetricSnapshot.org_id == org_and_key[0].id))
    assert [(s.runs_total, s.cost_usd) for s in snaps.scalars()] == [(1, 1.0)]


INF, NAN = float("inf"), float("nan")


async def _snapshots_after(client, db, org, *events) -> list[AgentMetricSnapshot]:
    resp = await client.post("/v1/events", content=ndjson_body(list(events)), headers=_headers())
    assert resp.json()["accepted"] == len(events)
    return list((await db.execute(select(AgentMetricSnapshot).where(AgentMetricSnapshot.org_id == org.id))).scalars())


@pytest.mark.parametrize("odd", [None, "3", [3], True, 2.5, -1, 2**31, 1e300, INF, -INF, NAN], ids=str)
async def test_a_complete_run_with_an_unusable_turn_count_uses_the_turns_received(client, db, org_and_key, odd):
    run_id = str(uuid.uuid4())
    (snap,) = await _snapshots_after(client, db, org_and_key[0], make_run_start(run_id), make_turn_complete(run_id),
                                     make_turn_complete(run_id), make_run_complete(run_id, total_turns=odd))
    assert (snap.runs_total, snap.runs_success, snap.total_turns) == (1, 1, 2)


async def test_an_unusable_turn_count_after_a_resume_adds_only_the_new_turns(client, db, org_and_key):
    run_id = str(uuid.uuid4())
    snaps = await _snapshots_after(
        client, db, org_and_key[0], make_run_start(run_id), make_turn_complete(run_id), make_turn_complete(run_id),
        make_run_error(run_id, turn_count=2), make_turn_complete(run_id), make_run_complete(run_id, total_turns="3"))
    assert (sum(s.runs_total for s in snaps), sum(s.total_turns for s in snaps)) == (2, 3)


async def test_a_resumed_run_that_fails_before_a_new_turn_counts_under_its_own_agent(client, db, org_and_key):
    run_id, agent = str(uuid.uuid4()), "resumed-agent"
    snaps = await _snapshots_after(client, db, org_and_key[0], make_run_start(run_id, agent=agent),
                                   make_run_error(run_id, agent=agent), make_run_error(run_id, agent=agent, turn_count=2))
    assert {(s.project, s.agent_name) for s in snaps} == {("test", agent)}
    assert (sum(s.runs_total for s in snaps), sum(s.runs_error for s in snaps)) == (2, 2)


@pytest.mark.parametrize("odd", ["3", [3], True, 2.5, 2**31, 1e300, INF], ids=str)
async def test_a_failed_run_with_an_unusable_turn_count_counts_no_turns(client, db, org_and_key, odd):
    run_id = str(uuid.uuid4())
    (snap,) = await _snapshots_after(client, db, org_and_key[0], make_run_start(run_id), make_turn_complete(run_id),
                                     make_run_error(run_id, turn_count=odd))
    assert (snap.runs_total, snap.runs_error, snap.total_turns) == (1, 1, 0)


@pytest.mark.parametrize("odd", ["3", 2.5, -1, 2**31, INF], ids=str)
async def test_an_unusable_turn_count_logged_earlier_is_ignored(client, db, org_and_key, odd):
    org, run_id = org_and_key[0], str(uuid.uuid4())
    earlier = make_run_error(run_id, turn_count=odd)
    db.add(CloudEventLog(**{**earlier, "org_id": org.id, "occurred_at": datetime.utcnow()}))
    await db.commit()
    (snap,) = await _snapshots_after(client, db, org, make_run_complete(run_id, total_turns=3))
    assert (snap.runs_total, snap.total_turns) == (1, 3)


async def test_a_null_project_and_agent_name_are_read_as_missing(client, db, org_and_key):
    run_id = str(uuid.uuid4())
    events = [make_run_start(run_id), make_turn_complete(run_id), make_circuit_state_change(run_id, "closed", "open"),
              make_run_complete(run_id)]
    (snap,) = await _snapshots_after(client, db, org_and_key[0],
                                     *({**e, "project": None, "agent_name": None} for e in events))
    assert (snap.project, snap.agent_name, snap.runs_total, snap.total_turns) == ("default", "", 1, 1)
    logged = (await db.execute(select(CloudEventLog).where(CloudEventLog.run_id == run_id))).scalars()
    assert [(e.project, e.agent_name) for e in logged] == [("default", "")] * len(events)


async def test_numbers_that_are_not_finite_are_logged_as_null(client, db, org_and_key):
    run_id = str(uuid.uuid4())
    error = make_run_error(run_id)
    error["payload"].update(error_message="Infinity", details={"rates": [1.5, NAN, INF, -INF]})
    await _snapshots_after(client, db, org_and_key[0], error)
    logged = (await db.execute(select(CloudEventLog).where(CloudEventLog.run_id == run_id))).scalar_one()
    assert logged.payload == {**error["payload"], "details": {"rates": [1.5, None, None, None]}}


async def test_an_open_breaker_with_an_infinite_failure_count_is_recorded(client, db, org_and_key):
    event = make_circuit_state_change(str(uuid.uuid4()), "closed", "open")
    event["payload"]["failure_count"] = INF
    await _snapshots_after(client, db, org_and_key[0], event)
    breaker = (await db.execute(
        select(CircuitBreakerEvent).where(CircuitBreakerEvent.org_id == org_and_key[0].id))).scalar_one()
    assert (breaker.new_state, breaker.failure_count) == ("open", 0)


async def test_event_ids_used_by_another_org_still_count(client, db, org_and_key):
    run_id = str(uuid.uuid4())
    events = [make_run_start(run_id, agent="shared-ids"), make_run_complete(run_id, agent="shared-ids")]
    db.add_all(CloudEventLog(event_id=e["event_id"], org_id="another-org", run_id="other", agent_name="", project="",
                             event_type=e["event_type"], occurred_at=datetime.utcnow()) for e in events)
    await db.commit()
    await client.post("/v1/events", content=ndjson_body(events), headers=_headers())

    snaps = await db.execute(select(AgentMetricSnapshot).where(AgentMetricSnapshot.org_id == org_and_key[0].id))
    assert [s.runs_total for s in snaps.scalars()] == [1]


@pytest.mark.asyncio
async def test_run_start_creates_active_run_cache(client, db):
    run_id = str(uuid.uuid4())
    await client.post("/v1/events", content=ndjson_body([make_run_start(run_id)]), headers=_headers())

    result = await db.execute(select(ActiveRunCache).where(ActiveRunCache.run_id == run_id))
    cache = result.scalar_one_or_none()
    assert cache is not None
    assert cache.model == "claude-sonnet-4-6"
    assert cache.turns_so_far == 0
    assert cache.cost_so_far_usd == 0.0


@pytest.mark.asyncio
async def test_turn_complete_updates_active_run_cache(client, db):
    run_id = str(uuid.uuid4())
    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_run_start(run_id),
            make_turn_complete(run_id, input_tokens=200, output_tokens=80, cost_usd=0.01),
        ]),
        headers=_headers(),
    )

    result = await db.execute(select(ActiveRunCache).where(ActiveRunCache.run_id == run_id))
    cache = result.scalar_one_or_none()
    assert cache is not None
    assert cache.turns_so_far == 1
    assert cache.input_tokens == 200
    assert cache.output_tokens == 80
    assert abs(cache.cost_so_far_usd - 0.01) < 1e-9


@pytest.mark.asyncio
async def test_run_complete_creates_snapshot_and_removes_cache(client, db, org_and_key):
    run_id = str(uuid.uuid4())
    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_run_start(run_id),
            make_turn_complete(run_id, input_tokens=100, output_tokens=50, cost_usd=0.005),
            make_run_complete(run_id, total_turns=1, total_cost_usd=0.005),
        ]),
        headers=_headers(),
    )

    # ActiveRunCache should be gone
    cache_result = await db.execute(select(ActiveRunCache).where(ActiveRunCache.run_id == run_id))
    assert cache_result.scalar_one_or_none() is None

    # AgentMetricSnapshot should exist
    snap_result = await db.execute(
        select(AgentMetricSnapshot).where(AgentMetricSnapshot.agent_name == "test-agent",
                                          AgentMetricSnapshot.org_id == org_and_key[0].id)
    )
    snap = snap_result.scalar_one_or_none()
    assert snap is not None
    assert snap.runs_total == 1
    assert snap.runs_success == 1
    assert snap.runs_error == 0
    assert snap.input_tokens == 100
    assert snap.output_tokens == 50
    assert snap.total_turns == 1


@pytest.mark.asyncio
async def test_run_error_creates_snapshot_with_error_count(client, db):
    run_id = str(uuid.uuid4())
    agent = f"error-agent-{uuid.uuid4().hex[:6]}"
    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_run_start(run_id, agent=agent),
            make_run_error(run_id, agent=agent, turn_count=2),
        ]),
        headers=_headers(),
    )

    snap_result = await db.execute(
        select(AgentMetricSnapshot).where(AgentMetricSnapshot.agent_name == agent)
    )
    snap = snap_result.scalar_one_or_none()
    assert snap is not None
    assert snap.runs_error == 1
    assert snap.runs_success == 0
    assert snap.total_turns == 2


@pytest.mark.asyncio
async def test_circuit_state_change_creates_event(client, db):
    run_id = str(uuid.uuid4())
    agent = f"cb-agent-{uuid.uuid4().hex[:6]}"
    await client.post(
        "/v1/events",
        content=ndjson_body([make_circuit_state_change(run_id, "closed", "open", agent=agent)]),
        headers=_headers(),
    )

    result = await db.execute(
        select(CircuitBreakerEvent).where(CircuitBreakerEvent.agent_name == agent)
    )
    ev = result.scalar_one_or_none()
    assert ev is not None
    assert ev.prev_state == "closed"
    assert ev.new_state == "open"
    assert ev.failure_count == 5
    assert ev.resource == "anthropic"


# ---------------------------------------------------------------------------
# API endpoint tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_summary_empty(client):
    resp = await client.get("/v1/metrics/summary")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_runs"] == 0
    assert data["active_runs"] == 0
    assert data["agents_count"] == 0


@pytest.mark.asyncio
async def test_summary_with_data(client, db):
    agent = f"summary-agent-{uuid.uuid4().hex[:6]}"
    run_id = str(uuid.uuid4())
    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_run_start(run_id, agent=agent),
            make_turn_complete(run_id, agent=agent, input_tokens=500, output_tokens=200, cost_usd=0.02),
            make_run_complete(run_id, agent=agent, total_turns=1),
        ]),
        headers=_headers(),
    )

    resp = await client.get("/v1/metrics/summary")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_runs"] >= 1
    assert data["total_input_tokens"] >= 500
    assert data["total_cost_usd"] >= 0.0


@pytest.mark.asyncio
async def test_active_runs_shows_in_progress(client, db):
    agent = f"active-agent-{uuid.uuid4().hex[:6]}"
    run_id = str(uuid.uuid4())

    # Only run_start — no run_complete, so it stays in active cache
    await client.post(
        "/v1/events",
        content=ndjson_body([make_run_start(run_id, agent=agent)]),
        headers=_headers(),
    )

    resp = await client.get("/v1/metrics/active")
    assert resp.status_code == 200
    data = resp.json()
    run_ids = [r["run_id"] for r in data["active_runs"]]
    assert run_id in run_ids
    assert data["count"] >= 1

    # Find our specific run
    our_run = next(r for r in data["active_runs"] if r["run_id"] == run_id)
    assert our_run["agent_name"] == agent
    assert our_run["model"] == "claude-sonnet-4-6"
    assert our_run["elapsed_ms"] >= 0


@pytest.mark.asyncio
async def test_active_runs_removed_after_complete(client, db):
    agent = f"complete-agent-{uuid.uuid4().hex[:6]}"
    run_id = str(uuid.uuid4())

    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_run_start(run_id, agent=agent),
            make_run_complete(run_id, agent=agent),
        ]),
        headers=_headers(),
    )

    resp = await client.get("/v1/metrics/active")
    data = resp.json()
    run_ids = [r["run_id"] for r in data["active_runs"]]
    assert run_id not in run_ids


@pytest.mark.asyncio
async def test_active_runs_are_those_with_a_turn_or_a_start_in_the_last_hour(client, db, org_and_key):
    org, _ = org_and_key
    now = datetime.utcnow()
    minute_ago, two_hours_ago = now - timedelta(minutes=1), now - timedelta(hours=2)
    db.add_all([
        ActiveRunCache(run_id=run_id, org_id=org.id, project="test", agent_name="a",
                       started_at=started_at, last_event_at=last_event_at)
        for run_id, started_at, last_event_at in [
            ("long-with-recent-turn", two_hours_ago, minute_ago),
            ("just-started", minute_ago, None),
            ("silent-since-start", two_hours_ago, None),
            ("silent-since-turn", now - timedelta(hours=3), two_hours_ago),
        ]
    ])
    await db.commit()

    live = (await client.get("/v1/metrics/active")).json()
    assert {r["run_id"] for r in live["active_runs"]} == {"long-with-recent-turn", "just-started"}
    assert (await client.get("/v1/metrics/summary")).json()["active_runs"] == 2
    assert (await client.get("/v1/support/context")).json()["metrics"]["active_runs"] == 2


async def test_summary_counts_the_active_runs_the_live_view_lists_for_the_same_filters(client, db, org_and_key):
    org, _ = org_and_key
    db.add_all([
        ActiveRunCache(run_id=run_id, org_id=org.id, project=project, agent_name=agent_name,
                       started_at=datetime.utcnow())
        for run_id, project, agent_name in [
            ("prod-billing-1", "prod", "billing"),
            ("prod-billing-2", "prod", "billing"),
            ("prod-search", "prod", "search"),
            ("staging-billing", "staging", "billing"),
        ]
    ])
    await db.commit()

    for params, expected in [
        ({}, 4),
        ({"project": "prod"}, 3),
        ({"agent_name": "billing"}, 3),
        ({"project": "prod", "agent_name": "billing"}, 2),
        ({"project": "none"}, 0),
    ]:
        summary = (await client.get("/v1/metrics/summary", params=params)).json()
        live = (await client.get("/v1/metrics/active", params=params)).json()
        assert (summary["active_runs"], live["count"]) == (expected, expected), params


@pytest.mark.asyncio
async def test_cost_endpoint_returns_series(client, db):
    agent = f"cost-agent-{uuid.uuid4().hex[:6]}"
    run_id = str(uuid.uuid4())
    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_run_start(run_id, agent=agent),
            make_turn_complete(run_id, agent=agent, cost_usd=0.03),
            make_run_complete(run_id, agent=agent),
        ]),
        headers=_headers(),
    )

    resp = await client.get("/v1/metrics/cost")
    assert resp.status_code == 200
    data = resp.json()
    assert "series" in data
    assert "resolution" in data
    assert "group_by" in data
    # Our agent's series should appear
    labels = [s["label"] for s in data["series"]]
    assert agent in labels


@pytest.mark.asyncio
async def test_runs_endpoint_returns_series(client, db):
    agent = f"runs-agent-{uuid.uuid4().hex[:6]}"
    run_id = str(uuid.uuid4())
    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_run_start(run_id, agent=agent),
            make_run_complete(run_id, agent=agent, total_turns=3),
        ]),
        headers=_headers(),
    )

    resp = await client.get("/v1/metrics/runs")
    assert resp.status_code == 200
    data = resp.json()
    assert "series" in data
    labels = [s["label"] for s in data["series"]]
    assert agent in labels
    series = next(s for s in data["series"] if s["label"] == agent)
    assert len(series["data"]) >= 1
    assert series["data"][0]["runs_total"] == 1
    assert series["data"][0]["avg_turns"] == 3.0


@pytest.mark.asyncio
async def test_agents_endpoint_with_cb_state(client, db):
    agent = f"fleet-agent-{uuid.uuid4().hex[:6]}"
    run_id = str(uuid.uuid4())
    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_run_start(run_id, agent=agent),
            make_run_complete(run_id, agent=agent),
            make_circuit_state_change(run_id, "closed", "open", agent=agent),
        ]),
        headers=_headers(),
    )

    resp = await client.get("/v1/metrics/agents")
    assert resp.status_code == 200
    data = resp.json()
    agents_list = data["agents"]
    our = next((a for a in agents_list if a["agent_name"] == agent), None)
    assert our is not None
    assert our["runs_total"] == 1
    assert our["circuit_breaker_state"] == "open"


@pytest.mark.parametrize(("transitions", "expected"), [
    ([("staging", "anthropic", "open")], {"prod": "closed", "staging": "open"}),
    ([("prod", "anthropic", "open"), ("staging", "anthropic", "open"), ("staging", "anthropic", "closed")],
     {"prod": "open", "staging": "closed"}),
    ([("prod", "anthropic", "open"), ("prod", "openai", "open"), ("prod", "openai", "closed")],
     {"prod": "open", "staging": "closed"}),
    ([("prod", "anthropic", "open"), ("prod", "openai", "half_open")], {"prod": "open", "staging": "closed"}),
    ([("prod", "anthropic", "half_open"), ("prod", "openai", "closed")], {"prod": "half_open", "staging": "closed"}),
    ([("prod", "anthropic", "open"), ("prod", "openai", "open"), ("prod", "openai", "closed"),
      ("prod", "anthropic", "closed")], {"prod": "closed", "staging": "closed"}),
    ([("prod", "anthropic", "OPEN"), ("prod", "openai", "closed")], {"prod": "OPEN", "staging": "closed"}),
], ids=["opened-in-staging-only", "closed-in-staging-only", "open-beats-later-closed", "open-beats-later-half-open",
        "half-open-beats-later-closed", "closed-when-all-are", "unknown-beats-closed"])
async def test_agents_endpoint_shows_the_worst_breaker_state_per_project(
    client, db, org_and_key, transitions, expected
):
    org_id, now = org_and_key[0].id, datetime.utcnow()
    db.add_all(AgentMetricSnapshot(org_id=org_id, project=project, agent_name="billing", model="m",
                                   bucket=now - timedelta(minutes=5), runs_total=1) for project in expected)
    db.add_all(CircuitBreakerEvent(org_id=org_id, project=project, agent_name="billing", resource=resource,
                                   prev_state="closed" if state == "open" else "open", new_state=state,
                                   occurred_at=now - timedelta(minutes=4 - i))
               for i, (project, resource, state) in enumerate(transitions))
    await db.commit()

    for params, projects in [({}, ["prod", "staging"]), ({"project": "prod"}, ["prod"]),
                             ({"project": "staging"}, ["staging"])]:
        agents = (await client.get("/v1/metrics/agents", params=params)).json()["agents"]
        assert {a["project"]: a["circuit_breaker_state"] for a in agents} == {p: expected[p] for p in projects}, params


@pytest.mark.asyncio
async def test_circuit_breaker_endpoint(client, db):
    agent = f"cb-hist-agent-{uuid.uuid4().hex[:6]}"
    run_id = str(uuid.uuid4())
    await client.post(
        "/v1/events",
        content=ndjson_body([
            make_circuit_state_change(run_id, "closed", "open", agent=agent),
            make_circuit_state_change(run_id, "open", "half_open", agent=agent),
            make_circuit_state_change(run_id, "half_open", "closed", agent=agent),
        ]),
        headers=_headers(),
    )

    resp = await client.get("/v1/metrics/circuit-breaker")
    assert resp.status_code == 200
    data = resp.json()
    our = next((a for a in data["agents"] if a["agent_name"] == agent), None)
    assert our is not None
    assert our["current_state"] == "closed"
    assert len(our["events"]) == 3
    # The open→half_open transition should have duration_open_ms set
    open_event = next(e for e in our["events"] if e["new_state"] == "open")
    assert open_event["duration_open_ms"] is not None
    assert open_event["duration_open_ms"] >= 0


@pytest.mark.asyncio
async def test_metrics_require_auth():
    from httpx import ASGITransport, AsyncClient
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
        resp = await anon.get("/v1/metrics/summary")
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_snapshot_accumulates_multiple_runs(client, db):
    """Two runs completing in the same minute bucket should sum their metrics."""
    agent = f"multi-run-{uuid.uuid4().hex[:6]}"
    for _ in range(3):
        run_id = str(uuid.uuid4())
        await client.post(
            "/v1/events",
            content=ndjson_body([
                make_run_start(run_id, agent=agent),
                make_turn_complete(run_id, agent=agent, input_tokens=100, output_tokens=50, cost_usd=0.01),
                make_run_complete(run_id, agent=agent, total_turns=1),
            ]),
            headers=_headers(),
        )

    snap_result = await db.execute(
        select(AgentMetricSnapshot).where(AgentMetricSnapshot.agent_name == agent)
    )
    snaps = list(snap_result.scalars().all())
    total_runs = sum(s.runs_total for s in snaps)
    assert total_runs == 3
    total_tokens = sum(s.input_tokens for s in snaps)
    assert total_tokens == 300


@pytest.mark.asyncio
@pytest.mark.parametrize(("age", "expected"), [(timedelta(days=6), "open"), (timedelta(days=7, minutes=1), "closed")])
async def test_agents_endpoint_ignores_a_breaker_without_events_for_7_days(client, db, org_and_key, age, expected):
    org_id, now = org_and_key[0].id, datetime.utcnow()
    db.add(AgentMetricSnapshot(org_id=org_id, project="prod", agent_name="billing", model="m",
                               bucket=now - timedelta(minutes=5), runs_total=1))
    db.add(CircuitBreakerEvent(org_id=org_id, project="prod", agent_name="billing", resource="anthropic",
                               prev_state="closed", new_state="open", occurred_at=now - age))
    await db.commit()

    agents = (await client.get("/v1/metrics/agents")).json()["agents"]
    assert [a["circuit_breaker_state"] for a in agents] == [expected]


@pytest.mark.asyncio
async def test_circuit_breaker_endpoint_gives_one_row_per_project(client, db, org_and_key):
    org_id, now = org_and_key[0].id, datetime.utcnow()
    db.add_all(CircuitBreakerEvent(org_id=org_id, project=project, agent_name="billing", resource=resource,
                                   prev_state="open" if state == "closed" else "closed", new_state=state,
                                   occurred_at=now - timedelta(minutes=5 - i))
               for i, (project, resource, state) in enumerate([
                   ("prod", "anthropic", "open"), ("staging", "anthropic", "open"), ("staging", "anthropic", "closed"),
                   ("prod", "openai", "open"), ("prod", "openai", "closed"),
               ]))
    await db.commit()

    rows = (await client.get("/v1/metrics/circuit-breaker")).json()["agents"]
    assert [(r["project"], r["resource"], r["current_state"], len(r["events"])) for r in rows] == [
        ("prod", "anthropic", "open", 1), ("prod", "openai", "closed", 2), ("staging", "anthropic", "closed", 2),
    ]
    rows = (await client.get("/v1/metrics/circuit-breaker", params={"project": "staging"})).json()["agents"]
    assert [(r["project"], r["current_state"]) for r in rows] == [("staging", "closed")]
