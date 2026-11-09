"""Follow bounded, source-qualified attachments of a published corpus clause."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Iterable
from pathlib import Path

from app.ndt.kb.corpus_import import CLAUSES, SHA256, _clause_location
from app.ndt.kb.corpus_retrieval import (
    Authorize,
    _catalog,
    _evidence,
    _hash_identity,
    _reference,
    _reference_database,
    corpus_access_fingerprint,
    resolve_corpus_clause,
)
from app.ndt.kb.schemas import LibraryReference

RELATED_KINDS = ("context", "tables", "formulas", "rules", "images")
MAX_RELATED_LIMIT = 10
MAX_SCOPE_SOURCES = 8
_SCAN_LIMIT = 100
_MAX_CHARS = 2000
_MAX_IMAGE_BYTES = 1024 * 1024
_RULE_FIELDS = (
    "param", "op", "value", "value_max", "nominal", "unit", "allowed", "scope", "role",
    "method", "constraints", "exceptions", "polarity", "antecedent", "condition", "confidence",
)
_SOURCE = "standard_id=? AND document_id=? AND source_dataset_id=? AND source_path=?"


def _scope_relationship(candidate_path: list[str], scope_path: list[str], text: str) -> str | None:
    """Discover scope text, never infer engineering applicability from headings."""
    compact = "".join(text.split())
    document_heading = bool(len(scope_path) == 1 and re.fullmatch(
        r"(?:第?[0-9一二三四五六七八九十]+章?[.、]?)?(?:范围|适用范围|总则)", "".join(scope_path[0].split())))
    if re.search(r"本(?:标准|规范|规程|文件|细则)(?:不)?适用", compact):
        # A method/appendix quoting a standard is not its document-wide scope.
        if document_heading:
            return "document_scope"
    for index, heading in enumerate(scope_path):
        if "范围" not in "".join(heading.split()):
            continue
        parent = scope_path[:index]
        if not parent and not document_heading:
            return "section_scope" if candidate_path[:len(scope_path)] == scope_path else None
        if candidate_path[:index] == parent:
            return "document_scope" if not parent else "method_scope"
    if ("适用" in compact and scope_path and scope_path == candidate_path[:len(scope_path)]):
        return "section_scope"
    return None


def read_corpus_scopes(root: Path, references: list[LibraryReference], authorize: Authorize) -> list[dict]:
    """Bounded same-source scope discovery for the explicit experiment.

    A collected set is not a completeness or applicability verdict. Empty,
    shortened, or over-budget context cannot clear the model's scope gate.
    Caller must grant returned references and freshly revalidate all sources.
    """
    if len(references) > 24 or len({ref.revision for ref in references}) > 1:
        raise ValueError("范围补查必须在同一版本且不超过 24 条候选")
    if not references:
        return []
    with _reference_database(root, references[0].revision) as (digest, db):
        catalog, cache, bundles = _catalog(db), {}, []
        for reference in references:
            document, clause, location = resolve_corpus_clause(db, digest, catalog, reference, authorize)
            source = _source(clause)
            if source not in cache:
                rows = db.execute(CLAUSES + " AND r.dataset_id='published' AND " +
                    " AND ".join("r." + field + "=?" for field in
                                 ("standard_id", "document_id", "source_dataset_id", "source_path")) +
                    " ORDER BY r.source_page,r.row_id", source)
                cache[source] = [(row, _clause_location(row)) for row in rows]
            matched = []
            for row, other in cache[source]:
                relation = _scope_relationship(location["heading_path"], other["heading_path"], other["text"])
                if relation:
                    matched.append((row, other, relation))
            matched.sort(key=lambda item: (item[2] != "document_scope", -len(item[1]["heading_path"]),
                                           item[0]["source_page"], item[0]["row_id"]))
            sources = []
            shortened = False
            for row, other, relation in matched[:MAX_SCOPE_SOURCES]:
                access = _access(authorize, document, digest)
                evidence = _evidence(_reference(digest, row, other), document, other,
                                     {**access, "snippet_chars": _budget(access)})
                evidence["access_sha256"] = corpus_access_fingerprint(access)
                evidence["relationship"] = relation
                evidence["truncated"] = len(evidence["content"]) < len(other["text"])
                shortened |= evidence["truncated"]
                sources.append(evidence)
            # Includes exclusion-only paragraphs under a range heading, with no
            # lexical relevance filter that could hide a conflicting condition.
            bundles.append({"reference": reference.model_dump(), "sources": sources,
                            "status": "truncated" if shortened or len(matched) > MAX_SCOPE_SOURCES else
                                      "collected" if any(s["relationship"] == "document_scope" for s in sources) else "missing",
                            "discovered_count": len(matched)})
        return bundles


def _source(row: sqlite3.Row) -> tuple:
    return tuple(row[key] for key in ("standard_id", "document_id", "source_dataset_id", "source_path"))


def _record(row: sqlite3.Row) -> dict:
    item = json.loads(row["record_json"])
    if not isinstance(item, dict):
        raise ValueError("标准规程关联记录格式无效")
    return item


def _access(authorize: Authorize, document: dict, digest: str) -> dict:
    access = authorize(document, digest)
    if access is None:
        raise PermissionError("当前资料许可不允许此用途")
    return access


def _budget(access: dict) -> int:
    limit = access["snippet_chars"]
    return _MAX_CHARS if limit is None else min(limit, _MAX_CHARS)


def _structured(db, clause, location, kinds):
    source = _record(clause)
    keys = source.get("structured_content_ids") or []
    rows = db.execute(f"""
        SELECT * FROM records AS r
        WHERE r.dataset_id='published' AND r.kind='structured' AND {_SOURCE}
          AND EXISTS (SELECT 1 FROM json_each(?) WHERE value=json_extract(r.record_json,'$.kind'))
          AND (EXISTS (SELECT 1 FROM json_each(r.record_json,'$.clause_ids') WHERE value=?)
            OR EXISTS (SELECT 1 FROM json_each(?) WHERE value=r.record_key))
        ORDER BY r.source_page,r.row_id LIMIT ?
    """, (*_source(clause), json.dumps(kinds), clause["record_key"], json.dumps(keys), _SCAN_LIMIT))
    for row in rows:
        item = _record(row)
        content = item.get("content")
        if (item.get("content_id") != row["record_key"] or item.get("source_page") != row["source_page"]
                or item.get("source_file_path") != row["source_path"] or item.get("document_id") != row["document_id"]
                or item.get("standard_id") != row["standard_id"]
                or str(item.get("source_sha256", "")).lower() != location["source_sha256"]
                or not isinstance(content, str) or content != row["text"]):
            raise ValueError("关联表格或公式的来源校验失败")
        exact_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        normalized_hash = hashlib.sha256(" ".join(content.split()).encode("utf-8")).hexdigest()
        if item.get("content_sha256") not in (exact_hash, normalized_hash):
            raise ValueError("关联表格或公式的内容摘要校验失败")
        item["exact_content_sha256"] = exact_hash
        yield item


def _structured_item(item, access, reference):
    content = item["content"]
    return {
        "content_id": item["content_id"], "kind": item["kind"], "source_page": item["source_page"],
        "source_sha256": reference.source_sha256, "content_sha256": item["exact_content_sha256"],
        "upstream_content_sha256": item["content_sha256"],
        "content": content[:_budget(access)], "truncated": len(content) > _budget(access),
        "format": "html" if item["kind"] == "table" else "latex", "relationship": "clause_attachment",
    }


def _rules(db, clause, access, reference):
    if not clause["clause_ref"]:
        return
    rows = db.execute(f"""
        SELECT * FROM records
        WHERE dataset_id='published' AND kind IN ('applicability_rule','condition_rule','threshold_rule')
          AND {_SOURCE} AND clause_ref=? AND locator=? AND source_page=?
        ORDER BY kind,row_id LIMIT ?
    """, (*_source(clause), clause["clause_ref"], clause["locator"], clause["source_page"], _SCAN_LIMIT))
    for row in rows:
        raw = row["record_json"]
        item = _record(row)
        if (item.get("source_clause_ref") != clause["clause_ref"] or item.get("rule_id") != row["record_key"]
                or item.get("standard_id") != clause["standard_id"] or item.get("clause_locator") != clause["locator"]):
            raise ValueError("关联规则的来源校验失败")
        fields = {key: item[key] for key in _RULE_FIELDS if key in item}
        field_size = len(json.dumps(fields, ensure_ascii=False, separators=(",", ":")))
        budget = _budget(access)
        text = item.get("evidence_text") or ""
        if not isinstance(text, str):
            raise ValueError("关联规则的证据摘录格式无效")
        rule = fields if field_size <= budget else None
        excerpt = text[:budget - field_size] if rule is not None else text[:budget]
        yield {
            "rule_id": item["rule_id"], "kind": row["kind"], "source_page": row["source_page"],
            "source_sha256": reference.source_sha256, "record_sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "content": excerpt, "rule": rule, "truncated": rule is None or excerpt != text,
            "relationship": "clause_attachment", "interpretation": "extracted_rule",
        }


def _edges(db, clause):
    if not clause["clause_ref"]:
        return
    for row in db.execute(f"""
        SELECT clause_ref,record_json FROM records
        WHERE dataset_id='published' AND kind='relation' AND {_SOURCE}
          AND clause_ref=? AND source_page=? ORDER BY row_id LIMIT ?
    """, (*_source(clause), clause["clause_ref"], clause["source_page"], _SCAN_LIMIT)):
        edge = _record(row)
        if (edge.get("src") == row["clause_ref"] and edge.get("dst_clause_ref")
                and edge.get("type") in {"references", "cross_references", "exception_to"}):
            yield edge["dst_clause_ref"], edge["type"]


def _context(db, digest, catalog, clause, location, authorize, limit):
    rows = []
    seen = {clause["row_id"]}

    def append(row_id, standard_id, relationship):
        if row_id in seen:
            return
        seen.add(row_id)
        document = catalog.get(standard_id)
        if document is None or authorize(document, digest) is None:
            return
        row = db.execute(CLAUSES + " AND r.dataset_id='published' AND r.row_id=?", (row_id,)).fetchone()
        if row is None:
            return
        related = _clause_location(row)
        access = authorize(document, digest)
        if access is not None:
            ref = _reference(digest, row, related)
            evidence = _evidence(ref, document, related, {**access, "snippet_chars": _budget(access)})
            evidence["access_sha256"] = corpus_access_fingerprint(access)
            rows.append({**evidence, "relationship": relationship, "truncated": evidence["content"] != related["text"]})

    for clause_ref, relationship in _edges(db, clause):
        target = db.execute("""
            SELECT row_id,standard_id FROM records WHERE dataset_id='published' AND kind='clause'
            AND clause_ref=? LIMIT 2
        """, (clause_ref,)).fetchall()
        if len(target) == 1:
            append(target[0]["row_id"], target[0]["standard_id"], relationship)
            if len(rows) > limit:
                return rows
    if location["heading_path"]:
        headings = json.dumps(location["heading_path"], ensure_ascii=False, separators=(",", ":"))
        for row_id, standard_id in db.execute(f"""
            SELECT row_id,standard_id FROM records WHERE dataset_id='published' AND kind='clause'
              AND {_SOURCE} AND row_id<>? AND source_page BETWEEN ? AND ?
              AND json_extract(record_json,'$.heading_path')=?
            ORDER BY abs(source_page-?),source_page,row_id LIMIT ?
        """, (*_source(clause), clause["row_id"], max(1, clause["source_page"] - 1),
              (location["source_page_end"] or clause["source_page"]) + 1, headings, clause["source_page"], limit + 1)):
            append(row_id, standard_id, "same_section_nearby")
            if len(rows) > limit:
                break
    return rows


def _image_rows(db, clause, location, structures):
    links = [
        [item["source_page"], item["source_block_index"], item["source_content_list"]]
        for item in structures if type(item.get("source_block_index")) is int
        and isinstance(item.get("source_content_list"), str) and item["source_content_list"]
    ]
    return db.execute("""
        WITH candidates AS (
            SELECT i.image_id,i.sha256,i.availability,i.source_page,i.kind,i.caption,b.size_bytes,
                f.sha256 AS file_sha256,b.content IS NOT NULL AS embedded,
                EXISTS (
                    SELECT 1 FROM json_each(?) AS link
                    WHERE i.source_page=json_extract(link.value,'$[0]')
                      AND i.block_index=json_extract(link.value,'$[1]')
                      AND substr(i.layout_path,-length(json_extract(link.value,'$[2]'))-1)
                          ='/' || json_extract(link.value,'$[2]')
                ) AS linked
            FROM image_locations AS i
            LEFT JOIN files AS f ON f.dataset_id=i.dataset_id AND f.path=i.image_path
            LEFT JOIN blobs AS b ON b.sha256=i.sha256
            WHERE i.dataset_id='published' AND i.standard_id=? AND i.document_id=?
        )
        SELECT * FROM candidates WHERE linked OR source_page BETWEEN ? AND ?
        ORDER BY linked DESC,source_page,image_id LIMIT ?
    """, (json.dumps(links), clause["standard_id"], clause["document_id"], clause["source_page"],
          location["source_page_end"] or clause["source_page"], _SCAN_LIMIT))


def _image_item(row, access, reference):
    available = row["availability"]
    key = None
    if available == "available":
        if (not isinstance(row["sha256"], str) or not SHA256.fullmatch(row["sha256"])
                or row["file_sha256"] != row["sha256"] or not row["embedded"]
                or type(row["size_bytes"]) is not int or row["size_bytes"] <= 0):
            raise ValueError("关联图片的来源校验失败")
        if row["size_bytes"] <= _MAX_IMAGE_BYTES:
            key = _hash_identity("corpus-image", reference.revision, reference.anchor,
                                 reference.source_sha256, reference.content_sha256, str(row["image_id"]), row["sha256"])
        else:
            available = "too_large"
    caption = row["caption"] or ""
    return {
        "image_key": key, "page": row["source_page"], "kind": row["kind"], "caption": caption[:_budget(access)],
        "sha256": row["sha256"], "size_bytes": row["size_bytes"], "availability": available,
        "mime_type": "image/jpeg", "truncated": len(caption) > _budget(access),
        "relationship": "clause_attachment" if row["linked"] else "same_source_page",
    }


def read_corpus_related(
    root: Path, reference: LibraryReference, authorize: Authorize, *, kinds: Iterable[str], limit: int = 5,
) -> dict:
    """Expand a previously granted clause; caller grants returned context references."""
    selected = frozenset(kinds)
    if selected - set(RELATED_KINDS) or type(limit) is not int or not 1 <= limit <= MAX_RELATED_LIMIT:
        raise ValueError("关联资料类型或返回数量无效")
    with _reference_database(root, reference.revision) as (digest, db):
        catalog = _catalog(db)
        document, clause, location = resolve_corpus_clause(db, digest, catalog, reference, authorize)
        structured_kinds = tuple(kind for kind in ("table", "formula") if kind + "s" in selected or "images" in selected)
        structures = list(_structured(db, clause, location, structured_kinds)) if structured_kinds else []
        access = _access(authorize, document, digest)
        result = {"evidence": _evidence(reference, document, location, access), "truncated": []}
        for kind in RELATED_KINDS:
            if kind not in selected:
                continue
            if kind == "context":
                items = _context(db, digest, catalog, clause, location, authorize, limit)
            elif kind in {"tables", "formulas"}:
                items = [_structured_item(item, access, reference) for item in structures if item["kind"] + "s" == kind]
            elif kind == "rules":
                items = list(_rules(db, clause, access, reference))
            else:
                items = [_image_item(row, access, reference) for row in _image_rows(db, clause, location, structures)]
            result[kind] = items[:limit]
            if len(items) > limit:
                result["truncated"].append(kind)
        # Reject the whole response if the policy or excerpt limit changed while resolving attachments.
        if _access(authorize, document, digest) != access:
            raise PermissionError("关联资料读取期间许可发生变化")
        for item in result.get("context", []):
            target = catalog[item["metadata"]["standard_id"]]
            current = _access(authorize, target, digest)
            if (corpus_access_fingerprint(current) != item["access_sha256"]
                    or any(current["status"].get(key) != value for key, value in item["current_status"].items())):
                raise PermissionError("关联条款读取期间许可发生变化")
        return result


def read_corpus_image(
    root: Path, reference: LibraryReference, authorize: Authorize, *, image_key: str,
) -> tuple[bytes, dict]:
    """Re-resolve the same clause and image association before opening the blob."""
    if not SHA256.fullmatch(image_key):
        raise KeyError("标准规程图片引用不匹配")
    with _reference_database(root, reference.revision) as (digest, db):
        document, clause, location = resolve_corpus_clause(db, digest, _catalog(db), reference, authorize)
        structures = list(_structured(db, clause, location, ("table", "formula")))
        access = _access(authorize, document, digest)
        for row in _image_rows(db, clause, location, structures):
            item = _image_item(row, access, reference)
            if item["image_key"] != image_key:
                continue
            blob = db.execute("SELECT content FROM blobs WHERE sha256=? AND size_bytes=?",
                              (row["sha256"], row["size_bytes"])).fetchone()
            raw = blob["content"] if blob else None
            if (not isinstance(raw, bytes) or len(raw) != row["size_bytes"] or not raw.startswith(b"\xff\xd8\xff")
                    or hashlib.sha256(raw).hexdigest() != row["sha256"]):
                raise ValueError("标准规程图片摘要校验失败")
            if _access(authorize, document, digest) != access:
                raise PermissionError("图片读取期间许可发生变化")
            return raw, item
        raise KeyError("标准规程图片引用不匹配")
