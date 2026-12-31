"""NDT specialists use the shared executor with project-scoped tools only."""

import asyncio
import json
import logging
from dataclasses import replace
from typing import get_args
from uuid import uuid4

import yaml
from langgraph.errors import GraphBubbleUp

from app.ndt.delegation import DelegationExecutionError, DelegationRegistry, InvalidToolSelection, delegation_fingerprint
from app.ndt.integrations import WEB_TOOL_NAMES, temporary_tools, web_tools
from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS, standalone_tools
from app.ndt.research import ResearchGoalsChanged, ResearchRun
from app.ndt.roles import (
    EXPERT_AUXILIARY_SKILLS,
    EXPERT_DRAFT_KINDS,
    EXPERT_POLICY,
    EXPERT_SKILLS,
    ExpertName,
    ExpertSkillUnavailable,
    expert_skill_names,
    migrate_search_skills,
)
from app.ndt.tool_protocol import action_of
from app.ndt.worker_context import execution_of
from app.ndt.worker_runner import (
    ReceiptAssembler,
    WorkerConfigurator,
    WorkerEnvironment,
    WorkerRunner,
    _assignment_goal_ids,
    _selected_task_inputs,
    expert_tool_names,
)
from deerflow.runtime.user_context import require_current_user
from deerflow.skills.storage import get_or_new_skill_storage
from deerflow.skills.tool_policy import allowed_tool_names_for_skills
from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.registry import apply_subagent_overrides
from deerflow.tools.ndt_protocol import EXPERT_TOOLS
from deerflow.tools.scoped_tool_outputs import READ_TOOL_OUTPUT

logger = logging.getLogger(__name__)
__all__ = ["EXPERT_SKILLS", "expert_configs", "load_expert_prompts", "make_delegate", "standalone_delegate_tool"]


def _public_composition(runtime, control, research, *, expert, task, role, tool_names,
                        allow_web, research_id, research_goals, write_operations, output_refs):
    from app.ndt.json_utils import canonical_json_hash
    state = getattr(runtime, "state", None) or {}
    for message in reversed(state.get("messages", [])):
        for call in getattr(message, "tool_calls", ()):
            if call["id"] != getattr(runtime, "tool_call_id", None):
                continue
            if "ndt_dispatches" in state:
                binding = state["ndt_dispatches"].get(call["id"], {})
                descriptor = binding.get("composition")
                scope, validated = binding.get("scope"), binding.get("validated")
            else:
                # A paused tool checkpoint may predate explicit dispatch records.
                descriptor = message.additional_kwargs.get("ndt_public_composition", {}).get(call["id"])
                scope = message.additional_kwargs.get("ndt_dispatch_scope")
                validated = message.additional_kwargs.get("ndt_delivery_validated")
            if descriptor is None:
                return None, None
            action = action_of(call)
            if (control is None or expert != "temporary" or tool_names or allow_web or research_id
                    or research_goals or write_operations or output_refs
                    or scope != descriptor.get("scope_key")
                    or validated is not True
                    or canonical_json_hash(action) != descriptor.get("action_sha256")
                    or action.get("operation") != "delegate_temporary" or action.get("task") != task
                    or action.get("role") != role or action.get("tools") != []
                    or action.get("user_goal_ids") != descriptor.get("goal_ids")):
                raise PermissionError("Composition is not the server-issued empty-tool work order")
            return descriptor, research.validate_composition(control.task_contract, descriptor)
    return None, None


