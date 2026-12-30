"""Generic intake, dependency and version-subject boundaries; no provider calls."""

import json

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from test_ndt_auto_delegation import request
from test_ndt_contract_local_dispatch import intake, route, route_goals
from test_ndt_execution_plan import accepted_delivery
from test_ndt_result_refs import complete_submission
from test_ndt_task_contract import controller

from app.ndt.agent import FormalDraftDelegationMiddleware, LeadDelivery, _ground_document
from app.ndt.approvals import ApprovalMiddleware
from app.ndt.delivery_goals import GoalResult, UserGoal, assemble_goals, assess_request, bind_dispatch
from app.ndt.json_utils import canonical_json_hash as digest
from deerflow.runtime.runs.worker import FinalResponseError


def test_nonpublic_source_annotation_cannot_become_authority_or_hide_missing_scope():
    first, second, restriction = "列出甲组结果", "列出乙组结果", "不得对外发送"
    routes = [route(first, source_context="an irrelevant public-source annotation"),
              route(second, source_context="another annotation"),
              {"role": "execution_method", "task": restriction, "for_goals": [1, 2]}]
    question = f"{first}；{second}；{restriction}。"
    parsed = LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes
    goals = assess_request(question, parsed, coordination_version=1)
    assert [g.source_context for g in goals] == ["", ""]
    assert all(restriction in g.worker_context for g in goals)
    with pytest.raises(ValueError, match="missing|覆盖"):
        assess_request(question + "同时核对丙组结果。", parsed, coordination_version=1)


@pytest.mark.asyncio
async def test_closed_local_dependency_component_uses_one_saved_scoped_assignment(tmp_path):
    first, second = "计算甲组与乙组的总数", "依据各组总数比较差值"
    engine, store, control, human = await controller(tmp_path, f"{first}；{second}。")
    try:
        reply = await intake(control, human, [route(first, operation="compute"),
            route(second, operation="compute", depends_on=[1])])
        assert len(reply.tool_calls) == 1
        action = reply.tool_calls[0]["args"]["action"]
        assert action["operation"] == "delegate_temporary"
        assert action["user_goal_ids"] == ["g1", "g2"] and not action["tools"]
        assert first in action["task"] and second in action["task"]
        assert json.loads(action["task"].split("依赖顺序完成，保留各目标的结果和最终交付要求：", 1)[1]) == [
            {"goal_id": "g1", "depends_on": []}, {"goal_id": "g2", "depends_on": ["g1"]}]
        assert bind_dispatch([UserGoal("g1", first, "self_contained", output="answer", operation="compute"),
            UserGoal("g2", second, "self_contained", output="answer", operation="compute", depends_on=("g1",))], action, routed=True) == action
        saved = (await store.snapshot())["runtime"]["task_contract"]
        assert saved["goals"][1]["depends_on"] == ["g1"]
        assert not control.state.get("children") and not await store.effect_receipts()
    finally:
        await engine.dispose()


def test_closed_component_does_not_release_an_external_or_professional_dependency():
    goals = [UserGoal("g1", "取得已授权输入", "provided_material", output="answer", operation="read"),
             UserGoal("g2", "计算所需结果", "self_contained", output="answer", operation="compute", depends_on=("g1",))]
    with pytest.raises(ValueError, match="execution plan"):
        bind_dispatch(goals, {"operation": "delegate_temporary", "role": "计算员",
            "task": goals[1].text, "tools": [], "user_goal_ids": ["g2"]}, routed=True)
    professional = [goals[0], UserGoal("g2", "评估专业结论", "expert", output="analysis", operation="compute", depends_on=("g1",))]
    with pytest.raises(ValueError, match="execution plan"):
        bind_dispatch(professional, {"operation": "delegate_temporary", "role": "计算员",
            "task": "\n".join(g.text for g in professional), "tools": [], "user_goal_ids": ["g1", "g2"]}, routed=True)


