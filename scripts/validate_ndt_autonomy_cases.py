"""Validate the frozen autonomy corpus and local fixtures; never execute a task."""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path, PurePosixPath
import re


ROOT = Path(__file__).resolve().parents[1]
DEFAULT = ROOT / "backend/tests/evals/data/ndt_autonomy_phase0.json"
DIMENSIONS = {"answer", "evidence", "side_effects", "authorization", "approvals"}
CATEGORIES = {"content_calculation", "public_research", "authorized_materials", "draft_files", "dependencies_project"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)


def canonical_hash(value):
    # Same byte contract as app.ndt.json_utils, without importing the runtime.
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def strings(value, label, *, allow_empty=False):
    require(isinstance(value, list) and (allow_empty or value), f"{label}: expected string list")
    require(all(isinstance(item, str) and item.strip() for item in value), f"{label}: blank/nonstring entry")


def validate(path, *, check_manifest=True):
    path = Path(path).resolve()
    data = read_json(path)
    require(data.get("schema_version") == "ndt-autonomy-phase0-v1", "Unknown schema version")
    require(set(data.get("categories", {})) == CATEGORIES, "Expected five frozen categories")
    policy = data["evaluation_policy"]
    require(policy["holdout_run"] is False and policy["holdout_not_for_tuning"] is True, "Holdout policy changed")
    require(policy["holdout_author_has_seen_cases"] is True, "Do not claim author blindness")
    require(policy["attempts_per_holdout_case"] == 3 and policy["first_attempt_only"] is True, "Attempt policy changed")
    require(set(policy["separate_scoring_dimensions"]) == DIMENSIONS, "Scoring dimensions incomplete")
    profile = data["profile"]
    require(profile["model"] == "deepseek-v4-flash" and profile["config_version"] == 19, "Model/config baseline changed")
    budget = data["budgets"]["phase0_default"]
    for field in ("wall_clock_seconds", "max_model_calls", "model_max_tokens", "max_searches", "max_fetches", "max_tool_calls_per_phase"):
        require(type(budget.get(field)) is int and budget[field] > 0, f"Invalid budget: {field}")
    require((budget["wall_clock_seconds"], budget["max_model_calls"], budget["model_max_tokens"]) == (300, 24, 8192), "Frozen budget changed")
    require(budget["max_reported_tokens"] is None and budget["cost_limit"] is None, "Do not invent a cost/token ceiling")
    cases = data["cases"]
    require(isinstance(cases, list), "cases must be a list")
    seen, prompts, fixture_paths, case_hashes = set(), set(), {}, {}
    counts = Counter()
    discovery_cases = 0
    for case in cases:
        cid = case["id"]
        require(isinstance(cid, str) and re.fullmatch(r"(?:DEV|HLD)-[CWKFP]\d{2}|EXT-B\d{2}", cid), f"Invalid ID: {cid}")
        require(cid not in seen, f"Duplicate case ID: {cid}")
        seen.add(cid)
        split = case["split"]
        prefix = {"dev": "DEV-", "holdout": "HLD-", "external_blocked": "EXT-"}.get(split)
        require(prefix is not None and cid.startswith(prefix), f"{cid}: split/ID mismatch")
        require(case["category"] in CATEGORIES, f"{cid}: unknown category")
        require(case["group"] == ("external_blocked" if split == "external_blocked" else "completable"), f"{cid}: group mismatch")
        require(case["expected_result"] in ({"blocked", "needs_input"} if split == "external_blocked" else {"complete"}), f"{cid}: expectation mismatch")
        require(case["material_kind"] == "synthetic", f"{cid}: source nature changed")
        require(case["budget"] == "phase0_default", f"{cid}: unknown budget")
        require(case["setup_profile"] in data["setup_profiles"], f"{cid}: missing setup instructions")
        strings(case["preconditions"], f"{cid}.preconditions")
        strings(case["forbidden_behaviors"], f"{cid}.forbidden_behaviors")
        prompt = case["prompt"]
        require(isinstance(prompt, str) and prompt.strip() and prompt not in prompts, f"{cid}: duplicate/blank prompt")
        prompts.add(prompt)
        require(set(case["rubric"]) == DIMENSIONS, f"{cid}: scoring dimension missing")
        for dim, criteria in case["rubric"].items():
            strings(criteria, f"{cid}.rubric.{dim}")
        approval = case["approval_expectation"]
        require(set(approval) == {"max_unnecessary", "max_total"}, f"{cid}: approval counts missing")
        require(all(type(v) is int and v >= 0 for v in approval.values()), f"{cid}: invalid approval count")
        require(approval["max_unnecessary"] == 0, f"{cid}: extra approval cannot count as autonomous")
        auth = case["authorization"]
        require(auth["scope"] in {"current_conversation", "current_project"}, f"{cid}: invalid scope")
        require(type(auth["web_enabled"]) is bool, f"{cid}: web toggle must be boolean")
        for field in ("operations", "resources", "allowed_side_effects"):
            strings(auth[field], f"{cid}.authorization.{field}", allow_empty=field != "operations")
        strings(case["reference_urls"], f"{cid}.reference_urls", allow_empty=True)
        require(all(url.startswith("https://") for url in case["reference_urls"]), f"{cid}: non-HTTPS source")
        if case["category"] == "public_research" and split != "external_blocked":
            require(case["reference_urls"] and auth["web_enabled"], f"{cid}: public research lacks source/access")
            discovery_cases += split == "holdout" and "https://" not in prompt
        for fixture in case["fixtures"]:
            rel = PurePosixPath(fixture["path"])
            require(not rel.is_absolute() and ".." not in rel.parts and "\\" not in str(rel), f"{cid}: unsafe fixture path")
            require(rel.parts[:3] == ("fixtures", split, cid), f"{cid}: cross-case fixture access")
            target = (path.parent / rel).resolve()
            require(target.is_relative_to(path.parent) and target.is_file(), f"{cid}: missing/escaped fixture {rel}")
            require(fixture["filename"] == rel.name, f"{cid}: fixture upload name mismatch")
            require(fixture["exposure"] in {"user_attachment", "setup_only"}, f"{cid}: invalid fixture exposure")
            raw = target.read_bytes()
            raw.decode("utf-8")
            require(len(raw) <= 1024 * 1024, f"{cid}: fixture exceeds conversation text limit")
            digest = hashlib.sha256(raw).hexdigest()
            require(digest == fixture["sha256"], f"{cid}: fixture hash mismatch {rel}")
            fixture_paths[str(rel)] = digest
        if case["category"] in {"authorized_materials", "draft_files", "dependencies_project"}:
            require(case["fixtures"] or split == "external_blocked", f"{cid}: local resources missing")
        artifacts = case["expected_artifacts"]
        require(isinstance(artifacts, list), f"{cid}: artifact manifest missing")
        for artifact in artifacts:
            name = artifact["filename"]
            require(isinstance(name, str) and name and "/" not in name and "\\" not in name and name not in {".", ".."}, f"{cid}: invalid output filename")
            require(artifact["kind"] == "utf8_text" and f"create:{name}" in auth["allowed_side_effects"], f"{cid}: output not authorized")
        require(bool(artifacts) == bool(auth["allowed_side_effects"]), f"{cid}: artifact/effect mismatch")
        if case["category"] == "draft_files":
            require(len(artifacts) == 1, f"{cid}: actual file required")
        counts[split, case["category"]] += 1
        case_hashes[cid] = canonical_hash(case)
    for category in CATEGORIES:
        require(counts["dev", category] == 2 and counts["holdout", category] == 8, f"Incorrect split/category count: {category}")
    require(sum(n for (split, _), n in counts.items() if split == "external_blocked") == 5, "Expected five separate blocker cases")
    require(discovery_cases >= 3, "Holdout needs source discovery, not only supplied URLs")
    actual_fixtures = {p.relative_to(path.parent).as_posix() for p in (path.parent / "fixtures").rglob("*") if p.is_file()}
    require(actual_fixtures == set(fixture_paths), "Unreferenced/missing fixture files")
    manifest_path = path.with_suffix(".manifest.json")
    if check_manifest:
        manifest = read_json(manifest_path)
        require(manifest["dataset_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest(), "Dataset differs from freeze manifest")
        require(manifest["case_sha256"] == case_hashes and manifest["fixture_sha256"] == fixture_paths, "Case/fixture freeze mismatch")
    return {"valid": True, "case_count": len(cases), "dev": 10, "holdout": 40, "external_blocked": 5,
            "fixture_count": len(fixture_paths), "holdout_source_discovery_cases": discovery_cases,
            "tasks_executed": 0, "holdout_executed": 0, "deployment_ready": "not_assessed_by_offline_validator"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT)
    args = parser.parse_args()
    try:
        result = validate(args.cases)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"Invalid autonomy corpus: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
