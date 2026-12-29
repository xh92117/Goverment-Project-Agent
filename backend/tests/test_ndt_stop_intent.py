"""A stop survives stale controller saves and precedes worker cleanup."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway import approval_service
from app.ndt.approval_store import ApprovalStore
from app.ndt.migrations import ensure_schema
from deerflow.runtime import RunManager, RunStatus


async def setup(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'stop.db'}")
    await ensure_schema(engine)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    store = ApprovalStore(sf, owner="owner", thread_id="thread", project_id="", run_id="run")
    await store.save(config={}, runtime={"stopped": False, "budget": 1})
    return engine, store


def test_concurrent_save_stop_and_restart_preserve_new_progress(tmp_path):
    async def run():
        engine, store = await setup(tmp_path)
        try:
            await asyncio.gather(store.request_stop(), store.save(config={}, runtime={"stopped": False, "budget": 2}))
            await store.save(config={"new": True}, runtime={"stopped": False, "budget": 3}, state="running")
            restarted = ApprovalStore(store.sf, owner="owner", thread_id="thread", project_id="", run_id="run")
            saved = await restarted.snapshot()
            assert saved["runtime"] == {"stopped": True, "budget": 3}
            assert saved["state"] == "interrupted" and saved["config"] == {"new": True}
            assert await restarted.execution_stopped()
            other = ApprovalStore(store.sf, owner="other", thread_id="thread", project_id="", run_id="run")
            with pytest.raises(KeyError):
                await other.request_stop()
            with pytest.raises(KeyError):
                await other.execution_stopped()
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("failure", [False, True])
def test_gateway_stop_is_durable_before_real_worker_cleanup(tmp_path, monkeypatch, failure):
    async def run():
        engine, store = await setup(tmp_path)
        manager = RunManager()
        record = await manager.create("thread", "ndt", user_id="owner")
        store.run_id = record.run_id
        await store.save(config={}, runtime={"stopped": False})
        cleaning, release = asyncio.Event(), asyncio.Event()

        async def worker():
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()

        await manager.attach_continuation(record, worker)
        await asyncio.sleep(0)
        monkeypatch.setattr(approval_service, "get_run_manager", lambda _: manager)
        monkeypatch.setattr(approval_service, "scoped_store", AsyncMock(return_value=store))
        monkeypatch.setattr(approval_service, "get_run_context", lambda _: SimpleNamespace(thread_store=SimpleNamespace(update_status=AsyncMock())))
        persist_stop = store.request_stop
        if failure:
            monkeypatch.setattr(store, "request_stop", AsyncMock(side_effect=OSError("private-storage-details")))
        task = asyncio.create_task(approval_service.cancel_execution(record, None, action="interrupt"))
        try:
            await asyncio.wait_for(cleaning.wait(), 2)
            snapshot = await store.snapshot()
            assert snapshot["runtime"]["stopped"] is (not failure)
            assert record.abort_event.is_set() and not task.done()
            release.set()
            if failure:
                with pytest.raises(HTTPException) as exc:
                    await task
                assert exc.value.status_code == 503 and "未知" in exc.value.detail
                assert "private-storage" not in exc.value.detail
            else:
                assert await task
            assert record.status == RunStatus.interrupted
            if failure:
                monkeypatch.setattr(store, "request_stop", persist_stop)
                assert await approval_service.cancel_execution(record, None, action="interrupt")
                assert await store.execution_stopped()
                assert (await store.snapshot())["state"] == "interrupted"
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await engine.dispose()
    asyncio.run(run())


def test_cancel_does_not_change_successful_snapshot(tmp_path, monkeypatch):
    async def run():
        engine, store = await setup(tmp_path)
        manager = RunManager()
        record = await manager.create("thread", "ndt", user_id="owner")
        await manager.set_status(record.run_id, RunStatus.success)
        lookup = AsyncMock(return_value=store)
        monkeypatch.setattr(approval_service, "get_run_manager", lambda _: manager)
        monkeypatch.setattr(approval_service, "scoped_store", lookup)
        try:
            assert not await approval_service.cancel_execution(record, None, action="interrupt")
            lookup.assert_not_awaited()
            assert (await store.snapshot())["runtime"]["stopped"] is False
        finally:
            await engine.dispose()
    asyncio.run(run())
