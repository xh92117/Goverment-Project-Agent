"""File handoffs keep their assignment identity across real executor checkpoints."""

import asyncio
import hashlib
import importlib
import json
import sys
from types import SimpleNamespace

from app.ndt import worker_runner
import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_execution_plan import accepted_delivery
from test_ndt_phase_approvals import approval_reviewer, setup
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt
from test_ndt_task_authorization import policy_for

from app.ndt import agent, conversation_files, experts
from app.ndt.approvals import ApprovalRuntime
from app.ndt.planning import _dependency_context, _dependency_reader
from deerflow.config.checkpointer_config import CheckpointerConfig
from deerflow.config.paths import Paths
from deerflow.runtime.user_context import require_current_user
from deerflow.sandbox.file_versions import FileVersionConflict


def scripted(calls):
    return CaptureModel(responses=[*[AIMessage(content="", tool_calls=[call]) for call in calls],
        AIMessage(content="", tool_calls=[{"name": "stage_progress", "id": "handoff", "args": {
            "outcome": "complete", "summary": "已按工单交回文件结果。", "remaining": []}}]), AIMessage(content="已交回。")])


def runtime_for(enabled, identity):
    return SimpleNamespace(tool_call_id=identity, state={"messages": []}, config={}, context={}) if enabled else None


@pytest.mark.parametrize("runtime_id", [False, True])
@pytest.mark.parametrize("change", ["self", "external", "other_worker"])
def test_own_revision_resumes_same_phase_but_unbound_changes_are_rejected(tmp_path, ndt, monkeypatch, runtime_id, change):
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")
    for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
        monkeypatch.setattr(worker_runner, name, getattr(executor, name))
    paths = Paths(str(tmp_path / "files"))
    monkeypatch.setattr(conversation_files, "get_paths", lambda: paths)
    active_model = []
    monkeypatch.setattr(executor, "create_chat_model", lambda **kwargs: active_model[0])
    remote_effects = []

    async def save_remote(content: str):
        """Save the explicitly approved auxiliary record."""
        remote_effects.append(content)
        return {"status": "succeeded"}

    remote = StructuredTool.from_function(coroutine=save_remote)

    async def run():
        engine, store, old = await setup(tmp_path)
        cfg = _make_app_config([_make_model("test", supports_thinking=False)])
        checkpoint_path = tmp_path / "worker-checkpoints.db"
        cfg.checkpointer = CheckpointerConfig(type="sqlite", connection_string=str(checkpoint_path))

        async def principal_check(policy):
            return require_current_user()

        def delegate_for(control):
            return experts.make_delegate(None, prompts={}, app_config=cfg, model_name="test",
                middleware=agent.NdtScopeMiddleware, owner=store.owner, thread_id=store.thread_id,
                approval_runtime=control, research_run=control.research, integrations=[remote])

        control = ApprovalRuntime(store, config=old.config, app_config=cfg, task_policy=policy_for(store), principal_check=principal_check)
        control.lead_model = approval_reviewer()
        try:
            await control.initialize()
            control.research.resume_clock()
            delegate = delegate_for(control)
            active_model[:] = [scripted([{"name": "write_conversation_file", "id": "create", "args": {
                "filename": "answer.txt", "content": "Version one"}}])]
            first = await asyncio.wait_for(delegate("temporary", "创建所需文件", role="起草", tool_names=("write_conversation_file",),
                runtime=runtime_for(runtime_id, "producer-delegation")), timeout=30)
            assert first["execution_status"] == "completed", first
            output = first["delegation_receipt"]["conversation_outputs"][0]
            ref, first_hash = output["output_ref"], output["content_hash"]
            second_hash = hashlib.sha256(b"Version two").hexdigest()
            reviser_model = scripted([
                {"name": "write_conversation_file", "id": "revise-file", "args": {"filename": "answer.txt", "content": "Version two",
                    "output_ref": ref, "expected_hash": first_hash}},
                {"name": "save_remote", "id": "approved-extra", "args": {"content": "auxiliary record"}},
                {"name": "read_conversation_file", "id": "read-revised", "args": {"output_ref": ref, "expected_hash": second_hash}},
            ])
            active_model[:] = [reviser_model]
            assignment = dict(role="修订", tool_names=("read_conversation_file", "write_conversation_file", "save_remote"),
                output_refs=[ref], runtime=runtime_for(runtime_id, "revision-delegation"))
            paused = await asyncio.wait_for(delegate("temporary", "修订文件并登记附加记录，最后读取修订结果", **assignment), timeout=30)
            assert paused["execution_status"] == "waiting_approval", paused
            phase_id = paused["delegation_receipt"]["delegation_id"]
            child = control.state["children"][phase_id]
            assert child["input_output_versions"] == {ref: first_hash}
            assert len(control.state["children"]) == 2 and not remote_effects
            assert checkpoint_path.is_file() and checkpoint_path.stat().st_size > 0
            current = next(item for item in await control.conversation_outputs() if item["output_ref"] == ref)
            assert current["content_hash"] == second_hash and current["writer_phase_id"] == phase_id
            path = conversation_files._output_path(store.owner, store.thread_id, current["creator_phase_id"], current["filename"])
            assert path.read_text(encoding="utf-8") == "Version two"
            pending = (await store.list())[0]
            assert pending["state"] == "pending" and pending["proposal"]["operation"] == "save_remote"
            await control.finish_segment()
            await store.decide(pending["approval_id"], revision=pending["revision"], option_id="once", idempotency_key="real-user-decision")
            await control.refresh()
            if change == "external":
                path.write_text("Unbound external version", encoding="utf-8")
            elif change == "other_worker":
                control.research.resume_clock()
                active_model[:] = [scripted([{"name": "write_conversation_file", "id": "third-party-revise", "args": {
                    "filename": "answer.txt", "content": "Another worker version", "output_ref": ref, "expected_hash": second_hash}}])]
                other = await asyncio.wait_for(delegate("temporary", "由另一个工单修订文件", role="其他修订", tool_names=("write_conversation_file",),
                    output_refs=[ref], runtime=runtime_for(runtime_id, "other-delegation")), timeout=30)
                assert other["execution_status"] == "completed", other
                assert path.read_text(encoding="utf-8") == "Another worker version"
            snapshot = await store.snapshot()
            restored = ApprovalRuntime(store, config=snapshot["config"], app_config=cfg,
                saved=snapshot["runtime"], principal_check=principal_check)
            restored.lead_model = approval_reviewer()
            await restored.initialize()
            restored.research.resume_clock()
            resumed_delegate = delegate_for(restored)
            active_model[:] = [reviser_model]
            if change != "self":
                rejection, completed = None, None
                try:
                    completed = await asyncio.wait_for(resumed_delegate("temporary", "修订文件并登记附加记录，最后读取修订结果", **assignment), timeout=30)
                except (PermissionError, FileVersionConflict) as exc:
                    rejection = exc
                assert rejection is not None, {"remote_effects": remote_effects, "execution_status": (completed or {}).get("execution_status"),
                    "stage_outcome": (completed or {}).get("stage_outcome")}
                assert not remote_effects
                assert restored.state["children"][phase_id]["input_output_versions"] == {ref: first_hash}
                return
            finished = await asyncio.wait_for(resumed_delegate("temporary", "修订文件并登记附加记录，最后读取修订结果", **assignment), timeout=30)
            assert finished["execution_status"] == "completed" and finished["stage_outcome"] == "complete", finished
            assert finished["delegation_receipt"]["delegation_id"] == phase_id
            assert len(restored.state["children"]) == 2
            assert restored.state["children"][phase_id]["input_output_versions"] == {ref: first_hash}
            assert remote_effects == ["auxiliary record"] and not restored.pending()
            assert len(control.lead_model.captured) == 1 and not restored.lead_model.captured
            receipts = await store.effect_receipts()
            reads = [row for row in receipts if row["phase_id"] == phase_id and row["tool_name"] == "read_conversation_file"]
            assert len(reads) == 1 and reads[0]["state"] == "completed"
            read = json.loads(reads[0]["response"]["content"])
            assert read["text"] == "Version two" and read["content_hash"] == second_hash
            assert len([row for row in receipts if row["phase_id"] == phase_id and row["tool_name"] == "write_conversation_file"]) == 1
        finally:
            await engine.dispose()
    asyncio.run(run())


