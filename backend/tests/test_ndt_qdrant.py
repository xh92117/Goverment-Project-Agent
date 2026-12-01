"""Real Qdrant integration; run against a disposable local container only."""
import os
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from app.ndt.kb import enhancements, vector_store
from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import LibrarySearch, Permissions, PolicyPatch
from test_embedding_management import setup  # noqa: F401
from test_ndt_library import activate, build, request


@pytest.fixture
def indexed(setup, monkeypatch):
    url = os.environ.get("NDT_TEST_QDRANT_URL")
    if not url:
        pytest.skip("Set NDT_TEST_QDRANT_URL to a disposable Qdrant container")
    monkeypatch.setenv("NDT_VECTOR_BACKEND", "qdrant")
    monkeypatch.setenv("NDT_QDRANT_URL", url)
    monkeypatch.setenv("NDT_QDRANT_NAMESPACE", "test-" + uuid4().hex)
    library, _, calls = setup
    body = request(library, "# 测试\n钢珠候选直径为1.5和2毫米", parameters={"semantic_index": True},
                   permissions={"authorization_source": "test", "external_embedding": True, "external_model": True})
    generation = build(library, body)
    activate(library, generation)
    yield library, generation, calls, body
    vector_store.erase(library, {g["id"] for g in library.store.list()})


def test_real_copy_query_filter_and_warm_index(indexed, monkeypatch):
    library, generation, calls, _ = indexed
    directory = library.store.directory(generation)
    assert vector_store.status(library, generation)["state"] == "ready"
    signature = enhancements.embeddings.configured_embedding_signature()
    _, entries = library.store.entries()
    keys = {e.index_id for e in entries if e.entry_type == "section"}
    before = len(calls)
    # Ready queries must not deserialize every SQLite vector again.
    monkeypatch.setattr(vector_store, "_connect", Mock(side_effect=AssertionError("Unexpected full-vector read")))
    result = vector_store.search(library, directory, [1, 0], keys, signature, 5)
    assert set(k for k, _ in result) == keys
    assert vector_store.search(library, directory, [1, 0], {"nonexistent"}, signature, 5) == []
    assert len(calls) == before
    recall = library.search(LibrarySearch(query="钢珠", strategy="hybrid"))
    assert recall["count"] and recall["usage"]["vector_backend"] == "qdrant"
    assert recall["usage"]["embedding_ms"] >= 0
    assert recall["usage"]["vector_search_ms"] > 0


def test_candidate_rollback_and_tenant_isolation(indexed, monkeypatch):
    monkeypatch.setenv("NDT_QUERY_EMBEDDING_CACHE", "0")
    from app.ndt.kb import embedding_models
    from test_embedding_management import update
    library, first, calls, body = indexed
    body.files[0].title = "候选版本"
    body.embedding_profile = embedding_models.save(update(model="second-model"))["pending"]["id"]
    second = build(library, body, "next")
    assert library.search(LibrarySearch(query="钢珠"))["generation"] == first
    assert calls[-1] == ("baseline", "query")
    assert library.search(LibrarySearch(query="钢珠"), generation=second, testing=True)["usage"]["vector_backend"] == "qdrant"
    assert calls[-1] == ("second-model", "query")
    activate(library, second, "next-active")
    activate(library, first, "rollback")
    assert library.search(LibrarySearch(query="钢珠"))["generation"] == first
    assert calls[-1] == ("baseline", "query")
    assert vector_store._collection(library, first) != vector_store._collection(LibraryService("other", "private"), first)
    # Moving the same persisted owner/snapshot to another host keeps collection identity.
    other_path = LibraryService(library.owner, "private")
    other_path.root = library.root / "different-host-path"
    assert vector_store._collection(other_path, first) == vector_store._collection(library, first)


def test_database_failure_falls_back_without_repeating_embedding(indexed, monkeypatch):
    library, _, calls, _ = indexed
    before = len(calls)
    with monkeypatch.context() as patch:
        patch.setattr(vector_store, "_request", Mock(side_effect=httpx.ConnectError("offline")))
        result = library.search(LibrarySearch(query="钢珠", strategy="hybrid"))
        assert result["count"]
        assert result["usage"]["vector_backend"] == "sqlite"
        assert any("Qdrant" in w for w in result["warnings"])
        assert len(calls) == before + 1
    doc = library.documents()[0]
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="test", snippets=False),
                   expected_version=library.store.state()["revision"]), "revoke")
    assert library.search(LibrarySearch(query="钢珠"))["count"] == 0


def test_partial_copy_retries_without_model_calls(indexed, monkeypatch):
    library, generation, calls, _ = indexed
    vector_store.erase(library, {generation})
    original = vector_store._request
    def fail_upsert(method, path, *args, **kwargs):
        if path.endswith("/points?wait=true"):
            raise httpx.ReadTimeout("unknown write result")
        return original(method, path, *args, **kwargs)
    before = len(calls)
    with monkeypatch.context() as patch:
        patch.setattr(vector_store, "_request", fail_upsert)
        with pytest.raises(httpx.ReadTimeout):
            vector_store.sync(library, library.store.directory(generation))
        assert vector_store.status(library, generation)["state"] == "incomplete"
    vector_store.sync(library, library.store.directory(generation))
    assert vector_store.status(library, generation)["state"] == "ready"
    assert len(calls) == before


def test_erasure_requires_remote_cleanup_and_can_resume(indexed, monkeypatch):
    library, generation, _, _ = indexed
    doc = library.documents()[0]
    collection = vector_store._collection(library, generation)
    original = vector_store._request
    def fail_delete(method, *args, **kwargs):
        if method == "DELETE":
            raise httpx.ConnectError("offline")
        return original(method, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(vector_store, "_request", fail_delete)
        with pytest.raises(httpx.ConnectError):
            library.delete_document(doc["document_id"], library.store.state()["revision"], "delete")
    with library.db() as db:
        assert db.execute("SELECT state FROM library_deletions").fetchone()[0] == "pending"
    library.delete_document(doc["document_id"], library.store.state()["revision"], "delete")
    assert original("GET", "/collections/" + collection, missing_ok=True) is None
    assert library.documents() == []


def test_capabilities_preserve_graph_prompt_options(setup):
    from app.ndt.kb.graph_prompts import options
    result = enhancements.capabilities()
    assert result["graph_prompts"] == options()
    assert len(result["graph_prompts"]["profiles"]) == 7


def test_linux_embedding_registry_uses_persistent_override(tmp_path, monkeypatch):
    from app.ndt.kb.embedding_models import registry_path
    path = tmp_path / "persistent" / "embedding-models.sqlite3"
    monkeypatch.setenv("NDT_EMBEDDING_REGISTRY_PATH", str(path))
    assert registry_path() == path


def test_reused_policy_connection_observes_revocation_between_reads(setup):
    library, _, _ = setup
    generation = build(library, request(library, "# 第一节\n检测资料甲\n\n# 第二节\n检测资料乙"))
    activate(library, generation)
    _, entries = library.store.entries()
    sections = [e for e in entries if e.entry_type == "section"]
    assert len(sections) >= 2
    def changing_entries():
        yield sections[0]
        library.policy(sections[0].metadata["library"]["document_id"],
            PolicyPatch(permissions=Permissions(authorization_source="withdraw", snippets=False), expected_version=1), "withdraw")
        yield sections[1]
    allowed = library._allowed_ids(changing_entries(), "snippets")
    assert sections[0].index_id in allowed
    assert sections[1].index_id not in allowed
    assert library.search(LibrarySearch(query="检测"))["count"] == 0
