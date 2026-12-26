"""Integration tests for the alerting API and evaluator pipeline."""

from __future__ import annotations

import gzip
import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from app.alerting.evaluator import (
    evaluate_all_rules,
    fire_audit_integrity_failure,
)
from app.models import AlertChannel, AlertFiring, AlertRule, AgentMetricSnapshot


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def ndjson_body(events: list[dict]) -> bytes:
    return gzip.compress("\n".join(json.dumps(e) for e in events).encode())


def _ingest_headers() -> dict:
    return {"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"}


def _cb_event(run_id: str, prev: str, new: str, agent: str = "test-agent", project: str = "prod") -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "circuit_state_change",
        "run_id": run_id,
        "agent_name": agent,
        "project": project,
        "occurred_at": datetime.utcnow().isoformat(),
        "payload": {"resource": "anthropic", "prev_state": prev, "new_state": new, "failure_count": 5},
    }


async def _make_channel(client, ch_type: str = "email", name: str | None = None) -> dict:
    config: dict = {}
    if ch_type == "email":
        config = {"to": ["ops@example.com"]}
    elif ch_type == "webhook":
        config = {"url": "https://hook.example.com/agentkit"}
    resp = await client.post(
        "/v1/alerts/channels",
        json={"name": name or f"{ch_type}-channel", "type": ch_type, "config": config},
    )
    assert resp.status_code == 201
    return resp.json()


async def _make_rule(client, rule_type: str, channel_ids: list[str],
                     config: dict | None = None, agent: str = "*") -> dict:
    body = {
        "name": f"rule-{rule_type}-{uuid.uuid4().hex[:4]}",
        "type": rule_type,
        "config": config or {"agent_name": agent},
        "channel_ids": channel_ids,
    }
    resp = await client.post("/v1/alerts/rules", json=body)
    assert resp.status_code == 201
    return resp.json()


# ---------------------------------------------------------------------------
# Channel CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_email_channel(client):
    """Email channel always returns test_sent=True (log-only, no HTTP)."""
    resp = await client.post(
        "/v1/alerts/channels",
        json={"name": "ops email", "type": "email", "config": {"to": ["ops@example.com"]}},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["test_sent"] is True
    assert data["channel"]["type"] == "email"


@pytest.mark.asyncio
async def test_list_channels(client):
    await _make_channel(client, "email", "ch1")
    await _make_channel(client, "email", "ch2")
    resp = await client.get("/v1/alerts/channels")
    assert resp.status_code == 200
    assert len(resp.json()["channels"]) >= 2


@pytest.mark.asyncio
async def test_delete_channel(client, db):
    result = await _make_channel(client, "email")
    ch_id = result["channel"]["id"]

    resp = await client.delete(f"/v1/alerts/channels/{ch_id}")
    assert resp.status_code == 204

    row = await db.execute(select(AlertChannel).where(AlertChannel.id == ch_id))
    assert row.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_create_channel_invalid_type(client):
    resp = await client.post(
        "/v1/alerts/channels",
        json={"name": "bad", "type": "sms", "config": {}},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Rule CRUD
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_and_list_rule(client):
    ch = await _make_channel(client, "email")
    ch_id = ch["channel"]["id"]

    rule = await _make_rule(client, "circuit_breaker_open", [ch_id], agent="billing-assistant")
    assert rule["type"] == "circuit_breaker_open"
    assert rule["enabled"] is True
    assert ch_id in rule["channel_ids"]

    resp = await client.get("/v1/alerts/rules")
    ids = [r["id"] for r in resp.json()["rules"]]
    assert rule["id"] in ids


@pytest.mark.asyncio
async def test_update_rule(client):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "error_rate", [ch["channel"]["id"]],
                            config={"agent_name": "*", "threshold_pct": 10.0, "window_minutes": 15, "min_runs": 5})

    resp = await client.patch(
        f"/v1/alerts/rules/{rule['id']}",
        json={"enabled": False},
    )
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False


@pytest.mark.asyncio
async def test_mute_rule(client):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "cost_anomaly", [ch["channel"]["id"]],
                            config={"agent_name": "*", "threshold_usd": 1.0, "window_minutes": 60, "mode": "absolute"})

    muted_until = (datetime.utcnow() + timedelta(hours=2)).isoformat()
    resp = await client.patch(
        f"/v1/alerts/rules/{rule['id']}",
        json={"muted_until": muted_until},
    )
    assert resp.status_code == 200
    assert resp.json()["muted_until"] is not None


@pytest.mark.asyncio
async def test_a_mute_with_an_offset_ends_at_that_time_in_utc(client, db):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])

    resp = await client.patch(f"/v1/alerts/rules/{rule['id']}", json={"muted_until": "2030-01-01T20:00:00-05:00"})
    assert resp.status_code == 200
    row = (await db.execute(select(AlertRule).where(AlertRule.id == rule["id"]))).scalar_one()
    await db.refresh(row)
    assert row.muted_until == datetime(2030, 1, 2, 1, 0)


@pytest.mark.asyncio
async def test_the_firing_date_filter_converts_an_offset_to_utc(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])
    db.add(AlertFiring(rule_id=rule["id"], org_id=org.id, state="firing",
                       fired_at=datetime(2030, 1, 2, 0, 30), context={}))  # 19:30 at -05:00
    await db.commit()

    for params, count in [({"from": "2030-01-01T19:00:00-05:00"}, 1), ({"from": "2030-01-01T20:00:00-05:00"}, 0),
                          ({"to": "2030-01-01T19:00:00-05:00"}, 0), ({"to": "2030-01-01T20:00:00-05:00"}, 1)]:
        resp = await client.get("/v1/alerts/firing", params=params)
        assert resp.status_code == 200
        assert len(resp.json()["firings"]) == count, params


@pytest.mark.asyncio
async def test_delete_rule_cascades_firings(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])

    # Manually create a firing
    rule_row = (await db.execute(select(AlertRule).where(AlertRule.id == rule["id"]))).scalar_one()
    firing = AlertFiring(rule_id=rule_row.id, org_id=org.id, state="firing",
                         fired_at=datetime.utcnow(), context={})
    db.add(firing)
    await db.commit()

    resp = await client.delete(f"/v1/alerts/rules/{rule['id']}")
    assert resp.status_code == 204

    row = await db.execute(select(AlertRule).where(AlertRule.id == rule["id"]))
    assert row.scalar_one_or_none() is None


@pytest.mark.asyncio
async def test_create_rule_invalid_type(client):
    resp = await client.post(
        "/v1/alerts/rules",
        json={"name": "bad", "type": "unknown_type", "config": {}, "channel_ids": []},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Evaluator — circuit_breaker_open (event-driven via ingest)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cb_open_fires_alert(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    agent = f"cb-fire-{uuid.uuid4().hex[:6]}"
    await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]],
                     config={"agent_name": agent})

    run_id = str(uuid.uuid4())
    await client.post(
        "/v1/events",
        content=ndjson_body([_cb_event(run_id, "closed", "open", agent=agent)]),
        headers=_ingest_headers(),
    )

    # Verify AlertFiring was created
    rules_result = await db.execute(
        select(AlertRule).where(AlertRule.config["agent_name"].as_string() == agent)
    )
    rule = rules_result.scalar_one_or_none()
    assert rule is not None

    firing_result = await db.execute(
        select(AlertFiring).where(
            AlertFiring.rule_id == rule.id,
            AlertFiring.state == "firing",
        )
    )
    firing = firing_result.scalar_one_or_none()
    assert firing is not None
    assert firing.context["agent_name"] == agent
    assert firing.context["resource"] == "anthropic"