_PROJECT_REGISTRATION_POLICY = (
    "当交付依赖项目检测方法或登记试件时，用 get_project 读取本项目 registered_inputs。"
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
                tools=[*sorted(expert_tool_names(name)), *[tool.name for tool in web_tools(app_config)]],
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


def _document_task(task, expert, review_target_ids, review_documents, document_acceptance, preview_source):
    """Bind document constraints before computing the worker's stable assignment identity."""
    if review_target_ids:
        task += "\n本次复核目标（不可变引用）：" + json.dumps(sorted(set(review_target_ids)), ensure_ascii=False)
    if review_documents:
        task += "\n已绑定的成果复核版本。逐项使用 read_draft 的 deliverable_id 和 version_id，不得替换为当前版或其他成果：" + json.dumps(
            list(review_documents), ensure_ascii=False, sort_keys=True)
    if preview_source is not None and expert == "ndt-report-writer":
        task += "\n" + preview_source.read_instruction()
        if any("section" in document for document in review_documents):
            task += ("\n存在 section 时，只核验指定章节。使用该章节 start 作为 read_draft 的 offset，"
                     "按返回的 next_offset 读到 end，end 为不含终点的原文字符位置。"
                     "不得把章节结论扩大为整稿结论。section.issue 表示当前版本无法按该标题定位。")
    if document_acceptance and document_acceptance.kind == "plan" and document_acceptance.required_rows:
        task += "\n保存前逐项核对受检对象表。编号应完整填写在试件编号列，每项一行。"
        if document_acceptance.registered_specimen_scope:
            task += "使用 get_project 查询登记的完整试件清单。"
    if document_acceptance and document_acceptance.kind == "report" and document_acceptance.intent == "preview":
        task += ("\n交回未保存的可编辑报告正文。没有已发布的检测结果时，仍可交付现有事实支持的报告框架，"
                 "把结果、分析、结论留待补充，不能把摘要当作正文。")
    return task


def make_delegate(operations, *, prompts, app_config, model_name, middleware, integrations=(), owner=None, thread_id=None,
                  research_run=None, execution_mode="standard", approval_runtime=None, memory_context=None, knowledge_handoffs=None, web_search_enabled=False, available_skills=None, preview_source=None, thinking_enabled=True):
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
    if (getattr(approval_runtime, "task_contract", None) or {}).get("inputs"):
        from app.ndt.conversation_files import read_conversation_file

        catalog[read_conversation_file.name] = read_conversation_file
    # Control helpers must come from the server, never an external MCP catalog.
    for reserved_name in (READ_TOOL_OUTPUT, "read_dependency", "tool_search"):
        catalog.pop(reserved_name, None)
    if operations is not None:
        catalog.update({tool.name: tool for tool in operations.expert_tools("temporary")})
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
                    "exempt_tools": list(dict.fromkeys([*app_config.tool_output.exempt_tools, *sorted(EXPERT_TOOLS), "read_dependency", "memory_search", "memory_get", *WEB_TOOL_NAMES, *sorted(KNOWLEDGE_OPERATIONS)])),
                }
            ),
        }
    )

    environment = WorkerEnvironment(
        operations=operations, app_config=app_config, model_name=model_name, middleware=middleware,
        research_run=research_run, memory_context=memory_context, knowledge_handoffs=knowledge_handoffs, web_search_enabled=web_search_enabled,
        available_skills=available_skills, missing_web_skill=missing_web_skill, integrations=integrations, slots=slots,
        mode_budget=mode_budget, configs=configs, catalog=catalog, recall_names=recall_names,
        available_tools=available_tools, child_app_config=child_app_config, preview_only=preview_only, thinking_enabled=thinking_enabled,
    )

    async def delegate(expert, task, *, runtime=None, role=None, tool_names=(), allow_web=False, web_research_depth=None,
                       research_id=None, research_goals=(), write_operations=(), review_target_ids=(), review_documents=(),
                       stage=None, document_acceptance=None, output_refs=()):
        from app.ndt.approvals import digest

        if str(require_current_user().id) != owner:
            raise PermissionError("Delegation identity mismatch")
        execution = execution_of(runtime)
        scope = (owner, thread_id, getattr(operations, "project_id", ""))
        if execution.owner and (execution.owner, execution.thread_id, execution.project_id) != scope:
            raise PermissionError("Worker execution scope mismatch")
        if execution.approval_runtime is not None and execution.approval_runtime is not approval_runtime:
            raise PermissionError("Worker approval runtime mismatch")
        execution = replace(execution, owner=owner, thread_id=thread_id, project_id=scope[2], approval_runtime=approval_runtime)
        composition, composition_input = _public_composition(runtime, approval_runtime, research_run,
            expert=expert, task=task, role=role, tool_names=tool_names, allow_web=allow_web, research_id=research_id,
            research_goals=research_goals, write_operations=write_operations, output_refs=output_refs)
        output_refs = tuple(dict.fromkeys([*output_refs, *(execution.node_contract or {}).get("output_refs", [])]))
        if composition is not None and (execution.node_contract or output_refs):
            raise PermissionError("Composition cannot inherit a sibling's plan or file inputs")
        if output_refs and (approval_runtime is None or approval_runtime.task_policy is None):
            raise PermissionError("文件成果交接需要本次任务的服务端授权。")
        input_outputs = await approval_runtime.conversation_outputs(selected_refs=output_refs) if output_refs else []
        if "expected_output_bindings" in (execution.node_contract or {}):
            expected = execution.node_contract["expected_output_bindings"]
            bound = {}
            if not isinstance(expected, list):
                raise PermissionError("计划输入缺少固定版本绑定。")
            for item in expected:
                if (not isinstance(item, dict) or not isinstance(item.get("output_ref"), str)
                        or not isinstance(item.get("content_hash"), str)
                        or item["output_ref"] in bound and bound[item["output_ref"]] != item["content_hash"]):
                    raise PermissionError("计划输入版本绑定不一致。")
                bound[item["output_ref"]] = item["content_hash"]
            if bound != {item["output_ref"]: item["content_hash"] for item in input_outputs}:
                raise PermissionError("计划上游成果版本已变化，未开始下游工单。")
        if expert in unavailable:
            raise ExpertSkillUnavailable(unavailable[expert])
        task = _document_task(task, expert, review_target_ids, review_documents, document_acceptance,
                              preview_source if preview_only else None)
        if operations is not None:
            # Cached executor output never bypasses current evidence access.
            await operations.revalidate_evidence()
        conversation_inputs = None
        if operations is not None and operations.conversation_inputs:
            conversation_inputs = operations.conversation_inputs.model_dump(mode="json")
        template_selection = None
        kind = EXPERT_DRAFT_KINDS.get(expert)
        selected_template = operations.template_references.get(kind) if operations is not None and kind else None
        creates_document = (document_acceptance is not None and document_acceptance.intent in {"preview", "create"}
                            or "draft_create" in write_operations or preview_only)
        if operations is not None and kind and (selected_template or (creates_document and preview_source is None)):
            resolution = await operations.datasets.projects.resolve_deliverable_template(
                operations.project_id, kind, selected_template,
            )
            if resolution["status"] == "ready":
                template = resolution["template"]
                template_selection = {
                    "source": {"source": resolution["source"], "reference": template["reference"],
                               "revision": template["revision"], "source_sha256": template["source_sha256"]},
                    "contract": template["contract"],
                }
            else:
                template_selection = {"source": {"source": "generated", "reason": resolution["reason"]}}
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
        if composition is not None:
            fingerprint = digest([fingerprint, composition])
        if template_selection:
            fingerprint = digest([fingerprint, template_selection["source"]])
        if getattr(approval_runtime, "task_contract", None) is not None:
            goal_ids = _assignment_goal_ids(runtime, execution.node_contract)
            inputs = await asyncio.to_thread(_selected_task_inputs, approval_runtime, goal_ids, owner, thread_id, execution.node_contract)
            fingerprint = digest([fingerprint, approval_runtime.task_contract_ref, goal_ids,
                                  [(source["input_ref"], source["content_hash"]) for source in inputs]])
        input_assignment_key = (digest([fingerprint, sorted(output_refs), getattr(runtime, "tool_call_id", None),
            execution.node_identity, stage]) if input_outputs else None)
        if input_outputs:
            fingerprint = digest([fingerprint, [(item["output_ref"], item["content_hash"]) for item in input_outputs]])
        identity = [getattr(runtime, "tool_call_id", None) or fingerprint, execution.node_identity]
        phase_key = digest([*identity, stage] if stage else identity)
        resume_phase_id = None
        if approval_runtime is not None and not approval_runtime.pending():
            with approval_runtime.state_lock:
                saved_input_phase = next((p for p in approval_runtime.state["children"].values()
                    if input_assignment_key is not None and p.get("input_assignment_key") == input_assignment_key
                    and p.get("status") == "waiting_approval"), None)
                if saved_input_phase is not None:
                    fingerprint, phase_key = saved_input_phase["input_task_fingerprint"], saved_input_phase["key"]
                resume_phase_id = next((p["phase_id"] for p in approval_runtime.state["children"].values()
                    if p.get("key") == phase_key and p.get("status") == "waiting_approval"), None)

        job = WorkerConfigurator(
            env=environment, execution=execution,
            expert=expert, task=task, runtime=runtime, role=role,
            tool_names=tool_names, allow_web=allow_web, web_research_depth=web_research_depth, research_id=research_id,
            research_goals=research_goals, write_operations=write_operations, phase_key=phase_key, document_acceptance=document_acceptance,
            template_selection=template_selection, input_outputs=input_outputs, input_assignment_key=input_assignment_key, composition=composition,
            composition_input=composition_input, review_target_ids=review_target_ids, review_documents=review_documents,
            task_fingerprint=fingerprint,
        )
        run = WorkerRunner(job).run

        # Each plan node owns its phase, acceptance criteria and recovery receipt.
        # Continuations and in-flight mutations also bypass request-local reuse.
        if execution.node_identity or research_id or mutation_active:
            response = await run()
        else:
            response = await delegation_registry.run(fingerprint, run,
                state=operations._delegation_state if operations is not None else None, state_revision=state_revision,
                resume_phase_id=resume_phase_id)
        return await ReceiptAssembler(job).finalize(response)

    delegate.available_tools = tuple(sorted(available_tools))
    delegate.unavailable_experts = unavailable
    delegate.reviewed_research = research_run.reviewed_handoff
    return delegate


