"""Tests for Gateway internal auth token handling."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


def _load_internal_auth_module():
    module_path = Path(__file__).resolve().parents[1] / "app" / "gateway" / "internal_auth.py"
    spec = importlib.util.spec_from_file_location("agent_base_test_internal_auth", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_internal_auth_uses_legacy_shared_env_token(monkeypatch):
    monkeypatch.delenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("DEER_FLOW_INTERNAL_AUTH_TOKEN", "shared-token")
    reloaded = _load_internal_auth_module()
    try:
        headers = reloaded.create_internal_auth_headers()

        assert headers[reloaded.INTERNAL_AUTH_HEADER_NAME] == "shared-token"
        assert reloaded.is_valid_internal_auth_token("shared-token") is True
        assert reloaded.is_valid_internal_auth_token("other-token") is False
    finally:
        monkeypatch.delenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", raising=False)
        monkeypatch.delenv("DEER_FLOW_INTERNAL_AUTH_TOKEN", raising=False)
        _load_internal_auth_module()


def test_internal_auth_prefers_agent_base_env_token(monkeypatch):
    monkeypatch.setenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", "agent-base-token")
    monkeypatch.setenv("DEER_FLOW_INTERNAL_AUTH_TOKEN", "legacy-token")
    reloaded = _load_internal_auth_module()
    try:
        headers = reloaded.create_internal_auth_headers()

        assert headers[reloaded.INTERNAL_AUTH_HEADER_NAME] == "agent-base-token"
        assert reloaded.is_valid_internal_auth_token("agent-base-token") is True
        assert reloaded.is_valid_internal_auth_token("legacy-token") is False
    finally:
        monkeypatch.delenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", raising=False)
        monkeypatch.delenv("DEER_FLOW_INTERNAL_AUTH_TOKEN", raising=False)
        _load_internal_auth_module()


def test_internal_auth_missing_configuration_disables_authentication(monkeypatch):
    monkeypatch.delenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DEER_FLOW_INTERNAL_AUTH_TOKEN", raising=False)
    reloaded = _load_internal_auth_module()
    try:
        assert reloaded.is_valid_internal_auth_token("arbitrary-token") is False
        assert reloaded.is_valid_internal_auth_token(None) is False
        with pytest.raises(RuntimeError, match="authentication is disabled"):
            reloaded.create_internal_auth_headers()
    finally:
        _load_internal_auth_module()


def test_internal_auth_headers_bind_fixed_channels_caller(monkeypatch):
    monkeypatch.setenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", "explicit-test-token")
    module = _load_internal_auth_module()
    assert module.create_internal_auth_headers()[module.INTERNAL_CALLER_HEADER_NAME] == "channels"
    assert module.get_internal_user().internal_caller == "channels"
    with pytest.raises(TypeError):
        module.create_internal_auth_headers(caller="admin")


def test_internal_auth_rotation_requires_new_worker(monkeypatch):
    monkeypatch.setenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", "old-test-token")
    module = _load_internal_auth_module()
    monkeypatch.setenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", "new-test-token")
    assert module.is_valid_internal_auth_token("old-test-token") is True
    assert module.is_valid_internal_auth_token("new-test-token") is False
    new_worker = _load_internal_auth_module()
    assert new_worker.is_valid_internal_auth_token("old-test-token") is False
    assert new_worker.is_valid_internal_auth_token("new-test-token") is True


@pytest.mark.parametrize("token", [None, "", "   "])
def test_internal_auth_required_deployment_rejects_missing_token(monkeypatch, token):
    monkeypatch.delenv("DEER_FLOW_INTERNAL_AUTH_TOKEN", raising=False)
    if token is None:
        monkeypatch.delenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", raising=False)
    else:
        monkeypatch.setenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", token)
    monkeypatch.setenv("AGENT_BASE_REQUIRE_INTERNAL_AUTH", "true")
    with pytest.raises(RuntimeError, match="must be explicitly configured"):
        _load_internal_auth_module().validate_internal_auth_configuration()


def test_internal_auth_enabled_channel_requires_token(monkeypatch):
    monkeypatch.delenv("AGENT_BASE_INTERNAL_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("DEER_FLOW_INTERNAL_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_BASE_REQUIRE_INTERNAL_AUTH", raising=False)
    module = _load_internal_auth_module()
    module.validate_internal_auth_configuration({"dingtalk": {"enabled": False}})
    with pytest.raises(RuntimeError, match="must be explicitly configured"):
        module.validate_internal_auth_configuration({"dingtalk": {"enabled": True}})


def test_internal_auth_invalid_required_flag_rejected(monkeypatch):
    monkeypatch.setenv("AGENT_BASE_REQUIRE_INTERNAL_AUTH", "treu")
    with pytest.raises(RuntimeError, match="must be a boolean"):
        _load_internal_auth_module().validate_internal_auth_configuration()