@pytest.mark.asyncio
async def test_cb_open_deduplication(client, db, org_and_key):
    """Two consecutive CB open events create only one firing."""
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    agent = f"cb-dedup-{uuid.uuid4().hex[:6]}"
    rule_resp = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]],
                                 config={"agent_name": agent})

    for _ in range(2):
        run_id = str(uuid.uuid4())
        await client.post(
            "/v1/events",
            content=ndjson_body([_cb_event(run_id, "closed", "open", agent=agent)]),
            headers=_ingest_headers(),
        )

    firings_result = await db.execute(
        select(AlertFiring).where(
            AlertFiring.rule_id == rule_resp["id"],
            AlertFiring.state == "firing",
        )
    )
    firings = list(firings_result.scalars().all())
    assert len(firings) == 1  # not 2


@pytest.mark.asyncio
async def test_cb_close_resolves_alert(client, db, org_and_key):
    """CB close event resolves every active firing of that breaker."""
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    agent = f"cb-resolve-{uuid.uuid4().hex[:6]}"
    rule_resp = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]],
                                 config={"agent_name": agent})

    run_id = str(uuid.uuid4())
    # Fire
    await client.post(
        "/v1/events",
        content=ndjson_body([_cb_event(run_id, "closed", "open", agent=agent)]),
        headers=_ingest_headers(),
    )
    # A second active firing of the same breaker, as two requests at the same moment can leave
    [first] = await _firings(db, rule_resp["id"])
    db.add(AlertFiring(rule_id=rule_resp["id"], org_id=org.id, context=first.context))
    await db.commit()
    # Resolve
    await client.post(
        "/v1/events",
        content=ndjson_body([_cb_event(run_id, "open", "closed", agent=agent)]),
        headers=_ingest_headers(),
    )

    assert [f.state for f in await _firings(db, rule_resp["id"])] == ["resolved", "resolved"]


async def test_cb_close_in_another_project_keeps_alert(client, db):
    """Only a breaker that closes in the rule's own project resolves its alert."""
    ch = await _make_channel(client, "email")
    agent = f"cb-project-{uuid.uuid4().hex[:6]}"
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]],
                            config={"agent_name": agent, "project": "prod"})

    for prev, new, project, expected in [
        ("closed", "open", "prod", "firing"),
        ("open", "closed", "staging", "firing"),
        ("open", "closed", "", "firing"),
        ("open", "closed", "prod", "resolved"),
    ]:
        await client.post(
            "/v1/events",
            content=ndjson_body([_cb_event(str(uuid.uuid4()), prev, new, agent=agent, project=project)]),
            headers=_ingest_headers(),
        )
        states = await db.execute(select(AlertFiring.state).where(AlertFiring.rule_id == rule["id"]))
        assert list(states.scalars()) == [expected], f"{new} in project {project!r}"


@pytest.mark.asyncio
async def test_muted_rule_sends_nothing(client, db, org_and_key):
    """A muted rule records its alert and holds the message back."""
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    agent = f"cb-muted-{uuid.uuid4().hex[:6]}"
    rule_resp = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]],
                                 config={"agent_name": agent})

    # Mute it
    muted_until = (datetime.utcnow() + timedelta(hours=1)).isoformat()
    await client.patch(
        f"/v1/alerts/rules/{rule_resp['id']}",
        json={"muted_until": muted_until},
    )

    run_id = str(uuid.uuid4())
    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        await client.post(
            "/v1/events",
            content=ndjson_body([_cb_event(run_id, "closed", "open", agent=agent)]),
            headers=_ingest_headers(),
        )

    send.assert_not_awaited()
    [firing] = await _firings(db, rule_resp["id"])
    assert (firing.state, firing.held_event, firing.notifications_sent) == ("firing", "alert.firing", 0)


# ---------------------------------------------------------------------------
# Evaluator — cost_anomaly (polled)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cost_anomaly_fires_when_threshold_exceeded(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    agent = f"cost-alert-{uuid.uuid4().hex[:6]}"
    rule_resp = await _make_rule(
        client, "cost_anomaly", [ch["channel"]["id"]],
        config={"agent_name": agent, "mode": "absolute", "threshold_usd": 0.01, "window_minutes": 60},
    )

    # Seed a metric snapshot above threshold
    snap = AgentMetricSnapshot(
        org_id=org.id, project="test", agent_name=agent, model="claude-sonnet-4-6",
        bucket=datetime.utcnow().replace(second=0, microsecond=0),
        runs_total=5, runs_success=5, runs_error=0,
        input_tokens=1000, output_tokens=500, cost_usd=5.0,
        total_turns=10, total_duration_ms=5000,
    )
    db.add(snap)
    await db.commit()

    await evaluate_all_rules(db)
    await db.commit()

    firings_result = await db.execute(
        select(AlertFiring).where(AlertFiring.rule_id == rule_resp["id"], AlertFiring.state == "firing")
    )
    firing = firings_result.scalar_one_or_none()
    assert firing is not None
    assert firing.context["cost_usd_in_window"] >= 5.0


