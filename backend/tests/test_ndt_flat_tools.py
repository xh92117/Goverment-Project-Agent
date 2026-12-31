"""P2 contracts at the model, execution, checkpoint and public event boundaries."""

import asyncio
import json
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage
from pydantic import ValidationError
from test_ndt_orchestration import config
from test_ndt_phase_approvals import setup
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt
from test_ndt_web_switch import public_tools

from app.ndt.approvals import ApprovalMiddleware, digest
from app.ndt.delegation import DelegationTrace
from app.ndt.experts import expert_tool_names
from app.ndt.research import ResearchRun
from app.ndt.roles import EXPERT_SKILLS, READ_ONLY_OPERATIONS
from app.ndt.tool_protocol import REQUEST_TOOLS, action_call, action_of
from app.ndt.tools import ACTION_TYPES, ActionInput, NdtTools, SoftwareMatchInput, SoftwarePreflightInput, SubmitInput
from app.ndt.web_access import WebResearchSession
from deerflow.runtime.serialization import serialize_lc_object
from deerflow.tools.ndt_protocol import EXPERT_NAMES, LEAD_TOOLS, NATIVE_MESSAGES


def _assert_narrow_schema(item):
    if isinstance(item, dict):
        for key, value in item.items():
            if key in {"oneOf", "anyOf"}:
                assert len(value) < 30
            _assert_narrow_schema(value)
    elif isinstance(item, list):
        for value in item:
            _assert_narrow_schema(value)


def test_model_catalog_has_narrow_commands_and_rejects_cross_command_arguments(ndt):
    exposed = {tool.name: tool for tool in ndt.lead_tools()}
    assert set(exposed) == {"delegate_expert", "delegate_temporary", "create_plan", "inspect_plan", "resume_plan"}
    for tool in exposed.values():
        schema = tool.tool_call_schema.model_json_schema()
        assert not {"runtime", "action", "operation", "document_acceptance"} & schema["properties"].keys()
        assert "document_acceptance" not in json.dumps(schema)
        _assert_narrow_schema(schema)

    for name, args in (
        ("delegate_expert", {"expert": "ndt-quality-reviewer", "task": "read", "write_operations": ["create_draft"]}),
        ("delegate_temporary", {"role": "editor", "task": "edit", "operation": "delegate"}),
        ("create_plan", {"nodes": []}),
        ("create_plan", {"nodes": [{"node_id": "n", "worker": "ndt-standards-expert", "task": "read",
                                    "acceptance": "ndt_action_verified", "required_operations": ["search"]}]}),
        ("inspect_plan", {"plan_id": "c" * 32, "retry_nodes": ["n"]}),
        ("resume_plan", {"plan_id": "c" * 32}),
    ):
        with pytest.raises(ValidationError):
            exposed[name].args_schema.model_validate(args)
    assert asyncio.run(exposed["inspect_plan"].ainvoke({"list_saved": True}))["state"] == "succeeded"


def test_project_scope_intersects_role_assignment_and_draft_kind(ndt):
    for role in (*EXPERT_SKILLS, "temporary"):
        tools = ndt.expert_tools(role)
        assert len(tools) == len({tool.name for tool in tools})
        assert {tool.name for tool in tools} == expert_tool_names(role)
        assert not {tool.name for tool in tools}.intersection(LEAD_TOOLS.keys() | {"ndt_action"})
    operations = {op for model in ACTION_TYPES for op in get_args(model.model_fields["operation"].annotation)}
    retired = {"search", "evidence", "materials_search", "materials_read", "lookup_public_standards"}
    assert not retired.intersection(operations | READ_ONLY_OPERATIONS)
    assigned = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id,
                        expert_role="ndt-report-writer", assigned_operations=["draft_create"])
    assert not assigned.lead_tools() and not assigned.expert_tools("ndt-plan-engineer")
    tools = {t.name: t for t in assigned.expert_tools("ndt-report-writer")}
    assert "create_draft" in tools and not {"update_draft", "publish_result", "submit_analysis"} & tools.keys()
    with pytest.raises(ValidationError):
        tools["create_draft"].args_schema.model_validate({"idempotency_key": "wrong-kind",
            "draft": {"kind": "plan", "title": "Project plan", "content": "Use the assigned project."}})


