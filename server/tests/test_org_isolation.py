"""One organization's key never reaches another's runs, and only admin keys change plan, retention and holds."""

from __future__ import annotations

import uuid
from datetime import datetime

import pytest
from sqlalchemy import func, select

from app.compliance.retention import purge_expired
from app.alerting import dispatch
from app.models import ActiveRunCache, AlertChannel, AlertFiring, AlertRule, AuditEvent, AuditRun, CloudEventLog, LegalHold, Organization
from tests.test_compliance import add_runs, audit_run
from tests.test_ingest import build_audit_chain, make_audit_flush_event, ndjson_body
from tests.test_metrics import make_run_complete, make_run_error, make_run_start, make_turn_complete
from tests.test_otlp_ingest import agent_trace, post
from tests.otlp_helpers import new_trace_id


async def send(client, *events) -> int:
    resp = await client.post("/v1/events", content=ndjson_body(list(events)), headers={"Content-Encoding": "gzip"})
    return resp.json()["accepted"]


async def rows(db, org_id: str) -> dict[str, list[dict]]:
    """Everything stored for an org's runs."""
    db.expire_all()
    out = {}
    for model in (AuditRun, AuditEvent, ActiveRunCache, CloudEventLog):
        found = (await db.execute(select(model).where(model.org_id == org_id))).scalars().all()
        dicts = [{c.key: getattr(row, c.key) for c in model.__table__.columns} for row in found]
        out[model.__tablename__] = sorted(dicts, key=lambda d: (d["run_id"], d.get("seq", 0), d.get("event_id", "")))
    return out


async def test_same_run_and_event_ids_from_another_org_change_nothing(client, other_client, db, org_and_key):
    org_id = org_and_key[0].id
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(3)
    flush = make_audit_flush_event(run_id, chain)
    start, turn = make_run_start(run_id), make_turn_complete(run_id)
    assert await send(client, start, turn, flush) == 3
    before = await rows(db, org_id)

    shorter = make_audit_flush_event(run_id, build_audit_chain(2))
    assert await send(other_client, turn, make_run_complete(run_id), make_run_error(run_id), shorter) == 4

    assert await rows(db, org_id) == before
    assert (await client.get(f"/v1/audit/runs/{run_id}/verify")).json()["event_count"] == 3
    assert (await other_client.get(f"/v1/audit/runs/{run_id}/verify")).json()["event_count"] == 2


async def test_two_orgs_can_store_the_same_run(client, other_client):
    run_id = str(uuid.uuid4())
    events = [make_run_start(run_id), make_turn_complete(run_id), make_audit_flush_event(run_id, build_audit_chain(3))]
    for c in (client, other_client):
        assert await send(c, *events) == 3
        assert (await c.get(f"/v1/audit/runs/{run_id}/verify")).json()["verified"] is True
        assert len((await c.get(f"/v1/audit/runs/{run_id}")).json()["events"]) == 3
        assert [r["run_id"] for r in (await c.get("/v1/metrics/active")).json()["active_runs"]] == [run_id]
        assert (await c.get("/v1/audit/events", params={"project": "test"})).json()["total"] == 3


async def test_two_orgs_can_send_the_same_trace(client, other_client):
    trace = agent_trace(new_trace_id())
    for c in (client, other_client):
        assert (await post(c, trace)).status_code == 200
        [run] = (await c.get("/v1/audit/runs")).json()["runs"]
        assert (run["integrity"], run["event_count"]) == ("verified", 6)


async def test_purging_one_orgs_run_keeps_the_others(db, org_and_key, other_client):
    org, _ = org_and_key
    other = (await db.execute(select(Organization).where(Organization.name == "Other Org")
                              .order_by(Organization.created_at.desc()).limit(1))).scalar_one()
    org.audit_retention_days = other.audit_retention_days = 7
    mine, theirs = audit_run(org.id, completed_days_ago=400), audit_run(other.id, completed_days_ago=1)
    theirs[0].run_id = mine[0].run_id
    for event in theirs[1]:
        event.run_id = mine[0].run_id
    await add_runs(db, mine, theirs)

    await purge_expired(db)

    left = await db.execute(select(AuditEvent.org_id, func.count()).where(AuditEvent.run_id == mine[0].run_id)
                            .group_by(AuditEvent.org_id))
    assert left.all() == [(other.id, 2)]


async def test_a_rule_only_notifies_its_own_orgs_channels(db, monkeypatch):
    sent = []

    async def record(channel, event, payload):
        sent.append(channel.id)

    monkeypatch.setattr(dispatch, "send_to_channel", record)
    channels = [AlertChannel(id=str(uuid.uuid4()), org_id=org, name="c", type="webhook", config={}) for org in ("mine", "theirs")]
    db.add_all(channels)
    await db.flush()
    rule = AlertRule(id="r", org_id="mine", name="r", type="error_rate", config={}, channel_ids=[c.id for c in channels])
    firing = AlertFiring(id="f", rule_id="r", org_id="mine", fired_at=datetime.utcnow(), context={}, notifications_sent=0)

    await dispatch.notify(await dispatch.prepare(rule, firing, "alert.firing", db), db)

    assert sent == [channels[0].id]


@pytest.mark.parametrize(("method", "path", "body"), [
    ("PATCH", "/v1/support/tier", {"tier": "enterprise"}),
    ("PUT", "/v1/compliance/retention", {"audit_retention_days": 1}),
    ("POST", "/v1/compliance/holds", {"project": "prod", "reason": "x"}),
    ("POST", "/v1/compliance/holds/{hold}/release", None),
])
async def test_an_ingest_key_cannot_change_plan_retention_or_holds(client, db, org_and_key, method, path, body):
    org, _ = org_and_key
    org.tier, org.audit_retention_days = "enterprise", 2555
    hold = LegalHold(org_id=org.id, project="claims", reason="case")
    db.add(hold)
    await db.commit()

    resp = await client.request(method, path.format(hold=hold.id), json=body)

    assert (resp.status_code, resp.json()["detail"]) == (403, "This needs an admin API key.")
    db.expire_all()
    await db.refresh(org)
    assert (org.tier, org.audit_retention_days) == ("enterprise", 2555)
    holds = (await db.execute(select(LegalHold).where(LegalHold.org_id == org.id))).scalars().all()
    assert [(h.project, h.released_at) for h in holds] == [("claims", None)]


async def test_a_repeated_flush_cannot_move_a_run_out_of_a_held_project(client, db, org_and_key):
    flush = make_audit_flush_event(str(uuid.uuid4()), build_audit_chain(2))
    for project in ("claims", "other"):
        assert await send(client, {**flush, "event_id": str(uuid.uuid4()), "project": project}) == 1
    run = (await db.execute(select(AuditRun).where(AuditRun.run_id == flush["run_id"]))).scalar_one()
    assert run.project == "claims"
