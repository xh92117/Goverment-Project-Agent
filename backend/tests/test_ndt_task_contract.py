"""New coordination uses scoped inputs, real persisted results and lead review."""

import copy
import json
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_ndt_auto_delegation import request
from test_ndt_execution_plan import accepted_delivery
from test_ndt_phase_approvals import setup
from test_ndt_result_refs import complete_submission, read_all

from app.ndt.agent import FormalDraftDelegationMiddleware, LeadReview
from app.ndt.approval_store import ApprovalConflict
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
from app.ndt.contract_delivery import commit_result_review, resolve_result_review, result_review_context
from app.ndt.delivery_goals import CurrentRouteGoal, GoalResult, UserGoal, assess_request
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.task_authorization import build_task_policy
from app.ndt.task_contract import build_task_contract, validate_task_contract
from deerflow.runtime.user_context import require_current_user


async def controller(tmp_path, question="解释所给问题并交付完整结果。"):
    engine, store, legacy = await setup(tmp_path)
    human = HumanMessage(content=question, id="current-request")
    policy = build_task_policy(owner=store.owner, thread_id=store.thread_id, project_id=store.project_id,
        run_id=store.run_id, request_message=human, principal={"kind": "local", "token_epoch": 0})

    async def principal(_):
        return require_current_user()

    control = ApprovalRuntime(store, config=legacy.config, app_config=legacy.app_config,
        task_policy=policy, task_contract=build_task_contract(policy), principal_check=principal)
    await control.initialize()
    return engine, store, control, human


@pytest.mark.parametrize("source", ["self_contained", "provided_material", "public_source", "project"])
@pytest.mark.parametrize("operation", ["read", "compose", "compute"])
def test_generic_result_operation_is_independent_of_its_source(source, operation):
    task = "整理材料并交付所需结果。"
    route = CurrentRouteGoal(role="outcome", outcome_basis="交付一份使用全部所需输入的完整成果", task=task,
        need=source, output="answer", operation=operation,
        input_refs=["a" * 64] if source == "provided_material" else [],
        delivery_target={"kind": "conversation_file", "filename": "result.txt"})
    goals = assess_request(task, [route], coordination_version=1)
    assert len(goals) == 1 and goals[0].operation == operation
    assert goals[0].delivery_target == {"kind": "conversation_file", "filename": "result.txt"}
    with pytest.raises(ValueError, match="server-issued"):
        assess_request(task, [route])


