"""Square hosted checkout for pro, against tests/fake_square.py. Never calls the real Square."""

from __future__ import annotations

import time

import pytest
from sqlalchemy import select

from app import billing, plans
from app.models import BillingAccount, Organization
from tests import fake_square
from tests.conftest import _TestSession, client_for, new_key, new_org
from tests.fake_square import FakeSquare, event, signed


@pytest.fixture
def square(monkeypatch):
    for k, v in fake_square.ENV.items():
        monkeypatch.setenv(k, v)
    fake = FakeSquare()
    monkeypatch.setattr(billing, "_transport", fake)
    monkeypatch.setattr(billing, "_last_sweep", None)
    return fake


@pytest.fixture
async def admin(db):
    org, _ = await new_org(db, "Buyer")
    key = await new_key(db, org, scope="admin")
    async with client_for(key) as c:
        yield org.id, c


async def tier(org_id: str) -> str:
    async with _TestSession() as s:
        return (await s.get(Organization, org_id)).tier


async def buy(square, client, **pay):
    resp = await client.post("/v1/billing/checkout")
    assert resp.status_code == 200, resp.text
    assert "Square business name" in resp.json()["statement_note"]
    return square.pay(resp.json()["url"], **pay)


async def hook(client, kind, thing):
    resp = await client.post("/v1/billing/square", **event(kind, thing))
    assert resp.status_code == 200, resp.text


async def sweep():
    async with _TestSession() as s:
        await billing.sweep(s)


async def test_everything_off_without_settings(admin, monkeypatch):
    for k in fake_square.ENV:
        monkeypatch.delenv(k, raising=False)
    org_id, client = admin
    for path in ("", "/checkout", "/cancel", "/square"):
        resp = await (client.get if not path else client.post)(f"/v1/billing{path}")
        assert resp.status_code == 404
    async with _TestSession() as s:
        await billing.tick(s)  # nothing to do, nothing called
    assert await tier(org_id) == "free"


async def test_buy_renew_and_cancel(square, admin):
    org_id, client = admin
    payment = await buy(square, client)
    assert await tier(org_id) == "free"  # the page alone changes nothing
    await hook(client, "payment", payment)
    assert await tier(org_id) == "pro"
    sub = next(iter(square.subs.values()))
    square.renew(sub)
    await hook(client, "subscription", sub)
    assert (await client.get("/v1/billing")).json()["state"] == "active"
    assert (await client.post("/v1/billing/cancel")).json()["state"] == "ending"
    assert await tier(org_id) == "pro"  # until the end of what was paid for


async def test_a_bad_signature_is_refused(square, admin):
    org_id, client = admin
    payment = await buy(square, client)
    req = event("payment", payment)
    req["headers"] = {"x-square-hmacsha256-signature": "AAAA"}
    assert (await client.post("/v1/billing/square", **req)).status_code == 401
    assert (await client.post("/v1/billing/square", content=req["content"])).status_code == 401
    assert await tier(org_id) == "free"


async def test_a_repeated_event_counts_once(square, admin, db):
    org_id, client = admin
    payment = await buy(square, client)
    for _ in range(3):
        await hook(client, "payment", payment)
    assert await tier(org_id) == "pro"
    # Another org cannot claim the same payment
    other, _ = await new_org(db, "Other")
    await db.commit()
    async with _TestSession() as s:
        row = await billing._lock(other.id, s)
        row.record = {"pending": {"order_id": payment["order_id"], "link_id": "x", "url": "u", "asked_at": time.time()}}
        await s.commit()
        await billing.sync(other.id, s, payment["id"])
    assert await tier(other.id) == "free"


async def _record(org_id: str) -> dict:
    async with _TestSession() as s:
        return await s.scalar(select(BillingAccount.record).where(BillingAccount.org_id == org_id)) or {}


async def test_another_products_event_is_ignored(square, admin):
    org_id, client = admin
    stranger = {"id": "pay_x", "status": "COMPLETED", "order_id": "order_x", "customer_id": "C2"}
    await hook(client, "payment", stranger)
    await hook(client, "subscription", {"id": "sub_x", "customer_id": "C2"})
    await hook(client, "refund", {"id": "ref_x", "payment_id": "pay_unknown"})
    resp = await client.post("/v1/billing/square", **signed({"type": "dispute.created", "data": {"object": {
        "dispute": {"id": "dsp_missing"}}}}))
    assert resp.status_code == 200
    assert await tier(org_id) == "free"


async def test_a_refund_takes_the_plan_back(square, admin):
    org_id, client = admin
    payment = await buy(square, client)
    await hook(client, "payment", payment)
    refund = square.refund(payment)
    await hook(client, "refund", refund)
    assert await tier(org_id) == "free"
    assert next(iter(square.subs.values())).get("canceled_date")


