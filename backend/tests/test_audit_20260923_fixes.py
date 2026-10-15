"""Audit regressions use temporary databases and a fake Kubernetes client."""
import asyncio
import importlib.util
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import Request, Response
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.gateway.auth.config import AuthConfig, set_auth_config
from app.gateway.auth.local_provider import LocalAuthProvider
from app.gateway.auth.models import User
from app.gateway.auth.repositories.base import CredentialsChangedError
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
from app.gateway.routers import auth
from deerflow.persistence.engine import close_engine, get_session_factory, init_engine

ROOT = Path(__file__).resolve().parents[2]


@asynccontextmanager
async def repositories(tmp_path):
    await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path / 'audit-fixes.db'}", sqlite_dir=str(tmp_path), include_auth_models=True)
    try:
        yield SQLiteUserRepository(get_session_factory()), SQLiteUserRepository(get_session_factory())
    finally:
        await close_engine()


def test_first_admin_requests_with_different_accounts_are_atomic(tmp_path, monkeypatch):
    bootstrap_token = "atomic-test-bootstrap-token"
    monkeypatch.setenv("ADMIN_BOOTSTRAP_TOKEN", bootstrap_token)
    async def run():
        async with repositories(tmp_path) as (repo, _):
            provider = LocalAuthProvider(repo)
            count = provider.count_admin_users
            gate = asyncio.Event()
            waiting = 0

            async def simultaneous_count():
                nonlocal waiting
                value = await count()
                waiting += 1
                if waiting == 2:
                    gate.set()
                await gate.wait()
                return value

            monkeypatch.setattr(provider, "count_admin_users", simultaneous_count)
            monkeypatch.setattr(auth, "get_local_provider", lambda: provider)
            set_auth_config(AuthConfig(jwt_secret="audit-fix-test-only-secret-0123456789"))
            request = Request({"type": "http", "scheme": "http", "path": "/api/v1/auth/initialize", "headers": []})
            results = await asyncio.gather(*[
                auth.initialize_admin(request, Response(), auth.InitializeAdminRequest(email=f"admin{i}@example.com", password="Audit!Strong!Pass2026", bootstrap_token=bootstrap_token))
                for i in range(2)
            ], return_exceptions=True)
            assert sum(getattr(result, "system_role", None) == "admin" for result in results) == 1
            assert sum(getattr(result, "status_code", None) == 409 for result in results) == 1
            assert await count() == 1
    asyncio.run(run())


def test_failed_first_admin_insert_rolls_back_bootstrap_claim(tmp_path):
    async def run():
        async with repositories(tmp_path) as (repo, other):
            await repo.create_user(User(email="existing@example.com"))
            with pytest.raises(ValueError):
                await repo.create_first_admin(User(email="existing@example.com", system_role="admin"))
            await other.create_first_admin(User(email="first@example.com", system_role="admin"))
            assert await repo.count_admin_users() == 1
    asyncio.run(run())


def test_password_change_revokes_interleaved_login_and_rejects_stale_login(tmp_path):
    async def run():
        async with repositories(tmp_path) as (repo, other):
            user = await repo.create_user(User(email="session@example.com", password_hash="old-hash"))
            stale = await repo.get_user_by_id(str(user.id))
            login_version = await other.rotate_token_version(str(user.id), expected_password_hash="old-hash")
            stale.password_hash = "new-hash"
            changed = await repo.replace_credentials(stale, expected_password_hash="old-hash")
            assert changed.token_version == login_version + 1
            assert (await repo.get_user_by_id(str(user.id))).token_version == changed.token_version
            with pytest.raises(CredentialsChangedError):
                await other.rotate_token_version(str(user.id), expected_password_hash="old-hash")
            assert not await other.rehash_password(str(user.id), "old-hash", "rehash-of-old-password")
            assert (await repo.get_user_by_id(str(user.id))).password_hash == "new-hash"
    asyncio.run(run())


