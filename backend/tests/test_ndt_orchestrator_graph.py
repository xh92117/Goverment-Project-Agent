"""Exercise the real model/ToolNode boundary with offline lead and worker replies."""

import asyncio

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGenerationChunk
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.runtime import Runtime
from pydantic import Field, ValidationError
from test_ndt_auto_delegation import text_worker
from test_ndt_final_delivery import execute
from test_ndt_review_20260917 import CaptureModel

from app.ndt.orchestrator.bridge import OrchestrationBridge
from app.ndt.orchestrator.graph import admission_graph, build_ndt_orchestrator
from app.ndt.orchestrator.history import adapt_legacy_turn_state, recover_turn
from app.ndt.orchestrator.protocols import FinalDeliveryVerdict, IntakeRouteDecision
from app.ndt.orchestrator.state import NdtOrchestratorState, ReceiptIndex
from deerflow.runtime.runs.worker import _delivery_tail, _guard_research_stream_chunk
from deerflow.runtime.serialization import serialize_channel_values, serialize_lc_object
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge
from deerflow.tools.builtins import ask_clarification_tool


def route_request(question, need="self_contained", *, answer="", call_id="intake"):
    goal = {"role": "outcome", "outcome_basis": "回答用户提出的独立问题", "task": question,
            "need": need, "output": "answer", "operation": "read"}
    return AIMessage(content="", tool_calls=[{"name": "route_request", "id": call_id, "args": {
        "mode": "direct_answer" if answer else "delegate", "goals": [goal], "answer": answer}}])


def submit_delivery(kind, answer, *sources):
    return AIMessage(content="", tool_calls=[{"name": "submit_delivery", "id": "final",
        "args": {"kind": kind, "answer": answer, "source_call_ids": list(sources)}}])


class Lead(CaptureModel):
    bindings: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self.bindings.append([tool.name for tool in tools])
        return super().bind_tools(tools, **kwargs)


def build(responses, seen, *, project=False, **options):
    model = Lead(responses=responses)
    graph = build_ndt_orchestrator(create_agent, model=model, tools=[text_worker("有依据的答案", seen), ask_clarification_tool],
                                   middleware=[OrchestrationBridge(project_intake=project)], **options)
    return model, graph


def test_graph_has_distinct_routing_and_delivery_contracts():
    assert set(admission_graph().nodes) >= {"intake", "direct_answer", "clarify", "dispatch", "review", "delivery", "done"}
    assert "routes" not in FinalDeliveryVerdict.model_fields
    with pytest.raises(ValidationError):
        FinalDeliveryVerdict.model_validate({"kind": "route"})
    with pytest.raises(ValidationError):
        IntakeRouteDecision.model_validate({"kind": "professional", "source_call_ids": ["claimed"]})


