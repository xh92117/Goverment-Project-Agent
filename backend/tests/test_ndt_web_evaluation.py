"""Evaluation integrity: no answer leakage, honest denominators, actual graph runner."""

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("ndt_web_eval", ROOT / "backend/tests/evals/evaluate_ndt_research.py")
evaluation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evaluation)


def test_dataset_families_do_not_leak_across_splits():
    _, cases = evaluation.load_cases()
    assert len(cases) == 30
    splits = {name: {case["family"] for case in cases if case["split"] == name} for name in ("dev", "holdout")}
    assert not splits["dev"] & splits["holdout"]
    assert len([case for case in cases if case["split"] == "holdout"]) == 12
    for case in cases:
        assert evaluation.agent_input(case) == case["prompt"]
        assert all(url not in evaluation.agent_input(case) for url in case["reference_urls"])


def observation(case_id, payload):
    return {"case_id": case_id, "engine": "exa", "trust_env": False, "seconds": 1, "payload": payload, "payload_sha256": evaluation.digest(payload)}


def test_failure_is_not_no_results_or_successful_retrieval():
    _, cases = evaluation.load_cases()
    report = evaluation.score_records(cases, [observation("ut-exact", {"status": "failed", "results": []})])
    group = next(iter(report["groups"].values()))
    assert group["failed"] == 1 and group["no_results"] == 0
    assert group["official_topic_hit_rate_all_attempts"] == 0
    assert group["official_topic_hit_rate_successful_calls"] is None
    assert group["mean_topic_precision_proxy_successful_calls"] is None
    assert report["task_completion"] is None and report["premature_stop"] is None


def test_official_but_irrelevant_result_is_not_topic_hit():
    _, cases = evaluation.load_cases()
    payload = {"status": "ok", "results": [{"url": "https://std.samr.gov.cn/other", "title": "光伏 NB/T 11345", "content": ""}]}
    group = next(iter(evaluation.score_records(cases, [observation("ut-exact", payload)])["groups"].values()))
    assert group["official_topic_hits_proxy"] == 0
    assert group["mean_topic_precision_proxy_successful_calls"] == 0


def test_unknown_number_has_no_invented_negative_ground_truth():
    _, cases = evaluation.load_cases()
    case = next(case for case in cases if case["id"] == "incomplete-unknown")
    assert case["expected_disposition"] == "unverified"
    metrics = evaluation.candidate_metrics(case, {"status": "no_results", "results": []})
    assert metrics["official_topic_hit_proxy"] is None


def test_reject_changed_collection_or_duplicate_rows():
    _, cases = evaluation.load_cases()
    row = observation("ut-exact", {"status": "no_results", "results": []})
    with pytest.raises(ValueError, match="Duplicate"):
        evaluation.score_records(cases, [row, row])
    row["payload"]["status"] = "ok"
    with pytest.raises(ValueError, match="changed"):
        evaluation.score_records(cases, [row])


def test_domain_suffix_attack_does_not_count():
    assert not evaluation.official("https://std.samr.gov.cn.evil.example", ["samr.gov.cn"])
    assert evaluation.official("https://std.samr.gov.cn/path", ["samr.gov.cn"])


def test_incomplete_collection_reports_missing_cases():
    _, cases = evaluation.load_cases()
    report = evaluation.score_records(cases, [observation("ut-exact", {"status": "no_results", "results": []})])
    group = next(iter(report["groups"].values()))
    assert group["expected_search_cases"] == 28
    assert len(group["missing_case_ids"]) == 27


def test_agent_completion_requires_trace_bound_semantic_review():
    row = {
        "case_id": "case",
        "policy": "adaptive",
        "status": "completed",
        "budget": {"used": {"web_search": 2, "web_fetch": 1}, "model_calls": 5, "reported_tokens": 120, "unknown_usage_calls": 1},
    }
    row["trace_sha256"] = evaluation.digest(row)
    report = evaluation.score_agents([row])
    assert report["policies"]["adaptive"]["task_accuracy"] is None
    assert report["policies"]["adaptive"]["unknown_usage_calls"] == 1
    assert not report["quality_comparison_ready"]
    review = {
        "case_id": "case",
        "policy": "adaptive",
        "trace_sha256": row["trace_sha256"],
        "reviewer": "test",
        "rationale": "Evidence does not support the requested version",
        "task_correct": False,
        "citations_supported": False,
        "stop_decision": "premature",
    }
    checked = evaluation.score_agents([row], [review])
    assert checked["policies"]["adaptive"]["task_accuracy"] == 0
    assert checked["policies"]["adaptive"]["premature_stops"] == 1
    with pytest.raises(ValueError, match="match"):
        evaluation.score_agents([row], [{**review, "trace_sha256": "stale"}])