@pytest.mark.parametrize("count", [1, 16])
def test_dependency_file_refs_are_preserved_or_read_by_exact_paged_hash(count):
    # Mapping only: these are already accepted server receipts, not a claim that
    # arbitrary model-provided refs pass task_conversation_outputs or selection.
    outputs = [{"filename": f"{index}-" + "x" * 220 + ".txt", "output_ref": hashlib.sha256(f"ref-{index}".encode()).hexdigest(),
                "content_hash": hashlib.sha256(f"bytes-{index}".encode()).hexdigest()} for index in range(count)]
    data = accepted_delivery("Verified upstream result")
    data["delegation_receipt"]["conversation_outputs"] = outputs
    answer_hash = hashlib.sha256(data["answer"].encode()).hexdigest()
    results = {"producer": {"state": "completed", "answer_sha256": answer_hash,
        "lead_review": {"answer_sha256": answer_hash}, "required_operations": [], "data": data}}
    pages = {}
    context = _dependency_context(SimpleNamespace(depends_on=["producer"], worker="temporary"), results, pages=pages)
    packet = json.loads(context.split("\n")[-1])[0]
    if count == 1:
        assert packet["conversation_outputs"] == outputs
        return
    reference = packet["conversation_outputs_ref"]
    assert "conversation_outputs" not in packet
    validated = []

    async def validate(rows):
        validated.extend(rows)

    async def run():
        reader = _dependency_reader(pages, results, validate)
        chunks, offset = [], 0
        while True:
            page = await reader.ainvoke({"node_id": "producer", "sha256": reference["sha256"], "offset": offset, "limit": 700})
            chunks.append(page["content"])
            if page["next_offset"] is None:
                break
            offset = page["next_offset"]
        assert json.loads("".join(chunks)) == outputs and len(validated) == len(chunks)
        assert await reader.ainvoke({"node_id": "producer", "sha256": "0" * 64}) == {"status": "unavailable"}
        assert await reader.ainvoke({"node_id": "unrelated", "sha256": reference["sha256"]}) == {"status": "unavailable"}
    asyncio.run(run())
