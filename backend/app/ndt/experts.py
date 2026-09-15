"""NDT specialists use the shared executor with project-scoped tools only."""

import asyncio

from deerflow.subagents.config import SubagentConfig
from deerflow.subagents.executor import SubagentExecutor, SubagentStatus, cleanup_background_task, get_background_task_result, request_cancel_background_task
from deerflow.tools.builtins.task_tool import _schedule_deferred_subagent_cleanup


def make_delegate(operations, *, prompts, policy, app_config, model_name, middleware):
    # ponytail: one run's specialists share the existing process scheduler; no second queue.
    slots = asyncio.Semaphore(app_config.subagents.max_concurrent_subagents)

    async def delegate(expert, task):
        async with slots:
            await operations.revalidate_evidence()
            config = SubagentConfig(
                name=expert,
                description=prompts[expert],
                system_prompt=f"你是无损检测专业子智能体。{prompts[expert]}\n只完成分配任务，返回结论、依据和待确认项。不得再次委派。\n{policy}",
                tools=["ndt_action"],
                skills=[],
                max_turns=app_config.subagents.max_turns or 16,
                timeout_seconds=app_config.subagents.timeout_seconds,
            )
            executor = SubagentExecutor(
                config,
                [operations.tool()],
                app_config=app_config,
                parent_model=model_name,
                thread_id=operations.thread_id,
                runtime_context={"project_id": operations.project_id},
                extra_middlewares=[middleware(operations)],
            )
            task_id = executor.execute_async(task)
            try:
                async with asyncio.timeout(config.timeout_seconds + 60):
                    while True:
                        result = get_background_task_result(task_id)
                        if result is None:
                            raise RuntimeError("Expert task unavailable")
                        if result.status.is_terminal:
                            if result.status == SubagentStatus.TIMED_OUT:
                                raise TimeoutError("Expert timed out")
                            if result.status != SubagentStatus.COMPLETED:
                                raise RuntimeError("Expert task failed")
                            await operations.revalidate_evidence()
                            return {"expert": expert, "answer": result.result}
                        await asyncio.sleep(0.2)
            finally:
                result = get_background_task_result(task_id)
                if result is not None and not result.status.is_terminal:
                    request_cancel_background_task(task_id)
                    _schedule_deferred_subagent_cleanup(task_id, executor.trace_id, max(1, config.timeout_seconds // 5 + 12))
                else:
                    cleanup_background_task(task_id)

    return delegate
