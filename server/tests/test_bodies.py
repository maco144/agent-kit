"""Limited gzip decompression of request bodies, and the 413 answer on both ingest routes."""

from __future__ import annotations

import gzip
import os
import tracemalloc
import zlib

import pytest

from app.bodies import MAX_BODY_BYTES, BodyTooLarge, gunzip

BOMB_BYTES = 1024 * 1024 * 1024  # 1 GiB of zeros, about 1 MB compressed


@pytest.fixture(scope="module")
def bomb() -> bytes:
    packer = zlib.compressobj(9, wbits=31)
    zeros = bytes(1024 * 1024)
    parts = [packer.compress(zeros) for _ in range(BOMB_BYTES // len(zeros))]
    return b"".join(parts) + packer.flush()


def test_gunzip_matches_gzip_for_one_or_more_members():
    assert gunzip(gzip.compress(b"abc")) == b"abc"
    assert gunzip(gzip.compress(b"ab") + gzip.compress(b"c")) == b"abc"
    assert gunzip(b"") == b""
    assert gunzip(gzip.compress(b"ab") + bytes(4) + gzip.compress(b"c") + bytes(9)) == b"abc"
    big = os.urandom(3 * 1024 * 1024 + 7) + bytes(5 * 1024 * 1024)  # spans many decompressed pieces
    assert gunzip(gzip.compress(big)) == big


def test_gunzip_allows_exactly_the_limit_and_refuses_one_byte_more():
    assert gunzip(gzip.compress(b"x" * 10), limit=10) == b"x" * 10
    with pytest.raises(BodyTooLarge):
        gunzip(gzip.compress(b"x" * 11), limit=10)
    with pytest.raises(BodyTooLarge):  # the limit covers all members together
        gunzip(gzip.compress(b"x" * 6) * 2, limit=10)


@pytest.mark.parametrize("body", [b"plain", gzip.compress(b"abc")[:-3], gzip.compress(b"abc") + b"junk"])
def test_gunzip_refuses_invalid_gzip(body):
    with pytest.raises((zlib.error, EOFError)):
        gunzip(body)


def test_bomb_is_refused_without_expanding_it(bomb):
    assert len(bomb) < 2 * 1024 * 1024
    tracemalloc.start()
    try:
        with pytest.raises(BodyTooLarge):
            gunzip(bomb)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < MAX_BODY_BYTES + 8 * 1024 * 1024  # never much past the limit, far below the 1 GiB it holds


@pytest.mark.asyncio
async def test_events_route_answers_413_to_a_bomb(client, bomb):
    resp = await client.post(
        "/v1/events",
        content=bomb,
        headers={"Content-Encoding": "gzip", "Content-Type": "application/x-ndjson"},
    )
    assert resp.status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["application/x-protobuf", "application/json"])
async def test_traces_route_answers_413_to_a_bomb(client, bomb, content_type):
    resp = await client.post(
        "/v1/traces", content=bomb, headers={"Content-Encoding": "gzip", "Content-Type": content_type}
    )
    assert resp.status_code == 413
