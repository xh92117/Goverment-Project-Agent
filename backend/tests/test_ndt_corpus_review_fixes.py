"""Offline regressions for the four standards-corpus review findings."""

import hashlib
import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest
from langchain_core.messages import ToolMessage
from pydantic import ValidationError
from test_ndt_library import activate, build
from test_ndt_library import request as build_request
from test_ndt_library_audit_fixes import standard

from app.ndt.delivery_goals import clause_goals
from app.ndt.kb import corpus_retrieval as corpus
from app.ndt.kb import runtime
from app.ndt.kb.corpus_import import DATABASE_NAME, MANIFEST_NAME, RECORD_COLUMNS
from app.ndt.kb.corpus_store import CorpusLibrary
from app.ndt.kb.handoff import record_knowledge_result, validate_claims
from app.ndt.kb.library import LibraryService, StandardReferenceRequiresDedicatedTool, UnretrievedReference
from app.ndt.kb.library_schemas import LibraryStandardStatus, Permissions, PolicyPatch
from app.ndt.kb.retrieval import read_evidence
from app.ndt.kb.schemas import EvidenceRead, LibraryReference, StandardsLookup
from deerflow.config.paths import Paths

NUMBER = "GB/T 90001-2026"
CATALOG_ONLY = "GB/T 90002-2026"
PHRASE = "构件分项系数对应的检验荷载"
TEXT = "合成首段。" * 430 + "\n\n" + PHRASE + "须核对完整条件。" + "合成尾段。" * 430


@pytest.fixture
def migrated(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "runtime")
    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: paths)
    monkeypatch.setattr("app.ndt.kb.corpus_store.get_paths", lambda: paths)
    monkeypatch.setattr("app.ndt.kb.service.get_paths", lambda: paths)
    monkeypatch.delenv(runtime.NATURAL_TRIAL_ENV, raising=False)
    library = LibraryService("owner-a", "public")
    source = tmp_path / DATABASE_NAME
    with closing(sqlite3.connect(source)) as db, db:
        columns = [f'{name} {"INTEGER PRIMARY KEY" if name == "row_id" else "INTEGER" if name == "source_page" else "TEXT"}'
                   for name in RECORD_COLUMNS]
        db.execute("CREATE TABLE records (" + ",".join(columns) + ")")
        db.execute("CREATE TABLE files (dataset_id TEXT,path TEXT,sha256 TEXT)")
        db.execute("CREATE TABLE blobs (sha256 TEXT,content BLOB)")
        db.execute("INSERT INTO files VALUES ('source','test.pdf',?)", ("a" * 64,))
        def add(**values):
            db.execute("INSERT INTO records VALUES (" + ",".join("?" for _ in RECORD_COLUMNS) + ")",
                       [values.get(key) for key in RECORD_COLUMNS])
        for i, number in enumerate((NUMBER, CATALOG_ONLY), 1):
            add(row_id=i, dataset_id="published", kind="standard", standard_id=number,
                record_json=json.dumps({"year": "2026", "standard_name": "合成标准", "version_status": "unknown"}))
        raw = {"clause_id": "clause-1", "standard_id": NUMBER, "document_id": "source-1", "clause_locator": "1.1",
               "source_page": 1, "source_file_path": "test.pdf", "text": TEXT, "source_sha256": "a" * 64,
               "heading_path": ["1 范围"], "chapter_id": "1", "chapter_title": "范围"}
        add(row_id=3, dataset_id="published", kind="clause", record_key="clause-1", variant="original",
            standard_id=NUMBER, document_id="source-1", locator="1.1", source_page=1,
            source_dataset_id="source", source_path="test.pdf", text=TEXT, record_json=json.dumps(raw))
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    directory = library.root / "corpora" / digest
    directory.mkdir(parents=True)
    source.replace(directory / DATABASE_NAME)
    (directory / MANIFEST_NAME).write_text(json.dumps({"status": "staged", "schema_version": 3, "activates": False,
        "database_sha256": digest, "database_bytes": (directory / DATABASE_NAME).stat().st_size}), encoding="utf-8")
    monkeypatch.setenv(corpus.CORPUS_ENV, digest)
    for number in (NUMBER, CATALOG_ONLY):
        library.policy(corpus.corpus_document_id(number), PolicyPatch(
            permissions=Permissions(authorization_source="synthetic test", external_model=True),
            expected_version=library.store.state()["revision"]), number, corpus=True)
    return library


