"""Behavioral research-loop checks with real graphs and deterministic providers."""

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
from app.ndt import worker_runner
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent, experts
from app.ndt.integrations import search_scoped_web_tools
from app.ndt.research import ResearchRun
from deerflow.community.agent_reach import tools as providers
from deerflow.config.agents_config import AgentConfig
from deerflow.config.subagents_config import ResearchBudgetConfig

URL = "https://www.gov.cn/research-example"
BODY = "本办法适用于本地区的公开检测业务，实施日期为文件公布之日起。" * 8


def batch(run, research_id=None, **kwargs):
    return run.begin(research_id=research_id, binding=("owner", "thread", "expert"), goals=["适用范围"], assignment="核对适用范围", limits={"web_search": 4, "web_fetch": 4}, **kwargs)


@pytest.mark.parametrize("failure", [
    "Error: Request to Jina API failed: ConnectTimeout:",
    "Fetch request failed: ConnectError",
    {"status": "failed", "error": "reader_unavailable", "content": ""},
])
def test_failed_reader_preserves_reason_without_recording_evidence(failure):
    current = batch(ResearchRun(ResearchBudgetConfig()))

    async def fetch(url: str):
        return failure

    tool = StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="Read public page")

    async def check():
        wrapped = search_scoped_web_tools([tool], task=URL, research=current)[0]
        result = json.loads(await wrapped.ainvoke({"url": URL}))
        expected = failure["error"] if isinstance(failure, dict) else failure
        assert result["error"] == expected
        assert result["status"] == "failed"
        assert not result["content"] and result["evidence_id"] is None
        assert not current.task.evidence
        assert current.task.fetches[-1]["reported_error"] == expected
        restored = ResearchRun.restore(current.run.config, current.run.export_state())
        assert restored.tasks[current.task.research_id].fetches[-1]["reported_error"] == expected

    asyncio.run(check())
    current.close()


def test_parallel_batches_cannot_overspend_or_reset_request_budget():
    run = ResearchRun(ResearchBudgetConfig(max_searches=5, max_fetches=5))
    barrier = threading.Barrier(8)

    def search():
        current = batch(run)
        barrier.wait()
        count = 0
        for _ in range(6):
            if current.take("web_search") is None:
                count += 1
                current.finish_call()
        current.close()
        return count

    with ThreadPoolExecutor(max_workers=8) as pool:
        counts = list(pool.map(lambda _: search(), range(8)))
    assert sum(counts) == 5
    assert run.used["web_search"] == 5
    assert run.reserved == {"web_search": 0, "web_fetch": 0}
    fresh = batch(run)
    assert fresh.grant["web_search"] == 0
    fresh.close()


def test_continuation_rejects_unknown_scope_changed_goals_and_parallel_attempt():
    run = ResearchRun(ResearchBudgetConfig())
    first = batch(run)
    with pytest.raises(PermissionError, match="active"):
        batch(run, first.task.research_id)
    first.close()
    with pytest.raises(PermissionError):
        batch(ResearchRun(ResearchBudgetConfig()), first.task.research_id)
    with pytest.raises(PermissionError):
        run.begin(research_id=first.task.research_id, binding=("other-owner",), goals=[], assignment="x", limits={"web_search": 4})
    with pytest.raises(ValueError):
        run.begin(research_id=first.task.research_id, binding=first.task.binding, goals=["different"], assignment="x", limits={"web_search": 4})


def test_completion_requires_readable_exact_evidence_and_all_goals():
    run = ResearchRun(ResearchBudgetConfig())
    current = batch(run)
    source_id = current.source(URL, BODY)

    async def check():
        tool = current.progress_tool()
        for claims in ([], [{"goal_id": "g1", "evidence_id": "invented", "quote": BODY[:30]}], [{"goal_id": "g1", "evidence_id": source_id, "quote": "这是网页中并不存在的虚构内容和结论。"}]):
            result = await tool.ainvoke({"outcome": "complete", "summary": "completed", "claims": claims})
            assert result["status"] == "rejected"
            assert current.report is None
        result = await tool.ainvoke({"outcome": "complete", "summary": "scope verified", "claims": [{"goal_id": "g1", "evidence_id": source_id, "quote": BODY[:30]}]})
        assert result["status"] == "recorded"
        assert current.result("answer")["outcome"] == "ready_for_review"
        assert current.take("web_search") == "checkpoint_submitted"

    asyncio.run(check())
    current.close()


