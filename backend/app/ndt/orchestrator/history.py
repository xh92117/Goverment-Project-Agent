"""Read old checkpoints once. A validated server contract always owns the goals."""

import json
from dataclasses import asdict, dataclass
from uuid import uuid4

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.ndt.tool_protocol import action_of, dispatch_call
from deerflow.tools.ndt_protocol import LEAD_MESSAGES
from app.ndt.delegation import delegation_effect_unknown
from app.ndt.delivery_goals import _PLAN_ID, RouteGoal, UserGoal, assess_request, clause_goals, worker_scope
from app.ndt.document_previews import ReportPreviewSource
from app.ndt.integrations import WEB_TOOL_NAMES
from app.ndt.json_utils import canonical_json_hash
from app.ndt.message_inspect import _is_public_standards_lookup, _public_standards_replies
from app.ndt.model_call import ServerResponse, select_tools
from app.ndt.orchestrator.protocols import LEAD_DELIVERY_TOOL, LEAD_REVIEW_TOOL, LEGACY_PLAN_REVIEW_TOOL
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


async def restore_goals(*, contract, checkpoint, user_turn_id, original_goal, active_inputs,
                        clarification_prompts, bind_registered_specimens, delegated_calls):
    if contract is not None and contract["state"] == "ready":
        return RestoredGoals(contract_goals(contract["goals"]), dict(checkpoint.get("ndt_progress") or {"turn": user_turn_id}))
    progress = None if contract is not None else dict(checkpoint.get("ndt_progress") or {}) or None
    if progress and checkpoint.get("ndt_goals") and checkpoint.get("ndt_turn_id") == user_turn_id:
        # These rows were already bound by a graph admission. Revalidate the
        # current project scope, never reclassify a checkpoint using new rules.
        saved_goals = contract_goals(checkpoint["ndt_goals"])
        if pinned := progress.get("registered_specimen_rows"):
            saved_goals = await bind_registered_specimens(saved_goals, pinned)
        return RestoredGoals(saved_goals, progress, unavailable=all(g.need == "unavailable" for g in saved_goals))
    goals = (UserGoal("g1", original_goal),)
    if progress:
        try:
            saved = json.loads(json.dumps(progress["goals"]))
            pinned = progress.get("registered_specimen_rows")
            if pinned is not None and (not isinstance(pinned, dict) or any(
                not isinstance(key, str) or not isinstance(values, list)
                or any(not isinstance(value, str) for value in values) for key, values in pinned.items()
            )):
                raise ValueError("Saved project specimen scope has invalid fields")
            routes = [RouteGoal(task=g["text"], need=g["need"], reason=g.get("reason", ""),
                clarification_inputs=g.get("clarification_inputs", []), source_context=g.get("source_context", ""),
                output=g.get("output"), operation=g.get("operation"), required_rows=g.get("required_rows", []),
                work_order=g.get("work_order"), input_refs=g.get("input_refs", []), delivery_target=g.get("delivery_target"),
                context=g.get("context", []), depends_on=g.get("depends_on", []), outcome_basis=g.get("outcome_basis", ""),
                constraints=g.get("constraints") or ({"location": ["page", "edition"]} if g.get("need") == "standard"
                    and any(r.get("kind") == "citation" for r in g.get("delivery_requirements", [])) else {}),
                delivery_requirements=g.get("delivery_requirements", []), execution_methods=g.get("execution_methods", [])) for g in saved]
            restored = assess_request(original_goal, routes, require_coverage=False,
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
            set(action_of(c).get("tools") or ()) & WEB_TOOL_NAMES for c in delegated_calls.values()):
        goals = (UserGoal("g1", goals[0].text, "public_source"),)
    return RestoredGoals(goals, progress)