@pytest.mark.asyncio
async def test_cost_anomaly_no_fire_below_threshold(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    agent = f"cost-ok-{uuid.uuid4().hex[:6]}"
    rule_resp = await _make_rule(
        client, "cost_anomaly", [ch["channel"]["id"]],
        config={"agent_name": agent, "mode": "absolute", "threshold_usd": 100.0, "window_minutes": 60},
    )

    snap = AgentMetricSnapshot(
        org_id=org.id, project="test", agent_name=agent, model="claude-sonnet-4-6",
        bucket=datetime.utcnow().replace(second=0, microsecond=0),
        runs_total=1, runs_success=1, runs_error=0,
        input_tokens=100, output_tokens=50, cost_usd=0.005,
        total_turns=1, total_duration_ms=1000,
    )
    db.add(snap)
    await db.commit()

    await evaluate_all_rules(db)
    await db.commit()

    firings_result = await db.execute(
        select(AlertFiring).where(AlertFiring.rule_id == rule_resp["id"])
    )
    assert firings_result.scalar_one_or_none() is None


# ---------------------------------------------------------------------------
# Evaluator — error_rate (polled)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_error_rate_fires(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    agent = f"err-rate-{uuid.uuid4().hex[:6]}"
    rule_resp = await _make_rule(
        client, "error_rate", [ch["channel"]["id"]],
        config={"agent_name": agent, "threshold_pct": 10.0, "window_minutes": 15, "min_runs": 3},
    )

    # 8/10 runs failed = 80% error rate
    snap = AgentMetricSnapshot(
        org_id=org.id, project="test", agent_name=agent, model="claude-sonnet-4-6",
        bucket=datetime.utcnow().replace(second=0, microsecond=0),
        runs_total=10, runs_success=2, runs_error=8,
        input_tokens=1000, output_tokens=500, cost_usd=0.1,
        total_turns=10, total_duration_ms=5000,
    )
    db.add(snap)
    await db.commit()

    await evaluate_all_rules(db)
    await db.commit()

    firings_result = await db.execute(
        select(AlertFiring).where(AlertFiring.rule_id == rule_resp["id"], AlertFiring.state == "firing")
    )
    firing = firings_result.scalar_one_or_none()
    assert firing is not None
    assert firing.context["error_rate_pct"] == 80.0


@pytest.mark.asyncio
async def test_error_rate_min_runs_guard(client, db, org_and_key):
    """Does not fire when total runs < min_runs even if error rate is high."""
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    agent = f"err-min-{uuid.uuid4().hex[:6]}"
    rule_resp = await _make_rule(
        client, "error_rate", [ch["channel"]["id"]],
        config={"agent_name": agent, "threshold_pct": 10.0, "window_minutes": 15, "min_runs": 10},
    )

    snap = AgentMetricSnapshot(
        org_id=org.id, project="test", agent_name=agent, model="claude-sonnet-4-6",
        bucket=datetime.utcnow().replace(second=0, microsecond=0),
        runs_total=2, runs_success=0, runs_error=2,  # only 2 runs, need 10
        input_tokens=100, output_tokens=50, cost_usd=0.01,
        total_turns=2, total_duration_ms=1000,
    )
    db.add(snap)
    await db.commit()

    await evaluate_all_rules(db)
    await db.commit()

    firings_result = await db.execute(
        select(AlertFiring).where(AlertFiring.rule_id == rule_resp["id"])
    )
    assert firings_result.scalar_one_or_none() is None


# ---------------------------------------------------------------------------
# Firing lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ack_firing(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    rule_resp = await _make_rule(
        client, "audit_integrity_failure", [ch["channel"]["id"]],
        config={"agent_name": "*", "project": "*"},
    )

    # Create firing directly
    rule_row = (await db.execute(select(AlertRule).where(AlertRule.id == rule_resp["id"]))).scalar_one()
    firing = AlertFiring(rule_id=rule_row.id, org_id=org.id, state="firing",
                         fired_at=datetime.utcnow(), context={"run_id": "abc"})
    db.add(firing)
    await db.commit()

    resp = await client.post(
        f"/v1/alerts/firing/{firing.id}/ack",
        json={"comment": "Investigated — test run, not a real failure"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["state"] == "acked"
    assert "ack_comment" in data["context"]


async def _firings(db, rule_id: str) -> list[AlertFiring]:
    """All firings of a rule, oldest first, as stored."""
    result = await db.execute(
        select(AlertFiring).where(AlertFiring.rule_id == rule_id).order_by(AlertFiring.fired_at)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def _polled_rule(client, db, org, rule_type: str) -> tuple[dict, AgentMetricSnapshot]:
    """A polled rule and a snapshot that meets its condition. Zero the snapshot's numbers to clear it."""
    ch = await _make_channel(client, "email")
    agent = f"ack-{uuid.uuid4().hex[:6]}"
    rule = await _make_rule(client, rule_type, [ch["channel"]["id"]],
                            config={"agent_name": agent, "threshold_usd": 1.0, "threshold_pct": 10.0, "min_runs": 3})
    snap = AgentMetricSnapshot(
        org_id=org.id, project="test", agent_name=agent, model="claude-sonnet-4-6",
        bucket=datetime.utcnow().replace(second=0, microsecond=0),
        runs_total=10, runs_success=2, runs_error=8, cost_usd=5.0,
    )
    db.add(snap)
    await db.commit()
    return rule, snap


async def _cycle(db, rule: dict) -> list[dict]:
    """Run the evaluator and return the payloads it sent for this rule."""
    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        await evaluate_all_rules(db)
        await db.commit()
    return [c.args[2] for c in send.await_args_list if c.args[2]["rule_name"] == rule["name"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_type", ["cost_anomaly", "error_rate"])
async def test_acked_alert_does_not_repeat_until_it_resolves(client, db, org_and_key, rule_type):
    rule, snap = await _polled_rule(client, db, org_and_key[0], rule_type)
    payloads: list[dict] = []

    async def cycle() -> list[str]:
        nonlocal payloads
        payloads = await _cycle(db, rule)
        return [p["event"] for p in payloads]

    assert await cycle() == ["alert.firing"]
    [firing] = await _firings(db, rule["id"])
    resp = await client.post(f"/v1/alerts/firing/{firing.id}/ack", json={"comment": "On it"})
    assert resp.status_code == 200

    # The condition still holds: no repeat
    assert await cycle() == []
    assert [f.state for f in await _firings(db, rule["id"])] == ["acked"]

    # It clears: the acked firing resolves, once
    snap.cost_usd, snap.runs_error = 0.0, 0
    await db.commit()
    assert await cycle() == ["alert.resolved"]
    assert "ack_comment" not in payloads[0]["context"]  # the team's note stays on the server
    assert await cycle() == []
    [firing] = await _firings(db, rule["id"])
    assert firing.state == "resolved"
    assert firing.resolved_at is not None and firing.acked_at is not None

    # It is met again: a new alert
    snap.cost_usd, snap.runs_error = 5.0, 8
    await db.commit()
    assert await cycle() == ["alert.firing"]
    assert [f.state for f in await _firings(db, rule["id"])] == ["resolved", "firing"]


@pytest.mark.parametrize("rule_type", ["cost_anomaly", "error_rate"])
@pytest.mark.parametrize(("steps", "sent_after_mute", "states"), [
    # The alert was sent before the mute
    ("met mute unmute", [], ["firing"]),
    ("met mute clear unmute", [("alert.resolved", 0)], ["resolved"]),
    ("met mute clear met unmute", [("alert.resolved", 0), ("alert.firing", 1)], ["resolved", "firing"]),
    ("met mute ack clear met unmute", [("alert.resolved", 0), ("alert.firing", 1)], ["resolved", "firing"]),
    ("met mute clear met clear unmute", [("alert.resolved", 0)], ["resolved", "resolved"]),
    # The problem began during the mute
    ("clear mute met unmute", [("alert.firing", 0)], ["firing"]),
    ("clear mute met clear unmute", [], ["resolved"]),
    ("clear mute met ack unmute", [], ["acked"]),
    ("clear mute met ack unmute clear", [], ["resolved"]),
])
async def test_muted_rule_records_and_sends_what_is_left_after_the_mute(
    client, db, org_and_key, rule_type, steps, sent_after_mute, states
):
    rule, snap = await _polled_rule(client, db, org_and_key[0], rule_type)
    before, _, during_and_after = steps.partition(" mute")

    async def step(name: str) -> list[dict]:
        if name in ("met", "clear"):
            snap.cost_usd, snap.runs_error = (5.0, 8) if name == "met" else (0.0, 0)
        elif name == "ack":
            newest = (await _firings(db, rule["id"]))[-1]
            assert (await client.post(f"/v1/alerts/firing/{newest.id}/ack", json={})).status_code == 200
        else:
            await _mute(db, rule, 1 if name == "mute" else -1)
        await db.commit()
        # Twice: the second check must not repeat anything
        return await _cycle(db, rule) + await _cycle(db, rule)

    assert [p["event"] for p in await step(before)] == (["alert.firing"] if before == "met" else [])
    during, _, after = f"mute{during_and_after}".partition(" unmute")
    for name in during.split():
        assert await step(name) == [], name

    sent = [p for name in ["unmute", *after.split()] for p in await step(name)]
    firings = await _firings(db, rule["id"])
    assert [f.state for f in firings] == states
    assert [(p["event"], p["alert_id"]) for p in sent] == [(event, firings[i].id) for event, i in sent_after_mute]


async def _mute(db, rule: dict, hours: int) -> None:
    (await db.get(AlertRule, rule["id"])).muted_until = datetime.utcnow() + timedelta(hours=hours)
    await db.commit()


async def test_alert_after_a_mute_shows_the_current_numbers(client, db, org_and_key):
    rule, snap = await _polled_rule(client, db, org_and_key[0], "cost_anomaly")
    await _mute(db, rule, 1)
    assert await _cycle(db, rule) == []

    snap.cost_usd = 500.0
    await _mute(db, rule, -1)
    [sent] = await _cycle(db, rule)
    assert sent["context"]["cost_usd_in_window"] == 500.0


async def test_failed_alert_after_a_mute_does_not_repeat_the_resolved_message(client, db, org_and_key):
    rule, snap = await _polled_rule(client, db, org_and_key[0], "cost_anomaly")
    assert [p["event"] for p in await _cycle(db, rule)] == ["alert.firing"]
    await _mute(db, rule, 1)
    for cost in (0.0, 5.0):  # it clears and comes back
        snap.cost_usd = cost
        await db.commit()
        assert await _cycle(db, rule) == []

    await _mute(db, rule, -1)
    with patch("app.alerting.evaluator._eval_cost_anomaly", side_effect=RuntimeError("database error")):
        assert [p["event"] for p in await _cycle(db, rule)] == ["alert.resolved"]
    assert [p["event"] for p in await _cycle(db, rule)] == ["alert.firing"]


@pytest.mark.asyncio
async def test_old_acked_firings_do_not_block_a_new_alert(client, db, org_and_key):
    """Earlier versions left acked firings unresolved next to the repeats they sent."""
    org, _ = org_and_key
    rule, _ = await _polled_rule(client, db, org, "cost_anomaly")
    now = datetime.utcnow()
    for hours, state in ((3, "acked"), (2, "acked"), (1, "resolved")):
        at = now - timedelta(hours=hours)
        db.add(AlertFiring(rule_id=rule["id"], org_id=org.id, state=state, fired_at=at,
                           resolved_at=at if state == "resolved" else None, context={}))
    await db.commit()

    await evaluate_all_rules(db)
    await db.commit()

    assert [f.state for f in await _firings(db, rule["id"])] == ["acked", "acked", "resolved", "firing"]


@pytest.mark.asyncio
@pytest.mark.parametrize("rule_type", ["cost_anomaly", "error_rate"])
async def test_config_change_resolves_the_old_alert(client, db, org_and_key, rule_type):
    org, _ = org_and_key
    rule, snap_a = await _polled_rule(client, db, org, rule_type)
    _, snap_b = await _polled_rule(client, db, org, rule_type)  # another agent that is over the threshold
    url, config = f"/v1/alerts/rules/{rule['id']}", rule["config"]

    async def patch_rule(body: dict, status: int = 200) -> list[tuple[str, str]]:
        """Update the rule and return the notifications that sent."""
        with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
            assert (await client.patch(url, json=body)).status_code == status
        return [(c.args[1], c.args[2]["agent_name"]) for c in send.await_args_list]

    async def states() -> list[tuple[str, str]]:
        await evaluate_all_rules(db)
        await db.commit()
        return [(f.state, f.context["agent_name"]) for f in await _firings(db, rule["id"])]

    a, b = snap_a.agent_name, snap_b.agent_name
    assert await states() == [("firing", a)]
    [firing] = await _firings(db, rule["id"])
    assert (await client.post(f"/v1/alerts/firing/{firing.id}/ack", json={})).status_code == 200

    # Same config, or a refused update: the ack stays
    assert await patch_rule({"name": rule["name"], "config": config}) == []
    assert await patch_rule({"config": {**config, "agent_name": b}, "channel_ids": ["missing"]}, 404) == []
    assert await states() == [("acked", a)]

    # Another agent: the old alert resolves under its own name, and the new one goes out
    assert await patch_rule({"config": {**config, "agent_name": b}}) == [("alert.resolved", a)]
    db.expire_all()
    assert await states() == [("resolved", a), ("firing", b)]


@pytest.mark.asyncio
async def test_config_change_of_a_muted_rule_is_sent_after_the_mute(client, db, org_and_key):
    rule, _ = await _polled_rule(client, db, org_and_key[0], "cost_anomaly")
    await evaluate_all_rules(db)
    await db.commit()
    url = f"/v1/alerts/rules/{rule['id']}"
    muted_until = (datetime.utcnow() + timedelta(hours=1)).isoformat()
    assert (await client.patch(url, json={"muted_until": muted_until})).status_code == 200

    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        resp = await client.patch(url, json={"config": {**rule["config"], "threshold_usd": 2.0}})

    assert resp.status_code == 200
    send.assert_not_awaited()
    assert [f.state for f in await _firings(db, rule["id"])] == ["resolved"]

    # The agent is still over the new threshold: first the old alert is resolved, then the new one goes out
    await _mute(db, rule, -1)
    assert [p["event"] for p in await _cycle(db, rule)] == ["alert.resolved", "alert.firing"]
    assert await _cycle(db, rule) == []


async def _breaker_event(client, breaker: dict, prev: str, new: str) -> None:
    event = _cb_event(str(uuid.uuid4()), prev, new, breaker["agent_name"], breaker["project"])
    event["payload"]["resource"] = breaker["resource"]
    resp = await client.post("/v1/events", content=ndjson_body([event]), headers=_ingest_headers())
    assert resp.status_code == 202


async def _breaker_opens(client, breaker: dict) -> None:
    await _breaker_event(client, breaker, "closed", "open")


async def _breaker_closes(client, breaker: dict) -> None:
    await _breaker_event(client, breaker, "half_open", "closed")


BREAKER = {"agent_name": "billing", "project": "prod", "resource": "anthropic"}
OTHER_BREAKERS = [{"project": "staging"}, {"agent_name": "support"}, {"resource": "openai"}]


@pytest.mark.parametrize("change", OTHER_BREAKERS)
async def test_each_breaker_of_a_rule_has_its_own_alert(client, db, change):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])
    other = {**BREAKER, **change}

    async def states() -> list[str]:
        return [f.state for f in await _firings(db, rule["id"])]

    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        await _breaker_opens(client, BREAKER)
        await _breaker_opens(client, other)
        await _breaker_event(client, BREAKER, "half_open", "open")  # a failed recovery is not a new alert
        assert await states() == ["firing", "firing"]
        await _breaker_closes(client, BREAKER)
        assert await states() == ["resolved", "firing"]
        await _breaker_opens(client, BREAKER)  # the other breaker's alert does not hold this one back
        await _breaker_closes(client, other)
        assert await states() == ["resolved", "resolved", "firing"]

    first, second, third = [f.id for f in await _firings(db, rule["id"])]
    assert [(c.args[1].removeprefix("alert."), c.args[2]["alert_id"]) for c in send.await_args_list] == [
        ("firing", first), ("firing", second), ("resolved", first), ("firing", third), ("resolved", second)]


async def _run_ends(client, breaker: dict, event_type: str, payload: dict) -> None:
    event = {
        "event_id": str(uuid.uuid4()), "event_type": event_type, "run_id": str(uuid.uuid4()),
        "agent_name": breaker["agent_name"], "project": breaker["project"],
        "occurred_at": datetime.utcnow().isoformat(), "payload": payload,
    }
    resp = await client.post("/v1/events", content=ndjson_body([event]), headers=_ingest_headers())
    assert resp.status_code == 202


@pytest.mark.parametrize("event_type, payload, closes", [
    ("run_complete", {"total_turns": 1, "provider": "anthropic"}, True),
    ("run_complete", {"total_turns": 1, "provider": "openai"}, False),  # another provider's breaker
    ("run_complete", {"total_turns": 1}, False),  # older SDKs and the Claude Agent SDK adapter
    ("run_complete", {"total_turns": 1, "provider": ["anthropic"]}, False),
    ("run_error", {"turn_count": 1, "provider": "anthropic"}, False),
])
async def test_a_completed_run_closes_the_alert_of_its_providers_breaker(client, db, event_type, payload, closes):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])
    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        await _breaker_opens(client, BREAKER)  # the run that opened it ended without a closed transition
        await _breaker_opens(client, {**BREAKER, "agent_name": "support"})
        await _run_ends(client, BREAKER, event_type, payload)
    assert [f.state for f in await _firings(db, rule["id"])] == ["resolved" if closes else "firing", "firing"]
    assert [c.args[1] for c in send.await_args_list][2:] == (["alert.resolved"] if closes else [])


async def _outgoing(sends: list, monkeypatch) -> list[str]:
    """The Slack fields, email subject and PagerDuty title of each send, one text per message."""
    from app.alerting import dispatch

    texts = []
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    for _, event, payload in sends:
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as post, \
                patch("app.alerting.dispatch._smtp_send") as smtp:
            await dispatch._send_slack({"webhook_url": "https://slack.example.com"}, event, payload)
            await dispatch._send_pagerduty({"routing_key": "key"}, event, payload)
            await dispatch._send_email({"to": "ops@example.com"}, event, payload)
        slack, pagerduty = (c.kwargs["json"] for c in post.call_args_list)
        texts.append(" ".join(f["text"] for f in slack["attachments"][0]["blocks"][1]["fields"]))
        texts.append(smtp.call_args.args[1]["Subject"])
        if event == "alert.firing":  # "resolved" has no title: PagerDuty finds the incident by its dedup_key
            texts.append(pagerduty["payload"]["summary"])
    return texts


@pytest.mark.parametrize("muted", [False, True])
async def test_breaker_messages_name_their_own_breaker(client, db, monkeypatch, muted):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])
    other = {"agent_name": "support", "project": "staging", "resource": "openai"}
    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        for breaker in (BREAKER, other):
            await _breaker_opens(client, breaker)
        if muted:  # then the worker sends "resolved"
            await _mute(db, rule, 1)
        await _breaker_closes(client, other)
        if muted:
            await _mute(db, rule, -1)
            await evaluate_all_rules(db)

    sends = [c.args for c in send.await_args_list]
    assert [(event, p["agent_name"], p["project"]) for _, event, p in sends] == [
        ("alert.firing", "billing", "prod"),
        ("alert.firing", "support", "staging"),
        ("alert.resolved", "support", "staging"),
    ]
    name = rule["name"]
    assert await _outgoing(sends, monkeypatch) == [
        "*Type:* `circuit_breaker_open` *Agent:* `billing` *Project:* `prod` *Resource:* `anthropic`",
        f"[agent-kit] ALERT: circuit_breaker_open — {name} (billing / prod / anthropic)",
        f"[agent-kit] {name} — circuit_breaker_open (billing / prod / anthropic)",
        "*Type:* `circuit_breaker_open` *Agent:* `support` *Project:* `staging` *Resource:* `openai`",
        f"[agent-kit] ALERT: circuit_breaker_open — {name} (support / staging / openai)",
        f"[agent-kit] {name} — circuit_breaker_open (support / staging / openai)",
        "*Type:* `circuit_breaker_open` *Agent:* `support` *Project:* `staging` *Resource:* `openai`",
        f"[agent-kit] RESOLVED: circuit_breaker_open — {name} (support / staging / openai)",
    ]


