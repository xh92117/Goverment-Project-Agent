"""Regression contracts for the NDT business migration (no model/network calls)."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from _router_auth_helpers import make_authed_test_app
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.configuration import validate_ndt_assets
from app.ndt.experts import validate_expert_skills
from app.ndt.roles import EXPERT_SKILLS, READ_ONLY_OPERATIONS, expert_skill_names
from deerflow.config.skills_config import SkillsConfig
from deerflow.skills.storage import get_or_new_skill_storage

ROOT = Path(__file__).resolve().parents[2]


def config():
    result = _make_app_config([_make_model("test", supports_thinking=False)])
    result.skills.path = str(ROOT / "skills")
    return result


def test_clean_process_validates_resources_and_all_default_expert_skills():
    code = """
import asyncio
from app.ndt.configuration import validate_ndt_assets
from deerflow.config.app_config import get_app_config
from deerflow.subagents.executor import SubagentExecutor
config = get_app_config()
experts = validate_ndt_assets(config)
assert len(experts) == 6
for expert in experts.values():
    executor = SubagentExecutor(expert, [], app_config=config, parent_model="test")
    selected = asyncio.run(executor._load_skills())
    assert [skill.name for skill in selected] == expert.skills
    assert asyncio.run(executor._load_skill_messages(selected))
expert.skills = ["ndt-missing"]
try:
    asyncio.run(SubagentExecutor(expert, [], app_config=config, parent_model="test")._load_skills())
except ValueError:
    pass
else:
    raise AssertionError("missing explicit skill was silently ignored")
