"""Strict inputs and replay contracts shared by the NDT tool adapters."""

from datetime import date
from functools import reduce
from operator import or_
from typing import Annotated, Any, Literal, get_args

from langchain_core.tools import InjectedToolArg
from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.ndt.analysis import AnalysisSubmitRequest
from app.ndt.conversation_inputs import DatasetAttachment
from app.ndt.demo_results import DemoCalculateRequest, DemoObservationInput
from app.ndt.kb.applicability import StandardApplicabilityRequest
from app.ndt.kb.library_schemas import GeneralKnowledgeSearch, LibraryReference
from app.ndt.kb.schemas import EvidenceRef, MaterialReference, StandardImageKey, StandardSearchPage, StandardsLookup, StandardsSearch, StandardSupplement
from app.ndt.plan_handoff import PlanInputReview, PlanResumeInput
from app.ndt.report_sources import ReportAnalysisSource
from app.ndt.result_refs import ResultRef
from app.ndt.roles import EXPERT_DRAFT_KINDS, EXPERT_OPERATIONS, EXPERT_OPERATIONS_BY_ROLE, PUBLIC_STANDARDS_LOOKUP, READ_ONLY_OPERATIONS, ExpertName
from app.ndt.schemas import NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.services import NdtConflictError
from app.ndt.software import SoftwareMatchRequest, SoftwarePreflightRequest
from deerflow.tools.ndt_protocol import EXPERT_NAMES, EXPERT_TOOLS

_REPLAY_READS = frozenset({"search", "evidence", "materials_search", "materials_read", PUBLIC_STANDARDS_LOOKUP})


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


class PlanNodeFields(StrictInput):
    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    worker: ExpertName | Literal["temporary"]
    user_goal_ids: UserGoalIds = Field(default_factory=list, exclude_if=lambda ids: not ids)
    task: str = Field(min_length=1, max_length=7000, description="Only work required by the user's original request and necessary verification; exclude optional extensions.")
    worker_step_offset: SkipJsonSchema[int | None] = Field(default=None, gt=0, exclude_if=lambda value: value is None)
    depends_on: list[str] = Field(default_factory=list, max_length=11)
    required_dependency_reads: list[str] = Field(default_factory=list, max_length=11, exclude_if=lambda values: not values,
        description="Direct dependency node IDs whose full reviewed answers must be read before this node uses business tools. Each listed upstream node must set review_answer=true.")
    document_acceptance: SkipJsonSchema[PlanDocumentAcceptance | None] = Field(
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
    required_operations: list[str] = Field(default_factory=list, max_length=8,
        description="Public tool names required for this worker to succeed.")
    max_attempts: int = Field(default=2, ge=1, le=3)
    role: str | None = Field(default=None, min_length=1, max_length=200)
    tools: list[str] = Field(default_factory=list, max_length=16)
    allow_web: bool = False
    web_research_depth: Literal["focused", "standard", "broad"] | None = None
    research_goals: list[Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")]] = Field(default_factory=list, max_length=8, description="Required questions from the user's original request only; include its full explicit scope, never optional extensions.")


class PlanNode(PlanNodeFields):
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
            if "ndt_action" in self.tools or set(self.tools).intersection(EXPERT_TOOLS):
                raise ValueError("tool_executed cannot mix ndt_action; split the work into plan nodes")
            if self.worker != "temporary" or set(self.required_tools) - set(self.tools):
                raise ValueError("required_tools must be assigned to the temporary worker")
        elif self.required_tools:
            raise ValueError("required_tools is only valid for tool_executed")
        if self.acceptance == "analysis_succeeded":
            if self.worker != "ndt-data-analyst" or self.required_operations != ["result"]:
                raise ValueError("analysis_succeeded requires ndt-data-analyst and required_operations=['get_analysis_result']")
        elif self.acceptance == "ndt_action_verified":
            # Persisted plan nodes may still refer to pre-migration reads.
            required = set(self.required_operations) - (_REPLAY_READS - {PUBLIC_STANDARDS_LOOKUP})
            if not self.required_operations or required - (EXPERT_OPERATIONS - {"wait_parameters"}):
                raise ValueError("ndt_action_verified requires valid required_operations")
            if self.worker == "temporary" and self.tools != ["ndt_action"]:
                names = {EXPERT_NAMES.get(op, op) for op in self.required_operations}
                if names != set(self.tools):
                    raise ValueError("Temporary project tools must match the required operations")
            if self.worker in {"temporary", "ndt-quality-reviewer"} and required - READ_ONLY_OPERATIONS:
                raise ValueError("This worker cannot satisfy mutating required_operations")
            if self.worker != "temporary" and required - EXPERT_OPERATIONS_BY_ROLE[self.worker]:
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
        description="For a new explicit plan only: adopt an already completed delegation after reading its entire signed ResultRef and reviewing it against this node. Supply the original delegation tool_call_id and a substantive review note; never copy result text or invent completion.")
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
    document_acceptance: SkipJsonSchema[PlanDocumentAcceptance | None] = Field(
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
    ResumeInput,
    PlanInput,
    SubmitInput,
    DelegateInput,
    TemporaryDelegateInput,
    DraftReadInput,
    DraftCreateInput,
    DraftUpdateInput,
)


# Historical Python clients can still decode their original command bodies.
_REPLAY_TYPES = (SearchInput, PublicStandardsLookupInput, EvidenceInput, MaterialsSearchInput, MaterialsReadInput)
_OPERATION_MODELS = {op: model for model in ACTION_TYPES for op in get_args(model.model_fields["operation"].annotation)}


class ActionInput(StrictInput):
    action: Annotated[
        reduce(or_, ACTION_TYPES + _REPLAY_TYPES),
        Field(discriminator="operation"),
    ]


class ActionToolInput(ActionInput):
    # The strict public action schema stays unchanged; only ToolNode injects this.
    runtime: Annotated[Any, InjectedToolArg] = None
