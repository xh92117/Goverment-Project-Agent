"""Phase report contracts, public approval projections and delivery recovery helpers."""

import hashlib
import json
from typing import Annotated, Any, Literal

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import InjectedToolArg
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.ndt.approval_review import approved_for_presentation, consent_parameters
from app.ndt.approval_store import ApprovalConflict
from app.ndt.delegation import delegation_effect_unknown, delegation_rejection
from app.ndt.document_previews import DocumentPreviewSources
from app.ndt.expert_handoff import Finding
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.kb.handoff import KnowledgeClaim, WikiNavigation
from app.ndt.model_call import restrict_to_delivery
from app.ndt.plan_handoff import PlanMissingInput
from app.ndt.tool_protocol import action_of

_WORKER_ONLY_TOOLS = frozenset({"web_search", "web_fetch", "research_progress", "memory_search", "memory_get"})
_LABELS = {"web_search": "搜索公开资料", "web_fetch": "读取网页", "submit": "提交数据分析",
           "draft_create": "保存草稿", "draft_update": "修改草稿", "result_publish": "发布分析结果",
           "demo_calculate": "保存演示计算结果",
           "analysis_delete": "删除分析任务", "analysis_cancel": "停止分析", "analysis_retry": "重新提交分析",
           "write_conversation_file": "写入会话文件", "write_file": "写入文件", "str_replace": "修改文件",
           "bash": "执行沙箱命令", "stage_continue": "继续当前任务", "tool_allowance": "追加工具调用额度",
           "read_file": "读取文件", "read_conversation_file": "读取会话文件", "ndt_action": "执行获派的项目操作",
           "search_public_knowledge": "检索公共资料", "search_private_knowledge": "检索私有资料",
           "read_public_evidence": "读取公共原文", "read_private_evidence": "读取私有原文"}
_REASONS = {"major_operation": "下一步会提交分析或修改保存的数据，需要你确认。",
            "no_result": "当前阶段尚有未完成事项，请查看进展并选择下一步。",
            "phase_budget": "本阶段的执行额度已用完，继续前需要你确认。",
            "graph_checkpoint": "当前执行需要保存进度并进入下一阶段。",
            "scope_expansion": "下一步涉及本阶段之外的工具范围，需要你确认。",
            "unknown_result": "上次操作的执行结果尚未确认，不能直接重复执行。",
            "resource_changed": "原操作所需的资源已不可用，请调整方案或停止交付。"}
_REASONS["resource_version_changed"] = "文件版本已变化，原操作未执行，请重新确认当前版本。"
_REASONS["phase_time"] = "本阶段执行时间已到，已保存进度，请选择下一步。"
_REASONS["tool_allowance"] = "原工具额度已用完，主智能体申请按列明次数继续。"
_STAGE_DELIVERY_PROMPT = (
    "请调用 stage_progress，说明原任务的实际交付。summary 保留资料限制与不确定性；"
    "remaining 只列原任务尚未完成的义务。原问题已回答并已说明限制时使用 complete 和 remaining=[]。"
    "如果原工单内还有可执行操作，仅因阶段工具次数或时间额度暂停，使用 partial 并列出剩余操作，由系统处理续行授权。"
    "收到 stage_report_required 表示工具调用等待阶段汇报。该调用所需资料和能力仍然可用时，按 partial 汇报。"
    "必需的外部数据或其他用户输入缺失时使用 blocked 并交接已有结果。"
    "读取成功不能代替交付完成，未核实的结论不得称为已完成。"
)


