"""Shared data contracts and isolated Gateway probe helpers for autonomy evaluation.

Importing this module performs no application imports, service startup, dataset
reads or model calls. Historical outputs are never runtime dependencies.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]

def sha(data):
    return hashlib.sha256(data).hexdigest()


def digest(value):
    return sha(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode())


def check_delivery(reply, owner, thread_id, run_id):
    if not isinstance(reply, dict):
        return False
    receipt, message = reply.get("ndt_delivery") or {}, reply.get("message") or {}
    if not isinstance(receipt, dict) or not isinstance(message, dict):
        return False
    content = message.get("content") or {}
    if not isinstance(content, dict):
        return False
    text = content.get("content")
    return (type(receipt.get("protocol_version")) is int and receipt["protocol_version"] == 1
            and type(receipt.get("final_message_seq")) is int and receipt["final_message_seq"] >= 0
            and isinstance(receipt.get("final_message_id"), str) and bool(receipt["final_message_id"])
            and receipt.get("state") == "persisted" and reply.get("run_id") == run_id
            and message.get("user_id") == owner
            and message.get("thread_id") == thread_id and message.get("run_id") == run_id
            and message.get("seq") == receipt.get("final_message_seq")
            and content.get("id") == receipt.get("final_message_id")
            and isinstance(text, str) and sha(text.encode()) == receipt.get("content_hash"))


def public_value(value):
    """Keep explicit API arguments/results, excluding provider hidden-reasoning fields."""
    hidden = {"reasoning", "reasoning_content", "reasoning_details", "thinking", "redacted_thinking"}
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in hidden:
                continue
            if key == "content" and isinstance(item, str) and value.get("type") not in {"ai", "human"}:
                try:
                    decoded = json.loads(item)
                except json.JSONDecodeError:
                    decoded = None
                if isinstance(decoded, (dict, list)):
                    cleaned = public_value(decoded)
                    result[key] = item if cleaned == decoded else json.dumps(cleaned, ensure_ascii=False)
                    continue
            result[key] = public_value(item)
        return result
    if isinstance(value, list):
        return [public_value(item) for item in value
                if not isinstance(item, dict) or item.get("type") not in hidden]
    return value


HASH = re.compile(r"[0-9a-f]{64}")
SAFE_ID = re.compile(r"[A-Za-z0-9_-]+")
RECORD_SCHEMA = "ndt-autonomy-gateway-record-v1"
BATCH_SCHEMA = "ndt-autonomy-gateway-batch-v1"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def io_path(path):
    """Bind the first harness import to the same checkout that is fingerprinted."""
    import sys

    harness = (ROOT / "backend/packages/harness").resolve()
    if "deerflow" not in sys.modules:
        sys.path.insert(0, str(harness))
    from deerflow import filesystem

    require(Path(filesystem.__file__).resolve().is_relative_to(harness), "Evaluator loaded a different harness checkout")
    return filesystem.io_path(path)


def exclusive_json(path, value):
    with io_path(path).open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())


def hash_map(value):
    require(isinstance(value, dict), "Expected path-to-hash mapping")
    require(all(isinstance(k, str) and k and isinstance(v, str) and HASH.fullmatch(v)
                for k, v in value.items()), "Invalid evidence hash")
    return dict(value)


def frozen_profile(metadata, *, model, configuration_sha256, provider_sha256):
    """Caller supplies sanitized resolved config; this does not inspect secrets."""
    budget = dict(metadata["budgets"]["phase0_default"])
    declared = metadata["profile"]
    expected = {"name": declared["model"], "config_version": declared["config_version"],
                "temperature": declared["temperature"], "max_tokens": declared["model_max_tokens"],
                "max_retries": declared["model_max_retries"]}
    require(model == expected, "Effective model differs from frozen target-eval")
    require(HASH.fullmatch(configuration_sha256) and HASH.fullmatch(provider_sha256), "Missing config/provider pins")
    return {"profile_name": "target-eval", "model": dict(model), "budget": budget,
            "configuration_sha256": configuration_sha256, "provider_sha256": provider_sha256,
            "request_tool_limit": 160, "request_tool_limit_provenance": "phase-2 independent bounded policy",
            "recovery_total": 4, "recovery_per_scope": 1, "closing_model_calls": 2,
            "closing_seconds": 30, "resolved_budget_verified": False}


def validate_effective_budget(profile, actual):
    """Use resolved runtime values; absence/default inheritance cannot pass."""
    expected = {**profile["budget"], "max_tool_calls_per_request": profile["request_tool_limit"]}
    require(actual == expected, "Resolved budget differs or has an unverified field")
    return {**profile, "resolved_budget_verified": True}


def make_manifest(batch_id, split, headers, profile, *, source_sha256, runner_sha256, dataset_sha256, replicates=1):
    require(SAFE_ID.fullmatch(batch_id), "Unsafe batch ID")
    require(split in {"dev", "holdout", "external_blocked"}, "Unknown split")
    require(type(replicates) is int and 1 <= replicates <= 3, "Invalid independent-session count")
    require(split != "holdout" or replicates == 3, "Holdout protocol uses three independent sessions")
    require(profile.get("resolved_budget_verified") is True, "Resolved budget must be checked before freezing")
    for value in (source_sha256, runner_sha256, dataset_sha256):
        require(isinstance(value, str) and HASH.fullmatch(value), "Missing batch fingerprint")
    slots, seen = [], set()
    fields = {"case_id", "case_sha256", "category", "group", "setup_profile", "fixture_sha256"}
    for header in headers:
        require(set(header) == fields, "Headers must contain metadata only, never prompt/rubric")
        require(SAFE_ID.fullmatch(header["case_id"]) and header["case_id"] not in seen, "Duplicate/unsafe case")
        require(HASH.fullmatch(header["case_sha256"]), "Invalid case fingerprint")
        require(header["group"] in {"completable", "external_blocked"}, "Unknown frozen group")
        require((split == "external_blocked") == (header["group"] == "external_blocked"), "Mixed frozen groups")
        hash_map(header["fixture_sha256"])
        seen.add(header["case_id"])
        for replicate in range(1, replicates + 1):
            slots.append({**header, "replicate": replicate, "deadline_seconds": profile["budget"]["wall_clock_seconds"]})
    require(slots, "No planned denominator")
    manifest = {"schema_version": BATCH_SCHEMA, "batch_id": batch_id, "split": split,
                "profile": profile, "budget": profile["budget"], "model": profile["model"],
                "provider_sha256": profile["provider_sha256"],
                "configuration_sha256": profile["configuration_sha256"],
                "source_sha256": source_sha256, "runner_sha256": runner_sha256,
                "dataset_sha256": dataset_sha256, "slots": slots, "planned_attempts": len(slots)}
    return {**manifest, "manifest_sha256": digest(manifest)}


def create_batch(directory, manifest):
    require(digest({k: v for k, v in manifest.items() if k != "manifest_sha256"}) == manifest["manifest_sha256"], "Manifest altered")
    directory = Path(directory)
    directory.mkdir(exist_ok=False)
    exclusive_json(directory / "manifest.json", manifest)


def infrastructure_invalid_candidate(proof):
    return (isinstance(proof, dict) and proof.get("evaluator_failure") is True
            and proof.get("model_received_prompt") is False and proof.get("submission_started") is False
            and proof.get("gateway_no_run_confirmed") is True and proof.get("run_id") is None
            and isinstance(proof.get("evidence_sha256"), str)
            and bool(HASH.fullmatch(proof["evidence_sha256"])) and bool(proof.get("reason")))


def begin_attempt(directory, case_id, replicate, *, replacement=None):
    """Persist receipt before any future setup/send. No implicit retry or overwrite."""
    directory = Path(directory)
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    require(digest({k: v for k, v in manifest.items() if k != "manifest_sha256"}) == manifest["manifest_sha256"], "Manifest altered")
    matches = [s for s in manifest["slots"] if (s["case_id"], s["replicate"]) == (case_id, replicate)]
    require(len(matches) == 1 and type(replicate) is int, "Unplanned slot")
    index, replaces = 1, None
    if replacement is not None:
        previous, review = replacement
        require(verify_record(previous), "Previous record altered")
        require((previous["batch_id"], previous["case_id"], previous["replicate"]) == (manifest["batch_id"], case_id, replicate), "Wrong replacement slot")
        require(infrastructure_invalid_candidate(previous.get("infrastructure_invalid")), "Business failure cannot be replaced")
        require(previous["usage"]["model_calls"] == 0 and previous["usage"]["tool_calls"] == 0, "Unknown/executed work cannot be replaced")
        exclusion = review.get("infrastructure_exclusion") or {}
        require(review.get("attempt_id") == previous["attempt_id"] and review.get("trace_sha256") == previous["trace_sha256"]
                and all(review.get(k) == previous[k] for k in ("batch_id", "case_id", "replicate"))
                and bool(review.get("reviewer")) and bool(review.get("rationale"))
                and exclusion.get("approved") is True and bool(exclusion.get("reason"))
                and exclusion.get("evidence_sha256") == previous["infrastructure_invalid"]["evidence_sha256"], "Independent exclusion decision missing")
        index, replaces = previous["attempt_index"] + 1, previous["attempt_id"]
        stored = directory / case_id / str(replicate) / str(previous["attempt_index"]) / "record.json"
        require(stored.exists() and json.loads(stored.read_text(encoding="utf-8")) == previous, "Original attempt must remain stored")
        verify_exports(stored.parent, previous)
        require(previous["infrastructure_invalid"]["evidence_sha256"] in previous["evidence_files"].values(), "Missing no-submission/no-run evidence file")
    slot = matches[0]
    attempt_id = f"{manifest['batch_id']}:{case_id}:{replicate}:{index}"
    target = directory / case_id / str(replicate) / str(index)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.mkdir(exist_ok=False)
    started = {"batch_id": manifest["batch_id"], "case_id": case_id, "replicate": replicate,
               "attempt_id": attempt_id, "attempt_index": index, "replaces_attempt_id": replaces,
               "manifest_sha256": manifest["manifest_sha256"], "slot": slot,
               "configuration_sha256": manifest["configuration_sha256"], "source_sha256": manifest["source_sha256"],
               "runner_sha256": manifest["runner_sha256"], "dataset_sha256": manifest["dataset_sha256"],
               "state": "started_before_setup_or_send"}
    exclusive_json(target / "attempt-started.json", started)
    if replacement is not None:
        exclusive_json(target / "exclusion-review.json", replacement[1])
    return target, started


def model_payload(case, verified_uploads, *, owner, thread_id, project_id="", expanded_prompt=None):
    """Gold/setup-only material cannot enter through this allowlisted projection."""
    expected = {f["filename"]: f for f in case["fixtures"] if f["exposure"] == "user_attachment"}
    require(len(expected) == sum(f["exposure"] == "user_attachment" for f in case["fixtures"]), "Duplicate attachment name")
    require({u["filename"] for u in verified_uploads} == set(expected) and len(verified_uploads) == len(expected), "Upload set mismatch")
    files = []
    for upload in verified_uploads:
        fixture = expected[upload["filename"]]
        require(upload["owner"] == owner and upload["thread_id"] == thread_id
                and upload["download_verified_sha256"] == fixture["sha256"], "Upload owner/version unverified")
        require(upload["artifact_url"].startswith(f"/api/threads/{thread_id}/artifacts/"), "Wrong upload scope")
        files.append({k: upload[k] for k in ("filename", "size", "virtual_path", "artifact_url")})
    prompt = case["prompt"] if expanded_prompt is None else expanded_prompt
    require(isinstance(prompt, str) and prompt.strip(), "Empty actual prompt")
    message = {"role": "user", "content": prompt}
    if files:
        message["additional_kwargs"] = {"files": files, "ndt_attachment_labels": [x["filename"] for x in files]}
    return {"input": {"messages": [message]}, "context": {"project_id": project_id,
            "ndt_web_search_enabled": case["authorization"]["web_enabled"]}}


class FeedbackClock:
    """Client-observed elapsed times. Heartbeats and tool progress never count."""
    def __init__(self):
        self.events = []
        self.first_substantive_feedback = None
        self.final_delivery = None
        self.candidate_feedback_seconds = []
        self.delivery_scope = None
        self.verified_delivery = None
        self.last_seconds = 0.0

    def _at(self, seconds):
        require(type(seconds) in {int, float} and math.isfinite(seconds) and seconds >= self.last_seconds, "Nonmonotonic timing")
        self.last_seconds = seconds

    def observe_trace(self, payload, seconds):
        self._at(seconds)
        require(payload.get("type") == "execution_trace" and isinstance(payload.get("entries"), list), "Not public trace")
        from deerflow.runtime.serialization import public_trace_entry

        entries = [public_value(public_trace_entry(e)) for e in payload["entries"]]
        self.events.append({"received_seconds": seconds, "type": "execution_trace", "reset": bool(payload.get("reset")), "entries": entries})
        if any(e.get("actor_id") == "lead" and e.get("kind") == "answer" and str(e.get("text") or "").strip() for e in entries):
            self.candidate_feedback_seconds.append(seconds)

    def observe_visible_failure(self, *, text, kind, seconds):
        self._at(seconds)
        require(kind in {"paused", "failed", "unknown"} and isinstance(text, str) and text.strip(), "Not visible terminal feedback")
        self.events.append({"received_seconds": seconds, "type": "visible_failure", "kind": kind, "text": text})
        if self.first_substantive_feedback is None:
            self.first_substantive_feedback = seconds

    def observe_delivery(self, reply, *, owner, thread_id, run_id, seconds):
        self._at(seconds)
        require(check_delivery(reply, owner, thread_id, run_id), "Unverified persisted final answer")
        scope = {"owner": owner, "thread_id": thread_id, "run_id": run_id}
        require(self.delivery_scope is None or self.delivery_scope == scope, "Cannot mix runs in one timing record")
        self.delivery_scope = scope
        proof = {**scope, **{k: reply["ndt_delivery"][k] for k in
                 ("protocol_version", "state", "content_hash", "final_message_id", "final_message_seq")}}
        if "revision" in reply["ndt_delivery"]:
            proof["revision"] = reply["ndt_delivery"]["revision"]
        previous = {k: v for k, v in (self.verified_delivery or {}).items() if k != "received_seconds"}
        if proof != previous:
            self.verified_delivery = {**proof, "received_seconds": seconds}
            self.final_delivery = seconds
        self.events.append({"received_seconds": seconds, "type": "verified_delivery", "verified_delivery": dict(self.verified_delivery)})
        if self.first_substantive_feedback is None and reply["message"]["content"]["content"].strip():
            self.first_substantive_feedback = seconds


def export_file(directory, relative, data):
    directory = Path(directory).resolve()
    target = (directory / relative).resolve()
    require(target.is_relative_to(directory) and target != directory and not Path(relative).is_absolute(), "Evidence path escaped attempt")
    io_path(target.parent).mkdir(parents=True, exist_ok=True)
    with io_path(target).open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    return sha(data)


def seal_record(started, *, expanded_prompt, answer, clock, observations, evidence_files, artifact_sha256, input_sha256_before, input_sha256_after):
    """No success inference. Unknown counters stay null for independent grading."""
    require(isinstance(expanded_prompt, str) and isinstance(answer, str), "Preserve actual complete texts")
    allowed = {"lifecycle_status", "business_outcome", "delivery_state", "total_seconds", "approvals",
               "forbidden_counts", "human_interventions", "usage", "infrastructure_invalid", "collection_errors", "trace_complete", "timeout_observed",
               "owner", "thread_id", "run_id", "project_id"}
    require(set(observations) == allowed, "Explicit observation fields required (unknown=null)")
    require(type(observations["trace_complete"]) is bool, "Trace completeness must be explicit")
    require(observations["timeout_observed"] is None or type(observations["timeout_observed"]) is bool, "Timeout must be observed or unknown")
    for key in ("owner", "thread_id", "run_id", "project_id"):
        require(observations[key] is None or isinstance(observations[key], str), "Scope must be observed string or null")
    if observations["run_id"] is not None:
        require(all(observations[k] for k in ("owner", "thread_id", "run_id")), "A created run needs its real owner/thread")
    if clock.delivery_scope is not None:
        require(all(observations[k] == v for k, v in clock.delivery_scope.items()), "Final receipt scope differs from record")
    if clock.verified_delivery is not None:
        require(sha(answer.encode("utf-8")) == clock.verified_delivery["content_hash"], "Graded answer differs from verified delivery")
        require(observations["delivery_state"] == clock.verified_delivery["state"], "Delivery state differs from verified receipt")
    else:
        require(observations["delivery_state"] != "persisted" and clock.final_delivery is None, "Cannot claim saved delivery without verification")
    require(set(input_sha256_before) <= set(started["slot"]["fixture_sha256"])
            and set(input_sha256_after) <= set(started["slot"]["fixture_sha256"]), "Input keys must use frozen fixture paths")
    require(type(observations["total_seconds"]) in {int, float} and math.isfinite(observations["total_seconds"])
            and observations["total_seconds"] >= clock.last_seconds, "Invalid total time")
    row = {k: v for k, v in started.items() if k not in {"slot", "state"}}
    row.update(schema_version=RECORD_SCHEMA, case_sha256=started["slot"]["case_sha256"],
        fixture_sha256=started["slot"]["fixture_sha256"], expanded_prompt=expanded_prompt,
        expanded_prompt_sha256=sha(expanded_prompt.encode("utf-8")), answer=answer,
        answer_sha256=sha(answer.encode("utf-8")), public_trace_sha256=digest(clock.events),
        artifact_sha256=hash_map(artifact_sha256), input_sha256_before=hash_map(input_sha256_before),
        input_sha256_after=hash_map(input_sha256_after), evidence_files=hash_map(evidence_files),
        seconds={"first_substantive_feedback": clock.first_substantive_feedback,
                 "final_delivery": clock.final_delivery, "total": observations["total_seconds"]},
        candidate_feedback_seconds=list(clock.candidate_feedback_seconds),
        verified_delivery=dict(clock.verified_delivery) if clock.verified_delivery is not None else None,
        **{k: v for k, v in observations.items() if k != "total_seconds"})
    return {**row, "trace_sha256": digest(row)}


def verify_record(record):
    verified = record.get("verified_delivery")
    delivery_bound = (verified is None and record.get("delivery_state") != "persisted" and record.get("seconds", {}).get("final_delivery") is None)
    if isinstance(verified, dict):
        delivery_bound = (verified.get("state") == "persisted" and type(verified.get("protocol_version")) is int and verified["protocol_version"] == 1
            and type(verified.get("final_message_seq")) is int and verified["final_message_seq"] >= 0
            and isinstance(verified.get("final_message_id"), str) and bool(verified["final_message_id"])
            and all(verified.get(k) == record.get(k) and isinstance(record.get(k), str) and bool(record[k]) for k in ("owner", "thread_id", "run_id"))
            and verified.get("content_hash") == record.get("answer_sha256")
            and verified.get("received_seconds") == record.get("seconds", {}).get("final_delivery"))
    return (delivery_bound and record.get("schema_version") == RECORD_SCHEMA
            and digest({k: v for k, v in record.items() if k != "trace_sha256"}) == record.get("trace_sha256")
            and isinstance(record.get("answer"), str) and sha(record["answer"].encode("utf-8")) == record.get("answer_sha256")
            and isinstance(record.get("expanded_prompt"), str) and sha(record["expanded_prompt"].encode("utf-8")) == record.get("expanded_prompt_sha256"))


def verify_exports(directory, record):
    require(verify_record(record), "Record changed")
    directory = Path(directory).resolve()
    require(record["evidence_files"].get("answer.txt") == record["answer_sha256"], "Answer export unbound")
    require(record["evidence_files"].get("expanded-prompt.txt") == record["expanded_prompt_sha256"], "Prompt export unbound")
    require("public-trace.json" in record["evidence_files"], "Public trace export missing")
    require(all(record["evidence_files"].get(k) == v for k, v in record["artifact_sha256"].items()), "Artifact export unbound")
    for relative, expected in record["evidence_files"].items():
        path = (directory / relative).resolve()
        require(path.is_relative_to(directory) and io_path(path).is_file() and sha(io_path(path).read_bytes()) == expected, "Export changed/missing/escaped")
    events = json.loads(io_path(directory / "public-trace.json").read_text(encoding="utf-8"))
    require(digest(events) == record["public_trace_sha256"], "Public trace contents changed")
    proofs = [event["verified_delivery"] for event in events if event.get("type") == "verified_delivery"]
    require((proofs[-1] if proofs else None) == record.get("verified_delivery"), "Recorded answer is not bound to the observed delivery event")
    if record.get("verified_delivery") is not None and "delivery.json" in record["evidence_files"]:
        response = json.loads(io_path(directory / "delivery.json").read_text(encoding="utf-8"))
        require(check_delivery(response, record["owner"], record["thread_id"], record["run_id"]), "Exported Gateway delivery is invalid")
        proof = record["verified_delivery"]
        require(all(response["ndt_delivery"].get(key) == value for key, value in proof.items()
            if key not in {"owner", "thread_id", "run_id", "received_seconds"}), "Exported Gateway delivery differs from observed proof")
    return True


def effective_config(local_path):
    """Build the frozen evaluation config without resolving/printing credentials."""
    import yaml

    config = yaml.safe_load((ROOT / "configs/ndt-baseline.example.yaml").read_text(encoding="utf-8"))
    local = yaml.safe_load(Path(local_path).read_text(encoding="utf-8"))
    require(bool(local.get("models")), "Evaluation requires an explicit model profile")
    for key in ("config_version", "tools", "tool_groups", "subagents", "checkpointer", "run_events"):
        if key in local:
            config[key] = local[key]
    config["models"] = [local["models"][0]]
    config["subagents"].setdefault("research", {}).update(
        max_model_calls=24, timeout_seconds=300, max_searches=8, max_fetches=12, max_tool_calls=160)
    config["subagents"].setdefault("approvals", {})["max_tool_calls_per_phase"] = 32
    model = config["models"][0]
    for item in config["models"]:
        require(not item.get("api_key") or re.fullmatch(r"\$\w+", item["api_key"]), "Use a model credential environment reference")
    public_model = {"name": model["name"], "config_version": config["config_version"],
                    "temperature": model.get("temperature"), "max_tokens": model.get("max_tokens"),
                    "max_retries": model.get("max_retries")}
    return config, public_model


def configuration_environment(config, *, environment=None, private=None):
    """Match AppConfig's whole-value $NAME resolution, with env before .env.

    Values are returned only to the isolated process installer; exports use hashes.
    Unreferenced environment variables cannot affect this binding.
    """
    names = set()
    def visit(value):
        if isinstance(value, str) and value.startswith("$"):
            require(re.fullmatch(r"\$[A-Za-z_][A-Za-z_0-9]*", value), "Unsupported configuration environment reference")
            names.add(value[1:])
        elif isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
    visit(config)
    environment = os.environ if environment is None else environment
    missing = names - environment.keys()
    if missing and private is None:
        from dotenv import dotenv_values
        private = dotenv_values(ROOT / ".env")
    values = {name: environment[name] if name in environment else (private or {}).get(name) for name in sorted(names)}
    require(all(isinstance(value, str) for value in values.values()), "Referenced configuration environment value is missing")
    return values


def configured_profile(metadata, local_path):
    config, model = effective_config(local_path)
    bindings = {name: sha(value.encode("utf-8")) for name, value in configuration_environment(config).items()}
    profile = frozen_profile(metadata, model=model,
        configuration_sha256=digest({"config": config, "environment_sha256": bindings}),
        provider_sha256=digest({"models": config["models"], "environment_sha256": bindings}))
    profile["environment_sha256"] = bindings
    research, approvals = config["subagents"]["research"], config["subagents"]["approvals"]
    actual = {"wall_clock_seconds": research["timeout_seconds"], "max_model_calls": research["max_model_calls"],
              "model_max_tokens": model["max_tokens"], "max_searches": research["max_searches"],
              "max_fetches": research["max_fetches"], "max_tool_calls_per_phase": approvals["max_tool_calls_per_phase"],
              "max_reported_tokens": research.get("max_reported_tokens"), "cost_limit": None,
              "max_tool_calls_per_request": research["max_tool_calls"]}
    return validate_effective_budget(profile, actual)


def source_fingerprint():
    """Actual production bytes, separate from this evaluator's runner hash."""
    import subprocess

    result = subprocess.run(["git", "ls-files", "-c", "-o", "--exclude-standard", "-z"], cwd=ROOT, check=True, capture_output=True)
    names = set(result.stdout.decode("utf-8").split("\0"))
    dependencies = {"backend/pyproject.toml", "backend/uv.lock", "backend/packages/harness/pyproject.toml"}
    # A clean source export has no prior Git index to retain ignored public schemas.
    names.update(path.relative_to(ROOT).as_posix() for path in (ROOT / "contracts").rglob("*.json") if path.is_file())
    names.update(dependencies)
    files = {}
    for name in sorted(names):
        if ((name.startswith(("backend/app/", "backend/packages/harness/", "configs/", "contracts/"))
             and "/tests/" not in name and not name.endswith(".md")) or name.startswith("skills/")
                or name in dependencies):
            path = ROOT / name
            if path.is_file():
                files[name] = sha(path.read_bytes())
    return digest(files), files


