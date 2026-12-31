"""Run lifecycle service layer.

Centralizes the business logic for creating runs, formatting SSE
frames, and consuming stream bridge events.  Router modules
(``thread_runs``, ``runs``) are thin HTTP handlers that delegate here.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, Request
from langchain_core.messages import BaseMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import convert_to_messages

from app.gateway.deps import get_run_context, get_run_manager, get_stream_bridge
from app.gateway.internal_auth import INTERNAL_SYSTEM_ROLE
from app.gateway.utils import sanitize_log_param
from app.ndt.conversation_templates import TEMPLATE_REFS_KEY, ConversationTemplates
from app.ndt.task_authorization import TASK_POLICY_RESERVED_KEYS
from deerflow.config.app_config import AppConfig, get_app_config
from deerflow.config.execution_modes_config import DEFAULT_EXECUTION_MODE, normalize_execution_mode
from deerflow.runtime import (
    END_SENTINEL,
    HEARTBEAT_SENTINEL,
    ConflictError,
    DisconnectMode,
    RunManager,
    RunRecord,
    RunStatus,
    StreamBridge,
    UnsupportedStrategyError,
    run_agent,
)
from deerflow.runtime.runs.naming import resolve_root_run_name
from deerflow.runtime.runs.schemas import NDT_DELIVERY_KEY

logger = logging.getLogger(__name__)


def _new_ndt_protocol_markers(app_config: AppConfig) -> dict[str, dict[str, int]]:
    """Select once at creation; continuations use their persisted markers."""
    bundle = app_config.ndt_new_run_bundle
    if bundle not in {"authorization-v1", "coordination-v1"}:
        raise ValueError("Unsupported NDT new-run bundle")
    markers = {"ndt_task_policy": {"version": 1, "revision": 1}}
    if bundle == "coordination-v1":
        markers["ndt_task_contract"] = {"version": 1}
    return markers


def clean_task_policy_controls(value):
    """Strip authority from control envelopes, preserving user message content."""
    if not isinstance(value, dict):
        return value
    return {key: clean_task_policy_controls(item) if key in {"config", "metadata", "context", "configurable"} else copy.deepcopy(item)
            for key, item in value.items() if key not in TASK_POLICY_RESERVED_KEYS}


# ---------------------------------------------------------------------------
# SSE formatting
# ---------------------------------------------------------------------------


def format_sse(event: str, data: Any, *, event_id: str | None = None) -> str:
    """Format a single SSE frame.

    Field order: ``event:`` -> ``data:`` -> ``id:`` (optional) -> blank line.
    This matches the LangGraph Platform wire format consumed by the
    ``useStream`` React hook and the Python ``langgraph-sdk`` SSE decoder.
    """
    payload = json.dumps(data, default=str, ensure_ascii=False)
    parts = [f"event: {event}", f"data: {payload}"]
    if event_id:
        parts.append(f"id: {event_id}")
    parts.append("")
    parts.append("")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Input / config helpers
# ---------------------------------------------------------------------------


def normalize_stream_modes(raw: list[str] | str | None) -> list[str]:
    """Normalize the stream_mode parameter to a list.

    Default matches what ``useStream`` expects: values + messages-tuple.
    """
    if raw is None:
        return ["values"]
    if isinstance(raw, str):
        return [raw]
    return raw if raw else ["values"]


def normalize_input(raw_input: dict[str, Any] | None) -> dict[str, Any]:
    """Convert LangGraph Platform input format to LangChain state dict.

    Delegates dict→message coercion to ``langchain_core.messages.utils.convert_to_messages``
    so that ``additional_kwargs`` (e.g. uploaded-file metadata — gh #3132), ``id``,
    ``name``, and non-human roles (ai/system/tool) survive unchanged.  An earlier
    hand-rolled version only forwarded ``content`` and collapsed every role to
    ``HumanMessage``, which silently stripped frontend-supplied attachments.

    Malformed message dicts (missing ``role``/``type``/``content``, unsupported
    role, etc.) raise ``HTTPException(400)`` with the offending index, instead
    of bubbling up as a 500.  The gateway is a system boundary, so per-entry
    validation errors are the right shape for clients to retry against.
    """
    if raw_input is None:
        return {}
    if any(key in raw_input for key in (
        "ndt_invalidated_actions", "ndt_context_budget", "ndt_memory_epoch", "ndt_memory_refs",
        "ndt_turn_id", "ndt_stage", "ndt_contract_id", "ndt_goals", "ndt_branch_outcomes", "ndt_pending_reviews", "ndt_report_rows", "ndt_report_meta",
        "ndt_retry_counts", "ndt_feedback", "ndt_continue", "ndt_progress", "ndt_intake_calls", "ndt_dispatches",
    )):
        raise HTTPException(status_code=400, detail="NDT evidence context is server-controlled")
    messages = raw_input.get("messages")
    if messages and isinstance(messages, list):
        converted: list[Any] = []
        for index, msg in enumerate(messages):
            if isinstance(msg, BaseMessage):
                converted.append(msg)
            elif isinstance(msg, dict):
                try:
                    converted.extend(convert_to_messages([msg]))
                except (ValueError, TypeError, NotImplementedError) as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid message at input.messages[{index}]: {exc}",
                    ) from exc
            else:
                converted.append(msg)
        from app.ndt.roles import PUBLIC_STANDARDS_LOOKUP

        # Only the tool executor can issue a public-standards delivery receipt.
        return {**raw_input, "messages": [
            message.model_copy(update={"artifact": None})
            if isinstance(message, ToolMessage) and message.artifact == PUBLIC_STANDARDS_LOOKUP else message
            for message in converted
        ]}
    return raw_input


def _normalize_ndt_input(raw_input: dict[str, Any] | None) -> dict[str, Any]:
    if not raw_input or raw_input.keys() != {"messages"}:
        raise HTTPException(400, "NDT 运行只接受当前用户消息。")
    messages = raw_input["messages"]
    if not isinstance(messages, list) or len(messages) != 1:
        raise HTTPException(400, "NDT 每次运行需要一条新的用户消息。")
    message = normalize_input(raw_input)["messages"][0]
    if not isinstance(message, HumanMessage) or message.name:
        raise HTTPException(400, "NDT 对话历史由服务端读取，请只发送当前用户消息。")
    # Assign a fresh ID so a submitted message cannot replace checkpoint history.
    attachments = {"files": message.additional_kwargs["files"]} if "files" in message.additional_kwargs else {}
    return {"messages": [HumanMessage(content=message.content, id=str(uuid4()), additional_kwargs=attachments)]}


_NDT_GRAPH_CONTROLS = {
    "checkpoint", "checkpoint_id", "checkpoint_map", "checkpoint_ns", "thread_ts",
    "interrupt_before", "interrupt_after", "run_id",
}


def _reject_ndt_graph_controls(body: Any) -> None:
    if any(getattr(body, key, None) is not None for key in ("command", "checkpoint", "checkpoint_id", "interrupt_before", "interrupt_after")):
        raise HTTPException(400, "NDT 恢复必须通过阶段授权接口。")
    config = body.config or {}
    for options in (config, config.get("configurable"), config.get("context"), getattr(body, "context", None)):
        if isinstance(options, Mapping) and any(key in _NDT_GRAPH_CONTROLS or key.startswith("__") for key in options):
            raise HTTPException(400, "NDT 检查点和运行内部状态由服务端管理。")


_DEFAULT_ASSISTANT_ID = "lead_agent"


# Whitelist of run-context keys that the langgraph-compat layer forwards from
# ``body.context`` into the run config. ``config["context"]`` exists in
# LangGraph >=0.6, but these values must be written to both ``configurable``
# (for legacy ``_get_runtime_config`` consumers) and ``context`` because
# LangGraph >=1.1.9 no longer makes ``ToolRuntime.context`` fall back to
# ``configurable`` for consumers like ``setup_agent``.
_CONTEXT_CONFIGURABLE_KEYS: frozenset[str] = frozenset(
    {
        "model_name",
        "mode",
        "thinking_enabled",
        "reasoning_effort",
        "is_plan_mode",
        "subagent_enabled",
        "max_concurrent_subagents",
        "agent_name",
        "is_bootstrap",
        "government_project_tools",
        "government_project_capabilities",
        "government_project_model_parameters",
        "knowledge_answer_policy",
        "output_language",
        "output_style",
        "continue_after_tool_stop",
        "execution_mode",
        "project_id",
        "ndt_mode",
        "ndt_web_search_enabled",
        "ndt_auto_approve_tools",
        "ndt_document_preview",
        "ndt_preview_source",
        "ndt_dataset_attachments",
        TEMPLATE_REFS_KEY,
        "project_name",
        "applicant_id",
    }
)


def _runtime_container_value(config: Mapping[str, Any], key: str) -> Any:
    for container_name in ("context", "configurable"):
        container = config.get(container_name)
        if isinstance(container, Mapping) and key in container:
            return container[key]
    return None


def _write_runtime_container_value(config: dict[str, Any], key: str, value: Any) -> None:
    for container_name in ("configurable", "context"):
        container = config.setdefault(container_name, {})
        if isinstance(container, dict):
            container[key] = value


def apply_execution_mode_budget(config: dict[str, Any], app_config: Any | None) -> None:
    """Apply hard execution-mode limits and global subagent authorization.

    Execution-mode values are ceilings, not minimums. Client-supplied values
    therefore cannot raise recursion or per-response task-call limits above the
    server configuration. A caller may still explicitly disable subagents for
    one run, while ``subagents.enabled=false`` remains a global kill switch.
    """
    for key in ("subagent_enabled", "thinking_enabled", "is_plan_mode", "ndt_web_search_enabled", "ndt_document_preview", "ndt_auto_approve_tools"):
        value = _runtime_container_value(config, key)
        if value is not None and not isinstance(value, bool):
            raise HTTPException(status_code=400, detail=f"{key} must be a boolean")
    mode = normalize_execution_mode(_runtime_container_value(config, "execution_mode") or DEFAULT_EXECUTION_MODE)
    _write_runtime_container_value(config, "execution_mode", mode)
    preview_only = _runtime_container_value(config, "ndt_document_preview") is True
    _write_runtime_container_value(config, "ndt_document_preview", preview_only)
    ndt_defaults = _runtime_container_value(config, "agent_name") == "ndt"
    web_search = _runtime_container_value(config, "ndt_web_search_enabled")
    _write_runtime_container_value(config, "ndt_web_search_enabled", not preview_only and (ndt_defaults if web_search is None else web_search))
    tool_approval_mode = _runtime_container_value(config, "ndt_auto_approve_tools")
    if ndt_defaults or tool_approval_mode is not None:
        _write_runtime_container_value(config, "ndt_auto_approve_tools", True if tool_approval_mode is None else tool_approval_mode)

    if app_config is None:
        return
    budget = app_config.execution_modes.budget_for(mode)

    if budget.recursion_limit is not None:
        config["recursion_limit"] = budget.recursion_limit

    subagents_config = getattr(app_config, "subagents", None)
    # AppConfig always supplies ``subagents``. The permissive fallback keeps
    # compatibility with lightweight embedding/test config objects that predate
    # the global switch; real deployments remain governed by the explicit field.
    globally_enabled = bool(getattr(subagents_config, "enabled", True))
    mode_enabled = budget.subagent_enabled
    mode_allows_subagents = globally_enabled and mode_enabled is not False
    requested_enabled = _runtime_container_value(config, "subagent_enabled")
    effective_enabled = mode_allows_subagents if requested_enabled is None else mode_allows_subagents and bool(requested_enabled)
    _write_runtime_container_value(config, "subagent_enabled", effective_enabled)

    response_limit = budget.max_concurrent_subagents
    if response_limit is None:
        response_limit = int(getattr(subagents_config, "max_concurrent_subagents", 3))
    _write_runtime_container_value(config, "max_concurrent_subagents", response_limit)


def merge_run_context_overrides(config: dict[str, Any], context: Mapping[str, Any] | None) -> None:
    """Merge whitelisted keys from ``body.context`` into both ``config['configurable']``
    and ``config['context']`` so they are visible to legacy configurable readers and
    to LangGraph ``ToolRuntime.context`` consumers (e.g. the ``setup_agent`` tool —
    see issue #2677).

    ``user_id`` is intentionally propagated into ``config['context']`` in addition to
    the whitelisted keys, so non-web callers (e.g. IM channels) that supply identity in
    ``body.context`` keep it on ``ToolRuntime.context``. It is merged with
    ``setdefault`` so a server-authenticated id stamped by
    :func:`inject_authenticated_user_context` always wins over the client-supplied one.
    """
    if not context:
        return
    configurable = config.setdefault("configurable", {})
    runtime_context = config.setdefault("context", {})
    for key in _CONTEXT_CONFIGURABLE_KEYS:
        if key in context:
            if isinstance(configurable, dict):
                configurable.setdefault(key, context[key])
            if isinstance(runtime_context, dict):
                runtime_context.setdefault(key, context[key])
    if "user_id" in context and isinstance(runtime_context, dict):
        runtime_context.setdefault("user_id", context["user_id"])


def inject_authenticated_user_context(config: dict[str, Any], request: Request) -> None:
    """Stamp the authenticated user into the run context for background tools.

    Tool execution may happen after the request handler has returned, so tools
    that persist user-scoped files should not rely only on ambient ContextVars.
    The value comes from server-side auth state, never from client context.
    """

    user = getattr(request.state, "user", None)
    user_id = getattr(user, "id", None)
    if user_id is None:
        return

    runtime_context = config.setdefault("context", {})
    if isinstance(runtime_context, dict):
        runtime_context["user_id"] = str(user_id)
        role = getattr(user, "system_role", "user")
        runtime_context["system_role"] = "user" if role == INTERNAL_SYSTEM_ROLE else str(role)


def resolve_agent_factory(assistant_id: str | None, *, config: dict | None = None):
    """Resolve the agent factory callable from config.

    Custom agents are implemented as ``lead_agent`` + an ``agent_name``
    injected into ``configurable`` or ``context`` — see
    :func:`build_run_config`. NDT uses the application-owned restricted factory;
    other assistants retain the existing lead-agent factory.
    """
    from deerflow.config.business_config import legacy_declaration_enabled

    agent_name = _runtime_container_value(config, "agent_name") if config else None
    if assistant_id == "ndt" and agent_name not in (None, "ndt"):
        raise HTTPException(409, "The assistant and agent_name must select the same application.")
    selected = agent_name or assistant_id or "ndt"
    if selected == "ndt":
        from app.ndt.agent import make_ndt_agent

        return make_ndt_agent

    if not legacy_declaration_enabled():
        raise HTTPException(409, "Only the NDT assistant is enabled. Legacy agents require NDT_LEGACY_ENABLED.")

    from deerflow.agents.lead_agent.agent import make_lead_agent

    return make_lead_agent


def build_run_config(
    thread_id: str,
    request_config: dict[str, Any] | None,
    metadata: dict[str, Any] | None,
    *,
    assistant_id: str | None = None,
) -> dict[str, Any]:
    """Build a RunnableConfig dict for the agent.

    When *assistant_id* refers to a custom agent (anything other than
    ``"lead_agent"`` / ``None``), the name is forwarded as ``agent_name`` in
    whichever runtime options container is active: ``context`` for
    LangGraph >= 0.6.0 requests, otherwise ``configurable``.
    ``make_lead_agent`` reads this key to load the matching
    ``agents/<name>/SOUL.md`` and per-agent config — without it the agent
    silently runs as the default lead agent.

    This mirrors the channel manager's ``_resolve_run_params`` logic so that
    the LangGraph Platform-compatible HTTP API and the IM channel path behave
    identically.
    """
    config: dict[str, Any] = {"recursion_limit": 100}
    if request_config:
        # LangGraph >= 0.6.0 introduced ``context`` as the preferred way to
        # pass thread-level data and rejects requests that include both
        # ``configurable`` and ``context``.  If the caller already sends
        # ``context``, honour it and skip our own ``configurable`` dict.
        if "context" in request_config:
            if "configurable" in request_config:
                logger.warning(
                    "build_run_config: client sent both 'context' and 'configurable'; preferring 'context' (LangGraph >= 0.6.0). thread_id=%s, caller_configurable keys=%s",
                    thread_id,
                    list(request_config.get("configurable", {}).keys()),
                )
            context_value = request_config["context"]
            if context_value is None:
                context = {}
            elif isinstance(context_value, Mapping):
                context = dict(context_value)
            else:
                raise ValueError("request config 'context' must be a mapping or null.")
            # ``thread_id`` is an authorization boundary selected by the
            # route, never a client-overridable runtime option. Preserve the
            # existing context-only shape when the caller did not send it.
            if "thread_id" in context:
                context["thread_id"] = thread_id
            config["context"] = context
        else:
            configurable = dict(request_config.get("configurable", {}))
            configurable["thread_id"] = thread_id
            config["configurable"] = configurable
        for k, v in request_config.items():
            if k not in ("configurable", "context"):
                config[k] = v
    else:
        config["configurable"] = {"thread_id": thread_id}

    # Inject custom agent name when the caller specified a non-default assistant.
    # Honour an explicit agent_name in the active runtime options container.
    if assistant_id and assistant_id != _DEFAULT_ASSISTANT_ID:
        normalized = assistant_id.strip().lower().replace("_", "-")
        if not normalized or not re.fullmatch(r"[a-z0-9-]+", normalized):
            raise ValueError(f"Invalid assistant_id {assistant_id!r}: must contain only letters, digits, and hyphens after normalization.")
        if "configurable" in config:
            target = config["configurable"]
        elif "context" in config:
            target = config["context"]
        else:
            target = config.setdefault("configurable", {})
        if target is not None and "agent_name" not in target:
            target["agent_name"] = normalized
        config.setdefault("run_name", resolve_root_run_name(config, normalized))
    if not assistant_id and not _runtime_container_value(config, "agent_name"):
        config["context" if "context" in config else "configurable"]["agent_name"] = "ndt"
    if metadata:
        config.setdefault("metadata", {}).update(metadata)
    return config


# ---------------------------------------------------------------------------
# Run lifecycle
# ---------------------------------------------------------------------------


async def ndt_bound_project(thread_id: str) -> str | None:
    from app.ndt.models import NdtAgentThreadRow
    from deerflow.persistence.engine import get_session_factory
    from deerflow.runtime.user_context import get_effective_user_id

    sf = get_session_factory()
    if sf is not None:
        async with sf() as session:
            binding = await session.get(NdtAgentThreadRow, (get_effective_user_id(), thread_id))
            if binding is not None:
                return binding.project_id
    return None


def is_ndt_thread(record: Mapping[str, Any] | None) -> bool:
    return record is not None and (record.get("assistant_id") == "ndt" or (record.get("metadata") or {}).get("source") == "ndt-workbench")


async def validate_ndt_run(thread_id, existing, assistant_id, config, metadata):
    """Keep durable NDT conversations on their original project and factory."""
    saved = (existing or {}).get("metadata") or {}
    bound_project = await ndt_bound_project(thread_id)
    is_ndt = bound_project is not None or is_ndt_thread(existing)
    requested = _runtime_container_value(config, "agent_name")
    wants_ndt = assistant_id == "ndt" or requested == "ndt"
    template_data = _runtime_container_value(config, TEMPLATE_REFS_KEY)
    recorded_templates = (metadata or {}).get(TEMPLATE_REFS_KEY)
    if is_ndt and (assistant_id not in (None, "ndt") or requested not in (None, "ndt")):
        raise HTTPException(409, "NDT conversations require the NDT assistant.")
    if wants_ndt and existing and not is_ndt:
        raise HTTPException(409, "Start a new NDT conversation for this project.")
    if not (is_ndt or wants_ndt):
        if template_data is not None or recorded_templates is not None:
            raise HTTPException(400, "业务模板只适用于 NDT 项目对话。")
        return
    target = config.setdefault("context" if "context" in config else "configurable", {})
    target["agent_name"] = "ndt"
    for key, expected in (("project_id", bound_project if bound_project is not None else saved.get("project_id")), ("ndt_mode", saved.get("ndt_mode"))):
        provided = _runtime_container_value(config, key)
        if expected is not None and (provided not in (None, expected) or (metadata or {}).get(key, expected) != expected):
            raise HTTPException(409, f"NDT conversation {key} cannot be changed.")
        value = expected if expected is not None else provided
        if value is not None:
            target[key] = value
    if target.get("project_id") is None:
        raise HTTPException(400, "NDT requires a selected project or explicit standalone scope.")
    if target.get("ndt_mode", "general") not in {"general", "qa", "plan", "analysis", "report"}:
        raise HTTPException(400, "Unknown NDT mode.")
    if _runtime_container_value(config, "ndt_document_preview") is True and not target.get("project_id"):
        raise HTTPException(400, "报告正文预览需要项目范围。")
    if recorded_templates is not None and recorded_templates != template_data:
        raise HTTPException(409, "业务模板引用和原运行绑定的版本不一致。")
    if template_data is not None:
        if not target.get("project_id"):
            raise HTTPException(400, "业务模板必须绑定当前项目。")
        from app.gateway.routers.ndt_projects import get_ndt_service
        from app.ndt.services import NdtNotFoundError

        try:
            templates = ConversationTemplates.model_validate(template_data)
        except ValueError as exc:
            raise HTTPException(422, "业务模板引用无效，请重新选择。") from exc
        selection = templates.model_dump(mode="json", exclude_none=True)
        try:
            if selection:
                projects = get_ndt_service()
                if templates.plan is not None:
                    await projects.resolve_deliverable_template(target["project_id"], "plan", templates.plan, purpose="external_model")
                if templates.report is not None:
                    await projects.resolve_deliverable_template(target["project_id"], "report", templates.report, purpose="external_model")
        except PermissionError as exc:
            raise HTTPException(403, "当前账号不能在对话中使用所选业务模板。") from exc
        except NdtNotFoundError as exc:
            raise HTTPException(404, "当前项目不存在。") from exc
        except (LookupError, FileNotFoundError, ValueError) as exc:
            raise HTTPException(409, "所选业务模板或版本已不可用，请重新选择。") from exc
        _write_runtime_container_value(config, TEMPLATE_REFS_KEY, selection)
    from app.ndt.document_previews import REPORT_PREVIEW_SOURCE_KEY, ReportPreviewSource, load_report_preview_source

    source_data = _runtime_container_value(config, REPORT_PREVIEW_SOURCE_KEY)
    recorded_source = (metadata or {}).get(REPORT_PREVIEW_SOURCE_KEY)
    if recorded_source is not None and recorded_source != source_data:
        raise HTTPException(409, "报告预览来源与运行所绑定的版本不一致。")
    if source_data is not None:
        if (_runtime_container_value(config, "ndt_document_preview") is not True
                or not target.get("project_id") or target.get("ndt_mode") != "report"):
            raise HTTPException(400, "报告来源版本只适用于项目报告预览。")
        from app.gateway.routers.ndt_projects import get_ndt_service
        from app.ndt.services import NdtNotFoundError

        try:
            source = ReportPreviewSource.model_validate(source_data)
        except ValueError as exc:
            raise HTTPException(422, "报告来源无效，请在成果中心重新选择已保存的版本。") from exc
        if (previous := saved.get(REPORT_PREVIEW_SOURCE_KEY)) is not None and previous != source.model_dump(mode="json"):
            raise HTTPException(409, "此对话绑定了另一报告版本，请从成果中心另起预览。")
        try:
            await load_report_preview_source(get_ndt_service(), target["project_id"], source)
        except NdtNotFoundError as exc:
            raise HTTPException(404, "当前项目中找不到所选报告版本。") from exc
        _write_runtime_container_value(config, REPORT_PREVIEW_SOURCE_KEY, source.model_dump(mode="json"))
    attachment_data = _runtime_container_value(config, "ndt_dataset_attachments")
    if attachment_data is not None:
        if not target.get("project_id"):
            raise HTTPException(400, "检测附件必须绑定项目，请先选择项目。")
        from app.gateway.routers.ndt_datasets import get_dataset_service
        from app.ndt.analysis import AnalysisAdmissionError
        from app.ndt.conversation_inputs import ConversationInputs, validate_inputs
        from app.ndt.services import NdtNotFoundError

        try:
            attachments = ConversationInputs.model_validate(attachment_data)
            await validate_inputs(get_dataset_service(), target["project_id"], attachments)
        except AnalysisAdmissionError as exc:
            raise HTTPException(409, " ".join(exc.blockers)) from exc
        except NdtNotFoundError as exc:
            raise HTTPException(404, "当前项目中未找到附件数据。") from exc
        except ValueError as exc:
            raise HTTPException(422, "检测附件引用无效，请重新上传。") from exc
        _write_runtime_container_value(config, "ndt_dataset_attachments", attachments.model_dump(mode="json"))


async def start_run(
    body: Any,
    thread_id: str,
    request: Request,
) -> RunRecord:
    """Create a RunRecord and launch the background agent task.

    Parameters
    ----------
    body : RunCreateRequest
        The validated request body (typed as Any to avoid circular import
        with the router module that defines the Pydantic model).
    thread_id : str
        Target thread.
    request : Request
        FastAPI request — used to retrieve singletons from ``app.state``.
    """
    body = copy.deepcopy(body)
    for field in ("metadata", "config", "context"):
        if hasattr(body, field):
            setattr(body, field, clean_task_policy_controls(getattr(body, field)))
    bridge = get_stream_bridge(request)
    run_mgr = get_run_manager(request)
    run_ctx = get_run_context(request)

    existing = await run_ctx.thread_store.get(thread_id)
    config = build_run_config(thread_id, body.config, body.metadata, assistant_id=body.assistant_id)
    # Merge runtime options before checking durable NDT scope or choosing a factory.
    merge_run_context_overrides(config, getattr(body, "context", None))
    inject_authenticated_user_context(config, request)
    await validate_ndt_run(thread_id, existing, body.assistant_id, config, body.metadata)
    apply_execution_mode_budget(config, run_ctx.app_config)
    agent_factory = resolve_agent_factory(body.assistant_id, config=config)
    assistant_id = "ndt" if _runtime_container_value(config, "agent_name") == "ndt" else body.assistant_id
    thread_metadata = dict(body.metadata or {})
    thread_metadata.pop(TEMPLATE_REFS_KEY, None)
    thread_metadata.pop(NDT_DELIVERY_KEY, None)
    if assistant_id == "ndt":
        _reject_ndt_graph_controls(body)
        graph_input = _normalize_ndt_input(body.input)
        from app.gateway.approval_service import request_principal
        principal = request_principal(request, thread_id)
        thread_metadata.update(source="ndt-workbench", project_id=_runtime_container_value(config, "project_id"), ndt_mode=_runtime_container_value(config, "ndt_mode") or "qa")
        if preview_source := _runtime_container_value(config, "ndt_preview_source"):
            thread_metadata["ndt_preview_source"] = preview_source
    else:
        graph_input = normalize_input(body.input)
    disconnect = DisconnectMode.cancel if body.on_disconnect == "cancel" else DisconnectMode.continue_

    body_context = getattr(body, "context", None) or {}
    model_name = body_context.get("model_name")

    # Coerce non-string model_name values to str before truncation.
    if model_name is not None and not isinstance(model_name, str):
        model_name = str(model_name)

    # Validate model against the allowlist when a model_name is provided.
    if model_name:
        app_config = get_app_config()
        resolved = app_config.get_model_config(model_name)
        if resolved is None:
            raise HTTPException(
                status_code=400,
                detail=f"Model {model_name!r} is not in the configured model allowlist",
            )

    try:
        request_user = getattr(request.state, "user", None)
        request_user_id = getattr(request_user, "id", None)
        run_user_id = str(request_user_id) if request_user_id is not None else None
        record = await run_mgr.create_or_reject(
            thread_id,
            assistant_id,
            on_disconnect=disconnect,
            metadata={**(body.metadata or {}), **({**{key: _runtime_container_value(config, key)
                for key in ("ndt_web_search_enabled", "ndt_auto_approve_tools", "ndt_document_preview", "ndt_preview_source", TEMPLATE_REFS_KEY)},
                **_new_ndt_protocol_markers(run_ctx.app_config)} if assistant_id == "ndt" else {})},
            kwargs={"input": {"messages": [message.model_dump(mode="json") for message in graph_input["messages"]]}
                    if assistant_id == "ndt" else body.input, "config": body.config},
            multitask_strategy=body.multitask_strategy,
            model_name=model_name,
            user_id=run_user_id,
        )
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UnsupportedStrategyError as exc:
        raise HTTPException(status_code=501, detail=str(exc)) from exc

    # Upsert thread metadata so the thread appears in /threads/search,
    # even for threads that were never explicitly created via POST /threads
    # (e.g. stateless runs).
    try:
        if existing is None:
            await run_ctx.thread_store.create(
                thread_id,
                assistant_id=assistant_id,
                metadata=thread_metadata,
            )
        else:
            await run_ctx.thread_store.update_status(thread_id, "running")
    except Exception:
        logger.warning("Failed to upsert thread_meta for %s (non-fatal)", sanitize_log_param(thread_id))

    stream_modes = normalize_stream_modes(body.stream_mode)

    if assistant_id == "ndt":
        from app.gateway.approval_service import prepare_controller
        try:
            run_ctx = await prepare_controller(record, config, run_ctx,
                                               request_message=graph_input["messages"][0], principal=principal)
        except BaseException:
            await asyncio.shield(run_mgr.restore_continuation_claim(record, RunStatus.error))
            await finish_unstarted_stream(bridge, record)
            raise

    attached = await run_mgr.attach_continuation(
        record, lambda: run_agent(
            bridge,
            run_mgr,
            record,
            ctx=run_ctx,
            agent_factory=agent_factory,
            graph_input=graph_input,
            config=config,
            stream_modes=stream_modes,
            stream_subgraphs=body.stream_subgraphs,
            interrupt_before=body.interrupt_before,
            interrupt_after=body.interrupt_after,
        )
    )
    if not attached:
        await finish_unstarted_stream(bridge, record)

    # Title sync is handled by worker.py's finally block which reads the
    # title from the checkpoint and calls thread_store.update_display_name
    # after the run completes.

    return record


async def finish_unstarted_stream(bridge: StreamBridge, record: RunRecord) -> None:
    """Close a stopped segment when no worker was installed to emit its END."""
    if (record.status in {RunStatus.success, RunStatus.error, RunStatus.timeout, RunStatus.interrupted}
            and (record.task is None or record.task.done())):
        await bridge.publish_end(record.run_id)


async def sse_consumer(
    bridge: StreamBridge,
    record: RunRecord,
    request: Request,
    run_mgr: RunManager,
):
    """Async generator that yields SSE frames from the bridge.

    The ``finally`` block implements ``on_disconnect`` semantics:
    - ``cancel``: abort the background task on client disconnect.
    - ``continue``: let the task run; events are discarded.
    """
    last_event_id = request.headers.get("Last-Event-ID")
    subscribe = bridge.subscribe_execution if request.headers.get("X-NDT-Execution-Stream") == "1" else bridge.subscribe
    try:
        async for entry in subscribe(record.run_id, last_event_id=last_event_id):
            if await request.is_disconnected():
                break

            if entry is HEARTBEAT_SENTINEL:
                yield ": heartbeat\n\n"
                continue

            if entry is END_SENTINEL:
                yield format_sse("end", None, event_id=entry.id or None)
                return

            yield format_sse(entry.event, entry.data, event_id=entry.id or None)

    finally:
        if record.status in (RunStatus.pending, RunStatus.running):
            if record.on_disconnect == DisconnectMode.cancel:
                await run_mgr.cancel(record.run_id)


async def wait_for_run_completion(
    bridge: StreamBridge,
    record: RunRecord,
    request: Request,
    run_mgr: RunManager,
) -> bool:
    """Block until the run publishes ``END_SENTINEL``, honouring on_disconnect.

    The non-streaming ``/wait`` endpoints used to ``await record.task``
    directly with no disconnect handling.  When the client (or an
    intermediate HTTP proxy) timed out during a long tool call such as
    ``pip install``, the handler would swallow ``CancelledError`` and
    serialize whatever checkpoint happened to exist — masking a half-finished
    run as a normal completion (issue #3265).

    This helper consumes the same bridge that ``sse_consumer`` does so the
    wait path shares its disconnect semantics: each wake-up polls
    ``request.is_disconnected()``; on a real disconnect it cancels the
    background run when ``record.on_disconnect`` is ``cancel``.  The bridge's
    heartbeat sentinels guarantee at least one wake-up per
    ``heartbeat_interval`` even when the agent emits no events for a while.

    Returns:
        ``True`` when ``END_SENTINEL`` was observed (run reached a terminal
        state), ``False`` when the loop exited because the client
        disconnected.  Callers must skip checkpoint serialization on
        ``False`` so a partial checkpoint is not returned as a normal
        response.
    """
    completed = False
    try:
        async for entry in bridge.subscribe(record.run_id):
            # END_SENTINEL means the run reached a terminal state; honour it
            # even if the client just disconnected so the caller still serializes
            # the real final checkpoint.
            if entry is END_SENTINEL:
                completed = True
                return True
            if await request.is_disconnected():
                break
            # Heartbeats and regular events: keep waiting for END_SENTINEL.
        return completed
    finally:
        if not completed and record.status in (RunStatus.pending, RunStatus.running):
            if record.on_disconnect == DisconnectMode.cancel:
                await run_mgr.cancel(record.run_id)
