"""Local Chinese NDT web evaluation. No network or model use without explicit flags."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import yaml

ROOT = Path(__file__).resolve().parents[3]
CASES = Path(__file__).with_name("ndt_web_research_cases.yaml")


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def load_cases(path=CASES):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    cases = []
    seen = set()
    for family in data["families"]:
        if family["split"] not in {"dev", "holdout"}:
            raise ValueError("Unknown split")
        for case in family["cases"]:
            if case["id"] in seen or not case["prompt"].strip():
                raise ValueError("Cases need unique IDs and nonempty prompts")
            seen.add(case["id"])
            cases.append({**{k: v for k, v in family.items() if k != "cases"}, **case, "family": family["id"]})
    return data, cases


def agent_input(case):
    # Never pass reference URLs, expected facts, labels, or hand-written queries.
    return case["prompt"]


def policy_grant(policy, research_id, limits):
    if policy == "fixed_batch" and research_id:
        return dict.fromkeys(limits, 0)
    return limits


def normalize(text):
    return re.sub(r"\s+", "", str(text)).lower().replace("—", "-").replace("–", "-")


def official(url, domains):
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def candidate_metrics(case, payload):
    results = payload.get("results", [])
    terms = case["identity_terms"]
    if not terms:
        return {"result_count": len(results), "topic_precision_proxy": None, "official_topic_hit_proxy": None}
    matches = [all(normalize(term) in normalize(item.get("title", "") + " " + item.get("content", "")) for term in terms) for item in results]
    return {
        "result_count": len(results),
        "topic_precision_proxy": sum(matches) / len(results) if results else None,
        "official_topic_hit_proxy": any(match and official(item.get("url", ""), case["official_domains"]) for item, match in zip(results, matches, strict=True)),
        "top3_official_topic_hit_proxy": any(match and official(item.get("url", ""), case["official_domains"]) for item, match in list(zip(results, matches, strict=True))[:3]),
    }


def score_records(cases, records):
    by_id = {case["id"]: case for case in cases}
    keys = set()
    groups = {}
    for record in records:
        key = (record["case_id"], record["engine"], record["trust_env"])
        if key in keys:
            raise ValueError("Duplicate case/engine/network observation; score repeat runs separately")
        keys.add(key)
        if record["payload_sha256"] != digest(record["payload"]):
            raise ValueError("Collection payload changed")
        case = by_id[record["case_id"]]
        group = groups.setdefault(f"{record['engine']}:trust_env={record['trust_env']}", [])
        group.append({"case_id": case["id"], "split": case["split"], "status": record["payload"]["status"], "seconds": record["seconds"], **candidate_metrics(case, record["payload"])})
    summary = {}
    for name, rows in groups.items():
        eligible = [row for row in rows if row["official_topic_hit_proxy"] is not None]
        successes = [row for row in eligible if row["status"] == "ok"]
        precisions = [row["topic_precision_proxy"] for row in successes if row["topic_precision_proxy"] is not None]
        summary[name] = {
            "expected_search_cases": sum(case["query"] is not None for case in cases),
            "missing_case_ids": sorted({case["id"] for case in cases if case["query"] is not None} - {row["case_id"] for row in rows}),
            "calls": len(rows),
            "ok": sum(row["status"] == "ok" for row in rows),
            "failed": sum(row["status"] == "failed" for row in rows),
            "no_results": sum(row["status"] == "no_results" for row in rows),
            "eligible_cases": len(eligible),
            "official_topic_hits_proxy": sum(row["official_topic_hit_proxy"] for row in eligible),
            "official_topic_hit_rate_all_attempts": sum(row["official_topic_hit_proxy"] for row in eligible) / len(eligible) if eligible else None,
            "official_topic_hit_rate_successful_calls": sum(row["official_topic_hit_proxy"] for row in successes) / len(successes) if successes else None,
            "mean_topic_precision_proxy_successful_calls": sum(precisions) / len(precisions) if precisions else None,
            "mean_seconds": sum(row["seconds"] for row in rows) / len(rows),
            "cases": rows,
        }
    return {
        "kind": "live_retrieval_proxy_metrics",
        "groups": summary,
        "task_completion": None,
        "citation_support": None,
        "premature_stop": None,
        "note": "Identity terms plus official domain are candidate signals, not semantic judgments. Failed calls remain in all-attempt denominators. No model scheduler was evaluated by this collection.",
    }


def score_agents(records, reviews=(), *, expected_case_ids=None, expected_policies=None):
    """Require trace-bound external labels; execution completion is not task success."""
    keyed = {}
    for record in records:
        key = (record["case_id"], record["policy"])
        if key in keyed or record["trace_sha256"] != digest({k: v for k, v in record.items() if k != "trace_sha256"}):
            raise ValueError("Duplicate or altered agent trace")
        keyed[key] = record
    labels = {}
    for review in reviews:
        key = (review["case_id"], review["policy"])
        if key in labels or key not in keyed or review.get("trace_sha256") != keyed[key]["trace_sha256"]:
            raise ValueError("Review does not match exactly one current trace")
        if not review.get("reviewer") or not review.get("rationale") or type(review.get("task_correct")) is not bool:
            raise ValueError("Review requires reviewer, rationale and task_correct label")
        if review.get("stop_decision") not in {"appropriate", "premature", "oversearch", "unknown"}:
            raise ValueError("Unknown stop decision")
        if review.get("citations_supported") is not None and type(review["citations_supported"]) is not bool:
            raise ValueError("Citation support must be a Boolean or unreviewed null")
        labels[key] = review
    policy_names = sorted(set(expected_policies or ()) or {key[1] for key in keyed})
    case_ids = set(expected_case_ids or ()) or {key[0] for key in keyed}
    policies = {}
    for policy in policy_names:
        rows = [row for key, row in keyed.items() if key[1] == policy]
        reviewed = [label for key, label in labels.items() if key[1] == policy]
        fully_reviewed = bool(rows) and {row["case_id"] for row in rows} == case_ids and len(reviewed) == len(rows)
        policies[policy] = {
            "runs": len(rows),
            "reviewed_runs": len(reviewed),
            "execution_failures": sum(row["status"] != "completed" for row in rows),
            "search_calls": sum(row["budget"]["used"]["web_search"] for row in rows),
            "fetch_calls": sum(row["budget"]["used"]["web_fetch"] for row in rows),
            "model_calls": sum(row["budget"]["model_calls"] for row in rows),
            "reported_tokens": sum(row["budget"]["reported_tokens"] for row in rows),
            "unknown_usage_calls": sum(row["budget"]["unknown_usage_calls"] for row in rows),
            "mean_seconds": sum(row["seconds"] for row in rows) / len(rows) if rows and all("seconds" in row for row in rows) else None,
            "task_accuracy": sum(label["task_correct"] for label in reviewed) / len(rows) if fully_reviewed else None,
            "premature_stops": sum(label["stop_decision"] == "premature" for label in reviewed) if fully_reviewed and all(label["stop_decision"] != "unknown" for label in reviewed) else None,
            "unnecessary_continuations": sum(label["stop_decision"] == "oversearch" for label in reviewed) if fully_reviewed and all(label["stop_decision"] != "unknown" for label in reviewed) else None,
            "citation_support_rate": sum(label["citations_supported"] for label in reviewed) / len(rows) if fully_reviewed and all(label.get("citations_supported") is not None for label in reviewed) else None,
        }
    pairs = {policy: {key[0] for key in keyed if key[1] == policy} for policy in policies}
    paired = set.intersection(*(pairs[policy] for policy in policies)) if len(policies) >= 2 else set()
    expected_pairs = {(case_id, policy) for case_id in case_ids for policy in policies}
    return {
        "kind": "actual_ndt_graph_budget_policy_comparison",
        "policies": policies,
        "paired_case_count": len(paired),
        "missing_pairs": sorted([{"case_id": case_id, "policy": policy} for case_id, policy in expected_pairs - set(keyed)], key=lambda item: (item["case_id"], item["policy"])),
        "quality_comparison_ready": len(policies) >= 2 and set(keyed) == expected_pairs and set(labels) == expected_pairs,
        "note": (
            "All policies retain current evidence validation and prompts. fixed_batch denies continuation of the same research task, "
            "large_batch grants the whole search allowance initially, and adaptive grants a smaller renewable batch. "
            "This is a controlled policy comparison, not a historical binary replay. Live retrieval varies over time; "
            "trace-bound human reviews and repeated paired runs are needed for a quality or cost claim."
        ),
    }


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def configured_baidu_key():
    from dotenv import dotenv_values

    return os.environ.get("BAIDU_SEARCH_API_KEY") or dotenv_values(ROOT / ".env", interpolate=False).get("BAIDU_SEARCH_API_KEY")


def verify_agent_runtime(engines):
    """Fail before a paid graph run when a selected provider cannot run."""
    if "baidu" in engines and not configured_baidu_key():
        raise RuntimeError("Baidu search requires BAIDU_SEARCH_API_KEY in the repository .env or process environment")
    if "exa" not in engines:
        return
    try:
        from mcp.client.streamable_http import streamablehttp_client  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Exa MCP SDK is incompatible; run the evaluation with the repository .venv") from exc


async def collect(cases, args):
    from deerflow.community.agent_reach.tools import web_search_tool

    # Call the shipping adapter, never Codex's own web search as an engine substitute.
    # Sequential calls avoid public-provider throttling; each record is durable.
    with args.output.open("x", encoding="utf-8") as output:
        for index, case in enumerate(cases):
            if not case["query"]:
                continue
            engines = args.engines if index % 2 == 0 else list(reversed(args.engines))
            for engine in engines:
                started = time.monotonic()
                payload = json.loads(await web_search_tool.ainvoke({"query": case["query"], "engine": engine, "max_results": args.max_results}))
                record = {
                    "case_id": case["id"],
                    "split": case["split"],
                    "engine": engine,
                    "trust_env": args.trust_env,
                    "query": case["query"],
                    "max_results": args.max_results,
                    "utc": datetime.now(UTC).isoformat(),
                    "seconds": round(time.monotonic() - started, 3),
                    "payload": payload,
                    "payload_sha256": digest(payload),
                }
                output.write(json.dumps(record, ensure_ascii=False) + "\n")
                output.flush()
                print(json.dumps({k: record[k] for k in ("case_id", "engine", "seconds")}) + " " + payload["status"], flush=True)


async def verify_sources(cases, args):
    """Reference availability checks are separate from blind agent evaluation."""
    from deerflow.community.agent_reach.tools import web_fetch_tool

    with args.output.open("x", encoding="utf-8") as output:
        for url in dict.fromkeys(url for case in cases for url in case["reference_urls"]):
            started = time.monotonic()
            payload = json.loads(await web_fetch_tool.ainvoke({"url": url, "max_chars": 12000}))
            # Store a reproducible body digest and short diagnostic preview, not
            # an archive of copyrighted standards or full source publications.
            body = payload.pop("content", "")
            record = {
                "kind": "reference_availability_only",
                "url": url,
                "utc": datetime.now(UTC).isoformat(),
                "seconds": round(time.monotonic() - started, 3),
                "trust_env": args.trust_env,
                "body_sha256": hashlib.sha256(body.encode()).hexdigest() if body else None,
                "body_chars": len(body),
                "preview": body[:180],
                "payload": payload,
            }
            output.write(json.dumps(record, ensure_ascii=False) + "\n")
            output.flush()
            print(json.dumps({"url": url, "status": payload["status"], "body_chars": len(body), "seconds": record["seconds"]}), flush=True)


def isolated_child(args):
    sys.path.insert(0, str(ROOT / "scripts"))
    from ndt_baseline import isolated_environment

    with tempfile.TemporaryDirectory(prefix="ndt-web-eval-") as directory:
        env = isolated_environment(Path(directory))
        config_path = Path(env["AGENT_BASE_CONFIG_PATH"])
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["config_version"] = 18
        config["tools"] = [{"name": name, "group": "web", "use": f"deerflow.community.agent_reach.tools:{name}_tool", "timeout": 20, "trust_env": args.trust_env} for name in ("web_search", "web_fetch")]
        config["tool_groups"] = [{"name": "web"}]
        config["tools"][0]["providers"] = args.engines
        if "baidu" in args.engines:
            key = configured_baidu_key()
            if key:
                env["BAIDU_SEARCH_API_KEY"] = key
        if args.mode == "agents":
            # Explicit model opt-in: only the selected model and its referenced
            # environment variables enter the disposable child; no account data.
            from dotenv import dotenv_values

            original = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
            model = next((model for model in original["models"] if model["name"] == args.model), None)
            if not model:
                raise ValueError("Select a configured model name")
            secrets = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}

            def copy_variables(value):
                if isinstance(value, str) and value.startswith("$"):
                    key = value[1:]
                    if key not in secrets or secrets[key] is None:
                        raise ValueError("Selected model has an unresolved environment variable")
                    env[key] = secrets[key]
                elif isinstance(value, dict):
                    for child in value.values():
                        copy_variables(child)
                elif isinstance(value, list):
                    for child in value:
                        copy_variables(child)

            copy_variables(model)
            config["models"] = [{**model, "max_retries": 0, "timeout": 60, "max_tokens": 2000}]
            # max_turns is a LangGraph superstep ceiling, not an LLM-call count.
            # Multiple middleware nodes execute between model calls. The shared
            # ResearchRun ledger enforces the explicit paid-call budget instead.
            config["subagents"] = {"enabled": True, "max_turns": 256, "timeout_seconds": 180, "research": {"max_searches": 12, "max_fetches": 12, "max_model_calls": args.max_model_calls, "timeout_seconds": 240}}
        config_path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
        return subprocess.run([sys.executable, str(Path(__file__).resolve()), *sys.argv[1:], "--isolated-child"], cwd=ROOT, env=env).returncode


async def run_agents(cases, args):
    """Actual standalone NDT graph under a shared per-run model/tool ceiling."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from langchain_core.messages import HumanMessage, ToolMessage, message_to_dict

    from deerflow.tools.ndt_protocol import LEAD_MESSAGES
    from app.ndt import agent, web_access
    from app.ndt.research import ResearchRun
    from deerflow.config import get_app_config
    from deerflow.persistence import close_engine
    from deerflow.persistence.engine import init_engine_from_config
    from deerflow.runtime.user_context import reset_current_user, set_current_user

    config = get_app_config()

    class FixedBatchResearchRun(ResearchRun):
        def begin(self, *, research_id, binding, goals, assignment, limits):
            # The same research task cannot renew its first grant. A new
            # assignment still draws from the shared request budget.
            limits = policy_grant("fixed_batch", research_id, limits)
            return super().begin(research_id=research_id, binding=binding, goals=goals, assignment=assignment, limits=limits)

    await init_engine_from_config(config.database)
    token = set_current_user(SimpleNamespace(id="public-research-evaluation"))
    try:
        with args.output.open("x", encoding="utf-8") as output:
            for index, case in enumerate(cases):
                selected_policies = list(getattr(args, "policies", ["large_batch", "adaptive"]))
                policies = selected_policies[index % len(selected_policies):] + selected_policies[:index % len(selected_policies)]
                for policy in policies:
                    ledger = (FixedBatchResearchRun if policy == "fixed_batch" else ResearchRun)(config.subagents.research)
                    model_responses = []
                    original_record_usage = ledger.record_usage

                    def record_usage(response):
                        with ledger.lock:
                            original_record_usage(response)
                            model_responses.extend(message_to_dict(message) for message in response.result)

                    # All policies share model, total budgets, source validation
                    # and prompts. Only initial grant/continuation differs.
                    limits = {**web_access.WEB_RESEARCH_LIMITS, "standard": {"web_search": 12, "web_fetch": 12}} if policy == "large_batch" else web_access.WEB_RESEARCH_LIMITS
                    context = {"project_id": "", "thread_id": f"eval-{case['id']}-{policy}", "model_name": args.model,
                               "thinking_enabled": False, "execution_mode": "standard", "ndt_web_search_enabled": True}
                    started = time.monotonic()
                    record = {"case_id": case["id"], "policy": policy, "model": args.model, "trust_env": args.trust_env, "utc": datetime.now(UTC).isoformat()}
                    with patch.object(agent, "ResearchRun", return_value=ledger), patch.object(web_access, "WEB_RESEARCH_LIMITS", limits), patch.object(ledger, "record_usage", record_usage):
                        graph = agent.make_ndt_agent({"context": context}, app_config=config)
                        try:
                            async with asyncio.timeout(300):
                                result = await graph.ainvoke({"messages": [HumanMessage(content=agent_input(case))]}, config={"recursion_limit": 120})
                            record["messages"] = [message_to_dict(message) for message in result["messages"]]
                            record["answer"] = result["messages"][-1].content
                            record["research"] = [json.loads(message.content).get("data") for message in result["messages"] if isinstance(message, ToolMessage) and message.name in LEAD_MESSAGES]
                            record["status"] = "completed"
                        except Exception as exc:
                            # Never serialize exception text: provider errors may
                            # contain credentials or confidential request headers.
                            record.update(status="failed", error=type(exc).__name__)
                    record["seconds"] = round(time.monotonic() - started, 3)
                    record["budget"] = ledger.snapshot()
                    record["model_responses"] = model_responses
                    record["sources"] = [{"research_id": task.research_id, "searches": task.searches, "fetches": task.fetches, "evidence": task.evidence} for task in ledger.tasks.values()]
                    record["trace_sha256"] = digest(record)
                    output.write(json.dumps(record, ensure_ascii=False) + "\n")
                    output.flush()
                    print(f"{case['id']} {policy} {record['status']} {record['seconds']}s", flush=True)
    finally:
        reset_current_user(token)
        await close_engine()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["validate", "collect", "sources", "score", "agents"])
    parser.add_argument("--cases", type=Path, default=CASES)
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="dev")
    parser.add_argument("--ids", nargs="+")
    parser.add_argument("--engines", nargs="+", choices=["baidu", "exa", "bing_cn"], default=["exa", "bing_cn"])
    parser.add_argument("--trust-env", action="store_true")
    parser.add_argument("--max-results", type=int, choices=range(1, 11), default=5)
    parser.add_argument("--live-tools", action="store_true")
    parser.add_argument("--live-model", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--max-model-calls", type=int, choices=range(4, 25), default=24, help="Shared lead/worker model-call cap per case and policy; graph steps have a separate ceiling")
    parser.add_argument("--policies", nargs="+", choices=["fixed_batch", "large_batch", "adaptive"], default=["large_batch", "adaptive"])
    parser.add_argument("--input", type=Path, nargs="+")
    parser.add_argument("--reviews", type=Path, help="JSON list of trace-bound semantic reviews for agent runs")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--isolated-child", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if len(args.policies) != len(set(args.policies)):
        parser.error("Policies must be unique")
    data, all_cases = load_cases(args.cases)
    cases = [case for case in all_cases if (args.split == "all" or case["split"] == args.split) and (not args.ids or case["id"] in args.ids)]
    if not cases or (args.ids and set(args.ids) != {case["id"] for case in cases}):
        parser.error("No cases or requested IDs are missing from selected split")
    if args.mode == "validate":
        print(json.dumps({"version": data["version"], "cases": len(cases), "families": len({case["family"] for case in cases}), "sha256": hashlib.sha256(args.cases.read_bytes()).hexdigest()}, ensure_ascii=False))
        return 0
    if not args.output:
        parser.error("--output is required")
    args.output = args.output.resolve()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.mode == "score":
        if not args.input:
            parser.error("--input is required")
        records = [row for path in args.input for row in read_jsonl(path)]
        if records and "policy" in records[0]:
            manifests = [json.loads(path.with_suffix(".manifest.json").read_text(encoding="utf-8")) for path in args.input]
            if any(manifest["dataset_sha256"] != hashlib.sha256(args.cases.read_bytes()).hexdigest() for manifest in manifests):
                parser.error("Agent run used a different dataset snapshot")
            expected_cases = sorted({case_id for manifest in manifests for case_id in manifest["case_ids"]})
            expected_policies = sorted({policy for manifest in manifests for policy in manifest.get("policies", [])}) or None
            summary = score_agents(
                records,
                json.loads(args.reviews.read_text(encoding="utf-8")) if args.reviews else [],
                expected_case_ids=expected_cases,
                expected_policies=expected_policies,
            )
        else:
            for path in args.input:
                manifest = json.loads(path.with_suffix(".manifest.json").read_text(encoding="utf-8"))
                if manifest["dataset_sha256"] != hashlib.sha256(args.cases.read_bytes()).hexdigest():
                    parser.error("Collection used a different dataset snapshot")
            summary = score_records(cases, records)
        save(args.output, summary)
        print(json.dumps({name: {key: value for key, value in metrics.items() if key != "cases"} for name, metrics in summary.get("groups", summary.get("policies", {})).items()}, ensure_ascii=False))
        return 0
    if not args.live_tools or (args.mode == "agents" and (not args.live_model or not args.model)):
        parser.error("Live calls require --live-tools; agents also require --live-model and --model")
    if args.output.exists():
        parser.error("Output already exists; preserve prior observations with a new path")
    if not args.isolated_child:
        if args.mode == "agents":
            try:
                verify_agent_runtime(args.engines)
            except RuntimeError as exc:
                parser.error(str(exc))
        save(
            args.output.with_suffix(".manifest.json"),
            {
                "dataset_sha256": hashlib.sha256(args.cases.read_bytes()).hexdigest(),
                "case_ids": [case["id"] for case in cases],
                "mode": args.mode,
                "model": args.model,
                "max_model_calls": args.max_model_calls,
                "policies": args.policies,
                "trust_env": args.trust_env,
                "engines": args.engines,
                "max_results": args.max_results,
                "utc": datetime.now(UTC).isoformat(),
                "code_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            },
        )
        return isolated_child(args)
    if os.getenv("PYTHON_DOTENV_DISABLED") != "1" or not os.getenv("AGENT_BASE_HOME"):
        parser.error("Child requires isolated environment")
    runner = {"collect": collect, "sources": verify_sources, "agents": run_agents}[args.mode]
    asyncio.run(runner(cases, args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
