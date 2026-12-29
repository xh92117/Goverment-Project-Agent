"""Project-bound Agent operations over the same NDT services as HTTP."""

import asyncio
import hashlib
import json
import logging
import time
from copy import copy
from datetime import date
from functools import lru_cache, reduce, wraps
from operator import or_
from pathlib import PureWindowsPath
from typing import Annotated, Any, Literal, get_args
from unicodedata import category
from uuid import uuid4

from fastapi import HTTPException
from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolArg, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator
from pydantic.json_schema import SkipJsonSchema
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.ndt.analysis import AnalysisAdmissionError, AnalysisCancelRequest, AnalysisService, AnalysisSubmitRequest
from app.ndt.conversation_inputs import ConversationInputs, DatasetAttachment, attached_input, validate_inputs
from app.ndt.datasets import DatasetIntegrityError
from app.ndt.delegation import DelegationExecutionError, DelegationState, InvalidToolSelection, trace_from_runtime
from app.ndt.demo_results import DemoCalculateRequest, DemoObservationInput, DemoResultService, demo_report_table_marker, render_demo_result_table
from app.ndt.document_acceptance import document_row_issue
from app.ndt.integrations import WebLookupUnavailable
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.access_sop import STANDARD_READ_OPERATIONS, STANDARD_SEARCH_AUDIT_VERSION, STANDARD_SEARCH_OPERATIONS
from app.ndt.kb.library import StandardReferenceRequiresDedicatedTool, UnretrievedReference
from app.ndt.kb.retrieval import RetrievalConfig, read_evidence, search_standards
from app.ndt.kb.applicability import StandardApplicabilityRequest
from app.ndt.kb.schemas import EvidenceRead, EvidenceRef, MaterialReference, StandardImageKey, StandardSearchPage, StandardSupplement, StandardsLookup, StandardsSearch
from app.ndt.kb.library_schemas import GeneralKnowledgeSearch, LibraryReference
from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS, LEGACY_KNOWLEDGE_OPERATIONS, ToolLibraryReference, search as search_library, standard_observations, standard_search, standard_search_candidates
from app.ndt.kb.search_results import SearchPageUnavailable
from app.ndt.kb.standard_context import project_standard_lookup_result, project_standard_search_result
from app.ndt.models import NdtActionRow, NdtAgentThreadRow
from app.ndt.plan_handoff import PlanInputReview, PlanResumeInput
from app.ndt.planning import PlanConflictError, PlanNotFoundError, PlanStore, execute_persisted_plan, plan_summary
from app.ndt.research import ResearchGoalsChanged
from app.ndt.result_refs import ResultRef
from app.ndt.repositories import NdtInvalidResultReference, NdtProjectSpecimensChanged, NdtReportValidationError
from app.ndt.report_sources import ReportAnalysisSource
from app.ndt.reports import report_delivery_summary, report_recovery, review_stored_report
from app.ndt.review_sections import section_range
from app.ndt.roles import EXPERT_DRAFT_KINDS, EXPERT_OPERATIONS, EXPERT_OPERATIONS_BY_ROLE, READ_ONLY_OPERATIONS, ExpertName, ExpertSkillUnavailable, PUBLIC_STANDARDS_LOOKUP
from app.ndt.web_access import WebSearchDisabled
from app.ndt.schemas import NdtAnalysisPublishRequest, NdtDeliverableCreateRequest, NdtDeliverablePatchRequest, project_registered_inputs
from app.ndt.services import NdtConflictError, NdtNotFoundError
from app.ndt.software import SoftwareInput, SoftwareMatchRequest, SoftwarePreflightRequest, SoftwareService
from deerflow.runtime.user_context import require_current_user
from deerflow.skills.parser import read_skill_body
from deerflow.skills.types import Skill, SkillCategory

TOOL_VERSION = "ndt-tools-v3"
PREVIEW_OPERATIONS = READ_ONLY_OPERATIONS | {"delegate", "plan"}
logger = logging.getLogger(__name__)


async def recover_running_actions(session_factory) -> int:
    """Startup-only recovery; abandoned effects must be verified before retry."""
    async with session_factory() as session:
        rows = (await session.scalars(select(NdtActionRow).where(NdtActionRow.state == "running"))).all()
        changed = 0
        for row in rows:
            result = await session.execute(update(NdtActionRow).where(
                NdtActionRow.action_id == row.action_id, NdtActionRow.state == "running",
            ).values(state="interrupted", error_code="gateway_restarted",
                     references={**row.references, "effect_status": "unknown"}))
            changed += result.rowcount or 0
        await session.commit()
        return changed


def _evidence_key(reference):
    if reference.get("schema_version") == "ndt-material-v1":
        return ":".join(reference[field] for field in ("scope", "owner", "file_path", "content_sha256"))
    if reference.get("schema_version") == "ndt-library-v2":
        parts = [reference[field] for field in ("scope", "owner", "generation", "document_id", "anchor")]
        if reference.get("context_start") is not None:
            parts.extend(str(reference[field]) for field in ("context_start", "context_end"))
        if continuation := reference.get("continuation"):
            parts.append(continuation)
        return ":".join(parts)
    return ":".join(reference[field] for field in ("scope", "generation", "clause_id"))


def _evidence_snapshot(evidence):
    status = evidence["current_status"]
    reference = evidence["reference"]
    if reference["scope"] == "public" and (
        reference.get("schema_version") == "ndt-evidence-v1" or reference.get("anchor", "").startswith("corpus:")
    ):
        # Reset cached model context when its public excerpt is no longer the allowed one.
        return {**status, "excerpt_sha256": canonical_json_hash(evidence["content"])}
    return status


class EvidenceContextInvalid(PermissionError):
    """Previously supplied evidence requires a fresh model context."""

    def __init__(self, action_ids):
        super().__init__("Historical evidence is no longer available for model use")
        self.action_ids = action_ids


class PlanDraftValidationError(ValueError):
    def __init__(self, message: str, *, code: str = "document_acceptance_failed", repairable: bool = True):
        super().__init__(message)
        self.code = code
        self.repairable = repairable


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReportSourceUnavailable(NdtConflictError):
    pass


class ReadInput(StrictInput):
    operation: Literal["project", "capabilities", "deliverables", "published_results", "software_catalog"]


class TraceInput(StrictInput):
    operation: Literal["trace"]
    limit: int = Field(default=100, ge=1, le=100)
    cursor: str | None = Field(default=None, min_length=1, max_length=64, description="Pass next_cursor to read older actions from this thread.")


class PaginatedReadInput(StrictInput):
    operation: Literal["datasets", "analyses"]
    limit: int = Field(default=100, ge=1, le=100)
    offset: int = Field(default=0, ge=0, description="Use next_offset from the previous page to continue discovery")


class SoftwareSopInput(StrictInput):
    operation: Literal["software_sop"]
    software_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,79}$")
    software_version: str = Field(min_length=1, max_length=40)
    package_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    operation_id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,79}$")


class SoftwarePreflightInput(StrictInput):
    operation: Literal["software_preflight"]
    request: SoftwarePreflightRequest


class SoftwareMatchInput(StrictInput):
    operation: Literal["software_match"]
    request: SoftwareMatchRequest


class DraftReadInput(StrictInput):
    operation: Literal["draft_read"]
    deliverable_id: str = Field(min_length=1, max_length=64)
    version_id: str | None = Field(default=None, min_length=1, max_length=64,
                                   description="Select the exact immutable version. Reuse the returned ID on every page.")
    offset: int = Field(default=0, ge=0)
    max_chars: int = Field(default=8000, ge=1, le=10000)
    expected_version: int | None = Field(default=None, ge=1, description="Check the version number, required on later pages if version_id is omitted")


class ReviewDocumentInput(StrictInput):
    deliverable_id: str = Field(min_length=1, max_length=64)
    version_id: str | None = Field(default=None, min_length=1, max_length=64)
    version: int | None = Field(default=None, ge=1, description="The version number within this deliverable, e.g. v1 as 1")
    section_heading: str | None = Field(default=None, min_length=1, max_length=120, pattern=r"\S",
        description="The dispatch server sets this only for a user-requested exact section heading.")

    @model_validator(mode="after")
    def require_one_version_selector(self):
        if (self.version_id is None) == (self.version is None):
            raise ValueError("Provide exactly one of version_id and version")
        return self


ReviewDocuments = Annotated[list[ReviewDocumentInput], Field(max_length=24)]


class DraftCreateInput(StrictInput):
    operation: Literal["draft_create"]
    draft: NdtDeliverableCreateRequest
    idempotency_key: str = Field(min_length=1, max_length=255)


class DraftUpdateInput(StrictInput):
    operation: Literal["draft_update"]
    deliverable_id: str = Field(min_length=1, max_length=64)
    draft: NdtDeliverablePatchRequest
    idempotency_key: str = Field(min_length=1, max_length=255)


class MaterialsSearchInput(StrictInput):
    operation: Literal["materials_search"]
    query: str = Field(min_length=1, max_length=2000)
    limit: int = Field(default=10, ge=1, le=20)


class MaterialsReadInput(StrictInput):
    operation: Literal["materials_read"]
    file_path: str = Field(min_length=1, max_length=2048)
    scope: Literal["private", "public"]
    offset: int = Field(default=0, ge=0)
    max_chars: int = Field(default=8000, ge=1, le=10000)
    expected_hash: str | None = Field(default=None, min_length=64, max_length=64, description="Use the first page's content_hash for subsequent pages")


class DatasetInput(StrictInput):
    operation: Literal["dataset", "wait_parameters"]
    dataset_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)


class DemoCalculateInput(StrictInput):
    operation: Literal["demo_calculate"]
    request: DemoCalculateRequest


class DemoInputCheck(StrictInput):
    operation: Literal["demo_input_check"]
    request: DemoObservationInput


class DemoResultListInput(StrictInput):
    operation: Literal["demo_result_list"]
    limit: int = Field(default=10, ge=1, le=20)
    offset: int = Field(default=0, ge=0)


class DemoResultReadInput(StrictInput):
    operation: Literal["demo_result_read"]
    demo_result_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    limit: int = Field(default=30, ge=1, le=50)
    offset: int = Field(default=0, ge=0)


class StatusInput(StrictInput):
    operation: Literal["status", "result"]
    analysis_id: str = Field(min_length=1, max_length=64)
    wait_seconds: int = Field(default=0, ge=0, le=60, description="For result only: wait up to this many seconds for an accepted analysis result")

    @model_validator(mode="after")
    def validate_wait(self):
        if self.operation != "result" and self.wait_seconds:
            raise ValueError("wait_seconds is only valid for result")
        return self


class AnalysisControlInput(StrictInput):
    operation: Literal["analysis_cancel", "analysis_retry"]
    analysis_id: str = Field(min_length=1, max_length=64)
    expected_revision: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=255)


class AnalysisDeleteInput(StrictInput):
    operation: Literal["analysis_delete"]
    analysis_id: str = Field(min_length=1, max_length=64)
    expected_revision: int = Field(ge=1)


class AnalysisPublishInput(StrictInput):
    operation: Literal["result_publish"]
    analysis_id: str = Field(min_length=1, max_length=64)
    target_project_id: str = Field(min_length=1, max_length=255)
    title: str | None = Field(default=None, min_length=1, max_length=255)
    idempotency_key: str = Field(min_length=1, max_length=255)


class SearchInput(StrictInput):
    operation: Literal["search"]
    search: StandardsSearch


class PublicStandardsQuery(StrictInput):
    query: str = Field(default="", max_length=2000)
    standard_number: str | None = Field(default=None, min_length=1, max_length=120)
    edition: str | None = Field(default=None, min_length=1, max_length=120)
    clause_number: str | None = Field(default=None, min_length=1, max_length=120)
    statuses: list[Literal["unknown", "current", "superseded", "withdrawn"]] | None = Field(
        default=None, min_length=1, max_length=4,
        description="Omit unless the user requests a specific validity status. General lookups include current and unverified standards.",
    )
    valid_on: date | None = Field(default=None, strict=False)
    limit: int = Field(default=5, ge=1, le=5)


class PublicStandardsLookupInput(StrictInput):
    operation: Literal["lookup_public_standards"]
    searches: list[PublicStandardsQuery] = Field(min_length=1, max_length=4,
        description="One search per requested topic. The service searches only active public standards and returns authorized clause evidence.")


class EvidenceInput(StrictInput):
    operation: Literal["evidence"]
    reference: EvidenceRef | LibraryReference


class LibrarySearchInput(StrictInput):
    operation: Literal["search_public_knowledge", "search_private_knowledge"]
    search: GeneralKnowledgeSearch


class LibraryReadInput(StrictInput):
    operation: Literal["read_public_evidence", "read_private_evidence"]
    reference: EvidenceRef | LibraryReference | MaterialReference


class StandardSearchInput(StrictInput):
    operation: Literal["search_public_standards", "search_private_standards"]
    search: StandardsLookup | StandardSearchPage


class StandardReadInput(StrictInput):
    operation: Literal["read_public_standard", "read_private_standard"]
    reference: EvidenceRef | LibraryReference
    include: list[StandardSupplement] | None = Field(default=None, max_length=5, exclude_if=lambda value: value is None)
    image_key: StandardImageKey | None = Field(default=None, exclude_if=lambda value: value is None)
    applicability: StandardApplicabilityRequest | None = Field(default=None, exclude_if=lambda value: value is None)


class ResumeInput(StrictInput):
    operation: Literal["resume"]
    action_id: str = Field(min_length=1, max_length=64)


UserGoalIds = Annotated[list[Annotated[str, Field(pattern=r"^g[1-9]\d{0,2}$")]],
                        Field(max_length=32, description="IDs from the current lead user_goals list covered by this assignment.")]


class PlanDocumentAcceptance(StrictInput):
    kind: Literal["plan", "report"]
    intent: Literal["preview", "create", "update"]
    required_rows: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(default_factory=list, max_length=200)
    registered_specimen_scope: bool = Field(default=False, exclude_if=lambda value: not value)


