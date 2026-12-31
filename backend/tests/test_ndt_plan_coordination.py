"""Versioned plan input review and dependency intent, using real isolated SQLite."""
import asyncio
import hashlib
import json
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ndt_auto_delegation import record_handoffs, request
from test_ndt_execution_plan import accepted_delivery, delivery

from app.ndt.agent import FormalDraftDelegationMiddleware, _bind_plan_resume_inputs, _plan_clarification_reply
from app.ndt.json_utils import canonical_json_hash
from app.ndt.models import NdtExecutionPlanRow
from app.ndt.plan_handoff import PlanInputReview, PlanResumeInput
from app.ndt.planning import PlanConflictError, PlanNotFoundError, PlanStore, _plan_user_inputs, bind_plan_reply, execute_persisted_plan, plan_input_questions, recover_running_plans
from app.ndt.tools import PlanInput, PlanNode
from deerflow.tools.builtins import ask_clarification_tool

CONTRACT = {"version": 1, "contract_id": "a" * 64, "revision": 1, "content_hash": "b" * 64}


@pytest_asyncio.fixture
async def plan_store(tmp_path):
    engine = create_async_engine("sqlite+aiosqlite:///" + (tmp_path / "plans.db").as_posix())
    async with engine.begin() as connection:
        await connection.run_sync(lambda connection: NdtExecutionPlanRow.__table__.create(connection))
    store = PlanStore(async_sessionmaker(engine, expire_on_commit=False), owner="owner", thread_id="thread", project_id="")
    try:
        yield store, engine
    finally:
        await engine.dispose()


def node(name, **kwargs):
    return PlanNode(node_id=name, worker="temporary", role="worker", task=f"Complete {name}", user_goal_ids=["g1"], max_attempts=1, **kwargs)


def blocked(name, field="sample_label"):
    return {"node_id": name, "worker": "temporary", "state": "blocked", "reason": "human_input_required",
        "attempts": [{"attempt": 1, "state": "blocked"}], "data": None,
        "handoff": {"missing_inputs": [{"field": field, "kind": "user_input", "question": "Confirm the label."}], "resolved_inputs": []}}


async def shared_plan(store, *, legacy=False):
    plan = await store.create([node("left"), node("right"), node("independent")],
                             **({} if legacy else {"coordination_version": 1, "contract_ref": CONTRACT}))
    independent = {"node_id": "independent", "worker": "temporary", "state": "completed", "reason": "accepted",
                   "required_operations": [], "attempts": [{"attempt": 1, "state": "completed"}], "data": None}
    await store.save(plan.plan_id, expected_revision=plan.revision, status="blocked",
                     results=[blocked("left"), blocked("right"), independent])
    return await store.read(plan.plan_id)


def review_for(record, *, disposition="ask", recipients=None, input_ref="sample-label", **kwargs):
    return PlanInputReview(gap_ids=[row["handoff"]["missing_inputs"][0]["gap_id"] for row in record.results[:2]],
        input_ref=input_ref, recipient_fields=recipients if recipients is not None else [{"node_id": name, "field": "sample_label"} for name in ("left", "right")],
        disposition=disposition, reason="Both assigned steps require the same confirmed sample identity.",
        **({"question": "Which label identifies the sample?"} if disposition == "ask" else {}), **kwargs)


async def run_plan(store, action, execute, **kwargs):
    return await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", **action}), store=store,
        execute_action=execute, node_factory=PlanNode.model_validate, coordination_version=1, contract_ref=CONTRACT, **kwargs)


