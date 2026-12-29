"""Real NDT effects and SQLite receipts through the task approval middleware."""

import asyncio
import json

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import select
from test_ndt_phase_approvals import approval_reviewer
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approval_store import ApprovalStore
from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
from app.ndt.json_utils import canonical_json_hash as digest
from app.ndt.models import NdtDeliverableRow
from app.ndt.schemas import NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.task_authorization import build_task_policy
from deerflow.config.app_config import get_app_config
from deerflow.runtime.user_context import require_current_user


async def controller(gateway, *, saved=None):
    store = ApprovalStore(gateway.session_factory, owner=str(require_current_user().id), thread_id="thread-a",
        project_id="ndt-project", run_id="task-draft-execution")
    config = {"context": {"thread_id": store.thread_id, "project_id": store.project_id}}
    cfg = get_app_config().model_copy(deep=True)
    cfg.subagents.approvals.max_tool_calls_per_phase = 20

    async def principal_check(policy):
        return require_current_user()

    policy = None if saved is not None else build_task_policy(owner=store.owner, thread_id=store.thread_id,
        project_id=store.project_id, run_id=store.run_id,
        request_message=HumanMessage(id="original-task", content="创建并修订所需方案草稿"),
        principal={"kind": "local", "token_epoch": 0})
    control = ApprovalRuntime(store, config=config, app_config=cfg, saved=saved, task_policy=policy, principal_check=principal_check)
    control.lead_model = approval_reviewer()
    await control.initialize()
    control.research.resume_clock()
    return control


def create_call(call_id="create", key="create-key", text="Synthetic draft; no engineering conclusion.", title="Synthetic plan"):
    return {"id": call_id, "name": "ndt_action", "args": {"action": {"operation": "draft_create", "idempotency_key": key,
        "draft": {"kind": "plan", "title": title, "content": text}}}}


def update_call(row, *, call_id="revise", key="revise-key", text="Revised synthetic draft; no engineering conclusion."):
    return {"id": call_id, "name": "ndt_action", "args": {"action": {"operation": "draft_update", "idempotency_key": key,
        "deliverable_id": row["deliverable_id"], "draft": {"expected_version": row["version"], "content": text}}}}


async def worker(control, ndt, key="writer"):
    child = await control.child(key=key, assignment="创建并修订同一个方案草稿", tools=["ndt_action"], operations=ndt,
        review_scope={"task": "创建并修订同一个方案草稿", "user_goal_ids": ["original-goal"]})
    child.info["budget_goal_ids"] = ["original-goal"]
    await control.persist()
    return child