@pytest.mark.parametrize("project", [False, True])
def test_one_call_direct_answer_has_no_tool_roundtrip_or_private_state_in_public_events(monkeypatch, project):
    monkeypatch.setattr("app.ndt.orchestrator.state.ReceiptIndex", lambda: pytest.fail("no worker receipts on intake"))
    question, answer = "什么是会议纪要？", "会议纪要记录讨论和决定。" * 60
    seen = []
    model, graph = build([route_request(question, answer=answer)], seen, project=project)
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question, id="turn-a")]}))
    assert model.bindings == [["route_request"]] and not seen
    assert result["ndt_stage"] == "done" and result["ndt_turn_id"] == "turn-a"
    final = result["messages"][-1]
    assert final.text == answer and final.additional_kwargs["ndt_delivery"]["source_call_ids"] == []
    assert set(final.additional_kwargs) == {"ndt_delivery"}
    assert not any(key.startswith("ndt_") for key in serialize_channel_values(result))
    assert not any(key.startswith("ndt_") for key in serialize_lc_object(result))
    assert _delivery_tail((final, {}), {}) == (final, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("unsafe", [False, True])
async def test_real_stream_reaches_gateway_before_provider_finishes(monkeypatch, unsafe):
    question = "如何组织会议？"
    route = route_request(question)
    route.tool_calls[0]["args"]["mode"] = "direct_answer"
    events, observed = [], []
    publish = MemoryStreamBridge.publish

    async def record(self, run_id, event, data):
        if event == "messages" and data[0].get("type") in {"ai", "AIMessageChunk"}:
            events.append(data[0])
        await publish(self, run_id, event, data)

    monkeypatch.setattr(MemoryStreamBridge, "publish", record)

    class Provider(Lead):
        def bind_tools(self, tools, **kwargs):
            self.bindings.append([t.name for t in tools])
            return self.bind(stream=False)

        async def _astream(self, messages, **kwargs):
            for text in ("先明确", "会议目标。", "再确定参会人。"):
                if text.startswith("再"):
                    observed.append("".join(event["content"] for event in events))
                yield ChatGenerationChunk(message=AIMessageChunk(content=text))
            if unsafe:
                for text in ("已成", "功保存报告。"):
                    yield ChatGenerationChunk(message=AIMessageChunk(content=text))

    model = Provider(responses=[route])
    graph = build_ndt_orchestrator(create_agent, model=model, tools=[ask_clarification_tool], middleware=[OrchestrationBridge()])
    status, _ = await execute(graph, messages=[HumanMessage(content=question)], modes=["messages"])
    assert observed == ["先明确会议目标。"]
    assert model.bindings == [["route_request"]]
    assert len({event["id"] for event in events}) == 1
    assert "保存报告" not in str(events) and "route_request" not in str(events)
    if unsafe:
        assert not any(m.get("additional_kwargs", {}).get("ndt_delivery") for m in events)
    else:
        assert status.status.value == "success", status.error
        assert "".join(m["content"] for m in events) == "先明确会议目标。再确定参会人。"
        assert sum("ndt_delivery" in m["additional_kwargs"] for m in events) == 1


@pytest.mark.parametrize("question, answer", [
    ("什么是项目管理？", "项目管理就是围绕目标协调时间、人员和资源。"),
    ("请解释文件夹和目录的区别", "文件夹是目录的一种图形化表示。"),
    ("请解释什么叫标准差", "标准差描述数据的离散程度。"),
])
def test_direct_answer_does_not_treat_a_noun_as_an_operation(question, answer):
    model, graph = build([route_request(question, answer=answer)], [])
    state = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question)]}))
    assert state["messages"][-1].text == answer
    assert len(model.captured) == 1 and not state["ndt_retry_counts"]


@pytest.mark.parametrize("question", [
    "检测报告合格吗？", "帮我发布项目结果", "读取附件文件", "请查阅标准原文",
    "查询今天的天气", "请检查这个项目的原始数据", "请替我上传材料", "请核实 GB/T 11345 的适用范围",
    "这个构件检测是否合格？", "请分析基桩检测数据",
])
def test_no_direct_answer_for_work_requiring_a_receipt(question):
    seen = []
    model, graph = build([route_request(question, answer="未经核验的结论")], seen)
    state = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question, id="t")]}))
    assert not seen and len(model.captured) == 2 and state["ndt_retry_counts"] == {"intake": 1}
    assert state["messages"][-1].additional_kwargs["ndt_delivery_failed"]
    assert "未经核验" not in str(state["messages"])


