"""Standard-status transitions with real evidence storage and offline model calls."""

import asyncio
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select, update
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage2 import publish
from test_ndt_stage2 import service as service
from test_ndt_stage3 import current
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import call
from test_ndt_stage7 import ndt as ndt

from app.ndt.agent import NdtScopeMiddleware, NdtState
from app.ndt.kb.retrieval import search_standards
from app.ndt.kb.schemas import StandardsSearch, StatusUpdate
from app.ndt.kb.service import StandardsService
from app.ndt.models import NdtActionRow
from app.ndt.roles import READ_ONLY_OPERATIONS
from app.ndt.tools import EvidenceContextInvalid
from deerflow.agents.middlewares.summarization_middleware import AgentBaseSummarizationMiddleware


def set_status(service, reference, status, *, status_source="synthetic status notice", status_checked_on="2026-09-28"):
    revision = service.store.state()["revision"]
    service.update_status(
        reference["standard_id"],
        StatusUpdate(status=status, status_source=status_source, status_checked_on=status_checked_on, expected_version=revision),
        key=f"status-{revision}",
    )


@pytest.mark.parametrize("operation", ["search", "evidence"])
def test_status_change_resets_checkpoint_before_summary_and_allows_historical_requery(ndt, service, operation):
    document = current(external_model=True)
    document.metadata.effective_on = date(2025, 1, 1)
    publish(service, document)
    reference = search_standards(service.owner, StandardsSearch(standard_number="SYNTHETIC-IE"))["results"][0]["reference"]
    initial = {"operation": "search", "search": {"standard_number": "SYNTHETIC-IE"}} if operation == "search" else {"operation": "evidence", "reference": reference}
    historical = {"operation": "search", "search": {"standard_number": "SYNTHETIC-IE", "statuses": ["superseded"], "valid_on": "2026-01-01"}}
    model = CaptureModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": initial}, "id": "initial"}]),
            AIMessage(content="OLD_CURRENT_CONCLUSION"),
            AIMessage(content="", tool_calls=[{"name": "ndt_action", "args": {"action": historical}, "id": "historical"}]),
            AIMessage(content="Historical edition retrieved; applicability still requires review."),
        ]
    )
    summary_model = CaptureModel(responses=[AIMessage(content="summary")])
    summarization = AgentBaseSummarizationMiddleware(model=summary_model, trigger=("messages", 6), keep=("messages", 2), token_counter=lambda messages: len(messages))
    graph = create_agent(
        model=model,
        tools=[ndt.tool(allowed_operations=READ_ONLY_OPERATIONS | {"search", "evidence"}, legacy_compatibility=True)],
        middleware=[NdtScopeMiddleware(ndt), summarization],
        state_schema=NdtState,
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": ndt.thread_id}}

    async def exercise():
        first = await graph.ainvoke({"messages": [HumanMessage(content="Check the current standard.")]}, config)
        assert first["messages"][-1].content == "OLD_CURRENT_CONCLUSION"
        original_actions = {row["action_id"] for row in await ndt.trace()}
        set_status(service, reference, "superseded")
        reset = await graph.ainvoke({"messages": [HumanMessage(content="OLD_CURRENT_SUMMARY", name="summary"), HumanMessage(content="Continue the report.")]}, config)
        assert len(model.captured) == 2
        assert summary_model.captured == []
        assert len(reset["messages"]) == 1
        assert "重新发送问题" in reset["messages"][0].content
        assert original_actions <= set(reset["ndt_invalidated_actions"])
        checkpoint = await graph.aget_state(config)
        assert len(checkpoint.values["messages"]) == 1
        assert "OLD_CURRENT" not in str(checkpoint.values["messages"])
        # Audit history survives the checkpoint reset.
        assert original_actions <= {row["action_id"] for row in await ndt.trace()}

        continued = await graph.ainvoke({"messages": [HumanMessage(content="Retrieve the historical edition for the inspection date.")]}, config)
        assert continued["messages"][-1].content.startswith("Historical edition retrieved")
        assert all("OLD_CURRENT" not in str(messages) for messages in model.captured[2:])
        historical_pack = json.loads(model.captured[-1][-1].content)["data"]
        assert historical_pack["count"] > 0
        assert all(row["current_status"]["status"] == "superseded" for row in historical_pack["results"])
        await ndt.revalidate_evidence()
        current_only = await ndt.execute({"operation": "search", "search": {"standard_number": "SYNTHETIC-IE"}})
        assert current_only["data"]["count"] == 0

    asyncio.run(exercise())


@pytest.mark.parametrize("restore_current", [False, True])
def test_new_read_does_not_hide_an_older_conflicting_status(ndt, service, restore_current):
    publish(service, current(external_model=True))
    original = call(ndt, operation="search", search={"standard_number": "SYNTHETIC-IE", "clause_number": "1"})
    reference = original["data"]["results"][0]["reference"]
    set_status(service, reference, "superseded")
    reread = call(ndt, operation="evidence", reference=reference)
    assert reread["data"]["current_status"]["status"] == "superseded"
    if restore_current:
        # The first occurrence now matches, but a later occurrence is stale.
        set_status(service, reference, **original["data"]["results"][0]["current_status"])
    with pytest.raises(EvidenceContextInvalid) as error:
        asyncio.run(ndt.revalidate_evidence())
    assert {original["action_id"], reread["action_id"]} <= set(error.value.action_ids)


def test_legacy_evidence_without_status_snapshot_requires_one_reset(ndt, service):
    publish(service, current(external_model=True))
    action = call(ndt, operation="search", search={"standard_number": "SYNTHETIC-IE"})

    async def remove_snapshot():
        async with ndt.sf() as session:
            await session.execute(update(NdtActionRow).where(NdtActionRow.action_id == action["action_id"]).values(references={"evidence": [row["reference"] for row in action["data"]["results"]]}))
            await session.commit()

    asyncio.run(remove_snapshot())
    model = CaptureModel(responses=[AIMessage(content="new response")])
    graph = create_agent(model=model, tools=[], middleware=[NdtScopeMiddleware(ndt)], state_schema=NdtState, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": ndt.thread_id}}

    async def exercise():
        reset = await graph.ainvoke({"messages": [HumanMessage(content="continue legacy history")]}, config)
        assert model.captured == []
        assert action["action_id"] in reset["ndt_invalidated_actions"]
        continued = await graph.ainvoke({"messages": [HumanMessage(content="new question")]}, config)
        assert continued["messages"][-1].content == "new response"

    asyncio.run(exercise())


def test_same_window_observations_preserve_continuation_permission(ndt, gateway, monkeypatch):
    from test_ndt_library import activate, build, request

    from app.ndt.kb.library import LibraryService
    from app.ndt.kb.library_schemas import LibraryReference, Permissions, PolicyPatch
    from app.ndt.tools import _evidence_key

    monkeypatch.setattr("app.ndt.kb.library.get_paths", lambda: gateway.paths)
    library = LibraryService(ndt.owner, "private")
    generation = build(library, request(library, "# 检测\n" + "合成资料。" * 35,
        permissions={"authorization_source": "test", "external_model": True, "snippet_chars": 30}))
    activate(library, generation)
    tools = {tool.name: tool for tool in ndt.knowledge_tools()}
    candidates = asyncio.run(tools["search_private_knowledge"].ainvoke({"search": {"query": "检测"}}))
    root_ref = candidates["data"]["results"][0]["reference"]
    read = tools["read_private_evidence"].ainvoke
    first = asyncio.run(read({"reference": root_ref}))
    continuation = first["data"]["pagination"]["next_reference"]
    ordinary = {key: value for key, value in continuation.items() if key != "continuation"}
    # A regular selected excerpt can have the same offsets as an issued continuation.
    library.grant(LibraryReference.model_validate(ordinary))
    fields = ("scope", "owner", "generation", "document_id", "anchor", "context_start", "context_end")
    prior_key = ":".join(str(ordinary[key]) for key in fields)
    assert _evidence_key(ordinary) == prior_key
    assert _evidence_key(continuation) != prior_key
    paged = asyncio.run(read({"reference": continuation}))
    selected = asyncio.run(read({"reference": ordinary}))
    assert paged["state"] == selected["state"] == "succeeded"
    assert paged["data"]["content"] == selected["data"]["content"]
    asyncio.run(ndt.revalidate_evidence())

    library.policy(root_ref["document_id"], PolicyPatch(expected_version=library.store.state()["revision"],
        permissions=Permissions(authorization_source="updated", external_model=True, display=False, snippet_chars=30)), "revoke-display")
    assert library.read(LibraryReference.model_validate(ordinary), purpose="external_model")["content"] == selected["data"]["content"]
    with pytest.raises(EvidenceContextInvalid) as error:
        asyncio.run(ndt.revalidate_evidence())
    assert paged["action_id"] in error.value.action_ids


def test_public_model_context_requires_the_current_excerpt_snapshot(ndt, service):
    public = StandardsService(owner=service.owner, scope="public", public_write=True)
    publish(public, current(external_model=True, snippet_chars=8))
    action = call(ndt, operation="search", search={"standard_number": "SYNTHETIC-IE", "scope": "public"})
    results = action["data"]["results"]
    assert results and all(0 < len(hit["preview"]) <= 8 for hit in results)

    async def exercise():
        await ndt.revalidate_evidence()
        async with ndt.sf() as session:
            row = (await session.execute(
                select(NdtActionRow).where(NdtActionRow.action_id == action["action_id"]),
            )).scalar_one()
            old_snapshots = {
                key: {name: value for name, value in snapshot.items() if name != "excerpt_sha256"}
                for key, snapshot in row.references["evidence_statuses"].items()
            }
            row.references = {**row.references, "evidence_statuses": old_snapshots}
            await session.commit()
        with pytest.raises(EvidenceContextInvalid):
            await ndt.revalidate_evidence()

    asyncio.run(exercise())


@pytest.mark.parametrize("status", ["withdrawn", "unknown", "current"])
def test_status_change_between_precheck_and_model_call_is_blocked_for_parent_and_worker(ndt, service, status):
    publish(service, current(external_model=True))
    action = call(ndt, operation="search", search={"standard_number": "SYNTHETIC-IE"})
    middleware = NdtScopeMiddleware(ndt)
    assert asyncio.run(middleware.abefore_model({}, None)) is None
    set_status(service, action["data"]["results"][0]["reference"], status)
    handler = AsyncMock()
    reset = asyncio.run(middleware.awrap_model_call(SimpleNamespace(), handler))
    handler.assert_not_awaited()
    assert action["action_id"] in reset.command.update["ndt_invalidated_actions"]
    with pytest.raises(EvidenceContextInvalid):
        asyncio.run(NdtScopeMiddleware(ndt, recover_context=False).abefore_model({}, None))
