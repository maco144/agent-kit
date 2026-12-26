"""
Server-side Merkle chain verification and extension.

Replicates the algorithm in agent_kit.audit.chain — intentionally copied
rather than imported so the server has no dependency on the client library.
SDK runs arrive with their chain built client-side and are only verified here;
OTLP runs have their chain built here with append_event.

AuditRun.genesis_root names the chain's format: v2 leaves cover every event field; v1 leaves
(SDK <= 0.5.1) leave out actor and event_id, so v1 chains verify but are weaker.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AuditEvent, AuditRun
from app.timestamps import parse_utc_or_now

if TYPE_CHECKING:
    from app.alerting.dispatch import Message

logger = logging.getLogger("agentkit.cloud.audit")


def _sha256(data: str) -> str:
    return hashlib.sha256(data.encode()).hexdigest()


CHAIN_VERSION = 2
GENESIS_ROOTS = {1: "0" * 64, 2: _sha256("agentkit-audit-chain/2")}


def chain_version(genesis_root: str) -> int | None:
    """The chain format a genesis root stands for, or None if it is not a genesis root."""
    return next((version for version, root in GENESIS_ROOTS.items() if root == genesis_root), None)


def payload_hash(payload: dict[str, Any]) -> str:
    """Hash an audit payload exactly as the SDK does."""
    return _sha256(json.dumps(payload, sort_keys=True, default=str))


def _leaf_hash(
    version: int, prev_root: str, event_id: str, event_type: str, actor: str, payload_hash: str, ts: datetime
) -> str:
    if version == 1:
        return _sha256(prev_root + event_type + payload_hash + ts.isoformat())
    return _sha256(json.dumps([prev_root, event_id, event_type, actor, payload_hash, ts.isoformat()]))


class ChainCheck(NamedTuple):
    ok: bool
    reason: str | None = None
    broken_seq: int | None = None
    expected: str | None = None
    stored: str | None = None


def verify_chain(run: AuditRun, events: list[AuditEvent]) -> ChainCheck:
    """Re-derive all hashes in sequence order; they must end at the run's recorded root and event count."""
    root = run.genesis_root
    version = chain_version(root)
    if version is None:
        return ChainCheck(False, "unknown chain format")
    if not run.final_root_hash:
        return ChainCheck(False, "no audit log has arrived for this run")
    if not events:
        return ChainCheck(False, "the run has no audit events")
    for seq, event in enumerate(sorted(events, key=lambda e: e.seq)):
        if event.seq != seq:
            return ChainCheck(False, f"event {seq} is missing", seq)
        if event.prev_root != root:
            return ChainCheck(False, "prev_root does not link to the event before", seq, root, event.prev_root)
        expected = _leaf_hash(
            version, root, event.event_id, event.event_type, event.actor, event.payload_hash, event.timestamp
        )
        if event.leaf_hash != expected:
            return ChainCheck(False, "the event does not match its hash", seq, expected, event.leaf_hash)
        root = event.leaf_hash
    if len(events) != run.event_count:
        reason = f"the run recorded {run.event_count} events, found {len(events)}"
        return ChainCheck(False, reason, min(len(events), run.event_count))
    if root != run.final_root_hash:
        return ChainCheck(False, "the chain does not end at the run's final root", None, run.final_root_hash, root)
    return ChainCheck(True)


def resumes_failed_log(
    run: AuditRun, stored: list[AuditEvent], raw_events: list[dict[str, Any]], final_root_hash: str, event_count: int
) -> bool:
    """
    Whether a flushed log is a resumed run's: the run's whole stored log, which ends in agent_error, then new
    events that chain on from its root to the end the flush claims. Checked before storing, so a bad extension
    leaves the stored log as it was.
    """
    count = len(stored)
    version = chain_version(run.genesis_root)
    if version is None or count == 0 or count != run.event_count:
        return False
    if len(raw_events) <= count or len(raw_events) != event_count:
        return False
    if stored[-1].event_type != "agent_error" or stored[-1].leaf_hash != run.final_root_hash:
        return False
    if any(
        (ev.get("event_id"), ev.get("prev_root"), ev.get("leaf_hash")) != (old.event_id, old.prev_root, old.leaf_hash)
        for ev, old in zip(raw_events, stored, strict=False)
    ):
        return False
    root = run.final_root_hash
    for ev in raw_events[count:]:
        fields = [str(ev.get(k, "")) for k in ("event_id", "event_type", "actor", "payload_hash")]
        if ev.get("prev_root") != root:
            return False
        root = _leaf_hash(version, root, *fields, parse_utc_or_now(ev.get("timestamp")))
        if ev.get("leaf_hash") != root:
            return False
    return root == final_root_hash


async def load_events(run: AuditRun, db: AsyncSession) -> list[AuditEvent]:
    result = await db.execute(
        select(AuditEvent)
        .where(AuditEvent.org_id == run.org_id, AuditEvent.run_id == run.run_id)
        .order_by(AuditEvent.seq)
    )
    return list(result.scalars().all())


async def verify_run(run: AuditRun, db: AsyncSession) -> list[Message]:
    """
    Verify a stored run and record the outcome. If it fails, returns the messages of its audit_integrity_failure
    alerts, for record_and_send.
    """
    events = await load_events(run, db)
    ok = verify_chain(run, events).ok
    run.integrity = "verified" if ok else "failed"
    for event in events:
        event.verified = ok
    if not ok:
        try:
            from app.alerting.evaluator import fire_audit_integrity_failure

            return await fire_audit_integrity_failure(
                org_id=run.org_id, agent_name=run.agent_name, project=run.project, run_id=run.run_id, db=db
            )
        except Exception:
            logger.warning("audit_integrity_failure alert failed for run %s", run.run_id, exc_info=True)
    return []


def append_event(
    run: AuditRun,
    *,
    event_id: str,
    event_type: str,
    actor: str,
    payload: dict[str, Any],
    timestamp: datetime,
) -> AuditEvent:
    """
    Extend a server-built chain by one event and advance the run's root.

    Returns the new AuditEvent; the caller adds it to the session.
    """
    prev_root = run.final_root_hash or run.genesis_root
    actor = actor[:255]
    p_hash = payload_hash(payload)
    version = chain_version(run.genesis_root) or CHAIN_VERSION
    leaf = _leaf_hash(version, prev_root, event_id, event_type, actor, p_hash, timestamp)
    event = AuditEvent(
        run_id=run.run_id,
        org_id=run.org_id,
        event_id=event_id,
        event_type=event_type,
        actor=actor,
        payload_hash=p_hash,
        prev_root=prev_root,
        leaf_hash=leaf,
        seq=run.event_count or 0,
        timestamp=timestamp,
        verified=False,
    )
    run.final_root_hash = leaf
    run.event_count = (run.event_count or 0) + 1
    return event
