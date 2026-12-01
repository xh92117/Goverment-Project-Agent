"""Contracts for scoped, immutable knowledge-library builds."""
from datetime import date
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, model_validator

from app.ndt.kb.graph_prompts import GraphProfile
from app.ndt.kb.schemas import LibraryReference as LibraryReference
from app.ndt.kb.schemas import LibraryStandardMetadata, StandardStatus, StrictModel

Scope = Literal["private", "public"]
DocumentType = Literal["standard", "plan_template", "report_template", "reference"]


class Permissions(StrictModel):
    store_full_text: bool = True
    display: bool = True
    snippets: bool = True
    export: bool = False
    external_model: bool = False
    external_embedding: bool = False
    external_parser: bool = False
    snippet_chars: int = Field(default=2000, ge=1, le=2000)
    authorization_source: str = Field(min_length=1, max_length=2000)


class RecipeParameters(StrictModel):
    chunk_strategy: Literal["structure", "parent_child", "delimiter"] = "structure"
    delimiter: Annotated[str, StringConstraints(strip_whitespace=False)] = Field(default="\n\n", min_length=1, max_length=100)
    parent_target_tokens: int = Field(default=1200, ge=400, le=8000)
    target_tokens: int = Field(default=400, ge=100, le=2000)
    overlap_tokens: int = Field(default=0, ge=0, le=300)
    protect_tables: Literal[True] = True
    summary_chars: int = Field(default=200, ge=50, le=500)
    semantic_index: bool = False
    max_embedding_chars: int = Field(default=200_000, ge=1000, le=2_000_000)
    pages: list[int] = Field(default_factory=list, max_length=1000)
    ocr: bool = False
    graph_extraction: Literal["references", "model"] = "references"
    graph_model: str = Field(default="", max_length=200)
    graph_profile: GraphProfile = "auto"
    max_graph_calls: int = Field(default=10, ge=1, le=100)
    wiki_model: str = Field(default="", max_length=200)
    max_wiki_calls: int = Field(default=10, ge=1, le=100)

    @model_validator(mode="after")
    def overlap(self):
        if self.chunk_strategy == "delimiter" and not self.delimiter:
            raise ValueError("请填写分块符")
        if self.chunk_strategy == "parent_child" and self.parent_target_tokens <= self.target_tokens:
            raise ValueError("父块目标长度须大于子块长度")
        if self.chunk_strategy == "parent_child" and self.overlap_tokens:
            raise ValueError("父子分块不使用重叠，请设为 0")
        if self.overlap_tokens >= self.target_tokens:
            raise ValueError("重叠必须小于目标块长")
        return self


