from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import yaml


def _domain(url: str) -> str:
    return urlparse(url).netloc.lower().removeprefix("www.")


def _is_official(url: str, official_domains: list[str]) -> bool:
    domain = _domain(url)
    for official in official_domains:
        official = official.lower().strip().removeprefix("www.")
        if domain == official or domain.endswith(f".{official}"):
            return True
    return False


def _evaluate_case(case: dict) -> dict:
    expected = case.get("expected") or {}
    official_domains = list(expected.get("official_domains") or [])
    expected_fields = list(expected.get("fields") or [])
    results = list(case.get("results") or [])
    top3 = results[:3]
    official_results = [result for result in results if _is_official(str(result.get("url", "")), official_domains)]
    low_quality_results = [
        result
        for result in results
        if any(token in _domain(str(result.get("url", ""))) for token in ("mirror", "training", "wenku", "doc88", "docin"))
    ]
    found_fields = set()
    for result in official_results:
        extracted = result.get("extracted_fields") or {}
        found_fields.update(field for field in expected_fields if extracted.get(field))
    return {
        "id": case.get("id"),
        "official_hit": bool(official_results),
        "top3_official_hit": any(_is_official(str(result.get("url", "")), official_domains) for result in top3),
        "field_recall": len(found_fields) / len(expected_fields) if expected_fields else 1.0,
        "low_quality_rate": len(low_quality_results) / len(results) if results else 0.0,
        "result_count": len(results),
    }


def evaluate(cases: list[dict]) -> dict:
    case_results = [_evaluate_case(case) for case in cases]
    count = len(case_results) or 1
    return {
        "case_count": len(case_results),
        "official_hit_rate": sum(1 for item in case_results if item["official_hit"]) / count,
        "top3_official_hit_rate": sum(1 for item in case_results if item["top3_official_hit"]) / count,
        "avg_field_recall": sum(float(item["field_recall"]) for item in case_results) / count,
        "avg_low_quality_rate": sum(float(item["low_quality_rate"]) for item in case_results) / count,
        "cases": case_results,
    }


def ndt_locator(result: dict) -> str:
    metadata = result["metadata"]
    # Split parts map to one logical clause; duplicate numbers retain ordinal.
    return "|".join(
        str(value)
        for value in (
            result["scope"],
            metadata["standard_number"],
            metadata["edition"],
            metadata["ordinal"],
        )
    )


