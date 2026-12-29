"""Tests for JinaClient async crawl method."""

import json
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

import deerflow.community.jina_ai.jina_client as jina_client_module
from deerflow.community.jina_ai.jina_client import JinaClient
from deerflow.community.jina_ai.tools import (
    _coerce_bool,
    _coerce_proxy,
    _coerce_timeout,
    web_fetch_tool,
)
from deerflow.utils.readability import Article


@asynccontextmanager
async def _mock_post_stream(self, method, url, **kwargs):
    response = await self.post(url, **kwargs)
    streamed = httpx.Response(response.status_code, headers=response.headers,
                              request=response.request, stream=httpx.ByteStream(response.content))
    try:
        yield streamed
    finally:
        await streamed.aclose()


@pytest.fixture(autouse=True)
def isolated_reader_state(monkeypatch):
    monkeypatch.setattr("deerflow.community.simple_web.tools.socket.getaddrinfo", lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))])
    monkeypatch.setattr(jina_client_module, "_connection_failures", {})
    monkeypatch.setattr(httpx.AsyncClient, "stream", _mock_post_stream)
    def unavailable_direct(*args, **kwargs):
        raise RuntimeError("offline direct reader")
    monkeypatch.setattr("deerflow.community.jina_ai.tools._fetch_direct_page", unavailable_direct)


@pytest.fixture
def jina_client():
    return JinaClient()


