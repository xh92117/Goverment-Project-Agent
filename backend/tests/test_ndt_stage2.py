"""Synthetic standards only: provenance, publication and license boundaries."""

from __future__ import annotations

import json
import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.gateway.routers import ndt_standards
from app.ndt.kb.schemas import StandardImport, StandardLicense
from app.ndt.kb.service import StandardsService, legacy_standard_metadata
from deerflow.config.paths import Paths
from deerflow.knowledge.generations import GenerationConflict, KnowledgeGenerations
from deerflow.knowledge.schemas import KnowledgeFileReadRequest, KnowledgeIndexEntry, KnowledgeIndexSearchRequest
from deerflow.knowledge.sqlite_index import search_sqlite_knowledge_index_candidates, sync_sqlite_knowledge_index


def source(edition="2026", **license):
    return StandardImport.model_validate(
        {
            "metadata": {
                "standard_number": "SYNTHETIC-IE",
                "edition": edition,
                "title": "合成冲击回波标准（非工程依据）",
                "source": "synthetic fixture",
                "license": {"authorization_source": "test only", "store_full_text": True, "display": True, "snippets": True, **license},
            },
            "pages": [
                {"page": 1, "text": "# 1 范围\n合成跨页条款开始"},
                {"page": 2, "text": "条款续文。\n## 1.1 检测\n第一处同名。\n表 1 参数\n|名称|值|\n|---|---|\n|a|b|\n图 1 示意图\n说明\n## 1.2 检测\n第二处同名。\n# 附录 A 资料性附录\n## A.1 检测\n附录条款"},
            ],
        }
    )


@pytest.fixture
def service(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "runtime")
    monkeypatch.setattr("app.ndt.kb.service.get_paths", lambda: paths)
    return StandardsService(owner="owner-a", scope="private")


def publish(service, request=None, key="build-1"):
    result = service.build(request or source(), key)
    generation = result["generation"]
    service.store.activate(generation, expected_version=service.store.state()["revision"], key="activate-" + key)
    return generation


def test_cross_page_duplicate_headings_annex_provenance_and_history(service):
    first = publish(service)
    catalog = service.catalog()
    standard = catalog["versions"][0]
    assert standard["status"] == "unknown"
    assert len(standard["source_sha256"]) == 64
    clauses = service.clauses(standard["standard_id"], first)["clauses"]
    assert clauses[0]["pages"] == [1, 2]
    body = service.read_clause(clauses[0]["clause_id"], first)
    assert "条款续文" in body["content"]
    _, entries = service.store.entries(first)
    same = [entry for entry in entries if entry.title == "检测"]
    assert len(same) == 3 and len({entry.index_id for entry in same}) == 3
    assert next(c for c in clauses if c["kind"] == "table")["parent_clause"] == "1.1"
    assert next(c for c in clauses if c["kind"] == "figure")["parent_clause"] == "1.1"
    assert clauses[-1]["annex"] == "附录 A"
    request = source("2027")
    request.base_generation = first
    request.metadata.replaces = [standard["standard_id"]]
    second = publish(service, request, "build-2")
    assert len(service.catalog()["versions"]) == 2
    assert service.catalog()["versions"][1]["replaces"] == [standard["standard_id"]]
    assert service.read_clause(clauses[0]["clause_id"], first) == body
    service.store.activate(first, expected_version=2, key="rollback")
    assert service.store.state() == {"active": first, "revision": 3}
    assert len(service.catalog(second)["versions"]) == 2