def test_persisted_dispatch_pause_resume_and_verified_delivery():
    seen = []
    question = "整理一句会议纪要"
    model, graph = build([route_request(question), submit_delivery("general", "有依据的答案", "intake")],
                         seen, checkpointer=InMemorySaver(), interrupt_before=["tools"])
    config = {"configurable": {"thread_id": "persisted-proposal"}}

    async def run():
        paused = await graph.ainvoke({"messages": [HumanMessage(content=question, id="turn")]}, config)
        assert not seen and paused["ndt_stage"] == "dispatch"
        assert paused["ndt_goals"][0]["id"] == "g1"
        assert "ndt_goal_progress" not in paused["messages"][-1].additional_kwargs
        return await graph.ainvoke(None, config)

    state = asyncio.run(run())
    assert len(seen) == 1 and state["messages"][-1].text == "有依据的答案"
    assert state["ndt_branch_outcomes"]["g1"]["receipt_ids"] == ["intake"]
    assert state["ndt_stage"] == "done" and not state["ndt_continue"]
    assert model.bindings[0] == ["route_request"] and "submit_delivery" in model.bindings[-1]
    assert "route_request" not in model.bindings[-1]
    assert len([m for m in state["messages"] if isinstance(m, ToolMessage)]) == 1


def test_clarification_stops_before_work_and_does_not_leak_route_fields():
    question = "请补充要整理的主题"
    clarification = AIMessage(content="", tool_calls=[{"name": "route_request", "id": "ask",
        "args": {"mode": "clarify", "question": question}}])
    seen = []
    model, graph = build([clarification], seen, interrupt_before=["tools"])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="整理一下")]}))
    assert not seen and len(model.captured) == 1 and result["ndt_stage"] == "clarify"
    assert result["messages"][-1].tool_calls[0]["args"]["question"] == question


def test_histories_are_turn_scoped_and_explicit_state_wins():
    old = AIMessage(content="", additional_kwargs={"ndt_intake_retry": True, "ndt_goal_progress": {"turn": "old", "goals": []}})
    assert adapt_legacy_turn_state([old], "old")["ndt_retry_counts"] == {"intake": 1}
    assert "ndt_progress" not in adapt_legacy_turn_state([old], "new")
    new = {"ndt_turn_id": "new", "ndt_retry_counts": {}}
    assert recover_turn(new, [old], "new") == new
    assert not recover_turn(new, [], "next")["ndt_retry_counts"]


def test_unvalidated_chunks_and_forged_state_do_not_pass():
    from fastapi import HTTPException

    from app.gateway.services import normalize_input

    guard = {"suppress": True, "redact_response": True, "message_ids": set()}
    raw = AIMessageChunk(content="unverified", additional_kwargs={"ndt_delivery": {"kind": "general"}})
    assert _guard_research_stream_chunk("messages", (raw, {}), guard) is None
    for key in NdtOrchestratorState.__annotations__:
        if key.startswith("ndt_"):
            with pytest.raises(HTTPException):
                normalize_input({"messages": [{"role": "user", "content": "hi"}], key: True})


def test_provider_cannot_set_retry_or_publish_control_fields():
    question = "什么是纪要？"
    guarded = {"suppress": False, "message_ids": set()}
    request = ModelRequest(model=None, messages=[HumanMessage(content=question, id="turn")],
                           runtime=Runtime(context={"__research_stream_guard": guarded}))

    async def handler(req):
        assert req.model_settings["stream"] is False
        reply = route_request(question, answer="记录讨论要点。")
        reply.additional_kwargs.update(ndt_intake_retry=True, ndt_continue=True, ndt_goal_progress={"turn": "turn"})
        return ModelResponse(result=[reply])

    result = asyncio.run(OrchestrationBridge().awrap_model_call(request, handler))
    assert set(result.model_response.result[-1].additional_kwargs) == {"ndt_delivery"}
    assert not result.command.update["ndt_continue"] and not result.command.update["ndt_retry_counts"]


