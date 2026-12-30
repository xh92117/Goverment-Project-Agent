"""Regression cases for user-turn routing, delivery provenance and dependency handoffs."""
import asyncio
import hashlib
import json

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from app.ndt.worker_context import WorkerExecutionContext
from test_ndt_auto_delegation import TOOL, declaration, intake_decision, record_handoffs, request, text_worker
from test_ndt_execution_plan import accepted_delivery, delivery
from test_ndt_final_delivery import execute
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.delegation import DelegationExecutionError, DelegationRegistry
from app.ndt.planning import PlanStore, execute_persisted_plan, execute_plan
from app.ndt.research import ResearchMiddleware, ResearchRun
from app.ndt.tools import PlanInput, PlanNode
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE, research_question
from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
from deerflow.config.subagents_config import ResearchBudgetConfig
from deerflow.runtime.runs.schemas import RunStatus
from deerflow.tools.builtins import ask_clarification_tool


def call(action, key="worker"):
    return AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": key, "args": {"action": action}}])


def exchange(question, worker, action=None):
    return [HumanMessage(content=question), call(action or {"operation": "delegate", "task": question}),
            ToolMessage(content=json.dumps({"state": "succeeded", "data": worker}, ensure_ascii=False), name="ndt_action", tool_call_id="worker")]


async def deliver(middleware, messages, answer):
    await record_handoffs(middleware, messages)
    return (await middleware.awrap_model_call(request(messages), lambda _: asyncio.sleep(0, result=ModelResponse(result=[answer])))).result[-1]


@pytest.mark.parametrize("recover", [False, True])
def test_one_route_correction_is_charged_and_failed_delivery_is_visible(recover):
    calls = []

    async def worker(action: dict):
        calls.append(action)
        return {"state": "succeeded", "data": accepted_delivery("3 个，102 mm，4 mm")}

    bad = declaration("general", "无依据的结论")
    responses = [bad, call({"operation": "delegate", "expert": "ndt-data-analyst", "task": "请处理这组读数。"}),
                 declaration("professional", "3 个，102 mm，4 mm", "worker")] if recover else [bad, bad]
    model = CaptureModel(responses=responses)
    ledger = ResearchRun(ResearchBudgetConfig())
    graph = create_agent(model, tools=[StructuredTool.from_function(coroutine=worker, name="ndt_action", description="Worker")],
        middleware=[ResearchMiddleware(ledger, lead=True), FormalDraftDelegationMiddleware(ledger, mode="analysis")])
    record, trace = asyncio.run(execute(graph, messages=[HumanMessage(content="请处理这组读数。")]))
    assert record.status == (RunStatus.success if recover else RunStatus.error)
    assert len(calls) == int(recover)
    assert ledger.snapshot()["model_calls"] == len(model.captured) == (3 if recover else 2)
    assert ("102 mm" in record.last_ai_message) is recover
    assert "无依据的结论" not in str(trace["entries"])


def test_clarification_owns_this_turn_and_next_reply_retains_assignment():
    ask = {"name": "ask_clarification", "id": "city", "args": {"question": "哪个城市？", "clarification_type": "missing_info"}}
    mixed = AIMessage(content="擅自猜测", tool_calls=[*call({"operation": "delegate_temporary"}).tool_calls, ask])
    model = CaptureModel(responses=[mixed, AIMessage(content="多余回答")])
    graph = create_agent(model, tools=[TOOL, ask_clarification_tool],
                         middleware=[FormalDraftDelegationMiddleware(web_search_enabled=True), ClarificationMiddleware()])
    original = "明天的天气怎么样？先问我城市。"
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=original)]}))["messages"]
    assert len(model.captured) == 1 and messages[-1].name == "ask_clarification"
    assert [m.name for m in messages if isinstance(m, ToolMessage)] == ["ask_clarification"]
    assert research_question([*messages, HumanMessage(content="上海")]) == original + "\n用户补充：上海"
    assert research_question([*messages, HumanMessage(content="换个问题，48 加 27 是多少？")]).startswith("换个问题")


