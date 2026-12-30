"""Fixed-scope runtime retrieval, including retained pre-migration standards."""
import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from typing import Annotated

from langchain.agents.middleware import AgentMiddleware
from pydantic import Field

from app.ndt.kb.access_sop import STANDARD_READ_OPERATIONS, STANDARD_SEARCH_OPERATIONS
from app.ndt.kb.applicability import StandardApplicabilityRequest, check_applicability
from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_schemas import GeneralKnowledgeSearch, LibrarySearch
from app.ndt.kb.retrieval import normalize_test_method, search_standards
from app.ndt.kb.schemas import EvidenceRef, LibraryReference, StandardImageKey, StandardSearchPage, StandardSupplement, StandardsLookup, StandardsSearch
from app.ndt.kb.standard_context import project_standard_search_result

NATURAL_TRIAL_ENV = "NDT_STANDARDS_NATURAL_TRIAL"
_EFFECTIVITY_QUERY = re.compile(
    r"(?:现行|有效|废止|已替代)的?(?:标准|规程|规范|版本)|"
    r"(?:标准|规程|规范|版本)(?:是|的|是否|还|仍|已|尚|目前|现在){0,3}(?:现行|有效|废止|生效|效力)|"
    r"(?:只查|仅查|只用|仅用)(?:现行|有效)(?=$|[，。！？；\s])|"
    r"(?:合规|符合性)(?:依据|判定|核验|审查)|(?:判断|判定|核验)是否(?:合规|符合标准)|"
    r"\b(?:(?:current|valid|in-force)\s+(?:standards?|regulations?|codes?|editions?)|compliance)\b",
    re.IGNORECASE,
)


class ToolLibraryReference(LibraryReference):
    """Tool-only input: the authenticated actor supplies an omitted private owner."""
    owner: str = Field(default="", description="Copy from the search reference; omitted private owner binds to the authenticated current account. Never supply another account.")

    def bind(self, owner: str) -> LibraryReference:
        return LibraryReference.model_validate({**self.model_dump(),
            "owner": self.owner or (owner if self.scope == "private" else "")})


def require_published(owner, reference, *, standard_only=False):
    """New business reads cannot address a retained but unpublished candidate."""
    if reference.schema_version == "ndt-library-v2" and standard_only:
        from app.ndt.kb.corpus_retrieval import is_corpus_reference
        if is_corpus_reference(reference):
            # The provider validates the configured release and the qualified source.
            return
        store = LibraryService(owner, reference.scope).store
    elif reference.schema_version == "ndt-evidence-v1":
        from app.ndt.kb.service import StandardsService
        if standard_only:
            LibraryService(owner, reference.scope).check_grant(reference)
        store = StandardsService(owner=owner, scope=reference.scope).store
        store.entries(reference.generation)
    else:
        return
    with store.connect(readonly=True) as db:
        published = db.execute("SELECT 1 FROM operations WHERE json_extract(response,'$.active')=?", (reference.generation,)).fetchone()
    if not published:
        raise PermissionError("候选标准不能用于业务证据读取")


def read_standard_evidence(owner, reference, *, purpose="external_model", include=(), image_key=None, applicability=None):
    from app.ndt.kb.corpus_retrieval import is_corpus_reference
    from app.ndt.kb.retrieval import read_evidence
    from app.ndt.kb.schemas import EvidenceRead

    if reference.schema_version not in {"ndt-evidence-v1", "ndt-library-v2"}:
        raise PermissionError("请使用标准规程检索取得的引用")
    require_published(owner, reference, standard_only=True)
    if is_corpus_reference(reference) and (include or image_key is not None):
        from app.ndt.kb.corpus_store import CorpusLibrary

        result = CorpusLibrary(owner).read(reference, purpose=purpose, include=include, image_key=image_key)
    else:
        result = read_evidence(owner, EvidenceRead(reference=reference, purpose=purpose), source_type="standard")
        if include:
            result["related"] = {"status": "unavailable", "reason": "structured_standard_source_unavailable"}
        if image_key is not None:
            _, result["selected_image"] = read_standard_image(owner, reference, image_key, purpose=purpose)
    if applicability is not None:
        result["applicability"] = check_applicability(result, applicability)
    return result


def read_standard_image(owner, reference, image_key, *, purpose="display"):
    from app.ndt.kb.corpus_retrieval import is_corpus_reference
    from app.ndt.kb.corpus_store import CorpusLibrary

    if not is_corpus_reference(reference) or reference.scope != "public":
        raise KeyError("此条款引用没有迁移包图片")
    return CorpusLibrary(owner).image(reference, image_key, purpose=purpose)


