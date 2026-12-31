"""Adaptive, server-enforced phase grants and durable human interruptions."""

import asyncio
import copy
import hashlib
import json
import os
import threading
import time
from types import SimpleNamespace
from typing import Annotated, Any, Literal
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import InjectedToolArg
from langgraph.errors import GraphBubbleUp
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.ndt.approval_review import approved_for_presentation, consent_parameters, recovery_context, review_child_request
from app.ndt.approval_store import ApprovalConflict, ApprovalStopped, has_stop_decision
from app.ndt.delegation import delegation_effect_unknown, delegation_rejection
from app.ndt.document_previews import DocumentPreviewSources
from app.ndt.expert_handoff import Finding
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.kb.access_sop import STANDARD_OPERATIONS, STANDARD_READ_OPERATIONS, STANDARD_SEARCH_OPERATIONS
from app.ndt.kb.handoff import KnowledgeClaim, WikiNavigation, annotate_knowledge_result, record_knowledge_result, validate_claims
from app.ndt.message_inspect import _public_standards_replies
from app.ndt.model_call import lock_tool, restrict_to_delivery, unsent_response
from app.ndt.plan_handoff import PlanMissingInput
from app.ndt.roles import PUBLIC_STANDARDS_LOOKUP, READ_ONLY_OPERATIONS
from app.ndt.task_authorization import validate_task_policy
from app.ndt.task_contract import assigned_web_urls, project_read_scope, uses_only_conversation_inputs
from app.ndt.tool_protocol import action_call, action_of, expert_call_denial, tool_field_errors
from app.ndt.worker_context import WorkerExecutionContext, execution_of
from deerflow.runtime.user_context import require_current_user, reset_current_user, set_current_user
from deerflow.sandbox.file_versions import approved_file_versions
from deerflow.tools.mcp_metadata import current_mcp_identity, is_mcp_tool, mcp_read_arguments_match, mcp_read_policy
from deerflow.tools.ndt_protocol import EXPERT_TOOLS, LEAD_MESSAGES, NATIVE_MESSAGES
from deerflow.tools.results import normalize_tool_result, tool_result_outcome

# A plan node keeps its identity across a pause, independently of sibling tasks.
_EVIDENCE_TOOLS = STANDARD_OPERATIONS | {"web_search", "web_fetch", "search_public_knowledge", "search_private_knowledge",
                                        "read_public_evidence", "read_private_evidence"}
_EVIDENCE_OPERATIONS = _EVIDENCE_TOOLS | {PUBLIC_STANDARDS_LOOKUP, "search", "evidence", "materials_search", "materials_read"}
_READ_TOOLS = _EVIDENCE_TOOLS | {"read_conversation_file", "read_file", "ls", "glob", "grep", "tool_search", "memory_search", "memory_get",
                                "read_knowledge_handoff", "read_result"}
_CONTROL_TOOLS = {"research_progress", "research_review", "research_extend", "stage_progress", "ask_clarification"}
_WORKER_ONLY_TOOLS = frozenset({"web_search", "web_fetch", "research_progress", "memory_search", "memory_get"})
_CONTROL_OPERATIONS = {"delegate", "delegate_temporary", "plan"}
_PHASE_WRITES = {"draft_create", "draft_update", "submit", "analysis_cancel", "analysis_retry", "wait_parameters", "resume", "demo_calculate"}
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


