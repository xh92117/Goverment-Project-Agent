"""Audit regressions use synthetic images, disposable stores and a local fake model."""

import asyncio
import io
import json
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from _router_auth_helpers import _make_stub_user, call_unwrapped, make_authed_test_app
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from PIL import Image
from test_artifacts_router import _make_request
from test_ndt_stage2 import publish
from test_ndt_stage2 import service as service
from test_ndt_stage3 import current
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import call
from test_ndt_stage7 import ndt as ndt

from app.gateway.docx_export import build_markdown_docx
from app.gateway.project_store import ProjectStore
from app.gateway.routers import artifacts, exports, projects, thread_runs, threads
from app.gateway.services import normalize_input
from app.ndt.agent import NdtScopeMiddleware, NdtState
from app.ndt.kb.schemas import StandardLicense
from deerflow.config.paths import Paths
from deerflow.persistence.thread_meta.memory import MemoryThreadMetaStore
from deerflow.runtime.events.store.memory import MemoryRunEventStore


def _media(data):
    with ZipFile(io.BytesIO(data)) as archive:
        return [archive.read(name) for name in archive.namelist() if name.startswith("word/media/")]


def test_export_rejects_absolute_and_traversal_images_but_keeps_scoped_images(tmp_path):
    outside = tmp_path / "private.png"
    Image.new("RGB", (2, 2), "red").save(outside)
    root = tmp_path / "project"
    root.mkdir()
    inside = root / "allowed.png"
    Image.new("RGB", (2, 2), "blue").save(inside)
    app = FastAPI()
    app.include_router(exports.router)
    with TestClient(app) as client:
        response = client.post("/api/exports/conversation.docx", json={"messages": [{"role": "user", "content": f"![private](<{outside.as_posix()}>)"}]})
    assert response.status_code == 200
    assert _media(response.content) == []
    data = build_markdown_docx("test", f"![absolute](<{outside.as_posix()}>)\n\n![traversal](../private.png)\n\n![allowed](allowed.png)", base_dir=root)
    assert _media(data) == [inside.read_bytes()]


def test_export_rejects_symlink_escape(tmp_path):
    outside = tmp_path / "private.png"
    Image.new("RGB", (2, 2)).save(outside)
    root = tmp_path / "project"
    root.mkdir()
    try:
        (root / "alias.png").symlink_to(outside)
    except OSError:
        pytest.skip("Creating symlinks requires privileges on this host")
    assert _media(build_markdown_docx("test", "![escape](alias.png)", base_dir=root)) == []


@pytest.mark.parametrize("name", ["sample.txt", "sample.csv"])
def test_non_utf8_preview_returns_415_and_download_survives(tmp_path, monkeypatch, name):
    path = tmp_path / name
    path.write_bytes("检测数据".encode("gbk"))
    monkeypatch.setattr(artifacts, "resolve_thread_virtual_path", lambda *args: path)
    with pytest.raises(HTTPException) as error:
        asyncio.run(call_unwrapped(artifacts.get_artifact, "thread", f"mnt/user-data/outputs/{name}", _make_request()))
    assert error.value.status_code == 415
    result = asyncio.run(call_unwrapped(artifacts.get_artifact, "thread", f"mnt/user-data/outputs/{name}", _make_request(), download=True))
    assert Path(result.path).read_bytes() == path.read_bytes()


def test_reset_directory_stays_in_selected_project(tmp_path, monkeypatch):
    store = ProjectStore(owner_id="alice", paths=Paths(tmp_path), strict_user_context=True)
    first = store.create_owned(name="first", project_id="first")
    second = store.create_owned(name="second", project_id="second")
    sibling = Path(second.root_path) / "inputs/keep.txt"
    sibling.write_text("keep")
    metadata_path = store.project_meta_path("first")
    previous = json.loads(metadata_path.read_text())
    previous.pop("root_kind")
    previous["root_path"] = str(store.default_workspace_root())
    metadata_path.write_text(json.dumps(previous))
    assert store.get_owned("first").root_path == first.root_path
    monkeypatch.setattr(projects, "_project_store", lambda **kwargs: store)
    monkeypatch.setattr(projects, "get_effective_user_id", lambda: "alice")
    result = asyncio.run(projects.update_project_directory("first", projects.ProjectDirectoryUpdateRequest(root_path=None)))
    assert result.root_path == first.root_path
    assert '"root_kind": "default"' in store.project_meta_path("first").read_text()
    with pytest.raises(HTTPException):
        projects._project_file_path(first, "../second/inputs/keep.txt")
    with pytest.raises(HTTPException):
        store.resolve_project_root_path(str(store.default_workspace_root()), "first")
    assert sibling.read_text() == "keep"


