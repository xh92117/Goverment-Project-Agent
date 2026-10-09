"""Shared input accounting. Counts never call a model or inspect hidden reasoning."""

import json

from langchain_core.utils.function_calling import convert_to_openai_tool


def available_input(model, config):
    profile = getattr(model, "profile", None) or {}
    capacity = profile.get("max_input_tokens")
    capacity = min(config.max_input_tokens, capacity) if isinstance(capacity, int) and capacity > 0 else config.max_input_tokens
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


def input_payload(messages, system=None, tools=()):
    return {"system": system.model_dump(mode="json") if system else None,
        "messages": [message.model_dump(mode="json") for message in messages],
        "tools": [convert_to_openai_tool(tool) for tool in tools]}


def context_budget(model, config, messages, system=None, tools=()):
    payload = input_payload(messages, system, tools)
    used, method = count_input(payload, model)
    return {"used_tokens": used, "input_limit": available_input(model, config),
        "count_method": method,
        "model_name": getattr(model, "model_name", None) or getattr(model, "model", None),
        "reserved_output_tokens": config.reserve_output_tokens, "safety_margin_tokens": config.safety_margin_tokens}
