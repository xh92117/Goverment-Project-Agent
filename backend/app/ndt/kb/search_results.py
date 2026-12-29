"""Run-bound pages of one finite standards recall, never an evidence handoff."""

import asyncio
import copy
from contextvars import ContextVar
from uuid import uuid4

from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.standard_context import MAX_SEARCH_PREVIEW_BYTES, MAX_SEARCH_PREVIEWS, _candidate, _result_size, project_standard_search_result

current_search_scope = ContextVar("ndt_standard_search_scope", default=None)
MAX_SEARCH_MANIFESTS = 32
MAX_SEARCH_MANIFEST_BYTES = 64000


def candidate_page_receipt(request, result):
    """Audit only candidate identities and bounded pagination, without storing preview text."""
    from app.ndt.kb.schemas import StandardSearchPage

    page = {key: result.get(key) for key in ("query_id", "page_index", "page_count", "finite_result_count")}
    if isinstance(request, StandardSearchPage):
        return page
    if request.goal_id and request.standard_number and request.edition and not request.method and not request.clause_number:
        from app.ndt.kb.retrieval import normalize_number, standard_number_aliases

        if request.query and normalize_number(request.query) not in standard_number_aliases(request.standard_number, request.edition):
            return None
        if not page["query_id"]:
            count = len({canonical_json_hash(hit["reference"]) for hit in result["results"]})
            page.update(page_index=0, page_count=1, finite_result_count=count)
        return {**page, "goal_id": request.goal_id, "standard_number": request.standard_number, "edition": request.edition}
    return None


def complete_candidate_references(receipt, group):
    """Return distinct, already-issued references from one fully read recall of the exact standard."""
    from app.ndt.kb.retrieval import normalize_number, normalize_standard_edition, standard_number_aliases

    pages = [action["output_refs"] for action in receipt.get("actions", ())
             if action.get("operation") == group.search_tool and action.get("state") == "succeeded"
             and (action.get("output_refs") or {}).get("standard_candidate_page")]
    aliases = standard_number_aliases(group.clause.standard, group.clause.edition)
    for first in pages:
        observed = first["standard_candidate_page"]
        total, count = observed.get("finite_result_count"), observed.get("page_count")
        if (observed.get("goal_id") != group.catalog_id or observed.get("page_index") != 0
                or normalize_number(observed.get("standard_number") or "") not in aliases
                or normalize_standard_edition(observed.get("edition") or "") != group.clause.edition
                or type(count) is not int or type(total) is not int or not 1 <= count <= total <= 20):
            continue
        query_id = observed.get("query_id")
        related = [page for page in pages if page["standard_candidate_page"].get("query_id") == query_id] if query_id else [first]
        valid = [page for page in related if page["standard_candidate_page"].get("page_count") == count
                 and page["standard_candidate_page"].get("finite_result_count") == total
                 and page["standard_candidate_page"].get("page_index") in range(count)]
        reached = {page["standard_candidate_page"]["page_index"] for page in valid}
        refs = {canonical_json_hash(ref) for page in valid for ref in page.get("evidence", ()) if ref.get("scope") == group.scope}
        if reached == set(range(count)) and len(refs) == total:
            return refs
    return set()


class SearchPageUnavailable(PermissionError):
    def __init__(self, reason):
        super().__init__("候选续页已不可用，请按原目标重新检索；不能用旧游标重建结果。")
        self.data = {"status": "blocked", "reason": reason, "message": str(self), "effect_status": "not_started"}


def _binding(owner, scope):
    context = current_search_scope.get()
    if context is None:
        raise SearchPageUnavailable("run_state_unavailable")
    control, phase_id = context
    try:
        control.check_identity()
    except PermissionError as exc:
        raise SearchPageUnavailable("search_cursor_scope_mismatch") from exc
    if control.store.owner != owner:
        raise SearchPageUnavailable("search_cursor_scope_mismatch")
    return control, {"owner": owner, "thread_id": control.store.thread_id, "project_id": control.store.project_id,
                     "run_id": control.store.run_id, "phase_id": phase_id, "scope": scope}


def _snapshot(source):
    return {"content": canonical_json_hash(source["content"]), "status": source.get("current_status"),
            "access": source.get("access_sha256")}


def _page_fields(identifier, record, page):
    return {"pagination_status": "available", "query_id": identifier, "page_index": page,
            "page_count": len(record["pages"]), "finite_result_count": len(record["cards"]),
            "next_cursor": f"{identifier}:{record['sha256']}:{page + 1}" if page + 1 < len(record["pages"]) else None}


