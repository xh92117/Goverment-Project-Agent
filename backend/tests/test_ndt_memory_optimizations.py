"""Offline checks for input pressure, deletion isolation and bounded processing."""

from types import SimpleNamespace

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import delete, select

from test_ndt_memory_engineering import archived_job, candidate, memory as memory
from app.ndt.memory.middleware import MemoryContextMiddleware
from app.ndt.memory.models import MemoryArchiveRow, MemoryAttemptRow, MemoryJobBatchRow, MemoryJobRow, MemoryScopeRow, MemoryTaskRow, MemoryVersionRow
from app.ndt.memory.service import MemoryService, delete_memory_resources
from app.ndt.migrations import SCHEMA_REVISION, upgrade_schema
from app.ndt.models import NdtSchemaRevisionRow
from deerflow.agents.context_budget import available_input, context_budget, count_input
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware


def test_known_counter_and_unknown_model_capacity():
    config = SimpleNamespace(max_input_tokens=64000, reserve_output_tokens=8192, safety_margin_tokens=2048)
    model = SimpleNamespace(profile={"max_input_tokens": 32000}, max_tokens=10000, custom_get_token_ids=lambda text: list(text))
    assert available_input(model, config) == 19952
    assert count_input("毫米", model) == (2, "model_estimate")
    assert count_input("毫米", SimpleNamespace(model_name="unknown-ndt-model")) == (6, "byte_upper_bound")
    assert context_budget(model, config, [HumanMessage("约束")])["used_tokens"] > 2


@pytest.mark.asyncio
async def test_input_pressure_overrides_keep_without_cutting_current_turn(memory):
    from langchain.agents import create_agent
    memory.config.engineering.max_input_tokens = 7000
    memory.config.engineering.reserve_output_tokens = 256
    memory.config.engineering.safety_margin_tokens = 0
    memory.config.max_injection_tokens = 100
    ctx = MemoryContextMiddleware(memory)
    compressor = AgentBaseSummarizationMiddleware(model=FakeMessagesListChatModel(responses=[AIMessage("保留精确约束与待办")]),
        trigger=("messages", 1000), keep=("messages", 20), trim_tokens_to_summarize=None, preserve_current_turn=True,
        archive_before_summarization=ctx.archive_before_compaction, summary_input_bytes_limit=100000)
    class OfflineModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self
    model = OfflineModel(responses=[AIMessage("本轮完成")])
    ctx.bind_budget(model, "保持当前轮", [], compressor)
    graph = create_agent(model, middleware=[ctx, compressor], system_prompt="保持当前轮")
    old = [HumanMessage("旧约束" * 400, id=f"old-{i}") for i in range(4)]
    current = HumanMessage("当前要求不可截断", id="current")
    call = AIMessage("", id="call", tool_calls=[{"name": "done", "id": "done", "args": {}}])
    receipt = ToolMessage("完整执行回执", id="receipt", tool_call_id="done")
    result = await graph.ainvoke({"messages": [*old, current, call, receipt]}, context={"thread_id": "t1"})
    assert any(message.name == "summary" for message in result["messages"])
    assert current in result["messages"] and receipt in result["messages"]
    assert result["ndt_context_budget"]["used_tokens"] < 6744
    async with memory.sf() as session:
        batches = (await session.scalars(select(MemoryArchiveRow))).all()
        assert {message.id for message in old} <= {item["message_id"] for batch in batches for item in batch.messages}


@pytest.mark.asyncio
async def test_archive_failure_prevents_emergency_replacement(memory):
    async def delayed(event):
        return False
    compressor = AgentBaseSummarizationMiddleware(model=FakeMessagesListChatModel(responses=[AIMessage("unused")]),
        trigger=("messages", 1000), keep=("messages", 20), preserve_current_turn=True,
        input_budget_check=lambda messages: True, archive_before_summarization=delayed)
    messages = [HumanMessage("旧原文", id="old"), HumanMessage("当前请求", id="current")]
    assert await compressor.abefore_model({"messages": messages}, SimpleNamespace(context={})) is None
    assert messages[0].content == "旧原文"


