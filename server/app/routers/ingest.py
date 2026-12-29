"""POST /v1/events — receive NDJSON event batches from the SDK."""

from __future__ import annotations

import asyncio
import json
import logging
import math
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.alerting.dispatch import Message
from app.alerting.evaluator import (
    breaker_alert_open,
    fire_circuit_breaker_open,
    fire_tool_output_flagged,
    record_and_send,
    resolve_circuit_breaker,
)
from app.audit_chain import chain_version, load_events, resumes_failed_log, verify_run
from app.auth import get_current_org
from app.bodies import BodyTooLarge, gunzip
from app.budgets import evaluate_after_ingest, period_start
from app.database import get_db
from app.database import insert as _insert
from app.models import (
    MAX_CALL_TOKENS,
    ActiveRunCache,
    AgentMetricSnapshot,
    AuditEvent,
    AuditRun,
    CircuitBreakerEvent,
    CloudEventLog,
    Organization,
)
from app.plans import REFUSED, SEEN, admit, run_limit
from app.runs import find_active_run, find_run
from app.schemas import IngestResponse
from app.timestamps import parse_utc_or_now

router = APIRouter(prefix="/v1/events", tags=["ingest"])
logger = logging.getLogger("agentkit.cloud.ingest")

# The audit checks still running. The event loop keeps only a weak reference: without this, a check could be dropped
# before it finishes, and its run would stay 'pending'
_background_tasks: set[asyncio.Task] = set()

# Counted even without a readable payload. An audit log or breaker state is not: an empty one would raise a
# false tamper alert or hide an open breaker.
RUN_EVENTS = ("run_start", "turn_complete", "run_complete", "run_error")
MAX_INT32 = 2**31 - 1  # the most turns, or milliseconds, one run may add to the 64-bit totals


@router.post("", response_model=IngestResponse, status_code=status.HTTP_202_ACCEPTED)
async def ingest_events(
    request: Request,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> IngestResponse:
    """
    Receive a gzip-compressed NDJSON batch of CloudEvents from the SDK.

    Each line is one JSON-encoded CloudEvent. Events are:
    1. Stored in cloud_event_log (raw, all types).
    2. For audit_flush events: audit run + events are upserted, then
       Merkle chain is verified asynchronously (via background task).
    """
    body = await request.body()

    # Decompress if gzip
    content_encoding = request.headers.get("content-encoding", "")
    if content_encoding == "gzip":
        try:
            body = gunzip(body)
        except BodyTooLarge as exc:
            raise HTTPException(status_code=413, detail=str(exc))
        except Exception:
            raise HTTPException(status_code=400, detail="Failed to decompress gzip body.")

    raw_events, bad_lines = _parse_ndjson(body)
    message = "ok"
    if bad_lines:
        message = f"skipped {bad_lines} line(s) that are not a JSON object"
        logger.warning("Org %s: %s", org.id, message)
    if not raw_events:
        if bad_lines:
            raise HTTPException(status_code=400, detail=message)
        return IngestResponse(accepted=0, message="no events")

    accepted = refused = 0
    limit = run_limit(org)
    audit_run_ids: set[str] = set()
    unsent: list[Message] = []
    for raw in raw_events:
        try:
            # A savepoint per event: a failed flush rolls back only that event, not the whole batch
            holds_shared_rows, messages = False, []
            async with db.begin_nested():
                admitted = await admit(raw, org.id, limit, db)
                if admitted != REFUSED:
                    holds_shared_rows, messages = await _process_event(raw, org.id, db)
                holds_shared_rows = holds_shared_rows or admitted != SEEN  # the run's and the org's run counters
            if admitted == REFUSED:
                refused += 1
            else:
                accepted += 1
                unsent += messages
                if raw.get("event_type") == "audit_flush":
                    audit_run_ids.add(raw.get("run_id", ""))
        except Exception as exc:
            if not retry_later(exc):
                logger.warning("Skipped malformed %s event %s", raw.get("event_type"), raw.get("event_id"),
                               exc_info=True)
                continue
            # Not the event's fault: answer so that the SDK sends the batch again. Repeats of the events already
            # committed are skipped then, so record their alerts now.
            logger.warning("Asking to retry a batch at %s event %s", raw.get("event_type"), raw.get("event_id"),
                           exc_info=True)
            await db.rollback()
            await record_and_send(unsent, db)
            raise HTTPException(status_code=503, detail="Busy: send the batch again.", headers={"Retry-After": "1"})
        if holds_shared_rows:
            # Release them now: batches finishing the same agents in another order would deadlock
            await db.commit()

    if refused:
        over = f"refused {refused} event(s): this month's limit of {limit} runs is reached"
        logger.info("Org %s: %s", org.id, over)
        if not accepted:
            await db.commit()
            raise HTTPException(status_code=402, detail=over)  # not retried by the SDK; its agent runs on
        message = over if message == "ok" else f"{message}; {over}"

    await record_and_send(unsent, db)  # after the whole batch is stored: a slow webhook must not hold it up
    await evaluate_after_ingest(org.id, db)

    # Trigger async verification for any audit runs received in this batch
    for run_id in audit_run_ids:
        if run_id:
            task = asyncio.create_task(_verify_run_background(run_id, org.id))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)

    return IngestResponse(accepted=accepted, refused=refused, message=message)


