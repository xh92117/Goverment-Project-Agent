"""Real approval/checkpoint/SQL flow with isolated synthetic report sources."""
import asyncio
from types import SimpleNamespace

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_ndt_phase_approvals import setup
from test_ndt_report_recovery import model_call
from test_ndt_report_validation import create
from test_ndt_result_references import seed_results, snapshot
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime, checkpoint_resume_input
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.execution_trace import ExecutionTrace
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge


def test_parent_repeated_approval_pause_reenters_tool_instead_of_delivering_old_waiting_result(tmp_path):
    async def run():
        engine, store, control = await setup(tmp_path)
        effects = []

        async def delegate():
            """Continue a child that can discover a further approval while resuming."""
            for stage in (1, 2):
                row = next((row for row in control.approvals if row["proposal"]["arguments"] == {"stage": stage}), None)
                if row is None:
                    await control.request("lead", reason="major_operation", operation="stage_continue",
                        arguments={"stage": stage}, binding={"display": ["synthetic child"]})
                    return {"state": "waiting_approval"}
                if row["state"] == "pending":
                    return {"state": "waiting_approval"}
            effects.append("saved")
            return {"state": "succeeded"}

        tool = StructuredTool.from_function(coroutine=delegate, name="delegate_temporary")
        model = CaptureModel(responses=[AIMessage(content="", tool_calls=[{"name": tool.name, "args": {}, "id": "child"}]),
                                        AIMessage(content="Completed")])
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "parent.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control)], checkpointer=saver)
                config = {"configurable": {"thread_id": "conversation"}}
                paused = await graph.ainvoke({"messages": [HumanMessage(content="Save")]}, config)
                assert paused.get("__interrupt__") and effects == []
                for stage in (1, 2):
                    approval = control.pending()[0]
                    await store.decide(approval["approval_id"], revision=approval["revision"], option_id="once", idempotency_key=f"stage-{stage}")
                    await control.refresh()
                    result = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                    if stage == 1:
                        assert result.get("__interrupt__") and effects == []
                        assert len(model.captured) == 1
                assert not result.get("__interrupt__") and effects == ["saved"]
                assert len(model.captured) == 2
        finally:
            await engine.dispose()
    asyncio.run(run())


def test_stop_summary_counts_actual_writes_once_and_never_counts_reads():
    def action(operation, identity):
        return {"operation": operation, "state": "succeeded", "output_refs": {"deliverable_id": identity}}
    control = SimpleNamespace(research=None, state={"children": {"writer": {"trace": [
        action("draft_create", "saved"), action("draft_update", "saved"),
        action("draft_read", "saved"), action("draft_read", "read-only"),
    ]}}})
    text = ApprovalMiddleware(control)._partial_answer()
    assert text.count("已保存的成果") == 1 and "saved" in text and "read-only" not in text


def test_report_approval_reconnect_saves_once_and_preserves_trace(ndt, tmp_path):
    async def run():
        _, published, _ = await seed_results(ndt)
        engine, store, control = await setup(tmp_path)
        bridge, events = MemoryStreamBridge(), MemoryRunEventStore()
        trace = ExecutionTrace(bridge, events, "conversation", "logical-run")
        control.execution_trace = trace
        tool = ndt.tool(allowed_operations={"draft_create"})
        child = await control.child(key="report", assignment="保存合成候选报告", tools=[tool.name], operations=ndt)
        model = CaptureModel(responses=[model_call(create([published])), AIMessage(content="已保存候选稿，待工程复核。")])
        before = await snapshot(ndt)
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "graph.db")) as saver:
                graph = create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                config = {"configurable": child.checkpoint_config(), "callbacks": [trace.callback(actor=child.phase_id, label="报告专家")]}
                paused = await graph.ainvoke({"messages": [HumanMessage(content="生成并保存合成报告")]}, config)
                assert paused["__interrupt__"] and await snapshot(ndt) == before
                approval = control.pending()[0]
                approval_key = "approval:" + approval["approval_id"]
                assert trace.entries[approval_key]["status"] == "waiting"
                assert "ended_at" not in trace.entries[approval_key]
                assert "保存草稿" in trace.entries[approval_key]["title"]
                await trace.finish("waiting_approval")
                resumed = ExecutionTrace(bridge, events, "conversation", "logical-run")
                await resumed.restore()
                control.execution_trace = resumed
                decision = dict(revision=approval["revision"], option_id="once", idempotency_key="same-decision")
                first = await store.decide(approval["approval_id"], **decision)
                assert await store.decide(approval["approval_id"], **decision) == first
                await control.refresh()
                config["callbacks"] = [resumed.callback(actor=child.phase_id, label="报告专家")]
                finished = await graph.ainvoke(await checkpoint_resume_input(graph, config), config)
                assert not finished.get("__interrupt__")
                await resumed.finish("success")
                assert (await snapshot(ndt))[0][0:2] == [1, 1]
                assert resumed.entries[approval_key]["status"] == "completed"
                writes = [e for e in resumed.entries.values() if e.get("title") == "ndt:draft_create"]
                assert len(writes) == 1 and writes[0]["status"] == "completed"
                assert writes[0]["tool_call_id"] == "write"
                saved = (await events.list_messages_by_run("conversation", "logical-run", limit=100))[-1]["content"]
                assert saved["reset"] and saved["revision"] > trace.revision
                assert all(e["status"] not in {"running", "waiting"} for e in saved["entries"])
        finally:
            if not trace.closed:
                await trace.finish("error")
            await engine.dispose()
    asyncio.run(run())