def test_fetch_failure_deduplication_and_scoped_continuation():
    run = ResearchRun(ResearchBudgetConfig())
    calls = []

    async def search(query: str):
        return {"status": "ok", "results": [{"url": URL + "?utm_source=" + query, "title": "source"}]}

    async def fetch(url: str):
        calls.append(url)
        return {"status": "ok", "content": BODY}

    selected = [StructuredTool.from_function(coroutine=search, name="web_search", description="search"), StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="fetch")]

    async def check():
        first = batch(run)
        tools = search_scoped_web_tools(selected, research=first, audit=first.audit)
        assert "blocked" in await tools[1].ainvoke({"url": URL})
        await tools[0].ainvoke({"query": "one"})
        again = json.loads(await tools[0].ainvoke({"query": "two"}))
        assert again["research_feedback"]["duplicate_count"] == 1
        first.close()
        second = batch(run, first.task.research_id)
        tools = search_scoped_web_tools(selected, research=second, audit=second.audit)
        fetched = json.loads(await tools[1].ainvoke({"url": URL + "?utm_source=one"}))
        assert fetched["evidence_id"]
        cached = json.loads(await tools[1].ainvoke({"url": URL + "?utm_source=one"}))
        assert cached["cached_in_research"]
        assert len(calls) == 1
        assert run.used["web_fetch"] == 1
        second.close()

    asyncio.run(check())


@pytest.mark.parametrize("index", range(5))
def test_inherited_tools_stay_bound_to_identity_and_role(index):
    run = ResearchRun(ResearchBudgetConfig())
    scope = ("owner", "thread", "project", "temporary", "researcher")
    first = run.begin(research_id=None, binding=(*scope, ("web_fetch", "web_search"), False), goals=["scope"], assignment="scope", limits={"web_search": 1, "web_fetch": 1})
    first.close()
    assert run.continuation_tools(first.task.research_id, scope=scope) == ("web_fetch", "web_search")
    changed = list(scope)
    changed[index] = "different"
    with pytest.raises(PermissionError):
        run.continuation_tools(first.task.research_id, scope=tuple(changed))
    with pytest.raises(PermissionError):
        run.continuation_tools("unknown", scope=scope)


def test_temporary_continuation_reuses_tools_and_preserves_action_audit(ndt, monkeypatch):
    async def search(query: str):
        return {"status": "ok", "results": [{"url": URL}]}

    async def fetch(url: str):
        return {"status": "ok", "content": BODY}

    selected = [StructuredTool.from_function(coroutine=search, name="web_search", description="search"), StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="fetch")]
    worker = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "public scope"}, "id": "first-search"}]),
            AIMessage(content="", tool_calls=[{"name": "research_progress", "args": {"outcome": "needs_more", "summary": "Need another batch", "gaps": ["scope"], "next_strategy": "Read the official source"}, "id": "checkpoint"}]),
            AIMessage(content="", tool_calls=[{"name": "web_fetch", "args": {"url": URL}, "id": "next-read"}]),
            AIMessage(content="", tool_calls=[{"name": "research_progress", "args": {"outcome": "blocked",
                "summary": "The continuation retained the authorized tools.", "gaps": ["scope"]}, "id": "second-report"}]),
        ]
    )
    delegate, _ = real_delegate(ndt, monkeypatch, worker, integrations=selected)
    ndt.delegate = delegate

    async def check():
        action = {"operation": "delegate_temporary", "role": "researcher", "task": "Verify public scope", "tools": ["web_search", "web_fetch"], "research_goals": ["scope"]}
        first = await ndt.execute(action)
        research_id = first["data"]["research"]["research_id"]
        changed = {"operation": "delegate_temporary", "role": "researcher", "task": "Continue", "research_id": research_id, "research_goals": ["different"]}
        for result in (await ndt.execute(changed), await experts.standalone_delegate_tool(delegate).ainvoke({"action": changed})):
            assert result["error_code"] == "research_goals_changed"
            assert "omit research_goals" in result["data"]["message"]
        second = await ndt.execute({"operation": "delegate_temporary", "role": "researcher", "task": "Continue", "research_id": research_id})
        assert second["state"] == "succeeded"
        assert second["data"]["research"]["research_id"] == research_id
        assert second["data"]["research"]["batch"] == 2
        assert set(second["data"]["tools"]) == {"web_search", "web_fetch"}
        from app.ndt.models import NdtActionRow

        async with ndt.sf() as session:
            row = await session.get(NdtActionRow, second["action_id"])
            assert set(row.references["tools"]) == {"web_search", "web_fetch"}
        with pytest.raises(PermissionError):
            await delegate("temporary", "Continue", role="researcher", research_id=research_id, tool_names=["web_search"])

    asyncio.run(check())


