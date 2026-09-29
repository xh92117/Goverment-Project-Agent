"""Versioned HTTP contracts for the Phase 1 NDT project foundation.

The models in this module are deliberately framework-neutral: importing the
``app.ndt`` package remains side-effect free. Routers translate these values
to the application-owned persistence records in :mod:`app.ndt.repositories`.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

SCHEMA_VERSION = "1.0.0"
NDT_PROJECT_TYPE = "ndt-impact-echo"


class ContractHeader(BaseModel):
    """Require an explicitly supported schema version without accepting extra fields."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal["1.0.0"]


class NdtProjectMetadata(ContractHeader):
    """The Phase 1 metadata surface for the confirmed impact-echo method."""

    method: Literal["impact_echo"]


class _RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NdtProjectCreateRequest(_RequestModel):
    name: str = Field(min_length=1, max_length=120)
    project_id: str | None = Field(default=None, min_length=1, max_length=255)
    metadata: NdtProjectMetadata


class NdtProjectPatchRequest(_RequestModel):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, max_length=120)
    metadata: NdtProjectMetadata | None = None

    @model_validator(mode="after")
    def require_change(self) -> NdtProjectPatchRequest:
        if self.name is None and self.metadata is None:
            raise ValueError("Provide name or metadata.")
        if isinstance(self.name, str) and not self.name.strip():
            raise ValueError("Project name is required.")
        return self


class NdtProjectResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    project_id: str
    name: str
    type: Literal["ndt-impact-echo"]
    status: Literal["draft"]
    metadata: NdtProjectMetadata
    version: int = Field(ge=1)
    created_at: str
    updated_at: str


class NdtDeliverableCreateRequest(_RequestModel):
    kind: Literal["plan", "report"]
    title: str = Field(min_length=1, max_length=255)
    content: str = Field(max_length=2_000_000)
    analysis_result_ids: list[str] = Field(default_factory=list, max_length=50)
    published_result_ids: list[str] = Field(default_factory=list, max_length=50)
    source_plan_version_id: str | None = Field(default=None, min_length=1, max_length=64)
    evidence_ref_ids: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def validate_lineage(self) -> NdtDeliverableCreateRequest:
        if self.kind != "report" and self.source_plan_version_id is not None:
            raise ValueError("Only reports can cite a source plan version.")
        return self


class NdtDeliverablePatchRequest(_RequestModel):
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, max_length=255)
    content: str | None = Field(default=None, max_length=2_000_000)
    analysis_result_ids: list[str] | None = Field(default=None, max_length=50)
    published_result_ids: list[str] | None = Field(default=None, max_length=50)
    source_plan_version_id: str | None = Field(default=None, min_length=1, max_length=64)
    evidence_ref_ids: list[str] | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def require_change(self) -> NdtDeliverablePatchRequest:
        if self.title is None and self.content is None and self.analysis_result_ids is None and self.published_result_ids is None and "source_plan_version_id" not in self.model_fields_set and self.evidence_ref_ids is None:
            raise ValueError("Provide title, content, or result IDs.")
        if isinstance(self.title, str) and not self.title.strip():
            raise ValueError("Deliverable title is required.")
        return self


class NdtDeliverableVersionCreateRequest(_RequestModel):
    expected_version: int = Field(ge=1)


class NdtDeliverableResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    deliverable_id: str
    project_id: str
    kind: Literal["plan", "report"]
    status: Literal["draft"]
    title: str
    content: str
    content_hash: str
    version: int = Field(ge=1)
    created_at: str
    updated_at: str


class NdtDeliverableVersionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version_id: str
    deliverable_id: str
    project_id: str
    version: int = Field(ge=1)
    content: str
    content_hash: str
    analysis_result_ids: list[str] = Field(default_factory=list)
    published_result_ids: list[str] = Field(default_factory=list)
    source_plan_version_id: str | None = None
    evidence_ref_ids: list[str] = Field(default_factory=list)
    project_facts_snapshot: dict = Field(default_factory=dict)
    analysis_lineage: list[dict] = Field(default_factory=list)
    published_result_lineage: list[dict] = Field(default_factory=list)
    revalidation_reasons: list[str] = Field(default_factory=list)
    created_at: str


class NdtAnalysisPublishRequest(_RequestModel):
    source_project_id: str = Field(min_length=1, max_length=255)
    analysis_id: str = Field(min_length=1, max_length=64)
    title: str | None = Field(default=None, min_length=1, max_length=255)


class NdtPublishedAnalysisResultResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    published_result_id: str
    project_id: str
    source_project_id: str
    source_analysis_id: str
    source_result_id: str
    title: str
    software_id: str
    recipe_id: str
    recipe_version: str
    adapter_version: str | None
    metrics: dict
    warnings: list[str]
    record_result_count: int = Field(ge=0)
    source_result_hash: str
    published_at: str
