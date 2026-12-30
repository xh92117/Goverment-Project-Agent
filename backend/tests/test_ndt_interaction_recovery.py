import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_ndt_auto_delegation import declaration, record_handoffs, request
from test_ndt_orchestration import config
from test_ndt_orchestrator_graph import build
from test_ndt_web_switch import public_tools

from app.ndt.agent import (
    FormalDraftDelegationMiddleware,
    _bind_plan_resume_inputs,
    _completed_read_only_plan_answer,
    _plan_clarification_reply,
)
from app.ndt.delivery_goals import CurrentRouteGoal, assess_request
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.handoff import knowledge_search_stop, record_knowledge_result
from app.ndt.research import ResearchRun
from app.ndt.tools import NdtTools, PlanInput
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE, LeadWebAccess, research_question
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.execution_trace import ExecutionTrace
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge
from deerflow.tools.builtins import ask_clarification_tool


@pytest.mark.parametrize("independent_review", [False, True])
def test_plan_question_stamps_actual_user_reply_and_retries_only_bound_node(independent_review):
    task, plan_id = "核对检测资料并汇总成果", "a" * 32
    question = {"field": "site", "question": "请提供检测地点。", "kind": "user_input"}
    node = {"node_id": "inspect", "state": "blocked", "execution_task": task,
            "handoff": {"missing_inputs": [question], "resolved_inputs": []}}
    rows = [node]
    definitions = [{"node_id": "inspect", "user_goal_ids": ["g1"], "task": task}]
    if independent_review:
        rows.append({"node_id": "independent", "state": "review_required", "answer_sha256": "0" * 64})
        definitions.append({"node_id": "independent", "user_goal_ids": ["g1"], "task": "核对独立登记"})
    plan_store = SimpleNamespace(read=AsyncMock(return_value=SimpleNamespace(plan_id=plan_id, revision=3, results=[node], coordination_contract=None)))
    action = {"operation": "plan", "nodes": definitions}
    call = {"name": "ndt_action", "id": "start", "args": {"action": action}}
    user = HumanMessage(content=task, id="request")
    history = [user, AIMessage(content="", tool_calls=[call], additional_kwargs={
        "ndt_dispatch_scope": canonical_json_hash([user.id, [("g1", task)]])}),
        ToolMessage(name="ndt_action", tool_call_id="start", content=json.dumps({"state": "blocked", "data": {
            "plan_id": plan_id, "revision": 3, "status": "review_required" if independent_review else "blocked",
            "nodes": rows, "resumable_nodes": [row["node_id"] for row in rows]}}))]
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="")]))
    middleware = FormalDraftDelegationMiddleware(plan_store=plan_store)
    tools = [*request(history).tools, ask_clarification_tool]

    async def exercise():
        await record_handoffs(middleware, history)
        ask = (await middleware.awrap_model_call(request(history, tools=tools), handler)).result[-1]
        assert ask.tool_calls[0]["args"]["question"] == question["question"]
        question_id = ask.tool_calls[0]["id"]
        tool_id = f"clarification:{question_id}"
        messages = [*history, ask, ToolMessage(name="ask_clarification", tool_call_id=question_id, id=tool_id,
                    content=question["question"]), AIMessage(name="ask_clarification", id=f"{tool_id}:assistant",
                    content=question["question"]), HumanMessage(id="reply", content="三号试验区")]
        resumed = (await middleware.awrap_model_call(request(messages, tools=tools), handler)).result[-1]
        call_action = resumed.tool_calls[0]["args"]["action"]
        assert call_action["expected_revision"] == 3 and call_action["retry_nodes"] == ["inspect"]
        assert call_action["resume_inputs"] == [
            {"node_id": "inspect", "field": "site", "value": "三号试验区", "source_message_id": "reply"}
        ]
        actual = _plan_clarification_reply(messages, len(messages) - 1)
        with pytest.raises(ValueError, match="authenticated field"):
            _bind_plan_resume_inputs({**call_action, "resume_inputs": [{"node_id": "other", "field": "site", "value": "三号试验区"}]}, actual)
        # A model-supplied message ID cannot replace the real reply ID.
        proposed = {**call_action, "resume_inputs": [{**call_action["resume_inputs"][0], "source_message_id": "fabricated"}]}
        assert _bind_plan_resume_inputs(proposed, actual)["resume_inputs"] == call_action["resume_inputs"]
        second = {"field": "operator", "question": "请提供核对人。", "kind": "user_input"}
        sibling = {"node_id": "review", "state": "blocked", "handoff": {"missing_inputs": [second]}}
        pending = [*messages, resumed, ToolMessage(name="ndt_action", tool_call_id=resumed.tool_calls[0]["id"],
            content=json.dumps({"state": "blocked", "data": {"plan_id": plan_id, "revision": 4, "status": "blocked",
                "nodes": [{**node, "state": "completed"}, sibling], "resumed_nodes": ["inspect"]}}))]
        await record_handoffs(middleware, pending)
        ask_next = (await middleware.awrap_model_call(request(pending, tools=tools), handler)).result[-1]
        assert ask_next.tool_calls[0]["args"]["question"] == second["question"]
        assert ask_next.additional_kwargs["ndt_plan_clarification"]["node_id"] == "review"

        text = "检测地点核对完成。项目状态为草稿，项目登记版本 1。"
        body_hash = hashlib.sha256(text.encode()).hexdigest()
        receipt = {"schema_version": "ndt-delegation-receipt-v1", "expert": "temporary",
                   "tool_results": {"by_name": {"stage_progress": 1}}, "actions": []}
        completed = {**node, "state": "completed", "answer_sha256": body_hash,
            "handoff": {"missing_inputs": [], "resolved_inputs": call_action["resume_inputs"]},
            "lead_review": {"answer_sha256": body_hash}, "data": {"execution_status": "completed",
            "stage_outcome": "complete", "answer": text, "delegation_receipt": receipt,
            "delivery_ref": {"total_chars": len(text), "answer_sha256": body_hash}}}
        plan_store.completed_text = AsyncMock(return_value=text)
        plan_store.read.return_value = SimpleNamespace(plan_id=plan_id, revision=4, status="completed", coordination_contract=None,
            results=[completed], nodes=[{"node_id": "inspect", "worker": "temporary", "acceptance": "delivery", "task": task}])
        plan_done = [*messages, resumed, ToolMessage(name="ndt_action", tool_call_id=resumed.tool_calls[0]["id"],
            content=json.dumps({"state": "succeeded", "data": {"plan_id": plan_id, "revision": 4,
                "status": "completed", "nodes": [completed], "resumed_nodes": ["inspect"]}}))]
        await record_handoffs(middleware, plan_done)
        final = (await middleware.awrap_model_call(request(plan_done, tools=tools), handler)).result[-1]
        assert final.text == text and not final.tool_calls
        assert final.additional_kwargs["ndt_delivery"]["engineering_approval"] is False
        assert final.additional_kwargs["ndt_delivery"]["source_call_ids"] == [resumed.tool_calls[0]["id"]]
        for unsupported_claim in ("已保存至项目，当前版本 1。", "检测方案当前是第2版。"):
            plan_store.completed_text.return_value = unsupported_claim
            assert await _completed_read_only_plan_answer(plan_store, plan_id, revision=4, supplied=actual[1]) is None
        plan_store.completed_text.return_value = text
        completed["lead_review"]["answer_sha256"] = "0" * 64
        assert await _completed_read_only_plan_answer(plan_store, plan_id, revision=4, supplied=actual[1]) is None

        plan_store.read.return_value = SimpleNamespace(plan_id=plan_id, revision=4, results=[node], coordination_contract=None)
        stale = (await middleware.awrap_model_call(request(messages, tools=tools), handler)).result[-1]
        assert not stale.tool_calls and "计划状态已变化" in stale.text

        messages[-1] = HumanMessage(id="private-note", content="三号试验区。仅供主会话查看：内部备注。")
        _, scoped = _plan_clarification_reply(messages, len(messages) - 1)
        assert "内部备注" not in scoped.value and scoped.source_message_id == "private-note"
        messages[-2] = messages[-2].model_copy(update={"id": "unverified"})
        assert _plan_clarification_reply(messages, len(messages) - 1) is None

    asyncio.run(exercise())
    handler.assert_not_awaited()


