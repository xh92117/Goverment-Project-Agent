"""Real HTTP, immutable paired originals and SOP/preflight admission regressions."""

import asyncio
import hashlib
import json
import stat

import pytest
from test_ndt_stage4 import BASE, gateway as gateway
from test_ndt_stage7 import call, ndt as ndt

from app.gateway.routers import ndt_analysis, ndt_datasets
from app.ndt.software import SoftwareCatalog, SoftwareOperation, SoftwareService, parameter_errors
from app.ndt.analysis import AnalysisService
from app.ndt.dataset_schemas import ParameterSource

RAW = b"\0" * (8192 * 2 * 4)
META = json.dumps({"CDC": {"wv_itol": 1, "iScan": 8192, "iChlNu": 2, "fSmpClk": 2, "Points": {}}, "cObjSet": {"fHDesign": 10, "fHOutLen": 8}}).encode()
SOFTWARE = "/api/ndt/projects/ndt-project/software"


@pytest.fixture()
def software_gateway(gateway, monkeypatch):
    factory = ndt_datasets.get_dataset_service

    def datasets():
        service = factory()
        service.max_file_bytes = 1024 * 1024
        return service

    monkeypatch.setattr(ndt_datasets, "get_dataset_service", datasets)
    monkeypatch.setattr(ndt_analysis, "get_software_service", lambda: SoftwareService(datasets()))
    monkeypatch.setattr(ndt_analysis, "get_analysis_service", lambda: AnalysisService(datasets()))
    gateway.client.app.include_router(ndt_analysis.router)
    return gateway


def upload_pair(gateway, key="pair", metadata=META, raw=RAW, filename="pole.bin", metadata_filename="pole.oac3"):
    return gateway.client.post(BASE + "/pair", files={"bin": (filename, raw), "metadata": (metadata_filename, metadata)}, headers={"Idempotency-Key": key})


def body_for(gateway, snapshot):
    package = gateway.client.get(SOFTWARE).json()[0]
    return {"software_id": package["software_id"], "software_version": package["version"], "package_sha256": package["package_sha256"], "operation_id": package["operations"][0]["id"], "inputs": [{"dataset_id": snapshot["dataset_id"], "dataset_version": snapshot["version"], "raw_sha256": snapshot["raw_sha256"], "input_manifest_sha256": snapshot["input_manifest_sha256"]}]}


def test_atomic_pair_replay_download_and_no_guessed_time(software_gateway):
    g = software_gateway
    response = upload_pair(g)
    assert response.status_code == 200, response.text
    item = response.json()
    assert item["source_format"] == "telegraphpole-oac3-bin-v1"
    assert item["validation_status"] == "valid" and item["analysis_ready"] is False
    assert item["companion"]["sha256"] == hashlib.sha256(META).hexdigest()
    assert item["waveform"] is None and item["software_metadata"]["sample_clock_unit"] is None
    assert upload_pair(g).json() == item
    assert upload_pair(g, metadata=META + b" ").status_code == 409
    assert len(g.client.get(BASE).json()) == 1
    url = BASE + "/" + item["dataset_id"]
    assert g.client.get(url + "/raw").content == RAW
    assert g.client.get(url + "/companion").content == META
    assert g.client.get(url + "/preview").json()["points"] == []
    assert g.client.get(url + "/exchange").status_code == 409
    revalidated = g.client.post(url + "/validate", json={"expected_version": 1}, headers={"Idempotency-Key": "validate"})
    assert revalidated.status_code == 200, revalidated.text
    assert revalidated.json()["input_manifest_sha256"] == item["input_manifest_sha256"]
    assert revalidated.json()["source_format"] == item["source_format"]
    assert g.client.get(url, params={"version": 1}).json() == item
    assert not list((g.paths.user_dir("owner-a") / "ndt/datasets").glob(".incoming-*"))


@pytest.mark.parametrize("changes", [{"metadata": b"{}"}, {"metadata": b'{"CDC":{},"CDC":{}}'}, {"metadata_filename": "other.oac3"}, {"raw": RAW[:-1]}, {"filename": "pole.exe"}, {"metadata": b"x" * 65537}, {"metadata": json.dumps({**json.loads(META), "cObjSet": {"fHDesign": 10**400}}).encode()}])
def test_invalid_pair_does_not_publish_dataset(software_gateway, changes):
    g = software_gateway
    assert upload_pair(g, **changes).status_code == 422
    assert g.client.get(BASE).json() == []


