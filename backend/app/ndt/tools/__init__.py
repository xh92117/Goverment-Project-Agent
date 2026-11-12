"""Project-bound Agent operations over the same NDT services as HTTP."""

import asyncio
import json
import logging
import time
from copy import copy
from functools import lru_cache, reduce
from operator import or_
from typing import Annotated, Any, Literal, get_args
from uuid import uuid4

from fastapi import HTTPException
from langchain.tools import ToolRuntime
from langchain_core.tools import InjectedToolArg, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.ndt.analysis import AnalysisAdmissionError, AnalysisCancelRequest, AnalysisService, AnalysisSubmitRequest
from app.ndt.conversation_inputs import ConversationInputs, attached_input
from app.ndt.delegation import DelegationExecutionError, DelegationState, InvalidToolSelection, trace_from_runtime
from app.ndt.integrations import WebLookupUnavailable
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.retrieval import read_evidence, search_standards
from app.ndt.kb.schemas import EvidenceRead, EvidenceRef, LibraryReference, StandardsSearch
from app.ndt.models import NdtActionRow, NdtAgentThreadRow
from app.ndt.planning import PlanConflictError, PlanNotFoundError, PlanStore, execute_persisted_plan, plan_summary
from app.ndt.research import ResearchGoalsChanged
from app.ndt.repositories import NdtInvalidResultReference, NdtReportValidationError
from app.ndt.reports import report_delivery_summary, report_recovery, review_stored_report
from app.ndt.roles import EXPERT_OPERATIONS, READ_ONLY_OPERATIONS, ExpertName
from app.ndt.schemas import NdtAnalysisPublishRequest, NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.services import NdtConflictError, NdtNotFoundError
from app.ndt.software import SoftwarePreflightRequest, SoftwareService
from deerflow.runtime.user_context import require_current_user

TOOL_VERSION = "ndt-tools-v3"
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
    if reference.get("schema_version") == "ndt-library-v2":
        return ":".join(str(reference.get(field, "")) for field in (
            "scope", "generation", "document_id", "anchor", "context_start", "context_end",
        ))
    return ":".join(reference[field] for field in ("scope", "generation", "clause_id"))


def _evidence_snapshot(evidence):
    status = evidence["current_status"]
    if evidence["reference"]["scope"] == "public":
        # Reset cached model context when its public excerpt is no longer the allowed one.
        return {**status, "excerpt_sha256": canonical_json_hash(evidence["content"])}
    return status


class EvidenceContextInvalid(PermissionError):
    """Previously supplied evidence requires a fresh model context."""

    def __init__(self, action_ids):
        super().__init__("Historical evidence is no longer available for model use")
        self.action_ids = action_ids


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReadInput(StrictInput):
    operation: Literal["project", "capabilities", "trace", "deliverables", "published_results", "software_catalog"]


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


class DraftReadInput(StrictInput):
    operation: Literal["draft_read"]
    deliverable_id: str = Field(min_length=1, max_length=64)
    offset: int = Field(default=0, ge=0)
    max_chars: int = Field(default=8000, ge=1, le=10000)
    expected_version: int | None = Field(default=None, ge=1, description="Use the first page's version for subsequent pages")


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


class EvidenceInput(StrictInput):
    operation: Literal["evidence"]
    reference: EvidenceRef | LibraryReference


class ResumeInput(StrictInput):
    operation: Literal["resume"]
    action_id: str = Field(min_length=1, max_length=64)


class PlanNode(StrictInput):
    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    worker: ExpertName | Literal["temporary"]
    task: str = Field(min_length=1, max_length=7000, description="Only work required by the user's original request and necessary verification; exclude optional extensions.")
    depends_on: list[str] = Field(default_factory=list, max_length=11)
    acceptance: Literal["delivery", "tool_executed", "ndt_action_verified", "analysis_succeeded"] = Field(
        default="delivery",
        description="delivery and tool_executed require lead review; ndt_action_verified checks named NDT operations; analysis_succeeded requires an accepted analysis result ID and output hash.",
    )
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
        if self.worker == "temporary":
            if not self.role:
                raise ValueError("A temporary plan node requires role")
            if self.allow_web or self.web_research_depth is not None:
                raise ValueError("Temporary plan nodes receive web capability through tools, not allow_web or web_research_depth")
        elif self.role is not None or self.tools:
            raise ValueError("Fixed expert plan nodes do not accept role or tools")
        if self.worker not in {"temporary", "ndt-policy-expert"} and not self.allow_web and (self.web_research_depth is not None or self.research_goals):
            raise ValueError("Fixed expert web research requires allow_web")
        if self.research_goals and self.worker == "temporary" and not {"web_search", "web_fetch"}.intersection(self.tools):
            raise ValueError("Temporary research goals require an assigned web tool")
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
        elif self.required_operations:
            raise ValueError("required_operations is only valid for ndt_action_verified or analysis_succeeded")
        return self