def standard_observations(result):
    return [result, *result.get("related", {}).get("context", [])]


def _material_access(owner, scope):
    from deerflow.runtime.user_context import require_current_user
    user = require_current_user()
    if str(user.id) != owner or scope == "public" and getattr(user, "system_role", "user") != "admin":
        raise PermissionError("旧公共普通资料仅对管理员开放；私人资料仅限本人")


def read_material(owner, reference):
    from app.ndt.json_utils import canonical_json
    from app.ndt.kb.recipes import digest
    from deerflow.knowledge import KnowledgeFileReadRequest, read_knowledge_file_combined
    _material_access(owner, reference.scope)
    if reference.owner != (owner if reference.scope == "private" else ""):
        raise PermissionError("资料不属于当前账号")
    with LibraryService(owner, reference.scope).db() as db:
        granted = db.execute("SELECT 1 FROM library_grants WHERE owner=? AND reference_hash=?", (owner, digest(canonical_json(reference.model_dump())))).fetchone()
    if not granted:
        raise PermissionError("请先通过当前范围检索取得资料引用")
    result = read_knowledge_file_combined(KnowledgeFileReadRequest(file_path=reference.file_path, max_chars=20000), user_id=owner, scope=reference.scope)
    if result.content_hash != reference.content_sha256:
        raise PermissionError("旧资料已修改，请重新检索；旧路径引用不能代表新内容")
    return {**result.model_dump(exclude={"resolved_path"}), "reference": reference.model_dump(),
            "metadata": {"title": reference.file_path}, "current_status": {}, "warnings": ["general_material_not_standard"], "kind": "general_material"}


def _legacy_materials(owner, scope, request):
    from app.ndt.kb.schemas import MaterialReference
    from deerflow.knowledge import KnowledgeFileReadRequest, KnowledgeIndexSearchRequest, read_knowledge_file_combined
    from deerflow.knowledge.storage import search_knowledge_index_entries
    try:
        _material_access(owner, scope)
    except PermissionError:
        return []
    found = search_knowledge_index_entries(KnowledgeIndexSearchRequest(query=request.query, limit=request.limit, search_mode="keyword"), user_id=owner if scope == "private" else None)
    output = []
    for hit in found.results:
        if hit.entry.document_type in {"standard", "ndt_standard"} or hit.entry.metadata.get("ndt"):
            continue
        try:
            value = read_knowledge_file_combined(KnowledgeFileReadRequest(file_path=hit.entry.file_path, max_chars=2000), user_id=owner, scope=scope)
            ref = MaterialReference(scope=scope, owner=owner if scope == "private" else "", file_path=value.file_path, content_sha256=value.content_hash)
            LibraryService(owner, scope).grant(ref)
            output.append({"reference": ref.model_dump(), "content": value.content, "metadata": {"title": hit.entry.title},
                           "current_status": {}, "warnings": ["general_material_not_standard"], "kind": "general_material", "route": "legacy_keyword"})
        except (OSError, ValueError):
            continue
    return output

KNOWLEDGE_OPERATIONS = frozenset({"search_public_knowledge", "search_private_knowledge", "read_public_evidence", "read_private_evidence"}) | STANDARD_SEARCH_OPERATIONS | STANDARD_READ_OPERATIONS


