"""Claim bindings and bounded review of evidence already read by a worker."""

import asyncio
import base64
import copy
import hashlib
import json
import sqlite3
import threading
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import BaseModel, ConfigDict, Field

from app.ndt.delegation import delegation_effect_unknown, delegation_rejection
from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.access_sop import STANDARD_READ_OPERATIONS, STANDARD_SEARCH_OPERATIONS


class ClaimSource(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source_call_id: str = Field(min_length=1, max_length=250, description="Copy source_call_id from the successful original read result body, e.g. source_1. It binds only that result's content, not related/context clauses. Read a related clause's own reference to obtain its own ID. Do not invent an ID.")
    quote: str = Field(min_length=1, max_length=2000, description="Exact contiguous excerpt from the content bound to this source_call_id. Related/context excerpts require their own original read and source_call_id.")


class KnowledgeClaim(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    statement: str = Field(min_length=1, max_length=1000)
    sources: list[ClaimSource] = Field(min_length=1, max_length=4)
    limitations: str = Field(default="", max_length=1000)
    graph_search_call_id: str | None = Field(default=None, max_length=250)
    graph_hit_index: int = Field(default=0, ge=0, le=19)


class WikiNavigation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    page_source_call_id: str = Field(min_length=1, max_length=250)
    linked_source_call_id: str = Field(min_length=1, max_length=250)


def project_search_messages(messages):
    """Preview generated candidates; expose full navigation on page reads."""
    projected = []
    for message in messages:
        if isinstance(message, ToolMessage) and message.name in {"search_private_knowledge", "search_public_knowledge"} and isinstance(message.content, str):
            try:
                payload = json.loads(message.content)
                data = payload.get("data", payload)
                changed = False
                for hit in data.get("results", []):
                    if hit.get("kind") != "llm_wiki_summary":
                        continue
                    text, wiki = hit.get("content", ""), hit.get("wiki", {})
                    hit["content"] = text[:400]
                    hit["preview"] = {"truncated": len(text) > 400, "full_page_read_required": True}
                    hit["wiki"] = {"title": wiki.get("title"), "source_count": len(wiki.get("sources", [])),
                        "link_count": len(wiki.get("links", [])), "note": "读取本条 reference 对应的完整主题页后，取得 wiki.links 及 wiki.sources 原样引用；此处仅为候选预览。"}
                    changed = True
                if changed:
                    message = message.model_copy(update={"content": json.dumps(payload, ensure_ascii=False)})
            except (ValueError, TypeError, AttributeError):
                pass
        projected.append(message)
    return projected


class KnowledgeSearchContextMiddleware(AgentMiddleware):
    def __init__(self, *, standard_image_budget=None):
        super().__init__()
        self.standard_image_budget = standard_image_budget

    async def awrap_model_call(self, request, handler):
        messages = project_search_messages(request.messages)
        await self._project_standard_image(request, messages)
        return await handler(request.override(messages=messages))

    async def _project_standard_image(self, request, messages):
        from app.ndt.kb.runtime import read_standard_image
        from app.ndt.kb.schemas import LibraryReference
        from deerflow.agents.context_budget import context_budget
        from deerflow.runtime.user_context import require_current_user

        # Replay only the image explicitly selected by the most recent tool batch.
        anchor = next((i for i in range(len(messages) - 1, -1, -1)
                       if isinstance(messages[i], (AIMessage, HumanMessage))), -1)
        if anchor < 0 or not isinstance(messages[anchor], AIMessage):
            return
        calls = {call["id"]: call for call in messages[anchor].tool_calls
                 if call["name"] in STANDARD_READ_OPERATIONS and call["args"].get("image_key")}
        if not calls:
            return
        image_added = False
        for index in range(len(messages) - 1, anchor, -1):
            message = messages[index]
            if not isinstance(message, ToolMessage) or message.status == "error":
                continue
            call = calls.get(message.tool_call_id)
            if not call or message.name != call["name"] or message.name != "read_public_standard":
                continue
            try:
                payload = json.loads(message.content)
                if payload.get("state") not in {None, "succeeded"}:
                    continue
                data = payload.get("data", payload)
                image = data.get("selected_image") if isinstance(data, dict) else None
                if not isinstance(image, dict) or image.get("image_key") != call["args"]["image_key"]:
                    continue
                reference = LibraryReference.model_validate(data["reference"])
                args = call["args"]["reference"]
                if reference != LibraryReference.model_validate({"owner": "", **args}):
                    continue
            except (AttributeError, KeyError, TypeError, ValueError):
                continue

            image_message = None
            if self.standard_image_budget is None:
                image["presentation"] = "model_without_vision"
            elif image_added:
                image["presentation"] = "one_image_per_model_request"
            else:
                try:
                    owner = str(require_current_user().id)
                    content, _ = await asyncio.to_thread(read_standard_image, owner, reference, image["image_key"],
                                                          purpose="external_model")
                    encoded = base64.b64encode(content).decode("ascii")
                    image_message = HumanMessage(name="standard_image", content=[
                        {"type": "text", "text": "上一条标准读取所选图片。以返回的页码和定位为准。"},
                        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}},
                    ])
                    image["presentation"] = "attached"
                except (OSError, sqlite3.Error, KeyError, ValueError):
                    image["presentation"] = "image_unavailable"
            messages[index] = message.model_copy(update={"content": json.dumps(payload, ensure_ascii=False)})
            if image_message is not None:
                try:
                    budget = context_budget(request.model, self.standard_image_budget, [*messages, image_message],
                                            request.system_message, request.tools)
                    if budget["used_tokens"] <= budget["input_limit"]:
                        messages.append(image_message)
                        image_added = True
                    else:
                        image["presentation"] = "image_exceeds_input_budget"
                except (TypeError, ValueError):
                    image["presentation"] = "image_input_unavailable"
                messages[index] = message.model_copy(update={"content": json.dumps(payload, ensure_ascii=False)})


