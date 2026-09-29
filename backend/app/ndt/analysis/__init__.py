"""Project-scoped native execution admission, queue and immutable raw results."""

import asyncio
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.ndt.analysis.artifacts import load_execution
from app.ndt.analysis.repository import AnalysisRepository, execution_artifact_id
from app.ndt.dataset_schemas import ParameterSource
from app.ndt.datasets import DatasetService
from app.ndt.schemas import NdtAnalysisPublishRequest, NdtPublishedAnalysisResultResponse
from app.ndt.services import NdtConflictError, NdtNotFoundError, _request_hash, published_result_response
from app.ndt.software_runtime import RECIPE_ID, RECIPE_VERSION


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
    parameters: dict[Annotated[str, Field(min_length=1, max_length=80)], ParameterSource] = Field(default_factory=dict, max_length=32)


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


class AnalysisService:
    """Share Dataset authorization and integrity checks with future API/tool callers."""

    def __init__(self, datasets: DatasetService):
        self.datasets = datasets
        self.repository = AnalysisRepository(datasets.repository._sf)

    @staticmethod
    async def capabilities() -> AnalysisCapabilities:
        from app.ndt.software import SoftwareCatalog

        catalog = await asyncio.to_thread(SoftwareCatalog().list)
        recipes, blockers = [], []
        for package in catalog:
            blockers.extend(package["runtime"]["blockers"])
            for operation in package["operations"]:
                if package["runtime"]["can_execute"] and operation["recipe_id"]:
                    recipes.append(
                        {
                            "recipe_id": operation["recipe_id"],
                            "recipe_version": operation["recipe_version"],
                            "software_id": package["software_id"],
                            "software_version": package["version"],
                            "package_sha256": package["package_sha256"],
                            "operation_id": operation["id"],
                            "name": operation["name"],
                            "result_kind": "vendor_json_unreviewed",
                        }
                    )
        return AnalysisCapabilities(analysis_available=bool(recipes), recipes=recipes, blockers=[] if recipes else blockers or AnalysisCapabilities().blockers)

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

    async def submit(self, project_id: str, body: AnalysisSubmitRequest, *, key: str) -> AnalysisStatus:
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
        if body.recipe_id != RECIPE_ID or body.recipe_version != RECIPE_VERSION:
            capabilities = await self.capabilities()
            raise AnalysisAdmissionError("analysis_unavailable", blockers=capabilities.blockers or ["所选配方没有可用执行器。"])
        if not body.package_sha256 or not body.software_version:
            raise AnalysisAdmissionError("software_version_required", blockers=["请刷新软件目录并固定软件及 SOP 版本。"])
        from app.ndt.software import SoftwareInput, SoftwarePreflightRequest, SoftwareService

        preflight = await SoftwareService(self.datasets).preflight(
            project_id,
            SoftwarePreflightRequest(
                software_id="telegraphpole",
                software_version=body.software_version,
                package_sha256=body.package_sha256,
                operation_id="analyze-original",
                inputs=[SoftwareInput(dataset_id=body.dataset_id, dataset_version=body.dataset_version, raw_sha256=body.raw_sha256, input_manifest_sha256=body.input_manifest_sha256, parameters=body.parameters)],
            ),
        )
        if not preflight["items"][0]["can_submit"]:
            blockers = [message for check in preflight["items"][0]["checks"] if check["state"] == "blocked" for message in check["messages"]]
            raise AnalysisAdmissionError("analysis_unavailable", blockers=blockers)
        frozen = {key: preflight[key] for key in ("software_id", "software_version", "package_sha256", "operation_id", "operation_version", "sop_version")}
        frozen.update(dataset=snapshot.model_dump(mode="json"), request=request, input_manifest_sha256=snapshot.input_manifest_sha256, raw_sha256=snapshot.raw_sha256)
        response = await self.repository.enqueue(self.datasets.owner, project_id, key=key, request_hash=request_hash, request=request, frozen=frozen)
        return AnalysisStatus.model_validate(response)

    async def retry(self, project_id: str, analysis_id: str, body: AnalysisCancelRequest, *, key: str) -> AnalysisStatus:
        status = await self.status(project_id, analysis_id)
        if status.revision != body.expected_revision or status.state not in {"failed", "cancelled", "needs_attention"}:
            raise NdtConflictError("任务状态已改变或不允许重试，请刷新。")
        row = await self.repository.get_analysis_request(self.datasets.owner, project_id, analysis_id)
        request = row.validation_snapshot_json.get("request")
        if not request:
            raise NdtConflictError("历史任务没有完整输入快照，请重新选择数据。")
        return await self.submit(project_id, AnalysisSubmitRequest.model_validate(request), key=key)

    async def delete(self, project_id: str, analysis_id: str, *, expected_revision: int) -> None:
        await self.datasets.projects.get_project(project_id)
        await self.repository.delete_analysis_result(
            self.datasets.owner,
            project_id,
            analysis_id,
            expected_revision=expected_revision,
        )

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
        await self.datasets.projects.get_project(body.source_project_id)
        execution = await self.execution(body.source_project_id, body.analysis_id)
        if execution["state"] != "succeeded" or not execution["result_id"] or not isinstance(execution["vendor_result"], dict):
            raise NdtConflictError("Only a successful accepted analysis result can be published.")
        accepted = await self.repository.get_accepted_result_by_id(self.datasets.owner, body.source_project_id, execution["result_id"])
        if accepted is None:
            raise NdtNotFoundError("Accepted analysis result not found.")
        provenance = execution.get("provenance") if isinstance(execution.get("provenance"), dict) else {}
        metrics = execution["vendor_result"]
        identity = " ".join(str(metrics.get(name) or "").strip() for name in ("lineName", "poleNumber")).strip()
        title = (body.title or identity or f"{provenance.get('software_id') or 'SDK'} 检测结果").strip()[:255]
        snapshot = {name: value for name, value in execution.items() if name != "vendor_json"}
        request_hash = _request_hash({"project_id": project_id, **body.model_dump(mode="json"), "source_result_hash": accepted.result_hash, "title": title})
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
        if result.outcome == "not_found" or not isinstance(result.response_json, dict):
            raise NdtNotFoundError("Accepted analysis result not found.")
        return NdtPublishedAnalysisResultResponse.model_validate(result.response_json)

    async def execution(self, project_id: str, analysis_id: str) -> dict:
        status = await self.status(project_id, analysis_id)
        if status.attempt is None:
            raise NdtNotFoundError("No execution evidence is available.")
        artifact = await self.repository.get_artifact(self.datasets.owner, project_id, execution_artifact_id(status.attempt.attempt_id))
        if artifact is None:
            raise NdtNotFoundError("No execution evidence is available.")
        value = await asyncio.to_thread(load_execution, self.datasets.paths, self.datasets.owner, analysis_id, status.attempt.attempt_id, artifact)
        accepted = await self.repository.accepted_result(self.datasets.owner, project_id, analysis_id)
        if status.state == "succeeded" and (accepted is None or accepted.output_sha256 != artifact.sha256 or accepted.output_artifact_id != artifact.artifact_id or accepted.attempt_id != status.attempt.attempt_id):
            from app.ndt.datasets import DatasetIntegrityError

            raise DatasetIntegrityError("Accepted result no longer matches its execution artifact.")
        successful = status.state == "succeeded" and accepted is not None
        return {
            "analysis_id": analysis_id,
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
            "platform": value.get("platform", "linux" if "linux" in value["adapter_version"] else "windows"),
            "binary_sha256": value["binary_sha256"],
        }
