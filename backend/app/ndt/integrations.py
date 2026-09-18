"""Explicit web tools and configured MCP servers for the NDT runtime."""

from langchain_core.tools import BaseTool

from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.mcp.cache import get_cached_mcp_tools
from deerflow.reflection import resolve_variable
from deerflow.tools.mcp_metadata import tag_mcp_tool

WEB_TOOL_NAMES = {"web_search", "web_fetch"}
SANDBOX_TOOL_NAMES = {"bash", "ls", "glob", "grep", "read_file", "write_file", "str_replace"}
_ISOLATED_PROVIDERS = {
    "deerflow.community.aio_sandbox:AioSandboxProvider",
    "deerflow.community.aio_sandbox.aio_sandbox_provider:AioSandboxProvider",
}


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


def external_tools(app_config):
    tools = web_tools(app_config)
    if ExtensionsConfig.from_file().get_enabled_mcp_servers():
        for tool in get_cached_mcp_tools():
            tag_mcp_tool(tool)
            tools.append(tool)
    seen = {"ndt_action", "ask_clarification"}
    for tool in tools:
        if tool.name in seen:
            raise ValueError(f"Duplicate NDT tool: {tool.name}")
        seen.add(tool.name)
    return tools