def knowledge_handoff(owner, messages, tool_results, *, store=None, claims=None, access=None):
    """Re-read successful evidence calls for lead review; worker prose is not evidence."""
    from app.ndt.kb.retrieval import read_evidence_batch
    from app.ndt.kb.schemas import EvidenceRead
    from deerflow.runtime.user_context import require_current_user

    if str(require_current_user().id) != owner:
        raise PermissionError("Knowledge handoff identity mismatch")
    succeeded = {r.get("tool_call_id") for r in tool_results if r.get("succeeded") is True}
    failed = {r.get("tool_call_id") for r in tool_results if r.get("succeeded") is False}
    requests = {}
    for message in messages:
        for call in message.get("tool_calls", []):
            if call.get("id") not in succeeded - failed:
                continue
            name, args = call.get("name"), call.get("args") or {}
            if name == "ndt_action":
                args = args.get("action") or {}
                name = args.get("operation")
            if name not in {"read_private_evidence", "read_public_evidence", "evidence", "materials_read"} | STANDARD_READ_OPERATIONS:
                continue
            reference = args.get("reference")
            if not reference:
                continue
            if reference.get("schema_version") == "ndt-library-v2":
                reference = ToolLibraryReference.model_validate(reference).bind(owner)
            request = EvidenceRead(reference=reference, purpose="external_model")
            if name in STANDARD_READ_OPERATIONS and request.reference.scope != ("public" if "public" in name else "private"):
                raise PermissionError("Evidence scope mismatch")
            require_published(owner, request.reference, standard_only=name in STANDARD_READ_OPERATIONS)
            requests[request.reference.model_dump_json()] = request
    if not requests:
        return None
    if store is not None:
        return store.create(list(requests.values()), claims, access=access)
    # Bounded all-or-nothing handoff: no partial source pack disguised as complete.
    pack = {"status": "unavailable", "scope": "successfully_read_excerpts_only",
            "note": "原文片段用于复核交接摘要；不代表整份资料全文，片段未出现不能证明资料没有。"}
    if len(requests) > 16:
        return {**pack, "reason": "source_count_limit"}
    sources = read_evidence_batch(owner, list(requests.values()))
    if len(json.dumps(sources, ensure_ascii=False)) > 64000:
        return {**pack, "reason": "source_size_limit"}
    return {**pack, "status": "available", "sources": sources}


def _merge_standard_hits(groups, request):
    """Compare bounded provider lists with one lexical scale, then provider rank."""
    from app.ndt.json_utils import canonical_json_hash
    from deerflow.knowledge.sqlite_index import _lexical_scorer, _query_terms

    score = _lexical_scorer(request.query, _query_terms(request.query))
    ranked, seen = [], set()
    for provider, hits in enumerate(groups):
        for rank, hit in enumerate(hits):
            identity = canonical_json_hash(hit["reference"])
            if identity in seen:
                continue
            seen.add(identity)
            heading = " ".join([hit.get("metadata", {}).get("title", ""),
                                *hit.get("location", {}).get("heading_path", [])])
            lexical = score(hit.get("content", ""), heading)
            if hit.get("route") == "corpus_keyword":
                # The authorized model excerpt may not contain the matched terms.
                lexical = max(lexical, hit["score"])
            ranked.append((-lexical, rank, provider, hit))
    if sum(bool(hits) for hits in groups) > 1:
        ranked.sort(key=lambda row: row[:3])
    return [row[3] for row in ranked[:request.limit]]


def standard_search_revision(owner: str, scope: str) -> str | None:
    from app.ndt.json_utils import canonical_json_hash
    from app.ndt.kb.corpus_versions import select_corpus
    from app.ndt.kb.service import StandardsService

    try:
        service = LibraryService(owner, scope)
        library = service.store.state()
        legacy = StandardsService(owner=owner, scope=scope).store.state()
        corpus = select_corpus(service.root) if scope == "public" else None
    except (OSError, sqlite3.Error, ValueError):
        return None
    # The library catalog revision also changes on a public corpus switch or access policy change.
    return canonical_json_hash([library, legacy, corpus])


def general_search_revision(owner: str, scope: str) -> str | None:
    from app.ndt.json_utils import canonical_json_hash

    try:
        return canonical_json_hash(LibraryService(owner, scope).store.state())
    except (OSError, sqlite3.Error, ValueError):
        return None


def _source_status(generation, hits, strategy, error=None):
    return {"status": "failed" if error else "not_configured" if generation is None else "available" if hits else "empty",
            "strategy": strategy, **({"error_code": error} if error else {})}


