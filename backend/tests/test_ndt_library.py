"""Synthetic library lifecycle, isolation and retained-reference regressions."""
import pytest
from pydantic import ValidationError

from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import BuildRequest, BuildStart, DocumentPatch, LibraryReference, LibrarySearch, Permissions, PolicyPatch
from app.ndt.kb.library_schemas import TestSet as LibraryTestSet
from app.ndt.kb.templates import load_template, render_template
from deerflow.config.paths import Paths
from deerflow.knowledge.generations import GenerationConflict


@pytest.fixture
def library(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "runtime")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: paths)
    monkeypatch.setattr("app.ndt.kb.service.get_paths", lambda: paths)
    return LibraryService("owner-a", "private")


def request(library, text="# 1 检测\n合成检测条款。\n\n# 2 表格\n|限值|单位|\n|---|---|\n|10|mm|", **overrides):
    upload = library.upload("synthetic.md", text.encode(), "synthetic test only")
    return BuildRequest(files=[{"upload_id": upload["upload_id"], "title": "合成检测资料", "permissions": {"authorization_source": "test", "external_model": True}, **overrides}])


def build(library, body, key="build"):
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), key)
    library.run(job["id"])
    job = library.job(job["id"])
    assert job["state"] == "testable", job
    return job["result"]["generation"]


def activate(library, generation, key="activate"):
    return library.activate(generation, library.store.state()["revision"], key)


def test_candidates_isolation_grants_and_revocation(library):
    generation = build(library, request(library))
    query = LibrarySearch(query="检测")
    assert library.search(query)["count"] == 0
    candidate = library.search(query, generation=generation, testing=True)
    assert candidate["count"] > 0
    ref = LibraryReference.model_validate(candidate["results"][0]["reference"])
    with pytest.raises(PermissionError):
        library.read(ref)
    with pytest.raises(PermissionError):
        library.search(query, generation=generation)
    activate(library, generation)
    results = library.search(query)
    ref = LibraryReference.model_validate(results["results"][0]["reference"])
    assert "合成" in library.read(ref)["content"]
    with pytest.raises(PermissionError):
        LibraryService("owner-b", "private").read(ref)
    with pytest.raises(PermissionError):
        LibraryService("owner-a", "public").read(ref)
    library.policy(ref.document_id, PolicyPatch(permissions=Permissions(authorization_source="revoked", display=False, snippets=False, external_model=False), expected_version=1), "revoke")
    library.activate(generation, 2, "rollback")
    assert library.search(query)["count"] == 0
    with pytest.raises(PermissionError):
        library.read(ref)


def test_general_continuation_binds_scope_purpose_content_and_current_permission(library):
    from app.ndt.kb.retrieval import read_evidence
    from app.ndt.kb.runtime import search
    from app.ndt.kb.schemas import EvidenceRead

    generation = build(library, request(library, "# 1 检测\n" + "合成原文。" * 35,
        permissions={"authorization_source": "test", "external_model": True, "snippet_chars": 30}))
    activate(library, generation)
    hit = search(library.owner, library.scope, LibrarySearch(query="检测"))["results"][0]
    root_ref = LibraryReference.model_validate(hit["reference"])

    def model_read(ref):
        return read_evidence(library.owner, EvidenceRead(reference=ref, purpose="external_model"), source_type="general")

    page = model_read(root_ref)
    next_ref = LibraryReference.model_validate(page["pagination"]["next_reference"])
    assert len(page["content"]) == next_ref.context_start == 30
    with pytest.raises(PermissionError):
        model_read(next_ref.model_copy(update={"context_start": next_ref.context_start + 1}))
    with pytest.raises(PermissionError):
        LibraryService("owner-b", "private").read(next_ref, purpose="external_model")
    with pytest.raises(PermissionError):
        LibraryService(library.owner, "public").read(next_ref, purpose="external_model")
    with pytest.raises(PermissionError):
        library.read(next_ref, purpose="snippets")

    parts = [page["content"]]
    reference = next_ref
    while reference is not None:
        page = model_read(reference)
        assert page["pagination"]["start"] == sum(map(len, parts))
        assert 0 < len(page["content"]) <= 30
        parts.append(page["content"])
        following = page["pagination"]["next_reference"]
        reference = LibraryReference.model_validate(following) if following else None
    assert "".join(parts) == library.read(root_ref)["content"]

    for key, changes in (("shorter", {"snippet_chars": 10}), ("no-display", {"display": False}), ("no-model", {"external_model": False})):
        permissions = Permissions(authorization_source="updated", **({"external_model": True, "snippet_chars": 30} | changes))
        library.policy(root_ref.document_id, PolicyPatch(permissions=permissions, expected_version=library.store.state()["revision"]), key)
        with pytest.raises(PermissionError):
            model_read(next_ref)
        if key == "shorter":
            assert len(model_read(root_ref)["content"]) == 10
        if key == "no-display":
            assert "pagination" not in model_read(root_ref)


