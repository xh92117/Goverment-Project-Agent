"""NDT specialists use the shared executor with project-scoped tools only."""

import asyncio
import json
import logging
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import get_args
from uuid import uuid4

import yaml
from langgraph.errors import GraphBubbleUp

from app.ndt.delegation import DelegationExecutionError, DelegationRegistry, DelegationTrace, InvalidToolSelection, build_delegation_receipt, delegation_fingerprint
from app.ndt.expert_handoff import QualitySubmission, WorkerSubmission, build_expert_handoff, review_text
from app.ndt.integrations import SANDBOX_TOOL_NAMES, WEB_TOOL_NAMES, WebLookupUnavailable, search_scoped_web_tools, temporary_tools, web_tools
from app.ndt.kb.access_sop import STANDARD_SEARCH_AUDIT_VERSION
from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS, StandaloneKnowledgeGuard, standalone_tools
from app.ndt.planning import dependency_reader
from app.ndt.report_sources import ReportAnalysisSource
from app.ndt.research import WEB_RESEARCH_LIMITS, ResearchGoalsChanged, ResearchMiddleware, ResearchRun
from app.ndt.roles import EXPERT_AUXILIARY_SKILLS, EXPERT_DRAFT_KINDS, EXPERT_POLICY, EXPERT_SKILLS, READ_ONLY_OPERATIONS, TEMPORARY_POLICY, ExpertName, ExpertSkillUnavailable, expert_skill_names, migrate_search_skills
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE, LeadWebAccess, WebSearchDisabled
from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
from deerflow.runtime.user_context import require_current_user
from deerflow.skills.storage import get_or_new_skill_storage
from deerflow.skills.tool_policy import allowed_tool_names_for_skills
from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.executor import SubagentExecutor, SubagentStatus, cleanup_background_task, get_background_task_result, request_cancel_background_task
from deerflow.subagents.registry import apply_subagent_overrides
from deerflow.tools.builtins.task_tool import _cache_subagent_usage, _report_subagent_usage, _summarize_usage
from deerflow.tools.mcp_metadata import is_mcp_tool
from deerflow.tools.scoped_tool_outputs import READ_TOOL_OUTPUT, ScopedToolOutputs

logger = logging.getLogger(__name__)
__all__ = ["EXPERT_SKILLS", "expert_configs", "load_expert_prompts", "make_delegate", "standalone_delegate_tool"]

_PROJECT_REGISTRATION_POLICY = (
    "当交付依赖项目检测方法或登记试件时，用 project 操作读取本项目 registered_inputs。"
    "方法为 confirmed 表示使用者登记，legacy 表示历史登记且确认来源未知，unset 表示待确认。"
    "登记仅说明拟用方法和试件范围。实际检测方法、观测和发布状态需要独立的来源。"
    "按本次任务指定的试件范围交付。仅在使用者明确要求全部登记试件时，把已确认的完整登记清单用于逐项核对。"
    "本次指定子集时逐项保留原编号。当前要求与已确认登记存在影响交付的冲突时，"
    "向主智能体交接冲突的字段、来源、项目版本和需要确认的业务动作。"
    "在演示预览中保留来源差异和适用限制。依赖冲突字段的正式写入等待确认。"
)


def load_expert_prompts(path):
    prompts = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(prompts, dict):
        raise ValueError("NDT expert configuration must be a mapping")
    required = set(get_args(ExpertName))
    if set(prompts) != required:
        raise ValueError(f"Invalid NDT expert names: missing={sorted(required - prompts.keys())}, unexpected={sorted(map(str, prompts.keys() - required))}")
    if any(not isinstance(value, str) or not value.strip() for value in prompts.values()):
        raise ValueError("Each NDT expert must have a non-empty prompt")
    return prompts


def validate_expert_skills(config, available):
    if not config.skills:
        raise ValueError(f"NDT expert {config.name} requires at least one professional skill")
    selected = []
    for name in config.skills:
        if (not name.startswith("ndt-") and name not in EXPERT_AUXILIARY_SKILLS.get(config.name, ())) or name == "ndt-workflow":
            raise ValueError(f"NDT expert {config.name}: skill {name} is not an NDT professional skill")
        skill = available.get(name)
        if skill is None or not skill.enabled:
            raise ValueError(f"NDT expert {config.name}: skill {name} is missing or disabled")
        selected.append(skill)
    allowed = allowed_tool_names_for_skills(selected)
    missing = set(config.tools or []) - (allowed or set())
    if allowed is None or missing:
        raise ValueError(f"NDT expert {config.name}: skills must explicitly allow required tools {sorted(missing or set(config.tools or []))}")


def available_expert_skills(app_config):
    return {skill.name: skill for skill in get_or_new_skill_storage(app_config=app_config).load_skills()}


def web_skill_available(available):
    skill = available.get("web-research")
    return bool(skill and skill.enabled)


def expert_configs(prompts, app_config, *, validate_skills=True, unavailable=None, web_enabled=True, available=None, select_software_skills=False):
    if available is None:
        available = available_expert_skills(app_config)
    web_enabled = web_enabled and web_skill_available(available)
    configs = {}
    for name, description in prompts.items():
        config = apply_subagent_overrides(
            SubagentConfig(
                name=name,
                description=description,
                system_prompt=f"你是无损检测专业子智能体。{description}\n{EXPERT_POLICY}",
                tools=["ndt_action", *sorted(KNOWLEDGE_OPERATIONS), *[tool.name for tool in web_tools(app_config)]],
                skills=expert_skill_names(name),
                max_turns=app_config.subagents.max_turns or 64,
                timeout_seconds=app_config.subagents.timeout_seconds,
            ),
            app_config=app_config,
        )
        auxiliary = set(EXPERT_AUXILIARY_SKILLS.get(name, ()))
        if name in EXPERT_DRAFT_KINDS:
            config = replace(config, system_prompt=f"{config.system_prompt}\n{_PROJECT_REGISTRATION_POLICY}")
        skills = set(migrate_search_skills(config.skills or []))
        config.skills = sorted(skills | auxiliary if web_enabled else skills - auxiliary)
        software_expert = select_software_skills and name == "ndt-data-analyst"
        if software_expert:
            # Plugin SOP comes from the selected package. Only legacy packages load a bound skill.
            config.skills = sorted(set(config.skills) & auxiliary)
        if not web_enabled:
            config.tools = [tool for tool in config.tools or [] if tool not in WEB_TOOL_NAMES]
        if config.model != "inherit" and not app_config.get_model_config(config.model):
            raise ValueError(f"Unknown model for NDT expert {name}: {config.model}")
        if validate_skills and not software_expert:
            try:
                validate_expert_skills(config, available)
            except ValueError as exc:
                if unavailable is None:
                    raise
                unavailable[name] = str(exc)
                continue
        configs[name] = config
    return configs


async def _wait_for_delegate_cleanup(task_id, result):
    """Join actual execution within its original cancellation grace."""
    if getattr(result, "queue_timed_out", False):
        return False  # Admission closed before any worker execution could start.
    if not result.status.is_terminal:
        request_cancel_background_task(task_id)

    async def join():
        deadline = (getattr(result, "cancellation_started_monotonic", None) or time.monotonic()) + getattr(result, "cleanup_grace_seconds", 10.0)
        while not result.execution_finished.is_set():
            if getattr(result, "cleanup_incomplete", False) or time.monotonic() >= deadline:
                result.abandon_cleanup()
                return
            await asyncio.sleep(0.02)

    stopped = asyncio.create_task(join())
    cancelled = False
    # Repeated cancellation does not reset the cleanup deadline.
    while not stopped.done():
        try:
            await asyncio.shield(stopped)
        except asyncio.CancelledError:
            cancelled = True
            request_cancel_background_task(task_id)
    return cancelled


