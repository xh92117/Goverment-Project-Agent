"""Durable status/cancellation boundaries; no native execution is simulated."""

import asyncio
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from test_ndt_stage1 import _project_body
from test_ndt_stage4 import upload
from test_ndt_stage5 import ANALYSES
from test_ndt_stage5 import analysis_gateway as _analysis_gateway_fixture
from test_ndt_stage5 import gateway as _gateway_fixture

from app.ndt.models import NdtAnalysisAttemptRow, NdtAnalysisRequestRow, NdtIdempotencyRecordRow
from app.ndt.repositories import NdtRepository

gateway = _gateway_fixture
analysis_gateway = _analysis_gateway_fixture


def seed(g, *, state="queued", analysis_id="task"):
    dataset = upload(g).json()
    return asyncio.run(
        NdtRepository(g.session_factory).create_analysis_request(
            "owner-a",
            "ndt-project",
            dataset_id=dataset["dataset_id"],
            dataset_revision=1,
            raw_sha256=dataset["raw_sha256"],
            recipe_id="test-record-only",
            recipe_version="1",
            payload_hash="0" * 64,
            analysis_id=analysis_id,
            state=state,
        )
    )


def cancel(g, *, task="task", version=1, key="cancel"):
    return g.client.post(f"{ANALYSES}/{task}/cancel", json={"expected_revision": version}, headers={"Idempotency-Key": key})


def test_status_cancel_and_response_loss_replay(analysis_gateway):
    g = analysis_gateway
    seed(g)
    current = g.client.get(ANALYSES + "/task")
    assert current.status_code == 200
    assert current.json()["state"] == "queued"
    assert current.json()["attempt"] is None and current.json()["progress"] is None
    assert "no-store" in current.headers["cache-control"]
    assert g.client.get(ANALYSES).json() == [current.json()]
    assert g.client.get(ANALYSES, params={"limit": 1, "offset": 1}).json() == []
    first = cancel(g)
    assert first.status_code == 200, first.text
    assert first.json()["state"] == "cancelled" and first.json()["revision"] == 2
    assert "no-store" in first.headers["cache-control"]
    assert cancel(g).json() == first.json()  # The first response may have been lost.
    assert cancel(g, version=2).status_code == 409  # Same key, different payload.
    assert cancel(g, key="stale").status_code == 409
    assert cancel(g, version=2, key="new-key").json() == first.json()


@pytest.mark.parametrize("state", ["running", "cancel_requested"])
def test_running_is_only_requested_not_stopped(analysis_gateway, state):
    g = analysis_gateway
    seed(g, state=state)

    async def attempt():
        async with g.session_factory() as session:
            session.add(NdtAnalysisAttemptRow(attempt_id="attempt", owner_user_id="owner-a", project_id="ndt-project", analysis_id="task", attempt_number=1, state="running", worker_id="private-worker"))
            await session.commit()

    asyncio.run(attempt())
    response = cancel(g)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["state"] == "cancel_requested"
    assert result["attempt"] == {"attempt_id": "attempt", "attempt_number": 1, "state": "running"}
    assert result["progress"] is None and "private-worker" not in response.text
    assert cancel(g).json() == result


@pytest.mark.parametrize("state", ["succeeded", "failed", "needs_attention", "future_unknown_state"])
def test_terminal_and_unknown_states_are_preserved(analysis_gateway, state):
    g = analysis_gateway
    seed(g, state=state)
    assert g.client.get(ANALYSES + "/task").json()["state"] == state
    assert cancel(g).status_code == 409
    assert g.client.get(ANALYSES + "/task").json()["revision"] == 1

    async def no_failed_write():
        async with g.session_factory() as session:
            assert await session.scalar(select(func.count()).select_from(NdtIdempotencyRecordRow).where(NdtIdempotencyRecordRow.operation == "ndt.analysis.cancel")) == 0

    asyncio.run(no_failed_write())


def test_owner_and_project_isolation_before_replay(analysis_gateway):
    g = analysis_gateway
    seed(g)
    assert cancel(g).status_code == 200
    for owner in ("owner-b", "admin-user"):
        g.current_owner["id"] = owner
        assert g.client.get(ANALYSES).status_code == 404
        assert g.client.post("/api/ndt/projects", json=_project_body(), headers={"Idempotency-Key": "project"}).status_code == 200
        assert g.client.get(ANALYSES).json() == []
        assert g.client.get(ANALYSES + "/task").status_code == 404
        assert cancel(g).status_code == 404
    g.current_owner["id"] = "owner-a"
    assert g.client.get(ANALYSES.replace("ndt-project", "missing") + "/task").status_code == 404
    assert g.client.get(ANALYSES + "/missing").status_code == 404


def test_cancel_input_is_strict(analysis_gateway):
    g = analysis_gateway
    seed(g)
    for body in ({"expected_revision": 0}, {"expected_revision": True}, {"expected_revision": "1"}, {"expected_revision": 1, "owner_user_id": "other"}):
        assert g.client.post(ANALYSES + "/task/cancel", json=body, headers={"Idempotency-Key": "invalid"}).status_code == 422
    assert cancel(g, key="   ").status_code == 422
    assert g.client.post(ANALYSES + "/task/cancel", json={"expected_revision": 1}).status_code == 422
    assert g.client.get(ANALYSES, params={"limit": 101}).status_code == 422