async def freeze_search(owner, scope, request, result, source_revision):
    """Keep bounded cards/identities in the existing approval checkpoint, not raw bodies."""
    from app.ndt.kb.runtime import standard_search_revision

    preview = project_standard_search_result(result)
    if preview["returned_count"] + preview.get("duplicate_candidates_omitted", 0) >= preview["count"]:
        return result
    try:
        control, binding = _binding(owner, scope)
        if source_revision is None or source_revision != await asyncio.to_thread(standard_search_revision, owner, scope):
            raise SearchPageUnavailable("search_sources_changed")
        cards, sources, seen = [], [], set()
        for source in result["results"]:
            card = _candidate(source)
            if card is None:
                raise SearchPageUnavailable("search_candidate_unavailable")
            identity = canonical_json_hash(card["reference"])
            if identity not in seen:
                seen.add(identity)
                cards.append(card)
                sources.append(source)
        if len(cards) > 20:
            raise SearchPageUnavailable("search_candidate_limit")
        header = {key: value for key, value in preview.items() if key not in {"results", "returned_count", "refine_search"}}
        header["count"] = len(cards)
        pages, page = [], []
        for index, card in enumerate(cards):
            # Reserve space for cursor/page metadata and later source-call annotations.
            if _result_size({**header, "results": [card]}) > MAX_SEARCH_PREVIEW_BYTES - 1024:
                raise SearchPageUnavailable("search_candidate_size_limit")
            if page and (len(page) == MAX_SEARCH_PREVIEWS or
                    _result_size({**header, "results": [cards[i] for i in [*page, index]]}) > MAX_SEARCH_PREVIEW_BYTES - 1024):
                pages.append(page)
                page = []
            page.append(index)
        if page:
            pages.append(page)
        record = {"binding": binding, "query": request.model_dump(mode="json", exclude_unset=True),
                  "source_revision": source_revision, "cards": cards, "snapshots": [_snapshot(item) for item in sources],
                  "pages": pages, "header": header}
        if not pages or _result_size(record) > MAX_SEARCH_MANIFEST_BYTES:
            raise SearchPageUnavailable("search_manifest_size_limit")
        record["sha256"] = canonical_json_hash(record)
        identifier = uuid4().hex
        with control.state_lock:
            manifests = control.state.setdefault("standard_searches", {})
            if len(manifests) >= MAX_SEARCH_MANIFESTS:
                raise SearchPageUnavailable("search_manifest_limit")
            manifests[identifier] = record
        await control.persist()
        return {**result, "count": len(cards), "results": [sources[i] for i in pages[0]], **_page_fields(identifier, record, 0)}
    except SearchPageUnavailable as exc:
        # Small direct callers can still read the visible candidates, but cannot
        # mistake a non-durable preview for a pageable result set.
        return {**result, "pagination_status": "unavailable", "pagination_reason": exc.data["reason"]}


async def read_search_page(owner, scope, request):
    from app.ndt.kb.runtime import read_standard_evidence, standard_search_revision
    from app.ndt.kb.schemas import EvidenceRead

    control, binding = _binding(owner, scope)
    identifier, expected_hash, page = request.cursor.split(":")
    page = int(page)
    with control.state_lock:
        record = copy.deepcopy(control.state.get("standard_searches", {}).get(identifier))
    if (not record or record.get("binding") != binding or record.get("sha256") != expected_hash
            or canonical_json_hash({key: value for key, value in record.items() if key != "sha256"}) != expected_hash):
        raise SearchPageUnavailable("search_cursor_unavailable")
    if page >= len(record["pages"]):
        raise SearchPageUnavailable("search_cursor_out_of_range")
    if record["source_revision"] != await asyncio.to_thread(standard_search_revision, owner, scope):
        raise SearchPageUnavailable("search_sources_changed")
    sources = []
    try:
        for index in record["pages"][page]:
            reference = EvidenceRead(reference=record["cards"][index]["reference"], purpose="external_model").reference
            source = await asyncio.to_thread(read_standard_evidence, owner, reference)
            if _snapshot(source) != record["snapshots"][index]:
                raise SearchPageUnavailable("search_sources_changed")
            sources.append(source)
    except (OSError, ValueError, KeyError, PermissionError) as exc:
        raise SearchPageUnavailable("search_sources_changed") from exc
    if record["source_revision"] != await asyncio.to_thread(standard_search_revision, owner, scope):
        raise SearchPageUnavailable("search_sources_changed")
    return {**record["header"], "results": sources, **_page_fields(identifier, record, page)}