async def test_a_lost_dispute_on_a_renewal_ends_the_plan(square, admin, caplog):
    org_id, client = admin
    await hook(client, "payment", await buy(square, client))
    sub = next(iter(square.subs.values()))
    invoice = square.renew(sub)
    invoice["order_id"] = "order_renewal"
    renewal = {"id": "pay_renewal", "status": "COMPLETED", "order_id": "order_renewal", "customer_id": "CUST"}
    square.payments[renewal["id"]] = renewal
    stranger = {"id": "pay_other_product", "status": "COMPLETED", "order_id": "order_elsewhere", "customer_id": "CUST"}
    square.payments[stranger["id"]] = stranger
    await hook(client, "dispute", square.dispute(stranger, "LOST"))  # same buyer, another product: not ours
    assert await tier(org_id) == "pro"
    dispute = square.dispute(renewal)
    resp = await client.post("/v1/billing/square", **signed({"type": "dispute.created", "data": {"object": {
        "dispute": dispute}}}))
    assert resp.status_code == 200
    assert await tier(org_id) == "pro"  # open: an alarm with the date to answer by, and the plan stays
    assert f"answer by {dispute['due_at']}" in caplog.text and not sub.get("canceled_date")
    dispute["state"] = "LOST"
    await hook(client, "dispute", dispute)
    assert await tier(org_id) == "free"
    assert sub.get("canceled_date") and "plan ended" in caplog.text


@pytest.mark.parametrize("end", ["WON", "INQUIRY_CLOSED"])
async def test_a_dispute_won_or_closed_changes_nothing(square, admin, caplog, end):
    org_id, client = admin
    payment = await buy(square, client)
    await hook(client, "payment", payment)
    dispute = square.dispute(payment, "INQUIRY_EVIDENCE_REQUIRED" if end == "INQUIRY_CLOSED" else "EVIDENCE_REQUIRED")
    await hook(client, "dispute", dispute)
    dispute["state"] = end
    await hook(client, "dispute", dispute)
    await sweep()
    assert await tier(org_id) == "pro"
    assert not next(iter(square.subs.values())).get("canceled_date")
    assert caplog.text.count("BILLING ALARM") == 1  # the open dispute only


async def test_a_lost_dispute_is_found_also_when_its_webhook_is_lost(square, admin, caplog):
    org_id, client = admin
    payment = await buy(square, client)
    await hook(client, "payment", payment)
    dispute = square.dispute(payment)  # no webhook
    await sweep()
    assert await tier(org_id) == "pro"
    assert "answer by" in caplog.text
    await sweep()  # once per state
    assert caplog.text.count("answer by") == 1
    dispute["state"] = "ACCEPTED"
    await sweep()
    assert await tier(org_id) == "free"
    assert next(iter(square.subs.values())).get("canceled_date")
    assert caplog.text.count("plan ended") == 1
    await sweep()
    assert caplog.text.count("plan ended") == 1
    # Buying again works, and the old dispute does not end the new plan
    await hook(client, "payment", await buy(square, client))
    assert await tier(org_id) == "pro"
    await sweep()
    assert await tier(org_id) == "pro"


async def test_a_dispute_on_an_earlier_purchase_leaves_a_newer_plan(square, admin, caplog):
    org_id, client = admin
    first = await buy(square, client)
    await hook(client, "payment", first)
    await hook(client, "refund", square.refund(first))
    await hook(client, "payment", await buy(square, client))
    assert await tier(org_id) == "pro"
    await hook(client, "dispute", square.dispute(first, "LOST"))
    assert await tier(org_id) == "pro"
    assert "an earlier purchase" in caplog.text
    assert not list(square.subs.values())[-1].get("canceled_date")
    # A renewal of the earlier subscription too
    old = next(iter(square.subs.values()))
    square.renew(old)["order_id"] = "order_old_renewal"
    old_renewal = {"id": "pay_old_renewal", "status": "COMPLETED", "order_id": "order_old_renewal",
                   "customer_id": "CUST"}
    square.payments[old_renewal["id"]] = old_renewal
    caplog.clear()
    await hook(client, "dispute", square.dispute(old_renewal, "LOST"))
    assert await tier(org_id) == "pro"
    assert "an earlier purchase" in caplog.text


@pytest.mark.parametrize("money", [{"amount": 1, "currency": "USD"}, {"amount": 4_900, "currency": "EUR"}])
async def test_a_wrong_amount_or_currency_does_not_count(square, admin, caplog, money):
    org_id, client = admin
    await hook(client, "payment", await buy(square, client, money=money))
    assert await tier(org_id) == "free"
    assert "BILLING ALARM" in caplog.text