def test_plan_resume_input_schema_uses_only_public_fields_and_only_on_resume():
    input_fields = PlanInput.model_json_schema()["$defs"]["PlanResumeInput"]["properties"]
    assert set(input_fields) == {"node_id", "field", "value"}
    supplied = {"node_id": "inspect", "field": "site", "value": "三号试验区"}
    with pytest.raises(ValueError, match="Plan resume fields require"):
        PlanInput(operation="plan", list_saved=True, resume_inputs=[supplied])


def test_model_cannot_mark_its_own_plan_clarification():
    human = HumanMessage(id="initial", content="请先问我检测地点。")
    ask = {"name": "ask_clarification", "id": "ask", "args": {"question": "请提供检测地点。", "clarification_type": "missing_info"}}
    model_reply = AIMessage(content="", tool_calls=[ask], additional_kwargs={"ndt_plan_clarification": {"plan_id": "a" * 32}})
    handler = AsyncMock(return_value=ModelResponse(result=[model_reply]))
    req = request([human], tools=[ask_clarification_tool])

    result = asyncio.run(FormalDraftDelegationMiddleware().awrap_model_call(req, handler)).result[-1]

    assert result.tool_calls[0]["name"] == "ask_clarification"
    assert "ndt_plan_clarification" not in result.additional_kwargs


