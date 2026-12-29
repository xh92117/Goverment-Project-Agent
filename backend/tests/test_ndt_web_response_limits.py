"""Zero-network regressions for bounded web response streaming."""

import asyncio
import gzip
import json
import threading
import zlib
from types import SimpleNamespace

import httpx
import pytest

from deerflow.community import response_limits as limits
from deerflow.community.agent_reach import tools as agent
from deerflow.community.hybrid_search import tools as hybrid
from deerflow.community.jina_ai import jina_client
from deerflow.community.jina_ai import tools as jina
from deerflow.community.simple_web import tools as simple

URL = "https://example.com/public"


class SyncStream(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.read_count, self.closed = chunks, 0, False

    def __iter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            yield chunk

    def close(self):
        self.closed = True


class AsyncStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks, self.read_count, self.closed = chunks, 0, False
        self.entered, self.release = None, None

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read_count += 1
            if self.entered is not None:
                self.entered.set()
                await self.release.wait()
            yield chunk

    async def aclose(self):
        self.closed = True


@pytest.fixture(autouse=True)
def isolated_readers(monkeypatch):
    monkeypatch.setattr(simple.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))])
    monkeypatch.setattr(limits, "MAX_RESPONSE_BYTES", 1024)
    monkeypatch.setattr(limits, "RESPONSE_CHUNK_BYTES", 64)
    monkeypatch.setattr(simple, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr(hybrid, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr(jina, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr(jina_client, "_connection_failures", {})


def reader(monkeypatch, path, chunks, headers=None):
    stream = AsyncStream(chunks) if path in {"jina", "agent"} else SyncStream(chunks)
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, headers={"content-type": "text/plain", **(headers or {})}, stream=stream, request=request))
    if path in {"jina", "agent"}:
        client = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client(transport=transport))
        def call():
            if path == "agent":
                return json.loads(asyncio.run(agent.web_fetch_tool.ainvoke({"url": URL})))
            return asyncio.run(jina_client.JinaClient().crawl(URL))
    else:
        client = httpx.Client
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=transport))
        def call():
            if path == "direct":
                return simple._fetch_direct_text(URL, max_chars=10000, tool_name="web_fetch", allowed_domains=["example.com"], public=True)
            if path == "hybrid":
                return hybrid._fetch_direct(URL, 10000, {})
            return simple._fetch_readable_text(URL, max_chars=10000, tool_name="web_fetch")
    return call, stream


@pytest.mark.parametrize("path", ["direct", "reader", "jina", "hybrid"])
def test_declared_oversize_is_rejected_before_body_and_closed(monkeypatch, path):
    call, stream = reader(monkeypatch, path, [b"not read"], {"content-length": "1025"})
    with pytest.raises(limits.ResponseTooLarge):
        call()
    assert stream.read_count == 0 and stream.closed


@pytest.mark.parametrize("path", ["direct", "reader", "jina", "hybrid"])
@pytest.mark.parametrize("declared", [None, "1", "invalid"])
def test_actual_limit_catches_missing_or_false_length(monkeypatch, path, declared):
    headers = {"content-length": declared} if declared is not None else {}
    call, stream = reader(monkeypatch, path, [b"x" * 64] * 40, headers)
    with pytest.raises(limits.ResponseTooLarge):
        call()
    assert stream.read_count == 17 and stream.closed


@pytest.mark.parametrize("path", ["direct", "reader", "jina", "hybrid"])
def test_gzip_bomb_is_rejected_after_bounded_decoding(monkeypatch, path):
    compressed = gzip.compress(b"x" * 1000000)
    call, stream = reader(monkeypatch, path, [compressed], {"content-encoding": "gzip"})
    with pytest.raises(limits.ResponseTooLarge, match="Decoded"):
        call()
    assert stream.closed


@pytest.mark.parametrize("path", ["direct", "reader", "jina", "hybrid"])
@pytest.mark.parametrize("encoding", ["identity", "gzip", "deflate", "raw_deflate"])
def test_supported_encoding_at_limit_is_complete(monkeypatch, path, encoding):
    body = b"x" * 1024
    encoded = body
    if encoding == "gzip":
        encoded = gzip.compress(body)
    elif encoding in {"deflate", "raw_deflate"}:
        encoder = zlib.compressobj(wbits=zlib.MAX_WBITS if encoding == "deflate" else -zlib.MAX_WBITS)
        encoded = encoder.compress(body) + encoder.flush()
    call, stream = reader(monkeypatch, path, [encoded], {"content-encoding": encoding.replace("raw_", "")})
    assert call() == body.decode()
    assert stream.closed