def standard_search(owner: str, scope: str, request: StandardsLookup) -> dict:
    from app.ndt.kb.corpus_retrieval import CONTEXTUAL_INDEX_ENV, SHA256, search_corpus
    from app.ndt.kb.corpus_store import CorpusLibrary

    if request.vector_profile == "contextual" and scope != "public":
        raise ValueError("试用向量索引仅用于公共迁移标准库")
    effectivity_query = bool(_EFFECTIVITY_QUERY.search(request.query))
    if "statuses" not in request.model_fields_set and not (request.valid_on or effectivity_query):
        request = request.model_copy(update={"statuses": ["current", "unknown"]})
    started = time.perf_counter()
    library = LibraryService(owner, scope)
    natural_trial = (scope == "public" and os.environ.get(NATURAL_TRIAL_ENV) == "1"
                     and request.strategy == "auto" and bool(request.query)
                     and not any((request.standard_number, request.edition, request.method, request.clause_number, request.valid_on))
                     and "unknown" in request.statuses and not effectivity_query)
    if natural_trial and SHA256.fullmatch(os.environ.get(CONTEXTUAL_INDEX_ENV, "").strip().lower()):
        from app.ndt.kb.access_sop import access_sop

        trial_request = request.model_copy(update={"strategy": "hybrid", "vector_profile": "contextual"})
        diagnostics = {}
        try:
            with library.store.connect(readonly=True) as db:
                generation, trial_hits = search_corpus(library.root, trial_request,
                    lambda doc, digest: CorpusLibrary.corpus_access(doc, "external_model", db=db, digest=digest), diagnostics=diagnostics,
                    rank_natural_evidence=True)
            healthy = {"corpus_semantic_no_candidates", "corpus_semantic_query_outside_vocabulary",
                       "corpus_no_supported_unscoped_candidates"}
            if generation is not None and set(diagnostics.get("warnings", [])) <= healthy:
                diagnostics["natural_trial"] = True
                for hit in trial_hits:
                    library.grant(LibraryReference.model_validate(hit["reference"]))
                    library.grant_continuations(hit)
                return {"results": trial_hits, "count": len(trial_hits), "limit": request.limit,
                        "status": "ok" if trial_hits else "insufficient_evidence", "warnings": [],
                         "statuses": request.statuses,
                        "corpus_generation": generation, "corpus_retrieval": diagnostics,
                        "source_statuses": {"corpus": _source_status(generation, trial_hits, diagnostics.get("strategy_used", "hybrid"))},
                        "access_sop": access_sop(["rag"] if trial_hits else []),
                        "elapsed_ms": round((time.perf_counter() - started) * 1000)}
        except (OSError, sqlite3.Error, ValueError):
            pass
    filters = request.model_dump(exclude={"method", "query", "valid_on", "strategy", "vector_profile", "goal_id"})
    query = request.query or request.standard_number or request.method
    result = library.search(
        LibrarySearch(query=query, document_type="standard", valid_on=request.valid_on.isoformat() if request.valid_on else None,
                      strategy=request.strategy, **filters),
        purpose="external_model", standard_method=request.method, standard_sources_only=True,
    )
    if natural_trial:
        result["warnings"].append("corpus_natural_trial_unavailable")
    groups = [result["results"]]
    result["source_statuses"] = {"library": _source_status(result.get("generation"), groups[0], result.get("strategy", request.strategy))}
    if scope == "public":
        diagnostics = {}
        try:
            with library.store.connect(readonly=True) as db:
                generation, migrated = search_corpus(library.root, request,
                    lambda doc, digest: CorpusLibrary.corpus_access(doc, "external_model", db=db, digest=digest), diagnostics=diagnostics)
        except (OSError, sqlite3.Error, ValueError):
            generation, migrated = None, []
            result["warnings"].append("standards_corpus_unavailable")
        result["corpus_generation"] = generation
        if diagnostics:
            result["corpus_retrieval"] = diagnostics
        groups.append(migrated)
        result["source_statuses"]["corpus"] = _source_status(generation, migrated, diagnostics.get("strategy_used", "unavailable"),
            "standards_corpus_unavailable" if "standards_corpus_unavailable" in result["warnings"] else None)
    if not request.method or normalize_test_method(request.method) == "IMPACT_ECHO":
        retained = search_standards(owner, StandardsSearch(
            query=request.query or request.standard_number or request.method, scope=scope, valid_on=request.valid_on,
            purpose="external_model", **filters,
        ), keyword_only=request.strategy == "keyword", include_corpus=False)
        result["legacy_generation"] = retained["generations"].get(scope)
        groups.append(retained["results"])
        result["source_statuses"]["legacy"] = _source_status(result["legacy_generation"], retained["results"],
            "keyword" if request.strategy == "keyword" else "hybrid")
    hits = _merge_standard_hits(groups, request)
    for hit in hits:
        reference_type = LibraryReference if hit["reference"].get("schema_version") == "ndt-library-v2" else EvidenceRef
        library.grant(reference_type.model_validate(hit["reference"]))
        library.grant_continuations(hit)
    result.update(results=hits, count=len(hits), status="ok" if hits else "insufficient_evidence", statuses=request.statuses,
                  elapsed_ms=round((time.perf_counter() - started) * 1000))
    return result


