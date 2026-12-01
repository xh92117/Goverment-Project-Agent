"""Offline URL, proxy and redirect regressions for public page readers."""

import asyncio
import threading
from types import SimpleNamespace

import httpx
import pytest

from deerflow.community.agent_reach import tools as agent
from deerflow.community.hybrid_search import tools as hybrid
from deerflow.community.jina_ai import jina_client
from deerflow.community.jina_ai import tools as jina
from deerflow.community.simple_web import tools as simple

URL = "https://news.example.com/page"
PUBLIC_IP = "93.184.216.34"


@pytest.fixture(autouse=True)
def offline_reader(monkeypatch):
    monkeypatch.setattr(simple, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr(simple.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, (PUBLIC_IP, 443))])
    monkeypatch.setattr(jina_client, "_connection_failures", {})
    monkeypatch.setenv("JINA_API_KEY", "test-key")


def sync_mock(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler)))


def test_reader_redirect_cannot_escape_fixed_provider(monkeypatch):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(302, headers={"location": "http://127.0.0.1/private"}, request=request)
        return httpx.Response(200, stream=httpx.ByteStream(b"private response"), request=request)

    sync_mock(monkeypatch, handler)
    with pytest.raises(PermissionError):
        simple._fetch_readable_text(URL, max_chars=1000, tool_name="web_fetch")
    assert calls == ["https://r.jina.ai/" + URL]


def test_jina_default_ignores_environment_proxy(monkeypatch):
    kwargs_seen = {}
    client = httpx.AsyncClient

    def factory(**kwargs):
        kwargs_seen.update(kwargs)
        return client(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=httpx.ByteStream(b"public body"))))

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7777")
    assert asyncio.run(jina_client.JinaClient().crawl(URL)) == "public body"
    assert kwargs_seen["trust_env"] is False


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://localhost/",
        "http://metadata.internal/",
        "https://user:pass@example.com/",
        "https://@example.com/",
        "https://:@example.com/",
        "file:///etc/passwd",
        "https://example.com/?token=secret",
        "https://example.com\\@internal.local/",
        "https://example.com/\npath",
        "https://example.com:8080/",
    ],
)
def test_client_rejects_forbidden_urls_before_provider(monkeypatch, url):
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: pytest.fail("No request client for rejected target"))
    with pytest.raises(PermissionError):
        asyncio.run(jina_client.JinaClient().crawl(url))


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"])
@pytest.mark.parametrize("path", ["jina", "simple", "agent"])
def test_reader_rejects_private_dns_aliases_before_provider(monkeypatch, ip, path):
    monkeypatch.setattr(simple.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, (ip, 443))])
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: pytest.fail("No provider request for private target"))
    if path == "jina":
        with pytest.raises(PermissionError):
            asyncio.run(jina_client.JinaClient().crawl(URL))
    elif path == "agent":
        import json

        assert json.loads(asyncio.run(agent.web_fetch_tool.ainvoke({"url": URL}))) == {"status": "rejected", "error": "invalid_public_url"}
    else:
        with pytest.raises(PermissionError):
            simple._fetch_readable_text(URL, max_chars=1000, tool_name="web_fetch")


def test_all_dns_addresses_must_be_public(monkeypatch):
    monkeypatch.setattr(
        simple.socket,
        "getaddrinfo",
        lambda *a, **k: [
            (None, None, None, None, (PUBLIC_IP, 443)),
            (None, None, None, None, ("10.0.0.1", 443)),
        ],
    )
    with pytest.raises(PermissionError):
        simple._public_url_addresses(URL)


@pytest.mark.parametrize(
    "location",
    [
        "http://r.jina.ai/https://example.com/",
        "https://different.example/",
        "https://user:pass@r.jina.ai/https://example.com/",
        "https://r.jina.ai:8443/https://example.com/",
        "https://r.jina.ai/http://127.0.0.1/",
        "https://r.jina.ai/file:///etc/passwd",
        "//127.0.0.1/private",
    ],
)
def test_reader_checks_every_redirect_before_next_request(monkeypatch, location):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": location}, stream=httpx.ByteStream(b"ignored"), request=request)

    sync_mock(monkeypatch, handler)
    with pytest.raises(PermissionError):
        simple._fetch_readable_text(URL, max_chars=1000, tool_name="web_fetch")
    assert len(calls) == 1


