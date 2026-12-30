"""Independent delivery survives failed branches; audit and source gates stay real."""

import asyncio
import copy
import json
from unittest.mock import Mock

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_ndt_knowledge_handoff import original
from test_ndt_library import activate, build
from test_ndt_library import library as library
from test_ndt_library import request as library_request
from test_ndt_stage4 import gateway  # noqa: F401
from test_ndt_stage7 import ndt as ndt

from app.ndt.delegation import DelegationTrace, build_delegation_receipt
from app.ndt.kb.handoff import KnowledgeHandoffStore, KnowledgeReviewMiddleware
from app.ndt.kb.library_schemas import BuildRequest, Permissions, PolicyPatch
from app.ndt.kb.schemas import EvidenceRead
from app.ndt.planning import _assessment, _persisted_result, execute_plan
from app.ndt.tools import PlanInput


def result(answer, packet=None):
    data = {"answer": answer, "execution_status": "completed", "delegation_receipt": {
        "schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed", "actions": []}}
    if packet is not None:
        data["knowledge_evidence"] = packet
    return data


def messages(*deliveries):
    rows = [HumanMessage(content="Answer the independent questions and identify gaps.")]
    for call_id, operation, payload in deliveries:
        rows.extend([AIMessage(content="", tool_calls=[{"id": call_id, "name": "ndt_action", "args": {
            "action": {"operation": operation}}}]), ToolMessage(name="ndt_action", tool_call_id=call_id,
                content=json.dumps(payload, ensure_ascii=False))])
    return rows


def unavailable():
    return {"schema_version": "ndt-knowledge-handoff-v2", "status": "unavailable",
        "reason": "claim_bindings_failed", "claims": [{"statement": "SECRET_UNVERIFIED_CLAIM"}],
        "sources": [{"content": "SECRET_UNVERIFIED_SOURCE"}]}


def test_persisted_unavailable_evidence_is_not_misrepresented_as_a_page():
    saved = _persisted_result({"data": result("unverified", unavailable())})
    packet = saved["data"]["knowledge_evidence"]
    assert packet["status"] == "unavailable" and packet["reason"] == "claim_bindings_failed"
    assert "next_page" not in packet and "sources" not in packet


def test_recovered_read_failure_requires_review_without_reexecuting_node():
    trace = DelegationTrace("worker")
    trace.record(action_id="wrong-id", operation="dataset", state="failed", error_code="resource_unavailable", references={}, elapsed_ms=1)
    trace.record(action_id="correct-id", operation="dataset", state="succeeded", error_code=None,
        references={"dataset_id": "correct-id", "dataset_version": 1}, elapsed_ms=1)
    receipt = build_delegation_receipt(delegation_id="worker", fingerprint="", expert="ndt-data-analyst", role=None,
        execution_status="completed", trace=trace, ai_messages=[], tool_results=[], usage_records=[], queue_ms=0,
        execution_ms=1, cleanup_ms=0, elapsed_ms=1, web_enabled=False)
    assert receipt["verification"]["status"] == "lead_review_required"
    assert [action["state"] for action in receipt["actions"]] == ["failed", "succeeded"]
    plan = PlanInput.model_validate({"operation": "plan", "nodes": [{"node_id": "read", "worker": "ndt-data-analyst",
        "task": "read the selected dataset", "acceptance": "ndt_action_verified", "required_operations": ["dataset"], "max_attempts": 3}]})
    calls = []

    async def execute(action, attempt):
        calls.append(action)
        return {"state": "succeeded", "data": {**result("Dataset read and version confirmed."), "delegation_receipt": receipt}}

    run = asyncio.run(execute_plan(plan.nodes, execute))
    assert len(calls) == 1 and run["nodes"][0]["state"] == "review_required"
    # A saved old receipt is not forced through a new worker merely to reclassify its audit.
    receipt["verification"]["status"] = "action_failed"
    run = asyncio.run(execute_plan(plan.nodes, execute))
    assert len(calls) == 2 and run["nodes"][0]["state"] == "review_required"


