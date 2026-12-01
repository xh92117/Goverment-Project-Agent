"""Saved plan handoffs recheck live knowledge access before reuse."""

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from test_ndt_execution_plan import accepted_delivery
from test_ndt_knowledge_handoff import original
from test_ndt_library import library as library
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approvals import current_approval_runtime, current_tool_execution_id
from app.ndt.kb.handoff import KnowledgeHandoffStore
from app.ndt.kb.library_schemas import Permissions, PolicyPatch
from app.ndt.kb.schemas import EvidenceRead
from app.ndt.models import NdtExecutionPlanRow
from app.ndt.planning import PlanConflictError, PlanStore, execute_persisted_plan
from app.ndt.tools import PlanInput, PlanNode


async def saved_plan(ndt, packet, *, source_state="review_required", finished=False, legacy_ref=None, independent=False):
    origin = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    continuation = PlanStore(ndt.sf, owner=ndt.owner, thread_id="next-thread", project_id=ndt.project_id)
    nodes = [PlanNode(node_id="source", worker="temporary", role="reader", task="Review the saved knowledge summary")]
    if not finished:
        nodes.append(PlanNode(node_id="follow", worker="temporary", role="writer", task="Use the reviewed summary",
                              depends_on=[] if independent else ["source"]))
    if independent:
        nodes.append(PlanNode(node_id="accepted", worker="temporary", role="writer", task="Unrelated accepted result"))
    record = await origin.create(nodes)
    answer = "仅在规定条件下采用 1.5 mm。"
    data = accepted_delivery(answer)
    if packet is not None:
        data["knowledge_evidence"] = packet
    if legacy_ref is not None:
        data["delegation_receipt"]["actions"] = [{"state": "succeeded", "operation": "evidence", "output_refs": {"evidence": [legacy_ref]}}]
    results = [{"node_id": "source", "worker": "temporary", "state": source_state, "reason": "lead_review_required",
                "answer_sha256": hashlib.sha256(answer.encode()).hexdigest(), "attempts": [{"attempt": 1}], "data": data}]
    if not finished:
        results.append({"node_id": "follow", "state": "blocked", "reason": "dependency_not_accepted", "attempts": [], "data": None})
    if independent:
        results.append({"node_id": "accepted", "state": "completed", "attempts": [], "data": accepted_delivery("Unrelated retained result")})
    await origin.save(record.plan_id, expected_revision=record.revision,
                      status="completed" if finished else "review_required" if source_state == "review_required" else "blocked", results=results)
    return origin, continuation, await origin.read(record.plan_id)


def source_packet(ndt, library):
    ref = original(library)[0]
    handoffs = KnowledgeHandoffStore(library.owner, ndt.thread_id, ndt.project_id)
    return ref, handoffs.create([EvidenceRead(reference=ref, purpose="external_model")])


def revoke(library, ref):
    library.policy(ref["document_id"], PolicyPatch(permissions=Permissions(authorization_source="revoked", external_model=False),
                                                expected_version=1), "revoke-plan-source")


@pytest.mark.parametrize("change", ["revoked", "content_changed"])
def test_inspect_rechecks_knowledge_before_exposing_text_or_advancing_reads(ndt, library, monkeypatch, change):
    ref, packet = source_packet(ndt, library)

    async def run():
        _, continuation, before = await saved_plan(ndt, packet)
        if change == "revoked":
            revoke(library, ref)
        else:
            from app.ndt.kb import retrieval
            read = retrieval.read_evidence_batch

            def changed(*args, **kwargs):
                sources = copy.deepcopy(read(*args, **kwargs))
                sources[0]["content"] += " 已变化的原文。"
                return sources

            monkeypatch.setattr(retrieval, "read_evidence_batch", changed)
        with pytest.raises(PlanConflictError, match="knowledge sources"):
            await continuation.inspect(before.plan_id, node_id="source")
        after = await continuation.read(before.plan_id)
        assert after.revision == before.revision
        assert after.delivery_reads == before.delivery_reads
        assert after.results == before.results

    asyncio.run(run())


