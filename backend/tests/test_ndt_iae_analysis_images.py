"""The IAE queue accepts and serves image evidence from a synthetic runner."""

import asyncio
import hashlib
import stat
from io import BytesIO

import pytest
from PIL import Image
from test_ndt_iae_inputs import upload_iae_pair
from test_ndt_software import software_gateway  # noqa: F401
from test_ndt_stage4 import gateway  # noqa: F401

from app.gateway.routers import ndt_datasets
from app.ndt.analysis.worker import NativeAnalysisWorker
from app.ndt.iae_results import parse_sdk_result
from app.ndt.schemas import NdtDeliverableCreateRequest
from app.ndt.software_adapters import adapter_for_recipe

PROJECT = "/api/ndt/projects/ndt-project"


@pytest.mark.parametrize("dimensions, structured", [((640, 500), True), ((640, 500), False), ((500, 500), False), (None, False)])
def test_iae_queue_accepts_only_valid_images_with_requested_size(software_gateway, monkeypatch, dimensions, structured):  # noqa: F811
    g = software_gateway
    adapter = adapter_for_recipe("iae.impact-echo-contour")
    monkeypatch.setattr(adapter, "runtime", lambda _: {"state": "ready", "can_execute": True, "blockers": [], "warnings": []})

    def run(work, _raw, _companion, snapshot, _stop, parameters):
        assert parameters["image_width"]["value"] == 640
        work.mkdir(parents=True)
        if dimensions is None:
            (work / "result.bmp").write_bytes(b"BM\x01\x02broken output")
        else:
            Image.new("RGB", dimensions, (22, 48, 90)).save(work / "result.bmp")
        result = {"outcome": "succeeded", "error_code": None, "image_bmp": "result.bmp"}
        if structured:
            records = snapshot["software_metadata"]["records"]
            result["iae_result"] = parse_sdk_result({
                "coordinates": {"x_start": 50.0, "x_end": 80.0, "y_start": 10.0, "y_end": 10.0 + records},
                "direction_utf8_hex": "",
                "mileage_start_m": 10.0,
                "point_interval_m": 1.0,
                "impacts_per_point": 1,
                "wave_speed_km_s": 4.0,
                "auto_wave_speed_correction": False,
                "design_thickness_m": [0.0] * 8,
                "point_distances_m": [0.0] * 8,
            }, filename=snapshot["filename"], records=records, method="fft").model_dump(mode="json")
        return result

    monkeypatch.setattr(adapter, "execute", run)
    uploaded = upload_iae_pair(g)
    assert uploaded.status_code == 200, uploaded.text
    dataset = uploaded.json()
    package = next(item for item in g.client.get(PROJECT + "/software").json() if item["software_id"] == "iae")
    operation = package["operations"][0]
    request = {
        "dataset_id": dataset["dataset_id"],
        "dataset_version": dataset["version"],
        "raw_sha256": dataset["raw_sha256"],
        "input_manifest_sha256": dataset["input_manifest_sha256"],
        "software_version": package["version"],
        "package_sha256": package["package_sha256"],
        "recipe_id": operation["recipe_id"],
        "recipe_version": operation["recipe_version"],
        "parameters": {"image_width": {"value": 640, "unit": "像素", "source": "user"}},
    }
    headers = {"Idempotency-Key": "iae-analysis"}
    submitted = g.client.post(PROJECT + "/analyses", json=request, headers=headers)
    assert submitted.status_code == 202, submitted.text
    task = submitted.json()
    assert g.client.post(PROJECT + "/analyses", json=request, headers=headers).json()["analysis_id"] == task["analysis_id"]
    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    assert asyncio.run(worker.run_once())
    url = PROJECT + "/analyses/" + task["analysis_id"]
    response = g.client.get(url + "/result")
    assert response.status_code == 200, response.text
    result = response.json()
    publication = {"source_project_id": "ndt-project", "analysis_id": task["analysis_id"]}
    publish_url = PROJECT + "/published-results"
    publish_headers = {"Idempotency-Key": "publish-iae"}
    assert result["vendor_result"] is None
    if dimensions != (640, 500):
        assert result["state"] == "failed" and result["error_code"] == "result_image_invalid"
        assert "images" not in result
        assert g.client.get(url + "/result/images/preview").status_code == 404
        assert g.client.post(publish_url, json=publication, headers=publish_headers).status_code == 409
        return

    assert result["state"] == "succeeded" and result["result_id"]
    effective = result["provenance"]["parameter_resolution"]["effective_parameters"]
    assert effective["image_width"]["value"] == 640 and effective["image_height"]["value"] == 500
    images = result["images"]
    assert images["preview"]["derived_from_artifact_id"] == images["original"]["artifact_id"]
    for kind, media_type in (("original", "image/bmp"), ("preview", "image/png")):
        image = g.client.get(url + "/result/images/" + kind)
        assert image.status_code == 200 and image.headers["content-type"] == media_type
        assert image.headers["x-content-sha256"] == images[kind]["sha256"] == hashlib.sha256(image.content).hexdigest()
        assert image.headers["cache-control"] == "private, no-store"
        with Image.open(BytesIO(image.content)) as decoded:
            assert decoded.size == (640, 500) and decoded.getpixel((0, 0)) == (22, 48, 90)

    published = g.client.post(publish_url, json=publication, headers=publish_headers)
    assert published.status_code == 200, published.text
    row = published.json()
    assert row["source_result_id"] == result["result_id"]
    facts = row["metrics"]
    assert facts["图像尺寸（像素）"] == {"宽": 640, "高": 500}
    assert "工程结论需另有依据" in facts["使用限制"]
    if structured:
        assert facts["图像横轴（频率，单位待确认）"] == {"左端": 50.0, "右端": 80.0}
        assert facts["测点里程（米）"]["末点"] == 10.0 + facts["记录数"] - 1
    else:
        assert facts["数据说明"] == "此图件未附坐标和测点数据。"
        assert "记录数" not in facts
    assert g.client.post(publish_url, json=publication, headers=publish_headers).json() == row
    assert g.client.get(publish_url).json() == [row]
    assert g.client.get(url + "/result").json() == result

    async def create_report():
        projects = ndt_datasets.get_dataset_service().projects
        report = await projects.create_deliverable("ndt-project", NdtDeliverableCreateRequest(
            kind="report", title="冲击回波报告草稿", content="等值线图尺寸为 640 × 500 像素。工程结论需另有依据。",
            published_result_ids=[row["published_result_id"]],
        ), idempotency_key="iae-report", enforce_report_policy=True)
        return await projects.get_current_deliverable_version(report.deliverable_id)

    assert asyncio.run(create_report()).published_result_ids == [row["published_result_id"]]

    target = g.client.post("/api/ndt/projects", json={
        "project_id": "ndt-low", "name": "低应变演示目标", "metadata": {"schema_version": "1.1.0", "method": "low_strain"},
    }, headers={"Idempotency-Key": "iae-conflict-target"})
    assert target.status_code == 200, target.text
    denied = g.client.post("/api/ndt/projects/ndt-low/published-results", json=publication, headers={"Idempotency-Key": "iae-conflict"})
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "project_method_conflict"
    assert "低应变法" in denied.json()["detail"]["message"]

    g.current_owner["id"] = "other-owner"
    assert g.client.get(url + "/result/images/preview").status_code == 404
    assert g.client.post(publish_url, json=publication, headers=publish_headers).status_code == 404
    g.current_owner["id"] = "owner-a"
    status = g.client.get(url).json()
    path = g.paths.user_dir("owner-a") / "ndt/analyses" / task["analysis_id"] / status["attempt"]["attempt_id"] / "preview.png"
    path.chmod(stat.S_IWRITE | stat.S_IREAD)
    content = path.read_bytes()
    path.write_bytes(b"!" + content[1:])
    assert g.client.get(url + "/result/images/preview").status_code == 409
    original = path.with_name("result.bmp")
    original.chmod(stat.S_IWRITE | stat.S_IREAD)
    image = original.read_bytes()
    original.write_bytes(b"!" + image[1:])
    assert g.client.post(publish_url, json=publication, headers={"Idempotency-Key": "changed-original"}).status_code == 409
