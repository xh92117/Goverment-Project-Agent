"""Raw intake isolation, immutable snapshots, retries and storage failures."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import stat
import subprocess
import sys

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from test_ndt_stage1 import _GatewayFixture, _project_body

from app.gateway.routers import ndt_datasets
from app.ndt.datasets import DatasetService, DatasetTooLargeError
from app.ndt.repositories import NdtRepository


@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    fixture = _GatewayFixture(tmp_path, monkeypatch)

    def service():
        from app.gateway.routers.ndt_projects import get_ndt_service

        return DatasetService(owner=fixture.current_owner["id"], repository=NdtRepository(fixture.session_factory), projects=get_ndt_service(), paths=fixture.paths, max_file_bytes=1024)

    monkeypatch.setattr(ndt_datasets, "get_dataset_service", service)
    fixture.client.app.include_router(ndt_datasets.router)
    assert fixture.client.post("/api/ndt/projects", json=_project_body(), headers={"Idempotency-Key": "project"}).status_code == 200
    try:
        yield fixture
    finally:
        fixture.close()


BASE = "/api/ndt/projects/ndt-project/datasets"
RAW = b"unconfirmed synthetic bytes\x00\xff\n"


def upload(gateway, *, key="upload", raw=RAW, filename="sample.dat"):
    return gateway.client.post(BASE, params={"filename": filename}, content=raw, headers={"Idempotency-Key": key, "Content-Type": "application/octet-stream"})


def test_intake_replay_versions_and_no_invented_preview(gateway):
    created = upload(gateway)
    assert created.status_code == 200, created.text
    original = created.json()
    assert original["raw_sha256"] == hashlib.sha256(RAW).hexdigest()
    assert original["validation_status"] == "needs_parameters" and original["analysis_ready"] is False
    assert original["parameters"] == {} and original["source_format"] == "unconfirmed"
    assert upload(gateway).json() == original
    assert upload(gateway, raw=b"different").status_code == 409
    assert upload(gateway, filename="other.dat").status_code == 409
    distinct = upload(gateway, key="separate-import").json()
    assert distinct["dataset_id"] != original["dataset_id"]
    assert len(gateway.client.get(BASE).json()) == 2
    url = BASE + "/" + original["dataset_id"]
    downloaded = gateway.client.get(url + "/raw")
    assert downloaded.content == RAW
    assert downloaded.headers["x-content-sha256"] == original["raw_sha256"]
    assert "attachment" in downloaded.headers["content-disposition"]
    preview = gateway.client.get(url + "/preview").json()
    assert preview["points"] == [] and preview["status"] == "waiting_for_format_confirmation"
    body = {"expected_version": 1, "parameters": {"sampling_rate": {"value": 8000.0, "unit": "Hz", "source": "synthetic user declaration"}}}
    updated = gateway.client.post(url + "/validate", json=body, headers={"Idempotency-Key": "parameters"})
    assert updated.status_code == 200, updated.text
    revision = updated.json()
    assert revision["version"] == 2 and revision["parameters"] == body["parameters"]
    assert revision["validation_status"] == "needs_parameters" and not revision["analysis_ready"]
    assert gateway.client.post(url + "/validate", json=body, headers={"Idempotency-Key": "parameters"}).json() == revision
    assert gateway.client.post(url + "/validate", json=body, headers={"Idempotency-Key": "stale"}).status_code == 409
    assert gateway.client.get(url, params={"version": 1}).json() == original
    assert gateway.client.get(url).json() == revision
    assert gateway.client.get(url, params={"version": 3}).status_code == 404
    assert upload(gateway).json() == original  # Import replay pins the original response.
    assert len(gateway.client.get(BASE, params={"limit": 1, "offset": 1}).json()) == 1


def test_owner_project_matrix_same_names_and_generic_bypass(gateway, monkeypatch):
    monkeypatch.setenv("NDT_LEGACY_ENABLED", "true")
    original = upload(gateway).json()
    url = BASE + "/" + original["dataset_id"]
    for owner in ("owner-b", "admin"):
        gateway.current_owner["id"] = owner
        assert gateway.client.get(BASE).status_code == 404
        assert upload(gateway).status_code == 404
        assert gateway.client.post("/api/ndt/projects", json=_project_body(), headers={"Idempotency-Key": "project"}).status_code == 200
        own = upload(gateway, raw=owner.encode()).json()
        assert own["raw_artifact_id"] != original["raw_artifact_id"]
        for suffix in ("", "/preview", "/raw"):
            assert gateway.client.get(url + suffix).status_code == 404
        assert gateway.client.post(url + "/validate", json={"expected_version": 1}, headers={"Idempotency-Key": "denied"}).status_code == 404
    gateway.current_owner["id"] = "owner-a"
    assert gateway.client.get(url + "/raw").content == RAW
    protected = gateway.paths.user_dir("owner-a") / "ndt" / "datasets"
    for path in (protected, protected.parent, protected.parent.parent):
        response = gateway.client.post("/api/projects", json={"project_id": "escape", "name": "escape", "root_path": str(path)})
        assert response.status_code == 400, response.text
    assert gateway.client.delete("/api/projects/ndt-project").status_code == 409
    from deerflow.sandbox.tools import validate_local_tool_path

    with pytest.raises(PermissionError):
        validate_local_tool_path(str(protected / original["raw_artifact_id"] / "raw"), {})
    with pytest.raises(PermissionError):
        validate_local_tool_path("/mnt/user-data/../../ndt/datasets/raw", {})
    assert gateway.client.get(url + "/raw").content == RAW


def test_invalid_empty_metadata_transport_and_limits(gateway):
    empty = upload(gateway, raw=b"").json()
    assert empty["validation_status"] == "invalid" and empty["errors"] == ["empty_file"]
    assert upload(gateway, key="large", raw=b"x" * 1025).status_code == 413
    assert upload(gateway, key="limit", raw=b"x" * 1024).status_code == 200
    assert upload(gateway, key="unsafe", filename="../..").status_code == 422
    assert upload(gateway, key="unsafe", filename="bad\x00.dat").status_code == 422
    assert gateway.client.post(BASE, params={"filename": "x"}, content=RAW, headers={"Idempotency-Key": "mime"}).status_code == 415
    assert gateway.client.post(BASE, params={"filename": "x"}, content=RAW, headers={"Content-Type": "application/octet-stream"}).status_code == 422
    url = BASE + "/" + empty["dataset_id"] + "/validate"
    for body in (
        {"expected_version": 1, "owner_user_id": "admin"},
        {"expected_version": 1, "parameters": {"rate": {"value": 2.0, "unit": "Hz", "source": ""}}},
        {"expected_version": 1, "parameters": {"rate": {"value": True, "unit": "Hz", "source": "test"}}},
        {"expected_version": 1, "parameters": {"rate": {"value": "x" * 501, "unit": "Hz", "source": "test"}}},
    ):
        assert gateway.client.post(url, json=body, headers={"Idempotency-Key": "bad"}).status_code == 422
    assert not list((gateway.paths.user_dir("owner-a") / "ndt/datasets").glob(".incoming-*"))


def test_hash_corruption_new_validation_and_history(gateway):
    original = upload(gateway).json()
    path = gateway.paths.user_dir("owner-a") / "ndt/datasets" / original["raw_artifact_id"] / "raw"
    path.chmod(stat.S_IREAD | stat.S_IWRITE)
    path.write_bytes(b"!" * len(RAW))
    url = BASE + "/" + original["dataset_id"]
    assert gateway.client.get(url + "/raw").status_code == 409
    assert gateway.client.get(url + "/preview").status_code == 409
    invalid = gateway.client.post(url + "/validate", json={"expected_version": 1}, headers={"Idempotency-Key": "recheck"}).json()
    assert invalid["validation_status"] == "invalid" and invalid["errors"] == ["raw_integrity_failed"]
    assert gateway.client.get(url, params={"version": 1}).json() == original


def test_disconnect_disk_full_retry_and_import_switch(gateway, monkeypatch):
    service = ndt_datasets.get_dataset_service()

    async def interrupted():
        yield b"partial"
        raise ConnectionError("disconnected")

    with pytest.raises(ConnectionError):
        asyncio.run(service.import_raw("ndt-project", filename="sample.dat", chunks=interrupted(), key="upload"))

    async def cancelled():
        yield b"partial"
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(service.import_raw("ndt-project", filename="sample.dat", chunks=cancelled(), key="upload"))
    assert gateway.client.get(BASE).json() == []
    from app.ndt import datasets

    real_open = datasets.open_upload_file_no_symlink

    def disk_full(*args):
        raise OSError(errno.ENOSPC, "synthetic disk full")

    monkeypatch.setattr(datasets, "open_upload_file_no_symlink", disk_full)
    assert upload(gateway).status_code == 507
    monkeypatch.setattr(datasets, "open_upload_file_no_symlink", real_open)
    original = upload(gateway).json()
    assert not list(service._root().glob(".incoming-*"))
    monkeypatch.setenv("NDT_DATASET_IMPORT_ENABLED", "false")
    assert upload(gateway, key="disabled").status_code == 409
    assert gateway.client.get(BASE + "/" + original["dataset_id"] + "/raw").content == RAW


def test_ambiguous_commit_retains_original_and_retry_recovers(gateway, monkeypatch):
    commit = AsyncSession.commit

    async def commit_then_disconnect(session):
        await commit(session)
        raise ConnectionError("commit acknowledgement lost")

    monkeypatch.setattr(AsyncSession, "commit", commit_then_disconnect)
    assert upload(gateway).status_code == 503
    monkeypatch.setattr(AsyncSession, "commit", commit)
    rows = gateway.client.get(BASE).json()
    assert len(rows) == 1
    assert upload(gateway).json() == rows[0]
    assert gateway.client.get(BASE + "/" + rows[0]["dataset_id"] + "/raw").content == RAW


def test_failed_commit_orphan_is_retained_and_retry_is_safe(gateway, monkeypatch):
    commit = AsyncSession.commit

    async def fail_commit(session):
        raise OperationalError("COMMIT", None, Exception("database disconnected before commit"))

    monkeypatch.setattr(AsyncSession, "commit", fail_commit)
    assert upload(gateway).status_code == 503
    monkeypatch.setattr(AsyncSession, "commit", commit)
    assert gateway.client.get(BASE).json() == []
    root = gateway.paths.user_dir("owner-a") / "ndt/datasets"
    retained = list(root.glob("*/raw"))
    assert len(retained) == 1 and retained[0].read_bytes() == RAW
    recovered = upload(gateway).json()
    assert len(list(root.glob("*/raw"))) == 2
    assert gateway.client.get(BASE + "/" + recovered["dataset_id"] + "/raw").content == RAW


def test_concurrent_intake_and_validation(gateway):
    service = ndt_datasets.get_dataset_service()

    async def run():
        from app.ndt.dataset_schemas import DatasetValidationRequest
        from app.ndt.repositories import NdtRepositoryError

        async def chunks():
            yield RAW

        responses = await asyncio.gather(*(service.import_raw("ndt-project", filename="sample.dat", chunks=chunks(), key="concurrent") for _ in range(2)))
        assert responses[0] == responses[1]
        dataset = responses[0]
        results = await asyncio.gather(*(service.validate("ndt-project", dataset.dataset_id, DatasetValidationRequest(expected_version=1), key=f"edit-{index}") for index in range(2)), return_exceptions=True)
        assert sum(isinstance(result, NdtRepositoryError) for result in results) == 1
        assert (await service.get("ndt-project", dataset.dataset_id)).version == 2

    asyncio.run(run())


def test_stream_limit_without_content_length(gateway):
    service = ndt_datasets.get_dataset_service()

    async def chunks():
        yield b"a" * 600
        yield b"b" * 600

    with pytest.raises(DatasetTooLargeError):
        asyncio.run(service.import_raw("ndt-project", filename="large", chunks=chunks(), key="chunked"))
    assert gateway.client.get(BASE).json() == []
    assert not list(service._root().glob(".incoming-*"))


def test_two_processes_share_idempotency(gateway):
    code = r"""
