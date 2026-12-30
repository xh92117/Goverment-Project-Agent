"""Run-scoped public web access, using the existing research evidence ledger."""

import json
import re

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool

from app.ndt.delivery_goals import USER_SUPPLEMENT
from app.ndt.integrations import WEB_TOOL_NAMES, research_tool_schema, search_scoped_web_tools
from app.ndt.model_call import ServerResponse
from app.ndt.research import WEB_RESEARCH_LIMITS, ResearchProgress
from deerflow.agents.middlewares.clarification_middleware import clarification_options
from deerflow.tools.mcp_metadata import is_mcp_tool

WEB_SEARCH_DISABLED_NOTICE = "本轮联网搜索已关闭。请先开启提问框上传按钮旁的“联网搜索”，再发送问题。"
_CONTINUE_WEB = re.compile(r"\s*(?:已开启|已打开|开启了|打开了|继续|请继续|继续检索|继续查询)[。！!\s]*\Z")
_NEW_QUESTION = re.compile(r"^\s*(?:(?:换(?:一)?个|另一个)(?:问题|任务)|(?:不用了|算了)(?:[，。！!,.\s]|$)|取消(?:原任务|之前的任务)|改问|new (?:question|task)\b|instead\b)", re.I)


def _clarification_value(question, reply, options):
    value = reply.strip()
    choices = clarification_options(options) or re.findall(r"(?m)^\s*\d+[.)、]\s*(.+)$", question)
    if not value:
        return None
    if value.rstrip("。！!") in choices:
        return value.rstrip("。！!")
    if _NEW_QUESTION.search(value):
        return None
    if not choices:
        return value
    # A choice is a field inside a reply. Keep any qualifications the user added.
    # Require a boundary so a label prefix or the first digit of a value is not a selection.
    boundary = r"(?=$|[\s，,。！!；;：:、]|\.(?!\d))"
    for clause in re.split(r"[，,。；;\n]", value):
        clause = clause.strip()
        selection = re.sub(r"^(?:选项|我?选择?|option\s+)\s*", "", clause, count=1, flags=re.I)
        if any(re.match(re.escape(label) + boundary, part, re.I) for label in choices if label for part in (clause, selection)):
            return value
    # Expand a single ordinal to the label that was actually offered. Never
    # turn a decimal, range or a list of alternatives into a selected choice.
    numbered = re.match(r"^(?:我?选择?|选项|option\s+)?\s*(?:第\s*)?([1-9１-９][0-9０-９]{0,3})(?:\s*[项个])?" + boundary, value, re.I)
    if numbered:
        suffix = value[numbered.end():]
        if int(numbered[1]) <= len(choices) and not re.match(r"\s*(?:或|和|/|or\b|and\b|[、,，]\s*\d)", suffix, re.I):
            return choices[int(numbered[1]) - 1] + suffix
        return value
    return None


def answers_clarification(question, reply, options=()):
    return _clarification_value(question, reply, options) is not None


def issued_clarification(interval):
    """Match a question shown to the user to its tool result and issuing assistant call."""
    last = next((m for m in reversed(interval) if isinstance(m, AIMessage) and m.text.strip()), None)
    if last is None or last.name != "ask_clarification":
        return None
    result = next((m for m in reversed(interval) if isinstance(m, ToolMessage) and m.name == "ask_clarification"
                   and m.status != "error" and m.text == last.text
                   and (not (last.id or "").startswith("clarification:") or last.id == f"{m.id}:assistant")), None)
    if result is None:
        return None
    return next(((m, call, last) for m in reversed(interval) if isinstance(m, AIMessage) for call in m.tool_calls
                 if call["id"] == result.tool_call_id and call["name"] == "ask_clarification"), None)


