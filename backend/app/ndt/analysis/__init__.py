"""Project-scoped native execution admission, queue and immutable raw results."""

import asyncio
import json
from collections.abc import Callable
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.ndt.analysis.artifacts import IMAGE_FILES, load_analysis_image, load_execution
from app.ndt.analysis.repository import AnalysisRepository, execution_artifact_id
from app.ndt.dataset_schemas import ParameterSource
from app.ndt.datasets import DatasetIntegrityError, DatasetService
from app.ndt.iae_results import IaeResult
from app.ndt.iae_runtime import RECIPE_ID as IAE_RECIPE_ID
from app.ndt.repositories import NdtNativeMethodConflict
from app.ndt.schemas import NdtAnalysisPublishRequest, NdtPublishedAnalysisResultResponse
from app.ndt.services import NdtConflictError, NdtNotFoundError, _request_hash, published_result_response
from app.ndt.software_adapters import adapter_for_recipe


class AnalysisCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["ndt-analysis-capabilities-v1"] = "ndt-analysis-capabilities-v1"
    analysis_available: bool = False
    recipes: list[dict] = Field(default_factory=list)
    blockers: list[str] = Field(default_factory=lambda: ["缺少已验证的分析软件接口与运行环境", "缺少适用的分析配方及输入输出契约", "工程指标与判据尚未确认"])


class AnalysisSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    dataset_id: str = Field(min_length=1, max_length=64)
    dataset_version: int = Field(ge=1)
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    input_manifest_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    software_version: str | None = Field(default=None, min_length=1, max_length=40)
    package_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    recipe_id: str = Field(min_length=1, max_length=128)
    recipe_version: str = Field(min_length=1, max_length=128)
    source_plan_version_id: str | None = Field(default=None, min_length=1, max_length=64)
    parameters: dict[Annotated[str, Field(min_length=1, max_length=80)], ParameterSource] = Field(default_factory=dict, max_length=64)
    parameter_source: Literal["original", "saved", "override"] | None = Field(default=None, exclude_if=lambda value: value is None)


class AnalysisAdmissionError(Exception):
    def __init__(self, code: str, *, blockers: list[str] | None = None):
        super().__init__(code)
        self.code = code
        self.blockers = blockers or []


class AnalysisAttemptStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    attempt_id: str
    attempt_number: int
    state: str


class AnalysisStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["ndt-analysis-status-v1"] = "ndt-analysis-status-v1"
    analysis_id: str
    project_id: str
    dataset_id: str
    dataset_version: int
    raw_sha256: str
    recipe_id: str
    recipe_version: str
    software_id: str | None = None
    operation_id: str | None = None
    skill_name: str | None = None
    source_plan_version_id: str | None = None
    state: str  # Preserve unrecognized persisted states; never invent a terminal state.
    revision: int
    attempt: AnalysisAttemptStatus | None
    progress: None = None
    filename: str | None = None
    created_at: str | None = None


class AnalysisCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=1)


def _iae_report_facts(native_result: dict | None, image: dict) -> dict:
    """Project accepted IAE evidence into the existing report source format."""
    facts: dict = {
        "图件类型": "冲击回波频谱等值线图",
        "图像尺寸（像素）": {"宽": image["width"], "高": image["height"]},
        "使用限制": "图件和坐标仅供复核。实测厚度、缺陷性质及工程结论需另有依据。",
    }
    if native_result is None:
        return {**facts, "数据说明": "此图件未附坐标和测点数据。"}
    try:
        result = IaeResult.model_validate_json(json.dumps(native_result, allow_nan=False))
    except (TypeError, ValueError) as exc:
        raise DatasetIntegrityError("IAE result data no longer matches its accepted format.") from exc
    axes = result.axes
    horizontal_label = "深度，米" if axes.x_quantity == "depth" else "频率，单位待确认"
    facts[f"图像横轴（{horizontal_label}）"] = {"左端": axes.x_start, "右端": axes.x_end}
    facts["图像纵轴（里程，米）"] = {"下端": axes.y_start, "上端": axes.y_end}
    facts["记录数"] = result.mileage.records
    if result.mileage.last_point_m is not None:
        facts["测点里程（米）"] = {"首点": result.evaluation.mileage_start_m, "末点": result.mileage.last_point_m}
    if result.mileage.filename_range_m is not None:
        start, end = result.mileage.filename_range_m
        facts["文件名标示的里程（米）"] = {"起点": start, "终点": end}
        if result.mileage.filename_matches_points is False:
            facts["里程说明"] = "文件名标示的里程与实际测点里程不一致。"
    return facts


