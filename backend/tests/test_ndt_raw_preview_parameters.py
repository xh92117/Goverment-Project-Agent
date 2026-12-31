import json
import stat
import struct
import threading

import pytest
from test_ndt_software import META, SOFTWARE, body_for, software_gateway as software_gateway, upload_pair
from test_ndt_stage4 import BASE, gateway as gateway

from app.ndt.dataset_schemas import MAX_RAW_PREVIEW_POINTS
from app.ndt.software_runtime import execute_vendor, pole_arguments


def parameters(mode="0", design=10.0, exposed=8.0, mark=0.0):
    return {name: {"value": value, "unit": "选项" if name == "pole_mode" else "原文件长度单位", "source": "人工确认"}
            for name, value in zip(("pole_mode", "design_length", "exposed_length", "mark_height"), (mode, design, exposed, mark), strict=True)}


def test_raw_preview_layout_extrema_limits_and_ownership(software_gateway):
    g = software_gateway
    meta = json.loads(META)
    meta["CDC"]["wv_itol"] = 2
    samples = [(float(i + record * 10000), float(-i - record * 10000)) for record in range(2) for i in range(8192)]
    samples[333] = (90000.0, -90000.0)
    raw = b"".join(struct.pack("<ff", *row) for row in samples)
    item = upload_pair(g, raw=raw, metadata=json.dumps(meta).encode()).json()
    url = BASE + "/" + item["dataset_id"] + "/raw-preview"
    result = g.client.get(url + "?limit=128").json()
    assert result["amplitude_unit"] is None and result["sample_interval_unit"] is None
    assert len(result["points"]) <= 128
    assert {"sample": 333, "value": 90000.0} in result["points"]
    second = g.client.get(url + "?record=1&channel=1").json()
    assert second["points"][0] == {"sample": 0, "value": -10000.0}
    assert second["points"][-1] == {"sample": 8191, "value": -18191.0}
    assert g.client.get(url + f"?limit={MAX_RAW_PREVIEW_POINTS}").status_code == 200
    for query in ("record=2", "channel=2", "record=-1", "limit=3", f"limit={MAX_RAW_PREVIEW_POINTS + 1}"):
        assert g.client.get(url + "?" + query).status_code == 422
    g.current_owner["id"] = "owner-b"
    assert g.client.get(url).status_code == 404
    g.current_owner["id"] = "owner-a"
    path = g.paths.user_dir("owner-a") / "ndt/datasets" / item["raw_artifact_id"] / "metadata"
    path.chmod(stat.S_IWRITE | stat.S_IREAD)
    path.write_bytes(b"{}")
    assert g.client.get(url).status_code == 409


def test_parameter_admission_does_not_silently_run_original(software_gateway, tmp_path):
    g = software_gateway
    item = upload_pair(g).json()
    body = body_for(g, item)
    body["inputs"][0]["parameters"] = parameters()
    response = g.client.post(SOFTWARE + "/preflight", json=body)
    assert response.status_code == 200, response.text
    row = response.json()["items"][0]
    assert row["input_ready"] and not row["can_submit"]
    assert any("签名" in msg for check in row["checks"] for msg in check["messages"])
    blocked = execute_vendor(tmp_path / "not-created", tmp_path / "missing.bin", tmp_path / "missing.oac3", {}, threading.Event(), parameters())
    assert blocked["error_code"] == "parameter_runtime_unverified" and blocked["vendor_result"] is None
    assert not (tmp_path / "not-created").exists()
    assert g.client.get("/api/ndt/projects/ndt-project/analyses").json() == []


def test_set_pole_info_arguments_and_constraints():
    assert pole_arguments({}) == []
    assert pole_arguments(parameters()) == ["0", "10.0", "8.0", "0.0"]
    assert pole_arguments(parameters(mode="1", design=0.0))[0] == "1"
    for bad in (parameters(mode="2"), parameters(design=7.0), parameters(exposed=0.0), parameters(mark=-1.0), parameters(design=float("nan")), {"design_length": parameters()["design_length"]}):
        with pytest.raises(ValueError):
            pole_arguments(bad)