def test_explicit_single_field_clarification_keeps_authored_scope():
    from test_ndt_orchestrator_graph import build

    seen = []
    model, graph = build([AIMessage(content="", tool_calls=[{
        "name": "route_request", "id": "floor", "args": {"mode": "clarify", "question": "请告诉我楼层。"},
    }])], seen)
    original = "起草一份场地使用申请。我还没告诉你楼层，请先只问我楼层，等我回复后再写申请。不要保存。"
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=original)]}))["messages"]
    assert len(model.captured) == 1 and model.bindings == [["route_request"]] and not seen
    assert [m.name for m in messages if isinstance(m, ToolMessage)] == ["ask_clarification"]
    ask, = messages[-3].tool_calls
    assert ask["args"] == {"question": "请告诉我楼层。", "clarification_type": "missing_info"}
    assert messages[-2].tool_call_id == ask["id"] and messages[-1].text == "需要补充信息：请告诉我楼层。"
    assert research_question([*messages, HumanMessage(content="三层")]) == original + "\n用户补充：三层"


@pytest.mark.parametrize("prompt", ["上海市今天会下雨吗？", "查一下上海最新新闻", "过去24小时有什么交通新闻？"])
def test_closed_web_facts_cannot_be_delivered_as_general(prompt):
    model = CaptureModel(responses=[declaration("general", "无依据的实时事实"), intake_decision(prompt, "public_source")])
    graph = create_agent(model, tools=[TOOL], middleware=[FormalDraftDelegationMiddleware()])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=prompt)]}))["messages"]
    assert messages[-1].text == WEB_SEARCH_DISABLED_NOTICE and len(model.captured) == 2
    assert not any(isinstance(m, ToolMessage) for m in messages)


@pytest.mark.parametrize("prompt", ["什么是天气预报？", "根据以下预报解释今天的天气：上海多云。"])
def test_explaining_a_concept_or_supplied_forecast_needs_no_web(prompt):
    seen = []
    model = CaptureModel(responses=[intake_decision(prompt, "self_contained"), declaration("general", "根据题中信息解释。", "intake")])
    graph = create_agent(model, tools=[text_worker("根据题中信息解释。", seen)], middleware=[FormalDraftDelegationMiddleware()])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=prompt)]}))
    assert result["messages"][-1].text == "根据题中信息解释。" and len(model.captured) == 2
    assert len(seen) == 1 and seen[0]["tools"] == []


@pytest.mark.parametrize("wrong", ["project", "checklist"])
def test_wrong_evidence_type_does_not_grant_a_clause_or_document(wrong):
    if wrong == "project":
        question, kind = "查一下演练规程第8.6条的要求", "professional"
        value = accepted_delivery("项目登记名", actions=[{"operation": "project", "state": "succeeded", "output_refs": {}}])
    else:
        question, kind = "给我一份检测报告", "formal_document"
        value = accepted_delivery("请补交测点表")
    messages = exchange(question, value, {"operation": "delegate", "task": "列出报告所需材料"})
    answer = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages, declaration(kind, "虚构条款或正文", "worker")))
    assert answer.additional_kwargs["ndt_delivery_failed"] and "虚构" not in answer.text


@pytest.mark.parametrize(("number", "clause", "accepted"), [("AUDIT-YS-01", "1.1", True),
    ("AUDIT-YS-01", "1.10", False), ("OTHER-01", "1.1", False)])
def test_worker_must_read_the_requested_standard_and_clause(number, clause, accepted):
    text = "第1.1条要求保留波速来源。"
    value = accepted_delivery(text, actions=[{"operation": "read_public_standard", "state": "succeeded"}])
    value["knowledge_evidence"] = {"status": "available", "sources": [{"metadata": {"standard_number": number,
        "edition": "2026", "number": clause}, "content": text}]}
    messages = exchange("查询标准 AUDIT-YS-01 第1.1条", value)
    reply = asyncio.run(deliver(FormalDraftDelegationMiddleware(), messages, declaration("professional", text, "worker")))
    assert (reply.text == text) is accepted
    if not accepted:
        assert "可核验原文" in reply.text


