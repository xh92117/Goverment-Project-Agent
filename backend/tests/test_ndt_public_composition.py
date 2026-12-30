"""Reviewed public facts must be composed by a scoped worker, then read as one result."""
import copy
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from test_ndt_shared_goal_evidence import CATALOG_GOAL, COUNT, DATE, URL, catalog_batch, catalog_decision, catalog_fact, fact

from app.ndt.delivery_goals import UserGoal
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.research import ResearchRun, user_goal_evidence_message
from deerflow.config.subagents_config import ResearchBudgetConfig


def test_classification_passages_use_only_the_visible_source_window():
    definition = "There are two types of rooms: public and private."
    body = "See the index. " + definition + "\n" + ("x" * 60000) + "\n其他类型不在首屏。"
    page = {"content": body, "evidence_id": "page", "url": URL}
    def projected(question):
        message = user_goal_evidence_message({"g1": question}, {"r1": (1, [page])})
        return json.loads(message.content.partition("\n")[2])

    data = projected("列出场地的两类房间")
    assert data["unverified_classification_passages"] == [{"evidence_id": "page", "excerpt": definition}]
    assert data["documents"][0]["next_offset"] == 60000
    assert "unverified_classification_passages" not in projected("开放时间是几点")


async def reviewed_public():
    run = ResearchRun(ResearchBudgetConfig())
    batch, key = await catalog_batch(run)
    ref = batch.result("")
    goal = UserGoal("g1", CATALOG_GOAL, need="public_source", output="answer", operation="read")
    run.goal_review_handoff(ref, "turn", {"g1": CATALOG_GOAL}, ["g1"])
    await run.review_tool((ref["research_id"], 1)).ainvoke({
        "decisions": [catalog_decision(i) for i in range(2)], "goal_evidence": [catalog_fact(key, 0)]})
    refs = [{"research_id": ref["research_id"], "batch": 1, "assigned_goal_ids": ["g1"]}]
    return run, batch, [goal], refs


@pytest.mark.asyncio
@pytest.mark.parametrize("supplement", [False, True])
async def test_same_goal_keeps_separate_body_passages_from_reader_or_reviewer(supplement):
    run = ResearchRun(ResearchBudgetConfig())
    identity = ("owner", "thread", "project")
    question = "按征集通知核对每次提交所需样本数和截止日期"
    goal = UserGoal("g1", question, need="public_source", output="answer", operation="read")
    batch = run.begin(research_id=None, binding=(*identity, "reader"), goals=[question],
                      assignment=question, limits={"web_fetch": 1})
    key = batch.source(URL, COUNT + "\nAdditional unrelated information.\n" + DATE)
    passages = [(COUNT, "每次提交需要三个样本。"), (DATE, "截止日期为六月三十日中午。")]
    claims = passages[:1] if supplement else passages
    await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "已读通知", "claims": [
        {"goal_id": "g1", "evidence_id": key, "quote": quote, "statement": statement} for quote, statement in claims]})
    batch.close()
    ref = batch.result("")
    run.goal_review_handoff(ref, "turn", {"g1": question}, ["g1"])
    review = await run.review_tool((ref["research_id"], 1)).ainvoke({
        "decisions": [{"claim_index": index, "verdict": "supported", "statement": text, "reason": "该段原文直接支持。",
                       "source_kind": "document", "support_level": "body"} for index, (_, text) in enumerate(claims)],
        "goal_evidence": [fact("g1", key, DATE, passages[1][1])] if supplement else []})
    assert review["status"] == "recorded" and not review.get("rejected_goal_evidence")
    refs = [{"research_id": ref["research_id"], "batch": 1, "assigned_goal_ids": ["g1"]}]
    restored = ResearchRun.restore(run.config, run.export_state())
    projection = restored.composition_projection(identity, "turn", [goal], refs, ["g1"])
    assert sorted((entry["quote"], entry["statement"]) for entry in projection["facts"]) == sorted(passages)
    assert "Additional unrelated information" not in str(projection)