class ResearchWorker(CaptureModel):
    step: int = 0

    def _generate(self, messages, *args, **kwargs):
        self.captured.append(list(messages))
        step = self.step
        self.step += 1
        if step < 6:
            name, args = "web_search", {"query": f"public topic {step}", "engine": "exa"}
        elif step == 6:
            name, args = "research_progress", {"outcome": "needs_more", "summary": "当前结果不相关，尚未核实范围。", "gaps": ["适用范围"], "next_strategy": "改用 bing_cn 查询发布机关原文。"}
        elif step == 7:
            name, args = "web_search", {"query": "主管机关 适用范围 原文", "engine": "bing_cn"}
        elif step == 8:
            name, args = "web_fetch", {"url": URL}
        else:
            payload = json.loads(next(message.content for message in reversed(messages) if isinstance(message, ToolMessage) and message.name == "web_fetch"))
            name, args = "research_progress", {"outcome": "complete", "summary": "已找到适用范围原文。", "claims": [{"goal_id": "g1", "evidence_id": payload["evidence_id"], "quote": BODY[:30]}]}
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": f"step-{step}"}]))])


def scripted_research_review(messages):
    packet = json.loads(next(m.content for m in reversed(messages) if isinstance(m, HumanMessage) and m.name == "research_review_context").rsplit("\n", 1)[-1])
    reviews = [{"research_id": item["research_id"], "batch": item["batch"], "decisions": [
        {"claim_index": claim["claim_index"], "verdict": "supported", "statement": "该办法适用于本地区公开检测业务。", "source_kind": "document", "support_level": "body", "reason": "测试正文明确列出适用范围。"}
        for claim in item["claims"]]} for item in packet]
    if any(m.name == "research_review_format" for m in messages):
        assert len(reviews) == 1
        args = {"decisions": reviews[0]["decisions"]}
    else:
        args = {"reviews": reviews}
    return AIMessage(content="", tool_calls=[{"name": "research_review", "args": args, "id": f"review-{len(messages)}"}])


class ReviewingCaptureModel(CaptureModel):
    def _generate(self, messages, *args, **kwargs):
        if self.bound_names == ["research_review"]:
            self.captured.append(list(messages))
            return ChatResult(generations=[ChatGeneration(message=scripted_research_review(messages))])
        return super()._generate(messages, *args, **kwargs)


class ResearchLead(CaptureModel):
    def _generate(self, messages, *args, **kwargs):
        self.captured.append(list(messages))
        if self.bound_names == ["research_review"]:
            return ChatResult(generations=[ChatGeneration(message=scripted_research_review(messages))])
        previous = next((json.loads(message.content)["data"] for message in reversed(messages) if isinstance(message, ToolMessage) and message.name == "delegate_temporary"), None)
        if previous and "research_extend" in self.bound_names:
            record = previous["research"]
            reply = AIMessage(content="", tool_calls=[{"name": "research_extend", "id": "lead-extra-search",
                "args": {"research_id": record["research_id"], "batch": record["batch"], "tool": "web_search",
                         "extra_calls": 1, "reason": "原索引仅返回目录，换发布机关的索引核实尚缺的适用范围。"}}])
            return ChatResult(generations=[ChatGeneration(message=reply)])
        topic = next(m.text for m in reversed(messages) if isinstance(m, HumanMessage) and not m.name)
        if self.bound_names == ["route_request"]:
            route = {"mode": "delegate", "goals": [{"role": "outcome", "task": topic, "need": "public_source",
                     "outcome_basis": "核对用户所问公开适用范围", "output": "answer", "operation": "read"}]}
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[
                {"name": "route_request", "id": "route", "args": route}]))])
        action = {"role": "public researcher", "task": topic, "tools": ["web_search", "web_fetch"], "research_goals": [topic]}
        if previous and previous["research"]["outcome"] == "ready_for_review":
            source_call = next(m.tool_call_id for m in reversed(messages) if isinstance(m, ToolMessage) and m.name == "delegate_temporary")
            reply = AIMessage(content="", tool_calls=[{"name": "submit_delivery", "id": "delivery", "args": {
                "kind": "professional", "answer": "依据所引原文，已确认适用范围。", "source_call_ids": [source_call]}}])
        else:
            if previous:
                action["research_id"] = previous["research"]["research_id"]
                action["task"] = previous["research"]["next_strategy"]
            reply = AIMessage(content="", tool_calls=[{"name": "delegate_temporary", "args": action, "id": f"delegate-{len(self.captured)}"}])
        return ChatResult(generations=[ChatGeneration(message=reply)])


