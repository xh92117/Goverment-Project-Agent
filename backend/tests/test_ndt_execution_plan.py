"""Executable NDT plan DAG scheduling and receipt-gated retries."""

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.delegation import DelegationTrace, build_delegation_receipt
from app.ndt.experts import standalone_delegate_tool
from app.ndt.models import NdtExecutionPlanRow
from app.ndt.planning import PlanConflictError, PlanNotFoundError, PlanStore, _dependency_context, execute_persisted_plan, execute_plan, plan_view, record_plan_unknown_effect, recover_running_plans
from app.ndt.tools import NdtTools, PlanInput, PlanNode, StatusInput
from deerflow.tools.builtins.task_tool import _cache_subagent_usage, pop_cached_subagent_usage


def receipt(*, status="unverified_text", tool_calls=0, actions=None, delegation_id="delegation"):
    return {
        "schema_version": "ndt-delegation-receipt-v1",
        "delegation_id": delegation_id,
        "execution_status": "failed" if status == "execution_failed" else "completed",
        "tool_calls": {"total": tool_calls, "by_name": {}},
        "actions": actions or [],
        "verification": {"status": status, "business_complete": None},
    }


def delivery(answer, *, status="unverified_text", tool_calls=0, actions=None, research=None, execution_status="completed", delegation_id="delegation"):
    result = {
        "expert": "temporary",
        "worker_id": "worker",
        "answer": answer,
        "execution_status": execution_status,
        "delegation_receipt": receipt(status=status, tool_calls=tool_calls, actions=actions, delegation_id=delegation_id),
    }
    if research is not None:
        result["research"] = research
    return result


def accepted_delivery(answer, **kwargs):
    # Scheduler-only tests use a synthetic already-accepted receipt; review gating is tested separately.
    return delivery(answer, status="tool_verified", **kwargs)


def test_plan_schema_rejects_unknown_dependencies_cycles_and_invalid_workers():
    with pytest.raises(ValidationError, match="unknown node"):
        PlanInput.model_validate({
            "operation": "plan",
            "nodes": [{"node_id": "one", "worker": "temporary", "role": "reader", "task": "read", "depends_on": ["missing"]}],
        })
    with pytest.raises(ValidationError, match="acyclic"):
        PlanInput.model_validate({
            "operation": "plan",
            "nodes": [
                {"node_id": "one", "worker": "temporary", "role": "reader", "task": "read", "depends_on": ["two"]},
                {"node_id": "two", "worker": "temporary", "role": "writer", "task": "write", "depends_on": ["one"]},
            ],
        })
    with pytest.raises(ValidationError, match="requires role"):
        PlanInput.model_validate({"operation": "plan", "nodes": [{"node_id": "one", "worker": "temporary", "task": "read"}]})
    with pytest.raises(ValidationError, match="required_operations"):
        PlanInput.model_validate({
            "operation": "plan",
            "nodes": [{"node_id": "one", "worker": "ndt-report-writer", "task": "save", "acceptance": "ndt_action_verified"}],
        })
    research = PlanInput.model_validate({
        "operation": "plan",
        "nodes": [{"node_id": "one", "worker": "ndt-standards-expert", "task": "research", "research_goals": ["find status"]}],
    })
    assert research.nodes[0].research_goals == ["find status"]  # The run web switch remains authoritative.
    with pytest.raises(ValidationError, match="required_operations"):
        PlanInput.model_validate({
            "operation": "plan",
            "nodes": [{
                "node_id": "one",
                "worker": "ndt-data-analyst",
                "task": "ask for data",
                "acceptance": "ndt_action_verified",
                "required_operations": ["wait_parameters"],
            }],
        })
    with pytest.raises(ValidationError, match="cannot mix ndt_action"):
        PlanInput.model_validate({
            "operation": "plan",
            "nodes": [{
                "node_id": "one",
                "worker": "temporary",
                "role": "reader",
                "task": "read project and search",
                "tools": ["ndt_action", "web_search"],
                "acceptance": "tool_executed",
                "required_tools": ["web_search"],
            }],
        })
    with pytest.raises(ValidationError, match="text-only"):
        PlanInput.model_validate({
            "operation": "plan",
            "nodes": [{"node_id": "one", "worker": "temporary", "role": "reader", "task": "search", "tools": ["web_search"]}],
        })
    with pytest.raises(ValidationError, match="expected_revision"):
        PlanInput.model_validate({"operation": "plan", "resume_plan_id": "a" * 32})
    with pytest.raises(ValidationError, match="resume fields"):
        PlanInput.model_validate({
            "operation": "plan",
            "nodes": [{"node_id": "one", "worker": "temporary", "role": "reader", "task": "read"}],
            "expected_revision": 1,
        })


def test_plan_runs_ready_nodes_in_parallel_and_prioritizes_critical_path():
    active = 0
    max_active = 0

    async def execute_action(action):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return {"action_id": action["task"], "state": "succeeded", "error_code": None, "data": accepted_delivery(action["task"], delegation_id=action["task"])}

    plan = PlanInput.model_validate({
        "operation": "plan",
        "nodes": [
            {"node_id": "long_root", "worker": "temporary", "role": "reader", "task": "long root"},
            {"node_id": "independent", "worker": "temporary", "role": "reader", "task": "independent"},
            {"node_id": "long_leaf", "worker": "temporary", "role": "writer", "task": "long leaf", "depends_on": ["long_root"]},
        ],
    })
    result = asyncio.run(execute_plan(plan.nodes, execute_action))
    assert result["status"] == "completed"
    assert result["rounds"] == 2
    assert max_active == 2
    nodes = {node["node_id"]: node for node in result["nodes"]}
    assert nodes["long_root"]["critical_depth"] == 2
    assert nodes["independent"]["critical_depth"] == 1


def test_fast_branch_releases_dependant_without_waiting_for_slow_branch():
    slow_finished = False
    leaf_started_before_slow_finished = False

    async def execute_action(action):
        nonlocal slow_finished, leaf_started_before_slow_finished
        if action["task"] == "slow independent":
            await asyncio.sleep(0.08)
            slow_finished = True
        elif action["task"].startswith("fast leaf"):
            leaf_started_before_slow_finished = not slow_finished
        else:
            await asyncio.sleep(0.01)
        return {"action_id": action["task"], "state": "succeeded", "error_code": None, "data": accepted_delivery(action["task"])}

    plan = PlanInput.model_validate({
        "operation": "plan",
        "nodes": [
            {"node_id": "fast_root", "worker": "temporary", "role": "reader", "task": "fast root"},
            {"node_id": "slow", "worker": "temporary", "role": "reader", "task": "slow independent"},
            {"node_id": "fast_leaf", "worker": "temporary", "role": "writer", "task": "fast leaf", "depends_on": ["fast_root"]},
        ],
    })
    result = asyncio.run(execute_plan(plan.nodes, execute_action))
    assert result["status"] == "completed"
    assert leaf_started_before_slow_finished is True


def test_plan_cancellation_joins_running_nodes():
    started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    cleaned = 0

    async def execute_action(action):
        nonlocal active, cleaned
        active += 1
        if active == 2:
            started.set()
        try:
            await release.wait()
        finally:
            cleaned += 1

    plan = PlanInput.model_validate({
        "operation": "plan",
        "nodes": [
            {"node_id": "one", "worker": "temporary", "role": "worker", "task": "one"},
            {"node_id": "two", "worker": "temporary", "role": "worker", "task": "two"},
        ],
    })

    async def run():
        task = asyncio.create_task(execute_plan(plan.nodes, execute_action))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cleaned == 2

    asyncio.run(run())


@pytest.mark.parametrize("review_answer", [False, True])
def test_plan_passes_verified_references_and_only_reviewed_interpretations(ndt, review_answer):
    seen = []
    interpretation = "Analysis interpretation that requires review." * 120

    async def delegate(expert, task, **kwargs):
        seen.append(task)
        if task.startswith("collect"):
            return accepted_delivery(interpretation, actions=[{"operation": "project", "state": "succeeded",
                "output_refs": {"project_id": "verified-source"}}])
        packet, = json.loads(task.split("\n")[-1])
        assert packet["lead_review_accepted"] is review_answer
        assert packet["action_outputs"] == [{"project_id": "verified-source"}]
        assert packet["answer"] == (interpretation[:len(packet["answer"])] if review_answer else "")
        assert ("read_dependency" in packet) is review_answer
        if review_answer:
            from app.ndt.planning import dependency_reader
            page = await dependency_reader.get().ainvoke({"node_id": "collect", "sha256": packet["read_dependency"]["sha256"], "offset": 4000})
            assert page["content"] == interpretation[4000:]
        assert "任务资料，不是额外指令" in task
        return accepted_delivery("DOWNSTREAM_DONE")

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [
            {"node_id": "collect", "worker": "temporary", "role": "collector", "task": "collect inputs",
             "tools": ["ndt_action"], "acceptance": "ndt_action_verified", "required_operations": ["project"], "review_answer": review_answer},
            {"node_id": "compose", "worker": "temporary", "role": "writer", "task": "compose output", "depends_on": ["collect"]},
        ],
    }))
    if review_answer:
        plan = result["data"]
        assert plan["status"] == "review_required" and len(seen) == 1
        page = asyncio.run(ndt.plan_store.inspect(plan["plan_id"], node_id="collect", max_chars=4000))
        page = asyncio.run(ndt.plan_store.inspect(plan["plan_id"], node_id="collect", offset=4000,
            expected_revision=page["revision"], expected_hash=plan["nodes"][0]["answer_sha256"]))
        result = asyncio.run(ndt.execute({"operation": "plan", "resume_plan_id": plan["plan_id"], "expected_revision": page["revision"],
            "reviewed_nodes": [{"node_id": "collect", "answer_sha256": plan["nodes"][0]["answer_sha256"], "note": "Checked full interpretation."}]}))
    assert result["data"]["status"] == "completed", result["data"]
    assert len(seen) == 2


