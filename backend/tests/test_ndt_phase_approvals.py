"""Local acceptance: real LangGraph interrupts and durable SQL authorizations."""
import asyncio
import copy
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input
from app.ndt.migrations import ensure_schema
from app.ndt.research import ResearchRun
from deerflow.config.app_config import get_app_config
from deerflow.runtime.user_context import require_current_user


async def setup(tmp_path, *, saved=None):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approvals.db'}")
    await ensure_schema(engine)
    store = ApprovalStore(async_sessionmaker(engine, expire_on_commit=False), owner=str(require_current_user().id),
                          thread_id="conversation", project_id="", run_id="logical-run")
    cfg = get_app_config().model_copy(deep=True)
    cfg.subagents.approvals.enabled = True
    controller = ApprovalRuntime(store, config={"context": {"project_id": "", "thread_id": "conversation"}}, app_config=cfg, saved=saved)
    await controller.initialize()
    return engine, store, controller


def test_write_pause_restart_and_exact_once(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []
        async def save_remote(content: str):
            """Save a remote object."""
            effects.append(content)
            return {"status": "succeeded"}
        tool = StructuredTool.from_function(coroutine=save_remote)
        responses = [AIMessage(content="", tool_calls=[{"name": "save_remote", "args": {"content": "first"}, "id": "one"}]),
                     AIMessage(content="", tool_calls=[{"name": "save_remote", "args": {"content": "second"}, "id": "two"}]), AIMessage(content="done")]
        model = CaptureModel(responses=responses)
        child = await control.child(key="stable-child", assignment="Save two objects", tools=[tool.name])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            config = {"configurable": child.checkpoint_config()}
            paused = await graph.ainvoke({"messages": [HumanMessage(content="Save")]}, config=config)
            assert paused["__interrupt__"] and effects == []
            assert await child.saved(graph, config)
        await control.finish_segment()
        row = (await store.list())[0]
        assert [option["id"] for option in row["proposal"]["options"]] == ["once", "adjust", "stop"]
        decision = dict(revision=row["revision"], option_id="once", idempotency_key="same-key-after-response-loss")
        first = await store.decide(row["approval_id"], **decision)
        assert await store.decide(row["approval_id"], **decision) == first
        with pytest.raises(ApprovalConflict):
            await store.decide(row["approval_id"], **{**decision, "idempotency_key": "different-decision-key"})
        saved = await store.snapshot()
        restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        await restored.refresh()
        child2 = await restored.child(key="stable-child", assignment="Save two objects", tools=[tool.name])
        assert child2.phase_id == child.phase_id
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(restored, child=child2)], checkpointer=saver)
            paused_again = await graph.ainvoke(await checkpoint_resume_input(graph, config), config=config)
            assert paused_again["__interrupt__"] and effects == ["first"]
            assert len([row for row in await store.list() if row["state"] == "pending"]) == 1
        await engine.dispose()
    asyncio.run(run())


