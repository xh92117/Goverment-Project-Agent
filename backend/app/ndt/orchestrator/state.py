"""Checkpoint metadata and the short-lived context for a single graph node."""

import copy
from dataclasses import asdict, dataclass, field
from typing import Any, Literal, NotRequired, TypedDict

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, RemoveMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

from app.ndt.conversation_inputs import validate_inputs
from app.ndt.delivery_goals import GoalResult
from app.ndt.document_previews import ReportPreviewSource, load_report_preview_source
from app.ndt.message_inspect import _has_parallel_handoffs
from app.ndt.model_call import ServerResponse
from app.ndt.orchestrator.protocols import PLAN_SEMANTIC_REVIEW_TOOL, ROUTE_TOOL, SUBMIT_TOOL
from app.ndt.tools import EvidenceContextInvalid
from deerflow.agents.thread_state import ThreadState

Stage = Literal["intake", "clarify", "direct_answer", "dispatch", "review", "delivery", "done"]
REPORT_META_KEYS = frozenset({"report_source_review", "ndt_report_recovery_stopped"})


class VerifiedBranch(TypedDict):
    call_id: str
    node_id: str | None
    message_id: str
    digest: str
    state: Literal["completed", "pending", "blocked"]
    research: dict | None
    result_ref: dict | None
    expert_id: str | None
    pages: list[dict]


class BranchOutcome(TypedDict):
    receipts: list[VerifiedBranch]
    gaps: list[str]
    questions: NotRequired[list[str]]
    blocked: NotRequired[bool]


class ReviewQueueItem(TypedDict):
    kind: Literal["plan_question", "plan_input_review", "knowledge_handoff", "research_review", "plan_semantic_review", "report_review"]
    tool: str
    call_id: str
    binding: dict


class DispatchBinding(TypedDict):
    scope: str
    validated: bool
    takeover: dict | None
    composition: dict | None
    standard_web_goal: str | None
    lookup: dict | None


def dispatch_bindings(message):
    """Index the server's scoped actions, including multi-call plan takeovers."""
    data = message.additional_kwargs
    scope = data.get("ndt_dispatch_scope")
    if not scope:
        return {}
    return {call["id"]: DispatchBinding(
        scope=scope, validated=data.get("ndt_delivery_validated") is True,
        takeover=data.get("ndt_plan_takeovers", {}).get(call["id"]),
        composition=data.get("ndt_public_composition", {}).get(call["id"]),
        standard_web_goal=data.get("ndt_standard_web_goal"), lookup=data.get("ndt_lookup_followup"),
    ) for call in message.tool_calls}


class NdtOrchestratorState(ThreadState, total=False):
    ndt_stage: Stage
    ndt_turn_id: str
    ndt_contract_id: str | None
    ndt_goals: list[dict[str, Any]]
    ndt_branch_outcomes: dict[str, BranchOutcome]
    ndt_pending_reviews: list[ReviewQueueItem]
    ndt_report_rows: dict[str, dict]
    ndt_report_meta: dict[str, Any]
    ndt_retry_counts: dict[str, int]
    ndt_feedback: dict[str, Any]
    ndt_progress: dict | None
    ndt_intake_calls: list[str]
    ndt_dispatches: dict[str, DispatchBinding]
    ndt_continue: bool
    ndt_invalidated_actions: list[str]

    ndt_memory_epoch: int
    ndt_memory_refs: list
    ndt_context_budget: dict


