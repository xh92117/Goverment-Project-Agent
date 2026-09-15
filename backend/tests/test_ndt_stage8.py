"""Candidate draft review/export behavior; no synthetic engineering acceptance."""

import asyncio
import hashlib
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from sqlalchemy import update
from test_ndt_stage1 import _GatewayFixture, _project_body

from app.gateway.routers import ndt_projects
from app.ndt.models import NdtDeliverableRow, NdtDeliverableVersionRow
from deerflow.runtime.user_context import reset_current_user, set_current_user


@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    fixture = _GatewayFixture(tmp_path, monkeypatch)

    @fixture.client.app.middleware("http")
    async def identity(request, call_next):
        token = set_current_user(SimpleNamespace(id=fixture.current_owner["id"]))
        try:
            return await call_next(request)
        finally:
            reset_current_user(token)

    assert fixture.client.post("/api/ndt/projects", json=_project_body(), headers={"Idempotency-Key": "project"}).status_code == 200
    try:
        yield fixture
    finally:
        fixture.close()


def candidate(gateway, kind="report"):
    response = gateway.client.post("/api/ndt/projects/ndt-project/deliverables/candidate", json={"kind": kind}, headers={"Idempotency-Key": kind})
    assert response.status_code == 200, response.text
    base = f"/api/ndt/deliverables/{response.json()['deliverable_id']}"
    version = gateway.client.get(base + "/versions").json()[0]
    return base, {"expected_version": 1, "version_id": version["version_id"], "content_hash": version["content_hash"], "findings": "设备校准材料待补充。"}


def test_review_replay_version_conflict_and_edit_invalidation(gateway):
    base, body = candidate(gateway)
    reviewed = gateway.client.post(base + "/review", json=body, headers={"Idempotency-Key": "review"})
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["reviewer_id"] == "owner-a"
    assert reviewed.json()["version"] == 2
    assert gateway.client.post(base + "/review", json=body, headers={"Idempotency-Key": "review"}).json() == reviewed.json()
    assert gateway.client.post(base + "/review", json={**body, "findings": "changed"}, headers={"Idempotency-Key": "review"}).status_code == 409
    assert gateway.client.post(base + "/review", json=body, headers={"Idempotency-Key": "stale"}).status_code == 409
    assert gateway.client.patch(base, json={"expected_version": 1, "content": "stale"}, headers={"Idempotency-Key": "stale-edit"}).status_code == 409
    ready = gateway.client.get(base + "/readiness").json()
    assert len(ready["current_reviews"]) == 1
    changed = gateway.client.patch(base, json={"expected_version": 2, "content": "新草稿"}, headers={"Idempotency-Key": "edit"})
    assert changed.status_code == 200, changed.text
    ready = gateway.client.get(base + "/readiness").json()
    assert ready["current_reviews"] == [] and len(ready["reviews"]) == 1
    assert len(gateway.client.get(base + "/versions").json()) == 2
    assert gateway.client.get(base + f"/versions/{body['version_id']}").json()["content_hash"] == body["content_hash"]
    for action in ("approve", "finalize"):
        denied = gateway.client.post(base + "/" + action, json={"expected_version": 3}, headers={"Idempotency-Key": action})
        assert denied.status_code == 409 and denied.json()["detail"]["code"] == "ndt_materials_required"
    assert gateway.client.get(base).json()["status"] == "draft"


@pytest.mark.parametrize("kind", ["plan", "report"])
def test_candidate_export_is_frozen_and_owner_scoped(gateway, kind, tmp_path, monkeypatch):
    base, body = candidate(gateway, kind)
    url = base + f"/versions/{body['version_id']}/export"
    markdown = gateway.client.get(url)
    assert markdown.status_code == 200 and "未经批准" in markdown.text and "待确认" in markdown.text
    assert markdown.headers["X-Content-SHA256"] == hashlib.sha256(markdown.content).hexdigest()
    document = gateway.client.get(url, params={"format": "docx"})
    assert document.status_code == 200
    with ZipFile(BytesIO(document.content)) as archive:
        xml = archive.read("word/document.xml").decode()
        assert "草稿" in xml and "批准人" in xml and "<w:tbl>" in xml
        assert not any(name.startswith("word/media/") for name in archive.namelist())
    assert gateway.client.patch(base, json={"expected_version": 1, "title": "changed", "content": "new"}, headers={"Idempotency-Key": "edit"}).status_code == 200
    assert gateway.client.get(url).content == markdown.content
    for owner in ("owner-b", "admin-user"):
        gateway.current_owner["id"] = owner
        assert gateway.client.get(url).status_code == 404
        assert gateway.client.get(base + "/readiness").status_code == 404
        assert gateway.client.post(base + "/review", json=body, headers={"Idempotency-Key": "foreign"}).status_code == 404
        assert gateway.client.post(base + "/approve", json={"expected_version": 1}, headers={"Idempotency-Key": "foreign"}).status_code == 404


