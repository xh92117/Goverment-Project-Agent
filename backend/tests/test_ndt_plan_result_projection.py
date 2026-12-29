"""Real PlanStore pages remain available only in the current model tool batch."""

import copy
import json
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from test_ndt_execution_plan import create_review_plan
from test_ndt_stage4 import gateway as gateway  # noqa: F401
from test_ndt_stage7 import ndt as ndt  # noqa: F401

from app.ndt.delegation import project_handoff_messages
from app.ndt.kb.handoff import project_lead_context_messages
from app.ndt.planning import PlanStore, execute_persisted_plan
from app.ndt.tools import PlanInput, PlanNode


def message(payload, call_id):
    return ToolMessage(content=json.dumps({"state": "succeeded", "data": payload}, ensure_ascii=False),
                       name="ndt_action", tool_call_id=call_id)


@pytest.mark.asyncio
async def test_real_plan_previews_and_history_compact_but_current_page_remains(ndt):
    store = PlanStore(ndt.sf, owner=ndt.owner, thread_id=ndt.thread_id, project_id=ndt.project_id)
    body = "FIRST_BLOCK\n" + "exact original body\n" * 700 + "LAST_BLOCK"
    created = await create_review_plan(store, body)
    before = await store.read(created["plan_id"])
    raw = message(created, "plan")
    projected = json.loads(project_handoff_messages([HumanMessage(content="Write the result"), raw])[1].content)
    data = projected["data"]["nodes"][0]["data"]
    assert data["delivery_ref"] == created["nodes"][0]["data"]["delivery_ref"]
    assert data["answer_truncated"] and "FIRST_BLOCK" not in data["answer"]
    assert len(data["answer"]) <= 1000
    page1 = await store.inspect(created["plan_id"], node_id="draft", max_chars=1000)
    page2 = await store.inspect(created["plan_id"], node_id="draft", offset=1000, max_chars=1000,
        expected_hash=page1["selected_node"]["delivery_page"]["answer_sha256"], expected_revision=page1["revision"])
    first, second = message(page1, "page1"), message(page2, "page2")
    messages = [HumanMessage(content="Review the result"), AIMessage(content="", tool_calls=[
        {"name": "ndt_action", "id": "page1", "args": {}}]), first,
        AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": "page2", "args": {}}]), second,
        HumanMessage(content="Server review instruction", name="plan_review")]
    originals = copy.deepcopy(messages)
    result = project_handoff_messages(messages)
    assert result == project_lead_context_messages(messages)
    old = json.loads(result[2].content)["data"]["selected_node"]
    current = json.loads(result[4].content)["data"]["selected_node"]
    assert "FIRST_BLOCK" not in old["result"]["data"]["answer"]
    assert old["delivery_page"] == page1["selected_node"]["delivery_page"]
    assert current["result"]["data"]["answer"] == body[1000:2000]
    assert messages == originals
    # A later user turn must not silently re-expose a historical page.
    closed = project_handoff_messages([*messages, HumanMessage(content="A new request")])
    assert json.loads(closed[4].content)["data"]["selected_node"]["result"]["data"]["body_access"] == "inspect_plan"
    after = await store.read(created["plan_id"])
    assert after.deliveries == before.deliveries
    assert json.loads(raw.content)["data"] == created
    page = page2
    while page["selected_node"]["delivery_page"]["next_offset"] is not None:
        page = await store.inspect(created["plan_id"], node_id="draft",
            offset=page["selected_node"]["delivery_page"]["next_offset"], max_chars=4000,
            expected_hash=page["selected_node"]["delivery_page"]["answer_sha256"], expected_revision=page["revision"])
    completed = await execute_persisted_plan(PlanInput.model_validate({"operation": "plan", "resume_plan_id": created["plan_id"],
        "expected_revision": page["revision"], "reviewed_nodes": [{"node_id": "draft",
            "answer_sha256": page["selected_node"]["delivery_page"]["answer_sha256"], "note": "Reviewed every original page against the assigned task"}]}),
        store=store, execute_action=AsyncMock(side_effect=AssertionError("Must not rerun accepted work")), node_factory=PlanNode.model_validate)
    accepted_view = project_handoff_messages([HumanMessage(content="Finish"), message(completed, "accept")])[-1]
    accepted = json.loads(accepted_view.content)["data"]["nodes"][0]
    assert accepted["state"] == "completed" and "FIRST_BLOCK" not in accepted["data"]["answer"]
    assert (await store.read(created["plan_id"])).deliveries == before.deliveries