def retry_later(exc: BaseException) -> bool:
    """A deadlock, a serialization failure, or a row that a parallel request deleted: the same request may pass
    on retry. Other errors would fail again."""
    if isinstance(exc, StaleDataError):
        return True
    return isinstance(exc, DBAPIError) and getattr(exc.orig, "sqlstate", None) in ("40P01", "40001")


def _parse_ndjson(body: bytes) -> tuple[list[dict], int]:
    """The JSON objects in the body, and how many other lines were skipped: one bad line must not lose the rest."""
    events: list[dict] = []
    bad_lines = 0
    for line in body.splitlines():  # split as bytes: str.splitlines also splits inside JSON strings, at U+2028
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):  # not JSON, not UTF-8, or nested too deeply
            event = None
        if isinstance(event, dict):
            events.append(event)
        else:
            bad_lines += 1
    return events, bad_lines


def _finite_json(value: Any) -> Any:
    """The JSON value with null for Infinity and NaN, which Python reads but a Postgres JSON column refuses."""
    return json.loads(json.dumps(value), parse_constant=lambda _: None)


def _turn_count(value: object) -> int:
    """A reported number of turns; 0 for anything that is not a non-negative whole number up to MAX_INT32."""
    if isinstance(value, float) and value.is_integer():  # never true for Infinity and NaN
        value = int(value)
    return value if type(value) is int and 0 <= value <= MAX_INT32 else 0  # type(): a bool is an int too


async def _process_event(raw: dict, org_id: str, db: AsyncSession) -> tuple[bool, list[Message]]:
    """
    Store a single event and handle type-specific processing. Returns whether it holds a run, metric row or alert rules,
    which the caller must release with a commit, and the messages of the alerts it recorded.
    """
    event_type = raw.get("event_type", "")
    if event_type in RUN_EVENTS and not isinstance(raw.get("payload", {}), dict):
        logger.warning("Payload of %s event %s is not an object: using an empty one", event_type, raw.get("event_id"))
        raw = {**raw, "payload": {}}
    sent_payload = raw.get("payload", {})
    raw = {
        **raw,
        "project": "default" if raw.get("project") is None else raw["project"],
        "agent_name": "" if raw.get("agent_name") is None else raw["agent_name"],
        "payload": _finite_json(sent_payload),
    }
    run_id = raw.get("run_id", "")
    occurred_at = parse_utc_or_now(raw.get("occurred_at"))

    # 1. Write to raw log (idempotent on event_id)
    event_id = raw.get("event_id", "")
    existing = await db.execute(
        select(CloudEventLog).where(CloudEventLog.org_id == org_id, CloudEventLog.event_id == event_id)
    )
    if existing.scalar_one_or_none() is not None:
        # A repeat must not count twice; a repeated audit_flush may still fill in missing audit events
        if event_id and event_type != "audit_flush":
            return False, []
    else:
        db.add(CloudEventLog(
            event_id=event_id,
            org_id=org_id,
            run_id=run_id,
            agent_name=raw.get("agent_name", ""),
            project=raw.get("project", "default"),
            event_type=event_type,
            payload=raw.get("payload", {}),
            occurred_at=occurred_at,
        ))

    # 2. Type-specific handling
    if event_type == "audit_flush":
        await _handle_audit_flush(raw, org_id, db)
    elif event_type == "run_start":
        await _handle_run_start(raw, org_id, occurred_at, db)
        return True, []
    elif event_type == "run_complete":
        return True, await _handle_run_complete(raw, org_id, occurred_at, db)
    elif event_type == "turn_complete":
        # As sent: an infinite cost must be refused, not read as a missing one
        await _handle_turn_complete({**raw, "payload": sent_payload}, org_id, occurred_at, db)
        return True, []
    elif event_type == "run_error":
        await _handle_run_error(raw, org_id, occurred_at, db)
        return True, []
    elif event_type == "circuit_state_change":
        return True, await _handle_circuit_state_change(raw, org_id, occurred_at, db)
    elif event_type == "tool_output_flagged":
        return True, await _handle_tool_output_flagged(raw, org_id, db)
    return False, []


