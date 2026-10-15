"""Offline regression: explicitly configured skills must load before any model call."""

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt
from test_ndt_orchestration import config as app_config


def test_non_research_workers_share_request_model_limit_and_leave_two_lead_calls():
    from langchain.agents import create_agent
    from langchain_core.messages import HumanMessage
    from app.ndt.research import ResearchMiddleware, ResearchRun
    from deerflow.config.subagents_config import ResearchBudgetConfig

    run = ResearchRun(ResearchBudgetConfig(max_model_calls=4))
    worker = CaptureModel(responses=[AIMessage(content="offline response", usage_metadata={"input_tokens": 5, "output_tokens": 5, "total_tokens": 10})])
    graph = create_agent(model=worker, tools=[], middleware=[ResearchMiddleware(run, batch=None)])
    async def execute():
        return await asyncio.gather(*(graph.ainvoke({"messages": [HumanMessage(content=f"Separate worker {index}")]}) for index in range(5)))
    results = asyncio.run(execute())
    assert len(worker.captured) == run.model_calls == 2
    assert sum(bool(result["messages"][-1].additional_kwargs.get("loop_termination")) for result in results) == 3
    assert run.model_attempt(lead=True) and run.model_attempt(lead=True) and not run.model_attempt(lead=True)


@pytest.mark.parametrize("body", [None, " \n\t", "---\nname: required\ndescription: Required instructions\nallowed-tools: []\n---\n \n"])
@pytest.mark.parametrize("required", [True, False])
def test_required_missing_or_empty_body_stops_before_model_optional_discovery_remains_usable(ndt, monkeypatch, tmp_path, body, required):
    worker = CaptureModel(responses=[AIMessage(content="offline model executed")])
    _, executor_module = real_delegate(ndt, monkeypatch, worker)
    path = tmp_path / "SKILL.md"
    if body is not None:
        path.write_text(body, encoding="utf-8")
    skill = SimpleNamespace(name="required", skill_file=path, allowed_tools=[])
    executor = executor_module.SubagentExecutor(executor_module.SubagentConfig(
        name="required-skill-audit", description="Offline skill check", tools=[], skills=["required"] if required else None),
        tools=[], app_config=app_config(), parent_model="test", thread_id="skill-body-audit", runtime_context={"user_id": ndt.owner})
    async def loaded_metadata():
        return [skill]
    monkeypatch.setattr(executor, "_load_skills", loaded_metadata)
    result = asyncio.run(executor._aexecute("Do the assigned work"))
    if required:
        assert result.status == executor_module.SubagentStatus.FAILED
        assert not worker.captured, "No provider/model call may begin without an explicitly required skill body"
    else:
        assert result.status == executor_module.SubagentStatus.COMPLETED
        assert len(worker.captured) == 1
