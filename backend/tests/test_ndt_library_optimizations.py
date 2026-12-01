"""Offline scale, concurrency and provider-recovery regressions."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import io
import json
import sqlite3
from threading import Event
from unittest.mock import Mock
import zipfile

import httpx
import pytest

from app.ndt.kb.enhancements import _vector_rows
from app.ndt.kb.library_schemas import BuildStart, LibrarySearch, Permissions, PolicyPatch
from app.ndt.kb.library_schemas import TestSet as CaseSet
from deerflow.knowledge import extractors
from deerflow.knowledge.generations import GenerationConflict
from test_ndt_library import activate, build, library, request  # noqa: F401
from test_ndt_library_enhancements import embeddings  # noqa: F401
from test_ndt_library_mineru import selection
from test_ndt_stage4 import gateway  # noqa: F401
from test_ndt_stage7 import ndt  # noqa: F401


@pytest.mark.parametrize("project_bound", [False, True])
def test_knowledge_tool_binds_only_omitted_owner_and_keeps_access_checks(ndt, library, project_bound):
    import asyncio
    from pydantic import ValidationError
    from app.ndt.kb.runtime import standalone_tools
    from app.ndt.kb.schemas import EvidenceRead
    generation = build(library, request(library))
    activate(library, generation)
    original = library.search(LibrarySearch(query="检测"))["results"][0]["reference"]
    omitted = {key: value for key, value in original.items() if key != "owner"}
    # The public API/persisted reference contract remains strict.
    with pytest.raises(ValidationError):
        EvidenceRead(reference=omitted)
    tools = {tool.name: tool for tool in (ndt.knowledge_tools() if project_bound else standalone_tools("owner-binding"))}
    def read(reference):
        return asyncio.run(tools["read_private_evidence"].ainvoke({"reference": reference}))
    result = read(omitted)
    if project_bound:
        assert result["state"] == "succeeded", result
        result = result["data"]
    assert result["reference"] == original
    assert result["content"]
    for invalid in ({**omitted, "owner": "other-account"}, {**omitted, "scope": "public"},
                    {**omitted, "content_sha256": "f" * 64}):
        if project_bound:
            assert read(invalid)["state"] == "failed"
        else:
            with pytest.raises((PermissionError, KeyError, ValueError)):
                read(invalid)
    library.policy(original["document_id"], PolicyPatch(permissions=Permissions(
        authorization_source="revoked", external_model=False), expected_version=1), "revoke-tool-binding")
    if project_bound:
        assert read(omitted)["state"] == "failed"
    else:
        with pytest.raises(PermissionError):
            read(omitted)


@pytest.mark.parametrize("project_bound", [False, True])
def test_merged_reference_is_rejected_with_actionable_feedback_without_granting_it(ndt, library, project_bound):  # noqa: F811
    import asyncio

    from app.ndt.kb.library import UnretrievedReference
    from app.ndt.kb.library_schemas import LibraryReference
    from app.ndt.kb.runtime import standalone_tools

    activate(library, build(library, request(library)))
    original = LibraryReference.model_validate(library.search(LibrarySearch(query="检测"))["results"][0]["reference"])
    content = library.read(original, purpose="external_model")["content"]
    midpoint = len(content) // 2
    first = original.model_copy(update={"context_start": 0, "context_end": midpoint})
    second = original.model_copy(update={"context_start": midpoint, "context_end": len(content)})
    for reference in (first, second):
        library.grant(reference)
    merged = first.model_copy(update={"context_end": len(content)})
    tools = {tool.name: tool for tool in (ndt.knowledge_tools() if project_bound else standalone_tools("span-feedback"))}

    def read(reference):
        return asyncio.run(tools["read_private_evidence"].ainvoke({"reference": reference.model_dump()}))

    if project_bound:
        denied = read(merged)
        assert denied["state"] == "failed" and denied["error_code"] == "permission_denied"
        assert denied["data"]["reason"] == "reference_not_retrieved"
        assert set(denied["data"]) == {"reason", "effect_status", "message"}
        assert denied["data"]["effect_status"] == "not_started"
        assert "逐条读取" in denied["data"]["message"]
    else:
        with pytest.raises(UnretrievedReference, match="不得合并"):
            read(merged)
    with pytest.raises(UnretrievedReference):
        library.read(merged, purpose="external_model")
    actual = []
    for reference in (first, second):
        result = read(reference)
        if project_bound:
            assert result["state"] == "succeeded"
            result = result["data"]
        actual.append(result["content"])
    assert "".join(actual) == content
    library.policy(original.document_id, PolicyPatch(permissions=Permissions(
        authorization_source="revoked", external_model=False), expected_version=1), "revoke-span-feedback")
    if project_bound:
        denied = read(first)
        assert denied["error_code"] == "permission_denied" and denied["data"] is None
    else:
        with pytest.raises(PermissionError) as error:
            read(first)
        assert not isinstance(error.value, UnretrievedReference)


def test_batch_reads_preserve_evidence_and_verify_entire_snapshot_each_pass(library, monkeypatch):
    from app.ndt.kb.library_schemas import LibraryReference
    generation = build(library, request(library, "\n\n".join(f"# {i} 检测\n合成资料{i}" for i in range(1, 12))))
    activate(library, generation)
    hits = library.search(LibrarySearch(query="检测", limit=5))["results"]
    refs = [LibraryReference.model_validate(hit["reference"]) for hit in hits]
    expected = [library.read(ref, purpose="external_model") for ref in refs]
    verify = Mock(wraps=library.store.verify)
    monkeypatch.setattr(library.store, "verify", verify)
    assert library.read_many(refs, purpose="external_model") == expected
    verify.assert_called_once_with(generation)
    assert library.read_many(refs, purpose="external_model") == expected
    assert verify.call_count == 2
    _, entries = library.store.entries(generation)
    other = next(entry for entry in entries if entry.entry_type == "section" and library._reference(generation, entry) not in refs)
    (library.store.directory(generation) / other.file_path).write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        library.read_many(refs, purpose="external_model")


def test_model_evidence_omits_only_build_bookkeeping(library):
    from app.ndt.kb.library_schemas import LibraryReference
    generation = build(library, request(library))
    activate(library, generation)
    ref = LibraryReference.model_validate(library.search(LibrarySearch(query="检测"))["results"][0]["reference"])
    display = library.read(ref, purpose="display")
    model = library.read(ref, purpose="external_model")
    assert "block_hashes" in display["metadata"] and "block_hashes" not in model["metadata"]
    for key in ("content", "reference", "current_status", "warnings", "location"):
        assert model[key] == display[key]
    for key in ("title", "edition", "document_type", "standard", "source_sha256", "revision", "permissions", "contract"):
        assert model["metadata"][key] == display["metadata"][key]
    bookkeeping = {"block_hashes", "parameters_hash", "graph_signature", "semantic_signature",
                   "reused_blocks", "visual_metrics", "recommendation", "graph_prompt",
                   "dependencies", "parameters", "parse_revision", "parser", "method_version", "change"}
    snippet = library.read(ref, purpose="snippets")
    assert model["metadata"] == {key: value for key, value in snippet["metadata"].items() if key not in bookkeeping}
    public = library.search(LibrarySearch(query="检测"))["results"]
    external = library.search(LibrarySearch(query="检测"), purpose="external_model")["results"]
    assert len(public) == len(external)
    for original, compact in zip(public, external, strict=True):
        assert compact == {**original, "metadata": {key: value for key, value in original["metadata"].items() if key not in bookkeeping}}


def test_batch_reads_recheck_grants_scope_and_live_policy(library, monkeypatch):
    from app.ndt.kb.library_schemas import LibraryReference
    generation = build(library, request(library))
    activate(library, generation)
    ref = LibraryReference.model_validate(library.search(LibrarySearch(query="检测"))["results"][0]["reference"])
    with pytest.raises(PermissionError):
        library.read_many([ref, ref.model_copy(update={"owner": "other"})])
    read = library._read_entry
    def revoke_after_read(*args, **kwargs):
        result = read(*args, **kwargs)
        library.policy(ref.document_id, PolicyPatch(permissions=Permissions(authorization_source="test", external_model=False), expected_version=1), "revoke-batch")
        return result
    monkeypatch.setattr(library, "_read_entry", revoke_after_read)
    with pytest.raises(PermissionError):
        library.read_many([ref, ref], purpose="external_model")


def test_knowledge_handoff_carries_original_not_worker_summary_and_rechecks_access(ndt, library):
    from app.ndt.kb.runtime import knowledge_handoff
    generation = build(library, request(library, "# S108 评分\n可采用加权评分或分级优先规则；权重待补充。"))
    activate(library, generation)
    ref = library.search(LibrarySearch(query="评分"))["results"][0]["reference"]
    call = {"id": "read-1", "name": "read_private_evidence", "args": {"reference": {k: v for k, v in ref.items() if k != "owner"}}}
    messages = [{"content": "资料完全没有评分规则。", "tool_calls": [call, {**call, "id": "failed"}]}]
    results = [{"tool_call_id": "read-1", "succeeded": True}, {"tool_call_id": "failed", "succeeded": False}]
    pack = knowledge_handoff(library.owner, messages, results)
    assert pack["status"] == "available" and len(pack["sources"]) == 1
    assert pack["sources"][0]["reference"] == ref
    assert "加权评分" in pack["sources"][0]["content"]
    assert "完全没有" not in json.dumps(pack, ensure_ascii=False)
    assert knowledge_handoff(library.owner, messages, []) is None
    with pytest.raises(PermissionError):
        knowledge_handoff("other-account", messages, results)
    library.policy(ref["document_id"], PolicyPatch(permissions=Permissions(
        authorization_source="revoked", external_model=False), expected_version=1), "revoke-handoff")
    with pytest.raises(PermissionError):
        knowledge_handoff(library.owner, messages, results)


def test_knowledge_handoff_is_bounded_without_silent_source_truncation(ndt, library, monkeypatch):
    from app.ndt.kb.runtime import knowledge_handoff
    generation = build(library, request(library, "\n\n".join(f"# {i} 检测\n合成资料{i}" for i in range(1, 19))))
    activate(library, generation)
    refs = [h["reference"] for h in library.search(LibrarySearch(query="检测", limit=20))["results"]]
    messages = [{"tool_calls": [{"id": str(i), "name": "ndt_action", "args": {"action": {
        "operation": "read_private_evidence", "reference": ref}}} for i, ref in enumerate(refs)]}]
    results = [{"tool_call_id": str(i), "succeeded": True} for i in range(len(refs))]
    reader = Mock()
    monkeypatch.setattr("app.ndt.kb.retrieval.read_evidence_batch", reader)
    pack = knowledge_handoff(library.owner, messages, results)
    assert pack["reason"] == "source_count_limit" and "sources" not in pack
    reader.assert_not_called()
    reader.return_value = [{"content": "a" * 64001}]
    pack = knowledge_handoff(library.owner, messages, results[:1])
    assert pack["reason"] == "source_size_limit" and "sources" not in pack


def test_delegate_hands_off_sources_and_revalidates_cached_reads(ndt, library, monkeypatch):
    import asyncio
    from langchain_core.messages import AIMessage
    from test_ndt_review_20260917 import CaptureModel, real_delegate

    generation = build(library, request(library, "# S108 评分\n可采用加权评分或分级优先规则；权重待补充。"))
    activate(library, generation)
    ref = library.search(LibrarySearch(query="评分"))["results"][0]["reference"]
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{"id": "read-handoff", "name": "read_private_evidence", "args": {"reference": ref}}]),
        AIMessage(content="资料完全没有评分规则。"),
    ])
    delegate, _ = real_delegate(ndt, monkeypatch, model)

    async def run():
        first = await delegate("ndt-standards-expert", "核验评分规则")
        assert first["knowledge_evidence"]["status"] == "available"
        assert "加权评分" in first["knowledge_evidence"]["sources"][0]["content"]
        cached = await delegate("ndt-standards-expert", "核验评分规则")
        assert cached["delegation_receipt"]["reused"]
        assert cached["knowledge_evidence"] == first["knowledge_evidence"]
        assert len(model.captured) == 2
        library.policy(ref["document_id"], PolicyPatch(permissions=Permissions(
            authorization_source="revoked", external_model=False), expected_version=1), "revoke-cached-handoff")
        with pytest.raises(PermissionError):
            await delegate("ndt-standards-expert", "核验评分规则")
        assert len(model.captured) == 2

    asyncio.run(run())


@pytest.mark.parametrize("change", ["content", "grant"])
def test_batch_read_does_not_reuse_content_or_grant_checks(library, monkeypatch, change):
    from app.ndt.kb.library_schemas import LibraryReference
    generation = build(library, request(library))
    activate(library, generation)
    ref = LibraryReference.model_validate(library.search(LibrarySearch(query="检测"))["results"][0]["reference"])
    read = library._read_entry
    def change_after_first(reference, entry, **kwargs):
        result = read(reference, entry, **kwargs)
        if change == "content":
            (library.store.directory(generation) / entry.file_path).write_text("changed during batch", encoding="utf-8")
        else:
            with library.db() as db:
                db.execute("DELETE FROM library_grants WHERE owner=?", (library.owner,))
        return result
    monkeypatch.setattr(library, "_read_entry", change_after_first)
    with pytest.raises(ValueError if change == "content" else PermissionError):
        library.read_many([ref, ref], purpose="external_model")


def test_search_verifies_once_and_still_rejects_corruption_and_revocation(library, monkeypatch):
    generation = build(library, request(library, "\n\n".join(f"# {i} 检测\n合成资料{i}" for i in range(1, 31))))
    activate(library, generation)
    verify = Mock(wraps=library.store.verify)
    monkeypatch.setattr(library.store, "verify", verify)
    result = library.search(LibrarySearch(query="检测", limit=5))
    assert result["count"] == 5
    verify.assert_called_once_with(generation)
    doc = library.documents()[0]
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="test", snippets=False), expected_version=1), "revoke")
    assert library.search(LibrarySearch(query="检测"))["count"] == 0
    _, entries = library.store.entries(generation)
    entry = next(e for e in entries if e.entry_type == "section")
    (library.store.directory(generation) / entry.file_path).write_text("tampered", encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        library.search(LibrarySearch(query="检测"))


def test_read_lease_blocks_erasure_but_not_uploads_or_live_revocation(library, monkeypatch):
    generation = build(library, request(library))
    activate(library, generation)
    doc = library.documents()[0]
    from app.ndt.kb import enhancements
    original_rank = enhancements.rank
    entered, release = Event(), Event()
    def wait_rank(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original_rank(*args, **kwargs)
    monkeypatch.setattr(enhancements, "rank", wait_rank)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(library.search, LibrarySearch(query="检测"))
        try:
            assert entered.wait(5)
            library.upload("other.md", b"Other content", "test")
            with pytest.raises(GenerationConflict, match="读取或解析"):
                library.delete_document(doc["document_id"], 1, "erase")
            library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="test", snippets=False), expected_version=1), "revoke")
        finally:
            release.set()
        with pytest.raises(PermissionError):
            pending.result(timeout=5)
    # The rejected read releases its lease even on exceptions.
    library.delete_document(doc["document_id"], 2, "erase-after-read")


def test_catalog_reuses_snapshots_and_pages_history(library, monkeypatch):
    body = request(library)
    generations = []
    for index in range(4):
        body.files[0].title = f"修订 {index}"
        generation = build(library, body, f"build-{index}")
        activate(library, generation, f"activate-{index}")
        generations.append(generation)
    calls = Counter()
    original = library.store.verify
    def verify(generation):
        calls[generation] += 1
        return original(generation)
    monkeypatch.setattr(library.store, "verify", verify)
    first = library.catalog(history_limit=1)
    assert max(calls.values()) == 1
    assert first["history"] == {"offset": 0, "limit": 1, "total": 3, "has_more": True}
    assert all("retrieval" in item for item in first["generations"] if item["status"] == "ready")
    second = library.catalog(history_limit=1, history_offset=1)
    assert first["active"] == second["active"] == generations[-1]
    assert {g["id"] for g in first["generations"] if g["usage"] == "history"}.isdisjoint(
        {g["id"] for g in second["generations"] if g["usage"] == "history"})


def test_embeddings_batch_and_unknown_receipts_remain_nonreplayable(library, embeddings, monkeypatch):
    from deerflow.knowledge import embeddings as module
    config, _ = embeddings
    config.embedding.batch_size = 3
    calls = []
    provider = Mock()
    def embed(texts):
        calls.append(texts)
        return [[1.0, 0.0] for _ in texts]
    provider.embed_documents.side_effect = embed
    monkeypatch.setattr(module, "_provider", lambda: provider)
    body = request(library, "\n\n".join(f"# {i} 检测\n合成资料{i}" for i in range(1, 8)), parameters={"semantic_index": True})
    generation = build(library, body)
    assert [len(call) for call in calls] == [3, 3, 1]
    job = library.catalog()["jobs"][0]
    assert job["result"]["usage"]["embedding_calls"] == 3
    assert job["result"]["usage"]["vector_count"] == 7
    build(library, body, "reuse")
    assert len(calls) == 3
    provider.embed_documents.side_effect = TimeoutError("synthetic timeout")
    body.files[0].title = "Changed context"
    preview = library.preview(body)
    job = library.start(BuildStart(preview_id=preview["preview_id"], request=body), "broken")
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "failed"
    count = provider.embed_documents.call_count
    retry = library.retry(job["id"], "retry")
    library.run(retry["id"])
    assert library.job(retry["id"])["state"] == "failed"
    assert provider.embed_documents.call_count == count
    with library.db() as db:
        unknown = [json.loads(row[0]) for row in db.execute("SELECT payload FROM library_model_receipts") if json.loads(row[0])["state"] == "started"]
    assert len(unknown) == 3 and len({row["batch_id"] for row in unknown}) == 1
    assert library.store.verify(generation)


def test_vector_selection_filters_before_loading_and_respects_sql_batch_limits():
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE vectors(id TEXT PRIMARY KEY,signature TEXT,value TEXT)")
        db.executemany("INSERT INTO vectors VALUES (?,?,?)", [(str(i), "current", "[1,0]") for i in range(1000)])
        db.execute("INSERT INTO vectors VALUES ('private','current','corrupt body must not load')")
        permitted = {str(i) for i in range(601)}
        rows = list(_vector_rows(db, permitted, signature="current"))
        assert {row["id"] for row in rows} == permitted
        assert not list(_vector_rows(db, permitted, signature="other"))
        assert not list(_vector_rows(db, []))


def test_semantic_budget_zero_never_loads_vectors_and_candidate_heap_is_bounded(library, embeddings):
    body = request(library, "\n\n".join(f"# {i} 超声\n超声资料{i}" for i in range(1, 10)), parameters={"semantic_index": True})
    generation = build(library, body)
    zero = library.search(LibrarySearch(query="声学", strategy="semantic", max_model_calls=0), generation=generation, testing=True)
    assert zero["usage"]["vectors_scored"] == 0 and zero["model_calls"] == 0
    result = library.search(LibrarySearch(query="声学", strategy="semantic", candidate_limit=5), generation=generation, testing=True)
    assert result["usage"]["vectors_scored"] == 9 and result["usage"]["vector_candidates_kept"] == 5


def test_mineru_recovers_saved_batch_without_new_upload(library, monkeypatch):
    monkeypatch.setenv("MINERU_API_TOKEN", "synthetic")
    monkeypatch.setenv("MINERU_API_BASE_URL", "https://fixture.invalid")
    methods, failed = [], False
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("full.md", "# 1 检测\nRecovered synthetic source")
    def transport(req):
        nonlocal failed
        methods.append((req.method, req.url.path))
        if req.method == "POST":
            return httpx.Response(200, json={"code": 0, "data": {"batch_id": "batch-1", "file_urls": ["https://fixture.invalid/upload"]}})
        if req.method == "PUT":
            return httpx.Response(200)
        if req.url.path.endswith("batch-1"):
            if not failed:
                failed = True
                raise httpx.ReadTimeout("synthetic signed URL must not leak")
            return httpx.Response(200, json={"code": 0, "data": {"extract_result": [{"file_name": "source.pdf", "state": "done", "full_zip_url": "https://fixture.invalid/result"}]}})
        return httpx.Response(200, content=archive.getvalue())
    client = httpx.Client
    monkeypatch.setattr(extractors.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(transport)))
    body = selection(library)
    with pytest.raises(ValueError, match="待核验"):
        library.preview(body)
    with library.db() as db:
        receipt = json.loads(db.execute("SELECT payload FROM library_model_receipts").fetchone()[0])
    assert receipt["state"] == "unknown" and receipt["batch_id"] == "batch-1" and receipt["stage"] == "uploaded"
    assert "signed" not in json.dumps(receipt)
    with pytest.raises(ValueError, match="待核验"):
        library.preview(body)
    recovered = library.preview(body, recover_parses=True)
    assert recovered["parser_requests"] == 0 and recovered["parser_recoveries"] == 1
    assert sum(method == "POST" for method, _ in methods) == 1
    assert sum(method == "PUT" for method, _ in methods) == 1
    assert library.preview(body)["preview_id"] == recovered["preview_id"]


def test_mineru_wait_does_not_hold_library_writer_and_unknown_without_id_cannot_recover(library, monkeypatch):
    monkeypatch.setenv("MINERU_API_TOKEN", "synthetic")
    entered, release = Event(), Event()
    def wait_parse(path, **kwargs):
        entered.set()
        assert release.wait(10)
        raise TimeoutError("unknown creation result")
    monkeypatch.setattr(extractors, "_parse_pdf_with_mineru", wait_parse)
    body = selection(library)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(library.preview, body)
        try:
            assert entered.wait(5)
            assert library.upload("independent.md", b"Other content", "test")["upload_id"]
            with pytest.raises(ValueError, match="正在进行"):
                library.preview(body, recover_parses=True)
        finally:
            release.set()
        with pytest.raises(ValueError, match="待核验"):
            pending.result(timeout=5)
    with pytest.raises(ValueError, match="任务编号"):
        library.preview(body, recover_parses=True)


def test_evaluation_distinguishes_positive_only_labels_and_checks_source_locations(library):
    generation = build(library, request(library))
    hit = library.search(LibrarySearch(query="检测"), generation=generation, testing=True)["results"][0]
    test = CaseSet(name="synthetic", cases=[{"search": {"query": "检测", "max_model_calls": 0}, "expected": [hit["evaluation_anchor"]],
        "locations": [{"anchor": hit["evaluation_anchor"], "quote": "合成检测条款。"}]}])
    positive = library.evaluate_cases(test, generation)
    assert positive["recall_at_k"] == 1 and positive["location_pass_rate"] == 1
    assert positive["wrong_evidence_rate_exhaustive"] is None and positive["p95_ms"] is None
    test.cases[0].exhaustive = True
    exhaustive = library.evaluate_cases(test, generation)
    assert exhaustive["wrong_evidence_rate_exhaustive"] == 0.5
    assert exhaustive["precision_at_k_exhaustive"] == 0.5
    test.cases[0].locations[0].page = 1
    assert library.evaluate_cases(test, generation)["location_pass_rate"] == 0
    with library.db() as db:
        assert db.execute("SELECT COUNT(*) FROM library_evaluations").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM library_grants").fetchone()[0] == 0


def test_preview_rejects_revision_change_during_external_parse(library, monkeypatch):
    generation = build(library, request(library))
    activate(library, generation)
    doc = library.documents()[0]
    monkeypatch.setenv("MINERU_API_TOKEN", "synthetic")
    def parse_and_revoke(path, **kwargs):
        library.policy(doc["document_id"], PolicyPatch(
            permissions=Permissions(authorization_source="changed", snippets=False), expected_version=1), "change-during-parse")
        return "# Synthetic\nParsed PDF content"
    parser = Mock(side_effect=parse_and_revoke)
    monkeypatch.setattr(extractors, "_parse_pdf_with_mineru", parser)
    body = selection(library)
    with pytest.raises(GenerationConflict, match="预览期间"):
        library.preview(body)
    # A fresh preview reuses the completed parse; it cannot replay a remote call.
    refreshed = library.preview(body)
    assert refreshed["expected_version"] == 2
    parser.assert_called_once()
