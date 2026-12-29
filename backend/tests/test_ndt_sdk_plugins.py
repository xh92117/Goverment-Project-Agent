"""Verify the real CLI boundary through both project entrypoints."""

import asyncio
import hashlib
import json
import os
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from test_ndt_iae_inputs import IAE_META, IAE_RAW, upload_iae_pair
from test_ndt_software import BASE, SOFTWARE, upload_pair
from test_ndt_software import software_gateway as software_gateway
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage4 import upload
from test_ndt_stage7 import call
from test_ndt_stage7 import ndt as ndt

from app.gateway.routers import ndt_datasets
from app.ndt.analysis.worker import NativeAnalysisWorker
from app.ndt.conversation_inputs import ConversationInputs
from app.ndt.software import SoftwareCatalog
from app.ndt.software_plugin import PROTOCOL, binding_path, read_binding
from app.ndt.software_runtime import digest

ROOT = Path(__file__).resolve().parents[2]
PROJECT = SOFTWARE.removesuffix("/software")
FIXTURE = """
import json, sys
from pathlib import Path
from PIL import Image
verb, = sys.argv[1:]
request = json.load(sys.stdin)
assert Path(request['raw']).is_file()
protocol = request['protocol']
if verb == 'preflight':
    effective = request['parameters']
    resolution = {'effective_parameters': effective}
    if request['software_id'] == 'iae':
        effective = {key: effective.get(key, {'value': 500, 'source': 'sdk_default', 'unit': '像素'})
                     for key in ('image_width', 'image_height')}
        resolution = {
            'effective_parameters': {**effective, 'analysis_method': request['parameters'].get('analysis_method', {
                'value': 'sdk_default', 'source': 'sdk_default', 'unit': '选项',
            })},
            'image_size': {'width': int(effective['image_width']['value']), 'height': int(effective['image_height']['value'])},
        }
    result = {'input_format': request['dataset']['source_format'], 'parameter_resolution': resolution}
else:
    result = {'outcome': 'succeeded'}
    if request['software_id'] == 'iae':
        size = request['parameter_resolution']['image_size']
        Image.new('RGB', (size['width'], size['height']), (22, 48, 90)).save('result.bmp')
        result['image_bmp'] = 'result.bmp'
        if request['operation_version'] in ('1.2.0', '1.3.0'):
            fft = request['parameters'].get('analysis_method', {}).get('value') == 'fft'
            result['iae_result'] = {
                'schema_version': 'iae-result-v1',
                'axes': {'x_start': 0.1, 'x_end': 0.6, 'y_start': 720, 'y_end': 721, 'y_unit': 'm',
                         'x_quantity': 'frequency' if fft else 'depth', 'x_unit': 'sdk_frequency' if fft else 'm'},
                'evaluation': {
                    'mileage_start_m': 720, 'point_interval_m': 1, 'impacts_per_point': 1,
                    'direction': '水平', 'wave_speed_km_s': 4.1, 'auto_wave_speed_correction': False,
                    'design_thickness_m': [0.5] * 8, 'point_distances_m': [0.0] * 8,
                },
                'mileage': {'records': 1, 'last_point_m': 720, 'filename_range_m': None, 'filename_matches_points': None},
            }
    else:
        value = {'software': request['software_id'], 'records': 1}
        result.update(vendor_result=value, vendor_json=json.dumps(value), record_results=[{'record': 1}])
sys.stdout.write(json.dumps({'protocol': protocol, **result}))
"""


def install_plugin(software_id, *, descriptor="plugin.json", source=FIXTURE):
    path = SoftwareCatalog().root / software_id / descriptor
    package_hash = digest(path)
    registration = binding_path(software_id, package_hash)
    registration.parent.mkdir(parents=True, exist_ok=True)
    program = registration.with_suffix(".py")
    program.write_text(source, encoding="utf-8")
    registration.write_text(json.dumps({"program": program.name, "sha256": digest(program)}), encoding="utf-8")
    return registration, program


