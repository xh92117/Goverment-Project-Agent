"""Offline intake boundary checks using real contracts, SQLite and formal middleware.

Test handlers supply route and review responses. These checks exercise the
dispatch and delivery boundaries without running a model or a child executor.
"""

import json

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, ToolMessage
from test_ndt_auto_delegation import request
from test_ndt_task_contract import controller

from app.ndt import conversation_files as files
from app.ndt.agent import FormalDraftDelegationMiddleware, LeadDelivery
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
from app.ndt.delivery_goals import assess_request, bind_dispatch, final_summary_goal, independent_answer_plan, local_answer_component, summary_format_issue, worker_scope
from app.ndt.json_utils import canonical_json_hash
from app.ndt.orchestrator.dispatch import dispatch, initial_dispatch
from app.ndt.orchestrator.history import legacy_progress, legacy_result
from app.ndt.orchestrator.intake import accept_route, prepare_intake, read_turn
from app.ndt.orchestrator.protocols import IntakeRouteDecision
from app.ndt.orchestrator.state import TurnContext
from app.ndt.repositories import content_hash
from app.ndt.task_contract import assigned_web_urls, build_task_contract, project_read_scope
from app.ndt.tools import PlanInput
from app.ndt.worker_context import WorkerExecutionContext
from deerflow.config.paths import Paths


def route(task, *, need="self_contained", operation="read", output="answer", **extra):
    return {"role": "outcome", "outcome_basis": f"需要独立交付：{task}", "task": task,
            "need": need, "output": output, "operation": operation, **extra}


def route_goals(routes):
    return IntakeRouteDecision(mode="delegate", goals=routes).goals


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    [route("核对标准第 1 条", need="standard", output="standard_evidence")],
    [route("解读附件", need="provided_material", input_refs=["issued"]),
     route("查阅标准", need="standard", output="standard_evidence"),
     route("起草方案", need="expert", output="plan", operation="preview", depends_on=[1, 2], context=["不保存"])],
    [route("运行软件分析", need="expert", output="analysis", operation="compute"),
     route("发布结果", need="project", output="analysis", operation="publish", depends_on=[1]),
     route("预览报告", need="expert", output="report", operation="preview", depends_on=[2])],
])
async def test_route_excerpts_are_only_from_the_current_user(payload):
    from types import SimpleNamespace

    from langchain_core.messages import HumanMessage

    from app.ndt.dynamic_context import NdtDynamicContextMiddleware

    question = "，".join([p["task"] for p in payload] + payload[-1].get("context", []))
    ctx = TurnContext(request([HumanMessage(content=question)]), None, project_intake=True)
    ctx.original_goal, ctx.coordination_version, ctx.intake_retry = question, 1, False
    ctx.task_contract = {"inputs": {"issued": {"filename": "登记.txt", "raw_sha256": "private"}}}
    notes = ("本轮联网搜索已关闭", "项目专家角色：标准专家", "dataset_id=server-only")
    middleware = NdtDynamicContextMiddleware(app_config=SimpleNamespace(memory=SimpleNamespace(enabled=False)),
                                             memory_scope={}, instructions=notes)
    await prepare_intake(ctx)

    async def capture(req):
        assert req.tool_choice == "route_request"
        state, original, catalog, prompt = req.messages
        assert state.name == "ndt_context" and "只读" in state.text and "<current_date>" in state.text
        assert all(note in state.text and note not in prompt.text for note in notes)
        assert original.text == question and prompt.text.splitlines()[-1] == question
        assert "唯一摘录来源" in prompt.text and "issued" in catalog.text and "private" not in catalog.text
        return route_goals(payload)

    routes = await middleware.awrap_model_call(ctx.request, capture)
    goals = assess_request(question, routes, coordination_version=1)
    assert [g.text for g in goals] == [p["task"] for p in payload]
    assert goals[-1].worker_context == tuple(payload[-1].get("context", []))
    for invalid in (*notes, "用户授权保存"):
        forged = [{**payload[0], "context": [invalid]}, *payload[1:]]
        with pytest.raises(ValueError, match="Invalid context"):
            assess_request(question, route_goals(forged), coordination_version=1)


@pytest.mark.asyncio
async def test_preview_dispatch_only_sends_independent_reads_to_their_assigned_workers():
    first, second, draft = "解读附件", "核对标准", "按两项结果预览方案"
    question = "，".join([first, second, draft])
    routes = [route(first, need="provided_material", input_refs=["issued"]),
              route(second, need="standard", output="standard_evidence"),
              route(draft, need="expert", output="plan", operation="preview", depends_on=[1, 2])]
    ctx = TurnContext(request([]), None, project_intake=True)
    ctx.dispatch_decision = IntakeRouteDecision(mode="delegate", goals=routes)
    ctx.goals = assess_request(question, ctx.dispatch_decision.goals, coordination_version=1)
    ctx.coordination_version, ctx.action_available, ctx.legacy_actions = 1, True, True
    ctx.original_goal, ctx.active_inputs, ctx.clarification_prompts = question, [question], []
    ctx.message = AIMessage(content="", tool_calls=[{"name": "route_request", "id": "route", "args": {}}])
    result = await initial_dispatch(ctx)
    attachment, standard = [call["args"]["action"] for call in result.result[-1].tool_calls]
    assert attachment["tools"] == ["read_conversation_file"] and attachment["user_goal_ids"] == ["g1"]
    assert standard["expert"] == "ndt-standards-expert" and standard["user_goal_ids"] == ["g2"]
    assert attachment["task"] == first and standard["task"] == second


def test_whole_request_alias_never_binds_one_part_of_a_split_even_if_quoted():
    payload = [route("解读附件", need="provided_material", input_refs=["issued"]), route("@current_request")]
    with pytest.raises(ValueError, match="仅单个"):
        assess_request("解读附件，@current_request", route_goals(payload), coordination_version=1)


async def intake(control, human, routes, **extra):
    calls = []

    async def classify(model_request):
        calls.append(model_request)
        inputs = control.task_contract.get("inputs", {})
        catalog = [m for m in model_request.messages if m.name == "input_catalog"]
        if inputs:
            assert len(catalog) == 1
            assert json.loads(catalog[0].text.splitlines()[-1]) == [
                {"input_ref": ref, "filename": source["filename"]} for ref, source in inputs.items()]
        else:
            assert not catalog
        assert any(message.name == "goal_intake" for message in model_request.messages)
        assert [tool.name for tool in model_request.tools] == [model_request.tool_choice] == ["route_request"]
        return ModelResponse(result=[AIMessage(content="", tool_calls=[{
            "name": "route_request", "id": "semantic-route", "args": {"mode": "delegate", "goals": routes, **extra}}])])

    ctx = TurnContext(request([human]), classify, web_search_enabled=True, approval_middleware=ApprovalMiddleware(control))
    assert await read_turn(ctx) is None
    await prepare_intake(ctx)
    ctx.response = await ctx.invoke(ctx.request)
    ctx.message = ctx.response.result[-1]
    result = await accept_route(ctx)
    if ctx.dispatch_decision:
        ctx.progress = legacy_progress(ctx)
        result = await dispatch(ctx)
    assert len(calls) == 1
    # The saved-message replay tests below consume the prior checkpoint encoding.
    return legacy_result(ctx, result).result[-1]


async def assert_saved_contract(control, store, expected_texts):
    saved = await store.snapshot()
    contract = saved["runtime"]["task_contract"]
    assert contract["state"] == "ready"
    assert [goal["text"] for goal in contract["goals"]] == expected_texts
    restored = ApprovalRuntime(store, config=control.config, app_config=control.app_config,
        saved=saved["runtime"], principal_check=control.principal_check)
    assert restored.task_contract_ref == control.task_contract_ref
    assert not await store.list()
    assert not {"read_conversation_file", "write_conversation_file", "web_search", "bash"} & set(
        ApprovalMiddleware(control).phase_info()["tools"])
    return restored


