"""Read old checkpoints once. A validated server contract always owns the goals."""
from dataclasses import dataclass

from langchain_core.messages import AIMessage

from app.ndt.delivery_goals import RouteGoal, UserGoal, assess_request, user_goals
from app.ndt.integrations import WEB_TOOL_NAMES
from app.ndt.orchestrator.state import dispatch_bindings
from app.ndt.task_contract import contract_goals


@dataclass(frozen=True)
class RestoredGoals:
    goals: tuple[UserGoal, ...]
    progress: dict | None
    unavailable: bool = False


def adapt_legacy_turn_state(messages, turn_id):
    """Project pre-graph signals only for the requested human turn."""
    state = {"ndt_turn_id": turn_id, "ndt_retry_counts": {}, "ndt_feedback": {}, "ndt_dispatches": {}}
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        data = message.additional_kwargs
        mark = data.get("ndt_goal_progress")
        if isinstance(mark, dict) and mark.get("turn") != turn_id:
            continue
        state["ndt_dispatches"].update(dispatch_bindings(message))
        if isinstance(mark, dict):
            state.setdefault("ndt_progress", mark)
            state.setdefault("ndt_intake_calls", []).extend(c["id"] for c in message.tool_calls)
        for stage, key in (("intake", "ndt_intake_retry"), ("dispatch", "ndt_route_retry"), ("review", "ndt_review_retry")):
            if data.get(key):
                state["ndt_retry_counts"][stage] = 1
                state["ndt_feedback"][stage] = data[key]
        if data.get("ndt_dispatch_feedback") or data.get("ndt_delivery_validated"):
            if data.get("ndt_dispatch_feedback"):
                state["ndt_feedback"]["dispatch"] = data["ndt_dispatch_feedback"]
            elif isinstance(state["ndt_feedback"].get("dispatch"), str):
                state["ndt_feedback"].pop("dispatch")
    return state


def recover_turn(state, turn, turn_id):
    if turn_id and state and state.get("ndt_turn_id") == turn_id:
        return state
    return adapt_legacy_turn_state(turn, turn_id)


async def restore_goals(*, contract, checkpoint, user_turn_id, turn, original_goal, active_inputs,
                        clarification_prompts, bind_registered_specimens, dispatch_scope, delegated_calls,
                        project_intake, tool_history, pending_plan, legacy=False):
    if contract is not None and contract["state"] == "ready":
        return RestoredGoals(contract_goals(contract["goals"]), {"turn": user_turn_id})
    progress = None if contract is not None else checkpoint.get("ndt_progress")
    if progress and checkpoint.get("ndt_goals") and checkpoint.get("ndt_turn_id") == user_turn_id:
        # These rows were already bound by a graph admission. Revalidate the
        # current project scope, never reclassify a checkpoint using new rules.
        saved_goals = contract_goals(checkpoint["ndt_goals"])
        if pinned := progress.get("registered_specimen_rows"):
            saved_goals = await bind_registered_specimens(saved_goals, pinned)
        return RestoredGoals(saved_goals, progress, unavailable=all(g.need == "unavailable" for g in saved_goals))
    # A new request has no server-issued work yet. The model supplies the
    # goal boundaries once, instead of splitting the same text twice.
    if not progress and (pending_plan or not tool_history and (project_intake or not legacy and not delegated_calls)):
        goals = (UserGoal("g1", original_goal),)
    else:
        goals = user_goals(original_goal)
        if progress or delegated_calls or tool_history:
            grouped_scope = dispatch_scope(goals)
            if not any(binding["scope"] == grouped_scope and key in delegated_calls
                       for key, binding in checkpoint.get("ndt_dispatches", {}).items()):
                # A pre-existing receipt uses the IDs assigned before this dispatch.
                goals = user_goals(original_goal, attach_delivery=False)
    if progress:
        try:
            saved = progress["goals"]
            pinned = progress.get("registered_specimen_rows")
            if pinned is not None and (not isinstance(pinned, dict) or any(
                not isinstance(key, str) or not isinstance(values, list)
                or any(not isinstance(value, str) for value in values) for key, values in pinned.items()
            )):
                raise ValueError("Saved project specimen scope has invalid fields")
            restored = assess_request(original_goal, [RouteGoal(task=g["text"], need=g["need"], reason=g.get("reason", ""),
                clarification_inputs=g.get("clarification_inputs", []), source_context=g.get("source_context", ""),
                output=g.get("output"), operation=g.get("operation"), required_rows=g.get("required_rows", []),
                context=g.get("context", []), depends_on=g.get("depends_on", []), outcome_basis=g.get("outcome_basis", ""),
                delivery_requirements=g.get("delivery_requirements", []), execution_methods=g.get("execution_methods", [])) for g in saved],
                supplements=active_inputs[1:], clarification_prompts=clarification_prompts, honor_registered_scope=pinned is not None)
            if [g.id for g in restored] != [g["id"] for g in saved]:
                raise ValueError("Saved goal identifiers do not match the original request")
            goals = await bind_registered_specimens(restored, pinned) if pinned is not None else restored
            if pinned is not None and all(g.need == "unavailable" for g in goals):
                return RestoredGoals(goals, progress, unavailable=True)
        except (KeyError, TypeError, ValueError):
            # Incomplete legacy progress cannot confer new authorizations.
            progress = None
    # Older checkpoints may have a worker assignment but no explicit intake. A
    # web-only assignment still needs reviewed sources in those conversations.
    if not progress and len(goals) == 1 and delegated_calls and all(
            set(c["args"]["action"].get("tools") or ()) & WEB_TOOL_NAMES for c in delegated_calls.values()):
        goals = (UserGoal("g1", goals[0].text, "public_source"),)
    return RestoredGoals(goals, progress)


