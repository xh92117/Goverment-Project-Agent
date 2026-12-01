"""NDT run readers see settlement and business outcome together."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway.routers.thread_runs import _record_to_response
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.manager import RunManager
from deerflow.runtime.runs.schemas import NDT_BUSINESS_OUTCOME_KEY, RunStatus
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.runtime.runs.worker import RunContext, run_agent

PARTIAL = {"status": "partial", "goals": [
    {"goal_id": "g1", "status": "completed"}, {"goal_id": "g2", "status": "gap"},
]}


class _Graph:
    def __init__(self, answer):
        self.answer = answer

    async def astream(self, *_args, **_kwargs):
        yield "values", {"messages": [self.answer]}


def bridge():
    return SimpleNamespace(publish=AsyncMock(), publish_end=AsyncMock(), cleanup=AsyncMock())


@pytest.mark.anyio
async def test_reloaded_database_observes_outcome_without_waiting_for_telemetry(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(RunRow.__table__.create)
    try:
        store = RunRepository(async_sessionmaker(engine, expire_on_commit=False))
        manager = RunManager(store)
        record = await manager.create("thread", "ndt", metadata={"existing": "keep"})
        await manager.set_status(record.run_id, RunStatus.running)
        await store.update_run_progress(record.run_id, total_tokens=3)
        await manager.set_status(record.run_id, RunStatus.success, ndt_business_outcome=PARTIAL)

        reloaded = await RunManager(store).get(record.run_id)
        assert reloaded.status == RunStatus.success
        assert reloaded.metadata["existing"] == "keep"
        assert reloaded.total_tokens == 3
        assert _record_to_response(reloaded).ndt_business_outcome.model_dump() == PARTIAL
        await manager.update_run_completion(record.run_id, status="success", total_tokens=4)
        assert (await store.get(record.run_id))["metadata"][NDT_BUSINESS_OUTCOME_KEY] == PARTIAL
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_failed_metadata_write_does_not_publish_ndt_success(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(RunRow.__table__.create)

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def fail_outcome_write(_conn, _cursor, statement, _params, _context, _executemany):
        if statement.startswith("UPDATE runs SET metadata_json"):
            raise ValueError("test metadata write failure")

    try:
        store = RunRepository(async_sessionmaker(engine, expire_on_commit=False))
        manager = RunManager(store)
        record = await manager.create("thread", "ndt")
        await manager.set_status(record.run_id, RunStatus.running)
        with pytest.raises(RuntimeError, match="settlement could not be persisted"):
            await manager.set_status(record.run_id, RunStatus.success, ndt_business_outcome=PARTIAL)
        assert record.status == RunStatus.running
        assert (await store.get(record.run_id))["status"] == "running"
        assert NDT_BUSINESS_OUTCOME_KEY not in record.metadata
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("waiting", [False, True])
async def test_worker_first_publishes_checkpoint_and_answer_then_settles_ndt_run(waiting):
    events = MemoryRunEventStore()
    answer_text = "已完成部分目标"
    final_status = "waiting_approval" if waiting else "success"

    class Store(MemoryRunStore):
        async def update_status(self, run_id, status, **kwargs):
            if status == final_status:
                saved = await events.list_messages_by_run("thread", run_id)
                assert any(item["content"]["content"] == answer_text for item in saved)
            return await super().update_status(run_id, status, **kwargs)

    store = Store()
    manager = RunManager(store)
    record = await manager.create("thread", "ndt")
    started_settlement = asyncio.Event()
    release_settlement = asyncio.Event()
    expected = {"status": "waiting_approval", "goals": []} if waiting else PARTIAL

    async def settle(status):
        assert status == final_status
        started_settlement.set()
        await release_settlement.wait()

    execution = SimpleNamespace(
        journal_state=None, start_segment=AsyncMock(), settle=settle,
        prepare_input=AsyncMock(return_value={}), finish_segment=AsyncMock(return_value=waiting),
        notify=AsyncMock(),
    )
    answer = AIMessage(id="answer", content=answer_text, additional_kwargs={"ndt_delivery": {"goals": PARTIAL["goals"]}})
    task = asyncio.create_task(run_agent(
        bridge(), manager, record, ctx=RunContext(checkpointer=None, execution_controller=execution, event_store=events),
        agent_factory=lambda **_: _Graph(answer), graph_input={}, config={},
    ))
    try:
        await asyncio.wait_for(started_settlement.wait(), timeout=5)
        polled = await RunManager(store).get(record.run_id)
        assert polled.status == RunStatus.running
        assert _record_to_response(polled).ndt_business_outcome is None
    finally:
        release_settlement.set()
        await task

    settled = await RunManager(store).get(record.run_id)
    assert _record_to_response(settled).ndt_business_outcome.model_dump() == expected
    assert settled.metadata[NDT_BUSINESS_OUTCOME_KEY] == expected
    if waiting:
        execution.notify.assert_awaited_once()


@pytest.mark.anyio
async def test_resume_removes_paused_outcome_and_ignores_old_checkpoint_answer():
    store = MemoryRunStore()
    manager = RunManager(store)
    record = await manager.create("thread", "ndt")
    await manager.set_status(record.run_id, RunStatus.waiting_approval)
    manager = RunManager(store)
    record = await manager.get(record.run_id)
    assert await manager.claim_resume(record)
    assert NDT_BUSINESS_OUTCOME_KEY not in (await store.get(record.run_id))["metadata"]

    old = AIMessage(id="old", content="上一段答复", additional_kwargs={"ndt_delivery": {"goals": PARTIAL["goals"]}})
    checkpoint = SimpleNamespace(checkpoint={"channel_values": {"messages": [old]}})
    checkpointer = SimpleNamespace(aget_tuple=AsyncMock(return_value=checkpoint))
    await run_agent(bridge(), manager, record, ctx=RunContext(checkpointer=checkpointer),
                    agent_factory=lambda **_: _Graph(old), graph_input=None, config={})
    assert record.status == RunStatus.error
    assert _record_to_response(record).ndt_business_outcome is None
    assert NDT_BUSINESS_OUTCOME_KEY not in (await store.get(record.run_id))["metadata"]