@pytest.mark.asyncio
async def test_private_contract_survives_restart_and_cannot_be_replaced_by_work_order(tmp_path):
    engine, store, control, human = await controller(tmp_path)
    try:
        goals = (UserGoal("g1", human.text, need="self_contained", output="answer", operation="compose"),)
        await control.bind_task_goals(goals)
        snapshot = await store.snapshot()
        restored = ApprovalRuntime(store, config=control.config, app_config=control.app_config,
            saved=snapshot["runtime"], principal_check=control.principal_check)
        assert restored.task_contract_ref == control.task_contract_ref
        assert restored.selected_inputs(["g1"]) == []
        with pytest.raises(ApprovalConflict, match="不能.*改写"):
            await restored.bind_task_goals((UserGoal("g1", "different task"),))
        with pytest.raises(ApprovalConflict):
            restored.selected_inputs(["other-goal"])
        for mutation in ({"version": 2}, {"version": True}, {"goals": []}, {"content_hash": "0" * 64}):
            changed = {**copy.deepcopy(control.task_contract), **mutation}
            with pytest.raises(ApprovalConflict):
                validate_task_contract(changed, control.task_policy)
        assert control.result_refs is not None
        info = ApprovalMiddleware(control).phase_info()
        assert "read_result" in info["tools"] and not {"read_conversation_file", "write_conversation_file", "web_search"} & set(info["tools"])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_route_middleware_commits_contract_before_dispatch_without_parent_execution_tools(tmp_path):
    engine, store, control, human = await controller(tmp_path)
    try:
        middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control))

        async def classify(req):
            assert any(message.name == "goal_intake" for message in req.messages)
            assert {tool.name for tool in req.tools} <= {"ndt_action", "ndt_delivery", "ask_clarification"}
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "classify", "name": "ndt_delivery", "args": {
                "kind": "route", "routes": [{"role": "outcome", "outcome_basis": "交付完整说明", "task": human.text,
                "need": "self_contained", "output": "answer", "operation": "compose"}]}}])])

        result = await middleware.awrap_model_call(request([human]), classify)
        call = result.result[-1].tool_calls[0]
        assert call["args"]["action"]["operation"] == "delegate_temporary"
        assert call["args"]["action"]["tools"] == []
        assert call["args"]["action"]["user_goal_ids"] == ["g1"]
        saved = await store.snapshot()
        assert saved["runtime"]["task_contract"]["state"] == "ready"
        assert saved["runtime"]["task_contract"]["goals"][0]["text"] == human.text
        assert result.result[-1].additional_kwargs["ndt_dispatch_scope"]
        assert not await store.list()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_inconsistent_second_receipt_does_not_accept_the_first(tmp_path):
    tasks = ["整理甲班记录", "整理乙班记录"]
    engine, store, control, human = await controller(tmp_path, "。".join(tasks))
    try:
        goals = tuple(UserGoal(f"g{i}", task, need="self_contained", output="answer", operation="compose")
                      for i, task in enumerate(tasks, 1))
        await control.bind_task_goals(goals)
        rows = []
        for goal in goals:
            child = await control.child(key=goal.id, assignment=goal.text, tools=["stage_progress"])
            child.info["budget_goal_ids"] = [goal.id]
            ref = await complete_submission(control.result_refs, store, child, goal.text, call_id=goal.id)
            await read_all(control.result_refs, ref)
            rows.append(GoalResult(goal_id=goal.id, answer=goal.text, source_call_ids=[goal.id],
                                   result_ref=ref, review_note="已逐项比对原始记录及交付内容。"))
        review = LeadReview(kind="professional", goal_results=rows)
        with pytest.raises(ValueError, match="differs"):
            await commit_result_review(control, review, [rows[0], rows[1].model_copy(update={"source_call_ids": ["g1"]})], goals)
        assert not (await store.snapshot())["runtime"]["result_refs"]["accepted"]
        await commit_result_review(control, review, rows, goals)
        assert len((await store.snapshot())["runtime"]["result_refs"]["accepted"]) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_long_result_requires_read_and_semantic_review_not_a_completion_claim(tmp_path):
    engine, store, control, human = await controller(tmp_path)
    try:
        goals = (UserGoal("g1", human.text, need="self_contained", output="answer", operation="compose"),)
        await control.bind_task_goals(goals)
        child = await control.child(key="real-work", assignment=human.text, tools=["stage_progress"])
        child.info["budget_goal_ids"] = ["g1"]
        body = "  Exact\r\n" + "完整正文。\n" * 5000 + " Tail  "
        ref = await complete_submission(control.result_refs, store, child, body)
        references = {"worker": ref.model_dump()}
        claim = LeadReview(kind="professional", goal_results=[GoalResult(goal_id="g1", answer="已经完成", source_call_ids=["worker"])])
        with pytest.raises(ValueError, match="original result"):
            await resolve_result_review(control, claim, references, goals)
        review = claim.model_copy(update={"goal_results": [claim.goal_results[0].model_copy(update={
            "result_ref": ref, "review_note": "逐项复核全文与原始输入、结构及完整性要求相符。"})]})
        with pytest.raises(ValueError, match="complete original"):
            await resolve_result_review(control, review, references, goals)
        context = await result_review_context(control, references)
        assert body not in context and "read_result" in context
        assert await read_all(control.result_refs, ref) == body
        resolved = await resolve_result_review(control, review, references, goals)
        assert resolved.goal_results[0].answer == body
        assert not control.state["result_refs"]["accepted"]
        await commit_result_review(control, resolved, resolved.goal_results, goals)
        assert (await store.snapshot())["runtime"]["result_refs"]["accepted"][ref.ref_id]["decision"] == "accepted"
        wrong = review.model_copy(update={"goal_results": [review.goal_results[0].model_copy(update={"goal_id": "g2"})]})
        with pytest.raises(ValueError):
            await resolve_result_review(control, wrong, references, (*goals, UserGoal("g2", "another")))
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_main_review_with_persisted_receipts_accepts_only_valid_declarations(tmp_path, duplicate):
    engine, store, control, human = await controller(tmp_path)
    try:
        goals = (UserGoal("g1", human.text, need="self_contained", output="answer", operation="compose"),)
        await control.bind_task_goals(goals)
        child = await control.child(key="real-work", assignment=human.text, tools=["stage_progress"])
        child.info["budget_goal_ids"] = ["g1"]
        body = "  原始成果含有完成任务所需的具体信息。\n\n"
        ref = await complete_submission(control.result_refs, store, child, body)
        action = {"operation": "delegate_temporary", "task": human.text, "role": "writer", "tools": [], "user_goal_ids": ["g1"]}
        call = {"id": "worker", "name": "ndt_action", "args": {"action": action}}
        dispatched = AIMessage(content="", tool_calls=[call], additional_kwargs={
            "ndt_dispatch_scope": digest([human.id, [("g1", human.text)]]), "ndt_delivery_validated": True})
        data = {**accepted_delivery(body, delegation_id=child.phase_id), "result_ref": ref.model_dump()}
        result = ToolMessage(content=json.dumps({"state": "succeeded", "data": data}), name="ndt_action", tool_call_id="worker")
        await store.record_call(digest([store.run_id, "lead", "worker"]), phase_id="lead", tool_name="ndt_action",
            arguments_hash=digest(call["args"]), state="completed", response=result.model_dump(mode="json"))
        middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control))

        async def review(req):
            visible = next(message for message in req.messages if message.name == "result_review")
            projected = json.loads(visible.content.partition("\n")[2])[0]
            assert projected["original_result"] == body
            assert projected["assigned_goals"] == [{"goal_id": "g1", "task": human.text,
                "context": [], "delivery_requirements": [], "execution_methods": []}]
            row = {"goal_id": "g1", "status": "completed", "source_call_ids": ["worker"],
                "result_ref": ref.model_dump(), "review_note": "全文具体回答了该任务，并满足原请求的交付要求。"}
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "review", "name": "ndt_delivery", "args": {
                "kind": "professional", "goal_results": [row, row] if duplicate else [row]}}])])

        response = await middleware.awrap_model_call(request([human, dispatched, result]), review)
        delivered = response.result[-1]
        if duplicate:
            assert not control.state["result_refs"]["accepted"]
            assert delivered.additional_kwargs["ndt_review_retry"]["reason"]
            assert json.loads((await result_review_context(control, {"worker": ref.model_dump()})).partition("\n")[2])[0]["original_result"] == body
            return
        assert delivered.content == body
        assert delivered.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "completed"
        assert not await store.list()
        assert len(control.state["children"]) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rejected_local_result_can_be_revised_once_and_only_new_body_is_accepted(tmp_path):
    engine, store, control, human = await controller(tmp_path, "名单：甲已确认、乙未确认。仅交付已确认者，不附过程或备注。")
    try:
        goals = (UserGoal("g1", human.text, need="self_contained", output="answer", operation="compose"),)
        await control.bind_task_goals(goals)
        control.research.resume_clock()
        middleware = FormalDraftDelegationMiddleware(approval_middleware=ApprovalMiddleware(control), research_run=control.research)
        messages = [human]
        scope = digest([human.id, [("g1", human.text)]])

        async def completed(call, body):
            child = await control.child(key=call["id"], assignment=call["args"]["action"]["task"], tools=["stage_progress"])
            child.info["budget_goal_ids"] = ["g1"]
            ref = await complete_submission(control.result_refs, store, child, body, call_id="submission-" + call["id"])
            result = ToolMessage(content=json.dumps({"state": "succeeded", "data": {
                **accepted_delivery(body, delegation_id=child.phase_id), "result_ref": ref.model_dump()}}),
                name="ndt_action", tool_call_id=call["id"])
            await store.record_call(digest([store.run_id, "lead", call["id"]]), phase_id="lead", tool_name="ndt_action",
                arguments_hash=digest(call["args"]), state="completed", response=result.model_dump(mode="json"))
            messages.extend([AIMessage(content="", tool_calls=[call], additional_kwargs={
                "ndt_dispatch_scope": scope, "ndt_delivery_validated": True}), result])
            return ref

        action = {"operation": "delegate_temporary", "role": "editor", "tools": [], "user_goal_ids": ["g1"], "task": human.text}
        original = await completed({"id": "original", "name": "ndt_action", "args": {"action": action}}, "甲\n备注：乙未确认。")
        correction = "删去所有备注，只保留已确认名单"

        async def revise(req):
            assert "ndt_action" in {tool.name for tool in req.tools}
            assert req.tool_choice != "ndt_delivery"
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "revision", "name": "ndt_action", "args": {
                "action": {**action, "task": human.text + "\n本次执行原请求中的步骤：" + correction}}}])])

        reply = await middleware.awrap_model_call(request(messages), revise)
        revision, = reply.result[-1].tool_calls
        assert correction in revision["args"]["action"]["task"]
        assert not control.state["result_refs"]["accepted"]
        revision_scope = digest(["result_revision", ["g1"]])
        assert control.research.recovery_attempts[revision_scope]["attempts"] == ["revision"]
        revised = await completed(revision, "甲")

        async def repeat(req):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "revision-again", "name": "ndt_action", "args": {
                "action": {**action, "task": human.text + "\n本次执行原请求中的步骤：再修改一次"}}}])])

        rejected = await middleware.awrap_model_call(request(messages), repeat)
        assert not rejected.result[-1].tool_calls
        assert "exhausted" in rejected.result[-1].additional_kwargs["ndt_dispatch_feedback"]
        assert control.research.recovery_attempts[revision_scope]["attempts"] == ["revision"]

        async def accept(req):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "accept", "name": "ndt_delivery", "args": {
                "kind": "professional", "goal_results": [{"goal_id": "g1", "status": "completed", "source_call_ids": ["revision"],
                    "result_ref": revised.model_dump(), "review_note": "全文只有已确认者，已删除未确认者和备注。"}]}}])])

        final = await middleware.awrap_model_call(request(messages), accept)
        assert final.result[-1].content == "甲"
        accepted = (await store.snapshot())["runtime"]["result_refs"]["accepted"]
        assert set(accepted) == {revised.ref_id} and original.ref_id not in accepted
        assert not await store.list()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_legacy_ledger", [False, True])
