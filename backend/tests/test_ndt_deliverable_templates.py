"""Template discovery stays scoped, active and subject to live source checks."""

import asyncio
from types import SimpleNamespace

import pytest
from test_ndt_library import activate, build, request
from test_ndt_result_references import seed_results
from test_ndt_stage1 import _GatewayFixture, _project_body

from app.ndt.document_previews import record_preview
from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import BuildRequest, LibraryReference, Permissions, PolicyPatch
from app.ndt.kb.templates import available_templates, load_template, resolve_template
from app.ndt.models import NdtPublishedAnalysisResultRow
from app.ndt.repositories import content_hash
from deerflow.config.paths import Paths


@pytest.fixture
def library_fixture(tmp_path, monkeypatch):
    for kind in ("PLAN", "REPORT"):
        monkeypatch.delenv(f"NDT_DEFAULT_{kind}_TEMPLATE_DOCUMENT_ID", raising=False)
    paths = Paths(tmp_path / "runtime")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: paths)
    monkeypatch.setattr("app.ndt.kb.service.get_paths", lambda: paths)
    return LibraryService("owner-a", "private")


def template_request(library, kind, title):
    return request(library, f"# {title}\n{{{{项目名称}}}}\n样例值999", title=title,
                   document_type=kind + "_template", method="wiki", confirmed=True,
                   fields=[{"name": "项目名称", "source": "project", "source_key": "name"}])


def test_discovery_filters_active_kind_and_current_permissions(library_fixture):
    library = library_fixture
    plan = template_request(library, "plan", "方案模板")
    report = template_request(library, "report", "报告模板")
    generation = build(library, BuildRequest(files=[*plan.files, *report.files]))
    assert available_templates(library.owner, "plan") == {"items": []}
    activate(library, generation)

    items = available_templates(library.owner, "plan")["items"]
    assert len(items) == 1
    assert items[0]["title"] == "方案模板" and items[0]["scope"] == "private"
    assert items[0]["field_count"] == 1 and items[0]["sections"]
    ref = LibraryReference.model_validate(items[0]["reference"])
    assert load_template(library.owner, ref, "plan")["reference"] == ref.model_dump()
    assert available_templates("owner-b", "plan") == {"items": []}
    assert available_templates(library.owner, "report")["items"][0]["title"] == "报告模板"

    library.policy(ref.document_id, PolicyPatch(
        permissions=Permissions(authorization_source="revoked", display=False), expected_version=1), "revoke")
    assert available_templates(library.owner, "plan") == {"items": []}


def test_public_templates_are_available_without_management_access(library_fixture):
    library = library_fixture
    public = LibraryService(library.owner, "public")
    generation = build(public, template_request(public, "report", "公共报告模板"))
    activate(public, generation)
    item = available_templates("owner-b", "report")["items"][0]
    assert item["scope"] == "public" and item["reference"]["owner"] == ""
    ref = LibraryReference.model_validate(item["reference"])
    assert load_template("owner-b", ref, "report")["template_id"] == ref.document_id
    with pytest.raises(PermissionError):
        load_template(library.owner, ref, "report")
    with pytest.raises(PermissionError):
        load_template("owner-b", ref, "report", purpose="export")