@pytest.mark.asyncio
async def test_public_projection_rebuilds_only_current_reviewed_facts_without_fetching():
    run, batch, goals, refs = await reviewed_public()
    before = copy.deepcopy(run.export_state())
    result = run.composition_projection(("owner", "thread", "project"), "turn", goals, refs, ["g1"])
    assert [f["statement"] for f in result["facts"]] == [
        "规程名称为 Specimen handling protocol。", "实施日期为 2031-04-01。"]
    assert result["sha256"] == digest({k: v for k, v in result.items() if k != "sha256"})
    assert "content" not in result["facts"][0]
    after = run.export_state()
    assert {k: v for k, v in after.items() if k != "seconds_remaining"} == {
        k: v for k, v in before.items() if k != "seconds_remaining"}
    restored = ResearchRun.restore(run.config, before)
    assert restored.composition_projection(("owner", "thread", "project"), "turn", goals, refs, ["g1"]) == result


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["owner", "thread", "project", "scope", "goal", "batch", "assigned", "withdrawn", "replaced", "unreviewed"])
async def test_public_projection_rejects_changed_scope_or_source(change):
    run, batch, goals, refs = await reviewed_public()
    scope, turn = ["owner", "thread", "project"], "turn"
    if change in scope:
        scope[scope.index(change)] = "foreign"
    elif change == "scope":
        turn = "other-turn"
    elif change == "goal":
        goals[0] = UserGoal("g1", "另一项不同问题", need="public_source", output="answer", operation="read")
    elif change == "batch":
        refs[0]["batch"] = 2
    elif change == "assigned":
        refs[0]["assigned_goal_ids"] = ["g2"]
    elif change == "unreviewed":
        batch.task.review = None
    else:
        from test_ndt_shared_goal_evidence import URL, start
        peer = start(run, actor="peer")
        if change == "withdrawn":
            peer.withdraw_source(URL)
        else:
            peer.source(URL, "A replacement page changes all of the previous reviewed fields.")
    with pytest.raises(PermissionError):
        run.composition_projection(tuple(scope), turn, goals, refs, ["g1"])


