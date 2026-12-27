"""Concurrent ingest against a real Postgres and four server processes, as deployed.

SQLite serializes writers, so only Postgres shows lost updates between requests. See `postgres_url`
in conftest.py.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
import uuid
from dataclasses import replace
from datetime import datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.models import MAX_CALL_TOKENS, ActiveRunCache, AgentMetricSnapshot, AuditRun
from app.otlp.assembler import run_id_for_trace
from app.otlp.decode import PROTOBUF
from app.routers.ingest import MAX_INT32
from app.runs import find_active_run
from tests.conftest import SERVER_DIR, free_port, needs_postgres, new_org
from tests.otlp_helpers import SpanSpec, new_span_id, new_trace_id, protobuf_body, recent_ns
from tests.test_budgets import OvernightRun, check_a_finish_dated_yesterday
from tests.test_metrics import _headers, make_run_complete, make_run_error, make_run_start, make_turn_complete, ndjson_body

pytestmark = needs_postgres

# Runs that end at one time share one metric row, but only if it is after their turns arrive.
END_NS = recent_ns() + 3600 * 10**9
END = datetime(1970, 1, 1) + timedelta(microseconds=END_NS // 1000)


@pytest.fixture(scope="module")
def server_url(postgres_url, tmp_path_factory):
    env = {**os.environ, "DATABASE_URL": postgres_url}
    url = f"http://127.0.0.1:{(port := free_port())}"
    log = tmp_path_factory.mktemp("server") / "log"
    with log.open("w") as out:
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--workers", "4"],
            cwd=SERVER_DIR, env=env, stdout=out, stderr=out,
        )
    try:
        deadline = time.monotonic() + 30
        while log.read_text().count("Application startup complete") < 4:
            assert server.poll() is None and time.monotonic() < deadline, log.read_text()
            time.sleep(0.1)
        yield url
    finally:
        server.terminate()
        server.wait(timeout=30)


async def _recorded(server_url: str, postgres_url: str, path: str, headers: dict, bodies: list[bytes],
                    columns: tuple[str, ...] = ("runs_total", "runs_success", "cost_usd")) -> dict:
    """Post all bodies at once; return {agent: the sum of each column} as recorded."""
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with httpx.AsyncClient(
            base_url=server_url, headers={**headers, "Authorization": f"Bearer {key}"},
            timeout=60, limits=httpx.Limits(max_connections=None),
        ) as client:
            responses = await asyncio.gather(*(client.post(path, content=body) for body in bodies))
        assert {r.status_code for r in responses} <= {200, 202}

        snap = AgentMetricSnapshot
        totals = (select(snap.agent_name, *(func.sum(getattr(snap, column)) for column in columns))
                  .where(snap.org_id == org.id).group_by(snap.agent_name))
        async with AsyncSession(engine) as db:
            rows = select(snap.agent_name, func.count()).where(snap.org_id == org.id, snap.runs_total > 0)
            assert {n for _, n in await db.execute(rows.group_by(snap.agent_name))} == {1}  # else nothing was shared
            return {agent: tuple(rest) for agent, *rest in (await db.execute(totals)).all()}
    finally:
        await engine.dispose()


def _run(agent: str, turns: int = 1, **tokens: int) -> list[dict]:
    """The events of one finished run of 1 dollar turns. All runs share one metric row."""
    run_id = str(uuid.uuid4())
    events = [make_run_start(run_id, agent=agent),
              *(make_turn_complete(run_id, agent=agent, cost_usd=1.0, **tokens) for _ in range(turns)),
              make_run_complete(run_id, agent=agent)]
    return [{**event, "occurred_at": END.isoformat()} for event in events]


def _trace(agent: str, start_ns: int, turns: int = 1, input_tokens: int = 200_000, output_tokens: int = 0) -> list[SpanSpec]:
    """The same as OTLP spans: claude-opus-5 input costs 5 dollars per million tokens."""
    root = SpanSpec(new_trace_id(), f"invoke_agent {agent}",
                    {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": agent}, start_ns=start_ns)
    chats = [SpanSpec(root.trace_id, "chat", {"gen_ai.operation.name": "chat", "gen_ai.request.model": "claude-opus-5",
                                              "gen_ai.usage.input_tokens": input_tokens,
                                              "gen_ai.usage.output_tokens": output_tokens},
                      parent=root.span_id, start_ns=start_ns, duration_ms=1) for _ in range(turns)]
    return [*chats, root]


async def test_every_concurrent_run_is_counted(server_url, postgres_url):
    bodies = [ndjson_body(_run("agent")) for _ in range(60)]
    assert await _recorded(server_url, postgres_url, "/v1/events", _headers(), bodies) == {"agent": (60, 60, 60.0)}


async def test_a_run_with_numbers_that_are_not_finite_is_counted(server_url, postgres_url):
    """A Postgres JSON column refuses Infinity and NaN; SQLite stores them."""
    start, turn, complete = _run("agent")
    turn["payload"]["duration_ms"] = float("inf")
    complete["payload"]["total_cost_usd"] = float("nan")
    refused = make_turn_complete(start["run_id"], agent="agent", cost_usd=float("inf"))
    body = ndjson_body([start, turn, refused, complete])
    assert await _recorded(server_url, postgres_url, "/v1/events", _headers(), [body]) == {"agent": (1, 1, 1.0)}


# Each request updates both agents' rows; opposite orders must not deadlock and drop runs.
OPPOSITE_ORDERS = [("a", "b"), ("b", "a")] * 30
BOTH_COUNTED = {"a": (60, 60, 60.0), "b": (60, 60, 60.0)}


async def test_event_batches_finishing_agents_in_opposite_order_are_counted(server_url, postgres_url):
    bodies = [ndjson_body(_run(first) + _run(second)) for first, second in OPPOSITE_ORDERS]
    assert await _recorded(server_url, postgres_url, "/v1/events", _headers(), bodies) == BOTH_COUNTED


async def test_trace_exports_finishing_agents_in_opposite_order_are_counted(server_url, postgres_url):
    bodies = [protobuf_body(_trace(first, END_NS) + _trace(second, END_NS)) for first, second in OPPOSITE_ORDERS]
    headers = {"Content-Type": PROTOBUF}
    assert await _recorded(server_url, postgres_url, "/v1/traces", headers, bodies) == BOTH_COUNTED


async def test_spend_before_a_reset_is_booked_once_by_parallel_requests(server_url, postgres_url):
    """Parallel first turns of the day, for the same runs and in opposite orders, neither repeat nor deadlock."""
    runs = {agent: [str(uuid.uuid4()) for _ in range(10)] for agent in ("a", "b")}
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with httpx.AsyncClient(base_url=server_url, headers={**_headers(), "Authorization": f"Bearer {key}"},
                                     timeout=60) as client:
            async def turns(cost: float, *order: tuple[str, str]) -> None:
                events = [make_turn_complete(run_id, agent=agent, cost_usd=cost) for agent, run_id in order]
                resp = await client.post("/v1/events", content=ndjson_body(events))
                assert resp.json()["accepted"] == len(events)

            pairs = [[("a", a), ("b", b)] for a, b in zip(*runs.values())]
            await turns(1.0, *(run for pair in pairs for run in pair))
            yesterday = datetime.utcnow().replace(hour=12, minute=0) - timedelta(days=1)
            async with AsyncSession(engine) as db:
                await db.execute(update(ActiveRunCache).where(ActiveRunCache.org_id == org.id)
                                 .values(last_event_at=yesterday))
                await db.commit()
            await asyncio.gather(*(turns(0.0, *order) for pair in pairs for order in (pair, pair[::-1])))

        async with AsyncSession(engine) as db:
            snap = AgentMetricSnapshot
            booked = (await db.execute(select(snap.agent_name, func.sum(snap.budget_shift_usd))
                                       .where(snap.org_id == org.id).group_by(snap.agent_name))).all()
        assert dict(map(tuple, booked)) == {"a": 10.0, "b": 10.0}
    finally:
        await engine.dispose()


async def test_parallel_turns_of_one_run_are_all_counted(server_url, postgres_url):
    """Each request adds its turn to the run's row; none overwrites another's with a stale total."""
    run_id = str(uuid.uuid4())
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with httpx.AsyncClient(base_url=server_url, headers={**_headers(), "Authorization": f"Bearer {key}"},
                                     timeout=60, limits=httpx.Limits(max_connections=None)) as client:
            async def send(*events: dict) -> None:
                resp = await client.post("/v1/events", content=ndjson_body(list(events)))
                assert resp.json()["accepted"] == len(events)

            await send(make_run_start(run_id))
            await asyncio.gather(*(send(make_turn_complete(run_id, cost_usd=1.0, input_tokens=10, output_tokens=1))
                                   for _ in range(40)))
        async with AsyncSession(engine) as db:
            cache = await find_active_run(org.id, run_id, db)
        assert (cache.turns_so_far, cache.cost_so_far_usd, cache.input_tokens, cache.output_tokens) == (40, 40.0, 400, 40)
    finally:
        await engine.dispose()


WAITING = "SELECT count(*) = {} FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0"
WAITING_IN_LINE = """SELECT count(*) > 0 FROM pg_stat_activity a JOIN pg_stat_activity b ON b.pid = ANY(pg_blocking_pids(a.pid))
                     WHERE cardinality(pg_blocking_pids(b.pid)) > 0"""


async def _until(condition: str, engine: AsyncEngine) -> None:
    async with asyncio.timeout(20), engine.connect() as conn:
        while not await conn.scalar(text(condition)):
            await conn.rollback()  # pg_stat_activity does not change within a transaction
            await asyncio.sleep(0.01)


async def test_a_slow_request_does_not_move_a_runs_last_activity_back(server_url, postgres_url):
    """The slow request starts first, but reaches the run while a later request is changing it."""
    first, shared = (_trace("agent", recent_ns())[0] for _ in range(2))
    shared_id = run_id_for_trace(shared.trace_id)
    engine = create_async_engine(postgres_url)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with (httpx.AsyncClient(base_url=server_url, headers={"Authorization": f"Bearer {key}"}, timeout=60) as client,
                    AsyncSession(engine) as hold_slow, AsyncSession(engine) as hold_later, asyncio.TaskGroup() as tasks):
            async def spans(*chats: SpanSpec) -> None:
                resp = await client.post("/v1/traces", content=protobuf_body(list(chats)), headers={"Content-Type": PROTOBUF})
                assert resp.status_code == 200

            async def turn() -> None:
                resp = await client.post("/v1/events", content=ndjson_body([make_turn_complete(shared_id)]), headers=_headers())
                assert resp.json()["accepted"] == 1

            await spans(first, shared)
            # The later request books the shared run's spend from yesterday, and waits for that metric row
            yesterday = datetime.utcnow().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
            async with AsyncSession(engine) as db:
                run = await find_active_run(org.id, shared_id, db)
                # No activity yet, so the slow request does not end it as idle
                run.started_at, run.last_event_at, run.cost_so_far_usd = yesterday, None, 1.0
                row = {"org_id": org.id, "project": run.project, "agent_name": run.agent_name, "model": run.model}
                await db.commit()
            hold_later.add(AgentMetricSnapshot(**row, bucket=yesterday))
            await hold_later.flush()
            await find_active_run(org.id, run_id_for_trace(first.trace_id), hold_slow, lock=True)

            # A tool call: a model call's turn sets the time once more, from the clock
            tool = replace(shared, span_id=new_span_id(), attributes={"gen_ai.operation.name": "execute_tool"})
            tasks.create_task(spans(replace(first, span_id=new_span_id()), tool))
            await _until(WAITING.format(1), engine)
            later_started = datetime.utcnow()
            tasks.create_task(turn())
            await _until(WAITING.format(2), engine)
            await hold_slow.rollback()
            await _until(WAITING_IN_LINE, engine)  # the slow request has read the shared run, and waits for the later one
            await hold_later.rollback()

        async with AsyncSession(engine) as db:
            run = await find_active_run(org.id, shared_id, db)
        assert run.last_event_at >= later_started
    finally:
        await engine.dispose()


async def test_a_finishing_trace_locks_the_run_before_its_audit_log(server_url, postgres_url):
    """The same order as for every other span: two requests for one trace would deadlock otherwise."""
    chat, root = _trace("agent", recent_ns())
    root.attributes = {}  # not a GenAI span: it only ends the run
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with (httpx.AsyncClient(base_url=server_url, headers={"Authorization": f"Bearer {key}", "Content-Type": PROTOBUF},
                                      timeout=60) as client,
                    AsyncSession(engine) as holder, asyncio.TaskGroup() as tasks):
            await client.post("/v1/traces", content=protobuf_body([chat]))
            await find_active_run(org.id, run_id_for_trace(chat.trace_id), holder, lock=True)
            finish = tasks.create_task(client.post("/v1/traces", content=protobuf_body([root])))
            await _until(WAITING.format(1), engine)
            # Fails if the waiting request has already changed the audit log
            await holder.execute(select(AuditRun).where(AuditRun.org_id == org.id).with_for_update(nowait=True))
            await holder.rollback()
        assert finish.result().status_code == 200
    finally:
        await engine.dispose()


@pytest.mark.parametrize("finish", [make_run_complete, make_run_error])
@pytest.mark.parametrize("spent_yesterday", [0.0, 5.0])
async def test_a_slow_client_clock_does_not_move_spend_to_yesterday(server_url, postgres_url, finish, spent_yesterday):
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
            async with httpx.AsyncClient(base_url=server_url, headers={"Authorization": f"Bearer {key}"},
                                         timeout=60) as client:
                await check_a_finish_dated_yesterday(OvernightRun(client, db, org.id), finish, spent_yesterday)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("path", ["/v1/events", "/v1/traces"])
async def test_token_totals_above_32_bits_are_counted(server_url, postgres_url, path):
    """Two calls at the limit in one run, and two such runs in the same minute."""
    tokens = {"input_tokens": MAX_CALL_TOKENS, "output_tokens": MAX_CALL_TOKENS}
    if path == "/v1/events":
        headers, bodies = _headers(), [ndjson_body(_run("agent", turns=2, **tokens)) for _ in range(2)]
    else:
        headers = {"Content-Type": PROTOBUF}
        bodies = [protobuf_body(_trace("agent", END_NS, turns=2, **tokens)) for _ in range(2)]
    recorded = await _recorded(server_url, postgres_url, path, headers, bodies,
                               ("runs_success", "input_tokens", "output_tokens"))
    assert recorded == {"agent": (2, 4 * MAX_CALL_TOKENS, 4 * MAX_CALL_TOKENS)}


@pytest.mark.parametrize("path", ["/v1/events", "/v1/traces"])
async def test_duration_and_turn_totals_above_32_bits_are_counted(server_url, postgres_url, path):
    """Two runs of 24 days that end in the same minute; events also report the most turns one run may."""
    days, turns, bodies = timedelta(days=24), 1, []
    duration_ms = days // timedelta(milliseconds=1)
    if path == "/v1/events":
        headers, turns = _headers(), MAX_INT32
        for _ in range(2):
            start, turn, complete = _run("agent")
            start["occurred_at"] = (datetime.fromisoformat(complete["occurred_at"]) - days).isoformat()
            complete["payload"]["total_turns"] = turns
            bodies.append(ndjson_body([start, turn, complete]))
    else:
        headers, started = {"Content-Type": PROTOBUF}, END_NS - duration_ms * 1_000_000
        for _ in range(2):
            chat, root = _trace("agent", started)
            root.duration_ms = duration_ms
            bodies.append(protobuf_body([chat, root]))
    recorded = await _recorded(server_url, postgres_url, path, headers, bodies,
                               ("runs_success", "total_turns", "total_duration_ms"))
    assert recorded == {"agent": (2, 2 * turns, 2 * duration_ms)}


async def test_a_turn_that_arrives_while_its_run_is_finished_is_kept(server_url, postgres_url):
    """The finish deletes the run's in-progress row while the turn waits for it: the turn starts a new one."""
    run_id = str(uuid.uuid4())
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with (httpx.AsyncClient(base_url=server_url, headers={**_headers(), "Authorization": f"Bearer {key}"},
                                      timeout=60) as client,
                    AsyncSession(engine) as holder, asyncio.TaskGroup() as tasks):
            await client.post("/v1/events", content=ndjson_body([make_run_start(run_id), make_turn_complete(run_id)]))
            await find_active_run(org.id, run_id, holder, lock=True)
            finish = tasks.create_task(client.post("/v1/events", content=ndjson_body([make_run_complete(run_id)])))
            await _until(WAITING.format(1), engine)
            late = tasks.create_task(client.post("/v1/events", content=ndjson_body([make_turn_complete(run_id, cost_usd=2.0)])))
            await _until(WAITING.format(2), engine)
            await holder.rollback()
        assert [finish.result().json()["accepted"], late.result().json()["accepted"]] == [1, 1]

        async with AsyncSession(engine) as db:
            assert (await find_active_run(org.id, run_id, db)).cost_so_far_usd == 2.0
    finally:
        await engine.dispose()


