"""Service-built inspection plans bind real receipt identities across SDKs."""

import asyncio

import pytest
from test_ndt_execution_plan import accepted_delivery

from app.ndt.delivery_goals import UserGoal
from app.ndt.inspection_workflow import inspection_report_plan, inspection_stage_goals
from app.ndt.planning import execute_plan
from app.ndt.tools import PlanInput

DATASET = {
    "dataset_id": "dataset-1", "dataset_version": 3, "raw_sha256": "a" * 64, "input_manifest_sha256": "b" * 64,
}
SOURCE = {"analysis_id": "a" * 32, "result_id": "b" * 32, "output_sha256": "c" * 64}
PLAN_VERSION = "d" * 32


def test_connected_goals_keep_their_own_deliverables_and_independent_goals_are_not_absorbed():
    goals = [
        UserGoal("g1", "查阅标准", output="standard_evidence", operation="read"),
        UserGoal("g2", "预览方案", output="plan", operation="preview", depends_on=("g1",),
                 worker_context=("以现场已确认的试件为范围",)),
        UserGoal("g3", "依据方案分析", output="analysis", operation="compute", depends_on=("g2",)),
        UserGoal("g4", "根据结果出报告", output="report", operation="preview", depends_on=("g3",)),
    ]
    mapped = inspection_stage_goals(goals)
    action = PlanInput.model_validate(inspection_report_plan(goals[-1], {"dataset": DATASET}, include_plan=True, stage_goals=mapped))
    assert [node.user_goal_ids for node in action.nodes] == [["g1"], ["g2"], ["g3"], ["g3"], ["g4"], ["g4"]]
    assert action.nodes[1].required_operations == ["project"]
    assert action.nodes[1].document_acceptance.intent == "preview"
    assert "以现场已确认的试件为范围" in action.nodes[1].task
    assert not inspection_stage_goals([*goals, UserGoal("g5", "说明格式", output="answer", operation="read")])


def test_explicit_publish_stage_uses_its_own_grant_after_analysis():
    analysis = UserGoal("g1", "运行分析", "expert", output="analysis", operation="compute")
    publish = UserGoal("g2", "发布结果", "project", output="analysis", operation="publish", depends_on=("g1",))
    report = UserGoal("g3", "起草报告", "expert", output="report", operation="preview", depends_on=("g2",))
    stages = inspection_stage_goals([analysis, publish, report])
    action = PlanInput.model_validate(inspection_report_plan(report, {"dataset": DATASET}, include_plan=False, stage_goals=stages))
    assert [n.user_goal_ids for n in action.nodes] == [["g1"], ["g1"], ["g2"], ["g3"]]
    assert action.nodes[0].dataset_source.model_dump() == DATASET
    assert action.nodes[2].required_operations == ["result_publish"]
    assert action.nodes[-1].document_acceptance.intent == "preview"
    assert not inspection_stage_goals([analysis, publish, publish, report])
    assert not inspection_stage_goals([analysis, report])


def test_standard_lookup_cannot_complete_with_only_project_metadata():
    goal = UserGoal("g1", "按适用标准完成检测并出报告", need="project", output="report", operation="preview")
    action = PlanInput.model_validate(inspection_report_plan(goal, {"dataset": DATASET}, include_plan=True))

    async def execute(_, attempt):
        assert attempt.node_contract["required_operations"] == ["project"]
        observed = {"operation": "project", "state": "succeeded", "output_refs": {"project_id": "project"}}
        return {"state": "succeeded", "data": accepted_delivery("仅查到项目登记", actions=[observed])}

    result = asyncio.run(execute_plan(action.nodes, execute))
    assert result["nodes"][0]["reason"] == "verified_standard_evidence_required"
    assert all(node["state"] == "blocked" for node in result["nodes"])


def test_full_inspection_and_resume_from_a_selected_plan():
    goal = UserGoal("g1", "按适用标准完成检测并出报告", need="project", output="report", operation="create")
    fresh = PlanInput.model_validate(inspection_report_plan(goal, {"dataset": DATASET}, include_plan=True))
    assert [node.node_id for node in fresh.nodes] == [
        "standards", "inspection-plan", "submit-analysis", "accept-analysis", "publish-result", "write-report",
    ]
    assert fresh.nodes[2].depends_on == ["inspection-plan"]
    assert fresh.nodes[-1].required_operations == ["published_results", "draft_create"]
    saved = PlanInput.model_validate(inspection_report_plan(
        goal, {"dataset": DATASET, "plan_version_id": PLAN_VERSION}, include_plan=True,
    ))
    assert saved.nodes[0].node_id == "submit-analysis"
    assert saved.nodes[0].source_plan_version_id == PLAN_VERSION


@pytest.mark.parametrize("recipe_id", ["iae-operation", "pole-operation"])
def test_pipeline_retries_only_the_pending_read_then_releases_the_bound_report(recipe_id):
    goal = UserGoal("g1", "分析这组数据并生成报告", need="project", output="report", operation="preview")
    action = PlanInput.model_validate(inspection_report_plan(
        goal, {"dataset": DATASET, "plan_version_id": PLAN_VERSION}, include_plan=False,
    ))
    observed = []
    pending = True

    async def execute(_, attempt):
        nonlocal pending
        scope = attempt.node_contract
        operation = scope["required_operations"][0]
        observed.append(operation)
        body = operation
        if operation == "submit":
            assert scope["dataset"] == DATASET and scope["source_plan_version_id"] == PLAN_VERSION
            refs = {"analysis_id": SOURCE["analysis_id"], "recipe_id": recipe_id}
        elif operation == "result":
            assert scope["analysis_id"] == SOURCE["analysis_id"]
            refs = {"analysis_state": "running"} if pending else SOURCE
            pending = False
        else:
            assert scope["report_source"] == SOURCE
            key = "published_result_id" if operation == "result_publish" else "published_result_ids"
            refs = {**SOURCE, key: "published" if operation == "result_publish" else ["published"]}
            if operation == "published_results":
                body = ':::ndt-document{kind="report"}\n# 检测报告\n已绑定检测结果。\n:::'
        data = accepted_delivery(body, actions=[{
            "operation": operation, "state": "succeeded", "output_refs": refs,
        }])
        if refs.get("analysis_state") == "running":
            data["stage_outcome"] = "partial"
        return {"state": "succeeded", "data": data}

    result = asyncio.run(execute_plan(action.nodes, execute))
    assert result["status"] == "completed", result["nodes"]
    assert observed == ["submit", "result", "result", "result_publish", "published_results"]