@pytest.mark.asyncio
async def test_validated_v1_contract_is_bound_before_direct_delivery_and_survives_restart(tmp_path):
    from test_ndt_task_contract import controller

    from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
    from app.ndt.orchestrator.protocols import SUBMIT_TOOL

    question = "请介绍什么是会议纪要"
    engine, store, control, human = await controller(tmp_path, question)
    try:
        admission = ApprovalMiddleware(control, delivery_tool=SUBMIT_TOOL)
        lead = Lead(responses=[route_request(question, answer="会议纪要记录会议决定。")])
        graph = build_ndt_orchestrator(create_agent, model=lead, tools=[ask_clarification_tool],
            middleware=[admission, OrchestrationBridge(approval_middleware=admission)])
        state = await graph.ainvoke({"messages": [human]}, config={"configurable": {"thread_id": store.thread_id}})
        assert state["messages"][-1].text == "会议纪要记录会议决定。"
        assert control.task_contract["state"] == "ready" and control.task_contract["version"] == 1
        assert state["ndt_contract_id"] == control.task_contract["contract_id"]
        snapshot = await store.snapshot()
        restored = ApprovalRuntime(store, config=control.config, app_config=control.app_config,
            saved=snapshot["runtime"], principal_check=control.principal_check)
        assert restored.task_contract == control.task_contract
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("calls", [1, 2])
async def test_direct_answer_reserves_each_call_and_obeys_phase_limit(tmp_path, calls):
    from test_ndt_task_contract import controller

    from app.ndt.approvals import ApprovalMiddleware
    from app.ndt.orchestrator.protocols import SUBMIT_TOOL

    question, answer = "请解释会议纪要", "会议纪要记录讨论和决定。"
    engine, store, control, human = await controller(tmp_path, question)
    try:
        admission = ApprovalMiddleware(control, delivery_tool=SUBMIT_TOOL)
        control.app_config.subagents.approvals.max_model_calls_per_phase = calls
        route = route_request(question, answer=answer)
        if calls == 2:
            route.tool_calls[0]["args"]["answer"] = ""
        model = Lead(responses=[route, AIMessage(content=answer)])
        graph = build_ndt_orchestrator(create_agent, model=model, tools=[ask_clarification_tool],
            middleware=[admission, OrchestrationBridge(approval_middleware=admission)])
        async def publish(*_):
            pass
        state = await graph.ainvoke({"messages": [human]}, config={"configurable": {"thread_id": store.thread_id}},
            context={"__research_stream_guard": {"suppress": False, "message_ids": set(), "publish_text": publish}})
        assert len(model.captured) == admission.phase_info()["model_calls"] == calls
        assert ("留空 answer" in model.captured[0][-1].text) == (calls == 2)
        assert state["messages"][-1].text == answer
        assert state["ndt_stage"] == "done" and not state["ndt_continue"]
        assert control.task_contract["state"] == "ready"
    finally:
        await engine.dispose()


def test_plan_recency_must_describe_the_plan():
    from app.ndt.delivery_goals import UserGoal, takeover_reference

    def selection(text):
        return takeover_reference([UserGoal("g1", text)], "0" * 32)

    assert selection("继续之前的计划，然后提供最新进展。") == ("g1", "unique")
    assert selection("请核对最新进展，继续原计划。") == ("g1", "unique")
    assert selection("继续最近的计划。") == ("g1", "latest")
    assert selection("Continue the latest plan.") == ("g1", "latest")


@pytest.mark.asyncio
async def test_resume_between_routing_and_answer_does_not_repeat_intake():
    async def publish(*_):
        pytest.fail("a route or an internal draft was published")

    question = "请介绍会议纪要"
    route = route_request(question, answer="placeholder")
    route.tool_calls[0]["args"]["answer"] = ""
    config = {"configurable": {"thread_id": "direct-restart"}}
    checkpoint = InMemorySaver()
    seen = []
    first, graph = build([route], seen, checkpointer=checkpoint, interrupt_after=["model"])
    pause = await graph.ainvoke({"messages": [HumanMessage(content=question, id="turn")]}, config,
        context={"__research_stream_guard": {"suppress": False, "message_ids": set(), "publish_text": publish}})
    assert pause["ndt_stage"] == "direct_answer" and pause["ndt_continue"]
    assert pause["ndt_progress"] == {"turn": "turn"}
    assert first.bindings == [["route_request"]] and not pause["messages"][-1].text
    # A reconnect may ask only for the finished reply.
    second, resumed = build([AIMessage(content="会议纪要记录讨论和决定。")], seen, checkpointer=checkpoint)
    state = await resumed.ainvoke(None, config)
    assert not second.bindings and len(second.captured) == 1 and not seen
    assert state["ndt_stage"] == "done" and not state["ndt_continue"]
    assert state["messages"][-1].text == "会议纪要记录讨论和决定。"
    assert sum("ndt_delivery" in m.additional_kwargs for m in state["messages"]) == 1


