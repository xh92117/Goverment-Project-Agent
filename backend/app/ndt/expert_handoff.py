"""Versioned resident-worker output. Evidence identities come from server observations."""

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.ndt.json_utils import canonical_json_hash
from app.ndt.kb.schemas import EvidenceRef, LibraryReference, MaterialReference
from app.ndt.result_refs import ResultRef
from app.ndt.roles import ExpertName


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Action(Record):
    action_id: str
    operation: str
    state: Literal["running", "succeeded", "failed", "blocked", "interrupted", "waiting_parameters", "waiting_approval"]
    error_code: str | None = None


class Document(Record):
    kind: Literal["document"] = "document"
    target_id: str = Field(description="项目库返回的不可变 version_id，和成果编号 deliverable_id 共同定位被交接的版本。")
    action_id: str
    deliverable_id: str
    deliverable_kind: Literal["plan", "report"]
    title: str | None = None
    version: int = Field(gt=0)
    content_hash: str


class Analysis(Record):
    kind: Literal["analysis"] = "analysis"
    target_id: str
    action_id: str
    dataset_id: str | None = None
    dataset_version: int | None = None
    analysis_id: str | None = None
    result_id: str | None = None
    output_sha256: str | None = None
    published_result_id: str | None = None


class DemoResult(Record):
    kind: Literal["demo_result"] = "demo_result"
    target_id: str
    action_id: str
    content_sha256: str
    dataset_id: str
    dataset_version: int
    raw_sha256: str
    source_plan_version_id: str | None = None


class Source(Record):
    kind: Literal["source"] = "source"
    target_id: str = Field(description="本地原文使用完整版本化引用的 SHA-256。网页使用已读取正文的 evidence_id。")
    reference: EvidenceRef | LibraryReference | MaterialReference | None = None
    url: str | None = None
    content_hash: str | None = None
    standard_number: str | None = None
    edition: str | None = None
    clause: str | None = None


class Citation(Record):
    source_id: str
    source_call_id: str | None = None
    quote: str


class Claim(Record):
    kind: Literal["claim"] = "claim"
    target_id: str = Field(description="对结论及其引文绑定生成的稳定标识，用于逐项复核。")
    statement: str
    citations: list[Citation] = Field(min_length=1)
    limitations: str = ""
    research_goal_id: str | None = None


Subject = Annotated[Document | Analysis | DemoResult | Source | Claim, Field(discriminator="kind")]


class Finding(Record):
    model_config = ConfigDict(json_schema_extra={"if": {"properties": {"verdict": {"const": "changes_required"}}},
        "then": {"required": ["required_change"], "properties": {"required_change": {"pattern": r"\S"}}}})
    target_id: str = Field(min_length=1, max_length=250, description="上游 targets 中的 target_id，或本次成功独立读取的版本号标识 version_id。")
    verdict: Literal["accepted", "changes_required", "insufficient_evidence"]
    reason: str = Field(min_length=1, max_length=1000, pattern=r"\S", description="说明该对象所见的事实、发现的问题或缺少的依据。")
    required_change: str = Field(default="", max_length=1000, description="changes_required 时必须写出可执行的修改要求。")

    @model_validator(mode="after")
    def require_correction(self):
        if self.verdict == "changes_required" and not self.required_change.strip():
            raise ValueError("A changes_required finding must specify the required correction")
        return self


class WorkerSubmission(Record):
    schema_version: Literal["ndt-worker-result-v1"]
    outcome: Literal["complete", "partial", "blocked"]
    summary: str = Field(min_length=1, max_length=20000, pattern=r"\S")
    remaining: list[Annotated[str, Field(min_length=1, max_length=500, pattern=r"\S")]] = Field(max_length=16)

    @model_validator(mode="after")
    def check_remaining(self):
        if (self.outcome == "complete") == bool(self.remaining):
            raise ValueError("Completed work has no remaining obligations; partial or blocked work must identify the gap")
        return self


class QualitySubmission(Record):
    summary: str = Field(min_length=1, max_length=4000)
    findings: list[Finding] = Field(min_length=1, max_length=64)