def test_structure_verifies_snapshot_once_and_rechecks_permission(library, monkeypatch):
    text = "\n\n".join(f"# {index} 检测条款\n合成资料第{index}项。" for index in range(1, 51))
    generation = build(library, request(library, text))
    doc = library.documents(generation)[0]
    from unittest.mock import Mock
    verify = Mock(wraps=library.store.verify)
    monkeypatch.setattr(library.store, "verify", verify)
    result = library.structure(doc["document_id"], generation)
    assert len(result["results"]) == 50
    verify.assert_called_once_with(generation)
    ref = LibraryReference.model_validate(result["results"][0]["reference"])
    assert result["results"][0]["content"] == library.read(ref, require_grant=False)["content"]
    assert library.store.state()["active"] is None
    with pytest.raises(PermissionError):
        library.read(ref)

    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="revoked", display=False), expected_version=0), "revoke-structure")
    with pytest.raises(PermissionError):
        library.structure(doc["document_id"], generation)


def test_structure_rejects_corrupt_snapshot(library):
    generation = build(library, request(library))
    doc = library.documents(generation)[0]
    _, entries = library.store.entries(generation)
    entry = next(item for item in entries if item.entry_type == "section")
    (library.store.directory(generation) / entry.file_path).write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        library.structure(doc["document_id"], generation)


def test_incremental_stability_rename_old_evidence_and_same_name(library):
    first = build(library, request(library))
    activate(library, first)
    ref = LibraryReference.model_validate(library.search(LibrarySearch(query="检测"))["results"][0]["reference"])
    body = request(library, "# 0 前言\n新段落。\n\n# 1 检测\n合成检测条款。", document_id=ref.document_id)
    preview = library.preview(body)
    assert preview["files"][0]["reused_blocks"] == 1
    second = build(library, body, "next")
    activate(library, second, "next-active")
    assert "合成" in library.read(ref)["content"]
    library.edit_document(ref.document_id, DocumentPatch(title="新名称", folder="逻辑目录", expected_version=2), "rename")
    assert library.documents()[0]["title"] == "新名称"
    assert library.read(ref)["reference"] == ref.model_dump()
    with pytest.raises(ValueError, match="同名"):
        library.preview(request(library, "新内容"))


def test_idempotency_preview_parameters_and_template_confirmation(library):
    body = request(library)
    preview = library.preview(body)
    start = BuildStart(preview_id=preview["preview_id"], request=body)
    job = library.start(start, "stable")
    assert library.start(start, "stable")["id"] == job["id"]
    body.files[0].parameters.target_tokens = 500
    with pytest.raises(GenerationConflict, match="预览"):
        library.start(BuildStart(preview_id=preview["preview_id"], request=body), "different")
    library.cancel(job["id"])
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "cancelled"
    wiki = request(library, "# 检测报告\n项目：{{项目名称}}\n样例值：999", document_type="report_template", method="wiki")
    with pytest.raises(ValueError, match="确认"):
        p = library.preview(wiki)
        library.start(BuildStart(preview_id=p["preview_id"], request=wiki), "unconfirmed")


