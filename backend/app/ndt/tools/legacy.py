"""Compatibility for v1 Python callers and replay. Never bind to a new model."""

import asyncio
import json
from copy import copy
from functools import lru_cache, reduce
from operator import or_
from typing import Annotated, Any, Literal, get_args

from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import InjectedToolArg, StructuredTool
from pydantic import Field, create_model

from app.ndt.kb.retrieval import RetrievalConfig, search_standards
from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS, standard_search
from app.ndt.kb.schemas import StandardsLookup
from app.ndt.kb.standard_context import project_standard_lookup_result, project_standard_search_result
from app.ndt.roles import EXPERT_DRAFT_KINDS, PUBLIC_STANDARDS_LOOKUP
from app.ndt.schemas import NdtDeliverableCreateRequest
from app.ndt.services import NdtConflictError
from app.ndt.tools import (
    _REPLAY_TYPES,
    ACTION_TYPES,
    PREVIEW_OPERATIONS,
    DraftCreateInput,
    PlanInput,
    PlanNode,
    PublicStandardsLookupInput,
    StrictInput,
    TemporaryDelegateInput,
    _evidence_key,
    _evidence_snapshot,
)
from deerflow.runtime.user_context import require_current_user


@lru_cache(maxsize=32)
def action_tool_schema(allowed_operations, temporary_tool_names=None, legacy_compatibility=False, draft_kind=None):
    """Expose only executable operations; dispatch also checks the permission."""
    models = []
    for model in ACTION_TYPES + (_REPLAY_TYPES if legacy_compatibility else (PublicStandardsLookupInput,)):
        operations = set(get_args(model.model_fields["operation"].annotation))
        operations -= KNOWLEDGE_OPERATIONS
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
    models = ACTION_TYPES + (_REPLAY_TYPES if legacy_compatibility else (PublicStandardsLookupInput,))
    operations = {op for model in models for op in get_args(model.model_fields["operation"].annotation)} - KNOWLEDGE_OPERATIONS
    if allowed_operations is not None:
        operations &= allowed_operations
    return "Authorized NDT operations: " + ", ".join(sorted(operations)) + "."


def legacy_ndt_action_adapter(self, *, allowed_operations=None, legacy_compatibility=False, draft_kind=None):
    """Legacy Python adapter. Never register this tool with a new agent."""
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


async def replay_read(self, action, refs):
    op = action.operation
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
        result, evidence_ref_id = await self.datasets.projects.read_and_pin_standard_evidence(self.project_id, action.reference)
        refs["evidence"] = [result["reference"]]
        refs["evidence_statuses"] = {_evidence_key(result["reference"]): _evidence_snapshot(result)}
        refs["evidence_ref_id"] = evidence_ref_id
        return {**result, "evidence_ref_id": evidence_ref_id}
    raise ValueError("Unknown historical read")
