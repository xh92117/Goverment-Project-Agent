"""Excess subagent calls remain visible as tool errors, not deleted messages."""

import asyncio
import json
from types import SimpleNamespace

from _agent_e2e_helpers import FakeToolCallingModel
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool

from deerflow.agents.middlewares.subagent_limit_middleware import (
    MAX_CONCURRENT_SUBAGENTS,
    MAX_SUBAGENT_LIMIT,
    MIN_SUBAGENT_LIMIT,
    SubagentLimitMiddleware,
    _clamp_subagent_limit,
)


def _task_call(call_id):
    return {"name": "task", "id": call_id, "args": {"prompt": f"work {call_id}"}}


def _request(message, call):
    return SimpleNamespace(tool_call=call, state={"messages": [message]})


def test_limit_is_clamped_and_has_default():
    assert _clamp_subagent_limit(0) == MIN_SUBAGENT_LIMIT
    assert _clamp_subagent_limit(100) == MAX_SUBAGENT_LIMIT
    assert SubagentLimitMiddleware().max_concurrent == MAX_CONCURRENT_SUBAGENTS
    assert SubagentLimitMiddleware(max_concurrent=1).max_concurrent == MIN_SUBAGENT_LIMIT


def test_excess_calls_return_correlated_errors_without_changing_ai_message():
    calls = [_task_call(f"t{index}") for index in range(1, 5)]
    raw_calls = [{"id": call["id"], "type": "function", "function": {"name": "task", "arguments": "{}"}} for call in calls]
    message = AIMessage(content="", tool_calls=calls, additional_kwargs={"tool_calls": raw_calls})
    middleware = SubagentLimitMiddleware(max_concurrent=2)
    executed = []

    def handler(request):
        executed.append(request.tool_call["id"])
        return ToolMessage(content="done", tool_call_id=request.tool_call["id"], name="task")

    results = [middleware.wrap_tool_call(_request(message, call), handler) for call in calls]
    assert executed == ["t1", "t2"]
    assert [result.tool_call_id for result in results] == ["t1", "t2", "t3", "t4"]
    assert [result.status for result in results] == ["success", "success", "error", "error"]
    assert [json.loads(result.content)["error_code"] for result in results[2:]] == ["subagent_response_limit"] * 2
    assert [call["id"] for call in message.tool_calls] == ["t1", "t2", "t3", "t4"]
    assert [call["id"] for call in message.additional_kwargs["tool_calls"]] == ["t1", "t2", "t3", "t4"]


def test_non_task_call_passes_and_unmatched_task_fails_closed():
    message = AIMessage(content="", tool_calls=[_task_call("t1"), {"name": "bash", "id": "b1", "args": {}}])
    middleware = SubagentLimitMiddleware(max_concurrent=2)

    def handler(request):
        return ToolMessage(content="done", tool_call_id=request.tool_call["id"], name=request.tool_call["name"])

    other = middleware.wrap_tool_call(_request(message, {"name": "bash", "id": "b1"}), handler)
    unmatched = middleware.wrap_tool_call(_request(message, _task_call("missing")), handler)
    assert other.status == "success"
    assert unmatched.status == "error"
    assert json.loads(unmatched.content)["error_code"] == "subagent_call_unmatched"


def test_one_task_limit_rejects_second_task():
    calls = [_task_call("t1"), _task_call("t2")]
    message = AIMessage(content="", tool_calls=calls)
    middleware = SubagentLimitMiddleware(max_concurrent=1)

    def handler(request):
        return ToolMessage(content="done", tool_call_id=request.tool_call["id"], name="task")

    assert middleware.wrap_tool_call(_request(message, calls[0]), handler).status == "success"
    assert middleware.wrap_tool_call(_request(message, calls[1]), handler).status == "error"


def test_async_hook_returns_error_for_excess_call_without_invoking_handler():
    calls = [_task_call("t1"), _task_call("t2"), _task_call("t3")]
    message = AIMessage(content="", tool_calls=calls)
    middleware = SubagentLimitMiddleware(max_concurrent=2)
    invoked = False

    async def handler(request):
        nonlocal invoked
        invoked = True
        return ToolMessage(content="done", tool_call_id=request.tool_call["id"], name="task")

    result = asyncio.run(middleware.awrap_tool_call(_request(message, calls[2]), handler))
    assert result.tool_call_id == "t3"
    assert result.status == "error"
    assert invoked is False


def test_compiled_agent_keeps_all_task_ids_and_reports_excess_calls():
    calls = [_task_call(f"t{index}") for index in range(1, 5)]
    model = FakeToolCallingModel(responses=[AIMessage(content="", tool_calls=calls), AIMessage(content="done")])
    executed = []

    def task(prompt: str) -> str:
        executed.append(prompt)
        return "done"

    graph = create_agent(
        model=model,
        tools=[StructuredTool.from_function(task, name="task", description="Run one child task")],
        middleware=[SubagentLimitMiddleware(max_concurrent=2)],
    )
    result = asyncio.run(graph.ainvoke({"messages": [{"role": "user", "content": "Run the tasks"}]}))
    tool_messages = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert [message.tool_call_id for message in tool_messages] == ["t1", "t2", "t3", "t4"]
    assert [message.status for message in tool_messages] == ["success", "success", "error", "error"]
    assert executed == ["work t1", "work t2"]


def test_ndt_budget_counts_only_dispatch_and_allows_deferred_work_on_the_next_model_turn():
    from app.ndt.agent import _dispatches_worker

    executed = []

    def ndt_action(action: dict):
        executed.append(action)
        return "done"

    def call(identity, operation, **args):
        return {"name": "ndt_action", "args": {"action": {"operation": operation, **args}}, "id": identity}

    calls = [call("inspect", "plan", list_saved=True), call("one", "delegate"), call("two", "delegate_temporary"),
             call("three", "plan", resume_plan_id="saved"), call("four", "delegate")]
    deferred = [call("later-plan", "plan", resume_plan_id="saved"), call("later-worker", "delegate")]
    model = FakeToolCallingModel(responses=[AIMessage(content="", tool_calls=calls), AIMessage(content="", tool_calls=deferred), AIMessage(content="done")])
    graph = create_agent(model, tools=[StructuredTool.from_function(ndt_action, description="Scoped NDT operation")],
        middleware=[SubagentLimitMiddleware(2, is_delegation=_dispatches_worker)])
    result = asyncio.run(graph.ainvoke({"messages": [{"role": "user", "content": "按目标分工"}]}))
    receipts = {m.tool_call_id: m for m in result["messages"] if isinstance(m, ToolMessage)}
    assert {k for k, m in receipts.items() if m.status == "error"} == {"three", "four"}
    assert all(json.loads(receipts[k].content)["error_code"] == "subagent_response_limit" for k in ("three", "four"))
    assert len(executed) == 5 and any(action.get("resume_plan_id") == "saved" for action in executed)
