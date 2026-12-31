"""Native queue, actual vendor protocol and immutable result acceptance."""

import asyncio
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest
from sqlalchemy import func, select
from test_ndt_software import software_gateway, upload_pair  # noqa: F401
from test_ndt_stage4 import gateway as gateway

from app.gateway.routers import ndt_datasets
from app.ndt.analysis import AnalysisCancelRequest, AnalysisService
from app.ndt.analysis.repository import AnalysisRepository
from app.ndt.analysis.worker import NativeAnalysisWorker, _acquire_worker_lock
from app.ndt.models import NdtAnalysisResultRow
from app.ndt.software_adapters import TelegraphPoleAdapter
from app.ndt.software_runtime import NativeExecutionError, PosixProcessGroup, WindowsJob, execute_vendor, parse_vendor_output, runtime_directory, runtime_status

BASE = "/api/ndt/projects/ndt-project"
SDK = Path(__file__).resolve().parents[2] / "instrument-sdks/telegraphpole/windows"


@pytest.fixture()
def native(software_gateway, tmp_path, monkeypatch):  # noqa: F811
    if os.name != "nt" or not (SDK / "TelegraphPole.lic").is_file():
        if os.getenv("NDT_REQUIRE_SDK_LICENSE") == "1":
            pytest.fail("The required licensed Windows vendor sample is unavailable")
        pytest.skip("The actual licensed Windows vendor sample is required")
    runtime = tmp_path / "instrument-sdks/telegraphpole/windows"
    runtime.mkdir(parents=True)
    for name in ("demo.exe", "TelegraphPole.dll", "TelegraphPole.lic"):
        shutil.copy2(SDK / name, runtime / name)
    monkeypatch.setenv("NDT_SOFTWARE_RUNTIME_ROOT", str(runtime.parents[1]))
    response = upload_pair(software_gateway, raw=(SDK / "1.bin").read_bytes(), metadata=(SDK / "1.oac3").read_bytes())
    assert response.status_code == 200, response.text
    software_gateway.dataset = response.json()
    software_gateway.runtime = runtime
    return software_gateway


def request_body(g):
    software = next(item for item in g.client.get(BASE + "/software").json() if item["software_id"] == "telegraphpole")
    return {
        "dataset_id": g.dataset["dataset_id"],
        "dataset_version": g.dataset["version"],
        "raw_sha256": g.dataset["raw_sha256"],
        "input_manifest_sha256": g.dataset["input_manifest_sha256"],
        "recipe_id": software["operations"][0]["recipe_id"],
        "recipe_version": software["operations"][0]["recipe_version"],
        "software_version": software["version"],
        "package_sha256": software["package_sha256"],
        "parameters": {},
    }


def submit(g, key="job", **changes):
    response = g.client.post(BASE + "/analyses", json={**request_body(g), **changes}, headers={"Idempotency-Key": key})
    assert response.status_code == 202, response.text
    return response.json()


def worker(g):
    return NativeAnalysisWorker(g.session_factory, g.paths, lambda owner: ndt_datasets.get_dataset_service())


def licensed_result(g, url):
    response = g.client.get(url + "/result")
    assert response.status_code == 200, response.text
    result = response.json()
    if result["state"] == "failed" and result["error_code"] == "license_invalid" and os.getenv("NDT_REQUIRE_SDK_LICENSE") != "1":
        pytest.skip("Host SDK license unavailable (license_invalid)")
    return result


def test_default_source_sdk_runs_with_isolated_user_workspace(native, monkeypatch):
    monkeypatch.delenv("NDT_SOFTWARE_RUNTIME_ROOT")
    assert runtime_directory() == SDK
    assert not runtime_directory().is_relative_to(native.paths.base_dir)
    job = submit(native, key="source-installation")
    assert asyncio.run(worker(native).run_once())
    result = licensed_result(native, BASE + "/analyses/" + job["analysis_id"])
    assert result["state"] == "succeeded" and result["vendor_result"]["Fcu"] == 96.61


