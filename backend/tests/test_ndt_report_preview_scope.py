import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from sqlalchemy import select
from test_ndt_auto_delegation import record_handoffs
from test_ndt_orchestration import config as gateway_config
from test_ndt_stage4 import gateway as gateway
from test_ndt_stage7 import ndt as ndt

from app.gateway import services
from app.ndt.agent import FormalDraftDelegationMiddleware
from app.ndt.document_previews import REPORT_PREVIEW_SOURCE_KEY, ReportPreviewSource
from app.ndt.models import NdtActionRow
from app.ndt.schemas import NdtDeliverableCreateRequest, NdtDeliverablePatchRequest
from app.ndt.tools import NdtTools


async def make_report(ndt, *, kind="report"):
    projects = ndt.datasets.projects
    result = await projects.create_deliverable(ndt.project_id, NdtDeliverableCreateRequest(
        kind=kind, title=f"{kind} 草稿", content="# 正文\n\n有待使用的报告章节。",
    ), idempotency_key=f"original-{kind}")
    return await projects.get_current_deliverable_version(result.deliverable_id)


def test_admission_keeps_the_exact_report_reference_in_both_context_forms(ndt, monkeypatch):
    monkeypatch.setattr(services, "ndt_bound_project", AsyncMock(return_value=None))

    async def check():
        report = await make_report(ndt)
        plan = await make_report(ndt, kind="plan")
        selected = {"deliverable_id": report.deliverable_id, "version_id": report.version_id}
        existing = {"assistant_id": "ndt", "metadata": {"source": "ndt-workbench", "project_id": ndt.project_id,
                    "ndt_mode": "report", REPORT_PREVIEW_SOURCE_KEY: selected}}

        def config(scope, *, preview=True, project=ndt.project_id, mode="report"):
            normalized = {"context": {"project_id": project, "ndt_mode": mode, "ndt_document_preview": preview}}
            services.merge_run_context_overrides(normalized, {REPORT_PREVIEW_SOURCE_KEY: scope})
            return normalized

        normalized = config(selected)
        await services.validate_ndt_run(ndt.thread_id, existing, "ndt", normalized, None)
        for container in ("context", "configurable"):
            assert normalized[container][REPORT_PREVIEW_SOURCE_KEY] == selected
        # Approval and reply recovery recheck the saved run binding.
        await services.validate_ndt_run(ndt.thread_id, existing, "ndt", normalized, {REPORT_PREVIEW_SOURCE_KEY: selected})
        cases = [
            (config(selected, preview=False), existing, None, 400),
            (config(selected, project=""), None, None, 400),
            (config(selected, mode="plan"), None, None, 400),
            (config({**selected, "version_id": 1}), None, None, 422),
            (config({"deliverable_id": plan.deliverable_id, "version_id": plan.version_id}), None, None, 404),
            (config(selected, project="other-project"), None, None, 404),
            (config({**selected, "version_id": plan.version_id}), None, None, 404),
            (config({**selected, "version_id": plan.version_id}), existing, None, 409),
            (config(selected), existing, {REPORT_PREVIEW_SOURCE_KEY: {**selected, "version_id": plan.version_id}}, 409),
            (config(None), existing, {REPORT_PREVIEW_SOURCE_KEY: selected}, 409),
        ]
        for runtime, conversation, recorded, status in cases:
            with pytest.raises(HTTPException) as error:
                await services.validate_ndt_run(ndt.thread_id, conversation, "ndt", runtime, recorded)
            assert error.value.status_code == status

    asyncio.run(check())


def test_run_launch_stamps_preview_source_into_the_recovery_config(ndt, monkeypatch):
    from app.gateway import approval_service, deps
    from app.ndt.task_authorization import build_task_policy
    from deerflow.runtime.runs.manager import RunManager

    async def check():
        report = await make_report(ndt)
        selected = {"deliverable_id": report.deliverable_id, "version_id": report.version_id}
        manager = RunManager()
        manager.create_or_reject = AsyncMock(wraps=manager.create_or_reject)
        store = SimpleNamespace(get=AsyncMock(return_value=None), create=AsyncMock())
        config = gateway_config()
        config.subagents.approvals.enabled = True
        run_context = SimpleNamespace(thread_store=store, app_config=config)
        user = SimpleNamespace(id=ndt.owner, token_version=0)
        get_user = AsyncMock(return_value=user)
        monkeypatch.setattr(deps, "get_local_provider", lambda: SimpleNamespace(get_user=get_user))
        async def checked_prepare(record, _config, context, *, request_message, principal):
            scope = SimpleNamespace(owner=ndt.owner, thread_id=record.thread_id, project_id=ndt.project_id, run_id=record.run_id)
            policy = build_task_policy(owner=scope.owner, thread_id=scope.thread_id, project_id=scope.project_id,
                run_id=scope.run_id, request_message=request_message, principal=principal, preview_only=True)
            assert await approval_service.principal_check_for(record, scope)(policy) is user
            return context
        prepare = AsyncMock(side_effect=checked_prepare)
        agent = AsyncMock()
        monkeypatch.setattr(services, "ndt_bound_project", AsyncMock(return_value=None))
        monkeypatch.setattr(services, "get_stream_bridge", lambda _: None)
        monkeypatch.setattr(services, "get_run_manager", lambda _: manager)
        monkeypatch.setattr(services, "get_run_context", lambda _: run_context)
        monkeypatch.setattr(services, "resolve_agent_factory", lambda *a, **k: None)
        monkeypatch.setattr(services, "run_agent", agent)
        monkeypatch.setattr("app.gateway.approval_service.prepare_controller", prepare)

        body = SimpleNamespace(
            config=None, metadata=None, assistant_id="ndt", context={
                "project_id": ndt.project_id, "ndt_mode": "report", "ndt_document_preview": True,
                REPORT_PREVIEW_SOURCE_KEY: selected,
            },
            input={"messages": [{"role": "user", "content": "生成报告预览"}]},
            on_disconnect="continue", multitask_strategy="reject", stream_mode=["messages"], stream_subgraphs=True,
            interrupt_before=None, interrupt_after=None,
        )
        request = SimpleNamespace(state=SimpleNamespace(user=user, ndt_auth_kind="local"))
        launched = await services.start_run(body, ndt.thread_id, request)
        await launched.task
        get_user.assert_awaited_once_with(ndt.owner)
        assert manager.create_or_reject.call_args.kwargs["metadata"][REPORT_PREVIEW_SOURCE_KEY] == selected
        assert store.create.call_args.kwargs["metadata"][REPORT_PREVIEW_SOURCE_KEY] == selected
        snapshot_config = prepare.call_args.args[1]
        assert snapshot_config["context"][REPORT_PREVIEW_SOURCE_KEY] == selected
        assert snapshot_config["configurable"][REPORT_PREVIEW_SOURCE_KEY] == selected
        assert agent.call_args.kwargs["config"] == snapshot_config

    asyncio.run(check())