class ReviewSection(Record):
    heading: str = Field(min_length=1, max_length=120)
    total: int = Field(ge=0)
    start: int | None = None
    end: int | None = None
    issue: Literal["missing", "ambiguous"] | None = None

    @model_validator(mode="after")
    def valid_range(self):
        if self.issue and self.start is None and self.end is None:
            return self
        if self.issue is None and self.start is not None and self.end is not None and 0 <= self.start < self.end <= self.total:
            return self
        raise ValueError("A review section needs valid source coordinates or a location issue")


class QualityReview(Record):
    status: Literal["accepted", "changes_required", "insufficient_evidence"]
    upstream_delegation_ids: list[str]
    findings: list[Finding]
    remaining_target_ids: list[str]
    unverified_target_ids: list[str]
    target_labels: dict[str, str]
    document_sections: dict[str, ReviewSection] = Field(default_factory=dict, exclude_if=lambda sections: not sections)


class KnowledgeManifest(Record):
    handoff_id: str
    manifest_sha256: str
    page_count: int


class ExpertHandoff(Record):
    schema_version: Literal["ndt-expert-handoff-v1"]
    delegation_id: str
    expert: ExpertName
    task_fingerprint: str = Field(description="由服务端按派工内容、角色、权限和运行范围生成的任务指纹。")
    node_id: str | None = None
    user_goal_ids: list[str] = Field(description="原始用户目标编号。历史或显式工具调用无目标编号时为空。")
    execution_status: Literal["completed", "failed", "not_started", "waiting_approval"]
    action_verification: Literal["tool_verified", "unverified_text", "lead_review_required", "action_failed",
                                 "action_incomplete", "execution_failed", "waiting_approval"]
    effect_status: Literal["unknown", "not_started"] | None = None
    reported_outcome: Literal["complete", "partial", "blocked", "stopped", "unreported"]
    summary: str
    summary_truncated: bool
    summary_access: Literal["available", "withheld", "via_reviewed_answer"] = "available"
    answer_sha256: str = Field(description="兼容答复字段 answer 的完整 UTF-8 SHA-256，摘要截短时仍指向完整答复。")
    result_ref: ResultRef | None = None
    remaining: list[str]
    actions: list[Action]
    targets: list[Subject]
    knowledge_manifest: KnowledgeManifest | None = None
    research_id: str | None = None
    quality_review: QualityReview | None = None


def _observed_targets(packet, actions):
    targets = {}
    for action in actions:
        refs = action.get("output_refs") or {}
        if action.get("state") != "succeeded":
            continue
        aid = action["action_id"]
        if action["operation"] in {"draft_create", "draft_update", "draft_read"} and all(
            refs.get(key) for key in ("version_id", "deliverable_id", "deliverable_kind", "version", "content_hash")
        ):
            target = Document(target_id=refs["version_id"], action_id=aid, deliverable_id=refs["deliverable_id"],
                deliverable_kind=refs["deliverable_kind"], title=refs.get("deliverable_title"),
                version=refs["version"], content_hash=refs["content_hash"])
            targets[target.target_id] = target
        if action["operation"] in {"demo_calculate", "demo_result_read"} and all(
            refs.get(key) for key in ("demo_result_id", "content_sha256", "dataset_id", "dataset_version", "raw_sha256")
        ):
            target = DemoResult(target_id=refs["demo_result_id"], action_id=aid, content_sha256=refs["content_sha256"],
                dataset_id=refs["dataset_id"], dataset_version=refs["dataset_version"], raw_sha256=refs["raw_sha256"],
                source_plan_version_id=refs.get("source_plan_version_id"))
            targets[target.target_id] = target
            continue
        values = {k: refs[k] for k in Analysis.model_fields if k in refs and k not in {"kind", "target_id", "action_id"}}
        if values.get("published_result_id") or (values.get("result_id") and values.get("output_sha256")) or (
                values.get("dataset_id") and values.get("dataset_version")):
            key = values.get("published_result_id") or values.get("result_id") or canonical_json_hash([values["dataset_id"], values["dataset_version"]])
            targets[key] = Analysis(target_id=key, action_id=aid, **values)
    knowledge = packet.get("knowledge_evidence") or {}
    if knowledge.get("status") not in {"available", "paged"}:
        knowledge = {}
    sources = knowledge.get("sources") or []
    for item in sources:
        ref = item.get("reference")
        if ref:
            key, meta = canonical_json_hash(ref), item.get("metadata") or {}
            targets[key] = Source(target_id=key, reference=ref, standard_number=meta.get("standard_number"),
                edition=meta.get("edition"), clause=meta.get("number") or meta.get("clause_number"))
    for claim in knowledge.get("claims") or []:
        citations = []
        for item in claim["sources"]:
            ref, quote = item["reference"], item["quote"]
            key = canonical_json_hash(ref)
            targets.setdefault(key, Source(target_id=key, reference=ref))
            citations.append(Citation(source_id=key, source_call_id=item.get("actual_source_call_id") or item.get("source_call_id"), quote=quote))
        key = canonical_json_hash(claim)
        targets[key] = Claim(target_id=key, statement=claim["statement"], citations=citations, limitations=claim.get("limitations", ""))
    research = packet.get("research") or {}
    for claim in research.get("claims") or []:
        source_id = claim.get("evidence_id")
        if not source_id or not claim.get("quote"):
            continue
        targets[source_id] = Source(target_id=source_id, url=claim.get("url"), content_hash=claim.get("content_hash"))
        key = canonical_json_hash([research.get("research_id"), claim])
        targets[key] = Claim(target_id=key, statement=claim.get("statement") or claim["quote"],
            citations=[Citation(source_id=source_id, quote=claim["quote"])], research_goal_id=claim.get("goal_id"))
    return targets