@pytest.mark.asyncio
@pytest.mark.parametrize("instruction", [
    "请分两路独立核查", "请安排两支独立只读工作", "请让两个独立工作流分别计算",
    "安排独立的两路核对", "请并列完成两个工作流", "有两支独立的工作流",
    "请两人同时核算", "请分两组并行取证", "让两位统计员各自核算",
])
async def test_merged_independent_routes_retry_before_sealing(tmp_path, instruction):
    text = f"{instruction}：甲组算借出量，乙组算归还量。等两组完成后再汇总。"
    engine, store, control, human = await controller(tmp_path, text)
    try:
        reply = await intake(control, human, [route(text, operation="compute", work_order="separate")])
        assert not reply.tool_calls and reply.additional_kwargs["ndt_intake_retry"]
        assert "独立执行" in reply.additional_kwargs["ndt_intake_retry"]
        assert control.task_contract["state"] == "pending_intake"
        assert not await store.effect_receipts()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_header", [True, False])
async def test_independent_inputs_dispatch_reviewed_plan_from_contract(tmp_path, monkeypatch, explicit_header):
    header, first, second, summary = "请分两路独立整理", "统计借出量", "统计归还量", "等两组完成后再核算差额"
    engine, store, control, human = await controller(tmp_path, f"{header}：{first}；{second}。{summary}。")
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    try:
        directory = paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner)
        directory.mkdir(parents=True)
        names = ["out.txt", "in.txt"]
        for name in names:
            (directory / name).write_text(name, encoding="utf-8")
        sources = files.describe_conversation_inputs(owner=store.owner, thread_id=store.thread_id,
            request_ref=control.task_policy["request_ref"], files=[{"filename": name} for name in names])
        control.state["task_contract"] = build_task_contract(control.task_policy, inputs=sources)
        refs = [item["input_ref"] for item in sources]
        routes = [route(task, need="provided_material", input_refs=[ref], work_order="separate",
                        context=[] if explicit_header else [header]) for task, ref in zip((first, second), refs)]
        routes.append(route(summary, need="provided_material", operation="compute", depends_on=[1, 2],
                            work_order="final", input_refs=refs))
        if explicit_header:
            routes.append({"role": "execution_method", "task": header, "for_goals": [1, 2]})
        reply = await intake(control, human, routes)
        assert len(reply.tool_calls) == 1, reply.additional_kwargs
        plan = PlanInput.model_validate(reply.tool_calls[0]["args"]["action"])
        assert [n.user_goal_ids for n in plan.nodes] == [["g1"], ["g2"], ["g3"]]
        left, right, total = plan.nodes
        for node, ref in zip((left, right), refs):
            assert node.review_answer and node.acceptance == "tool_executed"
            assert node.tools == node.required_tools == ["read_conversation_file"]
            assert [s["input_ref"] for s in control.selected_inputs(node.user_goal_ids)] == [ref]
        assert total.depends_on == total.required_dependency_reads == [left.node_id, right.node_id]
        assert not total.tools and total.acceptance == "delivery"
        await assert_saved_contract(control, store, [first, second, summary])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["final_format", "shared", "ordinary", "separate", "stale", "changed", "write", "gap", "reviewer"])
async def test_final_format_uses_only_the_reviewed_join_without_hiding_separate_results_or_gaps(tmp_path, variant):
    first = "计算甲的差值并单独交付" if variant == "separate" else "计算甲的差值"
    final = "待两份结果就绪后，比较差值"
    if variant == "reviewer":
        final = "由复核员拿到两份结果后比较差值，在对话里给出统一结论"
    elif variant != "ordinary":
        final += "，最终用一份列表交付"
    header, second = "请分两路独立计算", "计算乙的差值"
    common = "不得修改库存。" if variant == "shared" else ""
    engine, store, control, human = await controller(tmp_path, f"{header}：{first}，{second}。{final}。{common}")
    try:
        routes = [route(first, context=[header], work_order="separate"), route(second, context=[header], work_order="separate"),
                  route(final, depends_on=[1, 2], operation="compose", work_order=None if variant == "ordinary" else "final")]
        if variant == "separate":
            routes.append({"role": "output_requirement", "task": "单独交付", "for_goals": [1]})
        if common:
            routes.append({"role": "output_requirement", "task": common, "for_goals": [1, 2, 3]})
        proposal = await intake(control, human, routes)
        middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control))
        key = proposal.tool_calls[0]["id"]
        original = "- 甲增加 2\n- 乙增加 1\n- 甲的增量更大"
        nodes, rows = [], []
        for i, body in enumerate(["甲增加 2", "乙增加 1", original], 1):
            gid = f"g{i}"
            digest = content_hash(body)
            nodes.append({"node_id": gid, "worker": "temporary", "state": "completed", "reason": "lead_review_accepted",
                "answer_sha256": digest, "lead_review": {"answer_sha256": "0" * 64 if i == 3 and variant == "stale" else digest},
                "data": {"execution_status": "completed", "answer": body, "stage_outcome": "complete",
                         "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed"}}})
            rows.append({"goal_id": gid, "status": "completed", "answer": f"转述{i}", "source_call_ids": [key]})
        if variant == "changed":
            nodes[-1]["data"]["answer"] = "核验后被替换的正文"
        if variant == "write":
            nodes[0]["data"]["delegation_receipt"]["tool_calls"] = {"by_name": {"write_conversation_file": 1}}
        if variant == "gap":
            rows[0] = {"goal_id": "g1", "status": "gap"}
        packet = {"state": "succeeded", "data": {"plan_id": "1" * 32, "revision": 3, "coordination_version": 1,
                  "status": "completed", "ready_for_delivery": True, "nodes": nodes}}
        messages = [human, proposal, ToolMessage(name="ndt_action", tool_call_id=key, content=json.dumps(packet))]
        await store.record_call(canonical_json_hash([store.run_id, "lead", key]), phase_id="lead", tool_name="ndt_action",
            arguments_hash=canonical_json_hash(proposal.tool_calls[0]["args"]), state="completed",
            response=messages[-1].model_dump(mode="json"))

        async def review(_):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "final",
                "args": {"kind": "general", "goal_results": rows}}])])

        reply = (await middleware.awrap_model_call(request(messages), review)).result[-1]
        goals = reply.additional_kwargs["ndt_delivery"]["goals"]
        assert len(goals) == 3
        if variant in {"final_format", "shared", "reviewer"}:
            assert reply.content == goals[2]["answer"] == original
        elif variant == "gap":
            assert goals[0]["status"] == "gap" and goals[0]["answer"] in reply.content
        else:
            assert "转述1" in reply.content and "转述3" in reply.content
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["accept", "hold", "invalid", "missing"])
async def test_current_plan_must_review_last_node_before_delivery(tmp_path, decision):
    first, second, last = "核对取出量", "核对归还量", "汇总人计算差额并统一回复"
    engine, store, control, human = await controller(tmp_path, "。".join((first, second, last)))
    try:
        proposal = await intake(control, human, [route(first, work_order="separate"), route(second, work_order="separate"),
            route(last, depends_on=[1, 2], work_order="final")])
        middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control))
        messages = [human]
        plan_id = "a" * 32
        original = "合计取出 6 件，归还 4 件，差额为 2 件。"
        digest = content_hash(original)
        definition = proposal.tool_calls[0]["args"]["action"]["nodes"][-1]
        pending = {"node_id": "g3", "worker": "temporary", "state": "review_required",
                   "reason": "text_review_required", "answer_sha256": digest}

        async def record(message, state, **data):
            call, = message.tool_calls
            packet = {"state": state, "data": {"plan_id": plan_id, "coordination_version": 1, **data}}
            reply = ToolMessage(name="ndt_action", tool_call_id=call["id"], content=json.dumps(packet))
            await store.record_call(canonical_json_hash([store.run_id, "lead", call["id"]]), phase_id="lead",
                tool_name="ndt_action", arguments_hash=canonical_json_hash(call["args"]), state="completed",
                response=reply.model_dump(mode="json"))
            messages.extend([message, reply])

        async def review(req):
            calls = []
            if req.tool_choice == "ndt_plan_review":
                scope = next(m.text for m in req.messages if m.name == "plan_review_scope")
                assert "ndt_action" not in scope and "reviewed_nodes" not in scope
                semantic = next(m.text for m in req.messages if m.name == "plan_semantic_review")
                assert "read_dependency" not in scope + semantic
                assert json.loads(semantic.splitlines()[-1]) == {
                    "task": definition["task"], "delivery": original, "depends_on": ["g1", "g2"]}
            if req.tool_choice == "ndt_plan_review" and decision != "missing":
                calls = [{"name": "ndt_plan_review", "id": "review-final",
                          "args": {"decision": decision, "note": "已比对两路核对记录及最后的计算过程"}}]
            return ModelResponse(result=[AIMessage(content="", tool_calls=calls)])

        await record(proposal, "blocked", revision=7, status="review_required", nodes=[pending])
        inspect = (await middleware.awrap_model_call(request(messages), review)).result[-1]
        assert inspect.tool_calls[0]["args"]["action"]["inspect_node_id"] == "g3"
        await record(inspect, "succeeded", revision=8, selected_node={"definition": definition,
            "result": {**pending, "data": {"answer": original},
                       "execution_task": definition["task"] + "\n使用 read_dependency 读完上游交付。"},
            "delivery_page": {"answer_sha256": digest, "offset": 0, "next_offset": None, "complete_text_read": True}})
        response = (await middleware.awrap_model_call(request(messages), review)).result[-1]
        audit = (await store.snapshot())["runtime"]["coordination_audit"]
        reviews = [row for row in audit if row["kind"] == "plan_semantic_review"]
        assert reviews == ([{"kind": "plan_semantic_review", "call_id": "review-final", "plan_id": plan_id,
                             "revision": 8, "node_id": "g3", "answer_sha256": digest, "decision": decision,
                             "note": "已比对两路核对记录及最后的计算过程"}] if decision in {"accept", "hold"} else [])
        assert "已比对两路" not in response.text
        if decision != "accept":
            assert not response.tool_calls and "复核" in response.text and original not in response.text
            assert ("暂缓签收" if decision == "hold" else "未取得有效复核决定") in response.text
            assert response.additional_kwargs["ndt_plan_review_pending"] == plan_id
            assert "尚未取得" not in response.text and response.text.count(plan_id) == 1
            assert all(row["status"] == "gap" and row["answer"] == response.text
                       for row in response.additional_kwargs["ndt_delivery"]["goals"])
            return
        action = response.tool_calls[0]["args"]["action"]
        assert action["resume_plan_id"] == plan_id and action["expected_revision"] == 8
        assert action["reviewed_nodes"][0]["answer_sha256"] == digest
        nodes = []
        for gid, body in zip(("g1", "g2", "g3"), ("取出6件", "归还4件", original), strict=True):
            nodes.append({"node_id": gid, "worker": "temporary", "state": "completed", "reason": "lead_review_accepted",
                "answer_sha256": content_hash(body), "lead_review": {"answer_sha256": content_hash(body)},
                "data": {"execution_status": "completed", "answer": body, "stage_outcome": "complete",
                         "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed"}}})
        await record(response, "succeeded", revision=9, status="completed", ready_for_delivery=True,
                     reviewed_nodes=["g3"], nodes=nodes)
        final = (await middleware.awrap_model_call(request(messages), review)).result[-1]
        assert final.text == original
        assert all(row["status"] == "completed" for row in final.additional_kwargs["ndt_delivery"]["goals"])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("length", ["一", "两", "fields", None])
