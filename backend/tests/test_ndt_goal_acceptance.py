"""Regressions for accepting one user goal without borrowing a sibling's evidence."""
import asyncio
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_ndt_auto_delegation import declaration, intake_decision, text_worker
from test_ndt_collaboration_fixes import call, deliver, exchange
from test_ndt_execution_plan import accepted_delivery
from test_ndt_report_validation import receipt
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import FormalDraftDelegationMiddleware, LeadDelivery
from app.ndt.delivery_goals import GoalResult, RouteGoal, assemble_goals, assess_request, clause_goals, ground_clauses
from app.ndt.research import ResearchMiddleware, ResearchRun
from app.ndt.web_access import research_question
from deerflow.config.subagents_config import ResearchBudgetConfig


@pytest.mark.parametrize("legacy", [False, True])
def test_save_binds_current_or_legacy_receipt_to_its_own_body(ndt, legacy):
    async def run():
        def block(body):
            return f':::ndt-document{{kind="plan"}}\n{body}\n:::'

        a, b = "# A 方案\n对象 P-01", "# B 方案\n对象 P-02"
        write = await ndt.execute({"operation": "draft_create", "idempotency_key": "write-a",
                                   "draft": {"kind": "plan", "title": "A", "content": a}})
        saved = await receipt(ndt, [write])
        if legacy:
            saved["delegation_receipt"]["actions"][0]["output_refs"].pop("content_hash")
        saved["answer"] = block(a)
        messages = exchange("请生成一份检测方案", saved)
        draft = exchange("给出 B 草稿", accepted_delivery(block(b)))[-1]
        messages.extend([call({"operation": "delegate", "task": "请生成一份检测方案，给出 B 草稿"}, "draft"),
                         draft.model_copy(update={"tool_call_id": "draft"})])
        candidate = declaration("formal_document", "新方案已保存。\n" + block(a) + "\n" + block(b), "worker", "draft")
        reply = await deliver(FormalDraftDelegationMiddleware(operations=ndt), messages, candidate)
        assert reply.text.index("已保存") < reply.text.index(block(a)) < reply.text.index("未核实") < reply.text.index(block(b))
        rows = await ndt.datasets.projects.list_deliverables(ndt.project_id)
        assert [(row.content, row.version) for row in rows] == [(a, 1)]
    asyncio.run(run())


def test_foreign_receipt_and_unusable_section_leave_completed_sibling():
    goals = assess_request("核对项目资料，再查询材料清单，然后生成检测方案。", [
        RouteGoal(task=task, need="expert") for task in ("核对项目资料", "再查询材料清单", "然后生成检测方案")])
    assert len(goals) == 3
    rows = [GoalResult(goal_id="g1", answer="已核对项目资料。", source_call_ids=["project"]),
            GoalResult(goal_id="g2", answer="借用项目回执作答。", source_call_ids=["project"]),
            GoalResult(goal_id="g3", answer="虚构正文", source_call_ids=["draft"])]
    def validate(goal, text, ids):
        if goal.id == "g3":
            raise ValueError("document did not bind to submitted body")
        return text
    text, verified = assemble_goals(goals, LeadDelivery(kind="professional", goal_results=rows),
        {"g1": {"project": ["项目资料"]}, "g3": {"draft": ["版本冲突"]}},
        web_enabled=False, web_notice="联网已关闭", ground=validate)
    assert [(v.status, v.source_call_ids) for v in verified] == [("completed", ["project"]), ("gap", []), ("gap", [])]
    assert "已核对项目资料" in text and "借用" not in text and "虚构" not in text


def test_one_shared_verified_result_is_rendered_once_with_both_goal_statuses():
    goals = assess_request("核对申请条件，另外确认办理期限。", [
        RouteGoal(task=task, need="expert") for task in ("核对申请条件", "另外确认办理期限")])
    answer = "已核实申请条件，办理期限暂无依据。"
    candidate = LeadDelivery(kind="professional", goal_results=[
        GoalResult(goal_id=g.id, answer=answer, status="partial", source_call_ids=["lookup"]) for g in goals])
    text, rows = assemble_goals(goals, candidate,
        {g.id: {"lookup": [answer]} for g in goals}, web_enabled=True,
        web_notice="", ground=lambda goal, body, ids: body)
    assert text == answer and [(row.status, row.source_call_ids) for row in rows] == [("partial", ["lookup"])] * 2