def _delegate_receipt_records(result, child):
    """Merge a phase's records with its saved child receipt projection."""
    ai_messages = list(getattr(result, "ai_messages", None) or []) if result is not None else []
    usage_records = list(getattr(result, "token_usage_records", None) or []) if result is not None else []
    tool_results = list(getattr(result, "tool_results", None) or []) if result is not None else []
    call_stats = getattr(result, "model_call_stats", None) if result is not None else None
    if child is not None:
        previous = child.info.get("usage_records", [])
        usage_records = [*previous, *usage_records]
        child.info["usage_records"] = usage_records
        previous_messages = child.info.get("ai_messages", [])
        by_id = {message.get("id") or json.dumps(message, sort_keys=True): message for message in [*previous_messages, *ai_messages]}
        ai_messages = list(by_id.values())
        child.info["ai_messages"] = ai_messages
        tool_results = [*child.info.get("tool_results", []), *tool_results]
        child.info["tool_results"] = tool_results
        call_stats = {key: int((call_stats or {}).get(key, 0)) + int(child.info.get("call_stats", {}).get(key, 0))
                      for key in {*(call_stats or {}), *child.info.get("call_stats", {})}}
        child.info["call_stats"] = call_stats
        if not call_stats:
            call_stats = None
    return ai_messages, usage_records, tool_results, call_stats


def _delegate_receipt_timing(result, child, *, queued_at, execution_started, execution_finished):
    """Keep scheduler wait separate from execution across saved phases."""
    completed_at = time.monotonic()
    submitted = getattr(result, "submitted_monotonic", None)
    started = getattr(result, "execution_started_monotonic", None)
    if isinstance(started, (int, float)):
        actual_start = min(started, execution_finished)
    elif isinstance(submitted, (int, float)):
        actual_start = execution_finished
    else:
        actual_start = execution_started
    queue_ms = int((actual_start - queued_at) * 1000)
    active_ms = int((execution_finished - actual_start) * 1000)
    elapsed_ms = int((completed_at - queued_at) * 1000)
    # Allocate sub-millisecond rounding to cleanup so totals agree.
    timing = {"queue": queue_ms, "execution": active_ms,
              "cleanup": elapsed_ms - queue_ms - active_ms, "elapsed": elapsed_ms}
    if child is not None:
        previous_timing = child.info.get("timing_ms")
        if previous_timing is None:
            old_execution = child.info.get("execution_ms", 0)
            previous_timing = {"queue": 0, "execution": old_execution, "cleanup": 0, "elapsed": old_execution}
        timing = {key: value + previous_timing.get(key, 0) for key, value in timing.items()}
        child.info["timing_ms"] = timing
        child.info["execution_ms"] = timing["execution"]
    return timing


class _ExpertQueueTimeout(TimeoutError):
    pass