@pytest.mark.parametrize("operation,effect", [("dataset", "unknown"), ("submit", "not_started"), ("submit", "unknown")])
def test_failed_write_or_unknown_effect_is_not_reclassified_as_read_recovery(operation, effect):
    trace = DelegationTrace("worker")
    trace.record(action_id="failed", operation=operation, state="failed", error_code="tool_failed",
        references={"effect_status": effect}, elapsed_ms=1)
    trace.record(action_id="succeeded", operation=operation, state="succeeded", error_code=None, references={}, elapsed_ms=1)
    receipt = build_delegation_receipt(delegation_id="worker", fingerprint="", expert="ndt-data-analyst", role=None,
        execution_status="completed", trace=trace, ai_messages=[], tool_results=[], usage_records=[], queue_ms=0,
        execution_ms=1, cleanup_ms=0, elapsed_ms=1, web_enabled=False)
    assert receipt["verification"]["status"] == "action_failed"


@pytest.mark.parametrize("refs,expected", [({}, "blocked"),
    ({"analysis_id": "analysis", "result_id": "accepted-result", "output_sha256": "a" * 64}, "review_required")])
def test_read_recovery_review_cannot_skip_deterministic_analysis_result_provenance(refs, expected):
    node = PlanInput.model_validate({"operation": "plan", "nodes": [{"node_id": "analysis", "worker": "ndt-data-analyst",
        "task": "read an accepted analysis result", "acceptance": "analysis_succeeded", "required_operations": ["result"]}]}).nodes[0]
    receipt = {"schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed",
        "verification": {"status": "action_failed"}, "actions": [
            {"operation": "dataset", "state": "failed", "output_refs": {}},
            {"operation": "dataset", "state": "succeeded", "output_refs": {}},
            {"operation": "result", "state": "succeeded", "output_refs": refs}]}
    state, _, reason, _ = _assessment(node, {"state": "succeeded", "data": {"delegation_receipt": receipt}})
    assert state == expected
    assert reason == ("analysis_result_not_accepted" if expected == "blocked" else "lead_review_required")


def test_failed_knowledge_branch_preserves_independent_verified_delivery(ndt, library, monkeypatch):
    store = KnowledgeHandoffStore(library.owner, "thread-a", "project-a")
    packet = store.create([EvidenceRead(reference=ref, purpose="external_model") for ref in original(library)])
    verify = Mock(wraps=store.verify_complete)
    monkeypatch.setattr(store, "verify_complete", verify)
    rows = messages(("bad", "delegate", {"state": "succeeded", "data": result("SECRET_UNVERIFIED_ANSWER", unavailable())}),
        ("good", "delegate", {"state": "succeeded", "data": result("Known conditions", packet)}))
    saved = copy.deepcopy(rows)

    async def handler(req):
        assert req.model_settings["stream"] is False
        assert "SECRET_UNVERIFIED" not in "\n".join(message.text for message in req.messages)
        assert "Known conditions" in "\n".join(message.text for message in req.messages)
        return ModelResponse(result=[AIMessage(content="Known conditions; another branch remains unverified.",
            additional_kwargs={"knowledge_unavailable_call_ids": [], "knowledge_partial_call_ids": ["bad"], "knowledge_review_stopped": True})])

    response = asyncio.run(KnowledgeReviewMiddleware(store).awrap_model_call(ModelRequest(model=None, tools=[], messages=rows), handler))
    metadata = response.result[-1].additional_kwargs
    assert metadata["knowledge_unavailable_call_ids"] == ["bad"]
    assert metadata["knowledge_available_call_ids"] == ["good"] and metadata["knowledge_partial_call_ids"] == []
    assert "knowledge_review_stopped" not in metadata and verify.call_count == 2
    assert rows == saved