def lookup(library, **fields):
    return runtime.standard_search(library.owner, library.scope,
        StandardsLookup(statuses=["current", "unknown"], strategy="keyword", **fields))


def policy(library, **changes):
    body = PolicyPatch(expected_version=library.store.state()["revision"],
        permissions=changes.pop("permissions", Permissions(authorization_source="synthetic test", external_model=True)), **changes)
    library.policy(corpus.corpus_document_id(NUMBER), body, f"policy-{body.expected_version}", corpus=True)


def test_tail_search_returns_fixed_model_excerpt_and_binds_exact_quote(migrated):
    hit = lookup(migrated, query=PHRASE, standard_number=NUMBER)["results"][0]
    ref = LibraryReference.model_validate(hit["reference"])
    with pytest.raises(StandardReferenceRequiresDedicatedTool, match="read_public_standard"):
        read_evidence(migrated.owner, EvidenceRead(reference=ref, purpose="external_model"), source_type="general")
    assert ref.context_start == 0
    assert hit["content"] == TEXT[:2000]
    read = runtime.read_standard_evidence(migrated.owner, ref)
    assert read["content"] == hit["content"]
    assert read["pagination"]["truncated"] and "clause_excerpt_truncated" in read["warnings"]
    assert not read["pagination"]["previous_reference"] and not read["pagination"]["next_reference"]
    with pytest.raises(PermissionError):
        runtime.read_standard_evidence(migrated.owner, ref, include=("context",))
    observations = {}
    ids = record_knowledge_result(observations, {"id": "read", "name": "read_public_standard", "args": {}},
        ToolMessage(content=json.dumps(read), tool_call_id="read"))
    validated = validate_claims(migrated.owner, [{"statement": "合成结论", "sources": [
        {"source_call_id": ids["source_call_id"], "quote": TEXT[:20]}]}], observations, complete=True)
    assert validated["status"] == "bindings_verified"


def test_standard_spelling_matches_through_search_record_read_and_clause_review(migrated):
    request = StandardsLookup(standard_number="GBT 90001：2026", edition="２０２６年版", clause_number="1.1")
    hit, = runtime.standard_search(migrated.owner, "public", request)["results"]
    evidence = runtime.read_standard_evidence(migrated.owner, LibraryReference.model_validate(hit["reference"]))
    goal, = clause_goals("请引用 GBT 90001:2026 第1.1条")
    assert goal.sources([evidence]) == [evidence]
    assert not runtime.standard_search(migrated.owner, "public", request.model_copy(update={"edition": "2025版"}))["results"]
    assert not goal.sources([{**evidence, "metadata": {**evidence["metadata"], "edition": "2025版"}}])

    ordinary = {**standard(), "standard_number": "GB/T 90001-2026", "edition": "2026年版"}
    generation = build(migrated, build_request(migrated, "# 第1.1条 合成条款\n合成检测依据。",
                                               document_type="standard", standard=ordinary))
    activate(migrated, generation)
    hits = runtime.standard_search(migrated.owner, "public", request)["results"]
    ordinary_hit = next(hit for hit in hits if hit["reference"]["generation"] == generation)
    ordinary_source = runtime.read_standard_evidence(migrated.owner, LibraryReference.model_validate(ordinary_hit["reference"]))
    assert goal.sources([ordinary_source]) == [ordinary_source]
    assert goal.sources([evidence, ordinary_source]) == []