@pytest.mark.parametrize("revoked", [False, True])
def test_legacy_evidence_references_keep_current_permission_checks(ndt, library, revoked):
    ref = original(library)[0]

    async def run():
        _, continuation, before = await saved_plan(ndt, None, legacy_ref=ref)
        if revoked:
            revoke(library, ref)
            with pytest.raises(PlanConflictError, match="knowledge sources"):
                await continuation.inspect(before.plan_id, node_id="source")
            assert (await continuation.read(before.plan_id)).revision == before.revision
        else:
            page = await continuation.inspect(before.plan_id, node_id="source")
            assert "1.5 mm" in page["selected_node"]["result"]["data"]["answer"]

    asyncio.run(run())


@pytest.mark.parametrize("source_state", ["review_required", "completed"])
def test_resume_cannot_release_saved_upstream_after_permission_revocation(ndt, library, source_state):
    ref, packet = source_packet(ndt, library)

    async def run():
        _, continuation, created = await saved_plan(ndt, packet, source_state=source_state)
        if source_state == "review_required":
            await continuation.inspect(created.plan_id, node_id="source")
        before = await continuation.read(created.plan_id)
        revoke(library, ref)
        reviews = [{"node_id": "source", "answer_sha256": before.results[0]["answer_sha256"],
                    "note": "Reviewed the original summary and source scope"}] if source_state == "review_required" else []
        action = PlanInput(operation="plan", resume_plan_id=before.plan_id, expected_revision=before.revision, reviewed_nodes=reviews)
        dispatch = AsyncMock(side_effect=AssertionError("Revoked source reached a dependent worker"))
        with pytest.raises(PlanConflictError, match="knowledge sources"):
            await execute_persisted_plan(action, store=continuation, execute_action=dispatch, node_factory=PlanNode.model_validate)
        dispatch.assert_not_awaited()
        after = await continuation.read(before.plan_id)
        assert after.revision == before.revision and after.status == before.status
        assert after.delivery_reads == before.delivery_reads and after.results == before.results

    asyncio.run(run())


def test_valid_saved_sources_allow_scoped_preview_and_dependent_delivery(ndt, library):
    _, packet = source_packet(ndt, library)

    async def run():
        _, continuation, before = await saved_plan(ndt, packet)
        page = await continuation.inspect(before.plan_id, node_id="source")
        source = page["selected_node"]["result"]
        assert source["data"]["answer"] == "仅在规定条件下采用 1.5 mm。"
        dispatch = AsyncMock(return_value={"state": "succeeded", "data": accepted_delivery("已交接有效来源。")})
        action = PlanInput(operation="plan", resume_plan_id=before.plan_id, expected_revision=page["revision"], reviewed_nodes=[{
            "node_id": "source", "answer_sha256": source["answer_sha256"], "note": "Reviewed original knowledge and task scope",
        }])
        result = await execute_persisted_plan(action, store=continuation, execute_action=dispatch, node_factory=PlanNode.model_validate)
        assert result["status"] == "completed"
        assert result["resumed_nodes"] == ["follow"]
        assert "1.5 mm" in dispatch.await_args.args[0]["task"]
        assert packet["status"] == "available"

    asyncio.run(run())


