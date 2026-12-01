"""Persisted NDT identities retain the pre-convergence JSON byte contract."""

import asyncio
import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, ToolMessage
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ndt_memory_engineering import memory as memory
from test_ndt_stage1 import gateway as gateway

from app.ndt.approval_store import ApprovalConflict, ApprovalStore
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
from app.ndt.approvals import digest as approval_digest
from app.ndt.delegation import delegation_fingerprint
from app.ndt.kb.schemas import StandardImport
from app.ndt.kb.service import StandardsService, _json_bytes
from app.ndt.memory.contracts import GetArchiveRequest
from app.ndt.memory.models import MemoryArchiveRow
from app.ndt.memory.service import MemoryService, canonical
from app.ndt.memory.service import digest as memory_digest
from app.ndt.migrations import ensure_schema
from app.ndt.models import NdtIdempotencyRecordRow
from app.ndt.services import _request_hash
from deerflow.config.app_config import get_app_config
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user


def legacy_hash(value):
    # Frozen pre-convergence storage format, independent of the shared helper.
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("value,text,expected", [
    ({}, "{}", "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"),
    (None, "null", "74234e98afe7498fb5daf1f36ac2d78acc339464f950703b8c019892f982b90b"),
    ([], "[]", "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"),
    ({"2": "two", "1": "one"}, '{"1":"one","2":"two"}', "51b19c89f9e2791239887252b4dab413eb6ea6c48ed3477bcdc2221960576160"),
    ({"v": True}, '{"v":true}', "9175b89688753d7371f5ad803366cc394dbda9d202494fba0216c6326fa67004"),
    ({"v": 1}, '{"v":1}', "afbf9d0f3560b0fd7795e81c42a0a79ee6b6fc67e064f77826aee642cad28d91"),
    ({"v": 1.0}, '{"v":1.0}', "f3c8be97307d38261061fa08e74365e54a239cddb1d189f3bea18022adbe2f35"),
    ({"中文": "𠮷😀", "z": [None, True, False, 1, 1.0, -0.0], "a": {"β": "é", "line": "a\nb"}},
     '{"a":{"line":"a\\nb","β":"é"},"z":[null,true,false,1,1.0,-0.0],"中文":"𠮷😀"}',
     "4b497c2c4a9d4f83a2947b08b3d6dbc5418cfc3da13babe1ef34720a20fd6169"),
])
def test_existing_entry_points_keep_fixed_bytes_and_keyword_arguments(value, text, expected):
    original = copy.deepcopy(value)
    assert canonical(value=value) == text
    assert _json_bytes(value=value) == text.encode("utf-8")
    assert approval_digest(value=value) == memory_digest(value=value) == _request_hash(payload=value) == expected
    assert value == original


def test_legacy_json_types_and_rejections_are_preserved():
    values = [{3: "three", 1: "one"}, (1, None, "中"), {"v": float("nan")}, {"v": float("inf")}]
    for value in values:
        assert approval_digest(value) == memory_digest(value) == _request_hash(value) == legacy_hash(value)
    circular = []
    circular.append(circular)
    for value, error in [(b"bytes", TypeError), ({"v": {1, 2}}, TypeError), (Path("a"), TypeError),
                         ({1: "int", "s": "str"}, TypeError), (circular, ValueError), ("\ud800", UnicodeEncodeError)]:
        for function in (approval_digest, memory_digest, _request_hash, _json_bytes):
            with pytest.raises(error):
                function(value)


def test_delegation_fingerprint_keeps_normalization_and_every_authority_dimension():
    assignment = dict(owner="owner-a", thread_id="thread-中文", project_id=None, expert="temporary",
        task=" 核对𠮷 ", role=" 网页研究 ", tool_names=("web_search", "read_file", "web_search"),
        allow_web=True, web_research_depth="standard", research_goals=("事实",),
        conversation_inputs={"attachments": []}, state_revision=2)
    expected = "d82ac4e628052b64da6be3995025dc08d57925241fef697985c0e5e7eb24b51f"
    assert delegation_fingerprint(**assignment) == expected
    assert delegation_fingerprint(**{**assignment, "task": "核对𠮷", "role": "网页研究",
        "tool_names": ("read_file", "web_search")}) == expected
    changed = dict(owner="owner-b", thread_id="other", project_id="p1", expert="analysis", task="不同任务",
        role="不同角色", tool_names=("read_file",), allow_web=False, web_research_depth="deep",
        research_goals=("别的事实",), conversation_inputs={"attachments": ["new"]}, state_revision=3)
    assert len({delegation_fingerprint(**{**assignment, key: value}) for key, value in changed.items()}) == len(changed)
    assert all(delegation_fingerprint(**{**assignment, key: value}) != expected for key, value in changed.items())