def test_structured_submission_never_streams_unverified_tool_arguments():
    question = "写一段会议纪要"
    seen, sent = [], []

    class Recorder(Lead):
        def bind_tools(self, tools, **kwargs):
            sent.append(([t.name for t in tools], kwargs.get("stream")))
            return super().bind_tools(tools, **kwargs)

    model = Recorder(responses=[route_request(question), submit_delivery("general", "有依据的答案", "intake")])
    graph = build_ndt_orchestrator(create_agent, model=model, tools=[text_worker("有依据的答案", seen)],
                                   middleware=[OrchestrationBridge()])
    guard = {"suppress": False, "message_ids": set()}
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question)]}, context={"__research_stream_guard": guard}))
    assert result["messages"][-1].text == "有依据的答案" and guard["suppress"]
    assert sent == [(["route_request"], False), (["submit_delivery"], False)]
    assert result["ndt_dispatches"]["intake"]["scope"]
    assert all("ndt_dispatch_scope" not in m.additional_kwargs for m in result["messages"])


def test_invalid_dispatch_is_bounded_and_never_runs_an_unregistered_tool():
    question = "请核对业务信息"
    forged = AIMessage(content="", tool_calls=[{"id": "forged", "name": "ndt_action", "args": {
        "action": {"operation": "delegate_temporary", "task": question, "user_goal_ids": ["g9"], "role": "reader"}}}])
    seen = []
    model, graph = build([route_request(question, need="expert"), forged, forged], seen)
    state = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question)]}, config={"recursion_limit": 30}))
    assert not seen and state["ndt_stage"] == "done"
    assert len(model.captured) == 3 and state["ndt_retry_counts"] == {"dispatch": 1}
    assert not state["messages"][-1].tool_calls


def test_review_queue_retains_priority_and_serves_one_tool():
    from types import SimpleNamespace

    from app.ndt.kb.handoff import pending_knowledge_pages
    from app.ndt.orchestrator.review import pending_reviews

    ctx = SimpleNamespace(
        request=SimpleNamespace(tool_choice="read_knowledge_handoff", tools=[SimpleNamespace(name="ndt_action")]),
        lead=SimpleNamespace(research_run=SimpleNamespace(pending_reviews=lambda: ["pending"]),
                             plan_tool=SimpleNamespace(name="submit_plan_review")),
        receipts=ReceiptIndex(plan_reviews={"plan": {}}, report_goal_calls={"g1": ["call"]}),
        ask_first=False, review_retry=None, lookup_review=False, report_delivery={"status": "passed"})
    queue = pending_reviews(ctx)
    assert [item["kind"] for item in queue] == ["knowledge_handoff", "research_review", "plan_semantic_review", "report_review"]
    calls = [{"name": "ndt_action", "id": "a", "args": {"action": {"operation": "delegate"}}},
             {"name": "read_knowledge_handoff", "id": "b", "args": {}}]
    messages = [HumanMessage(content="核对资料"), AIMessage(content="", tool_calls=calls),
                ToolMessage(name="ndt_action", tool_call_id="a", content='{"data":{"knowledge_evidence":{"schema_version":"ndt-knowledge-handoff-v2","handoff_id":"h","manifest_sha256":"s","page_count":1,"status":"paged"}}}')]
    assert pending_knowledge_pages(messages)
    messages.append(ToolMessage(name="read_knowledge_handoff", tool_call_id="b", content='{"handoff_id":"h","manifest_sha256":"s","page":0}'))
    assert not pending_knowledge_pages(messages)
