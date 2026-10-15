"""Allowlisted credentials/settings persisted separately from deployment secrets."""

from __future__ import annotations

import os
import re
from pathlib import Path

from dotenv import dotenv_values

SETTINGS_ENV_PATH = "AGENT_BASE_SETTINGS_ENV_PATH"
_MODEL_KEY_PATTERN = re.compile(r"MODEL_[A-Z0-9_]+_API_KEY(?:_[0-9]+)?\Z")
_SETTINGS_KEYS = frozenset({
    "ANTHROPIC_API_KEY", "QIANFAN_API_KEY", "DEEPSEEK_API_KEY", "GEMINI_API_KEY",
    "MINIMAX_API_KEY", "MIMO_API_KEY", "MOONSHOT_API_KEY", "OLLAMA_API_KEY",
    "OPENAI_API_KEY", "OPENROUTER_API_KEY", "DASHSCOPE_API_KEY", "SILICONFLOW_API_KEY",
    "HUNYUAN_API_KEY", "VOLCENGINE_API_KEY", "ZHIPU_API_KEY",
    "MINERU_API_TOKEN", "MINERU_API_BASE_URL", "MINERU_MODEL_VERSION", "MINERU_LANGUAGE",
    "MINERU_TIMEOUT_SECONDS", "MINERU_POLL_INTERVAL_SECONDS", "MINERU_MAX_WAIT_SECONDS",
})


def is_settings_env_key(key: str) -> bool:
    return key in _SETTINGS_KEYS or _MODEL_KEY_PATTERN.fullmatch(key) is not None


def load_settings_env() -> None:
    """Restore editable settings without accepting process/deployment controls."""
    configured_path = os.environ.get(SETTINGS_ENV_PATH)
    if not configured_path:
        return
    # Interpolation is deliberately disabled: a writable setting cannot expand
    # a deployment secret such as ${ADMIN_BOOTSTRAP_TOKEN} into a model key.
    try:
        with Path(configured_path).open(encoding="utf-8") as stream:
            values = dotenv_values(stream=stream, interpolate=False)
    except OSError as exc:
        raise RuntimeError("The configured editable settings file must exist and be readable") from exc
    for key, value in values.items():
        if is_settings_env_key(key) and value is not None:
            os.environ[key] = value
