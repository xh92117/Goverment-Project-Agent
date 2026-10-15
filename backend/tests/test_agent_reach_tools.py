"""Agent-Reach regression checks: normalized evidence, failures, scopes, migration."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from langchain_core.tools import StructuredTool

from app.ndt.integrations import search_scoped_web_tools, web_tools
from app.ndt.roles import bound_expert_names, migrate_search_skills
from deerflow.community.agent_reach import tools
from deerflow.config.app_config import AppConfig


@pytest.fixture(autouse=True)
def no_live_config(monkeypatch):
    monkeypatch.setattr(tools.simple_web.socket, "getaddrinfo", lambda *a, **k: [(None, None, None, None, ("93.184.216.34", 443))])
    monkeypatch.setattr(tools.simple_web, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda name: None))


def response(text="", *, structured=None, error=False):
    return SimpleNamespace(isError=error, structuredContent=structured, content=[SimpleNamespace(type="text", text=text)])


def reader_client():
    client = AsyncMock()
    client.__aenter__.return_value = client

    @asynccontextmanager
    async def stream(method, url, **kwargs):
        buffered = await client.get(url, **kwargs)
        streamed = httpx.Response(buffered.status_code, headers=buffered.headers, stream=httpx.ByteStream(buffered.content), request=buffered.request)
        try:
            yield streamed
        finally:
            await streamed.aclose()

    client.stream = stream
    return client


def test_exa_text_response_preserves_exact_urls_and_filters_private_targets():
    result = tools._search_results(response(
        "Title: 标准目录\nURL: https://std.samr.gov.cn/detail?id=abc\nHighlights:\nDL/T 741-2019\n\n---\n\n"
        "Title: Private\nURL: http://127.0.0.1/secret\nText: hidden\n\n"
        "Title: Duplicate\nURL: https://std.samr.gov.cn/detail?id=abc\nText: same"
    ), 5)
    assert len(result) == 1
    assert result[0]["url"] == "https://std.samr.gov.cn/detail?id=abc"
    assert "DL/T 741-2019" in result[0]["content"]


@pytest.mark.parametrize("payload", [response("upstream format changed"), response("error", error=True)])
def test_unknown_or_failed_response_is_not_no_results(payload):
    with pytest.raises(ValueError):
        tools._search_results(payload, 5)


def test_search_statuses_and_structured_results(monkeypatch):
    monkeypatch.setattr(tools, "_exa_search", AsyncMock(return_value=response(structured={"results": [
        {"url": "https://www.gov.cn/policy", "title": "发布公告", "text": "标准发布"},
    ]})))
    result = json.loads(asyncio.run(tools.web_search_tool.ainvoke({"query": "标准发布"})))
    assert result["status"] == "ok"
    assert result["results"][0]["content"] == "标准发布"
    monkeypatch.setattr(tools, "_exa_search", AsyncMock(side_effect=TimeoutError))
    result = json.loads(asyncio.run(tools.web_search_tool.ainvoke({"query": "标准发布"})))
    assert result["status"] == "failed" and result["error"] == "TimeoutError"
    monkeypatch.setattr(tools, "_exa_search", AsyncMock(return_value=response("No results found")))
    result = json.loads(asyncio.run(tools.web_search_tool.ainvoke({"query": "标准发布"})))
    assert result["status"] == "no_results"


def test_baidu_is_preferred_only_with_key_and_filters_unsafe_results(monkeypatch):
    monkeypatch.setenv("BAIDU_SEARCH_API_KEY", "test-key")
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"references": [
            {"type": "web", "url": "https://std.samr.gov.cn/gb/search", "title": "官方目录", "content": "标准状态"},
            {"type": "image", "url": "https://image.example/pic", "title": "图片"},
            {"type": "web", "url": "http://127.0.0.1/private", "title": "内网"},
        ]})

    client = httpx.AsyncClient
    monkeypatch.setattr(tools.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond)))
    result = json.loads(asyncio.run(tools.web_search_tool.ainvoke({"query": "GB/T 11345-2023 官方", "engine": "auto"})))
    assert result["provider"] == "baidu" and result["status"] == "ok"
    assert [item["url"] for item in result["results"]] == ["https://std.samr.gov.cn/gb/search"]
    assert calls[0].method == "POST" and str(calls[0].url) == tools.BAIDU_ENDPOINT
    assert calls[0].headers["Authorization"] == "Bearer test-key"
    assert b'"search_source":"baidu_search_v2"' in calls[0].content


def test_missing_baidu_key_falls_back_without_contacting_baidu(monkeypatch):
    monkeypatch.delenv("BAIDU_SEARCH_API_KEY", raising=False)
    monkeypatch.setattr(tools, "_exa_search", AsyncMock(return_value=response("No results found")))
    explicit = json.loads(asyncio.run(tools.web_search_tool.ainvoke({"query": "标准", "engine": "baidu"})))
    assert explicit["status"] == "rejected" and explicit["error"] == "baidu_search_api_key_missing"
    automatic = json.loads(asyncio.run(tools.web_search_tool.ainvoke({"query": "标准"})))
    assert automatic["provider"] == "exa" and automatic["available_providers"] == ["exa", "bing_cn"]


def test_baidu_only_without_key_reports_configuration_gap(monkeypatch):
    monkeypatch.delenv("BAIDU_SEARCH_API_KEY", raising=False)
    monkeypatch.setattr(tools.simple_web, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra={"providers": ["baidu"]})))
    result = json.loads(asyncio.run(tools.web_search_tool.ainvoke({"query": "标准"})))
    assert result["status"] == "rejected" and result["error"] == "baidu_search_api_key_missing"
    assert result["available_providers"] == []


def test_baidu_malformed_response_is_failure_not_no_results(monkeypatch):
    monkeypatch.setenv("BAIDU_SEARCH_API_KEY", "test-key")
    client = httpx.AsyncClient
    monkeypatch.setattr(tools.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"message": "unexpected"}))))
    result = json.loads(asyncio.run(tools.web_search_tool.ainvoke({"query": "标准"})))
    assert result["status"] == "failed" and result["error"] == "baidu_search_unrecognized_response"


def test_cancellation_propagates(monkeypatch):
    monkeypatch.setattr(tools, "_exa_search", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(tools.web_search_tool.ainvoke({"query": "标准"}))


def test_reader_rejects_challenge_and_empty_markdown():
    assert not tools._readable_body("Title: shell\nURL Source: " + "x" * 200 + "\nMarkdown Content:\n")
    assert not tools._readable_body("Verify you are human " + "challenge " * 100)
    assert tools._readable_body("标准编号 DL/T 741-2019。发布实施日期及适用范围。" * 10)
    assert tools.simple_web._clean_text("<script>secret()</script><style>noise</style><nav>菜单</nav><main>标准信息</main>") == "标准信息"


def test_scoped_search_authorizes_only_returned_urls_and_preserves_failure_audit():
    async def search(query: str):
        return json.dumps({"status": "ok", "results": [{"url": "https://www.gov.cn/policy"}]})

    calls = []

    async def fetch(url: str):
        calls.append(url)
        return json.dumps({"status": "failed", "error": "page_unreadable"})

    audit = {"searches": [], "fetches": []}
    selected = search_scoped_web_tools([
        StructuredTool.from_function(coroutine=search, name="web_search", description="search"),
        StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="fetch"),
    ], task="用户链接 https://std.samr.gov.cn/", audit=audit)

    async def run():
        assert "blocked" in await selected[1].ainvoke({"url": "https://www.gov.cn/policy"})
        await selected[0].ainvoke({"query": "标准"})
        await selected[1].ainvoke({"url": "https://www.gov.cn/policy"})
        await selected[1].ainvoke({"url": "https://std.samr.gov.cn/"})
        assert "blocked" in await selected[1].ainvoke({"url": "https://other.example/"})

    asyncio.run(run())
    assert calls == ["https://www.gov.cn/policy", "https://std.samr.gov.cn/"]
    assert audit["fetches"][1]["status"] == "failed"


@pytest.mark.parametrize("provider", ["simple_web", "agent_reach", "hybrid_search"])
def test_old_tool_configuration_and_skill_bindings_migrate_without_mutation(provider):
    config = AppConfig.model_validate({"models": [], "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "tools": [
        {"name": "web_search", "group": "web", "use": f"deerflow.community.{provider}.tools:web_search_tool"},
        {"name": "web_fetch", "group": "web", "use": f"deerflow.community.{provider}.tools:web_fetch_tool"},
    ]})
    selected = web_tools(config)
    from deerflow.community.ddg_search.tools import web_search_tool
    from deerflow.community.jina_ai.tools import web_fetch_tool
    assert selected == [web_search_tool, web_fetch_tool]
    assert all(f".{provider}." in tool.use for tool in config.tools)
    historical_skills = ["ndt-multi-search", "agent-reach", "deerflow-web", "ndt-standards-review", "web-research"]
    original_skills = historical_skills.copy()
    assert migrate_search_skills(historical_skills) == ["ndt-standards-review", "web-research"]
    assert historical_skills == original_skills
    assert all(bound_expert_names(config, name) == [] for name in ("agent-reach", "ndt-multi-search", "deerflow-web"))
    assert len(bound_expert_names(config, "web-research")) == 6


def test_invalid_fetch_never_contacts_provider(monkeypatch):
    client = AsyncMock()
    monkeypatch.setattr(tools.httpx, "AsyncClient", client)
    result = json.loads(asyncio.run(tools.web_fetch_tool.ainvoke({"url": "http://127.0.0.1/"})))
    assert result["status"] == "rejected"
    client.assert_not_called()


def test_structured_empty_and_malformed_results():
    assert tools._search_results(response("Search complete", structured={"results": []}), 5) == []
    with pytest.raises(ValueError, match="exa_unrecognized_response"):
        tools._search_results(response(structured={"results": {"unexpected": "shape"}}), 5)


def test_reader_error_header_cannot_be_hidden_by_markdown_body():
    assert not tools._readable_body("Warning: Target URL returned error 403\nMarkdown Content:\n" + "blocked " * 100)


def test_search_skill_does_not_remove_other_authorized_temporary_tools():
    from pathlib import Path

    from deerflow.skills.parser import parse_skill_file
    from deerflow.skills.tool_policy import filter_tools_by_skill_allowed_tools
    from deerflow.skills.types import SkillCategory
    skill = parse_skill_file(Path(__file__).resolve().parents[2] / "skills/public/web-research/SKILL.md", SkillCategory.PUBLIC)
    assert skill.name == "web-research"
    selected = [SimpleNamespace(name=name) for name in ("web_search", "web_fetch", "ndt_action")]
    assert filter_tools_by_skill_allowed_tools(selected, [skill]) == selected


@pytest.mark.parametrize("direct_ok", [True, False])
def test_failed_reader_uses_direct_fallback_or_reports_failure(monkeypatch, direct_ok):
    client = reader_client()
    client.get.side_effect = httpx.ReadTimeout("reader unavailable")
    monkeypatch.setattr(tools.httpx, "AsyncClient", lambda **kwargs: client)

    def direct(*args, **kwargs):
        if not direct_ok:
            raise PermissionError("not official")
        return "Standard metadata and publication dates. " * 10

    monkeypatch.setattr(tools.simple_web, "_fetch_direct_text", direct)
    result = json.loads(asyncio.run(tools.web_fetch_tool.ainvoke({"url": "https://www.gov.cn/standard"})))
    assert result["status"] == ("ok" if direct_ok else "failed")
    assert result["diagnostics"][0] == {"provider": "jina", "error": "ReadTimeout"}


@pytest.mark.parametrize("url", [
    "https://openstd.samr.gov.cn/bzgk/std/newGbInfo?hcno=public",
    "https://openstd.samr.gov.cn/bzgk/gb/newGbInfo?hcno=public",
    "https://std.samr.gov.cn/gb/search/gbDetailed?id=public",
])
def test_official_catalog_skips_reader_when_direct_content_is_readable(monkeypatch, url):
    client = AsyncMock()
    monkeypatch.setattr(tools.httpx, "AsyncClient", client)
    monkeypatch.setattr(tools.simple_web, "_fetch_direct_text", lambda *a, **k: "官方目录 标准名称 实施日期和状态 " * 10)
    result = json.loads(asyncio.run(tools.web_fetch_tool.ainvoke({"url": url})))
    assert result["status"] == "ok" and result["provider"] == "direct"
    assert result["diagnostics"] == []
    client.assert_not_called()


@pytest.mark.parametrize("direct_body", ["captcha " * 100, None])
def test_unreadable_official_catalog_falls_back_to_reader(monkeypatch, direct_body):
    def direct(*args, **kwargs):
        if direct_body is None:
            raise httpx.ReadTimeout("unavailable")
        return direct_body

    client = reader_client()
    client.get.return_value = httpx.Response(200, text="Standard metadata and publication dates. " * 10, request=httpx.Request("GET", "https://r.jina.ai/"))
    monkeypatch.setattr(tools.httpx, "AsyncClient", lambda **kwargs: client)
    monkeypatch.setattr(tools.simple_web, "_fetch_direct_text", direct)
    result = json.loads(asyncio.run(tools.web_fetch_tool.ainvoke({"url": "https://std.samr.gov.cn/gb/search/gbDetailed?id=public"})))
    assert result["provider"] == "jina" and result["status"] == "ok"
    assert result["diagnostics"][0]["provider"] == "direct"


@pytest.mark.parametrize("url", [
    "https://std.samr.gov.cn/other-page",
    "https://std.samr.gov.cn.evil.example/gb/search/gbDetailed",
])
def test_direct_priority_does_not_expand_to_other_urls(monkeypatch, url):
    client = reader_client()
    client.get.return_value = httpx.Response(200, text="Readable public source text. " * 10, request=httpx.Request("GET", "https://r.jina.ai/"))
    monkeypatch.setattr(tools.httpx, "AsyncClient", lambda **kwargs: client)
    direct = AsyncMock()
    monkeypatch.setattr(tools.simple_web, "_fetch_direct_text", direct)
    result = json.loads(asyncio.run(tools.web_fetch_tool.ainvoke({"url": url})))
    assert result["provider"] == "jina"
    direct.assert_not_called()