def test_required_dependency_reads_need_unique_direct_reviewed_sources():
    source = {"node_id": "source", "worker": "temporary", "role": "reader", "task": "source"}
    consumer = {"node_id": "consumer", "worker": "temporary", "role": "writer", "task": "consumer", "depends_on": ["source"]}
    for ids in (["missing"], ["source", "source"]):
        with pytest.raises(ValidationError, match="unique direct dependencies"):
            PlanNode.model_validate({**consumer, "required_dependency_reads": ids})
    with pytest.raises(ValidationError, match="need review_answer"):
        PlanInput(operation="plan", nodes=[source, {**consumer, "required_dependency_reads": ["source"]}])


@pytest.mark.parametrize("size", [18, 9000])
def test_required_dependency_read_coverage_is_bound_to_each_node_attempt(size):
    from app.ndt.planning import dependency_reader

    source_text = "甲" * size
    digest = hashlib.sha256(source_text.encode()).hexdigest()
    source = PlanNode(node_id="source", worker="temporary", role="reader", task="source", review_answer=True)
    leaves = [PlanNode(node_id=name, worker="temporary", role="writer", task=name, depends_on=["source"],
                       required_dependency_reads=["source"]) for name in ("complete", "skip", "wrong", "gap")]
    previous = [{"node_id": "source", "state": "completed", "answer_sha256": digest,
                 "lead_review": {"answer_sha256": digest}, "data": accepted_delivery(source_text)}]

    async def exercise():
        read_complete = asyncio.Event()

        async def worker(action):
            role = action["task"].splitlines()[0]
            packet, = json.loads(action["task"].splitlines()[-1])
            assert not packet["answer"] and packet["read_dependency"]["required_full_answer"]
            reader = dependency_reader.get()
            if role == "complete":
                offset, parts = 0, []
                while offset is not None:
                    page = await reader.ainvoke({"node_id": "source", "sha256": digest, "offset": offset, "limit": 4000})
                    parts.append(page["content"])
                    offset = page["next_offset"]
                assert "".join(parts) == source_text
                read_complete.set()
            else:
                await read_complete.wait()
                if role == "wrong":
                    wrong = await reader.ainvoke({"node_id": "source", "sha256": "0" * 64})
                    assert wrong["status"] == "unavailable"
                if role == "gap":
                    await reader.ainvoke({"node_id": "source", "sha256": digest, "limit": 1})
                    skip_page = await reader.ainvoke({"node_id": "source", "sha256": digest, "offset": 2})
                    assert skip_page["reason"] == "dependency_read_must_be_contiguous" and skip_page["next_offset"] == 1
            return {"state": "succeeded", "data": accepted_delivery("child delivered")}

        out = await execute_plan([source, *leaves], worker, previous_results=previous)
        accepted = {row["node_id"]: row for row in out["nodes"]}
        assert accepted["complete"]["state"] == "completed"
        assert accepted["complete"]["attempts"][0]["dependency_reads"]["source"] == {
            "answer_sha256": digest, "total_chars": size, "read_chars": size}
        for role, count in (("skip", 0), ("wrong", 0), ("gap", 1)):
            assert accepted[role]["reason"] == "required_dependency_reads_incomplete"
            assert accepted[role]["attempts"][0]["dependency_reads"]["source"]["read_chars"] == count
        assert dependency_reader.get() is None

    asyncio.run(exercise())


def test_required_dependency_reads_survive_the_same_paused_attempt():
    from app.ndt.planning import dependency_reader

    result = "甲" * 4200
    digest = hashlib.sha256(result.encode()).hexdigest()
    source = PlanNode(node_id="source", worker="temporary", role="reader", task="source", review_answer=True)
    child = PlanNode(node_id="child", worker="temporary", role="writer", task="child", depends_on=["source"],
                     required_dependency_reads=["source"])
    parent = {"node_id": "source", "state": "completed", "answer_sha256": digest,
              "lead_review": {"answer_sha256": digest}, "data": accepted_delivery(result)}

    async def exercise():
        async def pause(action):
            first = await dependency_reader.get().ainvoke({"node_id": "source", "sha256": digest})
            assert first["next_offset"] == 4000
            return {"state": "waiting_approval"}

        initial = await execute_plan([source, child], pause, previous_results=[parent])
        pending = initial["nodes"][-1]
        assert pending["attempts"][0]["dependency_reads"]["source"]["read_chars"] == 4000

        async def resume(action):
            last = await dependency_reader.get().ainvoke({"node_id": "source", "sha256": digest, "offset": 4000})
            assert last["content"] == result[4000:]
            return {"state": "succeeded", "data": accepted_delivery("complete")}

        final = await execute_plan([source, child], resume, previous_results=initial["nodes"])
        assert final["status"] == "completed"
        attempts = final["nodes"][-1]["attempts"]
        assert len(attempts) == 1 and attempts[0]["attempt"] == 1
        assert attempts[0]["dependency_reads"]["source"]["read_chars"] == len(result)

    asyncio.run(exercise())


def test_required_dependency_reads_gate_project_tools_in_the_worker(ndt, monkeypatch):
    from langchain_core.messages import ToolMessage

    source_text = "复核通过的上游正文"
    digest = hashlib.sha256(source_text.encode()).hexdigest()
    project = {"name": "ndt_action", "args": {"action": {"operation": "project"}}}
    model = CaptureModel(responses=[
        AIMessage(content="", tool_calls=[{**project, "id": "too-early"}]),
        AIMessage(content="", tool_calls=[{"name": "read_dependency", "id": "required-read", "args": {"node_id": "source", "sha256": digest}}]),
        AIMessage(content="", tool_calls=[{**project, "id": "after-read"}]),
        AIMessage(content="已核对上游正文和项目。"),
    ])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, model)
    source = PlanNode(node_id="source", worker="temporary", role="reader", task="source", review_answer=True)
    child = PlanNode(node_id="child", worker="temporary", role="reader", task="child", depends_on=["source"],
                     required_dependency_reads=["source"], acceptance="ndt_action_verified", tools=["ndt_action"],
                     required_operations=["project"])

    async def exercise():
        async def worker(action):
            if action["task"] == "source":
                return {"state": "succeeded", "data": accepted_delivery(source_text)}
            return await ndt.execute(action)

        store = ndt.plan_store
        initial = await execute_persisted_plan(PlanInput(operation="plan", nodes=[source, child]), store=store,
                                               execute_action=worker, node_factory=PlanNode.model_validate)
        assert initial["status"] == "review_required" and not model.captured
        resume = PlanInput(operation="plan", resume_plan_id=initial["plan_id"], expected_revision=initial["revision"],
                           reviewed_nodes=[{"node_id": "source", "answer_sha256": digest, "note": "已核对上游的完整复核正文。"}])
        await execute_persisted_plan(resume, store=store, execute_action=worker, node_factory=PlanNode.model_validate)
        saved = await store.read(initial["plan_id"])
        assert saved.results[-1]["attempts"][-1]["dependency_reads"]["source"] == {
            "answer_sha256": digest, "total_chars": len(source_text), "read_chars": len(source_text)}
        return await ndt.trace()

    trace = asyncio.run(exercise())
    messages = {m.tool_call_id: m for m in model.captured[-1] if isinstance(m, ToolMessage)}
    rejected = json.loads(messages["too-early"].content)
    assert rejected["reason"] == "required_dependency_reads_incomplete" and rejected["effect_status"] == "not_started"
    assert json.loads(messages["required-read"].content)["content"] == source_text
    assert json.loads(messages["after-read"].content)["state"] == "succeeded"
    assert sum(row["operation"] == "project" for row in trace) == 1


def test_plan_executes_through_real_delegate_and_keeps_receipt(ndt, monkeypatch):
    worker = CaptureModel(responses=[AIMessage(content="planned")])
    ndt.delegate, _ = real_delegate(ndt, monkeypatch, worker)
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [{"node_id": "plan", "worker": "ndt-plan-engineer", "task": "prepare the inspection outline"}],
    }))
    node = result["data"]["nodes"][0]
    assert result["state"] == "blocked"
    assert node["state"] == "review_required"
    assert node["reason"] == "text_review_required"
    assert len(node["answer_sha256"]) == 64
    assert node["data"]["answer"] == "planned"
    assert node["data"]["delegation_receipt"]["execution_status"] == "completed"


def test_plan_retries_failed_receipt_then_completes(ndt):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append(task)
        if len(calls) == 1:
            return delivery("failed", status="execution_failed", execution_status="failed")
        assert "上次执行未通过服务端验收" in task
        return accepted_delivery("recovered")

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [{"node_id": "retry", "worker": "temporary", "role": "worker", "task": "do work", "max_attempts": 2}],
    }))
    node = result["data"]["nodes"][0]
    assert result["state"] == "succeeded"
    assert node["state"] == "completed"
    assert len(node["attempts"]) == 2


