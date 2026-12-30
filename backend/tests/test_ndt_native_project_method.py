"""Verify the named native recipe respects explicit project registration."""

import asyncio

import pytest
from test_ndt_software import SOFTWARE, body_for, upload_pair
from test_ndt_software import software_gateway as software_gateway
from test_ndt_stage4 import gateway as gateway

from app.gateway.routers import ndt_datasets
from app.ndt.analysis.worker import NativeAnalysisWorker
from app.ndt.schemas import NdtProjectPatchRequest
from app.ndt.software import SoftwareService
from app.ndt.software_adapters import TelegraphPoleAdapter
from app.ndt.software_runtime import RECIPE_ID, RECIPE_VERSION

PROJECT_ID = "ndt-project"
PROJECT = f"/api/ndt/projects/{PROJECT_ID}"


@pytest.fixture()
def native_gateway(software_gateway, monkeypatch):
    """Verify real project/queue routing with an available test adapter."""
    monkeypatch.setattr(
        TelegraphPoleAdapter, "runtime",
        staticmethod(lambda _package: {"state": "ready", "can_execute": True, "blockers": [], "warnings": []}),
    )
    gateway = software_gateway
    upload = upload_pair(gateway)
    assert upload.status_code == 200, upload.text
    check_body = body_for(gateway, upload.json())
    submit_body = {
        **check_body["inputs"][0], "software_version": check_body["software_version"],
        "package_sha256": check_body["package_sha256"], "recipe_id": RECIPE_ID, "recipe_version": RECIPE_VERSION,
    }
    return gateway, check_body, submit_body


def registration(method):
    return {"schema_version": "1.1.0", "method": method}


def register_method(gateway, method, key):
    project = gateway.client.get(PROJECT).json()
    updated = gateway.client.patch(PROJECT, json={"expected_version": project["version"], "metadata": registration(method)},
                                   headers={"Idempotency-Key": key})
    assert updated.status_code == 200, updated.text


@pytest.mark.parametrize("method", [None, "impact_echo", "low_strain"])
def test_native_preflight_and_submit_apply_confirmed_method_only(native_gateway, method):
    gateway, check_body, submit_body = native_gateway
    register_method(gateway, method, "register")

    check = gateway.client.post(SOFTWARE + "/preflight", json=check_body)
    assert check.status_code == 200, check.text
    verdict = check.json()["items"][0]
    submitted = gateway.client.post(PROJECT + "/analyses", json=submit_body, headers={"Idempotency-Key": "job"})

    if method == "low_strain":
        [conflict] = [item for item in verdict["checks"] if item["id"] == "project_method"]
        assert not verdict["input_ready"] and not verdict["can_submit"] and conflict["state"] == "blocked"
        assert "低应变法" in conflict["messages"][0]
        assert submitted.status_code == 409, submitted.text
        assert submitted.json()["detail"] == {
            "code": "project_method_conflict", "blockers": conflict["messages"], "message": conflict["messages"][0],
        }
        assert gateway.client.get(PROJECT + "/analyses").json() == []
    else:
        assert verdict["input_ready"] and verdict["can_submit"]
        assert submitted.status_code == 202, submitted.text