@pytest.mark.parametrize(("software_id", "version"), [("telegraphpole", "1.6.0"), ("iae", "1.5.0")])
def test_checkout_loads_the_sdk_plugin(monkeypatch, software_id, version):
    monkeypatch.setenv("NDT_SOFTWARE_RUNTIME_ROOT", str(ROOT / "instrument-sdks"))
    monkeypatch.delenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", raising=False)
    package, package_digest = SoftwareCatalog().get(software_id)
    assert package.adapter_id == PROTOCOL and package.version == version
    registration = binding_path(software_id, package_digest)
    binding = read_binding(registration)
    assert binding.enabled and binding.sha256 == digest(registration.with_name(binding.program))


def pinned(dataset):
    return {"dataset_id": dataset["dataset_id"], "dataset_version": dataset["version"], "raw_sha256": dataset["raw_sha256"],
            "input_manifest_sha256": dataset["input_manifest_sha256"]}


def analyze(g, ndt, dataset, package, *, conversation, parameters=None, key="analyze"):
    operation = package["operations"][0]
    request = {
        **pinned(dataset), "recipe_id": operation["recipe_id"], "recipe_version": operation["recipe_version"],
        "software_version": package["version"], "package_sha256": package["package_sha256"], "parameters": parameters or {},
    }
    if conversation:
        response = call(ndt, operation="submit", request=request, idempotency_key=key)
        assert response["state"] == "succeeded", response
        return response["data"]
    response = g.client.post(PROJECT + "/analyses", json=request, headers={"Idempotency-Key": key})
    assert response.status_code == 202, response.text
    return response.json()


@pytest.mark.parametrize("software_id", ["telegraphpole", "iae"])
def test_plugin_runs_through_workbench_and_conversation(software_gateway, ndt, tmp_path, monkeypatch, software_id):
    g = software_gateway
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    registration, _ = install_plugin(software_id)
    uploaded = upload_iae_pair(g) if software_id == "iae" else upload_pair(g)
    assert uploaded.status_code == 200, uploaded.text
    dataset = uploaded.json()
    if software_id == "iae":
        saved = g.client.post(f"{BASE}/{dataset['dataset_id']}/validate", json={
            "expected_version": dataset["version"], "parameters": {
                "analysis_method": {"value": "mem", "source": "saved", "unit": "选项"},
            },
        }, headers={"Idempotency-Key": "save-iae-method"})
        assert saved.status_code == 200, saved.text
        dataset = saved.json()
    assert g.client.post(SOFTWARE + "/match", json={"inputs": [pinned(dataset)]}).json()["candidates"][0]["software_id"] == software_id
    package = next(item for item in g.client.get(SOFTWARE).json() if item["software_id"] == software_id)
    operation = package["operations"][0]
    ndt.software_skills = {}
    ndt.conversation_inputs = ConversationInputs.model_validate({"inputs": [pinned(dataset)]})
    selection = {"software_id": software_id, "software_version": package["version"],
                 "package_sha256": package["package_sha256"], "operation_id": operation["id"]}
    goal = "生成等值线图" if software_id == "iae" else "进行电杆分析"
    match = call(ndt, operation="software_match", request={"goal": goal})
    assert [candidate["software_id"] for candidate in match["data"]["candidates"]] == [software_id]
    sop = call(ndt, operation="software_sop", **selection)
    assert sop["data"]["skill_name"] is None and sop["data"]["parameter_contract"]["result_kind"] == operation["result_kind"]
    checked = call(ndt, operation="software_preflight", request={**selection, "inputs": [pinned(dataset)]})
    assert checked["data"]["items"][0]["can_submit"] and not checked["data"]["creates_tasks"]
    if software_id == "iae":
        assert checked["data"]["items"][0]["parameter_resolution"]["effective_parameters"]["analysis_method"]["value"] == "sdk_default"
    assert g.client.get(PROJECT + "/analyses").json() == []

    http = analyze(g, ndt, dataset, package, conversation=False, key="http")
    parameters = {
        "image_width": {"value": 640, "unit": "像素", "source": "user"},
        "analysis_method": {"value": "fft", "unit": "选项", "source": "user"},
    } if software_id == "iae" else {}
    chat = analyze(g, ndt, dataset, package, conversation=True, parameters=parameters, key="chat")
    assert analyze(g, ndt, dataset, package, conversation=True, parameters=parameters, key="chat")["analysis_id"] == chat["analysis_id"]
    assert http["analysis_id"] != chat["analysis_id"]

    # Disabling new submissions preserves the frozen programs for queued work.
    binding = json.loads(registration.read_text(encoding="utf-8"))
    registration.write_text(json.dumps({**binding, "enabled": False}), encoding="utf-8")
    assert next(item for item in g.client.get(SOFTWARE).json() if item["software_id"] == software_id)["package_sha256"] != package["package_sha256"]
    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    for task, entrypoint in ((http, "workbench"), (chat, "conversation")):
        assert asyncio.run(worker.run_once())
        url = PROJECT + "/analyses/" + task["analysis_id"]
        result = (call(ndt, operation="result", analysis_id=task["analysis_id"])["data"] if entrypoint == "workbench"
                  else g.client.get(url + "/result").json())
        assert result["state"] == "succeeded", result
        assert result["provenance"]["entrypoint"] == entrypoint
        assert result["provenance"]["executor_sha256"] == binding["sha256"]
        if software_id == "iae":
            method = result["provenance"]["parameter_resolution"]["effective_parameters"]["analysis_method"]["value"]
            assert method == ("fft" if entrypoint == "conversation" else "sdk_default")
            iae = result["iae_result"]
            assert iae["axes"]["x_quantity"] == ("frequency" if method == "fft" else "depth")
            assert iae["mileage"]["last_point_m"] == 720
            assert iae["evaluation"]["direction"] == "水平"
            download = g.client.get(url + "/result/raw")
            assert download.json() == iae and download.headers["content-disposition"] == 'attachment; filename="iae-result.json"'
            assert download.headers["x-content-sha256"] == hashlib.sha256(download.content).hexdigest()
            for kind, fmt in (("original", "BMP"), ("preview", "PNG")):
                artifact = g.client.get(f"{url}/result/images/{kind}")
                assert artifact.status_code == 200
                assert hashlib.sha256(artifact.content).hexdigest() == result["images"][kind]["sha256"]
                with Image.open(BytesIO(artifact.content)) as decoded:
                    assert decoded.format == fmt and decoded.size == (640 if entrypoint == "conversation" else 500, 500)
                    assert decoded.getpixel((0, 0)) == (22, 48, 90)
        else:
            assert result["vendor_result"]["software"] == "telegraphpole"
            assert result["record_results"] == [{"record": 1}]


