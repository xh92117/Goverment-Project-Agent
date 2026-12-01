"""Synthetic acceptance for P2/P3. Provider doubles are not real recall benchmarks."""
import base64
import io
import json
import sqlite3
import zipfile
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_ndt_library import activate, build, request

from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import BuildRequest, BuildStart, LibraryReference, LibrarySearch, Permissions, PolicyPatch
from app.ndt.kb.library_schemas import TestSet as LibraryTestSet
from app.ndt.kb.packages import PackageExport, PackageInstall, Packages
from app.ndt.kb.visual import page_image
from deerflow.config.knowledge_retrieval_config import KnowledgeEmbeddingConfig, KnowledgeRetrievalConfig
from deerflow.config.paths import Paths
from deerflow.knowledge.generations import GenerationConflict


@pytest.fixture
def library(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "runtime")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: paths)
    monkeypatch.setattr("app.ndt.kb.service.get_paths", lambda: paths)
    return LibraryService("owner-a", "private")


def test_graph_expansion_has_sources_and_candidate_comparison(library):
    text = "# 1 检测要求\n检测应符合 2.1 的条件。\n\n# 2.1 限定\n湿度低于80%。\n\n# 3 检测记录\n检测记录存档。"
    body = request(library, text)
    first = build(library, body)
    activate(library, first)
    body.files[0].method = "graph"
    second = build(library, body, "graph")
    baseline = library.search(LibrarySearch(query="检测要求", strategy="keyword", limit=2), generation=first, testing=True)
    graph = library.search(LibrarySearch(query="检测要求", strategy="graph", limit=2), generation=second, testing=True)
    linked = next(hit for hit in graph["results"] if hit["citation_path"])
    assert linked["evaluation_anchor"] not in {hit["evaluation_anchor"] for hit in baseline["results"]}
    assert "80%" in linked["content"]
    assert linked["citation_path"][0]["quote"] == ""
    displayed = library.search(LibrarySearch(query="检测要求", strategy="graph", limit=2), generation=second, testing=True, purpose="display")
    assert next(hit for hit in displayed["results"] if hit["citation_path"])["citation_path"][0]["quote"] == "符合 2.1"
    assert library.store.state()["active"] == first
    assert "检测要求" in graph["results"][0]["content"]
    assert "检测要求" in baseline["results"][0]["content"]
    test = library.save_tests(LibraryTestSet(name="synthetic graph", cases=[{"search": {"query": "检测要求", "strategy": "graph", "limit": 2}, "expected": [linked["evaluation_anchor"]]}]))
    report = library.evaluate(test["id"], second)
    assert report["recall_at_k"] == 1 and report["mrr_labelled"] > 0
    assert report["p95_ms"] is None
    activate(library, second, "graph-active")
    library.policy(linked["reference"]["document_id"], PolicyPatch(permissions=Permissions(authorization_source="withdraw", snippets=False), expected_version=2), "withdraw")
    assert not library.search(LibrarySearch(query="检测", strategy="graph"))["results"]


def test_graph_does_not_guess_ambiguous_or_external_references(library):
    body = request(library, "# 1 检测\n见 2.1，符合 GB 100 第 3.1 条。\n\n# 2.1 条件\n条件甲\n\n# 2.1 条件\n条件乙", method="graph")
    generation = build(library, body)
    with sqlite3.connect(library.store.directory(generation) / "retrieval.sqlite3") as db:
        edges = db.execute("SELECT target,resolution,target_label FROM edges").fetchall()
    assert (None, "ambiguous", "2.1") in edges
    assert not any(edge[2] == "3.1" for edge in edges)
    result = library.search(LibrarySearch(query="检测", strategy="graph"), generation=generation, testing=True)
    assert any("未取全" in warning for warning in result["warnings"])


@pytest.fixture
def embeddings(monkeypatch):
    from deerflow.knowledge import embeddings as module
    config = KnowledgeRetrievalConfig(embedding=KnowledgeEmbeddingConfig(enabled=True, use="test:Fixture", model="synthetic", dimensions=2, execution="local"))
    calls = []
    class Provider:
        def embed_documents(self, texts):
            calls.extend(texts)
            return [[1.0, 0.0] if "超声" in text else [0.0, 1.0] for text in texts]
        def embed_query(self, text):
            calls.append(text)
            return [1.0, 0.0]
    monkeypatch.setattr("app.ndt.kb.enhancements.get_app_config", lambda: SimpleNamespace(knowledge_retrieval=config))
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: SimpleNamespace(knowledge_retrieval=config))
    monkeypatch.setattr(module, "_embedding_config", lambda: config.embedding)
    monkeypatch.setattr(module, "_provider", lambda: Provider())
    return config, calls