@pytest.mark.parametrize("case", ["exact", "historical", "different_version", "partial", "legacy"])
def test_preview_attaches_update_only_to_the_selected_and_fully_read_version(ndt, case):
    async def run():
        projects = ndt.datasets.projects
        selected = await make_report(ndt)
        if case in {"different_version", "historical"}:
            await projects.update_deliverable(selected.deliverable_id,
                NdtDeliverablePatchRequest(expected_version=selected.version, content="# 新版"), idempotency_key="advance")
        report = NdtTools(ndt.datasets, ndt.sf, thread_id=ndt.thread_id, project_id=ndt.project_id,
                          preview_only=True, expert_role="ndt-report-writer")
        read_action = {"operation": "draft_read", "deliverable_id": selected.deliverable_id,
            **({"version_id": selected.version_id} if case != "different_version" else {}),
            **({"max_chars": 5} if case in {"partial", "historical"} else {})}
        read = await report.execute(read_action)
        ids = [read["action_id"]]
        if case == "historical":
            rest = await report.execute({**read_action, "offset": read["data"]["next_offset"], "max_chars": 8000})
            assert rest["state"] == "succeeded", rest
            ids.append(rest["action_id"])
        async with ndt.sf() as session:
            audited = await session.scalars(select(NdtActionRow).where(NdtActionRow.action_id.in_(ids)))
            evidence = [{"action_id": row.action_id, "operation": row.operation, "state": row.state, "output_refs": row.references}
                        for row in audited]
        ndt.preview_only = True
        requested = ReportPreviewSource(deliverable_id=selected.deliverable_id, version_id=selected.version_id) if case != "legacy" else None
        # In the legacy path the model supplies an audited draft read and a matching textual ID.
        # A typed source selection still has to come from the request context.
        question = "仅生成报告预览" if requested else f"仅生成报告预览，参考该报告 {selected.deliverable_id}"
        body = ':::ndt-document{kind="report"}\n# 报告正文预览\n\n待补充信息。\n:::'
        messages = [HumanMessage(content=question), AIMessage(content="", tool_calls=[{"name": "ndt_action",
            "id": "worker", "args": {"action": {"operation": "delegate", "expert": "ndt-report-writer", "task": question}}}]),
            ToolMessage(name="ndt_action", tool_call_id="worker", content=json.dumps({"state": "succeeded", "data": {
                "execution_status": "completed", "expert": "ndt-report-writer", "answer": body,
                "preview_sources": {"base_report_action_id": read["action_id"]} if case == "legacy" else {},
                "delegation_receipt": {"schema_version": "ndt-delegation-receipt-v1", "delegation_id": "worker-preview", "actions": evidence},
            }}))]
        review = AIMessage(content="", tool_calls=[{"name": "ndt_delivery", "id": "review", "args": {
            "kind": "formal_document", "source_call_ids": ["worker"], "answer": body,
        }}])
        middleware = FormalDraftDelegationMiddleware(operations=ndt, mode="report", preview_source=requested)
        await record_handoffs(middleware, messages)
        result = await middleware.awrap_model_call(
            ModelRequest(model=None, messages=messages, tools=[ndt.tool(allowed_operations={"delegate", "plan"})]),
            AsyncMock(return_value=ModelResponse(result=[review])),
        )
        final = result.result[-1]
        preview = re.search(r'preview="([a-f0-9]{32})"', final.text)
        if case in {"exact", "historical", "legacy"}:
            assert preview
            response = await projects.get_document_preview(ndt.project_id, ndt.thread_id, preview[1])
            if case != "legacy":
                assert response.base_report.version_id == selected.version_id
                assert response.base_report_current is (case == "exact")
            else:
                assert response.base_report is None
        else:
            assert not preview
            assert "所选报告版本尚未完整读取" in final.text
            assert final.additional_kwargs["ndt_delivery"]["goals"][0]["status"] == "gap"

    asyncio.run(run())
