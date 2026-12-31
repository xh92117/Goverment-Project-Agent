"""Bind an accepted report preview to the exact content and verified source actions."""

import re
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.ndt.json_utils import canonical_json_hash
from app.ndt.models import NdtDocumentPreviewRow

DEMO_TABLE_MARKER = re.compile(r"\{\{ndt_demo_result:([a-f0-9]{64})\}\}")
REPORT_PREVIEW_SOURCE_KEY = "ndt_preview_source"


class ReportPreviewSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    deliverable_id: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")
    version_id: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")

    def read_instruction(self) -> str:
        return (
            "用户选定了报告的不可变版本。请使用 read_draft 的以下参数读取完整正文，"
            "按 next_offset 继续读取直至结束，每页保留相同的成果 ID 和版本 ID。\n"
            + self.model_dump_json()
        )


class DocumentPreviewSources(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source_action_ids: list[str] = Field(default_factory=list, max_length=32,
        description="仅列正文实际使用且本轮成功的读取 action_id，涵盖方案、标准原文和演示结果。")
    base_report_action_id: str | None = Field(default=None, max_length=64,
        description="仅当用户选择特定原报告且已成功读取时，提供相应 read_draft action_id。")
    published_result_ids: list[str] = Field(default_factory=list, max_length=32,
        description="正文实际采用的已发布结果 ID。每个 ID 都须出现在本轮 list_published_results 的成功回执中。")


class SaveDocumentPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=False)

    thread_id: str = Field(min_length=1, max_length=255)
    operation: Literal["create", "update"]
    title: str = Field(min_length=1, max_length=255, pattern=r"\S")
    content: str = Field(min_length=1, max_length=2_000_000, pattern=r"\S")


class DocumentPreviewSaveReceipt(BaseModel):
    deliverable_id: str
    version_id: str
    version: int
    title: str
    content_hash: str


async def load_report_preview_source(projects, project_id: str, selection: ReportPreviewSource) -> DocumentPreviewSaveReceipt:
    """Resolve typed selection through the owner-scoped immutable version service."""
    from app.ndt.services import NdtNotFoundError

    head = await projects.get_deliverable(selection.deliverable_id)
    if head.project_id != project_id or head.kind != "report":
        raise NdtNotFoundError("Selected report is unavailable in this project.")
    version = await projects.get_deliverable_version(selection.deliverable_id, selection.version_id)
    return DocumentPreviewSaveReceipt(deliverable_id=head.deliverable_id, version_id=version.version_id,
                                     version=version.version, title=head.title, content_hash=version.content_hash)


async def bind_report_preview_base(projects, project_id: str, selection: ReportPreviewSource, actions: list[dict]) -> dict:
    from app.ndt.expert_handoff import Document, document_read_gap
    from app.ndt.services import NdtNotFoundError

    try:
        base = await load_report_preview_source(projects, project_id, selection)
    except NdtNotFoundError as exc:
        raise ValueError("所选报告版本已不可用。请返回成果中心重新选择。") from exc
    document = Document(target_id=base.version_id, action_id="selected-preview-source", deliverable_id=base.deliverable_id,
                        deliverable_kind="report", version=base.version, title=base.title, content_hash=base.content_hash)
    if gap := document_read_gap(document, actions):
        raise ValueError("所选报告版本尚未完整读取。" + gap)
    return base.model_dump(mode="json")


class DocumentPreviewResponse(BaseModel):
    preview_id: str
    content_hash: str
    base_report: DocumentPreviewSaveReceipt | None = None
    base_report_current: bool = False
    saved: DocumentPreviewSaveReceipt | None = None


def preview_references(selection: DocumentPreviewSources, actions: list[dict]) -> dict:
    succeeded = {a["action_id"]: a for a in actions if a.get("state") == "succeeded" and a.get("action_id")}
    if set(selection.source_action_ids) - succeeded.keys():
        raise ValueError("报告声明的来源没有对应的成功读取回执。")
    plans, evidence, demos, observed_published = set(), set(), set(), set()
    for action_id in selection.source_action_ids:
        action = succeeded.get(action_id, {})
        refs = action.get("output_refs") or {}
        operation = action.get("operation")
        if operation == "draft_read" and refs.get("deliverable_kind") == "plan" and refs.get("version_id"):
            plans.add(refs["version_id"])
        if operation == "demo_result_read" and refs.get("demo_result_id"):
            demos.add(refs["demo_result_id"])
            if refs.get("source_plan_version_id"):
                plans.add(refs["source_plan_version_id"])
        if operation == "published_results":
            published_ids = refs.get("published_result_ids", ())
            observed_published.update(published_ids)
            if len(published_ids) == 1 and published_ids[0] in selection.published_result_ids and refs.get("source_plan_version_id"):
                plans.add(refs["source_plan_version_id"])
        if operation in {"evidence", "read_public_standard", "read_private_standard"} and refs.get("evidence_ref_id"):
            evidence.add(refs["evidence_ref_id"])
    report = succeeded.get(selection.base_report_action_id, {})
    refs = report.get("output_refs") or {}
    base = None
    if (report.get("operation") == "draft_read" and refs.get("deliverable_kind") == "report"
            and all(refs.get(key) for key in ("deliverable_id", "version_id", "version", "content_hash"))):
        base = DocumentPreviewSaveReceipt(deliverable_id=refs["deliverable_id"], version_id=refs["version_id"],
            version=refs["version"], title=refs.get("deliverable_title") or "", content_hash=refs["content_hash"]).model_dump()
    if set(selection.published_result_ids) - observed_published:
        raise ValueError("报告声明的已发布结果未取得本轮读取回执。")
    if len(plans) > 1:
        raise ValueError("已选来源指向不同的方案版本。请使用同一版本的方案和计算结果。")
    return {"source_plan_version_id": next(iter(plans), None),
            "evidence_ref_ids": sorted(evidence), "demo_result_ids": sorted(demos),
            "published_result_ids": sorted(observed_published.intersection(selection.published_result_ids)), "base_report": base}