@pytest.mark.parametrize("mismatch", [None, "aggregate", "records", "defects"])
def test_linux_pole_receipt_checks_projections_and_preserves_raw_json(software_gateway, ndt, tmp_path, monkeypatch, mismatch):
    g = software_gateway
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    aggregate = {
        "schemaVersion": "0.3", "roundCount": 1, "channelCount": 2, "scanPoints": 8192,
        "Fcu": 96.61, "fB": 1.85, "fL": 10, "finclination": 0.35,
    }
    measurements = {"fBottom": 8, "fH": 10, "fTeB": 1, "fTeT": 2, "fTs": 3, "fV": 4}
    raw = {
        **aggregate,
        "Results": [{**measurements, "index": 1, "bAbnormality": False}],
        "sDetectDefects": {"defects": [], "solvems": 10},
    }
    if mismatch == "defects":
        raw["sDetectDefects"]["defects"] = ["unexpected"]
    vendor_json = json.dumps(raw, indent=2)
    records = [{"record_index": 0, "measurements": {**measurements, "bAbnormality": "false"}}]
    reply = {"vendor_result": dict(aggregate), "vendor_json": vendor_json, "record_results": records}
    if mismatch == "aggregate":
        reply["vendor_result"]["Fcu"] = 1
    elif mismatch == "records":
        records[0]["measurements"]["fH"] = 1
    fixture = FIXTURE.replace(
        "sys.stdout.write(",
        f"if verb == 'run':\n    result.update({reply!r})\nsys.stdout.write(",
    )
    install_plugin("telegraphpole", source=fixture)
    dataset = upload_pair(g).json()
    package = next(item for item in g.client.get(SOFTWARE).json() if item["software_id"] == "telegraphpole")
    task = analyze(g, ndt, dataset, package, conversation=False)
    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    assert asyncio.run(worker.run_once())
    url = f"{PROJECT}/analyses/{task['analysis_id']}/result"
    result = g.client.get(url).json()
    download = g.client.get(url + "/raw")
    if mismatch is None:
        assert result["state"] == "succeeded", result
        assert result["vendor_result"] == aggregate and result["record_results"] == records
        assert download.content == vendor_json.encode("utf-8")
    else:
        assert result["state"] == "failed" and result["error_code"] == "invalid_plugin_reply"
        assert download.status_code == 409


