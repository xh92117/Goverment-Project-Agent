"""Evidence-stage settlement through the real worker tool and graph entry points."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from test_ndt_library import activate, build, library, request  # noqa: F401
from test_ndt_library_audit_fixes import standard
from test_ndt_phase_approvals import setup
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway  # noqa: F401
from test_ndt_stage7 import ndt  # noqa: F401

from app.ndt.approvals import ApprovalMiddleware, ApprovalRuntime
from app.ndt.kb.runtime import read_standard_evidence, standard_search, standalone_tools
from app.ndt.kb.schemas import LibraryReference, StandardsLookup
from app.ndt.research import ResearchRun


def test_completed_evidence_handoff_stops_parallel_and_restored_work(ndt, library, tmp_path):  # noqa: F811
    contents = request(library, "# 5.2 检测\n\n仅在原文规定的检测条件下使用记录值。",
                       document_type="standard", standard=standard())
    activate(library, build(library, contents))
    hits = standard_search(ndt.owner, "private", StandardsLookup(
        standard_number="SYNTHETIC-IE", query="检测条件", strategy="keyword"))
    reference = hits["results"][0]["reference"]
    quote = read_standard_evidence(ndt.owner, LibraryReference.model_validate(reference))["content"]
    read_original = {"name": "read_private_standard", "id": "selected-read", "args": {"reference": reference}}

    async def exercise():
        engine, store, control = await setup(tmp_path)
        effects = []

        async def search(query: str):
            """Search an external source."""
            effects.append(query)
            return {"results": []}

        try:
            search_tool = StructuredTool.from_function(coroutine=search, name="web_search")
            local_tools = {tool.name: tool for tool in standalone_tools("evidence-handoff")}
            read_tool = local_tools[read_original["name"]]
            tools = [read_tool, local_tools["search_private_standards"], search_tool]
            tool_names = [tool.name for tool in tools]
            child = await control.child(key="evidence", assignment="解释所问条款实际支持的检测条件", tools=tool_names)
            child.info.update(expert_role="temporary", require_stage_report=True)
            control.research = ResearchRun(control.app_config.subagents.research)
            child.batch = control.research.begin(research_id=None, binding=(ndt.owner, "evidence-handoff"),
                goals=(), assignment=child.info["assignment"], limits={"web_search": 1})
            approval = ApprovalMiddleware(control, child=child)
            summary = "已核对指定原文及适用条件。"
            report = {"name": "stage_progress", "id": "handoff", "args": {"outcome": "complete", "summary": summary, "remaining": [],
                "knowledge_claims": [{"statement": "记录值须按原文的检测条件使用。",
                                      "sources": [{"source_call_id": "source_1", "quote": quote}]}]}}
            model = CaptureModel(responses=[
                AIMessage(content="", tool_calls=[read_original]),
                AIMessage(content="", tool_calls=[{**read_original, "id": "unneeded-read"},
                    {"name": "search_private_standards", "id": "unneeded-search",
                     "args": {"search_request": {"query": "本地宽泛补查"}}},
                    {"name": "web_search", "id": "unneeded-web", "args": {"query": "宽泛补查"}}, report]),
            ])
            graph = create_agent(model=model, tools=[*tools, *approval.tools], middleware=[approval])
            result = await graph.ainvoke({"messages": [HumanMessage(content="解释所问条款的适用条件")]})
            replies = {message.tool_call_id: message for message in result["messages"] if isinstance(message, ToolMessage)}
            assert json.loads(replies["handoff"].content)["outcome"] == "complete"
            assert replies["selected-read"].status == "success"
            for skipped in ("unneeded-read", "unneeded-search", "unneeded-web"):
                assert replies[skipped].status == "error"
                assert json.loads(replies[skipped].content)["effect_status"] == "not_started"
            assert result["messages"][-1].content == summary
            assert child.info["model_calls"] == 2 and child.info["stage_tool_calls"] == 1
            assert not effects and not control.pending()
            assert child.batch.report is None

            snapshot = await store.snapshot()
            restored = ApprovalRuntime(store, config=snapshot["config"], app_config=control.app_config, saved=snapshot["runtime"])
            resumed_child = await restored.child(key="evidence", assignment=child.info["assignment"], tools=tool_names)
            resumed = ApprovalMiddleware(restored, child=resumed_child)

            async def unexpected_handler(request):
                pytest.fail("A settled evidence stage attempted another effect")

            async def run_tool(call):
                request = SimpleNamespace(tool_call=call, tool=read_tool, state={"messages": [AIMessage(content="", tool_calls=[call])]})
                return await resumed.awrap_tool_call(request, unexpected_handler)

            previous = await run_tool(read_original)
            assert previous.tool_call_id == "selected-read" and previous.status == "success"
            rejected = await run_tool({**read_original, "id": "late-read"})
            assert json.loads(rejected.content)["reason"] == "evidence_stage_settled"
            assert resumed_child.info["stage_tool_calls"] == 1 and not restored.pending()
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize(("expert", "outcome"), [("temporary", "partial"), ("ndt-report-writer", "complete")])
def test_partial_evidence_or_document_stage_keeps_existing_tool_admission(ndt, tmp_path, expert, outcome):  # noqa: F811
    async def exercise():
        engine, _, control = await setup(tmp_path)
        try:
            call = {"name": "read_private_evidence", "id": "next-required-read", "args": {"reference": {"anchor": "required"}}}
            child = await control.child(key="existing-flow", assignment="继续复核", tools=[call["name"]])
            child.info.update(expert_role=expert, require_stage_report=True,
                              stage_report={"outcome": outcome, "summary": "已有进展。", "remaining": ["读取必要原文。"]})
            approval = ApprovalMiddleware(control, child=child)

            async def handler(request):
                return ToolMessage(content='{"status":"ok"}', tool_call_id=call["id"], name=call["name"])

            result = await approval.awrap_tool_call(SimpleNamespace(tool_call=call, state={"messages": []}), handler)
            assert result.status == "success" and child.info["stage_tool_calls"] == 1
        finally:
            await engine.dispose()

    asyncio.run(exercise())
