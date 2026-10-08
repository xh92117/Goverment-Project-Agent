"""Adaptive, server-enforced phase grants and durable human interruptions."""

import asyncio
import copy
import hashlib
import json
import threading
from contextvars import ContextVar
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import interrupt

from app.ndt.approval_store import ApprovalConflict
from app.ndt.roles import READ_ONLY_OPERATIONS
from deerflow.runtime.user_context import require_current_user

# A plan node keeps its identity across a pause, independently of sibling tasks.
plan_node_identity = ContextVar("ndt_plan_node_identity", default="")
current_tool_execution_id = ContextVar("ndt_tool_execution_id", default="")
current_approval_runtime = ContextVar("ndt_approval_runtime", default=None)
_READ_TOOLS = {"web_search", "web_fetch", "read_conversation_file", "read_file", "ls", "glob", "grep", "tool_search"}
_CONTROL_TOOLS = {"research_progress", "research_review", "ask_clarification"}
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


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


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

    async def _persist(self):
        async with self.lock:
            with self.state_lock:
                saved = copy.deepcopy(self.state)
            if self.research is not None:
                saved["research"] = self.research.export_state()
            await self.store.save(config=self.config, runtime=saved,
                                  state="waiting_approval" if self.pending() else "running")

    async def start_segment(self, bridge):
        self.bridge = bridge
        self.active = True
        if self.research is not None:
            self.research.resume_clock()

    async def prepare_input(self, graph, config, initial):
        from langgraph.types import Command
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
        await self.persist()
        async with self.lock:
            saved = copy.deepcopy(self.state)
            if self.research is not None:
                saved["research"] = self.research.export_state()
            await self.store.save(config=self.config, runtime=saved, state=status)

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
        if current["state"] != "decided":
            interrupt({"approval_id": row["approval_id"]})
        return current["decision"]["option_id"], current

    async def resolve(self, row):
        choice, current = await self.wait(row)
        if choice == "stop":
            with self.state_lock:
                self.state["stopped"] = True
            await self.persist()
            return "stop"
        if choice == "adjust":
            instruction = current["decision"]["instruction"]
            info = self.state["lead"] if current["phase_id"] == "lead" else self.state["children"][current["phase_id"]]
            budget = self.research.snapshot() if self.research is not None else {}
            budget.update(phase_model_calls=self.app_config.subagents.approvals.max_model_calls_per_phase,
                          phase_tool_calls=self.app_config.subagents.approvals.max_tool_calls_per_phase)
            replacement = await self.request(current["phase_id"], reason="scope_expansion",
                operation="stage_continue",
                arguments={"proposal": current["approval_id"], "instruction": instruction},
                binding={**current["proposal"]["binding"], "operation": "stage_continue", "tools": info["tools"]},
                summary="调整后的阶段方案：保留已有资料，按新要求重新规划尚未完成的任务。\n用户要求：" + instruction,
                preview="1. 根据新要求重新整理剩余目标：" + instruction +
                        "\n2. 在列明的工具、资源和剩余额度内进行读取与核验。" +
                        "\n3. 原操作不执行；后续提交、修改、发布或删除仍须另行授权。",
                budget=budget)
            choice, replacement = await self.wait(replacement)
            if choice in {"adjust", "stop"}:
                return await self.resolve(replacement)
            current = replacement
            with self.state_lock:
                info = self.state["lead"] if current["phase_id"] == "lead" else self.state["children"][current["phase_id"]]
                info["instruction"] = instruction
                info["adjusted_invocation"] = row["proposal"].get("invocation_id", "")
        return choice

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


class ChildExecution:
    """Adapter passed to Harness; it contains no parent/sibling conversation."""

    def __init__(self, runtime, info, *, operations=None):
        self.runtime, self.info, self.operations = runtime, info, operations
        self.batch = None
        self.graph = None
        self.restoring = info["status"] == "waiting_approval"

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
        with self.runtime.state_lock:
            self.info["status"], self.info["resume_mode"] = "waiting_approval", "continue"
            if self.batch is not None:
                self.info["batch"] = self.batch.export_state()
        await ApprovalMiddleware(self.runtime, child=self)._stage_proposal("graph_checkpoint")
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

    async def binding(self, call):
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
        return {"owner": self.runtime.store.owner, "thread_id": self.runtime.store.thread_id,
                "project_id": self.runtime.store.project_id, "phase_id": self.phase_id,
                "stage": self.info["stage"],
                "operation": operation, "policy_hash": policy_digest(self.runtime.app_config), **bound}