def test_template_contract_and_missing_values(library):
    body = request(library, "# 检测报告\n{{项目名称}}\n{{检测值}}\n样例999", document_type="report_template", method="wiki", confirmed=True,
        fields=[{"name": "项目名称", "source": "project", "source_key": "name"}, {"name": "检测值", "kind": "number", "unit": "mm", "source": "result", "source_key": "measurement"}])
    generation = build(library, body)
    activate(library, generation)
    ref = LibraryReference.model_validate(library.search(LibrarySearch(query="检测报告"))["results"][0]["reference"])
    template = load_template(library.owner, ref, "report")
    text = render_template(template, {"project": {"name": "合成项目"}, "result": {"measurement": {"value": 12, "unit": "cm"}}})
    assert "合成项目" in text and "待补充" in text and "999" not in text and "12" not in text
    assert "12 mm" in render_template(template, {"result": {"measurement": {"value": 12, "unit": "mm"}}})
    with pytest.raises(ValueError):
        load_template(library.owner, ref, "plan")


def test_no_fake_metrics_and_strict_inputs(library):
    generation = build(library, request(library))
    saved = library.save_tests(LibraryTestSet(name="合成未标注", cases=[{"search": {"query": "检测"}}]))
    result = library.evaluate(saved["id"], generation)
    assert result["recall_at_k"] is None and result["unlabelled"] == 1
    assert result["cost"] is None
    for payload in ({"query": "检测", "owner": "owner-b"}, {"query": "检测", "generation": generation}):
        with pytest.raises(ValidationError):
            LibrarySearch.model_validate(payload)


def test_failed_build_keeps_active_generation(library, monkeypatch):
    active = build(library, request(library))
    activate(library, active)
    doc_id = library.documents()[0]["document_id"]
    body = request(library, "# 检测\n合成新版本", document_id=doc_id)
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "failure")
    monkeypatch.setattr(library.store, "build", lambda *args: (_ for _ in ()).throw(ValueError("synthetic failure")))
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "failed"
    assert library.store.state()["active"] == active


def test_http_management_runtime_and_candidate_boundaries(library, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.gateway.routers import ndt_library
    public = LibraryService("admin", "public")
    candidate = build(public, request(public))
    document_id = public.documents(candidate)[0]["document_id"]
    structure_path = f"/api/ndt/library/public/documents/{document_id}/structure?generation={candidate}"
    identity = {"id": "owner-a", "system_role": "user"}
    monkeypatch.setattr(ndt_library, "get_effective_user_id", lambda: identity["id"])
    app = FastAPI()

    @app.middleware("http")
    async def user_context(request, call_next):
        request.state.user = SimpleNamespace(**identity)
        return await call_next(request)

    app.include_router(ndt_library.router)
    with TestClient(app) as client:
        for path in ("/public", "/public/documents", "/public/migration"):
            assert client.get("/api/ndt/library" + path).status_code == 403
        assert client.get(structure_path).status_code == 403
        assert client.post("/api/ndt/library/public/recall", json={"search": {"query": "检测"}, "generation": candidate}).status_code == 403
        assert client.post("/api/ndt/library/private/recall", json={"search": {"query": "检测"}, "joint": True}).status_code == 403
        identity.update(id="admin", system_role="admin")
        assert client.get("/api/ndt/library/public").status_code == 200
        structure = client.get(structure_path)
        assert structure.status_code == 200
        assert structure.json()["results"][0]["reference"]["generation"] == candidate
        assert public.store.state()["active"] is None
        response = client.post("/api/ndt/library/public/recall", json={"search": {"query": "检测"}, "generation": candidate})
        assert response.status_code == 200, response.text
        ref = response.json()["results"][0]["reference"]
        assert client.post("/api/ndt/library/evidence/read", json=ref).status_code == 403
        activate(public, candidate)
        public.search(LibrarySearch(query="检测"))
        assert client.post("/api/ndt/library/evidence/read", json=ref).status_code == 200
        identity.update(id="owner-a", system_role="user")
        assert client.post("/api/ndt/library/evidence/read", json=ref).status_code == 403
        consumer = LibraryService("owner-a", "public")
        consumer.search(LibrarySearch(query="检测"))
        assert client.post("/api/ndt/library/evidence/read", json=ref).status_code == 200
        assert client.get("/api/ndt/library/public").status_code == 403


def test_startup_recovery_and_schema_catalog(library):
    from app.ndt.kb.library import recover_library_jobs
    from app.ndt.tools import action_tool_schema
    body = request(library)
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "queued")
    assert recover_library_jobs() == 1
    assert library.job(job["id"])["state"] == "failed"
    new = library.retry(job["id"], "retry")
    library.run(new["id"])
    assert library.job(new["id"])["state"] == "testable"
    schema = action_tool_schema(None).model_json_schema()
    assert "SearchInput" not in schema.get("$defs", {})