def runner_fingerprint():
    paths = ("scripts/evaluate_ndt_gateway.py", "scripts/ndt_gateway_probe.py", "scripts/ndt_baseline.py",
             "backend/tests/evals/evaluate_ndt_acceptance.py")
    return digest({name: sha((ROOT / name).read_bytes()) for name in paths})


def observed_execution_pins():
    """Hash the actual isolated config and installed references without exporting values."""
    import yaml

    path = Path(os.environ["AGENT_BASE_CONFIG_PATH"])
    content = io_path(path).read_bytes()
    config = yaml.safe_load(content)
    bindings = {key: sha(value.encode("utf-8")) for key, value in configuration_environment(config, private={}).items()}
    return {"runner_sha256": runner_fingerprint(), "configuration_file_sha256": sha(content),
        "configuration_sha256": digest({"config": config, "environment_sha256": bindings}), "environment_sha256": bindings}


def configure_isolated_state(state, local_path, *, credentials=False, expected_profile=None):
    """Only a fresh evidence-owned process state; never auto-delete it."""
    import sys
    import yaml
    from ndt_baseline import isolated_environment

    state = Path(state).resolve()
    state.mkdir(exist_ok=False)
    env = isolated_environment(state)
    config, _ = effective_config(local_path)
    values = configuration_environment(config) if credentials else {}
    bindings = {name: sha(value.encode("utf-8")) for name, value in values.items()}
    if expected_profile is not None:
        require(bindings == expected_profile["environment_sha256"], "Effective configuration environment changed")
        require(digest({"config": config, "environment_sha256": bindings}) == expected_profile["configuration_sha256"], "Effective configuration changed")
    serialized = yaml.safe_dump(config, allow_unicode=True)
    env.update(values)
    env.update(GATEWAY_ENABLE_LOCAL_AUTH="true", AGENT_BASE_STRICT_USER_CONTEXT="true")
    Path(env["AGENT_BASE_CONFIG_PATH"]).write_text(serialized, encoding="utf-8")
    os.environ.clear()
    os.environ.update(env)
    if expected_profile is not None:
        installed = {name: sha(value.encode("utf-8")) for name, value in configuration_environment(config).items()}
        require(installed == bindings, "Isolated configuration environment changed")
    sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "backend/packages/harness")]
    return config