@pytest.mark.anyio
async def test_crawl_success(jina_client, monkeypatch):
    """Test successful crawl returns response text."""

    async def mock_post(self, url, **kwargs):
        return httpx.Response(200, text="<html><body>Hello</body></html>", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result == "<html><body>Hello</body></html>"


@pytest.mark.anyio
async def test_crawl_non_200_status(jina_client, monkeypatch):
    """Test that non-200 status returns error message."""

    async def mock_post(self, url, **kwargs):
        return httpx.Response(429, text="Rate limited", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result.startswith("Error:")
    assert "429" in result


@pytest.mark.anyio
async def test_crawl_empty_response(jina_client, monkeypatch):
    """Test that empty response returns error message."""

    async def mock_post(self, url, **kwargs):
        return httpx.Response(200, text="", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result.startswith("Error:")
    assert "empty" in result.lower()


@pytest.mark.anyio
async def test_crawl_whitespace_only_response(jina_client, monkeypatch):
    """Test that whitespace-only response returns error message."""

    async def mock_post(self, url, **kwargs):
        return httpx.Response(200, text="   \n  ", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result.startswith("Error:")
    assert "empty" in result.lower()


@pytest.mark.anyio
async def test_crawl_network_error(jina_client, monkeypatch):
    """Test that network errors are handled gracefully."""

    async def mock_post(self, url, **kwargs):
        raise httpx.ConnectError("Connection refused")

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    result = await jina_client.crawl("https://example.com")
    assert result.startswith("Error:")
    assert "failed" in result.lower()


@pytest.mark.anyio
async def test_crawl_transient_failure_logs_without_traceback(jina_client, monkeypatch, caplog):
    """Transient network failures must log at WARNING without a traceback and include the exception type."""

    async def mock_post(self, url, **kwargs):
        raise httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)

    with caplog.at_level(logging.DEBUG, logger="deerflow.community.jina_ai.jina_client"):
        result = await jina_client.crawl("https://example.com")

    jina_records = [r for r in caplog.records if r.name == "deerflow.community.jina_ai.jina_client"]
    assert len(jina_records) == 1, f"expected exactly one log record, got {len(jina_records)}"
    record = jina_records[0]
    assert record.levelno == logging.WARNING, f"expected WARNING, got {record.levelname}"
    assert record.exc_info is None, "transient failures must not attach a traceback"
    assert "ConnectTimeout" in record.getMessage()
    assert result.startswith("Error:")
    assert "ConnectTimeout" in result


@pytest.mark.anyio
async def test_crawl_passes_headers(jina_client, monkeypatch):
    """Test that correct headers are sent."""
    captured_headers = {}

    async def mock_post(self, url, **kwargs):
        captured_headers.update(kwargs.get("headers", {}))
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    await jina_client.crawl("https://example.com", return_format="markdown", timeout=30)
    assert captured_headers["X-Return-Format"] == "markdown"
    assert captured_headers["X-Timeout"] == "30"


@pytest.mark.anyio
async def test_crawl_passes_proxy_to_httpx_client(jina_client, monkeypatch):
    """Explicit proxy config should be passed to httpx.AsyncClient."""
    captured_client_kwargs = {}

    class MockAsyncClient:
        stream = _mock_post_stream

        def __init__(self, **kwargs):
            captured_client_kwargs.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, **kwargs):
            return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    result = await jina_client.crawl("https://example.com", proxy="http://127.0.0.1:7890")

    assert result == "ok"
    assert captured_client_kwargs["proxy"] == "http://127.0.0.1:7890"
    assert captured_client_kwargs["trust_env"] is False
    assert captured_client_kwargs["follow_redirects"] is False


@pytest.mark.anyio
async def test_crawl_can_disable_trust_env(jina_client, monkeypatch):
    """Callers can disable environment proxy lookup for deterministic networking."""
    captured_client_kwargs = {}

    class MockAsyncClient:
        stream = _mock_post_stream

        def __init__(self, **kwargs):
            captured_client_kwargs.update(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return None

        async def post(self, url, **kwargs):
            return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)

    result = await jina_client.crawl("https://example.com", trust_env=False)

    assert result == "ok"
    assert captured_client_kwargs == {"trust_env": False, "follow_redirects": False}


@pytest.mark.anyio
async def test_crawl_includes_api_key_when_set(jina_client, monkeypatch):
    """Test that Authorization header is set when JINA_API_KEY is available."""
    captured_headers = {}

    async def mock_post(self, url, **kwargs):
        captured_headers.update(kwargs.get("headers", {}))
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    monkeypatch.setenv("JINA_API_KEY", "test-key-123")
    await jina_client.crawl("https://example.com")
    assert captured_headers["Authorization"] == "Bearer test-key-123"


@pytest.mark.anyio
async def test_crawl_warns_once_when_api_key_missing(jina_client, monkeypatch, caplog):
    """Test that the missing API key warning is logged only once."""
    jina_client_module._api_key_warned = False

    async def mock_post(self, url, **kwargs):
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    monkeypatch.delenv("JINA_API_KEY", raising=False)

    with caplog.at_level(logging.WARNING, logger="deerflow.community.jina_ai.jina_client"):
        await jina_client.crawl("https://example.com")
        await jina_client.crawl("https://example.com")

    warning_count = sum(1 for record in caplog.records if "Jina API key is not set" in record.message)
    assert warning_count == 1


@pytest.mark.anyio
async def test_crawl_no_auth_header_without_api_key(jina_client, monkeypatch):
    """Test that no Authorization header is set when JINA_API_KEY is not available."""
    jina_client_module._api_key_warned = False
    captured_headers = {}

    async def mock_post(self, url, **kwargs):
        captured_headers.update(kwargs.get("headers", {}))
        return httpx.Response(200, text="ok", request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx.AsyncClient, "post", mock_post)
    monkeypatch.delenv("JINA_API_KEY", raising=False)
    await jina_client.crawl("https://example.com")
    assert "Authorization" not in captured_headers


@pytest.mark.anyio
async def test_web_fetch_tool_returns_error_on_crawl_failure(monkeypatch):
    """Test that web_fetch_tool short-circuits and returns the error string when crawl fails."""

    async def mock_crawl(self, url, **kwargs):
        return "Error: Jina API returned status 429: Rate limited"

    mock_config = MagicMock()
    mock_config.get_tool_config.return_value = None
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    result = await web_fetch_tool.ainvoke("https://example.com")
    assert result.startswith("Error:")
    assert "429" in result


@pytest.mark.anyio
async def test_web_fetch_tool_returns_markdown_on_success(monkeypatch):
    """Test that web_fetch_tool returns extracted markdown on successful crawl."""

    async def mock_crawl(self, url, **kwargs):
        return "<html><body><p>Hello world</p></body></html>"

    mock_config = MagicMock()
    mock_config.get_tool_config.return_value = None
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    result = await web_fetch_tool.ainvoke("https://example.com")
    assert "Hello world" in result
    assert not result.startswith("Error:")
    assert "source=jina_ai_recovery" in result


@pytest.mark.anyio
async def test_web_fetch_tool_forwards_proxy_and_trust_env(monkeypatch):
    """web_fetch tool config should be forwarded to JinaClient.crawl."""
    captured_crawl_kwargs = {}

    async def mock_crawl(self, url, **kwargs):
        captured_crawl_kwargs.update(kwargs)
        return "<html><body><p>Hello world</p></body></html>"

    mock_config = MagicMock()
    mock_tool_config = MagicMock()
    mock_tool_config.model_extra = {
        "timeout": "20",
        "proxy": "http://host.docker.internal:7890",
        "trust_env": "false",
    }
    mock_config.get_tool_config.return_value = mock_tool_config
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)

    result = await web_fetch_tool.ainvoke("https://example.com")

    assert "Hello world" in result
    assert captured_crawl_kwargs == {
        "return_format": "html",
        "timeout": 20,
        "proxy": "http://host.docker.internal:7890",
        "trust_env": False,
    }


@pytest.mark.anyio
async def test_web_fetch_tool_ignores_empty_proxy(monkeypatch):
    """Empty proxy values from unresolved env vars should not be passed to httpx."""
    captured_crawl_kwargs = {}

    async def mock_crawl(self, url, **kwargs):
        captured_crawl_kwargs.update(kwargs)
        return "<html><body><p>Hello world</p></body></html>"

    mock_config = MagicMock()
    mock_tool_config = MagicMock()
    mock_tool_config.model_extra = {"proxy": "   ", "trust_env": True}
    mock_config.get_tool_config.return_value = mock_tool_config
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)

    result = await web_fetch_tool.ainvoke("https://example.com")

    assert "Hello world" in result
    assert captured_crawl_kwargs["proxy"] is None
    assert captured_crawl_kwargs["trust_env"] is True


