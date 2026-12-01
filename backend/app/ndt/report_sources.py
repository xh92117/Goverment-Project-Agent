"""Bind a report to the accepted IAE result previously read in this project conversation."""

import re

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import or_, select

from app.ndt.delivery_goals import USER_SUPPLEMENT, worker_scope
from app.ndt.iae_runtime import RECIPE_ID
from app.ndt.models import NdtActionRow
from app.ndt.services import NdtNotFoundError


class ReportAnalysisSource(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    analysis_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    result_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    output_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")

    @property
    def idempotency_key(self):
        return f"report-source:{self.result_id}"


async def find_report_analysis_source(operations, task):
    """Reuse the most recently read accepted result, or match the task's exact ID."""
    await operations.authorize()
    project = operations.project_id
    supplied_ids = set(re.findall(r"(?<![a-f0-9])[a-f0-9]{32}(?![a-f0-9])", task))
    if len(supplied_ids) > 1:
        return None
    async with operations.sf() as session:
        statement = select(NdtActionRow.references).where(
            NdtActionRow.owner_user_id == operations.owner,
            NdtActionRow.project_id == project,
            NdtActionRow.thread_id == operations.thread_id,
            NdtActionRow.operation == "result",
            NdtActionRow.state == "succeeded",
            NdtActionRow.references["result_id"].as_string().is_not(None),
        )
        if supplied_ids:
            supplied_id = next(iter(supplied_ids))
            statement = statement.where(or_(NdtActionRow.references["analysis_id"].as_string() == supplied_id,
                                            NdtActionRow.references["result_id"].as_string() == supplied_id))
        refs = await session.scalar(statement.order_by(NdtActionRow.created_at.desc(), NdtActionRow.action_id.desc()).limit(1))
    if not refs:
        return None
    try:
        source = ReportAnalysisSource.model_validate({key: refs.get(key) for key in ReportAnalysisSource.model_fields})
        status = await operations.analysis.status(project, source.analysis_id)
    except (ValueError, NdtNotFoundError):
        return None
    if status.recipe_id != RECIPE_ID or status.state != "succeeded":
        return None
    accepted = await operations.analysis.repository.accepted_result(operations.owner, project, source.analysis_id)
    if accepted is None or accepted.result_id != source.result_id or accepted.output_sha256 != source.output_sha256:
        return None
    return source, accepted.result_hash


async def analysis_report_plan(operations, goal, supplements=(), *, allow_publication=True):
    """Publish only upon confirmation, then release the report writer on the same run."""
    task = worker_scope(goal.text)
    if not task:
        return None
    task += "".join(USER_SUPPLEMENT + text for item in supplements if (text := worker_scope(item)))
    if len(task) > 6000:
        return None
    match = await find_report_analysis_source(operations, task)
    if match is None:
        return None
    source, result_hash = match
    project = operations.project_id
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
            "为本轮报告发起发布申请。立即调用 result_publish，发布只在对话内获得用户确认后执行。"
            f"analysis_id={source.analysis_id}；target_project_id={project}；"
            f"idempotency_key={source.idempotency_key}。省略 title。"
            "已有任务的分析结果已接纳，无需重新计算。发布成功后调用 stage_progress，声明 complete 且 remaining=[]。"
        ),
        "required_operations": ["result_publish"],
    }]
    nodes.append({
        **shared,
        "node_id": "draft-report",
        "worker": "ndt-report-writer",
        "task": (
            task + "\n先读 published_results，使用其中唯一绑定的冲击回波图件及其业务数据；"
            "按实际字段引用记录数、图件轴范围及使用限制。登记信息和工程结论按实际证据分别处理。"
            "交回 Markdown 报告正文，并通过 stage_progress 一并提交实际使用的来源。"
            "草稿已经组织完成时，资料缺项留在正文中，阶段汇报使用 complete 和 remaining=[]。"
        ),
        "depends_on": [] if existing else ["publish-report-source"],
        "required_operations": ["published_results"],
        "document_acceptance": {"kind": "report", "intent": "preview", "required_rows": list(goal.required_rows),
                                **({"registered_specimen_scope": True} if goal.registered_specimen_scope else {})},
    })
    return {"operation": "plan", "nodes": nodes}