class AnalysisService:
    """Share Dataset authorization and integrity checks with future API/tool callers."""

    def __init__(self, datasets: DatasetService):
        self.datasets = datasets
        self.repository = AnalysisRepository(datasets.repository._sf)

    @staticmethod
    async def capabilities() -> AnalysisCapabilities:
        from app.ndt.software import SoftwareCatalog

        catalog = await asyncio.to_thread(SoftwareCatalog().list)
        return AnalysisService.capabilities_from_catalog(catalog)

    @staticmethod
    def capabilities_from_catalog(catalog: list[dict]) -> AnalysisCapabilities:
        recipes, blockers = [], []
        for package in catalog:
            blockers.extend(package["runtime"]["blockers"])
            for operation in package["operations"]:
                runtime = operation.get("runtime") or package["runtime"]
                blockers.extend(runtime["blockers"])
                if runtime["can_execute"] and operation["recipe_id"]:
                    recipes.append(
                        {
                            "recipe_id": operation["recipe_id"],
                            "recipe_version": operation["recipe_version"],
                            "software_id": package["software_id"],
                            "software_version": package["version"],
                            "package_sha256": package["package_sha256"],
                            "operation_id": operation["id"],
                            "operation_version": operation["version"],
                            "skill_name": package.get("skill_name"),
                            "name": operation["name"],
                            "result_kind": operation["result_kind"],
                        }
                    )
        return AnalysisCapabilities(
            analysis_available=bool(recipes),
            recipes=recipes,
            blockers=[] if recipes else list(dict.fromkeys(blockers)) or AnalysisCapabilities().blockers,
        )

    async def status(self, project_id: str, analysis_id: str) -> AnalysisStatus:
        await self.datasets.projects.get_project(project_id)
        snapshot = await self.datasets.repository.get_analysis_status(self.datasets.owner, project_id, analysis_id)
        if snapshot is None:
            raise NdtNotFoundError("Analysis not found.")
        return AnalysisStatus.model_validate(snapshot)

    async def list(self, project_id: str, *, limit: int, offset: int) -> list[AnalysisStatus]:
        if not 1 <= limit <= 100 or offset < 0:
            raise ValueError("Invalid analysis pagination.")
        await self.datasets.projects.get_project(project_id)
        snapshots = await self.datasets.repository.list_analysis_statuses(self.datasets.owner, project_id, limit=limit, offset=offset)
        return [AnalysisStatus.model_validate(snapshot) for snapshot in snapshots]

    async def cancel(self, project_id: str, analysis_id: str, body: AnalysisCancelRequest, *, key: str) -> AnalysisStatus:
        if not key.strip() or len(key) > 255:
            raise ValueError("Idempotency-Key must contain 1 to 255 nonblank characters.")
        # Reauthorize before replay; cancellation must not depend on raw-file availability.
        await self.status(project_id, analysis_id)
        snapshot = await self.datasets.repository.cancel_analysis_idempotently(
            self.datasets.owner,
            project_id,
            analysis_id,
            expected_revision=body.expected_revision,
            idempotency_key=key,
            request_hash=_request_hash({"project_id": project_id, "analysis_id": analysis_id, **body.model_dump()}),
        )
        return AnalysisStatus.model_validate(snapshot)

    async def submit(
        self, project_id: str, body: AnalysisSubmitRequest, *, key: str, require_skill: Callable[[str | None, str | None], str] | None = None,
        entrypoint: Literal["workbench", "conversation"] = "workbench", execution=None,
        retry_snapshot: dict | None = None,
    ) -> AnalysisStatus:
        if not key.strip() or len(key) > 255:
            raise ValueError("Idempotency-Key must contain 1 to 255 nonblank characters.")
        await self.datasets.projects.get_project(project_id)
        request = body.model_dump(mode="json")
        request_hash = _request_hash({"project_id": project_id, **request})
        replay = await self.repository.replay(self.datasets.owner, key, request_hash)
        if replay is not None:
            return AnalysisStatus.model_validate(replay)
        if body.source_plan_version_id is not None:
            await self.datasets.projects.require_plan_version(project_id, body.source_plan_version_id)
        snapshot = await self.datasets.get(project_id, body.dataset_id, version=body.dataset_version)
        if snapshot.raw_sha256 != body.raw_sha256:
            raise AnalysisAdmissionError("input_hash_mismatch")
        if snapshot.input_manifest_sha256 != body.input_manifest_sha256:
            raise AnalysisAdmissionError("input_manifest_mismatch")
        await self.datasets.raw_path(snapshot)
        if snapshot.validation_status != "valid":
            raise AnalysisAdmissionError("dataset_not_valid")
        if not body.package_sha256 or not body.software_version:
            if adapter_for_recipe(body.recipe_id, body.recipe_version) is None:
                capabilities = await self.capabilities()
                raise AnalysisAdmissionError("analysis_unavailable", blockers=capabilities.blockers or ["所选配方没有可用执行器。"])
            raise AnalysisAdmissionError("software_version_required", blockers=["请刷新软件目录并固定软件及 SOP 版本。"])
        from app.ndt.software import SoftwareCatalog, SoftwareInput, SoftwarePreflightRequest, SoftwareService

        catalog = SoftwareCatalog()
        try:
            package, digest, operation, adapter = await asyncio.to_thread(
                catalog.resolve_recipe, body.recipe_id, body.recipe_version, body.software_version, body.package_sha256
            )
        except NdtNotFoundError as exc:
            raise AnalysisAdmissionError("analysis_unavailable", blockers=["所选配方没有可用执行器。"]) from exc
        from app.ndt.analysis.authorization import capture_task_execution, verify_task_execution
        task_execution = await capture_task_execution(self.datasets.owner, project_id, body, request_hash, execution=execution)
        preflight = await SoftwareService(self.datasets, catalog).preflight(
            project_id,
            SoftwarePreflightRequest(
                software_id=package.software_id,
                software_version=package.version,
                package_sha256=digest,
                operation_id=operation.id,
                inputs=[SoftwareInput(dataset_id=body.dataset_id, dataset_version=body.dataset_version, raw_sha256=body.raw_sha256, input_manifest_sha256=body.input_manifest_sha256, parameters=body.parameters)],
            ),
            execution=execution,
        )
        if not preflight["items"][0]["can_submit"]:
            checks = [check for check in preflight["items"][0]["checks"] if check["state"] == "blocked"]
            if conflict := next((check for check in checks if check["id"] == "project_method"), None):
                raise AnalysisAdmissionError("project_method_conflict", blockers=conflict["messages"])
            blockers = [message for check in checks for message in check["messages"]]
            raise AnalysisAdmissionError("analysis_unavailable", blockers=blockers)
        skill_name = preflight["skill_name"]
        skill_sha256 = preflight["skill_sha256"]
        if require_skill is not None and not package.is_plugin:
            skill_sha256 = await asyncio.to_thread(require_skill, skill_name, skill_sha256)
        frozen = {key: preflight[key] for key in ("software_id", "software_version", "package_sha256", "operation_id", "operation_version", "sop_version")}
        frozen.update(
            dataset=snapshot.model_dump(mode="json"),
            request=request,
            input_manifest_sha256=snapshot.input_manifest_sha256,
            raw_sha256=snapshot.raw_sha256,
            adapter_id=adapter.adapter_id,
            skill_name=skill_name,
            skill_sha256=skill_sha256,
            entrypoint=entrypoint,
        )
        if package.is_plugin:
            frozen.update(
                plugin_protocol=preflight["plugin_protocol"],
                executor_sha256=preflight["items"][0]["executor_sha256"],
                sdk_binary_sha256=preflight["items"][0].get("sdk_binary_sha256", {}),
                method_conflicts=operation.method_conflicts,
            )
            if retry_snapshot and any(frozen[name] != retry_snapshot.get(name) for name in ("executor_sha256", "sdk_binary_sha256")):
                raise AnalysisAdmissionError("analysis_unavailable", blockers=["原任务固定的插件执行器或 SDK 版本已改变。"])
        if parameter_resolution := preflight["items"][0].get("parameter_resolution"):
            frozen["parameter_resolution"] = parameter_resolution
        if task_execution is not None:
            await verify_task_execution(self.repository._sf, task_execution, owner=self.datasets.owner,
                                        project_id=project_id, request=body, request_hash=request_hash)
            frozen["task_execution"] = task_execution
        try:
            response = await self.repository.enqueue(self.datasets.owner, project_id, key=key, request_hash=request_hash, request=request, frozen=frozen)
        except NdtNativeMethodConflict as exc:
            raise AnalysisAdmissionError("project_method_conflict", blockers=[str(exc)]) from exc
        return AnalysisStatus.model_validate(response)

    async def retry(
        self, project_id: str, analysis_id: str, body: AnalysisCancelRequest, *, key: str, require_skill: Callable[[str | None, str | None], str] | None = None,
        entrypoint: Literal["workbench", "conversation"] = "workbench", execution=None,
    ) -> AnalysisStatus:
        status = await self.status(project_id, analysis_id)
        if status.revision != body.expected_revision or status.state not in {"failed", "cancelled", "needs_attention"}:
            raise NdtConflictError("任务状态已改变或不允许重试，请刷新。")
        row = await self.repository.get_analysis_request(self.datasets.owner, project_id, analysis_id)
        snapshot = row.validation_snapshot_json
        request = snapshot.get("request")
        if not request:
            raise NdtConflictError("历史任务没有完整输入快照，请重新选择数据。")
        return await self.submit(project_id, AnalysisSubmitRequest.model_validate(request), key=key, require_skill=require_skill,
                                 entrypoint=entrypoint, retry_snapshot=snapshot, execution=execution)

    async def delete(self, project_id: str, analysis_id: str, *, expected_revision: int) -> None:
        await self.datasets.projects.get_project(project_id)
        await self.repository.delete_analysis_result(
            self.datasets.owner,
            project_id,
            analysis_id,
            expected_revision=expected_revision,
        )

    async def report_evidence(self, project_id: str, analysis_id: str):
        """Project an accepted receipt into the evidence used by report publication."""
        status, artifact, value, accepted = await self._execution_evidence(project_id, analysis_id)
        if status.state != "succeeded" or accepted is None or accepted.accepted_at is None:
            raise NdtConflictError("Only a successful accepted analysis result can be published.")

        # The receipt has already been checked against the persisted attempt and artifact.
        metrics = value["vendor_result"]
        if status.recipe_id == IAE_RECIPE_ID:
            _, original = await self._read_image(status, value, "original")
            metrics = _iae_report_facts(value.get("iae_result"), original)
        elif not isinstance(metrics, dict):
            raise NdtConflictError("The accepted result does not have publishable report data.")

        execution = self._execution_response(status, artifact, value, accepted)
        snapshot = {name: value for name, value in execution.items() if name not in {"vendor_json", "iae_result"}}
        snapshot["vendor_result"] = metrics
        return accepted, status.recipe_id, snapshot

    async def publish(
        self,
        project_id: str,
        body: NdtAnalysisPublishRequest,
        *,
        key: str,
    ) -> NdtPublishedAnalysisResultResponse:
        if not key.strip() or len(key) > 255:
            raise ValueError("Idempotency-Key must contain 1 to 255 nonblank characters.")
        await self.datasets.projects.get_project(project_id)
        accepted, recipe_id, snapshot = await self.report_evidence(body.source_project_id, body.analysis_id)
        provenance = snapshot["provenance"] if isinstance(snapshot["provenance"], dict) else {}
        adapter = adapter_for_recipe(recipe_id, accepted.recipe_version) if recipe_id else None
        identity = adapter.result_title(snapshot["vendor_result"]) if adapter else ""
        title = (body.title or identity or f"{provenance.get('software_id') or 'SDK'} 检测结果").strip()[:255]
        request_hash = _request_hash({"project_id": project_id, **body.model_dump(mode="json"), "source_result_hash": accepted.result_hash, "title": title})
        try:
            result = await self.repository.publish_analysis_result_idempotently(
                self.datasets.owner,
                project_id,
                source_project_id=body.source_project_id,
                source_analysis_id=body.analysis_id,
                source_result_id=accepted.result_id,
                source_result_hash=accepted.result_hash,
                title=title,
                snapshot=snapshot,
                idempotency_key=key,
                request_hash=request_hash,
                response_json_factory=lambda row: published_result_response(row).model_dump(mode="json"),
            )
        except NdtNativeMethodConflict as exc:
            raise AnalysisAdmissionError("project_method_conflict", blockers=[str(exc)]) from exc
        if result.outcome == "not_found" or not isinstance(result.response_json, dict):
            raise NdtNotFoundError("Accepted analysis result not found.")
        return NdtPublishedAnalysisResultResponse.model_validate(result.response_json)

    async def execution(self, project_id: str, analysis_id: str) -> dict:
        evidence = await self._execution_evidence(project_id, analysis_id)
        return self._execution_response(*evidence)

    @staticmethod
    def _execution_response(status, artifact, value, accepted) -> dict:
        successful = status.state == "succeeded" and accepted is not None
        response = {
            "analysis_id": status.analysis_id,
            "state": status.state,
            "result_id": accepted.result_id if successful else None,
            "output_sha256": artifact.sha256,
            "vendor_result": value["vendor_result"] if successful else None,
            "record_results": value.get("record_results", []) if successful else [],
            "vendor_json": value["vendor_json"] if successful else None,
            "error_code": "cancelled" if status.state == "cancelled" else value["error_code"],
            "elapsed_seconds": value["elapsed_seconds"],
            "warnings": value["warnings"],
            "provenance": value["provenance"],
            "adapter_version": value["adapter_version"],
            "platform": value["platform"] if "platform" in value else ("linux" if "linux" in value["adapter_version"] else "windows"),
            "binary_sha256": value["binary_sha256"],
        }
        if successful and "images" in value:
            response["images"] = value["images"]
        if successful and value.get("iae_result") is not None:
            response["iae_result"] = value["iae_result"]
        return response

    async def _execution_evidence(self, project_id: str, analysis_id: str):
        status = await self.status(project_id, analysis_id)
        if status.attempt is None:
            raise NdtNotFoundError("No execution evidence is available.")
        artifact = await self.repository.get_artifact(self.datasets.owner, project_id, execution_artifact_id(status.attempt.attempt_id))
        if artifact is None:
            raise NdtNotFoundError("No execution evidence is available.")
        value = await asyncio.to_thread(load_execution, self.datasets.paths, self.datasets.owner, analysis_id, status.attempt.attempt_id, artifact)
        accepted = await self.repository.accepted_result(self.datasets.owner, project_id, analysis_id)
        if status.state == "succeeded" and (accepted is None or accepted.output_sha256 != artifact.sha256 or accepted.output_artifact_id != artifact.artifact_id or accepted.attempt_id != status.attempt.attempt_id):
            raise DatasetIntegrityError("Accepted result no longer matches its execution artifact.")
        return status, artifact, value, accepted

    async def image(self, project_id: str, analysis_id: str, kind: str) -> tuple[bytes, dict]:
        if kind not in IMAGE_FILES:
            raise NdtNotFoundError("Analysis image not found.")
        status, _, value, accepted = await self._execution_evidence(project_id, analysis_id)
        if status.state != "succeeded" or accepted is None:
            raise NdtNotFoundError("Analysis image not found.")
        return await self._read_image(status, value, kind)

    async def _read_image(self, status, value: dict, kind: str) -> tuple[bytes, dict]:
        entry = value.get("images", {}).get(kind)
        if entry is None:
            raise NdtNotFoundError("Analysis image not found.")
        artifact = await self.repository.get_artifact(self.datasets.owner, status.project_id, entry["artifact_id"])
        if artifact is None:
            raise DatasetIntegrityError("Analysis image artifact is unavailable.")
        content = await asyncio.to_thread(
            load_analysis_image, self.datasets.paths, self.datasets.owner, status.analysis_id, status.attempt.attempt_id, kind, artifact, entry
        )
        return content, entry