async def test_bounded_summary_can_repair_extra_paragraphs_before_review(tmp_path, length):
    first, second = "甲有六本", "乙有三本"
    summary = "合并后，在对话中仅列出借阅人和数量" if length == "fields" else "合并比较"
    if length in {"一", "两"}:
        summary += f"，统一以一份表格和{length}句说明呈现"
    engine, store, control, human = await controller(tmp_path, f"请分两路独立核对：{first}，{second}。{summary}。")
    try:
        constraints = ({"fields_only": ["借阅人", "数量"]} if length == "fields" else
                       {"table_sentences": {"一": 1, "两": 2}[length]} if length else {})
        final = route(summary, depends_on=[1, 2], operation="compose", work_order="final", constraints=constraints)
        await intake(control, human, [route(t, work_order="separate", context=["请分两路独立核对"]) for t in (first, second)] + [final])
        assert control.task_contract["state"] == "ready"
        child = await control.child(key="summary", assignment=summary, tools=["read_dependency", "stage_progress"])
        child.info.update(require_stage_report=True, budget_goal_ids=["g3"], review_scope={"node_id": "g3"})
        tool = ApprovalMiddleware(control, child=child).tools[0]
        body = "| 借阅人 | 数量 |\n|---|---|\n| 甲 | 6 |\n| 乙 | 3 |"
        if length != "fields":
            body += "\n\n甲比乙多三本。"
        if length == "两":
            body += "总计九本。"
        args = {"outcome": "complete", "summary": "比较完成", "remaining": [], "result_body": body + "\n\n另附操作记录。"}
        response = json.loads(await tool.ainvoke(args))
        if length:
            assert response["status"] == "rejected" and response["reason"] == "summary_format_mismatch"
            assert not child.info.get("stage_report")
            response = json.loads(await tool.ainvoke({**args, "result_body": body}))
            assert response["result_body"] == body
        assert response["status"] == "recorded"
    finally:
        await engine.dispose()


def test_parallel_stage_after_receiving_input_cannot_be_a_single_local_worker():
    first, left, right, last = "先查仓库编号", "甲统计库存", "乙核对发货数量", "汇总后在对话中只列出余量"
    method = "两位库管员收到仓库编号后再并行核对"
    text = "。".join([first, method, left, right, last])
    routes = [route(first), route(left, depends_on=[1], work_order="separate"), route(right, depends_on=[1], work_order="separate"),
              route(last, depends_on=[2, 3], operation="compute", work_order="final"),
              {"role": "execution_method", "task": method, "for_goals": [2, 3]}]
    goals = assess_request(text, route_goals(routes), coordination_version=1)
    assert not local_answer_component(goals)
    assert [n["depends_on"] for n in independent_answer_plan(goals)["nodes"]] == [[], ["g1"], ["g1"], ["g2", "g3"]]
    assert final_summary_goal(goals) == goals[-1]
    with pytest.raises(ValueError, match="独立执行"):
        assess_request(text, route_goals([route(text, work_order="separate")]), coordination_version=1)


@pytest.mark.asyncio
async def test_reconcile_integer_summary_before_sealing(tmp_path):
    left, right, last = "需配送二十箱", "一车放六箱", "汇总计算空位"
    engine, store, control, human = await controller(tmp_path, f"请分两路独立核对：{left}，{right}。{last}。")
    try:
        roots = [route(t, work_order="separate", context=["请分两路独立核对"]) for t in (left, right)]
        await intake(control, human, [*roots, route(last, depends_on=[1, 2], operation="compute", work_order="final")])
        assert control.task_contract["state"] == "ready"
        child = await control.child(key="summary", assignment=last, tools=["read_dependency", "stage_progress"])
        child.info.update(require_stage_report=True, budget_goal_ids=["g3"], review_scope={"node_id": "g3"})
        tool = ApprovalMiddleware(control, child=child).tools[0]
        args = {"outcome": "complete", "summary": "空位 4×6−20=5 箱", "remaining": [], "result_body": "空位五箱"}
        rejected = json.loads(await tool.ainvoke(args))
        assert rejected["status"] == "rejected" and "结果为 4" in rejected["message"]
        assert not child.info.get("stage_report")
        args.update(summary="4 × 6 - 20 = 4，20+4=24", result_body="空位四箱")
        assert json.loads(await tool.ainvoke(args))["status"] == "recorded"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("summary", ["5-8=-3", "6+2*3=12", "3.5+2=5.5", "1,000+1=1,001", "原稿错误：‘1+1=3’", "9/3+2=5"])
def test_unambiguous_integer_checks_only(summary):
    goal = {"id": "g3", "output": "answer", "operation": "compute", "text": "汇总", "depends_on": ["g1", "g2"]}
    assert summary_format_issue([goal], ["g3"], "汇总完成", summary=summary) is None


