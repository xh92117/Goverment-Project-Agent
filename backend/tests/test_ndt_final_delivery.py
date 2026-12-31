"""Normal graph termination must not disguise missing NDT delivery."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver

from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.manager import RunManager
from deerflow.runtime.runs.schemas import RunStatus
from deerflow.runtime.runs.worker import RunContext, run_agent
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge
from deerflow.tools.builtins.clarification_tool import ask_clarification_tool


class LocalModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


async def execute(graph, *, messages=None, modes=None, controller=None, interrupt_before=None):
    manager, bridge, events = RunManager(), MemoryStreamBridge(), MemoryRunEventStore()
    record = await manager.create("delivery-thread", "ndt")
    await run_agent(bridge, manager, record,
        ctx=RunContext(checkpointer=InMemorySaver(), event_store=events, execution_controller=controller),
        agent_factory=lambda config: graph,
        graph_input={"messages": messages or [HumanMessage(content="处理本轮任务")]},
        config={"configurable": {"thread_id": record.thread_id}},
        stream_modes=modes, interrupt_before=interrupt_before)
    rows = await events.list_messages_by_run(record.thread_id, record.run_id, limit=200)
    traces = [row["content"] for row in rows if row["event_type"] == "execution.trace"]
    trace = traces[-1] if traces else {"entries": []}
    return record, trace


@pytest.mark.asyncio
async def test_direct_answer_is_charged_once_with_spare_model_budget(tmp_path):
    from test_ndt_orchestrator_graph import Lead, route_request
    from test_ndt_task_contract import controller

    from app.ndt.approvals import ApprovalMiddleware
    from app.ndt.orchestrator.graph import build_ndt_orchestrator
    from app.ndt.orchestrator.protocols import SUBMIT_TOOL
    from deerflow.agents.middlewares.token_usage_middleware import TokenUsageMiddleware

    question, answer = "什么是会议纪要？", "会议纪要记录会议的讨论和决定。"
    engine, _, control, human = await controller(tmp_path, question)
    try:
        admission = ApprovalMiddleware(control, delivery_tool=SUBMIT_TOOL)
        control.app_config.subagents.approvals.max_model_calls_per_phase = 3
        model = Lead(responses=[route_request(question, answer=answer)])
        graph = build_ndt_orchestrator(model=model, tools=[ask_clarification_tool],
            middleware=[admission, TokenUsageMiddleware()], approval_middleware=admission,
            checkpointer=InMemorySaver(), interrupt_after=["intake"])
        config = {"configurable": {"thread_id": control.store.thread_id}}
        paused = await graph.ainvoke({"messages": [human]}, config=config)
        assert paused["ndt_stage"] == "direct_answer" and paused["ndt_continue"]
        assert not paused["messages"][-1].text
        state = await graph.ainvoke(None, config=config)
        assert admission.phase_info()["model_calls"] == len(model.captured) == 1
        assert model.bindings == [["route_request"]]
        assert state["messages"][-1].text == answer
        assert state["ndt_stage"] == "done" and not state["ndt_continue"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("blank", ["", "   "])
async def test_empty_direct_route_can_only_correct_the_route(blank):
    from test_ndt_orchestrator_graph import build, route_request

    question, answer = "什么是会议纪要？", "会议纪要记录会议的讨论和决定。"
    invalid = route_request(question, answer=answer)
    invalid.tool_calls[0]["args"]["answer"] = blank
    model, graph = build([invalid, route_request(question, answer=answer, call_id="corrected")], [])
    result = await graph.ainvoke({"messages": [HumanMessage(content=question)]})
    assert result["ndt_retry_counts"] == {"intake": 1}
    assert model.bindings == [["route_request"], ["route_request"]]
    assert result["messages"][-1].text == answer


@pytest.mark.asyncio
async def test_missing_direct_checkpoint_cannot_start_another_model_call():
    from app.ndt.orchestrator.delivery import direct_answer

    ctx = SimpleNamespace(direct=None, invoke=AsyncMock())
    result = await direct_answer(ctx)
    assert result.result[-1].additional_kwargs["ndt_delivery_failed"]
    ctx.invoke.assert_not_awaited()


@pytest.mark.parametrize("modes", [["messages"], ["values"], ["messages", "updates", "custom"]])
def test_empty_final_keeps_completed_tool_and_persists_visible_failure(modes):
    calls = []
    def save(action: str):
        calls.append(action)
        return "已保存的工具成果"
    tool = StructuredTool.from_function(save, name="save", description="Save once")
    model = LocalModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "save", "id": "write", "args": {"action": "once"}}]),
        AIMessage(content=""),
    ])
    record, trace = asyncio.run(execute(create_agent(model, tools=[tool]), modes=modes))
    assert record.status == RunStatus.error
    assert calls == ["once"]
    assert "未生成最终答复" in record.last_ai_message
    assert any(entry["kind"] == "answer" and "不会自动重试" in entry.get("text", "") for entry in trace["entries"])


def test_previous_turn_answer_does_not_satisfy_current_empty_delivery():
    graph = create_agent(LocalModel(responses=[AIMessage(content="")]), tools=[])
    record, _ = asyncio.run(execute(graph, messages=[HumanMessage(content="上轮"), AIMessage(content="上轮答案"), HumanMessage(content="本轮")]))
    assert record.status == RunStatus.error
    assert "未生成最终答复" in record.last_ai_message


@pytest.mark.parametrize("gated", [False, True])
def test_actual_clarification_is_a_valid_delivery(gated):
    from app.ndt.agent import FormalDraftDelegationMiddleware
    middleware = ([FormalDraftDelegationMiddleware()] if gated else []) + [ClarificationMiddleware()]
    graph = create_agent(LocalModel(responses=[AIMessage(content="", tool_calls=[{
        "name": "ask_clarification", "id": "clarify", "args": {"question": "请提供检测日期", "clarification_type": "missing_info"},
    }])]), tools=[ask_clarification_tool], middleware=middleware)
    record, trace = asyncio.run(execute(graph))
    assert record.status == RunStatus.success
    assert any("检测日期" in entry.get("text", "") for entry in trace["entries"] if entry["kind"] == "answer")


@pytest.mark.parametrize("flag", ["knowledge_review_stopped", "report_delivery_gated", "web_search_disabled"])
def test_guarded_server_notice_remains_a_valid_delivery(flag):
    from langchain.agents.middleware.types import ModelResponse

    class ServerNotice(AgentMiddleware):
        async def awrap_model_call(self, request, handler):
            request.runtime.context["__research_stream_guard"]["suppress"] = True
            return ModelResponse(result=[AIMessage(content="已有结果保留，剩余资料需要核验。", additional_kwargs={flag: True})])

    graph = create_agent(LocalModel(responses=[AIMessage(content="unused")]), tools=[], middleware=[ServerNotice()])
    record, trace = asyncio.run(execute(graph, modes=["messages"]))
    assert record.status == RunStatus.success
    assert record.last_ai_message == "已有结果保留，剩余资料需要核验。"
    assert any(entry.get("text") == record.last_ai_message for entry in trace["entries"] if entry["kind"] == "answer")


def test_report_recovery_stop_is_journaled_once_by_the_scope_hook(monkeypatch):
    from app.ndt.agent import NdtScopeMiddleware
    from deerflow.runtime.journal import RunJournal

    text = "候选报告已保留，来源尚待核验。"
    recorded = []
    record_message = RunJournal.record_assistant_message

    def capture(self, content, *, caller="lead_agent", append=False):
        recorded.append((caller, content))
        return record_message(self, content, caller=caller, append=append)

    monkeypatch.setattr(RunJournal, "record_assistant_message", capture)
    operations = SimpleNamespace(bind=AsyncMock(), conversation_inputs=None, invalidated_actions=set(),
        revalidate_evidence=AsyncMock(), report_delivery_from_messages=AsyncMock(return_value={
            "write_attempted": True, "status": "needs_revision", "summary": text,
            "recovery": {"automatic_repair_allowed": False},
        }))
    graph = create_agent(LocalModel(responses=[AIMessage(content="unused")]), tools=[],
                         middleware=[NdtScopeMiddleware(operations)])
    record, _ = asyncio.run(execute(graph))
    assert record.status == RunStatus.success and record.last_ai_message == text
    assert recorded == [("middleware:report_recovery", text)]


def test_pending_approval_does_not_become_missing_delivery_error():
    controller = SimpleNamespace(
        journal_state=None, start_segment=AsyncMock(),
        prepare_input=AsyncMock(side_effect=lambda agent, config, value: value),
        finish_segment=AsyncMock(return_value=True), settle=AsyncMock(), notify=AsyncMock(),
    )
    graph = create_agent(LocalModel(responses=[AIMessage(content="")]), tools=[])
    record, trace = asyncio.run(execute(graph, controller=controller))
    assert record.status == RunStatus.waiting_approval
    assert not any("未生成最终答复" in entry.get("text", "") for entry in trace["entries"])


def test_explicit_graph_interrupt_is_not_empty_success_or_failure():
    graph = create_agent(LocalModel(responses=[AIMessage(content="不应调用")]), tools=[])
    record, _ = asyncio.run(execute(graph, interrupt_before=["model"]))
    assert record.status == RunStatus.interrupted


def test_nonempty_final_still_succeeds():
    graph = create_agent(LocalModel(responses=[AIMessage(content="已完成本轮答复")]), tools=[])
    record, _ = asyncio.run(execute(graph))
    assert record.status == RunStatus.success


@pytest.mark.parametrize("modes", [["values"], ["messages", "updates", "custom"]])
def test_previous_turn_provider_failure_does_not_fail_a_valid_new_answer(modes):
    graph = create_agent(LocalModel(responses=[AIMessage(content="本轮有效答复")]), tools=[])
    record, _ = asyncio.run(execute(graph, modes=modes, messages=[
        HumanMessage(content="上轮问题"),
        AIMessage(content="上轮供应商失败", additional_kwargs={"deerflow_error_fallback": True, "error_detail": "old-provider-error"}),
        HumanMessage(content="本轮问题"),
    ]))
    assert record.status == RunStatus.success
    assert record.error is None
    assert record.last_ai_message == "本轮有效答复"


def test_current_provider_fallback_still_fails_with_values_only_client():
    graph = create_agent(LocalModel(responses=[AIMessage(content="本轮供应商失败", additional_kwargs={
        "deerflow_error_fallback": True, "error_detail": "current-provider-error",
    })]), tools=[])
    record, _ = asyncio.run(execute(graph, modes=["values"]))
    assert record.status == RunStatus.error
    assert record.error == "current-provider-error"


def test_journal_callback_failure_does_not_hide_missing_delivery_notice(monkeypatch):
    from deerflow.runtime.journal import RunJournal
    def fail(*args, **kwargs):
        raise RuntimeError("journal callback failed")
    monkeypatch.setattr(RunJournal, "record_assistant_message", fail)
    graph = create_agent(LocalModel(responses=[AIMessage(content="")]), tools=[])
    record, trace = asyncio.run(execute(graph))
    assert record.status == RunStatus.error
    assert record.error == "Final answer was not generated"
    assert any(entry["kind"] == "answer" and "未生成最终答复" in entry.get("text", "") for entry in trace["entries"])


def test_middleware_republishing_history_does_not_revive_old_provider_failure():
    class ReplayHistory(AgentMiddleware):
        async def abefore_model(self, state, runtime):
            return {"messages": state["messages"]}
    graph = create_agent(LocalModel(responses=[AIMessage(content="本轮有效答复")]), tools=[], middleware=[ReplayHistory()])
    record, _ = asyncio.run(execute(graph, messages=[
        HumanMessage(content="上轮问题"),
        AIMessage(content="上轮供应商失败", additional_kwargs={"deerflow_error_fallback": True, "error_detail": "old-provider-error"}),
        HumanMessage(content="本轮问题"),
    ]))
    assert record.status == RunStatus.success
    assert record.error is None