async def public_delivery_setup(tmp_path, *, shared=True, failed_first=False, mixed=False, split_sources=False):
    import json

    from langchain_core.messages import ToolMessage
    from test_ndt_execution_plan import accepted_delivery
    from test_ndt_task_contract import controller

    from app.ndt.agent import FormalDraftDelegationMiddleware
    from app.ndt.approvals import ApprovalMiddleware
    from app.ndt.research import goal_review_questions

    requirement = "用同一张表格列出两项，字段为事项、核验值、引文和来源。" if shared else "用两个完整句子分别说明日期和数量，每句附出处。"
    if mixed:
        requirement = "把两项结果放在同一张表格中。"
    second = "已知样本数为七份，列出该数量" if mixed else "核实通知要求的样本数"
    engine, store, control, human = await controller(tmp_path, f"核实通知的截止日期；{second}。" + requirement)
    goals = [UserGoal("g1", "核实通知的截止日期", need="public_source", output="answer", operation="read",
                    worker_context=(requirement,), delivery_requirements=(("output", requirement),), delivery_target={"kind": "message"}),
             UserGoal("g2", second, need="self_contained" if mixed else "public_source", output="answer", operation="read",
                    worker_context=(requirement,), delivery_requirements=(("output", requirement),))]
    if shared or mixed:
        from dataclasses import replace
        goals = [replace(goal, constraints={"table": "shared"}) for goal in goals]
    await control.bind_task_goals(goals)
    control.research.resume_clock()
    scope = digest([human.id, [(g.id, g.text) for g in goals]])
    identity = tuple(control.task_contract["scope"].get(k) for k in ("owner", "thread_id", "project_id"))
    messages = [human]
    batches = []
    public = [g for g in goals if g.web]
    source_groups = ([[goal] for goal in public] if split_sources else [public])
    if failed_first:
        source_groups.insert(0, public)
    excerpts = {"g1": "Submission closes on 17 August.", "g2": "Each submission requires seven samples."}
    statements = {"g1": "截止日期为8月17日。", "g2": "要求七份样本。"}
    for index, assigned in enumerate(source_groups):
        ids = [goal.id for goal in assigned]
        batch = control.research.begin(research_id=None, binding=(*identity, "temporary", "reader", ("web_fetch",), False),
            goals=[goal.text for goal in assigned], assignment=human.text, limits={"web_fetch": 1})
        batches.append(batch)
        key = batch.source("https://example.org/notice", "\n".join(excerpts.values()))
        await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "Read the public notice.", "claims": [
            {"goal_id": f"g{position}", "evidence_id": key, "quote": excerpts[goal.id]}
            for position, goal in enumerate(assigned, 1)]})
        batch.close()
        ref = batch.result("")
        control.research.goal_review_handoff(ref, scope, goal_review_questions(assigned), ids)
        unsupported = failed_first and index == 0
        await control.research.review_tool((ref["research_id"], 1)).ainvoke({"decisions": [
            {"claim_index": i, "verdict": "unsupported" if unsupported else "supported", "source_kind": "document",
             "support_level": "body", "statement": "" if unsupported else statements[goal.id],
             "reason": "Original excerpt directly states the requested field."} for i, goal in enumerate(assigned)]})
        action = {"operation": "delegate_temporary", "task": "\n".join(g.text for g in assigned),
                  "role": "reader", "tools": ["web_fetch"], "user_goal_ids": ids}
        call = {"id": f"web-{index}", "name": "ndt_action", "args": {"action": action}}
        dispatched = AIMessage(content="", tool_calls=[call], additional_kwargs={
            "ndt_dispatch_scope": scope, "ndt_delivery_validated": True})
        result = ToolMessage(content=json.dumps({"state": "succeeded", "data": {
            **accepted_delivery("A public receipt, not the requested final presentation."), "research": ref}}),
            name="ndt_action", tool_call_id=call["id"])
        await store.record_call(digest([store.run_id, "lead", call["id"]]), phase_id="lead", tool_name="ndt_action",
            arguments_hash=digest(call["args"]), state="completed", response=result.model_dump(mode="json"))
        messages.extend([dispatched, result])
    middleware = FormalDraftDelegationMiddleware(research_run=control.research,
        approval_middleware=ApprovalMiddleware(control), web_search_enabled=True)
    return engine, store, control, goals, messages, middleware, batches


@pytest.mark.asyncio
async def test_mixed_goal_shared_table_keeps_both_verified_rows(tmp_path):
    import json

    from langchain.agents.middleware.types import ModelResponse
    from langchain_core.messages import ToolMessage
    from test_ndt_auto_delegation import request
    from test_ndt_execution_plan import accepted_delivery
    from test_ndt_result_refs import complete_submission

    engine, store, control, goals, messages, middleware, _ = await public_delivery_setup(tmp_path, mixed=True)
    try:
        task, body = goals[1].text, "七份"
        child = await control.child(key="local", assignment=task, tools=["stage_progress"])
        child.info["budget_goal_ids"] = ["g2"]
        ref = await complete_submission(control.result_refs, store, child, body, call_id="local-submit")
        call = {"id": "local", "name": "ndt_action", "args": {"action": {"operation": "delegate_temporary",
                "task": task, "role": "checker", "tools": [], "user_goal_ids": ["g2"]}}}
        dispatched = AIMessage(content="", tool_calls=[call], additional_kwargs=messages[1].additional_kwargs)
        reply = ToolMessage(content=json.dumps({"state": "succeeded", "data": {
            **accepted_delivery(body, delegation_id=child.phase_id), "result_ref": ref.model_dump()}}),
            name="ndt_action", tool_call_id="local")
        await store.record_call(digest([store.run_id, "lead", "local"]), phase_id="lead", tool_name="ndt_action",
            arguments_hash=digest(call["args"]), state="completed", response=reply.model_dump(mode="json"))
        messages.extend([dispatched, reply])

        async def accept(req):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{
                "id": "final", "name": "ndt_delivery", "args": {"kind": "professional", "goal_results": [
                    {"goal_id": "g1", "answer": "截止日期为8月17日。", "source_call_ids": ["web-0"]},
                    {"goal_id": "g2", "source_call_ids": ["local"], "result_ref": ref.model_dump(),
                     "review_note": "已核对正文中的数量和用户给定的数值。"}]}}])])

        final = (await middleware.awrap_model_call(request(messages), accept)).result[-1]
        assert not final.tool_calls
        assert len(final.content.splitlines()) == 4
        assert "8月17日" in final.content and "七份" in final.content
        assert [g["status"] for g in final.additional_kwargs["ndt_delivery"]["goals"]] == ["completed", "completed"]
    finally:
        await engine.dispose()


