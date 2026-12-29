"""Migrations 008 to 013 keep existing rows. MIGRATION_TEST_DATABASE_URL runs 008 on an empty PostgreSQL database."""

from __future__ import annotations

import os
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.routers.ingest import MAX_INT32
from tests.conftest import needs_postgres

SERVER = Path(__file__).parent.parent
NOW = "2026-12-01 00:00:00"
RUN = ("INSERT INTO audit_runs (id, org_id, project, agent_name, run_id, genesis_root, final_root_hash, event_count,"
       " integrity, created_at) VALUES ('{0}', '{1}', 'p', 'a', '{2}', 'g', '{3}', 2, 'verified', '" + NOW + "')")
EVENT = ("INSERT INTO audit_events (id, run_id, org_id, event_id, event_type, actor, payload_hash, prev_root, leaf_hash,"
         " seq, timestamp, verified) VALUES ('{0}', '{1}', '{2}', '{0}', 't', 'a', 'h', 'p', 'leaf-{0}', {3}, '" + NOW + "', true)")
LOG = ("INSERT INTO cloud_event_log (id, event_id, org_id, run_id, agent_name, project, event_type, payload, occurred_at,"
       " received_at) VALUES ('{0}', '{1}', '{2}', 'r1', 'a', 'p', 't', '{{}}', '" + NOW + "', '" + NOW + "')")
ACTIVE = "INSERT INTO active_run_cache (run_id, org_id, project, agent_name, started_at) VALUES ('r1', '{0}', 'p', 'a', '" + NOW + "')"
TABLES = ("organizations", "api_keys", "audit_runs", "audit_events", "cloud_event_log", "active_run_cache")
ADDED_LATER = ("scope", "booked_cost_usd", "limits_on")  # columns that are not in 007


def _alembic(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=SERVER, capture_output=True, text=True,
                          env={**os.environ, "DATABASE_URL": url})


async def test_org_scoping_keeps_existing_rows(tmp_path):
    url = os.environ.get("MIGRATION_TEST_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'm.db'}")

    alembic = partial(_alembic, url)
    engine = create_async_engine(url, poolclass=NullPool)  # no statement cached across a schema change

    async def run(*statements: str) -> None:
        async with engine.begin() as conn:
            for statement in statements:
                await conn.execute(text(statement))

    async def dump() -> dict[str, set]:
        async with engine.connect() as conn:
            return {t: {tuple(sorted((k, str(v)) for k, v in row.items() if k not in ADDED_LATER))
                        for row in (await conn.execute(text(f"SELECT * FROM {t}"))).mappings()} for t in TABLES}

    old = alembic("upgrade", "007")
    assert old.returncode == 0, old.stderr
    await run(
        *(f"INSERT INTO organizations (id, name, created_at) VALUES ('{o}', '{o}', '{NOW}')" for o in ("A", "B")),
        f"INSERT INTO api_keys (id, org_id, name, key_prefix, key_hash, created_at) VALUES ('k', 'A', 'k', 'p', 'h', '{NOW}')",
        RUN.format("1", "A", "r1", "leaf-e1"), EVENT.format("e0", "r1", "A", 0), EVENT.format("e1", "r1", "A", 1),
        EVENT.format("e2", "r1", "B", 2),  # stored under A's run by a server that did not check
        RUN.format("2", "A", "r2", "leaf-f1"), EVENT.format("f0", "r2", "B", 0), EVENT.format("f1", "r2", "B", 1),  # all B's
        RUN.format("3", "A", "r3", "leaf-g0"), EVENT.format("g0", "r3", "A", 0),
        LOG.format("1", "e0", "A"), ACTIVE.format("A"),
    )
    before = await dump()

    new = alembic("upgrade", "head")
    assert new.returncode == 0, new.stderr
    after = await dump()
    for table in set(TABLES) - {"audit_runs"}:
        assert before[table] <= after[table], table
    async with engine.connect() as conn:
        assert (await conn.execute(text("SELECT scope FROM api_keys"))).scalar_one() == "ingest"
        assert not any((await conn.execute(text("SELECT limits_on FROM organizations"))).scalars())  # plans off
        runs = (await conn.execute(text(
            "SELECT run_id, org_id, final_root_hash, event_count, integrity FROM audit_runs ORDER BY run_id, org_id"))).all()
    assert runs == [
        ("r1", "A", "leaf-e1", 2, "pending"), ("r1", "B", "", 1, "pending"),
        ("r2", "A", "", 0, "pending"), ("r2", "B", "leaf-f1", 2, "pending"),
        ("r3", "A", "leaf-g0", 2, "verified"),  # untouched
    ]

    # Another org may reuse an id; the same org may not
    await run(LOG.format("2", "e0", "B"), ACTIVE.format("B"), EVENT.format("x0", "r1", "B", 0))
    for duplicate in (RUN.format("9", "A", "r1", "f"), LOG.format("9", "e0", "A"), ACTIVE.format("A"), EVENT.format("9", "r1", "A", 1)):
        with pytest.raises(IntegrityError):
            await run(duplicate)

    shared = await dump()
    assert alembic("downgrade", "007").returncode != 0  # shared ids cannot go back
    assert await dump() == shared
    await run("DELETE FROM audit_events WHERE org_id = 'B'",
              *(f"DELETE FROM {t} WHERE org_id = 'B'" for t in ("audit_runs", "cloud_event_log", "active_run_cache")))
    back = alembic("downgrade", "007")
    assert back.returncode == 0, back.stderr
    await engine.dispose()


