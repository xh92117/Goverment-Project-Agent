"""A directly delegated worker's scoped blocker survives final delivery."""

import json

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from test_ndt_auto_delegation import request
from test_ndt_contract_local_dispatch import intake, route
from test_ndt_execution_plan import accepted_delivery
from test_ndt_task_contract import controller

from app.ndt.agent import FormalDraftDelegationMiddleware, LeadDelivery
from app.ndt.approvals import ApprovalMiddleware
from app.ndt.delegation import DelegationTrace
from app.ndt.delivery_goals import UserGoal, assess_request, bind_dispatch, local_answer_component
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.orchestrator.review import _blocked_lookup
from app.ndt.research import ResearchRun
from deerflow.config.subagents_config import ResearchBudgetConfig
from deerflow.tools.builtins import ask_clarification_tool


def test_redundant_source_annotation_only_reuses_the_same_bound_inputs():
    source = "根据已上传的活动记录"
    first = source + "核对地点"
    second = "说明开放时间"
    text = f"{first}；{second}。"
    routes = [route(first, need="provided_material", input_refs=["ref-1"]),
              route(second, need="provided_material", input_refs=["ref-1"]),
              {"role":"source_requirement", "task":source, "for_goals":[1,2]}]
    classified = LeadDelivery.model_validate({"kind":"route","routes":routes}).routes
    goals = assess_request(text, classified, coordination_version=1)
    assert [g.input_refs for g in goals] == [("ref-1",),("ref-1",)]
    assert all(("source",source) in g.delivery_requirements for g in goals)

    different = [routes[0], {**routes[1], "input_refs":["ref-2"]}, routes[2]]
    rejected = LeadDelivery.model_validate({"kind":"route","routes":different}).routes
    with pytest.raises(ValueError, match="nonoverlapping"):
        assess_request(text, rejected, coordination_version=1)


def test_explicit_parallel_worker_requirement_prevents_local_coalescing():
    first = UserGoal("g1", "请安排两个独立的子智能体分别核对温度", "self_contained", output="answer", operation="read", work_order="separate")
    second = UserGoal("g2", "以及核对湿度", "self_contained", output="answer", operation="read", work_order="separate")
    final = UserGoal("g3", "依据两项核对结果汇总", "self_contained", output="answer", operation="compose", work_order="final", depends_on=("g1", "g2"))
    goals = (first, second, final)
    assert not local_answer_component(goals)
    with pytest.raises(ValueError, match="independent"):
        bind_dispatch(goals, {"operation":"delegate_temporary", "role":"读数员",
            "task":"\n".join(g.text for g in goals), "tools":[], "user_goal_ids":["g1","g2","g3"]}, routed=True)

    root = {"node_id":"temp", "worker":"temporary", "role":"读数员", "task":first.text,
            "user_goal_ids":["g1"], "tools":[], "depends_on":[]}
    independent = {**root, "node_id":"humidity", "task":second.text, "user_goal_ids":["g2"]}
    summary = {**root, "node_id":"summary", "task":final.text, "user_goal_ids":["g3"], "depends_on":["temp","humidity"]}
    with pytest.raises(ValueError, match="independent"):
        bind_dispatch(goals, {"operation":"plan","nodes":[root,{**independent,"depends_on":["temp"]},summary]}, routed=True)
    bound = bind_dispatch(goals, {"operation":"plan","nodes":[root,independent,summary]}, routed=True)
    assert [n["user_goal_ids"] for n in bound["nodes"]] == [["g1"],["g2"],["g3"]]


def test_negated_worker_count_does_not_disable_an_ordinary_work_order():
    goal = UserGoal("g1", "核对两项读数即可，不需要安排两个独立子智能体", "self_contained",
                    output="answer", operation="read")
    assert local_answer_component((goal,))
    action = {"operation": "delegate_temporary", "role": "读数员", "task": goal.text, "tools": [], "user_goal_ids": [goal.id]}
    assert bind_dispatch((goal,), action, routed=True) == action


@pytest.mark.asyncio
async def test_unbound_project_goal_receives_permission_gap_before_dispatch(tmp_path):
    task = "读取项目的当前登记数据"
    engine, store, control, human = await controller(tmp_path, task)
    try:
        assert not store.project_id
        result = await intake(control, human, [route(task, need="project")])
        assert not result.tool_calls and "具备访问权限" in result.content
        assert result.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "gap"
        assert not control.state.get("children")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["capabilities", "software_catalog"])
