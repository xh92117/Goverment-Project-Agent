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
from app.ndt.delivery_goals import RouteGoal, UserGoal, assess_request, assigned_goals, bind_dispatch
from app.ndt.web_access import active_user_inputs


def route(*goals, need="expert"):
    return AIMessage(content="", tool_calls=[{"id": "route", "name": "ndt_delivery",
        "args": {"kind": "route", "routes": [{"need": need, "task": g} for g in goals]}}])


def dispatch(task, goal_id, key):
    return {"name": "ndt_action", "id": key, "args": {"action": {"operation": "delegate_temporary",
        "user_goal_ids": [goal_id], "role": "reader", "task": task, "tools": []}}}


def review(*rows):
    return AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "review",
        "args": {"kind": "professional", "goal_results": list(rows)}}])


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
    model = CaptureModel(responses=[route(first), route(first, second), AIMessage(content="", tool_calls=[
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
        {"task": query, "need": "standard", "output": "standard_evidence", "operation": "read"},
        {"task": draft, "need": "project", "output": "plan", "operation": "preview", "depends_on": [1]},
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
def test_one_route_cannot_merge_explicitly_requested_deliverables(header, items):
    question = header + ":\n" + "\n".join(f"{i}. {item}" for i, item in enumerate(items, 1))
    with pytest.raises(ValueError, match="separately requested"):
        assess_request(question, [RouteGoal(task=question, need="expert")])
    assert [goal.text for goal in assess_request(question, [RouteGoal(task=text, need="expert") for text in items])] == list(items)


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
    routes = [RouteGoal(task=first, need="public_source"), RouteGoal(task=follow, need="public_source"),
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
    provider = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="未经核验的报告")]))
    middleware = FormalDraftDelegationMiddleware(mode="analysis", project_intake=True)

    async def check():
        for reply in ("继续", "请继续", "可以的", "可以继续"):
            history.append(HumanMessage(content=reply))
            final = (await middleware.awrap_model_call(request(history), provider)).result[-1]
            assert not final.tool_calls
            assert not final.additional_kwargs.get("ndt_intake_retry")
            assert not final.additional_kwargs.get("ndt_delivery_failed")
            assert "具体请求" in final.text or "发布" in final.text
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