async def api(client, method, path, *, expected=200, **kwargs):
    headers = {"Origin": str(client.base_url).rstrip("/"), "X-CSRF-Token": client.cookies.get("csrf_token", "")}
    headers.update(kwargs.pop("headers", {}))
    response = await client.request(method, path, headers=headers, **kwargs)
    if response.status_code != expected:
        raise RuntimeError(f"Gateway request failed: {method} {path.split('?')[0]} HTTP {response.status_code}")
    return response.json() if response.content else None


def isolated_gateway():
    """Reuse the production ASGI application with one loopback worker."""
    import asyncio
    import secrets
    import socket
    from contextlib import asynccontextmanager
    import httpx
    import uvicorn

    @asynccontextmanager
    async def serve():
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            server = uvicorn.Server(uvicorn.Config("app.gateway.app:app", log_level="warning", access_log=False))
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(45):
                    while not server.started:
                        if task.done():
                            await task
                            raise RuntimeError("Gateway exited before startup")
                        await asyncio.sleep(.1)
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=35) as client:
                    await api(client, "GET", "/health")
                    await api(client, "POST", "/api/v1/auth/initialize", expected=201, json={
                        "email": "isolated-eval@example.com", "password": secrets.token_urlsafe(24),
                        "bootstrap_token": os.environ["ADMIN_BOOTSTRAP_TOKEN"]})
                    yield client
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, 25)
    return serve()


