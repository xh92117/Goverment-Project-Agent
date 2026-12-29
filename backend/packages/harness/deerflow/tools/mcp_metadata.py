"""MCP classification and locally bound identity, never a task authorization.

Remote metadata can classify a tool but cannot register its trusted identity.
Configuration imports stay inside checks so loaders can use this leaf module.
"""

from __future__ import annotations

import hashlib
import json
import weakref
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from langchain_core.tools import BaseTool

if TYPE_CHECKING:
    from deerflow.config.extensions_config import ExtensionsConfig, McpToolPolicy

MCP_TOOL_METADATA_KEY = "deerflow_mcp"
MCP_IDENTITY_METADATA_KEY = "deerflow_mcp_identity"


@dataclass(frozen=True)
class McpToolIdentity:
    server_name: str
    tool_name: str
    server_identity_sha256: str
    input_schema_sha256: str


@dataclass(frozen=True)
class _BoundTool:
    tool: weakref.ReferenceType[BaseTool]
    identity: McpToolIdentity
    adapted_schema_sha256: str


# BaseTool is unhashable. Weak references avoid retaining every task's wrappers.
_bound_tools: dict[int, _BoundTool] = {}


def _sha256(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")).hexdigest()


def _schema_sha256(tool: BaseTool) -> str:
    schema = tool.args_schema
    return _sha256(schema if isinstance(schema, dict) else schema.model_json_schema() if schema else {})


def mcp_server_identity(config: ExtensionsConfig, server_name: str) -> str:
    """Hash configured connection material, before rotating OAuth injection."""
    server = config.mcp_servers[server_name]
    connection = server.model_dump(include={"type", "command", "args", "env", "url", "headers", "oauth"}, mode="json")
    return _sha256({"server_name": server_name, "connection": connection, "interceptors": (config.model_extra or {}).get("mcpInterceptors")})


def _register(tool: BaseTool, identity: McpToolIdentity) -> BaseTool:
    tool.metadata = {**(tool.metadata or {}), MCP_TOOL_METADATA_KEY: True, MCP_IDENTITY_METADATA_KEY: asdict(identity)}
    key = id(tool)

    def release(ref: weakref.ReferenceType[BaseTool]) -> None:
        bound = _bound_tools.get(key)
        if bound is not None and bound.tool is ref:
            _bound_tools.pop(key, None)

    _bound_tools[key] = _BoundTool(weakref.ref(tool, release), identity, _schema_sha256(tool))
    return tool


def bind_mcp_tool(tool: BaseTool, *, server_name: str, config: ExtensionsConfig) -> BaseTool:
    """Only the per-server loader may bind the adapter's known server prefix."""
    prefix = f"{server_name}_"
    if not tool.name.startswith(prefix) or not tool.name[len(prefix):]:
        raise PermissionError("MCP tool name does not match its discovery server")
    identity = McpToolIdentity(server_name, tool.name[len(prefix):], mcp_server_identity(config, server_name), _schema_sha256(tool))
    return _register(tool, identity)


def _bound_identity(tool: BaseTool) -> McpToolIdentity:
    bound = _bound_tools.get(id(tool))
    if bound is None or bound.tool() is not tool:
        raise PermissionError("MCP tool has no trusted loader identity")
    identity = bound.identity
    if (not is_mcp_tool(tool) or (tool.metadata or {}).get(MCP_IDENTITY_METADATA_KEY) != asdict(identity)
            or tool.name != f"{identity.server_name}_{identity.tool_name}" or _schema_sha256(tool) != bound.adapted_schema_sha256):
        raise PermissionError("MCP tool identity or input schema changed")
    return identity


def copy_mcp_identity(source: BaseTool, target: BaseTool) -> BaseTool:
    """Preserve a real loader binding through a trusted local tool adapter.

    The remote schema remains pinned separately from the adapter's schema.
    Copying arbitrary metadata alone never registers an instance.
    """
    if id(source) in _bound_tools:
        return _register(target, _bound_identity(source))
    return target


def _current_identity(tool: BaseTool) -> tuple[McpToolIdentity, ExtensionsConfig]:
    from deerflow.config.extensions_config import ExtensionsConfig

    try:
        identity = _bound_identity(tool)
        config = ExtensionsConfig.from_file()  # No cached configuration is an authorization source.
        server = config.mcp_servers.get(identity.server_name)
        if server is None or not server.enabled or mcp_server_identity(config, identity.server_name) != identity.server_identity_sha256:
            raise PermissionError("MCP server was disabled or its connection changed")
        return identity, config
    except PermissionError:
        raise
    except Exception:
        # Configuration errors can contain secrets; expose only the fixed reason.
        raise PermissionError("MCP tool identity cannot be verified") from None


def current_mcp_identity(tool: BaseTool) -> McpToolIdentity:
    """Revalidate an instance against current local configuration or deny."""
    return _current_identity(tool)[0]


def mcp_read_policy(tool: BaseTool) -> McpToolPolicy | None:
    """Return a current exact read declaration, never permission to execute."""
    identity, config = _current_identity(tool)
    server_policy = config.mcp_tool_policies.get(identity.server_name)
    if server_policy is None or server_policy.server_identity_sha256 != identity.server_identity_sha256:
        return None
    policy = server_policy.tools.get(identity.tool_name)
    if policy is None or policy.effect != "read" or policy.input_schema_sha256 != identity.input_schema_sha256:
        return None
    return policy


def mcp_read_arguments_match(policy: McpToolPolicy | None, arguments: Mapping[str, Any]) -> bool:
    """Match a locally reviewed *public* call, not total task authorization.

    The controller must still check current identity/role, task read scope,
    source restrictions and budgets. A bare argument hash never permits export.
    """
    if policy is None or policy.effect != "read" or policy.resource_scope != "public" or policy.arguments_sha256 is None:
        return False
    try:
        return isinstance(arguments, Mapping) and _sha256(dict(arguments)) == policy.arguments_sha256
    except (TypeError, ValueError):
        return False


def tag_mcp_tool(tool: BaseTool) -> BaseTool:
    """Mark ``tool`` as MCP-sourced. Mutates in place and returns it for chaining."""
    tool.metadata = {**(tool.metadata or {}), MCP_TOOL_METADATA_KEY: True}
    return tool


def is_mcp_tool(tool: BaseTool) -> bool:
    """True when ``tool`` carries the MCP-source tag written by :func:`tag_mcp_tool`."""
    return (getattr(tool, "metadata", None) or {}).get(MCP_TOOL_METADATA_KEY) is True
