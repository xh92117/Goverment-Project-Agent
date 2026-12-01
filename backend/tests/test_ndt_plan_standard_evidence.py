"""Project evidence travels from accepted standard reads to the saved plan version."""

import asyncio

from langchain_core.messages import AIMessage
from test_ndt_evidence_status import set_status
from test_ndt_execution_plan import accepted_delivery
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage2 import publish
from test_ndt_stage2 import service as service
from test_ndt_stage3 import current
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.handoff import KnowledgeHandoffStore
from app.ndt.kb.retrieval import search_standards
from app.ndt.kb.schemas import EvidenceRead, StandardsSearch
from app.ndt.models import NdtActionRow
from app.ndt.planning import _adopted_standard_evidence, _dependency_context
from app.ndt.tools import NdtTools, PlanNode


def accepted_standard_result(actions, references, *, cited=()):
    snapshot = {"references": references, "claims": [{"sources": [{"reference": ref} for ref in cited]}] if cited else []}
    return {"node_id": "standard", "state": "completed", "data": {
        "knowledge_evidence": {"_review_snapshot": snapshot, "manifest_sha256": canonical_json_hash(snapshot),
                               "schema_version": "ndt-knowledge-handoff-v2", "status": "paged"},
        "delegation_receipt": {"execution_status": "completed", "expert": "ndt-standards-expert", "actions": actions},
    }}


def audited_read(evidence_id, *references, operation="read_public_standard", state="succeeded"):
    return {"operation": operation, "state": state, "output_refs": {"evidence_ref_id": evidence_id, "evidence": list(references)}}


def test_plan_dependency_uses_only_the_primary_pin_for_an_adopted_reference():
    requested, other, adjacent = [{"clause": i} for i in ("1.1", "5.4", "1.2")]
    actions = [
        audited_read("used", requested, adjacent),
        audited_read("unused", other),
        audited_read("search-only", requested, operation="search"),
        audited_read("failed", requested, state="failed"),
    ]
    result = accepted_standard_result(actions, [requested, other], cited=[requested, adjacent])
    assert _adopted_standard_evidence(result) == ["used"]
    writer = PlanNode(node_id="writer", worker="ndt-plan-engineer", task="保存方案", depends_on=["standard"])
    context = _dependency_context(writer, {"standard": result})
    assert '"adopted_standard_evidence_ref_ids":["used"]' in context
    assert "draft.evidence_ref_ids" in context
    assert "adopted_standard_evidence_ref_ids" not in _dependency_context(
        writer, {"standard": result}, include_standard_evidence=False,
    )
    result["state"] = "review_required"
    assert _adopted_standard_evidence(result) == []


def test_plan_does_not_guess_among_uncited_pins_or_a_modified_manifest():
    one, two = {"clause": "1"}, {"clause": "2"}
    reads = [audited_read("one", one), audited_read("two", two)]
    ambiguous = accepted_standard_result(reads, [one, two])
    assert _adopted_standard_evidence(ambiguous) == []
    single = accepted_standard_result(reads, [one])
    assert _adopted_standard_evidence(single) == ["one"]
    single["data"]["knowledge_evidence"]["_review_snapshot"]["references"].append(two)
    assert _adopted_standard_evidence(single) == []


