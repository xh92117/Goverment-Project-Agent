import asyncio
import json
from unittest.mock import AsyncMock

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain.agents.middleware.types import ModelResponse
from test_ndt_orchestration import config
from test_ndt_auto_delegation import declaration, record_handoffs, request
from test_ndt_web_switch import public_tools

from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.kb.handoff import knowledge_search_stop, record_knowledge_result
from app.ndt.research import ResearchRun
from app.ndt.web_access import WEB_SEARCH_DISABLED_NOTICE, LeadWebAccess, research_question
from deerflow.runtime.execution_trace import ExecutionTrace
from deerflow.runtime.events.store.memory import MemoryRunEventStore
from deerflow.runtime.stream_bridge.memory import MemoryStreamBridge


def test_switch_acknowledgements_keep_original_goal_and_routing():
    messages = [HumanMessage(content='检索 DL/T 5901-2025'), AIMessage(content='请开启联网搜索', additional_kwargs={'web_search_disabled': True}),
                HumanMessage(content='已开启'), HumanMessage(content='继续')]
    assert research_question(messages) == '检索 DL/T 5901-2025'
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content='no source')]))
    asyncio.run(FormalDraftDelegationMiddleware(mode='plan').awrap_model_call(request(messages), handler))
    assert handler.call_args.args[0].messages[-1].name == 'explicit_lookup_route'
    messages.append(HumanMessage(content='现在生成方案'))
    assert research_question(messages) == '现在生成方案'


def test_document_navigation_does_not_delegate_or_bypass_engineering():
    handler = AsyncMock(return_value=ModelResponse(result=[AIMessage(content='未经核实合格')]))
    middleware = FormalDraftDelegationMiddleware(mode='plan')
    messages = [AIMessage(content=':::ndt-document{kind="plan"}\n# 方案\n待补充\n:::'), HumanMessage(content='查看正文在哪？')]
    answer = asyncio.run(middleware.awrap_model_call(request(messages), handler)).result[-1]
    assert '回答末尾' in answer.text and answer.additional_kwargs['ndt_ui_help']
    handler.assert_not_awaited()
    messages[-1] = HumanMessage(content='查看正文在哪？另外判断电杆是否合格')
    answer = asyncio.run(middleware.awrap_model_call(request(messages), handler)).result[-1]
    assert '未经核实合格' not in answer.text
    assert answer.additional_kwargs['delegation_delivery_gated']


def test_web_disabled_notice_does_not_erase_valid_gap_delivery():
    messages = [HumanMessage(content='检索目标标准'), AIMessage(content='', tool_calls=[{
        'name': 'ndt_action', 'id': 'delegate', 'args': {'action': {'operation': 'delegate', 'task': '检索目标标准'}}}]),
        ToolMessage(name='ndt_action', tool_call_id='delegate', content=json.dumps({'state': 'succeeded', 'data': {
            'execution_status': 'completed', 'answer': '本地未命中', 'delegation_receipt': {
                'schema_version': 'ndt-delegation-receipt-v1', 'verification': {'status': 'tool_verified'},
                'actions': [{'operation': 'search_public_standards', 'state': 'succeeded'}]}}}))]
    text = '本地未命中目标标准，不能认定标准不存在。需要查询公开来源时请开启联网搜索。'
    handler = AsyncMock(return_value=ModelResponse(result=[declaration('professional', text, 'delegate')]))
    async def evaluate():
        middleware = FormalDraftDelegationMiddleware(mode='plan')
        await record_handoffs(middleware, messages)
        return await middleware.awrap_model_call(request(messages), handler)

    result = asyncio.run(evaluate())
    assert "条款" in result.result[-1].text and "原文" in result.result[-1].text
    assert result.result[-1].text != WEB_SEARCH_DISABLED_NOTICE