def test_export_never_resolves_images_and_failure_preserves_draft(gateway, monkeypatch):
    base, body = candidate(gateway)
    response = gateway.client.patch(base, json={"expected_version": 1, "content": "![secret](C:/private.png)\n\n![evidence](evidence://private/img)"}, headers={"Idempotency-Key": "images"})
    assert response.status_code == 200
    versions = gateway.client.get(base + "/versions").json()
    latest = max(versions, key=lambda value: value["version"])
    url = base + f"/versions/{latest['version_id']}/export?format=docx"

    def forbidden(*args, **kwargs):
        raise AssertionError("image lookup must not occur")

    monkeypatch.setattr("app.gateway.docx_export._resolve_image_path", forbidden)
    monkeypatch.setattr("app.gateway.docx_export._resolve_evidence_image_path", forbidden)
    assert gateway.client.get(url).status_code == 200
    before = gateway.client.get(base).json()
    monkeypatch.setattr(ndt_projects, "build_markdown_docx", forbidden)
    with pytest.raises(AssertionError, match="image lookup must not occur"):
        gateway.client.get(url)
    assert gateway.client.get(base).json() == before


def test_review_hash_and_concurrent_edit(gateway):
    base, body = candidate(gateway)
    assert gateway.client.post(base + "/review", json={**body, "content_hash": "0" * 64}, headers={"Idempotency-Key": "hash"}).status_code == 409
    assert gateway.client.post(base + "/review", json={**body, "reviewer_id": "someone"}, headers={"Idempotency-Key": "forge"}).status_code == 422
    with ThreadPoolExecutor(max_workers=2) as pool:
        review = pool.submit(gateway.client.post, base + "/review", json=body, headers={"Idempotency-Key": "race-review"})
        edit = pool.submit(gateway.client.patch, base, json={"expected_version": 1, "content": "new"}, headers={"Idempotency-Key": "race-edit"})
        assert sorted([review.result().status_code, edit.result().status_code]) == [200, 409]


def test_tamper_detection_and_final_cannot_be_overwritten(gateway):
    base, body = candidate(gateway)

    async def mutate(model, values):
        async with gateway.session_factory() as session:
            await session.execute(update(model).values(**values))
            await session.commit()

    asyncio.run(mutate(NdtDeliverableVersionRow, {"content": "tampered"}))
    assert gateway.client.get(base + f"/versions/{body['version_id']}/export").status_code == 409
    assert gateway.client.post(base + "/review", json=body, headers={"Idempotency-Key": "tampered"}).status_code == 409
    asyncio.run(mutate(NdtDeliverableRow, {"status": "final"}))
    assert gateway.client.patch(base, json={"expected_version": 1, "content": "overwrite"}, headers={"Idempotency-Key": "final-edit"}).status_code == 409
    assert gateway.client.post(base + "/versions", json={"expected_version": 1}, headers={"Idempotency-Key": "final-version"}).status_code == 409


def test_review_requires_real_identity_even_without_auth_middleware(gateway, monkeypatch):
    base, body = candidate(gateway)
    monkeypatch.setattr(ndt_projects, "get_current_user", lambda: None)
    assert gateway.client.post(base + "/review", json=body, headers={"Idempotency-Key": "anonymous"}).status_code == 401
    for action in ("approve", "finalize"):
        assert gateway.client.post(base + "/" + action, json={"expected_version": 1}, headers={"Idempotency-Key": action}).status_code == 401
    assert gateway.client.get(base + "/readiness").json()["reviews"] == []
