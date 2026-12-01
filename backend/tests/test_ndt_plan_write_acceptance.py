"""Grounded document requirements protect both approval and the actual write."""

import asyncio
import json

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approvals import ApprovalMiddleware, checkpoint_resume_input
from app.ndt.delegation import DelegationTrace, build_delegation_receipt, delegation_rejection, recovered_draft_validation_failures
from app.ndt.delivery_goals import RouteGoal, assess_request, bind_dispatch
from app.ndt.planning import _delegation_action
from app.ndt.schemas import NdtProjectPatchRequest
from app.ndt.tools import ActionInput, NdtTools, PlanDocumentAcceptance

IDS = ["MODEL-X1", "MODEL-X2"]
TABLE = "| 试件编号 | 范围 |\n| --- | --- |\n| MODEL-X1 | 全长 |\n| MODEL-X2 | 全长 |"
INCOMPLETE = TABLE.replace("| MODEL-X2 |", "| 请使用者补充 |")


def _create(content, key):
    return {"operation": "draft_create", "idempotency_key": key,
            "draft": {"kind": "plan", "title": "检测方案", "content": content}}


def _call(action, key):
    return AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": key, "args": {"action": action}}])


def _scoped_tools(ndt, intent, *, registered=False):
    scope = PlanDocumentAcceptance(kind="plan", intent=intent, required_rows=IDS, registered_specimen_scope=registered)
    return NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id,
                    expert_role="ndt-plan-engineer", assigned_document_acceptance=scope)


def test_direct_and_plan_delegate_share_the_grounded_contract():
    original = "生成并保存检测方案，试件编号为MODEL-X1、MODEL-X2"
    goals = assess_request(original, [RouteGoal(task=original, need="project", output="plan", operation="create", required_rows=IDS)])
    untrusted = {"kind": "plan", "intent": "create", "required_rows": ["WRONG"]}
    direct = {"operation": "delegate", "expert": "ndt-plan-engineer", "task": original,
              "write_operations": ["draft_create"], "user_goal_ids": ["g1"], "document_acceptance": untrusted}
    expected = {"kind": "plan", "intent": "create", "required_rows": IDS}
    assert bind_dispatch(goals, direct, routed=True)["document_acceptance"] == expected
    plan = bind_dispatch(goals, {"operation": "plan", "nodes": [
        {"node_id": "writer", "worker": "ndt-plan-engineer", "task": original, "user_goal_ids": ["g1"],
         "acceptance": "ndt_action_verified", "required_operations": ["draft_create"]}]}, routed=True)
    node, = ActionInput(action=plan).action.nodes
    assert _delegation_action(node, node.task)["document_acceptance"] == expected
    with pytest.raises(ValueError, match="document operation"):
        bind_dispatch(goals, {**direct, "write_operations": ["draft_update"]}, routed=True)


