"""The root path points visitors at the docs and health check instead of a bare 404."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from app.main import app


async def test_root_describes_the_service():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
        resp = await anon.get("/")  # no API key: this route is public

    assert resp.status_code == 200
    body = resp.json()
    assert body["service"] == "agent-kit Cloud"
    assert body["docs"] == "/docs"
    assert body["health"] == "/healthz"
    assert body["version"]


async def test_healthz_answers_503_when_the_database_cannot_be_reached(tmp_path):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.database import get_db

    # A SQLite file inside a directory that does not exist: every connect attempt fails
    broken = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'missing' / 'db.sqlite'}")
    sessions = async_sessionmaker(bind=broken, class_=AsyncSession)

    async def unreachable_db():
        async with sessions() as session:
            yield session

    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = unreachable_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as anon:
            resp = await anon.get("/healthz")
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous
        await broken.dispose()

    assert resp.status_code == 503
    assert resp.json()["status"] == "unavailable"

