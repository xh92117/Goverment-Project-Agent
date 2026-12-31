"""Real HTTP, immutable paired originals and SOP/preflight admission regressions."""

import asyncio
import hashlib
import json
import re
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_ndt_stage4 import BASE
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage4 import upload
from test_ndt_stage7 import call
from test_ndt_stage7 import ndt as ndt

from app.gateway.routers import ndt_analysis, ndt_datasets
from app.ndt.analysis import AnalysisService
from app.ndt.analysis.worker import NativeAnalysisWorker
from app.ndt.dataset_schemas import ParameterSource
from app.ndt.models import NdtAnalysisRequestRow
from app.ndt.roles import ExpertSkillUnavailable
from app.ndt.software import SoftwareCatalog, SoftwareOperation, SoftwareService, parameter_errors
from app.ndt.software_adapters import SOFTWARE_ADAPTERS, TelegraphPoleAdapter
from app.ndt.software_runtime import RECIPE_ID, RECIPE_VERSION
from deerflow.skills.parser import parse_skill_file
from deerflow.skills.types import SkillCategory
from deerflow.tools.ndt_protocol import EXPERT_NAMES, EXPERT_TOOLS

RAW = b"\0" * (8192 * 2 * 4)
META = json.dumps({"CDC": {"wv_itol": 1, "iScan": 8192, "iChlNu": 2, "fSmpClk": 2, "Points": {}}, "cObjSet": {"fHDesign": 10, "fHOutLen": 8}}).encode()
SOFTWARE = "/api/ndt/projects/ndt-project/software"
CORE_ANALYSIS_TOOLS = ["get_software_sop", "preflight_software", "submit_analysis"]
HISTORICAL_POLE_DIGESTS = (
    "05260ae52a22df6cedfc447c9eba2c94078e629be4f47c5599a7651351152843",
    "76b49fee16c9c0a11c937a708dc0dabdf49e12d42f0c8c13db7272dc950c418c",
)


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


def pole_operation(catalog):
    package = next(item for item in catalog if item["software_id"] == "telegraphpole")
    operation = next(op for op in package["operations"] if op["id"] == "analyze-original")
    return package, operation


def body_for(gateway, snapshot):
    package, operation = pole_operation(gateway.client.get(SOFTWARE).json())
    return {
        "software_id": package["software_id"],
        "software_version": package["version"],
        "package_sha256": package["package_sha256"],
        "operation_id": operation["id"],
        "inputs": [{
            "dataset_id": snapshot["dataset_id"],
            "dataset_version": snapshot["version"],
            "raw_sha256": snapshot["raw_sha256"],
            "input_manifest_sha256": snapshot["input_manifest_sha256"],
        }],
    }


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


@pytest.mark.parametrize("changes", [
    {"metadata": b"{}"},
    {"metadata": b'{"CDC":{},"CDC":{}}'},
    {"metadata_filename": "other.oac3"},
    {"raw": RAW[:-1]},
    {"filename": "pole.exe"},
    {"metadata": b"x" * 65537},
    {"metadata": json.dumps({**json.loads(META), "cObjSet": {"fHDesign": 10**400}}).encode()},
])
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
    _, operation = pole_operation(catalog.json())
    assert "sop" not in operation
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


SYNTHETIC_OPERATIONS = {
    "wave-a": ("elastic_wave", ".csv", "waveform-csv", "inspect-peaks"),
    "wave-b": ("elastic_wave", ".dat", "channel-data", "compare-channels"),
    "surface": ("surface_image", ".png", "rgb-image", "segment-cracks"),
}


def synthetic_operation(operation_id, input_format):
    return {
        "id": operation_id,
        "name": operation_id,
        "version": "1.0",
        "input_formats": [input_format],
        "parameters": [],
        "sop_version": "1.0",
        "sop": [{"id": "verify", "title": "Verify input", "instruction": f"Verify {input_format} for {operation_id}."}],
        "verification_required": ["Fixture for catalog testing only."],
    }