def knowledge_search_key(call):
    name, args = call["name"], call.get("args") or {}
    if name == "ndt_action":
        args = args.get("action") or {}
        name = args.get("operation")
    if name not in {"search_public_knowledge", "search_private_knowledge"} | STANDARD_SEARCH_OPERATIONS:
        return None
    search = args.get("search") or args.get("search_request") or {}
    if not isinstance(search, dict):
        return None
    document_ids = search.get("document_ids") or []
    if not isinstance(document_ids, list) or not all(isinstance(item, str) for item in document_ids):
        return None
    target = [name, search.get("standard_number"), search.get("edition"),
              sorted(document_ids), search.get("document_type")]
    if name in STANDARD_SEARCH_OPERATIONS:
        statuses = search.get("statuses", ["current"])
        if not isinstance(statuses, list) or not all(isinstance(item, str) for item in statuses):
            return None
        target.extend((search.get("method"), search.get("clause_number"),
                       sorted(statuses), search.get("valid_on")))
    return {"target": canonical_json_hash(target), "query": canonical_json_hash(search)}


def knowledge_search_stop(info, call):
    key = knowledge_search_key(call)
    if key is None:
        return None
    history = [row for row in info.get("knowledge_queries", {}).values() if row["target"] == key["target"]]
    if any(row["query"] == key["query"] and row["empty"] for row in history):
        return "相同条件已检索且无结果，未重复查询。仅为原任务的具体缺口调整关键词、范围或检索策略；没有可行新方法时交付已有资料及缺口。"
    return None


def _content_hash(source):
    return hashlib.sha256(source["content"].encode("utf-8")).hexdigest()


def record_knowledge_result(info, call, result):
    """Store immutable references and hashes, never another copy of raw text."""
    from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS

    if getattr(result, "status", None) == "error":
        return {}

    name, args = call["name"], call.get("args") or {}
    if name == "ndt_action":
        args = args.get("action") or {}
        name = args.get("operation")
    if name not in KNOWLEDGE_OPERATIONS | {"evidence", "materials_read"}:
        return {}
    try:
        data = json.loads(result.content)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    if "state" in data:
        data = data.get("data") or {}
    if not isinstance(data, dict):
        return {}
    if name.startswith("search_"):
        hits = data.get("results", [])
        if isinstance(data.get("results"), list) and (key := knowledge_search_key(call)):
            info.setdefault("knowledge_queries", {})[call["id"]] = {**key, "empty": not hits}
        search = args.get("search") or args.get("search_request") or {}
        if search.get("strategy") == "wiki" and hits:
            info["wiki_search_used"] = True
        if search.get("strategy") == "graph" and any(hit.get("citation_path") for hit in hits):
            info.setdefault("graph_searches", {})[call["id"]] = True
        info["knowledge_search_hits"] = info.get("knowledge_search_hits", False) or bool(hits)
        info.setdefault("knowledge_paths", {})[call["id"]] = [hit.get("citation_path", []) for hit in hits]
        aliases = info.setdefault("knowledge_search_aliases", {})
        alias = next((key for key, value in aliases.items() if value == call["id"]), None) or f"search_{len(aliases) + 1}"
        aliases[alias] = call["id"]
        return {"graph_search_call_id": alias}
    elif isinstance(data.get("reference"), dict) and isinstance(data.get("content"), str):
        info.setdefault("knowledge_reads", {})[call["id"]] = {
            "reference": data["reference"], "content_hash": _content_hash(data),
            "kind": data.get("kind") or data.get("metadata", {}).get("kind"),
            "wiki_links": [item["reference"] for item in data.get("wiki", {}).get("links", []) if item.get("reference")],
            "wiki_sources": [item["reference"] for item in data.get("wiki", {}).get("sources", []) if item.get("reference")],
        }
        aliases = info.setdefault("knowledge_read_aliases", {})
        alias = next((key for key, value in aliases.items() if value == call["id"]), None) or f"source_{len(aliases) + 1}"
        aliases[alias] = call["id"]
        return {"source_call_id": alias}
    return {}


