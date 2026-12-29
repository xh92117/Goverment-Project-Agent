"""Scoped knowledge-library service; candidates never change the live pointer."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import logging
import time
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Literal
from uuid import uuid4
from xml.etree import ElementTree as ET

from app.ndt.json_utils import canonical_json
from app.ndt.kb.library_lock import library_builder, library_reader, library_writer, lock_for
from app.ndt.kb.library_schemas import BuildRequest, BuildStart, LibraryReference, LibrarySearch, RecipeParameters, RetrievalSettings, TestSet
from app.ndt.kb.schemas import EvidenceRef, MaterialReference
from app.ndt.kb.recipes import METHODS, RECIPE_VERSION, TYPES, chunks, compile_template, digest, parse, recommend
from deerflow.config.paths import get_paths
from deerflow.knowledge.generations import GenerationConflict, KnowledgeGenerations, write_snapshot_file
from deerflow.knowledge.schemas import KnowledgeIndexEntry, KnowledgeIndexSearchRequest
from deerflow.knowledge.sqlite_index import search_sqlite_knowledge_index_candidates
from deerflow.utils.time import now_iso


class UnretrievedReference(PermissionError):
    """A reference was not issued by retrieval; never infer missing authority."""

    def __init__(self):
        message = "请原样复制检索或 Wiki 导航返回的单个 reference，包含 context_start/context_end；不得合并、扩大或改写片段范围。请逐条读取已有引用，必要时重新检索取得新引用。"
        super().__init__(message)
        self.data = {"reason": "reference_not_retrieved", "effect_status": "not_started", "message": message}


class StandardReferenceRequiresDedicatedTool(PermissionError):
    def __init__(self, scope: str):
        message = f"标准规程引用请使用 read_{scope}_standard 读取。"
        super().__init__(message)
        self.data = {"reason": "use_standard_reader", "effect_status": "not_started", "message": message}


def _excerpt_evidence(evidence):
    """Source-derived metadata must not disclose text outside the allowed excerpt."""
    from app.ndt.kb.chunking import heading
    content = evidence["content"]
    block = evidence["location"]
    parsed = heading(block["title"])
    number = block.get("clause_number") or (parsed[2] if parsed else None) or ""
    title = block["title"] if block["title"] in content else number
    location = {**block, "title": title}
    location.pop("overlap_context", None)
    location.pop("wiki", None)
    if "heading_path" in block:
        location["heading_path"] = [item for item in block["heading_path"] if item in content]
    if block.get("visual"):
        visual = block["visual"]
        location["visual"] = {**visual,
            "regions": [{k: v for k, v in region.items() if k != "text"} for region in visual["regions"]],
            "tables": [{"bbox": table["bbox"]} for table in visual.get("tables", [])]}
    metadata = {**evidence["metadata"], "number": number or title}
    contract = metadata.get("contract")
    if contract:
        metadata["contract"] = {**contract, "excerpt_only": True,
            "summary": contract["summary"] if contract["summary"] in content else "",
            "sections": [item for item in contract["sections"] if item in content],
            "fields": [item for item in contract["fields"] if item["name"] in content]}
    evidence.update(metadata=metadata, location=location)
    # Related sources retain their proof references; their text needs its own
    # authorized read instead of being copied around that source's snippet limit.
    if "citation_path" in evidence:
        evidence["citation_path"] = [{**edge, "quote": ""} for edge in evidence["citation_path"]]
    if "template" in evidence:
        evidence["template"] = metadata["contract"]
    return evidence


def library_root(owner: str, scope: str) -> Path:
    if not owner or scope not in {"public", "private"}:
        raise PermissionError("需要真实账号及明确的资料范围")
    paths = get_paths()
    root = ((paths.base_dir / "ndt_public" if scope == "public" else paths.user_dir(owner) / "ndt") / "library").resolve()
    if os.name == "nt" and not str(root).startswith("\\\\?\\"):
        return Path("\\\\?\\UNC\\" + str(root)[2:] if str(root).startswith("\\\\") else "\\\\?\\" + str(root))
    return root


def recover_library_jobs() -> int:
    """Single-Gateway startup: never replay a build with an unknown receipt."""
    paths = get_paths()
    roots = [paths.base_dir / "ndt_public" / "library", *(paths.base_dir / "users").glob("*/ndt/library")]
    recovered = 0
    for root in roots:
        database = root / "generations" / "catalog.sqlite3"
        if not database.is_file():
            continue
        with sqlite3.connect(database) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='library_jobs'").fetchone():
                recovered += db.execute("UPDATE library_jobs SET state='failed',error=?,updated_at=? WHERE state IN ('queued','parsing','extracting','storing','indexing')", ("构建进程已退出；请核验候选后重试", now_iso())).rowcount
    return recovered


class LibraryService:
    def __init__(self, owner: str, scope: str):
        self.owner, self.scope = owner, scope
        self.root = library_root(owner, scope)
        self.store = KnowledgeGenerations(self.root / "generations")

    @contextmanager
    def db(self):
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS library_uploads (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS library_jobs (id TEXT PRIMARY KEY, operation_key TEXT UNIQUE NOT NULL,
                    request_hash TEXT NOT NULL, state TEXT NOT NULL, payload TEXT NOT NULL,
                    result TEXT, error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS library_previews (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS library_model_receipts (key TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS library_documents (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS library_tests (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS library_evaluations (test_id TEXT, generation TEXT, payload TEXT NOT NULL, PRIMARY KEY(test_id,generation));
                CREATE TABLE IF NOT EXISTS library_package_exports (key TEXT PRIMARY KEY, request_hash TEXT NOT NULL, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS library_grants (owner TEXT NOT NULL, reference_hash TEXT NOT NULL,
                    PRIMARY KEY(owner, reference_hash));
                CREATE TABLE IF NOT EXISTS library_events (id INTEGER PRIMARY KEY, actor TEXT NOT NULL,
                    action TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL);
            """)
            yield db

    def event(self, action: str, payload: dict):
        with self.db() as db:
            db.execute("INSERT INTO library_events(actor,action,payload,created_at) VALUES (?,?,?,?)",
                       (self.owner, action, canonical_json(payload), now_iso()))

    @library_writer
    def upload(self, name: str, data: bytes, authorization_source: str) -> dict:
        name = Path(name.replace("\\", "/")).name
        extension = Path(name).suffix.lower()
        if extension not in {".pdf", ".docx", ".txt", ".md", ".markdown"}:
            raise ValueError("仅支持 PDF、DOCX、TXT 与 Markdown")
        if not data or len(data) > 25 * 1024 * 1024 or not authorization_source.strip():
            raise ValueError("文件为空、超过25MB，或缺少存储授权来源")
        source_hash = digest(data)
        path = self.root / "originals" / source_hash / ("source" + extension)
        if not path.exists():
            try:
                write_snapshot_file(path, data)
            except FileExistsError:
                pass
        if digest(path.read_bytes()) != source_hash:
            raise ValueError("原件完整性校验失败")
        upload_id = "up_" + uuid4().hex
        # PDF upload inspects metadata only; preview gates the remote parser.
        try:
            with self.db() as db:
                cached = db.execute("""SELECT payload FROM library_uploads WHERE json_extract(payload,'$.source_sha256')=?
                    AND json_extract(payload,'$.extension')=? AND json_extract(payload,'$.recipe_version')=?
                    AND json_extract(payload,'$.error') IS NULL LIMIT 1""", (source_hash, extension, RECIPE_VERSION)).fetchone()
            parsed = json.loads(cached[0])["parsed"] if cached and extension != ".pdf" else parse(path, extension)
            suggestion = recommend(parsed)
            error = None
        except (ValueError, OSError, UnicodeError, RuntimeError, zipfile.BadZipFile, ET.ParseError, KeyError) as exc:
            parsed, suggestion, error = None, None, str(exc)
        payload = {"upload_id": upload_id, "filename": name, "extension": extension,
                   "source_sha256": source_hash, "size": len(data), "parsed": parsed,
                   "recommendation": suggestion, "error": error, "authorization_source": authorization_source, "recipe_version": RECIPE_VERSION}
        with self.db() as db:
            db.execute("INSERT INTO library_uploads VALUES (?,?)", (upload_id, canonical_json(payload)))
        return {key: value for key, value in payload.items() if key != "parsed"} | {"fields": parsed["fields"] if parsed else []}

    def _upload(self, upload_id: str) -> dict:
        with self.db() as db:
            row = db.execute("SELECT payload FROM library_uploads WHERE id=?", (upload_id,)).fetchone()
        if row is None:
            raise KeyError("文件不属于当前知识库")
        result = json.loads(row[0])
        if result["error"]:
            raise ValueError(result["error"])
        return result

    @library_reader
    def documents(self, generation: str | None = None) -> list[dict]:
        generation, entries = self.store.entries(generation)
        with self.db() as db:
            display = {row[0]: json.loads(row[1]) for row in db.execute("SELECT id,payload FROM library_documents")}
        result = []
        for entry in entries:
            if entry.entry_type != "document":
                continue
            doc = entry.metadata["library"]
            policy = self.store.policy(doc["document_id"]) or {}
            result.append({**doc, **display.get(doc["document_id"], {}), "generation": generation,
                           "standard": {**doc["standard"], **policy.get("status", {})} if doc.get("standard") else None,
                           "permissions": policy.get("permissions", doc["permissions"]), "deleted": policy.get("deleted", False)})
        counts = {}
        child_counts = {}
        wiki_counts = {}
        for entry in entries:
            if entry.entry_type == "section" and entry.metadata["library"]["method"] != "graph":
                if entry.metadata["block"].get("wiki"):
                    doc_id = entry.metadata["library"]["document_id"]
                    wiki_counts[doc_id] = wiki_counts.get(doc_id, 0) + 1
                    continue
                if entry.metadata["block"].get("chunk_role") == "child":
                    doc_id = entry.metadata["library"]["document_id"]
                    child_counts[doc_id] = child_counts.get(doc_id, 0) + int(entry.metadata["block"].get("enabled", True))
                    continue
                values = counts.setdefault(entry.metadata["library"]["document_id"], [0, 0, 0])
                values[0] += 1
                values[1] += int(entry.metadata["block"].get("enabled", True))
                values[2] += int(entry.metadata["block"].get("edited", False))
        for doc in result:
            total, enabled, edited = counts.get(doc["document_id"], [0, 0, 0])
            doc.update(chunk_count=total, enabled_chunk_count=enabled, edited_chunk_count=edited,
                       wiki_page_count=wiki_counts.get(doc["document_id"], 0),
                       retrieval_chunk_count=child_counts.get(doc["document_id"], enabled))
        return result

    @library_reader
    def structure(self, document_id: str, generation: str | None = None) -> dict:
        current, entries = self.store.entries(generation)
        results = []
        children = {}
        for entry in entries:
            if entry.entry_type == "section" and entry.metadata["library"]["document_id"] == document_id and entry.metadata["block"].get("chunk_role") == "child":
                evidence = self._read_entry(self._reference(current, entry), entry, snapshot_entries=entries)
                children.setdefault(entry.metadata["block"]["parent_anchor"], []).append({"anchor": entry.source_anchor, "text": evidence["content"], "token_estimate": entry.metadata["block"]["token_estimate"]})
        for entry in entries:
            if entry.entry_type != "section" or entry.metadata["library"]["document_id"] != document_id or entry.metadata["block"].get("chunk_role") == "child":
                continue
            evidence = self._read_entry(self._reference(current, entry), entry, snapshot_entries=entries)
            results.append({**evidence, "title": evidence["metadata"]["title"], "edition": evidence["metadata"]["edition"], "route": "structure",
                            "retrieval_children": children.get(entry.source_anchor, [])})
        return {"results": results}

    def catalog(self, *, history_limit=20, history_offset=0) -> dict:
        from app.ndt.kb.deletion import resume_deletions
        resume_deletions(self)
        return self._catalog(history_limit=history_limit, history_offset=history_offset)

    @library_reader
    def _catalog(self, *, history_limit, history_offset) -> dict:
        from app.ndt.kb.enhancements import capabilities
        from app.ndt.kb.packages import availability
        state = self.store.state()
        snapshot_documents = {}
        def snapshot(generation):
            if generation not in snapshot_documents:
                snapshot_documents[generation] = self.documents(generation) if generation else []
            return snapshot_documents[generation]
        documents = snapshot(state["active"])
        with self.db() as db:
            activated = {row[0] for row in db.execute("SELECT json_extract(response,'$.active') FROM operations WHERE json_extract(response,'$.active') IS NOT NULL")}
            job_rows = db.execute("SELECT * FROM library_jobs ORDER BY created_at DESC LIMIT 100").fetchall()
            jobs = [self._job_row(row) for row in job_rows]
            events = [{**dict(row), "payload": json.loads(row["payload"])} for row in db.execute("SELECT * FROM library_events ORDER BY id DESC LIMIT 100")]
            tests = [{"id": row[0], **json.loads(row[1])} for row in db.execute("SELECT * FROM library_tests")]
        completed = {}
        def document_ids(generation):
            return {doc["document_id"] for doc in snapshot(generation)}

        job_generations = {job["id"]: job["result"]["generation"] for job in jobs if job["result"]}
        for job, row in zip(jobs, job_rows):
            files = json.loads(row["payload"]).get("files", [])
            keys = {(doc["document_id"], doc["source_sha256"], doc["method"]) for doc in files}
            generation = (job["result"] or {}).get("generation")
            if job["state"] in {"testable", "failed", "interrupted", "cancelled"} and keys and keys.issubset(completed) and generation != state["active"]:
                successor = completed[next(iter(keys))]
                if not generation or document_ids(generation).issubset(document_ids(job_generations[successor])):
                    job["superseded_by"] = successor
            if job["state"] == "testable":
                for key in keys:
                    completed.setdefault(key, job["id"])
        superseded = {job["result"]["generation"] for job in jobs if job.get("superseded_by") and job["result"]}
        generations = self.store.list()
        inventory = {}
        active_docs = {doc["document_id"]: doc for doc in documents}
        for item in generations:
            item["usage"] = "active" if item["id"] == state["active"] else "history" if item["id"] in activated or item["id"] in superseded else "pending"
            # A retained document is already enabled when a newer snapshot includes it.
            if item["usage"] == "pending" and item["status"] == "ready":
                prior_docs = snapshot(item["id"])
                if prior_docs and all(doc["document_id"] in active_docs and active_docs[doc["document_id"]]["revision"] == doc["revision"] for doc in prior_docs) and self.retrieval_settings(item["id"]) == self.retrieval_settings(state["active"]):
                    item["usage"] = "history"
            if item["status"] == "ready" and item["usage"] != "history":
                item["retrieval"] = self.retrieval_settings(item["id"]).model_dump()
            if item["status"] != "ready" or item["usage"] == "history":
                continue
            for doc in (documents if item["usage"] == "active" else snapshot(item["id"])):
                current = active_docs.get(doc["document_id"])
                if current and current["revision"] == doc["revision"]:
                    doc = current
                inventory.setdefault(doc["document_id"], doc)
        history = [item for item in generations if item["usage"] == "history"]
        visible_history = history[history_offset:history_offset + history_limit]
        for item in visible_history:
            if item["status"] == "ready":
                item["retrieval"] = self.retrieval_settings(item["id"]).model_dump()
        generations = [item for item in generations if item["usage"] != "history"] + visible_history
        return {**state, "documents": documents, "inventory": list(inventory.values()), "generations": generations, "jobs": jobs,
                "history": {"offset": history_offset, "limit": history_limit, "total": len(history), "has_more": history_offset + len(visible_history) < len(history)},
                "retrieval": self.retrieval_settings(state["active"]).model_dump(),
                "events": events, "test_sets": tests, "methods": METHODS, "types": TYPES,
                "capabilities": {**capabilities(), "mineru": bool(os.getenv("MINERU_API_TOKEN", "").strip()),
                                 **({"packages": availability()} if self.scope == "public" else {})}, "parameter_schema": RecipeParameters.model_json_schema()}

    def retrieval_settings(self, generation):
        path = self.store.directory(generation) / "retrieval.json" if generation else None
        return RetrievalSettings.model_validate_json(path.read_text(encoding="utf-8")) if path and path.is_file() else RetrievalSettings()

    @library_reader
    def preview(self, request: BuildRequest, *, recover_parses=False) -> dict:
        from app.ndt.kb.embedding_models import config_for_entries, profile_config
        from deerflow.knowledge import embeddings
        revision = self.store.state()["revision"]
        _, base_entries = self.store.entries(request.base_generation)
        config = profile_config(request.embedding_profile) if request.embedding_profile else config_for_entries(base_entries)
        with embeddings.using_config(config):
            return self._preview(request, revision=revision, recover_parses=recover_parses)

    def _preview(self, request: BuildRequest, *, revision, recover_parses=False) -> dict:
        library_revision = revision
        base, entries = self.store.entries(request.base_generation)
        prior = {entry.metadata["library"]["document_id"]: entry.metadata["library"] for entry in entries if entry.entry_type == "document"}
        files, used = [], set()
        usage = {"parser_requests": 0}
        for choice in request.files:
            source = self._upload(choice.upload_id)
            doc_id = choice.document_id
            existing = prior.get(doc_id) if doc_id else None
            if doc_id and not existing:
                raise KeyError("待更新文档不属于此候选版本")
            if not doc_id and not choice.independent:
                duplicate = next((doc for doc in prior.values() if doc["source_sha256"] == source["source_sha256"]), None)
                if duplicate:
                    existing, doc_id = duplicate, duplicate["document_id"]
                elif any(doc["filename"] == source["filename"] for doc in prior.values()):
                    raise ValueError("同名文件内容不同：请选择待更新文档或明确选择独立文档")
            doc_id = doc_id or "doc_" + digest(self.scope + self.owner + choice.upload_id)[:32]
            if doc_id in used:
                raise ValueError("同一批次不能重复修改同一文档")
            used.add(doc_id)
            permission = choice.standard.license.model_dump() if choice.standard else choice.permissions.model_dump()
            if existing and not self._allowed(existing, "store_full_text"):
                raise PermissionError("文档已撤销原文存储许可")
            if choice.method == "visual":
                from app.ndt.kb.visual import inspect_pdf
                source = {**source, "parsed": inspect_pdf(self, source, choice.parameters)}
            elif source["extension"] == ".pdf":
                from app.ndt.kb.pdf_parser import parse_pdf
                source = {**source, "parsed": parse_pdf(self, source, permission, existing, usage=usage, recover=recover_parses)}
            blocks = chunks(source["parsed"], choice)
            if choice.method == "visual":
                from app.ndt.kb.visual import bind_locations
                bind_locations(blocks, source["parsed"])
            contract = compile_template(source["parsed"], choice, blocks)
            if not blocks:
                raise ValueError("没有可索引的正文")
            parsed_fingerprint = digest(canonical_json({k: source["parsed"][k] for k in ("pages", "fields", "parser", "parser_signature") if k in source["parsed"]}))
            revision = digest(canonical_json({"source": source["source_sha256"], "parser": parsed_fingerprint,
                "recipe": "ndt-graph-source-1" if choice.method == "graph" else RECIPE_VERSION, "selection": choice.model_dump(mode="json", exclude={"upload_id", "document_id", "independent"})}))
            if contract:
                contract.update(template_id=doc_id, revision=revision, source_sha256=source["source_sha256"], source_anchors=[block["anchor"] for block in blocks])
            old_hashes = set(existing.get("block_hashes", [])) if existing else set()
            warnings = []
            if contract and not contract["confirmed"]:
                warnings.append("请确认模板章节、字段及来源后构建")
            if contract and contract["mode"] == "section_reference":
                warnings.append("未发现明确字段，仅作为章节参考模板")
            target = choice.parameters.parent_target_tokens if choice.parameters.chunk_strategy == "parent_child" else choice.parameters.target_tokens
            if choice.method != "graph" and choice.parameters.chunk_strategy != "delimiter" and any(block["token_estimate"] > target for block in blocks):
                warnings.append("完整段落或表格超过目标块长，已保留结构")
            semantic_signature = None
            graph_signature = None
            graph_prompt = None
            wiki_signature = None
            wiki_prompt_signature = None
            if choice.method == "llm_wiki":
                from app.ndt.kb import wiki
                if not permission.get("external_model"):
                    raise PermissionError("请先允许模型处理资料以整理 Wiki")
                if len(wiki.batches(blocks)) > choice.parameters.max_wiki_calls:
                    raise ValueError("Wiki 整理调用预算不足，请调整上限")
                _, wiki_signature = wiki.model_signature(choice.parameters)
                wiki_prompt_signature = wiki.PROMPT_SIGNATURE
                revision = digest(revision + wiki_signature + wiki_prompt_signature)
            if choice.method == "graph" and choice.parameters.graph_extraction == "model":
                from app.ndt.kb.graph import batches, model_signature
                from app.ndt.kb.graph_prompts import resolve
                if not permission.get("external_model"):
                    raise PermissionError("请先允许模型处理资料以提取图谱")
                if len(batches(blocks)) > choice.parameters.max_graph_calls:
                    raise ValueError("图谱提取调用预算不足，请调整上限")
                _, graph_signature = model_signature(choice.parameters)
                graph_prompt = resolve(choice.parameters, document_type=choice.document_type, title=choice.title,
                                       filename=source["filename"], extension=source["extension"], blocks=blocks)
                revision = digest(revision + graph_signature + graph_prompt["signature"])
            if choice.parameters.semantic_index:
                from deerflow.knowledge import embeddings
                config = embeddings._embedding_config()
                if not config.enabled:
                    raise ValueError("尚未配置真实 embedding")
                if config.execution == "external" and not permission.get("external_embedding"):
                    raise PermissionError("资料未许可外部 embedding")
                if config.execution == "external" and config.provider_kwargs().get("max_retries") != 0:
                    raise ValueError("外部 embedding 部署配置须显式设置 max_retries: 0，避免隐式重试")
                semantic_signature = embeddings.configured_embedding_signature()
                revision = digest(revision + semantic_signature)
                if contract:
                    contract["revision"] = revision
            doc = {"document_id": doc_id, "revision": revision, "source_revision": source["source_sha256"],
                "embedding_profile": request.embedding_profile or (existing or {}).get("embedding_profile"),
                "parse_revision": digest(source["source_sha256"] + parsed_fingerprint),
                "parser": source["parsed"]["parser"],
                "source_sha256": source["source_sha256"], "filename": source["filename"], "extension": source["extension"],
                "title": choice.title, "document_type": choice.document_type, "edition": choice.standard.edition if choice.standard else choice.edition,
                "method": choice.method, "method_version": "ndt-llm-wiki-1" if choice.method == "llm_wiki" else "ndt-graph-source-1" if choice.method == "graph" else RECIPE_VERSION, "parameters": choice.parameters.model_dump(),
                "semantic_signature": semantic_signature, "graph_signature": graph_signature, "graph_prompt": graph_prompt,
                **({"wiki_signature": wiki_signature, "wiki_prompt_signature": wiki_prompt_signature} if wiki_signature else {}),
                "visual_metrics": {k: source["parsed"].get(k) for k in ("ocr_pages", "visual_pages", "vision_calls")},
                "parameters_hash": digest(canonical_json(choice.parameters.model_dump())), "permissions": permission,
                "standard": choice.standard.model_dump(mode="json") if choice.standard else None,
                "contract": contract, "block_hashes": [block["content_sha256"] for block in blocks],
                "recommendation": source["recommendation"], "blocks": blocks,
                "dependencies": {"source": source["source_sha256"], "parse": source["parsed"]["text_sha256"], "recipe": RECIPE_VERSION,
                                 "parser_signature": source["parsed"].get("parser_signature")},
                "change": "duplicate" if existing and existing["revision"] == revision else "modified" if existing else "added",
                "reused_blocks": sum(block["content_sha256"] in old_hashes for block in blocks), "warnings": warnings}
            files.append(doc)
        payload = {"base_generation": base, "request": request.model_dump(mode="json"), "files": files}
        preview_id = digest(canonical_json(payload))
        with lock_for(self.root), self.db() as db:
            if self.store.state()["revision"] != library_revision:
                raise GenerationConflict("预览期间知识库已变化，请重新预览")
            db.execute("INSERT OR IGNORE INTO library_previews VALUES (?,?)", (preview_id, canonical_json(payload)))
        return {"preview_id": preview_id, "expected_version": library_revision, **payload, "cost": None, **usage,
                "model_calls": None if any(doc["parser"] == "pdf:mineru" for doc in files) else 0}

    @library_reader
    def start(self, body: BuildStart, key: str) -> dict:
        request_hash = digest(canonical_json(body.model_dump(mode="json")))
        with self.db() as db:
            existing = db.execute("SELECT * FROM library_jobs WHERE operation_key=?", (key,)).fetchone()
        if existing:
            if existing["request_hash"] != request_hash:
                raise GenerationConflict("幂等键已用于其他构建")
            return self._job_row(existing)
        preview = self.preview(body.request.model_copy(deep=True))
        if preview["preview_id"] != body.preview_id:
            raise GenerationConflict("预览已失效，请重新预览")
        if any(doc["contract"] and not doc["contract"]["confirmed"] for doc in preview["files"]):
            raise ValueError("请确认模板字段与来源")
        return self.enqueue(preview, request_hash, key, expected_version=preview["expected_version"])

    @library_writer
    def enqueue(self, preview: dict, request_hash: str, key: str, *, expected_version=None) -> dict:
        job_id = uuid4().hex
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM library_jobs WHERE operation_key=?", (key,)).fetchone()
            if existing:
                if existing["request_hash"] != request_hash:
                    raise GenerationConflict("幂等键已用于其他构建")
                return self._job_row(existing)
            if expected_version is not None and db.execute("SELECT revision FROM state WHERE singleton=1").fetchone()[0] != expected_version:
                raise GenerationConflict("知识库已变化，请重新打开文档")
            db.execute("INSERT INTO library_jobs VALUES (?,?,?,?,?,?,?,?,?)", (job_id, key, request_hash, "queued", canonical_json(preview), None, None, now_iso(), now_iso()))
        self.event("build_queued", {"job_id": job_id})
        return self.job(job_id)

    @staticmethod
    def _job_row(row) -> dict:
        value = dict(row)
        value.pop("payload", None)
        value.pop("request_hash", None)
        value.pop("operation_key", None)
        value["result"] = json.loads(value["result"]) if value["result"] else None
        return value

    def job(self, job_id: str) -> dict:
        with self.db() as db:
            row = db.execute("SELECT * FROM library_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._job_row(row)

    @library_builder
    def run(self, job_id: str):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM library_jobs WHERE id=?", (job_id,)).fetchone()
            if row is None or row["state"] != "queued":
                return
            db.execute("UPDATE library_jobs SET state='parsing',updated_at=? WHERE id=?", (now_iso(), job_id))
            payload = json.loads(row["payload"])
        started = time.monotonic()
        try:
            for document in payload["files"]:
                if not self._allowed(document, "store_full_text"):
                    raise PermissionError("资料存储许可已撤销")
                source_path = self.root / "originals" / document["source_sha256"] / ("source" + document["extension"])
                if digest(source_path.read_bytes()) != document["source_sha256"]:
                    raise ValueError("原件已变化，请重新导入并预览")
            with self.db() as db:
                db.execute("UPDATE library_jobs SET state='indexing',updated_at=? WHERE id=? AND state='parsing'", (now_iso(), job_id))
            previous = []
            if payload["base_generation"]:
                _, previous = self.store.entries(payload["base_generation"])
            replaced = {doc["document_id"] for doc in payload["files"]}
            usage = {}

            def progress(state):
                with self.db() as db:
                    db.execute("UPDATE library_jobs SET state=?,updated_at=? WHERE id=? AND state IN ('parsing','extracting','storing','indexing')", (state, now_iso(), job_id))

            def builder(directory: Path):
                output = []
                retrieval = payload.get("request", {}).get("retrieval")
                settings = RetrievalSettings.model_validate(retrieval) if retrieval is not None else self.retrieval_settings(payload["base_generation"])
                write_snapshot_file(directory / "retrieval.json", settings.model_dump_json().encode())
                for entry in previous:
                    if entry.metadata["library"]["document_id"] in replaced:
                        continue
                    retained = entry.metadata["library"]
                    current = self.store.policy(retained["document_id"]) or {}
                    if not current.get("permissions", retained["permissions"]).get("store_full_text"):
                        raise PermissionError("基础版本包含已撤销存储许可的资料，不能复制到新候选")
                    source = self.store.directory(payload["base_generation"]) / entry.file_path
                    destination = directory / entry.file_path
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, destination)
                    output.append(entry)
                for document in payload["files"]:
                    if document["method"] == "llm_wiki":
                        from app.ndt.kb.wiki import build_pages
                        progress("extracting")
                        pages = build_pages(self, document, document["blocks"], usage)
                        document = {**document, "blocks": [*document["blocks"], *pages]}
                        progress("indexing")
                    common = {key: value for key, value in document.items() if key != "blocks"}
                    doc_id = document["document_id"]
                    doc_path = f"derived/{doc_id}/document.json"
                    write_snapshot_file(directory / doc_path, canonical_json(common).encode())
                    if document["contract"]:
                        contract = document["contract"]
                        page = "# " + document["title"] + "\n\n" + contract["summary"] + "\n\n"
                        page += "\n".join(f"- {field['name']}：{field['kind']} {field['unit']}；来源 {field['source']}；原文位置 {field['anchor']}" for field in contract["fields"])
                        write_snapshot_file(directory / f"derived/{doc_id}/wiki.md", page.encode())
                    output.append(KnowledgeIndexEntry(index_id=doc_id, title=document["title"], category=TYPES[document["document_type"]],
                        file_path=doc_path, created_at=now_iso(), updated_at=now_iso(), metadata={"library": common}))
                    from app.ndt.kb.chunking import index_blocks, index_context
                    for block in index_blocks(document["blocks"], document["parameters"]):
                        index_id = doc_id + "_" + block["anchor"].replace(":", "_")
                        path = f"derived/{doc_id}/{block['anchor'].replace(':', '_')}.md"
                        unchanged = next((old for old in previous if old.entry_type == "section" and old.metadata["library"]["document_id"] == doc_id and old.metadata["block"]["content_sha256"] == block["content_sha256"]), None)
                        if unchanged:
                            (directory / path).parent.mkdir(parents=True, exist_ok=True)
                            shutil.copyfile(self.store.directory(payload["base_generation"]) / unchanged.file_path, directory / path)
                        else:
                            write_snapshot_file(directory / path, block["text"].encode())
                        index_title, summary = index_context(block)
                        output.append(KnowledgeIndexEntry(index_id=index_id, title=document["title"] + " · " + index_title,
                            category=TYPES[document["document_type"]], entry_type="section", file_path=path,
                            source_anchor=block["anchor"], summary=summary, document_type=document["document_type"],
                            created_at=now_iso(), updated_at=now_iso(), metadata={"library": common, "block": {key: value for key, value in block.items() if key != "text"}}))
                from app.ndt.kb.enhancements import build_auxiliary
                usage.update(build_auxiliary(self, directory, output, progress, allow_graph_model=True))
                return output

            result = self.store.build("library:" + job_id, row["request_hash"], builder)
            if result["status"] != "ready":
                raise ValueError("构建回执不完整，请重试失败任务")
            result.update(elapsed_ms=round((time.monotonic() - started) * 1000), model_calls=usage.get("embedding_calls", 0) + usage.get("graph_model_calls", 0) + usage.get("wiki_model_calls", 0), cost=None, usage=usage,
                          changes=[{key: doc[key] for key in ("document_id", "title", "change", "reused_blocks", "warnings")} for doc in payload["files"]])
            with self.db() as db:
                db.execute("UPDATE library_jobs SET state='testable',result=?,updated_at=? WHERE id=? AND state='indexing'", (canonical_json(result), now_iso(), job_id))
            self.event("build_testable", {"job_id": job_id, **result})
        except Exception as exc:
            with self.db() as db:
                db.execute("UPDATE library_jobs SET state='failed',error=?,updated_at=? WHERE id=?", (str(exc)[:500], now_iso(), job_id))

    @library_writer
    def retry(self, job_id: str, key: str) -> dict:
        with self.db() as db:
            row = db.execute("SELECT * FROM library_jobs WHERE id=?", (job_id,)).fetchone()
        if row is None or row["state"] not in {"failed", "cancelled"}:
            raise GenerationConflict("仅失败或取消的任务可重试")
        previous = json.loads(row["payload"])
        if previous.get("adjustment"):
            from app.ndt.kb.chunk_edits import start_adjustment
            from app.ndt.kb.library_schemas import ChunkBuild
            return start_adjustment(self, previous["adjustment"]["document_id"], ChunkBuild(preview_id=previous["preview_id"], request=previous["adjustment"]["request"]), key)
        body = BuildStart(preview_id=previous["preview_id"], request=BuildRequest.model_validate(previous["request"]))
        return self.start(body, key)

    def cancel(self, job_id: str):
        with self.db() as db:
            changed = db.execute("UPDATE library_jobs SET state='cancelled',updated_at=? WHERE id=? AND state='queued'", (now_iso(), job_id)).rowcount
        if not changed:
            raise GenerationConflict("任务已开始或已结束，不能声明取消成功")
        return self.job(job_id)

    @library_writer
    def activate(self, generation: str, expected_version: int, key: str) -> dict:
        _, entries = self.store.entries(generation)
        if not entries and not (self.store.directory(generation) / "package.json").is_file():
            raise ValueError("空版本不能启用")
        package_file = self.store.directory(generation) / "package.json"
        if package_file.is_file():
            package = json.loads(package_file.read_text(encoding="utf-8"))
            from app.ndt.kb.packages import Packages
            # Erasure removes the signed archive; the retained snapshot is still
            # integrity checked above and keeps its original permission limits.
            if not package.get("erased_documents"):
                Packages(self).verify(Packages(self).record(package["package_id"]))

            def switch(db):
                previously = db.execute("SELECT 1 FROM operations WHERE json_extract(response,'$.active')=?", (generation,)).fetchone()
                if not previously and package["base_revision"] != expected_version:
                    raise GenerationConflict("安装后公共库已变化，请重新查看冲突并构建候选")
                for doc_id in package["deleted"]:
                    old = db.execute("SELECT policy FROM policies WHERE resource_id=?", (doc_id,)).fetchone()
                    policy = json.loads(old[0]) if old else {}
                    policy["deleted"] = True
                    db.execute("INSERT OR REPLACE INTO policies VALUES (?,?)", (doc_id, canonical_json(policy)))
                for doc_id, restriction in package.get("restrictions", {}).items():
                    old = db.execute("SELECT policy FROM policies WHERE resource_id=?", (doc_id,)).fetchone()
                    policy = json.loads(old[0]) if old else {}
                    permissions = {**restriction["permissions"], **policy.get("permissions", {})}
                    for field, value in restriction["permissions"].items():
                        if isinstance(value, bool):
                            permissions[field] = bool(permissions.get(field, False)) and value
                    permissions["snippet_chars"] = min(permissions.get("snippet_chars", 2000), restriction["permissions"].get("snippet_chars", 2000))
                    policy["permissions"] = permissions
                    if restriction.get("status", {}).get("status") in {"superseded", "withdrawn"} and policy.get("status", {}).get("status") != "withdrawn":
                        policy["status"] = restriction["status"]
                    db.execute("INSERT OR REPLACE INTO policies VALUES (?,?)", (doc_id, canonical_json(policy)))
                db.execute("UPDATE state SET active=? WHERE singleton=1", (generation,))
                return {"active": generation}
            result = self.store.mutate(key, {"operation": "activate", "generation": generation, "expected_version": expected_version}, switch)
        else:
            result = self.store.activate(generation, expected_version=expected_version, key=key)
        self.event("activate", result)
        return result

    def delete_document(self, document_id, expected_version, key):
        from app.ndt.kb.deletion import delete_document
        return delete_document(self, document_id, expected_version, key)

    def edit_document(self, doc_id, body, key):
        if not any(doc["document_id"] == doc_id for gen in self.store.list() if gen["status"] == "ready" for doc in self.documents(gen["id"])):
            raise KeyError(doc_id)
        payload = body.model_dump(mode="json") | {"operation": "document_metadata", "document_id": doc_id}

        def change(db):
            db.execute("INSERT OR REPLACE INTO library_documents VALUES (?,?)", (doc_id, canonical_json({"title": body.title, "folder": body.folder, "tags": body.tags})))
            db.execute("INSERT INTO library_events(actor,action,payload,created_at) VALUES (?,?,?,?)", (self.owner, "document_metadata", canonical_json(payload), now_iso()))
            return {"document_id": doc_id}
        return self.store.mutate(key, payload, change)

    def policy(self, doc_id, body, key, *, corpus=False, corpus_digest=None):
        if corpus:
            from app.ndt.kb.corpus_store import CorpusLibrary

            if self.scope != "public":
                raise KeyError(doc_id)
            return CorpusLibrary(self.owner).policy(doc_id, body, key, corpus_digest=corpus_digest)

        payload = body.model_dump(mode="json") | {"operation": "policy", "document_id": doc_id}
        if not any(doc["document_id"] == doc_id for gen in self.store.list() if gen["status"] == "ready" for doc in self.documents(gen["id"])):
            raise KeyError(doc_id)

        def change(db):
            previous = db.execute("SELECT policy FROM policies WHERE resource_id=?", (doc_id,)).fetchone()
            value = json.loads(previous[0]) if previous else {}
            value.update(permissions=body.permissions.model_dump(), deleted=body.deleted)
            if body.status:
                value["status"] = body.status.model_dump(mode="json")
            db.execute("INSERT OR REPLACE INTO policies VALUES (?,?)", (doc_id, canonical_json(value)))
            db.execute("INSERT INTO library_events(actor,action,payload,created_at) VALUES (?,?,?,?)", (self.owner, "policy", canonical_json({"document_id": doc_id, **value}), now_iso()))
            return {"document_id": doc_id, "deleted": body.deleted}
        return self.store.mutate(key, payload, change)

    def _allowed(self, doc: dict, purpose: str) -> bool:
        policy = self.store.policy(doc["document_id"]) or {}
        return self._policy_allows(doc, purpose, policy)

    @staticmethod
    def _policy_allows(doc, purpose, policy):
        permissions = policy.get("permissions", doc["permissions"])
        return not policy.get("deleted") and permissions.get("store_full_text", False) and permissions.get(purpose, False)

    def _allowed_ids(self, entries, purpose):
        # Reuse a connection, never policy values or a read transaction. Each
        # SELECT sees current committed policy; final evidence is rechecked too.
        allowed = set()
        with self.store.connect(readonly=True) as db:
            for entry in entries:
                doc = entry.metadata["library"]
                row = db.execute("SELECT policy FROM policies WHERE resource_id=?", (doc["document_id"],)).fetchone()
                if self._policy_allows(doc, purpose, json.loads(row[0]) if row else {}):
                    allowed.add(entry.index_id)
        return allowed

    def _reference(self, generation, entry):
        doc, block = entry.metadata["library"], entry.metadata["block"]
        return LibraryReference(scope=self.scope, owner=self.owner if self.scope == "private" else "", generation=generation,
            document_id=doc["document_id"], revision=doc["revision"], anchor=block["anchor"], source_sha256=doc["source_sha256"], content_sha256=block["content_sha256"])

    def grant(self, reference: LibraryReference | EvidenceRef | MaterialReference):
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO library_grants VALUES (?,?)", (self.owner, digest(canonical_json(reference.model_dump()))))

    def check_grant(self, reference):
        with self.db() as db:
            self._check_reference_grant(reference, db=db, require_grant=True)

    def grant_continuations(self, evidence):
        for key in ("previous_reference", "next_reference"):
            if reference := evidence.get("pagination", {}).get(key):
                self.grant(LibraryReference.model_validate(reference))

    def read(self, reference: LibraryReference, *, purpose="display", require_grant=True,
             source_type: Literal["general", "standard"] | None = None) -> dict:
        return self.read_many([reference], purpose=purpose, require_grant=require_grant, source_type=source_type)[0]

    @library_reader
    def read_many(self, references: list[LibraryReference], *, purpose="display", require_grant=True,
                  source_type: Literal["general", "standard"] | None = None) -> list[dict]:
        """Verify each immutable generation once per batch, with live per-reference ACLs."""
        from app.ndt.kb.corpus_retrieval import is_corpus_reference, read_corpus_batch
        from app.ndt.kb.corpus_store import CorpusLibrary

        snapshots = {}
        results = [None] * len(references)
        corpus = []
        # SELECTs do not begin a transaction: reuse the connection, not permissions.
        with self.db() as db:
            for index, reference in enumerate(references):
                self._check_reference_grant(reference, db=db, require_grant=require_grant)
                if is_corpus_reference(reference):
                    if self.scope != "public":
                        raise PermissionError("迁入标准属于公共标准库")
                    if reference.continuation is not None:
                        raise PermissionError("迁入标准使用专用片段引用")
                    if source_type == "general":
                        raise StandardReferenceRequiresDedicatedTool(self.scope)
                    corpus.append((index, reference))
                    continue
                if reference.generation not in snapshots:
                    snapshots[reference.generation] = self.store.entries(reference.generation)[1]
                entries = snapshots[reference.generation]
                source_reference = reference.model_copy(update={"context_start": None, "context_end": None, "continuation": None})
                entry = next((entry for entry in entries if entry.entry_type == "section" and self._reference(reference.generation, entry) == source_reference), None)
                if entry is None:
                    raise KeyError("证据引用不匹配")
                is_standard = entry.metadata["library"]["document_type"] == "standard"
                if source_type == "general" and is_standard:
                    raise StandardReferenceRequiresDedicatedTool(self.scope)
                block = entry.metadata["block"]
                if source_type == "standard" and (not is_standard or block.get("wiki") or block.get("edited")):
                    raise PermissionError("此引用不是标准规程正文")
                if require_grant and not block.get("enabled", True):
                    raise PermissionError("此分块已停用")
                results[index] = self._read_entry(reference, entry, purpose=purpose, policy_db=db,
                                                  snapshot_entries=entries, grant_navigation=require_grant, paginate=require_grant)
            if corpus:
                values = read_corpus_batch(self.root, [ref for _, ref in corpus],
                                           lambda doc, digest: CorpusLibrary.corpus_access(doc, purpose, db=db, digest=digest))
                for (index, _), value in zip(corpus, values, strict=True):
                    results[index] = value
        if require_grant:
            for result in results:
                self.grant_continuations(result)
        return results

    def _check_reference_grant(self, reference, *, db, require_grant):
        owner = self.owner if self.scope == "private" else ""
        if reference.scope != self.scope or getattr(reference, "owner", owner) != owner:
            raise PermissionError("证据不属于当前范围")
        if require_grant:
            grant = db.execute("SELECT 1 FROM library_grants WHERE owner=? AND reference_hash=?", (self.owner, digest(canonical_json(reference.model_dump())))).fetchone()
            if not grant:
                raise UnretrievedReference()

    def _read_entry(self, reference: LibraryReference, entry: KnowledgeIndexEntry, *, purpose="display", policy_db=None,
                    snapshot_entries=None, grant_navigation=False, paginate=False) -> dict:
        """Read an entry from this request's verified snapshot; recheck live permissions."""
        doc = entry.metadata["library"]
        def current_policy():
            if policy_db is None:
                return self.store.policy(doc["document_id"]) or {}
            row = policy_db.execute("SELECT policy FROM policies WHERE resource_id=?", (doc["document_id"],)).fetchone()
            return json.loads(row[0]) if row else {}
        if not self._policy_allows(doc, purpose, current_policy()):
            raise PermissionError("当前资料许可不允许此用途")
        text = (self.store.directory(reference.generation) / entry.file_path).read_text(encoding="utf-8")
        if digest(text) != reference.content_sha256:
            raise ValueError("Evidence content integrity check failed")
        full_length = len(text)
        if reference.context_start is not None:
            if reference.context_end > full_length:
                raise ValueError("证据片段超出原文范围")
            text = text[reference.context_start:reference.context_end]
        policy = current_policy()
        if not self._policy_allows(doc, purpose, policy):
            raise PermissionError("当前资料许可不允许此用途")
        limited = purpose in {"snippets", "external_model"}
        can_continue = (limited and doc["document_type"] != "standard" and not entry.metadata["block"].get("wiki")
                        and self._policy_allows(doc, "display", policy))
        limit = policy.get("permissions", doc["permissions"]).get("snippet_chars", 2000)
        if reference.continuation and (reference.continuation != purpose or not can_continue or len(text) > limit):
            raise PermissionError("当前资料许可不允许读取此续读片段，请重新读取原引用")
        if limited:
            text = text[:limit]
        standard = {**(doc.get("standard") or {}), **policy.get("status", {})}
        status = {key: standard.get(key) for key in ("status", "status_source", "status_checked_on")}
        metadata = {**doc, **standard, "method": doc["method"], "standard": standard or None,
                    "number": entry.metadata["block"]["title"]}
        if purpose == "external_model":
            # Build bookkeeping is repeated on every hit; it carries no source evidence.
            metadata = {key: value for key, value in metadata.items() if key not in {
                "block_hashes", "parameters_hash", "graph_signature", "semantic_signature",
                "reused_blocks", "visual_metrics", "recommendation", "graph_prompt",
                "wiki_signature", "wiki_prompt_signature",
                "dependencies", "parameters", "parse_revision", "parser", "method_version", "change"}}
        edited = entry.metadata["block"].get("edited", False)
        warnings = [] if not standard or standard["status"] == "current" else ["standard_not_verified_current"]
        if edited:
            warnings.append("manually_edited_chunk")
        evidence = {"reference": reference.model_dump(), "content": text, "metadata": metadata, "location": entry.metadata["block"],
                "current_status": status, "warnings": warnings,
                "kind": "curated_knowledge" if edited else "source_evidence", "scope": self.scope}
        if reference.context_start is not None:
            evidence.update(context_start=reference.context_start, context_truncated=len(text) < full_length)
        if paginate and can_continue and len(text) < full_length:
            start = reference.context_start or 0
            end = start + len(text)
            def window(first, last):
                return reference.model_copy(update={"context_start": first, "context_end": last, "continuation": purpose}).model_dump()
            evidence["pagination"] = {"total_chars": full_length, "start": start, "end": end, "truncated": True,
                                      "previous_reference": window(max(0, start - limit), start) if start else None,
                                      "next_reference": window(end, min(full_length, end + limit)) if end < full_length else None}
        if entry.metadata["block"].get("wiki"):
            from app.ndt.kb.wiki import navigation
            evidence.update(kind="llm_wiki_summary", warnings=[*warnings, "model_authored_verify_original_sources"],
                wiki=navigation(self, reference, entry, snapshot_entries if snapshot_entries is not None else self.store.entries(reference.generation)[1],
                                purpose, grant=grant_navigation, visible_text=text))
        return _excerpt_evidence(evidence) if purpose in {"snippets", "external_model"} else evidence

    @library_reader
    def search(self, request: LibrarySearch, *, generation=None, purpose="snippets", testing=False,
               exclude_standards=False, standard_method=None, standard_sources_only=False) -> dict:
        from app.ndt.kb.retrieval import normalize_number, normalize_standard_edition, normalize_test_method, standard_number_aliases
        if generation is not None and not testing:
            raise PermissionError("运行时不能选择候选版本")
        started = time.monotonic()
        generation, entries = self.store.entries(generation)
        request = LibrarySearch.model_validate({**self.retrieval_settings(generation).model_dump(), **request.model_dump(exclude_unset=True)})
        def numbers(standard):
            return standard_number_aliases(standard["standard_number"], standard["edition"])

        exact_number = request.standard_number or next((request.query
            for entry in entries if not exclude_standards and entry.metadata["library"].get("standard")
            and normalize_number(request.query) in numbers(entry.metadata["library"]["standard"])), None)
        eligible = {}
        clause_spans = {}
        parents = {(entry.metadata["library"]["document_id"], entry.source_anchor): entry for entry in entries
                   if entry.entry_type == "section" and entry.metadata["block"].get("chunk_role") == "parent"}
        permitted_ids = self._allowed_ids((e for e in entries if e.entry_type == "section"), purpose)
        for entry in entries:
            if entry.entry_type != "section":
                continue
            if not entry.metadata["block"].get("enabled", True):
                continue
            if request.strategy == "wiki" and not entry.metadata["block"].get("wiki"):
                continue
            if entry.metadata["block"].get("chunk_role") == "parent":
                continue
            doc = entry.metadata["library"]
            if exclude_standards and doc["document_type"] == "standard":
                continue
            if entry.index_id not in permitted_ids or request.document_type and doc["document_type"] != request.document_type:
                continue
            if request.document_ids and doc["document_id"] not in request.document_ids:
                continue
            standard = doc.get("standard")
            if request.edition:
                normalize_edition = normalize_standard_edition if standard else normalize_number
                if normalize_edition(doc["edition"]) != normalize_edition(request.edition):
                    continue
            if standard:
                if standard_sources_only and any(entry.metadata["block"].get(key) for key in ("wiki", "edited")):
                    continue
                if standard_method and normalize_test_method(standard["method"]) != normalize_test_method(standard_method):
                    continue
                standard = {**standard, **(self.store.policy(doc["document_id"]) or {}).get("status", {})}
            if exact_number and (not standard or normalize_number(exact_number) not in numbers(standard)):
                continue
            if standard:
                if standard["status"] not in request.statuses:
                    continue
                if request.clause_number:
                    block = entry.metadata["block"]
                    if doc["method"] == "graph" and block.get("chunk_role") == "source":
                        from app.ndt.kb.graph import clause_span
                        text = (self.store.directory(generation) / entry.file_path).read_text(encoding="utf-8")
                        span = clause_span(text, request.clause_number)
                        if span is None:
                            continue
                        clause_spans[entry.index_id] = span
                    else:
                        from app.ndt.kb.chunking import heading
                        parsed = heading(block["title"])
                        number = block.get("clause_number") or (parsed[2] if parsed else None) or block["title"].split(maxsplit=1)[0]
                        if normalize_number(number) != normalize_number(request.clause_number):
                            continue
                if request.valid_on and (not standard.get("effective_on") or standard["effective_on"] > request.valid_on or standard.get("valid_until") and standard["valid_until"] < request.valid_on):
                    continue
            eligible[entry.index_id] = entry
        results = []
        snapshot_and_filter_ms = round((time.monotonic() - started) * 1000, 2)
        keyword_ms = 0
        evidence_started = time.monotonic()
        warnings, usage, routes, paths = [], {}, {}, {}
        if eligible:
            keyword_started = time.monotonic()
            query = KnowledgeIndexSearchRequest(query=request.query, limit=request.candidate_limit, search_mode="keyword")
            candidates = search_sqlite_knowledge_index_candidates(query, root=self.store.directory(generation), allowed_index_ids=set(eligible), readonly=True)
            if candidates is None:
                raise ValueError("候选版本的关键词索引不可用")
            if exact_number:
                # Exact document/clause filters must not depend on words in the body.
                from deerflow.knowledge.sqlite_index import KnowledgeIndexCandidate
                candidates = [KnowledgeIndexCandidate(entry=entry) for entry in eligible.values()]
            from app.ndt.kb.enhancements import rank
            keyword_ms = round((time.monotonic() - keyword_started) * 1000, 2)
            ranked, routes, paths, warnings, usage = rank(self, self.store.directory(generation), eligible, candidates, request, bool(exact_number))
            evidence_started = time.monotonic()
            returned = set()
            for index_id in ranked:
                entry = eligible[index_id]
                matched = None
                if entry.metadata["block"].get("chunk_role") == "child":
                    matched = entry
                    entry = parents.get((entry.metadata["library"]["document_id"], entry.metadata["block"]["parent_anchor"]))
                    if entry is None or entry.metadata["library"]["revision"] != matched.metadata["library"]["revision"] or not entry.metadata["block"].get("enabled", True):
                        continue
                if entry.index_id in returned:
                    continue
                returned.add(entry.index_id)
                reference = self._reference(generation, entry)
                evidence = self._read_entry(reference, entry, purpose=purpose, snapshot_entries=entries, grant_navigation=not testing)
                if standard_sources_only and evidence["kind"] != "source_evidence":
                    continue
                doc = evidence["metadata"]
                permissions = (self.store.policy(doc["document_id"]) or {}).get("permissions", doc["permissions"])
                evidence["content"] = evidence["content"][:permissions.get("snippet_chars", 2000)]
                evidence.update(title=doc["title"], edition=doc["edition"], route=routes[index_id], score_kind="ranking_not_probability")
                if entry.metadata["library"]["method"] == "graph" and entry.metadata["block"].get("chunk_role") == "source":
                    from app.ndt.kb.graph import source_context
                    full_text = (self.store.directory(generation) / entry.file_path).read_text(encoding="utf-8")
                    limit = permissions.get("snippet_chars", 2000)
                    start, end = clause_spans.get(index_id, (0, len(full_text)))
                    evidence["content"], offset = source_context(full_text[start:end], request.query, limit)
                    offset += start
                    evidence.update(context_start=offset, context_truncated=len(full_text) > limit)
                    if index_id in clause_spans:
                        evidence["location"] = {**evidence["location"], "clause_number": request.clause_number}
                        evidence["metadata"]["number"] = request.clause_number
                if matched is not None:
                    child_ref = self._reference(generation, matched)
                    if not testing:
                        self.grant(child_ref)
                    full_text = (self.store.directory(generation) / entry.file_path).read_text(encoding="utf-8")
                    limit = permissions.get("snippet_chars", 2000)
                    offset = max(0, min(matched.metadata["block"]["source_start"] - limit // 3, len(full_text) - limit)) if len(full_text) > limit else 0
                    evidence["content"] = full_text[offset:offset + limit]
                    evidence.update(matched_child_reference=child_ref.model_dump(), route=routes[index_id] + "+parent_context",
                                    context_start=offset, context_truncated=len(full_text) > limit)
                if "context_start" in evidence and (evidence["context_start"] or evidence.get("context_truncated")):
                    reference = reference.model_copy(update={"context_start": evidence["context_start"],
                        "context_end": evidence["context_start"] + len(evidence["content"])})
                    evidence["reference"] = reference.model_dump()
                if not testing:
                    self.grant(reference)
                def path_reference(edge, side):
                    value = self._reference(generation, eligible[edge[side]])
                    if edge["kind"] == "entity_relation":
                        value = value.model_copy(update={key: edge[key] for key in ("context_start", "context_end")})
                    return value.model_dump()

                evidence["citation_path"] = [{**edge, "source": path_reference(edge, "source"),
                    "target": path_reference(edge, "target")} for edge in paths.get(index_id, [])]
                if not testing:
                    for edge in evidence["citation_path"]:
                        self.grant(LibraryReference.model_validate(edge["source"]))
                        self.grant(LibraryReference.model_validate(edge["target"]))
                evidence["evaluation_anchor"] = doc["document_id"] + ":" + doc["source_sha256"] + ":" + reference.anchor
                if doc["contract"]:
                    evidence["template"] = {**doc["contract"], "template_id": doc["document_id"], "revision": doc["revision"], "source_sha256": doc["source_sha256"]}
                if purpose in {"snippets", "external_model"}:
                    # Restore original metadata before projecting the final, possibly
                    # query-centered excerpt; never accumulate metadata from two windows.
                    evidence["location"] = {**entry.metadata["block"], **({"clause_number": request.clause_number} if index_id in clause_spans else {})}
                    evidence["metadata"]["contract"] = entry.metadata["library"].get("contract")
                    evidence = _excerpt_evidence(evidence)
                results.append(evidence)
                if len(results) >= request.limit:
                    break
        usage.update(snapshot_and_filter_ms=snapshot_and_filter_ms, keyword_ms=keyword_ms,
                     evidence_ms=round((time.monotonic() - evidence_started) * 1000, 2))
        elapsed_ms = round((time.monotonic() - started) * 1000)
        logging.getLogger(__name__).info(
            "Knowledge recall timing backend=%s total_ms=%s embedding_ms=%s vector_ms=%s filter_ms=%s keyword_ms=%s evidence_ms=%s cache_hit=%s init_ms=%s api_ms=%s transport=%s connect_ms=%s tls_ms=%s response_wait_ms=%s read_ms=%s http_requests=%s connections=%s shared=%s shared_wait_ms=%s http_version=%s",
            usage.get("vector_backend", "not_used"), elapsed_ms, usage.get("embedding_ms", 0), usage.get("vector_search_ms", 0),
            snapshot_and_filter_ms, keyword_ms, usage["evidence_ms"], int(usage.get("embedding_cache_hit", False)),
            usage.get("embedding_init_ms", 0), usage.get("embedding_api_ms", 0), int(usage.get("embedding_transport_observed", False)),
            usage.get("embedding_connect_ms", 0), usage.get("embedding_tls_ms", 0), usage.get("embedding_response_wait_ms", 0),
            usage.get("embedding_read_ms", 0), usage.get("embedding_http_requests", 0), usage.get("embedding_connections", 0),
            int(usage.get("embedding_shared", False)), usage.get("embedding_wait_ms", 0), usage.get("embedding_http_version", 0))
        return {"results": results, "count": len(results), "generation": generation, "scope": self.scope,
                "status": "ok" if results else "insufficient_evidence", "strategy": request.strategy, "limit": request.limit,
                "warnings": warnings, "usage": usage,
                "elapsed_ms": elapsed_ms, "cost": None,
                "model_calls": usage.get("embedding_calls", 0) + usage.get("rerank_calls", 0)}

    def save_tests(self, body: TestSet) -> dict:
        test_id = digest(canonical_json(body.model_dump()))[:32]
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO library_tests VALUES (?,?)", (test_id, body.model_dump_json()))
        return {"id": test_id}

    @library_writer
    def evaluate(self, test_id: str, generation: str | None = None) -> dict:
        with self.db() as db:
            row = db.execute("SELECT payload FROM library_tests WHERE id=?", (test_id,)).fetchone()
        if row is None:
            raise KeyError(test_id)
        test = TestSet.model_validate_json(row[0])
        report = self.evaluate_cases(test, generation)
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO library_evaluations VALUES (?,?,?)", (test_id, report["generation"], canonical_json(report)))
        return report

    @library_reader
    def evaluate_cases(self, test: TestSet, generation: str | None = None) -> dict:
        """Evaluate an explicit question set without saving tests, grants or results."""
        import math
        generation = generation or self.store.state()["active"]
        policy_revision = self.store.state()["revision"]
        results, recalls, no_evidence, reciprocal, ndcg = [], [], [], [], []
        correct, judged, locations = 0, 0, []
        for case in test.cases:
            result = self.search(case.search, generation=generation, testing=True)
            found = {item["reference"]["document_id"] + ":" + item["reference"]["revision"] + ":" + item["reference"]["anchor"] for item in result["results"]}
            found.update(item["evaluation_anchor"] for item in result["results"])
            recall = None if case.expected is None else len(found.intersection(case.expected)) / len(set(case.expected)) if case.expected else float(not found)
            if case.expected is not None and (case.exhaustive or case.expected == []):
                judged += len(result["results"])
                correct += sum(item["evaluation_anchor"] in case.expected or
                    item["reference"]["document_id"] + ":" + item["reference"]["revision"] + ":" + item["reference"]["anchor"] in case.expected for item in result["results"])
            for check in case.locations:
                if check.page is not None or check.quote is not None:
                    locations.append(any((item["evaluation_anchor"] == check.anchor or
                        item["reference"]["document_id"] + ":" + item["reference"]["revision"] + ":" + item["reference"]["anchor"] == check.anchor)
                        and (check.page is None or item["location"].get("page") == check.page)
                        and (check.quote is None or check.quote in item["content"]) for item in result["results"]))
            if case.expected == []:
                no_evidence.append(float(not found))
            elif recall is not None:
                recalls.append(recall)
                relevance = [float(item["evaluation_anchor"] in case.expected or
                    item["reference"]["document_id"] + ":" + item["reference"]["revision"] + ":" + item["reference"]["anchor"] in case.expected) for item in result["results"]]
                reciprocal.append(next((1 / (i + 1) for i, relevant in enumerate(relevance) if relevant), 0))
                ideal = sum(1 / math.log2(i + 2) for i in range(min(len(set(case.expected)), result["limit"])))
                ndcg.append(sum(value / math.log2(i + 2) for i, value in enumerate(relevance)) / ideal if ideal else 0)
            results.append({"query": case.search.query, "result": result, "recall": recall})
        if self.store.state()["revision"] != policy_revision:
            raise GenerationConflict("评测期间许可或版本状态已变化，请重新运行题集")
        report = {"generation": generation, "policy_revision": policy_revision, "results": results, "labelled": len(recalls) + len(no_evidence), "unlabelled": len(results) - len(recalls) - len(no_evidence),
                "recall_at_k": sum(recalls) / len(recalls) if recalls and len(recalls) + len(no_evidence) == len(results) else None,
                "no_evidence_pass_rate": sum(no_evidence) / len(no_evidence) if no_evidence else None,
                "mrr_labelled": sum(reciprocal) / len(reciprocal) if reciprocal else None,
                "ndcg_labelled": sum(ndcg) / len(ndcg) if ndcg else None,
                "precision_at_k_exhaustive": correct / judged if judged else None,
                "wrong_evidence_rate_exhaustive": (judged - correct) / judged if judged else None,
                "judged_results": judged, "location_checks": len(locations),
                "location_pass_rate": sum(locations) / len(locations) if locations else None,
                "p95_ms": sorted(item["result"]["elapsed_ms"] for item in results)[math.ceil(len(results) * .95) - 1] if len(results) >= 20 else None,
                "cost": None}
        return report

    def migration_preview(self) -> dict:
        from app.ndt.kb.service import StandardsService
        from deerflow.knowledge.storage import _knowledge_root_path
        root = _knowledge_root_path(user_id=self.owner if self.scope == "private" else None)
        items = []
        index = root / "index.json"
        if index.is_file():
            raw = json.loads(index.read_text(encoding="utf-8"))
            for entry in raw.get("indexes", []):
                path = entry.get("source_file_path") or entry.get("file_path")
                if path and path not in {item["legacy_path"] for item in items}:
                    items.append({"legacy_path": path, "title": entry.get("title", path), "status": "requires_permission_confirmation"})
        standards = StandardsService(owner=self.owner, scope=self.scope).catalog()
        return {"files": items, "standards": standards, "changes_live_data": False}

    def migrate_file(self, legacy_path: str, authorization_source: str) -> dict:
        from deerflow.knowledge.storage import _knowledge_root_path
        root = _knowledge_root_path(user_id=self.owner if self.scope == "private" else None).resolve()
        path = (root / legacy_path).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise PermissionError("迁移文件不属于当前资料库")
        if path.stat().st_size > 25 * 1024 * 1024:
            raise ValueError("迁移文件超过25MB，请先拆分资料")
        result = self.upload(path.name, path.read_bytes(), authorization_source)
        self.event("migration_copy", {"legacy_path": legacy_path, "upload_id": result["upload_id"], "source_sha256": result["source_sha256"]})
        return result
