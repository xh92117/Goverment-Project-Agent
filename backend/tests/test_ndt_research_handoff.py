"""Offline recovery checks, including replay of the captured real-model failures."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from test_ndt_adaptive_research import BODY, URL, ReviewingCaptureModel, batch
from test_ndt_orchestration import config
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent
from app.ndt.research import ResearchMiddleware, ResearchRun
from app.ndt.roles import COMMON_POLICY
from deerflow.config.agents_config import AgentConfig
from deerflow.config.subagents_config import ResearchBudgetConfig


def test_rejected_claims_keep_valid_excerpts_and_optional_work_does_not_block():
    run = ResearchRun(ResearchBudgetConfig())
    current = batch(run)
    evidence_id = current.source(URL, BODY)
    valid = {"goal_id": "g1", "evidence_id": evidence_id, "quote": BODY[:30]}

    async def check():
        tool = current.progress_tool()
        rejected = await tool.ainvoke({"outcome": "complete", "summary": "scope", "claims": [valid, {**valid, "quote": "这是拼接且正文并不存在的一段引用。"}]})
        assert rejected["invalid_claims"] == [{"index": 1, "goal_id": "g1", "evidence_id": evidence_id, "reason": "non_contiguous_excerpt"}]
        partial = current.result("interrupted")
        assert partial["outcome"] == "partial" and partial["claims"][0]["quote"] == valid["quote"]
        assert partial["source_handoff"]["status"] == "unreviewed"
        required = await tool.ainvoke({"outcome": "complete", "summary": "scope", "gaps": ["required date"]})
        assert required["status"] == "rejected" and required["required_gaps"] == ["required date"]
        accepted = await tool.ainvoke({"outcome": "complete", "summary": "scope", "optional_followups": ["obtain licensed full text"]})
        assert accepted["status"] == "recorded"
        assert current.report["outcome"] == "ready_for_review"
        assert current.report["optional_followups"] == ["obtain licensed full text"]

    asyncio.run(check())


def test_unsubmitted_sources_are_bounded_and_never_become_accepted_claims():
    run = ResearchRun(ResearchBudgetConfig())
    current = batch(run)
    for index in range(7):
        current.source(f"{URL}/{index}", f"source {index} " + BODY * 30)
    result = current.result("worker timed out")
    handoff = result["source_handoff"]
    assert result["outcome"] == "partial" and not result["claims"]
    assert len(handoff["sources"]) == 4 and handoff["omitted_source_count"] == 3
    assert all(len(source["excerpt"]) == 1600 and source["truncated"] for source in handoff["sources"])
    assert handoff["sources"][0]["url"].endswith("/3")
    assert run.missing_source_links("No confirmed findings") == []


def test_explicit_empty_claims_withdraws_the_retained_subset():
    current = batch(ResearchRun(ResearchBudgetConfig()))
    evidence_id = current.source(URL, BODY)

    async def check():
        tool = current.progress_tool()
        await tool.ainvoke({"outcome": "complete", "summary": "scope", "claims": [{"goal_id": "g1", "evidence_id": evidence_id, "quote": BODY[:30]}], "gaps": ["required check"]})
        assert current.result("interrupted")["claims"]
        rejected = await tool.ainvoke({"outcome": "complete", "summary": "withdraw quotes", "claims": []})
        assert rejected["missing_goal_ids"] == ["g1"] and not rejected["retained_claims"]
        assert not current.result("interrupted")["claims"]

    asyncio.run(check())


@pytest.mark.parametrize("policy", ["adaptive", "large_batch"])
def test_captured_standard_report_can_complete_without_repeating_valid_quotes(policy):
    row = captured("ut-old", policy)
    run, current = restore(row)
    reports = [call["args"] for message in row["model_responses"] for call in message["data"].get("tool_calls", []) if call["name"] == "research_progress"]

    async def check():
        tool = current.progress_tool()
        first = await tool.ainvoke(reports[0])
        assert first["status"] == "rejected" and first["invalid_claims"]
        second = await tool.ainvoke(reports[1])
        assert second["status"] == "rejected" and second["required_gaps"]
        final = await tool.ainvoke({"outcome": "complete", "summary": reports[1]["summary"], "optional_followups": reports[1]["gaps"]})
        assert final["status"] == "recorded"
        assert run.missing_source_links(row["answer"])

    asyncio.run(check())


@pytest.mark.parametrize("policy", ["adaptive", "large_batch"])
def test_captured_budget_stop_returns_read_page_identity_without_inventing_feedback(policy):
    row = captured("consultation-stop", policy)
    _, current = restore(row)
    result = current.result("model budget exhausted before checkpoint")
    assert not result["claims"] and result["outcome"] == "partial"
    sources = result["source_handoff"]["sources"]
    assert any("2025年07月25日" in source["excerpt"] for source in sources)
    assert any("关于发布" in source["excerpt"] for source in sources)
    assert all("jgfk/art/2025/art_4cbeb4c4f8c54652b65b984fbacd51f6" not in source["url"] for source in sources)


def captured(case_id, policy):
    path = Path(__file__).resolve().parents[2] / "test-results/ndt-web-agent-corrected-20260928.jsonl"
    if not path.exists():
        pytest.skip("Local real-model trace is not present; no live calls are substituted")
    return next(row for row in map(json.loads, path.read_text(encoding="utf-8").splitlines()) if row["case_id"] == case_id and row["policy"] == policy)


def restore(row):
    run = ResearchRun(ResearchBudgetConfig())
    current = batch(run)
    current.task.goals = row["research"][0]["research"]["goals"]
    for source in row["sources"][0]["evidence"].values():
        assert current.source(source["url"], source["content"]) == source["evidence_id"]
    return run, current


def test_handoff_blocks_new_tools_and_keeps_lead_reserve():
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=6))
    current = batch(run)
    middleware = ResearchMiddleware(run, batch=current)
    run.model_calls = 2
    original = ModelRequest(model=CaptureModel(responses=[]), messages=[HumanMessage(content="task")], tools=[current.progress_tool(), StructuredTool.from_function(lambda query: query, name="web_search", description="search")])
    seen = []

    async def handler(request):
        seen.append(request)
        return ModelResponse(result=[AIMessage(content="checkpoint")])

    async def check():
        await middleware.awrap_model_call(original, handler)
        assert [tool.name for tool in seen[0].tools] == ["research_progress"]
        assert seen[0].tool_choice == "research_progress"
        assert original.tools[-1].name == "web_search"
        assert current.take("web_search") == "checkpoint_required"
        executed = []

        async def tool_handler(request):
            executed.append(request)

        blocked = await middleware.awrap_tool_call(SimpleNamespace(tool_call={"name": "web_search", "id": "extra"}), tool_handler)
        assert blocked.status == "error" and not executed
        await middleware.awrap_model_call(original, handler)
        await middleware.awrap_model_call(original, handler)
        assert len(seen) == 2 and run.model_calls == 4
        assert run.model_attempt(lead=True) and run.model_attempt(lead=True)
        assert not run.model_attempt(lead=True)

    asyncio.run(check())


def test_time_reserve_switches_to_handoff_without_exhausting_call_budget():
    run = ResearchRun(ResearchBudgetConfig())
    current = batch(run)
    current.handoff_at = 0
    assert current.prepare_handoff()
    assert run.model_calls == 0 and current.take("web_fetch") == "checkpoint_required"


def test_lead_final_reserve_cannot_launch_another_worker():
    run = ResearchRun(ResearchBudgetConfig(max_model_calls=6))
    run.model_calls = 4
    middleware = ResearchMiddleware(run, lead=True)
    request = ModelRequest(model=CaptureModel(responses=[]), messages=[], tools=[StructuredTool.from_function(lambda: "delegated", name="ndt_action", description="delegate")])
    seen = []

    async def handler(value):
        seen.append(value)
        return ModelResponse(result=[AIMessage(content="final partial answer")])

    async def check():
        await middleware.awrap_model_call(request, handler)
        assert not seen[0].tools and middleware.lead_closing
        called = []

        async def tool_handler(value):
            called.append(value)

        blocked = await middleware.awrap_tool_call(SimpleNamespace(tool_call={"name": "ndt_action", "id": "renew"}), tool_handler)
        assert blocked.status == "error" and not called
        assert run.model_calls == 5

    asyncio.run(check())


def test_reported_token_cutoff_blocks_next_model_handler():
    run = ResearchRun(ResearchBudgetConfig(max_reported_tokens=10))
    run.tokens = 10
    middleware = ResearchMiddleware(run, lead=True)
    request = ModelRequest(model=CaptureModel(responses=[]), messages=[], tools=[])
    called = []

    async def handler(value):
        called.append(value)
        return ModelResponse(result=[AIMessage(content="should not run")])

    response = asyncio.run(middleware.awrap_model_call(request, handler))
    assert not called
    assert run.model_calls == 0
    assert "执行资源边界" in response.result[0].content


class HandoffWorker(CaptureModel):
    finish_early: bool = False

    def _generate(self, messages, *args, **kwargs):
        self.captured.append(list(messages))
        fetched = any(isinstance(m, ToolMessage) and m.name == "web_fetch" for m in messages)
        if self.bound_names == ["research_progress"] or (self.finish_early and fetched):
            source = json.loads(next(m.content for m in reversed(messages) if isinstance(m, ToolMessage) and m.name == "web_fetch"))
            name, arguments = (
                "research_progress",
                {"outcome": "complete", "summary": "已核对适用范围。", "claims": [{"goal_id": "g1", "evidence_id": source["evidence_id"], "quote": BODY[:30]}], "optional_followups": ["核对原任务之外的实施细节"]},
            )
        elif not any(isinstance(m, ToolMessage) for m in messages):
            name, arguments = "web_search", {"query": "scope"}
        else:
            name, arguments = "web_fetch", {"url": URL}
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": f"step-{len(self.captured)}"}]))])


@pytest.mark.parametrize("max_model_calls,finish_early", [(7, False), (40, True)])
def test_compiled_graph_hands_off_before_exhaustion_and_streams_citation_update(ndt, monkeypatch, max_model_calls, finish_early):
    selected = [
        StructuredTool.from_function(lambda query: {"status": "ok", "results": [{"url": URL}]}, name="web_search", description="search"),
        StructuredTool.from_function(lambda url: {"status": "ok", "content": BODY}, name="web_fetch", description="fetch"),
    ]
    worker = HandoffWorker(responses=[], finish_early=finish_early)
    _, executor = real_delegate(ndt, monkeypatch, worker, integrations=selected)
    parent = ReviewingCaptureModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"name": "ndt_action", "id": "delegate", "args": {"action": {"operation": "delegate_temporary", "role": "researcher", "task": "Check scope", "tools": ["web_search", "web_fetch"], "research_goals": ["scope"]}}}],
            ),
            AIMessage(content="", id="final-answer", tool_calls=[{"name": "ndt_delivery", "id": "delivery", "args": {
                "kind": "professional", "answer": "已确认适用范围。", "source_call_ids": ["delegate"]}}]),
        ]
    )
    ledger = ResearchRun(ResearchBudgetConfig(max_model_calls=max_model_calls))
    monkeypatch.setattr(agent, "ResearchRun", lambda _: ledger)
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: parent)
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kwargs: parent)
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: worker)
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "external_tools", lambda _: selected)
    graph = agent.make_ndt_agent({"context": {"project_id": "", "thread_id": "handoff-test", "ndt_web_search_enabled": True, "ndt_mode": "qa"}}, app_config=config())

    async def check():
        events = [event async for event in graph.astream({"messages": [HumanMessage(content="scope")]}, config={"recursion_limit": 100}, stream_mode=["messages", "updates", "values"])]
        state = [payload for mode, payload in events if mode == "values"][-1]
        final = state["messages"][-1]
        assert final.id == "final-answer" and final.content.startswith("该办法适用于本地区公开检测业务。")
        assert BODY[:30] in final.content and URL in final.content
        goal, = final.additional_kwargs["ndt_delivery"]["goals"]
        assert goal["status"] == "completed" and goal["source_call_ids"] == ["delegate"]
        assert any(mode == "updates" and URL in str(payload) and "ndt_delivery" in str(payload) and "completed" in str(payload)
                   for mode, payload in events)
        task = next(iter(ledger.tasks.values()))
        assert task.report["outcome"] == "ready_for_review"
        assert task.review["status"] == "model_reviewed"
        assert task.report["optional_followups"] == ["核对原任务之外的实施细节"]
        assert task.goals == {"g1": "scope"} and task.report["gaps"] == []
        payload = next(json.loads(m.content)["data"] for m in state["messages"] if isinstance(m, ToolMessage) and m.name == "ndt_action")
        assert payload["answer"] == payload["research"]["summary"] and "已核对适用范围。" not in payload["answer"]
        assert "other_work_unreviewed" not in payload
        assert ledger.used == {"web_search": 1, "web_fetch": 1}
        assert ledger.model_calls == 6 and ledger.reserved == {"web_search": 0, "web_fetch": 0}
        # Verify the shared scope instruction reaches both actual model paths;
        # the scripted model proves wiring/stopping, not live-model obedience.
        assert any(COMMON_POLICY in str(message.content) for message in parent.captured[0])
        assert any(COMMON_POLICY in str(message.content) for message in worker.captured[0])
        if finish_early:
            assert ledger.config.max_model_calls - ledger.model_calls == 34

    asyncio.run(check())


def test_explicit_comprehensive_goals_are_not_shortened_for_early_completion():
    run = ResearchRun(ResearchBudgetConfig())
    goals = ["适用范围", "实施日期", "完整适用条件"]
    current = run.begin(research_id=None, binding=("owner", "thread", "expert"), goals=goals,
                        assignment="全面核对适用范围、实施日期和完整适用条件", limits={"web_search": 10, "web_fetch": 12})
    evidence_id = current.source(URL, BODY)
    claims = [{"goal_id": goal_id, "evidence_id": evidence_id, "quote": BODY[:30]} for goal_id in current.task.goals]

    async def check():
        tool = current.progress_tool()
        incomplete = await tool.ainvoke({"outcome": "complete", "summary": "尚缺完整条件", "claims": claims[:2]})
        assert incomplete["status"] == "rejected" and incomplete["missing_goal_ids"] == ["g3"]
        completed = await tool.ainvoke({"outcome": "complete", "summary": "交付原范围供复核", "claims": claims,
                                       "optional_followups": ["研究原问题以外的历史背景"]})
        assert completed["status"] == "recorded"
        assert list(current.task.goals.values()) == goals
        assert current.report["outcome"] == "ready_for_review"
        assert current.take("web_search") == "checkpoint_submitted"

    asyncio.run(check())
    current.close()
    assert len(run.pending_reviews()[0]["claims"]) == len(goals)


def test_source_footer_only_uses_excerpt_backed_urls_and_is_idempotent():
    run = ResearchRun(ResearchBudgetConfig())
    current = batch(run)
    evidence_id = current.source(URL, BODY)
    current.source("https://noise.example/unverified", BODY + "noise")
    current.task.report = {"claims": [{"evidence_id": evidence_id}]}
    current.task.review = {"status": "model_reviewed", "decisions": [{"verdict": "supported", "evidence_id": evidence_id,
                                                                     "goal_id": "g1", "quote": BODY[:30],
                                                                     "statement": "已复核的有限结论", "url": URL}]}
    middleware = ResearchMiddleware(run, lead=True)
    recorded = []
    runtime = SimpleNamespace(context={"__run_journal": SimpleNamespace(record_assistant_message=lambda content, **kwargs: recorded.append((content, kwargs)))})

    async def check():
        original = AIMessage(content="结论", id="final", usage_metadata={"input_tokens": 2, "output_tokens": 1, "total_tokens": 3})
        result = await middleware.aafter_agent({"messages": [original]}, runtime)
        message = result["messages"][0]
        assert message.id == original.id and message.usage_metadata == original.usage_metadata
        assert URL in message.content and "noise.example" not in message.content
        assert recorded[0][1] == {"caller": "middleware:research_sources", "append": True}
        assert await middleware.aafter_agent(result, runtime) is None
        assert await middleware.aafter_agent({"messages": [AIMessage(content=f"已有来源 [官网]({URL})")]}, runtime) is None
        assert await middleware.aafter_agent({"messages": [AIMessage(content="call", tool_calls=[{"name": "next", "args": {}, "id": "call"}])]}, runtime) is None
        assert await middleware.aafter_agent({"messages": [AIMessage(content="API failure", additional_kwargs={"deerflow_error_fallback": True})]}, runtime) is None
        blocks = await middleware.aafter_agent({"messages": [AIMessage(content=[{"type": "text", "text": "block answer"}])]}, runtime)
        assert URL in blocks["messages"][0].content[-1]["text"]
        assert ResearchRun(ResearchBudgetConfig()).missing_source_links("new run") == []

    asyncio.run(check())