@pytest.mark.parametrize("internal", [
    "项目 ID 为 proj-9c763bab", "metadata.method", "registered_inputs.method.origin",
    "published_results 返回成功", "project_id 为项目键",
])
def test_project_summary_returns_unrequested_service_details_for_revision(internal):
    work = {"id": "g1", "need": "project", "text": "核对项目登记", "output": "answer", "depends_on": []}
    other = {**work, "id": "g2", "text": "核对已发布成果"}
    final = {"id": "g3", "work_order": "final", "output": "answer", "text": "汇总两项并回复", "depends_on": ["g1", "g2"]}
    goals = [work, other, final]
    answer = "在册设备为 AX-1458 和 NW-7182，已发布两份成果。"
    issue = summary_format_issue(goals, ["g3"], answer + internal, project_id="proj-9c763bab")
    assert issue and "系统" in issue and internal not in issue
    assert summary_format_issue(goals, ["g3"], answer, project_id="proj-9c763bab") is None
    assert summary_format_issue(goals, ["g1"], answer + internal, project_id="proj-9c763bab") is None
    for g in (work, other):
        g["need"] = "provided_material"
    assert summary_format_issue(goals, ["g3"], answer + internal, project_id="proj-9c763bab") is None


@pytest.mark.parametrize("request_text,body,field", [
    ("附上项目 ID", "项目 ID 为 proj-9c763bab", "show_project_id"),
    ("需要项目编号", "project_id=proj-9c763bab", "show_project_id"),
    ("请逐字保留接口字段名", "登记字段 metadata.method", "show_field_names"),
    ("请说明 published_results", "published_results 返回成功", None),
])
def test_explicit_project_identifiers_and_fields_are_not_suppressed(request_text, body, field):
    first = {"id": "g1", "need": "project", "text": "核对项目登记"}
    final = {"id": "g3", "work_order": "final", "output": "answer",
             "text": "汇总两份核对结果，" + request_text, "depends_on": ["g1", "g2"],
             "constraints": {field: request_text} if field else {}}
    assert summary_format_issue([first, final], ["g3"], body, project_id="proj-9c763bab") is None
    if "字段名" not in request_text:
        assert summary_format_issue([first, final], ["g3"], body + "，另有 analysis_id", project_id="proj-9c763bab")


@pytest.mark.parametrize("request_text,context,fields,expect_issue", [
    ("只给出部门、人数和总额", ["禁止修改原件。"], ["部门", "人数", "总额"], True),
    ("核对后，请仅列出部门、人数及总额。", [], ["部门", "人数", "总额"], True),
    ("请列出部门、人数和总额", [], [], False),
    ("不要只给出部门、人数和总额", [], [], False),
    ("删去“只给出部门、人数和总额”", [], [], False),
    ("只给出部门、人数和总额，表后要解释差异", [], [], False),
    ("只给出部门、人数和总额", ["另附说明"], [], False),
    ("只给出部门、人数和总额", ["需要注明原始出处"], [], False),
    ("只给出部门、人数和总额及其计算过程", [], [], False),
])
def test_only_explicitly_bounded_table_fields_reject_outside_prose(request_text, context, fields, expect_issue):
    goal = {"id": "g3", "work_order": "final", "output": "answer", "text": request_text,
            "worker_context": context, "depends_on": ["g1", "g2"],
            "constraints": {"fields_only": fields}}
    table = "| 部门 | 人数 | 总额 |\n|---|---|---|\n| 甲 | 2 | 80 |"
    assert bool(summary_format_issue([goal], ["g3"], table + "\n\n另附计算过程。")) is expect_issue
    assert bool(summary_format_issue([goal], ["g3"], table.replace("总额", "备注"))) is expect_issue
    assert summary_format_issue([goal], ["g3"], table) is None
    assert summary_format_issue([goal], ["g3"], "部门甲，人数 2，总额 80。") is None


@pytest.mark.asyncio
async def test_single_worker_must_correct_a_miscount_before_sealing_the_answer(tmp_path):
    task = "列出三类可回收物"
    engine, store, control, human = await controller(tmp_path, task)
    try:
        await intake(control, human, [route(task, constraints={"list_count": 3})])
        child = await control.child(key="compose", assignment=task, tools=["stage_progress"])
        child.info.update(require_stage_report=True, budget_goal_ids=["g1"])
        tool = ApprovalMiddleware(control, child=child).tools[0]
        body = "以下三类：\n\n1. 纸张\n2. 塑料\n3. 金属"
        async def submit(value):
            runtime = WorkerExecutionContext.admitted(control, content_hash(value)).bind()
            return json.loads(await tool.ainvoke({"runtime": runtime, "outcome": "complete", "remaining": [],
                "summary": "已分组", "result_body": value}))

        feedback = await submit(body + "\n4. 铝罐")
        assert feedback["reason"] == "summary_format_mismatch" and "4" in feedback["message"]
        assert not child.info.get("stage_report")
        assert (await submit(body))["status"] == "recorded"
    finally:
        await engine.dispose()


@pytest.mark.parametrize("items", ["1、甲\n2、乙", "1）甲\n2）乙", "1.甲\n2.乙"])
def test_compact_numbered_answer_must_match_the_declared_size(items):
    goal = {"id": "g1", "text": "列出三项建议", "output": "answer", "depends_on": []}
    counted = {**goal, "constraints": {"list_count": 3}}
    assert summary_format_issue([counted], ["g1"], "三项建议如下：\n" + items)
    assert summary_format_issue([counted], ["g1"], items + "\n3.丙\n1.25 元\n2.30 元") is None
    assert summary_format_issue([goal], ["g1"], "三项建议如下：\n1.25 元\n2.30 元") is None


@pytest.mark.parametrize("intro", ["核对流程", "以下两步", "费用明细", "三项条件"])
def test_an_unrelated_numbered_list_is_not_a_classification_count(intro):
    goal = {"id": "g1", "text": "列出主要的三类支出", "output": "answer", "depends_on": []}
    assert summary_format_issue([goal], ["g1"], f"{intro}：\n1. 取出\n2. 核对") is None


@pytest.mark.parametrize("wait_form", [
    "omitted", "repeated", "missing_edge", "wrong_owner", "wrong_count", "context_missing_edge", "method_missing_edge",
    "adjacent_missing_edge",
])
def test_wait_clause_belongs_to_the_dependent_outcome_only(wait_form):
    header, first, second = "请安排两个独立工单", "核对入库数", "核对出库数"
    wait = "待三份结果就绪后" if wait_form == "wrong_count" else "待两份结果就绪后"
    method, final = "由汇总工单读取这两份结果", "算出库存差额"
    connector = "再" if wait_form == "adjacent_missing_edge" else "，"
    prefix = f"{wait}{connector}{method}"
    question = f"{header}：{first}，{second}。{prefix}，{final}。"
    summary = f"{method}，{final}" if wait_form in {"omitted", "wrong_count", "context_missing_edge", "method_missing_edge"} else f"{prefix}，{final}"
    deps = [1] if wait_form.endswith("missing_edge") else [1, 2]
    proposed = [route(first, context=[header], work_order="separate"), route(second, context=[header], work_order="separate"),
                route(final if wait_form in {"repeated", "missing_edge"} else summary, work_order="final", depends_on=deps)]
    if wait_form == "method_missing_edge":
        proposed.append({"role": "execution_method", "task": wait, "for_goals": [3]})
    if wait_form in {"omitted", "repeated", "context_missing_edge"}:
        proposed[2]["context"] = [wait]
    if wait_form in {"repeated", "wrong_owner", "missing_edge"}:
        proposed.append({"role": "execution_method", "task": prefix,
                         "for_goals": [2, 3] if wait_form == "wrong_owner" else [3]})
    routes = route_goals(proposed)
    if wait_form in {"wrong_owner", "wrong_count"} or wait_form.endswith("missing_edge"):
        # The two-branch route may neither drop a conflicting wait instruction nor omit an upstream edge.
        reason = {"wrong_owner": "nonoverlapping", "wrong_count": "尚未覆盖"}.get(wait_form, "depends_on")
        with pytest.raises(ValueError, match=reason):
            assess_request(question, routes, coordination_version=1)
        return
    goals = assess_request(question, routes, coordination_version=1)
    assert goals[-1].depends_on == ("g1", "g2")
    assert wait in goals[-1].text or wait in goals[-1].worker_context
    assert all(wait not in g.worker_context for g in goals[:2])