def document_read_gap(document, actions, section=None):
    """Find the first unread interval in this reviewer's own, version-pinned reads."""
    ranges = []
    if section is not None and section.issue:
        return ("本版正文有多个同名章节，请指明可唯一定位的章节。"
                if section.issue == "ambiguous" else "本版正文未找到指定标题的章节。")
    total = section.total if section else None
    for action in actions:
        refs = action.get("output_refs") or {}
        if (action.get("operation") != "draft_read" or action.get("state") != "succeeded"
                or refs.get("version_id") != document.target_id or refs.get("deliverable_id") != document.deliverable_id
                or refs.get("version") != document.version or refs.get("content_hash") != document.content_hash):
            continue
        page = refs.get("draft_read_range")
        if not isinstance(page, dict):
            continue
        start, end, length = (page.get(key) for key in ("start", "end", "total"))
        if not all(type(value) is int for value in (start, end, length)) or not 0 <= start <= end <= length:
            continue
        if total is not None and length != total:
            return "该版正文的读取记录长度不一致，请从头重新核对。"
        total = length
        ranges.append((start, end))
    if not total or not ranges:
        return "缺少该版正文的有效分页读取记录，请从头逐页核对。"
    cursor, limit = (section.start, section.end) if section else (0, total)
    label = "该版指定章节" if section else "该版正文"
    for start, end in sorted(ranges) + [(limit, limit)]:
        if end <= cursor and cursor < limit:
            continue
        if start > cursor:
            return f"{label}在原文第 {cursor + 1} 至 {min(start, limit)} 个字符尚待复核。"
        cursor = max(cursor, end)
        if cursor >= limit:
            break
    return ""


def _target_label(target, index):
    if isinstance(target, DemoResult):
        return f"演示计算结果 {index}"
    if isinstance(target, Document):
        return f"《{target.title or '文稿'}》第{target.version}版"
    if isinstance(target, Analysis):
        if target.published_result_id or target.result_id:
            return f"检测结果 {index}"
        return f"数据集 {index}" + (f"（第{target.dataset_version}版）" if target.dataset_version else "")
    if isinstance(target, Source):
        return " ".join(filter(None, [target.standard_number, f"{target.edition}版" if target.edition else "",
                                     f"条款 {target.clause}" if target.clause else ""])) or f"来源 {index}"
    return f"结论 {index}"


