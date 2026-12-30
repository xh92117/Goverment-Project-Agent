"""Evaluate autonomous use of durable NDT plans; live models require explicit opt-in."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
CASES = Path(__file__).with_name("ndt_planning_cases.yaml")


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def load_cases(path: Path = CASES):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = []
    seen = set()
    for family in data["families"]:
        if family["split"] not in {"dev", "holdout"}:
            raise ValueError("Unknown split")
        for case in family["cases"]:
            if case["id"] in seen or not case["prompt"].strip():
                raise ValueError("Cases need unique IDs and nonempty prompts")
            for key in ("minimum_nodes", "minimum_parallel_roots", "minimum_edges"):
                if not isinstance(case[key], int) or case[key] < 0:
                    raise ValueError(f"{key} must be a nonnegative integer")
            if not case.get("review_rubric") or not all(str(item).strip() for item in case["review_rubric"]):
                raise ValueError("Cases need a nonempty human review rubric")
            seen.add(case["id"])
            cases.append({**case, "family": family["id"], "split": family["split"]})
    return data, cases


def read_jsonl(path: Path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def save(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def graph_metrics(nodes: list[dict]) -> dict:
    from deerflow.tools.ndt_protocol import EXPERT_TOOLS

    project_tools = {"ndt_action", *EXPERT_TOOLS}
    node_ids = {node["node_id"] for node in nodes}
    dependencies = {node["node_id"]: list(node.get("depends_on", [])) for node in nodes}
    roots = [node_id for node_id, values in dependencies.items() if not values]
    cache = {}

    def depth(node_id: str) -> int:
        if node_id not in cache:
            cache[node_id] = 1 + max((depth(parent) for parent in dependencies[node_id]), default=0)
        return cache[node_id]

    valid = all(set(values) <= node_ids for values in dependencies.values())
    return {
        "node_count": len(nodes),
        "edge_count": sum(len(values) for values in dependencies.values()),
        "parallel_roots": len(roots),
        "depth": max((depth(node_id) for node_id in node_ids), default=0) if valid else None,
        "temporary_only": all(node.get("worker") == "temporary" and not project_tools.intersection(node.get("tools", [])) for node in nodes),
    }


def score_records(cases, records, reviews=()):
    by_id = {case["id"]: case for case in cases}
    keyed = {}
    for record in records:
        case_id = record["case_id"]
        if case_id not in by_id or case_id in keyed:
            raise ValueError("Each selected case must have at most one current trace")
        if record["trace_sha256"] != digest({key: value for key, value in record.items() if key != "trace_sha256"}):
            raise ValueError("Agent trace changed after collection")
        keyed[case_id] = record

    labels = {}
    for review in reviews:
        case_id = review["case_id"]
        if case_id in labels or case_id not in keyed or review.get("trace_sha256") != keyed[case_id]["trace_sha256"]:
            raise ValueError("Review does not match exactly one current trace")
        if not review.get("reviewer") or not review.get("rationale") or type(review.get("task_correct")) is not bool:
            raise ValueError("Review requires reviewer, rationale and task_correct")
        labels[case_id] = review

    scored = []
    for case_id, record in keyed.items():
        case = by_id[case_id]
        metrics = record.get("plan", {}).get("metrics") or {}
        structure_met = bool(
            metrics.get("node_count", 0) >= case["minimum_nodes"]
            and metrics.get("parallel_roots", 0) >= case["minimum_parallel_roots"]
            and metrics.get("edge_count", 0) >= case["minimum_edges"]
            and metrics.get("temporary_only") is True
        )
        scored.append(
            {
                "case_id": case_id,
                "split": case["split"],
                "graph_completed": record["status"] == "completed",
                "plan_used": bool(record.get("plan")),
                "plan_completed": record.get("plan", {}).get("status") == "completed",
                "structure_met": structure_met,
                "seconds": record["seconds"],
            }
        )
    complete_reviews = set(keyed) == set(by_id) and set(labels) == set(by_id) and bool(keyed)
    count = len(scored)
    return {
        "kind": "actual_standalone_ndt_durable_plan",
        "expected_cases": len(cases),
        "missing_case_ids": sorted(set(by_id) - set(keyed)),
        "runs": count,
        "graph_completion_rate": sum(row["graph_completed"] for row in scored) / count if count else None,
        "plan_use_rate": sum(row["plan_used"] for row in scored) / count if count else None,
        "plan_completion_rate": sum(row["plan_completed"] for row in scored) / count if count else None,
        "structure_match_rate": sum(row["structure_met"] for row in scored) / count if count else None,
        "task_accuracy": sum(labels[row["case_id"]]["task_correct"] for row in scored) / count if complete_reviews else None,
        "reviewed_runs": len(labels),
        "cases": scored,
        "note": "Plan adoption and graph shape are structural signals, not task correctness. task_accuracy remains null until every trace has a matching human review.",
    }


def isolated_child(args) -> int:
    sys.path.insert(0, str(ROOT / "scripts"))
    from ndt_baseline import isolated_environment

    with tempfile.TemporaryDirectory(prefix="ndt-planning-eval-") as directory:
        env = isolated_environment(Path(directory))
        config_path = Path(env["AGENT_BASE_CONFIG_PATH"])
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["config_version"] = 18

        from dotenv import dotenv_values

        source = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
        model = next((item for item in source["models"] if item["name"] == args.model), None)
        if model is None:
            raise ValueError("Select a configured model name")
        secrets = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}

        def copy_variables(value):
            if isinstance(value, str) and value.startswith("$"):
                key = value[1:]
                if not secrets.get(key):
                    raise ValueError("Selected model has an unresolved environment variable")
                env[key] = secrets[key]
            elif isinstance(value, dict):
                for child in value.values():
                    copy_variables(child)
            elif isinstance(value, list):
                for child in value:
                    copy_variables(child)

        copy_variables(model)
        config["models"] = [{**model, "max_retries": 0, "timeout": 90, "max_tokens": 3000}]
        config["subagents"] = {
            "enabled": True,
            "max_turns": 128,
            "timeout_seconds": 240,
            "research": {"max_searches": 1, "max_fetches": 1, "max_model_calls": args.max_model_calls, "timeout_seconds": 300},
        }
        config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        command = [
            sys.executable,
            str(Path(__file__).resolve()),
            "agents",
            "--cases",
            str(args.cases.resolve()),
            "--split",
            args.split,
            "--output",
            str(args.output),
            "--live-model",
            "--model",
            args.model,
            "--max-model-calls",
            str(args.max_model_calls),
            "--isolated-child",
        ]
        if args.ids:
            command.extend(["--ids", *args.ids])
        return subprocess.run(command, cwd=ROOT, env=env).returncode


def extract_plan(messages) -> dict | None:
    from langchain_core.messages import ToolMessage

    for message in reversed(messages):
        if not isinstance(message, ToolMessage) or message.name not in {"create_plan", "inspect_plan", "resume_plan", "ndt_action"}:
            continue
        try:
            payload = json.loads(message.content) if isinstance(message.content, str) else message.content
        except (TypeError, json.JSONDecodeError):
            continue
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, dict) and data.get("schema_version") == "ndt-execution-plan-v1":
            return data
    return None


async def run_agents(cases, args) -> None:
    from types import SimpleNamespace

    from langchain_core.messages import HumanMessage, message_to_dict

    from app.ndt.agent import make_ndt_agent
    from app.ndt.migrations import upgrade_schema
    from app.ndt.planning import PlanStore
    from deerflow.config import get_app_config
    from deerflow.persistence import close_engine
    from deerflow.persistence.engine import get_engine, get_session_factory, init_engine_from_config
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    config = get_app_config()
    await init_engine_from_config(config.database)
    await upgrade_schema(get_engine())
    owner = "planning-evaluation"
    token = set_current_user(SimpleNamespace(id=owner))
    try:
        with args.output.open("x", encoding="utf-8") as output:
            for case in cases:
                thread_id = f"planning-eval-{case['id']}"
                context = {
                    "project_id": "",
                    "thread_id": thread_id,
                    "model_name": args.model,
                    "thinking_enabled": False,
                    "execution_mode": "standard",
                }
                started = time.monotonic()
                record = {
                    "case_id": case["id"],
                    "split": case["split"],
                    "model": args.model,
                    "utc": datetime.now(UTC).isoformat(),
                    "review_rubric": case["review_rubric"],
                }
                try:
                    graph = make_ndt_agent({"context": context}, app_config=config)
                    async with asyncio.timeout(360):
                        result = await graph.ainvoke({"messages": [HumanMessage(content=case["prompt"])]}, config={"recursion_limit": 160})
                    messages = result["messages"]
                    record["messages"] = [message_to_dict(message) for message in messages]
                    record["answer"] = str(messages[-1].content)
                    plan = extract_plan(messages)
                    if plan is not None:
                        stored = await PlanStore(get_session_factory(), owner=owner, thread_id=thread_id, project_id="").read(plan["plan_id"])
                        record["plan"] = {
                            "plan_id": plan["plan_id"],
                            "revision": plan["revision"],
                            "status": plan["status"],
                            "summary": plan["summary"],
                            "metrics": graph_metrics(stored.nodes),
                        }
                    record["status"] = "completed"
                except Exception as exc:
                    record.update(status="failed", error=type(exc).__name__)
                record["seconds"] = round(time.monotonic() - started, 3)
                record["trace_sha256"] = digest(record)
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
                output.flush()
                print(f"{case['id']} {record['status']} {record['seconds']}s", flush=True)
    finally:
        reset_current_user(token)
        await close_engine()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["validate", "agents", "score"])
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="dev")
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--input", type=Path, nargs="+")
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--live-model", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--max-model-calls", type=int, choices=range(4, 41), default=24)
    parser.add_argument("--isolated-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()

    data, all_cases = load_cases(args.cases)
    cases = [case for case in all_cases if (args.split == "all" or case["split"] == args.split) and (not args.ids or case["id"] in args.ids)]
    if not cases or (args.ids and set(args.ids) != {case["id"] for case in cases}):
        parser.error("No cases or requested IDs are missing from selected split")
    if args.mode == "validate":
        print(
            json.dumps(
                {
                    "version": data["version"],
                    "cases": len(cases),
                    "families": len({case["family"] for case in cases}),
                    "sha256": hashlib.sha256(args.cases.read_bytes()).hexdigest(),
                },
                ensure_ascii=False,
            )
        )
        return 0
    if not args.output:
        parser.error("--output is required")
    args.output = args.output.resolve()
    if args.mode == "score":
        if not args.input:
            parser.error("--input is required")
        expected_digest = hashlib.sha256(args.cases.read_bytes()).hexdigest()
        for path in args.input:
            manifest_path = path.with_suffix(".manifest.json")
            if not manifest_path.exists():
                parser.error(f"Missing collection manifest for {path}")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("dataset_sha256") != expected_digest:
                parser.error("Collection used a different planning dataset snapshot")
        records = [record for path in args.input for record in read_jsonl(path)]
        reviews = json.loads(args.reviews.read_text(encoding="utf-8")) if args.reviews else []
        summary = score_records(cases, records, reviews)
        save(args.output, summary)
        print(json.dumps({key: value for key, value in summary.items() if key != "cases"}, ensure_ascii=False))
        return 0
    if not args.live_model or not args.model:
        parser.error("Agent runs require explicit --live-model and --model")
    if args.output.exists():
        parser.error("Output already exists; preserve prior observations with a new path")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if not args.isolated_child:
        save(
            args.output.with_suffix(".manifest.json"),
            {
                "dataset_sha256": hashlib.sha256(args.cases.read_bytes()).hexdigest(),
                "case_ids": [case["id"] for case in cases],
                "model": args.model,
                "max_model_calls": args.max_model_calls,
                "utc": datetime.now(UTC).isoformat(),
                "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            },
        )
        return isolated_child(args)
    if os.getenv("PYTHON_DOTENV_DISABLED") != "1" or not os.getenv("AGENT_BASE_HOME"):
        parser.error("Child requires isolated environment")
    asyncio.run(run_agents(cases, args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