class ApprovalRuntime:
    """One logical run's controller; SQL always runs on its owning Gateway loop."""

    def __init__(self, store, *, config, app_config, saved=None, task_policy=None, principal_check=None, task_contract=None):
        self.store, self.config, self.app_config = store, copy.deepcopy(config), app_config
        self.auto_approve_tools = next((self.config[key]["ndt_auto_approve_tools"]
            for key in ("context", "configurable") if "ndt_auto_approve_tools" in (self.config.get(key) or {})), False) is True
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self.proposal_lock = asyncio.Lock()
        self.effect_lock = asyncio.Lock()
        self.active_effects = {}
        self.lead_model = None
        self.review_operations = self.review_memory = None
        self.state_lock = threading.RLock()
        self.state = copy.deepcopy(saved or {"children": {}, "plans": {}, "allowed_tools": [], "stopped": False})
        self.state.setdefault("children", {})
        self.state.setdefault("plans", {})
        if task_policy is not None:
            if saved is not None:
                raise ApprovalConflict("恢复运行不能重新签发任务授权。")
            self.state["task_policy"] = copy.deepcopy(task_policy)
        self.principal_check = principal_check
        policy = self.task_policy
        if task_contract is not None:
            if saved is not None:
                raise ApprovalConflict("恢复运行不能重新签发任务合同。")
            self.state["task_contract"] = copy.deepcopy(task_contract)
        self.result_refs = None
        if self.task_contract is not None:
            from app.ndt.result_refs import ResultReferences
            self.result_refs = ResultReferences(self, self.result_binding_for_phase)
        if policy is not None and not callable(principal_check):
            raise ApprovalConflict("任务授权缺少当前身份校验，未开始执行。")
        if "lead" in self.state:
            _restrict_lead_scope(self.state["lead"])
        self.approvals = []
        self.research = None
        if policy is not None:
            from app.ndt.research import ResearchRun
            if saved is not None and not isinstance(self.state.get("research"), dict):
                raise ApprovalConflict("任务累计预算记录不可用，未继续执行。")
            try:
                self.research = (ResearchRun.restore(app_config.subagents.research, self.state.get("research"),
                    persist_budget=self.persist, budget_policy_version=policy["budget_policy_version"])
                    if saved is not None else ResearchRun(app_config.subagents.research,
                    persist_budget=self.persist, budget_policy_version=policy["budget_policy_version"]))
            except (TypeError, ValueError, KeyError) as exc:
                raise ApprovalConflict("任务累计预算记录不可用，未继续执行。") from exc
            self.research.pause_clock()
            self.research.authorize_tool_allowance = self.authorize_tool_allowance
            self.research.before_model_send = self.before_model_send
        elif isinstance(self.state.get("research"), dict) and "budget_policy_version" in self.state["research"]:
            raise ApprovalConflict("累计预算缺少对应任务授权，不能按旧运行恢复。")
        self.bridge = None
        self.execution_trace = None
        self._trace_approval_states = {}
        self.active = False
        self.graph = None
        self.graph_config = None

    @property
    def task_policy(self):
        if "task_policy" not in self.state:
            return None
        return validate_task_policy(self.state["task_policy"], owner=self.store.owner,
            thread_id=self.store.thread_id, project_id=self.store.project_id, run_id=self.store.run_id)

    @property
    def automatic_task_allocation(self):
        return self.task_policy is not None and not any(
            (self.config.get(key) or {}).get("ndt_auto_approve_tools") is False for key in ("context", "configurable"))

    @property
    def task_contract(self):
        if "task_contract" not in self.state:
            return None
        from app.ndt.task_contract import validate_task_contract
        return validate_task_contract(self.state["task_contract"], self.task_policy)

    @property
    def task_contract_ref(self):
        from app.ndt.task_contract import contract_reference
        contract = self.task_contract
        return contract_reference(contract) if contract is not None else None

    async def bind_task_goals(self, goals):
        from app.ndt.task_contract import bind_contract_goals
        with self.state_lock:
            contract = self.task_contract
            if contract is None:
                return
            previous = self.state["task_contract"]
            updated = bind_contract_goals(contract, goals)
            self.state["task_contract"] = updated
        try:
            await self.persist()
        except BaseException:
            with self.state_lock:
                if self.state.get("task_contract") is updated:
                    self.state["task_contract"] = previous
            raise

    def selected_inputs(self, goal_ids, *, selected_refs=None):
        from app.ndt.task_contract import selected_contract_inputs
        contract = self.task_contract
        if contract is None:
            return []
        inputs = selected_contract_inputs(contract, goal_ids)
        if selected_refs is not None:
            if (not isinstance(selected_refs, list) or not all(isinstance(ref, str) for ref in selected_refs)
                    or set(selected_refs) - {source["input_ref"] for source in inputs}):
                raise ApprovalConflict("计划节点的输入选择不属于当前成果合同。")
            inputs = [source for source in inputs if source["input_ref"] in selected_refs]
        return inputs

    async def validate_plan_input_source(self, source_ref, recipient_fields):
        from app.ndt.conversation_files import conversation_input_binding
        contract = self.task_contract
        if (contract is None or contract["state"] != "ready" or not isinstance(source_ref, dict)
                or not recipient_fields):
            raise PermissionError("计划补充输入缺少当前合同引用。")
        if source_ref.get("kind") == "goal_context":
            from app.ndt.delivery_goals import worker_scope
            goal = next((row for row in contract["goals"] if row["id"] == source_ref.get("goal_id")), None)
            quote = source_ref.get("quote")
            if (goal is None or not isinstance(quote, str) or not quote.strip() or len(quote) > 2000
                    or not any(quote in text for text in [worker_scope(goal["text"]), *goal["worker_context"]])):
                raise PermissionError("已有文字输入必须逐字来自该目标获准的工单范围。")
            return {"kind": "goal_context", "goal_id": goal["id"], "quote": quote, "value": quote,
                "input_ref": digest([self.task_contract_ref, goal["id"], quote]),
                "content_hash": hashlib.sha256(quote.encode()).hexdigest(), "allowed_goal_ids": [goal["id"]]}
        source = contract["inputs"].get(source_ref.get("input_ref"))
        owners = [goal["id"] for goal in contract["goals"] if source and source["input_ref"] in goal["input_refs"]]
        if not source or not owners or source_ref.get("content_hash") != source["content_hash"]:
            raise PermissionError("该输入未绑定到当前成果合同。")
        checked = await asyncio.to_thread(conversation_input_binding, owner=self.store.owner,
            thread_id=self.store.thread_id, input_ref=source["input_ref"], inputs=[source])
        return {**checked, "allowed_goal_ids": owners}

    def result_binding_for_phase(self, phase_id):
        contract = self.task_contract
        with self.state_lock:
            child = self.state["children"].get(phase_id)
            if contract is None or contract["state"] != "ready" or not child or not child.get("attempt_id"):
                raise ApprovalConflict("成果缺少当前合同及实际子任务尝试。")
            goals = child.get("budget_goal_ids") or (child.get("review_scope") or {}).get("user_goal_ids") or []
            self.selected_inputs(goals)
            return {"version": 1, "contract_revision": contract["revision"],
                    "attempt_id": child["attempt_id"], "goal_ids": list(goals)}

    async def execution_identity(self):
        """Refresh through authenticated ingress before any new execution effect."""
        self.check_identity()
        policy = self.task_policy
        if self.principal_check is None:
            if policy is not None:
                raise ApprovalConflict("任务授权缺少当前身份校验。")
            return require_current_user()
        user = await self.on_owner_loop(self.principal_check, policy)
        if user is None or str(user.id) != self.store.owner:
            raise PermissionError("Execution approval identity mismatch")
        return user

    async def before_model_send(self):
        user = await self.execution_identity()
        if await self.check_stopped():
            raise ApprovalConflict("本次运行已停止，未发送新的模型请求。")
        return user

    async def invoke_phase_model(self, info, invoke, *, marker=None):
        # Persist before a possible send. Errors and cancellations remain charged.
        with self.state_lock:
            info["model_calls"] += 1
            if marker:
                info[marker] = True
        await self.persist()
        try:
            response = await invoke()
            unsent = unsent_response(response)
            if unsent is not None:
                with self.state_lock:
                    info["model_calls"] -= 1
                    if marker:
                        info.pop(marker, None)
                return unsent
            return response
        finally:
            await self.persist()

    async def conversation_outputs(self, child=None, *, selected_refs=None):
        from app.ndt.task_outputs import task_conversation_outputs
        outputs = await self.on_owner_loop(task_conversation_outputs, self.store)
        if selected_refs is not None:
            if len(selected_refs) > 16:
                raise PermissionError("单个工单最多绑定 16 个会话文件成果。")
            with self.state_lock:
                handed_off = {item["output_ref"] for phase in self.state["children"].values()
                    if phase.get("status") == "completed" and (phase.get("response") or {}).get("execution_status") == "completed"
                    for item in phase["response"].get("delegation_receipt", {}).get("conversation_outputs", [])}
            selected = {item["output_ref"]: item for item in outputs if item["output_ref"] in selected_refs}
            if set(selected_refs) - handed_off or set(selected) != set(selected_refs):
                raise PermissionError("委派的文件引用缺少当前任务的真实完成回执。")
            from app.ndt.conversation_files import conversation_file_binding
            from deerflow.sandbox.file_versions import FileVersionConflict
            for output in selected.values():
                try:
                    await asyncio.to_thread(conversation_file_binding, owner=self.store.owner, thread_id=self.store.thread_id,
                        project_id=self.store.project_id, run_id=self.store.run_id, phase_id=output["writer_phase_id"],
                        output_ref=output["output_ref"], expected_hash=output["content_hash"], outputs=[output])
                except FileVersionConflict as exc:
                    raise PermissionError("交接文件已在本任务之外变化，未启动或恢复执行。") from exc
            return list(selected.values())
        if child is None:
            return outputs
        versions = child.info.get("input_output_versions", {})
        return [item for item in outputs if item["creator_phase_id"] == child.phase_id or item["writer_phase_id"] == child.phase_id
                or versions.get(item["output_ref"]) == item["content_hash"]]

    @property
    def journal_state(self):
        return self.state.get("journal")

    @journal_state.setter
    def journal_state(self, value):
        with self.state_lock:
            self.state["journal"] = value

    async def on_owner_loop(self, func, *args, **kwargs):
        if asyncio.get_running_loop() is self.loop:
            return await func(*args, **kwargs)
        future = asyncio.run_coroutine_threadsafe(func(*args, **kwargs), self.loop)
        return await asyncio.wrap_future(future)

    async def initialize(self):
        if self.task_policy is not None or self.principal_check is not None:
            await self.execution_identity()
        await self.refresh()
        await self.persist()

    def check_identity(self):
        if str(require_current_user().id) != self.store.owner:
            raise PermissionError("Execution approval identity mismatch")

    def pending(self):
        return [row for row in self.approvals if row["state"] == "pending"]

    async def persist(self):
        await self.on_owner_loop(self._persist)

    async def _persist(self, status=None):
        async with self.lock:
            with self.state_lock:
                saved = copy.deepcopy({key: value for key, value in self.state.items()
                                       if key != "research" or self.research is None})
            if self.research is not None:
                saved["research"] = self.research.export_state()
            await self.store.save(config=self.config, runtime=saved,
                                  state=status or ("waiting_approval" if self.pending() else "running"))

    async def start_segment(self, bridge):
        self.bridge = bridge
        self.active = True
        if self.research is not None:
            self.research.resume_clock()

    async def prepare_input(self, graph, config, initial):
        from langgraph.types import Command
        if self.state.get("delivery_only"):
            saved = await graph.aget_state(config)
            checkpoint_id = (saved.config or {}).get("configurable", {}).get("checkpoint_id")
            if (not self.state.get("delivery_checkpoint") or checkpoint_id != self.state["delivery_checkpoint"]
                    or saved.next != ("model",) or any(task.interrupts for task in saved.tasks)):
                raise ApprovalConflict("最终回复检查点已变化，不能接续该运行。")
            self.graph, self.graph_config = graph, config
            return None
        self.graph, self.graph_config = graph, config
        return await checkpoint_resume_input(graph, config) if isinstance(initial, Command) else initial

    async def finish_segment(self):
        if self.research is not None:
            self.research.pause_clock()
        self.active = False
        await self.persist()
        return bool(self.pending())

    async def settle(self, status):
        if self.research is not None:
            self.research.pause_clock()
        self.active = False
        self.state.pop("delivery_checkpoint", None)
        if status == "error" and self.graph is not None:
            try:
                if (not self.state.get("stopped") and not self.pending() and await delivery_handoffs_settled(self.state, self.store)
                        and not (self.research is not None and self.research.pending_reviews())):
                    saved = await self.graph.aget_state(self.graph_config)
                    if (saved.next == ("model",) and any(task.error for task in saved.tasks)
                            and not any(task.interrupts for task in saved.tasks)):
                        self.state["delivery_checkpoint"] = saved.config["configurable"]["checkpoint_id"]
                        self.state["delivery_policy"] = policy_digest(self.app_config)
            except Exception:
                # Missing evidence disables recovery; never mask the original failure.
                self.state.pop("delivery_checkpoint", None)
        await self.on_owner_loop(self._persist, status)

    async def refresh(self):
        self.approvals = await self.store.list()
        changed = False
        with self.state_lock:
            for row in self.approvals:
                decision = row.get("decision") or {}
                if row["state"] == "decided" and decision.get("actor") == "lead" and decision.get("option_id") == "decline":
                    changed |= self._return_to_lead(row["phase_id"], row["approval_id"], row["proposal"]["lead_review"]["summary"])
                if (row["phase_id"] != "lead" and row["state"] == "decided"
                        and decision.get("option_id") == "adjust"):
                    changed |= self._return_to_lead(row["phase_id"], row["approval_id"], decision["instruction"],
                        uncertain=row["proposal"].get("reason_code") == "unknown_result")
        if has_stop_decision(self.approvals):
            with self.state_lock:
                self.state["stopped"] = True
        self._trace_approvals()
        if changed:
            await self.persist()

    async def check_stopped(self):
        if not self.state.get("stopped") and await self.on_owner_loop(self.store.execution_stopped):
            with self.state_lock:
                self.state["stopped"] = True
            await self.on_owner_loop(self.refresh)
        return self.state.get("stopped", False)

    def attach_execution_trace(self, trace):
        # Display observer only; never put it in persisted authorization state.
        self.execution_trace = trace
        self._trace_approval_states.clear()
        self._trace_approvals()

    def _trace_approvals(self):
        if self.execution_trace is None:
            return
        for row in self.approvals:
            choice = (row.get("decision") or {}).get("option_id")
            state = (row["revision"], row["state"], choice)
            if self._trace_approval_states.get(row["approval_id"]) == state:
                continue
            self._trace_approval_states[row["approval_id"]] = state
            status = "waiting" if row["state"] == "pending" else "cancelled" if choice in {"stop", "decline"} or row["state"] == "cancelled" else "completed" if row["state"] == "decided" else "unconfirmed"
            detail = {"once": "已授权本次操作", "phase": "已授权本阶段继续", "adjust": "已选择调整策略或范围", "stop": "已选择停止执行"}.get(choice, "等待确认" if status == "waiting" else "原申请已失效")
            if row["state"] == "decided" and (row.get("decision") or {}).get("actor") == "lead":
                detail = "主智能体已退回额度申请" if choice == "decline" else "主智能体已批准工具额度"
            self.execution_trace.update("approval:" + row["approval_id"], kind="tool", actor_id="lead",
                actor_label="主智能体", title="审批：" + row["proposal"]["operation_label"], status=status, detail=detail,
                ended_at=None if status == "waiting" else time.time() * 1000, persist=True)

    async def notify(self):
        self._trace_approvals()
        if self.bridge is not None:
            await self.bridge.publish(self.store.run_id, "approval", {
                "run_id": self.store.run_id, "status": "waiting_approval" if self.pending() else "running",
                "approvals": [public_approval(row) for row in self.approvals]})

    async def request(self, phase_id, *, reason, operation, arguments, binding, summary="", preview="", budget=None, invocation_id=""):
        return await self.on_owner_loop(self._request, phase_id, reason=reason, operation=operation,
            arguments=arguments, binding=binding, summary=summary, preview=preview, budget=budget, invocation_id=invocation_id)

    async def authorize_tool_allowance(self, *, scope, calls, summary, resources):
        """Approve a bounded new allocation. The tool still enforces its own limits at admission."""
        self.check_identity()
        if not calls or self.research is not None and not self.research.can_continue_work():
            return False
        if self.automatic_task_allocation:
            await self.execution_identity()
            return (not await self.check_stopped() and all(type(value) is int and value > 0 for value in calls.values())
                    and self.research.stage_capacity(model_calls=1, tool_calls=sum(calls.values()))["reason"] is None)
        lead = ApprovalMiddleware(self).phase_info()
        args = {"scope": scope, "calls": calls, "strategy_hash": digest(summary)}
        binding = {"owner": self.store.owner, "thread_id": self.store.thread_id, "project_id": self.store.project_id,
                   "phase_id": "lead", "stage": lead["stage"], "operation": "tool_allowance",
                   "tools": list(calls), "policy_hash": policy_digest(self.app_config), "display": resources}
        row = await self.request("lead", reason="tool_allowance", operation="tool_allowance", arguments=args,
            binding=binding, summary=summary, budget={"requested_calls": calls}, invocation_id=digest(args))
        choice, approved = await self.resolve(row, return_row=True)
        return (choice == "once" and approved["proposal"]["binding"] == binding
                and approved["proposal"]["arguments_hash"] == digest(args)
                and (self.research is None or self.research.can_continue_work())
                and recovery_context(self, lead, approved["proposal"])["can_continue"])

    def _return_to_lead(self, phase_id, ticket, feedback, *, uncertain=False):
        feedbacks = self.state.setdefault("lead_feedback", {})
        if ticket in feedbacks:
            return False
        child = self.state["children"].get(phase_id)
        if child:
            child.pop("instruction", None)
            child["returned_to_lead"] = ticket
            if uncertain:
                child["effect_status"] = "unknown"
        feedbacks[ticket] = {"phase_id": phase_id, "scope": (child or {}).get("review_scope", {}), "feedback": feedback}
        return True

    async def reserve_review_call(self):
        self.check_identity()
        if await self.check_stopped():
            raise ApprovalConflict("本次运行已停止。")
        with self.state_lock:
            info = ApprovalMiddleware(self).phase_info()
            if info["model_calls"] >= self.app_config.subagents.approvals.max_model_calls_per_phase or info.get("lease_calls") == 0:
                raise ApprovalConflict("主智能体本阶段复核额度已用完。")
            info["model_calls"] += 1
        await self.persist()

    async def _request(self, phase_id, **kwargs):
        if phase_id == "lead" and kwargs["operation"] in _WORKER_ONLY_TOOLS:
            raise PermissionError("主智能体不能申请子智能体的执行工具，请先委派。")
        async with self.proposal_lock:
            if stopped := await self.store.stop_decision():
                await self.refresh()
                return stopped
            argument_hash = digest(kwargs["arguments"])
            if kwargs["reason"] == "unknown_result":
                for previous in self.approvals:
                    if previous.get("grant") and previous["state"] == "decided" and previous["grant"]["binding"] == kwargs["binding"]:
                        await self.store.invalidate(previous["approval_id"])
                        previous["state"], previous["grant"] = "stale", None
            for row in reversed(self.approvals):
                proposal = row["proposal"]
                if (row["phase_id"] == phase_id and row["state"] in {"pending", "decided"}
                        and proposal["reason_code"] == kwargs["reason"]
                        and proposal["arguments_hash"] == argument_hash
                        and proposal.get("invocation_id", "") == kwargs["invocation_id"]
                        and proposal["binding"] == kwargs["binding"]):
                    return row
            operation, reason = kwargs["operation"], kwargs["reason"]
            options = []
            exhausted = False
            if operation in {"stage_continue", "tool_allowance"} and self.research is not None:
                exhausted = not self.research.can_continue_work()
            if reason not in {"unknown_result", "resource_changed"} and not exhausted:
                options.append({"id": "once", "label": "允许本次追加" if operation == "tool_allowance" else "仅允许下一步",
                    "description": "按本申请列出的工具和次数追加。" if operation == "tool_allowance" else
                    "最多执行 1 次工具操作，之后可汇总已有结果。" if operation == "stage_continue" else "执行列明的操作 1 次。"})
                if operation in _PHASE_WRITES or operation == "stage_continue":
                    options.append({"id": "phase", "label": "允许本阶段继续", "description": "仅在列明的工具、资源和额度内执行。"})
            options.extend([{"id": "adjust", "label": "调整策略或范围", "description": "交由主智能体重新评估并安排后续工作。"},
                            {"id": "stop", "label": "停止并交付已有结果", "description": "结束本次任务，保留已完成内容和缺口。"}])
            boundary = (kwargs["budget"] or {}).get("boundary")
            reason_text = _REASONS[reason]
            if reason == "phase_budget":
                reason_text = {"tool_calls": "本阶段的工具次数已用完，继续执行需要追加额度。",
                               "model_calls": "本阶段的模型次数已用完，继续处理需要确认。",
                               "single_step": "上一次单步授权已用完，仍有待执行的工作。"}.get(boundary, reason_text)
            proposal = {"reason_code": reason, "reason": reason_text, "operation": operation,
                "operation_label": _LABELS.get(operation, operation), "arguments_hash": argument_hash,
                "binding": kwargs["binding"], "invocation_id": kwargs["invocation_id"], "resources": kwargs["binding"].get("display", []),
                "arguments": copy.deepcopy(kwargs["arguments"]),
                "summary": kwargs["summary"][:2000], "preview": kwargs["preview"],
                "budget": kwargs["budget"], "options": options}
            info = self.state.get("lead", {}) if phase_id == "lead" else self.state["children"].get(phase_id, {})
            auto_stage = (operation == "stage_continue" and reason == "phase_budget"
                          and boundary == "tool_calls"
                          and set(info.get("allowed_tools", info.get("tools", []))) == set(kwargs["binding"].get("tools", [])))
            auto = self.auto_approve_tools and not exhausted and (auto_stage or operation == "tool_allowance" and phase_id == "lead")
            lead_choice = None
            if phase_id != "lead" or auto:
                proposal["auto_review"] = auto
                expected = {"phase_id": phase_id, "owner": self.store.owner, "thread_id": self.store.thread_id,
                            "project_id": self.store.project_id, "operation": operation, "policy_hash": policy_digest(self.app_config)}
                try:
                    review = await review_child_request(self, self.state["children"].get(phase_id), proposal, expected_scope=expected)
                except GraphBubbleUp:
                    raise
                except Exception as exc:
                    if not auto:
                        if isinstance(exc, (ValueError, PermissionError, RuntimeError)):
                            with self.state_lock:
                                self._return_to_lead(phase_id, digest([phase_id, argument_hash]), "本次申请未通过主审，需重新核对执行范围或可用额度。")
                            await self.persist()
                        raise
                    review = {"decision": "return_to_lead", "summary": "主智能体未能核准本次额度，保留已有进展。"}
                if review["decision"] != "present":
                    if not auto:
                        with self.state_lock:
                            self._return_to_lead(phase_id, digest([phase_id, argument_hash]), review["summary"])
                        await self.persist()
                        raise ApprovalConflict("主智能体已退回原子任务。")
                    lead_choice = "decline"
                proposal["lead_review"] = review
            if auto and lead_choice is None:
                lead_choice = "phase" if auto_stage else "once"
            try:
                row = (await self.store.create(phase_id, proposal, lead_choice=lead_choice) if lead_choice
                       else await self.store.create(phase_id, proposal))
            except ApprovalStopped as exc:
                await self.refresh()
                row = exc.decision
            else:
                self.approvals.append(row)
                with self.state_lock:
                    if lead_choice == "decline":
                        self._return_to_lead(phase_id, row["approval_id"], proposal["lead_review"]["summary"])
                    if row["state"] == "pending" and phase_id in self.state["children"]:
                        self.state["children"][phase_id]["status"] = "waiting_approval"
        await self._persist()
        await self.notify()
        return row

    async def wait(self, row):
        """The resume value is only a wake-up; the DB decision is authoritative."""
        await self.persist()
        while True:
            current = await self.on_owner_loop(self.store.get, row["approval_id"])
            stopped = await self.on_owner_loop(self.store.stop_decision)
            if stopped is not None:
                await self.on_owner_loop(self.refresh)
                return "stop", stopped
            if current["state"] == "decided":
                return current["decision"]["option_id"], current
            interrupt({"approval_id": row["approval_id"]})

    async def resolve(self, row, *, return_row=False):
        choice, current = await self.wait(row)
        if choice == "decline":
            return ("return_to_lead", current) if return_row else "return_to_lead"
        if choice == "stop":
            with self.state_lock:
                self.state["stopped"] = True
            await self.persist()
            return ("stop", current) if return_row else "stop"
        if current["phase_id"] != "lead" and choice != "adjust" and not approved_for_presentation(current):
            with self.state_lock:
                self._return_to_lead(current["phase_id"], current["approval_id"], "原申请需按当前资源和执行范围重新审核。")
            await self.persist()
            return ("return_to_lead", current) if return_row else "return_to_lead"
        if choice == "adjust":
            instruction = current["decision"]["instruction"]
            if current["phase_id"] != "lead" or current["proposal"]["operation"] == "tool_allowance":
                with self.state_lock:
                    self._return_to_lead(current["phase_id"], current["approval_id"], instruction,
                        uncertain=current["proposal"].get("reason_code") == "unknown_result")
                await self.persist()
                return ("return_to_lead", current) if return_row else "return_to_lead"
            info = self.state["lead"]
            budget = self.research.snapshot() if self.research is not None else {}
            budget.update(phase_model_calls=self.app_config.subagents.approvals.max_model_calls_per_phase,
                          phase_tool_calls=self.app_config.subagents.approvals.max_tool_calls_per_phase)
            # Follow the saved adjustment chain before checking today's tool
            # scope, so a catalogue change cannot discard a later instruction.
            replacement = next((item for item in self.approvals if item["phase_id"] == current["phase_id"]
                and item["state"] in {"pending", "decided"}
                and item["proposal"]["operation"] == "stage_continue"
                and not item["proposal"]["arguments"].get("previous_approval")
                and item["proposal"]["arguments"].get("proposal") == current["approval_id"]
                and item["proposal"]["arguments"].get("instruction") == instruction), None)
            if replacement is None:
                replacement = await self.request(current["phase_id"], reason="scope_expansion",
                    operation="stage_continue",
                    arguments={"proposal": current["approval_id"], "instruction": instruction},
                    binding={**current["proposal"]["binding"], "operation": "stage_continue", "tools": info["tools"]},
                    summary="调整后的阶段方案：保留已有资料，按新要求重新规划尚未完成的任务。\n用户要求：" + instruction,
                    preview="1. 根据新要求重新整理剩余目标：" + instruction +
                            "\n2. 在列明的工具、资源和剩余额度内进行读取与核验。" +
                            "\n3. 原操作不执行；后续提交、修改、发布或删除仍须另行授权。",
                    budget=budget, invocation_id=row["proposal"].get("invocation_id", ""))
            choice, replacement = await self.resolve(replacement, return_row=True)
            if choice == "stop":
                return (choice, replacement) if return_row else choice
            instruction = replacement["proposal"]["arguments"].get("instruction", instruction)
            current = replacement
            with self.state_lock:
                info = self.state["lead"] if current["phase_id"] == "lead" else self.state["children"][current["phase_id"]]
                info["instruction"] = instruction
                info["adjusted_invocation"] = row["proposal"].get("invocation_id", "")
                cancelled = info.setdefault("cancelled_tool_calls", [])
                cancelled.extend(call_id for call_id in row["proposal"]["arguments"].get("tool_call_ids", []) if call_id not in cancelled)
        if choice in {"once", "phase"} and current["proposal"]["operation"] == "stage_continue":
            proposal = current["proposal"]
            info = self.state["lead"] if current["phase_id"] == "lead" else self.state["children"][current["phase_id"]]
            if (proposal["binding"].get("policy_hash") != policy_digest(self.app_config)
                    or proposal["binding"].get("tools") != info["tools"]):
                budget = self.research.snapshot() if self.research is not None else {}
                budget.update(phase_model_calls=self.app_config.subagents.approvals.max_model_calls_per_phase,
                              phase_tool_calls=self.app_config.subagents.approvals.max_tool_calls_per_phase)
                replacement = await self.request(current["phase_id"], reason="scope_expansion", operation="stage_continue",
                    arguments={**proposal["arguments"], "previous_approval": current["approval_id"]},
                    binding={**proposal["binding"], "policy_hash": policy_digest(self.app_config), "tools": info["tools"]},
                    summary="工具范围或策略配置已变化，请按当前方案重新确认。\n" + proposal["summary"],
                    preview=proposal["preview"], budget=budget, invocation_id=proposal.get("invocation_id", ""))
                choice, current = await self.resolve(replacement, return_row=True)
        return (choice, current) if return_row else choice

    async def apply_stage(self, approved, choice, child):
        """Persist the lease and its application marker together, once per decision."""
        return await self._apply_stage(approved["proposal"], choice, child, approved["approval_id"])

    async def allocate_stage(self, proposal, child):
        """Allocate already authorized work without inventing a human decision."""
        if not self.automatic_task_allocation:
            return False
        key = digest(["task_stage", self.store.run_id, proposal["binding"], proposal["reason_code"]])
        return await self._apply_stage(proposal, "phase", child, key, automatic=True)

    async def _apply_stage(self, proposal, choice, child, transition_id, *, automatic=False):
        if choice not in {"once", "phase"}:
            return
        self.check_identity()
        if self.task_policy is not None:
            await self.execution_identity()
        if await self.check_stopped():
            return False
        application_key = "applied_task_stages" if automatic else "applied_stage_approvals"
        with self.state_lock:
            info = self.state["lead"] if child is None else child.info
            if transition_id in info.get(application_key, []):
                return True
        access_valid = True
        operations = child.operations if child is not None and child.operations is not None else self.review_operations
        if operations is not None and callable(getattr(operations, "revalidate_evidence", None)):
            try:
                await operations.revalidate_evidence()
            except (PermissionError, ValueError):
                access_valid = False
        async with self.lock:
            with self.state_lock:
                info = self.state["lead"] if child is None else child.info
                if child is None:
                    _restrict_lead_scope(info)
                applied = info.setdefault(application_key, [])
                if transition_id in applied:
                    return True
                binding = proposal["binding"]
                valid_scope = (binding.get("stage") == info["stage"]
                    and binding.get("phase_id") == info["phase_id"]
                    and binding.get("owner") == self.store.owner and binding.get("thread_id") == self.store.thread_id
                    and binding.get("project_id") == self.store.project_id
                    and binding.get("tools") == info["tools"] and binding.get("policy_hash") == policy_digest(self.app_config)
                    and (child is None or binding.get("assignment_sha256") == digest(info.get("review_scope", {}))))
                batch = child.batch if child is not None else None
                if batch is not None:
                    child.snapshot_batch()
                recovery = recovery_context(self, info, proposal, batch=batch)
                capacity = (self.research.stage_capacity(model_calls=self.app_config.subagents.approvals.max_model_calls_per_phase,
                    tool_calls=self.app_config.subagents.approvals.max_tool_calls_per_phase) if self.task_policy is not None else None)
                if capacity and capacity["reason"]:
                    recovery.update(can_continue=False, reason_code=capacity["reason"], next_actions=["deliver_existing_evidence"])
                if automatic and recovery["can_continue"] and proposal["reason_code"] in {"no_result", "phase_time", "graph_checkpoint"}:
                    scope = info.get("budget_goal_ids") or (info.get("review_scope") or {}).get("user_goal_ids") or []
                    admitted = self.research.reserve_recovery(digest(["stage_recovery", sorted(scope)]), transition_id)
                    if not admitted:
                        recovery.update(can_continue=False, reason_code="recovery_budget_exhausted", next_actions=["deliver_existing_evidence"])
                renewed = False
                if valid_scope and access_valid and recovery["can_continue"] and batch is not None and batch.stage_requires_renewal:
                    renewed = batch.renew(required=recovery.get("required_web_tools", ()))
                    if not renewed:
                        # A sibling may reserve the remaining request capacity after preflight.
                        recovery.update(can_continue=False, reason_code="web_batch_unavailable", next_actions=["deliver_existing_evidence"])
                if not valid_scope or not access_valid or not recovery["can_continue"]:
                    self._return_to_lead(info["phase_id"], transition_id,
                        "本次续行未应用：" + ("当前来源许可或完整性未通过。" if not access_valid else "原授权缺少当前范围绑定或范围已变化，需重新评估。" if not valid_scope else
                        recovery["reason_code"] + "；下一步：" + "、".join(recovery["next_actions"])))
                    saved = copy.deepcopy(self.state)
                    if self.research is not None:
                        saved["research"] = self.research.export_state()
                    # Keep counters, receipts and application markers untouched on rejection.
                    denied = True
                else:
                    denied = False
            if denied:
                await self.store.save(config=self.config, runtime=saved,
                    state="waiting_approval" if self.pending() else "running")
                return False
            with self.state_lock:
                shown = proposal.get("budget") or {}
                ceiling = self.app_config.subagents.approvals.max_tool_calls_per_phase
                if capacity:
                    ceiling = min(ceiling, capacity["tool_calls"])
                info.update(model_calls=0, stage_tool_calls=0, successful_calls=0,
                            stage_tool_limit=min(ceiling, shown.get("next_phase_tool_calls", shown.get("phase_tool_calls", ceiling))),
                            stage=info["stage"] + 1, lease_calls=1 if choice == "once" else None,
                            allowed_tools=list(info["tools"]))
                applied.append(transition_id)
                info.pop("stage_approval_id", None)
                info.pop("stage_report", None)
                info.pop("budget_handoff", None)
                info.pop("report_requested", None)
                info.pop("single_step_summary_used", None)
                info.pop("single_step_review_used", None)
                info.pop("single_step_calls", None)
                if choice == "once" and (queued := proposal["arguments"].get("queued_calls")):
                    info["single_step_calls"] = {item["id"]: item["signature"] for item in queued}
                if child:
                    child.reset_execution_window()
                    child.snapshot_batch(renewed=renewed)
                saved = copy.deepcopy(self.state)
            if self.research is not None:
                saved["research"] = self.research.export_state()
            await self.store.save(config=self.config, runtime=saved,
                                  state="waiting_approval" if self.pending() else "running")
            return True

    async def child(self, *, key, assignment, tools, operations=None, read_tools=(), review_scope=None):
        self.check_identity()
        if await self.check_stopped():
            raise ApprovalConflict("用户已停止本次运行。")
        with self.state_lock:
            review_scope = review_scope if review_scope is not None else {"task": assignment}
            existing = next((info for info in self.state["children"].values() if info.get("key") == key), None)
            if existing is None:
                phase_id = uuid4().hex
                existing = {"phase_id": phase_id, "key": key, "assignment": assignment, "tools": list(tools),
                            "model_calls": 0, "stage": 1, "status": "new", "tool_calls": 0, "stage_tool_calls": 0,
                            "stage_tool_calls_peak": 0, "successful_calls": 0}
                self.state["children"][phase_id] = existing
                if self.task_contract is not None:
                    existing["attempt_id"] = digest([self.store.run_id, phase_id, key])
                # The initial selected catalogue is the automatic read scope.
                # Later catalogue changes are still checked against this lease.
                existing["allowed_tools"] = list(tools)
            elif existing["assignment"] != assignment or existing.get("review_scope", review_scope) != review_scope:
                raise ApprovalConflict("原子任务的目标或工具范围已变化。")
            else:
                existing["tools"] = list(tools)
            existing["review_scope"] = copy.deepcopy(review_scope)
            if instruction := existing.get("instruction"):
                self._return_to_lead(existing["phase_id"], digest([existing["phase_id"], "legacy_adjustment"]), instruction)
            existing["read_tools"] = list(read_tools)
        await self.persist()
        return ChildExecution(self, existing, operations=operations)

    async def loop_checkpoint(self, warning=None, *, tools=(), messages=()):
        return await ApprovalMiddleware(self).loop_checkpoint(warning, tools=tools, messages=messages)