def verify_review_coverage(review, targets, actions):
    if review is None:
        return None
    documents = {t.target_id: t for t in targets if isinstance(t, Document)}
    findings = []
    for finding in review.findings:
        document = documents.get(finding.target_id)
        section = review.document_sections.get(finding.target_id)
        if document and (finding.verdict == "accepted" or section and finding.verdict == "changes_required"):
            gap = document_read_gap(document, actions, section)
            if gap:
                finding = Finding(target_id=finding.target_id, verdict="insufficient_evidence", reason=gap)
        findings.append(finding)
    if findings == review.findings:
        return review
    status = "changes_required" if any(f.verdict == "changes_required" for f in findings) else "insufficient_evidence"
    return review.model_copy(update={"status": status, "findings": findings})


def _review(packet, targets, upstream, unbound, requested, review_documents=()):
    expected = {t.target_id: t for handoff in upstream for t in handoff.targets if not isinstance(t, Source)}
    for handoff in upstream:
        cited = {c.source_id for t in handoff.targets if isinstance(t, Claim) for c in t.citations}
        expected.update((t.target_id, t) for t in handoff.targets if isinstance(t, Source) and t.target_id not in cited)
    if not upstream and not unbound:
        expected = targets.copy()
    bound_documents = {document["version_id"]: document for document in review_documents}
    sections = {key: ReviewSection.model_validate(document["section"])
                for key, document in bound_documents.items() if "section" in document}
    for key, document in bound_documents.items():
        # Independently requested project versions may accompany an upstream deliverable.
        observed = targets.get(key)
        if isinstance(observed, Document) and (observed.deliverable_id, observed.version, observed.content_hash) == (
                document["deliverable_id"], document["version"], document["content_hash"]):
            expected[key] = observed
        else:
            expected.pop(key, None)
    requested = dict.fromkeys([*requested, *bound_documents])
    if requested:
        unbound = [*unbound, *(key for key in requested if key not in expected)]
        expected = {key: expected[key] for key in requested if key in expected}
    try:
        submission = (QualitySubmission.model_validate(packet["quality_submission"]) if "quality_submission" in packet
                      else QualitySubmission.model_validate_json(packet.get("answer") or ""))
        submitted = submission.findings
    except ValidationError:
        submitted = []
    checked = {}
    invalid = set()
    for finding in submitted:
        key = finding.target_id
        target, observed = expected.get(key), targets.get(key)
        if target is None or key in checked:
            invalid.add(key)
            continue
        if isinstance(target, Claim):
            verified = all(isinstance(targets.get(c.source_id), Source) for c in target.citations)
        elif isinstance(target, Document):
            verified = isinstance(observed, Document) and (observed.deliverable_id, observed.version, observed.content_hash) == (
                target.deliverable_id, target.version, target.content_hash)
        elif isinstance(target, Analysis):
            verified = isinstance(observed, Analysis) and all(getattr(observed, k) == getattr(target, k)
                for k in ("dataset_id", "dataset_version", "analysis_id", "result_id", "output_sha256", "published_result_id") if getattr(target, k) is not None)
        elif isinstance(target, DemoResult):
            verified = isinstance(observed, DemoResult) and (observed.content_sha256, observed.dataset_id, observed.dataset_version,
                observed.raw_sha256, observed.source_plan_version_id) == (target.content_sha256, target.dataset_id, target.dataset_version,
                target.raw_sha256, target.source_plan_version_id)
        else:
            verified = isinstance(observed, Source)
        if verified or finding.verdict == "insufficient_evidence":
            checked[key] = finding
        else:
            invalid.add(key)
    for key, section in sections.items():
        if section.issue:
            checked[key] = Finding(target_id=key, verdict="insufficient_evidence", reason=document_read_gap(None, (), section))
    missing = sorted(((expected.keys() - checked.keys()) | set(unbound) | {h.delegation_id for h in upstream if not h.targets}) - checked.keys())
    verdicts = {finding.verdict for finding in checked.values()}
    status = ("changes_required" if "changes_required" in verdicts else "insufficient_evidence"
              if invalid or missing or not checked or "insufficient_evidence" in verdicts else "accepted")
    labels = {t.target_id: _target_label(t, index) for index, t in enumerate(expected.values(), 1)}
    labels.update((key, f"《{document['title']}》第{document['version']}版") for key, document in bound_documents.items())
    review = QualityReview(status=status, upstream_delegation_ids=[h.delegation_id for h in upstream],
        findings=list(checked.values()), remaining_target_ids=missing, unverified_target_ids=sorted(invalid),
         target_labels=labels, document_sections=sections)
    return verify_review_coverage(review, targets.values(), packet["delegation_receipt"].get("actions", []))


