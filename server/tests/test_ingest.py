"""Integration tests for the ingest API and audit trail endpoints."""

from __future__ import annotations

import asyncio
import gzip
import json
import uuid
from datetime import datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm.exc import StaleDataError

from app.main import app
from app.models import AlertRule, AuditEvent, AuditRun, CloudEventLog
from app.routers import ingest as ingest_router
from tests.conftest import _TestSession


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_run_start_event(run_id: str, agent_name: str = "test-agent") -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "run_start",
        "run_id": run_id,
        "agent_name": agent_name,
        "project": "test",
        "occurred_at": datetime.utcnow().isoformat(),
        "payload": {"model": "claude-sonnet-4-6", "prompt_hash": "abc123"},
    }


def make_audit_flush_event(run_id: str, chain_events: list[dict]) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": "audit_flush",
        "run_id": run_id,
        "agent_name": "test-agent",
        "project": "test",
        "occurred_at": datetime.utcnow().isoformat(),
        "payload": {
            "final_root_hash": chain_events[-1]["leaf_hash"] if chain_events else "0" * 64,
            "event_count": len(chain_events),
            "events": chain_events,
        },
    }


def build_audit_chain(
    n: int = 3, version: int = 2, last: str = "agent_complete", after: list[dict] | None = None
) -> list[dict]:
    """
    Build a valid chain of n events as the SDK does (version 1: agent-kit <= 0.5.1), ending in ``last``.
    With ``after``, the chain goes on from that one, as a resumed run's does.
    """
    import hashlib as _hl
    events = list(after or [])
    root = events[-1]["leaf_hash"] if events else "0" * 64 if version == 1 else _hl.sha256(b"agentkit-audit-chain/2").hexdigest()

    start = len(events)
    for i in range(start, start + n):
        event_id = str(uuid.uuid4())
        event_type = "agent_start" if i == 0 else last if i == start + n - 1 else "tool_call"
        actor = "test-agent"
        payload_hash = _hl.sha256(f"payload_{i}".encode()).hexdigest()
        ts = datetime.utcnow().replace(microsecond=i * 1000)
        if version == 1:
            raw = root + event_type + payload_hash + ts.isoformat()
        else:
            raw = json.dumps([root, event_id, event_type, actor, payload_hash, ts.isoformat()])
        leaf_hash = _hl.sha256(raw.encode()).hexdigest()

        events.append({
            "event_id": event_id,
            "event_type": event_type,
            "actor": actor,
            "payload_hash": payload_hash,
            "prev_root": root,
            "leaf_hash": leaf_hash,
            "timestamp": ts.isoformat(),
        })
        root = leaf_hash

    return events


def ndjson_body(events: list[dict]) -> bytes:
    ndjson = "\n".join(json.dumps(e) for e in events).encode()
    return gzip.compress(ndjson)


# ---------------------------------------------------------------------------
# Ingest tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ingest_healthz(client):
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_ingest_requires_auth():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as anon:
        resp = await anon.post(
            "/v1/events",
            content=ndjson_body([make_run_start_event("r1")]),
            headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
        )
    assert resp.status_code == 401  # HTTPBearer raises 401 when no credentials


@pytest.mark.asyncio
async def test_ingest_run_start_stored(client, db, org_and_key):
    org, _ = org_and_key
    run_id = str(uuid.uuid4())
    events = [make_run_start_event(run_id)]

    resp = await client.post(
        "/v1/events",
        content=ndjson_body(events),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )
    assert resp.status_code == 202
    assert resp.json()["accepted"] == 1

    result = await db.execute(
        select(CloudEventLog).where(CloudEventLog.run_id == run_id)
    )
    row = result.scalar_one_or_none()
    assert row is not None
    assert row.event_type == "run_start"
    assert row.org_id == org.id


