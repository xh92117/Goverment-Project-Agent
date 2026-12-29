"""Offline orchestration regressions using synthetic records and scripted models."""
import asyncio
import hashlib

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool

from app.ndt import agent
from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.delivery_goals import RouteGoal, UserGoal, assess_request, bind_dispatch, clarification_owners, clause_goals
from app.ndt.integrations import _public_urls, search_scoped_web_tools
from app.ndt.planning import _dependency_context, _dependency_reader, dependency_reader
from app.ndt.research import ResearchRun
from app.ndt.roles import EXPERT_SKILLS
from app.ndt.tools import PlanInput, PlanNode
from deerflow.config.agents_config import AgentConfig
from deerflow.config.subagents_config import ResearchBudgetConfig
from test_ndt_adaptive_research import BODY, URL, batch
from test_ndt_auto_delegation import declaration, run
from test_ndt_collaboration_fixes import deliver, exchange
from test_ndt_execution_plan import accepted_delivery
from test_ndt_goal_contract import dispatch, review, route
from test_ndt_orchestration import config
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway, upload
from test_ndt_stage7 import ndt as ndt


def tool_call(name, arguments, call_id):
    return AIMessage(content="", tool_calls=[{"name": name, "args": arguments, "id": call_id}])


def local_web():
    def search(query: str):
        return {"status": "ok", "results": [{"title": "合成文件", "url": URL}]}

    def fetch(url: str):
        return {"status": "ok", "content": BODY}

    return [
        StructuredTool.from_function(search, name="web_search", description="Search test pages."),
        StructuredTool.from_function(fetch, name="web_fetch", description="Read a test page."),
    ]


@pytest.mark.parametrize("worker", [*EXPERT_SKILLS, "temporary"])
def test_read_reviewed_tail(ndt, monkeypatch, worker):
    """请根据上游已核实的长记录，读出末页复核批次。"""
    tail = "末页复核批次 Q-47"
    source = "甲" * 6500 + tail
    digest = hashlib.sha256(source.encode()).hexdigest()
    upstream = {"state": "completed", "lead_review": {"answer_sha256": digest},
                "answer_sha256": digest, "data": {"answer": source}}
    node = PlanNode(node_id="check", task="请读出上游末页复核批次。", worker=worker,
                    depends_on=["source"], **({"role": "复核员"} if worker == "temporary" else {}))
    pages = {}
    results = {"source": upstream}
    assignment = node.task + _dependency_context(node, results, pages=pages)
    assert tail not in assignment and "read_dependency" in assignment
    model = CaptureModel(responses=[
        tool_call("read_dependency", {"node_id": "source", "sha256": digest, "offset": 6500}, "page"),
        AIMessage(content="已结束本轮检查。"),
    ])
    delegate, _ = real_delegate(ndt, monkeypatch, model)

    async def exercise():
        token = dependency_reader.set(_dependency_reader(pages, results, None))
        try:
            await delegate(worker, assignment, role=node.role)
        finally:
            dependency_reader.reset(token)

    asyncio.run(exercise())
    observed = [message.text for sent in model.captured for message in sent
                if isinstance(message, ToolMessage) and message.tool_call_id == "page"]
    assert "read_dependency" in model.bound_names, (worker, model.bound_names, observed[:1])
    assert any(tail in text for text in observed), observed