@pytest.mark.parametrize("saved", [False, True])
def test_save_claim_requires_cited_version_and_original_body(saved):
    from deerflow.runtime.runs.worker import FinalResponseError

    block = ':::ndt-document{kind="plan"}\n# 检测方案\n对象 P-01。\n:::'
    actions = [{"operation": "draft_create", "state": "succeeded", "output_refs": {
        "deliverable_kind": "plan", "deliverable_id": "plan1", "version_id": "v1",
        "content_hash": hashlib.sha256("# 检测方案\n对象 P-01。".encode()).hexdigest()}}] if saved else []
    messages = exchange("请生成检测方案", accepted_delivery(block, actions=actions))
    proposed = "已保存方案。\n" + block.replace("P-01", "错误对象")
    result = deliver(FormalDraftDelegationMiddleware(), messages, declaration("formal_document", proposed, "worker"))
    if saved:
        assert asyncio.run(result).text == "已保存方案。\n" + block
    else:
        with pytest.raises(FinalResponseError):
            asyncio.run(result)


def test_read_only_gap_about_previous_documents_is_a_valid_status_answer():
    summary = "已完成只读核对。缺少已保存的方案版本，当前没有可写入报告的已发布分析结果。"
    messages = exchange("核对可以写进报告的已发布结果，只查状态。", accepted_delivery(summary))
    answer = asyncio.run(deliver(FormalDraftDelegationMiddleware(mode="analysis"), messages,
                                 declaration("professional", summary, "worker")))
    assert answer.text == summary


@pytest.mark.parametrize("has_version", [True, False])
def test_status_only_save_claim_uses_version_read_without_requiring_a_new_draft(has_version):
    from deerflow.runtime.runs.worker import FinalResponseError
    refs = {"deliverable_kind": "report", "deliverable_id": "r"}
    if has_version:
        refs["version_id"] = "v1"
    messages = exchange("说明保存状态", accepted_delivery("查完状态", actions=[
        {"operation": "draft_read", "state": "succeeded", "output_refs": refs}]))
    text = "已保存候选报告，尚待审核。"
    result = deliver(FormalDraftDelegationMiddleware(), messages, declaration("professional", text, "worker"))
    if has_version:
        assert asyncio.run(result).text == text
    else:
        with pytest.raises(FinalResponseError):
            asyncio.run(result)


def test_partial_web_review_delivers_only_supported_excerpts_and_gaps():
    ledger = ResearchRun(ResearchBudgetConfig())
    batch = ledger.begin(research_id=None, binding=("owner", "thread"), goals=["站点实况", "降雨预报"],
                         assignment="上海天气", limits={"web_fetch": 2})
    url = "https://example.com/observations"
    quote = "上海站地面气温为15度。"
    source = batch.source(url, quote)
    batch.task.report = {"outcome": "partial", "claims": [{}], "gaps": ["未来降雨未核实"]}
    batch.task.review = {"batch": 1, "status": "model_reviewed", "decisions": [
        {"goal_id": goal, "verdict": verdict, "url": url, "statement": statement, "evidence_id": source, "quote": quote}
        for goal, verdict, statement in [("g1", "supported", quote), ("g2", "uncertain", "一定暴雨")]]}
    batch.close()
    value = accepted_delivery("无依据的附加结论", research={"research_id": batch.task.research_id, "batch": 1})
    messages = exchange("上海今天天气怎么样？", value)
    answer = asyncio.run(deliver(FormalDraftDelegationMiddleware(ledger, web_search_enabled=True), messages,
                                 declaration("general", "无依据的附加结论")))
    assert quote in answer.text and url in answer.text and "降雨预报" in answer.text
    assert "一定暴雨" not in answer.text and "附加结论" not in answer.text
    assert answer.additional_kwargs["ndt_delivery"]["source_call_ids"] == ["worker"]


