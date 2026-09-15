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
    replaces: list[str] = Field(default_factory=list, max_length=30)
    license: StandardLicense

    @model_validator(mode="after")
    def verified_status(self):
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
