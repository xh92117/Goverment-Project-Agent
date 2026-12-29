"""Queued effects revalidate the original durable authority before execution."""

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import HumanMessage
from sqlalchemy import delete, update
from test_ndt_sdk_plugins import install_plugin, pinned
from test_ndt_software import SOFTWARE, software_gateway, upload_pair
from test_ndt_stage1 import _project_body
from test_ndt_stage4 import gateway

from app.gateway.auth.models import User
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository
from app.gateway.routers import ndt_datasets
from app.ndt.analysis import AnalysisService, AnalysisSubmitRequest
from app.ndt.analysis import authorization
from app.ndt.analysis.worker import NativeAnalysisWorker
from app.ndt.approval_store import ApprovalStore
from app.ndt.approvals import current_approval_runtime, current_tool_execution_id
from app.ndt.json_utils import canonical_json_hash
from app.ndt.models import NdtAnalysisRequestRow, NdtExecutionSnapshotRow, NdtToolExecutionRow
from app.ndt.software import SoftwareCatalog, SoftwarePreflightRequest, SoftwareService
from app.ndt.software_plugin import CliAdapter
from app.ndt.software_runtime import NativeExecutionError
from app.ndt.task_authorization import build_task_policy
from deerflow.persistence.base import Base
from deerflow.persistence.run.model import RunRow
from deerflow.persistence.run.sql import RunRepository
from deerflow.persistence.user.model import UserRow

PROJECT = "ndt-project"


def setup_submission(g, tmp_path, monkeypatch):
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path / "plugins"))
    registration, program = install_plugin("telegraphpole")
    user = User(email="queue@example.com", password_hash="test", token_version=4)
    g.current_owner["id"] = str(user.id)
    assert g.client.post("/api/ndt/projects", json=_project_body(), headers={"Idempotency-Key": "new-owner"}).status_code == 200
    dataset = upload_pair(g).json()
    package = next(item for item in g.client.get(SOFTWARE).json() if item["software_id"] == "telegraphpole")
    operation = package["operations"][0]
    body = AnalysisSubmitRequest(**pinned(dataset), recipe_id=operation["recipe_id"], recipe_version=operation["recipe_version"],
        software_version=package["version"], package_sha256=package["package_sha256"])
    return SimpleNamespace(user=user, body=body, program=program, registration=registration)


async def authority(g, item):
    async with g.engine.begin() as connection:
        await connection.run_sync(lambda conn: Base.metadata.create_all(conn, tables=[UserRow.__table__, RunRow.__table__]))
    await SQLiteUserRepository(g.session_factory).create_user(item.user)
    owner = str(item.user.id)
    message = HumanMessage(id="original-user-message", content="分析所选输入，并返回计算结果。")
    policy = build_task_policy(owner=owner, thread_id="thread", project_id=PROJECT, run_id="original-run",
        request_message=message, principal={"kind": "local", "token_epoch": item.user.token_version})
    store = ApprovalStore(g.session_factory, owner=owner, thread_id="thread", project_id=PROJECT, run_id="original-run")
    await store.save(config={}, runtime={"task_policy": policy, "stopped": False})
    await store.record_call("admitted-call", phase_id="data-expert", tool_name="ndt_action", arguments_hash="a" * 64, state="started")
    await RunRepository(g.session_factory).put("original-run", user_id=owner, thread_id="thread", assistant_id="ndt", status="running",
        kwargs={"input": {"messages": [message.model_dump(mode="json")]}},
        metadata={"ndt_delivery": {"protocol_version": 1, "revision": 1, "state": "pending"}})
    return SimpleNamespace(task_policy=policy, store=store, execution_identity=AsyncMock(return_value=item.user),
                           check_stopped=AsyncMock(return_value=False))


async def submit(g, item, runtime, *, key="task"):
    rt = current_approval_runtime.set(runtime)
    call = current_tool_execution_id.set("admitted-call")
    try:
        return await AnalysisService(ndt_datasets.get_dataset_service()).submit(PROJECT, item.body, key=key, entrypoint="conversation")
    finally:
        current_tool_execution_id.reset(call)
        current_approval_runtime.reset(rt)


@pytest.mark.parametrize("change", ["valid", "completed_run", "revoked", "deleted_user", "stopped", "interrupted", "unknown",
                                    "policy", "message", "receipt", "executable", "invalid_proof", "request"])
