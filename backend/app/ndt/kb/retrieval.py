"""Authorized retrieval over retained Knowledge generations; no model calls."""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from typing import Literal

from pydantic import Field

from app.ndt.kb.schemas import EvidenceRead, EvidenceRef, StandardsLookup, StandardsSearch, StrictModel
from app.ndt.kb.service import StandardsService
from deerflow.config import get_app_config
from deerflow.knowledge.schemas import KnowledgeIndexSearchRequest
from deerflow.knowledge.sqlite_index import KnowledgeIndexCandidate, search_sqlite_knowledge_index_candidates
from deerflow.knowledge.storage import _score_index_entry, _score_index_entry_semantic

_STANDARD_DASHES = str.maketrans("‐‑‒–—−", "------")


class RetrievalConfig(StrictModel):
    enabled: bool = True
    ranking: bool = True
    semantic_weight: float = Field(default=12.0, ge=0, le=50)

    @classmethod
    def from_environment(cls):
        return cls.model_validate({name: os.environ[env] for name, env in (("enabled", "NDT_SEARCH_ENABLED"), ("ranking", "NDT_SEARCH_RANKING"), ("semantic_weight", "NDT_SEARCH_SEMANTIC_WEIGHT")) if env in os.environ})


def normalize_number(value: str) -> str:
    """Normalize typography only: 1.1, 1.10 and distinct editions stay distinct."""
    return "".join(unicodedata.normalize("NFKC", value).upper().split())


def normalize_test_method(value: str) -> str:
    method = normalize_number(value)
    return "IMPACT_ECHO" if method in {"冲击回波", "冲击回波法"} else method


def normalize_standard_edition(value: str) -> str:
    normalized = normalize_number(value)
    match = re.fullmatch(r"([0-9]{4})(?:年)?版", normalized)
    return match[1] if match else normalized


def standard_number_aliases(number: str, edition: str) -> set[str]:
    normalized = normalize_number(number).translate(_STANDARD_DASHES)
    year = normalize_standard_edition(edition)
    aliases = {normalized}
    if re.fullmatch(r"[0-9]{4}", year):
        suffix = re.search(r"[-:]([0-9]{4})$", normalized)
        if suffix is None or suffix[1] == year:
            base = normalized[:suffix.start()] if suffix else normalized
            aliases.update((base, f"{base}-{year}", f"{base}:{year}"))
    # Only collapse the documented slash shorthand for the GB/T family.
    for alias in tuple(aliases):
        if re.match(r"GB/T[0-9]", alias):
            aliases.add(alias.replace("GB/T", "GBT", 1))
        elif re.match(r"GBT[0-9]", alias):
            aliases.add(alias.replace("GBT", "GB/T", 1))
    return aliases


def evidence_reference(service: StandardsService, generation: str, entry) -> EvidenceRef:
    metadata = entry.metadata["ndt"]
    return EvidenceRef(scope=service.scope, generation=generation, clause_id=entry.index_id, **{key: metadata[key] for key in ("standard_id", "source_sha256", "content_sha256")})


def read_evidence(owner: str, request: EvidenceRead, *, source_type: Literal["general", "standard"] | None = None) -> dict:
    reference = request.reference
    if reference.schema_version == "ndt-material-v1":
        from app.ndt.kb.runtime import read_material
        if source_type == "standard":
            raise PermissionError("此引用不是标准规程正文")
        return read_material(owner, reference)
    if reference.schema_version == "ndt-library-v2":
        from app.ndt.kb.library import LibraryService
        return LibraryService(owner, reference.scope).read(reference, purpose=request.purpose, source_type=source_type)
    if source_type == "general":
        from app.ndt.kb.library import StandardReferenceRequiresDedicatedTool
        raise StandardReferenceRequiresDedicatedTool(reference.scope)
    service = StandardsService(owner=owner, scope=reference.scope)
    result = service.read_clause(reference.clause_id, reference.generation, purpose=request.purpose)
    if any(result["metadata"][key] != getattr(reference, key) for key in ("standard_id", "source_sha256", "content_sha256")):
        raise KeyError("Evidence reference mismatch")
    current = service.current_status(result["metadata"])
    warnings = []
    if current["status"] != result["metadata"]["status"]:
        warnings.append("standard_status_changed")
    if current["status"] != "current":
        warnings.append("standard_not_verified_current")
    return {**result, "reference": reference.model_dump(), "current_status": current, "warnings": warnings}