def test_strict_vectors_reuse_budget_and_config_change(library, embeddings):
    config, calls = embeddings
    body = request(library, "# 1 超声\n超声波传播。\n\n# 2 温度\n温度范围。", parameters={"semantic_index": True})
    generation = build(library, body)
    assert len(calls) == 2
    activate(library, generation)
    assert library.search(LibrarySearch(query="声学", strategy="hybrid", max_model_calls=0))["model_calls"] == 0
    result = library.search(LibrarySearch(query="声学", strategy="hybrid"))
    assert "超声" in result["results"][0]["content"] and result["model_calls"] == 1
    build(library, body, "reuse")
    assert len(calls) == 3
    config.embedding.model = "changed"
    fallback = library.search(LibrarySearch(query="声学", strategy="hybrid"))
    assert not fallback["results"] and fallback["warnings"] and len(calls) == 3
    config.embedding.execution = "external"
    with pytest.raises(PermissionError):
        library.preview(body)


def test_embedding_failure_is_not_hash_fallback_or_automatic_replay(library, embeddings, monkeypatch):
    from deerflow.knowledge import embeddings as module
    calls = []
    class Broken:
        def embed_documents(self, texts):
            calls.append(texts)
            raise TimeoutError("unknown response")
    monkeypatch.setattr(module, "_provider", lambda: Broken())
    body = request(library, parameters={"semantic_index": True})
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "broken")
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "failed"
    retry = library.retry(job["id"], "retry")
    library.run(retry["id"])
    assert library.job(retry["id"])["state"] == "failed" and len(calls) == 1
    assert library.store.state()["active"] is None


def test_embedding_budget_and_local_rerank_admission(library, embeddings, monkeypatch):
    config, calls = embeddings
    body = request(library, "# 1 检测\n" + "合成文本" * 500, parameters={"semantic_index": True, "max_embedding_chars": 1000})
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "budget")
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "failed" and not calls
    generation = build(library, request(library), "keyword")
    config.reranker_path = "fixture-only"
    paired = []
    class Reranker:
        def predict(self, pairs):
            paired.extend(pairs)
            return list(range(len(pairs)))
    monkeypatch.setattr("app.ndt.kb.enhancements._reranker", lambda path: Reranker())
    query = LibrarySearch(query="检测", strategy="keyword", rerank=True, max_model_calls=0)
    assert library.search(query, generation=generation, testing=True)["model_calls"] == 0 and not paired
    result = library.search(query.model_copy(update={"max_model_calls": 1}), generation=generation, testing=True)
    assert result["usage"]["rerank_calls"] == 1 and result["usage"]["rerank_pairs"] == len(paired)
    assert result["results"][0]["route"].endswith("+rerank")


def test_cross_document_edges_require_explicit_edition_and_current_permission(library):
    first = request(library, "# 1 检测要求\n应符合 GB 100-2025 第 2.1 条。", method="graph")
    upload = library.upload("standard.md", b"# 2.1 Limit\nSynthetic scope limit.", "test")
    standard = {"standard_number": "GB 100", "edition": "2025", "title": "Synthetic", "source": "test", "status": "current", "method": "impact_echo",
                "status_source": "test", "status_checked_on": "2026-10-21",
                "license": {"store_full_text": True, "display": True, "snippets": True, "authorization_source": "test"}}
    first.files.append(type(first.files[0]).model_validate({"upload_id": upload["upload_id"], "title": "Synthetic standard", "document_type": "standard", "standard": standard, "permissions": {"authorization_source": "test"}}))
    generation = build(library, first)
    result = library.search(LibrarySearch(query="检测要求", strategy="graph"), generation=generation, testing=True)
    related = next(hit for hit in result["results"] if hit["citation_path"])
    assert related["metadata"]["standard_number"] == "GB 100"
    library.policy(related["reference"]["document_id"], PolicyPatch(permissions=Permissions(authorization_source="test", snippets=False), expected_version=0), "restrict")
    result = library.search(LibrarySearch(query="检测要求", strategy="graph"), generation=generation, testing=True)
    assert not any(hit["citation_path"] for hit in result["results"])
    assert result["warnings"]