@pytest.mark.asyncio
async def test_shared_review_is_persisted_before_one_question_and_reply_claim_is_atomic(plan_store):
    store, engine = plan_store
    first = await shared_plan(store)
    calls = []
    async def execute(action, attempt):
        calls.append(action["task"])
        return {"state": "succeeded", "data": accepted_delivery("Completed")}
    reviewed = await run_plan(store, {"resume_plan_id": first.plan_id, "expected_revision": first.revision,
        "reviewed_inputs": [review_for(first).model_dump()]}, execute)
    assert calls == [] and len(reviewed["input_questions"]) == 1
    saved = await store.read(first.plan_id)
    question = reviewed["input_questions"][0]
    answers = bind_plan_reply(saved, question, value="actual user label", source_message_id="human-1",
        source_message_sha256="c" * 64, question_message_id=f"clarification:{question['call_id']}:assistant")
    with pytest.raises(PlanConflictError, match="every reviewed recipient"):
        _plan_user_inputs(answers[:1], {row["node_id"]: row for row in saved.results}, record=saved)
    handoffs = _plan_user_inputs(answers, {row["node_id"]: row for row in saved.results}, record=saved)
    def failure(connection, cursor, statement, parameters, context, many):
        if statement.startswith("UPDATE ndt_execution_plans"):
            raise RuntimeError("injected before commit")
    event.listen(engine.sync_engine, "before_cursor_execute", failure)
    try:
        with pytest.raises(RuntimeError, match="before commit"):
            await store.claim(saved.plan_id, expected_revision=saved.revision, handoffs=handoffs)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", failure)
    unchanged = await store.read(saved.plan_id)
    assert unchanged.revision == saved.revision
    assert all(not row["handoff"]["resolved_inputs"] for row in unchanged.results[:2])
    action = {"resume_plan_id": saved.plan_id, "expected_revision": saved.revision,
              "resume_inputs": [answer.model_dump() for answer in answers]}
    outcomes = await asyncio.gather(run_plan(store, action, execute), run_plan(store, action, execute), return_exceptions=True)
    assert sum(isinstance(result, PlanConflictError) for result in outcomes) == 1
    assert sum(isinstance(result, dict) for result in outcomes) == 1
    assert len(calls) == 2 and all("actual user label" in call for call in calls)
    final = await store.read(saved.plan_id)
    assert final.results[2] == first.results[2]
    for row in final.results[:2]:
        reply = row["handoff"]["resolved_inputs"][0]
        assert reply["source_message_id"] == "human-1" and reply["review_id"] == question["review_id"]
        assert reply["question_call_id"] == question["call_id"] and reply["answered_at_revision"] == saved.revision + 1
    assert plan_input_questions(final) == []


@pytest.mark.asyncio
async def test_misassigned_input_moves_without_touching_completed_node_or_inventing_an_answer(plan_store):
    store, _ = plan_store
    first = await shared_plan(store)
    source = first.results[0]["handoff"]["missing_inputs"][0]
    review = PlanInputReview(gap_ids=[source["gap_id"]], input_ref="different-resource-label",
        recipient_fields=[{"node_id": "right", "field": "other_label"}], disposition="ask",
        question="Confirm the other resource label.", reason="The source node does not use this separate resource.")
    corrected = await store.review_inputs(first.plan_id, expected_revision=first.revision, reviews=[review])
    assert corrected.results[0]["handoff"]["missing_inputs"] == []
    assert {gap["field"] for gap in corrected.results[1]["handoff"]["missing_inputs"]} == {"sample_label", "other_label"}
    assert len(plan_input_questions(corrected)) == 1
    assert corrected.results[2] == first.results[2]
    assert all(not row["handoff"]["resolved_inputs"] for row in corrected.results[:2])
    provenance = next(iter(corrected.results[0]["handoff"]["input_reviews"].values()))["source_gaps"][0]
    assert provenance["node_id"] == "left" and provenance["source_attempt"] == 1


@pytest.mark.asyncio
async def test_review_replacement_does_not_reissue_the_old_shared_question(plan_store):
    store, _ = plan_store
    first = await shared_plan(store)
    reviewed = await store.review_inputs(first.plan_id, expected_revision=first.revision, reviews=[review_for(first)])
    old = plan_input_questions(reviewed)[0]
    replacement = review_for(reviewed).model_copy(update={"question": "Confirm the shared sample label precisely."})
    current = await store.review_inputs(reviewed.plan_id, expected_revision=reviewed.revision, reviews=[replacement])
    assert len(plan_input_questions(current)) == 1 and plan_input_questions(current)[0]["review_id"] != old["review_id"]
    with pytest.raises(PlanConflictError, match="no longer matches"):
        bind_plan_reply(current, old, value="answer", source_message_id="human", source_message_sha256="d" * 64,
                        question_message_id=f"clarification:{old['call_id']}:assistant")