async def _create_database(postgres_url: str, name: str) -> str:
    admin = create_async_engine(postgres_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f"CREATE DATABASE {name}"))
    await admin.dispose()
    return make_url(postgres_url).set(database=name).render_as_string(hide_password=False)


async def _run_rows(engine: AsyncEngine) -> list[list[dict]]:
    async with engine.connect() as conn:
        return [[dict(r) for r in (await conn.execute(text(f"SELECT * FROM {t} ORDER BY org_id"))).mappings()]
                for t in ("active_run_cache", "agent_metric_snapshots")]


@pytest.mark.parametrize("database", ["sqlite", pytest.param("postgres", marks=needs_postgres)])
async def test_budget_day_split_keeps_existing_rows(database, tmp_path, request):
    url = f"sqlite+aiosqlite:///{tmp_path / 'm.db'}"
    if database == "postgres":
        url = await _create_database(request.getfixturevalue("postgres_url"), "day_split_migration")
    engine = create_async_engine(url, poolclass=NullPool)
    assert (old := _alembic(url, "upgrade", "009")).returncode == 0, old.stderr
    async with engine.begin() as conn:
        await conn.execute(text(ACTIVE.format("A")))
        await conn.execute(text(f"UPDATE active_run_cache SET cost_so_far_usd = 5, last_event_at = '{NOW}'"))
        await conn.execute(text("INSERT INTO agent_metric_snapshots (id, org_id, project, agent_name, bucket, cost_usd)"
                                f" VALUES ('1', 'A', 'p', 'a', '{NOW}', 1.5)"))
    before = await _run_rows(engine)

    assert (new := _alembic(url, "upgrade", "011")).returncode == 0, new.stderr
    (run,), (snapshot,) = before
    assert await _run_rows(engine) == [[{**run, "booked_cost_usd": 0.0}], [{**snapshot, "budget_shift_usd": 0.0}]]

    assert (back := _alembic(url, "downgrade", "009")).returncode == 0, back.stderr
    assert await _run_rows(engine) == before
    await engine.dispose()