def test_three_policy_score_requires_all_case_pairs_and_reviews():
    assert evaluation.policy_grant("fixed_batch", "research-1", {"web_search": 6, "web_fetch": 8}) == {"web_search": 0, "web_fetch": 0}
    assert evaluation.policy_grant("adaptive", "research-1", {"web_search": 6}) == {"web_search": 6}
    rows = []
    for policy in ("fixed_batch", "large_batch", "adaptive"):
        row = {
            "case_id": "case",
            "policy": policy,
            "status": "completed",
            "seconds": 1.0,
            "budget": {"used": {"web_search": 2, "web_fetch": 1}, "model_calls": 5, "reported_tokens": 120, "unknown_usage_calls": 0},
        }
        row["trace_sha256"] = evaluation.digest(row)
        rows.append(row)
    report = evaluation.score_agents(rows[:2], expected_case_ids=["case"], expected_policies=["fixed_batch", "large_batch", "adaptive"])
    assert report["paired_case_count"] == 0
    assert report["missing_pairs"] == [{"case_id": "case", "policy": "adaptive"}]
    assert not report["quality_comparison_ready"]
    reviews = [
        {"case_id": row["case_id"], "policy": row["policy"], "trace_sha256": row["trace_sha256"], "reviewer": "qa", "rationale": "source checked", "task_correct": True, "stop_decision": "appropriate", "citations_supported": True}
        for row in rows
    ]
    complete = evaluation.score_agents(rows, reviews, expected_case_ids=["case"], expected_policies=["fixed_batch", "large_batch", "adaptive"])
    assert complete["paired_case_count"] == 1
    assert complete["quality_comparison_ready"]
    assert all(metrics["task_accuracy"] == 1 for metrics in complete["policies"].values())


def test_cli_requires_explicit_live_opt_in(monkeypatch, tmp_path):
    monkeypatch.setattr("sys.argv", ["eval", "agents", "--output", str(tmp_path / "out.jsonl")])
    with pytest.raises(SystemExit) as exc:
        evaluation.main()
    assert exc.value.code == 2
    assert not (tmp_path / "out.jsonl").exists()


def test_cli_rejects_incompatible_sdk_before_creating_manifest(monkeypatch, tmp_path):
    output = tmp_path / "out.jsonl"
    monkeypatch.setattr("sys.argv", ["eval", "agents", "--live-tools", "--live-model", "--model", "configured", "--output", str(output)])

    def incompatible_sdk():
        raise RuntimeError("incompatible SDK")

    monkeypatch.setattr(evaluation, "verify_agent_runtime", lambda _: incompatible_sdk())
    with pytest.raises(SystemExit) as exc:
        evaluation.main()
    assert exc.value.code == 2
    assert not output.exists()
    assert not output.with_suffix(".manifest.json").exists()


def test_baidu_only_evaluation_requires_key_not_exa_sdk(monkeypatch):
    monkeypatch.setattr(evaluation, "configured_baidu_key", lambda: "test-key")
    evaluation.verify_agent_runtime(["baidu"])
    monkeypatch.setattr(evaluation, "configured_baidu_key", lambda: None)
    with pytest.raises(RuntimeError, match="BAIDU_SEARCH_API_KEY"):
        evaluation.verify_agent_runtime(["baidu"])


# Reuse the existing disposable account/project fixture; no live models here.
from test_ndt_stage4 import gateway as gateway  # noqa: E402, F401
from test_ndt_stage7 import ndt as ndt  # noqa: E402, F401


def test_real_graph_evaluation_runner_isolated_and_bounded(ndt, monkeypatch, tmp_path):
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.tools import StructuredTool
    from test_ndt_adaptive_research import BODY, URL, ResearchLead, ResearchWorker
    from test_ndt_orchestration import config
    from test_ndt_review_20260917 import real_delegate

    from app.ndt import agent
    from deerflow.agents import runtime as shared_runtime
    from deerflow.config.agents_config import AgentConfig

    async def search(query: str, engine: str = "exa"):
        return {"status": "ok", "provider": engine, "results": [{"url": URL, "title": "public source"}]}

    async def fetch(url: str):
        return {"status": "ok", "content": BODY}

    async def noop(*args, **kwargs):
        pass

    summary_models = []

    def create_summary_model(**kwargs):
        model = FakeMessagesListChatModel(responses=[])
        summary_models.append(model)
        return model

    selected = [StructuredTool.from_function(coroutine=search, name="web_search", description="public search"), StructuredTool.from_function(coroutine=fetch, name="web_fetch", description="public fetch")]
    _, executor = real_delegate(ndt, monkeypatch, ResearchWorker(responses=[], step=7), integrations=selected)
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: ResearchWorker(responses=[], step=7))
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: ResearchLead(responses=[]))
    monkeypatch.setattr(shared_runtime, "create_chat_model", create_summary_model)
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "external_tools", lambda _: selected)
    monkeypatch.setattr("deerflow.config.get_app_config", config)
    monkeypatch.setattr("deerflow.persistence.engine.init_engine_from_config", noop)
    monkeypatch.setattr("deerflow.persistence.close_engine", noop)
    args = SimpleNamespace(output=tmp_path / "runs.jsonl", model="test", trust_env=False, policies=["fixed_batch", "large_batch", "adaptive"])
    asyncio.run(evaluation.run_agents([{"id": "smoke", "prompt": "public task", "reference_facts": ["GOLD_MUST_NOT_ENTER_AGENT"]}], args))
    records = evaluation.read_jsonl(args.output)
    assert len(summary_models) == len(args.policies)
    assert [record["policy"] for record in records] == ["fixed_batch", "large_batch", "adaptive"]
    for record in records:
        assert record["status"] == "completed"
        assert record["budget"]["used"] == {"web_search": 1, "web_fetch": 1}
        assert record["budget"]["reserved"] == {"web_search": 0, "web_fetch": 0}
        assert "GOLD_MUST_NOT_ENTER_AGENT" not in json.dumps(record)
        saved_hash = record.pop("trace_sha256")
        assert saved_hash == evaluation.digest(record)