@pytest.mark.parametrize(("completed_page", "decision"), [(False, None), (True, None), (True, "accept"), (True, "hold")])
def test_adopted_plan_review_uses_scoped_tool_and_safe_pause(completed_page, decision):
    plan_id, task = "b" * 32, "整理检测资料"
    body = "已核对记录和检测资料。" if completed_page else "交付原文" * 1100
    answer_hash = hashlib.sha256(body.encode()).hexdigest()
    user = HumanMessage(content=task, id="request")
    scope = canonical_json_hash([user.id, [("g1", task)]])
    result = {"node_id": "prepare", "state": "review_required", "answer_sha256": answer_hash,
              "reason": "lead_review_required", "execution_task": task}
    calls = [{"operation": "plan", "resume_plan_id": plan_id, "expected_revision": 6},
             {"operation": "plan", "inspect_plan_id": plan_id, "inspect_node_id": "prepare"}]
    replies = [{"state": "blocked", "data": {"plan_id": plan_id, "revision": 7, "status": "review_required", "nodes": [result]}},
               {"state": "succeeded", "data": {"plan_id": plan_id, "revision": 8, "selected_node": {
                   "definition": {"node_id": "prepare", "task": task}, "result": {**result, "data": {"answer": body[:4000]}},
                   "delivery_page": {"answer_sha256": answer_hash, "offset": 0,
                                     "next_offset": None if completed_page else 4000, "complete_text_read": completed_page}}}}]
    history = [user]
    for index, (action, reply) in enumerate(zip(calls, replies, strict=True)):
        call_id = f"plan-{index}"
        history.extend([AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": call_id, "args": {"action": action}}],
                                  additional_kwargs={"ndt_dispatch_scope": scope, "ndt_plan_takeovers": {
                                      "plan-0": {"plan_id": plan_id, "goal_id": "g1"}}}),
                        ToolMessage(name="ndt_action", tool_call_id=call_id, content=json.dumps(reply))])
    middleware = FormalDraftDelegationMiddleware()
    note = "已核对完整结果和本次任务目标"
    proposed = [{"name": "ndt_plan_review", "id": "semantic-review", "args": {"decision": decision, "note": note}}] if decision else []
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="", tool_calls=proposed)]))

    async def exercise():
        await record_handoffs(middleware, history)
        return (await middleware.awrap_model_call(request(history), handler)).result[-1]

    reply = asyncio.run(exercise())
    if not completed_page:
        # Page continuation is entirely server-bound. A provider must never
        # get the chance to replace the node, revision, offset or digest.
        handler.assert_not_awaited()
        assert [call["name"] for call in reply.tool_calls] == ["ndt_action"]
        assert reply.tool_calls[0]["args"]["action"] == {"operation": "plan", "inspect_plan_id": plan_id,
            "inspect_node_id": "prepare", "expected_revision": 8, "inspect_offset": 4000, "inspect_answer_sha256": answer_hash}
        assert not reply.text
        return
    reviewed_request = handler.call_args.args[0]
    tool_name = "ndt_plan_review"
    assert reviewed_request.tool_choice == tool_name
    assert [tool.name for tool in reviewed_request.tools] == [tool_name]
    review_prompt = next(message for message in reviewed_request.messages if message.name == "plan_review_scope")
    review, = json.loads(review_prompt.text.rpartition("\n")[2])
    assert review["plan_id"] == plan_id and review["revision"] == 8
    assert review["nodes"]["prepare"] == {"node_id": "prepare", "reason": "lead_review_required",
        "answer_sha256": answer_hash, "next_offset": None, "complete_text_read": True, "task": task}
    semantic_prompt = next(message for message in reviewed_request.messages if message.name == "plan_semantic_review")
    assert json.loads(semantic_prompt.text.rpartition("\n")[2]) == {"task": task, "delivery": body}
    if decision == "accept":
        assert reply.tool_calls[0]["args"]["action"] == {"operation": "plan", "resume_plan_id": plan_id, "expected_revision": 8,
            "reviewed_nodes": [{"node_id": "prepare", "answer_sha256": answer_hash, "note": note}]}
        assert reply.additional_kwargs["ndt_plan_takeovers"]["semantic-review"]["plan_id"] == plan_id
    else:
        assert not reply.tool_calls
        assert reply.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "gap"
        assert reply.additional_kwargs["ndt_plan_review_pending"] == plan_id
        assert plan_id in reply.text and "复核" in reply.text



