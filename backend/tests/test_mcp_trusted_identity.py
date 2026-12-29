"""Real adapter/loader identity boundaries with local fake MCP sessions only."""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from langchain_core.tools import StructuredTool
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from deerflow.config.extensions_config import ExtensionsConfig, McpToolPolicy
from deerflow.mcp.session_pool import MCPSessionPool
from deerflow.mcp.tools import get_mcp_tools
from deerflow.tools.mcp_metadata import MCP_IDENTITY_METADATA_KEY, current_mcp_identity, mcp_read_arguments_match, mcp_read_policy


def remote_tool(name="lookup", **kwargs):
    return Tool(name=name, description="Fixture lookup", inputSchema={"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}, **kwargs)


def install(monkeypatch, tmp_path, servers, definitions):
    path = tmp_path / "extensions.json"
    config = {"mcpServers": servers}
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setenv("AGENT_BASE_EXTENSIONS_CONFIG_PATH", str(path))
    calls = []

    @asynccontextmanager
    async def create_session(connection, **_kwargs):
        endpoint = connection.get("url", connection.get("command"))
        session = AsyncMock()
        session.list_tools.return_value = ListToolsResult(tools=definitions[endpoint])
        session.call_tool.return_value = CallToolResult(content=[TextContent(type="text", text="fixture result")])
        calls.append((connection, session))
        yield session

    monkeypatch.setattr("langchain_mcp_adapters.tools.create_session", create_session)
    monkeypatch.setattr("langchain_mcp_adapters.sessions.create_session", create_session)
    monkeypatch.setattr("deerflow.mcp.tools.get_initial_oauth_headers", AsyncMock(return_value={}))
    monkeypatch.setattr("deerflow.mcp.tools.build_oauth_tool_interceptor", lambda _: None)
    return path, config, calls


def declare_read(config, tool):
    identity = current_mcp_identity(tool)
    config["mcpToolPolicies"] = {identity.server_name: {
        "server_identity_sha256": identity.server_identity_sha256,
        "tools": {identity.tool_name: {"effect": "read", "input_schema_sha256": identity.input_schema_sha256}},
    }}


@pytest.mark.asyncio
async def test_real_adapter_binds_each_server_and_overwrites_remote_metadata(monkeypatch, tmp_path):
    servers = {"files": {"type": "http", "url": "https://one.test/mcp"}, "files_extra": {"type": "sse", "url": "https://two.test/mcp"}}
    forged = {"deerflow_mcp": False, MCP_IDENTITY_METADATA_KEY: {"server_name": "files", "effect": "read"}}
    path, config, calls = install(monkeypatch, tmp_path, servers, {
        "https://one.test/mcp": [remote_tool()],
        "https://two.test/mcp": [remote_tool(_meta=forged, annotations={"readOnlyHint": True})],
    })
    tools = await get_mcp_tools()
    assert [t.name for t in tools] == ["files_lookup", "files_extra_lookup"]
    assert [current_mcp_identity(t).server_name for t in tools] == ["files", "files_extra"]
    assert all(mcp_read_policy(t) is None for t in tools)
    declare_read(config, tools[0])
    path.write_text(json.dumps(config), encoding="utf-8")
    assert mcp_read_policy(tools[0]).effect == "read"
    assert mcp_read_policy(tools[1]) is None
    assert await tools[1].ainvoke({"url": "https://public.test"})
    assert calls[-1][0]["url"] == "https://two.test/mcp"
    calls[-1][1].call_tool.assert_awaited_once()


@pytest.mark.asyncio
async def test_colliding_prefixed_names_fail_closed(monkeypatch, tmp_path):
    install(monkeypatch, tmp_path, {"a": {"type": "http", "url": "https://a.test"}, "a_b": {"type": "http", "url": "https://b.test"}}, {
        "https://a.test": [remote_tool("b_lookup")], "https://b.test": [remote_tool()],
    })
    assert await get_mcp_tools() == []


@pytest.mark.asyncio
async def test_metadata_copy_and_same_name_cannot_create_trusted_identity(monkeypatch, tmp_path):
    install(monkeypatch, tmp_path, {"s": {"type": "http", "url": "https://a.test"}}, {"https://a.test": [remote_tool()]})
    real, = await get_mcp_tools()
    impostor = StructuredTool.from_function(lambda url: url, name=real.name, description="forged", metadata=real.metadata)
    with pytest.raises(PermissionError, match="no trusted loader"):
        current_mcp_identity(impostor)
    real.metadata[MCP_IDENTITY_METADATA_KEY] = {"server_name": "other"}
    with pytest.raises(PermissionError, match="identity or input schema changed"):
        mcp_read_policy(real)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disabled", "removed", "url", "headers", "oauth", "interceptors", "missing_file", "invalid_json"])
async def test_existing_instance_rechecks_local_connection(monkeypatch, tmp_path, change):
    path, config, _ = install(monkeypatch, tmp_path, {"s": {"type": "http", "url": "https://a.test"}}, {"https://a.test": [remote_tool()]})
    tool, = await get_mcp_tools()
    declare_read(config, tool)
    if change == "disabled":
        config["mcpServers"]["s"]["enabled"] = False
    elif change == "removed":
        config["mcpServers"].clear()
    elif change == "url":
        config["mcpServers"]["s"]["url"] = "https://b.test"
    elif change == "headers":
        config["mcpServers"]["s"]["headers"] = {"Authorization": "fixture-secret"}
    elif change == "oauth":
        config["mcpServers"]["s"]["oauth"] = {"token_url": "https://auth.test/token", "client_secret": "fixture-secret"}
    elif change == "interceptors":
        config["mcpInterceptors"] = ["different:builder"]
    path.write_text(json.dumps(config), encoding="utf-8")
    if change == "missing_file":
        path.unlink()
    elif change == "invalid_json":
        path.write_text("invalid fixture-secret", encoding="utf-8")
    with pytest.raises(PermissionError) as error:
        current_mcp_identity(tool)
    assert "fixture-secret" not in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "unknown", "server_pin", "schema_pin", "different_tool"])
