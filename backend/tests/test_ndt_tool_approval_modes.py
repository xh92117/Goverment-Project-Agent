import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph

from app.gateway.services import apply_execution_mode_budget, merge_run_context_overrides
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input, public_approval
from app.ndt.research import ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig
from test_ndt_phase_approvals import approval_review, approval_reviewer, gateway as gateway, ndt as ndt, setup
from test_ndt_review_20260917 import CaptureModel, real_delegate


def call(name, args, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": call_id}])


@pytest.mark.parametrize("automatic", [False, True])
def test_budget_decision_then_delivery_without_second_approval(tmp_path, automatic):
    async def run():
        engine, store, original = await setup(tmp_path)
        try:
            config = {"context": {"ndt_auto_approve_tools": automatic}}
            control = ApprovalRuntime(store, config=config, app_config=original.app_config)
            control.lead_model = approval_reviewer()
            control.app_config.subagents.approvals.max_tool_calls_per_phase = 1
            await control.initialize()
            child = await control.child(key="reader", assignment="Read both sources.", tools=["read_file"])
            child.info["require_stage_report"] = True
            reads = []

            async def read_file(path: str):
                """Read one source."""
                reads.append(path)
                return {"status": "ok", "content": path}

            model = CaptureModel(responses=[
                call("read_file", {"path": "A"}, "a"),
                call("stage_progress", {"outcome": "partial", "summary": "Read A.", "remaining": ["Read B."]}, "first"),
                call("read_file", {"path": "B"}, "b"),
                call("stage_progress", {"outcome": "complete", "summary": "Both sources read.", "remaining": []}, "last"),
            ])
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "steps.db")) as saver:
                def graph(runtime, worker):
                    return create_agent(model, tools=[StructuredTool.from_function(coroutine=read_file)],
                                        middleware=[ApprovalMiddleware(runtime, child=worker)], checkpointer=saver)
                runner = graph(control, child)
                graph_config = {"configurable": child.checkpoint_config()}
                result = await runner.ainvoke({"messages": [HumanMessage(content="Read both sources.")]}, graph_config)
                if not automatic:
                    assert reads == ["A"] and result["__interrupt__"]
                    row, = control.pending()
                    assert public_approval(row)["budget"]["used_tool_calls"] == 1
                    await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="one")
                    saved = await store.snapshot()
                    control = ApprovalRuntime(store, config=saved["config"], app_config=original.app_config, saved=saved["runtime"])
                    control.lead_model = approval_reviewer()
                    await control.refresh()
                    child = await control.child(key="reader", assignment="Read both sources.", tools=["read_file"])
                    runner = graph(control, child)
                    result = await runner.ainvoke(await checkpoint_resume_input(runner, graph_config), graph_config)
                assert not result.get("__interrupt__") and reads == ["A", "B"]
                assert child.info["stage_report"]["outcome"] == "complete"
                row, = await store.list()
                assert row["decision"]["option_id"] == ("phase" if automatic else "once")
                assert (row["decision"].get("actor") == "lead") is automatic
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_gateway_mode_is_typed_and_mirrored():
    for value in (False, True):
        config = {}
        merge_run_context_overrides(config, {"ndt_auto_approve_tools": value})
        apply_execution_mode_budget(config, None)
        assert all(config[key]["ndt_auto_approve_tools"] is value for key in ("context", "configurable"))
    with pytest.raises(HTTPException):
        apply_execution_mode_budget({"context": {"ndt_auto_approve_tools": "false"}}, None)


