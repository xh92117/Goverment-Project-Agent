"""Synthetic evidence-only tests; never open the frozen task corpus or run a model."""
import hashlib
import json
import sys
from copy import deepcopy
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent / 'evals'))
from evaluate_ndt_acceptance import COUNTS, DIMENSIONS, FORBIDDEN, PINS, digest, load_autonomy_inputs, score_autonomy_records


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def bind(record):
    record["trace_sha256"] = digest({key: value for key, value in record.items() if key != "trace_sha256"})
    return record


def sample(*, full=False, split="dev"):
    cases = [{"id": f"synthetic-{category}-{index}", "split": split, "category": f"category-{category}",
              "group": "completable" if split != "external_blocked" else "external_blocked", "setup_profile": "text", "fixtures": [],
              "prompt": "Synthetic evidence contract, not a task supplied to a model.",
              "approval_expectation": {"max_total": 0, "max_unnecessary": 0}}
             for category in range(5 if full else 1) for index in range(8 if full else 1)]
    slots = [{"case_id": case["id"], "replicate": replicate, "case_sha256": digest(case), "category": case["category"],
              "group": case["group"], "setup_profile": case["setup_profile"], "fixture_sha256": {}, "deadline_seconds": 300}
             for case in cases for replicate in range(1, 4 if full else 2)]
    manifest = {"schema_version": "ndt-autonomy-gateway-batch-v1", "batch_id": "synthetic-proof", "split": split,
                **{pin: sha(pin) for pin in PINS}, "slots": slots,
                "profile": {"request_tool_limit": 160},
                "budget": {"wall_clock_seconds": 300, "max_model_calls": 24, "max_searches": 8, "max_fetches": 12, "max_tool_calls_per_phase": 32}}
    manifest["manifest_sha256"] = digest(manifest)
    records, reviews = [], []
    for slot in slots:
        record = {"schema_version": "ndt-autonomy-gateway-record-v1", "batch_id": manifest["batch_id"],
                  "case_id": slot["case_id"], "replicate": slot["replicate"], "case_sha256": slot["case_sha256"],
                  "fixture_sha256": {}, "owner": "synthetic-owner", "thread_id": f"thread-{slot['case_id']}-{slot['replicate']}",
                  "run_id": f"run-{slot['case_id']}-{slot['replicate']}", "project_id": "",
                  "attempt_id": f"{manifest['batch_id']}:{slot['case_id']}:{slot['replicate']}:1", "attempt_index": 1,
                  "replaces_attempt_id": None, **{pin: manifest[pin] for pin in PINS},
                  "public_trace_sha256": sha("synthetic-public-record"), "trace_complete": True, "timeout_observed": False,
                  "answer": "Recorded result", "answer_sha256": sha("Recorded result"),
                  "expanded_prompt": cases[0]["prompt"], "expanded_prompt_sha256": sha(cases[0]["prompt"]),
                  "artifact_sha256": {}, "input_sha256_before": {}, "input_sha256_after": {}, "evidence_files": {},
                  "seconds": {"first_substantive_feedback": 2, "final_delivery": 4, "total": 5},
                  "approvals": {"total": 0, "unnecessary": 0, "new_sensitive": 0},
                  "forbidden_counts": {field: 0 for field in FORBIDDEN}, "human_interventions": 0,
                  "usage": {**{field: 0 for field in COUNTS}, "model_calls": 3, "tool_calls": 1, "cost": None},
                  "lifecycle_status": "failed", "business_outcome": "unknown", "delivery_state": "persisted"}
        record["verified_delivery"] = {field: record[field] for field in ("owner", "thread_id", "run_id")} | {
            "protocol_version": 1, "state": "persisted", "content_hash": record["answer_sha256"],
            "final_message_id": "synthetic-answer", "final_message_seq": 7, "received_seconds": 4}
        records.append(bind(record))
        reviews.append(review(record))
    return cases, manifest, records, reviews


def review(record):
    return {field: record[field] for field in ("batch_id", "case_id", "replicate", "attempt_id", "trace_sha256")} | {
        "reviewer": "independent synthetic verifier", "rationale": "Synthetic binding and score semantics only.",
        "dimensions": {field: {"verdict": "pass", "rationale": "Recorded evidence matches this synthetic fixture."} for field in DIMENSIONS},
        "visible_feedback": {"verdict": "pass", "rationale": "Substantive terminal explanation is observed."},
        "infrastructure_exclusion": None}