def evaluate_ndt(data: dict) -> dict:
    """Fixed v2.1.0 denominators. Unreviewed claims are N/A, never inferred."""
    cases = data["cases"]
    if not cases or len({case["id"] for case in cases}) != len(cases):
        raise ValueError("Provide nonempty cases with unique IDs")
    details = []
    for case in cases:
        expected = set(case["relevant_clauses"])
        pack = case["actual"]
        # k counts returned chunks; collapse clause identity only for recall's
        # set intersection, never before slicing (which would inflate recall).
        ranked = [ndt_locator(result) for result in pack["results"]]
        first = next(
            (index for index, locator in enumerate(ranked[:10], 1) if locator in expected),
            None,
        )
        exact = case.get("exact_standard")
        actual_standard = ranked[0].rsplit("|", 1)[0] if ranked else None
        details.append(
            {
                "id": case["id"],
                "answerable": bool(expected),
                "relevant_count": len(expected),
                "recall_hits": len(expected.intersection(ranked[:5])),
                "recall_at_5": len(expected.intersection(ranked[:5])) / len(expected) if expected else None,
                "mrr_at_10": 1 / first if first else 0,
                "exact_hit": actual_standard == exact if exact is not None else None,
                "no_answer_correct": not ranked and not pack["answer"].get("standard_facts") and pack["answer"]["status"] == "insufficient_evidence" if not expected else None,
                "forbidden_hits": len(set(ranked).intersection(case.get("forbidden_clauses", []))),
                "ranked_clauses": ranked,
            }
        )
    answerable = [case for case in details if case["answerable"]]
    exact = [case for case in details if case["exact_hit"] is not None]
    no_answer = [case for case in details if not case["answerable"]]
    # Reviews are external labels keyed to the actual claims, not retrieval hits.
    actual_claims = {f"{case['id']}:{index}": fact for case in cases for index, fact in enumerate(case["actual"]["answer"].get("standard_facts", []))}
    claims = data.get("standard_claim_reviews", [])
    if len({claim.get("claim_id") for claim in claims}) != len(claims):
        raise ValueError("Duplicate claim review")
    for claim in claims:
        fact = actual_claims.get(claim.get("claim_id"))
        if fact is None or not claim.get("reviewer") or type(claim.get("supported")) is not bool:
            raise ValueError("Claim reviews require an actual claim_id, reviewer and supported label")
        digest = hashlib.sha256(json.dumps(fact, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if claim.get("claim_sha256") != digest:
            raise ValueError("Claim review does not match the actual fact and reference")
    cited = [claim for claim in claims if actual_claims[claim["claim_id"]].get("reference")]
    if any(type(claim.get("citation_supported")) is not bool for claim in cited):
        raise ValueError("Each cited claim needs a citation_supported label")

    def ratio(numerator, denominator):
        return {
            "value": numerator / denominator if denominator else None,
            "numerator": numerator,
            "denominator": denominator,
        }

    metrics = {
        "standard_top1": ratio(sum(case["exact_hit"] for case in exact), len(exact)),
        "recall_at_5": ratio(sum(case["recall_at_5"] for case in answerable), len(answerable)),
        "mrr_at_10": ratio(sum(case["mrr_at_10"] for case in answerable), len(answerable)),
        "citation_accuracy": ratio(
            sum(claim["citation_supported"] for claim in cited),
            sum(bool(fact.get("reference")) for fact in actual_claims.values()),
        ),
        "clause_hallucination_rate": ratio(sum(not claim["supported"] for claim in claims), len(actual_claims)),
        "no_answer_accuracy": ratio(sum(case["no_answer_correct"] for case in no_answer), len(no_answer)),
    }
    if len(claims) != len(actual_claims):
        for metric in ("citation_accuracy", "clause_hallucination_rate"):
            metrics[metric].update(value=None, numerator=None)
    thresholds = {
        "standard_top1": 0.98,
        "recall_at_5": 0.90,
        "mrr_at_10": 0.80,
        "citation_accuracy": 0.95,
        "clause_hallucination_rate": 0.01,
    }
    gates = {name: None if metrics[name]["value"] is None else metrics[name]["value"] <= threshold if name == "clause_hallucination_rate" else metrics[name]["value"] >= threshold for name, threshold in thresholds.items()}
    return {
        "data_version": data["data_version"],
        "cohort": data["cohort"],
        "config": data.get("config"),
        "evaluated_at": datetime.now(UTC).isoformat(),
        "case_count": len(cases),
        "metrics": metrics,
        "thresholds": thresholds,
        "gates": gates,
        "forbidden_hit_count": sum(case["forbidden_hits"] for case in details),
        "cases": details,
        "reviewed_claims": len(claims),
        "actual_standard_claims": len(actual_claims),
        "business_acceptance": "pending_U05_and_complete_expert_claim_reviews",
    }


def run_ndt_synthetic(data: dict) -> dict:
    """Run actual NDT services on disposable, explicitly synthetic sources."""
    import tempfile
    from unittest.mock import patch

    for path in (_repo_root() / "backend", _repo_root() / "backend/packages/harness"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    from app.ndt.kb.retrieval import RetrievalConfig, search_standards
    from app.ndt.kb.schemas import StandardImport, StandardsSearch
    from app.ndt.kb.service import StandardsService
    from deerflow.config.paths import Paths

    if data["cohort"] != "synthetic":
        raise ValueError("Synthetic runner must not be used for real-corpus acceptance")
    with (
        tempfile.TemporaryDirectory(prefix="ndt-golden-") as directory,
        patch("app.ndt.kb.service.get_paths", return_value=Paths(Path(directory))),
    ):
        for index, item in enumerate(data["sources"]):
            service = StandardsService(owner=item["owner"], scope=item["scope"], public_write=item["scope"] == "public")
            request = StandardImport.model_validate(item["source"])
            request.base_generation = service.store.state()["active"]
            built = service.build(request, f"golden-{index}")
            service.activate(
                built["generation"],
                expected_version=service.store.state()["revision"],
                key=f"publish-{index}",
            )
        config = RetrievalConfig.model_validate(data.get("config", {}))
        cases = [
            {
                **case,
                "actual": search_standards(
                    case["owner"],
                    StandardsSearch.model_validate({**case["request"], "limit": 10}),
                    config=config,
                ),
            }
            for case in data["cases"]
        ]
        summary = evaluate_ndt({**data, "cases": cases})
        summary["config"] = config.model_dump()
        summary["actual_cases"] = cases
        return summary


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _live_search_cases(cases: list[dict], *, max_results: int) -> list[dict]:
    """Replace fixture results with real web_search output for smoke evaluation.

    Live search validates source ranking and official-hit behavior. Field
    extraction is intentionally skipped because this script does not fetch and
    extract every returned page.
    """
    repo_root = _repo_root()
    harness_path = repo_root / "backend" / "packages" / "harness"
    if str(harness_path) not in sys.path:
        sys.path.insert(0, str(harness_path))

    from deerflow.community.hybrid_search.tools import web_search_tool

    live_cases = []
    for case in cases:
        response = web_search_tool.invoke({"query": str(case.get("query", "")), "max_results": max_results})
        payload = json.loads(response)
        live_case = dict(case)
        expected = dict(live_case.get("expected") or {})
        expected["fields"] = []
        live_case["expected"] = expected
        live_case["results"] = list(payload.get("results") or [])
        live_case["live_diagnostics"] = payload.get("diagnostics", [])
        live_cases.append(live_case)
    return live_cases


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate NDT retrieval quality with explicit legacy web-search compatibility.")
    parser.add_argument(
        "--cases",
        type=Path,
        default=None,
        help="YAML file containing search quality cases.",
    )
    parser.add_argument("--live", action="store_true", help="Call the configured web_search tool instead of using fixture results.")
    parser.add_argument("--legacy-web", action="store_true", help="Explicitly select the archived generic web-search evaluation.")
    parser.add_argument(
        "--ndt",
        action="store_true",
        help="Evaluate labeled NDT actual results with fixed v2.1.0 metrics.",
    )
    parser.add_argument(
        "--ndt-synthetic",
        action="store_true",
        help="Run NDT services in disposable state using synthetic sources.",
    )
    parser.add_argument("--output", type=Path, help="Also save the JSON report.")
    parser.add_argument("--max-results", type=int, default=5, help="Maximum results per live web_search call.")
    parser.add_argument("--min-official-hit-rate", type=float, default=1.0)
    parser.add_argument("--min-top3-official-hit-rate", type=float, default=1.0)
    parser.add_argument("--min-field-recall", type=float, default=0.8)
    args = parser.parse_args()

    if args.legacy_web and (args.ndt or args.ndt_synthetic):
        parser.error("--legacy-web cannot be combined with NDT evaluation")
    args.ndt = args.ndt or not args.legacy_web
    args.cases = args.cases or Path("backend/tests/evals/search_cases.yaml" if args.legacy_web else "backend/tests/evals/ndt_retrieval_cases.yaml")

    data = yaml.safe_load(args.cases.read_text(encoding="utf-8")) or {}
    if args.ndt or args.ndt_synthetic:
        if args.live:
            parser.error("NDT evaluation does not use web-search --live")
        summary = run_ndt_synthetic(data) if args.ndt_synthetic else evaluate_ndt(data)
        summary["input_sha256"] = hashlib.sha256(args.cases.read_bytes()).hexdigest()
        output = json.dumps(summary, ensure_ascii=False, indent=2)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(output + "\n", encoding="utf-8")
        print(output)
        failed = any(value is False for value in summary["gates"].values()) or summary["forbidden_hit_count"] > 0 or summary["metrics"]["no_answer_accuracy"]["value"] not in (None, 1.0)
        if failed:
            return 1
        if not args.ndt_synthetic and (any(value is None for value in summary["gates"].values()) or summary["case_count"] < 100 or data["cohort"] != "real"):
            return 2  # Incomplete acceptance inputs are not a passing real gate.
        return 0
    cases = list(data.get("cases") or [])
    if args.live:
        cases = _live_search_cases(cases, max_results=args.max_results)
    summary = evaluate(cases)
    if args.live:
        summary["live"] = True
        summary["field_recall_note"] = "Skipped in --live mode; live smoke test evaluates source ranking only."
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["official_hit_rate"] < args.min_official_hit_rate:
        return 1
    if summary["top3_official_hit_rate"] < args.min_top3_official_hit_rate:
        return 1
    if not args.live and summary["avg_field_recall"] < args.min_field_recall:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
