"""SQLAlchemy-backed UserRepository implementation.

Uses the shared async session factory from
``deerflow.persistence.engine`` — the ``users`` table lives in the
same database as ``threads_meta``, ``runs``, and ``run_events``.

Constructor takes the session factory directly (same pattern as the
other repositories in ``deerflow.persistence.*``). Callers
construct this after ``init_engine_from_config()`` has run.
"""

from __future__ import annotations

from datetime import UTC
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.gateway.auth.models import User
from app.gateway.auth.repositories.base import CredentialsChangedError, DuplicateAccountError, UserNotFoundError, UserRepository
from deerflow.persistence.user.model import AdminBootstrapRow, UserRow


class SQLiteUserRepository(UserRepository):
    """Async user repository backed by the shared SQLAlchemy engine."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sf = session_factory

    # ── Converters ────────────────────────────────────────────────────

    @staticmethod
    def _row_to_user(row: UserRow) -> User:
        return User(
            id=UUID(row.id),
            email=row.email,
            password_hash=row.password_hash,
            system_role=row.system_role,  # type: ignore[arg-type]
            # SQLite loses tzinfo on read; reattach UTC so downstream
            # code can compare timestamps reliably.
            created_at=row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=UTC),
            oauth_provider=row.oauth_provider,
            oauth_id=row.oauth_id,
            needs_setup=row.needs_setup,
            token_version=row.token_version,
        )

    @staticmethod
    def _user_to_row(user: User) -> UserRow:
        return UserRow(
            id=str(user.id),
            email=user.email,
            password_hash=user.password_hash,
            system_role=user.system_role,
            created_at=user.created_at,
            oauth_provider=user.oauth_provider,
            oauth_id=user.oauth_id,
            needs_setup=user.needs_setup,
            token_version=user.token_version,
        )

    # ── CRUD ──────────────────────────────────────────────────────────

    async def create_user(self, user: User) -> User:
        """Insert a new user; distinguish duplicate accounts from other failures."""
        row = self._user_to_row(user)
        async with self._sf() as session:
            session.add(row)
            try:
                await session.commit()
            except IntegrityError as exc:
                await session.rollback()
                existing = await session.scalar(select(UserRow.id).where(UserRow.email == user.email).limit(1))
                if existing is not None:
                    raise DuplicateAccountError("Account already exists") from exc
                raise
        return user

    async def create_first_admin(self, user: User) -> User:
        if user.system_role != "admin":
            raise ValueError("First user must be an administrator")
        try:
            async with self._sf() as session, session.begin():
                # The unique insert serializes even requests from different workers.
                # Any later failure rolls the claim back with the user insert.
                session.add(AdminBootstrapRow(id="first_admin"))
                await session.flush()
                if await session.scalar(select(UserRow.id).where(UserRow.system_role == "admin").limit(1)):
                    raise ValueError("System already initialized")
                session.add(self._user_to_row(user))
        except IntegrityError as exc:
            raise ValueError("System already initialized or account already exists") from exc
        return user

    async def replace_credentials(self, user: User, *, expected_password_hash: str | None) -> User:
        stmt = (
            update(UserRow)
            .where(UserRow.id == str(user.id), UserRow.password_hash == expected_password_hash)
            .values(email=user.email, password_hash=user.password_hash, needs_setup=user.needs_setup, token_version=UserRow.token_version + 1)
            .returning(UserRow)
        )
        async with self._sf() as session, session.begin():
            row = (await session.execute(stmt)).scalar_one_or_none()
            if row is None:
                raise CredentialsChangedError("Credentials changed; sign in again")
            return self._row_to_user(row)

    async def rehash_password(self, user_id: str, expected_hash: str, new_hash: str) -> bool:
        stmt = update(UserRow).where(UserRow.id == user_id, UserRow.password_hash == expected_hash).values(password_hash=new_hash).returning(UserRow.id)
        async with self._sf() as session, session.begin():
            return (await session.execute(stmt)).scalar_one_or_none() is not None

    async def get_user_by_id(self, user_id: str) -> User | None:
        async with self._sf() as session:
            row = await session.get(UserRow, user_id)
            return self._row_to_user(row) if row is not None else None

    async def get_user_by_email(self, email: str) -> User | None:
        stmt = select(UserRow).where(UserRow.email == email)
        async with self._sf() as session:
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            return self._row_to_user(row) if row is not None else None

    async def update_user(self, user: User) -> User:
        """Update a user snapshot; credential changes must use replace_credentials."""
        async with self._sf() as session:
            row = await session.get(UserRow, str(user.id))
            if row is None:
                # Never report a successful update after a concurrent delete.
                raise UserNotFoundError(f"User {user.id} no longer exists")
            row.email = user.email
            row.password_hash = user.password_hash
            row.system_role = user.system_role
            row.oauth_provider = user.oauth_provider
            row.oauth_id = user.oauth_id
            row.needs_setup = user.needs_setup
            # General updates cannot revive an older session version.
            row.token_version = max(row.token_version, user.token_version)
            await session.commit()
        return user

    async def rotate_token_version(self, user_id: str, *, expected_password_hash: str | None = None) -> int:
        stmt = update(UserRow).where(UserRow.id == user_id).values(token_version=UserRow.token_version + 1).returning(UserRow.token_version)
        if expected_password_hash is not None:
            stmt = stmt.where(UserRow.password_hash == expected_password_hash)
        async with self._sf() as session:
            result = await session.execute(stmt)
            token_version = result.scalar_one_or_none()
            if token_version is None:
                await session.rollback()
                if expected_password_hash is not None:
                    raise CredentialsChangedError("Credentials changed; sign in again")
                raise UserNotFoundError(f"User {user_id} no longer exists")
            await session.commit()
            return int(token_version)

    async def count_users(self) -> int:
        stmt = select(func.count()).select_from(UserRow)
        async with self._sf() as session:
            return await session.scalar(stmt) or 0

    async def count_admin_users(self) -> int:
        stmt = select(func.count()).select_from(UserRow).where(UserRow.system_role == "admin")
        async with self._sf() as session:
            return await session.scalar(stmt) or 0

    async def get_user_by_oauth(self, provider: str, oauth_id: str) -> User | None:
        stmt = select(UserRow).where(UserRow.oauth_provider == provider, UserRow.oauth_id == oauth_id)
        async with self._sf() as session:
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            return self._row_to_user(row) if row is not None else None
