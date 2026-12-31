"""Observable execution guards for the approval middleware's orchestration."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import ToolMessage
from langgraph.errors import GraphBubbleUp
from test_ndt_phase_approvals import setup
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approvals import ApprovalMiddleware, digest
from app.ndt.worker_context import WorkerExecutionContext, execution_of
from deerflow.sandbox.file_versions import approved_file_versions
from deerflow.tools.ndt_protocol import EXPERT_TOOLS


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,field", [
    ("calculate_demo", {}, "dataset_id"),
    ("get_project", {"operation": "private"}, "$"),
    ("get_project", {"action": {"operation": "private"}}, "$"),
    ("check_demo_input", {"dataset_id": "private", "dataset_version": "private", "raw_sha256": "private",
                         "input_format": "private", "private_parameter": "private"}, "dataset_version"),
    ("match_software", {"inputs": [{"dataset_id": "private", "raw_sha256": "a" * 64}]}, "inputs.0.dataset_version"),
])
async def test_invalid_expert_call_is_audited_before_approval_or_execution(tmp_path, ndt, name, args, field):
    engine, store, control = await setup(tmp_path)
    try:
        tool = next(t for t in ndt.expert_tools("ndt-data-analyst") if t.name == name)
        child = await control.child(key="analysis", assignment="check", tools=[name], operations=ndt)
        call = {"name": name, "id": "invalid", "args": args}
        call_id = digest([store.run_id, child.phase_id, call["id"]])
        handler = AsyncMock()
        result = await ApprovalMiddleware(control, child=child).awrap_tool_call(
            SimpleNamespace(tool=tool, tool_call=call, runtime=None), handler)
        assert (result.status, result.name, result.tool_call_id) == ("error", name, call["id"])
        body = json.loads(result.content)
        assert (body["state"], body["error_code"], body["effect_status"]) == ("failed", "invalid_tool_arguments", "not_started")
        assert field in {error["field"] for error in body["field_errors"]}
        saved = (await store.snapshot())["runtime"]["children"][child.phase_id]
        denial = saved["argument_denials"][call_id]
        assert denial == child.info["argument_denials"][call_id]
        assert denial["operation"] == EXPERT_TOOLS[name]
        assert all(denial[key] == body[key] for key in ("error_code", "effect_status", "field_errors"))
        assert "private" not in result.content and "private" not in json.dumps(denial)
        assert not saved.get("permission_denials") and saved["tool_calls"] == 0
        assert await store.receipt(call_id) is None and not await store.list()
        handler.assert_not_awaited()
    finally:
        await engine.dispose()


async def approve(control, store, child, request):
    call = request.tool_call
    call_id = digest([store.run_id, child.phase_id, call["id"]])
    binding = await child.binding(call, runtime=request.runtime)
    row = await control.request(child.phase_id, reason="major_operation", operation=call["name"],
        arguments=call["args"], binding=binding, invocation_id=call_id)
    await store.decide(row["approval_id"], revision=row["revision"], option_id="once", idempotency_key=call["id"])
    await control.refresh()
    return call_id, binding


@pytest.mark.parametrize("write", [False, True], ids=["read", "write"])
@pytest.mark.parametrize("outcome", ["success", "exception", "interrupt", "cancel"])
def test_execution_receipt_order_and_context_restoration(tmp_path, write, outcome):
    async def run():
        engine, store, control = await setup(tmp_path)
        name = "write_conversation_file" if write else "read_file"
        child = await control.child(key="guard", assignment="Check execution", tools=[name])
        child.info["lease_calls"] = 1
        request = SimpleNamespace(tool_call={"name": name, "id": "guard-call", "args": {
            "filename": "guard.txt", "content": "synthetic"} if write else {}}, runtime=None)
        call = request.tool_call
        call_id = digest([store.run_id, child.phase_id, call["id"]])
        binding = None
        if write:
            call_id, binding = await approve(control, store, child, request)
        middleware = ApprovalMiddleware(control, child=child)
        entered = asyncio.Event()
        effects = []
        outer_guard = {("outer", "file"): "outer-version"}
        outer_runtime = object()

        async def handler(received):
            assert received is not request and received.tool_call is request.tool_call
            effects.append(call_id)
            assert execution_of(received.runtime).parent_tool_call_id == call_id
            assert execution_of(received.runtime).approval_runtime is control
            expected_guard = {(binding["file_guard"]["sandbox_id"], binding["file_guard"]["path"]):
                              binding["resource_version"]} if write else outer_guard
            assert approved_file_versions.get() == expected_guard
            assert (await store.receipt(call_id))["state"] == "started"
            saved = (await store.snapshot())["runtime"]["children"][child.phase_id]
            assert (saved["tool_calls"], saved["stage_tool_calls"], saved["lease_calls"]) == (1, 1, 0)
            entered.set()
            if outcome == "cancel":
                await asyncio.Event().wait()
            if outcome == "interrupt":
                raise GraphBubbleUp("synthetic pause")
            if outcome == "exception":
                if write:
                    # Exercise the real unknown-result decision path after the
                    # invocation has started, without a synthetic graph resume.
                    row = await control.request(child.phase_id, reason="unknown_result", operation=name,
                        arguments=call["args"], binding=binding, invocation_id=call_id)
                    await store.decide(row["approval_id"], revision=row["revision"], option_id="stop",
                                       idempotency_key="verify-before-repeat")
                    await control.refresh()
                raise ValueError("synthetic execution error")
            return ToolMessage(content='{"status":"succeeded"}', tool_call_id=call["id"], name=name)

        async def invoke():
            outer = WorkerExecutionContext(approval_runtime=outer_runtime, parent_tool_call_id="outer-call")
            request.runtime = outer.bind()
            file_token = approved_file_versions.set(outer_guard)
            try:
                try:
                    return await middleware.awrap_tool_call(request, handler)
                finally:
                    assert execution_of(request.runtime) is outer
                    assert approved_file_versions.get() is outer_guard
            finally:
                approved_file_versions.reset(file_token)

        try:
            if outcome == "cancel":
                task = asyncio.create_task(invoke())
                await asyncio.wait_for(entered.wait(), timeout=5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif outcome == "interrupt":
                with pytest.raises(GraphBubbleUp):
                    await invoke()
            elif outcome == "exception" and not write:
                with pytest.raises(ValueError, match="synthetic execution error"):
                    await invoke()
            else:
                result = await invoke()
                assert result.status == ("error" if outcome == "exception" else "success")
            expected = "completed" if outcome == "success" else "waiting" if outcome == "interrupt" else "unknown" if write else "failed"
            receipt = await store.receipt(call_id)
            assert receipt["state"] == expected
            assert (receipt["response"] is not None) == (outcome == "success")
            assert effects == [call_id]
            assert (child.info["tool_calls"], child.info["stage_tool_calls"], child.info["lease_calls"]) == (1, 1, 0)
            assert child.info["successful_calls"] == int(outcome == "success")
            if outcome == "success":
                async def forbidden(_):
                    pytest.fail("A completed receipt must replay before budget reservation.")
                replay = await middleware.awrap_tool_call(request, forbidden)
                assert replay.model_dump(mode="json") == receipt["response"]
                assert (child.info["tool_calls"], child.info["successful_calls"]) == (1, 1)
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_concurrent_approved_writes_reserve_last_lease_once(tmp_path, monkeypatch):
    async def run():
        engine, store, control = await setup(tmp_path)
        child = await control.child(key="parallel", assignment="Save files", tools=["write_conversation_file"])
        middleware = ApprovalMiddleware(control, child=child)
        requests = [SimpleNamespace(tool_call={"name": "write_conversation_file", "id": name,
            "args": {"filename": name + ".txt", "content": "synthetic"}}, runtime=None) for name in ("one", "two")]
        call_ids = [await approve(control, store, child, request) for request in requests]
        child.info["lease_calls"] = 1
        original_binding = child.binding
        both_authorizing = asyncio.Event()
        arrivals = []
        effects = []
        blocked = []

        async def binding(call, *, runtime=None):
            bound = await original_binding(call, runtime=runtime)
            arrivals.append(call["id"])
            if len(arrivals) == 2:
                both_authorizing.set()
            await asyncio.wait_for(both_authorizing.wait(), timeout=5)
            return bound

        async def stage_request(request, reason):
            blocked.append((request.tool_call["id"], reason))
            return ToolMessage(content="An explicit stage decision is required.",
                               tool_call_id=request.tool_call["id"], status="error")

        async def handler(request):
            effects.append(request.tool_call["id"])
            return ToolMessage(content='{"status":"succeeded"}', tool_call_id=request.tool_call["id"])

        monkeypatch.setattr(child, "binding", binding)
        monkeypatch.setattr(middleware, "_tool_stage_request", stage_request)
        try:
            results = await asyncio.gather(*(middleware.awrap_tool_call(request, handler) for request in requests))
            assert len(arrivals) == 2  # Both passed the initial budget check.
            assert len(effects) == len(blocked) == 1 and blocked[0][1] == "phase_budget"
            assert sorted(result.status for result in results) == ["error", "success"]
            assert (child.info["tool_calls"], child.info["stage_tool_calls"], child.info["lease_calls"]) == (1, 1, 0)
            receipts = [await store.receipt(call_id) for call_id, _ in call_ids]
            assert len([receipt for receipt in receipts if receipt is not None and receipt["state"] == "completed"]) == 1
            assert receipts.count(None) == 1
            saved = (await store.snapshot())["runtime"]["children"][child.phase_id]
            assert (saved["tool_calls"], saved["stage_tool_calls"], saved["lease_calls"]) == (1, 1, 0)
        finally:
            await engine.dispose()

    asyncio.run(run())