def read_evidence_batch(owner: str, requests: list[EvidenceRead]) -> list[dict]:
    """Share only immutable snapshot verification within this call, never policy results."""
    from app.ndt.kb.library import LibraryService
    groups = {}
    results = [None] * len(requests)
    for index, request in enumerate(requests):
        if request.reference.schema_version == "ndt-library-v2":
            groups.setdefault((request.reference.scope, request.purpose), []).append((index, request.reference))
        else:
            results[index] = read_evidence(owner, request)
    for (scope, purpose), items in groups.items():
        values = LibraryService(owner, scope).read_many([ref for _, ref in items], purpose=purpose)
        for (index, _), value in zip(items, values, strict=True):
            results[index] = value
    return results


def _matches(metadata: dict, status: dict, request: StandardsSearch, exact_number: str | None) -> bool:
    if exact_number is not None and normalize_number(exact_number) not in standard_number_aliases(metadata["standard_number"], metadata["edition"]):
        return False
    if request.edition is not None and normalize_standard_edition(metadata["edition"]) != normalize_standard_edition(request.edition):
        return False
    if request.clause_number is not None and normalize_number(metadata.get("number") or "") != normalize_number(request.clause_number):
        return False
    if metadata["method"] != request.method or status["status"] not in request.statuses:
        return False
    for field in ("structures", "regions"):
        expected = getattr(request, field)
        if expected and not set(expected).intersection(metadata.get(field, [])):
            return False
    if request.valid_on:
        target = request.valid_on.isoformat()
        if not metadata.get("effective_on") or metadata["effective_on"] > target:
            return False
        if metadata.get("valid_until") and metadata["valid_until"] < target:
            return False
    return True