@pytest.mark.parametrize("exhaust_run", [False, True])
@pytest.mark.parametrize("approval_mode", [None, False, True], ids=["legacy", "manual", "lead"])
def test_real_lead_renews_batch_switches_engine_and_verifies_evidence(ndt, tmp_path, monkeypatch, exhaust_run, approval_mode):
    searches = []

    async def search(query: str, engine: str = "exa"):
        searches.append((query, engine))
        return {"status": "ok", "provider": engine, "results": [{"url": URL if engine == "bing_cn" else "https://noise.example/ad", "title": "official" if engine == "bing_cn" else "advertisement"}]}

    async def fetch(url: str):
        return {"status": "ok", "content": BODY}

    selected = [StructuredTool.from_function(coroutine=search, name="web_search", description="search with exa or bing_cn"), StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="fetch")]
    worker = ResearchWorker(responses=[])
    _, executor = real_delegate(ndt, monkeypatch, worker, integrations=selected)
    parent = ResearchLead(responses=[])
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: parent)
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kwargs: parent)
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: worker)
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "external_tools", lambda _: selected)
    from test_ndt_orchestration import config

    app_config = config()
    if exhaust_run:
        app_config.subagents.research.max_searches = 6
    async def run():
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        from app.ndt.approval_store import ApprovalStore
        from app.ndt.approvals import ApprovalRuntime, checkpoint_resume_input
        from test_ndt_phase_approvals import approval_reviewer

        context = {"project_id": "", "thread_id": "research-test", "ndt_web_search_enabled": True}
        config = {"configurable": {"thread_id": context["thread_id"]}, "recursion_limit": 100}
        initial = {"messages": [HumanMessage(content="PARENT_PRIVATE_HISTORY"), AIMessage(content="已收到。"),
                                HumanMessage(content="核对无损检测适用范围。")]}
        if approval_mode is None:
            graph = agent.make_ndt_agent({"context": context}, app_config=app_config)
            return await graph.ainvoke(initial, config)
        context["ndt_auto_approve_tools"] = approval_mode
        app_config.database.backend = "sqlite"
        monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "children.db"))
        store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id=context["thread_id"], project_id="", run_id="budget-run")
        control = ApprovalRuntime(store, config={"context": context}, app_config=app_config)
        await control.initialize()
        graph = agent.make_ndt_agent({"context": {**context, "__ndt_approval_runtime": control}}, app_config=app_config)
        control.lead_model = approval_reviewer()
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "parent.db")) as saver:
            graph.checkpointer = saver
            result = await graph.ainvoke(initial, config)
            if not approval_mode:
                pending, = control.pending()
                assert result["__interrupt__"] and len(searches) == 6
                assert pending["proposal"]["operation"] == "tool_allowance"
                await store.decide(pending["approval_id"], revision=pending["revision"], option_id="once", idempotency_key="extra-search")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert not result.get("__interrupt__")
            row, = await store.list()
            assert row["proposal"]["budget"]["requested_calls"] == {"web_search": 1 if exhaust_run else 6}
            assert (row["decision"].get("actor") == "lead") is approval_mode
            return result
    result = asyncio.run(run())
    assert result["messages"][-1].content.startswith("该办法适用于本地区公开检测业务。")
    assert URL in result["messages"][-1].content
    goal, = result["messages"][-1].additional_kwargs["ndt_delivery"]["goals"]
    assert goal["status"] == "completed" and goal["source_call_ids"]
    records = [json.loads(m.content)["data"]["research"] for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "delegate_temporary"]
    assert [r["outcome"] for r in records] == ["needs_more", "ready_for_review"]
    assert records[0]["research_id"] == records[1]["research_id"]
    extensions = [json.loads(m.content) for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "research_extend"]
    assert len(extensions) == int(exhaust_run)
    assert records[0]["budget_handoff"]["web_search"]["available"] == (0 if exhaust_run else app_config.subagents.research.max_searches - 6)
    if exhaust_run:
        assert extensions[0]["status"] == "granted" and extensions[0]["extra_calls"] == 1
        assert records[1]["budget"]["limits"]["web_search"] == app_config.subagents.research.max_searches == 6
    assert records[1]["budget"]["used"] == {"web_search": 7, "web_fetch": 1}
    assert records[1]["budget"]["reserved"] == {"web_search": 0, "web_fetch": 0}
    assert len(searches) == 7 and searches[-1][1] == "bing_cn"
    assert records[1]["claims"][0]["url"] == URL
    assert "PARENT_PRIVATE_HISTORY" not in str(worker.captured)
    reviews = [m for messages in parent.captured for m in messages if isinstance(m, HumanMessage) and m.name == "research_review_context"]
    assert len(reviews) == 1 and len([m for m in result["messages"] if isinstance(m, ToolMessage) and m.name == "research_review"]) == 1
    assert all(len(s["page_excerpt"]) <= 600 for p in json.loads(reviews[0].content.rsplit("\n", 1)[-1]) for s in p["sources"].values())
    assert worker.step == 10  # No model call after progress submission.


