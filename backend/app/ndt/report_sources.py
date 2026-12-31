"""Bind reports to accepted conversation results and project publications."""

import re

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select

from app.ndt.datasets import DatasetIntegrityError
from app.ndt.delivery_goals import USER_SUPPLEMENT, worker_scope
from app.ndt.models import NdtActionRow, NdtAnalysisRequestRow
from app.ndt.services import NdtConflictError, NdtNotFoundError
from app.ndt.software import SoftwareMatchRequest, SoftwareService

_RESULT_ID = re.compile(r"(?<![a-f0-9])[a-f0-9]{32}(?![a-f0-9])")


class ReportAnalysisSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    analysis_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    result_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    output_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def idempotency_key(self):
        return f"report-source:{self.result_id}"


async def _accepted_result(operations, analysis_id: str):
    try:
        accepted, recipe_id, _ = await operations.analysis.report_evidence(operations.project_id, analysis_id)
    except (ValueError, DatasetIntegrityError, FileNotFoundError, NdtConflictError, NdtNotFoundError):
        return None
    return accepted, recipe_id


async def _named_software(operations, task: str) -> set[str] | None:
    try:
        matches = await SoftwareService(operations.datasets).match(operations.project_id, SoftwareMatchRequest(goal=task[:2000]))
    except ValueError:
        return None
    named = {item["software_id"] for item in matches["candidates"] if item["goal_match"]}
    return named if len(named) < 2 else None


async def find_report_analysis_source(operations, task: str, *, source: ReportAnalysisSource | None = None):
    """Resolve an exact or unambiguous result from verified reads in this thread."""
    await operations.authorize()
    project = operations.project_id
    supplied_ids = set(_RESULT_ID.findall(task.lower()))
    if source is None and len(supplied_ids) > 1:
        return None
    fields = {key: NdtActionRow.references[key].as_string() for key in ReportAnalysisSource.model_fields}
    statement = select(*(column.label(key) for key, column in fields.items())).where(
        NdtActionRow.owner_user_id == operations.owner,
        NdtActionRow.project_id == project,
        NdtActionRow.thread_id == operations.thread_id,
        NdtActionRow.operation == "result",
        NdtActionRow.state == "succeeded",
        *(column.is_not(None) for column in fields.values()),
    )
    if source is not None:
        statement = statement.where(*(fields[key] == value for key, value in source.model_dump().items()))
    elif supplied_ids:
        supplied_id = next(iter(supplied_ids))
        statement = statement.where(or_(fields["analysis_id"] == supplied_id, fields["result_id"] == supplied_id))
    else:
        named = await _named_software(operations, task)
        if named is None:
            return None
        if named:
            software_id = next(iter(named))
            statement = statement.where(fields["analysis_id"].in_(select(NdtAnalysisRequestRow.analysis_id).where(
                NdtAnalysisRequestRow.owner_user_id == operations.owner,
                NdtAnalysisRequestRow.project_id == project,
                NdtAnalysisRequestRow.recipe_id.startswith(f"{software_id}.", autoescape=True),
            )))
    async with operations.sf() as session:
        rows = (await session.execute(statement.distinct().limit(2))).mappings().all()
    if len(rows) != 1:
        return None
    try:
        selected = ReportAnalysisSource.model_validate(dict(rows[0]))
    except ValueError:
        return None
    evidence = await _accepted_result(operations, selected.analysis_id)
    if evidence is None:
        return None
    accepted, _ = evidence
    if accepted.result_id != selected.result_id or accepted.output_sha256 != selected.output_sha256:
        return None
    return selected, accepted.result_hash