def _standalone_executor(delegate, plan_store):
    """Use the same executor and durable temporary-worker plans without project services."""
    from langchain.tools import ToolRuntime

    from app.ndt.planning import PlanConflictError, PlanNotFoundError, execute_persisted_plan, plan_summary
    from app.ndt.tools import ActionInput, PlanNode, TemporaryDelegateInput

    async def execute_delegate(action, runtime):
        result = {"action_id": uuid4().hex, "state": "succeeded", "error_code": None, "data": None}
        try:
            research_args = {key: getattr(action, key) for key in ("research_id", "research_goals", "output_refs") if getattr(action, key)}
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
        if any(node.worker != "temporary" or {"ndt_action", *EXPERT_TOOLS}.intersection(node.tools) for node in nodes):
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
                async def execute_node(node_action, attempt):
                    return await execute_delegate(TemporaryDelegateInput.model_validate(node_action), attempt.bind(runtime))

                execution = execution_of(runtime)
                plan_control = execution.approval_runtime
                plan_contract = plan_control.task_contract if plan_control is not None else None
                result["data"] = await execute_persisted_plan(
                    action,
                    store=plan_store,
                    execute_action=execute_node, execution=execution,
                    node_factory=PlanNode.model_validate,
                    validate_nodes=validate_nodes,
                    coordination_version=plan_contract["version"] if plan_contract is not None else None,
                    contract_ref=plan_control.task_contract_ref if plan_contract is not None else None,
                    validate_source=plan_control.validate_plan_input_source if plan_contract is not None else None,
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

    return execute


def standalone_lead_tools(delegate, *, plan_store=None):
    from app.ndt.tools.lead_tools import lead_tools

    return lead_tools(_standalone_executor(delegate, plan_store),
                      allowed_operations={"delegate_temporary", "plan"} if plan_store else {"delegate_temporary"},
                      temporary_tool_names=getattr(delegate, "available_tools", None), standalone=True)


def standalone_delegate_tool(delegate, *, plan_store=None):
    """Compatibility adapter for callers of the old Python interface."""
    from langchain_core.tools import StructuredTool

    from app.ndt.tools import action_tool_schema

    allowed = frozenset({"delegate_temporary", "plan"} if plan_store is not None else {"delegate_temporary"})
    return StructuredTool.from_function(name="ndt_action", description="Legacy standalone delegation.",
        args_schema=action_tool_schema(allowed, getattr(delegate, "available_tools", None)),
        coroutine=_standalone_executor(delegate, plan_store))
