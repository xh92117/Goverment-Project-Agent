"""Offline regressions for general reader failures, public fallback and evidence."""
import asyncio
import json
import threading
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.tools import StructuredTool
from test_ndt_adaptive_research import batch

from app.ndt.integrations import search_scoped_web_tools
from app.ndt.research import ResearchRun
from deerflow.community.jina_ai import jina_client
from deerflow.community.jina_ai import tools as jina
from deerflow.community.simple_web import tools as simple
from deerflow.config.subagents_config import ResearchBudgetConfig

URL = "https://news.example.com/current"


def test_cancellation_waits_for_direct_worker_cleanup(monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def direct(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return "body"
    monkeypatch.setattr(jina, "_fetch_direct_text", direct)
    async def check():
        pending = asyncio.create_task(jina._direct_fallback(URL, 12000, "Error: ConnectTimeout"))
        async with asyncio.timeout(5):
            while not entered.is_set():
                await asyncio.sleep(0.01)
        pending.cancel()
        await asyncio.sleep(0.01)
        assert not pending.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await pending
    asyncio.run(check())


@pytest.fixture(autouse=True)
def config(monkeypatch):
    monkeypatch.setattr(simple.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))])
    monkeypatch.setattr(jina_client, "_connection_failures", {})
    monkeypatch.setattr(jina, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    monkeypatch.setattr(simple, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))


def test_connection_cooldown_recovers_and_preserves_other_routes(monkeypatch):
    calls = []
    clock = [100.0]
    monkeypatch.setattr(jina_client.time, "monotonic", lambda: clock[0])
    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise httpx.ConnectTimeout("offline")
        response = httpx.Response(200, stream=httpx.ByteStream(b"ok"))
        try:
            yield response
        finally:
            await response.aclose()
    monkeypatch.setattr(httpx.AsyncClient, "stream", stream)
    async def check():
        client = jina_client.JinaClient()
        assert "ConnectTimeout" in await client.crawl(URL, timeout=30)
        assert "provider_cooldown" in await client.crawl("https://another.example/page")
        assert await client.crawl(URL, trust_env=True) == "ok"
        assert len(calls) == 2 and calls[0]["timeout"].connect == 5
        assert calls[0]["timeout"].read == 30
        clock[0] += 61
        assert await client.crawl(URL) == "ok"
        assert len(calls) == 3
    asyncio.run(check())


def test_non_weather_fallback_becomes_research_evidence(monkeypatch):
    async def crawl(*args, **kwargs):
        return "Error: Request to Jina API failed: ConnectTimeout:"
    monkeypatch.setattr(jina_client.JinaClient, "crawl", crawl)
    def direct(url, **kwargs):
        assert kwargs["allowed_domains"] == ["news.example.com"] and kwargs["public"]
        return "The current service status is available, updated today."
    monkeypatch.setattr(jina, "_fetch_direct_text", direct)
    current = batch(ResearchRun(ResearchBudgetConfig()))
    async def check():
        tool = search_scoped_web_tools([jina.web_fetch_tool], task=URL, research=current)[0]
        result = json.loads(await tool.ainvoke({"url": URL}))
        assert result["evidence_id"] in current.task.evidence
        assert "source=public_direct" in result["content"]
        assert current.run.used["web_fetch"] == 1
    asyncio.run(check())
    current.close()


def test_failed_url_is_not_refetched_without_refresh_and_survives_restore():
    calls = []
    async def fetch(url: str):
        calls.append(url)
        return "Error: Request to Jina API failed: ConnectTimeout:\nPublic direct fallback failed."
    current = batch(ResearchRun(ResearchBudgetConfig()))
    tool = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read")
    async def check():
        wrapped = search_scoped_web_tools([tool], task=URL, research=current)[0]
        first = json.loads(await wrapped.ainvoke({"url": URL}))
        second = json.loads(await wrapped.ainvoke({"url": URL}))
        assert first["code"] == "reader_connection_failed"
        assert second["cached_failure"] and len(calls) == 1
        assert not current.task.evidence and current.run.used["web_fetch"] == 1
        restored = ResearchRun.restore(current.run.config, current.run.export_state())
        saved = restored.tasks[current.task.research_id].fetches[-1]
        assert saved["code"] == first["code"] and saved["reported_error"] == first["error"]
        assert "attempted_fetches" in current.prompt()
        await wrapped.ainvoke({"url": URL, "refresh": True})
        assert len(calls) == 2 and current.run.used["web_fetch"] == 2
    asyncio.run(check())
    current.close()


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "::ffff:127.0.0.1"])
def test_direct_transport_rejects_private_dns_answers(monkeypatch, ip):
    monkeypatch.setattr(simple.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, (ip, 443))])
    with simple._PublicDirectTransport() as transport:
        with pytest.raises(PermissionError):
            transport.handle_request(httpx.Request("GET", URL))


def test_direct_transport_pins_ip_but_preserves_host_and_tls(monkeypatch):
    monkeypatch.setattr(simple.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))])
    def send(self, request):
        assert request.url.host == "93.184.216.34"
        assert request.headers["host"] == "news.example.com"
        assert request.extensions["sni_hostname"] == "news.example.com"
        return httpx.Response(200, text="current public page")
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with simple._PublicDirectTransport() as transport:
        assert transport.handle_request(httpx.Request("GET", URL)).text == "current public page"


@pytest.mark.parametrize("location", ["http://127.0.0.1/private", "https://private.internal/", "https://different.example/page"])
def test_public_fallback_rejects_unauthorized_redirects(monkeypatch, location):
    @contextmanager
    def stream(self, method, url):
        response = httpx.Response(302, headers={"location": location}, stream=httpx.ByteStream(b""), request=httpx.Request("GET", url))
        try:
            yield response
        finally:
            response.close()
    monkeypatch.setattr(httpx.Client, "stream", stream)
    with pytest.raises(PermissionError):
        simple._fetch_direct_text(URL, max_chars=12000, tool_name="web_fetch", allowed_domains=["news.example.com"], public=True)