@pytest.mark.parametrize("length", [3, 4])
@pytest.mark.parametrize("first_state", ["review_required", "blocked"])
def test_transitive_blockage_preserves_independent_work(length, first_state):
    nodes = [PlanNode(node_id=f"n{i}", worker="temporary", role="reader", task=f"step {i}",
                      depends_on=[f"n{i-1}"] if i else []) for i in range(length)]
    nodes.append(PlanNode(node_id="free", worker="temporary", role="reader", task="free"))
    seen = []
    async def work(action, attempt):
        seen.append(action["task"])
        data = accepted_delivery("ok")
        if action["task"] == "step 0":
            data = delivery("等待复核") if first_state == "review_required" else {**data, "stage_outcome": "blocked"}
        return {"state": "succeeded", "data": data}
    plan = asyncio.run(execute_plan(nodes, work))
    states = {node["node_id"]: node for node in plan["nodes"]}
    assert plan["plan_id"] and plan["status"] in {"review_required", "blocked"}
    assert states["n0"]["state"] == first_state and states["free"]["state"] == "completed"
    assert sorted(seen) == ["free", "step 0"]
    assert all(states[f"n{i}"]["blocked_by"] == [f"n{i-1}"] for i in range(1, length))


@pytest.mark.parametrize("size", [2073, 9000])
def test_downstream_can_read_the_tail_after_review_and_restart(ndt, size):
    suffix = "均值 102 mm，批号 YS-418"
    source = "甲" * (size - len(suffix)) + suffix
    nodes = [PlanNode(node_id="source", worker="temporary", role="reader", task="collect"),
             PlanNode(node_id="report", worker="temporary", role="writer", task="report", depends_on=["source"])]
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    seen = []

    async def work(action, attempt):
        if action["task"] == "collect":
            return {"state": "succeeded", "data": delivery(source)}
        packet = json.loads(next(line for line in action["task"].splitlines() if line.startswith("[{")))[0]
        reader = attempt.dependency_reader
        if size <= 2100:
            assert packet["answer"] == source and reader is None
        else:
            ref = packet["read_dependency"]
            assert ref["sha256"] == hashlib.sha256(source.encode()).hexdigest()
            assert (await reader.ainvoke({"node_id": "unrelated", "sha256": ref["sha256"]}))["status"] == "unavailable"
            page = await reader.ainvoke({"node_id": "source", "sha256": ref["sha256"], "offset": size-len(suffix)})
            assert page["content"] == suffix and page["next_offset"] is None
        seen.append(suffix)
        return {"state": "succeeded", "data": accepted_delivery(suffix)}

    async def exercise():
        first = await execute_persisted_plan(PlanInput(operation="plan", nodes=nodes), store=store,
                                             execute_action=work, node_factory=PlanNode.model_validate)
        saved = await store.read(first["plan_id"])
        fresh = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
        offset, revision = 0, saved.revision
        while offset is not None:
            page = await fresh.inspect(saved.plan_id, node_id="source", offset=offset,
                                       expected_hash=hashlib.sha256(source.encode()).hexdigest(), expected_revision=revision)
            offset, revision = page["selected_node"]["delivery_page"]["next_offset"], page["revision"]
        resume = PlanInput(operation="plan", resume_plan_id=saved.plan_id, expected_revision=revision,
                           reviewed_nodes=[{"node_id":"source", "answer_sha256": hashlib.sha256(source.encode()).hexdigest(), "note":"已阅读全文并核对数据"}])
        parent = WorkerExecutionContext()
        final = await execute_persisted_plan(resume, store=fresh, execution=parent, execute_action=work, node_factory=PlanNode.model_validate)
        assert final["status"] == "completed", [(node["node_id"], node["reason"], node.get("attempts")) for node in final["nodes"]]
        assert seen == [suffix] and parent.dependency_reader is None

    asyncio.run(exercise())


