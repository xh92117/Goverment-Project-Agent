"""Server-only signals passed between NDT model middleware for a single call."""

from langchain.agents.middleware.types import ExtendedModelResponse, ModelResponse
from langgraph.runtime import Runtime


class ServerResponse(ModelResponse):
    """No model was invoked. Provider message metadata cannot grant a refund."""


class _UnsentCommand(ExtendedModelResponse):
    """Forward a settled request to the outer phase without marking the message."""


def response_body(response):
    return response.model_response if isinstance(response, ExtendedModelResponse) else response


def unsent_response(response, *, forward=False):
    """Return a normalized server reply, or None for a provider attempt."""
    body = response_body(response)
    if not isinstance(body, ServerResponse) and not isinstance(response, _UnsentCommand):
        return None
    plain = ModelResponse(result=body.result, structured_response=body.structured_response)
    if isinstance(response, ExtendedModelResponse):
        envelope = _UnsentCommand if forward else ExtendedModelResponse
        return envelope(model_response=plain, command=response.command)
    return response if forward else plain


class _ToolLock(str):
    """A caller-supplied context string must not select an internal review."""


def locked_tool(request):
    context = getattr(getattr(request, "runtime", None), "context", None)
    lock = context.get("__ndt_tool_lock") if isinstance(context, dict) else None
    return lock if isinstance(lock, _ToolLock) else None


def select_tools(request, *, tools, **updates):
    """Apply a tool choice and its instructions together, respecting prior locks."""
    if locked_tool(request):
        return request
    return request.override(tools=tools, **updates)


def bind_tool_schema(request, tool, *, messages):
    """Narrow the schema of the already selected review tool for its batch."""
    if locked_tool(request) and (request.tool_choice != tool.name or not request.tools):
        raise ValueError("Cannot rebind a different or unavailable tool")
    return request.override(tools=[tool], messages=messages)


def lock_tool(request, name, tools, *, choice=None):
    """Keep the lock local to this request, including when calls share a runtime."""
    runtime = request.runtime or Runtime()
    context = {**(runtime.context or {}), "__ndt_tool_lock": _ToolLock(name)}
    return select_tools(request, runtime=runtime.override(context=context), tools=tools, tool_choice=(choice or name) if tools else None)


def restrict_to_delivery(request):
    """The recovery permission boundary can only remove tools, even under a lock."""
    tools = [tool for tool in request.tools if getattr(tool, "name", None) in {"submit_delivery", "ndt_delivery", "report_source_review"}]
    return request.override(tools=tools, tool_choice=request.tool_choice if tools else None)
