"""A new run must explicitly adopt an old plan, even when local goal IDs coincide."""
import copy
import hashlib
import json

import pytest
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import event
from test_ndt_auto_delegation import request
from test_ndt_plan_coordination import accepted_delivery, blocked, node, plan_history, review_for
from test_ndt_task_contract import controller

from app.ndt import conversation_files as files
from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, current_approval_runtime, plan_node_acceptance
from app.ndt.delivery_goals import UserGoal
from app.ndt.expert_handoff import ExpertHandoff
from app.ndt.json_utils import canonical_json_hash
from app.ndt.planning import PlanStore, execute_persisted_plan, plan_input_questions
from app.ndt.task_authorization import build_task_policy
from app.ndt.task_contract import adopted_plan_goal_ids, bind_contract_goals, bind_plan_adoption, build_task_contract, contract_reference
from app.ndt.tools import PlanInput, PlanNode
from deerflow.config.paths import Paths


def original_policy(control):
    return build_task_policy(owner=control.store.owner, thread_id=control.store.thread_id, project_id=control.store.project_id,
        run_id="origin-run", request_message=HumanMessage(content="Original plan request", id="origin-request"),
        principal={"kind": "local", "token_epoch": 0})


async def saved_plan(control, *, inputs=(), split=False):
    store = PlanStore(control.store.sf, owner=control.store.owner,
                      thread_id=control.store.thread_id, project_id=control.store.project_id)
    policy = original_policy(control)
    goals = ([UserGoal("g1", "Read first source", input_refs=(inputs[0]["input_ref"],)),
              UserGoal("g2", "Read second source", input_refs=(inputs[1]["input_ref"],))] if split else
             [UserGoal("g1", "Original plan request", input_refs=tuple(source["input_ref"] for source in inputs))])
    original = bind_contract_goals(build_task_contract(policy, inputs=inputs), goals)
    origin_store = ApprovalStore(control.store.sf, owner=control.store.owner, thread_id=control.store.thread_id,
                                project_id=control.store.project_id, run_id=policy["scope"]["run_id"])
    await origin_store.save(config={}, runtime={"task_policy": policy, "task_contract": original})
    first = await store.create([node("left"), node("right").model_copy(update={"user_goal_ids": ["g2"] if split else ["g1"]})],
                               coordination_version=1, contract_ref=contract_reference(original))
    await store.save(first.plan_id, expected_revision=first.revision, status="blocked", results=[blocked("left"), blocked("right")])
    return store, await store.read(first.plan_id)


