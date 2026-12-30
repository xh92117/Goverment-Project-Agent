"""Executable web/MCP assembly and project-memory regressions, without paid models."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.runtime import Runtime
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent, integrations
from app.ndt.experts import expert_configs, expert_tool_names
from deerflow.agents.memory.project import ProjectMemoryStorage, create_empty_project_memory
from deerflow.agents.memory.summarization_hook import memory_flush_hook
from deerflow.agents.memory.updater import MemoryUpdater
from deerflow.agents.middlewares.dynamic_context_middleware import DynamicContextMiddleware
from deerflow.agents.middlewares.summarization_middleware import SummarizationEvent
from deerflow.config.agents_config import AgentConfig
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.runtime_paths import project_root
from deerflow.config.tool_config import ToolConfig


def configuration():
    config = _make_app_config([_make_model("test", supports_thinking=False)])
    config.tools = [ToolConfig(name=name, group="web", use=f"deerflow.community.simple_web.tools:{name}_tool") for name in ("web_search", "web_fetch")]
    return config


def test_external_tools_and_research_experts_use_explicit_configuration(monkeypatch):
    config = configuration()
    monkeypatch.setattr(ExtensionsConfig, "from_file", lambda: ExtensionsConfig())
    assert {tool.name for tool in integrations.external_tools(config)} == {"web_search", "web_fetch"}
    prompts = yaml.safe_load((project_root() / "configs/ndt.experts.yaml").read_text(encoding="utf-8"))
    experts = expert_configs(prompts, config)
    assert all(set(expert.tools) == {"web_search", "web_fetch"} | expert_tool_names(expert.name) for expert in experts.values())
    fake = StructuredTool.from_function(lambda query: query, name="policy_lookup", description="Test MCP tool")
    monkeypatch.setattr(ExtensionsConfig, "from_file", lambda: SimpleNamespace(get_enabled_mcp_servers=lambda: {"policy": object()}))
    monkeypatch.setattr(integrations, "get_cached_mcp_tools", lambda: [fake])
    monkeypatch.setattr(integrations, "get_current_user", lambda: SimpleNamespace(system_role="user"))
    assert {tool.name for tool in integrations.external_tools(config)} == {"web_search", "web_fetch"}
    monkeypatch.setattr(integrations, "get_current_user", lambda: SimpleNamespace(system_role="admin"))
    assert integrations.external_tools(config)[-1].invoke({"query": "test"}) == "test"
    for reserved in ("ndt_action", "get_project", "submit_analysis", "delegate_expert", "create_plan"):
        fake.name = reserved
        with pytest.raises(ValueError, match="Duplicate NDT tool"):
            integrations.external_tools(config)


def test_ndt_web_fetch_only_reads_current_worker_search_results():
    search = StructuredTool.from_function(
        lambda query: json.dumps({"results": [{"url": "https://example.com/official"}]}),
        name="web_search", description="Search public web",
    )
    fetch = StructuredTool.from_function(lambda url: f"read {url}", name="web_fetch", description="Read a public result")
    first = {tool.name: tool for tool in integrations.search_scoped_web_tools([search, fetch])}
    second = {tool.name: tool for tool in integrations.search_scoped_web_tools([search, fetch])}

    async def verify():
        url = "https://example.com/official"
        assert "blocked" in await first["web_fetch"].ainvoke({"url": url})
        assert "error" in await first["web_search"].ainvoke({"query": "private" * 40})
        await first["web_search"].ainvoke({"query": "official standard"})
        assert await first["web_fetch"].ainvoke({"url": url}) == f"read {url}"
        assert "blocked" in await first["web_fetch"].ainvoke({"url": "https://example.com/private"})
        assert "blocked" in await second["web_fetch"].ainvoke({"url": url})

    asyncio.run(verify())


def test_compiled_ndt_reads_only_own_project_and_queues_scoped_memory(ndt, monkeypatch):
    import deerflow.agents.middlewares.memory_middleware as memory_middleware

    requests = []

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            assert {tool.name for tool in tools} == {"route_request"}
            return self

        async def ainvoke(self, input, **kwargs):
            requests.append(" ".join(str(message.content) for message in input))
            return await super().ainvoke(input, **kwargs)

    model = Model(responses=[AIMessage(content="", tool_calls=[{"name": "web_search", "args": {"query": "public policy"}, "id": "online"}]), AIMessage(content="assistant-only measurement 999")])
    search = StructuredTool.from_function(lambda query: "official public source", name="web_search", description="Search public policy")
    fetch = StructuredTool.from_function(lambda url: url, name="web_fetch", description="Read public policy")
    monkeypatch.setattr(agent, "external_tools", lambda _: [search, fetch])
    monkeypatch.setattr(agent, "get_session_factory", lambda: ndt.sf)
    monkeypatch.setattr(agent, "make_project_store", lambda _: None)
    monkeypatch.setattr(agent, "load_agent_config", lambda *a, **k: AgentConfig(name="ndt"))
    monkeypatch.setattr(agent, "create_chat_model", lambda **k: model)
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **k: model)
    monkeypatch.setattr(agent, "NdtTools", lambda *a, **k: ndt)
    queue = Mock()
    monkeypatch.setattr(memory_middleware, "get_memory_queue", lambda: queue)
    storage = ProjectMemoryStorage()
    for owner, project, content in (("owner-a", "ndt-project", "own constraint"), ("owner-b", "ndt-project", "other owner secret"), ("owner-a", "other-project", "other project secret")):
        data = create_empty_project_memory(project)
        data["workingAssumptions"] = [{"content": content}]
        assert storage.save(data, project, user_id=owner)
    config = configuration()
    config.subagents.enabled = False
    graph = agent.make_ndt_agent({"context": {"project_id": "ndt-project", "thread_id": "thread-a"}}, app_config=config)
    result = asyncio.run(graph.ainvoke({"messages": [HumanMessage(content="user site constraint")]}, context={"project_id": "other-project", "user_id": "owner-b"}))
    combined = " ".join(str(message.content) for message in result["messages"])
    # Project reminders are visible to the model, never persisted in the transcript.
    assert requests and all("own constraint" in request for request in requests)
    assert all("other owner secret" not in request and "other project secret" not in request for request in requests)
    assert "own constraint" not in combined and "official public source" not in combined
    assert any(getattr(message, "status", None) == "error" or
               message.additional_kwargs.get("delegation_delivery_gated") for message in result["messages"])
    assert "other owner secret" not in combined and "other project secret" not in combined
    kwargs = queue.add.call_args.kwargs
    assert (kwargs["agent_name"], kwargs["project_id"], kwargs["user_id"]) == ("ndt", "ndt-project", "owner-a")
    kwargs["messages"].append(HumanMessage(content="generated summary measurement 123", name="summary"))
    updater = MemoryUpdater()
    monkeypatch.setattr("deerflow.agents.memory.updater.get_memory_config", lambda: config.memory)
    memory_model = Mock()
    memory_model.invoke.return_value = AIMessage(content=json.dumps({"newWorkingAssumptions": [{"content": "user site constraint", "confidence": 0.9}], "confirmedFacts": [{"content": "not authorized"}]}))
    monkeypatch.setattr(updater, "_get_model", lambda: memory_model)
    assert updater._do_update_memory_sync(**kwargs)
    saved = storage.load("ndt-project", user_id="owner-a")
    assert any(item["content"] == "user site constraint" for item in saved["workingAssumptions"])
    assert not saved["confirmedFacts"]
    prompt = memory_model.invoke.call_args.args[0]
    assert "assistant-only measurement" not in prompt and "official public source" not in prompt
    assert "generated summary measurement" not in prompt
    reloaded = DynamicContextMiddleware("ndt", app_config=config)._build_full_reminder({"project_id": "ndt-project", "user_id": "owner-a"})
    assert "user site constraint" in reloaded
    config.memory.enabled = False
    assert "own constraint" not in DynamicContextMiddleware("ndt", app_config=config)._build_full_reminder({"project_id": "ndt-project", "user_id": "owner-a"})
    assert "<project_memory>" not in DynamicContextMiddleware("ndt", app_config=configuration())._build_full_reminder({})


def test_summary_memory_keeps_scope_and_refuses_missing_project(monkeypatch):
    import deerflow.agents.memory.summarization_hook as hook

    queue = Mock()
    monkeypatch.setattr(hook, "get_memory_queue", lambda: queue)
    monkeypatch.setattr(hook, "get_memory_config", lambda: SimpleNamespace(enabled=True))
    monkeypatch.setattr(hook, "resolve_runtime_user_id", lambda _: "owner-a")
    event = SummarizationEvent(messages_to_summarize=[HumanMessage(content="constraint"), AIMessage(content="answer")], preserved_messages=[], thread_id="t", agent_name="ndt", runtime=Runtime(context={"project_id": "p"}))
    memory_flush_hook(event)
    assert queue.add_nowait.call_args.kwargs["project_id"] == "p"
    queue.reset_mock()
    event.runtime.context.clear()
    memory_flush_hook(event)
    queue.add_nowait.assert_not_called()


def test_web_reader_url_and_irrelevant_results(monkeypatch):
    from contextlib import contextmanager
    import socket

    import httpx

    from deerflow.community.simple_web import tools

    assert tools._dedupe_and_rank_results([{"title": "game download", "url": "https://game.example"}], 3, True, query="nondestructive testing") == []
    config = Mock()
    config.get_tool_config.return_value = None
    monkeypatch.setattr(tools, "get_app_config", lambda: config)
    def resolve(host, port, *args, **kwargs):
        assert host == "www.gov.cn"
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))]
    monkeypatch.setattr(tools.socket, "getaddrinfo", resolve)
    client = Mock()
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    @contextmanager
    def stream(*args):
        response = httpx.Response(200, stream=httpx.ByteStream(b"Official policy text"),
                                  request=httpx.Request("GET", args[1]))
        try:
            yield response
        finally:
            response.close()
    client.stream = Mock(side_effect=stream)
    monkeypatch.setattr(tools.httpx, "Client", lambda **k: client)
    assert tools.web_fetch_tool.invoke({"url": "https://www.gov.cn/policy"}) == "Official policy text"
    client.stream.assert_called_once_with("GET", "https://r.jina.ai/https://www.gov.cn/policy")
    for unsafe in (
        "http://127.0.0.1:8000/private", "http://127.1/private", "http://localhost/private",
        "http://10.0.0.1/private", "http://user:pass@example.com/private",
        "https://example.com/?token=secret", "https://example.com/?api_key=secret",
    ):
        assert tools.web_fetch_tool.invoke({"url": unsafe}).startswith("Invalid URL")
    client.stream.assert_called_once()


def test_web_challenge_page_is_not_registered_as_readable_evidence():
    assert not integrations._readable_web_content("# 403 Forbidden\n\nYou don't have permission to access this URL")
    assert not integrations._readable_web_content("# WEB 应用防火墙\n\n当前正在对访问请求进行人机识别检测，向右滑动填充拼图")
    assert integrations._readable_web_content("# 标准目录\n\nGB/T 12345-2026 现行")
