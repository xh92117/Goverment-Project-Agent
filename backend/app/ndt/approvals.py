"""Adaptive, server-enforced phase grants and durable human interruptions."""

import asyncio
import copy
import hashlib
import json
import threading
import time
from contextvars import ContextVar
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.ndt.approval_store import ApprovalConflict, ApprovalStopped, has_stop_decision
from app.ndt.approval_review import approved_for_presentation, consent_parameters, review_child_request
from app.ndt.delegation import delegation_effect_unknown, delegation_rejection
from app.ndt.document_previews import DocumentPreviewSources
from app.ndt.expert_handoff import Finding
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.kb.access_sop import STANDARD_OPERATIONS
from app.ndt.kb.handoff import KnowledgeClaim, WikiNavigation, annotate_knowledge_result, record_knowledge_result, validate_claims
from app.ndt.roles import READ_ONLY_OPERATIONS
from deerflow.runtime.user_context import require_current_user
from deerflow.sandbox.file_versions import approved_file_versions
from deerflow.tools.mcp_metadata import is_mcp_tool
from deerflow.tools.results import normalize_tool_result, tool_result_succeeded

# A plan node keeps its identity across a pause, independently of sibling tasks.
plan_node_identity = ContextVar("ndt_plan_node_identity", default="")
plan_node_acceptance = ContextVar("ndt_plan_node_acceptance", default=None)
current_tool_execution_id = ContextVar("ndt_tool_execution_id", default="")
current_approval_runtime = ContextVar("ndt_approval_runtime", default=None)
_READ_TOOLS = {"web_search", "web_fetch", "read_conversation_file", "read_file", "ls", "glob", "grep", "tool_search", "memory_search", "memory_get",
               "read_knowledge_handoff",
               "search_public_knowledge", "search_private_knowledge", "read_public_evidence", "read_private_evidence"} | STANDARD_OPERATIONS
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
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    outcome: Literal["complete", "partial", "blocked"] = Field(
        description="complete: original request answered, including verified absence of requested evidence; remaining must be empty. partial: necessary original-task work is still executable with assigned tools and available data. blocked: required external data/confirmation is missing; hand off verified results and gaps without another execution stage. Never claim unsupported conclusions.")
    summary: str = Field(min_length=1, max_length=4000, description="Verified delivery, source limitations and uncertainties. Limitations of the source are not automatically unfinished work.")
    remaining: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(max_length=16,
        description="Only unfinished obligations of the original user request. Use [] when the requested explanation and its limitations have been delivered. Put optional follow-ups, absent source thresholds, and conditions for future engineering use in summary unless the original request requires resolving them.")
    knowledge_claims: list[KnowledgeClaim] = Field(default_factory=list, max_length=64,
        description="使用知识库时围绕原任务逐项提交关键结论、读取结果正文提供的 source_call_id（如 source_1）、连续原文 quote 和限制。同一片段的一项事实用一条陈述，不把整段逐句拆分或加入无关事实。不猜测调用编号。只可绑定成功读取的原文，不能绑定生成 Wiki 页。显式 Graph 检索命中关系路径时，至少一条关键结论必须填写 graph_search_call_id（复制搜索结果正文的 search_编号）及 graph_hit_index；所有路径出处须已读。未涉及知识库则为空。")
    wiki_navigation: list[WikiNavigation] = Field(default_factory=list, max_length=8,
        description="关联阅读须提交实际读取的主题页和其 wiki.links 中关联页的 source_call_id。每个已打开的主题页及关联页均须原样读取其自身 wiki.sources 中至少一条出处；其他页面的出处不能代替。出处原文不能冒充关联页。")
    wiki_navigation_not_needed_reason: str = Field(default="", max_length=500,
        description="仅在原任务不需要关联阅读时说明理由；用户明确要求关联页时不得以此省略。")


class QualityStageProgress(StageProgress):
    findings: list[Finding] = Field(max_length=64, description="逐项返回复核对象 target_id、判定、依据和所需修改。缺少独立可核对的对象时交接缺口。")


