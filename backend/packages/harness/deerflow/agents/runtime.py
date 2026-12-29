"""Shared agent configuration and summarization; no application prompt imports."""

import logging
from collections.abc import Callable

from langchain_core.messages import AnyMessage
from langchain_core.runnables import RunnableConfig

from deerflow.agents.context_budget import available_input, count_input
from deerflow.agents.memory.summarization_hook import memory_flush_hook
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware, BeforeSummarizationHook
from deerflow.config.app_config import AppConfig, get_app_config
from deerflow.models import create_chat_model

logger = logging.getLogger(__name__)


def _get_runtime_config(config: RunnableConfig) -> dict:
    """Merge legacy configurable options with LangGraph runtime context."""
    cfg = dict(config.get("configurable", {}) or {})
    context = config.get("context", {}) or {}
    if isinstance(context, dict):
        cfg.update(context)
    return cfg


def _resolve_model_name(requested_model_name: str | None = None, *, app_config: AppConfig | None = None) -> str:
    """Resolve a runtime model name safely, falling back to default if invalid. Returns None if no models are configured."""
    app_config = app_config or get_app_config()
    default_model_name = app_config.models[0].name if app_config.models else None
    if default_model_name is None:
        raise ValueError("No chat models are configured. Please configure at least one model in config.yaml.")

    if requested_model_name and app_config.get_model_config(requested_model_name):
        return requested_model_name

    if requested_model_name and requested_model_name != default_model_name:
        logger.warning(f"Model '{requested_model_name}' not found in config; fallback to default model '{default_model_name}'.")
    return default_model_name


def _create_summarization_middleware(
    *,
    app_config: AppConfig | None = None,
    memory_enabled: bool = True,
    memory_scope: dict | None = None,
    preserve_current_turn: bool = False,
    archive_before_summarization=None,
    async_model_call=None,
    message_projection: Callable[[list[AnyMessage]], list[AnyMessage]] | None = None,
) -> AgentBaseSummarizationMiddleware | None:
    """Create and configure the summarization middleware from config."""
    resolved_app_config = app_config or get_app_config()
    config = resolved_app_config.summarization

    if not config.enabled:
        return None

    # Prepare trigger parameter
    trigger = None
    # NDT binds its complete lead-model input budget after construction. Avoid
    # resolving a legacy fraction against a different/unknown summary model.
    if config.trigger is not None and not preserve_current_turn:
        if isinstance(config.trigger, list):
            trigger = [t.to_tuple() for t in config.trigger]
        else:
            trigger = config.trigger.to_tuple()

    # Prepare keep parameter
    keep = config.keep.to_tuple()

    # Prepare model parameter.
    # Bind "middleware:summarize" tag so RunJournal identifies these LLM calls
    # as middleware rather than lead_agent (SummarizationMiddleware is a
    # LangChain built-in, so we tag the model at creation time).
    # attach_tracing=False because the graph-level RunnableConfig (set in
    # ``_make_lead_agent``) already carries tracing callbacks; binding them
    # again at the model level would emit duplicate spans and break
    # ``session_id`` / ``user_id`` propagation.
    retry_options = {"managed_retries": True} if async_model_call is not None else {}
    if config.model_name:
        model = create_chat_model(name=config.model_name, thinking_enabled=False, app_config=resolved_app_config, attach_tracing=False, **retry_options)
    else:
        model = create_chat_model(thinking_enabled=False, app_config=resolved_app_config, attach_tracing=False, **retry_options)
    summary_input_bytes_limit = None
    if archive_before_summarization or preserve_current_turn:
        memory_limits = resolved_app_config.memory.engineering
        summary_input_bytes_limit = available_input(model, memory_limits)
    model = model.with_config(tags=["middleware:summarize"])

    # Prepare kwargs
    kwargs = {
        "model": model,
        "trigger": trigger,
        "keep": keep,
        "trim_tokens_to_summarize": None if preserve_current_turn else config.trim_tokens_to_summarize,
    }

    if config.summary_prompt is not None:
        kwargs["summary_prompt"] = config.summary_prompt

    hooks: list[BeforeSummarizationHook] = []
    if memory_enabled and resolved_app_config.memory.enabled:
        from functools import partial

        hooks.append(partial(memory_flush_hook, memory_scope=memory_scope) if memory_scope else memory_flush_hook)

    # The logic below relies on two assumptions holding true: this factory is
    # the sole entry point for AgentBaseSummarizationMiddleware, and the runtime
    # config is not expected to change after startup.
    skills_container_path = resolved_app_config.skills.container_path or "/mnt/skills"

    return AgentBaseSummarizationMiddleware(
        **kwargs,
        skills_container_path=skills_container_path,
        skill_file_read_tool_names=config.skill_file_read_tool_names,
        before_summarization=hooks,
        archive_before_summarization=archive_before_summarization,
        async_model_call=async_model_call,
        summary_input_bytes_limit=summary_input_bytes_limit,
        summary_input_counter=lambda text: count_input(text, model)[0],
        message_projection=message_projection,
        preserve_current_turn=preserve_current_turn,
        preserve_recent_skill_count=config.preserve_recent_skill_count,
        preserve_recent_skill_tokens=config.preserve_recent_skill_tokens,
        preserve_recent_skill_tokens_per_skill=config.preserve_recent_skill_tokens_per_skill,
    )
