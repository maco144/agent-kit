"""agent-kit Cloud — FastAPI application."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db, init_db
from app.routers import alerts, audit, billing, budgets, compliance, ingest, metrics, otlp, support


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    _log = logging.getLogger("agentkit.cloud")

    # On startup: ensure tables exist (dev/test mode; production uses Alembic)
    if os.environ.get("DATABASE_URL", "").startswith("sqlite"):
        await init_db()

    # The alert worker normally runs as its own container (python -m app.worker).
    # ENABLE_ALERT_WORKER=1 runs it in-process instead, for local development.
    worker_task = None
    if os.environ.get("ENABLE_ALERT_WORKER", "").lower() in ("1", "true"):
        from app.worker import run_forever

        worker_task = asyncio.create_task(run_forever(), name="agentkit-alert-worker")
        _log.info("Alert evaluation worker started in-process (60s cadence)")

    yield

    # On shutdown: cancel background worker if running
    if worker_task and not worker_task.done():
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass


app = FastAPI(
    title="agent-kit Cloud",
    description="Ingest API and audit trail service for agent-kit.",
    version="0.1.0",
    lifespan=lifespan,
)



def cors_origins() -> list[str]:
    """Browser origins allowed to call the API: AGENTKIT_CORS_ORIGINS, comma-separated, empty by default."""
    raw = os.environ.get("AGENTKIT_CORS_ORIGINS", "")
    origins = [o.strip().rstrip("/") for o in raw.split(",") if o.strip()]
    if "*" in origins:
        raise ValueError("AGENTKIT_CORS_ORIGINS lists origins such as https://app.example.com, not '*'")
    return origins


def add_cors(target: FastAPI) -> None:
    target.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins(),
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )


add_cors(app)

app.include_router(ingest.router)
app.include_router(audit.router)
app.include_router(metrics.router)
app.include_router(alerts.router)
app.include_router(support.router)
app.include_router(otlp.router)
app.include_router(budgets.router)
app.include_router(billing.router)
app.include_router(compliance.wellknown_router)
app.include_router(compliance.router)


@app.get("/", tags=["meta"])
async def root() -> dict[str, str]:
    """Public service pointer — the API itself lives under /v1 and needs an API key."""
    return {
        "service": "agent-kit Cloud",
        "version": app.version,
        "docs": "/docs",
        "health": "/healthz",
        "source": "https://github.com/maco144/agent-kit",
    }


HEALTH_DB_TIMEOUT_SECONDS = 3.0  # under the compose healthcheck's 5s timeout


@app.get("/healthz", tags=["meta"], response_model=None)
async def health(db: AsyncSession = Depends(get_db)) -> dict[str, str] | JSONResponse:
    """200 when the database answers a trivial query, 503 when it cannot be reached."""
    try:
        await asyncio.wait_for(db.execute(text("SELECT 1")), HEALTH_DB_TIMEOUT_SECONDS)
    except Exception as exc:  # any failure to reach the database means not healthy
        logging.getLogger("agentkit.cloud").warning("Health check: database unreachable: %s", type(exc).__name__)
        return JSONResponse(status_code=503, content={"status": "unavailable", "database": "unreachable"})
    return {"status": "ok"}
