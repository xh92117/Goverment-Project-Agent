"""The user's explicit coverage and current project registration bound document scope."""

import asyncio

import pytest
from langchain.agents.middleware import ModelResponse
from langchain_core.messages import AIMessage, HumanMessage
from test_ndt_auto_delegation import request
from test_ndt_stage4 import gateway as gateway  # noqa: F401
from test_ndt_stage7 import ndt as ndt  # noqa: F401

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.delivery_goals import RouteGoal, assess_request, bind_dispatch, resolve_registered_project_specimens


@pytest.mark.parametrize("task", [
    "请为本项目登记的全部试件起草检测方案",
    "给当前项目里所有已登记的试件生成报告",
    "本项目登记的每一根模型桩都须列入检测方案",
    "把本项目登记的试件全部列入检测方案",
    "Draft a plan for all specimens currently registered in this project",
])
def test_explicit_full_scope_uses_authorized_rows(task):
    goals = assess_request(task, [RouteGoal(task=task, need="project", output="plan", operation="preview",
        constraints={"all_registered": True})])
    resolved, = resolve_registered_project_specimens(goals, ["P-2", "P-1"])
    assert resolved.registered_specimen_scope
    assert resolved.required_rows == ("P-2", "P-1")


@pytest.mark.parametrize("task", [
    "本项目全部登记试件均已有检测记录。仅为 P-1 起草方案",
    "不要为本项目登记的全部试件起草检测方案，只做 P-1",
    "请为 P-1 生成方案，示例有“为本项目登记的全部试件生成报告”",
    "如果为本项目登记的全部试件起草方案，需要什么资料",
    "请为本项目登记的全部试件生成报告，但无需列出试件编号，只要汇总",
    "对本项目登记的全部试件起草方案，但排除试件 P-2",
    "请为本项目的部分登记试件生成方案",
    "请为其他项目登记的全部试件生成方案",
])
def test_scope_stays_unexpanded_when_the_user_does_not_request_all_registered_rows(task):
    goals = assess_request(task, [RouteGoal(task=task, need="project", output="plan", operation="preview")])
    resolved, = resolve_registered_project_specimens(goals, ["P-1", "P-2"])
    assert not resolved.registered_specimen_scope
    assert resolved.required_rows == ()


@pytest.mark.parametrize("task", [
    "仅为试件 P-1 起草检测方案",
    "对本项目登记的全部试件起草方案，但排除 P-2，明确列出 P-1",
])
def test_explicit_subset_uses_its_own_rows(task):
    goals = assess_request(task, [RouteGoal(task=task, need="project", output="plan", operation="preview", required_rows=["P-1"])])
    resolved, = resolve_registered_project_specimens(goals, ["P-1", "P-2"])
    assert resolved.required_rows == ("P-1",)


def test_scope_is_project_supplied_and_only_used_for_the_assigned_document():
    task, context, sibling = "起草检测方案", "检测范围：本项目登记的全部试件", "回顾现场数据格式"
    goals = assess_request(f"{task}。\n{context}。\n{sibling}", [
        RouteGoal(task=task, context=[context], need="self_contained", output="plan", operation="preview", constraints={"all_registered": True}),
        RouteGoal(task=sibling, need="project", output="answer", operation="read"),
    ])
    first, other = resolve_registered_project_specimens(goals, ["C-1", "C-2"])
    assert first.need == "project" and first.required_rows == ("C-1", "C-2") and other.required_rows == ()
    node = {"node_id": "draft", "worker": "ndt-plan-engineer", "task": task, "user_goal_ids": ["g1"]}
    binding, = bind_dispatch([first, other], {"operation": "plan", "nodes": [node]})["nodes"]
    assert binding["document_acceptance"]["required_rows"] == ["C-1", "C-2"]