def test_real_queue_rechecks_authority_before_plugin_launch(software_gateway, tmp_path, monkeypatch, change):
    g = software_gateway
    item = setup_submission(g, tmp_path, monkeypatch)
    executed = []
    original_execute = CliAdapter.execute

    def execute(adapter, *args, **kwargs):
        executed.append(True)
        return original_execute(adapter, *args, **kwargs)

    monkeypatch.setattr(CliAdapter, "execute", execute)

    async def run():
        runtime = await authority(g, item)
        task = await submit(g, item, runtime)
        async with g.session_factory() as session:
            row = await session.get(NdtAnalysisRequestRow, task.analysis_id)
            proof = row.validation_snapshot_json["task_execution"]
            assert proof["scope"] == runtime.task_policy["scope"]
            assert "principal" not in proof and "task_policy" not in proof
            assert proof["capability"]["compute_allowed"] is False  # This fixture is explicitly admitted, not an auto-compute SDK.
            if change == "revoked":
                await session.execute(update(UserRow).values(token_version=5))
            elif change == "deleted_user":
                await session.execute(delete(UserRow))
            elif change == "interrupted":
                await session.execute(update(RunRow).values(status="interrupted"))
            elif change == "completed_run":
                await session.execute(update(RunRow).values(status="success"))
            elif change == "unknown":
                await session.execute(update(RunRow).values(metadata_json={"ndt_delivery": {"protocol_version": 1, "revision": 1, "state": "unknown"}}))
            elif change == "message":
                await session.execute(update(RunRow).values(kwargs_json={"input": {"messages": [{"type": "human", "id": "changed", "content": "other"}]}}))
            elif change == "receipt":
                await session.execute(update(NdtToolExecutionRow).values(arguments_hash="b" * 64))
            elif change == "policy":
                snap = await session.get(NdtExecutionSnapshotRow, "original-run")
                value = copy.deepcopy(snap.runtime_json)
                value["task_policy"]["revision"] += 1
                snap.runtime_json = value
            elif change == "invalid_proof":
                row.validation_snapshot_json = {**row.validation_snapshot_json, "task_execution": None}
            elif change == "request":
                row.payload_hash = "0" * 64
            await session.commit()
        if change == "stopped":
            await runtime.store.request_stop()
        elif change == "executable":
            item.program.write_text(item.program.read_text(encoding="utf-8") + "\n# changed", encoding="utf-8")
        worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
        assert await worker.run_once()
        status = await worker.repository.get_analysis_status(str(item.user.id), PROJECT, task.analysis_id)
        allowed = change in {"valid", "completed_run"}
        assert len(executed) == (1 if allowed else 0)
        assert status["state"] == ("succeeded" if allowed else "failed")
        assert not await worker.run_once()
    asyncio.run(run())


def test_running_sdk_receives_persisted_stop(software_gateway, tmp_path, monkeypatch):
    g = software_gateway
    item = setup_submission(g, tmp_path, monkeypatch)
    import threading
    started = threading.Event()

    def execute(_adapter, _work, _raw, _metadata, _snapshot, stop, _parameters, **_kwargs):
        started.set()
        assert stop.wait(5), "Native executor never received the durable stop"
        return {"outcome": "needs_attention", "error_code": "cancelled"}

    monkeypatch.setattr(CliAdapter, "execute", execute)

    async def run():
        runtime = await authority(g, item)
        task = await submit(g, item, runtime)
        worker = NativeAnalysisWorker(g.session_factory, g.paths, lambda _owner: ndt_datasets.get_dataset_service())
        running = asyncio.create_task(worker.run_once())
        assert await asyncio.to_thread(started.wait, 3)
        await runtime.store.request_stop()
        assert await asyncio.wait_for(running, 5)
        status = await worker.repository.get_analysis_status(str(item.user.id), PROJECT, task.analysis_id)
        assert status["state"] == "needs_attention"
    asyncio.run(run())


def test_queue_authority_read_failure_never_downgrades_to_legacy(software_gateway, tmp_path, monkeypatch):
    g = software_gateway
    item = setup_submission(g, tmp_path, monkeypatch)

    async def run():
        runtime = await authority(g, item)
        task = await submit(g, item, runtime)
        async with g.session_factory() as session:
            row = await session.get(NdtAnalysisRequestRow, task.analysis_id)
            proof = row.validation_snapshot_json["task_execution"]
        def unavailable():
            raise OSError("private-storage-location")
        with pytest.raises(NativeExecutionError, match="^execution_authorization_unavailable$"):
            await authorization.verify_task_execution(unavailable, proof, owner=str(item.user.id), project_id=PROJECT,
                request=item.body, request_hash=canonical_json_hash({"project_id": PROJECT, **item.body.model_dump(mode="json")}))
    asyncio.run(run())


