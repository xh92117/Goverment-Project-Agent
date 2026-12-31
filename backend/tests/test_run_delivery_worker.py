"""Exercise the worker boundary and durable journal alternatives without a model."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.errors import GraphRecursionError

from app.gateway.services import sse_consumer
from deerflow.runtime.events.store.jsonl import JsonlRunEventStore
from deerflow.runtime.runs.delivery import DeliveryProtocolError, DeliveryUnavailableError, get_delivery, read_delivery, saved_feedback
from deerflow.runtime.runs.manager import RunManager
from deerflow.runtime.runs.schemas import RunStatus
from deerflow.runtime.runs.worker import FinalResponseError, RunContext, run_agent
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge
from test_ndt_finalization_persistence import storage  # noqa: F401 - shared real SQLite fixture


@pytest.mark.anyio
@pytest.mark.parametrize("case,status", [
    ("answer", RunStatus.success), ("empty", RunStatus.error),
    ("exception", RunStatus.error), ("invalid", RunStatus.error),
    ("budget", RunStatus.error), ("cancel", RunStatus.interrupted),
    ("timeout", RunStatus.error), ("rollback", RunStatus.error),
])
async def test_worker_always_saves_feedback_before_end(storage, case, status):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="default")
    bridge = SimpleNamespace(publish=AsyncMock(), cleanup=AsyncMock())

    async def ended(run_id):
        assert run_id == record.run_id
        loaded = await RunManager(repository).get(run_id, user_id="default")
        assert loaded.status == status
        receipt = await read_delivery(loaded, events)
        assert receipt is not None
        assert "PRIVATE_FAILURE_DETAIL" not in receipt["message"]["content"]["content"]

    bridge.publish_end = AsyncMock(side_effect=ended)

    class Agent:
        async def astream(self, graph_input, **kwargs):
            if case == "exception":
                raise RuntimeError("PRIVATE_FAILURE_DETAIL")
            if case == "invalid":
                raise FinalResponseError("PRIVATE_FAILURE_DETAIL")
            if case == "budget":
                raise GraphRecursionError("PRIVATE_FAILURE_DETAIL")
            if case == "timeout":
                raise TimeoutError("PRIVATE_FAILURE_DETAIL")
            if case == "rollback":
                record.abort_action = "rollback"
                raise asyncio.CancelledError()
            if case == "cancel":
                raise asyncio.CancelledError()
            messages = [AIMessage(id="answer", content="已核验的答复。", additional_kwargs={
                "ndt_delivery": {"goals": [{"goal_id": "one", "status": "completed"}]},
            })] if case == "answer" else []
            yield "values", {"messages": messages}

    await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=events),
                    agent_factory=lambda **kwargs: Agent(), graph_input={}, config={})
    await asyncio.sleep(0)
    bridge.publish_end.assert_awaited_once()
    assert record.metadata["ndt_business_outcome"]["status"] == ("completed" if case == "answer" else "blocked")


@pytest.mark.anyio
@pytest.mark.parametrize("case,outcome", [
    ("answer", "completed"), ("ask_clarification", "waiting_input"),
    ("waiting_approval", "waiting_approval"), ("notification_failure", "waiting_approval"),
    ("stage_blocked", "blocked"), ("storage_failure", "blocked"),
])
async def test_gateway_sse_only_publishes_settled_delivery(storage, monkeypatch, case, outcome):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="default")
    answer = AIMessage(id="answer", content="本轮核验结果。", additional_kwargs={
        "ndt_delivery": {"goals": [{"goal_id": "one", "status": "completed"}]},
    })
    controller = None
    if case == "ask_clarification":
        answer = AIMessage(id="question", name=case, content="请提供检测日期。")
    if case == "stage_blocked":
        answer = AIMessage(id="stop", content="重复调用未取得进展，本阶段已停止。", additional_kwargs={case: True})
    if case in {"waiting_approval", "notification_failure"}:
        # A post-commit notification failure re-enters settlement for the same revision.
        failure = RuntimeError("notify failed") if case == "notification_failure" else None
        controller = SimpleNamespace(journal_state=None, start_segment=AsyncMock(), prepare_input=AsyncMock(return_value={}),
                                     finish_segment=AsyncMock(return_value=True), settle=AsyncMock(), notify=AsyncMock(side_effect=failure))
    if case == "storage_failure":
        monkeypatch.setattr(events, "commit_delivery", AsyncMock(side_effect=OSError("write failed")))

    early_frames = []

    class Bridge(MemoryStreamBridge):
        async def publish(self, run_id, event, data):
            if get_delivery(record.metadata)["state"] != "persisted":
                early_frames.append(data)
            await super().publish(run_id, event, data)

    class Agent:
        async def astream(self, graph_input, *, config, **kwargs):
            guard = config["configurable"]["__pregel_runtime"].context["__research_stream_guard"]
            guard.update(suppress=True, redact_response=True)
            yield "values", {"messages": [HumanMessage(content="请检查")]}
            # A graph may emit the complete answer or only its state snapshot.
            if case != "answer":
                yield "messages", (answer, {})
            yield "updates", {"delivery": {"messages": [answer]}}
            yield "values", {"messages": [answer], "title": "公开进度"}

    bridge = Bridge()
    await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=None, event_store=events,
                    execution_controller=controller), agent_factory=lambda **kwargs: Agent(), graph_input={}, config={},
                    stream_modes=["messages" if case == "answer" else "messages-tuple", "updates", "values"])
    request = SimpleNamespace(headers={}, is_disconnected=AsyncMock(return_value=False))
    frames = [frame async for frame in sse_consumer(bridge, record, request, manager)]
    messages = [json.loads(frame.splitlines()[1].removeprefix("data: "))[0] for frame in frames
                if frame.startswith("event: messages\n")]
    assert len(messages) == 1
    assert any(isinstance(data, dict) and data.get("title") == "公开进度" for data in early_frames)
    assert answer.content not in str(early_frames)
    assert record.metadata["ndt_business_outcome"]["status"] == outcome
    if case == "storage_failure":
        assert get_delivery(record.metadata)["state"] == "unknown"
        assert messages[0]["additional_kwargs"]["ndt_delivery_unknown"]
        assert answer.content not in "".join(frames)
        return
    receipt = await read_delivery(record, events)
    assert messages[0] == receipt["message"]["content"]
    if controller is not None:
        controller.notify.assert_awaited_once()
        assert record.status == RunStatus.waiting_approval
        assert answer.content not in "".join(frames)
    else:
        assert record.status == RunStatus.success
        assert (messages[0]["id"], messages[0]["content"]) == (answer.id, answer.content)


@pytest.mark.anyio
async def test_jsonl_receipt_survives_reload_and_long_run_without_duplicate(storage, tmp_path):
    _, _, _, repository, _ = storage
    events = JsonlRunEventStore(tmp_path / "events")
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner-a")
    answer = AIMessage(id="answer", content="JSONL 中保存的最终答复。")
    await manager.finalize_delivery(record, events, status=RunStatus.success, message=answer)
    for index in range(510):
        await events.put(thread_id="thread", run_id=record.run_id, event_type="trace", category="trace", content=str(index))
    restarted_events = JsonlRunEventStore(tmp_path / "events")
    restarted = RunManager(repository, event_store=restarted_events, delivery_protocol_version=1)
    loaded = await restarted.get(record.run_id, user_id="owner-a")
    await restarted.finalize_delivery(loaded, restarted_events, status=RunStatus.success, message=answer)
    receipt = await read_delivery(loaded, restarted_events)
    assert receipt["message"]["content"]["content"] == answer.content
    assert len(await restarted_events.list_messages_by_run("thread", record.run_id)) == 1
    assert receipt["message"]["user_id"] == "owner-a"
    with pytest.raises(DeliveryUnavailableError):
        await read_delivery(replace(loaded, user_id="owner-b"), restarted_events)


@pytest.mark.anyio
async def test_cancel_before_worker_install_has_receipt_and_cannot_start(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="default")
    assert await manager.cancel(record.run_id)
    task_factory = AsyncMock()
    assert not await manager.attach_continuation(record, task_factory)
    assert not await manager.restore_continuation_claim(record, RunStatus.error)
    task_factory.assert_not_called()
    assert record.status == RunStatus.interrupted
    assert (await read_delivery(record, events))["ndt_delivery"]["state"] == "persisted"


@pytest.mark.anyio
async def test_finalization_reuses_public_callback_body_after_safe_projection(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="default")
    await events.put_batch([{"thread_id": "thread", "run_id": record.run_id, "user_id": "default",
        "event_type": "llm.ai.response", "category": "message", "metadata": {"caller": "lead_agent"},
        "content": AIMessage(id="callback", content="安全正文", additional_kwargs={"ndt_review_retry": True}).model_dump()}])
    await manager.finalize_delivery(record, events, status=RunStatus.success, message=AIMessage(id="validated", content="安全正文"))
    receipt = await read_delivery(record, events)
    assert receipt["ndt_delivery"]["final_message_id"] == "callback"
    assert "ndt_review_retry" not in receipt["message"]["content"]["additional_kwargs"]
    assert len(await events.list_messages_by_run("thread", record.run_id, user_id="default")) == 1


@pytest.mark.anyio
async def test_shutdown_saves_feedback_for_unstarted_run(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="default")
    await manager.shutdown(timeout=1)
    assert record.abort_event.is_set()
    assert record.status == RunStatus.interrupted
    assert (await read_delivery(record, events))["ndt_delivery"]["state"] == "persisted"


@pytest.mark.anyio
async def test_waiting_cancellation_has_new_revision_and_does_not_restore_waiting(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="default")
    await manager.finalize_delivery(record, events, status=RunStatus.waiting_approval, reason="waiting_approval")
    before = (await read_delivery(record, events))["ndt_delivery"]
    assert await manager.cancel(record.run_id)
    after = (await read_delivery(record, events))["ndt_delivery"]
    assert after["revision"] == before["revision"] + 1
    assert record.status == RunStatus.interrupted
    await manager.reconcile_delivery(record, events)
    assert record.status == RunStatus.interrupted


@pytest.mark.anyio
async def test_jsonl_write_acknowledgement_loss_reuses_body_and_sequence(storage, tmp_path, monkeypatch):
    _, _, _, repository, _ = storage
    events = JsonlRunEventStore(tmp_path / "events")
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner-a")
    original = events._write_record
    failed = False

    def write_then_fail(row):
        nonlocal failed
        original(row)
        if not failed:
            failed = True
            raise OSError("simulated write acknowledgement loss")

    monkeypatch.setattr(events, "_write_record", write_then_fail)
    answer = AIMessage(id="final", content="已确认的内容")
    assert await manager.finalize_delivery(record, events, status=RunStatus.success, message=answer) is None
    assert record.metadata["ndt_delivery"]["state"] == "unknown"
    await manager.finalize_delivery(record, events, status=RunStatus.success, message=answer)
    assert (await read_delivery(record, events))["message"]["content"]["content"] == answer.content
    rows = await events.list_events("thread", record.run_id)
    assert len(rows) == 2
    assert len({row["seq"] for row in rows}) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("invalid", [None, {}, {"protocol_version": 2, "revision": 1, "state": "persisted"},
                                    {"protocol_version": 1, "revision": 0, "state": "pending"}])
async def test_invalid_protocol_never_becomes_legacy_or_claims_a_continuation(storage, invalid):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    record.status = RunStatus.waiting_approval
    record.metadata["ndt_delivery"] = invalid
    assert get_delivery({}) is None
    with pytest.raises(DeliveryProtocolError):
        get_delivery(record.metadata)
    with pytest.raises(DeliveryProtocolError):
        await read_delivery(record, events)
    with pytest.raises(DeliveryProtocolError):
        await manager.claim_resume(record)
    with pytest.raises(DeliveryProtocolError):
        await manager.reconcile_delivery(record, events)
    assert record.status == RunStatus.waiting_approval
    assert record.task is None
    assert record.metadata["ndt_delivery"] == invalid
    await repository.update_status(record.run_id, "running", metadata_updates={"ndt_delivery": invalid})
    # Null removes server metadata in the repository contract; exercise
    # restart isolation with each malformed value that is actually stored.
    if invalid is not None:
        restarted = RunManager(repository, event_store=events, delivery_protocol_version=1)
        assert await restarted.reconcile_orphaned_inflight_runs(error="restarted") == []
        reloaded = await restarted.get(record.run_id, user_id="owner")
        assert reloaded.metadata["ndt_delivery"] == invalid
        assert reloaded.status == RunStatus.running


@pytest.mark.anyio
async def test_saved_feedback_is_scoped_public_partial_and_not_goal_completion(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner-a")
    entries = [
        {"id": "ok", "kind": "tool", "actor_id": "child", "title": "ndt:draft_create", "status": "completed",
         "text": "PRIVATE_CHILD_PROSE", "detail": "PRIVATE_TOOL_LOG", "written_version": {
             "deliverable_id": "report-a", "version_id": "version-a", "version": 3, "content_hash": "a" * 64}},
        {"id": "bad", "kind": "tool", "actor_id": "child", "title": "tool", "status": "error", "detail": "PRIVATE_EXCEPTION"},
        {"id": "unknown", "kind": "tool", "actor_id": "lead", "title": "tool", "status": "unconfirmed"},
    ]
    trace = {"thread_id": "thread", "run_id": record.run_id, "user_id": "owner-a", "event_type": "execution.trace",
             "category": "message", "content": {"type": "execution_trace", "version": 1, "run_id": record.run_id,
             "reset": True, "entries": entries}}
    await events.put_batch([trace, {**trace, "user_id": "owner-b", "content": {**trace["content"], "entries": [
        {**entries[0], "written_version": {**entries[0]["written_version"], "version_id": "FOREIGN_VERSION"}}]}}])
    summary = await saved_feedback(record, events, "execution_error")
    assert "已确认的部分记录" in summary
    assert "成功操作 1 项" in summary and "失败操作 1 项" in summary and "结果待确认 1 项" in summary
    assert "已确认写入 1 份报告版本（第 3 版）" in summary and "成果区" in summary
    assert all(internal not in summary for internal in ("version-a", "report-a", "a" * 64))
    assert "尚未经过最终核验" in summary
    assert all(secret not in summary for secret in ("PRIVATE", "FOREIGN_VERSION"))
    assert "ndt_business_outcome" not in record.metadata


@pytest.mark.anyio
async def test_saved_feedback_pages_past_long_history_and_prefers_newer_status(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    trace = {"thread_id": "thread", "run_id": record.run_id, "user_id": "owner", "event_type": "execution.trace",
             "category": "message", "content": {"version": 1, "run_id": record.run_id, "reset": True,
             "entries": [{"id": "same", "kind": "tool", "status": "completed"},
                         {"id": "old-only", "kind": "tool", "status": "waiting"}]}}
    padding = [{"thread_id": "thread", "run_id": record.run_id, "user_id": "owner", "event_type": "llm.tool.result",
                "category": "message", "content": "PRIVATE_PADDING"} for _ in range(510)]
    await events.put_batch([trace, *padding, {**trace, "content": {**trace["content"], "reset": False,
        "entries": [{"id": "same", "kind": "tool", "status": "error"}]}}])
    summary = await saved_feedback(record, events, "cancelled")
    assert "失败操作 1 项" in summary and "等待处理 1 项" in summary
    assert "成功操作" not in summary and "PRIVATE_PADDING" not in summary


@pytest.mark.anyio
async def test_saved_feedback_without_readable_proof_keeps_explicit_gap(storage, monkeypatch):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    empty = await saved_feedback(record, events, "missing_delivery")
    assert "未确认的缺口" in empty and "成功操作" not in empty
    monkeypatch.setattr(events, "list_messages_by_run", AsyncMock(side_effect=OSError("PRIVATE_STORAGE")))
    assert await saved_feedback(record, events, "missing_delivery") == empty


@pytest.mark.anyio
async def test_cancel_keeps_saved_partial_facts_without_accepting_provisional_answer(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    await events.put_batch([{"thread_id": "thread", "run_id": record.run_id, "user_id": "owner",
        "event_type": "execution.trace", "category": "message", "content": {"version": 1, "run_id": record.run_id,
        "reset": True, "entries": [{"id": "done", "kind": "tool", "status": "completed"}]}}])
    record.abort_event.set()
    await manager.finalize_delivery(record, events, status=RunStatus.success,
        message=AIMessage(content="UNVERIFIED_AFTER_CANCEL"), business_outcome={"status": "completed", "goals": []})
    final = await read_delivery(record, events)
    text = final["message"]["content"]["content"]
    assert record.status == RunStatus.interrupted
    assert record.metadata["ndt_business_outcome"]["status"] == "blocked"
    assert "成功操作 1 项" in text and "任务已停止" in text
    assert "UNVERIFIED_AFTER_CANCEL" not in text


@pytest.mark.anyio
async def test_unknown_storage_blocks_claim_until_saved_marker_is_read_again(storage, monkeypatch):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    await manager.finalize_delivery(record, events, status=RunStatus.waiting_approval, reason="waiting_approval")
    restarted = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await restarted.get(record.run_id, user_id="owner")
    original = events.get_delivery
    monkeypatch.setattr(events, "get_delivery", AsyncMock(side_effect=OSError("receipt store unavailable")))
    await restarted.reconcile_delivery(record, events)
    assert record.metadata["ndt_delivery"]["state"] == "unknown"
    assert not await restarted.claim_resume(record, expected_status=RunStatus.error)
    assert record.task is None and record.metadata["ndt_delivery"]["revision"] == 1
    monkeypatch.setattr(events, "get_delivery", original)
    await restarted.reconcile_delivery(record, events)
    assert record.status == RunStatus.waiting_approval
    assert record.metadata["ndt_delivery"]["state"] == "persisted"
    assert await restarted.claim_resume(record)
    assert record.task is None and record.metadata["ndt_delivery"]["revision"] == 2


@pytest.mark.anyio
async def test_two_waiting_cancels_share_one_revision_and_feedback(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    await manager.finalize_delivery(record, events, status=RunStatus.waiting_approval, reason="waiting_approval")
    record.task = asyncio.create_task(asyncio.sleep(0))
    await record.task
    assert await asyncio.gather(manager.cancel(record.run_id), manager.cancel(record.run_id)) == [True, True]
    assert record.metadata["ndt_delivery"]["revision"] == 2
    messages = await events.list_messages_by_run("thread", record.run_id, user_id="owner")
    assert len(messages) == 2
    assert sum("任务已停止" in row["content"]["content"] for row in messages) == 1


@pytest.mark.anyio
async def test_cancelled_stop_request_still_persists_stop_and_cannot_resume_after_restart(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    await manager.finalize_delivery(record, events, status=RunStatus.waiting_approval, reason="waiting_approval")
    record.task = asyncio.create_task(asyncio.sleep(0))
    await record.task
    request = asyncio.create_task(manager.cancel(record.run_id))
    await asyncio.sleep(0)
    assert record.abort_event.is_set()
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert not await manager.claim_resume(record)
    stop_task = getattr(record, "cancel_task", None)
    assert stop_task is not None
    await asyncio.wait_for(asyncio.shield(stop_task), timeout=3)
    restarted = RunManager(repository, event_store=events, delivery_protocol_version=1)
    loaded = await restarted.get(record.run_id, user_id="owner")
    assert loaded.status == RunStatus.interrupted
    assert (await read_delivery(loaded, events))["ndt_delivery"]["state"] == "persisted"
    assert not await restarted.claim_resume(loaded)
    assert loaded.task is None


@pytest.mark.anyio
async def test_claim_does_not_clear_an_already_received_stop(storage):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    await manager.finalize_delivery(record, events, status=RunStatus.waiting_approval, reason="waiting_approval")
    record.abort_event.set()
    assert not await manager.claim_resume(record)
    assert record.abort_event.is_set()
    assert record.metadata["ndt_delivery"]["revision"] == 1


@pytest.mark.anyio
async def test_failed_stop_revision_write_cannot_recover_the_previous_waiting_receipt(storage, monkeypatch):
    _, _, _, repository, events = storage
    manager = RunManager(repository, event_store=events, delivery_protocol_version=1)
    record = await manager.create("thread", "ndt", user_id="owner")
    await manager.finalize_delivery(record, events, status=RunStatus.waiting_approval, reason="waiting_approval")
    original = repository.update_status

    async def reject_first_stop_revision(run_id, status, **kwargs):
        if status == "waiting_approval" and (kwargs.get("metadata_updates") or {}).get("ndt_delivery", {}).get("revision") == 2:
            raise RuntimeError("stop revision write failed")
        return await original(run_id, status, **kwargs)

    monkeypatch.setattr(repository, "update_status", reject_first_stop_revision)
    assert await manager.cancel(record.run_id)
    restarted = RunManager(repository, event_store=events, delivery_protocol_version=1)
    loaded = await restarted.get(record.run_id, user_id="owner")
    await restarted.reconcile_delivery(loaded, events)
    assert loaded.status == RunStatus.interrupted
    assert loaded.metadata["ndt_delivery"]["state"] == "unknown"
    assert loaded.metadata["ndt_delivery"]["revision"] == 2
    assert not await restarted.claim_resume(loaded)