def annotate_knowledge_result(result, identifiers):
    if not identifiers:
        return result
    payload = json.loads(result.content)
    target = payload["data"] if "state" in payload else payload
    target.update(identifiers)
    if "graph_search_call_id" in identifiers:
        target["citation_status"] = "candidates_only; read each selected reference to obtain its own source_call_id before citing"
        for hit in target.get("results", []):
            hit["read_required_for_citation"] = True
    if "source_call_id" in identifiers:
        target["source_call_id_scope"] = "content_only; related.context clauses require their own read and source_call_id"
        for context in (target.get("related") or {}).get("context", []):
            # Context is navigation until separately read and bound to its own ID.
            # Exposing unbound original text here invites cross-clause citations.
            context.pop("content", None)
            context["read_required_for_citation"] = True
    return result.model_copy(update={"content": json.dumps(payload, ensure_ascii=False)})


def validate_claims(owner, claims, observations, *, complete, wiki_navigation=(), wiki_navigation_not_needed_reason=""):
    """Prove exact read/quote bindings; semantic support remains lead review."""
    from app.ndt.kb.retrieval import read_evidence_batch
    from app.ndt.kb.schemas import EvidenceRead

    reads = observations.get("knowledge_reads", {})
    wiki_pages = [value for value in reads.values() if value.get("kind") == "llm_wiki_summary"]
    if complete and observations.get("wiki_search_used"):
        if not wiki_pages:
            return {"status": "rejected", "issues": ["wiki_page_required: Wiki 检索后须实际读取选中的主题页，不能以搜索摘要或出处原文代替页面读取。关联阅读还须读取 wiki.links 中的页面并提交 wiki_navigation。"]}
        originals = {canonical_json_hash(value["reference"]) for value in reads.values() if value.get("kind") != "llm_wiki_summary"}
        missing = [call_id for call_id, page in reads.items() if page.get("kind") == "llm_wiki_summary"
            and not any(canonical_json_hash(ref) in originals for ref in page.get("wiki_sources", []))]
        if missing:
            aliases = observations.get("knowledge_read_aliases", {})
            return {"status": "rejected", "issues": ["wiki_original_required: 每个已打开的主题页及关联页均须原样读取其 wiki.sources 中至少一条出处原文，不能以其他页面出处代替。"],
                "pages_needing_original": [next((alias for alias, actual in aliases.items() if actual == call_id), call_id) for call_id in missing]}
        if not wiki_navigation and not wiki_navigation_not_needed_reason.strip():
            return {"status": "rejected", "issues": ["wiki_navigation_required_or_explained: 提交实际关联页导航；仅当原任务确实不需要关联阅读时才说明不需要的理由，不能省略用户明确要求的关联页。"]}
    if complete and not claims and (reads or observations.get("knowledge_search_hits")):
        return {"status": "rejected", "issues": ["knowledge_claims_required: 关键结论须绑定成功读取的原文；没有原文时先读取或说明阻塞。"]}
    parsed = [KnowledgeClaim.model_validate(claim) for claim in claims]
    if len(json.dumps(claims, ensure_ascii=False)) > 24000:
        return {"status": "rejected", "issues": ["claim_size_limit: 精简结论与连续引文，不扩大任务范围。"]}
    search_aliases = observations.get("knowledge_search_aliases", {})
    available_paths = [{"graph_search_call_id": next((alias for alias, actual in search_aliases.items() if actual == identifier), identifier),
        "graph_hit_index": index, "steps": len(path)} for identifier, hits in observations.get("knowledge_paths", {}).items()
        for index, path in enumerate(hits) if path]
    if complete and observations.get("graph_searches") and not any(claim.graph_search_call_id for claim in parsed):
        return {"status": "rejected", "issues": ["graph_path_binding_required: 显式 Graph 检索命中关系路径后，交接须至少一条关键结论绑定真实路径编号，并逐步核验原样出处。"],
            "available_graph_paths": available_paths[:8]}
    aliases = observations.get("knowledge_read_aliases", {})
    def actual_id(identifier):
        return aliases.get(identifier, identifier)
    def short_id(identifier):
        return next((alias for alias, actual in aliases.items() if actual == identifier), identifier)
    ids = list(dict.fromkeys(actual_id(source.source_call_id) for claim in parsed for source in claim.sources))
    if any(key not in reads for key in ids):
        return {"status": "rejected", "issues": ["source_not_read: 复制读取结果正文中的 source_call_id，不要自行猜测编号。"],
            "available_source_call_ids": list(aliases) if aliases else list(reads)}
    sources = read_evidence_batch(owner, [EvidenceRead(reference=reads[key]["reference"], purpose="external_model") for key in ids])
    checked = dict(zip(ids, sources, strict=True))
    navigation = []
    for item in wiki_navigation:
        step = WikiNavigation.model_validate(item)
        start_id, target_id = actual_id(step.page_source_call_id), actual_id(step.linked_source_call_id)
        start, target = reads.get(start_id), reads.get(target_id)
        if (not start or not target or start.get("kind") != "llm_wiki_summary" or target.get("kind") != "llm_wiki_summary"
                or start_id == target_id or canonical_json_hash(target["reference"]) not in
                {canonical_json_hash(ref) for ref in start.get("wiki_links", [])}):
            pages = [(identifier, value) for identifier, value in reads.items() if value.get("kind") == "llm_wiki_summary"]
            pairs = [{"page_source_call_id": short_id(first), "linked_source_call_id": short_id(second)}
                for first, page in pages for second, linked in pages if first != second
                and canonical_json_hash(linked["reference"]) in {canonical_json_hash(ref) for ref in page.get("wiki_links", [])}]
            return {"status": "rejected", "issues": ["wiki_navigation_invalid: 两端必须是成功读取的不同主题页，目标须为起始页实际返回的 wiki.links 引用，原文出处不能充当关联页。"],
                "valid_read_navigation": pairs[:8], "retrieved_links_to_read": [
                    {"page_source_call_id": short_id(identifier), "linked_references": page.get("wiki_links", [])[:4]}
                    for identifier, page in pages[:4]], "note": "只复制实际有效的一对编号；没有有效对时先读取一条已返回的关联引用及其出处，再登记导航，不猜测编号。"}
        refreshed = read_evidence_batch(owner, [EvidenceRead(reference=value["reference"], purpose="external_model") for value in (start, target)])
        if any(value.get("kind") != "llm_wiki_summary" or _content_hash(value) != saved["content_hash"] for value, saved in zip(refreshed, (start, target), strict=True)):
            return {"status": "rejected", "issues": ["wiki_page_changed: 主题页已变化，须重新读取核验。"]}
        navigation.append({**step.model_dump(), "page_reference": start["reference"], "linked_reference": target["reference"]})
    mapped, binding_errors = [], []
    for claim_index, claim in enumerate(parsed):
        bindings = []
        for source_index, item in enumerate(claim.sources):
            read_id = actual_id(item.source_call_id)
            source = checked[read_id]
            if (reads[read_id].get("kind") in {"llm_wiki_summary", "wiki_summary"}
                    or source.get("kind") in {"llm_wiki_summary", "wiki_summary"}):
                return {"status": "rejected", "issues": ["original_required: 生成主题页不能替代原文，请读取 wiki.sources。"]}
            changed = _content_hash(source) != reads[read_id]["content_hash"]
            if changed or item.quote not in source["content"]:
                binding_errors.append({"field": f"knowledge_claims.{claim_index}.sources.{source_index}",
                    "source_call_id": item.source_call_id, "reason": "source_changed" if changed else "quote_not_verbatim"})
                continue
            bindings.append({**item.model_dump(), "actual_source_call_id": read_id, "reference": source["reference"]})
        if claim.graph_search_call_id:
            search_id = observations.get("knowledge_search_aliases", {}).get(claim.graph_search_call_id, claim.graph_search_call_id)
            paths = observations.get("knowledge_paths", {}).get(search_id, [])
            if claim.graph_hit_index >= len(paths) or not paths[claim.graph_hit_index]:
                return {"status": "rejected", "issues": ["graph_path_missing: 必须使用本任务真实检索返回的关联路径。"],
                    "available_graph_paths": available_paths[:8]}
            read_refs = {canonical_json_hash(value["reference"]) for value in reads.values()}
            required = [edge[side] for edge in paths[claim.graph_hit_index] for side in ("source", "target")]
            if any(canonical_json_hash(ref) not in read_refs for ref in required):
                return {"status": "rejected", "issues": ["graph_path_unread: 用于结论的关联路径须逐步原样读取出处。"]}
            # Recheck all path excerpts, including those not quoted in this claim.
            read_evidence_batch(owner, [EvidenceRead(reference=ref, purpose="external_model") for ref in required])
        mapped.append({**claim.model_dump(), "sources": bindings, "semantic_status": "lead_review_required"})
    if binding_errors:
        repair_sources, shown, remaining_chars = [], set(), 6000
        for error in binding_errors:
            read_id = actual_id(error["source_call_id"])
            if error["reason"] != "quote_not_verbatim" or read_id in shown:
                continue
            if len(repair_sources) >= 8 or remaining_chars <= 0:
                break
            # Reuse only originals just re-read under current access and hash checks.
            # Do not echo the rejected quote or guess a replacement source.
            source = checked[read_id]
            content = source["content"][:min(2000, remaining_chars)]
            remaining_chars -= len(content)
            shown.add(read_id)
            repair_sources.append({"source_call_id": error["source_call_id"], "reference": source["reference"],
                "metadata": {key: value for key, value in source.get("metadata", {}).items()
                             if key in {"title", "standard_number", "edition", "number"}},
                "content": content, "content_truncated": len(content) < len(source["content"])})
        return {"status": "rejected", "issues": ["source_binding_invalid: 按 binding_errors 修正具体引用；原文变化须重新读取，引文须与所绑定正文连续一致。"],
            "binding_errors": binding_errors[:16], "binding_error_count": len(binding_errors),
            "binding_errors_truncated": len(binding_errors) > 16,
            "binding_sources": repair_sources,
            "binding_sources_truncated": any(item["content_truncated"] for item in repair_sources) or
                len(shown) < len({actual_id(error["source_call_id"]) for error in binding_errors if error["reason"] == "quote_not_verbatim"}),
            "repair_instructions": "field 中编号从 0 起。binding_sources 是错误编号实际对应的已核验正文，只能据其 content 修正陈述和连续引文；不支持的陈述须删除或改为待核验，不可只换编号或原样重交。检索摘要及 related.context 不是已读证据，须按其原样 reference 单独读取才能引用。原文变化须重新读取，不用旧引文替代。若当前只能调用 stage_progress，先以 partial 交接已核验结论并在 remaining 列出原问题必需的补读；原问题已能说明时交付已有依据和限制，不增加无关要求。"}
    return {"status": "bindings_verified", "claims": mapped, "semantic_status": "lead_review_required",
        "access_checks": {"wiki_page_reads": len(wiki_pages), "wiki_navigation": navigation,
            "wiki_navigation_not_needed_reason": wiki_navigation_not_needed_reason}}


