import copy
import json

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.ndt.delegation import project_handoff_messages
from app.ndt.kb.handoff import StandardSearchContextMiddleware, project_standard_search_messages
from app.ndt.roles import PUBLIC_STANDARDS_LOOKUP
from deerflow.agents.context_budget import ContextBudgetMiddleware, bind_input_budget, input_payload
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware
from deerflow.config.memory_config import MemoryEngineeringConfig


def test_projection_preserves_effects_sources_and_original_audit():
    source = {"reference": {"anchor": "immutable"}, "content": "原文：1.5 mm，仅适用于规定条件。", "current_status": {"version": 2}}
    receipt = {"schema_version": "ndt-delegation-receipt-v1", "execution_status": "completed", "effect_status": "unknown",
        "usage": {"input_tokens": 1234}, "timing_ms": {"elapsed": 123}, "tool_calls": {"total": 4},
        "verification": {"status": "lead_review_required"},
        "actions": [{"action_id": "write", "operation": "draft_create", "state": "failed", "error_code": "unknown",
            "elapsed_ms": 4, "output_refs": {"effect_status": "unknown", "evidence_statuses": ["verbose"], "version_id": "v1"}}]}
    packet = {"data": {"answer": "结论及限制", "delegation_receipt": receipt, "knowledge_evidence": {"sources": [source]}}}
    original = copy.deepcopy(packet)
    message = ToolMessage(name="ndt_action", tool_call_id="delegate", content=json.dumps(packet, ensure_ascii=False))
    projected = json.loads(project_handoff_messages([message])[0].content)
    assert json.loads(message.content) == original
    assert projected["data"]["knowledge_evidence"]["sources"] == [source]
    result = projected["data"]["delegation_receipt"]
    assert result["effect_status"] == "unknown" and result["verification"] == receipt["verification"]
    assert result["actions"][0]["output_refs"]["version_id"] == "v1"
    assert result["actions"][0]["state"] == "failed" and "usage" not in result


@pytest.mark.parametrize("operation", ["search_public_standards", "search_private_standards", PUBLIC_STANDARDS_LOOKUP, "search"])
def test_model_handoff_drops_standard_candidate_refs_and_keeps_read_refs(operation):
    actions = [
        {"action_id": "candidate-search", "operation": operation, "state": "succeeded",
         "output_refs": {"evidence": [{"anchor": "candidate"}]}},
        {"action_id": "original-read", "operation": "read_public_standard", "state": "succeeded",
         "output_refs": {"evidence": [{"anchor": "original"}]}},
    ]
    receipt = {"schema_version": "ndt-delegation-receipt-v1", "actions": actions}
    message = ToolMessage(name="ndt_action", tool_call_id="delegate", content=json.dumps({"data": {"delegation_receipt": receipt}}))
    projected = project_handoff_messages([message])[0]
    model_actions = json.loads(projected.content)["data"]["delegation_receipt"]["actions"]
    assert model_actions[0] == {**actions[0], "output_refs": {}}
    assert model_actions[1] == actions[1]
    assert json.loads(message.content)["data"]["delegation_receipt"]["actions"] == actions
    assert projected.tool_call_id == "delegate"


def test_projection_leaves_domain_results_and_malformed_messages_intact():
    for content in ('{"data":{"content":"完整保存的报告正文","version":3}}', 'invalid'):
        message = ToolMessage(name="ndt_action", tool_call_id="read", content=content)
        projected = project_handoff_messages([message])[0]
        if content == 'invalid':
            assert projected is message
        else:
            assert json.loads(projected.content) == json.loads(content)


def test_plan_node_receipts_are_projected_without_changing_node_delivery():
    packet = {"data": {"nodes": [{"data": {"answer": "完整节点交付", "delegation_receipt": {
        "schema_version": "ndt-delegation-receipt-v1", "actions": [], "usage": {"input_tokens": 1000}}}}]}}
    message = ToolMessage(name="ndt_action", tool_call_id="plan", content=json.dumps(packet))
    node = json.loads(project_handoff_messages([message])[0].content)["data"]["nodes"][0]["data"]
    assert node["answer"] == "完整节点交付" and "usage" not in node["delegation_receipt"]


def _candidate(revision, content):
    return {
        "reference": {"schema_version": "ndt-library-v2", "scope": "public", "owner": "public",
            "generation": f"gen_{'1' * 32}", "document_id": f"doc_{'2' * 32}", "revision": revision * 64,
            "anchor": "5.1.1", "source_sha256": revision * 64, "content_sha256": "3" * 64},
        "metadata": {"standard_number": "TEST 123", "edition": revision},
        "location": {"clause_number": "5.1.1"},
        "content": content,
    }


