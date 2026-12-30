import asyncio
from datetime import date

import pytest
from fastapi import HTTPException
from langchain_core.messages import AIMessage, HumanMessage
from test_ndt_stage7 import ndt as ndt
from test_ndt_review_20260917 import CaptureModel, real_delegate
from test_ndt_orchestrator_graph import route_request, submit_delivery
from test_lead_agent_model_resolution import _make_app_config, _make_model
from app.gateway.services import validate_ndt_run
from app.ndt import agent
from deerflow.config.agents_config import AgentConfig
from deerflow.config.paths import get_paths
from deerflow.runtime.user_context import get_effective_user_id


@pytest.fixture(autouse=True)
def offline_summary_model(monkeypatch):
    monkeypatch.setattr("deerflow.agents.runtime.create_chat_model", lambda **kwargs: CaptureModel(responses=[]))


def test_standalone_run_and_resume_have_no_project_tools_or_memory(ndt, monkeypatch):
    monkeypatch.setattr(agent, 'get_session_factory', lambda: ndt.sf)
    monkeypatch.setattr(agent, 'load_agent_config', lambda *a, **k: AgentConfig(name='ndt'))
    worker = CaptureModel(responses=[AIMessage(content="常识回答"), AIMessage(content="后续回答")])
    real_delegate(ndt, monkeypatch, worker)
    responses = []
    for index, (question, answer) in enumerate([("问题", "常识回答"), ("继续", "后续回答")]):
        route = route_request(question, "self_contained")
        route.tool_calls[0]["id"] = f"work-{index}"
        responses.extend([route, submit_delivery("general", answer, route.tool_calls[0]["id"])])
    model = CaptureModel(responses=responses)
    monkeypatch.setattr(agent, 'create_chat_model', lambda **kwargs: model)
    monkeypatch.setattr(agent, 'make_project_store', lambda *a: pytest.fail('standalone accessed project storage'))
    cfg = _make_app_config([_make_model('test', supports_thinking=False)])
    cfg.subagents.enabled = True
    graph = agent.make_ndt_agent({'context': {'project_id': '', 'thread_id': 'solo'}}, app_config=cfg)
    history = [HumanMessage(content='旧问题'), AIMessage(content='旧回答'), HumanMessage(content='问题')]
    result = asyncio.run(graph.ainvoke({'messages': history}))
    result = asyncio.run(graph.ainvoke({'messages': result['messages'] + [HumanMessage(content='继续')]}))
    assert result['messages'][-1].content == '后续回答'
    assert len(model.captured) == 4 and len(worker.captured) == 2
    assert model.bound_names == ['submit_delivery']
    assert '旧回答' not in str(worker.captured) and '旧问题' not in str(worker.captured)
    assert result['messages'][-1].additional_kwargs['ndt_delivery']['source_call_ids'] == ['work-1']
    current_date = date.today().isoformat()
    for messages, question in zip(model.captured, ('问题', '问题', '继续', '继续'), strict=True):
        system = next(message.text for message in messages if message.type == 'system')
        assert current_date not in system
        reminders = [m for m in messages if m.additional_kwargs.get("dynamic_context_reminder")]
        assert len(reminders) == 1 and f"<current_date>{current_date}" in reminders[0].text
        assert '<memory>' not in system and '<project_memory>' not in system
        assert [message.text for message in messages if isinstance(message, HumanMessage) and message.name is None][-1] == question


def test_standalone_upload_context_is_thread_scoped(ndt, monkeypatch):
    monkeypatch.setattr(agent, 'get_session_factory', lambda: ndt.sf)
    monkeypatch.setattr(agent, 'load_agent_config', lambda *a, **k: AgentConfig(name='ndt'))
    model = CaptureModel(responses=[AIMessage(content='收到'), AIMessage(content='收到')])
    monkeypatch.setattr(agent, 'create_chat_model', lambda **kwargs: model)
    owner = get_effective_user_id()
    uploads = get_paths().sandbox_uploads_dir('solo-files', user_id=owner)
    uploads.mkdir(parents=True, exist_ok=True)
    (uploads / 'measurements.csv').write_text('point,value\n1,2\n', encoding='utf-8')
    cfg = _make_app_config([_make_model('test', supports_thinking=False)])
    for thread_id in ('solo-files', 'other-files'):
        graph = agent.make_ndt_agent({'context': {'project_id': '', 'thread_id': thread_id}}, app_config=cfg)
        asyncio.run(graph.ainvoke({'messages': [HumanMessage(content='处理文件')]}, config={'configurable': {'thread_id': thread_id}}))
    first = '\n'.join(str(message.content) for message in model.captured[0])
    second = '\n'.join(str(message.content) for message in model.captured[1])
    assert 'measurements.csv' in first
    assert 'Delegate file reading' in first
    assert 'measurements.csv' not in second


def test_standalone_scope_is_explicit_immutable_and_qa_only(monkeypatch):
    monkeypatch.setattr('deerflow.persistence.engine.get_session_factory', lambda: None)
    saved = {'assistant_id': 'ndt', 'metadata': {'project_id': '', 'source': 'ndt-workbench', 'ndt_mode': 'qa'}}
    context = {'context': {'agent_name': 'ndt'}}
    asyncio.run(validate_ndt_run('solo', saved, 'ndt', context, {}))
    assert context['context']['project_id'] == ''
    for existing, values, metadata in [(None, {}, {}), (saved, {'project_id': 'p'}, {}), (saved, {}, {'project_id': 'p'}), (None, {'project_id': '', 'ndt_mode': 'invalid'}, {}), ({'assistant_id': 'legacy'}, {'project_id': ''}, {})]:
        with pytest.raises(HTTPException):
            asyncio.run(validate_ndt_run('solo', existing, 'ndt', {'context': values}, metadata))

from test_ndt_stage4 import gateway as gateway


def test_http_context_preserves_explicit_standalone_scope_and_mode():
    from app.gateway.services import build_run_config, merge_run_context_overrides
    config = build_run_config('solo', None, None, assistant_id='ndt')
    merge_run_context_overrides(config, {'project_id': '', 'ndt_mode': 'report'})
    for key in ('context', 'configurable'):
        assert config[key]['project_id'] == ''
        assert config[key]['ndt_mode'] == 'report'
