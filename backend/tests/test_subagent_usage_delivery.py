"""Offline delivery checks through real tool nodes and SQLite checkpoints."""

import asyncio
from contextvars import ContextVar
from enum import Enum
from importlib import import_module
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import convert_to_openai_messages
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import Field
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from deerflow.agents.middlewares.token_usage_middleware import TokenUsageMiddleware
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import RunJournal
from deerflow.subagents.config import SubagentConfig
from deerflow.tools.types import Runtime

tasks = import_module("deerflow.tools.builtins.task_tool")


class OfflineModel(FakeMessagesListChatModel):
    captured: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, *args, **kwargs):
        self.captured.append(list(messages))
        return super()._generate(messages, *args, **kwargs)


class Status(Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    RUNNING = "running"


def tokens(input_count, output_count):
    return {"input_tokens": input_count, "output_tokens": output_count, "total_tokens": input_count + output_count}


def dispatch(call="same-call", *, message_id="dispatch"):
    return AIMessage(id=message_id, content="", usage_metadata=tokens(1, 1),
                     response_metadata={"model_name": "parent"},
                     tool_calls=[{"name": "task", "id": call, "args": {"description": "offline", "prompt": "inspect fixture", "subagent_type": "general-purpose"}}])


def receipt(usage, *, call="same-call"):
    return ToolMessage(id=f"receipt-{call}", content="Task Succeeded. Result: fixture", name="task", tool_call_id=call,
                       artifact={"subagent_token_usage": {"version": 1, "usage": usage}, "existing": "keep"})


def child_usage(input_count=10, output_count=5):
    return {**tokens(input_count, output_count), "by_model": {"child": tokens(input_count, output_count)}}


def applied(state):
    updates = TokenUsageMiddleware()._apply(state)
    assert updates is not None
    return {message.id: message for message in updates["messages"]}


def configure_child(monkeypatch, *, status=Status.COMPLETED, enabled=True, usage=None):
    """Replace only the paid child executor; exercise the real task tool and hook."""
    app_config = SimpleNamespace(token_usage=SimpleNamespace(enabled=enabled))
    result = SimpleNamespace(status=status, ai_messages=[], result="fixture", error="synthetic failure",
                             token_usage_records=[{"source_run_id": "child-call", "caller": "subagent:expert", "model_name": "child",
                                                   **(usage or tokens(10, 5))}], usage_reported=False)
    executions, cleanups = [], []

    class Executor:
        def __init__(self, **kwargs):
            self.context = kwargs["runtime_context"]

        def execute_async(self, prompt, task_id=None):
            executions.append((task_id, self.context))
            return task_id

    monkeypatch.setattr(tasks, "SubagentStatus", Status)
    monkeypatch.setattr(tasks, "SubagentExecutor", Executor)
    monkeypatch.setattr(tasks, "get_available_subagent_names", lambda **kwargs: ["general-purpose"])
    monkeypatch.setattr(tasks, "get_subagent_config", lambda *args, **kwargs: SubagentConfig(name="general-purpose", description="Offline", system_prompt="Fixture", model="child", timeout_seconds=10))
    monkeypatch.setattr(tasks, "get_background_task_result", lambda task_id: result)
    monkeypatch.setattr(tasks, "cleanup_background_task", cleanups.append)
    monkeypatch.setattr("deerflow.tools.get_available_tools", lambda **kwargs: [])
    monkeypatch.setattr(tasks, "_subagent_usage_cache", {})
    return app_config, result, executions, cleanups


def context(app_config, *, user="owner", thread="thread", run="run"):
    return {"app_config": app_config, "user_id": user, "thread_id": thread, "run_id": run, "project_id": "project"}


def graph(model, saver, *, pause=False):
    return create_agent(model=model, tools=[tasks.task_tool], middleware=[TokenUsageMiddleware()], checkpointer=saver,
                        context_schema=dict, interrupt_after=["tools"] if pause else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [Status.COMPLETED, Status.FAILED, Status.CANCELLED, Status.TIMED_OUT])
async def test_real_task_node_persists_receipt_and_journal_reports_once(monkeypatch, tmp_path, status):
    app_config, result, executions, cleanups = configure_child(monkeypatch, status=status)
    journal = RunJournal("run", "thread", MemoryRunEventStore())
    config = {"configurable": {"thread_id": "thread"}, "callbacks": [journal]}
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "terminal.db")) as saver:
        agent = graph(OfflineModel(responses=[dispatch(), AIMessage(content="done")]), saver, pause=True)
        state = await agent.ainvoke({"messages": [HumanMessage(content="Run offline child")]}, config, context=context(app_config))
        tool_message = next(message for message in state["messages"] if isinstance(message, ToolMessage))
        assert tool_message.artifact["subagent_token_usage"] == {"version": 1, "usage": child_usage()}
        checkpoint = await agent.aget_state(config)
        assert next(message for message in checkpoint.values["messages"] if isinstance(message, ToolMessage)).artifact == tool_message.artifact
        assert executions == [("same-call", {"project_id": "project", "user_id": "owner"})]
        assert cleanups == ["same-call"] and result.usage_reported
        tasks._report_subagent_usage(SimpleNamespace(config={"callbacks": [journal]}), result)
        assert journal.get_completion_data()["subagent_tokens"] == 15
        assert journal.get_completion_data()["llm_call_count"] == 2  # Parent dispatch plus one child call.


