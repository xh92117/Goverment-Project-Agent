"""Import an actually issued, reviewed result into one durable plan; no model calls."""
import copy
import json

import pytest
import pytest_asyncio
from langchain_core.messages import ToolMessage
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_ndt_execution_plan import accepted_delivery
from test_ndt_result_refs import complete_submission, read_all
from test_ndt_task_contract import controller

from app.ndt.approval_store import ApprovalStore
from app.ndt.approvals import ApprovalRuntime, current_approval_runtime, current_tool_execution_id
from app.ndt.delivery_goals import UserGoal
from app.ndt.expert_handoff import build_expert_handoff
from app.ndt.json_utils import canonical_json_hash
from app.ndt.models import NdtToolExecutionRow
from app.ndt.planning import PlanConflictError, PlanStore, execute_persisted_plan, recover_running_plans
from app.ndt.tools import PlanInput, PlanNode


@pytest_asyncio.fixture
async def adoption(tmp_path):
    engine, store, control, human = await controller(tmp_path)
    await control.bind_task_goals((UserGoal('g1', 'Produce the original result', need='self_contained', output='answer', operation='compose'),
        UserGoal('g2', 'Use the original result', need='self_contained', output='answer', operation='compose', depends_on=('g1',))))
    child = await control.child(key='first-worker', assignment='Produce the original result', tools=['stage_progress'])
    child.info['budget_goal_ids'] = ['g1']
    body = '  Complete original\r\n' + 'Exact immutable evidence.\n' * 250
    ref = await complete_submission(control.result_refs, store, child, body)
    data = {**accepted_delivery(body, delegation_id=child.phase_id), 'expert': 'temporary', 'result_ref': ref.model_dump()}
    data['stage_outcome'] = 'complete'
    message = ToolMessage(content=json.dumps({'state': 'succeeded', 'data': data}), name='ndt_action', tool_call_id='source-call')
    call_id = canonical_json_hash([store.run_id, 'lead', 'source-call'])
    await store.record_call(call_id, phase_id='lead', tool_name='ndt_action', arguments_hash='a'*64,
                            state='completed', response=message.model_dump(mode='json'))
    plans = PlanStore(store.sf, owner=store.owner, thread_id=store.thread_id, project_id=store.project_id)
    action = {'operation': 'plan', 'nodes': [
        {'node_id': 'first', 'worker': 'temporary', 'role': 'writer', 'task': 'Produce the original result', 'user_goal_ids': ['g1'], 'review_answer': True},
        {'node_id': 'next', 'worker': 'temporary', 'role': 'writer', 'task': 'Use the original result', 'user_goal_ids': ['g2'], 'depends_on': ['first']}],
        'adopt_completed': [{'node_id': 'first', 'source_call_id': 'source-call', 'result_ref': ref.model_dump(),
                             'review_note': 'Read the full original and verified it satisfies the assigned outcome.'}]}
    token = current_approval_runtime.set(control)
    call_token = current_tool_execution_id.set('plan-call')
    try:
        yield engine, store, control, child, body, ref, plans, action, call_id
    finally:
        current_tool_execution_id.reset(call_token)
        current_approval_runtime.reset(token)
        await engine.dispose()


async def execute(plans, control, action, worker):
    return await execute_persisted_plan(PlanInput.model_validate(action), store=plans, execute_action=worker,
        node_factory=PlanNode.model_validate, coordination_version=1, contract_ref=control.task_contract_ref)


