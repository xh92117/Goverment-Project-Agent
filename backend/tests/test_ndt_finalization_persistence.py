"""The final delivery survives real SQLite failures without replaying business work."""

import asyncio
import hashlib
import json
import sqlite3

import pytest
from langchain_core.messages import AIMessage
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from deerflow.persistence.models.run_event import RunEventRow
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.runtime.events.store.db import DbRunEventStore
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.runs.delivery import DeliveryUnavailableError, read_delivery
from deerflow.runtime.runs.manager import PersistenceRetryPolicy, RunManager
from deerflow.runtime.runs.schemas import RunStatus


PARTIAL = {"status": "partial", "goals": [
    {"goal_id": "one", "status": "completed"}, {"goal_id": "two", "status": "gap"},
]}


@pytest.fixture
async def storage(tmp_path):
    path = tmp_path / "finalization.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", connect_args={"timeout": 0.01})
    async with engine.begin() as connection:
        await connection.run_sync(RunRow.__table__.create)
        await connection.run_sync(RunEventRow.__table__.create)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield path, engine, factory, RunRepository(factory), DbRunEventStore(factory)
    finally:
        await engine.dispose()


def manager_for(repository):
    return RunManager(repository, delivery_protocol_version=1, persistence_retry_policy=PersistenceRetryPolicy(
        max_attempts=5, initial_delay=0.02, max_delay=0.05,
    ))


@pytest.mark.anyio
async def test_exact_long_answer_and_partial_outcome_survive_reload_without_duplicate(storage):
    _, _, _, repository, events = storage
    manager = manager_for(repository)
    record = await manager.create("thread", "ndt", user_id="default", metadata={"keep": "value"})
    await manager.set_status(record.run_id, RunStatus.running)
    answer = AIMessage(id="verified-answer", content="已确认的结果。\n" * 600)
    await manager.finalize_delivery(record, events, status=RunStatus.success, message=answer, business_outcome=PARTIAL)
    first = await read_delivery(record, events)
    assert first["message"]["content"]["content"] == answer.content
    assert first["ndt_delivery"]["content_hash"] == hashlib.sha256(answer.content.encode()).hexdigest()
    assert record.metadata["ndt_business_outcome"] == PARTIAL
    assert record.metadata["keep"] == "value"

    # The same finalization may be retried after a response is lost.
    await manager.finalize_delivery(record, events, status=RunStatus.success, message=answer, business_outcome=PARTIAL)
    restored = await manager_for(repository).get(record.run_id)
    assert restored.status == RunStatus.success
    assert await read_delivery(restored, events) == first
    messages = await events.list_messages_by_run("thread", record.run_id, limit=100, user_id="default")
    assert sum(row["content"].get("content") == answer.content for row in messages) == 1


@pytest.mark.anyio
async def test_committed_delivery_recovers_after_process_dies_before_terminal_status(storage, monkeypatch):
    _, _, _, repository, events = storage
    manager = manager_for(repository)
    record = await manager.create("thread", "ndt", user_id="default")
    await manager.set_status(record.run_id, RunStatus.running)
    original = repository.update_status

    class SimulatedProcessDeath(BaseException):
        pass

    async def die_before_status(run_id, status, **kwargs):
        if status == "success":
            raise SimulatedProcessDeath()
        return await original(run_id, status, **kwargs)

    monkeypatch.setattr(repository, "update_status", die_before_status)
    with pytest.raises(SimulatedProcessDeath):
        await manager.finalize_delivery(record, events, status=RunStatus.success,
                                        message=AIMessage(id="final", content="实际保存的答复"), business_outcome=PARTIAL)
    assert (await repository.get(record.run_id, user_id="default"))["status"] == "running"
    monkeypatch.setattr(repository, "update_status", original)
    restarted = manager_for(repository)
    reloaded = await restarted.get(record.run_id)
    await restarted.reconcile_delivery(reloaded, events)
    assert reloaded.status == RunStatus.success
    assert reloaded.metadata["ndt_business_outcome"] == PARTIAL
    receipt = await read_delivery(reloaded, events)
    assert receipt["message"]["content"]["content"] == "实际保存的答复"
    await restarted.reconcile_delivery(reloaded, events)
    assert await read_delivery(reloaded, events) == receipt