@pytest.mark.asyncio
async def test_sqlite_restart_after_tools_recovers_usage_with_empty_cache(monkeypatch, tmp_path):
    app_config, _, executions, _ = configure_child(monkeypatch)
    database = str(tmp_path / "restart.db")
    config = {"configurable": {"thread_id": "thread"}}
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        agent = graph(OfflineModel(responses=[dispatch()]), saver, pause=True)
        paused = await agent.ainvoke({"messages": [HumanMessage(content="Run child")]}, config, context=context(app_config))
        assert next(message for message in paused["messages"] if isinstance(message, AIMessage)).usage_metadata == tokens(1, 1)
    tasks._subagent_usage_cache.clear()
    resumed_model = OfflineModel(responses=[AIMessage(id="final", content="done", usage_metadata=tokens(2, 1))])
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        agent = graph(resumed_model, saver)
        resumed = await agent.ainvoke(None, config, context=context(app_config))
        ai = next(message for message in resumed["messages"] if isinstance(message, AIMessage) and message.tool_calls)
        assert ai.usage_metadata == tokens(11, 6)
        assert ai.additional_kwargs["subagent_token_usage_by_model"] == {"child": tokens(10, 5)}
        assert ai.additional_kwargs["subagent_token_usage_by_call"] == {"same-call": child_usage()}
        assert ai.response_metadata == {"model_name": "parent"}
        assert len(executions) == 1
        checkpoint = await agent.aget_state(config)
        second = TokenUsageMiddleware()._apply(checkpoint.values)
        assert second is None  # The persisted attribution marker prevents another increment.
        observed = next(message for message in resumed_model.captured[0] if isinstance(message, ToolMessage))
        assert observed.content == "Task Succeeded. Result: fixture"
        assert "subagent_token_usage" not in observed.content
        assert convert_to_openai_messages(observed) == {"role": "tool", "content": observed.content,
                                                        "name": "task", "tool_call_id": "same-call"}


