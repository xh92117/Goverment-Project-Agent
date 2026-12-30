"""Personal compression control: offline persistence, API and real lead wiring."""
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langchain_core.messages import AIMessage
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_context_budget_regression import OfflineModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.gateway.routers import memory_engineering as routes
from app.ndt import agent
from deerflow.agents.context_budget import ContextBudgetMiddleware
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware
from deerflow.config.memory_config import MemoryConfig, set_user_memory_preferences, user_memory_config
from deerflow.config.paths import Paths
from deerflow.config.summarization_config import SummarizationConfig, user_summarization_config
from deerflow.runtime.user_context import reset_current_user, set_current_user


def test_defaults_and_round_trip_preserve_memory(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    config = SummarizationConfig(enabled=False)
    memory = MemoryConfig(enabled=False, injection_enabled=True)
    assert user_summarization_config(config, "alice").enabled
    set_user_memory_preferences("alice", {"summarization_enabled": False})
    assert not user_summarization_config(config, "alice").enabled
    assert user_summarization_config(config, "bob").enabled
    assert not user_memory_config(memory, "alice").enabled
    assert user_memory_config(memory, "alice").injection_enabled
    set_user_memory_preferences("alice", {"enabled": False, "injection_enabled": False, "engineering": {"archive_enabled": True}})
    set_user_memory_preferences("alice", {"summarization_enabled": True})
    prefs = json.loads((paths.user_dir("alice") / "memory-preferences.json").read_text())
    assert prefs == {"enabled": False, "injection_enabled": False, "engineering": {"archive_enabled": True}, "summarization_enabled": True}
    assert not config.enabled  # Never mutate the shared global model.


@pytest.mark.asyncio
async def test_http_account_isolation_and_strict_payload(tmp_path, monkeypatch):
    paths = Paths(tmp_path)
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: paths)
    monkeypatch.setattr(routes, "get_app_config", lambda: SimpleNamespace(summarization=SummarizationConfig(enabled=False)))
    app = FastAPI()
    app.include_router(routes.router)
    token = set_current_user(SimpleNamespace(id="alice"))
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            url = "/api/memory/engineering/compression"
            assert (await client.get(url)).json() == {"enabled": True}
            for body in ({"enabled": "false"}, {"enabled": False, "owner": "bob"}, {}):
                assert (await client.patch(url, json=body)).status_code == 422
            assert (await client.patch(url, json={"enabled": False})).json() == {"enabled": False}
            assert (await client.get(url)).json() == {"enabled": False}
            bob = set_current_user(SimpleNamespace(id="bob"))
            try:
                assert (await client.get(url)).json() == {"enabled": True}
                assert (await client.patch(url, json={"enabled": True})).json() == {"enabled": True}
            finally:
                reset_current_user(bob)
            assert (await client.get(url)).json() == {"enabled": False}
    finally:
        reset_current_user(token)


@pytest.mark.parametrize("project", ["", "ndt-project"])
@pytest.mark.parametrize("enabled", [None, False, True])
def test_real_lead_uses_personal_switch(ndt, gateway, monkeypatch, project, enabled):
    import deerflow.agents.runtime as runtime
    from deerflow.config.agents_config import AgentConfig
    monkeypatch.setattr("deerflow.config.paths.get_paths", lambda: gateway.paths)
    if enabled is not None:
        set_user_memory_preferences("owner-a", {"summarization_enabled": enabled})
    model = OfflineModel(responses=[AIMessage("offline")])
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda owner: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(runtime, "create_chat_model", lambda **kwargs: model)
    monkeypatch.setattr(agent, "build_ndt_orchestrator", lambda **kwargs: kwargs)
    config = _make_app_config([_make_model("test", supports_thinking=False)])
    config.memory.enabled = False
    config.subagents.enabled = False
    config.summarization.enabled = False
    result = agent.make_ndt_agent({"context": {"project_id": project, "thread_id": "thread-a"}}, app_config=config)
    expected = enabled is not False
    assert any(isinstance(item, AgentBaseSummarizationMiddleware) for item in result["middleware"]) == expected
    budget = next(item for item in result["middleware"] if isinstance(item, ContextBudgetMiddleware))
    assert budget.summarization_enabled == expected
    assert not config.summarization.enabled
