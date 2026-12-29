"""
Paying for the pro plan through Square's hosted checkout. Off unless every SQUARE_* setting below is there (see
docs/billing.md); off, the server behaves as without this module: no prices, no checkout, no sweep, and the
/v1/billing routes answer 404. The SDK and self-hosted servers never need it.

Square is the only source of truth. A webhook and the hourly sweep do the same thing: sync(), which reads the org's
payment, subscription and newest invoice back from Square and works out the plan from them. What a webhook says is
never trusted, only what it is about, so repeated, late and out-of-order events change nothing. If Square cannot be
reached nobody's plan changes. Card data never reaches this server.

All of Rising Sun's products share one Square account. Anything not matched to one of our own checkouts (by the order
id we saved, never by the note) is ignored without error. A payment counts once: billing_payments.payment_id is the
primary key. Billing state lives in billing_accounts and billing_payments only, never in organizations.plan_metadata.

    SQUARE_ENVIRONMENT      "sandbox" or "production"; sandbox is refused on the public site
    SQUARE_ACCESS_TOKEN, SQUARE_LOCATION_ID
    SQUARE_PLAN_VARIATION   Square subscription plan variation for pro, monthly
    SQUARE_WEBHOOK_KEY      signature key of the webhook
    SQUARE_WEBHOOK_URL      exactly as registered with Square
    AGENTKIT_SALES_OPEN=1   new checkouts allowed. Without it unpaid checkout pages are closed within a worker cycle,
                            and those who already pay are still followed.
    AGENTKIT_PUBLIC_URL     where checkout returns to (default https://agentkit.eudaimonia.win)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import insert
from app.models import BillingAccount, BillingPayment, Organization
from app.plans import PLANS, set_tier

logger = logging.getLogger("agentkit.cloud.billing")

PAID_TIER, FREE_TIER = "pro", "free"
CURRENCY = "USD"
GRACE_DAYS = 14  # a failed renewal keeps the plan this long
LINK_DAYS = 3  # an unpaid checkout page is closed after this, or within a worker cycle once sales are closed
REUSE_SECONDS = 3600
SWEEP_SECONDS = 3600
ALARM_SECONDS = 1800  # a payment without a subscription after this raises an alarm at every sweep; the plan stays
API_VERSION = "2026-11-18"
HOSTS = {"sandbox": "https://connect.squareupsandbox.com", "production": "https://connect.squareup.com"}
PUBLIC_HOSTS = ("eudaimonia.win",)  # and every name under it: sandbox is refused on these
LIVE = ("active", "ending", "past_due")  # states that include the paid plan
# Square's dispute states. Only a lost or accepted one ends the plan; won or closed ones change nothing.
DISPUTE_LOST = ("LOST", "ACCEPTED")
DISPUTE_CLOSED = ("WON", "INQUIRY_CLOSED", *DISPUTE_LOST)
STATEMENT_NOTE = "Your card statement shows Rising Sun's Square business name, not agent-kit."

Record = dict[str, Any]

_transport: httpx.AsyncBaseTransport | None = None  # replaced in tests
_last_sweep: float | None = None
_not_ours: set[str] = set()  # disputes on the shared account found to be another product's


class SquareError(Exception):
    """Square refused or could not be reached."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AlreadyPaid(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    host: str
    token: str
    location: str
    variation: str
    webhook_key: str
    webhook_url: str
    site: str


def is_public(url: str) -> bool:
    """True for any address on the public site, however it is written; also for one that cannot be read."""
    try:
        host = urlsplit(url.strip()).hostname
    except ValueError:
        return True
    if not host:
        return True
    host = host.lower().rstrip(".")
    return any(host == h or host.endswith("." + h) for h in PUBLIC_HOSTS)


