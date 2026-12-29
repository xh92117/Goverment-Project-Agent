"""Stage renewal must follow receipted blockers, including after approval waits."""
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool
from test_ndt_phase_approvals import setup

from app.ndt.approval_review import recovery_context
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
from app.ndt.research import ResearchRun
from app.ndt.web_access import LeadWebAccess


async def web_child(control, failure, *, include_fetch=False):
    child = await control.child(key="reader", assignment="Verify public facts", tools=["web_search", "web_fetch"],
                                review_scope={"task": "Verify public facts", "user_goal_ids": ["g1"]})
    control.research = ResearchRun(control.app_config.subagents.research)

    def search(query: str):
        if failure == "no_results":
            return {"status": "no_results", "reason_code": "no_results", "results": []}
        return {"status": "error", "code": "search_failed", "reason_code": failure,
                "error": "Provider failure", "results": []}

    tools = [StructuredTool.from_function(search, name="web_search", description="Search")]
    if include_fetch:
        def fetch(url: str):
            return {"status": "ok", "content": "Example page"}

        tools.append(StructuredTool.from_function(fetch, name="web_fetch", description="Read a page"))
    access = LeadWebAccess(tools, control.research,
                          owner=control.store.owner, thread_id=control.store.thread_id, project_id="", approval_runtime=control,
                          actor="expert:" + child.phase_id, state=child.info, assignment="Verify public facts")
    await access.call("web_search", {"query": "public facts"})
    child.batch = access.batch
    return child


@pytest.mark.asyncio
async def test_verified_blockers_return_to_lead_without_an_approval(tmp_path):
    seen = {}
    for kind in ("provider_timeout", "provider_permission_denied", "no_results"):
        path = tmp_path / kind
        path.mkdir()
        engine, store, control = await setup(path)
        try:
            child = await web_child(control, kind)
            child.info["batch"] = child.batch.export_state()
            recovery = recovery_context(control, child.info, {"operation": "stage_continue", "reason_code": "no_result"}, batch=child.batch)
            assert recovery["reason_code"] == kind and recovery["goal_ids"] == ["g1"]
            assert recovery["attempts"][0]["operation"] == "web_search"
            assert "reported_error" not in str(recovery)
            result = await ApprovalMiddleware(control, child=child).loop_checkpoint("Repeated tool calls")
            assert result.additional_kwargs["stage_blocked"]
            assert not control.approvals and not control.lead_model.captured
            assert kind in control.state["lead_feedback"][child.info["returned_to_lead"]]["feedback"]
            seen[kind] = recovery
        finally:
            await engine.dispose()
    assert len({json.dumps(row, sort_keys=True) for row in seen.values()}) == 3


@pytest.mark.parametrize("source", ["web", "knowledge"])
@pytest.mark.asyncio
async def test_receipted_empty_search_still_blocks_loop_renewal(tmp_path, source):
    engine, store, control = await setup(tmp_path)
    try:
        if source == "web":
            child = await web_child(control, "no_results")
        else:
            child = await control.child(key="reader", assignment="Read source", tools=["search_public_standards"])
            child.info["knowledge_queries"] = {"empty": {"operation": "search_public_standards", "outcome": "empty",
                "empty": True, "candidates": [], "source_statuses": {"library": {"status": "empty"}}}}
        choice = await ApprovalMiddleware(control, child=child)._stage_request("no_result")
        assert choice == "return_to_lead"
        assert not control.approvals
        assert child.info["stage"] == 1 and child.info["returned_to_lead"]
    finally:
        await engine.dispose()


@pytest.mark.parametrize("blocker", ["permission", "binding", "source", "unknown_web"])
@pytest.mark.asyncio
async def test_approval_cannot_reset_unchanged_blocker_or_cumulative_usage(tmp_path, blocker):
    engine, store, control = await setup(tmp_path)
    try:
        child = (await web_child(control, "no_results") if blocker == "unknown_web" else
                 await control.child(key="reader", assignment="Read source", tools=["read_public_standard"]))
        child.info.update(model_calls=4, stage_tool_calls=3, tool_calls=9)
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        # The blocker can be discovered while the original proposal waits for consent.
        if blocker == "permission":
            child.info["permission_denials"] = {"call": {"operation": "read_public_standard", "error_code": "permission_denied"}}
        elif blocker == "binding":
            child.info["stage_report"] = {"knowledge_binding_status": "failed", "remaining": ["Bind original source"]}
        elif blocker == "source":
            child.info["knowledge_queries"] = {"query": {"operation": "search_public_standards", "candidates": [],
                "outcome": "empty", "source_statuses": {"corpus": {"status": "not_configured"}}}}
        else:
            child.batch.task.searches[-1].update(status="error", reason_code="provider_failed")
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        approved = await store.get(row["approval_id"])
        approved["proposal"]["arguments"].pop("recovery", None)  # Old persisted proposals must also recheck live state.
        await control.apply_stage(approved, "phase", child)
        assert child.info["stage"] == 1 and child.info["model_calls"] == 4 and child.info["stage_tool_calls"] == 3
        assert child.info["tool_calls"] == 9 and child.info["returned_to_lead"]
        assert not child.info.get("applied_stage_approvals")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_budget_only_renewal_is_idempotent_and_keeps_request_usage(tmp_path):
    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="reader", assignment="Read source", tools=["read_public_standard"])
        child.info.update(model_calls=4, stage_tool_calls=3, tool_calls=9)
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        assert row["proposal"]["arguments"]["recovery"]["can_continue"] is True
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        approved = await store.get(row["approval_id"])
        await control.apply_stage(approved, "phase", child)
        child.info["stage_tool_calls"] = 1
        await control.apply_stage(approved, "phase", child)
        assert child.info["stage"] == 2 and child.info["stage_tool_calls"] == 1 and child.info["tool_calls"] == 9
    finally:
        await engine.dispose()


