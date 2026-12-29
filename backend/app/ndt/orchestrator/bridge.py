import asyncio
import json

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import ExtendedModelResponse, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.types import Command
from pydantic import ValidationError

from app.ndt.document_previews import ReportPreviewSource
from app.ndt.integrations import WEB_TOOL_NAMES
from app.ndt.json_utils import canonical_json_hash
from app.ndt.message_inspect import _is_public_standards_lookup
from app.ndt.model_call import ServerResponse, locked_tool, select_tools
from app.ndt.orchestrator.graph import admission_graph
from app.ndt.orchestrator.history import legacy_result
from app.ndt.orchestrator.inputs import _NO_PUBLISH
from app.ndt.orchestrator.plans import _PLAN_CLARIFICATION, _PLAN_REVIEW_PENDING
from app.ndt.orchestrator.protocols import LEAD_DELIVERY_TOOL, LEAD_REVIEW_TOOL, LEGACY_PLAN_REVIEW_TOOL, PLAN_SEMANTIC_REVIEW_TOOL, ROUTE_TOOL, SUBMIT_TOOL, IntakeRouteDecision, LeadDelivery
from app.ndt.orchestrator.state import NdtOrchestratorState, TurnContext
from app.ndt.report_sources import analysis_report_plan


class OrchestrationBridge(AgentMiddleware):
    """Bind the lead's dispatches and reviewed deliverables to the current user's goals."""

    def __init__(self, research_run=None, operations=None, *, mode="general", approval_middleware=None, web_search_enabled=False,
                 knowledge_handoffs=None, plan_store=None, delegation_enabled=True, project_intake=False,
                 preview_source: ReportPreviewSource | None = None, standard_web_available=True):
        self.research_run = research_run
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

    legacy = False
    route_tool = ROUTE_TOOL
    delivery_tool = SUBMIT_TOOL
    plan_tool = PLAN_SEMANTIC_REVIEW_TOOL

    @staticmethod
    def decode_route(arguments):
        return IntakeRouteDecision.model_validate(arguments)

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state, runtime):
        if state.get("ndt_continue"):
            return {"jump_to": "model", "ndt_continue": False}
        return None

    async def _trusted_handoff(self, user, call, message):
        arguments_hash = canonical_json_hash(call.get("args") or {})
        if self.approval_middleware is None:
            return self.handoffs.get((user.id, call["id"])) == (
                arguments_hash, canonical_json_hash(message.content))
        control = self.approval_middleware.control
        call_id = canonical_json_hash([control.store.run_id, "lead", call["id"]])
        saved = await control.store.receipt(call_id)
        return bool(saved and saved["state"] == "completed"
                    and saved["arguments_hash"] == arguments_hash
                    and (saved["response"] or {}).get("name") == message.name
                    and saved["response"].get("tool_call_id") == message.tool_call_id
                    and saved["response"].get("content") == message.content)

    async def _inspection_report_action(self, goal, route, supplements, user_text, *, stage_goals=None):
        allow_publication = not _NO_PUBLISH.search(user_text)
        if route.analysis_from_conversation:
            action = await analysis_report_plan(self.operations, goal, supplements, allow_publication=allow_publication)
            if action is not None:
                return action, None
            gap = ("请指定本会话中已读取且可以用于报告的分析结果。" if allow_publication
                   else "本轮没有找到可直接引用的已发布分析结果。请指定当前会话可用的已发布结果。")
            return None, gap
        use_publication = route.inspection_path == "published_result"
        project_data = route.inspection_path == "project_data"
        if use_publication or (project_data and self.operations.conversation_inputs is None):
            action = await analysis_report_plan(self.operations, goal, supplements, project_published=True, allow_publication=False)
            if action is not None:
                return action, None
            if use_publication or await self.operations.datasets.projects.list_published_results(self.operations.project_id):
                return None, "请指定当前项目要用于报告的已发布结果。"
        if route.inspection_path is None:
            return None, None
        if not allow_publication:
            return None, "当前请求禁止发布新结果。请指定可用于报告的已发布结果。"

        from app.ndt.inspection_inputs import resolve_inspection_inputs
        from app.ndt.inspection_workflow import inspection_report_plan

        version = route.source_plan_version_id
        if version and version not in goal.text:
            raise ValueError("已有方案版本必须来自用户明确提供的版本编号。")
        inputs = await resolve_inspection_inputs(self.operations, plan_version_id=version)
        if inputs["blocked"]:
            return None, inputs["blocked"]
        action = inspection_report_plan(goal, inputs, include_plan=route.inspection_path == "full_inspection",
                                        supplements=supplements, stage_goals=stage_goals)
        return action, None if action else "本次报告所需的项目输入无法确定。"

    async def _finish_report_branches(self, request, handler, delivery, other_nodes, instructions, compose,
                                      *, result_references=None, goals=()):
        from app.ndt.report_review import report_review_deferred, review_report_handoff

        other_calls = {key for key, _ in other_nodes}
        may_review = delivery["status"] == "passed"
        report = (report_review_deferred(delivery) if may_review else
            AIMessage(content=delivery["summary"], additional_kwargs={"report_delivery_gated": True,
                "ndt_report_recovery_stopped": True, "report_recovery": delivery["recovery"]}))
        if locked_tool(request):
            return ServerResponse(result=[await compose(report, None, set())])
        if not other_calls:
            if may_review:
                reviewed = await review_report_handoff(request, handler, self.operations, delivery,
                    research_run=self.research_run, approval_middleware=self.approval_middleware)
                report = reviewed.result[-1]
            return ModelResponse(result=[await compose(report, None, set())])

        # Keep tool-message pairing and accepted siblings, but take the report
        # body out of the model view. Its verdict is delivered by the server.
        messages = []
        evidence_by_call = {}
        for message in request.messages:
            if isinstance(message, ToolMessage) and message.name == "ndt_action":
                if message.tool_call_id not in other_calls:
                    payload = {"state": "excluded", "data": {"message": "该分支未纳入本次其他事项的交付。"}}
                else:
                    payload = json.loads(message.content)
                    data = payload.get("data") or {}
                    if "nodes" in data:
                        data["nodes"] = [node for node in data["nodes"] if node.get("state") == "completed"
                                         and (message.tool_call_id, node.get("node_id")) in other_nodes]
                        data.pop("answer", None)
                        data.pop("summary", None)
                    values = [data, *((node.get("data") or {}) for node in data.get("nodes", []))]
                    evidence_by_call[message.tool_call_id] = [value["knowledge_evidence"] for value in values
                        if (value.get("knowledge_evidence") or {}).get("schema_version") == "ndt-knowledge-handoff-v2"]
                message = message.model_copy(update={"content": json.dumps(payload, ensure_ascii=False)})
            messages.append(message)
        handoff_keys = {(packet.get("handoff_id"), packet.get("manifest_sha256"))
                        for packets in evidence_by_call.values() for packet in packets
                        if packet.get("handoff_id") and packet.get("manifest_sha256")}
        for index, message in enumerate(messages):
            if isinstance(message, ToolMessage) and message.name == "read_knowledge_handoff":
                try:
                    page = json.loads(message.content)
                except (ValueError, TypeError):
                    page = {}
                if not isinstance(page, dict) or (page.get("handoff_id"), page.get("manifest_sha256")) not in handoff_keys:
                    messages[index] = message.model_copy(update={"content": '{"status":"excluded","sources":[]}'})
        messages.append(HumanMessage(name="report_parallel_delivery", content=
            "报告及其复核结果由服务端单独交付。只处理原问题的其他事项，核对各分支的结果与缺口。"
            "用当前交付工具提交 kind=professional 和逐项目标的 goal_results。每项填写 goal_id、answer、status；"
            "接受或部分接受时 source_call_ids 只引用该目标所列的委派回执，退回或缺少依据时填写 gap。\n"
            + json.dumps(instructions, ensure_ascii=False)))
        handoff_reads = [tool for tool in request.tools if getattr(tool, "name", None) == "read_knowledge_handoff"]
        control = self.approval_middleware.control if self.approval_middleware is not None else None
        refs = {key: value for key, value in (result_references or {}).items() if key in other_calls}
        if refs and control is not None and control.result_refs is not None:
            from app.ndt.contract_delivery import result_review_context
            messages.append(HumanMessage(name="result_review", content=await result_review_context(control, refs)))
            handoff_reads.append(control.result_refs.reader_tool())
        combine_request = select_tools(request, messages=messages, tools=[self.delivery_tool, *handoff_reads],
            tool_choice="required" if refs else self.delivery_tool.name,
            model_settings={**request.model_settings, "stream": False})

        response = await handler(combine_request)
        if isinstance(response, ServerResponse):
            return ServerResponse(result=[await compose(report, None, set())])
        reply = response.result[-1] if response.result else None
        accepted = None
        unavailable = set()
        if isinstance(reply, AIMessage) and len(reply.tool_calls) == 1 and not reply.invalid_tool_calls:
            call = reply.tool_calls[0]
            if call["name"] in {tool.name for tool in handoff_reads}:
                return ModelResponse(result=[reply.model_copy(update={"content": ""})])
            try:
                declaration = self.delivery_tool.args_schema.model_validate(call["args"])
                if declaration.goal_results:
                    declaration = declaration.model_copy(update={"source_call_ids": list(dict.fromkeys(
                        key for row in declaration.goal_results for key in row.source_call_ids))})
                unavailable = set(reply.additional_kwargs.get("knowledge_unavailable_call_ids", []))
                if call["name"] == self.delivery_tool.name and declaration.kind == "professional" and declaration.goal_results:
                    if refs:
                        from app.ndt.contract_delivery import resolve_result_review
                        ids = [row.goal_id for row in declaration.goal_results]
                        if len(ids) != len(set(ids)) or set(ids) - {goal.id for goal in goals}:
                            raise ValueError("Companion review refers to unexpected outcomes")
                        declaration = await resolve_result_review(control, declaration, refs, goals)
                    accepted = declaration
            except (ValidationError, ValueError):
                pass

        ledger = self.research_run
        approval = self.approval_middleware
        if may_review and ledger is not None and ledger.has_active_model_admission():
            await ledger.settle_current_model_response(response)
        if may_review and (approval is None or approval.can_additional_model_call()):
            reviewed = await review_report_handoff(request, handler, self.operations, delivery,
                research_run=ledger, approval_middleware=approval, additional_call=True)
            report = reviewed.result[-1]
        elif not may_review and isinstance(reply, AIMessage):
            report = report.model_copy(update={"usage_metadata": reply.usage_metadata})
        if accepted is not None and self.knowledge_handoffs is not None:
            for call_id in set(accepted.source_call_ids) & other_calls - unavailable:
                try:
                    for packet in evidence_by_call.get(call_id, []):
                        if not await asyncio.to_thread(self.knowledge_handoffs.verify_complete, packet):
                            unavailable.add(call_id)
                            break
                except (ValueError, KeyError, PermissionError):
                    unavailable.add(call_id)
        return ModelResponse(result=[await compose(report, accepted, unavailable)])

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        if call["name"] in WEB_TOOL_NAMES | {"research_progress", "memory_search", "memory_get"} or _is_public_standards_lookup(call):
            return ToolMessage(name=call["name"], tool_call_id=call["id"], status="error",
                content="此操作由获准的子智能体执行。请委派所需查询，并依据子智能体回执交付。")
        result = await handler(request)
        if self.approval_middleware is None and isinstance(result, ToolMessage) and result.name == call["name"] == "ndt_action":
            user = next((message for message in reversed(request.state.get("messages", []))
                         if isinstance(message, HumanMessage) and not message.name), None)
            if user is not None and user.id and result.tool_call_id == call["id"]:
                self.handoffs[user.id, call["id"]] = (
                    canonical_json_hash(call.get("args") or {}), canonical_json_hash(result.content))
        return result

    async def awrap_model_call(self, request, handler):
        invoked = False

        async def invoke(req):
            nonlocal invoked
            context = getattr(req.runtime, "context", None)
            guard = context.get("__research_stream_guard") if isinstance(context, dict) else None
            # Raw tool arguments must never reach a subscriber.
            stream = (not self.legacy and req.tool_choice == self.delivery_tool.name
                      and isinstance(guard, dict) and guard.get("redact_response") is True)
            result = await handler(req.override(model_settings={**req.model_settings, "stream": stream}))
            if isinstance(result, ServerResponse):
                return result
            invoked = True
            controller = self.approval_middleware.control if self.approval_middleware is not None else None
            if controller is not None and controller.task_contract is not None:
                declarations = [{"kind": "public_model_arguments", "call_id": call.get("id"),
                    "tool": call["name"], "arguments": call.get("args", {})}
                    for reply in result.result if isinstance(reply, AIMessage) for call in reply.tool_calls
                    if call.get("name") in {self.route_tool.name, self.delivery_tool.name}]
                if declarations:
                    with controller.state_lock:
                        controller.state.setdefault("coordination_audit", []).extend(declarations)
                    await controller.persist()
            # Dispatches, report reviews and clarification all persist model
            # messages. None may introduce a server-owned orchestration record.
            owned = {"__ndt_server_short_circuit", "ndt_public_composition", "ndt_goal_progress", "ndt_dispatch_scope", "ndt_plan_takeovers", "ndt_dispatch_feedback", "ndt_intake_retry",
                     "ndt_route_retry", "ndt_review_retry", "ndt_delivery", "ndt_delivery_validated", "ndt_delivery_failed",
                     "ndt_standard_web_goal", "ndt_lookup_followup", "ndt_result_review_issue", _PLAN_CLARIFICATION, _PLAN_REVIEW_PENDING}
            owned.update(name for name in NdtOrchestratorState.__annotations__ if name.startswith("ndt_"))
            clean = [m.model_copy(update={"additional_kwargs": {k: v for k, v in m.additional_kwargs.items() if k not in owned}})
                     if isinstance(m, AIMessage) and owned.intersection(m.additional_kwargs) else m for m in result.result]
            return ModelResponse(result=clean, structured_response=result.structured_response)


        from app.ndt.kb.handoff import project_standard_search_messages
        request = request.override(messages=project_standard_search_messages(request.messages))
        ctx = TurnContext(self, request, invoke)
        snapshot = await admission_graph().ainvoke({"ndt_stage": "intake", "ndt_branch_outcomes": {}}, context=ctx)
        response = ctx.reply
        if not invoked:
            response = ServerResponse(result=response.result, structured_response=response.structured_response)
        if self.legacy:
            return legacy_result(ctx, response)
        update = {k: value for k, value in snapshot.items() if k.startswith("ndt_") and k != "ndt_invalidated_actions"}
        return ExtendedModelResponse(model_response=response, command=Command(update=update))