@pytest.mark.parametrize("same_goal", [False, True])
async def test_legacy_local_revisions_in_one_response_share_each_goals_allowance(with_legacy_ledger, same_goal):
    from app.ndt.research import ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig
    from test_ndt_auto_delegation import record_handoffs

    tasks = ["整理所给甲组名单", "整理所给乙组名单"]
    messages = [HumanMessage(content="；".join(tasks), id="legacy-revision-request")]
    middleware = FormalDraftDelegationMiddleware(ResearchRun(ResearchBudgetConfig()) if with_legacy_ledger else None)

    async def classify(req):
        return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "route", "name": "ndt_delivery", "args": {
            "kind": "route", "routes": [{"role": "outcome", "outcome_basis": "整理本组的完整名单", "task": task,
                "need": "self_contained", "output": "answer", "operation": "compose"} for task in tasks]}}])])

    messages.append((await middleware.awrap_model_call(request(messages), classify)).result[-1])
    actions = [{"operation": "delegate_temporary", "role": "editor", "tools": [],
                "user_goal_ids": [f"g{index + 1}"], "task": task} for index, task in enumerate(tasks)]

    async def dispatch(req):
        return ModelResponse(result=[AIMessage(content="", tool_calls=[
            {"id": f"original-{index}", "name": "ndt_action", "args": {"action": action}}
            for index, action in enumerate(actions)])])

    original = (await middleware.awrap_model_call(request(messages), dispatch)).result[-1]
    assert len(original.tool_calls) == 2
    messages.append(original)
    actions = [call["args"]["action"] for call in original.tool_calls]
    messages.extend(ToolMessage(name="ndt_action", tool_call_id=call["id"], content=json.dumps({
        "state": "succeeded", "data": accepted_delivery("已整理名单。")}, ensure_ascii=False)) for call in original.tool_calls)
    await record_handoffs(middleware, messages)

    async def revise(req):
        assert req.tool_choice == "required" and "ndt_action" in {tool.name for tool in req.tools}
        proposed = [actions[0], actions[0 if same_goal else 1]]
        return ModelResponse(result=[AIMessage(content="", tool_calls=[
            {"id": f"revision-{index}", "name": "ndt_action", "args": {"action": {
                **action, "task": action["task"] + "\n本次执行原请求中的步骤：" + correction}}}
            for index, (action, correction) in enumerate(zip(proposed, ["修正遗漏条目", "修正多余条目"]))])])

    result = (await middleware.awrap_model_call(request(messages), revise)).result[-1]
    assert [call["id"] for call in result.tool_calls] == (["revision-0"] if same_goal else ["revision-0", "revision-1"])
    if same_goal:
        assert "bounded revision" in result.additional_kwargs["ndt_dispatch_feedback"]
    else:
        assert not result.additional_kwargs.get("ndt_dispatch_feedback")


