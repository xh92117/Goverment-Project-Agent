"""Server-owned inputs for one tool invocation or one DAG node attempt."""

from collections.abc import Awaitable, Callable
from copy import copy
from dataclasses import dataclass, is_dataclass, replace
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from langchain_core.tools import BaseTool

    from app.ndt.approvals import ApprovalRuntime
    from app.ndt.planning import DependencyReadProgress


@dataclass(frozen=True, slots=True)
class WorkerExecutionContext:
    owner: str = ""
    thread_id: str = ""
    project_id: str = ""
    parent_tool_call_id: str = ""
    approval_runtime: "ApprovalRuntime | None" = None
    node_contract: dict[str, Any] | None = None
    node_identity: str = ""
    dependency_reader: "BaseTool | None" = None
    dependency_progress: "DependencyReadProgress | None" = None
    on_unknown_effect: Callable[[str, str | None], Awaitable[None]] | None = None

    @classmethod
    def admitted(cls, control, call_id):
        store = control.store
        return cls(store.owner, store.thread_id, store.project_id, call_id, control)

    def bind(self, runtime=None):
        """Copy ToolRuntime per invocation. Never modify graph state or shared run context."""
        bound = copy(runtime) if runtime is not None else SimpleNamespace(tool_call_id=None)
        bound.context = {**(getattr(runtime, "context", None) or {}), "__ndt_execution": self}
        return bound

    def bind_request(self, request):
        runtime = self.bind(getattr(request, "runtime", None))
        if is_dataclass(request):
            return replace(request, runtime=runtime)
        bound = copy(request)
        bound.runtime = runtime
        return bound


def execution_of(runtime):
    execution = (getattr(runtime, "context", None) or {}).get("__ndt_execution")
    return execution if isinstance(execution, WorkerExecutionContext) else WorkerExecutionContext()
