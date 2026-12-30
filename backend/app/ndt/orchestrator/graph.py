"""One admitted lead step. The parent graph checkpoints the result and owns ToolNode.

Evidence is rebuilt from authorized receipts when needed. Only serializable
decisions survive a pause. No graph node can reserve another call.
"""

from functools import lru_cache

from langchain_core.messages import AIMessage
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from app.ndt.model_call import ServerResponse
from app.ndt.orchestrator.delivery import (
    accept_submission,
    delivery_node,
    direct_answer_node,
    finish_delivery,
    prepare_delivery,
    resolve_ready_results,
)
from app.ndt.orchestrator.dispatch import accept_dispatch, dispatch_node, prepare_choices, resume_bound_plan
from app.ndt.orchestrator.intake import accept_route, clarify_node, intake_node, read_turn, resolve_scope
from app.ndt.orchestrator.receipts import prepare_evidence, read_receipts
from app.ndt.orchestrator.review import accept_review, pending_reviews, prioritize_reviews, review_node
from app.ndt.orchestrator.state import NdtOrchestratorState, TurnContext


async def restore_node(state, runtime: Runtime[TurnContext]):
    ctx = runtime.context
    ctx.stream_guard.update(suppress=True, redact_response=True)
    for step in (read_turn, resume_bound_plan, resolve_scope, prepare_evidence):
        if (result := await step(ctx)) is not None:
            ctx.reply = result
            return ctx.snapshot("done")
    if ctx.checkpoint.get("ndt_stage") == "direct_answer":
        return ctx.snapshot("direct_answer")
    if (ctx.intake and not ctx.lead.legacy and not ctx.delegated_calls and not ctx.tool_history
            and not ctx.progress and not ctx.corrected and not ctx.request.tool_choice):
        return ctx.snapshot("intake")
    for step in (read_receipts, prioritize_reviews, prepare_delivery, resolve_ready_results, prepare_choices):
        if step is resolve_ready_results and ctx.request.tool_choice == "read_knowledge_handoff":
            continue
        if (result := await step(ctx)) is not None:
            ctx.reply = result
            return ctx.snapshot("done")
    ctx.queue = pending_reviews(ctx)
    if ctx.queue:
        stage = "review"
    elif ctx.intake and (ctx.coordination_version == 1 or not ctx.corrected or ctx.multiple_goals or ctx.lead.project_intake):
        stage = "intake"
    elif ctx.ask_first and ctx.clarification_allowed:
        stage = "clarify"
    elif ctx.structured_delivery:
        stage = "delivery"
    else:
        stage = "dispatch"
    records = {goal.id: {"receipt_ids": [], "gaps": []} for goal in ctx.goals}
    for gid, call_id, _, _ in ctx.receipts.goal_branches:
        if gid in records and call_id in ctx.receipts.trusted_calls and call_id not in records[gid]["receipt_ids"]:
            records[gid]["receipt_ids"].append(call_id)
    for gid, row in records.items():
        for gaps in (ctx.receipts.document_gaps, ctx.receipts.plan_gaps, ctx.receipts.standard_gaps):
            if gid in gaps:
                row["gaps"].append(str(gaps[gid]))
    return {**ctx.snapshot(stage), "ndt_branch_outcomes": records}


async def call_model(state, runtime: Runtime[TurnContext]):
    ctx = runtime.context
    if ctx.reply is not None:
        return {"ndt_stage": "done"}
    ctx.response = await ctx.invoke(ctx.request)
    if isinstance(ctx.response, ServerResponse):
        ctx.reply = ctx.response
        return {"ndt_stage": "done"}
    ctx.message = ctx.response.result[-1] if ctx.response.result else None
    if state["ndt_stage"] == "review":
        ctx.reply = await accept_review(ctx)
    elif state["ndt_stage"] == "intake":
        ctx.reply = await accept_route(ctx)
        if ctx.dispatch_decision:
            return ctx.snapshot("dispatch")
        if ctx.direct:
            return ctx.snapshot("direct_answer")
        if ctx.clarification:
            return ctx.snapshot("clarify")
    if ctx.reply is None:
        ctx.reply = await accept_submission(ctx)
    if ctx.reply is None:
        ctx.reply = await accept_dispatch(ctx)
    if ctx.reply is None:
        ctx.reply = await finish_delivery(ctx)
    return {"ndt_stage": "done"}


def finish_node(state, runtime: Runtime[TurnContext]):
    ctx = runtime.context
    message = ctx.reply.result[-1] if ctx.reply.result else None
    calls = message.tool_calls if isinstance(message, AIMessage) else []
    stage = ctx.next_stage or "done"
    if calls:
        ctx.record_dispatch(message)
        name = calls[0]["name"]
        if name == "ask_clarification":
            stage = "clarify"
        elif name in {"read_knowledge_handoff", "research_review", "read_result"}:
            stage = "review"
        else:
            stage = "dispatch"
    elif not ctx.next_stage:
        ctx.queue = []
    return ctx.snapshot(stage, resume=bool(ctx.next_stage and not calls))


def stage(state):
    return state["ndt_stage"]


@lru_cache(maxsize=1)
def admission_graph():
    graph = StateGraph(NdtOrchestratorState, context_schema=TurnContext)
    graph.add_node("restore", restore_node)
    graph.add_node("intake", intake_node)
    graph.add_node("clarify", clarify_node)
    graph.add_node("dispatch", dispatch_node)
    graph.add_node("review", review_node)
    graph.add_node("delivery", delivery_node)
    graph.add_node("direct_answer", direct_answer_node)
    graph.add_node("model_call", call_model)
    graph.add_node("done", finish_node)
    graph.add_edge(START, "restore")
    graph.add_conditional_edges("restore", stage, ["intake", "clarify", "dispatch", "review", "delivery", "direct_answer", "done"])
    for name in ("intake", "clarify", "dispatch", "review", "delivery"):
        graph.add_edge(name, "model_call")
    graph.add_conditional_edges("model_call", stage, ["direct_answer", "dispatch", "clarify", "done"])
    graph.add_edge("direct_answer", "done")
    graph.add_edge("done", END)
    return graph.compile(checkpointer=False, name="ndt_orchestration")


def build_ndt_orchestrator(factory, **options):
    # Keep create_agent's model/tools node names and interrupt namespaces stable.
    return factory(state_schema=NdtOrchestratorState, **options)
