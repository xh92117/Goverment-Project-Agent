"""Stage 3 software gates. All source text is synthetic, never U05 evidence."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sqlite3
from datetime import date
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_ndt_stage2 import publish, source
from test_ndt_stage2 import service as service

from app.gateway.routers import ndt_standards
from app.ndt.kb import retrieval
from app.ndt.kb.retrieval import RetrievalConfig, read_evidence, search_standards
from app.ndt.kb.schemas import EvidenceRead, EvidenceRef, StandardLicense, StandardsSearch, StatusUpdate
from app.ndt.kb.service import StandardsService
from deerflow.knowledge.generations import GenerationConflict
from deerflow.knowledge.schemas import KnowledgeIndexEntry, KnowledgeIndexSearchRequest
from deerflow.knowledge.sqlite_index import search_sqlite_knowledge_index_candidates, sync_sqlite_knowledge_index


def current(edition="2026", **permissions):
    request = source(edition, **permissions)
    request.metadata.status = "current"
    request.metadata.status_source = "synthetic reviewer"
    request.metadata.status_checked_on = date(2026, 9, 15)
    # Validate assigned date fields via the real import boundary.
    return type(request).model_validate(request.model_dump(mode="json"))


def search(service, **kwargs):
    return search_standards(service.owner, StandardsSearch(standard_number="SYNTHETIC-IE", scope=service.scope, **kwargs))


def test_exact_number_clause_pages_and_strict_inputs(service):
    request = current()
    request.pages[0].text = "1.1 精确条款\n第一条。\n1.10 邻近条款\n第二条。"
    request.pages = request.pages[:1]
    publish(service, request)
    pack = search_standards(service.owner, StandardsSearch(standard_number="ＳＹＮＴＨＥＴＩＣ－ＩＥ", clause_number="１．１"))
    assert pack["count"] == 1
    assert pack["results"][0]["metadata"]["number"] == "1.1"
    assert "第二条" not in pack["results"][0]["content"]
    assert search_standards(service.owner, StandardsSearch(standard_number="SYNTHETIC-IE1"))["count"] == 0
    assert search(service, clause_number="1.100")["answer"]["status"] == "insufficient_evidence"
    for payload in ({"query": "x", "owner": "owner-b"}, {"query": "x", "scope": "auto", "generation": "gen_" + "a" * 32}, {"clause_number": "1.1"}, {"query": "x", "limit": 21}):
        with pytest.raises(ValidationError):
            StandardsSearch.model_validate(payload)


def test_number_only_query_is_exact_across_auto_scopes(service):
    publish(service, current())
    public = StandardsService(owner="admin", scope="public", public_write=True)
    near = current()
    near.metadata.standard_number = "SYNTHETIC-IE-10"
    publish(public, near)
    pack = search_standards(service.owner, StandardsSearch(query="synthetic-ie", limit=20))
    assert {result["scope"] for result in pack["results"]} == {"private"}
    assert {result["metadata"]["standard_number"] for result in pack["results"]} == {"SYNTHETIC-IE"}


@pytest.mark.parametrize("mode", ["keyword", "hybrid", "semantic"])
def test_allowlist_precedes_every_candidate_cap_and_empty_denies_all(tmp_path, mode):
    entries = [KnowledgeIndexEntry(index_id=str(index), title="needle", category="test", file_path="missing", created_at="now", updated_at="now") for index in range(601)]
    sync_sqlite_knowledge_index(entries, root=tmp_path, local_only=True)
    request = KnowledgeIndexSearchRequest(query="needle", limit=1, search_mode=mode)
    results = search_sqlite_knowledge_index_candidates(request, root=tmp_path, allowed_index_ids={"600"})
    assert [result.entry.index_id for result in results] == ["600"]
    assert search_sqlite_knowledge_index_candidates(request, root=tmp_path, allowed_index_ids=set()) == []


def test_metadata_and_current_license_filter_before_body_candidate_production(service, monkeypatch):
    request = current()
    request.metadata.structures = ["slab"]
    request.metadata.regions = ["CN-test"]
    request.metadata.effective_on = date(2026, 1, 1)
    publish(service, request)
    original = retrieval.search_sqlite_knowledge_index_candidates
    seen = []

    def candidates(request, **kwargs):
        seen.append(kwargs["allowed_index_ids"])
        assert kwargs["allowed_index_ids"]
        return original(request, **kwargs)

    monkeypatch.setattr(retrieval, "search_sqlite_knowledge_index_candidates", candidates)
    assert search(service, structures=["slab"], regions=["CN-test"], valid_on="2026-01-01")["count"]
    assert len(seen) == 1
    for constraints in ({"structures": ["beam"]}, {"regions": ["other"]}, {"valid_on": "2025-01-01"}, {"statuses": ["unknown"]}, {"purpose": "external_model"}):
        assert search(service, **constraints)["count"] == 0
    assert len(seen) == 1  # Denied or inapplicable content never produces candidates.
    standard_id = service.catalog()["versions"][0]["standard_id"]
    service.update_license(standard_id, StandardLicense(authorization_source="revoked"), expected_version=1, key="revoke")
    assert search(service)["count"] == 0
    assert len(seen) == 1


def test_evidence_immutable_switch_status_revocation_and_integrity(service):
    first = publish(service, current(export=True))
    pack = search(service, clause_number="1")
    evidence = pack["results"][0]
    ref = EvidenceRef.model_validate(evidence["reference"])
    read = EvidenceRead(reference=ref)
    before = read_evidence(service.owner, read)
    assert ref.generation == first
    publish(service, current("2027"), "next")
    assert read_evidence(service.owner, read) == before
    status = StatusUpdate(status="superseded", status_source="synthetic change", status_checked_on="2026-09-15", expected_version=2)
    service.update_status(ref.standard_id, status, key="status")
    assert service.update_status(ref.standard_id, status, key="status")["revision"] == 3
    with pytest.raises(GenerationConflict):
        service.update_status(ref.standard_id, status, key="stale")
    after = read_evidence(service.owner, read)
    assert after["content"] == before["content"] and after["metadata"] == before["metadata"]
    assert after["current_status"]["status"] == "superseded"
    assert "standard_status_changed" in after["warnings"]
    assert search(service, generation=first)["count"] == 0
    assert search(service, generation=first, statuses=["superseded"])["count"]
    forged = ref.model_copy(update={"source_sha256": "0" * 64})
    with pytest.raises(KeyError):
        read_evidence(service.owner, EvidenceRead(reference=forged))
    service.update_license(ref.standard_id, StandardLicense(authorization_source="revoked"), expected_version=3, key="revoke")
    for purpose in ("display", "export", "external_model", "snippets"):
        with pytest.raises(PermissionError):
            read_evidence(service.owner, EvidenceRead(reference=ref, purpose=purpose))
    service.activate(first, expected_version=4, key="rollback")
    assert search(service)["count"] == 0


def test_read_pins_one_generation_and_rechecks_during_rank(service, monkeypatch):
    first = publish(service, current())
    second = service.build(current("2027"), "next")["generation"]
    original = retrieval.search_sqlite_knowledge_index_candidates

    def switch(request, **kwargs):
        service.activate(second, expected_version=1, key="switch")
        return original(request, **kwargs)

    monkeypatch.setattr(retrieval, "search_sqlite_knowledge_index_candidates", switch)
    pack = search(service)
    assert pack["generations"]["private"] == first
    assert {result["reference"]["generation"] for result in pack["results"]} == {first}
    monkeypatch.setattr(retrieval, "search_sqlite_knowledge_index_candidates", original)
    standard_id = service.catalog()["versions"][0]["standard_id"]

    def revoke(request, **kwargs):
        service.update_license(standard_id, StandardLicense(authorization_source="revoked while ranking"), expected_version=2, key="revoke")
        return original(request, **kwargs)

    monkeypatch.setattr(retrieval, "search_sqlite_knowledge_index_candidates", revoke)
    assert search(service)["count"] == 0


def test_sqlite_fallback_local_embeddings_ranking_switch_and_tamper(service, monkeypatch):
    def no_provider(*args, **kwargs):
        pytest.fail("NDT called an external embedding/model provider")

    monkeypatch.setattr("deerflow.knowledge.embeddings._provider", no_provider)
    publish(service, current(snippet_chars=12))
    assert search(service, query="检测")["count"]

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("injected sqlite failure")

    monkeypatch.setattr(retrieval, "search_sqlite_knowledge_index_candidates", unavailable)
    pack = search(service, query="检测")
    assert "sqlite_unavailable_using_pinned_json" in pack["warnings"]
    assert all(len(result["content"]) <= 12 for result in pack["results"])
    unranked = search_standards(service.owner, StandardsSearch(standard_number="SYNTHETIC-IE"), config=RetrievalConfig(ranking=False))
    assert unranked["count"]
    monkeypatch.setenv("NDT_SEARCH_ENABLED", "false")
    with pytest.raises(PermissionError, match="disabled"):
        search(service)
    monkeypatch.delenv("NDT_SEARCH_ENABLED")
    ref = EvidenceRef.model_validate(pack["results"][0]["reference"])
    (service.store.directory(ref.generation) / f"chunks/{ref.clause_id}.txt").write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        read_evidence(service.owner, EvidenceRead(reference=ref))


def test_http_two_users_admin_query_exact_and_evidence_matrix(service, monkeypatch):
    user = {"id": "owner-a"}
    monkeypatch.setattr(ndt_standards, "get_effective_user_id", lambda: user["id"])

    async def require_admin(request, **kwargs):
        if user["id"] != "admin":
            raise HTTPException(403, "Admin required")

    monkeypatch.setattr(ndt_standards, "require_admin_user", require_admin)
    app = FastAPI()
    app.include_router(ndt_standards.router)
    private = publish(service, current())
    public_service = StandardsService(owner="admin", scope="public", public_write=True)
    publish(public_service, current())
    with TestClient(app) as client:
        base = "/api/ndt/standards"
        found = client.post(base + "/search", json={"standard_number": "SYNTHETIC-IE", "scope": "private", "clause_number": "1"}).json()
        ref = found["results"][0]["reference"]
        for identity in ("owner-a", "owner-b", "admin"):
            user["id"] = identity
            expected = 200 if identity == "owner-a" else 404
            response = client.post(base + "/evidence/read", json={"reference": ref})
            assert response.status_code == expected
            assert client.get(f"{base}/clauses/{ref['clause_id']}", params={"generation": private}).status_code == expected
            assert client.get(f"{base}/{ref['standard_id']}", params={"generation": private}).status_code == expected
            response = client.post(base + "/search", json={"standard_number": "SYNTHETIC-IE", "limit": 20})
            assert response.status_code == (200 if identity == "admin" else 403)
        public_ref = response.json()["results"][0]["reference"]
        assert public_ref["scope"] == "public"
        status = {"status": "withdrawn", "status_source": "synthetic", "status_checked_on": "2026-09-15", "expected_version": 1}
        for identity in ("owner-a", "owner-b", "admin"):
            user["id"] = identity
            expected = 200 if identity == "admin" else 403
            assert client.post(base + "/evidence/read", json={"reference": public_ref}).status_code == expected
            assert client.patch(f"{base}/{public_ref['standard_id']}/status?scope=public", json=status, headers={"Idempotency-Key": "status"}).status_code == expected
        assert client.post(base + "/search", json={"query": "x", "owner": "owner-a"}).status_code == 422
        assert client.post(base + "/evidence/read", json={"reference": {**ref, "generation": "../../private"}}).status_code == 422


def load_evaluator():
    path = Path(__file__).resolve().parents[2] / "scripts/evaluate_search_quality.py"
    spec = importlib.util.spec_from_file_location("ndt_evaluator", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_fixed_synthetic_golden_and_ab(service):
    evaluator = load_evaluator()
    path = Path(__file__).parent / "evals/ndt_retrieval_cases.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    summary = evaluator.run_ndt_synthetic(data)
    assert summary["case_count"] == 18
    assert summary["metrics"]["standard_top1"]["value"] == 1
    assert summary["metrics"]["recall_at_5"]["value"] >= 0.9
    assert summary["metrics"]["mrr_at_10"]["value"] >= 0.8
    assert summary["metrics"]["no_answer_accuracy"]["value"] == 1
    assert summary["forbidden_hit_count"] == 0
    assert summary["metrics"]["citation_accuracy"]["value"] is None
    assert summary["metrics"]["clause_hallucination_rate"]["value"] is None
    conflict = next(case for case in summary["actual_cases"] if case["id"] == "conflicting-editions")
    assert "multiple_editions_require_review" in conflict["actual"]["warnings"]
    data["config"]["ranking"] = False
    baseline = evaluator.run_ndt_synthetic(data)
    assert baseline["case_count"] == summary["case_count"]
    output = Path(__file__).resolve().parents[2] / ".tools/ndt-stage3"
    output.mkdir(parents=True, exist_ok=True)
    for name, report in (("golden", summary), ("golden-unranked", baseline)):
        report["input_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        (output / f"{name}.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")


def test_evaluator_fixed_macro_denominators_and_zero_na():
    evaluator = load_evaluator()
    result = {"scope": "public", "metadata": {"standard_number": "TEST", "edition": "2026", "ordinal": 0}}
    cases = [
        {"id": "hit", "exact_standard": "public|TEST|2026", "relevant_clauses": ["public|TEST|2026|0", "public|TEST|2026|1"], "actual": {"results": [result], "answer": {"status": "evidence_available"}}},
        {"id": "miss", "exact_standard": "public|TEST|2026", "relevant_clauses": ["public|TEST|2026|0"], "actual": {"results": [], "answer": {"status": "insufficient_evidence"}}},
        {"id": "no-answer", "relevant_clauses": [], "actual": {"results": [], "answer": {"status": "insufficient_evidence"}}},
    ]
    data = {"cohort": "synthetic", "data_version": "test", "cases": cases}
    summary = evaluator.evaluate_ndt(data)
    assert summary["metrics"]["recall_at_5"] == {"value": 0.25, "numerator": 0.5, "denominator": 2}
    assert summary["metrics"]["standard_top1"]["value"] == 0.5
    assert summary["metrics"]["mrr_at_10"]["value"] == 0.5
    assert summary["metrics"]["citation_accuracy"]["value"] is None
    invalid = copy.deepcopy(data)
    invalid["cases"].append(cases[0])
    with pytest.raises(ValueError):
        evaluator.evaluate_ndt(invalid)
    repeated = copy.deepcopy(data)
    other = copy.deepcopy(result)
    other["metadata"]["ordinal"] = 99
    repeated["cases"][0]["actual"]["results"] = [other] * 5 + [result]
    report = evaluator.evaluate_ndt(repeated)
    assert report["cases"][0]["recall_at_5"] == 0
    assert report["cases"][0]["mrr_at_10"] == 1 / 6


def test_evaluator_requires_complete_hash_bound_claim_reviews():
    evaluator = load_evaluator()
    facts = [{"quote": "synthetic supported claim", "reference": {"clause_id": "one"}}, {"quote": "synthetic unsupported claim"}]
    data = {
        "cohort": "synthetic",
        "data_version": "claim-test",
        "cases": [{"id": "q", "relevant_clauses": [], "actual": {"results": [], "answer": {"status": "insufficient_evidence", "standard_facts": facts}}}],
        "standard_claim_reviews": [],
    }
    reviews = [
        {
            "claim_id": f"q:{index}",
            "claim_sha256": hashlib.sha256(json.dumps(fact, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "reviewer": "synthetic-test-review",
            "supported": index == 0,
            "citation_supported": True,
        }
        for index, fact in enumerate(facts)
    ]
    data["standard_claim_reviews"] = reviews[:1]
    incomplete = evaluator.evaluate_ndt(data)
    assert incomplete["metrics"]["no_answer_accuracy"]["value"] == 0
    assert incomplete["metrics"]["clause_hallucination_rate"] == {"value": None, "numerator": None, "denominator": 2}
    data["standard_claim_reviews"] = reviews
    complete = evaluator.evaluate_ndt(data)
    assert complete["metrics"]["citation_accuracy"] == {"value": 1, "numerator": 1, "denominator": 1}
    assert complete["metrics"]["clause_hallucination_rate"] == {"value": 0.5, "numerator": 1, "denominator": 2}
    assert complete["gates"]["clause_hallucination_rate"] is False
    facts[0]["quote"] = "changed after expert review"
    with pytest.raises(ValueError, match="does not match"):
        evaluator.evaluate_ndt(data)