def search_standards(
    owner: str, request: StandardsSearch, *, config: RetrievalConfig | None = None, keyword_only=False,
    include_corpus=True,
) -> dict:
    config = config or RetrievalConfig.from_environment()
    if not config.enabled:
        raise PermissionError("NDT retrieval is disabled")
    scopes = ("private", "public") if request.scope == "auto" else (request.scope,)
    ranked = []
    generations = {}
    warnings = []
    snapshots = []
    for scope in scopes:
        service = StandardsService(owner=owner, scope=scope)
        generation, entries = service.store.entries(request.generation)
        generations[scope] = generation
        if generation is not None:
            snapshots.append((service, generation, entries))
    # Resolve a number-only query once across both authorized roots, so an
    # exact private match cannot trigger fuzzy public matches (or vice versa).
    exact_number = request.standard_number or next(
        (
            request.query
            for _, _, entries in snapshots
            for entry in entries
            if entry.document_type == "ndt_standard" and normalize_number(request.query) in standard_number_aliases(
                entry.metadata["ndt"]["standard_number"], entry.metadata["ndt"]["edition"])
        ),
        None,
    )
    for service, generation, entries in snapshots:
        # ACL roots are selected before metadata or body candidates are read.
        # ponytail: scan metadata once per generation; add a policy-aware SQL
        # catalog only if U07 proves this linear scan is a capacity bottleneck.
        policies = {entry.index_id: (service._license(entry.metadata["ndt"]), service.current_status(entry.metadata["ndt"])) for entry in entries if entry.document_type == "ndt_standard"}
        eligible = {}
        for entry in entries:
            if entry.entry_type != "section":
                continue
            metadata = entry.metadata["ndt"]
            license, status = policies[metadata["standard_id"]]
            if license.store_full_text and getattr(license, request.purpose) and _matches(metadata, status, request, exact_number):
                eligible[entry.index_id] = entry
        if not eligible:
            continue
        query = "" if exact_number and normalize_number(request.query) == normalize_number(exact_number) else request.query
        search = KnowledgeIndexSearchRequest(query=query, limit=request.limit, search_mode="keyword" if keyword_only else "hybrid",
                                             entry_types=["section"], semantic_weight=config.semantic_weight)
        try:
            candidates = search_sqlite_knowledge_index_candidates(search, root=service.store.directory(generation), readonly=True, allowed_index_ids=set(eligible))
        except sqlite3.Error:
            candidates = None
        if candidates is None:
            warnings.append("sqlite_unavailable_using_pinned_json")
            candidates = [KnowledgeIndexCandidate(entry=entry, content_text=(service.store.directory(generation) / entry.file_path).read_text(encoding="utf-8")) for entry in eligible.values()]
        for candidate in candidates:
            if candidate.entry.index_id not in eligible:
                continue
            lexical, _ = _score_index_entry(candidate.entry, query, content=candidate.content_text)
            semantic = 0
            if not keyword_only and query:
                semantic = candidate.semantic_score or _score_index_entry_semantic(candidate.entry, query, content=candidate.content_text)
                if semantic <= get_app_config().knowledge_retrieval.semantic_min_similarity:
                    semantic = 0
            if query and lexical <= 0 and semantic <= 0:
                continue
            score = lexical + semantic * config.semantic_weight
            ref = evidence_reference(service, generation, candidate.entry)
            ranked.append((score, ref, candidate.entry.metadata["ndt"]))
    if config.ranking:
        ranked.sort(key=lambda item: (-item[0], item[1].scope, item[2]["standard_id"], item[2]["ordinal"], item[2]["part"]))
    results = []
    for score, ref, _ in ranked:
        # Recheck current authorization after ranking too (including revocation).
        try:
            evidence = read_evidence(owner, EvidenceRead(reference=ref, purpose=request.purpose))
        except PermissionError:
            continue
        if evidence["current_status"]["status"] not in request.statuses:
            continue
        results.append({"score": score, **evidence})
        if len(results) == request.limit:
            break
    if include_corpus and request.scope != "private" and not (request.generation or request.structures or request.regions):
        from app.ndt.kb.corpus_store import CorpusLibrary

        fields = request.model_dump(include={"query", "standard_number", "edition", "clause_number", "statuses", "valid_on", "limit"})
        if "method" in request.model_fields_set:
            fields["method"] = request.method
        diagnostics = {}
        generation, hits = CorpusLibrary(owner).search(
            StandardsLookup(**fields), purpose=request.purpose, diagnostics=diagnostics,
        )
        if generation is not None:
            generations["public_corpus"] = generation
            results = (hits + results)[:request.limit]
            warnings.extend(diagnostics.get("warnings", []))
    versions = {}
    for result in results:
        meta = result["metadata"]
        versions.setdefault(normalize_number(meta["standard_number"]), set()).add(meta["edition"])
    if any(len(editions) > 1 for editions in versions.values()):
        warnings.append("multiple_editions_require_review")
    return {
        "schema_version": "ndt-evidence-pack-v1",
        "generations": generations,
        "config": config.model_dump(),
        "results": results,
        "count": len(results),
        "warnings": sorted(set(warnings + [warning for result in results for warning in result["warnings"]])),
        "answer": {
            "status": "evidence_available" if results else "insufficient_evidence",
            "standard_facts": [{"reference": result["reference"], "quote": result["content"]} for result in results],
            "engineering_interpretation": [],
            "applicability": {"method": request.method, "structures": request.structures, "regions": request.regions, "valid_on": request.valid_on.isoformat() if request.valid_on else None},
            "uncertainty": ["检索片段不等于工程结论；需核对适用条件与完整条款。"] if results else ["没有符合权限和筛选条件的证据，无法回答；请补充标准号、版本或授权资料。"],
        },
    }