@pytest.mark.asyncio
async def test_emergency_chunks_fit_summary_capacity_and_keep_every_original(memory):
    from deerflow.agents.context_budget import input_payload
    archived = []
    async def archive(event):
        archived.extend(message.id for message in event.messages_to_summarize if message.name != "summary")
        return True
    model = FakeMessagesListChatModel(responses=[AIMessage("已归档历史的连续性摘要")])
    compressor = AgentBaseSummarizationMiddleware(model=model, trigger=("messages", 1000), keep=("messages", 20),
        summary_prompt="{messages}", trim_tokens_to_summarize=None, preserve_current_turn=True,
        archive_before_summarization=archive, summary_input_bytes_limit=6500,
        input_budget_check=lambda messages: count_input(input_payload(messages), model)[0] > 6500)
    old = [HumanMessage("旧约束" * 300, id=f"chunk-{i}") for i in range(6)]
    current = HumanMessage("当前要求", id="current")
    update = await compressor.abefore_model({"messages": [*old, current]}, SimpleNamespace(context={}))
    assert update and current in update["messages"]
    preserved = {message.id for message in update["messages"] if message.name != "summary"}
    assert {message.id for message in old} <= set(archived) | preserved
    assert count_input(input_payload(update["messages"][1:]), model)[0] <= 6500


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,resource", [("thread", "t1"), ("project", "p1")])
async def test_deletion_leaves_other_project_and_standalone_epoch_unchanged(memory, kind, resource):
    others = [MemoryService(memory.sf, owner=memory.policy.owner, project_id="p2", thread_id="t3", config=memory.config),
        MemoryService(memory.sf, owner=memory.policy.owner, project_id="", thread_id="s1", config=memory.config)]
    for service in others:
        await service.begin_task("unrelated", archive_required=True)
    epochs = [await service.context_epoch() for service in others]
    original = await memory.context_epoch()
    await delete_memory_resources(memory.sf, owner=memory.policy.owner, kind=kind, resource_id=resource)
    assert [await service.context_epoch() for service in others] == epochs
    async with memory.sf() as session:
        assert (await session.get(MemoryScopeRow, memory.scope_id)).epoch == original + 1
    await delete_memory_resources(memory.sf, owner=memory.policy.owner, kind=kind, resource_id=resource)
    assert [await service.context_epoch() for service in others] == epochs


@pytest.mark.asyncio
async def test_dream_drains_oldest_windows_and_freezes_reviewed_coverage(memory):
    for i in range(23):
        await memory.archive([HumanMessage(f"第 {i} 条原约束", id=f"batch-{i}")])
    ids = [await memory.dream() for _ in range(3)]
    assert len(set(ids)) == 3
    async with memory.sf() as session:
        manifests = [(await session.get(MemoryJobRow, job)).manifest["batches"] for job in ids]
        assert [len(refs) for refs in manifests] == [10, 10, 3]
        assert len({ref["batch_id"] for refs in manifests for ref in refs}) == 23
        batches = (await session.scalars(select(MemoryArchiveRow).order_by(MemoryArchiveRow.recorded_at, MemoryArchiveRow.batch_id))).all()
        assert [ref["batch_id"] for ref in manifests[0]] == [batch.batch_id for batch in batches[:10]]
    assert await memory.dream() in ids  # No fresh work does not repeat original batches.


@pytest.mark.asyncio
async def test_background_input_excludes_unrelated_memories_and_releases_unstarted_budget(memory):
    receipt, claim = await archived_job(memory, text="桥梁毫米约束")
    await memory.finish(claim, candidate(receipt, text="桥梁毫米约束"))
    async with memory.sf() as session:
        current = await session.scalar(select(MemoryVersionRow).where(MemoryVersionRow.current.is_(True)))
        for i in range(50):
            row = MemoryVersionRow(**{column.name: getattr(current, column.name) for column in MemoryVersionRow.__table__.columns})
            row.memory_id, row.change_id, row.content = f"unrelated-{i}", f"unrelated-change-{i}", "无关的软件偏好"
            session.add(row)
        await session.commit()
    await memory.archive([HumanMessage("桥梁毫米新约束", id="next")])
    await memory.dispatch()
    next_claim = await memory.claim()
    assert next_claim and len(next_claim["input"]["memories"]) == 1
    assert next_claim["input"]["memories"][0]["memory_id"] == current.memory_id
    await memory.finish(next_claim, error="worker_interrupted")
    async with memory.sf() as session:
        attempt = await session.get(MemoryAttemptRow, (next_claim["job_id"], next_claim["generation"]))
        assert not attempt.reserved


