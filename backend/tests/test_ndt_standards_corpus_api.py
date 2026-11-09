"""Exercise the release and evidence routes with a disposable migration ZIP."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_ndt_standards_corpus_publication import NUMBER, ORIGINAL, PHRASE, migration_package

from app.gateway.routers import ndt_library
from app.ndt.kb import corpus_store
from app.ndt.kb.retrieval import read_evidence, search_standards
from app.ndt.kb.schemas import EvidenceRead, StandardsSearch
from deerflow.config.paths import Paths

PUBLIC = "/api/ndt/library/public"
RELEASE = f"{PUBLIC}/standards-corpus"
RECALL = f"{PUBLIC}/standards-recall"
ADMIN = {"X-Test-Role": "admin"}
QUERY = {"query": PHRASE, "standard_number": NUMBER, "strategy": "keyword", "statuses": ["current", "unknown"]}


def _client(tmp_path, monkeypatch):
    paths = Paths(tmp_path / "runtime")
    monkeypatch.setattr(ndt_library, "get_paths", lambda: paths)
    monkeypatch.setattr(corpus_store, "get_paths", lambda: paths)
    app = FastAPI()

    @app.middleware("http")
    async def install_test_identity(request, call_next):
        if role := request.headers.get("X-Test-Role"):
            request.state.user = SimpleNamespace(id=f"test-{role}", system_role=role)
        return await call_next(request)

    app.include_router(ndt_library.router)
    return TestClient(app)


def _ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def test_release_api_publishes_searchable_snippets_and_rolls_back(tmp_path, monkeypatch):
    digest, package = migration_package(tmp_path, "api-first-release")
    with _client(tmp_path, monkeypatch) as client:
        assert _ok(client.get(f"{RELEASE}/versions", headers=ADMIN))["active_digest"] is None
        stage = _ok(client.post(
            f"{RELEASE}/stage", params={"sha256": digest}, content=package.read_bytes(),
            headers={**ADMIN, "Content-Type": "application/zip"},
        ))
        assert stage["database_sha256"] == digest and stage["activates"] is False
        assert _ok(client.post(RECALL, json=QUERY, headers=ADMIN))["results"] == []

        catalog = _ok(client.get(RELEASE, params={"sha256": digest}, headers=ADMIN))
        assert catalog["documents"]
        revision = catalog["revision"]
        for doc in catalog["documents"]:
            _ok(client.patch(
                f"{RELEASE}/{doc['document_id']}/policy", params={"sha256": digest},
                headers={**ADMIN, "Idempotency-Key": f"license-{doc['document_id']}"},
                json={
                    "permissions": {"authorization_source": "synthetic API test", "external_model": True},
                    "expected_version": revision,
                },
            ))
            revision = _ok(client.get(RELEASE, params={"sha256": digest}, headers=ADMIN))["revision"]

        candidate = {"candidate_digest": digest}
        preview = _ok(client.post(f"{RELEASE}/diff", json=candidate, headers=ADMIN))
        expected = {**candidate, "expected_version": preview["expected_version"]}
        assert client.post(f"{RELEASE}/activate", json=expected, headers={**ADMIN, "Idempotency-Key": "unaccepted"}).status_code == 403
        indexed = _ok(client.post(f"{RELEASE}/index", json=candidate, headers=ADMIN))
        assert indexed["vectors"] > 0
        accepted = _ok(client.post(
            f"{RELEASE}/accept", json={**expected, "preview_sha256": preview["preview_id"]},
            headers={**ADMIN, "Idempotency-Key": "accept"},
        ))
        assert _ok(client.post(RECALL, json=QUERY, headers=ADMIN))["results"] == []

        activated = _ok(client.post(
            f"{RELEASE}/activate", json={**candidate, "expected_version": accepted["revision"]},
            headers={**ADMIN, "Idempotency-Key": "activate"},
        ))
        assert activated["active_digest"] == digest
        recall = _ok(client.post(RECALL, json=QUERY, headers=ADMIN))
        match = next(hit for hit in recall["results"] if PHRASE in hit["snippet"])
        assert match["reference"]["revision"] == digest
        assert match["page"] == 7
        read = _ok(client.post(f"{RECALL}/evidence", json=match["reference"], headers=ADMIN))
        assert read["content"] == ORIGINAL
        assert read["location"]["page"] == match["page"]
        assert read["location"]["printed_page_label"] == "5"

        for headers, status in (({}, 401), ({"X-Test-Role": "user"}, 403)):
            assert client.get(f"{RELEASE}/versions", headers=headers).status_code == status
            assert client.post(RECALL, json=QUERY, headers=headers).status_code == status
            assert client.post(f"{RECALL}/evidence", json=match["reference"], headers=headers).status_code == status
            assert client.post(
                f"{RELEASE}/stage", params={"sha256": digest}, content=b"not a package",
                headers={**headers, "Content-Type": "application/zip"},
            ).status_code == status

        with pytest.raises(PermissionError, match="请先检索取得证据引用"):
            read_evidence("member", EvidenceRead(reference=match["reference"], purpose="external_model"))
        business = search_standards("member", StandardsSearch(
            query=PHRASE, scope="public", standard_number=NUMBER, statuses=["unknown"], purpose="external_model",
        ))
        hit = next(item for item in business["results"] if item["content"] == ORIGINAL)
        assert business["generations"]["public_corpus"] == hit["reference"]["generation"]
        assert hit["reference"]["revision"] == digest
        evidence = EvidenceRead(reference=hit["reference"], purpose="external_model")
        assert read_evidence("member", evidence)["content"] == ORIGINAL
        with pytest.raises(PermissionError, match="请先检索取得证据引用"):
            read_evidence("another-member", evidence)

        rolled_back = _ok(client.post(
            f"{RELEASE}/rollback", json={"candidate_digest": None, "expected_version": activated["revision"]},
            headers={**ADMIN, "Idempotency-Key": "rollback"},
        ))
        assert rolled_back["active_digest"] is None
        assert _ok(client.post(RECALL, json=QUERY, headers=ADMIN))["results"] == []
        assert PHRASE in _ok(client.post(f"{RECALL}/evidence", json=match["reference"], headers=ADMIN))["content"]