@pytest.mark.asyncio
async def test_actual_reply_persists_current_goal_and_adoption_before_atomic_resume(tmp_path):
    engine, approval_store, control, human = await controller(tmp_path, "Confirmed sample")
    try:
        store, first = await saved_plan(control)
        reviewed = await store.review_inputs(first.plan_id, expected_revision=first.revision, reviews=[review_for(first)])
        question = plan_input_questions(reviewed)[0]
        mark = {**question, "coordination_version": 1, "turn": "original-user"}
        call = {"name": "ask_clarification", "id": question["call_id"], "args": {"question": question["question"]}}
        history = plan_history(reviewed, questions=[question])
        messages = [*history, AIMessage(content="", tool_calls=[call], additional_kwargs={"ndt_plan_clarification": mark}),
            ToolMessage(name="ask_clarification", tool_call_id=call["id"], id=f"clarification:{call['id']}", content=question["question"]),
            AIMessage(name="ask_clarification", id=f"clarification:{call['id']}:assistant", content=question["question"]), human]
        middleware = FormalDraftDelegationMiddleware(plan_store=store, approval_middleware=ApprovalMiddleware(control))
        async def no_model(_):
            pytest.fail("An authenticated reply does not need a second interpretation")
        response = await middleware.awrap_model_call(request(messages), no_model)
        action = response.result[-1].tool_calls[0]["args"]["action"]
        snapshot = await approval_store.snapshot()
        assert snapshot["runtime"]["task_contract"]["state"] == "ready"
        adoption = snapshot["runtime"]["plan_adoptions"][first.plan_id]
        assert adoption["origin_contract_ref"] == first.coordination_contract["contract_ref"] and adoption["question"]["source_message_id"] == human.id
        assert adoption["inherited_input_refs"] == {}
        restored = ApprovalRuntime(approval_store, config=control.config, app_config=control.app_config,
            saved=snapshot["runtime"], principal_check=control.principal_check)
        calls = []
        async def execute(_):
            calls.append(plan_node_acceptance.get()["review_scope"])
            assert restored.selected_inputs(calls[-1]["user_goal_ids"]) == []
            return {"state": "succeeded", "data": accepted_delivery("Completed")}
        token = current_approval_runtime.set(restored)
        try:
            await execute_persisted_plan(PlanInput.model_validate(action), store=store, execute_action=execute,
                node_factory=PlanNode.model_validate, coordination_version=1, contract_ref=restored.task_contract_ref)
        finally:
            current_approval_runtime.reset(token)
        assert len(calls) == 2 and all(scope["user_goal_ids"] == ["g1"] for scope in calls)
        assert all(row["handoff"]["resolved_inputs"][0]["source_message_id"] == human.id
                   for row in (await store.read(first.plan_id)).results)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_matching_goal_name_cannot_adopt_old_plan_and_mutated_definition_is_rejected(tmp_path):
    engine, _, control, human = await controller(tmp_path)
    try:
        store, original = await saved_plan(control)
        goal = UserGoal("g1", f"继续计划 {original.plan_id}", output="answer", operation="execute_plan")
        await control.bind_task_goals((goal,))
        calls = []
        async def execute(action):
            calls.append(action)
            return {"state": "succeeded", "data": accepted_delivery("Completed")}
        token = current_approval_runtime.set(control)
        try:
            with pytest.raises(ApprovalConflict, match="明确承接"):
                await execute_persisted_plan(PlanInput(operation="plan", resume_plan_id=original.plan_id, expected_revision=original.revision),
                    store=store, execute_action=execute, node_factory=PlanNode.model_validate,
                    coordination_version=1, contract_ref=control.task_contract_ref)
        finally:
            current_approval_runtime.reset(token)
        assert calls == [] and (await store.read(original.plan_id)).revision == original.revision
        await bind_plan_adoption(control, store, original, goal, selection="id")
        assert adopted_plan_goal_ids(control, original, "left") == ["g1"]
        changed = copy.deepcopy(original)
        changed.nodes[0]["task"] = "A substituted task"
        with pytest.raises(ApprovalConflict, match="明确承接"):
            adopted_plan_goal_ids(control, changed, "left")
        control.state["plan_adoptions"][original.plan_id]["scope"]["owner"] = "someone-else"
        with pytest.raises(ApprovalConflict):
            adopted_plan_goal_ids(control, original, "left")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_adoption_save_failure_leaves_no_current_contract_or_memory_mapping(tmp_path):
    engine, approval_store, control, _ = await controller(tmp_path)
    try:
        store, original = await saved_plan(control)
        goal = UserGoal("new-goal", f"继续计划 {original.plan_id}", output="answer", operation="execute_plan")
        def failure(connection, cursor, statement, parameters, context, many):
            if statement.lstrip().upper().startswith("INSERT") and "ndt_execution_snapshots" in statement:
                raise RuntimeError("injected adoption save failure")
        event.listen(engine.sync_engine, "before_cursor_execute", failure)
        try:
            with pytest.raises(RuntimeError, match="adoption save"):
                await bind_plan_adoption(control, store, original, goal, selection="id")
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", failure)
        assert control.task_contract["state"] == "pending_intake"
        assert not control.state.get("plan_adoptions")
        assert (await approval_store.snapshot())["runtime"]["task_contract"]["state"] == "pending_intake"
        await bind_plan_adoption(control, store, original, goal, selection="id")
        assert adopted_plan_goal_ids(control, original, "left") == ["new-goal"]
        assert control.state["plan_adoptions"][original.plan_id]["nodes"]["left"]["original_goal_ids"] == ["g1"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
async def test_original_uploads_are_reissued_for_reply_and_kept_per_node_after_restart(tmp_path, monkeypatch, changed):
    engine, approval_store, control, human = await controller(tmp_path, "Confirmed shared label")
    paths = Paths(str(tmp_path / "uploads"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    try:
        directory = paths.sandbox_uploads_dir(control.store.thread_id, user_id=control.store.owner)
        directory.mkdir(parents=True)
        for name, text in (("left.txt", "private left material"), ("right.txt", "private right material")):
            (directory / name).write_text(text, encoding="utf-8")
        sources = files.describe_conversation_inputs(owner=control.store.owner, thread_id=control.store.thread_id,
            request_ref=original_policy(control)["request_ref"], files=[{"filename": "left.txt"}, {"filename": "right.txt"}])
        store, first = await saved_plan(control, inputs=sources, split=True)
        reviewed = await store.review_inputs(first.plan_id, expected_revision=first.revision, reviews=[review_for(first)])
        question = plan_input_questions(reviewed)[0]
        call = {"name": "ask_clarification", "id": question["call_id"], "args": {"question": question["question"]}}
        mark = {**question, "coordination_version": 1, "turn": "original-user"}
        messages = [*plan_history(reviewed, questions=[question]), AIMessage(content="", tool_calls=[call],
            additional_kwargs={"ndt_plan_clarification": mark}),
            ToolMessage(name="ask_clarification", tool_call_id=call["id"], id=f"clarification:{call['id']}", content=question["question"]),
            AIMessage(name="ask_clarification", id=f"clarification:{call['id']}:assistant", content=question["question"]), human]
        middleware = FormalDraftDelegationMiddleware(plan_store=store, approval_middleware=ApprovalMiddleware(control))
        async def no_model(_):
            pytest.fail("Reply adoption must not rediscover private inputs with a model")
        if changed:
            (directory / "left.txt").write_text("Changed after original contract", encoding="utf-8")
            rejected = await middleware.awrap_model_call(request(messages), no_model)
            assert not rejected.result[-1].tool_calls and "计划状态已变化" in rejected.result[-1].text
            assert control.task_contract["state"] == "pending_intake" and not control.state.get("plan_adoptions")
            assert (await store.read(first.plan_id)).revision == reviewed.revision
            return
        response = await middleware.awrap_model_call(request(messages), no_model)
        action = response.result[-1].tool_calls[0]["args"]["action"]
        snapshot = await approval_store.snapshot()
        adoption = snapshot["runtime"]["plan_adoptions"][first.plan_id]
        mapping = adoption["inherited_input_refs"]
        assert set(mapping) == {source["input_ref"] for source in sources}
        assert all(old != new for old, new in mapping.items())
        contract = snapshot["runtime"]["task_contract"]
        assert set(contract["goals"][0]["input_refs"]) == set(mapping.values())
        assert all(source["request_ref"] == control.task_policy["request_ref"] for source in contract["inputs"].values())
        assert all(source["input_ref"] not in contract["inputs"] for source in sources)
        restored = ApprovalRuntime(approval_store, config=control.config, app_config=control.app_config,
            saved=snapshot["runtime"], principal_check=control.principal_check)
        observed = {}
        async def execute(_):
            scope = plan_node_acceptance.get()["review_scope"]
            selected = restored.selected_inputs(scope["user_goal_ids"])
            assert len(selected) == 1
            source = selected[0]
            observed[scope["node_id"]] = files.read_conversation_input(source, owner=restored.store.owner,
                thread_id=restored.store.thread_id)["text"]
            return {"state": "succeeded", "data": accepted_delivery("Completed original material")}
        token = current_approval_runtime.set(restored)
        try:
            await execute_persisted_plan(PlanInput.model_validate(action), store=store, execute_action=execute,
                node_factory=PlanNode.model_validate, coordination_version=1, contract_ref=restored.task_contract_ref)
        finally:
            current_approval_runtime.reset(token)
        assert observed == {"left": "private left material", "right": "private right material"}
        assert "private left material" not in response.result[-1].model_dump_json()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("question", "selection"), [("继续之前的计划", "unique"), ("继续最近的计划", "latest")])
async def test_real_intake_adopts_single_requested_plan_before_sealing_inputs(tmp_path, monkeypatch, question, selection):
    engine, approval_store, control, human = await controller(tmp_path, question)
    paths = Paths(str(tmp_path / "uploads"))
    monkeypatch.setattr(files, "get_paths", lambda: paths)
    try:
        directory = paths.sandbox_uploads_dir(control.store.thread_id, user_id=control.store.owner)
        directory.mkdir(parents=True)
        (directory / "source.txt").write_text("Original input retained", encoding="utf-8")
        sources = files.describe_conversation_inputs(owner=control.store.owner, thread_id=control.store.thread_id,
            request_ref=original_policy(control)["request_ref"], files=[{"filename": "source.txt"}])
        store, saved = await saved_plan(control, inputs=sources)
        middleware = FormalDraftDelegationMiddleware(plan_store=store, approval_middleware=ApprovalMiddleware(control))
        async def route(_):
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "route", "args": {
                "kind": "route", "routes": [{"role": "outcome", "task": question, "outcome_basis": question,
                    "need": "project", "output": "answer", "operation": "execute_plan", "constraints": {"plan_selection": selection}}]}}])])
        response = await middleware.awrap_model_call(request([human]), route)
        action = response.result[-1].tool_calls[0]["args"]["action"]
        assert action["inspect_plan_id"] == saved.plan_id and action["expected_revision"] == saved.revision
        snapshot = await approval_store.snapshot()
        adoption = snapshot["runtime"]["plan_adoptions"][saved.plan_id]
        assert adoption["selection"] == selection
        assert len(snapshot["runtime"]["task_contract"]["goals"][0]["input_refs"]) == 1
        assert (await store.read(saved.plan_id)).revision == saved.revision
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_origin_contract_lookup_checks_owner_project_thread_and_exact_revision(tmp_path):
    engine, store, control, _ = await controller(tmp_path)
    try:
        _, plan = await saved_plan(control)
        reference = plan.coordination_contract["contract_ref"]
        found = await store.read_origin_contract(reference, store.thread_id)
        assert contract_reference(found) == reference and "task_policy" not in found
        for field in ("owner", "project_id", "thread_id"):
            scope = {"owner": store.owner, "project_id": store.project_id, "thread_id": store.thread_id, "run_id": store.run_id}
            scope[field] = "other"
            foreign = ApprovalStore(store.sf, **scope)
            with pytest.raises(ApprovalConflict):
                await foreign.read_origin_contract(reference, scope["thread_id"])
        with pytest.raises(ApprovalConflict, match="修订或内容"):
            await store.read_origin_contract({**reference, "content_hash": "0" * 64}, store.thread_id)
        duplicate = ApprovalStore(store.sf, owner=store.owner, project_id=store.project_id, thread_id=store.thread_id, run_id="duplicate")
        await duplicate.save(config={}, runtime={"task_policy": original_policy(control), "task_contract": found})
        with pytest.raises(ApprovalConflict, match="唯一"):
            await store.read_origin_contract(reference, store.thread_id)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_review_reuses_exact_worker_goal_text_without_broadcasting_file_inputs(tmp_path):
    engine, _, control, _ = await controller(tmp_path)
    try:
        goal = UserGoal("g1", "Read the report. The location is Site A.", output="answer", operation="read")
        await control.bind_task_goals((goal,))
        store = PlanStore(control.store.sf, owner=control.store.owner, thread_id=control.store.thread_id, project_id=control.store.project_id)
        first = await store.create([node("left"), node("right")], coordination_version=1, contract_ref=control.task_contract_ref)
        await store.save(first.plan_id, expected_revision=first.revision, status="blocked", results=[blocked("left"), blocked("right")])
        saved = await store.read(first.plan_id)
        review = review_for(saved, disposition="available", known_source_ref={"kind": "goal_context", "goal_id": "g1",
            "quote": "The location is Site A.", "value": "A model-invented replacement"})
        token = current_approval_runtime.set(control)
        try:
            reviewed = await store.review_inputs(saved.plan_id, expected_revision=saved.revision, reviews=[review],
                                                validate_source=control.validate_plan_input_source)
            actual = reviewed.results[0]["handoff"]["resolved_sources"][0]["source_ref"]
            assert actual["value"] == "The location is Site A." and actual["input_ref"] != review.input_ref
            calls = []
            async def execute(action):
                calls.append(action["task"])
                return {"state": "succeeded", "data": accepted_delivery("Completed")}
            await execute_persisted_plan(PlanInput(operation="plan", resume_plan_id=saved.plan_id, expected_revision=reviewed.revision),
                store=store, execute_action=execute, node_factory=PlanNode.model_validate, coordination_version=1,
                contract_ref=control.task_contract_ref, validate_source=control.validate_plan_input_source)
            assert len(calls) == 2 and all("The location is Site A." in call and "model-invented" not in call for call in calls)
        finally:
            current_approval_runtime.reset(token)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("resident_handoff", [False, True])