@pytest.mark.parametrize("location", ["next", "/https://other.example/page", "https://r.jina.ai:443/https://other.example/page"])
def test_reader_preserves_public_redirects_and_closes_responses(monkeypatch, location):
    calls, responses = [], []

    def handler(request):
        calls.append(str(request.url))
        response = httpx.Response(302, headers={"location": location}, stream=httpx.ByteStream(b"ignored"), request=request) if len(calls) == 1 else httpx.Response(200, stream=httpx.ByteStream(b"public body"), request=request)
        responses.append(response)
        return response

    sync_mock(monkeypatch, handler)
    assert simple._fetch_readable_text(URL, max_chars=1000, tool_name="web_fetch") == "public body"
    assert len(calls) == 2 and all(response.is_closed for response in responses)
    assert all(httpx.URL(url).host == "r.jina.ai" for url in calls)


@pytest.mark.parametrize("path", ["official", "hybrid"])
def test_direct_readers_ignore_environment_proxy_and_pin_all_redirects(monkeypatch, path):
    requests, kwargs_seen, lookups = [], {}, []
    client = httpx.Client

    def resolve(*args, **kwargs):
        lookups.append(args[0])
        return [(None, None, None, None, (PUBLIC_IP, 443))]

    monkeypatch.setattr(simple.socket, "getaddrinfo", resolve)

    def send(self, request):
        requests.append(request)
        assert request.url.host == PUBLIC_IP
        assert request.headers["host"] == "news.example.com"
        assert request.extensions["sni_hostname"] == "news.example.com"
        if len(requests) == 1:
            return httpx.Response(302, headers={"location": "/target"}, stream=httpx.ByteStream(b"ignored"), request=request)
        return httpx.Response(200, stream=httpx.ByteStream(b"public body"), request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)

    def factory(**kwargs):
        kwargs_seen.update(kwargs)
        return client(**kwargs)

    monkeypatch.setattr(httpx, "Client", factory)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7777")
    if path == "official":
        result = simple._fetch_direct_text(URL, max_chars=1000, tool_name="web_fetch", allowed_domains=["news.example.com"])
    else:
        result = hybrid._fetch_direct(URL, 1000, {"trust_env": True})
    assert result == "public body" and kwargs_seen["trust_env"] is False
    assert lookups == ["news.example.com", "news.example.com"]


@pytest.mark.parametrize("path", ["official", "hybrid"])
def test_direct_readers_keep_destinations_whole_within_character_limit(monkeypatch, path):
    detail = "https://docs.example.org/releases/annual-notice.html"
    body = ('<p>Current notice: <a href="//docs.example.org/releases/annual-notice.html">details</a></p>'
            '<a href="file:///draft">draft</a><script><a href="/hidden">old</a></script>')
    sync_mock(monkeypatch, lambda request: httpx.Response(
        200, headers={"content-type": "text/html"}, stream=httpx.ByteStream(body.encode()), request=request))

    def read(limit):
        if path == "hybrid":
            return hybrid._fetch_direct(URL, limit, {})
        return simple._fetch_direct_text(URL, max_chars=limit, tool_name="web_fetch", allowed_domains=["news.example.com"])

    full = read(1000)
    assert "details" in full and detail in full
    assert "file://" not in full and "/hidden" not in full
    cut = read(full.index(detail) + len(detail) - 1)
    assert "https://" not in cut and cut.endswith("[truncated]")


def test_plain_text_example_does_not_publish_html_destinations(monkeypatch):
    sample = b'Example: <a href="https://docs.example.org/unpublished">click</a>'
    sync_mock(monkeypatch, lambda request: httpx.Response(
        200, headers={"content-type": "text/plain"}, stream=httpx.ByteStream(sample), request=request))
    result = simple._fetch_direct_text(URL, max_chars=1000, tool_name="web_fetch", allowed_domains=["news.example.com"])
    assert "click" in result and "https://" not in result