class ChildExecution:
    """Adapter passed to Harness; it contains no parent/sibling conversation."""

    def __init__(self, runtime, info, *, operations=None):
        self.runtime, self.info, self.operations = runtime, info, operations
        self.batch = None
        self.web_session = None
        self.trace = None
        self.graph = None
        self.restoring = info["status"] == "waiting_approval"
        self.window_seconds = None
        self.deadline = None

    def configure_execution_window(self, seconds):
        self.window_seconds = seconds
        self.reset_execution_window()

    def reset_execution_window(self):
        if self.window_seconds is not None:
            self.deadline = time.monotonic() + self.window_seconds - min(30, self.window_seconds / 5)
            if self.runtime.task_policy is not None:
                self.deadline = min(self.deadline, time.monotonic() + self.runtime.research.snapshot()["work_seconds_remaining"])

    async def loop_checkpoint(self, warning=None, *, tools=(), messages=()):
        return await ApprovalMiddleware(self.runtime, child=self).loop_checkpoint(warning, tools=tools, messages=messages)

    @property
    def phase_id(self):
        return self.info["phase_id"]

    async def withdrawn_result(self, expert, worker_id):
        response = {"expert": expert, "worker_id": worker_id, "answer": "原委派已撤回，由主智能体重新评估。",
                    "execution_status": "failed", "stage_outcome": "blocked"}
        uncertain = delegation_effect_unknown(self.info, {"actions": self.info.get("trace", [])})
        for call_id in self.info.get("write_authorizations", {}):
            receipt = await self.runtime.on_owner_loop(self.runtime.store.receipt, call_id)
            uncertain |= bool(receipt and receipt["state"] in {"started", "unknown", "waiting"})
        if uncertain:
            response["effect_status"] = "unknown"
            self.info["effect_status"] = "unknown"
            await self.runtime.persist()
        return response

    def checkpoint_context(self):
        from deerflow.runtime.checkpointer.async_provider import make_checkpointer
        return make_checkpointer(self.runtime.app_config)

    def checkpoint_config(self):
        return {"thread_id": "ndt-worker-" + digest([self.runtime.store.owner, self.runtime.store.run_id, self.phase_id]),
                "checkpoint_ns": ""}

    @property
    def graph_recursion_limit(self):
        return self.runtime.app_config.subagents.approvals.graph_recursion_limit

    async def graph_input(self, graph, config, initial):
        if not self.restoring:
            return initial
        return await checkpoint_resume_input(graph, config)

    async def hit_graph_limit(self):
        await self.hit_execution_limit("graph_checkpoint")

    async def hit_execution_timeout(self):
        await self.hit_execution_limit("phase_time")

    async def hit_execution_limit(self, reason):
        if self.runtime.automatic_task_allocation:
            # The isolated executor has already stopped. Hand back its durable
            # progress; a fresh delegation must share the request's remaining budget.
            with self.runtime.state_lock:
                self.info["status"] = "failed"
                self.info["failure_reason"] = reason
                self.snapshot_batch()
                self.runtime._return_to_lead(self.phase_id, digest([self.phase_id, self.info["stage"], reason]),
                    "本执行窗口已结束；根据已有回执在原目标与剩余总预算内重新安排，不能将中断视为完成。")
            await self.runtime.persist()
            return
        with self.runtime.state_lock:
            self.info["status"], self.info["resume_mode"] = "waiting_approval", "continue"
            self.info["resume_reason"] = reason
            self.snapshot_batch()
        row = await ApprovalMiddleware(self.runtime, child=self)._stage_proposal(reason, trigger="execution_limit")
        with self.runtime.state_lock:
            if row is None or self.info.get("returned_to_lead"):
                self.info["status"] = "failed"
                self.info.pop("resume_mode", None)
                self.info.pop("resume_reason", None)
                self.info.pop("resume_approval_id", None)
            else:
                self.info["resume_approval_id"] = row["approval_id"]
        await self.runtime.persist()

    def snapshot_batch(self, *, renewed=False):
        if self.web_session is not None:
            self.web_session.snapshot_batch(renewed=renewed)
        elif self.batch is not None:
            self.info["batch"] = self.batch.export_state()

    async def saved(self, graph, config):
        self.graph = graph
        snapshot = await graph.aget_state(config)
        waiting = any(task.interrupts for task in snapshot.tasks)
        with self.runtime.state_lock:
            self.info["status"] = "waiting_approval" if waiting else "completed"
            self.snapshot_batch()
        await self.runtime.persist()
        return waiting

    async def binding(self, call, *, runtime=None):
        operation = operation_of(call)
        args = call.get("args") or {}
        if call["name"] in NATIVE_MESSAGES and self.operations is not None:
            from app.ndt.services import NdtNotFoundError
            try:
                bound = await self.operations.approval_binding(action_of(call))
            except (NdtNotFoundError, FileNotFoundError, KeyError):
                bound = {"resource_unavailable": True, "request_scope": args, "display": ["原项目资源已不可用"]}
        else:
            resources = {key: value for key, value in args.items() if key in {"path", "file_path", "filename", "url"}}
            bound = {"resources": resources, "display": [str(value) for value in resources.values()]}
            if call["name"] in {"write_file", "str_replace"} and args.get("path"):
                from deerflow.config.paths import get_paths
                from deerflow.sandbox.tools import file_approval_binding
                if runtime is None:
                    paths, store = get_paths(), self.runtime.store
                    runtime = SimpleNamespace(state={"thread_data": {
                        "workspace_path": str(paths.sandbox_work_dir(store.thread_id, user_id=store.owner)),
                        "uploads_path": str(paths.sandbox_uploads_dir(store.thread_id, user_id=store.owner)),
                        "outputs_path": str(paths.sandbox_outputs_dir(store.thread_id, user_id=store.owner))}},
                        context={"thread_id": store.thread_id, "user_id": store.owner}, config={})
                bound.update(await file_approval_binding(runtime, args["path"]))
            if (self.runtime.task_policy is not None and (call["name"] == "write_conversation_file"
                    or call["name"] == "read_conversation_file" and args.get("output_ref"))):
                from app.ndt.conversation_files import conversation_file_binding
                outputs = await self.runtime.conversation_outputs(self)
                bound.update(await asyncio.to_thread(conversation_file_binding,
                    owner=self.runtime.store.owner, thread_id=self.runtime.store.thread_id, project_id=self.runtime.store.project_id,
                    run_id=self.runtime.store.run_id, phase_id=self.phase_id, filename=args.get("filename", ""),
                    output_ref=args.get("output_ref"), expected_hash=args.get("expected_hash"), outputs=outputs))
            elif call["name"] == "write_conversation_file":
                from app.ndt.conversation_files import _filename
                from deerflow.config.paths import get_paths
                name = _filename(args["filename"])
                path = get_paths().sandbox_outputs_dir(self.runtime.store.thread_id, user_id=self.runtime.store.owner) / f"{self.phase_id}-{name}"
                if path.exists():
                    import stat
                    info = path.lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 1024 * 1024:
                        raise PermissionError("Unsafe output resource")
                    bound["resource_version"] = hashlib.sha256(path.read_bytes()).hexdigest()
                else:
                    bound["resource_version"] = "absent"
                bound["file_guard"] = {"sandbox_id": "conversation", "path": str(path)}
        return {"owner": self.runtime.store.owner, "thread_id": self.runtime.store.thread_id, "run_id": self.runtime.store.run_id,
                "project_id": self.runtime.store.project_id, "phase_id": self.phase_id,
                "stage": self.info["stage"],
                "operation": operation, "policy_hash": policy_digest(self.runtime.app_config),
                "assignment_sha256": digest(self.info["review_scope"]) if "review_scope" in self.info else None, **bound}


