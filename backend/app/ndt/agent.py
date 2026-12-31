"""NDT graph assembly; Harness stays independent of application modules."""

from functools import partial

from app.gateway.project_store import make_project_store
from app.ndt.conversation_inputs import ConversationInputs
from app.ndt.datasets import DatasetService
from app.ndt.document_previews import (
    REPORT_PREVIEW_SOURCE_KEY,
    ReportPreviewSource,
)
from app.ndt.dynamic_context import NdtDynamicContextMiddleware
from app.ndt.experts import available_expert_skills, load_expert_prompts, make_delegate, standalone_lead_tools, web_skill_available
from app.ndt.integrations import WEB_TOOL_NAMES, external_tools, temporary_tools
from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS, StandaloneKnowledgeGuard
from app.ndt.memory.middleware import MemoryContextMiddleware
from app.ndt.memory.service import MemoryService
from app.ndt.message_inspect import _public_standards_replies
from app.ndt.orchestrator.delivery import _completed_read_only_plan_answer as _completed_read_only_plan_answer
from app.ndt.orchestrator.delivery import _document_clause_notes as _document_clause_notes
from app.ndt.orchestrator.delivery import _document_goal_kind as _document_goal_kind
from app.ndt.orchestrator.delivery import _ground_document as _ground_document
from app.ndt.orchestrator.dispatch import _dispatches_worker
from app.ndt.orchestrator.graph import build_ndt_orchestrator
from app.ndt.orchestrator.history import FormalDraftDelegationMiddleware
from app.ndt.orchestrator.intake import (
    _bind_plan_resume_inputs as _bind_plan_resume_inputs,
)
from app.ndt.orchestrator.intake import (
    _plan_clarification_reply as _plan_clarification_reply,
)
from app.ndt.orchestrator.protocols import LEAD_REVIEW_TOOL as LEAD_REVIEW_TOOL
from app.ndt.orchestrator.protocols import SUBMIT_TOOL
from app.ndt.orchestrator.protocols import LeadDelivery as LeadDelivery
from app.ndt.orchestrator.protocols import LeadReview as LeadReview
from app.ndt.orchestrator.review import (
    _confirmed_empty_standard_search as _confirmed_empty_standard_search,
)
from app.ndt.orchestrator.review import (
    _observed_lookup as _observed_lookup,
)
from app.ndt.orchestrator.state import HandoffContextMiddleware, NdtScopeMiddleware
from app.ndt.orchestrator.state import NdtOrchestratorState as NdtState
from app.ndt.planning import PlanStore
from app.ndt.repositories import NdtRepository
from app.ndt.research import RESEARCH_POLICY, ResearchRun
from app.ndt.roles import COMMON_POLICY, ORCHESTRATOR_OPERATIONS
from app.ndt.services import NdtProjectService
from app.ndt.tools import NdtTools
from deerflow.agents.context_budget import ContextBudgetMiddleware, bind_input_budget
from deerflow.agents.middlewares.llm_error_handling_middleware import LLMErrorHandlingMiddleware
from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware, RepeatedToolFailureMiddleware
from deerflow.agents.middlewares.memory_middleware import MemoryMiddleware
from deerflow.agents.middlewares.subagent_limit_middleware import SubagentLimitMiddleware
from deerflow.agents.middlewares.token_usage_middleware import TokenUsageMiddleware
from deerflow.agents.runtime import _create_summarization_middleware, _get_runtime_config, _resolve_model_name
from deerflow.config.agents_config import load_agent_config, load_agent_soul
from deerflow.config.app_config import get_app_config
from deerflow.config.paths import get_paths
from deerflow.config.runtime_paths import project_root
from deerflow.models import create_chat_model
from deerflow.persistence.engine import get_session_factory
from deerflow.runtime.user_context import require_current_user
from deerflow.skills.parser import read_skill_body
from deerflow.tools.builtins import ask_clarification_tool
from deerflow.tools.mcp_metadata import is_mcp_tool
from deerflow.tools.ndt_protocol import LEAD_MESSAGES

__all__ = ['FormalDraftDelegationMiddleware', 'HandoffContextMiddleware', 'NdtState', '_public_standards_replies', 'make_ndt_agent']