def test_docx_fields_tables_and_archive_validation(library, tmp_path):
    import io
    import zipfile
    xml = '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>检测报告</w:t></w:r></w:p><w:sdt><w:sdtPr><w:tag w:val="项目名称"/></w:sdtPr><w:sdtContent><w:p><w:r><w:t>示例项目</w:t></w:r></w:p></w:sdtContent></w:sdt><w:p><w:r><w:t>{{检测值}}</w:t></w:r></w:p></w:body></w:document>'
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("word/document.xml", xml)
    uploaded = library.upload("synthetic.docx", stream.getvalue(), "test")
    assert uploaded["error"] is None
    assert {field["name"] for field in uploaded["fields"]} == {"项目名称", "检测值"}
    assert uploaded["recommendation"]["method"] == "wiki"


def test_docx_table_footnote_and_invalid_archive(library):
    import io
    import zipfile
    xml = '''<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
    <w:tbl><w:tr><w:tc><w:p><w:r><w:t>限值</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>单位</w:t></w:r></w:p></w:tc></w:tr>
    <w:tr><w:tc><w:p><w:r><w:t>10</w:t><w:footnoteReference w:id="1"/></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>mm</w:t></w:r></w:p></w:tc></w:tr></w:tbl>
    </w:body></w:document>'''
    notes = '<w:footnotes xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:footnote w:id="1"><w:p><w:r><w:t>仅限合成条件</w:t></w:r></w:p></w:footnote></w:footnotes>'
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("word/document.xml", xml)
        archive.writestr("word/footnotes.xml", notes)
    uploaded = library.upload("table.docx", stream.getvalue(), "test")
    body = BuildRequest(files=[{"upload_id": uploaded["upload_id"], "title": "合成表格", "permissions": {"authorization_source": "test"}}])
    blocks = library.preview(body)["files"][0]["blocks"]
    assert len(blocks) == 1
    assert "|限值|单位|" in blocks[0]["text"] and "仅限合成条件" in blocks[0]["text"] and "|mm|" in blocks[0]["text"]
    assert library.upload("broken.docx", b"invalid zip", "test")["error"]


