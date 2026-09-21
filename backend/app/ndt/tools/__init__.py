"""Project-bound Agent operations over the same NDT services as HTTP."""

import asyncio
import logging
import time
from functools import lru_cache, reduce
from operator import or_
from typing import Annotated, Any, Literal, get_args
from uuid import uuid4

from fastapi import HTTPException
from langchain.tools import ToolRuntime
from langchain_core.tools import InjectedToolArg, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, create_model
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.ndt.analysis import AnalysisAdmissionError, AnalysisCancelRequest, AnalysisService, AnalysisSubmitRequest
from app.ndt.conversation_inputs import ConversationInputs, attached_input
from app.ndt.integrations import WebLookupUnavailable
from app.ndt.kb.retrieval import read_evidence, search_standards
from app.ndt.kb.schemas import EvidenceRead, EvidenceRef, StandardsSearch
from app.ndt.models import NdtActionRow, NdtAgentThreadRow
from app.ndt.roles import ExpertName
from app.ndt.schemas import NdtAnalysisPublishRequest, NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.services import NdtConflictError, NdtNotFoundError
from app.ndt.software import SoftwarePreflightRequest, SoftwareService
from deerflow.runtime.user_context import require_current_user

TOOL_VERSION = "ndt-tools-v1"
logger = logging.getLogger(__name__)


class EvidenceContextInvalid(PermissionError):
    """Previously supplied evidence requires a fresh model context."""

    def __init__(self, action_ids):
        super().__init__("Historical evidence is no longer available for model use")
        self.action_ids = action_ids


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReadInput(StrictInput):
    operation: Literal["project", "datasets", "capabilities", "analyses", "trace", "deliverables", "published_results", "software_catalog"]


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
    reference: EvidenceRef


class ResumeInput(StrictInput):
    operation: Literal["resume"]
    action_id: str = Field(min_length=1, max_length=64)


class PlanInput(StrictInput):
    operation: Literal["plan"]
    steps: list[Literal["standards", "policy", "plan", "analysis", "report", "quality_review", "temporary"]] = Field(min_length=1, max_length=7)


class SubmitInput(StrictInput):
    operation: Literal["submit"]
    request: AnalysisSubmitRequest
    idempotency_key: str = Field(min_length=1, max_length=255)


class DelegateInput(StrictInput):
    operation: Literal["delegate"]
    expert: ExpertName
    task: str = Field(min_length=1, max_length=12000)
    allow_web: bool = Field(default=False, description="Only for the standards expert: the orchestrator authorizes a separate official-source lookup after reviewing local evidence")
    local_check_action_id: str | None = Field(default=None, min_length=1, max_length=64, description="Optional completed local standards review action; when omitted or unusable, the service runs the local review before web lookup")
    web_research_depth: Literal["focused", "standard", "broad"] | None = Field(
        default=None,
        description=(
            "For web-enabled standards or policy work, the orchestrator chooses a bounded search depth: "
            "focused for an exact known source, standard for normal discovery, broad for cross-category research. "
            "Omitted web work defaults to standard."
        ),
    )


class TemporaryDelegateInput(StrictInput):
    operation: Literal["delegate_temporary"]
    role: str = Field(min_length=1, max_length=200, description="Role derived from this user's task, not a fixed expert name")
    task: str = Field(min_length=1, max_length=12000, description="Goal, necessary inputs or resource IDs, expected deliverable and acceptance checks; do not copy the whole conversation")
    tools: list[str] = Field(default_factory=list, max_length=16, description="Only required tool names from the current temporary-worker catalog; empty means a text-only task")