async def test_a_finish_without_a_turn_count_counts_a_parallel_turn_in_turns_and_cost(server_url, postgres_url):
    """The turn is committed while the finish waits for the run: it must be in both totals, or in neither."""
    run_id = str(uuid.uuid4())
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with (httpx.AsyncClient(base_url=server_url, headers={**_headers(), "Authorization": f"Bearer {key}"},
                                      timeout=60) as client,
                    AsyncSession(engine) as turn, asyncio.TaskGroup() as tasks):
            await client.post("/v1/events", content=ndjson_body([make_run_start(run_id),
                                                                 make_turn_complete(run_id, cost_usd=1.0)]))
            run = await find_active_run(org.id, run_id, turn, lock=True)  # what the parallel turn does
            run.turns_so_far, run.cost_so_far_usd = run.turns_so_far + 1, run.cost_so_far_usd + 1.0
            await turn.flush()
            finish = tasks.create_task(client.post("/v1/events", content=ndjson_body([make_run_complete(run_id, total_turns=0)])))
            await _until(WAITING.format(1), engine)
            await turn.commit()
        assert finish.result().json()["accepted"] == 1

        snap = AgentMetricSnapshot
        async with AsyncSession(engine) as db:
            totals = await db.execute(select(func.sum(snap.total_turns), func.sum(snap.cost_usd)).where(snap.org_id == org.id))
            assert tuple(totals.one()) == (2, 2.0)
    finally:
        await engine.dispose()


