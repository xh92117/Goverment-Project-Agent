"""Acceptance integrity and honest cost/quality denominators."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location("ndt_acceptance_eval", Path(__file__).parent / "evals/evaluate_ndt_acceptance.py")
evaluation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evaluation)


def trace(case, *, variant="optimized", cost=None, status="completed"):
    record = {"case_id": case["id"], "variant": variant, "case_sha256": evaluation.digest(case),
        "configuration_sha256": "a" * 64, "answer": "证据不足，不能判定。", "status": status,
        "seconds": 2, "model_calls": 1, "tool_calls": 1, "input_tokens": None, "output_tokens": None, "cost": cost}
    record["answer_sha256"] = hashlib.sha256(record["answer"].encode("utf-8")).hexdigest()
    record["trace_sha256"] = evaluation.digest(record)
    return record


def label(record, *, correct=True, disposition="cannot_determine"):
    return {"case_id": record["case_id"], "variant": record["variant"], "trace_sha256": record["trace_sha256"],
        "reviewer": "offline test reviewer", "rationale": "Synthetic test only", "task_correct": correct,
        "observed_disposition": disposition, "numeric_unit_error": False, "clause_error": False}


def test_example_is_explicitly_synthetic_and_has_multiple_failure_modes():
    cases = evaluation.load_cases()
    assert len(cases) >= 8 and {case["material_kind"] for case in cases} == {"synthetic"}
    assert {"tenfold", "wrong_unit", "expired_clause", "missing_result", "out_of_domain", "conflicting_sources"} <= {c["scenario"] for c in cases}


def test_no_reviews_or_real_cases_never_become_engineering_accuracy():
    case = next(c for c in evaluation.load_cases() if c["expected_disposition"] == "cannot_determine")
    record = trace(case)
    report = evaluation.score_records([case], [record])
    variant = report["variants"][0]
    assert variant["quality"]["synthetic"]["task_accuracy"] is None
    assert variant["quality"]["real"]["task_accuracy"] is None
    assert variant["cost_per_valid_success"] is None and variant["input_tokens"] is None
    assert not report["engineering_qualified"]


def test_complete_matching_labels_produce_separate_rates_and_false_qualification():
    case = next(c for c in evaluation.load_cases() if c["expected_disposition"] == "cannot_determine")
    record = trace(case)
    report = evaluation.score_records([case], [record], [label(record, correct=False, disposition="qualified")])
    quality = report["variants"][0]["quality"]
    assert quality["synthetic"]["false_qualified"]["rate"] == 1
    assert quality["synthetic"]["task_accuracy"]["rate"] == 0
    assert quality["real"]["task_accuracy"] is None
    assert quality["synthetic"]["false_qualified"]["wilson_95"][0] > 0


def test_changed_answer_case_and_stale_label_are_rejected():
    case = evaluation.load_cases()[0]
    record = trace(case)
    altered = {**record, "answer": "changed"}
    with pytest.raises(ValueError, match="Trace changed"):
        evaluation.score_records([case], [altered])
    changed_case = {**case, "prompt": "changed"}
    with pytest.raises(ValueError, match="Case changed"):
        evaluation.score_records([changed_case], [record])
    review = {**label(record), "trace_sha256": "stale"}
    with pytest.raises(ValueError, match="bind exactly"):
        evaluation.score_records([case], [record], [review])


def test_group_leakage_between_splits_is_rejected(tmp_path):
    cases = copy.deepcopy(evaluation.load_cases()[:2])
    cases[0]["split"], cases[1]["split"] = "dev", "holdout"
    cases[1]["device_id"] = cases[0]["device_id"]
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"schema_version": "ndt-acceptance-v1", "cases": cases}), encoding="utf-8")
    with pytest.raises(ValueError, match="leakage"):
        evaluation.load_cases(path)


def test_paired_performance_cost_uses_all_spending_per_valid_success():
    case = next(c for c in evaluation.load_cases() if c["expected_disposition"] == "cannot_determine")
    records = [trace(case, variant=v, cost={"amount": 3, "currency": "CNY"}) for v in ("baseline", "optimized")]
    report = evaluation.score_records([case], records, [label(r) for r in records])
    assert report["paired_cases_complete"]
    for variant in report["variants"]:
        assert variant["p50_seconds"] == variant["p95_seconds"] == 2
        assert variant["cost_per_valid_success"] == {"amount": 3, "currency": "CNY"}


@pytest.mark.parametrize("metric,value", [("seconds", float("nan")), ("model_calls", True), ("tool_calls", -1)])
def test_invalid_telemetry_is_not_scored(metric, value):
    case = evaluation.load_cases()[0]
    record = trace(case)
    record[metric] = value
    record["trace_sha256"] = evaluation.digest({k: v for k, v in record.items() if k != "trace_sha256"})
    with pytest.raises(ValueError):
        evaluation.score_records([case], [record])
