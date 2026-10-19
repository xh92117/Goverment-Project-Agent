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
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import interrupt
from pydantic import BaseModel, ConfigDict, Field

from app.ndt.approval_store import ApprovalConflict
from app.ndt.json_utils import canonical_json_hash as digest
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
_READ_TOOLS = {"web_search", "web_fetch", "read_conversation_file", "read_file", "ls", "glob", "grep", "tool_search", "memory_search", "memory_get"}
_CONTROL_TOOLS = {"research_progress", "research_review", "stage_progress", "ask_clarification"}
_CONTROL_OPERATIONS = {"delegate", "delegate_temporary", "plan"}
_PHASE_WRITES = {"draft_create", "draft_update", "submit", "analysis_cancel", "analysis_retry", "wait_parameters", "resume"}
_LABELS = {"web_search": "搜索公开资料", "web_fetch": "读取网页", "submit": "提交数据分析",
           "draft_create": "保存草稿", "draft_update": "修改草稿", "result_publish": "发布分析结果",
           "analysis_delete": "删除分析任务", "analysis_cancel": "停止分析", "analysis_retry": "重新提交分析",
           "write_conversation_file": "写入会话文件", "write_file": "写入文件", "str_replace": "修改文件",
           "bash": "执行沙箱命令", "stage_continue": "继续当前阶段"}
_REASONS = {"major_operation": "下一步会提交分析或修改保存的数据，需要你确认。",
            "no_result": "当前阶段尚未取得有效结果，请选择下一步。",
            "phase_budget": "本阶段的执行额度已用完，继续前需要你确认。",
            "graph_checkpoint": "当前执行需要保存进度并进入下一阶段。",
            "scope_expansion": "下一步涉及本阶段之外的工具范围，需要你确认。",
            "unknown_result": "上次操作的执行结果尚未确认，不能直接重复执行。",
            "resource_changed": "原操作所需的资源已不可用，请调整方案或停止交付。"}
_REASONS["resource_version_changed"] = "文件版本已变化，原操作未执行，请重新确认当前版本。"
_REASONS["phase_time"] = "本阶段执行时间已到，已保存进度，请选择下一步。"


class StageProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    outcome: Literal["complete", "partial", "blocked"]
    summary: str = Field(min_length=1, max_length=4000)
    remaining: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(max_length=16)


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
    return {key: row[key] for key in ("approval_id", "phase_id", "revision", "state")} | {
        "reason": proposal["reason"], "summary": proposal["summary"], "operation": proposal["operation_label"],
        "resources": proposal["resources"], "preview": proposal.get("preview", ""),
        "tools": proposal["binding"].get("tools", [proposal["operation_label"]]),
        "options": proposal["options"], "budget": proposal.get("budget"),
        "decision": None if row["decision"] is None else {"option_id": row["decision"]["option_id"]}}


class DeliveryOnlyMiddleware(AgentMiddleware):
    """Resume a failed final model node without permitting another tool effect."""

    async def awrap_model_call(self, request, handler):
        response = await handler(request.override(tools=[], tool_choice=None, messages=[*request.messages,
            HumanMessage(content="本次只接续最终回复。使用已完成委派及已保存成果，说明已核实内容与缺口；不得重新执行工具、创建成果或将候选成果称为已审核。", name="delivery_recovery")]))
        if any(getattr(message, "tool_calls", None) for message in response.result):
            raise ApprovalConflict("最终回复恢复不能发起新的工具调用。")
        return response

    async def awrap_tool_call(self, request, handler):
        raise ApprovalConflict("最终回复恢复不能执行工具。")


