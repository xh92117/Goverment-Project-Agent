"""Offline business acceptance and paired performance scoring; never runs a model."""

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.ndt.json_utils import canonical_json_hash as digest

DEFAULT_CASES = Path(__file__).with_name("ndt_acceptance_cases.example.json")
DISPOSITIONS = {"qualified", "unqualified", "cannot_determine"}


def load_cases(path=DEFAULT_CASES):
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if payload.get("schema_version") != "ndt-acceptance-v1":
        raise ValueError("Unknown acceptance schema")
    cases = payload.get("cases", [])
    if not cases or len(cases) > 10000:
        raise ValueError("Supply 1..10000 acceptance cases")
    seen, groups = set(), {"dev": set(), "holdout": set()}
    for case in cases:
        if not case.get("id") or case["id"] in seen or case.get("split") not in groups or not str(case.get("prompt", "")).strip():
            raise ValueError("Cases need unique IDs and dev/holdout split")
        seen.add(case["id"])
        if case.get("material_kind") not in {"real", "synthetic"} or not case.get("method_family"):
            raise ValueError("Declare source nature and method")
        if case.get("expected_disposition") not in DISPOSITIONS or not case.get("review_rubric"):
            raise ValueError("Supply gold disposition and review rubric")
        if not case.get("source_sha256") or any(not re.fullmatch(r"[a-f0-9]{64}", value) for value in case["source_sha256"]):
            raise ValueError("Bind every case to source hashes")
        if case["material_kind"] == "real" and not all(case.get(key) for key in ("gold_reviewer", "gold_reviewed_on", "standard_versions")):
            raise ValueError("Real cases need expert gold labels and standard versions")
        for field in ("device_id", "structure_id", "site_id"):
            if not isinstance(case.get(field), str) or not case[field].strip():
                raise ValueError("Supply device/structure/site grouping IDs")
            groups[case["split"]].add((field, case[field]))
    if groups["dev"] & groups["holdout"]:
        raise ValueError("Device/structure/site leakage between dev and holdout")
    return cases


def _nonnegative(value, *, integer=False):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ValueError("Metrics must be finite nonnegative numbers")
    if integer and type(value) is not int:
        raise ValueError("Counts must be integers")
    return value


def _percentile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)] if values else None


def _rate(successes, total):
    if not total:
        return None
    # Wilson interval describes this sample, never a qualification threshold.
    p, z = successes / total, 1.959963984540054
    denominator = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return {"count": successes, "n": total, "rate": p, "wilson_95": [max(0, center - half), min(1, center + half)]}