@pytest.mark.asyncio
async def test_existing_source_needs_server_verification_and_is_revalidated_before_execution(plan_store):
    store, _ = plan_store
    first = await shared_plan(store)
    proposal = review_for(first, disposition="available", known_source_ref={"input_ref": "sample-label"})
    with pytest.raises(PlanConflictError, match="server source verifier"):
        await store.review_inputs(first.plan_id, expected_revision=first.revision, reviews=[proposal])
    async def invalid(source, recipients):
        return True
    with pytest.raises(PlanConflictError, match="could not be verified"):
        await store.review_inputs(first.plan_id, expected_revision=first.revision, reviews=[proposal], validate_source=invalid)
    descriptor = {"input_ref": "sample-label", "content_hash": "f" * 64, "allowed_goal_ids": ["g1"]}
    async def valid(source, recipients):
        assert {row["node_id"] for row in recipients} <= {"left", "right"}
        return descriptor
    reviewed = await store.review_inputs(first.plan_id, expected_revision=first.revision, reviews=[proposal], validate_source=valid)
    assert not plan_input_questions(reviewed)
    async def never(action):
        pytest.fail("Source not revalidated before worker installation")
    with pytest.raises(PlanConflictError, match="cannot be revalidated"):
        await run_plan(store, {"resume_plan_id": reviewed.plan_id, "expected_revision": reviewed.revision, "retry_nodes": ["left"]}, never)
    assert (await store.read(first.plan_id)).revision == reviewed.revision


@pytest.mark.asyncio
async def test_protocol_and_scope_fail_closed_without_promoting_legacy(plan_store):
    store, _ = plan_store
    legacy = await shared_plan(store, legacy=True)
    assert legacy.coordination_contract is None
    with pytest.raises(PlanConflictError, match="Legacy"):
        await store.review_inputs(legacy.plan_id, expected_revision=legacy.revision, reviews=[])
    assert "coordination_version" not in PlanInput.model_json_schema()["properties"]
    other = PlanStore(store.sf, owner="other", thread_id=store.thread_id, project_id="")
    with pytest.raises(PlanNotFoundError):
        await other.read(legacy.plan_id)
    first = await shared_plan(store)
    async with store.sf() as session:
        await session.execute(update(NdtExecutionPlanRow).where(NdtExecutionPlanRow.plan_id == first.plan_id).values(
            definition_json={"nodes": first.nodes, "coordination_contract": {"version": 2, "contract_ref": CONTRACT}}))
        await session.commit()
    with pytest.raises(PlanConflictError, match="unsupported"):
        await store.read(first.plan_id)


@pytest.mark.asyncio
async def test_first_downstream_attempt_saves_exact_accepted_version_before_worker(plan_store):
    store, _ = plan_store
    nodes = [node("producer"), node("consumer", depends_on=["producer"])]
    plan = await store.create(nodes, coordination_version=1, contract_ref=CONTRACT)
    data = accepted_delivery("Accepted source")
    data["delegation_receipt"]["conversation_outputs"] = [{"filename": "source.md", "output_ref": "1" * 64, "content_hash": "2" * 64}]
    producer = {"node_id": "producer", "worker": "temporary", "state": "completed", "reason": "accepted",
                "attempts": [{"attempt": 2, "state": "completed"}], "data": data}
    consumer = {"node_id": "consumer", "worker": "temporary", "state": "blocked", "reason": "dependency_not_accepted", "attempts": [], "data": None}
    revision = await store.save(plan.plan_id, expected_revision=plan.revision, status="blocked", results=[producer, consumer])
    expected = [{"upstream_node_id": "producer", "source_attempt": 2, "output_ref": "1" * 64, "content_hash": "2" * 64}]
    calls = []
    async def execute(action, attempt):
        saved = await store.read(plan.plan_id)
        current = next(row for row in saved.results if row["node_id"] == "consumer")
        assert current["in_flight_attempt"]["dependency_inputs"] == expected
        assert current["dependency_inputs"] == attempt.node_contract["expected_output_bindings"] == expected
        assert '"source_attempt":2' in action["task"] and "2" * 64 in action["task"]
        calls.append(action)
        return {"state": "succeeded", "data": accepted_delivery("Finished")}
    result = await run_plan(store, {"resume_plan_id": plan.plan_id, "expected_revision": revision, "retry_nodes": ["consumer"]}, execute)
    assert result["status"] == "completed" and len(calls) == 1
    saved = await store.read(plan.plan_id)
    assert saved.results[1]["attempts"][-1]["dependency_inputs"] == expected
    assert saved.results[0]["attempts"] == producer["attempts"]


