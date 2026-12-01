import asyncio
import json
import re
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import select
from test_ndt_auto_delegation import record_handoffs
from test_ndt_demo_results import RAW
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage4 import upload
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.document_previews import DocumentPreviewSources, assemble_preview, preview_references, record_preview
from app.ndt.models import NdtActionRow
from app.ndt.repositories import content_hash
from app.ndt.schemas import NdtDeliverableCreateRequest
from app.ndt.tools import NdtTools


def test_preview_refuses_a_demo_result_from_a_different_plan_version():
    def observed(action_id, operation, **refs):
        return {"action_id": action_id, "operation": operation, "state": "succeeded", "output_refs": refs}

    selection = DocumentPreviewSources(source_action_ids=["plan", "table"])
    plan = observed("plan", "draft_read", deliverable_kind="plan", version_id="selected-v2")
    table = observed("table", "demo_result_read", demo_result_id="demo", source_plan_version_id="older-v1")
    with pytest.raises(ValueError, match="不同的方案版本"):
        preview_references(selection, [plan, table])
    assert preview_references(selection, [plan, {
        **table, "output_refs": {**table["output_refs"], "source_plan_version_id": "selected-v2"},
    }])["source_plan_version_id"] == "selected-v2"


@pytest.mark.parametrize("expected_specimen,accepted", [("DEMO-P03", True), ("ADDED-P04", False)])
def test_lead_checks_required_rows_after_building_demo_table(ndt, gateway, expected_specimen, accepted):
    source = upload(gateway, raw=RAW, filename="reads.csv").json()

    async def run():
        data = NdtTools(ndt.datasets, ndt.sf, thread_id="data", project_id=ndt.project_id,
                        expert_role="ndt-data-analyst", assigned_operations=["demo_calculate"])
        result = await data.execute({"operation": "demo_calculate", "request": {
            "dataset_id": source["dataset_id"], "dataset_version": source["version"], "raw_sha256": source["raw_sha256"],
            "input_format": "pile-round-trip-csv-v1",
        }})
        report = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id,
                          preview_only=True, expert_role="ndt-report-writer")
        read = await report.execute({"operation": "demo_result_read", "demo_result_id": result["data"]["demo_result_id"]})
        async with ndt.sf() as session:
            action = await session.scalar(select(NdtActionRow).where(NdtActionRow.action_id == read["action_id"]))
            actions = [dict(action_id=action.action_id, operation=action.operation, state=action.state, output_refs=action.references)]
        body = ':::ndt-document{kind="report"}\n# 演示报告\n\n' + read["data"]["report_table_marker"] + "\n:::"
        needed = ["DEMO-P01", "DEMO-P02", expected_specimen]
        task = "仅生成报告预览。逐行列出 " + "、".join(needed)
        messages = [HumanMessage(id="preview-turn", content=task), AIMessage(content="", additional_kwargs={
            "ndt_goal_progress": {"turn": "preview-turn", "goals": [{
                "id": "g1", "text": task, "need": "expert", "output": "report", "operation": "preview", "required_rows": needed,
            }]}
        }), AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "worker", "args": {"action": {
            "operation": "delegate", "expert": "ndt-report-writer", "task": task, "user_goal_ids": ["g1"],
        }}}]), ToolMessage(name="ndt_action", tool_call_id="worker", content=json.dumps({"state": "succeeded", "data": {
            "execution_status": "completed", "expert": "ndt-report-writer", "answer": body, "preview_sources": {},
            "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "delegation_id": "worker-delegation", "actions": actions},
        }}))]
        reply = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "delivery", "args": {
            "kind": "formal_document", "source_call_ids": ["worker"], "answer": body,
        }}])
        ndt.preview_only = True
        middleware = FormalDraftDelegationMiddleware(operations=ndt, mode="report")
        await record_handoffs(middleware, messages)
        response = await middleware.awrap_model_call(
            ModelRequest(model=None, messages=messages, tools=[ndt.tool(allowed_operations={"delegate", "plan"})]),
            AsyncMock(return_value=ModelResponse(result=[reply])),
        )
        final = response.result[-1]
        outcome, = final.additional_kwargs["ndt_delivery"]["goals"]
        assert "{{ndt_demo_result:" not in final.text
        if accepted:
            assert outcome["status"] == "completed"
            assert re.search(r'preview="[a-f0-9]{32}"', final.text)
            assert "10.20" in final.text
        else:
            assert outcome["status"] == "gap"
            assert "缺少指定编号" in final.text and "ADDED-P04" in final.text
            assert 'preview="' not in final.text

    asyncio.run(run())


