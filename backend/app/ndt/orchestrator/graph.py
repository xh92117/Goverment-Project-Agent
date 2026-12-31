"""The lead graph owns stage transitions. Hooks only surround actual provider and tool work."""

import asyncio
from functools import partial

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import END, START, StateGraph, add_messages
from langgraph.prebuilt import ToolNode
from langgraph.runtime import Runtime
from langgraph.types import Command

from app.ndt.kb.handoff import project_lead_context_messages
from app.ndt.model_call import ServerResponse
from app.ndt.orchestrator.delivery import delivery, direct_answer, failed
from app.ndt.orchestrator.dispatch import dispatch
from app.ndt.orchestrator.intake import accept_route, clarification, prepare_intake, read_turn
from app.ndt.orchestrator.protocols import IntakeRouteDecision
from app.ndt.orchestrator.review import record_outputs, review
from app.ndt.orchestrator.state import NdtOrchestratorState, TurnContext
from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware


def _hooks(middleware, method):
    hooks = []
    for item in middleware:
        if getattr(type(item), method, None) is not getattr(AgentMiddleware, method, None):
            hooks.append(getattr(item, method))
        elif not method.startswith("awrap_") and getattr(type(item), method[1:], None) is not getattr(AgentMiddleware, method[1:], None):
            hooks.append(partial(asyncio.to_thread, getattr(item, method[1:])))
    return hooks


async def _apply(hooks, state, runtime):
    # Each hook sees the projected state. The reducer must still receive the actual
    # deltas, including any REMOVE_ALL_MESSAGES issued by evidence invalidation.
    view, update = dict(state), {}
    for hook in hooks:
        result = dict(await hook(view, runtime) or {})
        if messages := result.pop("messages", None):
            view["messages"] = add_messages(view.get("messages", []), messages)
            update.setdefault("messages", []).extend(messages)
        view.update(result)
        update.update(result)
        if update.get("jump_to"):
            break
    return update


def _wrap(hooks, handler):
    for hook in reversed(hooks):
        handler = partial(_call, hook, handler)
    return handler


async def _call(hook, handler, request):
    return await hook(request, handler)


async def _provider(request):
    model = request.model
    if request.tools:
        model = model.bind_tools(request.tools, tool_choice=request.tool_choice, **request.model_settings)
    messages = [request.system_message, *request.messages] if request.system_message else request.messages
    message = await model.ainvoke(messages, **request.model_settings)
    if message.additional_kwargs:
        message = message.model_copy(update={"additional_kwargs": {
            key: value for key, value in message.additional_kwargs.items()
            if key in {"reasoning_content", "refusal", "reasoning", "tool_calls"}}})
    return ModelResponse(result=[message])


async def _reserve(run, request):
    if run is None:
        return await _provider(request)
    purpose = "work"
    if run.budget_policy_version is not None and (run.closing["started"] or not run.can_continue_work()):
        run.begin_closing()
        if request.tool_choice == "research_review":
            purpose = "final_review"
        elif request.tool_choice == "submit_delivery":
            purpose = "final_delivery"
        else:
            return ServerResponse(result=failed("本次执行预算已用尽，已保留已完成的工作。").result)
    attempt = run.reserve_model_attempt(lead=True, purpose=purpose)
    if attempt is None:
        return ServerResponse(result=failed("本次执行预算已用尽。").result)
    return await run.invoke_reserved(attempt, lambda: _provider(request))


async def _intake(ctx):
    await prepare_intake(ctx)
    response = await ctx.invoke(ctx.request)
    if isinstance(response, ServerResponse):
        return response
    ctx.message = response.result[-1]
    if result := await accept_route(ctx):
        return result
    if ctx.clarification:
        ctx.next_stage = "clarify"
        return clarification(ctx)
    call = ctx.message.tool_calls[0]
    ctx.next_stage = "dispatch" if ctx.dispatch_decision else "direct_answer"
    ctx.progress = {**(ctx.progress or {}), "turn": ctx.user_turn_id}
    if ctx.dispatch_decision or ctx.direct:
        ctx.progress["route"] = call
    if ctx.adoption:
        plan, selection = ctx.adoption
        ctx.progress["adoption"] = [plan.plan_id, plan.revision, selection]
    return ModelResponse(result=[AIMessage(content="", id=ctx.message.id, usage_metadata=ctx.message.usage_metadata)])