def test_catalog_sop_batch_preflight_and_version_pin(software_gateway):
    g = software_gateway
    snapshot = upload_pair(g).json()
    body = body_for(g, snapshot)
    catalog = g.client.get(SOFTWARE)
    assert "no-store" in catalog.headers["cache-control"]
    assert "sop" not in catalog.json()[0]["operations"][0]
    sop_url = SOFTWARE + "/telegraphpole/sop"
    params = {"version": body["software_version"], "package_sha256": body["package_sha256"], "operation_id": body["operation_id"]}
    sop = g.client.get(sop_url, params=params)
    assert sop.status_code == 200 and len(sop.json()["steps"]) == 7
    assert g.client.get(sop_url, params={**params, "package_sha256": "0" * 64}).status_code == 409
    response = g.client.post(SOFTWARE + "/preflight", json=body)
    assert response.status_code == 200, response.text
    check = response.json()
    assert check["summary"] == {"total": 1, "input_ready": 1, "executable": 0}
    assert check["creates_tasks"] is False and not check["items"][0]["can_submit"]
    assert g.client.get("/api/ndt/projects/ndt-project/analyses").json() == []
    body["inputs"][0]["input_manifest_sha256"] = "0" * 64
    assert not g.client.post(SOFTWARE + "/preflight", json=body).json()["items"][0]["input_ready"]
    assert g.client.post(SOFTWARE + "/preflight", json={**body, "command": "anything"}).status_code == 422
    assert g.client.post(SOFTWARE + "/preflight", json={**body, "inputs": body["inputs"] * 2}).status_code == 422


def test_companion_tamper_and_owner_isolation(software_gateway):
    g = software_gateway
    snapshot = upload_pair(g).json()
    body = body_for(g, snapshot)
    url = BASE + "/" + snapshot["dataset_id"]
    for owner in ("owner-b", "admin"):
        g.current_owner["id"] = owner
        assert g.client.get(SOFTWARE).status_code == 404
        assert g.client.get(url + "/companion").status_code == 404
        assert g.client.post(SOFTWARE + "/preflight", json=body).status_code == 404
        assert upload_pair(g).status_code == 404
    g.current_owner["id"] = "owner-a"
    path = g.paths.user_dir("owner-a") / "ndt/datasets" / snapshot["raw_artifact_id"] / "metadata"
    path.chmod(stat.S_IWRITE | stat.S_IREAD)
    path.write_bytes(b"!" * len(META))
    assert g.client.get(url + "/raw").status_code == 409
    assert g.client.get(url + "/companion").status_code == 409
    checked = g.client.post(SOFTWARE + "/preflight", json=body).json()
    assert not checked["items"][0]["input_ready"]


def test_multiple_packages_share_contract_without_enabling_execution(tmp_path):
    package, _ = SoftwareCatalog().get("telegraphpole")
    for name in ("alpha", "beta"):
        folder = tmp_path / name
        folder.mkdir()
        data = package.model_dump()
        data.update(software_id=name, name=name, adapter_id="unimplemented", method_family="elastic_wave" if name == "alpha" else "magnetic")
        data["operations"][0]["sop"][0]["instruction"] = f"{name} independent vendor workflow"
        (folder / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    catalog = SoftwareCatalog(tmp_path).list()
    assert len(catalog) == 2
    assert all(not item["runtime"]["can_execute"] for item in catalog)
    assert [item["method_family"] for item in catalog] == ["elastic_wave", "magnetic"]
    for item in catalog:
        sop = SoftwareCatalog(tmp_path).sop(item["software_id"], item["version"], item["package_sha256"], item["operations"][0]["id"])
        assert sop["steps"][0]["instruction"] == f"{item['software_id']} independent vendor workflow"
    path = tmp_path / "beta/manifest.json"
    data = json.loads(path.read_text())
    data["software_id"] = "alpha"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="重复"):
        SoftwareCatalog(tmp_path).list()


def test_schema_parameter_constraints():
    package, _ = SoftwareCatalog().get("telegraphpole")
    op = package.operations[0].model_dump()
    op["parameters"] = [{"name": "length", "label": "长度", "kind": "number", "unit": "m", "minimum": 1.0, "maximum": 30.0}]
    operation = SoftwareOperation.model_validate(op)
    assert parameter_errors(operation, {})
    assert not parameter_errors(operation, {"length": ParameterSource(value=10.0, unit="m", source="人工确认")})
    assert parameter_errors(operation, {"length": ParameterSource(value=100.0, unit="cm", source="人工确认")})


def test_expert_loads_selected_sop_and_records_version(ndt):
    catalog = call(ndt, operation="software_catalog")
    assert catalog["state"] == "succeeded"
    package = catalog["data"][0]
    result = call(ndt, operation="software_sop", software_id=package["software_id"], software_version=package["version"], package_sha256=package["package_sha256"], operation_id=package["operations"][0]["id"])
    assert result["state"] == "succeeded"
    trace = call(ndt, operation="trace")["data"]
    assert any(item["references"].get("sop_version") == package["operations"][0]["sop_version"] for item in trace)
