"""Permanent erasure only uses synthetic data, including failure/retry paths."""
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from test_ndt_library import activate, build, library, request
from test_ndt_library_enhancements import embeddings, publish, signing
from test_ndt_library_workflow import graph_model

from app.ndt.json_utils import canonical_json
from app.ndt.kb.deletion import _cache_keys
from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_lock import lock_for
from app.ndt.kb.library_schemas import BuildRequest, BuildStart, LibraryReference, LibrarySearch
from app.ndt.kb.packages import PackageInstall, Packages
from deerflow.config.paths import Paths
from deerflow.knowledge.generations import GenerationConflict


@pytest.mark.parametrize("method", ["chunks", "graph"])
def test_erase_all_history_and_caches_preserves_other_evidence(library, embeddings, graph_model, method):
    parameters = {"semantic_index": True} if method == "chunks" else {"graph_extraction": "model"}
    a = request(library, "# 超声\n超声法用于缺陷检测。ERASE_BODY_MARKER", method=method, parameters=parameters)
    b = request(library, "# 冲击\n冲击法用于裂纹检测。KEEP_BODY_MARKER", title="保留资料", independent=True, method=method, parameters=parameters)
    first = build(library, BuildRequest(files=[a.files[0], b.files[0]]))
    activate(library, first)
    target, kept = sorted(library.documents(), key=lambda doc: doc["title"] != "合成检测资料")
    kept_ref = LibraryReference.model_validate(library.search(LibrarySearch(query="裂纹检测", document_ids=[kept["document_id"]]))["results"][0]["reference"])
    target_ref = LibraryReference.model_validate(library.search(LibrarySearch(query="缺陷检测", document_ids=[target["document_id"]]))["results"][0]["reference"])
    changed = request(library, "# 超声\n超声法用于缺陷检测。ERASE_REVISION_MARKER", document_id=target["document_id"], method=method, parameters=parameters)
    second = build(library, changed, "revision")
    activate(library, second, "activate-revision")
    with library.db() as db:
        payload = json.loads(db.execute("SELECT payload FROM library_jobs WHERE operation_key='build'").fetchone()[0])
        target_keys = _cache_keys(payload["files"][0], payload["files"][0]["blocks"])
        kept_keys = _cache_keys(payload["files"][1], payload["files"][1]["blocks"])
    model_calls = (len(embeddings[1]), len(graph_model))
    response = library.delete_document(target["document_id"], 2, "delete")
    assert model_calls == (len(embeddings[1]), len(graph_model))
    assert response["snapshots_cleaned"] == 2 and response["revision"] == 3
    assert library.delete_document(target["document_id"], 2, "delete") == response
    assert library.catalog()["inventory"][0]["document_id"] == kept["document_id"]
    for generation in (first, second):
        library.store.verify(generation)
        assert [d["document_id"] for d in library.documents(generation)] == [kept["document_id"]]
        with closing(sqlite3.connect(library.store.directory(generation) / "retrieval.sqlite3")) as db:
            assert not db.execute("SELECT 1 FROM nodes WHERE document_id=?", (target["document_id"],)).fetchone()
            if method == "graph":
                assert db.execute("SELECT object FROM triples").fetchall() == [("裂纹检测",)]
                assert not db.execute("SELECT 1 FROM triples_fts WHERE triples_fts MATCH '缺陷检测'").fetchone()
    assert "KEEP_BODY_MARKER" in library.read(kept_ref)["content"]
    with pytest.raises((KeyError, PermissionError)):
        library.read(target_ref)
    assert not (library.root / "originals" / target["source_sha256"]).exists()
    assert (library.root / "originals" / kept["source_sha256"]).exists()
    with library.db() as db:
        remaining = {r[0] for r in db.execute("SELECT key FROM library_model_receipts")}
        assert target_keys.isdisjoint(remaining) and kept_keys <= remaining
    for path in library.root.rglob("*"):
        if path.is_file():
            assert b"ERASE_BODY_MARKER" not in path.read_bytes(), path
            assert b"ERASE_REVISION_MARKER" not in path.read_bytes(), path
    activate(library, first, "old-version")
    assert len(library.documents()) == 1


def test_shared_original_remains_until_last_document_deleted(library):
    a = request(library)
    b = a.files[0].model_copy(update={"independent": True, "title": "独立资料", "upload_id": library.upload("other.md", b"# 1 test\nshared body", "test")["upload_id"]})
    a = request(library, "# 1 test\nshared body")
    generation = build(library, BuildRequest(files=[a.files[0], b]))
    activate(library, generation)
    target, kept = library.documents()
    source = library.root / "originals" / target["source_sha256"]
    assert library.delete_document(target["document_id"], 1, "first-delete")["shared_sources_retained"] == 1
    assert source.exists()
    assert library.search(LibrarySearch(query="shared"))["count"] == 1
    library.delete_document(kept["document_id"], 2, "last-delete")
    assert not source.exists()
    assert library.catalog()["inventory"] == []
    library.store.verify(generation)