@pytest.mark.parametrize("change", ["stage", "goal", "tools"])
@pytest.mark.asyncio
async def test_stage_renewal_rejects_changed_scope(tmp_path, change):
    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="reader", assignment="Read source", tools=["read_public_standard"])
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        approved = await store.get(row["approval_id"])
        if change == "stage":
            child.info["stage"] = 3
        elif change == "goal":
            child.info["review_scope"]["task"] = "Different source"
        else:
            child.info["tools"].append("web_search")
        before = child.info["stage"]
        await control.apply_stage(approved, "phase", child)
        assert child.info["stage"] == before and child.info["returned_to_lead"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_expired_provider_cooldown_can_renew_without_erasing_evidence_or_usage(tmp_path):
    engine, store, control = await setup(tmp_path)
    try:
        child = await web_child(control, "provider_timeout")
        child.batch.task.searches[-1]["provider_failed_at"] = time.time() - 61
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        assert row["proposal"]["arguments"]["recovery"]["can_continue"] is True
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        approved = await store.get(row["approval_id"])
        await control.apply_stage(approved, "phase", child)
        assert child.info["stage"] == 2 and control.research.used["web_search"] == 1
        assert child.batch.task.searches and not child.info.get("returned_to_lead")
    finally:
        await engine.dispose()


@pytest.mark.parametrize("capacity_lost_while_waiting", [False, True])
@pytest.mark.asyncio
async def test_web_capacity_must_fit_before_proposal_and_at_application(tmp_path, capacity_lost_while_waiting):
    engine, store, control = await setup(tmp_path)
    try:
        child = await web_child(control, "no_results")
        child.batch.close()
        middleware = ApprovalMiddleware(control, child=child)
        if capacity_lost_while_waiting:
            row = await middleware._stage_proposal("phase_budget")
            await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        for tool, limit in control.research.limits.items():
            control.research.used[tool] = limit
        snapshot = control.research.snapshot()
        if capacity_lost_while_waiting:
            assert await control.apply_stage(await store.get(row["approval_id"]), "phase", child) is False
        else:
            assert await middleware._stage_request("phase_budget") == "return_to_lead"
            assert not control.approvals
        assert child.info["stage"] == 1 and not child.info.get("applied_stage_approvals")
        assert "web_batch_unavailable" in control.state["lead_feedback"][child.info["returned_to_lead"]]["feedback"]
        assert control.research.used == snapshot["used"] and control.research.reserved == snapshot["reserved"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_approval_cannot_spend_fetch_quota_on_queued_search(tmp_path):
    engine, store, control = await setup(tmp_path)
    try:
        child = await web_child(control, "no_results", include_fetch=True)
        child.batch.close()
        control.research.used["web_search"] = control.research.limits["web_search"]
        assert control.research.available(child.batch.task, "web_fetch") > 0
        choice = await ApprovalMiddleware(control, child=child)._stage_request(
            "phase_budget", tool_call_ids=["queued"], queued_calls=[
                {"id": "queued", "operation": "web_search", "signature": "search-signature", "targets": []},
            ],
        )
        assert choice == "return_to_lead" and not control.approvals
        assert child.info["stage"] == 1
    finally:
        await engine.dispose()


@pytest.mark.parametrize("resolved", ["mixed_sources", "source_replaced", "permission_success", "web_success"])
@pytest.mark.asyncio
async def test_current_success_and_optional_unconfigured_sources_do_not_hold_old_blockers(tmp_path, resolved):
    engine, store, control = await setup(tmp_path)
    try:
        child = (await web_child(control, "provider_timeout") if resolved == "web_success" else
                 await control.child(key="reader", assignment="Read source", tools=["read_public_standard"]))
        if resolved in {"mixed_sources", "source_replaced"}:
            child.info["knowledge_queries"] = {"old": {"operation": "search_public_standards", "outcome": "empty", "candidates": [],
                "source_statuses": {"corpus": {"status": "not_configured"}}},
                "current": {"operation": "search_public_standards", "outcome": "empty", "candidates": [],
                "source_statuses": {"library": {"status": "empty"}, "corpus": {"status": "not_configured"}}}}
            if resolved == "source_replaced":
                child.info["knowledge_queries"]["current"].update(outcome="succeeded", candidates=["new-source"])
        elif resolved == "permission_success":
            child.info["permission_denials"] = {"old": {"operation": "read_public_standard", "error_code": "permission_denied"}}
            call = {"name": "read_public_standard", "id": "now", "args": {}}
            ApprovalMiddleware(control, child=child)._record_success("now", call,
                ToolMessage(content=json.dumps({"status": "ok", "content": "Current source is readable"}), tool_call_id="now"))
        else:
            child.batch.task.searches.append({"status": "completed", "query": "new", "result_count": 1})
            child.batch.task.approved_urls.add("https://example.com/current")
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        assert row["proposal"]["arguments"]["recovery"]["can_continue"] is True
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        await control.apply_stage(await store.get(row["approval_id"]), "phase", child)
        assert child.info["stage"] == 2 and not child.info.get("returned_to_lead")
    finally:
        await engine.dispose()


@pytest.mark.parametrize("standalone", [False, True])
@pytest.mark.parametrize("revoked", [False, True])
@pytest.mark.asyncio
async def test_current_evidence_is_revalidated_before_project_or_standalone_counters_reset(tmp_path, standalone, revoked):
    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="reader", assignment="Read source", tools=["read_public_standard"])
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        operations = SimpleNamespace(revalidate_evidence=AsyncMock(side_effect=PermissionError("revoked") if revoked else None))
        if standalone:
            control.review_operations = operations
            assert child.operations is None
        else:
            child.operations = operations
        applied = await control.apply_stage(await store.get(row["approval_id"]), "phase", child)
        assert applied is not revoked
        assert child.info["stage"] == (1 if revoked else 2)
        assert bool(child.info.get("returned_to_lead")) is revoked
        operations.revalidate_evidence.assert_awaited_once()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("missing", ["policy_hash", "phase_id", "tools"])
@pytest.mark.asyncio
async def test_incomplete_legacy_authority_is_returned_with_an_explicit_reason(tmp_path, missing):
    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="reader", assignment="Read source", tools=["read_public_standard"])
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        approved = await store.get(row["approval_id"])
        approved["proposal"]["binding"].pop(missing)
        assert await control.apply_stage(approved, "phase", child) is False
        assert child.info["stage"] == 1
        assert "缺少当前范围绑定" in control.state["lead_feedback"][row["approval_id"]]["feedback"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_new_empty_query_clears_role_denial_but_replayed_receipt_does_not(tmp_path):
    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="reader", assignment="Search source", tools=["search_public_standards"])
        middleware = ApprovalMiddleware(control, child=child)
        child.info["permission_denials"] = {"old": {"operation": "search_public_standards", "error_code": "permission_denied"}}
        call = {"name": "search_public_standards", "id": "empty", "args": {"search_request": {"query": "source"}}}
        result = ToolMessage(content=json.dumps({"status": "no_results", "results": []}), tool_call_id="empty")
        middleware._record_success("empty", call, result)
        assert not child.info["permission_denials"]
        child.info["permission_denials"]["later"] = {"operation": "search_public_standards", "error_code": "permission_denied"}
        middleware._record_success("empty", call, result)
        assert "later" in child.info["permission_denials"]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_restarted_approved_tool_is_not_executed_after_recovery_is_denied(tmp_path):
    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="reader", assignment="Read source", tools=["read_public_standard"])
        row = await ApprovalMiddleware(control, child=child)._stage_proposal("phase_budget")
        child.info["stage_approval_id"] = row["approval_id"]
        child.info["permission_denials"] = {"failed": {"operation": "read_public_standard", "error_code": "permission_denied"}}
        await control.persist()
        await store.decide(row["approval_id"], revision=row["revision"], option_id="phase", idempotency_key="allow")
        saved = await store.snapshot()
        restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
        await restored.initialize()
        resumed = await restored.child(key="reader", assignment="Read source", tools=["read_public_standard"])
        request = SimpleNamespace(tool_call={"name": "read_public_standard", "id": "next", "args": {}},
                                  state={"messages": []}, tool=None)
        handler = AsyncMock(return_value=ToolMessage(content="should not execute", tool_call_id="next"))
        result = await ApprovalMiddleware(restored, child=resumed).awrap_tool_call(request, handler)
        assert result.status == "error" and resumed.info["stage"] == 1
        handler.assert_not_awaited()
        assert resumed.info["returned_to_lead"]
    finally:
        await engine.dispose()