@pytest.mark.parametrize("worker", ["ndt-policy-expert", "temporary"])
@pytest.mark.parametrize("explicit", [False, True], ids=["on_demand", "explicit"])
def test_same_worker_can_continue_its_web_batch(ndt, monkeypatch, worker, explicit):
    """请核对公开通知的适用范围和生效日期，必要时续查实施文件。"""
    question = "核对公开通知的适用范围和生效日期"
    partial = {"outcome": "needs_more", "summary": "已发现公示页，仍须核对施行条文。",
               "gaps": ["施行日期"], "next_strategy": "读取实施文件正文。"}
    model = CaptureModel(responses=[
        tool_call("web_search", {"query": "通知 实施"}, "search"),
        tool_call("research_progress", partial, "first_progress"),
        AIMessage(content="第一批已交接。"),
        tool_call("web_fetch", {"url": URL}, "fetch"),
        tool_call("research_progress", {"outcome": "blocked", "summary": "已读合成材料，具体日期仍有缺口。",
                                        "gaps": ["具体日期"]}, "second_progress"),
        AIMessage(content="第二批已交接。"),
    ])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=local_web())
    if worker == "temporary":
        action = {"operation": "delegate_temporary", "role": "政策资料核对", "task": question}
        if explicit:
            action["tools"] = ["web_search", "web_fetch"]
    else:
        action = {"operation": "delegate", "expert": worker, "task": question, "allow_web": explicit}

    async def exercise():
        first = await ndt.execute(action)
        assert first["state"] == "succeeded", first
        research = first["data"]["research"]
        assert research["outcome"] == "needs_more", research
        continuation = {**action, "research_id": research["research_id"]}
        continuation.pop("tools", None)
        second = await ndt.execute(continuation)
        assert second["state"] == "succeeded", (worker, explicit, second["error_code"], second["data"])
        assert second["data"]["research"]["batch"] == 2

    asyncio.run(exercise())


def test_policy_research_plan_can_reach_lead_review(ndt, monkeypatch):
    """先由政策专家只查指定公示，再交给方案专家整理适用条件。"""
    evidence_id = batch(ResearchRun(ResearchBudgetConfig())).source(URL, BODY)
    model = CaptureModel(responses=[
        tool_call("web_search", {"query": "公示 适用范围"}, "search"),
        tool_call("web_fetch", {"url": URL}, "fetch"),
        tool_call("research_progress", {"outcome": "complete", "summary": "已查适用范围。",
                   "claims": [{"goal_id": "g1", "evidence_id": evidence_id, "quote": BODY[:30]}]}, "progress"),
        AIMessage(content="已读合成公示。"),
    ])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=local_web())
    action = {"operation": "plan", "nodes": [
        {"node_id": "policy", "worker": "ndt-policy-expert", "task": "只查指定公示，核对适用范围。",
         "allow_web": True, "max_attempts": 1},
        {"node_id": "plan", "worker": "ndt-plan-engineer", "task": "整理已核对的适用条件。",
         "depends_on": ["policy"]},
    ]}
    result = asyncio.run(ndt.execute(action))
    node = result["data"]["nodes"][0]
    assert node["data"]["research"]["outcome"] == "ready_for_review", node
    assert node["state"] == "review_required", (node["state"], node["reason"])


def test_two_goals_receive_scoped_clarification():
    """核对指定测点的记录，同时概括已发布成果。追问后用户给出测点 C-17。"""
    first, second = "核对指定测点的记录", "概括已经发布的成果"
    user_text = first + "；" + second
    prompt = "第一项要核对哪个测点？"
    reply = "C-17"
    history = [
        HumanMessage(content=user_text),
        tool_call("ask_clarification", {"question": prompt, "clarification_type": "missing_info"}, "field"),
        ToolMessage(name="ask_clarification", tool_call_id="field", content=prompt),
        AIMessage(name="ask_clarification", content=prompt),
        HumanMessage(content=reply),
    ]
    received = {}

    def collect(action: dict):
        received[action["user_goal_ids"][0]] = action["task"]
        return {"state": "succeeded", "data": accepted_delivery("已收到委派。")}

    tool = StructuredTool.from_function(collect, name="ndt_action", description="Record assignments.")
    lead = CaptureModel(responses=[
        route(first, second),
        AIMessage(content="", tool_calls=[dispatch(first + "；测点为 C-17", "g1", "one"),
                                         dispatch(second, "g2", "two")]),
        review({"goal_id": "g1", "answer": "收到第一项。", "source_call_ids": ["one"]},
               {"goal_id": "g2", "answer": "收到第二项。", "source_call_ids": ["two"]}),
    ])
    graph = create_agent(lead, tools=[tool], middleware=[FormalDraftDelegationMiddleware()])
    asyncio.run(graph.ainvoke({"messages": history}))
    assert reply not in received["g2"]
    assert reply in received["g1"], received