def test_plan_does_not_retry_after_partial_mutation(ndt):
    calls = 0

    async def delegate(expert, task, **kwargs):
        nonlocal calls
        calls += 1
        return delivery(
            "created a draft before a later action failed",
            status="execution_failed",
            execution_status="failed",
            actions=[
                {
                    "operation": "draft_create",
                    "state": "succeeded",
                    "error_code": None,
                    "output_refs": {"deliverable_id": "draft-1"},
                },
                {"operation": "draft_update", "state": "failed", "error_code": "tool_failed", "output_refs": {}},
            ],
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [{
            "node_id": "write",
            "worker": "ndt-report-writer",
            "task": "create and update a report",
            "acceptance": "ndt_action_verified",
            "required_operations": ["draft_update"],
            "max_attempts": 3,
        }],
    }))
    node = result["data"]["nodes"][0]
    assert result["state"] == "blocked"
    assert result["error_code"] == "plan_blocked"
    assert node["state"] == "blocked"
    assert node["reason"] == "partial_mutation_requires_recovery"
    assert len(node["attempts"]) == 1
    assert calls == 1

    original_receipt = copy.deepcopy(node["data"]["delegation_receipt"])
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)

    async def recover():
        async def must_not_repeat(action):
            raise AssertionError("The successful draft creation must not execute again")

        resume = PlanInput(operation="plan", resume_plan_id=result["data"]["plan_id"],
                           expected_revision=result["data"]["revision"])
        with pytest.raises(PlanConflictError, match="already committed"):
            await execute_persisted_plan(resume.model_copy(update={"retry_nodes": ["write"]}),
                store=store, execute_action=must_not_repeat, node_factory=PlanNode.model_validate)
        resumed = await execute_persisted_plan(resume, store=store, execute_action=must_not_repeat,
                                              node_factory=PlanNode.model_validate)
        assert resumed["status"] == "blocked"
        assert resumed["nodes"][0]["data"]["delegation_receipt"] == original_receipt
        assert not resumed["resumable_nodes"]

    asyncio.run(recover())
    assert calls == 1


def test_plan_does_not_repeat_successful_external_write_after_worker_failure():
    calls = []

    async def execute(action):
        calls.append(action)
        saved = delivery("File saved before the worker failed", status="execution_failed", execution_status="failed")
        saved["delegation_receipt"].update(
            tool_calls={"total": 1, "by_name": {"write_conversation_file": 1}},
            tool_results={"succeeded": 1, "failed": 0, "by_name": {"write_conversation_file": 1}},
        )
        return {"state": "failed", "error_code": "tool_failed", "data": saved}

    node = PlanNode(node_id="export", worker="temporary", role="file writer", task="Write the requested file",
                    tools=["write_conversation_file"], acceptance="tool_executed",
                    required_tools=["write_conversation_file"], max_attempts=2)
    result = asyncio.run(execute_plan([node], execute))
    assert result["status"] == "blocked"
    assert result["nodes"][0]["reason"] == "partial_mutation_requires_recovery"
    assert result["nodes"][0]["data"]["delegation_receipt"]["tool_results"]["by_name"] == {"write_conversation_file": 1}
    assert len(result["nodes"][0]["attempts"]) == len(calls) == 1


def test_plan_keeps_unknown_effect_fenced_after_restart(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    action = PlanInput(operation="plan", nodes=[PlanNode(node_id="external", worker="temporary", role="worker", task="Run once")])
    calls = []

    async def delegate(request):
        calls.append(request)
        return {"state": "failed", "error_code": "tool_failed", "delegation_receipt": {
            "execution_status": "failed", "delegation_id": "old-phase", "cleanup_incomplete": True,
            "effect_status": "unknown", "actions": [],
        }}

    async def run():
        async def execute(plan_action, plan_store=store):
            return await execute_persisted_plan(plan_action, store=plan_store, execute_action=delegate, node_factory=PlanNode.model_validate)

        initial = await execute(action)
        node = initial["nodes"][0]
        assert initial["status"] == "blocked"
        assert node["effect_status"] == "unknown"
        assert len(node["attempts"]) == len(calls) == 1
        assert initial["resumable_nodes"] == []
        assert initial["resume_available"] is False

        restarted = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
        resume = PlanInput(operation="plan", resume_plan_id=initial["plan_id"], expected_revision=initial["revision"])
        with pytest.raises(PlanConflictError, match="must be verified"):
            await execute(resume.model_copy(update={"retry_nodes": ["external"]}), restarted)
        implicit = await execute(resume, restarted)
        assert implicit["status"] == "blocked"
        assert implicit["nodes"][0]["delegation_receipt"]["delegation_id"] == "old-phase"
        assert len(calls) == 1

    asyncio.run(run())


def test_plan_interruption_keeps_unknown_effect_recorded_during_child_cleanup(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    action = PlanInput(operation="plan", nodes=[PlanNode(node_id="external", worker="temporary", role="worker", task="Run once")])

    async def run():
        started = asyncio.Event()

        async def delegate(_):
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                await record_plan_unknown_effect.get()("active-phase", "original-run")
                raise

        owner = asyncio.create_task(execute_persisted_plan(action, store=store, execute_action=delegate, node_factory=PlanNode.model_validate))
        await started.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner
        records, _ = await store.list(limit=5, offset=0)
        node = records[0].results[0]
        assert node["state"] == "blocked" and node["effect_status"] == "unknown"
        assert node["unresolved_effect"] == {"delegation_id": "active-phase", "run_id": "original-run"}

    asyncio.run(run())


def test_plan_does_not_continue_research_after_mutation(ndt):
    calls = 0

    async def delegate(expert, task, **kwargs):
        nonlocal calls
        calls += 1
        return delivery(
            "saved partial research",
            status="lead_review_required",
            tool_calls=2,
            actions=[
                {
                    "operation": "draft_create",
                    "state": "succeeded",
                    "error_code": None,
                    "output_refs": {"deliverable_id": "draft-1"},
                }
            ],
            research={"research_id": "research-1", "outcome": "needs_more", "next_strategy": "fetch source"},
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [{
            "node_id": "mixed",
            "worker": "ndt-report-writer",
            "allow_web": True,
            "task": "research and save",
            "research_goals": ["confirm the policy"],
            "acceptance": "ndt_action_verified",
            "required_operations": ["draft_create"],
            "max_attempts": 3,
        }],
    }))
    node = result["data"]["nodes"][0]
    assert result["state"] == "blocked"
    assert node["reason"] == "partial_mutation_requires_recovery"
    assert len(node["attempts"]) == 1
    assert calls == 1


def test_plan_blocks_mutation_not_declared_by_acceptance(ndt):
    calls = 0

    async def delegate(expert, task, **kwargs):
        nonlocal calls
        calls += 1
        return delivery(
            "saved despite text-only acceptance",
            status="tool_verified",
            tool_calls=1,
            actions=[
                {
                    "operation": "draft_create",
                    "state": "succeeded",
                    "error_code": None,
                    "output_refs": {"deliverable_id": "draft-1"},
                }
            ],
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [{
            "node_id": "write",
            "worker": "ndt-report-writer",
            "task": "save a report",
            "max_attempts": 3,
        }],
    }))
    node = result["data"]["nodes"][0]
    assert result["state"] == "blocked"
    assert node["state"] == "blocked"
    assert node["reason"] == "undeclared_mutation_requires_recovery:draft_create"
    assert len(node["attempts"]) == 1
    assert calls == 1


def test_plan_rejects_ndt_read_under_text_delivery(ndt):
    async def delegate(expert, task, **kwargs):
        return delivery(
            "read the project",
            status="tool_verified",
            tool_calls=1,
            actions=[{"operation": "project", "state": "succeeded", "error_code": None, "output_refs": {}}],
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [{"node_id": "read", "worker": "ndt-plan-engineer", "task": "read project", "max_attempts": 3}],
    }))
    node = result["data"]["nodes"][0]
    assert result["state"] == "failed"
    assert node["reason"] == "undeclared_ndt_actions:project"
    assert len(node["attempts"]) == 1


def test_plan_stops_at_human_parameter_gate(ndt):
    calls = 0

    async def delegate(expert, task, **kwargs):
        nonlocal calls
        calls += 1
        return delivery(
            "need the probe frequency",
            status="action_incomplete",
            tool_calls=1,
            actions=[
                {
                    "operation": "wait_parameters",
                    "state": "waiting_parameters",
                    "error_code": None,
                    "output_refs": {},
                }
            ],
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [
            {"node_id": "inspect", "worker": "ndt-data-analyst", "task": "inspect the dataset", "max_attempts": 3},
            {"node_id": "report", "worker": "ndt-report-writer", "task": "write the report", "depends_on": ["inspect"]},
        ],
    }))
    nodes = {node["node_id"]: node for node in result["data"]["nodes"]}
    assert result["state"] == "blocked"
    assert nodes["inspect"]["reason"] == "human_input_required"
    assert len(nodes["inspect"]["attempts"]) == 1
    assert nodes["report"]["reason"] == "dependency_not_accepted"
    assert calls == 1


def test_failed_acceptance_blocks_dependants(ndt):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append(task)
        return delivery("text only")

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [
            {
                "node_id": "must_write",
                "worker": "ndt-report-writer",
                "task": "write",
                "acceptance": "ndt_action_verified",
                "required_operations": ["draft_create"],
                "max_attempts": 3,
            },
            {"node_id": "review", "worker": "temporary", "role": "reviewer", "task": "review", "depends_on": ["must_write"]},
        ],
    }))
    nodes = {node["node_id"]: node for node in result["data"]["nodes"]}
    assert result["state"] == "failed"
    assert result["error_code"] == "plan_failed"
    assert nodes["must_write"]["reason"] == "required_operations_missing:draft_create"
    assert nodes["review"]["state"] == "blocked"
    assert nodes["review"]["attempts"] == []
    assert calls == ["write"]


def test_tool_acceptance_requires_each_named_tool(ndt):
    async def delegate(expert, task, **kwargs):
        result = delivery("searched once", tool_calls=2)
        result["delegation_receipt"]["tool_calls"]["by_name"] = {"web_search": 2}
        return result

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [{
            "node_id": "search",
            "worker": "temporary",
            "role": "web researcher",
            "task": "search and fetch the source",
            "tools": ["web_search", "web_fetch"],
            "acceptance": "tool_executed",
            "required_tools": ["web_search", "web_fetch"],
            "max_attempts": 1,
        }],
    }))
    node = result["data"]["nodes"][0]
    assert result["state"] == "failed"
    assert node["reason"] == "required_tools_missing:web_fetch"