@pytest.mark.parametrize("when", ["before_preflight", "during_preflight"])
def test_revoked_authority_prevents_preflight_or_enqueue(software_gateway, tmp_path, monkeypatch, when):
    g = software_gateway
    item = setup_submission(g, tmp_path, monkeypatch)
    preflights = []
    original = SoftwareService.preflight

    async def preflight(*args, **kwargs):
        preflights.append(True)
        result = await original(*args, **kwargs)
        async with g.session_factory() as session:
            await session.execute(update(UserRow).values(token_version=5))
            await session.commit()
        return result

    monkeypatch.setattr(SoftwareService, "preflight", preflight)

    async def run():
        runtime = await authority(g, item)
        if when == "before_preflight":
            async with g.session_factory() as session:
                await session.execute(update(UserRow).values(token_version=5))
                await session.commit()
        with pytest.raises(NativeExecutionError, match="execution_authorization_unavailable"):
            await submit(g, item, runtime)
        assert len(preflights) == (0 if when == "before_preflight" else 1)
        assert await AnalysisService(ndt_datasets.get_dataset_service()).list(PROJECT, limit=20, offset=0) == []
    asyncio.run(run())


def test_compute_capability_checks_deployed_bytes_without_running_them(tmp_path, monkeypatch):
    monkeypatch.setenv("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR", str(tmp_path))
    source = Path(__file__).resolve().parents[1] / "native" / "ndt_sdk_plugin.py"
    registration, program = install_plugin("telegraphpole", source=source.read_text(encoding="utf-8"))
    # Deployment is a byte copy; text round-trips can change CRLF on Windows.
    program.write_bytes(source.read_bytes())
    from app.ndt.software_runtime import digest as file_digest
    binding = json.loads(registration.read_text(encoding="utf-8"))
    registration.write_text(json.dumps({**binding, "sha256": file_digest(program)}), encoding="utf-8")
    package, digest = SoftwareCatalog().get("telegraphpole")
    operation = package.operations[0]
    request = SimpleNamespace(recipe_id=f"{package.software_id}.{operation.id}", recipe_version=operation.recipe_version,
                              software_version=package.version, package_sha256=digest)
    monkeypatch.setattr(CliAdapter, "_call", lambda *args, **kwargs: pytest.fail("Capability checking must not execute programs"))
    assert authorization.compute_capability(request)["compute_allowed"] is True
    preflight = SoftwarePreflightRequest(software_id=package.software_id, software_version=package.version,
        package_sha256=digest, operation_id=operation.id,
        inputs=[{"dataset_id": "input", "dataset_version": 1, "raw_sha256": "0" * 64}])
    assert authorization.compute_capability(preflight) == authorization.compute_capability(request)
    program.write_text("print('arbitrary program with the same name')", encoding="utf-8")
    binding = json.loads(registration.read_text(encoding="utf-8"))
    registration.write_text(json.dumps({**binding, "sha256": file_digest(program)}), encoding="utf-8")
    package, digest = SoftwareCatalog().get("telegraphpole")
    request.package_sha256 = digest
    assert authorization.compute_capability(request)["compute_allowed"] is False


@pytest.mark.parametrize("revoke_at", [1, 2])
def test_each_inline_plugin_preflight_rechecks_identity(software_gateway, tmp_path, monkeypatch, revoke_at):
    g = software_gateway
    item = setup_submission(g, tmp_path, monkeypatch)
    second = upload_pair(g, key="second").json()
    calls = []
    original_paths, original_preflight = CliAdapter.input_paths, CliAdapter.preflight
    reads = 0

    async def input_paths(*args):
        nonlocal reads
        result = await original_paths(*args)
        reads += 1
        if reads == revoke_at:
            async with g.session_factory() as session:
                await session.execute(update(UserRow).values(token_version=5))
                await session.commit()
        return result

    def preflight(*args):
        calls.append(True)
        return original_preflight(*args)

    monkeypatch.setattr(CliAdapter, "input_paths", input_paths)
    monkeypatch.setattr(CliAdapter, "preflight", preflight)

    async def run():
        runtime = await authority(g, item)
        body = SoftwarePreflightRequest(software_id="telegraphpole", operation_id="analyze-original",
            software_version=item.body.software_version, package_sha256=item.body.package_sha256,
            inputs=[{name: getattr(item.body, name) for name in ("dataset_id", "dataset_version", "raw_sha256", "input_manifest_sha256")}, pinned(second)])
        rt = current_approval_runtime.set(runtime)
        call = current_tool_execution_id.set("admitted-call")
        try:
            with pytest.raises(NativeExecutionError, match="execution_authorization_unavailable"):
                await SoftwareService(ndt_datasets.get_dataset_service()).preflight(PROJECT, body)
            assert len(calls) == revoke_at - 1
        finally:
            current_tool_execution_id.reset(call)
            current_approval_runtime.reset(rt)
    asyncio.run(run())