def test_registration_version_and_negative_document_instruction_preserve_the_read_answer():
    question = "只读取项目登记并列出条目数量，不保存方案。"
    answer = "项目登记：版本 7。登记条目共 4 个；方法未确认。未保存方案。"
    assert _ground_document(answer, [], {}, {}, None, question, document_subject=False) == answer
    assert _ground_document("报告当前版本 7。", [], {}, {}, None, question, document_subject=False) == "本轮未核实所问成果的具体版本。"


@pytest.mark.asyncio
async def test_rejected_intake_preserves_returned_provider_usage(tmp_path):
    engine, store, control, human = await controller(tmp_path, "解释已有资料的范围。")
    ledger = control.research
    ledger.resume_clock()
    middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control), research_run=ledger)
    usage = {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}

    async def invalid(_):
        return ModelResponse(result=[AIMessage(content="", usage_metadata=usage, tool_calls=[{
            "name": "ndt_delivery", "id": "invalid-route", "args": {"kind": "route", "routes": [route("不属于用户的另一个目标")]}}])])

    messages = [human]
    try:
        for _ in range(2):
            attempt = ledger.reserve_model_attempt(lead=True)
            response = await ledger.invoke_reserved(attempt, lambda: middleware.awrap_model_call(request(messages), invalid))
            messages.append(response.result[-1])
        assert messages[-1].additional_kwargs["ndt_delivery_failed"]
        assert messages[-1].usage_metadata == usage
        assert ledger.model_calls == 2 and ledger.tokens == 16 and ledger.unknown_usage_calls == 0
    finally:
        await engine.dispose()


async def produced_result(tmp_path, *, need="self_contained", question="整理已提供的登记信息。", body="已核验的完整结果。", goals=None, with_reference=True):
    engine, store, control, human = await controller(tmp_path, question)
    goals = goals or (UserGoal("g1", question, need=need, output="answer", operation="read"),)
    await control.bind_task_goals(goals)
    child = await control.child(key="producer", assignment=goals[0].text, tools=["stage_progress"])
    child.info["budget_goal_ids"] = ["g1"]
    ref = await complete_submission(control.result_refs, store, child, body)
    action = {"operation": "delegate_temporary", "task": goals[0].text, "role": "reader", "tools": [], "user_goal_ids": ["g1"]}
    if need == "project":
        action = {"operation": "delegate", "expert": "ndt-data-analyst", "task": goals[0].text,
                  "write_operations": [], "user_goal_ids": ["g1"]}
    call = {"id": "worker", "name": "ndt_action", "args": {"action": action}}
    dispatched = AIMessage(content="", tool_calls=[call], additional_kwargs={
        "ndt_dispatch_scope": digest([human.id, [(goal.id, goal.text) for goal in goals]]), "ndt_delivery_validated": True})
    actions = [{"operation": "project", "state": "succeeded", "action_id": "scoped-read", "output_refs": {}}] if need == "project" else []
    data = {**accepted_delivery(body, delegation_id=child.phase_id, actions=actions),
            "expert": action.get("expert", "temporary"), **({"result_ref": ref.model_dump()} if with_reference else {})}
    result = ToolMessage(content=json.dumps({"state": "succeeded", "data": data}), name="ndt_action", tool_call_id="worker")
    await store.record_call(digest([store.run_id, "lead", "worker"]), phase_id="lead", tool_name="ndt_action",
        arguments_hash=digest(call["args"]), state="completed", response=result.model_dump(mode="json"))
    return engine, store, control, [human, dispatched, result], ref