def review_text(review, display_labels=None):
    labels = {"changes_required": "需修改", "insufficient_evidence": "证据不足", "accepted": "复核通过"}
    target_labels = {**review.target_labels, **(display_labels or {})}
    for target_id, section in review.document_sections.items():
        if target_id in target_labels:
            target_labels[target_id] += f" · 「{section.heading}」章节"
    heading = "指定范围质量复核结果" if review.document_sections else "质量复核结果"
    lines = [f"{heading}：{labels[review.status]}。"]
    for index, finding in enumerate(review.findings, 1):
        label = target_labels.get(finding.target_id, f"复核对象 {index}")
        lines.append(f"{label}（{labels[finding.verdict]}）：{finding.reason}" + (f" 建议：{finding.required_change}" if finding.required_change else ""))
    if review.remaining_target_ids:
        lines.append("尚未完成核对：" + "、".join(target_labels.get(k, f"待核对象 {i}") for i, k in enumerate(review.remaining_target_ids, 1)))
    if review.unverified_target_ids:
        lines.append("有复核意见的对象、版本或读取记录未能对应。")
    if not review.findings:
        lines.append("尚未收到与已核实对象绑定的复核意见。")
    return "\n".join(lines)


def build_expert_handoff(packet, scope, upstream=(), unbound=(), requested=(), review_documents=()):
    from app.ndt.delegation import delegation_rejection

    receipt = packet["delegation_receipt"]
    actions = [a for a in receipt.get("actions", []) if a.get("action_id")]
    targets = _observed_targets(packet, actions)
    review = None
    if receipt["expert"] == "ndt-quality-reviewer":
        try:
            submitted = json.loads(packet.get("answer") or "") if not packet.get("quality_submission") else packet["quality_submission"]
        except ValueError:
            submitted = None
        # The same read-only specialist also supplies project facts and public
        # research. Those tasks keep their own evidence-review pipeline.
        if (upstream or unbound or requested or review_documents or isinstance(submitted, dict) and "findings" in submitted
                or any(isinstance(t, Document) for t in targets.values()) or not actions and not packet.get("research")):
            review = _review(packet, targets, upstream, unbound, requested, review_documents)
            if requested or review_documents:
                # Other reads can inform the reviewer, but cannot become downstream review targets.
                scope_ids = {*requested, *(document["version_id"] for document in review_documents)}
                scope_ids.update(citation.source_id for key in scope_ids.copy()
                                 if isinstance(target := targets.get(key), Claim) for citation in target.citations)
                targets = {key: target for key, target in targets.items() if key in scope_ids}
    if review and review.status == "accepted" and delegation_rejection(packet, receipt):
        review.status = "insufficient_evidence"
    answer = review_text(review) if review else packet.get("answer") or ""
    knowledge, research = packet.get("knowledge_evidence") or {}, packet.get("research") or {}
    manifest = KnowledgeManifest(**{k: knowledge[k] for k in KnowledgeManifest.model_fields}) if knowledge.get("manifest_sha256") else None
    return ExpertHandoff(schema_version="ndt-expert-handoff-v1", delegation_id=receipt["delegation_id"],
        expert=receipt["expert"], task_fingerprint=receipt["task_fingerprint"],
        node_id=scope.get("node_id"), user_goal_ids=list(scope.get("user_goal_ids") or []), execution_status=receipt["execution_status"],
        action_verification=receipt["verification"]["status"], reported_outcome=packet.get("stage_outcome") or "unreported",
        effect_status=receipt.get("effect_status") or packet.get("effect_status"),
        summary=answer[:4000], summary_truncated=len(answer) > 4000, answer_sha256=hashlib.sha256(answer.encode()).hexdigest(),
        result_ref=packet.get("result_ref"),
        remaining=list(dict.fromkeys([*(packet.get("stage_remaining") or []), *(research.get("gaps") or [])])),
        actions=[Action(**{k: a[k] for k in Action.model_fields if k in a}) for a in actions],
        targets=list(targets.values()), knowledge_manifest=manifest, research_id=research.get("research_id"), quality_review=review)