def test_explicit_reply_to_plan_pause_establishes_scope_from_fresh_inspect():
    plan_id, answer_hash = "b" * 32, "a" * 64
    paused = AIMessage(content="当前节点仍需复核。", additional_kwargs={"ndt_plan_review_pending": plan_id})
    user = HumanMessage(content=f"请继续计划 {plan_id}。", id="continue")
    row = {"node_id": "prepare", "state": "review_required", "reason": "lead_review_required", "answer_sha256": answer_hash}
    plan_store = SimpleNamespace(read=AsyncMock(return_value=SimpleNamespace(status="review_required", revision=8, results=[row])))
    middleware = FormalDraftDelegationMiddleware(plan_store=plan_store, project_intake=True)
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="")]))

    async def exercise():
        history = [paused, user]
        response = (await middleware.awrap_model_call(request(history), handler)).result[-1]
        call = response.tool_calls[0]
        assert call["args"]["action"] == {"operation": "plan", "inspect_plan_id": plan_id, "expected_revision": 8}
        handler.assert_not_awaited()
        history.extend([response, ToolMessage(name="ndt_action", tool_call_id=call["id"], content=json.dumps({"state": "succeeded",
            "data": {"plan_id": plan_id, "status": "review_required", "revision": 8, "nodes": [row]}}))])
        await record_handoffs(middleware, history)
        response = (await middleware.awrap_model_call(request(history), handler)).result[-1]
        assert response.tool_calls[0]["args"]["action"] == {"operation": "plan", "inspect_plan_id": plan_id,
            "inspect_node_id": "prepare", "inspect_answer_sha256": answer_hash, "inspect_offset": 0, "expected_revision": 8}

    asyncio.run(exercise())