def test_flat_project_read_records_one_durable_action(ndt):
    trace = DelegationTrace("job")
    runtime = SimpleNamespace(context={"ndt_delegation_trace": trace}, tool_call_id="read")
    read, = ndt.expert_tools("temporary", allowed_operations={"project"})
    assert read.name == "get_project" and read.tool_call_schema.model_json_schema()["properties"] == {}
    result = asyncio.run(read.ainvoke({"runtime": runtime}))
    action, = trace.snapshot()
    assert result["state"] == action["state"] == "succeeded" and action["operation"] == "project"
    assert result["action_id"] == action["action_id"] == asyncio.run(ndt.trace())[0]["action_id"]


_DATA = {"dataset_id": "sample", "dataset_version": 2, "raw_sha256": "a" * 64, "input_manifest_sha256": "b" * 64}
_PACKAGE = {"software_version": "1.0", "package_sha256": "c" * 64}
_MATCH = {"goal": "check material", "inputs": [_DATA]}
_PREFLIGHT = {**_PACKAGE, "software_id": "test", "operation_id": "analyze", "inputs": [_DATA]}
_SUBMIT = {**_PACKAGE, **_DATA, "recipe_id": "test", "recipe_version": "1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("name,model,operation,body,outer", [
    ("match_software", SoftwareMatchInput, "software_match", _MATCH, {}),
    ("preflight_software", SoftwarePreflightInput, "software_preflight", _PREFLIGHT, {}),
    ("submit_analysis", SubmitInput, "submit", _SUBMIT, {"idempotency_key": " same-key "}),
])
async def test_analysis_wire_matches_legacy_action_approval_and_audit(ndt, monkeypatch, name, model, operation, body, outer):
    tool = next(t for t in ndt.expert_tools("ndt-data-analyst") if t.name == name)
    schema = tool.tool_call_schema.model_json_schema()
    request_schema = model.model_fields["request"].annotation.model_json_schema()
    props = schema["properties"]
    assert props.keys() == request_schema["properties"].keys() | outer.keys()
    assert "request" not in props and all(props[k] == v for k, v in request_schema["properties"].items())
    assert schema.get("$defs") == request_schema.get("$defs")
    assert set(schema.get("required", [])) == set(request_schema.get("required", [])) | outer.keys()
    internal = {"operation": operation, "request": body, **outer}
    expected = ActionInput(action=internal).action
    legacy = action_call(internal, "old", legacy=True)
    call = action_call(internal, "new")
    assert call == {"name": name, "args": {**body, **outer}, "id": "new"}
    before = digest(call["args"])
    assert action_of(legacy) == action_of(call) == internal
    assert legacy["args"] == {"action": internal}
    monkeypatch.setattr(ndt.datasets, "get", AsyncMock(return_value=SimpleNamespace(dataset_id="sample", version=2, raw_sha256="a" * 64)))
    monkeypatch.setattr("app.ndt.analysis.authorization.compute_capability", lambda request: {"compute_allowed": False})
    assert await ndt.approval_binding(action_of(call)) == await ndt.approval_binding(action_of(legacy))

    # Keep the real permission check and durable ledger, replacing only the business operation.
    dispatch = AsyncMock(return_value={})
    monkeypatch.setattr(ndt, "dispatch", dispatch)
    assert (await tool.ainvoke(call["args"]))["state"] == "succeeded"
    actual = dispatch.await_args.args[0]
    assert type(actual) is model and actual == expected
    receipt, = await ndt.trace()
    assert receipt["references"]["action_arguments_sha256"] == digest(expected.model_dump(mode="json"))
    assert digest(call["args"]) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,field", [
    ("match_software", {"dataset_id": "bad"}, "dataset_id"),
    ("match_software", {"request": _MATCH}, "request"),
    ("preflight_software", {**_PREFLIGHT, "inputs": [{"dataset_id": "sample"}]}, "inputs.0.dataset_version"),
    ("preflight_software", {**_PREFLIGHT, "inputs": [_DATA, _DATA]}, "批次不能重复"),
    ("submit_analysis", _SUBMIT, "idempotency_key"),
    ("submit_analysis", {**_SUBMIT, "idempotency_key": "key", "dataset_version": "2"}, "dataset_version"),
])
async def test_analysis_errors_use_public_fields_before_permissions(ndt, tmp_path, name, args, field):
    tool = next(t for t in ndt.expert_tools("ndt-data-analyst") if t.name == name)
    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="analysis", assignment="check", tools=[name], operations=ndt)
        request = SimpleNamespace(tool=tool, tool_call={"name": name, "id": "invalid", "args": args}, runtime=None)
        middleware = ApprovalMiddleware(control, child=child)
        with pytest.raises(ValidationError) as error:
            await tool.ainvoke(args)
        assert error.value.title == name + "_input" and field in str(error.value)
        assert "ActionInput" not in str(error.value) and "action.software_match.request" not in str(error.value)

        handler = AsyncMock()
        denial = await middleware.awrap_tool_call(request, handler)
        handler.assert_not_awaited()
        body = json.loads(denial.content)
        assert denial.status == "error" and body["error_code"] == "invalid_tool_arguments"
        assert body["effect_status"] == "not_started"
        call_id = digest([store.run_id, child.phase_id, "invalid"])
        assert child.info["argument_denials"][call_id]["field_errors"] == body["field_errors"]
        assert body["field_errors"] and all(set(item) == {"field", "type"} for item in body["field_errors"])
        assert await store.receipt(call_id) is None
        assert not await store.list() and not await ndt.trace()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unregistered_analysis_tool_is_denied_before_action_validation(ndt, tmp_path):
    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="readonly", assignment="read", tools=["get_project"], operations=ndt)
        call = {"name": "submit_analysis", "id": "unbound", "args": {"request": _SUBMIT}}
        request = SimpleNamespace(tool=None, tool_call=call, runtime=None)
        handler = AsyncMock()
        result = await ApprovalMiddleware(control, child=child).awrap_tool_call(request, handler)
        assert json.loads(result.content)["error_code"] == "permission_denied"
        handler.assert_not_awaited()
        assert not await store.list() and not await ndt.trace()
    finally:
        await engine.dispose()


