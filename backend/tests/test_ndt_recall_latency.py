"""Cache/account/budget isolation and fresh reads on the optimized recall path."""
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.ndt.kb import enhancements
from app.ndt.kb.library_schemas import LibrarySearch, Permissions, PolicyPatch
from deerflow.knowledge.generations import KnowledgeGenerations
from test_embedding_management import setup  # noqa: F401
from test_ndt_library import activate, build, request


@pytest.fixture(autouse=True)
def clean_cache(monkeypatch):
    enhancements._query_vectors.clear()
    monkeypatch.delenv("NDT_QUERY_EMBEDDING_CACHE", raising=False)
    yield
    enhancements._query_vectors.clear()


def query(library, text="检测", directory=Path("gen_test")):
    metrics = {"embedding_calls": 0, "embedding_cache_hit": False}
    value = enhancements._query_vector(library, directory, text, metrics)
    return value, metrics


def test_exact_reuse_and_all_cache_boundaries(setup):
    library, config, calls = setup
    first, cold = query(library)
    first[0] = 99
    reused, warm = query(library)
    assert reused == [1, 0] and cold["embedding_calls"] == 1
    assert warm == {"embedding_calls": 0, "embedding_cache_hit": True}
    for attribute, value in [("owner", "other"), ("scope", "public"), ("root", library.root / "other")]:
        old = getattr(library, attribute)
        setattr(library, attribute, value)
        assert query(library)[1]["embedding_calls"] == 1
        setattr(library, attribute, old)
    assert query(library, directory=Path("other_generation"))[1]["embedding_calls"] == 1
    assert query(library, "检测 ")[1]["embedding_calls"] == 1  # No query rewriting.
    for attribute, value in [("api_key", "rotated"), ("model", "other-model"), ("base_url", "https://other.test/v1")]:
        setattr(config.embedding, attribute, value)
        assert query(library)[1]["embedding_calls"] == 1
    assert len(calls) == 9
    assert all("检测" not in key and "rotated" not in key for key in enhancements._query_vectors)


def test_cache_expiry_capacity_and_disable(setup, monkeypatch):
    library, _, _ = setup
    clock = SimpleNamespace(monotonic=lambda: 1, perf_counter=lambda: 1)
    monkeypatch.setattr(enhancements, "time", clock)
    monkeypatch.setattr(enhancements, "_QUERY_CACHE_LIMIT", 2)
    query(library, "one")
    query(library, "two")
    assert query(library, "one")[1]["embedding_cache_hit"]
    query(library, "three")
    assert len(enhancements._query_vectors) == 2
    assert query(library, "two")[1]["embedding_calls"] == 1
    clock.monotonic = lambda: 302
    assert query(library, "two")[1]["embedding_calls"] == 1
    monkeypatch.setenv("NDT_QUERY_EMBEDDING_CACHE", "0")
    assert query(library, "two")[1]["embedding_calls"] == 1


@pytest.mark.parametrize("value", [[0, 0], [float("nan"), 1], [1, 0, 0], RuntimeError("provider failed")])
def test_invalid_or_failed_calls_are_never_cached(setup, monkeypatch, value):
    library, _, _ = setup
    method = Mock(side_effect=value) if isinstance(value, Exception) else Mock(return_value=value)
    monkeypatch.setattr(enhancements.embeddings, "_provider", lambda: SimpleNamespace(embed_query=method))
    for _ in range(2):
        metrics = {"embedding_calls": 0}
        with pytest.raises((ValueError, RuntimeError)):
            enhancements._query_vector(library, Path("gen_test"), "test", metrics)
        assert metrics["embedding_calls"] == 1
        assert not enhancements._query_vectors
    assert method.call_count == 2  # One attempt per explicit request, no internal retry.


def indexed(library):
    generation = build(library, request(library, "# 检测\n钢珠检测的候选直径为1.5和2毫米", parameters={"semantic_index": True},
        permissions={"authorization_source": "test", "external_embedding": True, "external_model": True}))
    activate(library, generation)
    return generation


def test_cached_results_keep_budget_and_live_permission_checks(setup):
    library, _, calls = setup
    indexed(library)
    search = LibrarySearch(query="钢珠", strategy="hybrid")
    cold = library.search(search, testing=True)
    warm = library.search(search, testing=True)
    assert cold["results"] == warm["results"] and warm["model_calls"] == 0
    assert warm["usage"]["embedding_cache_hit"]
    before = len(calls)
    no_budget = library.search(search.model_copy(update={"max_model_calls": 0}), testing=True)
    assert not no_budget["usage"]["embedding_cache_hit"] and no_budget["warnings"]
    doc = library.documents()[0]
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="test", external_embedding=False), expected_version=1), "revoke-vector")
    denied = library.search(search, testing=True)
    assert not denied["usage"]["embedding_cache_hit"] and denied["warnings"]
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="test", snippets=False), expected_version=2), "revoke-read")
    assert library.search(search, testing=True)["count"] == 0
    assert len(calls) == before


def test_cache_hit_does_not_expand_rerank_budget(setup, monkeypatch):
    library, config, _ = setup
    indexed(library)
    config.reranker_path = "test"
    monkeypatch.setattr(enhancements, "get_app_config", lambda: SimpleNamespace(knowledge_retrieval=config))
    reranker = Mock(side_effect=AssertionError("Budget must still exclude rerank"))
    monkeypatch.setattr(enhancements, "_reranker", reranker)
    search = LibrarySearch(query="钢珠", strategy="hybrid", rerank=True, max_model_calls=1)
    cold, warm = library.search(search, testing=True), library.search(search, testing=True)
    assert cold["results"] == warm["results"] and cold["warnings"] == warm["warnings"]
    assert warm["usage"]["embedding_cache_hit"]
    reranker.assert_not_called()


def test_readonly_catalog_sees_new_commits_without_initialization(tmp_path):
    store = KnowledgeGenerations(tmp_path)
    assert store.state() == {"active": None, "revision": 0}  # Empty library remains supported.
    with store.connect(readonly=True) as reader:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("UPDATE state SET revision=1")
        with store.connect() as writer:
            writer.execute("INSERT INTO policies VALUES ('doc', '{}')")
        assert reader.execute("SELECT policy FROM policies").fetchone()[0] == "{}"
        assert not reader.in_transaction


def test_parallel_verification_rehashes_even_with_unchanged_stat(setup, monkeypatch):
    from deerflow.knowledge import generations
    library, _, _ = setup
    generation = build(library, request(library, "\n\n".join(f"# 检测{i}\n钢珠检测资料{i}" for i in range(12))))
    _, entries = library.store.entries(generation)
    # Force the slow-filesystem branch without sleeps; test real worker reads.
    ticks = iter(range(100))
    monkeypatch.setattr(generations, "time", SimpleNamespace(perf_counter=lambda: next(ticks)))
    path = library.store.directory(generation) / next(e.file_path for e in entries if e.entry_type == "section")
    info = path.stat()
    original = path.read_bytes()
    path.write_bytes(b"X" + original[1:])
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    with pytest.raises(ValueError, match="integrity"):
        library.store.entries(generation)
    path.unlink()
    with pytest.raises(ValueError, match="integrity"):
        library.store.entries(generation)
