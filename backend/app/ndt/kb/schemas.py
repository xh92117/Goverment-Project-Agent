"""Explicit standards provenance and reuse permissions, owned by the app."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class StandardLicense(StrictModel):
    store_full_text: bool = False
    display: bool = False
    snippets: bool = False
    export: bool = False
    external_model: bool = False
    external_embedding: bool = False
    snippet_chars: int = Field(default=240, ge=1, le=2000)
    authorization_source: str = Field(min_length=1, max_length=2000)


class StandardMetadata(StrictModel):
    standard_number: str = Field(min_length=1, max_length=120)
    edition: str = Field(min_length=1, max_length=120)
    title: str = Field(min_length=1, max_length=300)
    method: Literal["impact_echo"] = "impact_echo"
    status: Literal["unknown", "current", "superseded", "withdrawn"] = "unknown"
    status_source: str | None = Field(default=None, max_length=2000)
    status_checked_on: date | None = None
    source: str = Field(min_length=1, max_length=2000)
    effective_on: date | None = None
    valid_until: date | None = None
    structures: list[str] = Field(default_factory=list, max_length=30)
    regions: list[str] = Field(default_factory=list, max_length=30)
    replaces: list[str] = Field(default_factory=list, max_length=30)
    license: StandardLicense

    @model_validator(mode="after")
    def verified_status(self):
        if self.effective_on and self.valid_until and self.valid_until < self.effective_on:
            raise ValueError("valid_until must not precede effective_on")
        if self.status != "unknown" and (not self.status_source or not self.status_checked_on):
            raise ValueError("Known status requires a source and check date")
        return self


class StandardPage(StrictModel):
    page: int | None = Field(default=None, ge=1)
    text: str = Field(min_length=1, max_length=200_000)


class StandardImport(StrictModel):
    metadata: StandardMetadata
    pages: list[StandardPage] = Field(default_factory=list, max_length=1000)
    base_generation: str | None = None
    chunk_chars: int = Field(default=8000, ge=1000, le=20_000)

    @model_validator(mode="after")
    def authorization(self):
        if self.pages and not self.metadata.license.store_full_text:
            raise ValueError("Full-text storage is not authorized; submit metadata only")
        if sum(len(page.text) for page in self.pages) > 2_000_000:
            raise ValueError("Source exceeds the 2 million character import limit")
        known = [page.page for page in self.pages if page.page is not None]
        if known != sorted(set(known)):
            raise ValueError("Known page numbers must be unique and ordered")
        return self


class GenerationActivation(StrictModel):
    generation: str
    expected_version: int = Field(ge=0)


class LicenseUpdate(StrictModel):
    license: StandardLicense
    expected_version: int = Field(ge=0)


class StandardStatus(StrictModel):
    status: Literal["unknown", "current", "superseded", "withdrawn"]
    status_source: str = Field(min_length=1, max_length=2000)
    status_checked_on: date


class StatusUpdate(StandardStatus):
    expected_version: int = Field(ge=0)


class StandardsSearch(StrictModel):
    query: str = Field(default="", max_length=2000)
    scope: Literal["private", "public", "auto"] = "auto"
    generation: str | None = Field(default=None, pattern=r"^gen_[a-f0-9]{32}$")
    standard_number: str | None = Field(default=None, min_length=1, max_length=120)
    edition: str | None = Field(default=None, min_length=1, max_length=120)
    clause_number: str | None = Field(default=None, min_length=1, max_length=120)
    method: Literal["impact_echo"] = "impact_echo"
    structures: list[str] = Field(default_factory=list, max_length=30)
    regions: list[str] = Field(default_factory=list, max_length=30)
    statuses: list[Literal["unknown", "current", "superseded", "withdrawn"]] = Field(default_factory=lambda: ["current"], min_length=1, max_length=4)
    valid_on: date | None = None
    purpose: Literal["snippets", "external_model"] = "snippets"
    limit: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def fixed_scope(self):
        if self.generation and self.scope == "auto":
            raise ValueError("A fixed generation requires private or public scope")
        if not self.query and not self.standard_number:
            raise ValueError("Provide query or standard_number")
        if self.clause_number and not self.standard_number:
            raise ValueError("clause_number requires standard_number")
        return self


class EvidenceRef(StrictModel):
    schema_version: Literal["ndt-evidence-v1"] = "ndt-evidence-v1"
    scope: Literal["private", "public"]
    generation: str = Field(pattern=r"^gen_[a-f0-9]{32}$")
    standard_id: str = Field(pattern=r"^std_[a-f0-9]{32}$")
    clause_id: str = Field(pattern=r"^std_[a-f0-9]{32}_\d+_\d+$")
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    content_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class EvidenceRead(StrictModel):
    reference: EvidenceRef
    purpose: Literal["display", "snippets", "export", "external_model"] = "display"
