"""Model-facing standard-search previews; reads still use exact references."""

import json

from app.ndt.json_utils import canonical_json_hash

MAX_SEARCH_PREVIEW_BYTES = 8192
MAX_SEARCH_PREVIEWS = 6
_PREVIEW_TEXT_BYTES = 360
_METADATA_FIELDS = ("standard_number", "edition", "title", "method", "number", "parent_clause",
                    "annex", "page_status", "source_kind", "original_available")
_LOCATION_FIELDS = ("title", "clause_number", "chapter_title", "page", "page_end", "source_page",
                    "source_page_end", "printed_page_label")
_STATUS_FIELDS = ("status", "status_source", "status_checked_on", "effective_on", "valid_until")


def _excerpt(value: str, limit: int) -> str:
    return value.encode("utf-8")[:limit].decode("utf-8", "ignore")


def _fields(source, keys, *, limit=160):
    if not isinstance(source, dict):
        return {}
    result = {}
    for key in keys:
        value = source.get(key)
        if isinstance(value, str):
            result[key] = _excerpt(value, limit)
        elif type(value) in (bool, int):
            result[key] = value
    return result


def _warnings(source):
    warnings = source.get("warnings")
    if not isinstance(warnings, list):
        return []
    return list(dict.fromkeys(warning for warning in warnings if isinstance(warning, str)
                              and 0 < len(warning) <= 80 and warning.isascii()
                              and warning.replace("_", "").isalnum()))[:4]


def _result_size(data):
    return len(json.dumps(data, ensure_ascii=False).encode("utf-8"))


def project_source_statuses(data):
    statuses = data.get("source_statuses")
    if not isinstance(statuses, dict):
        return {}
    result = {}
    for source in ("library", "corpus", "legacy"):
        item = statuses.get(source)
        if not isinstance(item, dict) or item.get("status") not in {"available", "empty", "not_configured", "failed"}:
            continue
        result[source] = _fields(item, ("status", "strategy", "error_code"), limit=80)
    return result


def _candidate(hit):
    reference = hit.get("reference")
    if not isinstance(reference, dict) or not reference:
        return None
    candidate = {"reference": reference, "read_required_for_citation": True}
    for key, fields in (("metadata", _METADATA_FIELDS), ("location", _LOCATION_FIELDS),
                        ("current_status", _STATUS_FIELDS)):
        values = _fields(hit.get(key), fields)
        if values:
            candidate[key] = values
    metadata = hit.get("metadata")
    if candidate.get("metadata", {}).get("source_kind") == "migrated_standard_corpus":
        candidate["read_mode"] = "excerpt_only"
    pages = metadata.get("pages") if isinstance(metadata, dict) else None
    if isinstance(pages, list):
        page_numbers = [page for page in pages[:MAX_SEARCH_PREVIEWS] if type(page) is int]
        if page_numbers:
            candidate.setdefault("metadata", {})["pages"] = page_numbers
    location = hit.get("location") or {}
    headings = location.get("heading_path") if isinstance(location, dict) else None
    if isinstance(headings, list):
        path = [_excerpt(value, 100) for value in headings[-3:] if isinstance(value, str)]
        if path:
            candidate.setdefault("location", {})["heading_path"] = path
    preview = hit.get("preview", hit.get("content"))
    if isinstance(preview, str) and preview:
        candidate["preview"] = _excerpt(preview, _PREVIEW_TEXT_BYTES)
        candidate["preview_truncated"] = bool(hit.get("preview_truncated") or candidate["preview"] != preview)
    warnings = _warnings(hit)
    if warnings:
        candidate["warnings"] = warnings
    return candidate


