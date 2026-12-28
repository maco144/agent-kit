"""POST /v1/traces — OTLP/HTTP trace ingest for GenAI spans."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_org
from app.bodies import BodyTooLarge
from app.budgets import evaluate_after_ingest
from app.database import get_db
from app.models import Organization
from app.otlp.assembler import assemble
from app.otlp.decode import JSON, PROTOBUF, DecodeError, decode_request, encode_response
from app.plans import run_limit
from app.routers.ingest import retry_later

router = APIRouter(tags=["otlp"])


@router.post("/v1/traces")
async def export_traces(
    request: Request,
    org: Organization = Depends(get_current_org),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """
    Accept an OTLP/HTTP trace export (protobuf or JSON, optionally gzip).

    GenAI spans (OpenTelemetry GenAI semantic conventions or OpenInference) become
    agent-kit runs; other spans are accepted and ignored.
    """
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type not in (PROTOBUF, JSON):
        return Response(status_code=415)

    try:
        batch = decode_request(
            await request.body(), content_type, request.headers.get("content-encoding", "")
        )
    except BodyTooLarge as exc:
        raise HTTPException(status_code=413, detail=str(exc))
    except DecodeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        result = await assemble(batch.spans, org.id, db, limit=run_limit(org))
    except Exception as exc:
        # Another request extended or finished the same run concurrently; exporters retry 503, not 500.
        if not (isinstance(exc, IntegrityError) or retry_later(exc)):
            raise
        await db.rollback()
        return Response(status_code=503, headers={"Retry-After": "1"})

    await evaluate_after_ingest(org.id, db)
    error_message = batch.error_message
    if result.spans_refused:
        over = "spans of new runs refused: this month's run limit is reached"
        error_message = f"{error_message}; {over}" if error_message else over

    return Response(
        content=encode_response(content_type, batch.rejected + result.spans_refused, error_message),
        media_type=content_type,
    )
