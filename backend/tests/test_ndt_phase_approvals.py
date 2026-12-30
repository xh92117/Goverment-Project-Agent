"""Local acceptance: real LangGraph interrupts and durable SQL authorizations."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.runtime import Runtime
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input
from app.ndt.migrations import ensure_schema
from app.ndt.research import ResearchMiddleware, ResearchRun
from app.ndt.web_access import LeadWebAccess
from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
from deerflow.config.app_config import get_app_config
from deerflow.runtime.user_context import require_current_user


def approval_review(decision="present"):
    return AIMessage(content="", tool_calls=[{"id": "supervisor", "name": "review_child_request",
        "args": {"decision": decision, "summary": "主智能体已核对操作与执行范围。"}}])


def approval_reviewer():
    return CaptureModel(responses=[approval_review()])


async def setup(tmp_path, *, saved=None):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'approvals.db'}")
    await ensure_schema(engine)
    store = ApprovalStore(async_sessionmaker(engine, expire_on_commit=False), owner=str(require_current_user().id),
                          thread_id="conversation", project_id="", run_id="logical-run")
    cfg = get_app_config().model_copy(deep=True)
    cfg.subagents.approvals.enabled = True
    controller = ApprovalRuntime(store, config={"context": {"project_id": "", "thread_id": "conversation"}}, app_config=cfg, saved=saved)
    controller.lead_model = approval_reviewer()
    await controller.initialize()
    return engine, store, controller


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["graph", "phase", "request", "nested"])
async def test_invalid_evidence_reset_refunds_unsent_calls_and_preserves_command(tmp_path, path):
    from unittest.mock import AsyncMock

    from langchain.agents.middleware.types import ExtendedModelResponse

    from app.ndt.agent import NdtScopeMiddleware, NdtState
    from app.ndt.tools import EvidenceContextInvalid
    from deerflow.config.subagents_config import ResearchBudgetConfig

    engine, store, control = await setup(tmp_path)
    try:
        run = control.research = ResearchRun(
            ResearchBudgetConfig(max_reserved_tokens=1000, model_call_token_reserve=100),
            persist_budget=control.persist, budget_policy_version=1,
        )
        approval = ApprovalMiddleware(control)
        info = approval.phase_info()
        ops = SimpleNamespace(
            bind=AsyncMock(), conversation_inputs=None, invalidated_actions=set(),
            report_delivery_from_messages=AsyncMock(return_value=None),
            revalidate_evidence=AsyncMock(side_effect=EvidenceContextInvalid(["revoked"])),
        )
        scope = NdtScopeMiddleware(ops, may_summarize=lambda _: False)
        messages = [HumanMessage(content="继续核验")]
        if path == "graph":
            model = CaptureModel(responses=[])
            graph = create_agent(model=model, middleware=[approval, scope, ResearchMiddleware(run, lead=True)], state_schema=NdtState)
            reset = await graph.ainvoke({"messages": messages})
            assert not model.captured and len(reset["messages"]) == 1
        else:
            async def reset_evidence():
                return await scope.awrap_model_call(ModelRequest(model=None, messages=messages),
                                                    lambda _: pytest.fail("unexpected model send"))

            async def reserved():
                run.begin_closing()
                attempt = run.reserve_model_attempt(lead=True, purpose="final_review")
                return await run.invoke_reserved(attempt, reset_evidence)

            if path == "request":
                response = await reserved()
            else:
                response = await control.invoke_phase_model(info, reserved if path == "nested" else reset_evidence,
                                                            marker="single_step_summary_used")
            assert isinstance(response, ExtendedModelResponse)
            reset = response.command.update
            assert response.model_response.result[-1] is reset["messages"][-1]
            assert type(response.model_response) is ModelResponse
        ops.revalidate_evidence.assert_awaited_once()
        assert reset["ndt_invalidated_actions"] == ["revoked"] and reset["todos"] == [] and reset["viewed_images"] == {}
        saved = (await store.snapshot())["runtime"]
        assert saved["lead"]["model_calls"] == info["model_calls"] == 0
        assert "single_step_summary_used" not in saved["lead"]
        assert saved["research"]["model_calls"] == run.model_calls == run.unknown_usage_calls == 0
        assert not run.model_reservations and not run.closing["model_calls"] and not run.closing["review_calls"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [None, 1])
async def test_server_reply_keeps_phase_and_request_budget_on_resume(tmp_path, policy, monkeypatch):
    from unittest.mock import AsyncMock

    from app.ndt.agent import NdtScopeMiddleware, NdtState
    from app.ndt.tools import EvidenceContextInvalid
    from deerflow.config.subagents_config import ResearchBudgetConfig
    from deerflow.runtime import diagnostics

    monkeypatch.setattr(diagnostics, "registry", diagnostics.RuntimeDiagnostics())
    engine, store, control = await setup(tmp_path)
    try:
        config = ResearchBudgetConfig(max_reserved_tokens=1000, model_call_token_reserve=100)
        run = control.research = ResearchRun(config, persist_budget=control.persist, budget_policy_version=policy)
        if policy:
            run.begin_closing()
        approval = ApprovalMiddleware(control)
        model = CaptureModel(responses=[])
        ops = SimpleNamespace(bind=AsyncMock(), conversation_inputs=None, invalidated_actions=set(),
            report_delivery_from_messages=AsyncMock(return_value=None),
            revalidate_evidence=AsyncMock(side_effect=EvidenceContextInvalid(["revoked"])))
        graph = create_agent(model=model, state_schema=NdtState, middleware=[approval, ResearchMiddleware(run, lead=True),
            NdtScopeMiddleware(ops, may_summarize=lambda _: False)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="继续核验")]})
        assert result["ndt_invalidated_actions"] == ["revoked"] and len(result["messages"]) == 1
        assert not model.captured
        saved = (await store.snapshot())["runtime"]
        restored = ResearchRun.restore(config, saved["research"], persist_budget=control.persist, budget_policy_version=policy)
        assert approval.phase_info()["model_calls"] == saved["lead"]["model_calls"] == 0
        assert restored.model_calls == run.model_calls == restored.unknown_usage_calls == 0
        assert restored.model_reservations == {}
        reserved = diagnostics.registry.snapshot()["metrics"]["budget.research.reserved_tokens"]
        assert reserved["max"] == 100 and reserved["last"] == 0
        if policy:
            assert restored.closing == {"started": True, "model_calls": 0, "review_calls": 0}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_single_step_delivery_keeps_exclusive_tools_for_one_call(tmp_path):
    from app.ndt.agent import LEAD_REVIEW_TOOL, FormalDraftDelegationMiddleware

    engine, store, control = await setup(tmp_path)
    try:
        run = control.research = ResearchRun(control.app_config.subagents.research, persist_budget=control.persist)
        approval = ApprovalMiddleware(control, delivery_tool=LEAD_REVIEW_TOOL)
        approval.phase_info()["lease_calls"] = 0
        research = ResearchMiddleware(run, lead=True)
        formal = FormalDraftDelegationMiddleware(run, approval_middleware=approval)
        context = {"thread_id": "conversation"}
        request = ModelRequest(model=None, runtime=Runtime(context=context), messages=[HumanMessage(content="总结已有信息")],
            tools=research.tools)

        async def provider(req):
            assert req.runtime.context.get("__ndt_tool_lock") == "ndt_delivery"
            assert req.tools == [LEAD_REVIEW_TOOL] and req.tool_choice == "ndt_delivery"
            assert not any(message.name == "goal_intake" for message in req.messages)
            assert (await store.snapshot())["runtime"]["lead"]["model_calls"] == 1
            return ModelResponse(result=[AIMessage(content="", additional_kwargs={"__ndt_server_short_circuit": True})])

        result = await approval.awrap_model_call(request, lambda req: research.awrap_model_call(
            req, lambda inner: formal.awrap_model_call(inner, provider)))
        assert "__ndt_server_short_circuit" not in result.result[-1].additional_kwargs
        assert approval.phase_info()["model_calls"] == run.model_calls == run.unknown_usage_calls == 1
        assert "__ndt_tool_lock" not in context
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_child_stage_report_has_priority_over_web_handoff(tmp_path):
    engine, _, control = await setup(tmp_path)
    try:
        run = control.research = ResearchRun(control.app_config.subagents.research, persist_budget=control.persist)
        child = await control.child(key="report", assignment="summarize", tools=["stage_progress", "research_progress"])
        child.info.update(require_stage_report=True, report_requested=True)
        approval = ApprovalMiddleware(control, child=child)
        web = LeadWebAccess([], run, owner=control.store.owner, thread_id="conversation", project_id="", worker=True)
        web.batch = run.begin(research_id=None, binding=web.binding, goals=["g"], assignment="g", limits={"web_search": 1})
        web.batch.handoff_only = True
        research = ResearchMiddleware(run, batch=web.batch, stage_info=child.info)
        request = ModelRequest(model=None, messages=[], tools=[*approval.tools, web.batch.progress_tool()])

        async def provider(req):
            assert req.runtime.context["__ndt_tool_lock"] == "stage_progress"
            assert req.tools == approval.tools
            assert req.tool_choice == {"type": "function", "function": {"name": "stage_progress"}}
            return ModelResponse(result=[AIMessage(content="", usage_metadata={"input_tokens": 1, "output_tokens": 0, "total_tokens": 1})])

        await approval.awrap_model_call(request, lambda req: research.awrap_model_call(
            req, lambda inner: web.awrap_model_call(inner, provider)))
        assert run.tokens == run.model_calls == child.info["model_calls"] == 1
        call = SimpleNamespace(tool_call={"name": "stage_progress", "id": "finish"})

        async def submit(_):
            return await approval.tools[0].ainvoke({"outcome": "blocked", "summary": "缺少原文", "remaining": ["核对原文"]})

        assert json.loads(await research.awrap_tool_call(call, submit))["status"] == "recorded"
        assert child.info["stage_report"]["summary"] == "缺少原文"
        assert (await research.awrap_tool_call(call, submit)).status == "error"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("enabled,mcp_sourced", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("name", ["web_search", "web_fetch", "research_progress", "memory_search", "memory_get"])
def test_lead_web_calls_are_denied_without_creating_approval(tmp_path, enabled, mcp_sourced, name):
    from deerflow.tools.mcp_metadata import tag_mcp_tool

    async def run():
        engine, store, control = await setup(tmp_path)
        control.config["context"]["ndt_web_search_enabled"] = enabled
        effects = []

        async def search(query: str):
            """Search public information."""
            effects.append(query)
            return {"results": []}

        tool = StructuredTool.from_function(coroutine=search, name=name)
        if mcp_sourced:
            tag_mcp_tool(tool)
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
            "name": name, "args": {"query": "IANA example domains"}, "id": "public-search"}]),
            AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control)], checkpointer=saver)
            result = await graph.ainvoke({"messages": [HumanMessage(content="Search")]},
                                        {"configurable": {"thread_id": "conversation"}})
            assert not result.get("__interrupt__") and not effects
            assert await store.list() == []
            denied = next(m for m in result["messages"] if isinstance(m, ToolMessage))
            assert denied.status == "error"
            assert json.loads(denied.content)["reason"] == "lead_orchestration_only"
            assert json.loads(denied.content)["effect_status"] == "not_started"
        await engine.dispose()

    asyncio.run(run())


def test_resumed_lead_web_grants_cannot_restore_execution_or_request_approval(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        control.config["context"]["ndt_web_search_enabled"] = True
        info = ApprovalMiddleware(control).phase_info()
        forbidden = {"web_search", "web_fetch", "research_progress"}
        info["tools"].extend(forbidden)
        info["allowed_tools"] = list(info["tools"])
        await control.persist()
        resumed = ApprovalRuntime(store, config=control.config, app_config=control.app_config, saved=copy.deepcopy(control.state))
        await resumed.initialize()
        info = ApprovalMiddleware(resumed).phase_info()
        assert not forbidden & set(info["tools"])
        assert not forbidden & set(info["allowed_tools"])
        assert "research_review" in info["tools"]
        with pytest.raises(PermissionError):
            await resumed.request(phase_id="lead", reason="scope_expansion", operation="web_search", arguments={"query": "public"}, binding={})
        assert await store.list() == []
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("name", ["web_search", "web_fetch", "research_progress"])
def test_child_keeps_native_web_tools_without_extra_approval(tmp_path, name):
    async def run():
        engine, store, control = await setup(tmp_path)
        control.config["context"]["ndt_web_search_enabled"] = True
        effects = []

        async def execute(query: str):
            """Execute an authorized child read or progress checkpoint."""
            effects.append(query)
            return {"status": "recorded"}

        tool = StructuredTool.from_function(coroutine=execute, name=name)
        child = await control.child(key="web-reader", assignment="Read public information", tools=[name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
            "name": name, "args": {"query": "public information"}, "id": "child-web"}]), AIMessage(content="done")])
        graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="Read")]}, {"configurable": child.checkpoint_config()})
        assert not result.get("__interrupt__") and effects == ["public information"]
        assert await store.list() == []
        await engine.dispose()
    asyncio.run(run())


def test_concurrent_receipt_writes_are_atomic_and_scope_bound(tmp_path):
    async def run():
        engine, store, _ = await setup(tmp_path)
        async with engine.begin() as connection:
            await connection.execute(text('PRAGMA journal_mode=WAL'))

        async def save(index):
            arguments = dict(phase_id='reader', tool_name='read_private_evidence', arguments_hash=f'hash-{index}')
            await store.record_call(f'call-{index}', state='started', **arguments)
            await store.record_call(f'call-{index}', state='completed', response={'index': index}, **arguments)

        await asyncio.gather(*(save(index) for index in range(48)))
        for index in range(48):
            receipt = await store.receipt(f'call-{index}')
            assert receipt['state'] == 'completed' and receipt['response'] == {'index': index}
        for changed in [{'arguments_hash': 'different'}, {'phase_id': 'another'}, {'tool_name': 'write_file'}]:
            args = dict(phase_id='reader', tool_name='read_private_evidence', arguments_hash='hash-0') | changed
            with pytest.raises(ApprovalConflict, match='已变化'):
                await store.record_call('call-0', state='failed', **args)
        foreign = ApprovalStore(store.sf, owner='other-owner', thread_id=store.thread_id, project_id=store.project_id, run_id=store.run_id)
        with pytest.raises(ApprovalConflict, match='已变化'):
            await foreign.record_call('call-0', phase_id='reader', tool_name='read_private_evidence', arguments_hash='hash-0', state='failed')
        assert (await store.receipt('call-0'))['state'] == 'completed'
        await engine.dispose()
    asyncio.run(run())


def test_parallel_run_snapshots_keep_revisions_and_scope(tmp_path):
    from sqlalchemy import select

    from app.ndt.models import NdtExecutionSnapshotRow

    async def run():
        engine, store, _ = await setup(tmp_path)
        async with engine.begin() as connection:
            await connection.execute(text('PRAGMA journal_mode=WAL'))
        stores = [ApprovalStore(store.sf, owner=store.owner, thread_id=f'thread-{index}', project_id='', run_id=f'run-{index}') for index in range(3)]

        async def save(progress, index):
            await progress.save(config={'index': index}, runtime={'children': {}, 'step': index})
            await progress.record_call(f'{progress.run_id}-{index}', phase_id='reader', tool_name='read_private_evidence',
                arguments_hash=f'hash-{index}', state='completed', response={'step': index})

        await asyncio.gather(*(save(progress, index) for progress in stores for index in range(12)))
        async with store.sf() as session:
            rows = (await session.scalars(select(NdtExecutionSnapshotRow).where(NdtExecutionSnapshotRow.run_id.in_([item.run_id for item in stores])))).all()
        assert len(rows) == 3 and all(row.revision == 12 for row in rows)
        foreign = ApprovalStore(store.sf, owner='other', thread_id=stores[0].thread_id, project_id='', run_id=stores[0].run_id)
        with pytest.raises(ApprovalConflict, match='范围不匹配'):
            await foreign.save(config={}, runtime={'wrong': True})
        async with store.sf() as session:
            row = await session.get(NdtExecutionSnapshotRow, stores[0].run_id)
            assert row.owner_user_id == store.owner and row.revision == 12 and 'wrong' not in row.runtime_json
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("name", [
    "search_public_knowledge", "search_private_knowledge", "read_public_evidence", "read_private_evidence",
    "search_public_standards", "search_private_standards", "read_public_standard", "read_private_standard",
])
@pytest.mark.parametrize("mcp_sourced", [False, True])
def test_knowledge_reads_do_not_pause_but_same_named_mcp_still_requires_approval(tmp_path, name, mcp_sourced):
    """Native reads proceed; an MCP tag without loader identity is denied outright."""
    from deerflow.tools.mcp_metadata import tag_mcp_tool
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []
        async def read(query: str):
            """Read authorized evidence."""
            effects.append(query)
            return {"status": "succeeded"}
        tool = StructuredTool.from_function(coroutine=read, name=name)
        if mcp_sourced:
            tag_mcp_tool(tool)
        child = await control.child(key="reader", assignment="Read", tools=[name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": name,
            "args": {"query": "evidence"}, "id": "read-once"}]), AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            result = await graph.ainvoke({"messages": [HumanMessage(content="Read")]}, {"configurable": child.checkpoint_config()})
            assert not result.get("__interrupt__")
            assert effects == ([] if mcp_sourced else ["evidence"])
            assert await store.list() == []
            if mcp_sourced:
                rejected = next(message for message in result["messages"] if isinstance(message, ToolMessage))
                assert json.loads(rejected.content)["reason"] == "mcp_identity_unavailable"
        await engine.dispose()
    asyncio.run(run())


def test_blocked_stage_returns_gaps_without_asking_to_continue_or_claiming_completion(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="blocked", assignment="报告", tools=["ndt_action"])
        child.info.update(require_stage_report=True, stage_tool_calls=1, successful_calls=1,
            acceptance={"required_tools": ["write_file"]}, stage_report={"outcome": "blocked",
                "summary": "发布成果为空，未保存报告。", "remaining": ["需用户确认发布检测结果。"]})
        middleware = ApprovalMiddleware(control, child=child)
        result = await middleware.aafter_agent({"messages": [AIMessage(content="专家结束")]}, None)
        assert result and "jump_to" not in result
        assert result["messages"][0].additional_kwargs["stage_blocked"] is True
        assert "需用户确认发布检测结果" in result["messages"][0].content
        assert "write_file" in result["messages"][0].content
        assert await store.list() == []
        assert child.info["stage_report"]["outcome"] == "blocked"
        public = ApprovalMiddleware(control)._partial_answer()
        assert "需用户确认发布检测结果" not in public and "有子任务尚未完成" in public
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("plan", [False, True], ids=["direct", "plan_node"])
def test_only_blocked_plan_nodes_can_record_structured_missing_inputs(tmp_path, plan):
    from pydantic import ValidationError

    from app.ndt.approvals import StageProgress

    missing = {"field": "sample_label", "kind": "user_input", "question": "请提供受检件标记。"}
    args = {"outcome": "blocked", "summary": "缺少识别信息。", "missing_inputs": [missing]}
    with pytest.raises(ValidationError, match="仅受阻阶段"):
        StageProgress.model_validate({**args, "outcome": "complete"})
    with pytest.raises(ValidationError, match="唯一"):
        StageProgress.model_validate({**args, "missing_inputs": [missing, missing]})

    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            assignment = "核对受检件标记"
            scope = {"task": assignment, **({"node_id": "sample"} if plan else {})}
            child = await control.child(key="worker", assignment=assignment, tools=[], review_scope=scope)
            child.info["require_stage_report"] = True
            middleware = ApprovalMiddleware(control, child=child)
            report = json.loads(await middleware.tools[0].ainvoke(args))
            if plan:
                assert report["status"] == "recorded" and report["missing_inputs"] == [missing]
                assert report["remaining"] == [missing["question"]]
                persisted = (await store.snapshot())["runtime"]["children"][child.phase_id]["stage_report"]
                assert persisted["missing_inputs"] == [missing]
            else:
                assert report["status"] == "rejected" and report["reason"] == "invalid_stage_report"
                assert "stage_report" not in child.info
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("automatic", [False, True])
def test_blocked_pure_web_handoff_does_not_request_more_execution(tmp_path, automatic):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="blocked-search", assignment="查找公开资料", tools=["web_search", "research_progress"])
        ledger = ResearchRun(control.app_config.subagents.research)
        child.batch = ledger.begin(research_id=None, binding=("owner", "thread", "", "policy"),
                                  assignment="查找公开资料", goals=("查找公开资料",), limits={"web_search": 1})
        await child.batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "搜索服务失败。", "claims": []})
        child.info.update(require_stage_report=automatic, stage_tool_calls=2,
                          successful_tools=["research_progress"], successful_calls=1)
        middleware = ApprovalMiddleware(control, child=child)
        before = await middleware.abefore_model({}, None)
        assert before["jump_to"] == "end" and "未取得可核验" in before["messages"][0].text
        response = await middleware.aafter_agent({"messages": before["messages"]}, None)
        assert response is None
        assert await store.list() == [] and not child.info.get("report_requested")
        await engine.dispose()

    asyncio.run(run())


def test_rejected_read_only_review_ends_after_restore_without_stage_approval(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            config = control.app_config.subagents.research
            ledger = ResearchRun(config)
            batch = ledger.begin(research_id=None, binding=("owner", "thread", "", "policy"),
                                 assignment="核对原文", goals=("核对原文",), limits={"web_fetch": 1})
            source = batch.source("https://example.org/source", "这是尚未通过主审的测试原文。")
            report = await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已取得来源",
                "claims": [{"goal_id": "g1", "evidence_id": source, "quote": "这是尚未通过主审的测试原文。", "statement": "仅有原文"}]})
            assert report["status"] == "recorded"
            batch.close()
            args = {"reviews": [{"research_id": batch.task.research_id, "batch": batch.task.batches, "decisions": []}]}
            first = await ledger.review_tool().ainvoke(args)
            assert first["status"] == "rejected" and not ledger.review_stalled()
            control.research = ledger
            await control.persist()
            saved = await store.snapshot()
            ledger = ResearchRun.restore(config, saved["runtime"]["research"])
            ledger.resume_clock()
            control = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
            control.research = ledger
            middleware = ResearchMiddleware(ledger, lead=True)
            loop_guard = LoopDetectionMiddleware(warn_threshold=1, hard_limit=2)
            loop_guard.execution_controller = control
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[
                {"name": "research_review", "id": "retry", "args": args}
            ])])
            graph = create_agent(model=model, tools=middleware.tools, middleware=[ApprovalMiddleware(control), middleware, loop_guard])
            result = await graph.ainvoke({"messages": [HumanMessage(content="核对原文")]})
            final = result["messages"][-1]
            assert "复核连续未取得进展" in final.text and "核对原文" in final.text
            assert final.additional_kwargs["research_delivery_gated"]
            assert ledger.review_stalled() and len(model.captured) == 1
            assert not result.get("__interrupt__") and await store.list() == []
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("implicit_web", [False, True])
def test_read_only_worker_uses_existing_time_for_handoff(tmp_path, implicit_web):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            worker = await control.child(key="time-handoff", assignment="查找公开资料", tools=["web_fetch", "research_progress"])
            ledger = ResearchRun(control.app_config.subagents.research)
            control.research = ledger
            if implicit_web:
                fetch = StructuredTool.from_function(lambda url: "不应读取网页", name="web_fetch", description="Offline fixture")
                access = LeadWebAccess([fetch], ledger, owner=store.owner, thread_id=store.thread_id,
                                       project_id=store.project_id, assignment="查找公开资料", worker=True)
                worker.batch = access._ensure_batch()
                tools, web_middleware = access.tools, access
            else:
                worker.batch = ledger.begin(research_id=None, binding=("owner", "thread", "", "policy"),
                                            assignment="查找公开资料", goals=("查找公开资料",), limits={"web_fetch": 1})
                tools, web_middleware = [worker.batch.progress_tool()], ResearchMiddleware(ledger, batch=worker.batch)
            worker.deadline = 0  # The soft checkpoint has elapsed, but the request can still submit its handoff.
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "research_progress", "id": "handoff",
                "args": {"outcome": "blocked", "summary": "未取得可核验正文。", "gaps": ["查找公开资料"]}}])])
            graph = create_agent(model=model, tools=tools, middleware=[ApprovalMiddleware(control, child=worker), web_middleware])
            result = await graph.ainvoke({"messages": [HumanMessage(content="查找公开资料")]})
            assert worker.batch.handoff_only and worker.batch.report["outcome"] == "blocked"
            assert model.bound_names == ["research_progress"]
            assert worker.info["stage"] == 1 and worker.info["stage_tool_calls"] == 0
            assert not result.get("__interrupt__") and await store.list() == []
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_empty_standard_search_loop_hands_off_without_approval(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            operation = "search_public_standards"
            worker = await control.child(key="native-standard", assignment="核对标准条款", tools=[operation])
            searches = []

            async def search(search_request: dict):
                searches.append(search_request)
                return {"results": [], "count": 0, "status": "insufficient_evidence"}

            tool = StructuredTool.from_function(coroutine=search, name=operation, description="Offline standards search")
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
                "name": operation, "id": f"search-{index}", "args": {"search_request": {"query": "目标标准"}}
            }]) for index in range(2)])
            guard = LoopDetectionMiddleware(warn_threshold=1, hard_limit=2)
            guard.execution_controller = worker
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=worker), guard])
            result = await graph.ainvoke({"messages": [HumanMessage(content="核对标准条款")]})
            assert len(searches) == 1 and worker.info["stage_report"]["outcome"] == "blocked"
            assert result["messages"][-1].additional_kwargs["stage_blocked"]
            assert not result.get("__interrupt__") and await store.list() == []
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("plan", [False, True], ids=["standalone_draft", "plan_node_gap"])
def test_temporary_worker_returns_actual_stage_delivery(tmp_path, monkeypatch, plan):
    import sys
    from importlib import import_module

    from pydantic import ValidationError
    from test_lead_agent_model_resolution import _make_model

    from app.ndt import agent, experts
    from app.ndt.approvals import CompleteDocumentStageProgress, plan_node_acceptance
    from deerflow.config.runtime_paths import project_root

    body = "内部通知\n\n| 事项 | 说明 |\n| --- | --- |\n| 时间 | 待确认 |"
    summary = "已完成内部通知正文。"
    fields = {"outcome": "complete", "summary": summary, "remaining": []}
    with pytest.raises(ValidationError, match="实际正文"):
        CompleteDocumentStageProgress.model_validate({**fields, "document_body": ""})
    missing = {"field": "contact_name", "question": "请提供本次通知的联系人。", "kind": "user_input"}
    if plan:
        fields = {"outcome": "blocked", "summary": "缺少必要的联系人信息。", "missing_inputs": [missing]}
        task = "核对本次内部通知的联系人。"
    else:
        fields["document_body"] = body
        task = "请起草内部通知，时间待确认。仅给正文。"

    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
                "id": "worker-stage", "name": "stage_progress", "args": fields}])])
            monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
            executor = import_module("deerflow.subagents.executor")
            for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
                monkeypatch.setattr(experts, name, getattr(executor, name))
            monkeypatch.setattr(executor, "create_chat_model", lambda **_: model)
            control.app_config.models = [_make_model("test", supports_thinking=False)]
            delegate = experts.make_delegate(None, prompts=experts.load_expert_prompts(project_root() / "configs/ndt.experts.yaml"),
                app_config=control.app_config, model_name="test", middleware=agent.NdtScopeMiddleware,
                owner=store.owner, thread_id=store.thread_id, approval_runtime=control)
            contract = {"required_tools": [], "required_operations": [],
                "review_scope": {"task": task, "node_id": "notice", "user_goal_ids": ["g1"]}} if plan else None
            token = plan_node_acceptance.set(contract)
            try:
                result = await delegate("temporary", task, role="内部文稿起草员")
            finally:
                plan_node_acceptance.reset(token)
            assert result["execution_status"] == "completed"
            if plan:
                assert result["stage_outcome"] == "blocked"
                assert result["plan_missing_inputs"] == [missing]
                assert result["stage_remaining"] == [missing["question"]]
            else:
                assert result["answer"] == result["document_body"] == body
                assert "plan_missing_inputs" not in result
            assert next(iter(control.state["children"].values()))["stage_report"]["summary"] == fields["summary"]
            assert await store.list() == []
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["model", "tools", "time", "queued_tools"])
@pytest.mark.parametrize("outcome", ["complete", "blocked", "partial"])
def test_stage_boundary_hands_off_before_requesting_more_execution(tmp_path, boundary, outcome):
    async def run():
        engine, store, control = await setup(tmp_path)
        control.app_config.subagents.approvals.max_model_calls_per_phase = 2
        control.app_config.subagents.approvals.max_tool_calls_per_phase = 1
        calls = []
        child = await control.child(key="reader", assignment="Explain available evidence and missing inputs", tools=["read_file"])
        child.info["require_stage_report"] = True

        async def read(path: str):
            """Read a local source."""
            calls.append(path)
            if boundary == "time":
                child.deadline = 0
            return {"status": "ok", "content": "source reviewed"}

        if boundary != "model":
            control.app_config.subagents.approvals.max_model_calls_per_phase = 5
        if boundary in {"model", "time"}:
            control.app_config.subagents.approvals.max_tool_calls_per_phase = 5
        tools = [StructuredTool.from_function(coroutine=read, name="read_file")]
        reads = [{"name": "read_file", "args": {"path": "source"}, "id": "read-source"}]
        if boundary == "queued_tools":
            reads.append({"name": "read_file", "args": {"path": "extra"}, "id": "read-extra"})
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=reads), AIMessage(content="", tool_calls=[{
            "name": "stage_progress", "id": "handoff", "args": {"outcome": outcome,
                "summary": "已交接现有结论及资料限制。", "remaining": ["需用户提供工程事实。"] if outcome == "blocked" else ["尚需核验原任务要求的另一份原文。"] if outcome == "partial" else []}}])])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            graph = create_agent(model=model, tools=tools, middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            result = await graph.ainvoke({"messages": [HumanMessage(content="Explain available evidence and missing inputs")]},
                                        {"configurable": child.checkpoint_config()})
            tool_boundary = boundary in {"tools", "queued_tools"}
            awaiting_user = outcome == "partial"
            assert bool(result.get("__interrupt__")) is awaiting_user
            assert len(calls) == 1
            assert model.bound_names == ["stage_progress"]
            assert child.info["stage_report"]["outcome"] == outcome
            assert child.info["model_calls"] == 2
            rows = await store.list()
            if tool_boundary and outcome == "blocked":
                assert child.info["budget_handoff"] == {"limits": {"phase_tool_calls": 1},
                                                        "remaining": child.info["stage_report"]["remaining"]}
            if awaiting_user:
                assert len(rows) == 1
                assert "尚需核验原任务要求的另一份原文" in rows[0]["proposal"]["summary"]
            else:
                assert rows == []
        await engine.dispose()
    asyncio.run(run())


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
        restored.lead_model = approval_reviewer()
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


def test_real_parent_child_empty_search_hands_back_without_approval(ndt, tmp_path, monkeypatch):
    from test_ndt_orchestration import config as app_config
    from test_ndt_review_20260917 import real_delegate

    from app.ndt import agent
    from deerflow.config.agents_config import AgentConfig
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
        control = ApprovalRuntime(store, config={"context": {"thread_id": "search-parent", "project_id": "", "ndt_web_search_enabled": True}}, app_config=cfg)
        await control.initialize()
        from test_ndt_orchestrator_graph import route_request

        parent = CaptureModel(responses=[
            route_request("查询000831", "public_source"),
            AIMessage(content="", tool_calls=[{
                "name": "ndt_action", "id": "delegate",
                "args": {"action": {"operation": "delegate_temporary", "role": "researcher", "task": "查询000831", "tools": ["web_search"]}},
            }]),
            AIMessage(content="未取得可核验来源。"),
        ])
        monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
        monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: parent)
        monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kwargs: CaptureModel(responses=[AIMessage(content="offline summary")]))
        monkeypatch.setattr(agent, "load_agent_config", lambda *args, **kwargs: AgentConfig(name="ndt"))
        monkeypatch.setattr(agent, "external_tools", lambda _: [tool])
        monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: worker)
        graph = agent.make_ndt_agent({"context": {"thread_id": "search-parent", "project_id": "", "ndt_web_search_enabled": True, "__ndt_approval_runtime": control}}, app_config=cfg)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "parent.db")) as saver:
            graph.checkpointer = saver
            run_config = {"configurable": {"thread_id": "search-parent"}, "recursion_limit": 512}
            result = await graph.ainvoke({"messages": [HumanMessage(content="查询000831")]}, run_config)
            assert not result.get("__interrupt__") and searches == ["000831"]
            assert not control.approvals
            child = next(iter(control.state["children"].values()))
            assert child["returned_to_lead"]
            assert "no_results" in control.state["lead_feedback"][child["returned_to_lead"]]["feedback"]
            assert control.research.reserved == {"web_search": 0, "web_fetch": 0}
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
                assert not result.get("__interrupt__") and not control.pending()
                saved = (await store.snapshot())["runtime"]
                assert saved["lead_feedback"][row["approval_id"]]["feedback"] == "只整理资料"
                assert "只整理资料" not in str(saved["children"][child.phase_id])
                assert all("只整理资料" not in str(sent) for sent in model.captured)
            else:
                assert not result.get("__interrupt__") and control.state["stopped"]
        await engine.dispose()
    asyncio.run(run())


def test_owner_project_and_unknown_effect_boundary(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="publisher", assignment="核验发布状态", tools=["result_publish"])
        call = {"name": "result_publish", "args": {"target": "A"}}
        row = await control.request(child.phase_id, reason="unknown_result", operation=call["name"], arguments=call["args"], binding=await child.binding(call))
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
    from test_ndt_execution_plan import accepted_delivery

    from app.ndt.planning import execute_plan
    from app.ndt.tools import PlanNode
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
    from test_ndt_auto_delegation import declaration, record_handoffs

    from app.ndt.agent import FormalDraftDelegationMiddleware
    from deerflow.subagents.executor import _tool_result_succeeded

    async def run():
        from deerflow.config.subagents_config import ResearchBudgetConfig
        research = ResearchRun(ResearchBudgetConfig())
        batch = research.begin(research_id=None, binding=("owner", "thread"), goals=["000831 今日开盘"],
                               assignment="核对开盘信息", limits={"web_fetch": 1})
        url = "https://example.test/000831"
        quote = "历史开盘记录"
        source = batch.source(url, quote)
        batch.task.report = {"outcome": "ready_for_review"}
        batch.task.review = {"status": "model_reviewed", "batch": 1, "decisions": [{"goal_id": "g1", "verdict": "supported",
            "url": url, "statement": quote, "quote": quote, "evidence_id": source}]}
        batch.close()
        answer = "历史回放已核验的 000831 开盘信息保留。[来源](https://example.test/000831)"
        middleware = FormalDraftDelegationMiddleware(research)
        messages = [
            HumanMessage(content="查询000831今日开盘信息"),
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "stock", "args": {"action": {
                "operation": "delegate_temporary", "role": "市场信息核验员", "task": "查询000831今日开盘信息"}}}]),
            ToolMessage(content=json.dumps({"state": "failed", "data": {
                "execution_status": "failed", "research": {"research_id": batch.task.research_id, "batch": 1},
                "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "execution_status": "failed", "actions": []},
            }}), tool_call_id="stock", name="ndt_action"),
        ]
        await record_handoffs(middleware, messages)
        graph = create_agent(model=CaptureModel(responses=[declaration("professional", answer, "stock")]),
            middleware=[middleware], tools=[])
        result = await graph.ainvoke({"messages": messages})
        assert result["messages"][-1].content == answer
        assert result["messages"][-1].additional_kwargs["ndt_delivery"]["source_call_ids"] == ["stock"]
        assert _tool_result_succeeded(ToolMessage(content='{"status":"recorded"}', tool_call_id="progress", name="research_progress"))
    asyncio.run(run())


def test_startup_only_resumes_persisted_decisions(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from app.gateway import approval_service
    from deerflow.runtime.runs.manager import RunManager, RunRecord
    from deerflow.runtime.runs.schemas import DisconnectMode, RunStatus
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="reader", assignment="继续原任务", tools=[])
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        manager = RunManager()
        record = RunRecord(store.run_id, store.thread_id, "ndt", RunStatus.error, DisconnectMode.continue_, user_id=store.owner)
        manager._runs[record.run_id] = record
        app = SimpleNamespace(state=SimpleNamespace(run_manager=manager))
        thread_store = SimpleNamespace(update_status=AsyncMock())
        monkeypatch.setattr(approval_service, "get_session_factory", lambda: store.sf)
        monkeypatch.setattr(approval_service, "get_run_context", lambda _: SimpleNamespace(thread_store=thread_store))
        monkeypatch.setattr("app.gateway.deps.get_local_provider", lambda: SimpleNamespace(get_user=AsyncMock(return_value=require_current_user())))
        continuation = AsyncMock()
        monkeypatch.setattr(approval_service, "resume_authorized", continuation)
        await approval_service.recover_decided_approvals(app)
        assert record.status == RunStatus.waiting_approval and continuation.await_count == 0
        await store.decide(row["approval_id"], revision=1, option_id="stop", idempotency_key="decision-before-restart")
        await approval_service.recover_decided_approvals(app)
        assert continuation.await_count == 0
        assert record.status == RunStatus.interrupted and record.abort_event.is_set()
        snapshot = await store.snapshot()
        assert snapshot["state"] == "interrupted" and snapshot["runtime"]["stopped"] is True
        thread_store.update_status.assert_awaited_once_with(store.thread_id, "interrupted", user_id=store.owner)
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
    from unittest.mock import AsyncMock

    from app.gateway.approval_service import validate_pending_proposal
    from deerflow.runtime.runs.manager import RunRecord
    from deerflow.runtime.runs.schemas import DisconnectMode, RunStatus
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
        monkeypatch.setattr("app.gateway.deps.get_local_provider", lambda: SimpleNamespace(get_user=AsyncMock(return_value=require_current_user())))
        record = RunRecord(store.run_id, store.thread_id, "ndt", RunStatus.waiting_approval, DisconnectMode.continue_, user_id=store.owner)
        results = await asyncio.gather(*[validate_pending_proposal(record, store, fresh["approval_id"], SimpleNamespace(app_config=cfg)) for _ in range(2)], return_exceptions=True)
        assert all(isinstance(item, ApprovalConflict) for item in results)
        rows = await store.list()
        assert len([item for item in rows if item["state"] == "pending"]) == 1
        assert (await store.get(fresh["approval_id"]))["state"] == "stale"
        await engine.dispose()
    asyncio.run(run())



@pytest.mark.parametrize("found", [True, False])
def test_historical_lead_lookup_cannot_deliver_without_a_reviewed_worker_at_phase_limit(ndt, monkeypatch, found):
    from app.ndt.agent import FormalDraftDelegationMiddleware
    from app.ndt.roles import PUBLIC_STANDARDS_LOOKUP

    answer = "JGJ/T 23-2011 第 4.1.4 条，PDF 第 16 页，效力待核验。"
    request_scopes = []

    def search(owner, scope, request):
        request_scopes.append((owner, scope, request.query))
        assert request.statuses == ["current", "unknown"]
        hits = [{
            "reference": {"scope": "public", "generation": "generation", "clause_id": "clause"},
            "current_status": {"status": "unknown"},
            "content": "测区布置原文",
        }] if found else []
        return {"results": hits}

    monkeypatch.setattr("app.ndt.tools.standard_search", search)

    async def run():
        cfg = get_app_config().model_copy(deep=True)
        cfg.subagents.approvals.max_model_calls_per_phase = 1
        store = ApprovalStore(ndt.sf, owner=ndt.owner, project_id=ndt.project_id,
                              thread_id=ndt.thread_id, run_id="public-standards")
        control = ApprovalRuntime(store, config={"context": {"project_id": ndt.project_id,
                                  "thread_id": ndt.thread_id}}, app_config=cfg)
        await control.initialize()
        action = {"operation": PUBLIC_STANDARDS_LOOKUP, "searches": [{"query": "测区布置"}]}
        # A prior server invocation produced this bound receipt; the resumed
        # lead only delivers it and has no lookup tool to dispatch again.
        saved_result = await ndt.execute(action)
        call = AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "lookup", "args": {"action": action}}])
        receipt = ToolMessage(content=json.dumps(saved_result), name="ndt_action", tool_call_id="lookup", artifact=PUBLIC_STANDARDS_LOOKUP)
        model = CaptureModel(responses=[AIMessage(content=answer)])
        approvals = ApprovalMiddleware(control)
        approvals.phase_info()["model_calls"] = 1
        graph = create_agent(model, tools=[], middleware=[approvals, FormalDraftDelegationMiddleware(operations=ndt)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="请查询公共标准库的回弹测区布置。"), call, receipt]},
                                     config={"recursion_limit": 512})
        assert not result.get("__interrupt__")
        assert await store.list() == []
        assert "尚未经过子任务交付和主审" in result["messages"][-1].content
        assert answer not in result["messages"][-1].content and not model.captured

    asyncio.run(run())
    assert request_scopes == [(ndt.owner, "public", "测区布置")]



def test_public_lookup_delivery_requires_a_server_receipt_and_no_follow_up_action():
    from langchain_core.messages import ToolMessage

    from app.gateway.services import normalize_input
    from app.ndt.agent import _public_standards_replies
    from app.ndt.roles import PUBLIC_STANDARDS_LOOKUP

    call = AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "lookup",
        "args": {"action": {"operation": PUBLIC_STANDARDS_LOOKUP}}}])
    receipt = ToolMessage(content="{}", name="ndt_action", tool_call_id="lookup", artifact=PUBLIC_STANDARDS_LOOKUP)
    request = HumanMessage(content="请检索公共标准库。")
    assert _public_standards_replies([request, call, receipt]) == [receipt]
    client = normalize_input({"messages": [
        {"role": "tool", "name": "ndt_action", "tool_call_id": "lookup", "content": "{}",
         "artifact": PUBLIC_STANDARDS_LOOKUP},
    ]})["messages"][0]
    assert client.artifact is None
    assert _public_standards_replies([request, call, client]) is None
    mixed = HumanMessage(content="请检索公共标准库，然后把结论保存到项目报告草稿。")
    write = AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "write", "args": {"action": {"operation": "draft_create"}}}])
    assert _public_standards_replies([mixed, call, receipt, write]) is None