@dataclass
class TurnContext:
    request: ModelRequest
    invoke: Any
    research_run: Any = None
    operations: Any = None
    approval_middleware: Any = None
    plan_store: Any = None
    knowledge_handoffs: Any = None
    preview_source: Any = None
    mode: str = "general"
    web_search_enabled: bool = False
    project_intake: bool = False
    delegation_enabled: bool = True
    legacy_actions: bool = False
    standard_web_available: bool = True
    route_tool: Any = field(default_factory=lambda: ROUTE_TOOL)
    delivery_tool: Any = field(default_factory=lambda: SUBMIT_TOOL)
    plan_tool: Any = field(default_factory=lambda: PLAN_SEMANTIC_REVIEW_TOOL)
    outcomes: dict[str, BranchOutcome] = field(default_factory=dict)
    response: ModelResponse | None = None
    message: AIMessage | None = None
    checkpoint: dict = field(default_factory=dict)
    user_turn_id: str | None = None
    goals: tuple = ()
    task_contract: dict | None = None
    progress: dict | None = None
    retry_counts: dict = field(default_factory=dict)
    feedback: dict = field(default_factory=dict)
    dispatches: dict[str, DispatchBinding] = field(default_factory=dict)
    intake_ids: list[str] = field(default_factory=list)
    queue: list[ReviewQueueItem] = field(default_factory=list)
    next_stage: Stage | None = None
    report_rows: dict[str, GoalResult] = field(default_factory=dict)
    report_meta: dict[str, Any] = field(default_factory=dict)
    clarification: str | None = None
    dispatch_decision: Any = None
    adoption: tuple | None = None
    direct: tuple | None = None
    coordination_feedback: str = ""

    def resume(self, checkpoint):
        self.checkpoint = checkpoint
        self.dispatches = dict(checkpoint.get("ndt_dispatches", {}))
        self.retry_counts = dict(checkpoint.get("ndt_retry_counts", {}))
        self.feedback = dict(checkpoint.get("ndt_feedback", {}))
        self.intake_ids = list(checkpoint.get("ndt_intake_calls", ()))
        self.queue = copy.deepcopy(checkpoint.get("ndt_pending_reviews", []))
        # Server-authored review summaries can exceed the model's answer limit.
        self.report_rows = {gid: GoalResult.model_construct(**row) for gid, row in checkpoint.get("ndt_report_rows", {}).items()}
        self.report_meta = {k: copy.deepcopy(v) for k, v in checkpoint.get("ndt_report_meta", {}).items() if k in REPORT_META_KEYS}
        self.outcomes = copy.deepcopy(checkpoint.get("ndt_branch_outcomes", {}))

    def branches(self, goal_id=None, *, completed=False):
        for gid, outcome in self.outcomes.items():
            if goal_id is None or gid == goal_id:
                for branch in outcome["receipts"]:
                    if not completed or branch["state"] == "completed":
                        yield branch

    def record_dispatch(self, message):
        self.dispatches.update(dispatch_bindings(message))
        private = {"ndt_dispatch_scope", "ndt_plan_takeovers", "ndt_public_composition", "ndt_standard_web_goal", "ndt_lookup_followup"}
        message.additional_kwargs = {k: v for k, v in message.additional_kwargs.items() if k not in private}

    def retry(self, stage, message, reason=True):
        if self.retry_counts.get(stage, 0) >= 1:
            return ModelResponse(result=[AIMessage(content="本轮未能通过核验，已保留完成的工作。请补充缺失信息后继续。",
                usage_metadata=message.usage_metadata, additional_kwargs={"ndt_delivery_failed": True, "delegation_delivery_gated": True})])
        self.retry_counts[stage] = 1
        self.feedback[stage] = reason
        self.next_stage = stage
        return ModelResponse(result=[AIMessage(content="", id=message.id, usage_metadata=message.usage_metadata,
                                              additional_kwargs={"delegation_delivery_gated": True})])

    def snapshot(self, stage, *, resume=False):
        contract = self.task_contract or {}
        goals = contract.get("goals") or [asdict(goal) for goal in self.goals]
        return {
            "ndt_turn_id": self.user_turn_id, "ndt_contract_id": contract.get("contract_id"),
            "ndt_goals": goals, "ndt_stage": stage, "ndt_continue": resume,
            "ndt_dispatches": dict(self.dispatches),
            "ndt_progress": self.progress, "ndt_intake_calls": list(self.intake_ids),
            "ndt_branch_outcomes": self.outcomes, "ndt_pending_reviews": list(self.queue), "ndt_retry_counts": dict(self.retry_counts),
            "ndt_report_rows": {gid: row.model_dump() for gid, row in self.report_rows.items()},
            "ndt_report_meta": copy.deepcopy(self.report_meta),
            "ndt_feedback": dict(self.feedback),
        }


