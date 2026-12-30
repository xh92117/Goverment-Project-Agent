"""Real SQLite receipts and immutable bytes, without provider/model calls."""

import copy
import hashlib
import json
from types import SimpleNamespace

from app.ndt.worker_context import WorkerExecutionContext
from app.ndt import worker_runner
import pytest
import pytest_asyncio
from langchain_core.messages import ToolMessage
from test_ndt_phase_approvals import setup

from app.ndt.result_refs import ResultReferences
from deerflow.runtime.user_context import reset_current_user, set_current_user


@pytest_asyncio.fixture
async def results(tmp_path):
    engine, store, control = await setup(tmp_path)
    child = await control.child(key="original-work", assignment="Produce an authorized text result", tools=["stage_progress"])
    bindings = {child.phase_id: {"version": 1, "contract_revision": 1, "attempt_id": "server-attempt-1", "goal_ids": ["outcome-1"]}}
    refs = ResultReferences(control, lambda phase: bindings[phase], storage_root=tmp_path / "private-results")
    try:
        yield refs, control, store, child, bindings
    finally:
        await engine.dispose()


async def complete_submission(refs, store, child, body, call_id="submission-call"):
    candidate = await refs.save_submission(child.phase_id, body, tool_call_id=call_id)
    response = ToolMessage(content=json.dumps({"status": "recorded", "summary": "Short handoff", "result_submission": candidate}),
                           name="stage_progress", tool_call_id="provider-call")
    await store.record_call(call_id, phase_id=child.phase_id, tool_name="stage_progress",
                            arguments_hash=hashlib.sha256(body.encode()).hexdigest(), state="completed", response=response.model_dump(mode="json"))
    return await refs.issue(child.phase_id, completed_stage_call_id=call_id)


async def read_all(refs, reference):
    parts, offset = [], 0
    while True:
        page = await refs.read(reference.ref_id, reference.content_hash, offset, 4000)
        parts.append(page["content"])
        if page["next_offset"] is None:
            assert page["complete_text_read"]
            return "".join(parts)
        offset = page["next_offset"]


@pytest.mark.asyncio
async def test_long_exact_body_survives_reopen_and_is_not_a_summary(results, tmp_path):
    refs, control, store, child, bindings = results
    body = "  Intro\r\n" + "逐字保留。\n" * 4000 + "\n End  "
    reference = await complete_submission(refs, store, child, body)
    assert reference.content_hash == hashlib.sha256(body.encode()).hexdigest()
    assert reference.total_chars == len(body)
    assert (await refs.issue(child.phase_id, completed_stage_call_id="submission-call")) == reference
    with pytest.raises(PermissionError, match="complete original"):
        await refs.accept(reference.ref_id, reference.content_hash, decision="accepted", note="Only a summary was seen")
    with pytest.raises(ValueError, match="consecutively"):
        await refs.read(reference.ref_id, reference.content_hash, 5000)
    assert await read_all(refs, reference) == body
    await refs.accept(reference.ref_id, reference.content_hash, decision="accepted", note="Reviewed the complete original against its assigned outcome")
    snapshot = await store.snapshot()
    engine2, _, reopened = await setup(tmp_path, saved=snapshot["runtime"])
    try:
        other = ResultReferences(reopened, lambda phase: bindings[phase], storage_root=tmp_path / "private-results")
        assert await other.resolve_accepted(reference.ref_id, reference.content_hash) == body
        assert other.reader_tool().name == "read_result"
        assert set(other.reader_tool().args_schema.model_fields) == {"ref_id", "expected_hash", "offset", "limit"}
    finally:
        await engine2.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "started", "failed", "wrong_phase", "wrong_tool", "not_tool", "error", "body_ref"])
