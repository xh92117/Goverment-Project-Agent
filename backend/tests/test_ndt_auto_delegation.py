"""Explicit draft and lookup routing must not depend only on model obedience."""

import asyncio
import json
from types import SimpleNamespace

from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from pydantic import Field

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.experts import standalone_delegate_tool


PROMPT = "请编写一段面向内部员工的正式通知，提醒提交月度工作总结，并给出简短标题；不要使用外部资料。"
TOOL = StructuredTool.from_function(lambda action: action, name="ndt_action", description="NDT action")


def request(messages, tools=None):
    return ModelRequest(model=None, messages=messages, tools=[TOOL] if tools is None else tools)


def run(messages, answer, tools=None):
    captured = []

    async def handler(model_request):
        captured.append(model_request)
        return ModelResponse(result=[answer])

    result = asyncio.run(FormalDraftDelegationMiddleware().awrap_model_call(request(messages, tools), handler))
    return captured[0], result.result[-1]


def test_formal_draft_forces_delegation_and_blocks_direct_model_text():
    original = AIMessage(content="关于提交月度工作总结的通知：请于周五提交。", usage_metadata={"input_tokens": 7, "output_tokens": 8, "total_tokens": 15})
    routed, answer = run([HumanMessage(content=PROMPT)], original)
    assert routed.tool_choice == "ndt_action"
    assert [tool.name for tool in routed.tools] == ["ndt_action"]
    assert routed.model_settings["stream"] is False
    assert "周五" not in answer.content
    assert answer.additional_kwargs["delegation_delivery_gated"] is True
    assert answer.usage_metadata == original.usage_metadata


def test_valid_delegation_call_and_completed_receipt_allow_reviewed_delivery():
    call = {"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary", "role": "通知起草人", "task": "起草通知"}}, "id": "draft"}
    first = AIMessage(content="提前写出的通知正文", tool_calls=[call])
    routed, answer = run([HumanMessage(content=PROMPT)], first)
    assert routed.tool_choice == "ndt_action"
    assert answer.tool_calls[0]["args"] == call["args"]
    assert answer.content == ""

    receipt = ToolMessage(name="ndt_action", tool_call_id="draft", content=json.dumps({"state": "succeeded", "data": {"execution_status": "completed", "answer": "通知草稿", "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1"}}}))
    final = AIMessage(content="关于提交月度工作总结的通知：提交时间待确认。")
    routed, answer = run([HumanMessage(content=PROMPT), first, receipt], final)
    assert routed.tool_choice is None
    assert answer.content == final.content


def test_failed_or_unrelated_tool_cannot_unlock_direct_draft():
    call = {"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary", "role": "通知起草人", "task": "起草通知"}}, "id": "draft"}
    prior = AIMessage(content="", tool_calls=[call])
    failed = ToolMessage(name="ndt_action", tool_call_id="draft", content=json.dumps({"state": "failed", "data": {"execution_status": "failed"}}))
    routed, answer = run([HumanMessage(content=PROMPT), prior, failed], AIMessage(content="未经委派的通知正文"))
    assert "未经委派" not in answer.content
    assert routed.model_settings["stream"] is False
    unrelated = AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "project"}}, "id": "read"}])
    _, answer = run([HumanMessage(content=PROMPT)], unrelated)
    assert answer.tool_calls == []
    mixed = AIMessage(content="", tool_calls=[call, {"name": "ask_clarification", "args": {"question": "?"}, "id": "other"}])
    _, answer = run([HumanMessage(content=PROMPT)], mixed)
    assert answer.tool_calls == []


def test_simple_question_and_advice_request_keep_direct_path():
    for prompt in ("请用一句话解释工作清单是什么", "请解释如何编写正式通知"):
        direct = AIMessage(content="简短答复")
        routed, answer = run([HumanMessage(content=prompt)], direct)
        assert routed.tool_choice is None
        assert answer is direct


