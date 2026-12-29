import asyncio

import pytest
from test_ndt_execution_plan import accepted_delivery, delivery
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.delivery_goals import CurrentRouteGoal, assess_request, bind_dispatch, plan_worker_task
from app.ndt.planning import PlanConflictError, PlanStore, execute_persisted_plan
from app.ndt.tools import PlanInput, PlanNode


def test_explicit_plan_execution_is_not_a_document_preview():
    task = "请用 ndt_action operation=plan 在当前项目执行两节点计划。先收集样品说明，再复核说明。"
    question = "此次仅用于交接演练。" + task
    route = CurrentRouteGoal(
        role="outcome", outcome_basis="运行节点并返回复核结果", task=task,
        need="project", output="answer", operation="preview",
    )
    goals = assess_request(question, [route])
    assert [(goal.need, goal.output, goal.operation) for goal in goals] == [("project", "answer", "execute_plan")]
    assert goals[0].worker_context == ("此次仅用于交接演练",)
    with pytest.raises(ValueError, match="bounded plan"):
        bind_dispatch(goals, {"operation": "delegate_temporary", "task": task})

    explanatory = "说明如何用 ndt_action operation=plan 在当前项目执行两节点计划。"
    goals = assess_request(explanatory, [route.model_copy(update={"task": explanatory,
        "need": "self_contained", "operation": "compose"})])
    assert goals[0].operation == "compose"


def test_subordinate_plan_routes_collapse_without_consuming_an_independent_request():
    tasks = [
        "请用 ndt_action operation=plan 执行一个两节点计划。",
        "节点 collect 收集样品标识。",
        "若缺少标识，登记 missing_inputs 并发出澄清。",
        "节点 verify 读取已验收的标识并复核。",
    ]
    routes = [
        CurrentRouteGoal(role="outcome", task=task, outcome_basis=task, output="answer",
                         need="project" if index == 0 else "self_contained", operation="execute_plan",
                         depends_on=parents)
        for index, (task, parents) in enumerate(zip(tasks, [[], [1], [2], [2]], strict=True))
    ]
    question = "".join(tasks)
    goals = assess_request(question, routes)
    assert [(goal.text, goal.operation, goal.depends_on) for goal in goals] == [(question, "execute_plan", ())]
    assert goals[0].need == "project"

    extra = "另请将走廊维护公告改写为一句礼貌提醒。"
    independent = CurrentRouteGoal(role="outcome", task=extra, outcome_basis="改写公告",
                                   need="self_contained", output="answer", operation="compose")
    mixed = assess_request(question + extra, [*(route.model_copy(update={"need": "project"}) for route in routes), independent])
    assert mixed[-1].text == extra and mixed[-1].direct


def test_planned_worker_gets_its_step_and_confirmed_input_before_plan_scope():
    scope = "请用 ndt_action operation=plan 运行登记与复核两个节点。禁止写入。\n本次执行原请求中的步骤：这是原文中的标签。"
    route = CurrentRouteGoal(role="outcome", task=scope, outcome_basis="运行登记与复核", need="project",
                            output="answer", operation="execute_plan")
    goals = assess_request(scope, [route])
    bound = bind_dispatch(goals, {"operation": "plan", "nodes": [{"task": "根据给出的标识生成一行回执。",
        "worker_step_offset": scope.index("\n")}]})
    node = bound["nodes"][0]
    canonical, offset = node["task"], node["worker_step_offset"]
    assert offset == len(scope)
    assert "worker_step_offset" not in PlanNode.model_json_schema()["properties"]
    current = canonical + '\n现已确认用户补充：{"标签": "A8"}'
    scoped = plan_worker_task(current, canonical, offset)
    assert scoped.startswith("本节点的执行步骤：\n根据给出的标识生成一行回执。")
    assert scoped.index('"A8"') < scoped.index("原计划范围与限制：")
    assert scoped.endswith(scope)
    assert plan_worker_task(current, canonical, None) == current
    assert plan_worker_task("已授权的旧任务", canonical, offset) == "已授权的旧任务"


