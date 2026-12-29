"""Tests for the global AuthMiddleware (fail-closed safety net)."""

import pytest
from starlette.testclient import TestClient

from app.gateway.auth_middleware import AuthMiddleware, _is_public

# ── _is_public unit tests ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/health",
        "/health/",
        "/docs",
        "/docs/",
        "/redoc",
        "/openapi.json",
        "/api/v1/auth/login/local",
        "/api/v1/auth/register",
        "/api/v1/auth/logout",
        "/api/v1/auth/setup-status",
    ],
)
def test_public_paths(path: str):
    assert _is_public(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "/api/models",
        "/api/mcp/config",
        "/api/memory",
        "/api/skills",
        "/api/threads/123",
        "/api/threads/123/uploads",
        "/api/agents",
        "/api/channels",
        "/api/runs/stream",
        "/api/threads/123/runs",
        "/api/v1/auth/me",
        "/api/v1/auth/change-password",
    ],
)
def test_protected_paths(path: str):
    assert _is_public(path) is False


# ── Trailing slash / normalization edge cases ─────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/auth/login/local/",
        "/api/v1/auth/register/",
        "/api/v1/auth/logout/",
        "/api/v1/auth/setup-status/",
    ],
)
def test_public_auth_paths_with_trailing_slash(path: str):
    assert _is_public(path) is True


@pytest.mark.parametrize(
    "path",
    [
        "/api/models/",
        "/api/v1/auth/me/",
        "/api/v1/auth/change-password/",
    ],
)
def test_protected_paths_with_trailing_slash(path: str):
    assert _is_public(path) is False


def test_unknown_api_path_is_protected():
    """Fail-closed: any new /api/* path is protected by default."""
    assert _is_public("/api/new-feature") is False
    assert _is_public("/api/v2/something") is False
    assert _is_public("/api/v1/auth/new-endpoint") is False


# ── Middleware integration tests ──────────────────────────────────────────


def _make_app():
    """Create a minimal FastAPI app with AuthMiddleware for testing."""
    from fastapi import FastAPI

    app = FastAPI()
    app.add_middleware(AuthMiddleware)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/api/v1/auth/me")
    async def auth_me():
        return {"id": "1", "email": "test@test.com"}

    @app.get("/api/v1/auth/setup-status")
    async def setup_status():
        return {"needs_setup": False}

    @app.get("/api/models")
    async def models_get():
        return {"models": []}

    @app.put("/api/mcp/config")
    async def mcp_put():
        return {"ok": True}

    @app.delete("/api/threads/abc")
    async def thread_delete():
        return {"ok": True}

    @app.patch("/api/threads/abc")
    async def thread_patch():
        return {"ok": True}

    @app.post("/api/threads/abc/runs/stream")
    async def stream():
        return {"ok": True}

    @app.get("/api/future-endpoint")
    async def future():
        return {"ok": True}

    return app


@pytest.fixture
def client():
    return TestClient(_make_app())


@pytest.fixture
def internal_headers(monkeypatch):
    from app.gateway import internal_auth

    monkeypatch.setattr(internal_auth, "_INTERNAL_AUTH_TOKEN", "isolated-internal-test-token")
    return internal_auth.create_internal_auth_headers()


def test_public_path_no_cookie(client):
    res = client.get("/health")
    assert res.status_code == 200


def test_public_auth_path_no_cookie(client):
    """Public auth endpoints (login/register) pass without cookie."""
    res = client.get("/api/v1/auth/setup-status")
    assert res.status_code == 200


def test_protected_auth_path_no_cookie(client):
    """/auth/me requires cookie even though it's under /api/v1/auth/."""
    res = client.get("/api/v1/auth/me")
    assert res.status_code == 401


def test_protected_path_no_cookie_returns_401(client):
    res = client.get("/api/models")
    assert res.status_code == 401
    body = res.json()
    assert body["detail"]["code"] == "not_authenticated"


def test_protected_path_with_junk_cookie_rejected(client):
    """Junk cookie → 401. Middleware strictly validates the JWT now
    (AUTH_TEST_PLAN test 7.5.8); it no longer silently passes bad
    tokens through to the route handler."""
    res = client.get("/api/models", cookies={"access_token": "some-token"})
    assert res.status_code == 401


def test_protected_post_no_cookie_returns_401(client):
    res = client.post("/api/threads/abc/runs/stream")
    assert res.status_code == 401


def test_protected_post_with_internal_auth_header_passes(internal_headers):
    app = _make_app()
    client = TestClient(app)

    res = client.post(
        "/api/threads/abc/runs/stream",
        headers=internal_headers,
    )

    assert res.status_code == 200