class PlanNode(StrictInput):
    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    worker: ExpertName | Literal["temporary"]
    user_goal_ids: UserGoalIds = Field(default_factory=list, exclude_if=lambda ids: not ids)
    task: str = Field(min_length=1, max_length=7000, description="Only work required by the user's original request and necessary verification; exclude optional extensions.")
    worker_step_offset: SkipJsonSchema[int | None] = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    depends_on: list[str] = Field(default_factory=list, max_length=11)
    required_dependency_reads: list[str] = Field(default_factory=list, max_length=11, exclude_if=lambda values: not values,
        description="Direct dependency node IDs whose full reviewed answers must be read before this node uses business tools. Each listed upstream node must set review_answer=true.")
    document_acceptance: PlanDocumentAcceptance | None = Field(
        default=None, exclude_if=lambda value: value is None, description="Assigned by the server from the user's document goal.")
    report_source: SkipJsonSchema[ReportAnalysisSource | None] = Field(default=None, exclude_if=lambda value: value is None)
    dataset_source: SkipJsonSchema[DatasetAttachment | None] = Field(default=None, exclude_if=lambda value: value is None)
    require_standard_evidence: SkipJsonSchema[bool] = Field(default=False, exclude_if=lambda value: not value)
    source_plan_version_id: SkipJsonSchema[str | None] = Field(default=None, exclude_if=lambda value: value is None)
    review_documents: ReviewDocuments = Field(default_factory=list, exclude_if=lambda documents: not documents,
        description="For quality review of specific existing drafts, bind each deliverable_id and its version_id or version number before delegation.")
    acceptance: Literal["delivery", "tool_executed", "ndt_action_verified", "analysis_succeeded"] = Field(
        default="delivery",
        description="delivery and tool_executed require lead review. ndt_action_verified and analysis_succeeded pass verified operation references to dependencies. A worker's interpretation can only be forwarded after explicit lead review.",
    )
    review_answer: bool = Field(default=False, exclude_if=lambda value: not value,
        description="Require the lead to review this worker's answer before releasing dependent nodes, even when all required operations were verified. Set this when a dependent needs the interpretation as well as operation references.")
    required_tools: list[str] = Field(default_factory=list, max_length=8, description="Every assigned external tool that must return a successful result")
    required_operations: list[str] = Field(
        default_factory=list,
        max_length=8,
        description="Every audited NDT operation that must succeed; valid values: " + ", ".join(sorted(EXPERT_OPERATIONS - {"wait_parameters"})),
    )
    max_attempts: int = Field(default=2, ge=1, le=3)
    role: str | None = Field(default=None, min_length=1, max_length=200)
    tools: list[str] = Field(default_factory=list, max_length=16)
    allow_web: bool = False
    web_research_depth: Literal["focused", "standard", "broad"] | None = None
    research_goals: list[Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")]] = Field(default_factory=list, max_length=8, description="Required questions from the user's original request only; include its full explicit scope, never optional extensions.")

    @model_validator(mode="after")
    def validate_worker(self):
        if (len(self.required_dependency_reads) != len(set(self.required_dependency_reads))
                or set(self.required_dependency_reads) - set(self.depends_on)):
            raise ValueError("Required dependency reads must be unique direct dependencies")
        if self.require_standard_evidence and self.worker != "ndt-standards-expert":
            raise ValueError("Standard evidence must come from the assigned standards expert")
        if (self.dataset_source is not None or self.source_plan_version_id is not None) and "submit" not in self.required_operations:
            raise ValueError("Bound inspection inputs require a submission node")
        if self.report_source is not None:
            expected = {"ndt-data-analyst": ["result_publish"], "ndt-report-writer": ["published_results"]}.get(self.worker)
            if self.worker == "ndt-report-writer" and self.document_acceptance and self.document_acceptance.intent in {"create", "update"}:
                expected = ["published_results", "draft_create" if self.document_acceptance.intent == "create" else "draft_update"]
            if self.acceptance != "ndt_action_verified" or self.required_operations != expected:
                raise ValueError("A report source requires its assigned publication or read operation")
            if self.allow_web or self.web_research_depth is not None or self.research_goals:
                raise ValueError("A report source assignment cannot perform web research")
        if self.review_documents and self.worker != "ndt-quality-reviewer":
            raise ValueError("Only the quality reviewer accepts review documents")
        if self.worker == "temporary":
            if not self.role:
                raise ValueError("A temporary plan node requires role")
            if self.allow_web or self.web_research_depth is not None:
                raise ValueError("Temporary plan nodes receive web capability through tools, not allow_web or web_research_depth")
        elif self.role is not None or self.tools:
            raise ValueError("Fixed expert plan nodes do not accept role or tools")
        if len(self.required_tools) != len(set(self.required_tools)) or len(self.required_operations) != len(set(self.required_operations)):
            raise ValueError("Plan acceptance requirements must be unique")
        if self.acceptance == "delivery" and self.worker == "temporary" and self.tools:
            raise ValueError("Temporary delivery nodes must be text-only; use a tool acceptance mode")
        if self.acceptance == "tool_executed":
            if not self.required_tools:
                raise ValueError("tool_executed requires required_tools")
            if "ndt_action" in self.tools:
                raise ValueError("tool_executed cannot mix ndt_action; split the work into plan nodes")
            if self.worker != "temporary" or set(self.required_tools) - set(self.tools):
                raise ValueError("required_tools must be assigned to the temporary worker")
        elif self.required_tools:
            raise ValueError("required_tools is only valid for tool_executed")
        if self.acceptance == "analysis_succeeded":
            if self.worker != "ndt-data-analyst" or self.required_operations != ["result"]:
                raise ValueError("analysis_succeeded requires ndt-data-analyst and required_operations=['result']")
        elif self.acceptance == "ndt_action_verified":
            if not self.required_operations or set(self.required_operations) - (EXPERT_OPERATIONS - {"wait_parameters"}):
                raise ValueError("ndt_action_verified requires valid required_operations")
            if self.worker == "temporary" and "ndt_action" not in self.tools:
                raise ValueError("Temporary ndt_action_verified nodes require the ndt_action tool")
            if self.worker == "temporary" and set(self.tools) - {"ndt_action"}:
                raise ValueError("ndt_action_verified cannot mix external tools; split the work into plan nodes")
            if self.worker in {"temporary", "ndt-quality-reviewer"} and set(self.required_operations) - READ_ONLY_OPERATIONS:
                raise ValueError("This worker cannot satisfy mutating required_operations")
            if self.worker != "temporary" and set(self.required_operations) - EXPERT_OPERATIONS_BY_ROLE[self.worker]:
                raise ValueError("This expert cannot satisfy the required operations")
        elif self.required_operations:
            raise ValueError("required_operations is only valid for ndt_action_verified or analysis_succeeded")
        return self


class PlanReview(StrictInput):
    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    answer_sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    note: str = Field(min_length=10, max_length=1000, pattern=r"\S")


class PlanAdoption(StrictInput):
    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    source_call_id: str = Field(min_length=1, max_length=255, pattern=r"\S")
    result_ref: ResultRef
    review_note: str = Field(min_length=10, max_length=1000, pattern=r"\S")


class PlanInput(StrictInput):
    operation: Literal["plan"]
    steps: list[Literal["standards", "policy", "plan", "analysis", "report", "quality_review", "temporary"]] = Field(default_factory=list, max_length=7)
    nodes: list[PlanNode] = Field(default_factory=list, max_length=12)
    adopt_completed: list[PlanAdoption] = Field(default_factory=list, max_length=12,
        description="For a new explicit plan only: adopt an already completed delegation after reading its entire signed ResultRef and reviewing it against this node. Supply the original ndt_action tool_call_id and a substantive review note; never copy result text or invent completion.")
    list_saved: bool = False
    list_limit: int = Field(default=20, ge=1, le=50)
    list_offset: int = Field(default=0, ge=0)
    include_completed: bool = False
    inspect_plan_id: str | None = Field(default=None, min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    inspect_node_id: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    inspect_offset: int = Field(default=0, ge=0)
    inspect_max_chars: int = Field(default=4000, ge=1, le=4000)
    inspect_answer_sha256: str | None = Field(default=None, min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    resume_plan_id: str | None = Field(default=None, min_length=32, max_length=32, pattern=r"^[0-9a-f]{32}$")
    expected_revision: int | None = Field(default=None, ge=1)
    retry_nodes: list[Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")]] | None = Field(
        default=None, min_length=1, max_length=12
    )
    reviewed_nodes: list[PlanReview] = Field(default_factory=list, max_length=12)
    reviewed_inputs: list[PlanInputReview] = Field(default_factory=list, max_length=16,
        description="Review saved missing-input gap_ids before asking the user. Correct recipients by their actual need, not matching field names. This review only updates the paused plan.")
    resume_instruction: str | None = Field(default=None, min_length=1, max_length=2000,
        description="Legacy lead strategy note for a selected retry. Use resume_inputs for authenticated user replies.")
    resume_inputs: list[PlanResumeInput] = Field(default_factory=list, max_length=16,
        description="Exact answers to authenticated plan clarification questions. Match node_id and field to the blocked node. Use the user's verbatim reply as value.")

    @model_validator(mode="after")
    def validate_plan(self):
        if sum((bool(self.steps), bool(self.nodes), self.list_saved, self.inspect_plan_id is not None, self.resume_plan_id is not None)) != 1:
            raise ValueError("Provide legacy steps, executable nodes, list_saved, inspect_plan_id, or resume_plan_id")
        if self.adopt_completed:
            if not self.nodes:
                raise ValueError("Completed-result adoption requires new explicit plan nodes")
            for values in ([item.node_id for item in self.adopt_completed],
                           [item.source_call_id for item in self.adopt_completed],
                           [item.result_ref.ref_id for item in self.adopt_completed]):
                if len(values) != len(set(values)):
                    raise ValueError("Adopted nodes and their source calls/results must be unique")
            adopted = {item.node_id for item in self.adopt_completed}
            if adopted - {node.node_id for node in self.nodes}:
                raise ValueError("Adoption references an unknown plan node")
            if any(set(node.depends_on) - adopted for node in self.nodes if node.node_id in adopted):
                raise ValueError("An adopted result cannot depend on an unfinished plan node")
        if self.inspect_node_id is not None and self.inspect_plan_id is None:
            raise ValueError("inspect_node_id requires inspect_plan_id")
        if self.inspect_node_id is None and (self.inspect_offset or self.inspect_max_chars != 4000 or self.inspect_answer_sha256 is not None):
            raise ValueError("Delivery page options require inspect_node_id")
        if self.inspect_offset and (self.inspect_answer_sha256 is None or self.expected_revision is None):
            raise ValueError("Continuation pages require inspect_answer_sha256 and expected_revision")
        if not self.list_saved and (self.list_limit != 20 or self.list_offset != 0 or self.include_completed):
            raise ValueError("Plan list options require list_saved")
        if self.resume_plan_id is not None:
            if self.expected_revision is None:
                raise ValueError("Plan resume requires expected_revision")
            if self.retry_nodes is not None and len(self.retry_nodes) != len(set(self.retry_nodes)):
                raise ValueError("Plan retry_nodes must be unique")
            if len(self.reviewed_nodes) != len({review.node_id for review in self.reviewed_nodes}):
                raise ValueError("Plan reviewed_nodes must be unique")
            if self.reviewed_inputs:
                if self.reviewed_nodes or self.resume_inputs or self.resume_instruction or self.retry_nodes is not None:
                    raise ValueError("Review missing inputs separately from execution or user replies")
                gaps = [gap for review in self.reviewed_inputs for gap in review.gap_ids]
                if len(gaps) != len(set(gaps)):
                    raise ValueError("A missing input may appear in only one review")
            if self.resume_inputs and self.resume_instruction is not None:
                raise ValueError("Use resume_inputs without a legacy resume_instruction")
            if len(self.resume_inputs) != len({(item.node_id, item.field) for item in self.resume_inputs}):
                raise ValueError("Plan resume inputs must be unique per node and field")
            return self
        if ((self.expected_revision is not None and self.inspect_plan_id is None) or self.retry_nodes is not None
                or self.reviewed_nodes or self.reviewed_inputs or self.resume_instruction is not None or self.resume_inputs):
            raise ValueError("Plan resume fields require resume_plan_id")
        if not self.nodes:
            return self
        node_ids = [node.node_id for node in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("Plan node IDs must be unique")
        known = set(node_ids)
        by_id = {node.node_id: node for node in self.nodes}
        dependencies = {}
        for node in self.nodes:
            if node.node_id in node.depends_on or len(node.depends_on) != len(set(node.depends_on)):
                raise ValueError("Plan dependencies must be unique and cannot reference the same node")
            if set(node.depends_on) - known:
                raise ValueError("Plan dependency references an unknown node")
            if any(not by_id[dependency].review_answer for dependency in node.required_dependency_reads):
                raise ValueError("Required dependency reads need review_answer on the upstream node")
            dependencies[node.node_id] = set(node.depends_on)
        remaining = dict(dependencies)
        while remaining:
            ready = {node_id for node_id, needs in remaining.items() if not needs}
            if not ready:
                raise ValueError("Plan dependencies must form an acyclic graph")
            remaining = {node_id: needs - ready for node_id, needs in remaining.items() if node_id not in ready}
        return self


class SubmitInput(StrictInput):
    operation: Literal["submit"]
    request: AnalysisSubmitRequest
    idempotency_key: str = Field(min_length=1, max_length=255)


class ResearchDelegateInput(StrictInput):
    user_goal_ids: UserGoalIds = Field(default_factory=list, exclude_if=lambda ids: not ids)
    output_refs: list[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(default_factory=list, max_length=16,
        exclude_if=lambda refs: not refs, description="Exact conversation_outputs.output_ref values from completed delegation receipts needed by this worker. Never supply a path or another worker's conversation.")
    research_id: str | None = Field(default=None, min_length=1, max_length=64, description="Continue a web research task returned in this same run; preserves evidence and cumulative budget")
    research_goals: list[Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")]] = Field(
        default_factory=list, max_length=8,
        description="Only questions required to answer the user's original request, including necessary verification. Preserve explicitly requested comprehensive scope, but never add optional background or advice. On continuation omit this field to preserve the original goals; put the next strategy in task.",
    )


class DelegateInput(ResearchDelegateInput):
    operation: Literal["delegate"]
    expert: ExpertName
    document_acceptance: PlanDocumentAcceptance | None = Field(
        default=None, exclude_if=lambda value: value is None, description="Assigned by the server from the user's document goal.")
    review_documents: ReviewDocuments = Field(default_factory=list, exclude_if=lambda documents: not documents,
        description="For quality review of specified draft revisions, provide each deliverable_id and exact version_id or version number. Compare revisions of one draft using the same deliverable_id.")
    review_target_ids: list[Annotated[str, Field(min_length=1, max_length=250, pattern=r"\S")]] = Field(
        default_factory=list, max_length=64, exclude_if=lambda ids: not ids,
        description="向质量专家复核指定对象时填写上游 expert_handoff.targets 中的不可变 target_id。计划依赖会自动绑定上游对象。")
    task: str = Field(min_length=1, max_length=12000, description="Original requested work, necessary context and verification; do not add unsolicited deliverables or research topics.")
    write_operations: list[str] = Field(default_factory=list, max_length=12, exclude_if=lambda ops: not ops,
        description="Defaults to read-only. List only the exact project writes needed for the user's assigned goal, subject to execution approval.")
    allow_web: bool = Field(default=False, description="Optional explicit web-research batch. When the run switch is on, every expert already has on-demand public web tools even with false. This cannot override a disabled run switch. Standards experts must first complete the local evidence review.")
    local_check_action_id: str | None = Field(default=None, min_length=1, max_length=64, description="Optional completed local standards review action; when omitted or unusable, the service runs the local review before web lookup")
    web_research_depth: Literal["focused", "standard", "broad"] | None = Field(
        default=None,
        description=(
            "For authorized fixed-expert web work, choose an initial batch size, renewable within the run budget: "
            "focused for an exact known source, standard for normal discovery, broad for cross-category research. "
            "Omitted web work defaults to standard."
        ),
    )

    @model_validator(mode="after")
    def validate_writes(self):
        if self.document_acceptance is not None and EXPERT_DRAFT_KINDS.get(self.expert) != self.document_acceptance.kind:
            raise ValueError("The document acceptance kind is outside this expert's capabilities")
        if (self.review_target_ids or self.review_documents) and self.expert != "ndt-quality-reviewer":
            raise ValueError("Only the quality reviewer accepts review targets")
        if set(self.write_operations) - (EXPERT_OPERATIONS_BY_ROLE[self.expert] - READ_ONLY_OPERATIONS):
            raise ValueError("Requested write outside this expert's assignment capabilities")
        return self


class TemporaryDelegateInput(ResearchDelegateInput):
    operation: Literal["delegate_temporary"]
    role: str = Field(min_length=1, max_length=200, description="Role derived from this user's task, not a fixed expert name")
    task: str = Field(min_length=1, max_length=12000, description=(
        "Original goal, necessary inputs, minimum sufficient deliverable and stopping condition decided by the lead; "
        "expand only for required dependencies or material risks, never optional extensions or the whole conversation"
    ))
    tools: list[str] = Field(
        default_factory=list, max_length=16,
        description="Additional required tools from the current temporary-worker catalog. When the run web switch is on, public web tools are supplied by default. With the switch off, empty is text-only. With research_id it reuses that task's scoped tools.",
    )


ACTION_TYPES = (
    LibrarySearchInput,
    LibraryReadInput,
    StandardSearchInput,
    StandardReadInput,
    ReadInput,
    TraceInput,
    PaginatedReadInput,
    SoftwareSopInput,
    SoftwarePreflightInput,
    SoftwareMatchInput,
    DatasetInput,
    DemoCalculateInput,
    DemoInputCheck,
    DemoResultListInput,
    DemoResultReadInput,
    StatusInput,
    AnalysisControlInput,
    AnalysisDeleteInput,
    AnalysisPublishInput,
    SearchInput,
    PublicStandardsLookupInput,
    EvidenceInput,
    ResumeInput,
    PlanInput,
    SubmitInput,
    DelegateInput,
    TemporaryDelegateInput,
    DraftReadInput,
    DraftCreateInput,
    DraftUpdateInput,
    MaterialsSearchInput,
    MaterialsReadInput,
)


class ActionInput(StrictInput):
    action: Annotated[
        reduce(or_, ACTION_TYPES),
        Field(discriminator="operation"),
    ]


class ActionToolInput(ActionInput):
    # The strict public action schema stays unchanged; only ToolNode injects this.
    runtime: Annotated[Any, InjectedToolArg] = None


@lru_cache(maxsize=32)
def action_tool_schema(allowed_operations, temporary_tool_names=None, legacy_compatibility=False, draft_kind=None):
    """Expose only executable operations; dispatch also checks the permission."""
    models = []
    for model in ACTION_TYPES:
        operations = set(get_args(model.model_fields["operation"].annotation))
        operations -= KNOWLEDGE_OPERATIONS
        if not legacy_compatibility:
            operations -= LEGACY_KNOWLEDGE_OPERATIONS
        if allowed_operations is not None:
            operations &= allowed_operations
        if operations:
            fields = {"operation": (Literal[tuple(sorted(operations))], ...)}
            if draft_kind is not None and model is DraftCreateInput:
                draft = create_model("ScopedDraftCreate", __base__=NdtDeliverableCreateRequest, kind=(Literal[draft_kind], ...))
                fields["draft"] = (draft, ...)
            if temporary_tool_names is not None:
                tool_field = copy(TemporaryDelegateInput.model_fields["tools"])
                tool_type = list[Literal[temporary_tool_names]] if temporary_tool_names else list[str]
                if not temporary_tool_names:
                    tool_field = Field(default_factory=list, max_length=0)
                if model is TemporaryDelegateInput:
                    fields["tools"] = (tool_type, tool_field)
                elif model is PlanInput:
                    node = create_model("ScopedPlanNode", __base__=PlanNode, tools=(tool_type, tool_field))
                    fields["nodes"] = (list[node], copy(PlanInput.model_fields["nodes"]))
            models.append(create_model(f"Scoped{model.__name__}", __base__=model, **fields))
    if not models:
        raise ValueError("No NDT operations available")
    return create_model("ScopedActionToolInput", __base__=StrictInput, action=(Annotated[reduce(or_, models), Field(discriminator="operation")], ...), runtime=(Annotated[Any, InjectedToolArg], None))


def action_tool_description(allowed_operations, legacy_compatibility=False):
    operations = allowed_operations if allowed_operations is not None else {op for model in ACTION_TYPES for op in get_args(model.model_fields["operation"].annotation)}
    has_knowledge = bool(operations & (KNOWLEDGE_OPERATIONS | LEGACY_KNOWLEDGE_OPERATIONS))
    operations = operations - KNOWLEDGE_OPERATIONS
    if not legacy_compatibility:
        operations = operations - LEGACY_KNOWLEDGE_OPERATIONS
    parts = ["Authorized NDT operations: " + ", ".join(sorted(operations)) + "."]
    if PUBLIC_STANDARDS_LOOKUP in operations:
        parts.append("For public standards lookup only, call lookup_public_standards once with one short search per topic. "
                     "It returns bounded candidate previews, clause locations and current status from the public library. "
                     "Narrow a search by standard number, edition or clause when more candidates are needed.")
    if "delegate" in operations:
        parts.append(
            "Delegate domain work to a fixed expert with expert and task; send only necessary context and resource IDs. "
            "Direct experts are read-only by default. Declare write_operations only for the exact writes required by the user. "
            "Use server execution_authorizations and permission_denials to report approvals and refusals; user_approved means the operation required and received user confirmation, never engineering approval. "
            "For standards, first review the local evidence result and retain its action_id. "
            "The run web switch authorizes public web tools for every expert by default; allow_web is optional for an explicit research batch. "
            "For standards, reuse local_check_action_id when available; otherwise the service first runs the required local standards review automatically. "
            "For authorized web work, web_research_depth chooses the initial batch size, not the total research allowance. "
            "A completed worker does not prove that standards were found."
        )
    if "delegate_temporary" in operations:
        parts.append(
            "For work outside the fixed experts, derive role, task and minimal tools from the user's needs and current worker catalog. "
            "The lead chooses depth from required outcomes, dependencies and material risks. Include the minimum sufficient answer and stopping condition in task; simple requests normally need one bounded delegation, not a multi-node plan. "
            "Identical assignments can share in-flight work. Current-state observations are read again on a new call; previously committed effects retain their replay identity."
        )
    if operations & {"delegate", "delegate_temporary"}:
        parts.append(
            "Inspect delegation_receipt: execution_status only describes the executor, actions are server-recorded NDT tool outcomes, "
            "and verification.business_complete is deliberately unset. Validate unverified text or required lead review before dependent writes. "
            "For web research, define research_goals only from the user's required questions and necessary verification; never turn optional background or advice into goals or gaps. Inspect the returned research evidence, gaps and next_strategy. "
            "Continue valuable unfinished work using the same research_id and permissions. All batches share the request budget. "
            "ready_for_review requires checking citation meaning; partial is not completion. "
            "Stop when the original request is answered with sufficient verified evidence; extra work may only be offered in one optional question at the end, never executed first. "
            "Tool failure does not make the request complex. Continue only for a gap or conflict affecting the basic answer and a feasible new strategy; otherwise deliver verified results and the actual blocker. "
            "Complete the full scope when the user explicitly requests comprehensive research. Do not abandon required gaps solely because one batch was unproductive."
        )
    if "plan" in operations:
        parts.append(
            "Use plan(list_saved=true) to find unfinished plans in the current project or standalone conversation. "
            "Use plan(inspect_plan_id=...) for status and nodes; inspect_node_id reads an immutable delivery page of at most 4000 characters. "
            "Read through delivery_page.next_offset=null before review; each continuation requires inspect_offset, inspect_answer_sha256 and the latest expected_revision. "
            "For a multi-step request, submit executable nodes instead of legacy steps. Give every node a stable node_id, explicit dependencies, one worker, a bounded task and the weakest safe acceptance rule. "
            "Independent ready nodes run concurrently; longer dependency chains start first. The service passes bounded accepted upstream output to dependants, "
            "retries failed verification up to max_attempts, and blocks dependants after failure or required lead review. "
            "Use delivery for text work or a fixed expert's public web research. Review the research evidence with research_review before accepting that node. "
            "Use tool_executed with exact required_tools for a temporary worker's external calls. Both modes stop for lead review before downstream use. "
            "ndt_action_verified with exact required_operations for project reads or writes, and analysis_succeeded with required_operations=['result'] for a completed accepted analysis result. "
            "Use review_answer=true when downstream work needs the worker's interpretation. Otherwise these nodes pass only verified operation references. "
            "A successful submit only queues an analysis; place an analysis_succeeded node before any node that needs its result, and call result(wait_seconds=60) to wait briefly for completion. "
            "For explicitly requested synthetic observation calculations, assign demo_calculate to ndt-data-analyst and verify it with ndt_action_verified. Pass its verified demo_result_id to ndt-report-writer. "
            "Split work into dependent nodes instead of mixing acceptance modes in one node. "
            "Keep text handoffs concise; long business outputs should be saved by the responsible expert and passed downstream through audited output references. "
            "Web research can continue under the same research_id within max_attempts, but evidence review remains a lead-agent gate. Legacy steps only records a plan and does not execute it. "
            "When a saved plan is not completed, resume it with resume_plan_id and its latest expected_revision. "
            "For a plan node waiting for a user input, ask its recorded question. Resume with retry_nodes and resume_inputs containing that node ID, its requested field, and the actual reply. "
            "After inspecting a review_required node, pass reviewed_nodes with its node_id, exact answer_sha256 and a concrete review note, "
            "or use retry_nodes to rerun it. "
            "Completed nodes are immutable and reused, while unfinished downstream nodes are released after their selected dependency succeeds."
        )
    if has_knowledge:
        parts.append("Use the separately registered public/private standards tools for normative clauses and the general knowledge tools for templates and other materials. Read cited evidence before claiming requirements.")
    if operations & {"datasets", "analyses"}:
        parts.append(
            "datasets/analyses return items, offset, limit and next_offset. Follow next_offset until null before claiming a complete list or that a record is absent; stop earlier when the requested record is found. "
            "These are live lists: restart at offset 0 if records are added or deleted during discovery."
        )
    if "demo_calculate" in operations:
        parts.append(
            "For a user-requested synthetic pile observation calculation, use demo_calculate with input_format='pile-round-trip-csv-v1', "
            "the dataset ID, pinned version and raw SHA-256 from the selected CSV. The table declares synthetic provenance and stores wave_speed_m_s and round_trip_ms. "
            "Use the accepted source plan version when assigned. Read the saved demo result to give per-row values. This operation never invokes an SDK."
        )
    if "demo_input_check" in operations:
        parts.append(
            "Use demo_input_check with the attached dataset ID, version and raw SHA-256 to distinguish registered synthetic observation CSVs from waveforms before asking for calculation approval. "
            "If exactly one selected dataset passes, use that input. If several pass and the user has not selected one, ask which to use. "
            "A successful check only confirms input format and rows; use demo_calculate to persist and hand off the result."
        )
    if "demo_result_read" in operations:
        parts.append(
            "Use demo_result_read for a selected immutable teaching result, following next_offset through the last row. "
            "Use demo_result_list to find candidates scoped to this project. If multiple match and there is no explicit choice, ask which version to use. "
            "For a report preview, put report_table_marker on an isolated line to insert the verified table. If directly saving a teaching draft, use the canonical report_results_markdown and demo_result_ids. "
            "Label these values as demonstration data."
        )
    if "draft_read" in operations:
        parts.append("For draft_read of a specified version, send the deliverable_id and immutable version_id. "
                     "Follow next_offset until null before a complete review; keep version_id from the first page throughout. "
                     "Read library evidence with the separate fixed-scope tools; ordinary material is not normative evidence.")
    if "draft_create" in operations:
        parts.append("draft_create saves supplied text; draft_update requires the current expected_version. Report actual IDs and versions only after success. published_result_ids accepts only published_results.published_result_id, never result_id or analysis_id; report missing publication instead of substituting an ID.")
    if "wait_parameters" in operations:
        parts.append("Persist wait_parameters before returning blocking questions to the orchestrator; resume revalidates the recorded input version.")
    if "software_catalog" in operations:
        parts.append(
            "Use software_catalog for capability questions. For requested analyses use software_match with the user's goal, "
            "explicit selection and pinned data when known. Resolve ambiguity and missing input before reading the selected version with software_sop. "
            "IAE uses the Windows or Linux SDK installed in the task environment. Report platform, library and license blockers from preflight. "
            "Leave IAE parameters empty for SDK defaults. If the user specifies a method or parameter, use the selected operation's exact names, "
            "choices, units and user source. Send the same overrides to preflight and submit. Only submit requested analyses after successful preflight. "
            "Reuse the same idempotency key after an uncertain response and use status/result for existing task IDs."
        )
    if "result_publish" in operations:
        parts.append("Use result_publish only after the user confirms publishing an accepted SDK result to a target project; reports import only published_results.")
    parts.append("No raw waveforms, arbitrary host paths, metrics editing or approval.")
    return " ".join(parts)


def dataset_summary(value):
    # Exclude raw/OAC content, file names and arbitrary user annotations from model input.
    summary = value.model_dump(mode="json", include={"dataset_id", "version", "raw_sha256", "source_format", "validation_status", "analysis_ready", "waveform", "errors", "parameters"})
    # Keep stored legacy codes compatible while giving workers actionable causes.
    summary["errors"] = ["format_and_parameter_mapping_required" if error == "U03_format_and_parameter_mapping_required" else error for error in summary["errors"]]
    if value.companion:
        summary.update(has_companion=True, input_manifest_sha256=value.input_manifest_sha256, software_metadata=value.software_metadata)
    return summary


def draft_page(row, *, offset=0, max_chars=8000):
    data = row.model_dump(mode="json")
    content = data["content"]
    end = min(offset + max_chars, len(content))
    return {**data, "content": content[offset:end], "offset": offset, "total_chars": len(content), "next_offset": end if end < len(content) else None}


async def linked_draft_page(projects, row, *, version=None, offset=0, max_chars=8000):
    if version is None:
        version = await projects.get_current_deliverable_version(row.deliverable_id)
        if (version.version, version.content_hash) != (row.version, row.content_hash):
            raise NdtConflictError("Current draft version is unavailable")
    displayed = row.model_copy(update={"content": version.content, "content_hash": version.content_hash, "version": version.version})
    return {
        **draft_page(displayed, offset=offset, max_chars=max_chars),
        "version_id": version.version_id,
        "analysis_result_ids": version.analysis_result_ids,
        "published_result_ids": version.published_result_ids,
        "demo_result_ids": version.demo_result_ids,
        "based_on_version_id": version.based_on_version_id,
        "source_plan_version_id": version.source_plan_version_id,
        "evidence_ref_ids": version.evidence_ref_ids,
        "project_facts_snapshot": version.project_facts_snapshot,
        "analysis_lineage": version.analysis_lineage,
        "published_result_lineage": version.published_result_lineage,
        "revalidation_reasons": version.revalidation_reasons,
        **({"report_review": review_stored_report(version)} if row.kind == "report" else {}),
    }


def _on_project_loop(method):
    """Keep shared async database services on their creating Gateway loop."""
    @wraps(method)
    async def invoke(self, *args, **kwargs):
        loop = self._project_loop
        if loop is None or asyncio.get_running_loop() is loop:
            return await method(self, *args, **kwargs)
        future = asyncio.run_coroutine_threadsafe(method(self, *args, **kwargs), loop)
        return await asyncio.wrap_future(future)
    return invoke


class NdtTools:
    def __init__(self, datasets, session_factory, *, thread_id: str, project_id: str,
                 conversation_inputs: ConversationInputs | None = None, expert_role: ExpertName | None = None,
                 preview_only: bool = False, assigned_operations=None,
                 assigned_document_acceptance: PlanDocumentAcceptance | None = None,
                 assigned_report_source: ReportAnalysisSource | None = None):
        try:
            self._project_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._project_loop = None  # Synchronous legacy callers do not share a live loop.
        self.datasets = datasets
        self.sf = session_factory
        self.owner = datasets.owner
        self.thread_id = thread_id
        self.project_id = project_id
        if not isinstance(preview_only, bool):
            raise ValueError("preview_only must be a boolean")
        self.preview_only = preview_only
        if expert_role is not None and expert_role not in EXPERT_OPERATIONS_BY_ROLE:
            raise ValueError("Unknown NDT expert role")
        self.expert_role = expert_role
        self.assigned_document_acceptance = assigned_document_acceptance
        self.assigned_report_source = assigned_report_source
        self.template_references: dict[str, LibraryReference] = {}
        self.assigned_template: dict | None = None
        self.assigned_analysis_id: str | None = None
        self.assigned_dataset: DatasetAttachment | None = None
        self.assigned_plan_version_id: str | None = None
        self.resume_wait_ids = None
        self.upstream_standard_evidence_ids: tuple[str, ...] = ()
        self.permitted_operations = EXPERT_OPERATIONS_BY_ROLE[expert_role] if expert_role else None
        if assigned_operations is not None:
            role_scope = self.permitted_operations if self.permitted_operations is not None else READ_ONLY_OPERATIONS
            self.permitted_operations = role_scope & (READ_ONLY_OPERATIONS | frozenset(assigned_operations))
        if assigned_report_source is not None:
            if expert_role == "ndt-data-analyst":
                self.permitted_operations &= READ_ONLY_OPERATIONS | {"result_publish"}
            elif expert_role == "ndt-report-writer":
                scoped_writes = set(assigned_operations or ()) & {"draft_create", "draft_update"} if (
                    assigned_document_acceptance and assigned_document_acceptance.intent in {"create", "update"} and not preview_only
                ) else set()
                self.permitted_operations &= (READ_ONLY_OPERATIONS | scoped_writes) - {
                    "dataset", "datasets", "demo_result_list", "demo_result_read", "trace",
                }
            else:
                self.permitted_operations = frozenset()
        self.analysis = AnalysisService(datasets)
        self.conversation_inputs = conversation_inputs
        self.software_skills: dict[str, Skill] | None = None
        self.delegate = None
        self.invalidated_actions: set[str] = set()
        self._delegation_state = DelegationState()
        self.standard_search_calls = 0
        self.standard_evidence_count = 0
        self.standard_generations: dict[str, str | None] = {}
        self.plan_store = PlanStore(session_factory, owner=self.owner, thread_id=thread_id, project_id=project_id)

    @_on_project_loop
    async def authorize(self):
        if str(require_current_user().id) != self.owner:
            raise PermissionError("NDT identity mismatch")
        return await self.datasets.projects.get_project(self.project_id)

    @_on_project_loop
    async def bind(self, *, has_history=False):
        await self.authorize()
        async with self.sf() as session:
            row = await session.get(NdtAgentThreadRow, (self.owner, self.thread_id))
            if row is None:
                if has_history:
                    raise NdtConflictError("Start a new NDT conversation for this project.")
                session.add(NdtAgentThreadRow(owner_user_id=self.owner, thread_id=self.thread_id, project_id=self.project_id))
                try:
                    await session.commit()
                    return
                except IntegrityError:
                    await session.rollback()
                    row = await session.get(NdtAgentThreadRow, (self.owner, self.thread_id))
            if row is None or row.project_id != self.project_id:
                raise NdtConflictError("NDT conversation belongs to another project.")

    @_on_project_loop
    async def quality_dataset_labels(self, handoffs):
        from app.ndt.expert_handoff import Analysis

        # Resolve filenames for the final user reply only. Worker inputs and shared receipts keep dataset IDs.
        targets = {}
        for handoff in handoffs:
            review = handoff.quality_review
            if review:
                reviewed = {item.target_id for item in review.findings} | set(review.remaining_target_ids)
                for target in handoff.targets:
                    if (isinstance(target, Analysis) and target.target_id in reviewed and target.dataset_id
                            and target.dataset_version and not target.result_id and not target.published_result_id):
                        targets[target.target_id] = target
        labels = {}
        for key, target in targets.items():
            try:
                row = await self.datasets.get(self.project_id, target.dataset_id, version=target.dataset_version)
            except (NdtNotFoundError, PermissionError):
                continue
            labels[key] = f"《{row.filename}》第{row.version}版"
        return labels

    async def bind_review_documents(self, documents):
        """Resolve explicit selectors within the currently authorized project."""
        projects = self.datasets.projects
        bound = {}
        for document in documents:
            head = await projects.get_deliverable(document.deliverable_id)
            if head.project_id != self.project_id:
                raise PermissionError("Draft belongs to another project")
            version = await projects.get_deliverable_version(head.deliverable_id, document.version_id or document.version)
            bound[version.version_id] = {
                "deliverable_id": head.deliverable_id, "version_id": version.version_id,
                "version": version.version, "content_hash": version.content_hash, "title": head.title,
                **({"section": section_range(version.content, document.section_heading)} if document.section_heading else {}),
            }
        return list(bound.values())

    async def trace(self):
        """Latest action rows for existing in-process consumers."""
        return (await self.trace_page())["items"]

    @_on_project_loop
    async def trace_page(self, *, limit=100, cursor=None):
        async with self.sf() as session:
            query = select(NdtActionRow).where(NdtActionRow.owner_user_id == self.owner, NdtActionRow.project_id == self.project_id,
                                              NdtActionRow.thread_id == self.thread_id)
            if cursor is not None:
                anchor = await session.scalar(query.where(NdtActionRow.action_id == cursor))
                if anchor is None:
                    raise NdtNotFoundError("Trace cursor unavailable in this conversation")
                query = query.where((NdtActionRow.created_at < anchor.created_at) |
                                    ((NdtActionRow.created_at == anchor.created_at) & (NdtActionRow.action_id > anchor.action_id)))
            rows = (await session.scalars(query.order_by(NdtActionRow.created_at.desc(), NdtActionRow.action_id).limit(limit + 1))).all()
            fields = ("action_id", "operation", "tool_version", "state", "references", "error_code", "elapsed_ms")
            return {"items": [{key: getattr(row, key) for key in fields} for row in rows[:limit]],
                    "next_cursor": rows[limit - 1].action_id if len(rows) > limit else None}

    @_on_project_loop
    async def revalidate_evidence(self):
        """Reject historical context when evidence access or observed status changes."""
        await self.authorize()
        if self.assigned_template and (reference := self.assigned_template.get("reference")):
            from app.ndt.kb.templates import load_template

            selected = await asyncio.to_thread(
                load_template, self.owner, LibraryReference.model_validate(reference),
                EXPERT_DRAFT_KINDS[self.expert_role], purpose="external_model",
            )
            if (selected["revision"], selected["source_sha256"]) != (
                    self.assigned_template["revision"], self.assigned_template["source_sha256"]):
                raise PermissionError("本次文稿的模板原件已变化。")
        async with self.sf() as session:
            rows = await session.execute(
                select(NdtActionRow.action_id, NdtActionRow.references).where(
                    NdtActionRow.owner_user_id == self.owner,
                    NdtActionRow.project_id == self.project_id,
                    NdtActionRow.thread_id == self.thread_id,
                    NdtActionRow.state == "succeeded",
                    NdtActionRow.operation.in_(["search", "evidence", PUBLIC_STANDARDS_LOOKUP, "draft_read", "draft_create", "draft_update", *KNOWLEDGE_OPERATIONS]),
                    NdtActionRow.action_id.not_in(self.invalidated_actions),
                )
            )
            rows = rows.all()
        try:
            from app.ndt.kb.retrieval import read_evidence_batch
            references = {_evidence_key(ref): ref for _, refs in rows for ref in refs.get("evidence", [])}
            evidence = await asyncio.to_thread(read_evidence_batch, self.owner,
                [EvidenceRead(reference=ref, purpose="external_model") for ref in references.values()]) if references else []
            checked = dict(zip(references, evidence, strict=True))
            for _, refs in rows:
                for reference in refs.get("evidence", []):
                    key = _evidence_key(reference)
                    # Compare every observation, even when another action read the same clause.
                    # Legacy actions without a snapshot require a one-time context reset too.
                    current = checked[key]
                    access = refs.get("evidence_access", {}).get(key)
                    if (refs.get("evidence_statuses", {}).get(key) != _evidence_snapshot(current)
                            or access and access != current.get("access_sha256")):
                        raise ValueError("Evidence status requires a fresh model context")
        except (PermissionError, KeyError, FileNotFoundError, ValueError) as exc:
            # These actions will be excluded only together with a checkpoint context reset.
            raise EvidenceContextInvalid([action_id for action_id, _ in rows]) from exc

    @_on_project_loop
    async def approval_binding(self, action):
        """Read current domain versions before approving or replaying an effect."""
        action = ActionInput(action=action).action
        source = self.assigned_report_source if action.operation == "result_publish" else None
        if source is not None:
            try:
                await self.check_action_permissions(action)
            except PermissionError as exc:
                raise NdtNotFoundError("绑定的分析来源已不可用。") from exc
        project = await self.authorize()
        binding = {"project_version": project.version, "display": [project.name]}
        body = action.model_dump(mode="json")
        if action.operation == "draft_create":
            existing = await self.datasets.projects._repository.get_idempotency(
                self.owner, "ndt.deliverable.create", action.idempotency_key)
            binding["create_slot"] = {"state": "absent" if existing is None else "existing"}
        dataset_id = body.get("dataset_id") or (body.get("request") or {}).get("dataset_id")
        if dataset_id:
            dataset = (await self.datasets.get(self.project_id, dataset_id, version=action.request.dataset_version)
                       if isinstance(action, DemoCalculateInput) else await self.datasets.get(self.project_id, dataset_id))
            binding["dataset"] = {"id": dataset.dataset_id, "version": dataset.version, "raw_sha256": dataset.raw_sha256}
            binding["display"].append(f"演示读数表 · 第 {dataset.version} 版" if isinstance(action, DemoCalculateInput) else "当前版本的检测数据")
        if action.operation in {"submit", "software_preflight"}:
            from app.ndt.analysis.authorization import compute_capability
            binding["compute"] = await asyncio.to_thread(compute_capability, action.request)
        if body.get("deliverable_id"):
            draft = await self.datasets.projects.get_deliverable(body["deliverable_id"])
            if draft.project_id != self.project_id:
                raise PermissionError("Draft belongs to another project")
            binding["draft"] = {"id": draft.deliverable_id, "version": draft.version, "content_hash": draft.content_hash}
            binding["display"].append("当前版本的成果草稿")
        if body.get("analysis_id"):
            analysis = await self.analysis.status(self.project_id, body["analysis_id"])
            binding["analysis"] = {"id": analysis.analysis_id, "revision": analysis.revision, "state": analysis.state}
            binding["display"].append("当前项目的分析任务")
        if body.get("target_project_id"):
            target = await self.datasets.projects.get_project(body["target_project_id"])
            binding["target_project"] = {"id": target.project_id, "version": target.version}
            binding["display"].append(target.name)
        if source is not None:
            filename = PureWindowsPath(analysis.filename or "").name
            filename = "".join(char for char in filename if not category(char).startswith("C"))[:255]
            target_name = "".join(char for char in target.name if not category(char).startswith("C"))[:255]
            binding["report_source"] = source.model_dump(mode="json")
            binding["display"] = [f"来源文件：{filename}" if filename else "当前分析会话已接纳的结果", f"发布到项目：{target_name}"]
        # A phase grant never broadens submitted data, software, parameters or
        # expected versions. Draft content may evolve only for the same version.
        binding["request_scope"] = {key: value for key, value in body.items()
            if key not in {"operation", "idempotency_key", "draft", "title"}}
        if "draft" in body:
            binding["draft_scope"] = {key: value for key, value in body["draft"].items() if key != "content"}
            if action.operation == "draft_create" and self.assigned_template:
                if reference := self.assigned_template.get("reference"):
                    binding["draft_scope"]["template_reference"] = reference
                    binding["display"].append("本次委派锁定的知识库模板")
        return binding

    @_on_project_loop
    async def check_action_permissions(self, action, *, allowed_operations=None, draft_kind=None):
        action = ActionInput(action=action).action
        if self.preview_only and action.operation not in PREVIEW_OPERATIONS:
            raise PermissionError("正文预览仅允许读取资料，不能保存草稿、发布结果或执行分析")
        if allowed_operations is not None and action.operation not in allowed_operations:
            raise PermissionError("Operation is not available to this NDT expert")
        if self.permitted_operations is not None and action.operation not in self.permitted_operations:
            raise PermissionError("Operation is outside this expert assignment")
        if (source := self.assigned_report_source) is not None and action.operation == "result_publish":
            if (self.expert_role != "ndt-data-analyst" or action.analysis_id != source.analysis_id
                    or action.target_project_id != self.project_id or action.title is not None
                    or action.idempotency_key != source.idempotency_key):
                raise PermissionError("只能按本次委派发布已绑定的分析结果到当前项目。")
            await self._verify_report_source()
        if (self.assigned_analysis_id and action.operation in {"status", "result"}
                and action.analysis_id != self.assigned_analysis_id):
            raise PermissionError("只能读取本次计划上游提交的分析任务。")
        if self.assigned_dataset is not None and action.operation == "submit":
            if any(getattr(action.request, key) != value for key, value in self.assigned_dataset.model_dump().items()):
                raise PermissionError("只能提交本次计划已绑定的数据及版本。")
        if (self.assigned_plan_version_id and action.operation == "submit"
                and action.request.source_plan_version_id != self.assigned_plan_version_id):
            raise PermissionError("提交分析须沿用上游已保存的方案版本。")
        if source is not None and action.operation in {"draft_create", "draft_update"}:
            published = await self._bound_publication()
            supplied = action.draft.published_result_ids
            if supplied != [published.published_result_id]:
                raise PermissionError("报告须关联本次委派的已发布检测结果。")
            status = await self.analysis.status(self.project_id, source.analysis_id)
            if status.source_plan_version_id and action.draft.source_plan_version_id != status.source_plan_version_id:
                raise PermissionError("报告须关联本次分析使用的方案版本。")
        if action.operation == "draft_create" and self.assigned_template and action.draft.template_reference:
            if action.draft.template_reference.model_dump(mode="json") != self.assigned_template.get("reference"):
                raise PermissionError("请使用本次委派已绑定的模板。")
        if action.operation == "resume" and self.resume_wait_ids is not None and action.action_id not in self.resume_wait_ids:
            raise PermissionError("Wait does not belong to this plan node")
        if self.expert_role is not None:
            draft_kind = EXPERT_DRAFT_KINDS.get(self.expert_role)
        if draft_kind is not None and action.operation in {"draft_create", "draft_update"}:
            await self.authorize()
            if action.operation == "draft_create":
                kind = action.draft.kind
            else:
                row = await self.datasets.projects.get_deliverable(action.deliverable_id)
                if row.project_id != self.project_id:
                    raise PermissionError("Draft belongs to another project")
                if self.assigned_template and (selected := self.assigned_template.get("reference")):
                    current = await self.datasets.projects.get_current_deliverable_version(action.deliverable_id)
                    if current.template_reference is None or current.template_reference.model_dump(mode="json") != selected:
                        raise PermissionError("本次选择的模板与原稿不同。请按所选模板另存新稿。")
                kind = row.kind
            if kind != draft_kind:
                raise PermissionError("Draft kind is not available to this expert")

    async def _verify_report_source(self):
        source = self.assigned_report_source
        try:
            execution = await self.analysis.execution(self.project_id, source.analysis_id)
        except (NdtNotFoundError, FileNotFoundError, DatasetIntegrityError) as exc:
            raise PermissionError("绑定的已接纳分析结果已不可用。") from exc
        if (execution.get("state"), execution.get("result_id"), execution.get("output_sha256")) != (
                "succeeded", source.result_id, source.output_sha256):
            raise PermissionError("绑定的已接纳分析结果已变化。")

    async def _bound_publication(self):
        source = self.assigned_report_source
        try:
            await self._verify_report_source()
        except PermissionError as exc:
            raise ReportSourceUnavailable(str(exc)) from exc
        accepted = await self.analysis.repository.get_accepted_result_by_id(self.owner, self.project_id, source.result_id)
        if accepted is None:
            raise ReportSourceUnavailable("绑定的已接纳分析结果已不可用。")
        rows = await self.datasets.projects.list_published_results(self.project_id)
        matching = [row for row in rows if row.project_id == row.source_project_id == self.project_id
                    and row.source_analysis_id == source.analysis_id and row.source_result_id == source.result_id
                    and row.source_result_hash == accepted.result_hash]
        if not matching:
            raise ReportSourceUnavailable("绑定的分析结果尚未发布至当前项目，无法作为报告依据。")
        return min(matching, key=lambda row: (row.published_at, row.published_result_id))

    def _require_report_source_approval(self):
        from app.ndt.approvals import current_approval_runtime, current_tool_execution_id

        control, call_id = current_approval_runtime.get(), current_tool_execution_id.get()
        source = self.assigned_report_source.model_dump(mode="json")
        if control is not None and call_id and (
                control.store.owner, control.store.thread_id, control.store.project_id) == (self.owner, self.thread_id, self.project_id):
            with control.state_lock:
                allowed = any(info.get("expert_role") == self.expert_role
                    and (info.get("acceptance") or {}).get("report_source") == source
                    and (grant := info.get("write_authorizations", {}).get(call_id, {})).get("status") == "user_approved"
                    and grant.get("operation") == "result_publish" and grant.get("approval_id")
                    for info in control.state["children"].values())
            if allowed:
                return
        raise PermissionError("发布绑定分析结果需要用户授权。")

    @_on_project_loop
    async def reconcile_approval_call(self, action, call_id, *, runtime=None):
        from app.ndt.approvals import digest
        await self.authorize()
        await self.check_action_permissions(action)
        action = ActionInput(action=action).action
        async with self.sf() as session:
            row = await session.scalar(select(NdtActionRow).where(
                NdtActionRow.action_id == digest([call_id, "ndt_action"]),
                NdtActionRow.owner_user_id == self.owner, NdtActionRow.project_id == self.project_id,
                NdtActionRow.thread_id == self.thread_id, NdtActionRow.operation == action.operation,
                NdtActionRow.state == "succeeded"))
            if row is None:
                return None
            if row.references.get("action_arguments_sha256") != digest(action.model_dump(mode="json")):
                return None
            trace = trace_from_runtime(runtime)
            if trace is not None:
                trace.record(action_id=row.action_id, operation=row.operation, state=row.state,
                             error_code=row.error_code, references=dict(row.references), elapsed_ms=row.elapsed_ms or 0)
            return self._replay_output(row)

    @staticmethod
    def _replay_output(row, *, conflict=None):
        # Only an audit projection is durable here; it is not a reconstructed
        # draft, model delivery or proof that an interrupted effect completed.
        mutating = row.operation not in READ_ONLY_OPERATIONS | {PUBLIC_STANDARDS_LOOKUP, "delegate", "delegate_temporary", "plan", "wait_parameters"}
        unknown = row.state in {"running", "interrupted"} or row.references.get("effect_status") == "unknown" or (
            mutating and row.error_code in {"tool_timeout", "tool_failed", "agent_interrupted"})
        references = dict(row.references)
        if unknown or conflict:
            references["effect_status"] = "unknown"
        output = {"action_id": row.action_id, "state": "blocked" if conflict or row.state == "running" else row.state,
                  "error_code": conflict or ("action_in_progress" if row.state == "running" else row.error_code),
                  "data": {"recovered_execution": True, "audit_only": True,
                           "recorded_state": row.state, "references": references, "elapsed_ms": row.elapsed_ms}}
        if unknown or conflict:
            output["effect_status"] = "unknown"
        elif references.get("effect_status") == "not_started":
            output["effect_status"] = "not_started"
        return output

    async def _claim_action(self, action, action_id, arguments_hash):
        async with self.sf() as session:
            existing = await session.get(NdtActionRow, action_id)
            if existing is None:
                session.add(NdtActionRow(action_id=action_id, owner_user_id=self.owner, project_id=self.project_id,
                    thread_id=self.thread_id, operation=action.operation, tool_version=TOOL_VERSION, state="running",
                    references={"action_arguments_sha256": arguments_hash}))
                try:
                    await session.commit()
                    return None
                except IntegrityError:
                    await session.rollback()
                    existing = await session.get(NdtActionRow, action_id)
                    if existing is None:
                        raise
            if (existing.owner_user_id, existing.project_id, existing.thread_id, existing.operation) != (self.owner, self.project_id, self.thread_id, action.operation):
                raise PermissionError("Action replay scope mismatch")
            saved_hash = existing.references.get("action_arguments_sha256")
            if saved_hash is not None and saved_hash != arguments_hash:
                return self._replay_output(existing, conflict="action_replay_conflict")
            if existing.state != "waiting_approval":
                if saved_hash is None and action.operation not in READ_ONLY_OPERATIONS | {PUBLIC_STANDARDS_LOOKUP, "delegate", "delegate_temporary", "plan", "wait_parameters"}:
                    return self._replay_output(existing, conflict="action_replay_unverified")
                return self._replay_output(existing)
            if saved_hash is None:
                return self._replay_output(existing, conflict="action_replay_unverified")
            claimed = await session.execute(update(NdtActionRow).where(
                NdtActionRow.action_id == action_id, NdtActionRow.state == "waiting_approval",
            ).values(state="running", error_code=None))
            await session.commit()
            if claimed.rowcount:
                return None
            await session.refresh(existing)
            return self._replay_output(existing)

    async def _validate_plan_draft(self, action):
        scope = self.assigned_document_acceptance
        if (scope is None or scope.kind != "plan" or not scope.required_rows
                or action.operation not in {"draft_create", "draft_update"}):
            return
        if scope.registered_specimen_scope:
            registered = project_registered_inputs((await self.authorize()).metadata)["specimen_ids"]["values"]
            if not registered or set(registered) != set(scope.required_rows):
                raise NdtProjectSpecimensChanged()
        content = action.draft.content
        if content is None:
            # Use the immutable base that the update names. The write retains its revision check.
            try:
                base = await self.datasets.projects.get_deliverable_version(action.deliverable_id, action.draft.expected_version)
            except NdtNotFoundError as exc:
                raise PlanDraftValidationError("无法核对指定的方案基础版本，请重新读取当前成果。",
                                               code="document_base_unavailable", repairable=False) from exc
            if base.project_id != self.project_id:
                raise PermissionError("Draft belongs to another project")
            content = base.content
        if issue := document_row_issue(content, scope.required_rows):
            raise PlanDraftValidationError(issue)

    async def _validate_plan_evidence(self, action):
        required = self.upstream_standard_evidence_ids
        if not required or self.expert_role != "ndt-plan-engineer" or action.operation not in {"draft_create", "draft_update"}:
            return
        projects = self.datasets.projects
        provided = action.draft.evidence_ref_ids
        if provided is None:
            current = await projects.get_current_deliverable_version(action.deliverable_id)
            if current.project_id != self.project_id or current.version != action.draft.expected_version:
                raise NdtConflictError("Draft version does not match the approved evidence assignment.")
            provided = current.evidence_ref_ids
        if not set(required) <= set(provided):
            raise PlanDraftValidationError("保存方案时须关联上游已采用的标准证据，请补齐工单列出的 evidence_ref_ids。",
                                           code="plan_standard_evidence_missing")
        if not await projects.project_evidence_is_current(self.project_id, list(required)):
            raise PlanDraftValidationError("上游标准原文、效力或访问权限已变化，请重新核验该标准后再保存。",
                                           code="plan_standard_evidence_changed", repairable=False)

    @_on_project_loop
    async def preflight_draft(self, action):
        normalized = ActionInput(action=action).action
        await self.check_action_permissions(action)
        try:
            await self._validate_plan_draft(normalized)
            await self._validate_plan_evidence(normalized)
        except (PlanDraftValidationError, NdtProjectSpecimensChanged) as exc:
            return exc
        return await self._preflight_report(normalized)

    @_on_project_loop
    async def preflight_report(self, action):
        """Return only confirmed input failures; unavailable checks fail closed."""
        action = ActionInput(action=action).action
        await self.check_action_permissions(action.model_dump(mode="json"))
        return await self._preflight_report(action)

    async def _preflight_report(self, action):
        await self.authorize()
        try:
            await self.datasets.projects.preflight_report(self.project_id, action.draft,
                idempotency_key=action.idempotency_key, deliverable_id=getattr(action, "deliverable_id", None))
        except (NdtInvalidResultReference, NdtReportValidationError) as exc:
            return exc
        return None

    @_on_project_loop
    async def execute(self, action, *, allowed_operations=None, runtime=None, preflight_error=None):
        from app.ndt.approvals import current_tool_execution_id, digest
        from langgraph.errors import GraphBubbleUp
        action = ActionInput(action=action).action
        await self.bind()
        call_id = current_tool_execution_id.get()
        action_id = digest([call_id, "ndt_action"]) if call_id else uuid4().hex
        started = time.monotonic()
        arguments_hash = digest(action.model_dump(mode="json"))
        replay = await self._claim_action(action, action_id, arguments_hash)
        if replay is not None:
            await self.check_action_permissions(action, allowed_operations=allowed_operations)
            trace = trace_from_runtime(runtime)
            if trace is not None and (replay["state"] != "succeeded" or
                    replay["data"]["references"].get("action_arguments_sha256") == arguments_hash):
                trace.record(action_id=action_id, operation=action.operation, state=replay["state"], error_code=replay["error_code"],
                    references=replay["data"]["references"], elapsed_ms=replay["data"]["elapsed_ms"] or 0)
            return replay
        references = {"action_arguments_sha256": arguments_hash}
        mutating = action.operation not in READ_ONLY_OPERATIONS | {PUBLIC_STANDARDS_LOOKUP, "delegate", "delegate_temporary", "plan", "wait_parameters"}
        if mutating:
            self._delegation_state.begin_mutation()
        replayed_final = None
        state, error = "succeeded", None
        try:
            await self.check_action_permissions(action, allowed_operations=allowed_operations)
            if preflight_error is not None:
                # Server-only rejection: reuse durable action identity, replay and audit;
                # never dispatch the proposed business write without authorization.
                if not isinstance(preflight_error, (PlanDraftValidationError, NdtProjectSpecimensChanged)):
                    references.update(deliverable_kind="report", deliverable_id=getattr(action, "deliverable_id", None), report_preflight=True)
                raise preflight_error
            await self._validate_plan_draft(action)
            await self._validate_plan_evidence(action)
            result = await self.dispatch(action, references, **({"runtime": runtime} if runtime is not None else {}))
            if action.operation in {"delegate", "delegate_temporary"} and result.get("execution_status") == "failed":
                state, error = "failed", "tool_failed"
            elif action.operation in {"delegate", "delegate_temporary"} and result.get("execution_status") == "not_started":
                state, error = "blocked", "research_budget_unavailable"
            elif action.operation in {"delegate", "delegate_temporary"} and result.get("execution_status") == "waiting_approval":
                state, error = "waiting_approval", None
            elif action.operation == "plan" and result.get("schema_version") == "ndt-execution-plan-v1" and result.get("status") == "failed":
                state, error = "failed", "plan_failed"
            elif action.operation == "plan" and result.get("schema_version") == "ndt-execution-plan-v1" and result.get("status") == "review_required":
                state, error = "blocked", "plan_review_required"
            elif action.operation == "plan" and result.get("schema_version") == "ndt-execution-plan-v1" and result.get("status") == "blocked":
                state, error = "blocked", "plan_blocked"
            elif action.operation == "plan" and result.get("status") == "waiting_approval":
                state, error = "waiting_approval", None
            if action.operation == "wait_parameters":
                state = "waiting_parameters"
        except GraphBubbleUp:
            state, error = "waiting_approval", None
            raise
        except asyncio.CancelledError:
            state, error = "interrupted", "agent_interrupted"
            raise
        except (NdtNotFoundError, FileNotFoundError, KeyError, HTTPException):
            state, error, result = "failed", "resource_unavailable", None
        except ReportSourceUnavailable as exc:
            state, error, result = "blocked", "report_source_unavailable", {"message": str(exc)}
        except NdtConflictError:
            state, error, result = "failed", "stale_version", None
        except PlanDraftValidationError as exc:
            state, error, result = "failed", exc.code, {"message": str(exc)}
            references.update(effect_status="not_started", deliverable_kind="plan",
                              deliverable_id=getattr(action, "deliverable_id", None),
                              recoverable_draft_validation=exc.repairable, document_rejection=result)
        except NdtProjectSpecimensChanged as exc:
            state, error, result = "failed", "registered_specimen_scope_changed", {"message": str(exc)}
            references.update(effect_status="not_started", deliverable_kind="plan",
                              deliverable_id=getattr(action, "deliverable_id", None), document_rejection=result)
        except NdtInvalidResultReference as exc:
            state, error, result = "failed", "invalid_result_reference", {"field": exc.field, "message": str(exc)}
            references.update(effect_status="not_started", invalid_result_reference=result)
            if references.get("deliverable_kind") == "report":
                references["report_rejection"] = {"issues": ["invalid_result_reference"]}
                result["recovery"] = report_recovery([{"status": "needs_revision", "issues": ["invalid_result_reference"]}])
        except NdtReportValidationError as exc:
            state, error = "failed", "report_validation_failed"
            result = {"issues": exc.issues, "message": str(exc),
                      "recovery": report_recovery([{"status": "needs_revision", "issues": exc.issues}])}
            if exc.wording_feedback:
                result["wording_feedback"] = exc.wording_feedback
            if exc.grounding_feedback:
                result["grounding_feedback"] = exc.grounding_feedback
            references.update(effect_status="not_started", report_rejection=result,
                              deliverable_id=getattr(action, "deliverable_id", None), deliverable_kind="report")
        except PlanNotFoundError:
            state, error, result = "failed", "resource_unavailable", None
        except PlanConflictError:
            state, error, result = "failed", "stale_version", None
        except WebLookupUnavailable as exc:
            state, error, result = "failed", "capability_unavailable", {"message": str(exc)}
        except ExpertSkillUnavailable as exc:
            state, error, result = "blocked", "expert_skill_unavailable", {"message": str(exc)}
            references["effect_status"] = "not_started"
        except ResearchGoalsChanged as exc:
            state, error, result = "failed", "research_goals_changed", {"message": str(exc)}
        except DelegationExecutionError as exc:
            state, error, result = "failed", "tool_failed", None
            references["delegation_receipt"] = exc.receipt
        except (InvalidToolSelection, UnretrievedReference) as exc:
            state, error, result = "failed", "permission_denied", exc.data
        except StandardReferenceRequiresDedicatedTool as exc:
            state, error, result = "failed", "permission_denied", exc.data
            references["effect_status"] = "not_started"
        except SearchPageUnavailable as exc:
            state, error, result = "blocked", exc.data["reason"], exc.data
            references["effect_status"] = "not_started"
        except PermissionError as exc:
            state, error, result = "failed", "permission_denied", None
            if isinstance(exc, WebSearchDisabled):
                result = {"reason": "web_search_disabled", "message": str(exc)}
            references["effect_status"] = "not_started"
        except AnalysisAdmissionError as exc:
            state, error, result = "blocked", exc.code, {"blockers": exc.blockers}
            if exc.code == "project_method_conflict":
                references.update(effect_status="not_started", project_method_conflict=exc.blockers)
        except TimeoutError:
            state, error, result = "failed", "tool_timeout", None
        except Exception:
            logger.exception("NDT action failed thread=%s action=%s operation=%s", self.thread_id, action_id, action.operation)
            state, error, result = "failed", "tool_failed", None
        finally:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            # Resuming a wait copies business references, never its call identity.
            references["action_arguments_sha256"] = arguments_hash
            if mutating and error in {"tool_timeout", "tool_failed", "agent_interrupted"}:
                references["effect_status"] = "unknown"
            delegation_trace = trace_from_runtime(runtime)
            if delegation_trace is not None:
                references.setdefault("delegation_id", delegation_trace.delegation_id)
            try:
                async with self.sf() as session:
                    changed = await session.execute(
                        update(NdtActionRow).where(NdtActionRow.action_id == action_id, NdtActionRow.owner_user_id == self.owner,
                            NdtActionRow.state == "running").values(state=state, error_code=error, references=references, elapsed_ms=elapsed_ms)
                    )
                    await session.commit()
                    if not changed.rowcount:
                        existing = await session.get(NdtActionRow, action_id)
                        if existing is None:
                            raise NdtConflictError("Action audit disappeared before completion")
                        replayed_final = self._replay_output(existing)
                        state, error, references = existing.state, existing.error_code, dict(existing.references)
            finally:
                # Even a failed final commit may have followed a real mutation.
                # End the in-flight window and invalidate every earlier result.
                if mutating:
                    self._delegation_state.finish_mutation()
            if delegation_trace is not None:
                delegation_trace.record(
                    action_id=action_id,
                    operation=action.operation,
                    state=state,
                    error_code=error,
                    references=references,
                    elapsed_ms=elapsed_ms,
                )
        if replayed_final is not None:
            return replayed_final
        output = {"action_id": action_id, "state": state, "error_code": error, "data": result}
        if references.get("effect_status") in {"unknown", "not_started"}:
            output["effect_status"] = references["effect_status"]
        if result is None and "delegation_receipt" in references:
            output["delegation_receipt"] = references["delegation_receipt"]
            receipt = output["delegation_receipt"]
            if action.operation == "delegate" and receipt.get("expert") == action.expert and receipt.get("task_fingerprint"):
                from app.ndt.approvals import plan_node_acceptance
                from app.ndt.expert_handoff import build_expert_handoff

                scope = (plan_node_acceptance.get() or {}).get("review_scope") or {"user_goal_ids": action.user_goal_ids}
                failure = {"delegation_receipt": receipt, "stage_remaining": [receipt.get("failure_reason") or error or "tool_failed"]}
                output["expert_handoff"] = build_expert_handoff(failure, scope).model_dump(mode="json", exclude_none=True)
        return output

    @_on_project_loop
    async def report_delivery_from_messages(self, messages):
        """Use this turn's tool identities to re-read scoped server audit, not model claims."""
        from langchain_core.messages import HumanMessage, ToolMessage

        start = next((index for index in range(len(messages) - 1, -1, -1)
                      if isinstance(messages[index], HumanMessage) and not messages[index].name), -1)
        ids = []
        for message in messages[start + 1:]:
            if not isinstance(message, ToolMessage) or message.name != "ndt_action":
                continue
            try:
                output = json.loads(message.content)
            except (ValueError, TypeError):
                continue
            if not isinstance(output, dict):
                continue
            if isinstance(output.get("action_id"), str):
                ids.append(output["action_id"])
            data = output.get("data") if isinstance(output.get("data"), dict) else {}
            packets = [output, data]
            for node in data.get("nodes", []):
                packets.append(node)
                if isinstance(node.get("data"), dict):
                    packets.append(node["data"])
            for packet in packets:
                ids.extend(action["action_id"] for action in packet.get("delegation_receipt", {}).get("actions", [])
                           if isinstance(action.get("action_id"), str))
        if not ids:
            return None
        async with self.sf() as session:
            rows = await session.scalars(select(NdtActionRow).where(
                NdtActionRow.owner_user_id == self.owner, NdtActionRow.project_id == self.project_id,
                NdtActionRow.thread_id == self.thread_id, NdtActionRow.action_id.in_(set(ids)),
                NdtActionRow.operation.in_(["draft_create", "draft_update", "draft_read"])))
            by_id = {row.action_id: row for row in rows}
        actions = [{"action_id": row.action_id, "operation": row.operation, "state": row.state, "output_refs": row.references}
                   for key in dict.fromkeys(ids) if (row := by_id.get(key)) is not None]
        if not any(action["operation"] in {"draft_create", "draft_update"}
                   and action["output_refs"].get("deliverable_kind") == "report" for action in actions):
            return None
        reviewed = await self.review_report_delivery({"delegation_receipt": {"actions": actions}})
        return reviewed.get("report_delivery")

    @_on_project_loop
    async def review_report_delivery(self, response):
        """Re-read saved full versions at handoff, including cached child results."""
        actions = response.get("delegation_receipt", {}).get("actions", [])
        reports, rejected = {}, {}
        unknown_writes = []
        write_attempted = False
        failed_repairs = {}
        seen_actions = set()
        for action in actions:
            if action.get("action_id"):
                if action["action_id"] in seen_actions:
                    continue
                seen_actions.add(action["action_id"])
            refs = action.get("output_refs", {})
            if refs.get("deliverable_kind") not in {None, "report"}:
                continue
            report_write = refs.get("deliverable_kind") == "report" and action.get("operation") in {"draft_create", "draft_update"}
            write_attempted = write_attempted or report_write
            if report_write and (refs.get("report_rejection") or refs.get("report_review", {}).get("status") == "needs_revision"):
                # Unsaved creations share this turn's limit even if the lead changes workers.
                key = refs.get("deliverable_id") or "new_report"
                failed_repairs[key] = failed_repairs.get(key, 0) + 1
            if refs.get("report_rejection"):
                rejected[refs.get("deliverable_id")] = {"status": "needs_revision", "source": "prewrite_validation",
                    "issues": refs["report_rejection"]["issues"],
                    **({"wording_feedback": refs["report_rejection"]["wording_feedback"]}
                       if refs["report_rejection"].get("wording_feedback") else {}),
                    **({"grounding_feedback": refs["report_rejection"]["grounding_feedback"]}
                       if refs["report_rejection"].get("grounding_feedback") else {})}
            elif report_write and action.get("state") != "succeeded":
                if refs.get("effect_status") == "unknown":
                    unknown_writes.append({"status": "needs_revision", "source": "action_receipt", "issues": ["report_effect_unknown"]})
                else:
                    rejected[refs.get("deliverable_id")] = {"status": "needs_revision", "source": "action_receipt", "issues": ["report_write_failed"]}
            if action.get("state") != "succeeded" or action.get("operation") not in {"draft_create", "draft_update", "draft_read"}:
                continue
            deliverable_id = refs.get("deliverable_id")
            if not deliverable_id:
                continue
            try:
                row = await self.datasets.projects.get_deliverable(deliverable_id)
                if row.project_id != self.project_id:
                    raise PermissionError("Report belongs to another project")
                if row.kind != "report":
                    continue
                pinned_read = action["operation"] == "draft_read" and refs.get("draft_read_pinned") is True
                version = (await self.datasets.projects.get_deliverable_version(deliverable_id, refs["version_id"])
                           if pinned_read else await self.datasets.projects.get_current_deliverable_version(deliverable_id))
                review = review_stored_report(version)
                if (version.version != refs.get("version") or version.content_hash != refs.get("content_hash")
                        or (refs.get("version_id") and version.version_id != refs["version_id"])):
                    review = {**review, "status": "needs_revision", "issues": [*review["issues"], "saved_version_changed"]}
            except Exception:
                # Reading failed after a possible write: never retry that write.
                review = {"status": "needs_revision", "source": "unavailable", "issues": ["report_review_unavailable"]}
            key = (deliverable_id, refs.get("version_id")) if refs.get("draft_read_pinned") is True else deliverable_id
            reports[key] = {**review, "deliverable_id": deliverable_id}
            if action.get("operation") in {"draft_create", "draft_update"} and review["status"] == "passed":
                rejected.pop(deliverable_id, None)
                if action["operation"] == "draft_create":
                    rejected.pop(None, None)
        reviews = [*reports.values(), *rejected.values(), *unknown_writes]
        if not reviews:
            return response
        delivery = {"status": "needs_revision" if any(r["status"] != "passed" for r in reviews) else "passed",
                    "write_attempted": write_attempted, "reviews": reviews}
        if not write_attempted:
            # Existing drafts are source observations, not this run's saved delivery.
            observed = {**{key: value for key, value in response.items() if key != "report_delivery"},
                        "report_source_observations": delivery}
            if any(set(review["issues"]) & {"saved_version_changed", "report_review_unavailable"} for review in reviews):
                observed["answer"] = "读取后报告版本已变化或无法再次核对。请重新读取当前报告后再引用旧稿内容。"
            return observed
        delivery["summary"] = report_delivery_summary(reviews)
        delivery["recovery"] = report_recovery(reviews, repair_attempts=max(failed_repairs.values(), default=0))
        if delivery["status"] != "passed":
            delivery["summary"] += "\n" + delivery["recovery"]["instruction"]
        return {**response, "report_delivery": delivery,
                **({"answer": delivery["summary"]} if write_attempted or delivery["status"] != "passed" else {})}

    async def _template_observation(self, reference, refs):
        if reference is None:
            return
        evidence = await asyncio.to_thread(read_evidence, self.owner, EvidenceRead(reference=reference, purpose="external_model"))
        key = _evidence_key(evidence["reference"])
        refs.update(evidence=[evidence["reference"]], evidence_statuses={key: _evidence_snapshot(evidence)})
        if evidence.get("access_sha256"):
            refs["evidence_access"] = {key: evidence["access_sha256"]}

    def _software_skill(self, name: str | None) -> Skill:
        if not name:
            raise ExpertSkillUnavailable("此软件尚未绑定独立的 SOP 技能。")
        skill = (self.software_skills or {}).get(name)
        if skill is None or skill.category != SkillCategory.PUBLIC or not skill.enabled:
            raise ExpertSkillUnavailable(f"软件所需的公用 SOP 技能 {name} 缺失或未启用。")
        if "ndt_action" not in (skill.allowed_tools or []):
            raise ExpertSkillUnavailable(f"软件 SOP 技能 {name} 未声明 ndt_action 工具。")
        return skill

    def _read_software_skill(self, name: str | None, refs: dict, expected_sha256: str | None = None) -> str:
        skill = self._software_skill(name)
        try:
            body = read_skill_body(skill.skill_file)
        except (OSError, UnicodeError, ValueError) as exc:
            raise ExpertSkillUnavailable(f"软件 SOP 技能 {skill.name} 正文无法读取。") from exc
        if not body.strip():
            raise ExpertSkillUnavailable(f"软件 SOP 技能 {skill.name} 正文为空。")
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if expected_sha256 and digest != expected_sha256:
            raise ExpertSkillUnavailable(f"软件 SOP 技能 {skill.name} 与登记版本不一致。")
        refs.update(skill_name=skill.name, skill_sha256=digest)
        return body

    def _skill_requirement(self, refs: dict) -> dict:
        if self.software_skills is None:
            return {}
        def require_skill(name, expected_sha256):
            self._read_software_skill(name, refs, expected_sha256)
            return refs["skill_sha256"]

        return {"require_skill": require_skill}

    async def dispatch(self, action, refs, *, runtime=None):
        op = action.operation
        projects = self.datasets.projects
        scope = self.assigned_document_acceptance
        registered_specimens = ({"expected_registered_specimens": tuple(scope.required_rows)}
                                if scope and scope.kind == "plan" and scope.registered_specimen_scope else {})
        if op == "deliverables":
            return [row.model_dump(mode="json", exclude={"content"}) for row in await projects.list_deliverables(self.project_id)]
        if op == "published_results":
            source = self.assigned_report_source
            rows = [await self._bound_publication()] if source else await projects.list_published_results(self.project_id)
            refs["published_result_ids"] = [row.published_result_id for row in rows]
            if source is not None:
                refs.update(analysis_id=source.analysis_id, result_id=source.result_id, output_sha256=source.output_sha256)
                status = await self.analysis.status(self.project_id, source.analysis_id)
                if status.source_plan_version_id:
                    refs["source_plan_version_id"] = status.source_plan_version_id
                    return [{**row.model_dump(mode="json"), "source_plan_version_id": status.source_plan_version_id}
                            for row in rows]
            return [row.model_dump(mode="json") for row in rows]
        if op == "draft_create":
            refs["deliverable_kind"] = action.draft.kind
            draft = action.draft
            if self.assigned_template:
                refs["template_source"] = self.assigned_template
                if reference := self.assigned_template.get("reference"):
                    draft = draft.model_copy(update={"template_reference": LibraryReference.model_validate(reference)})
            await self._template_observation(draft.template_reference, refs)
            creation_receipt = {}
            row = await projects.create_deliverable(self.project_id, draft, idempotency_key=action.idempotency_key,
                enforce_report_policy=True, creation_receipt=creation_receipt, **registered_specimens)
            refs["creation_outcome"] = creation_receipt["outcome"]
            refs.update(deliverable_id=row.deliverable_id, deliverable_kind=row.kind, deliverable_title=row.title, version=row.version, content_hash=row.content_hash)
            page = await linked_draft_page(projects, row)
            refs.update({key: page[key] for key in ("version_id", "report_review") if key in page})
            return page
        if op in {"draft_read", "draft_update"}:
            row = await projects.get_deliverable(action.deliverable_id)
            if row.project_id != self.project_id:
                raise PermissionError("Draft belongs to another project")
            refs.update(deliverable_id=row.deliverable_id, deliverable_kind=row.kind)
            if op == "draft_update":
                current = await projects.get_current_deliverable_version(action.deliverable_id)
                await self._template_observation(current.template_reference, refs)
                row = await projects.update_deliverable(action.deliverable_id, action.draft, idempotency_key=action.idempotency_key,
                                                        enforce_report_policy=True, **registered_specimens)
                refs.update(deliverable_title=row.title, version=row.version, content_hash=row.content_hash)
                page = await linked_draft_page(projects, row)
            else:
                selected = (await projects.get_deliverable_version(row.deliverable_id, action.version_id)
                            if action.version_id else await projects.get_current_deliverable_version(row.deliverable_id))
                if not action.version_id and (selected.version != row.version or (action.offset and action.expected_version is None)):
                    raise NdtConflictError("Re-read the draft from offset zero and use its version_id")
                if action.expected_version is not None and action.expected_version != selected.version:
                    raise NdtConflictError("Draft version does not match expected_version")
                await self._template_observation(selected.template_reference, refs)
                page = await linked_draft_page(projects, row, version=selected, offset=action.offset, max_chars=action.max_chars)
                start = min(page["offset"], page["total_chars"])
                refs["draft_read_range"] = {"start": start, "end": start + len(page["content"]), "total": page["total_chars"]}
                if action.version_id:
                    refs["draft_read_pinned"] = True
            refs.update(deliverable_title=row.title, version=page["version"], content_hash=page["content_hash"])
            refs.update({key: page[key] for key in ("version_id", "report_review") if key in page})
            return page
        if op == "materials_search":
            from deerflow.knowledge import KnowledgeIndexSearchRequest, search_knowledge_index_entries_combined

            result = await asyncio.to_thread(
                search_knowledge_index_entries_combined, KnowledgeIndexSearchRequest(query=action.query, limit=action.limit), user_id=self.owner, include_public=getattr(require_current_user(), "system_role", "user") == "admin"
            )
            return {"source_type": "general_material", "results": result.model_dump(mode="json"), "notice": "普通资料不是已授权标准条款；引用时注明文件和资料范围。"}
        if op == "materials_read":
            if action.scope == "public" and getattr(require_current_user(), "system_role", "user") != "admin":
                raise PermissionError("Public knowledge is available to administrators only")
            from deerflow.knowledge import KnowledgeFileReadRequest, read_knowledge_file_combined

            result = await asyncio.to_thread(read_knowledge_file_combined, KnowledgeFileReadRequest(file_path=action.file_path, offset=action.offset, max_chars=action.max_chars), user_id=self.owner, scope=action.scope)
            if (action.offset and action.expected_hash is None) or (action.expected_hash is not None and action.expected_hash != result.content_hash):
                raise NdtConflictError("Material changed; read again from offset zero")
            refs["material"] = {"file_path": result.file_path, "scope": result.scope}
            return {"source_type": "general_material", **result.model_dump(mode="json", exclude={"resolved_path"})}
        if op in {"delegate", "delegate_temporary"}:
            if self.delegate is None:
                raise PermissionError("Delegation unavailable")
            research_args = {key: getattr(action, key) for key in ("research_id", "research_goals", "output_refs") if getattr(action, key)}
            if op == "delegate_temporary":
                refs.update(expert="temporary", tools=action.tools)
                result = await self.delegate("temporary", action.task, role=action.role, tool_names=action.tools, **research_args, **({"runtime": runtime} if runtime is not None else {}))
                refs["tools"] = result.get("tools", action.tools)
                refs.update({key: result[key] for key in ("research", "web_audit", "web_tool_limits", "delegation_receipt") if key in result})
                return result
            web_enabled = action.allow_web or bool(action.web_research_depth or action.research_id or action.research_goals)
            if action.expert == "ndt-standards-expert":
                refs["standard_check_scope"] = canonical_json_hash([action.task, sorted(action.user_goal_ids)])
            if action.expert == "ndt-standards-expert" and web_enabled and not action.research_id:
                prior = None
                if action.local_check_action_id:
                    async with self.sf() as session:
                        prior = await session.scalar(select(NdtActionRow).where(
                            NdtActionRow.action_id == action.local_check_action_id,
                            NdtActionRow.owner_user_id == self.owner,
                            NdtActionRow.project_id == self.project_id,
                            NdtActionRow.thread_id == self.thread_id,
                            NdtActionRow.operation == "delegate",
                            NdtActionRow.state == "succeeded",
                        ))
                previous = prior.references if prior is not None else {}
                # Before the split, a generic search could increment this counter.
                if (previous.get("expert") != "ndt-standards-expert" or previous.get("web_research_depth") or previous.get("research")
                        or previous.get("allow_web")
                        or previous.get("standard_check_scope") != refs["standard_check_scope"]
                        or previous.get("standard_search_audit_version") != STANDARD_SEARCH_AUDIT_VERSION
                        or not previous.get("standard_search_calls")):
                    local = await self.delegate(
                        "ndt-standards-expert",
                        action.task + "\n联网检索前先完成本地标准证据检索并报告命中与缺口；本轮不要联网。",
                        allow_web=False,
                        **({"runtime": runtime} if runtime is not None else {}),
                    )
                    if (local.get("standard_search_audit_version") != STANDARD_SEARCH_AUDIT_VERSION
                            or not local.get("standard_search_calls")):
                        raise PermissionError("联网前的本地标准证据检索未实际执行")
                    refs.update(
                        automatic_local_check=True,
                        local_standard_search_calls=local.get("standard_search_calls"),
                        local_standard_evidence_count=local.get("standard_evidence_count"),
                        local_standard_generations=local.get("standard_generations"),
                    )
                    if "delegation_receipt" in local:
                        refs["local_check_delegation_receipt"] = local["delegation_receipt"]
            refs.update(
                expert=action.expert,
                allow_web=action.allow_web,
                local_check_action_id=action.local_check_action_id,
                web_research_depth=action.web_research_depth or ("standard" if web_enabled else None),
            )
            review_documents = await self.bind_review_documents(action.review_documents) if action.review_documents else []
            result = await self.delegate(
                action.expert,
                action.task,
                **({"document_acceptance": action.document_acceptance} if action.document_acceptance is not None else {}),
                **({"review_target_ids": action.review_target_ids} if action.review_target_ids else {}),
                **({"review_documents": review_documents} if review_documents else {}),
                **({"write_operations": action.write_operations} if action.write_operations else {}),
                allow_web=action.allow_web,
                web_research_depth=action.web_research_depth,
                **({"stage": "research"} if action.expert == "ndt-standards-expert" and web_enabled and not action.research_id else {}),
                **research_args,
                **({"runtime": runtime} if runtime is not None else {}),
            )
            if action.expert == "ndt-standards-expert":
                refs.update({key: result[key] for key in ("standard_search_audit_version", "standard_search_calls",
                            "standard_evidence_count", "standard_generations", "web_audit", "web_tool_limits") if key in result})
            elif web_enabled:
                refs.update({key: result[key] for key in ("web_audit", "web_tool_limits") if key in result})
            if "research" in result:
                refs["research"] = result["research"]
            if "delegation_receipt" in result:
                refs["delegation_receipt"] = result["delegation_receipt"]
            if action.user_goal_ids and "expert_handoff" in result:
                result = {**result, "expert_handoff": {**result["expert_handoff"], "user_goal_ids": list(action.user_goal_ids)}}
            return result
        if op == "project":
            project = await self.authorize()
            data = project.model_dump(mode="json", include={"project_id", "name", "metadata", "version", "status"})
            inputs = project_registered_inputs(project.metadata)
            data["registered_inputs"] = inputs
            refs["registered_method_origin"] = inputs["method"]["origin"]
            if inputs["method"]["value"] is not None:
                refs["registered_method"] = inputs["method"]["value"]
            return data
        if op == "capabilities":
            capabilities = await self.analysis.capabilities()
            refs["analysis_available"] = capabilities.analysis_available
            return capabilities.model_dump()
        if op == "software_catalog":
            packages = await SoftwareService(self.datasets).list(self.project_id)
            refs["analysis_available"] = self.analysis.capabilities_from_catalog(packages).analysis_available
            if self.software_skills is not None:
                for package in packages:
                    if package["schema_version"] == "ndt-software-package-v2":
                        continue
                    try:
                        self._software_skill(package.get("skill_name"))
                    except ExpertSkillUnavailable as exc:
                        package.update(skill_available=False, skill_blocker=str(exc))
                    else:
                        package["skill_available"] = True
            return packages
        if op == "software_match":
            request = action.request
            if self.conversation_inputs:
                rows = await validate_inputs(self.datasets, self.project_id, self.conversation_inputs)
                if not request.inputs:
                    request = request.model_copy(update={"inputs": [
                        SoftwareInput(dataset_id=row.dataset_id, dataset_version=row.version, raw_sha256=row.raw_sha256,
                                      input_manifest_sha256=row.input_manifest_sha256) for row in rows
                    ]})
            return await SoftwareService(self.datasets).match(self.project_id, request)
        if op == "software_sop":
            result = await SoftwareService(self.datasets).sop(self.project_id, action.software_id, action.software_version, action.package_sha256, action.operation_id)
            refs.update({key: value for key, value in result.items() if key not in {"steps", "parameter_contract"}})
            if self.software_skills is not None and not result.get("plugin_protocol"):
                result["skill_instructions"] = await asyncio.to_thread(
                    self._read_software_skill, result.get("skill_name"), refs, result.get("skill_sha256")
                )
                result["skill_sha256"] = refs["skill_sha256"]
            return result
        if op == "software_preflight":
            request = action.request
            if self.conversation_inputs:
                request = request.model_copy(update={"inputs": [
                    await attached_input(self.datasets, self.project_id, self.conversation_inputs, item, selection=request) for item in request.inputs
                ]})
            result = await SoftwareService(self.datasets).preflight(self.project_id, request)
            refs.update({key: result[key] for key in ("software_id", "software_version", "package_sha256", "operation_id", "operation_version", "sop_version")})
            refs["inputs"] = [item.model_dump(mode="json", exclude={"parameters"}) for item in action.request.inputs]
            if self.software_skills is not None and not result.get("plugin_protocol"):
                await asyncio.to_thread(self._read_software_skill, result.get("skill_name"), refs, result.get("skill_sha256"))
            return result
        if op in {"datasets", "analyses"}:
            reader = self.datasets.list if op == "datasets" else self.analysis.list
            rows = await reader(self.project_id, limit=action.limit, offset=action.offset)
            end = action.offset + len(rows)
            # Keep the service's 100-row cap; probe one row only when this page is full.
            # ponytail: reuse live offset pages; snapshot cursors can prevent shifts during concurrent writes.
            has_more = len(rows) == action.limit and bool(await reader(self.project_id, limit=1, offset=end))
            refs.update(offset=action.offset, limit=action.limit)
            return {
                "items": [dataset_summary(row) if op == "datasets" else row.model_dump() for row in rows],
                "offset": action.offset,
                "limit": action.limit,
                "next_offset": end if has_more else None,
            }
        if op in {"demo_input_check", "demo_calculate", "demo_result_list", "demo_result_read"}:
            service = DemoResultService(self.datasets)
            if op == "demo_result_list":
                items = await service.list(self.project_id, limit=action.limit + 1, offset=action.offset)
                return {"items": [item.model_dump(mode="json", exclude={"dataset_filename"}) for item in items[:action.limit]],
                        "next_offset": action.offset + action.limit if len(items) > action.limit else None}
            if op in {"demo_input_check", "demo_calculate"}:
                request = action.request
                if self.conversation_inputs is not None and not any(
                    (item.dataset_id, item.dataset_version, item.raw_sha256)
                    == (request.dataset_id, request.dataset_version, request.raw_sha256)
                    for item in self.conversation_inputs.inputs
                ):
                    raise AnalysisAdmissionError("attachment_mismatch", blockers=["演示计算必须使用本轮选择的数据集版本。"])
                try:
                    if op == "demo_input_check":
                        return await service.check_input(self.project_id, request)
                    item = await service.calculate(self.project_id, request)
                except (ValueError, DatasetIntegrityError) as exc:
                    refs["effect_status"] = "not_started"
                    raise AnalysisAdmissionError("demo_input_invalid", blockers=[str(exc)]) from exc
            else:
                item = await service.get(self.project_id, action.demo_result_id)
            refs.update(demo_result_id=item.demo_result_id, content_sha256=item.content_sha256,
                        dataset_id=item.dataset_id, dataset_version=item.dataset_version, raw_sha256=item.raw_sha256)
            if item.source_plan_version_id is not None:
                refs["source_plan_version_id"] = item.source_plan_version_id
            summary = item.model_dump(mode="json", exclude={"rows", "dataset_filename"})
            if op == "demo_calculate":
                return summary
            start, end = min(action.offset, len(item.rows)), min(action.offset + action.limit, len(item.rows))
            refs["demo_rows_range"] = {"start": start, "end": end, "total": len(item.rows)}
            report_table = render_demo_result_table(item.model_dump(mode="json"))
            refs["report_table_sha256"] = canonical_json_hash(report_table)
            return {**summary, "rows": [row.model_dump(mode="json") for row in item.rows[start:end]],
                    "report_table_marker": demo_report_table_marker(item.demo_result_id),
                    **({"report_results_markdown": report_table} if start == 0 and end == len(item.rows) else {}),
                    "next_offset": end if end < len(item.rows) else None}
        if op in {"dataset", "wait_parameters"}:
            row = await self.datasets.get(self.project_id, action.dataset_id)
            if row.version != action.expected_version:
                raise NdtConflictError("Dataset changed")
            refs.update(dataset_id=row.dataset_id, dataset_version=row.version, raw_sha256=row.raw_sha256)
            return dataset_summary(row)
        if op == "resume":
            async with self.sf() as session:
                row = await session.scalar(
                    select(NdtActionRow).where(
                        NdtActionRow.action_id == action.action_id, NdtActionRow.owner_user_id == self.owner, NdtActionRow.project_id == self.project_id, NdtActionRow.thread_id == self.thread_id, NdtActionRow.state == "waiting_parameters"
                    )
                )
                if row is None:
                    raise NdtNotFoundError("Wait not found")
                previous = dict(row.references)
            current = await self.datasets.get(self.project_id, previous["dataset_id"])
            refs.update(previous, resumed_from=action.action_id)
            if current.version != previous["dataset_version"] or current.raw_sha256 != previous["raw_sha256"]:
                raise NdtConflictError("Re-read and confirm current Dataset")
            return dataset_summary(current)
        if op == "status":
            row = await self.analysis.status(self.project_id, action.analysis_id)
            refs.update(analysis_id=row.analysis_id, attempt_id=row.attempt.attempt_id if row.attempt else None, recipe_id=row.recipe_id, recipe_version=row.recipe_version)
            return row.model_dump()
        if op == "result":
            wait_seconds = 60 if self.assigned_analysis_id else action.wait_seconds
            if wait_seconds:
                deadline = time.monotonic() + wait_seconds
                while True:
                    status = await self.analysis.status(self.project_id, action.analysis_id)
                    if status.state == "succeeded":
                        break
                    if status.state not in {"queued", "running", "cancel_requested"} or time.monotonic() >= deadline:
                        refs.update(analysis_id=action.analysis_id, analysis_state=status.state, result_id=None, output_sha256=None)
                        return {"analysis_id": action.analysis_id, "state": status.state, "result_id": None, "output_sha256": None}
                    await asyncio.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
            result = await self.analysis.execution(self.project_id, action.analysis_id)
            refs.update(analysis_id=action.analysis_id, result_id=result["result_id"], output_sha256=result["output_sha256"])
            return {key: value for key, value in result.items() if key != "vendor_json"}
        if op in {"analysis_cancel", "analysis_retry"}:
            method = self.analysis.cancel if op == "analysis_cancel" else self.analysis.retry
            requirement = {**self._skill_requirement(refs), "entrypoint": "conversation"} if op == "analysis_retry" else {}
            row = await method(self.project_id, action.analysis_id, AnalysisCancelRequest(expected_revision=action.expected_revision),
                               key=action.idempotency_key, **requirement)
            refs.update(analysis_id=row.analysis_id)
            return row.model_dump()
        if op == "analysis_delete":
            await self.analysis.delete(self.project_id, action.analysis_id, expected_revision=action.expected_revision)
            refs.update(analysis_id=action.analysis_id)
            return {"deleted": True, "analysis_id": action.analysis_id}
        if op == "result_publish":
            if (source := self.assigned_report_source) is not None:
                self._require_report_source_approval()
            row = await self.analysis.publish(
                action.target_project_id,
                NdtAnalysisPublishRequest(source_project_id=self.project_id, analysis_id=action.analysis_id, title=action.title),
                key=action.idempotency_key,
            )
            refs.update(analysis_id=action.analysis_id, published_result_id=row.published_result_id, target_project_id=action.target_project_id)
            if source is not None:
                refs.update(result_id=row.source_result_id, output_sha256=source.output_sha256)
            return row.model_dump(mode="json")
        if op == "submit":
            if self.conversation_inputs:
                request = await attached_input(self.datasets, self.project_id, self.conversation_inputs, action.request, selection=action.request)
                action = action.model_copy(update={"request": request})
            current = await self.datasets.get(self.project_id, action.request.dataset_id)
            if current.version != action.request.dataset_version:
                raise NdtConflictError("Dataset changed")
            refs.update(dataset_id=current.dataset_id, dataset_version=current.version, recipe_id=action.request.recipe_id, recipe_version=action.request.recipe_version)
            row = await self.analysis.submit(self.project_id, action.request, key=action.idempotency_key, entrypoint="conversation", **self._skill_requirement(refs))
            refs["analysis_id"] = row.analysis_id
            return row.model_dump()
        if op in {"search_public_knowledge", "search_private_knowledge"} | STANDARD_SEARCH_OPERATIONS:
            scope = "public" if op in {"search_public_knowledge", "search_public_standards"} else "private"
            result = (await standard_search_candidates(self.owner, scope, action.search) if op in STANDARD_SEARCH_OPERATIONS
                      else await asyncio.to_thread(search_library, self.owner, scope, action.search))
            refs["evidence"] = [row["reference"] for row in result["results"]]
            refs["evidence_statuses"] = {_evidence_key(row["reference"]): _evidence_snapshot(row) for row in result["results"]}
            if op in STANDARD_SEARCH_OPERATIONS:
                refs["evidence_access"] = {_evidence_key(row["reference"]): row["access_sha256"]
                                           for row in result["results"] if row.get("access_sha256")}
                if result.get("pagination_status") != "unavailable":
                    from app.ndt.kb.search_results import candidate_page_receipt

                    if page := candidate_page_receipt(action.search, result):
                        refs["standard_candidate_page"] = page
            if op in STANDARD_SEARCH_OPERATIONS and not isinstance(action.search, StandardSearchPage):
                self.standard_search_calls += 1
                self.standard_evidence_count = max(self.standard_evidence_count, result["count"])
                primary = result.get("generation") or result.get("legacy_generation") or result.get("corpus_generation")
                self.standard_generations[scope] = primary
                for source in ("legacy", "corpus"):
                    generation = result.get(source + "_generation")
                    if generation and generation != primary:
                        self.standard_generations[f"{scope}_{source}"] = generation
            return result
        if op in {"read_public_evidence", "read_private_evidence"} | STANDARD_READ_OPERATIONS:
            scope = "public" if op in {"read_public_evidence", "read_public_standard"} else "private"
            if action.reference.scope != scope:
                raise PermissionError("证据范围与工具不匹配")
            standard_only = op in STANDARD_READ_OPERATIONS
            if action.reference.schema_version == "ndt-material-v1":
                result = await asyncio.to_thread(read_evidence, self.owner, EvidenceRead(reference=action.reference, purpose="external_model"))
                refs.update(evidence=[result["reference"]], evidence_statuses={_evidence_key(result["reference"]): {}})
                return result
            options = {"source_type": "standard" if standard_only else "general"}
            if standard_only and action.include:
                options["include"] = action.include
            if standard_only and action.image_key:
                options["image_key"] = action.image_key
            if standard_only and action.applicability is not None:
                options["applicability"] = action.applicability
            result, evidence_ref_id = await projects.read_and_pin_standard_evidence(self.project_id, action.reference, **options)
            observations = standard_observations(result)
            refs.update(evidence=[item["reference"] for item in observations], evidence_ref_id=evidence_ref_id,
                        evidence_statuses={_evidence_key(item["reference"]): _evidence_snapshot(item) for item in observations})
            access = {_evidence_key(item["reference"]): item["access_sha256"] for item in observations if item.get("access_sha256")}
            if access:
                refs["evidence_access"] = access
            return {**result, "evidence_ref_id": evidence_ref_id}
        if op == PUBLIC_STANDARDS_LOOKUP:
            if not RetrievalConfig.from_environment().enabled:
                raise PermissionError("NDT retrieval is disabled")
            groups = []
            for search in action.searches:
                fields = search.model_dump(exclude_none=True)
                fields.setdefault("statuses", ["current"] if search.valid_on is not None else ["current", "unknown"])
                request = StandardsLookup(**fields)
                result = await asyncio.to_thread(standard_search, self.owner, "public", request)
                groups.append({"query": search.query or search.standard_number, **result})
            hits = [hit for group in groups for hit in group["results"]]
            refs["evidence"] = [hit["reference"] for hit in hits]
            refs["evidence_statuses"] = {_evidence_key(hit["reference"]): _evidence_snapshot(hit) for hit in hits}
            refs["evidence_access"] = {_evidence_key(hit["reference"]): hit["access_sha256"]
                                       for hit in hits if hit.get("access_sha256")}
            return {"groups": groups, "count": len(hits)}
        if op == "search":
            request = action.search.model_copy(update={"purpose": "external_model"})
            result = await asyncio.to_thread(search_standards, self.owner, request)
            refs["evidence"] = [row["reference"] for row in result["results"]]
            refs["evidence_statuses"] = {_evidence_key(row["reference"]): _evidence_snapshot(row) for row in result["results"]}
            self.standard_search_calls += 1
            self.standard_evidence_count = max(self.standard_evidence_count, result["count"])
            self.standard_generations.update(result["generations"])
            return result
        if op == "evidence":
            result, evidence_ref_id = await projects.read_and_pin_standard_evidence(self.project_id, action.reference)
            refs["evidence"] = [result["reference"]]
            refs["evidence_statuses"] = {_evidence_key(result["reference"]): _evidence_snapshot(result)}
            refs["evidence_ref_id"] = evidence_ref_id
            return {**result, "evidence_ref_id": evidence_ref_id}
        if op == "plan":
            refs["steps"] = action.steps
            if action.list_saved:
                rows, next_offset = await self.plan_store.list(limit=action.list_limit, offset=action.list_offset, include_completed=action.include_completed)
                return {"plans": [plan_summary(row) for row in rows], "next_offset": next_offset}
            if action.inspect_plan_id is not None:
                result = await self.plan_store.inspect(action.inspect_plan_id, node_id=action.inspect_node_id,
                    offset=action.inspect_offset, max_chars=action.inspect_max_chars,
                    expected_hash=action.inspect_answer_sha256, expected_revision=action.expected_revision)
                refs.update(plan_id=result["plan_id"], plan_revision=result["revision"])
                return result
            if not action.nodes:
                if action.resume_plan_id is None:
                    return {"steps": action.steps, "human_confirmation_points": ["missing_parameters", "engineering_conclusions", "approve", "finalize"]}

            async def execute_node(node_action):
                return await self.execute(node_action, allowed_operations={"delegate", "delegate_temporary"}, runtime=runtime)

            from app.ndt.approvals import current_approval_runtime
            plan_control = current_approval_runtime.get()
            plan_contract = plan_control.task_contract if plan_control is not None else None
            result = await execute_persisted_plan(
                action,
                store=self.plan_store,
                execute_action=execute_node,
                node_factory=PlanNode.model_validate,
                reviewed_research=getattr(self.delegate, "reviewed_research", None),
                coordination_version=plan_contract["version"] if plan_contract is not None else None,
                contract_ref=plan_control.task_contract_ref if plan_contract is not None else None,
                validate_source=plan_control.validate_plan_input_source if plan_contract is not None else None,
            )
            refs.update(
                plan_id=result["plan_id"],
                plan_revision=result["revision"],
                plan_status=result["status"],
                plan_nodes=[
                    {
                        "node_id": node["node_id"],
                        "state": node["state"],
                        "reason": node["reason"],
                        "action_ids": [attempt["action_id"] for attempt in node.get("attempts", []) if attempt.get("action_id")],
                        "delegation_ids": [attempt["delegation_id"] for attempt in node.get("attempts", []) if attempt.get("delegation_id")],
                    }
                    for node in result["nodes"]
                ],
            )
            return result
        if op == "trace":
            return await self.trace_page(limit=action.limit, cursor=action.cursor)
        raise ValueError("Unsupported NDT operation")

    def knowledge_tools(self):
        def make_tool(operation):
            if operation.startswith("search_"):
                search_type = StandardsLookup | StandardSearchPage if operation in STANDARD_SEARCH_OPERATIONS else GeneralKnowledgeSearch
                if operation in STANDARD_SEARCH_OPERATIONS:
                    description = ("检索标准规程条款候选。范围由工具固定，私人资料只属于当前账号。"
                                   "返回限量预览，按需读取候选 reference 核验原文后再引用。"
                                   "用 search={cursor: next_cursor} 续读本次有限候选集；新查询多目标时须填 goal_id。"
                                   "明确返回分页不可用时，按原目标重新检索。")
                else:
                    description = "检索已启用的模板和一般资料。范围由工具固定，私人资料只属于当前账号。"

                async def invoke(search: search_type, runtime: ToolRuntime = None):
                    result = await self.execute({"operation": operation, "search": search.model_dump(mode="json", exclude_unset=True)}, allowed_operations=KNOWLEDGE_OPERATIONS, runtime=runtime)
                    if operation in STANDARD_SEARCH_OPERATIONS and isinstance(result.get("data"), dict):
                        return {**result, "data": project_standard_search_result(result["data"])}
                    return result
            else:
                async def execute_read(reference, runtime, **options):
                    if isinstance(reference, ToolLibraryReference):
                        reference = reference.bind(str(require_current_user().id))
                    return await self.execute({"operation": operation, "reference": reference.model_dump(mode="json"), **options},
                                              allowed_operations=KNOWLEDGE_OPERATIONS, runtime=runtime)
                if operation in STANDARD_READ_OPERATIONS:
                    description = "读取标准规程原文并绑定项目。可补查 context、tables、formulas、rules、images。用 applicability 核对已知事实和先前读取的连续条件原文。"

                    async def invoke(reference: EvidenceRef | ToolLibraryReference,
                                     include: Annotated[list[StandardSupplement], Field(max_length=5)] | None = None,
                                     image_key: StandardImageKey | None = None,
                                     applicability: StandardApplicabilityRequest | None = None, runtime: ToolRuntime = None):
                        return await execute_read(reference, runtime, include=include, image_key=image_key,
                                                  applicability=applicability.model_dump(mode="json") if applicability is not None else None)
                else:
                    description = "读取已获授权的模板或参考资料并绑定当前项目。原样复制通用资料检索或导航返回的 reference。"

                    async def invoke(reference: ToolLibraryReference | MaterialReference, runtime: ToolRuntime = None):
                        return await execute_read(reference, runtime)
            return StructuredTool.from_function(name=operation, coroutine=invoke, description=description)

        return [make_tool(operation) for operation in sorted(KNOWLEDGE_OPERATIONS)]

    def tool(self, *, allowed_operations=None, legacy_compatibility=False, draft_kind=None):
        if self.permitted_operations is not None:
            allowed_operations = self.permitted_operations if allowed_operations is None else self.permitted_operations & allowed_operations
        if self.expert_role is not None:
            draft_kind = EXPERT_DRAFT_KINDS.get(self.expert_role)
        if self.preview_only:
            allowed_operations = PREVIEW_OPERATIONS if allowed_operations is None else PREVIEW_OPERATIONS & allowed_operations
        allowed_operations = frozenset(allowed_operations) if allowed_operations is not None else None
        if draft_kind not in {None, "plan", "report"}:
            raise ValueError("Unknown assigned draft kind")

        async def execute_scoped(action, runtime: ToolRuntime = None):
            await self.check_action_permissions(action, allowed_operations=allowed_operations, draft_kind=draft_kind)
            result = await self.execute(action, allowed_operations=allowed_operations, runtime=runtime)
            if legacy_compatibility and action.operation == "trace" and result["state"] == "succeeded":
                page = result["data"]
                return {**result, "data": page["items"], "next_cursor": page["next_cursor"]}
            if action.operation == PUBLIC_STANDARDS_LOOKUP:
                if isinstance(result.get("data"), dict):
                    result = {**result, "data": project_standard_lookup_result(result["data"])}
                if runtime is not None and runtime.tool_call_id:
                    return ToolMessage(name="ndt_action", tool_call_id=runtime.tool_call_id,
                                       content=json.dumps(result, ensure_ascii=False), artifact=PUBLIC_STANDARDS_LOOKUP)
            if action.operation == "search" and isinstance(result.get("data"), dict):
                return {**result, "data": project_standard_search_result(result["data"])}
            return result

        return StructuredTool.from_function(
            name="ndt_action",
            description=action_tool_description(allowed_operations, legacy_compatibility),
            args_schema=action_tool_schema(allowed_operations, getattr(self.delegate, "available_tools", None), legacy_compatibility, draft_kind),
            coroutine=execute_scoped,
        )
