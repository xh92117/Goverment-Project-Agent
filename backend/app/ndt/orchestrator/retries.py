from uuid import uuid4

from app.ndt.json_utils import canonical_json_hash
from deerflow.runtime.runs.worker import FinalResponseError


def can_retry_review(ctx):
    return not ctx.review_retry and (ctx.lead.approval_middleware is None or ctx.lead.approval_middleware.can_additional_model_call())


async def retry_coordination(ctx, message, feedback):
    ledger = ctx.lead.research_run
    if ledger is not None and ledger.budget_policy_version is not None:
        scope = canonical_json_hash(["coordination_dispatch", sorted(goal.id for goal in ctx.goals)])
        if not ledger.reserve_recovery(scope, uuid4().hex):
            return None
        await ledger.persist_budget_reservation()
    elif ctx.dispatch_feedback:
        return None
    return ctx.retry("dispatch", message, feedback + ("\n" + ctx.coordination_feedback if ctx.coordination_feedback else ""))


def retry_review(ctx, message, accepted=None):
    issue = message.additional_kwargs.get("ndt_result_review_issue")
    marker = {"accepted": accepted.model_dump()} if accepted is not None else {"reason": issue} if issue else True
    return ctx.retry("review", message, marker)


async def fail_final_response(ctx):
    # The provider already returned. Validation failure must not discard
    # its known usage or settle the outer admission a second time.
    if ctx.lead.research_run is not None and ctx.lead.research_run.has_active_model_admission():
        await ctx.lead.research_run.settle_current_model_response(ctx.response)
    raise FinalResponseError("子任务交付已保留，但最终答复未通过核验。请接续最终回复，已完成工作不会重复执行。")
