"""Task ownership follows actual native effects and scoped durable version chains."""

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio
from langchain_core.messages import ToolMessage
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ndt_conversation_output_identity import execution, scope
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import conversation_files as files
from app.ndt.approval_store import ApprovalStore
from app.ndt.approvals import current_tool_execution_id
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.migrations import ensure_schema
from app.ndt.models import NdtActionRow, NdtToolExecutionRow
from app.ndt.schemas import NdtDeliverableCreateRequest
from app.ndt.task_outputs import stable_effect_key, task_conversation_outputs, task_owned_draft
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user


@pytest_asyncio.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'outputs.db'}")
    await ensure_schema(engine)
    store = ApprovalStore(async_sessionmaker(engine, expire_on_commit=False), owner=str(require_current_user().id),
        thread_id="output-thread", project_id="output-project", run_id="output-run")
    try:
        yield store
    finally:
        await engine.dispose()


def binding(store, version=1, content_hash=None):
    return {key: getattr(store, key) for key in ("owner", "thread_id", "project_id", "run_id")} | {
        "operation": "draft_update", "draft": {"id": "draft", "version": version, "content_hash": content_hash or digest(version)}}


async def save_draft(store, *, version=1, operation="draft_create", call=None, phase="a" * 32, created=True, damage=None):
    original = call or f"write-{version}"
    call_id = digest([store.run_id, phase, original])
    action_id = digest([call_id, "ndt_action"])
    data = {"project_id": store.project_id, "deliverable_id": "draft", "version": version, "content_hash": digest(version)}
    refs = {key: data[key] for key in ("deliverable_id", "version", "content_hash")}
    if operation == "draft_create":
        refs["creation_outcome"] = "created" if created else "replayed"
    payload = {"action_id": action_id, "state": "succeeded", "error_code": None, "data": data}
    response = ToolMessage(content=json.dumps(payload), name="ndt_action", tool_call_id=original).model_dump(mode="json")
    native = dict(action_id=action_id, owner_user_id=store.owner, thread_id=store.thread_id, project_id=store.project_id,
        operation=operation, tool_version="test", state="succeeded", references=refs)
    receipt_state = "completed"
    if damage == "unknown":
        receipt_state = "unknown"
    elif damage == "failed_native":
        native["state"] = "failed"
    elif damage == "native_error":
        native["error_code"] = "failed"
    elif damage == "wrong_native_operation":
        native["operation"] = "draft_read"
    elif damage in {"owner_user_id", "thread_id", "project_id"}:
        native[damage] += "-other"
    elif damage == "native_hash":
        refs["content_hash"] = "f" * 64
    elif damage == "preflight":
        payload["effect_status"] = "not_started"
    elif damage == "audit_only":
        data["audit_only"] = True
    elif damage == "missing_created":
        refs.pop("creation_outcome")
    elif damage == "failed_payload":
        payload["state"] = "failed"
    elif damage == "wrong_action":
        payload["action_id"] = "f" * 64
    elif damage == "wrong_project":
        data["project_id"] += "-other"
    elif damage == "bool_version":
        data["version"] = True
        refs["version"] = True
    response["content"] = json.dumps(payload)
    if damage == "wrong_call":
        response["tool_call_id"] = "other"
    elif damage == "error_message":
        response["status"] = "error"
    elif damage == "not_tool":
        response["type"] = "ai"
    if damage != "missing_native":
        async with store.sf() as session:
            session.add(NdtActionRow(**native))
            await session.commit()
    await store.record_call(call_id, phase_id=phase, tool_name="ndt_action", arguments_hash=digest(original),
        state=receipt_state, response=response)
    return call_id


@pytest.mark.asyncio
async def test_scoped_sql_chain_survives_new_store_and_cross_worker_updates(store):
    await save_draft(store)
    await save_draft(store, version=2, operation="draft_update", phase="b" * 32)
    fresh = ApprovalStore(store.sf, **{key: getattr(store, key) for key in ("owner", "thread_id", "project_id", "run_id")})
    assert await task_owned_draft(fresh, binding(store, 2))
    assert not await task_owned_draft(fresh, binding(store, 1))
    assert not await task_owned_draft(fresh, binding(store, 2, "f" * 64))
    for field in ("owner", "thread_id", "project_id", "run_id"):
        wrong = binding(store, 2)
        wrong[field] += "-other"
        assert not await task_owned_draft(fresh, wrong)
        kwargs = {key: getattr(store, key) for key in ("owner", "thread_id", "project_id", "run_id")}
        kwargs[field] += "-other"
        assert await ApprovalStore(store.sf, **kwargs).effect_receipts() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["unknown", "failed_native", "native_error", "wrong_native_operation", "owner_user_id",
    "thread_id", "project_id", "native_hash", "preflight", "audit_only", "missing_created", "missing_native",
    "failed_payload", "wrong_action", "wrong_project", "bool_version", "wrong_call", "error_message", "not_tool"])