def test_authenticated_request_writes_tenant_audit_event(monkeypatch, internal_headers):
    events = []
    monkeypatch.setattr(
        "app.gateway.auth_middleware.append_tenant_audit_event",
        lambda **event: events.append(event),
    )
    client = TestClient(_make_app())

    response = client.get("/api/models", headers=internal_headers)

    assert response.status_code == 200
    assert response.headers["x-request-id"]
    assert len(events) == 1
    assert events[0]["user_id"]
    assert events[0]["action"] == "http_request"
    assert events[0]["details"]["method"] == "GET"
    assert events[0]["details"]["path"] == "/api/models"
    assert events[0]["details"]["status_code"] == 200
    assert events[0]["details"]["internal_caller"] == "channels"
    assert internal_headers["X-Agent-Base-Internal-Token"] not in repr(events)


def test_audit_write_failure_is_visible_without_failing_request(monkeypatch, caplog, internal_headers):
    def broken_audit(**_event):
        raise OSError("audit volume unavailable")

    monkeypatch.setattr("app.gateway.auth_middleware.append_tenant_audit_event", broken_audit)
    response = TestClient(_make_app()).get("/api/models", headers=internal_headers)

    assert response.status_code == 200
    assert any("HTTP audit write failed" in record.message for record in caplog.records)


# ── Method matrix: PUT/DELETE/PATCH also protected ────────────────────────


def test_protected_put_no_cookie(client):
    res = client.put("/api/mcp/config")
    assert res.status_code == 401


def test_protected_delete_no_cookie(client):
    res = client.delete("/api/threads/abc")
    assert res.status_code == 401


def test_protected_patch_no_cookie(client):
    res = client.patch("/api/threads/abc")
    assert res.status_code == 401


def test_put_with_junk_cookie_rejected(client):
    """Junk cookie on PUT → 401 (strict JWT validation in middleware)."""
    client.cookies.set("access_token", "tok")
    res = client.put("/api/mcp/config")
    assert res.status_code == 401


def test_delete_with_junk_cookie_rejected(client):
    """Junk cookie on DELETE → 401 (strict JWT validation in middleware)."""
    client.cookies.set("access_token", "tok")
    res = client.delete("/api/threads/abc")
    assert res.status_code == 401


# ── Fail-closed: unknown future endpoints ─────────────────────────────────


def test_unknown_endpoint_no_cookie_returns_401(client):
    """Any new /api/* endpoint is blocked by default without cookie."""
    res = client.get("/api/future-endpoint")
    assert res.status_code == 401


def test_unknown_endpoint_with_junk_cookie_rejected(client):
    """New endpoints are also protected by strict JWT validation."""
    client.cookies.set("access_token", "tok")
    res = client.get("/api/future-endpoint")
    assert res.status_code == 401


@pytest.mark.parametrize("caller", [None, "admin", "unknown", "channels,admin"])
def test_internal_token_requires_fixed_caller(client, internal_headers, caller):
    headers = dict(internal_headers)
    if caller is None:
        headers.pop("X-Agent-Base-Internal-Caller")
    else:
        headers["X-Agent-Base-Internal-Caller"] = caller
    assert client.get("/api/models", headers=headers).status_code == 401


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v1/auth/me"),
        ("GET", "/api/v1/users"),
        ("PUT", "/api/settings"),
        ("PUT", "/api/mcp/config"),
        ("GET", "/api/models/config"),
        ("POST", "/api/models"),
        ("GET", "/api/skills"),
        ("DELETE", "/api/threads/abc"),
        ("PATCH", "/api/threads/abc"),
        ("POST", "/api/threads/abc/state"),
        ("POST", "/api/threads/abc/runs/run/approvals/id/decision"),
        ("POST", "/api/threads/abc/runs/run/resume-delivery"),
        ("POST", "/api/threads/abc/runs/wait/extra"),
        ("POST", "/api/threads/abc/runs/wait/"),
        ("GET", "/api/models/"),
        ("GET", "/api/models-other"),
        ("GET", "/%61pi/models"),
        ("POST", "/api/threads/%61bc/runs/wait"),
        ("POST", "/api/threads/abc%2Fdef/runs/wait"),
    ],
)
def test_internal_credentials_cannot_reach_unlisted_methods_or_paths(client, internal_headers, method, path):
    response = client.request(method, path, headers=internal_headers, follow_redirects=False)
    assert response.status_code == 403
    assert response.json()["detail"] == "Internal caller is not permitted for this endpoint"


def test_cookie_cannot_upgrade_invalid_internal_identity(monkeypatch, client, internal_headers):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    resolver = AsyncMock(return_value=SimpleNamespace(id="admin-account", system_role="admin"))
    monkeypatch.setattr("app.gateway.deps.get_current_user_from_request", resolver)
    headers = {**internal_headers, "X-Agent-Base-Internal-Caller": "admin"}
    client.cookies.set("access_token", "authenticated-cookie")
    assert client.get("/api/models", headers=headers).status_code == 401
    resolver.assert_not_called()


