"""Server test configuration — shared async engine with StaticPool."""

from __future__ import annotations

import hashlib
import os
import shutil
import socket
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.models import ApiKey, Organization

# Single in-memory engine shared for the full test session
_engine = create_async_engine(
    "sqlite+aiosqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
_TestSession = async_sessionmaker(
    bind=_engine, class_=AsyncSession, expire_on_commit=False
)


async def _override_get_db():
    async with _TestSession() as session:
        yield session


app.dependency_overrides[get_db] = _override_get_db


@pytest.fixture(scope="session", autouse=True)
async def create_tables():
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    # aiosqlite >= 0.22 worker threads are non-daemon; an open StaticPool
    # connection keeps pytest from exiting.
    await _engine.dispose()


@pytest.fixture
async def db():
    async with _TestSession() as session:
        yield session


async def new_key(db, org: Organization, scope: str = "ingest") -> str:
    raw_key = f"akt_live_{uuid.uuid4().hex}"
    db.add(ApiKey(
        org_id=org.id,
        name=f"test {scope} key",
        key_prefix=raw_key[:12],
        key_hash=hashlib.sha256(raw_key.encode()).hexdigest(),
        scope=scope,
    ))
    await db.commit()
    return raw_key


async def new_org(db, name: str = "Test Org") -> tuple[Organization, str]:
    """A unique org + ordinary (ingest) API key."""
    org = Organization(id=str(uuid.uuid4()), name=name)
    db.add(org)
    await db.flush()
    return org, await new_key(db, org)


def client_for(raw_key: str) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": f"Bearer {raw_key}"},
    )


@pytest.fixture
async def org_and_key(db) -> tuple[Organization, str]:
    return await new_org(db)


@pytest.fixture
async def client(org_and_key) -> AsyncClient:
    async with client_for(org_and_key[1]) as c:
        yield c


@pytest.fixture
async def admin_client(db, org_and_key) -> AsyncClient:
    """The same org as `client`, with an admin key."""
    async with client_for(await new_key(db, org_and_key[0], "admin")) as c:
        yield c


@pytest.fixture
async def other_client(db) -> AsyncClient:
    """A different org than `client`, with an ingest key."""
    async with client_for((await new_org(db, "Other Org"))[1]) as c:
        yield c


SERVER_DIR = Path(__file__).parents[1]


def _postgres_bin() -> Path | None:
    initdb = shutil.which("initdb") or max(Path("/usr/lib/postgresql").glob("*/bin/initdb"), default=None)
    return Path(initdb).parent if initdb else None


PG_BIN = _postgres_bin()
# CI must run these tests, so a runner without Postgres fails there instead of skipping.
needs_postgres = pytest.mark.skipif(
    (PG_BIN is None or os.geteuid() == 0) and not os.environ.get("CI"),
    reason="Postgres is not installed, or refuses to run as root",
)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def postgres_url(tmp_path_factory):
    """A migrated throwaway cluster from the installed Postgres binaries (preinstalled on GitHub's Ubuntu runners)."""
    assert PG_BIN is not None, "Postgres is not installed"
    tmp = tmp_path_factory.mktemp("postgres")
    data, port = tmp / "data", free_port()
    subprocess.run([PG_BIN / "initdb", "-D", data, "-U", "agentkit", "-A", "trust", "-N"],
                   check=True, stdout=subprocess.DEVNULL)
    options = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories='' -c fsync=off"
    subprocess.run([PG_BIN / "pg_ctl", "-D", data, "-l", tmp / "log", "-o", options, "-w", "start"],
                   check=True, stdout=subprocess.DEVNULL)
    try:
        url = f"postgresql+asyncpg://agentkit@127.0.0.1:{port}/postgres"
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                       cwd=SERVER_DIR, env={**os.environ, "DATABASE_URL": url}, check=True, capture_output=True)
        yield url
    finally:
        subprocess.run([PG_BIN / "pg_ctl", "-D", data, "-m", "immediate", "stop"],
                       check=True, stdout=subprocess.DEVNULL)