def test_provider_routes_bing_and_rejects_disabled_engine(monkeypatch):
    monkeypatch.setattr(providers.simple_web, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: SimpleNamespace(model_extra={"providers": ["bing_cn"]})))
    seen = []

    async def respond(request):
        seen.append(str(request.url))
        return httpx.Response(200, text=f'<li class="b_algo"><h2><a href="{URL}">官方通知</a></h2><p>适用范围</p></li>')

    client = httpx.AsyncClient
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond)))

    async def check():
        disabled = json.loads(await providers.web_search_tool.ainvoke({"query": "public", "engine": "exa"}))
        assert disabled["status"] == "rejected" and not seen
        result = json.loads(await providers.web_search_tool.ainvoke({"query": "public", "engine": "auto"}))
        assert result["provider"] == "bing_cn" and result["results"][0]["url"] == URL
        assert "www.bing.com/search" in seen[0] and "cc=cn" in seen[0]

    asyncio.run(check())


@pytest.mark.parametrize("body", ["<html>captcha</html>", "<html>unrecognized navigation</html>"])
def test_bing_challenge_is_failure_not_empty_evidence(monkeypatch, body):
    monkeypatch.setattr(providers.simple_web, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    client = httpx.AsyncClient
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(lambda request: httpx.Response(200, text=body))))
    result = json.loads(asyncio.run(providers.web_search_tool.ainvoke({"query": "public", "engine": "bing_cn"})))
    assert result["status"] == "failed"


@pytest.mark.parametrize("target", ["http://127.0.0.1/private", "https://evil.example/search", "https://www.bing.com/login"])
def test_bing_redirect_never_leaves_public_search_endpoints(monkeypatch, target):
    monkeypatch.setattr(providers.simple_web, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    calls = []

    def respond(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": target})

    client = httpx.AsyncClient
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond)))
    result = json.loads(asyncio.run(providers.web_search_tool.ainvoke({"query": "public", "engine": "bing_cn"})))
    assert result["error"] == "bing_search_redirect_rejected"
    assert len(calls) == 1