@pytest.mark.asyncio
async def test_actual_lead_review_keeps_project_registration_version_and_commits_result(tmp_path):
    body = "项目登记：版本 7。登记条目共 4 个；方法未确认。未保存方案。"
    engine, store, control, messages, ref = await produced_result(tmp_path, need="project",
        question="只读取项目登记并列出条目数量，不保存方案。", body=body)
    try:
        async def review(_):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "review", "args": {
                "kind": "professional", "goal_results": [{"goal_id": "g1", "status": "completed", "source_call_ids": ["worker"],
                    "result_ref": ref.model_dump(), "review_note": "全文给出登记条目数量和未确认的方法，没有声称保存成果。"}]}}])])
        middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control))
        delivered = (await middleware.awrap_model_call(request(messages), review)).result[-1]
        assert delivered.content == body
        assert delivered.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "completed"
        assert (await store.snapshot())["runtime"]["result_refs"]["accepted"][ref.ref_id]["decision"] == "accepted"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_failed", [False, True])
async def test_final_validation_failure_settles_known_usage_once_but_provider_error_is_unknown(tmp_path, provider_failed):
    engine, store, control, messages, _ = await produced_result(tmp_path)
    ledger = control.research
    ledger.resume_clock()
    middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control), research_run=ledger)
    usage = {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}

    async def invalid(_):
        if provider_failed:
            raise ConnectionError("Synthetic provider disconnect")
        return ModelResponse(result=[AIMessage(content="Unreviewed freeform response", usage_metadata=usage)])

    try:
        attempts = 1 if provider_failed else 2
        for index in range(attempts):
            attempt = ledger.reserve_model_attempt(lead=True)
            if provider_failed or index == 1:
                with pytest.raises(ConnectionError if provider_failed else FinalResponseError):
                    await ledger.invoke_reserved(attempt, lambda: middleware.awrap_model_call(request(messages), invalid))
            else:
                response = await ledger.invoke_reserved(attempt, lambda: middleware.awrap_model_call(request(messages), invalid))
                messages.append(response.result[-1])
                assert messages[-1].additional_kwargs["ndt_review_retry"]
        assert ledger.model_calls == attempts
        assert ledger.tokens == (0 if provider_failed else 16)
        assert ledger.unknown_usage_calls == (1 if provider_failed else 0)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("correction", ["adopt", "wrong_hash", "no_progress"])
