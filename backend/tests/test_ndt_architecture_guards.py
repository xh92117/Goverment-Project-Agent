"""Enforce the dependency boundaries established in the orchestration refactor."""

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

NDT = Path(__file__).resolve().parents[1] / "app" / "ndt"


def parse(path):
    return ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))


@pytest.mark.parametrize("module", [
    "approvals", "message_inspect", "model_call", "experts", "worker_runner", "worker_context", "dynamic_context", "planning", "research", "delivery_goals", "report_review",
    "goal_scope", "goal_dispatch", "goal_tables", "goal_types", "goal_clauses",
])
def test_support_modules_do_not_import_orchestration(module):
    tree = parse(NDT / f"{module}.py")
    forbidden = {"app.ndt.agent", "app.ndt.orchestrator"}
    if module == "message_inspect":
        forbidden.add("app.ndt.approvals")
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), "app.ndt")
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