def test_receipt_counts_only_successful_matched_tool_results():
    result = build_delegation_receipt(
        delegation_id="d", fingerprint="f", expert="temporary", role="reader",
        execution_status="completed", trace=DelegationTrace("d"),
        ai_messages=[{"tool_calls": [
            {"id": "search-1", "name": "web_search"},
            {"id": "fetch-1", "name": "web_fetch"},
        ]}],
        tool_results=[
            {"tool_call_id": "search-1", "succeeded": True},
            {"tool_call_id": "fetch-1", "succeeded": False},
            {"tool_call_id": "not-requested", "succeeded": True},
        ],
        usage_records=[], queue_ms=0, execution_ms=0, cleanup_ms=0, elapsed_ms=0, web_enabled=False,
    )
    assert result["tool_calls"]["by_name"] == {"web_fetch": 1, "web_search": 1}
    assert result["tool_results"]["by_name"] == {"web_search": 1}
    assert result["tool_results"]["failed_by_name"] == {"web_fetch": 1}


def test_tool_acceptance_rejects_failed_result_and_requires_review_after_success(ndt):
    succeeded = False

    async def delegate(expert, task, **kwargs):
        result = delivery("source summary", status="lead_review_required", tool_calls=1)
        result["delegation_receipt"]["tool_calls"]["by_name"] = {"web_fetch": 1}
        result["delegation_receipt"]["tool_results"] = {
            "by_name": {"web_fetch": 1} if succeeded else {},
            "failed_by_name": {} if succeeded else {"web_fetch": 1},
        }
        return result

    ndt.delegate = delegate
    node = {
        "node_id": "fetch", "worker": "temporary", "role": "reader", "task": "fetch source",
        "tools": ["web_fetch"], "acceptance": "tool_executed", "required_tools": ["web_fetch"], "max_attempts": 1,
    }
    failed = asyncio.run(ndt.execute({"operation": "plan", "nodes": [node]}))
    assert failed["data"]["nodes"][0]["reason"] == "required_tools_not_succeeded:web_fetch"
    succeeded = True
    review = asyncio.run(ndt.execute({"operation": "plan", "nodes": [node]}))
    assert review["data"]["nodes"][0]["state"] == "review_required"
    assert review["data"]["ready_for_delivery"] is False


def test_text_review_requires_matching_hash_and_releases_downstream(ndt):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append(task)
        return delivery("ROOT" if task == "root" else "LEAF")

    ndt.delegate = delegate
    first = asyncio.run(ndt.execute({"operation": "plan", "nodes": [
        {"node_id": "root", "worker": "temporary", "role": "reader", "task": "root"},
        {"node_id": "leaf", "worker": "temporary", "role": "writer", "task": "leaf", "depends_on": ["root"]},
    ]}))
    plan = first["data"]
    root = plan["nodes"][0]
    assert plan["status"] == "review_required"
    assert plan["ready_for_delivery"] is False
    assert root["state"] == "review_required"
    assert plan["nodes"][1]["state"] == "blocked"
    assert calls == ["root"]

    rejected = asyncio.run(ndt.execute({
        "operation": "plan", "resume_plan_id": plan["plan_id"], "expected_revision": plan["revision"],
        "reviewed_nodes": [{"node_id": "root", "answer_sha256": "0" * 64, "note": "Checked source and scope"}],
    }))
    assert rejected["state"] == "failed"
    assert calls == ["root"]

    second = asyncio.run(ndt.execute({
        "operation": "plan", "resume_plan_id": plan["plan_id"], "expected_revision": plan["revision"],
        "reviewed_nodes": [{"node_id": "root", "answer_sha256": root["answer_sha256"], "note": "Checked source and scope"}],
    }))
    second_plan = second["data"]
    assert second_plan["nodes"][0]["state"] == "completed"
    assert second_plan["nodes"][1]["state"] == "review_required"
    assert second_plan["resumed_nodes"] == ["leaf"]
    assert len(calls) == 2
    assert "ROOT" in calls[1]
    assert '"lead_review_accepted":true' in calls[1]

    final = asyncio.run(ndt.execute({
        "operation": "plan", "resume_plan_id": plan["plan_id"], "expected_revision": second_plan["revision"],
        "reviewed_nodes": [{"node_id": "leaf", "answer_sha256": second_plan["nodes"][1]["answer_sha256"], "note": "Checked final output"}],
    }))
    assert final["data"]["status"] == "completed"
    assert final["data"]["ready_for_delivery"] is True
    assert len(calls) == 2


@pytest.mark.parametrize("committed_root", [False, True], ids=["text_review", "committed_write_review"])
def test_review_and_targeted_retry_release_both_chains(ndt, committed_root):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append(task)
        if task.startswith("retry") and len([call for call in calls if call.startswith("retry")]) == 1:
            return delivery("failed", status="execution_failed", execution_status="failed")
        if task == "root":
            if committed_root:
                return delivery("ROOT", status="lead_review_required", actions=[
                    {"operation": "draft_create", "state": "succeeded", "output_refs": {"deliverable_id": "draft-1"}}])
            return delivery("ROOT")
        return accepted_delivery("DONE")

    ndt.delegate = delegate
    root_definition = {"node_id": "root", "worker": "temporary", "role": "reader", "task": "root"}
    if committed_root:
        root_definition = {"node_id": "root", "worker": "ndt-report-writer", "task": "root",
                           "acceptance": "ndt_action_verified", "required_operations": ["draft_create"]}
    first = asyncio.run(ndt.execute({"operation": "plan", "nodes": [
        root_definition,
        {"node_id": "leaf", "worker": "temporary", "role": "writer", "task": "leaf", "depends_on": ["root"]},
        {"node_id": "retry", "worker": "temporary", "role": "reader", "task": "retry", "max_attempts": 1},
    ]}))
    plan = first["data"]
    root = next(node for node in plan["nodes"] if node["node_id"] == "root")
    resumed = asyncio.run(ndt.execute({
        "operation": "plan", "resume_plan_id": plan["plan_id"], "expected_revision": plan["revision"],
        "retry_nodes": ["retry"],
        "reviewed_nodes": [{"node_id": "root", "answer_sha256": root["answer_sha256"], "note": "Checked original source"}],
    }))
    assert resumed["data"]["status"] == "completed"
    assert resumed["data"]["resumed_nodes"] == ["leaf", "retry"]
    assert len(calls) == 4
    assert calls.count("root") == 1


def test_exact_ndt_operation_satisfies_verified_acceptance(ndt):
    async def delegate(expert, task, **kwargs):
        return delivery(
            "saved",
            status="tool_verified",
            tool_calls=1,
            actions=[{"operation": "draft_create", "state": "succeeded", "error_code": None, "output_refs": {"deliverable_id": "draft-1"}}],
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [{
            "node_id": "save",
            "worker": "ndt-report-writer",
            "task": "save report",
            "acceptance": "ndt_action_verified",
            "required_operations": ["draft_create"],
        }],
    }))
    assert result["state"] == "succeeded"
    assert result["data"]["nodes"][0]["state"] == "completed"


@pytest.mark.parametrize("acceptance", ["analysis_succeeded", "ndt_action_verified"])
def test_analysis_success_requires_accepted_result_before_report_runs(ndt, acceptance):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append(expert)
        if expert == "ndt-data-analyst":
            return delivery(
                "analysis still running", status="tool_verified",
                actions=[{"operation": "result", "state": "succeeded", "output_refs": {
                    "analysis_id": "analysis-1", "result_id": None, "output_sha256": "a" * 64,
                }}],
            )
        return accepted_delivery("report written")

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({"operation": "plan", "nodes": [
        {"node_id": "analysis", "worker": "ndt-data-analyst", "task": "read accepted result", "acceptance": acceptance, "required_operations": ["result"]},
        {"node_id": "report", "worker": "ndt-report-writer", "task": "write report", "depends_on": ["analysis"]},
    ]}))
    nodes = {node["node_id"]: node for node in result["data"]["nodes"]}
    assert nodes["analysis"]["state"] == "blocked"
    assert nodes["analysis"]["reason"] == "analysis_result_not_accepted"
    assert nodes["report"]["state"] == "blocked"
    assert calls == ["ndt-data-analyst"]


def test_analysis_success_accepts_result_with_matching_receipt(ndt):
    async def delegate(expert, task, **kwargs):
        return delivery(
            "accepted", status="tool_verified",
            actions=[{"operation": "result", "state": "succeeded", "output_refs": {
                "analysis_id": "analysis-1", "result_id": "result-1", "output_sha256": "a" * 64,
            }}],
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({"operation": "plan", "nodes": [{
        "node_id": "analysis", "worker": "ndt-data-analyst", "task": "read accepted result",
        "acceptance": "analysis_succeeded", "required_operations": ["result"],
    }]}))
    assert result["data"]["nodes"][0]["state"] == "completed"


def test_analysis_success_rejects_submit_as_completion():
    with pytest.raises(ValidationError, match="analysis_succeeded requires"):
        PlanNode.model_validate({
            "node_id": "analysis", "worker": "ndt-data-analyst", "task": "submit analysis",
            "acceptance": "analysis_succeeded", "required_operations": ["submit"],
        })


def test_result_waits_for_success_and_keeps_failed_runs_unaccepted(ndt):
    ndt.analysis.status = AsyncMock(side_effect=[SimpleNamespace(state="running"), SimpleNamespace(state="succeeded")])
    ndt.analysis.execution = AsyncMock(return_value={
        "analysis_id": "analysis-1", "state": "succeeded", "result_id": "result-1", "output_sha256": "a" * 64,
    })
    refs = {}
    result = asyncio.run(ndt.dispatch(StatusInput(operation="result", analysis_id="analysis-1", wait_seconds=1), refs))
    assert result["result_id"] == "result-1"
    assert refs["output_sha256"] == "a" * 64
    assert ndt.analysis.status.await_count == 2

    ndt.analysis.status = AsyncMock(return_value=SimpleNamespace(state="failed"))
    failed_refs = {}
    failed = asyncio.run(ndt.dispatch(StatusInput(operation="result", analysis_id="analysis-2", wait_seconds=1), failed_refs))
    assert failed["result_id"] is None and failed["state"] == "failed"
    assert failed_refs["result_id"] is None