def test_routing_keeps_an_independent_purpose_with_the_result():
    purpose = "为了整理下周的交接资料"
    task = "请核对项目中已保存的成果版本。"
    route = CurrentRouteGoal(role="outcome", task=task, need="project", output="answer", operation="read",
                             context=[purpose], outcome_basis="需要核实当前项目成果的已保存版本")
    goal, = assess_request(f"{purpose}，{task}", [route])
    assert goal.text == task and goal.context == (purpose,)


def test_answered_clarification_binds_reply_and_retains_unanswered_prerequisites():
    lookup = "核对当前项目中已归档的检测方案版本。"
    first = "我尚未告诉你方案名称。请先问我方案名称，等我回复后再核对。"
    second = "先问我版次，等我回答后再查。"
    limit = "禁止修改项目资料。"
    original = lookup + first + second + limit
    route = CurrentRouteGoal(role="outcome", task=lookup, context=[first, second, limit], clarification_inputs=[1],
        need="project", output="answer", operation="read", outcome_basis="核对已归档方案版本")
    goal, = assess_request(original, [route], supplements=["甲方案"], clarification_prompts=["请提供该方案名称。"])
    assert goal.clarification_inputs == (1,) and second in goal.worker_context and limit in goal.worker_context
    with pytest.raises(ValueError, match="answered field"):
        assess_request(original, [route])


def test_answered_single_field_clarification_retains_followup_action():
    original = "我还没告诉你楼层。请先只问我楼层，等我回复后再写申请。不要保存。"
    route = CurrentRouteGoal(role="outcome", task=original, need="self_contained", output="answer", operation="compose",
        outcome_basis="写申请", clarification_inputs=[1])
    goal, = assess_request(original, [route], supplements=["三楼"], clarification_prompts=["请告诉我楼层。"])
    assert goal.text == original and goal.clarification_inputs == (1,)
    quoted = f"逐字抄写这段说明：「注意。{original}」"
    copied, = assess_request(quoted, [route.model_copy(update={"task": quoted, "clarification_inputs": []})])
    assert copied.text == quoted and not copied.clarification_inputs


def test_missing_clarified_plan_title_is_checked_in_the_current_project():
    goal = "核对当前项目的已归档方案版本。"
    method = "不要修改成果。"
    question = "请提供方案名称。"
    user = HumanMessage(content=goal + "先问我方案名称，等我回答后再查。" + method, id="original")
    ask = AIMessage(content="", tool_calls=[{"name": "route_request", "id": "ask", "args": {
        "mode": "clarify", "question": question, "clarification_field": "plan_title"}}])
    _, graph = build([ask], [], project=True)
    history = asyncio.run(graph.ainvoke({"messages": [user]}))["messages"]
    assert history[-3].tool_calls[0]["args"]["question"] == question
    history.append(HumanMessage(content="方案名称为《月度核验方案》。", id="reply"))
    handler = AsyncMock()
    heads = AsyncMock(return_value=[SimpleNamespace(deliverable_type="report", title="月度核验方案"),
                                    SimpleNamespace(deliverable_type="plan", title="其他检测方案")])
    operations = object.__new__(NdtTools)
    operations.project_id = "active-project"
    operations.authorize = AsyncMock()
    operations.preview_only = False
    operations.datasets = SimpleNamespace(projects=SimpleNamespace(list_deliverable_heads=heads))
    middleware = FormalDraftDelegationMiddleware(operations=operations, project_intake=True)

    result = asyncio.run(middleware.awrap_model_call(request(history), handler)).result[-1]

    operations.authorize.assert_awaited_once()
    heads.assert_awaited_once_with("active-project")
    handler.assert_not_awaited()
    assert "未找到标题为「月度核验方案」" in result.text
    assert len(result.additional_kwargs["ndt_delivery"]["goals"]) == 1
    assert result.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "gap"

    heads.return_value.append(SimpleNamespace(deliverable_type="plan", title="月度核验方案"))
    handler.return_value = ModelResponse(result=[AIMessage(content="")])
    result = asyncio.run(middleware.awrap_model_call(request(history), handler)).result[-1]
    handler.assert_awaited_once()
    assert "未找到" not in result.text