@pytest.mark.parametrize("need", ["self_contained", "project"])
async def test_partial_chain_keeps_bounded_coordination_available_instead_of_review_only(tmp_path, correction, need):
    first, second = "分别计算两组的合计", "根据合计写出比较结论"
    goals = (UserGoal("g1", first, need, output="answer", operation="compute"),
             UserGoal("g2", second, need, output="answer", operation="compose", depends_on=("g1",)))
    engine, store, control, messages, ref = await produced_result(tmp_path, need=need, question=f"{first}；{second}。", goals=goals,
        body="甲组合计 18，乙组合计 12。")
    ledger = control.research
    ledger.resume_clock()
    middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control), research_run=ledger)
    usage = {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8}

    async def invalid(_):
        action = {"operation": "delegate_temporary", "role": "writer", "task": second, "tools": [], "user_goal_ids": ["g2"]}
        if need == "project":
            action = {"operation": "delegate", "expert": "ndt-data-analyst", "task": second,
                      "write_operations": [], "user_goal_ids": ["g2"]}
        return ModelResponse(result=[AIMessage(content="", usage_metadata=usage, tool_calls=[{
            "name": "ndt_action", "id": "wrong-direct", "args": {"action": action}}])])

    async def repaired(req):
        assert any(tool.name == "ndt_action" for tool in req.tools)
        feedback = next(m.text for m in req.messages if m.name == "dependency_coordination")
        assert ref.ref_id in feedback and "source_call_id" in feedback and "adopt_completed" in feedback
        assert "甲组合计 18，乙组合计 12。" in feedback
        assert await control.result_refs.review_body(ref.ref_id, ref.content_hash) == "甲组合计 18，乙组合计 12。"
        if correction == "no_progress":
            return await invalid(req)
        value = ref.model_dump()
        if correction == "wrong_hash":
            value["content_hash"] = "0" * 64
        worker = "ndt-data-analyst" if need == "project" else "temporary"
        action = {"operation": "plan", "nodes": [
            {"node_id": "source", "worker": worker, "role": "reader", "task": first, "user_goal_ids": ["g1"]},
            {"node_id": "comparison", "worker": worker, "role": "writer", "task": second,
             "user_goal_ids": ["g2"], "depends_on": ["source"]}],
            "adopt_completed": [{"node_id": "source", "source_call_id": "worker", "result_ref": value,
                "review_note": "已核对完整原成果给出的两组合计，可以作为比较的输入。"}]}
        return ModelResponse(result=[AIMessage(content="", usage_metadata=usage,
            tool_calls=[{"name": "ndt_action", "id": "corrected-plan", "args": {"action": action}}])])

    try:
        first_attempt = ledger.reserve_model_attempt(lead=True)
        first_reply = await ledger.invoke_reserved(first_attempt, lambda: middleware.awrap_model_call(request(messages), invalid))
        messages.append(first_reply.result[-1])
        assert messages[-1].additional_kwargs["ndt_dispatch_feedback"]
        assert not messages[-1].additional_kwargs.get("ndt_review_retry")
        audit = (await store.snapshot())["runtime"]["coordination_audit"]
        refused = next(row for row in audit if row["kind"] == "dispatch_rejected")
        assert refused["call_id"] == "wrong-direct" and refused["arguments"]["action"]["user_goal_ids"] == ["g2"]
        assert "execution plan" in refused["reason"]
        assert sum(len(row["attempts"]) for row in ledger.recovery_attempts.values()) == 1
        # A retained old final-review marker cannot remove the remaining plan tool.
        messages.append(AIMessage(content="", additional_kwargs={"ndt_review_retry": True}))
        second_attempt = ledger.reserve_model_attempt(lead=True)
        if correction == "adopt":
            response = await ledger.invoke_reserved(second_attempt, lambda: middleware.awrap_model_call(request(messages), repaired))
            assert response.result[-1].tool_calls[0]["args"]["action"]["adopt_completed"][0]["result_ref"] == ref.model_dump()
            assert response.result[-1].additional_kwargs["ndt_delivery_validated"]
        else:
            with pytest.raises(FinalResponseError):
                await ledger.invoke_reserved(second_attempt, lambda: middleware.awrap_model_call(request(messages), repaired))
        assert ledger.model_calls == 2 and ledger.tokens == 16 and ledger.unknown_usage_calls == 0
        assert sum(len(row["attempts"]) for row in ledger.recovery_attempts.values()) == 1
        assert len(control.state["children"]) == 1 and not control.state["result_refs"]["accepted"]
        # Gate validation alone cannot create a plan or mark a source accepted.
        assert not control.state["plans"] and not await store.list()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("need", ["self_contained", "project"])
@pytest.mark.parametrize("missing", ["dependency", "upstream_reference", "related_result", "unavailable", "web_disabled"])
async def test_dependency_recovery_requires_a_reusable_result_for_the_unfinished_goals_upstream(tmp_path, need, missing):
    first, second, third = "核对已完成的登记信息", "根据所需输入说明结果", "读取另一份所需输入"
    dependency = () if missing == "dependency" else ("g3",) if missing == "related_result" else ("g1",)
    dependent_need = "unavailable" if missing == "unavailable" else "public_source" if missing == "web_disabled" else need
    goals = [UserGoal("g1", first, need, output="answer", operation="read"),
             UserGoal("g2", second, dependent_need, output="answer", operation="compose", depends_on=dependency,
                      reason="所需来源不可访问" if dependent_need == "unavailable" else "")]
    if missing == "related_result":
        goals.append(UserGoal("g3", third, need, output="answer", operation="read"))
    engine, store, control, messages, _ = await produced_result(tmp_path, need=need,
        question="；".join(goal.text for goal in goals), goals=goals, with_reference=missing != "upstream_reference")
    middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control), research_run=control.research)
    messages.append(AIMessage(content="", additional_kwargs={"ndt_review_retry": True}))
    try:
        async def inspect(req):
            assert not any(message.name == "dependency_coordination" for message in req.messages)
            assert req.tool_choice == "ndt_delivery" and not any(tool.name == "ndt_action" for tool in req.tools)
            raise RuntimeError("Request inspected without execution")

        with pytest.raises(RuntimeError, match="Request inspected"):
            await middleware.awrap_model_call(request(messages), inspect)
        assert not control.research.recovery_attempts and not control.state["plans"]
        assert len(control.state["children"]) == 1 and not control.state["result_refs"]["accepted"]
    finally:
        await engine.dispose()