class ApprovalRuntime:
    """One logical run's controller; SQL always runs on its owning Gateway loop."""

    def __init__(self, store, *, config, app_config, saved=None):
        self.store, self.config, self.app_config = store, copy.deepcopy(config), app_config
        self.loop = asyncio.get_running_loop()
        self.lock = asyncio.Lock()
        self.state_lock = threading.RLock()
        self.state = copy.deepcopy(saved or {"children": {}, "plans": {}, "allowed_tools": [], "stopped": False})
        self.state.setdefault("children", {})
        self.state.setdefault("plans", {})
        self.approvals = []
        self.research = None
        self.bridge = None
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
        self.approvals = await self.store.list()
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
            children = list(self.state["children"].values())
            if (not self.state.get("stopped") and not self.pending() and children
                    and not (self.research is not None and self.research.pending_reviews())
                    and all(child.get("status") == "completed" and child.get("response")
                            and not child.get("cleanup_incomplete") for child in children)):
                try:
                    saved = await self.graph.aget_state(self.graph_config)
                    if (saved.next == ("model",) and any(task.error for task in saved.tasks)
                            and not any(task.interrupts for task in saved.tasks)
                            and await self.store.delivery_calls_settled(self.state["plans"].values())):
                        self.state["delivery_checkpoint"] = saved.config["configurable"]["checkpoint_id"]
                        self.state["delivery_policy"] = policy_digest(self.app_config)
                except Exception:
                    # Missing evidence disables recovery; never mask the original failure.
                    self.state.pop("delivery_checkpoint", None)
        await self.on_owner_loop(self._persist, status)

    async def refresh(self):
        self.approvals = await self.store.list()

    async def notify(self):
        if self.bridge is not None:
            await self.bridge.publish(self.store.run_id, "approval", {
                "run_id": self.store.run_id, "status": "waiting_approval" if self.pending() else "running",
                "approvals": [public_approval(row) for row in self.approvals]})

    async def request(self, phase_id, *, reason, operation, arguments, binding, summary="", preview="", budget=None, invocation_id=""):
        return await self.on_owner_loop(self._request, phase_id, reason=reason, operation=operation,
            arguments=arguments, binding=binding, summary=summary, preview=preview, budget=budget, invocation_id=invocation_id)

    async def _request(self, phase_id, **kwargs):
        async with self.lock:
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
            if operation == "stage_continue" and self.research is not None:
                budget = self.research.snapshot()
                exhausted = (budget["model_calls"] >= budget["max_model_calls"] - 2 or budget["seconds_remaining"] <= 0
                    or (budget["max_reported_tokens"] is not None and budget["reported_tokens"] >= budget["max_reported_tokens"]))
            if reason not in {"unknown_result", "resource_changed"} and not exhausted:
                options.append({"id": "once", "label": "仅允许下一步", "description": "只执行本次列明的操作。"})
                if operation in _PHASE_WRITES or operation == "stage_continue":
                    options.append({"id": "phase", "label": "允许本阶段继续", "description": "仅在列明的工具、资源和额度内执行。"})
            options.extend([{"id": "adjust", "label": "调整策略或范围", "description": "重新提出方案，确认后再执行。"},
                            {"id": "stop", "label": "停止并交付已有结果", "description": "结束本次任务，保留已完成内容和缺口。"}])
            proposal = {"reason_code": reason, "reason": _REASONS[reason], "operation": operation,
                "operation_label": _LABELS.get(operation, "调用外部工具"), "arguments_hash": argument_hash,
                "binding": kwargs["binding"], "invocation_id": kwargs["invocation_id"], "resources": kwargs["binding"].get("display", []),
                "arguments": copy.deepcopy(kwargs["arguments"]),
                "summary": kwargs["summary"][:2000], "preview": kwargs["preview"],
                "budget": kwargs["budget"], "options": options}
            row = await self.store.create(phase_id, proposal)
            self.approvals.append(row)
            with self.state_lock:
                if phase_id in self.state["children"]:
                    self.state["children"][phase_id]["status"] = "waiting_approval"
        await self._persist()
        await self.notify()
        return row

    async def wait(self, row):
        """The resume value is only a wake-up; the DB decision is authoritative."""
        await self.persist()
        if row["state"] == "pending":
            interrupt({"approval_id": row["approval_id"]})
        current = await self.on_owner_loop(self.store.get, row["approval_id"])
        while current["state"] != "decided":
            interrupt({"approval_id": row["approval_id"]})
            current = await self.on_owner_loop(self.store.get, row["approval_id"])
        return current["decision"]["option_id"], current

    async def resolve(self, row, *, return_row=False):
        choice, current = await self.wait(row)
        if choice == "stop":
            with self.state_lock:
                self.state["stopped"] = True
            await self.persist()
            return ("stop", current) if return_row else "stop"
        if choice == "adjust":
            instruction = current["decision"]["instruction"]
            info = self.state["lead"] if current["phase_id"] == "lead" else self.state["children"][current["phase_id"]]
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
        async with self.lock:
            with self.state_lock:
                info = self.state["lead"] if child is None else child.info
                applied = info.setdefault("applied_stage_approvals", [])
                if approved["approval_id"] in applied:
                    return
                info.update(model_calls=0, stage_tool_calls=0, successful_calls=0,
                            stage=info["stage"] + 1, lease_calls=1 if choice == "once" else None,
                            allowed_tools=list(info["tools"]))
                applied.append(approved["approval_id"])
                info.pop("stage_approval_id", None)
                info.pop("stage_report", None)
                info.pop("report_requested", None)
                if child:
                    child.reset_execution_window()
                if child and child.batch and (child.batch.handoff_only or child.batch.closed or child.batch.report):
                    child.batch.renew()
                saved = copy.deepcopy(self.state)
            if self.research is not None:
                saved["research"] = self.research.export_state()
            await self.store.save(config=self.config, runtime=saved,
                                  state="waiting_approval" if self.pending() else "running")

    async def child(self, *, key, assignment, tools, operations=None, read_tools=()):
        self.check_identity()
        with self.state_lock:
            existing = next((info for info in self.state["children"].values() if info.get("key") == key), None)
            if existing is None:
                phase_id = uuid4().hex
                existing = {"phase_id": phase_id, "key": key, "assignment": assignment, "tools": list(tools),
                            "model_calls": 0, "stage": 1, "status": "new", "tool_calls": 0, "stage_tool_calls": 0, "successful_calls": 0}
                self.state["children"][phase_id] = existing
                # The initial selected catalogue is the automatic read scope.
                # Later catalogue changes are still checked against this lease.
                existing["allowed_tools"] = list(tools)
            elif existing["assignment"] != assignment:
                raise ApprovalConflict("原子任务的目标或工具范围已变化。")
            else:
                existing["tools"] = list(tools)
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
                "operation": operation, "policy_hash": policy_digest(self.runtime.app_config), **bound}


