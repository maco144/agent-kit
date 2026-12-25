"""Retention purges against legal holds and ingest at the same moment, on a real Postgres.

SQLite ignores row locks, so only Postgres shows which of two open transactions waits for the other.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.compliance import signing
from app.compliance.retention import purge_expired
from app.database import get_db
from app.main import app
from app.models import AuditRun
from app.routers import compliance
from tests.conftest import client_for, needs_postgres, new_key, new_org
from tests.test_compliance import add_runs, audit_run

pytestmark = needs_postgres


@pytest.fixture
async def sessions(postgres_url, monkeypatch):
    """Sessions on Postgres; the API uses them too."""
    engine = create_async_engine(postgres_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def postgres_db():
        async with factory() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, postgres_db)
    yield factory
    await engine.dispose()


@pytest.fixture
async def expired(sessions):
    """An org with a 7 day limit, its admin key, and the id of its one expired run."""
    async with sessions() as db:
        org, _ = await new_org(db)
        org.audit_retention_days = 7
        run = audit_run(org.id)
        await add_runs(db, run)
        return org.id, await new_key(db, org, "admin"), run[0].run_id


def pause_after(monkeypatch, module, name: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Stop inside the caller's transaction once module.name has run; returns (reached, resume)."""
    real, reached, resume = getattr(module, name), asyncio.Event(), asyncio.Event()

    async def paused(*args):
        result = await real(*args)
        reached.set()
        await resume.wait()
        return result

    monkeypatch.setattr(module, name, paused)
    return reached, resume


async def done_or_blocked(task: asyncio.Task, sessions) -> str:
    """Wait until the task has finished or waits for a lock in Postgres."""
    async with asyncio.timeout(20), sessions() as db:
        while not task.done():
            if await db.scalar(text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")):
                return "blocked"
            await db.rollback()  # pg_stat_activity does not change within a transaction
            await asyncio.sleep(0.01)
    return "done"


async def purge(sessions) -> int:
    async with sessions() as db:
        return await purge_expired(db)


async def hold(key: str, run_id: str) -> int:
    async with client_for(key) as client:
        return (await client.post("/v1/compliance/holds", json={"run_id": run_id, "reason": "case #4471"})).status_code


async def stored_runs(org_id: str, sessions) -> list[str]:
    async with sessions() as db:
        return list((await db.execute(select(AuditRun.run_id).where(AuditRun.org_id == org_id))).scalars())


async def test_a_hold_during_a_purge_is_not_accepted_for_a_run_being_deleted(sessions, expired, monkeypatch):
    org_id, key, run_id = expired
    reached, resume = pause_after(monkeypatch, signing, "sign")  # the purge has read the holds by then
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        purging = tasks.create_task(purge(sessions))
        await reached.wait()
        holding = tasks.create_task(hold(key, run_id))
        await done_or_blocked(holding, sessions)
        resume.set()

    assert (purging.result(), holding.result(), await stored_runs(org_id, sessions)) == (1, 404, [])


async def test_a_purge_waits_for_a_hold_being_created(sessions, expired, monkeypatch):
    org_id, key, run_id = expired
    reached, resume = pause_after(monkeypatch, compliance, "find_run")  # the hold is not saved yet
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        holding = tasks.create_task(hold(key, run_id))
        await reached.wait()
        purging = tasks.create_task(purge(sessions))
        await done_or_blocked(purging, sessions)
        resume.set()

    assert (purging.result(), holding.result(), await stored_runs(org_id, sessions)) == (0, 201, [run_id])


async def test_runs_arrive_while_their_org_is_being_purged(sessions, expired, monkeypatch):
    org_id, _, _ = expired
    fresh = audit_run(org_id, completed_days_ago=1, created_days_ago=1)
    reached, resume = pause_after(monkeypatch, signing, "sign")

    async def ingest():
        async with sessions() as db:
            await add_runs(db, fresh)

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        tasks.create_task(purge(sessions))
        await reached.wait()
        outcome = await done_or_blocked(tasks.create_task(ingest()), sessions)
        resume.set()

    assert (outcome, await stored_runs(org_id, sessions)) == ("done", [fresh[0].run_id])