async def test_other_messages_still_name_what_the_rule_covers(client, db, org_and_key, monkeypatch):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "audit_integrity_failure", [ch["channel"]["id"]])
    messages = await fire_audit_integrity_failure(org_and_key[0].id, "billing", "prod", "run-1", db)
    await db.commit()

    sends = [(None, m.event, m.payload) for m in messages if m.payload["rule_name"] == rule["name"]]
    assert await _outgoing(sends, monkeypatch) == [
        "*Type:* `audit_integrity_failure` *Agent:* `*` *Project:* `*`",
        f"[agent-kit] ALERT: audit_integrity_failure — {rule['name']} (*)",
        f"[agent-kit] {rule['name']} — audit_integrity_failure",
    ]


async def test_odd_breaker_names_do_not_break_a_message(monkeypatch):
    payload = {**_EMAIL_PAYLOAD, "agent_name": "R&D\nbot", "project": "`<!channel>`"}
    slack, subject, _ = await _outgoing([(None, "alert.firing", payload)], monkeypatch)
    assert "`R&amp;D bot`" in slack
    assert "`'&lt;!channel&gt;'`" in slack
    assert "(R&D bot / `<!channel>` / anthropic)" in subject


async def test_a_rule_name_cannot_mention_a_slack_channel():
    from app.alerting.dispatch import _send_slack

    payload = {**_EMAIL_PAYLOAD, "rule_name": "R&D <!channel>"}
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as post:
        await _send_slack({"webhook_url": "https://slack.example.com"}, "alert.firing", payload)
    heading = post.call_args.kwargs["json"]["attachments"][0]["blocks"][0]["text"]["text"]
    assert heading == "*[agent-kit] ALERT: R&amp;D &lt;!channel&gt;*"