@pytest.fixture
def real_gateway(monkeypatch, internal_headers):
    import importlib
    from types import SimpleNamespace

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore

    from app.gateway.deps import get_config
    from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore

    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "true")
    gateway = importlib.import_module("app.gateway.app")
    app = gateway.create_app()
    app.state.store = InMemoryStore()
    app.state.thread_store = MemoryThreadMetaStore(app.state.store)
    app.state.checkpointer = InMemorySaver()
    app.state.stream_bridge = object()
    app.state.run_manager = object()
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(models=[], token_usage=SimpleNamespace(enabled=True))
    return app


def _channel_csrf_headers(internal_headers):
    return {**internal_headers, "X-CSRF-Token": "isolated-csrf", "Cookie": "csrf_token=isolated-csrf"}


def test_internal_real_routes_create_owned_thread_and_list_models(real_gateway, internal_headers):
    import asyncio

    client = TestClient(real_gateway)
    assert client.get("/api/models", headers=internal_headers).status_code == 200
    response = client.post("/api/threads", json={"thread_id": "channel-thread", "metadata": {"user_id": "spoofed"}}, headers=_channel_csrf_headers(internal_headers))
    assert response.status_code == 200
    assert asyncio.run(real_gateway.state.thread_store.check_access("channel-thread", "default", require_existing=True))
    assert not asyncio.run(real_gateway.state.thread_store.check_access("channel-thread", "another-user", require_existing=True))


@pytest.mark.parametrize("local_auth", ["true", "false"])
@pytest.mark.parametrize("endpoint", ["wait", "stream"])
def test_internal_real_runs_preserve_owner_and_permissions(monkeypatch, real_gateway, internal_headers, local_auth, endpoint):
    import asyncio
    import importlib

    from app.gateway.routers import thread_runs
    from deerflow.runtime import DisconnectMode, RunRecord, RunStatus

    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", local_auth)
    monkeypatch.setattr("app.gateway.config._gateway_config", None)
    mode_app = importlib.import_module("app.gateway.app").create_app()
    for state_name in ("store", "thread_store", "checkpointer", "stream_bridge", "run_manager"):
        setattr(mode_app.state, state_name, getattr(real_gateway.state, state_name))
    asyncio.run(real_gateway.state.thread_store.create("own-thread", user_id="default"))
    asyncio.run(real_gateway.state.thread_store.create("other-thread", user_id="another-user"))
    calls = []

    async def start_run(_body, thread_id, request):
        calls.append((thread_id, request.state.user.id, request.state.auth.permissions))
        return RunRecord(run_id="test-run", thread_id=thread_id, assistant_id="ndt",
                         status=RunStatus.success, on_disconnect=DisconnectMode.cancel, user_id=str(request.state.user.id))

    async def stream_events(*_args):
        yield "event: end\ndata: {}\n\n"

    monkeypatch.setattr(thread_runs, "start_run", start_run)
    monkeypatch.setattr(thread_runs, "sse_consumer", stream_events)
    client = TestClient(mode_app)
    headers = _channel_csrf_headers(internal_headers)
    assert client.post(f"/api/threads/other-thread/runs/{endpoint}", json={}, headers=headers).status_code == 404
    assert client.post(f"/api/threads/missing-thread/runs/{endpoint}", json={}, headers=headers).status_code == 404
    assert client.post(f"/api/threads/own-thread/runs/{endpoint}", json={}, headers=headers).status_code == 200
    assert calls == [("own-thread", "default", ["runs:create"])]


@pytest.mark.parametrize("local_auth", ["true", "false"])
def test_internal_real_gateway_keeps_csrf(monkeypatch, internal_headers, local_auth):
    import importlib

    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", local_auth)
    gateway = importlib.import_module("app.gateway.app")
    client = TestClient(gateway.create_app())
    response = client.post("/api/threads", json={}, headers=internal_headers)
    assert response.status_code == 403
    assert "CSRF token missing" in response.json()["detail"]