ACTION_TYPES = (
    ReadInput,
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
def action_tool_schema(allowed_operations):
    """Expose only executable operations; dispatch also checks the permission."""
    if allowed_operations is None:
        return ActionToolInput
    models = []
    for model in ACTION_TYPES:
        operations = set(get_args(model.model_fields["operation"].annotation)) & allowed_operations
        if operations:
            models.append(create_model(f"Scoped{model.__name__}", __base__=model, operation=(Literal[tuple(sorted(operations))], ...)))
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
            "Set allow_web=true when official web discovery is authorized and needed. Reuse local_check_action_id when available; otherwise the service first runs the required local standards review automatically. "
            "For web-enabled standards or policy work, choose web_research_depth from focused (exact source), standard (normal discovery), or broad (cross-category research); the runtime assigns and enforces the corresponding tool budget. "
            "A completed worker does not prove that standards were found."
        )
    if "delegate_temporary" in operations:
        parts.append("For work outside the fixed experts, derive role, task and minimal tools from the user's needs and current worker catalog. Every call creates a fresh context.")
    if "plan" in operations:
        parts.append("Record the required specialist steps. The orchestrator does not read source documents or execute the work.")
    if "search" in operations:
        parts.append("Use search/evidence for licensed standards, materials_search/materials_read for ordinary documents; verify sources before claiming requirements.")
    if "draft_read" in operations:
        parts.append("For draft_read/materials_read, follow next_offset until null before a complete review; pin expected_version/expected_hash from the first page.")
    if "draft_create" in operations:
        parts.append("draft_create saves supplied text; draft_update requires the current expected_version. Report actual IDs and versions only after success.")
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
    versions = await projects.list_deliverable_versions(row.deliverable_id)
    current = next((version for version in versions if version.version == row.version), None)
    if current is None:
        raise NdtConflictError("Current draft version is unavailable")
    return {
        **draft_page(row, offset=offset, max_chars=max_chars),
        "analysis_result_ids": current.analysis_result_ids,
        "published_result_ids": current.published_result_ids,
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
        self.standard_search_calls = 0
        self.standard_evidence_count = 0
        self.standard_generations: dict[str, str | None] = {}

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
        """Do not resend previously licensed snippets after permission revocation."""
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
        seen = set()
        try:
            for _, refs in rows:
                for reference in refs.get("evidence", []):
                    key = (reference["scope"], reference["generation"], reference["clause_id"])
                    if key not in seen:
                        await asyncio.to_thread(read_evidence, self.owner, EvidenceRead(reference=EvidenceRef.model_validate(reference), purpose="external_model"))
                        seen.add(key)
        except (PermissionError, KeyError, FileNotFoundError, ValueError) as exc:
            # These actions will be excluded only together with a checkpoint context reset.
            raise EvidenceContextInvalid([action_id for action_id, _ in rows]) from exc

    async def execute(self, action, *, allowed_operations=None, runtime=None):
        action = ActionInput(action=action).action
        await self.bind()
        action_id = uuid4().hex
        started = time.monotonic()
        async with self.sf() as session:
            session.add(NdtActionRow(action_id=action_id, owner_user_id=self.owner, project_id=self.project_id, thread_id=self.thread_id, operation=action.operation, tool_version=TOOL_VERSION, state="running"))
            await session.commit()
        references = {}
        state, error = "succeeded", None
        try:
            if allowed_operations is not None and action.operation not in allowed_operations:
                raise PermissionError("Operation is not available to this NDT expert")
            result = await self.dispatch(action, references, **({"runtime": runtime} if runtime is not None else {}))
            if action.operation == "wait_parameters":
                state = "waiting_parameters"
        except asyncio.CancelledError:
            state, error = "interrupted", "agent_interrupted"
            raise
        except (NdtNotFoundError, FileNotFoundError, KeyError, HTTPException):
            state, error, result = "failed", "resource_unavailable", None
        except NdtConflictError:
            state, error, result = "failed", "stale_version", None
        except WebLookupUnavailable as exc:
            state, error, result = "failed", "capability_unavailable", {"message": str(exc)}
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
            async with self.sf() as session:
                await session.execute(
                    update(NdtActionRow).where(NdtActionRow.action_id == action_id, NdtActionRow.owner_user_id == self.owner).values(state=state, error_code=error, references=references, elapsed_ms=int((time.monotonic() - started) * 1000))
                )
                await session.commit()
        return {"action_id": action_id, "state": state, "error_code": error, "data": result}

    async def dispatch(self, action, refs, *, runtime=None):
        op = action.operation
        projects = self.datasets.projects
        if op == "deliverables":
            return [row.model_dump(mode="json", exclude={"content"}) for row in await projects.list_deliverables(self.project_id)]
        if op == "published_results":
            return [row.model_dump(mode="json") for row in await projects.list_published_results(self.project_id)]
        if op == "draft_create":
            row = await projects.create_deliverable(self.project_id, action.draft, idempotency_key=action.idempotency_key)
            refs.update(deliverable_id=row.deliverable_id, version=row.version, content_hash=row.content_hash)
            return await linked_draft_page(projects, row)
        if op in {"draft_read", "draft_update"}:
            row = await projects.get_deliverable(action.deliverable_id)
            if row.project_id != self.project_id:
                raise PermissionError("Draft belongs to another project")
            if op == "draft_update":
                row = await projects.update_deliverable(action.deliverable_id, action.draft, idempotency_key=action.idempotency_key)
            elif (action.offset and action.expected_version is None) or (action.expected_version is not None and action.expected_version != row.version):
                raise NdtConflictError("Re-read the draft from offset zero with its current version")
            refs.update(deliverable_id=row.deliverable_id, version=row.version, content_hash=row.content_hash)
            if op == "draft_read":
                return await linked_draft_page(projects, row, offset=action.offset, max_chars=action.max_chars)
            return await linked_draft_page(projects, row)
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
            if op == "delegate_temporary":
                refs.update(expert="temporary", tools=action.tools)
                return await self.delegate("temporary", action.task, role=action.role, tool_names=action.tools, **({"runtime": runtime} if runtime is not None else {}))
            if action.allow_web and action.expert != "ndt-standards-expert":
                raise PermissionError("allow_web is only available for the standards expert")
            web_enabled = action.expert == "ndt-policy-expert" or (action.expert == "ndt-standards-expert" and action.allow_web)
            if action.web_research_depth is not None and not web_enabled:
                raise PermissionError("web_research_depth requires a web-enabled standards or policy delegation")
            if action.allow_web:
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
                **({"runtime": runtime} if runtime is not None else {}),
            )
            if action.expert == "ndt-standards-expert":
                refs.update({key: result[key] for key in ("standard_search_calls", "standard_evidence_count", "standard_generations", "web_audit", "web_tool_limits") if key in result})
            elif action.expert == "ndt-policy-expert":
                refs.update({key: result[key] for key in ("web_audit", "web_tool_limits") if key in result})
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
        if op == "datasets":
            return [dataset_summary(row) for row in await self.datasets.list(self.project_id, limit=100, offset=0)]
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
        if op == "analyses":
            return [row.model_dump() for row in await self.analysis.list(self.project_id, limit=100, offset=0)]
        if op == "status":
            row = await self.analysis.status(self.project_id, action.analysis_id)
            refs.update(analysis_id=row.analysis_id, attempt_id=row.attempt.attempt_id if row.attempt else None, recipe_id=row.recipe_id, recipe_version=row.recipe_version)
            return row.model_dump()
        if op == "result":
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
            self.standard_search_calls += 1
            self.standard_evidence_count = max(self.standard_evidence_count, result["count"])
            self.standard_generations.update(result["generations"])
            return result
        if op == "evidence":
            result = await asyncio.to_thread(read_evidence, self.owner, EvidenceRead(reference=action.reference, purpose="external_model"))
            refs["evidence"] = [result["reference"]]
            return result
        if op == "plan":
            refs["steps"] = action.steps
            return {"steps": action.steps, "human_confirmation_points": ["missing_parameters", "engineering_conclusions", "approve", "finalize"]}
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
            args_schema=action_tool_schema(allowed_operations),
            coroutine=execute_scoped,
        )
