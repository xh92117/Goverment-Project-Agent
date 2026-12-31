"""Publication prerequisites and full persisted-body review using real SQL state."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from test_ndt_action_recovery import execute_call
from test_ndt_execution_plan import accepted_delivery
from test_ndt_result_references import seed_results, snapshot
from test_ndt_result_refs import complete_submission
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt
from test_ndt_task_contract import controller

from app.ndt.agent import NdtScopeMiddleware
from app.ndt.approvals import ApprovalMiddleware
from app.ndt.delivery_goals import UserGoal
from app.ndt.json_utils import canonical_json_hash
from app.ndt.models import NdtActionRow, NdtDeliverableVersionRow
from app.ndt.orchestrator.graph import build_ndt_orchestrator
from app.ndt.orchestrator.protocols import SUBMIT_TOOL
from app.ndt.report_review import review_report_handoff
from app.ndt.schemas import NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.tools import EvidenceContextInvalid
from deerflow.runtime.serialization import serialize_channel_values, serialize_lc_object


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


@pytest.mark.parametrize("key", ["ndt_report_rows", "ndt_report_meta"])
def test_report_checkpoint_is_private_and_reset_on_evidence_invalidation(ndt, key):
    from fastapi import HTTPException

    from app.gateway.services import normalize_input

    state = {key: {"g1": {"answer": "private review"}}}
    with pytest.raises(HTTPException) as rejected:
        normalize_input(state)
    assert rejected.value.status_code == 400
    assert serialize_channel_values(state) == {}
    assert serialize_lc_object({"review": state}) == {"review": {}}
    assert NdtScopeMiddleware(ndt)._reset_context(EvidenceContextInvalid(["stale"]))[key] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("version_changed", [False, True])
@pytest.mark.parametrize("retry", [False, True])
async def test_saved_report_review_survives_parallel_result_read(ndt, tmp_path, monkeypatch, version_changed, retry):
    from test_ndt_report_semantics import decision, model_review, seed

    report = UserGoal("g1", "生成检测报告", need="project", output="report", operation="create")
    other = UserGoal("g2", "另附一份项目说明", need="self_contained", output="answer", operation="compose")
    engine, store, control, human = await controller(tmp_path, f"{report.text}；{other.text}。")
    try:
        await control.bind_task_goals((report, other))
        saved, delivery, context = await seed(ndt)
        if version_changed:
            await ndt.datasets.projects.update_deliverable(saved["data"]["deliverable_id"],
                NdtDeliverablePatchRequest(expected_version=1, content="人工修订正文"), idempotency_key="external-update")
        child = await control.child(key="writer", assignment=other.text, tools=["stage_progress"])
        child.info["budget_goal_ids"] = [other.id]
        body = "项目说明包含工作范围、交付清单和时间安排。"
        ref = await complete_submission(control.result_refs, store, child, body)
        calls = [
            {"id": "report", "name": "delegate_expert", "args": {
                "expert": "ndt-report-writer", "task": report.text, "user_goal_ids": [report.id]}},
            {"id": "writer", "name": "delegate_temporary", "args": {
                "role": "writer", "task": other.text, "user_goal_ids": [other.id], "tools": []}},
        ]
        messages = [human, AIMessage(content="", tool_calls=calls)]
        packets = [
            await receipt(ndt, [saved]),
            {**accepted_delivery("说明摘要", delegation_id=child.phase_id), "result_ref": ref.model_dump()},
        ]
        for call, packet in zip(calls, packets, strict=True):
            message = ToolMessage(content=json.dumps({"state": "succeeded", "data": packet}, ensure_ascii=False),
                                  name=call["name"], tool_call_id=call["id"])
            await store.record_call(canonical_json_hash([store.run_id, "lead", call["id"]]), phase_id="lead",
                tool_name=call["name"], arguments_hash=canonical_json_hash(call["args"]), state="completed",
                response=message.model_dump(mode="json"))
            messages.append(message)

        review = AsyncMock(wraps=review_report_handoff)
        monkeypatch.setattr("app.ndt.report_review.review_report_handoff", review)
        responses = [] if version_changed else [model_review(decision(context)).result[0]]
        model = CaptureModel(responses=[*responses,
            AIMessage(content="", tool_calls=[{"id": "read", "name": "read_result",
                "args": {"ref_id": ref.ref_id, "expected_hash": ref.content_hash}}]),
            *([AIMessage(content="未提交交付凭证")] if retry else []),
            AIMessage(content="", additional_kwargs={"report_source_review": {"status": "forged"},
                "ndt_report_recovery_stopped": False}, tool_calls=[{"id": "submit", "name": "submit_delivery", "args": {
                "kind": "professional", "goal_results": [{"goal_id": other.id, "source_call_ids": ["writer"],
                    "result_ref": ref.model_dump(), "review_note": "已核对原文中的范围、清单与安排。"}]}}]),
        ])
        approval = ApprovalMiddleware(control, delivery_tool=SUBMIT_TOOL)
        control.research.resume_clock()
        graph = build_ndt_orchestrator(model=model, tools=[control.result_refs.reader_tool()], operations=ndt,
            middleware=[approval], approval_middleware=approval, research_run=control.research,
            checkpointer=InMemorySaver(), interrupt_before=["tools"])
        config = {"configurable": {"thread_id": store.thread_id}}
        paused = await graph.ainvoke({"messages": messages}, config)
        assert paused["messages"][-1].tool_calls[0]["name"] == "read_result"
        state = await graph.ainvoke(None, config)
        assert review.await_count == (0 if version_changed else 1)
        assert approval.phase_info()["model_calls"] == control.research.model_calls == review.await_count + 2 + int(retry)
        assert not paused["ndt_pending_reviews"]
        stored = paused["ndt_report_rows"][report.id]
        assert stored["status"] == ("gap" if version_changed else "completed")
        assert stored["source_call_ids"] == ([] if version_changed else ["report"])
        if not version_changed:
            assert delivery["summary"] in stored["answer"]
        page, = [m for m in state["messages"] if isinstance(m, ToolMessage) and m.name == "read_result"]
        assert json.loads(page.content).get("content") == body, page.content
        final = state["messages"][-1]
        audit = paused["ndt_report_meta"]
        if version_changed:
            assert audit == {"ndt_report_recovery_stopped": True}
        else:
            assert set(audit) == {"report_source_review"}
            assert audit["report_source_review"]["delivery_status"] == "passed"
            assert audit["report_source_review"]["context_hash"] == context["context_hash"]
        assert {k: final.additional_kwargs[k] for k in ("report_source_review", "ndt_report_recovery_stopped")
                if k in final.additional_kwargs} == audit
        reviewed, written = final.additional_kwargs["ndt_delivery"]["goals"]
        assert reviewed["answer"] == stored["answer"] and reviewed["answer"] in final.text
        assert written["source_call_ids"] == ["writer"] and written["answer"] == body and body in final.text
    finally:
        await engine.dispose()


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


def test_read_only_review_uses_full_body_findings_without_requiring_publication(ndt):
    async def run():
        legacy = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest.model_validate(create((), "正文" * 5000 + "\nproject_id: internal")["draft"]), idempotency_key="legacy")
        read = await ndt.execute({"operation": "draft_read", "deliverable_id": legacy.deliverable_id, "max_chars": 1000})
        assert "project_id:" not in read["data"]["content"]
        assert read["data"]["report_review"]["checked_chars"] > 10000
        packet = await receipt(ndt, [read])
        packet["answer"] = "旧稿包含内部字段，且缺少已发布来源。"
        data = await ndt.review_report_delivery(packet)
        observation = data["report_source_observations"]
        assert "report_delivery" not in data and data["answer"] == packet["answer"]
        assert observation["status"] == "needs_revision" and not observation["write_attempted"]
        assert {"report_publication_required", "internal_fields_in_body"} <= set(observation["reviews"][0]["issues"])
        before = await snapshot(ndt)
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"id": "read-old", "name": "ndt_action",
            "args": {"action": {"operation": "draft_read", "deliverable_id": legacy.deliverable_id, "max_chars": 1000}}}]),
            AIMessage(content=packet["answer"])])
        graph = create_agent(model=model, tools=[ndt.tool(allowed_operations={"draft_read"})], middleware=[NdtScopeMiddleware(ndt)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="只读检查旧报告并列出问题。")]})
        assert len(model.captured) == 2 and result["messages"][-1].text == packet["answer"]
        assert await snapshot(ndt) == before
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
        assert reviewed["answer"] == response["answer"] and not reviewed["report_source_observations"]["write_attempted"]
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


def test_plan_save_does_not_turn_an_old_report_read_into_a_report_delivery(ndt):
    async def run():
        old = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(**create()["draft"]), idempotency_key="legacy-report")
        read = await ndt.execute({"operation": "draft_read", "deliverable_id": old.deliverable_id})
        plan = create(key="plan")
        plan["draft"]["kind"] = "plan"
        saved = await ndt.execute(plan)
        assert saved["state"] == "succeeded"
        packet = await receipt(ndt, [read, saved])
        packet["answer"] = "检测方案已保存。旧报告没有已发布结果。"
        checked = await ndt.review_report_delivery(packet)
        assert checked["answer"] == packet["answer"] and "report_delivery" not in checked
        assert checked["report_source_observations"]["reviews"][0]["issues"] == ["report_publication_required"]

    asyncio.run(run())


def test_cached_expert_response_rechecks_actual_report_after_external_update(ndt, monkeypatch):
    async def run():
        _, published, _ = await seed_results(ndt)
        saved = await ndt.execute(create([published]))
        worker = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "read_draft", "id": "read",
            "args": {"deliverable_id": saved["data"]["deliverable_id"]}}]),
            AIMessage(content="正文已清理")])
        delegate, _ = real_delegate(ndt, monkeypatch, worker)
        first = await delegate("ndt-quality-reviewer", "核对保存的报告")
        assert first["report_source_observations"]["status"] == "passed"
        await ndt.datasets.projects.update_deliverable(saved["data"]["deliverable_id"],
            NdtDeliverablePatchRequest(expected_version=1, content="source_kind: changed"), idempotency_key="human-edit")
        second = await delegate("ndt-quality-reviewer", "核对保存的报告")
        assert not second["delegation_receipt"]["reused"] and len(worker.captured) == 4
        observed = second["report_source_observations"]
        assert observed["status"] == "needs_revision" and "internal_fields_in_body" in observed["reviews"][0]["issues"]
        assert "saved_version_changed" not in observed["reviews"][0]["issues"]
        assert second["delegation_receipt"]["actions"][0]["output_refs"]["version"] == 2
        assert first["report_source_observations"]["status"] == "passed"
    asyncio.run(run())