def test_internal_auth_off_still_restricts_all_credential_headers(monkeypatch, internal_headers):
    import importlib
    from types import SimpleNamespace

    from app.gateway.deps import get_config

    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", "false")
    gateway = importlib.import_module("app.gateway.app")
    app = gateway.create_app()
    app.dependency_overrides[get_config] = lambda: SimpleNamespace(models=[], token_usage=SimpleNamespace(enabled=True))
    client = TestClient(app)
    assert client.get("/api/models").status_code == 200
    assert client.get("/api/models/config", headers=internal_headers).status_code == 403
    for header in ("X-Agent-Base-Internal-Token", "X-DeerFlow-Internal-Token", "X-Agent-Base-Internal-Caller"):
        assert client.get("/api/models", headers={header: "arbitrary"}).status_code == 401
        response = client.post("/api/threads", headers={header: "arbitrary"})
        assert response.status_code == 403
        assert "CSRF" in response.json()["detail"]
        assert client.post("/api/threads", headers={header: "arbitrary", "X-CSRF-Token": "test", "Cookie": "csrf_token=test"}).status_code == 401
    assert client.get("/health").status_code == 200


def test_gateway_factory_rejects_missing_required_token(monkeypatch):
    import importlib

    gateway = importlib.import_module("app.gateway.app")
    monkeypatch.setattr("app.gateway.internal_auth._INTERNAL_AUTH_TOKEN", None)
    monkeypatch.setenv("AGENT_BASE_REQUIRE_INTERNAL_AUTH", "true")
    with pytest.raises(RuntimeError, match="must be explicitly configured"):
        gateway.create_app()


def test_gateway_lifespan_rejects_enabled_channels_without_token(monkeypatch):
    import asyncio
    import importlib
    from types import SimpleNamespace

    gateway = importlib.import_module("app.gateway.app")
    monkeypatch.delenv("AGENT_BASE_REQUIRE_INTERNAL_AUTH", raising=False)
    monkeypatch.setattr("app.gateway.internal_auth._INTERNAL_AUTH_TOKEN", None)
    monkeypatch.setattr(gateway, "initialize_agent_from_template", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(gateway, "get_app_config", lambda: SimpleNamespace(model_extra={"channels": {"dingtalk": {"enabled": True}}}))

    async def start():
        async with gateway.lifespan(gateway.create_app()):
            raise AssertionError("Gateway must not serve with an enabled unauthenticated channel")

    with pytest.raises(RuntimeError, match="must be explicitly configured"):
        asyncio.run(start())


def test_internal_rejected_endpoint_is_audited_without_token(monkeypatch, client, internal_headers):
    events = []
    monkeypatch.setattr("app.gateway.auth_middleware.append_tenant_audit_event", lambda **event: events.append(event))
    assert client.get("/api/models/config", headers=internal_headers).status_code == 403
    assert len(events) == 1
    assert events[0]["details"]["internal_caller"] == "channels"
    assert events[0]["details"]["status_code"] == 403
    assert internal_headers["X-Agent-Base-Internal-Token"] not in repr(events)


@pytest.mark.parametrize("local_auth", ["true", "false"])
def test_authz_does_not_expand_internal_permissions(monkeypatch, internal_headers, local_auth):
    from fastapi import FastAPI, Request

    from app.gateway.authz import require_auth, require_permission

    monkeypatch.setenv("GATEWAY_ENABLE_LOCAL_AUTH", local_auth)
    app = FastAPI()
    app.add_middleware(AuthMiddleware, enforce_local_auth=local_auth == "true")

    @app.post("/api/threads/abc/runs/stream")
    @require_auth
    @require_permission("threads", "delete")
    async def excessive_permission(request: Request):
        raise AssertionError("A runs:create principal must never acquire threads:delete")

    response = TestClient(app).post("/api/threads/abc/runs/stream", headers=internal_headers)
    assert response.status_code == 403
    assert "threads:delete" in response.json()["detail"]


def test_ordinary_cookie_cannot_create_internal_principal(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import FastAPI, Request

    monkeypatch.setattr("app.gateway.deps.get_current_user_from_request", AsyncMock(return_value=SimpleNamespace(id="normal-account", system_role="user")))
    app = FastAPI()
    app.add_middleware(AuthMiddleware)

    @app.get("/api/models")
    async def identity(request: Request):
        return {"id": request.state.user.id, "role": request.state.user.system_role, "internal_caller": getattr(request.state, "internal_caller", None)}

    client = TestClient(app)
    client.cookies.set("access_token", "validated-normal-session")
    response = client.get("/api/models")
    assert response.json() == {"id": "normal-account", "role": "user", "internal_caller": None}


@pytest.mark.parametrize("local_auth", ["true", "false"])
def test_unconfigured_internal_token_never_authenticates(monkeypatch, local_auth):
    monkeypatch.setattr("app.gateway.internal_auth._INTERNAL_AUTH_TOKEN", None)
    app = _make_app()
    # Both modes still reject explicit internal credentials before any route.
    app.user_middleware[0].kwargs["enforce_local_auth"] = local_auth == "true"
    response = TestClient(app).get("/api/models", headers={"X-Agent-Base-Internal-Token": "arbitrary", "X-Agent-Base-Internal-Caller": "channels"})
    assert response.status_code == 401