@pytest.mark.asyncio
async def test_reviewed_original_is_atomically_imported_and_not_executed_again(adoption):
    _, store, control, child, body, ref, plans, action, _ = adoption
    await read_all(control.result_refs, ref)
    calls = []

    async def worker(request):
        calls.append(request)
        saved = (await plans.list(limit=5, offset=0))[0][0]
        assert saved.results[0]['state'] == 'completed'
        assert await plans.completed_text(saved.plan_id, 'first', await plans.accepted_delivery_reference(saved.plan_id, 'first')) == body
        return {'state': 'succeeded', 'data': accepted_delivery('Dependent result')}

    result = await execute(plans, control, action, worker)
    assert len(calls) == 1 and 'Use the original result' in calls[0]['task']
    assert result['resumed_nodes'] == ['next']
    saved = await plans.read(result['plan_id'])
    original = next(row for row in saved.results if row['node_id'] == 'first')
    assert original['source_result']['binding']['phase_id'] == child.phase_id
    assert original['source_result']['binding']['contract']['attempt_id'] == child.info['attempt_id']
    assert original['source_result']['reference'] == ref.model_dump()
    assert await plans.completed_text(saved.plan_id, 'first', await plans.accepted_delivery_reference(saved.plan_id, 'first')) == body
    assert (await store.snapshot())['runtime']['result_refs']['accepted'][ref.ref_id]['decision'] == 'accepted'


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", [None, "node_id", "task_fingerprint", "answer_sha256", "result_ref", "user_goal_ids"])
async def test_direct_expert_handoff_is_verified_before_binding_to_plan(adoption, damage):
    _, store, control, _, _, ref, plans, action, call_id = adoption
    await read_all(control.result_refs, ref)
    response = copy.deepcopy((await store.receipt(call_id))["response"])
    payload = json.loads(response["content"])
    data = payload["data"]
    node = action["nodes"][0]
    node.pop("role")
    data["expert"] = node["worker"] = "ndt-data-analyst"
    data["delegation_receipt"].update(expert=node["worker"], task_fingerprint="b" * 64)
    handoff = build_expert_handoff(data, node).model_dump(mode="json")
    handoff["node_id"] = None
    if damage:
        handoff[damage] = {"node_id": "elsewhere", "user_goal_ids": ["g2"], "result_ref": None}.get(damage, "0" * 64)
    data["expert_handoff"] = handoff
    response["content"] = json.dumps(payload)
    async with store.sf() as session:
        await session.execute(update(NdtToolExecutionRow).where(NdtToolExecutionRow.call_id == call_id).values(response_json=response))
        await session.commit()
    calls = []

    async def worker(request):
        calls.append(request)
        return {"state": "succeeded", "data": accepted_delivery("Checked the original.")}

    if damage:
        with pytest.raises(PlanConflictError):
            await execute(plans, control, action, worker)
        assert not calls and not (await plans.list(limit=5, offset=0))[0]
        return
    result = await execute(plans, control, action, worker)
    assert len(calls) == 1
    saved = await plans.read(result["plan_id"])
    assert saved.results[0]["data"]["expert_handoff"] == {**handoff, "node_id": "first"}
    original = json.loads((await store.receipt(call_id))["response"]["content"])
    assert original["data"]["expert_handoff"]["node_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize('damage', ['unread', 'call', 'wrong_tool', 'wrong_phase', 'wrong_message', 'reference', 'goal', 'attempt', 'unknown', 'partial', 'scope', 'stopped'])
async def test_invalid_adoption_creates_no_plan_or_worker(adoption, damage):
    _, store, control, child, _, ref, plans, action, call_id = adoption
    if damage != 'unread':
        await read_all(control.result_refs, ref)
    receipt = await store.receipt(call_id)
    response = copy.deepcopy(receipt['response'])
    if damage == 'call':
        action['adopt_completed'][0]['source_call_id'] = 'not-this-call'
    elif damage == 'reference':
        action['adopt_completed'][0]['result_ref']['content_hash'] = '0'*64
    elif damage == 'goal':
        action['nodes'][0]['user_goal_ids'] = ['g2']
    elif damage == 'attempt':
        child.info['attempt_id'] = 'new-attempt'
    elif damage == 'scope':
        plans.thread_id = 'another-thread'
    elif damage == 'stopped':
        await store.request_stop()
    elif damage in {'unknown', 'partial'}:
        payload = json.loads(response['content'])
        if damage == 'unknown':
            payload['data']['delegation_receipt']['effect_status'] = 'unknown'
        else:
            payload['data']['stage_outcome'] = 'partial'
        response['content'] = json.dumps(payload)
    elif damage == 'wrong_message':
        response['tool_call_id'] = 'different-provider-call'
    if damage in {'wrong_tool', 'wrong_phase', 'wrong_message', 'unknown', 'partial'}:
        async with store.sf() as session:
            await session.execute(update(NdtToolExecutionRow).where(NdtToolExecutionRow.call_id == call_id).values(
                phase_id='other' if damage == 'wrong_phase' else 'lead',
                tool_name='write_file' if damage == 'wrong_tool' else 'ndt_action', response_json=response))
            await session.commit()
    calls = []

    async def worker(request):
        calls.append(request)
        return {'state': 'succeeded', 'data': accepted_delivery('Should not run')}

    PlanInput.model_validate(action)  # Each negative reaches the intended runtime trust check.
    with pytest.raises((PlanConflictError, PermissionError, ValueError)):
        await execute(plans, control, action, worker)
    assert not calls and (await plans.list(limit=5, offset=0))[0] == []


@pytest.mark.asyncio
async def test_plan_create_commit_failure_keeps_all_workers_unstarted(adoption):
    engine, _, control, _, _, ref, plans, action, _ = adoption
    await read_all(control.result_refs, ref)
    calls = []

    def fail_plan_insert(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith('INSERT INTO NDT_EXECUTION_PLANS'):
            raise OSError('Synthetic plan commit failure')

    async def worker(request):
        calls.append(request)

    event.listen(engine.sync_engine, 'before_cursor_execute', fail_plan_insert)
    try:
        with pytest.raises(OSError, match='Synthetic'):
            await execute(plans, control, action, worker)
    finally:
        event.remove(engine.sync_engine, 'before_cursor_execute', fail_plan_insert)
    assert not calls and (await plans.list(limit=5, offset=0))[0] == []


@pytest.mark.asyncio
async def test_crash_after_initial_commit_retains_imported_original(adoption, monkeypatch):
    engine, store, control, _, body, ref, plans, action, _ = adoption
    await read_all(control.result_refs, ref)
    persist = control.persist

    async def fail_mapping():
        if control.state['plans'].get('plan-call'):
            raise OSError('Synthetic crash before any worker')
        await persist()

    monkeypatch.setattr(control, 'persist', fail_mapping)
    calls = []

    async def worker(request):
        calls.append(request)

    with pytest.raises(OSError, match='Synthetic crash'):
        await execute(plans, control, action, worker)
    engine2 = create_async_engine(engine.url)
    sf2 = async_sessionmaker(engine2, expire_on_commit=False)
    store2 = ApprovalStore(sf2, owner=store.owner, thread_id=store.thread_id, project_id=store.project_id, run_id=store.run_id)
    restored = ApprovalRuntime(store2, config=control.config, app_config=control.app_config,
        saved=(await store2.snapshot())['runtime'], principal_check=control.principal_check)
    await restored.initialize()
    token = current_approval_runtime.set(restored)
    try:
        reopened = PlanStore(sf2, owner=store.owner, thread_id=store.thread_id, project_id=store.project_id)
        await recover_running_plans(sf2)
        saved = (await reopened.list(limit=5, offset=0))[0][0]
        assert not calls and saved.results[0]['state'] == 'completed'
        assert await reopened.completed_text(saved.plan_id, 'first', await reopened.accepted_delivery_reference(saved.plan_id, 'first')) == body

        async def resumed_worker(request):
            calls.append(request)
            return {'state': 'succeeded', 'data': accepted_delivery('Resumed dependent result')}

        result = await execute(reopened, restored, {'operation': 'plan', 'resume_plan_id': saved.plan_id,
                               'expected_revision': saved.revision}, resumed_worker)
        assert len(calls) == 1 and 'Use the original result' in calls[0]['task']
        assert result['resumed_nodes'] == ['next']
    finally:
        current_approval_runtime.reset(token)
        await engine2.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize('damage', ['legacy', 'future', 'duplicate', 'unfinished_dependency', 'resume', 'unknown_node'])
async def test_adoption_requires_new_current_plan_and_closed_dependencies(adoption, damage):
    _, _, control, _, _, ref, plans, action, _ = adoption
    await read_all(control.result_refs, ref)
    if damage == 'duplicate':
        action['adopt_completed'] *= 2
    elif damage == 'unfinished_dependency':
        action['nodes'][1]['depends_on'] = []
        action['nodes'][0]['depends_on'] = ['next']
    elif damage == 'resume':
        action.pop('nodes')
        action.update(resume_plan_id='a'*32, expected_revision=1)
    elif damage == 'unknown_node':
        action['adopt_completed'][0]['node_id'] = 'missing'
    calls = []

    async def worker(request):
        calls.append(request)

    with pytest.raises((PlanConflictError, ValueError)):
        parsed = PlanInput.model_validate(action)
        await execute_persisted_plan(parsed, store=plans, execute_action=worker, node_factory=PlanNode.model_validate,
            coordination_version=None if damage == 'legacy' else 2 if damage == 'future' else 1,
            contract_ref=None if damage == 'legacy' else control.task_contract_ref)
    assert not calls and (await plans.list(limit=5, offset=0))[0] == []