class StageProgress(BaseModel):
    runtime: Annotated[Any, InjectedToolArg] = None
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    outcome: Literal["complete", "partial", "blocked"] = Field(
        description=("complete: original request answered, including verified absence of requested evidence; remaining must be "
                     "empty. partial: necessary original-task work is still executable with assigned tools and available data. "
                     "blocked: required external data/confirmation is missing; hand off verified results and gaps without "
                     "another execution stage. Never claim unsupported conclusions."))
    summary: str = Field(min_length=1, max_length=4000, description="Verified delivery, source limitations and uncertainties. Limitations of the source are not automatically unfinished work.")
    result_body: Annotated[str, StringConstraints(strip_whitespace=False)] | None = Field(default=None,
        description="完整可交付正文，保留用户要求的格式；summary只作有界交接。新合同的纯文本complete必须填写本字段，不能用摘要代替正文。")
    remaining: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(max_length=16,
        description=("Only unfinished obligations of the original user request. Use [] when the requested explanation and its "
                     "limitations have been delivered. Put optional follow-ups, absent source thresholds, and conditions for "
                     "future engineering use in summary unless the original request requires resolving them."))
    missing_inputs: list[PlanMissingInput] = Field(default_factory=list, max_length=8,
        description="仅受阻工单填写必要缺项。每项使用唯一字段键、可直接回答的具体问题及正确的缺项类型。")
    knowledge_claims: list[KnowledgeClaim] = Field(default_factory=list, max_length=64,
        description=("使用知识库时围绕原任务逐项提交关键结论、读取结果正文提供的 source_call_id（如 source_1）、连续原文 quote "
                     "和限制。同一片段的一项事实用一条陈述，不把整段逐句拆分或加入无关事实。不猜测调用编号。只可绑定成功读取的原文，不能绑定生成 Wiki 页。显式 Graph 检索命中关系路径时，至少一条关键结论必须填写 "
                     "graph_search_call_id（复制搜索结果正文的 search_编号）及 graph_hit_index；所有路径出处须已读。未涉及知识库则为空。"))
    wiki_navigation: list[WikiNavigation] = Field(default_factory=list, max_length=8,
        description="关联阅读须提交实际读取的主题页和其 wiki.links 中关联页的 source_call_id。每个已打开的主题页及关联页均须原样读取其自身 wiki.sources 中至少一条出处；其他页面的出处不能代替。出处原文不能冒充关联页。")
    wiki_navigation_not_needed_reason: str = Field(default="", max_length=500,
        description="仅在原任务不需要关联阅读时说明理由；用户明确要求关联页时不得以此省略。")

    @model_validator(mode="before")
    @classmethod
    def populate_remaining_for_missing_inputs(cls, fields):
        if isinstance(fields, dict) and "remaining" not in fields and fields.get("missing_inputs"):
            return {**fields, "remaining": []}
        return fields

    @model_validator(mode="after")
    def check_missing_inputs(self):
        if self.missing_inputs and self.outcome != "blocked":
            raise ValueError("仅受阻阶段可以登记计划节点缺项")
        if len({item.field for item in self.missing_inputs}) != len(self.missing_inputs):
            raise ValueError("每个计划节点缺项必须使用唯一的字段键")
        return self


class QualityStageProgress(StageProgress):
    findings: list[Finding] = Field(max_length=64, description="逐项返回复核对象 target_id、判定、依据和所需修改。缺少独立可核对的对象时交接缺口。")


class DocumentStageProgress(StageProgress):
    document_body: Annotated[str, StringConstraints(strip_whitespace=False)] = Field(max_length=15000,
        description="本次起草的完整 Markdown 业务正文，不含交接说明或 :::ndt-document 显示边界。不能仅在summary声称已输出；原任务不要求起草或无法起草时填空字符串并说明原因。结果无来源时保留待补充，不编造数值或工程结论。")


class PlainTextStageProgress(StageProgress):
    """Unscoped text workers can return a whole draft without guessing from their assignment."""
    document_body: Annotated[str, StringConstraints(strip_whitespace=False)] | None = Field(default=None, min_length=1, max_length=15000)


class CompleteDocumentStageProgress(DocumentStageProgress):
    @model_validator(mode="after")
    def require_complete_body(self):
        if self.outcome == "complete" and not self.document_body.strip():
            raise ValueError("完成文稿必须提供 document_body 中的实际正文")
        return self


class PreviewStageProgress(CompleteDocumentStageProgress):
    preview_sources: DocumentPreviewSources = Field(default_factory=DocumentPreviewSources)


def policy_digest(app_config):
    from deerflow.config.extensions_config import ExtensionsConfig
    path = ExtensionsConfig.resolve_config_path()
    return digest({"subagents": app_config.subagents.model_dump(mode="json"),
                   "sandbox": app_config.sandbox.model_dump(mode="json"),
                   "tools": [tool.model_dump(mode="json") for tool in app_config.tools],
                   "extensions": hashlib.sha256(path.read_bytes()).hexdigest() if path else None})


async def checkpoint_resume_input(graph, config):
    from langgraph.types import Command
    saved = await graph.aget_state(config)
    interrupts = [item for task in saved.tasks for item in task.interrupts]
    if not interrupts and not saved.next:
        raise ApprovalConflict("原执行检查点不可用，不能重新执行副作用。")
    return Command(resume={item.id: True for item in interrupts}) if interrupts else None


def operation_of(call):
    return str(action_of(call).get("operation", call["name"]))


def _tool_batch(request):
    call = request.tool_call
    messages = (getattr(request, "state", None) or {}).get("messages", [])
    return next((message.tool_calls for message in reversed(messages) if isinstance(message, AIMessage)
                 and any(item["id"] == call["id"] for item in message.tool_calls)), [call])