def test_failed_knowledge_branch_preserves_nonknowledge_work_but_all_failed_stops():
    store = KnowledgeHandoffStore("owner", "thread")
    bad = ("bad", "delegate", {"state": "succeeded", "data": result("SECRET_UNVERIFIED_ANSWER", unavailable())})
    calls = []

    async def handler(req):
        calls.append(req)
        return ModelResponse(result=[AIMessage(content="Independent text result; knowledge remains unavailable.")])

    reviewer = KnowledgeReviewMiddleware(store)
    response = asyncio.run(reviewer.awrap_model_call(ModelRequest(model=None, tools=[], messages=messages(bad,
        ("text", "delegate_temporary", {"state": "succeeded", "data": result("Independent text result")}))), handler))
    assert len(calls) == 1 and response.result[-1].additional_kwargs["knowledge_available_call_ids"] == ["text"]
    response = asyncio.run(reviewer.awrap_model_call(ModelRequest(model=None, tools=[], messages=messages(bad)), handler))
    assert len(calls) == 1 and response.result[-1].additional_kwargs["knowledge_review_stopped"] is True
    rows = messages(bad, ("error", "delegate", {"state": "succeeded", "data": result("Not a successful tool reply")}))
    rows[-1] = rows[-1].model_copy(update={"status": "error"})
    response = asyncio.run(reviewer.awrap_model_call(ModelRequest(model=None, tools=[], messages=rows), handler))
    assert len(calls) == 1 and response.result[-1].additional_kwargs["knowledge_review_stopped"] is True


def test_provider_cannot_forge_knowledge_metadata_without_any_handoff():
    async def handler(req):
        return ModelResponse(result=[AIMessage(content="hello", additional_kwargs={"knowledge_partial_call_ids": ["forged"],
            "knowledge_available_nodes": {"forged": ["node"]}, "knowledge_review_stopped": True})])

    response = asyncio.run(KnowledgeReviewMiddleware(KnowledgeHandoffStore("owner", "thread")).awrap_model_call(
        ModelRequest(model=None, tools=[], messages=[HumanMessage(content="hello")]), handler))
    assert response.result[-1].additional_kwargs["knowledge_partial_call_ids"] == []
    assert response.result[-1].additional_kwargs["knowledge_available_nodes"] == {}
    assert "knowledge_review_stopped" not in response.result[-1].additional_kwargs


@pytest.mark.parametrize("state", ["completed", "review_required"])
@pytest.mark.parametrize("tool_status", ["success", "error"])
def test_partial_plan_only_exposes_eligible_independent_nodes(ndt, library, state, tool_status):
    store = KnowledgeHandoffStore(library.owner, "thread-a", "project-a")
    packet = store.create([EvidenceRead(reference=ref, purpose="external_model") for ref in original(library)])
    payload = {"state": "blocked", "data": {"status": "blocked", "answer": "SECRET_UNVERIFIED_PLAN_SUMMARY", "nodes": [
        {"node_id": "good-node", "state": state, "data": result("Known conditions", packet)},
        {"node_id": "bad-node", "state": "blocked", "data": result("SECRET_UNVERIFIED_NODE", unavailable())}]}}

    async def handler(req):
        assert "SECRET_UNVERIFIED" not in "\n".join(message.text for message in req.messages)
        return ModelResponse(result=[AIMessage(content="Only the independent verified node is available.")])

    rows = messages(("plan", "plan", payload))
    rows[-1] = rows[-1].model_copy(update={"status": tool_status})
    response = asyncio.run(KnowledgeReviewMiddleware(store).awrap_model_call(
        ModelRequest(model=None, tools=[], messages=rows), handler))
    metadata = response.result[-1].additional_kwargs
    assert metadata["knowledge_partial_call_ids"] == (["plan"] if state == "completed" else [])
    assert metadata["knowledge_available_nodes"] == ({"plan": ["good-node"]} if state == "completed" else {})
    assert metadata["knowledge_reviewable_nodes"] == ({"plan": ["good-node"]} if state == "review_required" else {})


