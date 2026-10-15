"""Scoring must never turn missing real usage/review into a successful result."""

import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("ndt_memory_eval", Path(__file__).resolve().parents[2] / "scripts/ndt_memory_eval.py")
evaluation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evaluation)


def test_frozen_corpus_and_missing_replays_remain_pending():
    corpus = evaluation.cases()
    assert len(corpus) == 100 and len({case["case_id"] for case in corpus}) == 100
    assert sum(case["split"] == "acceptance" for case in corpus) == 80
    for case in corpus:
        assert case["case_sha256"] == evaluation.digest({key: value for key, value in case.items() if key != "case_sha256"})
    result = evaluation.evaluate([], [])
    assert result["recorded_replays"] == 0 and result["missing_replays"] == 300


def test_unknown_cost_and_human_review_are_not_zero_or_correct():
    case = evaluation.cases()[0]
    row = {"case_id": case["case_id"], "case_sha256": case["case_sha256"], "scheme": "baseline", "model": "offline-fixture",
        "kind": "live_agent_run", "answer": "评测器测试夹具，不是实际业务结果", "source_refs": [], "usage_components": []}
    row["trace_sha256"] = evaluation.digest(row)
    score = evaluation.evaluate([row], [])["scores"][0]
    assert score["total_cost"] is None and score["answer_correct"] is None and score["human_review"] == "pending"
    label = {"trace_sha256": row["trace_sha256"], "case_sha256": case["case_sha256"], "reviewer": "offline-fixture", "answer_correct": False}
    assert evaluation.evaluate([row], [label])["scores"][0]["answer_correct"] is False
    row["answer"] = "changed"
    with pytest.raises(ValueError, match="changed"):
        evaluation.evaluate([row], [label])
