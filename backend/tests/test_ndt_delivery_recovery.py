"""Failed final responses resume an existing checkpoint, never its tool effects."""
import asyncio
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel

from app.ndt.approval_store import ApprovalConflict
from app.ndt.approvals import ApprovalRuntime, DeliveryOnlyMiddleware
from deerflow.runtime.runs.manager import RunManager, RunStatus


class FailFinalModel(CaptureModel):
    def _generate(self, messages, *args, **kwargs):
        if self.captured:
            raise RuntimeError("synthetic final response failure")
        return super()._generate(messages, *args, **kwargs)


def test_saved_delivery_survives_restart_without_repeating_write(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []

        async def save_report():
            """Persist the candidate report once."""
            effects.append("report-v1")
            (tmp_path / "candidate.txt").write_text("candidate-v1", encoding="utf-8")
            control.state["children"]["same-child"] = {"status": "completed", "response": {"answer": "candidate-v1"}}
            return "saved report-v1"

        tool = StructuredTool.from_function(coroutine=save_report)
        model = FailFinalModel(responses=[AIMessage(content="", tool_calls=[{"name": tool.name, "args": {}, "id": "same-call"}])])
        config = {"configurable": {"thread_id": "conversation"}}
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = create_agent(model, tools=[tool], checkpointer=saver)
            initial = await control.prepare_input(graph, config, {"messages": [HumanMessage(content="report")]})
            with pytest.raises(RuntimeError, match="synthetic"):
                await graph.ainvoke(initial, config)
            await control.settle("error")
        saved = await store.snapshot()
        assert saved["runtime"]["delivery_checkpoint"]
        restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        restored.state["delivery_only"] = True
        final = CaptureModel(responses=[AIMessage(content="已保存候选报告，尚待审核。")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = create_agent(final, tools=[tool], middleware=[DeliveryOnlyMiddleware()], checkpointer=saver)
            result = await graph.ainvoke(await restored.prepare_input(graph, config, None), config)
            assert result["messages"][-1].content == "已保存候选报告，尚待审核。"
            assert final.bound_names == []
            await restored.settle("success")
        assert effects == ["report-v1"]
        assert (tmp_path / "candidate.txt").read_text(encoding="utf-8") == "candidate-v1"
        assert "delivery_checkpoint" not in (await store.snapshot())["runtime"]
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("blocker", ["unknown", "cleanup", "stopped", "unfinished"])
def test_uncertain_or_unfinished_work_cannot_offer_delivery_resume(tmp_path, blocker):
    async def run():
        engine, store, control = await setup(tmp_path)
        control.state["children"]["child"] = {"status": "completed", "response": {"answer": "partial"}}
        if blocker == "cleanup":
            control.state["children"]["child"]["cleanup_incomplete"] = True
        elif blocker == "stopped":
            control.state["stopped"] = True
        elif blocker == "unfinished":
            control.state["children"]["child"]["status"] = "failed"
        else:
            await store.record_call("unknown-call", phase_id="child", tool_name="write", arguments_hash="hash", state="unknown")
        class Graph:
            async def aget_state(self, config):
                return SimpleNamespace(next=("model",), tasks=[SimpleNamespace(error="failed", interrupts=())],
                                       config={"configurable": {"checkpoint_id": "checkpoint"}})
        await control.prepare_input(Graph(), {}, {})
        await control.settle("error")
        assert "delivery_checkpoint" not in (await store.snapshot())["runtime"]
        await engine.dispose()
    asyncio.run(run())


def test_changed_checkpoint_cannot_become_a_new_recovery_marker(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        control.state.update(delivery_only=True, delivery_checkpoint="original")
        control.state["children"]["child"] = {"status": "completed", "response": {"answer": "old"}}
        class Graph:
            async def aget_state(self, config):
                return SimpleNamespace(next=("model",), tasks=[SimpleNamespace(error="failure", interrupts=())],
                                       config={"configurable": {"checkpoint_id": "newer"}})
        with pytest.raises(ApprovalConflict):
            await control.prepare_input(Graph(), {}, None)
        await control.settle("error")
        assert "delivery_checkpoint" not in (await store.snapshot())["runtime"]
        await engine.dispose()
    asyncio.run(run())


def test_delivery_guard_rejects_unexpected_tool_output():
    async def run():
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "save", "args": {}, "id": "new"}])])
        graph = create_agent(model, tools=[], middleware=[DeliveryOnlyMiddleware()])
        with pytest.raises(ApprovalConflict):
            await graph.ainvoke({"messages": [HumanMessage(content="resume")]})
    asyncio.run(run())


def test_failed_run_claim_is_single_and_rejects_newer_run():
    async def run():
        manager = RunManager()
        record = await manager.create("thread", assistant_id="ndt", user_id="owner")
        await manager.set_status(record.run_id, RunStatus.error)
        claims = await asyncio.gather(*(manager.claim_resume(record, expected_status=RunStatus.error) for _ in range(2)))
        assert claims == [True, False]
        await manager.set_status(record.run_id, RunStatus.error)
        await manager.create("thread", assistant_id="ndt", user_id="owner")
        assert not await manager.claim_resume(record, expected_status=RunStatus.error)
    asyncio.run(run())


