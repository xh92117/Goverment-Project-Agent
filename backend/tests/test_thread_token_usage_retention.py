"""Reported usage survives message/event loss; retained messages are not a bill."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langgraph.store.memory import InMemoryStore
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.gateway import deps
from app.gateway.auth.config import AuthConfig
from app.gateway.auth.jwt import create_access_token
from app.gateway.auth.local_provider import LocalAuthProvider
from app.gateway.auth.models import User
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
from app.gateway.auth_middleware import AuthMiddleware
from app.gateway.routers import thread_runs
from app.ndt.approval_store import ApprovalStore
from app.ndt.models import NdtExecutionSnapshotRow
from deerflow.persistence.models.run_event import RunEventRow
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
from deerflow.persistence.thread_meta.model import ThreadMetaRow
from deerflow.persistence.thread_meta.sql import ThreadMetaRepository
from deerflow.persistence.user.model import UserRow
from deerflow.runtime.events.store.db import DbRunEventStore
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import RunJournal
from deerflow.runtime.runs.manager import RunManager
from deerflow.runtime.runs.schemas import RunStatus
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.runtime.user_context import reset_current_user, set_current_user
from deerflow.subagents.token_collector import SubagentTokenCollector


def response(input_tokens, output_tokens):
    return LLMResult(generations=[[ChatGeneration(message=AIMessage(
        content="Offline response", usage_metadata={"input_tokens": input_tokens,
            "output_tokens": output_tokens, "total_tokens": input_tokens + output_tokens},
        response_metadata={"model_name": "offline-provider-id"},
    ))]])


def model_call(callback, model, input_tokens, output_tokens, *, caller="lead_agent"):
    source_id = uuid4()
    callback.on_chat_model_start({}, [], run_id=source_id, tags=[caller],
                                 metadata={"deerflow_model_name": model})
    callback.on_llm_end(response(input_tokens, output_tokens), run_id=source_id, tags=[caller])


@asynccontextmanager
async def stores(backend, path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.begin() as connection:
            for table in (RunRow.__table__, RunEventRow.__table__, ThreadMetaRow.__table__,
                          UserRow.__table__, NdtExecutionSnapshotRow.__table__):
                await connection.run_sync(table.create, checkfirst=True)
        sf = async_sessionmaker(engine, expire_on_commit=False)
        users = SQLiteUserRepository(sf)
        monkeypatch.setattr(deps, "get_local_provider", lambda: LocalAuthProvider(users))
        if backend == "memory":
            run_store, event_store = MemoryRunStore(), MemoryRunEventStore()
            thread_store = MemoryThreadMetaStore(InMemoryStore())
        else:
            run_store, event_store = RunRepository(sf), DbRunEventStore(sf)
            thread_store = ThreadMetaRepository(sf)
        yield SimpleNamespace(runs=run_store, events=event_store, threads=thread_store,
                              users=users, sf=sf, manager=RunManager(run_store))
    finally:
        await engine.dispose()


@pytest.fixture
def authenticated_http(monkeypatch):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "true")
    monkeypatch.setattr("app.gateway.auth.config._auth_config", AuthConfig(
        jwt_secret="offline-retention-test-secret-minimum-32-characters"))

    def app_for(state):
        app = FastAPI()
        app.add_middleware(AuthMiddleware)
        app.include_router(thread_runs.router)
        app.state.run_store = state.runs
        app.state.run_event_store = state.events
        app.state.thread_store = state.threads
        app.state.run_manager = state.manager
        return app

    return app_for


def cookie(user):
    return {"Cookie": "access_token=" + create_access_token(str(user.id), token_version=user.token_version)}


async def new_run(state, owner, thread_id):
    record = await state.manager.create(thread_id, "ndt", user_id=str(owner.id))
    await state.manager.set_status(record.run_id, RunStatus.running)

    async def progress(snapshot):
        await state.manager.update_run_progress(record.run_id, **snapshot)

    journal = RunJournal(record.run_id, thread_id, state.events,
                         progress_reporter=progress, progress_flush_interval=0)
    return record, journal


async def report_round(journal, model="parent-a"):
    model_call(journal, model, 7, 3)
    child = SubagentTokenCollector("subagent:expert", model_name="child")
    model_call(child, "child", 4, 2, caller="subagent:expert")
    records = child.snapshot_records()
    journal.record_external_llm_usage_records(records)
    journal.record_external_llm_usage_records(records)
    model_call(journal, "summary", 2, 1, caller="middleware:summary")
    await journal.flush()
    return records


async def settle(state, record, journal, status):
    # Match the worker: final status precedes persisted completion counters.
    await state.manager.set_status(record.run_id, status)
    await journal.flush()
    await state.manager.update_run_completion(record.run_id, status=status.value,
                                               **journal.get_completion_data())
    await state.manager.cleanup(record.run_id, delay=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_thread_usage_crosses_run_and_message_retention_windows(
    backend, tmp_path, monkeypatch, authenticated_http,
):
    async with stores(backend, tmp_path / "retention.db", monkeypatch) as state:
        owner = await state.users.create_user(User(email="retention-owner@example.com"))
        other = await state.users.create_user(User(email="retention-other@example.com"))
        for thread_id, user, project in (("main", owner, ""), ("project", owner, "project-a"),
                                         ("other", other, "")):
            await state.threads.create(thread_id, user_id=str(user.id), metadata={"project_id": project})

        run_ids = []
        token = set_current_user(owner)
        try:
            for index in range(103):
                record, journal = await new_run(state, owner, "main")
                await report_round(journal, "parent-a" if index % 2 == 0 else "parent-b")
                assert (await state.runs.get(record.run_id, user_id=str(owner.id)))["total_tokens"] == 19
                await settle(state, record, journal, RunStatus.error if index % 9 == 0 else RunStatus.success)
                run_ids.append(record.run_id)
            assert len(await state.runs.list_by_thread("main", user_id=str(owner.id))) == 100
            messages = await state.events.list_messages("main")
            assert len(messages) == 50
            assert sum(row["metadata"].get("usage", {}).get("total_tokens", 0) for row in messages) < 1957
            for run_id in run_ids[:-3]:
                assert await state.events.delete_by_run("main", run_id) > 0
            assert await state.events.list_events("main", run_ids[0]) == []
            assert await state.events.count_messages("main") == 6
        finally:
            reset_current_user(token)

        for thread_id, user in (("project", owner), ("other", other)):
            token = set_current_user(user)
            try:
                record, journal = await new_run(state, user, thread_id)
                await report_round(journal)
                await settle(state, record, journal, RunStatus.success)
            finally:
                reset_current_user(token)

        expected = {"thread_id": "main", "total_tokens": 1957, "total_input_tokens": 1339,
                    "total_output_tokens": 618, "total_runs": 103,
                    "by_model": {"parent-a": {"tokens": 520, "runs": 52},
                                 "parent-b": {"tokens": 510, "runs": 51},
                                 "child": {"tokens": 618, "runs": 103},
                                 "summary": {"tokens": 309, "runs": 103}},
                    "by_caller": {"lead_agent": 1030, "subagent": 618, "middleware": 309}}
        async with AsyncClient(transport=ASGITransport(app=authenticated_http(state)),
                               base_url="http://test") as client:
            for active in ("false", "true"):
                result = await client.get(f"/api/threads/main/token-usage?include_active={active}", headers=cookie(owner))
                assert result.status_code == 200 and result.json() == expected

            project = await client.get("/api/threads/project/token-usage", headers=cookie(owner))
            assert project.status_code == 200 and project.json()["total_tokens"] == 19
            assert (await client.get("/api/threads/other/token-usage", headers=cookie(owner))).status_code == 404
            assert (await client.get("/api/threads/main/token-usage", headers=cookie(other))).status_code == 404
            assert (await client.get("/api/threads/missing/token-usage", headers=cookie(owner))).status_code == 404
            assert (await client.get("/api/threads/main/token-usage")).status_code == 401
            assert (await client.get(f"/api/threads/main/runs/{run_ids[0]}/events", headers=cookie(owner))).json() == []


@pytest.mark.asyncio
async def test_sqlite_waiting_usage_survives_reopen_and_resume_without_events(
    tmp_path, monkeypatch, authenticated_http,
):
    path = tmp_path / "resume.db"
    async with stores("sqlite", path, monkeypatch) as state:
        owner = await state.users.create_user(User(email="resume-owner@example.com"))
        other = await state.users.create_user(User(email="resume-other@example.com"))
        await state.threads.create("waiting", user_id=str(owner.id), metadata={"project_id": "project-a"})
        token = set_current_user(owner)
        try:
            record, journal = await new_run(state, owner, "waiting")
            prior_child_records = await report_round(journal)
            approval = ApprovalStore(state.sf, owner=str(owner.id), thread_id="waiting",
                                     project_id="project-a", run_id=record.run_id)
            await approval.save(config={}, runtime={"journal": journal.resume_state()}, state="waiting_approval")
            await settle(state, record, journal, RunStatus.waiting_approval)
            assert await state.events.delete_by_thread("waiting") > 0
        finally:
            reset_current_user(token)

    # Close every SQL connection and construct new repositories and RunManager.
    async with stores("sqlite", path, monkeypatch) as state:
        approval = ApprovalStore(state.sf, owner=str(owner.id), thread_id="waiting",
                                 project_id="project-a", run_id=record.run_id)
        saved = await approval.snapshot()
        assert saved["state"] == "waiting_approval"
        scope = {"owner": str(owner.id), "thread_id": "waiting", "project_id": "project-a", "run_id": record.run_id}
        for key, wrong in (("owner", str(other.id)), ("thread_id", "other"),
                           ("project_id", "project-b"), ("run_id", "other-run")):
            assert await ApprovalStore(state.sf, **{**scope, key: wrong}).snapshot() is None

        token = set_current_user(owner)
        try:
            loaded = await state.manager.get(record.run_id, user_id=str(owner.id))
            assert loaded.store_only and loaded.status == RunStatus.waiting_approval
            assert loaded.total_tokens == 19 and loaded.llm_call_count == 3
            assert await state.manager.get(record.run_id, user_id=str(other.id)) is None
            assert await state.events.list_messages("waiting") == []
            async with AsyncClient(transport=ASGITransport(app=authenticated_http(state)),
                                   base_url="http://test") as client:
                finished = await client.get("/api/threads/waiting/token-usage", headers=cookie(owner))
                active = await client.get("/api/threads/waiting/token-usage?include_active=true", headers=cookie(owner))
                assert finished.status_code == 200 and finished.json()["total_runs"] == 0
                assert active.status_code == 200 and active.json()["total_tokens"] == 19
                assert (await client.get("/api/threads/waiting/token-usage", headers=cookie(other))).status_code == 404

            assert await state.manager.claim_resume(loaded)
            await state.manager.set_status(loaded.run_id, RunStatus.running)

            async def progress(snapshot):
                await state.manager.update_run_progress(loaded.run_id, **snapshot)

            resumed = RunJournal(loaded.run_id, "waiting", state.events,
                                 initial_state=saved["runtime"]["journal"],
                                 progress_reporter=progress, progress_flush_interval=0)
            resumed.record_external_llm_usage_records(prior_child_records)
            assert resumed.get_completion_data()["total_tokens"] == 19
            model_call(resumed, "parent-a", 1, 1)
            child = SubagentTokenCollector("subagent:expert", model_name="child")
            model_call(child, "child", 2, 1, caller="subagent:expert")
            resumed.record_external_llm_usage_records(child.snapshot_records())
            await resumed.flush()
            row = await state.runs.get(loaded.run_id, user_id=str(owner.id))
            assert row["total_tokens"] == 24 and row["llm_call_count"] == 5
            await settle(state, loaded, resumed, RunStatus.success)
            messages = await state.events.list_messages("waiting")
            assert len(messages) == 1 and messages[0]["metadata"]["usage"]["total_tokens"] == 2
        finally:
            reset_current_user(token)

        async with AsyncClient(transport=ASGITransport(app=authenticated_http(state)),
                               base_url="http://test") as client:
            result = await client.get("/api/threads/waiting/token-usage", headers=cookie(owner))
            assert result.status_code == 200 and result.json() == {
                "thread_id": "waiting", "total_tokens": 24, "total_input_tokens": 16,
                "total_output_tokens": 8, "total_runs": 1,
                "by_model": {"parent-a": {"tokens": 12, "runs": 1},
                             "child": {"tokens": 9, "runs": 1}, "summary": {"tokens": 3, "runs": 1}},
                "by_caller": {"lead_agent": 12, "subagent": 9, "middleware": 3},
            }


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("update", ["update_run_progress", "update_run_completion"])
async def test_inconsistent_usage_is_rejected_without_overwriting_recorded_counters(
    backend, update, tmp_path, monkeypatch,
):
    async with stores(backend, tmp_path / "invalid.db", monkeypatch) as state:
        owner = await state.users.create_user(User(email="invalid-usage@example.com"))
        token = set_current_user(owner)
        try:
            record, journal = await new_run(state, owner, "main")
            await report_round(journal)
            before = await state.runs.aggregate_tokens_by_thread("main", include_active=True)
            # Equal total_tokens cannot hide mismatched input/output model buckets.
            invalid = {**journal.get_completion_data(), "token_usage_by_model": {
                "forged": {"input_tokens": 12, "output_tokens": 7, "total_tokens": 19},
            }}
            if update == "update_run_completion":
                invalid["status"] = "success"
            with pytest.raises(ValueError, match="must match run token totals"):
                await getattr(state.runs, update)(record.run_id, **invalid)
            assert await state.runs.aggregate_tokens_by_thread("main", include_active=True) == before
            assert (await state.runs.get(record.run_id, user_id=str(owner.id)))["status"] == "running"
        finally:
            reset_current_user(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
@pytest.mark.parametrize("status", [RunStatus.interrupted, RunStatus.timeout])
async def test_consumed_usage_of_interrupted_and_timed_out_runs_remains_in_http_totals(
    backend, status, tmp_path, monkeypatch, authenticated_http,
):
    async with stores(backend, tmp_path / "terminal.db", monkeypatch) as state:
        owner = await state.users.create_user(User(email="terminal-owner@example.com"))
        await state.threads.create("main", user_id=str(owner.id))
        token = set_current_user(owner)
        try:
            record, journal = await new_run(state, owner, "main")
            await report_round(journal)
            await settle(state, record, journal, status)
            row = await state.runs.get(record.run_id, user_id=str(owner.id))
            assert row["status"] == status.value and row["total_tokens"] == 19
            assert row["llm_call_count"] == 3
            assert await state.events.delete_by_thread("main") > 0
        finally:
            reset_current_user(token)

        async with AsyncClient(transport=ASGITransport(app=authenticated_http(state)),
                               base_url="http://test") as client:
            expected = {"thread_id": "main", "total_tokens": 19, "total_input_tokens": 13,
                        "total_output_tokens": 6, "total_runs": 1,
                        "by_model": {"parent-a": {"tokens": 10, "runs": 1},
                                     "child": {"tokens": 6, "runs": 1},
                                     "summary": {"tokens": 3, "runs": 1}},
                        "by_caller": {"lead_agent": 10, "subagent": 6, "middleware": 3}}
            for active in ("false", "true"):
                result = await client.get(f"/api/threads/main/token-usage?include_active={active}", headers=cookie(owner))
                assert result.status_code == 200 and result.json() == expected

            # Ending before any model call still counts one run, not one model call.
            empty_record, empty_journal = await new_run(state, owner, "main")
            await settle(state, empty_record, empty_journal, status)
            empty_row = await state.runs.get(empty_record.run_id, user_id=str(owner.id))
            assert empty_row["total_tokens"] == 0 and empty_row["llm_call_count"] == 0
            result = await client.get("/api/threads/main/token-usage", headers=cookie(owner))
            assert result.status_code == 200 and result.json() == {**expected, "total_runs": 2}