async def replay_handoffs(ctx, handoffs=None):
    """Bootstrap only a pre-graph turn. A stored action receipt must match the exact tool result."""
    if not ctx.delegated_calls or ctx.checkpoint is ctx.request.state or not (ctx.control or handoffs):
        return
    from app.ndt.orchestrator.review import record_outputs

    trusted = [m for m in ctx.turn if isinstance(m, ToolMessage) and m.tool_call_id in ctx.delegated_calls and
               (ctx.control or handoffs.get((ctx.user_turn_id, m.tool_call_id)) == (
                   canonical_json_hash(ctx.delegated_calls[m.tool_call_id]["args"]), canonical_json_hash(m.content)))]
    if trusted and not ctx.progress and not ctx.task_contract and len(ctx.goals) == 1:
        from app.ndt.orchestrator.intake import resolve_scope

        # No route was saved. Recover evidence requirements from the original
        # identifiers and tool records, never from a provider's proposed answer.
        orders = [action_of(ctx.delegated_calls[m.tool_call_id]) for m in trusted]
        standard = expert = any(order.get("expert") == "ndt-standards-expert" for order in orders)
        public = False
        if handoffs:
            for message in trusted:
                try:
                    data = json.loads(message.content).get("data") or {}
                    public |= bool(data.get("research"))
                    standard |= bool(data.get("knowledge_evidence"))
                except (AttributeError, TypeError, ValueError):
                    continue
        if public and ctx.web_search_enabled and not standard:
            ctx.goals = (UserGoal("g1", ctx.original_goal, "public_source"),)
        elif standard or clause_goals(ctx.original_goal):
            location = {"location": ["page", "edition"]} if expert else {}
            ctx.goals = (UserGoal("g1", ctx.original_goal, "standard", constraints=location),)
        resolve_scope(ctx)
    reply = await record_outputs(ctx, trusted, authenticated=not ctx.control)
    if reply or ctx.queue or ctx.outcomes or not trusted or ctx.control and ctx.control.state.get("delivery_only"):
        return reply
    # An empty legacy plan or a rejected read has nothing to deliver. Keep
    # retry accounting and repeated-call suppression in the existing middleware.
    last = trusted[-1]
    if last.tool_call_id not in ctx.bound_calls:
        return
    action = action_of(ctx.delegated_calls[last.tool_call_id])
    try:
        result = json.loads(last.content)
    except (TypeError, ValueError):
        return
    if not isinstance(result, dict) or delegation_effect_unknown(result):
        return
    if ((ctx.progress or {}).get("plans") or action.get("operation") == "delegate_temporary"
            and not action.get("write_operations") and not action.get("tools")
            and (result.get("state") == "failed" or result.get("reason") == "repeated_tool_failure")):
        ctx.dispatch_feedback = "上次操作未取得可交付的结果。仅在已授权范围内更换核验步骤。"