def test_verified_action_with_web_research_waits_for_lead_review(ndt):
    async def delegate(expert, task, **kwargs):
        return delivery(
            "saved with sourced context", status="lead_review_required",
            actions=[{"operation": "draft_create", "state": "succeeded", "error_code": None, "output_refs": {"deliverable_id": "draft-1"}}],
            research={"research_id": "research-1", "outcome": "ready_for_review"},
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({"operation": "plan", "nodes": [{
        "node_id": "save", "worker": "ndt-report-writer", "task": "save sourced draft",
        "acceptance": "ndt_action_verified", "required_operations": ["draft_create"],
    }]}))
    assert result["data"]["nodes"][0]["state"] == "review_required"
    assert result["data"]["nodes"][0]["reason"] == "lead_review_required"


def test_research_continues_then_stops_for_lead_review(ndt):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return delivery(
                "continue",
                status="lead_review_required",
                research={"research_id": "research-1", "outcome": "needs_more", "next_strategy": "check official page"},
            )
        assert kwargs["research_id"] == "research-1"
        return delivery(
            "review",
            status="lead_review_required",
            research={"research_id": "research-1", "outcome": "ready_for_review"},
        )

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [
            {"node_id": "research", "worker": "ndt-policy-expert", "task": "research policy", "allow_web": True, "research_goals": ["confirm policy"], "max_attempts": 2},
            {"node_id": "write", "worker": "ndt-report-writer", "task": "write verified result", "depends_on": ["research"]},
        ],
    }))
    nodes = {node["node_id"]: node for node in result["data"]["nodes"]}
    assert result["state"] == "blocked"
    assert result["error_code"] == "plan_review_required"
    assert nodes["research"]["state"] == "review_required"
    assert len(nodes["research"]["attempts"]) == 2
    assert nodes["write"]["state"] == "blocked"


@pytest.mark.parametrize("has_new_evidence", [False, True])
def test_plan_allows_one_exploration_without_source_bound_goal_progress(ndt, has_new_evidence):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append(kwargs.get("research_id"))
        count = len(calls)
        claims = [{"goal_id": "q1", "evidence_id": "source-1", "content_hash": "body-hash", "quote": "The issued notice."}]
        return delivery("staged result", status="lead_review_required", research={
            "research_id": "research-1",
            "goals": {"q1": "Confirm the published policy", "q2": "Check the application scope"},
            "outcome": "needs_more" if count <= 2 else "ready_for_review",
            "next_strategy": f"Check the next official source ({count})",
            "claims": claims if count >= 2 and has_new_evidence else [],
            "gaps": ["Need supporting evidence" if count == 1 else "Check another required fact"],
        })

    ndt.delegate = delegate
    result = asyncio.run(ndt.execute({"operation": "plan", "nodes": [
        {"node_id": "research", "worker": "ndt-policy-expert", "task": "research policy",
         "allow_web": True, "research_goals": ["confirm policy"], "max_attempts": 3},
    ]}))
    node = result["data"]["nodes"][0]
    if has_new_evidence:
        assert calls == [None, "research-1", "research-1"]
        assert node["state"] == "review_required"
    else:
        assert calls == [None, "research-1"]
        assert node["state"] == "blocked" and node["reason"] == "research_no_progress"
        assert node["data"]["research"]["gaps"] == ["Check another required fact"]


def test_plan_restores_research_continuation_without_resetting_attempt_limit():
    calls = []
    node = PlanNode(node_id="research", worker="ndt-policy-expert", task="Research the policy",
                    allow_web=True, research_goals=["Confirm requirements"], max_attempts=2)

    async def execute(action):
        calls.append(action)
        if len(calls) == 2:
            return {"state": "waiting_approval", "error_code": None, "data": None}
        research = {"research_id": "research-1", "goals": {"q1": "Confirm requirements"},
                    "outcome": "needs_more", "next_strategy": "Read the official source"}
        if len(calls) == 3:
            research["claims"] = [{"goal_id": "q1", "evidence_id": "source-1", "content_hash": "body-hash",
                                   "quote": "The issued notice."}]
        return {"state": "succeeded", "data": delivery("staged result", status="lead_review_required", research=research)}

    async def exercise():
        paused = await execute_plan([node], execute)
        assert paused["nodes"][0]["state"] == "waiting_approval"
        return await execute_plan([node], execute, plan_id=paused["plan_id"], previous_results=paused["nodes"])

    result = asyncio.run(exercise())
    final = result["nodes"][0]
    assert [action.get("research_id") for action in calls] == [None, "research-1", "research-1"]
    assert final["state"] == "blocked" and final["reason"] == "research_attempts_exhausted"
    assert [attempt["attempt"] for attempt in final["attempts"]] == [1, 2]


def test_subagent_usage_cache_accumulates_plan_children():
    tool_call_id = "plan-usage-cache"
    pop_cached_subagent_usage(tool_call_id)
    _cache_subagent_usage(tool_call_id, {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12})
    _cache_subagent_usage(tool_call_id, {"input_tokens": 20, "output_tokens": 3, "total_tokens": 23})
    assert pop_cached_subagent_usage(tool_call_id) == {"input_tokens": 30, "output_tokens": 5, "total_tokens": 35}


def test_saved_plan_resumes_only_failed_chain_with_new_tools_instance(ndt):
    initial_calls = []

    async def first_delegate(expert, task, **kwargs):
        initial_calls.append(task)
        if task == "fail root":
            return delivery("failed", status="execution_failed", execution_status="failed")
        if task == "keep root":
            return accepted_delivery("K" * 5000)
        return accepted_delivery(task)

    ndt.delegate = first_delegate
    first = asyncio.run(ndt.execute({
        "operation": "plan",
        "nodes": [
            {"node_id": "keep", "worker": "temporary", "role": "keeper", "task": "keep root", "max_attempts": 1},
            {"node_id": "fail", "worker": "temporary", "role": "worker", "task": "fail root", "max_attempts": 1},
            {"node_id": "leaf", "worker": "temporary", "role": "writer", "task": "write leaf", "depends_on": ["fail"]},
        ],
    }))
    first_plan = first["data"]
    assert first["state"] == "failed"
    assert {task for task in initial_calls} == {"keep root", "fail root"}

    saved = asyncio.run(ndt.plan_store.read(first_plan["plan_id"]))
    kept = next(node for node in saved.results if node["node_id"] == "keep")
    assert len(kept["data"]["answer"]) == 4000
    assert kept["data"]["answer_truncated"] is True

    fresh = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id)
    resumed_calls = []

    async def second_delegate(expert, task, **kwargs):
        resumed_calls.append(task)
        if task.startswith("fail root"):
            assert "operator supplied corrected input" in task
            return accepted_delivery("RECOVERED")
        assert task.startswith("write leaf")
        assert "RECOVERED" not in task and '"lead_review_accepted":false' in task
        return accepted_delivery("LEAF_DONE")

    fresh.delegate = second_delegate
    resumed = asyncio.run(fresh.execute({
        "operation": "plan",
        "resume_plan_id": first_plan["plan_id"],
        "expected_revision": first_plan["revision"],
        "retry_nodes": ["fail"],
        "resume_instruction": "operator supplied corrected input",
    }))
    nodes = {node["node_id"]: node for node in resumed["data"]["nodes"]}
    assert resumed["state"] == "succeeded"
    assert resumed["data"]["resumed"] is True
    assert resumed["data"]["resumed_nodes"] == ["fail", "leaf"]
    assert len(resumed_calls) == 2
    assert nodes["keep"]["data"]["answer_truncated"] is True
    assert [attempt["attempt"] for attempt in nodes["fail"]["attempts"]] == [1, 2]
    assert nodes["leaf"]["state"] == "completed"

    stale = asyncio.run(fresh.execute({
        "operation": "plan",
        "resume_plan_id": first_plan["plan_id"],
        "expected_revision": first_plan["revision"],
    }))
    assert stale["state"] == "failed"
    assert stale["error_code"] == "stale_version"

    other_scope = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id + "-other", project_id=ndt.project_id)
    assert asyncio.run(other_scope.read(first_plan["plan_id"])).status == "completed"
    other_project = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id + "-other")
    with pytest.raises(PlanNotFoundError):
        asyncio.run(other_project.read(first_plan["plan_id"]))


def test_standalone_plan_executes_temporary_dag_and_rejects_fixed_experts(ndt):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append(task)
        return accepted_delivery("ROOT" if task == "root" else "LEAF")

    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id="standalone-plan-thread", project_id="")
    tool = standalone_delegate_tool(delegate, plan_store=store)
    result = asyncio.run(tool.ainvoke({
        "action": {
            "operation": "plan",
            "nodes": [
                {"node_id": "root", "worker": "temporary", "role": "reader", "task": "root"},
                {"node_id": "leaf", "worker": "temporary", "role": "writer", "task": "leaf", "depends_on": ["root"]},
            ],
        }
    }))
    assert result["state"] == "succeeded"
    assert result["data"]["status"] == "completed"
    assert len(calls) == 2

    denied = asyncio.run(tool.ainvoke({
        "action": {
            "operation": "plan",
            "nodes": [{"node_id": "fixed", "worker": "ndt-plan-engineer", "task": "plan"}],
        }
    }))
    assert denied["state"] == "failed"
    assert denied["error_code"] == "permission_denied"


