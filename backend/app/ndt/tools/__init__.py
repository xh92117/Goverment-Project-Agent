"""Project-bound Agent operations over the same NDT services as HTTP."""

import asyncio
import time
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import HTTPException
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.ndt.analysis import AnalysisAdmissionError, AnalysisCapabilities, AnalysisService, AnalysisSubmitRequest
from app.ndt.kb.retrieval import read_evidence, search_standards
from app.ndt.kb.schemas import EvidenceRead, EvidenceRef, StandardsSearch
from app.ndt.models import NdtActionRow, NdtAgentThreadRow
from app.ndt.services import NdtConflictError, NdtNotFoundError
from deerflow.runtime.user_context import require_current_user

TOOL_VERSION = "ndt-tools-v1"


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ReadInput(StrictInput):
    operation: Literal["project", "datasets", "capabilities", "analyses", "trace"]


class DatasetInput(StrictInput):
    operation: Literal["dataset", "wait_parameters"]
    dataset_id: str = Field(min_length=1, max_length=64)
    expected_version: int = Field(ge=1)


class StatusInput(StrictInput):
    operation: Literal["status"]
    analysis_id: str = Field(min_length=1, max_length=64)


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
    steps: list[Literal["standards", "plan", "analysis", "report", "quality_review"]] = Field(min_length=1, max_length=5)


class SubmitInput(StrictInput):
    operation: Literal["submit"]
    request: AnalysisSubmitRequest
    idempotency_key: str = Field(min_length=1, max_length=255)


class DelegateInput(StrictInput):
    operation: Literal["delegate"]
    expert: Literal["ndt-standards-expert", "ndt-policy-expert", "ndt-plan-engineer", "ndt-data-analyst", "ndt-report-writer", "ndt-quality-reviewer"]
    task: str = Field(min_length=1, max_length=12000)


class ActionInput(StrictInput):
    action: Annotated[ReadInput | DatasetInput | StatusInput | SearchInput | EvidenceInput | ResumeInput | PlanInput | SubmitInput | DelegateInput, Field(discriminator="operation")]


def dataset_summary(value):
    # Exclude raw/OAC content, file names and arbitrary user annotations from model input.
    return value.model_dump(mode="json", include={"dataset_id", "version", "raw_sha256", "source_format", "validation_status", "analysis_ready", "waveform", "errors"})


class NdtTools:
    def __init__(self, datasets, session_factory, *, thread_id: str, project_id: str):
        self.datasets = datasets
        self.sf = session_factory
        self.owner = datasets.owner
        self.thread_id = thread_id
        self.project_id = project_id
        self.analysis = AnalysisService(datasets)
        self.delegate = None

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
            rows = await session.stream_scalars(
                select(NdtActionRow.references).where(
                    NdtActionRow.owner_user_id == self.owner,
                    NdtActionRow.project_id == self.project_id,
                    NdtActionRow.thread_id == self.thread_id,
                    NdtActionRow.state == "succeeded",
                    NdtActionRow.operation.in_(["search", "evidence"]),
                )
            )
            seen = set()
            async for refs in rows:
                for reference in refs.get("evidence", []):
                    key = (reference["scope"], reference["generation"], reference["clause_id"])
                    if key not in seen:
                        await asyncio.to_thread(read_evidence, self.owner, EvidenceRead(reference=EvidenceRef.model_validate(reference), purpose="external_model"))
                        seen.add(key)

    async def execute(self, action):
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
            result = await self.dispatch(action, references)
            if action.operation == "wait_parameters":
                state = "waiting_parameters"
        except asyncio.CancelledError:
            state, error = "interrupted", "agent_interrupted"
            raise
        except (NdtNotFoundError, FileNotFoundError, KeyError, HTTPException):
            state, error, result = "failed", "resource_unavailable", None
        except NdtConflictError:
            state, error, result = "failed", "stale_version", None
        except PermissionError:
            state, error, result = "failed", "permission_denied", None
        except AnalysisAdmissionError as exc:
            state, error, result = "blocked", exc.code, {"blockers": exc.blockers}
        except TimeoutError:
            state, error, result = "failed", "tool_timeout", None
        except Exception:
            state, error, result = "failed", "tool_failed", None
        finally:
            async with self.sf() as session:
                await session.execute(
                    update(NdtActionRow).where(NdtActionRow.action_id == action_id, NdtActionRow.owner_user_id == self.owner).values(state=state, error_code=error, references=references, elapsed_ms=int((time.monotonic() - started) * 1000))
                )
                await session.commit()
        return {"action_id": action_id, "state": state, "error_code": error, "data": result}

    async def dispatch(self, action, refs):
        op = action.operation
        if op == "delegate":
            if self.delegate is None:
                raise PermissionError("Delegation unavailable")
            refs["expert"] = action.expert
            return await self.delegate(action.expert, action.task)
        if op == "project":
            project = await self.authorize()
            return project.model_dump(mode="json", include={"project_id", "name", "metadata", "version", "status"})
        if op == "capabilities":
            return AnalysisCapabilities().model_dump()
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
        if op == "submit":
            current = await self.datasets.get(self.project_id, action.request.dataset_id)
            if current.version != action.request.dataset_version:
                raise NdtConflictError("Dataset changed")
            refs.update(dataset_id=current.dataset_id, dataset_version=current.version, recipe_id=action.request.recipe_id, recipe_version=action.request.recipe_version)
            return await self.analysis.submit(self.project_id, action.request, key=action.idempotency_key)
        if op == "search":
            request = action.search.model_copy(update={"purpose": "external_model"})
            result = await asyncio.to_thread(search_standards, self.owner, request)
            refs["evidence"] = [row["reference"] for row in result["results"]]
            return result
        if op == "evidence":
            result = await asyncio.to_thread(read_evidence, self.owner, EvidenceRead(reference=action.reference, purpose="external_model"))
            refs["evidence"] = [result["reference"]]
            return result
        if op == "plan":
            refs["steps"] = action.steps
            return {"steps": action.steps, "human_confirmation_points": ["missing_parameters", "engineering_conclusions", "approve", "finalize"], "report_status": "stage8_pending"}
        if op == "trace":
            return await self.trace()
        raise ValueError("Unsupported NDT operation")

    def tool(self):
        return StructuredTool.from_function(
            name="ndt_action",
            description=(
                "NDT project facts, standards evidence, Dataset metadata and analysis service. "
                "Record a role plan; persist wait_parameters before asking, then resume by action_id. "
                "Delegate a professional task with operation=delegate, expert and task when specialists are enabled. "
                "No raw waveforms, arbitrary files, commands, metrics editing or approval."
            ),
            args_schema=ActionInput,
            coroutine=self.execute,
        )