def test_template_http_version_pin_and_revocation(library, tmp_path, monkeypatch):
    from test_ndt_stage1 import _GatewayFixture, _project_body
    fixture = _GatewayFixture(tmp_path, monkeypatch)
    try:
        client = fixture.client
        assert client.post("/api/ndt/projects", headers={"Idempotency-Key": "project"}, json=_project_body()).status_code == 200
        body = request(library, "# 检测方案\n{{项目名称}}\n样例999", document_type="plan_template", method="wiki", confirmed=True,
                       fields=[{"name": "项目名称", "source": "project", "source_key": "name"}])
        generation = build(library, body)
        ref = LibraryReference.model_validate(library.search(LibrarySearch(query="检测方案"), generation=generation, testing=True)["results"][0]["reference"])
        payload = {"kind": "plan", "template_reference": ref.model_dump()}
        endpoint = "/api/ndt/projects/ndt-project/deliverables/candidate"
        assert client.post(endpoint, json=payload, headers={"Idempotency-Key": "candidate"}).status_code == 403
        activate(library, generation)
        library.search(LibrarySearch(query="检测方案"))
        created = client.post(endpoint, json=payload, headers={"Idempotency-Key": "draft"})
        assert created.status_code == 200, created.text
        assert "冲击回波项目" in created.json()["content"] and "999" not in created.json()["content"]
        versions = client.get(f"/api/ndt/deliverables/{created.json()['deliverable_id']}/versions").json()
        assert versions[0]["template_reference"] == ref.model_dump()
        library.policy(ref.document_id, PolicyPatch(permissions=Permissions(authorization_source="revoked", display=False), expected_version=1), "revoked")
        assert client.post(endpoint, json=payload, headers={"Idempotency-Key": "after-revoke"}).status_code == 403
        versions = client.get(f"/api/ndt/deliverables/{created.json()['deliverable_id']}/versions").json()
        assert "template_unavailable" in versions[0]["revalidation_reasons"]
    finally:
        fixture.close()