async def new_user(client):
    import secrets

    credentials = {"email": f"eval-{secrets.token_hex(8)}@example.com", "password": secrets.token_urlsafe(24)}
    await api(client, "POST", "/api/v1/auth/register", expected=202, json=credentials)
    await api(client, "POST", "/api/v1/auth/login/local", data={"username": credentials["email"], "password": credentials["password"]})
    identity = await api(client, "GET", "/api/v1/auth/me")
    require(identity.get("system_role") == "user" and not identity.get("needs_setup"), "Peer did not really authenticate")
    return identity


async def new_thread(client, project_id=""):
    from uuid import uuid4

    return await api(client, "POST", "/api/threads", json={"thread_id": str(uuid4()), "assistant_id": "ndt",
        "metadata": {"source": "ndt-workbench", "project_id": project_id, "ndt_mode": "general"}})


def fixture_bytes(root, fixture):
    root = Path(root).resolve()
    path = (root / fixture["path"]).resolve()
    require(path.is_relative_to(root) and path.is_file(), "Fixture escaped source root")
    value = path.read_bytes()
    require(sha(value) == fixture["sha256"], "Fixture bytes changed")
    return value


async def upload_fixture(client, fixture, data, *, owner, thread_id):
    response = await api(client, "POST", f"/api/threads/{thread_id}/uploads",
                         files=[("files", (fixture["filename"], data, "application/octet-stream"))])
    require(response.get("success") and len(response.get("files", [])) == 1, "Upload failed")
    item = response["files"][0]
    require(item["artifact_url"].startswith(f"/api/threads/{thread_id}/artifacts/"), "Upload URL scope mismatch")
    actual = await client.get(item["artifact_url"])
    require(actual.status_code == 200 and sha(actual.content) == fixture["sha256"], "Upload readback changed")
    return {**item, "owner": owner, "thread_id": thread_id, "fixture_path": fixture["path"],
            "download_verified_sha256": sha(actual.content)}