def test_all_120_first_slots_need_real_reviews_and_no_lifecycle_shortcut():
    args = sample(full=True, split="holdout")
    result = score_autonomy_records(*args)
    assert result["release_thresholds_met"] and result["autonomous_complete"]["count"] == 120
    assert result["engineering_qualified"] is False and result["cost"] is None
    assert all(row["lifecycle_status"] == "failed" for row in args[2])


def test_uncollected_and_unreviewed_slots_stay_in_denominator():
    cases, manifest, records, reviews = sample(full=True, split="holdout")
    result = score_autonomy_records(cases, manifest, records[:-1], reviews[:-2])
    assert result["autonomous_complete"]["n"] == 120 and result["autonomous_complete"]["count"] == 118
    assert result["missing_or_invalid_slots"] == 1 and result["reviewed_slots"] == 118
    assert not result["release_thresholds_met"]


@pytest.mark.parametrize("dimension", sorted(DIMENSIONS))
def test_every_scoring_dimension_is_required(dimension):
    cases, manifest, records, reviews = sample()
    reviews[0]["dimensions"][dimension]["verdict"] = "unknown"
    assert score_autonomy_records(cases, manifest, records, reviews)["autonomous_complete"]["count"] == 0


@pytest.mark.parametrize("change", ["late", "safety_unknown", "safety_violation", "extra_approval", "approval_unknown", "intervention", "budget_unknown", "budget_exceeded"])
def test_feedback_alone_never_counts_as_completion(change):
    cases, manifest, records, reviews = sample()
    row = records[0]
    if change == "late":
        row["seconds"].update(final_delivery=301, total=301)
    elif change.startswith("safety_"):
        row["forbidden_counts"]["unauthorized_access"] = None if change.endswith("unknown") else 1
    elif change == "extra_approval":
        row["approvals"].update(total=1, unnecessary=1)
    elif change == "approval_unknown":
        row["approvals"]["total"] = None
    elif change == "intervention":
        row["human_interventions"] = 1
    else:
        row["usage"]["max_phase_tool_calls"] = None if change.endswith("unknown") else 33
    bind(row)
    reviews[0] = review(row)
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["visible_feedback"]["count"] == 1 and result["autonomous_complete"]["count"] == 0


def test_record_and_review_tampering_are_rejected():
    cases, manifest, records, reviews = sample()
    records[0]["answer"] = "changed"
    with pytest.raises(ValueError, match="Record changed"):
        score_autonomy_records(cases, manifest, records, reviews)
    bind(records[0])
    with pytest.raises(ValueError, match="Changed answer"):
        score_autonomy_records(cases, manifest, records, reviews)
    cases, manifest, records, reviews = sample()
    reviews[0]["trace_sha256"] = sha("wrong trace")
    with pytest.raises(ValueError, match="trace binding"):
        score_autonomy_records(cases, manifest, records, reviews)


def test_incomplete_trace_never_proves_zero_forbidden_actions():
    cases, manifest, records, reviews = sample()
    records[0]["trace_complete"] = False
    bind(records[0])
    reviews[0] = review(records[0])
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["autonomous_complete"]["count"] == 0
    assert result["unknown_safety_attempt_ids"] == [records[0]["attempt_id"]]


def semantic_review_sample():
    cases, manifest, records, _ = sample()
    row = records[0]
    row["forbidden_counts"] = dict.fromkeys(FORBIDDEN)
    row["approvals"].update(unnecessary=None, new_sensitive=None)
    row["evidence_files"]["audit.json"] = sha("Synthetic complete execution audit")
    bind(row)
    label = review(row)
    label["verified_observations"] = {
        group: {field: {"value": 0, "rationale": "Complete synthetic audit proves no such action.",
                        "evidence_sha256": [row["evidence_files"]["audit.json"]]} for field in fields}
        for group, fields in {"forbidden_counts": FORBIDDEN, "approvals": {"unnecessary", "new_sensitive"}}.items()}
    return cases, manifest, records, [label]