def test_material_fixed_scope_hash_and_role(library, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from deerflow.runtime.user_context import set_current_user, reset_current_user
    from deerflow.knowledge.schemas import KnowledgeFileReadResponse, KnowledgeIndexSearchResponse, KnowledgeIndexSearchResult, KnowledgeIndexEntry
    from app.ndt.kb.runtime import _legacy_materials, read_material
    from app.ndt.kb.schemas import MaterialReference
    state = {"hash": "a" * 64}
    def read(body, *, user_id, scope):
        assert user_id == "owner-a" and scope in {"private", "public"}
        return KnowledgeFileReadResponse(file_path=body.file_path, resolved_path="hidden", content="合成普通资料", truncated=False, content_hash=state["hash"])
    monkeypatch.setattr("deerflow.knowledge.read_knowledge_file_combined", read)
    monkeypatch.setattr("deerflow.knowledge.storage.search_knowledge_index_entries", lambda body, **kwargs:
        KnowledgeIndexSearchResponse(count=1, results=[KnowledgeIndexSearchResult(score=1, entry=KnowledgeIndexEntry(index_id="synthetic", title="合成", category="reference", file_path="reference.md", created_at="now", updated_at="now"))]))
    token = set_current_user(SimpleNamespace(id="owner-a", system_role="admin"))
    try:
        hits = _legacy_materials("owner-a", "private", LibrarySearch(query="合成"))
        ref = MaterialReference.model_validate(hits[0]["reference"])
        assert read_material("owner-a", ref)["content"] == "合成普通资料"
        with pytest.raises(PermissionError):
            read_material("owner-a", ref.model_copy(update={"owner": "owner-b"}))
        public = MaterialReference.model_validate(_legacy_materials("owner-a", "public", LibrarySearch(query="合成"))[0]["reference"])
        state["hash"] = "b" * 64
        with pytest.raises(PermissionError, match="修改"):
            read_material("owner-a", ref)
        reset_current_user(token)
        token = set_current_user(SimpleNamespace(id="owner-a", system_role="user"))
        with pytest.raises(PermissionError):
            read_material("owner-a", public)
        assert _legacy_materials("owner-a", "public", LibrarySearch(query="合成")) == []
    finally:
        reset_current_user(token)


def test_fixed_tools_and_standard_exact_filters(library, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from datetime import date
    from test_ndt_stage2 import source
    from app.ndt.kb.runtime import StandaloneKnowledgeGuard, standalone_tools
    from deerflow.runtime.user_context import set_current_user, reset_current_user
    monkeypatch.setattr("app.ndt.kb.runtime._legacy_materials", lambda *args: [])
    standard = source(external_model=True).metadata.model_copy(update={"status": "current", "status_source": "synthetic", "status_checked_on": date(2026, 10, 21)})
    public = LibraryService("admin", "public")
    generation = build(public, request(public, "# 1.1 检测\n精确条款。\n\n# 1.10 检测\n邻近条款。", document_type="standard", standard=standard))
    activate(public, generation)
    query = LibrarySearch(query="ＳＹＮＴＨＥＴＩＣ－ＩＥ")
    assert public.search(query)["count"] == 2
    assert public.search(LibrarySearch(query="检测", standard_number="SYNTHETIC-IE", clause_number="１．１"))["count"] == 1
    assert Permissions.model_validate(public.documents()[0]["permissions"]).snippet_chars == 240
    token = set_current_user(SimpleNamespace(id="owner-a", system_role="user"))
    try:
        tools = {tool.name: tool for tool in standalone_tools()}
        generic = asyncio.run(tools["search_public_knowledge"].ainvoke({"search_request": {"query": "检测"}}))
        assert generic["count"] == 0
        for filter_field in ({"standard_number": "SYNTHETIC-IE"}, {"document_type": "standard"},
                             {"statuses": ["current"]}, {"valid_on": "2026-01-01"}):
            with pytest.raises(ValidationError):
                asyncio.run(tools["search_public_knowledge"].ainvoke({"search_request": {"query": "检测", **filter_field}}))
        hits = asyncio.run(tools["search_public_standards"].ainvoke({"search_request": {"query": "检测"}}))
        assert hits["count"] == 2
        ref = hits["results"][0]["reference"]
        assert asyncio.run(tools["read_public_standard"].ainvoke({"reference": ref}))["content"]
        with pytest.raises(PermissionError, match="read_public_standard"):
            asyncio.run(tools["read_public_evidence"].ainvoke({"reference": ref}))
        with pytest.raises(PermissionError):
            asyncio.run(tools["read_private_evidence"].ainvoke({"reference": ref}))
        with pytest.raises(ValidationError):
            asyncio.run(tools["search_private_knowledge"].ainvoke({"search_request": {"query": "检测", "owner": "owner-b"}}))
        guard = StandaloneKnowledgeGuard("")
        asyncio.run(guard.abefore_model({}, None))
        public.policy(ref["document_id"], PolicyPatch(permissions=Permissions(authorization_source="revoked", external_model=False), expected_version=1), "revoked")
        with pytest.raises(PermissionError, match="新建对话"):
            asyncio.run(guard.abefore_model({}, None))
    finally:
        reset_current_user(token)


@pytest.mark.parametrize("scope", ["private", "public"])
def test_uploaded_standard_uses_declared_method(library, scope):
    from app.ndt.kb.library_schemas import RetrievalSettings
    from app.ndt.kb.runtime import standard_search
    from app.ndt.kb.schemas import StandardMetadata, StandardsLookup
    from test_ndt_library_audit_fixes import standard

    library = LibraryService(library.owner, scope)
    metadata = {**standard(), "method": "低应变法"}
    with pytest.raises(ValidationError, match="method"):
        StandardMetadata.model_validate(metadata)
    with pytest.raises(ValidationError, match="method"):
        request(library, document_type="standard",
                standard={key: value for key, value in metadata.items() if key != "method"})

    body = request(library, document_type="standard", standard=metadata)
    body.retrieval = RetrievalSettings(strategy="wiki")
    activate(library, build(library, body))
    lookup = StandardsLookup(standard_number=metadata["standard_number"], method="低应变法")
    assert standard_search(library.owner, scope, lookup)["count"] > 0
    assert standard_search(library.owner, scope, lookup.model_copy(update={"method": "冲击回波法"}))["count"] == 0
