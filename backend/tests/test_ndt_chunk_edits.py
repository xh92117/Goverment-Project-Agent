"""Synthetic chunk editing, immutable evidence and authorization checks."""
import pytest
from pydantic import ValidationError

from app.ndt.kb.chunk_edits import preview_adjustment, start_adjustment
from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import ChunkAdjustment, ChunkBuild, LibraryReference, LibrarySearch, Permissions, PolicyPatch
from deerflow.knowledge.generations import GenerationConflict
from test_ndt_library import activate, build, library, request  # noqa: F401


def adjustment(library):
    generation = build(library, request(library))
    doc = library.documents(generation)[0]
    hits = library.structure(doc["document_id"], generation)["results"]
    body = ChunkAdjustment(generation=generation, revision=doc["revision"], expected_version=0,
                           chunks=[{"anchor": hit["reference"]["anchor"], "title": hit["location"]["title"], "text": hit["content"]} for hit in hits])
    return doc, body, hits


def save(library, doc, body, key="adjust"):
    preview = preview_adjustment(library, doc["document_id"], body)
    start = ChunkBuild(preview_id=preview["preview_id"], request=body)
    job = start_adjustment(library, doc["document_id"], start, key)
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "testable", library.job(job["id"])
    return library.job(job["id"])["result"]["generation"], start, job


def test_edit_add_disable_retains_old_evidence(library):
    doc, body, hits = adjustment(library)
    body.chunks[0].text = "人工校订检测正文。"
    body.chunks[1].enabled = False
    body.chunks.append(type(body.chunks[0])(title="新补充", text="新增检测说明。"))
    new, start, job = save(library, doc, body)
    assert library.store.state()["active"] is None
    current = library.documents(new)[0]
    assert (current["chunk_count"], current["enabled_chunk_count"], current["edited_chunk_count"]) == (3, 2, 2)
    assert current["revision"] != doc["revision"]
    old_ref = LibraryReference.model_validate(hits[0]["reference"])
    assert library.read(old_ref, require_grant=False)["content"] == hits[0]["content"]
    assert library.search(LibrarySearch(query="限值"), generation=new, testing=True)["count"] == 0
    candidate = library.search(LibrarySearch(query="校订"), generation=new, testing=True)["results"][0]
    assert candidate["kind"] == "curated_knowledge"
    assert "manually_edited_chunk" in candidate["warnings"]
    with pytest.raises(PermissionError):
        library.read(LibraryReference.model_validate(candidate["reference"]))
    activate(library, new)
    assert start_adjustment(library, doc["document_id"], start, "adjust")["id"] == job["id"]
    assert library.search(LibrarySearch(query="校订"))["count"] == 1
    with pytest.raises(GenerationConflict):
        preview_adjustment(library, doc["document_id"], body)


def test_split_merge_rechunk_and_provenance(library):
    doc, body, hits = adjustment(library)
    anchors = [item.anchor for item in body.chunks]
    body.chunks = [type(body.chunks[0])(anchor=anchors[0], source_anchors=anchors, title="合并章节",
                                      text="\n\n".join(item.text for item in body.chunks))]
    preview = preview_adjustment(library, doc["document_id"], body)
    assert len(preview["files"][0]["blocks"]) == 1
    assert len(preview["files"][0]["blocks"][0]["source_references"]) == 2
    body.rechunk = True
    preview = preview_adjustment(library, doc["document_id"], body)
    assert len(preview["files"][0]["blocks"]) == 2
    new, _, _ = save(library, doc, body)
    assert library.documents(new)[0]["chunk_count"] == 2


