"""Immutable NDT source links and upstream revalidation."""
# ruff: noqa: F811

import asyncio

from test_ndt_stage1 import _project_body, gateway  # noqa: F401

from app.gateway.routers import ndt_projects
from app.ndt.kb.schemas import EvidenceRef
from app.ndt.repositories import NdtRepository

BASE = "/api/ndt/projects/ndt-project"


def _post(client, path, body, key):
    response = client.post(path, json=body, headers={"Idempotency-Key": key})
    assert response.status_code == 200, response.text
    return response.json()


def _version(client, deliverable_id):
    response = client.get("/api/ndt/deliverables/" + deliverable_id + "/versions")
    assert response.status_code == 200, response.text
    return response.json()[0]


def test_report_lineage_is_scoped_immutable_and_revalidated(gateway):
    client = gateway.client
    _post(client, "/api/ndt/projects", _project_body(), "project")
    plan = _post(client, BASE + "/deliverables", {"kind": "plan", "title": "Plan", "content": "plan v1"}, "plan")
    plan_version = _version(client, plan["deliverable_id"])["version_id"]
    report = _post(client, BASE + "/deliverables", {"kind": "report", "title": "Report", "content": "report v1", "source_plan_version_id": plan_version}, "report")
    report_url = "/api/ndt/deliverables/" + report["deliverable_id"]
    first = _version(client, report["deliverable_id"])
    assert first["source_plan_version_id"] == plan_version
    assert first["project_facts_snapshot"] == {"project_id": "ndt-project", "project_revision": 1, "metadata": _project_body()["metadata"]}
    assert first["revalidation_reasons"] == []

    updated = client.patch(BASE, json={"expected_version": 1, "metadata": _project_body()["metadata"]}, headers={"Idempotency-Key": "project-update"})
    assert updated.status_code == 200, updated.text
    assert "project_facts_changed" in client.get(report_url + "/versions/" + first["version_id"]).json()["revalidation_reasons"]
    revised_plan = client.patch("/api/ndt/deliverables/" + plan["deliverable_id"], json={"expected_version": 1, "content": "plan v2"}, headers={"Idempotency-Key": "plan-update"})
    assert revised_plan.status_code == 200, revised_plan.text
    assert "source_plan_changed" in _version(client, report["deliverable_id"])["revalidation_reasons"]

    revised = client.patch(report_url, json={"expected_version": 1, "content": "report v2"}, headers={"Idempotency-Key": "report-update"})
    assert revised.status_code == 200, revised.text
    second = _version(client, report["deliverable_id"])
    assert second["source_plan_version_id"] == plan_version
    assert second["project_facts_snapshot"]["project_revision"] == 2
    assert "project_facts_changed" not in second["revalidation_reasons"]
    assert client.get(report_url + "/versions/" + first["version_id"]).json()["content"] == "report v1"

    other_project = {**_project_body("Other"), "project_id": "other-project"}
    _post(client, "/api/ndt/projects", other_project, "other-project")
    denied = client.post("/api/ndt/projects/other-project/deliverables", json={"kind": "report", "title": "X", "content": "X", "source_plan_version_id": plan_version}, headers={"Idempotency-Key": "cross-project"})
    assert denied.status_code == 409
    wrong_kind = client.post(BASE + "/deliverables", json={"kind": "report", "title": "X", "content": "X", "source_plan_version_id": first["version_id"]}, headers={"Idempotency-Key": "report-as-plan"})
    assert wrong_kind.status_code == 409


def test_standard_evidence_snapshot_omits_clause_text_and_scopes_links(gateway, monkeypatch):
    client = gateway.client
    _post(client, "/api/ndt/projects", _project_body(), "project")
    reference = EvidenceRef(scope="private", generation="gen_" + "a" * 32, standard_id="std_" + "b" * 32, clause_id="std_" + "b" * 32 + "_1_1", source_sha256="c" * 64, content_sha256="d" * 64)

    def fake_read(_owner, _request):
        status = {"status": "current", "status_source": "official", "status_checked_on": "2026-09-29"}
        return {
            "reference": reference.model_dump(),
            "content": "licensed clause secret",
            "metadata": {"standard_number": "TEST 1", "edition": "2026", "number": "1.1", **status},
            "current_status": status,
            "warnings": [],
        }

    monkeypatch.setattr("app.ndt.kb.retrieval.read_evidence", fake_read)
    service = ndt_projects.get_ndt_service()
    _, evidence_id = asyncio.run(service.read_and_pin_standard_evidence("ndt-project", reference))
    stored = asyncio.run(NdtRepository(gateway.session_factory).get_evidence_ref("owner-a", "ndt-project", evidence_id))
    assert stored.retrieved_at is not None
    assert "licensed clause secret" not in str(stored.snapshot_json)

    class FakeStandardsService:
        status = "current"
        active = reference.generation

        def __init__(self, **_kwargs):
            self.store = self

        def current_status(self, metadata):
            return {**{key: metadata[key] for key in ("status_source", "status_checked_on")}, "status": self.status}

        def state(self):
            return {"active": self.active}

    monkeypatch.setattr("app.ndt.kb.service.StandardsService", FakeStandardsService)
    assert service._evidence_revalidation_reasons([stored]) == []
    FakeStandardsService.status = "withdrawn"
    assert service._evidence_revalidation_reasons([stored]) == ["standard_status_changed:" + evidence_id]
    FakeStandardsService.status = "current"
    FakeStandardsService.active = "gen_" + "e" * 32
    assert service._evidence_revalidation_reasons([stored]) == ["standard_index_changed:" + evidence_id]

    monkeypatch.setattr(type(service), "_evidence_revalidation_reasons", lambda self, _refs: [])
    report = _post(client, BASE + "/deliverables", {"kind": "report", "title": "Report", "content": "report", "evidence_ref_ids": [evidence_id]}, "report")
    assert _version(client, report["deliverable_id"])["evidence_ref_ids"] == [evidence_id]
    other_project = {**_project_body("Other"), "project_id": "other-project"}
    _post(client, "/api/ndt/projects", other_project, "other-project")
    denied = client.post("/api/ndt/projects/other-project/deliverables", json={"kind": "report", "title": "X", "content": "X", "evidence_ref_ids": [evidence_id]}, headers={"Idempotency-Key": "cross-evidence"})
    assert denied.status_code == 409
