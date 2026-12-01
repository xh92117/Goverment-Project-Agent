#!/usr/bin/env python3
"""Run the offline backend release regression suite, including the P0 fixes.

This script is the single source of truth for the quick backend gate used by
local developers and CI. Keep it focused on tests that do not require optional
provider credentials, a live Kubernetes cluster, or a live LLM.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from ndt_baseline import isolated_environment

LIGHTWEIGHT_TESTS = [
    "tests/test_record_replay_gateway_env.py",
    "tests/test_sandbox_limits.py",
    "tests/test_mcp_stdio_allowlist_env.py",
    "tests/test_trace_environment.py",
    "tests/test_aio_sandbox_local_backend.py",
    "tests/test_sandbox_memory_profile_script.py",
    "tests/test_dev_entrypoint.py",
    "tests/test_gateway_runtime_cleanup.py",
    "tests/test_frontend_backend_contract.py",
    "tests/test_channel_service_env.py",
    "tests/test_agent_base_facade.py",
    "tests/test_internal_auth.py",
    "tests/test_docker_sandbox_mode_detection.py",
    "tests/test_detect_uv_extras.py",
    "tests/test_ndt_baseline.py",
    # Vendor-independent catalog and expert SOP lookup, with no installed adapter.
    "tests/test_ndt_software.py::test_multiple_packages_share_contract_without_enabling_execution",
    "tests/test_ndt_software.py::test_expert_loads_selected_sop_and_records_version",
    "tests/test_ndt_software.py::test_selected_adapters_share_the_project_queue",
    "tests/test_ndt_software.py::test_electric_pole_legacy_package_resolves_by_original_hash",
    "tests/test_ndt_software.py::test_queued_electric_pole_job_keeps_legacy_recipe_and_output",
    "tests/test_ndt_snapshot_content.py",
    "tests/test_ndt_standards_corpus_publication.py",
    "tests/test_ndt_standards_corpus_api.py",
    "tests/test_ndt_evidence_status.py",
    # Request admission, compression, diagnostics and versioned configuration.
    "tests/test_ndt_model_admission_budget.py",
    "tests/test_runtime_diagnostics.py",
    "tests/test_runtime_diagnostics_sqlite.py",
    "tests/test_runtime_diagnostics_history.py",
    "tests/test_gateway_lifespan_shutdown.py",
    "tests/test_gateway_run_drain_shutdown.py",
    "tests/test_config_release.py",
    "tests/test_config_version.py",
    "tests/test_ndt_adaptive_research.py",
    "tests/test_ndt_phase_approvals.py",
    "tests/test_ndt_delivery_recovery.py",
    "tests/test_ndt_result_references.py",
    "tests/test_ndt_report_validation.py",
    "tests/test_ndt_report_recovery.py",
    "tests/test_ndt_report_preflight.py",
    "tests/test_ndt_report_wording.py",
    "tests/test_ndt_report_semantics.py",
    # Preserve queued-call cancellation and untrusted tool/version safeguards.
    "tests/test_ndt_tool_management_authorization_fix.py",
    "tests/test_ndt_aio_version_fix.py",
    "tests/test_ndt_approval_execution_guards.py",
    # Keep offline model construction and the shared JSON/text contracts reproducible.
    "tests/test_ndt_runtime.py",
    "tests/test_ndt_json_hash_compat.py",
    "tests/test_knowledge_model_response.py",
    # Report known timeout/cancellation usage beyond the visible history window.
    "tests/test_thread_token_usage.py",
    "tests/test_ndt_paused_usage_fix.py",
    "tests/test_ndt_model_usage_attribution.py",
    "tests/test_thread_token_usage_retention.py",
    "tests/test_ndt_memory_model_limits.py",
    "tests/test_ndt_research_retry.py",
    "tests/test_summarization_middleware.py",
    "tests/test_ndt_context_compression.py",
    "tests/test_ndt_context_budget_regression.py",
    "tests/test_stream_bridge.py",
    "tests/test_run_repository.py",
    "tests/test_tool_call_budget_middleware.py",
    "tests/test_harness_boundary.py",
    # Crash recovery, cross-worker delegation reuse and SQLite writer pressure.
    "tests/test_run_manager.py",
    "tests/test_run_sqlite_contention.py",
    "tests/test_gateway_run_recovery.py",
    "tests/test_ndt_auto_delegation.py",
    "tests/test_ndt_action_recovery.py",
    "tests/test_ndt_orchestration.py",
    "tests/test_ndt_standalone.py",
    "tests/test_ndt_cold_recall.py",
    "tests/test_ndt_embedding_stability.py",
    "tests/test_ndt_execution_plan.py",
    "tests/test_ndt_stage7.py",
    # Keep the complete October 12 P0 regression set in the clone/CI gate.
    "tests/test_subagent_executor.py",
    "tests/test_ndt_delegation_cleanup_grace.py",
    "tests/test_ndt_queue_timing.py",
    "tests/test_ndt_tool_logic_review_local.py",
    "tests/test_ndt_review_20260917.py",
    "tests/test_audit_20260923_fixes.py",
    "tests/test_auth_errors.py",
    "tests/test_auth_middleware.py",
    # Authentication callers and shared credential checks changed on October 13.
    "tests/test_auth.py",
    "tests/test_auth_account_privacy.py",
    "tests/test_csrf_middleware.py",
    "tests/test_channels.py",
    "tests/test_channel_file_attachments.py",
    # October 13 upload and public-reader security regressions.
    "tests/test_uploads_router.py",
    "tests/test_uploads_manager.py",
    "tests/test_uploads_security.py",
    "tests/test_file_conversion.py",
    "tests/test_client.py",
    "tests/test_paths_user_isolation.py",
    "tests/test_web_reader_boundary.py",
    "tests/test_jina_client.py",
    "tests/test_simple_web_tools.py",
    "tests/test_ndt_reader_resilience.py",
    "tests/test_ndt_web_response_limits.py",
    "tests/test_agent_reach_tools.py",
    "tests/test_hybrid_search_tools.py",
    "tests/test_gateway_services.py",
    "tests/test_auth_type_system.py",
    "tests/test_gateway_config.py",
    "tests/test_initialize_admin.py",
    "tests/test_model_config.py",
    "tests/test_aio_sandbox_provider.py",
    "tests/test_settings_pdf_parser.py",
    "tests/test_windows_start_batch.py",
    "tests/test_provisioner_kubeconfig.py",
    "tests/test_provisioner_pvc_volumes.py",
    "tests/test_server_deployment_security.py",
    # Deployment readiness, stable credentials and inherited long-request timeouts.
    "tests/test_server_readiness.py",
    "tests/test_server_secret_preflight.py",
    "tests/test_proxy_timeouts.py",
    # Checkpoint delivery and idempotent attribution of subagent token usage.
    "tests/test_task_tool_core_logic.py",
    "tests/test_token_usage_middleware.py",
    "tests/test_subagent_usage_cache.py",
    "tests/test_subagent_usage_delivery.py",
]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--junitxml", type=Path, help="Keep the test result XML for CI artifacts or clone comparisons")
    args = parser.parse_args()
    project_root = Path(__file__).resolve().parents[1]
    backend_dir = project_root / "backend"
    uv = shutil.which("uv")
    if uv is None:
        parser.error("uv is required; install the version documented in README.md")
    with tempfile.TemporaryDirectory(prefix="ndt-ci-backend-") as temporary:
        state = Path(temporary)
        env = isolated_environment(state)
        env["CI"] = "true"
        env["GATEWAY_ENABLE_LOCAL_AUTH"] = "false"
        if os.name == "nt":
            git_shell = Path("C:/Program Files/Git/usr/bin")
            if (git_shell / "sh.exe").is_file():
                env["PATH"] = str(git_shell) + os.pathsep + env["PATH"]
        report = args.junitxml.resolve() if args.junitxml else state / "pytest.xml"
        report.parent.mkdir(parents=True, exist_ok=True)
        command = [uv, "run", "--python", "3.12", "--locked", "--all-packages"]
        for extra in ("mcp", "documents", "search", "channels", "acp", "sandbox-kubernetes"):
            command.extend(["--extra", extra])
        command.extend(["python", "-m", "pytest", *LIGHTWEIGHT_TESTS, "-q", "--tb=short", f"--junitxml={report}"])
        print(f"Running {len(LIGHTWEIGHT_TESTS)} offline backend regression selections with disposable state", flush=True)
        status = subprocess.call(command, cwd=backend_dir, env=env)
        if status:
            return status
        results = list(ET.parse(report).getroot().iter("testcase"))
        skipped = [case for case in results if case.find("skipped") is not None]
        if not results or skipped:
            print(f"Backend gate requires executed checks with zero skips; checks={len(results)}, skips={len(skipped)}", file=sys.stderr)
            return 1
        print(f"PASS backend gate: {len(results)} checks, zero skipped; no model credentials or customer configuration", flush=True)
        return 0


if __name__ == "__main__":
    sys.exit(main())
