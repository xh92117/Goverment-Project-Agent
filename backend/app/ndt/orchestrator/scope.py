from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain.agents.middleware.types import ExtendedModelResponse
from langchain_core.messages import AIMessage, RemoveMessage
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command

from app.ndt.conversation_inputs import validate_inputs
from app.ndt.document_previews import ReportPreviewSource, load_report_preview_source
from app.ndt.message_inspect import _has_parallel_handoffs
from app.ndt.model_call import ServerResponse
from app.ndt.orchestrator.state import NdtOrchestratorState
from app.ndt.tools import EvidenceContextInvalid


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
            "ndt_pending_reviews": [], "ndt_branch_outcomes": {},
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
