"""Confirmed BIN dialect and reversible CSV exchange, without detector software."""

import json
import struct

import pytest
from test_ndt_stage4 import BASE
from test_ndt_stage4 import gateway as _gateway_fixture

from app.gateway.routers import ndt_datasets
from app.ndt.dataset_schemas import WaveformFormat
from app.ndt.waveforms import export_csv, preview_points, validate_waveform

gateway = _gateway_fixture


def test_pre_waveform_validation_key_survives_upgrade(gateway, monkeypatch):
    from app.ndt import datasets

    original_hash = datasets._request_hash

    def legacy_hash(payload):
        return original_hash({key: value for key, value in payload.items() if key != "waveform_format"})

    created = gateway.client.post(BASE, params={"filename": "old.bin"}, content=b"old raw", headers={"Content-Type": "application/octet-stream", "Idempotency-Key": "old"}).json()
    url = BASE + "/" + created["dataset_id"] + "/validate"
    body = {"expected_version": 1, "parameters": {}}
    monkeypatch.setattr(datasets, "_request_hash", legacy_hash)
    stored = gateway.client.post(url, json=body, headers={"Idempotency-Key": "legacy"})
    assert stored.status_code == 200
    monkeypatch.setattr(datasets, "_request_hash", original_hash)
    replay = gateway.client.post(url, json=body, headers={"Idempotency-Key": "legacy"})
    assert replay.status_code == 200 and replay.json() == stored.json()


def oac(records=1, **changes):
    return json.dumps({"SmpInfo_Scan": 8192, "SmpInfo_Channels": 2, "SmpInfo_SmpDatatype": 1351, "SmpInfo_dataformat": 0, "SmpInfo_SmpClk": 4.0, "SmpInfo_DetDataSaveCounter": records, **changes})


def raw_bytes(records=1):
    return b"".join(struct.pack("<ff", (i % 8192) / 8192, -((i % 8192) + 1) / 8192) for i in range(records * 8192))


def test_bin_two_records_selection_and_csv_roundtrip(tmp_path):
    path = tmp_path / "raw"
    raw = raw_bytes(2)
    path.write_bytes(raw)
    spec = WaveformFormat(kind="bin-oac-f32le-v1", oac_text=oac(2))
    metadata, status, errors = validate_waveform(path, len(raw), spec)
    assert status == "valid" and not errors
    points = preview_points(path, spec, metadata, 1, 1, 5)
    assert len(points) == 5
    assert points[0] == {"sample": 0, "time_us": 0.0, "voltage": -1 / 8192}
    assert points[-1] == {"sample": 8191, "time_us": 32764.0, "voltage": -1.0}
    exchange = tmp_path / "exchange.csv"
    with exchange.open("w", encoding="utf-8", newline="") as handle:
        handle.writelines(export_csv(path, metadata))
    csv_spec = WaveformFormat(kind="waveform-csv-v1")
    csv_metadata, status, errors = validate_waveform(exchange, exchange.stat().st_size, csv_spec)
    assert status == "valid" and not errors and csv_metadata.records == 2
    from app.ndt.waveforms import csv_rows

    reconstructed = b"".join(struct.pack("<ff", first, second) for _, _, _, first, second in csv_rows(exchange))
    assert reconstructed == raw
    assert preview_points(exchange, csv_spec, csv_metadata, 1, 1, 5) == points


@pytest.mark.parametrize("change", [{"SmpInfo_Scan": 1024}, {"SmpInfo_Channels": True}, {"SmpInfo_SmpClk": 8.0}, {"SmpInfo_DetDataSaveCounter": 0}, {"SmpInfo_SmpDatatype": 999}])
def test_unapproved_bin_dialects_are_invalid(tmp_path, change):
    path = tmp_path / "raw"
    path.write_bytes(raw_bytes())
    assert validate_waveform(path, path.stat().st_size, WaveformFormat(kind="bin-oac-f32le-v1", oac_text=oac(**change)))[1] == "invalid"


