"""Immutable knowledge snapshots with a single transactional publication pointer.

The caller owns domain metadata and authorization. Snapshot contents never live
under the mutable legacy knowledge root. No request changes a published folder.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from deerflow.knowledge.content_store import load_index_entry_content
from deerflow.knowledge.schemas import KnowledgeIndexEntry
from deerflow.knowledge.sqlite_index import sqlite_knowledge_index_path, sync_sqlite_knowledge_index
from deerflow.utils.time import now_iso

# Bounded I/O concurrency, not an integrity cache: every byte is checked again.
_verification_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="knowledge-verify")


def _matches_digest(item):
    path, digest = item
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest() == digest
    except OSError:
        return False


class GenerationConflict(ValueError):
    pass


def write_snapshot_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


class KnowledgeGenerations:
    def __init__(self, root: Path):
        self.root = root.resolve()

    @contextmanager
    def connect(self, *, readonly=False):
        database = self.root / "catalog.sqlite3"
        initialize = not readonly or not database.is_file()
        if initialize:
            self.root.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(database, timeout=30)
        connection.row_factory = sqlite3.Row
        try:
            if initialize:
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript("""
                CREATE TABLE IF NOT EXISTS state (singleton INTEGER PRIMARY KEY CHECK(singleton=1), active TEXT, revision INTEGER NOT NULL);
                INSERT OR IGNORE INTO state VALUES (1, NULL, 0);
                CREATE TABLE IF NOT EXISTS generations (
                    id TEXT PRIMARY KEY, operation_key TEXT UNIQUE NOT NULL, request_hash TEXT NOT NULL,
                    status TEXT NOT NULL, created_at TEXT NOT NULL, manifest TEXT, error TEXT);
                CREATE TABLE IF NOT EXISTS operations (operation_key TEXT PRIMARY KEY, request_hash TEXT NOT NULL, response TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS policies (resource_id TEXT PRIMARY KEY, policy TEXT NOT NULL);
                """)
                # Finish initialization before a read-only caller can observe it.
                connection.commit()
            if readonly:
                # Mutable catalog: never use immutable=1 or a pinned read transaction.
                connection.isolation_level = None
                connection.execute("PRAGMA query_only=ON")
            yield connection
            connection.commit()
        finally:
            connection.close()

    def directory(self, generation: str) -> Path:
        if not re.fullmatch(r"gen_[0-9a-f]{32}", generation):
            raise KeyError(generation)
        return self.root / generation

    def state(self) -> dict[str, Any]:
        with self.connect(readonly=True) as connection:
            return dict(connection.execute("SELECT active, revision FROM state WHERE singleton=1").fetchone())

    def list(self) -> list[dict[str, Any]]:
        with self.connect(readonly=True) as connection:
            return [dict(row) for row in connection.execute("SELECT id, status, created_at, error FROM generations ORDER BY created_at DESC")]

    def build(self, key: str, request_hash: str, builder: Callable[[Path], list[KnowledgeIndexEntry]], *, allow_empty: bool = False) -> dict[str, Any]:
        generation = f"gen_{uuid.uuid4().hex}"
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute("SELECT * FROM generations WHERE operation_key=?", (key,)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise GenerationConflict("Idempotency key was used for a different build")
                return {"generation": existing["id"], "status": existing["status"]}
            connection.execute("INSERT INTO generations(id,operation_key,request_hash,status,created_at) VALUES (?,?,?,?,?)", (generation, key, request_hash, "incomplete", now_iso()))
        directory = self.directory(generation)
        try:
            directory.mkdir()
            entries = builder(directory)
            if (not entries and not allow_empty) or len({entry.index_id for entry in entries}) != len(entries):
                raise ValueError("Empty or duplicate snapshot entries")
            write_snapshot_file(directory / "index.json", json.dumps([entry.model_dump(mode="json") for entry in entries], ensure_ascii=False).encode())
            # ponytail: use the existing local feature hash index; remote providers
            # are never called during a standards build, even if globally enabled.
            sync_sqlite_knowledge_index(entries, root=directory, local_only=True)
            database = sqlite_knowledge_index_path(directory)
            with closing(sqlite3.connect(database)) as connection:
                if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    raise ValueError("Snapshot SQLite integrity check failed")
                rows = connection.execute("SELECT index_id, entry_json, content_text FROM index_entries").fetchall()
                expected = {entry.index_id: entry.model_dump(mode="json") for entry in entries}
                if {row[0]: KnowledgeIndexEntry(**json.loads(row[1])).model_dump(mode="json") for row in rows} != expected:
                    raise ValueError("Snapshot JSON/SQLite mismatch")
                content_by_id = {row[0]: row[2] for row in rows}
                sections = [entry for entry in entries if entry.entry_type == "section"]
                if len({entry.file_path for entry in sections}) != len(sections):
                    raise ValueError("Duplicate clause file paths")
                for entry in sections:
                    content = load_index_entry_content(directory, entry, max_chars=2_000_001)
                    if not content or content_by_id[entry.index_id] != content:
                        raise ValueError("Missing or truncated indexed clause body")
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                connection.execute("PRAGMA journal_mode=DELETE")
            write_snapshot_file(
                directory / "quality.json",
                json.dumps({"passed": True, "entries": len(entries), "clauses": len(sections), "checks": ["unique_ids", "unique_clause_paths", "complete_indexed_bodies", "json_sqlite_match", "sqlite_integrity"]}).encode(),
            )
            manifest = {}
            for path in directory.rglob("*"):
                if path.is_file():
                    with path.open("r+b") as stream:
                        os.fsync(stream.fileno())
                    manifest[path.relative_to(directory).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
            if os.name != "nt":
                for folder in [*sorted((p for p in directory.rglob("*") if p.is_dir()), reverse=True), directory, self.root]:
                    descriptor = os.open(folder, os.O_RDONLY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
            with self.connect() as connection:
                connection.execute("UPDATE generations SET status='ready', manifest=? WHERE id=?", (json.dumps(manifest), generation))
        except Exception as error:
            with self.connect() as connection:
                connection.execute("UPDATE generations SET status='failed', error=? WHERE id=?", (type(error).__name__, generation))
            raise
        return {"generation": generation, "status": "ready"}

    def verify(self, generation: str) -> Path:
        directory = self.directory(generation)
        with self.connect(readonly=True) as connection:
            record = connection.execute("SELECT status, manifest FROM generations WHERE id=?", (generation,)).fetchone()
        if record is None or record["status"] != "ready":
            raise KeyError(generation)
        items = [(directory / name, digest) for name, digest in json.loads(record["manifest"]).items()]
        started = time.perf_counter()
        valid = all(list(map(_matches_digest, items[:8])))
        # Fast native disks are cheaper sequentially; slow bind mounts benefit
        # from overlapping I/O. The sample is part of this full verification.
        remaining = items[8:]
        checks = _verification_workers.map(_matches_digest, remaining) if time.perf_counter() - started >= .005 else map(_matches_digest, remaining)
        # Exhaust the iterator so all reads finish before the caller releases its lease.
        if not all(list(checks)) or not valid:
            raise ValueError("Snapshot integrity check failed")
        return directory

    def entries(self, generation: str | None = None) -> tuple[str | None, list[KnowledgeIndexEntry]]:
        # Resolve once. Retained immutable folders pin all later reads to this ID.
        generation = generation or self.state()["active"]
        if generation is None:
            return None, []
        directory = self.verify(generation)
        return generation, [KnowledgeIndexEntry(**entry) for entry in json.loads((directory / "index.json").read_text(encoding="utf-8"))]

    @staticmethod
    def _operation_receipt(connection, key: str, digest: str) -> dict[str, Any] | None:
        previous = connection.execute("SELECT * FROM operations WHERE operation_key=?", (key,)).fetchone()
        if previous is None:
            return None
        if previous["request_hash"] != digest:
            raise GenerationConflict("Idempotency key conflict")
        return json.loads(previous["response"])

    def mutation_receipt(self, key: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        with self.connect(readonly=True) as connection:
            return self._operation_receipt(connection, key, digest)

    def mutate(self, key: str, payload: dict[str, Any], action: Callable[[sqlite3.Connection], dict[str, Any]]) -> dict[str, Any]:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            previous = self._operation_receipt(connection, key, digest)
            if previous is not None:
                return previous
            state = dict(connection.execute("SELECT active, revision FROM state WHERE singleton=1").fetchone())
            if state["revision"] != payload["expected_version"]:
                raise GenerationConflict("Stale expected_version; refresh the catalog")
            result = action(connection)
            connection.execute("UPDATE state SET revision=revision+1 WHERE singleton=1")
            response = {**result, "revision": state["revision"] + 1}
            connection.execute("INSERT INTO operations VALUES (?,?,?)", (key, digest, json.dumps(response)))
            return response

    def activate(self, generation: str, *, expected_version: int, key: str) -> dict[str, Any]:
        self.verify(generation)

        def switch(connection):
            connection.execute("UPDATE state SET active=? WHERE singleton=1", (generation,))
            return {"active": generation}

        return self.mutate(key, {"operation": "activate", "generation": generation, "expected_version": expected_version}, switch)

    def policy(self, resource_id: str) -> dict[str, Any] | None:
        with self.connect(readonly=True) as connection:
            row = connection.execute("SELECT policy FROM policies WHERE resource_id=?", (resource_id,)).fetchone()
        return json.loads(row[0]) if row else None
