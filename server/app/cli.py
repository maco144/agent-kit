"""
agentkit-server — org and API key administration for a self-hosted agent-kit Cloud.

    agentkit-server create-org "Rising Sun"
    agentkit-server create-key <org-id> --name aios [--scope admin]
    agentkit-server list-orgs | list-keys [--org <org-id>] | revoke-key <key-id>
    agentkit-server set-tier <org-id> pro | limits <org-id> on|off
    agentkit-server attach-subscription <org-id> <square-subscription-id>

Reads DATABASE_URL from the environment, like the server itself. A created key is printed once and stored
only as a SHA-256 hash.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import secrets
from collections.abc import Sequence

from sqlalchemy import select

from app.database import SessionLocal
from app.models import ApiKey, Organization
from app.plans import TIERS, run_limit, runs_this_month, set_tier

KEY_PREFIX_LEN = 13  # "akt_live_" + 4 hex characters, as stored by app/auth.py


async def create_org(name: str, tier: str = "free") -> int:
    async with SessionLocal() as db:
        org = Organization(name=name, tier=tier)
        db.add(org)
        await db.commit()
        print(f"created org {name!r} ({tier}) with id {org.id}")
    return 0


async def list_orgs() -> int:
    async with SessionLocal() as db:
        rows = (await db.execute(select(Organization).order_by(Organization.created_at))).scalars().all()
        if not rows:
            print("no organizations")
            return 0
        for org in rows:
            limit = run_limit(org)
            runs = f"{await runs_this_month(org.id, db)}/{limit} runs" if limit is not None else "no limit"
            print(f"{org.id}  {org.tier:<10} {runs:<20} {org.name}")
    return 0


async def _org(db, org_id: str) -> Organization | None:
    org = (await db.execute(select(Organization).where(Organization.id == org_id))).scalar_one_or_none()
    if org is None:
        print(f"org {org_id!r} not found")
    return org


async def change_tier(org_id: str, tier: str) -> int:
    """The operator's way to change a plan; customers' keys cannot."""
    async with SessionLocal() as db:
        if (org := await _org(db, org_id)) is None:
            return 2
        await set_tier(org, tier, db)
    print(f"org {org_id} is now on {tier}")
    return 0


async def switch_limits(org_id: str, on: bool) -> int:
    async with SessionLocal() as db:
        if (org := await _org(db, org_id)) is None:
            return 2
        org.limits_on = on
        await db.commit()
    print(f"plan limits {'on' if on else 'off'} for org {org_id}")
    return 0


async def attach_subscription(org_id: str, sub_id: str) -> int:
    """For the alarm 'no subscription found': places one found by hand in the Square dashboard."""
    from app import billing

    async with SessionLocal() as db:
        if await _org(db, org_id) is None:
            return 2
        try:
            record = await billing.attach_subscription(org_id, sub_id, db)
        except (ValueError, billing.SquareError) as exc:
            print(exc)
            return 2
    print(f"org {org_id}: subscription {sub_id} attached, now {record.get('state')} until {record.get('until')}")
    return 0 if record.get("state") in billing.LIVE else 1


async def create_key(org_id: str, name: str = "default", scope: str = "ingest") -> int:
    async with SessionLocal() as db:
        org = (await db.execute(select(Organization).where(Organization.id == org_id))).scalar_one_or_none()
        if org is None:
            print(f"org {org_id!r} not found")
            return 2
        raw_key = "akt_live_" + secrets.token_hex(24)
        db.add(ApiKey(
            org_id=org.id,
            name=name,
            scope=scope,
            key_prefix=raw_key[:KEY_PREFIX_LEN],
            key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
        ))
        await db.commit()
    print("store this key now - it cannot be shown again:")
    print(f"  {raw_key}")
    return 0


async def list_keys(org_id: str | None = None) -> int:
    async with SessionLocal() as db:
        query = select(ApiKey).order_by(ApiKey.created_at)
        if org_id:
            query = query.where(ApiKey.org_id == org_id)
        rows = (await db.execute(query)).scalars().all()
    if not rows:
        print("no api keys")
        return 0
    for key in rows:
        used = key.last_used_at.isoformat(timespec="seconds") if key.last_used_at else "never"
        print(f"{key.id}  {key.key_prefix}...  {key.name:<20} {key.scope:<6} org={key.org_id}  last used {used}")
    return 0


async def revoke_key(key_id: str) -> int:
    async with SessionLocal() as db:
        key = (await db.execute(select(ApiKey).where(ApiKey.id == key_id))).scalar_one_or_none()
        if key is None:
            print(f"api key {key_id!r} not found")
            return 2
        await db.delete(key)
        await db.commit()
    print(f"revoked api key {key_id}")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="agentkit-server", description="agent-kit Cloud administration")
    sub = parser.add_subparsers(dest="command", required=True)

    org = sub.add_parser("create-org", help="create an organization")
    org.add_argument("name")
    org.add_argument("--tier", default="free", choices=TIERS)

    sub.add_parser("list-orgs", help="list organizations")

    key = sub.add_parser("create-key", help="issue an API key for an organization")
    key.add_argument("org_id")
    key.add_argument("--name", default="default", help="label shown by list-keys")
    key.add_argument("--scope", default="ingest", choices=["ingest", "admin"],
                     help="admin keys may also change plan metadata, audit retention and legal holds")

    keys = sub.add_parser("list-keys", help="list API keys (prefixes only)")
    keys.add_argument("--org", dest="org_id", default=None)

    revoke = sub.add_parser("revoke-key", help="delete an API key")
    revoke.add_argument("key_id")

    tier = sub.add_parser("set-tier", help="change an organization's plan")
    tier.add_argument("org_id")
    tier.add_argument("tier", choices=TIERS)

    limits = sub.add_parser("limits", help="switch an organization's monthly run limit on or off")
    limits.add_argument("org_id")
    limits.add_argument("state", choices=["on", "off"])

    attach = sub.add_parser("attach-subscription", help="place a Square subscription found by hand on a paid checkout")
    attach.add_argument("org_id")
    attach.add_argument("subscription_id")
    return parser


async def _dispatch(args: argparse.Namespace) -> int:
    if os.environ.get("DATABASE_URL", "").startswith("sqlite"):
        from app.database import init_db  # dev convenience, as in app/main.py

        await init_db()
    if args.command == "create-org":
        return await create_org(args.name, args.tier)
    if args.command == "list-orgs":
        return await list_orgs()
    if args.command == "create-key":
        return await create_key(args.org_id, args.name, args.scope)
    if args.command == "list-keys":
        return await list_keys(args.org_id)
    if args.command == "set-tier":
        return await change_tier(args.org_id, args.tier)
    if args.command == "limits":
        return await switch_limits(args.org_id, args.state == "on")
    if args.command == "attach-subscription":
        return await attach_subscription(args.org_id, args.subscription_id)
    return await revoke_key(args.key_id)


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_dispatch(_parser().parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
