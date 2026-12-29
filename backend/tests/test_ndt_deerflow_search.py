"""Provider-neutral DeerFlow results must remain usable scoped evidence."""

import asyncio
import json

import pytest
from langchain_core.tools import StructuredTool

from app.ndt.integrations import search_scoped_web_tools, web_tools
from app.ndt.research import ResearchRun
from deerflow.config.app_config import AppConfig
from deerflow.config.subagents_config import ResearchBudgetConfig


URL = "https://example.com/standard"


@pytest.mark.parametrize("provider", ["simple_web", "agent_reach", "hybrid_search"])
def test_legacy_defaults_resolve_to_deerflow_without_mutating_config(provider):
    from deerflow.community.ddg_search.tools import web_search_tool
    from deerflow.community.jina_ai.tools import web_fetch_tool

    config = AppConfig.model_validate({"models": [], "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"}, "tools": [
        {"name": name, "group": "web", "use": f"deerflow.community.{provider}.tools:{name}_tool"}
        for name in ("web_search", "web_fetch")
    ]})
    before = config.model_dump()
    assert web_tools(config) == [web_search_tool, web_fetch_tool]
    assert config.model_dump() == before


def test_explicit_custom_provider_is_not_replaced(monkeypatch):
    from app.ndt import integrations

    selected = StructuredTool.from_function(lambda query: query, name="web_search", description="Custom provider")
    uses = []
    monkeypatch.setattr(integrations, "resolve_variable", lambda use, base: uses.append(use) or selected)
    use = "custom_search.tools:web_search_tool"
    config = AppConfig.model_validate({"models": [], "sandbox": {"use": "deerflow.sandbox.local:LocalSandboxProvider"},
                                      "tools": [{"name": "web_search", "group": "web", "use": use}]})
    assert web_tools(config) == [selected]
    assert uses == [use]


@pytest.mark.parametrize("envelope", [False, True])
def test_native_search_shapes_authorize_fetch_and_short_records(envelope):
    rows = [{"url": URL, "title": "Standard", "snippet": "Candidate"}, {"url": "http://localhost/private"}]
    response = {"results": rows} if envelope else rows
    search = StructuredTool.from_function(lambda query: json.dumps(response), name="web_search", description="Search")
    fetch = StructuredTool.from_function(lambda url: "# 标准目录\n\n标准号：GB/T 1234，状态：现行。", name="web_fetch", description="Fetch")
    run = ResearchRun(ResearchBudgetConfig())
    batch = run.begin(research_id=None, binding=("owner", "task"), goals=["状态"], assignment="核验", limits={"web_search": 2, "web_fetch": 2})
    tools = {t.name: t for t in search_scoped_web_tools([search, fetch], research=batch)}

    async def check():
        results = json.loads(await tools["web_search"].ainvoke({"query": "standard"}))
        assert [r["url"] for r in results["results"]] == [URL]
        assert results["results"][0]["snippet"] == "Candidate"
        evidence = json.loads(await tools["web_fetch"].ainvoke({"url": URL}))
        assert evidence["evidence_id"] in batch.task.evidence
        assert len(evidence["content"]) < 80
        assert batch.audit["searches"][0]["result_count"] == 1

    try:
        asyncio.run(check())
    finally:
        batch.close()


@pytest.mark.parametrize("response", ["Error: unavailable", "garbage", "{}", '{"results": {}}', '{"status":"failed","results":[{"url":"https://example.com/standard"}]}'])
def test_failed_responses_do_not_authorize_urls(response):
    search = StructuredTool.from_function(lambda query: response, name="web_search", description="Search")
    fetch = StructuredTool.from_function(lambda url: pytest.fail("Failed search must not authorize fetch"), name="web_fetch", description="Fetch")
    audit = {"searches": [], "fetches": []}
    tools = {t.name: t for t in search_scoped_web_tools([search, fetch], audit=audit)}

    async def check():
        result = json.loads(await tools["web_search"].ainvoke({"query": "standard"}))
        assert result["status"] == "failed"
        assert result["results"] == []
        assert "blocked" in await tools["web_fetch"].ainvoke({"url": URL})

    asyncio.run(check())
    assert audit["searches"][0]["status"] == "failed"


@pytest.mark.parametrize("urls", [["/opaque/redirect"], ["/opaque/redirect", URL]])
def test_guard_reports_filtered_results_without_false_empty_cache(urls):
    response = {"status": "completed", "total_results": len(urls), "results": [{"url": url} for url in urls]}
    search = StructuredTool.from_function(lambda query: json.dumps(response), name="web_search", description="Search")
    audit = {"searches": [], "fetches": []}
    wrapped, = search_scoped_web_tools([search], audit=audit)
    result = json.loads(asyncio.run(wrapped.ainvoke({"query": "public article"})))
    if URL in urls:
        assert result["status"] == "completed" and result["total_results"] == 1
    else:
        assert result["status"] == "failed" and result["total_results"] == 0
        assert result["reason_code"] == "provider_unusable_results"
        assert not audit["searches"][0].get("empty_result")