def _project_search(data, max_bytes):
    hits = data.get("results")
    if not isinstance(hits, list):
        # Recovered actions may have only an audit record; do not replay its references as hits.
        return _fields(data, ("status", "reason", "message", "recovered_execution", "audit_only", "recorded_state"))
    result = {"count": max(len(hits), data.get("count") if type(data.get("count")) is int else 0),
              "returned_count": 0, "results": [],
              "citation_status": "candidates_only; read selected references before citing"}
    duplicate_count = data.get("duplicate_candidates_omitted")
    if type(duplicate_count) is int and 0 <= duplicate_count <= result["count"]:
        result["duplicate_candidates_omitted"] = duplicate_count
    result["status"] = _fields(data, ("status",), limit=48).get(
        "status", "ok" if result["count"] else "insufficient_evidence",
    )
    result.update(_fields(data, ("reason", "pagination_status", "pagination_reason", "query_id", "next_cursor",
                                "page_index", "page_count", "finite_result_count"), limit=160))
    if "next_cursor" in data and data["next_cursor"] is None:
        result["next_cursor"] = None
    source_statuses = project_source_statuses(data)
    if source_statuses:
        result["source_statuses"] = source_statuses
    if result["count"]:
        result["refine_search"] = "For omitted candidates, narrow by standard number, edition, method or clause."
    result.update(_fields(data, ("graph_search_call_id",), limit=48))
    corpus = data.get("corpus_retrieval")
    if isinstance(corpus, dict):
        diagnostics = _fields(corpus, ("strategy_requested", "strategy_used"), limit=32)
        if diagnostics:
            result["corpus_retrieval"] = diagnostics
    warnings = _warnings(data)
    if isinstance(corpus, dict):
        warnings = list(dict.fromkeys([*warnings, *_warnings(corpus)]))[:4]
    if warnings:
        result["warnings"] = warnings
    matches = corpus.get("catalog_matches") if isinstance(corpus, dict) else None
    if isinstance(matches, list):
        directory = {**result.get("corpus_retrieval", {}), "catalog_matches": [], "catalog_matches_truncated": True}
        result["corpus_retrieval"] = directory
        for match in matches[:MAX_SEARCH_PREVIEWS]:
            item = _fields(match, ("standard_id", "standard_number", "edition", "title", "status",
                                   "published_clause_count", "availability"))
            if item:
                directory["catalog_matches"].append(item)
                if _result_size(result) > max_bytes // 3:
                    directory["catalog_matches"].pop()
        directory["catalog_matches_truncated"] = bool(corpus.get("catalog_matches_truncated")
                                                     or len(directory["catalog_matches"]) < len(matches))
    seen = set()
    for hit in hits:
        candidate = _candidate(hit) if isinstance(hit, dict) else None
        if candidate is None:
            continue
        identity = canonical_json_hash(candidate["reference"])
        if identity in seen:
            continue
        seen.add(identity)
        result["results"].append(candidate)
        result["returned_count"] += 1
        if _result_size(result) > max_bytes:
            result["results"].pop()
            result["returned_count"] -= 1
        if result["returned_count"] == MAX_SEARCH_PREVIEWS:
            break
    if (result["returned_count"] + result.get("duplicate_candidates_omitted", 0) >= result["count"]
            or result.get("pagination_status") == "available"):
        result.pop("refine_search", None)
    return result


def project_standard_search_result(data: dict) -> dict:
    return _project_search(data, MAX_SEARCH_PREVIEW_BYTES)


def project_standard_lookup_result(data: dict) -> dict:
    groups = data.get("groups")
    if not isinstance(groups, list):
        return _project_search(data, MAX_SEARCH_PREVIEW_BYTES)
    groups = [group for group in groups[:4] if isinstance(group, dict)]
    result = {"groups": [_fields(group, ("query",)) for group in groups], "returned_count": 0}
    count = data.get("count")
    result["count"] = count if type(count) is int else sum(len(group.get("results") or []) for group in groups)
    if groups:
        # Leave room for the delimiters added when joining the group projections.
        group_budget = (MAX_SEARCH_PREVIEW_BYTES - _result_size(result) - 64) // len(groups)
        for group, view in zip(groups, result["groups"], strict=True):
            view.update(_project_search(group, group_budget))
            result["returned_count"] += view.get("returned_count", 0)
    return result