@pytest.mark.asyncio
async def test_sqlite_failed_attribution_commit_reopens_and_retries(monkeypatch, tmp_path):
    app_config, _, executions, _ = configure_child(monkeypatch)
    database = str(tmp_path / "failed-commit.db")
    config = {"configurable": {"thread_id": "thread"}}

    def has_projection(messages):
        return any(isinstance(message, AIMessage) and message.additional_kwargs.get("subagent_token_usage_by_call") for message in messages)

    rejected = []
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        original_put = saver.aput
        original_writes = saver.aput_writes

        async def fail_projection_put(config, checkpoint, metadata, new_versions):
            if has_projection(checkpoint["channel_values"].get("messages", [])):
                rejected.append("checkpoint")
                raise RuntimeError("synthetic attribution commit failure")
            return await original_put(config, checkpoint, metadata, new_versions)

        async def fail_projection_writes(config, writes, task_id, task_path=""):
            if any(channel == "messages" and isinstance(value, list) and has_projection(value) for channel, value in writes):
                rejected.append("writes")
                raise RuntimeError("synthetic attribution commit failure")
            return await original_writes(config, writes, task_id, task_path)

        monkeypatch.setattr(saver, "aput", fail_projection_put)
        monkeypatch.setattr(saver, "aput_writes", fail_projection_writes)
        agent = graph(OfflineModel(responses=[dispatch(), AIMessage(id="final", content="done")]), saver)
        with pytest.raises(RuntimeError, match="synthetic attribution commit failure"):
            await agent.ainvoke({"messages": [HumanMessage(content="Run child")]}, config, context=context(app_config))
        assert rejected
    tasks._subagent_usage_cache.clear()
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        agent = graph(OfflineModel(responses=[AIMessage(content="fallback if model reruns")]), saver)
        saved = await agent.aget_state(config)
        assert not has_projection(saved.values["messages"])
        assert any(isinstance(message, ToolMessage) and message.artifact.get("subagent_token_usage") for message in saved.values["messages"])
        resumed = await agent.ainvoke(None, config, context=context(app_config))
        ai = next(message for message in resumed["messages"] if isinstance(message, AIMessage) and message.tool_calls)
        assert ai.usage_metadata == tokens(11, 6)
        assert ai.additional_kwargs["subagent_token_usage_by_call"] == {"same-call": child_usage()}
        assert len(executions) == 1
        assert TokenUsageMiddleware()._apply((await agent.aget_state(config)).values) is None


def test_discarded_update_retries_from_persisted_receipt_without_consuming_usage():
    state = {"messages": [dispatch(), receipt(child_usage()), AIMessage(id="final", content="done")]}
    first = applied(state)["dispatch"]
    second = applied(state)["dispatch"]
    assert first.usage_metadata == second.usage_metadata == tokens(11, 6)
    assert first.additional_kwargs == second.additional_kwargs
    committed = {"messages": [first, state["messages"][1], applied(state)["final"]]}
    assert TokenUsageMiddleware()._apply(committed) is None


def test_missing_dispatch_does_not_destroy_receipt_and_later_history_can_recover():
    tool_message = receipt(child_usage())
    incomplete = {"messages": [tool_message, AIMessage(id="final", content="done")]}
    TokenUsageMiddleware()._apply(incomplete)
    assert tool_message.artifact["subagent_token_usage"]["usage"] == child_usage()
    complete = {"messages": [dispatch(), tool_message, incomplete["messages"][-1]]}
    assert applied(complete)["dispatch"].usage_metadata == tokens(11, 6)


def test_parallel_receipts_merge_each_call_once_and_keep_model_buckets():
    ai = dispatch("one")
    ai.tool_calls.append({"name": "task", "id": "two", "args": {}})
    other_usage = {**tokens(2, 1), "by_model": {"other-child": tokens(2, 1)}}
    state = {"messages": [ai, receipt(child_usage(), call="one"), receipt(other_usage, call="two"), AIMessage(id="final", content="done")]}
    updates = applied(state)
    assert updates["dispatch"].usage_metadata == tokens(13, 7)
    assert updates["dispatch"].additional_kwargs["subagent_token_usage_by_model"] == {"child": tokens(10, 5), "other-child": tokens(2, 1)}
    committed = {"messages": [updates["dispatch"], *state["messages"][1:-1], updates["final"]]}
    assert TokenUsageMiddleware()._apply(committed) is None


