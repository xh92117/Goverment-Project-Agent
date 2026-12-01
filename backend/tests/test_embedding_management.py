"""Connection lifecycle, snapshot isolation, permissions and agent parameter regression."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest
from fastapi import HTTPException

from app.ndt.kb import embedding_models as models
from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import LibrarySearch, Permissions, PolicyPatch
from deerflow.config.knowledge_retrieval_config import KnowledgeEmbeddingConfig, KnowledgeRetrievalConfig
from deerflow.config.paths import Paths
from deerflow.knowledge import embeddings
from deerflow.knowledge.generations import GenerationConflict
from test_ndt_library import activate, build, request


@pytest.fixture
def setup(tmp_path, monkeypatch):
    config = KnowledgeRetrievalConfig(embedding=KnowledgeEmbeddingConfig(enabled=True, model="baseline", dimensions=2,
        base_url="https://example.test/v1", api_key="private-key", max_retries=0))
    monkeypatch.setattr(embeddings, "get_app_config", lambda: SimpleNamespace(knowledge_retrieval=config))
    monkeypatch.setattr(models, "registry_path", lambda: tmp_path / "models.sqlite3")
    paths = Paths(tmp_path / "runtime")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: paths)
    monkeypatch.setattr("app.ndt.kb.service.get_paths", lambda: paths)
    calls = []
    class Provider:
        def embed_documents(self, texts):
            calls.append((embeddings._embedding_config().model, "documents"))
            return [[1.0, 0.0] for _ in texts]
        def embed_query(self, text):
            calls.append((embeddings._embedding_config().model, "query"))
            return [1.0, 0.0]
    monkeypatch.setattr(embeddings, "_provider", lambda: Provider())
    return LibraryService("owner-a", "private"), config, calls


def update(revision=0, model="candidate", **kwargs):
    return models.EmbeddingUpdate(expected_revision=revision, model=model, base_url="https://example.test/v1", dimensions=2, **kwargs)


def test_save_is_masked_staged_and_conflict_checked(setup):
    _, config, _ = setup
    result = models.save(update())
    assert result["pending"]["key_configured"]
    assert "private-key" not in json.dumps(result)
    assert config.embedding.model == "baseline"
    assert "base_url" not in models.options()["pending"]
    with pytest.raises(GenerationConflict):
        models.save(update())
    with pytest.raises(ValueError, match="地址已变化"):
        models.save(update(1).model_copy(update={"base_url": "https://other.test/v1"}))


def test_old_build_identity_does_not_gain_a_null_profile(setup):
    library, _, _ = setup
    body = request(library)
    assert "embedding_profile" not in body.model_dump(mode="json")


def test_preview_rejects_activation_during_model_resolution(setup, monkeypatch):
    library, config, _ = setup
    body = request(library)
    def change_version(entries):
        with library.store.connect() as db:
            db.execute("UPDATE state SET revision=revision+1")
        return config.embedding
    monkeypatch.setattr(models, "config_for_entries", change_version)
    with pytest.raises(GenerationConflict, match="预览期间"):
        library.preview(body)


def test_test_receipt_prevents_replay_and_redacts_errors(setup, monkeypatch):
    _, _, calls = setup
    profile = models.save(update())["pending"]["id"]
    first = models.test_connection(profile, "same-request")
    assert first["state"] == "complete"
    assert models.test_connection(profile, "same-request") == first
    assert len(calls) == 1
    class Failed:
        def embed_documents(self, texts):
            raise RuntimeError("secret: private-key")
    monkeypatch.setattr(embeddings, "_provider", lambda: Failed())
    failed = models.test_connection(profile, "failed-request")
    assert failed["state"] == "failed_or_unknown"
    assert "private-key" not in json.dumps(failed)
    assert models.test_connection(profile, "failed-request") == failed


def test_models_follow_candidates_activation_and_rollback(setup, monkeypatch):
    # Exercise provider routing on misses; cache isolation is covered separately.
    monkeypatch.setenv("NDT_QUERY_EMBEDDING_CACHE", "0")
    library, config, calls = setup
    first_profile = models.save(update())["pending"]["id"]
    body = request(library, "# 检测\n超声检测证据", parameters={"semantic_index": True},
                   permissions={"authorization_source": "test", "external_embedding": True, "external_model": True})
    body.embedding_profile = first_profile
    first = build(library, body)
    activate(library, first)
    assert calls[-1] == ("candidate", "documents")
    assert models.vector_status(library)["documents"][0]["state"] == "complete"
    second_profile = models.save(update(1, "second"))["pending"]["id"]
    library.search(LibrarySearch(query="超声", strategy="hybrid"))
    assert calls[-1] == ("candidate", "query")
    body.embedding_profile = second_profile
    body.base_generation = first
    second = build(library, body, "second")
    library.search(LibrarySearch(query="超声", strategy="hybrid"))
    assert calls[-1] == ("candidate", "query")
    library.search(LibrarySearch(query="超声", strategy="hybrid"), generation=second, testing=True)
    assert calls[-1] == ("second", "query")
    activate(library, second, "second-active")
    library.search(LibrarySearch(query="超声", strategy="hybrid"))
    assert calls[-1] == ("second", "query")
    activate(library, first, "rollback")
    library.search(LibrarySearch(query="超声", strategy="hybrid"))
    assert calls[-1] == ("candidate", "query")
    assert config.embedding.model == "baseline"
    doc = library.documents()[0]
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="withdraw", external_embedding=False), expected_version=library.store.state()["revision"]), "withdraw")
    assert models.vector_status(library)["documents"][0]["state"] == "permission_required"


def test_admin_required_for_connection_management(setup):
    from app.gateway.routers.settings import embedding_settings, update_embedding_settings, test_embedding_settings, EmbeddingTestRequest
    user = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(system_role="user")))
    for func, args in [(embedding_settings, (user,)), (update_embedding_settings, (user, update())),
                       (test_embedding_settings, (user, EmbeddingTestRequest(profile="emb_" + "a"*32, request_id="test")))]:
        with pytest.raises(HTTPException) as error:
            anyio.run(func, *args)
        assert error.value.status_code == 403


def test_admin_http_management_roundtrip(setup):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.gateway.routers.settings import router
    app = FastAPI()
    @app.middleware("http")
    async def authenticated_admin(request, call_next):
        request.state.user = SimpleNamespace(system_role="admin")
        return await call_next(request)
    app.include_router(router)
    with TestClient(app) as client:
        initial = client.get("/api/settings/embedding")
        assert initial.status_code == 200
        saved = client.put("/api/settings/embedding", json=update().model_dump())
        assert saved.status_code == 200
        assert "private-key" not in saved.text
        profile = saved.json()["pending"]["id"]
        result = client.post("/api/settings/embedding/test", json={"profile": profile, "request_id": "http-test"})
        assert result.status_code == 200
        assert result.json()["state"] == "complete"
        assert client.put("/api/settings/embedding", json=update().model_dump()).status_code == 409
        assert client.put("/api/settings/embedding", json={}).status_code == 422


def test_project_agent_preserves_unset_and_explicit_overrides():
    from app.ndt.tools import NdtTools
    instance = object.__new__(NdtTools)
    instance.execute = AsyncMock(return_value={})
    tool = next(t for t in instance.knowledge_tools() if t.name == "search_private_knowledge")
    anyio.run(tool.coroutine, LibrarySearch(query="超声"))
    assert instance.execute.call_args.args[0]["search"] == {"query": "超声"}
    anyio.run(tool.coroutine, LibrarySearch(query="超声", similarity_threshold=0, max_model_calls=0))
    assert instance.execute.call_args.args[0]["search"] == {"query": "超声", "similarity_threshold": 0, "max_model_calls": 0}


def test_provider_cache_refreshes_credentials_without_reindexing(monkeypatch):
    import langchain_openai
    created = []
    class Provider:
        def __init__(self, **kwargs): created.append(kwargs["api_key"])
        def embed_query(self, text): return [1, 0]
        def embed_documents(self, texts): return [[1, 0]]
    monkeypatch.setattr(langchain_openai, "OpenAIEmbeddings", Provider)
    config = KnowledgeEmbeddingConfig(enabled=True, model="credential-test", api_key="first")
    with embeddings.using_config(config):
        first_signature = embeddings.configured_embedding_signature()
        embeddings._provider()
    with embeddings.using_config(config.model_copy(update={"api_key": "second"})):
        assert first_signature == embeddings.configured_embedding_signature()
        embeddings._provider()
    assert created == ["first", "second"]