async def _ensure_active_run(
    raw: dict, org_id: str, started_at: datetime, db: AsyncSession, lock: bool = False
) -> ActiveRunCache:
    """The run's in-progress row, created from the event when there is none."""
    run_id = raw.get("run_id", "")
    cache = await find_active_run(org_id, run_id, db, lock=lock)
    if cache is None:
        start = raw.get("payload", {})
        if raw.get("event_type") != "run_start":  # only run_start names the model
            start = next(iter(await _earlier_payloads(raw, org_id, "run_start", db)), {})
        # A parallel request may create the row first: then use that one
        await db.execute(_insert(ActiveRunCache, db).values(
            run_id=run_id,
            org_id=org_id,
            project=raw.get("project", "default"),
            agent_name=raw.get("agent_name", ""),
            model=start.get("model") or "",
            started_at=started_at,
            prompt_hash=start.get("prompt_hash") or "",
        ).on_conflict_do_nothing())
        cache = await find_active_run(org_id, run_id, db, lock=lock)
        assert cache is not None
    return cache


async def _earlier_payloads(raw: dict, org_id: str, event_type: str, db: AsyncSession) -> list[dict]:
    """Payloads of the run's other logged events of one type."""
    rows = await db.execute(select(CloudEventLog.payload).where(
        CloudEventLog.org_id == org_id,
        CloudEventLog.run_id == raw.get("run_id", ""),
        CloudEventLog.event_type == event_type,
        CloudEventLog.event_id != raw.get("event_id", ""),
    ))
    return list(rows.scalars())


async def _new_turns(raw: dict, org_id: str, reported: int, db: AsyncSession) -> int:
    """The SDK reports the whole run's turns; those up to an earlier run_error are already counted."""
    errors = await _earlier_payloads(raw, org_id, "run_error", db)
    return max(0, reported - max((_turn_count(p.get("turn_count")) for p in errors), default=0))


async def _handle_run_start(
    raw: dict, org_id: str, occurred_at: datetime, db: AsyncSession
) -> None:
    run_id = raw.get("run_id", "")
    project = raw.get("project", "default")
    agent_name = raw.get("agent_name", "")

    # Create a placeholder AuditRun if audit_flush hasn't arrived yet.
    if await find_run(org_id, run_id, db) is None:
        db.add(AuditRun(
            org_id=org_id,
            project=project,
            agent_name=agent_name,
            run_id=run_id,
            final_root_hash="",
            event_count=0,
            started_at=occurred_at,
            integrity="pending",
        ))

    # Populate ActiveRunCache for fleet dashboard
    await _ensure_active_run(raw, org_id, occurred_at, db)


async def _handle_tool_output_flagged(raw: dict, org_id: str, db: AsyncSession) -> list[Message]:
    """Scanner findings from the SDK: the raw event is already logged; evaluate tool_output_flagged rules."""
    try:
        return await fire_tool_output_flagged(
            org_id=org_id,
            agent_name=raw.get("agent_name", ""),
            project=raw.get("project", "default"),
            run_id=raw.get("run_id", ""),
            payload=raw.get("payload", {}),
            db=db,
        )
    except Exception as exc:
        logger.debug("Alert trigger failed for tool_output_flagged: %s", exc)
        return []