async def test_a_breaker_without_an_agent_name_is_shown_as_unnamed(monkeypatch):
    from app.alerting.dispatch import _email_body

    payload = {**_EMAIL_PAYLOAD, "agent_name": ""}  # the SDK's default
    slack, subject, title = await _outgoing([(None, "alert.firing", payload)], monkeypatch)
    assert "*Agent:* `unnamed`" in slack
    assert "(unnamed / production / anthropic)" in subject
    assert "(unnamed / production / anthropic)" in title
    assert "Agent:   unnamed\n" in _email_body("alert.firing", payload)


@pytest.mark.parametrize(("steps", "expected", "states"), [
    # The alert was sent before the mute
    ("opens mute unmute", [], ["firing"]),
    ("opens mute closes unmute", [("unmute", "resolved", 0)], ["resolved"]),
    ("opens mute closes opens unmute", [("unmute", "resolved", 0), ("unmute", "firing", 1)], ["resolved", "firing"]),
    # The breaker opened during the mute
    ("mute opens unmute", [("unmute", "firing", 0)], ["firing"]),
    ("mute opens unmute closes", [("unmute", "firing", 0), ("closes", "resolved", 0)], ["resolved"]),
    ("mute opens closes unmute", [], ["resolved"]),
    ("mute opens ack unmute", [], ["acked"]),
    # Acknowledged: "resolved" still goes out, once, and a new alert is not blocked
    ("opens ack closes", [("closes", "resolved", 0)], ["resolved"]),
    ("opens ack closes closes opens", [("closes", "resolved", 0), ("opens", "firing", 1)], ["resolved", "firing"]),
    ("opens ack opens", [("opens", "firing", 1)], ["acked", "firing"]),
    ("opens ack opens closes", [("opens", "firing", 1), ("closes", "resolved", 1), ("closes", "resolved", 0)],
     ["resolved", "resolved"]),
    ("opens ack mute closes unmute", [("unmute", "resolved", 0)], ["resolved"]),
    ("opens mute ack closes opens unmute",
     [("unmute", "resolved", 0), ("unmute", "firing", 1)], ["resolved", "firing"]),
    ("mute opens ack closes unmute", [], ["resolved"]),
    ("mute opens ack unmute closes", [], ["resolved"]),
    ("opens ack disable closes enable", [("enable", "resolved", 0)], ["resolved"]),
    ("opens ack disable closes opens enable opens", [("opens", "firing", 1)], ["acked", "firing"]),
    ("opens mute closes opens ack disable opens unmute enable", [("enable", "resolved", 0)], ["resolved", "acked"]),
    # A disabled rule: what is open still closes, but nothing new opens
    ("opens disable enable", [], ["firing"]),
    ("opens disable closes enable", [("enable", "resolved", 0)], ["resolved"]),
    ("opens disable closes enable opens", [("enable", "resolved", 0), ("opens", "firing", 1)], ["resolved", "firing"]),
    ("opens disable closes opens enable", [], ["firing"]),
    ("opens disable closes opens enable closes", [("closes", "resolved", 0)], ["resolved"]),
    ("opens mute closes opens disable opens unmute enable",
     [("enable", "resolved", 0), ("enable", "firing", 1)], ["resolved", "firing"]),
    ("disable opens enable", [], []),
    ("mute opens disable unmute enable", [("enable", "firing", 0)], ["firing"]),
    ("mute opens disable closes unmute enable", [], ["resolved"]),
])
async def test_muted_or_disabled_breaker_rule_sends_what_is_left_afterwards(client, db, steps, expected, states):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])
    if steps.startswith("opens"):
        expected = [("opens", "firing", 0), *expected]
    sent = []
    for step in steps.split():
        with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
            if step in ("opens", "closes"):
                await (_breaker_opens if step == "opens" else _breaker_closes)(client, BREAKER)
            elif step == "ack":
                newest = (await _firings(db, rule["id"]))[-1]
                assert (await client.post(f"/v1/alerts/firing/{newest.id}/ack", json={})).status_code == 200
            elif step in ("mute", "unmute"):
                await _mute(db, rule, 1 if step == "mute" else -1)
            else:
                resp = await client.patch(f"/v1/alerts/rules/{rule['id']}", json={"enabled": step == "enable"})
                assert resp.status_code == 200
        payloads = [c.args[2] for c in send.await_args_list]
        # Twice: the second check must not repeat anything
        for payload in payloads + await _cycle(db, rule) + await _cycle(db, rule):
            sent.append((step, payload["event"].removeprefix("alert."), payload["alert_id"]))

    firings = await _firings(db, rule["id"])
    assert [f.state for f in firings] == states
    assert sent == [(step, event, firings[i].id) for step, event, i in expected]


