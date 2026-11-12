"""Offline publication, version-scoped permissions and evidence regression tests."""

import hashlib
import json
import sqlite3
import zipfile
from contextlib import closing

import pytest

from app.ndt.kb.corpus_diff import diff_corpora
from app.ndt.kb.corpus_import import DATABASE_NAME, MANIFEST_NAME, RECORD_COLUMNS, REQUIRES_ACTIVATION, stage_package
from app.ndt.kb.corpus_ranking import build_corpus_vectors
from app.ndt.kb.corpus_retrieval import CORPUS_ENV, corpus_document_id
from app.ndt.kb.corpus_store import CorpusLibrary, CorpusPermissions, CorpusPolicyPatch
from app.ndt.kb.corpus_versions import accept_candidate, select_corpus, switch_version, version_state
from app.ndt.kb.schemas import LibraryReference, StandardsLookup
from deerflow.knowledge.generations import GenerationConflict

NUMBER = "GB/T 90001-2026"
SECOND_NUMBER = "GB/T 90002-2026"
PHRASE = "构件分项系数对应的检验荷载"
ORIGINAL = PHRASE + "须核对完整条件。"
UPDATE = "新版试验条件。"


def migration_package(tmp_path, name, *, updated=False):
    database = tmp_path / f"{name}.sqlite3"
    package = tmp_path / f"{name}.zip"
    source_hash = hashlib.sha256(b"synthetic standard source").hexdigest()
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript("""
            PRAGMA user_version=3;
            CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE datasets(dataset_id TEXT,status TEXT,description TEXT,metadata_json TEXT);
            INSERT INTO datasets VALUES('published','published_snapshot','Synthetic','{}');
            CREATE TABLE files(dataset_id TEXT,path TEXT,sha256 TEXT);
            CREATE TABLE blobs(sha256 TEXT,content BLOB,size_bytes INTEGER);
            CREATE TABLE image_locations(dataset_id TEXT,standard_id TEXT,document_id TEXT,source_page INTEGER,
                block_index INTEGER,page_index INTEGER,kind TEXT,caption TEXT,availability TEXT,image_path TEXT,
                sha256 TEXT,layout_path TEXT,block_json TEXT);
            CREATE TABLE replacement_scopes(dataset_id TEXT,standard_id TEXT,kind TEXT);
        """)
        columns = [f'{name} {"INTEGER PRIMARY KEY" if name == "row_id" else "INTEGER" if name == "source_page" else "TEXT"}'
                   for name in RECORD_COLUMNS]
        db.execute("CREATE TABLE records (" + ",".join(columns) + ")")
        db.execute("INSERT INTO files VALUES ('source','sample.pdf',?)", (source_hash,))
        db.execute("INSERT INTO blobs VALUES (?,NULL,NULL)", (source_hash,))

        def add(kind, number, key, variant, record, **fields):
            values = {**fields, "dataset_id": "published", "kind": kind, "standard_id": number,
                      "record_key": key, "variant": variant, "record_json": json.dumps(record)}
            db.execute("INSERT INTO records VALUES (" + ",".join("?" for _ in RECORD_COLUMNS) + ")",
                       [values.get(column) for column in RECORD_COLUMNS])

        for index, number in enumerate((NUMBER, SECOND_NUMBER), 1):
            add("standard", number, number, "original", {"standard_id": number, "standard_name": f"合成标准 {index}",
                                                       "year": "2026", "version_status": "unknown"})
            text = ORIGINAL + (UPDATE if updated else "") if index == 1 else "仪器校准必须确认量程。"
            key, document = f"clause-{index}", f"source-{index}"
            locator = "1.1"
            raw = {"clause_id": key, "standard_id": number, "document_id": document, "clause_locator": locator,
                   "source_page": 7, "source_file_path": "sample.pdf", "text": text, "source_sha256": source_hash,
                   "heading_path": ["1 范围"], "chapter_id": "1", "chapter_title": "范围", "printed_page_label": "5"}
            add("clause", number, key, "original", raw, document_id=document, locator=locator, source_page=7,
                source_dataset_id="source", source_path="sample.pdf", text=text)
        records = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                          for row in db.execute("SELECT * FROM records ORDER BY row_id"))
        db.executemany("INSERT INTO metadata VALUES(?,?)", {
            "schema_version": "3", "package_mode": "agent_runtime", "source_release": json.dumps({"release_id": name}),
            "record_counts": json.dumps({"published/standard": 2, "published/clause": 2}),
            "record_sha256": hashlib.sha256(records.encode()).hexdigest(),
            "file_inventory": json.dumps({"source/sample.pdf": source_hash}),
        }.items())
    digest = hashlib.sha256(database.read_bytes()).hexdigest()
    with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(database, DATABASE_NAME)
        archive.writestr("SHA256SUMS.txt", f"{digest}  {DATABASE_NAME}\n")
    return digest, package