@pytest.mark.parametrize("paths", [["notes.txt"], ["notes.txt", "appendix.txt"]])
def test_once_shows_queued_targets_and_reserves_its_summary(tmp_path, paths):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            child = await control.child(key="one", assignment="Read requested file", tools=["read_file"])
            child.info["stage_tool_calls"] = control.app_config.subagents.approvals.max_tool_calls_per_phase
            control.app_config.subagents.approvals.max_model_calls_per_phase = 1
            seen = []
            def read_file(path: str):
                """Read the selected file."""
                seen.append(path)
                return {"text": "sample"}
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[
                {"name": "read_file", "args": {"path": path}, "id": str(index)} for index, path in enumerate(paths)
            ]), AIMessage(content="Summary from the read")])
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "one.db")) as saver:
                graph = create_agent(model, tools=[StructuredTool.from_function(read_file)],
                                     middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                result = await graph.ainvoke({"messages": [HumanMessage(content="Read the file")]}, config)
                row, = control.pending()
                assert result["__interrupt__"] and not seen
                assert public_approval(row)["queued_calls"] == [{"operation": "read_file", "targets": [path]} for path in paths]
                await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="single")
                await control.refresh()
                # The approved execution has already used its stage model turn to select the read.
                await control.apply_stage(await store.get(row["approval_id"]), "once", child)
                child.info["model_calls"] = 1
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and result["messages"][-1].content == "Summary from the read"
                assert len(seen) == 1 and seen[0] in paths and child.info["single_step_summary_used"]
                assert len(await store.list()) == 1
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_lead_single_delegation_can_review_web_receipt_and_deliver(ndt, tmp_path, monkeypatch):
    from app.ndt import agent
    from app.ndt.approval_store import ApprovalStore
    from deerflow.config.agents_config import AgentConfig
    from test_ndt_adaptive_research import BODY, URL, ResearchLead, ResearchWorker
    from test_ndt_orchestration import config as app_config

    queries, urls = [], []
    def search(query: str, engine: str = "exa"):
        queries.append(query)
        return {"status": "ok", "provider": engine, "results": [{"url": URL, "title": "official"}]}
    def fetch(url: str):
        urls.append(url)
        return {"status": "ok", "content": BODY}
    tools = [StructuredTool.from_function(search, name="web_search", description="Search"),
             StructuredTool.from_function(fetch, name="web_fetch", description="Read")]
    worker = ResearchWorker(responses=[], step=7)
    _, executor = real_delegate(ndt, monkeypatch, worker, integrations=tools)
    lead = ResearchLead(responses=[])
    monkeypatch.setattr(agent, "create_chat_model", lambda **_: lead)
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **_: lead)
    monkeypatch.setattr(executor, "create_chat_model", lambda **_: worker)
    monkeypatch.setattr(agent, "external_tools", lambda _: tools)
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setenv("AGENT_BASE_DB_PATH", str(tmp_path / "worker.db"))

    async def run():
        cfg = app_config()
        cfg.database.backend = "sqlite"
        context = {"project_id": "", "thread_id": "one-delegate", "ndt_web_search_enabled": True, "ndt_auto_approve_tools": False}
        store = ApprovalStore(ndt.sf, owner=ndt.owner, thread_id=context["thread_id"], project_id="", run_id="one-step")
        control = ApprovalRuntime(store, config={"context": context}, app_config=cfg)
        await control.initialize()
        ApprovalMiddleware(control).phase_info()["stage_tool_calls"] = cfg.subagents.approvals.max_tool_calls_per_phase
        graph = agent.make_ndt_agent({"context": {**context, "__ndt_approval_runtime": control}}, app_config=cfg)
        config = {"configurable": {"thread_id": context["thread_id"]}, "recursion_limit": 100}
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "lead.db")) as saver:
            graph.checkpointer = saver
            result = await graph.ainvoke({"messages": [HumanMessage(content="核对无损检测适用范围。")]}, config)
            row, = control.pending()
            assert result["__interrupt__"] and not queries
            assert public_approval(row)["queued_calls"][0]["operation"] == "delegate_temporary"
            await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="delegate-once")
            await control.refresh()
            result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert not result.get("__interrupt__") and len(await store.list()) == 1
            assert len(queries) == 1 and urls == [URL]
            assert URL in result["messages"][-1].content and "该办法适用于本地区公开检测业务。" in result["messages"][-1].content
    asyncio.run(run())