@pytest.mark.parametrize("change", OTHER_BREAKERS)
async def test_a_muted_rule_keeps_its_breakers_apart(client, db, change):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])
    other = {**BREAKER, **change}
    await _breaker_opens(client, BREAKER)
    await _mute(db, rule, 1)
    await _breaker_opens(client, other)
    await _breaker_closes(client, BREAKER)
    assert await _cycle(db, rule) == []

    await _mute(db, rule, -1)
    first, second = await _firings(db, rule["id"])
    assert (first.state, second.state) == ("resolved", "firing")
    assert [(p["event"], p["alert_id"]) for p in await _cycle(db, rule)] == [
        ("alert.resolved", first.id), ("alert.firing", second.id)]
    assert await _cycle(db, rule) == []


async def test_an_alert_from_before_the_upgrade_closes_with_its_own_breaker(client, db, org_and_key):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])
    db.add(AlertFiring(rule_id=rule["id"], org_id=org_and_key[0].id, context={
        **BREAKER, "failure_count": 5, "occurred_at": "2026-12-01T00:00:00"}))  # as every version stored it
    await db.commit()

    for change in OTHER_BREAKERS:
        await _breaker_closes(client, {**BREAKER, **change})
        assert [f.state for f in await _firings(db, rule["id"])] == ["firing"]
    await _breaker_closes(client, BREAKER)
    assert [f.state for f in await _firings(db, rule["id"])] == ["resolved"]


@pytest.mark.parametrize("config", [{"agent_name": "billing"}, {}])
async def test_an_alert_stored_without_its_breaker_names_is_still_sent(monkeypatch, config):
    from app.alerting import dispatch

    rule = AlertRule(id="r-1", name="billing CB", type="circuit_breaker_open", config=config)
    firing = AlertFiring(id="f-1", rule_id="r-1", context={"failure_count": 5})  # as stored before PR #42
    payload = dispatch._build_payload(rule, firing, "alert.resolved")
    agent = config.get("agent_name", "*")
    assert (payload["agent_name"], payload["project"]) == (agent, "*")

    sends = [(None, event, {**payload, "event": event}) for event in ("alert.firing", "alert.resolved")]
    assert await _outgoing(sends, monkeypatch) == [
        f"*Type:* `circuit_breaker_open` *Agent:* `{agent}` *Project:* `*` *Resource:* `unknown`",
        f"[agent-kit] ALERT: circuit_breaker_open — billing CB ({agent} / * / unknown)",
        f"[agent-kit] billing CB — circuit_breaker_open ({agent} / * / unknown)",
        f"*Type:* `circuit_breaker_open` *Agent:* `{agent}` *Project:* `*` *Resource:* `unknown`",
        f"[agent-kit] RESOLVED: circuit_breaker_open — billing CB ({agent} / * / unknown)",
    ]
    with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as post:
        await dispatch._send_webhook({"url": "https://hooks.example.com"}, "alert.resolved", payload)
    assert json.loads(post.call_args.kwargs["content"])["agent_name"] == agent


@pytest.mark.parametrize("muted", [False, True])
async def test_config_change_resolves_the_alerts_of_all_breakers(client, db, muted):
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])
    for change in ({}, *OTHER_BREAKERS):
        await _breaker_opens(client, {**BREAKER, **change})
    firings = await _firings(db, rule["id"])
    resolved = sorted(("alert.resolved", f.id) for f in firings)
    assert len(resolved) == 4
    assert (await client.post(f"/v1/alerts/firing/{firings[0].id}/ack", json={})).status_code == 200  # it resolves too
    if muted:
        await _mute(db, rule, 1)

    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        resp = await client.patch(f"/v1/alerts/rules/{rule['id']}", json={"config": {"agent_name": "new"}})
    assert resp.status_code == 200
    assert [f.state for f in await _firings(db, rule["id"])] == ["resolved"] * 4
    payloads = [c.args[2] for c in send.await_args_list]
    if muted:
        assert payloads == []
        await _mute(db, rule, -1)
        payloads = await _cycle(db, rule)
    assert sorted((p["event"], p["alert_id"]) for p in payloads) == resolved
    assert await _cycle(db, rule) == []


