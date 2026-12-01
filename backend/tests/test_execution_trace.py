import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, LLMResult

from deerflow.runtime.execution_trace import ExecutionTrace
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge
from deerflow.runtime.stream_bridge.base import END_SENTINEL


@pytest.mark.anyio
async def test_threaded_experts_stream_and_recover_after_cache_eviction():
    bridge, store = MemoryStreamBridge(queue_maxsize=2), MemoryRunEventStore()
    trace = ExecutionTrace(bridge, store, "thread", "run")
    try:
        callbacks = [trace.callback(actor=f"expert-{i}", label=f"专家{i}") for i in range(2)]

        def produce(callback):
            model, tool = uuid4(), uuid4()
            callback.on_chat_model_start({}, [], run_id=model, metadata={"langgraph_node": "model"})
            for value in ["查", " ", "查", "\n"]:
                callback.on_llm_new_token("", run_id=model, chunk=ChatGenerationChunk(message=AIMessageChunk(content="", additional_kwargs={"reasoning_content": value})))
            callback.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(content="已选择检索", additional_kwargs={"reasoning_content": "查 查\n"}))]]), run_id=model)
            callback.on_tool_start({"name": "web_search"}, '{"query":"成都天气","api_key":"hidden"}', run_id=tool)
            nested = uuid4()
            callback.on_tool_start({"name": "web_search"}, '{"query":"成都天气"}', run_id=nested, parent_run_id=tool)
            callback.on_tool_end("raw wrapper output", run_id=nested)
            callback.on_tool_end(ToolMessage(content='{"ok":false}', status="error", tool_call_id="actual-id"), run_id=tool)

        await asyncio.gather(*(asyncio.to_thread(produce, callback) for callback in callbacks))
        trace.observe_main("messages", (AIMessageChunk(content="结果", id="answer"), {}))
        trace.observe_main("messages", (AIMessageChunk(content="结果", id="answer"), {}))
        await trace.finish("success")
        # Evict every execution delta. Snapshot still includes both experts and the entire answer.
        for i in range(4):
            await bridge.publish("run", "metadata", {"n": i})
        await bridge.publish_end("run")
        events = [event async for event in bridge.subscribe_execution("run", last_event_id="expired")]
        snapshot = events[0].data
        assert snapshot["reset"] is True
        models = [entry for entry in snapshot["entries"] if entry["kind"] == "model"]
        assert {entry["actor_id"] for entry in models} == {"expert-0", "expert-1"}
        assert all("reasoning" not in entry and "text" not in entry for entry in models)
        assert all(value not in str(snapshot) for value in ("已选择检索", "成都天气", "raw wrapper output"))
        assert all(entry["status"] == "error" for entry in snapshot["entries"] if entry["kind"] == "tool")
        assert len([entry for entry in snapshot["entries"] if entry["kind"] == "tool"]) == 2
        assert "hidden" not in str(snapshot)
        assert next(entry["text"] for entry in snapshot["entries"] if entry["kind"] == "answer") == "结果结果"
        assert events[-1] is END_SENTINEL
        old_events = [event async for event in bridge.subscribe("run")]
        assert all(event.event != "custom" for event in old_events)
        saved = await store.list_messages_by_run("thread", "run", limit=50)
        assert saved[-1]["content"] == snapshot
        resumed = ExecutionTrace(bridge, store, "thread", "run")
        await resumed.restore()
        assert len(resumed.entries) == len(trace.entries)
        await resumed.finish("waiting_approval")
        assert resumed.revision > trace.revision
    finally:
        if not trace.closed:
            await trace.finish("error")


@pytest.mark.anyio
async def test_slow_consumer_gets_replacement_snapshot_and_future_events():
    bridge = MemoryStreamBridge(queue_maxsize=1)
    def packet(revision, text):
        return {"type": "execution_trace", "version": 1, "run_id": "r", "revision": revision,
                "reset": False, "entries": [{"id": "answer", "kind": "answer", "actor_id": "lead", "text": text},
                                           {"id": "worker", "kind": "model", "actor_id": "worker", "text": "未审子结论"}]}
    await bridge.publish("r", "custom", packet(1, "开头"))
    stream = bridge.subscribe_execution("r")
    assert (await anext(stream)).data["entries"][0]["text"] == "开头"
    await bridge.publish("r", "custom", packet(2, "开头中间"))
    await bridge.publish("r", "custom", packet(3, "开头中间结尾"))
    snapshot = (await anext(stream)).data
    assert snapshot["entries"][0]["text"] == "开头中间结尾"
    assert "未审子结论" not in str(snapshot)
    await stream.aclose()