def test_visual_original_page_and_scan_capability(library, monkeypatch):
    import fitz
    pdf = fitz.open()
    pdf.new_page().insert_text((50, 80), "1 Inspection\nSynthetic ultrasound inspection source evidence.")
    upload = library.upload("visual.pdf", pdf.tobytes(), "synthetic")
    body = BuildRequest(files=[{"upload_id": upload["upload_id"], "title": "PDF", "method": "visual", "permissions": {"authorization_source": "test"}}])
    generation = build(library, body)
    activate(library, generation)
    hit = library.search(LibrarySearch(query="ultrasound"))["results"][0]
    ref = LibraryReference.model_validate(hit["reference"])
    image = page_image(library, ref)
    assert image["image"].startswith("data:image/png;base64,") and image["page"] == 1
    assert hit["location"]["visual"]["regions"]
    with pytest.raises(PermissionError):
        page_image(LibraryService("owner-b", "private"), ref)
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    scan = fitz.open()
    scan.new_page()
    upload = library.upload("scan.pdf", scan.tobytes(), "synthetic")
    assert upload["recommendation"]["method"] == "chunks"
    body.files[0].upload_id = upload["upload_id"]
    with pytest.raises(ValueError, match="OCR"):
        library.preview(body)


def test_visual_tables_and_unchanged_page_cache(library):
    import fitz
    pdf = fitz.open()
    page = pdf.new_page()
    page.insert_text((50, 70), "1 Inspection table for synthetic validation")
    for y in (100, 130, 160):
        page.draw_line((50, y), (250, y))
    for x in (50, 150, 250):
        page.draw_line((x, 100), (x, 160))
    for x, y, text in [(60, 120, "Limit"), (160, 120, "Unit"), (60, 150, "10"), (160, 150, "mm")]:
        page.insert_text((x, y), text)
    page.insert_text((50, 190), "Note: synthetic conditions only.")
    source = library.upload("table.pdf", pdf.tobytes(), "synthetic")
    body = BuildRequest(files=[{"upload_id": source["upload_id"], "title": "table", "method": "visual", "permissions": {"authorization_source": "test"}}])
    preview = library.preview(body)
    tables = [table for block in preview["files"][0]["blocks"] for table in block["visual"]["tables"]]
    assert any(["10", "mm"] in table["cells"] for table in tables)
    pdf.new_page().insert_text((50, 70), "Additional synthetic page for incremental validation.")
    updated = library.upload("table2.pdf", pdf.tobytes(), "synthetic")
    body.files[0].upload_id = updated["upload_id"]
    library.preview(body)
    with library.db() as db:
        event = json.loads(db.execute("SELECT payload FROM library_events WHERE action='visual_parse' ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert event["reused_pages"] == 1 and event["parsed_pages"] == 1


@pytest.fixture
def signing(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    private, trust = tmp_path / "private.key", tmp_path / "trust.json"
    private.write_text(base64.b64encode(key.private_bytes_raw()).decode())
    trust.write_text(json.dumps({"synthetic": base64.b64encode(key.public_key().public_bytes_raw()).decode()}))
    monkeypatch.setenv("NDT_KB_SIGNING_KEY_FILE", str(private))
    monkeypatch.setenv("NDT_KB_TRUST_FILE", str(trust))
    monkeypatch.setenv("NDT_KB_PUBLISHER", "synthetic")
    return trust


def publish(library, generation, key, parent=None):
    test = library.save_tests(LibraryTestSet(name="package synthetic", cases=[{"search": {"query": "检测", "strategy": "keyword"}}]))
    library.evaluate(test["id"], generation)
    packages = Packages(library)
    body = PackageExport(generation=generation, test_id=test["id"], parent=parent)
    result = packages.export(body, key)
    assert packages.export(body, key) == result
    return result["package_id"], (packages.root / (result["package_id"] + ".zip")).read_bytes()


def test_signed_full_delta_conflicts_and_revocation_survive_rollback(library, signing, tmp_path, monkeypatch):
    source = LibraryService("admin", "public")
    body = request(source, permissions={"authorization_source": "test", "export": True}, method="graph")
    first = build(source, body)
    activate(source, first)
    package_id, data = publish(source, first, "package1")
    paths = Paths(tmp_path / "deployment2")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: paths)
    target = LibraryService("admin", "public")
    manager = Packages(target)
    preview = manager.stage(data)
    assert not any(change["conflict"] for change in preview["changes"])
    installed = manager.install(PackageInstall(package_id=package_id, expected_version=0), "install1")
    assert target.store.state()["active"] is None
    activate(target, installed["generation"])
    ref = LibraryReference.model_validate(target.search(LibrarySearch(query="检测"))["results"][0]["reference"])
    modified = request(source, "# 1 检测\n修订后的检测条件。", document_id=ref.document_id, permissions={"authorization_source": "test", "export": True}, method="graph")
    second = build(source, modified, "updated")
    next_id, delta = publish(source, second, "package2", package_id)
    target.policy(ref.document_id, PolicyPatch(permissions=Permissions(authorization_source="withdraw", export=True), deleted=True, expected_version=1), "withdraw")
    changed = manager.stage(delta)
    assert changed["changes"][0]["conflict"] and changed["changes"][0]["revoked"]
    with pytest.raises(GenerationConflict):
        manager.install(PackageInstall(package_id=next_id, expected_version=2), "unresolved")
    candidate = manager.install(PackageInstall(package_id=next_id, expected_version=2, choices={ref.document_id: "keep"}), "kept")
    activate(target, candidate["generation"], "new")
    activate(target, installed["generation"], "rollback")
    assert not target.search(LibrarySearch(query="检测"))["results"]
    with pytest.raises(PermissionError):
        target.read(ref)
    assert manager.install(PackageInstall(package_id=next_id, expected_version=2, choices={ref.document_id: "keep"}), "kept")["generation"] == candidate["generation"]


def test_package_tamper_untrusted_paths_and_private_scope(library, signing):
    with pytest.raises(PermissionError):
        Packages(library)
    public = LibraryService("admin", "public")
    generation = build(public, request(public, permissions={"authorization_source": "test", "export": True}))
    _, data = publish(public, generation, "export")
    original = zipfile.ZipFile(io.BytesIO(data))
    bad_signature = json.loads(original.read("manifest.json"))
    bad_signature["signature"] = base64.b64encode(bytes(64)).decode()
    object_name = next(name for name in original.namelist() if name.startswith("objects/"))
    original_object = original.read(object_name)
    corrupted_object = bytes([original_object[0] ^ 1]) + original_object[1:]
    for name, replacement in [("manifest.json", b"{}"), ("../../escape", b"bad"),
                              ("manifest.json", json.dumps(bad_signature).encode()), (object_name, corrupted_object)]:
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            for entry in original.namelist():
                archive.writestr(entry, replacement if entry == name else original.read(entry))
            if name not in original.namelist():
                archive.writestr(name, replacement)
        with pytest.raises((KeyError, ValueError, PermissionError)):
            Packages(public).stage(stream.getvalue())
    signing.write_text("{}")
    with pytest.raises(PermissionError):
        Packages(public).stage(data)


def test_package_removal_and_permission_restriction_are_sticky(library, signing, tmp_path, monkeypatch):
    source = LibraryService("admin", "public")
    first = build(source, request(source, permissions={"authorization_source": "test", "export": True, "external_model": True}))
    activate(source, first)
    package_id, data = publish(source, first, "one")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: Paths(tmp_path / "recipient"))
    target = LibraryService("admin", "public")
    manager = Packages(target)
    manager.stage(data)
    one = manager.install(PackageInstall(package_id=package_id, expected_version=0), "one")
    activate(target, one["generation"])
    doc_id = target.documents()[0]["document_id"]
    source.policy(doc_id, PolicyPatch(permissions=Permissions(authorization_source="test", export=True, external_model=False), expected_version=1), "restrict")
    restricted_id, restricted = publish(source, first, "restricted", package_id)
    manager.stage(restricted)
    two = manager.install(PackageInstall(package_id=restricted_id, expected_version=1), "two")
    activate(target, two["generation"], "two")
    activate(target, one["generation"], "back")
    assert not target.search(LibrarySearch(query="检测"), purpose="external_model")["results"]
    source.policy(doc_id, PolicyPatch(permissions=Permissions(authorization_source="test", export=True), deleted=True, expected_version=2), "delete")
    deleted_id, deleted = publish(source, first, "deleted", restricted_id)
    manager.stage(deleted)
    three = manager.install(PackageInstall(package_id=deleted_id, expected_version=3), "three")
    activate(target, three["generation"], "three")
    assert target.documents() == []
    activate(target, one["generation"], "back-again")
    assert not target.search(LibrarySearch(query="检测"))["results"]


def test_package_admin_conflict_and_stale_activation(library, signing, tmp_path, monkeypatch):
    source = LibraryService("admin", "public")
    first = build(source, request(source, permissions={"authorization_source": "test", "export": True}))
    activate(source, first)
    package_id, data = publish(source, first, "one")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: Paths(tmp_path / "recipient"))
    target = LibraryService("admin", "public")
    manager = Packages(target)
    manager.stage(data)
    one = manager.install(PackageInstall(package_id=package_id, expected_version=0), "one")
    activate(target, one["generation"])
    doc_id = target.documents()[0]["document_id"]
    local = build(target, request(target, "# 1 检测\n本地管理员修订", document_id=doc_id, permissions={"authorization_source": "test", "export": True}), "local")
    activate(target, local, "local")
    unchanged_id, unchanged = publish(source, first, "unchanged", package_id)
    unchanged_preview = manager.stage(unchanged)
    assert not unchanged_preview["changes"][0]["conflict"] and unchanged_preview["changes"][0]["default_action"] == "keep"
    retained = manager.install(PackageInstall(package_id=unchanged_id, expected_version=2), "unchanged")
    assert target.documents(retained["generation"])[0]["revision"] == target.documents(local)[0]["revision"]
    next_gen = build(source, request(source, "# 1 检测\n发行方新版", document_id=doc_id, permissions={"authorization_source": "test", "export": True}), "next")
    next_id, delta = publish(source, next_gen, "two", package_id)
    preview = manager.stage(delta)
    assert preview["changes"][0]["conflict"]
    adopted = manager.install(PackageInstall(package_id=next_id, expected_version=2, choices={doc_id: "adopt"}), "adopt")
    target.policy(doc_id, PolicyPatch(permissions=Permissions(authorization_source="test", export=True), expected_version=2), "edit-policy")
    with pytest.raises(GenerationConflict, match="冲突"):
        activate(target, adopted["generation"], "stale")
    assert target.store.state()["active"] == local