def test_confirmed_plan_inputs_are_saved_and_only_reach_their_node(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    calls = []

    async def execute(action):
        calls.append(action["task"])
        if action["task"].startswith("Assemble") and "West" not in action["task"]:
            return {"state": "succeeded", "data": {**delivery("Waiting for two fields"), "stage_outcome": "blocked",
                "plan_missing_inputs": [{"field": "location", "kind": "user_input", "question": "Which location?"},
                                        {"field": "time", "kind": "user_input", "question": "What time?"}]}}
        return {"state": "succeeded", "data": accepted_delivery("Completed")}

    async def run(action):
        return await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", **action}), store=store,
                                            execute_action=execute, node_factory=PlanNode.model_validate)

    def resume(first, field, value, source=None, node="meeting"):
        return {"resume_plan_id": first["plan_id"], "expected_revision": first["revision"], "retry_nodes": [node],
                "resume_inputs": [{"node_id": node, "field": field, "value": value, "source_message_id": source}]}

    async def exercise():
        first = await run({"nodes": [
            {"node_id": "meeting", "worker": "temporary", "role": "coordinator", "task": "Assemble the meeting record"},
            {"node_id": "other", "worker": "temporary", "role": "reviewer", "task": "Check the independent item"},
            {"node_id": "recipient", "worker": "temporary", "role": "writer", "task": "Prepare a follow-up from the delivery",
             "depends_on": ["meeting"]},
        ]})
        assert first["nodes"][0]["reason"] == "human_input_required"
        with pytest.raises(PlanConflictError, match="confirmed clarification"):
            await run(resume(first, "location", "West"))
        with pytest.raises(PlanConflictError, match="confirmed clarification"):
            await run(resume(first, "location", "West", "human-1", node="other"))
        assert (await store.read(first["plan_id"])).revision == first["revision"]

        partial = await run(resume(first, "location", "West", "human-1"))
        assert len(calls) == 2
        handoff = (await store.read(first["plan_id"])).results[0]["handoff"]
        assert [gap["field"] for gap in handoff["missing_inputs"]] == ["time"]
        assert handoff["resolved_inputs"][0]["source_message_id"] == "human-1"

        last = await run(resume(partial, "time", "09:30", "human-2"))
        assert last["status"] == "completed"
        assert len(calls) == 4
        assert '"location": "West"' in calls[-2] and '"time": "09:30"' in calls[-2]
        assert "West" not in calls[-1] and "09:30" not in calls[-1]
        assert last["nodes"][1]["attempts"] == first["nodes"][1]["attempts"]
        saved = await store.read(last["plan_id"])
        assert [item["source_message_id"] for item in saved.results[0]["handoff"]["resolved_inputs"]] == ["human-1", "human-2"]

    asyncio.run(exercise())


def test_targeted_plan_retry_isolated_from_expired_independent_evidence(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    nodes = [PlanNode(node_id=node_id, worker="temporary", role="reviewer", task=node_id, depends_on=depends_on)
             for node_id, depends_on in (("stale", []), ("derived", ["stale"]), ("retry", []), ("consumer", ["derived"]))]
    attempts = []

    async def execute(action):
        attempts.append(action["task"])
        return {"state": "succeeded", "data": accepted_delivery("Retried")}

    async def exercise():
        plan = await store.create(nodes)
        revision = await store.save(plan.plan_id, expected_revision=plan.revision, status="failed", results=[
            {"node_id": "stale", "worker": "temporary", "state": "completed", "reason": "accepted", "attempts": [],
             "data": {**accepted_delivery("Stale private content"), "knowledge_evidence": {
                 "schema_version": "ndt-knowledge-handoff-v2", "status": "unavailable"}}},
            {"node_id": "derived", "worker": "temporary", "state": "completed", "reason": "accepted", "attempts": [],
             "data": accepted_delivery("Derived private content")},
            {"node_id": "retry", "worker": "temporary", "state": "failed", "reason": "tool_failed", "attempts": []},
            {"node_id": "consumer", "worker": "temporary", "state": "failed", "reason": "tool_failed", "attempts": []},
        ])
        action = PlanInput(operation="plan", resume_plan_id=plan.plan_id, expected_revision=revision, retry_nodes=["retry"])
        result = await execute_persisted_plan(action, store=store, execute_action=execute, node_factory=PlanNode.model_validate)
        assert attempts == ["retry"]
        assert [row["state"] for row in result["nodes"]] == ["blocked", "blocked", "completed", "failed"]
        assert result["nodes"][0]["reason"] == "evidence_access_changed"
        assert "Stale private content" not in result["nodes"][0]["data"]["answer"]
        assert result["nodes"][1]["reason"] == "dependency_evidence_access_changed"
        assert "Derived private content" not in result["nodes"][1]["data"]["answer"]
        with pytest.raises(PlanConflictError, match="evidence changed"):
            await store.inspect(plan.plan_id, node_id="derived")
        chained = PlanInput(operation="plan", resume_plan_id=plan.plan_id, expected_revision=result["revision"], retry_nodes=["consumer"])
        with pytest.raises(PlanConflictError, match="expired upstream evidence"):
            await execute_persisted_plan(chained, store=store, execute_action=execute, node_factory=PlanNode.model_validate)
        assert attempts == ["retry"]

    asyncio.run(exercise())