class ApprovalMiddleware(AgentMiddleware):
    """Checks every operation, without asking a model to approve every step."""

    def __init__(self, runtime, *, child=None):
        self.control, self.child = runtime, child
        self.first_step = None

    def phase_info(self):
        return self.child.info if self.child else self.control.state.setdefault("lead", {
            "phase_id": "lead", "stage": 1, "model_calls": 0, "stage_tool_calls": 0,
            "tools": ["ndt_action", "research_review", "ask_clarification"]})

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        self.control.check_identity()
        if self.control.state.get("stopped"):
            return {"messages": [AIMessage(content=self._partial_answer(),
                    additional_kwargs={"research_delivery_gated": True, "approval_stopped": True})], "jump_to": "end"}
        if self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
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
            reason = "phase_budget" if info["model_calls"] >= limit or info.get("lease_calls") == 0 else (
                "graph_checkpoint" if step >= config.get("recursion_limit", 512) - 16 else None)
            if reason:
                choice = await self._stage_request(reason)
                if choice == "stop":
                    return {"messages": [AIMessage(content=self._partial_answer(),
                            additional_kwargs={"research_delivery_gated": True, "approval_stopped": True})], "jump_to": "end"}
                if info.get("instruction"):
                    return {"messages": [HumanMessage(content="按用户确认的新阶段方案执行：" + info["instruction"], name="stage_authorization")]}
        return None

    async def awrap_model_call(self, request, handler):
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

    async def _stage_request(self, reason):
        row = await self._stage_proposal(reason)
        choice = await self.control.resolve(row)
        info = self.phase_info()
        if choice != "stop":
            with self.control.state_lock:
                info["model_calls"] = 0
                info["stage_tool_calls"] = 0
                info["successful_calls"] = 0
                info["stage"] += 1
                info["lease_calls"] = 1 if choice == "once" else None
                info["allowed_tools"] = list(info["tools"])
            if self.child and self.child.batch and self.child.batch.handoff_only:
                self.child.batch.renew()
            await self.control.persist()
        return choice

    async def _stage_proposal(self, reason):
        info = self.phase_info()
        binding = {"owner": self.control.store.owner, "thread_id": self.control.store.thread_id,
                   "project_id": self.control.store.project_id, "phase_id": info["phase_id"], "stage": info["stage"],
                   "operation": "stage_continue", "tools": info["tools"], "display": ["本对话", "项目 " + self.control.store.project_id if self.control.store.project_id else "独立对话"]}
        binding["policy_hash"] = policy_digest(self.control.app_config)
        summary = (self.child.batch.report or {}).get("summary", "") if self.child and self.child.batch else ""
        summary = summary or info.get("assignment", "原任务的协调与交付")
        budget = self.control.research.snapshot() if self.control.research is not None else {}
        budget["phase_model_calls"] = self.control.app_config.subagents.approvals.max_model_calls_per_phase
        budget["phase_tool_calls"] = self.control.app_config.subagents.approvals.max_tool_calls_per_phase
        return await self.control.request(info["phase_id"], reason=reason, operation="stage_continue",
            arguments={"stage": info["stage"], "reason": reason}, binding=binding, summary=summary,
            budget=budget)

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
            return ToolMessage.model_validate(receipt["response"])
        read_only = call["name"] in _READ_TOOLS | _CONTROL_TOOLS or (
            call["name"] == "ndt_action" and operation in READ_ONLY_OPERATIONS | _CONTROL_OPERATIONS)
        if self.child is not None and call["name"] in self.child.info.get("read_tools", []):
            read_only = True
        if operation not in _CONTROL_TOOLS:
            phase_info = self.phase_info()
            if (phase_info.get("lease_calls") == 0 or phase_info["stage_tool_calls"] >=
                    self.control.app_config.subagents.approvals.max_tool_calls_per_phase):
                if await self._stage_request("phase_budget") == "stop":
                    return ToolMessage(content="用户已停止执行。", tool_call_id=call["id"], name=call["name"], status="error")
            if call["name"] != "tool_search" and call["name"] not in phase_info.get("allowed_tools", phase_info["tools"]):
                await self._stage_request("scope_expansion")
        if self.child is not None and not read_only:
            binding = await self.child.binding(call)
            recovered = None
            if receipt and receipt["state"] in {"started", "unknown"} and self.child.operations is not None and call["name"] == "ndt_action":
                recovered = await self.child.operations.reconcile_approval_call(call["args"]["action"], call_id, runtime=request.runtime)
            if recovered is not None:
                message = ToolMessage(content=json.dumps(recovered, ensure_ascii=False), tool_call_id=call["id"], name=call["name"])
                await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
                    tool_name=call["name"], arguments_hash=argument_hash, state="completed", response=message.model_dump(mode="json"))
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
        if self.control.state.get("stopped"):
            return ToolMessage(content="用户已停止执行。", tool_call_id=call["id"], name=call["name"])
        if operation not in _CONTROL_TOOLS:
            info = self.phase_info()
            with self.control.state_lock:
                # Reserve before awaiting the handler. Parallel tool calls
                # cannot collectively consume more than the stage allowance.
                if info.get("lease_calls") == 0 or info["stage_tool_calls"] >= self.control.app_config.subagents.approvals.max_tool_calls_per_phase:
                    exhausted = True
                else:
                    exhausted = False
                    info["tool_calls"] = info.get("tool_calls", 0) + 1
                    info["stage_tool_calls"] += 1
                    if info.get("lease_calls") is not None:
                        info["lease_calls"] -= 1
            if exhausted:
                await self._stage_request("phase_budget")
                return await self.awrap_tool_call(request, handler)
            await self.control.persist()
        await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
            tool_name=call["name"], arguments_hash=argument_hash, state="started")
        token = current_tool_execution_id.set(call_id)
        runtime_token = current_approval_runtime.set(self.control)
        try:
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
            current_tool_execution_id.reset(token)
            current_approval_runtime.reset(runtime_token)
        if isinstance(result, ToolMessage):
            waiting = False
            uncertain_effect = not read_only and result.status == "error"
            try:
                observed = json.loads(result.content) if isinstance(result.content, str) else {}
                if isinstance(observed, dict) and call["name"] == "ndt_action":
                    uncertain_effect = not read_only and observed.get("error_code") in {"tool_failed", "tool_timeout", "agent_interrupted"}
            except (ValueError, TypeError):
                pass
            if self.child is None:
                try:
                    output = json.loads(result.content) if isinstance(result.content, str) else {}
                    waiting = output.get("state") == "waiting_approval"
                except (ValueError, TypeError):
                    pass
            await self.control.on_owner_loop(self.control.store.record_call, call_id, phase_id=phase_id,
                tool_name=call["name"], arguments_hash=argument_hash, state="waiting" if waiting else "unknown" if uncertain_effect else "completed",
                response=None if waiting else result.model_dump(mode="json"))
            if uncertain_effect and self.child is not None:
                await self._unknown_effect(call, call_id, operation)
            if self.child is not None and operation not in _CONTROL_TOOLS:
                with self.control.state_lock:
                    successful = result.status != "error" and bool(result.content)
                    try:
                        payload = json.loads(result.content) if isinstance(result.content, str) else result.content
                        if isinstance(payload, dict):
                            successful = successful and payload.get("state", payload.get("status")) not in {"failed", "error", "blocked", "denied", "waiting_approval"}
                            if "results" in payload:
                                successful = successful and bool(payload["results"])
                        elif payload in (None, [], ""):
                            successful = False
                    except (TypeError, ValueError):
                        pass
                    self.child.info["successful_calls"] += int(successful)
        await self.control.persist()
        if self.child is None and self.control.pending():
            interrupt({"approval_ids": [row["approval_id"] for row in self.control.pending()]})
        return result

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
               ("deerflow_error_fallback", "safety_termination", "refusal")) for message in messages[-1:]):
            return None
        batch = self.child.batch
        unfinished = batch is not None and (not batch.report or batch.report.get("outcome") not in {"complete", "ready_for_review"})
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