@pytest.mark.asyncio
async def test_lead_acceptance_and_output_pins_survive_crash_after_claim_before_scheduler(plan_store, monkeypatch):
    store, _ = plan_store
    plan = await store.create([node("producer"), node("consumer", depends_on=["producer"])], coordination_version=1, contract_ref=CONTRACT)
    data = delivery("Review this original")
    data["delegation_receipt"]["conversation_outputs"] = [{"filename": "draft.md", "output_ref": "3" * 64, "content_hash": "4" * 64}]
    answer_hash = hashlib.sha256(data["answer"].encode()).hexdigest()
    producer = {"node_id": "producer", "worker": "temporary", "state": "review_required", "reason": "lead_review_required",
                "attempts": [{"attempt": 1, "state": "review_required"}], "answer_sha256": answer_hash, "data": data}
    consumer = {"node_id": "consumer", "worker": "temporary", "state": "blocked", "reason": "dependency_not_accepted", "attempts": [], "data": None}
    await store.save(plan.plan_id, expected_revision=plan.revision, status="review_required", results=[producer, consumer])
    viewed = await store.inspect(plan.plan_id, node_id="producer")
    async def crash(*args, **kwargs):
        raise RuntimeError("process stopped after claim")
    monkeypatch.setattr("app.ndt.planning.execute_plan", crash)
    with pytest.raises(RuntimeError, match="after claim"):
        await run_plan(store, {"resume_plan_id": plan.plan_id, "expected_revision": viewed["revision"],
            "reviewed_nodes": [{"node_id": "producer", "answer_sha256": answer_hash, "note": "Reviewed the complete original and its stated scope."}]}, crash)
    await recover_running_plans(store.sf)
    saved = await store.read(plan.plan_id)
    assert saved.results[0]["state"] == "completed" and saved.results[0]["lead_review"]["answer_sha256"] == answer_hash
    assert saved.results[0]["accepted_output_bindings"][0]["content_hash"] == "4" * 64
    assert saved.results[1]["attempts"] == []
    reference = await store.accepted_delivery_reference(plan.plan_id, "producer")
    assert reference["source_attempt"] == 1 and await store.completed_text(plan.plan_id, "producer", reference) == data["answer"]


def plan_history(saved, *, questions):
    task = "核对资料并汇总成果"
    human = HumanMessage(content=task, id="original-user")
    call = {"name": "ndt_action", "id": "plan-start", "args": {"action": {"operation": "plan", "nodes": saved.nodes}}}
    return [human, AIMessage(content="", tool_calls=[call], additional_kwargs={
        "ndt_dispatch_scope": canonical_json_hash([human.id, [("g1", task)]])}),
        ToolMessage(name="ndt_action", tool_call_id=call["id"], content=json.dumps({"state": "blocked", "data": {
            "plan_id": saved.plan_id, "revision": saved.revision, "status": "blocked", "coordination_version": 1,
            "nodes": saved.results, "resumable_nodes": ["left", "right"], "input_questions": questions}}))]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale, deferrals", [(False, 1), (False, 2), (True, 1)])