async def test_read_only_capability_receipt_keeps_blocker_in_final_delivery(tmp_path, operation):
    task = "执行项目数据分析"
    engine, store, control, human = await controller(tmp_path, task)
    try:
        goal = UserGoal("g1", task, "project", output="analysis", operation="compute")
        await control.bind_task_goals((goal,))
        child = await control.child(key="worker", assignment=task, tools=["stage_progress"])
        action = {"operation": "delegate_temporary", "role": "分析员", "task": task, "tools": [], "user_goal_ids": ["g1"]}
        call = {"name": "ndt_action", "id": "capability-worker", "args": {"action": action}}
        dispatched = AIMessage(content="", tool_calls=[call], additional_kwargs={
            "ndt_dispatch_scope": digest([human.id, [(goal.id, goal.text)]]), "ndt_delivery_validated": True})
        trace = DelegationTrace(child.phase_id)
        trace.record(operation=operation, state="succeeded", action_id="probe", error_code=None,
                     references={"analysis_available": False, "diagnostic_details": "internal-only"}, elapsed_ms=1)
        assert trace.snapshot()[0]["output_refs"] == {"analysis_available": False}
        data = {**accepted_delivery("当前没有执行能力。", actions=trace.snapshot(), delegation_id=child.phase_id),
                "stage_outcome": "blocked", "stage_remaining": ["分析能力不可用。"]}
        result = ToolMessage(content=json.dumps({"state": "succeeded", "data": data}),
                             name="ndt_action", tool_call_id=call["id"])
        await store.record_call(digest([store.run_id, "lead", call["id"]]), phase_id="lead", tool_name="ndt_action",
                                arguments_hash=digest(call["args"]), state="completed", response=result.model_dump(mode="json"))

        async def should_not_call_model(_):
            pytest.fail("A known capability blocker should survive without another model call")

        middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control))
        final = (await middleware.awrap_model_call(request([human, dispatched, result]), should_not_call_model)).result[-1]
        assert "没有可执行的分析能力" in final.content
        assert final.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "gap"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bound_direct_worker_missing_input_reaches_clarification(tmp_path):
    task = "按实际尺寸计算字框面积"
    engine, store, control, human = await controller(tmp_path, task)
    try:
        goal = UserGoal("g1", task, "self_contained", output="answer", operation="compute")
        await control.bind_task_goals((goal,))
        child = await control.child(key="worker", assignment=task, tools=["stage_progress"])
        child.info.update(require_stage_report=True, budget_goal_ids=["g1"])
        question = "请提供字框的宽度和高度。"
        tool, = ApprovalMiddleware(control, child=child).tools
        report = json.loads(await tool.ainvoke({"outcome": "blocked", "summary": "缺少必要尺寸。",
            "missing_inputs": [{"field": "dimensions", "question": question, "kind": "user_input"}]}))
        assert report["status"] == "recorded"

        call = {"name": "ndt_action", "id": "original-worker", "args": {"action": {
            "operation": "delegate_temporary", "role": "计算员", "task": task, "tools": [], "user_goal_ids": ["g1"]}}}
        dispatched = AIMessage(content="", tool_calls=[call], additional_kwargs={
            "ndt_dispatch_scope": digest([human.id, [(goal.id, goal.text)]]), "ndt_delivery_validated": True})
        data = {**accepted_delivery("缺少必要尺寸。", delegation_id=child.phase_id),
                "stage_outcome": "blocked", "stage_remaining": [question]}
        result = ToolMessage(content=json.dumps({"state": "succeeded", "data": data}),
                             name="ndt_action", tool_call_id=call["id"])
        await store.record_call(digest([store.run_id, "lead", call["id"]]), phase_id="lead", tool_name="ndt_action",
                                arguments_hash=digest(call["args"]), state="completed", response=result.model_dump(mode="json"))

        async def should_not_call_model(_):
            pytest.fail("A verified local handoff can issue the required question directly")

        middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control))
        req = request([human, dispatched, result], [ask_clarification_tool])
        final = (await middleware.awrap_model_call(req, should_not_call_model)).result[-1]
        assert final.tool_calls[0]["name"] == "ask_clarification"
        assert final.tool_calls[0]["args"]["question"] == question
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_public_connection_failure_survives_blocked_research_handoff():
    run = ResearchRun(ResearchBudgetConfig())
    batch = run.begin(research_id=None, binding=("owner", "thread", "project", "read"),
                      goals=["说明公开页面的用途"], assignment="读取公开页面", limits={"web_fetch": 1})
    try:
        batch.task.fetches.append({"status": "failed", "error_type": "ConnectTimeout"})
        await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "未取得正文。", "claims": []})
        assert "连接" in batch.task.blocked_diagnostic()
        batch.task.fetches[0]["error_type"] = "ValueError"
        assert "连接" not in batch.task.blocked_diagnostic()
        task = "说明公开页面的用途"
        context = "已知试件为 A01 和 ZX-28。"
        goal, = assess_request(context + task, LeadDelivery(kind="route", routes=[
            route(task, need="public_source", context=[context])]).routes, coordination_version=1)
        batch.task.exhausted_tools.append("web_fetch")
        gap = _blocked_lookup(goal, batch.task.blocked_diagnostic(), multiple=False)
        assert "A01" in gap and "ZX-28" in gap and "额度" in gap
        assert "未取得正文" not in gap
    finally:
        batch.close()