async def _restore_route(ctx):
    progress = ctx.progress or {}
    if call := progress.pop("route", None):
        ctx.message = AIMessage(content="", tool_calls=[call])
        decision = IntakeRouteDecision.model_validate(call["args"])
        if decision.mode == "direct_answer":
            ctx.direct = ctx.goals[0], decision.answer
        else:
            ctx.dispatch_decision = decision
        if adoption := progress.pop("adoption", None):
            plan = await ctx.plan_store.read(adoption[0])
            if plan.revision != adoption[1]:
                raise ValueError("Plan revision changed after intake")
            ctx.adoption = plan, adoption[2]


def _clarify(state):
    request = state["messages"][-1]
    if not isinstance(request, AIMessage) or len(request.tool_calls) != 1 or request.tool_calls[0]["name"] != "ask_clarification":
        return Command(update={"messages": failed().result}, goto="done")
    return Command(update={"ndt_stage": "clarify", "ndt_continue": False}, goto="tools")


def _entry(state):
    last = state["messages"][-1]
    if isinstance(last, HumanMessage) and not last.name and last.id != state.get("ndt_turn_id"):
        return "intake"
    if state.get("ndt_continue"):
        return state["ndt_stage"]
    if isinstance(last, ToolMessage):
        return "review"
    return "intake"