async def test_a_span_that_arrives_while_its_run_is_finished_is_retried(server_url, postgres_url):
    """The exporter retries a 503, not a 500; the retry adds the span to the finished run's audit log."""
    chat, root = _trace("agent", recent_ns())
    root.attributes = {}  # not a GenAI span: it only ends the run
    late = replace(chat, span_id=new_span_id())
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with (httpx.AsyncClient(base_url=server_url, headers={"Authorization": f"Bearer {key}", "Content-Type": PROTOBUF},
                                      timeout=60) as client,
                    AsyncSession(engine) as holder, asyncio.TaskGroup() as tasks):
            await client.post("/v1/traces", content=protobuf_body([chat]))
            await find_active_run(org.id, run_id_for_trace(chat.trace_id), holder, lock=True)
            finish = tasks.create_task(client.post("/v1/traces", content=protobuf_body([root])))
            await _until(WAITING.format(1), engine)
            first_try = tasks.create_task(client.post("/v1/traces", content=protobuf_body([late])))
            await _until(WAITING.format(2), engine)
            await holder.rollback()
            assert [(await finish).status_code, (await first_try).status_code] == [200, 503]
            assert (await client.post("/v1/traces", content=protobuf_body([late]))).status_code == 200

        async with AsyncSession(engine) as db:
            run = (await db.execute(select(AuditRun).where(AuditRun.org_id == org.id))).scalar_one()
        assert (run.event_count, run.integrity) == (4, "verified")  # start, two model calls, complete
    finally:
        await engine.dispose()


async def test_event_batches_with_turns_for_the_same_runs_in_opposite_order_are_stored(server_url, postgres_url):
    """Each batch holds a run's row until it commits: two that wait for each other's rows would deadlock."""
    pairs = [(str(uuid.uuid4()), str(uuid.uuid4())) for _ in range(20)]
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await new_org(db)
        async with httpx.AsyncClient(base_url=server_url, headers={**_headers(), "Authorization": f"Bearer {key}"},
                                     timeout=60, limits=httpx.Limits(max_connections=None)) as client:
            responses = await asyncio.gather(*(
                client.post("/v1/events", content=ndjson_body([make_turn_complete(run_id, cost_usd=1.0) for run_id in order]))
                for pair in pairs for order in (pair, pair[::-1])))
        assert {(r.status_code, r.json()["accepted"]) for r in responses} == {(202, 2)}

        async with AsyncSession(engine) as db:
            costs = await db.execute(select(ActiveRunCache.cost_so_far_usd).where(ActiveRunCache.org_id == org.id))
        assert sorted(costs.scalars()) == [2.0] * 40
    finally:
        await engine.dispose()