@pytest.mark.parametrize("path", ["official", "hybrid"])
def test_direct_rebinding_on_redirect_never_connects_private_address(monkeypatch, path):
    sent, lookups = [], []

    def resolve(*args, **kwargs):
        lookups.append(args[0])
        return [(None, None, None, None, (PUBLIC_IP if len(lookups) == 1 else "127.0.0.1", 443))]

    monkeypatch.setattr(simple.socket, "getaddrinfo", resolve)

    def send(self, request):
        sent.append(request)
        return httpx.Response(302, headers={"location": "/target"}, stream=httpx.ByteStream(b"ignored"), request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with pytest.raises(PermissionError):
        if path == "official":
            simple._fetch_direct_text(URL, max_chars=1000, tool_name="web_fetch", allowed_domains=["news.example.com"])
        else:
            hybrid._fetch_direct(URL, 1000, {})
    assert len(sent) == 1 and sent[0].url.host == PUBLIC_IP


@pytest.mark.parametrize("path", ["jina", "simple"])
def test_explicit_reader_proxy_is_preserved_without_environment_proxy(monkeypatch, path):
    kwargs_seen, headers_seen = {}, {}
    proxy = "http://operator:configured@proxy.example:8080"
    if path == "jina":
        client = httpx.AsyncClient

        def factory(**kwargs):
            kwargs_seen.update(kwargs)

            def respond(request):
                headers_seen.update(request.headers)
                return httpx.Response(200, stream=httpx.ByteStream(b"public body"), request=request)

            return client(transport=httpx.MockTransport(respond))

        monkeypatch.setattr(httpx, "AsyncClient", factory)
        assert asyncio.run(jina_client.JinaClient().crawl(URL, proxy=proxy)) == "public body"
        assert headers_seen["authorization"] == "Bearer test-key"
    else:
        monkeypatch.setattr(simple, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra={"proxy": proxy, "trust_env": "false"})))
        client = httpx.Client

        def factory(**kwargs):
            kwargs_seen.update(kwargs)
            return client(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=httpx.ByteStream(b"public body"), request=request)))

        monkeypatch.setattr(httpx, "Client", factory)
        assert simple._fetch_readable_text(URL, max_chars=1000, tool_name="web_fetch") == "public body"
    assert kwargs_seen["proxy"] == proxy and kwargs_seen["trust_env"] is False
    assert kwargs_seen["follow_redirects"] is False


def test_jina_tool_does_not_fallback_after_private_dns_rejection(monkeypatch):
    monkeypatch.setattr(jina, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr(simple.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, ("127.0.0.1", 443))])
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: pytest.fail("No provider for rejected target"))
    monkeypatch.setattr(jina, "_fetch_direct_text", lambda *a, **k: pytest.fail("No fallback for rejected target"))
    assert asyncio.run(jina.web_fetch_tool.ainvoke({"url": URL})).startswith("Error:")


@pytest.mark.parametrize("path", ["jina", "agent", "jina_direct", "agent_direct"])
@pytest.mark.parametrize("worker_fails", [False, True])
def test_cancelled_blocking_reader_keeps_request_slot_until_thread_settles(monkeypatch, path, worker_fails):
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def blocked_worker(*args, **kwargs):
        started.set()
        try:
            if not release.wait(5):
                raise RuntimeError("Test resolver was not released")
            if worker_fails:
                raise OSError("Synthetic blocking reader failure")
            if path.endswith("_direct"):
                return "Synthetic public body " * 10
            return [(None, None, None, None, (PUBLIC_IP, 443))]
        finally:
            finished.set()

    if path.endswith("_direct"):
        monkeypatch.setattr(simple, "_fetch_direct_text", blocked_worker)
        monkeypatch.setattr(jina, "_fetch_direct_text", blocked_worker)
    else:
        monkeypatch.setattr(simple.socket, "getaddrinfo", blocked_worker)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: pytest.fail("Cancelled preflight must not start HTTP"))

    async def run():
        released_slots = []

        async def request():
            try:
                if path == "jina":
                    await jina_client.JinaClient().crawl(URL)
                elif path == "jina_direct":
                    await jina._direct_fallback(URL, 1000, "Error: Synthetic reader failure")
                elif path == "agent_direct":
                    await agent.web_fetch_tool.coroutine("https://std.samr.gov.cn/gb/search/gbDetailed?id=public")
                else:
                    await agent.web_fetch_tool.coroutine(URL)
            finally:
                released_slots.append(finished.is_set())

        pending = asyncio.create_task(request())
        try:
            async with asyncio.timeout(5):
                while not started.is_set():
                    await asyncio.sleep(0)
            for _ in range(3):
                pending.cancel()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                assert not pending.done()
                assert released_slots == []
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert finished.is_set() and released_slots == [True]
        finally:
            release.set()
            try:
                await pending
            except asyncio.CancelledError:
                pass

    asyncio.run(run())