@pytest.mark.asyncio
@pytest.mark.parametrize(("request_text", "context", "name", "expected"), [
    ("保存清单至 answer.md", "", "answer.md", "甲\n乙\n"),
    ("保存清单，名称自拟。", "请在答复中注明文件名称。", None, "answer.md"),
    ("保存清单至 answer.md，返回正文和文件名。", "", "answer.md", "answer.md\n\n甲\n乙\n"),
    ("保存清单至 answer.md，保留“仅返回文件名”字样。", "", "answer.md", "甲\n乙\n"),
    ("保存清单，别告诉我文件名。", "", None, "甲\n乙\n"),
    ("Save the list and reply with only the filename.", "", None, "answer.md"),
])
async def test_file_review_requires_the_saved_bytes_at_submission_and_acceptance(
    tmp_path, monkeypatch, request_text, context, name, expected,
):
    from test_ndt_task_outputs import save_file

    from app.ndt import conversation_files, result_refs
    from deerflow.config.paths import Paths

    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(conversation_files, "get_paths", lambda: paths)
    monkeypatch.setattr(result_refs, "get_paths", lambda: paths)
    engine, store, control, human = await controller(tmp_path, request_text + context)
    try:
        goals = (UserGoal("g1", request_text, need="self_contained", output="answer", operation="compose",
            worker_context=(context,) if context else (), delivery_target={"kind": "conversation_file", "filename": name}),)
        await control.bind_task_goals(goals)
        child = await control.child(key="file-work", assignment=human.text, tools=["write_conversation_file", "stage_progress"])
        child.info.update(budget_goal_ids=["g1"], input_refs=[], require_stage_report=True)
        control.research.resume_clock()
        await save_file(store, phase=child.phase_id, text="甲\n乙\n")
        middleware = ApprovalMiddleware(control, child=child)
        call = {"name": "stage_progress", "id": "wrong-body", "args": {
            "outcome": "complete", "summary": "文件已生成", "result_body": "甲\n", "remaining": []}}

        async def handler(req):
            raise AssertionError("A different body must not become an accepted stage")

        result = await middleware.awrap_tool_call(SimpleNamespace(tool_call=call, tool=middleware.tools[0],
            runtime=SimpleNamespace(context={}, state={}), state={"messages": []}), handler)
        assert result.status == "error" and json.loads(result.content)["reason"] == "file_body_mismatch"
        outputs = await control.conversation_outputs(child)
        child.info.update(status="completed", response={"execution_status": "completed",
            "delegation_receipt": {"conversation_outputs": outputs}})
        for i, body in enumerate(("甲\n", "甲\n乙\n")):
            ref = await complete_submission(control.result_refs, store, child, body, call_id=f"submitted-{i}")
            await read_all(control.result_refs, ref)
            review = LeadReview(kind="general", goal_results=[GoalResult(goal_id="g1", source_call_ids=["worker"],
                result_ref=ref, review_note="核对保存文件与本次交付正文逐字一致。")])
            if i == 0:
                with pytest.raises(ValueError, match="file content"):
                    await resolve_result_review(control, review, {"worker": ref.model_dump()}, goals)
                assert not control.state["result_refs"]["accepted"]
            else:
                resolved = await resolve_result_review(control, review, {"worker": ref.model_dump()}, goals)
                await commit_result_review(control, resolved, resolved.goal_results, goals)
                assert resolved.goal_results[0].answer == expected
                assert await control.result_refs.resolve_accepted(ref.ref_id, ref.content_hash) == body
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_cannot_finish_file_task_without_actually_writing_it(tmp_path):
    engine, store, control, human = await controller(tmp_path, "生成一份简短记录并交付文件。")
    try:
        await control.bind_task_goals((UserGoal("g1", human.text, need="self_contained", output="answer", operation="compose",
            delivery_target={"kind": "conversation_file", "filename": "record.txt"}),))
        child = await control.child(key="file-work", assignment=human.text, tools=["write_conversation_file", "stage_progress"])
        child.info.update(budget_goal_ids=["g1"], input_refs=[], require_stage_report=True)
        middleware = ApprovalMiddleware(control, child=child)
        control.research.resume_clock()
        call = {"name": "stage_progress", "id": "premature", "args": {
            "outcome": "complete", "summary": "文件已生成", "result_body": "已生成 record.txt", "remaining": []}}
        executed = []

        async def handler(req):
            executed.append(req)
            raise AssertionError("The incomplete stage must not be accepted")

        result = await middleware.awrap_tool_call(SimpleNamespace(tool_call=call, tool=middleware.tools[0],
            runtime=SimpleNamespace(context={}, state={}), state={"messages": []}), handler)
        assert result.status == "error" and json.loads(result.content)["reason"] == "missing_required_output"
        assert not executed and "stage_report" not in child.info and not await store.list()
    finally:
        await engine.dispose()