@pytest.mark.asyncio
async def test_disabled_usage_does_not_create_receipt(monkeypatch, tmp_path):
    app_config, _, _, _ = configure_child(monkeypatch, enabled=False)
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "disabled.db")) as saver:
        agent = graph(OfflineModel(responses=[dispatch(), AIMessage(content="done")]), saver)
        state = await agent.ainvoke({"messages": [HumanMessage(content="Run child")]}, {"configurable": {"thread_id": "thread"}}, context=context(app_config))
        ai = next(message for message in state["messages"] if isinstance(message, AIMessage) and message.tool_calls)
        tool_message = next(message for message in state["messages"] if isinstance(message, ToolMessage))
        assert ai.usage_metadata == tokens(1, 1)
        assert not tool_message.artifact or "subagent_token_usage" not in tool_message.artifact


@pytest.mark.asyncio
async def test_concurrent_parents_reusing_call_id_keep_account_thread_and_model_isolation(monkeypatch, tmp_path):
    app_config, _, _, _ = configure_child(monkeypatch)
    child_owner = ContextVar("offline_child_owner")
    child_results = {
        "first": SimpleNamespace(status=Status.RUNNING, ai_messages=[], result="first fixture", error=None, usage_reported=False,
                                 token_usage_records=[{"source_run_id": "first-child", "model_name": "first-model", **tokens(10, 5)}]),
        "second": SimpleNamespace(status=Status.RUNNING, ai_messages=[], result="second fixture", error=None, usage_reported=False,
                                  token_usage_records=[{"source_run_id": "second-child", "model_name": "second-model", **tokens(2, 1)}]),
    }
    arrivals, ready = set(), asyncio.Event()
    original_sleep = asyncio.sleep

    class Executor:
        def __init__(self, **kwargs):
            self.owner = kwargs["runtime_context"]["user_id"]

        def execute_async(self, prompt, task_id=None):
            child_owner.set(self.owner)
            return task_id

    async def synchronize_children(seconds):
        if seconds != 5:
            return await original_sleep(seconds)
        arrivals.add(child_owner.get())
        if len(arrivals) == 2:
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=2)
        child_results[child_owner.get()].status = Status.COMPLETED

    monkeypatch.setattr(tasks, "SubagentExecutor", Executor)
    monkeypatch.setattr(tasks, "get_background_task_result", lambda task_id: child_results[child_owner.get()])
    monkeypatch.setattr(tasks.asyncio, "sleep", synchronize_children)
    database = str(tmp_path / "parallel.db")
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        async def run(owner):
            agent = graph(OfflineModel(responses=[dispatch(), AIMessage(content="done")]), saver)
            return await agent.ainvoke({"messages": [HumanMessage(content=f"Run {owner}")]},
                                      {"configurable": {"thread_id": f"thread-{owner}"}},
                                      context=context(app_config, user=owner, thread=f"thread-{owner}", run=f"run-{owner}"))

        first, second = await asyncio.wait_for(asyncio.gather(run("first"), run("second")), timeout=5)
        for owner, state, expected in (("first", first, tokens(10, 5)), ("second", second, tokens(2, 1))):
            ai = next(message for message in state["messages"] if isinstance(message, AIMessage) and message.tool_calls)
            assert ai.usage_metadata == {key: value + tokens(1, 1)[key] for key, value in expected.items()}
            assert ai.additional_kwargs["subagent_token_usage_by_model"] == {f"{owner}-model": expected}
            assert ai.additional_kwargs["subagent_token_usage_by_call"] == {"same-call": {**expected, "by_model": {f"{owner}-model": expected}}}
        assert arrivals == {"first", "second"}
        assert not tasks._subagent_usage_cache


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [asyncio.CancelledError, RuntimeError])
async def test_real_tool_exception_releases_capture_and_next_call_keeps_own_usage(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(tasks, "_subagent_usage_cache", {})
    entered = []

    async def action(runtime: Runtime, fail: bool):
        """Offline action with child usage and a synthetic stop."""
        entered.append(fail)
        tasks._cache_subagent_usage(runtime.tool_call_id, child_usage(10 if fail else 2, 5 if fail else 1))
        if fail:
            raise failure("synthetic tool stop")
        return "action succeeded", {"existing": "keep"}

    tool = StructuredTool.from_function(coroutine=action, name="ndt_action", response_format="content_and_artifact")

    def model(fail):
        return OfflineModel(responses=[AIMessage(id="dispatch", content="", usage_metadata=tokens(1, 1),
                                                tool_calls=[{"name": "ndt_action", "id": "same-call", "args": {"fail": fail}}]), AIMessage(content="done")])

    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "stopped.db")) as saver:
        failed = create_agent(model=model(True), tools=[tool], middleware=[TokenUsageMiddleware()], checkpointer=saver)
        with pytest.raises(failure, match="synthetic tool stop"):
            await asyncio.wait_for(failed.ainvoke({"messages": [HumanMessage(content="Stop action")]},
                                                  {"configurable": {"thread_id": "failed"}}), timeout=2)
        assert not tasks._subagent_usage_cache
        succeeded = create_agent(model=model(False), tools=[tool], middleware=[TokenUsageMiddleware()], checkpointer=saver)
        state = await asyncio.wait_for(succeeded.ainvoke({"messages": [HumanMessage(content="Next action")]},
                                                         {"configurable": {"thread_id": "next"}}), timeout=2)
        ai = next(message for message in state["messages"] if isinstance(message, AIMessage) and message.tool_calls)
        assert ai.usage_metadata == tokens(3, 2)
        tool_message = next(message for message in state["messages"] if isinstance(message, ToolMessage))
        assert tool_message.content == "action succeeded"
        assert tool_message.artifact == {"existing": "keep", "subagent_token_usage": {"version": 1, "usage": child_usage(2, 1)}}
        assert entered == [True, False]
        assert not tasks._subagent_usage_cache


