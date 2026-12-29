"""Billing's lock holds across processes: two sessions on a real Postgres syncing one org count its payment once."""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app import billing
from app.models import BillingAccount, BillingPayment, Organization
from tests.conftest import needs_postgres
from tests.test_billing import square  # noqa: F401  (fixture)

pytestmark = needs_postgres


async def test_parallel_syncs_count_a_payment_once(postgres_url, square):  # noqa: F811
    engines = [create_async_engine(postgres_url) for _ in range(2)]
    try:
        org_id = str(uuid.uuid4())
        async with AsyncSession(engines[0], expire_on_commit=False) as s:
            s.add(Organization(id=org_id, name="Parallel"))
            await s.commit()
            url = await billing.checkout(org_id, s)
        payment = square.pay(url)

        async def one(engine):
            async with AsyncSession(engine, expire_on_commit=False) as s:
                return await billing.sync(org_id, s, payment["id"])

        records = await asyncio.gather(*(one(e) for e in engines * 3))
        assert {r["state"] for r in records} == {"active"}
        async with AsyncSession(engines[0]) as s:
            assert await s.scalar(select(func.count()).select_from(BillingPayment).where(
                BillingPayment.org_id == org_id)) == 1
            assert (await s.get(Organization, org_id)).tier == "pro"
            assert "pending" not in await s.scalar(select(BillingAccount.record).where(BillingAccount.org_id == org_id))
    finally:
        for e in engines:
            await e.dispose()
