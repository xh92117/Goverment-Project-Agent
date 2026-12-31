"""Enforce the dependency boundaries established in the orchestration refactor."""

import ast
import json
import re
import sys
from functools import partial
from importlib.util import resolve_name
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

NDT = Path(__file__).resolve().parents[1] / "app" / "ndt"
ROOT = NDT.parents[2]


def parse(path):
    return ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))


@pytest.mark.parametrize("module", [
    "approvals", "message_inspect", "model_call", "experts", "worker_runner", "worker_context", "dynamic_context", "planning", "research", "delivery_goals", "report_review",
    "goal_scope", "goal_dispatch", "goal_tables", "goal_types", "goal_clauses", "approval_schemas", "tools/schemas",
])
def test_support_modules_do_not_import_orchestration(module):
    tree = parse(NDT / f"{module}.py")
    package = ".".join(("app", "ndt", *Path(module).parent.parts))
    forbidden = {"app.ndt.agent", "app.ndt.orchestrator"}
    if module in {"message_inspect", "approval_schemas"}:
        forbidden.add("app.ndt.approvals")
    if module == "tools/schemas":
        forbidden.add("app.ndt.tools")
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            names = [f"{base}.{alias.name}" for alias in node.names]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        else:
            continue
        for name in names:
            assert not any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden), (node.lineno, name)


@pytest.mark.parametrize("module", ["agent", "report_review"])
def test_report_review_does_not_reenter_model_middleware(module):
    tree = parse(NDT / f"{module}.py")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr != "awrap_model_call", node.lineno


def test_tool_selection_has_one_request_boundary():
    for path in NDT.rglob("*.py"):
        if path == NDT / "model_call.py":
            continue
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
                assert node.attr != "tool_choice", (path, node.lineno)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "override":
                assert not {"tools", "tool_choice"}.intersection(k.arg for k in node.keywords), (path, node.lineno)


def test_locked_choice_is_preserved_but_recovery_can_remove_tools():
    from types import SimpleNamespace

    from langchain.agents.middleware.types import ModelRequest

    from app.ndt.model_call import bind_tool_schema, lock_tool, restrict_to_delivery, select_tools

    review = SimpleNamespace(name="research_review")
    other = SimpleNamespace(name="ndt_delivery")
    request = lock_tool(ModelRequest(model=None, messages=[]), review.name, [review])
    assert select_tools(request, tools=[other], tool_choice=other.name, messages=["conflict"]) is request
    assert lock_tool(request, other.name, [other]) is request
    with pytest.raises(ValueError):
        bind_tool_schema(request, other, messages=[])
    restricted = restrict_to_delivery(request)
    assert not restricted.tools and restricted.tool_choice is None


def test_orchestration_complexity_cannot_grow():
    # Count the whole dependency boundary so moving a rule cannot evade the cap.
    assert len((NDT / "agent.py").read_text(encoding="utf-8").splitlines()) < 400
    assert len((NDT / "delivery_goals.py").read_text(encoding="utf-8").splitlines()) < 900
    paths = [NDT / f"{name}.py" for name in ("agent", "delivery_goals", "message_inspect", "model_call")]
    regexes = 0
    for path in [*paths, *NDT.glob("goal_*.py"), *(NDT / "orchestrator").rglob("*.py")]:
        for node in ast.walk(parse(path)):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.end_lineno - node.lineno + 1 <= 200, (path, node.name)
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "re.compile":
                regexes += 1
    assert regexes <= 25


def test_middleware_registration_budget():
    # Count all static sites, including mutually exclusive memory configurations.
    factory = next(node for node in parse(NDT / "agent.py").body if getattr(node, "name", None) == "make_ndt_agent")
    assert not any(isinstance(node, ast.ClassDef) and node.name == "FormalDraftDelegationMiddleware"
                   for node in ast.walk(parse(NDT / "agent.py")))
    assert any(isinstance(node, ast.Call) and ast.unparse(node.func) == "build_ndt_orchestrator" for node in ast.walk(factory))
    name, limit = "middlewares", 10
    slots = 0
    for node in ast.walk(factory):
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets):
            slots += len(node.value.elts)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            if node.func.value.id == name and node.func.attr in {"append", "insert", "extend"}:
                slots += len(node.args[0].elts) if node.func.attr == "extend" else 1
    assert 0 < slots <= limit, (name, slots)