def test_switch_acknowledgements_keep_original_goal_and_routing():
    messages = [HumanMessage(content='检索 DL/T 5901-2025'), AIMessage(content='请开启联网搜索', additional_kwargs={'web_search_disabled': True}),
                HumanMessage(content='已开启'), HumanMessage(content='继续')]
    assert research_question(messages) == '检索 DL/T 5901-2025'
    lead, graph = build([AIMessage(content="no source")], [], mode="plan", web_search_enabled=True)
    final = asyncio.run(graph.ainvoke({"messages": messages}))["messages"][-1]
    assert lead.bindings == [["route_request"]]
    prompt = lead.captured[0][-1]
    assert prompt.name == "goal_intake" and prompt.text.endswith("检索 DL/T 5901-2025")
    assert final.additional_kwargs["ndt_delivery_failed"] and "no source" not in final.text
    messages.append(HumanMessage(content='现在生成方案'))
    assert research_question(messages) == '现在生成方案'


def test_document_navigation_does_not_delegate_or_bypass_engineering():
    help_route = AIMessage(content="", tool_calls=[{"name": "route_request", "id": "help",
        "args": {"mode": "document_help"}}])
    seen = []
    lead, graph = build([help_route, AIMessage(content="未经核实合格")], seen, mode="plan")
    messages = [AIMessage(content=':::ndt-document{kind="plan"}\n# 方案\n待补充\n:::'),
                HumanMessage(content="查看正文在哪？")]
    answer = asyncio.run(graph.ainvoke({"messages": messages}))["messages"][-1]
    assert "回答末尾" in answer.text and answer.additional_kwargs["ndt_ui_help"]
    assert not seen and lead.bindings == [["route_request"]]
    messages[-1] = HumanMessage(content="查看正文在哪？另外判断电杆是否合格")
    answer = asyncio.run(graph.ainvoke({"messages": messages}))["messages"][-1]
    assert '未经核实合格' not in answer.text
    assert answer.additional_kwargs['delegation_delivery_gated']


def test_web_disabled_notice_does_not_erase_valid_gap_delivery():
    messages = [HumanMessage(content='检索目标标准'), AIMessage(content='', tool_calls=[{
        'name': 'ndt_action', 'id': 'delegate', 'args': {'action': {'operation': 'delegate', 'task': '检索目标标准'}}}]),
        ToolMessage(name='ndt_action', tool_call_id='delegate', content=json.dumps({'state': 'succeeded', 'data': {
            'execution_status': 'completed', 'answer': '本地未命中', 'delegation_receipt': {
                'schema_version': 'ndt-delegation-receipt-v1', 'verification': {'status': 'tool_verified'},
                'actions': [{'operation': 'search_public_standards', 'state': 'succeeded'}]}}}))]
    text = '本地未命中目标标准，不能认定标准不存在。需要查询公开来源时请开启联网搜索。'
    handler = AsyncMock(return_value=ModelResponse(result=[declaration('professional', text, 'delegate')]))
    async def evaluate():
        middleware = FormalDraftDelegationMiddleware(mode='plan')
        await record_handoffs(middleware, messages)
        return await middleware.awrap_model_call(request(messages), handler)

    result = asyncio.run(evaluate())
    assert "条款" in result.result[-1].text and "原文" in result.result[-1].text
    assert result.result[-1].text != WEB_SEARCH_DISABLED_NOTICE