class ApprovalMiddleware(AgentMiddleware):
    """Checks every operation, without asking a model to approve every step."""

    def __init__(self, runtime, *, child=None, delivery_tool=None, graph_managed=False):
        self.control, self.child = runtime, child
        self.delivery_tool = delivery_tool
        self.graph_managed = graph_managed
        self.first_step = None
        child_operations = getattr(child, "operations", None)
        self.document_preview = bool(child and child.info.get("document_preview") is True
            and getattr(child_operations, "preview_only", False) is True
            and getattr(child_operations, "expert_role", None) == "ndt-report-writer")
        self.document_kind = {"ndt-plan-engineer": "plan", "ndt-report-writer": "report"}.get(
            getattr(child_operations, "expert_role", None)) if child else None
        self.ordinary_text_draft = bool(child and child.info.get("ordinary_text_draft"))
        if child is not None and child.info.get("require_stage_report"):
            from langchain_core.tools import StructuredTool

            async def stage_progress(outcome: Literal["complete", "partial", "blocked"], summary: str, remaining: list[str] | None = None,
                                      result_body: str | None = None,
                                     missing_inputs: list[PlanMissingInput] | None = None,
                                     knowledge_claims: list[KnowledgeClaim] | None = None,
                                     wiki_navigation: list[WikiNavigation] | None = None,
                                     wiki_navigation_not_needed_reason: str = "", document_body: str | None = None,
                                     preview_sources: DocumentPreviewSources | None = None,
                                     findings: list[Finding] | None = None, runtime=None):
                """Report actual stage delivery for lead review. complete: all original-task obligations are answered, including an explicit
                finding that requested evidence is absent; document source limitations in summary, not as invented unfinished work. partial:
                necessary work remains executable with the assigned tools and available data. blocked: required external data, permission or
                user input is missing; hand off verified results and gaps without requesting another execution stage. Never mark unsupported
                claims as complete."""
                scoped_work_order = self.control.task_contract_ref is not None and bool(child.info.get("budget_goal_ids"))
                if missing_inputs and not ((child.info.get("review_scope") or {}).get("node_id") or scoped_work_order):
                    return json.dumps({"status": "rejected", "reason": "invalid_stage_report",
                        "issues": [{"field": "missing_inputs", "message": "只有已绑定目标的工单或计划节点可登记结构化缺项。"}]}, ensure_ascii=False)
                missing = [PlanMissingInput.model_validate(item).model_dump(mode="json") for item in missing_inputs or []]
                gaps = list(dict.fromkeys([*(item["question"] for item in missing), *(remaining or []), *self._acceptance_gaps()]))
                claims = [item.model_dump() if isinstance(item, KnowledgeClaim) else item for item in knowledge_claims or []]
                with self.control.state_lock:
                    observations = copy.deepcopy(child.info)
                navigation = [item.model_dump() if isinstance(item, WikiNavigation) else item for item in wiki_navigation or []]
                checked = await asyncio.to_thread(validate_claims, self.control.store.owner, claims, observations, complete=outcome == "complete",
                    wiki_navigation=navigation, wiki_navigation_not_needed_reason=wiki_navigation_not_needed_reason)
                if checked["status"] == "rejected":
                    with self.control.state_lock:
                        child.info["knowledge_claim_failures"] = child.info.get("knowledge_claim_failures", 0) + 1
                        exhausted = child.info["knowledge_claim_failures"] >= 3
                        if exhausted:
                            child.info["stage_report"] = {"outcome": "blocked", "summary": summary[:4000],
                                "remaining": ["关键结论与原文的绑定尚未通过，已保留成功读取记录。"],
                                "knowledge_claims": [], "knowledge_binding_status": "failed"}
                    await self.control.persist()
                    return json.dumps({**checked, "retry_allowed": not exhausted,
                        "note": "修订全部指出的问题后重交，不重复检索已读资料。" if not exhausted else "已停止重复登记，交接原文与缺口。"}, ensure_ascii=False)
                report = {"outcome": "partial" if outcome == "complete" and gaps else outcome,
                          "summary": summary[:4000], "remaining": gaps[:16], "knowledge_claims": checked["claims"],
                          "knowledge_access": checked["access_checks"]}
                result_refs = getattr(self.control, "result_refs", None)
                if self.ordinary_text_draft and document_body is not None and (not document_body.strip() or result_body is not None):
                    return json.dumps({"status": "rejected", "reason": "invalid_document_body"})
                if result_body is not None and result_refs is None:
                    return json.dumps({"status": "rejected", "reason": "result_contract_unavailable"})
                if result_refs is not None and not self.document_kind and findings is None:
                    body = document_body if self.ordinary_text_draft and document_body else result_body
                    if outcome == "complete" and (not isinstance(body, str) or not body.strip()):
                        return json.dumps({"status": "rejected", "reason": "missing_result_body",
                            "message": "完整正文尚未提交；请在正文栏提供实际成果，summary不能代替。"}, ensure_ascii=False)
                    if body:
                        if scoped_work_order and outcome == "complete":
                            from app.ndt.delivery_goals import summary_format_issue

                            issue = summary_format_issue(self.control.task_contract["goals"], child.info["budget_goal_ids"], body,
                                                         project_id=self.control.store.project_id, summary=summary)
                            if issue:
                                return json.dumps({"status": "rejected", "reason": "summary_format_mismatch",
                                                   "message": issue}, ensure_ascii=False)
                        if (child.info.get("review_scope") or {}).get("node_id"):
                            # PlanStore owns the immutable full delivery; no second output cache.
                            report["result_body"] = body
                        else:
                            call_id = execution_of(runtime).parent_tool_call_id
                            report["result_submission"] = await result_refs.save_submission(child.phase_id, body, tool_call_id=call_id)
                            report["result_submission_call_id"] = call_id
                if missing:
                    report["missing_inputs"] = missing
                if self.document_kind or self.ordinary_text_draft:
                    report["document_body"] = document_body
                if self.document_preview and preview_sources is not None:
                    report["preview_sources"] = DocumentPreviewSources.model_validate(preview_sources).model_dump()
                if findings is not None:
                    report["findings"] = [f.model_dump() if isinstance(f, Finding) else f for f in findings]
                with self.control.state_lock:
                    child.info["stage_report"] = report
                await self.control.persist()
                return json.dumps({"status": "recorded", **report}, ensure_ascii=False)

            def validation_feedback(error):
                issues = [{"field": ".".join(map(str, item["loc"])), "message": item["msg"][:250],
                    **({"provided_items": len(item["input"])} if isinstance(item.get("input"), list) else {})}
                    for item in error.errors(include_url=False)[:8]]
                return json.dumps({"status": "rejected", "reason": "invalid_stage_report", "issues": issues,
                    "max_knowledge_claims": 64, "note": "按原任务保留最少充分结论，合并同一片段不必要的逐句拆分；超过上限的必答内容须分批，不静默丢弃。只修订指出的问题，不重贴整份错误清单。"}, ensure_ascii=False)

            self.tools = [StructuredTool.from_function(coroutine=stage_progress,
                args_schema=PreviewStageProgress if self.document_preview
                else PlainTextStageProgress if self.ordinary_text_draft and runtime.task_contract is None
                else CompleteDocumentStageProgress if self.ordinary_text_draft
                else DocumentStageProgress if self.document_kind
                else QualityStageProgress if child.info.get("expert_role") == "ndt-quality-reviewer" else StageProgress,
                handle_validation_error=validation_feedback)]

    def phase_info(self):
        if self.child is not None:
            return self.child.info
        info = self.control.state.setdefault("lead", {
            "phase_id": "lead", "stage": 1, "model_calls": 0, "stage_tool_calls": 0, "stage_tool_calls_peak": 0,
            "tools": [*sorted(LEAD_MESSAGES), "research_review", "ask_clarification", "read_knowledge_handoff"]})
        if self.control.result_refs is not None:
            for key in ("tools", "allowed_tools"):
                if key in info and "read_result" not in info[key]:
                    info[key].append("read_result")
        return _restrict_lead_scope(info)

    def _acceptance_gaps(self):
        if self.child is None:
            return []
        child = self.child
        missing = set(child.info.get("acceptance", {}).get("required_tools", [])) - set(child.info.get("successful_tools", []))
        actions = child.trace.snapshot() if child.trace is not None else child.info.get("trace", [])
        missing_ops = set(child.info.get("acceptance", {}).get("required_operations", [])) - {
            action["operation"] for action in actions if action["state"] == "succeeded"}
        return [*("工具未成功：" + name for name in sorted(missing)), *("操作未成功：" + name for name in sorted(missing_ops))]

    def _blocked_web_handoff(self):
        if self.child is None or not self.child.batch or self.child.info.get("stage_report"):
            return None
        batch = self.child.batch
        if not batch.report or batch.report.get("outcome") != "blocked":
            return None
        from app.ndt.integrations import WEB_TOOL_NAMES

        # A reported web blocker needs delivery. Mixed work still needs its local handoff.
        local_results = set(self.child.info.get("successful_tools", [])) - WEB_TOOL_NAMES - {"research_progress"}
        if not self.child.info.get("require_stage_report") or (not local_results and self.document_kind is None):
            return batch
        return None

    def _web_handoff_at_phase_time(self):
        """Use the executor's remaining window to settle an already admitted read-only batch."""
        if not self.child or not self.child.batch or self.child.batch.report or self.child.batch.closed:
            return False
        info = self.child.info
        if (self._pending_stage_approval() is not None or self.document_kind is not None
                or set(info["tools"]) - _READ_TOOLS - _CONTROL_TOOLS
                or info.get("lease_calls") == 0
                or info["model_calls"] >= self.control.app_config.subagents.approvals.max_model_calls_per_phase
                or not self.child.batch.run.can_continue_work()):
            return False
        self.child.batch.prepare_handoff(phase_ending=True)
        return True

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        self.control.check_identity()
        if self.child and self.child.info.get("returned_to_lead"):
            return {"messages": [AIMessage(content="原委派已撤回，由主智能体重新评估。")], "jump_to": "end"}
        if self.child is None:
            await self.control.check_stopped()
        while not self.control.state.get("stopped") and self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
        if self.control.state.get("stopped"):
            return {"messages": [AIMessage(content=self._partial_answer(),
                    additional_kwargs={"research_delivery_gated": True, "approval_stopped": True})], "jump_to": "end"}
        if self.child is None and self.control.research is not None:
            if answer := self.control.research.unreviewed_delivery(only_stalled=True):
                return {"messages": [AIMessage(content=answer,
                                              additional_kwargs={"research_delivery_gated": True})], "jump_to": "end"}
        if self.child and self.child.info.get("stage_report"):
            report = self.child.info["stage_report"]
            answer = report["summary"]
            if report.get("result_body"):
                answer = report["result_body"]
            elif self.document_kind and report.get("document_body"):
                body = report["document_body"]
                answer = f':::ndt-document{{kind="{self.document_kind}"}}\n' + body + ("" if body.endswith("\n") else "\n") + ":::\n\n" + answer
            elif self.ordinary_text_draft and report.get("document_body"):
                answer = report["document_body"]
            return {"messages": [AIMessage(content=answer)], "jump_to": "end"}
        if blocked_web := self._blocked_web_handoff():
            answer = ("已登记可供核验的来源及当前缺口。" if blocked_web.report.get("claims")
                      else blocked_web.task.blocked_diagnostic())
            return {"messages": [AIMessage(content=answer)], "jump_to": "end"}
        if not (self.child and self.child.batch and self.child.batch.report and
                self.child.batch.report.get("outcome") == "ready_for_review"):
            info = self.phase_info()
            limit = self.control.app_config.subagents.approvals.max_model_calls_per_phase
            from langgraph.config import get_config
            config = get_config()
            step = config.get("metadata", {}).get("langgraph_step", 0)
            if self.first_step is None:
                self.first_step = step
            step -= self.first_step
            if self._single_step_handoff() and self._pending_stage_approval() is None:
                return {"messages": [HumanMessage(content="本次工具操作已结束。仅根据已有回执汇总成果和缺口。",
                                                  name="stage_delivery")]}
            tool_budget_due = self.child and info.get("require_stage_report") and info["stage_tool_calls"] >= self._tool_limit()
            reason = "phase_time" if self.child and self.child.deadline is not None and time.monotonic() >= self.child.deadline else "phase_budget" if info["model_calls"] >= limit or info.get("lease_calls") == 0 or tool_budget_due else (
                "graph_checkpoint" if step >= config.get("recursion_limit", 512) - 16 else None)
            if reason == "phase_time" and self._web_handoff_at_phase_time():
                return None  # ResearchMiddleware requests the existing batch's handoff.
            # Use the remaining allowance to review delivery before asking to expand it.
            if (reason in {"phase_time", "phase_budget"} or limit > 1 and info["model_calls"] == limit - 1):
                if await self._request_stage_report():
                    return {"messages": [HumanMessage(content=_STAGE_DELIVERY_PROMPT, name="stage_delivery")]}
            pending = self._pending_stage_approval()
            if reason and pending is None and self.control.research and not self.control.research.can_continue_work():
                if self.child:
                    return {"messages": [self._request_budget_handoff()], "jump_to": "end"}
                return None  # The request ledger reserves the lead's final delivery.
            if reason and pending is None and self.child is None and self.control.store.project_id:
                # Delivery from these receipts exposes no tools and needs no new stage.
                if _public_standards_replies(state.get("messages", [])):
                    return None
            if reason or pending is not None:
                choice = await self._stage_request(reason)
                if choice == "return_to_lead":
                    answer = ("原委派已撤回，由主智能体重新评估。" if self.child
                              else self._partial_answer("主智能体已退回额度申请，按已有资料收尾。"))
                    return {"messages": [AIMessage(content=answer)], "jump_to": "end"}
                if choice == "stop":
                    return {"messages": [AIMessage(content=self._partial_answer(),
                            additional_kwargs={"research_delivery_gated": True, "approval_stopped": True})], "jump_to": "end"}
                if self.child is None and info.get("instruction"):
                    return {"messages": [HumanMessage(content="按用户确认的新阶段方案执行：" + info["instruction"], name="stage_authorization")]}
        return None

    async def _request_stage_report(self):
        info = self.phase_info()
        if (self.child is None or not info.get("require_stage_report") or info.get("stage_report")
                or info["model_calls"] >= self.control.app_config.subagents.approvals.max_model_calls_per_phase
                or info.get("lease_calls") == 0 or self._pending_stage_approval() is not None):
            return False
        if not info.get("report_requested"):
            with self.control.state_lock:
                info["report_requested"] = True
            await self.control.persist()
        return True

    def _single_step_handoff(self):
        info = self.phase_info()
        if info.get("lease_calls") != 0 or info.get("single_step_summary_used"):
            return None
        if self.child and self.child.batch and not self.child.batch.report:
            return None if info.get("single_step_review_used") else "research_progress"
        if self.child is None and self.control.research and self.control.research.pending_reviews():
            return None if info.get("single_step_review_used") else "research_review"
        return "stage_progress" if self.child else getattr(self.delivery_tool, "name", "ndt_delivery")

    def _request_budget_handoff(self):
        report = self.phase_info().get("stage_report") or {}
        lines = ["本次请求的执行额度已用完，已保留现有回执。", report.get("summary", "")]
        if report.get("remaining"):
            lines.append("待补充：" + "；".join(report["remaining"]))
        return AIMessage(content="\n".join(filter(None, lines)), additional_kwargs={"stage_blocked": True, "request_budget_exhausted": True})

    def can_additional_model_call(self):
        """Read-only paging cannot bypass stop, pending approval or phase limits."""
        self.control.check_identity()
        with self.control.state_lock:
            info = self.phase_info()
            return (not self.control.state.get("stopped") and not self.control.pending()
                and info["model_calls"] < self.control.app_config.subagents.approvals.max_model_calls_per_phase
                and info.get("lease_calls") != 0)

    def _pinned_publication_step(self, request):
        if self.child is None or self.child.info.get("expert_role") != "ndt-data-analyst":
            return None
        source = getattr(self.child.operations, "assigned_report_source", None)
        contract = self.child.info.get("acceptance") or {}
        if (source is None or contract.get("report_source") != source.model_dump(mode="json")
                or contract.get("required_operations") != ["result_publish"]):
            return None
        call_id = f"report-publish-{self.child.phase_id}"
        if report := self.child.info.get("stage_report"):
            return AIMessage(content=report["summary"])
        tool_names = {tool.name for tool in request.tools}
        if "stage_progress" not in tool_names or not tool_names.intersection({"publish_result", "ndt_action"}):
            return AIMessage(content="本次绑定的发布操作暂不可用。", additional_kwargs={"stage_blocked": True})
        issued = any(isinstance(msg, AIMessage) and any(call["id"] == call_id for call in msg.tool_calls)
                     for msg in request.messages)
        if not issued:
            return AIMessage(content="", tool_calls=[action_call({
                "operation": "result_publish", "analysis_id": source.analysis_id, "target_project_id": self.control.store.project_id,
                "idempotency_key": source.idempotency_key,
            }, call_id, legacy="publish_result" not in tool_names)])
        # Only the audited action recorded by the tool can satisfy this plan node.
        actions = self.child.trace.snapshot() if self.child.trace is not None else self.child.info.get("trace", [])
        published = next((refs for action in actions if action.get("operation") == "result_publish" and action.get("state") == "succeeded"
                          and (refs := action.get("output_refs") or {}).get("published_result_id")
                          and (refs.get("analysis_id"), refs.get("result_id"), refs.get("output_sha256"))
                          == (source.analysis_id, source.result_id, source.output_sha256)), None)
        summary = "已将本轮绑定的 IAE 分析结果发布到当前项目。" if published else "尚未取得绑定结果的发布成功回执。"
        return AIMessage(content="", tool_calls=[{"name": "stage_progress", "id": f"report-publish-stage-{self.child.phase_id}",
            "args": {"outcome": "complete" if published else "blocked", "summary": summary,
                     **({"result_body": summary + "\n发布编号：" + published["published_result_id"]}
                        if published and self.control.result_refs is not None else {}),
                     "remaining": [] if published else ["确认绑定的分析结果是否已发布。"]}}])

    async def awrap_model_call(self, request, handler):
        user = await self.control.execution_identity()
        token = set_current_user(user)
        try:
            return await self._execute_model_call(request, handler)
        finally:
            reset_current_user(token)

    async def _execute_model_call(self, request, handler):
        if self.child and self.child.info.get("returned_to_lead"):
            return ModelResponse(result=[AIMessage(content="原委派已撤回，由主智能体重新评估。", additional_kwargs={"stage_blocked": True})])
        if publication := self._pinned_publication_step(request):
            return ModelResponse(result=[publication])
        if self.child is None:
            from app.ndt.memory.middleware import real_user

            user = real_user(request.messages)
            if user is not None:
                self.control.state["user_request"] = user.text
        if self.child is None and (feedback := self.control.state.get("lead_feedback")):
            request = request.override(messages=[*request.messages, HumanMessage(name="lead_replan",
                content="下列委派已撤回。评估调整与原目标的关系，向合适的子智能体发出新的明确委派，或说明缺口。"
                        "原阶段及原写入授权不能沿用。\n" + json.dumps(list(feedback.values()), ensure_ascii=False))])
        if self.child and (self.child.info.get("stage_report") or {}).get("knowledge_binding_status") == "failed":
            return ModelResponse(result=[AIMessage(content="关键结论与原文交接校验未通过，已停止重复登记并保留成功读取记录。",
                additional_kwargs={"stage_blocked": True})])
        marker = None
        if handoff := self._single_step_handoff():
            # Web evidence may need its structured review before the final handoff.
            marker = "single_step_review_used" if handoff in {"research_progress", "research_review"} else "single_step_summary_used"
            if self.graph_managed:
                if request.tool_choice != handoff or [tool.name for tool in request.tools] != [handoff]:
                    raise ApprovalConflict("当前阶段只允许完成已授权的复核或交付。")
            else:
                final_tools = [tool for tool in request.tools if getattr(tool, "name", None) == handoff]
                if self.delivery_tool is not None and handoff == self.delivery_tool.name:
                    final_tools = [self.delivery_tool]
                request = lock_tool(request, handoff, final_tools)
        elif self.child and self.child.info.get("report_requested") and not self.child.info.get("stage_report"):
            report_tool = next(tool for tool in request.tools if getattr(tool, "name", None) == "stage_progress")
            request = lock_tool(request, "stage_progress", [report_tool], choice={"type": "function", "function": {"name": "stage_progress"}})
        return await self.control.invoke_phase_model(self.phase_info(), lambda: handler(request), marker=marker)

    def _partial_answer(self, opening="已按你的选择停止执行。"):
        evidence = self.control.research.delivery_evidence() if self.control.research is not None else []
        supported = [item for task in evidence for item in task.get("supported", [])]
        lines = [opening]
        for item in supported:
            if isinstance(item, dict) and item.get("statement"):
                lines.append(str(item["statement"]))
                if item.get("url"):
                    lines.append("来源：" + str(item["url"]))
        if not supported:
            lines.append("已保留本次取得的资料与执行记录；尚未核验的内容不能作为确定结论。")
        saved_deliverables = set()
        unknown_effect = False
        children = list(self.control.state["children"].values())
        if any((child.get("stage_report") or {}).get("outcome") in {"blocked", "partial"} for child in children):
            lines.append("有子任务尚未完成，相关结论仍待主智能体核对。")
        for child in children:
            actions = child.get("trace", [])
            unknown_effect = unknown_effect or delegation_effect_unknown(child, child.get("response"), {"actions": actions})
            for action in actions:
                refs = action.get("output_refs", {})
                if delegation_effect_unknown(action, refs):
                    continue
                deliverable_id = refs.get("deliverable_id")
                if (action["state"] == "succeeded" and action.get("operation") in {"draft_create", "draft_update"}
                        and deliverable_id and deliverable_id not in saved_deliverables):
                    saved_deliverables.add(deliverable_id)
                    lines.append("已保存的成果可在项目成果区查看：" + str(deliverable_id))
        if unknown_effect:
            lines.append("部分已启动操作的实际结果仍需核验。")
        return "\n\n".join(lines)

    def _pending_stage_approval(self):
        info = self.phase_info()
        candidates = [row for row in self.control.approvals if row["phase_id"] == info["phase_id"]
            and row["state"] in {"pending", "decided"}
            and row["proposal"]["operation"] == "stage_continue"
            and row["proposal"]["binding"].get("stage") == info["stage"]
            and (row["approval_id"] == info.get("stage_approval_id") or (
                row["proposal"]["arguments"].get("stage") == info["stage"]
                and not row["proposal"]["arguments"].get("trigger")))]
        return next((row for row in candidates if row["approval_id"] == info.get("stage_approval_id")),
                    candidates[0] if candidates else None)

    def _tool_limit(self):
        ceiling = self.control.app_config.subagents.approvals.max_tool_calls_per_phase
        return min(ceiling, self.phase_info().get("stage_tool_limit", ceiling))

    def _phase_budget(self):
        info = self.phase_info()
        policy = self.control.app_config.subagents.approvals
        used = info["stage_tool_calls"]
        current_limit = self._tool_limit()
        remaining = max(0, current_limit - used)
        if info.get("lease_calls") is not None:
            remaining = min(remaining, info["lease_calls"])
        boundary = ("single_step" if info.get("lease_calls") == 0 else
                    "model_calls" if info["model_calls"] >= policy.max_model_calls_per_phase else
                    "tool_calls" if used >= current_limit else None)
        return {"phase_tool_calls": current_limit, "next_phase_tool_calls": policy.max_tool_calls_per_phase, "used_tool_calls": used,
                "remaining_tool_calls": remaining, "phase_model_calls": policy.max_model_calls_per_phase,
                "used_model_calls": info["model_calls"], "successful_calls": info.get("successful_calls", 0), "boundary": boundary}

    async def _stage_request(self, reason, *, tool_call_ids=(), queued_calls=()):
        # Resume the durable proposal even when a restarted execution window
        # no longer reproduces the original time/budget boundary.
        row = self._pending_stage_approval()
        if row is None and self.control.automatic_task_allocation:
            proposal = await self._stage_proposal(reason, tool_call_ids=tool_call_ids, queued_calls=queued_calls, internal=True)
            if proposal is None:
                return "return_to_lead"
            applied = await self.control.on_owner_loop(self.control.allocate_stage, proposal, self.child)
            return "phase" if applied else "return_to_lead"
        if row is None:
            row = (await self._stage_proposal(reason, tool_call_ids=tool_call_ids, queued_calls=queued_calls)
                   if tool_call_ids else await self._stage_proposal(reason))
            if row is None:
                return "return_to_lead"
        with self.control.state_lock:
            self.phase_info()["stage_approval_id"] = row["approval_id"]
        await self.control.persist()
        choice, approved = await self.control.resolve(row, return_row=True)
        if choice != "stop":
            if await self.control.on_owner_loop(self.control.apply_stage, approved, choice, self.child) is False:
                choice = "return_to_lead"
        return choice

    async def loop_checkpoint(self, warning=None, *, tools=(), messages=()):
        info = self.phase_info()
        row_id = info.get("loop_approval_id")
        if row_id is None:
            # create() and the snapshot are separate durable writes. Recover
            # a request committed just before its runtime marker was saved.
            row_id = next((row["approval_id"] for row in reversed(self.control.approvals)
                if row["phase_id"] == info["phase_id"] and row["state"] in {"pending", "decided"}
                and row["proposal"]["arguments"].get("trigger") == "loop_detection"
                and row["proposal"]["binding"]["stage"] == info["stage"]), None)
        if row_id is None and warning is None:
            return None

        def blocked():
            message = "检测到工具调用重复且没有新进展，已停止本阶段。"
            if self.child is not None:
                message += "当前阻塞已交回主智能体处理。"
            return AIMessage(content=message, additional_kwargs={"stage_blocked": True})

        if row_id is None and self.control.automatic_task_allocation:
            choice = await self._stage_request("no_result")
            return blocked() if choice == "return_to_lead" else choice
        if row_id is None:
            if self.child is None and tools and set(tools) == {"research_review"}:
                evidence = self.control.research.unreviewed_delivery() if self.control.research is not None else None
                return AIMessage(content=evidence or self._partial_answer("证据复核未取得新进展，已保留可交付结果及缺口。"),
                                 additional_kwargs={"research_delivery_gated": True})
            if (self.child is not None and self.child.batch is None and tools and set(tools) <= STANDARD_OPERATIONS
                    and self._local_standard_lookup_blocked(messages)):
                return await self._standard_lookup_handoff()
            row = await self._stage_proposal("no_result", trigger="loop_detection")
            if row is None:
                return blocked()
            with self.control.state_lock:
                info["loop_approval_id"] = row["approval_id"]
            await self.control.persist()
        else:
            row = await self.control.on_owner_loop(self.control.store.get, row_id)
            with self.control.state_lock:
                info["loop_approval_id"] = row_id
        choice, approved = await self.control.resolve(row, return_row=True)
        if choice != "stop":
            if await self.control.on_owner_loop(self.control.apply_stage, approved, choice, self.child) is False:
                choice = "return_to_lead"
        with self.control.state_lock:
            info.pop("loop_approval_id", None)
        await self.control.persist()
        return blocked() if choice == "return_to_lead" else choice

    async def _stage_proposal(self, reason, *, trigger=None, tool_call_ids=(), queued_calls=(), internal=False):
        info = self.phase_info()
        batch = self.child.batch if self.child is not None else None
        if batch is not None:
            with self.control.state_lock:
                self.child.snapshot_batch()
        stage = info["stage"]
        binding = {"owner": self.control.store.owner, "thread_id": self.control.store.thread_id,
                   "project_id": self.control.store.project_id, "phase_id": info["phase_id"], "stage": stage,
                   "operation": "stage_continue", "tools": info["tools"], "display": ["本对话", "项目 " + self.control.store.project_id if self.control.store.project_id else "独立对话"]}
        binding["policy_hash"] = policy_digest(self.control.app_config)
        if self.child is not None:
            binding["assignment_sha256"] = digest(info["review_scope"]) if "review_scope" in info else None
            if assignment := (info.get("review_scope") or {}).get("task"):
                binding["display"].append(assignment[:300])
        summary = (batch.report or {}).get("summary", "") if batch is not None else ""
        report = info.get("stage_report") or {}
        summary = summary or report.get("summary") or info.get("assignment", "原任务的协调与交付")
        gaps = list(dict.fromkeys([*report.get("remaining", []), *self._acceptance_gaps()]))
        if gaps:
            summary += "\n未完成：" + "；".join(gaps)
        budget = self.control.research.snapshot() if self.control.research is not None else {}
        budget.update(self._phase_budget())
        arguments = {"stage": stage, "reason": reason, **({"trigger": trigger} if trigger else {}),
                       **({"tool_call_ids": list(tool_call_ids)} if tool_call_ids else {}),
                       **({"queued_calls": queued_calls} if queued_calls else {})}
        recovery = recovery_context(self.control, info, {"operation": "stage_continue", "reason_code": reason, "arguments": arguments}, batch=batch)
        if not recovery["can_continue"]:
            with self.control.state_lock:
                self.control._return_to_lead(info["phase_id"], digest([binding, recovery["reason_code"]]),
                    "当前续行无法解除阻塞：" + recovery["reason_code"] + "；下一步：" + "、".join(recovery["next_actions"]))
            await self.control.persist()
            return None
        arguments["recovery"] = recovery
        if internal:
            return {"reason_code": reason, "operation": "stage_continue", "binding": binding,
                    "arguments": arguments, "summary": summary, "budget": budget}
        return await self.control.request(info["phase_id"], reason=reason, operation="stage_continue",
            arguments=arguments, binding=binding, summary=summary,
            budget=budget)

    async def _cancelled_tool_result(self, call, call_id, phase_id):
        receipt = await self.control.on_owner_loop(self.control.store.receipt, call_id)
        if receipt and receipt["state"] == "completed" and receipt.get("response"):
            return ToolMessage.model_validate(receipt["response"])
        uncertain = receipt is not None and receipt["state"] in {"started", "unknown", "waiting"}
        message = ToolMessage(content=json.dumps({"status": "blocked", "effect_status": "not_started",
            "error": "原操作未执行，由主智能体重新安排。"}, ensure_ascii=False),
            tool_call_id=call["id"], name=call["name"], status="error")
        if uncertain:
            return message.model_copy(update={"content": json.dumps({"status": "blocked", "effect_status": "unknown",
                "error": "未继续原操作。此前已开始的调用结果仍需核验。"}, ensure_ascii=False)})
        await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
            tool_name=call["name"], arguments_hash=digest(call.get("args") or {}), state="completed",
            response=message.model_dump(mode="json"))
        return message

    async def _tool_stage_request(self, request, reason):
        phase_id = self.child.phase_id if self.child else "lead"
        call = request.tool_call
        if reason == "phase_time" and self._web_handoff_at_phase_time():
            return ToolMessage(content=json.dumps({"status": "blocked", "effect_status": "not_started",
                "reason": "research_handoff", "message": "本批读取窗口即将结束，请先提交已有证据和缺口。"}, ensure_ascii=False),
                tool_call_id=call["id"], name=call["name"], status="error")
        if reason == "phase_budget" and self._single_step_handoff() and self._pending_stage_approval() is None:
            return ToolMessage(content="本次单步额度已用完，请先汇总已取得的结果。", tool_call_id=call["id"],
                               name=call["name"], status="error")
        if (reason in {"phase_budget", "phase_time"} and self._pending_stage_approval() is None
                and self.control.research and not self.control.research.can_continue_work()):
            return ToolMessage(content=self._request_budget_handoff().content, tool_call_id=call["id"], name=call["name"], status="error")
        if reason in {"phase_time", "phase_budget"} and await self._request_stage_report():
            return ToolMessage(content=json.dumps({"status": "blocked", "effect_status": "not_started",
                "reason": "stage_report_required", "message": _STAGE_DELIVERY_PROMPT}, ensure_ascii=False),
                tool_call_id=call["id"], name=call["name"], status="error")
        call_id = digest([self.control.store.run_id, phase_id, call["id"]])
        # Cancel the queued calls from this model response together, while
        # completed receipts and already-started calls retain their outcomes.
        messages = (getattr(request, "state", None) or {}).get("messages", [])
        queued = next((message.tool_calls for message in reversed(messages)
                       if isinstance(message, AIMessage) and any(item["id"] == call["id"] for item in message.tool_calls)), [call])
        queued_ids = [digest([self.control.store.run_id, phase_id, item["id"]]) for item in queued]
        queued_calls = []
        for item, scoped_id in zip(queued, queued_ids, strict=True):
            args = item.get("args") or {}
            params = args.get("action") if item["name"] == "ndt_action" else args
            params = params if isinstance(params, dict) else {}
            targets = [str(value) for key, value in params.items() if key in {
                "path", "file_path", "filename", "url", "deliverable_id", "dataset_id", "analysis_id", "expert", "role"
            } and isinstance(value, str)]
            queued_calls.append({"id": scoped_id, "signature": digest([item["name"], args]),
                                 "operation": operation_of(item), "targets": targets})
        choice = await self._stage_request(reason, tool_call_ids=queued_ids, queued_calls=queued_calls)
        if choice == "return_to_lead":
            return await self._cancelled_tool_result(call, call_id, phase_id)
        if choice == "stop":
            return ToolMessage(content="用户已停止执行。", tool_call_id=call["id"], name=call["name"], status="error")
        if call_id in self.phase_info().get("cancelled_tool_calls", []):
            return await self._cancelled_tool_result(call, call_id, phase_id)
        return None

    async def _admit_repeat_work_order(self, tool):
        """The old worker stays capped. Approve this tool's next batch only when it is actually needed."""
        info = self.child.info
        limit = self.control.app_config.subagents.tool_call_limits.get(tool)
        if not limit:
            return True
        with self.control.state_lock:
            decisions = info.setdefault("tool_batch_decisions", {})
            if tool in decisions and (not decisions[tool] or limit <= decisions[tool]):
                return bool(decisions[tool])
            goals = set(info.get("budget_goal_ids", ()))
            exhausted = any(prior is not info and tool in (prior.get("budget_handoff") or {}).get("limits", {})
                            and (goals.intersection(prior.get("budget_goal_ids", ())) or prior["assignment"] == info["assignment"])
                            for prior in self.control.state["children"].values())
        if not exhausted:
            return True
        admitted = await self.control.authorize_tool_allowance(scope=["delegation", info["phase_id"]],
            calls={tool: limit}, summary=info["assignment"], resources=["当前目标的新委派", info["assignment"][:300]])
        with self.control.state_lock:
            decisions[tool] = limit if admitted else 0
        await self.control.persist()
        return admitted

    async def awrap_tool_call(self, request, handler):
        user = await self.control.execution_identity()
        token = set_current_user(user)
        lease = object()
        call_id = digest([self.control.store.run_id, self.child.phase_id if self.child else "lead", request.tool_call["id"]])
        try:
            return await self._execute_tool_call(request, handler, lease=lease)
        finally:
            with self.control.state_lock:
                if self.control.active_effects.get(call_id) is lease:
                    del self.control.active_effects[call_id]
            reset_current_user(token)

    async def _mcp_access_error(self, request):
        if not is_mcp_tool(getattr(request, "tool", None)):
            return None
        try:
            if getattr(require_current_user(), "system_role", None) != "admin":
                raise PermissionError("MCP tools require the current administrator role")
            await asyncio.to_thread(current_mcp_identity, request.tool)
        except PermissionError:
            call = request.tool_call
            return ToolMessage(content=json.dumps({"state": "failed", "error_code": "permission_denied",
                "reason": "mcp_identity_unavailable", "effect_status": "not_started",
                "message": "MCP 工具的当前身份、配置或账号权限未通过校验，未执行。"}, ensure_ascii=False),
                tool_call_id=call["id"], name=call["name"], status="error")
        return None

    async def _deny_expert_call(self, call, call_id, operation, *, field_errors=None):
        ledger = "argument_denials" if field_errors is not None else "permission_denials"
        failure, content = expert_call_denial(field_errors)
        with self.control.state_lock:
            self.child.info.setdefault(ledger, {})[call_id] = {"operation": operation, **failure}
        await self.control.persist()
        return ToolMessage(content=content, tool_call_id=call["id"], name=call["name"], status="error")

    async def _check_native_call(self, request, call_id, operation):
        from app.ndt.tools import NdtTools

        call = request.tool_call
        operations = self.child.operations if self.child is not None else None
        # Validate the wire schema before translating it. Reserved envelope keys
        # also need a recorded denial, even though action_of rejects them.
        if isinstance(operations, NdtTools) and call["name"] in EXPERT_TOOLS:
            if request.tool is None:
                return await self._deny_expert_call(call, call_id, operation)
            errors = tool_field_errors(request.tool.args_schema, call["args"])
            if errors is not None:
                return await self._deny_expert_call(call, call_id, operation, field_errors=errors)
        action = action_of(call)
        if not action:
            return ToolMessage(content="无效的项目工具或参数。", tool_call_id=call["id"], name=call["name"], status="error")
        if isinstance(operations, NdtTools):
            try:
                await operations.check_action_permissions(action)
            except PermissionError:
                return await self._deny_expert_call(call, call_id, operation)
        if operations is not None:
            await operations.revalidate_evidence()

    async def _execute_tool_call(self, request, handler, *, lease):
        self.control.check_identity()
        call = request.tool_call
        if self.child is None and call["name"] in _WORKER_ONLY_TOOLS:
            return ToolMessage(content=json.dumps({"state": "failed", "error_code": "permission_denied",
                "reason": "lead_orchestration_only", "effect_status": "not_started",
                "message": "主智能体只负责编排；网页搜索、读取和进度登记须委派给子智能体执行。"}, ensure_ascii=False),
                tool_call_id=call["id"], name=call["name"], status="error")
        operation = EXPERT_TOOLS.get(call["name"]) or operation_of(call)
        if call["name"] in NATIVE_MESSAGES and is_mcp_tool(getattr(request, "tool", None)):
            return ToolMessage(content="无效的项目工具或参数。", tool_call_id=call["id"], name=call["name"], status="error")
        if self.child and self.child.info.get("returned_to_lead"):
            call_id = digest([self.control.store.run_id, self.child.phase_id, call["id"]])
            return await self._cancelled_tool_result(call, call_id, self.child.phase_id)
        await self.control.check_stopped()
        while not self.control.state.get("stopped") and self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
        if self.control.state.get("stopped"):
            return ToolMessage(content="用户已停止本次任务，未执行该操作。", tool_call_id=call["id"], name=call["name"], status="error")
        local_only = ((self.control.task_policy or {}).get("local_sources_only")
                      or self.child is not None and self.child.info.get("local_sources_only"))
        if local_only and (call["name"] in {"web_search", "web_fetch"} or is_mcp_tool(getattr(request, "tool", None))):
            return ToolMessage(content=json.dumps({"state": "failed", "reason": "local_sources_only", "effect_status": "not_started",
                "message": "本任务限定使用本地资料，未调用外部检索或 MCP 工具。"}, ensure_ascii=False),
                tool_call_id=call["id"], name=call["name"], status="error")
        if self.child is not None and (call["name"] in NATIVE_MESSAGES or operation in _EVIDENCE_OPERATIONS):
            goal_ids = self.child.info.get("budget_goal_ids") or (self.child.info.get("review_scope") or {}).get("user_goal_ids")
            contract = self.control.task_contract
            if call["name"] in {"web_search", "web_fetch"}:
                urls = assigned_web_urls(contract, goal_ids)
                url = (call.get("args") or {}).get("url")
                if urls is not None and (call["name"] != "web_fetch" or not isinstance(url, str) or url not in urls):
                    return ToolMessage(content=json.dumps({"state": "failed", "error_code": "permission_denied",
                        "reason": "web_source_scope", "effect_status": "not_started",
                        "message": "仅可读取本工单指定的原始网址，未执行搜索或访问其他页面。"}, ensure_ascii=False),
                        tool_call_id=call["id"], name=call["name"], status="error")
            reads = project_read_scope(contract, goal_ids)
            if reads is not None and operation not in reads:
                return ToolMessage(content=json.dumps({"state": "failed", "error_code": "permission_denied",
                    "reason": "project_registration_only" if reads == {"project"} else "project_source_scope",
                    "effect_status": "not_started", "message": ("本工单仅允许读取：" + ", ".join(sorted(reads))
                        if reads else "当前工单未绑定项目读取范围，未执行操作。请重新确认所需的项目来源。")},
                    ensure_ascii=False), tool_call_id=call["id"], name=call["name"], status="error")
            if uses_only_conversation_inputs(contract, goal_ids):
                return ToolMessage(content=json.dumps({"state": "failed", "error_code": "permission_denied",
                    "reason": "attachment_source_only", "effect_status": "not_started",
                    "message": "本工单的资料来源为已绑定的会话附件。请用 read_conversation_file 读取工单提供的引用。"},
                    ensure_ascii=False), tool_call_id=call["id"], name=call["name"], status="error")
        if message := await self._mcp_access_error(request):
            return message
        phase_id = self.child.phase_id if self.child else "lead"
        call_id = digest([self.control.store.run_id, phase_id, call["id"]])
        argument_hash = digest(call.get("args") or {})
        receipt = await self.control.on_owner_loop(self.control.store.receipt, call_id)
        if receipt is not None and (receipt["arguments_hash"] != argument_hash or receipt["tool_name"] != call["name"]):
            raise ApprovalConflict("恢复的工具参数与原调用不一致。")
        if receipt is None or receipt["state"] != "completed":
            if message := self._evidence_handoff_gate(request, operation):
                return message
        if call["name"] in NATIVE_MESSAGES:
            if message := await self._check_native_call(request, call_id, operation):
                return message
        knowledge_search = {}
        duplicate_in_batch = False
        if self.child is not None and not is_mcp_tool(getattr(request, "tool", None)):
            from app.ndt.kb.handoff import knowledge_search_key

            search_key = knowledge_search_key(call)
            if search_key is not None:
                batch = _tool_batch(request)
                position = next(index for index, item in enumerate(batch) if item["id"] == call["id"])
                duplicate_in_batch = any(knowledge_search_key(item) == search_key for item in batch[:position])
                with self.control.state_lock:
                    prior_search = self.child.info.get("pending_knowledge_searches", {}).get(call_id)
                if receipt is not None and receipt["state"] == "completed" and prior_search is not None:
                    knowledge_search = prior_search
                else:
                    knowledge_search["round_id"] = digest([item["id"] for item in batch])
                if receipt is None or receipt["state"] != "completed":
                    from app.ndt.kb.runtime import general_search_revision, standard_search_revision

                    search_operation = search_key["operation"]
                    scope = "public" if search_operation.startswith("search_public_") else "private"
                    revision = standard_search_revision if search_operation in STANDARD_SEARCH_OPERATIONS else general_search_revision
                    knowledge_search["source_revision"] = await asyncio.to_thread(revision, self.control.store.owner, scope)
        if receipt is not None and receipt["state"] == "completed":
            message = ToolMessage.model_validate(receipt["response"])
            message = self._record_success(call_id, call, message, **knowledge_search)
            await self.control.persist()
            return message
        if knowledge_search:
            from app.ndt.kb.handoff import knowledge_search_stop
            stopped_search = None
            with self.control.state_lock:
                if duplicate_in_batch:
                    stopped_search = "同一轮已提交相同的标准或资料查询，请使用该查询的结果。"
                elif knowledge_search.get("source_revision") is not None:
                    stopped_search = knowledge_search_stop(self.child.info, call, **knowledge_search)
            if stopped_search:
                return ToolMessage(content=json.dumps({"status": "blocked", "reason": "knowledge_search_no_progress",
                    "message": stopped_search, "retry_allowed": False}, ensure_ascii=False),
                    tool_call_id=call["id"], name=call["name"], status="error")
        if call_id in self.phase_info().get("cancelled_tool_calls", []):
            return await self._cancelled_tool_result(call, call_id, phase_id)
        if row := self._pending_stage_approval():
            if message := await self._tool_stage_request(request, row["proposal"]["reason_code"]):
                return message
        read_only = call["name"] in _READ_TOOLS | _CONTROL_TOOLS or (
            call["name"] in NATIVE_MESSAGES and operation in READ_ONLY_OPERATIONS | _CONTROL_OPERATIONS)
        if self.child is not None and call["name"] in self.child.info.get("read_tools", []):
            read_only = True
        if call["name"] in NATIVE_MESSAGES and operation == "software_preflight":
            read_only = False  # A configured plugin may launch a host process.
        mcp_sourced = is_mcp_tool(getattr(request, "tool", None))
        if mcp_sourced:
            declared = await asyncio.to_thread(mcp_read_policy, request.tool)
            read_only = (self.control.task_policy is not None and "read" in self.control.task_policy["effects"]
                         and declared is not None and mcp_read_arguments_match(declared, call.get("args") or {}))
        resuming_dispatch = (self.child is None and call["name"] in NATIVE_MESSAGES and operation in _CONTROL_OPERATIONS
                             and receipt is not None and receipt["state"] == "waiting")
        closing_control = (self.control.task_policy is not None and self.child is None
                           and self.control.research.closing["started"]
                           and call["name"] in {"ndt_delivery", "submit_delivery", "research_review", "report_source_review"})
        if operation not in _CONTROL_TOOLS and not closing_control:
            if self.child and self.child.deadline is not None and time.monotonic() >= self.child.deadline:
                if message := await self._tool_stage_request(request, "phase_time"):
                    return message
            phase_info = self.phase_info()
            bound_calls = phase_info.get("single_step_calls")
            if not resuming_dispatch and bound_calls and bound_calls.get(call_id) != digest([call["name"], call.get("args") or {}]):
                return ToolMessage(content="该调用不在本次单步授权内，请先交付已取得的结果。",
                                   tool_call_id=call["id"], name=call["name"], status="error")
            if not resuming_dispatch and (phase_info.get("lease_calls") == 0 or phase_info["stage_tool_calls"] >= self._tool_limit()):
                if message := await self._tool_stage_request(request, "phase_budget"):
                    return message
            if call["name"] != "tool_search" and (call["name"] not in phase_info.get("allowed_tools", phase_info["tools"])
                    or (self.child is None and mcp_sourced and call["name"] in {"web_search", "web_fetch", "research_progress"})):
                if message := await self._tool_stage_request(request, "scope_expansion"):
                    return message
            if self.child and not await self._admit_repeat_work_order(call["name"]):
                return ToolMessage(content="本次工具额度未获批准，请交接已有资料与缺口。",
                                   tool_call_id=call["id"], name=call["name"], status="error")
        preflight_error, binding = None, {}
        input_binding = None
        if self.child is not None and self.control.task_contract is not None:
            sources = self.control.selected_inputs(self.child.info.get("budget_goal_ids", []),
                selected_refs=self.child.info.get("input_refs"))
            if call["name"] == "read_conversation_file" and (call.get("args") or {}).get("input_ref"):
                from app.ndt.conversation_files import conversation_input_binding
                input_binding = await asyncio.to_thread(conversation_input_binding,
                    owner=self.control.store.owner, thread_id=self.control.store.thread_id,
                    input_ref=call["args"]["input_ref"], inputs=sources)
            elif call["name"] == "read_conversation_file" and not (call.get("args") or {}).get("output_ref"):
                return ToolMessage(content="请使用本工单已经绑定的 input_ref 读取输入，或使用已交接的 output_ref 读取成果。",
                    tool_call_id=call["id"], name=call["name"], status="error")
            if call["name"] == "stage_progress" and (call.get("args") or {}).get("outcome") == "complete" and sources:
                from app.ndt.conversation_files import conversation_input_binding, conversation_input_coverage
                receipts = await self.control.on_owner_loop(self.control.store.effect_receipts)
                missing = []
                for source in sources:
                    await asyncio.to_thread(conversation_input_binding, owner=self.control.store.owner,
                        thread_id=self.control.store.thread_id, input_ref=source["input_ref"], inputs=sources)
                    coverage = conversation_input_coverage(source, receipts, owner=self.control.store.owner,
                        thread_id=self.control.store.thread_id, project_id=self.control.store.project_id,
                        run_id=self.control.store.run_id, phase_ids={self.child.phase_id})
                    if not coverage["complete"]:
                        missing.append(coverage)
                if missing:
                    return ToolMessage(content=json.dumps({"status": "rejected", "reason": "incomplete_input_read",
                        "inputs": missing, "message": "尚未读齐本工单所选输入。按 input_ref 继续读取缺失范围后再交付。"}, ensure_ascii=False),
                        tool_call_id=call["id"], name=call["name"], status="error")
            if (call["name"] == "stage_progress" and (call.get("args") or {}).get("outcome") == "complete"
                    and not (self.child.info.get("review_scope") or {}).get("node_id")):
                from app.ndt.contract_delivery import file_body_matches
                from app.ndt.conversation_files import conversation_file_binding
                targets = [goal.get("delivery_target") for goal in self.control.task_contract["goals"]
                    if goal["id"] in self.child.info.get("budget_goal_ids", [])
                    and (goal.get("delivery_target") or {}).get("kind") == "conversation_file"]
                outputs = await self.control.conversation_outputs(self.child) if targets else []
                for target in targets:
                    matches = [item for item in outputs if item["writer_phase_id"] == self.child.phase_id
                        and (not target.get("filename") or os.path.normcase(item["filename"]) == os.path.normcase(target["filename"]))]
                    if not matches:
                        return ToolMessage(content=json.dumps({"status": "rejected", "reason": "missing_required_output",
                            "target": target, "message": "本任务要求交付会话文件，但尚无本工单的成功写入回执。请实际写入成果，再报告complete。"}, ensure_ascii=False),
                            tool_call_id=call["id"], name=call["name"], status="error")
                    for output in matches:
                        await asyncio.to_thread(conversation_file_binding, owner=self.control.store.owner,
                            thread_id=self.control.store.thread_id, project_id=self.control.store.project_id,
                            run_id=self.control.store.run_id, phase_id=self.child.phase_id, output_ref=output["output_ref"],
                            expected_hash=output["content_hash"], outputs=outputs)
                    body = call["args"].get("result_body")
                    if isinstance(body, str) and not file_body_matches(self.control.task_contract,
                            self.child.info["budget_goal_ids"], matches, hashlib.sha256(body.encode("utf-8")).hexdigest()):
                        return ToolMessage(content=json.dumps({"status": "rejected", "reason": "file_body_mismatch",
                            "target": target, "message": "文件与提交正文不一致。核对写入回执，必要时修订原文件，再将保存的完整原文逐字填入 result_body，保留换行。"},
                            ensure_ascii=False), tool_call_id=call["id"], name=call["name"], status="error")
        if self.child is not None and call["name"] == "read_conversation_file" and (call.get("args") or {}).get("output_ref"):
            binding = await self.child.binding(call, runtime=request.runtime)
        if self.child is not None and not read_only:
            binding = await self.child.binding(call, runtime=request.runtime)
            if (receipt is None and not mcp_sourced and not binding.get("resource_unavailable")
                    and call["name"] in NATIVE_MESSAGES and operation in {"draft_create", "draft_update"}):
                from app.ndt.tools import NdtTools
                if isinstance(self.child.operations, NdtTools):
                    preflight_error = await self.child.operations.preflight_draft(action_of(call))
            if preflight_error is None and (message := await self._authorize_child_write(call, request, phase_id=phase_id, call_id=call_id,
                    argument_hash=argument_hash, operation=operation, receipt=receipt, binding=binding)):
                return message
        if self.control.state.get("stopped"):
            return ToolMessage(content="用户已停止执行。", tool_call_id=call["id"], name=call["name"], status="error")
        if self.child and self.child.info.get("returned_to_lead"):
            return await self._cancelled_tool_result(call, call_id, phase_id)
        handoff_control = operation in {"stage_progress", "research_progress", "ask_clarification"} and not mcp_sourced
        if self.control.task_policy is not None and not closing_control and not handoff_control:
            if not self.control.research.reserve_tool_attempt(call_id, operation):
                return ToolMessage(content=json.dumps({"status": "blocked", "reason": "request_budget_exhausted",
                    "effect_status": "not_started", "message": "本请求的执行预算已用完，请交接已核实成果与剩余缺口。"}, ensure_ascii=False),
                    tool_call_id=call["id"], name=call["name"], status="error")
            await self.control.persist()
        if operation not in _CONTROL_TOOLS and not resuming_dispatch and not closing_control:
            if not self._reserve_tool_slot():
                if message := await self._tool_stage_request(request, "phase_budget"):
                    return message
                return await self.awrap_tool_call(request, handler)
            if knowledge_search:
                with self.control.state_lock:
                    self.child.info.setdefault("pending_knowledge_searches", {})[call_id] = knowledge_search
            await self.control.persist()
        # Waiting for a human decision does not preserve the old account or
        # server configuration. The enclosing wrapper resets this fresh context.
        set_current_user(await self.control.execution_identity())
        if message := await self._mcp_access_error(request):
            return message
        if await self.control.check_stopped():
            return ToolMessage(content="用户已停止执行。", tool_call_id=call["id"], name=call["name"], status="error")
        if self.child is not None and call["name"] in NATIVE_MESSAGES:
            check_permissions = getattr(self.child.operations, "check_action_permissions", None)
            if callable(check_permissions):
                await check_permissions(action_of(call))
        if self.control.task_policy is not None and self.child is not None and not read_only and preflight_error is None:
            if message := await self.control.on_owner_loop(self._reserve_effect, call, call_id, binding, lease):
                return message
        await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
            tool_name=call["name"], arguments_hash=argument_hash, state="started")
        request = WorkerExecutionContext.admitted(self.control, call_id).bind_request(request)
        from app.ndt.kb.search_results import current_search_scope

        search_scope_token = current_search_scope.set((self.control, phase_id))
        file_token = None
        conversation_token = None
        input_token = None
        if input_binding is not None:
            from app.ndt.conversation_files import conversation_input_access
            input_token = conversation_input_access.set(input_binding)
        if binding.get("conversation_output"):
            from app.ndt.conversation_files import conversation_file_access
            conversation_token = conversation_file_access.set(binding)
        if self.child is not None and not read_only and binding.get("file_guard"):
            guard = binding["file_guard"]
            file_token = approved_file_versions.set({(guard["sandbox_id"], guard["path"]): binding["resource_version"]})
        try:
            if preflight_error is not None:
                rejected = await self.child.operations.execute(action_of(call), runtime=request.runtime, preflight_error=preflight_error)
                result = ToolMessage(content=json.dumps(rejected, ensure_ascii=False), tool_call_id=call["id"], name=call["name"])
            else:
                if self.control.task_policy is None:
                    result = await handler(request)
                else:
                    budget = self.control.research.snapshot()
                    remaining = budget["seconds_remaining" if closing_control or handoff_control else "work_seconds_remaining"]
                    async with asyncio.timeout(remaining):
                        result = await handler(request)
        except GraphBubbleUp:
            await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
                tool_name=call["name"], arguments_hash=argument_hash, state="waiting")
            raise
        except BaseException as exc:
            await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
                tool_name=call["name"], arguments_hash=argument_hash, state="failed" if read_only else "unknown")
            if not read_only and self.child is not None and isinstance(exc, Exception):
                await self._unknown_effect(call, call_id, operation)
                return ToolMessage(content="上次操作的执行结果尚未确认，未自动重试。",
                                   tool_call_id=call["id"], name=call["name"], status="error")
            raise
        finally:
            if input_token is not None:
                conversation_input_access.reset(input_token)
            if conversation_token is not None:
                conversation_file_access.reset(conversation_token)
            if file_token is not None:
                approved_file_versions.reset(file_token)
            current_search_scope.reset(search_scope_token)
        if isinstance(result, ToolMessage):
            result = normalize_tool_result(result)
            if self.child is not None and call["name"] == "stage_progress":
                try:
                    feedback = json.loads(result.content)
                except (ValueError, TypeError):
                    feedback = {}
                if isinstance(feedback, dict) and feedback.get("reason") == "invalid_stage_report":
                    with self.control.state_lock:
                        self.child.info["knowledge_claim_failures"] = self.child.info.get("knowledge_claim_failures", 0) + 1
                        exhausted = self.child.info["knowledge_claim_failures"] >= 3
                        if exhausted:
                            self.child.info["stage_report"] = {"outcome": "blocked", "summary": "阶段交接格式连续校验失败，已保留成功读取记录。",
                                "remaining": ["交接格式尚未通过，未完成证据复核。"], "knowledge_claims": [], "knowledge_binding_status": "failed"}
                    result = result.model_copy(update={"content": json.dumps({**feedback, "retry_allowed": not exhausted}, ensure_ascii=False)})
            waiting, uncertain_effect, version_changed = self._classify_tool_result(call, result, read_only, mcp_sourced)
            await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
                tool_name=call["name"], arguments_hash=argument_hash, state="waiting" if waiting else "unknown" if uncertain_effect else "failed" if version_changed else "completed",
                response=None if waiting else result.model_dump(mode="json"))
            if version_changed and self.child is not None:
                row = await self.control.request(phase_id, reason="resource_version_changed", operation=operation,
                    arguments=call.get("args") or {}, binding=await self.child.binding(call, runtime=request.runtime), invocation_id=call_id)
                choice = await self.control.resolve(row)
                if choice in {"stop", "return_to_lead"} or self.child.info.get("adjusted_invocation") == call_id:
                    return result
                return await self.awrap_tool_call(request, handler)
            if uncertain_effect and self.child is not None:
                await self._unknown_effect(call, call_id, operation)
            result = self._record_success(call_id, call, result, **knowledge_search)
        await self.control.persist()
        # A replayed interrupt can return an earlier wake-up. A newly discovered
        # sibling approval must pause this tool again, not commit its waiting result.
        while self.child is None and not self.control.state.get("stopped") and self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
        return result

    def _evidence_handoff_gate(self, request, operation):
        if (self.child is None or not _evidence_stage_worker(self.child.info) or operation not in _EVIDENCE_OPERATIONS
                or is_mcp_tool(getattr(request, "tool", None))):
            return None
        report = self.child.info.get("stage_report") or {}
        if report.get("outcome") in {"complete", "blocked"}:
            reason = "evidence_stage_settled"
            detail = "当前阶段已交接，请由主智能体复核已有证据和缺口。"
        else:
            # Parallel tools cannot run ahead of a terminal handoff in their batch.
            reports = [call.get("args") or {} for call in _tool_batch(request) if call["name"] == "stage_progress"]
            if not any(item.get("outcome") == "blocked" or
                       item.get("outcome") == "complete" and item.get("remaining") == [] and not self._acceptance_gaps()
                       for item in reports):
                return None
            reason = "evidence_handoff_pending"
            detail = "同批已提交阶段交接。请先使用交接结果，若交接被退回，再单独提交仍然必要的操作。"
        call = request.tool_call
        return ToolMessage(content=json.dumps({"status": "blocked", "reason": reason, "effect_status": "not_started",
            "message": detail}, ensure_ascii=False), tool_call_id=call["id"], name=call["name"], status="error")

    async def _authorize_child_write(self, call, request, *, phase_id, call_id, argument_hash, operation, receipt, binding):
        """Resolve exact write grants or return a saved/blocked outcome."""
        recovered = None
        if receipt and receipt["state"] in {"started", "unknown"} and self.child.operations is not None and call["name"] in NATIVE_MESSAGES:
            recovered = await self.child.operations.reconcile_approval_call(action_of(call), call_id, runtime=request.runtime)
        if recovered is not None:
            message = ToolMessage(content=json.dumps(recovered, ensure_ascii=False), tool_call_id=call["id"], name=call["name"])
            await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
                tool_name=call["name"], arguments_hash=argument_hash, state="completed", response=message.model_dump(mode="json"))
            message = self._record_success(call_id, call, message)
            await self.control.persist()
            return message
        uncertain = bool(receipt and receipt["state"] in {"started", "unknown"})
        if self.control.task_policy is not None:
            with self.control.state_lock:
                active = call_id in self.control.active_effects
            if active:
                return self._effect_in_progress(call)
            if uncertain:
                await self._unknown_effect(call, call_id, operation)
                return ToolMessage(content=json.dumps({"status": "blocked", "reason": "unknown_effect",
                    "effect_status": "unknown", "retry_allowed": False}, ensure_ascii=False),
                    tool_call_id=call["id"], name=call["name"], status="error")
            if message := await self._task_effect_conflict(call, call_id, binding):
                return message
            if await self._task_write_admitted(call, binding):
                with self.control.state_lock:
                    self.child.info.setdefault("write_authorizations", {})[call_id] = {
                        "operation": operation, "status": "task_authorized", "scope": "task",
                        "engineering_approval": False,
                        "notice": "操作在本次任务的既有授权内自动执行；未追加用户确认，执行授权不构成工程批准。"}
                return None
        granted = None if uncertain else next((row for row in reversed(self.control.approvals)
            if row["state"] == "decided" and row["phase_id"] == phase_id and row.get("grant") and approved_for_presentation(row)
            and row["proposal"]["operation"] == operation
            and row["grant"]["binding"] == binding
            and (row["grant"]["kind"] == "phase" or (row["grant"]["arguments_hash"] == argument_hash
                 and row["grant"].get("invocation_id") == call_id))), None)
        if granted is None:
            args = call.get("args") or {}
            action = action_of(call)
            draft = action.get("draft", {}) if isinstance(action, dict) else {}
            preview = draft.get("content") or args.get("content") or args.get("command") or ""
            if not preview:
                preview = json.dumps(args, ensure_ascii=False, indent=2)
            row = await self.control.request(phase_id, reason="unknown_result" if uncertain else "resource_changed" if binding.get("resource_unavailable") else "major_operation",
                operation=operation, arguments=args, binding=binding, preview=str(preview), invocation_id=call_id,
                budget=self._phase_budget())
            choice, granted = await self.control.resolve(row, return_row=True)
            if choice == "return_to_lead":
                return await self._cancelled_tool_result(call, call_id, phase_id)
            if self.child.info.get("adjusted_invocation") == call_id:
                return ToolMessage(content="原操作未执行，已交回主智能体重新规划。",
                                   tool_call_id=call["id"], name=call["name"], status="error")
            if choice == "stop" or uncertain or binding.get("resource_unavailable"):
                return ToolMessage(content="未重复执行该操作；已保留记录，需要先核验执行结果。" if uncertain else "用户已停止执行。",
                                   tool_call_id=call["id"], name=call["name"], status="error")
        with self.control.state_lock:
            self.child.info.setdefault("write_authorizations", {})[call_id] = {
                "approval_id": granted["approval_id"], "operation": operation, "status": "user_approved",
                "scope": granted["grant"]["kind"], "engineering_approval": False,
                "notice": "本次操作已触发执行审批，并已获得用户确认后执行。不能表述为未触发审批、无需审批或未暂停。执行授权不构成工程批准。"}
        return None

    async def _task_write_admitted(self, call, binding):
        effects = self.control.task_policy["effects"]
        if binding.get("resource_unavailable"):
            return False
        if call["name"] in NATIVE_MESSAGES:
            from app.ndt.task_outputs import stable_effect_key, task_owned_draft
            from app.ndt.tools import NdtTools
            if not isinstance(self.child.operations, NdtTools):
                return False
            operation = operation_of(call)
            if operation == "draft_create" and "draft_create" in effects:
                if (binding.get("create_slot") or {}).get("state") != "absent":
                    return False
                goals = self.child.info.get("budget_goal_ids") or (self.child.info.get("review_scope") or {}).get("user_goal_ids") or ()
                key = stable_effect_key(call, binding, original_goal_ids=goals)
                prior = self.control.state.get("effect_slots", {}).get(key)
                call_id = digest([self.control.store.run_id, self.child.phase_id, call["id"]])
                return bool(key) and (prior is None or prior["call_id"] == call_id)
            if operation == "draft_update" and "draft_update_owned" in effects:
                return await self.control.on_owner_loop(task_owned_draft, self.control.store, binding)
            if operation == "demo_calculate" and "compute" in effects:
                return True
            if operation in {"submit", "software_preflight"} and "compute" in effects:
                return (binding.get("compute") or {}).get("compute_allowed") is True
        if call["name"] == "write_conversation_file":
            return (binding.get("resource_version") == "absent" and "file_create" in effects
                    or binding.get("output_owned") is True and (binding.get("conversation_output") or {}).get("created_in_task") is True
                    and "file_update_owned" in effects)
        return False

    def _effect_key(self, call, binding):
        from app.ndt.task_outputs import stable_effect_key
        if call["name"] in {"write_conversation_file", "write_file", "str_replace"} and binding.get("file_guard"):
            guard = binding["file_guard"]
            return digest(["file_effect", self.control.store.owner, self.control.store.thread_id, self.control.store.run_id,
                           guard["sandbox_id"], guard["path"]])
        goals = self.child.info.get("budget_goal_ids") or (self.child.info.get("review_scope") or {}).get("user_goal_ids") or ()
        key = stable_effect_key(call, binding, original_goal_ids=goals)
        if key is not None:
            return key
        # Unknown adapters expose no reliable effect target. Preserve one broad
        # tool slot across model argument/call-id changes until its result is known.
        return digest(["unclassified_effect", self.control.store.run_id, call["name"], operation_of(call)])

    @staticmethod
    def _effect_arguments(call):
        args = copy.deepcopy(call.get("args") or {})
        action = args.get("action") if call["name"] == "ndt_action" else args
        if isinstance(action, dict):
            action.pop("idempotency_key", None)
        return digest(args)

    async def _task_effect_conflict(self, call, call_id, binding):
        key = self._effect_key(call, binding)
        with self.control.state_lock:
            prior = copy.deepcopy(self.control.state.get("effect_slots", {}).get(key))
        if prior is None or prior["call_id"] == call_id:
            return None
        receipt = await self.control.on_owner_loop(self.control.store.receipt, prior["call_id"])
        if receipt is not None and receipt["state"] in {"completed", "failed"}:
            if (receipt["state"] == "completed" and prior.get("effect_arguments_hash") == self._effect_arguments(call)
                    and receipt.get("response")):
                message = ToolMessage.model_validate(receipt["response"])
                if tool_result_outcome(message) == "succeeded":
                    if binding.get("file_guard"):
                        from app.ndt.conversation_files import conversation_output_from_receipt
                        proof = conversation_output_from_receipt(receipt, owner=self.control.store.owner,
                            thread_id=self.control.store.thread_id, project_id=self.control.store.project_id,
                            run_id=self.control.store.run_id, phase_id=receipt["phase_id"], call_id=receipt["call_id"])
                        # A historical "OK" has no current-file proof. A new
                        # invocation must use its own real grant in that case.
                        if proof is None or proof["after_version"] != binding.get("resource_version"):
                            return None
                    return message.model_copy(update={"tool_call_id": call["id"], "name": call["name"]})
            return None
        return ToolMessage(content=json.dumps({"status": "blocked", "reason": "unknown_effect",
            "effect_status": "unknown", "retry_allowed": False,
            "message": "同一输出或资源的上次操作尚未确认，不能通过新调用或新幂等键重复执行。"}, ensure_ascii=False),
            tool_call_id=call["id"], name=call["name"], status="error")

    @staticmethod
    def _effect_in_progress(call):
        return ToolMessage(content=json.dumps({"status": "blocked", "reason": "effect_in_progress",
            "effect_status": "not_started", "retry_allowed": False,
            "message": "同一调用仍在执行，未重复发送；请使用原调用回执。"}, ensure_ascii=False),
            tool_call_id=call["id"], name=call["name"], status="error")

    def _named_file_target(self, call, binding):
        """A requested filename is stable across worker attempts. A physical path is not."""
        if call["name"] != "write_conversation_file":
            return None
        output = binding.get("conversation_output")
        contract = self.control.task_contract
        if not output or not contract or contract["state"] != "ready":
            return None
        name = os.path.normcase(output["filename"])
        for goal in contract["goals"]:
            target = goal.get("delivery_target") or {}
            if target.get("kind") == "conversation_file" and os.path.normcase(target.get("filename") or "") == name:
                return name
        return None

    async def _reserve_effect(self, call, call_id, binding, lease):
        """Reserve on the owning loop before journaling started or sending work."""
        async with self.control.effect_lock:
            with self.control.state_lock:
                if call_id in self.control.active_effects:
                    return self._effect_in_progress(call)
            receipt = await self.control.store.receipt(call_id)
            if receipt is not None:
                if receipt["arguments_hash"] != digest(call.get("args") or {}):
                    raise ApprovalConflict("同一调用的参数已变化。")
                if receipt["state"] == "completed" and receipt.get("response"):
                    return ToolMessage.model_validate(receipt["response"])
                if receipt["state"] in {"started", "unknown", "waiting"}:
                    return ToolMessage(content=json.dumps({"status": "blocked", "reason": "unknown_effect",
                        "effect_status": "unknown", "retry_allowed": False}, ensure_ascii=False),
                        tool_call_id=call["id"], name=call["name"], status="error")
            if message := await self._task_effect_conflict(call, call_id, binding):
                return message
            key = self._effect_key(call, binding)
            name = self._named_file_target(call, binding)
            if name and binding.get("resource_version") == "absent":
                # A worker can fail between a confirmed write and its final report.
                # Check under the reservation lock, including after a restart.
                with self.control.state_lock:
                    # Legacy reservations lack a filename, so an unresolved
                    # conversation write cannot be ruled out as the same target.
                    other_calls = [slot["call_id"] for slot in self.control.state.get("effect_slots", {}).values()
                                   if slot["call_id"] != call_id and slot.get("operation") == "write_conversation_file"
                                   and slot.get("named_file", name) == name]
                for previous in other_calls:
                    saved = await self.control.store.receipt(previous)
                    if saved is None or saved["state"] not in {"completed", "failed"}:
                        return ToolMessage(content=json.dumps({"status": "blocked", "reason": "unknown_effect",
                            "effect_status": "unknown", "retry_allowed": False}),
                            tool_call_id=call["id"], name=call["name"], status="error")
                # Older snapshots have only path-based slots. Native receipts also
                # cover those without granting the next worker access to the file.
                if any(os.path.normcase(item["filename"]) == name for item in await self.control.conversation_outputs()):
                    return ToolMessage(content=json.dumps({"status": "blocked", "reason": "existing_task_output",
                        "effect_status": "not_started", "retry_allowed": False,
                        "message": "本任务已写入该成果，不可重复新建。仅可按已交接的原文件引用和版本修订，否则报告待核对。"},
                        ensure_ascii=False), tool_call_id=call["id"], name=call["name"], status="error")
            with self.control.state_lock:
                self.control.active_effects[call_id] = lease
                self.control.state.setdefault("effect_slots", {})[key] = {"call_id": call_id,
                    "phase_id": self.child.phase_id, "operation": operation_of(call),
                    **({"named_file": name} if name else {}),
                    "effect_arguments_hash": self._effect_arguments(call)}
            await self.control.persist()
        return None

    def _reserve_tool_slot(self):
        """Reserve before awaiting: parallel calls share the stage allowance."""
        info = self.phase_info()
        with self.control.state_lock:
            if info.get("lease_calls") == 0 or info["stage_tool_calls"] >= self._tool_limit():
                return False
            info["tool_calls"] = info.get("tool_calls", 0) + 1
            info["stage_tool_calls"] += 1
            # Older snapshots cannot prove a historical peak; preserve unknown.
            peak = info.get("stage_tool_calls_peak")
            if type(peak) is int and peak >= 0:
                info["stage_tool_calls_peak"] = max(peak, info["stage_tool_calls"])
            if info.get("lease_calls") is not None:
                info["lease_calls"] -= 1
            return True

    def _classify_tool_result(self, call, result, read_only, mcp_sourced):
        """Interpret reported effects; only native results prove not_started."""
        waiting = False
        uncertain_effect = not read_only and result.status == "error"
        version_changed = False
        try:
            observed = json.loads(result.content) if isinstance(result.content, str) else {}
            if isinstance(observed, dict) and call["name"] in NATIVE_MESSAGES:
                uncertain_effect = not read_only and (observed.get("effect_status") == "unknown" or
                    observed.get("error_code") in {"tool_failed", "tool_timeout", "agent_interrupted"})
            elif not mcp_sourced and isinstance(observed, dict) and observed.get("effect_status") == "not_started":
                uncertain_effect = False
                version_changed = observed.get("error_code") == "resource_version_changed"
        except (ValueError, TypeError):
            pass
        if self.child is None:
            try:
                output = json.loads(result.content) if isinstance(result.content, str) else {}
                waiting = output.get("state") == "waiting_approval"
            except (ValueError, TypeError):
                pass
        return waiting, uncertain_effect, version_changed

    def _record_success(self, call_id, call, result, **knowledge_search):
        """Observe search outcomes before registering successful evidence and actions."""
        if self.child is not None and call["name"] in NATIVE_MESSAGES:
            authorization = self.child.info.get("write_authorizations", {}).get(call_id)
            if authorization:
                try:
                    body = json.loads(result.content)
                except (ValueError, TypeError):
                    body = None
                if isinstance(body, dict):
                    body["execution_authorization"] = authorization
                    result = result.model_copy(update={"content": json.dumps(body, ensure_ascii=False)})
        if self.child is None or operation_of(call) in _CONTROL_TOOLS or call["name"] == "read_tool_output":
            return result
        outcome = tool_result_outcome(result)
        with self.control.state_lock:
            seen_query = call["id"] in self.child.info.get("knowledge_queries", {})
            identifiers = record_knowledge_result(self.child.info, call, result, outcome=outcome, **knowledge_search)
            self.child.info.get("pending_knowledge_searches", {}).pop(call_id, None)
            observation = self.child.info.get("knowledge_queries", {}).get(call["id"], {})
            applied = self.child.info.setdefault("successful_call_ids", [])
            if call_id not in applied and not seen_query and (outcome == "succeeded" or outcome != "failed" and observation.get("empty")):
                denials = self.child.info.get("permission_denials", {})
                for denied_id in [key for key, row in denials.items() if row.get("operation") == operation_of(call)]:
                    del denials[denied_id]
            if outcome != "succeeded" or observation.get("empty"):
                return result
            if call_id in applied:
                return annotate_knowledge_result(result, identifiers)
            applied.append(call_id)
            self.child.info["successful_calls"] += 1
            names = self.child.info.setdefault("successful_tools", [])
            if call["name"] not in names:
                names.append(call["name"])
        return annotate_knowledge_result(result, identifiers)

    async def _unknown_effect(self, call, call_id, operation):
        if self.control.task_policy is not None:
            with self.control.state_lock:
                self.child.info["effect_status"] = "unknown"
                self.control._return_to_lead(self.child.phase_id, call_id,
                    "操作结果未知，必须先核验；已阻止自动重放和新幂等键绕过。", uncertain=True)
            await self.control.persist()
            return "return_to_lead"
        row = await self.control.request(self.child.phase_id, reason="unknown_result", operation=operation,
            arguments=call.get("args") or {}, binding=await self.child.binding(call),
            invocation_id=call_id, summary="工具报告异常，执行结果需要核验；不会自动重试。")
        return await self.control.resolve(row)

    def _local_standard_lookup_blocked(self, messages):
        info = self.child.info
        tools = set(info["tools"])
        standard_lookup_tools = STANDARD_OPERATIONS | _CONTROL_TOOLS | _WORKER_ONLY_TOOLS
        if info.get("expert_role") == "ndt-standards-expert" and not info.get("successful_calls"):
            standard_lookup_tools |= READ_ONLY_OPERATIONS | {"ndt_action", *(k for k, op in EXPERT_TOOLS.items() if op in READ_ONLY_OPERATIONS)}
        if (self.document_kind is not None or not tools & STANDARD_SEARCH_OPERATIONS
                or tools - standard_lookup_tools
                or info.get("knowledge_reads") or self._acceptance_gaps() or self._pending_stage_approval() is not None):
            return False
        searches = [row for row in info.get("knowledge_queries", {}).values()
                    if row.get("operation") in STANDARD_SEARCH_OPERATIONS]
        if not searches:
            return False
        if not any(not item.startswith("catalog:") for row in searches for item in row.get("candidates", ())):
            return True
        return any(isinstance(message, ToolMessage) and (
            message.name in STANDARD_READ_OPERATIONS and tool_result_outcome(message) == "failed"
            or message.name in STANDARD_SEARCH_OPERATIONS and "knowledge_search_no_progress" in message.text
        ) for message in messages)

    async def _standard_lookup_handoff(self):
        answer = "本轮本地检索未取得可核验的条款原文。"
        with self.control.state_lock:
            self.child.info["stage_report"] = {"outcome": "blocked", "summary": answer,
                "remaining": ["取得并核对适用版本的条款原文。"], "knowledge_claims": []}
        await self.control.persist()
        return AIMessage(content=answer, additional_kwargs={"stage_blocked": True})

    @hook_config(can_jump_to=["model"])
    async def aafter_agent(self, state, runtime):
        if self.child is None or self.child.info.get("returned_to_lead") or self.control.state.get("stopped"):
            return None
        messages = state.get("messages", [])
        if any(isinstance(message, AIMessage) and any(message.additional_kwargs.get(key) for key in
               ("deerflow_error_fallback", "safety_termination", "refusal", "ndt_report_recovery_stopped", "request_budget_exhausted")) for message in messages[-1:]):
            return None
        batch = self.child.batch
        report = self.child.info.get("stage_report")
        if has_completed_evidence_report(self.child.info) and not self._acceptance_gaps():
            return None
        if self._blocked_web_handoff():
            return None
        if batch is not None and batch.report and batch.task.needs_budget_decision():
            return None  # Return the research receipt for the lead's decision before requesting another stage.
        if batch is not None and batch.report and self.document_kind is None and not self._acceptance_gaps():
            from app.ndt.integrations import WEB_TOOL_NAMES
            local_results = set(self.child.info.get("successful_tools", ())) - WEB_TOOL_NAMES - _CONTROL_TOOLS
            if (not self.child.info.get("require_stage_report") or not local_results) and (
                batch.report["outcome"] in {"complete", "ready_for_review", "blocked"}
            ):
                return None  # The settled batch is the handoff. Only its lead may verify and extend it.
        if batch is None and (report is None or report.get("outcome") != "blocked") and self._local_standard_lookup_blocked(messages):
            return {"messages": [await self._standard_lookup_handoff()]}
        if self.child.info.get("require_stage_report") and report is None and not self.child.info.get("report_requested"):
            with self.control.state_lock:
                self.child.info["report_requested"] = True
            await self.control.persist()
            return {"messages": [HumanMessage(content=_STAGE_DELIVERY_PROMPT, name="stage_delivery")], "jump_to": "model"}
        if report and report.get("outcome") in {"partial", "blocked"}:
            limits = {m.name: m.additional_kwargs["tool_budget_exhausted"]["limit"] for m in messages
                      if isinstance(m, ToolMessage) and isinstance(m.additional_kwargs.get("tool_budget_exhausted"), dict)
                      and type(m.additional_kwargs["tool_budget_exhausted"].get("limit")) is int}
            phase_limit = self._tool_limit()
            if self.child.info["stage_tool_calls"] >= phase_limit:
                limits["phase_tool_calls"] = phase_limit
            if limits and (report["outcome"] == "blocked" or any(name != "phase_tool_calls" for name in limits)):
                with self.control.state_lock:
                    self.child.info["budget_handoff"] = {"limits": limits, "remaining": report.get("remaining", [])}
                await self.control.persist()
                return None
        if report and report.get("outcome") == "blocked":
            # Blocked is a handoff, not permission to retry or proof of completion.
            # Keep required-operation gaps and the original report for lead review.
            gaps = list(dict.fromkeys([*report.get("remaining", []), *self._acceptance_gaps()]))
            text = "子任务已停止，尚未完成交付。\n待核对的执行说明：" + report.get("summary", "")[:4000]
            if gaps:
                text += "\n待补充：" + "；".join(gaps[:16])
            return {"messages": [AIMessage(content=text, additional_kwargs={"stage_blocked": True})]}
        unfinished = batch is not None and (not batch.report or batch.report.get("outcome") not in {"complete", "ready_for_review"})
        unfinished = unfinished or (self.child.info.get("require_stage_report") and (not report or report["outcome"] != "complete"))
        unfinished = unfinished or bool(self._acceptance_gaps())
        unsuccessful = self.child.info["stage_tool_calls"] > 0 and self.child.info["successful_calls"] == 0
        if not unfinished and not unsuccessful:
            return None
        if self.control.research and not self.control.research.can_continue_work() and self._pending_stage_approval() is None:
            return {"messages": [self._request_budget_handoff()]}
        boundary = self._phase_budget()["boundary"]
        if boundary:
            reason = "phase_budget"
        elif self.child.deadline is not None and time.monotonic() >= self.child.deadline:
            reason = "phase_time"
        elif report and report["outcome"] == "partial" and self.child.info["successful_calls"]:
            return None  # The lead can plan the next step within the existing budget.
        else:
            reason = "no_result"
        choice = await self._stage_request(reason)
        if choice == "return_to_lead":
            return {"messages": [AIMessage(content="原委派已撤回，由主智能体重新评估。", additional_kwargs={"stage_blocked": True})]}
        if choice == "stop":
            return {"messages": [AIMessage(content=self._partial_answer(), additional_kwargs={"approval_stopped": True})]}
        instruction = "只继续原任务尚未完成的部分；换用可补齐缺口的策略，不重复无进展操作。"
        return {"messages": [HumanMessage(content=instruction, name="stage_authorization")], "jump_to": "model"}
