"""Read-only retrieval from the explicitly selected portable standards corpus."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.corpus_import import CLAUSES, DATABASE_NAME, MANIFEST_NAME, REQUIRES_ACTIVATION, SHA256, _clause_location, _filesystem_path, open_database
from app.ndt.kb.corpus_query import balanced_terms, broad_order, text_support
from app.ndt.kb.retrieval import normalize_standard_edition, standard_number_aliases
from app.ndt.kb.schemas import LibraryReference, StandardsLookup

Authorize = Callable[[dict, str], dict | None]
CORPUS_ENV = "NDT_STANDARDS_CORPUS_SHA256"
CONTEXTUAL_INDEX_ENV = "NDT_STANDARDS_CONTEXTUAL_INDEX_SHA256"
_ANCHOR = re.compile(r"corpus:published:([1-9][0-9]{0,18}):[a-f0-9]{64}")
_METHOD_CODE = re.compile(r"([A-Z]{1,6}\s*\d{3,6}(?:-\d{4})?)(?![\d-])")
_STANDARD_CODE = re.compile(r"(?:[A-Z]{2,}|T/)[A-Z/:]*\d(?:[\d./:-]*\d)?")
_DASHES = str.maketrans("‐‑‒–—−", "------")
_METHOD_QUERY_TERMS = {
    "声波透射": (
        ((r"预埋通道|超声通道", r"下不去|卡住|堵住|不通"), "声测管堵塞 检测数据不全"),
    ),
    "高应变": (
        ((r"(?:曲线|波形|信号)(?:看起来|看上去|显示)?(?:乱成一团|杂乱|混乱|乱跳)",), "测试波形紊乱"),
        ((r"(?:曲线|记录)(?:仍|还)?可用|(?<!不)可用(?:的)?(?:曲线|记录|信号)", r"几次|一次|组数|几组|几条|多少组|多少条"),
         "有效信号数"),
    ),
    "T0553": (
        ((r"刻度上限|表盘上限|最大刻度",), "压力机 全程"),
        ((r"读数允许偏差|读数偏差|读数误差|读数精度",), "测量精度"),
        ((r"刻度上限|表盘上限|最大刻度", r"压坏(?:试件|试块)|(?:试件|试块)压坏"), "试件破坏荷载"),
    ),
    "T0148": (
        ((r"没揉之前|没揉过|原状", r"(?:揉匀|重新揉|揉碎)[^,。!?;]{0,8}(?:成型|制样)"),
         "原状试件 重塑试件 灵敏度"),
    ),
}


def _normalize(value: str) -> str:
    return "".join(unicodedata.normalize("NFKC", value).translate(_DASHES).upper().split())


def _expand_hybrid_query(query: str, method: str | None) -> str:
    if not query or not method:
        return query
    method_key = _normalize(method).split("-", 1)[0].removesuffix("法")
    # Prepend matched terminology so it survives the lexical scorer's bounded term list.
    expansions = [terms for patterns, terms in _METHOD_QUERY_TERMS.get(method_key, ())
                  if terms not in query and all(re.search(pattern, query) for pattern in patterns)]
    return " ".join([*expansions, query])


def _hash_identity(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()


def corpus_document_id(standard_id: str) -> str:
    """Use the upstream edition-qualified number as the live policy identity."""
    return "doc_" + _hash_identity("standards-corpus", standard_id)[:32]


def _generation(digest: str) -> str:
    return "gen_" + _hash_identity("standards-corpus", digest)[:32]


def _signature(path: Path) -> tuple[int, ...]:
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("标准库暂存文件不存在")
    st = path.stat()
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _verify_file(path: Path, digest: str, signature: tuple[int, ...]) -> None:
    with path.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != digest or _signature(path) != signature:
        raise ValueError("标准库暂存文件校验失败")


def _staged_files(root: Path, digest: str) -> tuple[dict, Path, tuple[int, ...]]:
    if not SHA256.fullmatch(digest):
        raise ValueError("配置的标准库摘要无效")
    directory = _filesystem_path(root) / "corpora" / digest
    manifest, database = directory / MANIFEST_NAME, directory / DATABASE_NAME
    if directory.is_symlink() or directory.is_junction() or manifest.is_symlink():
        raise ValueError("标准库暂存目录包含链接")
    receipt = json.loads(manifest.read_text(encoding="utf-8"))
    signature = _signature(database)
    if (not isinstance(receipt, dict) or receipt.get("status") != "staged"
            or receipt.get("schema_version") != 3 or receipt.get("activates") is not False
            or receipt.get(REQUIRES_ACTIVATION, True) is not True
            or receipt.get("database_sha256") != digest or receipt.get("database_bytes") != signature[2]):
        raise ValueError("标准库暂存回执不匹配")
    return receipt, database, signature


@contextmanager
def _staged_database(root: Path, digest: str):
    _, database, signature = _staged_files(root, digest)
    # Verify once per read operation and reject changes to the selected file.
    _verify_file(database, digest, signature)
    with open_database(database) as db:
        yield digest, db
        if _signature(database) != signature:
            raise ValueError("标准库暂存文件在读取期间发生变化")


@contextmanager
def _active_database(root: Path):
    from app.ndt.kb.corpus_versions import select_corpus

    selected = select_corpus(root)
    if selected is None:
        yield None
    else:
        with _staged_database(root, selected["digest"]) as active:
            yield active


@contextmanager
def _reference_database(root: Path, digest: str):
    from app.ndt.kb.corpus_versions import select_corpus

    if select_corpus(root, historical_digest=digest) is None:
        raise PermissionError("标准规程版本从未启用或不可用")
    with _staged_database(root, digest) as active:
        yield active


def _catalog(db: sqlite3.Connection) -> dict[str, dict]:
    documents = {}
    for standard_id, raw in db.execute("""
        SELECT standard_id,record_json FROM records
        WHERE dataset_id='published' AND kind='standard' ORDER BY standard_id
    """):
        item = json.loads(raw)
        edition = item["year"]
        # Preserve the full identifier as well as the number users can combine with an edition filter.
        number = standard_id.removesuffix("-" + edition)
        documents[standard_id] = {
            "document_id": corpus_document_id(standard_id),
            "document_type": "standard",
            "standard_id": standard_id,
            "standard_number": number,
            "edition": edition,
            "title": item["standard_name"],
            "upstream_status": item["version_status"],
            "status": "unknown",
        }
    return documents


def corpus_documents(root: Path, digest: str | None = None) -> list[dict]:
    with (_staged_database(root, digest) if digest is not None else _active_database(root)) as active:
        return [] if active is None else list(_catalog(active[1]).values())


def is_corpus_reference(reference) -> bool:
    return isinstance(reference, LibraryReference) and reference.anchor.startswith("corpus:")


def _reference(digest: str, row: sqlite3.Row, location: dict) -> LibraryReference:
    identity = _hash_identity(location["dataset_id"], location["record_key"], location["variant"])
    return LibraryReference(
        scope="public", owner="", generation=_generation(digest), revision=digest,
        document_id=corpus_document_id(location["standard_id"]), anchor=f"corpus:published:{row['row_id']}:{identity}",
        source_sha256=location["source_sha256"], content_sha256=location["content_sha256"],
    )


def _matches_method(method: str, headings: list[str]) -> bool:
    normalized = _normalize(method)
    if _METHOD_CODE.fullmatch(normalized):
        for heading in headings:
            match = _METHOD_CODE.match(unicodedata.normalize("NFKC", heading).translate(_DASHES).upper())
            if match and normalized in {_normalize(match[1]), _normalize(match[1]).split("-")[0]}:
                return True
        return False
    return any(normalized in _normalize(heading) for heading in headings)


def _status_allowed(access: dict, request: StandardsLookup) -> bool:
    current = access["status"]
    if current["status"] not in request.statuses:
        return False
    if request.valid_on:
        target = str(request.valid_on)
        effective, expiry = current.get("effective_on"), current.get("valid_until")
        return bool(effective and str(effective) <= target and (not expiry or target <= str(expiry)))
    return True


def corpus_access_fingerprint(access: dict) -> str:
    return canonical_json_hash({"status": access["status"], "snippet_chars": access["snippet_chars"]})


def _evidence(reference: LibraryReference, document: dict, location: dict, access: dict) -> dict:
    status = {key: access["status"].get(key) for key in ("status", "status_source", "status_checked_on")}
    status.update({key: access["status"][key] for key in ("effective_on", "valid_until") if access["status"].get(key)})
    warnings = [] if status["status"] == "current" else ["standard_not_verified_current"]
    if not location["original_available"]:
        warnings.append("source_pdf_not_embedded")
    locator = {key: location[key] for key in (
        "heading_path", "chapter_id", "chapter_title", "source_page", "source_page_end", "printed_page_label",
    )}
    locator.update(anchor=reference.anchor, clause_number=location["locator"], page=location["source_page"])
    full_text = location["text"]
    limit = access["snippet_chars"]
    start = reference.context_start or 0
    end = reference.context_end if reference.context_end is not None else min(len(full_text), limit or len(full_text))
    model_excerpt = access.get("model_excerpt", False)
    if model_excerpt and start:
        raise PermissionError("智能体仅可读取条款的固定检索片段，请重新检索")
    if end > len(full_text):
        raise ValueError("证据片段超出原文范围")
    if limit is not None and end - start > limit:
        raise PermissionError("证据片段超过当前许可，请重新检索")
    text = full_text[start:end]
    page_size = limit or len(full_text)
    def window(first, last):
        return reference.model_copy(update={"context_start": first, "context_end": last}).model_dump()
    pagination = {"total_chars": len(full_text), "start": start, "end": end,
                  "truncated": start > 0 or end < len(full_text),
                  "previous_reference": window(max(0, start - page_size), start) if start and not model_excerpt else None,
                  "next_reference": window(end, min(len(full_text), end + page_size)) if end < len(full_text) and not model_excerpt else None}
    if pagination["truncated"]:
        warnings.append("clause_excerpt_truncated")
    return {
        "reference": reference.model_dump(), "content": text, "current_status": status,
        "access_sha256": corpus_access_fingerprint(access),
        "metadata": {**document, **status, "number": location["locator"], "dataset_id": "published",
                     "source_kind": "migrated_standard_corpus",
                     "original_available": location["original_available"], "method": "chunks"},
        "location": locator, "warnings": warnings, "kind": "source_evidence", "scope": "public",
        "pagination": pagination,
    }


def _numbers(document: dict) -> set[str]:
    return standard_number_aliases(document["standard_id"], document["edition"]) | {_normalize(document["standard_number"])}


def search_corpus(
    root: Path, request: StandardsLookup, authorize: Authorize, *, diagnostics: dict | None = None,
    rank_natural_evidence: bool = False, candidate_only: bool = False,
) -> tuple[str | None, list[dict]]:
    """Candidate-only mode is for explicit experiments, not an evidence verdict."""
    if candidate_only and rank_natural_evidence:
        raise ValueError("候选收集与原文证据排序不可同时启用")
    from app.ndt.kb.corpus_ranking import _semantic_ranks
    from app.ndt.kb.corpus_versions import select_corpus
    from deerflow.knowledge.sqlite_index import _lexical_scorer, _query_terms

    stats = diagnostics if diagnostics is not None else {}
    stats.pop("query_terms_expanded", None)
    stats.pop("query_terms_rebalanced", None)
    stats.pop("vector_profile_requested", None)
    stats.pop("vector_profile_used", None)
    stats.pop("source_evidence_reranked", None)
    stats.pop("source_evidence_candidates", None)
    if request.vector_profile == "contextual":
        stats["vector_profile_requested"] = "contextual"
    stats.update(strategy_requested=request.strategy, strategy_used="unavailable", vector_candidates=0, warnings=[])
    selected = select_corpus(root)
    if selected is None:
        return None, []
    with _staged_database(root, selected["digest"]) as active:
        digest, db = active
        generation = _generation(digest)
        catalog = _catalog(db)
        documents = {}
        permitted = set()
        for standard_id, document in catalog.items():
            access = authorize(document, digest)
            if access is None:
                continue
            permitted.add(document["document_id"])
            if _status_allowed(access, request):
                documents[standard_id] = document
        normalized_query = _normalize(request.query)
        exact = _STANDARD_CODE.fullmatch(normalized_query) or any(normalized_query in _numbers(doc) for doc in documents.values())
        query_number = normalized_query if exact else ""
        number = _normalize(request.standard_number) if request.standard_number else ""
        required_numbers = {number, query_number} - {""}
        if required_numbers:
            stats.update(catalog_matches=[], catalog_matches_truncated=False)
        query = "" if query_number else unicodedata.normalize("NFKC", request.query).translate(_DASHES)
        stats["strategy_used"] = "keyword" if query else "exact"
        documents = {
            standard_id: document for standard_id, document in documents.items()
            if required_numbers <= _numbers(document)
            and (not request.edition or normalize_standard_edition(request.edition) == normalize_standard_edition(document["edition"]))
        }
        if not documents:
            return generation, []

        placeholders = ",".join("?" for _ in documents)
        rows = db.execute(
            CLAUSES + " AND r.dataset_id='published' AND r.standard_id IN (" + placeholders + ")",
            tuple(documents),
        )
        expected_clause = _normalize(request.clause_number) if request.clause_number else None
        original_terms = _query_terms(query)
        score_text = _lexical_scorer(query, original_terms)
        broad = not (required_numbers or request.edition or request.method)
        expanded_query = query
        hybrid_terms = original_terms
        rebalanced = False
        if request.strategy != "keyword" and not selected.get("keyword_only"):
            expanded_query = _expand_hybrid_query(query, request.method)
            terms = _query_terms(expanded_query) if expanded_query != query else original_terms
            hybrid_terms = balanced_terms(expanded_query, terms)
            rebalanced = hybrid_terms != terms
        hybrid_score_text = _lexical_scorer(query, hybrid_terms) if hybrid_terms != original_terms else None
        candidates = {}
        lexical = []
        hybrid_lexical = []
        locations = {}
        for row in rows:
            if expected_clause and _normalize(row["locator"]) != expected_clause:
                continue
            location = _clause_location(row)
            if request.method and not _matches_method(request.method, location["heading_path"]):
                continue
            standard_id, page, row_id = row["standard_id"], row["source_page"], row["row_id"]
            candidates[row_id] = row, location
            heading = " ".join([documents[standard_id]["title"], *location["heading_path"]])
            body = unicodedata.normalize("NFKC", row["text"]).translate(_DASHES)
            score = score_text(body, heading) if query else 0
            if not query or score:
                lexical.append((-score, standard_id, page, row_id))
            if hybrid_score_text is not None and (hybrid_score := hybrid_score_text(body, heading)):
                hybrid_lexical.append((-hybrid_score, standard_id, page, row_id))
            if expected_clause:
                locations.setdefault(standard_id, set()).add((tuple(location["heading_path"]), page))
        lexical.sort()
        routes = {row_id: "corpus_keyword" if query else "corpus_exact" for _, _, _, row_id in lexical}
        scores = {row_id: -score for score, _, _, row_id in lexical}
        ordered = [row_id for _, _, _, row_id in lexical]
        keyword_ranking = ordered, scores, routes
        trained_docs = set()

        def cohort_allowed() -> bool:
            return all(authorize(doc, digest) is not None for doc in catalog.values() if doc["document_id"] in trained_docs)

        if query and request.strategy != "keyword" and candidates and selected.get("keyword_only"):
            stats["warnings"].append("corpus_version_keyword_only")
        elif query and request.strategy != "keyword" and candidates:
            pool = max(40, request.limit * 5)
            vector_options = {"expected_sha256": selected.get("index_sha256")}
            semantic_scores = {}
            if request.vector_profile == "contextual":
                vector_options = {"profile": "contextual", "expected_sha256": os.environ.get(CONTEXTUAL_INDEX_ENV, "").strip().lower()}
                if rank_natural_evidence and broad:
                    vector_options["candidate_scores"] = semantic_scores
            if request.vector_profile == "contextual" and not SHA256.fullmatch(vector_options["expected_sha256"]):
                semantic, warning = [], "corpus_contextual_index_not_configured"
            else:
                semantic, trained_docs, warning = _semantic_ranks(
                    root, digest, expanded_query, set(candidates), permitted, pool, **vector_options,
                )
            if semantic and not cohort_allowed():
                semantic, warning = [], "corpus_semantic_permissions_changed"
            if warning:
                stats["warnings"].append(warning)
            # No vector match in a healthy index is different from an unavailable index.
            if semantic or (broad and warning in {"corpus_semantic_query_outside_vocabulary", "corpus_semantic_no_candidates"}):
                if hybrid_score_text is not None:
                    ordered = [row_id for _, _, _, row_id in sorted(hybrid_lexical)]
                if expanded_query != query:
                    stats["query_terms_expanded"] = True
                if rebalanced:
                    stats["query_terms_rebalanced"] = True
                if semantic:
                    stats.update(strategy_used="hybrid" if ordered else "semantic", vector_candidates=len(semantic))
                    if request.vector_profile == "contextual":
                        stats["vector_profile_used"] = "contextual"
                scores = {}
                routes = dict.fromkeys(ordered, "corpus_keyword")
                keyword_pool = ordered[:pool]
                # Give direct text matches more weight than the local semantic approximation.
                for ranking, weight in ((keyword_pool, 2), (semantic, 1)):
                    for position, row_id in enumerate(ranking, 1):
                        scores[row_id] = scores.get(row_id, 0) + weight / (60 + position)
                keyword_ids = set(keyword_pool)
                for row_id in semantic:
                    routes[row_id] = "corpus_keyword_vector" if row_id in keyword_ids else "corpus_vector"
                fused = sorted(scores, key=lambda row_id: (-scores[row_id], row_id))
                ordered = fused + [row_id for row_id in ordered if row_id not in scores]
                if not required_numbers and not candidate_only:
                    supports = text_support(query, original_terms + hybrid_terms)
                    supported_order = broad_order(
                        keyword_ranking[0], ordered, semantic, pool=pool, limit=request.limit,
                        supported=lambda row_id: supports(
                            unicodedata.normalize("NFKC", candidates[row_id][0]["text"]).translate(_DASHES)),
                        require_support=broad,
                    )
                    if rank_natural_evidence and broad:
                        from app.ndt.kb.corpus_relevance import rank_source_evidence

                        # Evaluate raw candidates even if the recall anchor gate is
                        # empty. Preserve the supported-result budget; an empty pool
                        # can recover one strong source match, not fill an arbitrary K.
                        shortlist = set(keyword_ranking[0][:request.limit]) | set(semantic) | set(supported_order[:request.limit])
                        grounded = {row_id for row_id in shortlist if supports(unicodedata.normalize(
                            "NFKC", candidates[row_id][0]["text"]).translate(_DASHES))}
                        rows_for_ranking = (
                            (row_id, row["text"], " ".join([documents[row["standard_id"]]["title"], *location["heading_path"]]))
                            for row_id, (row, location) in candidates.items()
                        )
                        reranked = rank_source_evidence(query, rows_for_ranking, shortlist, grounded, semantic_scores,
                                                       limit=min(request.limit, max(1, len(supported_order))),
                                                       recover_empty=not supported_order)
                        ordered = [row_id for row_id, _ in reranked]
                        scores = dict(reranked)
                        stats.update(source_evidence_reranked=True, source_evidence_candidates=len(shortlist))
                    else:
                        ordered = supported_order
                    for row_id in ordered:
                        routes.setdefault(row_id, "corpus_keyword")
                    if not ordered:
                        stats["warnings"].append("corpus_no_supported_unscoped_candidates")

        def collect(ranking, hit_scores, hit_routes):
            results = []
            for row_id in ranking:
                row, location = candidates[row_id]
                standard_id = row["standard_id"]
                document = documents[standard_id]
                # Recheck after selection so revocation cannot disclose a stale hit.
                access = authorize(document, digest)
                if access is None or not _status_allowed(access, request):
                    continue
                reference = _reference(digest, row, location)
                limit = access["snippet_chars"]
                if limit is not None and len(location["text"]) > limit:
                    # Keep the model excerpt stable across searches for the same clause.
                    if access.get("model_excerpt"):
                        start, end = 0, limit
                    else:
                        from app.ndt.kb.graph import source_context

                        excerpt, start = source_context(location["text"], query, limit)
                        end = start + len(excerpt)
                    reference = reference.model_copy(update={"context_start": start, "context_end": end})
                evidence = _evidence(reference, document, location, access)
                evidence.update(score=hit_scores.get(row_id, 0), route=hit_routes[row_id])
                if candidate_only:
                    evidence["kind"] = "retrieval_candidate"
                if len(locations.get(standard_id, ())) > 1:
                    evidence["warnings"].append("ambiguous_clause_location")
                results.append(evidence)
                if len(results) >= request.limit:
                    break
            return results

        results = collect(ordered, scores, routes)
        # A training document can lose permission while final hits from another
        # document are being materialized. Discard all fused ranks in that case.
        if stats["vector_candidates"] and not cohort_allowed():
            stats.update(strategy_used="keyword", vector_candidates=0)
            stats.pop("query_terms_expanded", None)
            stats.pop("query_terms_rebalanced", None)
            stats.pop("vector_profile_used", None)
            stats.pop("source_evidence_reranked", None)
            stats.pop("source_evidence_candidates", None)
            stats["warnings"].append("corpus_semantic_permissions_changed")
            results = collect(*keyword_ranking)
        if required_numbers:
            # Directory availability is not clause evidence. Recheck permission
            # before disclosing even a directory-only match.
            counts = dict(db.execute("SELECT standard_id,count(*) FROM records "
                                     "WHERE dataset_id='published' AND kind='clause' GROUP BY standard_id"))
            matches = []
            for standard_id, document in documents.items():
                access = authorize(document, digest)
                if access is not None and _status_allowed(access, request):
                    count = counts.get(standard_id, 0)
                    matches.append({"standard_id": standard_id, "standard_number": document["standard_number"],
                                    "edition": document["edition"], "title": document["title"],
                                    "status": access["status"]["status"], "published_clause_count": count,
                                    "availability": "published_body" if count else "catalog_only"})
            stats["catalog_matches"] = matches[:request.limit]
            stats["catalog_matches_truncated"] = len(matches) > request.limit
        return generation, results


def _row_id(reference: LibraryReference) -> int:
    match = _ANCHOR.fullmatch(reference.anchor)
    if not match or reference.scope != "public" or reference.owner or int(match[1]) > 2**63 - 1:
        raise KeyError("标准库引用不匹配")
    return int(match[1])


def resolve_corpus_clause(
    db: sqlite3.Connection, digest: str, documents: dict[str, dict], reference: LibraryReference, authorize: Authorize,
) -> tuple[dict, sqlite3.Row, dict]:
    """Resolve an authorized source on the caller's verified corpus connection."""
    row_id = _row_id(reference)
    if reference.revision != digest or reference.generation != _generation(digest):
        raise PermissionError("标准库来源版本已停用")
    document = next((doc for doc in documents.values() if doc["document_id"] == reference.document_id), None)
    if document is None:
        raise KeyError("标准库引用不匹配")
    if authorize(document, digest) is None:
        raise PermissionError("当前资料许可不允许此用途")
    row = db.execute(
        CLAUSES + " AND r.dataset_id='published' AND r.row_id=? AND r.standard_id=?",
        (row_id, document["standard_id"]),
    ).fetchone()
    if row is None:
        raise KeyError("标准库引用不匹配")
    location = _clause_location(row)
    if reference.model_copy(update={"context_start": None, "context_end": None}) != _reference(digest, row, location):
        raise KeyError("标准库引用不匹配")
    if reference.context_end is not None and reference.context_end > len(location["text"]):
        raise ValueError("证据片段超出原文范围")
    return document, row, location


def read_corpus_batch(root: Path, references: list[LibraryReference], authorize: Authorize) -> list[dict]:
    groups = {}
    for index, reference in enumerate(references):
        _row_id(reference)
        groups.setdefault(reference.revision, []).append((index, reference))
    verified = []
    for revision, group in groups.items():
        with _reference_database(root, revision) as (digest, db):
            documents = _catalog(db)
            for index, reference in group:
                document, _, location = resolve_corpus_clause(db, digest, documents, reference, authorize)
                verified.append((index, reference, document, location))
    results = [None] * len(references)
    for index, reference, document, location in verified:
        access = authorize(document, reference.revision)
        if access is None:
            raise PermissionError("当前资料许可不允许此用途")
        results[index] = _evidence(reference, document, location, access)
    return results


def read_corpus(root: Path, reference: LibraryReference, authorize: Authorize) -> dict:
    return read_corpus_batch(root, [reference], authorize)[0]