def test_local_preparation_only_sees_the_assigned_task():
    request_text = "请分别完成两件事。把我给的名单按姓氏排序，另外核实图书馆是否接受邮寄退书。"
    goals = assess_request(request_text, [RouteGoal(task="把我给的名单按姓氏排序", need="expert", context=["请分别完成两件事。"]),
        RouteGoal(task="核实图书馆是否接受邮寄退书", need="public_source", context=["另外"])])
    assert [g.web for g in goals] == [False, True]
    assert goals[0].text == "把我给的名单按姓氏排序"


@pytest.mark.parametrize("need", ["self_contained", "public_source"])
def test_same_subject_uses_the_declared_source_requirement(need):
    prompt = "请处理这件事。"
    candidate = intake_decision(prompt, need, "已根据给定信息完成。" if need == "self_contained" else "")
    reply = asyncio.run(deliver(FormalDraftDelegationMiddleware(), [HumanMessage(content=prompt)], candidate))
    if need == "self_contained":
        assert not reply.text and reply.tool_calls[0]["args"]["action"]["operation"] == "delegate_temporary"
    else:
        row, = reply.additional_kwargs["ndt_delivery"]["goals"]
        assert row["status"] == "gap" and reply.additional_kwargs["web_search_disabled"]


def test_simple_goal_uses_temporary_worker_in_a_specialist_workspace():
    prompt = "查询我给的名单中有没有方宁：方宁、乔新。"
    model = CaptureModel(responses=[intake_decision(prompt, "self_contained"), declaration("general", "有方宁。", "intake")])
    seen = []
    graph = create_agent(model, tools=[text_worker("有方宁。", seen)], middleware=[FormalDraftDelegationMiddleware(mode="analysis")])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=prompt)]}))["messages"]
    assert messages[-1].text == "有方宁。" and len(model.captured) == 2
    assert len(seen) == 1 and [m.tool_call_id for m in messages if isinstance(m, ToolMessage)] == ["intake"]


def test_an_explicitly_independent_request_cannot_disappear_at_intake():
    first, second = "把所给名单排序", "核对登记编号"
    prompt = f"请分别完成两件事。{first}，再{second}。"
    with pytest.raises(ValueError, match="separately requested"):
        assess_request(prompt, [RouteGoal(task=first, need="self_contained")])
    goals = assess_request(prompt, [RouteGoal(task=first, need="self_contained", context=["请分别完成两件事。"]),
                                      RouteGoal(task=second, need="project", context=["再"])])
    assert [g.need for g in goals] == ["self_contained", "project"]


def test_answer_to_requested_field_is_input_to_the_goal():
    request, supplied = "请核对该申请的状态。", "登记号 R19。"
    decision = [RouteGoal(task=request+"\n用户补充："+supplied, need="project"),
                RouteGoal(task="用户补充："+supplied, need="project")]
    goals = assess_request(request, decision, supplements=(supplied,))
    assert [(g.id,g.text) for g in goals] == [("g1",request)]


def test_an_intake_cannot_invent_a_user_goal_or_publish_an_external_claim_without_evidence():
    task = "请确认该项申请的进度"
    goals = assess_request(task, [RouteGoal(task=task, need="public_source", answer="未经核验的结论")])
    assert goals[0].web and "answer" not in goals[0].__dict__
    with pytest.raises(ValueError):
        assess_request(task, [RouteGoal(task="额外任务", need="self_contained", answer="完成")])


def test_search_coverage_evidence_does_not_list_unrelated_news_as_topic_hits(monkeypatch):
    ledger = ResearchRun(ResearchBudgetConfig())
    batch = ledger.begin(research_id=None, binding=("owner",), goals=["交通新闻", "说明已检索的栏目"], assignment="官网查询", limits={})
    batch.task.report = {"gaps": ["交通新闻尚未核实。"]}
    monkeypatch.setattr(batch.task, "reviewed_decisions", lambda: [
        {"goal_id": "g2", "verdict": "supported", "contribution": "source_scope", "statement": title, "url": "https://example.com/news"}
        for title in ("金融会议召开", "环卫服务窗口开放")])
    answer = batch.task.partial_delivery()
    assert "交通新闻尚未核实" in answer and answer.count("https://example.com/news") == 1
    assert "金融会议" not in answer and "环卫服务" not in answer