def test_http_package_and_visual_roles(library, monkeypatch):
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from app.gateway.routers import ndt_library
    identity = SimpleNamespace(id="owner-a", system_role="user", email=None)
    monkeypatch.setattr(ndt_library, "get_effective_user_id", lambda: identity.id)
    app = FastAPI()
    @app.middleware("http")
    async def actor(request: Request, call_next):
        request.state.user = identity
        return await call_next(request)
    app.include_router(ndt_library.router)
    with TestClient(app) as client:
        assert client.post("/api/ndt/library/public/packages/stage", files={"file": ("fake.zip", b"invalid")}).status_code == 403
        assert client.get("/api/ndt/library/public/packages/" + "a" * 64).status_code == 403
        assert client.post("/api/ndt/library/private/recall", json={"search": {"query": "x", "owner": "other"}}).status_code == 422
        assert "packages" not in client.get("/api/ndt/library/private").json()["capabilities"]
        identity.system_role = "admin"
        assert client.post("/api/ndt/library/public/packages/stage", files={"file": ("fake.zip", b"invalid")}).status_code == 422
        assert client.get("/api/ndt/library/public/packages/" + "a" * 64).status_code == 404


@pytest.mark.parametrize("value", [[], [0, 0], [float("nan"), 1], [float("inf"), 1], [1e308, 1e308]])
def test_invalid_provider_vectors_are_rejected(value):
    from app.ndt.kb.enhancements import vector
    with pytest.raises(ValueError):
        vector(value)


def test_package_preview_rejects_concurrent_policy_change(library, signing, monkeypatch):
    public = LibraryService("admin", "public")
    generation = build(public, request(public, permissions={"authorization_source": "test", "export": True}))
    activate(public, generation)
    package_id, _ = publish(public, generation, "package")
    doc_id = public.documents()[0]["document_id"]
    original = public.documents
    def raced(generation=None):
        documents = original(generation)
        public.policy(doc_id, PolicyPatch(permissions=Permissions(authorization_source="test", export=False), expected_version=1), "concurrent")
        return documents
    monkeypatch.setattr(public, "documents", raced)
    # policy() also enumerates documents; return the actual rows on that nested call.
    def raced_once(generation=None):
        monkeypatch.setattr(public, "documents", original)
        return raced(generation)
    monkeypatch.setattr(public, "documents", raced_once)
    with pytest.raises(GenerationConflict, match="预览"):
        Packages(public).preview(package_id)