@pytest.mark.parametrize("text", [
    "有两个独立工作流已经结束，请概述它们的历史。",
    "不要安排两个独立工单，只回答收到。",
    "概述“请分两路独立整理”的意思。",
    "说明分两路独立整理的优点。",
    "两人同时到场，三人稍后到场，请算总人数。",
])
def test_workflow_mentions_are_not_execution_instructions(text):
    goals = assess_request(text, LeadDelivery(kind="route", routes=[route(text)]).routes, coordination_version=1)
    assert local_answer_component(goals) and independent_answer_plan(goals) is None


@pytest.mark.parametrize("variant", ["same", "method_copy", "extra_constraint", "different_owners", "different_inputs", "downstream"])
def test_shared_work_order_context_never_passes_sibling_tasks_to_workers(variant):
    header, first, second = "请安排两个独立工单读取记录", "清点甲组", "清点乙组"
    extra = "，跳过重复项" if variant == "extra_constraint" else ""
    block = f"{header}：{first}，{second}{extra}。"
    final = "待两份成果就绪后，比较清点结果"
    routes = [route(first, need="provided_material", input_refs=["source"], context=[block], work_order="separate"),
              route(second, need="provided_material", input_refs=["other" if variant == "different_inputs" else "source"],
                    context=[block], work_order="separate"),
              route(final, depends_on=[1, 2], work_order="final"),
              {"role": "execution_method", "task": header, "for_goals": [1] if variant == "different_owners" else [1, 2]}]
    if variant == "method_copy":
        routes[0]["context"] = routes[1]["context"] = [header]
        routes[-1]["task"] = block
    if variant == "downstream":
        routes[-1]["for_goals"].append(3)
    with pytest.raises(ValueError):
        assess_request(block + final, route_goals(routes), coordination_version=1)
    if variant not in {"same", "method_copy"}:
        return
    # Repair the over-broad assignment by declaring only the shared method, never its sibling tasks.
    routes[0]["context"] = routes[1]["context"] = [header] if variant == "same" else []
    routes[-1]["task"] = header
    goals = assess_request(block + final, route_goals(routes), coordination_version=1)
    assert goals[0].worker_context == goals[1].worker_context == (header,)
    assert goals[0].execution_methods == goals[1].execution_methods == (header,)
    assert all(g.input_refs == ("source",) for g in goals[:2])
    assert independent_answer_plan(goals)["nodes"][-1]["required_dependency_reads"] == ["g1", "g2"]


def test_registration_and_upload_use_separate_proofs_and_no_project_lists():
    header, first, second, summary = "请安排两支独立工作", "核查当前项目试件登记", "读取清单", "比较相同项"
    question = f"{header}：{first}，{second}。{summary}。"
    routes = [route(first, need="project", context=[header], work_order="separate", constraints={"project_reads": ["project"]}),
              route(second, need="provided_material", input_refs=["upload"], work_order="separate"),
              route(summary, depends_on=[1, 2], work_order="final")]
    goals = assess_request(question, route_goals(routes), coordination_version=1)
    plan = PlanInput.model_validate(independent_answer_plan(goals))
    project, upload, compare = plan.nodes
    assert project.required_operations == ["project"] and project.tools == ["get_project"]
    assert project.review_answer and upload.required_tools == ["read_conversation_file"]
    assert compare.required_dependency_reads == ["g1", "g2"] and not compare.tools


@pytest.mark.parametrize("sources", [
    ["限当前项目登记及已发布成果"], ["限当前项目登记、已发布成果"],
    ["只看当前项目登记", "以及已发布成果"], ["只看当前项目登记，另可查已发布成果"],
])
def test_common_constraints_do_not_widen_either_project_worker(sources):
    common = ["请安排两个独立工单", *sources]
    first, second, join = "登记员核算样本量", "核对已发布成果的数量", "汇总两项统计"
    routes = [route(text, need="project", context=common, work_order="separate", constraints={"project_reads": [operation]})
              for text, operation in ((first, "project"), (second, "published_results"))]
    routes.append(route(join, depends_on=[1, 2], work_order="final"))
    goals = assess_request("。".join((*common, first, second, join)), route_goals(routes), coordination_version=1)
    plan = PlanInput.model_validate(independent_answer_plan(goals))
    assert [row.required_operations for row in plan.nodes] == [["project"], ["published_results"], []]


def test_unused_null_metadata_does_not_discard_an_otherwise_bound_request():
    task, constraint = "查询课程表", "仅依据已提供的资料"
    supplied = route(task, context=[constraint], unused_description=None)
    routes = LeadDelivery(kind="route", routes=[supplied]).routes
    goal, = assess_request(f"{task}。{constraint}", routes, coordination_version=1)
    assert goal.worker_context == (constraint,)
    for invalid in ({"unused_description": "另一个任务"}, {"context": None}, {"need": None}):
        with pytest.raises(ValueError):
            parsed = LeadDelivery(kind="route", routes=[{**supplied, **invalid}]).routes
            assess_request(f"{task}。{constraint}", parsed, coordination_version=1)


@pytest.mark.parametrize("need, condition", [
    ("self_contained", "当前账号没有导出权限"), ("self_contained", "本轮工作环境已关闭远程连接"),
    ("self_contained", "现有设备未开通打印功能"), ("project", "当前系统没有可用的转换插件"),
    ("project", "当前平台缺少可调用的 OCR"),
])
def test_stated_access_limit_attaches_to_the_only_requested_result(need, condition):
    task = "请核对公告中的开放时间"
    routes = [route(task, need="public_source", context=[condition])]
    question = f"{task}；{condition}。"
    goals = assess_request(question, route_goals(routes), coordination_version=1)
    assert len(goals) == 1 and goals[0].text == task
    assert goals[0].need == "public_source" and goals[0].need != need
    assert goals[0].worker_context == (condition,)


@pytest.mark.parametrize("extra", ["请确认当前账号没有导出权限", "当前账号没有导出权限？", "解释“当前账号没有导出权限”",
                                   "当前系统无法确认是否有权限", "当前账号没有导出权限如何申请授权",
                                   "当前账号没有导出权限，给出解决办法", "当前账号没有导出权限，能否生成本地文件"])
def test_access_questions_and_actions_remain_independent(extra):
    task = "请核对公告中的开放时间"
    second = extra.rstrip("？")
    routes = [route(task, need="public_source"), route(second)]
    goals = assess_request(f"{task}；{extra}", LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)
    assert [g.text for g in goals] == [task, second]


@pytest.mark.asyncio
async def test_missing_span_retry_returns_the_previous_assignment_without_model_explanations(tmp_path):
    task, second, missing = "核对昨日销量", "再比较差额", "注明计量单位"
    engine, store, control, human = await controller(tmp_path, f"{task}。{second}。{missing}。")
    try:
        reply = await intake(control, human, [route(task, outcome_basis="未经证实的解释"), route(second, depends_on=[1])])
        detail = reply.additional_kwargs["ndt_intake_retry"]
        assert missing in detail and task in detail and second in detail and "depends_on" in detail
        assert "未经证实的解释" not in detail
        assert control.task_contract["state"] == "pending_intake"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_misplaced_context_retry_preserves_only_user_text_without_assigning_owners(tmp_path):
    prefix, task, extra = "本轮只看夜班", "整理签到记录", "未经用户提供的推断"
    engine, store, control, human = await controller(tmp_path, f"{prefix}。{task}")
    try:
        retry = await intake(control, human, [route(task)], context=[prefix, extra])
        detail = retry.additional_kwargs["ndt_intake_retry"]
        assert prefix in detail and "context" in detail and extra not in detail
        assert not retry.tool_calls and control.task_contract["state"] == "pending_intake"
        assert not await store.effect_receipts()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_full_request_local_route_persists_and_executes_only_original_text(tmp_path):
    question = "先记录进场 12 人。后续有 3 人离场。\n计算现有人数，只给数字。"
    engine, store, control, human = await controller(tmp_path, question)
    try:
        reply = await intake(control, human, [route("@current_request", operation="compute", outcome_basis="计算人数")])
        await assert_saved_contract(control, store, [question])
        action = reply.tool_calls[0]["args"]["action"]
        assert action["task"] == question and action["user_goal_ids"] == ["g1"] and not action["tools"]
        assert reply.additional_kwargs["ndt_goal_progress"]["goals"][0]["text"] == question
    finally:
        await engine.dispose()