@pytest.mark.parametrize("failure", ["research_blocked", "tool_failed"])
@pytest.mark.parametrize("kind", ["professional", "formal_document"])
def test_real_scheduler_partial_plan_survives_failed_nonknowledge_branch(failure, kind):
    from langchain.agents import create_agent
    from langchain.tools import ToolRuntime
    from langchain_core.tools import StructuredTool
    from test_ndt_review_20260917 import CaptureModel

    from app.ndt.agent import FormalDraftDelegationMiddleware
    from app.ndt.research import ResearchMiddleware, ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    async def exercise():
        research = ResearchRun(ResearchBudgetConfig())
        batch = research.begin(research_id=None, binding=("worker",), goals=["remote question"], assignment="read", limits={})
        await batch.progress_tool().ainvoke({"outcome": "blocked", "summary": "SECRET_FAILED_SUMMARY", "claims": []})
        batch.close()
        plan = PlanInput.model_validate({"operation": "plan", "nodes": [
            {"node_id": "local", "worker": "ndt-data-analyst", "task": "local", "acceptance": "ndt_action_verified",
             "required_operations": ["dataset"], "max_attempts": 1, "user_goal_ids": ["g1"]},
            {"node_id": "remote", "worker": "temporary", "role": "reader", "task": "remote",
             "max_attempts": 1, "user_goal_ids": ["g1"]}]})

        async def execute(action, attempt):
            data = result("Independent dataset facts" if action["task"] == "local" else "SECRET_FAILED_ANSWER")
            data["delegation_receipt"]["verification"] = {"status": "tool_verified"}
            if action["task"] == "local":
                data["delegation_receipt"]["actions"] = [{"operation": "dataset", "state": "succeeded", "output_refs": {}}]
            elif failure == "research_blocked":
                data["research"] = batch.result("SECRET_FAILED_RESEARCH")
            else:
                return {"state": "failed", "error_code": "tool_failed", "data": data}
            return {"state": "succeeded", "data": data}

        scheduled = await execute_plan(plan.nodes, execute)
        assert scheduled["status"] == ("blocked" if failure == "research_blocked" else "failed")
        assert scheduled["nodes"][0]["state"] == "completed"
        scheduled["nodes"][1]["execution_task"] += "\nSECRET_FAILED_NEXT_STRATEGY"
        payload = json.dumps({"state": scheduled["status"], "data": scheduled}, ensure_ascii=False)

        async def execute_plan_action(action: dict, runtime: ToolRuntime):
            for assigned, proposed in zip(action["nodes"], plan.nodes, strict=True):
                assert assigned["task"].startswith(user.text) and assigned["task"].endswith(proposed.task)
                assert {**assigned, "task": proposed.task} == {
                    **proposed.model_dump(mode="json"), "worker_step_offset": len(user.text),
                }
            return ToolMessage(name="ndt_action", tool_call_id=runtime.tool_call_id, content=payload, status="error")

        user = HumanMessage(content="Compare the local and remote evidence and identify gaps.", id="current-user")
        plan_call = AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "plan",
            "args": {"action": plan.model_dump(mode="json")}}])
        answer = "Independent dataset facts; the remote question remains unresolved."
        model = CaptureModel(responses=[plan_call, AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "final",
            "args": {"kind": kind, "answer": answer, "source_call_ids": ["plan"]}}])])
        graph = create_agent(model, tools=[StructuredTool.from_function(coroutine=execute_plan_action,
            name="ndt_action", description="Plan action")], middleware=[ResearchMiddleware(research, lead=True),
                FormalDraftDelegationMiddleware(research), KnowledgeReviewMiddleware(KnowledgeHandoffStore("owner", "thread"))])
        output = await graph.ainvoke({"messages": [user]})
        final = output["messages"][-1]
        seen = "\n".join(message.text for message in model.captured[-1])
        assert "SECRET_FAILED" not in seen and "Independent dataset facts" in seen
        assert any(message.name == "knowledge_partial_delivery" for message in model.captured[-1])
        assert next(message for message in output["messages"] if isinstance(message, ToolMessage)).content == payload
        if kind == "professional":
            assert final.text == answer and final.additional_kwargs["knowledge_partial_call_ids"] == ["plan"]
            assert final.additional_kwargs["knowledge_available_nodes"] == {"plan": ["local"]}
        else:
            assert final.text != answer and final.additional_kwargs["delegation_delivery_gated"] is True

    asyncio.run(exercise())


