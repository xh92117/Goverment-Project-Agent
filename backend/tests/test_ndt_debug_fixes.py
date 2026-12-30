"""Runtime audit regressions use disposable state and never call real models."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import call
from test_ndt_stage7 import ndt as ndt

from app.gateway.project_store import ProjectStore
from app.gateway.services import validate_ndt_run
from app.ndt.experts import expert_configs
from deerflow.config.paths import Paths

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("module", ["deerflow.subagents.executor", "app.ndt.experts", "app.ndt.agent", "app.gateway.app"])
def test_cold_import_without_conftest(module):
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(ROOT / "backend"), str(ROOT / "backend/packages/harness")])}
    result = subprocess.run([sys.executable, "-c", f"import {module}"], cwd=ROOT / "backend", env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_resource_root_independent_of_cwd(monkeypatch):
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.config.runtime_paths import project_root

    for name in ("AGENT_BASE_PROJECT_ROOT", "DEER_FLOW_PROJECT_ROOT", "AGENT_BASE_DB_PATH", "DEER_FLOW_DB_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(ROOT / "backend")
    assert project_root() == ROOT
    assert Path(DatabaseConfig(sqlite_dir="data").sqlite_path) == ROOT / "data/agent_base.db"


def test_expert_overrides_preserve_tool_boundary():
    from deerflow.config.subagents_config import SubagentOverrideConfig

    config = _make_app_config([_make_model("test", supports_thinking=False), _make_model("specialist", supports_thinking=False)])
    config.subagents.agents["ndt-plan-engineer"] = SubagentOverrideConfig(model="specialist", max_turns=7, timeout_seconds=17, skills=["ndt-inspection-planning"])
    expert = expert_configs({"ndt-plan-engineer": "plan"}, config)["ndt-plan-engineer"]
    assert (expert.model, expert.max_turns, expert.timeout_seconds, expert.skills) == ("specialist", 7, 17, ["ndt-inspection-planning", "web-research"])
    from app.ndt.kb.runtime import KNOWLEDGE_OPERATIONS

    assert expert.tools == ["ndt_action", *sorted(KNOWLEDGE_OPERATIONS)]
    assert "子智能体" in expert.system_prompt and "mandatory policy" not in expert.system_prompt


@pytest.mark.parametrize("assistant,context", [("government-project-declaration", {}), ("ndt", {"project_id": "other"}), ("ndt", {"ndt_mode": "report"}), (None, {"agent_name": "legacy"})])
def test_ndt_dispatch_rejects_incompatible_requests(monkeypatch, assistant, context):
    monkeypatch.setattr("deerflow.persistence.engine.get_session_factory", lambda: None)
    existing = {"assistant_id": "ndt", "metadata": {"source": "ndt-workbench", "project_id": "p", "ndt_mode": "qa"}}
    with pytest.raises(HTTPException) as error:
        asyncio.run(validate_ndt_run("thread", existing, assistant, {"context": context}, {}))
    assert error.value.status_code == 409


def test_ndt_dispatch_recovers_durable_binding(ndt, monkeypatch):
    asyncio.run(ndt.bind())
    monkeypatch.setattr("deerflow.persistence.engine.get_session_factory", lambda: ndt.sf)
    config = {"context": {}}
    asyncio.run(validate_ndt_run(ndt.thread_id, None, None, config, {}))
    assert config["context"] == {"agent_name": "ndt", "project_id": ndt.project_id}
    with pytest.raises(HTTPException):
        asyncio.run(validate_ndt_run(ndt.thread_id, None, "legacy", {"context": {}}, {}))


def test_default_project_survives_state_root_copy(tmp_path):
    old = tmp_path / "old"
    new = tmp_path / "new"
    store = ProjectStore(owner_id="alice", paths=Paths(old), strict_user_context=True)
    created = store.create_owned(name="test", project_id="p", project_type="ndt-impact-echo")
    (Path(created.root_path) / "inputs/data.txt").write_text("original")
    shutil.copytree(old, new)
    moved = ProjectStore(owner_id="alice", paths=Paths(new), strict_user_context=True).get_owned("p")
    assert Path(moved.root_path) == new / "users/alice/projects/p"
    assert (Path(moved.root_path) / "inputs/data.txt").read_text() == "original"
    assert json.loads(store.project_meta_path("p").read_text())["root_kind"] == "default"


def test_strict_users_never_inherit_legacy_agent(tmp_path, monkeypatch):
    from deerflow.config import agents_config

    paths = Paths(tmp_path)
    legacy = paths.agent_dir("legacy")
    legacy.mkdir(parents=True)
    (legacy / "config.yaml").write_text("name: legacy\nmodel: private-old-model\n")
    monkeypatch.setattr(agents_config, "get_paths", lambda: paths)
    monkeypatch.setenv("AGENT_BASE_STRICT_USER_CONTEXT", "true")
    for owner in ("alice", "bob"):
        assert agents_config.resolve_agent_dir("legacy", user_id=owner) == paths.user_agent_dir(owner, "legacy")
        assert agents_config.list_custom_agents(user_id=owner) == []


def test_draft_tools_save_read_revise_and_reject_stale(ndt):
    draft = {"kind": "plan", "title": "Conversation draft", "content": "actual expert response"}
    created = call(ndt, operation="draft_create", draft=draft, idempotency_key="draft")["data"]
    assert created["content"] == draft["content"]
    assert call(ndt, operation="draft_create", draft=draft, idempotency_key="draft")["data"] == created
    read = call(ndt, operation="draft_read", deliverable_id=created["deliverable_id"])
    assert read["data"]["content"] == draft["content"]
    arguments = {"operation": "draft_update", "deliverable_id": created["deliverable_id"], "draft": {"expected_version": 1, "content": "revised"}, "idempotency_key": "revise"}
    revised = call(ndt, **arguments)
    assert revised["data"]["version"] == 2 and revised["data"]["status"] == "draft"
    assert call(ndt, **{**arguments, "idempotency_key": "stale"})["error_code"] == "stale_version"


def test_draft_tools_deny_other_project(ndt, monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(ndt.datasets.projects, "get_deliverable", AsyncMock(return_value=SimpleNamespace(project_id="other")))
    assert call(ndt, operation="draft_read", deliverable_id="other")["error_code"] == "permission_denied"


def test_materials_use_authenticated_owner_and_distinct_source(ndt, monkeypatch):
    from unittest.mock import Mock

    response = Mock()
    response.model_dump.return_value = {"results": []}
    search = Mock(return_value=response)
    monkeypatch.setattr("deerflow.knowledge.search_knowledge_index_entries_combined", search)
    result = call(ndt, operation="materials_search", query="ordinary document")
    assert result["data"]["source_type"] == "general_material"
    assert search.call_args.kwargs["user_id"] == "owner-a"


def test_runtime_paths_keep_pending_restart_after_refresh(tmp_path, monkeypatch):
    from app.gateway.routers import settings

    active = tmp_path / "active"
    saved = tmp_path / "saved"
    monkeypatch.setenv("AGENT_BASE_HOME", str(active))
    monkeypatch.setattr(settings, "get_paths", lambda: Paths(active))
    monkeypatch.setattr(settings, "get_engine", lambda: None)
    (tmp_path / ".env").write_text(f'AGENT_BASE_HOME="{saved}"\n')
    for _ in range(2):
        result = settings._runtime_path_settings_response(tmp_path / "config.yaml")
        assert result.restart_required
        assert result.active["runtime_home"] == str(active)
        assert result.saved["runtime_home"] == str(saved)


def test_offline_migration_rebases_legacy_metadata_and_preserves_state(tmp_path):
    import sqlite3

    from migrate_ndt_runtime import migrate

    source, destination = tmp_path / "before", tmp_path / "after"
    store = ProjectStore(owner_id="alice", paths=Paths(source), strict_user_context=True)
    store.create_owned(name="old", project_id="p")
    meta = store.project_meta_path("p")
    raw = json.loads(meta.read_text())
    raw.pop("root_kind")
    meta.write_text(json.dumps(raw))
    for name in ("data/db.txt", "users/alice/threads/t/state.txt", "users/alice/ndt/datasets/d/raw.txt", "ndt_public/standards/s.txt"):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    with sqlite3.connect(source / "data/agent_base.db") as connection:
        connection.execute("CREATE TABLE test_versions (id INTEGER, content TEXT)")
        connection.execute("INSERT INTO test_versions VALUES (1, 'draft version')")
    assert migrate(source, destination)["applied"] is False
    assert not destination.exists()
    assert migrate(source, destination, apply=True)["projects"] == 1
    moved = ProjectStore(owner_id="alice", paths=Paths(destination), strict_user_context=True).get_owned("p")
    assert Path(moved.root_path).is_relative_to(destination)
    assert "root_kind" not in json.loads(meta.read_text())
    assert (destination / "users/alice/threads/t/state.txt").read_text() == "users/alice/threads/t/state.txt"
    with sqlite3.connect(destination / "data/agent_base.db") as connection:
        assert connection.execute("SELECT content FROM test_versions").fetchone() == ("draft version",)


def test_shared_start_run_rejects_before_creating_run(monkeypatch):
    from unittest.mock import AsyncMock

    from app.gateway import services
    from app.gateway.routers.thread_runs import RunCreateRequest

    monkeypatch.setattr("deerflow.persistence.engine.get_session_factory", lambda: None)
    manager = SimpleNamespace(create_or_reject=AsyncMock())
    store = SimpleNamespace(get=AsyncMock(return_value={"assistant_id": "ndt", "metadata": {"project_id": "p"}}))
    monkeypatch.setattr(services, "get_stream_bridge", lambda request: None)
    monkeypatch.setattr(services, "get_run_manager", lambda request: manager)
    monkeypatch.setattr(services, "get_run_context", lambda request: SimpleNamespace(thread_store=store))
    request = SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(id="owner-a")))
    with pytest.raises(HTTPException) as error:
        asyncio.run(services.start_run(RunCreateRequest(assistant_id="government-project-declaration"), "t", request))
    assert error.value.status_code == 409
    manager.create_or_reject.assert_not_awaited()


def test_business_soul_and_summarization_are_effective(ndt, monkeypatch):
    from unittest.mock import Mock

    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.runtime import Runtime

    from app.ndt import agent
    from deerflow.agents import runtime as lead
    from deerflow.config.agents_config import AgentConfig
    from deerflow.config.summarization_config import ContextSize

    model = FakeMessagesListChatModel(responses=[AIMessage(content="summary")])
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda owner: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "load_agent_soul", lambda *a, **k: "edited business prompt")
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(lead, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(agent, "build_ndt_orchestrator", lambda **kwargs: kwargs)
    config = _make_app_config([_make_model("test", supports_thinking=False)])
    config.summarization.enabled = True
    config.summarization.trigger = ContextSize(type="messages", value=4)
    config.summarization.keep = ContextSize(type="messages", value=2)
    config.memory.enabled = True
    monkeypatch.setattr("deerflow.agents.memory.summarization_hook.get_memory_queue", lambda: Mock())
    graph = agent.make_ndt_agent({"context": {"project_id": "ndt-project", "thread_id": "thread-a"}}, app_config=config)
    assert "edited business prompt" in graph["system_prompt"]
    summary = next(item for item in graph["middleware"] if type(item).__name__ == "AgentBaseSummarizationMiddleware")
    assert len(summary._before_summarization_hooks) == 1
    assert "generation/clause_id/hash" in summary.summary_prompt
    history = [message for index in range(8) for message in (HumanMessage(content=f"project question {index}"), AIMessage(content=f"answer {index}"))]
    # The bound input budget supersedes the legacy message-count trigger.
    assert summary.input_budget_check is not None and not summary.input_budget_check(history)
    assert asyncio.run(summary.abefore_model({"messages": history}, Runtime())) is None
    monkeypatch.setattr(summary, "input_budget_check", lambda messages: len(messages) >= len(history))
    compressed = asyncio.run(summary.abefore_model({"messages": history}, Runtime(context={"thread_id": "thread-a", "agent_name": "ndt"})))
    assert len(compressed["messages"]) < len(history)
    assert "summary" in compressed["messages"][1].content
    assert compressed["messages"][-1].content == "answer 7"


def test_summary_model_cannot_bypass_revoked_evidence(ndt, monkeypatch):
    from unittest.mock import AsyncMock

    from app.ndt.agent import NdtScopeMiddleware

    monkeypatch.setattr(ndt, "revalidate_evidence", AsyncMock(side_effect=PermissionError("revoked")))
    with pytest.raises(PermissionError):
        asyncio.run(NdtScopeMiddleware(ndt).abefore_model({}, None))
