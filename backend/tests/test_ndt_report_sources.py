"""Final report review reads linked authorized clauses and immutable plan text."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from test_ndt_evidence_status import set_status
from test_ndt_report_semantics import model_review, request
from test_ndt_report_validation import create, receipt
from test_ndt_result_references import seed_results
from test_ndt_stage2 import publish
from test_ndt_stage2 import service as service
from test_ndt_stage3 import current
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.kb.retrieval import search_standards
from app.ndt.kb.schemas import StandardsSearch
from app.ndt.report_review import _evidence_kind, load_report_context, review_material, review_report_handoff
from app.ndt.schemas import NdtDeliverableCreateRequest


@pytest.mark.parametrize("kind,document_type,expected", [("source_evidence", "standard", "standard_evidence"),
    ("llm_wiki_summary", "standard", "reference_material"), ("curated_knowledge", "standard", "reference_material"),
    ("source_evidence", "reference", "reference_material")])
def test_original_library_standard_is_usable_without_promoting_wiki_or_edited_text(kind, document_type, expected):
    assert _evidence_kind({"reference": {"schema_version": "ndt-library-v2"}, "kind": kind,
        "metadata": {"document_type": document_type}}) == expected


async def linked_report(ndt, service):
    publish(service, current(external_model=True))
    reference = search_standards(service.owner, StandardsSearch(standard_number="SYNTHETIC-IE"))["results"][0]["reference"]
    evidence = await ndt.execute({"operation": "evidence", "reference": reference})
    evidence_id = evidence["data"]["evidence_ref_id"]
    plan = await ndt.datasets.projects.create_deliverable(ndt.project_id,
        NdtDeliverableCreateRequest(kind="plan", title="合成方案", content="这是关联方案的完整正文。"), idempotency_key="linked-plan")
    plan_version = await ndt.datasets.projects.get_current_deliverable_version(plan.deliverable_id)
    _, published, _ = await seed_results(ndt)
    action = create([published], "合成资料，待人工复核。")
    action["draft"].update(source_plan_version_id=plan_version.version_id, evidence_ref_ids=[evidence_id])
    saved = await ndt.execute(action)
    delivery = (await ndt.review_report_delivery(await receipt(ndt, [saved])))["report_delivery"]
    return delivery, reference


def test_complete_linked_clause_and_plan_are_in_review_and_hash(ndt, service):
    async def exercise():
        delivery, _ = await linked_report(ndt, service)
        context = await load_report_context(ndt, delivery)
        sources = context["reports"][0]["sources"]
        assert "完整正文" in next(s["text"] for s in sources if s["kind"] == "source_plan")
        clause = json.loads(next(s["text"] for s in sources if s["kind"] == "standard_evidence"))
        assert clause["content"] and clause["current_status"]["status"] == "current"
        evidence = review_material(context)["reports"][0]["evidence"]
        assert any(e["scope"] == "standard" for e in evidence)
        assert any(e["scope"] == "plan" for e in evidence)
        assert (await load_report_context(ndt, delivery))["context_hash"] == context["context_hash"]
    asyncio.run(exercise())


def test_status_change_before_review_stops_without_sending_model(ndt, service):
    async def exercise():
        delivery, reference = await linked_report(ndt, service)
        set_status(service, reference, "superseded")
        handler = AsyncMock()
        result = (await review_report_handoff(request(), handler, ndt, delivery)).result[-1]
        assert handler.await_count == 0
        assert result.additional_kwargs["report_source_review"]["status"] == "unreviewed"
    asyncio.run(exercise())


def test_external_model_permission_is_rechecked_and_never_uses_retained_copy(ndt, service, monkeypatch):
    async def exercise():
        delivery, _ = await linked_report(ndt, service)
        def denied(owner, requests):
            assert owner == ndt.owner and all(r.purpose == "external_model" for r in requests)
            raise PermissionError("permission revoked")
        monkeypatch.setattr("app.ndt.kb.retrieval.read_evidence_batch", denied)
        handler = AsyncMock()
        result = (await review_report_handoff(request(), handler, ndt, delivery)).result[-1]
        assert handler.await_count == 0 and result.usage_metadata["total_tokens"] == 0
        assert result.additional_kwargs["report_source_review"]["delivery_status"] == "needs_revision"
    asyncio.run(exercise())


def test_status_change_while_model_reviews_invalidates_the_answer(ndt, service):
    async def exercise():
        delivery, reference = await linked_report(ndt, service)
        context = await load_report_context(ndt, delivery)
        args = {"reports": [{"report_index": 0, "checks": [{"block_index": b["block_index"],
            "claim_type": "none", "verdict": "not_applicable", "source_ids": [], "reason": ""}
            for b in review_material(context)["reports"][0]["blocks"]]}]}
        async def handler(req):
            assert "完整正文" in req.messages[0].content
            set_status(service, reference, "withdrawn")
            return model_review(args)
        result = (await review_report_handoff(request(), handler, ndt, delivery)).result[-1]
        assert result.additional_kwargs["report_source_review"]["status"] == "unreviewed"
        assert result.additional_kwargs["report_source_review"]["delivery_status"] == "needs_revision"
    asyncio.run(exercise())
