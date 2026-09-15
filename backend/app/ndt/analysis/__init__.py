"""Analysis admission boundary; native integration awaits verified materials."""

from typing import Annotated, Literal, NoReturn

from pydantic import BaseModel, ConfigDict, Field

from app.ndt.dataset_schemas import ParameterSource
from app.ndt.datasets import DatasetService
from app.ndt.services import NdtNotFoundError, _request_hash


class AnalysisCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["ndt-analysis-capabilities-v1"] = "ndt-analysis-capabilities-v1"
    analysis_available: Literal[False] = False
    # ponytail: no recipe schema until the actual software contract is verified.
    # Replace this empty-only list with verified Recipe profiles during native integration.
    recipes: list[dict] = Field(default_factory=list, max_length=0)
    blockers: list[str] = Field(default_factory=lambda: ["U01", "U02", "U03b", "U04"])


class AnalysisSubmitRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)

    dataset_id: str = Field(min_length=1, max_length=64)
    dataset_version: int = Field(ge=1)
    raw_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    recipe_id: str = Field(min_length=1, max_length=128)
    recipe_version: str = Field(min_length=1, max_length=128)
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
    state: str  # Preserve unrecognized persisted states; never invent a terminal state.
    revision: int
    attempt: AnalysisAttemptStatus | None
    progress: None = None


class AnalysisCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=1)


class AnalysisService:
    """Share Dataset authorization and integrity checks with future API/tool callers."""

    def __init__(self, datasets: DatasetService):
        self.datasets = datasets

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

    async def submit(self, project_id: str, body: AnalysisSubmitRequest, *, key: str) -> NoReturn:
        """Reject unexecutable submissions before creating any durable task."""
        if not key.strip() or len(key) > 255:
            raise ValueError("Idempotency-Key must contain 1 to 255 nonblank characters.")
        snapshot = await self.datasets.get(project_id, body.dataset_id, version=body.dataset_version)
        if snapshot.raw_sha256 != body.raw_sha256:
            raise AnalysisAdmissionError("input_hash_mismatch")
        await self.datasets.raw_path(snapshot)
        if snapshot.validation_status != "valid":
            raise AnalysisAdmissionError("dataset_not_valid")
        # No enable flag or client declaration may bypass missing software evidence.
        raise AnalysisAdmissionError("analysis_unavailable", blockers=AnalysisCapabilities().blockers)
