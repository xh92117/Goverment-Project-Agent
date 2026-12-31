import asyncio
from types import SimpleNamespace
from urllib.parse import urlparse

import httpx
import pytest

from deerflow.community.jina_ai import tools as reader
from deerflow.community.simple_web import tools as direct

URL = "https://www.weather.com.cn/weather/101270101.shtml"


@pytest.mark.parametrize("url", [
    URL,
    URL.replace("/weather/", "/weather1d/"),
    "https://example.com/weather/101270101.shtml",
    "https://www.weather.com.cn/other/101270101.shtml",
    "https://sub.weather.com.cn/weather/101270101.shtml",
])
def test_readable_public_page_uses_only_requested_origin(monkeypatch, url):
    monkeypatch.setattr(reader, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    body = "成都 2026年10月9日（今天） 多云 20℃" * 40

    async def forbidden(*args, **kwargs):
        pytest.fail("readable public pages should not call Jina")

    def read(target, *, tool_name, allowed_domains, public):
        assert target == url and tool_name == "web_fetch" and public
        assert allowed_domains == [urlparse(url).hostname]
        return body, target, "text/plain"

    monkeypatch.setattr(reader.JinaClient, "crawl", forbidden)
    monkeypatch.setattr(reader, "_fetch_direct_page", read)
    value = asyncio.run(reader.web_fetch_tool.ainvoke({"url": url, "max_chars": 800}))
    assert value.split("\n\n", 1)[0] == body[:800]
    assert "source=public_origin" in value and "content truncated to 800 characters" in value


def test_failed_direct_weather_read_still_uses_original_reader(monkeypatch):
    monkeypatch.setattr(reader, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    calls = []

    def failed(url, **kwargs):
        calls.append(("direct", url))
        raise httpx.ConnectError("unavailable")

    async def recover(self, url, **kwargs):
        calls.append(("jina", url))
        return "<p>成都今日多云</p>"

    monkeypatch.setattr(reader, "_fetch_direct_page", failed)
    monkeypatch.setattr(reader.JinaClient, "crawl", recover)
    value = asyncio.run(reader.web_fetch_tool.ainvoke({"url": URL}))
    assert calls == [("direct", URL), ("jina", URL)]
    assert "成都今日多云" in value and "source=jina_ai_recovery" in value


@pytest.mark.parametrize("destination", ["https://example.com/private", "http://127.0.0.1/", "http://metadata.internal/"])
def test_direct_weather_rejects_redirects_outside_approved_domains(monkeypatch, destination):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": destination})

    factory = httpx.Client

    def client(**kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return factory(**kwargs)

    monkeypatch.setattr(direct.httpx, "Client", client)
    monkeypatch.setattr(direct, "_timeout", lambda _: 1)
    with pytest.raises(PermissionError):
        direct._fetch_direct_text(URL, max_chars=800, tool_name="web_fetch", allowed_domains=["weather.com.cn"])
    assert calls == [URL]


def test_default_direct_allowlist_still_rejects_weather(monkeypatch):
    with pytest.raises(PermissionError):
        direct._fetch_direct_text(URL, max_chars=800, tool_name="web_fetch")
