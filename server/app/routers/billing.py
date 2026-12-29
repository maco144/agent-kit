"""/v1/billing: Square hosted checkout for the pro plan. Every route answers 404 unless billing is set up (app/billing.py)."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app import billing
from app.auth import get_admin_org
from app.database import get_db
from app.models import Organization

router = APIRouter(prefix="/v1/billing", tags=["billing"])
logger = logging.getLogger("agentkit.cloud.billing")


def _set_up() -> None:
    if billing.settings() is None:
        raise HTTPException(status_code=404, detail="Not Found")


@router.get("")
async def get_billing(org: Organization = Depends(get_admin_org), db: AsyncSession = Depends(get_db)) -> dict:
    _set_up()
    return await billing.summary(org.id, db)


@router.post("/checkout")
async def start_checkout(org: Organization = Depends(get_admin_org), db: AsyncSession = Depends(get_db)) -> dict:
    """A Square page to pay for pro on. Paying there, not this call, changes the plan."""
    _set_up()
    if not billing.sales_open():
        raise HTTPException(status_code=403, detail="The pro plan is not on sale.")
    try:
        url = await billing.checkout(org.id, db)
    except billing.AlreadyPaid:
        raise HTTPException(status_code=409, detail="This org already pays for pro.") from None
    except billing.SquareError as exc:
        logger.warning("Billing: checkout for org %s failed: %s", org.id, exc)
        raise HTTPException(status_code=503, detail="Checkout is unavailable; try again later.") from None
    return {"url": url, "statement_note": billing.STATEMENT_NOTE}


@router.post("/cancel")
async def cancel(org: Organization = Depends(get_admin_org), db: AsyncSession = Depends(get_db)) -> dict:
    """Stop renewing; pro stays until the end of what has been paid for."""
    _set_up()
    try:
        await billing.cancel(org.id, db)
    except billing.SquareError as exc:
        logger.warning("Billing: cancel for org %s failed: %s", org.id, exc)
        raise HTTPException(status_code=503, detail="Square is unavailable; try again later.") from None
    return await billing.summary(org.id, db)


@router.post("/square", include_in_schema=False)
async def square_webhook(request: Request, db: AsyncSession = Depends(get_db)) -> dict:
    """Square's webhook. It only says what to look up; the plan follows what Square answers then."""
    _set_up()
    body = await request.body()
    if not billing.signed_by_square(body, request.headers.get("x-square-hmacsha256-signature", "")):
        raise HTTPException(status_code=401, detail="Bad signature")
    try:
        event = json.loads(body)
    except ValueError:
        return {"ok": True}
    event = event if isinstance(event, dict) else {}
    try:
        await billing.handle_event(event, db)
    except billing.SquareError as exc:
        logger.warning("Billing: webhook %s not handled: %s", event.get("event_id"), exc)
        raise HTTPException(status_code=503, detail="Square unavailable") from None  # Square sends it again
    return {"ok": True}