def _evidence_stage_worker(info):
    return info.get("require_stage_report") is True and info.get("expert_role") in {"ndt-standards-expert", "temporary"}


def has_completed_evidence_report(info):
    report = info.get("stage_report") or {}
    return (_evidence_stage_worker(info) and report.get("outcome") == "complete"
            and "knowledge_access" in report and bool(report.get("knowledge_claims")))


def public_approval(row):
    proposal = row["proposal"]
    child = row["phase_id"] != "lead"
    reviewed = approved_for_presentation(row)
    summary = proposal["summary"] if not child else (proposal.get("lead_review") or {}).get("summary", "")
    preview = proposal.get("preview", "") if not child else ""
    if child and reviewed and proposal["operation"] != "stage_continue":
        preview = json.dumps(consent_parameters(proposal), ensure_ascii=False, indent=2)
    queued = (proposal.get("arguments") or {}).get("queued_calls", []) if reviewed else []
    binding = proposal["binding"]
    report_publication = reviewed and proposal["operation"] == "result_publish" and binding.get("report_source")
    if report_publication:
        summary = "将这条已接纳的 IAE 分析结果推送至当前项目。确认后，本次运行会继续生成可编辑的报告草稿。"
    resources = list(proposal["resources"]) or [f"项目 {binding['project_id']}" if binding.get("project_id") else "本次独立对话"]
    for key, label in (("draft", "草稿"), ("dataset", "检测数据"), ("analysis", "分析任务")):
        resource = binding.get(key)
        if isinstance(resource, dict) and (version := resource.get("version", resource.get("revision"))) is not None:
            resources.append(f"{label} {resource.get('id', '')} · 第 {version} 版")
    return {key: row[key] for key in ("approval_id", "phase_id", "revision", "state")} | {
        "reason": "发布报告引用的分析结果需要你确认。" if report_publication else proposal["reason"],
        "summary": summary if reviewed else "请将原申请交回主智能体重新核对。",
        "operation": proposal["operation_label"], "resources": resources if reviewed else [],
        "kind": "stage" if proposal["operation"] == "stage_continue" else "budget" if proposal["operation"] == "tool_allowance" else "operation",
        **({"queued_calls": [{"operation": item["operation"], "targets": item["targets"]} for item in queued]} if queued else {}),
        "preview": preview,
        "tools": binding.get("tools", [proposal["operation_label"]]) if reviewed else [],
        "options": [option for option in proposal["options"] if reviewed or option["id"] in {"adjust", "stop"}],
        "budget": proposal.get("budget") if reviewed else None,
        "decision": None if row["decision"] is None else {key: row["decision"][key] for key in ("option_id", "actor") if key in row["decision"]}}


def _restrict_lead_scope(info):
    """Old phase grants cannot restore worker-only tools to the orchestrator."""
    for key in ("tools", "allowed_tools"):
        if key in info:
            info[key] = [name for name in info[key] if name not in _WORKER_ONLY_TOOLS]
    return info


class DeliveryOnlyMiddleware(AgentMiddleware):
    """Resume a failed final model node without permitting another tool effect."""

    async def awrap_model_call(self, request, handler):
        request = restrict_to_delivery(request)
        allowed = {tool.name for tool in request.tools}
        response = await handler(request.override(messages=[*request.messages,
            HumanMessage(content="本次只接续最终回复。使用已完成委派及已保存成果，说明已核实内容与缺口；不得重新执行工具、创建成果或将候选成果称为已审核。", name="delivery_recovery")]))
        if any(isinstance(message, AIMessage) and (message.invalid_tool_calls
                or any(call.get("name") not in allowed for call in message.tool_calls)) for message in response.result):
            raise ApprovalConflict("最终回复恢复不能发起新的工具调用。")
        return response

    async def awrap_tool_call(self, request, handler):
        raise ApprovalConflict("最终回复恢复不能执行工具。")


async def delivery_handoffs_settled(runtime, store):
    """The final reply can reuse completed worker outputs without more reads."""
    children = list((runtime.get("children") or {}).values())
    active = [child for child in children if not child.get("returned_to_lead")]
    plans = runtime.get("plans") or {}
    return bool(active or plans) and all(not delegation_effect_unknown(child, {"actions": child.get("trace", [])})
            for child in children) and all(
        child.get("status") == "completed" and (response := child.get("response"))
        and not delegation_rejection(response, response.get("delegation_receipt") or {}) for child in active
    ) and all(set(packet["read_pages"]) == set(range(len(packet["pages"])))
              for packet in (runtime.get("knowledge_handoffs") or {}).values()) and await store.delivery_calls_settled(
                  plans.values(), require_plan_delivery=not active)