async def persist_composed_result(store, control, messages, dispatched, body):
    import json

    from langchain_core.messages import ToolMessage
    from test_ndt_execution_plan import accepted_delivery
    from test_ndt_result_refs import complete_submission
    call, = dispatched.tool_calls
    child = await control.child(key=call["id"], assignment=call["args"]["action"]["task"], tools=["stage_progress"])
    child.info["budget_goal_ids"] = call["args"]["action"]["user_goal_ids"]
    child.info["public_composition"] = dispatched.additional_kwargs["ndt_public_composition"][call["id"]]
    ref = await complete_submission(control.result_refs, store, child, body, call_id="submit-" + call["id"])
    result = ToolMessage(content=json.dumps({"state": "succeeded", "data": {
        **accepted_delivery(body, delegation_id=child.phase_id), "result_ref": ref.model_dump()}}),
        name="ndt_action", tool_call_id=call["id"])
    await store.record_call(digest([store.run_id, "lead", call["id"]]), phase_id="lead", tool_name="ndt_action",
        arguments_hash=digest(call["args"]), state="completed", response=result.model_dump(mode="json"))
    messages.extend([dispatched, result])
    return ref


@pytest.mark.asyncio
@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("failed_first", [False, True])
@pytest.mark.parametrize("with_source,split_sources", [(False, False), (True, False), (True, True)])
async def test_lead_dispatches_one_composition_then_preserves_reviewed_whole_body(tmp_path, shared, failed_first, with_source, split_sources):
    from langchain.agents.middleware.types import ModelResponse
    from test_ndt_auto_delegation import request

    engine, store, control, goals, messages, middleware, batches = await public_delivery_setup(
        tmp_path, shared=shared, failed_first=failed_first, split_sources=split_sources)
    try:
        async def no_lead_composition(req):
            pytest.fail("The lead must dispatch a composer before offering final fact fragments.")
        dispatched = (await middleware.awrap_model_call(request(messages), no_lead_composition)).result[-1]
        call, = dispatched.tool_calls
        assert call["args"]["action"]["tools"] == []
        descriptor = dispatched.additional_kwargs["ndt_public_composition"][call["id"]]
        assert descriptor["goal_ids"] == ["g1", "g2"]
        expected_sources = {batch.task.research_id for batch in batches[int(failed_first):]}
        assert {ref["research_id"] for ref in descriptor["references"]} == expected_sources
        body = ("| 事项 | 核验值 | 引文 | 来源 |\n| --- | --- | --- | --- |\n"
                "| 截止日期 | 8月17日 | Submission closes on 17 August. | https://example.org/notice |\n"
                "| 样本数 | 七份 | Each submission requires seven samples. | https://example.org/notice |") if shared else (
                "截止日期为8月17日（https://example.org/notice）。要求七份样本（https://example.org/notice）。")
        ref = await persist_composed_result(store, control, messages, dispatched, body)

        async def accept(req):
            assert any(m.name == "result_review" and body in m.content.replace("\\n", "\n") for m in req.messages)
            source_calls = [f"web-{int(failed_first)}", call["id"]] if with_source else [call["id"]]
            rows = [{"goal_id": goal.id, "status": "completed", "source_call_ids": source_calls,
                     "result_ref": ref.model_dump(), "review_note": "核对整份正文及对应来源字段，原始交付格式和内容均符合。"}
                    for goal in goals]
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{
                "id": "accept", "name": "ndt_delivery", "args": {"kind": "professional", "goal_results": rows}}])])
        final = (await middleware.awrap_model_call(request(messages), accept)).result[-1]
        assert final.content == body
        assert [g["status"] for g in final.additional_kwargs["ndt_delivery"]["goals"]] == ["completed", "completed"]
        assert set(final.additional_kwargs["ndt_delivery"]["research_ids"]) == expected_sources
        assert set(control.state["result_refs"]["accepted"]) == {ref.ref_id}
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_composition_correction_reuses_original_facts_and_one_scope_allowance(tmp_path):
    from langchain.agents.middleware.types import ModelResponse
    from test_ndt_auto_delegation import request

    engine, store, control, goals, messages, middleware, batches = await public_delivery_setup(tmp_path)
    try:
        async def unexpected(req):
            pytest.fail("Expected server dispatch")
        first = (await middleware.awrap_model_call(request(messages), unexpected)).result[-1]
        first_ref = await persist_composed_result(store, control, messages, first, "错误：只有日期，没有样本数。")
        async def reject(req):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "reject", "name": "ndt_delivery",
                "args": {"kind": "professional", "goal_results": [
                    {"goal_id": g.id, "status": "partial", "source_call_ids": [first.tool_calls[0]["id"]],
                     "review_note": "必须交回一张表，正文缺少样本数；请按原目标补齐。" } for g in goals]}}])])
        second = (await middleware.awrap_model_call(request(messages), reject)).result[-1]
        assert second.tool_calls[0]["args"]["action"]["tools"] == []
        assert "复查原目标的格式和范围" in second.tool_calls[0]["args"]["action"]["task"]
        assert "正文缺少样本数" not in second.tool_calls[0]["args"]["action"]["task"]
        before = first.additional_kwargs["ndt_public_composition"][first.tool_calls[0]["id"]]
        after = second.additional_kwargs["ndt_public_composition"][second.tool_calls[0]["id"]]
        assert before["references"] == after["references"]
        assert before["projection_sha256"] == after["projection_sha256"]
        scope = digest(["result_revision", ["g1", "g2"]])
        assert control.research.recovery_attempts[scope]["attempts"] == [second.tool_calls[0]["id"]]
        body = "| 事项 | 值 |\n| --- | --- |\n| 截止 | 8月17日 |\n| 样本 | 七份 |"
        second_ref = await persist_composed_result(store, control, messages, second, body)
        assert first_ref.ref_id != second_ref.ref_id
        repeated = (await middleware.awrap_model_call(request(messages), reject)).result[-1]
        assert not repeated.tool_calls
        assert all(row["status"] != "completed" for row in repeated.additional_kwargs["ndt_delivery"]["goals"])
        assert repeated.text.count("完整答复尚未通过复核") == 1
        assert len(control.research.recovery_attempts[scope]["attempts"]) == 1
        assert not control.state["result_refs"]["accepted"]
        assert len(control.research.tasks) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["source_changed", "sibling_receipt", "unread", "unreviewed_source"])
