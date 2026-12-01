"""Manual chunk adjustments produce candidates, never rewrite source evidence."""
import re
from types import SimpleNamespace

from app.ndt.kb.library_schemas import ChunkAdjustment, ChunkBuild, RecipeParameters
from app.ndt.kb.library_lock import library_writer
from app.ndt.kb.recipes import chunks, digest
from app.ndt.json_utils import canonical_json
from deerflow.knowledge.generations import GenerationConflict


@library_writer
def preview_adjustment(library, document_id: str, body: ChunkAdjustment) -> dict:
    _, entries = library.store.entries(body.generation)
    document = next((entry.metadata["library"] for entry in entries
                     if entry.index_id == document_id and entry.entry_type != "section"), None)
    if document is None:
        raise KeyError("文档不属于当前版本")
    if document["method"] in {"graph", "llm_wiki"}:
        raise ValueError("图谱或 Wiki 不能通过分块编辑修改，请重新导入资料构建新版本")
    if document["revision"] != body.revision or library.store.state()["revision"] != body.expected_version:
        raise GenerationConflict("知识库已变化，请重新打开文档")
    if not library._allowed(document, "display") or not library._allowed(document, "store_full_text"):
        raise PermissionError("当前许可不允许调整分块")
    sources = {entry.metadata["block"]["anchor"]: entry for entry in entries
               if entry.entry_type == "section" and entry.metadata["library"]["document_id"] == document_id
               and entry.metadata["block"].get("chunk_role") != "child"}
    covered = set()
    blocks, counts = [], {}
    parameters = RecipeParameters.model_validate(document["parameters"])
    if body.rechunk:
        length_key = "parent_target_tokens" if parameters.chunk_strategy == "parent_child" else "target_tokens"
        parameters = RecipeParameters.model_validate({**parameters.model_dump(), length_key: body.target_tokens, "overlap_tokens": 0})
    for draft in body.chunks:
        anchors = list(dict.fromkeys(draft.source_anchors or ([draft.anchor] if draft.anchor else [])))
        if any(anchor not in sources for anchor in anchors) or draft.anchor and draft.anchor not in sources:
            raise ValueError("分块来源不属于当前文档")
        covered.update(anchors)
        source = sources[anchors[0]] if len(anchors) == 1 else None
        original = source.metadata["block"] if source else {}
        unchanged = bool(source and draft.title == original["title"] and digest(draft.text) == original["content_sha256"])
        parts = chunks({"pages": [{"page": original.get("page") if unchanged else None, "text": draft.text}]},
                       SimpleNamespace(parameters=parameters)) if body.rechunk else [{"title": draft.title, "text": draft.text}]
        for part in parts:
            title = draft.title if part["title"] == "正文" else part["title"]
            same = unchanged and part["text"] == draft.text and title == draft.title
            key = digest(title + "\n" + part["text"])[:24]
            counts[key] = counts.get(key, 0) + 1
            edited = bool(not same or original.get("edited"))
            blocks.append({**(original if same else {}), "anchor": key + ":" + str(counts[key]),
                           "title": title, "text": part["text"], "parent": original.get("parent"),
                           "page": original.get("page") if same else None,
                           "content_sha256": digest(part["text"]), "token_estimate": (len(part["text"].encode()) + 2) // 3,
                           "enabled": draft.enabled, "edited": edited,
                           "source_references": [library._reference(body.generation, sources[anchor]).model_dump() for anchor in anchors],
                           "references": re.findall(r"(?:见|参照|符合)\s*(\d+(?:\.\d+)+)", part["text"])})
    if covered != set(sources):
        raise ValueError("请停用不需要的分块，不可丢弃原有分块")
    if not blocks or len(blocks) > 5000:
        raise ValueError("分块数量须为1至5000")
    policy = library.store.policy(document_id) or {}
    revision = digest(canonical_json({"parent": body.revision, "adjustment": body.model_dump(mode="json"), "policy": policy}))
    contract = document.get("contract")
    if contract:
        contract = {**contract, "revision": revision, "confirmed": body.confirm_template,
                    "sections": list(dict.fromkeys(block["title"] for block in blocks if block["enabled"])),
                    "summary": "\n".join(block["text"] for block in blocks if block["enabled"])[:parameters.summary_chars],
                    "source_anchors": [block["anchor"] for block in blocks if block["enabled"]]}
    doc = {**document, "revision": revision, "blocks": blocks, "block_hashes": [block["content_sha256"] for block in blocks],
           "parameters": parameters.model_dump(), "parameters_hash": digest(canonical_json(parameters.model_dump())),
           "permissions": policy.get("permissions", document["permissions"]), "contract": contract,
           "dependencies": {**document["dependencies"], "parent_revision": body.revision},
           "change": "modified", "reused_blocks": sum(block["content_sha256"] in document["block_hashes"] for block in blocks),
           "warnings": ["人工调整内容，请核对来源"] if any(block["edited"] for block in blocks) else []}
    payload = {"base_generation": body.generation, "files": [doc], "request": body.model_dump(mode="json"),
               "adjustment": {"document_id": document_id, "request": body.model_dump(mode="json")}}
    preview_id = digest(canonical_json(payload))
    with library.db() as db:
        db.execute("INSERT OR IGNORE INTO library_previews VALUES (?,?)", (preview_id, canonical_json(payload)))
    return {**payload, "preview_id": preview_id, "cost": None, "model_calls": 0}


@library_writer
def start_adjustment(library, document_id: str, body: ChunkBuild, key: str) -> dict:
    request_hash = digest(canonical_json({"document_id": document_id, **body.model_dump(mode="json")}))
    # Resolve retries before checking mutable state, including after activation.
    with library.db() as db:
        existing = db.execute("SELECT * FROM library_jobs WHERE operation_key=?", (key,)).fetchone()
    if existing:
        if existing["request_hash"] != request_hash:
            raise GenerationConflict("幂等键已用于其他构建")
        return library._job_row(existing)
    preview = preview_adjustment(library, document_id, body.request)
    if preview["preview_id"] != body.preview_id:
        raise GenerationConflict("预览已失效，请重新预览")
    if preview["files"][0]["contract"] and not body.request.confirm_template:
        raise ValueError("请确认模板字段与来源")
    return library.enqueue(preview, request_hash, key, expected_version=body.request.expected_version)