def make_delegate(operations, *, prompts, app_config, model_name, middleware, integrations=(), owner=None, thread_id=None, research_run=None, execution_mode="standard", approval_runtime=None, memory_context=None, knowledge_handoffs=None, web_search_enabled=False, available_skills=None, preview_source=None):
    preview_only = bool(getattr(operations, "preview_only", False))
    if preview_only:
        web_search_enabled = False
    if available_skills is None:
        available_skills = available_expert_skills(app_config)
    missing_web_skill = web_search_enabled and not web_skill_available(available_skills)
    web_search_enabled = web_search_enabled and not missing_web_skill
    integrations = [tool for tool in integrations if web_search_enabled or tool.name not in WEB_TOOL_NAMES]
    # ponytail: one run's specialists share the existing process scheduler; no second queue.
    slots = asyncio.Semaphore(app_config.subagents.max_concurrent_subagents)
    delegation_registry = DelegationRegistry()
    research_run = research_run or ResearchRun(app_config.subagents.research)
    if approval_runtime is not None:
        research_run.persist_budget = approval_runtime.persist
    mode_budget = app_config.execution_modes.budget_for(execution_mode)
    unavailable = {}
    configs = expert_configs(prompts, app_config, unavailable=unavailable, available=available_skills,
                             select_software_skills=True,
                             web_enabled=any(t.name in WEB_TOOL_NAMES for t in integrations))
    owner = operations.owner if operations is not None else owner
    thread_id = operations.thread_id if operations is not None else thread_id
    if not owner or not thread_id:
        raise ValueError("Delegation requires an authenticated owner and conversation")
    if approval_runtime is not None:
        with approval_runtime.state_lock:
            research_run.restore_worker_grants(approval_runtime.state["children"], owner=owner, thread_id=thread_id,
                                               project_id=getattr(operations, "project_id", None))
    catalog = temporary_tools(app_config, integrations, conversation_files=operations is None)
    # Control helpers must come from the server, never an external MCP catalog.
    for reserved_name in (READ_TOOL_OUTPUT, "read_dependency", "tool_search"):
        catalog.pop(reserved_name, None)
    if operations is not None:
        catalog["ndt_action"] = operations.tool(allowed_operations=READ_ONLY_OPERATIONS)
        catalog.update({tool.name: tool for tool in operations.knowledge_tools()})
    else:
        catalog.update({tool.name: tool for tool in standalone_tools(thread_id)})
    recall_names = memory_context.recall_names if memory_context and app_config.memory.engineering.recall_enabled else frozenset()
    available_tools = set(catalog) | recall_names
    # Scoped domain tools return readable pages; never replace them with an
    # arbitrary read_file instruction that these specialists cannot execute.
    child_app_config = app_config.model_copy(
        update={
            # A worker receives only its assignment, never a project-wide memory
            # snapshot or a parent/sibling conversation. Date reminders remain.
            "memory": app_config.memory.model_copy(update={"enabled": False, "injection_enabled": False}),
            "tool_output": app_config.tool_output.model_copy(
                update={
                    "exempt_tools": list(dict.fromkeys([*app_config.tool_output.exempt_tools, "ndt_action", "read_dependency", "memory_search", "memory_get", *WEB_TOOL_NAMES, *sorted(KNOWLEDGE_OPERATIONS)])),
                }
            ),
        }
    )

    async def execute_delegate(expert, task, *, runtime=None, role=None, tool_names=(), allow_web=False, web_research_depth=None,
                               research_id=None, research_goals=(), write_operations=(), task_fingerprint=None,
                               phase_key=None, document_acceptance=None):
        from app.ndt.approvals import current_tool_execution_id, plan_node_acceptance

        node_contract = plan_node_acceptance.get()
        source_scope = (node_contract or {}).get("report_source")
        report_source = ReportAnalysisSource.model_validate(source_scope) if source_scope is not None else None
        pinned_report = report_source is not None and expert == "ndt-report-writer"
        document_preview = expert == "ndt-report-writer" and (preview_only or pinned_report)
        if report_source is not None and (operations is None or approval_runtime is None or expert not in {"ndt-data-analyst", "ndt-report-writer"}):
            raise PermissionError("绑定分析结果的报告委派需要当前项目和执行审批。")
        if preview_only and expert == "temporary":
            raise PermissionError("正文预览不能调用临时子智能体或外部写工具")
        if not web_search_enabled and (allow_web or set(tool_names) & WEB_TOOL_NAMES or web_research_depth or research_id or research_goals):
            if missing_web_skill:
                raise WebLookupUnavailable("网页研究技能 web-research 缺失或已停用，本次无法执行联网研究。")
            raise WebSearchDisabled(WEB_SEARCH_DISABLED_NOTICE)
        queued_at = time.monotonic()
        queue_seconds = app_config.subagents.timeout_seconds + 60
        queue_deadline = queued_at + queue_seconds
        try:
            async with asyncio.timeout(queue_seconds):
                await slots.acquire()
        except TimeoutError:
            task_id = uuid4().hex
            queue_ms = int((time.monotonic() - queued_at) * 1000)
            receipt = build_delegation_receipt(
                delegation_id=task_id, fingerprint=task_fingerprint or "", expert=expert, role=role, execution_status="failed",
                trace=DelegationTrace(task_id), ai_messages=[], tool_results=[], usage_records=[],
                queue_ms=queue_ms, execution_ms=0, cleanup_ms=0, elapsed_ms=queue_ms, web_enabled=False,
            )
            receipt.update(failure_reason="queue_timeout", effect_status="not_started")
            raise DelegationExecutionError("专家排队超时，任务尚未开始。", receipt) from None
        try:
            execution_started = time.monotonic()
            if str(require_current_user().id) != owner:
                raise PermissionError("Delegation identity mismatch")
            if operations is not None:
                if expert != "temporary" or node_contract is not None or approval_runtime is not None:
                    # Keep the same assignment scope in the approval and worker event loops.
                    assigned_operations = () if expert == "temporary" else write_operations
                    if node_contract is not None:
                        assigned_operations = node_contract["required_operations"]
                        if expert == "ndt-data-analyst" and assigned_operations and report_source is None:
                            # A versioned wait suspends the node, it never satisfies its success criteria.
                            assigned_operations = [*assigned_operations, "wait_parameters"]
                            if node_contract.get("parameter_waits"):
                                assigned_operations.append("resume")
                    worker_operations = type(operations)(
                        operations.datasets, operations.sf, thread_id=operations.thread_id,
                        project_id=operations.project_id, conversation_inputs=operations.conversation_inputs,
                        expert_role=None if expert == "temporary" else expert, assigned_operations=assigned_operations,
                        **({"assigned_document_acceptance": document_acceptance} if document_acceptance is not None else {}),
                        **({"assigned_report_source": report_source} if report_source is not None else {}),
                        **({"preview_only": True} if preview_only or pinned_report else {}),
                    )
                    worker_operations.invalidated_actions = operations.invalidated_actions
                    worker_operations._delegation_state = operations._delegation_state
                    if expert == "ndt-data-analyst":
                        worker_operations.software_skills = available_skills
                    worker_operations.upstream_standard_evidence_ids = tuple((node_contract or {}).get("upstream_standard_evidence_ids", ()))
                    if node_contract and node_contract.get("parameter_waits") and "resume" not in node_contract["required_operations"]:
                        worker_operations.resume_wait_ids = frozenset(node_contract["parameter_waits"])
                else:
                    worker_operations = operations
            else:
                worker_operations = None
            task_id = uuid4().hex
            trace = DelegationTrace(task_id)
            worker_app_config = child_app_config
            web_enabled = False
            web_audit = {"searches": [], "fetches": []}
            web_tool_limits = None
            assignment = task
            scope = (owner, thread_id, getattr(operations, "project_id", None), expert, role)
            research_binding = None
            if research_id:
                research_binding = research_run.continuation_binding(research_id, scope=scope)
                granted_tools, allow_web = research_binding[5:]
                if tool_names and set(tool_names) != set(granted_tools):
                    raise PermissionError("A continuation must reuse the original research tools")
                if expert == "temporary":
                    tool_names = granted_tools
            if expert == "temporary":
                if web_research_depth is not None:
                    raise PermissionError("Temporary workers do not accept a web research depth")
                if not isinstance(role, str) or not role.strip():
                    raise ValueError("A temporary worker requires a task-specific role")
                if research_goals and not set(tool_names) & WEB_TOOL_NAMES:
                    tool_names = tuple(dict.fromkeys([*tool_names, *(t.name for t in integrations if t.name in WEB_TOOL_NAMES and not is_mcp_tool(t))]))
                if set(tool_names) - available_tools:
                    raise InvalidToolSelection(available_tools)
                selected_tools = [catalog[name] for name in dict.fromkeys(tool_names) if name in catalog]
                if web_search_enabled and set(tool_names) & WEB_TOOL_NAMES:
                    selected_tools.extend(t for t in integrations if t.name in WEB_TOOL_NAMES and not is_mcp_tool(t)
                        and t.name not in {chosen.name for chosen in selected_tools})
                web_enabled = bool(set(tool_names) & WEB_TOOL_NAMES)
                config = SubagentConfig(
                    name=f"ndt-temporary-{task_id}",
                    description=role,
                    system_prompt=TEMPORARY_POLICY,
                    tools=[tool.name for tool in selected_tools],
                    skills=["web-research"] if set(tool_names) & WEB_TOOL_NAMES else [],
                    max_turns=app_config.subagents.max_turns or 64,
                    timeout_seconds=app_config.subagents.timeout_seconds,
                )
                task = f"本次角色：{role}\n本次任务：\n{task}"
                if set(tool_names) & SANDBOX_TOOL_NAMES:
                    config.system_prompt += (
                        f"\n本次文件工作区：/mnt/user-data/workspace/tasks/{task_id}；输出目录：/mnt/user-data/outputs/tasks/{task_id}。在分配的隔离沙箱中操作，输出应附实际文件路径及验证结果；没有运行的代码须明确标注未运行。"
                    )
                if set(tool_names) & {"read_conversation_file", "write_conversation_file"}:
                    config.system_prompt += "\n受限会话文件工具只处理本会话的 UTF-8 文本上传；读取时传文件名，写入时传文件名和正文，返回的输出路径可在会话文件区下载。二进制或超限文件不可用此工具处理。"
            else:
                config = configs[expert]
                role_operations = worker_operations.permitted_operations
                if preview_only or pinned_report:
                    role_operations = role_operations & READ_ONLY_OPERATIONS
                    config = replace(config, system_prompt=config.system_prompt +
                        "\n本轮仅生成未保存的正文预览，服务端禁止保存、发布和分析。读取旧报告仅用于了解结构，"
                        "不得把旧稿的未核实结果作为事实。正式内容缺少已发布结果时准确注明待补充。"
                        "正文使用 :::ndt-document{kind=\"report\"} 与独立结束行 ::: 分隔，交接说明不入正文。")
                if preview_only and expert == "ndt-report-writer":
                    config = replace(config, system_prompt=config.system_prompt +
                        "\n用户要求演示报告或指定演示数据时，用 demo_result_list 查找当前项目的已保存结果，其他会话也可读取。"
                        "采用用户指定的结果，或与选定方案版本唯一匹配的结果。存在多个合理候选时请用户选定。"
                        "取得明确对应的演示结果后读取全部测点，在正文标明教学演示，将 report_table_marker 放在独立一行。")
                if pinned_report:
                    config = replace(config, system_prompt=config.system_prompt +
                        "\n先读取 published_results，使用其中绑定的唯一分析结果作为报告的检测数据。"
                        "缺少这个结果时交回受阻状态，不得用历史报告或演示结果代替。")
                config = replace(config, system_prompt=config.system_prompt +
                    "\n本角色只可执行：" + ", ".join(sorted(role_operations)) +
                    ("。只可保存或修改" + ("检测方案" if EXPERT_DRAFT_KINDS[expert] == "plan" else "检测报告") + "草稿"
                     if expert in EXPERT_DRAFT_KINDS and {"draft_create", "draft_update"} & role_operations else "") +
                    "。角色白名单不能通过用户批准扩展；职责外操作交回主智能体重新分配。任何角色均不得删除分析、批准或定稿。"
                    "执行审批以工具的 execution_authorization 为准：user_approved 表示已经用户确认，不能称为未要求审批；执行授权不等于工程批准。")
                web_enabled = allow_web or bool(web_research_depth or research_id or research_goals)
                if web_enabled and not {"web_search", "web_fetch"}.issubset({tool.name for tool in integrations}):
                    raise WebLookupUnavailable("服务器未配置完整的公开网络检索服务（web_search/web_fetch）。")
                if web_enabled:
                    research_depth = web_research_depth or "standard"
                    if research_depth not in WEB_RESEARCH_LIMITS:
                        raise ValueError("Unknown web research depth")
                selected_tools = [worker_operations.tool(allowed_operations=role_operations, draft_kind=EXPERT_DRAFT_KINDS.get(expert)),
                                  *worker_operations.knowledge_tools(), *(tool for tool in integrations if web_enabled and tool.name in WEB_TOOL_NAMES)]
                if expert == "ndt-standards-expert" and allow_web:
                    task += (
                        "\n主智能体已根据本地检索结果决定本轮查询官方公开目录。"
                        "区分官方目录元数据与标准条款证据：官网可确认的标准编号、名称、版本、状态、日期、发布机关和适用范围可以作为公开目录事实交付，"
                        "但不得把目录页或网页摘要冒充条款、限值或合格判定依据。"
                        "根据结果尝试对象或方法同义词、标准类别、候选编号和官方详情页；说明已覆盖方向及未核实缺口，不按固定次数判定不存在。"
                        "非官方结果只用于发现候选编号，再回到官方来源核验。"
                    )
            if (research_id or research_goals) and not web_enabled:
                raise PermissionError("Research continuation and goals require authorized web tools")
            if expert == "ndt-quality-reviewer":
                config = replace(config, system_prompt=config.system_prompt +
                    "\n按上游 expert_handoff.targets 逐项独立核对，不同版本不得替代。成果使用不可变 version_id，"
                    "用 draft_read 的 deliverable_id 和 version_id 读取指定版本并逐页复核，保留同一个 version_id 直到读完。"
                    "复核意见逐项填写 target_id、verdict、reason 及 required_change。"
                    "有 stage_progress 时提交 findings，否则最终回复只输出符合下列规范的 JSON。\n"
                    + json.dumps(QualitySubmission.model_json_schema(), ensure_ascii=False))
            elif expert in EXPERT_SKILLS and approval_runtime is None and not web_enabled:
                config = replace(config, system_prompt=config.system_prompt +
                    '\n结束时提交一个 JSON 对象，schema_version 为 ndt-worker-result-v1，outcome 为 complete、partial 或 blocked。'
                    'summary 填可交付的完整答复，起草正文保留约定的文档边界。remaining 列原任务尚缺的事项，完成时为空数组。'
                    '来源、操作与版本由服务端从读取和写入记录绑定。')
            automatic_web = None
            bound_tools = set(tool_names)
            if expert == "temporary" and web_search_enabled and not web_enabled:
                bound_tools.update(t.name for t in integrations if t.name in WEB_TOOL_NAMES and not is_mcp_tool(t))
            if research_binding is None:
                research_binding = (*scope, tuple(sorted(bound_tools)), allow_web)
            if web_search_enabled and not web_enabled:
                async def before_web():
                    if expert == "ndt-standards-expert" and worker_operations is not None and not worker_operations.standard_search_calls:
                        return {"status": "blocked", "reason": "标准专家须先用专用标准工具完成本地核验，再按需要联网。"}
                    return None
                automatic_web = LeadWebAccess(integrations, research_run, owner=owner, thread_id=thread_id,
                    project_id=getattr(operations, "project_id", ""), approval_runtime=approval_runtime,
                    actor="expert:"+task_id, binding=research_binding, state={}, before_call=before_web, assignment=assignment, worker=True)
                selected_tools.extend(automatic_web.tools)
                config = replace(config, tools=list(dict.fromkeys([*(config.tools or []), *[t.name for t in automatic_web.tools]])),
                    skills=list(dict.fromkeys([*(config.skills or []), "web-research"])) if automatic_web.tools else config.skills,
                    system_prompt=config.system_prompt + "\n本轮联网搜索已开启，已默认配发网页搜索和读取工具，按任务需要使用；本地任务无需联网。实际使用网页后登记 research_progress，并由主智能体复核。")
            if "web-research" in (config.skills or []) and not any(t.name in WEB_TOOL_NAMES for t in selected_tools):
                config = replace(config, skills=[s for s in config.skills if s != "web-research"])
            # Both native web paths charge the same request ledger; MCP and other caps remain independent.
            ledger_web_tools = {tool.name for tool in selected_tools if tool.name in WEB_TOOL_NAMES and not is_mcp_tool(tool)}
            if ledger_web_tools:
                other_limits = {name: value for name, value in child_app_config.subagents.tool_call_limits.items() if name not in ledger_web_tools}
                worker_app_config = child_app_config.model_copy(update={"subagents": child_app_config.subagents.model_copy(update={"tool_call_limits": other_limits})})
            config = replace(config, max_turns=max(config.max_turns, mode_budget.subagent_min_turns or 1), timeout_seconds=max(config.timeout_seconds, mode_budget.subagent_min_timeout_seconds or 1))
            child_context = None
            if recall_names:
                from app.ndt.memory.middleware import MEMORY_POLICY, MemoryContextMiddleware
                from app.ndt.memory.service import MemoryService
                child_memory = MemoryService(memory_context.service.sf, owner=owner,
                    project_id=memory_context.service.policy.project_id, thread_id=thread_id,
                    config=app_config.memory, actor=expert if expert != "temporary" else "temporary:" + str(role or "worker")[:100])
                child_context = MemoryContextMiddleware(child_memory, parent=memory_context,
                    owner_loop=memory_context.owner_loop, lead=False, recall_names=tool_names if expert == "temporary" else recall_names)
                selected_tools.extend(child_context.tools)
                if child_context.tools:
                    config = replace(config, system_prompt=config.system_prompt + "\n" + MEMORY_POLICY,
                        tools=list(dict.fromkeys([*(config.tools or []), *(tool.name for tool in child_context.tools)])))
            child = None
            resumed_stage = None
            mcp_tool_names = {tool.name for tool in selected_tools if is_mcp_tool(tool)}
            mcp_enabled = bool(mcp_tool_names)
            output_read_tools = [READ_TOOL_OUTPUT] if mcp_enabled else []
            upstream = dependency_reader.get()
            if upstream is not None:
                selected_tools.append(upstream)
                config = replace(config, tools=[*(config.tools or []), upstream.name])
            if approval_runtime is not None:
                from app.ndt.approvals import ApprovalMiddleware
                child = await approval_runtime.child(key=phase_key, assignment=assignment,
                    tools=[*[tool.name for tool in selected_tools], *output_read_tools], operations=worker_operations,
                    review_scope=node_contract["review_scope"] if node_contract else
                        {"task": assignment, **({"write_operations": sorted(set(write_operations))} if write_operations else {})},
                    read_tools=[*output_read_tools, *([upstream.name] if upstream is not None else [])])
                child.info["expert_role"] = expert
                if "budget_goal_ids" not in child.info:
                    order = (node_contract or {}).get("review_scope", {})
                    if not order and runtime is not None:
                        order = next((call.get("args", {}).get("action", {})
                            for message in reversed((getattr(runtime, "state", None) or {}).get("messages", []))
                            for call in getattr(message, "tool_calls", ()) if call["id"] == runtime.tool_call_id), {})
                    child.info["budget_goal_ids"] = list(order.get("user_goal_ids") or [])
                if document_preview:
                    child.info["document_preview"] = True
                if automatic_web is not None:
                    automatic_web.scope_state = child.info
                    automatic_web.legacy_binding = (owner, thread_id, getattr(operations, "project_id", ""), "expert:"+child.phase_id, "public-research")
                    automatic_web.on_batch = lambda active_batch: setattr(child, "batch", active_batch)
                if child.info.get("cleanup_incomplete"):
                    raise RuntimeError("Previous expert cleanup is incomplete; verify unknown effects before starting a new phase")
                old_task_id, task_id = task_id, child.phase_id
                child.info["acceptance"] = child.info.get("acceptance") or {
                    key: value for key, value in (node_contract or {}).items() if key in {"required_tools", "required_operations", "report_source"}}
                if child.info["acceptance"].get("report_source") != source_scope:
                    raise PermissionError("原委派绑定的分析结果已变化。")
                if not web_enabled:
                    child.info["require_stage_report"] = True
                    config = replace(config, system_prompt=config.system_prompt +
                        "\n结束前调用 stage_progress 报告原任务的实际交付与剩余缺口；complete 仅在原任务全部完成时使用。成功读取不是成果已保存的证明，交付仍须主智能体复核。")
                    if expert in {"ndt-plan-engineer", "ndt-report-writer"}:
                        config = replace(config, system_prompt=config.system_prompt +
                            "\n本次 stage_progress 的 document_body 必须携带完整 Markdown 业务正文（最多15000字符），"
                            "不要只在 summary 中声称已输出正文。document_body 不填显示边界，服务端会生成边界；"
                            "summary 仅写正文外的进展、来源缺口和待补充事项。起草任务必须交回实际正文，不能让主智能体根据摘要重写。"
                            "未要求起草或受阻无法起草时 document_body 填空并说明原因；只读报告预览完成时正文不可为空。")
                    if document_preview:
                        config = replace(config, system_prompt=config.system_prompt +
                            "\n通过 preview_sources.source_action_ids 提交正文实际采用的本轮成功读取 action_id，包含方案、标准、结果。"
                            "以已有报告为预览底稿时，读取其完整正文。工单列出固定版本时，按该版本逐页读取。"
                            "正文引用已发布结果时，在 preview_sources.published_result_ids 提交实际采用的 ID。")
                trace = DelegationTrace(task_id)
                for action in child.info.get("trace", []):
                    trace.record(action_id=action["action_id"], operation=action["operation"], state=action["state"],
                                 error_code=action["error_code"], references=action["output_refs"], elapsed_ms=action["elapsed_ms"])
                child.trace = trace
                config = replace(config, name=f"ndt-temporary-{task_id}" if expert == "temporary" else config.name,
                                 system_prompt=config.system_prompt.replace(old_task_id, task_id))
                if child.info.get("returned_to_lead"):
                    return await child.withdrawn_result(expert, config.name)
                if child.info.get("response") is not None and child.info["status"] == "completed":
                    return child.info["response"]
                if child.restoring and child.info.get("resume_mode") == "continue":
                    resume_id = child.info.get("resume_approval_id") or next((row["approval_id"] for row in reversed(approval_runtime.approvals)
                        if row["phase_id"] == child.phase_id and row["state"] in {"pending", "decided"}
                        and (row["proposal"]["arguments"].get("trigger") == "execution_limit" or
                             row["proposal"]["arguments"].get("trigger") is None and row["proposal"]["reason_code"] == "graph_checkpoint")
                        and row["proposal"]["binding"]["stage"] == child.info["stage"]), None)
                    if resume_id is None:
                        raise RuntimeError("Missing saved execution limit approval")
                    child.info["resume_approval_id"] = resume_id
                    row = await approval_runtime.store.get(resume_id)
                    choice, approved = await approval_runtime.resolve(row, return_row=True)
                    if choice == "return_to_lead":
                        return await child.withdrawn_result(expert, config.name)
                    resumed_stage = (choice, approved)
            if operations is not None and operations.conversation_inputs:
                task += ("\n分析范围限于本轮已存入项目的检测附件版本。IAE 以当前部署的 Windows 或 Linux SDK 为准。"
                         "用户未指定 IAE 参数时使用 SDK 默认，明确指定时按版本化 SOP 传入覆盖项并预检。"
                         "以下为已验证的附件引用：\n" + json.dumps(operations.conversation_inputs.model_dump(mode="json"), ensure_ascii=False))
            context = {"user_id": owner, "ndt_delegation_trace": trace, "ndt_task_id": task_id}
            batch = None
            response = None
            failure_to_raise = None
            scope_task = task
            execution_finished = None
            try:
                if web_enabled:
                    limits = {name: limit for name, limit in WEB_RESEARCH_LIMITS[web_research_depth or "standard"].items() if name in {tool.name for tool in selected_tools}}
                    if research_id and not (child and child.restoring and child.info.get("batch")):
                        limits = await research_run.authorize_next_batch(research_id, research_binding, limits, assignment, goals=research_goals)
                        if limits is None:
                            response = {"expert": expert, "worker_id": config.name, "execution_status": "not_started",
                                        "stage_outcome": "blocked", "answer": "本次续查额度未获批准，已保留原批次的证据与缺口。"}
                            if child is not None:
                                child.info["status"] = "not_started"
                            return response
                    batch = (research_run.restore_batch(child.info["batch"], limits=limits) if child is not None and child.restoring and child.info.get("batch")
                             else research_run.begin(research_id=research_id, binding=research_binding, goals=research_goals, assignment=assignment, limits=limits))
                    if child is not None:
                        child.batch = batch
                    if resumed_stage is not None:
                        choice, approved = resumed_stage
                        if choice != "stop":
                            await approval_runtime.apply_stage(approved, choice, child)
                        child.info.pop("resume_mode", None)
                        child.info.pop("resume_approval_id", None)
                        await approval_runtime.persist()
                        resumed_stage = None
                    web_tool_limits = batch.grant
                    web_audit = batch.audit
                    task += batch.prompt()
                    if not any(batch.grant.values()):
                        batch.stop_reason = "run_budget_unavailable"
                        answer = "本次研究的资源额度暂不可用；保留已核实结果与剩余问题。"
                        response = {"expert": expert, "worker_id": config.name, "answer": answer, "execution_status": "not_started", "research": batch.result(answer), "web_audit": web_audit, "web_tool_limits": web_tool_limits}
                        return response
                    config = replace(config, tools=[*(config.tools or []), "research_progress"])
                    selected_tools.append(batch.progress_tool())
                if automatic_web is None:
                    selected_tools = search_scoped_web_tools(selected_tools, task=scope_task, audit=web_audit if web_enabled else None, research=batch)
                extra_middlewares = [child_context] if child_context else []
                if resumed_stage is not None:
                    choice, approved = resumed_stage
                    if choice != "stop":
                        await approval_runtime.apply_stage(approved, choice, child)
                    child.info.pop("resume_mode", None)
                    child.info.pop("resume_approval_id", None)
                    await approval_runtime.persist()
                if operations is not None:
                    context["project_id"] = operations.project_id
                    extra_middlewares.append(middleware(worker_operations, recover_context=False))
                else:
                    extra_middlewares.append(StandaloneKnowledgeGuard(thread_id))
                extra_middlewares.append(DynamicContextMiddleware(agent_name="ndt", app_config=worker_app_config, memory_scope=context))
                extra_middlewares.append(ResearchMiddleware(research_run, batch=batch))
                if automatic_web is not None:
                    extra_middlewares.append(automatic_web)
                if child is not None:
                    extra_middlewares.insert(0, ApprovalMiddleware(approval_runtime, child=child))
                scoped_outputs = None
                if mcp_enabled:
                    from deerflow.config.paths import get_paths
                    scoped_outputs = ScopedToolOutputs(
                        scope={"user_id": owner, "thread_id": thread_id, "project_id": context.get("project_id"), "ndt_task_id": task_id},
                        storage_root=get_paths().thread_dir(thread_id, user_id=owner).resolve() / "tool-output-cache",
                    )
                from app.ndt.kb.handoff import KnowledgeSearchContextMiddleware
                from deerflow.subagents.config import resolve_subagent_model_name
                expert_model = worker_app_config.get_model_config(
                    resolve_subagent_model_name(config, model_name, app_config=worker_app_config)
                )
                extra_middlewares.append(KnowledgeSearchContextMiddleware(standard_image_budget=(
                    worker_app_config.memory.engineering if expert_model and expert_model.supports_vision else None
                )))
                executor = SubagentExecutor(config, selected_tools, app_config=worker_app_config, parent_model=model_name, thread_id=thread_id, runtime_context=context, extra_middlewares=extra_middlewares, managed_retries=True,
                                           **({"execution_controller": child} if child is not None else {}),
                                           **({"scoped_tool_outputs": scoped_outputs} if scoped_outputs is not None else {}))
                execution_trace = (getattr(runtime, "context", None) or {}).get("__execution_trace")
                if execution_trace is not None:
                    executor.execution_observer = execution_trace.callback(
                        actor=task_id, label=role if expert == "temporary" else config.name,
                        parent_id=getattr(runtime, "tool_call_id", None),
                    )
                def start_research(started):
                    batch.handoff_at = min(batch.handoff_at, started + config.timeout_seconds - min(30, config.timeout_seconds / 5))

                # The node's durable ID belongs to its delegation, not each tool
                # invoked by the worker. A child's approval middleware assigns its own IDs.
                parent_call = current_tool_execution_id.set("")
                try:
                    task_id = executor.execute_async(task, task_id=task_id, queue_deadline=queue_deadline,
                                                     on_start=start_research if batch is not None else None)
                finally:
                    current_tool_execution_id.reset(parent_call)
                async with asyncio.timeout(None) as watchdog:
                    while True:
                        result = get_background_task_result(task_id)
                        if result is None:
                            raise RuntimeError("Expert task unavailable")
                        started = getattr(result, "execution_started_monotonic", None)
                        if started is None and time.monotonic() >= queue_deadline:
                            result.expire_queue()
                            started = result.execution_started_monotonic
                        if result.status.is_terminal:
                            watchdog.reschedule(None)
                            if result.status == SubagentStatus.WAITING_APPROVAL:
                                response = {"expert": expert, "worker_id": config.name, "answer": "已保存阶段进度，等待用户授权。", "execution_status": "waiting_approval"}
                                if batch is not None:
                                    response.update(research=batch.result(response["answer"]), web_audit=web_audit, web_tool_limits=web_tool_limits)
                                return response
                            if result.status == SubagentStatus.TIMED_OUT:
                                if getattr(result, "queue_timed_out", False):
                                    raise _ExpertQueueTimeout("专家排队超时，任务尚未开始。")
                                raise TimeoutError("Expert timed out")
                            if result.status != SubagentStatus.COMPLETED:
                                logger.error("NDT expert failed expert=%s task_id=%s status=%s", expert, task_id, result.status)
                                raise RuntimeError("Expert task failed")
                            if not result.result or result.result.strip() in {"No response generated", "No text content in response"}:
                                raise RuntimeError("Expert finished without a usable response")
                            if operations is not None:
                                await operations.revalidate_evidence()
                            response = {"expert": expert, "worker_id": config.name, "answer": result.result, "execution_status": "completed", **({"role": role} if expert == "temporary" else {})}
                            if child is None and expert in EXPERT_SKILLS and expert != "ndt-quality-reviewer" and result.result.lstrip().startswith("{"):
                                try:
                                    submitted = json.loads(result.result)
                                except ValueError:
                                    submitted = None
                                if isinstance(submitted, dict) and "schema_version" in submitted:
                                    try:
                                        outcome = WorkerSubmission.model_validate(submitted)
                                        response.update(answer=outcome.summary, stage_outcome=outcome.outcome, stage_remaining=outcome.remaining)
                                    except ValueError:
                                        response.update(answer="专家返回的阶段结论与缺项未通过字段校验。",
                                            stage_outcome="blocked", stage_remaining=["需重新提交有效的阶段结论。"])
                            if child is not None:
                                stage_report = child.info.get("stage_report") or {}
                                if stage_report.get("outcome"):
                                    response["stage_outcome"] = stage_report["outcome"]
                                    response["stage_remaining"] = stage_report.get("remaining", [])
                                if document_preview and stage_report.get("document_body"):
                                    response["preview_sources"] = stage_report.get("preview_sources", {})
                                if "findings" in stage_report:
                                    response["quality_submission"] = {"summary": stage_report["summary"], "findings": stage_report["findings"]}
                                if approval_runtime.state.get("stopped"):
                                    response["stage_outcome"] = "stopped"
                            if web_enabled:
                                response.update(web_audit=web_audit, web_tool_limits=web_tool_limits)
                                response["research"] = batch.result(result.result)
                            if expert == "ndt-standards-expert" and worker_operations is not None:
                                if allow_web:
                                    evidence_status = "web_authorized_unverified"
                                elif not worker_operations.standard_search_calls:
                                    evidence_status = "local_search_not_run"
                                else:
                                    evidence_status = "local_evidence_found" if worker_operations.standard_evidence_count else "no_local_evidence"
                                response.update(
                                    standard_search_audit_version=STANDARD_SEARCH_AUDIT_VERSION,
                                    standard_search_calls=worker_operations.standard_search_calls,
                                    standard_evidence_count=worker_operations.standard_evidence_count,
                                    standard_generations=worker_operations.standard_generations,
                                    evidence_status=evidence_status,
                                )
                            return response
                        if started is not None and watchdog.when() is None:
                            remaining = max(0, started + config.timeout_seconds + 60 - time.monotonic())
                            watchdog.reschedule(asyncio.get_running_loop().time() + remaining)
                        await asyncio.sleep(0.2)
            except (RuntimeError, TimeoutError) as exc:
                stop_reason = "queue_timeout" if isinstance(exc, _ExpertQueueTimeout) else (
                    "worker_timeout" if isinstance(exc, TimeoutError) else "worker_failed")
                if batch is not None:
                    batch.stop_reason = stop_reason
                    logger.error("Research batch interrupted expert=%s reason=%s", expert, stop_reason)
                    answer = "本批研究执行中断，已保留来源与检索记录；尚未完成的部分需要继续核验。"
                    response = {"expert": expert, "worker_id": config.name, "answer": answer, "execution_status": "failed", "research": batch.result(answer), "web_audit": web_audit, "web_tool_limits": web_tool_limits}
                    response["failure_reason"] = stop_reason
                    return response
                else:
                    logger.error("NDT expert interrupted expert=%s reason=%s", expert, stop_reason)
                    response = {"expert": expert, "worker_id": config.name, "answer": "专家执行失败；未将未验证输出作为任务结果。", "execution_status": "failed"}
                    response["failure_reason"] = stop_reason
                    failure_to_raise = exc
            finally:
                execution_finished = time.monotonic()
                if response is not None and expert == "temporary":
                    response["tools"] = list(dict.fromkeys([*tool_names,
                        *([t.name for t in automatic_web.tools if t.name in WEB_TOOL_NAMES] if automatic_web else [])]))
                result = get_background_task_result(task_id)
                if result is not None:
                    cancelled = await _wait_for_delegate_cleanup(task_id, result)
                    if getattr(result, "cleanup_incomplete", False):
                        if child is not None:
                            with approval_runtime.state_lock:
                                child.info.update(status="failed", cleanup_incomplete=True, effect_status="unknown")
                                child.info.pop("resume_mode", None)
                                child.info.pop("resume_approval_id", None)
                        from app.ndt.planning import record_plan_unknown_effect
                        record_unknown = record_plan_unknown_effect.get()
                        try:
                            if record_unknown is not None:
                                await record_unknown(task_id, approval_runtime.store.run_id if approval_runtime is not None else None)
                        finally:
                            if child is not None:
                                await approval_runtime.persist()
                        if response is not None:
                            response.update(execution_status="failed", cleanup_incomplete=True,
                                            effect_status="unknown", usage_complete=False,
                                            answer="专家取消清理超时；在途操作的实际结果未知。已阻止本阶段自动重试，请先核验实际结果。")
                        logger.error("Expert cleanup incomplete task_id=%s; actual execution remains isolated", task_id)
                        # Report the known snapshot now; later callbacks reconcile
                        # only newly observed records through the same recorder.
                        known = SimpleNamespace(usage_reported=False, token_usage_records=list(result.token_usage_records))
                        _report_subagent_usage(runtime, known)
                        result.usage_reported = known.usage_reported
                        known_count = len(known.token_usage_records) if known.usage_reported else 0
                        owner_loop = asyncio.get_running_loop()

                        def report_late_usage(finished):
                            late = list(finished.token_usage_records[known_count:])
                            if late:
                                proxy = SimpleNamespace(usage_reported=False, token_usage_records=late)
                                try:
                                    owner_loop.call_soon_threadsafe(_report_subagent_usage, runtime, proxy)
                                except RuntimeError:
                                    logger.error("Late expert usage cannot reach its closed parent loop task_id=%s records=%s", task_id, late)

                        result.add_finish_callback(report_late_usage)
                    else:
                        _report_subagent_usage(runtime, result)
                    if response is None and runtime is not None and not result.cancel_event.is_set():
                        _cache_subagent_usage(runtime.tool_call_id, _summarize_usage(result.token_usage_records))
                    cleanup_background_task(task_id)
                    if automatic_web is not None and automatic_web.batch is not None:
                        automatic_web.batch.close()
                        await automatic_web._persist()
                    if batch:
                        batch.close()
                        if response is not None and "research" in response:
                            response["research"] = batch.result(response["answer"])
                    if cancelled:
                        raise asyncio.CancelledError
                elif batch:
                    batch.close()
                    if response is not None:
                        response["research"] = batch.result(response["answer"])
                if batch and response is not None:
                    # Mixed workers can also return artifact locations or project
                    # operation results. Preserve those as unreviewed task output.
                    if result is not None and any(call.get("name") not in {*WEB_TOOL_NAMES, "research_progress"}
                                                  for message in getattr(result, "ai_messages", None) or [] for call in message.get("tool_calls", [])):
                        response["other_work_unreviewed"] = {"status": "unreviewed", "output": response["answer"],
                                                             "note": "Mixed worker output for locating artifacts or operation records; not verified web facts. Validate separately before use."}
                    # Freeform worker summaries are not evidence for the lead.
                    response["answer"] = response["research"]["summary"]

                if automatic_web is not None and automatic_web.batch is not None:
                    automatic_web.batch.close()
                    web_enabled = True
                    if response is not None:
                        if any(call.get("name") not in {*WEB_TOOL_NAMES, "research_progress", "stage_progress"}
                               for message in getattr(result, "ai_messages", None) or [] for call in message.get("tool_calls", [])):
                            response["other_work_unreviewed"] = {"status": "unreviewed", "output": response["answer"],
                                "note": "Mixed worker delivery; validate project writes and artifacts separately from reviewed web facts."}
                        response.update(web_audit=automatic_web.batch.audit, web_tool_limits=automatic_web.batch.grant,
                            research=automatic_web.batch.result(response["answer"]))
                        response["answer"] = response["research"]["summary"]
                        if expert == "ndt-standards-expert":
                            response["evidence_status"] = "web_authorized_unverified"
                if response is not None:
                    if child is not None:
                        response["execution_authorizations"] = list(child.info.get("write_authorizations", {}).values())
                        response["permission_denials"] = list(child.info.get("permission_denials", {}).values())
                        if response["execution_authorizations"]:
                            response["execution_authorization_notice"] = (
                                "服务端核实：本子任务的写操作已触发执行审批，获得用户确认后才执行。一次性授权也是用户审批，"
                                "不是无需审批。下方模型摘要若声称未触发审批、无需审批或未暂停，该说法与实际记录矛盾，必须纠正；执行授权不构成工程批准。")
                    ai_messages, usage_records, tool_results, call_stats = _delegate_receipt_records(result, child)
                    tool_limits = {item["tool"]: item["limit"] for row in tool_results
                                   if isinstance(item := row.get("tool_budget_exhausted"), dict) and "tool" in item and "limit" in item}
                    if child is not None and child.info.get("budget_handoff"):
                        response["budget_handoff"] = child.info["budget_handoff"]
                    elif tool_limits and response.get("stage_outcome") != "complete":
                        remaining = (child.info.get("stage_report") or {}).get("remaining", []) if child else []
                        response["budget_handoff"] = {"limits": tool_limits, "remaining": remaining}
                    # Attribution resumes from the persisted child snapshot;
                    # the RunJournal above still receives only this phase's calls.
                    if result is not None and runtime is not None and not result.cancel_event.is_set():
                        _cache_subagent_usage(runtime.tool_call_id, _summarize_usage(usage_records))
                    timing = _delegate_receipt_timing(result, child, queued_at=queued_at,
                                                     execution_started=execution_started, execution_finished=execution_finished)
                    observed_tool_ids = {entry.get("tool_call_id") for entry in tool_results}
                    response["delegation_receipt"] = build_delegation_receipt(
                        delegation_id=task_id,
                        fingerprint=task_fingerprint or "",
                        expert=expert,
                        role=role,
                        execution_status=response["execution_status"],
                        trace=trace,
                        ai_messages=ai_messages,
                        tool_results=tool_results,
                        mcp_tool_names=mcp_tool_names,
                        usage_records=usage_records,
                        call_stats=call_stats,
                        queue_ms=timing["queue"],
                        execution_ms=timing["execution"],
                        cleanup_ms=timing["cleanup"],
                        elapsed_ms=timing["elapsed"],
                        web_enabled=any(call.get("name") in WEB_TOOL_NAMES and call.get("id") in observed_tool_ids
                                        for message in ai_messages for call in message.get("tool_calls", [])),
                    )
                    if "failure_reason" in response:
                        response["delegation_receipt"]["failure_reason"] = response["failure_reason"]
                    if response.get("failure_reason") == "queue_timeout":
                        response["effect_status"] = response["delegation_receipt"]["effect_status"] = "not_started"
                    if getattr(result, "cleanup_incomplete", False):
                        response["delegation_receipt"].update(cleanup_incomplete=True, effect_status="unknown")
                        response["delegation_receipt"]["usage"]["complete"] = False
                    if response["execution_status"] == "completed":
                        from app.ndt.kb.runtime import knowledge_handoff
                        claims = (child.info.get("stage_report") or {}).get("knowledge_claims", []) if child else []
                        evidence = await asyncio.to_thread(knowledge_handoff, owner, ai_messages, tool_results,
                            store=knowledge_handoffs, claims=claims,
                            access=(child.info.get("stage_report") or {}).get("knowledge_access", {}) if child else {})
                        if child and (child.info.get("stage_report") or {}).get("knowledge_binding_status") == "failed":
                            evidence = {"schema_version": "ndt-knowledge-handoff-v2", "status": "unavailable",
                                "reason": "claim_bindings_failed"}
                        if evidence is not None:
                            response["knowledge_evidence"] = evidence
                if child is not None:
                    with approval_runtime.state_lock:
                        child.info["trace"] = trace.snapshot()
                        if response is not None and response["execution_status"] == "completed":
                            child.info["response"] = response
                    await approval_runtime.persist()

            if failure_to_raise is not None:
                raise DelegationExecutionError(str(failure_to_raise), response["delegation_receipt"]) from failure_to_raise
        finally:
            slots.release()

    async def delegate(expert, task, *, runtime=None, role=None, tool_names=(), allow_web=False, web_research_depth=None,
                       research_id=None, research_goals=(), write_operations=(), review_target_ids=(), review_documents=(),
                       stage=None, document_acceptance=None):
        from app.ndt.approvals import digest, plan_node_acceptance, plan_node_identity

        if str(require_current_user().id) != owner:
            raise PermissionError("Delegation identity mismatch")
        if expert in unavailable:
            raise ExpertSkillUnavailable(unavailable[expert])
        if review_target_ids:
            task += "\n本次复核目标（不可变引用）：" + json.dumps(sorted(set(review_target_ids)), ensure_ascii=False)
        if review_documents:
            task += "\n已绑定的成果复核版本。逐项使用 draft_read 的 deliverable_id 和 version_id，不得替换为当前版或其他成果：" + json.dumps(
                list(review_documents), ensure_ascii=False, sort_keys=True)
        if preview_only and preview_source is not None and expert == "ndt-report-writer":
            task += "\n" + preview_source.read_instruction()
            if any("section" in document for document in review_documents):
                task += ("\n存在 section 时，只核验指定章节。使用该章节 start 作为 draft_read 的 offset，"
                         "按返回的 next_offset 读到 end，end 为不含终点的原文字符位置。"
                         "不得把章节结论扩大为整稿结论。section.issue 表示当前版本无法按该标题定位。")
        if document_acceptance and document_acceptance.kind == "plan" and document_acceptance.required_rows:
            task += "\n保存前逐项核对受检对象表。编号应完整填写在试件编号列，每项一行。"
            if document_acceptance.registered_specimen_scope:
                task += "使用 project 查询登记的完整试件清单。"
        if document_acceptance and document_acceptance.kind == "report" and document_acceptance.intent == "preview":
            task += ("\n交回未保存的可编辑报告正文。没有已发布的检测结果时，仍可交付现有事实支持的报告框架，"
                     "把结果、分析、结论留待补充，不能把摘要当作正文。")
        if operations is not None:
            # Cached executor output never bypasses current evidence access.
            await operations.revalidate_evidence()
        conversation_inputs = None
        if operations is not None and operations.conversation_inputs:
            conversation_inputs = operations.conversation_inputs.model_dump(mode="json")
        state_revision, mutation_active = operations._delegation_state.snapshot() if operations is not None else (0, False)
        fingerprint = delegation_fingerprint(
            owner=owner,
            thread_id=thread_id,
            project_id=getattr(operations, "project_id", None),
            expert=expert,
            task=task,
            role=role,
            tool_names=tuple(tool_names),
            allow_web=allow_web,
            web_research_depth=web_research_depth,
            research_goals=tuple(research_goals),
            conversation_inputs=conversation_inputs,
            state_revision=state_revision,
            write_operations=tuple(write_operations),
            document_acceptance=document_acceptance.model_dump(mode="json") if document_acceptance else None,
        )
        identity = [getattr(runtime, "tool_call_id", None) or fingerprint, plan_node_identity.get()]
        phase_key = digest([*identity, stage] if stage else identity)
        resume_phase_id = None
        if approval_runtime is not None and not approval_runtime.pending():
            with approval_runtime.state_lock:
                resume_phase_id = next((p["phase_id"] for p in approval_runtime.state["children"].values()
                    if p.get("key") == phase_key and p.get("status") == "waiting_approval"), None)

        async def run():
            return await execute_delegate(
                expert,
                task,
                runtime=runtime,
                role=role,
                tool_names=tool_names,
                allow_web=allow_web,
                web_research_depth=web_research_depth,
                research_id=research_id,
                research_goals=research_goals,
                task_fingerprint=fingerprint,
                write_operations=write_operations,
                phase_key=phase_key,
                document_acceptance=document_acceptance,
            )

        # Each plan node owns its phase, acceptance criteria and recovery receipt.
        # Continuations and in-flight mutations also bypass request-local reuse.
        if plan_node_identity.get() or research_id or mutation_active:
            response = await run()
        else:
            response = await delegation_registry.run(fingerprint, run,
                state=operations._delegation_state if operations is not None else None, state_revision=state_revision,
                resume_phase_id=resume_phase_id)
        if (response.get("delegation_receipt", {}).get("reused")
                and response.get("knowledge_evidence", {}).get("status") == "available"):
            from app.ndt.kb.retrieval import read_evidence_batch
            from app.ndt.kb.schemas import EvidenceRead
            response["knowledge_evidence"]["sources"] = await asyncio.to_thread(read_evidence_batch, owner,
                [EvidenceRead(reference=source["reference"], purpose="external_model")
                 for source in response["knowledge_evidence"]["sources"]])
            if len(json.dumps(response["knowledge_evidence"]["sources"], ensure_ascii=False)) > 64000:
                response["knowledge_evidence"].pop("sources")
                response["knowledge_evidence"].update(status="unavailable", reason="source_size_limit")
        if operations is not None:
            response = await operations.review_report_delivery(response)
        if expert in EXPERT_SKILLS and response.get("delegation_receipt", {}).get("task_fingerprint"):
            contract = plan_node_acceptance.get() or {}
            handoff = build_expert_handoff(response, contract.get("review_scope", {}), contract.get("upstream_handoffs", ()),
                                            contract.get("unbound_dependencies", ()), requested=review_target_ids,
                                            review_documents=review_documents)
            response = {**response, "expert_handoff": handoff.model_dump(mode="json", exclude_none=True)}
            if handoff.quality_review:
                response["answer"] = review_text(handoff.quality_review)
        if operations is not None:
            if approval_runtime is not None and "report_delivery" in response:
                phase_id = response.get("delegation_receipt", {}).get("delegation_id")
                with approval_runtime.state_lock:
                    child_info = approval_runtime.state["children"].get(phase_id)
                    if child_info is not None:
                        child_info["response"] = response
                await approval_runtime.persist()
        return response

    delegate.available_tools = tuple(sorted(available_tools))
    delegate.unavailable_experts = unavailable
    delegate.reviewed_research = research_run.reviewed_handoff
    return delegate