async def _handle_run_complete(
    raw: dict, org_id: str, occurred_at: datetime, db: AsyncSession
) -> list[Message]:
    run_id = raw.get("run_id", "")
    run = await find_run(org_id, run_id, db)
    if run and run.completed_at is None:
        run.completed_at = occurred_at

    payload = raw.get("payload", {})
    # Without a count, the active run's: it holds only the turns since an earlier run_error
    reported = _turn_count(payload.get("total_turns"))
    total_turns = await _new_turns(raw, org_id, reported, db) if reported else None
    await _upsert_metric_snapshot(raw, org_id, occurred_at, total_turns, success=True, db=db)

    # The run's calls to its provider worked, so close that breaker's alert: an earlier run may have ended
    # while the breaker was open, and then no closed transition is ever reported
    provider = payload.get("provider")
    if not isinstance(provider, str) or not provider:
        return []  # older SDKs and other recorders do not say which provider they used
    breaker = {"agent_name": raw.get("agent_name", ""), "project": raw.get("project", "default"), "resource": provider}
    try:
        # Most runs find no open alert: they must not lock the org's breaker rules for that
        if await breaker_alert_open(org_id, db=db, **breaker):
            return await resolve_circuit_breaker(org_id=org_id, db=db, **breaker)
    except Exception as exc:
        logger.debug("Alert trigger failed for run_complete: %s", exc)
    return []


async def _handle_turn_complete(raw: dict, org_id: str, occurred_at: datetime, db: AsyncSession) -> None:
    payload = raw.get("payload", {})
    cost_usd = float(payload.get("cost_usd") or 0.0)
    input_tokens = int(payload.get("input_tokens") or 0)
    output_tokens = int(payload.get("output_tokens") or 0)
    # An infinite cost would stay in every total it is added to; a negative number would lower them. Only the
    # SDK's reconciliation turn may: it corrects the run's cost to the lower total its harness reported.
    if (not math.isfinite(cost_usd) or (cost_usd < 0 and payload.get("reconciliation") is not True)
            or min(input_tokens, output_tokens) < 0
            or max(input_tokens, output_tokens) > MAX_CALL_TOKENS):
        raise ValueError(f"impossible cost or token count: {cost_usd}, {input_tokens}, {output_tokens}")
    # A run resumed after run_error sends no new run_start. Its new row starts at 0: the earlier
    # cost is already in a metric snapshot, and the next snapshot adds only the new turns. Locked from the start:
    # a parallel finish may delete the row first, and then this turn starts a new one, as after the finish.
    cache = await _ensure_active_run(raw, org_id, occurred_at, db, lock=True)
    await record_activity(cache, datetime.utcnow(), db)
    cache.turns_so_far += 1
    cache.input_tokens += input_tokens
    cache.output_tokens += output_tokens
    cache.cost_so_far_usd = max(0.0, cache.cost_so_far_usd + cost_usd)  # a correction cannot lower other runs' cost


async def lock_active_run(cache: ActiveRunCache, db: AsyncSession) -> None:
    """Reload the run's row and lock it. StaleDataError if a parallel request has finished the run meanwhile."""
    if await find_active_run(cache.org_id, cache.run_id, db, lock=True) is None:
        raise StaleDataError(f"run {cache.run_id} was finished by a parallel request")


async def record_activity(cache: ActiveRunCache, now: datetime, db: AsyncSession) -> None:
    """Set the run's last activity: fleet budgets count it in this period."""
    await lock_active_run(cache, db)  # a parallel request that started later may have been here first
    await book_earlier_days(cache, now, db)
    cache.last_event_at = max(now, cache.last_event_at or now)


async def book_earlier_days(cache: ActiveRunCache, now: datetime, db: AsyncSession) -> bool:
    """On a run's first activity of a new day, record its spend so far in the minute of its last turn, for budgets
    only. Every budget period starts at the start of a day. True if it wrote to a metric row."""
    today = period_start("daily", now)
    if (cache.last_event_at or cache.started_at) >= today:
        return False
    await lock_active_run(cache, db)  # a parallel request may have just done this
    last_active = cache.last_event_at or cache.started_at  # release 0.5.2 did not record SDK turns' time
    if last_active >= today:
        return False
    spent = cache.unbooked_cost_usd
    cache.booked_cost_usd = cache.cost_so_far_usd
    if spent:
        await _add_to_snapshot(cache.org_id, cache.project, cache.agent_name, cache.model, last_active,
                               {"budget_shift_usd": spent}, db)
    return spent > 0