def test_parallel_writers_restore_distinct_calls_and_save_each_once(ndt, tmp_path):
    async def run():
        _, published, _ = await seed_results(ndt)
        engine, store, control = await setup(tmp_path)
        bridge, events = MemoryStreamBridge(queue_maxsize=2), MemoryRunEventStore()
        trace = ExecutionTrace(bridge, events, "conversation", "logical-run")
        control.attach_execution_trace(trace)
        tool = ndt.tool(allowed_operations={"draft_create"})
        children = [await control.child(key=key, assignment=key, tools=[tool.name], operations=ndt) for key in ("writer-a", "writer-b")]
        arrived = set()
        ready = asyncio.Event()
        for child in children:
            original = child.binding

            async def binding(call, *, runtime=None, child=child, original=original):
                result = await original(call, runtime=runtime)
                arrived.add(child.phase_id)
                if len(arrived) == 2:
                    ready.set()
                await asyncio.wait_for(ready.wait(), 5)
                return result

            child.binding = binding
        models = [CaptureModel(responses=[model_call(create([published], key=key)), AIMessage(content="Saved synthetic candidate")])
                  for key in ("parallel-a", "parallel-b")]
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "parallel.db")) as saver:
                graphs = [create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(control, child=child)], checkpointer=saver)
                          for child, model in zip(children, models)]
                configs = [{"configurable": child.checkpoint_config(), "callbacks": [trace.callback(actor=child.phase_id, label="报告专家")]}
                           for child in children]
                paused = await asyncio.gather(*(graph.ainvoke({"messages": [HumanMessage(content="Save") ]}, config)
                                                for graph, config in zip(graphs, configs)))
                assert all(result.get("__interrupt__") for result in paused)
                assert (await snapshot(ndt))[0][0:2] == [0, 0]
                approvals = control.pending()
                assert len(approvals) == 2 and len({row["phase_id"] for row in approvals}) == 2
                await trace.finish("waiting_approval")
                for index, row in enumerate(approvals):
                    decision = dict(revision=row["revision"], option_id="once", idempotency_key=f"decision-{index}")
                    accepted = await store.decide(row["approval_id"], **decision)
                    assert await store.decide(row["approval_id"], **decision) == accepted
                    if index == 0:
                        assert len([item for item in await store.list() if item["state"] == "pending"]) == 1
                        assert (await snapshot(ndt))[0][0:2] == [0, 0]
                saved = await store.snapshot()
                restored = ApprovalRuntime(store, config=saved["config"], app_config=control.app_config, saved=saved["runtime"])
                restored.lead_model = control.lead_model
                await restored.refresh()
                resumed = ExecutionTrace(bridge, events, "conversation", "logical-run")
                await resumed.restore()
                restored.attach_execution_trace(resumed)
                restored_children = [await restored.child(key=key, assignment=key, tools=[tool.name], operations=ndt)
                                     for key in ("writer-a", "writer-b")]
                assert [child.phase_id for child in restored_children] == [child.phase_id for child in children]
                graphs = [create_agent(model, tools=[tool], middleware=[ApprovalMiddleware(restored, child=child)], checkpointer=saver)
                          for child, model in zip(restored_children, models)]
                for child, config in zip(restored_children, configs):
                    config["callbacks"] = [resumed.callback(actor=child.phase_id, label="报告专家")]
                inputs = [await checkpoint_resume_input(graph, config) for graph, config in zip(graphs, configs)]
                finished = await asyncio.gather(*(graph.ainvoke(value, config) for graph, value, config in zip(graphs, inputs, configs)))
                assert all(not result.get("__interrupt__") for result in finished)
                await asyncio.gather(*(graph.ainvoke(None, config) for graph, config in zip(graphs, configs)))
                await resumed.finish("success")
                assert (await snapshot(ndt))[0][0:2] == [2, 2]
                assert [len(model.captured) for model in models] == [2, 2]
                writes = [entry for entry in resumed.entries.values() if entry.get("title") == "ndt:draft_create"]
                assert len(writes) == 2 and len({entry["actor_id"] for entry in writes}) == 2
                assert {entry["tool_call_id"] for entry in writes} == {"write"}
                assert all(entry["status"] == "completed" for entry in writes)
                stream = bridge.subscribe_execution("logical-run")
                replay = await anext(stream)
                assert replay.data["reset"] and replay.data["revision"] == resumed.revision
                assert len([entry for entry in replay.data["entries"] if entry.get("title") == "ndt:draft_create"]) == 2
                await stream.aclose()
        finally:
            if not trace.closed:
                await trace.finish("error")
            await engine.dispose()
    asyncio.run(run())
