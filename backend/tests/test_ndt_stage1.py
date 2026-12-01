"""Phase 1 NDT contract, ownership, concurrency, and migration coverage."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import event, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from app.gateway.project_store import ProjectStore
from app.gateway.routers import ndt_projects, projects
from app.ndt.migrations import NdtSchemaCompatibilityError, plan_schema, upgrade_schema
from app.ndt.models import (
    NdtAnalysisAttemptRow,
    NdtAnalysisRequestRow,
    NdtAnalysisResultRow,
    NdtBase,
    NdtDeliverableRow,
)
from app.ndt.repositories import NdtRepository, NdtRepositoryError
from app.ndt.schemas import NdtProjectCreateRequest, project_registered_inputs
from app.ndt.services import NdtProjectService
from deerflow.config.paths import Paths


def _engine(path: Path) -> AsyncEngine:
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")

    @event.listens_for(engine.sync_engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
        finally:
            cursor.close()

    return engine


class _GatewayFixture:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.current_owner = {"id": "owner-a"}
        self.paths = Paths(tmp_path)
        self.engine = _engine(tmp_path / "ndt.db")
        asyncio.run(upgrade_schema(self.engine))
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)

        def project_store(owner_user_id: str) -> ProjectStore:
            return ProjectStore(
                owner_id=owner_user_id,
                paths=self.paths,
                strict_user_context=False,
                workspace_root_factory=lambda: tmp_path / "workspace",
            )

        def service() -> NdtProjectService:
            owner_user_id = self.current_owner["id"]
            return NdtProjectService(
                owner_user_id=owner_user_id,
                repository=NdtRepository(self.session_factory),
                project_store=project_store(owner_user_id),
            )

        monkeypatch.setattr(projects, "get_paths", lambda: self.paths)
        monkeypatch.setattr(projects, "get_effective_user_id", lambda: self.current_owner["id"])
        monkeypatch.setattr(ndt_projects, "get_ndt_service", service)
        monkeypatch.setattr("app.ndt.services.get_session_factory", lambda: self.session_factory)

        app = FastAPI()
        app.include_router(projects.router)
        app.include_router(ndt_projects.router)
        self.client = TestClient(app)

    def close(self) -> None:
        self.client.close()
        asyncio.run(self.engine.dispose())


@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    fixture = _GatewayFixture(tmp_path, monkeypatch)
    try:
        yield fixture
    finally:
        fixture.close()


def _project_body(name: str = "冲击回波项目") -> dict:
    return {
        "name": name,
        "project_id": "ndt-project",
        "metadata": {"schema_version": "1.0.0", "method": "impact_echo"},
    }


def test_project_registration_provenance_uses_schema_and_explicit_inputs():
    legacy = NdtProjectCreateRequest.model_validate(_project_body())
    assert legacy.metadata.model_dump() == _project_body()["metadata"]
    assert project_registered_inputs(legacy.metadata)["method"] == {"value": "impact_echo", "origin": "legacy"}

    pending = {"schema_version": "1.1.0", "method": None}
    request = NdtProjectCreateRequest.model_validate({**_project_body(), "metadata": pending})
    assert project_registered_inputs(request.metadata) == {
        "method": {"value": None, "origin": "unset"},
        "specimen_ids": {"values": None, "origin": "unset"},
    }
    declared = {**pending, "method": "low_strain", "specimen_ids": ["DEMO-P01", "DEMO-P02"]}
    request = NdtProjectCreateRequest.model_validate({**_project_body(), "metadata": declared})
    assert project_registered_inputs(request.metadata) == {
        "method": {"value": "low_strain", "origin": "confirmed"},
        "specimen_ids": {"values": ["DEMO-P01", "DEMO-P02"], "origin": "confirmed"},
    }
    for invalid in (
        {**declared, "specimen_ids": ["DUP", "DUP"]},
        {**declared, "specimen_ids": ["  "]},
        {**declared, "method_origin": "confirmed"},
        {**declared, "method": "vendor_software"},
    ):
        with pytest.raises(ValidationError):
            NdtProjectCreateRequest.model_validate({**_project_body(), "metadata": invalid})


def test_project_registration_versions_and_generic_mutation_guard(gateway, monkeypatch):
    monkeypatch.setenv("NDT_LEGACY_ENABLED", "true")
    client = gateway.client
    projects_url = "/api/ndt/projects"
    url = projects_url + "/ndt-project"
    registration = {"schema_version": "1.1.0", "method": "low_strain", "specimen_ids": ["DEMO-P01"]}
    created = client.post(projects_url, json={**_project_body(), "metadata": registration}, headers={"Idempotency-Key": "low-strain"})
    assert created.status_code == 200, created.text
    assert created.json()["type"] == "ndt"
    assert created.json()["metadata"] == registration
    assert client.patch("/api/projects/ndt-project", json={"name": "Bypass"}).status_code == 409
    forged = client.post("/api/projects", json={"name": "Bypass", "project_id": "bypass", "type": "ndt"})
    assert forged.status_code == 409

    draft = client.post(url + "/deliverables", json={"kind": "plan", "title": "Plan", "content": "draft"}, headers={"Idempotency-Key": "registered-plan"})
    assert draft.status_code == 200, draft.text
    versions_url = f'/api/ndt/deliverables/{draft.json()["deliverable_id"]}/versions'
    before = client.get(versions_url).json()[0]
    assert before["project_facts_snapshot"]["registered_inputs"]["specimen_ids"]["values"] == ["DEMO-P01"]

    patched = client.patch(url, json={"metadata": {**registration, "method": None}, "expected_version": 1}, headers={"Idempotency-Key": "set-pending"})
    assert patched.status_code == 200, patched.text
    assert patched.json()["type"] == "ndt"
    assert patched.json()["metadata"]["method"] is None
    assert client.get(versions_url).json()[0]["project_facts_snapshot"] == before["project_facts_snapshot"]
    downgrade = client.patch(url, json={"metadata": _project_body()["metadata"], "expected_version": 2}, headers={"Idempotency-Key": "old-client"})
    assert downgrade.status_code == 409

    gateway.current_owner["id"] = "owner-b"
    assert client.get(url).status_code == 404
    legacy = client.post(projects_url, json=_project_body(), headers={"Idempotency-Key": "legacy-project"})
    assert legacy.status_code == 200, legacy.text
    upgraded = client.patch(url, json={"metadata": registration, "expected_version": 1}, headers={"Idempotency-Key": "confirm-legacy"})
    assert upgraded.status_code == 200, upgraded.text
    assert upgraded.json()["type"] == "ndt-impact-echo"
    assert upgraded.json()["metadata"] == registration


def test_ndt_http_owner_matrix_bypass_and_concurrency(gateway: _GatewayFixture, monkeypatch):
    monkeypatch.setenv("NDT_LEGACY_ENABLED", "true")
    client = gateway.client
    created = client.post("/api/ndt/projects", headers={"Idempotency-Key": "project-key"}, json=_project_body())
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "draft"
    assert created.json()["version"] == 1

    replayed = client.post("/api/ndt/projects", headers={"Idempotency-Key": "project-key"}, json=_project_body())
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["project_id"] == "ndt-project"

    forged_owner = client.post(
        "/api/ndt/projects",
        headers={"Idempotency-Key": "forged-owner"},
        json={**_project_body("不应创建"), "project_id": "forged", "owner_user_id": "owner-b"},
    )
    assert forged_owner.status_code == 422
    legacy_ndt_create = client.post(
        "/api/projects",
        json={"name": "绕过创建", "project_id": "legacy-ndt", "type": "ndt-impact-echo"},
    )
    assert legacy_ndt_create.status_code == 409

    gateway.current_owner["id"] = "owner-b"
    assert client.get("/api/ndt/projects").json() == []
    assert client.get("/api/ndt/projects/ndt-project").status_code == 404

    # An administrator identity is still another private-object owner; it
    # cannot gain access solely through its system role or a guessed ID.
    gateway.current_owner["id"] = "admin-user"
    assert client.get("/api/ndt/projects/ndt-project").status_code == 404

    gateway.current_owner["id"] = "owner-a"
    legacy_patch = client.patch("/api/projects/ndt-project", json={"metadata": {"method": "forged"}})
    assert legacy_patch.status_code == 409, legacy_patch.text
    authoritative = client.get("/api/ndt/projects/ndt-project")
    assert authoritative.status_code == 200
    assert authoritative.json()["metadata"] == {"schema_version": "1.0.0", "method": "impact_echo"}

    updated = client.patch(
        "/api/ndt/projects/ndt-project",
        headers={"Idempotency-Key": "project-patch-key"},
        json={"expected_version": 1, "name": "已更新"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["version"] == 2
    replayed_update = client.patch(
        "/api/ndt/projects/ndt-project",
        headers={"Idempotency-Key": "project-patch-key"},
        json={"expected_version": 1, "name": "已更新"},
    )
    assert replayed_update.status_code == 200
    assert replayed_update.json()["version"] == 2
    original_create_replay = client.post(
        "/api/ndt/projects",
        headers={"Idempotency-Key": "project-key"},
        json=_project_body(),
    )
    assert original_create_replay.status_code == 200
    assert original_create_replay.json()["name"] == "冲击回波项目"
    assert original_create_replay.json()["version"] == 1
    long_project_id = "p" * 100
    long_id_create = client.post(
        "/api/ndt/projects",
        headers={"Idempotency-Key": "long-project-key"},
        json={**_project_body("长标识项目"), "project_id": long_project_id},
    )
    assert long_id_create.status_code == 200, long_id_create.text
    assert long_id_create.json()["project_id"] == long_project_id
    stale = client.patch(
        "/api/ndt/projects/ndt-project",
        headers={"Idempotency-Key": "project-stale-key"},
        json={"expected_version": 1, "name": "过期修改"},
    )
    assert stale.status_code == 409

    # Legacy deletion would otherwise leave a profile that could be hijacked
    # by recreating the tenant-local legacy Project ID.
    assert client.delete("/api/projects/ndt-project").status_code == 409


def test_ndt_deliverable_versions_idempotency_and_owner_scope(gateway: _GatewayFixture):
    client = gateway.client
    assert client.post("/api/ndt/projects", headers={"Idempotency-Key": "project-key"}, json=_project_body()).status_code == 200

    payload = {"kind": "report", "title": "报告草稿", "content": "v1"}
    created = client.post(
        "/api/ndt/projects/ndt-project/deliverables",
        headers={"Idempotency-Key": "deliverable-key"},
        json=payload,
    )
    assert created.status_code == 200, created.text
    deliverable_id = created.json()["deliverable_id"]

    replay = client.post(
        "/api/ndt/projects/ndt-project/deliverables",
        headers={"Idempotency-Key": "deliverable-key"},
        json=payload,
    )
    assert replay.status_code == 200
    assert replay.json()["deliverable_id"] == deliverable_id
    conflicting_replay = client.post(
        "/api/ndt/projects/ndt-project/deliverables",
        headers={"Idempotency-Key": "deliverable-key"},
        json={**payload, "content": "different"},
    )
    assert conflicting_replay.status_code == 409

    patched = client.patch(
        f"/api/ndt/deliverables/{deliverable_id}",
        headers={"Idempotency-Key": "deliverable-patch-key"},
        json={"expected_version": 1, "content": "v2"},
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["version"] == 2
    original_create_replay = client.post(
        "/api/ndt/projects/ndt-project/deliverables",
        headers={"Idempotency-Key": "deliverable-key"},
        json=payload,
    )
    assert original_create_replay.status_code == 200
    assert original_create_replay.json()["content"] == "v1"
    assert original_create_replay.json()["version"] == 1
    assert (
        client.patch(
            f"/api/ndt/deliverables/{deliverable_id}",
            headers={"Idempotency-Key": "deliverable-stale-key"},
            json={"expected_version": 1, "content": "stale"},
        ).status_code
        == 409
    )

    snapshot = client.post(
        f"/api/ndt/deliverables/{deliverable_id}/versions",
        headers={"Idempotency-Key": "snapshot-key"},
        json={"expected_version": 2},
    )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["version"] == 3
    versions = client.get(f"/api/ndt/deliverables/{deliverable_id}/versions")
    assert versions.status_code == 200
    assert [item["version"] for item in versions.json()] == [3, 2, 1]

    gateway.current_owner["id"] = "owner-b"
    assert client.get(f"/api/ndt/deliverables/{deliverable_id}").status_code == 404
    assert client.get(f"/api/ndt/deliverables/{deliverable_id}/versions/{snapshot.json()['version_id']}").status_code == 404


def test_ndt_project_create_recovers_after_filesystem_commit(gateway: _GatewayFixture, monkeypatch):
    original_finalize = NdtRepository.finalize_project_create_intent
    failed_once = False

    async def fail_after_filesystem_once(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise RuntimeError("simulated process loss after filesystem commit")
        return await original_finalize(self, *args, **kwargs)

    monkeypatch.setattr(NdtRepository, "finalize_project_create_intent", fail_after_filesystem_once)
    body = {**_project_body("可恢复项目"), "project_id": "recoverable-project"}
    with pytest.raises(RuntimeError, match="simulated process loss"):
        gateway.client.post(
            "/api/ndt/projects",
            headers={"Idempotency-Key": "recoverable-create"},
            json=body,
        )

    repository = NdtRepository(gateway.session_factory)
    pending = asyncio.run(repository.get_idempotency("owner-a", "ndt.project.create", "recoverable-create"))
    assert pending is not None
    assert pending.state == "pending"
    assert pending.resource_id == "recoverable-project"
    assert asyncio.run(repository.get_project_profile("owner-a", "recoverable-project")) is None
    assert gateway.paths.user_projects_dir("owner-a").joinpath("recoverable-project", ".project.json").is_file()

    recovered = gateway.client.post(
        "/api/ndt/projects",
        headers={"Idempotency-Key": "recoverable-create"},
        json=body,
    )
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["project_id"] == "recoverable-project"
    assert recovered.json()["version"] == 1


def test_ndt_project_patch_recovers_after_identity_file_update(gateway: _GatewayFixture, monkeypatch):
    assert (
        gateway.client.post(
            "/api/ndt/projects",
            headers={"Idempotency-Key": "project-create"},
            json=_project_body(),
        ).status_code
        == 200
    )
    original_complete = NdtRepository._complete_in_session
    failed_once = False

    def fail_before_sql_commit(record, **kwargs):  # noqa: ANN001
        nonlocal failed_once
        original_complete(record, **kwargs)
        if kwargs["resource_kind"] == "project" and kwargs["resource_revision"] == 2 and not failed_once:
            failed_once = True
            raise RuntimeError("simulated process loss before SQL commit")

    monkeypatch.setattr(NdtRepository, "_complete_in_session", staticmethod(fail_before_sql_commit))
    patch_headers = {"Idempotency-Key": "project-update"}
    patch_body = {"expected_version": 1, "name": "恢复后的名称"}
    with pytest.raises(RuntimeError, match="simulated process loss"):
        gateway.client.patch("/api/ndt/projects/ndt-project", headers=patch_headers, json=patch_body)

    repository = NdtRepository(gateway.session_factory)
    profile = asyncio.run(repository.get_project_profile("owner-a", "ndt-project"))
    assert profile is not None and profile.revision == 1
    assert asyncio.run(repository.get_idempotency("owner-a", "ndt.project.update", "project-update")) is None
    assert (
        ProjectStore(
            owner_id="owner-a",
            paths=gateway.paths,
            strict_user_context=False,
            workspace_root_factory=Path.cwd,
        )
        .get_owned("ndt-project")
        .name
        == "恢复后的名称"
    )

    recovered = gateway.client.patch("/api/ndt/projects/ndt-project", headers=patch_headers, json=patch_body)
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["name"] == "恢复后的名称"
    assert recovered.json()["version"] == 2


def test_project_store_atomic_replace_preserves_previous_metadata(tmp_path, monkeypatch):
    store = ProjectStore(
        owner_id="owner-a",
        paths=Paths(tmp_path),
        strict_user_context=False,
        workspace_root_factory=lambda: tmp_path / "workspace",
    )
    project = store.create_owned(name="before", project_id="atomic-project")
    metadata_path = store.project_meta_path(project.project_id)
    before = metadata_path.read_text(encoding="utf-8")

    def fail_replace(_source, _target):  # noqa: ANN001
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        store.patch_legacy_owned(project.project_id, name="after")
    assert metadata_path.read_text(encoding="utf-8") == before
    assert list(metadata_path.parent.glob(".p.*.tmp")) == []


@pytest.mark.anyio
async def test_ndt_sql_write_and_replay_commit_atomically(tmp_path):
    engine = _engine(tmp_path / "atomic.db")
    try:
        await upgrade_schema(engine)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = NdtRepository(session_factory)
        await repository.create_project_profile(
            "owner-a",
            "project-a",
            project_type="ndt-impact-echo",
            metadata_schema_version="1.0.0",
            metadata_json={"schema_version": "1.0.0", "method": "impact_echo"},
            status="draft",
        )

        def fail_response(_row, _version):  # noqa: ANN001
            raise RuntimeError("simulated failure before transaction commit")

        with pytest.raises(RuntimeError, match="simulated failure"):
            await repository.create_deliverable_idempotently(
                "owner-a",
                "project-a",
                deliverable_type="report",
                title="draft",
                content="v1",
                operation="ndt.deliverable.create",
                idempotency_key="atomic-key",
                request_hash="a" * 64,
                response_json_factory=fail_response,
            )
        assert await repository.list_deliverables("owner-a", "project-a") == []
        assert await repository.get_idempotency("owner-a", "ndt.deliverable.create", "atomic-key") is None

        first = await repository.create_deliverable_idempotently(
            "owner-a",
            "project-a",
            deliverable_type="report",
            title="draft",
            content="v1",
            operation="ndt.deliverable.create",
            idempotency_key="atomic-key",
            request_hash="a" * 64,
            response_json_factory=lambda row, version: {
                "deliverable_id": row.deliverable_id,
                "version_id": version.deliverable_version_id,
            },
        )
        replay = await repository.create_deliverable_idempotently(
            "owner-a",
            "project-a",
            deliverable_type="report",
            title="draft",
            content="v1",
            operation="ndt.deliverable.create",
            idempotency_key="atomic-key",
            request_hash="a" * 64,
            response_json_factory=lambda _row, _version: {"unexpected": True},
        )
        assert replay.outcome == "replayed"
        assert replay.response_json == first.response_json
        assert len(await repository.list_deliverables("owner-a", "project-a")) == 1

        second = await repository.create_deliverable_idempotently(
            "owner-a",
            "project-a",
            deliverable_type="plan",
            title="another draft",
            content="v1",
            operation="ndt.deliverable.create",
            idempotency_key="second-key",
            request_hash="b" * 64,
            response_json_factory=lambda row, version: {
                "deliverable_id": row.deliverable_id,
                "version_id": version.deliverable_version_id,
            },
        )
        assert first.row is not None and second.deliverable_version is not None
        with pytest.raises(IntegrityError):
            async with session_factory() as session:
                await session.execute(update(NdtDeliverableRow).where(NdtDeliverableRow.deliverable_id == first.row.deliverable_id).values(current_version_id=second.deliverable_version.deliverable_version_id))
                await session.commit()
    finally:
        await engine.dispose()


@pytest.mark.anyio
async def test_ndt_schema_upgrade_serializes_workers_and_rejects_lookalike_tables(tmp_path):
    shared_path = tmp_path / "concurrent.db"
    first_engine = _engine(shared_path)
    second_engine = _engine(shared_path)
    try:
        results = await asyncio.gather(upgrade_schema(first_engine), upgrade_schema(second_engine))
        created_counts = sorted(len(result.created_tables) for result in results)
        assert created_counts == [0, len(NdtBase.metadata.tables)]
    finally:
        await first_engine.dispose()
        await second_engine.dispose()

    incompatible_engine = _engine(tmp_path / "incompatible.db")
    try:
        async with incompatible_engine.begin() as connection:
            await connection.exec_driver_sql("CREATE TABLE ndt_project_profiles (owner_user_id VARCHAR(64) NOT NULL PRIMARY KEY)")
        with pytest.raises(NdtSchemaCompatibilityError, match="missing columns"):
            await upgrade_schema(incompatible_engine)
        after = await plan_schema(incompatible_engine)
        assert after.existing_tables == ("ndt_project_profiles",)
    finally:
        await incompatible_engine.dispose()


@pytest.mark.anyio
async def test_ndt_schema_dry_run_repeat_and_cross_project_dataset_rejection(tmp_path):
    engine = _engine(tmp_path / "schema.db")
    try:
        legacy_metadata = tmp_path / "legacy-project" / ".project.json"
        legacy_metadata.parent.mkdir()
        legacy_metadata.write_text('{"project_id":"legacy","metadata":{"keep":true}}', encoding="utf-8")
        legacy_before = legacy_metadata.read_text(encoding="utf-8")
        before = await plan_schema(engine)
        assert before.missing_tables
        dry_run = await upgrade_schema(engine, dry_run=True)
        assert dry_run.dry_run is True
        assert dry_run.created_tables == before.missing_tables

        first = await upgrade_schema(engine)
        assert first.created_tables == before.missing_tables
        second = await upgrade_schema(engine)
        assert second.created_tables == ()
        assert legacy_metadata.read_text(encoding="utf-8") == legacy_before

        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = NdtRepository(session_factory)
        await repository.create_project_profile(
            "owner-a",
            "project-a",
            project_type="ndt-impact-echo",
            metadata_schema_version="1.0.0",
            metadata_json={"schema_version": "1.0.0", "method": "impact_echo"},
            status="draft",
        )
        await repository.create_project_profile(
            "owner-a",
            "project-b",
            project_type="ndt-impact-echo",
            metadata_schema_version="1.0.0",
            metadata_json={"schema_version": "1.0.0", "method": "impact_echo"},
            status="draft",
        )
        await repository.create_artifact(
            "owner-a",
            "project-a",
            purpose="raw-input",
            artifact_schema_version="1.0.0",
            storage_key="controlled/raw-a",
            sha256="a" * 64,
            size_bytes=1,
            mime_type="application/octet-stream",
            artifact_id="artifact-a",
        )
        with pytest.raises(NdtRepositoryError):
            await repository.create_dataset(
                "owner-a",
                "project-b",
                raw_artifact_id="artifact-a",
                raw_sha256="a" * 64,
                source_format="csv",
                dataset_schema_version="1.0.0",
            )

        dataset = await repository.create_dataset(
            "owner-a",
            "project-a",
            raw_artifact_id="artifact-a",
            raw_sha256="a" * 64,
            source_format="csv",
            dataset_schema_version="1.0.0",
        )
        async with session_factory() as session:
            session.add_all(
                (
                    NdtAnalysisRequestRow(
                        analysis_id="analysis-a",
                        owner_user_id="owner-a",
                        project_id="project-a",
                        dataset_id=dataset.dataset_id,
                        dataset_revision=1,
                        raw_sha256="a" * 64,
                        recipe_id="impact-echo",
                        recipe_version="1",
                        payload_hash="a" * 64,
                    ),
                    NdtAnalysisRequestRow(
                        analysis_id="analysis-b",
                        owner_user_id="owner-a",
                        project_id="project-a",
                        dataset_id=dataset.dataset_id,
                        dataset_revision=1,
                        raw_sha256="a" * 64,
                        recipe_id="impact-echo",
                        recipe_version="1",
                        payload_hash="b" * 64,
                    ),
                )
            )
            await session.commit()
        async with session_factory() as session:
            session.add(
                NdtAnalysisAttemptRow(
                    attempt_id="attempt-b",
                    owner_user_id="owner-a",
                    project_id="project-a",
                    analysis_id="analysis-b",
                    attempt_number=1,
                )
            )
            await session.commit()
        with pytest.raises(IntegrityError):
            async with session_factory() as session:
                session.add(
                    NdtAnalysisResultRow(
                        result_id="result-a",
                        owner_user_id="owner-a",
                        project_id="project-a",
                        analysis_id="analysis-a",
                        attempt_id="attempt-b",
                        result_schema_version="1.0.0",
                        recipe_version="1",
                        result_hash="c" * 64,
                    )
                )
                await session.commit()
    finally:
        await engine.dispose()