@pytest.mark.parametrize("platform_name", ["windows", "linux"])
def test_sdk_lookup_is_independent_of_working_directory_and_data_home(tmp_path, monkeypatch, platform_name):
    monkeypatch.setattr("app.ndt.software_runtime.runtime_platform", lambda: platform_name)
    expected = SDK.parent / platform_name
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NDT_AGENT_HOME", str(tmp_path / "workspace"))
    monkeypatch.setenv("AGENT_BASE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("NDT_SOFTWARE_RUNTIME_ROOT", raising=False)
    assert runtime_directory() == expected
    monkeypatch.setenv("NDT_SOFTWARE_RUNTIME_ROOT", "instrument-sdks")
    assert runtime_directory() == expected
    monkeypatch.setenv("NDT_SOFTWARE_RUNTIME_ROOT", str(tmp_path / "custom-sdk"))
    assert runtime_directory() == tmp_path / "custom-sdk/telegraphpole" / platform_name


def test_linux_runtime_status_and_bounded_demo_protocol(tmp_path, monkeypatch):
    from app.ndt import software_runtime as module

    runtime = tmp_path / "instrument-sdks/telegraphpole/linux"
    runtime.mkdir(parents=True)
    files = {"demo": b"fixed-linux-demo", "libTelegraphPole.so": b"fixed-linux-library"}
    for name, content in files.items():
        (runtime / name).write_bytes(content)
    (runtime / "demo").chmod(0o500)
    (runtime / "TelegraphPole.lic").write_bytes(b"machine-bound-test-license")
    hashes = {name: module.digest(runtime / name) for name in files}
    monkeypatch.setenv("NDT_SOFTWARE_RUNTIME_ROOT", str(runtime.parents[1]))
    monkeypatch.setattr(module, "runtime_platform", lambda: "linux")
    monkeypatch.setattr(module, "runtime_binary_hashes", lambda platform_name=None: dict(hashes))
    monkeypatch.setattr(module.platform, "machine", lambda: "x86_64")
    assert runtime_status()["can_execute"]

    raw = tmp_path / "source.bin"
    metadata = tmp_path / "source.oac3"
    raw.write_bytes(b"raw-input")
    metadata.write_bytes(b"metadata-input")
    snapshot = {
        "raw_sha256": module.digest(raw),
        "companion": {"sha256": module.digest(metadata)},
        "software_metadata": {"records": 10, "channels": 2, "points_per_record": 8192},
    }
    output = b'File opened successfully.\n----- Process completed -----\n{"schemaVersion":"0.3","roundCount":10,"channelCount":2,"scanPoints":8192,"Fcu":96.61,"fB":1.85,"fL":10,"finclination":0.35}'
    observed = {}

    class FakeProcess:
        pid = 42
        returncode = 0

        def __init__(self, command, **options):
            observed.update(command=command, options=options)
            self.stdin = io.BytesIO()
            options["stdout"].write(output)
            options["stdout"].flush()

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(module.subprocess, "Popen", FakeProcess)
    work = tmp_path / "work"
    result = execute_vendor(work, raw, metadata, snapshot, threading.Event())
    assert result["outcome"] == "succeeded" and result["vendor_result"]["Fcu"] == 96.61
    assert observed["command"] == [str(work / "demo")]
    assert observed["options"]["start_new_session"] is True
    assert observed["options"]["env"]["LD_LIBRARY_PATH"] == str(work)
    assert not (work / "TelegraphPole.lic").exists()
    assert module.digest(work / "1.bin") == snapshot["raw_sha256"]


def test_linux_runtime_reports_missing_license(tmp_path, monkeypatch):
    from app.ndt import software_runtime as module

    runtime = tmp_path / "instrument-sdks/telegraphpole/linux"
    runtime.mkdir(parents=True)
    for name in ("demo", "libTelegraphPole.so"):
        (runtime / name).write_bytes(name.encode())
    (runtime / "demo").chmod(0o500)
    hashes = {name: module.digest(runtime / name) for name in ("demo", "libTelegraphPole.so")}
    monkeypatch.setenv("NDT_SOFTWARE_RUNTIME_ROOT", str(runtime.parents[1]))
    monkeypatch.setattr(module, "runtime_platform", lambda: "linux")
    monkeypatch.setattr(module, "runtime_binary_hashes", lambda platform_name=None: dict(hashes))
    monkeypatch.setattr(module.platform, "machine", lambda: "x86_64")
    status = runtime_status()
    assert not status["can_execute"] and status["blockers"] == ["尚未配置厂商机器授权文件。"]
    assert "Linux 修改参数" in status["parameter_blockers"][0]


def test_posix_worker_lock_uses_nonblocking_exclusive_flock(tmp_path, monkeypatch):
    observed = {}
    fake_fcntl = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4)

    def flock(file_descriptor, operation):
        observed.update(file_descriptor=file_descriptor, operation=operation)

    fake_fcntl.flock = flock
    monkeypatch.setitem(sys.modules, "fcntl", fake_fcntl)
    with (tmp_path / "worker.lock").open("a+b") as handle:
        _acquire_worker_lock(handle, "posix")
        assert observed == {"file_descriptor": handle.fileno(), "operation": 6}