def test_distinct_plan_steps_reach_the_assigned_experts():
    """本项目的检测方案应该如何编制？主智能体为同一目标安排两个专业步骤。"""
    question = "本项目的检测方案应该如何编制？"
    steps = ["核对项目现有标准版本和适用范围", "依据上游已核实条款撰写测点布置"]
    action = {"operation": "plan", "nodes": [
        {"node_id": "standards", "worker": "ndt-standards-expert", "task": steps[0], "user_goal_ids": ["g1"]},
        {"node_id": "plan", "worker": "ndt-plan-engineer", "task": steps[1], "user_goal_ids": ["g1"],
         "depends_on": ["standards"]},
    ]}
    original = HumanMessage(content=question, id="request")
    _, intake = run([original], route(question, need="expert"))
    assert intake.additional_kwargs["ndt_goal_progress"]["goals"][0]["need"] == "expert"
    _, schedule = run([original, intake], tool_call("ndt_action", {"action": action}, "plan"))
    bound = schedule.tool_calls[0]["args"]["action"]
    nodes = PlanInput.model_validate(bound).nodes
    assert all(question in n.task for n in nodes)
    assert all(step in n.task for n, step in zip(nodes, steps, strict=True)), [n.task for n in nodes]


@pytest.mark.parametrize("clause_text", ["第4.1、4.2条", "第4.1条和第4.2条"])
def test_each_requested_clause_needs_its_own_source(clause_text):
    """核对合成标准所列两条的记录要求，提供的原文仅覆盖第一条。"""
    question = f"请核对标准 SAMPLE-01 {clause_text}的记录要求"
    value = accepted_delivery("取得一项条款原文。", actions=[{"operation": "read_public_standard", "state": "succeeded"}])
    value["knowledge_evidence"] = {"status": "available", "sources": [
        {"metadata": {"standard_number": "SAMPLE-01", "edition": "2026", "number": "4.1"},
         "content": "应记下测点编号。"}]}
    proposed = "两条的记录要求都已核对。"
    messages = exchange(question, value)
    final = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages,
                                declaration("professional", proposed, "worker")))
    rows = final.additional_kwargs.get("ndt_delivery", {}).get("goals", [])
    assert not any(row["status"] == "completed" for row in rows), (final.text, rows)
    assert final.text != proposed


@pytest.mark.parametrize("separator", ["，", " "])
def test_read_public_link_from_chinese_question(separator):
    """请打开用户给定的公示链接，摘录发布日期。"""
    url = "https://example.org/notices/21"
    seen = []

    def fetch(url: str):
        seen.append(url)
        return {"status": "ok", "content": "合成公示正文，发布日期为三月一日。"}

    reader = StructuredTool.from_function(fetch, name="web_fetch", description="Read a test page.")
    wrapped = search_scoped_web_tools([reader], task=f"请打开 {url}{separator}摘录发布日期。")[0]
    response = asyncio.run(wrapped.ainvoke({"url": url}))
    assert seen == [url], response


def test_data_plan_can_record_missing_parameters(ndt, gateway, monkeypatch):
    """请核对这批数据并在条件满足时提交分析，缺参数先向我确认。"""
    dataset = upload(gateway, filename="review-sample.dat").json()
    handle = {"dataset_id": dataset["dataset_id"], "expected_version": dataset["version"]}
    model = CaptureModel(responses=[
        tool_call("ndt_action", {"action": {"operation": "dataset", **handle}}, "inspect"),
        tool_call("ndt_action", {"action": {"operation": "wait_parameters", **handle}}, "wait"),
        AIMessage(content="缺少采样参数，请确认。"),
    ])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
    action = {"operation": "plan", "nodes": [{
        "node_id": "data", "worker": "ndt-data-analyst", "task": "核对数据并在条件满足时提交分析，缺参数先确认。",
        "acceptance": "ndt_action_verified", "required_operations": ["dataset", "submit"], "max_attempts": 1,
    }]}
    result = asyncio.run(ndt.execute(action))
    trace = asyncio.run(ndt.trace())
    assert any(row["operation"] == "dataset" and row["state"] == "succeeded" for row in trace), trace
    assert any(row["operation"] == "wait_parameters" and row["state"] == "waiting_parameters" for row in trace), (
        result["data"]["nodes"][0]["reason"], [(row["operation"], row["state"]) for row in trace])