@pytest.mark.parametrize("storage", ["packet", "legacy", "top_only"])
def test_retained_failed_branch_hides_revoked_text_without_blocking_independent_work(ndt, library, storage):
    ref, packet = source_packet(ndt, library)

    async def run():
        origin, continuation, before = await saved_plan(ndt, packet if storage == "packet" else None, source_state="failed",
                                                       legacy_ref=ref if storage == "legacy" else None, independent=True)
        async with ndt.sf() as session:
            row = await session.get(NdtExecutionPlanRow, before.plan_id)
            saved = copy.deepcopy(row.results_json)
            saved["nodes"][0]["delegation_receipt"] = {"execution_status": "completed", "actions": [{
                "state": "succeeded", "operation": "evidence", "output_refs": {"evidence": [ref],
                    "material": {"restricted_body": "SECRET_SOURCE"}, "evidence_statuses": {"previous": "active"},
                    "effect_status": "not_started", "deliverable_id": "saved-artifact"},
            }]}
            if storage == "top_only":
                saved["nodes"][0].pop("data")
            await session.execute(update(NdtExecutionPlanRow).where(NdtExecutionPlanRow.plan_id == before.plan_id).values(results_json=saved))
            await session.commit()
        revoke(library, ref)
        dispatch = AsyncMock(return_value={"state": "succeeded", "data": accepted_delivery("Fresh independent result")})
        action = PlanInput(operation="plan", resume_plan_id=before.plan_id, expected_revision=before.revision, retry_nodes=["follow"])
        result = await execute_persisted_plan(action, store=continuation, execute_action=dispatch, node_factory=PlanNode.model_validate)
        rows = {row["node_id"]: row for row in result["nodes"]}
        assert result["resumed_nodes"] == ["follow"]
        assert rows["follow"]["state"] == rows["accepted"]["state"] == "completed"
        assert "1.5 mm" not in json.dumps(result, ensure_ascii=False)
        if storage == "top_only":
            assert "data" not in rows["source"]
        else:
            assert rows["source"]["data"]["knowledge_delivery_blocked"]
            assert rows["source"]["data"]["delegation_receipt"]["execution_status"] == "completed"
        refs = rows["source"]["delegation_receipt"]["actions"][0]["output_refs"]
        assert refs == {"effect_status": "not_started", "deliverable_id": "saved-artifact"}
        assert "SECRET_SOURCE" not in json.dumps(result)
        audit = (await origin.read(before.plan_id)).results[0]
        assert audit["delegation_receipt"]["actions"][0]["output_refs"]["material"] == {"restricted_body": "SECRET_SOURCE"}

    asyncio.run(run())


def test_explicit_retry_can_replace_a_failed_stale_source(ndt, library):
    ref, packet = source_packet(ndt, library)

    async def run():
        _, continuation, before = await saved_plan(ndt, packet, source_state="failed")
        revoke(library, ref)
        dispatch = AsyncMock(return_value={"state": "succeeded", "data": accepted_delivery("Fresh authorized result")})
        action = PlanInput(operation="plan", resume_plan_id=before.plan_id, expected_revision=before.revision, retry_nodes=["source"])
        result = await execute_persisted_plan(action, store=continuation, execute_action=dispatch, node_factory=PlanNode.model_validate)
        assert result["status"] == "completed" and dispatch.await_count == 2
        assert all("1.5 mm" not in call.args[0]["task"] for call in dispatch.await_args_list)

    asyncio.run(run())


def test_completed_exact_replay_revalidates_saved_knowledge(ndt, library):
    ref, packet = source_packet(ndt, library)

    async def run():
        _, continuation, before = await saved_plan(ndt, packet, source_state="completed", finished=True)
        control = SimpleNamespace(state={"plans": {"original-call": before.plan_id}})
        runtime_token = current_approval_runtime.set(control)
        call_token = current_tool_execution_id.set("original-call")
        try:
            revoke(library, ref)
            dispatch = AsyncMock(side_effect=AssertionError("Completed replay must not dispatch"))
            action = PlanInput(operation="plan", resume_plan_id=before.plan_id, expected_revision=before.revision)
            with pytest.raises(PlanConflictError, match="knowledge sources"):
                await execute_persisted_plan(action, store=continuation, execute_action=dispatch, node_factory=PlanNode.model_validate)
            dispatch.assert_not_awaited()
            after = await continuation.read(before.plan_id)
            assert after.revision == before.revision and after.results == before.results
        finally:
            current_tool_execution_id.reset(call_token)
            current_approval_runtime.reset(runtime_token)

    asyncio.run(run())