def test_invalid_web_quotes_get_one_correction_and_preserve_gap():
    async def exercise():
        access = LeadWebAccess(public_tools(), ResearchRun(config().subagents.research), owner='u', thread_id='t', project_id='p')
        access.question = '检索目标标准'
        batch = access._ensure_batch()
        source = batch.source('https://example.com/standard', '发布单位： 国家能源局，其他未核实内容')
        tool = next(t for t in access.tools if t.name == 'research_progress')
        bad = {'outcome': 'blocked', 'summary': '暂未完成核验', 'claims': [
            {'goal_id': 'g1', 'evidence_id': source, 'quote': '发布单位： 国家能源局'}]}
        first = json.loads(await tool.ainvoke(bad))
        assert first['retry_allowed'] is True and first['issues'][0]['field'] == 'claims.0.quote'
        saved = batch.export_state()
        assert saved['progress_failures'] == 1
        second = json.loads(await tool.ainvoke(bad))
        assert second['retry_allowed'] is False
        assert batch.report['outcome'] == 'blocked' and batch.report['claims'] == []
        assert batch.report['gaps'] == ['检索目标标准']
        batch.close()
    asyncio.run(exercise())


def test_rejected_evidence_does_not_turn_into_verified_report():
    async def exercise():
        run = ResearchRun(config().subagents.research)
        batch = run.begin(research_id=None, binding=('u','t','p','worker','research'), goals=('目标',), assignment='目标', limits={'web_search': 1})
        tool = batch.progress_tool()
        for _ in range(2):
            answer = await tool.ainvoke({'outcome': 'complete', 'summary': '无证据的完成声明', 'claims': []})
        assert answer['retry_allowed'] is False
        assert batch.report['outcome'] == 'blocked'
        assert not batch.task.review
        batch.close()
    asyncio.run(exercise())


def test_empty_searches_stop_duplicates_without_blocking_new_questions_or_strategy():
    info = {}
    def call(i, query, scope='public', standard='DL/T 5901-2025'):
        return {'id': str(i), 'name': f'search_{scope}_knowledge', 'args': {'search_request': {'query': query, 'standard_number': standard}}}
    for i, query in enumerate(['标准编号', '标准全称']):
        c = call(i, query)
        assert knowledge_search_stop(info, c) is None
        record_knowledge_result(info, c, ToolMessage(content='{"results": []}', tool_call_id=str(i)))
    assert knowledge_search_stop(info, call(3, '另一必答要点')) is None
    assert knowledge_search_stop(info, call(4, '标准编号'))
    different_strategy = call(7, '标准编号')
    different_strategy['args']['search_request']['strategy'] = 'hybrid'
    assert knowledge_search_stop(info, different_strategy) is None
    record_knowledge_result(info, different_strategy, ToolMessage(content='{"results": []}', tool_call_id='7'))
    assert knowledge_search_stop(info, different_strategy)
    assert knowledge_search_stop(info, call(5, '标准编号', scope='private')) is None
    assert knowledge_search_stop(info, call(6, '其他标准', standard='other')) is None
    assert knowledge_search_stop(info, {'name': 'read_public_evidence', 'args': {}}) is None
    assert len(info['knowledge_queries']) == 3