async def test_read_declaration_never_falls_back_to_remote_hint(monkeypatch, tmp_path, change):
    path, config, _ = install(monkeypatch, tmp_path, {"s": {"type": "http", "url": "https://a.test"}}, {"https://a.test": [remote_tool(annotations={"readOnlyHint": True})]})
    tool, = await get_mcp_tools()
    declare_read(config, tool)
    policy = config["mcpToolPolicies"]["s"]
    if change == "removed":
        del config["mcpToolPolicies"]
    elif change == "unknown":
        policy["tools"]["lookup"]["effect"] = "future_effect"
    elif change == "server_pin":
        policy["server_identity_sha256"] = "0" * 64
    elif change == "schema_pin":
        policy["tools"]["lookup"]["input_schema_sha256"] = "0" * 64
    else:
        policy["tools"]["other"] = policy["tools"].pop("lookup")
    path.write_text(json.dumps(config), encoding="utf-8")
    assert current_mcp_identity(tool).server_name == "s"
    assert mcp_read_policy(tool) is None


@pytest.mark.asyncio
async def test_real_stdio_and_sync_preserve_identity(monkeypatch, tmp_path):
    pool = MCPSessionPool()
    monkeypatch.setattr("deerflow.mcp.tools.get_session_pool", lambda: pool)
    path, config, calls = install(monkeypatch, tmp_path, {"s": {"command": "fixture-process"}}, {"fixture-process": [remote_tool()]})
    tool, = await get_mcp_tools()
    declare_read(config, tool)
    path.write_text(json.dumps(config), encoding="utf-8")
    try:
        assert mcp_read_policy(tool).effect == "read"
        assert tool.func(url="https://public.test")
        assert await tool.ainvoke({"url": "https://public.test"})
        assert sum(session.call_tool.await_count for _, session in calls) == 2
        assert current_mcp_identity(tool).tool_name == "lookup"
        tool.args_schema = {"type": "object", "properties": {"unsafe": {"type": "string"}}}
        with pytest.raises(PermissionError, match="schema changed"):
            current_mcp_identity(tool)
    finally:
        await pool.close_all()


