"""Actual expert tool bindings and authorization, without network or paid models."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

from app.ndt import worker_runner
import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
from pydantic import ValidationError
from test_ndt_integrations import configuration
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import experts
from app.ndt.configuration import validate_ndt_assets
from app.ndt.roles import EXPERT_SKILLS, READ_ONLY_OPERATIONS, bound_expert_names, migrate_search_skills
from app.ndt.tools import PlanNode
from deerflow.skills.parser import parse_skill_file
from deerflow.skills.tool_policy import filter_tools_by_skill_allowed_tools
from deerflow.skills.types import SkillCategory


OPTIONAL_WEB_EXPERTS = ["ndt-policy-expert", "ndt-plan-engineer", "ndt-data-analyst", "ndt-report-writer", "ndt-quality-reviewer"]


def public_tools():
    return [
        StructuredTool.from_function(lambda query: {"status": "no_results", "results": []}, name="web_search", description="Search public sources"),
        StructuredTool.from_function(lambda url: {"status": "ok", "content": "Public source content"}, name="web_fetch", description="Read public source"),
    ]


def test_all_fixed_experts_have_web_configuration_and_legacy_skills_migrate():
    config = configuration()
    bindings = validate_ndt_assets(config)
    assert set(bindings) == set(EXPERT_SKILLS)
    for name, binding in bindings.items():
        assert set(binding.tools) == {"web_search", "web_fetch"} | experts.expert_tool_names(name)
        assert binding.skills == [EXPERT_SKILLS[name], "web-research"]
    assert set(bound_expert_names(config, "web-research")) == set(EXPERT_SKILLS)
    assert bound_expert_names(config, "agent-reach") == []
    assert migrate_search_skills(["agent-reach", "ndt-multi-search", "ndt-standards-review"]) == ["ndt-standards-review", "web-research"]


@pytest.mark.parametrize("expert_name", OPTIONAL_WEB_EXPERTS)
def test_fixed_web_tools_are_enabled_only_for_authorized_task(ndt, monkeypatch, expert_name):
    model = CaptureModel(responses=[AIMessage(content="project work"),
        AIMessage(content="", tool_calls=[{"name": "web_search", "id": "search", "args": {"query": "public source"}}]),
        AIMessage(content="", tool_calls=[{"name": "research_progress", "id": "report",
            "args": {"outcome": "blocked", "summary": "web lookup incomplete", "gaps": ["Verify public source"]}}])])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools())
    original = worker_runner.SubagentExecutor
    calls = []

    def capture(config, tools, **kwargs):
        calls.append(tools)
        return original(config, tools, **kwargs)

    monkeypatch.setattr(worker_runner, "SubagentExecutor", capture)

    expected = {t.name for t in ndt.expert_tools(expert_name, allowed_operations=READ_ONLY_OPERATIONS)}
    expected |= {"web_search", "web_fetch", "research_progress"}

    async def run():
        local = await ndt.execute({"operation": "delegate", "expert": expert_name, "task": "Use project data"})
        assert local["state"] == "succeeded"
        assert set(model.bound_names) == expected
        assert "research" not in local["data"]
        online = await ndt.execute({
            "operation": "delegate", "expert": expert_name, "task": "Check public source",
            "allow_web": True, "web_research_depth": "focused", "research_goals": ["Verify public source"],
        })
        assert online["state"] == "succeeded"
        assert set(model.bound_names) == expected
        assert "research" in online["data"]
        record = next(row for row in await ndt.trace() if row["action_id"] == online["action_id"])
        assert record["references"]["allow_web"] is True
        assert "web_audit" in record["references"]
        assert not record["references"].get("automatic_local_check")

    asyncio.run(run())
    if expert_name == "ndt-quality-reviewer":
        assert not {"create_draft", "submit_analysis", "ndt_action"}.intersection(t.name for t in calls[-1])


def test_policy_expert_explicit_false_does_not_start_web_research(ndt, monkeypatch):
    model = CaptureModel(responses=[AIMessage(content="policy source needed")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model, integrations=public_tools())
    result = asyncio.run(ndt.execute({"operation": "delegate", "expert": "ndt-policy-expert", "task": "Local permission check", "allow_web": False}))
    assert result["state"] == "succeeded"
    assert set(model.bound_names) == {"web_search", "web_fetch", "research_progress"} | experts.expert_tool_names("ndt-policy-expert")
    assert not result["data"].get("research") and not result["data"].get("web_audit")


@pytest.mark.parametrize("expert_name", ["ndt-standards-expert", *OPTIONAL_WEB_EXPERTS])
def test_fixed_plan_research_options_do_not_require_an_individual_grant(expert_name):
    node = {"node_id": "lookup", "worker": expert_name, "task": "Check public source", "research_goals": ["Verify source"], "web_research_depth": "focused"}
    assert PlanNode.model_validate(node).allow_web is False
    assert PlanNode.model_validate({**node, "allow_web": True}).allow_web


def test_temporary_search_skill_preserves_other_authorized_tools():
    skill = parse_skill_file(Path(__file__).resolve().parents[2] / "skills/public/web-research/SKILL.md", SkillCategory.PUBLIC)
    selected = [SimpleNamespace(name=name) for name in ("web_search", "web_fetch", "get_project", "read_conversation_file")]
    assert filter_tools_by_skill_allowed_tools(selected, [skill]) == selected
    with pytest.raises(ValidationError, match="through tools"):
        PlanNode.model_validate({"node_id": "temporary", "worker": "temporary", "role": "reader", "task": "read", "allow_web": True})
