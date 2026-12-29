import re

from app.ndt.delegation import read_only_handoff
from app.ndt.delivery_goals import formal_draft_request, ground_clauses
from app.ndt.document_acceptance import DOCUMENT_BLOCK as _DOCUMENT_BLOCK
from app.ndt.repositories import content_hash

_CLAIM_START = r"(?:^|[\n。！？；;，,:：])\s*[*#\-\s]*(?:系统|我|我们)?"
_DOC_NOUN = r"(?:(?:本次|本项目|一份|该|这份)的?)?(?:候选)?(?:检测|检验)?(?:方案|报告)(?:正文|草稿)?"
_SAVED_DOCUMENT = re.compile(r"已(?:经)?(?:成功)?(?:保存|归档|入库|提交)(?!的|位置)|保存成功|"
                             r"已将[^。！？\n]{1,48}?(?:成功)?(?:保存|归档|入库|提交)")
_DOCUMENT_CLAIM = re.compile(_CLAIM_START + rf"(?:已(?:经)?(?:成功)?(?:生成|起草|保存|完成)了?{_DOC_NOUN}|"
                             + rf"已将{_DOC_NOUN}(?:成功)?保存|{_DOC_NOUN}已(?:经)?(?:生成|起草|保存|完成))")
_DOCUMENT_VERSION_CLAIM = re.compile(rf"{_DOC_NOUN}[》」”]?[\s:：]*(?:的|当前|最新|是|为|已到)*\s*"
                                     r"(?:第\s*\d+\s*版|版本\s*(?:号|为|是|[vV])?\s*\d+)")
_ORDINARY_DRAFT_STATUS = re.compile(r"(?:本轮|本次|我)?\s*已(?:经)?(?:按要求)?(?:完成|起草|撰写|拟好)[^\n。！？]*[。！？.]?$")
_SENT_DRAFT = re.compile(r"已(?:经)?(?:成功)?(?:发送|发出|群发|下发|分发)")
_DRAFT_OPERATIONS = frozenset({"delegate", "delegate_temporary", "plan"})


def _ordinary_draft_body(data, receipt, document_kind):
    """Only a complete stand-alone drafting artifact without business effects."""
    if (data.get("stage_outcome") != "complete" or data.get("stage_remaining") or receipt.get("expert") != "temporary"
            or any(data.get(key) for key in ("knowledge_evidence", "research", "other_work_unreviewed"))
            or receipt.get("actions") or not read_only_handoff(data, receipt)):
        return None
    observed = set(receipt.get("tool_calls", {}).get("by_name", {})) | set(receipt.get("tool_results", {}).get("by_name", {}))
    if observed - {"stage_progress"}:
        return None
    if not isinstance(raw_body := data.get("document_body"), str) or not (body := raw_body.strip()):
        return None
    if (body != data["answer"].strip() or document_kind not in body or _ORDINARY_DRAFT_STATUS.fullmatch(body) or _SAVED_DOCUMENT.search(body)
            or _SENT_DRAFT.search(body) or _DOCUMENT_BLOCK.search(body)):
        return None
    return body


_VERSION_GAP = "本轮未核实所问成果的具体版本。"