@pytest.mark.parametrize("path", ["direct", "reader", "jina"])
def test_binary_mime_is_rejected_before_reading(monkeypatch, path):
    call, stream = reader(monkeypatch, path, [b"binary"], {"content-type": "application/pdf"})
    if path == "jina":
        assert "binary documents" in call()
    else:
        with pytest.raises(ValueError, match="binary documents"):
            call()
    assert stream.read_count == 0 and stream.closed


@pytest.mark.parametrize("headers", [{"content-type": "application/json"}, {"content-type": "application/xhtml+xml"}, {"content-type": ""}])
def test_existing_public_text_mime_policy_remains_accepted(monkeypatch, headers):
    call, stream = reader(monkeypatch, "direct", [b"public data"], headers)
    assert call() == "public data" and stream.closed


@pytest.mark.parametrize("path", ["direct", "reader", "jina", "hybrid"])
def test_incomplete_compression_never_returns_partial_success(monkeypatch, path):
    encoded = gzip.compress(b"readable partial body")[:-4]
    call, stream = reader(monkeypatch, path, [encoded], {"content-encoding": "gzip"})
    if path == "jina":
        assert call().startswith("Error:")
    else:
        with pytest.raises(httpx.DecodingError):
            call()
    assert stream.closed


def test_jina_recovery_oversize_does_not_retry_origin(monkeypatch):
    reader(monkeypatch, "jina", [b"x" * 1025])
    calls = []
    def unavailable_origin(*args, **kwargs):
        calls.append("origin")
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(jina, "_fetch_direct_page", unavailable_origin)
    with pytest.raises(limits.ResponseTooLarge):
        asyncio.run(jina.web_fetch_tool.ainvoke({"url": URL}))
    assert calls == ["origin"]


def test_legacy_reader_oversize_does_not_start_direct_fallback(monkeypatch):
    reader(monkeypatch, "reader", [b"x" * 1025])
    monkeypatch.setattr(simple, "_fetch_direct_text", lambda *args, **kwargs: pytest.fail("Oversize must not start another download"))
    with pytest.raises(limits.ResponseTooLarge):
        simple.web_fetch_tool.invoke({"url": URL})


def test_hybrid_reader_oversize_does_not_start_direct_fallback(monkeypatch):
    reader(monkeypatch, "reader", [b"x" * 1025])
    monkeypatch.setattr(hybrid, "_fetch_direct", lambda *args, **kwargs: pytest.fail("Oversize must not start another download"))
    with pytest.raises(limits.ResponseTooLarge):
        hybrid.web_fetch_tool.invoke({"url": URL})


def test_hybrid_direct_preserves_existing_mime_policy(monkeypatch):
    call, stream = reader(monkeypatch, "hybrid", [b"legacy text"], {"content-type": "application/octet-stream"})
    assert call() == "legacy text" and stream.closed


@pytest.mark.parametrize("path", ["jina", "agent"])
def test_native_async_cancellation_closes_response(monkeypatch, path):
    _, stream = reader(monkeypatch, path, [b"pending"])

    async def check():
        stream.entered, stream.release = asyncio.Event(), asyncio.Event()
        pending = asyncio.create_task(jina_client.JinaClient().crawl(URL) if path == "jina" else agent.web_fetch_tool.ainvoke({"url": URL}))
        async with asyncio.timeout(5):
            await stream.entered.wait()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert stream.closed

    asyncio.run(check())