def test_scope_conflict_missing_registration_and_stale_scope_are_blocked():
    draft = "对本项目登记的全部试件起草方案，必须列明 P-3"
    data, standard = "据此处理数据", "查标准"
    goals = assess_request(f"{draft}。\n{data}。\n{standard}", [
        RouteGoal(task=draft, need="project", output="plan", operation="preview", required_rows=["P-3"], constraints={"all_registered": True}),
        RouteGoal(task=data, need="project", output="analysis", operation="compute", depends_on=[1]),
        RouteGoal(task=standard, need="standard", output="standard_evidence", operation="read"),
    ])
    resolved = resolve_registered_project_specimens(goals, ["P-1", "P-2"])
    assert [goal.need for goal in resolved] == ["unavailable", "unavailable", "standard"]
    assert "与本项目登记清单不一致" in resolved[0].reason

    draft = "为本项目登记的全部试件起草方案"
    route = RouteGoal(task=draft, need="project", output="plan", operation="preview", constraints={"all_registered": True})
    goals = assess_request(draft, [route])
    missing, = resolve_registered_project_specimens(goals, None)
    assert missing.need == "unavailable" and "尚未登记" in missing.reason
    stale, = resolve_registered_project_specimens(goals, ["P-1", "P-2"], previously_bound={"g1": ["P-1"]})
    assert stale.need == "unavailable" and "范围已变化" in stale.reason
    unchanged, = resolve_registered_project_specimens(goals, ["P-2", "P-1"], previously_bound={"g1": ["P-1", "P-2"]})
    assert unchanged.required_rows == ("P-2", "P-1")


def test_project_intake_uses_and_rechecks_server_registration(gateway, ndt):
    url = "/api/ndt/projects/ndt-project"
    metadata = {"schema_version": "1.1.0", "method": "low_strain", "specimen_ids": ["REG-01", "REG-02"]}
    registered = gateway.client.patch(url, json={"expected_version": 1, "metadata": metadata},
                                      headers={"Idempotency-Key": "initial-scope"})
    assert registered.status_code == 200, registered.text
    task = "请为本项目登记的全部试件起草检测方案"
    user = HumanMessage(content=task, id="registered-scope-turn")
    # Keep this replay fixture on the historical envelope; the server binds the rows.
    proposed = AIMessage(content="", tool_calls=[{"id": "route", "name": "ndt_delivery", "args": {
        "kind": "route", "routes": [{"role": "outcome", "outcome_basis": "起草覆盖登记范围的方案", "task": task,
            "need": "project", "output": "plan", "operation": "preview", "constraints": {"all_registered": True}}],
    }}])
    middleware = FormalDraftDelegationMiddleware(operations=ndt, project_intake=True)

    async def classify(model_request):
        assert proposed.tool_calls[0]["name"] in {t.name for t in model_request.tools}
        return ModelResponse(result=[proposed])

    progress = asyncio.run(middleware.awrap_model_call(request([user]), classify)).result[-1]
    snapshot = progress.additional_kwargs["ndt_goal_progress"]
    assert snapshot["registered_specimen_rows"] == {"g1": ["REG-01", "REG-02"]}
    assert "required_rows" not in snapshot["goals"][0]

    async def plan(model_request):
        instructions = [msg.text for msg in model_request.messages if msg.name == "user_goals"]
        assert '"required_rows": ["REG-01", "REG-02"]' in instructions[0]
        return ModelResponse(result=[AIMessage(content="", tool_calls=[{"id": "plan", "name": "ndt_action", "args": {
            "action": {"operation": "plan", "nodes": [{"node_id": "draft", "worker": "ndt-plan-engineer",
                "task": task, "user_goal_ids": ["g1"]}]},
        }}])])

    dispatch = asyncio.run(middleware.awrap_model_call(request([user, progress]), plan)).result[-1]
    assert dispatch.tool_calls[0]["args"]["action"]["nodes"][0]["document_acceptance"]["required_rows"] == ["REG-01", "REG-02"]

    changed = gateway.client.patch(url, json={"expected_version": 2, "metadata": {**metadata, "specimen_ids": ["REG-03"]}},
                                   headers={"Idempotency-Key": "changed-scope"})
    assert changed.status_code == 200, changed.text

    async def must_not_dispatch(_request):
        pytest.fail("A changed registration cannot resume the old full-scope goal")

    blocked = asyncio.run(middleware.awrap_model_call(request([user, progress]), must_not_dispatch)).result[-1]
    assert "试件范围已变化" in blocked.text
    assert not blocked.tool_calls