async def test_a_subscription_never_found(square, admin, caplog, monkeypatch):
    org_id, client = admin
    payment = await buy(square, client, subscribe=False)
    await hook(client, "payment", payment)
    assert await tier(org_id) == "pro"  # paid for, while we look
    monkeypatch.setattr(billing, "ALARM_SECONDS", -1)
    monkeypatch.setattr(billing, "_today", lambda: fake_square.datetime.now(fake_square.UTC).date()
                        + fake_square.timedelta(days=60))
    await sweep()
    assert "no subscription found" in caplog.text
    assert await tier(org_id) == "pro"  # Square may be charging them: kept however long it takes
    assert (await client.post("/v1/billing/cancel")).json()["state"] == "ending"
    # When it turns up, it is cancelled at once
    sub = square.subscribe(next(iter(square.links.values())))
    await sweep()
    assert sub.get("canceled_date")


async def test_another_org_is_unaffected(square, admin, db):
    org_id, client = admin
    other, _ = await new_org(db, "Bystander")
    await db.commit()
    await hook(client, "payment", await buy(square, client))
    assert (await tier(org_id), await tier(other.id)) == ("pro", "free")


async def test_closing_sales_closes_open_pages_and_keeps_customers(square, admin, monkeypatch, db):
    org_id, client = admin
    await hook(client, "payment", await buy(square, client))
    other, _ = await new_org(db, "Undecided")
    key = await new_key(db, other, scope="admin")
    async with client_for(key) as theirs:
        assert (await theirs.post("/v1/billing/checkout")).status_code == 200
        monkeypatch.delenv("AGENTKIT_SALES_OPEN")
        assert (await theirs.post("/v1/billing/checkout")).status_code == 403
        assert "price" not in (await theirs.get("/v1/billing")).json()
    async with _TestSession() as s:
        await billing.tick(s)
    assert len(square.links) == 1  # the paid one is left; the unpaid page is closed
    assert await tier(org_id) == "pro"


async def test_a_customer_cannot_raise_their_own_plan(square, admin):
    org_id, client = admin
    resp = await client.patch("/v1/support/tier", json={"tier": "free", "plan_metadata": {
        "tier": "pro", "payment_id": "pay_1", "subscription_id": "sub_1", "price_cents": 1}})
    assert resp.status_code == 200
    assert (await client.patch("/v1/support/tier", json={"tier": "pro"})).status_code == 403
    await sweep()
    assert await tier(org_id) == "free"
    assert (await client.get("/v1/billing")).json()["state"] == "none"


async def test_an_operator_tier_is_not_taken_back(square, admin, db):
    org_id, client = admin
    payment = await buy(square, client)
    await hook(client, "payment", payment)
    org = await db.get(Organization, org_id)
    await plans.set_tier(org, "enterprise", db)
    await hook(client, "refund", square.refund(payment))
    assert await tier(org_id) == "enterprise"


@pytest.mark.parametrize("url", [
    "https://agentkit.eudaimonia.win/v1/billing/square", "https://www.eudaimonia.win/x", "http://eudaimonia.win",
    "https://AGENTKIT.EUDAIMONIA.WIN", "https://agentkit.eudaimonia.win:8443/x", "https://agentkit.eudaimonia.win./x",
    "https://user@agentkit.eudaimonia.win/x", "https://user:pw@www.eudaimonia.win.:443/x", "agentkit.eudaimonia.win",
])
async def test_the_sandbox_is_refused_on_the_public_site(square, monkeypatch, url):
    monkeypatch.setenv("SQUARE_WEBHOOK_URL", url)
    assert billing.settings() is None
    monkeypatch.setenv("SQUARE_WEBHOOK_URL", fake_square.ENV["SQUARE_WEBHOOK_URL"])
    monkeypatch.setenv("AGENTKIT_PUBLIC_URL", url)
    assert billing.settings() is None
    monkeypatch.setenv("SQUARE_ENVIRONMENT", "production")
    assert billing.settings() is not None


async def test_square_down_changes_nothing(square, admin):
    org_id, client = admin
    payment = await buy(square, client)
    square.down = True
    assert (await client.post("/v1/billing/square", **event("payment", payment))).status_code == 503
    assert await tier(org_id) == "free"
    square.down = False
    await sweep()  # the sweep finds what the webhook could not
    assert await tier(org_id) == "pro"


async def test_buying_again_after_a_refund(square, admin):
    org_id, client = admin
    first = await buy(square, client)
    await hook(client, "payment", first)
    await hook(client, "refund", square.refund(first))
    assert await tier(org_id) == "free"
    await hook(client, "payment", await buy(square, client))
    assert await tier(org_id) == "pro"