def test_real_parent_child_empty_search_pauses_and_resumes(ndt, tmp_path, monkeypatch):
    from app.ndt import agent, experts
    from test_ndt_orchestration import config as app_config
    from test_ndt_review_20260917 import real_delegate
    from deerflow.config.agents_config import AgentConfig
    from deerflow.config.runtime_paths import project_root
    searches = []
    def search(query: str):
        searches.append(query)
        return {"status": "ok", "results": []}
    tool = StructuredTool.from_function(search, name="web_search", description="Search public sources")
    worker = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "000831"}, "id": "search-one"}]), AIMessage(content="No source found")])
    _, executor = real_delegate(ndt, monkeypatch, worker, integrations=[tool])
    async def run():
        cfg = app_config()
        # Durable child graphs share the application's SQLite checkpoint file.
        cfg.database.backend = "sqlite"
        monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "child.db"))
        store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id="search-parent", project_id="", run_id="search-run")
        control = ApprovalRuntime(store, config={"context": {"thread_id": "search-parent", "project_id": ""}}, app_config=cfg)
        await control.initialize()
        parent = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary", "role": "researcher", "task": "查询000831", "tools": ["web_search"]}}, "id": "delegate"}]), AIMessage(content="Finished")])
        monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
        monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: parent)
        monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kwargs: CaptureModel(responses=[AIMessage(content="offline summary")]))
        monkeypatch.setattr(agent, "load_agent_config", lambda *args, **kwargs: AgentConfig(name="ndt"))
        monkeypatch.setattr(agent, "external_tools", lambda _: [tool])
        monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: worker)
        graph = agent.make_ndt_agent({"context": {"thread_id": "search-parent", "project_id": "", "__ndt_approval_runtime": control}}, app_config=cfg)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "parent.db")) as saver:
            graph.checkpointer = saver
            run_config = {"configurable": {"thread_id": "search-parent"}, "recursion_limit": 512}
            result = await graph.ainvoke({"messages": [HumanMessage(content="查询000831")]}, run_config)
            assert result["__interrupt__"] and searches == ["000831"]
            assert control.pending()
            child = next(iter(control.state["children"].values()))
            assert child["status"] == "waiting_approval"
            assert not executor.get_background_task_result(child["phase_id"])
            assert control.research.reserved == {"web_search": 0, "web_fetch": 0}
            row = control.pending()[0]
            await store.decide(row["approval_id"], revision=row["revision"], option_id="stop", idempotency_key="stop-no-result-query")
            await control.refresh()
            result = await graph.ainvoke(await checkpoint_resume_input(graph, run_config), run_config)
            assert not result.get("__interrupt__") and searches == ["000831"]
    asyncio.run(run())