@pytest.mark.asyncio
async def test_ingest_audit_flush_stores_run_and_events(client, db, org_and_key):
    org, _ = org_and_key
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(4)
    events = [
        make_run_start_event(run_id),
        make_audit_flush_event(run_id, chain),
    ]

    resp = await client.post(
        "/v1/events",
        content=ndjson_body(events),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )
    assert resp.status_code == 202

    # AuditRun should be created
    run_result = await db.execute(
        select(AuditRun).where(AuditRun.run_id == run_id)
    )
    run = run_result.scalar_one_or_none()
    assert run is not None
    assert run.event_count == 4
    assert run.org_id == org.id

    # AuditEvents should be stored
    events_result = await db.execute(
        select(AuditEvent).where(AuditEvent.run_id == run_id)
    )
    stored_events = list(events_result.scalars().all())
    assert len(stored_events) == 4


@pytest.mark.asyncio
async def test_ingest_idempotent(client, db):
    """Sending the same batch twice should not create duplicate records."""
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(2)
    batch = ndjson_body([make_audit_flush_event(run_id, chain)])
    headers = {"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"}

    await client.post("/v1/events", content=batch, headers=headers)
    await client.post("/v1/events", content=batch, headers=headers)

    events_result = await db.execute(
        select(AuditEvent).where(AuditEvent.run_id == run_id)
    )
    stored = list(events_result.scalars().all())
    assert len(stored) == 2  # not 4


