"""Offline checks for configured model labels across child and run accounting."""

from contextlib import asynccontextmanager
from importlib import import_module
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from deerflow.agents.middlewares.token_usage_middleware import TokenUsageMiddleware
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import RunJournal
from deerflow.runtime.runs.store.base import TOKEN_USAGE_BY_MODEL_KEY
from deerflow.runtime.runs.store.memory import MemoryRunStore
from deerflow.subagents.token_collector import SubagentTokenCollector

tasks = import_module("deerflow.tools.builtins.task_tool")


def tokens(input_count, output_count):
    return {"input_tokens": input_count, "output_tokens": output_count, "total_tokens": input_count + output_count}


def record(model, source, input_count=10, output_count=5):
    return {"source_run_id": source, "caller": "subagent:expert", "model_name": model, **tokens(input_count, output_count)}


def response(model="actual-provider-id", usage=None):
    return LLMResult(generations=[[ChatGeneration(message=AIMessage(content="done", usage_metadata=usage or tokens(10, 5), response_metadata={"model_name": model}))]])


@asynccontextmanager
async def usage_store(backend, tmp_path):
    if backend == "memory":
        yield MemoryRunStore()
        return
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(RunRow.__table__.create)
        yield RunRepository(async_sessionmaker(engine, expire_on_commit=False))
    finally:
        await engine.dispose()


def test_collector_uses_configured_label_and_keeps_actual_provider_as_auxiliary():
    collector = SubagentTokenCollector("subagent:expert", model_name="expert-default")
    for name in ("expert-alias", "summary-alias"):
        call_id = uuid4()
        collector.on_chat_model_start({}, [], run_id=call_id, metadata={"deerflow_model_name": name})
        collector.on_llm_end(response(), run_id=call_id)
        collector.on_llm_end(response(), run_id=call_id)
    records = collector.snapshot_records()
    assert [item["model_name"] for item in records] == ["expert-alias", "summary-alias"]
    assert all(item["actual_model_name"] == "actual-provider-id" for item in records)
    assert tasks._summarize_usage(records)["by_model"] == {"expert-alias": tokens(10, 5), "summary-alias": tokens(10, 5)}
    collector.on_llm_end(response(), run_id=uuid4())
    assert collector.snapshot_records()[-1]["model_name"] == "expert-default"


def test_report_cache_and_dispatch_preserve_distinct_models(monkeypatch):
    records = [record("child-a", "a"), record("child-b", "b", 2, 1)]
    recorded = []
    runtime = SimpleNamespace(config={"callbacks": [SimpleNamespace(record_external_llm_usage_records=recorded.extend)]})
    result = SimpleNamespace(token_usage_records=records, usage_reported=False)
    tasks._report_subagent_usage(runtime, result)
    tasks._report_subagent_usage(runtime, result)
    assert recorded == records
    monkeypatch.setattr(tasks, "_subagent_usage_cache", {})
    for item in records:
        tasks._cache_subagent_usage("tool", tasks._summarize_usage([item]))
    dispatch = AIMessage(id="dispatch", content="", usage_metadata=tokens(1, 1), response_metadata={"model_name": "parent"},
                         tool_calls=[{"name": "task", "args": {}, "id": "tool"}])
    state = {"messages": [dispatch, ToolMessage(content="done", tool_call_id="tool"), AIMessage(content="done")]}
    updates = TokenUsageMiddleware()._apply(state)["messages"]
    updated = next(message for message in updates if message.id == "dispatch")
    assert updated.usage_metadata == tokens(13, 7)
    assert updated.response_metadata == dispatch.response_metadata
    assert updated.additional_kwargs["subagent_token_usage_by_model"] == {"child-a": tokens(10, 5), "child-b": tokens(2, 1)}


def test_journal_per_model_dedup_and_resume():
    journal = RunJournal("run", "thread", MemoryRunEventStore())
    call_id = uuid4()
    journal.on_chat_model_start({}, [], run_id=call_id, metadata={"deerflow_model_name": "parent-alias"})
    journal.on_llm_end(response(), run_id=call_id)
    journal.on_llm_end(response(), run_id=call_id)
    rows = [record("child-alias", "child"), {**record("summary-alias", "summary", 2, 1), "caller": "middleware:summary"}]
    journal.record_external_llm_usage_records(rows)
    resumed = RunJournal("run", "thread", MemoryRunEventStore(), initial_state=journal.resume_state())
    resumed.record_external_llm_usage_records(rows)
    resumed.record_external_llm_usage_records([record("child-alias", "new", 1, 1)])
    snapshot = resumed.get_completion_data()
    assert snapshot["total_tokens"] == 35 and snapshot["llm_call_count"] == 4
    assert snapshot["token_usage_by_model"] == {"parent-alias": tokens(10, 5), "child-alias": tokens(11, 6), "summary-alias": tokens(2, 1)}