def _tool_pair(name, call_id, arguments, payload, *, status="success"):
    return [
        AIMessage(content="", tool_calls=[{"name": name, "id": call_id, "args": arguments}]),
        ToolMessage(name=name, tool_call_id=call_id, status=status, content=json.dumps(payload, ensure_ascii=False)),
    ]


def test_standard_history_keeps_call_pairs_and_newest_card_without_replaying_old_previews():
    repeated = _candidate("a", "待核验的重复候选")
    other_edition = _candidate("b", "旧轮次的待核验预览")
    other_version = _candidate("c", "同一条号的另一个版本")
    messages = [
        HumanMessage(content="Earlier lookup"),
        *_tool_pair("search_public_standards", "direct", {}, {"count": 2, "results": [repeated, other_edition]}),
        HumanMessage(content="Follow-up lookup"),
        *_tool_pair("ndt_action", "grouped", {"action": {"operation": PUBLIC_STANDARDS_LOOKUP}},
            {"state": "succeeded", "data": {"count": 2, "groups": [{"query": "standard", "results": [repeated, other_version]}]}}),
        *_tool_pair("read_public_standard", "read", {"reference": repeated["reference"]},
            {"reference": repeated["reference"], "content": "需要核对的原文"}),
        *_tool_pair("search_private_standards", "denied", {}, {"status": "denied", "reason": "permission"}, status="error"),
    ]

    projected = project_standard_search_messages(messages)
    old = json.loads(projected[2].content)
    new = json.loads(projected[5].content)["data"]
    assert old["count"] == 2 and old["duplicate_candidates_omitted"] == 1
    assert old["results"][0]["reference"] == other_edition["reference"]
    assert "preview" not in old["results"][0]
    assert new["returned_count"] == 2
    assert [row["reference"] for row in new["groups"][0]["results"]] == [repeated["reference"], other_version["reference"]]
    assert all(projected[index].tool_call_id == messages[index].tool_call_id for index in (2, 5, 7, 9))
    assert projected[7] is messages[7] and projected[9] is messages[9]
    assert "content" in json.loads(messages[2].content)["results"][0]
    assert project_standard_search_messages(projected) == projected


def test_grouped_standard_history_keeps_shared_candidate_in_each_query_group():
    shared = _candidate("a", "共同适用条款")
    pair = _tool_pair("ndt_action", "grouped", {"action": {"operation": PUBLIC_STANDARDS_LOOKUP}},
        {"state": "succeeded", "data": {"count": 2, "groups": [
            {"query": "测试方法", "results": [shared]},
            {"query": "条款阈值", "results": [shared]},
        ]}})
    projected = project_standard_search_messages(pair)
    groups = json.loads(projected[-1].content)["data"]["groups"]
    assert [group["results"][0]["reference"] for group in groups] == [shared["reference"], shared["reference"]]
    assert project_standard_search_messages(projected) == projected


@pytest.mark.asyncio
async def test_summary_and_model_budget_use_projected_standard_history():
    model = FakeMessagesListChatModel(responses=[])
    limits = MemoryEngineeringConfig(max_input_tokens=10_000, reserve_output_tokens=256, safety_margin_tokens=0)
    summary = AgentBaseSummarizationMiddleware(model, trigger=None, keep=("messages", 1),
        trim_tokens_to_summarize=None, message_projection=project_standard_search_messages)
    bind_input_budget(summary, model, limits, "Rules", [])
    unused_text = "UNUSED_CANDIDATE_BODY" * 1200
    messages = [HumanMessage(content="Find applicable evidence"),
        *_tool_pair("search_public_standards", "search", {}, {"count": 1, "results": [_candidate("a", "Candidate preview " * 30 + unused_text)]})]
    assert not summary.input_budget_check(messages)
    assert "UNUSED_CANDIDATE_BODY" not in summary._build_summary_prompt(messages)
    assert "UNUSED_CANDIDATE_BODY" in messages[-1].content
    budget = ContextBudgetMiddleware(limits, summarization_enabled=True)
    request = ModelRequest(model=model, messages=messages, system_message=None, tools=[], state={}, runtime=None)

    async def model_call(req):
        return input_payload(req.messages, model=req.model)

    with pytest.raises(RuntimeError, match="输入的预算估算超过上限"):
        await budget.awrap_model_call(request, model_call)
    async def budgeted(req):
        return await budget.awrap_model_call(req, model_call)

    serialized = await StandardSearchContextMiddleware().awrap_model_call(request, budgeted)
    assert "Candidate preview" in json.dumps(serialized, ensure_ascii=False)
    assert "UNUSED_CANDIDATE_BODY" not in json.dumps(serialized, ensure_ascii=False)