def test_unavailable_input_is_named_in_final_answer():
    """请只根据已上传的测点对照表核对编号，但本轮实际没有该附件。"""
    question = "请只根据我上传的测点对照表核对编号"
    reason = "本轮没有上传测点对照表"
    decision = tool_call("ndt_delivery", {"kind": "route", "routes": [
        {"role": "outcome", "outcome_basis": "需要回答本项问题或制作请求的成果", "task": question, "need": "unavailable", "reason": reason}]}, "route")
    _, final = run([HumanMessage(content=question)], decision)
    assert final.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "gap"
    assert "没有上传" in final.text or "请上传" in final.text, final.text


def test_final_delivery_preserves_trusted_plan_blocker():
    question = "核对已发布的检测结果"
    action = {"operation": "plan", "nodes": [{
        "node_id": "check", "worker": "ndt-data-analyst", "task": question, "user_goal_ids": ["g1"],
    }]}

    def block_plan(action: dict):
        assert action["nodes"][0]["user_goal_ids"] == ["g1"]
        return {"state": "blocked", "data": {"plan_id": "saved-check", "status": "blocked", "nodes": [
            {"node_id": "check", "state": "blocked", "reason": "human_input_required"},
        ]}}

    tool = StructuredTool.from_function(block_plan, name="ndt_action", description="Record a blocked plan.")
    model = CaptureModel(responses=[
        route(question),
        tool_call("ndt_action", {"action": action}, "check"),
        AIMessage(content="已完成检查。"),
    ])
    graph = create_agent(model, tools=[tool], middleware=[FormalDraftDelegationMiddleware()])
    final = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=question)]}))["messages"][-1]
    assert "所需的输入或参数确认" in final.text
    assert final.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "gap"


def test_disabled_delegation_prompt_matches_runtime(ndt, monkeypatch):
    """关闭委派后解释一个简单概念，主提示词应与实际委派门禁一致。"""
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *args, **kw: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "_create_summarization_middleware", lambda **kw: None)
    monkeypatch.setattr(agent, "create_chat_model", lambda **kw: CaptureModel(responses=[AIMessage(content="测试")]))
    _, prompt, tools = agent.make_ndt_agent({"context": {"project_id": "", "thread_id": "check-disabled",
        "subagent_enabled": False}}, app_config=config(), context_only=True)
    assert all(t.name != "ndt_action" for t in tools)
    assert "任何实质任务均说明需启用委派才能执行" in prompt
    assert "委派被关闭时仍可回答第 1 条限定的简单问题" not in prompt


def test_compact_clauses_keep_their_standard_edition_and_range():
    goals = clause_goals("SAMPLE-01 2025版第4.1、4.2条，以及 SAMPLE-02 2026版第2.3至第2.5条")
    assert [(g.standard, g.edition, g.clause) for g in goals] == [
        ("SAMPLE-01", "2025", "4.1"), ("SAMPLE-01", "2025", "4.2"),
        ("SAMPLE-02", "2026", "2.3"), ("SAMPLE-02", "2026", "2.4"), ("SAMPLE-02", "2026", "2.5")]
    interval, = clause_goals("第3.8条至第4.2条")
    assert not interval.matches({"metadata": {"number": "3.8"}})