@pytest.mark.anyio
async def test_web_fetch_tool_offloads_extraction_to_thread(monkeypatch):
    """Test that readability extraction is offloaded via asyncio.to_thread to avoid blocking the event loop."""
    import asyncio

    async def mock_crawl(self, url, **kwargs):
        return "<html><body><p>threaded</p></body></html>"

    mock_config = MagicMock()
    mock_config.get_tool_config.return_value = None
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: mock_config)
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)

    to_thread_called = False
    original_to_thread = asyncio.to_thread

    async def tracking_to_thread(func, *args, **kwargs):
        nonlocal to_thread_called
        to_thread_called = True
        return await original_to_thread(func, *args, **kwargs)

    monkeypatch.setattr("deerflow.community.jina_ai.tools.asyncio.to_thread", tracking_to_thread)
    result = await web_fetch_tool.ainvoke("https://example.com")
    assert to_thread_called, "extract_article must be called via asyncio.to_thread to avoid blocking the event loop"
    assert "threaded" in result


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        (True, False, True),
        (False, True, False),
        ("true", False, True),
        ("YES", False, True),
        (" on ", False, True),
        ("1", False, True),
        ("false", True, False),
        ("No", True, False),
        ("off", True, False),
        ("0", True, False),
        ("maybe", True, True),
        ("maybe", False, False),
        (None, True, True),
        (123, False, False),
    ],
)
def test_coerce_bool(value, default, expected):
    """_coerce_bool normalizes booleans, known strings, and falls back to the default."""
    assert _coerce_bool(value, default) is expected


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        (30, 10, 30),
        ("45", 10, 45),
        ("not-a-number", 10, 10),
        (True, 10, 10),
        (False, 10, 10),
        (None, 10, 10),
        (1.5, 10, 10),
    ],
)
def test_coerce_timeout(value, default, expected):
    """_coerce_timeout accepts ints and numeric strings, rejecting bools and junk."""
    assert _coerce_timeout(value, default) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("  http://proxy:8080  ", "http://proxy:8080"),
        ("", None),
        ("   ", None),
        (None, None),
        (123, None),
    ],
)
def test_coerce_proxy(value, expected):
    """_coerce_proxy trims strings and treats empty/non-string values as None."""
    assert _coerce_proxy(value) == expected


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "https://internal.local/path", "file:///etc/passwd", "https://example.com/?api_key=secret"])
async def test_web_fetch_rejects_non_public_or_sensitive_urls_before_crawl(monkeypatch, url):
    async def unexpected_crawl(*args, **kwargs):
        pytest.fail("rejected URLs must never be sent to the reader")

    monkeypatch.setattr(JinaClient, "crawl", unexpected_crawl)
    assert (await web_fetch_tool.ainvoke({"url": url})).startswith("Error:")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("config", "arguments", "expected_size"),
    [({}, {}, 12000), ({}, {"max_chars": 8000}, 8000), ({}, {"max_chars": 100000}, 60000),
     ({"max_chars": 15000}, {}, 15000), ({"max_chars": 15000}, {"max_chars": 20000}, 15000),
     ({"default_max_chars": 12000, "max_chars": 60000}, {}, 12000),
     ({"default_max_chars": 12000, "max_chars": 60000}, {"max_chars": 49000}, 49000),
     ({"default_max_chars": 12000, "max_chars": 60000}, {"max_chars": 90000}, 60000)],
)
async def test_web_fetch_character_limits_preserve_longer_body(monkeypatch, config, arguments, expected_size):
    async def mock_crawl(*args, **kwargs):
        return "<p>body</p>"

    def mock_extract(html, *, url):
        assert url == "https://example.com/article"
        return Article("Title", "x" * 70000, url=url)

    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra=config)))
    monkeypatch.setattr("deerflow.community.jina_ai.tools.readability_extractor.extract_article", mock_extract)
    result = await web_fetch_tool.ainvoke({"url": "https://example.com/article", **arguments})
    content, notice = result.split("\n\n[Reader notice:", 1)
    assert len(content) == expected_size
    assert notice.startswith(f" content truncated to {expected_size} characters.]")
    assert "source=jina_ai_recovery" in notice
    assert ("If required evidence is missing" in notice) is (expected_size < config.get("max_chars", 60000))
    assert result.startswith("# Title\n\n")


