"""Qdrant acceleration of immutable SQLite snapshots; SQLite remains recoverable.

Docker enables Qdrant by default. Native/offline tools retain SQLite unless
NDT_VECTOR_BACKEND=qdrant is set. No model calls occur while copying an index.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from contextlib import contextmanager
from functools import lru_cache
from uuid import NAMESPACE_URL, uuid5

import httpx

from app.ndt.kb.library_lock import lock_for
from deerflow.knowledge.sqlite_index import _connect


def backend():
    value = os.environ.get("NDT_VECTOR_BACKEND", "sqlite")
    if value not in {"sqlite", "qdrant"}:
        raise ValueError("NDT_VECTOR_BACKEND must be sqlite or qdrant")
    return value


@lru_cache(maxsize=4)
def _client(url, key):
    return httpx.Client(base_url=url.rstrip("/"), headers={"api-key": key} if key else {},
                        timeout=httpx.Timeout(3, connect=0.5), trust_env=False, follow_redirects=False)


def _request(method, path, body=None, *, missing_ok=False):
    client = _client(os.environ.get("NDT_QDRANT_URL", "http://qdrant:6333"), os.environ.get("NDT_QDRANT_API_KEY", ""))
    response = client.request(method, path, json=body, timeout=15 if method in {"PUT", "DELETE"} else 3)
    if missing_ok and response.status_code == 404:
        return None
    response.raise_for_status()
    data = response.json()
    if data.get("status") != "ok":
        raise ValueError("Vector database operation failed")
    return data["result"]


@contextmanager
def _registry(library):
    with library.db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS library_vector_indexes (
            collection TEXT PRIMARY KEY, generation TEXT NOT NULL, source_hash TEXT NOT NULL,
            signature TEXT NOT NULL, dimensions INTEGER NOT NULL, count INTEGER NOT NULL, state TEXT NOT NULL)""")
        yield db


def _collection(library, generation):
    # Owner/scope, not host paths: a Docker volume can be moved to Linux unchanged.
    scope = [os.environ.get("NDT_QDRANT_NAMESPACE", "ndt"), library.scope,
             library.owner if library.scope == "private" else "public", generation]
    return "ndt_" + hashlib.sha256(json.dumps(scope).encode()).hexdigest()


def _point_id(index_id):
    return str(uuid5(NAMESPACE_URL, index_id))


def _source_hash(library, directory):
    with library.store.connect(readonly=True) as db:
        row = db.execute("SELECT status,manifest FROM generations WHERE id=?", (directory.name,)).fetchone()
    if row and row["status"] == "ready":
        return json.loads(row["manifest"])["retrieval.sqlite3"]
    # Called by the builder before the immutable snapshot manifest is committed.
    return hashlib.sha256((directory / "retrieval.sqlite3").read_bytes()).hexdigest()


def _matches(info, record):
    if not info:
        return False
    params = info["config"]["params"]["vectors"]
    return (params["size"] == record["dimensions"] and params["distance"] == "Cosine"
            and info["points_count"] == record["count"])