async def test_draft_ownership_rejects_non_proofs(store, damage):
    await save_draft(store, damage=damage)
    assert not await task_owned_draft(store, binding(store))


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["replayed_create", "update_only", "missing_version"])
async def test_old_idempotency_or_old_draft_update_cannot_create_ownership(store, history):
    if history == "replayed_create":
        await save_draft(store, created=False)
        target = 1
    elif history == "update_only":
        await save_draft(store, version=2, operation="draft_update")
        target = 2
    else:
        await save_draft(store)
        await save_draft(store, version=3, operation="draft_update")
        target = 3
    assert not await task_owned_draft(store, binding(store, target))


@pytest.mark.asyncio
async def test_complete_chain_is_not_limited_to_latest_receipts(store):
    await save_draft(store)
    async with store.sf() as session:
        session.add_all([NdtToolExecutionRow(call_id=digest(["read", index]), owner_user_id=store.owner, thread_id=store.thread_id,
            project_id=store.project_id, run_id=store.run_id, phase_id="a" * 32, tool_name="ndt_action",
            arguments_hash=digest(index), state="completed", response_json={}) for index in range(505)])
        await session.commit()
    assert len(await store.effect_receipts()) == 506
    assert await task_owned_draft(store, binding(store))


def test_actual_service_reports_created_and_replayed_without_changing_idempotency(ndt):
    async def run():
        service = ndt.datasets.projects
        body = NdtDeliverableCreateRequest(kind="plan", title="Synthetic plan", content="No engineering conclusion.")
        first_receipt, second_receipt = {}, {}
        first = await service.create_deliverable("ndt-project", body, idempotency_key="same-key", creation_receipt=first_receipt)
        second = await service.create_deliverable("ndt-project", body, idempotency_key="same-key", creation_receipt=second_receipt)
        assert first == second
        assert first_receipt == {"outcome": "created"} and second_receipt == {"outcome": "replayed"}
        assert await service.create_deliverable("ndt-project", body, idempotency_key="same-key") == first
    asyncio.run(run())


def test_actual_native_create_and_old_key_replay_have_distinct_task_ownership(ndt, gateway):
    async def invoke(store, call):
        phase = "a" * 32
        call_id = digest([store.run_id, phase, call])
        action = {"operation": "draft_create", "idempotency_key": "old-business-key",
                  "draft": {"kind": "plan", "title": "Synthetic plan", "content": "No engineering conclusion."}}
        token = current_tool_execution_id.set(call_id)
        try:
            result = await ndt.execute(action)
        finally:
            current_tool_execution_id.reset(token)
        assert result["state"] == "succeeded", result
        await store.record_call(call_id, phase_id=phase, tool_name="ndt_action", arguments_hash=digest({"action": action}), state="completed",
            response=ToolMessage(content=json.dumps(result), name="ndt_action", tool_call_id=call).model_dump(mode="json"))
        row = result["data"]
        bound = {key: getattr(store, key) for key in ("owner", "thread_id", "project_id", "run_id")}
        bound["draft"] = {"id": row["deliverable_id"], "version": row["version"], "content_hash": row["content_hash"]}
        return row, bound

    async def run():
        original = ApprovalStore(gateway.session_factory, owner="owner-a", thread_id="thread-a", project_id="ndt-project", run_id="first-run")
        old, first_binding = await invoke(original, "first")
        assert await task_owned_draft(original, first_binding)
        later = ApprovalStore(gateway.session_factory, owner="owner-a", thread_id="thread-a", project_id="ndt-project", run_id="later-run")
        replay, second_binding = await invoke(later, "replay")
        assert replay["deliverable_id"] == old["deliverable_id"]
        assert not await task_owned_draft(later, second_binding)
    asyncio.run(run())


async def save_file(store, *, outputs=(), text="first", call="first", phase="a" * 32, output_ref=None):
    control = SimpleNamespace(store=store, state={"task_policy": {"protocol_version": 1}})
    access = files.conversation_file_binding(**scope(control, phase), filename="answer.md", outputs=outputs, output_ref=output_ref)
    with execution(control, access, call) as (runtime, call_id):
        result = files.write_conversation_file.func(runtime, "answer.md", text, output_ref=output_ref)
    assert isinstance(result, dict) and result["status"] == "succeeded"
    response = ToolMessage(content=json.dumps(result), name="write_conversation_file", tool_call_id=call).model_dump(mode="json")
    await store.record_call(call_id, phase_id=phase, tool_name="write_conversation_file", arguments_hash=digest([text]), state="completed", response=response)
    return call_id


