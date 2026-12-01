"""Template discovery stays scoped, active and subject to live source checks."""

import pytest
from test_ndt_library import activate, build, request
from test_ndt_stage1 import _GatewayFixture, _project_body

from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import BuildRequest, LibraryReference, Permissions, PolicyPatch
from app.ndt.kb.templates import available_templates, load_template
from deerflow.config.paths import Paths


@pytest.fixture
def library_fixture(tmp_path, monkeypatch):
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
