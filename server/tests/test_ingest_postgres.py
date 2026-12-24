"""Concurrent ingest against a real Postgres and four server processes, as deployed.

SQLite serializes writers, so only Postgres shows lost updates between requests. The tests start
a throwaway cluster from the installed Postgres binaries (preinstalled on GitHub's Ubuntu runners).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models import AgentMetricSnapshot
from app.otlp.decode import PROTOBUF
from tests.conftest import create_org_and_key
from tests.otlp_helpers import SpanSpec, new_trace_id, protobuf_body, recent_ns
from tests.test_metrics import _headers, make_run_complete, make_run_start, make_turn_complete, ndjson_body

SERVER_DIR = Path(__file__).parents[1]


def _postgres_bin() -> Path | None:
    initdb = shutil.which("initdb") or max(Path("/usr/lib/postgresql").glob("*/bin/initdb"), default=None)
    return Path(initdb).parent if initdb else None


PG_BIN = _postgres_bin()
# CI must run these tests, so a runner without Postgres fails there instead of skipping.
pytestmark = pytest.mark.skipif(
    (PG_BIN is None or os.geteuid() == 0) and not os.environ.get("CI"),
    reason="Postgres is not installed, or refuses to run as root",
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def postgres_url(tmp_path_factory):
    assert PG_BIN is not None, "Postgres is not installed"
    tmp = tmp_path_factory.mktemp("postgres")
    data, port = tmp / "data", _free_port()
    subprocess.run([PG_BIN / "initdb", "-D", data, "-U", "agentkit", "-A", "trust", "-N"],
                   check=True, stdout=subprocess.DEVNULL)
    options = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories='' -c fsync=off"
    subprocess.run([PG_BIN / "pg_ctl", "-D", data, "-l", tmp / "log", "-o", options, "-w", "start"],
                   check=True, stdout=subprocess.DEVNULL)
    try:
        yield f"postgresql+asyncpg://agentkit@127.0.0.1:{port}/postgres"
    finally:
        subprocess.run([PG_BIN / "pg_ctl", "-D", data, "-m", "immediate", "stop"],
                       check=True, stdout=subprocess.DEVNULL)


@pytest.fixture(scope="module")
def server_url(postgres_url, tmp_path_factory):
    env = {**os.environ, "DATABASE_URL": postgres_url}
    subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                   cwd=SERVER_DIR, env=env, check=True, capture_output=True)
    url = f"http://127.0.0.1:{(port := _free_port())}"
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


async def _recorded(server_url: str, postgres_url: str, path: str, headers: dict, bodies: list[bytes]) -> dict:
    """Post all bodies at once; return {agent: (runs_total, runs_success, cost_usd)} as recorded."""
    engine = create_async_engine(postgres_url)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            org, key = await create_org_and_key(db)
        async with httpx.AsyncClient(
            base_url=server_url, headers={**headers, "Authorization": f"Bearer {key}"},
            timeout=60, limits=httpx.Limits(max_connections=None),
        ) as client:
            responses = await asyncio.gather(*(client.post(path, content=body) for body in bodies))
        assert {r.status_code for r in responses} <= {200, 202}

        snap = AgentMetricSnapshot
        totals = (select(snap.agent_name, func.sum(snap.runs_total), func.sum(snap.runs_success), func.sum(snap.cost_usd))
                  .where(snap.org_id == org.id).group_by(snap.agent_name))
        async with AsyncSession(engine) as db:
            return {agent: tuple(rest) for agent, *rest in (await db.execute(totals)).all()}
    finally:
        await engine.dispose()


def _run(agent: str) -> list[dict]:
    """The events of one finished 1 dollar run; the fixed time puts every run in one bucket."""
    run_id = str(uuid.uuid4())
    events = [make_run_start(run_id, agent=agent), make_turn_complete(run_id, agent=agent, cost_usd=1.0),
              make_run_complete(run_id, agent=agent)]
    return [{**event, "occurred_at": "2026-01-01T12:00:30"} for event in events]


def _trace(agent: str, start_ns: int) -> list[SpanSpec]:
    """The same as OTLP spans: claude-opus-5 input costs 5 dollars per million tokens."""
    root = SpanSpec(new_trace_id(), f"invoke_agent {agent}",
                    {"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": agent}, start_ns=start_ns)
    chat = SpanSpec(root.trace_id, "chat", {"gen_ai.operation.name": "chat", "gen_ai.request.model": "claude-opus-5",
                                            "gen_ai.usage.input_tokens": 200_000},
                    parent=root.span_id, start_ns=start_ns, duration_ms=1)
    return [chat, root]


async def test_every_concurrent_run_is_counted(server_url, postgres_url):
    bodies = [ndjson_body(_run("agent")) for _ in range(60)]
    assert await _recorded(server_url, postgres_url, "/v1/events", _headers(), bodies) == {"agent": (60, 60, 60.0)}


# Each request updates both agents' rows; opposite orders must not deadlock and drop runs.
OPPOSITE_ORDERS = [("a", "b"), ("b", "a")] * 30
BOTH_COUNTED = {"a": (60, 60, 60.0), "b": (60, 60, 60.0)}


async def test_event_batches_finishing_agents_in_opposite_order_are_counted(server_url, postgres_url):
    bodies = [ndjson_body(_run(first) + _run(second)) for first, second in OPPOSITE_ORDERS]
    assert await _recorded(server_url, postgres_url, "/v1/events", _headers(), bodies) == BOTH_COUNTED


async def test_trace_exports_finishing_agents_in_opposite_order_are_counted(server_url, postgres_url):
    now = recent_ns()
    bodies = [protobuf_body(_trace(first, now) + _trace(second, now)) for first, second in OPPOSITE_ORDERS]
    headers = {"Content-Type": PROTOBUF}
    assert await _recorded(server_url, postgres_url, "/v1/traces", headers, bodies) == BOTH_COUNTED