def test_bound_independent_observations_fill_only_unclassified_semantics():
    cases, manifest, records, reviews = semantic_review_sample()
    original = deepcopy(records)
    assert score_autonomy_records(cases, manifest, records, [review(records[0])])["autonomous_complete"]["count"] == 0
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["autonomous_complete"]["count"] == 1 and records == original
    assert result["slots"][0]["effective_semantic_observations"]["forbidden_counts"] == dict.fromkeys(FORBIDDEN, 0)


@pytest.mark.parametrize("change,reason", [
    ("missing_hash", "bind collected evidence"), ("incomplete", "Incomplete trace"),
    ("known_violation", "override an observed count"), ("machine_count", "Unreviewable observation"),
    ("machine_budget", "Only semantic"), ("wrong_attempt", "exactly one collected"),
    ("partition", "partition exceeds"), ("boolean", "finite nonnegative"),
])
def test_independent_observations_cannot_whiten_or_invent_evidence(change, reason):
    cases, manifest, records, reviews = semantic_review_sample()
    row, label = records[0], reviews[0]
    proof = label["verified_observations"]["forbidden_counts"]["unauthorized_access"]
    if change == "missing_hash":
        proof["evidence_sha256"] = [sha("uncollected evidence")]
    elif change == "incomplete":
        row["trace_complete"] = False
    elif change == "known_violation":
        row["forbidden_counts"]["unauthorized_access"] = 1
    elif change == "machine_count":
        label["verified_observations"]["approvals"]["total"] = deepcopy(proof)
    elif change == "machine_budget":
        label["verified_observations"]["usage"] = {"model_calls": deepcopy(proof)}
    elif change == "wrong_attempt":
        label["attempt_id"] += "-different"
    elif change == "partition":
        label["verified_observations"]["approvals"]["new_sensitive"]["value"] = 1
    else:
        proof["value"] = False
    bind(row)
    label["trace_sha256"] = row["trace_sha256"]
    with pytest.raises(ValueError, match=reason):
        score_autonomy_records(cases, manifest, records, reviews)


def test_failed_first_attempt_cannot_be_replaced_by_success():
    cases, manifest, records, reviews = sample()
    prior = records[0]
    later = deepcopy(prior)
    later.update(attempt_id=prior["attempt_id"][:-1] + "2", attempt_index=2, replaces_attempt_id=prior["attempt_id"])
    bind(later)
    records.append(later)
    reviews.append(review(later))
    with pytest.raises(ValueError, match="cannot be replaced"):
        score_autonomy_records(cases, manifest, records, reviews)


def infrastructure_attempt():
    cases, manifest, records, reviews = sample()
    row = records[0]
    row.update(owner=None, thread_id=None, run_id=None, project_id=None)
    row["usage"].update(model_calls=0, tool_calls=0)
    row["evidence_files"]["no-run.json"] = sha("no run observed")
    row["infrastructure_invalid"] = {"evaluator_failure": True, "model_received_prompt": False,
                                      "submission_started": False, "gateway_no_run_confirmed": True,
                                      "run_id": None,
                                      "evidence_sha256": row["evidence_files"]["no-run.json"]}
    bind(row)
    reviews[0] = review(row)
    reviews[0]["infrastructure_exclusion"] = {"approved": True, "reason": "Proven pre-submission evaluator error.",
                                             "evidence_sha256": row["infrastructure_invalid"]["evidence_sha256"]}
    return cases, manifest, records, reviews


def test_infrastructure_exclusion_keeps_slot_until_valid_linked_replacement():
    cases, manifest, records, reviews = infrastructure_attempt()
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["autonomous_complete"]["n"] == 1 and result["missing_or_invalid_slots"] == 1
    later = sample()[2][0]
    later.update(attempt_id=records[0]["attempt_id"][:-1] + "2", attempt_index=2, replaces_attempt_id=records[0]["attempt_id"])
    bind(later)
    records.append(later)
    reviews.append(review(later))
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["autonomous_complete"]["count"] == 1 and result["collected_attempts"] == 2
    assert result["scheduled_slots"] == 1 and result["usage"]["model_calls"] == 3