@pytest.mark.parametrize("include", [(), ("context",)])
def test_permitted_snippet_continuations_read_clause_without_gaps(migrated, include):
    hit = lookup(migrated, standard_number=NUMBER)["results"][0]
    reference, parts = hit["reference"], []
    for _ in range(10):
        read = runtime.read_standard_evidence(migrated.owner, LibraryReference.model_validate(reference), purpose="snippets", include=include)
        page = read["pagination"]
        assert page["start"] == sum(map(len, parts))
        assert len(read["content"]) <= 2000
        parts.append(read["content"])
        reference = page["next_reference"]
        if reference is None:
            break
    assert reference is None and "".join(parts) == TEXT
    previous = LibraryReference.model_validate(page["previous_reference"])
    assert runtime.read_standard_evidence(migrated.owner, previous, purpose="snippets")["content"] == TEXT[previous.context_start:previous.context_end]


def test_window_cannot_be_forged_expanded_or_read_after_revocation(migrated):
    ref = LibraryReference.model_validate(lookup(migrated, query=PHRASE, standard_number=NUMBER)["results"][0]["reference"])
    with pytest.raises(UnretrievedReference):
        migrated.read(ref.model_copy(update={"context_start": 1, "context_end": 2001}), purpose="external_model")
    def access(doc, digest):
        with migrated.store.connect(readonly=True) as db:
            return CorpusLibrary.corpus_access(doc, "external_model", db=db, digest=digest)
    with pytest.raises(PermissionError):
        corpus.read_corpus(migrated.root, ref.model_copy(update={"context_start": 0, "context_end": 2001}), access)
    with pytest.raises(ValueError):
        corpus.read_corpus(migrated.root, ref.model_copy(update={"context_end": len(TEXT) + 1}), access)
    next_ref = ref.model_copy(update={"context_start": 2000, "context_end": 4000})
    migrated.grant(next_ref)
    with pytest.raises(PermissionError):
        runtime.read_standard_evidence(migrated.owner, next_ref)
    policy(migrated, permissions=Permissions(authorization_source="revoked", external_model=False))
    with pytest.raises(PermissionError):
        runtime.read_standard_evidence(migrated.owner, ref)


def test_old_reference_remains_readable_and_new_window_obeys_smaller_license(migrated):
    hit = lookup(migrated, standard_number=NUMBER)["results"][0]
    window = LibraryReference.model_validate(hit["reference"])
    old = window.model_copy(update={"context_start": None, "context_end": None})
    migrated.grant(old)
    assert runtime.read_standard_evidence(migrated.owner, old)["content"] == TEXT[:2000]
    policy(migrated, permissions=Permissions(authorization_source="reduced", external_model=True, snippet_chars=100))
    with pytest.raises(PermissionError):
        runtime.read_standard_evidence(migrated.owner, window)
    assert len(lookup(migrated, query=PHRASE, standard_number=NUMBER)["results"][0]["content"]) == 100


def test_full_ordinary_library_does_not_hide_more_relevant_corpus(migrated, monkeypatch):
    text = "\n\n".join(f"# {i} 说明\n检验荷载资料仅供参考，第{i}项。" for i in range(1, 7))
    generation = build(migrated, build_request(migrated, text, document_type="standard", standard=standard()))
    activate(migrated, generation)
    search = Mock(wraps=LibraryService.search)
    monkeypatch.setattr(LibraryService, "search", lambda self, *a, **kw: search(self, *a, **kw))
    legacy = Mock(wraps=runtime.search_standards)
    monkeypatch.setattr(runtime, "search_standards", legacy)
    result = lookup(migrated, query=PHRASE)
    assert search.call_count == 1 and legacy.call_count == 1
    assert result["results"][0]["metadata"]["source_kind"] == "migrated_standard_corpus"
    assert result["count"] == 5
    assert any(hit["reference"]["generation"] == generation for hit in result["results"])


def test_merge_uses_shared_scores_deduplicates_and_keeps_provider_rank_ties():
    def hit(name, text):
        return {"reference": {"name": name}, "content": text, "score": 99999}
    first, second = hit("first", "其他"), hit("second", "其他")
    exact = hit("exact", PHRASE)
    rows = runtime._merge_standard_hits([[first, second], [exact, first]], StandardsLookup(query=PHRASE, limit=3))
    assert rows == [exact, first, second]