def standalone_delegate_tool(delegate, *, plan_store=None):
    """Use the same executor and durable temporary-worker plans without project services."""
    from langchain.tools import ToolRuntime
    from langchain_core.tools import StructuredTool

    from app.ndt.planning import PlanConflictError, PlanNotFoundError, execute_persisted_plan, plan_summary
    from app.ndt.tools import ActionInput, PlanNode, TemporaryDelegateInput, action_tool_description, action_tool_schema

    async def execute_delegate(action, runtime):
        result = {"action_id": uuid4().hex, "state": "succeeded", "error_code": None, "data": None}
        try:
            research_args = {key: getattr(action, key) for key in ("research_id", "research_goals") if getattr(action, key)}
            result["data"] = await delegate("temporary", action.task, role=action.role, tool_names=action.tools, runtime=runtime, **research_args)
            if result["data"].get("execution_status") == "failed":
                result.update(state="failed", error_code="tool_failed")
            elif result["data"].get("execution_status") == "not_started":
                result.update(state="blocked", error_code="research_budget_unavailable")
            elif result["data"].get("execution_status") == "waiting_approval":
                result.update(state="waiting_approval", error_code=None)
        except ResearchGoalsChanged as exc:
            result.update(state="failed", error_code="research_goals_changed", data={"message": str(exc)})
        except InvalidToolSelection as exc:
            result.update(state="failed", error_code="permission_denied", data=exc.data)
        except PermissionError:
            result.update(state="failed", error_code="permission_denied")
        except TimeoutError:
            result.update(state="failed", error_code="tool_timeout")
        except DelegationExecutionError as exc:
            result.update(state="failed", error_code="tool_failed", delegation_receipt=exc.receipt)
        except GraphBubbleUp:
            raise
        except Exception:
            logger.exception("Standalone NDT worker failed")
            result.update(state="failed", error_code="tool_failed")
        return result

    def validate_nodes(nodes):
        if any(node.worker != "temporary" or "ndt_action" in node.tools for node in nodes):
            raise PermissionError("Standalone plans may only use temporary workers without project tools")

    async def execute(action, runtime: ToolRuntime = None):
        action = ActionInput(action=action).action
        if action.operation == "delegate_temporary":
            return await execute_delegate(action, runtime)
        result = {"action_id": uuid4().hex, "state": "succeeded", "error_code": None, "data": None}
        try:
            if plan_store is None:
                raise PermissionError("Standalone plan persistence is unavailable")
            if action.list_saved:
                rows, next_offset = await plan_store.list(limit=action.list_limit, offset=action.list_offset, include_completed=action.include_completed)
                result["data"] = {"plans": [plan_summary(row) for row in rows], "next_offset": next_offset}
            elif action.inspect_plan_id is not None:
                result["data"] = await plan_store.inspect(action.inspect_plan_id, node_id=action.inspect_node_id,
                    offset=action.inspect_offset, max_chars=action.inspect_max_chars,
                    expected_hash=action.inspect_answer_sha256, expected_revision=action.expected_revision)
            elif action.steps:
                result["data"] = {
                    "steps": action.steps,
                    "human_confirmation_points": ["missing_parameters", "engineering_conclusions", "approve", "finalize"],
                }
            else:
                async def execute_node(node_action):
                    return await execute_delegate(TemporaryDelegateInput.model_validate(node_action), runtime)

                result["data"] = await execute_persisted_plan(
                    action,
                    store=plan_store,
                    execute_action=execute_node,
                    node_factory=PlanNode.model_validate,
                    validate_nodes=validate_nodes,
                )
                if result["data"]["status"] == "failed":
                    result.update(state="failed", error_code="plan_failed")
                elif result["data"]["status"] == "waiting_approval":
                    result.update(state="waiting_approval", error_code=None)
                elif result["data"]["status"] == "review_required":
                    result.update(state="blocked", error_code="plan_review_required")
                elif result["data"]["status"] == "blocked":
                    result.update(state="blocked", error_code="plan_blocked")
        except PlanNotFoundError:
            result.update(state="failed", error_code="resource_unavailable")
        except PlanConflictError:
            result.update(state="failed", error_code="stale_version")
        except PermissionError:
            result.update(state="failed", error_code="permission_denied")
        except Exception:
            logger.exception("Standalone NDT plan failed")
            result.update(state="failed", error_code="tool_failed")
        return result

    allowed = frozenset({"delegate_temporary", "plan"} if plan_store is not None else {"delegate_temporary"})
    description = action_tool_description(allowed) + " Standalone plan nodes must use temporary workers and cannot request ndt_action."
    return StructuredTool.from_function(name="ndt_action", description=description, args_schema=action_tool_schema(allowed, getattr(delegate, "available_tools", None)), coroutine=execute)