def test_explicit_lookup_requires_real_delegation_and_keeps_simple_scope():
    prompt = "请查询成都今天的天气如何"
    routed, answer = run([HumanMessage(content=prompt)], AIMessage(content="我没有实时来源，请自己搜索。"))
    assert routed.tool_choice == "ndt_action"
    assert "task 只包含原问题及必要核验" in routed.messages[-1].content
    assert "我没有实时来源" not in answer.content
    assert answer.additional_kwargs["delegation_delivery_gated"] is True

    call = {"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary", "role": "公开天气查询", "task": "查成都今日天气", "tools": ["web_search", "web_fetch"]}}, "id": "weather"}
    routed, answer = run([HumanMessage(content=prompt)], AIMessage(content="未经核验的天气", tool_calls=[call]))
    assert routed.tool_choice == "ndt_action"
    assert answer.tool_calls[0]["args"] == call["args"]
    assert answer.content == ""

    receipt = ToolMessage(name="ndt_action", tool_call_id="weather", content=json.dumps({"state": "succeeded", "data": {"execution_status": "completed", "answer": "今日天气", "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1"}}}))
    final = AIMessage(content="成都今天晴转阴，21～28°C。来源：公开天气网页。")
    routed, answer = run([HumanMessage(content=prompt), AIMessage(content="", tool_calls=[call]), receipt], final)
    assert routed.tool_choice is None
    assert answer.content == final.content


def test_first_turn_web_lookup_uses_original_question_as_research_scope():
    observed = []

    async def delegate(expert, task, **kwargs):
        observed.append((expert, task, kwargs))
        return {"execution_status": "completed", "answer": "source checked"}

    tool = standalone_delegate_tool(delegate)
    original = HumanMessage(content="请查询成都今天的天气如何")
    runtime = SimpleNamespace(state={"messages": [original, AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary"}}, "id": "call"}])]})
    action = {"operation": "delegate_temporary", "role": "weather reader", "task": "查询天气、空气质量和逐小时降水", "tools": ["web_search", "web_fetch"]}
    result = asyncio.run(tool.coroutine(action=action, runtime=runtime))
    assert result["state"] == "succeeded"
    assert observed[0][1] == original.content

    # An explicit multi-part research goal and a later conversation turn retain
    # their delegated scope; only the first web-only implicit goal is narrowed.
    observed.clear()
    action["research_goals"] = ["天气", "空气质量"]
    asyncio.run(tool.coroutine(action=action, runtime=runtime))
    assert observed[0][1] == action["task"]
    observed.clear()
    action.pop("research_goals")
    runtime.state["messages"].insert(0, HumanMessage(content="之前的问题"))
    asyncio.run(tool.coroutine(action=action, runtime=runtime))
    assert observed[0][1] == action["task"]


def test_missing_delegation_tool_fails_closed():
    routed, answer = run([HumanMessage(content=PROMPT)], AIMessage(content="虚构通知正文"), tools=[])
    assert routed.tool_choice is None
    assert routed.model_settings["stream"] is False
    assert "虚构" not in answer.content


def test_compiled_agent_executes_delegation_before_formal_delivery():
    class ScriptedModel(FakeMessagesListChatModel):
        choices: list = Field(default_factory=list)

        def bind_tools(self, tools, **kwargs):
            self.choices.append(kwargs.get("tool_choice"))
            return self

    model = ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary"}}, "id": "draft"}]),
        AIMessage(content="已复核：提交时间待确认。"),
    ])
    tool = StructuredTool.from_function(
        lambda action: json.dumps({"state": "succeeded", "data": {"execution_status": "completed", "answer": "通知草稿", "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1"}}}),
        name="ndt_action", description="NDT action",
    )
    graph = create_agent(model, tools=[tool], middleware=[FormalDraftDelegationMiddleware()])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=PROMPT)]}))
    assert model.choices == ["ndt_action", None]
    assert result["messages"][-1].content == "已复核：提交时间待确认。"
    assert any(isinstance(message, ToolMessage) for message in result["messages"])


