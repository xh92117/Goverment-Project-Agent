"""Publication prerequisites and full persisted-body review using real SQL state."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from test_ndt_action_recovery import execute_call
from test_ndt_result_references import seed_results, snapshot
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.models import NdtActionRow, NdtDeliverableVersionRow
from app.ndt.planning import _assessment
from app.ndt.schemas import NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.tools import PlanNode


def create(published=(), content="合成检测报告。结论待工程复核。", key="report"):
    return {"operation": "draft_create", "idempotency_key": key,
            "draft": {"kind": "report", "title": "合成报告", "content": content, "published_result_ids": list(published)}}


async def receipt(ndt, results):
    async with ndt.sf() as session:
        rows = [await session.get(NdtActionRow, result["action_id"]) for result in results]
    return {"execution_status": "completed", "answer": "正文已清理，报告正式通过。",
            "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed",
                "verification": {"status": "tool_verified"}, "actions": [
                    {"operation": row.operation, "state": row.state, "output_refs": row.references} for row in rows]}}


@pytest.mark.parametrize("case", ["no_publication", "raw_fallback", "unpublished_lineage", "internal_field", "actual_id"])
def test_prewrite_rejection_is_atomic_and_correctable(ndt, case):
    async def run():
        accepted, published, _ = await seed_results(ndt)
        action = create([published])
        expected = "report_publication_required"
        if case in {"no_publication", "raw_fallback"}:
            action["draft"]["published_result_ids"] = []
            if case == "raw_fallback":
                action["draft"]["analysis_result_ids"] = [accepted]
        elif case == "unpublished_lineage":
            other, _, _ = await seed_results(ndt)
            action["draft"]["analysis_result_ids"] = [other]
            expected = "unpublished_analysis_in_report"
        elif case == "internal_field":
            action["draft"]["content"] = "正文" * 5000 + "\nsource_kind: synthetic_accepted_history"
            expected = "internal_fields_in_body"
        else:
            action["draft"]["content"] += published
            expected = "internal_identifiers_in_body"
        before = await snapshot(ndt)
        bad = await execute_call(ndt, action, "bad-report")
        assert (bad["error_code"], bad["effect_status"]) == ("report_validation_failed", "not_started")
        assert expected in bad["data"]["issues"] and await snapshot(ndt) == before
        replay = await execute_call(ndt, action, "bad-report")
        assert replay["effect_status"] == "not_started" and await snapshot(ndt) == before
        rejected = await ndt.review_report_delivery(await receipt(ndt, [bad]))
        assert rejected["report_delivery"]["status"] == "needs_revision"
        good = await execute_call(ndt, create([published]), "corrected-report")
        assert good["state"] == "succeeded" and good["data"]["report_review"]["status"] == "passed", good
        checked = await ndt.review_report_delivery(await receipt(ndt, [bad, good]))
        assert checked["report_delivery"]["status"] == "passed"
        assert "正文已清理" not in checked["answer"] and "不代表" in checked["answer"]
    asyncio.run(run())


@pytest.mark.parametrize("patch", [{"title": "新标题"}, {"content": "干净正文"}, {"published_result_ids": []}])
def test_legacy_report_requires_publication_on_agent_update(ndt, patch):
    async def run():
        _, published, _ = await seed_results(ndt)
        service = ndt.datasets.projects
        legacy = await service.create_deliverable(ndt.project_id, NdtDeliverableCreateRequest.model_validate(create()["draft"]), idempotency_key="legacy")
        before = await snapshot(ndt)
        result = await ndt.execute({"operation": "draft_update", "deliverable_id": legacy.deliverable_id,
            "draft": {"expected_version": 1, **patch}, "idempotency_key": "update"})
        assert result["error_code"] == "report_validation_failed" and await snapshot(ndt) == before
        corrected = await ndt.execute({"operation": "draft_update", "deliverable_id": legacy.deliverable_id,
            "draft": {"expected_version": 1, "published_result_ids": [published]}, "idempotency_key": "update"})
        assert corrected["data"]["version"] == 2 and corrected["data"]["report_review"]["status"] == "passed"
    asyncio.run(run())


@pytest.mark.parametrize("delivery_mode", ["completed", "failed", "plan"])
def test_actual_full_body_overrides_worker_claim_and_blocks_plan(ndt, delivery_mode):
    async def run():
        _, published, _ = await seed_results(ndt)
        legacy = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest.model_validate(create([published], "正文" * 5000 + "\nproject_id: internal")["draft"]), idempotency_key="legacy")
        read = await ndt.execute({"operation": "draft_read", "deliverable_id": legacy.deliverable_id, "max_chars": 1000})
        assert "project_id:" not in read["data"]["content"]
        assert read["data"]["report_review"]["checked_chars"] > 10000
        data = await ndt.review_report_delivery(await receipt(ndt, [read]))
        assert data["report_delivery"]["status"] == "needs_revision" and "仍含内部字段" in data["answer"]
        node = PlanNode(node_id="report", worker="ndt-report-writer", task="复核", acceptance="ndt_action_verified", required_operations=["draft_read"])
        assert _assessment(node, {"state": "succeeded", "data": data})[:3] == ("blocked", False, "report_review_required")
        call = {"id": "delegate-report", "name": "ndt_action", "args": {"action": {"operation": "delegate"}}}
        tool_result = {"state": "failed", "delegation_receipt": data["delegation_receipt"]} if delivery_mode == "failed" else {"state": "succeeded", "data": data}
        if delivery_mode == "plan":
            call["args"]["action"]["operation"] = "plan"
            tool_result = {"state": "succeeded", "data": {"status": "blocked", "nodes": [
                {"state": "failed", "data": None}, {"state": "failed", "data": None, "delegation_receipt": data["delegation_receipt"]}]}}
        messages = [HumanMessage(content="更新报告"), AIMessage(content="", tool_calls=[call]),
                    ToolMessage(name="ndt_action", tool_call_id=call["id"], content=json.dumps(tool_result))]
        captured = []
        async def handler(request):
            captured.append(request)
            return ModelResponse(result=[AIMessage(content="报告正式通过，正文已清理。")])
        result = await FormalDraftDelegationMiddleware(operations=ndt).awrap_model_call(ModelRequest(model=None, messages=messages, tools=[]), handler)
        assert captured[0].model_settings["stream"] is False
        assert "正式通过" not in result.result[0].content and "仍含内部字段" in result.result[0].content
    asyncio.run(run())


@pytest.mark.parametrize("change", ["version", "hash", "read_failure"])
def test_handoff_rereads_persisted_version_and_never_repeats_write(ndt, monkeypatch, change):
    async def run():
        _, published, _ = await seed_results(ndt)
        saved = await ndt.execute(create([published]))
        response = await receipt(ndt, [saved])
        original = (await ndt.review_report_delivery(response))["report_delivery"]
        assert original["status"] == "passed"
        if change == "version":
            await ndt.datasets.projects.update_deliverable(saved["data"]["deliverable_id"],
                NdtDeliverablePatchRequest(expected_version=1, content="更改后的正文"), idempotency_key="external-update")
        elif change == "hash":
            async with ndt.sf() as session:
                await session.execute(update(NdtDeliverableVersionRow).where(
                    NdtDeliverableVersionRow.deliverable_version_id == saved["data"]["version_id"]).values(content="tampered"))
                await session.commit()
        else:
            monkeypatch.setattr(ndt.datasets.projects, "get_current_deliverable_version", AsyncMock(side_effect=RuntimeError("read unavailable")))
        before = await snapshot(ndt)
        result = await ndt.review_report_delivery(response)
        assert result["report_delivery"]["status"] == "needs_revision" and await snapshot(ndt) == before
        assert result["delegation_receipt"]["actions"][0]["state"] == "succeeded"
    asyncio.run(run())


def test_report_rollback_failure_is_unknown(ndt, monkeypatch):
    async def run():
        await seed_results(ndt)
        monkeypatch.setattr(AsyncSession, "rollback", AsyncMock(side_effect=RuntimeError("rollback failed")))
        result = await ndt.execute(create())
        assert result["error_code"] == "tool_failed" and result["effect_status"] == "unknown"
    asyncio.run(run())


def test_other_report_success_cannot_hide_bad_body_and_repair_clears_only_its_version(ndt):
    async def run():
        _, published, _ = await seed_results(ndt)
        legacy = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest.model_validate(create([published], "source_kind: private")["draft"]), idempotency_key="legacy")
        read = await ndt.execute({"operation": "draft_read", "deliverable_id": legacy.deliverable_id})
        good = await ndt.execute(create([published]))
        result = await ndt.review_report_delivery(await receipt(ndt, [read, good]))
        assert result["report_delivery"]["status"] == "needs_revision" and len(result["report_delivery"]["reviews"]) == 2
        fixed = await ndt.execute({"operation": "draft_update", "deliverable_id": legacy.deliverable_id,
            "draft": {"expected_version": 1, "content": "已修订业务正文"}, "idempotency_key": "repair"})
        checked = await ndt.review_report_delivery(await receipt(ndt, [read, good, fixed]))
        assert checked["report_delivery"]["status"] == "passed" and len(checked["report_delivery"]["reviews"]) == 2
    asyncio.run(run())


def test_valid_read_preserves_answer_and_unknown_write_cannot_be_hidden(ndt, monkeypatch):
    async def run():
        _, published, _ = await seed_results(ndt)
        saved = await ndt.execute(create([published]))
        read = await ndt.execute({"operation": "draft_read", "deliverable_id": saved["data"]["deliverable_id"]})
        response = await receipt(ndt, [read])
        response["answer"] = "报告标明结论仍待复核。"
        reviewed = await ndt.review_report_delivery(response)
        assert reviewed["answer"] == response["answer"] and not reviewed["report_delivery"]["write_attempted"]
        original = ndt.datasets.projects.update_deliverable
        monkeypatch.setattr(ndt.datasets.projects, "update_deliverable", AsyncMock(side_effect=RuntimeError("unconfirmed write")))
        failed = await ndt.execute({"operation": "draft_update", "deliverable_id": saved["data"]["deliverable_id"],
            "draft": {"expected_version": 1, "content": "changed"}, "idempotency_key": "unknown-update"})
        monkeypatch.setattr(ndt.datasets.projects, "update_deliverable", original)
        corrected = await ndt.execute(create([published], key="another-report"))
        result = await ndt.review_report_delivery(await receipt(ndt, [saved, failed, read, corrected]))
        assert failed["effect_status"] == "unknown" and result["report_delivery"]["status"] == "needs_revision"
        assert "尚不确定" in result["answer"]
    asyncio.run(run())


def test_plan_draft_is_not_subject_to_report_review(ndt, monkeypatch):
    async def run():
        plan = create()
        plan["draft"]["kind"] = "plan"
        saved = await ndt.execute(plan)
        response = await receipt(ndt, [saved])
        monkeypatch.setattr(ndt.datasets.projects, "get_deliverable", AsyncMock(side_effect=RuntimeError("unavailable")))
        assert await ndt.review_report_delivery(response) == response
    asyncio.run(run())


def test_cached_expert_response_rechecks_actual_report_after_external_update(ndt, monkeypatch):
    async def run():
        _, published, _ = await seed_results(ndt)
        saved = await ndt.execute(create([published]))
        worker = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "read",
            "args": {"action": {"operation": "draft_read", "deliverable_id": saved["data"]["deliverable_id"]}}}]),
            AIMessage(content="正文已清理")])
        delegate, _ = real_delegate(ndt, monkeypatch, worker)
        first = await delegate("ndt-quality-reviewer", "核对保存的报告")
        assert first["report_delivery"]["status"] == "passed"
        await ndt.datasets.projects.update_deliverable(saved["data"]["deliverable_id"],
            NdtDeliverablePatchRequest(expected_version=1, content="source_kind: changed"), idempotency_key="human-edit")
        second = await delegate("ndt-quality-reviewer", "核对保存的报告")
        assert second["delegation_receipt"]["reused"] and len(worker.captured) == 2
        assert second["report_delivery"]["status"] == "needs_revision" and "仍含内部字段" in second["answer"]
        assert first["report_delivery"]["status"] == "passed"  # No mutation of the original cached response.
    asyncio.run(run())
