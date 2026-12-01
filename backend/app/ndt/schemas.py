"""Versioned HTTP contracts for the Phase 1 NDT project foundation.

The models in this module are deliberately framework-neutral: importing the
``app.ndt`` package remains side-effect free. Routers translate these values
to the application-owned persistence records in :mod:`app.ndt.repositories`.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.ndt.kb.schemas import LibraryReference

SCHEMA_VERSION = "1.0.0"
NDT_PROJECT_TYPE = "ndt-impact-echo"
NdtProjectType = Literal["ndt", "ndt-impact-echo"]
NDT_PROJECT_TYPES = frozenset(("ndt", NDT_PROJECT_TYPE))
NdtProjectMethod = Literal["impact_echo", "low_strain"]
_ANALYSIS_RESULT_IDS_DESCRIPTION = "Accepted result lineage in this project: use result.result_id, never analysis_id or published_result_id. This does not publish a result or authorize importing unpublished SDK output into a report."
_PUBLISHED_RESULT_IDS_DESCRIPTION = (
    "Results explicitly published to this project: use published_result_id returned by published_results, never source_result_id, result_id or analysis_id. "
    "If none is published, report the gap; do not substitute an accepted result ID."
)


class ContractHeader(BaseModel):
    """Require an explicitly supported schema version without accepting extra fields."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    schema_version: Literal["1.0.0"]


class NdtProjectMetadata(ContractHeader):
    """The original registration, which did not distinguish confirmation from a default."""

    method: Literal["impact_echo"]


class NdtProjectRegistration(BaseModel):
    """Project inputs explicitly registered by the owner."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    schema_version: Literal["1.1.0"]
    method: NdtProjectMethod | None
    specimen_ids: list[Annotated[str, Field(min_length=1, max_length=120)]] | None = Field(default=None, min_length=1, max_length=200)

    @model_validator(mode="after")
    def validate_specimen_ids(self) -> NdtProjectRegistration:
        if self.specimen_ids is not None and (
            any(value != value.strip() or not value.isprintable() for value in self.specimen_ids)
            or len(self.specimen_ids) != len(set(self.specimen_ids))
        ):
            raise ValueError("Specimen IDs must be distinct, printable and free of surrounding whitespace.")
        return self


NdtProjectMetadataInput = Annotated[NdtProjectMetadata | NdtProjectRegistration, Field(discriminator="schema_version")]


def project_registered_inputs(metadata: NdtProjectMetadata | NdtProjectRegistration) -> dict:
    if isinstance(metadata, NdtProjectMetadata):
        method_origin = "legacy"
        specimen_ids = None
    else:
        method_origin = "confirmed" if metadata.method is not None else "unset"
        specimen_ids = metadata.specimen_ids
    return {
        "method": {"value": metadata.method, "origin": method_origin},
        "specimen_ids": {"values": specimen_ids, "origin": "confirmed" if specimen_ids is not None else "unset"},
    }


class _RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class NdtProjectCreateRequest(_RequestModel):
    name: str = Field(min_length=1, max_length=120)
    project_id: str | None = Field(default=None, min_length=1, max_length=255)
    metadata: NdtProjectMetadataInput


class NdtProjectPatchRequest(_RequestModel):
    expected_version: int = Field(ge=1)
    name: str | None = Field(default=None, max_length=120)
    metadata: NdtProjectMetadataInput | None = None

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
    type: NdtProjectType
    status: Literal["draft"]
    metadata: NdtProjectMetadataInput
    version: int = Field(ge=1)
    created_at: str
    updated_at: str


_DRAFT_CONTENT_DESCRIPTION = (
    "完整正文。报告必须保持已发布资料的信息粒度：只有总数、完整数量和个别缺项时，"
    "用汇总列表，不生成逐条记录表、不反推其余编号或未说明的单元格状态。"
    "项目登记方法只写登记性质；没有提供活动/设备资料应写资料未提供，不能断言没有检测、没有使用设备。"
    "结果表每个单元格和每项肯定/否定陈述均须有实际来源；不能因合成演示声明而补全事实。"
)


class NdtDeliverableCreateRequest(_RequestModel):
    template_reference: LibraryReference | None = None
    kind: Literal["plan", "report"]
    title: str = Field(min_length=1, max_length=255)
    content: str = Field(max_length=2_000_000, description=_DRAFT_CONTENT_DESCRIPTION)
    analysis_result_ids: list[str] = Field(default_factory=list, max_length=50, description=_ANALYSIS_RESULT_IDS_DESCRIPTION)
    published_result_ids: list[str] = Field(default_factory=list, max_length=50, description=_PUBLISHED_RESULT_IDS_DESCRIPTION)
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
    content: str | None = Field(default=None, max_length=2_000_000, description=_DRAFT_CONTENT_DESCRIPTION)
    analysis_result_ids: list[str] | None = Field(default=None, max_length=50, description=_ANALYSIS_RESULT_IDS_DESCRIPTION)
    published_result_ids: list[str] | None = Field(default=None, max_length=50, description=_PUBLISHED_RESULT_IDS_DESCRIPTION)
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
    demo_result_ids: list[str] = Field(default_factory=list)
    based_on_version_id: str | None = None
    source_plan_version_id: str | None = None
    evidence_ref_ids: list[str] = Field(default_factory=list)
    project_facts_snapshot: dict = Field(default_factory=dict)
    template_reference: LibraryReference | None = None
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