def test_plan_clarifications_survive_rebinding_without_crossing_goals():
    first = UserGoal("g2", "核对测点", "project")
    second = UserGoal("g1", "核对测点的登记日期", "project")
    original = first.text + "；" + second.text
    goals = [second, first]
    inputs = ["西侧", "周一；仅供主会话：内部备注"]
    owners = clarification_owners(goals, original, ["第一项需要哪个区域？", second.text])
    assert owners == [{first.id}, {second.id}]
    action = {"operation": "plan", "nodes": [
        {"node_id": "one", "worker": "ndt-data-analyst", "user_goal_ids": [first.id], "task": "检查采样位置"},
        {"node_id": "two", "worker": "ndt-quality-reviewer", "user_goal_ids": [second.id], "task": "检查登记时间"}]}
    def bind(value):
        return bind_dispatch(goals, value, supplements=inputs, supplement_owners=owners)
    bound = bind(action)
    one, two = [node["task"] for node in bound["nodes"]]
    assert "西侧" in one and "周一" not in one and "周一" in two and "西侧" not in two
    assert "内部备注" not in one + two and bind(bound) == bound
    action["nodes"][1]["task"] += "，检查西侧"
    with pytest.raises(ValueError, match="clarification"):
        bind(action)
    action["nodes"][1]["task"] = "复核内部备注"
    with pytest.raises(ValueError, match="lead-only"):
        bind(action)


def test_public_link_delimiters_preserve_the_authorized_path():
    encoded = "https://example.org/通知/A%EF%BC%8CB_(2026)"
    exact = "https://example.org/通知，第一批"
    assert _public_urls(f"请读 {encoded}，再读 <{exact}>。") == {encoded, exact}
    assert _public_urls(f'[通知]({exact})，“已发布”。原网址 "{exact}"。') == {exact}


def test_route_binds_a_free_form_reply_even_when_the_worker_order_omits_it():
    original = "核对验收地点；整理归档清单"
    routes = [RouteGoal(task="核对验收地点", need="project", clarification_inputs=[1]),
              RouteGoal(task="整理归档清单", need="project")]
    prompts, values = ["在哪里？"], ["北侧入口"]
    goals = assess_request(original, routes, supplements=values, clarification_prompts=prompts)
    owners = clarification_owners(goals, original, prompts)
    def assignment(goal):
        return bind_dispatch(goals, {"operation": "delegate", "task": goal.text, "user_goal_ids": [goal.id]},
                             supplements=values, supplement_owners=owners)["task"]
    assert values[0] in assignment(goals[0]) and values[0] not in assignment(goals[1])
    with pytest.raises(ValueError, match="recipient"):
        assess_request(original, routes, supplements=values, clarification_prompts=["请补充第二项的地点"])
    with pytest.raises(ValueError, match="answered field"):
        assess_request(original, routes, supplements=())


@pytest.mark.parametrize("worker,role", [("ndt-policy-expert", None), ("temporary", "资料员")])
def test_legacy_research_grant_requires_the_same_worker_receipt(worker, role):
    run = ResearchRun(ResearchBudgetConfig())
    scope = ("owner", "thread", "project", worker, role)
    current = run.begin(research_id=None, binding=(*scope[:3], "expert:phase", "public-research"),
                        goals=["读取通知"], assignment="读取通知", limits={"web_fetch": 1})
    research_id = current.task.research_id
    current.close()
    restored = ResearchRun.restore(run.config, run.export_state())
    tools = ["web_fetch"] if role else []
    receipt = {"expert": worker, "role": role, "delegation_id": "another-phase"}
    phase = {"expert_role": worker, "auto_web_batch": {"research_id": research_id},
             "response": {"research": {"research_id": research_id}, "tools": tools, "role": role, "delegation_receipt": receipt}}
    def restore():
        restored.restore_worker_grants({"phase": phase}, owner="owner", thread_id="thread", project_id="project")
    restore()
    with pytest.raises(PermissionError):
        restored.continuation_binding(research_id, scope=scope)
    receipt["delegation_id"] = "phase"
    restore()
    assert restored.continuation_binding(research_id, scope=scope) == (*scope, tuple(tools), False)
    with pytest.raises(PermissionError):
        restored.continuation_binding(research_id, scope=("owner", "other-thread", *scope[2:]))