async def test_deferred_plan_resume_reuses_only_review_of_the_same_delivery(stale, deferrals):
    from langchain.agents.middleware import AgentMiddleware
    from langchain_core.tools import StructuredTool
    from langgraph.checkpoint.memory import InMemorySaver
    from test_ndt_orchestrator_graph import Lead

    from app.ndt.orchestrator.graph import build_ndt_orchestrator
    from app.ndt.repositories import content_hash

    plan_id, task, text = "a" * 32, "汇总差额", "共取出六件，归还四件，差额两件。"
    note = "已比对两项原始记录及差额计算。"
    page = ToolMessage(id="page", name="inspect_plan", tool_call_id="inspect", content=json.dumps({
        "data": {"selected_node": {"definition": {"task": task}, "result": {"data": {"answer": text}}}}}))
    binding = {"plan_id": plan_id, "node_id": "summary", "revision": 8, "reason": "text_review_required",
               "task": task, "answer_sha256": content_hash(text), "pages": [(page.id, canonical_json_hash(page.content))],
               "offset": None}
    if stale:
        binding["approved_decision"] = {"call_id": "old", "note": "旧版的复核记录不能复用。",
                                        "answer_sha256": content_hash("旧版"), "attempt_call_ids": ["old"]}
    item = {"kind": "plan_semantic_review", "tool": "submit_plan_review", "call_id": "original", "binding": binding}
    model = Lead(responses=[AIMessage(content="", tool_calls=[{"name": "submit_plan_review", "id": "review",
        "args": {"decision": "accept", "note": note}}])])
    attempts = []

    class DeferResume(AgentMiddleware):
        async def awrap_tool_call(self, request, handler):
            call = request.tool_call
            attempts.append(call)
            if len(attempts) <= deferrals:
                return ToolMessage(name=call["name"], tool_call_id=call["id"], status="error", content=json.dumps({
                    "status": "blocked", "error_code": "subagent_response_limit", "tool_call_id": call["id"]}))
            return await handler(request)

    def resume_plan(plan_id: str, expected_revision: int, reviewed_nodes: list[dict]):
        return {"state": "succeeded", "data": {"plan_id": plan_id, "revision": expected_revision + 1, "status": "completed"}}

    graph = build_ndt_orchestrator(model=model, tools=[StructuredTool.from_function(resume_plan, description="Resume")],
        middleware=[DeferResume()], checkpointer=InMemorySaver(), interrupt_after=["record"])
    config = {"configurable": {"thread_id": "deferred-review"}}
    state = await graph.ainvoke({"messages": [HumanMessage(id="turn", content=task), page], "ndt_turn_id": "turn",
        "ndt_stage": "review", "ndt_continue": True, "ndt_pending_reviews": [item]}, config)
    for _ in range(deferrals):
        assert state["messages"][-1].status == "error"
        assert not state["ndt_feedback"].get("deferred")
        assert state["ndt_pending_reviews"][0]["binding"]["approved_decision"] == {
            "call_id": "review", "note": note, "answer_sha256": content_hash(text),
            "attempt_call_ids": [call["id"] for call in attempts]}
        state = await graph.ainvoke(None, config)
    assert state["messages"][-1].status == "success"
    assert not state["ndt_pending_reviews"] and not state["ndt_feedback"].get("deferred")
    assert model.bindings == [["submit_plan_review"]] and len(model.captured) == 1
    ids = [call["id"] for call in attempts]
    assert ids[0] == "review" and len(set(ids)) == len(ids) == deferrals + 1
    assert [m.tool_call_id for m in state["messages"] if isinstance(m, ToolMessage) and m.name == "resume_plan"] == ids
    expected = {"plan_id": plan_id, "expected_revision": 8,
        "reviewed_nodes": [{"node_id": "summary", "answer_sha256": content_hash(text), "note": note}]}
    assert all(call["name"] == "resume_plan" and call["args"] == expected for call in attempts)


@pytest.mark.asyncio
async def test_main_requests_semantic_input_review_before_asking_a_new_plan_gap(plan_store):
    store, _ = plan_store
    saved = await shared_plan(store)
    history = plan_history(saved, questions=[])
    middleware = FormalDraftDelegationMiddleware(plan_store=store)
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="")]))
    tools = [*request(history).tools, ask_clarification_tool]
    await record_handoffs(middleware, history)
    await middleware.awrap_model_call(request(history, tools=tools), handler)
    handler.assert_awaited_once()
    actual = handler.await_args.args[0]
    assert "ask_clarification" not in {tool.name for tool in actual.tools}
    review_context = next(message for message in actual.messages if message.name == "plan_input_review")
    assert saved.results[0]["handoff"]["missing_inputs"][0]["gap_id"] in review_context.text
    assert "reviewed_inputs" in review_context.text and "字段名" in review_context.text


@pytest.mark.asyncio
async def test_actual_reviewed_ask_and_user_reply_bind_all_recipients(plan_store):
    store, _ = plan_store
    first = await shared_plan(store)
    saved = await store.review_inputs(first.plan_id, expected_revision=first.revision, reviews=[review_for(first)])
    history = plan_history(saved, questions=plan_input_questions(saved))
    middleware = FormalDraftDelegationMiddleware(plan_store=store)
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="")]))
    tools = [*request(history).tools, ask_clarification_tool]
    await record_handoffs(middleware, history)
    ask = (await middleware.awrap_model_call(request(history, tools=tools), handler)).result[-1]
    assert len(ask.tool_calls) == 1 and ask.tool_calls[0]["name"] == "ask_clarification"
    call = ask.tool_calls[0]
    assert call["id"] == plan_input_questions(saved)[0]["call_id"]
    shown_id = f"clarification:{call['id']}:assistant"
    messages = [*history, ask, ToolMessage(name="ask_clarification", tool_call_id=call["id"], id=f"clarification:{call['id']}", content=call["args"]["question"]),
                AIMessage(name="ask_clarification", id=shown_id, content=call["args"]["question"]), HumanMessage(id="actual-user-reply", content="Confirmed sample")]
    parsed = _plan_clarification_reply(messages, len(messages) - 1)
    assert parsed is not None and parsed[1]["source_message_id"] == "actual-user-reply"
    resumed = (await middleware.awrap_model_call(request(messages, tools=tools), handler)).result[-1]
    action = resumed.tool_calls[0]["args"]["action"]
    assert action["retry_nodes"] == ["left", "right"]
    assert all(item["source_message_id"] == "actual-user-reply" and item["question_message_id"] == shown_id for item in action["resume_inputs"])
    forged = {**action, "resume_inputs": [{**action["resume_inputs"][0], "source_message_id": "model-forged"}]}
    with pytest.raises(ValueError, match="recipients or values"):
        _bind_plan_resume_inputs(forged, parsed, record=saved)
    messages[-2] = messages[-2].model_copy(update={"id": "not-an-actual-question"})
    assert _plan_clarification_reply(messages, len(messages) - 1) is None
    handler.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown_effect", [False, True])