def test_result_limits_bind_objects_across_reviews_without_dropping_fields_or_other_goals():
    ledger = ResearchRun(ResearchBudgetConfig())
    batch = ledger.begin(research_id=None, binding=("owner",), goals=["列出一个合适选项", "说明申请期限"],
                         assignment="按要求核实结果", limits={})
    task = batch.task
    url = "https://example.org/list"
    evidence = batch.source(url, "甲项符合要求。甲项的办理日期。乙项的名称。仅查到一个方向。期限为月底。")
    def claim(goal, obj, statement):
        return {"goal_id": goal, "result_item": obj, "quote": statement, "statement": statement,
                "evidence_id": evidence, "url": url, "verdict": "supported"}
    task.review_history = [{"decisions": [claim("g1", "A", "甲项符合要求"), claim("g1", "A", "甲项的办理日期")],
                            "result_limits": {"g1": 1}}]
    task.review = {"decisions": [claim("g1", "B", "乙项的名称"), claim("g1", "", "仅查到一个方向"),
                                 claim("g2", "", "期限为月底")]}
    answer = task.partial_delivery()
    assert all(value in answer for value in ("甲项符合要求", "甲项的办理日期", "期限为月底"))
    assert all(value not in answer for value in ("乙项的名称", "仅查到一个方向", "本轮已核对该来源"))
    assert "contribution" not in task.review["decisions"][0]


def test_registered_method_comes_from_project_receipt_when_standard_is_missing():
    question = "请分别核对当前项目登记的检测方法，以及演练规程 AUDIT-01 第8.6条。"
    first, second = assess_request(question, [RouteGoal(task="请分别核对当前项目登记的检测方法", need="project"),
        RouteGoal(task="以及演练规程 AUDIT-01 第8.6条。", need="standard")])
    value = accepted_delivery("项目已核对。", actions=[
        {"state": "succeeded", "operation": "project", "output_refs": {"registered_method": "impact_echo"}}])
    messages = exchange(question, value, {"operation": "delegate", "task": first.text, "user_goal_ids": ["g1"]})
    messages[0].id = "project-goals"
    messages.insert(1, AIMessage(content="", additional_kwargs={"ndt_goal_progress": {"turn": messages[0].id,
        "goals": [{"id": "g1", "text": first.text, "need": "project"}, {"id": "g2", "text": second.text, "need": "standard"}]}}))
    final = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "review", "args": {"kind": "professional",
        "goal_results": [{"goal_id": "g1", "answer": "主审核实检测方法为冲击回波法。", "source_call_ids": ["worker"]},
                         {"goal_id": "g2", "status": "gap", "answer": "第8.6条未取得原文。"}]}}])
    reply = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages, final))
    assert "冲击回波法" in reply.text and "第8.6条" in reply.text and "本轮未取得可核验原文" in reply.text
    assert [r["status"] for r in reply.additional_kwargs["ndt_delivery"]["goals"]] == ["completed", "gap"]


@pytest.mark.parametrize("summary", ["本项目没有任何已保存方案或报告，已发布分析结果为空。",
                                     "已提交分析，仍需等待结果。报告草稿无可用的已发布结果。",
                                     "缺哪些输入：\n2. 已提交并完成的分析任务——报告缺少分析结果。"])
def test_read_only_project_status_is_checked_as_a_status_not_a_document_write(summary):
    messages = exchange("核对可写入报告的已发布分析结果。", accepted_delivery(summary))
    candidate = declaration("professional", summary, "worker")
    result = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages, candidate))
    assert result.text == summary


def test_identical_locator_in_another_standard_or_edition_cannot_support_the_claim():
    goals = clause_goals("查询标准 AUDIT-01（2026版）第1.1条。")
    source = {"metadata": {"standard_number": "AUDIT-01", "edition": "2026", "number": "1.1", "page_start": 3},
              "content": "保留测点编号。"}
    for wrong in ("AUDIT-01（2024版）", "OTHER-01（2026版）"):
        reply = ground_clauses(f"{wrong}第1.1条要求记录颜色。", goals, [source])
        assert "颜色" not in reply and "保留测点编号" in reply and "第 3 页" in reply


