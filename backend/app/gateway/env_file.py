"""Small, formatting-preserving helpers for project ``.env`` files."""

from __future__ import annotations

import os
import re
from pathlib import Path

from fastapi import HTTPException

from deerflow.config.settings_env import SETTINGS_ENV_PATH, is_settings_env_key

_SAFE_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:@%+=,\-]+$")


def env_path_for_config(config_path: Path) -> Path:
    """Use a separate writable settings file when deployment secrets are sealed."""
    if configured_path := os.environ.get(SETTINGS_ENV_PATH):
        return Path(configured_path)
    return config_path.parent / ".env"


def _parse_env_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
        if raw.strip().startswith('"'):
            value = value.replace(r"\"", '"').replace(r"\\", "\\")
    return value


def read_env_file(env_path: Path) -> dict[str, str]:
    """Read simple KEY=value entries while ignoring comments and blank lines."""
    configured_path = os.environ.get(SETTINGS_ENV_PATH)
    if configured_path and env_path == Path(configured_path):
        deployment_path = Path(os.environ.get("AGENT_BASE_DEPLOYMENT_ENV_PATH", str(env_path.parent / ".env")))
        values = read_env_file(deployment_path) if deployment_path != env_path else {}
        values.update({key: value for key, value in _read_env_file(env_path).items() if is_settings_env_key(key)})
        return values
    return _read_env_file(env_path)


def _read_env_file(env_path: Path) -> dict[str, str]:
    if not env_path.exists():
        return {}
    values: dict[str, str] = {}
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            values[key] = _parse_env_value(value)
    return values


def _format_env_value(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise HTTPException(status_code=400, detail="Environment values cannot contain newlines")
    if value and _SAFE_ENV_VALUE_RE.fullmatch(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', r"\"") + '"'


def write_env_values(env_path: Path, updates: dict[str, str | None]) -> None:
    """Update selected keys without rewriting unrelated .env content."""
    configured_path = os.environ.get(SETTINGS_ENV_PATH)
    if configured_path and env_path == Path(configured_path) and any(not is_settings_env_key(key) for key in updates):
        raise HTTPException(status_code=400, detail="This deployment only permits model and PDF parser credentials in its settings file")
    if configured_path and env_path == Path(configured_path):
        # An empty overlay value masks a credential from the sealed deployment
        # file; deleting the key would restore it on the next restart.
        updates = {key: "" if value is None else value for key, value in updates.items()}
    env_path.parent.mkdir(parents=True, exist_ok=True)
    if configured_path and env_path == Path(configured_path):
        env_path.touch(mode=0o600, exist_ok=True)
    existing_lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    seen: set[str] = set()
    output: list[str] = []

    for raw_line in existing_lines:
        stripped = raw_line.strip()
        prefix = ""
        line = stripped
        if line.startswith("export "):
            prefix = "export "
            line = line.removeprefix("export ").lstrip()
        if not line or line.startswith("#") or "=" not in line:
            output.append(raw_line)
            continue

        key = line.split("=", 1)[0].strip()
        if key not in updates:
            output.append(raw_line)
            continue

        seen.add(key)
        value = updates[key]
        if value is None:
            continue
        output.append(f"{prefix}{key}={_format_env_value(value)}")

    for key, value in updates.items():
        if key in seen or value is None:
            continue
        output.append(f"{key}={_format_env_value(value)}")

    env_path.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
    if configured_path and env_path == Path(configured_path):
        env_path.chmod(0o600)