@pytest.mark.asyncio
async def test_long_public_capture_can_be_reviewed_in_pages_without_fetching_again(monkeypatch):
    from app.ndt.research import ResearchRun
    from app.ndt.web_access import LeadWebAccess
    from deerflow.config.subagents_config import ResearchBudgetConfig

    url = "https://example.com/public-document"
    tail = "The last section identifies the inspection interval."
    calls = []

    async def mock_crawl(self, target, **kwargs):
        calls.append(target)
        return "<p>Public document</p>"

    def mock_extract(html, *, url):
        return Article("Public document", "Published text. " * 1000 + tail + " More text." * 1700, url=url)

    settings = {"default_max_chars": 12000, "max_chars": 20000}
    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra=settings)))
    monkeypatch.setattr("deerflow.community.jina_ai.tools.readability_extractor.extract_article", mock_extract)
    run = ResearchRun(ResearchBudgetConfig())
    access = LeadWebAccess([web_fetch_tool], run, owner="owner", thread_id="thread", project_id="", assignment=url)
    result = json.loads(await access.call("web_fetch", {"url": url, "max_chars": 30000}))
    assert result["truncated"] and len(result["content"]) == 20000
    assert result["content"].index(tail) > 12000
    await access.progress(outcome="blocked", summary="Read the public document.", gaps=["The source needs review."])
    reference = access.batch.result("")
    run.goal_review_handoff(reference, "turn", {"g1": "What is the inspection interval?"}, ["g1"])
    page = await run.review_tool().ainvoke({"read_source": {"research_id": reference["research_id"], "batch": reference["batch"],
        "evidence_id": result["evidence_id"], "offset": 12000}})
    assert tail in page["body"] and page["source_truncated"] and page["next_offset"] is None
    assert calls == [url] and run.used["web_fetch"] == 1