async def standard_search_candidates(owner: str, scope: str, request: StandardsLookup | StandardSearchPage) -> dict:
    from app.ndt.kb.search_results import freeze_search, read_search_page

    if isinstance(request, StandardSearchPage):
        return await read_search_page(owner, scope, request)
    revision = await asyncio.to_thread(standard_search_revision, owner, scope)
    result = await asyncio.to_thread(standard_search, owner, scope, request)
    return await freeze_search(owner, scope, request, result, revision)


def search(owner: str, scope: str, request: GeneralKnowledgeSearch | LibrarySearch) -> dict:
    started = time.perf_counter()
    library = LibraryService(owner, scope)
    if isinstance(request, GeneralKnowledgeSearch):
        request = LibrarySearch.model_validate(request.model_dump(exclude_unset=True))
    if request.document_type == "standard" or any((request.standard_number, request.clause_number, request.valid_on)):
        tool = f"search_{scope}_standards"
        return {"results": [], "count": 0, "status": "insufficient_evidence", "generation": None,
                "warnings": [f"请使用 {tool} 检索标准规程"]}
    result = library.search(request, purpose="external_model", exclude_standards=True)
    usage = result.setdefault("usage", {})
    usage.update(library_ms=result.get("elapsed_ms", 0), legacy_standards_ms=0, legacy_materials_ms=0)
    # Apply the effective snapshot Top-K to both library and retained sources.
    request = request.model_copy(update={"limit": result.get("limit", request.limit)})
    if (request.strategy != "wiki" and len(result["results"]) < request.limit
            and request.document_type in {None, "reference"}
            and not any((request.document_ids, request.standard_number, request.clause_number, request.edition, request.valid_on))):
        legacy_started = time.perf_counter()
        result["results"] = (result["results"] + _legacy_materials(owner, scope, request))[:request.limit]
        result["count"] = len(result["results"])
        result["status"] = "ok" if result["count"] else "insufficient_evidence"
        usage["legacy_materials_ms"] = round((time.perf_counter() - legacy_started) * 1000, 2)
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000)
    from app.ndt.kb.access_sop import access_sop
    result["access_sop"] = access_sop(hit.get("metadata", {}).get("method", "chunks") for hit in result["results"])
    logging.getLogger(__name__).info("Knowledge tool timing total_ms=%s library_ms=%s standards_ms=%s materials_ms=%s",
        result["elapsed_ms"], usage["library_ms"], usage["legacy_standards_ms"], usage["legacy_materials_ms"])
    return result


class StandaloneKnowledgeGuard(AgentMiddleware):
    """Fail closed before reusing evidence in a projectless conversation."""
    def __init__(self, thread_id):
        super().__init__()
        self.thread_id = thread_id

    async def abefore_model(self, state, runtime):
        await self.revalidate_evidence()

    async def revalidate_evidence(self):
        from app.ndt.kb.retrieval import read_evidence_batch
        from app.ndt.kb.schemas import EvidenceRead
        from deerflow.runtime.user_context import require_current_user
        owner = str(require_current_user().id)

        def check():
            observations = []
            for scope in ("private", "public"):
                service = LibraryService(owner, scope)
                with service.db() as db:
                    rows = db.execute("SELECT payload FROM library_events WHERE actor=? AND json_extract(payload,'$.thread_id')=?", (owner, self.thread_id)).fetchall()
                for row in rows:
                    observations.extend(json.loads(row[0]).get("observations", []))
            try:
                references = {json.dumps(item["reference"], sort_keys=True): item["reference"] for item in observations}
                evidence = read_evidence_batch(owner, [EvidenceRead(reference=ref, purpose="external_model") for ref in references.values()])
                checked = dict(zip(references, evidence, strict=True))
                for observation in observations:
                    key = json.dumps(observation["reference"], sort_keys=True)
                    current = checked[key]
                    if (current["current_status"] != observation["current_status"]
                            or observation.get("access_sha256") and observation["access_sha256"] != current.get("access_sha256")):
                        raise PermissionError("证据状态已变化")
            except (OSError, ValueError, KeyError, PermissionError) as exc:
                raise PermissionError("本对话的证据许可、版本状态或原文已变化。请新建对话重新检索。") from exc
        await asyncio.to_thread(check)


