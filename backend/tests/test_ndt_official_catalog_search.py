"""The native search spends one admitted call on the exact official catalog."""

import asyncio
import json
import threading
from dataclasses import replace

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from test_ndt_auto_delegation import run

from app.ndt import standard_catalog_search
from app.ndt.delivery_goals import UserGoal, shared_catalog_context
from app.ndt.integrations import search_scoped_web_tools
from app.ndt.research import ResearchRun, shared_catalog_tools
from deerflow.community.ddg_search import tools as ddg_search
from deerflow.config.subagents_config import ResearchBudgetConfig

STANDARD = "GB/T 40567.2-2022"
ASSIGNMENT = f"查 {STANDARD} 的实施日期，附国家标准官网原文及链接。"
DETAIL = "https://openstd.samr.gov.cn/bzgk/std/newGbInfo?hcno=" + "2" * 32


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog_status", ["match", "wrong_edition", "unavailable"])
async def test_official_source_discovery_charges_normal_search_and_keeps_evidence_gate(monkeypatch, catalog_status):
    catalog_requests, generic_queries, fetched = [], [], []

    def handle(request):
        catalog_requests.append(request)
        if catalog_status == "unavailable":
            return httpx.Response(503, text="Unavailable")
        rows = f"""<a onclick="showInfo('{"1" * 32}');">GB/T 40567.2-2012</a>
                  <a onclick="showInfo('external');">{STANDARD}</a>"""
        if catalog_status == "match":
            rows += f"""<a href="javascript:void(0)" onclick="showInfo('{"2" * 32}');"> {STANDARD} </a>"""
        return httpx.Response(200, stream=httpx.ByteStream(rows.encode("utf-8")),
                              headers={"Content-Type": "text/html; charset=utf-8"})

    def generic_search(*, query, **_):
        generic_queries.append(query)
        return [{"title": "Other result", "href": "https://example.com/result", "body": "Unverified."}]

    async def fetch(url: str):
        fetched.append(url)
        return {"status": "ok", "content": f"标准号：{STANDARD}\n发布日期 2022-10-01 实施日期 2023-01-01"}

    monkeypatch.setattr(standard_catalog_search, "_PublicDirectTransport", lambda **_: httpx.MockTransport(handle))
    monkeypatch.setattr(ddg_search, "_search_text", generic_search)
    native_fetch = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read a public page")
    run = ResearchRun(ResearchBudgetConfig())
    batch = run.begin(research_id=None, binding=("owner", "thread", "project", "worker"),
                      goals=(ASSIGNMENT,), assignment=ASSIGNMENT, limits={"web_search": 2, "web_fetch": 1})
    search_tool, fetch_tool = search_scoped_web_tools([ddg_search.web_search_tool, native_fetch],
                                                      task=ASSIGNMENT, research=batch)

    query = {"query": f"{STANDARD} 实施日期 site:openstd.samr.gov.cn"}
    result = json.loads(await search_tool.ainvoke(query))
    request, = catalog_requests
    assert request.method == "GET" and request.url.host == "openstd.samr.gov.cn"
    assert request.url.path == "/bzgk/std/std_list" and dict(request.url.params) == {"p.p2": STANDARD}
    assert run.used == {"web_search": 1, "web_fetch": 0}
    assert batch.task.evidence == {} and generic_queries == []
    if catalog_status == "match":
        assert [item["url"] for item in result["results"]] == [DETAIL]
        source = json.loads(await fetch_tool.ainvoke({"url": DETAIL}))
        assert run.used["web_fetch"] == 1 and fetched == [DETAIL]
        assert source["evidence_id"] in batch.task.evidence
        assert batch.task.review is None
    else:
        assert result["results"] == []
        assert "Fetch blocked" in await fetch_tool.ainvoke({"url": DETAIL})
        assert fetched == []

    fallback_query = {"query": f"{STANDARD} 其他公开来源"}
    assert json.loads(await search_tool.ainvoke(fallback_query))["provider"] == "ddgs"
    assert generic_queries == [fallback_query["query"]] and len(catalog_requests) == 1
    assert run.used["web_search"] == 2


@pytest.mark.parametrize("assignment", [
    "从国家标准官网核对 GB/T 40567.2 的实施日期。",
    "分别核对 GB/T 40567.2-2012 和 GB/T 40567.2-2022 的国家标准官网目录。",
    f"仅用 std.samr.gov.cn 国家标准官网核对 {STANDARD}。",
    f"请从我提供的训练资料解释 {STANDARD}。",
])
def test_official_catalog_requires_one_assigned_version_and_matching_source(assignment):
    assert standard_catalog_search.official_catalog_query(assignment) is None