@pytest.fixture
def synthetic_catalog(tmp_path):
    for software_id, (method, extension, input_format, operation_id) in SYNTHETIC_OPERATIONS.items():
        folder = tmp_path / software_id
        folder.mkdir()
        manifest = {
            "schema_version": "ndt-software-package-v1",
            "software_id": software_id,
            "name": software_id,
            "version": "1.0",
            "method_family": method,
            "adapter_id": f"fixture-{software_id}",
            "skill_name": f"ndt-{software_id}",
            "platforms": ["windows", "linux"],
            "input_extensions": [extension],
            "operations": [synthetic_operation(operation_id, input_format)],
        }
        (folder / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return SoftwareCatalog(tmp_path)


def test_multiple_packages_share_contract_without_enabling_execution(synthetic_catalog):
    packages = {item["software_id"]: item for item in synthetic_catalog.list()}
    assert packages.keys() == SYNTHETIC_OPERATIONS.keys()
    for software_id, (method, extension, input_format, operation_id) in SYNTHETIC_OPERATIONS.items():
        package = packages[software_id]
        assert package["method_family"] == method
        assert package["skill_name"] == f"ndt-{software_id}"
        assert package["input_extensions"] == [extension]
        assert not package["runtime"]["can_execute"]
        (operation,) = package["operations"]
        assert operation["id"] == operation_id
        assert operation["input_formats"] == [input_format]
        assert operation["recipe_id"] is None
        sop = synthetic_catalog.sop(software_id, package["version"], package["package_sha256"], operation_id)
        assert sop["steps"][0]["instruction"] == f"Verify {input_format} for {operation_id}."

    path = synthetic_catalog.root / "wave-b/manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["software_id"] = "wave-a"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="重复"):
        synthetic_catalog.list()


def test_schema_parameter_constraints():
    op = synthetic_operation("measure-length", "test-image")
    op["parameters"] = [{"name": "length", "label": "长度", "kind": "number", "unit": "m", "minimum": 1.0, "maximum": 30.0}]
    operation = SoftwareOperation.model_validate(op)
    assert parameter_errors(operation, {})
    assert not parameter_errors(operation, {"length": ParameterSource(value=10.0, unit="m", source="人工确认")})
    assert parameter_errors(operation, {"length": ParameterSource(value=100.0, unit="cm", source="人工确认")})


@pytest.mark.parametrize(("software_id", "plugin"), [("telegraphpole", True), ("telegraphpole", False), ("iae", False)])
def test_analyst_reads_packaged_sop_with_semantic_tools(ndt, tmp_path, monkeypatch, software_id, plugin):
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    ndt.software_skills = {}
    if plugin:
        from test_ndt_sdk_plugins import install_plugin

        install_plugin(software_id)
    else:
        name = SoftwareCatalog().get(software_id)[0].skill_name
        path = Path(__file__).resolve().parents[2] / "skills/public" / name / "SKILL.md"
        ndt.software_skills[name] = parse_skill_file(path, SkillCategory.PUBLIC)

    tools = {tool.name: tool for tool in ndt.expert_tools("ndt-data-analyst")}
    catalog = asyncio.run(tools["list_software"].ainvoke({}))
    package = next(row for row in catalog["data"] if row["software_id"] == software_id)
    assert package["schema_version"] == ("ndt-software-package-v2" if plugin else "ndt-software-package-v1")
    result = asyncio.run(tools["get_software_sop"].ainvoke({
        "software_id": software_id, "software_version": package["version"],
        "package_sha256": package["package_sha256"], "operation_id": package["operations"][0]["id"],
    }))
    assert result["state"] == "succeeded", result
    sop = result["data"]
    if plugin:
        assert sop["plugin_protocol"] and "skill_instructions" not in sop
    else:
        assert package["skill_available"] and sop["skill_instructions"]
        assert sop["skill_sha256"] == package["skill_sha256"]
    instructions = "\n".join(step["instruction"] for step in sop["steps"]) + "\n" + sop.get("skill_instructions", "")
    words = set(re.findall(r"\b[a-z_]+\b(?!\.)", instructions))
    assert not words & (EXPERT_NAMES.keys() - EXPERT_TOOLS.keys() | {"ndt_action"})
    assert {"get_dataset", "preflight_software", "submit_analysis", "get_analysis_status",
            "get_analysis_result", "cancel_analysis", "retry_analysis"} <= words & EXPERT_TOOLS.keys()


@pytest.mark.parametrize("missing", CORE_ANALYSIS_TOOLS)
def test_legacy_tool_does_not_replace_required_sop_tools(ndt, missing):
    allowed = ["ndt_action", *(tool for tool in CORE_ANALYSIS_TOOLS if tool != missing)]
    ndt.software_skills = {"example": SimpleNamespace(enabled=True, category="public", allowed_tools=allowed)}
    with pytest.raises(ExpertSkillUnavailable):
        ndt._software_skill("example")


def test_expert_loads_selected_sop_and_records_version(ndt, synthetic_catalog, tmp_path, monkeypatch):
    monkeypatch.setenv("NDT_SOFTWARE_PACKAGES_DIR", str(synthetic_catalog.root))
    skills = {}
    for software in ("wave-a", "wave-b"):
        name = f"ndt-{software}"
        spec = tmp_path / software / "SKILL.md"
        instructions = f"Instructions for {software}.\n"
        spec.write_text(f"---\nname: {name}\ndescription: Fixture skill\n---\n\n{instructions}", encoding="utf-8")
        manifest_path = synthetic_catalog.root / software / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["skill_sha256"] = hashlib.sha256(instructions.encode("utf-8")).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        skills[name] = SimpleNamespace(name=name, enabled=True, category="public", allowed_tools=CORE_ANALYSIS_TOOLS, skill_file=spec)
    ndt.software_skills = skills
    catalog = call(ndt, operation="software_catalog")
    assert catalog["state"] == "succeeded"
    packages = {item["software_id"]: item for item in catalog["data"]}
    for software in ("wave-a", "wave-b"):
        package = packages[software]
        _, _, input_format, operation_id = SYNTHETIC_OPERATIONS[software]
        result = call(ndt, operation="software_sop", software_id=software, software_version=package["version"], package_sha256=package["package_sha256"], operation_id=operation_id)
        assert result["state"] == "succeeded", result
        assert result["data"]["steps"][0]["instruction"] == f"Verify {input_format} for {operation_id}."
        assert result["data"]["skill_instructions"] == f"Instructions for {software}.\n"
        assert result["data"]["skill_sha256"] == package["skill_sha256"]
    trace = call(ndt, operation="trace")["data"]
    catalog_entry = next(entry for entry in trace if entry["action_id"] == catalog["action_id"])
    assert catalog_entry["references"]["analysis_available"] is False
    assert {entry["references"]["software_id"] for entry in trace if entry["references"].get("sop_version") == "1.0"} == {"wave-a", "wave-b"}
    skills["ndt-wave-b"].skill_file.write_text("Changed under the same package version.", encoding="utf-8")
    rejected = call(
        ndt, operation="software_sop", software_id="wave-b", software_version=package["version"],
        package_sha256=package["package_sha256"], operation_id="compare-channels",
    )
    assert rejected["state"] != "succeeded"


@pytest.mark.parametrize("digest", HISTORICAL_POLE_DIGESTS)
def test_electric_pole_legacy_package_resolves_by_original_hash(digest):
    package, actual, operation, adapter = SoftwareCatalog().resolve_recipe(RECIPE_ID, RECIPE_VERSION, "1.4.0", digest)
    assert actual == digest
    assert package.software_id == adapter.software_id == "telegraphpole"
    assert package.version == "1.4.0"
    assert operation.id == "analyze-original"


def test_queued_electric_pole_job_keeps_legacy_recipe_and_output(software_gateway, monkeypatch):
    g = software_gateway
    monkeypatch.setattr(
        TelegraphPoleAdapter, "runtime",
        staticmethod(lambda _package: {"state": "ready", "can_execute": True, "blockers": [], "warnings": []}),
    )
    result = {"lineName": "示例线路", "poleNumber": "01", "Fcu": 96.61}
    monkeypatch.setattr(
        "app.ndt.software_runtime.execute_vendor",
        lambda *_args: {"outcome": "succeeded", "error_code": None, "vendor_result": result, "vendor_json": json.dumps(result)},
    )
    body = body_for(g, upload_pair(g).json())
    project = "/api/ndt/projects/ndt-project"
    response = g.client.post(f"{project}/analyses", json={
        **body["inputs"][0], "recipe_id": RECIPE_ID, "recipe_version": RECIPE_VERSION,
        "software_version": "1.4.0", "package_sha256": HISTORICAL_POLE_DIGESTS[0],
    }, headers={"Idempotency-Key": "old-pole-job"})
    assert response.status_code == 202, response.text
    analysis_id = response.json()["analysis_id"]

    async def execute_legacy_snapshot():
        async with g.session_factory() as session:
            row = await session.get(NdtAnalysisRequestRow, analysis_id)
            row.validation_snapshot_json = {
                key: value for key, value in row.validation_snapshot_json.items()
                if key not in {"adapter_id", "skill_name", "skill_sha256"}
            }
            await session.commit()
        worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
        assert await worker.run_once()

    asyncio.run(execute_legacy_snapshot())
    accepted = g.client.get(f"{project}/analyses/{analysis_id}/result")
    assert accepted.status_code == 200 and accepted.json()["vendor_result"] == result, accepted.text
    published = g.client.post(f"{project}/published-results", json={
        "source_project_id": "ndt-project", "analysis_id": analysis_id,
    }, headers={"Idempotency-Key": "publish-legacy"})
    assert published.status_code == 200, published.text
    assert published.json()["title"] == "示例线路 01"


class _WaveAdapter:
    recipe_version = "1.0"
    result_kind = "vendor_json"
    legacy_skill_name = None

    def __init__(self, software_id, operation_id):
        self.software_id = software_id
        self.adapter_id = f"fixture-{software_id}"
        self.operation_id = operation_id
        self.recipe_id = f"{software_id}.{operation_id}"
        self.available = True

    def runtime(self, package):
        return {"state": "ready" if self.available else "blocked", "can_execute": self.available,
                "blockers": [] if self.available else ["Fixture unavailable."], "warnings": []}

    def supports(self, package, operation):
        return package.software_id == self.software_id and operation.id == self.operation_id

    def parameter_errors(self, values):
        return []

    def project_method_conflict(self, method):
        return None

    async def input_paths(self, datasets, snapshot):
        return await datasets.raw_path(snapshot), None

    def execution_defaults(self):
        return {"adapter_version": self.adapter_id, "platform": "test"}

    def execute(self, work, raw, companion, snapshot, stop, parameters):
        assert companion is None
        assert raw.read_bytes().startswith(b"record,sample,time_us")
        result = {"software": self.software_id}
        return {"outcome": "succeeded", "error_code": None, "vendor_result": result, "vendor_json": json.dumps(result)}


def test_selected_adapters_share_the_project_queue(software_gateway, ndt, synthetic_catalog, monkeypatch):
    g = software_gateway
    monkeypatch.setenv("NDT_SOFTWARE_PACKAGES_DIR", str(synthetic_catalog.root))
    adapters = []
    for software in ("wave-a", "wave-b"):
        manifest_path = synthetic_catalog.root / software / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["input_extensions"] = [".csv"]
        manifest["operations"][0]["input_formats"] = ["waveform-csv-v1"]
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        adapter = _WaveAdapter(software, manifest["operations"][0]["id"])
        monkeypatch.setitem(SOFTWARE_ADAPTERS, adapter.adapter_id, (adapter,))
        adapters.append(adapter)
    skill = synthetic_catalog.root / "wave-a" / "SKILL.md"
    skill.write_text("Instructions for wave-a.", encoding="utf-8")
    ndt.software_skills = {
        "ndt-wave-a": SimpleNamespace(
            name="ndt-wave-a", enabled=True, category="public", allowed_tools=CORE_ANALYSIS_TOOLS, skill_file=skill,
        ),
    }

    csv = "record,sample,time_us,sensor_1_v,sensor_2_v\n" + "".join(f"0,{i},{i * 4},0,0\n" for i in range(8192))
    created = upload(g, filename="sample.csv", raw=csv.encode())
    assert created.status_code == 200, created.text
    checked = g.client.post(f"{BASE}/{created.json()['dataset_id']}/validate", json={
        "expected_version": 1, "waveform_format": {"kind": "waveform-csv-v1"},
    }, headers={"Idempotency-Key": "verify-csv"})
    assert checked.status_code == 200 and checked.json()["validation_status"] == "valid", checked.text
    dataset = checked.json()
    project = "/api/ndt/projects/ndt-project"
    packages = {item["software_id"]: item for item in g.client.get(SOFTWARE).json()}

    def request_for(adapter):
        package = packages[adapter.software_id]
        (operation,) = package["operations"]
        return {
            "dataset_id": dataset["dataset_id"], "dataset_version": dataset["version"], "raw_sha256": dataset["raw_sha256"],
            "recipe_id": operation["recipe_id"], "recipe_version": operation["recipe_version"],
            "software_version": package["version"], "package_sha256": package["package_sha256"],
        }

    def submit_adapter(adapter, key):
        return g.client.post(f"{project}/analyses", json=request_for(adapter), headers={"Idempotency-Key": key})

    tool_job = call(ndt, operation="submit", request=request_for(adapters[0]), idempotency_key="agent-wave-a")
    assert tool_job["state"] == "succeeded", tool_job
    http_job = submit_adapter(adapters[1], "workbench-wave-b")
    assert http_job.status_code == 202, http_job.text
    jobs = [tool_job["data"], http_job.json()]
    for job, adapter in zip(jobs, adapters, strict=True):
        assert (job["software_id"], job["operation_id"], job["skill_name"]) == (
            adapter.software_id, adapter.operation_id, f"ndt-{adapter.software_id}",
        )

    worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
    for _ in jobs:
        assert asyncio.run(worker.run_once())
    for job, adapter in zip(jobs, adapters, strict=True):
        result = g.client.get(f"{project}/analyses/{job['analysis_id']}/result").json()
        assert result["state"] == "succeeded" and result["vendor_result"] == {"software": adapter.software_id}

    adapters[0].available = False
    assert submit_adapter(adapters[0], "blocked").status_code == 503
    still_available = submit_adapter(adapters[1], "available")
    assert still_available.status_code == 202, still_available.text