def test_missing_metadata_denies_orphan_events_and_delete_cleans_events(monkeypatch):
    monkeypatch.setattr("app.gateway.authz._local_auth_enabled", lambda: True)
    user = _make_stub_user()
    app = make_authed_test_app(user_factory=lambda: user)
    app.state.thread_store = MemoryThreadMetaStore(InMemoryStore())
    app.state.run_event_store = MemoryRunEventStore()
    app.state.checkpointer = InMemorySaver()
    app.include_router(threads.router)
    app.include_router(thread_runs.router)
    monkeypatch.setattr(threads, "get_effective_user_id", lambda: str(user.id))
    monkeypatch.setattr(threads, "_delete_thread_data", lambda *args, **kwargs: threads.ThreadDeleteResponse(success=True, message="removed"))

    async def seed():
        await app.state.thread_store.create("owned", user_id=str(user.id))
        await app.state.thread_store.create("other", user_id="another-user")
        for thread_id in ("owned", "orphan", "other"):
            await app.state.run_event_store.put(thread_id=thread_id, run_id="run", event_type="ai_message", category="message", content="private")

    asyncio.run(seed())
    with TestClient(app) as client:
        assert client.get("/api/threads/owned/messages").status_code == 200
        for suffix in ("messages", "runs/run/messages", "runs/run/events"):
            assert client.get(f"/api/threads/orphan/{suffix}").status_code == 404
            assert client.get(f"/api/threads/other/{suffix}").status_code == 404
        original_delete = app.state.run_event_store.delete_by_thread
        app.state.run_event_store.delete_by_thread = AsyncMock(side_effect=OSError("unavailable"))
        with pytest.raises(OSError):
            client.delete("/api/threads/owned")
        assert client.get("/api/threads/owned/messages").status_code == 200
        app.state.run_event_store.delete_by_thread = original_delete
        assert client.delete("/api/threads/owned").status_code == 200
        assert client.get("/api/threads/owned/messages").status_code == 404
    assert asyncio.run(app.state.run_event_store.list_messages("owned")) == []


@pytest.mark.parametrize("late_revocation", [False, True])
def test_revocation_resets_context_and_same_thread_can_continue(ndt, service, monkeypatch, late_revocation):
    publish(service, current(external_model=True))
    result = call(ndt, operation="search", search={"standard_number": "SYNTHETIC-IE"})
    assert result["data"]["count"] > 0
    reference = result["data"]["results"][0]["reference"]
    service.update_license(reference["standard_id"], StandardLicense(store_full_text=True, display=True, snippets=True, external_model=False, authorization_source="revoked"), expected_version=service.store.state()["revision"], key="revoke")
    if late_revocation:
        original = ndt.revalidate_evidence
        count = 0

        async def revalidate():
            nonlocal count
            count += 1
            if count > 1:
                await original()

        monkeypatch.setattr(ndt, "revalidate_evidence", revalidate)
    graph = create_agent(model=FakeMessagesListChatModel(responses=[AIMessage(content="MODEL CALLED")]), tools=[], middleware=[NdtScopeMiddleware(ndt)], state_schema=NdtState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": ndt.thread_id}}

    async def exercise():
        reset = await graph.ainvoke({"messages": [HumanMessage(content="old question"), AIMessage(content="REVOKED SECRET SUMMARY"), HumanMessage(content="continue")]}, config)
        assert len(reset["messages"]) == 1
        assert "重新发送问题" in reset["messages"][0].content
        assert result["action_id"] in reset["ndt_invalidated_actions"]
        continued = await graph.ainvoke({"messages": [HumanMessage(content="a new question")]}, config)
        assert continued["messages"][-1].content == "MODEL CALLED"
        assert all("REVOKED SECRET" not in str(message.content) for message in continued["messages"])
        # The failed read is still forbidden; resetting context never restores a license.
        assert (await ndt.execute({"operation": "evidence", "reference": reference}))["error_code"] == "permission_denied"

    asyncio.run(exercise())


def test_evidence_reset_state_cannot_be_supplied_by_client():
    with pytest.raises(HTTPException):
        normalize_input({"ndt_invalidated_actions": ["forged"]})
    with pytest.raises(ValueError):
        threads.ThreadStateUpdateRequest(values={"ndt_invalidated_actions": ["forged"]})


@pytest.mark.parametrize("key", ["subagent_enabled", "thinking_enabled", "is_plan_mode"])
@pytest.mark.parametrize("value", ["false", "true", 0, 1, []])
def test_runtime_flags_reject_non_boolean_values(key, value):
    from app.gateway.services import apply_execution_mode_budget

    with pytest.raises(HTTPException) as error:
        apply_execution_mode_budget({"context": {key: value}}, None)
    assert error.value.status_code == 400


@pytest.mark.parametrize("content", ["- list instead of mapping", "{}", "ndt-plan-engineer: plan"])
def test_invalid_expert_configuration_fails_before_delegation(tmp_path, content):
    from app.ndt.experts import load_expert_prompts

    path = tmp_path / "experts.yaml"
    path.write_text(content)
    with pytest.raises(ValueError, match="NDT expert"):
        load_expert_prompts(path)


def test_memory_snapshots_do_not_mutate_cached_or_saved_values(tmp_path, monkeypatch):
    from deerflow.agents.memory.storage import FileMemoryStorage

    storage = FileMemoryStorage()
    monkeypatch.setattr(storage, "_get_memory_file_path", lambda *args, **kwargs: tmp_path / "memory.json")
    original = {"facts": [{"content": "saved"}]}
    assert storage.save(original)
    original["facts"][0]["content"] = "caller changed saved value"
    for load in (storage.load, storage.load, storage.reload):
        snapshot = load()
        assert snapshot["facts"][0]["content"] == "saved"
        snapshot["facts"][0]["content"] = "caller changed snapshot"
    assert storage.load()["facts"][0]["content"] == "saved"


def test_search_cache_eviction_is_safe_across_threads(monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from deerflow.community.simple_web import tools

    class YieldingDict(dict):
        def __getitem__(self, key):
            time.sleep(0.0001)  # Force a context switch during eviction's min() scan.
            return super().__getitem__(key)

    monkeypatch.setattr(tools, "_SEARCH_CACHE", YieldingDict())
    monkeypatch.setattr(tools, "_MAX_SEARCH_CACHE_ENTRIES", 4)

    def exercise(index):
        key = str(index)
        tools._put_cached_search(key, {"items": [index]}, 60)
        result = tools._get_cached_search(key, 60)
        if result:
            assert result["items"] == [index]

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(exercise, range(100)))
    assert len(tools._SEARCH_CACHE) <= 4