@pytest.mark.anyio
async def test_hidden_models_and_unfinished_tools_are_not_successful():
    trace = ExecutionTrace(MemoryStreamBridge(), MemoryRunEventStore(), "t", "r")
    guard = {"suppress": True}
    callback = trace.callback(guard=guard)
    callback.on_chat_model_start({}, [], run_id=uuid4())
    guard["suppress"] = False
    callback.on_chat_model_start({}, [], run_id=uuid4(), tags=["middleware:review"])
    callback.on_tool_start({"name": "read_file"}, "{}", run_id=uuid4())
    await trace.finish("interrupted")
    assert all(entry["kind"] == "tool" and entry["status"] == "unconfirmed" for entry in trace.entries.values())


@pytest.mark.anyio
async def test_stop_settles_waits_and_resumed_tools_keep_identity_and_live_clock():
    trace = ExecutionTrace(MemoryStreamBridge(), MemoryRunEventStore(), "t", "r")
    trace.update("task:writer", kind="task", actor_id="writer", title="报告专家", status="waiting", ended_at=1)
    trace.update("task:writer", status="running")
    assert "ended_at" not in trace.entries["task:writer"]
    callback = trace.callback(actor="writer")
    first, resumed = uuid4(), uuid4()
    args = {"action": {"operation": "draft_create"}}
    callback.on_tool_start({"name": "ndt_action"}, "{}", inputs=args, run_id=first, tool_call_id="save")
    callback.on_tool_end(ToolMessage(content='{"state":"waiting_approval"}', tool_call_id="save"), run_id=first)
    callback.on_tool_start({"name": "ndt_action"}, "{}", inputs=args, run_id=resumed, tool_call_id="save")
    assert "ended_at" not in trace.entries["tool:writer:save"]
    callback.on_tool_end(ToolMessage(content='{"state":"succeeded"}', tool_call_id="save"), run_id=resumed)
    assert len([e for e in trace.entries.values() if e["kind"] == "tool"]) == 1
    trace.update("task:writer", status="waiting")
    trace.observe_main("updates", {"approval": {"messages": [AIMessage(id="stop", content="已停止", additional_kwargs={"approval_stopped": True})]}})
    await trace.finish("success")
    assert trace.entries["task:writer"]["status"] == "cancelled"
    assert trace.entries["tool:writer:save"]["status"] == "completed"


@pytest.mark.anyio
async def test_process_limits_preserve_the_complete_lead_answer_and_hide_reasoning():
    trace = ExecutionTrace(MemoryStreamBridge(), MemoryRunEventStore(), "t", "r")
    callback = trace.callback()
    model = uuid4()
    callback.on_chat_model_start({}, [], run_id=model)
    callback.on_llm_new_token("", run_id=model, chunk=ChatGenerationChunk(message=AIMessageChunk(content="", additional_kwargs={"reasoning_content": "已收到的思考"})))
    callback.on_llm_end(LLMResult(generations=[[ChatGeneration(message=AIMessage(content=""))]]), run_id=model)
    for i in range(300):
        callback.on_tool_start({"name": "read_file"}, "{}", run_id=str(i))
    answer = "完整回答" * 7000
    trace.observe_main("messages", (AIMessageChunk(content=answer, id="final"), {}))
    await trace.finish("success")
    assert trace.entries["answer:final"]["text"] == answer
    assert "reasoning" not in trace.entries["model:" + str(model)]
    assert trace.truncated


@pytest.mark.parametrize("method,path", [
    ("POST", "/api/runs/stream"),
    ("POST", "/api/threads/t/runs/stream"),
    ("GET", "/api/threads/t/runs/r/stream"),
    ("GET", "/api/threads/t/runs/r/join"),
])
def test_sse_endpoints_prevent_proxy_compression_buffering(monkeypatch, method, path):
    from _router_auth_helpers import make_authed_test_app
    from fastapi.testclient import TestClient
    from app.gateway.routers import runs, thread_runs

    app = make_authed_test_app()
    module = runs if path == "/api/runs/stream" else thread_runs
    app.include_router(module.router)
    record = SimpleNamespace(run_id="r", thread_id="t", store_only=False)
    monkeypatch.setattr(module, "get_stream_bridge", lambda request: object())
    monkeypatch.setattr(module, "get_run_manager", lambda request: SimpleNamespace(get=AsyncMock(return_value=record)))
    monkeypatch.setattr(module, "start_run", AsyncMock(return_value=record))
    if module is thread_runs:
        monkeypatch.setattr(module, "get_current_user", AsyncMock(return_value="test-user"))

    async def frames(*args):
        yield "event: custom\ndata: {}\n\n"
    monkeypatch.setattr(module, "sse_consumer", frames)
    with TestClient(app) as client:
        response = client.request(method, path, **({"json": {"assistant_id": "ndt"}} if method == "POST" else {}))
    assert response.status_code == 200
    assert "no-transform" in response.headers["Cache-Control"]
    assert response.headers["X-Accel-Buffering"] == "no"
