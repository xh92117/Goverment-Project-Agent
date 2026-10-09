"""Expand-only schema management for application-owned NDT tables.

This deliberately does not participate in Harness bootstrap or inspect legacy
``.project.json`` files. It creates missing NDT tables and records one local
schema revision; it never alters or deletes an existing table or Project.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import ForeignKeyConstraint, Index, UniqueConstraint, inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.ndt.memory import models as memory_models  # noqa: F401 — register application tables
from app.ndt.models import NdtBase, NdtSchemaRevisionRow

SCHEMA_REVISION = "ndt-memory-v2"
_POSTGRES_MIGRATION_LOCK = 1_316_736_561


class NdtSchemaCompatibilityError(RuntimeError):
    """An existing NDT table cannot safely be treated as this schema version."""


@dataclass(frozen=True)
class NdtSchemaPlan:
    existing_tables: tuple[str, ...]
    missing_tables: tuple[str, ...]


@dataclass(frozen=True)
class NdtSchemaUpgradeResult:
    dry_run: bool
    created_tables: tuple[str, ...]
    revision_recorded: bool


def _table_names() -> tuple[str, ...]:
    return tuple(sorted(NdtBase.metadata.tables))


def _plan_on_connection(connection: Connection) -> NdtSchemaPlan:
    existing = set(inspect(connection).get_table_names())
    target = _table_names()
    return NdtSchemaPlan(
        existing_tables=tuple(sorted(existing.intersection(target))),
        missing_tables=tuple(name for name in target if name not in existing),
    )


def _expected_unique_columns(table_name: str) -> set[tuple[str, ...]]:
    table = NdtBase.metadata.tables[table_name]
    return {tuple(column.name for column in constraint.columns) for constraint in table.constraints if isinstance(constraint, UniqueConstraint)}


def _expected_foreign_keys(table_name: str) -> set[tuple[tuple[str, ...], str, tuple[str, ...]]]:
    table = NdtBase.metadata.tables[table_name]
    result: set[tuple[tuple[str, ...], str, tuple[str, ...]]] = set()
    for constraint in table.constraints:
        if not isinstance(constraint, ForeignKeyConstraint):
            continue
        result.add(
            (
                tuple(element.parent.name for element in constraint.elements),
                constraint.elements[0].column.table.name,
                tuple(element.column.name for element in constraint.elements),
            )
        )
    return result


def _validate_existing_tables(connection: Connection) -> None:
    """Reject look-alike tables before an expand-only migration stamps them."""

    inspector = inspect(connection)
    existing = set(inspector.get_table_names())
    issues: list[str] = []
    for table_name in _table_names():
        if table_name not in existing:
            continue
        table = NdtBase.metadata.tables[table_name]
        columns = {column["name"] for column in inspector.get_columns(table_name)}
        expected_columns = set(table.columns.keys())
        missing_columns = sorted(expected_columns - columns)
        if missing_columns:
            issues.append(f"{table_name}: missing columns {', '.join(missing_columns)}")

        actual_primary_key = tuple(inspector.get_pk_constraint(table_name).get("constrained_columns") or ())
        expected_primary_key = tuple(column.name for column in table.primary_key.columns)
        if actual_primary_key != expected_primary_key:
            issues.append(f"{table_name}: primary key does not match")

        actual_unique = {tuple(constraint.get("column_names") or ()) for constraint in inspector.get_unique_constraints(table_name)}
        if _expected_unique_columns(table_name) - actual_unique:
            issues.append(f"{table_name}: missing unique constraints")

        actual_foreign_keys = {
            (
                tuple(constraint.get("constrained_columns") or ()),
                str(constraint.get("referred_table") or ""),
                tuple(constraint.get("referred_columns") or ()),
            )
            for constraint in inspector.get_foreign_keys(table_name)
        }
        if _expected_foreign_keys(table_name) - actual_foreign_keys:
            issues.append(f"{table_name}: missing foreign keys")

        actual_indexes = {(str(index.get("name") or ""), tuple(index.get("column_names") or ())) for index in inspector.get_indexes(table_name)}
        expected_indexes = {(index.name or "", tuple(column.name for column in index.columns)) for index in table.indexes if isinstance(index, Index)}
        if expected_indexes - actual_indexes:
            issues.append(f"{table_name}: missing indexes")

    if issues:
        raise NdtSchemaCompatibilityError("Incompatible existing NDT schema: " + "; ".join(issues))


async def _plan_locked(connection: AsyncConnection) -> NdtSchemaPlan:
    return await connection.run_sync(_plan_on_connection)


async def _upgrade_locked(connection: AsyncConnection) -> NdtSchemaUpgradeResult:
    plan = await _plan_locked(connection)
    await connection.run_sync(_validate_existing_tables)
    await connection.run_sync(NdtBase.metadata.create_all)
    await connection.run_sync(_validate_existing_tables)
    applied = await connection.scalar(select(NdtSchemaRevisionRow.revision).where(NdtSchemaRevisionRow.revision == SCHEMA_REVISION))
    if applied is None:
        # One-time, bounded backfill preserves existing manifests and today's
        # call budget. Never scan historic JSON attempts during worker polling.
        jobs = memory_models.MemoryJobRow.__table__
        offset = 0
        while True:
            rows = (await connection.execute(select(jobs).order_by(jobs.c.job_id).offset(offset).limit(100))).mappings().all()
            if not rows:
                break
            for row in rows:
                for ref in row["manifest"].get("batches", []):
                    await connection.execute(memory_models.MemoryJobBatchRow.__table__.insert().values(
                        job_id=row["job_id"], batch_id=ref["batch_id"], scope_id=row["scope_id"], content_hash=ref["content_hash"]))
                for attempt in row["usage"]:
                    await connection.execute(memory_models.MemoryAttemptRow.__table__.insert().values(
                        job_id=row["job_id"], generation=attempt["generation"], scope_id=row["scope_id"],
                        started_at=attempt["started_at"], reserved=attempt.get("status") != "not_started"))
            offset += len(rows)
        await connection.execute(NdtSchemaRevisionRow.__table__.insert().values(revision=SCHEMA_REVISION))
    return NdtSchemaUpgradeResult(
        dry_run=False,
        created_tables=plan.missing_tables,
        revision_recorded=applied is None,
    )


async def plan_schema(engine: AsyncEngine) -> NdtSchemaPlan:
    """Report which NDT-owned tables would be added without mutating storage."""

    async with engine.connect() as connection:
        return await _plan_locked(connection)


async def upgrade_schema(engine: AsyncEngine, *, dry_run: bool = False) -> NdtSchemaUpgradeResult:
    """Create compatible missing NDT tables under a database-wide migration lock."""

    if dry_run:
        plan = await plan_schema(engine)
        return NdtSchemaUpgradeResult(dry_run=True, created_tables=plan.missing_tables, revision_recorded=False)

    if engine.dialect.name == "sqlite":
        async with engine.connect() as connection:
            await connection.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                result = await _upgrade_locked(connection)
            except Exception:
                await connection.rollback()
                raise
            await connection.commit()
            return result

    async with engine.begin() as connection:
        if engine.dialect.name == "postgresql":
            await connection.execute(text("SELECT pg_advisory_xact_lock(:lock_key)"), {"lock_key": _POSTGRES_MIGRATION_LOCK})
        return await _upgrade_locked(connection)


async def ensure_schema(engine: AsyncEngine, *, dry_run: bool = False) -> NdtSchemaUpgradeResult:
    """Compatibility name used by gateway startup and explicit migration checks."""

    return await upgrade_schema(engine, dry_run=dry_run)


__all__ = [
    "NdtSchemaCompatibilityError",
    "NdtSchemaPlan",
    "NdtSchemaUpgradeResult",
    "ensure_schema",
    "plan_schema",
    "upgrade_schema",
]
