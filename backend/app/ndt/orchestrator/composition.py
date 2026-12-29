from uuid import uuid4

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage

from app.ndt.delivery_goals import worker_scope
from app.ndt.json_utils import canonical_json_hash


async def dispatch_composition(ctx, feedback=None):
    if (ctx.composition_projection is None or not ctx.composition_action_available
            or not ctx.lead.research_run.can_continue_work()):
        return None
    call_id = uuid4().hex
    if feedback is not None:
        allowance = canonical_json_hash(["result_revision", sorted(ctx.composition_ids)])
        if not ctx.lead.research_run.reserve_recovery(allowance, call_id):
            return None
        await ctx.lead.research_run.persist_budget_reservation()
    action = {"operation": "delegate_temporary", "role": "已核验事实的答复编写",
        "task": "\n".join(dict.fromkeys(
            text for g in ctx.composition_targets for text in (worker_scope(g.text), *g.worker_context))) +
            ("\n复查原目标的格式和范围，仅按所附已审核事实完整重新交付。" if feedback else ""),
        "tools": [], "user_goal_ids": ctx.composition_ids}
    descriptor = {"contract": ctx.control.task_contract_ref, "scope_key": ctx.scope_key,
        "goal_ids": ctx.composition_ids, "references": ctx.composition_projection["references"],
        "projection_sha256": ctx.composition_projection["sha256"], "action_sha256": canonical_json_hash(action)}
    ctx.lead.research_run.validate_composition(ctx.task_contract, descriptor)
    return ModelResponse(result=[AIMessage(content="", tool_calls=[
        {"name": "ndt_action", "id": call_id, "args": {"action": action}}],
        additional_kwargs={"ndt_delivery_validated": True, "ndt_dispatch_scope": ctx.scope_key,
                           "ndt_public_composition": {call_id: descriptor}})])