def test_invalid_web_quotes_get_one_correction_and_preserve_gap():
    async def exercise():
        access = LeadWebAccess(public_tools(), ResearchRun(config().subagents.research), owner='u', thread_id='t', project_id='p')
        access.question = '检索目标标准'
        batch = access._ensure_batch()
        source = batch.source('https://example.com/standard', '发布单位： 国家能源局，其他未核实内容')
        tool = next(t for t in access.tools if t.name == 'research_progress')
        bad = {'outcome': 'blocked', 'summary': '暂未完成核验', 'claims': [
            {'goal_id': 'g1', 'evidence_id': source, 'quote': '发布单位： 国家能源局'}]}
        first = json.loads(await tool.ainvoke(bad))
        assert first['retry_allowed'] is True and first['issues'][0]['field'] == 'claims.0.quote'
        saved = batch.export_state()
        assert saved['progress_failures'] == 1
        second = json.loads(await tool.ainvoke(bad))
        assert second['retry_allowed'] is False
        assert batch.report['outcome'] == 'blocked' and batch.report['claims'] == []
        assert batch.report['gaps'] == ['检索目标标准']
        batch.close()
    asyncio.run(exercise())


def test_rejected_evidence_does_not_turn_into_verified_report():
    async def exercise():
        run = ResearchRun(config().subagents.research)
        batch = run.begin(research_id=None, binding=('u','t','p','worker','research'), goals=('目标',), assignment='目标', limits={'web_search': 1})
        tool = batch.progress_tool()
        for _ in range(2):
            answer = await tool.ainvoke({'outcome': 'complete', 'summary': '无证据的完成声明', 'claims': []})
        assert answer['retry_allowed'] is False
        assert batch.report['outcome'] == 'blocked'
        assert not batch.task.review
        batch.close()
    asyncio.run(exercise())


def test_empty_searches_stop_duplicates_without_blocking_new_questions_or_strategy():
    info = {}
    def call(i, query, scope='public', standard='DL/T 5901-2025'):
        return {'id': str(i), 'name': f'search_{scope}_knowledge', 'args': {'search_request': {'query': query, 'standard_number': standard}}}
    for i, query in enumerate(['标准编号', '标准全称']):
        c = call(i, query)
        assert knowledge_search_stop(info, c) is None
        record_knowledge_result(info, c, ToolMessage(content='{"results": []}', tool_call_id=str(i)))
    assert knowledge_search_stop(info, call(3, '另一必答要点')) is None
    assert knowledge_search_stop(info, call(4, '标准编号'))
    different_strategy = call(7, '标准编号')
    different_strategy['args']['search_request']['strategy'] = 'hybrid'
    assert knowledge_search_stop(info, different_strategy) is None
    record_knowledge_result(info, different_strategy, ToolMessage(content='{"results": []}', tool_call_id='7'))
    assert knowledge_search_stop(info, different_strategy)
    assert knowledge_search_stop(info, call(5, '标准编号', scope='private')) is None
    assert knowledge_search_stop(info, call(6, '其他标准', standard='other')) is None
    assert knowledge_search_stop(info, {'name': 'read_public_evidence', 'args': {}}) is None
    assert len(info['knowledge_queries']) == 3


def test_safe_replacement_of_suppressed_id_is_in_final_execution_trace():
    async def exercise():
        trace = ExecutionTrace(MemoryStreamBridge(), MemoryRunEventStore(), 't', 'r')
        guard = {'suppress': True, 'message_ids': {'same-id'}}
        trace.observe_main('updates', {'model': {'messages': [AIMessage(content='未核实网页事实', id='same-id')]}}, guard)
        assert not trace.entries
        safe = AIMessage(content='尚未完成核验，已保留缺口。', id='same-id', additional_kwargs={'research_delivery_gated': True})
        trace.observe_main('updates', {'research': {'messages': [safe]}}, guard)
        assert trace.entries['answer:same-id']['text'] == safe.text
        await trace.finish('success')
    asyncio.run(exercise())