def test_pre_convergence_approval_hashes_replay_after_database_reopen(tmp_path):
    async def run():
        path = tmp_path / "old-approvals.db"
        owner = str(require_current_user().id)
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        await ensure_schema(engine)
        sf = async_sessionmaker(engine, expire_on_commit=False)
        store = ApprovalStore(sf, owner=owner, thread_id="thread", project_id="", run_id="run")
        await ApprovalRuntime(store, config={}, app_config=get_app_config()).initialize()
        call = {"name": "read_file", "id": "old-call", "args": {"filename": "中.txt", "offset": 0}}
        arguments_hash = legacy_hash(call["args"])
        call_id = legacy_hash(["run", "lead", "old-call"])
        binding = {"owner": owner, "thread_id": "thread"}
        row = await store.create("lead", {"operation": "read_file", "reason_code": "major_operation",
            "arguments_hash": arguments_hash, "arguments": call["args"], "binding": binding,
            "options": [{"id": "once"}], "invocation_id": call_id})
        await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key="old")
        result = ToolMessage(content="旧回执", tool_call_id=call["id"], name=call["name"])
        await store.record_call(call_id, phase_id="lead", tool_name=call["name"], arguments_hash=arguments_hash,
            state="completed", response=result.model_dump(mode="json"))
        await engine.dispose()
        engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
        try:
            sf = async_sessionmaker(engine, expire_on_commit=False)
            store = ApprovalStore(sf, owner=owner, thread_id="thread", project_id="", run_id="run")
            control = ApprovalRuntime(store, config={}, app_config=get_app_config())
            await control.initialize()
            existing = await control.request("lead", reason="major_operation", operation="read_file",
                arguments=call["args"], binding=binding, invocation_id=call_id)
            assert existing["approval_id"] == row["approval_id"]
            assert existing["grant"]["arguments_hash"] == arguments_hash
            async def forbidden_handler(_request):
                pytest.fail("A durable completed receipt must not execute again")
            middleware = ApprovalMiddleware(control)
            request = SimpleNamespace(tool_call=call, runtime=None)
            assert (await middleware.awrap_tool_call(request, forbidden_handler)).content == "旧回执"
            request.tool_call = {**call, "args": {**call["args"], "offset": 1}}
            with pytest.raises(ApprovalConflict):
                await middleware.awrap_tool_call(request, forbidden_handler)
            for scope in ({"owner": "other"}, {"thread_id": "other"}, {"project_id": "p1"}, {"run_id": "other"}):
                foreign = ApprovalStore(sf, **{**dict(owner=owner, thread_id="thread", project_id="", run_id="run"), **scope})
                assert await foreign.receipt(call_id) is None
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.asyncio
async def test_pre_convergence_memory_archive_hashes_remain_readable_in_exact_scope(memory):
    receipt = await memory.archive([HumanMessage("桥梁原文𠮷", id="source")])
    async with memory.sf() as session:
        row = await session.get(MemoryArchiveRow, receipt["batch_id"])
        row.content_hash = legacy_hash(row.messages)
        assert row.content_hash == receipt["content_hash"]
        await session.commit()
    request = GetArchiveRequest(api_version="memory.v1", target_type="archive_batch",
        batch_id=receipt["batch_id"], expected_content_hash=receipt["content_hash"], max_output_tokens=4096)
    for owner, project, thread, allowed in [(memory.policy.owner, "p1", "t2", True),
            (memory.policy.owner, "p2", "t3", False), ("other", "p1", "foreign", False)]:
        restored = MemoryService(memory.sf, owner=owner, project_id=project, thread_id=thread, config=memory.config)
        assert restored.scope_id == legacy_hash([owner, "project", project])
        await restored.begin_task("legacy-read-task", archive_required=True)
        result = await restored.call(request, request_id="legacy-read")
        if allowed:
            assert "data" in result, result
            assert result["data"]["messages"][0]["content"] == "桥梁原文𠮷"
        else:
            assert result["error"]["code"] == "NOT_FOUND_OR_FORBIDDEN"


def test_pre_convergence_project_idempotency_hash_replays_and_rejects_changed_body(gateway):
    body = {"name": "旧项目𠮷", "project_id": "legacy-project", "metadata": {"schema_version": "1.0.0", "method": "impact_echo"}}
    headers = {"Idempotency-Key": "legacy-request"}
    first = gateway.client.post("/api/ndt/projects", json=body, headers=headers)
    assert first.status_code == 200
    async def freeze_old_digest():
        async with gateway.session_factory() as session:
            row = await session.scalar(select(NdtIdempotencyRecordRow).where(
                NdtIdempotencyRecordRow.owner_user_id == "owner-a", NdtIdempotencyRecordRow.idempotency_key == "legacy-request"))
            row.request_hash = legacy_hash(body)
            await session.commit()
    asyncio.run(freeze_old_digest())
    replay = gateway.client.post("/api/ndt/projects", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert gateway.client.post("/api/ndt/projects", json={**body, "name": "变化"}, headers=headers).status_code == 409
    gateway.current_owner["id"] = "owner-b"
    assert gateway.client.get("/api/ndt/projects/legacy-project").status_code == 404


def test_pre_convergence_standard_manifest_hash_replays_exact_source_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr("app.ndt.kb.service.get_paths", lambda: Paths(tmp_path))
    request = StandardImport.model_validate({"metadata": {"standard_number": "SYNTHETIC", "edition": "2026",
        "title": "合成标准", "source": "offline fixture", "license": {"authorization_source": "test",
        "store_full_text": True, "display": True, "snippets": True}}, "pages": [{"page": 1, "text": "# 1 范围\n合成正文𠮷。"}]})
    service = StandardsService(owner="owner-a", scope="private")
    first = service.build(request, "legacy-build")
    with service.store.connect() as connection:
        connection.execute("UPDATE generations SET request_hash=? WHERE operation_key=?",
            (legacy_hash(request.model_dump(mode="json")), "owner-a:build:legacy-build"))
    restored = StandardsService(owner="owner-a", scope="private")
    assert restored.build(request, "legacy-build") == first
    _, entries = restored.store.entries(first["generation"])
    metadata = next(entry.metadata["ndt"] for entry in entries if entry.document_type == "ndt_standard")
    assert metadata["standard_id"] == "std_" + legacy_hash(["SYNTHETIC", "2026"])[:32]
    assert metadata["source_sha256"] == legacy_hash([page.model_dump(mode="json") for page in request.pages])
    assert not StandardsService(owner="owner-b", scope="private").catalog()["versions"]
