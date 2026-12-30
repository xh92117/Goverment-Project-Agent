"""Explicit draft and lookup routing must not depend only on model obedience."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import Field

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.experts import standalone_delegate_tool
from app.ndt.orchestrator.graph import build_ndt_orchestrator
from deerflow.runtime.runs.worker import FinalResponseError

PROMPT = "请编写一段面向内部员工的正式通知，提醒提交月度工作总结，并给出简短标题；不要使用外部资料。"
TOOL = StructuredTool.from_function(lambda action: action, name="ndt_action", description="NDT action")


def request(messages, tools=None):
    return ModelRequest(model=None, messages=messages, state={"messages": messages}, tools=[TOOL] if tools is None else tools)


async def record_handoffs(middleware, messages):
    for message in messages:
        if isinstance(message, (HumanMessage, ToolMessage)) and not message.id:
            message.id = uuid4().hex
    calls = {call["id"]: call for message in messages if isinstance(message, AIMessage) for call in message.tool_calls}
    for index, message in enumerate(messages):
        if isinstance(message, ToolMessage) and message.tool_call_id in calls:
            await middleware.awrap_tool_call(
                SimpleNamespace(tool_call=calls[message.tool_call_id], state={"messages": messages[:index]}),
                lambda _: asyncio.sleep(0, result=message),
            )


def declaration(kind, answer, *sources):
    return AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "final-delivery",
        "args": {"kind": kind, "answer": answer, "source_call_ids": list(sources)}}])


def intake_decision(question, need, answer=""):
    return AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "intake",
        "args": {"kind": "route", "routes": [{"role": "outcome", "outcome_basis": "需要回答本项问题或制作请求的成果", "task": question, "need": need, "answer": answer}]}}])


def run(messages, answer, tools=None, *, trusted=True, web=False):
    captured = []

    async def handler(model_request):
        captured.append(model_request)
        return ModelResponse(result=[answer])

    async def evaluate():
        middleware = FormalDraftDelegationMiddleware(web_search_enabled=web)
        if trusted:
            await record_handoffs(middleware, messages)
        return await middleware.awrap_model_call(request(messages, tools), handler)

    result = asyncio.run(evaluate())
    return captured[0], result.result[-1]


class DraftLead(FakeMessagesListChatModel):
    choices: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        self.choices.append(kwargs["tool_choice"])
        assert [t.name for t in tools] == [kwargs["tool_choice"]]
        assert kwargs["stream"] is False
        return self


def draft_route():
    return AIMessage(content="提前写出的通知正文", tool_calls=[{"name": "route_request", "id": "draft", "args": {
        "mode": "delegate", "goals": [{"role": "outcome", "task": PROMPT, "outcome_basis": "起草正式通知",
            "need": "self_contained", "output": "answer", "operation": "compose", "constraints": {"formal_document": True}}]}}])


@pytest.mark.parametrize("prompt", [PROMPT, "请写一段说明本月安排的正式通知。"])
def test_formal_draft_forces_delegation_and_blocks_direct_model_text(prompt):
    original = AIMessage(content="关于提交月度工作总结的通知：请于周五提交。", usage_metadata={"input_tokens": 7, "output_tokens": 8, "total_tokens": 15})
    lead = DraftLead(responses=[original])
    graph = build_ndt_orchestrator(model=lead, tools=[TOOL])
    answer = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=prompt)]}))["messages"][-1]
    assert lead.choices == ["route_request"]
    assert "周五" not in answer.content
    assert answer.additional_kwargs["delegation_delivery_gated"] is True
    assert answer.usage_metadata == original.usage_metadata


@pytest.mark.parametrize("kind", ["formal_document", "general", "professional"])
def test_valid_delegation_call_and_completed_receipt_allow_reviewed_delivery(kind):
    from test_ndt_orchestrator_graph import submit_delivery

    seen = []
    text = "关于提交月度工作总结的通知：提交时间待确认。"
    lead = DraftLead(responses=[draft_route(), submit_delivery(kind, text, "draft")])
    graph = build_ndt_orchestrator(model=lead, tools=[text_worker("通知草稿", seen)])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=PROMPT)]}))["messages"]
    assert lead.choices == ["route_request", "submit_delivery"]
    assert seen == [{"operation": "delegate_temporary", "role": "临时任务执行者", "task": PROMPT, "tools": [], "user_goal_ids": ["g1"]}]
    order, = [m for m in messages if isinstance(m, AIMessage) and m.tool_calls]
    assert order.tool_calls[0]["args"]["action"] == seen[0] and order.content == ""
    assert all("提前写出的通知正文" not in m.text for m in messages)
    answer = messages[-1]
    assert answer.additional_kwargs["ndt_delivery"]["kind"] == "formal_document"
    assert answer.additional_kwargs["ndt_delivery"]["source_call_ids"] == ["draft"]
    assert answer.content == text


@pytest.mark.parametrize("prompt", [
    "您好。请起草协调会通知，保留时间和地点待确认。不要发送。",
    "仅凭题内字段整理登记空表。保留名称、日期和记录人。不要查询或保存。",
])
def test_standalone_readonly_dispatch_reuses_the_full_original_task(prompt):
    proposal = {"operation": "delegate_temporary", "role": "整理员", "task": "根据上一轮的内容给出结果。", "tools": []}
    tool_call = {"name": "ndt_action", "id": "bounded", "args": {"action": proposal}}
    _, answer = run([HumanMessage(content=prompt)], AIMessage(content="", tool_calls=[tool_call]))
    assert answer.tool_calls[0]["args"]["action"] == {**proposal, "task": prompt, "user_goal_ids": ["g1"]}
    for extra in ({"tools": ["web_search"]}, {"research_goals": ["查阅其他材料"]}, {"write_operations": ["draft_create"]}):
        attempted = {**tool_call, "args": {"action": {**proposal, **extra}}}
        _, rejected = run([HumanMessage(content=prompt)], AIMessage(content="", tool_calls=[attempted]))
        assert not rejected.tool_calls


def test_failed_or_unrelated_tool_cannot_unlock_direct_draft():
    call = {"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary", "role": "通知起草人", "task": PROMPT}}, "id": "draft"}
    prior = AIMessage(content="", tool_calls=[call])
    failed = ToolMessage(name="ndt_action", tool_call_id="draft", content=json.dumps({"state": "failed", "data": {"execution_status": "failed"}}))
    routed, answer = run([HumanMessage(content=PROMPT), prior, failed], AIMessage(content="未经委派的通知正文"))
    assert "未经委派" not in answer.content
    assert routed.model_settings["stream"] is False
    unrelated = AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "project"}}, "id": "read"}])
    _, answer = run([HumanMessage(content=PROMPT)], unrelated)
    assert answer.tool_calls == []
    mixed = AIMessage(content="", tool_calls=[call, {"name": "ask_clarification", "args": {"question": "?"}, "id": "other"}])
    _, answer = run([HumanMessage(content=PROMPT)], mixed)
    assert answer.tool_calls == []


def text_worker(answer, seen):
    from test_ndt_execution_plan import accepted_delivery

    def perform(action: dict):
        seen.append(action)
        return {"state": "succeeded", "data": accepted_delivery(answer)}
    return StructuredTool.from_function(perform, name="ndt_action", description="Delegate to a worker")


def test_intake_routes_a_simple_goal_without_publishing_legacy_answer():
    for prompt in ("2 加 2 等于多少？", "如何写清单？"):
        _, answer = run([HumanMessage(content=prompt)], intake_decision(prompt, "self_contained", "未经委派的答案"))
        assert not answer.text
        action = answer.tool_calls[0]["args"]["action"]
        assert action["operation"] == "delegate_temporary" and action["task"] == prompt and action["user_goal_ids"] == ["g1"]
        assert "未经委派的答案" not in str(answer)


def test_compiled_simple_answers_require_a_worker_then_lead_review():
    from test_ndt_review_20260917 import CaptureModel

    from app.ndt.research import ResearchMiddleware, ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    async def exercise():
        for question, answer in [("2 加 2 等于多少？", "等于 4。"), ("什么是工作清单？", "工作清单是待完成事项的列表。"),
                                 ("请用一句话解释会议纪要。", "会议纪要记录讨论要点、决定与待办事项。"),
                                 ("请写一句话解释检测报告里“待复核”的含义。", "待复核表示这项记录还需要核对。"),
                                 ("简述超声脉冲回波。仅作科普，不查阅标准或联网。", "超声脉冲回波法利用反射波的到达时间表征材料内部界面。")]:
            ledger, seen = ResearchRun(ResearchBudgetConfig()), []
            model = CaptureModel(responses=[intake_decision(question, "self_contained", "未复核的直答"),
                                            declaration("general", answer, "intake")])
            graph = create_agent(model, tools=[text_worker(answer, seen)], middleware=[
                ResearchMiddleware(ledger, lead=True), FormalDraftDelegationMiddleware(ledger)])
            result = await graph.ainvoke({"messages": [HumanMessage(content=question)]})
            final = result["messages"][-1]
            assert final.text == answer and len(seen) == 1 and seen[0]["tools"] == []
            assert len(model.captured) == ledger.snapshot()["model_calls"] == 2
            assert final.additional_kwargs["ndt_delivery"]["goals"][0]["source_call_ids"] == ["intake"]
    asyncio.run(exercise())


def test_repeated_failure_blocks_same_arguments_but_allows_a_different_route():
    from test_ndt_review_20260917 import CaptureModel

    from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware

    async def exercise():
        queried = []

        def delegate(action: dict):
            queried.append(action["task"])
            if action["task"].endswith("旧来源"):
                return json.dumps({"state": "failed", "error": "service unavailable"})
            return json.dumps({"state": "succeeded", "data": {"execution_status": "completed", "answer": "新来源已核对。",
                "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "verification": {"status": "tool_verified"},
                    "actions": [{"operation": "project", "state": "succeeded"}]}}}, ensure_ascii=False)

        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": f"call-{i}",
            "args": {"action": {"operation": "delegate_temporary", "task": target}}}])
            for i, target in enumerate(["旧来源"] * 4 + ["新来源"])] + [declaration("professional", "新来源已核对。", "call-4")])
        graph = create_agent(model, tools=[StructuredTool.from_function(delegate, name="ndt_action", description="Delegate lookup")],
                             middleware=[FormalDraftDelegationMiddleware(), LoopDetectionMiddleware()])
        result = await graph.ainvoke({"messages": [HumanMessage(content="请查询目标资料，先用旧来源，必要时使用新来源。")]})
        assert all("请查询目标资料，先用旧来源，必要时使用新来源。" in task for task in queried)
        assert [task.rsplit("：", 1)[-1] for task in queried] == ["旧来源"] * 3 + ["新来源"]
        skipped = next(message for message in result["messages"] if isinstance(message, ToolMessage) and message.tool_call_id == "call-3")
        assert json.loads(skipped.content)["reason"] == "repeated_tool_failure" and skipped.status == "error"
        assert result["messages"][-1].text == "新来源已核对。"
        assert any("choose different parameters" in message.text for message in model.captured[4]
                   if isinstance(message, HumanMessage))

    asyncio.run(exercise())


@pytest.mark.parametrize("name,args", [
    ("web_search", {"query": "成都天气"}),
    ("web_fetch", {"url": "https://example.com/"}),
    ("research_progress", {"outcome": "blocked"}),
    ("ndt_action", {"action": {"operation": "lookup_public_standards"}}),
])
def test_lead_cannot_execute_worker_lookup(name, args):
    async def handler(_):
        pytest.fail("A lead lookup reached the executor")

    request = SimpleNamespace(tool_call={"name": name, "args": args, "id": "direct"})
    reply = asyncio.run(FormalDraftDelegationMiddleware(web_search_enabled=True).awrap_tool_call(request, handler))

    assert reply.status == "error" and reply.tool_call_id == "direct"
    assert "子智能体执行" in reply.content


def test_professional_requests_and_mislabeled_delivery_cannot_use_free_text():
    for prompt in ("给我一份检测报告。", "请判断这根电杆是否合格。", "这批构件能否交付使用？"):
        _, answer = run([HumanMessage(content=prompt)], AIMessage(content="无依据地宣称合格。"))
        assert answer.additional_kwargs["delegation_delivery_gated"]
        _, answer = run([HumanMessage(content=prompt)], AIMessage(content="", tool_calls=[{
            "name": "ndt_delivery", "id": "unbound", "args": {
                "kind": "professional", "answer": "检测合格。", "source_call_ids": ["fabricated"]}}]))
        assert answer.additional_kwargs["delegation_delivery_gated"] and not answer.tool_calls
    _, answer = run([HumanMessage(content="请判断这根电杆是否合格。")], AIMessage(content="", tool_calls=[{
        "name": "ndt_delivery", "id": "wrong-kind", "args": {"kind": "general", "answer": "合格。"}}]))
    assert answer.additional_kwargs["delegation_delivery_gated"]


def test_professional_delivery_binds_to_current_completed_call_and_blocks_old_receipt():
    call = {"name": "ndt_action", "id": "checked", "args": {"action": {"operation": "delegate", "task": "判断构件是否合格"}}}
    prior = AIMessage(content="", tool_calls=[call])
    receipt = ToolMessage(name="ndt_action", tool_call_id="checked", content=json.dumps({"state": "succeeded", "data": {
        "execution_status": "completed", "answer": "证据不足，不能判断。", "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1"}}}))
    declared = AIMessage(content="不能提前显示", tool_calls=[{"name": "ndt_delivery", "id": "final", "args": {
        "kind": "professional", "answer": "证据不足，不能判断。", "source_call_ids": ["checked"]}}])
    _, answer = run([HumanMessage(content="判断构件是否合格"), prior, receipt], declared)
    assert answer.content == "证据不足，不能判断。" and not answer.tool_calls
    _, answer = run([prior, receipt, HumanMessage(content="判断另一个构件是否合格")], declared)
    assert answer.additional_kwargs["delegation_delivery_gated"]


@pytest.mark.parametrize("kind,expected", [("professional", True), ("formal_document", False)])
def test_partial_knowledge_plan_can_deliver_independent_result_only(kind, expected):
    from app.ndt.kb.handoff import KnowledgeHandoffStore, KnowledgeReviewMiddleware

    async def exercise():
        receipt = {"schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed"}
        packet = {"state": "blocked", "data": {"status": "blocked", "nodes": [
            {"node_id": "known", "state": "completed", "data": {"execution_status": "completed", "answer": "已核对项目登记。",
                                                                "delegation_receipt": receipt}},
            {"node_id": "unknown", "state": "blocked", "data": {"answer": "未核实内容", "knowledge_evidence": {
                "schema_version": "ndt-knowledge-handoff-v2", "status": "unavailable", "reason": "claim_bindings_failed"}}},
        ]}}
        rows = [HumanMessage(content="说明项目登记与相关证据。"), AIMessage(content="", tool_calls=[{
            "id": "plan", "name": "ndt_action", "args": {"action": {"operation": "plan", "nodes": [{"node_id": "known", "task": "说明项目登记与相关证据。"}]}}}]),
            ToolMessage(content=json.dumps(packet, ensure_ascii=False), tool_call_id="plan", name="ndt_action")]
        knowledge = KnowledgeReviewMiddleware(KnowledgeHandoffStore("owner", "thread"))

        async def provider(req):
            assert "未核实内容" not in str(req.messages)
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "delivery",
                "args": {"kind": kind, "source_call_ids": ["plan"], "answer": "已核对项目登记。其余资料待核实。"}}])])

        formal = FormalDraftDelegationMiddleware()
        await record_handoffs(formal, rows)
        response = await formal.awrap_model_call(request(rows), lambda req: knowledge.awrap_model_call(req, provider))
        result = response.result[-1]
        assert bool(result.additional_kwargs.get("ndt_delivery")) is expected
        assert ("已核对项目登记" in result.text) is expected

    asyncio.run(exercise())


def test_professional_mode_cannot_use_general_delivery():
    async def exercise():
        async def handler(req):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "general",
                "args": {"kind": "general", "answer": "无需核验"}}])])
        return await FormalDraftDelegationMiddleware(mode="analysis").awrap_model_call(
            request([HumanMessage(content="帮我看看")]), handler)
    assert asyncio.run(exercise()).result[-1].additional_kwargs["delegation_delivery_gated"]


def test_explicit_lookup_requires_real_delegation_and_keeps_simple_scope():
    prompt = "请查询成都今天的天气如何"
    routed, answer = run([HumanMessage(content=prompt)], AIMessage(content="我没有实时来源，请自己搜索。"), web=True)
    assert routed.tool_choice == "required" and "ndt_action" in {tool.name for tool in routed.tools}
    assert routed.messages[-1].name == "goal_intake"
    assert "我没有实时来源" not in answer.content
    assert answer.additional_kwargs["delegation_delivery_gated"] is True

    call = {"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary", "role": "公开天气查询", "task": prompt, "tools": ["web_search", "web_fetch"]}}, "id": "weather"}
    routed, answer = run([HumanMessage(content=prompt)], AIMessage(content="未经核验的天气", tool_calls=[call]), web=True)
    assert routed.tool_choice == "required" and "ndt_action" in {tool.name for tool in routed.tools}
    assert answer.tool_calls[0]["args"]["action"] == {**call["args"]["action"], "user_goal_ids": ["g1"]}
    assert answer.content == ""

    receipt = ToolMessage(name="ndt_action", tool_call_id="weather", content=json.dumps({"state": "succeeded", "data": {
        "execution_status": "completed", "answer": "今日天气", "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1",
            "verification": {"status": "tool_verified"}, "tool_results": {"by_name": {"web_fetch": 1}}}}}))
    text = "成都今天晴转阴，21～28°C。来源：公开天气网页。"
    final = declaration("professional", text, "weather")
    _, answer = run([HumanMessage(content=prompt), AIMessage(content="", tool_calls=[call]), receipt], final, web=True)
    # A count of fetches cannot confirm that the source covered the requested city and date.
    assert text not in answer.text and answer.additional_kwargs["ndt_delivery_failed"]


def test_stage_progress_alone_cannot_prove_a_lookup():
    call = {"name": "ndt_action", "id": "lookup", "args": {"action": {"operation": "delegate_temporary", "task": "查询公示"}}}
    data = {"execution_status": "completed", "answer": "已经发布", "stage_outcome": "complete", "delegation_receipt": {
        "schema_version": "ndt-delegation-receipt-v1", "verification": {"status": "unverified_text"},
        "tool_results": {"succeeded": 1, "by_name": {"stage_progress": 1}}}}
    replies = [HumanMessage(content="请查询公示"), AIMessage(content="", tool_calls=[call]),
        ToolMessage(name="ndt_action", tool_call_id="lookup", content=json.dumps({"state": "succeeded", "data": data}))]
    _, answer = run(replies, declaration("professional", "已经发布", "lookup"))
    assert answer.additional_kwargs["delegation_delivery_gated"]


def test_lookup_reports_failed_research_without_approving_unverified_facts():
    from app.ndt.research import ResearchMiddleware, ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    async def exercise():
        ledger = ResearchRun(ResearchBudgetConfig())
        batch = ledger.begin(research_id=None, binding=("owner", "thread"), goals=("查询公示",),
                             assignment="查询公示", limits={"web_search": 1})
        batch.task.searches.append({"status": "failed", "result_count": 0})
        await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "不可用", "claims": []})
        batch.close()
        payload = {"state": "succeeded", "data": {"execution_status": "completed", "answer": "未核验的网页陈述",
            "research": batch.result(""), "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1"}}}
        messages = [HumanMessage(content="请查询公示。"), AIMessage(content="", tool_calls=[{
            "name": "ndt_action", "id": "lookup", "args": {"action": {"operation": "delegate_temporary", "task": "请查询公示。", "tools": ["web_search"]}}}]),
            ToolMessage(content=json.dumps(payload, ensure_ascii=False), name="ndt_action", tool_call_id="lookup")]
        formal = FormalDraftDelegationMiddleware(ledger, web_search_enabled=True)
        research = ResearchMiddleware(ledger, lead=True)
        await record_handoffs(formal, messages)

        async def handler(req):
            assert "未核验的网页陈述" not in str(req.messages)
            return ModelResponse(result=[AIMessage(content="公示已经正式发布。")])

        response = await research.awrap_model_call(request(messages), lambda req: formal.awrap_model_call(req, handler))
        assert response.result[-1].text == "该项网页搜索服务执行失败，尚未取得可核验的来源。"

    asyncio.run(exercise())


def test_web_worker_receives_only_its_assigned_scope_on_every_turn():
    observed = []

    async def delegate(expert, task, **kwargs):
        observed.append((expert, task, kwargs))
        return {"execution_status": "completed", "answer": "source checked"}

    tool = standalone_delegate_tool(delegate)
    original = HumanMessage(content="核实场馆的开放时间，并核实借阅证的有效期。")
    runtime = SimpleNamespace(state={"messages": [original, AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary"}}, "id": "call"}])]})
    action = {"operation": "delegate_temporary", "role": "资料核对员", "task": "核实场馆的开放时间",
              "user_goal_ids": ["g1"], "tools": ["web_search", "web_fetch"]}
    result = asyncio.run(tool.coroutine(action=action, runtime=runtime))
    assert result["state"] == "succeeded"
    assert observed[0][1] == action["task"]

    # Explicit research goals and a later turn preserve the same task boundary.
    observed.clear()
    action["research_goals"] = [action["task"]]
    asyncio.run(tool.coroutine(action=action, runtime=runtime))
    assert observed[0][1] == action["task"]
    observed.clear()
    action.pop("research_goals")
    runtime.state["messages"].insert(0, HumanMessage(content="之前的问题"))
    asyncio.run(tool.coroutine(action=action, runtime=runtime))
    assert observed[0][1] == action["task"]


def test_missing_delegation_tool_fails_closed():
    lead = DraftLead(responses=[draft_route()])
    graph = build_ndt_orchestrator(model=lead, tools=[])
    answer = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=PROMPT)]}))["messages"][-1]
    assert lead.choices == ["route_request"]
    assert not answer.tool_calls and answer.additional_kwargs["ndt_delivery_failed"]
    assert "提前写出" not in answer.content


@pytest.mark.parametrize("retry", [False, True])
def test_compiled_agent_executes_delegation_before_formal_delivery(retry):
    from test_ndt_orchestrator_graph import submit_delivery

    model = DraftLead(responses=[draft_route(),
        *([AIMessage(content="没有交付声明的草稿")] if retry else []),
        submit_delivery("formal_document", "已复核：提交时间待确认。", "draft")])
    seen = []
    graph = build_ndt_orchestrator(model=model, tools=[text_worker("通知草稿", seen)], checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "notice"}}

    async def exercise():
        start = {"messages": [HumanMessage(content=PROMPT)]}
        if retry:
            with pytest.raises(FinalResponseError):
                await graph.ainvoke(start, config)
            start = None
        return await graph.ainvoke(start, config)

    result = asyncio.run(exercise())
    assert model.choices == ["route_request"] + ["submit_delivery"] * (2 if retry else 1)
    assert result["messages"][-1].content == "已复核：提交时间待确认。"
    assert len(seen) == sum(isinstance(message, ToolMessage) for message in result["messages"]) == 1
    assert "没有交付声明的草稿" not in str(result["messages"])


@pytest.mark.parametrize("worker_result", ["draft", "status_only", "sent_claim", "read_artifact", "ambiguous"])
def test_standalone_notice_delivers_only_a_unique_complete_text_only_receipt(worker_result):
    from test_ndt_orchestrator_graph import route_request, submit_delivery

    bodies = {"draft": "会议通知\n\n| 事项 | 安排 |\n| --- | --- |\n| 时间和地点 | 待确认 |",
              "status_only": "已完成会议通知。", "sent_claim": "会议通知\n已经成功发送通知。",
              "read_artifact": "会议通知\n内容来自附件。", "ambiguous": "会议通知\n时间待确认。"}
    body = bodies[worker_result]
    call = {"name": "ndt_action", "args": {"action": {"operation": "delegate_temporary", "task": PROMPT, "tools": []}}, "id": "draft"}
    calls = [call, {**call, "id": "other"}] if worker_result == "ambiguous" else [call]
    receipt = {"schema_version": "ndt-delegation-receipt-v1", "expert": "temporary",
               "tool_results": {"by_name": {"stage_progress": 1}}}
    if worker_result == "read_artifact":
        receipt["tool_results"]["by_name"]["read_file"] = 1
    tool = StructuredTool.from_function(lambda action: {"state": "succeeded", "data": {
        "execution_status": "completed", "stage_outcome": "complete", "stage_remaining": [],
        "answer": body, "delegation_receipt": receipt,
        **({"document_body": body} if worker_result != "status_only" else {})}}, name="ndt_action", description="Draft notice")

    def reviewed(text):
        model = DraftLead(responses=[route_request(PROMPT, "expert"), AIMessage(content="", tool_calls=calls),
                                     submit_delivery("formal_document", text, "draft")])
        graph = build_ndt_orchestrator(model=model, tools=[tool])
        messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=PROMPT)]}))["messages"]
        assert sum(isinstance(message, ToolMessage) for message in messages) == len(calls)
        assert messages[-1].additional_kwargs["ndt_delivery"]["source_call_ids"] == ["draft"]
        assert model.choices == ["route_request", "ndt_action", "submit_delivery"]
        assert all(not m.text for m in messages[:-1] if isinstance(m, AIMessage))
        return messages[-1].text

    # No raw worker text can replace a reviewed response, even with a single draft.
    assert reviewed("复核后的答复。") == "复核后的答复。"
    if worker_result == "draft":
        assert reviewed(body) == body


def test_query_plan_can_review_research_then_resume_before_delivery():
    from test_ndt_execution_plan import accepted_delivery

    from app.ndt.research import ResearchMiddleware, ResearchRun
    from app.ndt.tools import PlanInput
    from deerflow.config.subagents_config import ResearchBudgetConfig

    question, citation = "请查询最新政策适用范围", "附上来源"
    url = "https://example.com/policy"
    plan_id = uuid4().hex
    start = {"operation": "plan", "nodes": [{"node_id": "policy", "worker": "temporary", "role": "政策核验",
             "acceptance": "tool_executed", "required_tools": ["web_fetch"],
             "user_goal_ids": ["g1"], "task": question, "tools": ["web_fetch"], "research_goals": [question]}]}
    resume = {"operation": "plan", "resume_plan_id": plan_id, "expected_revision": 1}
    research_run = ResearchRun(ResearchBudgetConfig())
    batch = research_run.begin(research_id=None, binding=("owner", "task"), goals=[question],
                               assignment=question, limits={"web_fetch": 1})
    body = "该政策适用于本地区公开检测业务。"
    evidence_id = batch.source(url, body)
    ref = {"research_id": batch.task.research_id, "batch": 1}
    claim = {"goal_id": "g1", "evidence_id": evidence_id, "quote": body}
    node = {"node_id": "policy", "worker": "temporary", "execution_task": question, "user_goal_ids": ["g1"]}

    async def plan(action: dict):
        order = PlanInput.model_validate(action)
        if order.resume_plan_id:
            assert order.resume_plan_id == plan_id and order.expected_revision == 1
            assert batch.task.review is not None and batch.task.review["batch"] == 1
            assert research_run.reviewed_handoff(ref)[0] == "complete"
            return {"state": "succeeded", "data": {"plan_id": plan_id, "revision": 2, "status": "completed",
                    "reviewed_nodes": ["policy"], "nodes": [{**node, "state": "completed"}]}}
        worker, = order.nodes
        assert worker.node_id == "policy" and worker.user_goal_ids == ["g1"] and "web_fetch" in worker.tools
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": body, "claims": [claim]})
        batch.close()
        node["data"] = accepted_delivery(body, research=batch.result(body), tool_calls=1)
        node["data"]["delegation_receipt"]["tool_results"] = {"by_name": {"web_fetch": 1}}
        assert research_run.reviewed_handoff(ref)[0] is None
        # Historical plan replies predate answer_sha256. The saved node still needs a full research review.
        return {"state": "blocked", "data": {"plan_id": plan_id, "revision": 1, "status": "review_required",
                "nodes": [{**node, "state": "review_required"}]}}

    support = {"statement": body, "source_kind": "document", "support_level": "body", "reason": "原文直接说明适用范围。"}
    review = {"decisions": [{"claim_index": 0, "verdict": "supported", **support}], "goal_evidence": [{**claim, **support}]}
    route = intake_decision(question, "public_source")
    route.tool_calls[0]["args"]["routes"].append({"role": "citation_requirement", "task": citation, "for_goals": [1]})

    class ScriptedModel(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    model = ScriptedModel(responses=[
        route,
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "plan", "args": {"action": start}}]),
        AIMessage(content="不得提前交付", tool_calls=[{"name": "research_review", "id": "review", "args": review}]),
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "resume", "args": {"action": resume}}]),
        declaration("professional", body + " " + url, "resume"),
    ])
    tool = StructuredTool.from_function(coroutine=plan, name="ndt_action", description="Execute or resume plan")
    graph = create_agent(model, tools=[tool], middleware=[ResearchMiddleware(research_run, lead=True),
                         FormalDraftDelegationMiddleware(research_run, web_search_enabled=True)])
    try:
        result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question + "，" + citation)]}))
        final = result["messages"][-1]
        assert final.text == f"{body} 原文「{body}」[来源]({url})"
        delivery = final.additional_kwargs["ndt_delivery"]
        assert delivery["source_call_ids"] == ["resume"] and delivery["research_ids"] == [ref["research_id"]]
        assert not research_run.pending_reviews()
        review_message = next(message for message in result["messages"] if isinstance(message, AIMessage)
                              and any(call["name"] == "research_review" for call in message.tool_calls))
        assert review_message.content == ""
        assert [m.tool_call_id for m in result["messages"] if isinstance(m, ToolMessage)] == ["plan", "review", "resume"]
    finally:
        batch.close()


def test_query_can_ask_for_missing_city_without_delegating_or_answering():
    from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
    from deerflow.tools.builtins import ask_clarification_tool

    class ScriptedModel(FakeMessagesListChatModel):
        bound_names: list = Field(default_factory=list)
        choices: list = Field(default_factory=list)

        def bind_tools(self, tools, **kwargs):
            self.bound_names = [tool.name for tool in tools]
            self.choices.append(kwargs.get("tool_choice"))
            return self

    model = ScriptedModel(responses=[AIMessage(content="未经核验的天气", tool_calls=[{
        "name": "ask_clarification", "id": "city", "args": {"question": "请提供需要查询的城市。", "clarification_type": "missing_info"},
    }])])
    graph = create_agent(model, tools=[TOOL, ask_clarification_tool],
                         middleware=[FormalDraftDelegationMiddleware(web_search_enabled=True), ClarificationMiddleware()])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="请查询今天的天气")]}))
    assert set(model.bound_names) == {"ndt_delivery", "ndt_action", "ask_clarification"}
    assert model.choices and set(model.choices) == {"required"}
    assert "请提供需要查询的城市" in result["messages"][-1].text
    assert "未经核验" not in result["messages"][-1].text
    assert not any(isinstance(message, ToolMessage) and message.name == "ndt_action" for message in result["messages"])


def test_unbound_control_tools_cannot_bypass_query_gate():
    for name in ("ask_clarification", "research_review"):
        _, answer = run([HumanMessage(content="请查询今天的天气")], AIMessage(content="提前交付", tool_calls=[{
            "name": name, "id": "unbound", "args": {},
        }]), web=True)
        assert answer.tool_calls == []
        assert answer.additional_kwargs["delegation_delivery_gated"]


def test_unadvertised_delivery_tool_is_never_dispatched_after_formal_delegation():
    call = {"name": "ndt_action", "id": "draft", "args": {"action": {"operation": "delegate_temporary"}}}
    receipt = ToolMessage(name="ndt_action", tool_call_id="draft", content=json.dumps({"state": "succeeded", "data": {
        "execution_status": "completed", "answer": "通知草稿", "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1"}}}))
    declared = AIMessage(content="未经约束的正文", tool_calls=[{"name": "ndt_delivery", "id": "unexpected", "args": {
        "kind": "formal_document", "answer": "正文", "source_call_ids": ["draft"]}}])
    _, answer = run([HumanMessage(content=PROMPT), AIMessage(content="", tool_calls=[call]), receipt], declared)
    assert not answer.tool_calls and answer.additional_kwargs["delegation_delivery_gated"]


@pytest.mark.parametrize("failure", ["forged", "action_failed", "stage_blocked", "unknown", "unrelated", "inspect", "old_resume"])
def test_formal_delivery_rejects_ineligible_handoffs(failure):
    action = {"operation": "delegate_temporary", "task": "起草通知"}
    data = {"execution_status": "completed", "answer": "通知草稿", "delegation_receipt": {
        "schema_version": "ndt-delegation-receipt-v1", "verification": {"status": "unverified_text"}}}
    if failure == "action_failed":
        data["delegation_receipt"]["verification"]["status"] = "action_failed"
    elif failure == "stage_blocked":
        data["stage_outcome"] = "blocked"
    elif failure == "unknown":
        data["delegation_receipt"]["effect_status"] = "unknown"
    elif failure == "unrelated":
        action["task"] = "翻译一句话"
    elif failure in {"inspect", "old_resume"}:
        action = {"operation": "plan", "inspect_plan_id" if failure == "inspect" else "resume_plan_id": "old"}
        data = {"status": "completed", "nodes": [{"state": "completed", "data": data}]}
    call = {"name": "ndt_action", "id": "source", "args": {"action": action}}
    messages = [HumanMessage(content=PROMPT), AIMessage(content="", tool_calls=[call]),
                ToolMessage(name="ndt_action", tool_call_id="source", content=json.dumps({"state": "succeeded", "data": data}))]
    _, answer = run(messages, declaration("formal_document", "未核验正文", "source"), trusted=failure != "forged")
    assert answer.additional_kwargs["delegation_delivery_gated"]


@pytest.mark.parametrize("fault", [None, "formal", "old_batch", "mutation", "cleanup", "unknown", "unreviewed"])
def test_reviewed_read_only_research_handoff_cannot_unlock_other_delivery(fault):
    from app.ndt.research import ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    ledger = ResearchRun(ResearchBudgetConfig())
    batch = ledger.begin(research_id=None, binding=("owner", "thread"), goals=["scope"], assignment="lookup", limits={})
    batch.task.report = {"outcome": "ready_for_review"}
    url = "https://example.com/scope"
    source_id = batch.source(url, "已核对适用范围。")
    batch.task.review = {"batch": 1, "status": "model_reviewed", "decisions": [{"goal_id": "g1", "verdict": "supported",
        "statement": "已核对适用范围。", "url": url, "evidence_id": source_id, "quote": "已核对适用范围。"}]}
    batch.close()
    data = {"execution_status": "failed", "research": {"research_id": batch.task.research_id, "batch": 1},
        "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "actions": []}}
    if fault == "old_batch":
        data["research"]["batch"] = 0
    if fault == "mutation":
        data["delegation_receipt"]["actions"] = [{"operation": "draft_create"}]
    if fault == "cleanup":
        data["cleanup_incomplete"] = True
    if fault == "unknown":
        data["effect_status"] = "unknown"
    if fault == "unreviewed":
        batch.task.review = None
    call = {"name": "ndt_action", "id": "lookup", "args": {"action": {"operation": "delegate_temporary", "task": "核对适用范围"}}}
    messages = [HumanMessage(content="核对适用范围"), AIMessage(content="", tool_calls=[call]),
        ToolMessage(name="ndt_action", tool_call_id="lookup", content=json.dumps({"state": "succeeded", "data": data}))]
    async def handler(req):
        return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "answer", "args": {
            "kind": "formal_document" if fault == "formal" else "professional", "answer": "已核对适用范围。", "source_call_ids": ["lookup"]}}])])
    async def evaluate():
        formal = FormalDraftDelegationMiddleware(ledger)
        await record_handoffs(formal, messages)
        return await formal.awrap_model_call(request(messages), handler)

    if fault == "formal":
        with pytest.raises(FinalResponseError):
            asyncio.run(evaluate())
        return
    response = asyncio.run(evaluate()).result[-1]
    assert not response.tool_calls
    if fault is None:
        assert response.content == "已核对适用范围。"
    else:
        assert response.additional_kwargs["delegation_delivery_gated"]