def test_wire_translation_preserves_stored_arguments_and_public_receipt_privacy():
    assert action_of({"name": "get_project", "args": {"operation": "submit"}}) == {}
    assert action_of({"name": "inspect_plan", "args": {"resume_plan_id": "forged"}}) == {}
    with pytest.raises(ValueError, match="match_software"):
        action_call({"operation": "software_match"}, "missing")
    with pytest.raises(ValueError, match="submit_analysis"):
        action_call({"operation": "submit", "request": {"idempotency_key": "forged"}, "idempotency_key": "key"}, "collision")
    for operation in (*EXPERT_NAMES, "delegate", "delegate_temporary"):
        action = {"operation": operation}
        if EXPERT_NAMES.get(operation) in REQUEST_TOOLS:
            action["request"] = {}
        assert action_of(action_call(action, "execution")) == action
    for action in ({"operation": "plan", "nodes": [{"node_id": "n"}]},
                   {"operation": "plan", "inspect_plan_id": "id", "inspect_offset": 2},
                   {"operation": "plan", "resume_plan_id": "id", "expected_revision": 4}):
        historical = action_call(action, "execution", legacy=True)
        assert action_of(historical) == action_of(action_call(action, "execution")) == action
        assert historical["args"] == {"action": action}
    for name in NATIVE_MESSAGES:
        message = ToolMessage(name=name, tool_call_id="call", content=json.dumps({"state": "succeeded", "data": "private"}))
        public = serialize_lc_object(message)
        assert public["name"] == name and json.loads(public["content"]) == {"state": "succeeded"}


@pytest.mark.asyncio
@pytest.mark.parametrize("goals", [(), ("Check source",)])
async def test_web_grants_are_lazy_and_parallel_calls_share_one_batch(goals):
    run = ResearchRun(config().subagents.research)
    worker = WebResearchSession(public_tools(), run, owner="owner", thread_id="thread", project_id="project",
                                worker=True, assignment="Public examples", goals=goals)
    assert await worker.prepare()
    assert (await worker.progress(outcome="blocked", summary="missing"))["status"] == "rejected"
    assert not run.tasks and not any(run.reserved.values()) and not any(run.used.values())
    results = await asyncio.gather(*(worker.call("web_search", {"query": term}) for term in ("example", "sample")))
    assert {json.loads(row)["research"]["research_id"] for row in results} == {worker.batch.task.research_id}
    assert len(run.tasks) == worker.batch.task.batches == 1 and run.used["web_search"] == 2
    worker.batch.close()
    assert not any(run.reserved.values())
