"""Full lead middleware with real SQLite receipts and a stubbed report-domain review.

These checks do not assert report business validity or autonomous provider quality:
the domain report verdict is fixed so the real shared companion review is isolated.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from test_ndt_auto_delegation import request
from test_ndt_execution_plan import accepted_delivery
from test_ndt_result_refs import complete_submission, read_all
from test_ndt_task_contract import controller

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.approvals import ApprovalMiddleware
from app.ndt.delivery_goals import UserGoal
from app.ndt.json_utils import canonical_json_hash as digest


@pytest.mark.asyncio
@pytest.mark.parametrize("review_case", ["unread", "accepted", "duplicate", "partial", "gap"])
async def test_mixed_report_and_ordinary_result_use_common_main_acceptance(tmp_path, monkeypatch, review_case):
    report_task, ordinary_task = "生成检测报告", "另附一份完整项目说明"
    engine, store, control, human = await controller(tmp_path, report_task + "；" + ordinary_task + "。")
    try:
        goals = (UserGoal("g1", report_task, need="project", output="report", operation="create"),
                 UserGoal("g2", ordinary_task, need="self_contained", output="answer", operation="compose"))
        await control.bind_task_goals(goals)
        child = await control.child(key="ordinary", assignment=ordinary_task, tools=["stage_progress"])
        child.info["budget_goal_ids"] = ["g2"]
        body = "  Exact opening\r\n" + "完整项目说明。\n" * 1000 + "Exact ending  "
        ref = await complete_submission(control.result_refs, store, child, body)
        if review_case != "unread":
            assert await read_all(control.result_refs, ref) == body

        report_body = ':::ndt-document{kind="report"}\n已验证的报告正文。\n:::'
        report_action = {"operation": "draft_create", "state": "succeeded", "output_refs": {
            "deliverable_kind": "report", "deliverable_id": "report-document", "version_id": "report-version",
            "content_hash": digest("已验证的报告正文。"), "version": 1}}
        packets = {
            "report": accepted_delivery(report_body, delegation_id="report-worker", actions=[report_action]),
            "ordinary": {**accepted_delivery(body, delegation_id=child.phase_id), "result_ref": ref.model_dump()},
        }
        calls = [
            {"id": "report", "name": "ndt_action", "args": {"action": {"operation": "delegate",
                "expert": "ndt-report-writer", "task": report_task, "user_goal_ids": ["g1"]}}},
            {"id": "ordinary", "name": "ndt_action", "args": {"action": {"operation": "delegate_temporary",
                "role": "writer", "tools": [], "task": ordinary_task, "user_goal_ids": ["g2"]}}},
        ]
        dispatched = AIMessage(content="", tool_calls=calls, additional_kwargs={
            "ndt_dispatch_scope": digest([human.id, [(goal.id, goal.text) for goal in goals]]), "ndt_delivery_validated": True})
        messages = [human, dispatched]
        for call in calls:
            message = ToolMessage(content=json.dumps({"state": "succeeded", "data": packets[call["id"]]}, ensure_ascii=False),
                                  name="ndt_action", tool_call_id=call["id"])
            await store.record_call(digest([store.run_id, "lead", call["id"]]), phase_id="lead", tool_name="ndt_action",
                arguments_hash=digest(call["args"]), state="completed", response=message.model_dump(mode="json"))
            messages.append(message)

        delivery = {"status": "passed", "summary": "报告已保存。", "recovery": {"automatic_repair_allowed": False}}
        operations = SimpleNamespace(preview_only=False, review_report_delivery=AsyncMock(return_value={"report_delivery": delivery}))
        report_review = AsyncMock(return_value=ModelResponse(result=[AIMessage(content=report_body,
            additional_kwargs={"report_source_review": {"delivery_status": "passed"}})]))
        monkeypatch.setattr("app.ndt.report_review.review_report_handoff", report_review)
        middleware = FormalDraftDelegationMiddleware(operations=operations, approval_middleware=ApprovalMiddleware(control))
        observed = []

        async def model(req):
            observed.append(req)
            assert any(message.name == "report_parallel_delivery" for message in req.messages)
            context = next(message for message in req.messages if message.name == "result_review")
            assert ref.ref_id in context.content and "body_access" in context.content
            assert {tool.name for tool in req.tools} == {"ndt_delivery", "read_result"}
            if review_case == "gap":
                row = {"goal_id": "g2", "status": "gap", "answer": "说明尚未满足原要求。", "source_call_ids": []}
            else:
                row = {"goal_id": "g2", "status": "partial" if review_case == "partial" else "completed",
                    "answer": "现有说明只完成一部分。" if review_case == "partial" else "",
                    "source_call_ids": ["ordinary"], "result_ref": ref.model_dump(),
                    "review_note": "全文仅满足部分要求。" if review_case == "partial" else "逐项核对全文已满足项目说明要求。"}
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "review", "name": "ndt_delivery",
                "args": {"kind": "professional", "goal_results": [row, row] if review_case == "duplicate" else [row]}}])])

        final = (await middleware.awrap_model_call(request(messages), model)).result[-1]
        rows = {row["goal_id"]: row for row in final.additional_kwargs["ndt_delivery"]["goals"]}
        assert len(observed) == report_review.await_count == 1
        assert rows["g1"]["status"] == "completed" and rows["g1"]["answer"] == report_body
        assert report_body in final.content
        accepted = (await store.snapshot())["runtime"]["result_refs"]["accepted"]
        if review_case == "accepted":
            assert rows["g2"]["status"] == "completed" and rows["g2"]["answer"] == body
            assert body in final.content and accepted[ref.ref_id]["decision"] == "accepted"
        elif review_case == "partial":
            assert rows["g2"]["status"] == "partial" and rows["g2"]["answer"] == "现有说明只完成一部分。"
            assert not accepted
        else:
            assert rows["g2"]["status"] == "gap" and not accepted
            assert body not in final.content
        assert await store.list() == []
        assert len(control.state["children"]) == 1
    finally:
        await engine.dispose()