def _covers_demo_result(receipts: list[dict], digest: str, total: int) -> bool:
    ranges = []
    for refs in receipts:
        extent = refs.get("demo_rows_range") or {}
        if refs.get("report_table_sha256") == digest and extent.get("total") == total:
            start, end = extent.get("start"), extent.get("end")
            if type(start) is int and type(end) is int and 0 <= start < end <= total:
                ranges.append((start, end))
    covered = 0
    for start, end in sorted(ranges):
        if start > covered:
            return False
        covered = max(covered, end)
    return total > 0 and covered == total


async def assemble_preview(factory, *, owner, project, body, selection, actions):
    """Expand table references only from complete, digest-matched reads by this expert."""
    from app.ndt.demo_results import demo_report_table_present, render_demo_result_table
    from app.ndt.models import NdtDemoResultRow

    marked = set(DEMO_TABLE_MARKER.findall(body))
    demo_reads = {}
    selected = set(selection.source_action_ids)
    for action in actions:
        refs = action.get("output_refs") or {}
        if action.get("operation") == "demo_result_read" and action.get("state") == "succeeded" and refs.get("demo_result_id"):
            demo_reads.setdefault(refs["demo_result_id"], []).append(refs)
            if refs["demo_result_id"] in marked:
                selected.add(action["action_id"])
    selection = selection.model_copy(update={"source_action_ids": sorted(selected)})
    references = preview_references(selection, actions)
    if not marked <= set(references["demo_result_ids"]):
        raise ValueError("报告引用的演示结果未取得本轮成功读取回执。")
    if references["demo_result_ids"]:
        async with factory() as session:
            rows = await session.scalars(select(NdtDemoResultRow).where(
                NdtDemoResultRow.owner_user_id == owner, NdtDemoResultRow.project_id == project,
                NdtDemoResultRow.result_id.in_(references["demo_result_ids"]),
            ))
            results = {row.result_id: row for row in rows}
        for result_id in references["demo_result_ids"]:
            row = results.get(result_id)
            if row is None:
                raise ValueError("报告引用的演示结果已不可用。")
            if canonical_json_hash(row.snapshot) != row.content_sha256:
                raise ValueError("演示结果摘要已变化，请重新读取。")
            table = render_demo_result_table(row.snapshot)
            matching_reads = [refs for refs in demo_reads[result_id] if refs.get("content_sha256") == row.content_sha256]
            if not _covers_demo_result(matching_reads, canonical_json_hash(table), len(row.snapshot["rows"])):
                raise ValueError("演示结果逐行读取不完整，正文尚未通过核验。")
            marker = "{{ndt_demo_result:" + result_id + "}}"
            if result_id in marked:
                if not re.search(rf"(?m)^[ \t]*{re.escape(marker)}[ \t]*$", body):
                    raise ValueError("演示结果引用必须独占一行，才能替换为逐桩表。")
                body = re.sub(rf"(?m)^[ \t]*{re.escape(marker)}[ \t]*$", lambda _: table, body)
            if not demo_report_table_present(body, row.snapshot):
                raise ValueError("演示报告须保留项目计算结果的完整逐桩表。")
    return body, references


def preview_query(owner: str, project: str, thread: str, preview_id: str):
    return select(NdtDocumentPreviewRow).where(
        NdtDocumentPreviewRow.owner_user_id == owner, NdtDocumentPreviewRow.project_id == project,
        NdtDocumentPreviewRow.thread_id == thread, NdtDocumentPreviewRow.preview_id == preview_id,
    )


async def record_preview(factory, *, owner, project, thread, delegation, digest, references):
    preview_id = uuid5(NAMESPACE_URL, canonical_json_hash([owner, project, thread, delegation, digest, references])).hex
    async with factory() as session:
        if await session.scalar(preview_query(owner, project, thread, preview_id)) is None:
            session.add(NdtDocumentPreviewRow(preview_id=preview_id, owner_user_id=owner, project_id=project,
                thread_id=thread, content_hash=digest, references_json=references))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                if await session.scalar(preview_query(owner, project, thread, preview_id)) is None:
                    raise
    return preview_id


async def mark_preview_saved(session, preview, head, version) -> bool:
    saved = DocumentPreviewSaveReceipt(deliverable_id=head.deliverable_id, version_id=version.deliverable_version_id,
        version=version.version_number, title=head.title, content_hash=version.content_hash).model_dump()
    result = await session.execute(update(NdtDocumentPreviewRow).where(
        NdtDocumentPreviewRow.preview_id == preview.preview_id, NdtDocumentPreviewRow.saved_json.is_(None),
    ).values(saved_json=saved))
    return result.rowcount == 1
