"""Report failure routing through real SQL audits, graph checkpoints and approvals."""
import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import update
from test_ndt_action_recovery import execute_call
from test_ndt_phase_approvals import setup
from test_ndt_report_validation import create
from test_ndt_result_references import seed_results, snapshot
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import NdtScopeMiddleware
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input
from app.ndt.models import NdtActionRow, NdtPublishedAnalysisResultRow
from app.ndt.reports import report_recovery
from app.ndt.research import ResearchMiddleware, ResearchRun
from app.ndt.schemas import NdtDeliverablePatchRequest
from deerflow.config.subagents_config import ResearchBudgetConfig
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.journal import RunJournal


def tool_message(result, call_id="call"):
    return ToolMessage(name="ndt_action", tool_call_id=call_id, content=json.dumps(result))


def model_call(action, call_id="write"):
    return AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": call_id, "args": {"action": action}}])


@pytest.mark.parametrize("issue,route,automatic", [
    ("report_publication_required", "await_publication", False),
    ("unpublished_analysis_in_report", "await_publication", False),
    ("source_revalidation_required", "review_sources", False),
    ("published_lineage_unavailable", "review_sources", False),
    ("report_effect_unknown", "verify_saved_state", False),
    ("content_hash_mismatch", "verify_saved_state", False),
    ("internal_fields_in_body", "revise_body", True),
    ("invalid_result_reference", "correct_references", True),
    ("saved_version_changed", "reread_version", True),
])
def test_recovery_routes(issue, route, automatic):
    recovery = report_recovery([{"status": "needs_revision", "issues": [issue]}])
    assert (recovery["route"], recovery["automatic_repair_allowed"]) == (route, automatic)


@pytest.mark.parametrize("packet", ["direct", "delegate", "failed_delegate", "plan"])
def test_parent_stops_from_scoped_audit_without_another_model_call(ndt, packet):
    async def run():
        bad = await execute_call(ndt, create(), "unpublished")
        receipt = {"actions": [{"action_id": bad["action_id"], "state": "succeeded", "output_refs": {}}]}
        # Claimed success cannot override the persisted rejection.
        output = {"direct": bad, "delegate": {"data": {"delegation_receipt": receipt}},
                  "failed_delegate": {"state": "failed", "data": None, "delegation_receipt": receipt},
                  "plan": {"data": {"nodes": [{"state": "failed", "data": None},
                      {"state": "failed", "delegation_receipt": receipt}]}}}[packet]
        model = CaptureModel(responses=[AIMessage(content="should not run")])
        graph = create_agent(model, tools=[], middleware=[NdtScopeMiddleware(ndt)])
        state = await graph.ainvoke({"messages": [HumanMessage(content="生成报告"), tool_message(output)]})
        assert model.captured == []
        answer = state["messages"][-1]
        assert answer.additional_kwargs["ndt_report_recovery_stopped"]
        assert answer.additional_kwargs["report_recovery"]["route"] == "await_publication"
        assert "自行发布" in answer.content and "已停止" in answer.content
        assert (await ndt.report_delivery_from_messages([tool_message(output),
            HumanMessage(content="内部阶段继续", name="stage_authorization")]))["recovery"]["route"] == "await_publication"
        assert await ndt.report_delivery_from_messages([tool_message(output), HumanMessage(content="新一轮确认")]) is None
    asyncio.run(run())


