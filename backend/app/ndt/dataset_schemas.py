"""Raw intake contracts; no input format is approved until U03 is closed."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class ParameterSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True)

    value: float | Annotated[str, Field(min_length=1, max_length=500)]
    unit: str = Field(min_length=1, max_length=80)
    source: str = Field(min_length=1, max_length=500)


class DatasetValidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_version: int = Field(ge=1)
    parameters: dict[Annotated[str, Field(min_length=1, max_length=80)], ParameterSource] = Field(default_factory=dict, max_length=32)


class DatasetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["ndt-dataset-v1"] = "ndt-dataset-v1"
    dataset_id: str
    project_id: str
    raw_artifact_id: str
    raw_sha256: str
    size_bytes: int
    filename: str
    source_format: Literal["unconfirmed"] = "unconfirmed"
    method: Literal["impact_echo"] = "impact_echo"
    version: int
    parameters: dict[str, ParameterSource]
    validation_status: Literal["valid", "invalid", "needs_parameters"]
    validator_version: Literal["raw-intake-v1"] = "raw-intake-v1"
    errors: list[str]
    analysis_ready: Literal[False] = False
    created_at: str
    updated_at: str


class DatasetPreview(BaseModel):
    dataset_id: str
    version: int
    status: Literal["waiting_for_format_confirmation"] = "waiting_for_format_confirmation"
    points: list = Field(default_factory=list, max_length=0)
    reason: str = "U03 is required before parsing or software preview."
