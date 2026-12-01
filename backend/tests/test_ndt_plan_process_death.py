"""Exercise persisted plan recovery across an actual process exit."""

import asyncio
import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ndt.models import NdtExecutionPlanRow
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt
from app.ndt.planning import PlanConflictError, PlanStore, execute_persisted_plan, recover_running_plans
from app.ndt.tools import PlanInput, PlanNode


def _make_store(database):
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(database)))
    store = PlanStore(async_sessionmaker(engine, expire_on_commit=False), owner="owner", thread_id="thread", project_id="")
    return engine, store


async def _process_that_dies(database, external_effect):
    engine, store = _make_store(database)
    async with engine.begin() as connection:
        await connection.run_sync(NdtExecutionPlanRow.__table__.create)

    calls = 0

    async def delegate(_):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"state": "failed", "error_code": "tool_failed",
                    "delegation_receipt": {"effect_status": "not_started", "actions": []}}
        external_effect.write_text("executed", encoding="utf-8")
        os._exit(73)

    node = PlanNode(node_id="write", worker="temporary", role="file worker", task="Write the requested file.",
                    tools=["write_conversation_file"], acceptance="tool_executed",
                    required_tools=["write_conversation_file"], max_attempts=2)
    await execute_persisted_plan(PlanInput(operation="plan", nodes=[node]), store=store,
                                 execute_action=delegate, node_factory=PlanNode.model_validate)


def crash_process(*arguments):
    backend_root = Path(__file__).resolve().parents[1]
    python_path = os.pathsep.join(filter(None, (str(backend_root), os.environ.get("PYTHONPATH"))))
    crashed = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), *map(str, arguments)],
        cwd=backend_root, env={**os.environ, "PYTHONPATH": python_path},
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
    )
    assert crashed.returncode == 73, crashed.stderr


def test_restart_does_not_repeat_an_effect_after_abrupt_process_exit(tmp_path):
    database = tmp_path / "plans.sqlite3"
    external_effect = tmp_path / "effect.txt"
    crash_process("write", database, external_effect)
    assert external_effect.read_text(encoding="utf-8") == "executed"

    async def recover():
        engine, store = _make_store(database)
        try:
            records, _ = await store.list(limit=1, offset=0)
            assert len(records) == 1 and records[0].status == "running"
            attempt = records[0].results[0]["in_flight_attempt"]
            assert attempt["attempt"] == 2 and attempt["may_have_effects"] is True
            assert await recover_running_plans(store.sf) == 1
            recovered = await store.read(records[0].plan_id)
            redispatches = []

            async def must_not_delegate(action):
                redispatches.append(action)
                raise AssertionError("Recovery attempted to repeat a possibly committed external write")

            resume = PlanInput(operation="plan", resume_plan_id=recovered.plan_id, expected_revision=recovered.revision)
            try:
                await execute_persisted_plan(resume.model_copy(update={"retry_nodes": ["write"]}), store=store,
                    execute_action=must_not_delegate, node_factory=PlanNode.model_validate)
            except PlanConflictError as exc:
                assert "must be verified" in str(exc)
            else:
                raise AssertionError("Explicit retry accepted a possibly committed external write")
            result = await execute_persisted_plan(resume, store=store, execute_action=must_not_delegate,
                                                  node_factory=PlanNode.model_validate)
            assert result["nodes"][0]["effect_status"] == "unknown"
            assert not result["resumable_nodes"] and not redispatches
        finally:
            await engine.dispose()

    asyncio.run(recover())


async def _interrupt_read(database, owner, thread, project, worker):
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=database))
    store = PlanStore(async_sessionmaker(engine, expire_on_commit=False), owner=owner, thread_id=thread, project_id=project)
    scope = {"role": "记录员"} if worker == "temporary" else {"acceptance": "ndt_action_verified", "required_operations": ["project"]}
    node = PlanNode(node_id="read", worker=worker, task="核对项目登记。", max_attempts=1, **scope)

    async def terminate_in_flight(action):
        os._exit(73)

    await execute_persisted_plan(PlanInput(operation="plan", nodes=[node]), store=store,
                                 execute_action=terminate_in_flight, node_factory=PlanNode.model_validate)


@pytest.mark.parametrize("role", ["temporary", "ndt-quality-reviewer"])
def test_project_worker_restarts_interrupted_read_and_returns_both_attempts(ndt, gateway, monkeypatch, role):
    from langchain_core.messages import AIMessage
    from test_ndt_delegation_boundaries import call
    from test_ndt_review_20260917 import CaptureModel, real_delegate
    from app.ndt.tools import NdtTools
    crash_process("read", gateway.engine.url.database, ndt.owner, ndt.thread_id, ndt.project_id, role)
    reads = [call("ndt_action", {"action": {"operation": "project"}}, "read-again")] if role != "temporary" else []
    worker = CaptureModel(responses=[*reads, AIMessage(content="已核对登记。")])
    receiver = NdtTools(ndt.datasets, ndt.sf, thread_id="recovered-chat", project_id=ndt.project_id)
    receiver.delegate, _ = real_delegate(receiver, monkeypatch, worker)

    async def resume():
        assert await recover_running_plans(ndt.sf) == 1
        plans, _ = await receiver.plan_store.list(limit=2, offset=0)
        plan, = plans
        done = await receiver.execute({"operation": "plan", "resume_plan_id": plan.plan_id, "expected_revision": plan.revision})
        state = "review_required" if role == "temporary" else "completed"
        assert done["data"]["status"] == state
        assert done["error_code"] == ("plan_review_required" if role == "temporary" else None)
        node, = done["data"]["nodes"]
        assert [(a["attempt"], a["state"]) for a in node["attempts"]] == [(1, "interrupted"), (2, state)]
        assert node["attempts"][0]["invocation_id"] and len(worker.captured) == len(reads) + 1
        trace = next(a for a in await receiver.trace() if a["action_id"] == done["action_id"])
        assert trace["references"]["plan_nodes"][0]["action_ids"] == [node["attempts"][1]["action_id"]]

    asyncio.run(resume())


if __name__ == "__main__":
    if sys.argv[1] == "read":
        asyncio.run(_interrupt_read(*sys.argv[2:]))
    else:
        asyncio.run(_process_that_dies(Path(sys.argv[2]), Path(sys.argv[3])))
