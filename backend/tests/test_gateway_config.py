"""Authentication defaults protect direct Gateway startup."""

import logging

import pytest
from fastapi.testclient import TestClient

from app.gateway.config import GatewayConfig, get_gateway_config


def test_authentication_is_enabled_without_environment_override(monkeypatch):
    monkeypatch.delenv("GATEWAY_ENABLE_LOCAL_AUTH", raising=False)
    assert GatewayConfig().enable_local_auth is True
    assert get_gateway_config().enable_local_auth is True


def test_default_app_rejects_anonymous_protected_request(monkeypatch):
    # The first import also constructs the ASGI app and caches the environment.
    monkeypatch.delenv("GATEWAY_ENABLE_LOCAL_AUTH", raising=False)
    from app.gateway.app import create_app

    response = TestClient(create_app()).get("/api/models")
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "not_authenticated"


def test_explicit_authentication_opt_out_warns_without_secrets(monkeypatch, caplog):
    from types import SimpleNamespace

    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "false")
    monkeypatch.setenv("ADMIN_BOOTSTRAP_TOKEN", "config-test-private-secret")
    with caplog.at_level(logging.WARNING):
        from app.gateway.app import create_app
        from app.gateway.auth_middleware import AuthMiddleware
        from app.gateway.deps import get_config

        config = get_gateway_config()
    assert config.enable_local_auth is False
    assert "SECURITY: Local authentication is disabled" in caplog.text
    assert "config-test-private-secret" not in caplog.text
    app = create_app()
    auth = next(middleware for middleware in app.user_middleware if middleware.cls is AuthMiddleware)
    assert auth.kwargs["enforce_local_auth"] is False
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(models=[], token_usage=SimpleNamespace(enabled=True))
    assert TestClient(app).get("/api/models").status_code == 200


@pytest.mark.parametrize("setting", ["", "0", "flase", "unexpected-value"])
def test_invalid_authentication_setting_fails_closed(monkeypatch, setting):
    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", setting)
    with pytest.raises(ValueError, match="GATEWAY_ENABLE_LOCAL_AUTH must be true or false"):
        get_gateway_config()
