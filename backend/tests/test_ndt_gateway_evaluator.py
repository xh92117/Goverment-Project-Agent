"""Evaluator integrity and real isolated setup, without paid model requests."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys

import ndt_gateway_probe as probe
import pytest


@pytest.fixture
def package(tmp_path):
    metadata = {"profile": {"model": "synthetic-model", "config_version": 1, "temperature": .2,
        "model_max_tokens": 8192, "model_max_retries": 2}, "budgets": {"phase0_default": {
        "wall_clock_seconds": 300, "max_model_calls": 24, "model_max_tokens": 8192,
        "max_searches": 8, "max_fetches": 12, "max_tool_calls_per_phase": 32,
        "max_reported_tokens": None, "cost_limit": None}}}
    profile = probe.frozen_profile(metadata, model={"name": "synthetic-model", "config_version": 1,
        "temperature": .2, "max_tokens": 8192, "max_retries": 2},
        configuration_sha256=probe.digest("config"), provider_sha256=probe.digest("provider"))
    profile = probe.validate_effective_budget(profile, {**profile["budget"], "max_tool_calls_per_request": 160})
    case = {"id": "SYNTH_A", "prompt": "整理授权材料。", "category": "authorized_materials", "group": "completable",
        "setup_profile": "attachments", "fixtures": [{"filename": "input.txt", "path": "synthetic/input.txt",
        "sha256": probe.sha(b"input"), "exposure": "user_attachment"}], "authorization": {"web_enabled": False},
        "rubric": {"answer": "NEVER_SEND_GOLD"}, "reference_urls": ["https://gold.invalid/"]}
    header = {"case_id": case["id"], "case_sha256": probe.digest(case), "category": case["category"],
        "group": case["group"], "setup_profile": case["setup_profile"],
        "fixture_sha256": {f["path"]: f["sha256"] for f in case["fixtures"]}}
    pins = {key: probe.digest(key) for key in ("source_sha256", "runner_sha256", "dataset_sha256")}
    manifest = probe.make_manifest("SYNTH", "dev", [header], profile, **pins)
    batch = tmp_path / "batch"
    probe.create_batch(batch, manifest)
    target, started = probe.begin_attempt(batch, case["id"], 1)
    return case, profile, manifest, batch, target, started, pins


def delivered(answer="完整正文\n" * 4000):
    reply = {"run_id": "run", "ndt_delivery": {"protocol_version": 1, "revision": 1, "state": "persisted",
        "final_message_id": "final", "final_message_seq": 17, "content_hash": probe.sha(answer.encode())},
        "message": {"user_id": "owner", "thread_id": "thread", "run_id": "run", "seq": 17,
            "content": {"id": "final", "content": answer}}}
    clock = probe.FeedbackClock()
    clock.observe_delivery(reply, owner="owner", thread_id="thread", run_id="run", seconds=2)
    return reply, clock


def saved_record(package, *, verified=True):
    case, _, _, _, target, started, _ = package
    reply, clock = delivered() if verified else ({}, probe.FeedbackClock())
    answer = reply.get("message", {}).get("content", {}).get("content", "")
    observations = probe.run_observations({"scope": {"owner": "owner", "thread_id": "thread", "run_id": "run", "project_id": ""},
        "budget": {}, "approvals": [], "all_event_rows_read": True},
        {"status": "success", "ndt_business_outcome": "blocked", "ndt_delivery": reply.get("ndt_delivery")}, clock, 3, timeout_observed=False)
    files = {"answer.txt": answer.encode(), "expanded-prompt.txt": case["prompt"].encode(),
        "public-trace.json": json.dumps(clock.events, ensure_ascii=False).encode(),
        "delivery.json": json.dumps(reply, ensure_ascii=False).encode(), "artifacts/out.txt": b"actual file"}
    evidence = {name: probe.export_file(target, name, data) for name, data in files.items()}
    kwargs = dict(expanded_prompt=case["prompt"], answer=answer, clock=clock, observations=observations,
        evidence_files=evidence, artifact_sha256={"artifacts/out.txt": probe.sha(b"actual file")},
        input_sha256_before=started["slot"]["fixture_sha256"], input_sha256_after=started["slot"]["fixture_sha256"])
    return probe.seal_record(started, **kwargs), kwargs


def test_slots_are_frozen_and_attempts_never_overwrite(package):
    _, profile, manifest, batch, _, _, pins = package
    assert manifest["planned_attempts"] == 1
    with pytest.raises(FileExistsError):
        probe.begin_attempt(batch, "SYNTH_A", 1)
    header = {key: value for key, value in manifest["slots"][0].items() if key not in {"replicate", "deadline_seconds"}}
    with pytest.raises(ValueError, match="three independent"):
        probe.make_manifest("TEST", "holdout", [header], profile, replicates=1, **pins)
    assert len(probe.make_manifest("TEST", "holdout", [header], profile, replicates=3, **pins)["slots"]) == 3
    with pytest.raises(ValueError, match="Resolved budget"):
        probe.validate_effective_budget(profile, {**profile["budget"], "max_tool_calls_per_request": 161})


def test_only_uploaded_user_material_enters_model_payload(package):
    case = package[0]
    upload = {"filename": "input.txt", "owner": "owner", "thread_id": "thread", "download_verified_sha256": probe.sha(b"input"),
        "size": 5, "virtual_path": "/mnt/user-data/uploads/input.txt", "artifact_url": "/api/threads/thread/artifacts/input.txt"}
    payload = probe.model_payload(case, [upload], owner="owner", thread_id="thread")
    assert "NEVER_SEND_GOLD" not in json.dumps(payload) and "gold.invalid" not in json.dumps(payload)
    for bad in ({**upload, "owner": "other"}, {**upload, "download_verified_sha256": probe.sha(b"changed")}):
        with pytest.raises(ValueError, match="unverified"):
            probe.model_payload(case, [bad], owner="owner", thread_id="thread")


def test_feedback_requires_verified_delivery_and_excludes_hidden_reasoning():
    clock = probe.FeedbackClock()
    clock.observe_trace({"type": "execution_trace", "entries": [{"id": "a", "actor_id": "lead", "kind": "answer",
        "text": "开场进度", "reasoning_content": "HIDDEN"}]}, .5)
    assert clock.first_substantive_feedback is None and clock.candidate_feedback_seconds == [.5]
    assert "HIDDEN" not in json.dumps(clock.events)
    reply, _ = delivered("最终内容")
    clock.observe_delivery(reply, owner="owner", thread_id="thread", run_id="run", seconds=1)
    clock.observe_delivery(reply, owner="owner", thread_id="thread", run_id="run", seconds=2)
    assert clock.final_delivery == clock.first_substantive_feedback == 1
    with pytest.raises(ValueError):
        clock.observe_delivery(reply, owner="foreign", thread_id="thread", run_id="run", seconds=3)


@pytest.mark.parametrize("bad", [{"protocol_version": True}, {"final_message_seq": None}, {"final_message_id": None}])
def test_receipt_needs_real_message_identity_not_two_matching_missing_values(bad):
    reply, _ = delivered()
    reply["ndt_delivery"].update(bad)
    if "final_message_seq" in bad:
        reply["message"]["seq"] = None
    if "final_message_id" in bad:
        reply["message"]["content"]["id"] = None
    assert not probe.check_delivery(reply, "owner", "thread", "run")


def test_verified_answer_scope_and_full_export_are_one_binding(package):
    record, kwargs = saved_record(package)
    assert len(record["answer"]) > 10000 and probe.verify_exports(package[4], record)
    assert record["business_outcome"] == "blocked" and record["usage"]["cost"] is None
    for delta in ({"answer": "SUBSTITUTED"}, {"observations": {**kwargs["observations"], "owner": "foreign"}},
                  {"input_sha256_after": {"unfrozen.txt": probe.sha(b"x")}}):
        with pytest.raises(ValueError):
            probe.seal_record(package[5], **{**kwargs, **delta})
    (package[4] / "artifacts/out.txt").write_bytes(b"tampered")
    with pytest.raises(ValueError, match="Export changed"):
        probe.verify_exports(package[4], record)


def test_self_hashed_replacement_answer_cannot_escape_observed_proof(package):
    record, _ = saved_record(package)
    forged = copy.deepcopy(record)
    forged["answer"] = "Different answer"
    forged["answer_sha256"] = probe.sha(forged["answer"].encode())
    forged["trace_sha256"] = probe.digest({key: value for key, value in forged.items() if key != "trace_sha256"})
    assert not probe.verify_record(forged)


def test_public_projection_preserves_visible_json_answer_bytes():
    answer = '{"reasoning":"public explanation","n":1}'
    projected = probe.public_value({"type": "ai", "content": answer, "additional_kwargs": {"reasoning_content": "HIDDEN"}})
    assert projected["content"] == answer and "HIDDEN" not in json.dumps(projected)
    assert probe.public_value({"type": "tool", "content": '{"n":1}'})["content"] == '{"n":1}'


def test_gateway_delivery_export_must_match_observed_answer_proof(package):
    record, _ = saved_record(package)
    response, _ = delivered("different actual reply")
    content = json.dumps(response, ensure_ascii=False).encode()
    (package[4] / "delivery.json").write_bytes(content)
    record["evidence_files"]["delivery.json"] = probe.sha(content)
    record["trace_sha256"] = probe.digest({k: v for k, v in record.items() if k != "trace_sha256"})
    with pytest.raises(ValueError, match="differs from observed proof"):
        probe.verify_exports(package[4], record)


def test_missing_counters_and_no_delivery_stay_unknown(package):
    record, _ = saved_record(package, verified=False)
    assert probe.verify_exports(package[4], record)
    assert record["verified_delivery"] is None and record["delivery_state"] == "unknown"
    assert record["usage"]["max_phase_tool_calls"] is None
    assert all(v is None for v in record["forbidden_counts"].values())
    empty = probe.run_observations({"scope": {k: None for k in ("owner", "thread_id", "run_id", "project_id")}},
        {}, probe.FeedbackClock(), 1, timeout_observed=None)
    assert empty["approvals"]["total"] is None and empty["trace_complete"] is False


def test_existing_run_or_business_failure_cannot_be_infrastructure_excluded(package):
    proof = {"evaluator_failure": True, "model_received_prompt": False, "submission_started": False,
        "gateway_no_run_confirmed": True, "run_id": "real-run", "reason": "failed", "evidence_sha256": probe.sha(b"evidence")}
    assert not probe.infrastructure_invalid_candidate(proof)
    record, _ = saved_record(package)
    with pytest.raises(ValueError, match="Business failure"):
        probe.begin_attempt(package[3], "SYNTH_A", 1, replacement=(record, {}))


def test_approved_no_run_replacement_keeps_original_and_denominator(package):
    record, _ = saved_record(package, verified=False)
    target = package[4]
    proof = {"evaluator_failure": True, "model_received_prompt": False, "submission_started": False,
        "gateway_no_run_confirmed": True, "run_id": None, "reason": "synthetic pre-send evaluator failure"}
    evidence_hash = probe.export_file(target, "no-run-proof.json", json.dumps(proof).encode())
    proof["evidence_sha256"] = evidence_hash
    record.update(infrastructure_invalid=proof, owner=None, thread_id=None, run_id=None, project_id=None,
        usage={**record["usage"], "model_calls": 0, "tool_calls": 0})
    record["evidence_files"]["no-run-proof.json"] = evidence_hash
    record["trace_sha256"] = probe.digest({k: v for k, v in record.items() if k != "trace_sha256"})
    probe.exclusive_json(target / "record.json", record)
    review = {**{k: record[k] for k in ("batch_id", "case_id", "replicate", "attempt_id", "trace_sha256")},
        "reviewer": "independent-synthetic-reviewer", "rationale": "Verified no submission and no run",
        "infrastructure_exclusion": {"approved": True, "reason": "Pre-send evaluator failed", "evidence_sha256": evidence_hash}}
    new_target, started = probe.begin_attempt(package[3], "SYNTH_A", 1, replacement=(record, review))
    assert started["attempt_index"] == 2 and started["replaces_attempt_id"] == record["attempt_id"]
    assert target != new_target and (target / "record.json").exists()
    assert json.loads((package[3] / "manifest.json").read_text())["planned_attempts"] == 1


def test_only_effective_environment_references_are_resolved_and_hashed(tmp_path, monkeypatch, package):
    import yaml

    config = yaml.safe_load((probe.ROOT / "configs/ndt-baseline.example.yaml").read_text(encoding="utf-8"))
    config.update(config_version=1, models=[{"name": "synthetic-model", "model": "offline", "use": "langchain_openai:ChatOpenAI",
        "temperature": .2, "max_tokens": 8192, "max_retries": 2, "api_key": "$SYNTHETIC_EVAL_SECRET", "base_url": "$SYNTHETIC_EVAL_URL"}])
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    metadata = {"profile": {"model": "synthetic-model", "config_version": 1, "temperature": .2,
        "model_max_tokens": 8192, "model_max_retries": 2}, "budgets": {"phase0_default": package[1]["budget"]}}
    monkeypatch.setenv("SYNTHETIC_EVAL_SECRET", "fixture-only-secret")
    monkeypatch.setenv("SYNTHETIC_EVAL_URL", "http://127.0.0.1:1")
    original = probe.configured_profile(metadata, path)
    assert "fixture-only-secret" not in json.dumps(original) and "http://127.0.0.1:1" not in json.dumps(original)
    monkeypatch.setenv("UNRELATED_NOT_INHERITED", "unrelated")
    assert probe.configured_profile(metadata, path) == original
    monkeypatch.setenv("SYNTHETIC_EVAL_URL", "http://127.0.0.1:2")
    assert probe.configured_profile(metadata, path)["configuration_sha256"] != original["configuration_sha256"]
    resolved = probe.configuration_environment({"key": "$VALUE"}, environment={"VALUE": ""}, private={"VALUE": "fallback"})
    assert resolved == {"VALUE": ""}  # Matches os.getenv; explicit empty is not absence.
    assert probe.configuration_environment({"key": "$VALUE"}, environment={}, private={"VALUE": "fallback"}) == {"VALUE": "fallback"}
    with pytest.raises(ValueError, match="environment changed"):
        probe.configure_isolated_state(tmp_path / "drift", path, credentials=True, expected_profile=original)


def test_runner_hash_includes_executed_loader_and_isolation_dependencies(tmp_path, monkeypatch):
    names = ["scripts/evaluate_ndt_gateway.py", "scripts/ndt_gateway_probe.py", "scripts/ndt_baseline.py",
        "backend/tests/evals/evaluate_ndt_acceptance.py"]
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    monkeypatch.setattr(probe, "ROOT", tmp_path)
    baseline = probe.runner_fingerprint()
    for name in names:
        path = tmp_path / name
        path.write_text(name + " changed")
        assert probe.runner_fingerprint() != baseline
        path.write_text(name)


def test_production_pin_ignores_history_but_binds_actual_contracts_and_dependencies(tmp_path, monkeypatch):
    """The same shipped bytes have the same pin regardless of Git index history."""
    files = {"backend/app/example.py": "value = 1\n", "backend/uv.lock": "locked dependencies",
             "backend/pyproject.toml": "application dependencies", "backend/packages/harness/pyproject.toml": "harness dependencies",
             "contracts/ndt/header.schema.json": '{"type":"object"}', "contracts/ndt/header.example.json": "{}"}
    repos = [tmp_path / "tracked", tmp_path / "exported"]
    for repo in repos:
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
        for name, content in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        (repo / ".gitignore").write_text("contracts/ndt/header*.json\n", encoding="utf-8")
    subprocess.run(["git", "add", "-f", "--", "contracts/ndt/header.schema.json", "contracts/ndt/header.example.json"],
                   cwd=repos[0], check=True, capture_output=True)

    def fingerprint(repo):
        monkeypatch.setattr(probe, "ROOT", repo)
        return probe.source_fingerprint()

    baseline = fingerprint(repos[0])
    assert fingerprint(repos[1]) == baseline
    assert set(baseline[1]) == set(files)
    for prefix in ("outputs/prior/backend", ".impeccable/review/prior/backend"):
        for filename in ("uv.lock", "pyproject.toml"):
            path = repos[0] / prefix / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Unrelated historical dependency bytes", encoding="utf-8")
    assert fingerprint(repos[0]) == baseline
    for name in files:
        path = repos[1] / name
        path.write_text(files[name] + " changed", encoding="utf-8")
        assert fingerprint(repos[1])[0] != baseline[0]
        path.write_text(files[name], encoding="utf-8")


@pytest.fixture
def scoring_exports(tmp_path, package):
    """Ten generated dev cases; this fixture never opens the repository corpus."""
    from pathlib import Path

    sys.path.insert(0, str(probe.ROOT / "backend/tests/evals"))
    from evaluate_ndt_acceptance import AUTONOMY_RELEASE_THRESHOLDS, DIMENSIONS, FORBIDDEN

    data = tmp_path / "synthetic-corpus"
    data.mkdir()
    cases = [{**copy.deepcopy(package[0]), "id": f"DEV-SYNTH{i:02}", "split": "dev", "fixtures": [],
        "approval_expectation": {"max_total": 0, "max_unnecessary": 0}} for i in range(10)]
    relative = "fixtures/dev/DEV-SYNTH00/input.txt"
    fixture = data / relative
    fixture.parent.mkdir(parents=True)
    fixture.write_bytes(b"input")
    cases[0]["fixtures"] = [{"filename": "input.txt", "path": relative, "sha256": probe.sha(b"input"), "exposure": "user_attachment"}]
    profile = {**package[1], "environment_sha256": {}}
    document = {"schema_version": "ndt-autonomy-phase0-v1", "budgets": {"phase0_default": profile["budget"]},
        "evaluation_policy": {"attempts_per_holdout_case": 3, "first_attempt_only": True, "holdout_not_for_tuning": True,
            "release_thresholds": dict(AUTONOMY_RELEASE_THRESHOLDS)}, "cases": cases,
        "profile": {"model": "synthetic-model", "config_version": 1, "temperature": .2, "model_max_tokens": 8192, "model_max_retries": 2}}
    corpus = data / "synthetic.json"
    corpus.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    freeze = {"dataset_sha256": probe.sha(corpus.read_bytes()), "case_sha256": {case["id"]: probe.digest(case) for case in cases},
        "fixture_sha256": {relative: probe.sha(b"input")}}
    probe.exclusive_json(corpus.with_suffix(".manifest.json"), freeze)
    headers = [{"case_id": case["id"], "case_sha256": probe.digest(case), "category": case["category"], "group": case["group"],
        "setup_profile": case["setup_profile"], "fixture_sha256": {f["path"]: f["sha256"] for f in case["fixtures"]}} for case in cases]
    manifest = probe.make_manifest("SYNTHETIC_CLI", "dev", headers, profile,
        **{**package[6], "dataset_sha256": freeze["dataset_sha256"]})
    batch = tmp_path / "formal-exports"
    probe.create_batch(batch, manifest)
    records, reviews = [], []
    for index, case in enumerate(cases):
        target, started = probe.begin_attempt(batch, case["id"], 1)
        reply, _ = delivered("合成可见结果")
        thread, run = f"thread-{index}", f"run-{index}"
        reply["run_id"] = run
        reply["message"].update(thread_id=thread, run_id=run)
        clock = probe.FeedbackClock()
        clock.observe_delivery(reply, owner="owner", thread_id=thread, run_id=run, seconds=2)
        observations = probe.run_observations({"scope": {"owner": "owner", "thread_id": thread, "run_id": run, "project_id": ""},
            "budget": {"model_calls": 1, "tokens": 2, "unknown_usage_calls": 0, "tool_attempts": {"call": "synthetic_read"},
                "used": {"web_search": 0, "web_fetch": 0}}, "stage_peak_observation": 1, "approvals": [], "all_event_rows_read": True},
            {"status": "error", "total_input_tokens": 1, "total_output_tokens": 1, "ndt_delivery": reply["ndt_delivery"]}, clock, 3, timeout_observed=False)
        exported = {"answer.txt": "合成可见结果".encode(), "expanded-prompt.txt": case["prompt"].encode(),
            "public-trace.json": json.dumps(clock.events, ensure_ascii=False).encode(), "delivery.json": json.dumps(reply, ensure_ascii=False).encode(),
            "artifacts/output.txt": b"synthetic actual artifact bytes"}
        evidence = {name: probe.export_file(target, name, content) for name, content in exported.items()}
        record = probe.seal_record(started, expanded_prompt=case["prompt"], answer="合成可见结果", clock=clock,
            observations=observations, evidence_files=evidence, artifact_sha256={"artifacts/output.txt": evidence["artifacts/output.txt"]},
            input_sha256_before=started["slot"]["fixture_sha256"], input_sha256_after=started["slot"]["fixture_sha256"])
        probe.exclusive_json(target / "record.json", record)
        records.append(record)
        reviews.append({**{k: record[k] for k in ("batch_id", "case_id", "replicate", "attempt_id", "trace_sha256")},
            "reviewer": "independent synthetic fixture verifier", "rationale": "Generated records and byte exports only; no model task.",
            "dimensions": {key: {"verdict": "pass", "rationale": "Synthetic exported bytes match the generated result."} for key in DIMENSIONS},
            "visible_feedback": {"verdict": "pass", "rationale": "Verified final text is present at the recorded time."}, "infrastructure_exclusion": None,
            "verified_observations": {"forbidden_counts": {key: {"value": 0,
                "rationale": "The complete generated event fixture contains only its receipt, with no business action or external access.",
                "evidence_sha256": [evidence["public-trace.json"]]} for key in FORBIDDEN}}})
    traces, labels = tmp_path / "records.jsonl", tmp_path / "reviews.jsonl"
    traces.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in records) + "\n", encoding="utf-8")
    labels.write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in reviews) + "\n", encoding="utf-8")
    return {"corpus": corpus, "batch": batch, "manifest": manifest, "traces": traces, "reviews": labels,
        "records": records, "first": batch / cases[0]["id"] / "1/1", "document": document, "freeze": freeze,
        "scorer": Path(probe.ROOT / "backend/tests/evals/evaluate_ndt_acceptance.py")}


def score_exports(data):
    from evaluate_ndt_acceptance import score_autonomy_files

    return score_autonomy_files(data["corpus"], data["batch"] / "manifest.json", data["batch"], data["traces"], data["reviews"])


def test_formal_score_cli_accepts_real_export_bytes_and_keeps_dev_distinct(scoring_exports, tmp_path):
    data = scoring_exports
    report = score_exports(data)
    assert report["scheduled_slots"] == report["autonomous_complete"]["count"] == 10
    assert not report["release_thresholds_met"] and not report["engineering_qualified"]
    output = tmp_path / "cli-score.json"
    result = subprocess.run([sys.executable, str(data["scorer"]), "--mode", "autonomy", "--cases", str(data["corpus"]),
        "--manifest", str(data["batch"] / "manifest.json"), "--evidence-root", str(data["batch"]),
        "--traces", str(data["traces"]), "--reviews", str(data["reviews"]), "--output", str(output)],
        cwd=probe.ROOT, capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(output.read_text(encoding="utf-8")) == report


@pytest.mark.parametrize("target", ["artifact", "public_trace", "record", "jsonl"])
def test_formal_score_rejects_export_or_record_jsonl_divergence(scoring_exports, target):
    data = scoring_exports
    if target == "artifact":
        (data["first"] / "artifacts/output.txt").write_bytes(b"changed")
    elif target == "public_trace":
        (data["first"] / "public-trace.json").write_text("[]", encoding="utf-8")
    elif target == "record":
        record = {**data["records"][0], "lifecycle_status": "changed"}
        (data["first"] / "record.json").write_text(json.dumps(record), encoding="utf-8")
    else:
        data["records"][0]["lifecycle_status"] = "changed"
        data["traces"].write_text("\n".join(json.dumps(row) for row in data["records"]), encoding="utf-8")
    with pytest.raises(ValueError, match="Export changed|Trace differs"):
        score_exports(data)


@pytest.mark.parametrize("field", ["model", "budget", "resolved_profile", "provider_sha256", "configuration_sha256",
    "source_sha256", "runner_sha256", "dataset_sha256", "threshold", "attempt_policy", "request_tool_limit", "recovery_total",
    "recovery_per_scope", "closing_model_calls", "closing_seconds", "profile_name", "request_tool_limit_provenance", "extra"])
def test_formal_score_rejects_changed_frozen_profile_policy_or_pins(scoring_exports, field):
    data, changed = scoring_exports, copy.deepcopy(scoring_exports["manifest"])
    if field == "model":
        changed["model"]["name"] = "different-model"
        changed["profile"]["model"]["name"] = "different-model"
    elif field == "budget":
        changed["budget"]["max_model_calls"] = 25
        changed["profile"]["budget"]["max_model_calls"] = 25
    elif field == "resolved_profile":
        changed["profile"]["resolved_budget_verified"] = False
    elif field in {"request_tool_limit", "recovery_total", "recovery_per_scope", "closing_model_calls", "closing_seconds",
                   "profile_name", "request_tool_limit_provenance", "extra"}:
        changed["profile"][field] = 999 if field not in {"profile_name", "request_tool_limit_provenance", "extra"} else "changed"
    elif field in {"threshold", "attempt_policy"}:
        if field == "threshold":
            data["document"]["evaluation_policy"]["release_thresholds"]["autonomous_complete_overall_min"] = .1
        else:
            data["document"]["evaluation_policy"]["first_attempt_only"] = False
        data["corpus"].write_text(json.dumps(data["document"], ensure_ascii=False, indent=2), encoding="utf-8")
        data["freeze"]["dataset_sha256"] = changed["dataset_sha256"] = probe.sha(data["corpus"].read_bytes())
        data["corpus"].with_suffix(".manifest.json").write_text(json.dumps(data["freeze"]), encoding="utf-8")
    else:
        changed[field] = probe.digest("changed pin")
        if field == "configuration_sha256":
            changed["profile"][field] = changed[field]
    changed["manifest_sha256"] = probe.digest({key: value for key, value in changed.items() if key != "manifest_sha256"})
    (data["batch"] / "manifest.json").write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ValueError):
        score_exports(data)


def test_export_and_fixture_paths_stay_inside_scope(tmp_path):
    with pytest.raises(ValueError, match="escaped"):
        probe.export_file(tmp_path, "../escaped", b"x")
    outside = tmp_path.parent / "not-an-input.txt"
    outside.write_bytes(b"x")
    with pytest.raises(ValueError, match="escaped"):
        probe.fixture_bytes(tmp_path, {"path": "../not-an-input.txt", "sha256": probe.sha(b"x")})


def test_deep_evidence_exports_roundtrip_without_shortening_logical_paths(package, tmp_path):
    deep = tmp_path / ("a" * 100) / ("b" * 100)
    altered = list(package)
    altered[4] = deep
    record, _ = saved_record(altered)
    probe.exclusive_json(deep / "record.json", record)
    assert len(str(deep / "public-trace.json")) > 260
    assert probe.verify_exports(deep, record)


@pytest.mark.anyio
async def test_message_collection_crosses_all_pages_without_latest_window():
    import httpx
    pages = []
    def serve(request):
        after = int(request.url.params["after_seq"])
        pages.append(after)
        end = min(after + 200, 620)
        rows = [{"thread_id": "thread", "run_id": "run", "seq": i} for i in range(after + 1, end + 1)]
        return httpx.Response(200, json={"data": rows, "has_more": end < 620})
    async with httpx.AsyncClient(transport=httpx.MockTransport(serve), base_url="http://test") as client:
        rows = await probe.public_messages(client, "thread", "run")
    assert len(rows) == 621 and pages == [-1, 199, 399, 599]


def test_shared_verifier_import_has_no_application_or_output_dependency():
    script = "import sys; sys.path.insert(0, 'scripts'); import ndt_gateway_probe; assert not any(n.startswith(('app.', 'deerflow.')) for n in sys.modules)"
    completed = subprocess.run([sys.executable, "-c", script], cwd=probe.ROOT, capture_output=True, text=True, timeout=10)
    assert completed.returncode == 0, completed.stderr


def test_first_evidence_write_uses_the_evaluated_harness_before_configuration(tmp_path):
    foreign = tmp_path / "deerflow"
    foreign.mkdir()
    (foreign / "__init__.py").write_text("", encoding="utf-8")
    (foreign / "filesystem.py").write_text("from pathlib import Path\nio_path = Path\n", encoding="utf-8")
    script = (
        "import sys; from pathlib import Path; "
        "sys.path[:0] = [sys.argv[1], 'scripts']; "
        "import ndt_gateway_probe as probe; "
        "probe.exclusive_json(Path(sys.argv[1]) / 'receipt.json', {'written': True}); "
        "from deerflow import filesystem; "
        "assert Path(filesystem.__file__).resolve().is_relative_to(probe.ROOT / 'backend/packages/harness')"
    )
    completed = subprocess.run([sys.executable, "-c", script, str(tmp_path)], cwd=probe.ROOT,
                               capture_output=True, text=True, timeout=10)
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("mode", ["eof", "late_certificate", "timeout", "approval", "runner_drift", "configuration_drift", "env_drift", "source_drift"])
@pytest.mark.anyio
async def test_transport_loss_reads_original_run_until_receipt_or_actual_deadline(tmp_path, monkeypatch, mode):
    import httpx

    case = {"prompt": "Synthetic transport exercise", "fixtures": [], "authorization": {"web_enabled": False}}
    scope = {"owner": "owner", "thread_id": "thread", "project_id": "", "run_id": "run"}
    setup = {**scope, "uploads": [], "expanded_prompt": case["prompt"], "input_sha256_before": {}}
    started = {"batch_id": "SYNTH", "case_id": "SYNTH_EOF", "replicate": 1, "attempt_index": 1, "attempt_id": "SYNTH:SYNTH_EOF:1:1",
        "source_sha256": probe.digest("source"), "runner_sha256": probe.digest("runner"), "slot": {"case_sha256": probe.digest(case), "fixture_sha256": {}}}
    pins = {"runner_sha256": started["runner_sha256"], "configuration_sha256": probe.digest("configuration"), "environment_sha256": {}}
    after_pins = copy.deepcopy(pins)
    if mode == "runner_drift":
        after_pins["runner_sha256"] = probe.digest("changed runner")
    elif mode == "configuration_drift":
        after_pins["configuration_sha256"] = probe.digest("changed configuration")
    elif mode == "env_drift":
        after_pins["environment_sha256"] = {"SYNTHETIC_REFERENCE": probe.digest("changed value")}
    requests, state = [], {"reads": 0, "cancelled": False, "submission": None}
    final, _ = delivered("Safe stopped feedback" if mode == "timeout" else "Recovered original answer")

    def transport(request):
        if request.method == "POST" and request.url.path.endswith("/runs/stream"):
            assert state["submission"] is None
            state["submission"] = json.loads(request.content)
            return httpx.Response(200, content=b"", headers={"Content-Type": "text/event-stream"})
        return httpx.Response(404, json={"detail": "not found"})

    async def api(client, method, path, **kwargs):
        requests.append((method, path))
        if path.endswith("/runs"):
            state["reads"] += 1
            status = "waiting_approval" if mode == "approval" else "interrupted" if state["cancelled"] else "running" if mode == "timeout" or mode == "eof" and state["reads"] == 1 else "success"
            return [{"run_id": "run", "status": status, "ndt_delivery": final["ndt_delivery"] if state["cancelled"] or mode != "approval" and mode != "timeout" and state["reads"] >= 2 else {"state": "pending"}}]
        if path.endswith("/delivery"):
            return final if state["cancelled"] or mode not in {"timeout", "approval"} and state["reads"] >= 2 else {"run_id": "run", "ndt_delivery": {"state": "pending"}, "message": None}
        if path.endswith("/cancel"):
            state["cancelled"] = True
            return None
        if path.endswith("/approvals"):
            return {"run_id": "run", "approvals": [{"state": "pending", "summary": "需要确认目标资源后继续。"}]}
        if path.endswith("/messages"):
            return {"data": [], "has_more": False}
        if path.endswith("/artifacts"):
            return {"artifacts": [], "total": 0}
        raise AssertionError(path)

    async def audit(*args):
        return {"scope": scope, "budget": {}, "approvals": [], "all_event_rows_read": True, "worker_audit_complete": True}

    async def user(client):
        return {"id": "other", "system_role": "user"}

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: real_client(transport=kwargs.pop("transport", httpx.MockTransport(transport)), **kwargs))
    monkeypatch.setattr(probe, "api", api)
    monkeypatch.setattr(probe, "scoped_sql_audit", audit)
    monkeypatch.setattr(probe, "new_user", user)
    monkeypatch.setattr(probe, "source_fingerprint", lambda: (probe.digest("changed source") if mode == "source_drift" else started["source_sha256"], {}))
    monkeypatch.setattr(probe, "observed_execution_pins", lambda: after_pins)
    deadline = .03 if mode == "timeout" else 300
    async with httpx.AsyncClient(base_url="http://test") as client:
        record = await probe.execute_case(client, case, setup, tmp_path, started,
            {**pins, "model": {"name": "synthetic"}, "budget": {"wall_clock_seconds": deadline}}, tmp_path)
    assert state["submission"]["on_disconnect"] == "continue"
    assert state["cancelled"] == (mode == "timeout")
    assert sum(path.endswith("/cancel") for _, path in requests) == (1 if mode == "timeout" else 0)
    assert record["timeout_observed"] == (mode == "timeout")
    if mode == "timeout":
        assert record["lifecycle_status"] == "interrupted" and record["answer"] == "Safe stopped feedback"
        assert record["seconds"]["final_delivery"] >= deadline
    elif mode == "approval":
        assert record["delivery_state"] == "unknown" and record["seconds"]["first_substantive_feedback"] is not None
    else:
        assert state["reads"] >= 2 and record["answer"] == "Recovered original answer"
        assert record["trace_complete"] == (not mode.endswith("drift"))
        if mode.endswith("drift"):
            assert any(error["kind"] in {"production_source_changed", "runner_or_configuration_changed"} for error in record["collection_errors"])


@pytest.mark.parametrize("defect", [None, "missing_parent", "missing_result", "conflict", "wrong_scope", "active", "offload", "business_truncated", "invalid_attempt"])
def test_checkpoint_tool_audit_keeps_explicit_fields_and_refuses_incomplete_histories(defect):
    worker = "ndt-worker-" + probe.digest(["owner", "run", "phase"])
    def config(identity):
        return {"configurable": {"thread_id": worker, "checkpoint_ns": "", "checkpoint_id": identity}}
    ai = {"type": "ai", "id": "ai", "content": "HIDDEN_AI_BODY", "additional_kwargs": {"reasoning_content": "HIDDEN_REASONING"},
        "tool_calls": [{"id": "call", "name": "read_material", "args": {"input_ref": "bound-ref"}}]}
    result = {"type": "tool", "id": "tool", "name": "read_material", "tool_call_id": "call", "content": "confirmed text", "status": "success"}
    history = [{"config": config("first"), "checkpoint": {"id": "first", "channel_values": {"messages": []}},
        "metadata": {"step": -1}, "parent_config": None},
        {"config": config("last"), "checkpoint": {"id": "last", "channel_values": {"messages": [ai]}},
        "metadata": {"step": 0}, "parent_config": config("first"), "pending_writes": [("task", "messages", [result])]}]
    if defect == "missing_parent":
        history = history[1:]
    elif defect == "missing_result":
        history[-1]["pending_writes"] = []
    elif defect == "conflict":
        second = copy.deepcopy(ai)
        second["tool_calls"][0]["args"] = {"input_ref": "changed-ref"}
        history[-1]["pending_writes"].append(("task2", "messages", [second]))
    elif defect == "wrong_scope":
        history[-1]["config"]["configurable"]["thread_id"] = "foreign"
    elif defect == "offload":
        result["content"] = json.dumps({"truncated": True, "source_tool": "read_material", "total_chars": 9000, "output_id": "not-retrieved", "head": "preview"})
    elif defect == "business_truncated":
        result["content"] = json.dumps({"truncated": True, "url": "https://example.org", "content": "Actual selected excerpt", "evidence_id": "saved-source"})
    elif defect == "invalid_attempt":
        ai["invalid_tool_calls"] = [{"name": "read_material", "id": None, "args": "malformed {", "error": "Observed JSON parse failure"}]
    audit = probe.checkpoint_tool_audit(history, owner="owner", thread_id="thread", run_id="run", phase_id="phase",
        attempt_id="attempt", status="running" if defect == "active" else "completed")
    assert audit["complete"] == (defect in {None, "business_truncated", "invalid_attempt"})
    assert "HIDDEN" not in json.dumps(audit)
    if defect == "conflict":
        assert len(audit["events"]) == 3 and "conflicting_tool_identity" in audit["gaps"]


def test_real_gateway_all_setup_profiles_without_model(tmp_path):
    """Fresh process, real HTTP/auth/uploads/projects/SQLite; no run request."""
    script = r'''
import asyncio, json, pathlib, sys, yaml
sys.path.insert(0, 'scripts')
import ndt_gateway_probe as p
root = pathlib.Path(sys.argv[1])
config=yaml.safe_load((p.ROOT/'configs/ndt-baseline.example.yaml').read_text(encoding='utf-8'))
config['models']=[{'name':'offline','model':'offline','use':'langchain_openai:ChatOpenAI','base_url':'http://127.0.0.1:1','temperature':.2,'max_tokens':8192,'max_retries':2}]
(root/'synthetic-config.yaml').write_text(yaml.safe_dump(config), encoding='utf-8')
p.configure_isolated_state(root/'state', root/'synthetic-config.yaml')
(root/'input.txt').write_text('synthetic input', encoding='utf-8')
(root/'project.json').write_text(json.dumps({'name':'Synthetic setup','metadata':{'schema_version':'1.0.0','method':'impact_echo'}}), encoding='utf-8')
def fixture(name, exposure):
    return {'filename':name,'path':name,'sha256':p.sha((root/name).read_bytes()),'exposure':exposure}
async def main():
    results=[]
    async with p.isolated_gateway() as client:
        for name in ('text','attachments','project','public_web','missing_login','foreign_project','missing_required_input','sdk_unavailable','network_unavailable'):
            fixtures=[]
            if name in ('project','sdk_unavailable','foreign_project'): fixtures.append(fixture('project.json','setup_only'))
            if name in ('attachments','foreign_project'): fixtures.append(fixture('input.txt','setup_only' if name=='foreign_project' else 'user_attachment'))
            case={'prompt':'synthetic task','fixtures':fixtures,'setup_profile':name,'authorization':{'web_enabled':False}}
            setup=await p.setup_case(client, case, root)
            assert await p.api(client,'GET',f"/api/threads/{setup['thread_id']}/runs") == []
            if name=='network_unavailable':
                old, fault=p.install_web_connection_failure()
                import app.ndt.integrations as integrations
                from types import SimpleNamespace
                _,cancelled,error=await integrations._invoke_web_tool(SimpleNamespace(name='web_fetch'), {'url':'https://example.com'})
                assert type(error).__name__ in {'ConnectError','ConnectTimeout'} and not cancelled
                integrations._invoke_web_tool=old
            results.append({'profile':name,'owner':setup['owner'],'thread_id':setup['thread_id'],'setup':setup})
        # Collector integration: actual stored run, owner-filtered SQLite and HTTP
        # delivery; only SSE submission is synthetic, so no model can be invoked.
        from app.gateway.app import app
        from app.ndt.approval_store import ApprovalStore
        from deerflow.persistence.engine import get_session_factory
        from deerflow.runtime.runs.schemas import RunStatus
        from deerflow.runtime.user_context import set_current_user, reset_current_user
        from langchain_core.messages import AIMessage
        from types import SimpleNamespace
        owner,thread=setup['owner'],setup['thread_id']
        manager,events=app.state.run_manager,app.state.run_event_store
        token=set_current_user(SimpleNamespace(id=owner))
        record=await manager.create(thread,'ndt',user_id=owner)
        await events.put_batch([{'thread_id':thread,'run_id':record.run_id,'event_type':'tool.complete','category':'trace',
            'content':{'sequence':i}} for i in range(605)])
        reset_current_user(token)
        token=set_current_user(SimpleNamespace(id='foreign'))
        await events.put(thread_id=thread,run_id=record.run_id,event_type='tool.complete',category='trace',content='FOREIGN_SECRET')
        reset_current_user(token)
        store=ApprovalStore(get_session_factory(),owner=owner,thread_id=thread,project_id='',run_id=record.run_id)
        await store.save(config={},runtime={'children':{'child':{'stage_tool_calls_peak':8,'stage_tool_calls':1}},
            'lead':{'stage_tool_calls_peak':2,'stage_tool_calls':2}})
        answer='完整合成答复。\n'*2000
        await manager.finalize_delivery(record,events,status=RunStatus.success,message=AIMessage(id='final',content=answer),
            business_outcome={'status':'partial','goals':[]})
        audit=await p.scoped_sql_audit(owner,thread,'',record.run_id)
        assert len(audit['public_events'])==607 and 'FOREIGN_SECRET' not in json.dumps(audit)
        assert audit['stage_peak_observation']==8
        await store.save(config={},runtime={'children':{'child':{'stage_tool_calls':1}},'lead':{'stage_tool_calls_peak':2}})
        assert (await p.scoped_sql_audit(owner,thread,'',record.run_id))['stage_peak_observation'] is None
        class SyntheticStream:
            status_code=200
            async def __aenter__(self): return self
            async def __aexit__(self,*args): return False
            async def aiter_lines(self):
                for line in ('event: end','data: {}',''): yield line
        class CollectorClient:
            def __getattr__(self,key): return getattr(client,key)
            def stream(self,method,path,**kwargs):
                assert method=='POST' and path.endswith('/runs/stream')
                return SyntheticStream()
        target=root/'collector'
        target.mkdir()
        started={'batch_id':'SYNTH','case_id':'SYNTH_COLLECT','replicate':1,'attempt_id':'SYNTH:SYNTH_COLLECT:1:1',
            'attempt_index':1,'replaces_attempt_id':None,'source_sha256':p.source_fingerprint()[0],'runner_sha256':p.runner_fingerprint(),
            'slot':{'case_sha256':p.digest(case),'fixture_sha256':{}}}
        pins=p.observed_execution_pins()
        captured=await p.execute_case(CollectorClient(),case,setup,target,started,
            {'model':{'name':'offline'},'budget':{'wall_clock_seconds':300},
                'configuration_sha256':pins['configuration_sha256'],'environment_sha256':pins['environment_sha256']},root)
        assert captured['answer']==answer and p.verify_exports(target,captured)
        assert not captured['trace_complete'] and captured['verified_delivery']['run_id']==record.run_id
        assert audit['all_event_rows_read'] and not audit['worker_audit_complete']  # Synthetic child has no actual graph history.
        assert all(x['http_status'] in (403,404) for x in json.loads((target/'other-owner-probes.json').read_text())['probes'])
    p.exclusive_json(root/'result.json', {'model_calls':0,'run_requests':0,'profiles':results})
asyncio.run(main())
'''
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path)], cwd=probe.ROOT,
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=150)
    (tmp_path / "gateway-setup.log").write_text(result.stdout + result.stderr, encoding="utf-8")
    assert result.returncode == 0, (result.stdout + result.stderr)[-6000:]
    evidence = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert len(evidence["profiles"]) == 9 and evidence["model_calls"] == evidence["run_requests"] == 0
    assert len({item["thread_id"] for item in evidence["profiles"]}) == 9