def test_unknown_pages_metadata_only_and_explicit_status(service):
    request = source()
    request.pages[0].page = None
    generation = publish(service, request)
    standard_id = service.catalog()["versions"][0]["standard_id"]
    assert service.clauses(standard_id, generation)["clauses"][0]["page_status"] == "unknown"
    payload = source().model_dump(mode="json")
    payload["metadata"]["status"] = "current"
    with pytest.raises(ValidationError):
        StandardImport.model_validate(payload)
    payload["metadata"]["status"] = "unknown"
    payload["metadata"]["license"]["store_full_text"] = False
    with pytest.raises(ValidationError):
        StandardImport.model_validate(payload)
    payload["pages"] = []
    request = StandardImport.model_validate(payload)
    metadata_generation = publish(service, request, "metadata")
    assert service.catalog()["versions"][0]["source_sha256"] == "unknown"
    assert service.clauses(standard_id, metadata_generation)["clauses"] == []
    assert not (service.store.directory(metadata_generation) / "sources").exists()
    legacy = KnowledgeIndexEntry(index_id="old", title="旧标准", category="old", file_path="old.txt", created_at="old", updated_at="old")
    assert legacy_standard_metadata(legacy) == {"status": "unknown", "source_sha256": "unknown", "pages": "unknown"}