def test_missing_metadata_corruption_and_duplicate_keys(tmp_path):
    path = tmp_path / "raw"
    raw = raw_bytes()
    path.write_bytes(raw)
    assert validate_waveform(path, len(raw), WaveformFormat(kind="bin-oac-f32le-v1"))[1:] == ("needs_parameters", ["oac_required"])
    spec = WaveformFormat(kind="bin-oac-f32le-v1", oac_text=oac())
    assert validate_waveform(path, len(raw) - 1, spec)[1:] == ("invalid", ["bin_size_mismatch"])
    path.write_bytes(struct.pack("<f", float("nan")) + raw[4:])
    assert validate_waveform(path, len(raw), spec)[1:] == ("invalid", ["nonfinite_sample"])
    duplicate = oac()[:-1] + ', "SmpInfo_SmpClk": 4}'
    assert validate_waveform(path, len(raw), WaveformFormat(kind="bin-oac-f32le-v1", oac_text=duplicate))[1] == "invalid"


@pytest.mark.parametrize("row", ["0,0,0,=1+1,0\n", "0,0,0,NaN,0\n", "0,0,0,1e300,0\n", "0,0,0,0\n", "0,1,4,0,0\n", "0,0,4,0,0\n", "x" * 300 + "\n"])
def test_invalid_csv_never_becomes_valid(tmp_path, row):
    path = tmp_path / "raw"
    path.write_text("record,sample,time_us,sensor_1_v,sensor_2_v\n" + row, encoding="utf-8")
    assert validate_waveform(path, path.stat().st_size, WaveformFormat(kind="waveform-csv-v1"))[1] == "invalid"


def test_http_validation_preview_history_and_export_acl(gateway, monkeypatch):
    old_factory = ndt_datasets.get_dataset_service

    def factory():
        service = old_factory()
        service.max_file_bytes = 2 * 1024 * 1024
        return service

    monkeypatch.setattr(ndt_datasets, "get_dataset_service", factory)
    response = gateway.client.post(BASE, params={"filename": "sample.bin"}, content=raw_bytes(), headers={"Content-Type": "application/octet-stream", "Idempotency-Key": "wave"})
    assert response.status_code == 200, response.text
    first = response.json()
    url = BASE + "/" + first["dataset_id"]
    body = {"expected_version": 1, "waveform_format": {"kind": "bin-oac-f32le-v1", "oac_text": oac()}}
    valid = gateway.client.post(url + "/validate", json=body, headers={"Idempotency-Key": "wave-validate"})
    assert valid.status_code == 200, valid.text
    snapshot = valid.json()
    assert snapshot["validation_status"] == "valid" and not snapshot["analysis_ready"]
    assert gateway.client.post(url + "/validate", json=body, headers={"Idempotency-Key": "wave-validate"}).json() == snapshot
    preview = gateway.client.get(url + "/preview", params={"channel": 1, "limit": 2048})
    assert preview.status_code == 200 and len(preview.content) <= 128 * 1024
    assert preview.json()["points"][-1]["voltage"] == -1.0
    assert gateway.client.get(url + "/preview", params={"channel": 2}).status_code == 422
    assert gateway.client.get(url + "/preview", params={"record": 1}).status_code == 422
    assert gateway.client.get(url + "/preview", params={"version": 1}).json()["points"] == []
    exchange = gateway.client.get(url + "/exchange", params={"version": 2})
    assert exchange.status_code == 200
    created_csv = gateway.client.post(BASE, params={"filename": "exchange.csv"}, content=exchange.content, headers={"Content-Type": "application/octet-stream", "Idempotency-Key": "csv"}).json()
    csv_url = BASE + "/" + created_csv["dataset_id"]
    validated_csv = gateway.client.post(csv_url + "/validate", json={"expected_version": 1, "waveform_format": {"kind": "waveform-csv-v1"}}, headers={"Idempotency-Key": "csv-validate"})
    assert validated_csv.json()["validation_status"] == "valid"
    invalid = gateway.client.post(url + "/validate", json={"expected_version": 2, "waveform_format": {"kind": "bin-oac-f32le-v1", "oac_text": oac(2)}}, headers={"Idempotency-Key": "bad-metadata"}).json()
    assert invalid["validation_status"] == "invalid"
    assert gateway.client.get(url + "/preview").json()["points"] == []
    assert gateway.client.get(url + "/preview", params={"version": 2}).json()["status"] == "ready"
    assert gateway.client.get(url, params={"version": 1}).json() == first
    gateway.current_owner["id"] = "owner-b"
    assert gateway.client.get(url + "/exchange", params={"version": 2}).status_code == 404
