"""Report preflight before write approval; durable SQL and actual graph recovery."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.errors import GraphBubbleUp
from pydantic import ValidationError
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from test_ndt_phase_approvals import setup
from test_ndt_report_recovery import model_call
from test_ndt_report_validation import create
from test_ndt_result_references import seed_results, snapshot
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import NdtScopeMiddleware
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input, digest
from app.ndt.models import NdtPublishedAnalysisResultRow
from app.ndt.delegation import DelegationTrace
from app.ndt.repositories import NdtIdempotencyConflict, NdtInvalidResultReference, NdtReportValidationError
from app.ndt.schemas import NdtDeliverablePatchRequest
from app.ndt.reports import report_recovery, unsupported_table_rows


@pytest.mark.parametrize("vendor,body,blocked", [
    ({"summary": "12条记录，10条完整；R11缺日期，R12缺备注。"}, "| R1-R10 | 已填写 | 已填写 |\n| R11 | 缺少 | 已填写 |\n| R12 | 已填写 | 缺少 |", True),
    ({"summary": "R11缺日期。"}, "| **R11** | 缺少 | 已填写 |", True),
    ({"records": [{"id": "R12", "date": "已填写"}]}, "| R11 | 缺少 | 已填写 |", True),
    ({"warnings": {"id": "R11"}, "provenance": {"id": "R11"}, "summary": "R11"}, "| R11 | 缺少 | 已填写 |", True),
    ({"records": [{"id": "R11", "date": "缺少", "note": "已填写"}]}, "| R11 | 缺少 | 已填写 |", False),
    ({"summary": "| R11 | 缺少 | 已填写 |"}, "| R11 | 缺少 | 已填写 |", False),
    ({"summary": "12条记录，10条完整。"}, "| 总记录数 | 12 |\n| 完整记录数 | 10 |", False),
    ({"summary": "12条记录，10条完整；R11缺日期。"}, "12条记录，10条完整；R11缺日期。", False),
])
def test_table_granularity_preflight_and_transaction(ndt, vendor, body, blocked):
    async def run():
        _, published, _ = await seed_results(ndt)
        async with ndt.sf() as session:
            row = await session.get(NdtPublishedAnalysisResultRow, published)
            row.snapshot_json = {**row.snapshot_json, "vendor_result": vendor}
            await session.commit()
        action = create([published], body)
        before = await snapshot(ndt)
        error = await ndt.preflight_report(action)
        assert await snapshot(ndt) == before
        result = await ndt.execute(action)
        if blocked:
            assert "unsupported_table_detail" in error.issues
            assert result["effect_status"] == "not_started"
            assert result["data"]["grounding_feedback"] == error.grounding_feedback
            assert error.grounding_feedback["table_lines"] == list(range(1, len(body.splitlines()) + 1))
            assert await snapshot(ndt) == before
            reviews = [{"status": "needs_revision", "issues": error.issues}]
            assert report_recovery(reviews)["route"] == "revise_body"
            assert report_recovery(reviews, repair_attempts=2)["route"] == "repair_limit"
        else:
            assert error is None and result["state"] == "succeeded"
    asyncio.run(run())


def test_table_scan_covers_full_body_and_feedback_is_bounded():
    from app.ndt.reports import table_grounding_feedback
    body = "前言\n" * 1000 + "\n".join(f"| R{i} | 已填写 |" for i in range(20))
    lines = unsupported_table_rows(body, [{"summary": "20条记录完整。"}])
    assert lines == list(range(1001, 1021))
    assert table_grounding_feedback(lines)["table_lines"] == lines[:12]
    assert table_grounding_feedback(lines)["truncated"] is True


def test_legacy_table_update_rechecks_inherited_body_before_new_version(ndt):
    from app.ndt.schemas import NdtDeliverableCreateRequest

    async def run():
        _, published, _ = await seed_results(ndt)
        saved = await ndt.datasets.projects.create_deliverable(ndt.project_id,
            NdtDeliverableCreateRequest(**create([published], "| R1-R10 | 已填写 | 已填写 |")["draft"]),
            idempotency_key="legacy-table")
        action = {"operation": "draft_update", "deliverable_id": saved.deliverable_id,
                  "draft": {"expected_version": 1, "title": "修订报告"}, "idempotency_key": "table-update"}
        before = await snapshot(ndt)
        assert "unsupported_table_detail" in (await ndt.preflight_report(action)).issues
        rejected = await ndt.execute(action)
        assert rejected["effect_status"] == "not_started" and await snapshot(ndt) == before
        action["draft"]["content"] = "请使用者按已确认来源补充检测结果。"
        action["idempotency_key"] = "table-corrected"
        assert (await ndt.execute(action))["data"]["version"] == 2
    asyncio.run(run())


def request(tool, action, call_id="write"):
    return SimpleNamespace(tool=tool, tool_call={"name": tool.name, "args": {"action": action}, "id": call_id},
                           runtime=None, state={})


@pytest.mark.parametrize("location,allowed", [("observed", True), ("warnings", False), ("provenance", False), ("disclaimer", False), ("missing", False)])
def test_activity_absence_requires_business_source_in_preflight_and_transaction(ndt, location, allowed):
    async def run():
        _, published, _ = await seed_results(ndt)
        phrase = "未使用检测设备。"
        async with ndt.sf() as session:
            row = await session.get(NdtPublishedAnalysisResultRow, published)
            vendor = {} if location == "missing" else {location: phrase}
            row.snapshot_json = {**row.snapshot_json, "vendor_result": vendor}
            await session.commit()
        action = create([published], phrase)
        before = await snapshot(ndt)
        error = await ndt.preflight_report(action)
        assert await snapshot(ndt) == before
        output = await ndt.execute(action)
        if allowed:
            assert error is None and output["state"] == "succeeded"
        else:
            assert isinstance(error, NdtReportValidationError) and "unsupported_activity_claim" in error.issues
            assert output["effect_status"] == "not_started" and output["data"]["grounding_feedback"]["phrases"] == ["未使用检测设备"]
            assert await snapshot(ndt) == before
    asyncio.run(run())


@pytest.mark.parametrize("text", ["未提供波形资料。", "项目登记方法不代表实际开展了检测活动。", "没有设备记录。"])
def test_information_gaps_are_not_claims_that_activity_did_not_occur(ndt, text):
    async def run():
        _, published, _ = await seed_results(ndt)
        assert await ndt.preflight_report(create([published], text)) is None
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["publication", "body", "reference", "wording", "grounding", "table"])
def test_rejection_precedes_approval_and_is_audited_once(ndt, tmp_path, monkeypatch, fault):
    async def run():
        accepted, published, _ = await seed_results(ndt)
        action = create([] if fault == "publication" else [accepted if fault == "reference" else published],
                        "source_kind: private" if fault == "body" else "本次没有运行检测软件" if fault == "wording" else
                        "未开展实际检测活动。" if fault == "grounding" else "| R1-R10 | 已填写 | 已填写 |" if fault == "table" else "检测报告")
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        middleware = ApprovalMiddleware(control, child=child)
        handler = AsyncMock(side_effect=AssertionError("business write must not run"))
        trace = DelegationTrace("writer")
        call = request(tool, action)
        call.runtime = SimpleNamespace(context={"ndt_delegation_trace": trace})
        before = await snapshot(ndt)
        try:
            first = await middleware.awrap_tool_call(call, handler)
            data = json.loads(first.content)
            assert data["effect_status"] == "not_started" and data["state"] == "failed"
            assert (await ndt.trace())[0]["references"]["report_preflight"] is True
            assert await snapshot(ndt) == before and await store.list() == []
            assert child.info["stage_tool_calls"] == 1 and not child.info["successful_calls"]
            assert len(await ndt.trace()) == 1
            assert trace.snapshot()[0]["action_id"] == data["action_id"]
            assert trace.snapshot()[0]["output_refs"]["effect_status"] == "not_started"
            # Durable completed rejection is replayed before any new preflight/read/write.
            monkeypatch.setattr(ndt, "preflight_report", AsyncMock(side_effect=AssertionError("replayed check")))
            second = await middleware.awrap_tool_call(request(tool, action), handler)
            assert first.content == second.content and handler.await_count == 0
            assert child.info["stage_tool_calls"] == 1 and len(await ndt.trace()) == 1
            delivery = await ndt.report_delivery_from_messages([HumanMessage(content="报告"), first])
            assert delivery["status"] == "needs_revision"
            if fault == "wording":
                feedback = data["data"]["wording_feedback"]
                assert feedback["matches"][0]["text"] == "没有运行检测软件"
                assert delivery["reviews"][0]["wording_feedback"] == feedback
                assert trace.snapshot()[0]["output_refs"]["report_rejection"]["wording_feedback"] == feedback
            if fault in {"grounding", "table"}:
                feedback = data["data"]["grounding_feedback"]
                assert feedback.get("phrases") == ["未开展实际检测活动"] if fault == "grounding" else feedback["table_lines"] == [1]
                assert delivery["reviews"][0]["grounding_feedback"] == feedback
                assert trace.snapshot()[0]["output_refs"]["report_rejection"]["grounding_feedback"] == feedback
                assert delivery["recovery"]["route"] == "revise_body"
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_unpublished_report_stops_graph_without_save_or_stage_approval(ndt, tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        child.info["require_stage_report"] = True
        model = CaptureModel(responses=[model_call(create()), AIMessage(content="must not run")])
        before = await snapshot(ndt)
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child),
                    NdtScopeMiddleware(ndt, recover_context=False)], checkpointer=saver)
                result = await graph.ainvoke({"messages": [HumanMessage(content="保存报告")]},
                                            {"configurable": child.checkpoint_config()})
            assert not result.get("__interrupt__") and len(model.captured) == 1
            assert result["messages"][-1].additional_kwargs["report_recovery"]["route"] == "await_publication"
            assert await store.list() == [] and await snapshot(ndt) == before
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("bad_body", ["source_kind: private", "未开展实际检测活动。"])
def test_corrected_body_requires_one_approval_then_one_version(ndt, tmp_path, bad_body):
    async def run():
        _, published, _ = await seed_results(ndt)
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        model = CaptureModel(responses=[model_call(create([published], bad_body)),
            model_call(create([published], key="fixed"), "fixed"), AIMessage(content="已保存候选稿")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child),
                    NdtScopeMiddleware(ndt, recover_context=False)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                result = await graph.ainvoke({"messages": [HumanMessage(content="保存报告")]}, config)
                assert result["__interrupt__"] and len(model.captured) == 2
                assert (await snapshot(ndt))[0][1] == 0 and len(await store.list()) == 1
                row = control.pending()[0]
                assert row["proposal"]["reason_code"] == "major_operation"
                await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="allow")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            outputs = [json.loads(m.content) for m in result["messages"] if isinstance(m, ToolMessage)]
            assert not result.get("__interrupt__") and len(await store.list()) == 1
            assert outputs[0]["effect_status"] == "not_started" and outputs[1]["data"]["version"] == 1
            assert (await snapshot(ndt))[0][1] == 1
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("patch,issue", [
    ({"title": "修订标题"}, None), ({"published_result_ids": []}, "report_publication_required"),
    ({"expected_version": 2, "title": "修订"}, "saved_version_changed"), ({"title": "source_kind: private"}, "internal_fields_in_body"),
    ({"content": "正常正文。" * 5000 + " source_kind: private"}, "internal_fields_in_body"),
    ({"content": "正常正文。" * 5000 + " 未实施质量控制。"}, "unsupported_activity_claim"),
])
def test_update_checks_inherited_full_body_and_explicit_removal(ndt, patch, issue):
    async def run():
        _, published, _ = await seed_results(ndt)
        saved = await ndt.execute(create([published]))
        action = {"operation": "draft_update", "deliverable_id": saved["data"]["deliverable_id"],
                  "draft": {"expected_version": 1, **patch}, "idempotency_key": "update"}
        before = await snapshot(ndt)
        error = await ndt.preflight_report(action)
        if issue:
            assert isinstance(error, NdtReportValidationError) and issue in error.issues
        else:
            assert error is None
        assert await snapshot(ndt) == before
    asyncio.run(run())


@pytest.mark.parametrize("foreign", ["owner", "project", "unaccepted"])
def test_preflight_rejects_out_of_scope_references(ndt, foreign):
    async def run():
        _, published, _ = await seed_results(ndt, **({"owner": "other"} if foreign == "owner" else
            {"project": "other"} if foreign == "project" else {"accepted": False}))
        assert isinstance(await ndt.preflight_report(create([published])), NdtInvalidResultReference)
    asyncio.run(run())


def test_approval_resume_rechecks_after_restart_without_another_proposal(ndt, tmp_path):
    async def run():
        _, published, _ = await seed_results(ndt)
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        model = CaptureModel(responses=[model_call(create([published])), model_call(create(key="missing"), "missing")])
        config = {"configurable": child.checkpoint_config()}
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child),
                    NdtScopeMiddleware(ndt, recover_context=False)], checkpointer=saver)
                result = await graph.ainvoke({"messages": [HumanMessage(content="保存报告")]}, config)
                assert result["__interrupt__"]
            await control.finish_segment()
            row = (await store.list())[0]
            await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="allow")
            async with ndt.sf() as session:
                await session.execute(delete(NdtPublishedAnalysisResultRow).where(NdtPublishedAnalysisResultRow.published_result_id == published))
                await session.commit()
            snapshot_before = await snapshot(ndt)
            saved = await store.snapshot()
            restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
            await restored.refresh()
            child = await restored.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(restored, child=child),
                    NdtScopeMiddleware(ndt, recover_context=False)], checkpointer=saver)
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
            output = json.loads(next(m.content for m in result["messages"] if isinstance(m, ToolMessage)))
            assert output["effect_status"] == "not_started" and (await ndt.trace())[0]["references"]["report_preflight"]
            assert not result.get("__interrupt__") and len(await store.list()) == 1
            assert await snapshot(ndt) == snapshot_before
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_transaction_rechecks_after_successful_preflight(ndt):
    async def run():
        _, published, _ = await seed_results(ndt)
        action = create([published])
        assert await ndt.preflight_report(action) is None
        async with ndt.sf() as session:
            await session.execute(delete(NdtPublishedAnalysisResultRow).where(NdtPublishedAnalysisResultRow.published_result_id == published))
            await session.commit()
        before = await snapshot(ndt)
        output = await ndt.execute(action)
        assert output["error_code"] == "invalid_result_reference" and output["effect_status"] == "not_started"
        assert await snapshot(ndt) == before
    asyncio.run(run())


def test_existing_idempotency_outcome_is_preserved_and_conflict_stays_conflict(ndt):
    async def run():
        _, published, _ = await seed_results(ndt)
        action = create([published])
        saved = await ndt.execute(action)
        deliverable_id = saved["data"]["deliverable_id"]
        update_action = {"operation": "draft_update", "deliverable_id": deliverable_id,
                         "draft": {"expected_version": 1, "title": "已修订"}, "idempotency_key": "update"}
        updated = await ndt.execute(update_action)
        assert updated["data"]["version"] == 2
        assert await ndt.preflight_report(update_action) is None  # old expected_version belongs to an existing outcome
        replay = await ndt.execute(update_action)
        assert replay["state"] == "succeeded" and replay["data"]["version"] == 2
        changed = {**update_action, "draft": {"expected_version": 1, "published_result_ids": []}}
        assert await ndt.preflight_report(changed) is None
        with pytest.raises(NdtIdempotencyConflict):
            await ndt.datasets.projects.update_deliverable(deliverable_id,
                NdtDeliverablePatchRequest(**changed["draft"]), idempotency_key="update", enforce_report_policy=True)
        # Preserve the existing tool-level unknown-effect classification, not a new not_started claim.
        conflict = await ndt.execute(changed)
        assert conflict["error_code"] == "tool_failed" and conflict["effect_status"] == "unknown"
        assert (await snapshot(ndt))[0][1] == 2
    asyncio.run(run())


@pytest.mark.parametrize("state", ["started", "unknown"])
def test_uncertain_receipt_uses_original_recovery_before_preflight(ndt, tmp_path, monkeypatch, state):
    async def run():
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        call = request(tool, create())
        await store.record_call(digest([store.run_id, child.phase_id, "write"]), phase_id=child.phase_id,
            tool_name=tool.name, arguments_hash=digest(call.tool_call["args"]), state=state)
        monkeypatch.setattr(ndt, "preflight_report", AsyncMock(side_effect=AssertionError("uncertain effect relabelled")))
        handler = AsyncMock(side_effect=AssertionError("write repeated"))
        try:
            # Interrupt needs a graph task; the durable proposal is created before that error.
            with pytest.raises((GraphBubbleUp, RuntimeError)):
                await ApprovalMiddleware(control, child=child).awrap_tool_call(call, handler)
            assert control.pending()[0]["proposal"]["reason_code"] == "unknown_result"
            assert handler.await_count == 0 and ndt.preflight_report.await_count == 0
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_unexpected_preflight_error_is_not_a_safe_rejection_or_an_approval(ndt, tmp_path, monkeypatch):
    async def run():
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        monkeypatch.setattr(ndt.datasets.projects, "preflight_report", AsyncMock(side_effect=RuntimeError("database unavailable")))
        handler = AsyncMock()
        try:
            with pytest.raises(RuntimeError, match="database unavailable"):
                await ApprovalMiddleware(control, child=child).awrap_tool_call(request(tool, create()), handler)
            assert await store.list() == [] and await ndt.trace() == [] and handler.await_count == 0
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_rollback_failure_cannot_be_mislabelled_as_known_rejection(ndt, monkeypatch):
    async def run():
        monkeypatch.setattr(AsyncSession, "rollback", AsyncMock(side_effect=RuntimeError("rollback failed")))
        with pytest.raises(RuntimeError, match="rollback failed"):
            await ndt.preflight_report(create())
        assert await ndt.trace() == []
    asyncio.run(run())


def test_expert_schema_blocks_unavailable_write_before_preflight(ndt, tmp_path, monkeypatch):
    async def run():
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_read"})
        child = await control.child(key="reviewer", assignment="只读复核", tools=[tool.name], operations=ndt)
        check = AsyncMock(side_effect=AssertionError("write check outside role"))
        monkeypatch.setattr(ndt, "preflight_report", check)
        try:
            with pytest.raises(ValidationError):
                await ApprovalMiddleware(control, child=child).awrap_tool_call(request(tool, create()), AsyncMock())
            assert check.await_count == 0 and await store.list() == []
            assert "preflight_error" not in json.dumps(tool.args_schema.model_json_schema())
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_plan_keeps_original_approval_path(ndt, tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        action = create()
        action["draft"]["kind"] = "plan"
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="planner", assignment="保存方案", tools=[tool.name], operations=ndt)
        try:
            assert await ndt.preflight_report(action) is None
            with pytest.raises((GraphBubbleUp, RuntimeError)):
                await ApprovalMiddleware(control, child=child).awrap_tool_call(request(tool, action), AsyncMock())
            assert control.pending()[0]["proposal"]["reason_code"] == "major_operation"
            assert await ndt.trace() == []
        finally:
            await engine.dispose()
    asyncio.run(run())