def test_explicit_template_precedes_public_default_and_missing_is_reported(library_fixture, monkeypatch):
    library = library_fixture
    public = LibraryService(library.owner, "public")
    generation = build(public, template_request(public, "plan", "公共方案"))
    default_id = public.documents(generation)[0]["document_id"]
    assert resolve_template(library.owner, "plan")["reason"] == "default_not_configured"
    monkeypatch.setenv("NDT_DEFAULT_PLAN_TEMPLATE_DOCUMENT_ID", default_id)
    assert resolve_template(library.owner, "plan")["reason"] == "default_unavailable"
    activate(public, generation)

    default = resolve_template(library.owner, "plan")
    assert default["source"] == "knowledge_base"
    assert default["template"]["template_id"] == default_id
    assert default["template"]["contract"]["excerpt_only"] is True
    activate(library, build(library, template_request(library, "plan", "个人方案")))
    selected = LibraryReference.model_validate(available_templates(library.owner, "plan")["items"][0]["reference"])
    assert selected.scope == "private"
    assert resolve_template(library.owner, "plan", selected)["template"]["template_id"] == selected.document_id
    with pytest.raises(ValueError, match="模板用途"):
        resolve_template(library.owner, "report", selected)
    library.policy(selected.document_id, PolicyPatch(
        permissions=Permissions(authorization_source="display only"), expected_version=1), "remove-model-access")
    with pytest.raises(PermissionError):
        resolve_template(library.owner, "plan", selected)
    assert resolve_template(library.owner, "plan", selected, purpose="display")["source"] == "selected"
    assert [item["reference"]["document_id"] for item in available_templates(library.owner, "plan", purpose="external_model")["items"]] == [default_id]


def test_current_result_slot_pins_the_selected_publication(library_fixture, tmp_path, monkeypatch):
    fixture = _GatewayFixture(tmp_path, monkeypatch)
    try:
        client = fixture.client
        assert client.post("/api/ndt/projects", headers={"Idempotency-Key": "project"}, json=_project_body()).status_code == 200
        endpoint = "/api/ndt/projects/ndt-project/deliverables/candidate"
        body = {"kind": "report", "require_template": True}
        assert client.post(endpoint, headers={"Idempotency-Key": "missing"}, json=body).status_code == 409

        async def published_results():
            ndt = SimpleNamespace(sf=fixture.session_factory)
            _, earlier, _ = await seed_results(ndt)
            _, selected, _ = await seed_results(ndt)
            async with fixture.session_factory() as session:
                for key, count in ((earlier, 77), (selected, 42)):
                    row = await session.get(NdtPublishedAnalysisResultRow, key)
                    row.snapshot_json = {**row.snapshot_json, "vendor_result": {"record_count": count}}
                await session.commit()
            return earlier, selected

        earlier, selected = asyncio.run(published_results())
        public = LibraryService(library_fixture.owner, "public")
        template = request(public, "# 默认报告\n{{记录数}}\n{{旧记录}}", document_type="report_template", method="wiki", confirmed=True,
            fields=[{"name": "记录数", "kind": "number", "source": "result", "source_key": "current.metrics.record_count"},
                    {"name": "旧记录", "kind": "number", "source": "result", "source_key": f"{earlier}.metrics.record_count"}])
        generation = build(public, template)
        activate(public, generation)
        document_id = public.documents(generation)[0]["document_id"]
        monkeypatch.setenv("NDT_DEFAULT_REPORT_TEMPLATE_DOCUMENT_ID", document_id)
        created = client.post(endpoint, headers={"Idempotency-Key": "selected"}, json={**body, "published_result_id": selected})
        assert created.status_code == 200, created.text
        payload = created.json()
        assert "| 记录数 | 42 |" in payload["content"] and "| 旧记录 | 待补充 |" in payload["content"]
        version = client.get(f"/api/ndt/deliverables/{payload['deliverable_id']}/versions").json()[0]
        assert version["published_result_ids"] == [selected]
        assert version["template_reference"]["document_id"] == document_id
        assert client.post(endpoint, headers={"Idempotency-Key": "unrelated"}, json={**body, "published_result_id": "unrelated"}).status_code == 404
    finally:
        fixture.close()