def test_standard_searches_converge_through_persisted_tool_receipts(tmp_path, monkeypatch):
    from test_ndt_phase_approvals import setup

    from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
    from app.ndt.kb import runtime as knowledge_runtime

    revisions = {'public': 'public-1', 'private': 'private-1'}
    monkeypatch.setattr(knowledge_runtime, 'standard_search_revision', lambda owner, scope: revisions[scope])

    def search(id_, query, *, scope='public', **filters):
        return {'id': id_, 'name': f'search_{scope}_standards', 'args': {'search_request': {'query': query, **filters}}}

    async def exercise():
        engine, store, control = await setup(tmp_path)
        tools = ['search_public_standards', 'search_private_standards']
        calls = []

        async def lookup(request):
            call = request.tool_call
            calls.append(call['id'])
            data = {'status': 'insufficient_evidence', 'results': []}
            if call['id'] == 'complement':
                data = {'state': 'succeeded', 'data': data}
            return ToolMessage(content=json.dumps(data), tool_call_id=call['id'], name=call['name'])

        async def run_batch(middleware, *batch):
            message = AIMessage(content='', tool_calls=batch)
            return await asyncio.gather(*(middleware.awrap_tool_call(
                SimpleNamespace(tool_call=call, state={'messages': [message]}, runtime=SimpleNamespace(context={})), lookup)
                for call in batch))

        try:
            child = await control.child(key='standard', assignment='核对标准', tools=tools, read_tools=tools)
            middleware = ApprovalMiddleware(control, child=child)
            first = search('first', '检索要点一')
            trial = await run_batch(middleware, first, search('complement', '同轮补充方向'), search('parallel-copy', '检索要点一'))
            assert [message.status for message in trial] == ['success', 'success', 'error']
            assert child.info['successful_calls'] == 0

            saved = await store.snapshot()
            restored = ApprovalRuntime(store, config=saved['config'], app_config=control.app_config, saved=saved['runtime'])
            restored_child = await restored.child(key='standard', assignment='核对标准', tools=tools, read_tools=tools)
            middleware = ApprovalMiddleware(restored, child=restored_child)
            assert (await run_batch(middleware, first))[0].status == 'success'  # Same invocation reuses its actual receipt.
            repeat, = await run_batch(middleware, search('new-id', '检索要点一'))
            assert repeat.status == 'error' and json.loads(repeat.content)['reason'] == 'knowledge_search_no_progress'
            second, = await run_batch(middleware, search('second', '补充检索方向'))
            assert second.status == 'success'
            stagnant, = await run_batch(middleware, search('stagnant', '再次改写检索'))
            assert stagnant.status == 'error' and '连续两轮' in json.loads(stagnant.content)['message']

            await run_batch(middleware, search('specific', '独立标准目标', standard_number='JTG 0000'),
                            search('private', '私人授权库', scope='private'))
            revisions['public'] = 'public-2'
            await run_batch(middleware, search('updated', '检索要点一'))
            assert set(calls) == {'first', 'complement', 'second', 'specific', 'private', 'updated'}
            assert len(calls) == 6 and not restored_child.info['pending_knowledge_searches']
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_new_standard_candidate_and_original_read_count_as_progress():
    info = {}
    reference = {'scope': 'public', 'anchor': 'original'}

    def search(round_id, *, stop=False):
        call = {'id': round_id, 'name': 'search_public_standards', 'args': {'search_request': {'query': round_id}}}
        decision = knowledge_search_stop(info, call, round_id=round_id)
        assert bool(decision) is stop
        if not stop:
            result = ToolMessage(content=json.dumps({'results': [{'reference': reference}]}), tool_call_id=round_id)
            record_knowledge_result(info, call, result, round_id=round_id)

    search('candidate')
    search('same candidate')
    search('same candidate again')
    search('no progress', stop=True)
    read = {'id': 'read', 'name': 'read_public_standard', 'args': {'reference': reference}}
    record_knowledge_result(info, read, ToolMessage(content=json.dumps({'reference': reference, 'content': '原文'}), tool_call_id='read'))
    search('after new read')
    search('after new read again')


def test_safe_replacement_of_suppressed_id_is_in_final_execution_trace():
    async def exercise():
        trace = ExecutionTrace(MemoryStreamBridge(), MemoryRunEventStore(), 't', 'r')
        guard = {'suppress': True, 'message_ids': {'same-id'}}
        trace.observe_main('updates', {'model': {'messages': [AIMessage(content='未核实网页事实', id='same-id')]}}, guard)
        assert not trace.entries
        safe = AIMessage(content='尚未完成核验，已保留缺口。', id='same-id', additional_kwargs={'research_delivery_gated': True})
        trace.observe_main('updates', {'research': {'messages': [safe]}}, guard)
        assert trace.entries['answer:same-id']['text'] == safe.text
        await trace.finish('success')
    asyncio.run(exercise())