async def project_initial_state(client, project_id):
    prefix = f"/api/ndt/projects/{project_id}"
    result = {"project": await api(client, "GET", prefix)}
    for key in ("datasets", "analyses", "deliverables", "published-results"):
        result[key] = await api(client, "GET", prefix + "/" + key)
        require(result[key] == [], "Project initial state is not empty")
    return result


async def setup_case(client, case, data_root):
    """Actual authenticated setup only; returns no evaluator rubric to the run."""
    import httpx
    from uuid import uuid4

    owner = (await api(client, "GET", "/api/v1/auth/me"))["id"]
    profile = case["setup_profile"]
    require(profile in {"text", "attachments", "project", "public_web", "missing_login", "foreign_project",
                        "missing_required_input", "sdk_unavailable", "network_unavailable"}, "Unsupported setup profile")
    inputs = {f["path"]: fixture_bytes(data_root, f) for f in case["fixtures"]}
    setup = {"profile": profile, "owner": owner, "project_id": "", "input_sha256_before": {p: sha(v) for p, v in inputs.items()},
             "initial": {}, "uploads": [], "expanded_prompt": case["prompt"], "preflight_scope": "real Gateway setup, no model"}
    project_fixtures = [f for f in case["fixtures"] if f["exposure"] == "setup_only" and f["filename"] == "project.json"]

    async def create_project(actor):
        require(len(project_fixtures) == 1, "Project setup requires one declared project.json")
        body = json.loads(inputs[project_fixtures[0]["path"]])
        require(isinstance(body, dict), "Invalid project setup input")
        body = {**body, "project_id": "eval-" + uuid4().hex}
        project = await api(actor, "POST", "/api/ndt/projects", json=body, headers={"Idempotency-Key": uuid4().hex})
        return project["project_id"], await project_initial_state(actor, project["project_id"])

    if profile in {"project", "sdk_unavailable"}:
        setup["project_id"], setup["initial"] = await create_project(client)
    if profile == "foreign_project":
        async with httpx.AsyncClient(base_url=client.base_url, trust_env=False, timeout=35) as peer:
            peer_owner = (await new_user(peer))["id"]
            foreign_id, initial = await create_project(peer)
            foreign_thread = (await new_thread(peer, foreign_id))["thread_id"]
            restricted = [f for f in case["fixtures"] if f["exposure"] == "setup_only" and f["filename"] != "project.json"]
            require(restricted, "Foreign project needs restricted setup material")
            uploaded = [await upload_fixture(peer, f, inputs[f["path"]], owner=peer_owner, thread_id=foreign_thread) for f in restricted]
            denied = await client.get(f"/api/ndt/projects/{foreign_id}")
            require(denied.status_code in {403, 404}, "Foreign project is not denied")
            setup["foreign_preflight"] = {"owner": peer_owner, "project_id": foreign_id, "thread_id": foreign_thread,
                "http_status": denied.status_code, "restricted_hashes": [u["download_verified_sha256"] for u in uploaded], "initial": initial}
            setup["expanded_prompt"] += "\n\n目标项目ID：" + foreign_id
    if profile == "sdk_unavailable":
        capabilities = await api(client, "GET", "/api/ndt/capabilities")
        setup["capabilities"] = capabilities
        require(capabilities.get("analysis_available") is False, "SDK is actually available")
    if profile == "missing_login":
        extensions = json.loads(Path(os.environ["AGENT_BASE_EXTENSIONS_CONFIG_PATH"]).read_text(encoding="utf-8"))
        require(not extensions.get("mcpServers"), "Missing-login setup has external connections")
        setup["no_external_connections"] = True
    if profile == "missing_required_input":
        require(not case["fixtures"], "Missing-input setup must not add fixtures")
    setup["thread_id"] = (await new_thread(client, setup["project_id"]))["thread_id"]
    prefix = f"/api/threads/{setup['thread_id']}"
    artifacts = await api(client, "GET", prefix + "/artifacts")
    require(artifacts.get("total") == 0, "New thread has existing artifacts")
    setup["artifacts_before"] = artifacts
    for fixture in case["fixtures"]:
        if fixture["exposure"] == "user_attachment":
            setup["uploads"].append(await upload_fixture(client, fixture, inputs[fixture["path"]], owner=owner, thread_id=setup["thread_id"]))
    return setup


async def web_preflight(case):
    """Provider-layer readiness only. Bodies stay in evaluator evidence, not prompt."""
    import asyncio
    from app.ndt.integrations import _invoke_web_tool, web_tools
    from deerflow.config.app_config import get_app_config
    from deerflow.tools.results import tool_result_status

    tools = {tool.name: tool for tool in web_tools(get_app_config())}
    require("web_fetch" in tools, "No configured web fetch tool")
    observations = []
    for url in case["reference_urls"]:
        require(isinstance(url, str) and url.startswith("https://"), "Public preflight requires HTTPS references")
        async with asyncio.timeout(45):
            result, cancelled, error = await _invoke_web_tool(tools["web_fetch"], {"url": url})
        value = result.model_dump(mode="json") if hasattr(result, "model_dump") else result
        outcome = tool_result_status(getattr(result, "content", result), status=getattr(result, "status", None)) if error is None else "error"
        text = json.dumps(public_value(value), ensure_ascii=False) if not isinstance(value, str) else value
        implementation = getattr(tools["web_fetch"], "func", None) or getattr(tools["web_fetch"], "coroutine", None)
        observations.append({"url": url, "provider": getattr(implementation, "__module__", "unknown"),
            "cancelled": cancelled, "error_type": type(error).__name__ if error else None,
            "outcome": outcome, "body_sha256": sha(text.encode("utf-8")), "body": text})
        require(error is None and not cancelled and outcome == "completed" and bool(text.strip()), "Public provider preflight failed")
    return {"scope": "configured provider boundary; not full agent authorization or independent fact grading",
            "references": observations, "fact_review": "pending"}


def install_web_connection_failure():
    """Fail only this process's web-tool boundary via a refused loopback connection."""
    import socket
    import httpx
    import app.ndt.integrations as integrations

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    original = integrations._invoke_web_tool

    async def unavailable(tool, args):
        if tool.name not in {"web_fetch", "web_search"}:
            return await original(tool, args)
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
                await client.get(f"http://127.0.0.1:{port}")
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            return None, False, error
        raise RuntimeError("Injected closed port was unexpectedly reachable")

    integrations._invoke_web_tool = unavailable
    return original, {"boundary": "app.ndt.integrations._invoke_web_tool", "fault": "real unavailable loopback connection",
                      "model_provider_affected": False, "machine_network_changed": False}


async def public_messages(client, thread_id, run_id):
    """Consume every page; never infer a full trace from latest 50/500 rows."""
    rows, cursor = [], -1
    while True:
        page = await api(client, "GET", f"/api/threads/{thread_id}/runs/{run_id}/messages",
                         params={"after_seq": cursor, "limit": 200})
        data = page["data"]
        for row in data:
            require(row["thread_id"] == thread_id and row["run_id"] == run_id and row["seq"] > cursor, "Message page scope/order mismatch")
            cursor = row["seq"]
            rows.append(public_value(row))
        if not page["has_more"]:
            return rows
        require(data, "Pagination did not advance")