def active_input_fields(messages):
    """Keep each accepted reply paired with the clarification that requested it."""
    users = [(i, m.text) for i, m in enumerate(messages) if isinstance(m, HumanMessage) and not m.name]
    if not users:
        return ()
    # Consecutive acknowledgements continue the last request only if the server
    # had asked for web access. "Continue" may also be an ordinary field value.
    index = len(users) - 1
    previous = index
    while previous and _CONTINUE_WEB.fullmatch(users[previous][1]):
        previous -= 1
    if previous < index:
        interval = messages[users[previous][0]+1:users[index][0]]
        last = next((m for m in reversed(interval) if isinstance(m, AIMessage) and m.text.strip()), None)
        if last and last.additional_kwargs.get("web_search_disabled"):
            index = previous
    first = index
    fields = []
    while first:
        interval = messages[users[first - 1][0]+1:users[first][0]]
        issued = issued_clarification(interval)
        if issued is None:
            break
        _, call, last = issued
        args = call["args"]
        if not args:
            break
        value = _clarification_value(args.get("question") or last.text, users[first][1], args.get("options"))
        if value is None:
            break
        prompt = "\n".join(str(args[key]) for key in ("context", "question") if args.get(key))
        fields.append((prompt, value))
        first -= 1
    return (("", users[first][1]), *reversed(fields))


def active_user_inputs(messages):
    return tuple(value for _, value in active_input_fields(messages))


def research_question(messages):
    """Keep the original assignment and its supplied inputs available to the worker."""
    return USER_SUPPLEMENT.join(active_user_inputs(messages))


class WebSearchDisabled(PermissionError):
    """The user must enable the composer switch for a new run."""


