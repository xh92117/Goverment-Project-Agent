"""Analysis admission stays closed until a real software recipe is verified."""

import asyncio
import stat

import pytest
from sqlalchemy import func, select
from test_ndt_stage1 import _project_body
from test_ndt_stage4 import BASE, upload
from test_ndt_stage4 import gateway as _gateway_fixture

from app.gateway.routers import ndt_analysis, ndt_datasets
from app.ndt.analysis import AnalysisService
from app.ndt.models import NdtAnalysisAttemptRow, NdtAnalysisRequestRow, NdtAnalysisResultRow

ANALYSES = "/api/ndt/projects/ndt-project/analyses"
gateway = _gateway_fixture


@pytest.fixture()
def analysis_gateway(gateway, monkeypatch):
    dataset_factory = ndt_datasets.get_dataset_service

    def datasets():
        service = dataset_factory()
        service.max_file_bytes = 256 * 1024
        return service

    monkeypatch.setattr(ndt_datasets, "get_dataset_service", datasets)
    monkeypatch.setattr(ndt_analysis, "get_analysis_service", lambda: AnalysisService(ndt_datasets.get_dataset_service()))
    gateway.client.app.include_router(ndt_analysis.router)
    return gateway


def request_body(snapshot):
    return {"dataset_id": snapshot["dataset_id"], "dataset_version": snapshot["version"], "raw_sha256": snapshot["raw_sha256"], "recipe_id": "unverified", "recipe_version": "1", "parameters": {}}


def submit(gateway, body):
    return gateway.client.post(ANALYSES, json=body, headers={"Idempotency-Key": "analysis"})


def test_no_advertised_recipe_or_phantom_task(analysis_gateway):
    g = analysis_gateway
    capabilities = g.client.get("/api/ndt/capabilities")
    assert capabilities.status_code == 200
    assert capabilities.json()["recipes"] == []
    assert capabilities.json()["analysis_available"] is False
    assert capabilities.json()["blockers"]
    assert all(not reason.startswith("U0") for reason in capabilities.json()["blockers"])
    assert "no-store" in capabilities.headers["cache-control"]
    snapshot = upload(g).json()
    body = request_body(snapshot)
    response = submit(g, body)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "dataset_not_valid"
    assert submit(g, body).json() == response.json()

    # A real file validator can mark this CSV valid, but that is not a recipe.
    csv = ("record,sample,time_us,sensor_1_v,sensor_2_v\n" + "".join(f"0,{i},{i * 4},1,2\n" for i in range(8192))).encode()
    imported = upload(g, key="csv", raw=csv, filename="wave.csv").json()
    validated = g.client.post(BASE + "/" + imported["dataset_id"] + "/validate", json={"expected_version": 1, "waveform_format": {"kind": "waveform-csv-v1"}}, headers={"Idempotency-Key": "validate"}).json()
    assert validated["validation_status"] == "valid"
    response = submit(g, request_body(validated))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "analysis_unavailable"
    assert response.json()["detail"]["blockers"] == capabilities.json()["blockers"]
    # Revalidation does not silently substitute a different input version.
    newer = g.client.post(BASE + "/" + imported["dataset_id"] + "/validate", json={"expected_version": 2}, headers={"Idempotency-Key": "annotations"}).json()
    assert submit(g, request_body(newer)).json()["detail"]["code"] == "dataset_not_valid"
    assert submit(g, request_body(validated)).json()["detail"]["code"] == "analysis_unavailable"

    async def assert_no_tasks():
        async with g.session_factory() as session:
            for model in (NdtAnalysisRequestRow, NdtAnalysisAttemptRow, NdtAnalysisResultRow):
                assert await session.scalar(select(func.count()).select_from(model)) == 0

    asyncio.run(assert_no_tasks())


def test_analysis_owner_project_version_hash_and_original(analysis_gateway):
    g = analysis_gateway
    snapshot = upload(g).json()
    body = request_body(snapshot)
    for owner in ("owner-b", "admin-user"):
        g.current_owner["id"] = owner
        assert submit(g, body).status_code == 404
        assert g.client.post("/api/ndt/projects", json=_project_body(), headers={"Idempotency-Key": "project"}).status_code == 200
        assert submit(g, body).status_code == 404
    g.current_owner["id"] = "owner-a"
    assert g.client.post(ANALYSES.replace("ndt-project", "missing"), json=body, headers={"Idempotency-Key": "analysis"}).status_code == 404
    assert submit(g, {**body, "dataset_version": 999}).status_code == 404
    response = submit(g, {**body, "raw_sha256": "0" * 64})
    assert response.status_code == 409 and response.json()["detail"]["code"] == "input_hash_mismatch"
    path = g.paths.user_dir("owner-a") / "ndt/datasets" / snapshot["raw_artifact_id"] / "raw"
    path.chmod(stat.S_IREAD | stat.S_IWRITE)
    path.write_bytes(b"!" * snapshot["size_bytes"])
    assert submit(g, body).status_code == 409


@pytest.mark.parametrize("extra", [{"owner_user_id": "admin"}, {"library_path": "/tmp/evil.so"}, {"function_name": "run"}, {"work_dir": "/tmp"}, {"status": "succeeded"}, {"analysis_ready": True}])
def test_analysis_rejects_execution_controls(analysis_gateway, extra):
    body = request_body(upload(analysis_gateway).json())
    assert submit(analysis_gateway, {**body, **extra}).status_code == 422


def test_analysis_requires_strict_version_hash_key_and_parameters(analysis_gateway):
    g = analysis_gateway
    body = request_body(upload(g).json())
    assert g.client.post(ANALYSES, json=body).status_code == 422
    for changes in ({"dataset_version": True}, {"dataset_version": 0}, {"raw_sha256": "bad"}, {"recipe_id": ""}, {"parameters": {"speed": {"value": 1, "unit": "m/s", "source": ""}}}):
        assert submit(g, {**body, **changes}).status_code == 422
    assert g.client.post(ANALYSES, json=body, headers={"Idempotency-Key": "   "}).status_code == 422
