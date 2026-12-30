"""The lead's source spans, assigned work and review must describe the same user goals."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from test_ndt_auto_delegation import TOOL, declaration, intake_decision, request, run
from test_ndt_collaboration_fixes import deliver, exchange
from test_ndt_execution_plan import accepted_delivery
from test_ndt_review_20260917 import CaptureModel

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.delivery_goals import RouteGoal, UserGoal, assess_request, assigned_goals, bind_dispatch, user_goals
from app.ndt.json_utils import canonical_json_hash
from app.ndt.web_access import active_user_inputs


def route(*goals, need="expert"):
    return AIMessage(content="", tool_calls=[{"id": "route", "name": "ndt_delivery",
        "args": {"kind": "route", "routes": [{"role": "outcome", "outcome_basis": "需要回答本项独立事实问题或制作所需成果", "need": need, "task": g} for g in goals]}}])


def dispatch(task, goal_id, key):
    return {"name": "ndt_action", "id": key, "args": {"action": {"operation": "delegate_temporary",
        "user_goal_ids": [goal_id], "role": "reader", "task": task, "tools": []}}}


def review(*rows):
    return AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "review",
        "args": {"kind": "professional", "goal_results": list(rows)}}])


@pytest.mark.parametrize("owners", [[2], [1, 2]])
@pytest.mark.parametrize("need", ["self_contained", "public_source"])
def test_owned_output_suffix_is_covered_once_without_losing_shared_requirements(owners, need):
    from app.ndt.agent import LeadDelivery

    first, second = "核对第一组记录的偏差。", "核对第二组记录的偏差。"
    requirement = "仅列非负结果并按从大到小排列。"
    routes = [{"role": "outcome", "task": task, "need": need, "output": "answer", "operation": "read",
               "outcome_basis": "核对各自记录的偏差"} for task in (first, second + requirement)]
    routes.append({"role": "output_requirement", "task": requirement, "for_goals": owners})
    goals = assess_request(first + second + requirement,
        LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes, coordination_version=1)
    assert [goal.text for goal in goals] == [first, second + requirement]
    for index, goal in enumerate(goals, 1):
        assert (("output", requirement) in goal.delivery_requirements) == (index in owners)
        assert (requirement in goal.worker_context) == (index in owners)


def test_output_suffix_cannot_borrow_coverage_from_a_different_unassigned_outcome():
    from app.ndt.agent import LeadDelivery

    first, second, requirement = "核对第一组记录。", "核对第二组记录。", "仅列非负结果。"
    routes = [{"role": "outcome", "task": task, "need": "self_contained", "output": "answer", "operation": "read",
               "outcome_basis": "核对各自记录"} for task in (first, second + requirement)]
    routes.append({"role": "output_requirement", "task": requirement, "for_goals": [1]})
    with pytest.raises(ValueError, match="distinct, nonoverlapping"):
        assess_request(first + second + requirement,
            LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes, coordination_version=1)


@pytest.mark.parametrize("suffix, independent", [
    ("仅回答上述问题并给出来源", False),
    ("请注明出处", False),
    ("给出来源并核实发布日期", True),
])
def test_dependent_citation_only_attaches_without_losing_real_work(suffix, independent):
    from app.ndt.agent import LeadDelivery

    task = "查阅官网核实展览时间"
    parts = [{"role": "outcome", "outcome_basis": text, "task": text, "need": "public_source",
              "output": "answer", "operation": "read"} for text in (task, suffix)]
    if independent:
        parts[1]["depends_on"] = [1]
    else:
        parts[1] = {"role": "citation_requirement", "task": suffix, "for_goals": [1]}
    routes = LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes
    goals = assess_request(task + "；" + suffix + "。", routes, coordination_version=1)
    if independent:
        assert len(goals) == 2 and goals[1].depends_on == ("g1",)
        return
    assert len(goals) == 1 and goals[0].delivery_requirements == (("citation", suffix),)
    bound = bind_dispatch(goals, {"operation": "delegate_temporary", "role": "reader",
                          "tools": ["web_fetch"], "task": task, "user_goal_ids": ["g1"]}, routed=True)
    assert suffix in bound["task"]


def test_typed_requirements_and_methods_belong_to_outcomes_and_keep_dependency_ids():
    from app.ndt.agent import LeadDelivery

    first, citation, method, second = "核实开放时间", "附发布方链接", "使用英文名称查询", "另核实收费标准"
    text = "；".join((first, citation, method, second))
    parts = [
        {"task": first, "role": "outcome", "outcome_basis": "需要回答本项独立事实问题或制作所需成果", "need": "public_source"},
        {"task": citation, "role": "citation_requirement", "for_goals": [1]},
        {"task": method, "role": "execution_method", "for_goals": [1]},
        {"task": second, "role": "outcome", "outcome_basis": "需要回答本项独立事实问题或制作所需成果", "need": "public_source", "depends_on": [1]},
    ]
    routes = LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes
    goals = assess_request(text, routes)
    assert [g.text for g in goals] == [first, second]
    assert goals[0].delivery_requirements == (("citation", citation),)
    assert goals[0].execution_methods == (method,)
    assert goals[1].depends_on == ("g1",)
    work = bind_dispatch(goals, {"operation": "plan", "nodes": [
        {"node_id": "first", "user_goal_ids": ["g1"], "task": "查找发布方开放信息"},
        {"node_id": "second", "user_goal_ids": ["g2"], "task": second, "depends_on": ["first"]},
    ]}, routed=True)
    assert citation in work["nodes"][0]["task"] and method in work["nodes"][0]["task"]
    assert citation not in work["nodes"][1]["task"] and method not in work["nodes"][1]["task"]
    assert bind_dispatch(goals, work, routed=True) == work
    for owner in ([], [2], [99]):
        invalid = [*parts[:1], {**parts[1], "for_goals": owner}, *parts[2:]]
        with pytest.raises(ValueError):
            assess_request(text, LeadDelivery.model_validate({"kind": "route", "routes": invalid}).routes)


@pytest.mark.parametrize("requires_calculation", [False, True])
def test_shared_presentation_normalization_keeps_real_derived_outcomes(requires_calculation):
    from app.ndt.agent import LeadDelivery

    first, second = "核对甲仓库存", "核对乙仓库存"
    display = "用同一张两行表格展示两项结果"
    if requires_calculation:
        display += "，并计算库存总量"
    restriction = "只用当前项目的登记值"
    routed = route(first, second, display, need="project")
    parts = routed.tool_calls[0]["args"]["routes"]
    parts[2].update(need="self_contained", output="answer", operation="compose", depends_on=[1, 2])
    if not requires_calculation:
        parts[2] = {"role": "output_requirement", "task": display, "for_goals": [1, 2]}
    parts.append({"role": "source_requirement", "task": restriction, "for_goals": [1, 2, 3] if requires_calculation else [1, 2]})
    decision = LeadDelivery.model_validate(routed.tool_calls[0]["args"])
    goals = assess_request("；".join((first, second, display, restriction)), decision.routes, coordination_version=1)
    assert all(("source", restriction) in goal.delivery_requirements for goal in goals)
    if requires_calculation:
        assert len(goals) == 3 and goals[2].depends_on == ("g1", "g2")
    else:
        assert len(goals) == 2 and all(("output", display) in goal.delivery_requirements for goal in goals)


@pytest.mark.parametrize("embedded", [True, False])
def test_embedded_shared_table_keeps_the_same_owned_output_contract(embedded):
    from app.ndt.agent import LeadDelivery
    from app.ndt.delivery_goals import GoalResult, shared_goal_table

    first, second = "核对展馆开放日期", "核对停车场开放日期"
    display = "用同一张两行表格展示两项结果，各行附该设施的对应链接"
    parts = route(first, second + ("。" + display if embedded else "")).tool_calls[0]["args"]["routes"]
    for part in parts:
        part.update(constraints={"table": "shared"}, output="answer")
    parts.append({"role": "output_requirement", "task": display, "for_goals": [1, 2]})
    goals = assess_request(f"{first}。{second}。{display}", LeadDelivery(kind="route", routes=parts).routes)
    assert [goal.text for goal in goals] == [first, parts[1]["task"]]
    assert all(("output", display) in goal.delivery_requirements for goal in goals)
    rows = [GoalResult(goal_id=goal.id, answer=f"已核对[{index}](https://example.org/{index})")
            for index, goal in enumerate(goals)]
    assert shared_goal_table(goals, rows).count("\n|") == 3


@pytest.mark.parametrize("suffix", [
    "不要用同一张两行表格展示两项结果",
    "用同一张两行表格展示两项结果，并计算两者的时间差",
    "引用原文“用同一张两行表格展示两项结果”",
])
def test_embedded_presentation_does_not_absorb_other_work_or_quoted_instructions(suffix):
    from app.ndt.agent import LeadDelivery

    first, second = "核对展馆开放日期", "核对停车场开放日期。" + suffix
    routed = route(first, second)
    goals = assess_request(f"{first}。{second}", LeadDelivery.model_validate(routed.tool_calls[0]["args"]).routes)
    assert [goal.text for goal in goals] == [first, second]
    assert all(not goal.delivery_requirements for goal in goals)


@pytest.mark.parametrize("reverse", [False, True])
def test_embedded_shared_table_keeps_modifier_owners_with_original_route_positions(reverse):
    from app.ndt.agent import LeadDelivery

    first, second, citation = "核对展馆开放日期", "核对停车场开放日期", "附展馆的官方链接"
    display = "用同一张两行表格展示两项结果"
    authored = f"{first}；{citation}；{second}。{display}"
    outcomes = route(first, second).tool_calls[0]["args"]["routes"]
    if reverse:
        outcomes.reverse()
    parts = [outcomes[0], {"role": "citation_requirement", "task": citation, "for_goals": [3 if reverse else 1]}, outcomes[1]]
    parts.append({"role": "output_requirement", "task": display, "for_goals": [1, 3]})
    goals = assess_request(authored, LeadDelivery(kind="route", routes=parts).routes)
    assert {goal.text for goal in goals} == {first, second}
    assert all(("output", display) in goal.delivery_requirements for goal in goals)
    assert [goal.text for goal in goals if ("citation", citation) in goal.delivery_requirements] == [first]


def test_readonly_method_rewrite_cannot_replace_the_bound_outcome_or_expand_tools():
    goal = UserGoal("g1", "核实通知中的截止日期", "public_source")
    action = {"operation": "delegate_temporary", "user_goal_ids": ["g1"], "role": "reader",
              "task": "先按主办方名称定位公告", "tools": ["web_search", "web_fetch"]}
    bound = bind_dispatch([goal], action, routed=True)
    assert bound["task"] == goal.text and bound["user_goal_ids"] == ["g1"]
    assert bind_dispatch([goal], bound, routed=True) == bound
    for changes in ({"tools": ["write_file"]}, {"tools": [["web_search"]]}, {"tools": "web_search"},
                    {"write_operations": ["draft_create"]}, {"user_goal_ids": ["g2"]}):
        with pytest.raises(ValueError):
            bind_dispatch([goal], {**action, **changes}, routed=True)


@pytest.mark.parametrize("worker", [{"operation": "delegate_temporary", "role": "reader", "tools": ["web_search"]},
                                    {"operation": "delegate", "expert": "ndt-standards-expert"}])
def test_readonly_direct_dispatch_preserves_anchored_guidance_without_sharing_private_context(worker):
    question, step, private = "核实通知中的截止日期", "先查主办方公告，核对日期后停止", "内部批号 012"
    goal = UserGoal("g1", question, "public_source")
    action = {**worker, "user_goal_ids": ["g1"], "task": f"{question}；{step}"}
    bound = bind_dispatch([goal], action, routed=True)
    assert bound == {**action, "task": f"{question}\n本次执行原请求中的步骤：{step}"}
    assert bind_dispatch([goal], bound, routed=True) == bound
    punctuated = UserGoal("g1", f"{question}。", "public_source")
    assert bind_dispatch([punctuated], {**action, "task": f"{punctuated.text}{step}"},
                         routed=True)["task"].endswith(step)
    supplement = "请注明通知编号"
    for proposed in (action, {**action, "task": question}):
        bound = bind_dispatch([goal], proposed, supplements=[supplement], routed=True)
        assert bind_dispatch([goal], bound, supplements=[supplement], routed=True) == bound
    for effects in ({"write_operations": ["draft_create"]}, {"tools": ["web_search", "write_file"]}):
        assert bind_dispatch([goal], {**action, **effects}, routed=True)["task"] == question
    private_goal = UserGoal("g1", question, "public_source", context=(private,))
    proposed = {**action, "task": f"{question}；{step}，附{private}"}
    assert bind_dispatch([private_goal], proposed, routed=True)["task"] == question


@pytest.mark.parametrize("grouped", [False, True])
def test_local_revision_preserves_original_scope_and_specific_correction(grouped):
    goals = [UserGoal("g1", "按给定记录列出获准条目", "self_contained", output="answer", operation="compose")]
    if grouped:
        goals.append(UserGoal("g2", "仅返回符合要求的名单", "self_contained", output="answer", operation="compose", depends_on=("g1",)))
    source = "\n".join(goal.text for goal in goals)
    step = "删去正文和备注中不符合条件的条目，只交完整修订稿"
    task = source + "\n本次执行原请求中的步骤：" + step
    action = {"operation": "delegate_temporary", "role": "editor", "tools": [],
              "user_goal_ids": [goal.id for goal in goals], "task": task}
    bound = bind_dispatch(goals, action, routed=True)
    assert task in bound["task"] and bound["user_goal_ids"] == action["user_goal_ids"]
    assert bind_dispatch(goals, bound, routed=True) == bound
    private = "内部批号 hidden-47"
    goals[0] = UserGoal("g1", goals[0].text, "self_contained", output="answer", operation="compose",
                        context=("仅供主智能体：" + private,))
    with pytest.raises(ValueError, match="lead-only"):
        bind_dispatch(goals, {**action, "task": task + private}, routed=True)


def test_fresh_intake_requires_roles_and_folds_requirements_before_dispatch():
    from app.ndt.agent import LeadDelivery

    goal, requirement = "核实通知的截止日期", "附官方链接"
    text = f"{goal}；{requirement}"
    old_split = {"kind": "route", "routes": [
        {"task": goal, "need": "public_source"}, {"task": requirement, "need": "public_source"}]}
    with pytest.raises(ValueError):
        LeadDelivery.model_validate(old_split)
    typed = {"kind": "route", "routes": [
        {"task": goal, "role": "outcome", "outcome_basis": "需要回答本项独立事实问题或制作所需成果", "need": "public_source"},
        {"task": requirement, "role": "citation_requirement", "for_goals": [1]}]}
    works = []

    def execute(action: dict):
        works.append(action)
        return {"state": "succeeded", "data": accepted_delivery("来源未能确认")}

    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "bad-route", "name": "ndt_delivery", "args": old_split}]),
        AIMessage(content="", tool_calls=[{"id": "good-route", "name": "ndt_delivery", "args": typed}]),
        AIMessage(content="", tool_calls=[dispatch(goal, "g1", "read")]), review({"goal_id": "g1", "status": "gap"}),
    ])
    worker = StructuredTool.from_function(execute, name="ndt_action", description="Capture the bounded task")
    messages = asyncio.run(create_agent(model, tools=[worker], middleware=[
        FormalDraftDelegationMiddleware(web_search_enabled=True)]).ainvoke({"messages": [HumanMessage(content=text)]}))["messages"]
    assert len(works) == 1 and works[0]["user_goal_ids"] == ["g1"]
    assert goal in works[0]["task"] and requirement in works[0]["task"]
    mark = next(m.additional_kwargs["ndt_goal_progress"] for m in messages if m.additional_kwargs.get("ndt_goal_progress"))
    assert len(mark["goals"]) == 1 and mark["goals"][0]["delivery_requirements"] == [{"kind": "citation", "text": requirement}]
    # Old persisted contracts keep their context and IDs without a new routing decision.
    old = assess_request(text, [RouteGoal(task=goal, need="public_source", context=[requirement])])
    assert old[0].id == "g1" and requirement in bind_dispatch(old, dispatch(goal, "g1", "old")["args"]["action"])["task"]


@pytest.mark.parametrize("typed", [False, True])
def test_saved_goal_contract_restores_requirements_without_reclassification(typed):
    goal, requirement = "核实当前通知的截止日期", "注明发布来源"
    text = f"{goal}；{requirement}"
    saved = {"id": "g1", "text": goal, "need": "public_source", "context": [requirement]}
    if typed:
        saved["delivery_requirements"] = [{"kind": "citation", "text": requirement}]
    works = []

    def execute(action: dict):
        works.append(action)
        return {"state": "succeeded", "data": accepted_delivery("尚未取得来源")}

    model = CaptureModel(responses=[AIMessage(content="", tool_calls=[dispatch(goal, "g1", "read")]),
                                    review({"goal_id": "g1", "status": "gap"})])
    worker = StructuredTool.from_function(execute, name="ndt_action", description="Capture restored assignment")
    messages = [HumanMessage(content=text, id="saved-turn"), AIMessage(content="", additional_kwargs={
        "ndt_goal_progress": {"turn": "saved-turn", "goals": [saved]}})]
    result = asyncio.run(create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware(web_search_enabled=True)])
                         .ainvoke({"messages": messages}))["messages"]
    assert len(works) == 1 and works[0]["user_goal_ids"] == ["g1"] and requirement in works[0]["task"]
    assert not any(m.name == "goal_intake" for sent in model.captured for m in sent)
    assert result[-1].additional_kwargs["ndt_delivery"]["goals"][0]["goal_id"] == "g1"


@pytest.mark.parametrize(("role", "text"), [("source_requirement", "Only use the publisher's original notice"),
                                           ("citation_requirement", "给出原文位置"), ("output_requirement", "用表格呈现")])
def test_requirement_before_its_outcome_remains_owned_and_cannot_authorize_work(role, text):
    from app.ndt.agent import LeadDelivery

    goal = "核实通知的截止日期"
    parts = [{"role": role, "task": text, "for_goals": [2]}, {"role": "outcome", "outcome_basis": "需要回答本项独立事实问题或制作所需成果", "task": goal, "need": "public_source"}]
    routes = LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes
    goals = assess_request(f"{text}；{goal}", routes)
    assert len(goals) == 1 and goals[0].text == goal
    assert goals[0].delivery_requirements == ((role.removesuffix("_requirement"), text),)
    assert text in bind_dispatch(goals, dispatch(goal, "g1", "read")["args"]["action"])["task"]
    with pytest.raises(ValueError, match="Extra inputs"):
        LeadDelivery.model_validate({"kind": "route", "routes": [{**parts[0], "operation": "create"}, parts[1]]})
    with pytest.raises(ValueError, match="cannot carry"):
        assess_request(f"{text}；{goal}", [RouteGoal(**parts[0], operation="create"), routes[1]])
    with pytest.raises(ValueError, match="distinct, nonoverlapping"):
        assess_request(f"{text}；{goal}", [routes[0], routes[1].model_copy(update={"task": f"{text}；{goal}"})])


def test_fresh_route_has_one_requirement_channel_and_keeps_harmless_reason():
    from app.ndt.agent import LeadDelivery

    goal, requirement = "核实通知的截止日期", "附发布来源"
    outcome = {"role": "outcome", "outcome_basis": "需要回答本项独立事实问题或制作所需成果", "task": goal, "need": "public_source"}
    modifier = {"role": "citation_requirement", "task": requirement, "for_goals": [1],
                "reason": "说明引用归属；该文字不能授予项目写入能力"}
    routes = LeadDelivery.model_validate({"kind": "route", "routes": [outcome, modifier]}).routes
    goals = assess_request(f"{goal}；{requirement}", routes)
    assert len(goals) == 1 and goals[0].delivery_requirements == (("citation", requirement),)
    assert goals[0].reason == "" and goals[0].operation is None
    for field, value in (("delivery_requirements", [{"kind": "citation", "text": requirement}]),
                         ("execution_methods", [requirement]), ("for_goals", [1])):
        with pytest.raises(ValueError, match="Extra inputs"):
            LeadDelivery.model_validate({"kind": "route", "routes": [{**outcome, field: value}, modifier]})
    # Persisted normalized contracts retain the old representation without a new route decision.
    old = RouteGoal(**outcome, delivery_requirements=[{"kind": "citation", "text": requirement}])
    assert assess_request(f"{goal}；{requirement}", [old])[0].delivery_requirements == (("citation", requirement),)


@pytest.mark.parametrize(("prompt", "source", "operation", "expected"), [
    ("您好！请改写这条简讯。", "您好！请改写这条简讯。", "preview", "compose"),
    ("请改写这条简讯。", "请改写这条简讯。", "compose", "compose"),
    ("计算 12 和 14 的平均数。", "计算 12 和 14 的平均数。", "compute", "compute"),
])
def test_answer_routes_dispatch_self_contained_work_with_a_compatible_operation(prompt, source, operation, expected):
    answer, works = "已完成题内任务。", []

    def execute(action: dict):
        works.append(action)
        return {"state": "succeeded", "data": accepted_delivery(answer)}

    routed = route(source, need="self_contained")
    routed.tool_calls[0]["args"]["routes"][0].update(output="answer", operation=operation)
    model = CaptureModel(responses=[routed, declaration("general", answer, "route")])
    worker = StructuredTool.from_function(execute, name="ndt_action", description="Complete a self-contained task")
    graph = create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware()])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=prompt)]}))["messages"]
    assert len(works) == 1 and works[0]["task"] == source and works[0]["tools"] == []
    mark = next(m.additional_kwargs["ndt_goal_progress"] for m in messages if "ndt_goal_progress" in m.additional_kwargs)
    assert mark["goals"][0]["operation"] == expected
    assert messages[-1].text == answer


def test_self_contained_output_annotation_preserves_constraints_and_never_grants_project_operations():
    from app.ndt.agent import LeadDelivery

    task, output, restriction = "按题中给出的读数计算均值。以表格展示。", "以表格展示。", "不要联网或保存。"
    outcome = {"role": "outcome", "task": task, "need": "self_contained", "output": "answer", "operation": "compute",
               "outcome_basis": "算出题中读数的均值"}
    shape = {"role": "output_requirement", "task": output, "for_goals": [1]}
    method = {"role": "execution_method", "task": restriction, "for_goals": [1]}
    routes = LeadDelivery.model_validate({"kind": "route", "routes": [outcome, shape, method]}).routes
    routes[0].context = ["早上好。"]
    goal, = assess_request(f"早上好。{task}{restriction}", routes)
    assert goal.delivery_requirements == (("output", output),) and restriction in goal.worker_context
    with pytest.raises(ValueError, match="missing"):
        assess_request(f"早上好。{task}{restriction}", routes[:2])
    with pytest.raises(ValueError, match="missing"):
        assess_request(f"‘早上好’是原始记录。{task}{restriction}", [routes[0].model_copy(update={"context": []}), *routes[1:]])
    with pytest.raises(ValueError, match="incompatible"):
        assess_request(task, [RouteGoal(task=task, need="project", output="answer", operation="compute")])


@pytest.mark.parametrize(("requirement", "combine", "worker_blocked"), [
    ("把两项放在同一张表里，不要联网", True, False),
    ("用同一张两行表格展示两项结果，不要联网", True, False),
    ("不要放进同一张表，不要联网", False, False),
    ("把两项放在同一张表里，不要联网", True, True),
])
def test_shared_table_renders_only_answers_with_their_own_verified_sources(requirement, combine, worker_blocked):
    first, second = "改写问候语", "计算两数的总和"
    authored = f"{first}；{second}；{requirement}"
    routed = route(first, second, need="self_contained")
    parts = routed.tool_calls[0]["args"]["routes"]
    parts[0].update(output="answer", operation="compose")
    parts[1].update(output="answer", operation="compute")
    display, restriction = requirement.split("，")
    for part in parts:
        part["constraints"] = {"table": "shared"} if combine else {}
    parts.append({"role": "output_requirement", "task": display, "for_goals": [1, 2]})
    parts.append({"role": "execution_method", "task": restriction, "for_goals": [1, 2]})
    answers = {"g1": "| 项目 | 结果 |\n| --- | --- |\n| 改写 | 甲\\|乙 |",
               "g2": "| 最小值 | 最大值 |\n| --- | --- |\n| 2 | 6 |"}
    works = []

    def execute(action: dict):
        works.append(action)
        blocked = (combine and "同一张" in action["task"]) or (worker_blocked and action["user_goal_ids"] == ["g1"])
        return {"state": "succeeded", "data": {**accepted_delivery(answers[action["user_goal_ids"][0]]),
                                                "stage_outcome": "blocked" if blocked else "complete"}}

    first_review = ({"goal_id": "g1", "status": "gap"} if worker_blocked else
                    {"goal_id": "g1", "answer": answers["g1"], "source_call_ids": ["first"]})
    model = CaptureModel(responses=[routed, AIMessage(content="", tool_calls=[
        dispatch(first, "g1", "first"), dispatch(second, "g2", "second")]),
        review(first_review, {"goal_id": "g2", "answer": answers["g2"], "source_call_ids": ["second"]})])
    worker = StructuredTool.from_function(execute, name="ndt_action", description="Complete an assigned outcome")
    graph = create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware()])
    answer = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=authored)]}))["messages"][-1]
    assert len(works) == 2 and all("不要联网" in work["task"] for work in works)
    assert all(("同一张" in work["task"]) != combine for work in works)
    assert model.bound_names == ["ndt_delivery"]
    assert [(item["goal_id"], item["source_call_ids"]) for item in answer.additional_kwargs["ndt_delivery"]["goals"]] == [
        ("g1", [] if worker_blocked else ["first"]), ("g2", ["second"])]
    first_cell = f"{first}：本轮尚未取得该项目标的可核验结果。" if worker_blocked else r"甲\|乙"
    assert answer.text == (f"| 项目 | 结果 |\n| --- | --- |\n| {first} | {first_cell} |\n| {second} | 最小值：2，最大值：6 |"
                           if combine else f"{answers['g1']}\n\n{answers['g2']}")


@pytest.mark.parametrize(("instruction", "table", "completed", "projected"), [
    ("只提供表头和一行空白记录", "| 项目 | 数量 |\n| --- | --- |\n|  |  |", True, True),
    ("只提供表头和一行空白记录", "| 项目 |\n| --- |\n|  |", True, True),
    ("只提供表头和一行空白记录", "| 项目 | 数量 |\n| --- | --- |\n| 橡皮 | 2 |", False, False),
    ("用表格呈现，并附上一句说明", "| 项目 | 数量 |\n| --- | --- |\n|  |  |", True, False),
])
def test_only_table_projection_preserves_verified_cells_and_respects_exclusive_request(instruction, table, completed, projected):
    authored = f"制作一张盘点记录表。{instruction}。"
    answer = f"记录模板：\n\n{table}\n\n请按盘点结果填写。"
    routed = route(authored, need="self_contained")
    routed.tool_calls[0]["args"]["routes"][0].update(output="answer", operation="compose",
        constraints={"table": "only", "blank_rows": 1} if instruction == "只提供表头和一行空白记录" else {})

    def execute(action: dict):
        return {"state": "succeeded", "data": accepted_delivery(answer)}

    model = CaptureModel(responses=[routed, declaration("general", answer, "route")])
    worker = StructuredTool.from_function(execute, name="ndt_action", description="Complete an assigned outcome")
    graph = create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware()])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=authored)]}))["messages"][-1]
    assert result.text == (table if projected else answer)
    goal, = result.additional_kwargs["ndt_delivery"]["goals"]
    assert goal["status"] == ("completed" if completed else "partial") and goal["source_call_ids"] == ["route"]


def test_unquantified_task_list_can_attach_a_requirement_without_adding_a_goal():
    goal, requirement = "核实通知的截止日期", "附发布来源"
    routes = [RouteGoal(task=goal, need="public_source", context=["完成以下任务："]),
              RouteGoal(role="citation_requirement", task=requirement, for_goals=[1])]
    question = f"完成以下任务：\n1. {goal}\n2. {requirement}"
    goals = assess_request(question, routes)
    assert len(goals) == 1 and goals[0].delivery_requirements == (("citation", requirement),)
    with pytest.raises(ValueError, match="missing"):
        assess_request(question, routes[:1])
    with pytest.raises(ValueError, match="missing"):
        assess_request(question.replace("以下任务", "两个独立目标"), [routes[0].model_copy(update={"context": []}), routes[1]])


@pytest.mark.parametrize("separator", ["；", "\n"])
def test_numbered_points_can_attach_requirements_and_methods_to_one_outcome(separator):
    goal, citation, method = "核实通知的截止日期", "附发布方链接", "用通知编号检索"
    question = f"请完成以下 3 点：1. {goal}{separator}2. {citation}{separator}3. {method}"
    routes = [RouteGoal(task=goal, need="public_source", context=["请完成以下 3 点：1.", "2.", "3."]),
              RouteGoal(role="citation_requirement", task=citation, for_goals=[1]),
              RouteGoal(role="execution_method", task=method, for_goals=[1])]
    outcome, = assess_request(question, routes)
    assert outcome.id == "g1"
    assert outcome.delivery_requirements == (("citation", citation),)
    assert outcome.execution_methods == (method,)
    with pytest.raises(ValueError, match="missing"):
        assess_request(question, routes[:2])


@pytest.mark.parametrize(("greeting", "purpose_start"), [("", 0), ("", 3), ("您好。", 0)])
def test_route_preserves_purpose_and_owned_modifiers_when_excerpts_overlap(greeting, purpose_start):
    from app.ndt.agent import LeadDelivery

    purpose = "为了给项目资料做索引"
    source = "请用国家标准官方详情页"
    task = source + "核实 GB/T 15822.1-2024 的中文名称和实施日期"
    citation, method = "附来源链接及支撑原文", "按编号或中文关键词找都可以。"
    question = f"{greeting}{purpose}，{task}，{citation}。{method}"
    outcome = {"role": "outcome", "outcome_basis": "核实同一标准的名称及实施日期", "need": "public_source", "output": "answer",
               "operation": "read", "task": task, "context": [greeting + purpose, purpose[purpose_start:]]}
    routes = [outcome, {"role": "source_requirement", "task": source, "for_goals": [1]},
              {"role": "citation_requirement", "task": citation, "for_goals": [1]},
              {"role": "execution_method", "task": method, "for_goals": [1]}]

    goal, = assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes)

    assert goal.text == task and set(goal.context) == {greeting + purpose, purpose[purpose_start:], source, citation, method}
    assert goal.delivery_requirements == (("source", source), ("citation", citation))
    assert goal.execution_methods == (method,)
    work = bind_dispatch([goal], dispatch(task, "g1", "standard")["args"]["action"], routed=True)
    assert all(excerpt in work["task"] for excerpt in (purpose, source, citation, method))
    saved = RouteGoal(task=goal.text, need=goal.need, context=list(goal.context), operation=goal.operation,
                      output=goal.output, delivery_requirements=[{"kind": kind, "text": text} for kind, text in goal.delivery_requirements],
                      execution_methods=list(goal.execution_methods))
    restored, = assess_request(question, [saved])
    assert restored.context == goal.context and restored.delivery_requirements == goal.delivery_requirements


@pytest.mark.parametrize("task_starts_with_header", [False, True])
def test_inline_counted_facts_require_one_outcome_per_item_and_keep_shared_source(task_starts_with_header):
    from app.ndt.agent import LeadDelivery

    source = "只使用下列国家标准官方页面"
    date, second = "GB/T 9445-2024 的实施日期", "该标准正文第 7 章的首句原文。"
    header = "分别核实两项：1. "
    first = header + date if task_starts_with_header else date
    unavailable = "页面未提供的项目请明确标为未核实。"
    url = "https://openstd.samr.gov.cn/bzgk/std/newGbInfo?hcno=1BDF9EF0416E91987415A945B2E0C133"
    question = f"{source}，{header}{date}；2. {second}{unavailable}{url}"
    outcomes = [{"role": "outcome", "outcome_basis": "明确核实该项事实", "need": "public_source", "task": task}
                for task in (first, second)]
    outcomes[0]["context"] = [] if task_starts_with_header else [header]
    outcomes[1]["context"] = ["2."]
    modifiers = [{"role": "source_requirement", "task": source, "for_goals": [1, 2]},
                 {"role": "source_requirement", "task": url, "for_goals": [1, 2]},
                 {"role": "output_requirement", "task": unavailable, "for_goals": [1, 2]}]

    def assess(parts):
        return assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes)

    goals = assess([*outcomes, *modifiers])
    assert [goal.text for goal in goals] == [first, second]
    assert all(goal.delivery_requirements == (("source", source), ("source", url), ("output", unavailable)) for goal in goals)
    restored = [RouteGoal(task=goal.text, need=goal.need, context=list(goal.context)) for goal in goals]
    assert assess_request(question, restored)[1].context == goals[1].context
    with pytest.raises(ValueError, match="missing"):
        assess([{**outcomes[0], "task": date.partition(" 的")[0]}, {**outcomes[1], "task": "实施日期"}, *modifiers])


@pytest.mark.parametrize("prefix_in_outcome", [False, True])
def test_two_fields_share_original_source_prefix_without_sharing_project_purpose(prefix_in_outcome):
    from app.ndt.agent import LeadDelivery

    purpose, source = "为了给项目资料做索引", "请用国家标准官方详情页"
    record, citation, method = "GB/T 15822.1-2024", "附来源链接及支撑原文", "按编号或中文关键词找都可以"
    title = f"核实 {record} 的中文名称"
    question = f"{purpose}，{source}{title}和实施日期，{citation}。{method}。"
    first = source + title if prefix_in_outcome else title
    second = "和实施日期" if prefix_in_outcome else "实施日期"
    declared_source = source
    parts = [{"role": "outcome", "outcome_basis": "核实本项独立字段", "need": "public_source", "task": task}
             for task in (first, second)]
    parts[0]["context"] = [purpose]
    parts[1].update(source_context=record, context=[] if prefix_in_outcome else ["和"])
    parts.extend([{"role": role, "task": text, "for_goals": [1, 2]} for role, text in (
        ("source_requirement", declared_source), ("citation_requirement", citation), ("execution_method", method))])
    goals = assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes)
    assert [goal.text for goal in goals] == [first, second]
    assert goals[1].source_context == record
    for goal in goals:
        assert goal.delivery_requirements[0] == ("source", declared_source.removesuffix("核实"))
        assert goal.execution_methods == (method,)
    assert purpose in goals[0].worker_context and purpose not in goals[1].worker_context


@pytest.mark.parametrize(("purpose", "explicit_reference"), [("为了给项目资料做索引，", False), ("", True)])
def test_inline_official_detail_source_survives_split_catalog_route_and_replay(purpose, explicit_reference):
    from app.ndt.agent import LeadDelivery

    source, record = "请用国家标准官方详情页", "GB/T 15822.1-2024"
    first, second = f"{source}核实 {record} 的中文名称", "和实施日期"
    citation, unrelated = "附来源链接及支撑原文。", "另查市图书馆开放时间。"
    question = f"{purpose}{first}{second}，{citation}{unrelated}"
    parts = [{"role": "outcome", "outcome_basis": "核实本项独立事实", "need": "public_source", "task": task}
             for task in (first, second, unrelated)]
    if purpose:
        parts[0]["context"] = [purpose]
    if not explicit_reference:
        assert not parts[1].get("source_context")
    parts[1]["source_context"] = record
    parts.append({"role": "source_requirement", "task": source, "for_goals": [1, 2]})
    parts.append({"role": "source_requirement", "task": citation, "for_goals": [1, 2]})
    goals = assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes)
    assert [(goal.text, goal.source_context) for goal in goals] == [(first, ""), (second, record), (unrelated, "")]
    assert all(("source", source) in goal.delivery_requirements for goal in goals[:2])
    assert goals[2].delivery_requirements == ()
    work = bind_dispatch(goals, dispatch(second, goals[1].id, "date")["args"]["action"], routed=True)
    assert source in work["task"] and record in work["task"] and first not in work["task"]
    assert not purpose or purpose.rstrip("，") not in work["task"]

    saved = [RouteGoal(task=goal.text, need=goal.need, source_context=goal.source_context, context=list(goal.context),
                       delivery_requirements=[{"kind": kind, "text": text} for kind, text in goal.delivery_requirements]) for goal in goals]
    assert [goal.delivery_requirements for goal in assess_request(question, saved)] == [goal.delivery_requirements for goal in goals]


def test_explicit_purpose_belongs_to_its_assigned_outcome_only():
    from app.ndt.agent import LeadDelivery

    purpose, local, public = "为了核对项目内部交接资料", "请列出当前项目交接记录", "查询市图书馆开放时间"
    question = f"{purpose}，{local}；{public}。"
    parts = [{"role": "outcome", "outcome_basis": "交付当前请求中的独立信息", "task": task, "need": need}
             for task, need in ((public, "public_source"), (local, "project"))]
    parts[1]["context"] = [purpose]
    remote, project = assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes)
    assert project.context == (purpose,) and remote.context == ()
    work = bind_dispatch([remote, project], dispatch(public, remote.id, "public")["args"]["action"], routed=True)
    assert purpose not in work["task"]


def test_private_document_split_keeps_authored_source_and_conditional_continuation():
    from app.ndt.agent import LeadDelivery

    private = "只查我自己的私人知识库"
    named = f"{private}，打开《值守交接资料》。"
    first, tail = "请报告首段的交接流水号", "和末段的封存标记"
    citation, continuation = "并分别逐字引用所在短句", "如果首次读取只返回片段，请用原资料的续读引用取到尾段"
    restriction, purpose = "不要联网或使用其他资料", "这是软件流程验证。"
    question = f"{named}{first}{tail}，{citation}。{continuation}。{restriction}。{purpose}"
    parts = [{"role": "outcome", "outcome_basis": "核实指定资料中的独立事实", "need": "project", "operation": "read",
              "output": "answer", "task": task, "context": [context]} for task, context in ((first, named), (tail, continuation + "。"))]
    parts[0]["context"].append(purpose)
    parts[1]["context"].append(named)
    parts.extend({"role": role, "task": text, "for_goals": owners} for role, text, owners in (
        ("source_requirement", private, [1, 2]), ("source_requirement", restriction, [1, 2]),
        ("citation_requirement", citation, [1, 2]), ("execution_method", continuation, [2])))
    routes = LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes

    goals = assess_request(question, routes)
    assert [goal.text for goal in goals] == [first, tail]
    assert all(named in goal.worker_context and ("source", restriction) in goal.delivery_requirements
               and ("citation", citation) in goal.delivery_requirements for goal in goals)
    assert all(continuation not in text for text in goals[0].worker_context) and goals[1].execution_methods == (continuation,)
    assert purpose in goals[0].context and purpose not in goals[1].context
    work = bind_dispatch(goals, {"operation": "delegate", "expert": "ndt-standards-expert", "task": tail,
                                 "user_goal_ids": [goals[1].id]}, routed=True)
    assert all(text in work["task"] for text in (named, continuation, restriction, citation))
    assert purpose not in work["task"] and first not in work["task"]

    saved = [RouteGoal(task=goal.text, need=goal.need, output=goal.output, operation=goal.operation, context=list(goal.context),
                      delivery_requirements=[{"kind": kind, "text": text} for kind, text in goal.delivery_requirements],
                      execution_methods=list(goal.execution_methods)) for goal in goals]
    assert [goal.worker_context for goal in assess_request(question, saved)] == [goal.worker_context for goal in goals]
    with pytest.raises(ValueError, match="distinct anchor"):
        assess_request(question, [routes[0], routes[1].model_copy(update={"task": first}), *routes[2:]])
    with pytest.raises(ValueError, match="列出预警项"):
        assess_request(question.removesuffix(purpose) + "请另外列出预警项。" + purpose, routes)


@pytest.mark.parametrize("split", [False, True])
def test_named_private_read_preserves_every_field_in_one_dispatch(split):
    opening = "只查个人知识库，打开《交班记录》。"
    first, second = "请报告首页的批号", "末页的复核标签"
    citation, restriction, purpose = "分别逐字引用", "不要联网或使用其他资料。", "这是软件流程验证。"
    question = f"{opening}{first}和{second}，{citation}。{restriction}{purpose}"
    tasks = [opening + first, "和" + second] if split else [f"{first}和{second}"]
    context = [f"{citation}。", restriction + purpose]
    outcome = {"role": "outcome", "outcome_basis": "核对已指定资料中要求的字段并提供原文",
               "constraints": {"library": "private"}, "need": "project", "output": "answer", "operation": "read"}
    routes = [{**outcome, "task": task, "context": context if split else [opening, *context]} for task in tasks]
    routes.append({"role": "source_requirement", "task": restriction, "for_goals": list(range(1, len(tasks) + 1))})
    decision = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "intake",
                         "args": {"kind": "route", "routes": routes}}])
    _, answer = run([HumanMessage(content=question, id="new-turn")], decision)
    assert len(answer.tool_calls) == 1 and answer.tool_calls[0]["name"] == "ndt_action"
    assigned = answer.tool_calls[0]["args"]["action"]
    assert assigned["user_goal_ids"] == [f"g{i}" for i in range(1, len(tasks) + 1)]
    assert all(text in assigned["task"] for text in (opening, first, second, restriction))
    assert set(assigned["tools"]) == {"search_private_knowledge", "read_private_evidence"}


def test_private_read_does_not_duplicate_a_heading_from_compound_context():
    from app.ndt.agent import LeadDelivery

    source = "只查个人知识库"
    context = f"{source}，打开《交班记录》。演练沿用既有资料。"
    first, second = "请报告首页的批号", "末页的复核标签"
    text = f"{context}{first}和{second}。{source}。"
    base = {"role": "outcome", "need": "project", "operation": "read", "output": "answer", "outcome_basis": "核对资料所问字段"}
    routes = [{**base, "task": first, "context": [context]}, {**base, "task": "和" + second},
              {"role": "source_requirement", "task": source, "for_goals": [1, 2]}]
    goals = assess_request(text, LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes)
    assert goals[0].context == (context, source)
    assert goals[1].context == (source,)


@pytest.mark.parametrize("source_in_task", [False, True])
def test_private_read_counts_same_owner_typed_annotations_once(source_in_task):
    from app.ndt.agent import LeadDelivery
    from app.ndt.delivery_goals import shared_private_document

    scope = "只查个人知识库"
    source = f"{scope}，打开《交班记录》。"
    citation = "并逐字引用原句"
    restriction, purpose = "不要联网。", "这是软件流程验证。"
    report = f"请报告记录编号，{citation}。"
    context = restriction + purpose
    if source_in_task:
        source_requirement = {"role": "source_requirement", "task": restriction, "for_goals": [1]}
        citation += "。"
    else:
        source_requirement = {"role": "source_requirement", "task": scope, "for_goals": [1]}
    routes = [{"role": "outcome", "constraints": {"library": "private"}, "need": "project", "operation": "read", "output": "answer",
               "outcome_basis": "核对指定私库记录的编号并引用原文",
               "task": source + report if source_in_task else report,
               "context": [context] if source_in_task else [source, context]}, source_requirement,
              {"role": "citation_requirement", "task": citation, "for_goals": [1]}]
    if not source_in_task:
        routes.append({"role": "execution_method", "task": restriction, "for_goals": [1]})
    goals = assess_request(source + report + context, LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes)
    assert shared_private_document(goals)
    assert goals[0].delivery_requirements == (("source", source_requirement["task"]), ("citation", citation))
    assert restriction in (*goals[0].execution_methods, *(text for _, text in goals[0].delivery_requirements))


@pytest.mark.parametrize("owners", [[2], [1, 2]])
def test_embedded_citation_does_not_cover_another_goals_requirement(owners):
    from app.ndt.agent import LeadDelivery

    citation = "并逐字引用原句。"
    first, second = "请解释记录来源，" + citation, "请解释报名办法。"
    routes = [{"role": "outcome", "task": task, "need": "self_contained", "output": "answer", "operation": "read",
               "outcome_basis": "说明独立目标"} for task in (first, second)]
    routes.append({"role": "citation_requirement", "task": citation, "for_goals": owners})
    with pytest.raises(ValueError, match="distinct, nonoverlapping"):
        assess_request(first + second, LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes)


def test_numbered_outcomes_allow_original_markers_and_owned_citation_suffix():
    from app.ndt.agent import LeadDelivery

    source, citation = "只查公共知识库中的 NDT-TEST-724 2024版。", "逐字引用并给页码。"
    first, second = f"1. 核实第6条的登记项目。{citation}", f"2. 核实第7条的复核项目。{citation}"
    text = f"{source}分别核对两项：{first}{second}"
    routes = [{"role": "outcome", "task": task, "need": "standard", "context": ["分别核对两项："], "constraints": {"library": "public"}, "outcome_basis": "核对指定条款的记录要求"}
              for task in (first, second)]
    routes += [{"role": "source_requirement", "task": source, "for_goals": [1, 2]},
               {"role": "citation_requirement", "task": citation, "for_goals": [1, 2]}]
    goals = assess_request(text, LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes)
    assert [goal.text for goal in goals] == [first, second]
    assert all(("citation", citation) in goal.delivery_requirements for goal in goals)
    decision = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "intake",
                         "args": {"kind": "route", "routes": routes}}])
    _, response = run([HumanMessage(content=text, id="new-turn")], decision)
    actions = [call["args"]["action"] for call in response.tool_calls]
    assert [action["user_goal_ids"] for action in actions] == [["g1"], ["g2"]]
    assert all(action["tools"] == ["search_public_standards", "read_public_standard"] for action in actions)
    assert all(source in action["task"] for action in actions)
    assert first in actions[0]["task"] and first not in actions[1]["task"]
    assert second in actions[1]["task"] and second not in actions[0]["task"]


def test_read_only_analysis_input_advice_does_not_assign_the_prohibition():
    from app.ndt.agent import LeadDelivery

    data, query = "原始检测数据尚未提供。", "请说明完成分析至少需要哪些输入"
    limit = "不要启动分析、填写估计值或保存成果。"
    routes = [{"role": "outcome", "task": query, "need": "expert", "outcome_basis": "交付分析前须核对的资料",
               "context": [data], "output": "answer", "operation": "read"},
              {"role": "execution_method", "task": limit, "for_goals": [1]}]
    goals = assess_request(f"{data}{query}。{limit}", LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes)
    assert len(goals) == 1 and goals[0].text == query
    assert limit in goals[0].execution_methods


@pytest.mark.parametrize("separate_request", [False, True])
def test_numeric_records_stay_inputs_to_one_supplied_comparison(separate_request):
    first = "各组领用记录如下：甲组领用 16 件、归还 12 件"
    if separate_request:
        first += "，先报告甲组归还率"
    ask = "仅依据这些数字比较哪组归还率更高，并简要概括"
    second = f"乙组领用 10 件、归还 9 件。{ask}"
    prompt = f"{first}；{second}。"
    common = {"role": "outcome", "outcome_basis": "使用题中数字求得所需比率",
              "need": "self_contained", "output": "answer", "operation": "compute"}
    decision = AIMessage(content="", tool_calls=[{"id": "intake", "name": "ndt_delivery", "args": {
        "kind": "route", "routes": [{**common, "task": first}, {**common, "task": second, "depends_on": [1]}]}}])
    if not separate_request:
        decision.tool_calls[0]["args"]["routes"] = [{**common, "task": second, "context": [first]}]
    _, response = run([HumanMessage(content=prompt, id="numeric-turn")], decision)
    goals = response.additional_kwargs["ndt_goal_progress"]["goals"]
    if separate_request:
        assert [goal["text"] for goal in goals] == [first, second]
        assert goals[1]["depends_on"] == [1]
        assert not response.tool_calls
    else:
        assert len(goals) == 1 and goals[0]["text"] == second and goals[0]["context"] == [first]
        assert "depends_on" not in goals[0]
        assert len(response.tool_calls) == 1
        work = response.tool_calls[0]["args"]["action"]
        assert work["operation"] == "delegate_temporary" and work["tools"] == [] and work["user_goal_ids"] == ["g1"]
        assert first in work["task"] and second in work["task"]


def test_explicit_standard_detail_lookup_gets_typed_intake_before_dispatch():
    goal = "请通过国家标准官方详情页核实 GB/T 9444-2019 的实施日期"
    requirement = "附原文和链接。"
    routes = [{"role": "outcome", "task": goal, "need": "public_source", "outcome_basis": "核实指定版标准的实施日期",
               "output": "answer", "operation": "read"},
              {"role": "citation_requirement", "task": requirement, "for_goals": [1]}]
    decision = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "intake",
                         "args": {"kind": "route", "routes": routes}}])
    routed, result = run([HumanMessage(content=f"{goal}。{requirement}", id="web-turn")], decision, web=True)
    assert any(message.name == "goal_intake" for message in routed.messages)
    assert result.additional_kwargs["ndt_goal_progress"]["goals"][0]["need"] == "public_source"


def test_outcome_overlap_cannot_be_excused_by_a_contained_modifier():
    from app.ndt.agent import LeadDelivery

    first, second = "核实开放时间和核实票价", "核实票价"
    declaration = LeadDelivery.model_validate({"kind": "route", "routes": [
        {"role": "outcome", "task": task, "need": "public_source", "outcome_basis": "核实用户要求的独立事实"}
        for task in (first, second)] + [{"role": "source_requirement", "task": second, "for_goals": [1]}]})
    with pytest.raises(ValueError, match="distinct, nonoverlapping"):
        assess_request(first, declaration.routes)


@pytest.mark.parametrize("opening,closing", [("（", "）"), ("“", "”"), ("`", "`")])
def test_numbered_language_inside_quoted_material_has_one_outcome(opening, closing):
    from app.ndt.agent import LeadDelivery

    task = f"请翻译以下原文{opening}说明，分别核实两项：1. 实施日期；2. 正文首句{closing}。"
    declaration = LeadDelivery.model_validate({"kind": "route", "routes": [{"role": "outcome", "task": task,
        "need": "self_contained", "outcome_basis": "翻译用户给出的原文"}]})
    goal, = assess_request(task, declaration.routes)
    assert goal.text == task


def test_fallback_preserves_unsplit_text_until_an_explicit_route_is_bound():
    first = "核实本次办理时限；并请附上官方原文链接\n结果用表格展示"
    second = "用表格展示核定的期限和收费"
    question = f"{first}；{second}"
    assert [(g.id, g.text) for g in user_goals(question)] == [("g1", question)]
    legacy = [g.text for g in user_goals(question, attach_delivery=False)]
    assert legacy == [question]
    explicit = "请分别完成两项：\n1. 核实办理时限\n2. 附发布方链接"
    assert [g.text for g in user_goals(explicit)] == [explicit]
    result = "核实办理时限；整理为表格"
    assert [g.text for g in user_goals(result)] == [result]


def test_fallback_dispatch_and_delivery_keep_a_format_requirement_with_its_document():
    task, requirement = "请起草会议通知", "结果用表格展示"
    question = f"{task}；{requirement}"
    answer = "会议通知\n\n| 事项 | 安排 |\n| --- | --- |\n| 会议时间 | 待确认 |"
    works = []

    def execute(action: dict):
        works.append(action)
        return {"state": "succeeded", "data": accepted_delivery(answer)}

    model = CaptureModel(responses=[AIMessage(content="", tool_calls=[dispatch(task, "g1", "draft")]),
                                    declaration("formal_document", answer, "draft")])
    tool = StructuredTool.from_function(execute, name="ndt_action", description="Draft a notice")
    graph = create_agent(model, tools=[tool], middleware=[FormalDraftDelegationMiddleware()])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question)]}))["messages"]
    assert len(works) == 1 and works[0]["user_goal_ids"] == ["g1"]
    assert question in works[0]["task"] and messages[-1].text == answer
    assert [g["goal_id"] for g in messages[-1].additional_kwargs["ndt_delivery"]["goals"]] == ["g1"]


@pytest.mark.parametrize("scope", ["legacy_unbound", "legacy_bound", "grouped_bound"])
def test_fallback_delivery_preserves_the_shape_used_by_an_existing_worker_receipt(scope):
    question = "核对登记时段；结果用表格展示；确认办理次数"
    grouped = scope == "grouped_bound"
    goals = user_goals(question, attach_delivery=grouped)
    last = goals[-1]
    answer = "已核对登记，共办理两次。"
    messages = exchange(question, accepted_delivery(answer),
                        {"operation": "delegate", "task": last.text, "user_goal_ids": [last.id]})
    messages[0].id = "existing-fallback"
    if scope != "legacy_unbound":
        messages[1].additional_kwargs["ndt_dispatch_scope"] = canonical_json_hash([
            messages[0].id, [(goal.id, goal.text) for goal in goals]])
    rows = [{"goal_id": g.id, "status": "gap"} for g in goals[:-1]]
    rows.append({"goal_id": last.id, "answer": answer, "source_call_ids": ["worker"]})
    response = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages, review(*rows)))
    assert answer in response.text
    assert [(row["goal_id"], row["source_call_ids"]) for row in response.additional_kwargs["ndt_delivery"]["goals"]] == [
        (g.id, []) for g in goals[:-1]] + [(last.id, ["worker"])]


def test_fresh_outcome_requires_reviewable_result_basis_but_saved_routes_do_not():
    from app.ndt.agent import LeadDelivery

    outcome = {"role": "outcome", "task": "核实通知的截止日期", "need": "public_source"}
    for basis in (None, "", "   "):
        fields = outcome if basis is None else {**outcome, "outcome_basis": basis}
        with pytest.raises(ValueError):
            LeadDelivery.model_validate({"kind": "route", "routes": [fields]})
    basis = "用户需要知道这份通知要求的截止日期是什么。"
    parsed = LeadDelivery.model_validate({"kind": "route", "routes": [{**outcome, "outcome_basis": basis}]})
    goal = assess_request(outcome["task"], parsed.routes)[0]
    assert goal.outcome_basis == basis and goal.text == outcome["task"]
    work = bind_dispatch([goal], dispatch(outcome["task"], "g1", "basis")["args"]["action"])
    assert work["task"] == outcome["task"] and basis not in work["task"]
    assert assess_request(outcome["task"], [RouteGoal(**outcome)])[0].outcome_basis == ""


def test_parallel_fact_fields_keep_shared_subject_when_dispatched_separately():
    from app.ndt.agent import LeadDelivery

    subject, first, second, requirement = "市展馆", "核实市展馆开放时间", "预约方式", "两项均注明发布来源"
    basis = "说明同一公共场所的另一项事实；不得用本说明替换原请求。"
    routes = [
        {"role": "outcome", "outcome_basis": "该场所何时开放", "task": first, "need": "public_source"},
        {"role": "outcome", "outcome_basis": basis, "task": second, "need": "public_source", "source_context": subject, "context": ["和"]},
        {"role": "citation_requirement", "task": requirement, "for_goals": [1, 2]},
    ]
    works = []

    def execute(action: dict):
        works.append(action)
        return {"state": "succeeded", "data": accepted_delivery("来源尚待确认")}

    question = f"{first}和{second}；{requirement}"
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "route", "name": "ndt_delivery", "args": {"kind": "route", "routes": routes}}]),
        AIMessage(content="", tool_calls=[dispatch(first, "g1", "first"), dispatch(second, "g2", "second")]),
        review({"goal_id": "g1", "status": "gap"}, {"goal_id": "g2", "status": "gap"}),
    ])
    worker = StructuredTool.from_function(execute, name="ndt_action", description="Capture separate public assignments")
    result = asyncio.run(create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware(web_search_enabled=True)])
                         .ainvoke({"messages": [HumanMessage(content=question)]}))["messages"]
    assert len(works) == 2
    assert all(subject in work["task"] and requirement in work["task"] for work in works)
    assert works[1]["user_goal_ids"] == ["g2"] and basis not in works[1]["task"] and first not in works[1]["task"]
    saved = next(m.additional_kwargs["ndt_goal_progress"] for m in result if m.additional_kwargs.get("ndt_goal_progress"))
    assert saved["goals"][1]["source_context"] == subject and saved["goals"][1]["outcome_basis"] == basis
    with pytest.raises(ValueError, match="Source context"):
        assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": [
            routes[0], {**routes[1], "source_context": "a different institution"}, routes[2]]}).routes)


@pytest.mark.parametrize("question", [
    "请分别核实市展馆创办日期（年、月、日）和市展馆所在城市；两项均附发布方原文链接。只核实这两项事实。",
    "分别确认本馆开放时间及预约方式；这两项都注明出处。",
    "核对甲展馆地址、乙展馆票价以及丙展馆开放时间。仅核对上述三项事实。",
])
def test_fresh_route_owns_fact_count_but_must_cover_the_question(question):
    from app.ndt.agent import LeadDelivery

    proposed = LeadDelivery.model_validate({"kind": "route", "routes": [{
        "role": "outcome", "outcome_basis": "需要回答首项事实", "task": question, "need": "public_source"}]})
    assert [g.text for g in assess_request(question, proposed.routes)] == [question]
    with pytest.raises(ValueError, match="missing"):
        assess_request(question, [proposed.routes[0].model_copy(update={"task": question[:4]})])


@pytest.mark.parametrize("question", [
    "核实同一活动的开始日期（年、月、日）；附两条发布来源。",
    "分别用中文和英文解释某术语；两项都附来源。",
    "查找三篇活动通知并核对日期；三项都附来源。",
    "核实分类标题“分别核实甲和乙；两项都附来源”的含义。",
    "解释文本‘分别核实甲和乙；只核实这两项事实’的语法。",
    "解释代码 `分别核实甲和乙；两项都附来源`。",
    "分别核实该日期的字段（年、月、日）；三个字段均注明来源。",
    "核实活动的两个日期字段；如果需要回答这两项问题，请先询问。",
    "核实该标准的名称和实施日期；附官方链接。",
    "核实此次运行的开始及结束时间；给出两项读数。",
    "如果有需要，分别核实活动地点和开放时间；两项都附来源。",
    "不要分别核实活动地点和开放时间；两项都附来源只是示例。",
    "分别核实活动地点和开放时间；两项都附来源。另核实费用。",
    "核实日期字段（年、月（日历月份）及日）；仅核实这三项事实。",
])
def test_referenced_fact_count_does_not_split_fields_methods_materials_or_quotes(question):
    from app.ndt.agent import LeadDelivery

    proposed = LeadDelivery.model_validate({"kind": "route", "routes": [{
        "role": "outcome", "outcome_basis": "回答同一事项或交付要求的结果", "task": question, "need": "public_source"}]})
    goals = assess_request(question, proposed.routes)
    assert len(goals) == 1 and goals[0].text == question


@pytest.mark.parametrize("connector", ["和", "及", "与", "以及"])
def test_explicit_fact_arity_preserves_each_outcome_and_shared_requirements(connector):
    from app.ndt.agent import LeadDelivery

    first, second = "请分别核实展馆创办日期（年、月（日历月份）、日）", "展馆所在城市"
    requirement = "两项均注明出处。仅核实这两项事实。"
    question = f"{first} {connector} {second}；{requirement}"
    parts = [{"role": "outcome", "task": text, "need": "public_source", "outcome_basis": "本项独立待核实事实"}
             for text in (first, second)]
    parts[1]["context"] = [connector]
    modifier = {"role": "citation_requirement", "task": requirement, "for_goals": [1, 2]}
    goals = assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": [*parts, modifier]}).routes)
    assert [goal.text for goal in goals] == [first, second]
    assert all(goal.delivery_requirements == (("citation", requirement),) for goal in goals)
    # Explicit arity also rejects splitting a field into an extra outcome.
    over_split = [{**parts[0], "task": "请分别核实展馆创办日期"}, {**parts[0], "task": "创办日期（年、月（日历月份）、日）"},
                  parts[1], {**modifier, "for_goals": [1, 2, 3]}]
    with pytest.raises(ValueError, match="nonoverlapping"):
        assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": over_split}).routes)


def test_missing_fact_retries_before_dispatch_and_keeps_shared_requirements():
    first, second = "请分别核实市展馆创办日期（年、月、日）", "市展馆所在城市"
    requirement = "两项均附发布方原文链接。只核实这两项事实。"
    question = f"{first}和{second}；{requirement}"
    bad = route(first, need="public_source")
    good = route(first, second, need="public_source")
    good.tool_calls[0]["args"]["routes"][1]["context"] = ["和"]
    good.tool_calls[0]["args"]["routes"].append({"role": "citation_requirement", "task": requirement, "for_goals": [1, 2]})
    works = []

    def execute(action: dict):
        works.append(action)
        return {"state": "succeeded", "data": accepted_delivery("尚未取得来源")}

    model = CaptureModel(responses=[bad, good, AIMessage(content="", tool_calls=[
        dispatch(first, "g1", "first"), dispatch(second, "g2", "second")]),
        review({"goal_id": "g1", "status": "gap"}, {"goal_id": "g2", "status": "gap"})])
    worker = StructuredTool.from_function(execute, name="ndt_action", description="Capture original independent outcomes")
    result = asyncio.run(create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware(web_search_enabled=True)])
                         .ainvoke({"messages": [HumanMessage(content=question)]}))["messages"]
    assert [work["user_goal_ids"] for work in works] == [["g1"], ["g2"]]
    assert all(requirement in work["task"] for work in works)
    assert first in works[0]["task"] and second not in works[0]["task"]
    assert second in works[1]["task"] and first not in works[1]["task"]
    saved = next(m.additional_kwargs["ndt_goal_progress"] for m in result if m.additional_kwargs.get("ndt_goal_progress"))
    assert [g["text"] for g in saved["goals"]] == [first, second]
    assert any(m.additional_kwargs.get("ndt_intake_retry") for m in result)


def test_saved_merged_contract_is_not_reclassified_by_new_referenced_count_guard():
    first = "请分别核实市展馆创办日期和市展馆所在城市"
    requirement = "两项均附发布方链接。只核实这两项事实。"
    question = f"{first}；{requirement}"
    saved = {"id": "g1", "text": first, "need": "public_source", "context": [requirement]}
    assert len(assess_request(question, [RouteGoal(task=first, need="public_source", context=[requirement])])) == 1
    works = []

    def execute(action: dict):
        works.append(action)
        return {"state": "succeeded", "data": accepted_delivery("来源尚待确认")}

    model = CaptureModel(responses=[AIMessage(content="", tool_calls=[dispatch(first, "g1", "read")]),
                                   review({"goal_id": "g1", "status": "gap"})])
    worker = StructuredTool.from_function(execute, name="ndt_action", description="Restore the existing issued goal")
    asyncio.run(create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware(web_search_enabled=True)])
                .ainvoke({"messages": [HumanMessage(content=question, id="saved-turn"), AIMessage(content="", additional_kwargs={
                    "ndt_goal_progress": {"turn": "saved-turn", "goals": [saved]}})]}))
    assert len(works) == 1 and works[0]["user_goal_ids"] == ["g1"]
    assert first in works[0]["task"] and requirement in works[0]["task"]
    assert not any(m.name == "goal_intake" for sent in model.captured for m in sent)


@pytest.mark.parametrize("field", ["task", "source_context"])
def test_invalid_fresh_route_feedback_identifies_the_field_without_echoing_model_text(field):
    from app.ndt.agent import LeadDelivery

    first, second = "核实展馆创办日期", "展馆所在城市"
    question = f"{first}和{second}"
    parts = [{"role": "outcome", "task": text, "need": "public_source", "outcome_basis": "核实本项事实"}
             for text in (first, second)]
    invalid = f"{first} {second}" if field == "task" else question
    parts[1][field] = invalid
    with pytest.raises(ValueError) as failure:
        assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": parts}).routes)
    assert field in str(failure.value) and "outcome position" in str(failure.value) and "2" in str(failure.value)
    assert invalid not in str(failure.value)
    assert "连续" in str(failure.value) if field == "task" else "留空" in str(failure.value)


@pytest.mark.parametrize("question,first,second", [
    ("1. 核对尺寸\n2. 说明交付要求", "核对尺寸", "说明交付要求"),
    ("- Confirm the interval\n- Summarize the distribution", "Confirm the interval", "Summarize the distribution"),
    ("核对尺寸，另外说明交付要求。", "核对尺寸", "说明交付要求"),
])
def test_every_source_requirement_must_be_covered_or_routed_again(question, first, second):
    with pytest.raises(ValueError, match="missing"):
        assess_request(question, [RouteGoal(task=first, need="expert")])
    worker = StructuredTool.from_function(lambda action: {"state": "succeeded", "data": accepted_delivery(action["task"])},
                                          name="ndt_action", description="Delegate one goal")
    complete = route(first, second)
    complete.tool_calls[0]["args"]["routes"][1]["context"] = [question.split(first)[1].split(second)[0]]
    model = CaptureModel(responses=[route(first), complete, AIMessage(content="", tool_calls=[
        dispatch(first, "g1", "one"), dispatch(second, "g2", "two")]), review(
        {"goal_id": "g1", "answer": "review A", "source_call_ids": ["one"]},
        {"goal_id": "g2", "answer": "review B", "source_call_ids": ["two"]})])
    result = asyncio.run(create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware()])
                         .ainvoke({"messages": [HumanMessage(content=question)]}))
    final = result["messages"][-1]
    assert final.text == "review A\n\nreview B"
    assert [r["source_call_ids"] for r in final.additional_kwargs["ndt_delivery"]["goals"]] == [["one"], ["two"]]


@pytest.mark.parametrize("request_text", ["把以下清单排序：\n1. 蓝\n2. 红", "Summarize these readings:\n- Low\n- High"])
def test_list_of_source_data_can_belong_to_a_single_goal(request_text):
    goals = assess_request(request_text, [RouteGoal(task=request_text, need="self_contained")])
    assert len(goals) == 1 and goals[0].text == request_text


@pytest.mark.parametrize("read_project", [False, True])
def test_project_intake_binds_required_rows_and_context_to_their_goal(read_project):
    query, draft, process = "先查阅现行标准", "再据此生成检测方案", "依据该方案处理检测数据"
    specimen, constraint = "试件为 DEMO-P01、DEMO-P02", "方案须逐件列出试件编号"
    request = f"{query}。\n{draft}。\n- {specimen}\n- {constraint}\n{process}"
    routes = [
        RouteGoal(task=query, need="standard", output="standard_evidence", operation="read"),
        RouteGoal(task=draft, need="project", output="plan", operation="preview", context=[specimen, constraint],
                  required_rows=["DEMO-P01", "DEMO-P02"], depends_on=[1]),
        RouteGoal(task=process, need="project", output="analysis", operation="compute", depends_on=[2]),
    ]
    goals = assess_request(request, routes)
    assert len(goals) == 3 and goals[1].depends_on == ("g1",)
    assert goals[1].required_rows == ("DEMO-P01", "DEMO-P02")
    with pytest.raises(ValueError, match="Required rows must quote"):
        assess_request(request, [routes[0], routes[1].model_copy(update={"required_rows": ["DEMO-P0"]}), routes[2]])
    with pytest.raises(ValueError, match="acyclic"):
        assess_request(request, [routes[0].model_copy(update={"depends_on": [2]}), *routes[1:]])

    with pytest.raises(ValueError, match="execution plan"):
        bind_dispatch(goals, dispatch(draft, "g2", "draft")["args"]["action"])
    plan = {"operation": "plan", "nodes": [
        {"node_id": "standard", "user_goal_ids": ["g1"], "task": query},
        {"node_id": "draft", "worker": "ndt-plan-engineer", "user_goal_ids": ["g2"], "task": draft,
         "depends_on": ["standard"], "document_acceptance": {"kind": "plan", "intent": "preview", "required_rows": []},
         "report_source": {"analysis_id": "model-supplied", "result_id": "model-supplied", "output_sha256": "a" * 64}},
        {"node_id": "data", "user_goal_ids": ["g3"], "task": process, "depends_on": ["draft"]},
    ]}
    if read_project:
        plan["nodes"][1].update(acceptance="ndt_action_verified", required_operations=["draft_read"])
    bounded = bind_dispatch(goals, plan)
    assert bounded["nodes"][0]["task"] == query
    assert all(fragment in bounded["nodes"][1]["task"] for fragment in (specimen, constraint))
    assert bounded["nodes"][1]["document_acceptance"]["required_rows"] == ["DEMO-P01", "DEMO-P02"]
    assert "report_source" not in bounded["nodes"][1]
    assert bind_dispatch(goals, bounded) == bounded
    plan["nodes"][1]["worker"] = "ndt-standards-expert"
    with pytest.raises(ValueError, match="upstream"):
        bind_dispatch(goals, plan)
    plan["nodes"][1]["worker"] = "ndt-plan-engineer"
    plan["nodes"][1]["depends_on"] = []
    with pytest.raises(ValueError, match="upstream"):
        bind_dispatch(goals, plan)


def test_project_intake_runs_before_standard_fast_path_for_connected_deliverables():
    query, draft = "先查标准", "再据此出方案"
    routes = [
        {"role": "outcome", "outcome_basis": "需要完成标准核验或正式文稿成果", "task": query, "need": "standard", "output": "standard_evidence", "operation": "read"},
        {"role": "outcome", "outcome_basis": "需要完成标准核验或正式文稿成果", "task": draft, "need": "project", "output": "plan", "operation": "preview", "depends_on": [1]},
    ]
    proposed = AIMessage(content="", tool_calls=[{"id": "typed-route", "name": "ndt_delivery",
                                                  "args": {"kind": "route", "routes": routes}}])
    user = HumanMessage(content=query + draft, id="project-1")

    async def intake():
        async def classify(model_request):
            assert [tool.name for tool in model_request.tools] == ["ndt_delivery"]
            return ModelResponse(result=[proposed])

        return await FormalDraftDelegationMiddleware(project_intake=True).awrap_model_call(request([user]), classify)

    result = asyncio.run(intake()).result[-1]
    assert result.additional_kwargs["ndt_goal_progress"]["goals"][1] == {
        "id": "g2", "text": draft, "need": "project", "reason": "", "output": "plan", "operation": "preview", "depends_on": [1],
        "outcome_basis": routes[1]["outcome_basis"],
    }
    preview = assess_request(draft, [RouteGoal(task=draft, need="project", output="plan", operation="preview")])
    action = {"operation": "delegate", "task": draft, "write_operations": ["draft_create"]}
    with pytest.raises(ValueError, match="does not permit this write"):
        bind_dispatch(preview, action)


def test_split_lead_only_material_does_not_enter_the_work_order():
    goal, boundary, material = "核对项目档案", "仅供主会话查看：", "内部批号 secret-A"
    routes = [RouteGoal(task=goal, need="project", context=[boundary, material], output="answer", operation="read")]
    goals = assess_request(f"{goal}。{boundary}{material}", routes)
    bound = bind_dispatch(goals, dispatch(goal, "g1", "records")["args"]["action"])
    assert bound["task"] == goal


@pytest.mark.parametrize("header,items", [
    ("请分别完成以下两项", ("核对起始日期", "列出缺少的记录")),
    ("Complete the following two tasks", ("Check the start date", "List the missing records")),
    ("请分别回答以下问题", ("表中有多少条记录", "哪一项尚无来源")),
])
def test_route_cannot_omit_an_authored_item_from_the_delivery(header, items):
    question = header + ":\n" + "\n".join(f"{i}. {item}" for i, item in enumerate(items, 1))
    with pytest.raises(ValueError, match="separately requested"):
        assess_request(question, [RouteGoal(task=items[0], need="expert", context=[header])])
    assert [goal.text for goal in assess_request(question, [RouteGoal(task=text, need="expert", context=[header]) for text in items])] == list(items)


def test_provider_cannot_attach_its_own_goal_state_to_an_allowed_tool_call():
    task = "核对申请日期"
    user = HumanMessage(content=task, id="current-turn")
    proposed = AIMessage(content="", tool_calls=[dispatch(task, "g1", "date")], additional_kwargs={
        "ndt_goal_progress": {"turn": user.id, "goals": [{"id": "g1", "text": "另一个客户的订单", "need": "expert"}]},
        "ndt_dispatch_scope": "invented", "ndt_delivery": {"kind": "general", "answer": "未经核实"}})
    _, accepted = run([user], proposed)
    assert accepted.tool_calls[0]["args"]["action"]["task"] == task
    assert accepted.additional_kwargs["ndt_dispatch_scope"] != "invented"
    assert {"ndt_goal_progress", "ndt_delivery"}.isdisjoint(accepted.additional_kwargs)


@pytest.mark.parametrize("second_review", ["gap", "omit", "wrong_source", "no_review"])
def test_worker_outputs_need_an_explicit_scoped_review(second_review):
    goals = ("核对订单号", "核对订单日期")
    q = "；".join(goals)
    rows = [{"goal_id": "g1", "answer": "复核后的编号为 A。", "source_call_ids": ["one"]}]
    if second_review == "gap":
        rows.append({"goal_id": "g2", "answer": "已确认周五到货。", "status": "gap"})
    elif second_review == "wrong_source":
        rows.append({"goal_id": "g2", "answer": "错误引用编号。", "source_call_ids": ["one"]})
    decision = AIMessage(content="无来源的自由答复") if second_review == "no_review" else review(*rows)
    gap = {"goal_id": "g2", "status": "gap"}
    follow_up = [review({"goal_id": "g1", "status": "gap"}, gap)] if second_review == "no_review" else (
        [review(gap)] if second_review in {"omit", "wrong_source"} else [])
    model = CaptureModel(responses=[route(*goals), AIMessage(content="", tool_calls=[
        dispatch(goals[0], "g1", "one"), dispatch(goals[1], "g2", "two")]), decision, *follow_up])
    worker = StructuredTool.from_function(lambda action: {"state": "succeeded", "data": accepted_delivery("未审子任务原文")},
                                          name="ndt_action", description="Return draft")
    result = asyncio.run(create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware()])
                         .ainvoke({"messages": [HumanMessage(content=q)]}))
    final = result["messages"][-1]
    reviewed = final.additional_kwargs["ndt_delivery"]["goals"]
    assert [(r["status"], r["source_call_ids"]) for r in reviewed] == [
        ("gap", []) if second_review == "no_review" else ("completed", ["one"]), ("gap", [])]
    assert ("复核后的编号" in final.text) is (second_review != "no_review")
    assert all(text not in final.text for text in ("未审子任务原文", "错误引用", "无来源的自由答复"))
    if second_review == "gap":
        assert "已确认周五到货" not in final.text and goals[1] in reviewed[1]["answer"]


@pytest.mark.parametrize("recovers", [True, False])
def test_repeated_intake_after_a_worker_runs_retries_only_the_review(recovers):
    from deerflow.runtime.runs.worker import FinalResponseError

    goals = ("核对订单号", "核对订单日期")
    stale_route = route(*goals)
    decision = review({"goal_id": "g1", "answer": "订单号 A。", "source_call_ids": ["one"]},
                      {"goal_id": "g2", "answer": "周五到货。", "status": "gap"}) if recovers else stale_route
    work = []

    def worker(action: dict):
        work.append(action["task"])
        return {"state": "succeeded", "data": accepted_delivery("登记订单号 A。")}

    class ReviewModel(CaptureModel):
        def bind_tools(self, tools, **kwargs):
            if self.i >= 2:
                declaration = next(t for t in tools if t.name == "ndt_delivery")
                schema = declaration.args_schema.model_json_schema()["properties"]
                assert "route" not in schema["kind"]["enum"] and "routes" not in schema
                if self.i == 3:
                    assert [t.name for t in tools] == ["ndt_delivery"]
            return super().bind_tools(tools, **kwargs)

    model = ReviewModel(responses=[route(*goals), AIMessage(content="", tool_calls=[dispatch(goals[0], "g1", "one")]),
                                   stale_route, decision])
    graph = create_agent(model, tools=[StructuredTool.from_function(worker, name="ndt_action", description="Read order")],
                         middleware=[FormalDraftDelegationMiddleware()])
    call = graph.ainvoke({"messages": [HumanMessage(content="；".join(goals))]})
    if recovers:
        messages = asyncio.run(call)["messages"]
        final = messages[-1]
        assert "订单号 A。" in final.text and "周五" not in final.text
        assert [(row["status"], row["source_call_ids"]) for row in final.additional_kwargs["ndt_delivery"]["goals"]] == [
            ("completed", ["one"]), ("gap", [])]
    else:
        with pytest.raises(FinalResponseError):
            asyncio.run(call)
    assert work == [goals[0]] and len(model.captured) == 4


@pytest.mark.parametrize("repair_valid", [True, False])
def test_missing_review_of_a_covered_goal_preserves_already_accepted_sibling(repair_valid):
    from deerflow.runtime.serialization import serialize_channel_values

    goals = ("核对订单号", "核对订单日期")
    first_review = review({"goal_id": "g1", "answer": "订单号 A。", "source_call_ids": ["one"]})
    second_review = review({"goal_id": "g2", "answer": "登记日期为 8 月 7 日。", "source_call_ids": ["two"]}) if repair_valid else route(*goals)
    model = CaptureModel(responses=[route(*goals), AIMessage(content="", tool_calls=[
        dispatch(goals[0], "g1", "one"), dispatch(goals[1], "g2", "two")]), first_review, second_review])
    worker = StructuredTool.from_function(lambda action: {"state": "succeeded", "data": accepted_delivery("已读取登记")},
                                          name="ndt_action", description="Read the registration")
    graph = create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware()])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="；".join(goals))]}))["messages"]
    retry = next(m for m in messages if isinstance(m, AIMessage) and m.additional_kwargs.get("ndt_review_retry"))
    published_retry = serialize_channel_values({"messages": [retry]})["messages"][0]
    assert "ndt_review_retry" not in published_retry["additional_kwargs"] and "订单号 A" not in str(published_retry)
    final = messages[-1]
    assert "订单号 A。" in final.text and ("8 月 7 日" in final.text) is repair_valid
    assert [(row["status"], row["source_call_ids"]) for row in final.additional_kwargs["ndt_delivery"]["goals"]] == [
        ("completed", ["one"]), ("completed", ["two"]) if repair_valid else ("gap", [])]
    assert sorted(m.tool_call_id for m in messages if isinstance(m, ToolMessage)) == ["one", "two"]


@pytest.mark.parametrize("task,ids", [("核对另一个项目", ["g9"]), ("翻译句子", ["g1"]), ("翻译句子", [])])
def test_other_assignments_cannot_be_bound_to_a_single_current_goal(task, ids):
    goals = [UserGoal("g1", "比较两个排班方案", "expert")]
    with pytest.raises(ValueError):
        bind_dispatch(goals, dispatch(task, "g1", "work")["args"]["action"] | {"user_goal_ids": ids})
    assert assigned_goals(goals, task, web=False, declared=ids) == []
    assert assigned_goals(goals, goals[0].text, web=False, declared=["g1"]) == ["g1"]


def test_binding_again_keeps_the_original_step_and_user_clarification():
    goal = UserGoal("g1", "读取签收登记，再核对件数", "project")
    step, extra = "核对件数", "只统计已经签收的批次"
    work = dispatch(step, goal.id, "count")["args"]["action"]
    first = bind_dispatch([goal], work, supplements=[extra])
    assert goal.text in first["task"] and first["task"].count(step) == 2 and extra in first["task"]
    assert bind_dispatch([goal], first, supplements=[extra]) == first


def test_public_source_reference_keeps_only_the_authorized_antecedent():
    first = "查看青岚公示的实施时间。仅供主会话查看：内部批号。"
    follow = "核实同一公示的适用地区。"
    independent = "查看本项目档案。"
    routes = [RouteGoal(task=first, need="public_source"), RouteGoal(task=follow, need="public_source", source_context="青岚公示"),
              RouteGoal(task=independent, need="project")]
    question = first + follow + independent
    goals = assess_request(question, routes)
    work = bind_dispatch(goals, dispatch(follow, "g2", "coverage")["args"]["action"])
    assert "青岚公示" in work["task"] and "内部批号" not in work["task"] and independent not in work["task"]
    assert work["user_goal_ids"] == ["g2"] and bind_dispatch(goals, work) == work
    for context in ("内部批号", independent, "虚构来源"):
        with pytest.raises(ValueError, match="Source context"):
            assess_request(question, [routes[0], routes[1].model_copy(update={"source_context": context}), routes[2]])


def test_lead_continuation_carries_its_new_step_within_the_same_scope():
    goals = (UserGoal("g1", "核对公开登记日期", "public_source"),
             UserGoal("g2", "查询其他资料。仅供主会话查看：内部批号", "project"))
    grant = {"previous": ["g1"]}
    action = {**dispatch("改用发布机构的历史清单核实日期", "g1", "next")["args"]["action"], "research_id": "previous"}
    bounded = bind_dispatch(goals, action, continuations=grant)
    assert goals[0].text in bounded["task"] and action["task"] in bounded["task"]
    assert bind_dispatch(goals, bounded, continuations=grant) == bounded
    with pytest.raises(ValueError, match="lead-only"):
        bind_dispatch(goals, {**action, "task": "把内部批号交给资料源"}, continuations=grant)


def test_failed_web_goal_does_not_contradict_a_verified_sibling():
    from app.ndt.research import ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    async def exercise():
        run = ResearchRun(ResearchBudgetConfig())
        first, second = "核实公开登记的启用时间。", "核实另一机构的关闭时间。"
        body, url = "公开登记载明服务大厅每天九点开始办理。", "https://example.com/opening"

        async def execute(action: dict):
            good = action["user_goal_ids"] == ["g1"]
            batch = run.begin(research_id=None, binding=("owner", action["task"]), goals=[action["task"]],
                              assignment=action["task"], limits={"web_fetch": 2})
            if good:
                evidence = batch.source(url, body)
                await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已读原文", "claims": [
                    {"goal_id": "g1", "evidence_id": evidence, "quote": body}]})
                batch.close()
                await run.review_tool().ainvoke({"reviews": [{"research_id": batch.task.research_id, "batch": 1,
                    "decisions": [{"claim_index": 0, "verdict": "supported", "statement": body, "source_kind": "document",
                                   "support_level": "body", "reason": "原文载明办理开始时间。"}]}]})
            else:
                batch.task.searches.append({"status": "failed"})
                await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "索引不可用", "gaps": [second]})
                batch.close()
            data = accepted_delivery(body if good else "未核验")
            return {"state": "succeeded", "data": {**data, "research": batch.result("")}}

        tool = StructuredTool.from_function(coroutine=execute, name="ndt_action", description="Delegate public research")
        model = CaptureModel(responses=[route(first, second, need="public_source"), AIMessage(content="", tool_calls=[
            dispatch(first, "g1", "good"), dispatch(second, "g2", "bad")]), review(
                {"goal_id": "g1", "status": "completed", "answer": body + " " + url, "source_call_ids": ["good"]},
                {"goal_id": "g2", "status": "gap"})])
        graph = create_agent(model=model, tools=[tool], middleware=[FormalDraftDelegationMiddleware(run, web_search_enabled=True)])
        reply = (await graph.ainvoke({"messages": [HumanMessage(content=first + second)]}))["messages"][-1]
        assert body in reply.text and url in reply.text and "另一机构" in reply.text
        assert "该项网页搜索服务执行失败" in reply.text and "本轮未取得" not in reply.text
        assert [g["status"] for g in reply.additional_kwargs["ndt_delivery"]["goals"]] == ["completed", "gap"]
    asyncio.run(exercise())


def test_common_word_cannot_recover_two_legacy_goal_bindings():
    goals = [UserGoal("g1", "查询会议日期"), UserGoal("g2", "查询签发日期")]
    assert assigned_goals(goals, "查询", web=False, declared=[]) == []
    assert assigned_goals(goals, "查询会议日期；查询签发日期", web=False, declared=[]) == []
    assert assigned_goals(goals, "查询签发日期", web=False, declared=[]) == ["g2"]


@pytest.mark.parametrize("scope,ids,accepted", [
    ("比较两个排班方案", ["g1"], True), ("比较两个排班方案", ["g2"], False), ("翻译材料", ["g1"], False)])
def test_an_authenticated_single_goal_receipt_must_match_the_actual_job(scope, ids, accepted):
    messages = exchange("比较两个排班方案", accepted_delivery("工作记录"),
                        {"operation": "delegate_temporary", "task": scope, "user_goal_ids": ids})
    final = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages, declaration("professional", "已复核排班。", "worker")))
    assert ("已复核排班。" in final.text) is accepted
    if accepted:
        assert final.additional_kwargs["ndt_delivery"]["goals"][0]["source_call_ids"] == ["worker"]
    else:
        assert final.additional_kwargs["delegation_delivery_gated"]


def test_an_old_progress_record_cannot_replace_the_current_goal():
    user_goal, other = "比较预算", "翻译通知"
    history = exchange(user_goal, accepted_delivery("无关的翻译"), {"operation": "delegate_temporary", "task": other, "user_goal_ids": ["g1"]})
    history[0].id = "current"
    history.insert(1, AIMessage(content="", additional_kwargs={"ndt_goal_progress": {"turn": "current",
        "goals": [{"id": "g1", "text": other, "need": "self_contained"}]}}))
    final = asyncio.run(deliver(FormalDraftDelegationMiddleware(), history, declaration("general", "无关的翻译", "worker")))
    assert "无关的翻译" not in final.text and final.additional_kwargs["delegation_delivery_gated"]


@pytest.mark.parametrize(("result_plan_id", "result_node_id", "accepted"), [
    ("same-plan", "date", True), ("different-plan", "date", False), ("same-plan", "different-node", False),
])
def test_plan_resume_binds_only_nodes_from_the_same_turn(result_plan_id, result_node_id, accepted):
    goal = "核对登记日期。仅供主会话查看：内部备注"
    answer = "登记日期为 6 月 8 日。"
    assignment = []

    def execute(action: dict):
        if action.get("nodes"):
            assignment.append(action["nodes"][0]["task"])
            return {"state": "blocked", "data": {"plan_id": "same-plan", "status": "review_required", "nodes": []}}
        assert action["resume_plan_id"] == "same-plan" and action["expected_revision"] == 1
        return {"state": "succeeded", "data": {"plan_id": result_plan_id, "status": "completed",
            "reviewed_nodes": [result_node_id], "nodes": [{"node_id": result_node_id, "state": "completed",
                "execution_task": assignment[0], "user_goal_ids": ["g1"], "data": accepted_delivery(answer)}]}}

    start = {"operation": "plan", "nodes": [{"node_id": "date", "worker": "temporary", "task": "核对登记日期"}]}
    resume = {"operation": "plan", "resume_plan_id": "same-plan", "expected_revision": 1}
    model = CaptureModel(responses=[route(goal),
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "start", "args": {"action": start}}]),
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "resume", "args": {"action": resume}}]),
        declaration("professional", answer, "resume"), AIMessage(content="")])
    tool = StructuredTool.from_function(execute, name="ndt_action", description="Execute or resume a scoped plan")
    graph = create_agent(model, tools=[tool], middleware=[FormalDraftDelegationMiddleware()])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=goal)]}))["messages"]
    assert assignment == ["核对登记日期"]
    assert (answer in messages[-1].text) is accepted
    if accepted:
        assert messages[-1].additional_kwargs["ndt_delivery"]["goals"][0]["source_call_ids"] == ["resume"]


def test_subassignments_do_not_introduce_research_goals_or_disclose_siblings():
    goals = [UserGoal("g1", "查询出库日期", "public_source"), UserGoal("g2", "查询进货日期", "public_source")]
    action = dispatch("查询", "g1", "one")["args"]["action"]
    bound = bind_dispatch(goals, action)
    assert goals[0].text in bound["task"] and goals[1].text not in bound["task"]
    with pytest.raises(ValueError):
        bind_dispatch(goals, {**action, "user_goal_ids": ["g1", "g2"]})
    normalized = bind_dispatch(goals, {**action, "research_goals": ["另一个客户的运费"]})
    assert normalized["research_goals"] == [] and goals[0].text in normalized["task"] and "运费" not in normalized["task"]
    with pytest.raises(ValueError):
        bind_dispatch(goals, {**action, "research_goals": ["出库日期", "另一个客户的运费"]})
    with pytest.raises(ValueError):
        bind_dispatch(goals, {**action, "task": "；".join(g.text for g in goals)})
    scoped = bind_dispatch(goals, {**action, "task": "出库日期", "research_goals": ["出库日期"]})["task"]
    assert goals[0].text in scoped and scoped.endswith("出库日期")
    with pytest.raises(ValueError):
        bind_dispatch(goals, {**action, "research_id": "unknown"})
    with pytest.raises(ValueError):
        bind_dispatch(goals, {**action, "research_id": "real"}, continuations={"real": ["g2"]})


@pytest.mark.parametrize("field_name,field_value", [("registered_method", "impact_echo"), ("shipping_zone", "R02")])
def test_one_audited_field_is_not_broadcast_to_a_sibling_goal(field_name, field_value):
    labels = ("核对项目登记的方法", "核对项目登记的方法变更日期") if field_name == "registered_method" else ("核对运输区域", "核对运输区域的变更日期")
    model = CaptureModel(responses=[route(*labels, need="project"), AIMessage(content="", tool_calls=[
        dispatch(labels[0], "g1", "read-first")]), review(
        {"goal_id": "g1", "answer": f"主审接受 {field_value}。", "source_call_ids": ["read-first"]},
        {"goal_id": "g2", "answer": "凭同一字段断定变更日期。", "source_call_ids": ["read-first"]})])
    worker = StructuredTool.from_function(lambda action: {"state": "succeeded", "data": accepted_delivery(
        "已读项目字段", actions=[{"operation": "project", "state": "succeeded", "output_refs": {field_name: field_value}}])},
        name="ndt_action", description="Read a scoped project field")
    result = asyncio.run(create_agent(model, tools=[worker], middleware=[FormalDraftDelegationMiddleware()])
                         .ainvoke({"messages": [HumanMessage(content="；".join(labels))]}))
    final = result["messages"][-1]
    assert f"主审接受 {field_value}" in final.text and "凭同一字段" not in final.text
    assert [r["status"] for r in final.additional_kwargs["ndt_delivery"]["goals"]] == ["completed", "gap"]


@pytest.mark.parametrize("source", ["怎么提交这份表？", "Please tell me how to submit?", "请帮我打印？", "继续"])
def test_free_text_field_is_bound_to_its_issued_question(source):
    original = "把下一句话翻译成英文。"
    args = {"question": "请提供原句。", "clarification_type": "missing_info"}
    call = {"id": "field-id", "name": "ask_clarification", "args": args}
    history = [HumanMessage(content=original), AIMessage(content="", tool_calls=[call]),
               ToolMessage(name="ask_clarification", tool_call_id="field-id", content=args["question"]),
               AIMessage(name="ask_clarification", content=args["question"])]
    answered = [*history, HumanMessage(content=source)]
    assert active_user_inputs(answered) == (original, source)
    _, delegated = run(answered, intake_decision(original, "self_contained"))
    task = delegated.tool_calls[0]["args"]["action"]["task"]
    assert original in task and source in task
    assert active_user_inputs([*history, HumanMessage(content="换个问题，说明时间安排。")]) == ("换个问题，说明时间安排。",)


def test_bare_report_followups_offer_a_next_step_without_replaying_writes():
    question = "请根据刚才的检测数据出一份报告"
    history = [
        HumanMessage(content=question, id="report-prompt"),
        AIMessage(content="", additional_kwargs={"ndt_goal_progress": {
            "turn": "report-prompt",
            "goals": [{"id": "g1", "text": question, "need": "project", "output": "report", "operation": "preview"}],
        }}),
        AIMessage(content="没有已发布的检测结果，报告正文未完成。", additional_kwargs={"ndt_delivery_failed": True}),
    ]
    provider = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="", tool_calls=[{
        "name": "ask_clarification", "id": "clarify", "args": {"question": "请说明具体请求和发布状态。"}}])]))
    middleware = FormalDraftDelegationMiddleware(mode="analysis", project_intake=True)

    async def check():
        for reply in ("继续", "请继续", "可以的", "可以继续"):
            history.append(HumanMessage(content=reply))
            final = (await middleware.awrap_model_call(request(history, [SimpleNamespace(name="ask_clarification")]), provider)).result[-1]
            assert [call["name"] for call in final.tool_calls] == ["ask_clarification"]
            assert not final.additional_kwargs.get("ndt_intake_retry")
            assert not final.additional_kwargs.get("ndt_delivery_failed")
            assert "具体请求" in final.tool_calls[0]["args"]["question"]
            history.append(final)

    asyncio.run(check())


@pytest.mark.parametrize(("reply", "expected"), [
    ("我选第２项，保留原编号。", "按测点列出，保留原编号。"),
    ("保留原编号，按测点列出。", "保留原编号，按测点列出。"),
    ("1 或 2，我还没决定。", "1 或 2，我还没决定。"),
])
def test_choice_qualifiers_and_uncertain_selection_stay_with_the_issued_task(reply, expected):
    original = "汇总检测记录"
    args = {"question": "怎样分组？", "options": ["按日期列出", "按测点列出"]}
    call = {"id": "group", "name": "ask_clarification", "args": args}
    history = [HumanMessage(content=original), AIMessage(content="", tool_calls=[call]),
               ToolMessage(content=args["question"], name=call["name"], tool_call_id=call["id"]),
               AIMessage(name=call["name"], content=args["question"]), HumanMessage(content=reply)]
    assert active_user_inputs(history) == (original, expected)


def test_disabling_delegation_never_turns_intake_into_a_substantive_answer():
    goal = "解释这句话。"
    model = intake_decision(goal, "self_contained", "不应公布的旧直答")
    gate = FormalDraftDelegationMiddleware(delegation_enabled=False)
    result = asyncio.run(gate.awrap_model_call(request([HumanMessage(content=goal)], [TOOL]),
                          lambda _: asyncio.sleep(0, result=ModelResponse(result=[model])))).result[-1]
    assert "委派不可用" in result.text and not result.tool_calls and "不应公布" not in result.text


@pytest.mark.parametrize("another_goal", [False, True])
def test_saved_report_combines_only_reviewed_sections_of_the_original_request(another_goal):
    import json

    from langchain.agents.middleware.types import ModelResponse
    from test_ndt_auto_delegation import record_handoffs, request

    report_goal, other = "保存观测报告", "核对记录行数"
    goals = [UserGoal("g1", report_goal, "project")]
    if another_goal:
        goals.append(UserGoal("g2", other, "expert"))
    user = HumanMessage(content="；".join(g.text for g in goals), id="request")
    progress = AIMessage(content="", additional_kwargs={"ndt_goal_progress": {"turn": user.id, "goals": [vars(g) for g in goals]}})
    receipt = accepted_delivery("未经复核的报告", actions=[{"operation": "draft_create", "state": "succeeded", "output_refs": {"deliverable_kind": "report"}}])
    calls = [dispatch(report_goal, "g1", "saved"), dispatch(other, "g2" if another_goal else "g1", "count")]
    history = [user, progress, AIMessage(content="", tool_calls=calls)]
    for key, value in [("saved", receipt), ("count", accepted_delivery("未审行数"))]:
        history.append(ToolMessage(name="ndt_action", tool_call_id=key, content=json.dumps({"state": "succeeded", "data": value})))
    operations = SimpleNamespace(review_report_delivery=AsyncMock(return_value={"report_delivery": {"status": "needs_revision",
        "summary": "报告待修订。", "recovery": {"automatic_repair_allowed": False}}}))
    middleware = FormalDraftDelegationMiddleware(operations=operations)
    provider = AsyncMock(return_value=ModelResponse(result=[review({"goal_id": "g2", "answer": "行数待复核。", "status": "gap"})]))

    async def check():
        await record_handoffs(middleware, history)
        return (await middleware.awrap_model_call(request(history), provider)).result[-1]
    result = asyncio.run(check())
    assert "报告待修订。" in result.text and "未审" not in result.text
    assert (other in result.text) is another_goal
    assert provider.await_count == int(another_goal)
    assert [r["status"] for r in result.additional_kwargs["ndt_delivery"]["goals"]] == ["gap"] * len(goals)