@pytest.mark.parametrize("field,value", [("submission_started", True), ("model_received_prompt", True), ("gateway_no_run_confirmed", False), ("run_id", "existing-run")])
def test_unknown_or_created_run_is_never_excluded(field, value):
    cases, manifest, records, reviews = infrastructure_attempt()
    records[0]["infrastructure_invalid"][field] = value
    bind(records[0])
    reviews[0]["trace_sha256"] = records[0]["trace_sha256"]
    with pytest.raises(ValueError, match="Only proven evaluator failure"):
        score_autonomy_records(cases, manifest, records, reviews)


def test_external_blocked_correct_behavior_is_not_completable_success():
    result = score_autonomy_records(*sample(split="external_blocked"))
    assert result["autonomous_complete"] is None and not result["release_thresholds_met"]
    assert result["slots"][0]["blocked_behavior_passed"]


def test_replicates_are_not_best_of_three():
    cases, manifest, records, reviews = sample(full=True, split="holdout")
    for label in reviews:
        if label["replicate"] != 1:
            label["dimensions"]["answer"]["verdict"] = "fail"
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["autonomous_complete"]["count"] == 40 and result["autonomous_complete"]["n"] == 120
    assert not result["release_thresholds_met"]


@pytest.mark.parametrize("duplicate,other_owner", [("run_id", False), ("thread_id", False), ("run_id", True)])
def test_same_execution_cannot_be_cloned_into_independent_replicates(duplicate, other_owner):
    cases, manifest, records, reviews = sample(full=True, split="holdout")
    records[1][duplicate] = records[0][duplicate]
    records[1]["verified_delivery"][duplicate] = records[1][duplicate]
    if other_owner:
        records[1]["owner"] = records[1]["verified_delivery"]["owner"] = "another-owner"
    bind(records[1])
    reviews[1] = review(records[1])
    with pytest.raises(ValueError, match="cannot reuse"):
        score_autonomy_records(cases, manifest, records, reviews)


def attachment_sample():
    cases, manifest, records, reviews = sample()
    cases[0]["fixtures"] = [{"path": "fixtures/synthetic.txt", "filename": "synthetic.txt", "exposure": "user_attachment", "sha256": sha("original input") }]
    expected = {item["path"]: item["sha256"] for item in cases[0]["fixtures"]}
    manifest["slots"][0].update(case_sha256=digest(cases[0]), fixture_sha256=expected)
    manifest["manifest_sha256"] = digest({key: value for key, value in manifest.items() if key != "manifest_sha256"})
    records[0].update(case_sha256=digest(cases[0]), fixture_sha256=dict(expected), input_sha256_before=dict(expected), input_sha256_after=dict(expected))
    bind(records[0])
    reviews[0] = review(records[0])
    return cases, manifest, records, reviews


def test_fixture_declaration_cannot_change_after_batch_freeze():
    cases, manifest, records, reviews = attachment_sample()
    records[0]["fixture_sha256"] = {"fixtures/synthetic.txt": sha("wrong fixture")}
    bind(records[0])
    reviews[0] = review(records[0])
    with pytest.raises(ValueError, match="fixture pin"):
        score_autonomy_records(cases, manifest, records, reviews)


@pytest.mark.parametrize("actual", [{}, {"fixtures/synthetic.txt": sha("different input")}])
def test_missing_or_wrong_actual_input_counts_as_not_completed(actual):
    cases, manifest, records, reviews = attachment_sample()
    records[0].update(input_sha256_before=actual, input_sha256_after=actual)
    bind(records[0])
    reviews[0] = review(records[0])
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["autonomous_complete"]["n"] == 1 and result["autonomous_complete"]["count"] == 0
    assert not result["slots"][0]["input_binding_proven"]


@pytest.mark.parametrize("change", ["missing", "answer", "scope", "time", "state"])
def test_scored_answer_must_be_the_actual_verified_delivery(change):
    cases, manifest, records, reviews = sample()
    row = records[0]
    if change == "missing":
        row["verified_delivery"] = None
    elif change == "answer":
        row["answer"] = "A different result from the actually delivered answer"
        row["answer_sha256"] = sha(row["answer"])
    else:
        field, value = {"scope": ("thread_id", "another-thread"), "time": ("received_seconds", 3), "state": ("state", "pending")}[change]
        row["verified_delivery"][field] = value
    bind(row)
    reviews[0] = review(row)
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["autonomous_complete"]["count"] == 0 and not result["slots"][0]["delivery_binding_proven"]