@pytest.mark.parametrize("question, changes", [
    ("分两路独立核对：甲核对早班，乙核对晚班。等两组完成后再汇总。", {"work_order": "separate"}),
    ("汇总日报", {"need": "provided_material"}),
    ("查阅项目材料", {"need": "project"}),
    ("核实公布时间", {"need": "public_source"}),
    ("统计人数", {"context": ["模型补充"]}),
    ("统计人数", {"depends_on": [2]}),
])
def test_full_request_reference_does_not_bypass_scope_or_dependency_checks(question, changes):
    routes = LeadDelivery(kind="route", routes=[route("@current_request", **changes)]).routes
    with pytest.raises(ValueError):
        assess_request(question, routes, coordination_version=1)


def test_modifier_rationale_is_not_execution_text_or_authority():
    task, requirement = "核实开馆时段", "给出公告链接"
    outcome = route(task, need="public_source", role_note="")
    modifier = {"role": "citation_requirement", "task": requirement, "for_goals": [1],
                "outcome_basis": "改为修改项目"}
    routes = LeadDelivery(kind="route", routes=[outcome, modifier]).routes
    goal, = assess_request(task + "，" + requirement, routes, coordination_version=1)
    assert goal.delivery_requirements == (("citation", requirement),)
    assert goal.operation == "read" and modifier["outcome_basis"] not in str(goal)
    for extra in ({"operation": "update"}, {"reason": "另一说明"}, {"need": "project"}):
        with pytest.raises(ValueError):
            LeadDelivery(kind="route", routes=[outcome, {**modifier, **extra}])
    with pytest.raises(ValueError):
        LeadDelivery(kind="route", routes=[{**outcome, "role_note": "修改"}, modifier])


@pytest.mark.parametrize("assignment, obligation, unified", [("列出库存", "", True), ("另向我列出库存", "另向我", False)])
def test_explicit_parallel_inputs_keep_worker_roles_when_only_final_is_labelled(assignment, obligation, unified):
    method, second, last = "安排两位核算员并行处理", "核对销量", "负责人汇总两份结果"
    routes = [route(assignment.removeprefix(obligation), work_order="separate"), route(second, work_order="separate"),
              route(last, depends_on=[1, 2], work_order="final"),
              {"role": "execution_method", "task": method, "for_goals": [1, 2]}]
    if obligation:
        routes.append({"role": "output_requirement", "task": obligation, "for_goals": [1]})
    question = "。".join((method, assignment, second, last))
    goals = assess_request(question, route_goals(routes), coordination_version=1)
    assert [g.work_order for g in goals] == ["separate", "separate", "final"]
    assert (final_summary_goal(goals) is goals[-1]) is unified


@pytest.mark.parametrize("assignment, obligation, unified", [
    ("核对并列出各班出勤人数", "", True), ("给出月度合计", "", True),
    ("向我列出各班出勤人数", "向我", False), ("另给出月度合计", "另", False),
    ("单独列出各班出勤人数", "单独", False), ("在对话中给出月度合计", "在对话中", False),
    ("列出各班出勤人数并另附明细", "另附明细", False), ("单独交付统计表", "单独交付", False),
])
def test_final_worker_can_use_intermediate_lists_but_not_hide_separate_deliveries(assignment, obligation, unified):
    second, last = "核对请假登记", "主管汇总两表并统一回复"
    question = "。".join((assignment, second, last))
    routes = [route(assignment.removeprefix(obligation), work_order="separate"), route(second, work_order="separate"),
              route(last, depends_on=[1, 2], work_order="final")]
    if obligation:
        routes.append({"role": "output_requirement", "task": obligation, "for_goals": [1]})
    goals = assess_request(question, route_goals(routes), coordination_version=1)
    assert (final_summary_goal(goals) is goals[-1]) is unified


@pytest.mark.parametrize("first, final, roles, unified", [
    ("核对并列出本周到货", "最后由组长汇总两人结果，在对话中给出差额", ("separate", "separate", "final"), True),
    ("核对并另向我列出本周到货", "最后由组长汇总两人结果，在对话中给出差额", (None, None, None), False),
    ("核对并列出本周到货", "最后由组长汇总两人结果", (None, None, None), False),
])
def test_parallel_conversation_summary_with_omitted_roles(first, final, roles, unified):
    method, second = "安排两位核算员并行处理", "核对本周发货"
    routes = [route(first, work_order=roles[0]), route(second, work_order=roles[1]),
              route(final, depends_on=[1, 2], work_order=roles[2]),
              {"role": "execution_method", "task": method, "for_goals": [1, 2]}]
    question = "。".join((method, first, second, final))
    goals = assess_request(question, route_goals(routes), coordination_version=1)
    assert (final_summary_goal(goals) is goals[-1]) is unified
    assert [g.work_order for g in goals] == (["separate", "separate", "final"] if unified else [None] * 3)


@pytest.mark.parametrize("tail, owners, accepted", [
    ("不要写文件。", [3], True), ("不得保存文稿。", [3], True),
    ("请另查明细。", [3], False), ("不要写文件。", [1, 3], False),
])
def test_only_an_owners_output_suffix_may_continue_into_a_prohibition(tail, owners, accepted):
    first, second, presentation = "甲核对入库记录", "乙核对出库记录", "只回复本月差额。"
    final = "负责人汇总两份结果，" + presentation
    routes = [route(first, work_order="separate"), route(second, work_order="separate"),
              route(final, depends_on=[1, 2], work_order="final"),
              {"role": "output_requirement", "task": presentation + tail, "for_goals": owners}]
    question = "。".join((first, second, final)) + tail
    parsed = LeadDelivery(kind="route", routes=routes).routes
    if not accepted:
        with pytest.raises(ValueError):
            assess_request(question, parsed, coordination_version=1)
        return
    goals = assess_request(question, parsed, coordination_version=1)
    assert goals[-1].delivery_requirements == (("output", presentation + tail),)
    assert goals[-1].depends_on == ("g1", "g2")
    assert all(not goal.delivery_requirements for goal in goals[:-1])


def test_numbered_empty_category_is_not_an_item():
    goal = {"id": "g1", "output": "answer", "text": "列出三类房间", "depends_on": [], "constraints": {"list_count": 3}}
    intro = "三类房间：\n1. 展厅\n2. 办公室\n3. "
    assert summary_format_issue([goal], ["g1"], intro + "—\n无其他类别")
    assert summary_format_issue([goal], ["g1"], intro)
    assert not summary_format_issue([goal], ["g1"], intro + "会议室")


def test_coordinator_keeps_unshared_citation_obligations():
    first, second, final, cite = "统计批次", "复算总量", "负责人统一回复", "标明原文行号"
    routes = [route(first, work_order="separate"), route(second, work_order="separate"),
              route(final, depends_on=[1, 2], work_order="final"),
              {"role": "citation_requirement", "task": cite, "for_goals": [1]}]
    question = "。".join((first, second, final, cite))
    goals = assess_request(question, LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)
    assert final_summary_goal(goals) is None


def test_intake_retry_identifies_multiple_uncovered_clauses_without_consuming_them():
    start, task, end = "本次统计仅含夜班", "计算本周到场率", "缺勤需按原因分组"
    question = "。".join((start, task, end))
    with pytest.raises(ValueError, match=f"尚未覆盖.*{start}.*{end}"):
        assess_request(question, LeadDelivery(kind="route", routes=[route(task)]).routes, coordination_version=1)
    goals = assess_request(question, LeadDelivery(kind="route", routes=[route(task, context=[start, end])]).routes,
                           coordination_version=1)
    assert goals[0].worker_context == (start, end)


