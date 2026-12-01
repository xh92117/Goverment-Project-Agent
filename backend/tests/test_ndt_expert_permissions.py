"""Role-specific tools reject unrelated effects without changing saved drafts."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError
from test_ndt_library import activate, build, library, request as library_request
from test_ndt_library_audit_fixes import standard
from test_ndt_result_references import seed_results, snapshot
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.roles import EXPERT_DRAFT_KINDS, EXPERT_OPERATIONS_BY_ROLE, EXPERT_SKILLS, READ_ONLY_OPERATIONS
from app.ndt.schemas import NdtDeliverableCreateRequest
from app.ndt.tools import PlanNode
from app.ndt.tools import NdtTools
from app.ndt.approvals import ApprovalMiddleware, digest
from langchain_core.messages import ToolMessage
from test_ndt_phase_approvals import setup


def test_project_knowledge_tools_separate_standards_and_references(ndt, library):
    from app.ndt.kb.library import LibraryService
    from app.ndt.kb.schemas import StandardsLookup
    from app.ndt.kb.runtime import standard_search

    private = LibraryService(ndt.owner, "private")
    body = library_request(private, "# 1.1 检测\n标准正文。", document_type="standard", standard=standard())
    body.files.extend(library_request(private, "# 参考资料\n技术手册说明。", independent=True).files)
    activate(private, build(private, body))

    async def exercise():
        tools = {tool.name: tool for tool in ndt.knowledge_tools()}
        search = tools["search_private_knowledge"]
        with pytest.raises(ValidationError):
            await search.ainvoke({"search": {"query": "检测", "standard_number": "SYNTHETIC-IE"}})
        general = await search.ainvoke({"search": {"query": "技术手册"}})
        ref = general["data"]["results"][0]["reference"]
        with patch.object(LibraryService, "_read_entry", side_effect=AssertionError("Wrong tool opened the source")):
            denied = await tools["read_private_standard"].ainvoke({"reference": ref})
        assert denied["error_code"] == "permission_denied" and denied["effect_status"] == "not_started"
        read = await tools["read_private_evidence"].ainvoke({"reference": ref})
        assert read["state"] == "succeeded" and "技术手册" in read["data"]["content"]

        # A genuine standard search already authorized this exact reference.
        found = standard_search(ndt.owner, "private", StandardsLookup(standard_number="SYNTHETIC-IE"))
        ref = found["results"][0]["reference"]
        denied = await tools["read_private_evidence"].ainvoke({"reference": ref})
        assert denied["data"]["reason"] == "use_standard_reader"
        assert denied["effect_status"] == "not_started"
        read = await tools["read_private_standard"].ainvoke({"reference": ref})
        assert read["state"] == "succeeded" and "标准正文" in read["data"]["content"]

    asyncio.run(exercise())


@pytest.mark.parametrize("role", list(EXPERT_SKILLS))
def test_role_schema_and_execution_deny_unrelated_writes(ndt, role):
    async def exercise():
        allowed = EXPERT_OPERATIONS_BY_ROLE[role]
        tool = ndt.tool(allowed_operations=allowed, draft_kind=EXPERT_DRAFT_KINDS.get(role))
        for operation in {"submit", "analysis_delete", "result_publish", "draft_create"} - allowed:
            # Schema must not advertise the forbidden operation, even in a plan.
            assert operation not in tool.args_schema.model_json_schema()["properties"]["action"]["discriminator"]["mapping"]
        before = await snapshot(ndt)
        denied = await ndt.execute({"operation": "delegate", "expert": "ndt-report-writer", "task": "forbidden"}, allowed_operations=allowed)
        assert denied["state"] == "failed" and await snapshot(ndt) == before
    asyncio.run(exercise())


@pytest.mark.parametrize("role,other_kind", [("ndt-plan-engineer", "report"), ("ndt-report-writer", "plan")])
def test_draft_kind_is_enforced_in_schema_and_update_runtime(ndt, role, other_kind):
    async def exercise():
        tool = ndt.tool(allowed_operations=EXPERT_OPERATIONS_BY_ROLE[role], draft_kind=EXPERT_DRAFT_KINDS[role])
        wrong_create = {"operation": "draft_create", "draft": {"kind": other_kind, "title": "Other", "content": "Original"}, "idempotency_key": "wrong"}
        with pytest.raises(ValidationError):
            tool.args_schema.model_validate({"action": wrong_create})
        saved = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(kind=other_kind, title="Other", content="Original"), idempotency_key="seed-other")
        before = await snapshot(ndt)
        with pytest.raises(PermissionError, match="Draft kind"):
            await tool.coroutine(action={"operation": "draft_update", "deliverable_id": saved.deliverable_id,
                "draft": {"expected_version": 1, "content": "Changed"}, "idempotency_key": "wrong-update"})
        assert await snapshot(ndt) == before
        assert (await ndt.datasets.projects.get_deliverable(saved.deliverable_id)).content == "Original"
    asyncio.run(exercise())


def test_plan_rejects_an_impossible_role_assignment():
    for role in ("ndt-standards-expert", "ndt-policy-expert", "ndt-quality-reviewer", "ndt-data-analyst"):
        with pytest.raises(ValidationError):
            PlanNode(node_id="wrong", worker=role, task="write", acceptance="ndt_action_verified", required_operations=["draft_create"])
    PlanNode(node_id="right", worker="ndt-report-writer", task="write", acceptance="ndt_action_verified", required_operations=["draft_create"])
    assert EXPERT_OPERATIONS_BY_ROLE["ndt-standards-expert"] < READ_ONLY_OPERATIONS


@pytest.mark.parametrize("role", list(EXPERT_SKILLS))
def test_server_role_cannot_be_broadened_by_tool_arguments(ndt, role):
    async def exercise():
        scoped = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id, expert_role=role)
        before = await snapshot(ndt)
        # Deliberately bypass the model's scoped schema and request broader authority.
        denied = await scoped.execute({"operation": "delegate", "expert": "ndt-report-writer", "task": "nested"},
                                      allowed_operations={"delegate"})
        assert (denied["state"], denied["error_code"], denied["effect_status"]) == ("failed", "permission_denied", "not_started")
        assert "analysis_delete" not in scoped.tool(allowed_operations={"project", "analysis_delete"}).args_schema.model_json_schema()["properties"]["action"]["discriminator"]["mapping"]
        assert (await scoped.execute({"operation": "project"}))["state"] == "succeeded"
        actions = [
            {"operation": "draft_create", "draft": {"kind": "plan", "title": "Denied", "content": "No effect"}, "idempotency_key": "x"},
            {"operation": "draft_update", "deliverable_id": "absent", "draft": {"expected_version": 1, "content": "No effect"}, "idempotency_key": "x"},
            {"operation": "submit", "request": {"dataset_id": "absent", "dataset_version": 1, "raw_sha256": "a"*64,
                "recipe_id": "synthetic", "recipe_version": "1"}, "idempotency_key": "x"},
            {"operation": "wait_parameters", "dataset_id": "absent", "expected_version": 1},
            {"operation": "resume", "action_id": "absent"},
            {"operation": "analysis_cancel", "analysis_id": "absent", "expected_revision": 1, "idempotency_key": "x"},
            {"operation": "analysis_retry", "analysis_id": "absent", "expected_revision": 1, "idempotency_key": "x"},
            {"operation": "analysis_delete", "analysis_id": "absent", "expected_revision": 1},
            {"operation": "result_publish", "analysis_id": "absent", "target_project_id": ndt.project_id, "idempotency_key": "x"},
        ]
        scoped.dispatch = AsyncMock(side_effect=AssertionError("Forbidden operation reached dispatch"))
        for action in actions:
            if action["operation"] not in EXPERT_OPERATIONS_BY_ROLE[role]:
                result = await scoped.execute(action)
                assert (result["state"], result["error_code"], result["effect_status"]) == ("failed", "permission_denied", "not_started")
        scoped.dispatch.assert_not_awaited()
        assert await snapshot(ndt) == before
    asyncio.run(exercise())


@pytest.mark.parametrize("role,other_kind", [("ndt-plan-engineer", "report"), ("ndt-report-writer", "plan")])
def test_direct_execution_and_approval_recovery_enforce_draft_kind(ndt, role, other_kind):
    async def exercise():
        scoped = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id, expert_role=role)
        saved = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(kind=other_kind, title="Other", content="Original"), idempotency_key="seed-other")
        action = {"operation": "draft_update", "deliverable_id": saved.deliverable_id,
                  "draft": {"expected_version": 1, "content": "Changed"}, "idempotency_key": "cross-kind"}
        before = await snapshot(ndt)
        result = await scoped.execute(action)
        assert result["error_code"] == "permission_denied" and result["effect_status"] == "not_started"
        with pytest.raises(PermissionError, match="Draft kind"):
            await scoped.reconcile_approval_call(action, "old-success")
        with pytest.raises(PermissionError, match="Draft kind"):
            await scoped.preflight_report(action)
        wrong = {"operation": "draft_create", "draft": {"kind": other_kind, "title": "Wrong", "content": "Denied"}, "idempotency_key": "wrong-kind"}
        assert (await scoped.execute(wrong))["error_code"] == "permission_denied"
        assert await snapshot(ndt) == before
    asyncio.run(exercise())


def test_minimal_read_and_write_boundaries_are_explicit():
    for role, operations in EXPERT_OPERATIONS_BY_ROLE.items():
        assert {"search_private_knowledge", "read_private_evidence"} <= operations
        assert not {"delegate", "delegate_temporary", "plan", "analysis_delete", "approve", "finalize"} & operations
        if role in {"ndt-standards-expert", "ndt-policy-expert", "ndt-report-writer"}:
            assert not {"result", "software_preflight", "submit", "result_publish"} & operations
    with pytest.raises(ValidationError):
        PlanNode(node_id="wrong", worker="ndt-report-writer", task="raw", acceptance="ndt_action_verified", required_operations=["result"])


@pytest.mark.parametrize("cached", [False, True])
def test_old_tool_or_completed_receipt_cannot_expand_current_role(ndt, tmp_path, cached):
    async def exercise():
        engine, store, control = await setup(tmp_path)
        try:
            scoped = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id, expert_role="ndt-standards-expert")
            child = await control.child(key="old-tool", assignment="check", tools=["ndt_action"], operations=scoped)
            call = {"id": "old-write", "name": "ndt_action", "args": {"action": {"operation": "draft_create",
                "draft": {"kind": "plan", "title": "Old grant", "content": "Must not save"}, "idempotency_key": "old"}}}
            if cached:
                await store.record_call(digest([store.run_id, child.phase_id, call["id"]]), phase_id=child.phase_id,
                    tool_name="ndt_action", arguments_hash=digest(call["args"]), state="completed",
                    response={"content": json.dumps({"state": "succeeded"}), "tool_call_id": call["id"], "name": "ndt_action", "type": "tool"})
            handler = AsyncMock()
            result = await ApprovalMiddleware(control, child=child).awrap_tool_call(
                SimpleNamespace(tool_call=call, tool=ndt.tool(), runtime=None), handler)
            assert json.loads(result.content)["error_code"] == "permission_denied"
            assert list(child.info["permission_denials"].values())[0]["effect_status"] == "not_started"
            handler.assert_not_awaited()
            assert await store.list() == []  # No human grant can widen the role.
        finally:
            await engine.dispose()
    asyncio.run(exercise())


def test_executed_write_exposes_actual_approval_to_worker_and_handoff(ndt, tmp_path):
    async def exercise():
        engine, store, control = await setup(tmp_path)
        try:
            scoped = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id, expert_role="ndt-plan-engineer")
            child = await control.child(key="plan-write", assignment="save", tools=["ndt_action"], operations=scoped)
            call = {"id": "approved-write", "name": "ndt_action", "args": {"action": {"operation": "draft_create",
                "draft": {"kind": "plan", "title": "Test", "content": "Test"}, "idempotency_key": "approved"}}}
            call_id = digest([store.run_id, child.phase_id, call["id"]])
            row = await control.request(child.phase_id, reason="major_operation", operation="draft_create", arguments=call["args"],
                binding=await child.binding(call), invocation_id=call_id)
            await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="approval")
            await control.refresh()
            handler = AsyncMock(return_value=ToolMessage(content=json.dumps({"state": "succeeded", "data": {}}),
                                                       name="ndt_action", tool_call_id=call["id"]))
            result = await ApprovalMiddleware(control, child=child).awrap_tool_call(
                SimpleNamespace(tool_call=call, tool=scoped.tool(), runtime=None), handler)
            actual = json.loads(result.content)["execution_authorization"]
            assert actual == child.info["write_authorizations"][call_id]
            assert actual["status"] == "user_approved" and actual["engineering_approval"] is False
            assert actual["approval_id"] == row["approval_id"] and actual["scope"] == "once"
            assert actual["notice"].startswith("本次操作已触发执行审批，并已获得用户确认后执行")
        finally:
            await engine.dispose()
    asyncio.run(exercise())


@pytest.mark.parametrize("role", ["ndt-plan-engineer", "ndt-report-writer"])
def test_assigned_draft_kind_can_still_be_created_and_updated(ndt, role):
    async def exercise():
        kind = EXPERT_DRAFT_KINDS[role]
        tool = ndt.tool(allowed_operations=EXPERT_OPERATIONS_BY_ROLE[role], draft_kind=kind)
        draft = {"kind": kind, "title": "合成稿件", "content": "合成资料，待人工复核。"}
        if kind == "report":
            _, published, _ = await seed_results(ndt)
            draft["published_result_ids"] = [published]
        created = await tool.ainvoke({"action": {"operation": "draft_create", "draft": draft, "idempotency_key": "valid-kind"}})
        assert created["state"] == "succeeded"
        updated = await tool.ainvoke({"action": {"operation": "draft_update", "deliverable_id": created["data"]["deliverable_id"],
            "draft": {"expected_version": 1, "content": "合成资料更新，仍待人工复核。"}, "idempotency_key": "valid-kind-update"}})
        assert updated["state"] == "succeeded" and updated["data"]["version"] == 2
    asyncio.run(exercise())