import asyncio, sys
from pathlib import Path
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.gateway.project_store import ProjectStore
from app.ndt.datasets import DatasetService
from app.ndt.repositories import NdtRepository
from app.ndt.services import NdtProjectService
from deerflow.config.paths import Paths

async def main():
    root = Path(sys.argv[1])
    engine = create_async_engine(f"sqlite+aiosqlite:///{root / 'ndt.db'}")
    repo = NdtRepository(async_sessionmaker(engine, expire_on_commit=False))
    paths = Paths(root)
    store = ProjectStore(owner_id="owner-a", paths=paths, strict_user_context=False, workspace_root_factory=lambda: root / "workspace")
    projects = NdtProjectService(owner_user_id="owner-a", repository=repo, project_store=store)
    service = DatasetService(owner="owner-a", repository=repo, projects=projects, paths=paths, max_file_bytes=1024)
    async def chunks():
        yield b"same bytes from separate processes"
    try:
        result = await service.import_raw("ndt-project", filename="same.dat", chunks=chunks(), key="process-key")
        print(result.model_dump_json())
    finally:
        await engine.dispose()
asyncio.run(main())
"""
    children = [subprocess.Popen([sys.executable, "-c", code, str(gateway.paths.base_dir)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8") for _ in range(2)]
    try:
        results = []
        for child in children:
            stdout, stderr = child.communicate(timeout=45)
            assert child.returncode == 0, stderr
            results.append(json.loads(stdout))
        assert results[0] == results[1]
        assert len(gateway.client.get(BASE).json()) == 1
        assert len(list((gateway.paths.user_dir("owner-a") / "ndt/datasets").glob("*/raw"))) == 1
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def test_expand_only_upgrade_from_phase1(tmp_path):
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker
    from test_ndt_stage1 import _engine

    from app.ndt.migrations import SCHEMA_REVISION, upgrade_schema
    from app.ndt.models import NdtActionRow, NdtAgentThreadRow, NdtBase, NdtDatasetVersionRow, NdtDeliverableReviewRow, NdtDeliverableVersionPlanRow, NdtExecutionPlanRow, NdtSchemaRevisionRow

    async def run():
        engine = _engine(tmp_path / "old.db")
        try:
            added = {
                NdtDatasetVersionRow.__table__,
                NdtActionRow.__table__,
                NdtAgentThreadRow.__table__,
                NdtDeliverableReviewRow.__table__,
                NdtDeliverableVersionPlanRow.__table__,
                NdtExecutionPlanRow.__table__,
            }
            old_tables = [table for table in NdtBase.metadata.tables.values() if table not in added]
            async with engine.begin() as conn:
                await conn.run_sync(lambda connection: NdtBase.metadata.create_all(connection, tables=old_tables))
                await conn.execute(NdtSchemaRevisionRow.__table__.insert().values(revision="ndt-phase-1"))
            result = await upgrade_schema(engine)
            assert result.revision_recorded
            assert result.created_tables == (
                "ndt_agent_actions",
                "ndt_agent_threads",
                "ndt_dataset_versions",
                "ndt_deliverable_reviews",
                "ndt_deliverable_version_plans",
                "ndt_execution_plans",
            )
            factory = async_sessionmaker(engine)
            async with factory() as session:
                assert set(await session.scalars(select(NdtSchemaRevisionRow.revision))) == {"ndt-phase-1", SCHEMA_REVISION}
            replay = await upgrade_schema(engine)
            assert not replay.created_tables and not replay.revision_recorded
        finally:
            await engine.dispose()

    asyncio.run(run())