class HistoricalTurnAdapter(AgentMiddleware):
    """Translate old tool names and message marks at the replay edge."""
    def __init__(self, research_run=None, operations=None, *, mode="general", approval_middleware=None, web_search_enabled=False,
                 knowledge_handoffs=None, plan_store=None, delegation_enabled=True, project_intake=False,
                 preview_source: ReportPreviewSource | None = None, standard_web_available=True):
        self.research_run = research_run or (approval_middleware.control.research if approval_middleware else None)
        self.operations = operations
        self.delegation_enabled = delegation_enabled
        self.project_intake = project_intake and delegation_enabled
        self.mode = mode
        self.approval_middleware = approval_middleware
        self.web_search_enabled = web_search_enabled
        self.standard_web_available = standard_web_available
        self.knowledge_handoffs = knowledge_handoffs
        self.preview_source = preview_source
        self.plan_store = plan_store if plan_store is not None else getattr(operations, "plan_store", None)
        self.handoffs = {}

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        if call["name"] in WEB_TOOL_NAMES | {"research_progress", "memory_search", "memory_get"} or _is_public_standards_lookup(call):
            return ToolMessage(name=call["name"], tool_call_id=call["id"], status="error",
                content="此操作由获准的子智能体执行。请委派所需查询，并依据子智能体回执交付。")
        result = await handler(request)
        if self.approval_middleware is None and isinstance(result, ToolMessage) and result.name == call["name"] in LEAD_MESSAGES:
            user = next((message for message in reversed(request.state.get("messages", []))
                         if isinstance(message, HumanMessage) and not message.name), None)
            if user is not None and user.id and result.tool_call_id == call["id"]:
                self.handoffs[user.id, call["id"]] = (
                    canonical_json_hash(call.get("args") or {}), canonical_json_hash(result.content))
        return result

    @staticmethod
    def intake_request(request, project):
        choices = {"ask_clarification"} if project else {"ask_clarification", *LEAD_MESSAGES}
        return select_tools(request, tools=[LEAD_DELIVERY_TOOL, *(t for t in request.tools if t.name in choices)],
            tool_choice="required", messages=[*request.messages, HumanMessage(name="goal_intake",
            content="按用户原文用 ndt_delivery 提交 kind=route 和 routes。标明独立目标、所需来源、交付和依赖。")])

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state, runtime):
        messages = state.get("messages") or []
        if messages and isinstance(messages[-1], AIMessage) and not messages[-1].tool_calls and (
                messages[-1].additional_kwargs.get("ndt_route_retry") or messages[-1].additional_kwargs.get("ndt_goal_progress")
                or messages[-1].additional_kwargs.get("ndt_intake_retry") or messages[-1].additional_kwargs.get("ndt_review_retry")):
            return {"jump_to": "model"}
        return None

    async def awrap_model_call(self, request, handler):
        from app.ndt.orchestrator.delivery import delivery, failed
        from app.ndt.orchestrator.dispatch import accept_dispatch, dispatch
        from app.ndt.orchestrator.intake import accept_route, clarification, read_turn
        from app.ndt.orchestrator.protocols import ROUTE_TOOL
        from app.ndt.orchestrator.review import review
        from app.ndt.orchestrator.state import TurnContext

        context = getattr(request.runtime, "context", None)
        if isinstance(context, dict) and isinstance(context.get("__research_stream_guard"), dict):
            context["__research_stream_guard"].update(suppress=True, redact_response=True)

        async def invoke(req):
            result = await handler(req.override(model_settings={**req.model_settings, "stream": False}))
            for msg in result.result:
                if isinstance(msg, AIMessage):
                    # The old KnowledgeReviewMiddleware signs off only after checking the manifest, all pages and current permissions.
                    if not self.knowledge_handoffs:
                        available = getattr(result, "_verified_knowledge_calls", ())
                        for branch in ctx.branches():
                            if branch["state"] == "pending" and not branch["research"] and branch["call_id"] in available:
                                branch["state"] = "completed"
                    msg.additional_kwargs = {k: v for k, v in msg.additional_kwargs.items()
                                             if not k.startswith("ndt_") and k != "__ndt_server_short_circuit"}
            return result

        if not request.state.get("messages"):
            request = request.override(state={**request.state, "messages": request.messages})
        ctx = TurnContext(request, invoke, **{k: v for k, v in vars(self).items() if k in TurnContext.__annotations__},
            delivery_tool=LEAD_REVIEW_TOOL, plan_tool=LEGACY_PLAN_REVIEW_TOOL)
        if reply := await read_turn(ctx):
            return reply
        if ctx.intake and ctx.user_index and ctx.action_available and ctx.plan_store and not ctx.task_contract:
            last = request.messages[ctx.user_index - 1]
            plan_id = last.additional_kwargs.get("ndt_plan_review_pending") if isinstance(last, AIMessage) else None
            if plan_id and _PLAN_ID.findall(worker_scope(ctx.latest_text)) == [plan_id]:
                saved = await ctx.plan_store.read(plan_id)
                uid = uuid4().hex
                action = {"operation": "plan", "inspect_plan_id": plan_id, "expected_revision": saved.revision}
                return ModelResponse(result=[AIMessage(content="", tool_calls=[dispatch_call(ctx, action, uid)],
                    additional_kwargs={"ndt_dispatch_scope": ctx.scope_key,
                        "ndt_plan_takeovers": {uid: {"plan_id": plan_id, "goal_id": "g1", "selection": "id"}}})])
        if not ctx.action_available and _public_standards_replies(request.messages):
            return ServerResponse(result=failed("已有检索记录尚未经过子任务交付和主审，本轮没有可交付的条款结论。").result)
        if not ctx.control and (reply := await replay_handoffs(ctx, self.handoffs)):
            return reply
        if ctx.intake:
            ctx.response = await invoke(self.intake_request(request, ctx.project_intake))
            if isinstance(ctx.response, ServerResponse):
                return ctx.response
            if not isinstance(ctx.response, ModelResponse) or not ctx.response.result or not isinstance(ctx.response.result[-1], AIMessage):
                return failed()
            ctx.message = ctx.response.result[-1]
            calls = ctx.message.tool_calls
            if len(calls) == 1 and calls[0]["name"] == LEAD_DELIVERY_TOOL.name and calls[0]["args"].get("kind") == "route":
                call = {**calls[0], "name": ROUTE_TOOL.name, "args": {"mode": "delegate", "goals": calls[0]["args"].get("routes", [])}}
                if "context" in calls[0]["args"]:
                    call["args"]["context"] = calls[0]["args"]["context"]
                ctx.message = ctx.message.model_copy(update={"tool_calls": [call]})
                calls = [call]
            if len(calls) == 1 and calls[0]["name"] == ROUTE_TOOL.name:
                reply = await accept_route(ctx)
                if ctx.clarification:
                    return clarification(ctx)
                if ctx.dispatch_decision:
                    ctx.progress = legacy_progress(ctx)
                    reply = await dispatch(ctx)
            elif ctx.project_intake and not any(c["name"] == "ask_clarification" for c in calls):
                reply = ctx.retry("intake", ctx.message)
            else:
                reply = await accept_dispatch(ctx)
                if not reply and calls:
                    reply = ctx.retry("intake", ctx.message)
        elif ctx.queue or ctx.tool_history:
            reply = await review(ctx)
            if not reply and ctx.next_stage:
                stage, ctx.next_stage = ctx.next_stage, None
                reply = await dispatch(ctx) if stage == "dispatch" else await delivery(ctx)
        else:
            reply = await dispatch(ctx)
        return legacy_result(ctx, reply or failed())


FormalDraftDelegationMiddleware = HistoricalTurnAdapter


def legacy_progress(ctx):
    """Serialize just the goal declaration and the project's separately pinned rows."""
    rows = []
    for goal in ctx.goals:
        row = {key: value for key, value in asdict(goal).items() if (value or key == "reason") and key not in
               {"registered_specimen_scope", "worker_context", "delivery_requirements", "depends_on"}}
        if goal.registered_specimen_scope:
            row.pop("required_rows", None)
        if goal.depends_on:
            row["depends_on"] = [int(key[1:]) for key in goal.depends_on]
        if goal.delivery_requirements:
            row["delivery_requirements"] = [{"kind": kind, "text": text} for kind, text in goal.delivery_requirements]
        rows.append(row)
    return {**ctx.progress, "goals": json.loads(json.dumps(rows))}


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