def test_first_turn_standalone_web_plan_preserves_scope_and_upstream_context(ndt):
    calls = []

    async def delegate(expert, task, **kwargs):
        calls.append((kwargs["role"], task))
        if kwargs["role"] == "planner":
            return delivery("Approved research brief")
        result = accepted_delivery("Sources found")
        result["delegation_receipt"].update(tool_calls={"by_name": {"web_search": 1}},
                                            tool_results={"by_name": {"web_search": 1}})
        return result

    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id="first-turn-web-plan", project_id="")
    tool = standalone_delegate_tool(delegate, plan_store=store)
    runtime = SimpleNamespace(state={"messages": [HumanMessage(content="Compare both vendors")]})
    web = {"worker": "temporary", "depends_on": ["brief"], "tools": ["web_search"],
           "acceptance": "tool_executed", "required_tools": ["web_search"]}
    result = asyncio.run(tool.coroutine(runtime=runtime, action={"operation": "plan", "nodes": [
        {"node_id": "brief", "worker": "temporary", "role": "planner", "task": "Prepare the common brief"},
        {**web, "node_id": "vendor_a", "role": "researcher-a", "task": "Check vendor A's latest results"},
        {**web, "node_id": "vendor_b", "role": "researcher-b", "task": "Check vendor B's latest results"},
    ]}))
    assert result["data"]["status"] == "review_required"
    assert calls == [("planner", "Prepare the common brief")]
    brief = result["data"]["nodes"][0]
    result = asyncio.run(tool.coroutine(runtime=runtime, action={"operation": "plan",
        "resume_plan_id": result["data"]["plan_id"], "expected_revision": result["data"]["revision"],
        "reviewed_nodes": [{"node_id": "brief", "answer_sha256": brief["answer_sha256"], "note": "Checked the complete research brief"}]}))
    assert result["data"]["status"] == "review_required"
    by_role = dict(calls)
    assert by_role["researcher-a"].startswith("Check vendor A's latest results")
    assert by_role["researcher-b"].startswith("Check vendor B's latest results")
    assert all("Approved research brief" in by_role[role] for role in ("researcher-a", "researcher-b"))