def test_offline_native_queue_idempotency_and_workspace_isolation(software_gateway, monkeypatch):  # noqa: F811
    g = software_gateway
    g.dataset = upload_pair(g).json()
    monkeypatch.setattr(
        TelegraphPoleAdapter, "runtime",
        staticmethod(lambda _package: {"state": "ready", "can_execute": True, "blockers": [], "warnings": []}),
    )
    workspaces = []

    def execute(work, *_args):
        workspaces.append(work)
        return {"outcome": "succeeded", "error_code": None, "vendor_result": {"Fcu": 1}, "vendor_json": '{"Fcu":1}'}

    monkeypatch.setattr("app.ndt.software_runtime.execute_vendor", execute)
    job = submit(g)
    assert submit(g)["analysis_id"] == job["analysis_id"]
    queue = worker(g)
    assert asyncio.run(queue.run_once())
    assert not asyncio.run(queue.run_once())
    url = BASE + "/analyses/" + job["analysis_id"]
    attempt = g.client.get(url).json()["attempt"]
    assert workspaces == [g.paths.user_dir("owner-a") / "ndt/analyses" / job["analysis_id"] / attempt["attempt_id"] / "native"]
    assert g.client.get(url + "/result").json()["state"] == "succeeded"
    assert g.client.get(url + "/result/raw").json() == {"Fcu": 1}
    g.current_owner["id"] = "other-owner"
    assert g.client.get(url + "/result").status_code == 404
    assert g.client.get(url + "/result/raw").status_code == 404


def test_real_native_queue_idempotency_and_result_isolation(native):
    g = native
    job = submit(g)
    assert submit(g)["analysis_id"] == job["analysis_id"]
    assert len(g.client.get(BASE + "/analyses").json()) == 1
    assert asyncio.run(worker(g).run_once())
    url = BASE + "/analyses/" + job["analysis_id"]
    status = g.client.get(url).json()
    result = licensed_result(g, url)
    assert status["state"] == "succeeded" and status["attempt"]["state"] == "succeeded"
    assert result["vendor_result"]["roundCount"] == 10 and result["vendor_result"]["schemaVersion"] == "0.3"
    assert result["vendor_result"]["Fcu"] == 96.61  # Same vendor output as the independently saved sample run, not a correctness benchmark.
    assert result["warnings"] and result["provenance"]["input_manifest_sha256"] == g.dataset["input_manifest_sha256"]
    raw = g.client.get(url + "/result/raw")
    assert raw.status_code == 200 and json.loads(raw.content) == result["vendor_result"]
    assert "no-store" in raw.headers["cache-control"]
    for owner in ("other-owner", "admin"):
        g.current_owner["id"] = owner
        assert g.client.get(url + "/result").status_code == 404
        assert g.client.get(url + "/result/raw").status_code == 404
    g.current_owner["id"] = "owner-a"
    path = g.paths.user_dir("owner-a") / "ndt/analyses" / job["analysis_id"] / status["attempt"]["attempt_id"] / "execution.json"
    path.chmod(stat.S_IWRITE | stat.S_IREAD)
    content = path.read_bytes()
    path.write_bytes(b"!" + content[1:])
    assert g.client.get(url + "/result").status_code == 409
    assert g.client.get(url + "/result/raw").status_code == 409