class HandoffContextMiddleware(AgentMiddleware):
    def __init__(self, result_refs=None):
        self.result_refs = result_refs

    async def awrap_model_call(self, request, handler):
        from app.ndt.delegation import project_handoff_messages
        return await handler(request.override(messages=project_handoff_messages(request.messages, result_refs=self.result_refs)))


class NdtScopeMiddleware(AgentMiddleware):
    state_schema = NdtOrchestratorState

    def __init__(self, tools, *, recover_context=True, may_summarize=None, preview_source: ReportPreviewSource | None = None):
        self.operations = tools
        self.recover_context = recover_context
        self.may_summarize = may_summarize
        self.preview_source = preview_source

    async def abefore_agent(self, state, runtime):
        await self.operations.bind(has_history=any(isinstance(message, AIMessage) for message in state.get("messages", [])))
        if self.operations.conversation_inputs:
            await validate_inputs(self.operations.datasets, self.operations.project_id, self.operations.conversation_inputs)
        if self.preview_source:
            await load_report_preview_source(self.operations.datasets.projects, self.operations.project_id, self.preview_source)
        if self.recover_context:
            self.operations.invalidated_actions.clear()
        self.operations.invalidated_actions.update(state.get("ndt_invalidated_actions", []))
        return None

    def _reset_context(self, error):
        if not self.recover_context:
            raise error
        invalidated = self.operations.invalidated_actions | set(error.action_ids)
        notice = AIMessage(content="历史标准证据的状态、核验信息、许可或文件需要重新核验。本轮已停止继续调用模型，旧消息和摘要已从模型上下文移除，运行审计记录仍保留。请重新发送问题，可以继续使用此会话；后续引用将重新核验。")
        return {
            "messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), notice], "ndt_invalidated_actions": sorted(invalidated),
            "todos": [], "viewed_images": {}, "ndt_stage": "done", "ndt_continue": False,
            "ndt_turn_id": "", "ndt_contract_id": None, "ndt_progress": None, "ndt_retry_counts": {},
            "ndt_feedback": {}, "ndt_intake_calls": [], "ndt_dispatches": {}, "ndt_goals": [],
            "ndt_pending_reviews": [], "ndt_branch_outcomes": {}, "ndt_report_rows": {}, "ndt_report_meta": {},
        }

    async def awrap_model_call(self, request, handler):
        try:
            await self.operations.revalidate_evidence()
        except EvidenceContextInvalid as exc:
            reset = self._reset_context(exc)
            return ExtendedModelResponse(model_response=ServerResponse(result=[reset["messages"][-1]]), command=Command(update=reset))
        return await handler(request)

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        messages = state.get("messages", [])
        # The model wrapper always revalidates. Only an actual summary path
        # can transmit evidence earlier and needs its own separate check.
        if self.may_summarize is None or self.may_summarize(messages):
            try:
                await self.operations.revalidate_evidence()
            except EvidenceContextInvalid as exc:
                return {**self._reset_context(exc), "jump_to": "end"}
        delivery = await self.operations.report_delivery_from_messages(messages)
        if (delivery is not None and delivery["write_attempted"] and delivery["status"] == "needs_revision"
                and not delivery["recovery"]["automatic_repair_allowed"] and not _has_parallel_handoffs(messages)):
            # This stop skips model callbacks. Persist the lead's explanation
            # through the same message journal used by the conversation UI.
            context = runtime.context if isinstance(runtime.context, dict) else {}
            journal = context.get("__run_journal") if self.recover_context else None
            if journal is not None:
                journal.record_assistant_message(delivery["summary"], caller="middleware:report_recovery")
            return {"messages": [AIMessage(content=delivery["summary"], additional_kwargs={
                "ndt_report_recovery_stopped": True, "ndt_report_recovery_recorded": journal is not None,
                "report_recovery": delivery["recovery"]})], "jump_to": "end"}
        return None