@pytest.mark.parametrize("instruction,count", [
    ("两个子任务分别独立检查两份清单。", 2),
    ("两个子任务各自独立核对两组记录。", 2),
    ("三名子智能体分别独立翻译三段原文。", 3),
    ("两个工单各自独立计算各自的合计。", 2),
    ("请让两个独立子任务检查各自材料。", 2),
    ("请分别安排两个独立子任务核对来源。", 2),
    ("本次需要分别委派三名独立子智能体审查材料。", 3),
])
def test_explicit_subject_first_workers_require_distinct_plan_roots(instruction, count):
    from app.ndt.delivery_goals import local_answer_component

    positions = list(range(1, count + 1))
    tasks = [f"核对第{i}组给定记录" for i in positions]
    summary = "汇总各组核对成果"
    routes = [route(task, work_order="separate") for task in tasks]
    routes.extend([route(summary, operation="compose", depends_on=positions, work_order="final"),
                   {"role": "execution_method", "task": instruction, "for_goals": positions}])
    goals = assess_request("；".join([instruction, *tasks, summary]), route_goals(routes), coordination_version=1)
    roots = goals[:-1]
    assert not local_answer_component(goals)
    with pytest.raises(ValueError, match=f"at least {count} independent initial workers"):
        bind_dispatch(goals, {"operation": "delegate_temporary", "role": "reader", "tools": [],
            "task": "\n".join(goal.text for goal in goals), "user_goal_ids": [goal.id for goal in goals]}, routed=True)
    nodes = [{"node_id": f"source{index}", "worker": "temporary", "role": "reader", "task": goal.text,
              "user_goal_ids": [goal.id]} for index, goal in enumerate(roots)]
    nodes.append({"node_id": "summary", "worker": "temporary", "role": "writer", "task": goals[-1].text,
                  "user_goal_ids": [goals[-1].id], "depends_on": [node["node_id"] for node in nodes]})
    bound = bind_dispatch(goals, {"operation": "plan", "nodes": nodes}, routed=True)
    assert [node["user_goal_ids"] for node in bound["nodes"]] == [[goal.id] for goal in goals]
    assert bound["nodes"][-1]["depends_on"] == [f"source{index}" for index in range(count)]


@pytest.mark.parametrize("text", [
    "不要让两个独立子任务检查材料。",
    "无需分别安排两个独立子任务核对来源。",
    "复述“请分别安排两个独立子任务核对来源”。",
    "两个子任务不必各自独立检查材料。",
    "两个子任务已经分别独立检查材料。",
    "两个子任务分别独立检查了档案。",
    "两个子任务各自独立核对过旧记录。",
    "两个子任务分别独立检查的结果已经保存。",
    "只描述两个子任务各自独立计算的历史记录。",
    "已有记录：两个子任务分别独立检查档案。",
    "仅引用“两个子任务分别独立检查材料”，无需执行。",
    '仅引用"请让两个独立子任务检查材料"，无需执行。',
    "复述以下记录：\n```text\n请让两个独立子任务检查材料。\n```",
    "复述以下记录：\n> 两个子任务分别独立检查材料。",
])
@pytest.mark.parametrize("saved", [False, True])
def test_independent_worker_mentions_do_not_change_direct_dispatch_or_saved_contract(text, saved):
    from app.ndt.delivery_goals import RouteGoal, local_answer_component

    proposed = RouteGoal(task=text, need="self_contained", output="answer", operation="compose") if saved else route(text)
    parsed = [proposed] if saved else LeadDelivery(kind="route", routes=[proposed]).routes
    goals = assess_request(text, parsed, coordination_version=1)
    assert [(goal.id, goal.text, goal.input_refs, goal.depends_on) for goal in goals] == [("g1", text, (), ())]
    assert local_answer_component(goals)
    action = {"operation": "delegate_temporary", "role": "writer", "tools": [], "task": text, "user_goal_ids": ["g1"]}
    bound = bind_dispatch(goals, action, routed=True)
    assert bound["task"] == text and bound["user_goal_ids"] == ["g1"] and not bound["tools"]


