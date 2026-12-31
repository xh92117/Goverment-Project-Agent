"""Exercise browser standards publication through the real migration service."""

import asyncio
import hashlib
import io
import json
import os
import shutil
import sqlite3
import zipfile
from contextlib import closing
from threading import Event
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from test_ndt_corpus_review_fixes import NUMBER, PHRASE, lookup, migrated as migrated

from app.gateway.routers import ndt_library
from app.ndt.kb.corpus_import import DATABASE_NAME
from app.ndt.kb.corpus_retrieval import CORPUS_ENV
from deerflow.config.paths import Paths

PREFIX = "/api/ndt/library/public/standards-corpus"
ZIP_HEADERS = {"Content-Type": "application/zip"}


def _client(identity):
    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request, call_next):
        if identity:
            request.state.user = SimpleNamespace(**identity)
        return await call_next(request)

    app.include_router(ndt_library.router)
    return TestClient(app)


def _migration_zip(tmp_path, library, seed_digest, *, updated=True):
    database = tmp_path / DATABASE_NAME
    shutil.copyfile(library.root / "corpora" / seed_digest / DATABASE_NAME, database)
    with closing(sqlite3.connect(database)) as db, db:
        db.executescript("""
            PRAGMA user_version=3;
            CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE datasets(dataset_id TEXT,status TEXT,description TEXT,metadata_json TEXT);
            INSERT INTO datasets VALUES('published','published_snapshot','Synthetic','{}');
            CREATE TABLE image_locations(dataset_id TEXT,standard_id TEXT,document_id TEXT,source_page INTEGER,
                block_index INTEGER,page_index INTEGER,kind TEXT,caption TEXT,availability TEXT,image_path TEXT,
                sha256 TEXT,layout_path TEXT,block_json TEXT);
            CREATE TABLE replacement_scopes(dataset_id TEXT,standard_id TEXT,kind TEXT);
            ALTER TABLE blobs ADD COLUMN size_bytes INTEGER;
        """)
        for row_id, standard_id, raw in db.execute(
            "SELECT row_id,standard_id,record_json FROM records WHERE kind='standard'"
        ).fetchall():
            item = {**json.loads(raw), "standard_id": standard_id}
            db.execute("UPDATE records SET record_json=? WHERE row_id=?", (json.dumps(item), row_id))
        row_id, raw = db.execute("SELECT row_id,record_json FROM records WHERE kind='clause'").fetchone()
        clause = json.loads(raw)
        if updated:
            clause["text"] += "新版试验条件。"
        db.execute("UPDATE records SET text=?,record_json=? WHERE row_id=?",
                   (clause["text"], json.dumps(clause), row_id))
        additional = {**clause, "clause_id": "clause-2", "clause_locator": "1.2", "text": "仪器校准必须确认量程。"}
        db.execute("""INSERT INTO records (row_id,dataset_id,kind,record_key,variant,standard_id,document_id,
            locator,source_page,source_dataset_id,source_path,text,record_json)
            SELECT 4,dataset_id,kind,'clause-2',variant,standard_id,document_id,'1.2',source_page,
                   source_dataset_id,source_path,?,? FROM records WHERE row_id=?""",
                   (additional["text"], json.dumps(additional), row_id))
        records = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
                          for row in db.execute("SELECT * FROM records ORDER BY row_id"))
        db.executemany("INSERT INTO metadata VALUES(?,?)", {
            "schema_version": "3",
            "package_mode": "agent_runtime",
            "source_release": json.dumps({"release_id": "synthetic-update" if updated else "synthetic-original"}),
            "record_counts": json.dumps({"published/standard": 2, "published/clause": 2}),
            "record_sha256": hashlib.sha256(records.encode()).hexdigest(),
            "file_inventory": json.dumps({"source/test.pdf": "a" * 64}),
        }.items())
    digest = hashlib.sha256(database.read_bytes()).hexdigest()
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(database, DATABASE_NAME)
        archive.writestr("SHA256SUMS.txt", f"{digest}  {DATABASE_NAME}\n")
    return digest, payload.getvalue()


def _publish(client, digest, *, previous):
    candidate = {"candidate_digest": digest}
    diff = client.post(f"{PREFIX}/diff", json=candidate)
    assert diff.status_code == 200, diff.text
    expected = {**candidate, "expected_version": diff.json()["expected_version"]}
    assert client.post(f"{PREFIX}/activate", json=expected, headers={"Idempotency-Key": f"early-{digest}"}).status_code == 403
    index = client.post(f"{PREFIX}/index", json=candidate)
    assert index.status_code == 200, index.text
    assert index.json()["database_sha256"] == digest and index.json()["vectors"] > 0
    accepted = client.post(f"{PREFIX}/accept",
                           json={**expected, "preview_sha256": diff.json()["preview_id"]},
                           headers={"Idempotency-Key": f"accept-{digest}"})
    assert accepted.status_code == 200, accepted.text
    assert client.get(f"{PREFIX}/versions").json()["active_digest"] == previous
    published = client.post(f"{PREFIX}/activate", json={**expected, "expected_version": accepted.json()["revision"]},
                            headers={"Idempotency-Key": f"activate-{digest}"})
    assert published.status_code == 200, published.text
    assert published.json()["active_digest"] == digest
    return published