class HistoricalTurnAdapter(OrchestrationBridge):
    """Compatibility edge for clients that replay the original message-only API."""

    legacy = True
    route_tool = LEAD_DELIVERY_TOOL
    delivery_tool = LEAD_REVIEW_TOOL
    plan_tool = LEGACY_PLAN_REVIEW_TOOL

    @staticmethod
    def intake_request(request, project):
        choices = {"ask_clarification"} if project else {"ask_clarification", "ndt_action"}
        return select_tools(request, tools=[LEAD_DELIVERY_TOOL, *(t for t in request.tools if t.name in choices)],
            tool_choice="required", messages=[*request.messages, HumanMessage(name="goal_intake",
            content="按用户原文用 ndt_delivery 提交 kind=route 和 routes。标明独立目标、所需来源、交付和依赖。")])

    @staticmethod
    def decode_route(arguments):
        declaration = LeadDelivery.model_validate(arguments)
        if declaration.kind != "route":
            raise ValueError("Expected a routing declaration")
        return IntakeRouteDecision(mode="delegate", goals=declaration.routes)

    @hook_config(can_jump_to=["model"])
    async def aafter_model(self, state, runtime):
        messages = state.get("messages") or []
        if messages and isinstance(messages[-1], AIMessage) and not messages[-1].tool_calls and (
                messages[-1].additional_kwargs.get("ndt_route_retry") or messages[-1].additional_kwargs.get("ndt_goal_progress")
                or messages[-1].additional_kwargs.get("ndt_intake_retry") or messages[-1].additional_kwargs.get("ndt_review_retry")):
            return {"jump_to": "model"}
        return None