async def rename_run(cache: ActiveRunCache, agent_name: str, db: AsyncSession) -> bool:
    """Give an unfinished run another agent name, and move its booked spend to that name's budgets. That spend
    counts on the day before the last activity, also when the run began earlier. True if it wrote to metric rows."""
    if agent_name == cache.agent_name:
        return False
    await lock_active_run(cache, db)
    booked, old_name = cache.booked_cost_usd, cache.agent_name
    cache.agent_name = agent_name
    if not booked or cache.last_event_at is None or agent_name == old_name:
        return False
    day_before = period_start("daily", cache.last_event_at) - timedelta(minutes=1)
    # In name order: two requests locking the same two rows in another order would deadlock
    for name, shift in sorted({old_name: -booked, agent_name: booked}.items()):
        await _add_to_snapshot(cache.org_id, cache.project, name, cache.model, day_before,
                               {"budget_shift_usd": shift}, db)
    return True


async def _handle_run_error(
    raw: dict, org_id: str, occurred_at: datetime, db: AsyncSession
) -> None:
    payload = raw.get("payload", {})
    # Without a usable count this stays 0: a resumed run reports all its turns again when it ends
    total_turns = await _new_turns(raw, org_id, _turn_count(payload.get("turn_count")), db)
    await _upsert_metric_snapshot(raw, org_id, occurred_at, total_turns, success=False, db=db)


async def _handle_circuit_state_change(
    raw: dict, org_id: str, occurred_at: datetime, db: AsyncSession
) -> list[Message]:
    payload = raw.get("payload", {})
    agent_name = raw.get("agent_name", "")
    project = raw.get("project", "default")
    resource = payload.get("resource", "")
    new_state = payload.get("new_state", "")

    db.add(CircuitBreakerEvent(
        org_id=org_id,
        project=project,
        agent_name=agent_name,
        resource=resource,
        prev_state=payload.get("prev_state", ""),
        new_state=new_state,
        failure_count=int(payload.get("failure_count") or 0),
        occurred_at=occurred_at,
    ))

    # Trigger alert evaluation
    try:
        if new_state == "open":
            return await fire_circuit_breaker_open(
                org_id=org_id,
                agent_name=agent_name,
                project=project,
                resource=resource,
                failure_count=int(payload.get("failure_count") or 0),
                occurred_at=occurred_at,
                db=db,
            )
        if new_state == "closed":
            return await resolve_circuit_breaker(
                org_id=org_id,
                agent_name=agent_name,
                project=project,
                resource=resource,
                db=db,
            )
    except Exception as exc:
        logger.debug("Alert trigger failed for circuit_state_change: %s", exc)
    return []


async def _upsert_metric_snapshot(
    raw: dict,
    org_id: str,
    occurred_at: datetime,
    total_turns: int | None,
    success: bool,
    db: AsyncSession,
) -> None:
    """
    Aggregate run metrics into the minute bucket and clean up ActiveRunCache. With total_turns None, count the
    active run's turns: read from the locked row, like its cost, so a parallel turn is in both or in neither.
    """
    # Read accumulated data from ActiveRunCache
    cache = await find_active_run(org_id, raw.get("run_id", ""), db, lock=True)
    counted_at = occurred_at
    if cache is not None:
        # A client's slow clock must not move the last turn's spend to a budget period that is already over
        counted_at = max(occurred_at, cache.last_event_at or occurred_at)
        await book_earlier_days(cache, counted_at, db)

    # Without one (e.g. a resumed run that failed again before a new turn), count it under the event's own agent
    project = cache.project if cache else raw.get("project", "default")
    agent_name = cache.agent_name if cache else raw.get("agent_name", "")
    model = cache.model if cache else ""
    input_tokens = cache.input_tokens if cache else 0
    output_tokens = cache.output_tokens if cache else 0
    cost_usd = cache.cost_so_far_usd if cache else 0.0
    started_at = cache.started_at if cache else occurred_at
    if total_turns is None:
        total_turns = cache.turns_so_far if cache else 0
    duration_ms = int((occurred_at - started_at).total_seconds() * 1000)
    if not 0 <= duration_ms <= MAX_INT32:  # e.g. one of the two is an arrival time: count the run without it
        duration_ms = 0

    await _add_to_snapshot(org_id, project, agent_name, model, counted_at, {
        "runs_total": 1,
        "runs_success": int(success),
        "runs_error": int(not success),
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": cost_usd,
        "budget_shift_usd": cache.unbooked_cost_usd - cost_usd if cache else 0.0,
        "total_turns": total_turns,
        "total_duration_ms": duration_ms,
    }, db)

    # Remove from active cache
    if cache is not None:
        await db.delete(cache)


