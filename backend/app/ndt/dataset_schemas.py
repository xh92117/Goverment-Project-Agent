"""Raw intake and explicitly selected, versioned waveform input contracts."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

PairSoftwareId = Literal["telegraphpole", "iae"]
PairSourceFormat = Literal["telegraphpole-oac3-bin-v1", "iae-oac3-bin-v1"]
PairValidatorVersion = Literal["telegraphpole-structure-v1", "iae-structure-v1"]
MAX_RAW_PREVIEW_POINTS = 8192


class ParameterSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True)

    value: float | Annotated[str, Field(min_length=1, max_length=500)]
    unit: str = Field(min_length=1, max_length=80)
    source: str = Field(min_length=1, max_length=500)


class WaveformFormat(BaseModel):
    """Explicit file dialect; BIN is never identified from its extension alone."""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["bin-oac-f32le-v1", "waveform-csv-v1"]
    oac_text: str | None = Field(default=None, max_length=16384)


class WaveformMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    records: int
    points_per_record: int
    channels: Literal[2] = 2
    sample_interval_us: float
    amplitude_unit: Literal["V"] = "V"
    time_origin: Literal["record_start"] = "record_start"
    source: str


class DatasetValidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_version: int = Field(ge=1)
    parameters: dict[Annotated[str, Field(min_length=1, max_length=80)], ParameterSource] = Field(default_factory=dict, max_length=32)
    waveform_format: WaveformFormat | None = None


class DatasetCompanion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    artifact_id: str
    filename: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1, le=65536)


class DatasetResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal["ndt-dataset-v1"] = "ndt-dataset-v1"
    dataset_id: str
    project_id: str
    raw_artifact_id: str
    raw_sha256: str
    size_bytes: int
    filename: str
    source_format: Literal["unconfirmed", "bin-oac-f32le-v1", "waveform-csv-v1"] | PairSourceFormat = "unconfirmed"
    method: Literal["impact_echo"] = "impact_echo"
    version: int
    parameters: dict[str, ParameterSource]
    validation_status: Literal["valid", "invalid", "needs_parameters"]
    validator_version: Literal["raw-intake-v1", "waveform-v1"] | PairValidatorVersion = "raw-intake-v1"
    companion: DatasetCompanion | None = None
    input_manifest_sha256: str | None = None
    software_metadata: dict = Field(default_factory=dict)
    waveform_format: WaveformFormat | None = None
    waveform: WaveformMetadata | None = None
    errors: list[str]
    analysis_ready: Literal[False] = False
    created_at: str
    updated_at: str


class PreviewPoint(BaseModel):
    sample: int
    time_us: float
    voltage: float


class RawPreviewPoint(BaseModel):
    sample: int
    value: float


class RawDatasetPreview(BaseModel):
    dataset_id: str
    version: int
    record: int
    channel: int
    records: int
    channels: int
    points_per_record: int
    points: list[RawPreviewPoint] = Field(max_length=MAX_RAW_PREVIEW_POINTS)
    amplitude_unit: None = None
    sample_interval_unit: None = None
    reduction: Literal["min-max"] = "min-max"


class DatasetPreview(BaseModel):
    dataset_id: str
    version: int
    status: Literal["waiting_for_format_confirmation", "ready", "invalid", "needs_parameters"] = "waiting_for_format_confirmation"
    record: int = 0
    channel: int = 0
    amplitude_unit: Literal["V"] = "V"
    time_origin: Literal["record_start"] = "record_start"
    points: list[PreviewPoint] = Field(default_factory=list, max_length=2048)
    reason: str = "请先确认文件格式和采集参数，再校验并预览波形。"