class TemplateField(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["text", "number", "date"] = "text"
    unit: str = Field(default="", max_length=40)
    required: bool = True
    source: Literal["project", "equipment", "result", "evidence", "manual"] = "manual"
    source_key: str = Field(default="", max_length=200)
    anchor: str = Field(default="", max_length=200)


class BuildSelection(StrictModel):
    upload_id: str = Field(pattern=r"^up_[a-f0-9]{32}$")
    document_id: str | None = Field(default=None, pattern=r"^doc_[a-f0-9]{32}$")
    independent: bool = False
    title: str = Field(min_length=1, max_length=300)
    document_type: DocumentType = "reference"
    edition: str = Field(default="未标注", min_length=1, max_length=120)
    method: Literal["chunks", "llm_wiki", "wiki", "graph", "visual"] = "chunks"
    parameters: RecipeParameters = Field(default_factory=RecipeParameters)
    permissions: Permissions
    standard: LibraryStandardMetadata | None = None
    fields: list[TemplateField] = Field(default_factory=list, max_length=200)
    confirmed: bool = False

    @model_validator(mode="after")
    def compatibility(self):
        if self.method == "graph" and self.parameters.semantic_index:
            raise ValueError("知识图谱不构建分块向量索引")
        if self.method == "llm_wiki" and self.parameters.semantic_index:
            raise ValueError("LLM Wiki 使用页面与来源索引，请勿同时开启分块向量索引")
        if self.parameters.chunk_strategy != "structure" and self.method != "chunks":
            raise ValueError("父子和分块符策略仅用于结构分块方法")
        if not self.permissions.store_full_text:
            raise ValueError("本构建需要原文存储许可")
        if self.document_type == "standard":
            if self.standard is None or not self.standard.license.store_full_text:
                raise ValueError("规范构建需要标准信息及原文存储许可")
            if self.method == "wiki":
                raise ValueError("规范不能作为模板 Wiki")
        elif self.standard is not None:
            raise ValueError("标准元数据仅用于标准与规程")
        if self.method == "wiki" and self.document_type not in {"plan_template", "report_template"}:
            raise ValueError("本轮 Wiki 配方用于方案或报告模板")
        if len({field.name for field in self.fields}) != len(self.fields):
            raise ValueError("字段名称不得重复")
        return self


class RetrievalSettings(StrictModel):
    strategy: Literal["auto", "keyword", "semantic", "hybrid", "graph", "wiki"] = "auto"
    graph_depth: int = Field(default=1, ge=0, le=3)
    candidate_limit: int = Field(default=30, ge=5, le=100)
    similarity_threshold: float = Field(default=0, ge=0, le=1, allow_inf_nan=False)
    rerank: bool = False
    max_model_calls: int = Field(default=1, ge=0, le=2)
    limit: int = Field(default=5, ge=1, le=20)

    @model_validator(mode="after")
    def candidate_count(self):
        if self.candidate_limit < self.limit:
            raise ValueError("候选数不能小于 Top-K")
        return self


class BuildRequest(StrictModel):
    embedding_profile: str | None = Field(default=None, pattern=r"^emb_[a-f0-9]{32}$", exclude_if=lambda value: value is None)
    files: list[BuildSelection] = Field(min_length=1, max_length=20)
    base_generation: str | None = Field(default=None, pattern=r"^gen_[a-f0-9]{32}$")
    retrieval: RetrievalSettings | None = None


class BuildStart(StrictModel):
    preview_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    request: BuildRequest


class ChunkDraft(StrictModel):
    anchor: str | None = Field(default=None, max_length=200)
    source_anchors: list[str] = Field(default_factory=list, max_length=5000)
    title: str = Field(min_length=1, max_length=1000)
    text: str = Field(min_length=1, max_length=200_000)
    enabled: bool = True


class ChunkAdjustment(StrictModel):
    generation: str = Field(pattern=r"^gen_[a-f0-9]{32}$")
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_version: int = Field(ge=0)
    chunks: list[ChunkDraft] = Field(min_length=1, max_length=5000)
    rechunk: bool = False
    target_tokens: int = Field(default=400, ge=100, le=8000)
    confirm_template: bool = False

    @model_validator(mode="after")
    def limits(self):
        if sum(len(chunk.text) for chunk in self.chunks) > 2_000_000:
            raise ValueError("分块正文超过200万字符")
        if any(not chunk.text.strip() or not chunk.title.strip() for chunk in self.chunks):
            raise ValueError("分块标题和正文不能为空")
        return self


class ChunkBuild(StrictModel):
    preview_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    request: ChunkAdjustment




class _SearchCriteria(RetrievalSettings):
    query: str = Field(min_length=1, max_length=2000)
    document_ids: list[str] = Field(default_factory=list, max_length=100)
    edition: str | None = None


class GeneralKnowledgeSearch(_SearchCriteria):
    """Agent search for templates and references in a server-selected scope."""

    document_type: Literal["plan_template", "report_template", "reference"] | None = None


class LibrarySearch(_SearchCriteria):
    document_type: DocumentType | None = None
    standard_number: str | None = None
    clause_number: str | None = None
    statuses: list[Literal["unknown", "current", "superseded", "withdrawn"]] = Field(default_factory=lambda: ["current"], min_length=1, max_length=4)
    valid_on: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")

    @model_validator(mode="after")
    def filters(self):
        if self.clause_number and not self.standard_number:
            raise ValueError("条款编号需要同时指定标准编号")
        if self.valid_on:
            date.fromisoformat(self.valid_on)
        return self


class RecallRequest(StrictModel):
    search: LibrarySearch
    generation: str | None = Field(default=None, pattern=r"^gen_[a-f0-9]{32}$")
    compare: bool = False
    joint: bool = False
    comparison_generation: str | None = Field(default=None, pattern=r"^gen_[a-f0-9]{32}$")


class EvidenceLocationCheck(StrictModel):
    anchor: str = Field(min_length=1, max_length=300)
    page: int | None = Field(default=None, ge=1)
    quote: str | None = Field(default=None, min_length=1, max_length=2000)


class TestCase(StrictModel):
    search: LibrarySearch
    # None means unlabelled; [] is an explicitly labelled no-evidence case.
    expected: list[str] | None = Field(default=None, max_length=100)
    # Precision/error rates require an exhaustive relevance judgement, not just
    # a few known-positive anchors. Existing question sets remain positive-only.
    exhaustive: bool = False
    locations: list[EvidenceLocationCheck] = Field(default_factory=list, max_length=100)


class TestSet(StrictModel):
    name: str = Field(min_length=1, max_length=100)
    cases: list[TestCase] = Field(min_length=1, max_length=100)


class DocumentPatch(StrictModel):
    title: str = Field(min_length=1, max_length=300)
    folder: str = Field(default="", max_length=500)
    tags: list[str] = Field(default_factory=list, max_length=30)
    expected_version: int = Field(ge=0)


class DocumentDeletion(StrictModel):
    expected_version: int = Field(ge=0)


class LibraryStandardStatus(StandardStatus):
    effective_on: date | None = Field(default=None, exclude_if=lambda value: value is None)
    valid_until: date | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def dates(self):
        if self.valid_until and (not self.effective_on or self.valid_until < self.effective_on):
            raise ValueError("有效期结束日期需要生效日期，且不得早于生效日期")
        return self


class PolicyPatch(StrictModel):
    permissions: Permissions
    deleted: bool = False
    expected_version: int = Field(ge=0)
    status: LibraryStandardStatus | None = None