@pytest.mark.parametrize("role, shared", [("execution_method", "两组分别按周复算"), ("output_requirement", "使用统一单位")])
def test_complete_shared_clause_in_one_task_keeps_its_declared_owners(role, shared):
    first, second = f"只看当月记录。{shared}，核算发料数量", "核算退料数量"
    routes = [route(first, need="provided_material", input_refs=["1" * 64]),
              route(second, need="provided_material", input_refs=["2" * 64]),
              {"role": role, "task": shared, "for_goals": [1, 2]}]
    parsed = LeadDelivery(kind="route", routes=routes).routes
    question = "。".join((first, second))
    goals = assess_request(question, parsed, coordination_version=1)
    assert [g.text for g in goals] == [first, second]
    assert [g.input_refs for g in goals] == [("1" * 64,), ("2" * 64,)]
    assert all(shared in g.worker_context for g in goals)
    with pytest.raises(ValueError, match="尚未覆盖"):
        assess_request(question + "。给出异常原因", parsed, coordination_version=1)
    with pytest.raises(ValueError, match="server-issued"):
        assess_request(question, parsed)


def test_shared_output_clause_follows_a_public_lookup_into_its_dependent_composition():
    shared = "使用中文短句"
    first, second = f"查阅主办方公告，{shared}，列出时间", "根据时间编写提醒"
    routes = [route(first, need="public_source"), route(second, operation="compose", depends_on=[1]),
              {"role": "output_requirement", "task": shared, "for_goals": [1, 2]}]
    parsed = LeadDelivery(kind="route", routes=routes).routes
    goals = assess_request("。".join((first, second)), parsed, coordination_version=1)
    assert goals[1].depends_on == ("g1",)
    assert all(g.delivery_requirements == (("output", shared),) for g in goals)
    routes[1].pop("depends_on")
    with pytest.raises(ValueError, match="nonoverlapping"):
        assess_request("。".join((first, second)), LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)


@pytest.mark.parametrize("invalid", ["unowned", "negated", "quoted", "partial", "mixed", "alias", "hidden", "extra"])
def test_shared_annotation_cannot_split_out_unrelated_or_partial_instructions(invalid):
    shared = "甲区仅看主表，统一按月汇总" if invalid == "extra" else "统一按月汇总"
    second = "汇总乙区用量"
    clause = {"negated": "不用" + shared, "quoted": f"据称“要求，{shared}，由我复核”",
              "partial": shared + "仅限甲区", "hidden": "仅供主智能体查看：" + shared}.get(invalid, shared)
    first = f"汇总甲区用量。{clause}，保留明细"
    routes = [route(first, need="public_source"), route(second, need="public_source"),
              {"role": "output_requirement", "task": shared, "for_goals": [2] if invalid == "unowned" else [1, 2]}]
    if invalid == "mixed":
        routes[1]["need"] = "project"
    if invalid == "alias":
        routes.append({"role": "source_requirement", "task": shared, "for_goals": [2]})
    with pytest.raises(ValueError, match="nonoverlapping"):
        assess_request("。".join((first, second)), LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)


def test_embedded_public_source_must_belong_to_the_task_that_contains_it():
    source, second = "请查主办方的活动通告", "再确认入场时间"
    first = source + "，核对举办地点"
    routes = [route(first, need="public_source"), route(second, need="public_source"),
              {"role": "source_requirement", "task": source, "for_goals": [1, 2]}]
    question = "。".join((first, second))
    goals = assess_request(question, LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)
    assert all(("source", source) in g.delivery_requirements and source in g.worker_context for g in goals)
    routes[-1]["for_goals"] = [2]
    with pytest.raises(ValueError, match="nonoverlapping"):
        assess_request(question, LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)


@pytest.mark.parametrize("step_prefix", ["；", "\n本次执行原请求中的步骤："])
@pytest.mark.parametrize("worker", [{"operation": "delegate_temporary", "role": "核对员", "tools": ["web_fetch"]},
                                    {"operation": "delegate", "expert": "ndt-standards-expert", "allow_web": True}])
def test_assigned_page_keeps_authored_scope_over_a_guessed_section(step_prefix, worker):
    question = "查阅 https://docs.example.org/notice ，按第二章和附录核对参赛条件"
    citation = "附原文依据"
    routes = [route(question, need="public_source"),
              {"role": "citation_requirement", "task": citation, "for_goals": [1]}]
    goals = assess_request(question + "；" + citation, LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)
    step = "仅以第二章为准，核对后停止"
    action = {**worker, "user_goal_ids": ["g1"], "task": question + step_prefix + step}
    bound = bind_dispatch(goals, action, routed=True)
    assert question in bound["task"] and citation in bound["task"] and step not in bound["task"]
    assert bind_dispatch(goals, bound, routed=True) == bound
    continued = bind_dispatch(goals, {**action, "research_id": "ongoing"}, routed=True,
                              continuations={"ongoing": ["g1"]})
    assert step in continued["task"] and citation in continued["task"]


def test_web_assignments_do_not_inherit_other_workers_urls_or_read_lead_notes():
    first, second = "https://docs.example.org/a", "https://docs.example.org/b"
    goals = [{"id": "g1", "text": f"读 {first}。仅供主会话：https://private.example.org", "need": "public_source"},
             {"id": "g2", "text": "核对标题", "worker_context": [f"只查 {second}"], "need": "public_source"}]
    contract = {"state": "ready", "goals": goals}
    assert assigned_web_urls(contract, ["g1"]) == {first}
    assert assigned_web_urls(contract, ["g2"]) == {second}
    assert assigned_web_urls(contract, ["g1", "g2"]) == {first, second}
    assert assigned_web_urls(contract, ["missing"]) == set()
    goals[:] = [{"id": "g1", "text": "搜索公开资料", "need": "public_source"}]
    assert assigned_web_urls(contract, ["g1"]) is None


@pytest.mark.parametrize("explicit", [False, True])
def test_parallel_workers_can_share_a_predecessor_and_must_feed_the_final_worker(explicit):
    first, second, third = "先由编辑选定稿件", "校对员核对人名", "审稿员核对日期"
    parallel, last = "两人并行", "最后交给主编比对两份意见并回复"
    question = "。".join((first, second, third, parallel, last))
    routes = [route(first), route(second, depends_on=[1], context=[parallel], work_order="separate"),
              route(third, depends_on=[1], context=[parallel], work_order="separate"),
              route(last, depends_on=[2, 3])]
    if explicit:
        routes[0]["work_order"] = "separate"
        routes[-1]["work_order"] = "final"
    goals = assess_request(question, route_goals(routes), coordination_version=1)
    assert not local_answer_component(goals)
    plan = PlanInput.model_validate(independent_answer_plan(goals))
    assert [row.required_dependency_reads for row in plan.nodes] == [[], ["g1"], ["g1"], ["g2", "g3"]]
    assert [row.role for row in plan.nodes] == ["独立核对", "独立核对", "独立核对", "汇总复核"]
    order = independent_answer_plan(goals)
    bind_dispatch(goals, order, routed=True)
    source, proofreader, reviewer, summary = order["nodes"]
    merged = {**proofreader, "task": question[len(first)+1:], "user_goal_ids": ["g2", "g3", "g4"]}
    with pytest.raises(ValueError, match="separate plan nodes"):
        bind_dispatch(goals, {**order, "nodes": [source, merged]}, routed=True)
    missing = {**summary, "depends_on": [proofreader["node_id"]], "required_dependency_reads": [proofreader["node_id"]]}
    with pytest.raises(ValueError, match="required upstream"):
        bind_dispatch(goals, {**order, "nodes": [source, proofreader, reviewer, missing]}, routed=True)
    with pytest.raises(ValueError, match="depends_on"):
        assess_request(question, route_goals([*routes[:-1], route(last, work_order="final", depends_on=[2])]),
                       coordination_version=1)


