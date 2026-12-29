"""The management page can test the actual standards sources without changing them."""

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_ndt_corpus_review_fixes import CATALOG_ONLY, NUMBER, PHRASE, lookup, migrated, policy  # noqa: F401
from test_ndt_library import build, request as build_request
from test_ndt_library_audit_fixes import standard
from test_ndt_stage2 import publish, source

from app.gateway.routers import ndt_library
from app.ndt.kb.library_schemas import Permissions
from app.ndt.kb.service import StandardsService


def test_management_standards_recall_matches_business_and_preserves_permissions(migrated, monkeypatch):
    candidate = build(migrated, build_request(migrated, document_type="standard", standard=standard()))
    retained = StandardsService(owner=migrated.owner, scope="public", public_write=True)
    publish(retained, source(external_model=True, display=False))
    identity = {"id": migrated.owner, "system_role": "admin"}
    monkeypatch.setattr(ndt_library, "get_effective_user_id", lambda: identity["id"])
    app = FastAPI()

    @app.middleware("http")
    async def authenticate(request, call_next):
        request.state.user = SimpleNamespace(**identity)
        return await call_next(request)

    app.include_router(ndt_library.router)
    public = "/api/ndt/library/public/standards-recall"
    private = "/api/ndt/library/private/standards-recall"
    query = {"query": PHRASE, "standard_number": NUMBER, "statuses": ["current", "unknown"], "strategy": "keyword"}
    with TestClient(app) as client:
        versions = client.get("/api/ndt/library/public/standards-corpus/versions").json()
        result = client.post(public, json=query)
        assert result.status_code == 200, result.text
        result = result.json()
        assert result["generation"] is None
        assert result["corpus_generation"] and migrated.store.state()["active"] is None
        assert candidate in {item["id"] for item in migrated.store.list()}
        hit = result["results"][0]
        ref = hit["reference"]
        actual = lookup(migrated, query=PHRASE, standard_number=NUMBER)
        assert result["corpus_generation"] == actual["corpus_generation"]
        assert ref["revision"] == versions["active_digest"]
        assert hit["source"] == "corpus" and hit["status"] == "unknown"
        assert ref == actual["results"][0]["reference"]
        assert "content" not in hit
        assert client.post(public + "/evidence", json=ref).json()["content"] == actual["results"][0]["content"]
        assert client.post(private, json=query).json()["count"] == 0
        assert client.post(private + "/evidence", json=ref).status_code == 403
        legacy = client.post(public, json={"standard_number": "SYNTHETIC-IE:2026", "edition": "2026年版",
                                           "clause_number": "1.1", "strategy": "keyword"})
        assert legacy.status_code == 200, legacy.text
        legacy_hit, = legacy.json()["results"]
        assert legacy_hit["source"] == "legacy" and legacy_hit["title"] == "SYNTHETIC-IE"
        assert legacy_hit["locator"] == "1.1" and legacy_hit["page"] == 2 and "content" not in legacy_hit
        assert client.post(public + "/evidence", json=legacy_hit["reference"]).status_code == 403
        catalog = client.post(public, json={**query, "standard_number": CATALOG_ONLY}).json()
        assert catalog["count"] == 0
        assert catalog["corpus_retrieval"]["catalog_matches"][0]["availability"] == "catalog_only"
        identity["system_role"] = "user"
        assert client.post(public, json=query).status_code == 403
        identity["system_role"] = "admin"
        policy(migrated, permissions=Permissions(authorization_source="synthetic test", external_model=True, display=False))
        assert client.post(public, json=query).json()["count"] == 1
        assert client.post(public + "/evidence", json=ref).status_code == 403
        policy(migrated, permissions=Permissions(authorization_source="synthetic test", external_model=False))
        assert client.post(public, json=query).json()["count"] == 0
        corpus = "/api/ndt/library/public/standards-corpus/recall"
        assert client.post(corpus, json=query).json()["model_readiness"] == {
            "returned_documents": 1, "model_access_unavailable": 1, "standard_status_unverified": 1}
        assert "model_readiness" not in lookup(migrated, standard_number=NUMBER)
        identity["system_role"] = "user"
        assert client.post(corpus, json=query).status_code == 403