def test_legacy_resume_marks_prior_usage_unknown():
    journal = RunJournal("run", "thread", MemoryRunEventStore(), initial_state={"total_tokens": 15, "total_input_tokens": 10, "total_output_tokens": 5})
    journal.record_external_llm_usage_records([record("child", "new", 1, 1)])
    assert journal.get_completion_data()["token_usage_by_model"] == {"unknown": tokens(10, 5), "child": tokens(1, 1)}


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_stores_preserve_models_metadata_and_active_aggregates(backend, tmp_path):
    buckets = {"child": tokens(10, 5), "summary": tokens(2, 1)}
    async with usage_store(backend, tmp_path) as store:
        await store.put("run", thread_id="thread", model_name="parent", status="running", metadata={"caller-field": "keep", TOKEN_USAGE_BY_MODEL_KEY: {"forged": tokens(999, 999)}})
        assert (await store.get("run"))["metadata"] == {"caller-field": "keep"}
        await store.update_run_progress("run", total_input_tokens=12, total_output_tokens=6, total_tokens=18, subagent_tokens=15, middleware_tokens=3, token_usage_by_model=buckets)
        row = await store.get("run")
        assert row["metadata"] == {"caller-field": "keep", TOKEN_USAGE_BY_MODEL_KEY: buckets}
        assert (await store.aggregate_tokens_by_thread("thread"))["total_runs"] == 0
        expected = {"child": {"tokens": 15, "runs": 1}, "summary": {"tokens": 3, "runs": 1}}
        assert (await store.aggregate_tokens_by_thread("thread", include_active=True))["by_model"] == expected
        await store.update_run_progress("run", total_tokens=None, total_input_tokens=None, total_output_tokens=None, message_count=1)
        assert (await store.aggregate_tokens_by_thread("thread", include_active=True))["by_model"] == expected
        await store.update_status("run", "waiting_approval")
        assert (await store.aggregate_tokens_by_thread("thread", include_active=True))["by_model"] == expected
        await store.update_run_completion("run", status="success", total_input_tokens=12, total_output_tokens=6, total_tokens=18, subagent_tokens=15, middleware_tokens=3, token_usage_by_model=buckets)
        completed = await store.aggregate_tokens_by_thread("thread")
        assert completed["by_model"] == expected and completed["total_runs"] == 1
        assert completed["by_caller"] == {"lead_agent": 0, "subagent": 15, "middleware": 3}
        await store.update_run_progress("run", total_tokens=999, token_usage_by_model={"wrong": tokens(999, 0)})
        assert (await store.aggregate_tokens_by_thread("thread")) == completed


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["memory", "sqlite"])
async def test_stores_reject_inconsistent_buckets_and_retain_legacy_fallback(backend, tmp_path):
    async with usage_store(backend, tmp_path) as store:
        await store.put("run", thread_id="thread", model_name="legacy", status="running")
        with pytest.raises(ValueError, match="match run token totals"):
            await store.update_run_progress("run", total_input_tokens=10, total_output_tokens=5, total_tokens=15, token_usage_by_model={"child": tokens(1, 1)})
        await store.update_run_completion("run", status="success", total_input_tokens=10, total_output_tokens=5, total_tokens=15)
        assert (await store.aggregate_tokens_by_thread("thread"))["by_model"] == {"legacy": {"tokens": 15, "runs": 1}}


@pytest.mark.asyncio
async def test_sql_usage_updates_read_only_counters_and_aggregation_crosses_batches(tmp_path):
    from sqlalchemy import event

    async with usage_store("sqlite", tmp_path) as store:
        captured = []
        engine = store._sf.kw["bind"]

        def capture_statement(connection, cursor, statement, parameters, context, executemany):
            sql = statement.lstrip().upper()
            if sql.startswith("SELECT") or " RETURNING " in sql:
                captured.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", capture_statement)
        try:
            await store.put("large", thread_id="thread", model_name="parent", status="running", kwargs={"input": "x" * 1_000_000})
            captured.clear()
            await store.update_run_progress("large", total_input_tokens=10, total_output_tokens=5, total_tokens=15,
                                            token_usage_by_model={"child": tokens(10, 5)})
            await store.update_run_completion("large", status="success", total_input_tokens=10, total_output_tokens=5, total_tokens=15,
                                              token_usage_by_model={"child": tokens(10, 5)})
            assert len(captured) == 2
            assert all("kwargs_json" not in statement and "last_ai_message" not in statement for statement in captured)
            row = await store.get("large")
            assert row["status"] == "success" and row["total_tokens"] == 15
            assert row["metadata"][TOKEN_USAGE_BY_MODEL_KEY] == {"child": tokens(10, 5)}
            for index in range(102):
                await store.put(f"legacy-{index}", thread_id="thread", model_name="parent")
                await store.update_run_completion(f"legacy-{index}", status="success", total_input_tokens=1, total_output_tokens=1, total_tokens=2)
            captured.clear()
            aggregate = await store.aggregate_tokens_by_thread("thread")
            assert aggregate["total_runs"] == 103 and aggregate["total_tokens"] == 219
            assert aggregate["by_model"] == {"child": {"tokens": 15, "runs": 1}, "parent": {"tokens": 204, "runs": 102}}
            assert len(captured) == 1 and "kwargs_json" not in captured[0]
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", capture_statement)