async def test_issue_requires_the_real_matching_completed_receipt(results, damage):
    refs, control, store, child, _ = results
    candidate = await refs.save_submission(child.phase_id, "Complete submitted body", tool_call_id="candidate")
    response = ToolMessage(content=json.dumps({"status": "recorded", "result_submission": candidate}),
                           name="stage_progress", tool_call_id="source").model_dump(mode="json")
    if damage == "not_tool":
        response["type"] = "ai"
    if damage == "error":
        response["status"] = "error"
    if damage == "body_ref":
        response["content"] = json.dumps({"status": "recorded", "result_submission": {**candidate, "sha256": "0" * 64}})
    if damage != "missing":
        await store.record_call("candidate", phase_id="another-worker" if damage == "wrong_phase" else child.phase_id,
            tool_name="write_file" if damage == "wrong_tool" else "stage_progress", arguments_hash="a" * 64,
            state=damage if damage in {"started", "failed"} else "completed", response=response)
    with pytest.raises(PermissionError):
        await refs.issue(child.phase_id, completed_stage_call_id="candidate")
    assert control.state["result_refs"]["issued"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["owner", "thread_id", "project_id", "run_id", "contract_revision", "attempt_id", "version"])
async def test_issued_body_cannot_cross_scope_or_contract_attempt(results, field):
    refs, control, store, child, bindings = results
    reference = await complete_submission(refs, store, child, "Immutable original")
    if field in {"owner", "thread_id", "project_id", "run_id"}:
        setattr(store, field, getattr(store, field) + "-different")
    elif field in {"contract_revision", "version"}:
        bindings[child.phase_id][field] += 1
    else:
        bindings[child.phase_id][field] = "new-server-attempt"
    with pytest.raises((PermissionError, KeyError)):
        await refs.read(reference.ref_id, reference.content_hash)


@pytest.mark.asyncio
async def test_copied_reference_other_user_or_changed_bytes_cannot_read(results):
    refs, control, store, child, _ = results
    reference = await complete_submission(refs, store, child, "Private original")
    token = set_current_user(SimpleNamespace(id="different-owner", system_role="admin"))
    try:
        with pytest.raises(PermissionError):
            await refs.read(reference.ref_id, reference.content_hash)
    finally:
        reset_current_user(token)
    with pytest.raises(PermissionError):
        await refs.read(reference.ref_id, "0" * 64)
    with pytest.raises(PermissionError):
        await refs.read("0" * 32, reference.content_hash)
    row = control.state["result_refs"]["issued"][reference.ref_id]
    storage, _ = refs._storage(row["binding"])
    storage._path(row["body"]["output_id"], ".txt").write_text("Changed original", encoding="utf-8")
    with pytest.raises(ValueError, match="original has changed"):
        await refs.read(reference.ref_id, reference.content_hash)


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["save", "issue", "read", "accept"])
async def test_failed_persistence_does_not_publish_grant_or_acceptance(results, monkeypatch, point):
    refs, control, store, child, _ = results
    reference = None
    if point != "save":
        reference = await complete_submission(refs, store, child, "Full body")
        if point == "issue":
            control.state["result_refs"]["issued"].clear()
        if point == "accept":
            await read_all(refs, reference)
    before = copy.deepcopy(control.state.get("result_refs"))
    async def unavailable():
        raise OSError("Synthetic persistence unavailable")
    monkeypatch.setattr(control, "persist", unavailable)
    with pytest.raises(OSError):
        if point == "save":
            await refs.save_submission(child.phase_id, "Full body", tool_call_id="candidate")
        elif point == "issue":
            await refs.issue(child.phase_id, completed_stage_call_id="submission-call")
        elif point == "read":
            await refs.read(reference.ref_id, reference.content_hash)
        else:
            await refs.accept(reference.ref_id, reference.content_hash, decision="accepted", note="Reviewed")
    after = control.state["result_refs"]
    assert after["issued"] == (before or {}).get("issued", {})
    assert after["accepted"] == (before or {}).get("accepted", {})
    assert not after["submissions"] if point == "save" else after["submissions"] == before["submissions"]
    assert all(value == 0 for value in after["reads"].values()) if point == "read" else True


@pytest.mark.asyncio
async def test_new_attempt_cannot_inherit_prior_read_or_acceptance(results):
    refs, control, store, child, bindings = results
    first = await complete_submission(refs, store, child, "Same text", call_id="first")
    await read_all(refs, first)
    await refs.accept(first.ref_id, first.content_hash, decision="accepted", note="Reviewed original attempt")
    bindings[child.phase_id]["attempt_id"] = "server-attempt-2"
    second = await complete_submission(refs, store, child, "Same text", call_id="second")
    assert first.ref_id != second.ref_id and first.content_hash == second.content_hash
    with pytest.raises(PermissionError):
        await refs.resolve_accepted(first.ref_id, first.content_hash)
    with pytest.raises(PermissionError, match="complete original"):
        await refs.accept(second.ref_id, second.content_hash, decision="accepted", note="Cannot reuse old coverage")


