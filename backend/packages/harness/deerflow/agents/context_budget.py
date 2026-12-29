"""Count provider-bound input without model calls or exporting message contents."""

import json

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import SystemMessage, convert_to_openai_messages
from langchain_core.utils.function_calling import convert_to_openai_tool

from deerflow.runtime.diagnostics import record

NDT_COMPRESSION_THRESHOLD_PERCENT = 85


def available_input(model, config):
    model_name = getattr(model, "model_name", None) or getattr(model, "model", None)
    model_windows = getattr(config, "model_context_windows", {})
    configured_window = model_windows.get(model_name, config.max_input_tokens)
    profile = getattr(model, "profile", None) or {}
    provider_limit = profile.get("max_input_tokens")
    capacity = min(configured_window, provider_limit) if isinstance(provider_limit, int) and provider_limit > 0 else configured_window
    output = getattr(model, "max_tokens", None) or getattr(model, "max_output_tokens", None)
    reserve = max(config.reserve_output_tokens, output) if isinstance(output, int) and output > 0 else config.reserve_output_tokens
    return max(0, capacity - reserve - config.safety_margin_tokens)


def count_input(value, model):
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    # ponytail: use only a known tokenizer; never silently substitute GPT's
    # tokenizer for DeepSeek/Qwen. Unknown models retain the safe byte ceiling.
    tokenizer = getattr(model, "custom_get_token_ids", None)
    if callable(tokenizer):
        return len(tokenizer(text)), "model_estimate"
    name = getattr(model, "tiktoken_model_name", None) or getattr(model, "model_name", None)
    if name:
        try:
            import tiktoken

            from deerflow.agents.memory.prompt import _get_tiktoken_encoding
            encoding = _get_tiktoken_encoding(tiktoken.encoding_name_for_model(name))
            if encoding is not None:
                return len(encoding.encode(text, disallowed_special=())), "model_estimate"
        except (KeyError, ImportError, OSError, ValueError):
            pass
    return len(text.encode("utf-8")), "byte_upper_bound"


def input_payload(messages, system=None, tools=(), *, model=None):
    messages = [*([system] if system else []), *messages]
    definitions = [convert_to_openai_tool(tool) for tool in tools]
    # Reuse the installed provider's pure serializer, including protocol fields
    # it actually replays. Checkpoint IDs, usage and audit metadata are not input.
    serializer = getattr(model, "_get_request_payload", None)
    if callable(serializer):
        payload = serializer(messages, **({"tools": definitions} if definitions else {}))
        return {key: payload[key] for key in ("messages", "input", "instructions", "tools") if key in payload}
    return {"messages": convert_to_openai_messages(messages), "tools": definitions}


def context_budget(model, config, messages, system=None, tools=()):
    payload = input_payload(messages, system, tools, model=model)
    used, method = count_input(payload, model)
    return {"used_tokens": used, "input_limit": available_input(model, config),
        "count_method": method,
        "model_name": getattr(model, "model_name", None) or getattr(model, "model", None),
        "compression_threshold_percent": NDT_COMPRESSION_THRESHOLD_PERCENT,
        "reserved_output_tokens": config.reserve_output_tokens, "safety_margin_tokens": config.safety_margin_tokens}


def bind_input_budget(summarization, model, config, prompt, tools, *, injection_allowance=0):
    if summarization is None:
        return
    system = SystemMessage(prompt)
    project_messages = getattr(summarization, "message_projection", None)
    def under_input_pressure(messages):
        if project_messages is not None:
            messages = project_messages(messages)
        budget = context_budget(model, config, messages, system, tools)
        # Use the same pressure boundary as the frontend, including rules,
        # tools and any memory that may be injected after the summary hook.
        return (budget["used_tokens"] + injection_allowance) * 100 >= budget["input_limit"] * NDT_COMPRESSION_THRESHOLD_PERCENT
    summarization.input_budget_check = under_input_pressure


def emit_context_budget(budget):
    from langgraph.config import get_stream_writer
    record("context.input_used", budget["used_tokens"])
    record("context.input_limit", budget["input_limit"])
    if budget["used_tokens"] * 100 >= budget["input_limit"] * NDT_COMPRESSION_THRESHOLD_PERCENT:
        record("context.pressure")
    if budget["used_tokens"] > budget["input_limit"]:
        record("context.over_limit")
    if budget.get("count_method") in {"model_estimate", "byte_upper_bound"}:
        record("context." + budget["count_method"])
    try:
        get_stream_writer()({"type": "context_budget", "budget": budget})
    except RuntimeError:
        pass  # Direct offline middleware calls have no stream runtime.


class ContextBudgetMiddleware(AgentMiddleware):
    """Keep NDT's request budget active even when scoped memory is disabled."""

    def __init__(self, config, *, summarization_enabled):
        self.config = config
        self.summarization_enabled = summarization_enabled

    async def awrap_model_call(self, request, handler):
        budget = context_budget(request.model, self.config, request.messages, request.system_message, request.tools)
        budget["summarization_enabled"] = self.summarization_enabled
        emit_context_budget(budget)
        if budget["used_tokens"] > budget["input_limit"]:
            reason = "自动压缩未开启，请先启用自动摘要" if not self.summarization_enabled else "完整当前轮或必要规则仍超过预算，请缩小请求或在新会话中接续"
            raise RuntimeError(f"当前输入的预算估算超过上限，已保留历史并暂停；{reason}。")
        return await handler(request)