@pytest.mark.asyncio
async def test_cancelled_official_lookup_records_its_admitted_outcome(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def handle(_request):
        started.set()
        assert release.wait(3)
        body = f"""<a onclick="showInfo('{"2" * 32}');">{STANDARD}</a>"""
        return httpx.Response(200, stream=httpx.ByteStream(body.encode("utf-8")))

    monkeypatch.setattr(standard_catalog_search, "_PublicDirectTransport", lambda **_: httpx.MockTransport(handle))
    run = ResearchRun(ResearchBudgetConfig())
    batch = run.begin(research_id=None, binding=("owner", "thread", "project", "worker"),
                      goals=(ASSIGNMENT,), assignment=ASSIGNMENT, limits={"web_search": 1})
    search_tool, = search_scoped_web_tools([ddg_search.web_search_tool], task=ASSIGNMENT, research=batch)
    pending = asyncio.create_task(search_tool.ainvoke({"query": STANDARD}))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        pending.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    search, = batch.task.searches
    assert run.used["web_search"] == 1 and batch.inflight == 0
    assert search["status"] == "completed" and search["provider"] == "samr_catalog" and search["result_count"] == 1


@pytest.mark.parametrize("direct", [False, True])
def test_route_dispatches_shared_catalog_fields_as_distinct_goals_in_one_worker(direct):
    first = f"分别确认 {STANDARD} 的发布日期" if direct else f"请通过国家标准官方详情页核实 {STANDARD} 的中文标准名称"
    second = "实施日期"
    source = "只读取下面给出的国家标准全文公开系统页面" if direct else "请通过国家标准官方详情页"
    citation = "两项分别引用网页原文并附来源链接。"
    question = f"{source}，{first}和{second}。{citation}\n{DETAIL}" if direct else f"{first}和{second}。{citation}"
    routes = [{"role": "outcome", "task": task, "need": "public_source", "output": "answer", "operation": "read",
               "outcome_basis": "核实用户明确提出的独立目录字段", **extra}
              for task, extra in ((first, {}), (second, {"source_context": STANDARD}))]
    routes[0]["constraints"] = {"catalog_fields": ["publication_date" if direct else "title"]}
    routes[1]["constraints"] = {"catalog_fields": ["implementation_date"]}
    routes[0]["context"] = routes[1]["context"] = ["和"]
    if direct:
        routes.extend([{"role": "source_requirement", "task": source, "for_goals": [1, 2]},
                       {"role": "execution_method", "task": DETAIL, "for_goals": [1, 2]}])
    routes.append({"role": "citation_requirement", "task": citation, "for_goals": [1, 2]})
    reply = AIMessage(content="", tool_calls=[{"id": "route", "name": "ndt_delivery",
                      "args": {"kind": "route", "routes": routes}}])
    _, dispatched = run([HumanMessage(content=question, id="author")], reply, web=True)
    tool_call, = dispatched.tool_calls
    action = tool_call["args"]["action"]
    assert tool_call["name"] == "ndt_action" and action["operation"] == "delegate_temporary"
    assert action["research_goals"] == [first, second] and action["user_goal_ids"] == ["g1", "g2"]
    assert action["tools"] == (["web_fetch"] if direct else ["web_search", "web_fetch"])
    assert dispatched.additional_kwargs["ndt_dispatch_scope"]


def test_shared_catalog_keeps_different_editions_and_authorized_sources_separate():
    other = "https://std.samr.gov.cn/gb/search/gbDetailed?id=second"
    first = UserGoal("g1", f"核实 {STANDARD} 的发布日期", "public_source", worker_context=(DETAIL,), constraints={"catalog_fields": ["publication_date"]})
    second = UserGoal("g2", "实施日期", "public_source", source_context=STANDARD, worker_context=(DETAIL,), constraints={"catalog_fields": ["implementation_date"]})
    assert shared_catalog_tools(shared_catalog_context((first, second))) == ["web_fetch"]
    assert shared_catalog_context((first, replace(second, source_context="GB/T 40567.2-2012"))) is None
    assert shared_catalog_context((first, replace(second, worker_context=(other,)))) is None
    assert shared_catalog_tools(shared_catalog_context(
        (replace(first, worker_context=(DETAIL, other)), replace(second, worker_context=(DETAIL, other))))) == []