def shared_input_routes(context, *, method=None, method_owners=(1, 2), modifier_role="execution_method", independent=False):
    first, second, summary = "检查仓储登记", "检查领用登记", "等两份检查成果就绪后合并差异说明"
    routes = [route(task, need="provided_material", operation="read", context=[context], input_refs=[ref],
                    work_order="separate" if independent else None)
              for task, ref in ((first, "input-stock"), (second, "input-usage"))]
    routes.append(route(summary, operation="compose", depends_on=[1, 2]))
    if method is not None:
        routes.append({"role": modifier_role, "task": method, "for_goals": list(method_owners)})
    return f"{context}{first}；{second}。{summary}。", routes


@pytest.mark.parametrize("separator", ["：", ":", "；", "。"])
@pytest.mark.parametrize("method_has_separator", [False, True])
def test_shared_complete_context_and_method_cover_one_authored_span(separator, method_has_separator):
    from app.ndt.delivery_goals import local_answer_component

    instruction = "请分别安排两个独立子任务核对各自输入"
    context = instruction if method_has_separator else instruction + separator
    method = instruction + separator if method_has_separator else instruction
    question, routes = shared_input_routes(context, method=method, independent=True)
    if method_has_separator:
        question = question.replace(context, method, 1)
    parsed = route_goals(routes)
    goals = assess_request(question, parsed, coordination_version=1)
    assert [goal.input_refs for goal in goals] == [("input-stock",), ("input-usage",), ()]
    assert [goal.depends_on for goal in goals] == [(), (), ("g1", "g2")]
    assert all(context in goal.worker_context and method in goal.execution_methods for goal in goals[:2])
    assert not local_answer_component(goals)
    with pytest.raises(ValueError, match="independent initial workers"):
        bind_dispatch(goals, {"operation": "delegate_temporary", "role": "reader", "tools": ["read_conversation_file"],
            "task": "\n".join(goal.text for goal in goals), "user_goal_ids": [goal.id for goal in goals]}, routed=True)
    nodes = [{"node_id": f"source{index}", "worker": "temporary", "role": "reader", "tools": ["read_conversation_file"],
              "task": goal.text, "user_goal_ids": [goal.id]} for index, goal in enumerate(goals[:2])]
    nodes.append({"node_id": "summary", "worker": "temporary", "role": "writer", "tools": [],
                  "task": goals[-1].text, "user_goal_ids": ["g3"], "depends_on": ["source0", "source1"]})
    bound = bind_dispatch(goals, {"operation": "plan", "nodes": nodes}, routed=True)
    assert bound["nodes"][-1]["depends_on"] == ["source0", "source1"]
    assert [goal.input_refs for goal in goals] == [("input-stock",), ("input-usage",), ()]
    with pytest.raises(ValueError, match="required upstream"):
        bind_dispatch(goals, {"operation": "plan", "nodes": [*nodes[:-1], {**nodes[-1], "depends_on": ["source0"]}]}, routed=True)


@pytest.mark.parametrize("invalid", ["partial", "different_owners", "cross_owner_variant", "source_alias", "outcome_alias", "quoted",
                                    "absent_punctuation", "source_annotation", "duplicate_outcome"])