def test_dependency_page_is_bound_to_the_real_assigned_expert(ndt, monkeypatch):
    source = "甲" * 6500 + "YS-418，102 mm"
    digest = hashlib.sha256(source.encode()).hexdigest()
    model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "read_dependency", "id": "tail",
        "args": {"node_id": "data", "sha256": digest, "offset": 6500}}]), AIMessage(content="YS-418，102 mm")])
    delegate, _ = real_delegate(ndt, monkeypatch, model)
    nodes = [PlanNode(node_id="data", worker="temporary", role="reader", task="data", review_answer=True),
             PlanNode(node_id="report", worker="temporary", role="writer", task="report", depends_on=["data"])]
    async def work(action, attempt):
        if action["task"] == "data":
            data = accepted_delivery(source)
        else:
            data = await delegate("temporary", action["task"], role="writer", runtime=attempt.bind())
        return {"state": "succeeded", "data": data}
    async def exercise():
        store = ndt.plan_store
        first = await execute_persisted_plan(PlanInput(operation="plan", nodes=nodes), store=store,
                                             execute_action=work, node_factory=PlanNode.model_validate)
        assert first["status"] == "review_required" and not model.captured
        offset, revision = 0, first["revision"]
        while offset is not None:
            page = await store.inspect(first["plan_id"], node_id="data", offset=offset,
                                       expected_hash=digest, expected_revision=revision)
            offset, revision = page["selected_node"]["delivery_page"]["next_offset"], page["revision"]
        return await execute_persisted_plan(PlanInput(operation="plan", resume_plan_id=first["plan_id"], expected_revision=revision,
            reviewed_nodes=[{"node_id": "data", "answer_sha256": digest, "note": "已核对整份数据和末页批号。"}]),
            store=store, execute_action=work, node_factory=PlanNode.model_validate)

    plan = asyncio.run(exercise())
    report = plan["nodes"][1]
    assert report["state"] == "review_required" and report["data"]["answer"] == "YS-418，102 mm"
    page = next(m for m in model.captured[-1] if isinstance(m, ToolMessage) and m.name == "read_dependency")
    assert json.loads(page.content)["content"] == "YS-418，102 mm"


@pytest.mark.parametrize("effect", ["read", "write", "unknown", "approval", "stop", "exception_after_write"])
def test_registry_joins_concurrent_attempts_and_retries_only_safe_read_failures(effect):
    async def exercise():
        registry = DelegationRegistry()
        started, release = asyncio.Event(), asyncio.Event()
        seen = []
        async def work():
            seen.append(True)
            started.set()
            await release.wait()
            value = {**accepted_delivery("结果"), "stage_outcome": "blocked" if len(seen) == 1 else "complete"}
            if effect in {"write", "exception_after_write"}:
                value["delegation_receipt"]["actions"] = [{"operation": "draft_update", "state": "succeeded"}]
                if effect == "exception_after_write":
                    raise DelegationExecutionError("failed after save", value["delegation_receipt"])
            elif effect == "unknown":
                value["effect_status"] = "unknown"
            elif effect == "approval":
                value["execution_status"] = "waiting_approval"
            elif effect == "stop":
                value["stage_outcome"] = "stopped"
            return value
        a = asyncio.create_task(registry.run("same", work))
        await started.wait()
        b = asyncio.create_task(registry.run("same", work))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(a, b, return_exceptions=True)
        assert len(seen) == 1
        if effect == "exception_after_write":
            with pytest.raises(DelegationExecutionError):
                await registry.run("same", work)
        else:
            retry = await registry.run("same", work)
            assert retry["delegation_receipt"]["reused"] is (effect != "read")
        assert len(seen) == (2 if effect == "read" else 1)
    asyncio.run(exercise())