def test_accepted_result_keeps_execution_platform(native, monkeypatch):
    from app.ndt import software_runtime as module

    def linux_execution(*_args):
        return {
            "schema_version": "ndt-native-execution-v1",
            "outcome": "succeeded",
            "error_code": None,
            "vendor_result": {"Fcu": 96.61},
            "record_results": [],
            "vendor_json": '{"Fcu":96.61}',
            "elapsed_seconds": 0.1,
            "adapter_version": "telegraphpole-linux-demo-v1",
            "platform": "linux",
            "binary_sha256": {"demo": "a" * 64},
            "warnings": [],
        }

    monkeypatch.setattr(module, "execute_vendor", linux_execution)
    plan = native.client.post(BASE + "/deliverables", json={"kind": "plan", "title": "Plan", "content": "Plan v1"}, headers={"Idempotency-Key": "analysis-plan"})
    assert plan.status_code == 200, plan.text
    plan_version = native.client.get("/api/ndt/deliverables/" + plan.json()["deliverable_id"] + "/versions").json()[0]["version_id"]
    job = submit(native, key="linux-result-provenance", source_plan_version_id=plan_version)
    assert job["source_plan_version_id"] == plan_version
    assert asyncio.run(worker(native).run_once())

    async def persisted():
        async with native.session_factory() as session:
            return await session.scalar(select(NdtAnalysisResultRow).where(NdtAnalysisResultRow.analysis_id == job["analysis_id"]))

    row = asyncio.run(persisted())
    assert row.adapter_version == "telegraphpole-linux-demo-v1"
    assert row.metrics_json == {"Fcu": 96.61}
    assert row.environment_json == {"binary_sha256": {"demo": "a" * 64}, "platform": "linux"}
    result = native.client.get(BASE + "/analyses/" + job["analysis_id"] + "/result").json()
    assert result["platform"] == "linux" and result["adapter_version"] == row.adapter_version

    candidate = native.client.post(BASE + "/deliverables/candidate", json={"kind": "report"}, headers={"Idempotency-Key": "result-draft"})
    assert candidate.status_code == 200, candidate.text
    draft_url = "/api/ndt/deliverables/" + candidate.json()["deliverable_id"]
    linked = native.client.patch(draft_url, json={"expected_version": 1, "source_plan_version_id": plan_version, "analysis_result_ids": [row.result_id]}, headers={"Idempotency-Key": "link-result"})
    assert linked.status_code == 200, linked.text
    versions = native.client.get(draft_url + "/versions").json()
    assert versions[0]["analysis_result_ids"] == [row.result_id]
    assert versions[0]["source_plan_version_id"] == plan_version
    assert versions[0]["analysis_lineage"][0]["dataset_id"] == native.dataset["dataset_id"]
    assert versions[0]["analysis_lineage"][0]["dataset_version"] == native.dataset["version"]
    assert versions[0]["analysis_lineage"][0]["source_plan_version_id"] == plan_version
    assert versions[0]["analysis_lineage"][0]["output_sha256"] == row.output_sha256
    exported = native.client.get(draft_url + "/versions/" + versions[0]["version_id"] + "/export")
    assert exported.status_code == 200 and "报告" in exported.content.decode("utf-8")
    assert row.result_id not in exported.content.decode("utf-8")
    copied = native.client.post(draft_url + "/versions", json={"expected_version": 2}, headers={"Idempotency-Key": "copy-links"})
    assert copied.status_code == 200 and copied.json()["analysis_result_ids"] == [row.result_id]
    duplicate = native.client.patch(draft_url, json={"expected_version": 3, "analysis_result_ids": [row.result_id, row.result_id]}, headers={"Idempotency-Key": "duplicate-links"})
    assert duplicate.status_code == 409
    other = native.client.patch(draft_url, json={"expected_version": 3, "analysis_result_ids": ["unknown-result"]}, headers={"Idempotency-Key": "unknown-link"})
    assert other.status_code == 409
    assert native.client.get(draft_url).json()["version"] == 3
    published = native.client.post(BASE + "/published-results", json={"source_project_id": "ndt-project", "analysis_id": job["analysis_id"]}, headers={"Idempotency-Key": "publish-lineage"})
    assert published.status_code == 200, published.text
    linked_published = native.client.patch(draft_url, json={"expected_version": 3, "published_result_ids": [published.json()["published_result_id"]]}, headers={"Idempotency-Key": "published-lineage"})
    assert linked_published.status_code == 200, linked_published.text
    newest = native.client.get(draft_url + "/versions").json()[0]
    assert newest["published_result_lineage"][0]["dataset_id"] == native.dataset["dataset_id"]
    assert newest["published_result_lineage"][0]["source_plan_version_id"] == plan_version