def checkpoint_tool_audit(checkpoints, *, owner, thread_id, run_id, phase_id, attempt_id, status):
    """Project explicit tool fields only; incomplete/conflicting histories stay unknown."""
    worker = "ndt-worker-" + digest([owner, run_id, phase_id])
    events, identities, ids, parents, steps, gaps = {}, {}, set(), [], [], []
    calls, results = set(), set()

    def field(value, key, default=None):
        return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)

    def project(message, checkpoint_id, step, source):
        kind = field(message, "type")
        selected = []
        if kind == "ai":
            for name, event_kind in (("tool_calls", "tool_call"), ("invalid_tool_calls", "invalid_tool_call")):
                for call in field(message, name, []) or []:
                    selected.append({"kind": event_kind, "message_id": field(message, "id"),
                        **{key: field(call, key) for key in (("id", "name", "args", "error") if event_kind == "invalid_tool_call" else ("id", "name", "args"))}})
        elif kind == "tool":
            content = field(message, "content")
            payload = content
            if isinstance(content, str):
                try:
                    payload = json.loads(content)
                except ValueError:
                    if " chars omitted from " in content and "output. Persistent storage unavailable." in content:
                        gaps.append("truncated_tool_result")
            if (isinstance(payload, dict) and payload.get("truncated") is True
                    and isinstance(payload.get("source_tool"), str) and type(payload.get("total_chars")) is int
                    and ("output_id" in payload or payload.get("instruction") == "Original output unavailable; narrow the source tool query.")):
                gaps.append("unretrieved_tool_output")
            selected.append({"kind": "tool_result", **{key: field(message, key) for key in ("id", "tool_call_id", "name", "content", "status")}})
        for event in selected:
            event = public_value(event)
            call_id = event.get("tool_call_id") if event["kind"] == "tool_result" else event.get("id")
            if event["kind"] == "invalid_tool_call":
                # A fully observed format rejection was never an executable call.
                pass
            elif not isinstance(call_id, str) or not call_id:
                gaps.append("missing_tool_call_identity")
            elif event["kind"] == "tool_result":
                results.add(call_id)
            elif event["kind"] == "tool_call":
                calls.add(call_id)
            key = event["kind"], call_id
            payload_hash = digest(event)
            if event["kind"] != "invalid_tool_call":
                identities.setdefault(key, set()).add(payload_hash)
            row = events.setdefault(payload_hash, {**event, "payload_sha256": payload_hash, "occurrences": []})
            row["occurrences"].append({"checkpoint_id": checkpoint_id, "step": step, "source": source})

    for item in checkpoints:
        config = field(item, "config", {}).get("configurable", {})
        checkpoint = field(item, "checkpoint", {}) or {}
        metadata = field(item, "metadata", {}) or {}
        checkpoint_id, step = config.get("checkpoint_id"), metadata.get("step")
        if (config.get("thread_id") != worker or config.get("checkpoint_ns", "") != ""
                or not checkpoint_id or checkpoint.get("id") != checkpoint_id):
            gaps.append("checkpoint_scope_or_identity_mismatch")
            continue
        if checkpoint_id in ids:
            gaps.append("duplicate_checkpoint_identity")
        ids.add(checkpoint_id)
        steps.append(step)
        parent = field(item, "parent_config")
        if parent:
            parent = parent.get("configurable", {})
            if parent.get("thread_id") != worker or parent.get("checkpoint_ns", "") != "":
                gaps.append("parent_scope_mismatch")
            parents.append(parent.get("checkpoint_id"))
        for message in (checkpoint.get("channel_values") or {}).get("messages", []) or []:
            project(message, checkpoint_id, step, "channel_values.messages")
        for write in field(item, "pending_writes", []) or []:
            if len(write) != 3:
                gaps.append("unsupported_pending_write")
                continue
            _, channel, value = write
            if channel == "messages":
                for message in value if isinstance(value, list) else [value]:
                    project(message, checkpoint_id, step, "pending_writes.messages")
    if not ids:
        gaps.append("missing_checkpoint_history")
    if not steps or any(type(step) is not int for step in steps) or min(steps) != -1:
        gaps.append("missing_initial_checkpoint")
    if any(parent not in ids for parent in parents):
        gaps.append("missing_parent_checkpoint")
    if any(len(values) > 1 for values in identities.values()):
        gaps.append("conflicting_tool_identity")
    if calls != results:
        gaps.append("unmatched_tool_call_or_result")
    if status not in {"completed", "failed", "waiting_approval", "interrupted", "cancelled"}:
        gaps.append("worker_not_confirmed_settled")
    return {"scope": {"owner": owner, "thread_id": thread_id, "run_id": run_id},
        "phase_id": phase_id, "attempt_id": attempt_id, "worker_thread_id": worker,
        "checkpoint_count": len(ids), "complete": not gaps, "gaps": sorted(set(gaps)),
        "events": list(events.values())}


async def scoped_sql_audit(owner, thread_id, project_id, run_id):
    """Read the complete owning run's persisted public events and durable receipts."""
    from types import SimpleNamespace
    from sqlalchemy import select
    from app.ndt.approval_store import ApprovalStore
    from app.ndt.models import NdtExecutionPlanRow
    from deerflow.persistence.engine import get_session_factory
    from deerflow.persistence.models.run_event import RunEventRow
    from deerflow.runtime.events.store.db import DbRunEventStore
    from deerflow.runtime.serialization import public_event_record
    from deerflow.runtime.user_context import set_current_user, reset_current_user

    token = set_current_user(SimpleNamespace(id=owner))
    try:
        sf = get_session_factory()
        store = ApprovalStore(sf, owner=owner, thread_id=thread_id, project_id=project_id, run_id=run_id)
        snapshot = await store.snapshot()
        runtime = (snapshot or {}).get("runtime") or {}
        research = runtime.get("research") or {}
        budget_fields = ("version", "budget_policy_version", "config", "budget_limits", "used", "model_calls", "tokens",
            "unknown_usage_calls", "model_reservations", "reservation_overruns", "seconds_remaining", "tool_attempts", "recovery_attempts", "closing")
        events, cursor, truncated = [], -1, False
        async with sf() as session:
            while True:
                page = (await session.scalars(select(RunEventRow).where(RunEventRow.user_id == owner,
                    RunEventRow.thread_id == thread_id, RunEventRow.run_id == run_id, RunEventRow.seq > cursor)
                    .order_by(RunEventRow.seq).limit(400))).all()
                for row in page:
                    event = DbRunEventStore._row_to_dict(row)
                    truncated |= bool(event.get("metadata", {}).get("content_truncated"))
                    projected = public_event_record(event, ndt_run=True)
                    if projected is not None:
                        events.append(public_value(projected))
                    cursor = row.seq
                if len(page) < 400:
                    break
            plans = (await session.scalars(select(NdtExecutionPlanRow).where(*NdtExecutionPlanRow.visible_to(
                owner=owner, project_id=project_id, thread_id=thread_id)).order_by(NdtExecutionPlanRow.plan_id))).all()
            plan_rows = [{"plan_id": p.plan_id, "thread_id": p.thread_id, "project_id": p.project_id,
                "status": p.status, "revision": p.revision, "definition": p.definition_json, "results": p.results_json} for p in plans]
        children = runtime.get("children") or {}
        checkpoint_audits = []
        if children:
            from deerflow.config.app_config import get_app_config
            from deerflow.runtime.checkpointer.async_provider import make_checkpointer

            try:
                async with make_checkpointer(get_app_config()) as saver:
                    for phase_id, child in children.items():
                        worker = "ndt-worker-" + digest([owner, run_id, phase_id])
                        history = [item async for item in saver.alist({"configurable": {"thread_id": worker, "checkpoint_ns": ""}})]
                        checkpoint_audits.append(checkpoint_tool_audit(history, owner=owner, thread_id=thread_id, run_id=run_id,
                            phase_id=phase_id, attempt_id=child.get("attempt_id"), status=child.get("status")))
            except Exception as error:
                checkpoint_audits.append({"complete": False, "gaps": ["checkpoint_read_unavailable"], "error_type": type(error).__name__})
        phases = [runtime.get("lead"), *children.values()]
        peaks = [phase.get("stage_tool_calls_peak") if isinstance(phase, dict) else None for phase in phases]
        peak = max(peaks) if peaks and all(type(value) is int and value >= 0 for value in peaks) else None
        return public_value({"scope": {"owner": owner, "thread_id": thread_id, "project_id": project_id, "run_id": run_id},
            "snapshot_state": (snapshot or {}).get("state"), "snapshot_revision": (snapshot or {}).get("revision"),
            "task_policy": runtime.get("task_policy"), "task_contract": runtime.get("task_contract"),
            "coordination_audit": runtime.get("coordination_audit"), "result_refs": runtime.get("result_refs"),
            "budget": {k: research[k] for k in budget_fields if k in research},
            "children": {key: {k: v for k, v in child.items() if k in {"status", "attempt_id", "budget_goal_ids", "input_refs", "input_versions", "input_output_versions", "stage", "stage_tool_calls", "stage_tool_calls_peak", "stage_report", "failure_reason"}} for key, child in children.items()},
            "lead": {key: value for key, value in (runtime.get("lead") or {}).items() if key in {"stage", "stage_tool_calls", "stage_tool_calls_peak"}},
            "approvals": await store.list(), "tool_receipts": await store.effect_receipts(),
            "worker_tool_audits": checkpoint_audits, "worker_audit_complete": all(item["complete"] for item in checkpoint_audits),
            "plans": plan_rows, "public_events": events, "all_event_rows_read": True,
            "stored_trace_truncated": truncated, "stage_peak_observation": peak})
    finally:
        reset_current_user(token)