def test_iae_data_operation_rejects_a_success_reply_without_sdk_data(software_gateway, ndt, tmp_path, monkeypatch):
    g = software_gateway
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    registration, program = install_plugin("iae")
    program.write_text(FIXTURE.replace("if request['operation_version'] in ('1.2.0', '1.3.0'):", "if False:"), encoding="utf-8")
    registration.write_text(json.dumps({"program": program.name, "sha256": digest(program)}), encoding="utf-8")
    dataset = upload_iae_pair(g).json()
    package = next(item for item in g.client.get(SOFTWARE).json() if item["software_id"] == "iae")
    task = analyze(g, ndt, dataset, package, conversation=False)
    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    assert asyncio.run(worker.run_once())
    result = g.client.get(f"{PROJECT}/analyses/{task['analysis_id']}/result").json()
    assert result["state"] == "failed" and result["error_code"] == "invalid_plugin_reply"
    assert "iae_result" not in result and "images" not in result


def test_unregistered_recipe_is_claimed_even_after_program_disappears(software_gateway, ndt, tmp_path, monkeypatch):
    g = software_gateway
    package_root = tmp_path / "packages"
    package_path = package_root / "other-sdk" / "manifest.json"
    package_path.parent.mkdir(parents=True)
    data = json.loads((ROOT / "configs/ndt-software/telegraphpole/plugin.json").read_bytes())
    data.update(software_id="other-sdk")
    package_path.write_text(json.dumps(data), encoding="utf-8")
    (package_root / "broken").mkdir()
    (package_root / "broken/manifest.json").write_text("{", encoding="utf-8")
    monkeypatch.setenv("NDT_SOFTWARE_PACKAGES_DIR", str(package_root))
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path / "deployments"))
    _, program = install_plugin("other-sdk", descriptor="manifest.json")
    package, = g.client.get(SOFTWARE).json()
    assert package["adapter_id"] == PROTOCOL
    dataset = upload_pair(g).json()
    first = analyze(g, ndt, dataset, package, conversation=False, key="first")
    second = analyze(g, ndt, dataset, package, conversation=False, key="second")
    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    assert asyncio.run(worker.run_once())
    path = PROJECT + "/analyses/"
    assert g.client.get(path + first["analysis_id"] + "/result").json()["state"] == "succeeded"
    program.write_text("raise SystemExit(123)", encoding="utf-8")
    assert asyncio.run(worker.run_once())
    result = g.client.get(path + second["analysis_id"] + "/result").json()
    assert result["state"] == "failed" and result["error_code"] == "plugin_unavailable"


def test_resume_pair_uses_the_original_project_version_and_replays(software_gateway):
    g = software_gateway
    pending = upload(g, filename="section.bin", raw=IAE_RAW).json()
    payload = {"params": {"resume_dataset_id": pending["dataset_id"], "resume_version": pending["version"]},
               "files": {"metadata": ("section.oac3", IAE_META)}, "headers": {"Idempotency-Key": "complete-pair"}}
    completed = g.client.post(BASE + "/pair", **payload)
    assert completed.status_code == 200, completed.text
    pair = completed.json()
    assert pair["raw_sha256"] == pending["raw_sha256"] and pair["source_format"] == "iae-oac3-bin-v1"
    assert g.client.post(BASE + "/pair", **payload).json() == pair
    g.current_owner["id"] = "other-owner"
    assert g.client.post(BASE + "/pair", **payload).status_code == 404


