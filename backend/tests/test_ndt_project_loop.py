"""Concurrent worker project reads must use the Gateway's async SQL pool."""
import asyncio
import importlib
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ndt.expert_handoff import Analysis
from app.ndt.models import NdtActionRow, NdtAgentThreadRow, NdtExecutionPlanRow
from app.ndt.tools import NdtTools, PlanNode, ReviewDocumentInput
from app.ndt.worker_context import WorkerExecutionContext, execution_of
from deerflow.runtime.user_context import reset_current_user, set_current_user


def test_worker_reads_share_owner_loop_and_preserve_context(tmp_path):
    async def run():
        owner_loop = asyncio.get_running_loop()
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'loop.db'}", pool_size=1, max_overflow=0)
        factory = async_sessionmaker(engine)
        seen = []

        async def get_project(project_id):
            assert asyncio.get_running_loop() is owner_loop
            assert project_id == 'project-a'
            async with factory() as session:
                assert await session.scalar(text('select 1')) == 1
                await asyncio.sleep(0.001)  # Hold the sole connection so other reads really queue.
            return project_id

        from app.ndt.tools import _on_project_loop

        class Reader(NdtTools):
            @_on_project_loop
            async def read_project(self, runtime):
                value = await self.authorize()
                seen.append(execution_of(runtime).parent_tool_call_id)
                return value

        token = set_current_user(SimpleNamespace(id='owner-a'))
        try:
            datasets = SimpleNamespace(owner='owner-a', repository=SimpleNamespace(_sf=factory), projects=SimpleNamespace(get_project=get_project))
            operations = Reader(datasets, factory, thread_id='thread-a', project_id='project-a')

            async def read(index):
                runtime = WorkerExecutionContext(parent_tool_call_id=f"read-{index}").bind()
                return await operations.read_project(runtime)

            async def worker():
                result = await asyncio.gather(*(read(index) for index in range(24)))
                other = set_current_user(SimpleNamespace(id='owner-b'))
                try:
                    with pytest.raises(PermissionError, match='identity'):
                        await operations.authorize()
                finally:
                    reset_current_user(other)
                return result

            result = await asyncio.to_thread(lambda: asyncio.run(worker()))
            assert result == ['project-a'] * 24
            assert set(seen) == {f'read-{index}' for index in range(24)}
        finally:
            reset_current_user(token)
            await engine.dispose()
    asyncio.run(run())


def test_sync_project_tools_bind_all_sql_to_gateway_before_isolated_workers(tmp_path, monkeypatch):
    import deerflow.subagents as subagents

    # The suite installs a lightweight executor stub. Exercise the real worker loop here.
    monkeypatch.setattr(subagents, "executor", None, raising=False)
    monkeypatch.delitem(sys.modules, "deerflow.subagents.executor", raising=False)
    executor = importlib.import_module("deerflow.subagents.executor")

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bound.db'}", pool_size=1, max_overflow=0)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    owner_loop = None

    def session_factory():
        # Check the real PlanStore and action ledger as well as the project service calls.
        assert asyncio.get_running_loop() is owner_loop
        return factory()

    async def read(value):
        async with session_factory() as session:
            assert await session.scalar(text("select 1")) == 1
        return value

    head = SimpleNamespace(deliverable_id="draft", project_id="project-a", title="检测方案")
    version = SimpleNamespace(version_id="version", version=1, content_hash="a" * 64)
    projects = SimpleNamespace(get_project=read, get_deliverable=lambda _: read(head),
                               get_deliverable_version=lambda *_: read(version))
    datasets = SimpleNamespace(owner="owner-a", repository=SimpleNamespace(_sf=session_factory), projects=projects,
        get=lambda *_, version: read(SimpleNamespace(filename="观测.csv", version=version)))
    operations = NdtTools(datasets, session_factory, thread_id="thread", project_id=head.project_id)
    # agent._project_tools constructs the temporary worker scope before the lead binds.
    child = NdtTools(datasets, session_factory, thread_id=operations.thread_id, project_id=head.project_id)
    child._delegation_state = operations._delegation_state
    plans = operations.plan_store  # The lead graph captures this reference before bind().
    document = ReviewDocumentInput(deliverable_id=head.deliverable_id, version_id=version.version_id)
    target = Analysis(target_id="input", action_id="action", dataset_id="dataset", dataset_version=2)
    handoff = SimpleNamespace(quality_review=SimpleNamespace(findings=[], remaining_target_ids=["input"]), targets=[target])

    async def worker(plan_id):
        assert asyncio.get_running_loop() is not owner_loop
        actions, documents, labels, plans_read = await asyncio.gather(
            asyncio.gather(*(operations.execute({"operation": "trace"}) for _ in range(4))),
            operations.bind_review_documents([document]),
            operations.quality_dataset_labels([handoff]),
            asyncio.gather(*(plans.read(plan_id) for _ in range(4))),
        )
        assert all(action["state"] == "succeeded" for action in actions)
        assert documents == [{"deliverable_id": "draft", "version_id": "version", "version": 1,
                              "content_hash": version.content_hash, "title": head.title}]
        assert labels == {"input": "《观测.csv》第2版"}
        assert all(plan.plan_id == plan_id for plan in plans_read)
        await child.bind(has_history=True)
        assert (await child.plan_store.read(plan_id)).plan_id == plan_id

    async def run():
        nonlocal owner_loop
        owner_loop = asyncio.get_running_loop()
        token = set_current_user(SimpleNamespace(id=datasets.owner))
        try:
            async with engine.begin() as connection:
                for row in (NdtAgentThreadRow, NdtActionRow, NdtExecutionPlanRow):
                    await connection.run_sync(row.__table__.create)
            await operations.bind()
            plan = await plans.create([PlanNode(node_id="node", worker="temporary", role="worker", task="核对记录")])
            submitted = asyncio.run_coroutine_threadsafe(worker(plan.plan_id), executor._get_isolated_subagent_loop())
            await asyncio.wait_for(asyncio.wrap_future(submitted), timeout=10)
            assert len(await operations.trace()) == 4
        finally:
            reset_current_user(token)
            await engine.dispose()

    try:
        asyncio.run(run())
    finally:
        executor._shutdown_isolated_subagent_loop()
