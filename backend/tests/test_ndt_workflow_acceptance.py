import asyncio
from hashlib import sha256

import pytest
from langchain_core.messages import AIMessage
from test_ndt_collaboration_fixes import deliver, exchange

from app.gateway.routers.thread_runs import _record_to_response
from app.ndt.agent import FormalDraftDelegationMiddleware, _document_clause_notes, _document_goal_kind
from app.ndt.delivery_goals import UserGoal, clause_goals
from app.ndt.document_acceptance import document_row_issue, missing_document_rows
from app.ndt.planning import _assessment
from app.ndt.tools import PlanNode
from deerflow.runtime.runs.manager import RunManager
from deerflow.runtime.runs.schemas import NDT_BUSINESS_OUTCOME_KEY, RunStatus, ndt_business_outcome
from deerflow.runtime.runs.store.memory import MemoryRunStore


def test_report_body_and_clause_evidence_are_both_delivered():
    body = ':::ndt-document{kind="report"}\n# 演示报告\n\n| 测点编号 | 读数 |\n| --- | --- |\n| A-15 | 1.6 m |\n:::'
    goals = clause_goals("按标准 T/DEMO 1-2024 第8.1.1条生成检测报告")
    sources = [{"content": "测试引文。", "metadata": {
        "standard_number": "T/DEMO 1-2024", "edition": "2024", "number": "8.1.1", "page": 5,
    }}]

    result = _document_clause_notes(body, goals, sources)

    assert result.startswith(body + "\n\n")
    assert "测试引文。" in result
    assert _document_clause_notes(body, goals, []).startswith(body + "\n\n")


@pytest.mark.parametrize(
    ("body", "missing"),
    [
        ("| 受检试件编号 | 备注 |\n| --- | --- |\n| T-03 | 排除 |\n| T-21 | 有效 |", False),
        ("T-21、T-03\n\n| 受检试件编号 | 备注 |\n| --- | --- |\n| T-21 | 有效 |\n| 请使用者补充 | T-03 |", True),
        ("| 试件编号 | 备注 |\n| --- | --- |\n| T-21 | 有效 |\n| T-21 | 重复 |\n| T-03 | 排除 |", True),
        ("| 字段 | 示例 |\n| --- | --- |\n| T-21 | 有效 |\n| T-03 | 排除 |", True),
        ("| 试件编号 | 备注 |\n| --- | --- |\n| T-21 | 报告\\|演示 |\n| T-03 |", False),
        ("# 受检对象\n\n\x60\x60\x60md\n| 试件编号 | 备注 |\n| --- | --- |\n| T-21 | 有效 |\n| T-03 | 排除 |\n\x60\x60\x60", True),
        ("<!--\n| 试件编号 | 备注 |\n| --- | --- |\n| T-21 | 有效 |\n| T-03 | 排除 |\n-->", True),
        ("> | 试件编号 | 备注 |\n> | --- | --- |\n> | T-21 | 有效 |\n> | T-03 | 排除 |", True),
    ],
)
def test_document_acceptance_reads_the_rendered_specimen_column(body, missing):
    assert missing_document_rows(body, ("T-21", "T-03")) is missing


def test_document_rejection_explains_actionable_specimen_differences():
    issue = document_row_issue(
        "| 试件编号 | 备注 |\n| --- | --- |\n| T-21 | 有效 |\n| T-21 | 重复 |\n| X-7 | 未登记 |",
        ("T-21", "T-03"),
    )
    assert "缺少指定编号 T-03" in issue
    assert "指定编号重复 T-21" in issue
    assert "另有 1 行" in issue
    assert "X-7" not in issue


def test_lead_delivers_the_actual_prewrite_rejection_as_a_goal_gap():
    question = "生成检测方案"
    reason = "受检对象表未通过核对。缺少指定编号 T-03。"
    messages = exchange(question, {"execution_status": "completed", "stage_outcome": "blocked",
        "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "actions": [{
            "operation": "draft_create", "state": "failed", "output_refs": {
                "effect_status": "not_started", "deliverable_kind": "plan", "document_rejection": {"message": reason},
            },
        }]}})
    reply = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages, AIMessage(content="保存成功")))

    assert reason in reply.text
    assert "保存成功" not in reply.text
    assert ndt_business_outcome(reply.additional_kwargs["ndt_delivery"]) == {
        "status": "blocked", "goals": [{"goal_id": "g1", "status": "gap"}],
    }


def test_preselected_report_requires_a_document_even_if_the_model_routes_to_answer():
    goal = UserGoal(id="g1", text="处理所选稿件", output="answer")
    assert _document_goal_kind(goal, expected_kind="report") == "report"


def test_plan_accepts_only_the_matching_written_document_before_releasing_dependents():
    node = PlanNode(node_id="plan", worker="ndt-plan-engineer", task="保存方案",
                    acceptance="ndt_action_verified", required_operations=["draft_create"],
                    document_acceptance={"kind": "plan", "intent": "create", "required_rows": ["P-1"]})
    original = "| 试件编号 | 范围 |\n| --- | --- |\n| P-1 | 全长 |"
    answer = f':::ndt-document{{kind="plan"}}\n{original}\n:::'
    output = {"deliverable_kind": "plan", "version_id": "stored-version",
              "content_hash": sha256(original.encode()).hexdigest()}
    receipt = {"execution_status": "completed", "verification": {"status": "tool_verified"},
               "actions": [{"operation": "draft_create", "state": "succeeded", "output_refs": output}]}
    result = {"state": "succeeded", "data": {"answer": answer, "delegation_receipt": receipt}}

    assert _assessment(node, result)[:3] == ("completed", False, "accepted")
    result["data"]["answer"] = answer.replace("| P-1 |", "| 请使用者补充 |")
    assert _assessment(node, result)[:3] == ("blocked", False, "document_acceptance_missing_body_or_rows")
    result["data"]["answer"] = answer.replace("全长", "局部")
    assert _assessment(node, result)[:3] == ("blocked", False, "document_acceptance_missing_matching_write")


@pytest.mark.parametrize(
    ("states", "status"),
    [
        (["completed", "completed"], "completed"),
        (["completed", "gap"], "partial"),
        (["partial"], "partial"),
        (["gap", "gap"], "blocked"),
    ],
)
def test_business_status_is_based_on_verified_goal_outcomes(states, status):
    delivery = {"goals": [
        {"goal_id": f"g{i}", "status": state, "answer": "正文"}
        for i, state in enumerate(states)
    ]}
    outcome = ndt_business_outcome(delivery)
    assert outcome == {"status": status, "goals": [
        {"goal_id": f"g{i}", "status": state} for i, state in enumerate(states)
    ]}


@pytest.mark.anyio
async def test_run_response_restores_business_outcome_from_store():
    store = MemoryRunStore()
    manager = RunManager(store=store)
    original = await manager.create("thread-1", assistant_id="ndt", metadata={
        NDT_BUSINESS_OUTCOME_KEY: {"status": "completed", "goals": []},
    })
    assert NDT_BUSINESS_OUTCOME_KEY not in original.metadata
    outcome = {"status": "blocked", "goals": [{"goal_id": "g1", "status": "gap"}]}
    await manager.set_status(original.run_id, RunStatus.success)
    await manager.update_run_completion(original.run_id, status="success", ndt_business_outcome=outcome)

    loaded = await RunManager(store=store).get(original.run_id)
    response = _record_to_response(loaded)
    assert response.status == "success"
    assert response.ndt_business_outcome.model_dump() == outcome