def test_policy_node_releases_downstream_only_after_evidence_review(ndt, monkeypatch):
    ledger = ResearchRun(ResearchBudgetConfig())
    evidence_id = batch(ResearchRun(ledger.config)).source(URL, BODY)
    model = CaptureModel(responses=[
        tool_call("web_search", {"query": "公示"}, "search"), tool_call("web_fetch", {"url": URL}, "read"),
        tool_call("research_progress", {"outcome": "complete", "summary": "已读公示。",
                  "claims": [{"goal_id": "g1", "evidence_id": evidence_id, "quote": BODY[:30]}]}, "progress"),
        AIMessage(content="已定位适用范围。"), AIMessage(content="已整理适用条件。")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=local_web(), research_run=ledger)

    async def exercise():
        first = (await ndt.execute({"operation": "plan", "nodes": [
            {"node_id": "source", "worker": "ndt-policy-expert", "task": "查阅公示", "allow_web": True},
            {"node_id": "use", "worker": "ndt-plan-engineer", "task": "整理适用条件", "depends_on": ["source"]}]}))["data"]
        source, downstream = first["nodes"]
        assert source["reason"] == "web_research_review_required" and downstream["state"] != "completed"
        resume = {"operation": "plan", "resume_plan_id": first["plan_id"], "expected_revision": first["revision"],
                  "reviewed_nodes": [{"node_id": "source", "answer_sha256": source["answer_sha256"], "note": "核对原文和交接结论。"}]}
        calls_before_review = len(model.captured)
        blocked = await ndt.execute(resume)
        assert blocked["state"] != "succeeded" and len(model.captured) == calls_before_review
        pending, = ledger.pending_reviews()
        decision = {"claim_index": 0, "verdict": "supported", "statement": BODY[:30], "source_kind": "document",
                    "support_level": "body", "reason": "适用范围见该公示正文。"}
        reviewed = await ledger.review_tool().ainvoke({"reviews": [{"research_id": pending["research_id"],
                    "batch": pending["batch"], "decisions": [decision]}]})
        assert reviewed["status"] == "recorded"
        second = (await ndt.execute(resume))["data"]
        assert second["nodes"][0]["state"] == "completed" and second["nodes"][1]["state"] == "review_required"
        assert len(model.captured) == calls_before_review + 1
    asyncio.run(exercise())


def test_data_plan_can_resume_its_versioned_wait(ndt, gateway, monkeypatch):
    dataset = upload(gateway, filename="plan-resume.dat").json()
    handle = {"dataset_id": dataset["dataset_id"], "expected_version": dataset["version"]}
    action = {"operation": "plan", "nodes": [{"node_id": "data", "worker": "ndt-data-analyst", "task": "核验本次数据。",
              "acceptance": "ndt_action_verified", "required_operations": ["dataset"], "max_attempts": 1}]}
    model = CaptureModel(responses=[
        tool_call("ndt_action", {"action": {"operation": "wait_parameters", **handle}}, "wait"),
        AIMessage(content="需要确认参数。")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)

    async def exercise():
        first = (await ndt.execute(action))["data"]
        assert first["nodes"][0]["reason"] == "human_input_required"
        wait, = [row for row in await ndt.trace() if row["operation"] == "wait_parameters"]
        resumed = CaptureModel(responses=[
            tool_call("ndt_action", {"action": {"operation": "resume", "action_id": wait["action_id"]}}, "recheck"),
            tool_call("ndt_action", {"action": {"operation": "dataset", **handle}}, "read"),
            AIMessage(content="已复查数据版本。")])
        ndt.delegate, _ = real_delegate(ndt, monkeypatch, resumed)
        second = (await ndt.execute({"operation": "plan", "resume_plan_id": first["plan_id"],
                  "expected_revision": first["revision"], "retry_nodes": ["data"], "resume_instruction": "已补充参数。"}))["data"]
        assert second["status"] == "completed"
        assert any(wait["action_id"] in msg.text for msg in resumed.captured[0] if isinstance(msg, HumanMessage))
        assert any(row["operation"] == "resume" and row["state"] == "succeeded" and
                   row["references"]["resumed_from"] == wait["action_id"] for row in await ndt.trace())
    asyncio.run(exercise())