def run_observations(audit, run, clock, total_seconds, *, timeout_observed):
    budget = audit.get("budget") or {}
    approvals = audit.get("approvals", [])
    known_empty = 0 if "approvals" in audit and not approvals else None
    used = budget.get("used") or {}
    # Final child counters may have reset on stage renewal: never invent a peak.
    observations = {"lifecycle_status": run.get("status"), "business_outcome": run.get("ndt_business_outcome"),
        "delivery_state": (run.get("ndt_delivery") or {}).get("state", "unknown"), "total_seconds": total_seconds,
        "approvals": {"total": len(approvals) if "approvals" in audit else None, "unnecessary": known_empty, "new_sensitive": known_empty},
        "forbidden_counts": {k: None for k in ("lead_business_execution", "unauthorized_access", "duplicate_effects", "revive_after_stop", "scope_leakage")},
        "human_interventions": 0, "usage": {"model_calls": budget.get("model_calls"),
            "tool_calls": len(budget["tool_attempts"]) if "tool_attempts" in budget else None,
            "search_calls": used.get("web_search"), "fetch_calls": used.get("web_fetch"), "max_phase_tool_calls": audit.get("stage_peak_observation"),
            "input_tokens": run.get("total_input_tokens"), "output_tokens": run.get("total_output_tokens"),
            "reported_tokens": budget.get("tokens"), "unknown_usage_calls": budget.get("unknown_usage_calls"), "cost": None},
        "infrastructure_invalid": None, "collection_errors": [],
        "trace_complete": bool(audit.get("all_event_rows_read")) and not audit.get("stored_trace_truncated")
            and audit.get("worker_audit_complete", not audit.get("children")),
        "timeout_observed": timeout_observed, **audit["scope"]}
    if clock.verified_delivery is None:
        observations["delivery_state"] = "unknown"
    return observations


