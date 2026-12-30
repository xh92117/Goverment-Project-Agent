"""One inspectable configuration source for the restricted NDT runtime."""

from dataclasses import asdict

from app.ndt.experts import expert_configs, expert_tool_names, load_expert_prompts, validate_expert_skills, web_skill_available
from app.ndt.integrations import WEB_TOOL_NAMES, external_tools, isolated_execution_enabled, temporary_tools
from app.ndt.roles import ORCHESTRATOR_OPERATIONS
from deerflow.agents.runtime import _resolve_model_name
from deerflow.config.agents_config import load_agent_config, resolve_agent_dir
from deerflow.config.app_config import AppConfig
from deerflow.config.extensions_config import ExtensionsConfig
from deerflow.config.runtime_paths import project_root
from deerflow.skills.storage import get_or_new_skill_storage
from deerflow.tools.ndt_protocol import LEAD_TOOLS


def validate_ndt_assets(app_config, *, validate_skills=True, unavailable=None):
    root = project_root()
    soul = root / "configs/ndt.SOUL.example.md"
    workflow = root / "skills/public/ndt-workflow/SKILL.md"
    experts = root / "configs/ndt.experts.yaml"
    for asset in (soul, workflow, experts):
        if not asset.read_text(encoding="utf-8").strip():
            raise ValueError(f"Empty NDT resource: {asset}")
    prompts = load_expert_prompts(experts)
    return expert_configs(prompts, app_config, validate_skills=validate_skills, unavailable=unavailable)


def effective_ndt_config(owner, app_config):
    from deerflow.config.memory_config import user_memory_config
    from deerflow.config.summarization_config import user_summarization_config

    memory = user_memory_config(app_config.memory, owner)
    agent = load_agent_config("ndt", user_id=owner)
    experts = validate_ndt_assets(app_config, validate_skills=False)
    available = {skill.name: skill for skill in get_or_new_skill_storage(app_config=app_config).load_skills()}
    errors = {}
    for expert in experts.values():
        try:
            validate_expert_skills(expert, available)
        except ValueError as exc:
            errors[expert.name] = str(exc)
    model = _resolve_model_name(agent.model, app_config=app_config) if app_config.models else None
    integrations = external_tools(app_config)
    if not web_skill_available(available):
        integrations = [tool for tool in integrations if tool.name not in WEB_TOOL_NAMES]
    web = [tool.name for tool in integrations if tool.name in WEB_TOOL_NAMES]
    servers = list(ExtensionsConfig.from_file().get_enabled_mcp_servers())
    return {
        "model": model,
        "description": agent.description,
        "config_source": str(AppConfig.resolve_config_path()),
        "extensions_source": str(ExtensionsConfig.resolve_config_path()),
        "agent_config_source": str(resolve_agent_dir("ndt", user_id=owner) / "config.yaml"),
        "soul_source": str(resolve_agent_dir("ndt", user_id=owner) / "SOUL.md"),
        "mandatory_workflow": str(project_root() / "skills/public/ndt-workflow/SKILL.md"),
        "subagents_enabled": app_config.subagents.enabled,
        "experts": [{**asdict(config), "model": model if config.model == "inherit" else config.model} for config in experts.values()],
        "configuration_errors": list(errors.values()),
        "skill_usage": [
            {
                "name": skill.name,
                "required": skill.name == "ndt-workflow",
                "used_by": ["ndt"] if skill.name == "ndt-workflow" else [name for name, expert in experts.items() if skill.name in (expert.skills or [])],
                "effective": skill.name == "ndt-workflow" or (skill.enabled and app_config.subagents.enabled and any(
                    expert.name not in errors and skill.name in (expert.skills or []) for expert in experts.values())),
            }
            for skill in available.values()
        ],
        "summarization_enabled": user_summarization_config(app_config.summarization, owner).enabled,
        "capabilities": {
            "tools": [*(LEAD_TOOLS if app_config.subagents.enabled else ("create_plan", "inspect_plan", "resume_plan")), "ask_clarification"],
            "main_operations": sorted(ORCHESTRATOR_OPERATIONS if app_config.subagents.enabled else {"plan"}),
            "main_skills": ["ndt-workflow"],
            "mcp_supported": True,
            "mcp": bool(servers),
            "mcp_servers": servers,
            "memory": memory.enabled,
            "memory_injection": memory.enabled and memory.injection_enabled,
            "memory_scope": "user/project",
            "online_policy_search": {"web_search", "web_fetch"}.issubset(web),
            "temporary_workers": app_config.subagents.enabled,
            "temporary_worker_tools": sorted({*expert_tool_names("temporary"), *temporary_tools(app_config, integrations)}) if app_config.subagents.enabled else [],
            "isolated_code_execution": isolated_execution_enabled(app_config),
        },
        "override_source": "config.yaml: subagents.agents.<expert-name>; custom_agents does not add NDT roles",
    }