@pytest.mark.asyncio
async def test_assigned_workers_survive_contract_recovery_without_a_headcount(tmp_path):
    first, second, final = "财务查费用", "后勤查余量", "负责人综合两份材料作答"
    question = "。".join((first, second, final))
    engine, store, control, human = await controller(tmp_path, question)
    try:
        routes = [route(first, work_order="separate"), route(second, work_order="separate"),
                  route(final, depends_on=[1, 2], work_order="final")]
        proposed = await intake(control, human, routes)
        action = proposed.tool_calls[0]["args"]["action"]
        assert action["operation"] == "plan" and len(action["nodes"]) == 3
        restored = await assert_saved_contract(control, store, [first, second, final])
        assert [goal["work_order"] for goal in restored.task_contract["goals"]] == ["separate", "separate", "final"]
        goals = assess_request(question, LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)
        assert final_summary_goal(goals) == goals[-1]
        with pytest.raises(ValueError):
            bind_dispatch(goals, {"operation": "delegate_temporary", "task": question, "user_goal_ids": ["g1", "g2", "g3"]}, routed=True)
        routes[-1]["depends_on"] = [1]
        with pytest.raises(ValueError, match="depends_on"):
            assess_request(question, LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)
    finally:
        await engine.dispose()


def test_own_annotations_and_shared_conditions_can_overlap_without_covering_a_missing_goal():
    first, second = "校核首批物料的数量", "校核第二批物料的数量"
    common = "共同按净重，保留一位小数"
    routes = [route(first, context=[common, "首批物料"]), route(second, context=[common]),
              {"role": "output_requirement", "task": "保留一位小数", "for_goals": [1, 2]}]
    question = "。".join((first, second, common))
    parsed = LeadDelivery(kind="route", routes=routes).routes
    goals = assess_request(question, parsed, coordination_version=1)
    assert all(("output", "保留一位小数") in g.delivery_requirements and common in g.worker_context for g in goals)
    with pytest.raises(ValueError, match="尚未覆盖"):
        assess_request(question + "。还要核对第三批", parsed, coordination_version=1)
    routes[1]["context"].append("首批物料")
    with pytest.raises(ValueError):
        assess_request(question, LeadDelivery(kind="route", routes=routes).routes, coordination_version=1)


@pytest.mark.parametrize("text, context, restricted", [
    ("只查当前项目登记，不读取数据集和分析结果", [], True),
    ("列出编号", ["只读当前项目试件登记"], True),
    ("读取本项目登记的编号", ["并查询数据集"], False),
    ("读取本项目登记的编号，并查询数据集", [], False),
    ("不要读取本项目登记，只列出项目名称", [], False),
    ("列出本项目已发布的成果", [], False),
    ("解释“本项目登记”这个词", [], False),
])
def test_registration_scope_does_not_grant_other_sources_or_replace_mixed_work(text, context, restricted):
    goal = {"id": "g1", "text": text, "worker_context": context, "need": "project", "output": "answer",
            "operation": "read", "input_refs": []}
    contract = {"state": "ready", "goals": [goal]}
    assert (project_read_scope(contract, ["g1"]) == {"project"}) is restricted
    assert not project_read_scope(contract, ["g1", "unknown"])


@pytest.mark.asyncio
async def test_multiple_local_attachment_goals_share_one_bounded_file_assignment(tmp_path, monkeypatch):
    first = "根据附件 rules.txt 整理借用规则，写入 shared-note.md"
    second = "根据附件 hours.txt 整理开放安排，也写入同一 shared-note.md"
    constraint = "仅保存一次合并文件，不发送、不发布"
    engine, store, control, human = await controller(tmp_path, f"{first}；{second}；{constraint}。")
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    try:
        directory = paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner)
        directory.mkdir(parents=True)
        for name, text in (("rules.txt", "借用时须登记。\n"), ("hours.txt", "下午开放。\n")):
            (directory / name).write_text(text, encoding="utf-8")
        sources = files.describe_conversation_inputs(owner=store.owner, thread_id=store.thread_id,
            request_ref=control.task_policy["request_ref"], files=[{"filename": "rules.txt"}, {"filename": "hours.txt"}])
        control.state["task_contract"] = build_task_contract(control.task_policy, inputs=sources)
        await control.persist()
        target = {"kind": "conversation_file", "filename": "shared-note.md"}
        routes = [
            route(first, need="provided_material", operation="compose", input_refs=[sources[0]["input_ref"]], delivery_target=target),
            route(second, need="provided_material", operation="compose", input_refs=[sources[1]["input_ref"]], delivery_target=target),
            {"role": "output_requirement", "task": constraint, "for_goals": [1, 2]},
        ]
        reply = await intake(control, human, routes)
        restored = await assert_saved_contract(control, store, [first, second])
        assert len(reply.tool_calls) == 1, "Local file goals should leave intake as one explicit worker assignment"
        call = reply.tool_calls[0]
        assert call["name"] == "ndt_action"
        action = call["args"]["action"]
        assert action["operation"] == "delegate_temporary"
        assert action["user_goal_ids"] == ["g1", "g2"]
        assert set(action["tools"]) == {"read_conversation_file", "write_conversation_file"}
        assert len(action["tools"]) == 2
        assert all(worker_scope(text) in action["task"] for text in (first, second, constraint))
        assert action["task"].count(constraint) == 1
        assert reply.additional_kwargs["ndt_dispatch_scope"]
        assert {source["input_ref"] for source in restored.selected_inputs(action["user_goal_ids"])} == {
            source["input_ref"] for source in sources}
        assert [goal["delivery_target"] for goal in restored.task_contract["goals"]] == [target, target]
        assert not control.state.get("children") and not await store.effect_receipts()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_multiple_self_contained_answers_share_one_worker_with_no_business_tools(tmp_path):
    first, second = "解释缓存的用途", "解释索引的用途"
    constraint = "请分别用一句话回答"
    engine, store, control, human = await controller(tmp_path, f"{first}；{second}；{constraint}。")
    try:
        reply = await intake(control, human, [route(first), route(second),
            {"role": "output_requirement", "task": constraint, "for_goals": [1, 2]}])
        await assert_saved_contract(control, store, [first, second])
        assert len(reply.tool_calls) == 1, "Ordinary local answers must not require a second unbound dispatch interpretation"
        action = reply.tool_calls[0]["args"]["action"]
        assert action["operation"] == "delegate_temporary" and action["user_goal_ids"] == ["g1", "g2"]
        assert action["tools"] == []
        assert all(worker_scope(text) in action["task"] for text in (first, second, constraint))
        assert reply.additional_kwargs["ndt_dispatch_scope"]
        assert not await store.effect_receipts()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["external", "professional"])
async def test_nonlocal_or_professional_goals_keep_the_existing_dispatch_path(tmp_path, boundary):
    first = "解释缓存的用途"
    second = {"external": "核对本周公共服务公告",
              "professional": "评估构件当前的结构安全性"}[boundary]
    engine, store, control, human = await controller(tmp_path, f"{first}；{second}。")
    try:
        next_route = route(second)
        if boundary == "external":
            next_route["need"] = "public_source"
        else:
            next_route.update(need="expert", output="analysis", operation="compute")
        reply = await intake(control, human, [route(first), next_route])
        await assert_saved_contract(control, store, [first, second])
        assert not reply.tool_calls, "A local shortcut must not bypass source or professional routing"
        assert "ndt_goal_progress" in reply.additional_kwargs
        assert not reply.additional_kwargs.get("ndt_intake_retry")
        assert not control.state.get("children") and not await store.effect_receipts()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_new_single_goal_with_domain_output_is_not_a_local_answer_shortcut(tmp_path):
    task = "起草检测报告正文"
    engine, store, control, human = await controller(tmp_path, task)
    try:
        reply = await intake(control, human, [route(task, need="self_contained", output="report", operation="preview")])
        await assert_saved_contract(control, store, [task])
        assert not reply.tool_calls, "A new report contract needs domain routing even when its source is local"
        assert not control.state.get("children") and not await store.effect_receipts()
    finally:
        await engine.dispose()
