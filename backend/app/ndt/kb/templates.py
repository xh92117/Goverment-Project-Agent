"""Template contracts bind drafts to a retained source; examples never fill facts."""
import os
from datetime import date
from typing import Literal

from app.ndt.kb.library import LibraryService
from app.ndt.kb.library_lock import library_reader
from app.ndt.kb.library_schemas import LibraryReference


@library_reader
def _available_templates(
    library: LibraryService, kind: str, *, document_id: str | None = None, purpose: Literal["display", "external_model"] = "display",
) -> list[dict]:
    generation = library.store.state()["active"]
    if generation is None:
        return []
    _, entries = library.store.entries(generation)
    result, seen = [], set()
    for entry in entries:
        if entry.entry_type != "section" or not entry.metadata["block"].get("enabled", True):
            continue
        doc = entry.metadata["library"]
        contract = doc.get("contract")
        if document_id is not None and doc["document_id"] != document_id:
            continue
        if (doc["document_id"] in seen or not contract or not contract["confirmed"]
                or contract["purpose"] != kind + "_template"):
            continue
        if not library._allowed(doc, "display"):
            continue
        if purpose == "external_model" and not library._allowed(doc, purpose):
            continue
        reference = library._reference(generation, entry)
        # Discovery uses the same immutable-content and current-permission checks
        # as retrieval; issuing a reference never grants another use or account.
        try:
            evidence = library._read_entry(reference, entry, snapshot_entries=entries)
        except PermissionError:
            continue
        library.grant(reference)
        seen.add(doc["document_id"])
        result.append({"title": evidence["metadata"]["title"], "scope": library.scope,
                       "reference": reference.model_dump(), "sections": contract["sections"],
                       "field_count": len(contract["fields"])})
    return result


def available_templates(owner: str, kind: str, *, purpose: Literal["display", "external_model"] = "display") -> dict:
    return {"items": [item for scope in ("private", "public")
                      for item in _available_templates(LibraryService(owner, scope), kind, purpose=purpose)]}


def load_template(owner: str, reference: LibraryReference, kind: str, *, purpose="display") -> dict:
    service = LibraryService(owner, reference.scope)
    # A retained template stays readable, but a new draft cannot silently use a candidate.
    with service.store.connect() as db:
        published = db.execute("SELECT 1 FROM operations WHERE json_extract(response,'$.active')=? LIMIT 1", (reference.generation,)).fetchone()
    if not published:
        raise PermissionError("候选模板不能用于草稿生成")
    result = service.read(reference, purpose=purpose)
    doc = result["metadata"]
    contract = doc.get("contract")
    if not contract or contract["purpose"] != kind + "_template" or not contract["confirmed"]:
        raise ValueError("模板用途不匹配或字段契约尚未确认")
    return {"template_id": doc["document_id"], "revision": doc["revision"], "source_sha256": doc["source_sha256"],
            "reference": reference.model_dump(), "contract": contract}


def resolve_template(
    owner: str, kind: Literal["plan", "report"], reference: LibraryReference | None = None, *,
    purpose: Literal["display", "external_model"] = "external_model",
) -> dict:
    """Select an authorized template, or let the workflow decide how to fill the gap."""
    if reference is not None:
        return {"status": "ready", "source": "selected", "template": load_template(owner, reference, kind, purpose=purpose)}

    document_id = os.getenv(f"NDT_DEFAULT_{kind.upper()}_TEMPLATE_DOCUMENT_ID", "").strip()
    if not document_id:
        return {"status": "missing", "reason": "default_not_configured"}

    missing = {"status": "missing", "reason": "default_unavailable"}
    items = _available_templates(LibraryService(owner, "public"), kind, document_id=document_id, purpose=purpose)
    if not items:
        return missing
    reference = LibraryReference.model_validate(items[0]["reference"])
    try:
        template = load_template(owner, reference, kind, purpose=purpose)
    except PermissionError:
        return missing
    return {"status": "ready", "source": "knowledge_base", "template": template}


def _value(data, path):
    for key in path.split("."):
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def render_template(template: dict, sources: dict) -> str:
    contract = template["contract"]
    title = "无损检测方案" if contract["purpose"] == "plan_template" else "无损检测报告"
    lines = [f"# {title}（草稿）", ""]
    if contract["sections"] == ["正文"] and not contract["fields"]:
        lines.extend(["## 待补充信息", "", "模板缺少可映射结构，请补充章节与检测资料。", ""])
    for heading in contract["sections"]:
        if heading != "正文":
            lines.extend([f"## {heading}", "", "待补充", ""])
    if contract["fields"]:
        lines.extend(["## 模板字段", "", "| 字段 | 内容 |", "| --- | --- |"])
    for field in contract["fields"]:
        value = _value(sources.get(field["source"], {}), field["source_key"]) if field["source"] != "manual" else None
        if field["unit"]:
            value = value.get("value") if isinstance(value, dict) and value.get("unit") == field["unit"] else None
        if field["kind"] == "number" and (isinstance(value, bool) or not isinstance(value, (float, int))):
            value = None
        if field["kind"] == "date":
            try:
                value = date.fromisoformat(str(value)).isoformat()
            except ValueError:
                value = None
        if not isinstance(value, (str, int, float)):
            value = None
        text = "待补充" if value is None else str(value) + (" " + field["unit"] if field["unit"] else "")
        name = field["name"].replace("|", "\\|").replace("\n", " ")
        escaped = text.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {name} | {escaped} |")
    return "\n".join(lines) + "\n"