def test_cancel_and_completion_use_the_same_revision_boundary(analysis_gateway):
    g = analysis_gateway
    seed(g, state="running")
    assert cancel(g).json()["state"] == "cancel_requested"

    async def late_completion():
        async with g.session_factory() as session:
            changed = await session.execute(
                update(NdtAnalysisRequestRow).where(NdtAnalysisRequestRow.analysis_id == "task", NdtAnalysisRequestRow.revision == 1, NdtAnalysisRequestRow.state == "running").values(state="succeeded", revision=2)
            )
            await session.commit()
            assert changed.rowcount == 0

    asyncio.run(late_completion())
    # This verifies the DB precondition, not a native result acceptance implementation.
    assert g.client.get(ANALYSES + "/task").json()["state"] == "cancel_requested"


def test_inconsistent_queued_task_cannot_be_reported_stopped(analysis_gateway):
    g = analysis_gateway
    seed(g)

    async def record_attempt():
        async with g.session_factory() as session:
            for number, state in ((1, "failed"), (2, "unknown_execution_state")):
                session.add(NdtAnalysisAttemptRow(attempt_id=f"attempt-{number}", owner_user_id="owner-a", project_id="ndt-project", analysis_id="task", attempt_number=number, state=state))
            await session.commit()

    asyncio.run(record_attempt())
    current = g.client.get(ANALYSES + "/task").json()
    assert current["attempt"]["attempt_id"] == "attempt-2"
    assert cancel(g).status_code == 409
    assert g.client.get(ANALYSES + "/task").json() == current


@pytest.mark.parametrize("committed", [False, True])
def test_failed_commit_can_retry_original_key(analysis_gateway, monkeypatch, committed):
    g = analysis_gateway
    seed(g)
    original_commit = AsyncSession.commit

    async def fail(_session):
        if committed:
            await original_commit(_session)
        raise OperationalError("commit", {}, Exception("database unavailable"))

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "commit", fail)
        assert cancel(g).status_code == 503
    assert g.client.get(ANALYSES + "/task").json()["state"] == ("cancelled" if committed else "queued")
    assert cancel(g).json()["state"] == "cancelled"


@pytest.mark.parametrize("same_key", [True, False])
def test_two_processes_share_cancellation_and_survive_restart(analysis_gateway, same_key):
    g = analysis_gateway
    seed(g, state="running")
    # Separate ASGI facades/session factories, shared SQLite, synchronized writes.
    # Real Cookie/CSRF is exercised separately by the isolated Gateway smoke.
    code = r"""
import asyncio, sys
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from app.gateway.project_store import ProjectStore
from app.gateway.routers import ndt_analysis
from app.ndt.analysis import AnalysisService
from app.ndt.datasets import DatasetService
from app.ndt.repositories import NdtRepository
from app.ndt.services import NdtProjectService
from deerflow.config.paths import Paths

root = Path(sys.argv[1])
engine = create_async_engine(f"sqlite+aiosqlite:///{root / 'ndt.db'}")
repo = NdtRepository(async_sessionmaker(engine, expire_on_commit=False))
paths = Paths(root)
store = ProjectStore(owner_id="owner-a", paths=paths, strict_user_context=False, workspace_root_factory=lambda: root / "workspace")
projects = NdtProjectService(owner_user_id="owner-a", repository=repo, project_store=store)
service = AnalysisService(DatasetService(owner="owner-a", repository=repo, projects=projects, paths=paths, max_file_bytes=1024))
ndt_analysis.get_analysis_service = lambda: service
app = FastAPI()
app.include_router(ndt_analysis.router)
try:
    with TestClient(app) as client:
        print("READY", flush=True)
        input()
        response = client.post("/api/ndt/projects/ndt-project/analyses/task/cancel", json={"expected_revision": 1}, headers={"Idempotency-Key": sys.argv[2]})
        print(__import__("json").dumps({"status": response.status_code, "body": response.json()}))
finally:
    asyncio.run(engine.dispose())
"""
    children = [
        subprocess.Popen([sys.executable, "-c", code, str(g.paths.base_dir), "shared" if same_key else f"key-{i}"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8") for i in range(2)
    ]
    readers = ThreadPoolExecutor(max_workers=2)
    try:
        ready = [readers.submit(child.stdout.readline) for child in children]
        for pending in ready:
            assert pending.result(timeout=45).strip() == "READY"
        for child in children:
            child.stdin.write("go\n")
            child.stdin.flush()
        responses = []
        for child in children:
            stdout, stderr = child.communicate(timeout=60)
            assert child.returncode == 0, stderr
            responses.append(json.loads(stdout.splitlines()[-1]))
        if same_key:
            assert responses[0] == responses[1]
            assert responses[0]["status"] == 200
        else:
            assert sorted(item["status"] for item in responses) == [200, 409]
        current = g.client.get(ANALYSES + "/task").json()
        assert current["state"] == "cancel_requested" and current["revision"] == 2
        if same_key:
            assert cancel(g, key="shared").json() == responses[0]["body"]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
        readers.shutdown()