def test_preview_save_preserves_immutable_inputs_and_checks_scope(ndt, gateway):
    source = upload(gateway, raw=RAW, filename="reads.csv").json()
    projects = ndt.datasets.projects
    report_thread = "preview-report"

    async def prepare():
        plan = await projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(kind="plan", title="教学方案", content="合成读数"), idempotency_key="test-preview-plan")
        plan_version = await projects.get_current_deliverable_version(plan.deliverable_id)
        draft = await projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(kind="report", title="原稿", content="原始正文"), idempotency_key="test-preview-base")
        data = NdtTools(ndt.datasets, ndt.sf, thread_id="different-data-thread", project_id=ndt.project_id,
                        expert_role="ndt-data-analyst", assigned_operations=["demo_calculate"])
        calculated = await data.execute({"operation": "demo_calculate", "request": {
            "dataset_id": source["dataset_id"], "dataset_version": source["version"], "raw_sha256": source["raw_sha256"],
            "input_format": "pile-round-trip-csv-v1", "source_plan_version_id": plan_version.version_id,
        }})
        assert calculated["state"] == "succeeded", calculated
        result = calculated["data"]["demo_result_id"]
        report = NdtTools(ndt.datasets, ndt.sf, thread_id=report_thread, project_id=ndt.project_id,
                          preview_only=True, expert_role="ndt-report-writer")
        first = await report.execute({"operation": "demo_result_read", "demo_result_id": result, "limit": 1})
        tail = await report.execute({"operation": "demo_result_read", "demo_result_id": result, "offset": 1})
        base = await report.execute({"operation": "draft_read", "deliverable_id": draft.deliverable_id})
        async with ndt.sf() as session:
            observed = (await session.scalars(select(NdtActionRow).where(
                NdtActionRow.action_id.in_([item["action_id"] for item in (first, tail, base)]),
            ))).all()
            actions = [dict(action_id=a.action_id, operation=a.operation, state=a.state, output_refs=a.references) for a in observed]
        selection = DocumentPreviewSources(base_report_action_id=base["action_id"])
        template = "# 教学报告\n\n" + first["data"]["report_table_marker"]
        with pytest.raises(ValueError, match="不完整"):
            await assemble_preview(ndt.sf, owner=ndt.owner, project=ndt.project_id, body=template,
                                   selection=selection, actions=[a for a in actions if a["action_id"] != tail["action_id"]])
        body, refs = await assemble_preview(ndt.sf, owner=ndt.owner, project=ndt.project_id, body=template,
                                           selection=selection, actions=actions)
        assert all(value in body for value in ("10.00", "10.40", "缺测", "10.20"))
        preview_id = await record_preview(ndt.sf, owner=ndt.owner, project=ndt.project_id, thread=report_thread,
                                          delegation="report-worker", digest=content_hash(body), references=refs)
        return preview_id, body, plan_version.version_id, result, draft.deliverable_id

    preview_id, body, plan_version, result, draft = asyncio.run(prepare())
    url = f"/api/ndt/projects/{ndt.project_id}/document-previews/{preview_id}"
    options = {"thread_id": report_thread, "operation": "update", "title": "根据演示更新原稿", "content": body}
    headers = {"Idempotency-Key": "preview-lineage-save"}
    assert gateway.client.get(url, params={"thread_id": "another-thread"}).status_code == 404
    assert gateway.client.get(url, params={"thread_id": report_thread}).json()["base_report_current"] is True
    denied = gateway.client.post(url + "/save", json={**options, "content": body.replace("10.40", "10.60")}, headers=headers)
    assert denied.status_code == 409, denied.text
    saved = gateway.client.post(url + "/save", json=options, headers=headers)
    assert saved.status_code == 200, saved.text
    receipt = saved.json()
    assert receipt["deliverable_id"] == draft and receipt["version"] == 2
    assert gateway.client.post(url + "/save", json=options, headers=headers).json() == receipt
    confirmed = gateway.client.get(url, params={"thread_id": report_thread}).json()
    assert confirmed["saved"] == receipt and confirmed["base_report_current"] is False
    versions = gateway.client.get(f"/api/ndt/deliverables/{draft}/versions").json()
    assert len(versions) == 2
    latest = next(v for v in versions if v["version_id"] == receipt["version_id"])
    original = next(v for v in versions if v["version"] == 1)
    assert latest["content"] == body and latest["content_hash"] == receipt["content_hash"]
    assert latest["source_plan_version_id"] == plan_version
    assert latest["demo_result_ids"] == [result] and not latest["published_result_ids"]
    assert latest["based_on_version_id"] == original["version_id"] and original["content"] == "原始正文"


def test_stale_preview_can_save_a_copy_after_its_base_has_changed(ndt, gateway):
    projects = ndt.datasets.projects
    thread, body = "preview-copy", "# 报告\n\n待核验。"

    async def prepare():
        original = await projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(kind="report", title="原稿", content="旧正文"), idempotency_key="original-copy")
        version = await projects.get_current_deliverable_version(original.deliverable_id)
        base = dict(deliverable_id=original.deliverable_id, version_id=version.version_id, version=version.version,
                    title=original.title, content_hash=version.content_hash)
        preview_id = await record_preview(ndt.sf, owner=ndt.owner, project=ndt.project_id, thread=thread, delegation="report-worker",
            digest=content_hash(body), references={"base_report": base, "source_plan_version_id": None,
                    "evidence_ref_ids": [], "demo_result_ids": [], "published_result_ids": []})
        return preview_id, base

    preview_id, base = asyncio.run(prepare())
    original = f"/api/ndt/deliverables/{base['deliverable_id']}"
    preview_route = f"/api/ndt/projects/{ndt.project_id}/document-previews/{preview_id}"
    assert gateway.client.get(preview_route, params={"thread_id": thread}).json()["base_report_current"] is True
    updated = gateway.client.patch(original, json={"expected_version": 1, "content": "较新的正文"}, headers={"Idempotency-Key": "advance"})
    assert updated.status_code == 200, updated.text
    preview = gateway.client.get(preview_route, params={"thread_id": thread}).json()
    assert preview["base_report"] == base and preview["base_report_current"] is False and preview["saved"] is None
    route = preview_route + "/save"
    input_fields = dict(thread_id=thread, title="新草稿", content=body)
    rejected = gateway.client.post(route, json={**input_fields, "operation": "update"}, headers={"Idempotency-Key": "stale"})
    assert rejected.status_code == 409, rejected.text
    saved = gateway.client.post(route, json={**input_fields, "operation": "create"}, headers={"Idempotency-Key": "copy"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["deliverable_id"] != base["deliverable_id"] and saved.json()["version"] == 1
    assert gateway.client.get(original).json()["content"] == "较新的正文"
    duplicate = gateway.client.post(route, json={**input_fields, "operation": "create"}, headers={"Idempotency-Key": "another-copy"})
    assert duplicate.status_code == 409, duplicate.text