def _lead_prompt(owner, root):
    soul = load_agent_soul("ndt", user_id=owner)
    if soul is None:
        soul = (root / "configs/ndt.SOUL.example.md").read_text(encoding="utf-8")
    workflow = read_skill_body(root / "skills/public/ndt-workflow/SKILL.md")
    return "\n".join((soul, COMMON_POLICY, workflow, RESEARCH_POLICY))


def _project_tools(cfg, factory, owner, project_id, thread_id, *, preview_only, preview_source, delegation_enabled,
                   root, app_config, model_name, integrations, memory_context, research_options, notes):
    repository = NdtRepository(factory)
    projects = NdtProjectService(owner_user_id=owner, repository=repository, project_store=make_project_store(owner))
    datasets = DatasetService(owner=owner, repository=repository, projects=projects, paths=get_paths(), max_file_bytes=None)
    attachments = ConversationInputs.model_validate(cfg["ndt_dataset_attachments"]) if cfg.get("ndt_dataset_attachments") else None
    tools = NdtTools(datasets, factory, thread_id=thread_id, project_id=project_id, conversation_inputs=attachments, preview_only=preview_only)
    from app.ndt.kb.schemas import LibraryReference

    tools.template_references = {
        kind: LibraryReference.model_validate(reference)
        for kind, reference in (cfg.get("ndt_template_refs") or {}).items()
        if kind in {"plan", "report"} and reference is not None
    }
    if preview_only:
        notes.append("本轮仅预览正文。交报告专家读取项目资料和既有草稿，返回尚未保存的可编辑报告。"
                     "旧稿未复核内容不能当事实，缺少已发布结果可保留空栏。禁止保存、发布、分析及临时委派，不申请写授权。")
        if preview_source:
            notes.append(preview_source.read_instruction())
    if attachments:
        # The data worker receives the verified versions directly. Dataset IDs are not conversation input_refs.
        notes.append(f"本轮已绑定 {len(attachments.inputs)} 组项目检测附件，限用已核验版本。由服务端交给分析岗位（运行软件选 need=expert），不属于会话文件 input_refs。")
    if delegation_enabled:
        prompts = load_expert_prompts(root / "configs/ndt.experts.yaml")
        child_tools = NdtTools(datasets, factory, thread_id=thread_id, project_id=project_id, conversation_inputs=attachments, preview_only=preview_only)
        child_tools.invalidated_actions = tools.invalidated_actions
        child_tools._delegation_state = tools._delegation_state
        child_tools.template_references = tools.template_references
        tools.delegate = make_delegate(child_tools, prompts=prompts, app_config=app_config, model_name=model_name,
            middleware=partial(NdtScopeMiddleware, may_summarize=lambda _: False), integrations=integrations,
            memory_context=memory_context, preview_source=preview_source, **research_options)
        notes.append("项目专家角色为 " + "、".join(prompts))
        if unavailable := getattr(tools.delegate, "unavailable_experts", {}):
            notes.append("当前不可派工的专家有 " + "、".join(unavailable) + "。其他角色只按原有权限完成独立目标。")
    prompt = "\n当前为项目对话。项目资料、公共标准和业务操作由相应子智能体按授权处理。"
    action = tools.lead_tools(allowed_operations=ORCHESTRATOR_OPERATIONS if delegation_enabled else {"plan"})
    return tools, action, prompt


def _standalone_tools(factory, owner, thread_id, *, delegation_enabled, app_config, model_name, integrations,
                      memory_context, research_options):
    action = []
    standalone_plans = PlanStore(factory, owner=owner, thread_id=thread_id, project_id="") if delegation_enabled else None
    if delegation_enabled:
        delegate = make_delegate(None, prompts={}, app_config=app_config, model_name=model_name,
            middleware=NdtScopeMiddleware, integrations=integrations, owner=owner, thread_id=thread_id,
            memory_context=memory_context, **research_options)
        action = standalone_lead_tools(delegate, plan_store=standalone_plans)
    prompt = (
        "\n当前为独立对话，没有项目绑定、固定项目专家或项目记忆。只能委派 temporary，不能访问或保存项目成果。"
        "会话文件按授权使用隔离沙箱或受限文本工具，写入成功后按真实路径告知用户在会话文件区下载。"
    )
    return standalone_plans, action, prompt