@pytest.mark.parametrize("automatic,verdict", [(False, "present"), (True, "present"), (True, "return_to_lead")])
@pytest.mark.parametrize("request_limit", [1, 3], ids=["request-extension", "next-batch"])
def test_web_renewal_uses_one_bound_decision(tmp_path, automatic, verdict, request_limit):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            control.auto_approve_tools = automatic
            control.lead_model = CaptureModel(responses=[approval_review(verdict)])
            ledger = ResearchRun(ResearchBudgetConfig(max_fetches=request_limit))
            control.research = ledger
            ledger.authorize_tool_allowance = control.authorize_tool_allowance
            scope = {"binding": (control.store.owner, control.store.thread_id, control.store.project_id), "goals": ["verify date"],
                     "assignment": "Read the dated supplement", "limits": {"web_fetch": 1, "web_search": 2}}
            first = ledger.begin(research_id=None, **scope)
            rid = first.task.research_id
            assert first.take("web_search") is None
            first.finish_call()
            assert first.take("web_fetch") is None
            first.finish_call()
            await first.progress_tool().ainvoke({"outcome": "needs_more", "summary": "Index only",
                "gaps": ["Date missing"], "next_strategy": scope["assignment"]})
            first.close()

            async def renew(_state):
                if request_limit == 1:
                    result = await ledger.extension_tool().ainvoke({"research_id": rid, "batch": 1,
                        "tool": "web_fetch", "extra_calls": 1, "reason": scope["assignment"]})
                    if result["status"] != "granted":
                        return {"allowed": False}
                limits = await ledger.authorize_next_batch(rid, scope["binding"], scope["limits"], scope["assignment"])
                if limits is None:
                    return {"allowed": False}
                assert limits == {"web_fetch": 1, "web_search": 1}
                resumed = ledger.begin(research_id=rid, **{**scope, "limits": limits})
                assert resumed.take("web_fetch") is None
                resumed.finish_call()
                assert resumed.take("web_fetch") == "batch_budget_exhausted"
                resumed.close()
                return {"allowed": True}

            builder = StateGraph(dict)
            builder.add_node("renew", renew)
            builder.add_edge(START, "renew")
            builder.add_edge("renew", END)
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "research.db")) as saver:
                graph = builder.compile(checkpointer=saver)
                config = {"configurable": {"thread_id": "renew"}}
                result = await graph.ainvoke({}, config)
                if not automatic:
                    assert result["__interrupt__"] and ledger.used["web_fetch"] == 1 and not ledger.tool_extensions
                    row, = control.pending()
                    assert public_approval(row)["budget"]["requested_calls"] == {"web_fetch": 1}
                    await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="fetch")
                    await control.refresh()
                    result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            assert result == {"allowed": verdict == "present"}
            row, = await store.list()
            assert row["state"] == "decided" and (row["decision"].get("actor") == "lead") is automatic
            assert ledger.used["web_fetch"] == (2 if verdict == "present" else 1)
            assert bool(ledger.tool_extensions) is (request_limit == 1 and verdict == "present")
            ledger.model_calls = ledger.config.max_model_calls
            assert not await control.authorize_tool_allowance(scope=["out-of-model-calls"], calls={"web_fetch": 1},
                summary="Read the next source", resources=[])
            assert len(await store.list()) == 1
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_redelegated_tool_uses_a_bounded_grant_and_writes_still_wait(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            control.auto_approve_tools = True
            control.app_config.subagents.tool_call_limits["read_file"] = 2
            old = await control.child(key="old", assignment="Read index", tools=["read_file"])
            old.info.update(budget_goal_ids=["g1"], budget_handoff={"limits": {"read_file": 2}})
            child = await control.child(key="new", assignment="Read supplement", tools=["read_file", "write_conversation_file"])
            child.info["budget_goal_ids"] = ["g1"]
            middleware = ApprovalMiddleware(control, child=child)
            effects = []
            async def read(request):
                effects.append(request.tool_call["id"])
                return ToolMessage(content="file contents", name="read_file", tool_call_id=request.tool_call["id"])
            for key in ("a", "b"):
                await middleware.awrap_tool_call(SimpleNamespace(tool_call={"id": key, "name": "read_file", "args": {"path": key}},
                    runtime=None), read)
            row, = await store.list()
            assert effects == ["a", "b"] and row["proposal"]["budget"]["requested_calls"] == {"read_file": 2}
            assert row["decision"] == {"actor": "lead", "option_id": "once"}
            write = {"id": "save", "name": "write_conversation_file", "args": {"filename": "report.md", "content": "draft"}}
            pending = await control.request(child.phase_id, reason="major_operation", operation=write["name"],
                arguments=write["args"], binding=await child.binding(write))
            assert pending["state"] == "pending" and not pending["grant"]
        finally:
            await engine.dispose()
    asyncio.run(run())