def test_control_signals_are_checkpoint_fields_in_current_nodes():
    for module in ("intake", "dispatch", "review", "delivery", "state"):
        tree = parse(NDT / "orchestrator" / f"{module}.py")
        literals = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert not literals.intersection({"ndt_intake_retry", "ndt_route_retry", "ndt_review_retry", "ndt_goal_progress",
                                         "ndt_dispatch_feedback", "stale_route"}), module
        assert not any(getattr(node, "name", "") == "_orchestrate" for node in ast.walk(tree))


def test_worker_inputs_are_explicit_and_waits_are_event_driven():
    for name in ("approvals", "planning", "experts", "worker_runner", "worker_context"):
        tree = parse(NDT / f"{name}.py")
        calls = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
        assert all(call.split(".")[-1] != "ContextVar" for call in calls), name
        if name in {"worker_runner", "experts"}:
            assert "asyncio.sleep" not in calls
            functions = [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
            assert max(node.end_lineno - node.lineno for node in functions) <= 200, name


def test_intake_and_graph_boundaries():
    core = NDT / "orchestrator"
    assert {p.stem for p in core.glob("*.py")} == {
        "state", "intake", "dispatch", "review", "delivery", "graph", "protocols", "history"}
    for node in ast.walk(parse(core / "intake.py")):
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            assert not any(s in ast.unparse(node) for s in ("goal_scope", "goal_routes"))
    for path in [NDT / "agent.py", *core.glob("*.py")]:
        code = path.read_text(encoding="utf-8")
        assert not any(s in code for s in ("admission_graph", "OrchestrationBridge", "ReceiptIndex", "DirectText", "create_agent("))
        if path.stem != "history":
            assert "HistoricalTurnAdapter" not in code and "authorization-v1" not in code


def test_explicit_read_prohibition_cannot_be_widened_by_route():
    from app.ndt.task_contract import project_read_scope

    goal = {"id": "g1", "operation": "read", "output": "answer", "need": "project", "text": "列出编号",
            "worker_context": ["仅查当前项目试件登记"], "constraints": {"project_reads": ["project", "datasets"]}}
    with pytest.raises(PermissionError):
        project_read_scope({"state": "ready", "goals": [goal]}, ["g1"])


def _work_order_literals(path):
    """Inspect instruction text, including f-string fragments, not internal operation enums."""
    tree = parse(path)
    operation_lists = {
        item for mapping in ast.walk(tree) if isinstance(mapping, ast.Dict)
        for key, value in zip(mapping.keys, mapping.values, strict=True)
        if isinstance(key, ast.Constant) and key.value == "required_operations"
        for item in ast.walk(value) if isinstance(item, ast.List)
    }
    for parent in ast.walk(tree):
        for node in ast.iter_child_nodes(parent):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if node.value.isidentifier() and (parent in operation_lists or isinstance(parent, (ast.Compare, ast.Set, ast.IfExp, ast.Subscript))):
                continue
            if isinstance(parent, ast.Dict) and (node in parent.keys or node.value.isidentifier() and
                    all(isinstance(key, ast.Constant) and key.value in {"create", "update"} for key in parent.keys)):
                continue
            if isinstance(parent, ast.keyword) and parent.arg == "name":
                continue
            yield node.lineno, node.value


def test_production_instructions_use_public_tool_names():
    from app.ndt.roles import READ_ONLY_OPERATIONS
    from app.ndt.worker_context import WorkerExecutionContext
    from app.ndt.worker_runner import WorkerConfigurator
    from deerflow.tools.ndt_protocol import EXPERT_NAMES, EXPERT_TOOLS

    # The v1 ban remains in force even if a mapping is removed from the live registry.
    retired = (EXPERT_NAMES.keys() - EXPERT_TOOLS.keys()) | {
        "ndt_action", "draft_read", "draft_create", "draft_update", "software_preflight",
        "software_sop", "software_catalog", "software_match", "analysis_cancel", "analysis_retry",
    }

    def check(source, text, *, allow_labels=False):
        # Exclude qualified fields such as dataset.parameters and versioned schema names.
        words = set(re.findall(r"(?<![\w-])\w+(?![\w-]|\.[a-zA-Z_])", text, re.ASCII))
        obsolete = words & retired
        if allow_labels and text.isascii():
            # Single English nouns such as project/status/result also occur in diagnostics and field keys.
            obsolete = {word for word in obsolete if "_" in word or f"{word}(" in text or f"`{word}`" in text
                        or re.search(rf"\b(?:use|call|invoke|run|tool)\s+{word}\b", text, re.I)}
        assert not obsolete, (source, obsolete)

    for pattern in ("skills/public/ndt-*/SKILL.md", "configs/ndt-software/**/plugin.json", "configs/ndt-software/**/manifest.json"):
        paths = sorted(ROOT.glob(pattern))
        assert paths, pattern
        for path in paths:
            text = path.read_text(encoding="utf-8-sig")
            if path.suffix == ".json":
                text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
            for line, body in enumerate(text.splitlines(), 1):
                # An SOP step ID (for example "result") is a label, not an instruction.
                check((path, line), body, allow_labels=path.suffix == ".json" and body.lstrip().startswith('"id":'))
    for module in ("planning", "inspection_workflow", "document_previews", "experts", "worker_runner"):
        for line, body in _work_order_literals(NDT / f"{module}.py"):
            check((module, line), body, allow_labels=True)

    # Operation names in a separate worker's read scope are interpolated at runtime.
    contract = {"goals": [{"id": "g1", "work_order": "separate"}]}
    job = SimpleNamespace(expert="temporary", task="", inputs=[], input_goal_ids=["g1"], contract=contract,
        web_required=False, project_reads=READ_ONLY_OPERATIONS & EXPERT_NAMES.keys(),
        execution=WorkerExecutionContext(node_contract={"required_operations": []}, approval_runtime=SimpleNamespace(task_contract=contract)),
        child=SimpleNamespace(info={"budget_goal_ids": ["g1"]}))
    WorkerConfigurator._bind_phase_inputs(job)
    assert all(EXPERT_NAMES[op] in job.task for op in job.project_reads)
    check("project_reads", job.task)


def test_injected_readers_survive_every_fixed_expert_skill_policy(monkeypatch):
    from test_lead_agent_model_resolution import _make_app_config

    import deerflow.subagents as subagents
    from app.ndt.experts import available_expert_skills, expert_configs, load_expert_prompts
    from app.ndt.roles import EXPERT_SKILLS
    from app.ndt.worker_runner import WorkerConfigurator

    # conftest installs an executor stub for isolated imports.
    monkeypatch.setattr(subagents, "executor", None, raising=False)
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    from deerflow.subagents.executor import SubagentExecutor

    app_config = _make_app_config([])
    available = available_expert_skills(app_config)
    configs = expert_configs(load_expert_prompts(ROOT / "configs/ndt.experts.yaml"), app_config, available=available)
    assert configs.keys() == EXPERT_SKILLS.keys() and len(configs) == 6
    names = ("read_conversation_file", "memory_search", "memory_get", "read_dependency", "read_tool_output")
    readers = [SimpleNamespace(name=name) for name in names]
    for role, config in configs.items():
        skills = [available[name] for name in config.skills]
        assert {EXPERT_SKILLS[role], "web-research"} <= set(config.skills)
        assert not SubagentExecutor(config, readers)._apply_skill_allowed_tools(skills), role
        job = SimpleNamespace(config=config, selected_tools=[])
        WorkerConfigurator._inject_tools(job, *readers[:-1], generated=[names[-1]])
        assert set(job.config.system_injected_tools) == set(names), role
        executor = SubagentExecutor(job.config, [*job.selected_tools, readers[-1]])
        assert executor._apply_skill_allowed_tools(skills) == readers, role


@pytest.mark.asyncio
@pytest.mark.parametrize("pages", [1, 3])
async def test_report_review_charges_both_ledgers_once_per_page(ndt, tmp_path, monkeypatch, pages):
    from test_ndt_phase_approvals import setup
    from test_ndt_report_paging import page_response
    from test_ndt_report_semantics import SOURCE, request, seed

    from app.ndt.approvals import ApprovalMiddleware
    from app.ndt.orchestrator import graph
    from app.ndt.report_review import PAGE_BLOCKS, review_report_handoff
    from app.ndt.research import ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    _, delivery, _ = await seed(ndt, "\n".join([SOURCE] * ((pages - 1) * PAGE_BLOCKS + 1)))
    engine, store, control = await setup(tmp_path)
    try:
        run = control.research = ResearchRun(ResearchBudgetConfig(max_reserved_tokens=1000, model_call_token_reserve=50),
            persist_budget=control.persist, budget_policy_version=1)
        run.before_model_send = control.before_model_send
        approval = ApprovalMiddleware(control, graph_managed=True)
        invoke = graph._wrap([approval.awrap_model_call], partial(graph._reserve, run))
        provider = AsyncMock(side_effect=page_response)
        monkeypatch.setattr(graph, "_provider", provider)
        reply = await review_report_handoff(request(), invoke, ndt, delivery, research_run=run, approval_middleware=approval)
        review = reply.result[-1].additional_kwargs["report_source_review"]
        assert review["delivery_status"] == "passed", review.get("reason")
        assert review["pages_expected"] == review["pages_reviewed"] == pages
        assert provider.await_count == approval.phase_info()["model_calls"] == run.model_calls == pages
        saved = (await store.snapshot())["runtime"]
        assert saved["lead"]["model_calls"] == saved["research"]["model_calls"] == pages
    finally:
        await engine.dispose()


def test_every_native_tool_has_flat_arguments(ndt):
    from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS
    from app.ndt.roles import EXPERT_SKILLS, READ_ONLY_OPERATIONS
    from app.ndt.tools.lead_tools import lead_tools
    from deerflow.tools.ndt_protocol import EXPERT_NAMES, EXPERT_TOOLS, LEAD_TOOLS

    lead = ndt.lead_tools()
    experts = [tool for role in EXPERT_SKILLS for tool in ndt.expert_tools(role) if tool.name in EXPERT_TOOLS]
    assert {tool.name for tool in lead} == LEAD_TOOLS.keys() and len(LEAD_TOOLS) == 5
    assert {tool.name for tool in experts} == EXPERT_TOOLS.keys() and len(EXPERT_TOOLS) == 27
    for tool in [*lead, *experts]:
        properties = tool.args_schema.model_json_schema()["properties"]
        assert not {"operation", "action", "request"}.intersection(properties), tool.name
    schemas = {tool.name: tool.tool_call_schema.model_json_schema() for tool in lead}
    writes = set(schemas["delegate_expert"]["properties"]["write_operations"]["items"]["enum"])

    def plan_operations(schema):
        node = schema["properties"]["nodes"]["items"]["$ref"].split("/")[-1]
        return set(schema["$defs"][node]["properties"]["required_operations"]["items"]["enum"])

    required = plan_operations(schemas["create_plan"])
    assert not (writes | required) & (EXPERT_NAMES.keys() - EXPERT_TOOLS.keys())
    assert writes == {name for name, op in EXPERT_TOOLS.items() if op not in READ_ONLY_OPERATIONS}
    assert required == (EXPERT_TOOLS.keys() - {"wait_parameters"}) | KNOWLEDGE_OPERATIONS
    standalone = next(t for t in lead_tools(AsyncMock(), standalone=True) if t.name == "create_plan")
    assert plan_operations(standalone.tool_call_schema.model_json_schema()) == KNOWLEDGE_OPERATIONS


def test_tool_contracts_keep_the_same_types_for_runtime_and_replay():
    from app.ndt import tools
    from app.ndt.tools import schemas

    for model in (*schemas.ACTION_TYPES, *schemas._REPLAY_TYPES, schemas.PlanNode, schemas.ActionInput, schemas.ActionToolInput):
        assert getattr(tools, model.__name__) is model
    assert tools._OPERATION_MODELS is schemas._OPERATION_MODELS
    assert tools._REPLAY_TYPES is schemas._REPLAY_TYPES


def test_approval_contracts_keep_the_same_types_and_helpers():
    from app.ndt import approval_schemas, approvals

    for name in ("StageProgress", "QualityStageProgress", "DocumentStageProgress", "PlainTextStageProgress",
                 "CompleteDocumentStageProgress", "PreviewStageProgress", "DeliveryOnlyMiddleware", "policy_digest",
                 "checkpoint_resume_input", "operation_of", "has_completed_evidence_report", "public_approval", "delivery_handoffs_settled"):
        assert getattr(approvals, name) is getattr(approval_schemas, name)


@pytest.mark.parametrize("module, limit", [
    ("research.py", 2690), ("approvals.py", 2380), ("approval_schemas.py", 320), ("planning.py", 2230),
    ("tools/__init__.py", 1600), ("tools/schemas.py", 650), ("worker_runner.py", 1560),
])
def test_core_module_line_limits(module, limit):
    lines = len((NDT / module).read_text(encoding="utf-8").splitlines())
    assert lines <= limit, (module, lines, limit)