class KnowledgeHandoffStore:
    """Run-bound paging over already-read sources, with live authorization."""

    def __init__(self, owner, thread_id, project_id="", *, state=None, persist=None):
        self.owner, self.thread_id, self.project_id = owner, thread_id, project_id
        self.state = state if state is not None else {}
        self.persist = persist
        self.lock = threading.RLock()

    def _identity(self):
        from deerflow.runtime.user_context import require_current_user
        if str(require_current_user().id) != self.owner:
            raise PermissionError("Knowledge handoff identity mismatch")

    def _read(self, references):
        from app.ndt.kb.retrieval import read_evidence_batch
        from app.ndt.kb.schemas import EvidenceRead
        self._identity()
        return read_evidence_batch(self.owner, [EvidenceRead(reference=ref, purpose="external_model") for ref in references])

    def create(self, requests, claims=None, *, access=None):
        self._identity()
        refs = [request.reference.model_dump(mode="json") for request in requests]
        if len(refs) > 256:
            return {"schema_version": "ndt-knowledge-handoff-v2", "status": "unavailable", "reason": "source_count_limit", "source_count": len(refs)}
        sources = self._read(refs)
        pages, page = [], []
        for index, source in enumerate(sources):
            if len(json.dumps([source], ensure_ascii=False)) > 64000:
                return {"schema_version": "ndt-knowledge-handoff-v2", "status": "unavailable", "reason": "single_source_size_limit"}
            if len(page) == 16 or len(json.dumps([sources[i] for i in page] + [source], ensure_ascii=False)) > 64000:
                pages.append(page)
                page = []
            page.append(index)
        if page:
            pages.append(page)
        handoff_id = uuid4().hex
        record = {"owner": self.owner, "thread_id": self.thread_id, "project_id": self.project_id,
            "references": refs, "content_hashes": [_content_hash(source) for source in sources], "pages": pages,
            "read_pages": [], "claims": copy.deepcopy(claims or []), "access_checks": copy.deepcopy(access or {})}
        record["manifest_sha256"] = canonical_json_hash({key: value for key, value in record.items() if key != "read_pages"})
        with self.lock:
            if len(self.state) >= 32:
                return {"schema_version": "ndt-knowledge-handoff-v2", "status": "unavailable", "reason": "handoff_count_limit"}
            self.state[handoff_id] = record
        if len(pages) == 1:
            record["read_pages"] = [0]
        return {"schema_version": "ndt-knowledge-handoff-v2", "status": "available" if len(pages) == 1 else "paged",
            "handoff_id": handoff_id, "manifest_sha256": record["manifest_sha256"], "source_count": len(refs),
            "page_count": len(pages), "next_page": 0 if len(pages) > 1 else None,
            "sources": sources if len(pages) == 1 else [], "claims": copy.deepcopy(claims or []),
            "access_checks": copy.deepcopy(access or {}),
            "_review_snapshot": {key: copy.deepcopy(value) for key, value in record.items() if key != "read_pages"},
            "note": "仅为本任务已读原文。paged 须用 read_knowledge_handoff 读齐所有页，关键结论仍需语义复核。"}

    def adopt_saved_plan(self, packet):
        """Only called on server-loaded plan results, never on client references."""
        self._identity()
        if packet["handoff_id"] in self.state:
            return
        snapshot = copy.deepcopy(packet.get("_review_snapshot"))
        if not isinstance(snapshot, dict):
            raise PermissionError("Saved plan evidence review manifest is unavailable")
        if (snapshot.get("owner") != self.owner or snapshot.get("project_id") != self.project_id
                or (not self.project_id and snapshot.get("thread_id") != self.thread_id)):
            raise PermissionError("Saved plan evidence belongs to another scope")
        if canonical_json_hash({key: value for key, value in snapshot.items() if key != "manifest_sha256"}) != packet["manifest_sha256"]:
            raise PermissionError("Saved plan evidence manifest changed")
        # Pages must be read again by the current conversation before release.
        snapshot["read_pages"] = []
        with self.lock:
            if len(self.state) >= 32:
                raise PermissionError("Knowledge handoff review count limit reached")
            self.state[packet["handoff_id"]] = snapshot

    def _record(self, handoff_id, manifest_sha256):
        self._identity()
        record = self.state.get(handoff_id)
        if (not record or record["owner"] != self.owner or (record["thread_id"] != self.thread_id and not self.project_id)
                or record["project_id"] != self.project_id or record["manifest_sha256"] != manifest_sha256):
            raise PermissionError("Knowledge handoff scope or manifest changed")
        if canonical_json_hash({key: value for key, value in record.items() if key not in {"manifest_sha256", "read_pages"}}) != manifest_sha256:
            raise PermissionError("Knowledge handoff manifest integrity check failed")
        return record

    def read_page(self, handoff_id, manifest_sha256, page):
        record = self._record(handoff_id, manifest_sha256)
        if page < 0 or page >= len(record["pages"]):
            raise ValueError("Knowledge handoff page is out of range")
        indices = record["pages"][page]
        sources = self._read([record["references"][index] for index in indices])
        if any(_content_hash(source) != record["content_hashes"][index] for index, source in zip(indices, sources, strict=True)):
            raise PermissionError("Knowledge handoff source changed; retrieve again")
        if len(json.dumps(sources, ensure_ascii=False)) > 64000:
            raise PermissionError("Knowledge handoff page size changed; retrieve again")
        with self.lock:
            record["read_pages"] = sorted(set(record["read_pages"]) | {page})
            remaining = sorted(set(range(len(record["pages"]))) - set(record["read_pages"]))
        return {"handoff_id": handoff_id, "manifest_sha256": manifest_sha256, "page": page, "sources": sources,
            "next_page": remaining[0] if remaining else None, "all_pages_read": not remaining}

    def verify_sources(self, packet):
        record = self._record(packet["handoff_id"], packet["manifest_sha256"])
        for page in record["pages"]:
            sources = self._read([record["references"][index] for index in page])
            if any(_content_hash(source) != record["content_hashes"][index] for index, source in zip(page, sources, strict=True)):
                raise PermissionError("Knowledge handoff source changed before delivery")
        return True

    def verify_complete(self, packet):
        record = self._record(packet["handoff_id"], packet["manifest_sha256"])
        if set(record["read_pages"]) != set(range(len(record["pages"]))):
            return False
        return self.verify_sources(packet)

    def tool(self):
        from langchain_core.tools import StructuredTool

        async def read_knowledge_handoff(handoff_id: str, manifest_sha256: str, page: int):
            """Read one page of this run's already-read worker evidence. Copy handoff_id and manifest_sha256 unchanged; read until next_page=null. This cannot search new material."""
            result = await asyncio.to_thread(self.read_page, handoff_id, manifest_sha256, page)
            if self.persist is not None:
                await self.persist()
            return json.dumps(result, ensure_ascii=False)

        return StructuredTool.from_function(coroutine=read_knowledge_handoff)


