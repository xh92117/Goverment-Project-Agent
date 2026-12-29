import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.ndt.approval_store import ApprovalConflict
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input, public_approval
from deerflow.runtime.serialization import public_event_record, serialize_channel_values
from test_ndt_phase_approvals import approval_review, setup
from test_ndt_review_20260917 import CaptureModel


@pytest.mark.asyncio
async def test_lead_reviews_original_assignment_and_bound_effect_without_worker_text(tmp_path):
    engine, store, control = await setup(tmp_path)
    try:
        scope = {"node_id": "write", "task": "保存本轮草稿", "user_goal_ids": ["draft"]}
        child = await control.child(key="write", assignment="保存本轮草稿\n私有上游原文", review_scope=scope, tools=["write_note"])
        call = {"name": "write_note", "args": {"filename": "result.md", "content": "未审草稿正文"}}
        binding = await child.binding(call)
        row = await control.request(child.phase_id, reason="major_operation", operation=call["name"],
            binding=binding, arguments=call["args"], summary="子智能体原话", preview="未审草稿正文")
        review_input = json.loads(control.lead_model.captured[0][-1].content)
        assert review_input["lead_assignment"] == scope and binding["assignment_sha256"]
        assert review_input["parameters"]["filename"] == "result.md"
        public = public_approval(row)
        assert "主智能体已核对" in public["summary"] and binding["resources"]["filename"] in public["preview"]
        assert all(value not in str((review_input, public)) for value in ("私有上游原文", "未审草稿正文", "子智能体原话"))
        row["proposal"].pop("lead_review")
        legacy = public_approval(row)
        assert {option["id"] for option in legacy["options"]} == {"adjust", "stop"}
        assert not legacy["preview"] and "子智能体原话" not in str(legacy)
        assert len(await store.list()) == 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize("reason", ["revoked", "phase_limit", "input_limit", "run_limit", "returned"])
@pytest.mark.asyncio
async def test_no_approval_when_review_cannot_run_or_the_lead_returns_work(tmp_path, reason):
    from app.ndt.research import ResearchRun

    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="reader", assignment="按范围核对记录", tools=[])
        if reason == "revoked":
            control.review_operations = SimpleNamespace(revalidate_evidence=AsyncMock(side_effect=PermissionError("revoked")))
        elif reason == "phase_limit":
            ApprovalMiddleware(control).phase_info()["model_calls"] = control.app_config.subagents.approvals.max_model_calls_per_phase
        elif reason == "input_limit":
            control.state["user_request"] = "A" * (control.app_config.memory.engineering.max_input_tokens * 10)
        elif reason == "run_limit":
            control.research = ResearchRun(control.app_config.subagents.research)
            while control.research.reserve_model_attempt(lead=True) is not None:
                pass
        else:
            control.lead_model = CaptureModel(responses=[approval_review("return_to_lead")])
        middleware = ApprovalMiddleware(control, child=child)
        if reason == "run_limit":
            assert await middleware._stage_proposal("no_result") is None
        else:
            with pytest.raises((ApprovalConflict, PermissionError, RuntimeError)):
                await middleware._stage_proposal("no_result")
        assert not await store.list() and child.info["returned_to_lead"]
        assert len(control.lead_model.captured) == (1 if reason == "returned" else 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_adjustment_restarts_at_the_lead_and_only_a_new_dispatch_reaches_the_worker(tmp_path):
    engine, store, control = await setup(tmp_path)
    def dispatch_call(identity, task):
        return AIMessage(content="", tool_calls=[{"name": "ndt_action",
            "args": {"action": {"operation": "delegate_temporary", "task": task}}, "id": identity}])

    lead = CaptureModel(responses=[dispatch_call("first", "保存"), approval_review(),
        dispatch_call("reassigned", "仅读取"), AIMessage(content="已复核读取结果。")])
    control.lead_model = lead
    effects = []
    scopes = []

    async def dispatch(action: dict):
        task = action["task"]
        worker = await control.child(key=task, assignment=task, tools=["save"] if task == "保存" else ["read"])
        if worker.info.get("returned_to_lead"):
            return await worker.withdrawn_result("temporary", "worker")
        scopes.append(task)
        if task == "保存":
            call = {"name": "save", "args": {"content": "未审草稿"}}
            row = await control.request(worker.phase_id, operation="save", reason="major_operation",
                binding=await worker.binding(call), arguments=call["args"])
            if await control.resolve(row) != "once":
                return "原委派结束"
        effects.append(task)
        return "已完成"

    tool = StructuredTool.from_function(coroutine=dispatch, name="ndt_action", description="Delegate an assignment")
    config = {"configurable": {"thread_id": "lead"}}
    try:
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "supervisor.db")) as saver:
            # The tool represents the lead's orchestration control.
            graph = create_agent(lead, tools=[tool], middleware=[ApprovalMiddleware(control)], checkpointer=saver)
            paused = await graph.ainvoke({"messages": [HumanMessage(content="按范围处理")]}, config)
            assert paused.get("__interrupt__") and effects == []
            row = control.pending()[0]
            await store.decide(row["approval_id"], revision=row["revision"], option_id="adjust",
                instruction="不要写入，只需检查", idempotency_key="adjust")
            saved = await store.snapshot()
        control = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        control.lead_model = lead
        await control.initialize()
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "supervisor.db")) as saver:
            graph = create_agent(lead, tools=[tool], middleware=[ApprovalMiddleware(control)], checkpointer=saver)
            result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
        assert not result.get("__interrupt__") and result["messages"][-1].content == "已复核读取结果。"
        assert scopes == ["保存", "仅读取"] and effects == ["仅读取"]
        assert any(any(m.name == "lead_replan" and "不要写入，只需检查" in str(m.content) for m in sent) for sent in lead.captured)
        assert "不要写入，只需检查" not in str(control.state["children"])
        assert len(await store.list()) == 1
    finally:
        await engine.dispose()


