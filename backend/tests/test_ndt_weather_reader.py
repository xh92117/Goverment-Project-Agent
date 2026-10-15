import asyncio
from types import SimpleNamespace

import httpx
import pytest

from deerflow.community.jina_ai import tools as reader
from deerflow.community.simple_web import tools as direct

URL = "https://www.weather.com.cn/weather/101270101.shtml"


@pytest.mark.parametrize("path", ["weather", "weather1d"])
def test_city_weather_direct_read_does_not_wait_for_jina(monkeypatch, path):
    monkeypatch.setattr(reader, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    async def unavailable(*args, **kwargs):
        pytest.fail("readable city forecasts should not call unreachable Jina")
    def read(url, *, max_chars, tool_name, allowed_domains):
        assert url == URL.replace("/weather/", f"/{path}/")
        assert max_chars == 800 and tool_name == "web_fetch"
        assert allowed_domains == ["weather.com.cn"]
        return "成都 2026年10月9日（今天） 多云 20℃" + "\n[truncated]"
    monkeypatch.setattr(reader.JinaClient, "crawl", unavailable)
    monkeypatch.setattr(reader, "_fetch_direct_text", read)
    value = asyncio.run(reader.web_fetch_tool.ainvoke({"url": URL.replace("/weather/", f"/{path}/"), "max_chars": 800}))
    assert "2026年10月9日" in value and "source=official_weather_direct" in value
    assert "[truncated]" in value


@pytest.mark.parametrize("url", ["https://example.com/weather/101270101.shtml", "https://www.weather.com.cn/other/101270101.shtml", "https://sub.weather.com.cn/weather/101270101.shtml"])
def test_weather_direct_route_does_not_expand_other_sources(monkeypatch, url):
    monkeypatch.setattr(reader, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    async def unavailable(*args, **kwargs):
        return "Error: Request to Jina API failed: ConnectTimeout:"
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected direct fetch outside weather city routes")
    monkeypatch.setattr(reader.JinaClient, "crawl", unavailable)
    monkeypatch.setattr(reader, "_fetch_direct_text", forbidden)
    assert "ConnectTimeout" in asyncio.run(reader.web_fetch_tool.ainvoke({"url": url}))


def test_failed_direct_weather_read_still_uses_original_reader(monkeypatch):
    monkeypatch.setattr(reader, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    calls = []
    def failed(*args, **kwargs):
        calls.append("direct")
        raise httpx.ConnectError("unavailable")
    async def unavailable(*args, **kwargs):
        calls.append("jina")
        return "Error: Request to Jina API failed: ConnectTimeout:"
    monkeypatch.setattr(reader, "_fetch_direct_text", failed)
    monkeypatch.setattr(reader.JinaClient, "crawl", unavailable)
    assert "ConnectTimeout" in asyncio.run(reader.web_fetch_tool.ainvoke({"url": URL}))
    assert calls == ["direct", "jina"]


@pytest.mark.parametrize("destination", ["https://example.com/private", "http://127.0.0.1/", "http://metadata.internal/"])
def test_direct_weather_rejects_redirects_outside_approved_domains(monkeypatch, destination):
    calls = []
    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": destination})
    factory = httpx.Client
    monkeypatch.setattr(direct.httpx, "Client", lambda **kwargs: factory(**kwargs, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(direct, "_timeout", lambda _: 1)
    monkeypatch.setattr(direct, "_trust_env", lambda _: False)
    with pytest.raises(PermissionError):
        direct._fetch_direct_text(URL, max_chars=800, tool_name="web_fetch", allowed_domains=["weather.com.cn"])
    assert calls == [URL]


def test_default_direct_allowlist_still_rejects_weather(monkeypatch):
    with pytest.raises(PermissionError):
        direct._fetch_direct_text(URL, max_chars=800, tool_name="web_fetch")