def test_query_plan_can_review_research_then_resume_before_delivery():
    from app.ndt.research import ResearchMiddleware, ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    research_run = ResearchRun(ResearchBudgetConfig())
    batch = research_run.begin(research_id=None, binding=("owner", "task"), goals=["政策适用范围"],
                               assignment="查询政策", limits={"web_fetch": 1})
    body = "该政策适用于本地区公开检测业务。"
    evidence_id = batch.source("https://example.com/policy", body)

    async def plan(action: dict):
        if action.get("resume_plan_id"):
            assert batch.task.review is not None
            return {"state": "succeeded", "data": {"status": "completed"}}
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": body,
                                            "claims": [{"goal_id": "g1", "evidence_id": evidence_id, "quote": body}]})
        batch.close()
        return {"state": "blocked", "data": {"status": "review_required"}}

    review = {"reviews": [{"research_id": batch.task.research_id, "batch": 1, "decisions": [{
        "claim_index": 0, "verdict": "supported", "statement": body, "source_kind": "document",
        "support_level": "body", "reason": "原文直接说明适用范围。",
    }]}]}

    class ScriptedModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    model = ScriptedModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "plan", "args": {"action": {"operation": "plan"}}}]),
        AIMessage(content="不得提前交付", tool_calls=[{"name": "research_review", "id": "review", "args": review}]),
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "resume", "args": {"action": {"operation": "plan", "resume_plan_id": "saved"}}}]),
        AIMessage(content=body + " https://example.com/policy"),
    ])
    tool = StructuredTool.from_function(coroutine=plan, name="ndt_action", description="Execute or resume plan")
    graph = create_agent(model, tools=[tool], middleware=[ResearchMiddleware(research_run, lead=True), FormalDraftDelegationMiddleware()])
    try:
        result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="请查询最新政策适用范围")]}))
        assert result["messages"][-1].text == body + " https://example.com/policy"
        assert not research_run.pending_reviews()
        review_message = next(message for message in result["messages"] if isinstance(message, AIMessage)
                              and any(call["name"] == "research_review" for call in message.tool_calls))
        assert review_message.content == ""
        assert any(isinstance(message, ToolMessage) and message.tool_call_id == "resume" for message in result["messages"])
    finally:
        batch.close()


def test_query_can_ask_for_missing_city_without_delegating_or_answering():
    from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
    from deerflow.tools.builtins import ask_clarification_tool

    class ScriptedModel(FakeMessagesListChatModel):
        bound_names: list = Field(default_factory=list)
        choices: list = Field(default_factory=list)

        def bind_tools(self, tools, **kwargs):
            self.bound_names = [tool.name for tool in tools]
            self.choices.append(kwargs.get("tool_choice"))
            return self

    model = ScriptedModel(responses=[AIMessage(content="未经核验的天气", tool_calls=[{
        "name": "ask_clarification", "id": "city", "args": {"question": "请提供需要查询的城市。", "clarification_type": "missing_info"},
    }])])
    graph = create_agent(model, tools=[TOOL, ask_clarification_tool],
                         middleware=[FormalDraftDelegationMiddleware(), ClarificationMiddleware()])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="请查询今天的天气")]}))
    assert model.bound_names == ["ndt_action", "ask_clarification"]
    assert model.choices and set(model.choices) == {"required"}
    assert "请提供需要查询的城市" in result["messages"][-1].text
    assert "未经核验" not in result["messages"][-1].text
    assert not any(isinstance(message, ToolMessage) and message.name == "ndt_action" for message in result["messages"])


def test_unbound_control_tools_cannot_bypass_query_gate():
    for name in ("ask_clarification", "research_review"):
        _, answer = run([HumanMessage(content="请查询今天的天气")], AIMessage(content="提前交付", tool_calls=[{
            "name": name, "id": "unbound", "args": {},
        }]))
        assert answer.tool_calls == []
        assert answer.additional_kwargs["delegation_delivery_gated"]
