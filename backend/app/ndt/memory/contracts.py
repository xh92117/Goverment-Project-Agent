"""memory.v1 requests. Scope and identity never come from model arguments."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Id = Annotated[str, Field(min_length=1, max_length=128)]
Hash = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
MemoryType = Literal["background", "assumption", "preference", "workflow", "verified_experience"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class TimeRange(StrictModel):
    since: str | None = None
    until: str | None = None

    @model_validator(mode="after")
    def dates(self):
        if not self.model_fields_set or any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("A timestamp is required")
        values = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in (self.since, self.until) if value]
        if any(value.tzinfo is None for value in values) or (len(values) == 2 and values[0] > values[1]):
            raise ValueError("Invalid timestamp range")
        return self


class SearchRequest(StrictModel):
    api_version: Literal["memory.v1"]
    query: str = Field(min_length=1, max_length=4096)
    targets: list[Literal["memory", "archive_batch"]] = Field(default_factory=lambda: ["memory", "archive_batch"], min_length=1, max_length=2)
    limit: int = Field(default=5, ge=1, le=20)
    types: list[MemoryType] | None = Field(default=None, min_length=1, max_length=5)
    tiers: list[Literal["active", "dormant"]] = Field(default_factory=lambda: ["active", "dormant"], min_length=1, max_length=2)
    time_range: TimeRange | None = None
    time_basis: Literal["valid_time", "recorded_time"] = "valid_time"
    cursor: str | None = Field(default=None, min_length=1, max_length=2048)
    max_output_tokens: int = Field(default=1024, ge=128, le=4096)

    @field_validator("types", "time_range", "cursor", mode="before")
    @classmethod
    def no_explicit_null(cls, value):
        if value is None:
            raise ValueError("Omit optional fields instead of sending null")
        return value

    @model_validator(mode="after")
    def unique_filters(self):
        for values in (self.targets, self.types, self.tiers):
            if values is not None and len(values) != len(set(values)):
                raise ValueError("Duplicate filter")
        if not self.query.strip():
            raise ValueError("Empty query")
        return self


class GetMemoryRequest(StrictModel):
    api_version: Literal["memory.v1"]
    target_type: Literal["memory"]
    memory_id: Id
    revision: int = Field(ge=1)
    expected_content_hash: Hash | None = None
    read_mode: Literal["current", "historical"] = "current"
    offset_chars: int = Field(default=0, ge=0)
    length_chars: int = Field(default=4000, ge=1, le=16000)
    max_output_tokens: int = Field(default=1024, ge=128, le=4096)

    @field_validator("expected_content_hash", mode="before")
    @classmethod
    def no_explicit_null(cls, value):
        if value is None:
            raise ValueError("Omit optional hash instead of sending null")
        return value


class GetArchiveRequest(StrictModel):
    api_version: Literal["memory.v1"]
    target_type: Literal["archive_batch"]
    batch_id: Id
    expected_content_hash: Hash
    message_offset: int = Field(default=0, ge=0)
    message_limit: int = Field(default=5, ge=1, le=20)
    max_output_tokens: int = Field(default=1024, ge=128, le=4096)


# One public tool exposes the exact union, without adding a caller-selected scope.
class GetRequest(StrictModel):
    api_version: Literal["memory.v1"]
    target_type: Literal["memory", "archive_batch"]
    memory_id: Id | None = None
    revision: int | None = Field(default=None, ge=1)
    batch_id: Id | None = None
    expected_content_hash: Hash | None = None
    read_mode: Literal["current", "historical"] = "current"
    offset_chars: int = Field(default=0, ge=0)
    length_chars: int = Field(default=4000, ge=1, le=16000)
    message_offset: int = Field(default=0, ge=0)
    message_limit: int = Field(default=5, ge=1, le=20)
    max_output_tokens: int = Field(default=1024, ge=128, le=4096)

    @model_validator(mode="after")
    def validate_variant(self):
        variant = GetMemoryRequest if self.target_type == "memory" else GetArchiveRequest
        variant.model_validate(self.model_dump(include=(self.model_fields_set - {"runtime"}) | {"api_version", "target_type"}))
        return self

    def variant(self):
        variant = GetMemoryRequest if self.target_type == "memory" else GetArchiveRequest
        return variant.model_validate(self.model_dump(include=(self.model_fields_set - {"runtime"}) | {"api_version", "target_type"}))


class Candidate(StrictModel):
    memory_id: Id | None = None
    expected_revision: int = Field(default=0, ge=0)
    type: Literal["assumption", "preference", "workflow"] = "assumption"
    content: str = Field(min_length=1, max_length=4000)
    batch_id: Id
    message_id: Id
    quote: str = Field(min_length=1, max_length=8000)
    valid_time: TimeRange | None = None


class CandidateSet(StrictModel):
    candidates: list[Candidate] = Field(max_length=30)