@pytest.mark.asyncio
async def test_revocation_and_stop_are_checked_before_new_reads(results):
    refs, control, store, child, _ = results
    reference = await complete_submission(refs, store, child, "Previously accepted text")
    await read_all(refs, reference)
    await refs.accept(reference.ref_id, reference.content_hash, decision="accepted", note="Reviewed complete text")
    control.state["stopped"] = True
    with pytest.raises(PermissionError, match="stopped"):
        await refs.read(reference.ref_id, reference.content_hash)
    assert await refs.resolve_accepted(reference.ref_id, reference.content_hash) == "Previously accepted text"
    async def revoked(_policy):
        return None
    control.principal_check = revoked
    with pytest.raises(PermissionError):
        await refs.resolve_accepted(reference.ref_id, reference.content_hash)


@pytest.mark.asyncio
async def test_receipt_losing_completion_invalidates_existing_reference(results):
    refs, control, store, child, _ = results
    reference = await complete_submission(refs, store, child, "Original body")
    receipt = await store.receipt("submission-call")
    await store.record_call("submission-call", phase_id=child.phase_id, tool_name="stage_progress",
        arguments_hash=receipt["arguments_hash"], state="unknown", response=receipt["response"])
    with pytest.raises(PermissionError, match="completed worker receipt"):
        await refs.read(reference.ref_id, reference.content_hash)


@pytest.mark.asyncio
async def test_review_body_requires_complete_read_and_does_not_accept(results):
    refs, control, store, child, _ = results
    body = "Exact original\r\n" * 600
    reference = await complete_submission(refs, store, child, body)
    with pytest.raises(PermissionError, match="complete original"):
        await refs.review_body(reference.ref_id, reference.content_hash)
    await refs.read(reference.ref_id, reference.content_hash)
    with pytest.raises(PermissionError, match="complete original"):
        await refs.review_body(reference.ref_id, reference.content_hash)
    await read_all(refs, reference)
    assert await refs.review_body(reference.ref_id, reference.content_hash) == body
    assert not control.state["result_refs"]["accepted"]
    assert not (await store.snapshot())["runtime"]["result_refs"]["accepted"]
    with pytest.raises(PermissionError, match="not been accepted"):
        await refs.resolve_accepted(reference.ref_id, reference.content_hash)
    with pytest.raises(PermissionError):
        await refs.review_body(reference.ref_id, "0" * 64)
    control.state["stopped"] = True
    with pytest.raises(PermissionError, match="stopped"):
        await refs.review_body(reference.ref_id, reference.content_hash)


@pytest.mark.asyncio
@pytest.mark.parametrize("actual_receipt", [True, False])
async def test_server_publication_handoff_supplies_body_only_for_matching_success(results, actual_receipt):
    from langchain_core.messages import AIMessage

    from app.ndt.approvals import ApprovalMiddleware
    from app.ndt.report_sources import ReportAnalysisSource

    refs, control, store, child, _ = results
    control.result_refs = refs
    source = ReportAnalysisSource(analysis_id="a" * 32, result_id="b" * 32, output_sha256="c" * 64)
    child.operations = SimpleNamespace(assigned_report_source=source)
    child.info.update(require_stage_report=True, expert_role="ndt-data-analyst", review_scope={"node_id": "publish"},
        acceptance={"required_operations": ["result_publish"], "report_source": source.model_dump(mode="json")},
        trace=[{"operation": "result_publish", "state": "succeeded", "output_refs": {
            **source.model_dump(), "published_result_id": "d" * 32, **({"output_sha256": "e" * 64} if not actual_receipt else {})}}])
    middleware = ApprovalMiddleware(control, child=child)
    request = SimpleNamespace(tools=[SimpleNamespace(name="ndt_action"), middleware.tools[0]],
        messages=[AIMessage(content="", tool_calls=[{"name": "ndt_action", "id": f"report-publish-{child.phase_id}", "args": {}}])])
    call = middleware._pinned_publication_step(request).tool_calls[0]
    if actual_receipt:
        assert "d" * 32 in call["args"]["result_body"]
        response = json.loads(await middleware.tools[0].ainvoke(call["args"]))
        assert response["status"] == "recorded" and response["result_body"] == call["args"]["result_body"]
        assert response["outcome"] == "complete"
    else:
        assert call["args"]["outcome"] == "blocked" and "result_body" not in call["args"]