@pytest.mark.parametrize("muted", [False, True])
@pytest.mark.parametrize("change", [{"project": "staging"}, {"agent_name": "another"}, {"resource": "openai"}])
async def test_config_change_resolves_the_old_breaker_alert(client, db, change, muted):
    ch = await _make_channel(client, "email")
    agent = f"cb-config-{uuid.uuid4().hex[:6]}"
    config = {"agent_name": agent, "project": "prod", "resource": "anthropic"}
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]], config=config)
    url = f"/v1/alerts/rules/{rule['id']}"

    async def patch_config(new_config: dict) -> list[tuple[str, str]]:
        """Update the rule and return the notifications that sent."""
        with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
            assert (await client.patch(url, json={"config": new_config})).status_code == 200
        return [(c.args[1], c.args[2]["alert_id"]) for c in send.await_args_list]

    await _breaker_opens(client, config)
    [old] = await _firings(db, rule["id"])
    if muted:
        await _mute(db, rule, 1)

    assert await patch_config(config) == []  # the same config
    assert [f.state for f in await _firings(db, rule["id"])] == ["firing"]

    resolved = [("alert.resolved", old.id)]
    assert await patch_config({**config, **change}) == ([] if muted else resolved)
    assert [f.state for f in await _firings(db, rule["id"])] == ["resolved"]
    if muted:
        assert await _cycle(db, rule) == []
        await _mute(db, rule, -1)
        assert [(p["event"], p["alert_id"]) for p in await _cycle(db, rule)] == resolved
    assert await _cycle(db, rule) == []

    # A breaker that matches the new config is no longer dropped as a duplicate
    await _breaker_opens(client, {**config, **change})
    assert [f.state for f in await _firings(db, rule["id"])] == ["resolved", "firing"]


@pytest.mark.parametrize("rule_type", ["cost_anomaly", "circuit_breaker_open"])
async def test_config_change_of_a_disabled_rule_is_sent_once_it_is_enabled(client, db, org_and_key, rule_type):
    rule, snap = await _polled_rule(client, db, org_and_key[0], "cost_anomaly")
    if rule_type == "circuit_breaker_open":
        ch = await _make_channel(client, "email")
        rule = await _make_rule(client, rule_type, [ch["channel"]["id"]])
        await _breaker_opens(client, BREAKER)
    else:
        await _cycle(db, rule)
    [old] = await _firings(db, rule["id"])

    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        for body in ({"enabled": False}, {"config": {**rule["config"], "agent_name": "new"}}):
            assert (await client.patch(f"/v1/alerts/rules/{rule['id']}", json=body)).status_code == 200
    send.assert_not_awaited()
    assert [f.state for f in await _firings(db, rule["id"])] == ["resolved"]
    assert await _cycle(db, rule) == []

    assert (await client.patch(f"/v1/alerts/rules/{rule['id']}", json={"enabled": True})).status_code == 200
    assert [(p["event"], p["alert_id"]) for p in await _cycle(db, rule)] == [("alert.resolved", old.id)]
    assert await _cycle(db, rule) == []


@pytest.mark.parametrize("enabled", [False, True])
async def test_turning_a_rule_on_or_off_with_a_new_config_tells_the_old_channel(client, db, enabled):
    old, new = [(await _make_channel(client, "email"))["channel"]["id"] for _ in range(2)]
    rule = await _make_rule(client, "circuit_breaker_open", [old])
    await _breaker_opens(client, BREAKER)
    url = f"/v1/alerts/rules/{rule['id']}"
    assert (await client.patch(url, json={"enabled": not enabled})).status_code == 200

    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        resp = await client.patch(url, json={"enabled": enabled, "config": {"agent_name": "new"}, "channel_ids": [new]})
    assert resp.json()["enabled"] is enabled
    assert [(c.args[0].id, c.args[1], c.args[2]["agent_name"]) for c in send.await_args_list] == [
        (old, "alert.resolved", BREAKER["agent_name"])]
    assert await _cycle(db, rule) == []


async def test_mute_and_config_change_in_one_request(client, db):
    """Nothing goes out during the mute, and the old alert's message still comes before the next alert."""
    ch = await _make_channel(client, "email")
    config = {"agent_name": f"cb-mute-{uuid.uuid4().hex[:6]}", "project": "prod", "resource": "anthropic"}
    rule = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]], config=config)
    await _breaker_opens(client, config)
    staging = {**config, "project": "staging"}
    muted_until = datetime.now(timezone(timedelta(hours=-5))) + timedelta(hours=1)

    with patch("app.alerting.dispatch.send_to_channel", new_callable=AsyncMock) as send:
        resp = await client.patch(f"/v1/alerts/rules/{rule['id']}",
                                  json={"config": staging, "muted_until": muted_until.isoformat()})
        assert resp.status_code == 200
        send.assert_not_awaited()

        db.expire_all()
        await _mute(db, rule, -1)
        await _breaker_opens(client, staging)  # before the worker's next check
    assert [c.args[1] for c in send.await_args_list] == ["alert.resolved", "alert.firing"]
    assert await _cycle(db, rule) == []


async def test_config_change_keeps_an_audit_alert(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "audit_integrity_failure", [ch["channel"]["id"]])
    db.add(AlertFiring(rule_id=rule["id"], org_id=org.id, state="firing", fired_at=datetime.utcnow(), context={}))
    await db.commit()

    resp = await client.patch(f"/v1/alerts/rules/{rule['id']}", json={"config": {"agent_name": "another"}})

    assert resp.status_code == 200
    assert [f.state for f in await _firings(db, rule["id"])] == ["firing"]


@pytest.mark.asyncio
async def test_new_integrity_failure_alerts_after_ack(client, db, org_and_key):
    """An ack covers one audit failure, not the next one."""
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    rule = await _make_rule(client, "audit_integrity_failure", [ch["channel"]["id"]])

    await fire_audit_integrity_failure(org.id, "a", "p", "run-1", db)
    await db.commit()
    [first] = await _firings(db, rule["id"])
    assert (await client.post(f"/v1/alerts/firing/{first.id}/ack", json={})).status_code == 200

    await fire_audit_integrity_failure(org.id, "a", "p", "run-2", db)
    await db.commit()

    firings = await _firings(db, rule["id"])
    assert [(f.state, f.context["run_id"]) for f in firings] == [("acked", "run-1"), ("firing", "run-2")]


@pytest.mark.asyncio
async def test_integrity_failure_no_auto_resolve(client, db, org_and_key):
    """audit_integrity_failure must never auto-resolve."""
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    rule_resp = await _make_rule(
        client, "audit_integrity_failure", [ch["channel"]["id"]],
        config={"agent_name": "*", "project": "*"},
    )

    # Create a firing
    rule_row = (await db.execute(select(AlertRule).where(AlertRule.id == rule_resp["id"]))).scalar_one()
    firing = AlertFiring(rule_id=rule_row.id, org_id=org.id, state="firing",
                         fired_at=datetime.utcnow(), context={})
    db.add(firing)
    await db.commit()

    # Run evaluator — should NOT resolve audit_integrity_failure
    await evaluate_all_rules(db)
    await db.commit()

    await db.refresh(firing)
    assert firing.state == "firing"  # still firing


