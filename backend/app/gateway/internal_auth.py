"""Authentication for trusted Gateway internal callers."""

from __future__ import annotations

import hmac
import os
import re
import secrets
from types import SimpleNamespace

INTERNAL_AUTH_HEADER_NAME = "X-Agent-Base-Internal-Token"
LEGACY_INTERNAL_AUTH_HEADER_NAME = "X-DeerFlow-Internal-Token"
INTERNAL_AUTH_ENV_VAR = "AGENT_BASE_INTERNAL_AUTH_TOKEN"
LEGACY_INTERNAL_AUTH_ENV_VAR = "DEER_FLOW_INTERNAL_AUTH_TOKEN"
INTERNAL_SYSTEM_ROLE = "internal"
INTERNAL_USER_ID = "default"
INTERNAL_CALLER_HEADER_NAME = "X-Agent-Base-Internal-Caller"
INTERNAL_CHANNELS_CALLER = "channels"
REQUIRE_INTERNAL_AUTH_ENV_VAR = "AGENT_BASE_REQUIRE_INTERNAL_AUTH"


def _load_internal_auth_token() -> str | None:
    token = os.environ.get(INTERNAL_AUTH_ENV_VAR) or os.environ.get(LEGACY_INTERNAL_AUTH_ENV_VAR)
    return token.strip() or None if token is not None else None


# A worker uses one explicit deployment token. Rotate it by replacing the
# deployment secret and restarting all Gateway/channel workers together.
_INTERNAL_AUTH_TOKEN = _load_internal_auth_token()


def validate_internal_auth_configuration(channels: object = None) -> None:
    """Fail startup when deployment or enabled channels require a missing token."""
    required = os.environ.get(REQUIRE_INTERNAL_AUTH_ENV_VAR, "").strip().lower()
    if required not in {"", "0", "false", "no", "1", "true", "yes"}:
        raise RuntimeError(f"{REQUIRE_INTERNAL_AUTH_ENV_VAR} must be a boolean")
    channels_enabled = isinstance(channels, dict) and any(
        isinstance(config, dict) and config.get("enabled") for config in channels.values()
    )
    if (required in {"1", "true", "yes"} or channels_enabled) and _INTERNAL_AUTH_TOKEN is None:
        raise RuntimeError(f"{INTERNAL_AUTH_ENV_VAR} must be explicitly configured for internal Gateway calls")


def create_internal_auth_headers() -> dict[str, str]:
    """Authenticate the single supported deployment caller: IM channels."""
    if _INTERNAL_AUTH_TOKEN is None:
        raise RuntimeError(f"{INTERNAL_AUTH_ENV_VAR} is not configured; internal Gateway authentication is disabled")
    return {
        INTERNAL_AUTH_HEADER_NAME: _INTERNAL_AUTH_TOKEN,
        INTERNAL_CALLER_HEADER_NAME: INTERNAL_CHANNELS_CALLER,
    }


def is_valid_internal_auth_token(token: str | None) -> bool:
    """Return True when *token* matches this Gateway worker's internal token."""
    return bool(token and _INTERNAL_AUTH_TOKEN) and secrets.compare_digest(token.encode(), _INTERNAL_AUTH_TOKEN.encode())


def get_internal_permissions(method: str, path: str, raw_path: bytes) -> list[str] | None:
    """Exact channel call allowlist; encoded or ambiguous paths fail closed."""
    if raw_path != path.encode("ascii", errors="replace"):
        return None
    if method == "GET" and path in {"/api/models", "/api/memory"}:
        return []
    if method == "POST" and path == "/api/threads":
        return ["threads:write"]
    if method == "POST" and re.fullmatch(r"/api/threads/[A-Za-z0-9_-]+/runs/(?:wait|stream)", path):
        return ["runs:create"]
    return None


def get_internal_user():
    """Return the synthetic user used for trusted internal channel calls."""
    return SimpleNamespace(id=INTERNAL_USER_ID, system_role=INTERNAL_SYSTEM_ROLE, internal_caller=INTERNAL_CHANNELS_CALLER)


def internal_credential_epoch() -> str:
    """Identify this worker's deployment credential without persisting the secret."""
    if _INTERNAL_AUTH_TOKEN is None:
        raise PermissionError("Internal Gateway authentication is unavailable")
    return hmac.digest(_INTERNAL_AUTH_TOKEN.encode(), b"ndt-task-principal-v1:channels", "sha256").hex()


def check_internal_principal(principal: dict, *, owner: str, thread_id: str):
    """Recheck the original channel capability; token rotation requires restart."""
    ingress = principal.get("ingress")
    if (owner != INTERNAL_USER_ID or principal.get("kind") != "internal_channels"
            or principal.get("caller") != INTERNAL_CHANNELS_CALLER or ingress not in {"wait", "stream"}
            or not isinstance(principal.get("token_epoch"), str)
            or not secrets.compare_digest(principal["token_epoch"], internal_credential_epoch())):
        raise PermissionError("Internal execution identity is no longer valid")
    path = f"/api/threads/{thread_id}/runs/{ingress}"
    if "runs:create" not in (get_internal_permissions("POST", path, path.encode("utf-8")) or []):
        raise PermissionError("Internal execution capability is no longer available")
    return get_internal_user()
