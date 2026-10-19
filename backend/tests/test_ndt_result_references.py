"""Wrong result namespaces must not create drafts or unknown-effect approvals."""

import asyncio
import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_ndt_action_recovery import execute_call
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approvals import ApprovalMiddleware, checkpoint_resume_input
from app.ndt.models import (
    NdtActionRow,
    NdtAnalysisResultRow,
    NdtDeliverableRow,
    NdtDeliverableVersionAnalysisResultRow,
    NdtDeliverableVersionPublishedResultRow,
    NdtDeliverableVersionRow,
    NdtIdempotencyRecordRow,
    NdtPublishedAnalysisResultRow,
)
from app.ndt.repositories import NdtRepository


async def seed_results(ndt, *, owner="owner-a", project="ndt-project", accepted=True):
    repository = NdtRepository(ndt.sf)
    if await repository.get_project_profile(owner, project) is None:
        await repository.create_project_profile(owner, project, project_type="ndt-impact-echo", metadata_schema_version="1.0.0")
    raw = await repository.create_artifact(owner, project, purpose="raw", artifact_schema_version="1.0.0",
        storage_key=f"synthetic/{owner}/{project}/{accepted}", sha256="a" * 64, size_bytes=1, mime_type="application/octet-stream")
    dataset = await repository.create_dataset(owner, project, raw_artifact_id=raw.artifact_id, raw_sha256=raw.sha256,
        source_format="synthetic", dataset_schema_version="1.0.0")
    analysis = await repository.create_analysis_request(owner, project, dataset_id=dataset.dataset_id, dataset_revision=1,
        raw_sha256=raw.sha256, recipe_id="synthetic", recipe_version="1", payload_hash="a" * 64)
    result_id, published_id = "result-" + analysis.analysis_id, "published-" + analysis.analysis_id
    async with ndt.sf() as session:
        session.add(NdtAnalysisResultRow(result_id=result_id, owner_user_id=owner, project_id=project,
            analysis_id=analysis.analysis_id, result_schema_version="1.0.0", recipe_version="1", result_hash="b" * 64,
            accepted_at=datetime.now(UTC) if accepted else None))
        await session.commit()
        if accepted:
            session.add(NdtPublishedAnalysisResultRow(published_result_id=published_id, owner_user_id=owner, project_id=project,
                source_project_id=project, source_analysis_id=analysis.analysis_id, source_result_id=result_id,
                title="Synthetic published result", snapshot_json={"provenance": {"request": {
                    "dataset_id": dataset.dataset_id, "dataset_version": 1, "raw_sha256": raw.sha256}}}, source_result_hash="b" * 64))
            await session.commit()
    return result_id, published_id, analysis.analysis_id


def draft_action(operation, field, ids, *, deliverable_id=None):
    draft = {"content": "Synthetic draft", field: ids}
    if operation == "draft_create":
        draft.update(kind="report", title="Synthetic report")
    else:
        draft["expected_version"] = 1
    return {"operation": operation, "draft": draft, "idempotency_key": "reference-write",
            **({"deliverable_id": deliverable_id} if deliverable_id else {})}


async def snapshot(ndt):
    async with ndt.sf() as session:
        counts = [await session.scalar(select(func.count()).select_from(model)) for model in (
            NdtDeliverableRow, NdtDeliverableVersionRow, NdtDeliverableVersionAnalysisResultRow,
            NdtDeliverableVersionPublishedResultRow, NdtIdempotencyRecordRow)]
        heads = list((await session.execute(select(NdtDeliverableRow.deliverable_id, NdtDeliverableRow.revision,
            NdtDeliverableRow.current_version_id, NdtDeliverableRow.title))).all())
    return counts, heads


