"""Immutable embedding connections and explicit, idempotent connection tests.

The private registry holds credentials on the server. Snapshots contain only a
profile ID and the existing public model signature; saving never changes live config.
"""
import json
import logging
import sqlite3
import os
import time
from contextlib import contextmanager, closing
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from deerflow.config.app_config import AppConfig
from deerflow.config.knowledge_retrieval_config import KnowledgeEmbeddingConfig
from deerflow.knowledge import embeddings
from deerflow.knowledge.generations import GenerationConflict


class EmbeddingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0)
    model: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=1, max_length=500)
    dimensions: int = Field(ge=1, le=16384)
    batch_size: int = Field(default=10, ge=1, le=256)
    api_key: str | None = Field(default=None, max_length=10000)

    @field_validator("model", "base_url", "api_key")
    @classmethod
    def clean(cls, value):
        if value is not None and (not value.strip() or "\n" in value or "\r" in value):
            raise ValueError("请输入有效值")
        return value.strip() if value is not None else None

    @field_validator("base_url")
    @classmethod
    def endpoint(cls, value):
        url = urlsplit(value)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError("请输入不含账号、参数的 HTTP(S) API 地址")
        return value.rstrip("/")


def registry_path():
    configured = os.environ.get("NDT_EMBEDDING_REGISTRY_PATH")
    return Path(configured) if configured else AppConfig.resolve_config_path().parent / "embedding-models.sqlite3"