def test_incomplete_source_stops_after_one_saved_version(ndt):
    async def run():
        _, published, _ = await seed_results(ndt)
        async with ndt.sf() as session:
            await session.execute(update(NdtPublishedAnalysisResultRow).where(
                NdtPublishedAnalysisResultRow.published_result_id == published).values(snapshot_json={}))
            await session.commit()
        model = CaptureModel(responses=[model_call(create([published])), AIMessage(content="should not run")])
        graph = create_agent(model, tools=[ndt.tool(allowed_operations={"draft_create"})], middleware=[NdtScopeMiddleware(ndt)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="保存报告")]})
        assert len(model.captured) == 1
        assert result["messages"][-1].additional_kwargs["report_recovery"]["route"] == "review_sources"
        assert "修改正文不能" in result["messages"][-1].content
        assert (await snapshot(ndt))[0][1] == 1
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["body", "unknown"])
def test_repair_retains_write_approval_and_unknown_retains_verification(ndt, tmp_path, monkeypatch, fault):
    async def run():
        _, published, _ = await seed_results(ndt)
        engine, store, control = await setup(tmp_path)
        # Simulate an earlier successful check: the write transaction remains authoritative.
        monkeypatch.setattr(ndt.datasets.projects, "preflight_report", AsyncMock())
        if fault == "unknown":
            monkeypatch.setattr(ndt.datasets.projects, "create_deliverable", AsyncMock(side_effect=RuntimeError("response lost")))
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        model = CaptureModel(responses=[model_call(create([published], "source_kind: synthetic")),
            model_call(create([published], key="fixed"), "repair"), AIMessage(content="候选稿")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child),
                    NdtScopeMiddleware(ndt, recover_context=False)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                result = await graph.ainvoke({"messages": [HumanMessage(content="保存报告")]}, config)
                row = control.pending()[0]
                assert result["__interrupt__"] and row["proposal"]["reason_code"] == "major_operation"
                await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="write")
                await control.refresh()
                result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                row = control.pending()[0]
                assert result["__interrupt__"] and (await snapshot(ndt))[0][1] == 0
                if fault == "unknown":
                    assert row["proposal"]["reason_code"] == "unknown_result" and len(model.captured) == 1
                    assert {o["id"] for o in row["proposal"]["options"]} == {"adjust", "stop"}
                else:
                    assert row["proposal"]["reason_code"] == "major_operation" and len(model.captured) == 2
                    await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="repair")
                    await control.refresh()
                    result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                    assert not result.get("__interrupt__") and (await snapshot(ndt))[0][1] == 1
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_child_restart_stops_after_approved_rejection_without_stage_approval(ndt, tmp_path, monkeypatch):
    async def run():
        # Exercise the transaction-time rejection after a previously passed check.
        monkeypatch.setattr(ndt.datasets.projects, "preflight_report", AsyncMock())
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        child.info["require_stage_report"] = True
        model = CaptureModel(responses=[model_call(create()), model_call(create(key="repeat"), "repeat")])
        config = {"configurable": child.checkpoint_config()}
        before = await snapshot(ndt)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child),
                NdtScopeMiddleware(ndt, recover_context=False)], checkpointer=saver)
            paused = await graph.ainvoke({"messages": [HumanMessage(content="保存报告")]}, config)
            assert paused["__interrupt__"] and await snapshot(ndt) == before
            assert await child.saved(graph, config)
        await control.finish_segment()
        row = (await store.list())[0]
        await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="allow-write")
        saved = await store.snapshot()
        restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        await restored.refresh()
        child = await restored.child(key="writer", assignment="保存报告", tools=[tool.name], operations=ndt)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(restored, child=child),
                NdtScopeMiddleware(ndt, recover_context=False)], checkpointer=saver)
            finished = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
        assert not finished.get("__interrupt__") and len(model.captured) == 1
        assert finished["messages"][-1].additional_kwargs["ndt_report_recovery_stopped"]
        assert len(await store.list()) == 1 and not restored.pending()
        assert not child.info.get("report_requested") and await snapshot(ndt) == before
        await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("repair", ["clean", "repeat", "wrong_id"])
def test_correctable_failure_allows_one_repair_and_counts_unique_writes(ndt, repair):
    async def run():
        accepted, published, _ = await seed_results(ndt)
        bad = create([accepted] if repair == "wrong_id" else [published],
                     content="合成报告" if repair == "wrong_id" else "source_kind: private", key="first")
        fixed = create([published], content="合成检测报告。待工程复核。" if repair != "repeat" else "source_kind: private", key="second")
        model = CaptureModel(responses=[model_call(bad), model_call(fixed, "repair"), AIMessage(content="done")])
        graph = create_agent(model, tools=[ndt.tool(allowed_operations={"draft_create"})], middleware=[NdtScopeMiddleware(ndt)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="保存合成报告")]})
        tools = [m for m in result["messages"] if isinstance(m, ToolMessage)]
        checked = await ndt.report_delivery_from_messages(result["messages"] + tools)
        if repair == "repeat":
            assert len(model.captured) == 2 and checked["recovery"]["route"] == "repair_limit"
            assert checked["recovery"]["repair_attempts"] == 2
            assert result["messages"][-1].additional_kwargs["ndt_report_recovery_stopped"]
        else:
            assert len(model.captured) == 3 and checked["status"] == "passed"
            assert json.loads(tools[-1].content)["data"]["version"] == 1
    asyncio.run(run())