def test_bing_official_redirect_and_encoded_result_are_resolved(monkeypatch):
    import base64

    monkeypatch.setattr(providers.simple_web, "get_app_config", lambda: SimpleNamespace(get_tool_config=lambda _: None))
    target = "https://cn.bing.com/search?q=public"
    encoded = "https://www.bing.com/ck/a?u=a1" + base64.urlsafe_b64encode(URL.encode()).decode().rstrip("=")

    def respond(request):
        if request.url.host == "www.bing.com":
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text=f'<li class="b_algo"><h2><a href="{encoded}">Official source</a></h2></li>')

    client = httpx.AsyncClient
    monkeypatch.setattr(providers.httpx, "AsyncClient", lambda **kwargs: client(transport=httpx.MockTransport(respond)))
    result = json.loads(asyncio.run(providers.web_search_tool.ainvoke({"query": "public", "engine": "bing_cn"})))
    assert result["status"] == "ok"
    assert result["results"][0]["url"] == URL


def test_deadline_and_unknown_token_usage_keep_final_answer_reserve():
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=4))
    assert run.model_attempt(lead=False)
    assert run.model_attempt(lead=False)
    assert not run.model_attempt(lead=False)
    assert run.model_attempt(lead=True)
    assert run.model_attempt(lead=True)
    assert not run.model_attempt(lead=True)
    run.record_usage(SimpleNamespace(result=[AIMessage(content="no metadata")]))
    assert run.snapshot()["unknown_usage_calls"] == 1
    run.deadline = 0
    current = batch(run)
    assert not any(current.grant.values())
    current.close()


def test_optional_reported_token_cutoff_stops_future_calls_and_research_grants():
    run = ResearchRun(ResearchBudgetConfig(max_reported_tokens=10))
    assert run.model_attempt(lead=False)
    run.record_usage(SimpleNamespace(result=[AIMessage(content="used", usage_metadata={"input_tokens": 6, "output_tokens": 4, "total_tokens": 10})]))
    assert run.snapshot()["reported_tokens"] == 10
    assert run.snapshot()["max_reported_tokens"] == 10
    assert not run.model_attempt(lead=True)
    current = batch(run)
    assert not any(current.grant.values())
    current.close()


def test_configured_token_cutoff_fails_closed_for_missing_usage_but_default_does_not():
    response = SimpleNamespace(result=[AIMessage(content="no usage")])
    limited = ResearchRun(ResearchBudgetConfig(max_reported_tokens=10))
    limited.record_usage(response)
    assert limited.snapshot()["unknown_usage_calls"] == 1
    assert not limited.model_attempt(lead=True)

    unlimited = ResearchRun(ResearchBudgetConfig())
    unlimited.record_usage(response)
    assert unlimited.snapshot()["max_reported_tokens"] is None
    assert unlimited.model_attempt(lead=True)


def test_partial_usage_metadata_does_not_bypass_configured_cutoff():
    run = ResearchRun(ResearchBudgetConfig(max_reported_tokens=20))
    run.record_usage(SimpleNamespace(result=[
        AIMessage(content="known", usage_metadata={"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}),
        AIMessage(content="unknown"),
    ]))
    assert run.snapshot()["reported_tokens"] == 5
    assert run.snapshot()["unknown_usage_calls"] == 1
    assert not run.model_attempt(lead=True)


def test_web_worker_failure_retains_partial_audit_and_releases_reservations(ndt, monkeypatch):
    search = StructuredTool.from_function(lambda query: {"status": "failed", "error": "TimeoutError", "results": []}, name="web_search", description="search")
    model = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "public"}, "id": "failed-search"}]),
            AIMessage(content="cannot finish", additional_kwargs={"safety_termination": {"reason": "blocked"}}),
        ]
    )
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=[search])
    result = asyncio.run(ndt.execute({"operation": "delegate_temporary", "role": "reader", "task": "public facts", "tools": ["web_search"]}))
    assert result["state"] == "failed"
    research = result["data"]["research"]
    assert research["outcome"] == "partial" and research["research_id"]
    assert research["audit"]["searches"][0]["status"] == "failed"
    assert research["budget"]["used"]["web_search"] == 1
    assert research["budget"]["reserved"] == {"web_search": 0, "web_fetch": 0}
    trace = asyncio.run(ndt.trace())
    assert trace[0]["references"]["research"]["research_id"] == research["research_id"]