def build_ndt_orchestrator(*, model, tools, middleware=(), system_prompt=None, checkpointer=None,
                           interrupt_before=None, interrupt_after=None, **services):
    graph = StateGraph(NdtOrchestratorState)
    run = services.get("research_run")
    approval = services.get("approval_middleware")
    registered = [*tools]
    if run:
        registered.extend([run.review_tool(), run.extension_tool()])
    invoke = _wrap(_hooks(middleware, "awrap_model_call"), partial(_reserve, run))
    tool_hooks = _hooks(middleware, "awrap_tool_call")
    stages = {"intake": _intake, "dispatch": dispatch, "direct_answer": direct_answer,
              "review": review, "delivery": delivery}

    async def tools_wrapper(request, handler):
        if request.tool_call["name"] == "ask_clarification":
            return ClarificationMiddleware()._handle_clarification(request)
        return await _wrap(tool_hooks, handler)(request)

    def context(state, runtime, send):
        req = ModelRequest(model=model, messages=state["messages"], tools=tools, state=state, runtime=runtime,
            system_message=SystemMessage(content=system_prompt) if system_prompt else None, model_settings={"stream": False})
        return TurnContext(req, send, **services)

    async def start(state, runtime: Runtime):
        if isinstance(runtime.context, dict):
            runtime.context.setdefault("__research_stream_guard", {}).update(suppress=True, redact_response=True)
        result = await _apply(_hooks(middleware, "abefore_agent"), state, runtime)
        if result.pop("jump_to", None) == "end":
            return Command(update=result, goto="done")
        return Command(update=result, goto="model")

    async def before(state, runtime: Runtime):
        result = await _apply(_hooks(middleware, "abefore_model"), state, runtime)
        target = "done" if result.pop("jump_to", None) == "end" else _entry(state)
        if approval and target != "done":
            handoff = approval._single_step_handoff()
            if approval.control.state.get("delivery_only") or handoff == "submit_delivery":
                target = "delivery"
            elif handoff == "research_review":
                target = "review"
        return Command(update=result, goto=target)

    async def step(state, runtime: Runtime, *, name):
        extra = {}
        async def send(req):
            refs = approval.control.result_refs if approval else None
            projected = project_lead_context_messages(req.messages, result_refs=refs)
            response = await invoke(req.override(messages=projected))
            if isinstance(response, ExtendedModelResponse):
                extra.update(response.command.update or {})
                if "messages" in extra:
                    return ServerResponse(result=response.model_response.result)
                response = response.model_response
            if approval and approval.control.task_contract is not None:
                await _audit(approval.control, response)
            return response

        ctx = context(state, runtime, send)
        result = await read_turn(ctx)
        if not result:
            if name == "intake" and not ctx.intake:
                ctx.next_stage = "review" if ctx.tool_history else "dispatch"
            else:
                if name in {"direct_answer", "dispatch"}:
                    await _restore_route(ctx)
                result = await stages[name](ctx)
        if "messages" in extra:
            return Command(update=extra, goto="done")
        if not result and not ctx.next_stage:
            result = failed()
        reply = result.result[-1] if result and result.result else None
        calls = reply.tool_calls if isinstance(reply, AIMessage) else []
        if calls:
            ctx.record_dispatch(reply)
            if calls[0]["name"] == "ask_clarification":
                ctx.next_stage = "clarify"
        stage = ctx.next_stage or (name if calls else "done")
        update = {**ctx.snapshot(stage, resume=bool(ctx.next_stage)), **extra}
        if result:
            update["messages"] = result.result
        if ctx.next_stage:
            target = stage if stage == "clarify" or ctx.direct or ctx.dispatch_decision else "model"
        else:
            target = "tools" if calls else "done"
        if reply is not None:
            after = await _apply(_hooks(reversed(middleware), "aafter_model"),
                {**state, **update, "messages": add_messages(state["messages"], update["messages"])}, runtime)
            if after.pop("jump_to", None) == "end":
                target = "done"
            if deltas := after.pop("messages", None):
                update["messages"] = [*update["messages"], *deltas]
                # Only a removed tool call invalidates the route. Usage hooks also re-emit empty intake messages.
                if calls and isinstance(deltas[-1], AIMessage) and not deltas[-1].tool_calls:
                    target = "done"
            update.update(after)
        return Command(update=update, goto=target)

    async def record(state, runtime: Runtime):
        if isinstance(state["messages"][-1], AIMessage):
            return Command(goto="done")
        ctx = context(state, runtime, invoke)
        stopped = await read_turn(ctx)
        start = len(state["messages"])
        while start and isinstance(state["messages"][start - 1], ToolMessage):
            start -= 1
        if not stopped:
            stopped = await record_outputs(ctx, state["messages"][start:], authenticated=True)
        if stopped:
            return Command(update={**ctx.snapshot("done"), "messages": stopped.result}, goto="done")
        return Command(update=ctx.snapshot("review", resume=True), goto="model")

    async def finish(state, runtime: Runtime):
        update = await _apply(_hooks(reversed(middleware), "aafter_agent"), state, runtime)
        update.pop("jump_to", None)
        return {**update, "ndt_stage": "done", "ndt_continue": False}

    graph.add_node("start", start, destinations=("model", "done"))
    graph.add_node("model", before, destinations=(*stages, "done"))
    for name in stages:
        graph.add_node(name, partial(step, name=name), destinations=("tools", "model", "done", "dispatch", "direct_answer", "clarify"))
    graph.add_node("clarify", _clarify, destinations=("tools", "done"))
    graph.add_node("tools", ToolNode(registered, awrap_tool_call=tools_wrapper))
    graph.add_node("record", record, destinations=("model", "done"))
    graph.add_node("done", finish)
    graph.add_edge(START, "start")
    graph.add_edge("tools", "record")
    graph.add_edge("done", END)
    return graph.compile(checkpointer=checkpointer, interrupt_before=interrupt_before, interrupt_after=interrupt_after, name="ndt_orchestration")


async def _audit(controller, result):
    declarations = [{"kind": "public_model_arguments", "call_id": call.get("id"),
        "tool": call["name"], "arguments": call.get("args", {})}
        for reply in result.result if isinstance(reply, AIMessage) for call in reply.tool_calls
        if call.get("name") in {"route_request", "submit_delivery"}]
    if declarations:
        with controller.state_lock:
            controller.state.setdefault("coordination_audit", []).extend(declarations)
        await controller.persist()