class ApprovalMiddleware(AgentMiddleware):
    """Checks every operation, without asking a model to approve every step."""

    def __init__(self, runtime, *, child=None):
        self.control, self.child = runtime, child
        self.first_step = None
        if child is not None and child.info.get("require_stage_report"):
            from langchain_core.tools import StructuredTool

            async def stage_progress(outcome: Literal["complete", "partial", "blocked"], summary: str, remaining: list[str]):
                """Report actual stage delivery. complete requires no remaining original-task obligations; declarations still require lead review."""
                gaps = list(dict.fromkeys([*remaining, *self._acceptance_gaps()]))
                report = {"outcome": "partial" if outcome == "complete" and gaps else outcome,
                          "summary": summary[:4000], "remaining": gaps[:16]}
                with runtime.state_lock:
                    child.info["stage_report"] = report
                await runtime.persist()
                return json.dumps({"status": "recorded", **report}, ensure_ascii=False)

            self.tools = [StructuredTool.from_function(coroutine=stage_progress, args_schema=StageProgress)]

    def phase_info(self):
        return self.child.info if self.child else self.control.state.setdefault("lead", {
            "phase_id": "lead", "stage": 1, "model_calls": 0, "stage_tool_calls": 0,
            "tools": ["ndt_action", "research_review", "ask_clarification", "memory_search", "memory_get"]})

    def _acceptance_gaps(self):
        if self.child is None:
            return []
        child = self.child
        missing = set(child.info.get("acceptance", {}).get("required_tools", [])) - set(child.info.get("successful_tools", []))
        actions = child.trace.snapshot() if child.trace is not None else child.info.get("trace", [])
        missing_ops = set(child.info.get("acceptance", {}).get("required_operations", [])) - {
            action["operation"] for action in actions if action["state"] == "succeeded"}
        return [*("工具未成功：" + name for name in sorted(missing)), *("操作未成功：" + name for name in sorted(missing_ops))]

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        self.control.check_identity()
        if self.control.state.get("stopped"):
            return {"messages": [AIMessage(content=self._partial_answer(),
                    additional_kwargs={"research_delivery_gated": True, "approval_stopped": True})], "jump_to": "end"}
        if self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
        if self.child and self.child.info.get("stage_report"):
            return {"messages": [AIMessage(content=self.child.info["stage_report"]["summary"])], "jump_to": "end"}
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
            reason = "phase_time" if self.child and self.child.deadline is not None and time.monotonic() >= self.child.deadline else "phase_budget" if info["model_calls"] >= limit or info.get("lease_calls") == 0 else (
                "graph_checkpoint" if step >= config.get("recursion_limit", 512) - 16 else None)
            if reason or self._pending_stage_approval() is not None:
                choice = await self._stage_request(reason)
                if choice == "stop":
                    return {"messages": [AIMessage(content=self._partial_answer(),
                            additional_kwargs={"research_delivery_gated": True, "approval_stopped": True})], "jump_to": "end"}
                if info.get("instruction"):
                    return {"messages": [HumanMessage(content="按用户确认的新阶段方案执行：" + info["instruction"], name="stage_authorization")]}
        return None

    async def awrap_model_call(self, request, handler):
        if self.child and self.child.info.get("report_requested") and not self.child.info.get("stage_report"):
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

    def _partial_answer(self):
        evidence = self.control.research.delivery_evidence() if self.control.research is not None else []
        supported = [item for task in evidence for item in task.get("supported", [])]
        lines = ["已按你的选择停止执行。"]
        for item in supported:
            if isinstance(item, dict) and item.get("statement"):
                lines.append(str(item["statement"]))
                if item.get("url"):
                    lines.append("来源：" + str(item["url"]))
        if not supported:
            lines.append("已保留本次取得的资料与执行记录；尚未核验的内容不能作为确定结论。")
        for child in self.control.state["children"].values():
            response = child.get("response") or {}
            if response.get("answer") and "research" not in response:
                lines.append(response["answer"])
            for action in child.get("trace", []):
                refs = action.get("output_refs", {})
                if action["state"] == "succeeded" and refs.get("deliverable_id"):
                    lines.append("已保存的成果可在项目成果区查看：" + str(refs["deliverable_id"]))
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

    async def _stage_request(self, reason, *, tool_call_ids=()):
        # Resume the durable proposal even when a restarted execution window
        # no longer reproduces the original time/budget boundary.
        row = self._pending_stage_approval()
        if row is None:
            row = await self._stage_proposal(reason, **({"tool_call_ids": tool_call_ids} if tool_call_ids else {}))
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

    async def _stage_proposal(self, reason, *, trigger=None, tool_call_ids=()):
        info = self.phase_info()
        stage = info["stage"]
        binding = {"owner": self.control.store.owner, "thread_id": self.control.store.thread_id,
                   "project_id": self.control.store.project_id, "phase_id": info["phase_id"], "stage": stage,
                   "operation": "stage_continue", "tools": info["tools"], "display": ["本对话", "项目 " + self.control.store.project_id if self.control.store.project_id else "独立对话"]}
        binding["policy_hash"] = policy_digest(self.control.app_config)
        summary = (self.child.batch.report or {}).get("summary", "") if self.child and self.child.batch else ""
        report = info.get("stage_report") or {}
        summary = summary or report.get("summary") or info.get("assignment", "原任务的协调与交付")
        gaps = list(dict.fromkeys([*report.get("remaining", []), *self._acceptance_gaps()]))
        if gaps:
            summary += "\n未完成：" + "；".join(gaps)
        budget = self.control.research.snapshot() if self.control.research is not None else {}
        budget["phase_model_calls"] = self.control.app_config.subagents.approvals.max_model_calls_per_phase
        budget["phase_tool_calls"] = self.control.app_config.subagents.approvals.max_tool_calls_per_phase
        return await self.control.request(info["phase_id"], reason=reason, operation="stage_continue",
            arguments={"stage": stage, "reason": reason, **({"trigger": trigger} if trigger else {}),
                       **({"tool_call_ids": list(tool_call_ids)} if tool_call_ids else {})}, binding=binding, summary=summary,
            budget=budget)

    async def _cancelled_tool_result(self, call, call_id, phase_id):
        receipt = await self.control.on_owner_loop(self.control.store.receipt, call_id)
        uncertain = receipt is not None and receipt["state"] in {"started", "unknown", "waiting"}
        message = ToolMessage(content=json.dumps({"status": "blocked", "effect_status": "not_started",
            "error": "原操作未执行。请按用户确认的新阶段方案重新规划。",
            "instruction": self.phase_info().get("instruction", "")}, ensure_ascii=False),
            tool_call_id=call["id"], name=call["name"], status="error")
        if uncertain:
            return message.model_copy(update={"content": json.dumps({"status": "blocked", "effect_status": "unknown",
                "error": "未继续原操作。此前已开始的调用结果仍需核验。",
                "instruction": self.phase_info().get("instruction", "")}, ensure_ascii=False)})
        await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
            tool_name=call["name"], arguments_hash=digest(call.get("args") or {}), state="completed",
            response=message.model_dump(mode="json"))
        return message

    async def _tool_stage_request(self, request, reason):
        phase_id = self.child.phase_id if self.child else "lead"
        call = request.tool_call
        call_id = digest([self.control.store.run_id, phase_id, call["id"]])
        # Cancel the queued calls from this model response together, while
        # completed receipts and already-started calls retain their outcomes.
        messages = (getattr(request, "state", None) or {}).get("messages", [])
        queued = next((message.tool_calls for message in reversed(messages)
                       if isinstance(message, AIMessage) and any(item["id"] == call["id"] for item in message.tool_calls)), [call])
        queued_ids = [digest([self.control.store.run_id, phase_id, item["id"]]) for item in queued]
        choice = await self._stage_request(reason, tool_call_ids=queued_ids)
        if choice == "stop":
            return ToolMessage(content="用户已停止执行。", tool_call_id=call["id"], name=call["name"], status="error")
        if call_id in self.phase_info().get("cancelled_tool_calls", []):
            return await self._cancelled_tool_result(call, call_id, phase_id)
        return None

    async def awrap_tool_call(self, request, handler):
        self.control.check_identity()
        call = request.tool_call
        operation = operation_of(call)
        if self.control.state.get("stopped"):
            return ToolMessage(content="用户已停止本次任务，未执行该操作。", tool_call_id=call["id"], name=call["name"])
        if self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
        phase_id = self.child.phase_id if self.child else "lead"
        call_id = digest([self.control.store.run_id, phase_id, call["id"]])
        argument_hash = digest(call.get("args") or {})
        receipt = await self.control.on_owner_loop(self.control.store.receipt, call_id)
        if receipt is not None and receipt["arguments_hash"] != argument_hash:
            raise ApprovalConflict("恢复的工具参数与原调用不一致。")
        if self.child is not None and call["name"] == "ndt_action" and self.child.operations is not None:
            await self.child.operations.revalidate_evidence()
        if receipt is not None and receipt["state"] == "completed":
            message = ToolMessage.model_validate(receipt["response"])
            self._record_success(call_id, call, message)
            await self.control.persist()
            return message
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
        if operation not in _CONTROL_TOOLS:
            if self.child and self.child.deadline is not None and time.monotonic() >= self.child.deadline:
                if message := await self._tool_stage_request(request, "phase_time"):
                    return message
            phase_info = self.phase_info()
            if (phase_info.get("lease_calls") == 0 or phase_info["stage_tool_calls"] >=
                    self.control.app_config.subagents.approvals.max_tool_calls_per_phase):
                if message := await self._tool_stage_request(request, "phase_budget"):
                    return message
            if call["name"] != "tool_search" and call["name"] not in phase_info.get("allowed_tools", phase_info["tools"]):
                if message := await self._tool_stage_request(request, "scope_expansion"):
                    return message
        preflight_error = None
        if self.child is not None and not read_only:
            binding = await self.child.binding(call, runtime=request.runtime)
            if (receipt is None and not mcp_sourced and not binding.get("resource_unavailable")
                    and call["name"] == "ndt_action" and operation in {"draft_create", "draft_update"}):
                from app.ndt.tools import NdtTools
                if isinstance(self.child.operations, NdtTools):
                    # Respect the expert's tool schema before early domain reads.
                    request.tool.args_schema.model_validate(call["args"])
                    preflight_error = await self.child.operations.preflight_report(call["args"]["action"])
            if preflight_error is None and (message := await self._authorize_child_write(call, request, phase_id=phase_id, call_id=call_id,
                    argument_hash=argument_hash, operation=operation, receipt=receipt, binding=binding)):
                return message
        if self.control.state.get("stopped"):
            return ToolMessage(content="用户已停止执行。", tool_call_id=call["id"], name=call["name"])
        if operation not in _CONTROL_TOOLS:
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
                return ToolMessage(content="上次操作的执行结果尚未确认，未自动重试。" + self.child.info.get("instruction", ""),
                                   tool_call_id=call["id"], name=call["name"], status="error")
            raise
        finally:
            if file_token is not None:
                approved_file_versions.reset(file_token)
            current_tool_execution_id.reset(token)
            current_approval_runtime.reset(runtime_token)
        if isinstance(result, ToolMessage):
            result = normalize_tool_result(result)
            waiting, uncertain_effect, version_changed = self._classify_tool_result(call, result, read_only, mcp_sourced)
            await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
                tool_name=call["name"], arguments_hash=argument_hash, state="waiting" if waiting else "unknown" if uncertain_effect else "failed" if version_changed else "completed",
                response=None if waiting else result.model_dump(mode="json"))
            if version_changed and self.child is not None:
                row = await self.control.request(phase_id, reason="resource_version_changed", operation=operation,
                    arguments=call.get("args") or {}, binding=await self.child.binding(call, runtime=request.runtime), invocation_id=call_id)
                choice = await self.control.resolve(row)
                if choice == "stop" or self.child.info.get("adjusted_invocation") == call_id:
                    return result
                return await self.awrap_tool_call(request, handler)
            if uncertain_effect and self.child is not None:
                await self._unknown_effect(call, call_id, operation)
            self._record_success(call_id, call, result)
        await self.control.persist()
        if self.child is None and self.control.pending():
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
            self._record_success(call_id, call, message)
            await self.control.persist()
            return message
        uncertain = bool(receipt and receipt["state"] in {"started", "unknown"})
        granted = None if uncertain else next((row for row in reversed(self.control.approvals)
            if row["state"] == "decided" and row["phase_id"] == phase_id and row.get("grant")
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
                budget={"phase_tool_calls": self.control.app_config.subagents.approvals.max_tool_calls_per_phase})
            choice = await self.control.resolve(row)
            if self.child.info.get("adjusted_invocation") == call_id:
                return ToolMessage(content="原操作未执行。用户要求重新规划：" + self.child.info.get("instruction", ""),
                                   tool_call_id=call["id"], name=call["name"], status="error")
            if choice == "stop" or uncertain or binding.get("resource_unavailable"):
                return ToolMessage(content="未重复执行该操作；已保留记录，需要先核验执行结果。" if uncertain else "用户已停止执行。",
                                   tool_call_id=call["id"], name=call["name"], status="error")
        return None

    def _reserve_tool_slot(self):
        """Reserve before awaiting: parallel calls share the stage allowance."""
        info = self.phase_info()
        with self.control.state_lock:
            if info.get("lease_calls") == 0 or info["stage_tool_calls"] >= self.control.app_config.subagents.approvals.max_tool_calls_per_phase:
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
        if (self.child is None or operation_of(call) in _CONTROL_TOOLS
                or call["name"] == "read_tool_output" or not tool_result_succeeded(result)):
            return
        with self.control.state_lock:
            applied = self.child.info.setdefault("successful_call_ids", [])
            if call_id in applied:
                return
            applied.append(call_id)
            self.child.info["successful_calls"] += 1
            names = self.child.info.setdefault("successful_tools", [])
            if call["name"] not in names:
                names.append(call["name"])

    async def _unknown_effect(self, call, call_id, operation):
        row = await self.control.request(self.child.phase_id, reason="unknown_result", operation=operation,
            arguments=call.get("args") or {}, binding=await self.child.binding(call),
            invocation_id=call_id, summary="工具报告异常，执行结果需要核验；不会自动重试。")
        return await self.control.resolve(row)

    @hook_config(can_jump_to=["model"])
    async def aafter_agent(self, state, runtime):
        if self.child is None or self.control.state.get("stopped"):
            return None
        messages = state.get("messages", [])
        if any(isinstance(message, AIMessage) and any(message.additional_kwargs.get(key) for key in
               ("deerflow_error_fallback", "safety_termination", "refusal", "ndt_report_recovery_stopped")) for message in messages[-1:]):
            return None
        batch = self.child.batch
        report = self.child.info.get("stage_report")
        if self.child.info.get("require_stage_report") and report is None and not self.child.info.get("report_requested"):
            with self.control.state_lock:
                self.child.info["report_requested"] = True
            await self.control.persist()
            return {"messages": [HumanMessage(content="请调用 stage_progress，按原任务说明实际完成情况、已保存成果和剩余缺口。读取成功不能代替交付完成。", name="stage_delivery")], "jump_to": "model"}
        unfinished = batch is not None and (not batch.report or batch.report.get("outcome") not in {"complete", "ready_for_review"})
        unfinished = unfinished or (self.child.info.get("require_stage_report") and (not report or report["outcome"] != "complete"))
        unfinished = unfinished or bool(self._acceptance_gaps())
        unsuccessful = self.child.info["stage_tool_calls"] > 0 and self.child.info["successful_calls"] == 0
        if not unfinished and not unsuccessful:
            return None
        reason = "no_result" if batch is None or not batch.valid_claims else "phase_budget"
        choice = await self._stage_request(reason)
        if choice == "stop":
            return {"messages": [AIMessage(content=self._partial_answer(), additional_kwargs={"approval_stopped": True})]}
        if batch is not None and (batch.report or batch.handoff_only):
            if not batch.renew():
                return {"messages": [AIMessage(content="请求执行额度已达上限，已保留现有资料及未完成的问题。") ]}
        instruction = self.child.info.get("instruction") or "只继续原任务尚未完成的部分；换用可补齐缺口的策略，不重复无进展操作。"
        return {"messages": [HumanMessage(content=instruction, name="stage_authorization")], "jump_to": "model"}
