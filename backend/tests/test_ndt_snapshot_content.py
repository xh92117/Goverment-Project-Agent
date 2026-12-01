"""Private research bodies stay durable without repeating them in step writes."""

import asyncio
import copy
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, event, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.approvals import ApprovalRuntime
from app.ndt.migrations import ensure_schema
from app.ndt.models import NdtBase, NdtExecutionSnapshotRow, NdtResearchContentRow
from app.ndt.research import ResearchMiddleware, ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig


def store_for(engine, **scope):
    return ApprovalStore(async_sessionmaker(engine, expire_on_commit=False),
        **({"owner": "owner", "thread_id": "thread", "project_id": "project", "run_id": "run"} | scope))


def research_for(store):
    research = ResearchRun(ResearchBudgetConfig())
    control = ApprovalRuntime(store, config={"context": {"thread_id": store.thread_id}}, app_config=SimpleNamespace())
    control.research = research
    research.persist_budget = control.persist
    batch = research.begin(research_id=None, binding=(store.owner, store.thread_id, store.project_id, "expert", "role"),
        goals=["Synthetic status"], assignment="Synthetic status", limits={"web_search": 6, "web_fetch": 6})
    return research, control, batch


def test_worker_budget_saves_write_body_once_and_restore_every_source(tmp_path):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'steps.db'}")
        try:
            await ensure_schema(engine)
            writes = []

            @event.listens_for(engine.sync_engine, "before_cursor_execute")
            def observe(connection, cursor, statement, parameters, context, executemany):
                if statement.startswith(("INSERT", "UPDATE")) and any(table in statement for table in
                        ("ndt_execution_snapshots", "ndt_research_contents")):
                    writes.append([item for item in parameters if isinstance(item, str)])

            store = store_for(engine)
            research, control, batch = research_for(store)
            body = "Synthetic private body " + "x" * (60 * 1024)
            first = batch.source("https://example.com/first", body)
            second = batch.source("https://example.com/second", body, truncated=True)
            await control.initialize()

            async def worker():
                for index in range(20):
                    assert research.model_attempt(lead=False)
                    await research.persist_budget_reservation()
                    if index < 6:
                        assert batch.take("web_search") is None
                        await research.persist_budget_reservation()
                        batch.finish_call()
                    await control.persist()

            await asyncio.to_thread(lambda: asyncio.run(worker()))
            await control.finish_segment()
            await asyncio.to_thread(lambda: asyncio.run(control.settle("interrupted")))
            saved = await store.snapshot()
            assert saved["state"] == "interrupted"
            restored = ResearchRun.restore(research.config, saved["runtime"]["research"])
            assert restored.model_calls == 20
            assert restored.used["web_search"] == 6
            sources = restored.tasks[batch.task.research_id].evidence
            assert sources[first]["url"] != sources[second]["url"]
            assert sources[first]["content"] == sources[second]["content"] == body
            assert sources[second]["truncated"] is True
            assert sum(any(body in item for item in parameters) for parameters in writes) == 1
            # All real SQL binds, including the new immutable content insert.
            assert sum(len(item.encode()) for parameters in writes for item in parameters) < len(body.encode()) * 4
            async with store.sf() as session:
                assert len((await session.scalars(select(NdtResearchContentRow))).all()) == 1
                raw = await session.get(NdtExecutionSnapshotRow, store.run_id)
                assert all("content" not in source for source in store._research_sources(raw.runtime_json))
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_partial_missing_ref_in_multiple_sources_refuses_recovery(tmp_path):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'partial-refs.db'}")
        try:
            await ensure_schema(engine)
            store = store_for(engine)
            research, control, batch = research_for(store)
            batch.source("https://example.com/first", "The first synthetic source remains intact.")
            second = batch.source("https://example.com/second", "The second source loses its stored reference.")
            await control.initialize()
            async with store.sf() as session:
                row = await session.get(NdtExecutionSnapshotRow, store.run_id)
                invalid = copy.deepcopy(row.runtime_json)
                invalid["research"]["tasks"][batch.task.research_id]["evidence"][second].pop("__ndt_content_ref")
                row.runtime_json = invalid
                await session.commit()
            with pytest.raises(ApprovalConflict, match="格式不受支持"):
                await store.snapshot()
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("damage", ["missing", "null", "number", "object"])
def test_save_incomplete_logical_source_rejects_before_any_write(tmp_path, damage):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'incomplete.db'}")
        try:
            await ensure_schema(engine)
            store = store_for(engine)
            research, control, batch = research_for(store)
            batch.source("https://example.com/first", "The first complete source must not be newly inserted.")
            second = batch.source("https://example.com/second", "An incomplete second source invalidates the whole save.")
            runtime = {"research": research.export_state()}
            source = runtime["research"]["tasks"][batch.task.research_id]["evidence"][second]
            if damage == "missing":
                source.pop("content")
            else:
                source["content"] = {"null": None, "number": 123, "object": {"body": "unsupported"}}[damage]
            with pytest.raises(ApprovalConflict, match="必须提供完整正文"):
                await store.save(config={}, runtime=runtime)
            assert await store.snapshot() is None
            async with store.sf() as session:
                assert not (await session.scalars(select(NdtResearchContentRow))).all()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_existing_inline_snapshot_expands_and_migrates_without_erasing_history(tmp_path):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}")
        try:
            async with engine.begin() as connection:
                await connection.run_sync(lambda sync: NdtBase.metadata.create_all(sync,
                    tables=[table for table in NdtBase.metadata.tables.values() if table.name != "ndt_research_contents"]))
            store = store_for(engine)
            research, control, batch = research_for(store)
            first = batch.source("https://example.com/status", "Original synthetic status.")
            second = batch.source("https://example.com/status", "Changed synthetic status.")
            ledger = research.export_state()
            runtime = {"children": {}, "plans": {}, "research": ledger}
            async with store.sf() as session:
                session.add(NdtExecutionSnapshotRow(run_id=store.run_id, owner_user_id=store.owner,
                    thread_id=store.thread_id, project_id=store.project_id, runtime_json=runtime, config_json={}, state="waiting_approval"))
                await session.commit()
            # An old inline record is readable even before the new table exists.
            assert (await store.snapshot())["runtime"] == runtime
            result = await ensure_schema(engine)
            assert result.created_tables == ("ndt_research_contents",)
            assert (await ensure_schema(engine)).created_tables == ()
            await store.save(config={}, runtime=runtime, state="waiting_approval")
            snapshot = await store.snapshot()
            assert snapshot["runtime"] == runtime
            assert {first, second} == set(snapshot["runtime"]["research"]["tasks"][batch.task.research_id]["evidence"])
            assert snapshot["state"] == "waiting_approval"
            # A different conversation/owner/project/run cannot obtain the ledger.
            for changed in ({"owner": "other"}, {"thread_id": "other"}, {"project_id": "other"}, {"run_id": "other"}):
                assert await store_for(engine, **changed).snapshot() is None
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("damage", ["missing", "body", "owner_user_id", "thread_id", "project_id", "run_id"])
def test_missing_corrupt_or_cross_scope_content_refuses_recovery(tmp_path, damage):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'damaged.db'}")
        try:
            await ensure_schema(engine)
            store = store_for(engine)
            research, control, batch = research_for(store)
            batch.source("https://example.com/status", "Synthetic immutable source.")
            await control.initialize()
            async with store.sf() as session:
                if damage == "missing":
                    await session.execute(delete(NdtResearchContentRow))
                else:
                    await session.execute(update(NdtResearchContentRow).values(**{
                        "content" if damage == "body" else damage: "tampered"}))
                await session.commit()
            with pytest.raises(ApprovalConflict, match="正文缺失或损坏"):
                await store.snapshot()
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_snapshot_write_failure_rolls_back_new_body_and_stops_provider(tmp_path):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'atomic.db'}")
        try:
            await ensure_schema(engine)
            store = store_for(engine)
            research, control, batch = research_for(store)
            batch.source("https://example.com/status", "Original durable synthetic source.")
            await control.initialize()
            before = await store.snapshot()
            batch.source("https://example.com/status", "New source must not survive a failed snapshot.")
            entered = []

            async def provider(request):
                entered.append(True)

            def fail_snapshot(connection, cursor, statement, parameters, context, executemany):
                # Both the new body and the snapshot have been written, but
                # neither may survive a failure before their shared commit.
                if statement.startswith("INSERT INTO ndt_research_contents"):
                    raise RuntimeError("injected snapshot failure")

            event.listen(engine.sync_engine, "after_cursor_execute", fail_snapshot)
            try:
                with pytest.raises(RuntimeError, match="injected snapshot failure"):
                    await ResearchMiddleware(research).awrap_model_call(SimpleNamespace(runtime=SimpleNamespace(context={})), provider)
            finally:
                event.remove(engine.sync_engine, "after_cursor_execute", fail_snapshot)
            assert entered == []
            assert await store.snapshot() == before
            async with store.sf() as session:
                assert len((await session.scalars(select(NdtResearchContentRow))).all()) == 1
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_stop_and_cancel_keep_private_ledger_and_receipts(tmp_path):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'cancel.db'}")
        try:
            await ensure_schema(engine)
            store = store_for(engine)
            research, control, batch = research_for(store)
            batch.source("https://example.com/status", "Synthetic source survives stopped research.")
            await control.initialize()
            ledger = copy.deepcopy((await store.snapshot())["runtime"]["research"])
            proposal = {"options": [{"id": "once"}, {"id": "stop"}], "binding": {}, "arguments_hash": "hash"}
            first = await store.create("lead", proposal)
            second = await store.create("expert", proposal)
            await store.record_call("completed-write", phase_id="lead", tool_name="write_file", arguments_hash="hash",
                state="completed", response={"status": "succeeded"})
            await store.decide(first["approval_id"], revision=first["revision"], option_id="stop", idempotency_key="stop-once")
            assert (await store.get(second["approval_id"]))["state"] == "cancelled"
            saved = await store.snapshot()
            saved["runtime"]["stopped"] = True
            await store.cancel()
            await store.save(config=saved["config"], runtime=saved["runtime"], state="interrupted")
            stopped = await store.snapshot()
            assert stopped["runtime"]["stopped"] is True
            assert stopped["runtime"]["research"] == ledger
            assert (await store.receipt("completed-write"))["state"] == "completed"
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_concurrent_continuation_and_cancel_save_same_new_body(tmp_path):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'concurrent.db'}")
        try:
            await ensure_schema(engine)
            store = store_for(engine)
            await store.save(config={}, runtime={"children": {}})
            research, control, batch = research_for(store)
            batch.source("https://example.com/status", "Concurrent saves retain one synthetic body.")
            runtime = {"children": {}, "research": research.export_state()}
            await asyncio.gather(store.save(config={}, runtime=runtime),
                store_for(engine).save(config={}, runtime=runtime, state="interrupted"))
            assert (await store.snapshot())["runtime"] == runtime
            async with store.sf() as session:
                assert len((await session.scalars(select(NdtResearchContentRow))).all()) == 1
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_old_inline_reader_rejects_new_storage_format_before_research_restores(tmp_path):
    class InlineOnlyStore(ApprovalStore):
        # Exact pre-C9 snapshot method: keep the compatibility check distributable,
        # without depending on the developer's ignored before-source copies.
        async def snapshot(self):
            async with self.sf() as session:
                row = await session.scalar(select(NdtExecutionSnapshotRow).where(*self.scope(NdtExecutionSnapshotRow)))
                return None if row is None else {"state": row.state, "config": copy.deepcopy(row.config_json),
                    "runtime": copy.deepcopy(row.runtime_json), "revision": row.revision}

    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old-reader.db'}")
        try:
            await ensure_schema(engine)
            store = store_for(engine)
            research, control, batch = research_for(store)
            source = batch.source("https://example.com/status", "Legacy readers must reject referenced content.")
            expected = research.export_state()
            await store.save(config={}, runtime={"research": expected})
            old = InlineOnlyStore(store.sf, owner=store.owner, thread_id=store.thread_id,
                project_id=store.project_id, run_id=store.run_id)
            old_saved = (await old.snapshot())["runtime"]["research"]
            assert old_saved["version"] == 2
            with pytest.raises(ValueError, match="Unsupported research checkpoint"):
                ResearchRun.restore(research.config, old_saved)
            hydrated = (await store.snapshot())["runtime"]["research"]
            assert hydrated == expected
            restored = ResearchRun.restore(research.config, hydrated)
            assert restored.tasks[batch.task.research_id].evidence[source]["content"] == expected["tasks"][batch.task.research_id]["evidence"][source]["content"]
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("damage", ["unknown_version", "non_numeric_version", "boolean_version", "inline_version_with_refs", "ref_version_without_refs", "downgraded_missing_bodies", "mixed_inline_and_refs", "malformed_ref"])
def test_invalid_storage_version_or_ref_shape_refuses_recovery(tmp_path, damage):
    async def run():
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'format.db'}")
        try:
            await ensure_schema(engine)
            store = store_for(engine)
            research, control, batch = research_for(store)
            batch.source("https://example.com/status", "Synthetic format integrity source.")
            await control.initialize()
            async with store.sf() as session:
                row = await session.get(NdtExecutionSnapshotRow, store.run_id)
                invalid = copy.deepcopy(row.runtime_json)
                ledger = invalid["research"]
                source = next(iter(ledger["tasks"][batch.task.research_id]["evidence"].values()))
                if damage == "unknown_version":
                    ledger["version"] = 99
                elif damage == "non_numeric_version":
                    ledger["version"] = {"invalid": 2}
                elif damage == "boolean_version":
                    ledger["version"] = True
                elif damage == "inline_version_with_refs":
                    ledger["version"] = 1
                elif damage == "ref_version_without_refs":
                    source.pop("__ndt_content_ref")
                elif damage == "downgraded_missing_bodies":
                    ledger["version"] = 1
                    source.pop("__ndt_content_ref")
                elif damage == "mixed_inline_and_refs":
                    source["content"] = "Ambiguous inline content."
                else:
                    source["__ndt_content_ref"] = {"not": "a hash"}
                row.runtime_json = invalid
                await session.commit()
            with pytest.raises(ApprovalConflict, match="格式不受支持|引用损坏"):
                await store.snapshot()
        finally:
            await engine.dispose()

    asyncio.run(run())