@pytest.mark.parametrize("operation", ["draft_create", "draft_update"])
@pytest.mark.parametrize("field", ["analysis_result_ids", "published_result_ids"])
@pytest.mark.parametrize("bad_kind", ["wrong_namespace", "analysis_id", "missing", "duplicate", "other_owner", "other_project", "unaccepted"])
def test_bad_reference_rolls_back_then_corrected_call_succeeds(ndt, operation, field, bad_kind):
    async def run():
        accepted, published, analysis = await seed_results(ndt)
        correct = accepted if field == "analysis_result_ids" else published
        bad_ids = [{"wrong_namespace": published if field == "analysis_result_ids" else accepted,
                    "analysis_id": analysis}.get(bad_kind, "missing-result")]
        if bad_kind == "duplicate":
            bad_ids = [correct, correct]
        elif bad_kind in {"other_owner", "other_project", "unaccepted"}:
            foreign = await seed_results(ndt, owner="owner-b" if bad_kind == "other_owner" else "owner-a",
                project="other-project" if bad_kind == "other_project" else "ndt-project", accepted=bad_kind != "unaccepted")
            bad_ids = [foreign[0 if field == "analysis_result_ids" or bad_kind == "unaccepted" else 1]]
        deliverable_id = None
        if operation == "draft_update":
            initial = await ndt.execute({"operation": "draft_create", "draft": {"kind": "report", "title": "Original", "content": "Original", "published_result_ids": [published]}, "idempotency_key": "seed-draft"})
            deliverable_id = initial["data"]["deliverable_id"]
        before = await snapshot(ndt)
        bad = draft_action(operation, field, bad_ids, deliverable_id=deliverable_id)
        result = await execute_call(ndt, bad, "bad-reference")
        assert (result["state"], result["error_code"], result["effect_status"]) == ("failed", "invalid_result_reference", "not_started")
        assert result["data"]["field"] == field and "not interchangeable" in result["data"]["message"]
        assert await snapshot(ndt) == before  # No new version, changed head, links, or idempotency claim.
        async with ndt.sf() as session:
            audit = await session.get(NdtActionRow, result["action_id"])
            assert audit.references["effect_status"] == "not_started"
        replay = await execute_call(ndt, bad, "bad-reference")
        assert replay["effect_status"] == "not_started" and replay["data"]["audit_only"]
        assert replay["data"]["references"]["invalid_result_reference"] == result["data"]
        assert await snapshot(ndt) == before
        # The rolled-back idempotency key is reusable for a new corrected call.
        good = draft_action(operation, field, [correct], deliverable_id=deliverable_id)
        if field == "analysis_result_ids":
            good["draft"]["published_result_ids"] = [published]
        saved = await execute_call(ndt, good, "corrected-reference")
        assert saved["state"] == "succeeded", saved
        assert saved["data"][field] == [correct]
        assert saved["data"]["version"] == (1 if operation == "draft_create" else 2)
        after = await snapshot(ndt)
        assert after[0][1] == before[0][1] + 1
        # Same operation/key replays even under a new model tool-call ID.
        assert (await execute_call(ndt, good, "response-lost"))["state"] == "succeeded"
        assert await snapshot(ndt) == after
    asyncio.run(run())


@pytest.mark.parametrize("fault", ["rollback_failed", "post_commit_response_lost"])
def test_uncertain_storage_errors_keep_unknown_effect(ndt, monkeypatch, fault):
    async def run():
        _, published, _ = await seed_results(ndt)
        before = await snapshot(ndt)
        if fault == "rollback_failed":
            monkeypatch.setattr(AsyncSession, "rollback", AsyncMock(side_effect=RuntimeError("rollback did not confirm")))
            reference = "missing"
        else:
            monkeypatch.setattr("app.ndt.tools.linked_draft_page", AsyncMock(side_effect=RuntimeError("response lost after commit")))
            reference = published
        action = draft_action("draft_create", "published_result_ids", [reference])
        result = await execute_call(ndt, action, "uncertain-write")
        assert result["error_code"] == "tool_failed" and result["effect_status"] == "unknown"
        replay = await execute_call(ndt, action, "uncertain-write")
        assert replay["effect_status"] == "unknown"
        assert (await snapshot(ndt))[0][1] == before[0][1] + (fault == "post_commit_response_lost")
    asyncio.run(run())