def make_ndt_agent(config, *, app_config=None, context_only=False):
    cfg = _get_runtime_config(config)
    for key in ("subagent_enabled", "thinking_enabled", "ndt_web_search_enabled", "ndt_document_preview", "ndt_auto_approve_tools"):
        if key in cfg and not isinstance(cfg[key], bool):
            raise ValueError(f"{key} must be a boolean")
    owner = str(require_current_user().id)
    project_id, thread_id = cfg.get("project_id"), cfg.get("thread_id")
    if not isinstance(project_id, str) or (project_id != "" and not project_id.strip()) or len(project_id) > 255:
        raise ValueError("NDT requires a selected project")
    if not isinstance(thread_id, str) or not thread_id.strip() or len(thread_id) > 255:
        raise ValueError("NDT requires a conversation")
    factory = get_session_factory()
    if factory is None:
        raise RuntimeError("NDT persistence unavailable")
    from deerflow.config.memory_config import user_memory_config
    from deerflow.config.summarization_config import user_summarization_config

    app_config = (app_config or get_app_config()).model_copy(deep=True)
    # The lead has no read_file capability. Keep structured delegation/plan
    # results in context instead of externalizing them to an unreadable path.
    app_config.tool_output = app_config.tool_output.model_copy(
        update={"exempt_tools": list(dict.fromkeys([*app_config.tool_output.exempt_tools, *sorted(LEAD_MESSAGES), "memory_search", "memory_get", *sorted(KNOWLEDGE_OPERATIONS), *sorted(WEB_TOOL_NAMES)]))}
    )
    app_config.memory = user_memory_config(app_config.memory, owner)
    app_config.summarization = user_summarization_config(app_config.summarization, owner)
    agent_config = load_agent_config("ndt", user_id=owner)
    model_name = _resolve_model_name(cfg.get("model_name") or cfg.get("model") or agent_config.model, app_config=app_config)
    root = project_root()
    requested_mode = cfg.get("ndt_mode", "general" if project_id == "" else "qa")
    preview_only = cfg.get("ndt_document_preview", False)
    if preview_only and not project_id:
        raise ValueError("报告正文预览需要项目范围")
    preview_source = cfg.get(REPORT_PREVIEW_SOURCE_KEY)
    if preview_source is not None:
        if not preview_only or requested_mode != "report":
            raise ValueError("报告来源版本只适用于项目报告预览")
        preview_source = ReportPreviewSource.model_validate(preview_source)
    web_search_enabled = not preview_only and cfg.get("ndt_web_search_enabled", False)
    if requested_mode not in {"general", "qa", "plan", "analysis", "report"}:
        raise ValueError("Unknown NDT mode")
    prompt = _lead_prompt(owner, root)
    notes = []
    delegation_enabled = app_config.subagents.enabled and cfg.get("subagent_enabled", True)
    mode_budget = app_config.execution_modes.budget_for(cfg.get("execution_mode", "standard"))
    dispatch_ceiling = mode_budget.max_concurrent_subagents or app_config.subagents.max_concurrent_subagents
    saved_limit = cfg.get("max_concurrent_subagents")
    if saved_limit is None:
        saved_limit = dispatch_ceiling
    if type(saved_limit) is not int or saved_limit < 1:
        raise ValueError("max_concurrent_subagents must be a positive integer")
    dispatch_limit = SubagentLimitMiddleware(
        max_concurrent=min(saved_limit, dispatch_ceiling),
        is_delegation=_dispatches_worker,
    )
    # The Gateway constructs a fresh graph for every run, never a process-wide ledger.
    from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
    approval_runtime = cfg.get("__ndt_approval_runtime")
    if not isinstance(approval_runtime, ApprovalRuntime):
        approval_runtime = None
    research_run = (approval_runtime.research if approval_runtime is not None and approval_runtime.research is not None
                    else ResearchRun(app_config.subagents.research))
    if approval_runtime is not None:
        saved_research = approval_runtime.state.get("research")
        if saved_research and approval_runtime.research is None:
            research_run = ResearchRun.restore(app_config.subagents.research, saved_research)
        approval_runtime.research = research_run
        research_run.persist_budget = approval_runtime.persist
        research_run.authorize_tool_allowance = approval_runtime.authorize_tool_allowance
        research_run.resume_clock()
    memory_context = None
    from deerflow.config.memory_config import memory_engineering_adopted
    if app_config.memory.engineering.archive_enabled or memory_engineering_adopted(owner):
        memory_service = MemoryService(factory, owner=owner, project_id=project_id, thread_id=thread_id, config=app_config.memory)
        # A resumed graph can start at a tool checkpoint without running abefore_agent.
        memory_context = MemoryContextMiddleware(memory_service, controller=approval_runtime,
            owner_loop=approval_runtime.loop if approval_runtime is not None else None)
        if app_config.memory.engineering.recall_enabled:
            notes.append("可为临时子智能体按需选择 memory_search 或 memory_get 查找已授权记忆。")
    from app.ndt.kb.handoff import (
        KnowledgeHandoffStore,
        project_lead_context_messages,
    )
    knowledge_handoffs = KnowledgeHandoffStore(owner, thread_id, project_id,
        state=approval_runtime.state.setdefault("knowledge_handoffs", {}) if approval_runtime else None,
        persist=approval_runtime.persist if approval_runtime else None)
    handoff_tool = knowledge_handoffs.tool()
    result_refs = approval_runtime.result_refs if approval_runtime is not None else None
    lead_projection = partial(project_lead_context_messages, result_refs=result_refs)
    research_options = dict(research_run=research_run, execution_mode=cfg.get("execution_mode", "standard"),
                            knowledge_handoffs=knowledge_handoffs, web_search_enabled=web_search_enabled,
                            thinking_enabled=cfg.get("thinking_enabled", True))
    if approval_runtime is not None:
        research_options["approval_runtime"] = approval_runtime
    if app_config.loop_detection.enabled:
        loop_guard = LoopDetectionMiddleware.from_config(app_config.loop_detection)
        loop_guard.execution_controller = approval_runtime
    else:
        loop_guard = RepeatedToolFailureMiddleware()
    integrations = external_tools(app_config) if delegation_enabled else []
    available_skills = available_expert_skills(app_config) if delegation_enabled else {}
    missing_web_skill = delegation_enabled and web_search_enabled and not web_skill_available(available_skills)
    integrations = [t for t in integrations if (web_search_enabled and not missing_web_skill) or t.name not in WEB_TOOL_NAMES]
    standard_web_available = WEB_TOOL_NAMES <= {tool.name for tool in integrations if not is_mcp_tool(tool)}
    if delegation_enabled:
        research_options["available_skills"] = available_skills
        if not preview_only:
            catalog = temporary_tools(app_config, integrations, conversation_files=project_id == "")
            label = "临时子智能体已有网页工具，可另选" if web_search_enabled and not missing_web_skill else "临时子智能体可选工具"
            notes.append(label + "\n" + ("\n".join(f"{name}: {tool.description[:350]}" for name, tool in catalog.items()) or "无外部工具。"))
    else:
        notes.append("本轮委派已关闭。可以直答符合条件的普通问题、澄清或记录计划，不代替子智能体执行。")
    if missing_web_skill:
        notes.append("本轮联网已开启，但网页研究技能缺失或停用。只能派发本地任务。")
    elif web_search_enabled:
        notes.append("本轮联网搜索已开启。固定和临时子智能体按需联网。按 current_date 核对相对日期。")
    else:
        notes.append("本轮联网搜索已关闭。确需联网时请用户开启提问框上传按钮旁的“联网搜索”后重新提问。")

    options = dict(delegation_enabled=delegation_enabled, app_config=app_config, model_name=model_name,
                   integrations=integrations, memory_context=memory_context, research_options=research_options)
    operations = plan_store = memory_scope = None
    if project_id:
        operations, action, instructions = _project_tools(
            cfg, factory, owner, project_id, thread_id, preview_only=preview_only, preview_source=preview_source, root=root, notes=notes, **options)
        guard = NdtScopeMiddleware(operations, preview_source=preview_source)
        memory_scope = {"user_id": owner, "project_id": project_id, "thread_id": thread_id, "agent_name": "ndt"}
    else:
        plan_store, action, instructions = _standalone_tools(factory, owner, thread_id, **options)
        guard = StandaloneKnowledgeGuard(thread_id)
    prompt += instructions
    lead_tools = [*action, ask_clarification_tool, handoff_tool]
    if result_refs is not None:
        lead_tools.append(result_refs.reader_tool())

    approval = ApprovalMiddleware(approval_runtime, delivery_tool=SUBMIT_TOOL, graph_managed=True) if approval_runtime is not None else None
    # Project sessions route by the current request, independent of the UI mode.
    intake_mode = "general" if project_id else requested_mode
    services = dict(research_run=research_run, operations=operations, mode=intake_mode,
        approval_middleware=approval, plan_store=plan_store or getattr(operations, "plan_store", None),
        web_search_enabled=web_search_enabled, knowledge_handoffs=knowledge_handoffs, delegation_enabled=delegation_enabled,
        project_intake=bool(project_id) and delegation_enabled, preview_source=preview_source, standard_web_available=standard_web_available)
    middlewares = [dispatch_limit, LLMErrorHandlingMiddleware(app_config=app_config, propagate_errors=True, max_attempts=2)]
    if approval:
        middlewares.append(approval)
    middlewares.append(guard)
    date_config = app_config
    if not project_id or memory_context:
        date_config = app_config.model_copy(update={"memory": app_config.memory.model_copy(update={"injection_enabled": False})})
    context = NdtDynamicContextMiddleware(app_config=date_config, memory_scope=memory_scope, instructions=notes, uploads=not project_id)
    middlewares.extend([context, TokenUsageMiddleware()])
    memory = memory_context
    if not memory and project_id and app_config.memory.enabled:
        memory = MemoryMiddleware(agent_name="ndt", memory_config=app_config.memory, memory_scope=memory_scope)
    if memory:
        middlewares.append(memory)
    summarization = _create_summarization_middleware(
        app_config=app_config, memory_scope=memory_scope, preserve_current_turn=True, memory_enabled=bool(project_id) and memory_context is None,
        archive_before_summarization=memory_context.archive_before_compaction if memory_context else None,
        async_model_call=research_run.call_summary_model, message_projection=lead_projection)
    if summarization is not None:
        if project_id:
            summarization.summary_prompt += "\n保留项目 ID、任务目标、委派结果的成果 ID/版本、证据引用的 generation/clause_id/hash 和未决事项；不把草稿当正式结论。原始资料及子智能体工作过程不进入摘要；需要再次读取成果时交给对应子智能体。"
        else:
            summarization.summary_prompt += "\n保留用户目标、约束、委派交付、来源及未决事项；不把未复核内容当成已核实事实。"
        middlewares.append(summarization)
    middlewares.append(loop_guard)
    lead_model = create_chat_model(
        name=model_name, thinking_enabled=bool(cfg.get("thinking_enabled", True) and app_config.get_model_config(model_name).supports_thinking),
        reasoning_effort=cfg.get("reasoning_effort"), app_config=app_config, attach_tracing=False, managed_retries=True,
    )
    if approval_runtime is not None:
        approval_runtime.lead_model = lead_model
        approval_runtime.review_operations, approval_runtime.review_memory = operations if project_id else guard, memory_context
    if memory_context:
        memory_context.bind_budget(lead_model, prompt, lead_tools, summarization)
    else:
        bind_input_budget(summarization, lead_model, app_config.memory.engineering, prompt, lead_tools)
        middlewares.append(ContextBudgetMiddleware(app_config.memory.engineering, summarization_enabled=summarization is not None))
    if project_id:
        guard.may_summarize = summarization.input_budget_check if summarization is not None else lambda _: False
    if context_only:
        return lead_model, prompt, lead_tools
    return build_ndt_orchestrator(model=lead_model, tools=lead_tools, middleware=middlewares, system_prompt=prompt, **services)