class PlanReview(StrictInput):
    node_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")
    answer_sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    note: str = Field(min_length=10, max_length=1000, pattern=r"\S")


class PlanInput(StrictInput):
    operation: Literal["plan"]
    steps: list[Literal["standards", "policy", "plan", "analysis", "report", "quality_review", "temporary"]] = Field(default_factory=list, max_length=7)
    nodes: list[PlanNode] = Field(default_factory=list, max_length=12)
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
    resume_instruction: str | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def validate_plan(self):
        if sum((bool(self.steps), bool(self.nodes), self.list_saved, self.inspect_plan_id is not None, self.resume_plan_id is not None)) != 1:
            raise ValueError("Provide legacy steps, executable nodes, list_saved, inspect_plan_id, or resume_plan_id")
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
            return self
        if (self.expected_revision is not None and self.inspect_plan_id is None) or self.retry_nodes is not None or self.reviewed_nodes or self.resume_instruction is not None:
            raise ValueError("Plan resume fields require resume_plan_id")
        if not self.nodes:
            return self
        node_ids = [node.node_id for node in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("Plan node IDs must be unique")
        known = set(node_ids)
        dependencies = {}
        for node in self.nodes:
            if node.node_id in node.depends_on or len(node.depends_on) != len(set(node.depends_on)):
                raise ValueError("Plan dependencies must be unique and cannot reference the same node")
            if set(node.depends_on) - known:
                raise ValueError("Plan dependency references an unknown node")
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
    research_id: str | None = Field(default=None, min_length=1, max_length=64, description="Continue a web research task returned in this same run; preserves evidence and cumulative budget")
    research_goals: list[Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")]] = Field(
        default_factory=list, max_length=8,
        description="Only questions required to answer the user's original request, including necessary verification. Preserve explicitly requested comprehensive scope, but never add optional background or advice. On continuation omit this field to preserve the original goals; put the next strategy in task.",
    )


class DelegateInput(ResearchDelegateInput):
    operation: Literal["delegate"]
    expert: ExpertName
    task: str = Field(min_length=1, max_length=12000, description="Original requested work, necessary context and verification; do not add unsolicited deliverables or research topics.")
    allow_web: bool = Field(default=False, description="Authorize public web lookup for this fixed expert's task. Policy experts have web access by default; standards experts must first complete the local evidence review.")
    local_check_action_id: str | None = Field(default=None, min_length=1, max_length=64, description="Optional completed local standards review action; when omitted or unusable, the service runs the local review before web lookup")
    web_research_depth: Literal["focused", "standard", "broad"] | None = Field(
        default=None,
        description=(
            "For authorized fixed-expert web work, choose an initial batch size, renewable within the run budget: "
            "focused for an exact known source, standard for normal discovery, broad for cross-category research. "
            "Omitted web work defaults to standard."
        ),
    )


class TemporaryDelegateInput(ResearchDelegateInput):
    operation: Literal["delegate_temporary"]
    role: str = Field(min_length=1, max_length=200, description="Role derived from this user's task, not a fixed expert name")
    task: str = Field(min_length=1, max_length=12000, description=(
        "Original goal, necessary inputs, minimum sufficient deliverable and stopping condition decided by the lead; "
        "expand only for required dependencies or material risks, never optional extensions or the whole conversation"
    ))
    tools: list[str] = Field(
        default_factory=list, max_length=16,
        description="Required names from the current temporary-worker catalog. Empty starts a text-only task; with research_id it reuses that task's authorized tools within the same scope and role.",
    )


ACTION_TYPES = (
    ReadInput,
    PaginatedReadInput,
    SoftwareSopInput,
    SoftwarePreflightInput,
    DatasetInput,
    StatusInput,
    AnalysisControlInput,
    AnalysisDeleteInput,
    AnalysisPublishInput,
    SearchInput,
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
def action_tool_schema(allowed_operations, temporary_tool_names=None):
    """Expose only executable operations; dispatch also checks the permission."""
    if allowed_operations is None and temporary_tool_names is None:
        return ActionToolInput
    models = []
    for model in ACTION_TYPES:
        operations = set(get_args(model.model_fields["operation"].annotation))
        if allowed_operations is not None:
            operations &= allowed_operations
        if operations:
            fields = {"operation": (Literal[tuple(sorted(operations))], ...)}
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


def action_tool_description(allowed_operations):
    operations = allowed_operations if allowed_operations is not None else {op for model in ACTION_TYPES for op in get_args(model.model_fields["operation"].annotation)}
    parts = ["Authorized NDT operations: " + ", ".join(sorted(operations)) + "."]
    if "delegate" in operations:
        parts.append(
            "Delegate domain work to a fixed expert with expert and task; send only necessary context and resource IDs. "
            "For standards, first review the local evidence result and retain its action_id. "
            "Set allow_web=true when a fixed expert needs public web lookup; policy experts have it by default. "
            "For standards, reuse local_check_action_id when available; otherwise the service first runs the required local standards review automatically. "
            "For authorized web work, web_research_depth chooses the initial batch size, not the total research allowance. "
            "A completed worker does not prove that standards were found."
        )
    if "delegate_temporary" in operations:
        parts.append(
            "For work outside the fixed experts, derive role, task and minimal tools from the user's needs and current worker catalog. "
            "The lead chooses depth from required outcomes, dependencies and material risks. Include the minimum sufficient answer and stopping condition in task; simple requests normally need one bounded delegation, not a multi-node plan. "
            "Every distinct assignment creates a fresh context; an identical assignment in the same run may reuse its verified executor result."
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
            "Use delivery only for tool-free text work; tool_executed with exact required_tools when external calls must return successful results; both stop for explicit lead review before downstream use. "
            "ndt_action_verified with exact required_operations for project reads or writes, and analysis_succeeded with required_operations=['result'] for a completed accepted analysis result. "
            "A successful submit only queues an analysis; place an analysis_succeeded node before any node that needs its result, and call result(wait_seconds=60) to wait briefly for completion. "
            "Split work into dependent nodes instead of mixing acceptance modes in one node. "
            "Keep text handoffs concise; long business outputs should be saved by the responsible expert and passed downstream through audited output references. "
            "Web research can continue under the same research_id within max_attempts, but evidence review remains a lead-agent gate. Legacy steps only records a plan and does not execute it. "
            "When a saved plan is not completed, resume it with resume_plan_id and its latest expected_revision; "
            "after inspecting a review_required node, pass reviewed_nodes with its node_id, exact answer_sha256 and a concrete review note, "
            "or use retry_nodes to rerun it. "
            "Completed nodes are immutable and reused, while unfinished downstream nodes are released after their selected dependency succeeds."
        )
    if "search" in operations:
        parts.append("Use search/evidence for licensed standards, materials_search/materials_read for ordinary documents; verify sources before claiming requirements.")
    if operations & {"datasets", "analyses"}:
        parts.append(
            "datasets/analyses return items, offset, limit and next_offset. Follow next_offset until null before claiming a complete list or that a record is absent; stop earlier when the requested record is found. "
            "These are live lists: restart at offset 0 if records are added or deleted during discovery."
        )
    if "draft_read" in operations:
        parts.append("For draft_read/materials_read, follow next_offset until null before a complete review; pin expected_version/expected_hash from the first page.")
    if "draft_create" in operations:
        parts.append("draft_create saves supplied text; draft_update requires the current expected_version. Report actual IDs and versions only after success. published_result_ids accepts only published_results.published_result_id, never result_id or analysis_id; report missing publication instead of substituting an ID.")
    if "wait_parameters" in operations:
        parts.append("Persist wait_parameters before returning blocking questions to the orchestrator; resume revalidates the recorded input version.")
    if "software_catalog" in operations:
        parts.append("Discover registered software with software_catalog; read the exact software_sop version, then software_preflight. Registration and preflight do not execute native software.")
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


async def linked_draft_page(projects, row, *, offset=0, max_chars=8000):
    current = await projects.get_current_deliverable_version(row.deliverable_id)
    if current.version != row.version:
        raise NdtConflictError("Current draft version is unavailable")
    return {
        **draft_page(row, offset=offset, max_chars=max_chars),
        "version_id": current.version_id,
        "analysis_result_ids": current.analysis_result_ids,
        "published_result_ids": current.published_result_ids,
        "source_plan_version_id": current.source_plan_version_id,
        "evidence_ref_ids": current.evidence_ref_ids,
        "project_facts_snapshot": current.project_facts_snapshot,
        "analysis_lineage": current.analysis_lineage,
        "published_result_lineage": current.published_result_lineage,
        "revalidation_reasons": current.revalidation_reasons,
        **({"report_review": review_stored_report(current)} if row.kind == "report" else {}),
    }


class NdtTools:
    def __init__(self, datasets, session_factory, *, thread_id: str, project_id: str, conversation_inputs: ConversationInputs | None = None):
        self.datasets = datasets
        self.sf = session_factory
        self.owner = datasets.owner
        self.thread_id = thread_id
        self.project_id = project_id
        self.analysis = AnalysisService(datasets)
        self.conversation_inputs = conversation_inputs
        self.delegate = None
        self.invalidated_actions: set[str] = set()
        self._delegation_state = DelegationState()
        self.standard_search_calls = 0
        self.standard_evidence_count = 0
        self.standard_generations: dict[str, str | None] = {}
        self.plan_store = PlanStore(session_factory, owner=self.owner, thread_id=thread_id, project_id=project_id)

    async def authorize(self):
        if str(require_current_user().id) != self.owner:
            raise PermissionError("NDT identity mismatch")
        return await self.datasets.projects.get_project(self.project_id)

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

    async def trace(self):
        async with self.sf() as session:
            rows = (
                await session.scalars(
                    select(NdtActionRow)
                    .where(NdtActionRow.owner_user_id == self.owner, NdtActionRow.project_id == self.project_id, NdtActionRow.thread_id == self.thread_id)
                    .order_by(NdtActionRow.created_at.desc(), NdtActionRow.action_id)
                    .limit(100)
                )
            ).all()
            return [{key: getattr(row, key) for key in ("action_id", "operation", "tool_version", "state", "references", "error_code", "elapsed_ms")} for row in rows]

    async def revalidate_evidence(self):
        """Reject historical context when evidence access or observed status changes."""
        await self.authorize()
        async with self.sf() as session:
            rows = await session.execute(
                select(NdtActionRow.action_id, NdtActionRow.references).where(
                    NdtActionRow.owner_user_id == self.owner,
                    NdtActionRow.project_id == self.project_id,
                    NdtActionRow.thread_id == self.thread_id,
                    NdtActionRow.state == "succeeded",
                    NdtActionRow.operation.in_(["search", "evidence"]),
                    NdtActionRow.action_id.not_in(self.invalidated_actions),
                )
            )
            rows = rows.all()
        current_statuses = {}
        try:
            for _, refs in rows:
                for reference in refs.get("evidence", []):
                    key = _evidence_key(reference)
                    if key not in current_statuses:
                        evidence = await asyncio.to_thread(read_evidence, self.owner, EvidenceRead(reference=reference, purpose="external_model"))
                        current_statuses[key] = _evidence_snapshot(evidence)
                    # Compare every observation, even when another action read the same clause.
                    # Legacy actions without a snapshot require a one-time context reset too.
                    if refs.get("evidence_statuses", {}).get(key) != current_statuses[key]:
                        raise ValueError("Evidence status requires a fresh model context")
        except (PermissionError, KeyError, FileNotFoundError, ValueError) as exc:
            # These actions will be excluded only together with a checkpoint context reset.
            raise EvidenceContextInvalid([action_id for action_id, _ in rows]) from exc

    async def approval_binding(self, action):
        """Read current domain versions before approving or replaying an effect."""
        action = ActionInput(action=action).action
        project = await self.authorize()
        binding = {"project_version": project.version, "display": [project.name]}
        body = action.model_dump(mode="json")
        dataset_id = body.get("dataset_id") or (body.get("request") or {}).get("dataset_id")
        if dataset_id:
            dataset = await self.datasets.get(self.project_id, dataset_id)
            binding["dataset"] = {"id": dataset.dataset_id, "version": dataset.version, "raw_sha256": dataset.raw_sha256}
            binding["display"].append("当前版本的检测数据")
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
        # A phase grant never broadens submitted data, software, parameters or
        # expected versions. Draft content may evolve only for the same version.
        binding["request_scope"] = {key: value for key, value in body.items()
            if key not in {"operation", "idempotency_key", "draft", "title"}}
        if "draft" in body:
            binding["draft_scope"] = {key: value for key, value in body["draft"].items() if key != "content"}
        return binding

    async def reconcile_approval_call(self, action, call_id, *, runtime=None):
        from app.ndt.approvals import digest
        await self.authorize()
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
        mutating = row.operation not in READ_ONLY_OPERATIONS | {"delegate", "delegate_temporary", "plan", "wait_parameters"}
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
                if saved_hash is None and action.operation not in READ_ONLY_OPERATIONS | {"delegate", "delegate_temporary", "plan", "wait_parameters"}:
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

    async def preflight_report(self, action):
        """Return only confirmed input failures; unavailable checks fail closed."""
        action = ActionInput(action=action).action
        await self.authorize()
        try:
            await self.datasets.projects.preflight_report(self.project_id, action.draft,
                idempotency_key=action.idempotency_key, deliverable_id=getattr(action, "deliverable_id", None))
        except (NdtInvalidResultReference, NdtReportValidationError) as exc:
            return exc
        return None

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
            if allowed_operations is not None and action.operation not in allowed_operations:
                raise PermissionError("Operation is not available to this NDT expert")
            trace = trace_from_runtime(runtime)
            if trace is not None and (replay["state"] != "succeeded" or
                    replay["data"]["references"].get("action_arguments_sha256") == arguments_hash):
                trace.record(action_id=action_id, operation=action.operation, state=replay["state"], error_code=replay["error_code"],
                    references=replay["data"]["references"], elapsed_ms=replay["data"]["elapsed_ms"] or 0)
            return replay
        references = {"action_arguments_sha256": arguments_hash}
        mutating = action.operation not in READ_ONLY_OPERATIONS | {"delegate", "delegate_temporary", "plan", "wait_parameters"}
        if mutating:
            self._delegation_state.begin_mutation()
        replayed_final = None
        state, error = "succeeded", None
        try:
            if allowed_operations is not None and action.operation not in allowed_operations:
                raise PermissionError("Operation is not available to this NDT expert")
            if preflight_error is not None:
                # Server-only rejection: reuse durable action identity, replay and audit;
                # never dispatch the proposed business write without authorization.
                references.update(deliverable_kind="report", deliverable_id=getattr(action, "deliverable_id", None), report_preflight=True)
                raise preflight_error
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
        except NdtConflictError:
            state, error, result = "failed", "stale_version", None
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
        except ResearchGoalsChanged as exc:
            state, error, result = "failed", "research_goals_changed", {"message": str(exc)}
        except DelegationExecutionError as exc:
            state, error, result = "failed", "tool_failed", None
            references["delegation_receipt"] = exc.receipt
        except InvalidToolSelection as exc:
            state, error, result = "failed", "permission_denied", exc.data
        except PermissionError:
            state, error, result = "failed", "permission_denied", None
        except AnalysisAdmissionError as exc:
            state, error, result = "blocked", exc.code, {"blockers": exc.blockers}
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
        return output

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
        reviewed = await self.review_report_delivery({"delegation_receipt": {"actions": actions}})
        return reviewed.get("report_delivery")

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
                version = await self.datasets.projects.get_current_deliverable_version(deliverable_id)
                review = review_stored_report(version)
                if (version.version != refs.get("version") or version.content_hash != refs.get("content_hash")
                        or (refs.get("version_id") and version.version_id != refs["version_id"])):
                    review = {**review, "status": "needs_revision", "issues": [*review["issues"], "saved_version_changed"]}
            except Exception:
                # Reading failed after a possible write: never retry that write.
                review = {"status": "needs_revision", "source": "unavailable", "issues": ["report_review_unavailable"]}
            reports[deliverable_id] = {**review, "deliverable_id": deliverable_id}
            if action.get("operation") in {"draft_create", "draft_update"} and review["status"] == "passed":
                rejected.pop(deliverable_id, None)
                if action["operation"] == "draft_create":
                    rejected.pop(None, None)
        reviews = [*reports.values(), *rejected.values(), *unknown_writes]
        if not reviews:
            return response
        delivery = {"status": "needs_revision" if any(r["status"] != "passed" for r in reviews) else "passed",
                    "write_attempted": write_attempted, "reviews": reviews, "summary": report_delivery_summary(reviews)}
        delivery["recovery"] = report_recovery(reviews, repair_attempts=max(failed_repairs.values(), default=0))
        if delivery["status"] != "passed":
            delivery["summary"] += "\n" + delivery["recovery"]["instruction"]
        return {**response, "report_delivery": delivery,
                **({"answer": delivery["summary"]} if write_attempted or delivery["status"] != "passed" else {})}

    async def dispatch(self, action, refs, *, runtime=None):
        op = action.operation
        projects = self.datasets.projects
        if op == "deliverables":
            return [row.model_dump(mode="json", exclude={"content"}) for row in await projects.list_deliverables(self.project_id)]
        if op == "published_results":
            return [row.model_dump(mode="json") for row in await projects.list_published_results(self.project_id)]
        if op == "draft_create":
            refs["deliverable_kind"] = action.draft.kind
            row = await projects.create_deliverable(self.project_id, action.draft, idempotency_key=action.idempotency_key, enforce_report_policy=True)
            refs.update(deliverable_id=row.deliverable_id, deliverable_kind=row.kind, version=row.version, content_hash=row.content_hash)
            page = await linked_draft_page(projects, row)
            refs.update({key: page[key] for key in ("version_id", "report_review") if key in page})
            return page
        if op in {"draft_read", "draft_update"}:
            row = await projects.get_deliverable(action.deliverable_id)
            if row.project_id != self.project_id:
                raise PermissionError("Draft belongs to another project")
            refs.update(deliverable_id=row.deliverable_id, deliverable_kind=row.kind)
            if op == "draft_update":
                row = await projects.update_deliverable(action.deliverable_id, action.draft, idempotency_key=action.idempotency_key, enforce_report_policy=True)
            elif (action.offset and action.expected_version is None) or (action.expected_version is not None and action.expected_version != row.version):
                raise NdtConflictError("Re-read the draft from offset zero with its current version")
            refs.update(deliverable_id=row.deliverable_id, deliverable_kind=row.kind, version=row.version, content_hash=row.content_hash)
            page = await linked_draft_page(projects, row, **({"offset": action.offset, "max_chars": action.max_chars} if op == "draft_read" else {}))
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
            research_args = {key: getattr(action, key) for key in ("research_id", "research_goals") if getattr(action, key)}
            if op == "delegate_temporary":
                refs.update(expert="temporary", tools=action.tools)
                result = await self.delegate("temporary", action.task, role=action.role, tool_names=action.tools, **research_args, **({"runtime": runtime} if runtime is not None else {}))
                refs["tools"] = result.get("tools", action.tools)
                refs.update({key: result[key] for key in ("research", "web_audit", "web_tool_limits", "delegation_receipt") if key in result})
                return result
            web_enabled = action.expert == "ndt-policy-expert" or action.allow_web
            if action.web_research_depth is not None and not web_enabled:
                raise PermissionError("web_research_depth requires an authorized web-enabled delegation")
            if action.expert == "ndt-standards-expert" and action.allow_web and not action.research_id:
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
                if previous.get("expert") != "ndt-standards-expert" or previous.get("allow_web") or not previous.get("standard_search_calls"):
                    local = await self.delegate(
                        "ndt-standards-expert",
                        action.task + "\n联网检索前先完成本地标准证据检索并报告命中与缺口；本轮不要联网。",
                        allow_web=False,
                        **({"runtime": runtime} if runtime is not None else {}),
                    )
                    if not local.get("standard_search_calls"):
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
            result = await self.delegate(
                action.expert,
                action.task,
                allow_web=action.allow_web,
                web_research_depth=action.web_research_depth,
                **research_args,
                **({"runtime": runtime} if runtime is not None else {}),
            )
            if action.expert == "ndt-standards-expert":
                refs.update({key: result[key] for key in ("standard_search_calls", "standard_evidence_count", "standard_generations", "web_audit", "web_tool_limits") if key in result})
            elif web_enabled:
                refs.update({key: result[key] for key in ("web_audit", "web_tool_limits") if key in result})
            if "research" in result:
                refs["research"] = result["research"]
            if "delegation_receipt" in result:
                refs["delegation_receipt"] = result["delegation_receipt"]
            return result
        if op == "project":
            project = await self.authorize()
            return project.model_dump(mode="json", include={"project_id", "name", "metadata", "version", "status"})
        if op == "capabilities":
            return (await self.analysis.capabilities()).model_dump()
        if op == "software_catalog":
            return await SoftwareService(self.datasets).list(self.project_id)
        if op == "software_sop":
            result = await SoftwareService(self.datasets).sop(self.project_id, action.software_id, action.software_version, action.package_sha256, action.operation_id)
            refs.update({key: value for key, value in result.items() if key != "steps"})
            return result
        if op == "software_preflight":
            request = action.request
            if self.conversation_inputs:
                request = request.model_copy(update={"inputs": [await attached_input(self.datasets, self.project_id, self.conversation_inputs, item) for item in request.inputs]})
            result = await SoftwareService(self.datasets).preflight(self.project_id, request)
            refs.update({key: result[key] for key in ("software_id", "software_version", "package_sha256", "operation_id", "operation_version", "sop_version")})
            refs["inputs"] = [item.model_dump(mode="json", exclude={"parameters"}) for item in action.request.inputs]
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
            if action.wait_seconds:
                deadline = time.monotonic() + action.wait_seconds
                while True:
                    status = await self.analysis.status(self.project_id, action.analysis_id)
                    if status.state == "succeeded":
                        break
                    if status.state not in {"queued", "running", "cancel_requested"} or time.monotonic() >= deadline:
                        refs.update(analysis_id=action.analysis_id, result_id=None, output_sha256=None)
                        return {"analysis_id": action.analysis_id, "state": status.state, "result_id": None, "output_sha256": None}
                    await asyncio.sleep(min(2.0, max(0.0, deadline - time.monotonic())))
            result = await self.analysis.execution(self.project_id, action.analysis_id)
            refs.update(analysis_id=action.analysis_id, result_id=result["result_id"], output_sha256=result["output_sha256"])
            return {key: value for key, value in result.items() if key != "vendor_json"}
        if op in {"analysis_cancel", "analysis_retry"}:
            method = self.analysis.cancel if op == "analysis_cancel" else self.analysis.retry
            row = await method(self.project_id, action.analysis_id, AnalysisCancelRequest(expected_revision=action.expected_revision), key=action.idempotency_key)
            refs.update(analysis_id=row.analysis_id)
            return row.model_dump()
        if op == "analysis_delete":
            await self.analysis.delete(self.project_id, action.analysis_id, expected_revision=action.expected_revision)
            refs.update(analysis_id=action.analysis_id)
            return {"deleted": True, "analysis_id": action.analysis_id}
        if op == "result_publish":
            row = await self.analysis.publish(
                action.target_project_id,
                NdtAnalysisPublishRequest(source_project_id=self.project_id, analysis_id=action.analysis_id, title=action.title),
                key=action.idempotency_key,
            )
            refs.update(analysis_id=action.analysis_id, published_result_id=row.published_result_id, target_project_id=action.target_project_id)
            return row.model_dump(mode="json")
        if op == "submit":
            if self.conversation_inputs:
                request = await attached_input(self.datasets, self.project_id, self.conversation_inputs, action.request)
                action = action.model_copy(update={"request": request})
            current = await self.datasets.get(self.project_id, action.request.dataset_id)
            if current.version != action.request.dataset_version:
                raise NdtConflictError("Dataset changed")
            refs.update(dataset_id=current.dataset_id, dataset_version=current.version, recipe_id=action.request.recipe_id, recipe_version=action.request.recipe_version)
            row = await self.analysis.submit(self.project_id, action.request, key=action.idempotency_key)
            refs["analysis_id"] = row.analysis_id
            return row.model_dump()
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

            result = await execute_persisted_plan(
                action,
                store=self.plan_store,
                execute_action=execute_node,
                node_factory=PlanNode.model_validate,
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
                        "action_ids": [attempt["action_id"] for attempt in node["attempts"] if attempt["action_id"]],
                        "delegation_ids": [attempt["delegation_id"] for attempt in node["attempts"] if attempt["delegation_id"]],
                    }
                    for node in result["nodes"]
                ],
            )
            return result
        if op == "trace":
            return await self.trace()
        raise ValueError("Unsupported NDT operation")

    def tool(self, *, allowed_operations=None):
        allowed_operations = frozenset(allowed_operations) if allowed_operations is not None else None

        async def execute_scoped(action, runtime: ToolRuntime = None):
            return await self.execute(action, allowed_operations=allowed_operations, runtime=runtime)

        return StructuredTool.from_function(
            name="ndt_action",
            description=action_tool_description(allowed_operations),
            args_schema=action_tool_schema(allowed_operations, getattr(self.delegate, "available_tools", None)),
            coroutine=execute_scoped,
        )