def _policy(library, number, *, digest=None, deleted=False, **permissions):
    revision = version_state(library)["revision"]
    body = CorpusPolicyPatch(permissions=CorpusPermissions(
        **{"authorization_source": "Synthetic authorization", "external_model": True, **permissions},
    ), expected_version=revision, deleted=deleted)
    return library.policy(corpus_document_id(number), body, f"license-{revision}", corpus_digest=digest)


def _accept(library, candidate, *, keyword_only=True):
    state = version_state(library)
    preview = diff_corpora(library.root, state["active_digest"], candidate)
    revision = state["revision"]
    return accept_candidate(library, candidate, expected_version=revision, preview_sha256=preview["preview_id"],
                            keyword_only=keyword_only, key=f"accept-{revision}")


def _switch(library, target, *, rollback=False):
    revision = version_state(library)["revision"]
    return switch_version(library, target, expected_version=revision, key=f"switch-{revision}", rollback=rollback)


def _search(library):
    return library.search(StandardsLookup(query=PHRASE, standard_number=NUMBER, statuses=["unknown"], strategy="keyword"))[1]


@pytest.fixture
def staged(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("AGENT_BASE_HOME", str(runtime))
    monkeypatch.delenv(CORPUS_ENV, raising=False)
    library = CorpusLibrary("admin")
    digests = []
    for name, updated in (("baseline", False), ("candidate", True)):
        digest, package = migration_package(tmp_path, name, updated=updated)
        assert stage_package(package, runtime, digest)["activates"] is False
        digests.append(digest)
    return library, *digests


def _publish_baseline(library, baseline):
    _policy(library, NUMBER, digest=baseline)
    _policy(library, SECOND_NUMBER, digest=baseline)
    _accept(library, baseline)
    _switch(library, baseline)


def test_candidate_permission_isolated_until_activation_and_restore_version_on_rollback(staged):
    library, baseline, candidate = staged
    _publish_baseline(library, baseline)
    old = LibraryReference.model_validate(_search(library)[0]["reference"])

    _policy(library, NUMBER, digest=candidate, snippet_chars=12)
    _policy(library, SECOND_NUMBER, digest=candidate)
    assert library.catalog()["documents"][0]["policy"]["permissions"]["snippet_chars"] == 2000
    assert library.catalog(candidate)["documents"][0]["policy"]["permissions"]["snippet_chars"] == 12
    assert _search(library)[0]["content"] == ORIGINAL
    assert library.read(old)["content"] == ORIGINAL

    index = build_corpus_vectors(library, digest=candidate, unpublished_only=True)
    assert index["vectors"] > 0 and index["documents"] == 2
    _accept(library, candidate, keyword_only=False)
    _policy(library, NUMBER, digest=candidate, snippet_chars=12, display=False)
    with pytest.raises(GenerationConflict, match="验收后标准授权已变化"):
        _switch(library, candidate)
    assert _search(library)[0]["content"] == ORIGINAL

    _accept(library, candidate, keyword_only=False)
    _switch(library, candidate)
    new = _search(library)[0]
    assert new["reference"]["revision"] == candidate
    assert len(new["content"]) == 12
    assert new["location"]["source_page"] == 7
    assert new["location"]["printed_page_label"] == "5"
    assert "source_pdf_not_embedded" in new["warnings"]
    assert library.read(old)["content"] == ORIGINAL

    _switch(library, baseline, rollback=True)
    assert _search(library)[0]["reference"]["revision"] == baseline
    assert _search(library)[0]["content"] == ORIGINAL


def test_explicit_live_revocation_blocks_stale_draft_and_historical_evidence(staged):
    library, baseline, candidate = staged
    _publish_baseline(library, baseline)
    old = LibraryReference.model_validate(_search(library)[0]["reference"])
    _policy(library, NUMBER, digest=candidate)
    _policy(library, SECOND_NUMBER, digest=candidate)
    _accept(library, candidate)

    _policy(library, NUMBER, deleted=True)
    assert _search(library) == []
    with pytest.raises(PermissionError):
        library.read(old)
    with pytest.raises(PermissionError, match="候选许可不能扩大正式库许可"):
        _policy(library, NUMBER, digest=candidate)
    with pytest.raises(GenerationConflict, match="验收后标准授权已变化"):
        _switch(library, candidate)

    _accept(library, candidate)
    _switch(library, candidate)
    assert _search(library) == []
    _switch(library, baseline, rollback=True)
    assert _search(library) == []
    with pytest.raises(PermissionError):
        library.read(old)


def test_preconfigured_candidate_cannot_be_selected_without_catalog(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("AGENT_BASE_HOME", str(runtime))
    digest, package = migration_package(tmp_path, "first-candidate")
    monkeypatch.setenv(CORPUS_ENV, digest)
    library = CorpusLibrary("admin")
    assert select_corpus(library.root) is None

    receipt = stage_package(package, runtime, digest)
    assert receipt[REQUIRES_ACTIVATION] is True
    assert not (library.store.root / "catalog.sqlite3").exists()
    assert select_corpus(library.root) is None
    assert select_corpus(library.root, historical_digest=digest) is None
    assert stage_package(package, runtime, digest) == receipt


def test_legacy_policy_is_preserved_and_environment_cannot_select_a_draft(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("AGENT_BASE_HOME", str(runtime))
    library = CorpusLibrary("admin")
    baseline, baseline_package = migration_package(tmp_path, "legacy-baseline")
    candidate, candidate_package = migration_package(tmp_path, "candidate", updated=True)
    legacy_receipt = stage_package(baseline_package, runtime, baseline)
    legacy_receipt.pop(REQUIRES_ACTIVATION)
    legacy_manifest = library.root / "corpora" / baseline / MANIFEST_NAME
    legacy_manifest.write_text(json.dumps(legacy_receipt), encoding="utf-8")
    monkeypatch.setenv(CORPUS_ENV, baseline)
    assert select_corpus(library.root)["digest"] == baseline
    assert stage_package(baseline_package, runtime, baseline) == legacy_receipt

    _policy(library, NUMBER)
    [original] = _search(library)
    old = LibraryReference.model_validate(original["reference"])
    assert original["content"] == ORIGINAL

    monkeypatch.setenv(CORPUS_ENV, candidate)
    assert version_state(library)["active_digest"] is None
    assert stage_package(candidate_package, runtime, candidate)[REQUIRES_ACTIVATION] is True
    assert version_state(library)["active_digest"] is None
    assert select_corpus(library.root, historical_digest=candidate) is None
    assert _search(library) == []
    _policy(library, NUMBER, digest=candidate, snippet_chars=12)
    assert version_state(library)["active_digest"] is None
    assert _search(library) == []

    monkeypatch.setenv(CORPUS_ENV, baseline)
    accepted = _accept(library, candidate)
    assert accepted["active_digest"] == baseline
    _switch(library, candidate)
    [activated] = _search(library)
    assert activated["reference"]["revision"] == candidate
    assert len(activated["content"]) == 12
    assert library.read(old)["content"] == ORIGINAL
    _switch(library, baseline, rollback=True)
    assert _search(library)[0]["content"] == ORIGINAL