def test_mixed_clause_spelling_ranges_and_opaque_locators_stay_bound_to_their_edition():
    goals = clause_goals("请核对 SAMPLE-01（2026版）第九至十一条、第101条、第X条和第待编条。")
    assert [g.clause for g in goals] == ["9", "10", "11", "101", "X", "待编"]
    rows = [{"metadata": {"number": number, "standard_number": "SAMPLE-01", "edition": edition}, "content": content}
            for number, edition, content in [("第十条", "2026", "记录测点。"), ("第一百零一条", "2026", "记录样件。"),
                                             ("第九条", "2024", "旧版内容。"), ("X", "2026", "占位标记。")]]
    answer = ground_clauses("已全部取得。", goals, rows)
    assert "第九条：本轮未取得" in answer and "第十一条：本轮未取得" in answer and "第X条：本轮未取得" in answer
    assert "第待编条：本轮未取得" in answer
    assert "记录测点。" in answer and "记录样件。" in answer and "旧版内容" not in answer and "占位标记" not in answer


def test_exact_clause_quote_reports_unavailable_page_or_edition_as_partial():
    question = "请核对 SAMPLE-01 第十条并注明版次和页码。"
    source = {"metadata": {"standard_number": "SAMPLE-01", "number": "第十条"}, "content": "记录测点。"}
    packet = accepted_delivery("记录测点。", actions=[{"operation": "read_public_standard", "state": "succeeded"}])
    packet["knowledge_evidence"] = {"status": "available", "sources": [source]}
    action = {"operation": "delegate", "expert": "ndt-standards-expert", "task": question}
    final = asyncio.run(deliver(FormalDraftDelegationMiddleware(), exchange(question, packet, action),
                                declaration("professional", "第10条：记录测点。", "worker")))
    assert final.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "partial"
    assert all(text in final.text for text in ("第十条", "记录测点。", "版本待核", "页码待核"))


def test_split_citation_requirement_is_checked_for_its_own_standard_goal():
    first, requirement, second = "核对 SAMPLE-01 第1.1条", "标注页码", "解释术语边界"
    source = {"metadata": {"standard_number": "SAMPLE-01", "number": "1.1"}, "content": "保留测点编号。"}
    packet = accepted_delivery(source["content"], actions=[{"operation": "read_public_standard", "state": "succeeded"}])
    packet["knowledge_evidence"] = {"status": "available", "sources": [source]}
    messages = exchange(f"{first}；{requirement}；{second}", packet,
                        {"operation": "delegate", "task": first, "user_goal_ids": ["g1"]})
    messages[0].id = "citation-turn"
    messages.insert(1, AIMessage(content="", additional_kwargs={"ndt_goal_progress": {"turn": "citation-turn", "goals": [
        {"id": "g1", "text": first, "need": "standard", "context": [requirement],
         "delivery_requirements": [{"kind": "citation", "text": requirement}]},
        {"id": "g2", "text": second, "need": "self_contained"},
    ]}}))
    candidate = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "review", "args": {
        "kind": "professional", "goal_results": [
            {"goal_id": "g1", "answer": source["content"], "source_call_ids": ["worker"]},
            {"goal_id": "g2", "status": "gap"},
        ]}}])
    final = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages, candidate))
    first_result = final.additional_kwargs["ndt_delivery"]["goals"][0]
    assert first_result["status"] == "partial" and "页码待核" in first_result["answer"]


def test_lead_grounds_a_slash_qualified_standard_and_corpus_source_page():
    question = "只查本地知识库：JTG/T H21—2011《公路桥梁技术状况评定标准》第1.0.3条规定采用什么方法？请引用原文并标注来源页码，仅解释这个版本。"
    goal, = clause_goals(question)
    assert goal.standard == "JTG/TH21-2011"
    source = {"metadata": {"standard_number": "JTG/T H21", "edition": "2011", "number": "1.0.3"},
              "location": {"source_page": 6}, "content": "测试用已核验摘录。"}
    wrong_edition = {**source, "metadata": {**source["metadata"], "edition": "2020"}}
    assert goal.sources([wrong_edition, source]) == [source]
    assert not goal.missing_location(source)
    packet = accepted_delivery(source["content"], actions=[{"operation": "read_public_standard", "state": "succeeded"}])
    packet["knowledge_evidence"] = {"status": "available", "sources": [source]}
    action = {"operation": "delegate", "expert": "ndt-standards-expert", "task": question}
    final = asyncio.run(deliver(FormalDraftDelegationMiddleware(), exchange(question, packet, action),
                                declaration("professional", source["content"], "worker")))
    assert final.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "completed"
    assert "第 6 页" in final.text and source["content"] in final.text