@pytest.mark.parametrize("chunks,headers", [
    ([b"not read"], {"content-length": "1025"}),
    ([b"x" * 64] * 40, {}),
    ([b"x" * 64] * 40, {"content-length": "1"}),
    ([gzip.compress(b"x" * 1000000)], {"content-encoding": "gzip"}),
])
def test_agent_reader_oversize_retains_failure_contract_without_fallback(monkeypatch, chunks, headers):
    call, stream = reader(monkeypatch, "agent", chunks, headers)
    monkeypatch.setattr(simple, "_fetch_direct_text", lambda *args, **kwargs: pytest.fail("Oversize must not start another download"))
    result = call()
    assert result["status"] == "failed" and result["error"] == "page_unreadable"
    assert result["diagnostics"] == [{"provider": "jina", "error": "ResponseTooLarge"}]
    assert stream.closed


def test_agent_reader_success_preserves_content(monkeypatch):
    call, stream = reader(monkeypatch, "agent", [b"x" * 1024])
    result = call()
    assert result["status"] == "ok" and result["content"] == "x" * 1024 and stream.closed


def test_agent_reader_rejects_binary_mime_before_reading(monkeypatch):
    call, stream = reader(monkeypatch, "agent", [b"binary"], {"content-type": "application/pdf"})
    monkeypatch.setattr(simple, "_fetch_direct_text", lambda *args, **kwargs: "readable public text " * 10)
    result = call()
    assert result["status"] == "ok" and result["provider"] == "direct"
    assert result["diagnostics"] == [{"provider": "jina", "error": "ValueError"}]
    assert stream.read_count == 0 and stream.closed


def test_agent_direct_first_oversize_does_not_start_reader(monkeypatch):
    def oversized(*args, **kwargs):
        raise limits.ResponseTooLarge("too large")
    monkeypatch.setattr(simple, "_fetch_direct_text", oversized)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: pytest.fail("Oversize must not start another download"))
    result = json.loads(asyncio.run(agent.web_fetch_tool.ainvoke({"url": "https://std.samr.gov.cn/gb/search/gbDetailed?id=public"})))
    assert result["status"] == "failed" and result["diagnostics"] == [{"provider": "direct", "error": "ResponseTooLarge"}]


def test_decoder_never_materializes_expanded_bomb(monkeypatch):
    native_decoder = zlib.decompressobj
    requested, produced = [], []
    class TracedDecoder:
        def __init__(self, *args):
            self.decoder = native_decoder(*args)
        def __getattr__(self, name):
            return getattr(self.decoder, name)
        def decompress(self, data, max_length):
            requested.append(max_length)
            output = self.decoder.decompress(data, max_length)
            produced.append(len(output))
            return output
    monkeypatch.setattr(zlib, "decompressobj", TracedDecoder)
    call, _ = reader(monkeypatch, "reader", [gzip.compress(b"x" * 1000000)], {"content-encoding": "gzip"})
    with pytest.raises(limits.ResponseTooLarge):
        call()
    assert requested and max(requested) <= 1025 and max(produced) <= 1025


def test_redirect_body_is_not_downloaded_and_both_responses_close(monkeypatch):
    redirected, target = SyncStream([b"x" * 10000]), SyncStream([b"public target"])
    def respond(request):
        if request.url.path == "/public":
            return httpx.Response(302, headers={"location": "/target", "content-length": "10000"}, stream=redirected, request=request)
        return httpx.Response(200, stream=target, request=request)
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(respond)))
    assert simple._fetch_direct_text(URL, max_chars=10000, tool_name="web_fetch", allowed_domains=["example.com"], public=True) == "public target"
    assert redirected.read_count == 0 and redirected.closed and target.closed


def test_direct_fallback_cancellation_waits_until_stream_closes(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    class BlockingStream(SyncStream):
        def __iter__(self):
            entered.set()
            assert release.wait(5)
            yield from super().__iter__()
    stream = BlockingStream([b"public target"])
    client = httpx.Client
    transport = httpx.MockTransport(lambda request: httpx.Response(200, stream=stream, request=request))
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=transport))

    async def check():
        pending = asyncio.create_task(jina.web_fetch_tool.coroutine(URL, max_chars=10000))
        try:
            async with asyncio.timeout(5):
                while not entered.is_set():
                    await asyncio.sleep(0.005)
            for _ in range(2):
                pending.cancel()
                await asyncio.sleep(0.01)
                assert not pending.done() and not stream.closed
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert stream.closed
        finally:
            release.set()
            await asyncio.gather(pending, return_exceptions=True)
    asyncio.run(check())
