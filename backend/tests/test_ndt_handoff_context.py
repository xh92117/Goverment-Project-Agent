import copy
import json

from langchain_core.messages import ToolMessage

from app.ndt.delegation import project_handoff_messages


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