def test_assigned_plan_save_requires_current_pins_and_retains_lineage_on_update(ndt, service):
    async def exercise():
        publish(service, current(external_model=True))
        source = search_standards(service.owner, StandardsSearch(standard_number="SYNTHETIC-IE"))["results"][0]["reference"]
        read = await ndt.execute({"operation": "evidence", "reference": source})
        async with ndt.sf() as session:
            row = await session.get(NdtActionRow, read["action_id"])
        receipt = {"operation": row.operation, "state": row.state, "output_refs": row.references}
        reference = row.references["evidence"][0]
        result = accepted_standard_result([receipt], [reference], cited=[reference])
        worker = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id,
                          expert_role="ndt-plan-engineer")
        worker.upstream_standard_evidence_ids = tuple(_adopted_standard_evidence(result))
        evidence_id = read["data"]["evidence_ref_id"]
        assert worker.upstream_standard_evidence_ids == (evidence_id,)

        create = {"operation": "draft_create", "idempotency_key": "plan-evidence-missing",
                  "draft": {"kind": "plan", "title": "合成检测方案", "content": "依据已核验的本地标准原文。"}}
        denied = await worker.preflight_draft(create)
        assert denied.code == "plan_standard_evidence_missing"
        assert (await worker.execute(create))["error_code"] == "plan_standard_evidence_missing"
        assert await worker.datasets.projects.list_deliverables(worker.project_id) == []

        create["idempotency_key"] = "plan-evidence-present"
        create["draft"]["evidence_ref_ids"] = [evidence_id]
        saved = await worker.execute(create)
        assert saved["state"] == "succeeded"
        assert saved["data"]["evidence_ref_ids"] == [evidence_id]
        deliverable_id = saved["data"]["deliverable_id"]
        updated = await worker.execute({"operation": "draft_update", "deliverable_id": deliverable_id,
            "idempotency_key": "inherit-plan-evidence", "draft": {"expected_version": 1, "content": "完善正文，保留原依据。"}})
        assert updated["state"] == "succeeded" and updated["data"]["evidence_ref_ids"] == [evidence_id]

        set_status(service, source, "superseded")
        create["idempotency_key"] = "plan-evidence-changed"
        stale = await worker.execute(create)
        assert stale["error_code"] == "plan_standard_evidence_changed"
        versions = await worker.datasets.projects.list_deliverables(worker.project_id)
        assert len(versions) == 1 and versions[0].version == 2

    asyncio.run(exercise())


def test_persisted_plan_forwards_adopted_link_to_real_worker_operations(ndt, service, monkeypatch):
    async def exercise():
        publish(service, current(external_model=True))
        source = search_standards(service.owner, StandardsSearch(standard_number="SYNTHETIC-IE"))["results"][0]["reference"]
        read = await ndt.execute({"operation": "evidence", "reference": source})
        evidence_id = read["data"]["evidence_ref_id"]
        knowledge = await asyncio.to_thread(KnowledgeHandoffStore(ndt.owner, ndt.thread_id, ndt.project_id).create,
                                            [EvidenceRead(reference=source, purpose="external_model")])
        source_delivery = accepted_delivery("已核对标准原文。", actions=[audited_read(evidence_id, source)])
        source_delivery["delegation_receipt"]["expert"] = "ndt-standards-expert"
        source_delivery["knowledge_evidence"] = knowledge

        def save_call(key, ids):
            return AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": key, "args": {"action": {
                "operation": "draft_create", "idempotency_key": key, "draft": {
                    "kind": "plan", "title": "依标准编制的演示方案", "content": "合成正文。",
                    "evidence_ref_ids": ids,
                },
            }}}])

        model = CaptureModel(responses=[save_call("missing-link", []), save_call("with-link", [evidence_id]),
                                        AIMessage(content="方案正文已保存。")])
        writer, _ = real_delegate(ndt, monkeypatch, model)

        async def delegate(expert, task, **kwargs):
            if expert == "ndt-standards-expert":
                return source_delivery
            assert evidence_id in task
            return await writer(expert, task, **kwargs)

        ndt.delegate = delegate
        result = await ndt.execute({"operation": "plan", "nodes": [
            {"node_id": "standard", "worker": "ndt-standards-expert", "task": "查阅标准原文",
             "acceptance": "ndt_action_verified", "required_operations": ["read_public_standard"]},
            {"node_id": "plan", "worker": "ndt-plan-engineer", "task": "保存检测方案", "depends_on": ["standard"],
             "acceptance": "ndt_action_verified", "required_operations": ["draft_create"]},
        ]})
        assert result["data"]["nodes"][0]["state"] == "completed"
        output = result["data"]["nodes"][1]["data"]["delegation_receipt"]["actions"]
        assert [a.get("error_code") for a in output if a["operation"] == "draft_create"] == ["plan_standard_evidence_missing", None]
        drafts = await ndt.datasets.projects.list_deliverables(ndt.project_id)
        assert len(drafts) == 1
        version = await ndt.datasets.projects.get_current_deliverable_version(drafts[0].deliverable_id)
        assert version.evidence_ref_ids == [evidence_id]

    asyncio.run(exercise())