def test_context_method_normalization_keeps_overlap_ownership_and_original_boundaries(invalid):
    instruction = "请分别安排两个独立子任务核对各自输入"
    context, method = instruction + "：", instruction
    if invalid == "partial":
        method = "两个独立子任务核对各自输入"
    elif invalid == "quoted":
        context = f"“{instruction}”："
    elif invalid == "absent_punctuation":
        method += "；"
    question, routes = shared_input_routes(context, method=method,
        method_owners=(1,) if invalid in {"different_owners", "cross_owner_variant"} else (1, 2),
        modifier_role="source_requirement" if invalid == "source_annotation" else "execution_method")
    if invalid == "cross_owner_variant":
        routes[1]["context"] = [method]
    elif invalid == "source_alias":
        routes.append({"role": "source_requirement", "task": method, "for_goals": [3]})
    elif invalid == "outcome_alias":
        question = question.replace(routes[2]["task"], "")
        routes[2]["task"] = method
    if invalid == "duplicate_outcome":
        routes[1]["task"] = routes[0]["task"]
    with pytest.raises(ValueError, match="distinct|nonoverlapping"):
        assess_request(question, LeadDelivery.model_validate({"kind": "route", "routes": routes}).routes,
                       coordination_version=1)


@pytest.mark.parametrize("context,independent", [
    ("请分别安排两个独立子任务核对各自输入：", True),
    ("两个子任务各自独立检查所派记录。", True),
    ("不要安排两个独立子任务核对记录。", False),
    ("已有记录：两个子任务各自独立检查档案。", False),
    ("两个子任务已经各自独立检查记录。", False),
    ("仅引用“请分别安排两个独立子任务核对记录”。", False),
    ("原文如下：\n```text\n请分别安排两个独立子任务核对记录。\n```\n", False),
    ("仅供主会话：请分别安排两个独立子任务核对记录。", False),
])
def test_worker_visible_context_preserves_independent_dispatch_and_quoted_boundaries(context, independent):
    from app.ndt.delivery_goals import local_answer_component

    question, routes = shared_input_routes(context, independent=independent)
    goals = assess_request(question, route_goals(routes), coordination_version=1)
    assert all(not goal.execution_methods for goal in goals)
    assert local_answer_component(goals) is not independent
    action = {"operation": "delegate_temporary", "role": "reader", "tools": ["read_conversation_file"],
              "task": "\n".join(goal.text for goal in goals), "user_goal_ids": [goal.id for goal in goals]}
    if independent:
        with pytest.raises(ValueError, match="independent initial workers"):
            bind_dispatch(goals, action, routed=True)
    else:
        bound = bind_dispatch(goals, action, routed=True)
        assert bound["user_goal_ids"] == ["g1", "g2", "g3"]


@pytest.mark.parametrize("state,bodies,expected", [
    ("completed", {"原始草稿"}, "completed"), ("completed", set(), "gap"),
    ("completed", {"原稿甲", "原稿乙"}, "gap"), ("blocked", {"原始草稿"}, "gap"),
])
def test_review_note_only_delivers_one_verified_preview(state, bodies, expected):
    goal = UserGoal("g1", "预览方案", "expert", output="plan", operation="preview")
    row = GoalResult(goal_id=goal.id, source_call_ids=["resume"], review_note="已复核全文")
    sources = {goal.id: {"resume": {"state": state, "node_id": "draft"}}}
    text, rows = assemble_goals([goal], LeadDelivery(kind="professional", goal_results=[row]), sources,
        web_enabled=False, web_notice="", ground=lambda g, body, ids:
        _ground_document(body, ids, {"resume": {"plan": bodies}}, {}, g.output, g.text))
    assert rows[0].status == expected
    assert ("原始草稿" in text) == (expected == "completed")
    assert "已复核全文" not in text