def test_plugin_queue_recovers_and_cancels_the_running_process(software_gateway, ndt, tmp_path, monkeypatch):
    g = software_gateway
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    registration, program = install_plugin("telegraphpole")
    program.write_text(FIXTURE.replace(
        "    result = {'outcome': 'succeeded'}",
        "    import time\n    Path(__file__).with_suffix('.started').touch()\n    time.sleep(20)\n    result = {'outcome': 'succeeded'}",
    ), encoding="utf-8")
    registration.write_text(json.dumps({"program": program.name, "sha256": digest(program)}), encoding="utf-8")
    package = next(item for item in g.client.get(SOFTWARE).json() if item["software_id"] == "telegraphpole")
    dataset = upload_pair(g).json()
    first = analyze(g, ndt, dataset, package, conversation=False)
    url = f"{PROJECT}/analyses/{first['analysis_id']}"
    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    assert asyncio.run(worker.repository.claim_next("interrupted-test"))
    asyncio.run(worker.repository.recover_interrupted())
    interrupted = g.client.get(url).json()
    assert interrupted["state"] == "needs_attention"
    retry = g.client.post(url + "/retry", json={"expected_revision": interrupted["revision"]}, headers={"Idempotency-Key": "retry"})
    assert retry.status_code < 300, retry.text
    analysis_id = retry.json()["analysis_id"]
    retry_url = f"{PROJECT}/analyses/{analysis_id}"

    async def cancel_while_running():
        processing = asyncio.create_task(worker.run_once())
        try:
            async with asyncio.timeout(10):
                while True:
                    status = (await asyncio.to_thread(g.client.get, retry_url)).json()
                    if status["attempt"] and program.with_suffix(".started").is_file():
                        break
                    await asyncio.sleep(0.05)
                cancelled = await asyncio.to_thread(
                    g.client.post, retry_url + "/cancel", json={"expected_revision": status["revision"]},
                    headers={"Idempotency-Key": "cancel-retry"},
                )
                assert cancelled.status_code < 300, cancelled.text
                assert await processing
        finally:
            worker.stopping.set()
            await asyncio.gather(processing, return_exceptions=True)

    asyncio.run(cancel_while_running())
    result = g.client.get(retry_url + "/result").json()
    assert result["state"] == "cancelled" and result["error_code"] == "cancelled" and result["vendor_result"] is None


@pytest.mark.skipif(os.environ.get("NDT_RUN_REAL_POLE_PLUGIN") != "1", reason="requires the target machine's Windows SDK and license")
def test_real_pole_legacy_and_both_plugin_entrypoints(software_gateway, ndt, tmp_path, monkeypatch):
    g = software_gateway
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    source = ROOT / "instrument-sdks/telegraphpole/windows"
    monkeypatch.setenv("NDT_SOFTWARE_RUNTIME_ROOT", str(source.parents[1]))
    uploaded = upload_pair(g, metadata=(source / "1.oac3").read_bytes(), raw=(source / "1.bin").read_bytes())
    assert uploaded.status_code == 200, uploaded.text
    dataset = uploaded.json()

    def pole():
        return next(item for item in g.client.get(SOFTWARE).json() if item["software_id"] == "telegraphpole")

    old = analyze(g, ndt, dataset, pole(), conversation=False, key="old")
    monkeypatch.delenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR")
    plugin = pole()
    assert plugin["adapter_id"] == PROTOCOL
    new = [analyze(g, ndt, dataset, plugin, conversation=chat, key=f"plugin-{chat}") for chat in (False, True)]
    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    results = []
    for task in [old, *new]:
        assert asyncio.run(worker.run_once())
        result = g.client.get(f"{PROJECT}/analyses/{task['analysis_id']}/result").json()
        assert result["state"] == "succeeded", result
        results.append(result)
    for result in results[1:]:
        assert result["vendor_json"] == results[0]["vendor_json"] and result["record_results"] == results[0]["record_results"]
    print(json.dumps({"dataset_sha256": dataset["raw_sha256"], "input_manifest_sha256": dataset["input_manifest_sha256"],
                      "tasks": [task["analysis_id"] for task in [old, *new]], "records": len(results[0]["record_results"]),
                      "vendor_json_sha256": hashlib.sha256(results[0]["vendor_json"].encode()).hexdigest()}))