def legacy_progress(ctx, assessed):
    """Only message-based clients need a second, legacy encoding of the goal rows."""
    return {"turn": ctx.user_turn_id,
            "goals": [{"id": g.id, "text": g.text, "need": g.need, "reason": g.reason,
                       **({"outcome_basis": g.outcome_basis} if g.outcome_basis else {}),
                       **({"input_refs": list(g.input_refs)} if g.input_refs else {}),
                       **({"delivery_target": g.delivery_target} if g.delivery_target else {}),
                       **({"clarification_inputs": list(g.clarification_inputs)} if g.clarification_inputs else {}),
                       **({"source_context": g.source_context} if g.source_context else {}),
                       **({"output": g.output, "operation": g.operation} if g.output or g.operation else {}),
                       **({"required_rows": list(original.required_rows)} if original.required_rows else {}),
                       **({"context": list(g.context)} if g.context else {}),
                       **({"delivery_requirements": [{"kind": kind, "text": text} for kind, text in g.delivery_requirements]}
                          if g.delivery_requirements else {}),
                       **({"execution_methods": list(g.execution_methods)} if g.execution_methods else {}),
                       **({"work_order": g.work_order} if g.work_order else {}),
                       **({"depends_on": [int(key[1:]) for key in g.depends_on]} if g.depends_on else {})}
                      for original, g in zip(assessed, ctx.goals, strict=True)]}


def legacy_result(ctx, response):
    """Expose the old message protocol only to callers without a graph checkpoint."""
    if not response.result or not isinstance(response.result[-1], AIMessage):
        return response
    msg = response.result[-1]
    data = dict(msg.additional_kwargs)
    if ctx.progress and (ctx.next_stage == "dispatch" or ctx.intake_ids) and not ctx.checkpoint.get("ndt_progress"):
        data["ndt_goal_progress"] = ctx.progress
    if ctx.next_stage == "intake":
        data["ndt_intake_retry"] = ctx.feedback["intake"]
    if ctx.next_stage == "review":
        data["ndt_review_retry"] = ctx.feedback["review"]
    if ctx.next_stage == "dispatch" and ctx.feedback.get("dispatch"):
        if ctx.feedback["dispatch"] is True:
            data["ndt_route_retry"] = True
        else:
            data["ndt_intake_retry"] = True
    if isinstance(ctx.feedback.get("dispatch"), str) and (ctx.next_stage or msg.tool_calls):
        data["ndt_dispatch_feedback"] = ctx.feedback["dispatch"]
    response.result[-1] = msg.model_copy(update={"additional_kwargs":data})
    return response