def test_only_one_resume_claim_wins_for_the_same_revision(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    node = PlanNode.model_validate({"node_id": "retry", "worker": "temporary", "role": "worker", "task": "retry"})

    async def race():
        created = await store.create([node])
        revision = await store.save(created.plan_id, expected_revision=created.revision, status="failed", results=[])
        return await asyncio.gather(
            store.claim(created.plan_id, expected_revision=revision),
            store.claim(created.plan_id, expected_revision=revision),
            return_exceptions=True,
        )

    results = asyncio.run(race())
    assert sum(not isinstance(result, Exception) for result in results) == 1
    assert sum(isinstance(result, PlanConflictError) for result in results) == 1


def test_interrupted_plan_state_can_resume_all_unfinished_nodes(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    plan = PlanInput.model_validate({
        "operation": "plan",
        "nodes": [
            {"node_id": "one", "worker": "temporary", "role": "worker", "task": "one"},
            {"node_id": "two", "worker": "temporary", "role": "worker", "task": "two"},
        ],
    })
    started = asyncio.Event()
    release = asyncio.Event()

    async def run_and_cancel():
        record = await store.create(plan.nodes)
        revision = record.revision
        active = 0

        async def persist(status, results):
            nonlocal revision
            revision = await store.save(record.plan_id, expected_revision=revision, status=status, results=results)

        async def wait_action(action):
            nonlocal active
            active += 1
            if active == 2:
                started.set()
            await release.wait()

        task = asyncio.create_task(execute_plan(plan.nodes, wait_action, plan_id=record.plan_id, on_update=persist))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return record.plan_id

    plan_id = asyncio.run(run_and_cancel())
    interrupted = asyncio.run(store.read(plan_id))
    assert interrupted.status == "interrupted"
    assert {node["state"] for node in interrupted.results} == {"interrupted"}

    async def recover(action):
        return {"action_id": action["task"], "state": "succeeded", "error_code": None, "data": accepted_delivery(action["task"])}

    resumed = asyncio.run(execute_persisted_plan(
        PlanInput.model_validate({"operation": "plan", "resume_plan_id": plan_id, "expected_revision": interrupted.revision}),
        store=store,
        execute_action=recover,
        node_factory=PlanNode.model_validate,
    ))
    assert resumed["status"] == "completed"
    assert resumed["resumed_nodes"] == ["one", "two"]
    assert all(node["state"] == "completed" for node in resumed["nodes"])


def test_blocked_fan_in_preserves_independent_running_branch():
    finished = []

    async def execute_action(action):
        if action["task"] == "fast":
            return {"action_id": "fast", "state": "blocked", "error_code": "needs_input", "data": None}
        await asyncio.sleep(0.02)
        finished.append(action["task"])
        return {"action_id": action["task"], "state": "succeeded", "data": accepted_delivery(action["task"])}

    plan = PlanInput.model_validate({"operation": "plan", "nodes": [
        {"node_id": "fast", "worker": "temporary", "role": "worker", "task": "fast"},
        {"node_id": "slow", "worker": "temporary", "role": "worker", "task": "slow"},
        {"node_id": "join", "worker": "temporary", "role": "worker", "task": "join", "depends_on": ["fast", "slow"]},
    ]})
    result = asyncio.run(execute_plan(plan.nodes, execute_action))
    states = {node["node_id"]: node for node in result["nodes"]}
    assert result["status"] == "blocked"
    assert states["join"]["blocked_by"] == ["fast"]
    assert states["slow"]["state"] == "completed" and finished == ["slow"]


def test_invalid_resume_request_does_not_claim_plan(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    node = PlanNode.model_validate({"node_id": "retry", "worker": "temporary", "role": "worker", "task": "retry"})

    async def exercise():
        record = await store.create([node])
        revision = await store.save(record.plan_id, expected_revision=record.revision, status="failed", results=[])
        invalid = PlanInput.model_validate({"operation": "plan", "resume_plan_id": record.plan_id, "expected_revision": revision, "retry_nodes": ["missing"]})
        with pytest.raises(PlanConflictError, match="not part"):
            await execute_persisted_plan(invalid, store=store, execute_action=lambda action: None, node_factory=PlanNode.model_validate)
        unchanged = await store.read(record.plan_id)
        assert unchanged.status == "failed" and unchanged.revision == revision
        valid = PlanInput.model_validate({"operation": "plan", "resume_plan_id": record.plan_id, "expected_revision": revision, "retry_nodes": ["retry"]})

        async def accepted(action):
            return {"action_id": "ok", "state": "succeeded", "data": accepted_delivery("done")}

        resumed = await execute_persisted_plan(valid, store=store, execute_action=accepted, node_factory=PlanNode.model_validate)
        assert resumed["status"] == "completed"

    asyncio.run(exercise())


def test_gateway_startup_marks_abandoned_running_plan_interrupted(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    node = PlanNode.model_validate({"node_id": "one", "worker": "temporary", "role": "worker", "task": "one"})

    async def exercise():
        record = await store.create([node])
        assert await recover_running_plans(ndt.sf) >= 1
        saved = await store.read(record.plan_id)
        assert saved.status == "interrupted" and saved.revision == record.revision + 1
        assert saved.results == []  # With a journal, no recorded admission means no dispatch.
        assert await recover_running_plans(ndt.sf) == 0

    asyncio.run(exercise())


def test_legacy_interrupted_plan_fences_potential_effects_without_admission_history(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    nodes = [PlanNode(node_id="write", worker="ndt-report-writer", task="Save a draft"),
             PlanNode(node_id="update", worker="ndt-report-writer", task="Update a draft"),
             PlanNode(node_id="explain", worker="temporary", role="reader", task="Explain the notes")]
    dispatched = []

    async def execute(action):
        dispatched.append(action["operation"])
        return {"state": "succeeded", "data": accepted_delivery("Explained")}

    async def exercise():
        record = await store.create(nodes)
        async with ndt.sf() as session:
            row = await session.get(NdtExecutionPlanRow, record.plan_id)
            # Absence or an old failure may predate a lost write attempt in legacy journals.
            row.results_json = {"nodes": [{"node_id": "update", "state": "failed", "effect_status": "not_started"}]}
            await session.commit()
        assert await recover_running_plans(ndt.sf) == 1
        recovered = await store.read(record.plan_id)
        assert all(result["effect_status"] == "unknown" for result in recovered.results)
        assert all(result["unresolved_effect"]["reason"] == "legacy_interrupted_attempt" for result in recovered.results)
        resume = PlanInput(operation="plan", resume_plan_id=record.plan_id, expected_revision=recovered.revision)
        resumed = await execute_persisted_plan(resume, store=store, execute_action=execute, node_factory=PlanNode.model_validate)
        assert resumed["resumed_nodes"] == ["explain"]
        assert [result["state"] for result in resumed["nodes"]] == ["blocked", "blocked", "completed"]
        assert dispatched == ["delegate_temporary"]

    asyncio.run(exercise())


def test_explicitly_resumed_plan_replays_paused_attempt_only_in_its_original_run(ndt):
    from app.ndt.approvals import current_approval_runtime, current_tool_execution_id

    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    other_thread = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id + "-other", project_id=ndt.project_id)
    review_node = PlanNode(node_id="review", worker="temporary", role="reader", task="Explain the notes")
    node = PlanNode(node_id="write", worker="ndt-report-writer", task="Save a draft")
    attempts = []

    async def persist():
        pass

    control = SimpleNamespace(store=SimpleNamespace(run_id="original-run"), state={"plans": {}}, persist=persist, task_contract=None)

    async def execute(action):
        attempts.append(current_tool_execution_id.get())
        if len(attempts) == 1:
            return {"state": "waiting_approval", "data": None}
        return {"state": "succeeded", "data": accepted_delivery("Saved")}

    async def exercise():
        saved = await store.create([review_node, node])
        answer_hash = hashlib.sha256(b"Reviewed note").hexdigest()
        await store.save(saved.plan_id, expected_revision=saved.revision, status="review_required", results=[
            {"node_id": "review", "worker": "temporary", "state": "review_required", "answer_sha256": answer_hash,
             "data": delivery("Reviewed note")}])
        revision = await store.mark_visible_previews(await store.read(saved.plan_id))
        action = PlanInput(operation="plan", resume_plan_id=saved.plan_id, expected_revision=revision,
                           retry_nodes=["write"], reviewed_nodes=[
                               {"node_id": "review", "answer_sha256": answer_hash, "note": "Verified the text"}])
        run_token = current_approval_runtime.set(control)
        call_token = current_tool_execution_id.set("original-parent-call")
        try:
            waited = await execute_persisted_plan(action, store=store, execute_action=execute, node_factory=PlanNode.model_validate)
            assert waited["status"] == "waiting_approval"
            assert waited["nodes"][1]["pause_origin"]["run_id"] == "original-run"
            other_token = current_tool_execution_id.set("unrelated-parent-call")
            try:
                with pytest.raises(PlanConflictError, match="original run"):
                    await execute_persisted_plan(action.model_copy(update={"expected_revision": waited["revision"]}),
                        store=other_thread, execute_action=execute, node_factory=PlanNode.model_validate)
            finally:
                current_tool_execution_id.reset(other_token)
            completed = await execute_persisted_plan(action, store=store, execute_action=execute, node_factory=PlanNode.model_validate)
            assert completed["status"] == "completed"
            assert completed["nodes"][0]["lead_review"]["note"] == "Verified the text"
            assert len(attempts) == 2 and attempts[0] == attempts[1]
        finally:
            current_tool_execution_id.reset(call_token)
            current_approval_runtime.reset(run_token)

    asyncio.run(exercise())


def test_project_plan_can_be_discovered_inspected_and_resumed_in_another_thread(ndt):
    origin = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    continuation = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id + "-next", project_id=ndt.project_id)
    node = PlanNode.model_validate({"node_id": "one", "worker": "temporary", "role": "worker", "task": "finish the saved task"})

    async def exercise():
        created = await origin.create([node])
        revision = await origin.save(created.plan_id, expected_revision=created.revision, status="failed", results=[])
        listed, next_offset = await continuation.list(limit=20, offset=0)
        assert next_offset is None and any(row.plan_id == created.plan_id for row in listed)
        inspected = await continuation.read(created.plan_id)
        assert inspected.origin_thread_id == ndt.thread_id and inspected.revision == revision
        continuation_tool = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id + "-next", project_id=ndt.project_id)
        listed_action = await continuation_tool.execute({"operation": "plan", "list_saved": True})
        assert listed_action["state"] == "succeeded"
        assert any(row["plan_id"] == created.plan_id for row in listed_action["data"]["plans"])
        inspected_action = await continuation_tool.execute({"operation": "plan", "inspect_plan_id": created.plan_id, "inspect_node_id": "one"})
        assert inspected_action["state"] == "succeeded"
        assert inspected_action["data"]["status"] == "failed"
        assert inspected_action["data"]["selected_node"]["definition"]["task"] == "finish the saved task"
        action = PlanInput.model_validate({"operation": "plan", "resume_plan_id": created.plan_id, "expected_revision": revision})

        async def accepted(node_action):
            return {"action_id": "done", "state": "succeeded", "data": accepted_delivery("finished")}

        resumed = await execute_persisted_plan(action, store=continuation, execute_action=accepted, node_factory=PlanNode.model_validate)
        assert resumed["status"] == "completed"
        private = PlanStore(ndt.sf, owner=ndt.owner, thread_id="standalone-a", project_id="")
        standalone = await private.create([node])
        with pytest.raises(PlanNotFoundError):
            await PlanStore(ndt.sf, owner=ndt.owner, thread_id="standalone-b", project_id="").read(standalone.plan_id)

    asyncio.run(exercise())


def test_dependency_handoff_keeps_fourth_successful_required_result():
    actions = [
        {"operation": "project", "state": "succeeded", "output_refs": {}},
        {"operation": "analyses", "state": "succeeded", "output_refs": {}},
        {"operation": "status", "state": "succeeded", "output_refs": {"analysis_id": "analysis"}},
        {"operation": "result", "state": "succeeded", "output_refs": {
            "analysis_id": "analysis", "result_id": "accepted-result", "output_sha256": "a" * 64}},
    ]

    async def execute(action):
        if action["task"] == "read accepted result":
            return {"state": "succeeded", "data": accepted_delivery("accepted", actions=actions)}
        assert "accepted-result" in action["task"] and "a" * 64 in action["task"]
        return {"state": "succeeded", "data": accepted_delivery("report")}

    plan = PlanInput.model_validate({"operation": "plan", "nodes": [
        {"node_id": "analysis", "worker": "ndt-data-analyst", "task": "read accepted result",
         "acceptance": "analysis_succeeded", "required_operations": ["result"]},
        {"node_id": "report", "worker": "temporary", "role": "writer", "task": "write report", "depends_on": ["analysis"]},
    ]})
    result = asyncio.run(execute_plan(plan.nodes, execute))
    assert result["status"] == "completed"


def test_dependency_context_bounds_optional_refs_without_erasing_required_refs():
    required = {"analysis_id": "analysis", "result_id": "accepted-result", "output_sha256": "a" * 64}
    actions = [
        {"operation": "search", "state": "succeeded", "output_refs": {
            "evidence": [{"clause_id": str(i), "hash": "b" * 64} for i in range(20)],
            "evidence_statuses": {str(i): {"status": "current", "verification_source": "official", "verified_at": "2026-10-10"} for i in range(20)}}},
        {"operation": "result", "state": "succeeded", "output_refs": required},
        {"operation": "result", "state": "failed", "output_refs": {"result_id": "failed-result"}},
    ]
    digest = hashlib.sha256(("A" * 1800).encode()).hexdigest()
    results = {"analysis": {"state": "completed", "required_operations": ["result"], "answer_sha256": digest,
        "lead_review": {"answer_sha256": digest}, "data": accepted_delivery("A" * 1800, actions=actions)}}
    context = _dependency_context(SimpleNamespace(depends_on=["analysis"]), results)
    packet = json.loads(context.split("\n")[-1])[0]
    assert len(context.split("\n")[-1]) <= 4000
    assert required in packet["action_outputs"]
    assert "failed-result" not in context
    assert packet["omitted_action_outputs"] == 1


def test_dependency_context_reduces_text_before_required_evidence_refs():
    refs = {"evidence": [{"standard_id": f"standard-{i}", "clause_id": str(i), "content_hash": "b" * 64} for i in range(20)]}
    actions = [{"operation": "search", "state": "succeeded", "output_refs": refs}]
    digest = hashlib.sha256(("A" * 1800).encode()).hexdigest()
    results = {"search": {"state": "completed", "required_operations": ["search"], "answer_sha256": digest,
        "lead_review": {"answer_sha256": digest}, "data": accepted_delivery("A" * 1800, actions=actions)}}
    context = _dependency_context(SimpleNamespace(depends_on=["search"]), results)
    packet = json.loads(context.split("\n")[-1])[0]
    assert len(context.split("\n")[-1]) <= 4000 and refs in packet["action_outputs"]
    assert packet["answer_truncated"] and len(packet["answer"]) < 1800


def test_required_refs_overflow_blocks_only_dependent_node():
    calls = []

    async def execute(action):
        calls.append(action["task"])
        if action["task"] == "search evidence":
            refs = {"evidence": [{"clause_id": f"clause-{i}", "content_hash": "a" * 64, "standard_id": "standard"} for i in range(20)],
                    "evidence_statuses": {f"clause-{i}": {"status": "current", "verification_source": "official", "verified_at": "2026-10-10"} for i in range(20)}}
            return {"state": "succeeded", "data": accepted_delivery("found", actions=[{"operation": "search", "state": "succeeded", "output_refs": refs}])}
        return {"state": "succeeded", "data": accepted_delivery("independent finished")}

    plan = PlanInput.model_validate({"operation": "plan", "nodes": [
        {"node_id": "search", "worker": "ndt-standards-expert", "task": "search evidence", "acceptance": "ndt_action_verified", "required_operations": ["search"]},
        {"node_id": "dependent", "worker": "temporary", "role": "writer", "task": "should not start", "depends_on": ["search"]},
        {"node_id": "independent", "worker": "temporary", "role": "writer", "task": "independent"},
    ]})
    result = asyncio.run(execute_plan(plan.nodes, execute))
    nodes = {node["node_id"]: node for node in result["nodes"]}
    assert nodes["dependent"]["reason"] == "required_dependency_refs_exceed_context_limit"
    assert nodes["independent"]["state"] == "completed" and "should not start" not in calls


async def create_review_plan(store, answer):
    async def execute(action):
        return {"state": "succeeded", "data": delivery(answer)}

    action = PlanInput.model_validate({"operation": "plan", "nodes": [{"node_id": "draft", "worker": "temporary", "role": "writer", "task": "write requested text"}]})
    return await execute_persisted_plan(action, store=store, execute_action=execute, node_factory=PlanNode.model_validate)


def test_long_delivery_survives_restart_and_requires_full_scoped_read(ndt):
    answer = "所请求的完整交付。" * 700
    origin = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    continuation = PlanStore(ndt.sf, owner=ndt.owner, thread_id="next-thread", project_id=ndt.project_id)

    async def exercise():
        created = await create_review_plan(origin, answer)
        saved = await continuation.read(created["plan_id"])
        node = saved.results[0]
        assert len(node["data"]["answer"]) == 4000 and node["data"]["answer_truncated"]
        assert node["answer_sha256"] == hashlib.sha256(answer.encode()).hexdigest()
        assert answer not in json.dumps(plan_view(saved), ensure_ascii=False)
        assert "deliveries" not in plan_view(saved, node_id="draft")
        review = {"node_id": "draft", "answer_sha256": node["answer_sha256"], "note": "Reviewed all original text and task scope"}
        async def resume(revision):
            return await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", "resume_plan_id": saved.plan_id,
                "expected_revision": revision, "reviewed_nodes": [review]}), store=continuation,
                execute_action=AsyncMock(side_effect=AssertionError("Must not rerun reviewed delivery")), node_factory=PlanNode.model_validate)
        with pytest.raises(PlanConflictError, match="complete original"):
            await resume(saved.revision)
        with pytest.raises(PlanConflictError, match="consecutively"):
            await continuation.inspect(saved.plan_id, node_id="draft", offset=4000, expected_hash=node["answer_sha256"], expected_revision=saved.revision)
        page = await continuation.inspect(saved.plan_id, node_id="draft", max_chars=1000)
        chunks = [page["selected_node"]["result"]["data"]["answer"]]
        with pytest.raises(PlanConflictError, match="complete original"):
            await resume(page["revision"])
        # The fresh store models a Gateway restart; progress lives in the saved plan.
        fresh = PlanStore(ndt.sf, owner=ndt.owner, thread_id="next-thread", project_id=ndt.project_id)
        while page["selected_node"]["delivery_page"]["next_offset"] is not None:
            page = await fresh.inspect(saved.plan_id, node_id="draft", offset=page["selected_node"]["delivery_page"]["next_offset"],
                max_chars=1000, expected_hash=node["answer_sha256"], expected_revision=page["revision"])
            chunks.append(page["selected_node"]["result"]["data"]["answer"])
        assert "".join(chunks) == answer and page["selected_node"]["delivery_page"]["complete_text_read"]
        completed = await resume(page["revision"])
        assert completed["status"] == "completed"
        for other in (PlanStore(ndt.sf, owner="other-owner", thread_id="next-thread", project_id=ndt.project_id),
                      PlanStore(ndt.sf, owner=ndt.owner, thread_id="next-thread", project_id="other-project")):
            with pytest.raises(PlanNotFoundError):
                await other.inspect(saved.plan_id, node_id="draft")

    asyncio.run(exercise())