@needs_postgres
@pytest.mark.parametrize("old, new, tables, columns", [
    ("008", "009", ("active_run_cache", "agent_metric_snapshots"), ("input_tokens", "output_tokens")),
    ("009", "010", ("agent_metric_snapshots",), ("total_turns", "total_duration_ms")),
])
async def test_64_bit_totals_keep_existing_rows(postgres_url, old, new, tables, columns):
    first, second = columns
    url = await _create_database(postgres_url, f"bigint_migration_{new}")
    engine = create_async_engine(url, poolclass=NullPool)
    rows = partial(_run_rows, engine)

    async def add(count: int) -> None:
        async with engine.begin() as conn:
            for table in tables:
                await conn.execute(text(f"UPDATE {table} SET {first} = {first} + {count},"
                                        f" {second} = {second} + {count} WHERE org_id = 'B'"))

    assert (start := _alembic(url, "upgrade", old)).returncode == 0, start.stderr
    async with engine.begin() as conn:
        for org, total in (("A", MAX_INT32), ("B", 7)):
            await conn.execute(text(ACTIVE.format(org)))
            await conn.execute(text(
                "INSERT INTO agent_metric_snapshots (id, org_id, project, agent_name, bucket, runs_total, cost_usd)"
                f" VALUES ('{org}', '{org}', 'p', 'a', '{NOW}', 3, 1.5)"))
            for table in tables:
                await conn.execute(text(f"UPDATE {table} SET {first} = {total}, {second} = {total - 1}"
                                        f" WHERE org_id = '{org}'"))
    before = await rows()

    assert (up := _alembic(url, "upgrade", new)).returncode == 0, up.stderr
    assert await rows() == before
    await add(MAX_INT32)  # did not fit before
    large = await rows()

    refused = _alembic(url, "downgrade", old)
    assert refused.returncode != 0 and "integer out of range" in refused.stderr
    assert await rows() == large

    await add(-MAX_INT32)
    assert (back := _alembic(url, "downgrade", old)).returncode == 0, back.stderr
    assert await rows() == before
    await engine.dispose()


@pytest.mark.parametrize("database", ["sqlite", pytest.param("postgres", marks=needs_postgres)])
async def test_acknowledged_budget_alerts_whose_budget_closed_before_013_stay_quiet(database, tmp_path, request):
    url = f"sqlite+aiosqlite:///{tmp_path / 'm.db'}"
    if database == "postgres":
        url = await _create_database(request.getfixturevalue("postgres_url"), "acked_budget_alerts")
    engine = create_async_engine(url, poolclass=NullPool)
    assert (old := _alembic(url, "upgrade", "012")).returncode == 0, old.stderr
    earlier = "2026-11-30 00:00:00"
    firings = {  # id: rule, state, budget, fired_at
        "open": ("budget", "acked", "tripped", NOW), "earlier-trip": ("budget", "acked", "tripped", earlier),
        "closed": ("budget", "acked", "closed", earlier), "firing": ("budget", "firing", "closed", earlier),
        "cost": ("cost", "acked", "closed", earlier),
    }
    async with engine.begin() as conn:
        for budget, tripped_at in (("tripped", f"'{NOW}'"), ("closed", "NULL")):
            await conn.execute(text("INSERT INTO budgets (id, org_id, name, period, limit_usd, tripped_at, created_at,"
                                    f" updated_at) VALUES ('{budget}', 'A', 'b', 'daily', 1, {tripped_at}, '{NOW}', '{NOW}')"))
        for rule, rule_type in (("budget", "budget_exceeded"), ("cost", "cost_anomaly")):
            await conn.execute(text("INSERT INTO alert_rules (id, org_id, name, type, config, channel_ids, created_at,"
                                    f" updated_at) VALUES ('{rule}', 'A', 'r', '{rule_type}', '{{}}', '[]', '{NOW}', '{NOW}')"))
        for firing, (rule, state, budget, fired_at) in firings.items():
            await conn.execute(text("INSERT INTO alert_firings (id, rule_id, org_id, state, fired_at, context) VALUES"
                                    f" ('{firing}', '{rule}', 'A', '{state}', '{fired_at}', '{{\"budget_id\": \"{budget}\"}}')"))

    assert (new := _alembic(url, "upgrade", "013")).returncode == 0, new.stderr
    async with engine.connect() as conn:
        rows = (await conn.execute(text("SELECT id, state, resolved_at IS NOT NULL FROM alert_firings ORDER BY id"))).all()
    assert [tuple(row) for row in rows] == [
        ("closed", "resolved", True), ("cost", "acked", False), ("earlier-trip", "resolved", True),
        ("firing", "firing", False), ("open", "acked", False),  # it resolves when its budget closes
    ]
    assert (back := _alembic(url, "downgrade", "012")).returncode == 0, back.stderr
    await engine.dispose()