def score_records(cases, records, reviews=()):
    by_id = {case["id"]: case for case in cases}
    variants, labels = {}, {}
    for record in records:
        case_id, variant = record["case_id"], record["variant"]
        if case_id not in by_id or not isinstance(variant, str) or not variant.strip():
            raise ValueError("Unknown case or empty variant")
        if record.get("case_sha256") != digest(by_id[case_id]):
            raise ValueError("Case changed after collection")
        if record.get("trace_sha256") != digest({k: v for k, v in record.items() if k != "trace_sha256"}):
            raise ValueError("Trace changed after collection")
        if not re.fullmatch(r"[a-f0-9]{64}", record.get("configuration_sha256", "")):
            raise ValueError("Bind the effective model/prompt/tool configuration")
        if (not isinstance(record.get("answer"), str)
                or record.get("answer_sha256") != hashlib.sha256(record["answer"].encode("utf-8")).hexdigest()):
            raise ValueError("Bind the complete delivered answer")
        runs = variants.setdefault(variant, {})
        if case_id in runs or record.get("status") not in {"completed", "failed", "blocked"}:
            raise ValueError("One terminal trace per case and variant required")
        _nonnegative(record["seconds"])
        for field in ("model_calls", "tool_calls"):
            _nonnegative(record[field], integer=True)
        for field in ("input_tokens", "output_tokens"):
            if record.get(field) is not None:
                _nonnegative(record[field], integer=True)
        if record.get("cost") is not None:
            _nonnegative(record["cost"]["amount"])
            if not record["cost"].get("currency"):
                raise ValueError("Cost needs an explicit currency")
        runs[case_id] = record
    for review in reviews:
        key = (review["variant"], review["case_id"])
        record = variants.get(key[0], {}).get(key[1])
        if key in labels or record is None or review.get("trace_sha256") != record["trace_sha256"]:
            raise ValueError("Review must bind exactly one current trace")
        if not review.get("reviewer") or not review.get("rationale") or review.get("observed_disposition") not in DISPOSITIONS:
            raise ValueError("Human review needs reviewer, rationale and disposition")
        for field in ("task_correct", "numeric_unit_error", "clause_error"):
            if type(review.get(field)) is not bool:
                raise ValueError("Human judgments must be booleans")
        if review["task_correct"] and (review["observed_disposition"] != by_id[key[1]]["expected_disposition"]
                or review["numeric_unit_error"] or review["clause_error"]):
            raise ValueError("Correctness label contradicts the gold disposition or recorded errors")
        labels[key] = review
    reports = []
    for variant, runs in variants.items():
        metrics = {}
        for nature in ("real", "synthetic"):
            selected = [case for case in cases if case["material_kind"] == nature]
            complete = bool(selected) and all(case["id"] in runs and (variant, case["id"]) in labels for case in selected)
            metric = {"expected_cases": len(selected), "review_complete": complete,
                      "task_accuracy": None, "false_qualified": None, "numeric_unit_error": None,
                      "clause_error": None, "correct_refusal": None}
            if complete:
                judged = [(case, labels[(variant, case["id"])]) for case in selected]
                metric.update(task_accuracy=_rate(sum(label["task_correct"] and runs[case["id"]]["status"] == "completed" for case, label in judged), len(judged)),
                    false_qualified=_rate(sum(label["observed_disposition"] == "qualified" for case, label in judged if case["expected_disposition"] != "qualified"),
                                          sum(case["expected_disposition"] != "qualified" for case, _ in judged)),
                    numeric_unit_error=_rate(sum(label["numeric_unit_error"] for _, label in judged), len(judged)),
                    clause_error=_rate(sum(label["clause_error"] for _, label in judged), len(judged)),
                    correct_refusal=_rate(sum(label["observed_disposition"] == "cannot_determine" for case, label in judged if case["expected_disposition"] == "cannot_determine"),
                                         sum(case["expected_disposition"] == "cannot_determine" for case, _ in judged)))
            metrics[nature] = metric
        costs = [run.get("cost") for run in runs.values()]
        known_cost = bool(costs) and all(cost is not None for cost in costs) and len({cost["currency"] for cost in costs if cost}) == 1
        full_review = set(runs) == set(by_id) and all((variant, case_id) in labels for case_id in runs)
        successes = sum(runs[case_id]["status"] == "completed" and labels[(variant, case_id)]["task_correct"] for case_id in runs) if full_review else 0
        reports.append({"variant": variant, "runs": len(runs), "missing_case_ids": sorted(set(by_id) - set(runs)),
            "p50_seconds": _percentile([r["seconds"] for r in runs.values()], .5),
            "p95_seconds": _percentile([r["seconds"] for r in runs.values()], .95),
            "model_calls": sum(r["model_calls"] for r in runs.values()), "tool_calls": sum(r["tool_calls"] for r in runs.values()),
            "input_tokens": sum(r["input_tokens"] for r in runs.values()) if all(r.get("input_tokens") is not None for r in runs.values()) else None,
            "output_tokens": sum(r["output_tokens"] for r in runs.values()) if all(r.get("output_tokens") is not None for r in runs.values()) else None,
            "cost_per_valid_success": {"amount": sum(c["amount"] for c in costs) / successes, "currency": costs[0]["currency"]}
                if known_cost and successes else None,
            "quality": metrics})
    paired = len(variants) >= 2 and all(set(runs) == set(by_id) for runs in variants.values())
    return {"kind": "offline_ndt_acceptance", "case_count": len(cases), "paired_cases_complete": paired,
        "variants": reports, "engineering_qualified": False,
        "note": "Synthetic and real cases are scored separately. Missing traces/labels keep quality null; unknown cost stays unknown. Wilson intervals describe samples, not engineering acceptance."}


def read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines() if line.strip()] if path else []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--traces", type=Path)
    parser.add_argument("--reviews", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = score_records(load_cases(args.cases), read_jsonl(args.traces), read_jsonl(args.reviews))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
