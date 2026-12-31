"""Failed final responses resume an existing checkpoint, never its tool effects."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_ndt_auto_delegation import declaration
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel


@pytest.fixture(autouse=True)
def current_identity_provider(monkeypatch):
    """Recovery fixtures expose their authenticated user through the live reader."""
    from app.gateway import deps
    from deerflow.runtime.user_context import require_current_user

    async def get_user(owner):
        user = require_current_user()
        return user if str(user.id) == owner else None

    monkeypatch.setattr(deps, "get_local_provider", lambda: SimpleNamespace(get_user=get_user))

from app.ndt.agent import FormalDraftDelegationMiddleware, HandoffContextMiddleware
from app.ndt.approval_store import ApprovalConflict
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, DeliveryOnlyMiddleware
from app.ndt.kb.handoff import KnowledgeHandoffStore, KnowledgeReviewMiddleware
from app.ndt.research import ResearchMiddleware, ResearchRun
from deerflow.runtime.runs.manager import RunManager, RunStatus
from deerflow.runtime.runs.worker import FinalResponseError


@pytest.mark.asyncio
async def test_loop_checkpoint_ends_graph_before_tools_and_delivers_diagnostic(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from test_ndt_final_delivery import execute
    from test_ndt_orchestrator_graph import build, route_request
    from test_ndt_task_contract import controller

    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
    from deerflow.agents.middlewares.token_usage_middleware import TokenUsageMiddleware

    question = "整理一句会议纪要"
    engine, _, control, human = await controller(tmp_path, question)
    try:
        checkpoint = ApprovalMiddleware(control)
        blocked = AsyncMock(return_value="return_to_lead")
        monkeypatch.setattr(checkpoint, "_stage_request", blocked)
        loop = LoopDetectionMiddleware(hard_limit=1)
        loop.execution_controller = checkpoint
        seen = []
        model, graph = build([route_request(question)], seen, middleware=[TokenUsageMiddleware(), loop])
        record, _ = await execute(graph, messages=[human], modes=["messages", "values"], interrupt_before=["tools"])
        blocked.assert_awaited_once_with("no_result")
        assert record.status == RunStatus.success, record.error
        assert "工具调用重复" in record.last_ai_message
        assert not seen and len(model.captured) == 1
    finally:
        await engine.dispose()


class FailFinalModel(CaptureModel):
    def _generate(self, messages, *args, **kwargs):
        if self.captured:
            raise RuntimeError("synthetic final response failure")
        return super()._generate(messages, *args, **kwargs)


@pytest.mark.parametrize("failure", ["provider", "free_text", "unbound_declaration", "mixed_declaration"])
def test_saved_delivery_survives_restart_without_repeating_write(tmp_path, failure):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []

        async def ndt_action(action: dict):
            """Persist the candidate report once."""
            assert action["operation"] == "delegate"
            effects.append("report-v1")
            (tmp_path / "candidate.txt").write_text("candidate-v1", encoding="utf-8")
            response = {"answer": "candidate-v1", "execution_status": "completed", "delegation_receipt": {
                "schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed",
                "verification": {"status": "tool_verified"}, "actions": [{"operation": "draft_update", "state": "succeeded",
                    "output_refs": {"deliverable_kind": "report", "deliverable_id": "candidate", "version_id": "report-v1"}}],
            }}
            control.state["children"]["same-child"] = {"status": "completed", "response": response}
            return json.dumps({"state": "succeeded", "data": response})

        tool = StructuredTool.from_function(coroutine=ndt_action)
        config = {"configurable": {"thread_id": "conversation"}}

        def graph_with(model, controller, saver):
            limits = controller.app_config.subagents.research
            ledger = (ResearchRun.restore(limits, controller.state["research"]) if controller.state.get("research") else ResearchRun(limits))
            controller.research = ledger
            ledger.persist_budget = controller.persist
            ledger.resume_clock()
            approval = ApprovalMiddleware(controller)
            middleware = [approval, ResearchMiddleware(ledger, lead=True),
                          FormalDraftDelegationMiddleware(ledger, mode="report", approval_middleware=approval),
                          KnowledgeReviewMiddleware(KnowledgeHandoffStore(store.owner, store.thread_id)), HandoffContextMiddleware()]
            if controller.state.get("delivery_only"):
                middleware.append(DeliveryOnlyMiddleware())
            return create_agent(model, tools=[tool], middleware=middleware, checkpointer=saver)

        question = "更新已有候选检测报告，并说明保存状态"
        action = {"operation": "delegate", "expert": "ndt-report-writer", "task": question}
        delegated = AIMessage(content="", tool_calls=[{"name": tool.name, "args": {"action": action}, "id": "same-call"}])
        if failure == "provider":
            model = FailFinalModel(responses=[delegated])
        else:
            rejected = (AIMessage(content="REJECTED_PROVISIONAL_TEXT") if failure == "free_text" else
                        declaration("professional", "REJECTED_PROVISIONAL_TEXT", "wrong-source"))
            if failure == "mixed_declaration":
                rejected.tool_calls.append({"name": tool.name, "id": "repeat-effect", "args": {"action": action}})
            model = CaptureModel(responses=[delegated, rejected])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = graph_with(model, control, saver)
            initial = await control.prepare_input(graph, config, {"messages": [HumanMessage(content=question)]})
            with pytest.raises(RuntimeError if failure == "provider" else FinalResponseError):
                await graph.ainvoke(initial, config)
            assert "REJECTED_PROVISIONAL_TEXT" not in str((await graph.aget_state(config)).values)
            await control.settle("error")
        saved = await store.snapshot()
        assert saved["runtime"]["delivery_checkpoint"]
        restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        restored.state["delivery_only"] = True
        answer = "已保存候选报告，尚待审核。"
        final = CaptureModel(responses=[declaration("professional", answer, "same-call")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = graph_with(final, restored, saver)
            result = await graph.ainvoke(await restored.prepare_input(graph, config, None), config)
            assert result["messages"][-1].content == answer
            assert result["messages"][-1].additional_kwargs["ndt_delivery"]["source_call_ids"] == ["same-call"]
            assert final.bound_names == ["ndt_delivery"]
            await restored.settle("success")
        assert effects == ["report-v1"]
        assert (tmp_path / "candidate.txt").read_text(encoding="utf-8") == "candidate-v1"
        assert "delivery_checkpoint" not in (await store.snapshot())["runtime"]
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("journal_failure", [False, True])
def test_rejected_final_is_visible_failure_and_resumes_without_provider_text_or_repeated_effect(tmp_path, monkeypatch, journal_failure):
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.runs.manager import RunRecord
    from deerflow.runtime.runs.schemas import DisconnectMode
    from deerflow.runtime.runs.worker import RunContext, run_agent
    from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge
    if journal_failure:
        from deerflow.runtime.journal import RunJournal
        record_message = RunJournal.record_assistant_message

        def fail_notice(self, content, *, caller="lead_agent", append=False):
            if caller == "middleware:invalid_delivery":
                raise RuntimeError("synthetic notice journal failure")
            return record_message(self, content, caller=caller, append=append)

        monkeypatch.setattr(RunJournal, "record_assistant_message", fail_notice)

    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []

        async def ndt_action(action: dict):
            """Save once and hand the completed result to the lead."""
            effects.append("saved")
            response = {"answer": "Saved draft", "execution_status": "completed", "delegation_receipt": {
                "schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed",
                "verification": {"status": "tool_verified"}, "actions": [],
            }}
            control.state["children"]["same-child"] = {"status": "completed", "response": response}
            return json.dumps({"state": "succeeded", "data": response})

        tool = StructuredTool.from_function(coroutine=ndt_action)
        manager, bridge, events = RunManager(), MemoryStreamBridge(), MemoryRunEventStore()
        record = RunRecord(store.run_id, store.thread_id, "ndt", RunStatus.pending, DisconnectMode.continue_, user_id=store.owner)
        manager._runs[record.run_id] = record

        def build(model, controller, saver):
            ledger = (ResearchRun.restore(controller.app_config.subagents.research, controller.state["research"])
                      if controller.state.get("research") else ResearchRun(controller.app_config.subagents.research))
            controller.research = ledger
            ledger.persist_budget = controller.persist
            approval = ApprovalMiddleware(controller)
            middleware = [approval, ResearchMiddleware(ledger, lead=True),
                          FormalDraftDelegationMiddleware(ledger, mode="analysis", approval_middleware=approval),
                          KnowledgeReviewMiddleware(KnowledgeHandoffStore(store.owner, store.thread_id))]
            if controller.state.get("delivery_only"):
                middleware.append(DeliveryOnlyMiddleware())
            return create_agent(model, tools=[tool], middleware=middleware, checkpointer=saver)

        question = "保存检测结果草稿，并说明保存状态"
        model = CaptureModel(responses=[
            AIMessage(content="", tool_calls=[{"name": tool.name, "id": "once", "args": {"action": {
                "operation": "delegate", "expert": "ndt-data-analyst", "task": question}}}],
                      usage_metadata={"input_tokens": 3, "output_tokens": 1, "total_tokens": 4}),
            AIMessage(content="REJECTED_PROVISIONAL_TEXT", usage_metadata={"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}),
        ])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "worker-graph.db")) as saver:
            graph = build(model, control, saver)
            await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=saver, event_store=events,
                execution_controller=control), agent_factory=lambda config: graph,
                graph_input={"messages": [HumanMessage(content=question)]},
                config={"configurable": {"thread_id": store.thread_id}}, stream_modes=["messages"])
        assert record.status == RunStatus.error
        assert record.error == "Final response validation failed"
        assert record.total_tokens == 11 and record.llm_call_count == 2
        if not journal_failure:
            assert "最终答复未通过核验" in record.last_ai_message
        visible = await events.list_messages_by_run(store.thread_id, store.run_id, limit=200)
        assert "REJECTED_PROVISIONAL_TEXT" not in json.dumps(visible, ensure_ascii=False)
        assert "最终答复未通过核验" in json.dumps(visible, ensure_ascii=False)
        audit = await events.list_events(store.thread_id, store.run_id, limit=500)
        assert "REJECTED_PROVISIONAL_TEXT" not in json.dumps(audit, ensure_ascii=False)
        saved = await store.snapshot()
        assert saved["runtime"]["delivery_checkpoint"]

        restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        restored.state["delivery_only"] = True
        accepted = declaration("professional", "Saved draft, awaiting review.", "once")
        accepted.usage_metadata = {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5}
        final = CaptureModel(responses=[accepted])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "worker-graph.db")) as saver:
            graph = build(final, restored, saver)
            await run_agent(bridge, manager, record, ctx=RunContext(checkpointer=saver, event_store=events,
                execution_controller=restored), agent_factory=lambda config: graph, graph_input=None,
                config={"configurable": {"thread_id": store.thread_id}}, stream_modes=["messages"])
        assert record.status == RunStatus.success
        assert record.last_ai_message == "Saved draft, awaiting review."
        assert record.total_tokens == 16 and record.llm_call_count == 3
        streamed = [event async for event in bridge.subscribe(record.run_id) if event.event == "messages"]
        assert "REJECTED_PROVISIONAL_TEXT" not in json.dumps([event.data for event in streamed], ensure_ascii=False)
        assert "Saved draft, awaiting review." in json.dumps([event.data for event in streamed], ensure_ascii=False)
        assert effects == ["saved"]
        assert "delivery_checkpoint" not in (await store.snapshot())["runtime"]
        await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("blocker", ["unknown", "cleanup", "stopped", "unfinished", "unread_pages"])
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
        elif blocker == "unread_pages":
            control.state["knowledge_handoffs"] = {"evidence": {"read_pages": [0], "pages": [[0], [1]]}}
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


@pytest.mark.parametrize("tool_name", ["save", "ndt_delivery", "report_source_review"])
def test_delivery_guard_never_dispatches_model_tool_calls(tool_name):
    async def run():
        async def forbidden():
            """A declaration must be consumed as model output."""
            pytest.fail("Final delivery recovery dispatched a tool")

        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": tool_name, "args": {}, "id": "new"}])])
        tool = StructuredTool.from_function(coroutine=forbidden, name=tool_name)
        graph = create_agent(model, tools=[tool], middleware=[DeliveryOnlyMiddleware()])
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

    from _router_auth_helpers import _make_stub_user, make_authed_test_app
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


def test_run_status_exposes_recovery_only_for_the_latest_owned_failed_run(monkeypatch):
    from unittest.mock import AsyncMock

    from _router_auth_helpers import _make_stub_user, make_authed_test_app
    from fastapi.testclient import TestClient

    from app.gateway import approval_service
    from app.gateway.routers import thread_runs

    async def runs(owner):
        manager = RunManager()
        prior = await manager.create("thread", assistant_id="ndt", user_id=owner)
        await manager.set_status(prior.run_id, RunStatus.error)
        latest = await manager.create("thread", assistant_id="ndt", user_id=owner)
        await manager.set_status(latest.run_id, RunStatus.error)
        prior.created_at, latest.created_at = "2026-01-01", "2026-01-02"
        return manager, prior, latest

    user = _make_stub_user()
    manager, prior, latest = asyncio.run(runs(str(user.id)))
    app = make_authed_test_app(user_factory=lambda: user)
    app.state.run_manager = manager
    app.include_router(thread_runs.router)
    monkeypatch.setattr(thread_runs, "get_current_user", AsyncMock(return_value=str(user.id)))
    eligible = AsyncMock(return_value=True)
    monkeypatch.setattr(approval_service, "can_resume_delivery", eligible)
    with TestClient(app) as client:
        result = client.get("/api/threads/thread/runs")
        assert result.status_code == 200
        assert {row["run_id"]: row["can_resume_delivery"] for row in result.json()} == {
            prior.run_id: False, latest.run_id: True,
        }
        assert client.get(f"/api/threads/thread/runs/{prior.run_id}").json()["can_resume_delivery"] is False
        assert client.get(f"/api/threads/thread/runs/{latest.run_id}").json()["can_resume_delivery"] is True
        assert [call.args[0].run_id for call in eligible.await_args_list] == [latest.run_id, latest.run_id]


def test_resume_service_keeps_run_ledger_and_never_accepts_new_graph_input(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from app.gateway import approval_service, services
    from app.ndt.approvals import policy_digest
    from app.ndt.research import ResearchRun
    from deerflow.runtime.runs.manager import RunRecord
    from deerflow.runtime.runs.schemas import DisconnectMode
    from deerflow.runtime.runs.worker import RunContext

    async def run():
        engine, store, control = await setup(tmp_path)
        research = ResearchRun(control.app_config.subagents.research)
        research.model_calls = 7
        control.state.update(delivery_checkpoint="same-checkpoint", delivery_policy=policy_digest(control.app_config),
                             research=research.export_state(), journal={"synthetic_marker": "same-journal"})
        control.state["children"]["child"] = {"status": "completed", "response": {"answer": "settled"}}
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
        monkeypatch.setattr(approval_service, "scoped_store", AsyncMock(return_value=store))
        monkeypatch.setattr(services, "validate_ndt_run", AsyncMock())
        monkeypatch.setattr(services, "resolve_agent_factory", lambda *a, **k: object())
        assert await approval_service.can_resume_delivery(record, object())
        saver.aget_tuple.return_value.config["configurable"]["checkpoint_id"] = "changed-checkpoint"
        assert not await approval_service.can_resume_delivery(record, object())
        saver.aget_tuple.return_value.config["configurable"]["checkpoint_id"] = "same-checkpoint"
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
        assert not await approval_service.can_resume_delivery(record, object())
        await approval_service.resume_delivery(record, object(), store)
        assert worker.await_count == 1
        await engine.dispose()
    asyncio.run(run())


def test_delivery_recovery_requires_completed_owned_plans(tmp_path):
    from app.ndt.models import NdtExecutionPlanRow
    async def run():
        engine, store, control = await setup(tmp_path)
        async with store.sf() as session:
            plan = NdtExecutionPlanRow(plan_id="plan", owner_user_id=store.owner, project_id=store.project_id,
                thread_id=store.thread_id, status="review_required", definition_json={})
            session.add(plan)
            await session.commit()
            assert not await store.delivery_calls_settled(["plan"])
            plan.status = "completed"
            await session.commit()
            assert not await store.delivery_calls_settled(["plan"])
            control.state["plans"]["accept"] = "plan"
            await control.persist()
            assert await store.delivery_calls_settled(["plan"])
            assert not await store.delivery_calls_settled(["missing"])
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("continuation", ["approval", "delivery"])
@pytest.mark.parametrize("bridge_failure", [False, True])
def test_cancel_during_continuation_setup_never_revives_stopped_run(tmp_path, monkeypatch, continuation, bridge_failure):
    from unittest.mock import AsyncMock

    from app.gateway import approval_service, services
    from app.ndt.approvals import policy_digest
    from deerflow.runtime.runs.manager import RunRecord
    from deerflow.runtime.runs.schemas import DisconnectMode
    from deerflow.runtime.runs.worker import RunContext
    from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge

    async def run():
        engine, store, control = await setup(tmp_path)
        try:
            status = RunStatus.waiting_approval if continuation == "approval" else RunStatus.error
            control.state.update(delivery_checkpoint="same-checkpoint", delivery_policy=policy_digest(control.app_config))
            control.state["children"]["child"] = {"status": "completed", "response": {"answer": "settled"}}
            await control._persist(status.value)
            manager = RunManager()
            record = RunRecord(store.run_id, store.thread_id, "ndt", status, DisconnectMode.continue_, user_id=store.owner)
            manager._runs[record.run_id] = record
            saver = SimpleNamespace(aget_tuple=AsyncMock(return_value=SimpleNamespace(
                config={"configurable": {"checkpoint_id": "same-checkpoint"}})))
            ctx = RunContext(checkpointer=saver, thread_store=SimpleNamespace(get=AsyncMock(return_value={})),
                             app_config=control.app_config)
            entered, release = asyncio.Event(), asyncio.Event()
            bridge = MemoryStreamBridge()
            await bridge.publish(record.run_id, "values", {"previous": "segment"})
            await bridge.publish_end(record.run_id)
            reopen = bridge.begin_segment

            async def begin_segment(_run_id):
                entered.set()
                await release.wait()
                if bridge_failure:
                    raise RuntimeError("synthetic segment initialization failure")
                return await reopen(_run_id)

            monkeypatch.setattr(bridge, "begin_segment", begin_segment)
            worker = AsyncMock()
            monkeypatch.setattr(approval_service, "get_run_context", lambda _: ctx)
            monkeypatch.setattr(approval_service, "get_run_manager", lambda _: manager)
            monkeypatch.setattr(approval_service, "get_stream_bridge", lambda _: bridge)
            monkeypatch.setattr(approval_service, "run_agent", worker)
            monkeypatch.setattr(services, "validate_ndt_run", AsyncMock())
            monkeypatch.setattr(services, "resolve_agent_factory", lambda *a, **k: object())
            resume = approval_service.resume_authorized if continuation == "approval" else approval_service.resume_delivery
            pending = asyncio.create_task(resume(record, object(), store))
            await asyncio.wait_for(entered.wait(), timeout=3)
            assert record.status == RunStatus.pending
            assert await manager.cancel(record.run_id)
            assert record.status == RunStatus.interrupted
            release.set()
            try:
                await pending
            except (ApprovalConflict, RuntimeError):
                pass
            if record.task is not None:
                await record.task
            assert record.status == RunStatus.interrupted
            assert record.abort_event.is_set()
            assert worker.await_count == 0
            request = SimpleNamespace(headers={}, is_disconnected=AsyncMock(return_value=False))
            assert await asyncio.wait_for(services.wait_for_run_completion(bridge, record, request, manager), timeout=1)

            async def consume():
                return [frame async for frame in services.sse_consumer(bridge, record, request, manager)]
            frames = await asyncio.wait_for(consume(), timeout=1)
            assert frames[-1].startswith("event: end")
        finally:
            await engine.dispose()

    asyncio.run(run())


@pytest.mark.parametrize("controller_failure", [False, True])
def test_cancel_during_initial_controller_setup_never_starts_or_overwrites_stop(monkeypatch, controller_failure):
    from unittest.mock import AsyncMock

    from app.gateway import approval_service, services
    from app.gateway.routers.thread_runs import RunCreateRequest
    from deerflow.runtime.events.store.memory import MemoryRunEventStore
    from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge

    async def run():
        manager = RunManager()
        ctx = SimpleNamespace(
            event_store=MemoryRunEventStore(),
            thread_store=SimpleNamespace(get=AsyncMock(return_value=None), create=AsyncMock()),
            app_config=SimpleNamespace(ndt_new_run_bundle="coordination-v1", subagents=SimpleNamespace(approvals=SimpleNamespace(enabled=True))))
        entered, release = asyncio.Event(), asyncio.Event()

        async def prepare(_record, _config, context, *, request_message, principal):
            entered.set()
            await release.wait()
            if controller_failure:
                raise RuntimeError("synthetic controller initialization failure")
            return context

        worker = AsyncMock()
        bridge = MemoryStreamBridge()
        monkeypatch.setattr(services, "get_stream_bridge", lambda _: bridge)
        monkeypatch.setattr(services, "get_run_manager", lambda _: manager)
        monkeypatch.setattr(services, "get_run_context", lambda _: ctx)
        monkeypatch.setattr(services, "validate_ndt_run", AsyncMock())
        monkeypatch.setattr(services, "apply_execution_mode_budget", lambda *a: None)
        monkeypatch.setattr(services, "resolve_agent_factory", lambda *a, **k: object())
        monkeypatch.setattr(services, "run_agent", worker)
        monkeypatch.setattr(approval_service, "prepare_controller", prepare)
        request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="owner", token_version=0)))
        body = RunCreateRequest(assistant_id="ndt", context={"project_id": "", "ndt_mode": "general"},
                                input={"messages": [{"role": "user", "content": "整理已提供的内容"}]})
        pending = asyncio.create_task(services.start_run(body, "thread", request))
        await asyncio.wait_for(entered.wait(), timeout=3)
        record = (await manager.list_by_thread("thread", user_id="owner"))[0]
        assert await manager.cancel(record.run_id)
        release.set()
        try:
            await pending
        except RuntimeError:
            assert controller_failure
        if record.task is not None:
            await record.task
        assert record.status == RunStatus.interrupted
        assert record.abort_event.is_set()
        assert worker.await_count == 0
        if not controller_failure:
            request.headers = {}
            request.is_disconnected = AsyncMock(return_value=False)
            assert await asyncio.wait_for(services.wait_for_run_completion(bridge, record, request, manager), timeout=1)

            async def consume():
                return [frame async for frame in services.sse_consumer(bridge, record, request, manager)]
            frames = await asyncio.wait_for(consume(), timeout=1)
            assert frames[-1].startswith("event: end")

    asyncio.run(run())