@contextmanager
def registry():
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS profiles(id TEXT PRIMARY KEY, signature TEXT NOT NULL, config TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, pending TEXT);
            INSERT OR IGNORE INTO state VALUES(1,0,NULL);
            CREATE TABLE IF NOT EXISTS tests(key TEXT PRIMARY KEY, profile TEXT NOT NULL, response TEXT NOT NULL);
        """)
        yield db
        db.commit()


def signature(config):
    with embeddings.using_config(config):
        return embeddings.configured_embedding_signature()


def profile_config(profile_id):
    with registry() as db:
        row = db.execute("SELECT config FROM profiles WHERE id=?", (profile_id,)).fetchone()
    if not row:
        raise ValueError("向量模型配置不存在，请重新选择")
    return KnowledgeEmbeddingConfig.model_validate_json(row[0])


def config_for_entries(entries, *, strict=False):
    docs = {e.metadata["library"]["document_id"]: e.metadata["library"] for e in entries if e.metadata.get("library", {}).get("semantic_signature")}
    signatures = {doc["semantic_signature"] for doc in docs.values()}
    current = embeddings._embedding_config()
    if not signatures:
        return current
    if len(signatures) != 1:
        if strict:
            raise ValueError("版本包含不同向量模型，请在同一候选中重建全部向量资料")
        return current
    wanted = next(iter(signatures))
    profiles = {doc.get("embedding_profile") for doc in docs.values()} - {None}
    if len(profiles) == 1:
        config = profile_config(next(iter(profiles)))
        if signature(config) != wanted:
            raise ValueError("向量模型签名与版本不一致")
        return config
    if signature(current) == wanted:
        return current
    # Old snapshots have no profile ID; an explicitly saved compatible connection can serve them.
    if registry_path().exists():
        with registry() as db:
            row = db.execute("SELECT config FROM profiles WHERE signature=? ORDER BY rowid DESC LIMIT 1", (wanted,)).fetchone()
        if row:
            return KnowledgeEmbeddingConfig.model_validate_json(row[0])
    return current  # Existing caller reports incompatible/unavailable vectors, without an external call.


def warm_active_connections():
    """Best-effort startup transport preparation for existing active libraries.

    No candidate activation, query text, API credentials in HEAD, or embedding
    request. Bound discovery and connection attempts on the single Gateway.
    """
    from app.ndt.kb.library import LibraryService
    from app.ndt.kb.library_lock import reading
    from deerflow.config.paths import get_paths
    result = {"attempted": 0, "connected": 0, "failed": 0}
    if os.environ.get("NDT_EMBEDDING_WARMUP", "1") == "0":
        return result
    paths = get_paths()
    libraries = [LibraryService("startup", "public")]
    from itertools import islice
    libraries.extend(LibraryService(p.name, "private") for p in islice((paths.base_dir / "users").glob("*"), 64) if p.is_dir())
    seen = set()
    deadline = time.monotonic() + 20
    for library in libraries:
        if len(seen) >= 4 or time.monotonic() >= deadline:
            break
        if not (library.store.root / "catalog.sqlite3").is_file():
            continue
        try:
            with reading(library):
                generation, entries = library.store.entries()
                if not generation:
                    continue
                config = config_for_entries(entries, strict=True)
                if not config.enabled or config.use != "langchain_openai:OpenAIEmbeddings":
                    continue
                wanted = signature(config)
                candidates = [e for e in entries if e.entry_type == "section" and e.metadata["library"].get("semantic_signature") == wanted]
                if not candidates or (config.execution == "external" and not library._allowed_ids(candidates, "external_embedding")):
                    continue
            with embeddings.using_config(config):
                key = embeddings._provider_cache_key()
                if key in seen:
                    continue
                seen.add(key)
                result["attempted"] += 1
                result["connected"] += int(embeddings.warm_connection())
        except Exception as exc:
            # Connection/config error messages may contain secrets; omit them.
            result["failed"] += 1
            logging.getLogger(__name__).warning("Knowledge warmup failed type=%s", type(exc).__name__)
    return result


def public_config(config, profile_id=None):
    values = config.provider_kwargs()
    return {"id": profile_id, "enabled": config.enabled, "model": config.model or "",
            "base_url": values.get("base_url", ""), "dimensions": config.dimensions,
            "batch_size": config.batch_size, "key_configured": bool(values.get("api_key"))}


def settings():
    with registry() as db:
        state = dict(db.execute("SELECT revision,pending FROM state WHERE id=1").fetchone())
        row = db.execute("SELECT config FROM profiles WHERE id=?", (state["pending"],)).fetchone()
    return {"revision": state["revision"], "default": public_config(embeddings._embedding_config()),
            "pending": public_config(KnowledgeEmbeddingConfig.model_validate_json(row[0]), state["pending"]) if row else None}


def save(body: EmbeddingUpdate):
    with registry() as db:
        db.execute("BEGIN IMMEDIATE")
        state = db.execute("SELECT revision,pending FROM state WHERE id=1").fetchone()
        if state["revision"] != body.expected_revision:
            raise GenerationConflict("模型配置已变化，请刷新后保存")
        prior = db.execute("SELECT config FROM profiles WHERE id=?", (state["pending"],)).fetchone()
        previous = KnowledgeEmbeddingConfig.model_validate_json(prior[0]) if prior else embeddings._embedding_config()
        old = previous.provider_kwargs()
        if body.api_key is None and body.base_url.rstrip("/") != str(old.get("base_url", "")).rstrip("/"):
            raise ValueError("API 地址已变化，请重新填写该地址的密钥")
        key = body.api_key if body.api_key is not None else old.get("api_key")
        if not key:
            raise ValueError("请填写 API Key")
        config = KnowledgeEmbeddingConfig(enabled=True, model=body.model, base_url=body.base_url, api_key=key,
            dimensions=body.dimensions, batch_size=body.batch_size, execution="external", max_retries=0,
            chunk_size=body.batch_size, request_timeout=30, check_embedding_ctx_length=False,
            model_kwargs={"encoding_format": "float"})
        profile = "emb_" + uuid4().hex
        db.execute("INSERT INTO profiles VALUES (?,?,?)", (profile, signature(config), config.model_dump_json()))
        db.execute("UPDATE state SET revision=revision+1,pending=? WHERE id=1", (profile,))
    return settings()


def options():
    result = settings()
    pending = result["pending"]
    # Non-administrators can select approved connections, but cannot read hosts or credentials.
    return {"pending": {k: pending[k] for k in ("id", "model", "dimensions")} if pending else None}


def test_connection(profile_id: str, key: str):
    config = profile_config(profile_id)
    with registry() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT profile,response FROM tests WHERE key=?", (key,)).fetchone()
        if prior:
            if prior["profile"] != profile_id:
                raise GenerationConflict("测试幂等键已用于其他配置")
            return json.loads(prior["response"])
        result = {"state": "unknown", "profile": profile_id, "model_calls": 1,
                  "message": "请求已登记；结果未知时不会自动重试"}
        db.execute("INSERT INTO tests VALUES (?,?,?)", (key, profile_id, json.dumps(result)))
    try:
        from app.ndt.kb.enhancements import vector
        with embeddings.using_config(config):
            values = embeddings._provider().embed_documents(["连接测试：两个传感器之间的距离"])
        if len(values) != 1:
            raise ValueError("向量数量不匹配")
        vector(values[0], config.dimensions)
        result.update(state="complete", dimensions=len(values[0]), message="连接正常，向量维度校验通过")
    except Exception:
        # Provider errors may include credentials or response bodies; never return them.
        result.update(state="failed_or_unknown", message="测试未完成，请检查连接、密钥及维度；同一请求不会重复发送")
    with registry() as db:
        db.execute("UPDATE tests SET response=? WHERE key=?", (json.dumps(result), key))
    return result


def vector_status(library, generation=None):
    generation, entries = library.store.entries(generation)
    visible = [e for e in entries if library._allowed(e.metadata["library"], "display")]
    sections = [e for e in visible if e.entry_type == "section" and e.metadata["block"].get("enabled", True) and e.metadata["block"].get("chunk_role") != "parent"]
    path = library.store.directory(generation) / "retrieval.sqlite3" if generation else None
    rows = {}
    if path and path.exists():
        from deerflow.knowledge.sqlite_index import _connect
        with _connect(path, readonly=True) as db:
            rows = {key: (sig, dimensions) for key, sig, dimensions in db.execute("SELECT id,signature,json_array_length(value) FROM vectors")}
    output = []
    for entry in visible:
        if entry.entry_type != "document":
            continue
        doc = entry.metadata["library"]
        chunks = [e for e in sections if e.metadata["library"]["document_id"] == doc["document_id"]]
        try:
            config = config_for_entries([entry])
            available = True
        except ValueError:
            config = embeddings._embedding_config()
            available = False
        wanted = doc.get("semantic_signature")
        present = [rows[e.index_id] for e in chunks if e.index_id in rows and rows[e.index_id][0] == wanted]
        enabled = bool(doc.get("parameters", {}).get("semantic_index"))
        permitted = config.execution != "external" or library._allowed(doc, "external_embedding")
        matched = bool(available and config.enabled and wanted == signature(config))
        state = "not_enabled" if not enabled else "permission_required" if not permitted else "model_mismatch" if not matched else "complete" if chunks and len(present) == len(chunks) else "incomplete"
        output.append({"document_id": doc["document_id"], "total": len(chunks), "indexed": len(present),
            "state": state, "model": config.model if matched else None,
            "dimensions": sorted({dimensions for _, dimensions in present}), "model_matches": matched})
    with library.db() as db:
        jobs = db.execute("SELECT id,state,error,payload FROM library_jobs ORDER BY created_at DESC").fetchall()
    for item in output:
        job = next((j for j in jobs if any(d.get("document_id") == item["document_id"] for d in json.loads(j["payload"]).get("files", []))), None)
        item["latest_job"] = {"id": job["id"], "state": job["state"], "error": "构建失败，请查看更新与历史" if job["error"] else None} if job else None
    from app.ndt.kb import vector_store
    return {"generation": generation, "storage": "sqlite", "vector_backend": vector_store.status(library, generation), "documents": output,
            "total": sum(d["total"] for d in output), "indexed": sum(d["indexed"] for d in output)}
