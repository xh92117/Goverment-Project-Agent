"""MCP admission through the real adapter, controller, graph and SQLite store."""

from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_mcp_trusted_identity import install, remote_tool
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel

from app.ndt.approvals import ApprovalMiddleware
from deerflow.mcp.tools import get_mcp_tools
from deerflow.runtime.user_context import require_current_user, reset_current_user, set_current_user


@pytest.mark.asyncio
async def test_trusted_loader_unknown_effect_requires_real_human_decision(monkeypatch, tmp_path):
    _, _, sessions = install(monkeypatch, tmp_path, {"files": {"type": "http", "url": "https://fixture.test/mcp"}}, {
        "https://fixture.test/mcp": [remote_tool()],
    })
    tool, = await get_mcp_tools()
    user = SimpleNamespace(id=str(require_current_user().id), system_role="admin")
    token = set_current_user(user)
    engine = None
    try:
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="mcp-reader", assignment="Read the selected public URL", tools=[tool.name])
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{
            "name": tool.name, "args": {"url": "https://public.test"}, "id": "mcp-read",
        }]), AIMessage(content="done")])
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
            graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
            result = await graph.ainvoke({"messages": [HumanMessage(content="Read the selected URL")]}, {"configurable": child.checkpoint_config()})
        assert result.get("__interrupt__")
        proposals = await store.list()
        assert len(proposals) == 1 and proposals[0]["state"] == "pending"
        assert proposals[0]["proposal"]["operation"] == tool.name
        assert sum(session.call_tool.await_count for _, session in sessions) == 0
    finally:
        if engine is not None:
            await engine.dispose()
        reset_current_user(token)


@pytest.mark.asyncio
async def test_real_mcp_instance_cannot_continue_after_fresh_role_downgrade(monkeypatch, tmp_path):
    _, _, sessions = install(monkeypatch, tmp_path, {"files": {"type": "http", "url": "https://fixture.test/mcp"}}, {
        "https://fixture.test/mcp": [remote_tool()],
    })
    tool, = await get_mcp_tools()
    token = set_current_user(SimpleNamespace(id=str(require_current_user().id), system_role="admin"))
    engine = None
    try:
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="mcp-reader", assignment="Read", tools=[tool.name])

        async def fresh_user(_policy):
            return SimpleNamespace(id=store.owner, system_role="user")

        control.principal_check = fresh_user
        request = SimpleNamespace(tool=tool, tool_call={"name": tool.name, "id": "revoked", "args": {"url": "https://public.test"}}, runtime=None)

        async def forbidden(_request):
            pytest.fail("A downgraded account cannot execute an already loaded MCP tool")

        result = await ApprovalMiddleware(control, child=child).awrap_tool_call(request, forbidden)
        assert isinstance(result, ToolMessage) and result.status == "error"
        assert await store.list() == []
        assert sum(session.call_tool.await_count for _, session in sessions) == 0
    finally:
        if engine is not None:
            await engine.dispose()
        reset_current_user(token)