def test_queue_cancel_retry_and_version_checks(native):
    g = native
    bad = g.client.post(BASE + "/analyses", json={**request_body(g), "package_sha256": "0" * 64}, headers={"Idempotency-Key": "bad"})
    assert bad.status_code == 409
    job = submit(g)
    url = BASE + "/analyses/" + job["analysis_id"]
    cancelled = g.client.post(url + "/cancel", json={"expected_revision": job["revision"]}, headers={"Idempotency-Key": "cancel"}).json()
    assert cancelled["state"] == "cancelled"
    assert not asyncio.run(worker(g).run_once())
    retry = g.client.post(url + "/retry", json={"expected_revision": cancelled["revision"]}, headers={"Idempotency-Key": "retry"})
    assert retry.status_code == 202 and retry.json()["analysis_id"] != job["analysis_id"]
    replay = g.client.post(url + "/retry", json={"expected_revision": cancelled["revision"]}, headers={"Idempotency-Key": "retry"})
    assert replay.json() == retry.json()
    assert g.client.get(url).json()["state"] == "cancelled"
    assert asyncio.run(worker(g).run_once())


def test_bad_license_and_interrupted_recovery(native):
    g = native
    (g.runtime / "TelegraphPole.lic").write_text("invalid-test-license")
    job = submit(g)
    assert asyncio.run(worker(g).run_once())
    url = BASE + "/analyses/" + job["analysis_id"]
    assert g.client.get(url).json()["state"] == "failed"
    result = g.client.get(url + "/result").json()
    assert result["error_code"] == "license_invalid" and result["vendor_result"] is None
    assert g.client.get(url + "/result/raw").status_code == 409
    second = submit(g, key="interrupted")

    async def interrupt():
        repo = AnalysisRepository(g.session_factory)
        await repo.claim_next("old-worker")
        await repo.recover_interrupted()
        async with g.session_factory() as session:
            assert await session.scalar(select(func.count()).select_from(NdtAnalysisResultRow)) == 0

    asyncio.run(interrupt())
    state = g.client.get(BASE + "/analyses/" + second["analysis_id"]).json()
    assert state["state"] == "needs_attention" and state["attempt"]["state"] == "interrupted"


def test_running_cancel_waits_for_execution_stop(native, monkeypatch):
    from app.ndt import software_runtime as module

    g = native
    stopped = threading.Event()

    def blocking(work, raw, metadata, snapshot, stop, parameters):
        assert parameters == {}
        assert stop.wait(10)
        stopped.set()
        return {"outcome": "cancelled", "error_code": "cancelled", "vendor_result": None, "vendor_json": None, "elapsed_seconds": 0.1, "warnings": [], "adapter_version": "synthetic-cancellation-test", "binary_sha256": {}}

    monkeypatch.setattr(module, "execute_vendor", blocking)
    job = submit(g)

    async def check():
        run = asyncio.create_task(worker(g).run_once())
        service = AnalysisService(ndt_datasets.get_dataset_service())
        for _ in range(100):
            status = await service.status("ndt-project", job["analysis_id"])
            if status.state == "running":
                break
            await asyncio.sleep(0.01)
        cancelled = await service.cancel("ndt-project", job["analysis_id"], AnalysisCancelRequest(expected_revision=status.revision), key="stop")
        assert cancelled.state == "cancel_requested"
        await run
        assert stopped.is_set()
        assert (await service.status("ndt-project", job["analysis_id"])).state == "cancelled"

    asyncio.run(check())


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object contract")
def test_windows_job_confirms_process_stop():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], creationflags=subprocess.CREATE_NO_WINDOW)
    job = WindowsJob()
    try:
        job.attach(process)
        job.stop(process)
        assert process.poll() is not None
    finally:
        job.close()
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group contract")
def test_posix_process_group_confirms_process_stop():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    group = PosixProcessGroup()
    group.attach(process)
    group.stop(process)
    assert process.poll() is not None


@pytest.mark.parametrize("change", [{"Fcu": float("nan")}, {"schemaVersion": "future"}, {"roundCount": 11}, {"fB": None}, {"unexpectedNumber": 10**400}])
def test_unconfirmed_or_invalid_vendor_outputs_are_rejected(change):
    data = {"schemaVersion": "0.3", "roundCount": 10, "channelCount": 2, "scanPoints": 8192, "Fcu": 96.61, "fB": 1.85, "fL": 10, "finclination": 0.35, **change}
    output = ("File opened successfully.\n----- Process completed -----\n" + json.dumps(data)).encode()
    with pytest.raises(NativeExecutionError, match="invalid_vendor_result"):
        parse_vendor_output(output, {"records": 10, "channels": 2, "points_per_record": 8192})
