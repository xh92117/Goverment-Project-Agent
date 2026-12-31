"""One strict model-visible input per delegation or plan transition."""

from copy import copy
from functools import lru_cache
from typing import Annotated, Any, Literal

from langchain.tools import ToolRuntime
from langchain_core.tools import InjectedToolArg, StructuredTool
from pydantic import Field, StringConstraints, create_model, model_validator

from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS
from app.ndt.roles import ORCHESTRATOR_OPERATIONS, READ_ONLY_OPERATIONS
from app.ndt.tool_protocol import PLAN_FIELDS, REQUEST_TOOLS, action_of
from app.ndt.tools import _OPERATION_MODELS, PlanNodeFields, StrictInput
from deerflow.tools.ndt_protocol import EXPERT_NAMES, LEAD_TOOLS

_DESCRIPTIONS = {
    "delegate_expert": "委派一项项目任务给固定专家。默认只读，write_operations 只填用户要求且该角色允许的操作。续查沿用 research_id。",
    "delegate_temporary": "按本轮目标委派临时角色。tools 只选任务必需的工具，空列表不授予项目操作。续查沿用 research_id。",
    "create_plan": "创建并执行依赖图。每个节点指定任务、验收条件和目标编号。以 adopt_completed 复用已完整读取且复核的交付。",
    "inspect_plan": "list_saved=true 列出计划，或按 plan_id 查看。续读节点须携带原 answer_sha256、expected_revision 和 offset。",
    "resume_plan": "按 plan_id 和最新 expected_revision 接续。复核节点、重试、核对缺失输入和提交用户原文答复按需分次执行。",
}


@lru_cache(maxsize=64)
def flat_schema(name, model, *, temporary_tool_names=None, draft_kind=None, standalone=False):
    runtime = (Annotated[Any, InjectedToolArg], None)
    if name in REQUEST_TOOLS:
        # Inherit constraints and batch validators without exposing the internal envelope.
        # The outer idempotency key must not inherit the submit body's whitespace stripping.
        outer = {key: (Annotated[str, StringConstraints(strip_whitespace=False)], copy(model.model_fields[key]))
                 for key in REQUEST_TOOLS[name]}
        return create_model(name + "_input", __base__=model.model_fields["request"].annotation, runtime=runtime, **outer)
    mapping = PLAN_FIELDS.get(name) or {k: k for k in model.model_fields if k != "operation"}
    fields = {}
    for key, original in mapping.items():
        if key == "wait_seconds" and name == "get_analysis_status":
            continue
        field = copy(model.model_fields[original])
        fields[key] = (field.annotation, field)
    if name == "resume_plan":
        fields["plan_id"] = (str, Field(pattern=r"^[0-9a-f]{32}$"))
        fields["expected_revision"] = (int, Field(ge=1))
    if name == "delegate_expert":
        writes = tuple(sorted(EXPERT_NAMES[op] for op in EXPERT_NAMES.keys() - READ_ONLY_OPERATIONS))
        fields["write_operations"] = (list[Literal[writes]], copy(model.model_fields["write_operations"]))
    if name in {"delegate_temporary", "create_plan"}:
        from app.ndt.tools import TemporaryDelegateInput

        tools = {}
        if temporary_tool_names is not None:
            tools["tools"] = ((list[Literal[temporary_tool_names]], copy(TemporaryDelegateInput.model_fields["tools"]))
                              if temporary_tool_names else (list[str], Field(default_factory=list, max_length=0)))
        if name == "delegate_temporary":
            fields.update(tools)
        else:
            allowed = tuple(sorted({name for op, name in EXPERT_NAMES.items() if op != "wait_parameters"} | KNOWLEDGE_OPERATIONS))
            if standalone:
                tools["worker"] = (Literal["temporary"], ...)
                allowed = tuple(sorted(KNOWLEDGE_OPERATIONS))
            # PlanInput validates each worker after action_of translates the public names.
            node = create_model("AssignedPlanNode", __base__=PlanNodeFields, **tools,
                                required_operations=(list[Literal[allowed]], copy(PlanNodeFields.model_fields["required_operations"])))
            fields["nodes"] = (list[node], Field(min_length=1, max_length=12))
    if draft_kind and name == "create_draft":
        draft = create_model("AssignedDraft", __base__=fields["draft"][0], kind=(Literal[draft_kind], ...))
        fields["draft"] = (draft, ...)

    @model_validator(mode="after")
    def validate_command(self):
        args = {k: getattr(self, k) for k in fields}
        model.model_validate(action_of({"name": name, "args": args}))
        return self

    return create_model(name + "_input", __base__=StrictInput, **fields,
                        runtime=runtime, __validators__={"validate_command": validate_command})


def flat_tool(name, operation, description, run, **scope):
    model = _OPERATION_MODELS[operation]

    async def invoke(runtime: ToolRuntime = None, **kwargs):
        action = model.model_validate(action_of({"name": name, "args": kwargs}))
        return await run(action, runtime)

    return StructuredTool.from_function(name=name, description=description, coroutine=invoke,
                                        args_schema=flat_schema(name, model, **scope))


def lead_tools(run, *, allowed_operations=None, temporary_tool_names=None, standalone=False):
    allowed = ORCHESTRATOR_OPERATIONS if allowed_operations is None else allowed_operations
    return [flat_tool(name, op, _DESCRIPTIONS[name], run, temporary_tool_names=temporary_tool_names, standalone=standalone)
            for name, op in LEAD_TOOLS.items() if op in allowed]
