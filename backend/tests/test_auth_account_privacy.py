"""Account failure paths must perform real bcrypt work without timing assertions."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import bcrypt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.gateway.auth.local_provider import LocalAuthProvider
from app.gateway.auth.models import User
from app.gateway.auth.password import hash_password
from app.gateway.auth.repositories.base import DuplicateAccountError
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
from app.gateway.routers import auth


@pytest.fixture(scope="module")
def local_hash():
    return hash_password("Known-password9!")


@pytest.mark.parametrize("account", ["missing", "oauth", "corrupt", "local", "legacy-long"])
def test_login_failures_do_current_cost_bcrypt_and_share_http_response(monkeypatch, local_hash, account):
    user = None if account == "missing" else User(
        email="privacy@example.com",
        password_hash={
            "oauth": None,
            "corrupt": "invalid-bcrypt",
            "local": local_hash,
            "legacy-long": bcrypt.hashpw(b"old-password", bcrypt.gensalt(rounds=4)).decode(),
        }[account],
    )
    repository = MagicMock()
    repository.get_user_by_email = AsyncMock(return_value=user)
    provider = LocalAuthProvider(repository)
    monkeypatch.setattr(auth, "get_local_provider", lambda: provider)
    monkeypatch.setattr(auth, "_login_attempts", {})
    real_checkpw = bcrypt.checkpw
    completed_hashes = []

    def checked(password, encoded_hash):
        result = real_checkpw(password, encoded_hash)
        completed_hashes.append(encoded_hash)
        return result

    monkeypatch.setattr(bcrypt, "checkpw", checked)
    app = FastAPI()
    app.include_router(auth.router)
    with TestClient(app) as client:
        password = "检测" * 30 if account == "legacy-long" else "Wrong-password9!"
        response = client.post("/api/v1/auth/login/local", data={"username": "privacy@example.com", "password": password})
    assert response.status_code == 401
    assert response.json() == {"detail": {"code": "invalid_credentials", "message": "Incorrect email or password"}}
    assert "access_token" not in response.cookies
    assert len(completed_hashes) == 1
    assert completed_hashes[0].split(b"$")[2] == local_hash.removeprefix("$dfv2$").encode().split(b"$")[2]


def test_rehash_compare_and_swap_failure_still_rejects_login():
    password = "Legacy-password9!"
    user = User(email="legacy@example.com", password_hash=bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode())
    repository = MagicMock()
    repository.get_user_by_email = AsyncMock(return_value=user)
    repository.rehash_password = AsyncMock(return_value=False)
    assert asyncio.run(LocalAuthProvider(repository).authenticate({"email": user.email, "password": password})) is None
    repository.rehash_password.assert_awaited_once()


def test_repository_distinguishes_duplicate_email_from_other_integrity_failure(tmp_path):
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine

    async def run():
        await init_engine("sqlite", url=f"sqlite+aiosqlite:///{tmp_path}/privacy.db", sqlite_dir=str(tmp_path), include_auth_models=True)
        try:
            repository = SQLiteUserRepository(get_session_factory())
            original = await repository.create_user(User(email="existing@example.com"))
            with pytest.raises(DuplicateAccountError):
                await repository.create_user(User(email=original.email))
            with pytest.raises(IntegrityError):
                await repository.create_user(User(id=original.id, email="different@example.com"))
            assert await repository.get_user_by_email("different@example.com") is None
            assert await repository.count_users() == 1
        finally:
            await close_engine()

    asyncio.run(run())


@pytest.mark.parametrize("error", [ValueError("unrelated validation failure"), IntegrityError("insert", {}, Exception("database failure"))])
def test_registration_does_not_acknowledge_unrelated_failure(monkeypatch, error):
    provider = MagicMock()
    provider.create_user = AsyncMock(side_effect=error)
    monkeypatch.setattr(auth, "get_local_provider", lambda: provider)
    app = FastAPI()
    app.include_router(auth.router)
    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.post("/api/v1/auth/register", json={"email": "privacy@example.com", "password": "Secure-password9!"})
    assert response.status_code == 500
    assert "access_token" not in response.cookies