def settings() -> Settings | None:
    """None unless everything is set: half a setup must not take money."""
    e = os.environ.get
    env = e("SQUARE_ENVIRONMENT", "").strip()
    needed = [e(f"SQUARE_{n}", "").strip() for n in
              ("ACCESS_TOKEN", "LOCATION_ID", "PLAN_VARIATION", "WEBHOOK_KEY", "WEBHOOK_URL")]
    if env not in HOSTS or not all(needed):
        return None
    token, location, variation, key, url = needed
    site = e("AGENTKIT_PUBLIC_URL", "").strip().rstrip("/") or f"https://agentkit.{PUBLIC_HOSTS[0]}"
    if env == "sandbox" and (is_public(url) or is_public(site)):
        logger.warning("Billing off: SQUARE_ENVIRONMENT=sandbox on the public site")
        return None
    return Settings(HOSTS[env], token, location, variation, key, url, site)


def sales_open() -> bool:
    """A switch of its own: closing sales keeps following those who already pay."""
    return settings() is not None and os.environ.get("AGENTKIT_SALES_OPEN", "").strip() == "1"


def alarm(message: str, *args: Any) -> None:
    logger.error("BILLING ALARM: " + message, *args)


async def _square(method: str, path: str, body: dict[str, Any] | None = None, **params: str) -> dict[str, Any]:
    s = settings()
    if s is None:
        raise SquareError("not set up")
    try:
        async with httpx.AsyncClient(base_url=s.host, timeout=10, transport=_transport) as http:
            r = await http.request(method, path, json=body, params=params or None, headers={
                "Authorization": f"Bearer {s.token}", "Square-Version": API_VERSION})
        data = r.json() if r.content else {}
    except (httpx.HTTPError, ValueError) as exc:
        raise SquareError(f"{method} {path}: {type(exc).__name__}") from exc
    if r.status_code >= 400:
        codes = ", ".join(str(e.get("code")) for e in data.get("errors", []))
        raise SquareError(f"{method} {path}: {r.status_code} {codes}", r.status_code)
    return data


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


async def _lock(org_id: str, db: AsyncSession) -> BillingAccount:
    """The org's billing row, locked until the caller commits: holds across the api and worker processes."""
    await db.execute(insert(BillingAccount, db).values(org_id=org_id, record={}, updated_at=datetime.utcnow())
                     .on_conflict_do_nothing())
    query = (select(BillingAccount).where(BillingAccount.org_id == org_id).with_for_update()
             .execution_options(populate_existing=True))
    return (await db.execute(query)).scalar_one()


async def _records(db: AsyncSession) -> dict[str, Record]:
    return {r.org_id: r.record for r in (await db.execute(select(BillingAccount))).scalars()}


async def _claim_payment(org_id: str, payment_id: str, db: AsyncSession) -> bool:
    """True if this payment is this org's. The primary key gives a payment id to one org, once."""
    try:
        async with db.begin_nested():
            db.add(BillingPayment(payment_id=payment_id, org_id=org_id))
        return True
    except IntegrityError:
        holder = await db.scalar(select(BillingPayment.org_id).where(BillingPayment.payment_id == payment_id))
        return holder == org_id


# ---------------------------------------------------------------------------
# Reading Square
# ---------------------------------------------------------------------------


def _today() -> date:
    return datetime.now(UTC).date()


