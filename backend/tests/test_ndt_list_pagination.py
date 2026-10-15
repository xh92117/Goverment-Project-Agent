"""Agent pagination over real scoped SQLite records; no native or paid model calls."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage1 import _project_body
from test_ndt_stage4 import RAW
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import NdtScopeMiddleware, NdtState
from app.ndt.models import NdtAnalysisRequestRow, NdtDatasetRow, NdtDatasetVersionRow
from app.ndt.roles import ORCHESTRATOR_OPERATIONS, READ_ONLY_OPERATIONS
from app.ndt.tools import NdtTools
from deerflow.runtime.user_context import reset_current_user, set_current_user


def seed_records(gateway, operation, count, *, project_id="ndt-project"):
    if not count:
        return set()
    response = gateway.client.post(
        f"/api/ndt/projects/{project_id}/datasets",
        params={"filename": "PRIVATE_RAW_FILENAME.dat"},
        content=RAW,
        headers={"Idempotency-Key": f"seed-{project_id}", "Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 200, response.text
    snapshot = response.json()
    owner = gateway.current_owner["id"]

    async def insert():
        async with gateway.session_factory() as session:
            if operation == "datasets":
                seed = await session.get(NdtDatasetRow, snapshot["dataset_id"])
                values = {column.name: getattr(seed, column.name) for column in NdtDatasetRow.__table__.columns}
                ids = {seed.dataset_id}
                versions = []
                for index in range(1, count):
                    dataset_id = f"{seed.dataset_id}-{index:03d}"
                    ids.add(dataset_id)
                    session.add(NdtDatasetRow(**{**values, "dataset_id": dataset_id}))
                    versions.append(NdtDatasetVersionRow(owner_user_id=owner, project_id=project_id, dataset_id=dataset_id, revision=1, snapshot_json={**snapshot, "dataset_id": dataset_id}))
                await session.flush()
                session.add_all(versions)
            else:
                ids = {f"{snapshot['dataset_id']}-task-{index:03d}" for index in range(count)}
                for analysis_id in ids:
                    session.add(
                        NdtAnalysisRequestRow(
                            analysis_id=analysis_id,
                            owner_user_id=owner,
                            project_id=project_id,
                            dataset_id=snapshot["dataset_id"],
                            dataset_revision=1,
                            raw_sha256=snapshot["raw_sha256"],
                            recipe_id="synthetic-record-only",
                            recipe_version="1",
                            payload_hash="0" * 64,
                            state="queued",
                            created_at=datetime(2026, 1, 1, tzinfo=UTC),
                        )
                    )
            await session.commit()
            return ids

    return asyncio.run(insert())


@pytest.mark.parametrize("operation", ["datasets", "analyses"])
@pytest.mark.parametrize("count", [0, 100, 101])
def test_pages_reach_old_records_and_stop_at_the_actual_end(ndt, gateway, operation, count):
    expected = seed_records(gateway, operation, count)
    id_field = "dataset_id" if operation == "datasets" else "analysis_id"
    tool = ndt.tool(allowed_operations=READ_ONLY_OPERATIONS)

    async def exercise():
        first = await tool.ainvoke({"action": {"operation": operation}})
        assert first["state"] == "succeeded"
        page = first["data"]
        assert page["offset"] == 0 and page["limit"] == 100
        assert len(page["items"]) == min(count, 100)
        assert page["next_offset"] == (100 if count > 100 else None)
        seen = [item[id_field] for item in page["items"]]
        while page["next_offset"] is not None:
            page = (await tool.ainvoke({"action": {"operation": operation, "offset": page["next_offset"], "limit": 100}}))["data"]
            seen.extend(item[id_field] for item in page["items"])
        assert len(seen) == len(set(seen)) == count
        assert set(seen) == expected
        empty = (await tool.ainvoke({"action": {"operation": operation, "offset": count + 1, "limit": 1}}))["data"]
        assert empty["items"] == [] and empty["next_offset"] is None
        if count == 101:
            penultimate = (await tool.ainvoke({"action": {"operation": operation, "offset": 99, "limit": 1}}))["data"]
            assert len(penultimate["items"]) == 1 and penultimate["next_offset"] == 100
            last = (await tool.ainvoke({"action": {"operation": operation, "offset": 100, "limit": 1}}))["data"]
            assert len(last["items"]) == 1 and last["next_offset"] is None
        if operation == "datasets":
            assert "PRIVATE_RAW_FILENAME" not in json.dumps(first)
            assert all("filename" not in item and "raw_artifact_id" not in item for item in first["data"]["items"])

    asyncio.run(exercise())


@pytest.mark.parametrize("operation", ["datasets", "analyses"])
def test_paging_inputs_are_bounded_strict_and_scoped(ndt, operation):
    schema = ndt.tool(allowed_operations=READ_ONLY_OPERATIONS).args_schema
    for invalid in ({"limit": 0}, {"limit": 101}, {"limit": True}, {"limit": "10"}, {"offset": -1}, {"offset": True}, {"offset": "1"}, {"owner": "owner-b"}, {"project_id": "another"}):
        with pytest.raises(ValidationError):
            schema.model_validate({"action": {"operation": operation, **invalid}})
    with pytest.raises(ValidationError):
        schema.model_validate({"action": {"operation": "project", "offset": 1}})
    with pytest.raises(ValidationError):
        ndt.tool(allowed_operations=ORCHESTRATOR_OPERATIONS).args_schema.model_validate({"action": {"operation": operation, "offset": 1}})


@pytest.mark.parametrize("operation", ["datasets", "analyses"])
def test_later_pages_preserve_owner_and_project_isolation(ndt, gateway, operation):
    expected = seed_records(gateway, operation, 2)
    gateway.current_owner["id"] = "owner-b"
    assert gateway.client.post("/api/ndt/projects", json=_project_body(), headers={"Idempotency-Key": "project"}).status_code == 200
    foreign_owner = seed_records(gateway, operation, 2)
    gateway.current_owner["id"] = "owner-a"
    assert gateway.client.post("/api/ndt/projects", json={**_project_body(), "project_id": "other-project"}, headers={"Idempotency-Key": "other-project"}).status_code == 200
    foreign_project = seed_records(gateway, operation, 2, project_id="other-project")
    id_field = "dataset_id" if operation == "datasets" else "analysis_id"
    action = {"operation": operation, "offset": 1, "limit": 1}
    page = asyncio.run(ndt.execute(action))["data"]
    ids = {item[id_field] for item in page["items"]}
    assert len(ids) == 1 and ids <= expected
    assert not ids.intersection(foreign_owner | foreign_project)
    assert page["next_offset"] is None
    other = NdtTools(ndt.datasets, gateway.session_factory, thread_id="other-thread", project_id="other-project")
    other_page = asyncio.run(other.execute(action))["data"]
    assert {item[id_field] for item in other_page["items"]} <= foreign_project
    token = set_current_user(SimpleNamespace(id="owner-b"))
    try:
        with pytest.raises(PermissionError):
            asyncio.run(ndt.execute(action))
    finally:
        reset_current_user(token)


@pytest.mark.parametrize("operation", ["datasets", "analyses"])
def test_worker_can_follow_next_page_to_the_101st_record(ndt, gateway, operation):
    expected = seed_records(gateway, operation, 101)
    model = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": operation}}, "id": "first"}]),
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": {"operation": operation, "offset": 100, "limit": 100}}, "id": "second"}]),
            AIMessage(content="Discovery complete."),
        ]
    )
    graph = create_agent(model=model, tools=[ndt.tool(allowed_operations=READ_ONLY_OPERATIONS)], middleware=[NdtScopeMiddleware(ndt)], state_schema=NdtState)
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="Find all existing project records.")]}))
    assert result["messages"][-1].content == "Discovery complete."
    first, second = [json.loads(model.captured[index][-1].content)["data"] for index in (1, 2)]
    assert first["next_offset"] == 100 and len(second["items"]) == 1
    assert second["next_offset"] is None
    id_field = "dataset_id" if operation == "datasets" else "analysis_id"
    assert {row[id_field] for row in first["items"] + second["items"]} == expected