@pytest.mark.parametrize("choice", ["stop", "adjust"])
def test_stop_and_adjust_never_execute_original(tmp_path, choice):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []
        async def mutate(value: str):
            """Change remote data."""
            effects.append(value)
            return "saved"
        tool = StructuredTool.from_function(coroutine=mutate)
        child = await control.child(key="child", assignment="Modify", tools=[tool.name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": tool.name, "args": {"value": "original"}, "id": "mutation"}]), AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            config = {"configurable": child.checkpoint_config()}
            result = await graph.ainvoke({"messages": [HumanMessage(content="Modify")]}, config)
            assert result["__interrupt__"]
            row = (await store.list())[0]
            await store.decide(row["approval_id"], revision=row["revision"], option_id=choice,
                               idempotency_key="explicit-user-choice", instruction="只整理资料" if choice == "adjust" else "")
            await control.refresh()
            result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert effects == []
            if choice == "adjust":
                replacement = control.pending()[0]
                assert result["__interrupt__"] and "只整理资料" in replacement["proposal"]["summary"]
                await store.decide(replacement["approval_id"], revision=replacement["revision"], option_id="phase", idempotency_key="confirm-adjusted-plan")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and effects == []
            else:
                assert not result.get("__interrupt__") and control.state["stopped"]
        await engine.dispose()
    asyncio.run(run())


def test_owner_project_and_unknown_effect_boundary(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        binding = {"owner": store.owner, "thread_id": store.thread_id, "project_id": "", "display": []}
        row = await control.request("phase", reason="unknown_result", operation="result_publish", arguments={"target": "A"}, binding=binding)
        assert {option["id"] for option in row["proposal"]["options"]} == {"adjust", "stop"}
        for owner, project in [("other-account", ""), (store.owner, "other-project")]:
            isolated = ApprovalStore(store.sf, owner=owner, project_id=project, thread_id=store.thread_id, run_id=store.run_id)
            assert await isolated.list() == []
            with pytest.raises(KeyError):
                await isolated.decide(row["approval_id"], revision=1, option_id="stop", idempotency_key="unauthorized-account")
        await engine.dispose()
    asyncio.run(run())


def test_full_research_snapshot_preserves_evidence_budget_and_waiting_time(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        research = ResearchRun(control.app_config.subagents.research)
        batch = research.begin(research_id=None, binding=("owner", "thread", "project", "expert", "role"), goals=("000831 今日开盘",), assignment="查询 000831", limits={"web_search": 2, "web_fetch": 3})
        batch.task.evidence["verified-body"] = {"url": "https://example.test/000831", "text": "今开:52.50"}
        research.used["web_search"] = 1
        research.model_calls = 7
        research.tokens = 1234
        research.pause_clock()
        saved = research.export_state()
        restored = ResearchRun.restore(control.app_config.subagents.research, saved)
        expected = copy.deepcopy(saved["tasks"])
        for task in expected.values():
            task["active"] = False  # Pausing releases the execution reservation.
        assert restored.export_state()["tasks"] == expected
        assert restored.used == research.used and restored.model_calls == 7 and restored.tokens == 1234
        assert restored.snapshot()["seconds_remaining"] == research.snapshot()["seconds_remaining"]
        restored.resume_clock()
        assert restored.tasks[batch.task.research_id].evidence["verified-body"]["text"] == "今开:52.50"
        saved["seconds_remaining"] = saved["config"]["timeout_seconds"] - 300
        lowered = control.app_config.subagents.research.model_copy(update={"timeout_seconds": 400})
        restricted = ResearchRun.restore(lowered, saved)
        assert restricted.snapshot()["seconds_remaining"] == 100
        await engine.dispose()
    asyncio.run(run())


def test_stage_budget_continues_without_replaying_reads(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        control.app_config.subagents.approvals.max_tool_calls_per_phase = 1
        calls = []
        async def search(query: str):
            """Search public data."""
            calls.append(query)
            return {"status": "ok", "results": [{"title": query}]}
        tool = StructuredTool.from_function(coroutine=search, name="web_search")
        child = await control.child(key="budgeted", assignment="Find two sources", tools=[tool.name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": tool.name, "args": {"query": query}, "id": query}])
                                      for query in ["first", "second"]] + [AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            config = {"configurable": child.checkpoint_config()}
            paused = await graph.ainvoke({"messages": [HumanMessage(content="Find two sources")]}, config)
            assert paused["__interrupt__"] and calls == ["first"]
            row = control.pending()[0]
            assert row["proposal"]["reason_code"] == "phase_budget"
            await store.decide(row["approval_id"], revision=1, option_id="phase", idempotency_key="allow-next-stage-only")
            await control.refresh()
            finished = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert not finished.get("__interrupt__") and calls == ["first", "second"]
            assert child.info["stage"] == 2 and child.info["stage_tool_calls"] == 1
            assert child.info["tool_calls"] == 2
        await engine.dispose()
    asyncio.run(run())


def test_phase_write_grant_expires_at_next_stage(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        control.app_config.subagents.approvals.max_tool_calls_per_phase = 2
        effects = []
        async def write(action: dict):
            """Save a project draft."""
            effects.append(action["draft"]["content"])
            return {"status": "succeeded"}
        async def binding(action):
            return {"project_version": 1, "scope": "drafts", "display": ["当前项目草稿"]}
        async def revalidate():
            pass
        operations = SimpleNamespace(approval_binding=binding, revalidate_evidence=revalidate)
        tool = StructuredTool.from_function(coroutine=write, name="ndt_action")
        child = await control.child(key="draft-writer", assignment="Save drafts", tools=[tool.name], operations=operations)
        responses = [AIMessage(content="", tool_calls=[{"name": tool.name, "args": {"action": {
            "operation": "draft_create", "draft": {"content": text}}}, "id": text}]) for text in ["first", "second", "third"]]
        model = CaptureModel(responses=responses + [AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            config = {"configurable": child.checkpoint_config()}
            paused = await graph.ainvoke({"messages": [HumanMessage(content="Save drafts")]}, config)
            assert paused["__interrupt__"] and effects == []
            row = control.pending()[0]
            assert "phase" in [option["id"] for option in row["proposal"]["options"]]
            await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow-drafts-in-stage-one")
            await control.refresh()
            paused = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert paused["__interrupt__"] and effects == ["first", "second"]
            row = control.pending()[0]
            assert row["proposal"]["reason_code"] == "phase_budget"
            await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow-stage-two-read-scope")
            await control.refresh()
            paused = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert paused["__interrupt__"] and effects == ["first", "second"]
            assert control.pending()[0]["proposal"]["reason_code"] == "major_operation"
            assert child.info["stage"] == 2
        await engine.dispose()
    asyncio.run(run())


def test_pause_journal_and_cumulative_usage():
    from uuid import uuid4
    from langgraph.errors import GraphInterrupt
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.journal import RunJournal
    async def run():
        events = MemoryRunEventStore()
        journal = RunJournal("r", "t", events, initial_state={"total_tokens": 125, "llm_call_count": 3,
                             "first_human_message": "查询000831", "external_source_ids": ["old-child"]})
        journal.on_chain_error(GraphInterrupt(()), run_id=uuid4())
        journal.on_chain_end({"__interrupt__": ["approval"]}, run_id=uuid4())
        await journal.flush()
        rows = await events.list_events("t", "r")
        assert [item["event_type"] for item in rows] == ["run.pause", "run.pause"]
        assert all(item["metadata"]["status"] == "waiting_approval" for item in rows)
        restored = RunJournal("r", "t", events, initial_state=journal.resume_state())
        assert restored.get_completion_data()["total_tokens"] == 125
        assert restored.get_completion_data()["llm_call_count"] == 3
        assert restored._human_input_recorded and "old-child" in restored._counted_external_source_ids
    asyncio.run(run())


def test_plan_pause_does_not_consume_retry_or_start_downstream():
    from langgraph.errors import GraphInterrupt
    from app.ndt.planning import execute_plan
    from app.ndt.tools import PlanNode
    from test_ndt_execution_plan import accepted_delivery
    async def run():
        nodes = [PlanNode(node_id="one", worker="temporary", role="reader", task="Read"),
                 PlanNode(node_id="two", worker="temporary", role="writer", task="Write", depends_on=["one"])]
        calls = []
        async def paused(action):
            calls.append(action)
            raise GraphInterrupt(())
        waiting = await execute_plan(nodes, paused)
        assert waiting["status"] == "waiting_approval" and len(calls) == 1
        assert all(item["state"] == "waiting_approval" for item in waiting["nodes"])
        async def complete(action):
            calls.append(action)
            return {"state": "succeeded", "error_code": None, "data": accepted_delivery("verified")}
        finished = await execute_plan(nodes, complete, previous_results=waiting["nodes"])
        assert finished["status"] == "completed"
        assert calls[0] == calls[1]
        assert finished["nodes"][0]["attempts"][0]["attempt"] == 1
    asyncio.run(run())


def test_reviewed_stock_evidence_survives_executor_safety_failure():
    from langchain_core.messages import ToolMessage
    from app.ndt.agent import FormalDraftDelegationMiddleware
    from deerflow.subagents.executor import _tool_result_succeeded
    async def run():
        research = SimpleNamespace(lock=__import__("threading").RLock(), tasks={"stock": SimpleNamespace(
            goals={"G1": "000831 今日开盘"}, report={"outcome": "ready_for_review"},
            review={"status": "model_reviewed", "decisions": [{"goal_id": "G1", "verdict": "supported"}]} )})
        answer = "历史回放已核验的 000831 开盘信息保留。[来源](https://example.test/000831)"
        graph = create_agent(model=CaptureModel(responses=[AIMessage(content=answer)]),
            middleware=[FormalDraftDelegationMiddleware(research)], tools=[])
        result = await graph.ainvoke({"messages": [HumanMessage(content="查询000831今日开盘信息"),
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary"}}, "id": "stock"}]),
            ToolMessage(content='{"state":"failed","data":{"execution_status":"failed"}}', tool_call_id="stock", name="ndt_action")]})
        assert result["messages"][-1].content == answer
        assert _tool_result_succeeded(ToolMessage(content='{"status":"recorded"}', tool_call_id="progress", name="research_progress"))
    asyncio.run(run())


def test_startup_only_resumes_persisted_decisions(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from app.gateway import approval_service
    from deerflow.runtime.runs.manager import RunManager, RunRecord
    from deerflow.runtime.runs.schemas import RunStatus, DisconnectMode
    async def run():
        engine, store, control = await setup(tmp_path)
        row = await control.request("phase", reason="phase_budget", operation="stage_continue",
            arguments={}, binding={"display": []})
        manager = RunManager()
        record = RunRecord(store.run_id, store.thread_id, "ndt", RunStatus.error, DisconnectMode.continue_, user_id=store.owner)
        manager._runs[record.run_id] = record
        app = SimpleNamespace(state=SimpleNamespace(run_manager=manager))
        monkeypatch.setattr(approval_service, "get_session_factory", lambda: store.sf)
        monkeypatch.setattr("app.gateway.deps.get_local_provider", lambda: SimpleNamespace(get_user=AsyncMock(return_value=require_current_user())))
        continuation = AsyncMock()
        monkeypatch.setattr(approval_service, "resume_authorized", continuation)
        await approval_service.recover_decided_approvals(app)
        assert record.status == RunStatus.waiting_approval and continuation.await_count == 0
        await store.decide(row["approval_id"], revision=1, option_id="stop", idempotency_key="decision-before-restart")
        await approval_service.recover_decided_approvals(app)
        assert continuation.await_count == 1
        await engine.dispose()
    asyncio.run(run())


def test_unknown_mutation_pauses_without_retrying_effect(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []
        async def save(value: str):
            """Persist a remote object."""
            effects.append(value)
            raise RuntimeError("response unavailable after write")
        tool = StructuredTool.from_function(coroutine=save)
        child = await control.child(key="uncertain", assignment="Save once", tools=[tool.name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": tool.name, "args": {"value": "once"}, "id": "effect"}]), AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            config = {"configurable": child.checkpoint_config()}
            await graph.ainvoke({"messages": [HumanMessage(content="Save")]}, config)
            row = control.pending()[0]
            await store.decide(row["approval_id"], revision=1, option_id="once", idempotency_key="approve-original-write")
            await control.refresh()
            result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert result["__interrupt__"] and effects == ["once"]
            uncertain = control.pending()[0]
            assert uncertain["proposal"]["reason_code"] == "unknown_result"
            assert {item["id"] for item in uncertain["proposal"]["options"]} == {"adjust", "stop"}
            assert (await store.get(row["approval_id"]))["state"] == "stale"
            await store.decide(uncertain["approval_id"], revision=1, option_id="stop", idempotency_key="do-not-repeat-effect")
            await control.refresh()
            result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert not result.get("__interrupt__") and effects == ["once"]
        await engine.dispose()
    asyncio.run(run())


def test_prior_verified_evidence_survives_stage_renewal():
    from test_ndt_research_semantics import ready, review_args
    research, batch = ready()
    async def run():
        assert (await research.review_tool().ainvoke(review_args(batch)))["status"] == "recorded"
        original = copy.deepcopy(research.delivery_evidence()[0]["supported"])
        assert original and batch.renew()
        assert batch.task.review is None  # New evidence still requires its own review.
        assert research.delivery_evidence()[0]["supported"] == original
        assert original[0]["statement"] in research.unreviewed_delivery()
        restored = ResearchRun.restore(research.config, research.export_state())
        assert restored.delivery_evidence()[0]["supported"] == original
        batch.task.review = {"decisions": [{**original[0], "verdict": "unsupported"}]}
        assert research.delivery_evidence()[0]["supported"] == []
    asyncio.run(run())


def test_concurrent_decisions_and_expired_resource_replacement(tmp_path, monkeypatch):
    from app.gateway.approval_service import validate_pending_proposal
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="resource", assignment="Modify", tools=["remote_save"])
        call = {"name": "remote_save", "args": {"path": "versioned-object"}}
        row = await control.request(child.phase_id, reason="major_operation", operation=call["name"],
            arguments=call["args"], binding=await child.binding(call))
        decision = dict(revision=1, option_id="once", idempotency_key="concurrent-same-decision")
        accepted = await asyncio.gather(store.decide(row["approval_id"], **decision), store.decide(row["approval_id"], **decision))
        assert accepted[0] == accepted[1]
        fresh = await control.request(child.phase_id, reason="major_operation", operation=call["name"],
            arguments={"path": "another-object"}, binding=await child.binding(call))
        cfg = control.app_config.model_copy(deep=True)
        cfg.subagents.approvals.max_tool_calls_per_phase += 1
        record = SimpleNamespace(run_id=store.run_id, thread_id=store.thread_id, user_id=store.owner)
        results = await asyncio.gather(*[validate_pending_proposal(record, store, fresh["approval_id"], SimpleNamespace(app_config=cfg)) for _ in range(2)], return_exceptions=True)
        assert all(isinstance(item, ApprovalConflict) for item in results)
        rows = await store.list()
        assert len([item for item in rows if item["state"] == "pending"]) == 1
        assert (await store.get(fresh["approval_id"]))["state"] == "stale"
        await engine.dispose()
    asyncio.run(run())
