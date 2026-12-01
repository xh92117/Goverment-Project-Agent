"""Adversarial source-bound quantities; no real instrument or model calls."""

import json

import pytest

from app.ndt.report_review import review_material, validate_review


def review(body, vendor, *, selected=None, kind="result", verdict="supported"):
    context = {"reports": [{"title": "", "body": body, "sources": [{"kind": "published_result",
        "text": json.dumps({"snapshot": {"vendor_result": vendor}}, ensure_ascii=False)}]}]}
    evidence = review_material(context)["reports"][0]["evidence"]
    ids = [e["evidence_id"] for e in evidence if selected is None or selected(e)]
    if kind == "none":
        ids = []
    args = {"reports": [{"report_index": 0, "checks": [{"block_index": 0, "claim_type": kind,
        "verdict": verdict, "source_ids": ids, "reason": "故障注入：模型错误地认为来源支持整行。"}]}]}
    return validate_review(args, context)["reports"][0]["checks"][0]


@pytest.mark.parametrize("body,passed", [
    ("厚度为1.25 mm。", True), ("厚度为12.5 mm。", False),
    ("厚度为0.125 cm。", True), ("厚度为1.25 cm。", False),
    ("厚度为-1.25 mm。", False), ("厚度为1.25 MPa。", False),
    ("厚度为1.25e0 mm。", True), ("厚度为1e999999999 mm。", False),
    ("厚度为**12.5** **mm**。", False), ("厚度为`1.25` **mm**。", True),
])
def test_exact_quantity_and_conversion_binding(body, passed):
    result = review(body, {"thickness": {"value": 1.25, "unit": "mm"}})
    assert result["verdict"] == ("supported" if passed else "needs_revision")
    if passed:
        assert result["quantity_checks"][0]["conversion"] == "exact_rational"
        assert len(result["quantity_checks"][0]["source_paths"]) == 2


@pytest.mark.parametrize("kind,verdict", [("result", "supported"), ("conclusion", "supported"), ("none", "not_applicable")])
def test_tenfold_error_cannot_hide_behind_model_classification(kind, verdict):
    assert review("厚度为12.5 mm。", {"thickness": {"value": 1.25, "unit": "mm"}},
                  kind=kind, verdict=verdict)["verdict"] == "needs_revision"


def test_unit_cannot_be_borrowed_from_other_record_or_uncited_field():
    vendor = {"records": [{"id": "A", "value": 1.25}, {"id": "B", "value": 20, "unit": "mm"}]}
    result = review("厚度1.25 mm。", vendor)
    assert result["verdict"] == "needs_revision"
    vendor = {"value": 1.25, "unit": "mm"}
    assert review("厚度1.25 mm。", vendor, selected=lambda e: e["path"][-1] != "unit")["verdict"] == "needs_revision"


def test_quoted_quantity_remains_valid_but_other_bundle_value_does_not_help():
    vendor = {"measurement": "厚度1.25 mm。", "unrelated": "厚度12.5 mm。"}
    assert review("厚度1.25 mm。", vendor, selected=lambda e: e["path"][-1] == "measurement")["verdict"] == "supported"
    assert review("厚度12.5 mm。", vendor, selected=lambda e: e["path"][-1] == "measurement")["verdict"] == "needs_revision"


def test_precision_is_not_rounded_into_false_equality():
    assert review("厚度1.25000000000000000000000000001 mm。", {"summary": "厚度1.25 mm。"})["verdict"] == "needs_revision"


@pytest.mark.parametrize("text", ["厚度1.25 MM。", "面积1.25 mm²。", "面积1.25 mm^2。", "波速1.25 parsec。"])
def test_unaccepted_units_are_not_guessed_even_when_copied(text):
    assert review(text, {"summary": text})["verdict"] == "needs_revision"


@pytest.mark.parametrize("comparison,passed", [("1.25 mm < 2 mm", True), ("1.25 mm ≤ 1 mm", False),
    ("1.25 mm = 0.125 cm", True), ("1.25 mm > 2 MPa", False)])
def test_explicit_comparison_cannot_invert_arithmetic(comparison, passed):
    result = review(comparison, {"summary": "厚度1.25 mm，限值2 mm，另有1 mm、0.125 cm、2 MPa。"})
    assert result["verdict"] == ("supported" if passed else "needs_revision")


@pytest.mark.parametrize("status,passed", [("current", True), ("superseded", False), ("unknown", False)])
def test_engineering_verdict_needs_current_clause_and_result_even_with_valid_ids(status, passed):
    context = {"reports": [{"title": "", "body": "结论：合格。", "sources": [
        {"kind": "published_result", "text": json.dumps({"snapshot": {"vendor_result": {"value": 1.25, "unit": "mm"}}})},
        {"kind": "standard_evidence", "text": json.dumps({"content": "合成条款正文。", "current_status": {"status": status}})}]}]}
    evidence = review_material(context)["reports"][0]["evidence"]
    args = {"reports": [{"report_index": 0, "checks": [{"block_index": 0, "claim_type": "conclusion",
        "verdict": "supported", "source_ids": [e["evidence_id"] for e in evidence], "reason": "故障注入模型认为有依据。"}]}]}
    result = validate_review(args, context)["reports"][0]["checks"][0]
    assert result["verdict"] == ("supported" if passed else "needs_revision")


def test_missing_result_does_not_support_a_verdict_and_clear_non_verdict_remains_usable():
    assert review("结论：合格。", {"warnings": "待人工复核"})["verdict"] == "needs_revision"
    result = review("无法判定为合格。", {"summary": "资料不足，需人工复核。"}, kind="conclusion")
    assert result["verdict"] == "supported"


def test_iso_timestamp_and_ascii_record_id_are_not_measurements():
    for text in ("记录时间2026-10-26T16:10:00+08:00。", "原样保留编号A-12mm。"):
        result = review(text, {"summary": text})
        assert result["verdict"] == "supported" and not result.get("quantity_checks")


@pytest.mark.parametrize("text", ["厚度NaN mm。", "厚度NaNmm。", "厚度+Infinity mm。", "厚度-inf mm。"])
def test_non_finite_values_are_never_accepted_as_measurements(text):
    result = review(text, {"summary": text})
    assert result["verdict"] == "needs_revision" and any(q["status"] == "non_finite" for q in result["quantity_checks"])