def test_scope_source_revocation_and_preview_validation(library):
    doc, body, _ = adjustment(library)
    with pytest.raises((KeyError, FileNotFoundError, ValueError)):
        preview_adjustment(LibraryService("owner-b", "private"), doc["document_id"], body)
    invalid = body.model_copy(deep=True)
    invalid.chunks[0].source_anchors = ["foreign-anchor"]
    with pytest.raises(ValueError, match="来源"):
        preview_adjustment(library, doc["document_id"], invalid)
    invalid = body.model_copy(deep=True)
    invalid.chunks.pop()
    with pytest.raises(ValueError, match="丢弃"):
        preview_adjustment(library, doc["document_id"], invalid)
    preview = preview_adjustment(library, doc["document_id"], body)
    changed = body.model_copy(deep=True)
    changed.chunks[0].text += "改动"
    with pytest.raises(GenerationConflict, match="预览"):
        start_adjustment(library, doc["document_id"], ChunkBuild(preview_id=preview["preview_id"], request=changed), "bad-preview")
    job = start_adjustment(library, doc["document_id"], ChunkBuild(preview_id=preview["preview_id"], request=body), "queued")
    library.policy(doc["document_id"], PolicyPatch(permissions=Permissions(authorization_source="revoked", store_full_text=False), expected_version=0), "revoke")
    library.run(job["id"])
    assert library.job(job["id"])["state"] == "failed"
    body.expected_version = 1
    with pytest.raises(PermissionError):
        preview_adjustment(library, doc["document_id"], body)


def test_retry_and_template_confirmation(library):
    doc, body, _ = adjustment(library)
    preview = preview_adjustment(library, doc["document_id"], body)
    job = start_adjustment(library, doc["document_id"], ChunkBuild(preview_id=preview["preview_id"], request=body), "cancel")
    library.cancel(job["id"])
    retry = library.retry(job["id"], "retry")
    library.run(retry["id"])
    assert library.job(retry["id"])["state"] == "testable"
    generation = build(library, request(library, "# 项目信息\n项目：{{项目名称}}", method="wiki", document_type="report_template", confirmed=True), "wiki")
    doc = library.documents(generation)[0]
    hits = library.structure(doc["document_id"], generation)["results"]
    body = ChunkAdjustment(generation=generation, revision=doc["revision"], expected_version=0,
                           chunks=[{"anchor": hit["reference"]["anchor"], "title": hit["location"]["title"], "text": hit["content"]} for hit in hits])
    preview = preview_adjustment(library, doc["document_id"], body)
    with pytest.raises(ValueError, match="确认模板"):
        start_adjustment(library, doc["document_id"], ChunkBuild(preview_id=preview["preview_id"], request=body), "template")
    body.confirm_template = True
    save(library, doc, body, "template")


def test_blank_chunks_rejected():
    with pytest.raises(ValidationError):
        ChunkAdjustment(generation="gen_" + "a" * 32, revision="b" * 64, expected_version=0,
                        chunks=[{"title": "x", "text": "  \n"}])


def test_chunk_http_authorization_and_candidate(library, monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.gateway.routers import ndt_library

    doc, body, _ = adjustment(library)
    identity = {"id": "owner-a", "system_role": "user"}
    monkeypatch.setattr(ndt_library, "get_effective_user_id", lambda: identity["id"])
    app = FastAPI()

    @app.middleware("http")
    async def user_context(request, call_next):
        request.state.user = SimpleNamespace(**identity)
        return await call_next(request)

    app.include_router(ndt_library.router)
    path = f"/api/ndt/library/private/documents/{doc['document_id']}/chunks"
    with TestClient(app) as client:
        payload = body.model_dump(mode="json")
        assert client.post(path.replace("/private/", "/public/") + "/preview", json=payload).status_code == 403
        assert client.post(path + "/preview", json={**payload, "owner": "owner-b"}).status_code == 422
        identity["id"] = "owner-b"
        assert client.post(path + "/preview", json=payload).status_code in {400, 404}
        identity["id"] = "owner-a"
        result = client.post(path + "/preview", json=payload)
        assert result.status_code == 200, result.text
        job = client.post(path + "/builds", json={"preview_id": result.json()["preview_id"], "request": payload}, headers={"Idempotency-Key": "http-adjust"})
        assert job.status_code == 200, job.text
        assert library.job(job.json()["id"])["state"] == "testable"
        assert library.store.state()["active"] is None