@pytest.mark.asyncio
async def test_v2_backfills_fixed_sources_and_daily_reservations_once(memory):
    _, claim = await archived_job(memory)
    await memory.mark_model_started(claim)
    engine = memory.sf.kw["bind"]
    async with memory.sf() as session:
        await session.execute(delete(MemoryAttemptRow))
        await session.execute(delete(MemoryJobBatchRow))
        await session.execute(delete(NdtSchemaRevisionRow).where(NdtSchemaRevisionRow.revision == SCHEMA_REVISION))
        await session.commit()
    assert (await upgrade_schema(engine)).revision_recorded
    assert not (await upgrade_schema(engine)).revision_recorded
    async with memory.sf() as session:
        assert len((await session.scalars(select(MemoryJobBatchRow))).all()) == 1
        assert (await session.get(MemoryAttemptRow, (claim["job_id"], claim["generation"]))).reserved


@pytest.mark.asyncio
async def test_context_preview_reports_missing_chat_model_after_scope_validation(memory, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from app.gateway.routers import memory_engineering as routes
    from app.ndt import agent
    from deerflow.config.app_config import AppConfig

    config = AppConfig(sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"}, memory=memory.config)
    monkeypatch.setattr(routes, "get_session_factory", lambda: memory.sf)
    monkeypatch.setattr(routes, "get_app_config", lambda: config)
    monkeypatch.setattr(agent, "get_session_factory", lambda: memory.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *args, **kwargs: SimpleNamespace(model=None))
    app = FastAPI()
    app.include_router(routes.router)
    async with AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test") as client:
        url = "/api/memory/engineering/context"
        missing = await client.post(url, json={"project_id": "p1", "draft": "当前输入"})
        assert missing.status_code == 503
        assert missing.json()["detail"]["code"] == "NO_CHAT_MODEL"
        assert (await client.post(url, json={"project_id": "p1", "model_name": "removed"})).status_code == 422
        assert (await client.post(url, json={"project_id": "foreign"})).status_code == 404


@pytest.mark.asyncio
async def test_preview_reads_current_checkpoint_without_mutating_tasks_and_checks_owner(memory, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.gateway.routers import memory_engineering as routes
    from app.ndt import agent
    model = SimpleNamespace(model_name="offline-unknown", profile={})
    from deerflow.config.summarization_config import SummarizationConfig
    config = SimpleNamespace(models=[model], memory=memory.config, summarization=SummarizationConfig(enabled=True), get_model_config=lambda name: None)
    monkeypatch.setattr(routes, "get_session_factory", lambda: memory.sf)
    monkeypatch.setattr(routes, "get_app_config", lambda: config)
    monkeypatch.setattr(agent, "make_ndt_agent", lambda *args, **kwargs: (model, "实际系统规则", []))
    class Checkpoint:
        reads = 0
        async def aget_tuple(self, config):
            self.reads += 1
            return SimpleNamespace(checkpoint={"channel_values": {"messages": [HumanMessage("有限工作摘要", name="summary")]}})
    checkpoint = Checkpoint()
    app = FastAPI()
    app.include_router(routes.router)
    app.state.checkpointer = checkpoint
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        payload = {"thread_id": "t1", "project_id": "p1", "draft": "当前输入"}
        before = (await client.post("/api/memory/engineering/context", json=payload)).json()
        after = (await client.post("/api/memory/engineering/context", json={**payload, "draft": "当前输入" * 10})).json()
        assert after["used_tokens"] > before["used_tokens"] > 0
        assert before["input_limit"] == 250208 and before["count_method"] == "byte_upper_bound"
        assert (await client.post("/api/memory/engineering/context", json={**payload, "thread_id": "foreign"})).status_code == 404
        assert checkpoint.reads == 2
    async with memory.sf() as session:
        assert len((await session.scalars(select(MemoryTaskRow))).all()) == 1


@pytest.mark.asyncio
async def test_worker_slow_scope_does_not_block_another_scope(memory, monkeypatch):
    import asyncio
    from app.ndt.memory.worker import MemoryWorker
    sibling = MemoryService(memory.sf, owner=memory.policy.owner, project_id="p2", thread_id="t3", config=memory.config)
    await sibling.begin_task("sibling", archive_required=True)
    await sibling.archive([HumanMessage("其他项目约束", id="sibling-user")])
    await memory.archive([HumanMessage("当前项目约束", id="first-user")])
    started, both_started = [], asyncio.Event()
    async def blocked(service, claim):
        started.append(service.scope_id)
        if len(started) == 2:
            both_started.set()
        await both_started.wait()
        await service.finish(claim, {"candidates": []})
    worker = MemoryWorker(memory.sf, SimpleNamespace(memory=memory.config))
    monkeypatch.setattr(worker, "process", blocked)
    await worker.start()
    try:
        await asyncio.wait_for(both_started.wait(), timeout=5)
        assert set(started) == {memory.scope_id, sibling.scope_id}
    finally:
        await worker.close()
