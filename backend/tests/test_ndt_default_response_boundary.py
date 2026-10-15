"""Offline checks using the default 2 MiB streaming limit, without monkeypatches."""

import asyncio
import gzip
import zlib

import httpx
import pytest

from deerflow.community import response_limits as limits


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("encoding", ["identity", "gzip", "deflate"])
@pytest.mark.parametrize("extra", [0, 1])
def test_default_actual_decoded_boundary(mode, encoding, extra):
    assert limits.MAX_RESPONSE_BYTES == 2 * 1024 * 1024
    body = b"x" * (limits.MAX_RESPONSE_BYTES + extra)
    wire = {"identity": lambda value: value, "gzip": gzip.compress,
            "deflate": zlib.compress}[encoding](body)
    response = httpx.Response(
        200, headers={"content-type": "text/plain", "content-encoding": encoding},
        stream=httpx.ByteStream(wire),
    )
    # No Content-Length: the stream and decoded counters must enforce the bound.
    assert "content-length" not in response.headers

    async def read_async():
        try:
            return await limits.aread_response_text(response)
        finally:
            await response.aclose()

    def read_sync():
        try:
            return limits.read_response_text(response)
        finally:
            response.close()

    read = read_sync if mode == "sync" else lambda: asyncio.run(read_async())
    if extra:
        with pytest.raises(limits.ResponseTooLarge):
            read()
    else:
        assert read() == body.decode("ascii")
    assert response.is_closed
