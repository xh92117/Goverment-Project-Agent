"""Frozen, isolated Gateway evaluation. Defaults to preparation; live runs are explicit.

Each setup check or run uses a new process and preserves its own state/evidence.
No automatic approvals, model retries by opening sessions, or evidence deletion.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys

import ndt_gateway_probe as probe

ROOT = Path(__file__).resolve().parents[1]


def load_inputs(path, split):
    sys.path.insert(0, str(ROOT / "backend/tests/evals"))
    from evaluate_ndt_acceptance import load_autonomy_inputs
    return load_autonomy_inputs(path, split=split)


def prepare(args):
    metadata, cases, frozen = load_inputs(args.dataset, args.split)
    profile = probe.configured_profile(metadata, args.config)
    fingerprint, source_files = probe.source_fingerprint()
    headers = [{"case_id": c["id"], "case_sha256": probe.digest(c), "category": c["category"],
                "group": c["group"], "setup_profile": c["setup_profile"],
                "fixture_sha256": {f["path"]: f["sha256"] for f in c["fixtures"]}} for c in cases]
    repeats = args.replicates if args.replicates is not None else (3 if args.split == "holdout" else 1)
    manifest = probe.make_manifest(args.batch_id, args.split, headers, profile,
        source_sha256=fingerprint, runner_sha256=probe.runner_fingerprint(), dataset_sha256=frozen["dataset_sha256"], replicates=repeats)
    probe.create_batch(args.output, manifest)
    probe.exclusive_json(args.output / "source-before.json", {"source_sha256": fingerprint, "files": source_files})
    print(json.dumps({"batch_id": args.batch_id, "slots": len(manifest["slots"]), "manifest_sha256": manifest["manifest_sha256"],
                      "real_model_called": False, "source_sha256": fingerprint}, ensure_ascii=False))


def pinned_inputs(args):
    manifest = json.loads((args.output / "manifest.json").read_text(encoding="utf-8"))
    probe.require(probe.digest({k: v for k, v in manifest.items() if k != "manifest_sha256"}) == manifest["manifest_sha256"], "Manifest changed")
    metadata, cases, frozen = load_inputs(args.dataset, manifest["split"])
    probe.require(frozen["dataset_sha256"] == manifest["dataset_sha256"], "Dataset changed")
    profile = probe.configured_profile(metadata, args.config)
    probe.require(profile == manifest["profile"] and probe.runner_fingerprint() == manifest["runner_sha256"], "Runner/effective configuration changed")
    probe.require(probe.source_fingerprint()[0] == manifest["source_sha256"], "Production source changed")
    selected = next((c for c in cases if c["id"] == args.case), None)
    probe.require(selected is not None, "Case outside frozen split")
    slot = next((s for s in manifest["slots"] if (s["case_id"], s["replicate"]) == (args.case, args.replicate)), None)
    probe.require(slot is not None and probe.digest(selected) == slot["case_sha256"], "Case/replicate not scheduled")
    return manifest, selected


async def child(args):
    manifest, case = pinned_inputs(args)
    live = args.command == "_run"
    if live:
        probe.require(args.live_model, "Live execution requires explicit --live-model")
        ready = args.output / "setup-checks" / args.case / str(args.replicate) / "result.json"
        readiness = json.loads(ready.read_text(encoding="utf-8")) if ready.exists() else {}
        probe.require(readiness.get("ready") is True and readiness.get("source_unchanged") is True
            and all(readiness.get(key) == manifest[key] for key in ("manifest_sha256", "source_sha256", "runner_sha256")),
            "A successful matching setup preflight is required")
        replacement = None
        if args.replacement_record:
            replacement = (json.loads(args.replacement_record.read_text(encoding="utf-8")),
                           json.loads(args.exclusion_review.read_text(encoding="utf-8")))
        target, started = probe.begin_attempt(args.output, args.case, args.replicate, replacement=replacement)
    else:
        target = args.output / "setup-checks" / args.case / str(args.replicate)
        target.mkdir(parents=True, exist_ok=False)
        started = None
    # Gateway startup resolves provider environment references even without a run.
    # Resolution stays in memory; only the explicit live branch submits a task.
    probe.configure_isolated_state(target / "state", args.config, credentials=True, expected_profile=manifest["profile"])
    result = {"case_id": args.case, "replicate": args.replicate, "ready": False,
              "live_execution_requested": live, "observed_model_calls": None,
              "configuration_sha256": manifest["configuration_sha256"], "state_retained": True,
              **{key: manifest[key] for key in ("manifest_sha256", "source_sha256", "runner_sha256")}}
    old_web = None
    try:
        async with probe.isolated_gateway() as client:
            setup = await probe.setup_case(client, case, args.dataset.parent)
            if case["setup_profile"] == "public_web":
                probe.require(args.public_network, "Public web readiness requires --public-network")
                result["web_preflight"] = await probe.web_preflight(case)
            if case["setup_profile"] == "network_unavailable":
                old_web, result["network_fault"] = probe.install_web_connection_failure()
                # Windows can report connection timeout instead of refusal.
                from app.ndt.integrations import _invoke_web_tool, web_tools
                from deerflow.config.app_config import get_app_config
                tool = next(t for t in web_tools(get_app_config()) if t.name == "web_fetch")
                _, _, error = await _invoke_web_tool(tool, {"url": "https://example.com"})
                probe.require(type(error).__name__ in {"ConnectError", "ConnectTimeout"}, "Network fault not observed")
                result["network_fault"]["observed_error_type"] = type(error).__name__
            probe.exclusive_json(target / "setup-preflight.json", setup)
            if live:
                record = await probe.execute_case(client, case, setup, target, started, manifest["profile"], args.dataset.parent)
                result.update(attempt_id=record["attempt_id"], trace_sha256=record["trace_sha256"])
                result["observed_model_calls"] = record["usage"]["model_calls"]
            else:
                result["observed_model_calls"] = 0
            result["ready"] = True
    except Exception as error:
        result["error_type"] = type(error).__name__
        # Keep the attempted slot and failure; never start a second model request.
        raise
    finally:
        if old_web is not None:
            import app.ndt.integrations as integrations
            integrations._invoke_web_tool = old_web
        after, files = probe.source_fingerprint()
        result["source_unchanged"] = after == manifest["source_sha256"]
        try:
            pins = probe.observed_execution_pins()
            probe.exclusive_json(target / "process-pins-after.json", pins)
            result["runner_unchanged"] = pins["runner_sha256"] == manifest["runner_sha256"]
            result["configuration_unchanged"] = (pins["configuration_sha256"] == manifest["configuration_sha256"]
                and pins["environment_sha256"] == manifest["profile"]["environment_sha256"])
        except Exception as error:
            result.update(runner_unchanged=False, configuration_unchanged=False, runtime_pin_error=type(error).__name__)
        result["ready"] &= result["source_unchanged"] and result["runner_unchanged"] and result["configuration_unchanged"]
        probe.exclusive_json(target / "source-after.json", {"source_sha256": after, "files": files})
        probe.exclusive_json(target / "result.json", result)
    return result


def launch(args):
    pinned_inputs(args)
    if args.command == "run":
        probe.require(args.live_model, "run requires --live-model")
    command = [sys.executable, str(Path(__file__).resolve()), "_run" if args.command == "run" else "_setup",
        "--dataset", str(args.dataset.resolve()), "--output", str(args.output.resolve()), "--config", str(args.config.resolve()),
        "--case", args.case, "--replicate", str(args.replicate)]
    for option, value in (("--live-model", args.live_model), ("--public-network", args.public_network), ("--allow-holdout", args.allow_holdout)):
        if value:
            command.append(option)
    index = 1
    if args.replacement_record:
        index = json.loads(args.replacement_record.read_text(encoding="utf-8"))["attempt_index"] + 1
        command.extend(["--replacement-record", str(args.replacement_record.resolve()), "--exclusion-review", str(args.exclusion_review.resolve())])
    log = args.output / f"{args.command}-{args.case}-{args.replicate}-attempt-{index}.log"
    with log.open("x", encoding="utf-8") as stream:
        result = subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
    probe.exclusive_json(log.with_suffix(".process.json"), {"command": command, "returncode": result.returncode})
    return result.returncode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "setup-check", "run", "_setup", "_run"], nargs="?", default="prepare")
    parser.add_argument("--dataset", type=Path, default=ROOT / "backend/tests/evals/data/ndt_autonomy_phase0.json")
    parser.add_argument("--config", type=Path, default=ROOT / "config.yaml")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--split", choices=["dev", "holdout", "external_blocked"], default="dev")
    parser.add_argument("--batch-id", default="autonomy-dev")
    parser.add_argument("--replicates", type=int, choices=[1, 2, 3])
    parser.add_argument("--case")
    parser.add_argument("--replicate", type=int, choices=[1, 2, 3], default=1)
    parser.add_argument("--allow-holdout", action="store_true")
    parser.add_argument("--live-model", action="store_true")
    parser.add_argument("--public-network", action="store_true")
    parser.add_argument("--replacement-record", type=Path)
    parser.add_argument("--exclusion-review", type=Path)
    args = parser.parse_args()
    probe.require(bool(args.replacement_record) == bool(args.exclusion_review), "Replacement needs both original record and independent exclusion review")
    probe.require(not args.replacement_record or args.command in {"run", "_run"}, "Only a live run can replace an approved pre-send infrastructure failure")
    split = args.split if args.command == "prepare" else json.loads((args.output / "manifest.json").read_text(encoding="utf-8"))["split"]
    probe.require(split != "holdout" or args.allow_holdout, "Holdout requires separate explicit --allow-holdout authorization")
    if args.command == "prepare":
        prepare(args)
        return 0
    probe.require(args.case, "Select exactly one scheduled case")
    if args.command in {"setup-check", "run"}:
        return launch(args)
    result = asyncio.run(child(args))
    print(json.dumps({key: result[key] for key in ("case_id", "replicate", "ready", "observed_model_calls", "source_unchanged")}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
