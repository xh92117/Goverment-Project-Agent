"""Concurrent worker project reads must use the Gateway's async SQL pool."""
import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.ndt.worker_context import WorkerExecutionContext, execution_of
from app.ndt.tools import NdtTools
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