@pytest.mark.parametrize("fault", ["swap", "cleanup"])
def test_interrupted_delete_resumes_on_catalog_refresh(library, monkeypatch, fault):
    generation = build(library, request(library))
    activate(library, generation)
    target = library.documents()[0]
    original_rename, original_unlink = Path.rename, Path.unlink
    fired = False
    def rename(path, destination):
        nonlocal fired
        if fault == "swap" and path.name == "new" and not fired:
            fired = True
            raise OSError("synthetic swap failure")
        return original_rename(path, destination)
    def unlink(path, *args, **kwargs):
        nonlocal fired
        if fault == "cleanup" and path.name == "source.md" and not fired:
            fired = True
            raise OSError("synthetic cleanup failure")
        return original_unlink(path, *args, **kwargs)
    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(Path, "unlink", unlink)
    if fault == "cleanup":
        # rmtree uses os.unlink, so inject at the cleanup boundary instead.
        from app.ndt.kb import deletion
        remove = deletion._remove
        def fail(root, path):
            nonlocal fired
            if "originals" in path.parts and not fired:
                fired = True
                raise OSError("synthetic cleanup failure")
            return remove(root, path)
        monkeypatch.setattr(deletion, "_remove", fail)
    with pytest.raises(GenerationConflict, match="清理尚未完成"):
        library.delete_document(target["document_id"], 1, "delete")
    assert fired
    with pytest.raises(GenerationConflict, match="清理尚未完成"):
        library.upload("blocked.md", b"pending", "test")
    assert library.catalog()["inventory"] == []
    library.store.verify(generation)
    assert library.store.state()["revision"] == 2


def test_stale_busy_and_cross_owner_delete_do_not_change_content(library):
    generation = build(library, request(library))
    activate(library, generation)
    target = library.documents()[0]
    with pytest.raises(GenerationConflict):
        library.delete_document(target["document_id"], 0, "stale")
    with pytest.raises(KeyError):
        LibraryService("other-owner", "private").delete_document(target["document_id"], 0, "other")
    with lock_for(library.root), ThreadPoolExecutor() as pool:
        with pytest.raises(GenerationConflict, match="其他操作"):
            pool.submit(library.delete_document, target["document_id"], 1, "busy").result()
    body = request(library, "changed", document_id=target["document_id"])
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "queued")
    with pytest.raises(GenerationConflict, match="构建"):
        library.delete_document(target["document_id"], 1, "queued-delete")
    library.cancel(job["id"])
    library.store.verify(generation)


def test_partial_build_and_pdf_cache_are_erased(library, monkeypatch):
    first = build(library, request(library))
    activate(library, first)
    target = library.documents()[0]
    cache = library.root / "visual-cache"
    (cache / "pages").mkdir(parents=True)
    page = {"text": "ERASE_VISUAL_MARKER"}
    (cache / "target.json").write_text(canonical_json({"text_sha256": target["dependencies"]["parse"], "pages": [page | {"page": 1}]}), encoding="utf-8")
    (cache / "pages" / "target.json").write_text(canonical_json(page), encoding="utf-8")
    (cache / "keep.json").write_text(canonical_json({"text_sha256": "unrelated", "pages": []}), encoding="utf-8")
    body = request(library, "ERASE_FAILED_MARKER", document_id=target["document_id"])
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "failed")
    monkeypatch.setattr("app.ndt.kb.enhancements.build_auxiliary", lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("synthetic failure")))
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "failed"
    library.delete_document(target["document_id"], 1, "delete")
    assert not (cache / "target.json").exists() and not (cache / "pages" / "target.json").exists()
    assert (cache / "keep.json").exists()
    assert all(b"ERASE_FAILED_MARKER" not in p.read_bytes() for p in library.root.rglob("*") if p.is_file())


def test_public_package_erasure_preserves_other_docs_and_restrictions(library, signing, tmp_path, monkeypatch):
    source = LibraryService("admin", "public")
    permissions = {"authorization_source": "synthetic", "export": True, "external_model": False}
    a = request(source, "# 检测\nERASE_PACKAGE_MARKER", permissions=permissions)
    b = request(source, "# 保留检测\nKEEP_PACKAGE_MARKER", title="保留资料", independent=True, permissions=permissions)
    first = build(source, BuildRequest(files=[a.files[0], b.files[0]]))
    package_id, data = publish(source, first, "export")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: Paths(tmp_path / "receiver"))
    target = LibraryService("admin", "public")
    manager = Packages(target)
    manager.stage(data)
    installed = manager.install(PackageInstall(package_id=package_id, expected_version=0), "install")
    docs = target.documents(installed["generation"])
    erased = next(doc for doc in docs if doc["title"] == "合成检测资料")
    kept = next(doc for doc in docs if doc["title"] == "保留资料")
    target.delete_document(erased["document_id"], 0, "delete")
    assert not (manager.root / (package_id + ".json")).exists()
    activate(target, installed["generation"])
    assert [doc["document_id"] for doc in target.documents()] == [kept["document_id"]]
    assert not target.store.policy(kept["document_id"])["permissions"]["external_model"]
    assert target.search(LibrarySearch(query="保留检测"))["count"]
    for path in target.root.rglob("*"):
        if path.is_file():
            assert b"ERASE_PACKAGE_MARKER" not in path.read_bytes(), path


def test_delete_http_authorization_stale_and_idempotency(library, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.gateway.routers import ndt_library
    generation = build(library, request(library))
    activate(library, generation)
    document_id = library.documents()[0]["document_id"]
    identity = {"id": "owner-b", "system_role": "user"}
    monkeypatch.setattr(ndt_library, "get_effective_user_id", lambda: identity["id"])
    app = FastAPI()
    @app.middleware("http")
    async def context(request, call_next):
        request.state.user = SimpleNamespace(**identity)
        return await call_next(request)
    app.include_router(ndt_library.router)
    with TestClient(app) as client:
        def erase(scope="private", version=1, key="delete"):
            return client.request("DELETE", f"/api/ndt/library/{scope}/documents/{document_id}",
                                  json={"expected_version": version}, headers={"Idempotency-Key": key})
        assert erase("public").status_code == 403
        assert erase(version=0).status_code == 404
        identity["id"] = "owner-a"
        assert erase(version=0).status_code == 409
        response = erase()
        assert response.status_code == 200, response.text
        assert erase().json() == response.json()
        assert erase(version=2).status_code == 409