def test_exhausted_request_does_not_launch_another_worker(ndt, monkeypatch):
    ledger = ResearchRun(ResearchBudgetConfig(max_searches=1))
    monkeypatch.setattr(experts, "ResearchRun", lambda _: ledger)
    search = StructuredTool.from_function(lambda query: {"status": "no_results", "results": []}, name="web_search", description="search")
    worker = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "public"}, "id": "only-search"}]),
            AIMessage(content="未取得可核验结果"),
        ]
    )
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, worker, integrations=[search])

    async def check():
        action = {"operation": "delegate_temporary", "role": "reader", "task": "public sources", "tools": ["web_search"]}
        first = await ndt.execute(action)
        second = await ndt.execute({**action, "research_id": first["data"]["research"]["research_id"]})
        assert second["state"] == "blocked"
        assert second["data"]["execution_status"] == "not_started"
        assert len(worker.captured) == 2
        assert ledger.used["web_search"] == 1 and ledger.reserved["web_search"] == 0

    asyncio.run(check())


def test_ndt_workers_receive_deep_mode_minimums(ndt, monkeypatch):
    from test_ndt_orchestration import config

    worker = CaptureModel(responses=[AIMessage(content="edited")])
    real_delegate(ndt, monkeypatch, worker)
    original = worker_runner.SubagentExecutor
    seen = []

    def capture(worker_config, *args, **kwargs):
        seen.append(worker_config)
        return original(worker_config, *args, **kwargs)

    monkeypatch.setattr(worker_runner, "SubagentExecutor", capture)
    cfg = config()
    cfg.subagents.max_turns = 8
    cfg.subagents.timeout_seconds = 10
    delegate = experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware, owner=ndt.owner, thread_id="deep-test", execution_mode="deep")
    result = asyncio.run(delegate("temporary", "edit", role="editor"))
    assert result["answer"] == "edited"
    assert seen[0].max_turns == 16 and seen[0].timeout_seconds == 600


def test_cancellation_waits_for_web_cleanup_and_returns_reserved_capacity(ndt, monkeypatch):
    entered, cleaned = threading.Event(), threading.Event()
    ledger = ResearchRun(ResearchBudgetConfig())
    monkeypatch.setattr(experts, "ResearchRun", lambda _: ledger)

    async def search(query: str):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.03)
            cleaned.set()

    tool = StructuredTool.from_function(coroutine=search, name="web_search", description="search")
    worker = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "public"}, "id": "slow"}])])
    delegate, _ = real_delegate(ndt, monkeypatch, worker, integrations=[tool])

    async def check():
        pending = asyncio.create_task(delegate("temporary", "public research", role="reader", tool_names=["web_search"]))
        async with asyncio.timeout(10):
            while not entered.is_set():
                await asyncio.sleep(0.01)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert cleaned.is_set()
        assert ledger.reserved == {"web_search": 0, "web_fetch": 0}
        assert ledger.used["web_search"] == 1
        assert not next(iter(ledger.tasks.values())).active

    asyncio.run(check())


def test_continuation_does_not_authorize_urls_from_worker_summary(ndt, monkeypatch):
    fetched = []
    rogue = "https://not-seen.example/page"
    search = StructuredTool.from_function(lambda query: {"status": "ok", "results": [{"url": URL}]}, name="web_search", description="search")

    def fetch(url: str):
        fetched.append(url)
        return {"status": "ok", "content": BODY}

    fetch_tool = StructuredTool.from_function(fetch, name="web_fetch", description="fetch")
    worker = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "public scope"}, "id": "first-search"}]),
            AIMessage(content="", tool_calls=[{"name": "research_progress", "args": {"outcome": "needs_more", "summary": "Possible page " + rogue, "gaps": ["scope"], "next_strategy": "Check a source"}, "id": "checkpoint"}]),
            AIMessage(content="", tool_calls=[{"name": "web_fetch", "args": {"url": rogue}, "id": "invented-url"}]),
            AIMessage(content="blocked URL"),
        ]
    )
    delegate, _ = real_delegate(ndt, monkeypatch, worker, integrations=[search, fetch_tool])

    async def check():
        kwargs = {"role": "reader", "tool_names": ["web_search", "web_fetch"]}
        first = await delegate("temporary", "Find a public source", **kwargs)
        second = await delegate("temporary", "Continue checking", research_id=first["research"]["research_id"], **kwargs)
        assert not fetched
        assert second["web_audit"]["fetches"][0]["status"] == "blocked"

    asyncio.run(check())