def project_failed_branch(value, knowledge_reason=None):
    # Keep effect/authorization receipts for recovery, never unaccepted text.
    retained = {key: value[key] for key in ("expert", "worker_id", "role", "execution_status",
        "delegation_receipt", "execution_authorizations", "permission_denials", "cleanup_incomplete", "effect_status") if key in value}
    for action in retained.get("delegation_receipt", {}).get("actions", []):
        for key in ("evidence", "material", "evidence_statuses"):
            action.get("output_refs", {}).pop(key, None)
    value.clear()
    value.update(retained)
    if knowledge_reason is not None:
        value.update(answer="此分支的原文证据尚未通过核验，仅保留缺口和执行记录，不能作为已核实结论。",
            knowledge_delivery_blocked=True, knowledge_evidence={"schema_version": "ndt-knowledge-handoff-v2",
                "status": "unavailable", "reason": knowledge_reason})
    else:
        value.update(answer="此分支未完成，仅保留执行记录与缺口，不能作为已核实结论。", delivery_blocked=True)


class KnowledgeReviewMiddleware(AgentMiddleware):
    """Review only this user turn's server-issued worker evidence, not new data."""

    def __init__(self, store):
        self.store = store

    async def awrap_model_call(self, request, handler):
        user_index = next((index for index in range(len(request.messages) - 1, -1, -1)
            if isinstance(request.messages[index], HumanMessage) and not request.messages[index].name), -1)
        turn = request.messages[user_index + 1:]
        calls = {call["id"]: call for message in turn if isinstance(message, AIMessage) for call in message.tool_calls}
        packets, pages, deliveries = [], {}, []
        projected = list(request.messages)
        for message in turn:
            if not isinstance(message, ToolMessage) or message.tool_call_id not in calls:
                continue
            try:
                call = calls[message.tool_call_id]
                operation = (call.get("args", {}).get("action") or {}).get("operation")
                if message.status == "error" and not (message.name == call["name"] == "ndt_action" and operation == "plan"):
                    continue
                payload = json.loads(message.content)
                if message.name == "read_knowledge_handoff" and call["name"] == message.name:
                    pages.setdefault((payload["handoff_id"], payload["manifest_sha256"]), set()).add(payload["page"])
                if message.name != "ndt_action" or call["name"] != "ndt_action":
                    continue
                if operation not in {"delegate", "delegate_temporary", "plan"}:
                    continue
                data = payload.get("data") or {}
                values = [(None, data, payload.get("state"))] if operation != "plan" else [
                    (node, node.get("data") or {}, node.get("state")) for node in data.get("nodes", [])]
                for node, value, state in values:
                    packet = value.get("knowledge_evidence") or {}
                    delivery = {"call_id": message.tool_call_id, "node_id": node.get("node_id") if node else None,
                        "node": node, "value": value, "packet": packet,
                        "state": state, "message": message, "payload": payload, "operation": operation}
                    deliveries.append(delivery)
                    if packet.get("schema_version") == "ndt-knowledge-handoff-v2":
                        packets.append((delivery, packet))
            except (ValueError, TypeError, KeyError):
                continue

        def stopped(text):
            return ModelResponse(result=[AIMessage(content=text, additional_kwargs={"knowledge_review_stopped": True})])

        unresolved, verified, pending_packets, blocked_handoffs = [], [], [], set()
        for delivery, packet in packets:
            reason = packet.get("reason", "evidence_unavailable") if packet.get("status") == "unavailable" else None
            if reason is None:
                try:
                    if delivery["operation"] == "plan":
                        self.store.adopt_saved_plan(packet)
                    complete = await asyncio.to_thread(self.store.verify_complete, packet)
                    pending = packet.get("status") == "paged" and pages.get(
                        (packet["handoff_id"], packet["manifest_sha256"]), set()) != set(range(packet["page_count"]))
                    if pending:
                        pending_packets.append(packet)
                        delivery["pending"] = True
                    elif complete:
                        verified.append(packet)
                    else:
                        reason = "evidence_pages_incomplete"
                except (PermissionError, ValueError, KeyError):
                    reason = "evidence_access_changed"
            if reason is None:
                continue
            delivery["blocked"] = True
            unresolved.append({"call_id": delivery["call_id"], "node_id": delivery["node_id"], "reason": reason})
            if packet.get("handoff_id") and packet.get("manifest_sha256"):
                blocked_handoffs.add((packet["handoff_id"], packet["manifest_sha256"]))
            project_failed_branch(delivery["value"], reason)

        usable, usable_nodes, reviewable_nodes = set(), {}, {}
        for delivery in deliveries:
            value = delivery["value"]
            receipt = value.get("delegation_receipt") or {}
            if (not delivery.get("blocked") and not delivery.get("pending")
                    and delivery["state"] in ({"completed", "review_required"} if delivery["operation"] == "plan" else {"succeeded"})
                    and value.get("execution_status") == "completed" and isinstance(value.get("answer"), str) and value["answer"].strip()
                    and receipt.get("schema_version") == "ndt-delegation-receipt-v1"
                    and receipt.get("execution_status", "completed") == "completed"
                    and not delegation_effect_unknown(delivery["node"], value)
                    and not delegation_rejection(value, receipt)):
                if delivery["operation"] == "plan" and delivery["state"] == "review_required":
                    reviewable_nodes.setdefault(delivery["call_id"], []).append(delivery["node_id"])
                    continue
                usable.add(delivery["call_id"])
                if delivery["node_id"] is not None:
                    usable_nodes.setdefault(delivery["call_id"], []).append(delivery["node_id"])
        # A failed web/tool branch does not invalidate an independently accepted
        # node. Only server plan packets qualify; approval/recovery stays pending.
        ordinary_partial_calls = set()
        for delivery in deliveries:
            if delivery["operation"] != "plan" or delivery["call_id"] not in usable:
                continue
            plan = delivery["payload"].get("data") or {}
            if (plan.get("schema_version") != "ndt-execution-plan-v1" or plan.get("status") not in {"blocked", "failed"}
                    or any(node.get("state") == "waiting_approval" or "requires_recovery" in str(node.get("reason", ""))
                           or delegation_effect_unknown(node) for node in plan.get("nodes", []))):
                continue
            ordinary_partial_calls.add(delivery["call_id"])
        rejected_packets, rejected_branch_handoffs = set(), set()
        for delivery in deliveries:
            if (delivery["call_id"] not in ordinary_partial_calls
                    or delivery["state"] not in {"blocked", "failed", "interrupted"}):
                continue
            delivery["node"].pop("execution_task", None)
            packet = delivery["packet"]
            if packet.get("schema_version") == "ndt-knowledge-handoff-v2":
                rejected_packets.add(id(packet))
                if packet.get("handoff_id") and packet.get("manifest_sha256"):
                    rejected_branch_handoffs.add((packet["handoff_id"], packet["manifest_sha256"]))
            if delivery.get("blocked"):
                continue
            unresolved.append({"call_id": delivery["call_id"], "node_id": delivery["node_id"],
                "reason": "plan_node_" + delivery["state"]})
            project_failed_branch(delivery["value"])
        pending_packets = [packet for packet in pending_packets if id(packet) not in rejected_packets]
        verified = [packet for packet in verified if id(packet) not in rejected_packets]
        retained_handoffs = {(packet.get("handoff_id"), packet.get("manifest_sha256")) for delivery, packet in packets
            if id(packet) not in rejected_packets and not delivery.get("blocked")}
        rejected_branch_handoffs.difference_update(retained_handoffs)
        blocked_handoffs.update(rejected_branch_handoffs)
        blocked_calls = {item["call_id"] for item in unresolved}
        partial_calls = (blocked_calls & usable & {item["call_id"] for item in deliveries if item["operation"] == "plan"}) | ordinary_partial_calls
        metadata = {"knowledge_unavailable_call_ids": sorted(blocked_calls - partial_calls),
            "knowledge_partial_call_ids": sorted(partial_calls), "knowledge_unresolved": unresolved,
            "knowledge_available_call_ids": sorted(usable - (blocked_calls - partial_calls)), "knowledge_available_nodes": usable_nodes,
            "knowledge_reviewable_nodes": reviewable_nodes}
        if unresolved:
            for delivery in deliveries:
                if delivery["call_id"] not in blocked_calls:
                    continue
                payload = delivery["payload"]
                if delivery["operation"] == "plan":
                    # A plan-level summary may mix valid and rejected branches.
                    for key in ("answer", "summary"):
                        payload.get("data", {}).pop(key, None)
                original = delivery["message"]
                index = next(index for index, message in enumerate(request.messages) if message is original)
                projected[index] = original.model_copy(update={"content": json.dumps(payload, ensure_ascii=False)})
            for index, message in enumerate(projected):
                if not isinstance(message, ToolMessage) or message.name != "read_knowledge_handoff":
                    continue
                try:
                    page = json.loads(message.content)
                    handoff_key = (page.get("handoff_id"), page.get("manifest_sha256"))
                    if handoff_key in blocked_handoffs:
                        projected[index] = message.model_copy(update={"content": json.dumps({
                            "handoff_id": page["handoff_id"], "manifest_sha256": page["manifest_sha256"],
                            "status": "unavailable", "reason": "branch_not_accepted" if handoff_key in rejected_branch_handoffs
                            else "evidence_access_changed", "sources": []})})
                except (ValueError, TypeError):
                    continue
            if not usable and not pending_packets and not reviewable_nodes:
                return stopped("本轮可引用的原文证据尚未通过核验，不能将相关摘要作为已核实结论。已保留执行记录与资料缺口；需要重新核验受影响的来源。")
            projected.append(HumanMessage(name="knowledge_partial_delivery", content=
                "以下是服务端核对的交付范围，优先于此前未过滤的候选调用清单。只能复核并交付投影中保留的独立成果；"
                "不可用分支正文已移除，不能从历史摘要、记忆或其他分支补作其结论。部分计划仅可作professional的部分答复，"
                "不能声称整项完成或正式文稿完成；必须明确仍有未核验的分支与资料缺口，不为已成功部分重复委派。"
                "knowledge_reviewable_nodes仍需核对保留的原文并通过原计划reviewed_nodes验收，不能提前作为已完成节点引用。\n"
                + json.dumps(metadata, ensure_ascii=False)))
        request = request.override(messages=projected)
        if packets or partial_calls:
            request = request.override(model_settings={**request.model_settings, "stream": False})
        pending = bool(pending_packets)
        if pending:
            request = request.override(tools=[tool for tool in request.tools if getattr(tool, "name", None) == "read_knowledge_handoff"],
                tool_choice="read_knowledge_handoff", messages=[*request.messages, HumanMessage(name="knowledge_review_paging",
                    content="知识证据交接尚未读齐。按返回的 handoff_id、manifest_sha256 和 next_page 分页读取原文，不能以摘要代替未读证据。")])
        else:
            request = request.override(tools=[tool for tool in request.tools if getattr(tool, "name", None) != "read_knowledge_handoff"])
        try:
            response = await handler(request)
            if pending:
                message = response.result[-1] if response.result else None
                if not isinstance(message, AIMessage) or not message.tool_calls or any(call["name"] != "read_knowledge_handoff" for call in message.tool_calls):
                    return stopped("原文证据尚未读齐，不能交付已核验结论；请继续读取交接页。")
            else:
                for packet in verified:
                    if not await asyncio.to_thread(self.store.verify_complete, packet):
                        return stopped("原文证据复核尚未完成，已保留执行记录。")
            # These reserved fields are derived here, never accepted from a
            # provider response. The outer delivery gate consumes them.
            for message in response.result:
                if isinstance(message, AIMessage):
                    message.additional_kwargs = {**{key: value for key, value in message.additional_kwargs.items()
                        if key != "knowledge_review_stopped"}, **metadata}
            return response
        except PermissionError:
            return stopped("原文证据的许可、内容或交接版本已变化，本轮已停止交付。请重新检索核验，不能沿用旧结论。")
