"""Real UUID identities remain strings at private-library and SQLite boundaries."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.ndt.kb.runtime import StandaloneKnowledgeGuard, _material_access, standalone_tools
from deerflow.runtime.user_context import reset_current_user, set_current_user


def test_uuid_guard_and_scoped_search_keep_current_identity(monkeypatch):
    user_id = uuid4()
    token = set_current_user(SimpleNamespace(id=user_id, system_role="user"))
    seen = []
    def search(owner, scope, request):
        seen.append((owner, scope))
        assert type(owner) is str
        return {"results": []}
    monkeypatch.setattr("app.ndt.kb.runtime.search", search)
    try:
        async def exercise():
            await StandaloneKnowledgeGuard("uuid-thread").abefore_model({}, None)
            tool = next(t for t in standalone_tools("uuid-thread") if t.name == "search_private_knowledge")
            await tool.ainvoke({"search_request": {"query": "synthetic"}})
            await StandaloneKnowledgeGuard("uuid-thread").abefore_model({}, None)
        asyncio.run(exercise())
        assert seen == [(str(user_id), "private")]
        _material_access(str(user_id), "private")
        with pytest.raises(PermissionError):
            _material_access(str(uuid4()), "private")
        with pytest.raises(PermissionError):
            _material_access(str(user_id), "public")
    finally:
        reset_current_user(token)
