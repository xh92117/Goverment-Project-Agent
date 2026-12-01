"""Offline Wiki construction, source navigation and failure-boundary checks."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest
from test_ndt_library import activate, build, request
from test_ndt_library import library as library

from app.ndt.kb import wiki
from app.ndt.kb.chunk_edits import preview_adjustment
from app.ndt.kb.library_schemas import BuildRequest, BuildStart, ChunkAdjustment, LibraryReference, LibrarySearch, Permissions, PolicyPatch


@pytest.fixture
def wiki_model(monkeypatch):
    calls = []
    monkeypatch.setattr(wiki, "model_signature", lambda parameters: ("synthetic-wiki", "wiki-config"))

    def invoke(messages):
        calls.append(messages)
        blocks = json.loads(messages[-1].content)
        source = next(block for block in blocks if "超声法用于缺陷检测。" in block["text"])
        return SimpleNamespace(content=json.dumps({"pages": [{"title": "超声检测用途", "paragraphs": [{
            "text": "超声法可用于缺陷检测；使用结果前须核对校准条件。", "sources": [{
                "anchor": source["anchor"], "quote": "超声法用于缺陷检测。仅当校准通过时才可采用检测结果。"}]}],
            "links": ["校准条件"]}, {"title": "校准条件", "paragraphs": [{"text": "采用检测结果需要先通过校准。",
            "sources": [{"anchor": source["anchor"], "quote": "仅当校准通过时才可采用检测结果。"}]}], "links": ["超声检测用途"]}]}, ensure_ascii=False), usage_metadata={"total_tokens": 50})

    monkeypatch.setattr(wiki, "create_chat_model", lambda *args, **kwargs: SimpleNamespace(invoke=invoke))
    return calls


def wiki_request(library, **overrides):
    return request(library, "# 技术参考\n\n" + "背景材料。" * 300 + "\n\n超声法用于缺陷检测。仅当校准通过时才可采用检测结果。", method="llm_wiki", **overrides)


def test_wiki_build_search_links_and_original_read(library, wiki_model):
    body = wiki_request(library)
    preview = library.preview(body)
    assert not wiki_model and preview["files"][0]["wiki_prompt_signature"] == wiki.PROMPT_SIGNATURE
    generation = build(library, body)
    assert not library.store.state()["active"]
    assert len(wiki_model) == 1
    activate(library, generation)
    hits = library.search(LibrarySearch(query="超声检测用途", strategy="wiki"), purpose="external_model")["results"]
    hit = next(hit for hit in hits if "超声检测用途" in hit["content"])
    assert hit["kind"] == "llm_wiki_summary" and hit["route"] == "wiki:page"
    assert hit["wiki"]["sources"] and hit["wiki"]["links"]
    assert "wiki" not in hit["location"]
    page = library.read(LibraryReference.model_validate(hit["reference"]), purpose="external_model")
    source_ref = LibraryReference.model_validate(page["wiki"]["sources"][0]["reference"])
    source = library.read(source_ref, purpose="external_model")
    assert source["content"] == "超声法用于缺陷检测。仅当校准通过时才可采用检测结果。"
    assert source["kind"] == "source_evidence" and source_ref.context_start is not None
    linked = library.read(LibraryReference.model_validate(hit["wiki"]["links"][0]["reference"]), purpose="external_model")
    assert linked["kind"] == "llm_wiki_summary"
    build(library, body, "reuse")
    assert len(wiki_model) == 1
    library.policy(source_ref.document_id, PolicyPatch(permissions=Permissions(authorization_source="revoked", external_model=False), expected_version=library.store.state()["revision"]), "revoke-wiki")
    with pytest.raises(PermissionError):
        library.read(source_ref, purpose="external_model")
    assert library.search(LibrarySearch(query="超声", strategy="wiki"), purpose="external_model")["count"] == 0


def test_wiki_links_resolve_other_documents_in_same_snapshot(library, wiki_model):
    first = wiki_request(library)
    # Two independent documents can share a topic; each retains its own sources.
    upload = library.upload("second.md", "# 第二份参考\n超声法用于缺陷检测。仅当校准通过时才可采用检测结果。".encode(), "test")
    second = first.files[0].model_copy(deep=True, update={"upload_id": upload["upload_id"], "title": "第二份参考"})
    generation = build(library, BuildRequest(files=[first.files[0], second]))
    activate(library, generation)
    hit = library.search(LibrarySearch(query="超声检测用途", strategy="wiki"), purpose="external_model")["results"][0]
    assert any(item["reference"]["document_id"] != hit["reference"]["document_id"] for item in hit["wiki"]["links"])


@pytest.mark.parametrize("link,targets,expected", [
    ("两阶段检测流程", [("两阶段检测流程与钢珠参数固化", "a", True)], ["两阶段检测流程与钢珠参数固化"]),
    ("两阶段检测流程", [("两阶段检测流程", "a", True), ("两阶段检测流程与钢珠参数固化", "a", True)], ["两阶段检测流程"]),
    ("两阶段检测流程", [("两阶段检测流程与标定", "a", True), ("两阶段检测流程与现场", "a", True)], []),
    ("两阶段检测流程", [("两阶段检测流程与钢珠参数固化", "b", True)], []),
    ("两阶段检测流程", [("两阶段检测流程与钢珠参数固化", "a", False)], []),
    ("两阶段", [("两阶段检测流程与钢珠参数固化", "a", True)], []),
    ("ABC 标定", [("abc标定", "a", True)], ["abc标定"]),
])
def test_wiki_related_titles_resolve_only_exact_or_unique_local_prefixes(link, targets, expected):
    def entry(index, title, document, allowed=True):
        return SimpleNamespace(entry_type="section", index_id=index, source_anchor=index, metadata={
            "block": {"title": title, "wiki": {"sources": [], "links": [link] if index == "start" else []}},
            "library": {"document_id": document, "allowed": allowed}})

    start = entry("start", "起始主题", "a")
    entries = [start, *(entry(str(index), title, doc, allowed) for index, (title, doc, allowed) in enumerate(targets))]
    granted = []
    service = SimpleNamespace(_allowed=lambda doc, purpose: doc["allowed"], grant=granted.append,
        _reference=lambda generation, target: SimpleNamespace(model_dump=lambda: {"anchor": target.index_id}))
    result = wiki.navigation(service, SimpleNamespace(document_id="a", generation="snapshot"), start, entries,
        "display", grant=True, visible_text="")
    assert [item["title"] for item in result["links"]] == expected
    assert result["unresolved_links"] == ([] if expected else [link])
    assert len(granted) == len(expected)


def test_wiki_unknown_call_is_not_repeated(library, wiki_model, monkeypatch):
    calls = []

    def fail(*args):
        calls.append(True)
        raise TimeoutError()

    monkeypatch.setattr(wiki, "create_chat_model", lambda *args, **kwargs: SimpleNamespace(invoke=fail))
    body = wiki_request(library)
    for key in ("first", "second"):
        preview = library.preview(body)
        job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), key)
        library.run(job["id"])
        assert library.job(job["id"])["state"] == "failed"
    assert len(calls) == 1 and library.store.state()["active"] is None


def test_wiki_build_allows_progress_and_active_reads_while_pinning_sources(library, wiki_model, monkeypatch):
    from deerflow.knowledge.generations import GenerationConflict

    first = build(library, request(library))
    activate(library, first)
    doc = library.documents()[0]
    body = wiki_request(library, independent=True)
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "live-progress")
    model = wiki.create_chat_model()
    entered, release = Event(), Event()

    def invoke(messages):
        entered.set()
        assert release.wait(10)
        return model.invoke(messages)

    monkeypatch.setattr(wiki, "create_chat_model", lambda *args, **kwargs: SimpleNamespace(invoke=invoke))
    repeated_entered = Event()

    def repeat():
        repeated_entered.set()
        library.run(job["id"])

    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = pool.submit(library.run, job["id"])
        try:
            assert entered.wait(5)
            repeated = pool.submit(repeat)
            assert repeated_entered.wait(3)
            catalog = pool.submit(library.catalog).result(timeout=3)
            assert not repeated.done()
            assert catalog["active"] == first
            assert next(item for item in catalog["jobs"] if item["id"] == job["id"])["state"] == "extracting"
            evidence = pool.submit(library.search, LibrarySearch(query="检测")).result(timeout=3)
            assert evidence["count"] > 0
            with pytest.raises(GenerationConflict, match="读取或解析"):
                library.delete_document(doc["document_id"], 1, "erase-during-build")
        finally:
            release.set()
        pending.result(timeout=5)
        repeated.result(timeout=5)
    assert library.job(job["id"])["state"] == "testable"
    assert library.store.state()["active"] == first
    assert len(wiki_model) == 1


def test_wiki_rejects_unbound_sources_and_requires_model_permission(library, wiki_model):
    group = [{"anchor": "a", "text": "原文不含推测结论。"}]
    value = {"pages": [{"title": "主题", "paragraphs": [{"text": "推测结论", "sources": [{"anchor": "a", "quote": "检测合格"}]}]}]}
    with pytest.raises(ValueError, match="连续原文"):
        wiki.verified_pages(value, group, [{**group[0], "content_sha256": "a" * 64}])
    body = wiki_request(library)
    body.files[0].permissions.external_model = False
    with pytest.raises(PermissionError):
        library.preview(body)


def test_wiki_preserves_bounded_page_overflow_without_dropping_sources():
    group = [{"anchor": "a", "text": "校准通过后才能采用检测结果。"}]
    blocks = [{**group[0], "content_sha256": "a" * 64}]
    page = {"title": "校准条件", "paragraphs": [{"text": "采用检测结果需要校准通过。",
        "sources": [{"anchor": "a", "quote": group[0]["text"]}]}]}
    pages = wiki.verified_pages({"pages": [page] * 7}, group, blocks)
    assert len(pages) == 7 and all(item["wiki"]["sources"] for item in pages)
    with pytest.raises(ValueError):
        wiki.verified_pages({"pages": [page] * 13}, group, blocks)


def test_wiki_retains_nine_distinct_citations_for_a_combined_statement():
    quotes = [f"第{index}项条件已明确。" for index in range(9)]
    group = [{"anchor": "a", "text": "".join(quotes)}]
    value = {"pages": [{"title": "条件汇总", "paragraphs": [{"text": "以下九项条件分别有原文依据。",
        "sources": [{"anchor": "a", "quote": quote} for quote in quotes]}]}]}
    page = wiki.verified_pages(value, group, [{**group[0], "content_sha256": "a" * 64}])[0]
    assert len(page["wiki"]["sources"]) == 9
    assert [group[0]["text"][item["context_start"]:item["context_end"]] for item in page["wiki"]["sources"]] == quotes


def test_wiki_recovers_only_terminal_delimiters_and_binds_exact_original():
    original = "校准通过后才能采用检测结果；下一项检查独立记录。"
    group = [{"anchor": "a", "text": original}]
    blocks = [{**group[0], "content_sha256": "a" * 64}]
    citation = {"anchor": "a", "quote": "校准通过后才能采用检测结果。"}
    value = {"pages": [{"title": "条件", "paragraphs": [{"text": "采用检测结果需要校准通过。", "sources": [citation]}]}]}
    page = wiki.verified_pages(value, group, blocks)[0]
    source = page["wiki"]["sources"][0]
    assert original[source["context_start"]:source["context_end"]] == "校准通过后才能采用检测结果；"
    assert page["wiki"]["terminal_punctuation_adjustments"] == 1
    for invalid in ["校准未通过后才能采用检测结果。", "校准通过后才可采用检测结果。"]:
        citation["quote"] = invalid
        with pytest.raises(ValueError, match="连续原文"):
            wiki.verified_pages(value, group, blocks)
    citation["quote"] = "校准通过后才能采用检测结果。"
    ambiguous = [{"anchor": "a", "text": "校准通过后才能采用检测结果；校准通过后才能采用检测结果;"}]
    with pytest.raises(ValueError, match="连续原文"):
        wiki.verified_pages(value, ambiguous, [{**ambiguous[0], "content_sha256": "a" * 64}])


def test_wiki_pages_cannot_be_manually_changed_into_source_evidence(library, wiki_model):
    generation = build(library, wiki_request(library))
    doc = library.documents(generation)[0]
    body = ChunkAdjustment(generation=generation, revision=doc["revision"], expected_version=0,
        chunks=[{"title": "伪造原文", "text": "不应保存"}])
    with pytest.raises(ValueError, match="重新导入"):
        preview_adjustment(library, doc["document_id"], body)


def test_wiki_access_sop_is_bound_to_runtime_and_roles():
    from app.ndt.kb.access_sop import ACCESS_POLICY, access_sop
    from app.ndt.roles import COMMON_POLICY
    assert ACCESS_POLICY in COMMON_POLICY
    assert set(access_sop(["chunks", "graph", "llm_wiki"])) == {"rag", "graph", "wiki"}


def test_wiki_runtime_never_disguises_legacy_results_as_pages(library, monkeypatch):
    from app.ndt.kb import runtime
    activate(library, build(library, request(library)))
    monkeypatch.setattr(runtime, "LibraryService", lambda *args: library)
    def unexpected(*args):
        raise AssertionError("Wiki page search must not return legacy materials")
    monkeypatch.setattr(runtime, "search_standards", unexpected)
    monkeypatch.setattr(runtime, "_legacy_materials", unexpected)
    result = runtime.search(library.owner, library.scope, LibrarySearch(query="检测", strategy="wiki"))
    assert result["count"] == 0 and result["access_sop"] == {}


def test_wiki_source_update_builds_new_page_revision_without_activating_it(library, wiki_model):
    first = build(library, wiki_request(library))
    activate(library, first)
    original = library.search(LibrarySearch(query="超声检测用途", strategy="wiki"))["results"][0]
    body = request(library, "# 修订资料\n超声法用于缺陷检测。仅当校准通过时才可采用检测结果。\n修订说明。", method="llm_wiki")
    body.files[0].document_id = original["reference"]["document_id"]
    body.base_generation = first
    second = build(library, body, "revised-wiki")
    assert library.store.state()["active"] == first and len(wiki_model) == 2
    assert library.search(LibrarySearch(query="超声检测用途", strategy="wiki"))["results"][0]["reference"] == original["reference"]
    activate(library, second, "activate-revision")
    revised = library.search(LibrarySearch(query="超声检测用途", strategy="wiki"))["results"][0]
    assert revised["reference"]["revision"] != original["reference"]["revision"]
    assert revised["wiki"]["sources"][0]["reference"]["source_sha256"] == revised["reference"]["source_sha256"]


def test_wiki_erasure_removes_pages_originals_and_model_receipts(library, wiki_model):
    generation = build(library, wiki_request(library))
    activate(library, generation)
    doc = library.documents()[0]
    result = library.delete_document(doc["document_id"], library.store.state()["revision"], "erase-wiki")
    assert result["document_id"] == doc["document_id"]
    with library.db() as db:
        assert db.execute("SELECT count(*) FROM library_model_receipts WHERE key LIKE 'wiki:%'").fetchone()[0] == 0
    assert not (library.store.directory(generation) / "derived" / doc["document_id"]).exists()
    assert not (library.root / "originals" / doc["source_sha256"]).exists()


def test_wiki_http_build_and_fixed_scope_agent_source_navigation(library, wiki_model, monkeypatch):
    import asyncio

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.gateway.routers import ndt_library
    from app.ndt.kb.runtime import standalone_tools
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    monkeypatch.setattr(ndt_library, "get_effective_user_id", lambda: library.owner)
    body = wiki_request(library)
    app = FastAPI()
    app.include_router(ndt_library.router)
    with TestClient(app) as client:
        preview = client.post("/api/ndt/library/private/preview", json=body.model_dump(mode="json"))
        assert preview.status_code == 200, preview.text
        job = client.post("/api/ndt/library/private/builds", json={"preview_id": preview.json()["preview_id"],
            "request": body.model_dump(mode="json")}, headers={"Idempotency-Key": "http-wiki"})
        assert job.status_code == 200, job.text
        result = client.get("/api/ndt/library/private/jobs/" + job.json()["id"]).json()
        assert result["state"] == "testable" and result["result"]["usage"]["wiki_pages"] == 2
        activate(library, result["result"]["generation"])
    token = set_current_user(SimpleNamespace(id=library.owner, system_role="user"))
    try:
        tools = {tool.name: tool for tool in standalone_tools("wiki-http")}
        result = asyncio.run(tools["search_private_knowledge"].ainvoke({"search_request": {"query": "超声检测用途", "strategy": "wiki"}}))
        assert "wiki" in result["access_sop"]
        page = asyncio.run(tools["read_private_evidence"].ainvoke({"reference": result["results"][0]["reference"]}))
        ref = page["wiki"]["sources"][0]["reference"]
        original = asyncio.run(tools["read_private_evidence"].ainvoke({"reference": ref}))
        assert "仅当校准通过时" in original["content"] and original["kind"] == "source_evidence"
        with pytest.raises(PermissionError):
            asyncio.run(tools["read_public_evidence"].ainvoke({"reference": ref}))
    finally:
        reset_current_user(token)