async def find_project_report_source(operations, task: str) -> ReportAnalysisSource | None:
    """Resolve an explicit or unique active publication originating in the current project."""
    await operations.authorize()
    project = operations.project_id
    supplied_ids = set(_RESULT_ID.findall(task.lower()))
    named = set() if supplied_ids else await _named_software(operations, task)
    if named is None:
        return None
    selected = None
    for row in await operations.datasets.projects.list_published_results(project):
        if row.project_id != project or row.source_project_id != project:
            continue
        if supplied_ids and not supplied_ids <= {row.published_result_id, row.source_analysis_id}:
            continue
        evidence = await _accepted_result(operations, row.source_analysis_id)
        if evidence is None:
            continue
        accepted, recipe_id = evidence
        if named and recipe_id.partition(".")[0] not in named:
            continue
        if (accepted.result_id, accepted.result_hash) != (row.source_result_id, row.source_result_hash):
            continue
        try:
            candidate = ReportAnalysisSource(analysis_id=row.source_analysis_id, result_id=accepted.result_id,
                                             output_sha256=accepted.output_sha256)
        except ValueError:
            continue
        if selected is not None:
            return None
        selected = candidate
    return selected


async def analysis_report_plan(
    operations, goal, supplements=(), *, allow_publication=True, source: ReportAnalysisSource | None = None, project_published: bool = False,
):
    """Publish only upon confirmation, then release the report writer on the same run."""
    task = worker_scope(goal.text)
    if not task:
        return None
    task += "".join(USER_SUPPLEMENT + text for item in supplements if (text := worker_scope(item)))
    if len(task) > 6000:
        return None
    project = operations.project_id
    if project_published:
        selected = await find_project_report_source(operations, goal.text)
        if selected is None or (source is not None and selected != source):
            return None
        source, existing = selected, True
    else:
        match = await find_report_analysis_source(operations, task, source=source)
        if match is None:
            return None
        source, result_hash = match
        published = await operations.datasets.projects.list_published_results(project)
        existing = any(row.source_project_id == project and row.source_analysis_id == source.analysis_id
                       and row.source_result_id == source.result_id and row.source_result_hash == result_hash for row in published)
    if not existing and not allow_publication:
        return None
    shared = {
        "user_goal_ids": [goal.id],
        "acceptance": "ndt_action_verified",
        "max_attempts": 1,
        "report_source": source.model_dump(),
    }
    nodes = [] if existing else [{
        **shared,
        "node_id": "publish-report-source",
        "worker": "ndt-data-analyst",
        "task": (
            "为本轮报告发起发布申请。立即调用 publish_result，发布只在对话内获得用户确认后执行。"
            f"analysis_id={source.analysis_id}；target_project_id={project}；"
            f"idempotency_key={source.idempotency_key}。省略 title。"
            "已有任务的分析结果已接纳，无需重新计算。发布成功后调用 stage_progress，声明 complete 且 remaining=[]。"
        ),
        "required_operations": ["result_publish"],
    }]
    create = getattr(goal, "operation", "preview") == "create"
    draft_instruction = (
        "使用选定模板编写正文，调用 create_draft 保存报告并遵循审批。保存只使用刚读取的唯一已发布结果；"
        "若该读取回执提供关联方案版本，则一并绑定。保存成功后，交回与实际保存版本一致的 Markdown 正文。"
        if create else "交回 Markdown 报告正文。"
    )
    nodes.append({
        **shared,
        "node_id": "draft-report",
        "worker": "ndt-report-writer",
        "task": (
            task + "\n先读 list_published_results，使用其中唯一绑定的检测分析结果。"
            "按实际提供的指标、图件和警示撰写。缺少的明细或单位列为待核实。登记信息和工程结论按实际证据分别处理。"
            + draft_instruction + "通过 stage_progress 提交实际使用的来源。"
            "草稿已经组织完成时，资料缺项留在正文中，阶段汇报使用 complete 和 remaining=[]。"
        ),
        "depends_on": [] if existing else ["publish-report-source"],
        "required_operations": ["published_results", "draft_create"] if create else ["published_results"],
        "document_acceptance": {"kind": "report", "intent": "create" if create else "preview", "required_rows": list(goal.required_rows),
                                **({"registered_specimen_scope": True} if goal.registered_specimen_scope else {})},
    })
    return {"operation": "plan", "nodes": nodes}