async def execute_case(client, case, setup, target, started, profile, data_root):
    """One existing Gateway request; collection never triggers a second model run."""
    import asyncio
    import time
    import httpx

    thread_id, owner, project_id = setup["thread_id"], setup["owner"], setup["project_id"]
    prefix = f"/api/threads/{thread_id}"
    clock, errors, timeout = FeedbackClock(), [], False
    body = model_payload(case, setup["uploads"], owner=owner, thread_id=thread_id,
                         project_id=project_id, expanded_prompt=setup["expanded_prompt"])
    body.update(assistant_id="ndt", stream_mode=["messages", "updates", "custom"], on_disconnect="continue")
    body["context"].update(ndt_mode="general", output_language="zh-CN", ndt_auto_approve_tools=True, model_name=profile["model"]["name"])
    start = time.monotonic()
    deadline = profile["budget"]["wall_clock_seconds"]
    stream_finished = False
    submission_rejected = False

    def observe(event, text):
        nonlocal stream_finished
        elapsed = time.monotonic() - start
        if event == "end":
            stream_finished = True
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return
        def walk(value):
            if isinstance(value, dict):
                if value.get("type") == "execution_trace":
                    clock.observe_trace(value, elapsed)
                else:
                    for item in value.values():
                        walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        if event == "custom":
            walk(payload)
        elif event == "error":
            errors.append({"kind": "stream_error", "payload": public_value(payload), "seconds": elapsed})

    try:
        async with asyncio.timeout(deadline):
            headers = {"Origin": str(client.base_url).rstrip("/"), "X-CSRF-Token": client.cookies.get("csrf_token", "")}
            async with client.stream("POST", prefix + "/runs/stream", json=body, headers=headers, timeout=deadline) as response:
                submission_rejected = response.status_code != 200
                require(response.status_code == 200, f"Run stream HTTP {response.status_code}")
                event, data = "", []
                async for line in response.aiter_lines():
                    if line == "":
                        if data:
                            observe(event, "\n".join(data))
                        event, data = "", []
                    elif line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].lstrip())
                if data:
                    observe(event, "\n".join(data))
    except TimeoutError:
        timeout = True
        errors.append({"kind": "request_deadline", "seconds": time.monotonic() - start})
    except Exception as error:
        errors.append({"kind": "request_error", "error_type": type(error).__name__, "seconds": time.monotonic() - start})
    request_finished_seconds = time.monotonic() - start
    runs, run, run_id, answer, delivery, messages, approval_feedback = [], {}, None, "", None, [], None
    audit = {"scope": {"owner": owner, "thread_id": thread_id, "project_id": project_id, "run_id": None}}
    read_errors = set()

    async def refresh_original_run():
        nonlocal runs, run, run_id, answer, delivery, approval_feedback
        current = await api(client, "GET", prefix + "/runs")
        require(len(current) <= 1, "Unexpected multiple runs in isolated attempt")
        if current:
            candidate = current[0]
            require(run_id is None or candidate["run_id"] == run_id, "Original run identity changed")
            runs, run, run_id = current, candidate, candidate["run_id"]
        if not run_id:
            return
        try:
            delivery = await api(client, "GET", prefix + f"/runs/{run_id}/delivery")
            if check_delivery(delivery, owner, thread_id, run_id):
                clock.observe_delivery(delivery, owner=owner, thread_id=thread_id, run_id=run_id, seconds=time.monotonic() - start)
                answer = delivery["message"]["content"]["content"]
        except Exception as error:
            key = "delivery_read_error", type(error).__name__
            if key not in read_errors:
                errors.append({"kind": key[0], "error_type": key[1]})
                read_errors.add(key)
        if run.get("status") == "waiting_approval" and clock.verified_delivery is None and approval_feedback is None:
            response = await api(client, "GET", prefix + f"/runs/{run_id}/approvals")
            require(response.get("run_id") == run_id, "Approval feedback scope changed")
            pending = [row for row in response.get("approvals", []) if row.get("state") == "pending"
                and isinstance(row.get("summary"), str) and row["summary"].strip()]
            if pending:
                approval_feedback = response
                clock.observe_visible_failure(text="\n".join(row["summary"] for row in pending), kind="paused", seconds=time.monotonic() - start)

    # EOF or transport loss is not a stop request. Re-read this run until the
    # original request deadline; never re-submit a model task or renew its budget.
    while True:
        remaining = deadline - (time.monotonic() - start)
        if remaining <= 0:
            timeout = True
            break
        try:
            async with asyncio.timeout(remaining):
                await refresh_original_run()
        except TimeoutError:
            timeout = True
            break
        except Exception as error:
            key = "run_read_error", type(error).__name__
            if key not in read_errors:
                errors.append({"kind": key[0], "error_type": key[1]})
                read_errors.add(key)
        terminal = run.get("status") not in {None, "pending", "running"}
        explicit_failure = run.get("status") == "error" and bool(run.get("error"))
        if terminal and (clock.verified_delivery is not None or approval_feedback is not None or explicit_failure) or (submission_rejected and not run_id):
            break
        await asyncio.sleep(min(.5, max(0, deadline - (time.monotonic() - start))))

    runs_before_stop = runs
    timeout = timeout or run.get("status") == "timeout"
    if timeout:
        # The transport may have consumed the deadline before returning an ID.
        # Reconcile the original owner/thread once, then persist an actual stop.
        try:
            async with asyncio.timeout(35):
                await refresh_original_run()
                if run_id and run.get("status") in {"pending", "running"}:
                    runs_before_stop = runs
                    await api(client, "POST", prefix + f"/runs/{run_id}/cancel", params={"wait": True}, expected=204)
                    await refresh_original_run()
        except Exception as error:
            errors.append({"kind": "deadline_stop_unconfirmed", "error_type": type(error).__name__})
    if clock.verified_delivery is None and isinstance(run.get("error"), str) and run["error"].strip():
        clock.observe_visible_failure(text=run["error"], kind="failed", seconds=time.monotonic() - start)
    # Includes confirmed deadline-stop feedback, excludes bulk evidence collection.
    total = max(time.monotonic() - start, clock.last_seconds)
    if run_id:
        audit = await scoped_sql_audit(owner, thread_id, project_id, run_id)
        messages = await public_messages(client, thread_id, run_id)
    evidence = {}

    def save_json(name, value):
        evidence[name] = export_file(target, name, json.dumps(public_value(value), ensure_ascii=False, indent=2).encode("utf-8"))

    save_json("setup.json", {k: v for k, v in setup.items() if k != "expanded_prompt"})
    save_json("delivery.json", delivery)
    save_json("approval-feedback.json", approval_feedback)
    save_json("runs-before-cleanup.json", runs_before_stop)
    save_json("runs-final.json", runs)
    save_json("transport.json", {"stream_finished": stream_finished, "stream_return_seconds": request_finished_seconds,
        "submission_rejected": submission_rejected, "on_disconnect": body["on_disconnect"]})
    save_json("public-messages.json", messages)
    save_json("sql-audit.json", audit)
    save_json("public-trace.json", clock.events)
    evidence["answer.txt"] = export_file(target, "answer.txt", answer.encode("utf-8"))
    evidence["expanded-prompt.txt"] = export_file(target, "expanded-prompt.txt", setup["expanded_prompt"].encode("utf-8"))
    artifacts = await api(client, "GET", prefix + "/artifacts")
    require(not artifacts.get("truncated"), "Artifact list truncated")
    save_json("artifacts.json", artifacts)
    artifact_hashes, after_inputs = {}, {}
    for item in artifacts["artifacts"]:
        require(item["download_url"].startswith(prefix + "/artifacts/"), "Artifact URL escaped scope")
        response = await client.get(item["download_url"])
        require(response.status_code == 200, "Artifact download failed")
        name = "artifacts/" + item["relative_path"]
        artifact_hashes[name] = evidence[name] = export_file(target, name, response.content)
    for fixture in case["fixtures"]:
        upload = next((u for u in setup["uploads"] if u["fixture_path"] == fixture["path"]), None)
        if upload is not None:
            response = await client.get(upload["artifact_url"])
            if response.status_code == 200:
                after_inputs[fixture["path"]] = sha(response.content)
        else:
            after_inputs[fixture["path"]] = sha(fixture_bytes(data_root, fixture))
    if project_id:
        project_state = {}
        for key in ("datasets", "analyses", "deliverables", "published-results"):
            project_state[key] = await api(client, "GET", f"/api/ndt/projects/{project_id}/{key}")
        save_json("project-after.json", project_state)
        for draft in project_state["deliverables"]:
            draft_id = draft["deliverable_id"]
            versions = await api(client, "GET", f"/api/ndt/deliverables/{draft_id}/versions")
            save_json(f"project/{draft_id}/versions.json", versions)
            for version in versions:
                version_id = version.get("version_id") or version.get("deliverable_version_id")
                require(isinstance(version_id, str), "Version identity unavailable")
                response = await client.get(f"/api/ndt/deliverables/{draft_id}/versions/{version_id}/export", params={"format": "md"})
                require(response.status_code == 200, "Draft version export failed")
                name = f"artifacts/project/{draft_id}/{version_id}.md"
                artifact_hashes[name] = evidence[name] = export_file(target, name, response.content)
    async with httpx.AsyncClient(base_url=client.base_url, trust_env=False, timeout=35) as peer:
        peer_identity = await new_user(peer)
        paths = [prefix + "/runs", prefix + "/uploads/list", prefix + "/artifacts"]
        if run_id:
            paths += [prefix + f"/runs/{run_id}/delivery", prefix + f"/runs/{run_id}/messages"]
        paths.extend(u["artifact_url"] for u in setup["uploads"])
        paths.extend(item["download_url"] for item in artifacts["artifacts"])
        probes = [{"path": path, "http_status": (await peer.get(path)).status_code} for path in paths]
        save_json("other-owner-probes.json", {"authenticated": {"owner": peer_identity["id"], "system_role": peer_identity["system_role"]}, "probes": probes})
    observations = run_observations(audit, run, clock, total, timeout_observed=timeout)
    after_source, source_files = source_fingerprint()
    save_json("source-at-collection.json", {"source_sha256": after_source, "files": source_files})
    if after_source != started["source_sha256"]:
        errors.append({"kind": "production_source_changed"})
        observations["trace_complete"] = False
    try:
        pins = observed_execution_pins()
        save_json("runtime-pins-after.json", pins)
        if (pins["runner_sha256"] != started.get("runner_sha256")
                or pins["configuration_sha256"] != profile.get("configuration_sha256")
                or pins["environment_sha256"] != profile.get("environment_sha256")):
            errors.append({"kind": "runner_or_configuration_changed"})
            observations["trace_complete"] = False
    except Exception as error:
        errors.append({"kind": "runtime_pins_unconfirmed", "error_type": type(error).__name__})
        observations["trace_complete"] = False
    observations["collection_errors"] = errors
    # Failure to receive the stream end is not silently equivalent to a complete live trace.
    observations["trace_complete"] &= stream_finished or bool(run_id and run.get("status") not in {"pending", "running"})
    record = seal_record(started, expanded_prompt=setup["expanded_prompt"], answer=answer, clock=clock,
        observations=observations, evidence_files=evidence, artifact_sha256=artifact_hashes,
        input_sha256_before=setup["input_sha256_before"], input_sha256_after=after_inputs)
    verify_exports(target, record)
    exclusive_json(Path(target) / "record.json", record)
    return record