"""
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT / "backend", env=os.environ.copy(), capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, result.stderr
    experts = validate_ndt_assets(config())
    assert {name: value.skills for name, value in experts.items()} == {name: expert_skill_names(name) for name in EXPERT_SKILLS}
    assert all("ask_clarification" not in expert.tools for expert in experts.values())


def test_default_discovery_is_ndt_only_and_archives_require_opt_in(monkeypatch):
    monkeypatch.delenv("NDT_LEGACY_ENABLED", raising=False)
    monkeypatch.delenv("NDT_DEVELOPMENT_SKILLS_ENABLED", raising=False)
    storage = get_or_new_skill_storage(skills_path=ROOT / "skills")
    names = {skill.name for skill in storage.load_skills(enabled_only=True)}
    # The IAE software skill is selected by the analyst for matching inputs.
    assert names == {"ndt-workflow", "web-research", "ndt-iae-impact-echo", *EXPERT_SKILLS.values()}
    # Removed skills must disappear from discovery, not merely be disabled.
    assert {skill.name for skill in storage.load_skills(enabled_only=False)} == names
    assert not (ROOT / "skills/public/agent-reach").exists()
    assert not (ROOT / "skills/public/deerflow-web").exists()
    monkeypatch.setenv("NDT_LEGACY_ENABLED", "true")
    monkeypatch.setenv("NDT_DEVELOPMENT_SKILLS_ENABLED", "true")
    # Archived files are no longer shipped under the application skills root.
    assert {skill.name for skill in storage.load_skills(enabled_only=True)} == names


@pytest.mark.parametrize("kind", ["missing", "disabled", "wrong-tools", "legacy", "empty"])
def test_invalid_expert_bindings_fail_explicitly(kind):
    app_config = config()
    expert = validate_ndt_assets(app_config)["ndt-plan-engineer"]
    available = {skill.name: skill for skill in get_or_new_skill_storage(app_config=app_config).load_skills()}
    name = EXPERT_SKILLS[expert.name]
    if kind == "missing":
        available.pop(name)
    elif kind == "disabled":
        available[name].enabled = False
    elif kind == "wrong-tools":
        available[name].allowed_tools = ["read_file"]
    elif kind == "legacy":
        expert.skills = ["gov-proposal-topic-planning"]
    else:
        expert.skills = []
    with pytest.raises(ValueError):
        validate_expert_skills(expert, available)


def test_quality_reviewer_cannot_create_wait_actions(ndt):
    tool = ndt.tool(allowed_operations=READ_ONLY_OPERATIONS)
    action = {"operation": "wait_parameters", "dataset_id": "missing", "expected_version": 1}
    with pytest.raises(ValidationError):
        asyncio.run(tool.ainvoke({"action": action}))
    result = asyncio.run(ndt.execute(action, allowed_operations=READ_ONLY_OPERATIONS))
    assert result["error_code"] == "permission_denied"
    read = asyncio.run(tool.ainvoke({"action": {"operation": "capabilities"}}))
    assert read["state"] == "succeeded"
    assert read["data"]["recipes"] == []


@pytest.mark.parametrize("title,category", [("冲击回波检测报告模板", "报告模板"), ("无损检测现场测点布置图", "测点图"), ("冲击回波仪器校准记录", "仪器与校准"), ("冲击回波检测方案", "检测方案"), ("检测报告案例", "历史检测案例")])
def test_materials_classification_and_document_types(title, category):
    from deerflow.knowledge.generator import _infer_document_type
    from deerflow.knowledge.organizer import _match_rule, organize_options_from_config

    rules = organize_options_from_config({}).category_rules
    actual = _match_rule(identity_text=title, preview="", rules=rules, default="未分类")
    assert actual == category
    assert _infer_document_type(actual, title, title + ".md").startswith("ndt_")


def test_unsupported_skills_enabled_is_rejected():
    with pytest.raises(ValidationError):
        SkillsConfig(enabled=False)


def test_legacy_execution_requires_explicit_opt_in(monkeypatch):
    from app.gateway.services import resolve_agent_factory

    monkeypatch.delenv("NDT_LEGACY_ENABLED", raising=False)
    with pytest.raises(HTTPException) as error:
        resolve_agent_factory("government-project-declaration")
    assert error.value.status_code == 409
    monkeypatch.setenv("NDT_LEGACY_ENABLED", "true")
    assert callable(resolve_agent_factory("government-project-declaration"))


def test_binding_api_validates_persists_and_rejects_non_admin(tmp_path, monkeypatch):
    from app.gateway.routers import ndt_projects
    from deerflow.config.app_config import AppConfig

    app_config = config()
    path = tmp_path / "config.yaml"
    path.write_text("models: []\nsubagents:\n  agents:\n    ndt-plan-engineer:\n      max_turns: 7\n", encoding="utf-8")
    monkeypatch.setattr("deerflow.config.app_config.get_app_config", lambda: app_config)
    monkeypatch.setattr(AppConfig, "resolve_config_path", classmethod(lambda cls: path))
    app = make_authed_test_app(user_factory=lambda: SimpleNamespace(system_role="admin"))
    app.include_router(ndt_projects.router)
    url = "/api/ndt/experts/ndt-plan-engineer/skills"
    with TestClient(app) as client:
        assert client.put(url, json={"skills": ["ndt-missing"]}).status_code == 422
        assert client.put(url, json={"skills": ["ndt-inspection-planning"]}).status_code == 200
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert saved["subagents"]["agents"]["ndt-plan-engineer"] == {"max_turns": 7, "skills": ["ndt-inspection-planning"]}
    app = make_authed_test_app()
    app.include_router(ndt_projects.router)
    with TestClient(app) as client:
        assert client.put(url, json={"skills": ["ndt-inspection-planning"]}).status_code == 403


@pytest.mark.parametrize("name", ["ndt-workflow", "ndt-inspection-planning"])
def test_required_and_bound_skills_cannot_be_disabled(name):
    from app.gateway.deps import get_config
    from app.gateway.routers import skills

    app = make_authed_test_app(user_factory=lambda: SimpleNamespace(system_role="admin"))
    app.dependency_overrides[get_config] = config
    app.include_router(skills.router)
    with TestClient(app) as client:
        result = client.put(f"/api/skills/{name}", json={"enabled": False})
    assert result.status_code == 409