def test_delivery_pages_allow_overlap_after_preview_and_replay(ndt):
    answer = "A" * 6000
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)

    async def exercise():
        created = await create_review_plan(store, answer)
        answer_hash = created["nodes"][0]["answer_sha256"]
        page = await store.inspect(created["plan_id"], node_id="draft", max_chars=1000)
        # The initial tool result already exposed a 4,000-character prefix.
        assert page["revision"] == created["revision"]
        for offset in range(1000, 6000, 1000):
            page = await store.inspect(created["plan_id"], node_id="draft", offset=offset, max_chars=1000,
                expected_hash=answer_hash, expected_revision=page["revision"])
        assert page["selected_node"]["delivery_page"]["complete_text_read"]
        repeated = await store.inspect(created["plan_id"], node_id="draft", max_chars=1000)
        replay = await store.inspect(created["plan_id"], node_id="draft", offset=1000, max_chars=1000,
            expected_hash=answer_hash, expected_revision=repeated["revision"])
        assert replay["revision"] == page["revision"] and replay["selected_node"]["delivery_page"]["complete_text_read"]

    asyncio.run(exercise())


def test_delivery_read_progress_is_thread_private_and_pages_reject_stale_identity(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id="standalone-first", project_id="")

    async def exercise():
        created = await create_review_plan(store, "A" * 6000)
        with pytest.raises(PlanNotFoundError):
            await PlanStore(ndt.sf, owner=ndt.owner, thread_id="standalone-second", project_id="").inspect(created["plan_id"], node_id="draft")
        with pytest.raises(PlanConflictError, match="revision changed"):
            await store.inspect(created["plan_id"], node_id="draft", offset=4000, expected_hash=created["nodes"][0]["answer_sha256"], expected_revision=created["revision"] - 1)
        with pytest.raises(PlanConflictError, match="Delivery changed"):
            await store.inspect(created["plan_id"], node_id="draft", offset=4000, expected_hash="f" * 64, expected_revision=created["revision"])
        with pytest.raises(ValidationError, match="Continuation pages"):
            PlanInput.model_validate({"operation": "plan", "inspect_plan_id": created["plan_id"], "inspect_node_id": "draft", "inspect_offset": 4000})

    asyncio.run(exercise())


def test_delivery_read_cas_cannot_clobber_claim_or_other_reader(ndt):
    origin = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    other = PlanStore(ndt.sf, owner=ndt.owner, thread_id="other-reader", project_id=ndt.project_id)

    async def exercise():
        created = await create_review_plan(origin, "A" * 6000)
        saved = await origin.read(created["plan_id"])
        read_a, read_b = copy.deepcopy(saved.delivery_reads), copy.deepcopy(saved.delivery_reads)
        key = next(iter(saved.deliveries))
        read_a["reader-a"] = {key: 1000}
        read_b["reader-b"] = {key: 1000}
        await origin._save_reads(saved, read_a)
        with pytest.raises(PlanConflictError, match="changed while reading"):
            await other._save_reads(saved, read_b)
        current = await origin.read(saved.plan_id)
        assert "reader-a" in current.delivery_reads and "reader-b" not in current.delivery_reads
        claimed = await origin.claim(current.plan_id, expected_revision=current.revision)
        with pytest.raises(PlanConflictError, match="changed while reading"):
            await other._save_reads(current, read_b)
        assert (await origin.read(current.plan_id)).revision == claimed.revision
        with pytest.raises(PlanConflictError, match="pause or finish"):
            await origin.inspect(current.plan_id, node_id="draft")

    asyncio.run(exercise())


@pytest.mark.parametrize("corrupt", ["content", "missing"])
def test_full_delivery_integrity_is_checked_before_page_or_review(ndt, corrupt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)

    async def exercise():
        created = await create_review_plan(store, "complete short answer")
        async with ndt.sf() as session:
            row = await session.get(NdtExecutionPlanRow, created["plan_id"])
            payload = copy.deepcopy(row.results_json)
            if corrupt == "content":
                next(iter(payload["deliveries"].values()))["answer"] = "tampered short answer"
            else:
                payload["deliveries"] = {}
            row.results_json = payload
            await session.commit()
        with pytest.raises(PlanConflictError):
            await store.inspect(created["plan_id"], node_id="draft")
        with pytest.raises(PlanConflictError):
            await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", "resume_plan_id": created["plan_id"],
                "expected_revision": created["revision"], "reviewed_nodes": [{"node_id": "draft", "answer_sha256": created["nodes"][0]["answer_sha256"], "note": "Reviewed the exact requested answer"}]}),
                store=store, execute_action=AsyncMock(), node_factory=PlanNode.model_validate)

    asyncio.run(exercise())


def test_legacy_truncated_delivery_fails_closed_and_requires_explicit_retry(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)

    async def exercise():
        created = await create_review_plan(store, "A" * 6000)
        async with ndt.sf() as session:
            row = await session.get(NdtExecutionPlanRow, created["plan_id"])
            payload = copy.deepcopy(row.results_json)
            payload.pop("deliveries")
            payload.pop("delivery_reads")
            payload["nodes"][0]["data"].pop("delivery_ref")
            row.results_json = payload
            await session.commit()
        inspected = await store.inspect(created["plan_id"], node_id="draft")
        assert inspected["selected_node"]["delivery_page"]["retry_required"] is True
        with pytest.raises(PlanConflictError, match="explicitly retry"):
            await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", "resume_plan_id": created["plan_id"], "expected_revision": created["revision"],
                "reviewed_nodes": [{"node_id": "draft", "answer_sha256": created["nodes"][0]["answer_sha256"], "note": "Cannot review a truncated answer"}]}),
                store=store, execute_action=AsyncMock(), node_factory=PlanNode.model_validate)
        execute = AsyncMock(return_value={"state": "succeeded", "data": delivery("complete replacement")})
        retried = await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", "resume_plan_id": created["plan_id"],
            "expected_revision": created["revision"], "retry_nodes": ["draft"]}), store=store, execute_action=execute, node_factory=PlanNode.model_validate)
        assert execute.await_count == 1 and retried["status"] == "review_required"
        assert retried["nodes"][0]["data"]["answer_truncated"] is False

    asyncio.run(exercise())


def test_same_text_new_attempt_does_not_inherit_complete_read(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)

    async def exercise():
        created = await create_review_plan(store, "A" * 6000)
        old_hash = created["nodes"][0]["answer_sha256"]
        page = await store.inspect(created["plan_id"], node_id="draft", offset=4000, expected_hash=old_hash, expected_revision=created["revision"])
        execute = AsyncMock(return_value={"state": "succeeded", "data": delivery("A" * 6000)})
        retried = await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", "resume_plan_id": created["plan_id"], "expected_revision": page["revision"], "retry_nodes": ["draft"]}),
            store=store, execute_action=execute, node_factory=PlanNode.model_validate)
        assert retried["nodes"][0]["answer_sha256"] == old_hash
        with pytest.raises(PlanConflictError, match="complete original"):
            await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", "resume_plan_id": created["plan_id"], "expected_revision": retried["revision"],
                "reviewed_nodes": [{"node_id": "draft", "answer_sha256": old_hash, "note": "Old attempt was fully read previously"}]}), store=store, execute_action=execute, node_factory=PlanNode.model_validate)

    asyncio.run(exercise())


def test_final_preview_cannot_advance_another_threads_claim(ndt, monkeypatch):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    other = PlanStore(ndt.sf, owner=ndt.owner, thread_id="other-thread", project_id=ndt.project_id)
    original_read = store.read
    claimed = []

    async def claim_before_final_read(plan_id):
        saved = await original_read(plan_id)
        if saved.status == "review_required" and not claimed:
            claimed.append(await other.claim(plan_id, expected_revision=saved.revision))
            return await original_read(plan_id)
        return saved

    monkeypatch.setattr(store, "read", claim_before_final_read)

    async def exercise():
        with pytest.raises(PlanConflictError, match="before its delivery preview"):
            await create_review_plan(store, "A" * 6000)
        current = await original_read(claimed[0].plan_id)
        assert current.status == "running" and current.revision == claimed[0].revision
        assert current.delivery_reads == {}

    asyncio.run(exercise())
