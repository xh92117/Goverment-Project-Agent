"""NDT graph assembly; Harness stays independent of application modules."""

from langchain.agents import create_agent
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage

from app.gateway.project_store import make_project_store
from app.ndt.datasets import DatasetService
from app.ndt.repositories import NdtRepository
from app.ndt.services import NdtProjectService
from app.ndt.tools import NdtTools
from deerflow.agents.lead_agent.agent import _get_runtime_config, _resolve_model_name
from deerflow.agents.middlewares.clarification_middleware import ClarificationMiddleware
from deerflow.agents.middlewares.loop_detection_middleware import LoopDetectionMiddleware
from deerflow.agents.middlewares.token_usage_middleware import TokenUsageMiddleware
from deerflow.agents.thread_state import ThreadState
from deerflow.config.agents_config import load_agent_config
from deerflow.config.app_config import get_app_config
from deerflow.config.paths import get_paths
from deerflow.config.runtime_paths import project_root
from deerflow.models import create_chat_model
from deerflow.persistence.engine import get_session_factory
from deerflow.runtime.user_context import require_current_user
from deerflow.tools.builtins import ask_clarification_tool


class NdtScopeMiddleware(AgentMiddleware):
    def __init__(self, tools):
        self.operations = tools

    async def abefore_agent(self, state, runtime):
        await self.operations.bind(has_history=any(isinstance(message, AIMessage) for message in state.get("messages", [])))
        return None

    async def awrap_model_call(self, request, handler):
        await self.operations.revalidate_evidence()
        return await handler(request)


def make_ndt_agent(config, *, app_config=None):
    cfg = _get_runtime_config(config)
    owner = str(require_current_user().id)
    project_id, thread_id = cfg.get("project_id"), cfg.get("thread_id")
    if not isinstance(project_id, str) or not project_id.strip() or len(project_id) > 255:
        raise ValueError("NDT requires a selected project")
    if not isinstance(thread_id, str) or not thread_id.strip() or len(thread_id) > 255:
        raise ValueError("NDT requires a conversation")
    factory = get_session_factory()
    if factory is None:
        raise RuntimeError("NDT persistence unavailable")
    app_config = app_config or get_app_config()
    agent_config = load_agent_config("ndt", user_id=owner)
    model_name = _resolve_model_name(cfg.get("model_name") or cfg.get("model") or agent_config.model, app_config=app_config)
    repository = NdtRepository(factory)
    projects = NdtProjectService(owner_user_id=owner, repository=repository, project_store=make_project_store(owner))
    datasets = DatasetService(owner=owner, repository=repository, projects=projects, paths=get_paths(), max_file_bytes=None)
    tools = NdtTools(datasets, factory, thread_id=thread_id, project_id=project_id)
    middlewares = [NdtScopeMiddleware(tools), TokenUsageMiddleware()]
    if app_config.loop_detection.enabled:
        middlewares.append(LoopDetectionMiddleware.from_config(app_config.loop_detection))
    middlewares.append(ClarificationMiddleware())
    # The shipped policy and Skill are code-reviewed, not user-editable SOUL/tool overrides.
    root = project_root()
    prompt = (root / "configs/ndt.SOUL.example.md").read_text(encoding="utf-8")
    prompt += "\n" + (root / "skills/public/ndt-workflow/SKILL.md").read_text(encoding="utf-8")
    return create_agent(
        model=create_chat_model(
            name=model_name, thinking_enabled=bool(cfg.get("thinking_enabled", True) and app_config.get_model_config(model_name).supports_thinking), reasoning_effort=cfg.get("reasoning_effort"), app_config=app_config, attach_tracing=False
        ),
        tools=[tools.tool(), ask_clarification_tool],
        middleware=middlewares,
        system_prompt=prompt,
        state_schema=ThreadState,
    )