def test_legacy_journal_and_checkpoint_project_child_handoffs_at_the_read_boundary():
    handoff = {"type": "tool", "name": "ndt_action", "tool_call_id": "call", "content": json.dumps({
        "state": "succeeded", "data": {"answer": "private-child-text", "delegation_receipt": {"note": "private-error"}}})}
    checkpoint = serialize_channel_values({"messages": [handoff]})
    journal = public_event_record({"category": "message", "content": handoff})
    legacy_worker = public_event_record({"category": "message", "content": "private-reasoning",
        "metadata": {"caller": "subagent:ndt-specialist"}})
    assert "succeeded" in str(checkpoint) and "succeeded" in str(journal)
    assert "private-" not in str((checkpoint, journal, legacy_worker))


def test_history_uses_the_run_owner_to_project_legacy_temporary_workers_across_all_routes():
    from fastapi.testclient import TestClient
    from _router_auth_helpers import make_authed_test_app
    from app.gateway.routers import runs, thread_runs

    app = make_authed_test_app()
    app.include_router(runs.router)
    app.include_router(thread_runs.router)
    records = {agent: SimpleNamespace(assistant_id=agent, thread_id="mixed") for agent in ("ndt", "other")}
    rows = {name: {"run_id": name, "seq": i + 1, "category": "message", "event_type": "llm.ai.response",
        "content": {"type": "ai", "content": name + "-worker-text"}, "metadata": {"caller": "subagent:temporary"}}
        for i, name in enumerate(records)}
    app.state.run_manager = SimpleNamespace(get=AsyncMock(side_effect=lambda rid, **_: records[rid]))
    app.state.run_store = SimpleNamespace(get=AsyncMock(side_effect=lambda rid, **_: vars(records[rid])))
    app.state.run_event_store = SimpleNamespace(
        list_messages=AsyncMock(return_value=list(rows.values())),
        list_messages_by_run=AsyncMock(side_effect=lambda tid, rid, **_: [rows[rid]]),
        list_events=AsyncMock(side_effect=lambda tid, rid, **_: [rows[rid]]))
    with TestClient(app) as client:
        whole = client.get("/api/threads/mixed/messages")
        assert whole.status_code == 200 and "ndt-worker-text" not in whole.text and "other-worker-text" in whole.text
        for template in ("/api/threads/mixed/runs/{}/messages", "/api/threads/mixed/runs/{}/events", "/api/runs/{}/messages"):
            hidden, preserved = (client.get(template.format(rid)) for rid in records)
            assert hidden.status_code == 200 and "ndt-worker-text" not in hidden.text
            assert preserved.status_code == 200 and "other-worker-text" in preserved.text