def test_report_preview_persists_its_template_and_revalidates_permission(library_fixture, tmp_path, monkeypatch):
    fixture = _GatewayFixture(tmp_path, monkeypatch)
    try:
        client = fixture.client
        assert client.post("/api/ndt/projects", headers={"Idempotency-Key": "project"}, json=_project_body()).status_code == 200
        library = library_fixture
        activate(library, build(library, template_request(library, "report", "个人报告")))
        reference = available_templates(library.owner, "report")["items"][0]["reference"]
        template_source = {"source": "selected"}
        refs = {"source_plan_version_id": None, "published_result_ids": [], "evidence_ref_ids": [],
                "template_reference": reference, "template_source": template_source}
        preview_content = "# 检测报告预览"

        def preview(delegation):
            preview_id = asyncio.run(record_preview(fixture.session_factory, owner=library.owner, project="ndt-project", thread="preview-thread",
                                                   delegation=delegation, digest=content_hash(preview_content), references=refs))
            return f"/api/ndt/projects/ndt-project/document-previews/{preview_id}/save"

        body = {"thread_id": "preview-thread", "operation": "create", "title": "检测报告", "content": preview_content}
        endpoint = preview("accepted")
        saved = client.post(endpoint, headers={"Idempotency-Key": "confirmed"}, json=body)
        assert saved.status_code == 200, saved.text
        payload = saved.json()
        version = client.get(f"/api/ndt/deliverables/{payload['deliverable_id']}/versions/{payload['version_id']}").json()
        assert version["template_reference"] == reference
        assert version["project_facts_snapshot"]["report_preview"]["template_source"] == template_source

        original = client.post("/api/ndt/projects/ndt-project/deliverables/candidate", headers={"Idempotency-Key": "manual"}, json={"kind": "report"})
        original_id = original.json()["deliverable_id"]
        original_version = client.get(f"/api/ndt/deliverables/{original_id}/versions").json()[0]
        refs["base_report"] = {"deliverable_id": original_id, "version_id": original_version["version_id"],
                               "version": original_version["version"], "content_hash": original_version["content_hash"]}
        mismatch = client.post(preview("different-template"), headers={"Idempotency-Key": "different-template"}, json={**body, "operation": "update"})
        assert mismatch.status_code == 409 and "另存" in mismatch.json()["detail"]

        revoked_endpoint = preview("revoked")
        library.policy(reference["document_id"], PolicyPatch(
            permissions=Permissions(authorization_source="display only"), expected_version=1), "remove-model-access")
        assert client.post(revoked_endpoint, headers={"Idempotency-Key": "revoked"}, json=body).status_code == 409
        assert client.post(endpoint, headers={"Idempotency-Key": "confirmed"}, json=body).json() == payload
    finally:
        fixture.close()


def test_project_discovery_and_candidate_recheck_after_revocation(library_fixture, tmp_path, monkeypatch):
    library = library_fixture
    fixture = _GatewayFixture(tmp_path, monkeypatch)
    try:
        client = fixture.client
        endpoint = "/api/ndt/projects/ndt-project/deliverable-templates"
        assert client.get(endpoint, params={"kind": "plan"}).status_code == 404
        assert client.post("/api/ndt/projects", headers={"Idempotency-Key": "project"}, json=_project_body()).status_code == 200
        generation = build(library, template_request(library, "plan", "方案模板"))
        activate(library, generation)
        response = client.get(endpoint, params={"kind": "plan"})
        assert response.status_code == 200, response.text
        ref = response.json()["items"][0]["reference"]
        payload = {"kind": "plan", "template_reference": ref}
        candidate = "/api/ndt/projects/ndt-project/deliverables/candidate"
        created = client.post(candidate, headers={"Idempotency-Key": "selected"}, json=payload)
        assert created.status_code == 200, created.text
        assert "冲击回波项目" in created.json()["content"] and "999" not in created.json()["content"]
        fixture.current_owner["id"] = "owner-b"
        assert client.get(endpoint, params={"kind": "plan"}).status_code == 404
        fixture.current_owner["id"] = "owner-a"
        assert client.get(endpoint, params={"kind": "other"}).status_code == 422
        library.policy(ref["document_id"], PolicyPatch(
            permissions=Permissions(authorization_source="revoked", display=False), expected_version=1), "revoke")
        assert client.post(candidate, headers={"Idempotency-Key": "after-revoke"}, json=payload).status_code == 403
        assert client.get(endpoint, params={"kind": "plan"}).json() == {"items": []}
    finally:
        fixture.close()
