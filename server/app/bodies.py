"""Request bodies: gzip decompression with a limit on the size it may reach."""

from __future__ import annotations

import zlib

# The most a request body may hold once decompressed. A full SDK batch is far smaller.
MAX_BODY_BYTES = 64 * 1024 * 1024
_CHUNK = 1024 * 1024  # decompressed a piece at a time, so a refused body costs no more than the limit


class BodyTooLarge(ValueError):
    """The body, once decompressed, would exceed the limit."""


def gunzip(data: bytes, limit: int = MAX_BODY_BYTES) -> bytes:
    """Decompress a gzip body (one or more members), stopping as soon as the output passes `limit`.

    Raises BodyTooLarge past the limit, and zlib.error or EOFError for a body that is not valid gzip.
    """
    out: list[bytes] = []
    remaining = limit
    while data:
        member = zlib.decompressobj(wbits=31)  # gzip header and trailer
        while not member.eof:
            chunk = member.decompress(data, _CHUNK)
            data = member.unconsumed_tail
            if not chunk and not data and not member.eof:
                raise EOFError("gzip body ends before the end of its data")
            remaining -= len(chunk)
            if remaining < 0:
                raise BodyTooLarge(f"decompressed body exceeds {limit} bytes")
            out.append(chunk)
        data = member.unused_data.lstrip(b"\x00")  # zero padding after a member, skipped as gzip.decompress does
    return b"".join(out)