async def _add_to_snapshot(
    org_id: str, project: str, agent_name: str, model: str, at: datetime, added: dict[str, float], db: AsyncSession
) -> None:
    """Add to the metric row of that minute, creating it when there is none."""
    # One atomic statement: concurrent requests add to the same row without losing runs
    key = {"org_id": org_id, "project": project, "agent_name": agent_name, "model": model,
           "bucket": at.replace(second=0, microsecond=0)}
    stmt = _insert(AgentMetricSnapshot, db).values(**key, **added)
    await db.execute(stmt.on_conflict_do_update(
        index_elements=list(key),
        set_={name: getattr(AgentMetricSnapshot, name) + stmt.excluded[name] for name in added},
    ))


async def _handle_audit_flush(raw: dict, org_id: str, db: AsyncSession) -> None:
    """Upsert AuditRun and insert AuditEvents from an audit_flush payload."""
    run_id = raw.get("run_id", "")
    payload = raw.get("payload", {})
    agent_name = raw.get("agent_name", "")
    project = raw.get("project", "default")
    final_root_hash = payload.get("final_root_hash", "")
    raw_events: list[dict] = payload.get("events", [])
    # What the SDK says it sent, not what arrived: verification compares the two
    event_count = int(payload.get("event_count", len(raw_events)))

    # Upsert AuditRun
    run = await find_run(org_id, run_id, db)
    if run is None:
        run = AuditRun(
            org_id=org_id,
            project=project,
            agent_name=agent_name,
            run_id=run_id,
            final_root_hash=final_root_hash,
            event_count=event_count,
            integrity="pending",
        )
        db.add(run)
    else:
        # A later flush may redeliver the log, or extend it (a failed run resumed), never replace what it holds
        if run.final_root_hash and (run.final_root_hash, run.event_count) != (final_root_hash, event_count):
            if not resumes_failed_log(run, await load_events(run, db), raw_events, final_root_hash, event_count):
                raise ValueError(f"run {run_id} already has an audit log with a different root or event count")
            run.integrity = "pending"
        run.final_root_hash = final_root_hash
        run.event_count = event_count
        # project and agent_name stay as first recorded: a new project would escape a legal hold
    first_root = raw_events[0].get("prev_root", "") if raw_events else ""
    if chain_version(first_root) is not None:
        run.genesis_root = first_root

    # Insert AuditEvents (skip on conflict — idempotent delivery)
    for idx, ev in enumerate(raw_events):
        existing = await db.execute(
            select(AuditEvent).where(AuditEvent.org_id == org_id, AuditEvent.event_id == ev.get("event_id", ""))
        )
        if existing.scalar_one_or_none() is not None:
            continue

        db.add(AuditEvent(
            run_id=run_id,
            org_id=org_id,
            event_id=ev.get("event_id", ""),
            event_type=ev.get("event_type", ""),
            actor=ev.get("actor", ""),
            payload_hash=ev.get("payload_hash", ""),
            prev_root=ev.get("prev_root", ""),
            leaf_hash=ev.get("leaf_hash", ""),
            seq=idx,
            timestamp=parse_utc_or_now(ev.get("timestamp")),
            verified=False,
        ))


async def _verify_run_background(run_id: str, org_id: str) -> None:
    """
    Background task: re-verify Merkle chain for a run and update integrity status.
    Runs after the ingest commit so all events are visible.
    """
    try:
        from app.database import SessionLocal
    except Exception as exc:
        logger.warning("verify_run_background: could not import SessionLocal: %s", exc)
        return
    try:
      async with SessionLocal() as db:
            run = await find_run(org_id, run_id, db)
            if run is None:
                return

            await record_and_send(await verify_run(run, db), db)
    except Exception as exc:
        logger.warning("verify_run_background failed for run %s: %s", run_id, exc, exc_info=True)