def test_single_provider_keeps_its_semantic_ranking():
    semantic = {"reference": {"name": "semantic"}, "content": "不同表述的相关条文"}
    keyword = {"reference": {"name": "keyword"}, "content": PHRASE}
    rows = runtime._merge_standard_hits([[], [semantic, keyword], []], StandardsLookup(query=PHRASE))
    assert rows == [semantic, keyword]


def test_catalog_only_missing_and_body_are_distinct_without_fake_evidence(migrated):
    only = lookup(migrated, standard_number=CATALOG_ONLY)
    missing = lookup(migrated, standard_number="GB/T 99999-2026")
    body = lookup(migrated, standard_number=NUMBER, clause_number="9.9")
    assert only["results"] == missing["results"] == body["results"] == []
    assert only["corpus_retrieval"]["catalog_matches"][0]["availability"] == "catalog_only"
    assert missing["corpus_retrieval"]["catalog_matches"] == []
    assert body["corpus_retrieval"]["catalog_matches"][0]["availability"] == "published_body"
    assert body["corpus_retrieval"]["catalog_matches"][0]["published_clause_count"] == 1
    policy(migrated, permissions=Permissions(authorization_source="revoked", external_model=False))
    assert lookup(migrated, standard_number=NUMBER)["corpus_retrieval"]["catalog_matches"] == []


def test_unqualified_lookup_includes_authorized_unverified_body(migrated):
    result = runtime.standard_search(migrated.owner, migrated.scope, StandardsLookup(standard_number=NUMBER))
    assert result["statuses"] == ["current", "unknown"]
    assert result["count"] == 1
    assert result["results"][0]["current_status"]["status"] == "unknown"
    assert "standard_not_verified_current" in result["results"][0]["warnings"]


@pytest.mark.parametrize("restriction", [
    {"statuses": ["current"]},
    {"query": "查现行标准的检验荷载条款"},
    {"query": "核验检验荷载的合规依据"},
    {"valid_on": "2026-06-01"},
])
def test_restricted_lookup_does_not_include_unverified_body(migrated, restriction):
    result = runtime.standard_search(migrated.owner, migrated.scope, StandardsLookup(standard_number=NUMBER, **restriction))
    assert result["statuses"] == ["current"]
    assert result["results"] == []


def test_verified_dates_persist_and_filter_boundaries_without_guessing(migrated):
    assert lookup(migrated, standard_number=NUMBER, valid_on="2026-06-01")["count"] == 0
    status = {"status": "current", "status_source": "synthetic verified notice", "status_checked_on": "2026-11-09",
              "effective_on": "2026-01-01", "valid_until": "2026-12-31"}
    policy(migrated, status=status)
    stored = migrated.store.policy(corpus.corpus_document_id(NUMBER))["status"]
    assert stored == status
    hit = lookup(migrated, standard_number=NUMBER, valid_on="2026-06-01")["results"][0]
    assert runtime.read_standard_evidence(migrated.owner, LibraryReference.model_validate(hit["reference"]))["current_status"] == status
    for day, expected in [("2025-12-31", 0), ("2026-01-01", 1), ("2026-12-31", 1), ("2027-01-01", 0)]:
        assert lookup(migrated, standard_number=NUMBER, valid_on=day)["count"] == expected


@pytest.mark.parametrize("dates", [
    {"valid_until": "2026-12-31"},
    {"effective_on": "2026-12-31", "valid_until": "2026-01-01"},
    {"effective_on": "not-a-date"},
])
def test_invalid_effectivity_dates_are_rejected(dates):
    with pytest.raises(ValidationError):
        LibraryStandardStatus(status="current", status_source="test", status_checked_on="2026-11-09", **dates)


def test_legacy_status_payload_has_no_invented_dates():
    status = {"status": "unknown", "status_source": "test", "status_checked_on": "2026-11-09"}
    assert LibraryStandardStatus.model_validate(status).model_dump(mode="json") == status
