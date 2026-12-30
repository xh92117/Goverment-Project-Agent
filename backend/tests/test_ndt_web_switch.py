"""The composer switch is a run permission, not a prompt-only preference."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from test_ndt_orchestration import config
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.gateway.services import apply_execution_mode_budget, merge_run_context_overrides
from app.ndt import agent
from app.ndt.research import ResearchMiddleware, ResearchRun
from app.ndt.roles import EXPERT_SKILLS
from app.ndt.web_access import LeadWebAccess
from deerflow.config.agents_config import AgentConfig


@pytest.mark.parametrize("value", [True, False])
def test_run_switch_is_typed_and_mirrored(value):
    state = {}
    merge_run_context_overrides(state, {"ndt_web_search_enabled": value})
    apply_execution_mode_budget(state, None)
    assert state["context"]["ndt_web_search_enabled"] is value
    assert state["configurable"]["ndt_web_search_enabled"] is value


def test_default_off_and_string_values_cannot_enable_web():
    state = {}
    apply_execution_mode_budget(state, None)
    assert state["context"]["ndt_web_search_enabled"] is False
    for value in ["true", "false", 1, [], {}]:
        with pytest.raises(HTTPException):
            apply_execution_mode_budget({"context": {"ndt_web_search_enabled": value}}, None)


def test_worker_web_wrapper_excludes_mcp_tools():
    from deerflow.tools.mcp_metadata import tag_mcp_tool
    tools = public_tools()
    for tool in tools:
        tag_mcp_tool(tool)
    access = LeadWebAccess(tools, ResearchRun(config().subagents.research), owner="owner", thread_id="thread", project_id="")
    assert access.tools == []
    access.question = "read"
    with pytest.raises(PermissionError):
        asyncio.run(access.call("web_search", {"query": "read"}))


def public_tools():
    return [StructuredTool.from_function(lambda query: {"results": []}, name="web_search", description="Search public pages"),
            StructuredTool.from_function(lambda url: {"status": "ok", "content": "Example Domain is used for examples."}, name="web_fetch", description="Read public pages")]


@pytest.mark.parametrize("role", list(EXPERT_SKILLS))
def test_disabled_run_rejects_web_grant_for_every_fixed_expert(ndt, monkeypatch, role):
    model = CaptureModel(responses=[AIMessage(content="must not run")])
    delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools(), web_search_enabled=False)
    with pytest.raises(PermissionError, match="已关闭"):
        asyncio.run(delegate(role, "Search", allow_web=True))
    assert not model.captured


def test_disabled_run_does_not_offer_web_to_temporary_workers(ndt, monkeypatch):
    model = CaptureModel(responses=[AIMessage(content="must not run")])
    delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools(), web_search_enabled=False)
    assert not {"web_search", "web_fetch"} & set(delegate.available_tools)
    with pytest.raises(PermissionError, match="已关闭"):
        asyncio.run(delegate("temporary", "Search", role="researcher", tool_names=("web_search",)))
    assert not model.captured


@pytest.mark.parametrize("role", [*EXPERT_SKILLS, "temporary"])
def test_enabled_switch_gives_every_expert_web_tools_by_default_without_starting_research(ndt, monkeypatch, role):
    model = CaptureModel(responses=[AIMessage(content="本地任务已完成，无须联网。")])
    delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools(), web_search_enabled=True)
    result = asyncio.run(delegate(role, "说明本角色能力。", **({"role": "local editor"} if role == "temporary" else {})))
    assert {"web_search", "web_fetch", "research_progress"} <= set(model.bound_names)
    assert "research" not in result and not result.get("web_audit")


def test_local_plan_node_with_web_available_releases_dependants(ndt, monkeypatch):
    from app.ndt.planning import _assessment
    from app.ndt.tools import PlanNode

    model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "get_project", "id": "project",
        "args": {}}]), AIMessage(content="已读取项目登记资料。")])
    delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools(), web_search_enabled=True)
    result = asyncio.run(delegate("ndt-plan-engineer", "仅核对本地项目登记，不查询网页。"))
    node = PlanNode(node_id="project", worker="ndt-plan-engineer", task="核对登记",
                    acceptance="ndt_action_verified", required_operations=["project"])
    assert "research" not in result
    assert _assessment(node, {"state": "succeeded", "data": result})[0] == "completed"


def test_disabled_business_request_returns_the_composer_instruction(ndt, monkeypatch):
    model = CaptureModel(responses=[AIMessage(content="must not run")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools(), web_search_enabled=False)
    result = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-policy-expert", "task": "查询网页", "allow_web": True}))
    assert result["error_code"] == "permission_denied" and result["data"]["reason"] == "web_search_disabled"
    assert "上传按钮旁" in result["data"]["message"] and result["effect_status"] == "not_started"
    assert not model.captured


@pytest.mark.parametrize("expert", ["ndt-policy-expert", "temporary"])
def test_research_options_do_not_require_an_individual_web_grant(ndt, monkeypatch, expert):
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "web_search", "id": "search", "args": {"query": "IANA example"}}]),
        AIMessage(content="", tool_calls=[{"name": "research_progress", "id": "handoff",
        "args": {"outcome": "blocked", "summary": "No supported findings.", "gaps": ["Source unavailable"]}}])])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools(), web_search_enabled=True)
    action = {"operation": "delegate_temporary" if expert == "temporary" else "delegate",
              "task": "Read public IANA information", "research_goals": ["example.com purpose"],
              **({"role": "public researcher"} if expert == "temporary" else {"expert": expert, "web_research_depth": "focused"})}
    result = asyncio.run(ndt.execute(action))
    assert result["state"] == "succeeded", result
    assert {"web_search", "web_fetch", "research_progress"} <= set(model.bound_names)
    assert result["data"]["research"]["research_id"]


@pytest.mark.parametrize("project", ["", "ndt-project"])
@pytest.mark.parametrize("enabled", [False, True])
def test_actual_lead_catalog_never_executes_web_with_or_without_project(ndt, monkeypatch, project, enabled):
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda *a: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **k: CaptureModel(responses=[AIMessage(content="ready")]))
    monkeypatch.setattr(agent, "external_tools", lambda _: public_tools())
    monkeypatch.setattr(agent, "_create_summarization_middleware", lambda **kwargs: None)
    monkeypatch.setattr(agent, "build_ndt_orchestrator", lambda **kwargs: kwargs)
    graph = agent.make_ndt_agent({"context": {"project_id": project, "thread_id": "web-switch",
        "ndt_web_search_enabled": enabled}}, app_config=config())
    prompt, tools = graph["system_prompt"], graph["tools"]
    context = next(m for m in graph["middleware"] if isinstance(m, agent.NdtDynamicContextMiddleware))
    notes = "\n".join(context.instructions)
    names = {t.name for t in tools}
    assert not {"web_search", "web_fetch", "research_progress"} & names
    assert "delegate_temporary" in names and "ndt_action" not in names
    assert all("lookup_public_standards" not in json.dumps(t.args_schema.model_json_schema()) for t in tools)
    assert "本轮联网搜索" not in prompt
    assert ("本轮联网搜索已开启" in notes) is enabled


def test_worker_web_uses_fetched_evidence_and_existing_semantic_review():
    async def exercise():
        search = StructuredTool.from_function(lambda query: {"results": [{"title": "Example", "url": "https://example.com/"}]},
                                             name="web_search", description="Search public pages")
        run = ResearchRun(config().subagents.research)
        access = LeadWebAccess([search, public_tools()[1]], run, owner="owner", thread_id="thread", project_id="")
        access.question = "Example 域名用于什么？"
        await access.call("web_search", {"query": "Example Domain"})
        source = json.loads(await access.call("web_fetch", {"url": "https://example.com/"}))
        assert source["research"]["goals"] == {"g1": access.question}
        assert run.used == {"web_search": 1, "web_fetch": 1}
        result = await access.progress(outcome="complete", summary="已读公开说明", gaps=[], claims=[{
            "goal_id": "g1", "evidence_id": source["evidence_id"], "quote": "Example Domain is used for examples.", "statement": "用于示例"}])
        assert result["status"] == "recorded" and access.batch.closed
        pending = run.pending_reviews()
        assert len(pending) == 1 and run.unreviewed_delivery()
        checked = await run.review_tool().ainvoke({"reviews": [{"research_id": pending[0]["research_id"], "batch": 1,
            "decisions": [{"claim_index": 0, "verdict": "supported", "statement": "用于示例", "source_kind": "document",
                           "support_level": "body", "reason": "原文明确说明用途"}]}]})
        assert checked["status"] == "recorded" and run.unreviewed_delivery() is None
    asyncio.run(exercise())


def test_main_web_does_not_unlock_engineering_delivery():
    async def exercise():
        request = ModelRequest(model=None, messages=[HumanMessage(content="判断电杆是否合格")], tools=public_tools())
        handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="未经检测就宣称合格")]))
        result = await agent.FormalDraftDelegationMiddleware(web_search_enabled=True).awrap_model_call(request, handler)
        assert result.result[0].additional_kwargs["delegation_delivery_gated"]
    asyncio.run(exercise())


def test_lazy_expert_research_keeps_its_assignment_instead_of_a_date_reminder():
    async def exercise():
        access = LeadWebAccess(public_tools(), ResearchRun(config().subagents.research),
            owner="owner", thread_id="thread", project_id="", assignment="Verify IANA example.com registration policy")
        request = ModelRequest(model=None, messages=[HumanMessage(content="Verify IANA example.com registration policy"),
            HumanMessage(content="<system-reminder><current_date>2026-10-27</current_date></system-reminder>")], tools=access.tools)
        await access.awrap_model_call(request, AsyncMock(return_value=ModelResponse(result=[AIMessage(content="ready")])))
        source = json.loads(await access.call("web_search", {"query": "IANA example domains"}))
        assert source["research"]["goals"] == {"g1": "Verify IANA example.com registration policy"}
    asyncio.run(exercise())


def test_unsearched_url_returns_the_scope_notice_instead_of_a_json_error():
    async def exercise():
        run = ResearchRun(config().subagents.research)
        access = LeadWebAccess(public_tools(), run, owner="owner", thread_id="thread", project_id="",
                               assignment="Verify public IANA information")
        result = await access.call("web_fetch", {"url": "https://example.net/unsearched"})
        assert result.startswith("Fetch blocked:")
        assert run.used["web_fetch"] == 0
    asyncio.run(exercise())


def test_closed_switch_can_deliver_the_turn_on_instruction_without_lookup_claims():
    from test_ndt_orchestrator_graph import build, route_request

    seen = []
    request = HumanMessage(content="请联网查询公开信息")
    lead, graph = build([route_request(request.text, "public_source")], seen)
    result = asyncio.run(graph.ainvoke({"messages": [request]}))["messages"][-1]
    assert lead.bindings == [["route_request"]]
    assert not seen and not result.tool_calls
    assert result.additional_kwargs["web_search_disabled"]
    assert "上传按钮旁" in result.content
    assert "再发送问题" in result.content


@pytest.mark.parametrize("enabled", [False, True])
def test_compiled_weather_lookup_delegates_web_and_keeps_lead_review(ndt, monkeypatch, enabled):
    url = "https://example.com/chengdu-weather"
    weather = "成都2026年11月17日天气为多云，气温10至18摄氏度。"
    sources = []

    def search(query: str):
        sources.append(("search", query))
        return {"results": [{"title": "Weather fixture", "url": url}]}

    def fetch(url: str):
        sources.append(("fetch", url))
        return {"status": "ok", "content": weather}

    selected = [StructuredTool.from_function(search, name="web_search", description="Offline weather search"),
                StructuredTool.from_function(fetch, name="web_fetch", description="Offline weather page")]
    run = ResearchRun(config().subagents.research)

    class Worker(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            step = len(self.captured)
            self.captured.append(list(messages))
            assert {"web_search", "web_fetch", "research_progress"} <= set(self.bound_names)
            if step == 0:
                name, body = "web_search", {"query": "成都 2026年11月17日 天气"}
            elif step == 1:
                name, body = "web_fetch", {"url": url}
            else:
                assert step == 2
                source = json.loads(next(m.content for m in reversed(messages) if isinstance(m, ToolMessage) and m.name == "web_fetch"))
                name, body = "research_progress", {"outcome": "complete", "summary": "已核对天气。", "claims": [{
                    "goal_id": "g1", "evidence_id": source["evidence_id"], "quote": weather, "statement": weather}]}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[{
                "id": f"worker-{step}", "name": name, "args": body}]))])

    class Lead(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            assert not {"web_search", "web_fetch", "research_progress"} & set(self.bound_names)
            self.captured.append(list(messages))
            if self.bound_names == ["route_request"]:
                from test_ndt_orchestrator_graph import route_request
                route = route_request("查询成都2026年11月17日天气如何", "public_source")
                return ChatResult(generations=[ChatGeneration(message=route)])
            if self.bound_names == ["research_review"]:
                assert any(m.name == "research_review_format" for m in messages)
                name, body = "research_review", {"decisions": [{"claim_index": 0, "verdict": "supported", "statement": weather,
                    "source_kind": "document", "support_level": "body", "reason": "测试正文明确列出指定城市和日期的天气。"}]}
            elif not any(isinstance(m, ToolMessage) and m.name == "delegate_temporary" for m in messages):
                name, body = "delegate_temporary", { "role": "weather researcher",
                    "task": "查询成都2026年11月17日天气如何", "tools": ["web_search", "web_fetch"], "research_goals": ["指定日期的成都天气"]}
            elif enabled:
                delegation = next(m for m in messages if isinstance(m, ToolMessage) and m.name == "delegate_temporary")
                name, body = "submit_delivery", {"kind": "professional", "answer": weather,
                    "source_call_ids": [delegation.tool_call_id]}
            else:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content="请先开启联网搜索，再发送问题。"))])
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[{
                "id": f"lead-{len(self.captured)}", "name": name, "args": body}]))])

    worker, lead = Worker(responses=[]), Lead(responses=[])
    _, executor = real_delegate(ndt, monkeypatch, worker, integrations=selected, web_search_enabled=enabled)
    monkeypatch.setattr(agent, "ResearchRun", lambda _: run)
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **k: lead)
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **k: lead)
    monkeypatch.setattr(executor, "create_chat_model", lambda **k: worker)
    monkeypatch.setattr(agent, "external_tools", lambda _: selected)
    graph = agent.make_ndt_agent({"context": {"project_id": "", "thread_id": "worker-weather",
        "ndt_web_search_enabled": enabled}}, app_config=config())
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="查询成都2026年11月17日天气如何")]},
                                     config={"recursion_limit": 100}))
    replies = [m for m in result["messages"] if isinstance(m, ToolMessage)]
    assert not any(m.name in {"web_search", "web_fetch", "research_progress"} for m in replies)
    if enabled:
        delegation = next(m for m in replies if m.name == "delegate_temporary")
        receipt = json.loads(delegation.content)
        assert sources == [("search", "成都 2026年11月17日 天气"), ("fetch", url)]
        assert len(worker.captured) == 3 and len(lead.captured) == 3
        assert receipt["state"] == "succeeded" and receipt["data"]["research"]["outcome"] == "ready_for_review"
        assert any(m.name == "research_review" for m in replies)
        assert weather in result["messages"][-1].text and url in result["messages"][-1].text
        assert run.used == {"web_search": 1, "web_fetch": 1} and run.unreviewed_delivery() is None
    else:
        assert sources == [] and not worker.captured and not run.tasks
        assert not replies and len(lead.captured) == 1
        assert "开启" in result["messages"][-1].text and weather not in result["messages"][-1].text


@pytest.mark.parametrize("mode", ["body", "catalog", "candidate_only", "local_body", "mixed_catalog", "off", "local_only"])
def test_standard_lookup_switches_source_only_when_local_read_evidence_is_insufficient(ndt, monkeypatch, tmp_path, mode):
    from test_ndt_library import activate, build
    from test_ndt_library import request as build_request
    from test_ndt_library_audit_fixes import standard
    from test_ndt_phase_approvals import setup

    from app.ndt.kb import runtime as knowledge
    from app.ndt.kb.library import LibraryService
    from app.ndt.kb.schemas import StandardsLookup
    from deerflow.config.paths import Paths

    question = "帮我查询一下当前桥梁裂缝检测最新规范的技术指标要求"
    if mode == "local_only":
        question += "，仅查本地知识库"
    url = "https://example.com/current-standard"
    catalog = "示例标准 ST 100-2025，自2025年12月1日起实施。"
    clause = "第5.2条在指定照明条件下，测量记录应精确到0.1毫米。"
    catalog_only = mode in {"catalog", "mixed_catalog"}
    excerpt = catalog if catalog_only else catalog + clause
    synthetic_clause = "合成测试条文。桥梁裂缝检测在模拟照明条件下采用示例精度标识 TEST-ONLY。"
    calls = []
    paths = Paths(tmp_path / "knowledge")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: paths)
    monkeypatch.setattr("app.ndt.kb.service.get_paths", lambda: paths)
    monkeypatch.setattr("app.ndt.kb.corpus_store.get_paths", lambda: paths)

    actual_standard_search = knowledge.standard_search
    actual_standard_read = knowledge.read_standard_evidence
    if mode in {"candidate_only", "local_body"}:
        library = LibraryService(ndt.owner, "public")
        body = f"# 5.2 桥梁裂缝检测规范\n\n{synthetic_clause}" if mode == "local_body" else "# 5.2 检测\n\n合成检索候选。"
        contents = build_request(library, body, document_type="standard", standard=standard())
        activate(library, build(library, contents))
    if mode == "candidate_only":
        candidate_result = knowledge.standard_search(ndt.owner, "public", StandardsLookup(
            standard_number="SYNTHETIC-IE", query="合成检索候选", strategy="keyword"))
        assert candidate_result["count"] > 0

    def standard_search(owner, scope, request):
        calls.append("local")
        if mode == "candidate_only":
            return candidate_result
        if mode == "local_body":
            return actual_standard_search(owner, scope, request)
        return {"results": [], "count": 0, "status": "insufficient_evidence"}

    def read_standard(owner, reference, **options):
        calls.append("read")
        return actual_standard_read(owner, reference, **options)

    def search(query: str):
        calls.append("search")
        return {"results": [{"title": "Standard source", "url": url}]}

    def fetch(url: str):
        calls.append("fetch")
        return {"status": "ok", "content": excerpt}

    def tool_call(name, args, key):
        return AIMessage(content="", tool_calls=[{"id": key, "name": name, "args": args}])

    class Worker(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            receipts = {m.name: m for m in messages if isinstance(m, ToolMessage)}
            if "search_public_standards" in self.bound_names and (mode != "mixed_catalog" or "search_public_standards" not in receipts):
                if mode != "mixed_catalog":
                    assert not {"web_search", "web_fetch"} & set(self.bound_names)
                if "search_public_standards" not in receipts:
                    reply = tool_call("search_public_standards", {"search_request": {"query": "桥梁裂缝检测规范"}}, "local")
                elif mode == "local_body":
                    if "read_public_standard" not in receipts:
                        candidates = json.loads(receipts["search_public_standards"].content)["results"]
                        reply = tool_call("read_public_standard", {"reference": candidates[0]["reference"]}, "local-read")
                    else:
                        assert "stage_progress" not in receipts
                        original = json.loads(receipts["read_public_standard"].content)
                        assert synthetic_clause in original["content"]
                        reply = tool_call("stage_progress", {"outcome": "complete", "summary": synthetic_clause, "remaining": [],
                            "knowledge_claims": [{"statement": synthetic_clause,
                                "sources": [{"source_call_id": original["source_call_id"], "quote": synthetic_clause}]}]}, "local-stage")
                elif mode != "off" and "stage_progress" not in receipts and "stage_progress" in self.bound_names:
                    reply = tool_call("stage_progress", {"outcome": "blocked", "summary": "标准库未取得原文。",
                        "remaining": ["可核验的技术指标条款"]}, "local-stage")
                else:
                    reply = AIMessage(content="标准库未取得原文。")
            elif "web_search" not in receipts:
                reply = tool_call("web_search", {"query": "桥梁裂缝检测现行规范"}, "search")
            elif "web_fetch" not in receipts:
                reply = tool_call("web_fetch", {"url": url}, "fetch")
            elif "research_progress" in receipts:
                assert "recorded" in receipts["research_progress"].text, receipts["research_progress"].text
                reply = AIMessage(content=excerpt)
            else:
                source = json.loads(receipts["web_fetch"].content)
                reply = tool_call("research_progress", {"outcome": "blocked" if catalog_only else "complete",
                    "summary": excerpt, "gaps": ["技术指标条款原文"] if catalog_only else [],
                    "claims": [{"goal_id": "g1", "evidence_id": source["evidence_id"], "quote": excerpt, "statement": excerpt}]}, "progress")
            return ChatResult(generations=[ChatGeneration(message=reply)])

    class Lead(CaptureModel):
        def _generate(self, messages, *args, **kwargs):
            assert not {"web_search", "web_fetch"} & set(self.bound_names)
            if self.bound_names == ["route_request"]:
                from test_ndt_orchestrator_graph import route_request
                return ChatResult(generations=[ChatGeneration(message=route_request(question, "standard"))])
            if self.bound_names == ["research_review"]:
                reply = tool_call("research_review", {"decisions": [{"claim_index": 0, "verdict": "supported",
                    "statement": excerpt, "source_kind": "catalog_record" if catalog_only else "document",
                    "support_level": "metadata" if catalog_only else "body", "reason": "对应版本的公开来源逐字支持。"}],
                    **({"goal_gaps": {"g1": "未取得技术指标条款原文"}} if catalog_only else {})}, "review")
            elif mode == "local_body" and any(isinstance(m, ToolMessage) and m.name == "delegate_temporary" for m in messages):
                reply = tool_call("submit_delivery", {"kind": "professional", "answer": synthetic_clause,
                    "source_call_ids": ["lead-local"]}, "lead-delivery")
            else:
                assert not any(isinstance(m, ToolMessage) and m.name == "delegate_temporary" for m in messages)
                tools = ["search_public_standards"]
                if mode == "local_body":
                    tools.append("read_public_standard")
                if mode == "mixed_catalog":
                    tools += ["web_search", "web_fetch"]
                reply = tool_call("delegate_temporary", {"role": "标准核验",
                    "task": question, "tools": tools}, "lead-local")
            return ChatResult(generations=[ChatGeneration(message=reply)])

    async def exercise():
        engine, store, control = await setup(tmp_path)
        try:
            worker, lead = Worker(responses=[]), Lead(responses=[])
            integrations = [StructuredTool.from_function(search, name="web_search", description="Offline standard search"),
                            StructuredTool.from_function(fetch, name="web_fetch", description="Offline standard fetch")]
            _, executor = real_delegate(ndt, monkeypatch, worker, integrations=integrations)
            monkeypatch.setattr(knowledge, "standard_search", standard_search)
            monkeypatch.setattr(knowledge, "read_standard_evidence", read_standard)
            monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
            monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
            monkeypatch.setattr(agent, "create_chat_model", lambda **k: lead)
            monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **k: lead)
            monkeypatch.setattr(executor, "create_chat_model", lambda **k: worker)
            monkeypatch.setattr(agent, "external_tools", lambda _: integrations)
            control.app_config.models = config().models
            control.app_config.subagents.enabled = True
            control.config["context"].update(ndt_web_search_enabled=mode != "off", ndt_auto_approve_tools=True)
            graph = agent.make_ndt_agent({"context": {**control.config["context"], "__ndt_approval_runtime": control}},
                                         app_config=control.app_config)
            result = await graph.ainvoke({"messages": [HumanMessage(content=question)]}, config={"recursion_limit": 100})
            assert not result.get("__interrupt__"), control.pending()
            final = result["messages"][-1]
            if mode == "local_body":
                assert calls == ["local", "read"]
                assert synthetic_clause in final.text and await store.list() == []
                worker_info, = control.state["children"].values()
                stage = worker_info["stage_report"]
                assert stage["outcome"] == "complete" and stage["remaining"] == []
                claim, = stage["knowledge_claims"]
                source, = claim["sources"]
                assert source["actual_source_call_id"] == "local-read"
                goal, = final.additional_kwargs["ndt_delivery"]["goals"]
                assert goal["status"] == "completed" and goal["source_call_ids"] == ["lead-local"]
            elif mode in {"body", "catalog", "candidate_only", "mixed_catalog"}:
                assert calls == ["local", "search", "fetch"], [(m.type, m.text) for m in result["messages"]]
                assert excerpt in final.text and url in final.text, [(m.type, m.text) for m in result["messages"]]
                review, = (m for m in result["messages"] if m.name == "research_review")
                assert json.loads(review.content)["status"] == "recorded"
                goal, = final.additional_kwargs["ndt_delivery"]["goals"]
                assert goal["status"] == ("partial" if catalog_only else "completed")
                if catalog_only:
                    assert "待核验" in final.text and clause not in final.text
                if mode == "mixed_catalog":
                    worker_info, = control.state["children"].values()
                    assert worker_info["expert_role"] == "temporary"
            else:
                assert calls == ["local"]
                assert "可核验原文" in final.text
                assert final.text.count("请先开启") == (1 if mode == "off" else 0)
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["search", "fetch", "irrelevant_body"])
def test_blocked_public_research_preserves_verified_local_result_and_omits_unreviewed_web(failure):
    async def exercise():
        run = ResearchRun(config().subagents.research)
        search_response = ({"status": "failed", "error": "connection failed", "results": []} if failure == "search" else
                           {"results": [{"title": "UNREVIEWED_CANDIDATE", "url": "https://example.com/"}]})
        fetch_response = ({"status": "failed", "error": "connection failed"} if failure == "fetch" else
                          {"status": "ok", "content": "UNREVIEWED_BODY. This page is irrelevant to the user's question."})
        search = StructuredTool.from_function(lambda query: search_response, name="web_search", description="Search public pages")
        fetch = StructuredTool.from_function(lambda url: fetch_response, name="web_fetch", description="Read public pages")
        access = LeadWebAccess([search, fetch], run, owner="owner", thread_id="thread", project_id="")
        expected = {"search": "该项网页搜索服务执行失败，尚未取得可核验的来源。",
                    "fetch": "该项网页原文读取失败，尚未取得可核验的正文。",
                    "irrelevant_body": "该项检索尚未取得可核验的网页证据。"}[failure]
        final = "本地清单已核对。" + expected
        model = CaptureModel(responses=[
            AIMessage(content="", tool_calls=[{"name": "web_search", "id": "search", "args": {"query": "Example Domain"}}]),
            *([AIMessage(content="", tool_calls=[{"name": "web_fetch", "id": "fetch", "args": {"url": "https://example.com/"}}])]
              if failure != "search" else []),
            AIMessage(content="", tool_calls=[{"name": "research_progress", "id": "progress", "args": {
                "outcome": "blocked", "summary": "未经核验的模型陈述", "claims": [], "gaps": ["网页事实待核验"]}}]),
            AIMessage(content=final),
        ])
        graph = create_agent(model=model, tools=access.tools, middleware=[ResearchMiddleware(run, lead=True), access])
        result = await graph.ainvoke({"messages": [HumanMessage(content="核对本地清单，并查网页。"),
                                                   AIMessage(content="本地清单已核对。", name="local_result")]})
        assert result["messages"][-1].text == final
        assert len(model.captured) == (3 if failure == "search" else 4)
        assert not run.pending_reviews() and not run.unreviewed_delivery()
        assert "UNREVIEWED_" not in str(model.captured[-1]) and "未经核验的模型陈述" not in str(model.captured[-1])
        assert run.delivery_evidence()[0]["diagnostic"] == access.batch.result("")["summary"] == expected

    asyncio.run(exercise())