@pytest.mark.asyncio
async def test_restart_between_body_commit_and_stage_receipt_does_not_issue(results, tmp_path):
    refs, control, store, child, bindings = results
    candidate = await refs.save_submission(child.phase_id, "Already stored exact body", tool_call_id="pre-crash")
    snapshot = await store.snapshot()
    engine2, store2, recovered = await setup(tmp_path, saved=snapshot["runtime"])
    try:
        other = ResultReferences(recovered, lambda phase: bindings[phase], storage_root=tmp_path / "private-results")
        with pytest.raises(PermissionError, match="completed worker receipt"):
            await other.issue(child.phase_id, completed_stage_call_id="pre-crash")
        assert not recovered.state["result_refs"]["issued"]
        response = ToolMessage(content=json.dumps({"status": "recorded", "summary": "Handoff", "result_submission": candidate}),
                               name="stage_progress", tool_call_id="provider-call")
        await store2.record_call("pre-crash", phase_id=child.phase_id, tool_name="stage_progress", arguments_hash="a" * 64,
                                 state="completed", response=response.model_dump(mode="json"))
        reference = await other.issue(child.phase_id, completed_stage_call_id="pre-crash")
        assert await read_all(other, reference) == "Already stored exact body"
    finally:
        await engine2.dispose()