@pytest.mark.parametrize("scope", ["owner", "project_id", "thread_id", "missing"])
def test_foreign_or_missing_audit_cannot_stop_turn(ndt, scope):
    async def run():
        result = await execute_call(ndt, create(), "foreign")
        if scope == "missing":
            result["action_id"] = "does-not-exist"
        else:
            setattr(ndt, scope, "other")
        assert await ndt.report_delivery_from_messages([HumanMessage(content="报告"), tool_message(result)]) is None
    asyncio.run(run())


def test_changed_version_requires_read_and_source_change_stops(ndt):
    async def run():
        _, published, _ = await seed_results(ndt)
        saved = await ndt.execute(create([published]))
        await ndt.datasets.projects.update_deliverable(saved["data"]["deliverable_id"],
            NdtDeliverablePatchRequest(expected_version=1, content="用户修订正文"), idempotency_key="human")
        messages = [HumanMessage(content="报告"), tool_message(saved)]
        assert (await ndt.report_delivery_from_messages(messages))["recovery"]["route"] == "reread_version"
        read = await ndt.execute({"operation": "draft_read", "deliverable_id": saved["data"]["deliverable_id"]})
        assert (await ndt.report_delivery_from_messages(messages + [tool_message(read, "read")]))["status"] == "passed"
        recovery = report_recovery([{"status": "needs_revision", "issues": ["source_revalidation_required"],
            "source_issues": ["published_lineage_incomplete"]}])
        assert recovery["route"] == "review_sources" and "修改正文不能" in recovery["instruction"]
    asyncio.run(run())


def test_changing_workers_cannot_reset_failed_creation_limit(ndt):
    async def run():
        _, published, _ = await seed_results(ndt)
        messages = [HumanMessage(content="保存报告")]
        for worker in ["writer", "reviewer"]:
            result = await execute_call(ndt, create([published], "source_kind: private", key=worker), worker)
            async with ndt.sf() as session:
                row = await session.get(NdtActionRow, result["action_id"])
                row.references = {**row.references, "delegation_id": worker}
                await session.commit()
            messages.append(tool_message({"data": {"delegation_receipt": {"actions": [{"action_id": result["action_id"]}]}}}, worker))
        delivery = await ndt.report_delivery_from_messages(messages)
        assert delivery["recovery"]["route"] == "repair_limit" and delivery["recovery"]["repair_attempts"] == 2
    asyncio.run(run())


@pytest.mark.parametrize("lead", [True, False])
def test_research_final_gate_preserves_report_deficiency(ndt, monkeypatch, lead):
    async def run():
        bad = await execute_call(ndt, create(), "missing-publication")
        research = ResearchRun(ResearchBudgetConfig())
        events = MemoryRunEventStore()
        journal = RunJournal("run", "thread", events)
        monkeypatch.setattr(research, "unreviewed_delivery", lambda: "其他检索尚未核验")
        graph = create_agent(CaptureModel(responses=[AIMessage(content="should not run")]), tools=[],
            middleware=[NdtScopeMiddleware(ndt, recover_context=lead), ResearchMiddleware(research, lead=lead)])
        result = await graph.ainvoke({"messages": [HumanMessage(content="保存报告"), tool_message(bad)]},
            context={"__run_journal": journal})
        assert "已停止自动保存" in result["messages"][-1].content
        assert "其他检索" not in result["messages"][-1].content
        await journal.flush()
        messages = await events.list_messages("thread")
        assert len(messages) == (1 if lead else 0)
        if lead:
            assert messages[0]["content"]["content"] == result["messages"][-1].content
            completion = journal.get_completion_data()
            assert completion["last_ai_message"] == result["messages"][-1].content
            assert completion["llm_call_count"] == 0 and completion["total_tokens"] == 0
    asyncio.run(run())