async def test_reviewed_question_reply_reaches_safe_failed_recipient_but_not_unknown_effect(plan_store, unknown_effect):
    store, _ = plan_store
    first = await shared_plan(store)
    claimed = await store.claim(first.plan_id, expected_revision=first.revision)
    rows = claimed.results
    rows[1] = {"node_id": "right", "worker": "temporary", "state": "failed", "reason": "worker_failed",
        "attempts": [{"attempt": 1, "state": "failed"}], "data": None,
        **({"effect_status": "unknown"} if unknown_effect else {})}
    await store.save(first.plan_id, expected_revision=claimed.revision, status="blocked", results=rows)
    saved = await store.read(first.plan_id)
    review = PlanInputReview(gap_ids=[saved.results[0]["handoff"]["missing_inputs"][0]["gap_id"]],
        input_ref="corrected-resource-label", recipient_fields=[{"node_id": "right", "field": "resource_label"}],
        disposition="ask", reason="The missing label belongs only to the failed recipient's original task.",
        question="Which label identifies the recipient's resource?")
    if unknown_effect:
        with pytest.raises(PlanConflictError, match="unsafe"):
            await store.review_inputs(saved.plan_id, expected_revision=saved.revision, reviews=[review])
        assert (await store.read(saved.plan_id)).revision == saved.revision
        assert plan_input_questions(await store.read(saved.plan_id)) == []
        return
    reviewed = await store.review_inputs(saved.plan_id, expected_revision=saved.revision, reviews=[review])
    assert reviewed.results[1]["state"] == "failed"
    history = plan_history(reviewed, questions=plan_input_questions(reviewed))
    middleware = FormalDraftDelegationMiddleware(plan_store=store)
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content="")]))
    tools = [*request(history).tools, ask_clarification_tool]
    await record_handoffs(middleware, history)
    ask = (await middleware.awrap_model_call(request(history, tools=tools), handler)).result[-1]
    call = ask.tool_calls[0]
    messages = [*history, ask, ToolMessage(name="ask_clarification", tool_call_id=call["id"],
        id=f"clarification:{call['id']}", content=call["args"]["question"]),
        AIMessage(name="ask_clarification", id=f"clarification:{call['id']}:assistant", content=call["args"]["question"]),
        HumanMessage(id="actual-corrected-reply", content="Recipient label confirmed")]
    resumed = (await middleware.awrap_model_call(request(messages, tools=tools), handler)).result[-1]
    action = resumed.tool_calls[0]["args"]["action"]
    assert action["retry_nodes"] == ["right"] and action["resume_inputs"][0]["source_message_id"] == "actual-corrected-reply"
    with pytest.raises(PlanConflictError, match="unfinished, safely resumable"):
        _plan_user_inputs([PlanResumeInput.model_validate(item) for item in action["resume_inputs"]],
                          {row["node_id"]: row for row in reviewed.results})  # Legacy behavior stays unchanged.
    calls = []
    async def execute(order, attempt):
        calls.append(order["task"])
        return {"state": "succeeded", "data": accepted_delivery("Completed corrected recipient")}
    result = await run_plan(store, action, execute)
    assert len(calls) == 1 and "Recipient label confirmed" in calls[0]
    assert next(row for row in result["nodes"] if row["node_id"] == "right")["state"] == "completed"
    assert (await store.read(saved.plan_id)).results[2] == first.results[2]
    handler.assert_not_awaited()