async def test_adopted_completed_independent_original_is_read_without_rerun(tmp_path, resident_handoff):
    engine, approval_store, control, human = await controller(tmp_path, "继续之前的计划")
    try:
        store, old = await saved_plan(control)
        original = "独立资料唯一结论：样品 QF-73 温度为 18.4℃，仅适用于密闭罐。"
        remaining = "剩余资料观察结论：试件 RT-26 位移为 7.1 毫米，仅用于初步比对。"
        data = accepted_delivery(original)
        receipt = data["delegation_receipt"]
        receipt.update(expert="ndt-data-analyst", task_fingerprint="f" * 64, tool_results={"by_name": {"stage_progress": 1}})
        data.update(expert="ndt-data-analyst", stage_outcome="complete")
        if resident_handoff:
            data["expert_handoff"] = ExpertHandoff(schema_version="ndt-expert-handoff-v1", delegation_id=receipt["delegation_id"],
                expert="ndt-data-analyst", task_fingerprint=receipt["task_fingerprint"], node_id="right", user_goal_ids=["g1"],
                execution_status="completed", action_verification="tool_verified", reported_outcome="complete",
                summary=original, summary_truncated=False, answer_sha256=hashlib.sha256(original.encode()).hexdigest(),
                remaining=[], actions=[], targets=[]).model_dump(mode="json")
        independent = {"node_id": "right", "worker": "temporary", "state": "completed", "reason": "accepted",
            "required_operations": [], "user_goal_ids": ["g1"], "attempts": [{"attempt": 1, "state": "completed"}], "data": data}
        old = await store.claim(old.plan_id, expected_revision=old.revision)
        await store.save(old.plan_id, expected_revision=old.revision, status="blocked", results=[
            {"node_id": "left", "worker": "temporary", "state": "failed", "reason": "worker_failed", "attempts": [], "data": None}, independent])
        saved = await store.read(old.plan_id)
        goal = UserGoal("g9", human.text, need="project", output="answer", operation="execute_plan", constraints={"plan_selection": "unique"})
        goal = await bind_plan_adoption(control, store, saved, goal, selection="unique")
        page = await store.inspect(saved.plan_id, node_id="right")
        reference = await store.accepted_delivery_reference(saved.plan_id, "right")
        assert await store.completed_text(saved.plan_id, "right", reference) == original
        action = {"operation": "plan", "resume_plan_id": saved.plan_id, "expected_revision": page["revision"], "retry_nodes": ["left"]}
        workers = []
        async def execute(_):
            workers.append(plan_node_acceptance.get()["review_scope"]["node_id"])
            return {"state": "succeeded", "data": accepted_delivery(remaining)}
        token = current_approval_runtime.set(control)
        try:
            completed = await execute_persisted_plan(PlanInput.model_validate(action), store=store, execute_action=execute,
                node_factory=PlanNode.model_validate, coordination_version=1, contract_ref=control.task_contract_ref)
        finally:
            current_approval_runtime.reset(token)
        assert workers == ["left"] and (await store.read(saved.plan_id)).results[1] == saved.results[1]
        scope = canonical_json_hash([human.id, [(goal.id, goal.text)]])
        history = [human]
        for call_id, args, payload in [
            ("inspect", {"operation": "plan", "inspect_plan_id": saved.plan_id, "inspect_node_id": "right"}, page),
            ("resume", action, completed),
        ]:
            call = {"name": "ndt_action", "id": call_id, "args": {"action": args}}
            reply = ToolMessage(name="ndt_action", tool_call_id=call_id, id=call_id + "-reply",
                content=json.dumps({"state": "succeeded", "data": payload}))
            history += [AIMessage(content="", tool_calls=[call], additional_kwargs={"ndt_dispatch_scope": scope,
                "ndt_plan_takeovers": {call_id: {"plan_id": saved.plan_id, "goal_id": goal.id}}}), reply]
            await approval_store.record_call(canonical_json_hash([approval_store.run_id, "lead", call_id]),
                phase_id="lead", tool_name="ndt_action", arguments_hash=canonical_json_hash(call["args"]), state="completed",
                response=reply.model_dump(mode="json"))
        middleware = FormalDraftDelegationMiddleware(plan_store=store, approval_middleware=ApprovalMiddleware(control))
        review_contexts = []
        async def finish(actual):
            review_contexts.append(json.dumps([json.loads(message.content) if isinstance(message, ToolMessage)
                else message.model_dump(mode="json") for message in actual.messages], ensure_ascii=False))
            return ModelResponse(result=[AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "finish", "args": {
                "kind": "professional", "goal_results": [{"goal_id": goal.id, "status": "completed",
                    "answer": original + "\n" + remaining, "source_call_ids": ["resume"]}]}}])])
        result = (await middleware.awrap_model_call(request(history), finish)).result[-1]
        assert original in result.text and remaining in result.text
        assert result.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "completed"
        assert workers == ["left"]
        assert review_contexts and all(original in context for context in review_contexts)
    finally:
        await engine.dispose()