@pytest.mark.asyncio
async def test_list_firings_filter_by_state(client, db, org_and_key):
    org, _ = org_and_key
    ch = await _make_channel(client, "email")
    rule_resp = await _make_rule(client, "circuit_breaker_open", [ch["channel"]["id"]])

    rule_row = (await db.execute(select(AlertRule).where(AlertRule.id == rule_resp["id"]))).scalar_one()
    f1 = AlertFiring(rule_id=rule_row.id, org_id=org.id, state="firing",
                     fired_at=datetime.utcnow(), context={})
    f2 = AlertFiring(rule_id=rule_row.id, org_id=org.id, state="resolved",
                     fired_at=datetime.utcnow() - timedelta(hours=1),
                     resolved_at=datetime.utcnow(), context={})
    db.add_all([f1, f2])
    await db.commit()

    resp = await client.get("/v1/alerts/firing?state=firing")
    data = resp.json()
    assert all(f["state"] == "firing" for f in data["firings"])

    resp2 = await client.get("/v1/alerts/firing?state=resolved")
    assert all(f["state"] == "resolved" for f in resp2.json()["firings"])


# ---------------------------------------------------------------------------
# Webhook dispatch — HMAC signature
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_webhook_hmac_signature(client, db, org_and_key):
    """Webhook channel includes correct HMAC signature when secret is set."""
    import hashlib
    import hmac as _hmac
    from app.alerting.dispatch import _send_webhook

    config = {"url": "https://hook.example.com/test", "secret": "my-secret"}
    captured: list[dict] = []

    async def _fake_post(url: str, content: bytes, headers: dict) -> None:
        captured.append({"url": url, "body": content, "headers": headers})

    # Patch the httpx.AsyncClient.post
    with patch("httpx.AsyncClient") as mock_client_cls:
        instance = AsyncMock()
        instance.__aenter__ = AsyncMock(return_value=instance)
        instance.__aexit__ = AsyncMock(return_value=False)
        mock_response = AsyncMock()
        mock_response.raise_for_status = AsyncMock()
        instance.post = AsyncMock(return_value=mock_response)
        mock_client_cls.return_value = instance

        payload = {"event": "alert.firing", "rule_name": "test", "alert_id": "abc"}
        await _send_webhook(config, "alert.firing", payload)

        # Verify post was called
        assert instance.post.called
        call_kwargs = instance.post.call_args
        body_bytes = call_kwargs.kwargs.get("content") or call_kwargs.args[1]
        headers_sent = call_kwargs.kwargs.get("headers") or call_kwargs.args[2]

        expected_sig = _hmac.new(
            b"my-secret", body_bytes, hashlib.sha256
        ).hexdigest()
        assert headers_sent["X-AgentKit-Signature"] == f"sha256={expected_sig}"


# ---------------------------------------------------------------------------
# Email dispatch — SMTP
# ---------------------------------------------------------------------------


class _FakeSMTP:
    instances: list[_FakeSMTP] = []

    def __init__(self, host: str, port: int, timeout: float) -> None:
        self.host, self.port = host, port
        self.calls: list[str] = []
        self.sent: list = []
        _FakeSMTP.instances.append(self)

    def __enter__(self) -> _FakeSMTP:
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def starttls(self) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login:{user}")

    def send_message(self, msg) -> None:
        self.sent.append(msg)


_EMAIL_PAYLOAD = {
    "event": "alert.firing",
    "alert_id": "f-123",
    "rule_name": "billing CB",
    "type": "circuit_breaker_open",
    "agent_name": "billing-assistant",
    "project": "production",
    "fired_at": "2026-09-13T12:00:00",
    "context": {"resource": "anthropic", "failure_count": 5},
}


@pytest.fixture
def fake_smtp(monkeypatch):
    for var in ("SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM", "SMTP_SECURITY"):
        monkeypatch.delenv(var, raising=False)
    _FakeSMTP.instances = []
    monkeypatch.setattr("app.alerting.dispatch.smtplib.SMTP", _FakeSMTP)
    monkeypatch.setattr("app.alerting.dispatch.smtplib.SMTP_SSL", _FakeSMTP)
    return _FakeSMTP


async def test_email_without_smtp_host_logs_only(fake_smtp, caplog):
    from app.alerting.dispatch import _send_email

    with caplog.at_level("INFO", logger="agentkit.cloud.alerts"):
        await _send_email({"to": ["ops@example.com"]}, "alert.firing", _EMAIL_PAYLOAD)

    assert fake_smtp.instances == []
    assert "not sent" in caplog.text


async def test_email_sends_via_smtp_starttls(fake_smtp, monkeypatch):
    from app.alerting.dispatch import _send_email

    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "alerts")
    monkeypatch.setenv("SMTP_PASSWORD", "hunter2")
    monkeypatch.setenv("SMTP_FROM", "agent-kit <alerts@example.com>")

    await _send_email({"to": ["a@example.com", "b@example.com"]}, "alert.firing", _EMAIL_PAYLOAD)

    (smtp,) = fake_smtp.instances
    assert (smtp.host, smtp.port) == ("smtp.example.com", 587)
    assert smtp.calls == ["starttls", "login:alerts", "quit"]
    (msg,) = smtp.sent
    assert msg["To"] == "a@example.com, b@example.com"
    assert msg["From"] == "agent-kit <alerts@example.com>"
    assert msg["Subject"] == "[agent-kit] ALERT: circuit_breaker_open — billing CB (billing-assistant / production / anthropic)"
    body = msg.get_content()
    assert "Project: production" in body
    assert '"failure_count": 5' in body


async def test_email_ssl_mode_defaults_to_port_465(fake_smtp, monkeypatch):
    from app.alerting.dispatch import _send_email

    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_SECURITY", "ssl")

    await _send_email({"to": "ops@example.com"}, "alert.resolved", _EMAIL_PAYLOAD)

    (smtp,) = fake_smtp.instances
    assert smtp.port == 465
    assert smtp.calls == ["quit"]  # no STARTTLS, no login without SMTP_USERNAME
    assert smtp.sent[0]["Subject"].startswith("[agent-kit] RESOLVED:")


async def test_email_missing_recipients_raises(fake_smtp):
    from app.alerting.dispatch import _send_email

    with pytest.raises(ValueError, match="missing to"):
        await _send_email({}, "alert.firing", _EMAIL_PAYLOAD)


async def test_pagerduty_accepts_legacy_integration_key():
    from app.alerting.dispatch import _send_pagerduty

    with patch("httpx.AsyncClient") as mock_client_cls:
        instance = AsyncMock()
        instance.__aenter__ = AsyncMock(return_value=instance)
        instance.__aexit__ = AsyncMock(return_value=False)
        instance.post = AsyncMock(return_value=AsyncMock())
        mock_client_cls.return_value = instance

        await _send_pagerduty({"integration_key": "legacy-key"}, "alert.firing", _EMAIL_PAYLOAD)

        assert instance.post.call_args.kwargs["json"]["routing_key"] == "legacy-key"


@pytest.mark.asyncio
async def test_alerts_require_auth():
    from httpx import ASGITransport, AsyncClient
    from app.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
        resp = await anon.get("/v1/alerts/rules")
    assert resp.status_code == 401