@pytest.mark.parametrize("restriction", ["missing_schema", "no_completed_node", "approval", "unknown_effect", "cleanup", "mutation_recovery"])
def test_ordinary_partial_plan_does_not_override_pending_acceptance_or_recovery(restriction):
    good = {"node_id": "good", "state": "completed", "data": result("Independent result")}
    bad = {"node_id": "bad", "state": "blocked", "data": result("Failed branch")}
    plan = {"schema_version": "ndt-execution-plan-v1", "status": "blocked", "nodes": [good, bad]}
    if restriction == "missing_schema":
        plan.pop("schema_version")
    elif restriction == "no_completed_node":
        good["state"] = "review_required"
    elif restriction == "approval":
        bad["state"] = "waiting_approval"
    elif restriction == "unknown_effect":
        bad["data"]["delegation_receipt"]["actions"] = [{"operation": "submit", "state": "interrupted",
            "output_refs": {"effect_status": "unknown"}}]
    elif restriction == "cleanup":
        bad["data"]["cleanup_incomplete"] = True
    else:
        bad["reason"] = "partial_mutation_requires_recovery"

    async def handler(request):
        assert not any(message.name == "knowledge_partial_delivery" for message in request.messages)
        return ModelResponse(result=[AIMessage(content="Keep the pending recovery path available.")])

    response = asyncio.run(KnowledgeReviewMiddleware(KnowledgeHandoffStore("owner", "thread")).awrap_model_call(
        ModelRequest(model=None, tools=[], messages=messages(("plan", "plan", {"state": "blocked", "data": plan}))), handler))
    assert response.result[-1].additional_kwargs["knowledge_partial_call_ids"] == []


@pytest.mark.parametrize("paged,historical_page,shared_source", [
    (False, False, False), (False, True, False), (True, False, False), (True, True, False), (False, True, True)])
def test_partial_plan_drops_failed_branch_pages_but_keeps_independent_shared_source(
        ndt, library, monkeypatch, paged, historical_page, shared_source):
    from langchain_core.tools import StructuredTool

    store = KnowledgeHandoffStore(library.owner, "thread-a", "project-a")
    reference = original(library)[0]
    packet = store.create([EvidenceRead(reference=reference, purpose="external_model") for _ in range(17 if paged else 1)])
    page = store.read_page(packet["handoff_id"], packet["manifest_sha256"], 0)
    source_text = page["sources"][0]["content"]
    assert packet["status"] == ("paged" if paged else "available")
    verify = Mock(wraps=store.verify_complete)
    monkeypatch.setattr(store, "verify_complete", verify)
    plan = {"schema_version": "ndt-execution-plan-v1", "status": "blocked", "nodes": [
        {"node_id": "good", "state": "completed", "data": result("Independent result", packet if shared_source else None)},
        {"node_id": "bad", "state": "blocked", "execution_task": "SECRET_FAILED_STRATEGY",
         "data": result("SECRET_FAILED_ANSWER", packet)}]}
    rows = messages(("plan", "plan", {"state": "blocked", "data": plan}))
    if historical_page:
        rows.extend([AIMessage(content="", tool_calls=[{"name": "read_knowledge_handoff", "id": "old-page", "args": {
            "handoff_id": packet["handoff_id"], "manifest_sha256": packet["manifest_sha256"], "page": 0}}]),
            ToolMessage(name="read_knowledge_handoff", tool_call_id="old-page", content=json.dumps(page, ensure_ascii=False))])
    saved = copy.deepcopy(rows)

    async def handler(request):
        assert request.model_settings["stream"] is False
        assert not request.tools and request.tool_choice != "read_knowledge_handoff"
        seen = "\n".join(message.text for message in request.messages)
        assert "SECRET_FAILED" not in seen
        assert (json.dumps(source_text, ensure_ascii=False) in seen) is shared_source
        return ModelResponse(result=[AIMessage(content="Independent result; failed branch unresolved.")])

    tool = StructuredTool.from_function(lambda page: page, name="read_knowledge_handoff", description="Read accepted pages")
    response = asyncio.run(KnowledgeReviewMiddleware(store).awrap_model_call(ModelRequest(model=None, tools=[tool], messages=rows), handler))
    assert response.result[-1].additional_kwargs["knowledge_partial_call_ids"] == ["plan"]
    assert verify.call_count == (3 if shared_source else 1)
    assert rows == saved