def test_invalid_proposal_skips_approval_and_corrected_candidate_saves_once(ndt, tmp_path):
    async def run():
        worker = _scoped_tools(ndt, "create")
        engine, store, control = await setup(tmp_path)
        tool = worker.tool(allowed_operations={"draft_create"}, draft_kind="plan")
        child = await control.child(key="writer", assignment="保存方案", tools=[tool.name], operations=worker)
        model = CaptureModel(responses=[_call(_create(INCOMPLETE, "request"), "first"), _call(_create(TABLE, "request"), "corrected"),
                                        AIMessage(content="已保存方案")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                result = await graph.ainvoke({"messages": [HumanMessage(content="保存方案")]}, config)
                assert result.get("__interrupt__") and len(model.captured) == 2
                assert await worker.datasets.projects.list_deliverables(worker.project_id) == []
                row, = await store.list()
                assert row["proposal"]["reason_code"] == "major_operation"
                await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="allow")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            rejected, saved = [json.loads(m.content) for m in result["messages"] if isinstance(m, ToolMessage)]
            assert rejected["error_code"] == "document_acceptance_failed"
            assert rejected["effect_status"] == "not_started"
            assert "MODEL-X2" in rejected["data"]["message"]
            assert saved["data"]["version"] == 1
            assert len(await store.list()) == 1
            draft, = await worker.datasets.projects.list_deliverables(worker.project_id)
            assert draft.content == TABLE
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_explicit_and_inherited_content_rechecked_without_approval_middleware(ndt):
    async def run():
        created = await ndt.execute(_create(INCOMPLETE, "legacy"))
        deliverable_id = created["data"]["deliverable_id"]
        worker = _scoped_tools(ndt, "update")
        patch = {"operation": "draft_update", "deliverable_id": deliverable_id, "idempotency_key": "edit",
                 "draft": {"expected_version": 1, "title": "仅改标题"}}
        blocked = await worker.execute(patch)
        assert blocked["effect_status"] == "not_started"
        assert blocked["error_code"] == "document_acceptance_failed"
        fixed = await worker.execute({**patch, "draft": {"expected_version": 1, "content": TABLE}})
        assert fixed["data"]["version"] == 2
        drafts = await ndt.datasets.projects.list_deliverables(ndt.project_id)
        assert len(drafts) == 1 and drafts[0].content == TABLE
    asyncio.run(run())


def test_registered_scope_rechecked_after_successful_preflight(ndt):
    async def run():
        projects = ndt.datasets.projects
        original = await projects.get_project(ndt.project_id)
        registered = await projects.update_project(ndt.project_id, NdtProjectPatchRequest(
            expected_version=original.version,
            metadata={"schema_version": "1.1.0", "method": "low_strain", "specimen_ids": IDS}), idempotency_key="register")
        worker = _scoped_tools(ndt, "create", registered=True)
        action = _create(TABLE, "planned")
        assert await worker.preflight_draft(action) is None
        await projects.update_project(ndt.project_id, NdtProjectPatchRequest(
            expected_version=registered.version,
            metadata={"schema_version": "1.1.0", "method": "low_strain", "specimen_ids": ["NEW-X1"]}), idempotency_key="changed")
        blocked = await worker.execute(action)
        assert blocked["effect_status"] == "not_started"
        assert blocked["error_code"] == "registered_specimen_scope_changed"
        assert await projects.list_deliverables(ndt.project_id) == []
    asyncio.run(run())


@pytest.mark.parametrize("intent", ["create", "update"])
def test_registration_change_between_validation_and_write_rolls_back(ndt, monkeypatch, intent):
    async def run():
        projects = ndt.datasets.projects
        current = await projects.get_project(ndt.project_id)
        registered = await projects.update_project(ndt.project_id, NdtProjectPatchRequest(
            expected_version=current.version,
            metadata={"schema_version": "1.1.0", "method": "low_strain", "specimen_ids": IDS}), idempotency_key="register")
        if intent == "create":
            action = _create(TABLE, "protected-write")
        else:
            original = await ndt.execute(_create(TABLE, "original"))
            action = {"operation": "draft_update", "deliverable_id": original["data"]["deliverable_id"],
                      "idempotency_key": "protected-write", "draft": {"expected_version": 1, "title": "标题修订"}}
        worker = _scoped_tools(ndt, intent, registered=True)
        dispatch = worker.dispatch

        async def dispatch_after_registration_change(action, refs, **kwargs):
            await projects.update_project(ndt.project_id, NdtProjectPatchRequest(
                expected_version=registered.version,
                metadata={"schema_version": "1.1.0", "method": "low_strain", "specimen_ids": ["NEW-X1"]}), idempotency_key="changed")
            return await dispatch(action, refs, **kwargs)

        monkeypatch.setattr(worker, "dispatch", dispatch_after_registration_change)
        denied = await worker.execute(action)
        assert denied["effect_status"] == "not_started"
        assert denied["error_code"] == "registered_specimen_scope_changed"
        drafts = await projects.list_deliverables(ndt.project_id)
        assert [row.version for row in drafts] == ([] if intent == "create" else [1])

        # The failed transaction neither created a version nor used the write key.
        latest = await projects.get_project(ndt.project_id)
        await projects.update_project(ndt.project_id, NdtProjectPatchRequest(
            expected_version=latest.version, metadata=registered.metadata), idempotency_key="restored")
        monkeypatch.setattr(worker, "dispatch", dispatch)
        saved = await worker.execute(action)
        assert saved["data"]["version"] == (1 if intent == "create" else 2)
    asyncio.run(run())


def test_plan_scope_cannot_write_a_report(ndt):
    async def run():
        worker = _scoped_tools(ndt, "create")
        action = _create(TABLE, "different-kind")
        action["draft"]["kind"] = "report"
        denied = await worker.execute(action)
        assert denied["error_code"] == "permission_denied"
        assert denied["effect_status"] == "not_started"
        assert await worker.datasets.projects.list_deliverables(worker.project_id) == []
    asyncio.run(run())


def test_corrected_draft_receipt_cannot_cover_uncertain_or_different_write():
    rejected = {"operation": "draft_update", "state": "failed", "output_refs": {
        "recoverable_draft_validation": True, "effect_status": "not_started",
        "deliverable_kind": "plan", "deliverable_id": "original"}}
    saved = {"operation": "draft_update", "state": "succeeded", "output_refs": {
        "deliverable_kind": "plan", "deliverable_id": "original", "version_id": "saved", "content_hash": "digest"}}
    assert recovered_draft_validation_failures([rejected, saved])
    assert not recovered_draft_validation_failures([rejected, {**saved, "output_refs": {**saved["output_refs"], "deliverable_id": "other"}}])
    assert not recovered_draft_validation_failures([{**rejected, "output_refs": {**rejected["output_refs"], "effect_status": "unknown"}}, saved])

    trace = DelegationTrace("worker")
    for index, action in enumerate((rejected, saved), 1):
        trace.record(action_id=str(index), operation=action["operation"], state=action["state"],
                     error_code=None, references=action["output_refs"], elapsed_ms=1)
    receipt = build_delegation_receipt(delegation_id="worker", fingerprint="task", expert="ndt-plan-engineer",
        role=None, execution_status="completed", trace=trace, ai_messages=[], tool_results=[], usage_records=[],
        queue_ms=0, execution_ms=1, cleanup_ms=0, elapsed_ms=1, web_enabled=False)
    assert receipt["verification"]["status"] == "tool_verified"
    assert delegation_rejection({}, receipt) is None