async def test_composition_cannot_publish_stale_forged_or_unread_original(tmp_path, invalid):
    from langchain.agents.middleware.types import ModelResponse
    from test_ndt_auto_delegation import request

    engine, store, control, goals, messages, middleware, batches = await public_delivery_setup(tmp_path, failed_first=invalid == "unreviewed_source")
    try:
        async def unexpected(req):
            pytest.fail("Expected server dispatch")
        first = (await middleware.awrap_model_call(request(messages), unexpected)).result[-1]
        body = ("已核验原文及引用。" * 500) if invalid == "unread" else "截止日期为8月17日，要求七份样本。"
        ref = await persist_composed_result(store, control, messages, first, body)
        call = first.tool_calls[0]
        if invalid == "source_changed":
            identity = tuple(control.task_contract["scope"].get(k) for k in ("owner", "thread_id", "project_id"))
            other = control.research.begin(research_id=None, binding=(*identity, "reader"),
                goals=["核实替换版"], assignment="核实替换版", limits={"web_fetch": 1})
            other.source("https://example.org/notice", "The notice is withdrawn and contains different information.")
            other.close()
        elif invalid == "sibling_receipt":
            issued = control.state["result_refs"]["issued"][ref.ref_id]
            control.state["children"][issued["binding"]["phase_id"]].pop("public_composition")
        async def accept(req):
            citations = ["web-0", call["id"]] if invalid == "unreviewed_source" else [call["id"]]
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "accept", "name": "ndt_delivery",
                "args": {"kind": "professional", "goal_results": [
                    {"goal_id": g.id, "status": "completed", "source_call_ids": citations,
                     "result_ref": ref.model_dump(), "review_note": "声称完整读取并接受，仍必须独立校验绑定。" } for g in goals]}}])])
        final = (await middleware.awrap_model_call(request(messages), accept)).result[-1]
        assert not control.state["result_refs"]["accepted"]
        assert not any(row["status"] == "completed" for row in final.additional_kwargs.get("ndt_delivery", {}).get("goals", []))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_real_composition_worker_has_only_stage_tool_and_bound_result(tmp_path, monkeypatch):
    import importlib
    import sys

    from langchain_core.tools import StructuredTool
    from test_lead_agent_model_resolution import _make_app_config, _make_model
    from test_ndt_auto_delegation import request
    from test_ndt_phase_approvals import approval_reviewer
    from test_ndt_review_20260917 import CaptureModel

    from app.ndt import agent, experts
    from app.ndt.approvals import current_approval_runtime

    engine, store, control, goals, messages, middleware, batches = await public_delivery_setup(tmp_path)
    token = current_approval_runtime.set(control)
    try:
        async def unexpected(req):
            pytest.fail("Expected server dispatch")
        first = (await middleware.awrap_model_call(request(messages), unexpected)).result[-1]
        call = first.tool_calls[0]
        body = "截止日期为8月17日，要求七份样本。"
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"id": "body", "name": "stage_progress",
            "args": {"outcome": "complete", "summary": "只使用所派已审核事实交回完整正文。", "remaining": [], "result_body": body}}]),
            AIMessage(content=body)])
        monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
        executor = importlib.import_module("deerflow.subagents.executor")
        for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
            monkeypatch.setattr(experts, name, getattr(executor, name))
        monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: model)
        cfg = _make_app_config([_make_model("test", supports_thinking=False)])
        control.lead_model = approval_reviewer()
        def no_network(url: str):
            pytest.fail("Composition must never fetch a source again")
        fetch = StructuredTool.from_function(no_network, name="web_fetch", description="Read a page")
        delegate = experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test", middleware=agent.NdtScopeMiddleware,
            owner=store.owner, thread_id=store.thread_id, approval_runtime=control, research_run=control.research,
            integrations=[fetch], web_search_enabled=True)
        runtime = SimpleNamespace(state={"messages": [*messages, first]}, tool_call_id=call["id"], config={}, context={})
        result = await delegate("temporary", call["args"]["action"]["task"], runtime=runtime,
            role=call["args"]["action"]["role"], tool_names=[])
        assert result["execution_status"] == "completed" and result["answer"] == body
        assert result["result_ref"]["content_hash"] == __import__("hashlib").sha256(body.encode()).hexdigest()
        assert model.bound_names == ["stage_progress"]
        child = control.state["children"][result["delegation_receipt"]["delegation_id"]]
        assert child["public_composition"]["projection_sha256"] == first.additional_kwargs["ndt_public_composition"][call["id"]]["projection_sha256"]
        assert child["budget_goal_ids"] == ["g1", "g2"]
        assert len(control.research.tasks) == 1
        projected = "\n".join(m.content for batch in model.captured for m in batch if isinstance(m.content, str))
        assert "Submission closes on 17 August." in projected
        # Cache reuse is checked before any result may be issued or reused.
        batches[0].task.review["goal_gaps"] = {"g1": "Source no longer supports the date."}
        batches[0].task.review["unverified_goal_ids"] = ["g1"]
        with pytest.raises(PermissionError):
            await delegate("temporary", call["args"]["action"]["task"], runtime=runtime,
                role=call["args"]["action"]["role"], tool_names=[])
    finally:
        current_approval_runtime.reset(token)
        await engine.dispose()