async def invoke(control, child, ndt, call, saver):
    tool = ndt.tool(allowed_operations={"draft_create", "draft_update", "draft_read"})
    model = CaptureModel(responses=[AIMessage(content="", tool_calls=[call]), AIMessage(content="已交回执行结果。")])
    graph = create_agent(model=model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
    config = {"configurable": child.checkpoint_config() | {"thread_id": f"{child.phase_id}-{call['id']}"}}
    result = await graph.ainvoke({"messages": [HumanMessage(content="执行当前已分配步骤")]}, config)
    messages = [message for message in result["messages"] if isinstance(message, ToolMessage)]
    return result, messages


async def rows(gateway):
    async with gateway.session_factory() as session:
        return (await session.scalars(select(NdtDeliverableRow))).all()


def test_real_create_replay_and_cross_worker_update_need_no_approval(tmp_path, gateway, ndt):
    async def run():
        control = await controller(gateway)
        first_child = await worker(control, ndt)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            first, messages = await invoke(control, first_child, ndt, create_call(), saver)
            assert not first.get("__interrupt__")
            created = json.loads(messages[-1].content)
            assert created["state"] == "succeeded", created
            replay, repeated = await invoke(control, first_child, ndt, create_call("same-output-new-call", "new-model-key"), saver)
            assert not replay.get("__interrupt__")
            assert json.loads(repeated[-1].content)["data"]["deliverable_id"] == created["data"]["deliverable_id"]
            assert len(await rows(gateway)) == 1 and len(control.research.tool_attempts) == 1
            # Restore the actual SQLite snapshot before a different worker updates.
            saved = await control.store.snapshot()
            restored = await controller(gateway, saved=saved["runtime"])
            reviser = await worker(restored, ndt, "reviser")
            updated, replies = await invoke(restored, reviser, ndt, update_call(created["data"]), saver)
            assert not updated.get("__interrupt__")
            revised = json.loads(replies[-1].content)
            assert revised["state"] == "succeeded" and revised["data"]["version"] == 2, revised
            assert revised["data"]["deliverable_id"] == created["data"]["deliverable_id"]
            assert await restored.store.list() == []
            assert len(control.lead_model.captured) == len(restored.lead_model.captured) == 0
            assert len(restored.research.tool_attempts) == 2
            assert all(value["status"] == "task_authorized" for value in reviser.info["write_authorizations"].values())
            native = await restored.store.effect_receipts()
            assert len(native) == 2
            assert {item["native_action"]["operation"] for item in native} == {"draft_create", "draft_update"}
            assert next(item for item in native if item["native_action"]["operation"] == "draft_create")["native_action"]["references"]["creation_outcome"] == "created"
    asyncio.run(run())


@pytest.mark.parametrize("existing", ["old_draft", "externally_changed"])
def test_existing_or_changed_draft_requires_real_decision_before_update(tmp_path, gateway, ndt, existing):
    async def run():
        control = await controller(gateway)
        child = await worker(control, ndt)
        service = ndt.datasets.projects
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            if existing == "old_draft":
                draft = await service.create_deliverable("ndt-project", NdtDeliverableCreateRequest(**create_call()["args"]["action"]["draft"]),
                    idempotency_key="prior-task")
                current = draft.model_dump(mode="json")
            else:
                _, messages = await invoke(control, child, ndt, create_call(), saver)
                first = json.loads(messages[-1].content)["data"]
                changed = await service.update_deliverable(first["deliverable_id"],
                    NdtDeliverablePatchRequest(expected_version=1, content="Explicit external edit"), idempotency_key="external-edit")
                current = changed.model_dump(mode="json")
            result, _ = await invoke(control, child, ndt, update_call(current), saver)
            assert result.get("__interrupt__"), result
            approvals = await control.store.list()
            assert len(approvals) == 1 and approvals[0]["state"] == "pending"
            assert approvals[0]["proposal"]["operation"] == "draft_update"
            assert len(control.lead_model.captured) == 1
            unchanged = await service.get_deliverable(current["deliverable_id"])
            assert unchanged.version == current["version"] and unchanged.content_hash == current["content_hash"]
    asyncio.run(run())


def test_same_goal_extra_create_requires_decision_instead_of_new_resource(tmp_path, gateway, ndt):
    async def run():
        control = await controller(gateway)
        child = await worker(control, ndt)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            _, first = await invoke(control, child, ndt, create_call(), saver)
            assert json.loads(first[-1].content)["state"] == "succeeded"
            result, _ = await invoke(control, child, ndt, create_call("new-call", "new-key", "Different content", "Different title"), saver)
            assert result.get("__interrupt__"), result
            assert len(await rows(gateway)) == 1
            approvals = await control.store.list()
            assert len(approvals) == 1 and approvals[0]["state"] == "pending"
    asyncio.run(run())


@pytest.mark.parametrize("operation", ["draft_create", "draft_update"])
def test_post_commit_unknown_blocks_new_call_key_and_worker_after_restart(tmp_path, gateway, ndt, monkeypatch, operation):
    async def run():
        control = await controller(gateway)
        child = await worker(control, ndt)
        original_dispatch, actual_effects = ndt.dispatch, []
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            if operation == "draft_update":
                _, first = await invoke(control, child, ndt, create_call(), saver)
                old = json.loads(first[-1].content)["data"]
                initial = update_call(old)
            else:
                initial = create_call()

            async def lose_reply(action, refs, runtime=None):
                result = await original_dispatch(action, refs, runtime=runtime)
                if action.operation == operation:
                    actual_effects.append(result)
                    raise RuntimeError("Injected loss after durable native effect")
                return result

            monkeypatch.setattr(ndt, "dispatch", lose_reply)
            result, _ = await invoke(control, child, ndt, initial, saver)
            assert not result.get("__interrupt__") and len(actual_effects) == 1
            call_id = digest([control.store.run_id, child.phase_id, initial["id"]])
            assert (await control.store.receipt(call_id))["state"] == "unknown"
            snapshot = await control.store.snapshot()
            restored = await controller(gateway, saved=snapshot["runtime"])
            replacement = await worker(restored, ndt, "replacement-worker")
            retry = (create_call("renamed-call", "renamed-key", "Altered text", "Renamed title") if operation == "draft_create"
                     else update_call(actual_effects[0], call_id="renamed-call", key="renamed-key", text="Altered text"))
            blocked, messages = await invoke(restored, replacement, ndt, retry, saver)
            assert not blocked.get("__interrupt__")
            refusal = json.loads(messages[-1].content)
            assert refusal["reason"] == "unknown_effect" and refusal["effect_status"] == "unknown"
            assert len(actual_effects) == 1
            stored = await rows(gateway)
            assert len(stored) == 1 and stored[0].revision == (1 if operation == "draft_create" else 2)
            assert await restored.store.list() == []
            assert len(restored.lead_model.captured) == 0
            assert restored.state["effect_slots"] == snapshot["runtime"]["effect_slots"]
    asyncio.run(run())


def test_old_business_create_key_requires_decision_even_in_a_new_task(tmp_path, gateway, ndt):
    async def run():
        old = await ndt.datasets.projects.create_deliverable("ndt-project", NdtDeliverableCreateRequest(**create_call()["args"]["action"]["draft"]),
            idempotency_key="create-key")
        control = await controller(gateway)
        child = await worker(control, ndt)
        async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graphs.db")) as saver:
            result, _ = await invoke(control, child, ndt, create_call(), saver)
            assert result.get("__interrupt__"), "An earlier task's idempotency result must not be auto-authorized as a new create"
            assert len(await rows(gateway)) == 1
            current = await ndt.datasets.projects.get_deliverable(old.deliverable_id)
            assert current.version == old.version and current.content_hash == old.content_hash
            assert len(await control.store.list()) == 1
    asyncio.run(run())