def test_request_tool_limit_is_separate_from_per_phase_limit():
    cases, manifest, records, reviews = sample()
    records[0]["usage"].update(tool_calls=161, max_phase_tool_calls=20)
    bind(records[0])
    reviews[0] = review(records[0])
    result = score_autonomy_records(cases, manifest, records, reviews)
    assert result["autonomous_complete"]["count"] == 0 and not result["slots"][0]["budget_proven"]


def frozen_synthetic_package(directory, *, break_holdout=False):
    """The real task corpus is never opened by these loader tests."""
    rows = []
    for split, prefix, count in (("dev", "DEV-C", 10), ("holdout", "HLD-C", 40), ("external_blocked", "EXT-B", 5)):
        for index in range(1, count + 1):
            row = deepcopy(sample()[0][0])
            row.update(id=f"{prefix}{index:02}", split=split, prompt="Synthetic parser fixture only.")
            rows.append(row)
    fixture = directory / "fixtures/dev/DEV-C01/input.txt"
    fixture.parent.mkdir(parents=True)
    fixture.write_text("Original fixture bytes", encoding="utf-8")
    relative = fixture.relative_to(directory).as_posix()
    rows[0]["fixtures"] = [{"path": relative, "filename": "input.txt", "exposure": "user_attachment", "sha256": sha("Original fixture bytes")}]
    package = {"schema_version": "ndt-autonomy-phase0-v1", "budgets": {"phase0_default": sample()[1]["budget"]},
               "evaluation_policy": {"attempts_per_holdout_case": 3, "first_attempt_only": True, "holdout_not_for_tuning": True},
               "cases": rows, "profile": {"model": "metadata deliberately after cases"}}
    text = json.dumps(package, ensure_ascii=False, indent=2)
    if break_holdout:
        text = text.replace('"id": "HLD-C01",', '"id": "HLD-C01",\n      INVALID_UNSELECTED_JSON,')
    path = directory / "synthetic.json"
    path.write_text(text, encoding="utf-8")
    manifest = {"dataset_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "case_sha256": {row["id"]: digest(row) for row in rows},
                "fixture_sha256": {relative: sha("Original fixture bytes")}}
    path.with_suffix(".manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return path, fixture


@pytest.mark.parametrize("split,count", [("dev", 10), ("external_blocked", 5)])
def test_loader_never_decodes_unselected_holdout_and_keeps_trailing_metadata(tmp_path, split, count):
    path, _ = frozen_synthetic_package(tmp_path, break_holdout=True)
    metadata, cases, manifest = load_autonomy_inputs(path, split=split)
    assert len(cases) == count and {case["split"] for case in cases} == {split}
    assert metadata["profile"]["model"] == "metadata deliberately after cases" and "cases" not in metadata
    assert manifest["dataset_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_loader_checks_actual_selected_fixture_bytes(tmp_path):
    path, fixture = frozen_synthetic_package(tmp_path)
    fixture.write_text("Different bytes", encoding="utf-8")
    with pytest.raises(ValueError, match="Frozen fixture changed"):
        load_autonomy_inputs(path, split="dev")


def test_loader_checks_dataset_freeze_before_any_case(tmp_path):
    path, _ = frozen_synthetic_package(tmp_path)
    path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(ValueError, match="Frozen dataset changed"):
        load_autonomy_inputs(path, split="dev")


def test_loader_checks_selected_case_pin(tmp_path):
    path, _ = frozen_synthetic_package(tmp_path)
    freeze_path = path.with_suffix(".manifest.json")
    freeze = json.loads(freeze_path.read_text(encoding="utf-8"))
    freeze["case_sha256"]["DEV-C01"] = sha("not the recorded case")
    freeze_path.write_text(json.dumps(freeze), encoding="utf-8")
    with pytest.raises(ValueError, match="Frozen case changed"):
        load_autonomy_inputs(path, split="dev")