@pytest.mark.parametrize("url", ["http://127.0.0.1/", "http://localhost/", "https://user:pass@example.com/", "https://example.com/?token=secret", "https://[broken/"])
def test_task_urls_still_pass_public_url_guard(url):
    fetch = StructuredTool.from_function(lambda url: pytest.fail("Unsafe URL reached provider"), name="web_fetch", description="Fetch")
    tool = search_scoped_web_tools([fetch], task=f"Read {url}")[0]
    assert asyncio.run(tool.ainvoke({"url": url})).startswith("Invalid URL:")


def test_reader_error_header_and_placeholder_are_not_evidence():
    from app.ndt.integrations import _readable_web_content

    assert not _readable_web_content("Warning: Target URL returned error 403\nMarkdown Content:\n" + "blocked " * 100)
    assert not _readable_web_content("# Untitled\n\n*No content available*")


def test_provider_title_without_body_cannot_be_registered_as_evidence():
    fetch = StructuredTool.from_function(lambda url: "# Standard catalog\n\n", name="web_fetch", description="Fetch")
    run = ResearchRun(ResearchBudgetConfig())
    batch = run.begin(research_id=None, binding=("owner", "task"), goals=["状态"], assignment="核验", limits={"web_fetch": 1})
    tool = search_scoped_web_tools([fetch], task=f"Read {URL}", research=batch)[0]
    try:
        result = json.loads(asyncio.run(tool.ainvoke({"url": URL})))
        assert result["status"] == "unreadable"
        assert result["evidence_id"] is None
        assert not batch.task.evidence
    finally:
        batch.close()


@pytest.mark.parametrize("with_research", [False, True])
def test_fetched_body_links_can_be_followed_without_search(with_research):
    detail = "https://example.com/details(v2)"
    unsafe = "https://example.com/private?token=secret"
    calls = []

    def fetch(url):
        calls.append(url)
        return f"# Catalog\n\n[Details]({detail})\n[Private]({unsafe})" if url == URL else "# Details\n\nPublic standard details."

    original = StructuredTool.from_function(fetch, name="web_fetch", description="Fetch")
    run = ResearchRun(ResearchBudgetConfig())
    binding = ("owner", "task")
    batch = run.begin(research_id=None, binding=binding, goals=["Details"], assignment="Read catalog", limits={"web_fetch": 3}) if with_research else None
    tool = search_scoped_web_tools([original], task=f"Read {URL}", research=batch)[0]

    async def check():
        nonlocal batch
        await tool.ainvoke({"url": URL})
        if batch:
            batch.close()
            batch = run.begin(research_id=batch.task.research_id, binding=binding, goals=[], assignment="Read details", limits={"web_fetch": 2})
            following_tool = search_scoped_web_tools([original], research=batch)[0]
        else:
            following_tool = tool
        result = await following_tool.ainvoke({"url": detail})
        assert "Public standard details" in result
        assert (await following_tool.ainvoke({"url": unsafe})).startswith("Invalid URL:")
        assert "blocked" in await following_tool.ainvoke({"url": "https://example.com/guessed"})

    try:
        asyncio.run(check())
        assert calls == [URL, detail]
    finally:
        if batch:
            batch.close()


@pytest.mark.parametrize("content", ["Error: failed https://example.com/details", "# Access denied\n\nhttps://example.com/details"])
def test_failed_or_blocked_pages_do_not_authorize_body_links(content):
    calls = []

    def fetch(url):
        calls.append(url)
        return content

    tool = search_scoped_web_tools([StructuredTool.from_function(fetch, name="web_fetch", description="Fetch")], task=f"Read {URL}")[0]

    async def check():
        await tool.ainvoke({"url": URL})
        assert "blocked" in await tool.ainvoke({"url": "https://example.com/details"})

    asyncio.run(check())
    assert calls == [URL]


@pytest.mark.parametrize("response", [
    "# Long page\n\n" + "x" * 60000 + "\n\n[Reader notice: content truncated to 60000 characters.]",
    "# Short excerpt\n\nPublic standard details.\n\n[Reader notice: content truncated to 12000 characters.]",
    {"status": "ok", "content": "Public standard details.", "truncated": True, "provider": "custom"},
], ids=["reader_limit", "short_excerpt", "structured_response"])
def test_truncation_survives_evidence_cache_and_lead_review(response):
    calls = []

    def fetch(url):
        calls.append(url)
        return response

    run = ResearchRun(ResearchBudgetConfig())
    batch = run.begin(research_id=None, binding=("owner", "task"), goals=["Details"], assignment="Read", limits={"web_fetch": 2})
    tool = search_scoped_web_tools([StructuredTool.from_function(fetch, name="web_fetch", description="Fetch")], task=f"Read {URL}", research=batch)[0]

    async def check():
        result = json.loads(await tool.ainvoke({"url": URL}))
        assert result["truncated"] is True
        assert len(result["content"]) <= 60000
        source = batch.task.evidence[result["evidence_id"]]
        assert source["truncated"] is True
        assert (json.loads(await tool.ainvoke({"url": URL})))["truncated"] is True
        quote = source["content"][:30]
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "Quoted excerpt only.",
                                            "claims": [{"goal_id": "g1", "evidence_id": result["evidence_id"], "quote": quote}]})
        batch.close()
        assert run.pending_reviews()[0]["sources"][result["evidence_id"]]["source_truncated"] is True
        assert batch.source_handoff()["sources"][0]["truncated"] is True

    try:
        asyncio.run(check())
        assert calls == [URL]
    finally:
        batch.close()
