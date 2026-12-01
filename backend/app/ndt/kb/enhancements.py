"""Bounded, provenance-preserving retrieval over a scoped immutable snapshot."""
from __future__ import annotations

import json
import heapq
import math
import os
import re
import sqlite3
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import closing
from functools import lru_cache
from threading import Lock

from app.ndt.json_utils import canonical_json
from app.ndt.kb.recipes import digest
from deerflow.config import get_app_config
from deerflow.knowledge import embeddings


_query_vectors = OrderedDict()
_query_vectors_lock = Lock()
_query_inflight = {}
_QUERY_CACHE_LIMIT = 256
_QUERY_CACHE_TTL = 300


def _query_vector(library, directory, query, metrics):
    """Cache successful query vectors only; callers still enforce current policy.

    ponytail: process-local, bounded five-minute reuse. Only identical in-flight
    requests in the same cache scope share work; no retry or evidence caching.
    """
    config = embeddings._embedding_config()
    key = digest(canonical_json([str(library.root), library.owner, library.scope, directory.name,
                                 config.use, config.provider_kwargs(), query]))
    enabled = os.environ.get("NDT_QUERY_EMBEDDING_CACHE", "1") != "0"
    now = time.monotonic()
    future, leader = None, False
    if enabled:
        with _query_vectors_lock:
            for expired in [k for k, (deadline, _) in _query_vectors.items() if deadline <= now]:
                del _query_vectors[expired]
            cached = _query_vectors.get(key)
            if cached:
                _query_vectors.move_to_end(key)
                metrics["embedding_cache_hit"] = True
                return list(cached[1])
            future = _query_inflight.get(key)
            if future is None and len(_query_inflight) < _QUERY_CACHE_LIMIT:
                future = _query_inflight[key] = Future()
                leader = True
    if future is not None and not leader:
        metrics["embedding_shared"] = True
        started = time.perf_counter()
        try:
            return list(future.result())
        finally:
            metrics["embedding_wait_ms"] = round((time.perf_counter() - started) * 1000, 2)
    try:
        value = _generate_query_vector(config, query, metrics)
        if enabled:
            with _query_vectors_lock:
                _query_vectors[key] = (time.monotonic() + _QUERY_CACHE_TTL, tuple(value))
                _query_vectors.move_to_end(key)
                while len(_query_vectors) > _QUERY_CACHE_LIMIT:
                    _query_vectors.popitem(last=False)
        if leader:
            future.set_result(tuple(value))
        return value
    except BaseException as exc:
        if leader:
            future.set_exception(exc)
        raise
    finally:
        if leader:
            with _query_vectors_lock:
                _query_inflight.pop(key, None)


def _generate_query_vector(config, query, metrics):
    started = time.perf_counter()
    try:
        provider = embeddings._provider()
    finally:
        metrics["embedding_init_ms"] = round((time.perf_counter() - started) * 1000, 2)
    metrics["embedding_calls"] += 1
    started = time.perf_counter()
    try:
        with embeddings.transport_timing(metrics):
            value = vector(provider.embed_query(query), config.dimensions)
    finally:
        metrics["embedding_api_ms"] = round((time.perf_counter() - started) * 1000, 2)
        measured = sum(metrics.get(field, 0) for field in (
            "embedding_connect_ms", "embedding_tls_ms", "embedding_send_ms", "embedding_response_wait_ms", "embedding_read_ms"))
        metrics["embedding_other_ms"] = round(max(0, metrics["embedding_api_ms"] - measured), 2)
    return value


def capabilities():
    import importlib.util
    from pathlib import Path
    from app.ndt.kb.graph_prompts import options
    app = get_app_config()
    config = app.knowledge_retrieval
    from app.ndt.kb.embedding_models import options as embedding_options, registry_path
    pending = registry_path().exists() and embedding_options()["pending"] is not None
    return {"embedding": config.embedding.enabled or pending, "embedding_execution": config.embedding.execution,
            "rerank": bool(config.reranker_path and Path(config.reranker_path).is_dir() and importlib.util.find_spec("sentence_transformers")),
            "graph_models": [model.name for model in getattr(app, "models", [])], "graph_prompts": options(), "cost": None}


def index_text(entry, directory):
    return entry.title + "\n" + (entry.summary or "") + "\n" + (directory / entry.file_path).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _reranker(path):
    from sentence_transformers import CrossEncoder
    return CrossEncoder(path, local_files_only=True)