def _ground_document(answer, call_ids, documents, saved_documents, required_kind, question="", project_documents=None,
                     *, document_subject=None):
    """Keep independent prose while presenting only original bodies from cited workers."""
    originals = {}
    versions = []
    for key in call_ids:
        for kind, bodies in documents.get(key, {}).items():
            originals.setdefault(kind, set()).update(bodies)
        versions.extend(saved_documents.get(key, ()))
    requested_body = required_kind is not None
    heads = project_documents or ()
    claim = _DOCUMENT_CLAIM.search(answer)
    if required_kind is None and claim:
        required_kind = "report" if "报告" in claim[0] else "plan"
    outside = _DOCUMENT_BLOCK.sub("", answer)
    cited_kinds = {match[0] for match in _DOCUMENT_BLOCK.findall(answer)}
    save_claim = None
    for candidate in _SAVED_DOCUMENT.finditer(outside):
        prefix = re.split(r"[，,。；;！？!?\n]|但是|然而|不过|但", outside[:candidate.start()])[-1]
        if not re.search(r"(?:(?:没有|未(?:发现|取得|找到|核实)|尚无|并无|缺少|缺乏|无法确认|不能确认|是否).{0,14}|无(?:任何|其他|本轮)?)$", prefix):
            save_claim = candidate
            break
    status_only = not requested_body and not cited_kinds
    current_save = bool(re.search(r"(?:请|并|然后|帮我|直接)(?:将.{1,25})?(?:保存|归档|入库)|(?:保存|归档)新版本", question)
                        or re.search(r"新(?:版|的|生成的)?(?:检测)?(?:方案|报告).{0,6}已", outside))
    if save_claim and not required_kind:
        before = re.split(r"[，,。；;！？!?\n]", outside[:save_claim.start()])[-1]
        after = re.split(r"[，,。；;！？!?\n]", outside[save_claim.end():], maxsplit=1)[0]
        noun = (re.search(r"(方案|报告)(?:正文|草稿|新版本|版本)?[\s*”」]*$", before)
                or re.match(r"[\s*“「]*(?:了|一份|本次|新版|候选|检测|检验)*(方案|报告)", after)
                or re.search(r"(方案|报告)", save_claim[0]))
        if not noun and current_save:
            noun = re.search(r"(方案|报告)", question)
        if noun:
            required_kind = "plan" if noun[1] == "方案" else "report"
    version_query = re.search(r"第\s*[几哪\d]+\s*版|版本(?:号|数|是多少)|(?:当前|最新|哪个|哪一)版本", question)
    version_statement = re.search(r"第\s*\d+\s*版|版本\s*(?:号|为|是|[vV])?\s*\d+", outside)
    document_version = _DOCUMENT_VERSION_CLAIM.search(outside)
    if status_only and not current_save and (version_query or version_statement) and (
            versions or required_kind or document_version or document_subject is True
            or document_subject is None and re.search(r"报告|方案|草稿|成果", question)):
        refs = {ref["deliverable_id"]: ref for _, ref in sorted(versions, key=lambda pair: pair[1].get("version") or 0)
                if ref.get("version") and (not required_kind or ref["deliverable_kind"] == required_kind)}
        named = {row.deliverable_id for row in heads if row.deliverable_id in question or row.title and row.title in question}
        selected = named or ({row.deliverable_id for row in heads if row.status == "draft" and (not required_kind or row.deliverable_type == required_kind)}
                             if project_documents is not None else set(refs))
        if len(selected) != 1 or not selected <= refs.keys():
            return _VERSION_GAP
        ref = refs[next(iter(selected))]
        if any(row.revision != ref["version"] or row.current_version_id != ref["version_id"] for row in heads if row.deliverable_id in selected):
            return _VERSION_GAP
        noun = "方案" if ref["deliverable_kind"] == "plan" else "报告"
        return f"《{ref.get('deliverable_title') or ref['deliverable_id']}》已保存{noun}，当前是第{ref['version']}版。"
    if save_claim and status_only and required_kind and not current_save:
        if not any(ref["deliverable_kind"] == required_kind for _, ref in versions):
            raise ValueError("Document status has no version receipt")
        return answer

    def bind(match):
        kind, body = match.group(1), match.group(2).strip()
        candidates = originals.get(kind, set())
        if body in candidates:
            return match.group()
        if len(candidates) != 1:
            raise ValueError("No unique original body for document")
        return f':::ndt-document{{kind="{kind}"}}\n{next(iter(candidates))}\n:::'

    original_answer = answer
    answer = _DOCUMENT_BLOCK.sub(bind, answer)
    if required_kind and required_kind not in cited_kinds:
        candidates = originals.get(required_kind, set())
        if len(candidates) != 1:
            raise ValueError("Requested document body was not delivered")
        block = f':::ndt-document{{kind="{required_kind}"}}\n{next(iter(candidates))}\n:::'
        answer = answer + "\n\n" + block if save_claim else block
    if save_claim and (cited_kinds or required_kind):
        verified = []
        exact_versions = []
        for block in _DOCUMENT_BLOCK.finditer(answer):
            kind, body = block.group(1), block.group(2).strip()
            hashes = {content_hash(body), content_hash(block.group())}
            named = {row.deliverable_id for row in heads if row.deliverable_id in question or row.title and row.title in question}
            matching = [ref for op, ref in versions if op in {"draft_create", "draft_update"} and ref["deliverable_kind"] == kind
                        and (not named or ref["deliverable_id"] in named) and ref.get("content_hash") in hashes]
            written = bool(matching)
            verified.append((block.group(), written))
            exact_versions.append((block.group(), matching))
        if not all(written for _, written in verified):
            if _DOCUMENT_BLOCK.findall(original_answer) != _DOCUMENT_BLOCK.findall(answer):
                raise ValueError("Neither the proposed body nor its save claim was verified")
            return "\n\n".join(("此版本已保存至项目。" if written else "以下为专家交付的草稿，本轮未核实这份正文已写入项目。")
                              + "\n\n" + block for block, written in verified)
        if version_statement:
            return "\n\n".join("\n".join(dict.fromkeys(
                f"已保存《{ref.get('deliverable_title') or ref['deliverable_id']}》第{ref['version']}版。" if ref.get("version")
                else "此正文已保存，尚未核实版本号。" for ref in refs)) + "\n\n" + block for block, refs in exact_versions)
    return answer


def _document_goal_kind(goal, expected_kind=None):
    if expected_kind:
        return expected_kind
    if goal.output in {"plan", "report"} and goal.operation in {None, "preview", "create", "update"}:
        return goal.output
    if goal.output is not None:
        return None
    draft = formal_draft_request(goal.text.lstrip("并和再然后同时另外，。 "))
    return {"方案": "plan", "报告": "report"}.get(draft["kind"]) if draft else None


def _document_clause_notes(body, clauses, sources):
    """Render clause review outside the verified Markdown body."""
    if not clauses:
        return body
    if _DOCUMENT_BLOCK.search(body):
        notes = ground_clauses("", clauses, sources)
        return f"{body}\n\n{notes}" if notes else body
    return ground_clauses(body, clauses, sources)