def test_concurrent_password_changes_only_accept_one_verified_snapshot(tmp_path):
    async def run():
        async with repositories(tmp_path) as (repo, other):
            user = await repo.create_user(User(email="session@example.com", password_hash="old-hash"))
            results = await asyncio.gather(*[
                repository.replace_credentials(user.model_copy(update={"password_hash": f"new-hash-{i}"}), expected_password_hash="old-hash")
                for i, repository in enumerate((repo, other))
            ], return_exceptions=True)
            assert sum(isinstance(result, User) for result in results) == 1
            assert sum(isinstance(result, CredentialsChangedError) for result in results) == 1
            assert (await repo.get_user_by_id(str(user.id))).token_version == 1
    asyncio.run(run())


def test_account_collision_rolls_back_password_and_session_version(tmp_path):
    async def run():
        async with repositories(tmp_path) as (repo, _):
            user = await repo.create_user(User(email="original@example.com", password_hash="old-hash"))
            await repo.create_user(User(email="taken@example.com"))
            with pytest.raises(IntegrityError):
                await repo.replace_credentials(user.model_copy(update={"email": "taken@example.com", "password_hash": "new-hash"}), expected_password_hash="old-hash")
            original = await repo.get_user_by_id(str(user.id))
            assert (original.email, original.password_hash, original.token_version) == ("original@example.com", "old-hash", 0)
    asyncio.run(run())


def test_provisioner_rejects_anonymous_and_wrong_service_identity(monkeypatch):
    spec = importlib.util.spec_from_file_location("audit_fixed_provisioner", ROOT / "docker/provisioner/app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fake_k8s = MagicMock()
    fake_k8s.list_namespaced_service.return_value = SimpleNamespace(items=[])
    module.core_v1 = fake_k8s
    monkeypatch.setenv("PROVISIONER_AUTH_TOKEN", "audit-service-secret")
    client = TestClient(module.app)  # No lifespan: no real cluster connection.
    for headers in ({}, {"Authorization": "Bearer incorrect"}):
        assert client.get("/api/sandboxes", headers=headers).status_code == 401
        assert client.delete("/api/sandboxes/victim", headers=headers).status_code == 401
        assert client.post("/api/sandboxes", headers=headers, json={"sandbox_id": "x", "thread_id": "y", "user_id": "victim"}).status_code == 401
    assert not fake_k8s.mock_calls
    headers = {"Authorization": "Bearer audit-service-secret"}
    assert client.get("/api/sandboxes", headers=headers).status_code == 200
    assert client.delete("/api/sandboxes/test-owned", headers=headers).status_code == 200
    assert fake_k8s.delete_namespaced_pod.called
    monkeypatch.delenv("PROVISIONER_AUTH_TOKEN")
    assert client.get("/api/sandboxes", headers=headers).status_code == 503
    assert client.get("/health").status_code == 200


def test_remote_provisioner_requires_secret_before_sending(monkeypatch):
    from deerflow.community.aio_sandbox.remote_backend import RemoteSandboxBackend
    monkeypatch.delenv("PROVISIONER_AUTH_TOKEN", raising=False)
    backend = RemoteSandboxBackend("http://invalid.example")
    with pytest.raises(RuntimeError, match="PROVISIONER_AUTH_TOKEN"):
        backend.create("thread", "sandbox")


def test_shipped_gateway_commands_are_single_worker():
    import yaml
    for name in ("docker-compose.yaml", "docker-compose.server.yaml"):
        compose = yaml.safe_load((ROOT / "docker" / name).read_text(encoding="utf-8"))
        command = compose["services"]["gateway"]["command"]
        assert "--workers 1" in command and "GATEWAY_WORKERS" not in command
    nginx = (ROOT / "docker/nginx/nginx.conf").read_text(encoding="utf-8")
    assert "location ^~ /api/sandboxes {\n            return 404;" in nginx
    assert "provisioner_upstream" not in nginx