@pytest.mark.anyio
@pytest.mark.parametrize("body", ["", "   ", "<div></div>"])
async def test_web_fetch_returns_error_when_extraction_has_no_body(monkeypatch, body):
    async def mock_crawl(*args, **kwargs):
        return "<html><head><title>Title only</title></head><body></body></html>"

    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr("deerflow.community.jina_ai.tools.readability_extractor.extract_article", lambda html, **kwargs: Article("Title", body))
    result = await web_fetch_tool.ainvoke({"url": "https://example.com/"})
    assert result.startswith("Error:")
    assert "No readable content" in result


@pytest.mark.anyio
@pytest.mark.parametrize("media_type", ["text/html", "text/plain"])
async def test_web_fetch_reads_origin_before_provider(monkeypatch, media_type):
    calls = []

    async def mock_crawl(*args, **kwargs):
        calls.append("jina")
        pytest.fail("Readable origin must not start a provider request")

    def mock_direct(url, *, tool_name, allowed_domains, public):
        calls.append("direct")
        assert url == "https://std.samr.gov.cn/gb/search/gbDetailed?id=known-standard"
        assert tool_name == "web_fetch"
        assert allowed_domains == ["std.samr.gov.cn"] and public
        return "标准号 GB/T 11345-2023\n" + "目录正文" * 500, url, media_type

    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr("deerflow.community.jina_ai.tools._fetch_direct_page", mock_direct)
    result = await web_fetch_tool.ainvoke({"url": "https://std.samr.gov.cn/gb/search/gbDetailed?id=known-standard", "max_chars": 1200})
    assert calls == ["direct"]
    assert "GB/T 11345-2023" in result
    assert "content truncated to 1200 characters" in result
    assert "source=public_origin" in result
    assert not result.startswith("Error:")


@pytest.mark.anyio
async def test_web_fetch_preserves_failure_if_official_catalog_direct_fails(monkeypatch):
    async def mock_crawl(*args, **kwargs):
        return "Error: Jina API returned status 422"

    def failed_direct(*args, **kwargs):
        raise RuntimeError("secret-network-information")

    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr("deerflow.community.jina_ai.tools._fetch_direct_page", failed_direct)
    result = await web_fetch_tool.ainvoke({"url": "https://openstd.samr.gov.cn/bzgk/gb/newGbInfo?id=known-standard"})
    assert result.startswith("Error:")
    assert "422" in result
    assert "Public origin reading and the reader recovery" in result
    assert "secret-network-information" not in result


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["https://example.com/gb/search/gbDetailed", "https://std.samr.gov.cn/other", "https://sub.std.samr.gov.cn/gb/search/gbDetailed"])
async def test_web_fetch_uses_public_origin_outside_catalog_routes(monkeypatch, url):
    async def mock_crawl(*args, **kwargs):
        return "Error: Jina API returned status 422"

    def direct(*args, **kwargs):
        assert kwargs["public"] is True
        return "Public page body", args[0], "text/plain"

    monkeypatch.setattr(JinaClient, "crawl", mock_crawl)
    monkeypatch.setattr("deerflow.community.jina_ai.tools.get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr("deerflow.community.jina_ai.tools._fetch_direct_page", direct)
    result = await web_fetch_tool.ainvoke({"url": url})
    assert "Public page body" in result and "source=public_origin" in result