@pytest.mark.asyncio
async def test_shared_composition_cannot_be_signed_by_only_one_of_its_outcomes(tmp_path):
    from langchain.agents.middleware.types import ModelResponse
    from test_ndt_auto_delegation import request

    engine, store, control, goals, messages, middleware, batches = await public_delivery_setup(tmp_path)
    try:
        async def unexpected(req):
            pytest.fail("Expected server dispatch")
        dispatched = (await middleware.awrap_model_call(request(messages), unexpected)).result[-1]
        ref = await persist_composed_result(store, control, messages, dispatched, "一份同时覆盖两个目标的正文。")
        async def partial(req):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "partial", "name": "ndt_delivery",
                "args": {"kind": "professional", "goal_results": [
                    {"goal_id": "g1", "status": "completed", "source_call_ids": [dispatched.tool_calls[0]["id"]],
                     "result_ref": ref.model_dump(), "review_note": "只核验第一项目标，不能验收完整两项目标的组合正文。"},
                    {"goal_id": "g2", "status": "gap"}]}}])])
        final = (await middleware.awrap_model_call(request(messages), partial)).result[-1]
        assert not control.state["result_refs"]["accepted"]
        assert all(row["status"] != "completed" for row in final.additional_kwargs["ndt_delivery"]["goals"])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rejected_composition_drafts_do_not_become_retry_examples():
    import json

    from langchain_core.messages import HumanMessage, ToolMessage
    from test_ndt_auto_delegation import request

    from app.ndt.experts import _PublicCompositionGuard

    messages = [HumanMessage(content="已复核的来源材料")]
    for number in ("a", "b"):
        messages.extend([AIMessage(content="", tool_calls=[{"id": number, "name": "stage_progress",
                         "args": {"result_body": "错误的分类"}}]),
                         ToolMessage(name="stage_progress", tool_call_id=number, content=json.dumps({
                             "status": "rejected", "reason": "summary_format_mismatch", "message": "校验提示" + number}))])
    async def capture(req):
        return req.messages
    guard = _PublicCompositionGuard(lambda: None)
    original = request(messages)
    visible = await guard.awrap_model_call(original, capture)
    assert len(visible) == 2 and visible[0] == messages[0] and "校验提示b" in visible[-1].text
    assert "错误的分类" not in str(visible)
    assert len(original.messages) == 5 and original.state["messages"][1].tool_calls
    mismatched = [*messages[:-1], messages[-1].model_copy(update={"tool_call_id": "other"})]
    assert await guard.awrap_model_call(request(mismatched), capture) == mismatched