@pytest.mark.asyncio
async def test_conversation_file_chain_uses_real_persisted_bytes_across_workers(store, tmp_path, monkeypatch):
    monkeypatch.setattr(files, "get_paths", lambda: Paths(str(tmp_path / "files")))
    await save_file(store)
    first = await task_conversation_outputs(store)
    assert len(first) == 1 and first[0]["before_version"] == "absent"
    await save_file(store, outputs=first, text="second", call="second", phase="b" * 32, output_ref=first[0]["output_ref"])
    fresh = ApprovalStore(store.sf, **{key: getattr(store, key) for key in ("owner", "thread_id", "project_id", "run_id")})
    latest = await task_conversation_outputs(fresh)
    assert len(latest) == 1 and latest[0]["creating_call_id"] == first[0]["call_id"]
    assert latest[0]["after_version"] == hashlib.sha256(b"second").hexdigest()
    access = files.conversation_file_binding(**scope(SimpleNamespace(store=fresh), "c" * 32), outputs=latest, output_ref=latest[0]["output_ref"])
    assert access["output_owned"]


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing_root", "forged_created", "broken_link", "wrong_root", "unknown", "cross_owner"])
async def test_conversation_file_chain_cannot_upgrade_unknown_or_unowned_files(store, tmp_path, monkeypatch, damage):
    monkeypatch.setattr(files, "get_paths", lambda: Paths(str(tmp_path / "files")))
    first_id = await save_file(store)
    first = await task_conversation_outputs(store)
    second_id = await save_file(store, outputs=first, text="second", call="second")
    async with store.sf() as session:
        root = await session.get(NdtToolExecutionRow, first_id)
        child = await session.get(NdtToolExecutionRow, second_id)
        if damage == "missing_root":
            await session.delete(root)
        elif damage == "cross_owner":
            root.owner_user_id += "-other"
        elif damage == "unknown":
            root.state = "unknown"
        else:
            response = copy.deepcopy(child.response_json if damage != "forged_created" else root.response_json)
            payload = json.loads(response["content"])
            proof = payload["conversation_output"]
            if damage == "forged_created":
                proof["before_version"] = "f" * 64
                proof["created_in_task"] = True
            elif damage == "broken_link":
                proof["before_version"] = "f" * 64
            else:
                proof["creating_call_id"] = "f" * 64
            response["content"] = json.dumps(payload)
            (root if damage == "forged_created" else child).response_json = response
        await session.commit()
    assert await task_conversation_outputs(store) == []


def test_stable_draft_slots_ignore_model_retry_parameters_and_worker_identity():
    scope = {"owner": "owner", "thread_id": "thread", "project_id": "project", "run_id": "run", "operation": "draft_create"}
    call = {"name": "ndt_action", "id": "one", "args": {"action": {"operation": "draft_create", "idempotency_key": "key",
        "draft": {"kind": "report", "title": "First", "content": "text"}}}}
    key = stable_effect_key(call, scope, ["goal-2", "goal-1"])
    changed = copy.deepcopy(call)
    changed["id"] = "another"
    changed["args"]["action"].update(idempotency_key="another", draft={"kind": "report", "title": "Renamed", "content": "different"})
    assert stable_effect_key(changed, scope | {"phase_id": "other", "stage": 20}, ["goal-1", "goal-2"]) == key
    assert stable_effect_key(call, scope, ["other-goal"]) != key
    assert stable_effect_key(call, scope | {"run_id": "another"}, ["goal-1", "goal-2"]) != key
    update = {"name": "ndt_action", "args": {"action": {"operation": "draft_update", "deliverable_id": "draft", "draft": {"content": "changed"}}}}
    update_scope = scope | {"operation": "draft_update", "draft": {"id": "draft", "version": 1}}
    assert stable_effect_key(update, update_scope) == stable_effect_key(update, update_scope | {"draft": {"id": "draft", "version": 9}})
    assert stable_effect_key(update, update_scope | {"draft": {"id": "other"}}) is None
    assert stable_effect_key({"name": "write_file", "args": {"path": "guessed"}}, scope) is None
    assert stable_effect_key(call, scope | {"run_id": None}) is None