class DocumentStageProgress(StageProgress):
    document_body: Annotated[str, StringConstraints(strip_whitespace=False)] = Field(max_length=15000,
        description="本次起草的完整 Markdown 业务正文，不含交接说明或 :::ndt-document 显示边界。不能仅在summary声称已输出；原任务不要求起草或无法起草时填空字符串并说明原因。结果无来源时保留待补充，不编造数值或工程结论。")


class PreviewStageProgress(DocumentStageProgress):
    preview_sources: DocumentPreviewSources = Field(default_factory=DocumentPreviewSources)

    @model_validator(mode="after")
    def require_complete_body(self):
        if self.outcome == "complete" and not self.document_body.strip():
            raise ValueError("完成正文预览必须提供 document_body 中的实际正文")
        return self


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
    args = call.get("args") or {}
    action = args.get("action") if call["name"] == "ndt_action" else None
    return str(action.get("operation", "unknown")) if isinstance(action, dict) else call["name"]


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
        tools = [tool for tool in request.tools if getattr(tool, "name", None) in {"ndt_delivery", "report_source_review"}]
        allowed = {tool.name for tool in tools}
        response = await handler(request.override(tools=tools, tool_choice=request.tool_choice if tools else None, messages=[*request.messages,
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

    def __init__(self, store, *, config, app_config, saved=None):
        self.store, self.config, self.app_config = store, copy.deepcopy(config), app_config
        self.auto_approve_tools = next((self.config[key]["ndt_auto_approve_tools"]
            for key in ("context", "configurable") if "ndt_auto_approve_tools" in (self.config.get(key) or {})), False) is True
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self.proposal_lock = asyncio.Lock()
        self.lead_model = None
        self.review_operations = self.review_memory = None
        self.state_lock = threading.RLock()
        self.state = copy.deepcopy(saved or {"children": {}, "plans": {}, "allowed_tools": [], "stopped": False})
        self.state.setdefault("children", {})
        self.state.setdefault("plans", {})
        if "lead" in self.state:
            _restrict_lead_scope(self.state["lead"])
        self.approvals = []
        self.research = None
        self.bridge = None
        self.execution_trace = None
        self._trace_approval_states = {}
        self.active = False
        self.graph = None
        self.graph_config = None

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
        if not self.state.get("stopped") and await self.on_owner_loop(self.store.stop_decision) is not None:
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
                and (self.research is None or self.research.can_continue_work()))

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
        if choice not in {"once", "phase"}:
            return
        async with self.lock:
            with self.state_lock:
                info = self.state["lead"] if child is None else child.info
                if child is None:
                    _restrict_lead_scope(info)
                applied = info.setdefault("applied_stage_approvals", [])
                if approved["approval_id"] in applied:
                    return
                shown = approved["proposal"].get("budget") or {}
                ceiling = self.app_config.subagents.approvals.max_tool_calls_per_phase
                info.update(model_calls=0, stage_tool_calls=0, successful_calls=0,
                            stage_tool_limit=min(ceiling, shown.get("next_phase_tool_calls", shown.get("phase_tool_calls", ceiling))),
                            stage=info["stage"] + 1, lease_calls=1 if choice == "once" else None,
                            allowed_tools=list(info["tools"]))
                applied.append(approved["approval_id"])
                info.pop("stage_approval_id", None)
                info.pop("stage_report", None)
                info.pop("budget_handoff", None)
                info.pop("report_requested", None)
                info.pop("single_step_summary_used", None)
                info.pop("single_step_review_used", None)
                info.pop("single_step_calls", None)
                if choice == "once" and (queued := approved["proposal"]["arguments"].get("queued_calls")):
                    info["single_step_calls"] = {item["id"]: item["signature"] for item in queued}
                if child:
                    child.reset_execution_window()
                if (child and child.batch and not child.batch.task.needs_budget_decision()
                        and (child.batch.handoff_only or child.batch.closed or child.batch.report)):
                    child.batch.renew()
                saved = copy.deepcopy(self.state)
            if self.research is not None:
                saved["research"] = self.research.export_state()
            await self.store.save(config=self.config, runtime=saved,
                                  state="waiting_approval" if self.pending() else "running")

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
                            "model_calls": 0, "stage": 1, "status": "new", "tool_calls": 0, "stage_tool_calls": 0, "successful_calls": 0}
                self.state["children"][phase_id] = existing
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

    async def loop_checkpoint(self, warning=None):
        return await ApprovalMiddleware(self).loop_checkpoint(warning)


class ChildExecution:
    """Adapter passed to Harness; it contains no parent/sibling conversation."""

    def __init__(self, runtime, info, *, operations=None):
        self.runtime, self.info, self.operations = runtime, info, operations
        self.batch = None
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

    async def loop_checkpoint(self, warning=None):
        return await ApprovalMiddleware(self.runtime, child=self).loop_checkpoint(warning)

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
        with self.runtime.state_lock:
            self.info["status"], self.info["resume_mode"] = "waiting_approval", "continue"
            self.info["resume_reason"] = reason
            if self.batch is not None:
                self.info["batch"] = self.batch.export_state()
        row = await ApprovalMiddleware(self.runtime, child=self)._stage_proposal(reason, trigger="execution_limit")
        with self.runtime.state_lock:
            self.info["resume_approval_id"] = row["approval_id"]
        await self.runtime.persist()

    async def saved(self, graph, config):
        self.graph = graph
        snapshot = await graph.aget_state(config)
        waiting = any(task.interrupts for task in snapshot.tasks)
        with self.runtime.state_lock:
            self.info["status"] = "waiting_approval" if waiting else "completed"
            if self.batch is not None:
                self.info["batch"] = self.batch.export_state()
        await self.runtime.persist()
        return waiting

    async def binding(self, call, *, runtime=None):
        operation = operation_of(call)
        args = call.get("args") or {}
        if call["name"] == "ndt_action" and self.operations is not None:
            from app.ndt.services import NdtNotFoundError
            try:
                bound = await self.operations.approval_binding(args.get("action", {}))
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
            if call["name"] == "write_conversation_file":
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
        return {"owner": self.runtime.store.owner, "thread_id": self.runtime.store.thread_id,
                "project_id": self.runtime.store.project_id, "phase_id": self.phase_id,
                "stage": self.info["stage"],
                "operation": operation, "policy_hash": policy_digest(self.runtime.app_config),
                "assignment_sha256": digest(self.info["review_scope"]) if "review_scope" in self.info else None, **bound}


class ApprovalMiddleware(AgentMiddleware):
    """Checks every operation, without asking a model to approve every step."""

    def __init__(self, runtime, *, child=None):
        self.control, self.child = runtime, child
        self.first_step = None
        child_operations = getattr(child, "operations", None)
        self.document_preview = bool(child and child.info.get("document_preview") is True
            and getattr(child_operations, "preview_only", False) is True
            and getattr(child_operations, "expert_role", None) == "ndt-report-writer")
        self.document_kind = {"ndt-plan-engineer": "plan", "ndt-report-writer": "report"}.get(
            getattr(child_operations, "expert_role", None)) if child else None
        if child is not None and child.info.get("require_stage_report"):
            from langchain_core.tools import StructuredTool

            async def stage_progress(outcome: Literal["complete", "partial", "blocked"], summary: str, remaining: list[str],
                                     knowledge_claims: list[KnowledgeClaim] | None = None,
                                     wiki_navigation: list[WikiNavigation] | None = None,
                                     wiki_navigation_not_needed_reason: str = "", document_body: str | None = None,
                                     preview_sources: DocumentPreviewSources | None = None,
                                     findings: list[Finding] | None = None):
                """Report actual stage delivery for lead review. complete: all original-task obligations are answered, including an explicit finding that requested evidence is absent; document source limitations in summary, not as invented unfinished work. partial: necessary work remains executable with the assigned tools and available data. blocked: required external data, permission or user input is missing; hand off verified results and gaps without requesting another execution stage. Never mark unsupported claims as complete."""
                gaps = list(dict.fromkeys([*remaining, *self._acceptance_gaps()]))
                claims = [item.model_dump() if isinstance(item, KnowledgeClaim) else item for item in knowledge_claims or []]
                with runtime.state_lock:
                    observations = copy.deepcopy(child.info)
                navigation = [item.model_dump() if isinstance(item, WikiNavigation) else item for item in wiki_navigation or []]
                checked = await asyncio.to_thread(validate_claims, runtime.store.owner, claims, observations, complete=outcome == "complete",
                    wiki_navigation=navigation, wiki_navigation_not_needed_reason=wiki_navigation_not_needed_reason)
                if checked["status"] == "rejected":
                    with runtime.state_lock:
                        child.info["knowledge_claim_failures"] = child.info.get("knowledge_claim_failures", 0) + 1
                        exhausted = child.info["knowledge_claim_failures"] >= 3
                        if exhausted:
                            child.info["stage_report"] = {"outcome": "blocked", "summary": summary[:4000],
                                "remaining": ["关键结论与原文的绑定尚未通过，已保留成功读取记录。"],
                                "knowledge_claims": [], "knowledge_binding_status": "failed"}
                    await runtime.persist()
                    return json.dumps({**checked, "retry_allowed": not exhausted,
                        "note": "修订全部指出的问题后重交，不重复检索已读资料。" if not exhausted else "已停止重复登记，交接原文与缺口。"}, ensure_ascii=False)
                report = {"outcome": "partial" if outcome == "complete" and gaps else outcome,
                          "summary": summary[:4000], "remaining": gaps[:16], "knowledge_claims": checked["claims"],
                          "knowledge_access": checked["access_checks"]}
                if self.document_kind:
                    report["document_body"] = document_body
                if self.document_preview and preview_sources is not None:
                    report["preview_sources"] = DocumentPreviewSources.model_validate(preview_sources).model_dump()
                if findings is not None:
                    report["findings"] = [f.model_dump() if isinstance(f, Finding) else f for f in findings]
                with runtime.state_lock:
                    child.info["stage_report"] = report
                await runtime.persist()
                return json.dumps({"status": "recorded", **report}, ensure_ascii=False)

            def validation_feedback(error):
                issues = [{"field": ".".join(map(str, item["loc"])), "message": item["msg"][:250],
                    **({"provided_items": len(item["input"])} if isinstance(item.get("input"), list) else {})}
                    for item in error.errors(include_url=False)[:8]]
                return json.dumps({"status": "rejected", "reason": "invalid_stage_report", "issues": issues,
                    "max_knowledge_claims": 64, "note": "按原任务保留最少充分结论，合并同一片段不必要的逐句拆分；超过上限的必答内容须分批，不静默丢弃。只修订指出的问题，不重贴整份错误清单。"}, ensure_ascii=False)

            self.tools = [StructuredTool.from_function(coroutine=stage_progress,
                args_schema=PreviewStageProgress if self.document_preview else DocumentStageProgress if self.document_kind
                else QualityStageProgress if child.info.get("expert_role") == "ndt-quality-reviewer" else StageProgress,
                handle_validation_error=validation_feedback)]

    def phase_info(self):
        if self.child is not None:
            return self.child.info
        info = self.control.state.setdefault("lead", {
            "phase_id": "lead", "stage": 1, "model_calls": 0, "stage_tool_calls": 0,
            "tools": ["ndt_action", "research_review", "ask_clarification", "read_knowledge_handoff"]})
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
        if self.child and self.child.info.get("stage_report"):
            report = self.child.info["stage_report"]
            answer = report["summary"]
            if self.document_kind and report.get("document_body"):
                body = report["document_body"]
                answer = f':::ndt-document{{kind="{self.document_kind}"}}\n' + body + ("" if body.endswith("\n") else "\n") + ":::\n\n" + answer
            return {"messages": [AIMessage(content=answer)], "jump_to": "end"}
        if blocked_web := self._blocked_web_handoff():
            return {"messages": [AIMessage(content=blocked_web.task.blocked_diagnostic())], "jump_to": "end"}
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
                from app.ndt.agent import _public_standards_replies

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
        return "stage_progress" if self.child else "ndt_delivery"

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
        if not {"ndt_action", "stage_progress"} <= tool_names:
            return AIMessage(content="本次绑定的发布操作暂不可用。", additional_kwargs={"stage_blocked": True})
        issued = any(isinstance(msg, AIMessage) and any(call["id"] == call_id for call in msg.tool_calls)
                     for msg in request.messages)
        if not issued:
            return AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": call_id, "args": {"action": {
                "operation": "result_publish", "analysis_id": source.analysis_id, "target_project_id": self.control.store.project_id,
                "idempotency_key": source.idempotency_key,
            }}}])
        # Only the audited action recorded by the tool can satisfy this plan node.
        actions = self.child.trace.snapshot() if self.child.trace is not None else self.child.info.get("trace", [])
        published = any(action.get("operation") == "result_publish" and action.get("state") == "succeeded"
                        and (refs := action.get("output_refs") or {}).get("published_result_id")
                        and (refs.get("analysis_id"), refs.get("result_id"), refs.get("output_sha256"))
                        == (source.analysis_id, source.result_id, source.output_sha256)
                        for action in actions)
        summary = "已将本轮绑定的 IAE 分析结果发布到当前项目。" if published else "尚未取得绑定结果的发布成功回执。"
        return AIMessage(content="", tool_calls=[{"name": "stage_progress", "id": f"report-publish-stage-{self.child.phase_id}",
            "args": {"outcome": "complete" if published else "blocked", "summary": summary,
                     "remaining": [] if published else ["确认绑定的分析结果是否已发布。"]}}])

    async def awrap_model_call(self, request, handler):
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
        if handoff := self._single_step_handoff():
            # Web evidence may need its structured review before the final handoff.
            with self.control.state_lock:
                marker = "single_step_review_used" if handoff in {"research_progress", "research_review"} else "single_step_summary_used"
                self.phase_info()[marker] = True
            final_tools = [tool for tool in request.tools if getattr(tool, "name", None) == handoff]
            request = request.override(tools=final_tools, tool_choice=handoff if final_tools else None)
        elif self.child and self.child.info.get("report_requested") and not self.child.info.get("stage_report"):
            report_tool = next(tool for tool in request.tools if getattr(tool, "name", None) == "stage_progress")
            request = request.override(tools=[report_tool], tool_choice={"type": "function", "function": {"name": "stage_progress"}})
        with self.control.state_lock:
            self.phase_info()["model_calls"] += 1
        # Reserve before calling the provider, so a process loss cannot reset
        # the spent phase allowance.
        await self.control.persist()
        try:
            return await handler(request)
        finally:
            await self.control.persist()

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
        if row is None:
            row = (await self._stage_proposal(reason, tool_call_ids=tool_call_ids, queued_calls=queued_calls)
                   if tool_call_ids else await self._stage_proposal(reason))
        with self.control.state_lock:
            self.phase_info()["stage_approval_id"] = row["approval_id"]
        await self.control.persist()
        choice, approved = await self.control.resolve(row, return_row=True)
        if choice != "stop":
            await self.control.on_owner_loop(self.control.apply_stage, approved, choice, self.child)
        return choice

    async def loop_checkpoint(self, warning=None):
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
        if row_id is None:
            row = await self._stage_proposal("no_result", trigger="loop_detection")
            with self.control.state_lock:
                info["loop_approval_id"] = row["approval_id"]
            await self.control.persist()
        else:
            row = await self.control.on_owner_loop(self.control.store.get, row_id)
            with self.control.state_lock:
                info["loop_approval_id"] = row_id
        choice, approved = await self.control.resolve(row, return_row=True)
        if choice != "stop":
            await self.control.on_owner_loop(self.control.apply_stage, approved, choice, self.child)
        with self.control.state_lock:
            info.pop("loop_approval_id", None)
        await self.control.persist()
        return choice

    async def _stage_proposal(self, reason, *, trigger=None, tool_call_ids=(), queued_calls=()):
        info = self.phase_info()
        stage = info["stage"]
        binding = {"owner": self.control.store.owner, "thread_id": self.control.store.thread_id,
                   "project_id": self.control.store.project_id, "phase_id": info["phase_id"], "stage": stage,
                   "operation": "stage_continue", "tools": info["tools"], "display": ["本对话", "项目 " + self.control.store.project_id if self.control.store.project_id else "独立对话"]}
        binding["policy_hash"] = policy_digest(self.control.app_config)
        if self.child is not None:
            binding["assignment_sha256"] = digest(info["review_scope"]) if "review_scope" in info else None
            if assignment := (info.get("review_scope") or {}).get("task"):
                binding["display"].append(assignment[:300])
        summary = (self.child.batch.report or {}).get("summary", "") if self.child and self.child.batch else ""
        report = info.get("stage_report") or {}
        summary = summary or report.get("summary") or info.get("assignment", "原任务的协调与交付")
        gaps = list(dict.fromkeys([*report.get("remaining", []), *self._acceptance_gaps()]))
        if gaps:
            summary += "\n未完成：" + "；".join(gaps)
        budget = self.control.research.snapshot() if self.control.research is not None else {}
        budget.update(self._phase_budget())
        return await self.control.request(info["phase_id"], reason=reason, operation="stage_continue",
            arguments={"stage": stage, "reason": reason, **({"trigger": trigger} if trigger else {}),
                       **({"tool_call_ids": list(tool_call_ids)} if tool_call_ids else {}),
                       **({"queued_calls": queued_calls} if queued_calls else {})}, binding=binding, summary=summary,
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
        self.control.check_identity()
        call = request.tool_call
        if self.child is None and call["name"] in _WORKER_ONLY_TOOLS:
            return ToolMessage(content=json.dumps({"state": "failed", "error_code": "permission_denied",
                "reason": "lead_orchestration_only", "effect_status": "not_started",
                "message": "主智能体只负责编排；网页搜索、读取和进度登记须委派给子智能体执行。"}, ensure_ascii=False),
                tool_call_id=call["id"], name=call["name"], status="error")
        operation = operation_of(call)
        if self.child and self.child.info.get("returned_to_lead"):
            call_id = digest([self.control.store.run_id, self.child.phase_id, call["id"]])
            return await self._cancelled_tool_result(call, call_id, self.child.phase_id)
        if self.child is None:
            await self.control.check_stopped()
        while not self.control.state.get("stopped") and self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
        if self.control.state.get("stopped"):
            return ToolMessage(content="用户已停止本次任务，未执行该操作。", tool_call_id=call["id"], name=call["name"], status="error")
        phase_id = self.child.phase_id if self.child else "lead"
        call_id = digest([self.control.store.run_id, phase_id, call["id"]])
        argument_hash = digest(call.get("args") or {})
        receipt = await self.control.on_owner_loop(self.control.store.receipt, call_id)
        if receipt is not None and receipt["arguments_hash"] != argument_hash:
            raise ApprovalConflict("恢复的工具参数与原调用不一致。")
        if self.child is not None and call["name"] == "ndt_action" and self.child.operations is not None:
            from app.ndt.tools import NdtTools
            if isinstance(self.child.operations, NdtTools):
                try:
                    await self.child.operations.check_action_permissions(call["args"]["action"])
                except PermissionError:
                    with self.control.state_lock:
                        self.child.info.setdefault("permission_denials", {})[call_id] = {
                            "operation": operation, "error_code": "permission_denied", "effect_status": "not_started"}
                    await self.control.persist()
                    return ToolMessage(content=json.dumps({"state": "failed", "error_code": "permission_denied",
                        "effect_status": "not_started", "message": "本角色无权执行该操作，请交回主智能体分配给对应专家；批准不能扩大角色权限。"}, ensure_ascii=False),
                        tool_call_id=call["id"], name=call["name"], status="error")
            await self.child.operations.revalidate_evidence()
        if receipt is not None and receipt["state"] == "completed":
            message = ToolMessage.model_validate(receipt["response"])
            message = self._record_success(call_id, call, message)
            await self.control.persist()
            return message
        if self.child is not None:
            from app.ndt.kb.handoff import knowledge_search_stop
            with self.control.state_lock:
                stopped_search = knowledge_search_stop(self.child.info, call)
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
            call["name"] == "ndt_action" and operation in READ_ONLY_OPERATIONS | _CONTROL_OPERATIONS)
        if self.child is not None and call["name"] in self.child.info.get("read_tools", []):
            read_only = True
        mcp_sourced = is_mcp_tool(getattr(request, "tool", None))
        if mcp_sourced:
            read_only = False
        resuming_dispatch = (self.child is None and call["name"] == "ndt_action" and operation in _CONTROL_OPERATIONS
                             and receipt is not None and receipt["state"] == "waiting")
        if operation not in _CONTROL_TOOLS:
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
        preflight_error = None
        if self.child is not None and not read_only:
            binding = await self.child.binding(call, runtime=request.runtime)
            if (receipt is None and not mcp_sourced and not binding.get("resource_unavailable")
                    and call["name"] == "ndt_action" and operation in {"draft_create", "draft_update"}):
                from app.ndt.tools import NdtTools
                if isinstance(self.child.operations, NdtTools):
                    # Respect the expert's tool schema before early domain reads.
                    request.tool.args_schema.model_validate(call["args"])
                    preflight_error = await self.child.operations.preflight_draft(call["args"]["action"])
            if preflight_error is None and (message := await self._authorize_child_write(call, request, phase_id=phase_id, call_id=call_id,
                    argument_hash=argument_hash, operation=operation, receipt=receipt, binding=binding)):
                return message
        if self.control.state.get("stopped"):
            return ToolMessage(content="用户已停止执行。", tool_call_id=call["id"], name=call["name"], status="error")
        if self.child and self.child.info.get("returned_to_lead"):
            return await self._cancelled_tool_result(call, call_id, phase_id)
        if operation not in _CONTROL_TOOLS and not resuming_dispatch:
            if not self._reserve_tool_slot():
                if message := await self._tool_stage_request(request, "phase_budget"):
                    return message
                return await self.awrap_tool_call(request, handler)
            await self.control.persist()
        await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
            tool_name=call["name"], arguments_hash=argument_hash, state="started")
        token = current_tool_execution_id.set(call_id)
        runtime_token = current_approval_runtime.set(self.control)
        file_token = None
        if self.child is not None and not read_only and binding.get("file_guard"):
            guard = binding["file_guard"]
            file_token = approved_file_versions.set({(guard["sandbox_id"], guard["path"]): binding["resource_version"]})
        try:
            if preflight_error is not None:
                rejected = await self.child.operations.execute(call["args"]["action"], runtime=request.runtime, preflight_error=preflight_error)
                result = ToolMessage(content=json.dumps(rejected, ensure_ascii=False), tool_call_id=call["id"], name=call["name"])
            else:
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
            if file_token is not None:
                approved_file_versions.reset(file_token)
            current_tool_execution_id.reset(token)
            current_approval_runtime.reset(runtime_token)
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
            result = self._record_success(call_id, call, result)
        await self.control.persist()
        # A replayed interrupt can return an earlier wake-up. A newly discovered
        # sibling approval must pause this tool again, not commit its waiting result.
        while self.child is None and not self.control.state.get("stopped") and self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
        return result

    async def _authorize_child_write(self, call, request, *, phase_id, call_id, argument_hash, operation, receipt, binding):
        """Resolve exact write grants or return a saved/blocked outcome."""
        recovered = None
        if receipt and receipt["state"] in {"started", "unknown"} and self.child.operations is not None and call["name"] == "ndt_action":
            recovered = await self.child.operations.reconcile_approval_call(call["args"]["action"], call_id, runtime=request.runtime)
        if recovered is not None:
            message = ToolMessage(content=json.dumps(recovered, ensure_ascii=False), tool_call_id=call["id"], name=call["name"])
            await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
                tool_name=call["name"], arguments_hash=argument_hash, state="completed", response=message.model_dump(mode="json"))
            message = self._record_success(call_id, call, message)
            await self.control.persist()
            return message
        uncertain = bool(receipt and receipt["state"] in {"started", "unknown"})
        granted = None if uncertain else next((row for row in reversed(self.control.approvals)
            if row["state"] == "decided" and row["phase_id"] == phase_id and row.get("grant") and approved_for_presentation(row)
            and row["proposal"]["operation"] == operation
            and row["grant"]["binding"] == binding
            and (row["grant"]["kind"] == "phase" or (row["grant"]["arguments_hash"] == argument_hash
                 and row["grant"].get("invocation_id") == call_id))), None)
        if granted is None:
            args = call.get("args") or {}
            action = args.get("action", {})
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

    def _reserve_tool_slot(self):
        """Reserve before awaiting: parallel calls share the stage allowance."""
        info = self.phase_info()
        with self.control.state_lock:
            if info.get("lease_calls") == 0 or info["stage_tool_calls"] >= self._tool_limit():
                return False
            info["tool_calls"] = info.get("tool_calls", 0) + 1
            info["stage_tool_calls"] += 1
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
            if isinstance(observed, dict) and call["name"] == "ndt_action":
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

    def _record_success(self, call_id, call, result):
        if self.child is not None and call["name"] == "ndt_action":
            authorization = self.child.info.get("write_authorizations", {}).get(call_id)
            if authorization:
                try:
                    body = json.loads(result.content)
                except (ValueError, TypeError):
                    body = None
                if isinstance(body, dict):
                    body["execution_authorization"] = authorization
                    result = result.model_copy(update={"content": json.dumps(body, ensure_ascii=False)})
        if (self.child is None or operation_of(call) in _CONTROL_TOOLS
                or call["name"] == "read_tool_output" or not tool_result_succeeded(result)):
            return result
        with self.control.state_lock:
            applied = self.child.info.setdefault("successful_call_ids", [])
            identifiers = record_knowledge_result(self.child.info, call, result)
            if call_id in applied:
                return annotate_knowledge_result(result, identifiers)
            applied.append(call_id)
            self.child.info["successful_calls"] += 1
            names = self.child.info.setdefault("successful_tools", [])
            if call["name"] not in names:
                names.append(call["name"])
        return annotate_knowledge_result(result, identifiers)

    async def _unknown_effect(self, call, call_id, operation):
        row = await self.control.request(self.child.phase_id, reason="unknown_result", operation=operation,
            arguments=call.get("args") or {}, binding=await self.child.binding(call),
            invocation_id=call_id, summary="工具报告异常，执行结果需要核验；不会自动重试。")
        return await self.control.resolve(row)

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
        if self._blocked_web_handoff():
            return None
        if batch is not None and batch.report and batch.task.needs_budget_decision():
            return None  # Return the research receipt for the lead's decision before requesting another stage.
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
        if batch is not None and (batch.report or batch.handoff_only):
            if not batch.renew():
                return {"messages": [AIMessage(content="请求执行额度已达上限，已保留现有资料及未完成的问题。") ]}
        instruction = "只继续原任务尚未完成的部分；换用可补齐缺口的策略，不重复无进展操作。"
        return {"messages": [HumanMessage(content=instruction, name="stage_authorization")], "jump_to": "model"}