@pytest.mark.asyncio
async def test_composition_guard_rechecks_source_before_each_model_and_tool(tmp_path):
    from app.ndt.experts import _PublicCompositionGuard
    called = []
    active = [True]
    def validate():
        if not active[0]:
            raise PermissionError("Source changed")
    async def handler(req):
        called.append(req)
    guard = _PublicCompositionGuard(validate)
    stage = SimpleNamespace(tool_call={"name": "stage_progress"})
    await guard.awrap_model_call(SimpleNamespace(messages=[]), handler)
    await guard.awrap_tool_call(stage, handler)
    with pytest.raises(PermissionError):
        await guard.awrap_tool_call(SimpleNamespace(tool_call={"name": "web_fetch"}), handler)
    active[0] = False
    with pytest.raises(PermissionError):
        await guard.awrap_model_call(None, handler)
    with pytest.raises(PermissionError):
        await guard.awrap_tool_call(stage, handler)
    assert len(called) == 2


@pytest.mark.asyncio
async def test_two_web_nodes_in_one_plan_keep_both_composition_sources(tmp_path):
    import json

    from langchain_core.messages import ToolMessage
    from test_ndt_auto_delegation import request
    from test_ndt_execution_plan import accepted_delivery

    from app.ndt.research import goal_review_questions

    engine, store, control, goals, messages, middleware, old_batches = await public_delivery_setup(tmp_path)
    try:
        scope = messages[1].additional_kwargs["ndt_dispatch_scope"]
        identity = tuple(control.task_contract["scope"].get(k) for k in ("owner", "thread_id", "project_id"))
        definitions, results, refs = [], [], []
        for index, goal in enumerate(goals):
            text = ("Submission closes on 17 August.", "Each submission requires seven samples.")[index]
            batch = control.research.begin(research_id=None, binding=(*identity, "temporary", "reader", ("web_fetch",), False),
                goals=[goal.text], assignment=goal.text, limits={"web_fetch": 1})
            key = batch.source(f"https://example.org/record/{index}", text)
            await batch.progress_tool().ainvoke({"outcome": "complete", "summary": "Read this assigned field.",
                "claims": [{"goal_id": "g1", "evidence_id": key, "quote": text}]})
            batch.close()
            ref = batch.result("")
            refs.append(ref["research_id"])
            control.research.goal_review_handoff(ref, scope, goal_review_questions(goals), [goal.id])
            await control.research.review_tool((ref["research_id"], 1)).ainvoke({"decisions": [{
                "claim_index": 0, "verdict": "supported", "source_kind": "document", "support_level": "body",
                "statement": text, "reason": "The quoted text states the requested field."}]})
            definitions.append({"node_id": f"node-{index}", "worker": "temporary", "role": "reader", "task": goal.text,
                "tools": ["web_fetch"], "user_goal_ids": [goal.id]})
            results.append({"node_id": f"node-{index}", "state": "completed", "data": {
                **accepted_delivery("Read the requested field."), "research": ref}})
        action = {"operation": "plan", "task": messages[0].text, "nodes": definitions}
        call = {"name": "ndt_action", "id": "public-plan", "args": {"action": action}}
        dispatched = AIMessage(content="", tool_calls=[call], additional_kwargs={
            "ndt_dispatch_scope": scope, "ndt_delivery_validated": True})
        result = ToolMessage(name="ndt_action", tool_call_id=call["id"], content=json.dumps({
            "state": "succeeded", "data": {"plan_id": "plan", "revision": 1, "status": "completed", "nodes": results}}))
        await store.record_call(digest([store.run_id, "lead", call["id"]]), phase_id="lead", tool_name="ndt_action",
            arguments_hash=digest(call["args"]), state="completed", response=result.model_dump(mode="json"))
        async def unexpected(req):
            pytest.fail("Both completed plan branches must reach the one composition dispatch")
        response = (await middleware.awrap_model_call(request([messages[0], dispatched, result]), unexpected)).result[-1]
        descriptor = response.additional_kwargs["ndt_public_composition"][response.tool_calls[0]["id"]]
        assert {row["research_id"] for row in descriptor["references"]} == set(refs)
        assert descriptor["goal_ids"] == ["g1", "g2"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("sibling_need", ["standard", "project"])
async def test_public_projection_validates_mixed_scope_without_exporting_sibling_text(sibling_need):
    run, batch, goals, refs = await reviewed_public()
    sibling = UserGoal("g2", "仅供另一个目标使用的材料", need=sibling_need, output="answer", operation="read")
    goals.append(sibling)
    batch.task.goal_review_scope["goals"]["g2"] = sibling.text
    projection = run.composition_projection(("owner", "thread", "project"), "turn", goals, refs, ["g1"])
    assert all(fact["goal_id"] == "g1" for fact in projection["facts"])
    assert sibling.text not in str(projection)
    goals[1] = UserGoal("g2", "被替换的目标", need=sibling_need, output="answer", operation="read")
    with pytest.raises(PermissionError):
        run.composition_projection(("owner", "thread", "project"), "turn", goals, refs, ["g1"])