def test_inserted_article_cannot_be_fulfilled_with_the_parent_article():
    goals = clause_goals("请核对第十条之一，不用注明版本和页码。")
    parent = {"metadata": {"number": "10"}, "content": "母条原文。"}
    addition = {"metadata": {"number": "第10条之1"}, "content": "增补条文。"}
    goal, = goals
    assert goal.sources([parent, addition]) == [addition]
    assert not goal.want_edition and not goal.want_page
    assert "第十条之一：本轮未取得" in ground_clauses("第10条：母条原文。", goals, [parent])


def test_same_clause_across_editions_and_omitted_supported_clause_remain_visible():
    goals = clause_goals("核对 AUDIT-01（2024版）第1.1条与2026版第1.1条。")
    assert [g.edition for g in goals] == ["2024", "2026"]
    sources = [{"metadata": {"standard_number": "AUDIT-01", "edition": g.edition, "number": g.clause},
                "content": f"{g.edition}版的原文"} for g in goals]
    text = ground_clauses("第1.1条已核对。", goals, sources)
    assert all(row["content"] in text for row in sources)
    extra = {"metadata": {"standard_number": "AUDIT-01", "edition": "2026", "number": "8.6"}, "content": "保留校准记录。"}
    text = ground_clauses("第1.1条已核对。", clause_goals("核对 AUDIT-01 第1.1条和第8.6条。"), [sources[1], extra])
    assert "保留校准记录" in text and "2026版的原文" in text


def test_clarification_uses_the_actual_field_and_choice_before_testing_for_a_new_request():
    original = HumanMessage(content="选择后再处理。")
    question = {"name": "ask_clarification", "id": "choice",
                "args": {"question": "采用哪个流程？", "options": ["请查询本地材料", "稍后处理"]}}
    messages = [original, AIMessage(content="", tool_calls=[question]),
                ToolMessage(name="ask_clarification", content="选择流程", tool_call_id="choice"),
                AIMessage(name="ask_clarification", content="选择流程")]
    assert research_question([*messages, HumanMessage(content="请查询本地材料")]).startswith(original.text)
    fresh = "48加27等于多少？"
    assert research_question([*messages, HumanMessage(content=fresh)]) == fresh


def test_research_fallback_only_keeps_verified_local_answers_from_the_active_turn(monkeypatch):
    ledger = ResearchRun(ResearchBudgetConfig())
    gate = ResearchMiddleware(ledger, lead=True)
    first = HumanMessage(id="first", content="先算再查")
    local = AIMessage(content="", additional_kwargs={"ndt_goal_progress": {"turn": "first", "answers": {"g1": "未经核实的旧答案"}}})
    gap = "天气缺少来源。"
    monkeypatch.setattr(ledger, "unreviewed_delivery", lambda: gap)
    failed = AIMessage(content="候选答案", additional_kwargs={"ndt_delivery_failed": True})
    for history in ([first, local], [first, local, HumanMessage(id="second", content="新问题")]):
        update = asyncio.run(gate.aafter_agent({"messages": [*history, failed]}, SimpleNamespace(context={})))
        assert update["messages"][-1].text == gap
    accepted = {"goals": [{"answer": "102 mm", "status": "completed", "source_call_ids": ["worker"]},
                          {"answer": "主审保留缺口。", "status": "gap", "source_call_ids": []}]}
    reviewed = AIMessage(content="102 mm\n\n主审保留缺口。", additional_kwargs={"ndt_delivery": accepted})
    assert asyncio.run(gate.aafter_agent({"messages": [first, local, reviewed]}, SimpleNamespace(context={}))) is None


def test_server_authored_research_gap_replaces_discarded_delivery_status(monkeypatch):
    ledger = ResearchRun(ResearchBudgetConfig())
    monkeypatch.setattr(ledger, "unreviewed_delivery", lambda: "今日公告尚无已核实结果。")
    middleware = ResearchMiddleware(ledger, lead=True)
    failed = AIMessage(content="候选答复未通过", additional_kwargs={"ndt_delivery_failed": True})
    state = {"messages": [HumanMessage(content="查今日公告"), failed]}
    result = asyncio.run(middleware.aafter_agent(state, SimpleNamespace(context={})))["messages"][-1]
    assert result.text == "今日公告尚无已核实结果。" and result.additional_kwargs["research_delivery_gated"]
    assert "ndt_delivery_failed" not in result.additional_kwargs
    for signal in ("deerflow_error_fallback", "loop_termination", "refusal", "safety_termination"):
        state["messages"][-1] = failed.model_copy(update={"additional_kwargs": {signal: True}})
        assert asyncio.run(middleware.aafter_agent(state, SimpleNamespace(context={}))) is None
