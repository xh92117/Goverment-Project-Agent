"""Offline contract and failure-boundary checks; never calls a paid model."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import jsonschema
from app.ndt import worker_runner
import pytest
import pytest_asyncio
from langchain_core.messages import AIMessage, HumanMessage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ndt.memory.contracts import GetArchiveRequest, GetMemoryRequest, GetRequest, SearchRequest
from app.ndt.memory.middleware import MemoryContextMiddleware
from app.ndt.memory.models import MemoryArchiveRow, MemoryEventRow, MemoryJobRow, MemoryScopeRow, MemoryTaskRow, MemoryVersionRow
from app.ndt.memory.service import MemoryError, MemoryService, delete_memory_resources
from app.ndt.migrations import upgrade_schema
from app.ndt.models import NdtProjectProfileRow
from deerflow.config.memory_config import MemoryConfig
from deerflow.persistence.base import Base
from deerflow.persistence.thread_meta.model import ThreadMetaRow
from deerflow.runtime.user_context import require_current_user

CONTRACT = json.loads((Path(__file__).resolve().parents[2] / "docs/ndt/memory-tool-contract-v1.schema.json").read_text(encoding="utf-8"))


@pytest_asyncio.fixture
async def memory(tmp_path, monkeypatch):
    from deerflow.agents.memory import project
    from deerflow.config.paths import Paths

    monkeypatch.setattr(project, "get_paths", lambda: Paths(tmp_path / "runtime"))
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: Paths(tmp_path / "runtime"))
    engine = create_async_engine("sqlite+aiosqlite:///" + (tmp_path / "memory.db").as_posix())
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await upgrade_schema(engine)
    sf = async_sessionmaker(engine, expire_on_commit=False)
    owner = str(require_current_user().id)
    async with sf() as session:
        for user, project in ((owner, "p1"), (owner, "p2"), ("other", "p1")):
            session.add(NdtProjectProfileRow(owner_user_id=user, project_id=project, project_type="ndt", metadata_schema_version="1"))
        for thread_id, project_id, user in (("t1", "p1", owner), ("t2", "p1", owner), ("t3", "p2", owner),
            ("s1", "", owner), ("s2", "", owner), ("foreign", "p1", "other")):
            session.add(ThreadMetaRow(thread_id=thread_id, user_id=user, assistant_id="ndt", metadata_json={"project_id": project_id}))
        await session.commit()
    config = MemoryConfig(engineering={"archive_enabled": True, "recall_enabled": True, "lifecycle_enabled": True,
        "extraction_enabled": True, "distillation_enabled": True, "dormant_after_tasks": 2, "active_capacity": 2})
    service = MemoryService(sf, owner=owner, project_id="p1", thread_id="t1", config=config)
    await service.begin_task("task1", archive_required=True)
    yield service
    await engine.dispose()


def test_required_api_version_and_strict_defaults():
    with pytest.raises(ValueError):
        SearchRequest.model_validate({"query": "桥梁"})
    assert SearchRequest.model_validate({"api_version": "memory.v1", "query": "桥梁"}).limit == 5
    with pytest.raises(ValueError):
        SearchRequest.model_validate({"api_version": "memory.v1", "query": "桥梁", "cursor": None})


@pytest.mark.asyncio
async def test_legacy_migration_and_deleted_backup_cannot_resurrect(memory):
    from deerflow.agents.memory.project import get_project_memory_storage

    storage = get_project_memory_storage()
    legacy = {"scope": {"projectId": "p1"}, "confirmedFacts": [{"id": "fact", "content": "经人工确认的项目背景"}],
        "workingAssumptions": [{"id": "assumption", "content": "等待核验"}], "workflowState": {"stage": "draft"}}
    assert storage.save(legacy, "p1", user_id=memory.policy.owner)
    path = storage.file_path("p1", user_id=memory.policy.owner)
    frozen = path.read_bytes()
    await memory.migrate_legacy()
    await memory.migrate_legacy()
    async with memory.sf() as session:
        versions = (await session.scalars(select(MemoryVersionRow))).all()
        assert len(versions) == 3
        assert all(row.provenance_status == "legacy_source" for row in versions)
        assert any(row.confirmation == "confirmed" for row in versions)
    assert next(path.parent.glob("memory.pre-engineering.*.json")).read_bytes() == frozen
    await delete_memory_resources(memory.sf, owner=memory.policy.owner, kind="thread", resource_id="t1")
    assert not path.exists() and not list(path.parent.glob("memory.pre-engineering.*.json"))
    path.write_bytes(frozen)  # Simulated old JSON restore, without clearing the deletion marker.
    assert storage.load("p1", user_id=memory.policy.owner)["confirmedFacts"] == []
    assert not storage.save(legacy, "p1", user_id=memory.policy.owner)
    sibling = MemoryService(memory.sf, owner=memory.policy.owner, project_id="p1", thread_id="t2", config=memory.config)
    await sibling.begin_task("afterdelete", archive_required=True)
    await sibling.migrate_legacy()
    assert (await sibling.status())["active"] == 0


@pytest.mark.asyncio
async def test_readonly_start_creates_no_task_or_sequence(memory, monkeypatch):
    before = (await memory.status())["task_seq"]
    monkeypatch.setattr(memory, "preferences", lambda: memory.config.model_copy(update={"enabled": False}))
    context = MemoryContextMiddleware(memory)
    await context.abefore_agent({"messages": [HumanMessage("只读毫米", id="readonly")]}, SimpleNamespace(context={}))
    assert not context.archive_required
    assert (await memory.status())["task_seq"] == before
    async with memory.sf() as session:
        assert len((await session.scalars(select(MemoryTaskRow))).all()) == 1


@pytest.mark.asyncio
async def test_epoch_fences_memory_already_in_summary(memory):
    from sqlalchemy import update

    epoch = await memory.context_epoch()
    async with memory.sf() as session:
        await session.execute(update(MemoryScopeRow).values(epoch=MemoryScopeRow.epoch+1))
        await session.commit()
    context = MemoryContextMiddleware(memory)
    with pytest.raises(RuntimeError, match="记忆范围已变更"):
        await context.abefore_agent({"messages": [HumanMessage("包含旧记忆的摘要", name="summary"), HumanMessage("继续", id="next")],
            "ndt_memory_epoch": epoch}, SimpleNamespace(context={}))


@pytest.mark.asyncio
async def test_worker_memory_checks_epoch_on_approval_resume_loop(memory, monkeypatch):
    from test_ndt_orchestration import config
    from test_ndt_review_20260917 import CaptureModel

    from app.ndt import agent
    from app.ndt.approval_store import ApprovalStore
    from app.ndt.approvals import ApprovalRuntime
    from deerflow.config.agents_config import AgentConfig

    cfg = config()
    cfg.memory = memory.config
    cfg.subagents.approvals.enabled = True
    owner, project_id, thread_id = memory.policy.owner, memory.policy.project_id, memory.policy.thread_id
    scope = {"context": {"project_id": project_id, "thread_id": thread_id}}
    store = ApprovalStore(memory.sf, owner=owner, project_id=project_id, thread_id=thread_id, run_id="report-resume")
    epoch = await memory.context_epoch()
    restored = ApprovalRuntime(store, config=scope, app_config=cfg, saved={"ndt_memory_epoch": epoch})
    monkeypatch.setattr(agent, "get_session_factory", lambda: memory.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda _: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **kw: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **kw: CaptureModel(responses=[AIMessage("offline")]))
    monkeypatch.setattr(agent, "external_tools", lambda _: [])
    monkeypatch.setattr(agent, "_create_summarization_middleware", lambda **kw: None)
    agent.make_ndt_agent({"context": {**scope["context"], "__ndt_approval_runtime": restored}}, app_config=cfg)

    async def read_epoch():
        assert asyncio.get_running_loop() is restored.loop
        return epoch

    monkeypatch.setattr(memory, "context_epoch", read_epoch)
    # Checkpoint continuation enters the pending tool before the fresh lead's abefore_agent.
    worker = MemoryContextMiddleware(memory, parent=restored.review_memory, lead=False)
    state = await asyncio.to_thread(asyncio.run, worker.abefore_agent({"messages": []}, SimpleNamespace(context={})))
    assert state == {"ndt_memory_epoch": epoch}


@pytest.mark.asyncio
async def test_time_validity_is_source_bound_and_distinct_from_recorded_time(memory):
    text = "桥梁约束自2026-10-01T00:00:00Z起生效，使用毫米。"
    receipt, claim = await archived_job(memory, text=text)
    assert await memory.finish(claim, candidate(receipt, text=text, valid_time={"since": "2026-10-01T00:00:00Z"}))
    result = await memory.call(SearchRequest(api_version="memory.v1", query="毫米", targets=["memory"],
        time_range={"until": "2026-09-30T00:00:00Z"}, max_output_tokens=4096), request_id="beforevalid")
    assert result["data"]["items"] == []
    result = await memory.call(SearchRequest(api_version="memory.v1", query="毫米", targets=["memory"],
        time_range={"since": "2026-10-02T00:00:00Z"}, max_output_tokens=4096), request_id="valid")
    assert len(result["data"]["items"]) == 1
    jsonschema.validate(result, CONTRACT)


@pytest.mark.asyncio
async def test_http_scope_checks_and_personal_policy_fences(memory, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.gateway.routers import memory_engineering as routes

    monkeypatch.setattr(routes, "get_session_factory", lambda: memory.sf)
    monkeypatch.setattr(routes, "get_app_config", lambda: SimpleNamespace(memory=memory.config))
    app = FastAPI()
    app.include_router(routes.router)
    receipt = await memory.archive([HumanMessage("毫米约束", id="source")])
    epoch = await memory.context_epoch()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        base = "/api/memory/engineering"
        foreign = await client.get(base + "/threads/foreign/status")
        unknown = await client.get(base + "/threads/missing/status")
        assert foreign.status_code == unknown.status_code == 404 and foreign.json() == unknown.json()
        request = {"api_version": "memory.v1", "target_type": "archive_batch", "batch_id": receipt["batch_id"],
            "expected_content_hash": receipt["content_hash"], "max_output_tokens": 4096}
        response = await client.post(base + "/threads/t3/get", json=request)
        assert response.status_code == 200 and response.json()["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"
        response = await client.patch(base + "/config", json={"enabled": False, "injection_enabled": True})
        assert response.status_code == 200 and response.json()["enabled"] is False
        assert response.json()["injection_enabled"] is True
    assert await memory.context_epoch() > epoch


@pytest.mark.asyncio
async def test_worker_truncation_retry_and_provider_attempt_accounting(memory, monkeypatch):
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from deerflow.config.app_config import AppConfig
    from deerflow.config.model_config import ModelConfig
    from app.ndt.memory import worker

    receipt, claim = await archived_job(memory)
    model = FakeMessagesListChatModel(responses=[AIMessage(content='{"candidates": []}', response_metadata={"finish_reason": "length"},
        usage_metadata={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15})])
    app_config = AppConfig(models=[ModelConfig(name="offline", use="langchain_openai:ChatOpenAI", model="offline")],
        memory=memory.config, sandbox={"use": "deerflow.sandbox.local:LocalSandboxProvider"})
    monkeypatch.setattr(worker, "create_chat_model", lambda **kwargs: model)
    await worker.MemoryWorker(memory.sf, app_config).process(memory, claim)
    status = await memory.status()
    assert status["jobs"][0]["reason"] == "incomplete_response"
    assert status["jobs"][0]["state"] == "retry_wait"
    assert status["jobs"][0]["usage"][0]["billable_calls"] == 1
    assert status["jobs"][0]["usage"][0]["tokens"]["total_tokens"] == 15


async def archived_job(service, *, text="桥梁检测约束：使用毫米单位", suffix="1"):
    receipt = await service.archive([HumanMessage(text, id="u" + suffix), AIMessage("待核验", id="a" + suffix)])
    await service.dispatch()
    claim = await service.claim()
    assert claim
    return receipt, claim


def candidate(receipt, *, text="桥梁检测约束：使用毫米单位", suffix="1", **extra):
    return {"candidates": [{"content": text, "quote": text, "batch_id": receipt["batch_id"], "message_id": "u" + suffix, **extra}]}


@pytest.mark.asyncio
async def test_archive_outbox_inbox_idempotent_and_immutable(memory):
    messages = [HumanMessage("桥梁约束", id="u1"), AIMessage("待核验", id="a1")]
    first = await memory.archive(messages)
    messages[0].content = "changed"
    with pytest.raises(MemoryError, match="VERSION_CONFLICT"):
        await memory.archive(messages)
    await memory.dispatch()
    await memory.dispatch()
    async with memory.sf() as session:
        assert len((await session.scalars(select(MemoryJobRow))).all()) == 1
        row = await session.get(MemoryArchiveRow, first["batch_id"])
        assert row.messages[0]["content"] == "桥梁约束"


@pytest.mark.asyncio
async def test_sequence_concurrent_retry_and_restart(memory):
    async def begin(identity):
        service = MemoryService(memory.sf, owner=memory.policy.owner, project_id="p1", thread_id="t1", config=memory.config)
        return (await service.begin_task(identity, archive_required=True)).task_seq
    sequences = await asyncio.gather(*[begin("shared") for _ in range(4)])
    assert len(set(sequences)) == 1
    sequences = await asyncio.gather(*[begin("task" + str(index)) for index in range(10, 15)])
    assert len(set(sequences)) == 5
    assert min(sequences) > 1
    assert await begin("shared") < max(sequences)


@pytest.mark.asyncio
async def test_scope_isolation_and_cross_thread_project_recall(memory):
    receipt, claim = await archived_job(memory)
    await memory.finish(claim, candidate(receipt))
    for owner, project, thread, expected in ((memory.policy.owner, "p1", "t2", True),
        (memory.policy.owner, "p2", "t3", False), ("other", "p1", "foreign", False),
        (memory.policy.owner, "", "s1", False)):
        service = MemoryService(memory.sf, owner=owner, project_id=project, thread_id=thread, config=memory.config)
        await service.begin_task("scope-task", archive_required=True)
        result = await service.call(SearchRequest(api_version="memory.v1", query="毫米", max_output_tokens=4096), request_id="search1")
        assert bool(result["data"]["items"]) is expected
        result = await service.call(GetArchiveRequest(api_version="memory.v1", target_type="archive_batch", batch_id=receipt["batch_id"], expected_content_hash=receipt["content_hash"], max_output_tokens=4096), request_id="get1")
        assert result["ok"] is expected
        if not expected:
            assert result["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"


@pytest.mark.asyncio
async def test_standalone_no_global_fallback(memory):
    one = MemoryService(memory.sf, owner=memory.policy.owner, project_id="", thread_id="s1", config=memory.config)
    two = MemoryService(memory.sf, owner=memory.policy.owner, project_id="", thread_id="s2", config=memory.config)
    await one.begin_task("s", archive_required=True)
    await two.begin_task("s", archive_required=True)
    await one.archive([HumanMessage("独立约束", id="suser")])
    result = await two.call(SearchRequest(api_version="memory.v1", query="独立约束", max_output_tokens=4096), request_id="squery")
    assert result["data"]["items"] == []


@pytest.mark.asyncio
async def test_contract_search_get_and_cursor_query_binding(memory):
    for index in range(3):
        await memory.archive([HumanMessage("约束：毫米 " + str(index), id="msg" + str(index))])
    result = await memory.call(SearchRequest(api_version="memory.v1", query="毫米", limit=1, max_output_tokens=4096), request_id="page1")
    jsonschema.validate(result, CONTRACT)
    cursor = result["data"]["next_cursor"]
    assert cursor
    result = await memory.call(SearchRequest(api_version="memory.v1", query="其他", limit=1, cursor=cursor, max_output_tokens=4096), request_id="badpage")
    assert result["error"]["code"] == "CURSOR_INVALID"
    result = await memory.call(SearchRequest(api_version="memory.v1", query="毫米", limit=1, cursor=cursor, max_output_tokens=4096), request_id="page2")
    hit = result["data"]["items"][0]
    jsonschema.validate(result, CONTRACT)
    result = await memory.call(GetArchiveRequest(api_version="memory.v1", target_type="archive_batch", batch_id=hit["batch_id"], expected_content_hash=hit["content_hash"], max_output_tokens=4096), request_id="read")
    jsonschema.validate(result, CONTRACT)
    assert result["data"]["messages"]


@pytest.mark.asyncio
async def test_valid_empty_receipt_vs_invalid_and_budget_wait(memory):
    receipt, claim = await archived_job(memory)
    assert await memory.finish(claim, {"candidates": []})
    status = await memory.status()
    assert status["jobs"][0]["receipt"]["no_change"]
    await memory.archive([HumanMessage("下个批次", id="next")])
    await memory.dispatch()
    memory.config.engineering.background_calls_per_day = 0
    assert await memory.claim() is None
    status = await memory.status()
    waiting = next(row for row in status["jobs"] if row["state"] == "waiting_budget")
    assert waiting["attempts"] == 0


@pytest.mark.asyncio
async def test_late_attempt_rejected_and_usage_settled(memory):
    receipt, old = await archived_job(memory)
    async with memory.sf() as session:
        row = await session.get(MemoryJobRow, old["job_id"])
        row.lease_until = "2000-01-01T00:00:00+00:00"
        await session.commit()
    newer = await memory.claim()
    assert newer["generation"] > old["generation"]
    assert not await memory.finish(old, candidate(receipt), usage={"total_tokens": 123})
    assert await memory.finish(newer, {"candidates": []})
    status = await memory.status()
    assert status["jobs"][0]["usage"][0]["tokens"]["total_tokens"] == 123
    assert status["active"] == 0


@pytest.mark.asyncio
async def test_auto_recall_does_not_prevent_dormancy_and_wake_deduplicates(memory):
    receipt, claim = await archived_job(memory)
    assert await memory.finish(claim, candidate(receipt))
    hit = (await memory.call(SearchRequest(api_version="memory.v1", query="毫米", targets=["memory"], max_output_tokens=4096), request_id="find"))["data"]["items"][0]
    await memory.inject([hit], explicit=False)
    await memory.begin_task("task2", archive_required=True)
    await memory.inject([hit], explicit=False)
    await memory.begin_task("task3", archive_required=True)
    assert (await memory.status())["dormant"] == 1
    await memory.inject([hit], explicit=True)
    await memory.inject([hit], explicit=True)
    async with memory.sf() as session:
        row = await session.get(MemoryVersionRow, (memory.scope_id, hit["memory_id"], 1))
        assert row.awake_count == 1 and row.confirmation == "unverified"
        assert row.last_awake_seq == 3
    memory.task_seq = 1
    await memory.inject([hit], explicit=True)
    async with memory.sf() as session:
        row = await session.get(MemoryVersionRow, (memory.scope_id, hit["memory_id"], 1))
        assert row.last_awake_seq == 3


@pytest.mark.asyncio
async def test_deletion_revokes_derived_history_jobs_and_late_cost(memory):
    receipt, claim = await archived_job(memory)
    await memory.finish(claim, candidate(receipt))
    await memory.dream()
    late = await memory.claim()
    await delete_memory_resources(memory.sf, owner=memory.policy.owner, kind="thread", resource_id="t1")
    assert not await memory.finish(late, candidate(receipt), usage={"total_tokens": 9})
    other_thread = MemoryService(memory.sf, owner=memory.policy.owner, project_id="p1", thread_id="t2", config=memory.config)
    await other_thread.begin_task("next", archive_required=True)
    response = await other_thread.call(SearchRequest(api_version="memory.v1", query="毫米", max_output_tokens=4096), request_id="afterdelete")
    assert response["data"]["items"] == []
    async with memory.sf() as session:
        assert all(not row.content and row.deleted for row in (await session.scalars(select(MemoryVersionRow))).all())
        assert (await session.get(MemoryArchiveRow, receipt["batch_id"])).messages == []
        assert (await session.get(MemoryJobRow, late["job_id"])).usage[-1]["tokens"]["total_tokens"] == 9


@pytest.mark.asyncio
async def test_forged_source_and_revision_conflict_never_commit(memory):
    receipt, claim = await archived_job(memory)
    assert not await memory.finish(claim, candidate(receipt, quote="invented"))
    status = await memory.status()
    assert status["jobs"][0]["reason"] == "source_forged"
    assert status["active"] == 0
    await memory.retry_job(claim["job_id"])
    claim = await memory.claim()
    assert await memory.finish(claim, candidate(receipt))
    hit = (await memory.call(SearchRequest(api_version="memory.v1", query="毫米", targets=["memory"], max_output_tokens=4096), request_id="find"))["data"]["items"][0]
    receipt2, claim2 = await archived_job(memory, text="约束更正：使用厘米", suffix="2")
    assert not await memory.finish(claim2, candidate(receipt2, text="约束更正：使用厘米", suffix="2", memory_id=hit["memory_id"], expected_revision=2))
    assert any(job["reason"] == "VERSION_CONFLICT" for job in (await memory.status())["jobs"])


@pytest.mark.asyncio
async def test_incremental_versions_historical_and_compensation(memory):
    receipt, claim = await archived_job(memory)
    assert await memory.finish(claim, candidate(receipt))
    hit = (await memory.call(SearchRequest(api_version="memory.v1", query="毫米", targets=["memory"], max_output_tokens=4096), request_id="find"))["data"]["items"][0]
    receipt2, claim2 = await archived_job(memory, text="约束更正：使用厘米", suffix="2")
    assert await memory.finish(claim2, candidate(receipt2, text="约束更正：使用厘米", suffix="2", memory_id=hit["memory_id"], expected_revision=1))
    result = await memory.call(GetMemoryRequest(api_version="memory.v1", target_type="memory", memory_id=hit["memory_id"], revision=1, max_output_tokens=4096), request_id="old")
    assert result["error"]["code"] == "VERSION_CONFLICT"
    result = await memory.call(GetMemoryRequest(api_version="memory.v1", target_type="memory", memory_id=hit["memory_id"], revision=1, read_mode="historical", max_output_tokens=4096), request_id="history")
    jsonschema.validate(result, CONTRACT)
    assert result["data"]["valid_for_current_task"] is False
    async with memory.sf() as session:
        row = await session.get(MemoryVersionRow, (memory.scope_id, hit["memory_id"], 2))
        change = row.change_id
    await memory.rollback(change, 2)
    result = await memory.call(GetMemoryRequest(api_version="memory.v1", target_type="memory", memory_id=hit["memory_id"], revision=3, max_output_tokens=4096), request_id="compensation")
    assert result["data"]["content"] == "桥梁检测约束：使用毫米单位"


@pytest.mark.asyncio
async def test_output_paging_and_oversized_original_not_truncated(memory):
    receipt = await memory.archive([HumanMessage("很长" * 20000, id="huge")])
    result = await memory.call(GetArchiveRequest(api_version="memory.v1", target_type="archive_batch", batch_id=receipt["batch_id"], expected_content_hash=receipt["content_hash"], max_output_tokens=128), request_id="huge")
    assert result["error"]["code"] == "OUTPUT_BUDGET_EXCEEDED"
    async with memory.sf() as session:
        assert len((await session.get(MemoryArchiveRow, receipt["batch_id"])).messages[0]["content"]) == 40000


@pytest.mark.parametrize("payload", [
    {"query": "桥梁", "owner_id": "other"}, {"query": "桥梁", "targets": ["memory", "memory"]},
    {"query": "桥梁", "limit": True}, {"query": "桥梁", "time_range": {"since": "2026-10-10T00:00:00Z", "until": "2026-10-09T00:00:00Z"}},
])
def test_search_rejects_illegal_fields(payload):
    with pytest.raises(ValueError):
        SearchRequest.model_validate({"api_version": "memory.v1", **payload})


@pytest.mark.parametrize("payload", [
    {"target_type": "memory", "batch_id": "wrong"},
    {"target_type": "archive_batch", "batch_id": "batch", "expected_content_hash": "a" * 64, "read_mode": "historical"},
])
def test_get_rejects_wrong_variant(payload):
    with pytest.raises(ValueError):
        GetRequest.model_validate({"api_version": "memory.v1", **payload})


@pytest.mark.asyncio
async def test_archive_failure_keeps_compaction_input_and_recovery_manifest(memory, monkeypatch):
    middleware = MemoryContextMiddleware(memory)
    middleware.archive_required = True
    async def failure(messages):
        raise OSError("disk unavailable")
    monkeypatch.setattr(memory, "archive", failure)
    messages = [HumanMessage("原约束", id="user"), AIMessage("原回复", id="assistant")]
    assert not await middleware.archive_before_compaction(SimpleNamespace(messages_to_summarize=tuple(messages)))
    assert messages[0].content == "原约束"
    async with memory.sf() as session:
        task = await session.get(MemoryTaskRow, (memory.scope_id, "task1"))
        assert task.archive_required and task.archive_status == "delayed"
        assert task.recovery_manifest["message_ids"] == ["user", "assistant"]


@pytest.mark.asyncio
async def test_rebuild_changes_only_projection_and_invalidates_cursor(memory):
    receipts = []
    for index in range(2):
        receipts.append(await memory.archive([HumanMessage("原文毫米" + str(index), id="index" + str(index))]))
    result = await memory.call(SearchRequest(api_version="memory.v1", query="毫米", limit=1, max_output_tokens=4096), request_id="beforeindex")
    cursor = result["data"]["next_cursor"]
    await memory.rebuild_index()
    result = await memory.call(SearchRequest(api_version="memory.v1", query="毫米", limit=1, max_output_tokens=4096, cursor=cursor), request_id="afterindex")
    assert result["error"]["code"] == "CURSOR_INVALID"
    async with memory.sf() as session:
        for receipt in receipts:
            assert (await session.get(MemoryArchiveRow, receipt["batch_id"])).content_hash == receipt["content_hash"]


@pytest.mark.asyncio
@pytest.mark.parametrize("standalone", [False, True])
async def test_real_agent_tool_cycle_reads_then_wakes(memory, standalone):
    from langchain.agents import create_agent
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import ToolMessage

    class OfflineModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    if standalone:
        memory = MemoryService(memory.sf, owner=memory.policy.owner, project_id="", thread_id="s1", config=memory.config)
        await memory.begin_task("standalone-task", archive_required=True)
    receipt, claim = await archived_job(memory)
    await memory.finish(claim, candidate(receipt))
    async with memory.sf() as session:
        version = await session.scalar(select(MemoryVersionRow).where(MemoryVersionRow.scope_id == memory.scope_id))
    model = OfflineModel(responses=[
        AIMessage(content="", tool_calls=[{"name": "memory_search", "id": "search", "args": {"api_version": "memory.v1", "query": "毫米", "max_output_tokens": 4096}}]),
        AIMessage(content="", tool_calls=[{"name": "memory_get", "id": "get", "args": {"api_version": "memory.v1", "target_type": "memory", "memory_id": version.memory_id, "revision": 1, "max_output_tokens": 4096}}]),
        AIMessage(content="约束仍是待核验背景。"),
    ])
    lead = MemoryContextMiddleware(memory)
    assert not lead.tools
    worker_memory = MemoryService(memory.sf, owner=memory.policy.owner, project_id=memory.policy.project_id,
        thread_id=memory.policy.thread_id, config=memory.config, actor="temporary:recall")
    middleware = MemoryContextMiddleware(worker_memory, parent=lead, lead=False, recall_names={"memory_search", "memory_get"})
    graph = create_agent(model, tools=[], middleware=[middleware], system_prompt="受托核对记忆约束")
    result = await graph.ainvoke({"messages": [HumanMessage("读取毫米约束", id="graph-user")]}, context={"thread_id": memory.policy.thread_id})
    reads = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    assert len(reads) == 2
    assert all(json.loads(message.content)["ok"] for message in reads)
    assert result["ndt_memory_refs"][0]["memory_id"] == version.memory_id
    assert lead.context_refs == result["ndt_memory_refs"]
    async with memory.sf() as session:
        events = (await session.scalars(select(MemoryEventRow).where(MemoryEventRow.event_type == "explicit_injected"))).all()
        assert len(events) == 1


@pytest.mark.asyncio
async def test_read_without_model_send_does_not_wake(memory):
    receipt, claim = await archived_job(memory)
    await memory.finish(claim, candidate(receipt))
    hit = (await memory.call(SearchRequest(api_version="memory.v1", query="毫米", targets=["memory"], max_output_tokens=4096), request_id="find"))["data"]["items"][0]
    await memory.call(GetMemoryRequest(api_version="memory.v1", target_type="memory", memory_id=hit["memory_id"], revision=1, max_output_tokens=4096), request_id="read")
    async with memory.sf() as session:
        assert (await session.get(MemoryVersionRow, (memory.scope_id, hit["memory_id"], 1))).awake_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("project_id,thread_id", [("", "s1"), ("p1", "t1")])
async def test_dispatch_selects_account_and_thread_scoped_worker_memory(memory, monkeypatch, project_id, thread_id):
    import importlib
    import sys

    from test_lead_agent_model_resolution import _make_app_config, _make_model
    from test_ndt_review_20260917 import CaptureModel
    from app.ndt import experts
    from app.ndt.agent import NdtScopeMiddleware
    from app.ndt.tools import NdtTools

    scope = MemoryService(memory.sf, owner=memory.policy.owner, project_id=project_id, thread_id=thread_id, config=memory.config)
    await scope.begin_task("scoped-reader", archive_required=True)
    receipt, claim = await archived_job(scope)
    await scope.finish(claim, candidate(receipt))
    lead = MemoryContextMiddleware(scope)
    await lead.abefore_agent({"messages": [HumanMessage("复核本对话原约束", id="original")]}, SimpleNamespace(context={}))
    cfg = _make_app_config([_make_model("test", supports_thinking=False)]).model_copy(update={"memory": memory.config})
    model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "memory_search", "id": "selected",
        "args": {"api_version": "memory.v1", "query": "毫米", "max_output_tokens": 4096}}]), AIMessage(content="已读取受托范围内的约束，待主审。")])
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(worker_runner, name, getattr(executor, name))
    monkeypatch.setattr(executor, "create_chat_model", lambda **_: model)
    async def get_project(identifier):
        async with memory.sf() as session:
            profile = await session.get(NdtProjectProfileRow, (scope.policy.owner, identifier))
            if profile is None:
                raise PermissionError("Project is unavailable")
            return profile

    datasets = SimpleNamespace(owner=scope.policy.owner, repository=SimpleNamespace(_sf=memory.sf),
        projects=SimpleNamespace(get_project=get_project))
    operations = NdtTools(datasets, memory.sf, thread_id=thread_id, project_id=project_id) if project_id else None
    delegate = experts.make_delegate(operations, prompts={}, app_config=cfg, model_name="test", middleware=NdtScopeMiddleware,
        owner=scope.policy.owner, thread_id=thread_id, memory_context=lead)
    assert {"memory_search", "memory_get"} <= set(delegate.available_tools) and not lead.tools
    result = await delegate("temporary", "读取同一对话约束", role="核对历史资料", tool_names=["memory_search"])
    assert result["execution_status"] == "completed"
    assert "memory_search" in model.bound_names and "memory_get" not in model.bound_names
    reads = [m for sent in model.captured for m in sent if getattr(m, "name", None) == "memory_search"]
    assert any(json.loads(m.content)["data"]["items"] for m in reads)


@pytest.mark.asyncio
async def test_five_compactions_preserve_original_constraints(memory):
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import ToolMessage
    from app.ndt.memory.service import digest
    from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware

    context = MemoryContextMiddleware(memory)
    context.archive_required = True
    compressor = AgentBaseSummarizationMiddleware(model=FakeMessagesListChatModel(responses=[AIMessage(content="有限连续性摘要")]),
        trigger=("messages", 5), keep=("messages", 2), trim_tokens_to_summarize=None, preserve_current_turn=True,
        archive_before_summarization=context.archive_before_compaction)
    messages = []
    originals = []
    for index in range(5):
        for turn in range(4):
            identifier = f"constraint-{index}-{turn}"
            messages.extend([HumanMessage(f"精确约束 {identifier}：仅在温度 20℃、单位毫米下适用。", id=identifier), AIMessage("尚需工程核验", id="a-"+identifier)])
            originals.append(identifier)
        current = HumanMessage(f"本轮目标 {index}", id=f"current-{index}")
        receipt = ToolMessage("完整本轮执行回执", tool_call_id=f"call-{index}", id=f"receipt-{index}")
        messages.extend([current, receipt])
        result = await compressor.abefore_model({"messages": messages}, SimpleNamespace(context={"thread_id": "t1"}))
        assert result and current in result["messages"] and receipt in result["messages"]
        messages = result["messages"][1:]
    async with memory.sf() as session:
        batches = (await session.scalars(select(MemoryArchiveRow))).all()
        all_ids = {item["message_id"] for batch in batches for item in batch.messages}
        assert set(originals) <= all_ids
        assert all(digest(batch.messages) == batch.content_hash for batch in batches)


@pytest.mark.asyncio
async def test_recovery_endpoint_requires_exact_checkpoint_then_clears_manifest(memory, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.gateway.routers import memory_engineering as routes
    from app.ndt.memory.service import archive_payload, digest

    messages = [HumanMessage("完整原约束", id="checkpoint-user"), AIMessage("待核验", id="checkpoint-ai")]
    await memory.set_status("archive_delayed", "delayed", recovery_manifest={
        "message_ids": [message.id for message in messages], "content_hash": digest(archive_payload(messages))})
    monkeypatch.setattr(routes, "get_session_factory", lambda: memory.sf)
    monkeypatch.setattr(routes, "get_app_config", lambda: SimpleNamespace(memory=memory.config))
    class Checkpoint:
        current = [HumanMessage("已修改", id="checkpoint-user")]
        async def aget_tuple(self, config):
            return SimpleNamespace(checkpoint={"channel_values": {"messages": self.current}})
    checkpointer = Checkpoint()
    app = FastAPI()
    app.include_router(routes.router)
    app.state.checkpointer = checkpointer
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = "/api/memory/engineering/threads/t1/tasks/task1/retry-archive"
        assert (await client.post(path)).status_code == 409
        checkpointer.current = messages
        assert (await client.post(path)).status_code == 200
    task = (await memory.status())["tasks"][0]
    assert task["archive_status"] == "saved" and task["memory_mode"] == "ready" and not task["recovery_available"]


@pytest.mark.asyncio
async def test_persisted_memory_revision_checked_before_summary(memory):
    receipt, claim = await archived_job(memory)
    await memory.finish(claim, candidate(receipt))
    hit = (await memory.call(SearchRequest(api_version="memory.v1", query="毫米", targets=["memory"], max_output_tokens=4096), request_id="remember"))["data"]["items"][0]
    context = MemoryContextMiddleware(memory)
    context.context_epoch = await memory.context_epoch()
    await context.remember_refs([hit])
    receipt2, claim2 = await archived_job(memory, text="桥梁改用厘米", suffix="2")
    await memory.finish(claim2, candidate(receipt2, text="桥梁改用厘米", suffix="2", memory_id=hit["memory_id"], expected_revision=1))
    with pytest.raises(MemoryError, match="VERSION_CONFLICT"):
        await context.abefore_model({"messages": [HumanMessage("旧记忆摘要", name="summary")]}, SimpleNamespace(context={}))


@pytest.mark.asyncio
async def test_oversized_run_archives_request_without_calling_model(memory):
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel

    context = MemoryContextMiddleware(memory)
    context.archive_required = True
    message = HumanMessage("原约束" * 30000, id="over-limit-user")
    calls = []
    async def handler(request):
        calls.append(request)
    request = SimpleNamespace(messages=[message], tools=[], system_message=None,
        model=FakeMessagesListChatModel(responses=[AIMessage("unused")]))
    with pytest.raises(RuntimeError, match="输入上限"):
        await context.awrap_model_call(request, handler)
    assert calls == []
    async with memory.sf() as session:
        batch = await session.scalar(select(MemoryArchiveRow))
        assert batch.messages[0]["content"] == message.content
