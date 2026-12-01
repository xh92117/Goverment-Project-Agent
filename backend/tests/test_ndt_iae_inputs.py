"""IAE pair classification and immutable dataset intake."""

import hashlib
import json
import struct

import pytest
from test_ndt_software import META, RAW, upload_pair
from test_ndt_software import software_gateway as software_gateway
from test_ndt_stage4 import BASE
from test_ndt_stage4 import gateway as gateway

from app.ndt.software_inputs import pair_metadata

IAE_RAW = b"\0" * (2 * 8192 * 4)
IAE_META = json.dumps({
    "CDC": {
        "wv_itol": 2, "iScan": 8192, "iChlNu": 1, "fSmpClk": 2,
        "Points": {"0": [0.2, 0.4, 0, 0, 0], "1": [0.2, 0.4, 0, 0, 0]},
    },
    "cObjSet": {"m_fIEVp": 4.1, "m_fDy": 0.5, "m_fYmin": 829, "m_iYNum": 1},
    "cSpec": {
        "m_iSpecAnaType": 2, "m_iDspSpec": 0, "m_iFFTType": 0, "m_iMEMMode": 0,
        "m_iMODPULSE": 0, "m_iNORML": 1, "m_iSMOOTHFFT": 0, "m_iMODSENRESN": 0,
        "m_fSENDOMFRQ": 28, "m_fSENDAMPRATIO": 0.006, "fTmax": 0.5, "fTmin": 0.003,
        "fTint": 0.001, "fxStart": 0, "fxFinal": 0.1,
    },
}).encode()


def upload_iae_pair(gateway, *, key="iae-pair", metadata=IAE_META, raw=IAE_RAW, software_id="iae"):
    params = {} if software_id is None else {"software_id": software_id}
    return gateway.client.post(
        BASE + "/pair", params=params, files={"bin": ("section.bin", raw), "metadata": ("section.oac3", metadata)},
        headers={"Idempotency-Key": key},
    )


def test_iae_pair_replay_revalidation_and_original_downloads(software_gateway):
    g = software_gateway
    response = upload_iae_pair(g)
    assert response.status_code == 200, response.text
    original = response.json()
    assert original["source_format"] == "iae-oac3-bin-v1"
    assert original["validator_version"] == "iae-structure-v1"
    assert original["validation_status"] == "valid"
    assert original["analysis_ready"] is False
    assert original["waveform"] is None
    assert original["software_metadata"]["sample_clock_unit"] is None
    assert original["software_metadata"]["spectrum_values"]["m_iSpecAnaType"] == 2
    assert original["software_metadata"]["validation_scope"] == "structure_only"
    assert upload_iae_pair(g, software_id=None).json() == original
    assert upload_iae_pair(g, metadata=IAE_META + b" ").status_code == 409

    url = BASE + "/" + original["dataset_id"]
    raw = g.client.get(url + "/raw")
    companion = g.client.get(url + "/companion")
    assert raw.content == IAE_RAW and raw.headers["x-content-sha256"] == hashlib.sha256(IAE_RAW).hexdigest()
    assert companion.content == IAE_META and companion.headers["x-content-sha256"] == hashlib.sha256(IAE_META).hexdigest()
    assert g.client.get(url + "/raw-preview").status_code == 200
    assert g.client.get(url + "/preview").json()["points"] == []

    validated = g.client.post(url + "/validate", json={"expected_version": 1}, headers={"Idempotency-Key": "validate-iae"})
    assert validated.status_code == 200, validated.text
    updated = validated.json()
    assert updated["version"] == 2
    assert updated["input_manifest_sha256"] == original["input_manifest_sha256"]
    assert updated["source_format"] == original["source_format"]
    assert updated["software_metadata"] == original["software_metadata"]
    assert g.client.get(url, params={"version": 1}).json() == original

    assert upload_pair(g).json()["source_format"] == "telegraphpole-oac3-bin-v1"
    assert len(g.client.get(BASE).json()) == 2


def test_iae_raw_preview_reads_the_selected_single_channel_record(software_gateway):
    g = software_gateway
    raw = bytearray(IAE_RAW)
    struct.pack_into("<ff", raw, (8192 + 17) * 4, -0.875, 0.625)
    uploaded = upload_iae_pair(g, raw=bytes(raw))
    assert uploaded.status_code == 200, uploaded.text
    url = BASE + "/" + uploaded.json()["dataset_id"] + "/raw-preview"
    response = g.client.get(url, params={"record": 1, "channel": 0, "limit": 128, "version": 1})
    assert response.status_code == 200, response.text
    preview = response.json()
    assert (preview["records"], preview["channels"], preview["points_per_record"]) == (2, 1, 8192)
    points = {point["sample"]: point["value"] for point in preview["points"]}
    assert (points[17], points[18]) == (-0.875, 0.625)
    assert preview["amplitude_unit"] is None and preview["sample_interval_unit"] is None
    full = g.client.get(url, params={"record": 1, "limit": 8192})
    assert full.status_code == 200, full.text
    full_points = full.json()["points"]
    assert [point["sample"] for point in full_points] == list(range(8192))
    assert [point["value"] for point in full_points[17:19]] == [-0.875, 0.625]
    zoomed = g.client.get(url, params={"record": 1, "start_sample": 16, "end_sample": 20, "limit": 128})
    assert zoomed.status_code == 200, zoomed.text
    assert [(point["sample"], point["value"]) for point in zoomed.json()["points"]] == [
        (16, 0), (17, -0.875), (18, 0.625), (19, 0),
    ]
    assert g.client.get(url, params={"start_sample": 8190, "end_sample": 8193}).status_code == 422
    assert g.client.get(url, params={"channel": 1}).status_code == 422


def test_iae_pair_conflicts_and_size_mismatch_publish_nothing(software_gateway):
    g = software_gateway
    wrong_software = upload_iae_pair(g, software_id="telegraphpole")
    assert wrong_software.status_code == 422 and "IAE" in wrong_software.json()["detail"]
    pole = upload_iae_pair(g, metadata=META, raw=RAW)
    assert pole.status_code == 422 and "电杆" in pole.json()["detail"]
    truncated = upload_iae_pair(g, raw=IAE_RAW[:-1], software_id=None)
    assert truncated.status_code == 422 and "BIN 大小" in truncated.json()["detail"]
    assert g.client.get(BASE).json() == []


@pytest.mark.parametrize(("section", "field", "value", "match"), [
    ("CDC", "Points", {"0": [0] * 5, "2": [0] * 5}, r"CDC\.Points"),
    ("cObjSet", "m_fIEVp", 1e50, r"cObjSet\.m_fIEVp"),
    ("cObjSet", "fHDesign", 10, "同时包含"),
    ("cSpec", "m_iSpecAnaType", True, r"cSpec\.m_iSpecAnaType"),
])
def test_iae_pair_rejects_malformed_declarations(section, field, value, match):
    data = json.loads(IAE_META)
    data[section][field] = value
    with pytest.raises(ValueError, match=match):
        pair_metadata(json.dumps(data).encode(), len(IAE_RAW))
