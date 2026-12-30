"""Exercise lead routing, worker execution and handover using isolated project and checkpoint stores."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_ndt_auto_delegation import declaration
from test_ndt_delegation_boundaries import app_config, call, control_for
from test_ndt_goal_contract import dispatch, review, route
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, DeliveryOnlyMiddleware
from app.ndt.roles import ORCHESTRATOR_OPERATIONS
from app.ndt.tools import NdtTools


@pytest.mark.parametrize("proposal", ["汇总本周用量", "汇总本周用量，注明计量单位。请另写排班表。"])
def test_worker_receives_the_full_user_scope_and_only_reviewed_goals_are_published(ndt, monkeypatch, proposal):
    quantity, date = "汇总本周用量，注明计量单位", "核对到货日期"
    worker = CaptureModel(responses=[AIMessage(content="共 7 kg。")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, worker)
    lead = CaptureModel(responses=[route(quantity, date), AIMessage(content="", tool_calls=[dispatch(proposal, "g1", "quantity")]),
        review({"goal_id": "g1", "answer": "用量为 7 kg。", "source_call_ids": ["quantity"]},
               {"goal_id": "g2", "status": "gap", "answer": "已于周五到货。"})])
    graph = create_agent(lead, tools=[ndt.tool(allowed_operations=ORCHESTRATOR_OPERATIONS)],
                         middleware=[FormalDraftDelegationMiddleware(operations=ndt)])
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=quantity + "；" + date)]}))
    assignment = "\n".join(m.text for m in worker.captured[0] if isinstance(m, HumanMessage))
    assert quantity in assignment and "排班表" not in assignment and date not in assignment
    final = result["messages"][-1]
    assert "7 kg" in final.text and date in final.text and "周五" not in final.text
    assert [(g["status"], g["source_call_ids"]) for g in final.additional_kwargs["ndt_delivery"]["goals"]] == [
        ("completed", ["quantity"]), ("gap", [])]


@pytest.mark.parametrize("legacy_plan", [False, True])
def test_take_over_in_another_chat_then_restart_only_the_failed_final_node(ndt, monkeypatch, tmp_path, legacy_plan):
    old_goal = "核对到货记录"
    new_goal = "请接手上次的计划，交付已核对的结果"
    goals = ("核对另外一个批次的合同金额", new_goal) if legacy_plan else (new_goal,)
    answer = "登记表记载了三件到货。"
    worker = CaptureModel(responses=[AIMessage(content=answer)])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, worker)
    second = NdtTools(ndt.datasets, ndt.sf, thread_id="receiving-chat", project_id=ndt.project_id)
    second.delegate = ndt.delegate

    def receiving_graph(model, controller, saver):
        approval = ApprovalMiddleware(controller)
        middlewares = [approval, FormalDraftDelegationMiddleware(operations=second, approval_middleware=approval)]
        if controller.state.get("delivery_only"):
            middlewares.append(DeliveryOnlyMiddleware())
        return create_agent(model, tools=[second.tool(allowed_operations=ORCHESTRATOR_OPERATIONS)],
                            middleware=middlewares, checkpointer=saver)

    async def exercise():
        path = str(tmp_path / "chats.sqlite")
        config = {"configurable": {"thread_id": second.thread_id}}
        control = await control_for(second, second.thread_id, "receiving-run", app_config())
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            start = call("ndt_action", {"action": {"operation": "plan", "nodes": [
                {"node_id": "arrival", "worker": "temporary", "role": "记录员", "task": old_goal}]}}, "start")
            first = create_agent(CaptureModel(responses=[route(old_goal), start]),
                tools=[ndt.tool(allowed_operations=ORCHESTRATOR_OPERATIONS)],
                middleware=[FormalDraftDelegationMiddleware(operations=ndt)], checkpointer=saver, interrupt_after=["tools"])
            out = await first.ainvoke({"messages": [HumanMessage(content=old_goal)]}, {"configurable": {"thread_id": ndt.thread_id}})
            plan = json.loads(next(m.content for m in out["messages"] if isinstance(m, ToolMessage) and m.tool_call_id == "start"))["data"]
            assert plan["status"] == "review_required" and len(worker.captured) == 1
            plan_id = plan["plan_id"]
            # The receiving lead must actually read the immutable delivery before accepting its hash.
            inspect = call("ndt_action", {"action": {"operation": "plan", "inspect_plan_id": plan_id,
                                                     "inspect_node_id": "arrival"}}, "read")

            class ReceivingLead(CaptureModel):
                def _generate(self, messages, *args, **kwargs):
                    receipts = {m.tool_call_id: json.loads(m.content) for m in messages if isinstance(m, ToolMessage)}
                    if "accept" in receipts:
                        assert receipts["accept"]["data"]["status"] == "completed"
                        raise RuntimeError("final provider interrupted")
                    if "read" in receipts:
                        data = receipts["read"]["data"]
                        page = data["selected_node"]["delivery_page"]
                        assert page["complete_text_read"]
                        self.responses[self.i] = call("ndt_action", {"action": {"operation": "plan", "resume_plan_id": plan_id,
                            "expected_revision": data["revision"], "reviewed_nodes": [{"node_id": "arrival",
                                "answer_sha256": page["answer_sha256"], "note": "已阅读原始交付并核对数量。"}]}}, "accept")
                    return super()._generate(messages, *args, **kwargs)

            assignments = [{"role": "outcome", "need": "project", "task": text, "outcome_basis": text,
                            "output": "answer", "operation": "read"} for text in goals]
            assignments[-1].update(operation="execute_plan", constraints={"plan_selection": "unique"})
            # The receiving chat restores an old message-only checkpoint.
            intake = call("ndt_delivery", {"kind": "route", "routes": assignments}, "route")
            lead = ReceivingLead(responses=[intake, inspect, AIMessage(content="")])
            graph = receiving_graph(lead, control, saver)
            with pytest.raises(RuntimeError, match="final provider interrupted"):
                await graph.ainvoke(await control.prepare_input(graph, config, {"messages": [HumanMessage(content="；".join(goals))]}), config)
            if legacy_plan:
                from app.ndt.models import NdtExecutionPlanRow
                async with ndt.sf() as session:
                    row = await session.get(NdtExecutionPlanRow, plan_id)
                    row.results_json = {k: v for k, v in row.results_json.items() if k != "completion"}
                    await session.commit()
            await control.settle("error")
        frozen = await control.store.snapshot()
        assert frozen["runtime"]["delivery_checkpoint"] and not frozen["runtime"]["children"]
        settled = await second.plan_store.read(plan_id)
        assert settled.status == "completed" and len(settled.results[0]["attempts"]) == 1
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            from app.gateway.approval_service import _delivery_snapshot
            verified = await _delivery_snapshot(SimpleNamespace(task=None, thread_id=second.thread_id),
                SimpleNamespace(checkpointer=saver, app_config=control.app_config), control.store)
            restored = ApprovalRuntime(control.store, config=verified["config"], app_config=control.app_config, saved=verified["runtime"])
            restored.state["delivery_only"] = True
            accepted = review({"goal_id": "g2", "answer": answer, "source_call_ids": ["accept"]}) if legacy_plan else declaration("professional", answer, "accept")
            final_lead = CaptureModel(responses=[accepted])
            graph = receiving_graph(final_lead, restored, saver)
            out = await graph.ainvoke(await restored.prepare_input(graph, config, None), config)
            final = out["messages"][-1]
            reviewed = final.additional_kwargs["ndt_delivery"]["goals"]
            assert answer in final.text and reviewed[-1]["source_call_ids"] == ["accept"]
            if legacy_plan:
                assert reviewed[0]["status"] == "gap" and not reviewed[0]["source_call_ids"]
            assert final_lead.bound_names == ["ndt_delivery"] and len(worker.captured) == 1
            assert (await second.plan_store.read(plan_id)).revision == settled.revision
            await restored.settle("success")

    asyncio.run(exercise())


@pytest.mark.parametrize("initial,live", [(1, 3), (3, 1)])
def test_rebuilt_lead_defers_extra_jobs_to_the_next_turn(ndt, monkeypatch, initial, live):
    from app.gateway.services import apply_execution_mode_budget
    from app.ndt import agent
    from deerflow.config.agents_config import AgentConfig

    first, second = "核对领料数量", "核对登记日期"
    def assign(task, goal, key):
        return {"name": "delegate_temporary", "id": key,
                "args": {"user_goal_ids": [goal], "role": "reader", "task": task, "tools": []}}

    lead = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": "route_request", "id": "route", "args": {
        "mode": "delegate", "goals": [{"role": "outcome", "task": task, "need": "expert",
            "outcome_basis": "核对所问事项", "output": "answer", "operation": "read"} for task in (first, second)]}}]), AIMessage(content="", tool_calls=[
        assign(first, "g1", "one"), assign(second, "g2", "excess")]),
        AIMessage(content="", tool_calls=[assign(second, "g2", "later")]),
        AIMessage(content="", tool_calls=[{"name": "submit_delivery", "id": "review", "args": {"kind": "professional",
            "goal_results": [{"goal_id": "g1", "answer": "七件。", "source_call_ids": ["one"]},
                             {"goal_id": "g2", "answer": "周四。", "source_call_ids": ["later"]}]}}])])
    worker = CaptureModel(responses=[AIMessage(content="七件。"), AIMessage(content="周四。")])
    real_delegate(ndt, monkeypatch, worker)
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **kw: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **kw: lead)
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kw: lead)
    monkeypatch.setattr(agent, "external_tools", lambda cfg: [])
    cfg = app_config()
    runtime = {"context": {"project_id": "", "thread_id": "saved-budget", "execution_mode": "standard"}}
    cfg.execution_modes.standard.max_concurrent_subagents = initial
    apply_execution_mode_budget(runtime, cfg)
    cfg.execution_modes.standard.max_concurrent_subagents = live
    graph = agent.make_ndt_agent(runtime, app_config=cfg)
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=first + "；" + second)]}))["messages"]
    receipts = {m.tool_call_id: json.loads(m.content) for m in messages if isinstance(m, ToolMessage)}
    assert receipts["excess"]["error_code"] == "subagent_response_limit" and receipts["excess"]["limit"] == 1
    assert messages[-1].additional_kwargs["ndt_delivery"]["source_call_ids"] == ["one", "later"]
    assert len(worker.captured) == 2


@pytest.mark.parametrize("read_project", [True, False])
def test_mixed_worker_needs_local_evidence_for_a_project_goal(ndt, monkeypatch, read_project):
    from test_ndt_adaptive_research import BODY, URL, ReviewingCaptureModel, batch

    from app.ndt.research import ResearchMiddleware, ResearchRun

    goal = "核对本项目的登记资料，并用公开目录核对适用范围"
    ledger = ResearchRun(app_config().subagents.research)
    evidence_id = batch(ResearchRun(ledger.config)).source(URL, BODY)
    tools = [StructuredTool.from_function(lambda query: {"status": "ok", "results": [{"url": URL}]},
                                          name="web_search", description="Search the fixture catalogue"),
             StructuredTool.from_function(lambda url: {"status": "ok", "content": BODY},
                                          name="web_fetch", description="Read a fixture source")]
    worker = CaptureModel(responses=[*([call("get_project", {}, "project")] if read_project else []),
        call("web_search", {"query": "适用范围"}, "search"), call("web_fetch", {"url": URL}, "fetch"),
        call("research_progress", {"outcome": "complete", "summary": "已核对目录。", "claims": [{
            "goal_id": "g1", "evidence_id": evidence_id, "quote": BODY[:30]}]}, "progress"), AIMessage(content="核对完毕。")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, worker, integrations=tools, research_run=ledger)
    lead = ReviewingCaptureModel(responses=[route(goal, need="project"), call("ndt_action", {"action": {
        "operation": "delegate", "expert": "ndt-quality-reviewer", "task": goal, "user_goal_ids": ["g1"]}}, "mixed"),
        review({"goal_id": "g1", "answer": "已核对项目登记和目录适用范围。", "source_call_ids": ["mixed"]})])
    graph = create_agent(lead, tools=[ndt.tool(allowed_operations=ORCHESTRATOR_OPERATIONS)],
        middleware=[ResearchMiddleware(ledger, lead=True), FormalDraftDelegationMiddleware(ledger, operations=ndt, web_search_enabled=True)])
    messages = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content=goal)]}))["messages"]
    result = json.loads(next(m.content for m in messages if isinstance(m, ToolMessage) and m.tool_call_id == "mixed"))["data"]
    assert any(isinstance(m, ToolMessage) and m.name == "research_review" for m in messages), json.dumps({
        "lead": [turn[-1].name for turn in lead.captured], "bound": lead.bound_names, "limit": ledger.config.max_model_calls,
        "models": ledger.snapshot()["model_calls"], "last": messages[-1].text[:75],
        "calls": [(m.name, m.tool_call_id) for m in messages if isinstance(m, ToolMessage)]}, ensure_ascii=False)
    assert ledger.reviewed_handoff(result["research"])[0] == "complete"
    assert any(a["operation"] == "project" for a in result["delegation_receipt"]["actions"]) is read_project
    assert ("mixed" in messages[-1].additional_kwargs.get("ndt_delivery", {}).get("source_call_ids", [])) is read_project


def test_online_stage_rechecks_a_local_receipt_from_a_different_assignment(ndt, monkeypatch):
    searches = []
    def search_local(owner, scope, query):
        searches.append(query.query)
        return {"results": [], "count": 0}
    monkeypatch.setattr("app.ndt.kb.runtime.standard_search", search_local)
    queries = ["材料验收", "现场测量"]
    local = [m for idx, q in enumerate(queries) for m in (
        call("search_public_standards", {"search": {"query": q}}, f"local-{idx}"), AIMessage(content="已查本地目录。"))]
    worker = CaptureModel(responses=[*local, AIMessage(content="已接手公开目录查询。")])
    tools = [StructuredTool.from_function(lambda query: [], name="web_search", description="Search fixture"),
             StructuredTool.from_function(lambda url: "", name="web_fetch", description="Read fixture")]
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, worker, integrations=tools)
    async def run():
        base = {"operation": "delegate", "expert": "ndt-standards-expert"}
        first = await ndt.execute({**base, "task": queries[0]})
        second = await ndt.execute({**base, "task": queries[1], "allow_web": True, "local_check_action_id": first["action_id"]})
        assert second["state"] == "succeeded" and searches == queries
        refs = next(row["references"] for row in await ndt.trace() if row["action_id"] == second["action_id"])
        assert refs["automatic_local_check"] and refs["local_standard_search_calls"] == 1
    asyncio.run(run())


@pytest.mark.parametrize("request_text", ["接手未完成的计划", "请接手上次的计划", "请核对本周库存", "Do not resume the last plan"])
def test_unrelated_or_ambiguous_resume_never_reaches_a_worker(ndt, request_text):
    from app.ndt.tools import PlanNode

    async def exercise():
        first, _ = [await ndt.plan_store.create([PlanNode(node_id="check", worker="temporary", role="记录员", task=task)])
                    for task in ("核对签收记录", "核对批准日期")]
        other = NdtTools(ndt.datasets, ndt.sf, thread_id="another-chat", project_id=ndt.project_id)
        lead = CaptureModel(responses=[route(request_text, need="project"),
            call("ndt_action", {"action": {"operation": "plan", "resume_plan_id": first.plan_id,
                                           "expected_revision": first.revision}}, "wrong-plan"), AIMessage(content="")])
        graph = create_agent(lead, tools=[other.tool(allowed_operations=ORCHESTRATOR_OPERATIONS)],
                             middleware=[FormalDraftDelegationMiddleware(operations=other)])
        messages = (await graph.ainvoke({"messages": [HumanMessage(content=request_text)]}))["messages"]
        assert all(m.tool_call_id != "wrong-plan" for m in messages if isinstance(m, ToolMessage))
        assert (await other.plan_store.read(first.plan_id)).revision == first.revision
        assert not await other.trace()
    asyncio.run(exercise())