def sync(library, directory):
    """Idempotent derivative rebuild. Caller holds a read lease or writer lock."""
    if backend() != "qdrant":
        return None
    collection = _collection(library, directory.name)
    path = "/collections/" + collection
    with lock_for(library.root):
        source_hash = _source_hash(library, directory)
        with library.store.connect(readonly=True) as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='library_vector_indexes'").fetchone()
            saved = db.execute("SELECT * FROM library_vector_indexes WHERE collection=?", (collection,)).fetchone() if exists else None
        info = _request("GET", path, missing_ok=True)
        if saved and saved["state"] == "ready" and saved["source_hash"] == source_hash and _matches(info, saved):
            return dict(saved)
        with _connect(directory / "retrieval.sqlite3", readonly=True) as vectors:
            groups = vectors.execute("SELECT signature,json_array_length(value),count(*) FROM vectors GROUP BY 1,2").fetchall()
            if not groups:
                return None
            if len(groups) != 1:
                raise ValueError("Snapshot vectors use inconsistent models or dimensions")
            signature, dimensions, count = groups[0]
            record = dict(collection=collection, generation=directory.name, source_hash=source_hash,
                          signature=signature, dimensions=dimensions, count=count, state="pending")
            # Persist ownership before any remote mutation so erasure can retry safely.
            with _registry(library) as db:
                db.execute("INSERT OR REPLACE INTO library_vector_indexes VALUES (?,?,?,?,?,?,?)", tuple(record.values()))
            if info:
                _request("DELETE", path, missing_ok=True)
            _request("PUT", path, {"vectors": {"size": dimensions, "distance": "Cosine"}})
            cursor = vectors.execute("SELECT id,value FROM vectors ORDER BY id")
            from app.ndt.kb.enhancements import vector
            while rows := cursor.fetchmany(128):
                points = [{"id": _point_id(key), "vector": vector(json.loads(value), dimensions)} for key, value in rows]
                _request("PUT", path + "/points?wait=true", {"points": points})
            actual = _request("POST", path + "/points/count", {"exact": True})["count"]
            if actual != count:
                raise ValueError("Vector database copy is incomplete")
        with _registry(library) as db:
            db.execute("UPDATE library_vector_indexes SET state='ready' WHERE collection=?", (collection,))
        record["state"] = "ready"
        return record


def search(library, directory, query, permitted, signature, limit):
    record = sync(library, directory)
    if not record or record["signature"] != signature or record["dimensions"] != len(query):
        raise ValueError("Vector database model does not match the snapshot")
    mapping = {_point_id(key): key for key in permitted}
    if not mapping:
        return []
    # ponytail: authorization is computed by the existing library policy engine.
    # This explicit ID filter is O(eligible chunks); large ACLs need payload indexes.
    result = _request("POST", "/collections/" + record["collection"] + "/points/query", {
        "query": query, "filter": {"must": [{"has_id": list(mapping)}]}, "limit": limit,
        "params": {"hnsw_ef": 128}, "with_payload": False, "with_vector": False})
    points = result["points"]
    if len(points) > limit or any(p["id"] not in mapping or not math.isfinite(p["score"]) for p in points):
        raise ValueError("Vector database returned invalid results")
    return sorted(((mapping[p["id"]], p["score"]) for p in points), key=lambda item: (-item[1], item[0]))


def erase(library, generations):
    """No silent success while a remote derivative still contains deleted data."""
    with _registry(library) as db:
        records = db.execute("SELECT collection,generation FROM library_vector_indexes").fetchall()
    for record in records:
        if record["generation"] not in generations:
            continue
        _request("DELETE", "/collections/" + record["collection"], missing_ok=True)
        with _registry(library) as db:
            db.execute("DELETE FROM library_vector_indexes WHERE collection=?", (record["collection"],))


def status(library, generation):
    configured = backend()
    if configured == "sqlite" or not generation:
        return {"configured": configured, "state": "local" if configured == "sqlite" else "not_indexed"}
    with _registry(library) as db:
        row = db.execute("SELECT * FROM library_vector_indexes WHERE collection=?", (_collection(library, generation),)).fetchone()
    if not row:
        return {"configured": configured, "state": "not_indexed"}
    try:
        info = _request("GET", "/collections/" + row["collection"], missing_ok=True)
        ready = row["state"] == "ready" and _matches(info, row) and row["source_hash"] == _source_hash(library, library.store.directory(generation))
        return {"configured": configured, "state": "ready" if ready else "incomplete", "indexed": info["points_count"] if info else 0}
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {"configured": configured, "state": "unavailable"}


if __name__ == "__main__":
    import argparse
    from app.ndt.kb.library import LibraryService
    from app.ndt.kb.library_lock import reading
    parser = argparse.ArgumentParser(description="Copy an existing snapshot into Qdrant without model calls")
    parser.add_argument("--owner", required=True)
    parser.add_argument("--scope", choices=["private", "public"], default="private")
    parser.add_argument("--generation")
    args = parser.parse_args()
    library = LibraryService(args.owner, args.scope)
    with reading(library):
        generation, _ = library.store.entries(args.generation)
        result = sync(library, library.store.directory(generation)) if generation else None
        print(json.dumps({"state": result["state"] if result else "empty_or_disabled", "vectors": result["count"] if result else 0, "model_calls": 0}))