@pytest.mark.asyncio
async def test_legacy_stage_rejects_new_body_without_claiming_it_was_saved(tmp_path):
    from app.ndt.approvals import ApprovalMiddleware

    engine, store, control = await setup(tmp_path)
    try:
        child = await control.child(key="legacy", assignment="Explain an assigned topic", tools=[])
        child.info["require_stage_report"] = True
        stage = ApprovalMiddleware(control, child=child).tools[0]
        response = await stage.ainvoke({"outcome": "complete", "summary": "Summary", "result_body": "Unbound body", "remaining": []})
        assert json.loads(response)["reason"] == "result_contract_unavailable"
        assert not child.info.get("stage_report") and "result_refs" not in control.state
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_model_projection_keeps_original_and_clears_reviewed_pages(results):
    from app.ndt.delegation import project_handoff_messages
    from app.ndt.kb.handoff import project_lead_context_messages

    refs, control, store, child, _ = results
    body = "Original full text\n" * 700
    reference = await complete_submission(refs, store, child, body)
    assert await refs.load_submission(child.phase_id, completed_stage_call_id="submission-call") == body
    assert not control.state["result_refs"]["reads"]
    original = ToolMessage(content=json.dumps({"data": {"answer": body, "result_ref": reference.model_dump(),
        "expert_handoff": {"summary": body, "summary_access": "unreviewed"}}}), name="ndt_action", tool_call_id="worker")
    projected = project_handoff_messages([original], result_refs=refs)
    assert projected[0].content == project_lead_context_messages([original], result_refs=refs)[0].content
    packet = json.loads(projected[0].content)["data"]
    assert packet["answer"] == packet["expert_handoff"]["summary"] == "Short handoff"
    assert body in json.loads(original.content)["data"]["answer"]
    page = await refs.read(reference.ref_id, reference.content_hash)
    page_message = ToolMessage(content=json.dumps(page), name="read_result", tool_call_id="page")
    assert project_handoff_messages([page_message], result_refs=refs)[0].content == page_message.content
    await read_all(refs, reference)
    await refs.accept(reference.ref_id, reference.content_hash, decision="accepted", note="Reviewed every page")
    compact = json.loads(project_handoff_messages([page_message], result_refs=refs)[0].content)
    assert "content" not in compact and compact["review"]["decision"] == "accepted"
    assert json.loads(page_message.content)["content"] == page["content"]
    assert await refs.resolve_accepted(reference.ref_id, reference.content_hash) == body
    reread = ToolMessage(content=json.dumps(await refs.read(reference.ref_id, reference.content_hash)),
                         name="read_result", tool_call_id="reread")
    assert project_handoff_messages([reread], result_refs=refs)[0].content == reread.content
    historical = json.loads(project_handoff_messages([original])[0].content)["data"]
    assert body not in json.dumps(historical) and historical["result_review"]["decision"] == "unavailable"
    assert "document_body" not in historical and "result_body" not in historical
    assert json.loads(project_handoff_messages([page_message])[0].content) == {"status": "unavailable", "content": ""}
    legacy = original.model_copy(update={"content": json.dumps({"data": {"answer": body}})})
    assert project_handoff_messages([legacy])[0].content == legacy.content


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["direct", "plan", "document", "missing_body"])
async def test_real_worker_stage_preserves_full_text_and_issues_only_receipted_result(tmp_path, monkeypatch, mode):
    import importlib
    import sys

    from langchain_core.messages import AIMessage
    from test_lead_agent_model_resolution import _make_model
    from test_ndt_review_20260917 import CaptureModel

    from app.ndt import agent, experts
    from deerflow.config.runtime_paths import project_root

    engine, store, control = await setup(tmp_path)
    plan = mode == "plan"
    body = "  Exact full text\r\n" + "正文与格式必须完整保留。\n" * (500 if mode == "document" else 1600) + " End  "
    control.result_refs = ResultReferences(control, lambda phase: {
        "version": 1, "contract_revision": 1, "attempt_id": "attempt-" + phase, "goal_ids": ["g1"]},
        storage_root=tmp_path / "private-results")
    try:
        responses = [AIMessage(content="", tool_calls=[{"id": "worker-stage", "name": "stage_progress",
            "args": {"outcome": "complete", "summary": "Short handoff",
                     "document_body" if mode == "document" else "result_body": body, "remaining": []}}])]
        if mode == "missing_body":
            responses.insert(0, AIMessage(content="", tool_calls=[{"id": "summary-only", "name": "stage_progress",
                "args": {"outcome": "complete", "summary": "Only a claimed completion", "remaining": []}}]))
        model = CaptureModel(responses=responses)
        monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
        executor = importlib.import_module("deerflow.subagents.executor")
        for name in ("SubagentExecutor", "SubagentStatus", "cleanup_background_task", "get_background_task_result", "request_cancel_background_task"):
            monkeypatch.setattr(worker_runner, name, getattr(executor, name))
        monkeypatch.setattr(executor, "create_chat_model", lambda **_: model)
        control.app_config.models = [_make_model("test", supports_thinking=False)]
        delegate = experts.make_delegate(None, prompts=experts.load_expert_prompts(project_root() / "configs/ndt.experts.yaml"),
            app_config=control.app_config, model_name="test", middleware=agent.NdtScopeMiddleware,
            owner=store.owner, thread_id=store.thread_id, approval_runtime=control)
        task = "请起草内部通知，仅给正文。" if mode == "document" else "Explain the supplied reasoning and return the full result."
        runtime = WorkerExecutionContext(node_contract={"required_tools": [], "required_operations": [],
            "review_scope": {"task": task, "node_id": "reasoning", "user_goal_ids": ["g1"]}} if plan else None).bind()
        result = await delegate("temporary", task, runtime=runtime, role="reasoning specialist")
        assert result["execution_status"] == "completed", result
        assert result["answer"] == body
        assert await store.list() == []
        assert "read_result" not in model.bound_names and "read_tool_output" not in model.bound_names
        if mode == "missing_body":
            rejected = [message for messages in model.captured for message in messages
                        if isinstance(message, ToolMessage) and message.tool_call_id == "summary-only"]
            assert rejected and json.loads(rejected[-1].content)["reason"] == "missing_result_body"
            assert len(control.state["result_refs"]["submissions"]) == 1
        report = next(iter(control.state["children"].values()))["stage_report"]
        assert report["summary"] == "Short handoff"
        if plan:
            assert report["result_body"] == body
            assert "result_ref" not in result and "result_refs" not in control.state
        else:
            reference = result["result_ref"]
            assert reference["content_hash"] == hashlib.sha256(body.encode()).hexdigest()
            assert not control.state["result_refs"]["reads"]
            receipt = await store.receipt(report["result_submission_call_id"])
            assert receipt["state"] == "completed" and receipt["tool_name"] == "stage_progress"
            assert json.loads(receipt["response"]["content"])["result_submission"] == report["result_submission"]
            assert (await control.result_refs.read(reference["ref_id"], reference["content_hash"]))["content"] == body[:4000]
    finally:
        await engine.dispose()