class WebResearchSession(AgentMiddleware):
    """One worker grant and one lazy batch, shared by all native web tools."""
    def __init__(self, selected, research_run, *, owner, thread_id, project_id, approval_runtime=None,
                 actor="lead-web", binding=None, state=None, before_call=None, on_batch=None, assignment=None, worker=False,
                 research_id=None, goals=(), depth="standard"):
        self.run, self.control = research_run, approval_runtime
        self.legacy_binding = (owner, thread_id, project_id, actor, "public-research")
        self.binding = binding or self.legacy_binding
        self.scope_state = state if state is not None else (approval_runtime.state if approval_runtime is not None else {})
        self.state_key = "batch" if worker else "lead_web_batch"
        self.before_call, self.on_batch = before_call, on_batch
        self.originals = {t.name: t for t in selected if t.name in WEB_TOOL_NAMES and (worker or not is_mcp_tool(t))}
        self.research_id, self.goals = research_id, goals
        self.limits = {k: v for k, v in WEB_RESEARCH_LIMITS[depth].items() if k in self.originals}
        self.handoff_at = float("inf")
        self.assignment = assignment
        self.worker = worker
        self.question, self.batch = assignment or "", None
        self.progress_requested = False
        self._scoped_batch = None
        self._scoped_tools = {}
        self.tools = []
        for name, original in self.originals.items():
            def make_tool(name, original):
                async def invoke(**kwargs):
                    return await self.call(name, kwargs)
                return StructuredTool(name=name, args_schema=research_tool_schema(original), coroutine=invoke,
                    description=original.description + " 仅查询公开关键词；读取网页后用 research_progress 逐项登记原文证据，再核验后回答。",
                    metadata=original.metadata)
            self.tools.append(make_tool(name, original))
        if self.originals:
            self.tools.append(StructuredTool(name="research_progress", args_schema=ResearchProgress,
                description="结束当前网页研究：用实际 web_fetch 的 evidence_id、目标编号和连续原文登记结论。若本批停止时仍有必答缺口，提交 blocked，保留已有证据和实际缺口。交主智能体进行 research_review 后答复。",
                coroutine=self.progress, handle_validation_error=self.invalid_progress))
        if self.control is not None and not worker:
            previous_persist = self.run.persist_budget
            async def persist():
                self.snapshot_batch()
                if previous_persist is not None:
                    await previous_persist()
            self.run.persist_budget = persist

    def attach(self, child):
        self.scope_state = child.info
        self.legacy_binding = (*self.legacy_binding[:3], "expert:" + child.phase_id, "public-research")
        self.on_batch = lambda batch: setattr(child, "batch", batch)
        child.web_session = self

    async def prepare(self, *, restoring=False):
        if restoring and self.restore_saved_batch() is not None:
            return True
        if self.research_id:
            limits = await self.run.authorize_next_batch(self.research_id, self.binding, self.limits, self.question, goals=self.goals)
            with self.run.lock:
                task = self.run.tasks[self.research_id]
                if not limits or not self.run.can_continue_work() or not any(
                        amount and self.run.available(task, tool) for tool, amount in limits.items()):
                    return False
            self.limits = limits
        return True

    def start(self, started, timeout):
        self.handoff_at = started + timeout - min(30, timeout / 5)
        if self.batch:
            self.batch.handoff_at = min(self.batch.handoff_at, self.handoff_at)

    def snapshot_batch(self, *, renewed=False):
        if self.control is not None and self.batch is not None:
            with self.control.state_lock:
                if renewed:
                    self.progress_requested = False
                with self.batch.run.lock:
                    snapshot = {**self.batch.export_state(), "closed": self.batch.closed, "progress_requested": self.progress_requested}
                self.scope_state[self.state_key] = snapshot

    async def _persist(self):
        self.snapshot_batch()
        if self.control is not None:
            await self.control.persist()

    def restore_saved_batch(self):
        if self.worker and "auto_web_batch" in self.scope_state and "batch" not in self.scope_state:
            self.scope_state["batch"] = self.scope_state.pop("auto_web_batch")
        if self.scope_state.get(self.state_key):
            return self._ensure_batch()

    def _ensure_batch(self):
        if not self.originals or not self.question:
            raise PermissionError("本轮未启用联网搜索或缺少当前用户问题。")
        if self.batch is None:
            saved = self.scope_state.get(self.state_key)
            if saved:
                with self.run.lock:
                    task = self.run.tasks.get(saved["research_id"])
                    if task is None or (self.research_id and task.research_id != self.research_id) or task.binding not in (self.binding, self.legacy_binding):
                        raise PermissionError("网页研究不属于当前账号、项目或会话。")
                    task.binding = self.binding
                self.batch = self.run.restore_batch(saved, limits=self.limits)
                self.progress_requested = saved.get("progress_requested", False)
                if saved.get("closed"):
                    self.batch.close()
            else:
                self.batch = self.run.begin(research_id=self.research_id, binding=self.binding, goals=self.goals,
                    assignment=self.question, limits=self.limits)
            self.batch.handoff_at = min(self.batch.handoff_at, self.handoff_at)
            if self.on_batch is not None:
                self.on_batch(self.batch)
        return self.batch

    async def call(self, name, args):
        if name not in self.originals:
            raise PermissionError("本轮未分配联网搜索工具。")
        if self.before_call is not None and (denied := await self.before_call()):
            return json.dumps(denied, ensure_ascii=False)
        batch = self._ensure_batch()
        if batch.stop_reason == "invalid_progress":
            return json.dumps({"status": "blocked", "reason": "引用登记已连续失败，停止重复检索，交付缺口。"}, ensure_ascii=False)
        if batch.closed:
            if self.worker and batch.task.needs_budget_decision():
                return json.dumps({"status": "blocked", "reason": "lead_budget_decision_required",
                                   "research_id": batch.task.research_id, "budget_handoff": self.run.budget_handoff(batch.task)})
            if self.worker and (batch.report or {}).get("outcome") == "needs_more":
                return json.dumps({"status": "blocked", "reason": "lead_continuation_required", "research_id": batch.task.research_id})
            if not batch.renew():
                return json.dumps({"status": "blocked", "reason": "网页研究额度已用完，请交付已核实结果与缺口。"}, ensure_ascii=False)
            self.progress_requested = False
        scope = (batch, batch.task.batches)
        if self._scoped_batch != scope:
            # Retain in-flight fetch sharing within this authorized batch, including parallel tool calls.
            self._scoped_tools = {tool.name: tool for tool in search_scoped_web_tools(
                list(self.originals.values()), task=self.question, research=batch, checkpoint=self.snapshot_batch)}
            self._scoped_batch = scope
        try:
            result = await self._scoped_tools[name].ainvoke(args)
            try:
                payload = json.loads(result) if isinstance(result, str) else result
            except (TypeError, ValueError):
                return result  # Scope denials and reader failures can be plain text.
            if isinstance(payload, dict):
                payload["research"] = {"research_id": batch.task.research_id, "batch": batch.task.batches,
                    "goals": batch.task.goals, "next_step": "读取所需原文后提交 research_progress，再进行 research_review。"}
                return json.dumps(payload, ensure_ascii=False)
            return result
        finally:
            await self._persist()

    async def progress(self, **kwargs):
        if self.batch is None:
            return {"status": "rejected", "reason": "尚未执行网页检索或读取，不能登记网页证据。"}
        batch = self.batch
        result = await batch.progress_tool().ainvoke(kwargs)
        if isinstance(result, dict) and result.get("status") == "recorded":
            batch.close()
        await self._persist()
        return result

    def invalid_progress(self, error):
        if self.batch is None:
            return "尚未执行网页检索或读取。"
        result = self.batch.invalid_progress(error)
        self.snapshot_batch()
        return result

    async def awrap_model_call(self, request, handler):
        user = next((m for m in reversed(request.messages) if isinstance(m, HumanMessage) and not m.name), None)
        if self.assignment is None and user is not None:
            self.question = research_question(request.messages)
        if self.worker and self.batch is None and (self.research_id or self.goals):
            goals = self.run.tasks[self.research_id].goals if self.research_id else {f"g{i}": goal for i, goal in enumerate(self.goals, 1)}
            request = request.override(messages=[*request.messages, HumanMessage(name="research_assignment",
                content="按已授权目标查询，使用网页后提交 research_progress。" + json.dumps(goals, ensure_ascii=False))])
        if self.worker and self.batch is not None and self.batch.closed and self.batch.task.needs_budget_decision():
            return ServerResponse(result=[AIMessage(content="本批工具额度已用完，已向主智能体交接原任务缺口与执行记录。")])
        if self.batch is not None and self.batch.stop_reason == "invalid_progress":
            await self._persist()
            explanation = self.run.unreviewed_delivery() or "本次未取得可核验的原文结论，已停止重复提交。"
            return ServerResponse(result=[AIMessage(content=self.batch.report["summary"] + "\n\n" + explanation,
                additional_kwargs={"research_delivery_gated": True})])
        if self.batch is not None and not self.batch.closed:
            request = request.override(messages=[*request.messages, HumanMessage(name="lead_web_scope", content=self.batch.prompt())])
        return await handler(request)

    @hook_config(can_jump_to=["model"])
    async def aafter_agent(self, state, runtime):
        message = state.get("messages", [])[-1] if state.get("messages") else None
        if self.batch is None or self.batch.report or not isinstance(message, AIMessage) or message.tool_calls:
            return None
        # Worker retries (including truncated progress) belong to ResearchMiddleware.
        if self.worker and (message.invalid_tool_calls or self.batch.prepare_handoff()):
            return None
        if self.progress_requested or message.invalid_tool_calls or any(message.additional_kwargs.get(k) for k in
                ("deerflow_error_fallback", "safety_termination", "loop_termination", "refusal")):
            self.batch.close()
            await self._persist()
            return None
        self.progress_requested = True
        await self._persist()
        return {"messages": [HumanMessage(name="lead_web_progress_required", content=
            "网页研究尚未提交原文结论，先调用 research_progress；已读内容用原样 evidence_id 和连续原文登记，无可核验来源则提交 blocked，不能直接将搜索摘要作为已核实事实。")], "jump_to": "model"}


# Kept for callers opening a previously saved lead web session.
LeadWebAccess = WebResearchSession