@pytest.mark.anyio
async def test_tampered_persisted_answer_cannot_be_confirmed(storage):
    _, _, factory, repository, events = storage
    manager = manager_for(repository)
    record = await manager.create("thread", "ndt", user_id="default")
    await manager.finalize_delivery(record, events, status=RunStatus.success,
                                    message=AIMessage(id="final", content="已核验正文"))
    receipt = await read_delivery(record, events)
    async with factory() as session, session.begin():
        row = (await session.execute(select(RunEventRow).where(
            RunEventRow.run_id == record.run_id, RunEventRow.seq == receipt["ndt_delivery"]["final_message_seq"],
        ))).scalar_one()
        content = json.loads(row.content)
        content["content"] = "被替换的正文"
        row.content = json.dumps(content, ensure_ascii=False)
    with pytest.raises(DeliveryUnavailableError):
        await read_delivery(await manager_for(repository).get(record.run_id), events)


@pytest.mark.anyio
@pytest.mark.parametrize("event_store", [None, "volatile"])
async def test_missing_durable_event_store_never_claims_persisted_delivery(storage, event_store):
    _, _, _, repository, _ = storage
    manager = manager_for(repository)
    record = await manager.create("thread", "ndt", user_id="default")
    events = MemoryRunEventStore() if event_store == "volatile" else None
    await manager.finalize_delivery(record, events, status=RunStatus.success,
                                    message=AIMessage(id="final", content="仍未落盘"))
    assert record.metadata["ndt_delivery"]["state"] == "unknown"
    assert record.status != RunStatus.success
    stored = await repository.get(record.run_id, user_id="default")
    assert stored["metadata"]["ndt_delivery"]["state"] == "unknown"


@pytest.mark.anyio
async def test_old_telemetry_cannot_rewrite_finalized_lifecycle_or_outcome(storage):
    _, _, _, repository, events = storage
    manager = manager_for(repository)
    record = await manager.create("thread", "ndt", user_id="default")
    await manager.finalize_delivery(record, events, status=RunStatus.success,
                                    message=AIMessage(id="final", content="部分成果"), business_outcome=PARTIAL)
    delivery = dict(record.metadata["ndt_delivery"])
    await manager.update_run_completion(record.run_id, status="running", total_tokens=123)
    reloaded = await manager_for(repository).get(record.run_id)
    assert reloaded.status == RunStatus.success
    assert reloaded.metadata["ndt_delivery"] == delivery
    assert reloaded.metadata["ndt_business_outcome"] == PARTIAL


@pytest.mark.anyio
async def test_real_sqlite_writer_lock_is_retried_before_delivery_is_confirmed(storage):
    path, engine, _, repository, events = storage
    manager = manager_for(repository)
    record = await manager.create("thread", "ndt", user_id="default")
    await manager.set_status(record.run_id, RunStatus.running)
    saw_busy = asyncio.Event()

    @event.listens_for(engine.sync_engine, "handle_error")
    def notice_busy(context):
        error = context.original_exception
        if isinstance(error, sqlite3.DatabaseError) and getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
            saw_busy.set()

    lock = sqlite3.connect(path, isolation_level=None, timeout=0.01)
    lock.execute("BEGIN IMMEDIATE")
    task = asyncio.create_task(manager.finalize_delivery(record, events, status=RunStatus.success,
                                                        message=AIMessage(id="final", content="锁释放后可读")))
    try:
        await asyncio.wait_for(saw_busy.wait(), 5)
        assert record.status == RunStatus.running
        assert record.metadata["ndt_delivery"]["state"] != "persisted"
        lock.commit()
        await asyncio.wait_for(task, 5)
    finally:
        lock.close()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert record.status == RunStatus.success
    assert (await read_delivery(record, events))["message"]["content"]["content"] == "锁释放后可读"


@pytest.mark.anyio
async def test_client_cannot_seed_a_completed_delivery_certificate(storage):
    _, _, _, repository, _ = storage
    record = await manager_for(repository).create("thread", "ndt", user_id="default", metadata={"ndt_delivery": {
        "protocol_version": 1, "revision": 999, "state": "persisted", "final_message_seq": 999,
        "final_message_id": "forged", "content_hash": "0" * 64,
    }})
    assert record.metadata["ndt_delivery"]["state"] == "pending"
    assert record.metadata["ndt_delivery"]["revision"] == 1
    assert not record.metadata["ndt_delivery"].get("final_message_id")