def test_enqueue_rechecks_registration_after_preflight_without_losing_replay(native_gateway, monkeypatch):
    gateway, _, request = native_gateway

    # Existing submissions still replay after the method is changed.
    queued = gateway.client.post(PROJECT + "/analyses", json=request, headers={"Idempotency-Key": "old-job"})
    assert queued.status_code == 202, queued.text
    original_preflight = SoftwareService.preflight

    async def change_project_after_preflight(service, project_id, body, *, execution=None):
        preflight = await original_preflight(service, project_id, body, execution=execution)
        assert preflight["items"][0]["can_submit"]
        project = await service.datasets.projects.get_project(project_id)
        update = NdtProjectPatchRequest(expected_version=project.version, metadata=registration("low_strain"))
        await service.datasets.projects.update_project(project_id, update, idempotency_key="changed-between-checks")
        return preflight

    with monkeypatch.context() as patch:
        patch.setattr(SoftwareService, "preflight", change_project_after_preflight)
        denied = gateway.client.post(PROJECT + "/analyses", json=request, headers={"Idempotency-Key": "new-job"})
        assert denied.status_code == 409 and denied.json()["detail"]["code"] == "project_method_conflict"
    replay = gateway.client.post(PROJECT + "/analyses", json=request, headers={"Idempotency-Key": "old-job"})
    assert replay.status_code == 202 and replay.json() == queued.json()
    assert len(gateway.client.get(PROJECT + "/analyses").json()) == 1

    # The rejected operation did not consume the admission key.
    register_method(gateway, None, "clear-register")
    corrected = gateway.client.post(PROJECT + "/analyses", json=request, headers={"Idempotency-Key": "new-job"})
    assert corrected.status_code == 202, corrected.text


def test_native_publication_uses_actual_recipe_and_preserves_existing_publication(native_gateway, monkeypatch):
    gateway, _, request = native_gateway
    monkeypatch.setattr("app.ndt.software_runtime.execute_vendor", lambda *_args: {
        "outcome": "succeeded", "error_code": None, "vendor_result": {"Fcu": 96.61},
        "vendor_json": '{"Fcu":96.61}', "elapsed_seconds": 0.1, "platform": "windows",
        "adapter_version": "telegraphpole-windows-demo-v1", "binary_sha256": {}, "warnings": [],
    })
    service_worker = NativeAnalysisWorker(gateway.session_factory, gateway.paths, lambda _owner: ndt_datasets.get_dataset_service())
    jobs = []
    for key in ["first-native", "second-native"]:
        queued = gateway.client.post(PROJECT + "/analyses", json=request, headers={"Idempotency-Key": key})
        assert queued.status_code == 202, queued.text
        jobs.append(queued.json()["analysis_id"])
        assert asyncio.run(service_worker.run_once())

    publish_url = PROJECT + "/published-results"
    first_publication = {"source_project_id": PROJECT_ID, "analysis_id": jobs[0]}
    published = gateway.client.post(publish_url, json=first_publication, headers={"Idempotency-Key": "first-publish"})
    assert published.status_code == 200, published.text
    target = gateway.client.post("/api/ndt/projects", json={
        "project_id": "ndt-low", "name": "低应变演示目标", "metadata": registration("low_strain"),
    }, headers={"Idempotency-Key": "low-strain-target"})
    assert target.status_code == 200, target.text
    other_target_url = "/api/ndt/projects/ndt-low/published-results"
    denied_elsewhere = gateway.client.post(other_target_url, json=first_publication, headers={"Idempotency-Key": "other-publish"})
    assert denied_elsewhere.status_code == 409 and denied_elsewhere.json()["detail"]["code"] == "project_method_conflict"
    assert gateway.client.get(other_target_url).json() == []

    register_method(gateway, "low_strain", "confirm-low-strain")
    second_publication = {"source_project_id": PROJECT_ID, "analysis_id": jobs[1]}

    denied = gateway.client.post(publish_url, json=second_publication, headers={"Idempotency-Key": "new-publish"})
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "project_method_conflict"
    assert gateway.client.get(PROJECT + f"/analyses/{jobs[1]}/result").json()["state"] == "succeeded"
    assert gateway.client.get(publish_url).json() == [published.json()]
    replay = gateway.client.post(publish_url, json=first_publication, headers={"Idempotency-Key": "first-publish"})
    assert replay.status_code == 200 and replay.json() == published.json()

    register_method(gateway, None, "restore-unset")
    corrected = gateway.client.post(publish_url, json=second_publication, headers={"Idempotency-Key": "new-publish"})
    assert corrected.status_code == 200, corrected.text