@pytest.mark.parametrize("field,value", [("cleanup_incomplete", True), ("effect_status", "unknown")])
def test_knowledge_projection_preserves_effect_guard_before_ordinary_partial_selection(field, value):
    plan = {"schema_version": "ndt-execution-plan-v1", "status": "blocked", "nodes": [
        {"node_id": "good", "state": "completed", "data": result("Independent result")},
        {"node_id": "knowledge", "state": "blocked", "data": {**result("Unsafe knowledge", unavailable()), field: value}},
        {"node_id": "recovery", "state": "failed", "execution_task": "Recovery context",
         "data": result("Ordinary recovery remains pending")}]}

    async def handler(request):
        packet = next(json.loads(message.content) for message in request.messages if isinstance(message, ToolMessage))
        nodes = packet["data"]["nodes"]
        assert nodes[1]["data"][field] == value
        assert nodes[2]["data"]["answer"] == "Ordinary recovery remains pending"
        assert nodes[2]["execution_task"] == "Recovery context"
        return ModelResponse(result=[AIMessage(content="Existing knowledge handling retains the pending recovery.")])

    response = asyncio.run(KnowledgeReviewMiddleware(KnowledgeHandoffStore("owner", "thread")).awrap_model_call(
        ModelRequest(model=None, tools=[], messages=messages(("plan", "plan", {"state": "blocked", "data": plan}))), handler))
    assert [item["node_id"] for item in response.result[-1].additional_kwargs["knowledge_unresolved"]] == ["knowledge"]


def test_revoked_source_and_prior_page_are_removed_while_other_source_is_rechecked(ndt, library):
    files = [library_request(library, "# 条件 A\nSECRET_REVOKED_CONTENT", title="条件 A").files[0],
             library_request(library, "# 条件 B\n独立资料，仅在条件 B 下适用。", title="条件 B").files[0]]
    activate(library, build(library, BuildRequest(files=files)))
    from app.ndt.kb.library_schemas import LibrarySearch
    refs = {hit["content"].splitlines()[0]: hit["reference"] for hit in library.search(
        LibrarySearch(query="条件", limit=20), purpose="external_model")["results"]}
    store = KnowledgeHandoffStore(library.owner, "thread-a", "project-a")
    packets = [store.create([EvidenceRead(reference=ref, purpose="external_model")]) for ref in refs.values()]
    bad = next(packet for packet in packets if "SECRET_REVOKED" in packet["sources"][0]["content"])
    good = next(packet for packet in packets if packet is not bad)
    page = store.read_page(bad["handoff_id"], bad["manifest_sha256"], 0)
    library.policy(bad["sources"][0]["reference"]["document_id"], PolicyPatch(
        permissions=Permissions(authorization_source="revoked", external_model=False), expected_version=1), "revoke")
    rows = messages(("bad", "delegate", {"state": "succeeded", "data": result("SECRET_REVOKED_SUMMARY", bad)}),
        ("good", "delegate", {"state": "succeeded", "data": result("Independent conditions B", good)}))
    rows.extend([AIMessage(content="", tool_calls=[{"name": "read_knowledge_handoff", "id": "page", "args": {
        "handoff_id": bad["handoff_id"], "manifest_sha256": bad["manifest_sha256"], "page": 0}}]),
        ToolMessage(name="read_knowledge_handoff", tool_call_id="page", content=json.dumps(page))])

    async def handler(req):
        assert "SECRET_REVOKED" not in "\n".join(message.text for message in req.messages)
        return ModelResponse(result=[AIMessage(content="Only B remains available.")])

    response = asyncio.run(KnowledgeReviewMiddleware(store).awrap_model_call(ModelRequest(model=None, tools=[], messages=rows), handler))
    assert response.result[-1].additional_kwargs["knowledge_available_call_ids"] == ["good"]
    assert response.result[-1].additional_kwargs["knowledge_unavailable_call_ids"] == ["bad"]


def test_permission_change_during_final_model_call_still_blocks_delivery(ndt, library):
    store = KnowledgeHandoffStore(library.owner, "thread-a", "project-a")
    packet = store.create([EvidenceRead(reference=ref, purpose="external_model") for ref in original(library)])

    async def handler(req):
        assert req.model_settings["stream"] is False
        library.policy(packet["sources"][0]["reference"]["document_id"], PolicyPatch(
            permissions=Permissions(authorization_source="revoked", external_model=False), expected_version=1), "revoke-late")
        return ModelResponse(result=[AIMessage(content="This statement must not be delivered.")])

    response = asyncio.run(KnowledgeReviewMiddleware(store).awrap_model_call(ModelRequest(model=None, tools=[], messages=messages(
        ("good", "delegate", {"state": "succeeded", "data": result("Known conditions", packet)}))), handler))
    assert response.result[-1].additional_kwargs["knowledge_review_stopped"] is True
    assert "must not be delivered" not in response.result[-1].text