def vector(value, dimension=None):
    value = [float(x) for x in value]
    if not value or any(not math.isfinite(x) for x in value) or not any(value):
        raise ValueError("向量包含无效数值或零向量")
    if dimension and len(value) != dimension:
        raise ValueError("向量维度不匹配")
    norm = math.sqrt(sum(x * x for x in value))
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("无效向量范数")
    return [x / norm for x in value]


def build_auxiliary(library, directory, entries, progress=None, *, allow_graph_model=False):
    from app.ndt.kb.embedding_models import config_for_entries
    with embeddings.using_config(config_for_entries(entries, strict=True)):
        return _build_auxiliary(library, directory, entries, progress, allow_graph_model=allow_graph_model)


def _build_auxiliary(library, directory, entries, progress=None, *, allow_graph_model=False):
    """Separate real vectors from the legacy feature-hash index; no silent fallback."""
    config = embeddings._embedding_config()
    signature = embeddings.configured_embedding_signature()
    sections = [e for e in entries if e.entry_type == "section" and e.metadata["block"].get("enabled", True)
                and e.metadata["block"].get("chunk_role") != "parent"]
    receipt = {"embedding_calls": 0, "embedding_input_chars": 0, "embedding_tokens": None,
               "embedding_reused": 0, "rerank_pairs": 0, "cost": None}
    with closing(sqlite3.connect(directory / "retrieval.sqlite3")) as db:
        db.executescript("""
            CREATE TABLE nodes(id TEXT PRIMARY KEY, document_id TEXT, revision TEXT, anchor TEXT);
            CREATE TABLE edges(source TEXT, target TEXT, kind TEXT, quote TEXT, resolution TEXT, target_label TEXT);
            CREATE INDEX edges_source ON edges(source);
            CREATE TABLE vectors(id TEXT PRIMARY KEY, signature TEXT, value TEXT);
        """)
        by_document = {}
        for entry in sections:
            doc, block = entry.metadata["library"], entry.metadata["block"]
            db.execute("INSERT INTO nodes VALUES (?,?,?,?)", (entry.index_id, doc["document_id"], doc["revision"], block["anchor"]))
            by_document.setdefault(doc["document_id"], []).append(entry)
        for document_entries in by_document.values():
            if document_entries[0].metadata["library"]["method"] != "graph":
                continue
            labels = {}
            for entry in document_entries:
                match = re.match(r"^(\d+(?:\.\d+)*)(?:\s|$)", entry.metadata["block"]["title"])
                if match:
                    labels.setdefault(match[1], []).append(entry.index_id)
            for entry in document_entries:
                block = entry.metadata["block"]
                text = (directory / entry.file_path).read_text(encoding="utf-8")
                links = [(block["parent"], "parent", block["title"])] if block.get("parent") else []
                # Only explicit local references; external/unversioned targets stay unresolved.
                links += [(m.group(1), "explicit_reference", m.group(0)) for m in re.finditer(r"(?:见|参照|符合|按)\s*(?:本文件|本标准)?\s*(\d+(?:\.\d+)+)(?![\d.])", text)]
                for label, kind, quote in links:
                    targets = labels.get(label, [])
                    target = targets[0] if len(targets) == 1 else None
                    db.execute("INSERT INTO edges VALUES (?,?,?,?,?,?)", (entry.index_id, target, kind, quote,
                               "resolved" if target else "ambiguous" if targets else "unresolved", label))
                for match in re.finditer(r"(?:见|参照|符合)\s*((?:GB|JGJ|DB)(?:/T)?\s*\d+(?:\.\d+)*(?:-\d{4})?)\s*第\s*(\d+(?:\.\d+)+)\s*条?", text, re.I):
                    number, clause = match.group(1), match.group(2)
                    year = re.search(r"-(\d{4})$", number)
                    targets = []
                    if year:
                        from app.ndt.kb.retrieval import normalize_number
                        for candidate in sections:
                            standard = candidate.metadata["library"].get("standard")
                            if not standard or standard["edition"] != year[1]:
                                continue
                            if normalize_number(standard["standard_number"]) not in {normalize_number(number), normalize_number(number[:year.start()])}:
                                continue
                            if candidate.metadata["block"]["title"].split(maxsplit=1)[0] == clause:
                                targets.append(candidate.index_id)
                    db.execute("INSERT INTO edges VALUES (?,?,?,?,?,?)", (entry.index_id, targets[0] if len(targets) == 1 else None,
                               "explicit_reference", match[0], "resolved" if len(targets) == 1 else "ambiguous" if targets else "unresolved", number + " 第" + clause + "条"))
        from app.ndt.kb.graph import build_triples
        build_triples(library, directory, entries, db, receipt, progress, allow_graph_model)
        pending = []
        for entry in sections:
            doc = entry.metadata["library"]
            if not doc.get("parameters", {}).get("semantic_index"):
                continue
            if (library.store.policy(doc["document_id"]) or {}).get("deleted"):
                continue
            if not config.enabled or signature == embeddings.LOCAL_HASH_SIGNATURE:
                raise ValueError("真实 embedding 未配置，不能构建语义索引")
            if doc.get("semantic_signature") != signature:
                raise ValueError("模型配置已变化；请为受影响文档重新预览构建")
            if config.execution == "external" and not library._allowed(doc, "external_embedding"):
                raise PermissionError("资料未许可外部 embedding")
            text = index_text(entry, directory)
            if len(text) > config.max_input_chars:
                raise ValueError("完整证据超过 embedding 输入上限，请调整构建参数")
            pending.append((entry, text))
        budgets = {}
        for entry, text in pending:
            doc = entry.metadata["library"]
            budgets[doc["document_id"]] = budgets.get(doc["document_id"], 0) + len(text)
            if budgets[doc["document_id"]] > doc["parameters"]["max_embedding_chars"]:
                raise ValueError("embedding 输入预算不足；未发送任何调用")
        with library.db() as cache:
            cache.execute("CREATE TABLE IF NOT EXISTS library_vectors (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            dimension = config.dimensions
            missing, values_by_key = {}, {}
            for entry, text in pending:
                doc = entry.metadata["library"]
                if not library._allowed(doc, "store_full_text") or config.execution == "external" and not library._allowed(doc, "external_embedding"):
                    raise PermissionError("构建期间资料许可已变化")
                key = digest(canonical_json([signature, "ndt-context-1", text]))
                cached = cache.execute("SELECT value FROM library_vectors WHERE key=?", (key,)).fetchone()
                if cached:
                    value = vector(json.loads(cached[0]), dimension)
                    dimension = len(value)
                    values_by_key[key] = value
                    receipt["embedding_reused"] += 1
                else:
                    attempt = cache.execute("SELECT payload FROM library_model_receipts WHERE key=?", (key,)).fetchone()
                    if attempt:
                        raise ValueError("模型调用结果未知，请核验调用回执后处理；不会自动重放")
                    missing.setdefault(key, (entry, text))
            queued = list(missing.items())
            receipt.update(embedding_batches=0, embedding_max_batch_size=0, vector_count=len(pending))
            for start in range(0, len(queued), config.batch_size):
                batch = queued[start:start + config.batch_size]
                batch_id = "embedding-batch:" + digest(canonical_json([key for key, _ in batch]))
                for key, (entry, text) in batch:
                    doc = entry.metadata["library"]
                    if not library._allowed(doc, "store_full_text") or config.execution == "external" and not library._allowed(doc, "external_embedding"):
                        raise PermissionError("构建期间资料许可已变化")
                for key, (_, text) in batch:
                    cache.execute("INSERT INTO library_model_receipts VALUES (?,?)", (key, canonical_json({"state": "started", "batch_id": batch_id, "input_chars": len(text)})))
                cache.commit()
                try:
                    raw = embeddings._provider().embed_documents([text for _, (_, text) in batch])
                    if len(raw) != len(batch):
                        raise ValueError("向量数量不匹配")
                    values = []
                    for item in raw:
                        value = vector(item, dimension)
                        dimension = len(value)
                        values.append(value)
                except Exception as exc:
                    raise ValueError("embedding 批次未完成；已保留未知回执，不自动重放") from exc
                for (key, (_, text)), value in zip(batch, values):
                    values_by_key[key] = value
                    cache.execute("INSERT INTO library_vectors VALUES (?,?)", (key, canonical_json(value)))
                    cache.execute("UPDATE library_model_receipts SET payload=? WHERE key=?", (canonical_json({"state": "complete", "batch_id": batch_id, "input_chars": len(text)}), key))
                cache.commit()
                receipt["embedding_calls"] += 1
                receipt["embedding_batches"] += 1
                receipt["embedding_max_batch_size"] = max(receipt["embedding_max_batch_size"], len(batch))
                receipt["embedding_input_chars"] += sum(len(text) for _, (_, text) in batch)
            for entry, text in pending:
                key = digest(canonical_json([signature, "ndt-context-1", text]))
                db.execute("INSERT INTO vectors VALUES (?,?,?)", (entry.index_id, signature, canonical_json(values_by_key[key])))
        db.commit()
    from app.ndt.kb import vector_store
    if vector_store.backend() == "qdrant":
        try:
            indexed = vector_store.sync(library, directory)
            receipt["vector_index_state"] = "ready" if indexed else "empty"
        except Exception:
            # SQLite is durable; a later query or explicit sync can retry this copy.
            receipt["vector_index_state"] = "unavailable"
    return receipt


def _vector_rows(db, ids, *, signature=None, existence=False):
    """Use the vector primary key before loading values; bounded SQL parameters."""
    ids = sorted(ids)
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        columns = "id" if existence else "id,value"
        sql = f"SELECT {columns} FROM vectors WHERE id IN ({','.join('?' for _ in batch)})"
        args = batch
        if signature is not None:
            sql += " AND signature=?"
            args = [*batch, signature]
        if existence:
            sql += " LIMIT 1"
        yield from db.execute(sql, args)


def rank(library, directory, eligible, candidates, request, exact=False):
    from app.ndt.kb.embedding_models import config_for_entries
    if exact or request.strategy not in {"auto", "hybrid", "semantic"}:
        return _rank(library, directory, eligible, candidates, request, exact)
    try:
        config = config_for_entries(eligible.values())
    except ValueError:
        config = embeddings._embedding_config().model_copy(update={"enabled": False})
    with embeddings.using_config(config):
        return _rank(library, directory, eligible, candidates, request, exact)


def _rank(library, directory, eligible, candidates, request, exact=False):
    ids = [c.entry.index_id for c in candidates]
    routes = {key: "wiki:page" if eligible[key].metadata["block"].get("wiki") else "keyword+structure" for key in ids}
    paths, warnings = {}, []
    embedding_budget_used = 0
    metrics = {"embedding_calls": 0, "embedding_tokens": None, "rerank_calls": 0, "rerank_pairs": 0, "cost": None,
               "eligible_vectors": 0, "vectors_scored": 0, "vector_candidates_kept": 0,
               "embedding_ms": 0, "embedding_init_ms": 0, "embedding_api_ms": 0,
               "embedding_cache_hit": False, "embedding_shared": False, "embedding_wait_ms": 0,
               "vector_search_ms": 0, "vector_backend": "not_used"}
    auxiliary = directory / "retrieval.sqlite3"
    if not auxiliary.is_file():
        if request.strategy == "semantic" and not exact:
            return [], {}, paths, ["此版本没有语义索引，请重新构建"], metrics
        return ids, routes, paths, ["此版本仅有关键词索引"], metrics
    with closing(sqlite3.connect(auxiliary)) as db:
        db.row_factory = sqlite3.Row
        if request.strategy in {"auto", "graph", "hybrid"} and not exact:
            from app.ndt.kb.graph import graph_matches
            matches = graph_matches(db, eligible, request.query, request.candidate_limit)
            ids = list(dict.fromkeys([*matches, *ids]))[:request.candidate_limit]
            routes.update({key: "graph:triple" for key in matches})
        if request.strategy in {"auto", "hybrid", "semantic"} and not exact:
            semantic_only = request.strategy == "semantic"
            if semantic_only:
                ids, routes = [], {}
            had_vectors = next(_vector_rows(db, eligible, existence=True), None) is not None
            config = embeddings._embedding_config()
            signature = embeddings.configured_embedding_signature()
            permitted = set(eligible) if config.execution == "local" else library._allowed_ids(eligible.values(), "external_embedding")
            available = next(_vector_rows(db, permitted, signature=signature, existence=True), None) is not None
            if available and config.enabled and request.max_model_calls:
                embedding_budget_used = 1
                try:
                    embedding_started = time.perf_counter()
                    try:
                        q = _query_vector(library, directory, request.query, metrics)
                    finally:
                        metrics["embedding_ms"] = round((time.perf_counter() - embedding_started) * 1000, 2)
                    def scores_for_allowed():
                        for row in _vector_rows(db, permitted, signature=signature):
                            metrics["eligible_vectors"] += 1
                            value = vector(json.loads(row["value"]), len(q))
                            metrics["vectors_scored"] += 1
                            yield row["id"], sum(a * b for a, b in zip(q, value))
                    vector_started = time.perf_counter()
                    from app.ndt.kb import vector_store
                    best = None
                    if vector_store.backend() == "qdrant":
                        try:
                            best = vector_store.search(library, directory, q, permitted, signature, request.candidate_limit)
                            metrics.update(vector_backend="qdrant", eligible_vectors=None, vectors_scored=None)
                        except Exception:
                            warnings.append("Qdrant 不可用，已回退本地向量检索")
                    if best is None:
                        best = heapq.nlargest(request.candidate_limit, scores_for_allowed(), key=lambda pair: pair[1])
                        metrics["vector_backend"] = "sqlite"
                    metrics["vector_search_ms"] = round((time.perf_counter() - vector_started) * 1000, 2)
                    metrics["vector_candidates_kept"] = len(best)
                    semantic = [key for key, score in best if score > 0 and score >= request.similarity_threshold]
                    scores = {}
                    for ranking in (ids, semantic):
                        for position, key in enumerate(ranking):
                            scores[key] = scores.get(key, 0) + 1 / (60 + position + 1)
                    ids = semantic if semantic_only else sorted(scores, key=lambda key: (-scores[key], key))
                    routes.update({key: "keyword+embedding" if key in routes else "embedding" for key in semantic})
                except Exception:
                    warnings.append("语义调用失败，未返回语义结果；用量未知" if semantic_only else "语义调用失败，已降级关键词；用量未知")
            elif had_vectors or request.strategy in {"hybrid", "semantic"}:
                warnings.append("语义索引、当前配置、许可或调用预算不可用" + ("；未返回语义结果" if semantic_only else "；使用关键词"))
        if request.rerank and not exact:
            config = get_app_config().knowledge_retrieval
            # Cache reuse must not enable a previously budget-excluded reranker.
            if not config.reranker_path or embedding_budget_used >= request.max_model_calls:
                warnings.append("重排未配置或调用预算不足")
            else:
                try:
                    keys = ids[:min(20, request.candidate_limit)]
                    pairs = [(request.query, index_text(eligible[key], directory)) for key in keys]
                    if sum(len(a) + len(b) for a, b in pairs) > 100_000:
                        raise ValueError("重排输入超过预算")
                    model = _reranker(config.reranker_path)
                    metrics.update(rerank_calls=int(bool(pairs)), rerank_pairs=len(pairs))
                    scores = [float(x) for x in model.predict(pairs)] if pairs else []
                    if len(scores) != len(keys) or any(not math.isfinite(x) for x in scores):
                        raise ValueError("无效重排分数")
                    ids = sorted(keys, key=lambda key: scores[keys.index(key)], reverse=True) + ids[len(keys):]
                    routes.update({key: routes[key] + "+rerank" for key in keys})
                except Exception:
                    warnings.append("本地重排不可用，保留召回排序")
        if request.strategy in {"auto", "graph", "hybrid"} and request.graph_depth:
            visited = set(ids[:request.limit])
            frontier = ids[:request.limit]
            ordered = list(frontier)
            for _ in range(request.graph_depth):
                following = []
                for source in frontier:
                    for edge in db.execute("SELECT * FROM edges WHERE source=?", (source,)):
                        target = edge["target"]
                        if not target or target not in eligible:
                            warnings.append("引用链未取全，不能据此判断符合性")
                            continue
                        if target not in visited and len(ordered) < request.candidate_limit:
                            visited.add(target)
                            following.append(target)
                            ordered.append(target)
                            paths[target] = paths.get(source, []) + [dict(edge)]
                            routes[target] = "graph:" + edge["kind"]
                        elif target not in visited:
                            warnings.append("引用扩展达到候选上限，链未取全")
                frontier = following
            if any(edge[0] not in visited for source in frontier for edge in db.execute("SELECT target FROM edges WHERE source=?", (source,))):
                warnings.append("引用扩展达到深度上限，链未取全")
            ids = ordered + [key for key in ids if key not in visited]
            # Reserve room for linked evidence, preserving the first direct hit.
            linked = [key for key in ordered if key in paths]
            if linked:
                ids = ids[:1] + linked + [key for key in ids[1:] if key not in linked]
            if len(ordered) > request.limit:
                warnings.append("返回上限未覆盖全部引用链")
        if request.strategy == "graph" and request.graph_depth:
            from app.ndt.kb.graph import entity_paths
            relations, relation_warnings = entity_paths(library, directory, db, eligible, ids, request)
            paths.update(relations)
            for key in relations:
                routes.setdefault(key, "graph:entity_relation")
            ids = list(dict.fromkeys([*ids[:1], *relations, *ids[1:]]))
            warnings.extend(relation_warnings)
    return ids, routes, paths, list(dict.fromkeys(warnings)), metrics
