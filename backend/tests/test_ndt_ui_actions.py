import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Request
from langchain_core.messages import AIMessage
from test_lead_agent_model_resolution import _make_app_config, _make_model
from test_ndt_review_20260917 import CaptureModel
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.ndt import agent
from deerflow.config.agents_config import AgentConfig
from deerflow.config.memory_config import MemoryConfig


def test_delete_resources_is_owner_scoped_and_preserves_versions(gateway):
    c=gateway.client
    root='/api/ndt/projects/ndt-project'
    d=c.post(root+'/deliverables',json={'kind':'report','title':'草稿','content':'# 初稿'},headers={'Idempotency-Key':'draft'}).json()
    path='/api/ndt/deliverables/'+d['deliverable_id']
    gateway.current_owner['id']='other'
    assert c.delete(path,params={'expected_version':1}).status_code==404
    assert c.delete(root,params={'expected_version':1}).status_code==404
    gateway.current_owner['id']='owner-a'
    assert c.delete(path,params={'expected_version':99}).status_code==409
    assert c.delete(path,params={'expected_version':d['version']}).status_code==204
    assert c.delete(path,params={'expected_version':d['version']}).status_code==204
    assert c.get(path).status_code==404
    assert c.get(root+'/deliverables').json()==[]
    assert c.get(path+'/versions').status_code==404
    assert c.patch(path,json={'expected_version':d['version'],'content':'restore'},headers={'Idempotency-Key':'restore'}).status_code==404
    assert c.patch(root,json={'expected_version':1,'name':'新项目名称'},headers={'Idempotency-Key':'rename'}).status_code==200
    assert c.get(root).json()['name']=='新项目名称'
    assert c.delete(root,params={'expected_version':1}).status_code==409
    assert c.delete(root,params={'expected_version':2}).status_code==204
    assert c.get(root).status_code==404
    assert c.get('/api/ndt/projects').json()==[]


def test_personal_memory_switch_never_changes_global_or_other_user(gateway,monkeypatch):
    from app.gateway.routers import memory, memory_engineering
    monkeypatch.setattr('deerflow.config.paths.get_paths',lambda:gateway.paths)
    monkeypatch.setattr(memory,'get_effective_user_id',lambda:gateway.current_owner['id'])
    base=MemoryConfig(enabled=True)
    monkeypatch.setattr(memory,'get_memory_config',lambda:base)
    monkeypatch.setattr(memory_engineering,'get_app_config',lambda:SimpleNamespace(memory=base))
    monkeypatch.setattr(memory_engineering,'get_session_factory',lambda:gateway.session_factory)
    monkeypatch.setattr(memory_engineering,'require_current_user',lambda:SimpleNamespace(id=gateway.current_owner['id']))
    gateway.client.app.include_router(memory.router)
    c=gateway.client
    assert c.patch('/api/memory/config',json={'enabled':False,'injection_enabled':False}).status_code==200
    assert c.get('/api/memory/config').json()['enabled'] is False
    gateway.current_owner['id']='other'
    assert c.get('/api/memory/config').json()['enabled'] is True
    assert base.enabled is True
    assert c.patch('/api/memory/config',json={'max_facts':100}).status_code==422
    gateway.current_owner['id']='owner-a'
    assert c.patch('/api/memory/config',json={'enabled':True}).json()['enabled'] is True


def test_public_library_read_and_auto_scope_are_admin_only():
    from app.gateway.routers.knowledge import _authorize_public_read, _effective_read_scope
    request=Request({'type':'http','state':{'user':SimpleNamespace(system_role='user')}})
    with pytest.raises(HTTPException) as error:
        asyncio.run(_authorize_public_read('public',request))
    assert error.value.status_code==403
    assert asyncio.run(_effective_read_scope('auto',request))=='private'
    request.state.user=SimpleNamespace(system_role='admin')
    asyncio.run(_authorize_public_read('public',request))
    assert asyncio.run(_effective_read_scope('auto',request))=='auto'


@pytest.mark.parametrize('mode',['general','qa','plan','analysis','report'])
@pytest.mark.parametrize('enabled', [True, False])
def test_all_conversation_modes_allow_explicit_standalone(ndt,monkeypatch,mode,enabled):
    import deerflow.agents.runtime as runtime
    monkeypatch.setattr(agent,'get_session_factory',lambda:ndt.sf)
    monkeypatch.setattr(agent,'load_agent_config',lambda *a,**k:AgentConfig(name='ndt'))
    monkeypatch.setattr(agent,'create_chat_model',lambda **k:CaptureModel(responses=[AIMessage(content='answer')]))
    monkeypatch.setattr(runtime,'create_chat_model',lambda **k:CaptureModel(responses=[AIMessage(content='summary')]))
    monkeypatch.setattr(agent,'build_ndt_orchestrator',lambda **k:k)
    cfg=_make_app_config([_make_model('test',supports_thinking=False)])
    cfg.subagents.enabled = enabled
    result=agent.make_ndt_agent({'context':{'project_id':'','thread_id':'solo','ndt_mode':mode}},app_config=cfg)
    assert '按本轮用户请求和会话中可核验的材料选择处理路径' in result['system_prompt']
    assert '当前为独立对话，没有项目绑定、固定项目专家或项目记忆' in result['system_prompt']
    assert 0 < len(result['middleware']) <= 10
    assert result['mode'] == mode and result['operations'] is None and not result['project_intake']
    assert result['delegation_enabled'] is enabled
    expected = {'ask_clarification', 'read_knowledge_handoff'}
    if enabled:
        expected.update({'delegate_temporary', 'create_plan', 'inspect_plan', 'resume_plan'})
    assert {t.name for t in result['tools']} == expected