@pytest.mark.asyncio
async def test_ingest_rejects_invalid_json(client):
    resp = await client.post(
        "/v1/events",
        content=gzip.compress(b"not json at all\n"),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# Audit trail API tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_runs_empty(client):
    resp = await client.get("/v1/audit/runs")
    assert resp.status_code == 200
    data = resp.json()
    assert "runs" in data
    assert isinstance(data["runs"], list)


@pytest.mark.asyncio
async def test_get_run_detail(client, db, org_and_key):
    org, _ = org_and_key
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(3)

    await client.post(
        "/v1/events",
        content=ndjson_body([make_run_start_event(run_id), make_audit_flush_event(run_id, chain)]),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )

    resp = await client.get(f"/v1/audit/runs/{run_id}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["run_id"] == run_id
    assert len(data["events"]) == 3


@pytest.mark.asyncio
async def test_get_run_not_found(client):
    resp = await client.get(f"/v1/audit/runs/{uuid.uuid4()}")
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_verify_run_valid_chain(client):
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(5)
    await client.post(
        "/v1/events",
        content=ndjson_body([make_audit_flush_event(run_id, chain)]),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )

    resp = await client.get(f"/v1/audit/runs/{run_id}/verify")
    assert resp.status_code == 200
    data = resp.json()
    assert data["verified"] is True
    assert data["event_count"] == 5


@pytest.mark.asyncio
async def test_verify_run_tampered_chain(client, db):
    """A chain with a tampered hash should fail verification."""
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(3)
    # Tamper: replace leaf_hash of event 1 with garbage
    chain[1]["leaf_hash"] = "deadbeef" * 8

    await client.post(
        "/v1/events",
        content=ndjson_body([make_audit_flush_event(run_id, chain)]),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )

    resp = await client.get(f"/v1/audit/runs/{run_id}/verify")
    assert resp.status_code == 200
    data = resp.json()
    assert data["verified"] is False
    assert "broken_at_seq" in data


@pytest.mark.asyncio
async def test_export_jsonl(client):
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(3)
    await client.post(
        "/v1/events",
        content=ndjson_body([make_audit_flush_event(run_id, chain)]),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )

    resp = await client.get(f"/v1/audit/runs/{run_id}/export?format=jsonl")
    assert resp.status_code == 200
    assert "application/x-ndjson" in resp.headers["content-type"]
    lines = [ln for ln in resp.text.splitlines() if ln]
    assert len(lines) == 3
    obj = json.loads(lines[0])
    assert "leaf_hash" in obj
    assert "prev_root" in obj


@pytest.mark.asyncio
async def test_export_csv(client):
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(2)
    await client.post(
        "/v1/events",
        content=ndjson_body([make_audit_flush_event(run_id, chain)]),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )

    resp = await client.get(f"/v1/audit/runs/{run_id}/export?format=csv")
    assert resp.status_code == 200
    assert "text/csv" in resp.headers["content-type"]
    lines = resp.text.splitlines()
    assert lines[0].startswith("seq,event_id")
    assert len(lines) == 3  # header + 2 events


@pytest.mark.asyncio
async def test_list_events_filter_by_event_type(client):
    run_id = str(uuid.uuid4())
    chain = build_audit_chain(3)
    await client.post(
        "/v1/events",
        content=ndjson_body([make_audit_flush_event(run_id, chain)]),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )

    resp = await client.get("/v1/audit/events?event_type=agent_start")
    assert resp.status_code == 200
    data = resp.json()
    assert all(e["event_type"] == "agent_start" for e in data["events"])


async def test_one_bad_event_does_not_sink_the_batch(client, db):
    good_before, good_after = str(uuid.uuid4()), str(uuid.uuid4())
    poison = make_run_start_event(str(uuid.uuid4()))
    poison["run_id"] = None  # NOT NULL column: the flush fails

    resp = await client.post(
        "/v1/events",
        content=ndjson_body([make_run_start_event(good_before), poison, make_run_start_event(good_after)]),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )

    assert resp.status_code == 202
    assert resp.json()["accepted"] == 2
    stored = (await db.execute(select(AuditRun.run_id))).scalars().all()
    assert {good_before, good_after} <= set(stored)


# ---------------------------------------------------------------------------
# Verification on ingest
# ---------------------------------------------------------------------------


@pytest.fixture
async def flush(client, db, org_and_key, monkeypatch):
    """Send audit flushes, wait for the background check, return (integrity, verify response) of the last run."""
    monkeypatch.setattr("app.database.SessionLocal", _TestSession)
    org, _ = org_and_key
    db.add(AlertRule(org_id=org.id, name="integrity", type="audit_integrity_failure", config={}))
    await db.commit()

    async def send(*events: dict) -> tuple[str, dict]:
        resp = await client.post("/v1/events", content=ndjson_body(list(events)), headers={"Content-Encoding": "gzip"})
        assert resp.json()["accepted"] == len(events)
        def checks() -> list[asyncio.Task]:  # an earlier test's loop may have closed with its check still pending
            return [t for t in ingest_router._background_tasks if t.get_loop() is asyncio.get_running_loop()]

        await asyncio.gather(*checks())
        assert not checks()  # each one is dropped once it is done
        run_id = events[-1]["run_id"]
        run = (await client.get(f"/v1/audit/runs/{run_id}")).json()
        return run["integrity"], (await client.get(f"/v1/audit/runs/{run_id}/verify")).json()

    return send


async def alerts(client) -> int:
    return len((await client.get("/v1/alerts/firing?state=firing")).json()["firings"])


async def test_a_failed_check_is_logged_as_a_warning(flush, monkeypatch, caplog):
    async def broken(run, db):
        raise RuntimeError("database gone")

    monkeypatch.setattr(ingest_router, "verify_run", broken)
    run_id = str(uuid.uuid4())
    integrity, _ = await flush(make_run_start_event(run_id), make_audit_flush_event(run_id, build_audit_chain(3)))

    assert integrity == "pending"
    assert [r.levelname for r in caplog.records if "verify_run_background failed" in r.message] == ["WARNING"]


@pytest.mark.parametrize("version", [1, 2])
async def test_three_runs_verify_without_an_alert(client, flush, version):
    for _ in range(3):
        run_id = str(uuid.uuid4())
        integrity, check = await flush(
            make_run_start_event(run_id), make_audit_flush_event(run_id, build_audit_chain(3, version))
        )
        assert integrity == "verified"
        assert (check["verified"], check["chain_version"]) == (True, version)
    runs = (await client.get("/v1/audit/runs")).json()["runs"]
    assert [r["chain_version"] for r in runs] == [version] * 3
    assert await alerts(client) == 0


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("kept", [slice(0, 2), slice(1, 5), slice(0, 0)])
async def test_flush_with_missing_events_fails(client, flush, kept, version):
    event = make_audit_flush_event(str(uuid.uuid4()), build_audit_chain(5, version))
    event["payload"]["events"] = event["payload"]["events"][kept]  # still claims 5 and the full root

    integrity, check = await flush(event)

    assert (integrity, check["verified"]) == ("failed", False)
    assert check["reason"]
    assert await alerts(client) == 1


async def test_short_flush_with_a_matching_root_fails_on_the_count(flush):
    chain = build_audit_chain(5)
    event = make_audit_flush_event(str(uuid.uuid4()), chain[:2])
    event["payload"]["event_count"] = 5
    integrity, check = await flush(event)
    assert (integrity, check["reason"]) == ("failed", "the run recorded 5 events, found 2")


async def test_empty_log_fails(flush):
    integrity, check = await flush(make_audit_flush_event(str(uuid.uuid4()), []))
    assert (integrity, check["reason"]) == ("failed", "the run has no audit events")


@pytest.mark.parametrize("field", [
    "event_id", "event_type", "actor", "payload_hash", "prev_root", "leaf_hash", "timestamp",
])
async def test_changing_any_field_fails(flush, field):
    chain = build_audit_chain(3)
    chain[1][field] = "2026-01-01T00:00:00" if field == "timestamp" else str(uuid.uuid4())
    integrity, check = await flush(make_audit_flush_event(str(uuid.uuid4()), chain))
    assert (integrity, check["verified"], check["broken_at_seq"]) == ("failed", False, 1)


async def test_events_deleted_after_ingest_fail(client, db, flush):
    run_id = str(uuid.uuid4())
    integrity, _ = await flush(make_audit_flush_event(run_id, build_audit_chain(3)))
    assert integrity == "verified"
    await db.execute(delete(AuditEvent).where(AuditEvent.run_id == run_id, AuditEvent.seq == 2))
    await db.commit()
    assert (await client.get(f"/v1/audit/runs/{run_id}/verify")).json()["verified"] is False


async def test_a_later_flush_cannot_lower_the_claim(client, flush):
    chain = build_audit_chain(5)
    short = make_audit_flush_event(str(uuid.uuid4()), chain)
    short["payload"]["events"] = chain[:2]
    assert (await flush(short))[0] == "failed"

    cover_up = make_audit_flush_event(short["run_id"], chain[:2])  # self-consistent, but claims only 2 events
    resp = await client.post("/v1/events", content=ndjson_body([cover_up]), headers={"Content-Encoding": "gzip"})
    assert resp.json()["accepted"] == 0
    assert (await client.get(f"/v1/audit/runs/{short['run_id']}/verify")).json()["verified"] is False

    complete = make_audit_flush_event(short["run_id"], chain)
    assert (await flush(complete))[0] == "verified"


async def test_a_failed_run_resumed_extends_its_log(client, flush):
    failed = build_audit_chain(3, last="agent_error")
    run_id = str(uuid.uuid4())
    assert (await flush(make_audit_flush_event(run_id, failed)))[0] == "verified"

    resumed = build_audit_chain(3, after=failed)
    integrity, check = await flush(make_audit_flush_event(run_id, resumed))
    assert (integrity, check["verified"]) == ("verified", True)
    run = (await client.get(f"/v1/audit/runs/{run_id}")).json()
    assert (run["event_count"], run["final_root_hash"]) == (6, resumed[-1]["leaf_hash"])


@pytest.mark.parametrize("last", ["agent_complete", "tool_call"])
async def test_only_a_failed_runs_log_can_be_extended(client, flush, last):
    first = build_audit_chain(3, last=last)
    run_id = str(uuid.uuid4())
    assert (await flush(make_audit_flush_event(run_id, first)))[0] == "verified"

    longer = make_audit_flush_event(run_id, build_audit_chain(2, after=first))
    resp = await client.post("/v1/events", content=ndjson_body([longer]), headers={"Content-Encoding": "gzip"})
    assert resp.json()["accepted"] == 0
    run = (await client.get(f"/v1/audit/runs/{run_id}")).json()
    assert (run["event_count"], run["integrity"]) == (3, "verified")


async def reject(client, event: dict) -> None:
    resp = await client.post("/v1/events", content=ndjson_body([event]), headers={"Content-Encoding": "gzip"})
    assert resp.json()["accepted"] == 0
    check = (await client.get(f"/v1/audit/runs/{event['run_id']}/verify")).json()
    assert (check["verified"], check["event_count"]) == (True, 3)


async def test_a_finished_log_cannot_be_extended_by_calling_its_end_an_error(client, flush):
    first = build_audit_chain(3)
    run_id = str(uuid.uuid4())
    await flush(make_audit_flush_event(run_id, first))

    relabelled = [*first[:2], {**first[2], "event_type": "agent_error"}]
    await reject(client, make_audit_flush_event(run_id, build_audit_chain(2, after=relabelled)))


async def test_an_extension_with_a_broken_new_event_is_refused(client, flush):
    failed = build_audit_chain(3, last="agent_error")
    run_id = str(uuid.uuid4())
    await flush(make_audit_flush_event(run_id, failed))

    broken = build_audit_chain(2, after=failed)
    broken[4] = {**broken[4], "payload_hash": "f" * 64}
    await reject(client, make_audit_flush_event(run_id, broken))
    assert (await flush(make_audit_flush_event(run_id, build_audit_chain(2, after=failed))))[0] == "verified"


@pytest.mark.parametrize("claim", [{"event_count": 9}, {"final_root_hash": "f" * 64}], ids=str)
async def test_an_extension_that_claims_another_end_is_refused(client, flush, claim):
    failed = build_audit_chain(3, last="agent_error")
    run_id = str(uuid.uuid4())
    await flush(make_audit_flush_event(run_id, failed))

    event = make_audit_flush_event(run_id, build_audit_chain(2, after=failed))
    event["payload"].update(claim)
    await reject(client, event)


async def test_an_extension_cannot_rewrite_the_failed_log(client, flush):
    failed = build_audit_chain(3, last="agent_error")
    run_id = str(uuid.uuid4())
    await flush(make_audit_flush_event(run_id, failed))

    forged = build_audit_chain(2, after=failed)
    forged[1] = {**forged[1], "event_id": str(uuid.uuid4())}  # a different event where the stored one was
    await reject(client, make_audit_flush_event(run_id, forged))


async def test_a_run_without_an_audit_log_is_pending_and_says_so(client):
    run_id = str(uuid.uuid4())
    await client.post("/v1/events", content=ndjson_body([make_run_start_event(run_id)]), headers={"Content-Encoding": "gzip"})
    assert (await client.get(f"/v1/audit/runs/{run_id}")).json()["integrity"] == "pending"
    check = (await client.get(f"/v1/audit/runs/{run_id}/verify")).json()
    assert (check["verified"], check["reason"], check["broken_at_seq"]) == (False, "no audit log has arrived for this run", None)


async def test_a_repeated_event_counts_once(client, db):
    from app.models import ActiveRunCache, AgentMetricSnapshot
    from tests.test_metrics import make_run_complete, make_turn_complete

    run_id, agent = str(uuid.uuid4()), f"agent-{uuid.uuid4()}"
    turn, complete = make_turn_complete(run_id, agent=agent), make_run_complete(run_id, agent=agent)

    async def send(*events):
        resp = await client.post("/v1/events", content=ndjson_body(list(events)), headers={"Content-Encoding": "gzip"})
        assert resp.json()["accepted"] == len(events)

    await send(make_run_start_event(run_id, agent), turn, turn)
    await send(turn)
    cache = (await db.execute(select(ActiveRunCache).where(ActiveRunCache.run_id == run_id))).scalar_one()
    assert (cache.turns_so_far, cache.input_tokens) == (1, turn["payload"]["input_tokens"])

    await send(complete)
    await send(complete)
    snaps = (await db.execute(select(AgentMetricSnapshot).where(AgentMetricSnapshot.agent_name == agent))).scalars().all()
    assert [s.runs_total for s in snaps] == [1]


@pytest.mark.parametrize("suffix, completed", [("Z", 14), ("+02:00", 12), ("-05:00", 19)])
async def test_a_run_with_a_timezone_is_counted_in_utc(client, db, suffix, completed):
    from app.models import AgentMetricSnapshot
    from tests.test_metrics import make_run_complete

    run_id, agent = str(uuid.uuid4()), f"agent-{uuid.uuid4()}"
    start = {**make_run_start_event(run_id, agent), "occurred_at": f"2026-03-12T14:00:00{suffix}"}
    complete = {**make_run_complete(run_id, agent=agent), "occurred_at": f"2026-03-12T14:00:30{suffix}"}
    for event in (start, complete):  # two requests: the start time is read back from the database
        resp = await client.post("/v1/events", content=ndjson_body([event]), headers={"Content-Encoding": "gzip"})
        assert resp.json()["accepted"] == 1

    snap = (await db.execute(select(AgentMetricSnapshot).where(AgentMetricSnapshot.agent_name == agent))).scalar_one()
    assert (snap.runs_total, snap.total_duration_ms) == (1, 30_000)
    assert snap.bucket == datetime(2026, 3, 12, completed)
    run = (await db.execute(select(AuditRun).where(AuditRun.run_id == run_id))).scalar_one()
    assert run.completed_at == datetime(2026, 3, 12, completed, 0, 30)


@pytest.mark.parametrize("event_type, failed", [("run_complete", 0), ("run_error", 1)])
@pytest.mark.parametrize(
    "odd", [{"payload": None}, {"payload": [1]}, {"occurred_at": 1_773_324_000}, {"occurred_at": "yesterday"}],
    ids=["null-payload", "list-payload", "unix-time", "not-a-time"],
)
async def test_a_finished_run_with_an_unreadable_field_is_counted(client, db, odd, event_type, failed):
    from app.models import AgentMetricSnapshot
    from tests.test_metrics import make_run_complete

    run_id, agent = str(uuid.uuid4()), f"agent-{uuid.uuid4()}"
    finish = {**make_run_complete(run_id, agent=agent), "event_type": event_type, **odd}
    before = datetime.utcnow()
    body = ndjson_body([make_run_start_event(run_id, agent), finish])
    resp = await client.post("/v1/events", content=body, headers={"Content-Encoding": "gzip"})
    assert resp.json()["accepted"] == 2

    snap = (await db.execute(select(AgentMetricSnapshot).where(AgentMetricSnapshot.agent_name == agent))).scalar_one()
    assert (snap.runs_total, snap.runs_error) == (1, failed)
    logged = (await db.execute(select(CloudEventLog).where(CloudEventLog.event_id == finish["event_id"]))).scalar_one()
    if "payload" in odd:
        assert logged.payload == {}
    else:
        assert before <= logged.occurred_at <= datetime.utcnow()  # the arrival time


@pytest.mark.parametrize(
    "started, finished", [("yesterday", "2026-03-12T14:00:30"), ("2020-03-12T14:00:00", "yesterday")],
    ids=["negative", "too-long"],
)
async def test_an_impossible_duration_counts_as_zero(client, db, started, finished):
    from app.models import AgentMetricSnapshot
    from tests.test_metrics import make_run_complete

    run_id, agent = str(uuid.uuid4()), f"agent-{uuid.uuid4()}"
    start = {**make_run_start_event(run_id, agent), "occurred_at": started}
    complete = {**make_run_complete(run_id, agent=agent), "occurred_at": finished}
    await client.post("/v1/events", content=ndjson_body([start, complete]), headers={"Content-Encoding": "gzip"})
    snap = (await db.execute(select(AgentMetricSnapshot).where(AgentMetricSnapshot.agent_name == agent))).scalar_one()
    assert (snap.runs_total, snap.total_duration_ms) == (1, 0)


@pytest.mark.parametrize("event_type", ["audit_flush", "circuit_state_change"])
async def test_an_unreadable_audit_log_or_breaker_state_is_skipped(client, event_type):
    event = {**make_audit_flush_event(str(uuid.uuid4()), []), "event_type": event_type, "payload": None}
    resp = await client.post("/v1/events", content=ndjson_body([event]), headers={"Content-Encoding": "gzip"})
    assert resp.json()["accepted"] == 0


@pytest.mark.parametrize(
    "bad", [b"[1, 2]", b"null", b'"text"', b"not json", b'{"event_id": "\xff"}', b"[" * 100_000],
    ids=["array", "null", "string", "not-json", "not-utf8", "too-deep"],
)
async def test_one_bad_line_does_not_lose_the_batch(client, db, bad):
    before, after = make_run_start_event(str(uuid.uuid4())), make_run_start_event(str(uuid.uuid4()))
    after["agent_name"] = "line\u2028separator"
    lines = [json.dumps(before).encode(), bad, json.dumps(after, ensure_ascii=False).encode()]
    resp = await client.post("/v1/events", content=b"\n".join(lines))
    assert resp.status_code == 202
    assert resp.json() == {"accepted": 2, "refused": 0, "message": "skipped 1 line(s) that are not a JSON object"}
    stored = (await db.execute(select(AuditRun.run_id))).scalars().all()
    assert {before["run_id"], after["run_id"]} <= set(stored)

    assert (await client.post("/v1/events", content=bad)).status_code == 400  # nothing usable at all


async def test_a_flush_without_a_payload_does_not_fail_the_batch(client):
    broken = make_audit_flush_event(str(uuid.uuid4()), [])
    del broken["payload"]
    body = ndjson_body([make_run_start_event(str(uuid.uuid4())), broken])
    assert (await client.post("/v1/events", content=body, headers={"Content-Encoding": "gzip"})).status_code == 202


async def test_a_failed_last_used_update_does_not_fail_the_request(client, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    async def locked(self):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(AsyncSession, "commit", locked)
    assert (await client.get("/v1/support/sla")).status_code == 200


class _DriverError(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        self.sqlstate = sqlstate


@pytest.mark.parametrize("error, retried", [
    (StaleDataError("finished by a parallel request"), True),
    (DBAPIError("UPDATE", {}, _DriverError("40P01")), True),  # deadlock
    (DBAPIError("UPDATE", {}, _DriverError("40001")), True),  # serialization failure
    (OperationalError("INSERT", {}, _DriverError(None)), False),  # e.g. a full disk: it would fail again
])
async def test_only_a_conflict_with_a_parallel_request_asks_to_retry_the_batch(client, db, monkeypatch, error, retried):
    """A retried batch is answered 503 without a skipped event; any other failure skips only that event."""
    async def fail(*args) -> None:
        raise error

    monkeypatch.setattr("app.routers.ingest._handle_turn_complete", fail)
    run_id = str(uuid.uuid4())
    turn = {**make_run_start_event(run_id), "event_id": str(uuid.uuid4()), "event_type": "turn_complete"}
    resp = await client.post(
        "/v1/events",
        content=ndjson_body([make_run_start_event(run_id), turn]),
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )

    assert (resp.status_code, resp.json().get("accepted")) == ((503, None) if retried else (202, 1))
    assert (await db.execute(select(AuditRun.run_id).where(AuditRun.run_id == run_id))).scalar() == run_id