def _timestamp(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _refunded(payment: dict[str, Any]) -> bool:
    paid = (payment.get("amount_money") or {}).get("amount") or 0
    back = (payment.get("refunded_money") or {}).get("amount") or 0
    return paid > 0 and back > 0  # any refund of the checkout payment takes the plan back


def _price() -> dict[str, Any]:
    return {"amount": PLANS[PAID_TIER].price_cents, "currency": CURRENCY}


def _right_amount(payment: dict[str, Any], price: dict[str, Any]) -> bool:
    """The payment is the price saved with its checkout: a price changed since does not undo a purchase."""
    money = payment.get("amount_money") or {}
    return money.get("amount") == price["amount"] and money.get("currency") == price["currency"]


async def _order_payments(order_id: str, payment_id: str | None) -> list[dict[str, Any]]:
    """The payments on this checkout's order. The order id alone decides: it comes from our own saved checkout."""
    ids = [payment_id] if payment_id else []
    order = (await _square("GET", f"/v2/orders/{order_id}")).get("order", {})
    ids += [t.get("payment_id") or t["id"] for t in order.get("tenders") or []]
    payments = [(await _square("GET", f"/v2/payments/{i}"))["payment"] for i in dict.fromkeys(ids)]
    return [p for p in payments if p.get("order_id") == order_id]


async def _find_subscription(org_id: str, record: Record, db: AsyncSession) -> str | None:
    """
    The subscription this checkout started. Square links the two only through the customer, and one customer may
    pay for several orgs: the subscription created closest to this org's payment is taken, unless another org of the
    same customer, paid and still without one, could be its owner too. Then nothing is taken, as a wrong one could
    be cancelled for the other org, and the "no subscription found" alarm asks the operator to attach it by hand.
    """
    s = settings()
    if s is None or not record.get("customer_id"):
        return None
    found = (await _square("POST", "/v2/subscriptions/search", {"query": {"filter": {
        "customer_ids": [record["customer_id"]], "location_ids": [s.location]}}})).get("subscriptions") or []
    records = await _records(db)
    taken = {r.get("subscription_id") for o, r in records.items() if o != org_id}
    fits = [x for x in found if x["id"] not in taken and x.get("plan_variation_id") == s.variation
            and _timestamp(x["created_at"]) >= record["asked_at"] - 60]
    if not fits:
        return None
    best = min(fits, key=lambda x: abs(_timestamp(x["created_at"]) - record["paid_at"]))
    created = _timestamp(best["created_at"])
    rivals = [o for o, r in records.items() if o != org_id and r.get("state") in LIVE and r.get("payment_id")
              and not r.get("subscription_id") and r.get("customer_id") == record["customer_id"]
              and created >= r["asked_at"] - 60]
    if rivals:
        logger.warning("Billing: subscription %s may be org %s's or org %s's; none attached", best["id"], org_id,
                       ", ".join(rivals))
        return None
    return best["id"]


async def _subscription(sub_id: str) -> dict[str, Any]:
    return (await _square("GET", f"/v2/subscriptions/{sub_id}"))["subscription"]


async def _cancel_subscription(sub: dict[str, Any]) -> None:
    if sub["status"] in ("ACTIVE", "PENDING") and not sub.get("canceled_date"):
        await _square("POST", f"/v2/subscriptions/{sub['id']}/cancel")


def _unpaid_since(invoice: dict[str, Any] | None) -> date | None:
    if not invoice or invoice.get("status") not in ("UNPAID", "PARTIALLY_PAID", "FAILED"):
        return None
    due = [p["due_date"] for p in invoice.get("payment_requests") or [] if p.get("due_date")]
    since = date.fromisoformat(min(due) if due else invoice["created_at"][:10])
    return since if since < _today() else None  # Square may still be charging the card today


async def _read_subscription(record: Record) -> Record:
    """*record* with state, until and pay_url as Square has them now."""
    sub = await _subscription(record["subscription_id"])
    if record.get("cancel_asked"):
        await _cancel_subscription(sub)
        sub = await _subscription(record["subscription_id"])
    invoices = sub.get("invoice_ids") or []
    invoice = (await _square("GET", f"/v2/invoices/{invoices[0]}"))["invoice"] if invoices else None
    since = _unpaid_since(invoice)
    until, pay_url = sub.get("charged_through_date"), None
    if invoice and invoice.get("status") in ("REFUNDED", "PARTIALLY_REFUNDED"):
        # A refunded renewal takes back the month it paid for; any refund, as for the checkout payment
        state, until = "refunded", _today().isoformat()
        await _cancel_subscription(sub)
    elif sub["status"] not in ("ACTIVE", "PENDING"):
        state, until = "ended", sub.get("canceled_date") or until
    elif since:
        last = since + timedelta(days=GRACE_DAYS)
        state = "past_due" if _today() <= last and not sub.get("canceled_date") else "unpaid"
        until = last.isoformat()
        link = (invoice or {}).get("public_url") or ""
        pay_url = link if link.startswith("https://") else None
        if state == "unpaid":
            await _cancel_subscription(sub)
    elif sub.get("canceled_date"):
        state, until = "ending", sub["canceled_date"]
    else:
        state = "active"
    return {**record, "state": state, "until": until, "pay_url": pay_url}


async def _sync_locked(org_id: str, row: BillingAccount, db: AsyncSession, payment_id: str | None = None) -> Record:
    """Works out the org's state from Square and sets its tier on a change. The caller commits."""
    record = dict(row.record)
    was_live = row.record.get("state") in LIVE
    pending = record.get("pending")
    if pending and record.get("state") not in LIVE:
        price = pending.get("price") or _price()  # checkouts saved before prices were saved with them
        for payment in await _order_payments(pending["order_id"], payment_id):
            if payment.get("status") != "COMPLETED":
                continue
            if not _right_amount(payment, price):
                alarm("payment %s for org %s is not %s %s; not counted", payment["id"], org_id,
                      price["amount"], price["currency"])
                continue
            if await _claim_payment(org_id, payment["id"], db):
                # A new purchase: what an earlier, ended one left is not carried over, but disputes stay known
                earlier = [*record.get("earlier_subscriptions", []), *filter(None, [record.get("subscription_id")])]
                record = {"gave": record.get("gave"), "disputes": record.get("disputes"),
                          "earlier_subscriptions": earlier, "payment_id": payment["id"],
                          "customer_id": payment.get("customer_id"), "paid_at": _timestamp(payment["created_at"]),
                          "asked_at": pending["asked_at"]}
                break
    if record.get("disputed"):
        record.update(state="disputed", until=_today().isoformat(), pay_url=None)
    elif record.get("payment_id"):
        first = (await _square("GET", f"/v2/payments/{record['payment_id']}"))["payment"]
        if not record.get("subscription_id"):
            record["subscription_id"] = await _find_subscription(org_id, record, db)
        if _refunded(first):
            record.update(state="refunded", until=_today().isoformat(), pay_url=None)
            if record["subscription_id"]:
                await _cancel_subscription(await _subscription(record["subscription_id"]))
        elif record["subscription_id"]:
            record = await _read_subscription(record)
        else:
            # They paid and Square may be charging them, so the plan stays while we look, however long that takes
            if time.time() - record["paid_at"] > ALARM_SECONDS:
                alarm("no subscription found for org %s, payment %s; attach it with agentkit-server "
                      "attach-subscription", org_id, record["payment_id"])
            record.update(state="ending" if record.get("cancel_asked") else "active", until=None, pay_url=None)
    if "state" in record:
        await _set_tier(org_id, record, was_live, db)
    if record != row.record:
        row.record = record
    return record


async def _set_tier(org_id: str, record: Record, was_live: bool, db: AsyncSession) -> None:
    """
    Raises free to pro when a payment starts the plan, and takes back only a pro that billing gave: a tier the
    operator set, before or after, stays.
    """
    org = await db.get(Organization, org_id)
    if org is None:
        return
    if record["state"] in LIVE and not was_live and org.tier == FREE_TIER:
        await set_tier(org, PAID_TIER, db, commit=False)
        record["gave"] = True
        logger.info("Billing: org %s is now %s (%s)", org_id, PAID_TIER, record["state"])
    elif record["state"] not in LIVE and org.tier == PAID_TIER and record.get("gave"):
        await set_tier(org, FREE_TIER, db, commit=False)
        record["gave"] = False
        logger.info("Billing: org %s is now %s (%s)", org_id, FREE_TIER, record["state"])


async def sync(org_id: str, db: AsyncSession, payment_id: str | None = None) -> Record:
    """Bring one org in line with Square. Raises, changing nothing, if Square cannot be read."""
    try:
        record = await _sync_locked(org_id, await _lock(org_id, db), db, payment_id)
    except Exception:
        await db.rollback()
        raise
    await db.commit()
    return record


# ---------------------------------------------------------------------------
# What customers do: none of it can change a plan; only sync() can, from Square
# ---------------------------------------------------------------------------


async def _close_link(record: Record) -> Record:
    """
    Close an unpaid checkout page so it cannot be paid later. If a payment on it went through or is still going
    through, *record* comes back with its pending checkout, for the caller to sync.
    """
    pending = record.get("pending")
    if not pending:
        return record
    try:
        await _square("DELETE", f"/v2/online-checkout/payment-links/{pending['link_id']}")
    except SquareError as exc:
        if exc.status != 404:  # 404: already gone, which is what we want
            raise
    if any(p.get("status") not in ("FAILED", "CANCELED") for p in await _order_payments(pending["order_id"], None)):
        return record
    return {k: v for k, v in record.items() if k != "pending"}


async def checkout(org_id: str, db: AsyncSession) -> str:
    """The address of a Square page where this org can pay for the pro plan."""
    s = settings()
    if s is None or not sales_open():
        raise SquareError("not on sale")
    row = await _lock(org_id, db)
    try:
        record = await _sync_locked(org_id, row, db)
        if record.get("state") in LIVE:
            await db.commit()  # keeps what the sync just found
            raise AlreadyPaid
        pending = record.get("pending")
        if pending and time.time() - pending["asked_at"] < REUSE_SECONDS:
            await db.commit()
            return pending["url"]
        record = await _close_link(record)
        if record.get("pending"):  # paid in the meantime
            raise SquareError(f"checkout for {org_id} paid but not yet placed")
        price = _price()
        link = (await _square("POST", "/v2/online-checkout/payment-links", {
            "idempotency_key": str(uuid.uuid4()),
            "quick_pay": {"name": "agent-kit Cloud pro, monthly", "price_money": price, "location_id": s.location},
            "checkout_options": {"subscription_plan_id": s.variation, "redirect_url": f"{s.site}/?paid"},
            "payment_note": f"agent-kit org {org_id}",
        }))["payment_link"]
        # Saved before the customer sees the page: a payment we cannot place is the worst outcome
        row.record = {**record, "pending": {"order_id": link["order_id"], "link_id": link["id"], "url": link["url"],
                                            "asked_at": time.time(), "price": price}}
    except AlreadyPaid:
        raise
    except BaseException:
        await db.rollback()
        raise
    await db.commit()
    return link["url"]


async def cancel(org_id: str, db: AsyncSession) -> Record:
    """Stop renewing. The plan stays until the end of what has been paid for."""
    row = await _lock(org_id, db)
    try:
        record = await _sync_locked(org_id, row, db)
        if record.get("pending"):
            row.record = await _close_link(record)
            record = await _sync_locked(org_id, row, db)  # paid just before it closed: a paid checkout counts
        if record.get("state") in LIVE:
            # Without a subscription found yet, the sync cancels it as soon as it is found
            row.record = {**record, "cancel_asked": True}
            record = await _sync_locked(org_id, row, db)
    except BaseException:
        await db.rollback()
        raise
    await db.commit()
    return record


async def attach_subscription(org_id: str, sub_id: str, db: AsyncSession) -> Record:
    """
    The operator's way to place a subscription the sync could not, for a paid checkout. Raises ValueError unless the
    subscription is pro's, the same customer's and no other org's.
    """
    s = settings()
    if s is None:
        raise SquareError("not set up")
    row = await _lock(org_id, db)
    try:
        record = row.record
        if not record.get("payment_id") or record.get("subscription_id"):
            raise ValueError(f"org {org_id} has no paid checkout waiting for a subscription")
        sub = await _subscription(sub_id)
        if sub.get("plan_variation_id") != s.variation or sub.get("customer_id") != record.get("customer_id"):
            raise ValueError(f"subscription {sub_id} is not pro for customer {record.get('customer_id')}")
        if any(r.get("subscription_id") == sub_id for r in (await _records(db)).values()):
            raise ValueError(f"subscription {sub_id} is already another org's")
        row.record = {**record, "subscription_id": sub_id}
        record = await _sync_locked(org_id, row, db)
    except BaseException:
        await db.rollback()
        raise
    await db.commit()
    return record


async def summary(org_id: str, db: AsyncSession) -> dict[str, Any]:
    """What GET /v1/billing shows. Reads nothing from Square; no price unless on sale."""
    record = await db.scalar(select(BillingAccount.record).where(BillingAccount.org_id == org_id)) or {}
    out: dict[str, Any] = {"on_sale": sales_open(), "state": record.get("state", "none"),
                           "until": record.get("until"), "pay_url": record.get("pay_url")}
    if out["on_sale"]:
        price = _price()
        out["price"] = {"tier": PAID_TIER, "amount_cents": price["amount"], "currency": price["currency"],
                        "per": "month"}
        out["statement_note"] = STATEMENT_NOTE
    return out


# ---------------------------------------------------------------------------
# Disputes: an open one alarms with its answer-by date; only a lost or accepted one about the current plan ends it
# ---------------------------------------------------------------------------


async def _org_for_payment(payment_id: str, db: AsyncSession) -> tuple[str | None, bool]:
    """The org whose payment this is, and whether it is a renewal of the org's current subscription."""
    holder = await db.scalar(select(BillingPayment.org_id).where(BillingPayment.payment_id == payment_id))
    if holder:
        return holder, False
    # A renewal's payment: its order is the order of one of our subscription's invoices. The customer alone does not
    # decide, as one person can buy from several products on the shared account.
    paid = (await _square("GET", f"/v2/payments/{payment_id}"))["payment"]
    for org_id, record in (await _records(db)).items():
        if record.get("customer_id") != paid.get("customer_id") or not paid.get("order_id"):
            continue
        # The current subscription, then those of earlier purchases (a renewal there is an earlier purchase)
        for sub_id in filter(None, [record.get("subscription_id"), *reversed(record.get("earlier_subscriptions", []))]):
            try:
                invoice_ids = (await _subscription(sub_id)).get("invoice_ids") or []
                orders = [(await _square("GET", f"/v2/invoices/{i}"))["invoice"].get("order_id") for i in invoice_ids]
            except SquareError as exc:
                if exc.status != 404:
                    raise
                continue  # one subscription Square does not know must not hide the others
            if paid["order_id"] in orders:
                return org_id, sub_id == record.get("subscription_id")
    return None, False


async def handle_dispute(dispute_id: str, db: AsyncSession) -> bool:
    """True if the dispute is about one of our orgs' payments. Each state it reaches is acted on once."""
    dispute = (await _square("GET", f"/v2/disputes/{dispute_id}"))["dispute"]
    payment_id = (dispute.get("disputed_payment") or {}).get("payment_id")
    org_id, renewal = await _org_for_payment(payment_id, db) if payment_id else (None, False)
    if not org_id:
        return False  # another product's
    state = dispute.get("state") or "UNKNOWN"
    row = await _lock(org_id, db)
    try:
        disputes = dict(row.record.get("disputes") or {})
        if disputes.get(dispute_id) != state:
            disputes[dispute_id] = state
            record = {**row.record, "disputes": disputes}
            # An earlier purchase's payment leaves a newer plan alone
            current = renewal or record.get("payment_id") == payment_id
            what = (dispute_id, state, payment_id, org_id)
            if state not in DISPUTE_CLOSED:
                alarm("dispute %s (%s) on payment %s of org %s: answer by %s; the plan stays", *what,
                      dispute.get("due_at") or "unknown")
            elif state in DISPUTE_LOST and current:
                alarm("dispute %s %s on payment %s of org %s: plan ended, subscription cancelled", *what)
                if record.get("subscription_id"):
                    await _cancel_subscription(await _subscription(record["subscription_id"]))
                record["disputed"] = dispute_id
            elif state in DISPUTE_LOST:
                alarm("dispute %s %s on payment %s of org %s, an earlier purchase: the plan stays", *what)
            else:
                logger.info("Billing: dispute %s %s on payment %s of org %s: nothing changes", *what)
            row.record = record
        await _sync_locked(org_id, row, db)
    except BaseException:
        await db.rollback()
        raise
    await db.commit()
    return True


# ---------------------------------------------------------------------------
# Webhook and sweep
# ---------------------------------------------------------------------------


def signed_by_square(body: bytes, signature: str) -> bool:
    s = settings()
    if s is None or not signature:
        return False
    want = base64.b64encode(hmac.new(s.webhook_key.encode(), s.webhook_url.encode() + body, hashlib.sha256).digest())
    return hmac.compare_digest(want, signature.encode())


async def _orgs_for(event: dict[str, Any], db: AsyncSession) -> list[tuple[str, str | None]]:
    """(org, payment id) pairs an event may be about. Other products' events match nothing."""
    thing = (event.get("data") or {}).get("object") or {}
    records = await _records(db)
    payment, sub, invoice, refund = (thing.get(k) for k in ("payment", "subscription", "invoice", "refund"))
    if refund and refund.get("payment_id"):
        try:
            org_id, _ = await _org_for_payment(refund["payment_id"], db)
        except SquareError as exc:
            if exc.status == 404:
                return []
            raise
        return [(org_id, None)] if org_id else []
    if payment:
        return [(o, payment.get("id")) for o, r in records.items()
                if r.get("pending") and r["pending"]["order_id"] == payment.get("order_id")]
    if sub:
        return [(o, None) for o, r in records.items() if r.get("subscription_id") == sub.get("id")
                or (r.get("payment_id") and not r.get("subscription_id") and r.get("customer_id") == sub.get("customer_id"))]
    if invoice and invoice.get("subscription_id"):
        return [(o, None) for o, r in records.items() if r.get("subscription_id") == invoice["subscription_id"]]
    return []


async def handle_event(event: dict[str, Any], db: AsyncSession) -> None:
    dispute = ((event.get("data") or {}).get("object") or {}).get("dispute")
    if str(event.get("type", "")).startswith("dispute.") and dispute and dispute.get("id"):
        try:
            await handle_dispute(dispute["id"], db)
        except SquareError as exc:
            if exc.status != 404:  # 404: not on our account's books, so not ours
                raise
        return
    for org_id, payment_id in await _orgs_for(event, db):
        await sync(org_id, db, payment_id)


async def _sweep_disputes(db: AsyncSession) -> None:
    """Disputes whose webhook was lost."""
    s = settings()
    assert s is not None
    known = {(i, state) for r in (await _records(db)).values() for i, state in (r.get("disputes") or {}).items()}
    cursor = ""
    while True:
        page = await _square("GET", "/v2/disputes", location_id=s.location, **({"cursor": cursor} if cursor else {}))
        for dispute in page.get("disputes") or []:
            if (dispute["id"], dispute.get("state")) in known or dispute["id"] in _not_ours:
                continue
            try:
                if not await handle_dispute(dispute["id"], db):
                    _not_ours.add(dispute["id"])
            except Exception as exc:
                logger.warning("Billing: dispute %s not checked: %s", dispute["id"], exc)
        cursor = page.get("cursor") or ""
        if not cursor:
            return


async def _close_open_pages(db: AsyncSession, closing: bool) -> None:
    """Close unpaid checkout pages: all of them while sales are closed, else those older than LINK_DAYS."""
    for org_id, record in (await _records(db)).items():
        pending = record.get("pending")
        if not pending or not (closing or time.time() - pending["asked_at"] > LINK_DAYS * 86400):
            continue
        try:
            row = await _lock(org_id, db)
            closed = await _close_link(row.record)
            if closed.get("pending"):
                await _sync_locked(org_id, row, db)  # paid just before it closed: a paid checkout gives the plan
            else:
                row.record = closed
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.warning("Billing: checkout page of org %s not closed: %s", org_id, exc)


async def sweep(db: AsyncSession) -> None:
    """Catch whatever no webhook told us: payments, subscriptions still unfound, renewals, refunds, disputes."""
    for org_id, record in (await _records(db)).items():
        unfound = record.get("payment_id") and not record.get("subscription_id") and not record.get("disputed") \
            and record.get("state") != "refunded"
        if record.get("pending") or record.get("state") in (*LIVE, "unpaid") or unfound:
            try:
                await sync(org_id, db)
            except Exception as exc:
                logger.warning("Billing: org %s not checked: %s", org_id, exc)
    try:
        await _sweep_disputes(db)
    except Exception as exc:
        logger.warning("Billing: disputes not checked: %s", exc)


async def tick(db: AsyncSession) -> None:
    """For each worker cycle: close open checkout pages while sales are closed, and sweep once an hour."""
    global _last_sweep
    if settings() is None:
        return
    await _close_open_pages(db, closing=not sales_open())
    if _last_sweep is None or time.monotonic() - _last_sweep >= SWEEP_SECONDS:
        _last_sweep = time.monotonic()
        await sweep(db)