def test_resume_route_checks_run_owner_thread_and_hides_cross_scope(monkeypatch):
    from unittest.mock import AsyncMock
    from _router_auth_helpers import make_authed_test_app, _make_stub_user
    from fastapi.testclient import TestClient
    from app.gateway import approval_service
    from app.gateway.routers import thread_runs

    user = _make_stub_user()
    manager = RunManager()
    owned = asyncio.run(manager.create("thread", assistant_id="ndt", user_id=str(user.id)))
    other = asyncio.run(manager.create("thread", assistant_id="ndt", user_id="different-owner"))
    app = make_authed_test_app(user_factory=lambda: user)
    app.state.run_manager = manager
    app.include_router(thread_runs.router)
    monkeypatch.setattr(thread_runs, "get_current_user", AsyncMock(return_value=str(user.id)))
    resume = AsyncMock(return_value={"status": "pending", "cursor": "cursor"})
    monkeypatch.setattr(approval_service, "scoped_store", AsyncMock(return_value=object()))
    monkeypatch.setattr(approval_service, "resume_delivery", resume)
    with TestClient(app) as client:
        assert client.post(f"/api/threads/thread/runs/{other.run_id}/resume-delivery").status_code == 404
        assert client.post(f"/api/threads/other-thread/runs/{owned.run_id}/resume-delivery").status_code == 404
        assert resume.await_count == 0
        assert client.post(f"/api/threads/thread/runs/{owned.run_id}/resume-delivery").json() == {"status": "pending", "cursor": "cursor"}
        assert resume.await_count == 1
        monkeypatch.setattr(thread_runs, "get_current_user", AsyncMock(return_value=None))
        assert client.post(f"/api/threads/thread/runs/{owned.run_id}/resume-delivery").status_code == 401
        assert resume.await_count == 1


def test_resume_service_keeps_run_ledger_and_never_accepts_new_graph_input(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from app.gateway import approval_service, services
    from app.ndt.approvals import policy_digest
    from app.ndt.research import ResearchRun
    from deerflow.runtime.runs.worker import RunContext
    from deerflow.runtime.runs.manager import RunRecord
    from deerflow.runtime.runs.schemas import DisconnectMode

    async def run():
        engine, store, control = await setup(tmp_path)
        research = ResearchRun(control.app_config.subagents.research)
        research.model_calls = 7
        control.state.update(delivery_checkpoint="same-checkpoint", delivery_policy=policy_digest(control.app_config),
                             research=research.export_state(), journal={"synthetic_marker": "same-journal"})
        await control._persist("error")
        manager = RunManager()
        record = RunRecord(store.run_id, store.thread_id, "ndt", RunStatus.error, DisconnectMode.continue_, user_id=store.owner)
        manager._runs[record.run_id] = record
        saver = SimpleNamespace(aget_tuple=AsyncMock(return_value=SimpleNamespace(config={"configurable": {"checkpoint_id": "same-checkpoint"}})))
        ctx = RunContext(checkpointer=saver, store=None, thread_store=SimpleNamespace(get=AsyncMock(return_value={})), app_config=control.app_config)
        bridge = SimpleNamespace(begin_segment=AsyncMock(return_value="same-run-new-segment"))
        worker = AsyncMock()
        monkeypatch.setattr(approval_service, "get_run_context", lambda _: ctx)
        monkeypatch.setattr(approval_service, "get_run_manager", lambda _: manager)
        monkeypatch.setattr(approval_service, "get_stream_bridge", lambda _: bridge)
        monkeypatch.setattr(approval_service, "run_agent", worker)
        monkeypatch.setattr(services, "validate_ndt_run", AsyncMock())
        monkeypatch.setattr(services, "resolve_agent_factory", lambda *a, **k: object())
        result = await approval_service.resume_delivery(record, object(), store)
        await record.task
        assert result == {"status": "pending", "cursor": "same-run-new-segment"}
        assert worker.await_count == 1
        assert worker.call_args.args[2] is record
        assert worker.call_args.kwargs["graph_input"] is None
        restored = worker.call_args.kwargs["ctx"].execution_controller
        assert restored.state["delivery_only"] is True
        assert restored.state["research"]["model_calls"] == 7
        assert restored.journal_state == {"synthetic_marker": "same-journal"}
        await approval_service.resume_delivery(record, object(), store)
        assert worker.await_count == 1
        await engine.dispose()
    asyncio.run(run())


def test_delivery_recovery_requires_completed_owned_plans(tmp_path):
    from app.ndt.models import NdtExecutionPlanRow
    async def run():
        engine, store, _ = await setup(tmp_path)
        async with store.sf() as session:
            plan = NdtExecutionPlanRow(plan_id="plan", owner_user_id=store.owner, project_id=store.project_id,
                thread_id=store.thread_id, status="review_required", definition_json={})
            session.add(plan)
            await session.commit()
            assert not await store.delivery_calls_settled(["plan"])
            plan.status = "completed"
            await session.commit()
            assert await store.delivery_calls_settled(["plan"])
            assert not await store.delivery_calls_settled(["missing"])
        await engine.dispose()
    asyncio.run(run())