def test_actual_ndt_approval_resume_delivers_cumulative_usage_but_journal_only_new_records(ndt, monkeypatch, tmp_path):
    from test_ndt_orchestration import config as app_config
    from test_ndt_phase_approvals import approval_reviewer
    from test_ndt_review_20260917 import real_delegate

    from app.ndt import agent
    from app.ndt.approval_store import ApprovalStore
    from app.ndt.approvals import ApprovalRuntime, checkpoint_resume_input
    from deerflow.config.agents_config import AgentConfig

    reads = []

    def read_reference(key: str):
        """Read a synthetic reference through an explicitly authorized tool."""
        reads.append(key)
        return {"status": "ok", "reference": "synthetic reference"}

    tool = StructuredTool.from_function(read_reference)
    worker = OfflineModel(responses=[AIMessage(content="", usage_metadata=tokens(10, 5),
                                               tool_calls=[{"name": tool.name, "id": "read-reference", "args": {"key": "fixture"}}]),
                                     AIMessage(content="", usage_metadata=tokens(2, 1),
                                               tool_calls=[{"name": "stage_progress", "id": "stage-report", "args": {"outcome": "complete", "summary": "Synthetic reference read", "remaining": []}}])])
    _, executor = real_delegate(ndt, monkeypatch, worker, integrations=[tool])

    async def run():
        cfg = app_config()
        cfg.database.backend = "sqlite"
        cfg.token_usage.enabled = True
        monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "child-checkpoints.db"))
        store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id="usage-parent", project_id="", run_id="usage-run")
        control = ApprovalRuntime(store, config={"context": {"thread_id": "usage-parent", "project_id": ""}}, app_config=cfg)
        await control.initialize()
        goal = "Read synthetic reference"
        parent = OfflineModel(responses=[AIMessage(id="parent-dispatch", content="", usage_metadata=tokens(1, 1),
                                                   tool_calls=[{"name": "ndt_action", "id": "parent-child", "args": {"action": {
                                                       "operation": "delegate_temporary", "role": "reference reader",
                                                       "task": goal, "tools": [tool.name]}}}]),
                                         AIMessage(id="parent-final", content="", usage_metadata=tokens(2, 1), tool_calls=[{
                                             "name": "ndt_delivery", "id": "delivery", "args": {"kind": "professional",
                                             "answer": "Synthetic reference read", "source_call_ids": ["parent-child"]}}])])
        monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
        monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: parent)
        monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kwargs: OfflineModel(responses=[AIMessage(content="offline summary")]))
        monkeypatch.setattr(agent, "load_agent_config", lambda *args, **kwargs: AgentConfig(name="ndt"))
        monkeypatch.setattr(agent, "external_tools", lambda config: [tool])
        monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: worker)
        journal = RunJournal("usage-run", "usage-parent", MemoryRunEventStore())
        config = {"configurable": {"thread_id": "usage-parent"}, "callbacks": [journal], "recursion_limit": 128}
        parent_database = str(tmp_path / "parent-checkpoints.db")

        def parent_graph(approval_runtime):
            graph = agent.make_ndt_agent({"context": {"thread_id": "usage-parent", "project_id": "", "__ndt_approval_runtime": approval_runtime}}, app_config=cfg)
            approval_runtime.lead_model = approval_reviewer()
            return graph

        async with AsyncSqliteSaver.from_conn_string(parent_database) as saver:
            actual = parent_graph(control)
            actual.checkpointer = saver
            paused = await actual.ainvoke({"messages": [HumanMessage(content=goal)]}, config)
            assert paused["__interrupt__"] and reads == []
            assert not any(isinstance(message, ToolMessage) and message.tool_call_id == "parent-child" for message in paused["messages"])
            child = next(iter(control.state["children"].values()))
            assert sum(record["total_tokens"] for record in child["usage_records"]) == 15
            assert journal.get_completion_data()["subagent_tokens"] == 15

        saved = await store.snapshot()
        restored = ApprovalRuntime(store, config=saved["config"], app_config=cfg, saved=saved["runtime"])
        row = (await store.list())[0]
        await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="approve-synthetic-reference")
        await restored.refresh()
        tasks._subagent_usage_cache.clear()
        resumed_journal = RunJournal("usage-run", "usage-parent", MemoryRunEventStore(), initial_state=journal.resume_state())
        resumed_config = {**config, "callbacks": [resumed_journal]}
        async with AsyncSqliteSaver.from_conn_string(parent_database) as saver:
            actual = parent_graph(restored)
            actual.checkpointer = saver
            completed = await actual.ainvoke(await checkpoint_resume_input(actual, resumed_config), resumed_config)
            assert not completed.get("__interrupt__") and reads == ["fixture"]
            tool_message = next(message for message in completed["messages"] if isinstance(message, ToolMessage) and message.tool_call_id == "parent-child")
            usage = tool_message.artifact["subagent_token_usage"]["usage"]
            assert usage == {**tokens(12, 6), "by_model": {"test": tokens(12, 6)}}
            ai = next(message for message in completed["messages"] if message.id == "parent-dispatch")
            assert ai.usage_metadata == tokens(13, 7)
            assert ai.additional_kwargs["subagent_token_usage_by_call"] == {"parent-child": usage}
            assert resumed_journal.get_completion_data()["subagent_tokens"] == 18
            assert resumed_journal.get_completion_data()["total_tokens"] == 23
            assert resumed_journal.get_completion_data()["llm_call_count"] == 4
            assert TokenUsageMiddleware()._apply((await actual.aget_state(resumed_config)).values, allow_legacy_cache=False) is None

    asyncio.run(run())
