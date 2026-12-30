"""Integrity checks for the opt-in durable-plan evaluation."""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("ndt_planning_eval", ROOT / "backend/tests/evals/evaluate_ndt_planning.py")
evaluation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evaluation)


def test_planning_cases_keep_holdout_family_separate():
    _, cases = evaluation.load_cases()
    assert len(cases) == 3
    families = {split: {case["family"] for case in cases if case["split"] == split} for split in ("dev", "holdout")}
    assert not families["dev"] & families["holdout"]
    assert all(case["review_rubric"] for case in cases)


def test_graph_metrics_measure_parallel_dependency_shape():
    metrics = evaluation.graph_metrics(
        [
            {"node_id": "risk", "worker": "temporary", "tools": [], "depends_on": []},
            {"node_id": "quality", "worker": "temporary", "tools": [], "depends_on": []},
            {"node_id": "synthesis", "worker": "temporary", "tools": [], "depends_on": ["risk", "quality"]},
        ]
    )
    assert metrics == {"node_count": 3, "edge_count": 2, "parallel_roots": 2, "depth": 2, "temporary_only": True}


@pytest.mark.parametrize("tool", ["ndt_action", "read_draft", "get_project"])
def test_standalone_metrics_exclude_project_grants(tool):
    nodes = [{"node_id": "read", "worker": "temporary", "tools": [tool], "depends_on": []}]
    assert not evaluation.graph_metrics(nodes)["temporary_only"]


def test_structural_success_is_not_task_accuracy_until_all_traces_are_reviewed():
    _, cases = evaluation.load_cases()
    selected = [case for case in cases if case["split"] == "dev"]
    row = {
        "case_id": selected[0]["id"],
        "status": "completed",
        "seconds": 1.0,
        "plan": {
            "status": "completed",
            "metrics": {"node_count": 3, "parallel_roots": 2, "edge_count": 2, "temporary_only": True},
        },
    }
    row["trace_sha256"] = evaluation.digest(row)
    report = evaluation.score_records(selected, [row])
    assert report["plan_use_rate"] == 1
    assert report["structure_match_rate"] == 1
    assert report["task_accuracy"] is None
    assert report["missing_case_ids"] == [selected[1]["id"]]


def test_trace_bound_review_rejects_stale_hash():
    _, cases = evaluation.load_cases()
    case = next(case for case in cases if case["split"] == "holdout")
    row = {"case_id": case["id"], "status": "completed", "seconds": 1.0, "plan": {}}
    row["trace_sha256"] = evaluation.digest(row)
    review = {"case_id": case["id"], "trace_sha256": "stale", "reviewer": "qa", "rationale": "checked", "task_correct": True}
    with pytest.raises(ValueError, match="match"):
        evaluation.score_records([case], [row], [review])


def test_cli_requires_explicit_model_opt_in(monkeypatch, tmp_path):
    output = tmp_path / "runs.jsonl"
    monkeypatch.setattr("sys.argv", ["eval", "agents", "--output", str(output)])
    with pytest.raises(SystemExit) as exc:
        evaluation.main()
    assert exc.value.code == 2
    assert not output.exists()


@pytest.mark.parametrize("name", ["create_plan", "inspect_plan", "resume_plan", "ndt_action"])
def test_agent_runner_extracts_the_real_plan_tool_contract(monkeypatch, tmp_path, name):
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    plan = {
        "schema_version": "ndt-execution-plan-v1",
        "plan_id": "a" * 32,
        "revision": 4,
        "status": "completed",
        "summary": {"completed": 3},
    }

    class Graph:
        async def ainvoke(self, *_args, **_kwargs):
            return {
                "messages": [
                    HumanMessage(content="task"),
                    ToolMessage(content=json.dumps({"data": plan}), tool_call_id="plan-call", name=name),
                    AIMessage(content="done"),
                ]
            }

    class Store:
        def __init__(self, *_args, **_kwargs):
            pass

        async def read(self, _plan_id):
            return SimpleNamespace(
                nodes=[
                    {"node_id": "risk", "worker": "temporary", "tools": [], "depends_on": []},
                    {"node_id": "quality", "worker": "temporary", "tools": [], "depends_on": []},
                    {"node_id": "write", "worker": "temporary", "tools": [], "depends_on": ["risk", "quality"]},
                ]
            )

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr("app.ndt.agent.make_ndt_agent", lambda *_args, **_kwargs: Graph())
    monkeypatch.setattr("app.ndt.migrations.upgrade_schema", noop)
    monkeypatch.setattr("app.ndt.planning.PlanStore", Store)
    monkeypatch.setattr("deerflow.config.get_app_config", lambda: SimpleNamespace(database=object()))
    monkeypatch.setattr("deerflow.persistence.engine.init_engine_from_config", noop)
    monkeypatch.setattr("deerflow.persistence.engine.get_engine", lambda: object())
    monkeypatch.setattr("deerflow.persistence.engine.get_session_factory", lambda: object())
    monkeypatch.setattr("deerflow.persistence.close_engine", noop)
    case = {
        "id": "smoke",
        "split": "dev",
        "prompt": "parallel task",
        "review_rubric": ["checked"],
    }
    output = tmp_path / "planning.jsonl"
    asyncio.run(evaluation.run_agents([case], SimpleNamespace(output=output, model="fake")))
    record = evaluation.read_jsonl(output)[0]
    assert record["status"] == "completed"
    assert record["plan"]["status"] == "completed"
    assert record["plan"]["metrics"]["parallel_roots"] == 2
    assert record["trace_sha256"] == evaluation.digest({key: value for key, value in record.items() if key != "trace_sha256"})
