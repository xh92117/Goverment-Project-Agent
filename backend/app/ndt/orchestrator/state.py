"""Serializable state owned by the outer agent checkpoint and one-call graph."""

from dataclasses import asdict, dataclass, field
from functools import cached_property
from typing import Any, Literal, TypedDict

from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, ToolMessage

from deerflow.agents.thread_state import ThreadState

Stage = Literal["intake", "clarify", "direct_answer", "dispatch", "review", "delivery", "done"]


class BranchOutcome(TypedDict):
    receipt_ids: list[str]
    gaps: list[str]


class ReviewQueueItem(TypedDict):
    kind: Literal["knowledge_handoff", "research_review", "plan_semantic_review", "report_review"]
    tool: str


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
    ndt_retry_counts: dict[str, int]
    ndt_feedback: dict[str, Any]
    ndt_progress: dict | None
    ndt_intake_calls: list[str]
    ndt_dispatches: dict[str, DispatchBinding]
    ndt_continue: bool
    ndt_invalidated_actions: list[str]


@dataclass
class ReceiptIndex:
    """Rebuilt from authenticated tool outputs on each admission; never persisted as evidence."""

    completed_calls: set = field(default_factory=set)
    formal_calls: set = field(default_factory=set)
    ordinary_drafts: dict = field(default_factory=dict)
    documents: dict = field(default_factory=dict)
    preview_branches: dict = field(default_factory=dict)
    saved_documents: dict = field(default_factory=dict)
    document_kinds: dict = field(default_factory=dict)
    trusted_calls: set = field(default_factory=set)
    reviewed_research_calls: set = field(default_factory=set)
    partial_web_goals: dict = field(default_factory=dict)
    research_continuations: dict = field(default_factory=dict)
    research_roles: dict = field(default_factory=dict)
    limited_jobs: dict = field(default_factory=dict)
    research_by_goal_call: dict = field(default_factory=dict)
    web_diagnostics: dict = field(default_factory=dict)
    reviewed_web_gaps: dict = field(default_factory=dict)
    review_pages: dict = field(default_factory=dict)
    review_receipts: set = field(default_factory=set)
    goal_evidence: dict = field(default_factory=dict)
    composition_sources: dict = field(default_factory=dict)
    failed_public_jobs: dict = field(default_factory=dict)
    partial_only_calls: set = field(default_factory=set)
    plan_calls_with_results: set = field(default_factory=set)
    plans_in_turn: dict = field(default_factory=dict)
    adopted_plans: dict = field(default_factory=dict)
    plan_questions: dict = field(default_factory=dict)
    plan_input_review_candidates: dict = field(default_factory=dict)
    plan_reviews: dict = field(default_factory=dict)
    plan_review_text: dict = field(default_factory=dict)
    attempted_plan_inspects: set = field(default_factory=set)
    attempted_plan_reviews: set = field(default_factory=set)
    resumed_plan_completions: dict = field(default_factory=dict)
    inspected_nodes: dict = field(default_factory=dict)
    blockers: list = field(default_factory=list)
    searched_standard: set = field(default_factory=set)
    local_standard_tools: dict = field(default_factory=dict)
    standard_search_phases: dict = field(default_factory=dict)
    standard_gaps: dict = field(default_factory=dict)
    own_web_attempts: set = field(default_factory=set)
    clause_sources: dict = field(default_factory=dict)
    completed_candidate_catalogs: set = field(default_factory=set)
    expert_handoffs: dict = field(default_factory=dict)
    analysis_checklists: dict = field(default_factory=dict)
    unsettled_goals: set = field(default_factory=set)
    evidence_review_calls: set = field(default_factory=set)
    unavailable_reviews: set = field(default_factory=set)
    evidence_reviewed: bool = False
    pending_evidence: bool = False
    goal_branches: list = field(default_factory=list)
    summary_plans: set = field(default_factory=set)
    reviewed_plan_bodies: dict = field(default_factory=dict)
    result_references: dict = field(default_factory=dict)
    document_gaps: dict = field(default_factory=dict)
    plan_gaps: dict = field(default_factory=dict)
    direct_input_gaps: dict = field(default_factory=dict)
    capability_gaps: dict = field(default_factory=dict)
    report_source_reads: dict = field(default_factory=dict)
    pinned_report_plan_failed: bool = False
    report_actions: list = field(default_factory=list)
    report_calls: dict = field(default_factory=dict)
    report_goal_calls: dict = field(default_factory=dict)


@dataclass
class TurnContext:
    """Request-local services and projections. Never checkpoint a handler, store, or evidence body."""

    lead: Any
    request: ModelRequest
    invoke: Any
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
    tool_message: ToolMessage | None = None
    tool_result: dict | None = None
    reply: ModelResponse | None = None
    scoped_plan_review: dict | None = None
    semantic_node: dict | None = None
    clarification: str | None = None
    dispatch_decision: Any = None
    adoption: tuple | None = None
    direct: tuple | None = None
    stream_direct: bool = False
    invalid_submission: bool = False
    coordination_feedback: str = ""

    @cached_property
    def receipts(self):
        return ReceiptIndex()

    @property
    def stream_guard(self):
        context = getattr(self.request.runtime, "context", None)
        guard = context.get("__research_stream_guard") if isinstance(context, dict) else None
        return guard if isinstance(guard, dict) else {}

    def resume(self, checkpoint):
        self.checkpoint = checkpoint
        self.dispatches = dict(checkpoint.get("ndt_dispatches", {}))
        self.retry_counts = dict(checkpoint.get("ndt_retry_counts", {}))
        self.feedback = dict(checkpoint.get("ndt_feedback", {}))
        self.intake_ids = list(checkpoint.get("ndt_intake_calls", ()))

    def record_dispatch(self, message):
        bindings = dispatch_bindings(message)
        if bindings:
            self.dispatches.update(bindings)
        if not self.lead.legacy:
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
            "ndt_pending_reviews": list(self.queue), "ndt_retry_counts": dict(self.retry_counts),
            "ndt_feedback": dict(self.feedback),
        }