async def test_the_operator_can_take_pro_from_a_paying_org(square, admin, db):
    org_id, client = admin
    await hook(client, "payment", await buy(square, client))
    org = await db.get(Organization, org_id)
    await db.refresh(org)
    await plans.set_tier(org, "free", db)
    await sweep()
    assert await tier(org_id) == "free"


async def test_cancel_closes_an_open_checkout_page(square, admin):
    org_id, client = admin
    assert (await client.post("/v1/billing/checkout")).status_code == 200
    await client.post("/v1/billing/cancel")
    assert not square.links


async def test_the_operator_attaches_a_subscription_found_by_hand(square, admin, db):
    org_id, client = admin
    await hook(client, "payment", await buy(square, client, subscribe=False))
    sub = square.subscribe(next(iter(square.links.values())))
    sub["created_at"] = "2020-01-01T00:00:00Z"  # too early for the sync to take it
    await sweep()
    assert (await _record(org_id)).get("subscription_id") is None
    other, _ = await new_org(db, "Other")
    await db.commit()
    async with _TestSession() as s:
        with pytest.raises(ValueError):
            await billing.attach_subscription(other.id, sub["id"], s)  # no paid checkout there
        strangers = square.subscribe(next(iter(square.links.values())), customer="SOMEONE_ELSE")
        with pytest.raises(ValueError):
            await billing.attach_subscription(org_id, strangers["id"], s)  # another customer's
        record = await billing.attach_subscription(org_id, sub["id"], s)
    assert record["subscription_id"] == sub["id"] and record["state"] == "active"
    assert record["until"] == sub["charged_through_date"]


async def test_two_orgs_of_one_customer_each_get_their_own_subscription(square, admin, db, caplog):
    org_id, client = admin
    other, _ = await new_org(db, "Second")
    key = await new_key(db, other, scope="admin")
    async with client_for(key) as theirs:
        mine = await buy(square, client, subscribe=False)
        await hook(client, "payment", mine)
        theirs_paid = await buy(square, theirs, subscribe=False)
        await hook(theirs, "payment", theirs_paid)
    links = list(square.links.values())
    sub_mine, sub_theirs = square.subscribe(links[0]), square.subscribe(links[1])
    mine["created_at"], sub_mine["created_at"] = "2030-01-01T00:00:00Z", "2030-01-01T00:00:05Z"
    theirs_paid["created_at"], sub_theirs["created_at"] = "2030-01-01T00:10:00Z", "2030-01-01T00:10:05Z"
    async with _TestSession() as s:
        for org, paid in ((org_id, mine), (other.id, theirs_paid)):
            row = await billing._lock(org, s)
            at = billing._timestamp(paid["created_at"])
            row.record = {**row.record, "paid_at": at, "asked_at": at - 30}
            await s.commit()
    await sweep()
    assert (await _record(org_id))["subscription_id"] == sub_mine["id"]  # not the newer one
    assert (await _record(other.id))["subscription_id"] == sub_theirs["id"]


async def test_a_subscription_as_close_to_two_payments_is_not_taken(square, admin, db, caplog):
    org_id, client = admin
    other, _ = await new_org(db, "Second")
    key = await new_key(db, other, scope="admin")
    async with client_for(key) as theirs:
        await hook(client, "payment", await buy(square, client, subscribe=False, customer="TWIN"))
        await hook(theirs, "payment", await buy(square, theirs, subscribe=False, customer="TWIN"))
    square.subscribe(next(iter(square.links.values())), customer="TWIN")
    async with _TestSession() as s:
        for org in (org_id, other.id):
            row = await billing._lock(org, s)
            row.record = {**row.record, "paid_at": 1_000.0}
            await s.commit()
    await sweep()
    assert (await _record(org_id)).get("subscription_id") is None
    assert (await _record(other.id)).get("subscription_id") is None
    assert "none attached" in caplog.text
    assert (await tier(org_id), await tier(other.id)) == ("pro", "pro")


async def test_the_price_saved_with_the_checkout_counts(square, admin, monkeypatch):
    org_id, client = admin
    payment = await buy(square, client)
    monkeypatch.setitem(plans.PLANS, "pro", plans.Plan(monthly_runs=100_000, price_cents=5_900))
    await hook(client, "payment", payment)
    assert await tier(org_id) == "pro"


async def test_a_partly_refunded_renewal_takes_the_month_back(square, admin):
    org_id, client = admin
    await hook(client, "payment", await buy(square, client))
    sub = next(iter(square.subs.values()))
    square.renew(sub)["status"] = "PARTIALLY_REFUNDED"
    await hook(client, "subscription", sub)
    assert await tier(org_id) == "free"
    assert sub.get("canceled_date")