async def _traced_read(operation, runtime, read):
    """Standalone reads have no project action row, but use the same delegation ledger."""
    from app.ndt.delegation import trace_from_runtime
    from app.ndt.json_utils import canonical_json_hash

    trace = trace_from_runtime(runtime)
    if trace is None:
        return await read
    started = time.monotonic()
    state, error = "failed", "knowledge_read_failed"
    try:
        result = await read
        if result.get("status") == "blocked":
            state, error = "blocked", result.get("reason")
        else:
            state, error = "succeeded", None
        return result
    finally:
        trace.record(action_id=canonical_json_hash([trace.delegation_id, runtime.tool_call_id, operation]),
                     operation=operation, state=state, error_code=error, references={},
                     elapsed_ms=int((time.monotonic() - started) * 1000))


def standalone_tools(thread_id=""):
    """Read-only tools for authenticated conversations without a project."""
    from langchain.tools import ToolRuntime
    from langchain_core.tools import StructuredTool

    from app.ndt.kb.retrieval import read_evidence
    from app.ndt.kb.schemas import EvidenceRead, MaterialReference
    from deerflow.runtime.user_context import require_current_user

    def make(operation):
        scope = "public" if "public" in operation else "private"

        async def audit(owner, hits):
            observations = [{key: hit[key] for key in ("reference", "current_status", "access_sha256") if key in hit} for hit in hits]
            await asyncio.to_thread(LibraryService(owner, scope).event, operation, {"thread_id": thread_id, "observations": observations})

        async def run_search(function, search_request):
            from app.ndt.kb.search_results import SearchPageUnavailable

            owner = str(require_current_user().id)
            try:
                result = (await standard_search_candidates(owner, scope, search_request) if operation in STANDARD_SEARCH_OPERATIONS
                          else await asyncio.to_thread(function, owner, scope, search_request))
            except SearchPageUnavailable as exc:
                return exc.data
            await audit(owner, result["results"])
            return project_standard_search_result(result) if operation in STANDARD_SEARCH_OPERATIONS else result

        async def run_read(reference, include=(), image_key=None, applicability=None):
            owner = str(require_current_user().id)
            if isinstance(reference, ToolLibraryReference):
                reference = reference.bind(owner)
            if reference.scope != scope:
                raise PermissionError("Evidence scope mismatch")
            if operation in STANDARD_READ_OPERATIONS:
                result = await asyncio.to_thread(read_standard_evidence, owner, reference, include=include,
                                                 image_key=image_key, applicability=applicability)
            else:
                result = await asyncio.to_thread(
                    read_evidence, owner, EvidenceRead(reference=reference, purpose="external_model"), source_type="general",
                )
            await audit(owner, standard_observations(result))
            return result

        if operation in STANDARD_SEARCH_OPERATIONS:
            async def invoke(search_request: StandardsLookup | StandardSearchPage, runtime: ToolRuntime = None):
                return await _traced_read(operation, runtime, run_search(standard_search, search_request))
            description = ("Search standards by number, edition, test method and clause in this fixed scope. "
                           "Returns a bounded set of candidate previews. Read selected references before citing; "
                           "Use {cursor: next_cursor} in the same search tool to continue this finite recall. "
                           "A multi-goal worker must specify goal_id on new queries. Pagination unavailable requires a fresh narrower query.")
        elif operation in STANDARD_READ_OPERATIONS:
            async def invoke(reference: EvidenceRef | ToolLibraryReference,
                             include: Annotated[list[StandardSupplement], Field(max_length=5)] | None = None,
                             image_key: StandardImageKey | None = None,
                             applicability: StandardApplicabilityRequest | None = None, runtime: ToolRuntime = None):
                return await _traced_read(operation, runtime, run_read(reference, include or (), image_key, applicability))
            description = (
                "Read an authorized standards excerpt from the exact reference. "
                "Use applicability to check known facts against quoted conditions from a prior read."
            )
        elif operation.startswith("search_"):
            async def invoke(search_request: GeneralKnowledgeSearch, runtime: ToolRuntime = None):
                return await _traced_read(operation, runtime, run_search(search, search_request))
            description = "Search templates and reference material in this fixed scope."
        else:
            async def invoke(reference: ToolLibraryReference | MaterialReference, runtime: ToolRuntime = None):
                return await _traced_read(operation, runtime, run_read(reference))
            description = "Read authorized template or reference material. Copy the exact reference from general knowledge search or navigation."
        return StructuredTool.from_function(name=operation, coroutine=invoke, description=description)
    return [make(operation) for operation in sorted(KNOWLEDGE_OPERATIONS)]