def test_admin_updates_and_rolls_back_only_the_public_standard_version(migrated, tmp_path, monkeypatch):
    monkeypatch.setattr(ndt_library, "get_paths", lambda: Paths(migrated.root.parents[1]))
    seed_digest = os.environ[CORPUS_ENV]
    old_digest, baseline = _migration_zip(tmp_path, migrated, seed_digest, updated=False)
    new_digest, package = _migration_zip(tmp_path, migrated, seed_digest)
    target = f"{PREFIX}/stage?sha256={new_digest}"

    with _client({"id": migrated.owner, "system_role": "admin"}) as client:
        original = client.post(f"{PREFIX}/stage?sha256={old_digest}", content=baseline, headers=ZIP_HEADERS)
        assert original.status_code == 200, original.text
        monkeypatch.setenv(CORPUS_ENV, old_digest)
        assert client.get(f"{PREFIX}/versions").json()["active_digest"] is None
        _publish(client, old_digest, previous=None)

        stage = client.post(target, content=package, headers=ZIP_HEADERS)
        assert stage.status_code == 200, stage.text
        assert stage.json()["database_sha256"] == new_digest
        assert stage.json()["status"] == "staged" and stage.json()["activates"] is False
        assert client.post(target, content=package, headers=ZIP_HEADERS).json() == stage.json()
        state = client.get(f"{PREFIX}/versions").json()
        assert state["active_digest"] == old_digest and new_digest in state["staged"]
        assert "新版试验条件" not in lookup(migrated, query=PHRASE, standard_number=NUMBER)["results"][0]["content"]

        published = _publish(client, new_digest, previous=old_digest)
        assert lookup(migrated, query=PHRASE, standard_number=NUMBER)["results"][0]["reference"]["revision"] == new_digest

        for protected in (old_digest, new_digest):
            assert client.post(f"{PREFIX}/index", json={"candidate_digest": protected}).status_code == 409
        rollback = client.post(f"{PREFIX}/rollback",
                               json={"candidate_digest": old_digest, "expected_version": published.json()["revision"]},
                               headers={"Idempotency-Key": "rollback"})
        assert rollback.status_code == 200, rollback.text
        assert rollback.json()["active_digest"] == old_digest
        assert lookup(migrated, query=PHRASE, standard_number=NUMBER)["results"][0]["reference"]["revision"] == old_digest
        assert migrated.store.state()["active"] is None


def test_only_authenticated_admin_can_use_standard_update_endpoints(monkeypatch):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "false")
    digest = "a" * 64
    candidate = {"candidate_digest": digest}
    switch = {**candidate, "expected_version": 0}
    key = {"Idempotency-Key": "denied"}
    requests = [
        ("GET", "", {}),
        ("GET", "/versions", {}),
        ("POST", f"/stage?sha256={digest}", {"headers": ZIP_HEADERS, "content": b"not a ZIP"}),
        ("POST", "/diff", {"json": candidate}),
        ("POST", "/index", {"json": candidate}),
        ("POST", "/accept", {"json": {**switch, "preview_sha256": digest}, "headers": key}),
        ("POST", "/activate", {"json": switch, "headers": key}),
        ("POST", "/rollback", {"json": switch, "headers": key}),
        ("PATCH", "/doc_" + digest[:32] + "/policy", {"json": {
            "permissions": {"authorization_source": "synthetic"}, "expected_version": 0,
        }, "headers": key}),
    ]
    for identity, status in (({}, 401), ({"id": "member", "system_role": "user"}, 403)):
        with _client(identity) as client:
            for method, path, kwargs in requests:
                response = client.request(method, PREFIX + path, **kwargs)
                assert response.status_code == status, (method, path, response.text)


def test_invalid_or_oversized_upload_cannot_create_a_candidate(migrated, tmp_path, monkeypatch):
    monkeypatch.setattr(ndt_library, "get_paths", lambda: Paths(migrated.root.parents[1]))
    old_digest = os.environ[CORPUS_ENV]
    new_digest, package = _migration_zip(tmp_path, migrated, old_digest)
    with _client({"id": migrated.owner, "system_role": "admin"}) as client:
        path = f"{PREFIX}/stage?sha256={new_digest}"
        assert client.post(path, content=b"invalid", headers=ZIP_HEADERS).status_code == 422
        assert client.post(path, files={"file": ("migration.zip", package)}).status_code == 415
        assert client.post(f"{PREFIX}/stage?sha256={'f' * 64}", content=package, headers=ZIP_HEADERS).status_code == 422
        monkeypatch.setattr(ndt_library, "MAX_CORPUS_UPLOAD_BYTES", 10)
        assert client.post(path, content=package, headers=ZIP_HEADERS).status_code == 413
        assert client.post(path, content=iter((b"123456", b"789012")), headers=ZIP_HEADERS).status_code == 413
        assert client.get(f"{PREFIX}/versions").json()["staged"] == [old_digest]


@pytest.mark.asyncio
async def test_cancellation_keeps_uploaded_file_until_verification_finishes(migrated, monkeypatch):
    entered, finish = Event(), Event()
    paths = []

    def stage(package, *_):
        paths.append(package)
        entered.set()
        assert finish.wait(5)
        assert package.read_bytes() == b"test ZIP"

    async def receive():
        return {"type": "http.request", "body": b"test ZIP", "more_body": False}

    request = Request({"type": "http", "headers": [(b"content-type", b"application/zip")]}, receive)
    request.state.user = SimpleNamespace(id=migrated.owner, system_role="admin")
    monkeypatch.setattr("app.ndt.kb.corpus_import.stage_package", stage)
    pending = asyncio.create_task(ndt_library.standards_corpus_stage(request, "a" * 64))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert paths[0].is_file()
    finally:
        finish.set()
    async with asyncio.timeout(5):
        while paths[0].exists():
            await asyncio.sleep(0.01)