def test_local_index_never_calls_external_services_and_permissions_rechecked(service, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("External provider called")

    monkeypatch.setattr("deerflow.knowledge.sqlite_index.embed_documents_with_signature", forbidden)
    monkeypatch.setattr("deerflow.knowledge.sqlite_index.configured_embedding_signature", forbidden)
    first = publish(service, source(snippet_chars=12))
    # A fixed-generation SQL reader cannot rewrite journal/schema bytes.
    candidates = search_sqlite_knowledge_index_candidates(KnowledgeIndexSearchRequest(query="", search_mode="keyword"), root=service.store.directory(first), readonly=True)
    assert candidates
    service.store.verify(first)
    standard = service.catalog()["versions"][0]
    clause = service.clauses(standard["standard_id"], first)["clauses"][0]["clause_id"]
    assert len(service.read_clause(clause, first, purpose="snippets")["content"]) == 12
    for purpose in ("export", "external_model"):
        with pytest.raises(PermissionError):
            service.read_clause(clause, first, purpose=purpose)
    revoked = StandardLicense(authorization_source="revoked")
    service.update_license(standard["standard_id"], revoked, expected_version=1, key="revoke")
    with pytest.raises(PermissionError):
        service.read_clause(clause, first)
    with pytest.raises(PermissionError):
        service.read_clause(clause, first, purpose="snippets")
    request = source("2027")
    request.base_generation = first
    with pytest.raises(PermissionError, match="storage license"):
        service.build(request, "copy-revoked")


def test_split_clause_tracks_only_its_own_pages_and_preserves_all_text(service):
    request = source()
    request.chunk_chars = 1000
    request.pages[0].text = "# 1 检测\n" + "前" * 1300
    request.pages[1].text = "后" * 1300
    generation = publish(service, request)
    standard = service.catalog()["versions"][0]["standard_id"]
    clauses = service.clauses(standard, generation)["clauses"]
    assert [clause["pages"] for clause in clauses] == [[1], [1, 2], [2]]
    text = "".join(service.read_clause(clause["clause_id"], generation)["content"] for clause in clauses)
    assert text.count("前") == 1300 and text.count("后") == 1300


def _crash_build(root):
    store = KnowledgeGenerations(root)
    store.build("crash", "crash", lambda directory: os._exit(17))


def _switch_process(root, generation, queue):
    try:
        result = KnowledgeGenerations(root).activate(generation, expected_version=1, key="process-" + str(os.getpid()))
        queue.put(result["revision"])
    except GenerationConflict:
        queue.put("conflict")


def test_failure_crash_and_two_process_publication_preserve_active(service, monkeypatch):
    first = publish(service)
    second = service.build(source("2027"), "build-2")["generation"]
    real_sync = sync_sqlite_knowledge_index

    def fail(*args, **kwargs):
        raise OSError("injected disk full")

    monkeypatch.setattr("deerflow.knowledge.generations.sync_sqlite_knowledge_index", fail)
    with pytest.raises(OSError):
        service.build(source("2028"), "failed")
    assert service.store.state()["active"] == first
    assert service.store.list()[0]["status"] == "failed"
    monkeypatch.setattr("deerflow.knowledge.generations.sync_sqlite_knowledge_index", real_sync)
    context = multiprocessing.get_context("spawn")
    process = context.Process(target=_crash_build, args=(service.store.root,))
    process.start()
    process.join(15)
    assert process.exitcode == 17
    assert service.store.state()["active"] == first
    assert service.store.list()[0]["status"] == "incomplete"
    queue = context.Queue()
    workers = [context.Process(target=_switch_process, args=(service.store.root, second, queue)) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(15)
        assert worker.exitcode == 0
    assert {queue.get(timeout=3), queue.get(timeout=3)} == {2, "conflict"}
    assert service.catalog(first)["versions"][0]["edition"] == "2026"
    assert service.catalog()["versions"][0]["edition"] == "2027"


def test_idempotency_corruption_and_reads_during_switch(service):
    first = publish(service)
    assert service.build(source(), "build-1")["generation"] == first
    with pytest.raises(GenerationConflict):
        service.build(source("changed"), "build-1")
    second = service.build(source("2027"), "second")["generation"]

    def read():
        catalog = service.catalog()
        assert catalog["versions"][0]["edition"] == ("2026" if catalog["generation"] == first else "2027")

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures = [executor.submit(read) for _ in range(12)]
        service.store.activate(second, expected_version=1, key="switch")
        for future in futures:
            future.result()
    assert service.store.activate(second, expected_version=1, key="switch")["revision"] == 2
    (service.store.directory(first) / "index.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        service.store.activate(first, expected_version=2, key="bad-rollback")
    assert service.store.state()["active"] == second


def test_quality_rejects_truncated_body_and_retains_prior_generation(service, monkeypatch):
    first = publish(service)

    def truncated(entries, *, root, local_only):
        result = sync_sqlite_knowledge_index(entries, root=root, local_only=local_only)
        connection = sqlite3.connect(root / ".index/knowledge.sqlite3")
        try:
            connection.execute("UPDATE index_entries SET content_text='' WHERE entry_type='section'")
            connection.commit()
        finally:
            connection.close()
        return result

    monkeypatch.setattr("deerflow.knowledge.generations.sync_sqlite_knowledge_index", truncated)
    with pytest.raises(ValueError, match="truncated"):
        service.build(source("2027"), "broken-body")
    assert service.store.state()["active"] == first
    assert service.store.list()[0]["status"] == "failed"


def test_http_owner_public_license_and_generic_knowledge_boundaries(service, monkeypatch):
    monkeypatch.setenv("NDT_LEGACY_ENABLED", "true")
    from app.gateway.routers import projects
    from app.ndt.kb.service import get_paths

    owner = {"id": "owner-a"}
    monkeypatch.setattr(ndt_standards, "get_effective_user_id", lambda: owner["id"])

    async def admin(request, **kwargs):
        from fastapi import HTTPException

        if owner["id"] != "admin":
            raise HTTPException(403, "Admin required")

    monkeypatch.setattr(ndt_standards, "require_admin_user", admin)
    monkeypatch.setattr(projects, "get_effective_user_id", lambda: owner["id"])
    monkeypatch.setattr(projects, "get_paths", get_paths)
    app = FastAPI()
    app.include_router(ndt_standards.router)
    app.include_router(projects.router)
    with TestClient(app) as client:
        assert client.post("/api/ndt/standards/builds", json=source().model_dump(mode="json")).status_code == 422
        forged = source().model_dump(mode="json") | {"owner_user_id": "owner-b"}
        assert client.post("/api/ndt/standards/builds", json=forged, headers={"Idempotency-Key": "forge"}).status_code == 422
        for scope in ("private", "public"):
            owner["id"] = "owner-a" if scope == "private" else "admin"
            response = client.post(f"/api/ndt/standards/builds?scope={scope}", json=source().model_dump(mode="json"), headers={"Idempotency-Key": "build"})
            assert response.status_code == 200, response.text
            generation = response.json()["generation"]
            assert client.post(f"/api/ndt/standards/activation?scope={scope}", json={"generation": generation, "expected_version": 0}, headers={"Idempotency-Key": "activate"}).status_code == 200
            catalog = client.get(f"/api/ndt/standards?scope={scope}").json()
            standard = catalog["versions"][0]["standard_id"]
            clauses = client.get(f"/api/ndt/standards/{standard}/clauses?scope={scope}&generation={generation}").json()["clauses"]
            clause = clauses[0]["clause_id"]
            url = f"/api/ndt/standards/clauses/{clause}?scope={scope}&generation={generation}"
            assert client.get(url).status_code == 200
            assert client.get(f"/api/ndt/standards/clauses/{clause}/export?scope={scope}&generation={generation}").status_code == 403
            for other in ("owner-b", "admin"):
                owner["id"] = other
                expected = 404 if scope == "private" else 200 if other == "admin" else 403
                assert client.get(url).status_code == expected
                if scope == "public":
                    assert client.get("/api/ndt/standards?scope=public").status_code == expected
            owner["id"] = "owner-b"
            assert client.post("/api/ndt/standards/activation?scope=public", json={"generation": generation, "expected_version": 1}, headers={"Idempotency-Key": "bad"}).status_code == 403

        owner["id"] = "owner-a"
        for root in (service.store.root, get_paths().user_dir("owner-a"), get_paths().base_dir / "ndt_public"):
            response = client.post("/api/projects", json={"name": "bypass", "root_path": str(root)})
            assert response.status_code == 400 and "protected NDT" in response.text

    from deerflow.knowledge.storage import read_knowledge_file
    from deerflow.tools.builtins.knowledge_tools import knowledge_read_file_tool

    with pytest.raises((ValueError, FileNotFoundError)):
        read_knowledge_file(KnowledgeFileReadRequest(file_path=str(service.store.root / "catalog.sqlite3")), user_id="owner-a")
    with pytest.raises((ValueError, FileNotFoundError)):
        knowledge_read_file_tool.invoke({"file_path": str(service.store.root / "catalog.sqlite3"), "scope": "private"})


def test_metadata_filter_precedes_sqlite_candidate_limit(tmp_path):
    entries = [
        KnowledgeIndexEntry(index_id=str(index), title="needle", category="test", file_path="missing.txt", metadata={"tag": ["wanted"] if index == 510 else ["other"], "status": "unknown"}, created_at="today", updated_at="today")
        for index in range(511)
    ]
    sync_sqlite_knowledge_index(entries, root=tmp_path, local_only=True)
    for mode in ("keyword", "semantic", "hybrid"):
        found = search_sqlite_knowledge_index_candidates(KnowledgeIndexSearchRequest(query="needle", limit=1, search_mode=mode, metadata_filters={"tag": "wanted", "status": "unknown"}), root=tmp_path)
        assert [candidate.entry.index_id for candidate in found] == ["510"]
    with sqlite3.connect(tmp_path / ".index/knowledge.sqlite3") as connection:
        assert len(json.loads(connection.execute("SELECT entry_json FROM index_entries LIMIT 1").fetchone()[0])["metadata"]) == 2


def test_sqlite_metadata_filter_preserves_json_null_object_and_list_semantics(tmp_path):
    from deerflow.knowledge.schemas import knowledge_metadata_matches

    entry = KnowledgeIndexEntry(index_id="old", title="legacy", category="test", file_path="missing.txt", metadata={"object": {"b": 2, "a": 1}, "list": [{"a": 1}, "text"], "bool": True}, created_at="today", updated_at="today")
    sync_sqlite_knowledge_index([entry], root=tmp_path, local_only=True)
    for key, expected in [("missing", None), ("object", {"a": 1, "b": 2}), ("list", {"a": 1}), ("bool", 1), ("list", ["text"]), ("object", {"a": 9})]:
        candidates = search_sqlite_knowledge_index_candidates(KnowledgeIndexSearchRequest(metadata_filters={key: expected}), root=tmp_path)
        assert bool(candidates) == knowledge_metadata_matches(entry.metadata.get(key), expected)
