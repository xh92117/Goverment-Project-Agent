"""Cold transport preparation, timing, and agent retrieval fast-path contracts."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import anyio
import httpx
import pytest

from app.ndt.kb import embedding_models, enhancements, runtime
from app.ndt.kb.library_schemas import LibrarySearch, Permissions, PolicyPatch
from deerflow.config.knowledge_retrieval_config import KnowledgeEmbeddingConfig
from deerflow.knowledge import embeddings
from test_embedding_management import setup  # noqa: F401
from test_ndt_library import activate, build, request


@pytest.mark.parametrize("http2", [True, False])
def test_head_warmup_has_no_credentials_no_redirect_and_same_client(monkeypatch, http2):
    monkeypatch.setenv("NDT_EMBEDDING_HTTP2", "1" if http2 else "0")
    import langchain_openai  # noqa: F401 -- define SDK subclasses before replacing the factory
    import openai
    requests, clients = [], []
    clock = [0]
    monkeypatch.setattr(embeddings, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(embeddings, "_transport_activity", {})
    def handle(req):
        requests.append(req)
        if req.method == "HEAD":
            assert req.extensions["timeout"]["connect"] == (15 if len(requests) == 1 else 5)
            assert req.extensions["timeout"]["read"] == (5 if len(requests) == 1 else 2)
            return httpx.Response(307, headers={"location": "https://must-not-follow.test"})
        return httpx.Response(200, json={"data": [{"embedding": [1, 0], "index": 0, "object": "embedding"}], "model": "test", "usage": {"prompt_tokens": 1, "total_tokens": 1}})
    def client_factory(**kwargs):
        assert kwargs["limits"].keepalive_expiry == 20
        assert kwargs["http2"] is http2
        client = httpx.Client(transport=httpx.MockTransport(handle), **kwargs)
        clients.append(client)
        return client
    monkeypatch.setattr(openai, "DefaultHttpxClient", client_factory)
    monkeypatch.setattr(embeddings, "_provider_cache", {})
    monkeypatch.setattr(embeddings, "_transport_clients", {})
    config = KnowledgeEmbeddingConfig(enabled=True, model="test", base_url="https://same.test/v1",
        api_key="secret", dimensions=2, max_retries=0, check_embedding_ctx_length=False)
    with embeddings.using_config(config):
        signature = embeddings.configured_embedding_signature()
        assert embeddings.warm_connection()
        provider = embeddings._provider()
        clock[0] = 100
        assert provider.embed_query("new question") == [1, 0]
        assert list(embeddings._transport_activity.values()) == [("https://same.test/v1", 100)]
        clock[0] = 110
        embeddings.maintain_warm_connections()
        assert list(embeddings._transport_activity.values()) == [("https://same.test/v1", 100)]
        assert provider.http_client is clients[0]
        assert embeddings.configured_embedding_signature() == signature
    assert [r.method for r in requests] == ["HEAD", "POST", "HEAD"]
    assert "authorization" not in requests[0].headers and not requests[0].content
    assert "authorization" not in requests[2].headers and not requests[2].content
    assert requests[1].headers["authorization"] == "Bearer secret"
    assert requests[1].url.host == requests[0].url.host == "same.test"
    embeddings.close_transport_clients()
    assert clients[0].is_closed and not embeddings._provider_cache and not embeddings._transport_activity


def test_failed_provider_construction_closes_owned_transport(monkeypatch):
    import langchain_openai, openai
    client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(500)))
    monkeypatch.setattr(openai, "DefaultHttpxClient", lambda **kwargs: client)
    monkeypatch.setattr(langchain_openai, "OpenAIEmbeddings", Mock(side_effect=ValueError("invalid provider")))
    monkeypatch.setattr(embeddings, "_provider_cache", {})
    monkeypatch.setattr(embeddings, "_transport_clients", {})
    with embeddings.using_config(KnowledgeEmbeddingConfig(enabled=True)):
        with pytest.raises(ValueError): embeddings._provider()
    assert client.is_closed and not embeddings._provider_cache and not embeddings._transport_clients


def test_startup_only_warms_active_permitted_model_without_embedding(setup, monkeypatch):
    library, _, calls = setup
    monkeypatch.setattr("deerflow.config.paths.get_paths", __import__('app.ndt.kb.library', fromlist=['get_paths']).get_paths)
    warm = Mock(return_value=True)
    monkeypatch.setattr(embeddings, "warm_connection", warm)
    generation = build(library, request(library, parameters={"semantic_index": True},
        permissions={"authorization_source": "test", "external_embedding": True, "external_model": True}))
    assert embedding_models.warm_active_connections()["attempted"] == 0
    activate(library, generation)
    before = len(calls)
    assert embedding_models.warm_active_connections() == {"attempted": 1, "connected": 1, "failed": 0}
    assert len(calls) == before
    warm.assert_called_once()
    doc = library.documents()[0]
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="test", external_embedding=False), expected_version=1), "deny-warm")
    assert embedding_models.warm_active_connections()["attempted"] == 0
    monkeypatch.setenv("NDT_EMBEDDING_WARMUP", "0")
    assert embedding_models.warm_active_connections()["attempted"] == 0


def test_warmup_failure_does_not_block_lifespan_and_always_closes(monkeypatch):
    from app.gateway.app import _knowledge_connections
    monkeypatch.setattr(embedding_models, "warm_active_connections", Mock(side_effect=OSError("not logged")))
    close = Mock()
    monkeypatch.setattr(embeddings, "close_transport_clients", close)
    async def run():
        async with _knowledge_connections():
            pass
    anyio.run(run)
    close.assert_called_once()


def test_timings_separate_initialization_from_query_and_failed_init_not_billed(setup, monkeypatch):
    library, _, _ = setup
    from pathlib import Path
    monkeypatch.setenv("NDT_QUERY_EMBEDDING_CACHE", "0")
    ticks = iter([0, 0, 2, 2, 5])  # monotonic cache clock, init, then API
    monkeypatch.setattr(enhancements, "time", SimpleNamespace(monotonic=lambda: next(ticks), perf_counter=lambda: next(ticks)))
    metrics = {"embedding_calls": 0}
    enhancements._query_vector(library, Path("generation"), "test", metrics)
    assert metrics["embedding_calls"] == 1 and metrics["embedding_init_ms"] == 2000 and metrics["embedding_api_ms"] == 3000
    assert metrics["embedding_transport_observed"] is False  # Fixture provider has no HTTP transport.
    monkeypatch.setattr(enhancements, "time", SimpleNamespace(monotonic=lambda: 0, perf_counter=lambda: 0))
    monkeypatch.setattr(embeddings, "_provider", Mock(side_effect=ValueError("invalid configuration")))
    metrics = {"embedding_calls": 0}
    with pytest.raises(ValueError): enhancements._query_vector(library, Path("generation"), "test", metrics)
    assert metrics["embedding_calls"] == 0


@pytest.mark.parametrize("new_count", [5, 3, 0])
def test_generic_recall_excludes_standards_and_fills_top_k_with_materials(monkeypatch, new_count):
    new = [{"id": f"new-{i}"} for i in range(new_count)]
    material = [{"id": f"material-{i}"} for i in range(5)]
    search = Mock(return_value={"results": deepcopy(new), "limit": 5, "count": new_count, "generation": "active", "elapsed_ms": 2, "usage": {}})
    monkeypatch.setattr(runtime, "LibraryService", lambda *args: SimpleNamespace(search=search))
    standards = Mock(side_effect=AssertionError("通用检索不应查询标准"))
    materials = Mock(return_value=material)
    monkeypatch.setattr(runtime, "search_standards", standards)
    monkeypatch.setattr(runtime, "_legacy_materials", materials)
    result = runtime.search("owner", "private", LibrarySearch(query="test", max_model_calls=0))
    assert result["results"] == (new + material)[:5]
    assert materials.called == (new_count < 5)
    assert search.call_count == 1 and search.call_args.args[0].max_model_calls == 0
    assert search.call_args.kwargs["purpose"] == "external_model"
    assert search.call_args.kwargs["exclude_standards"] is True