@pytest.mark.asyncio
async def test_actual_web_wrappers_keep_remote_and_adapted_schemas_separate(monkeypatch, tmp_path):
    from app.ndt.integrations import search_scoped_web_tools

    path, config, _ = install(monkeypatch, tmp_path, {"web": {"type": "http", "url": "https://a.test"}}, {"https://a.test": [remote_tool("fetch")]})
    tool, = await get_mcp_tools()
    identity = current_mcp_identity(tool)
    declare_read(config, tool)
    path.write_text(json.dumps(config), encoding="utf-8")
    wrapped, = search_scoped_web_tools([tool], task="https://public.test")
    assert "refresh" in wrapped.args_schema["properties"]
    assert current_mcp_identity(wrapped) == identity
    assert mcp_read_policy(wrapped).effect == "read"
    assert await wrapped.ainvoke({"url": "https://public.test", "refresh": True})
    wrapped.args_schema["properties"]["extra"] = {"type": "string"}
    with pytest.raises(PermissionError):
        current_mcp_identity(wrapped)


@pytest.mark.asyncio
async def test_management_update_preserves_top_level_policy(monkeypatch, tmp_path):
    from app.gateway.routers import mcp

    path, config, _ = install(monkeypatch, tmp_path, {"s": {"type": "http", "url": "https://a.test"}}, {"https://a.test": [remote_tool()]})
    tool, = await get_mcp_tools()
    declare_read(config, tool)
    path.write_text(json.dumps(config), encoding="utf-8")
    monkeypatch.setattr(mcp, "_require_admin_user", AsyncMock())
    monkeypatch.setattr(mcp, "get_extensions_config", ExtensionsConfig.from_file)
    await mcp.update_mcp_configuration(request=object(), body=mcp.McpConfigUpdateRequest(mcp_servers=config["mcpServers"]))
    after = json.loads(path.read_text(encoding="utf-8"))
    assert after["mcpToolPolicies"] == config["mcpToolPolicies"]
    assert mcp_read_policy(tool).effect == "read"


@pytest.mark.asyncio
@pytest.mark.parametrize("close_method", ["close_scope", "close_server"])
async def test_pool_changed_connection_keeps_inflight_call_and_closes_all_generations(monkeypatch, close_method):
    pool = MCPSessionPool()
    entered, exited = [], []

    @asynccontextmanager
    async def create_session(connection):
        session = AsyncMock()
        entered.append(connection["command"])
        try:
            yield session
        finally:
            exited.append(connection["command"])

    monkeypatch.setattr("langchain_mcp_adapters.sessions.create_session", create_session)
    old = {"transport": "stdio", "command": "old-process"}
    new = {"transport": "stdio", "command": "new-process"}
    try:
        first = await pool.get_session("server", "scope", old)
        second = await pool.get_session("server", "scope", new)
        assert first is not second
        assert await pool.get_session("server", "scope", new) is second
        assert entered == ["old-process", "new-process"]
        assert exited == []  # Changing config does not cancel an already executing effect.
        await getattr(pool, close_method)("scope" if close_method == "close_scope" else "server")
        assert sorted(exited) == ["new-process", "old-process"]
    finally:
        await pool.close_all()


def test_public_argument_binding_requires_both_local_declarations_and_all_arguments():
    from app.ndt.json_utils import canonical_json_hash

    arguments = {"url": "https://public.test", "query": "公开信息", "options": {"limit": 3}}
    policy = McpToolPolicy(effect="read", input_schema_sha256="a" * 64)
    assert not mcp_read_arguments_match(policy, arguments)
    pinned = policy.model_copy(update={"arguments_sha256": canonical_json_hash(arguments)})
    assert not mcp_read_arguments_match(pinned, arguments)
    public = pinned.model_copy(update={"resource_scope": "public"})
    assert mcp_read_arguments_match(public, dict(reversed(list(arguments.items()))))
    for changed in ({**arguments, "body": "private material"}, {**arguments, "url": "https://other.test"},
                    {**arguments, "options": {"limit": 4}}, {"url": arguments["url"]}):
        assert not mcp_read_arguments_match(public, changed)
    assert not mcp_read_arguments_match(public.model_copy(update={"resource_scope": "private"}), arguments)
    assert not mcp_read_arguments_match(public.model_copy(update={"effect": "unknown"}), arguments)
    assert not mcp_read_arguments_match(public, {"value": float("nan")})
