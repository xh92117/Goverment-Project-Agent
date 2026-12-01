import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from test_ndt_raw_preview_parameters import parameters
from test_ndt_software import pole_operation, upload_pair
from test_ndt_software import software_gateway as software_gateway
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import call
from test_ndt_stage7 import ndt as ndt

from app.ndt.analysis import AnalysisAdmissionError
from app.ndt.conversation_inputs import ConversationInputs, attached_input, validate_inputs
from app.ndt.dataset_schemas import ParameterSource
from app.ndt.roles import EXPERT_OPERATIONS
from app.ndt.services import NdtNotFoundError
from app.ndt.software import SoftwareCatalog, SoftwareInput

BASE = "/api/ndt/projects/ndt-project"


def selection_for(g, data):
    return ConversationInputs.model_validate({"inputs": [{
        "dataset_id": data["dataset_id"], "dataset_version": data["version"], "raw_sha256": data["raw_sha256"],
        "input_manifest_sha256": data["input_manifest_sha256"],
    }]})


def preflight_for(selected):
    package, operation = pole_operation(SoftwareCatalog().list())
    return {"software_id": package["software_id"], "software_version": package["version"],
            "package_sha256": package["package_sha256"], "operation_id": operation["id"],
            **selected.model_dump(mode="json")}


def save(g, data):
    response = g.client.post(f"{BASE}/datasets/{data['dataset_id']}/validate", headers={"Idempotency-Key": "save-selected"}, json={"expected_version": data["version"], "parameters": parameters(design=12.0)})
    assert response.status_code == 200, response.text
    return response.json()


def test_saved_parameters_reach_expert_and_cannot_fall_back(software_gateway, ndt):
    g = software_gateway
    data = save(g, upload_pair(g).json())
    selection = selection_for(g, data)
    ndt.conversation_inputs = selection
    summary = call(ndt, operation="dataset", dataset_id=data["dataset_id"], expected_version=2)["data"]
    assert summary["parameters"]["design_length"]["value"] == 12
    request = preflight_for(selection)
    request["inputs"][0]["parameters"] = {}  # Model omits saved values.
    checked = call(ndt, operation="software_preflight", request=request)
    assert checked["state"] == "succeeded"
    assert checked["data"]["items"][0]["input_ready"]
    assert not checked["data"]["items"][0]["can_submit"]
    assert "可信签名" in str(checked["data"])
    package, operation = pole_operation(SoftwareCatalog().list())
    request = {**request["inputs"][0], "software_version": package["version"], "package_sha256": package["package_sha256"],
               "recipe_id": operation["recipe_id"], "recipe_version": operation["recipe_version"]}
    result = asyncio.run(ndt.tool(allowed_operations=EXPERT_OPERATIONS).ainvoke({"action": {"operation": "submit", "request": request, "idempotency_key": "never-fallback"}}))
    assert result["state"] == "blocked" and "可信签名" in str(result)
    assert call(ndt, operation="analyses")["data"] == {"items": [], "offset": 0, "limit": 100, "next_offset": None}


def test_attachments_reject_stale_and_cross_project(software_gateway, ndt):
    g = software_gateway
    data = upload_pair(g).json()
    selected = selection_for(g, data)
    asyncio.run(validate_inputs(ndt.datasets, ndt.project_id, selected))
    changed = save(g, data)
    with pytest.raises(AnalysisAdmissionError, match="attachment_stale"):
        asyncio.run(validate_inputs(ndt.datasets, ndt.project_id, selected))
    with pytest.raises(NdtNotFoundError):
        asyncio.run(validate_inputs(ndt.datasets, "another-project", selection_for(g, changed)))


def test_expert_cannot_switch_to_unselected_data(software_gateway, ndt):
    g = software_gateway
    selected = selection_for(g, upload_pair(g).json())
    ndt.conversation_inputs = selected
    request = preflight_for(selected)
    request["inputs"][0]["dataset_id"] = "unselected"
    result = call(ndt, operation="software_preflight", request=request)
    assert result["state"] == "blocked" and result["error_code"] == "attachment_mismatch"


def test_iae_attachment_accepts_task_dimensions_without_changing_saved_parameters():
    selected = ConversationInputs.model_validate({"inputs": [{
        "dataset_id": "originals", "dataset_version": 2, "raw_sha256": "1" * 64,
        "input_manifest_sha256": "2" * 64,
    }]})
    saved_width = ParameterSource(value=500, unit="像素", source="已保存")
    saved_height = ParameterSource(value=480, unit="像素", source="已保存")
    requested_width = ParameterSource(value=640, unit="像素", source="用户指定")
    current = SimpleNamespace(
        source_format="iae-oac3-bin-v1", version=2, raw_sha256="1" * 64,
        input_manifest_sha256="2" * 64, parameters={"image_width": saved_width, "image_height": saved_height},
    )
    datasets = SimpleNamespace(get=AsyncMock(return_value=current))
    request = SoftwareInput(**selected.inputs[0].model_dump(), parameters={"image_width": requested_width})

    result = asyncio.run(attached_input(datasets, "project", selected, request))

    assert result.parameters == {"image_width": requested_width, "image_height": saved_height}
    assert current.parameters == {"image_width": saved_width, "image_height": saved_height}
    current.version += 1
    with pytest.raises(AnalysisAdmissionError, match="attachment_stale"):
        asyncio.run(attached_input(datasets, "project", selected, request))


def test_gateway_validates_attachment_scope_before_starting_model(software_gateway, ndt, monkeypatch):
    from app.gateway.services import validate_ndt_run

    monkeypatch.setattr("deerflow.persistence.engine.get_session_factory", lambda: ndt.sf)
    ref = selection_for(software_gateway, upload_pair(software_gateway).json()).model_dump(mode="json")
    cfg = {"context": {"project_id": ndt.project_id, "ndt_mode": "analysis", "ndt_dataset_attachments": ref}}
    asyncio.run(validate_ndt_run("fresh", None, "ndt", cfg, {}))
    assert cfg["context"]["ndt_dataset_attachments"] == ref
    for project, value, expected in [("", ref, 400), (ndt.project_id, {}, 422), ("another-project", ref, 404)]:
        cfg = {"context": {"project_id": project, "ndt_mode": "analysis", "ndt_dataset_attachments": value}}
        with pytest.raises(HTTPException) as caught:
            asyncio.run(validate_ndt_run("fresh", None, "ndt", cfg, {}))
        assert caught.value.status_code == expected
    # Later report turns have no execution restriction inherited from old uploads.
    cfg = {"context": {"project_id": ndt.project_id, "ndt_mode": "analysis"}}
    asyncio.run(validate_ndt_run("fresh", None, "ndt", cfg, {}))
    assert "ndt_dataset_attachments" not in cfg["context"]