def test_invalid_reference_returns_to_model_without_unknown_approval(ndt, tmp_path):
    async def run():
        accepted, published, _ = await seed_results(ndt)
        engine, store, control = await setup(tmp_path)
        tool = ndt.tool(allowed_operations={"draft_create"})
        bad = draft_action("draft_create", "published_result_ids", [accepted])
        good = draft_action("draft_create", "published_result_ids", [published])
        responses = [AIMessage(content="", tool_calls=[{"name": tool.name, "args": {"action": action}, "id": label}])
                     for action, label in [(bad, "bad"), (good, "corrected")]]
        model = CaptureModel(responses=responses + [AIMessage(content="Saved corrected draft")])
        child = await control.child(key="writer", assignment="Save the report", tools=[tool.name], operations=ndt)
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config()}
                result = await graph.ainvoke({"messages": [HumanMessage(content="Save report")]}, config)
                for key in ["allow-corrected"]:
                    assert result.get("__interrupt__")
                    pending = control.pending()
                    assert len(pending) == 1 and pending[0]["proposal"]["reason_code"] == "major_operation"
                    row = pending[0]
                    await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key=key)
                    await control.refresh()
                    result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not result.get("__interrupt__") and not control.pending()
                receipts = [json.loads(m.content) for m in result["messages"] if isinstance(m, ToolMessage)]
                assert receipts[0]["error_code"] == "invalid_result_reference" and receipts[0]["effect_status"] == "not_started"
                assert receipts[1]["state"] == "succeeded"
                assert child.info["successful_calls"] == 1
                assert len(await store.list()) == 1
                assert next(a for a in await ndt.trace() if a["action_id"] == receipts[0]["action_id"])["references"]["report_preflight"]
                assert (await snapshot(ndt))[0][1] == 1
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_http_rejects_wrong_namespace_without_creating_draft(ndt, gateway):
    accepted, _, _ = asyncio.run(seed_results(ndt))
    action = draft_action("draft_create", "published_result_ids", [accepted])
    response = gateway.client.post("/api/ndt/projects/ndt-project/deliverables", json=action["draft"], headers={"Idempotency-Key": "http-wrong-reference"})
    assert response.status_code == 409
    assert "published_result_ids" in response.json()["detail"]
    assert asyncio.run(snapshot(ndt))[0][0] == 0


def test_mixed_lineage_is_atomic_and_inherited_by_updates_and_snapshots(ndt):
    async def run():
        accepted, published, _ = await seed_results(ndt)
        action = draft_action("draft_create", "analysis_result_ids", [accepted])
        action["draft"]["published_result_ids"] = ["missing"]
        before = await snapshot(ndt)
        rejected = await ndt.execute(action)
        assert rejected["error_code"] == "invalid_result_reference" and rejected["data"]["field"] == "published_result_ids"
        assert await snapshot(ndt) == before
        action["draft"]["published_result_ids"] = [published]
        created = await ndt.execute(action)
        assert created["state"] == "succeeded"
        deliverable_id = created["data"]["deliverable_id"]
        updated = await ndt.execute({"operation": "draft_update", "deliverable_id": deliverable_id,
            "draft": {"expected_version": 1, "title": "Updated"}, "idempotency_key": "retain-lineage"})
        assert updated["data"]["analysis_result_ids"] == [accepted]
        assert updated["data"]["published_result_ids"] == [published]
        copied = await ndt.datasets.projects.create_deliverable_version(deliverable_id, expected_version=2, idempotency_key="snapshot")
        assert copied.version == 3 and copied.analysis_result_ids == [accepted] and copied.published_result_ids == [published]
    asyncio.run(run())
