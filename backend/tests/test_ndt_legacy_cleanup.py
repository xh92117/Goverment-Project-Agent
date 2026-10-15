"""Default NDT boundaries must not revive or mutate the retired application."""

import asyncio
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.gateway.routers import assistants_compat, projects, proposal_drafts
from app.gateway.services import build_run_config, resolve_agent_factory, validate_ndt_run
from deerflow.workspace_paths import resolve_workspace_paths


@pytest.fixture(autouse=True)
def ndt_only(monkeypatch):
    monkeypatch.delenv("NDT_LEGACY_ENABLED", raising=False)


def test_retired_routers_deny_reads_and_writes_without_touching_storage(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_HOME", str(tmp_path / "state"))
    app = FastAPI()
    app.include_router(projects.router)
    app.include_router(proposal_drafts.router)
    with TestClient(app) as client:
        for method, path, body in [
            ("GET", "/api/projects", None),
            ("POST", "/api/projects", {"name": "should-not-exist"}),
            ("GET", "/api/proposal-drafts", None),
            ("POST", "/api/proposal-drafts/versions/task/section", None),
        ]:
            assert client.request(method, path, json=body).status_code == 404
    assert not (tmp_path / "state").exists()


def test_default_app_does_not_publish_retired_routes():
    from app.gateway.app import create_app

    paths = create_app().openapi()["paths"]
    assert "/api/ndt/projects" in paths
    assert not any(path.startswith(("/api/projects", "/api/proposal-drafts")) for path in paths)


def test_default_assistant_and_missing_assistant_use_ndt():
    from app.ndt.agent import make_ndt_agent

    assert resolve_agent_factory(None) is make_ndt_agent
    assert build_run_config("thread", None, None)["configurable"]["agent_name"] == "ndt"
    assert [item.assistant_id for item in assistants_compat._list_assistants()] == ["ndt"]
    assert asyncio.run(assistants_compat.get_assistant_graph("ndt"))["graph_id"] == "ndt"
    for name in ("lead_agent", "government-project-declaration", "unknown"):
        with pytest.raises(HTTPException) as exc:
            resolve_agent_factory(name)
        assert exc.value.status_code == 409


def test_default_run_still_requires_project(monkeypatch):
    monkeypatch.setattr("deerflow.persistence.engine.get_session_factory", lambda: None)
    config = build_run_config("thread", None, None)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(validate_ndt_run("thread", None, None, config, None))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException):
        resolve_agent_factory("ndt", config={"context": {"agent_name": "government-project-declaration"}})


def test_existing_gp_directory_never_becomes_implicit_ndt_root(tmp_path):
    (tmp_path / "GP Agent").mkdir()
    paths = resolve_workspace_paths({}, user_home=tmp_path)
    assert paths.ndt_agent_home == tmp_path / "NDT Agent"
    assert paths.runtime_home == tmp_path / "NDT Agent/.agent-base"
    with pytest.raises(ValueError, match="explicit migration"):
        resolve_workspace_paths({"GP_AGENT_HOME": str(tmp_path / "GP Agent")})


def test_ndt_queries_and_new_documents_do_not_acquire_proposal_semantics():
    from deerflow.knowledge.generator import _infer_document_type, _proposal_section_rules
    from deerflow.knowledge.semantic_search import expand_knowledge_query

    assert "budget_basis" not in expand_knowledge_query("预算")
    assert "科研项目申报" not in expand_knowledge_query("科研项目")
    assert "application_requirements" not in {rule[0] for rule in _proposal_section_rules()}
    assert _infer_document_type("未分类", "项目申报书", "old.md") is None
    assert _infer_document_type("报告模板", "检测报告", "ndt.md").startswith("ndt_")


def test_shipped_business_roots_do_not_contain_archived_resources():
    root = Path(__file__).resolve().parents[2]
    for relative in ("configs/legacy", "configs/reference", "skills/legacy", "skills/development", "frontend/public/images/deer.svg"):
        assert not (root / relative).exists()
    assert (root / "archive/government-project/configs").is_dir()


def test_channel_default_creates_ndt_bound_thread_and_rejects_missing_project(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import create_autospec

    from langgraph_sdk.client import ThreadsClient

    from app.channels.manager import ChannelManager, InvalidChannelSessionConfigError
    from app.channels.message_bus import InboundMessage, MessageBus
    from app.channels.store import ChannelStore

    manager = ChannelManager(bus=MessageBus(), store=ChannelStore(path=tmp_path / "channels.json"))
    message = InboundMessage(channel_name="test", chat_id="room", user_id="owner", text="test")
    threads = create_autospec(ThreadsClient, instance=True)
    threads.create.return_value = {"thread_id": "thread"}
    client = SimpleNamespace(threads=threads)
    with pytest.raises(InvalidChannelSessionConfigError, match="project_id"):
        asyncio.run(manager._create_thread(client, message))
    client.threads.create.assert_not_awaited()
    manager._default_session = {"context": {"project_id": "ndt-project", "ndt_mode": "qa"}}
    assert asyncio.run(manager._create_thread(client, message)) == "thread"
    assert client.threads.create.await_args.kwargs == {"graph_id": "ndt", "metadata": {"project_id": "ndt-project", "ndt_mode": "qa", "source": "ndt-workbench"}}


def test_thread_creation_accepts_sdk_graph_and_frontend_assistant_ids():
    from app.gateway.routers.threads import ThreadCreateRequest

    assert ThreadCreateRequest(graph_id="ndt").assistant_id == "ndt"
    assert ThreadCreateRequest(assistant_id="ndt").assistant_id == "ndt"


def test_cold_ndt_import_does_not_initialize_retired_agent_or_tools():
    import subprocess
    import sys

    # A fresh interpreter catches package __init__ imports hidden by test order.
    code = """
import sys
import app.ndt.agent
retired = {
    'deerflow.agents.lead_agent.agent',
    'deerflow.agents.lead_agent.prompt',
    'deerflow.tools.builtins.proposal_workspace_tool',
    'deerflow.agents.middlewares.government_research_orchestration_middleware',
}
assert not retired.intersection(sys.modules), retired.intersection(sys.modules)
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr
