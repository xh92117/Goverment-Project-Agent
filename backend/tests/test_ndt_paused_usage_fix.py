"""Waiting for phase approval retains consumed usage in active aggregates."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from deerflow.persistence.run.model import RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.runtime.runs.store.memory import MemoryRunStore


@asynccontextmanager
async def usage_store(backend, tmp_path):
    if backend == "memory":
        yield MemoryRunStore()
        return
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(RunRow.__table__.create)
        yield RunRepository(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_paused_run_keeps_usage_until_completion(backend, tmp_path):
    async with usage_store(backend, tmp_path) as store:
        await store.put("run", thread_id="thread", status="running", model_name="offline")
        await store.update_run_completion(
            "run", status="running", total_tokens=100, total_input_tokens=60,
            total_output_tokens=40, lead_agent_tokens=50, subagent_tokens=40,
            middleware_tokens=10,
        )
        running = await store.aggregate_tokens_by_thread("thread", include_active=True)
        assert running == {
            "total_tokens": 100, "total_input_tokens": 60, "total_output_tokens": 40,
            "total_runs": 1, "by_model": {"offline": {"tokens": 100, "runs": 1}},
            "by_caller": {"lead_agent": 50, "subagent": 40, "middleware": 10},
        }

        await store.update_status("run", "waiting_approval")
        assert await store.aggregate_tokens_by_thread("thread", include_active=True) == running
        assert (await store.aggregate_tokens_by_thread("thread"))["total_tokens"] == 0
        assert (await store.get("run"))["total_tokens"] == 100

        await store.update_status("run", "running")
        assert await store.aggregate_tokens_by_thread("thread", include_active=True) == running
        await store.update_status("run", "success")
        assert await store.aggregate_tokens_by_thread("thread") == running


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_default_aggregate_keeps_completed_run_scope(backend, tmp_path):
    async with usage_store(backend, tmp_path) as store:
        for state, tokens in [("success", 10), ("error", 20), ("waiting_approval", 100),
                              ("timeout", 200), ("interrupted", 300)]:
            await store.put(state, thread_id="thread", status=state, model_name="offline")
            await store.update_run_completion(state, status=state, total_tokens=tokens)
        await store.put("other", thread_id="other-thread", status="waiting_approval")
        await store.update_run_completion("other", status="waiting_approval", total_tokens=1000)

        completed = await store.aggregate_tokens_by_thread("thread")
        # Timeout/cancellation still spent the recorded provider tokens.
        assert completed["total_tokens"] == 530
        assert completed["total_runs"] == 4
        active = await store.aggregate_tokens_by_thread("thread", include_active=True)
        assert active["total_tokens"] == 630
        assert active["total_runs"] == 5
