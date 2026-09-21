"""Explicit web tools and configured MCP servers for the NDT runtime."""

import json
import re

from langchain_core.tools import BaseTool, StructuredTool

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.cache import get_cached_mcp_tools
from deerflow.reflection import resolve_variable
from deerflow.runtime.user_context import get_current_user
from deerflow.tools.mcp_metadata import tag_mcp_tool

WEB_TOOL_NAMES = {"web_search", "web_fetch"}
SANDBOX_TOOL_NAMES = {"bash", "ls", "glob", "grep", "read_file", "write_file", "str_replace"}
_ISOLATED_PROVIDERS = {
    "deerflow.community.aio_sandbox:AioSandboxProvider",
    "deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider",
}


class WebLookupUnavailable(RuntimeError):
    """The server has no configured public web search/fetch capability."""


def isolated_execution_enabled(app_config):
    # LocalSandboxProvider is a host filesystem adapter, not an isolation boundary.
    return app_config.sandbox.use in _ISOLATED_PROVIDERS


def temporary_tools(app_config, integrations=()):
    """Server-owned capability catalog; a generated role cannot expand it."""
    forbidden = {"ndt_action", "ask_clarification", "task", "delegate", "delegate_temporary", "setup_agent", "update_agent", "skill_manage", *SANDBOX_TOOL_NAMES}
    result = {tool.name: tool for tool in integrations if tool.name not in forbidden}
    if isolated_execution_enabled(app_config):
        from deerflow.sandbox import tools as sandbox_tools

        result.update({name: getattr(sandbox_tools, f"{name}_tool") for name in sorted(SANDBOX_TOOL_NAMES)})
    return result


def web_tools(app_config):
    tools = []
    for config in app_config.tools:
        if config.group == "web" and config.name in WEB_TOOL_NAMES:
            tool = resolve_variable(config.use, BaseTool)
            if tool.name != config.name:
                raise ValueError(f"NDT web tool name mismatch: {config.name}")
            tools.append(tool)
    return tools


def search_scoped_web_tools(selected, *, task: str = ""):
    """Allow fetching search results and exact public URLs supplied in the task."""
    approved_urls = {
        match.rstrip(".,;:!?)]}，。；：！？）】》")
        for match in re.findall(r"https?://[^\s<>\"']+", task)
    }
    scoped = []
    for original in selected:
        if original.name == "web_search":
            async def search(_tool=original, **kwargs):
                query = kwargs.get("query")
                if not isinstance(query, str) or not query.strip() or len(query) > 200 or "\n" in query:
                    return json.dumps({"error": "Use a short public search query without project data.", "results": []})
                result = await _tool.ainvoke(kwargs)
                try:
                    payload = result if isinstance(result, dict) else json.loads(result)
                    approved_urls.update(item["url"] for item in payload.get("results", []) if isinstance(item, dict) and isinstance(item.get("url"), str))
                except (TypeError, ValueError, KeyError):
                    pass
                return result

            scoped.append(StructuredTool(
                name=original.name,
                description=original.description + " In this task, use a short public query of at most 200 characters; omit private project data.",
                args_schema=original.args_schema,
                coroutine=search,
            ))
        elif original.name == "web_fetch":
            async def fetch(_tool=original, **kwargs):
                if kwargs.get("url") not in approved_urls:
                    return "Fetch blocked: search for this exact public URL in the current task first."
                return await _tool.ainvoke(kwargs)

            scoped.append(StructuredTool(
                name=original.name,
                description=original.description + " In this task, first use web_search; an exact public URL explicitly supplied in the assignment may also be fetched.",
                args_schema=original.args_schema,
                coroutine=fetch,
            ))
        else:
            scoped.append(original)
    return scoped


def external_tools(app_config):
    tools = web_tools(app_config)
    # MCP servers are configured globally; without per-user grants only admins may receive them.
    user = get_current_user()
    if user is not None and getattr(user, "system_role", "user") == "admin" and ExtensionsConfig.from_file().get_enabled_mcp_servers():
        for tool in get_cached_mcp_tools():
            tag_mcp_tool(tool)
            tools.append(tool)
    seen = {"ndt_action", "ask_clarification"}
    for tool in tools:
        if tool.name in seen:
            raise ValueError(f"Duplicate NDT tool: {tool.name}")
        seen.add(tool.name)
    return tools
