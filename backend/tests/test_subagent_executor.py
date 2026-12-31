"""Tests for subagent executor async/sync execution paths.

Covers:
- SubagentExecutor.execute() synchronous execution path
- SubagentExecutor._aexecute() asynchronous execution path
- execute_async() routes background work without bouncing through execute()
- Error handling in both sync and async paths
- Async tool support (MCP tools)
- Cooperative cancellation via cancel_event

Note: Due to circular import issues in the main codebase, conftest.py mocks
deerflow.subagents.executor. This test file uses delayed import via fixture to test
the real implementation in isolation.
"""

import asyncio
import importlib
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from deerflow.skills.types import Skill


def test_scheduler_can_host_every_supported_process_slot(_setup_executor_classes):
    from deerflow.subagents import executor as executor_module

    assert executor_module._scheduler_pool._max_workers == executor_module.MAX_PROCESS_SUBAGENT_CAPACITY


def test_process_capacity_gate_blocks_until_slot_is_released(_setup_executor_classes):
    from deerflow.subagents import executor as executor_module

    gate = executor_module._ProcessSubagentCapacityGate()
    cancel = threading.Event()
    acquired = threading.Event()

    assert gate.acquire(1, cancel) is True

    def waiter():
        if gate.acquire(1, cancel):
            acquired.set()
            gate.release()

    thread = threading.Thread(target=waiter)
    thread.start()
    assert acquired.wait(timeout=0.1) is False

    gate.release()
    assert acquired.wait(timeout=1) is True
    thread.join(timeout=1)
    assert gate.active == 0


def test_process_capacity_gate_honors_cancellation_while_waiting(_setup_executor_classes):
    from deerflow.subagents import executor as executor_module

    gate = executor_module._ProcessSubagentCapacityGate()
    first_cancel = threading.Event()
    waiting_cancel = threading.Event()
    outcome: list[bool] = []

    assert gate.acquire(1, first_cancel) is True

    thread = threading.Thread(target=lambda: outcome.append(gate.acquire(1, waiting_cancel)))
    thread.start()
    waiting_cancel.set()
    thread.join(timeout=1)

    assert outcome == [False]
    gate.release()


def test_executor_reads_process_limit_from_app_config(classes):
    SubagentExecutor = classes["SubagentExecutor"]
    SubagentConfig = classes["SubagentConfig"]
    app_config = SimpleNamespace(
        models=[SimpleNamespace(name="model")],
        subagents=SimpleNamespace(max_process_concurrent_subagents=4),
    )
    executor = SubagentExecutor(
        config=SubagentConfig(name="test", description="test", model="model"),
        tools=[],
        app_config=app_config,
    )

    assert executor._process_concurrency_limit() == 4


def test_queue_deadline_covers_all_waiters_beyond_scheduler_width(_setup_executor_classes, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    module = sys.modules["deerflow.subagents.executor"]
    gate = module._ProcessSubagentCapacityGate()
    config = module.SubagentConfig(name="slow", description="slow", model="test", timeout_seconds=10)
    app = SimpleNamespace(models=[SimpleNamespace(name="test")], subagents=SimpleNamespace(max_process_concurrent_subagents=2))
    executor = module.SubagentExecutor(config, [], app_config=app)
    started = []

    async def slow(task, result):
        started.append(task)
        await asyncio.sleep(5)
        result.try_set_terminal(module.SubagentStatus.COMPLETED, result=task)
        return result

    monkeypatch.setattr(module, "_process_capacity_gate", gate)
    monkeypatch.setattr(executor, "_aexecute", slow)
    with ThreadPoolExecutor(max_workers=6) as scheduler:
        monkeypatch.setattr(module, "_scheduler_pool", scheduler)
        before = time.monotonic()
        ids = [executor.execute_async(str(i), queue_deadline=before + 2) for i in range(10)]
        results = [module.get_background_task_result(key) for key in ids]
        finished = {}
        all_expired = threading.Event()

        def queue_done(item):
            finished[item.task_id] = time.monotonic() - before
            if len(finished) == 8:
                all_expired.set()

        for result in results[2:]:
            result.add_finish_callback(queue_done)
        try:
            assert scheduler.submit(lambda: gate.active).result(timeout=1) == 2
            assert all_expired.wait(max(0, before + 2.5 - time.monotonic()))
            for result in results[2:]:
                assert result.execution_finished.is_set()
                assert result.status is module.SubagentStatus.TIMED_OUT and result.queue_timed_out
                assert result.execution_started_monotonic is None
            assert all(2 <= finished[key] <= 2.5 for key in ids[2:])
            assert sorted(started) == ["0", "1"] and gate.active == 2
            for result in results[:2]:
                assert result.execution_finished.wait(4) and result.status is module.SubagentStatus.COMPLETED
            assert gate.active == 0
        finally:
            for result in results:
                if not result.execution_finished.is_set():
                    result.request_cancel()
                module.cleanup_background_task(result.task_id)


@pytest.mark.parametrize("closed", [False, True], ids=["scheduler_busy", "scheduler_closed"])
def test_reserved_lease_returns_if_scheduler_cannot_start(_setup_executor_classes, monkeypatch, closed):
    from concurrent.futures import ThreadPoolExecutor

    module = sys.modules["deerflow.subagents.executor"]
    gate = module._ProcessSubagentCapacityGate()
    monkeypatch.setattr(module, "_process_capacity_gate", gate)
    config = module.SubagentConfig(name="waiting", description="waiting", model="test", timeout_seconds=10)
    executor = module.SubagentExecutor(config, [])
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(module, "_scheduler_pool", pool)
        if closed:
            pool.shutdown()
        else:
            pool.submit(release.wait, 3)
        task_id = executor.execute_async("must not start", queue_deadline=time.monotonic() + 0.2)
        result = module.get_background_task_result(task_id)
        try:
            assert result.execution_finished.wait(1)
            assert result.execution_started_monotonic is None and gate.active == 0
            assert result.status is (module.SubagentStatus.FAILED if closed else module.SubagentStatus.TIMED_OUT)
            assert result.queue_timed_out is (not closed)
        finally:
            release.set()
            module.cleanup_background_task(task_id)


def test_abandoned_lease_expires_without_claiming_execution_finished(_setup_executor_classes, monkeypatch, caplog):
    module = sys.modules["deerflow.subagents.executor"]
    gate = module._ProcessSubagentCapacityGate()
    monkeypatch.setattr(module, "_process_capacity_gate", gate)
    monkeypatch.setattr(module, "CANCELLATION_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(module, "ABANDONED_LEASE_SECONDS", 0.25)
    config = module.SubagentConfig(name="lease", description="lease", model="test", timeout_seconds=10)
    app = SimpleNamespace(models=[SimpleNamespace(name="test")], subagents=SimpleNamespace(max_process_concurrent_subagents=1))
    executor = module.SubagentExecutor(config, [], app_config=app)
    started, replacement, release, finish = (threading.Event() for _ in range(4))

    async def execute(task, result):
        if task == "first":
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await asyncio.to_thread(release.wait, 5)
        else:
            replacement.set()
            await asyncio.to_thread(finish.wait, 5)
        result.try_set_terminal(module.SubagentStatus.COMPLETED, result=task)
        return result

    monkeypatch.setattr(executor, "_aexecute", execute)
    first = module.get_background_task_result(executor.execute_async("first"))
    second = None
    try:
        assert started.wait(2)
        first.request_cancel()
        first._scheduler_future.result(timeout=2)
        assert first.cleanup_incomplete and gate.active == 1
        first.abandon_cleanup()
        second = module.get_background_task_result(executor.execute_async("next", queue_deadline=time.monotonic() + 2))
        assert not replacement.wait(0.05)
        assert replacement.wait(1.5) and gate.active == 1
        assert first.task_id in caplog.text and "lease" in caplog.text
        assert not first.execution_finished.is_set()
        with pytest.raises(RuntimeError, match="automatic retry is blocked"):
            executor.execute_async("retry", task_id=first.task_id)
        release.set()
        assert first.execution_finished.wait(2)
        assert first.status is module.SubagentStatus.CANCELLED and first.result is None
        assert gate.active == 1
        finish.set()
        assert second.execution_finished.wait(2) and gate.active == 0
    finally:
        release.set()
        finish.set()
        for result in (first, second):
            if result:
                module.cleanup_background_task(result.task_id)


@pytest.mark.parametrize("user_cancel", [False, True, "event_only"], ids=["timeout", "user_overrides_timeout", "event_only_cancel"])
def test_uncooperative_cleanup_releases_scheduler_but_retains_real_capacity(_setup_executor_classes, monkeypatch, user_cancel):
    from concurrent.futures import ThreadPoolExecutor

    module = sys.modules["deerflow.subagents.executor"]
    scheduler = ThreadPoolExecutor(max_workers=1)
    gate = module._ProcessSubagentCapacityGate()
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(module, "_scheduler_pool", scheduler)
    monkeypatch.setattr(module, "_process_capacity_gate", gate)
    monkeypatch.setattr(module, "CANCELLATION_GRACE_SECONDS", 0.1)
    cfg = module.SubagentConfig(name="stubborn", description="stubborn", model="test", timeout_seconds=0.05)
    app_config = SimpleNamespace(models=[SimpleNamespace(name="test")], subagents=SimpleNamespace(max_process_concurrent_subagents=1))
    executor = module.SubagentExecutor(cfg, [], app_config=app_config, execution_controller=SimpleNamespace())

    async def stubborn(task, result):
        entered.set()
        while not release.is_set():
            try:
                await asyncio.sleep(0.005)
            except asyncio.CancelledError:
                pass
        result.try_set_terminal(module.SubagentStatus.COMPLETED, result="late result")
        return result

    monkeypatch.setattr(executor, "_aexecute", stubborn)
    task_id = executor.execute_async("Task")
    result = module.get_background_task_result(task_id)
    try:
        assert entered.wait(1)
        if user_cancel == "event_only":
            result.cancel_event.set()
        assert result.cancel_event.wait(1)
        original_cancel = result.cancellation_started_monotonic
        if user_cancel is True:
            module.request_cancel_background_task(task_id)
            assert result.cancellation_started_monotonic == original_cancel
        result._scheduler_future.result(timeout=1)
        assert result.cleanup_incomplete and not result.execution_finished.is_set()
        assert result.cancellation_started_monotonic is not None
        assert result.status is (module.SubagentStatus.CANCELLED if user_cancel else module.SubagentStatus.TIMED_OUT)
        assert result.result is None and "unknown" in result.error
        assert gate.active == 1
        assert scheduler.submit(lambda: "scheduler available").result(timeout=0.2) == "scheduler available"
        module.cleanup_background_task(task_id)
        assert module.get_background_task_result(task_id) is result
        with pytest.raises(RuntimeError, match="automatic retry is blocked"):
            executor.execute_async("Retry", task_id=task_id)
        queued = executor.execute_async("Must not begin")
        waiting = module.get_background_task_result(queued)
        waiting._scheduler_future.result(timeout=1)
        assert waiting.status is module.SubagentStatus.TIMED_OUT
        assert waiting.execution_started_monotonic is None and waiting.execution_finished.is_set()
        assert gate.active == 1
        module.cleanup_background_task(queued)
        release.set()
        assert result.execution_finished.wait(1)
        assert gate.active == 0
        assert result.result is None
        assert result.status is (module.SubagentStatus.CANCELLED if user_cancel else module.SubagentStatus.TIMED_OUT)
    finally:
        release.set()
        assert result.execution_finished.wait(1)
        module.cleanup_background_task(task_id)
        scheduler.shutdown(wait=True, cancel_futures=True)


# Module names that need to be mocked to break circular imports
_MOCKED_MODULE_NAMES = [
    "deerflow.agents",
    "deerflow.agents.thread_state",
    "deerflow.agents.middlewares",
    "deerflow.agents.middlewares.thread_data_middleware",
    "deerflow.sandbox",
    "deerflow.sandbox.middleware",
    "deerflow.sandbox.security",
    "deerflow.models",
    "deerflow.skills.storage",
]


def _default_app_config():
    return SimpleNamespace(tool_search=SimpleNamespace(enabled=False))


def _patch_default_get_app_config(executor_module):
    executor_module.get_app_config = _default_app_config
    return executor_module


def _clear_stale_executor_package_attr() -> None:
    subagents_pkg = sys.modules.get("deerflow.subagents")
    if subagents_pkg is not None and hasattr(subagents_pkg, "executor"):
        delattr(subagents_pkg, "executor")


@pytest.fixture(autouse=True)
def _setup_executor_classes():
    """Set up mocked modules and import real executor classes.

    This fixture runs once per test and yields the executor classes.
    It handles module cleanup to avoid affecting other test files.
    """
    # Save original modules
    original_modules = {name: sys.modules.get(name) for name in _MOCKED_MODULE_NAMES}
    original_executor = sys.modules.get("deerflow.subagents.executor")

    # Remove mocked executor if exists (from conftest.py)
    if "deerflow.subagents.executor" in sys.modules:
        del sys.modules["deerflow.subagents.executor"]
    _clear_stale_executor_package_attr()

    # Set up mocks
    for name in _MOCKED_MODULE_NAMES:
        sys.modules[name] = MagicMock()
    storage_module = ModuleType("deerflow.skills.storage")
    storage_module.get_or_new_skill_storage = lambda **kwargs: SimpleNamespace(load_skills=lambda *, enabled_only: [])
    sys.modules["deerflow.skills.storage"] = storage_module

    # Import real classes inside fixture
    from langchain_core.messages import AIMessage, HumanMessage

    from deerflow.subagents.config import SubagentConfig
    from deerflow.subagents.executor import (
        SubagentExecutor,
        SubagentResult,
        SubagentStatus,
    )

    executor_module = sys.modules["deerflow.subagents.executor"]

    # Most tests in this module patch _create_agent and exercise executor
    # control flow only. Keep those tests hermetic: CI checkouts do not include
    # the gitignored config.yaml, and deferral-specific tests override this
    # default explicitly.
    _patch_default_get_app_config(executor_module)

    # Store classes in a dict to yield
    classes = {
        "AIMessage": AIMessage,
        "HumanMessage": HumanMessage,
        "SubagentConfig": SubagentConfig,
        "SubagentExecutor": SubagentExecutor,
        "SubagentResult": SubagentResult,
        "SubagentStatus": SubagentStatus,
    }

    yield classes

    # Cleanup: Restore original modules
    for name in _MOCKED_MODULE_NAMES:
        if original_modules[name] is not None:
            sys.modules[name] = original_modules[name]
        elif name in sys.modules:
            del sys.modules[name]

    # Restore executor module (conftest.py mock)
    if original_executor is not None:
        sys.modules["deerflow.subagents.executor"] = original_executor
    elif "deerflow.subagents.executor" in sys.modules:
        del sys.modules["deerflow.subagents.executor"]


# Helper classes that wrap real classes for testing
class MockHumanMessage:
    """Mock HumanMessage for testing - wraps real class from fixture."""

    def __init__(self, content, _classes=None):
        self._content = content
        self._classes = _classes

    def _get_real(self):
        return self._classes["HumanMessage"](content=self._content)


class MockAIMessage:
    """Mock AIMessage for testing - wraps real class from fixture."""

    def __init__(self, content, msg_id=None, _classes=None):
        self._content = content
        self._msg_id = msg_id
        self._classes = _classes

    def _get_real(self):
        msg = self._classes["AIMessage"](content=self._content)
        if self._msg_id:
            msg.id = self._msg_id
        return msg


class NamedTool:
    def __init__(self, name: str):
        self.name = name


def _skill(name: str, allowed_tools: list[str] | None) -> Skill:
    skill_dir = Path(f"/tmp/{name}")
    return Skill(
        name=name,
        description=f"{name} skill",
        license=None,
        skill_dir=skill_dir,
        skill_file=skill_dir / "SKILL.md",
        relative_path=Path(name),
        category="custom",
        allowed_tools=allowed_tools,
        enabled=True,
    )


async def async_iterator(items):
    """Helper to create an async iterator from a list."""
    for item in items:
        yield item


# -----------------------------------------------------------------------------
# Fixtures
# -----------------------------------------------------------------------------


@pytest.fixture
def classes(_setup_executor_classes):
    """Provide access to executor classes."""
    return _setup_executor_classes


@pytest.fixture
def base_config(classes):
    """Return a basic subagent config for testing."""
    return classes["SubagentConfig"](
        name="test-agent",
        description="Test agent",
        system_prompt="You are a test agent.",
        max_turns=10,
        timeout_seconds=60,
    )


@pytest.fixture
def mock_agent():
    """Return a properly configured mock agent with async stream."""
    agent = MagicMock()
    agent.astream = MagicMock()
    return agent


def _module(name: str, **attrs):
    module = ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


# Helper to create real message objects
class _MsgHelper:
    """Helper to create real message objects from fixture classes."""

    def __init__(self, classes):
        self.classes = classes

    def human(self, content):
        return self.classes["HumanMessage"](content=content)

    def ai(self, content, msg_id=None):
        msg = self.classes["AIMessage"](content=content)
        if msg_id:
            msg.id = msg_id
        return msg


@pytest.fixture
def msg(classes):
    """Provide message factory."""
    return _MsgHelper(classes)


# -----------------------------------------------------------------------------
# Agent Construction Tests
# -----------------------------------------------------------------------------


class TestAgentConstruction:
    """Test _create_agent() wiring before execution starts."""

    def test_create_agent_threads_explicit_app_config_to_model_and_middlewares(
        self,
        classes,
        base_config,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Explicit app_config must flow into both model and middleware factories."""
        import deerflow.config as config_module
        from deerflow.subagents import executor as executor_module

        SubagentExecutor = classes["SubagentExecutor"]

        app_config = SimpleNamespace(models=[SimpleNamespace(name="default-model")])
        model = object()
        middlewares = [object()]
        agent = object()
        captured: dict[str, dict] = {}

        def fake_get_app_config():
            raise AssertionError("ambient get_app_config() must not be used when app_config is explicit")

        def fake_create_chat_model(**kwargs):
            captured["model"] = kwargs
            return model

        def fake_build_subagent_runtime_middlewares(**kwargs):
            captured["middlewares"] = kwargs
            return middlewares

        def fake_create_agent(**kwargs):
            captured["agent"] = kwargs
            return agent

        monkeypatch.setattr(config_module, "get_app_config", fake_get_app_config)
        monkeypatch.setattr(
            executor_module,
            "create_chat_model",
            fake_create_chat_model,
        )
        monkeypatch.setattr(executor_module, "create_agent", fake_create_agent)
        monkeypatch.setitem(
            sys.modules,
            "deerflow.agents.middlewares.tool_error_handling_middleware",
            _module(
                "deerflow.agents.middlewares.tool_error_handling_middleware",
                build_subagent_runtime_middlewares=fake_build_subagent_runtime_middlewares,
            ),
        )

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            app_config=app_config,
            parent_model="parent-model",
        )

        result = executor._create_agent()

        assert result is agent
        assert captured["model"] == {
            "name": "parent-model",
            "thinking_enabled": False,
            "app_config": app_config,
        }
        assert captured["middlewares"] == {
            "app_config": app_config,
            "model_name": "parent-model",
            "lazy_init": True,
            "deferred_setup": None,
        }
        assert captured["agent"]["model"] is model
        assert captured["agent"]["middleware"] is middlewares
        assert captured["agent"]["tools"] == []
        assert captured["agent"]["system_prompt"] is None  # system_prompt is merged into initial state messages

    @pytest.mark.anyio
    async def test_load_skill_messages_uses_explicit_app_config_for_skill_storage(
        self,
        classes,
        base_config,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
    ):
        """Explicit app_config must be threaded into subagent skill storage lookup."""
        SubagentExecutor = classes["SubagentExecutor"]

        app_config = SimpleNamespace(models=[SimpleNamespace(name="default-model")])
        skill_dir = tmp_path / "demo-skill"
        skill_dir.mkdir()
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text("Use demo skill", encoding="utf-8")
        captured: dict[str, object] = {}

        def fake_get_or_new_skill_storage(*, app_config=None):
            captured["app_config"] = app_config
            return SimpleNamespace(load_skills=lambda *, enabled_only: [SimpleNamespace(name="demo-skill", skill_file=skill_file)])

        monkeypatch.setattr(sys.modules["deerflow.skills.storage"], "get_or_new_skill_storage", fake_get_or_new_skill_storage)

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            app_config=app_config,
            thread_id="test-thread",
        )

        skills = await executor._load_skills()
        messages = await executor._load_skill_messages(skills)

        assert captured["app_config"] is app_config
        assert len(messages) == 1
        assert "Use demo skill" in messages[0].content

    @pytest.mark.anyio
    async def test_build_initial_state_consolidates_system_prompt_and_skills(
        self,
        classes,
        base_config,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
    ):
        """_build_initial_state merges system_prompt and skills into one SystemMessage."""
        SubagentExecutor = classes["SubagentExecutor"]

        skill_dir = tmp_path / "my-skill"
        skill_dir.mkdir()
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text("Skill instructions here", encoding="utf-8")

        monkeypatch.setattr(
            sys.modules["deerflow.skills.storage"],
            "get_or_new_skill_storage",
            lambda *, app_config=None: SimpleNamespace(load_skills=lambda *, enabled_only: [SimpleNamespace(name="my-skill", skill_file=skill_file, allowed_tools=None)]),
        )

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        state, _final_tools, _deferred_setup = await executor._build_initial_state("Do the task")

        messages = state["messages"]
        # Should have exactly 2 messages: one combined SystemMessage + one HumanMessage
        assert len(messages) == 2

        from langchain_core.messages import HumanMessage, SystemMessage

        assert isinstance(messages[0], SystemMessage)
        assert isinstance(messages[1], HumanMessage)
        # SystemMessage should contain both the system_prompt and skill content
        assert base_config.system_prompt in messages[0].content
        assert "Skill instructions here" in messages[0].content
        # HumanMessage should be the task
        assert messages[1].content == "Do the task"

    @pytest.mark.anyio
    async def test_build_initial_state_no_skills_only_system_prompt(
        self,
        classes,
        base_config,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """_build_initial_state works when there are no skills."""
        SubagentExecutor = classes["SubagentExecutor"]

        monkeypatch.setattr(
            sys.modules["deerflow.skills.storage"],
            "get_or_new_skill_storage",
            lambda *, app_config=None: SimpleNamespace(load_skills=lambda *, enabled_only: []),
        )

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        state, _final_tools, _deferred_setup = await executor._build_initial_state("Do the task")

        messages = state["messages"]
        from langchain_core.messages import HumanMessage, SystemMessage

        assert len(messages) == 2
        assert isinstance(messages[0], SystemMessage)
        assert base_config.system_prompt in messages[0].content
        assert isinstance(messages[1], HumanMessage)

    @pytest.mark.anyio
    async def test_build_initial_state_no_system_prompt_with_skills(
        self,
        classes,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
    ):
        """_build_initial_state works when there is no system_prompt but there are skills."""
        SubagentConfig = classes["SubagentConfig"]

        config = SubagentConfig(
            name="test-agent",
            description="Test agent",
            system_prompt=None,
            max_turns=10,
            timeout_seconds=60,
        )

        skill_dir = tmp_path / "my-skill"
        skill_dir.mkdir()
        skill_file = skill_dir / "SKILL.md"
        skill_file.write_text("Skill content", encoding="utf-8")

        monkeypatch.setattr(
            sys.modules["deerflow.skills.storage"],
            "get_or_new_skill_storage",
            lambda *, app_config=None: SimpleNamespace(load_skills=lambda *, enabled_only: [SimpleNamespace(name="my-skill", skill_file=skill_file, allowed_tools=None)]),
        )

        SubagentExecutor = classes["SubagentExecutor"]
        executor = SubagentExecutor(config=config, tools=[], thread_id="test-thread")

        state, _final_tools, _deferred_setup = await executor._build_initial_state("Do the task")

        messages = state["messages"]
        from langchain_core.messages import HumanMessage, SystemMessage

        assert len(messages) == 2
        assert isinstance(messages[0], SystemMessage)
        assert "Skill content" in messages[0].content
        assert isinstance(messages[1], HumanMessage)

    @pytest.mark.anyio
    async def test_build_initial_state_defers_mcp_tools_when_tool_search_enabled(
        self,
        classes,
        base_config,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """tool_search enabled + a surviving MCP tool: _build_initial_state appends
        the tool_search tool, withholds the MCP schema, and injects the
        <available-deferred-tools> section into the SystemMessage."""
        from langchain_core.tools import tool as as_tool

        from deerflow.subagents import executor as executor_module
        from deerflow.tools.mcp_metadata import tag_mcp_tool

        SubagentExecutor = classes["SubagentExecutor"]

        monkeypatch.setattr(
            sys.modules["deerflow.skills.storage"],
            "get_or_new_skill_storage",
            lambda *, app_config=None: SimpleNamespace(load_skills=lambda *, enabled_only: []),
        )
        monkeypatch.setattr(executor_module, "get_app_config", lambda: SimpleNamespace(tool_search=SimpleNamespace(enabled=True)))

        @as_tool
        def mcp_calc(expression: str) -> str:
            "Evaluate arithmetic."
            return expression

        executor = SubagentExecutor(config=base_config, tools=[tag_mcp_tool(mcp_calc)], thread_id="test-thread")

        state, final_tools, deferred_setup = await executor._build_initial_state("Do the task")

        assert "tool_search" in [t.name for t in final_tools]
        assert deferred_setup.deferred_names == frozenset({"mcp_calc"})

        system_message = state["messages"][0]
        assert "<available-deferred-tools>" in system_message.content
        assert "mcp_calc" in system_message.content
        # The base system_prompt is still present alongside the injected section.
        assert base_config.system_prompt in system_message.content

    @pytest.mark.anyio
    async def test_build_initial_state_no_deferral_when_tool_search_disabled(
        self,
        classes,
        base_config,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """tool_search disabled: no tool_search tool, no section - pure no-op even
        with an MCP-tagged tool present."""
        from langchain_core.tools import tool as as_tool

        from deerflow.subagents import executor as executor_module
        from deerflow.tools.mcp_metadata import tag_mcp_tool

        SubagentExecutor = classes["SubagentExecutor"]

        monkeypatch.setattr(
            sys.modules["deerflow.skills.storage"],
            "get_or_new_skill_storage",
            lambda *, app_config=None: SimpleNamespace(load_skills=lambda *, enabled_only: []),
        )
        monkeypatch.setattr(executor_module, "get_app_config", lambda: SimpleNamespace(tool_search=SimpleNamespace(enabled=False)))

        @as_tool
        def mcp_calc(expression: str) -> str:
            "Evaluate arithmetic."
            return expression

        executor = SubagentExecutor(config=base_config, tools=[tag_mcp_tool(mcp_calc)], thread_id="test-thread")

        state, final_tools, deferred_setup = await executor._build_initial_state("Do the task")

        assert "tool_search" not in [t.name for t in final_tools]
        assert deferred_setup.deferred_names == frozenset()
        assert "<available-deferred-tools>" not in state["messages"][0].content

    @pytest.mark.anyio
    async def test_build_initial_state_deferral_respects_tool_policy_and_tool_search_is_infra(
        self,
        classes,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Adversarial-review follow-up (#3341): tool_search is appended AFTER the
        subagent tool-policy filter, mirroring the lead's intentional decision
        (test_tool_search_appended_after_policy_but_never_exposes_denied_tool).
        Lock the safe-by-construction property:

        - an MCP tool denied by ``disallowed_tools`` never enters the deferred
          catalog, so tool_search can never promote/expose it;
        - tool_search itself is infrastructure: naming it in ``disallowed_tools``
          does not remove it, because its catalog derives from the already-
          filtered list and carries no access the policy didn't already grant.
        """
        from langchain_core.tools import tool as as_tool

        from deerflow.subagents import executor as executor_module
        from deerflow.tools.mcp_metadata import tag_mcp_tool

        SubagentConfig = classes["SubagentConfig"]
        SubagentExecutor = classes["SubagentExecutor"]

        monkeypatch.setattr(
            sys.modules["deerflow.skills.storage"],
            "get_or_new_skill_storage",
            lambda *, app_config=None: SimpleNamespace(load_skills=lambda *, enabled_only: []),
        )
        monkeypatch.setattr(executor_module, "get_app_config", lambda: SimpleNamespace(tool_search=SimpleNamespace(enabled=True)))

        @as_tool
        def active_tool(x: str) -> str:
            "active"
            return x

        @as_tool
        def mcp_allowed(x: str) -> str:
            "allowed mcp tool"
            return x

        @as_tool
        def mcp_denied(x: str) -> str:
            "denied mcp tool"
            return x

        config = SubagentConfig(
            name="test-agent",
            description="Test agent",
            system_prompt="You are a test agent.",
            max_turns=10,
            timeout_seconds=60,
            disallowed_tools=["mcp_denied", "tool_search"],
        )
        executor = SubagentExecutor(
            config=config,
            tools=[active_tool, tag_mcp_tool(mcp_allowed), tag_mcp_tool(mcp_denied)],
            thread_id="test-thread",
        )

        _state, final_tools, deferred_setup = await executor._build_initial_state("Do the task")

        names = {t.name for t in final_tools}
        # The policy-denied MCP tool is gone and never reaches the catalog.
        assert "mcp_denied" not in names
        assert "mcp_denied" not in deferred_setup.deferred_names
        assert deferred_setup.deferred_names == frozenset({"mcp_allowed"})
        # tool_search is infra: present despite being named in disallowed_tools.
        assert "tool_search" in names

    def test_create_agent_threads_deferred_setup_to_middlewares(
        self,
        classes,
        base_config,
        monkeypatch: pytest.MonkeyPatch,
    ):
        """A deferred setup passed to _create_agent flows into the subagent
        middleware factory (so DeferredToolFilterMiddleware can attach)."""
        from deerflow.subagents import executor as executor_module
        from deerflow.tools.builtins.tool_search import DeferredToolSetup

        SubagentExecutor = classes["SubagentExecutor"]
        app_config = SimpleNamespace(models=[SimpleNamespace(name="default-model")])
        captured: dict[str, object] = {}

        def fake_build_subagent_runtime_middlewares(**kwargs):
            captured["middlewares"] = kwargs
            return [object()]

        monkeypatch.setattr(executor_module, "create_chat_model", lambda **kwargs: object())
        monkeypatch.setattr(executor_module, "create_agent", lambda **kwargs: object())
        monkeypatch.setitem(
            sys.modules,
            "deerflow.agents.middlewares.tool_error_handling_middleware",
            _module(
                "deerflow.agents.middlewares.tool_error_handling_middleware",
                build_subagent_runtime_middlewares=fake_build_subagent_runtime_middlewares,
            ),
        )

        deferred_setup = DeferredToolSetup(object(), frozenset({"mcp_calc"}), "hash123")
        executor = SubagentExecutor(config=base_config, tools=[], app_config=app_config, parent_model="parent-model")

        executor._create_agent(tools=[], deferred_setup=deferred_setup)

        assert captured["middlewares"]["deferred_setup"] is deferred_setup


# -----------------------------------------------------------------------------
# Async Execution Path Tests
# -----------------------------------------------------------------------------


class TestAsyncExecutionPath:
    """Test _aexecute() async execution path."""

    @pytest.mark.anyio
    async def test_observed_execution_keeps_values_result_and_token_callbacks(self, classes, base_config, mock_agent, msg):
        observer = MagicMock()
        captured = {}

        async def observed_stream(state, **kwargs):
            captured.update(kwargs)
            yield "messages", (msg.ai("partial", "msg-1"), {})
            yield "values", {"messages": [msg.ai("Complete expert result", "msg-1")]}

        mock_agent.astream = observed_stream
        executor = classes["SubagentExecutor"](config=base_config, tools=[], execution_observer=observer)
        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Query public documents")
        assert result.status == classes["SubagentStatus"].COMPLETED
        assert result.result == "Complete expert result"
        assert captured["stream_mode"] == ["values", "messages"]
        assert observer in captured["config"]["callbacks"]
        observer.trace.update.assert_called_once_with("task:" + result.task_id, status="running", persist=True)

    @pytest.mark.anyio
    async def test_aexecute_success(self, classes, base_config, mock_agent, msg):
        """Test successful async execution returns completed result."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        final_message = msg.ai("Task completed successfully", "msg-1")
        final_state = {
            "messages": [
                msg.human("Do something"),
                final_message,
            ]
        }
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
            trace_id="test-trace",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Do something")

        assert result.status == SubagentStatus.COMPLETED
        assert result.result == "Task completed successfully"
        assert result.error is None
        assert result.started_at is not None
        assert result.completed_at is not None

    @pytest.mark.anyio
    async def test_aexecute_collects_ai_messages(self, classes, base_config, mock_agent, msg):
        """Test that AI messages are collected during streaming."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        msg1 = msg.ai("First response", "msg-1")
        msg2 = msg.ai("Second response", "msg-2")

        chunk1 = {"messages": [msg.human("Task"), msg1]}
        chunk2 = {"messages": [msg.human("Task"), msg1, msg2]}

        mock_agent.astream = lambda *args, **kwargs: async_iterator([chunk1, chunk2])

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")

        assert result.status == SubagentStatus.COMPLETED
        assert len(result.ai_messages) == 2
        assert result.ai_messages[0]["id"] == "msg-1"
        assert result.ai_messages[1]["id"] == "msg-2"

    @pytest.mark.anyio
    async def test_aexecute_does_not_accept_loop_stop_as_completed(self, classes, base_config, mock_agent, msg):
        from langchain_core.messages import AIMessage

        mock_agent.astream = lambda *args, **kwargs: async_iterator([
            {"messages": [msg.human("Task"), AIMessage(content="Stopped after repeated calls", additional_kwargs={"loop_termination": True})]}
        ])
        executor = classes["SubagentExecutor"](config=base_config, tools=[], thread_id="test-thread")
        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")
        assert result.status == classes["SubagentStatus"].FAILED

    @pytest.mark.anyio
    async def test_aexecute_handles_duplicate_messages(self, classes, base_config, mock_agent, msg):
        """Test that duplicate AI messages are not added."""
        SubagentExecutor = classes["SubagentExecutor"]

        msg1 = msg.ai("Response", "msg-1")

        # Same message appears in multiple chunks
        chunk1 = {"messages": [msg.human("Task"), msg1]}
        chunk2 = {"messages": [msg.human("Task"), msg1]}

        mock_agent.astream = lambda *args, **kwargs: async_iterator([chunk1, chunk2])

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")

        assert len(result.ai_messages) == 1

    @pytest.mark.anyio
    async def test_aexecute_handles_list_content(self, classes, base_config, mock_agent, msg):
        """Test handling of list-type content in AIMessage."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        final_message = msg.ai([{"text": "Part 1"}, {"text": "Part 2"}])
        final_state = {
            "messages": [
                msg.human("Task"),
                final_message,
            ]
        }
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")

        assert result.status == SubagentStatus.COMPLETED
        assert "Part 1" in result.result
        assert "Part 2" in result.result

    @pytest.mark.anyio
    async def test_aexecute_handles_agent_exception(self, classes, base_config, mock_agent):
        """Test that exceptions during execution are caught and returned as FAILED."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        mock_agent.astream.side_effect = Exception("Agent error")

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")

        assert result.status == SubagentStatus.FAILED
        assert "Agent error" in result.error
        assert result.completed_at is not None

    @pytest.mark.anyio
    async def test_aexecute_no_final_state(self, classes, base_config, mock_agent):
        """Test handling when no final state is returned."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        mock_agent.astream = lambda *args, **kwargs: async_iterator([])

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")

        assert result.status == SubagentStatus.COMPLETED
        assert result.result == "No response generated"

    @pytest.mark.anyio
    async def test_aexecute_no_ai_message_in_state(self, classes, base_config, mock_agent, msg):
        """Test fallback when no AIMessage found in final state."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        final_state = {"messages": [msg.human("Task")]}
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")

        # Should fallback to string representation of last message
        assert result.status == SubagentStatus.COMPLETED
        assert "Task" in result.result

    @pytest.mark.anyio
    async def test_aexecute_passes_at_most_one_system_message_to_agent(
        self,
        classes,
        base_config,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path,
    ):
        """Regression: messages sent to agent.astream must contain at most one
        SystemMessage and it must be the first message.

        This catches any regression where system_prompt would be re-injected
        via create_agent() (e.g. system_prompt not passed as None) and appear
        as a second SystemMessage, which providers like vLLM and Xinference
        reject with "System message must be at the beginning."
        """
        from langchain_core.messages import AIMessage, SystemMessage

        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        # Set up a skill so both system_prompt AND skill content are present,
        # maximising the chance of catching a double-SystemMessage regression.
        skill_dir = tmp_path / "regression-skill"
        skill_dir.mkdir()
        (skill_dir / "SKILL.md").write_text("Skill instruction text", encoding="utf-8")

        monkeypatch.setattr(
            sys.modules["deerflow.skills.storage"],
            "get_or_new_skill_storage",
            lambda *, app_config=None: SimpleNamespace(load_skills=lambda *, enabled_only: [SimpleNamespace(name="regression-skill", skill_file=skill_dir / "SKILL.md", allowed_tools=None)]),
        )

        captured_states: list[dict] = []

        async def capturing_astream(state, **kwargs):
            captured_states.append(state)
            yield {"messages": [AIMessage(content="Done", id="msg-1")]}

        mock_agent = MagicMock()
        mock_agent.astream = capturing_astream

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Do something")

        assert result.status == SubagentStatus.COMPLETED
        assert len(captured_states) == 1, "astream should be called exactly once"
        initial_messages = captured_states[0]["messages"]

        system_messages = [m for m in initial_messages if isinstance(m, SystemMessage)]
        assert len(system_messages) <= 1, f"Expected at most 1 SystemMessage but got {len(system_messages)}: {system_messages}"
        if system_messages:
            assert initial_messages[0] is system_messages[0], "SystemMessage must be the first message in the conversation"
            # The consolidated SystemMessage must carry both the system_prompt
            # and all skill content; nothing should be split across two messages.
            assert base_config.system_prompt in system_messages[0].content
            assert "Skill instruction text" in system_messages[0].content


class TestSkillAllowedTools:
    @pytest.mark.anyio
    async def test_skill_allowed_tools_union_filters_agent_tools(self, classes, base_config, mock_agent, msg):
        SubagentExecutor = classes["SubagentExecutor"]

        final_state = {"messages": [msg.human("Task"), msg.ai("Done", "msg-1")]}
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])
        tools = [NamedTool("bash"), NamedTool("read_file"), NamedTool("web_search")]
        executor = SubagentExecutor(config=base_config, tools=tools, thread_id="test-thread")

        async def load_skills():
            return [_skill("a", ["bash"]), _skill("b", ["read_file"])]

        with patch.object(executor, "_load_skills", load_skills), patch.object(executor, "_create_agent", return_value=mock_agent) as create_agent_mock:
            await executor._aexecute("Task")

        create_agent_mock.assert_called_once()
        assert [tool.name for tool in create_agent_mock.call_args.args[0]] == ["bash", "read_file"]
        assert [tool.name for tool in executor.tools] == ["bash", "read_file", "web_search"]

    @pytest.mark.anyio
    async def test_all_missing_allowed_tools_preserves_legacy_allow_all(self, classes, base_config, mock_agent, msg):
        SubagentExecutor = classes["SubagentExecutor"]

        final_state = {"messages": [msg.human("Task"), msg.ai("Done", "msg-1")]}
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])
        tools = [NamedTool("bash"), NamedTool("read_file"), NamedTool("web_search")]
        executor = SubagentExecutor(config=base_config, tools=tools, thread_id="test-thread")

        async def load_skills():
            return [_skill("legacy-a", None), _skill("legacy-b", None)]

        with patch.object(executor, "_load_skills", load_skills), patch.object(executor, "_create_agent", return_value=mock_agent) as create_agent_mock:
            await executor._aexecute("Task")

        assert [tool.name for tool in create_agent_mock.call_args.args[0]] == ["bash", "read_file", "web_search"]
        assert [tool.name for tool in executor.tools] == ["bash", "read_file", "web_search"]

    @pytest.mark.anyio
    async def test_mixed_missing_allowed_tools_does_not_disable_explicit_restrictions(self, classes, base_config, mock_agent, msg):
        SubagentExecutor = classes["SubagentExecutor"]

        final_state = {"messages": [msg.human("Task"), msg.ai("Done", "msg-1")]}
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])
        tools = [NamedTool("bash"), NamedTool("read_file"), NamedTool("web_search")]
        executor = SubagentExecutor(config=base_config, tools=tools, thread_id="test-thread")

        async def load_skills():
            return [_skill("legacy", None), _skill("restricted", ["bash"])]

        with patch.object(executor, "_load_skills", load_skills), patch.object(executor, "_create_agent", return_value=mock_agent) as create_agent_mock:
            await executor._aexecute("Task")

        assert [tool.name for tool in create_agent_mock.call_args.args[0]] == ["bash"]
        assert [tool.name for tool in executor.tools] == ["bash", "read_file", "web_search"]

    @pytest.mark.anyio
    async def test_mixed_missing_allowed_tools_order_does_not_disable_explicit_restrictions(self, classes, base_config, mock_agent, msg):
        SubagentExecutor = classes["SubagentExecutor"]

        final_state = {"messages": [msg.human("Task"), msg.ai("Done", "msg-1")]}
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])
        tools = [NamedTool("bash"), NamedTool("read_file"), NamedTool("web_search")]
        executor = SubagentExecutor(config=base_config, tools=tools, thread_id="test-thread")

        async def load_skills():
            return [_skill("restricted", ["bash"]), _skill("legacy", None)]

        with patch.object(executor, "_load_skills", load_skills), patch.object(executor, "_create_agent", return_value=mock_agent) as create_agent_mock:
            await executor._aexecute("Task")

        assert [tool.name for tool in create_agent_mock.call_args.args[0]] == ["bash"]
        assert [tool.name for tool in executor.tools] == ["bash", "read_file", "web_search"]

    @pytest.mark.anyio
    async def test_empty_allowed_tools_contributes_no_tools(self, classes, base_config, mock_agent, msg, caplog):
        SubagentExecutor = classes["SubagentExecutor"]

        final_state = {"messages": [msg.human("Task"), msg.ai("Done", "msg-1")]}
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])
        tools = [NamedTool("bash"), NamedTool("read_file"), NamedTool("web_search")]
        executor = SubagentExecutor(config=base_config, tools=tools, thread_id="test-thread")

        async def load_skills():
            return [_skill("empty", []), _skill("reader", ["read_file"])]

        with patch.object(executor, "_load_skills", load_skills), patch.object(executor, "_create_agent", return_value=mock_agent) as create_agent_mock, caplog.at_level("INFO"):
            await executor._aexecute("Task")

        assert [tool.name for tool in create_agent_mock.call_args.args[0]] == ["read_file"]
        assert [tool.name for tool in executor.tools] == ["bash", "read_file", "web_search"]
        assert "declared empty allowed-tools" in caplog.text

    @pytest.mark.anyio
    async def test_skill_load_failure_fails_without_creating_agent(self, classes, base_config, mock_agent):
        SubagentExecutor = classes["SubagentExecutor"]
        executor = SubagentExecutor(config=base_config, tools=[NamedTool("bash")], thread_id="test-thread")

        async def load_skills():
            raise RuntimeError("skill storage unavailable")

        with patch.object(executor, "_load_skills", load_skills), patch.object(executor, "_create_agent", return_value=mock_agent) as create_agent_mock:
            result = await executor._aexecute("Task")

        assert result.status == classes["SubagentStatus"].FAILED
        assert result.error == "skill storage unavailable"
        create_agent_mock.assert_not_called()


# -----------------------------------------------------------------------------
# Sync Execution Path Tests
# -----------------------------------------------------------------------------


class TestSyncExecutionPath:
    """Test execute() synchronous execution path with asyncio.run()."""

    def test_execute_runs_async_in_event_loop(self, classes, base_config, mock_agent, msg):
        """Test that execute() runs _aexecute() in a new event loop via asyncio.run()."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        final_message = msg.ai("Sync result", "msg-1")
        final_state = {
            "messages": [
                msg.human("Task"),
                final_message,
            ]
        }
        mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = executor.execute("Task")

        assert result.status == SubagentStatus.COMPLETED
        assert result.result == "Sync result"

    def test_execute_in_thread_pool_context(self, classes, base_config, msg):
        """Test that execute() works correctly when called from a thread pool.

        This simulates the real-world usage where execute() is called from
        a worker thread outside the main event loop.
        """
        from concurrent.futures import ThreadPoolExecutor

        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        final_message = msg.ai("Thread pool result", "msg-1")
        final_state = {
            "messages": [
                msg.human("Task"),
                final_message,
            ]
        }

        def run_in_thread():
            mock_agent = MagicMock()
            mock_agent.astream = lambda *args, **kwargs: async_iterator([final_state])

            executor = SubagentExecutor(
                config=base_config,
                tools=[],
                thread_id="test-thread",
            )

            with patch.object(executor, "_create_agent", return_value=mock_agent):
                return executor.execute("Task")

        # Execute in thread pool to simulate sync execution outside the main loop.
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(run_in_thread)
            result = future.result(timeout=5)

        assert result.status == SubagentStatus.COMPLETED
        assert result.result == "Thread pool result"

    @pytest.mark.anyio
    async def test_execute_in_running_event_loop_calls_isolated_loop_directly(self, classes, base_config, mock_agent, msg):
        """Test that execute() calls the isolated-loop helper directly in a running loop."""
        from deerflow.runtime.user_context import (
            get_effective_user_id,
            reset_current_user,
            set_current_user,
        )

        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        caller_thread = threading.current_thread().name
        isolated_helper_threads = []
        execution_threads = []
        effective_user_ids = []
        final_state = {
            "messages": [
                msg.human("Task"),
                msg.ai("Async loop result", "msg-1"),
            ]
        }

        async def mock_astream(*args, **kwargs):
            execution_threads.append(threading.current_thread().name)
            effective_user_ids.append(get_effective_user_id())
            yield final_state

        mock_agent.astream = mock_astream

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        original_isolated_execute = executor._execute_in_isolated_loop

        def tracked_isolated_execute(task, result_holder=None):
            isolated_helper_threads.append(threading.current_thread().name)
            return original_isolated_execute(task, result_holder)

        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            with patch.object(executor, "_create_agent", return_value=mock_agent):
                with patch.object(executor, "_execute_in_isolated_loop", side_effect=tracked_isolated_execute) as isolated:
                    result = executor.execute("Task")
        finally:
            reset_current_user(token)

        assert isolated.call_count == 1
        assert isolated_helper_threads == [caller_thread]
        assert execution_threads
        assert execution_threads == ["subagent-persistent-loop"]
        assert effective_user_ids == ["alice"]
        assert result.status == SubagentStatus.COMPLETED
        assert result.result == "Async loop result"

    @pytest.mark.anyio
    async def test_execute_in_running_event_loop_reuses_persistent_isolated_loop(self, classes, base_config, mock_agent, msg):
        """Regression: repeated isolated executions should reuse one long-lived loop."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]
        execution_loops = []

        final_state = {
            "messages": [
                msg.human("Task"),
                msg.ai("Async loop result", "msg-1"),
            ]
        }

        async def mock_astream(*args, **kwargs):
            execution_loops.append(asyncio.get_running_loop())
            yield final_state

        mock_agent.astream = mock_astream

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            first = executor.execute("Task 1")
            second = executor.execute("Task 2")

        assert first.status == SubagentStatus.COMPLETED
        assert second.status == SubagentStatus.COMPLETED
        assert len(execution_loops) == 2
        assert execution_loops[0] is execution_loops[1]
        assert execution_loops[0].is_running()

    def test_execute_handles_asyncio_run_failure(self, classes, base_config):
        """Test handling when asyncio.run() itself fails."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_aexecute") as mock_aexecute:
            mock_aexecute.side_effect = Exception("Asyncio run error")

            result = executor.execute("Task")

        assert result.status == SubagentStatus.FAILED
        assert "Asyncio run error" in result.error
        assert result.completed_at is not None

    def test_execute_with_result_holder(self, classes, base_config, mock_agent, msg):
        """Test execute() updates provided result_holder in real-time."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        msg1 = msg.ai("Step 1", "msg-1")
        chunk1 = {"messages": [msg.human("Task"), msg1]}

        mock_agent.astream = lambda *args, **kwargs: async_iterator([chunk1])

        # Pre-create result holder (as done in execute_async)
        result_holder = SubagentResult(
            task_id="predefined-id",
            trace_id="test-trace",
            status=SubagentStatus.RUNNING,
            started_at=datetime.now(),
        )

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = executor.execute("Task", result_holder=result_holder)

        # Should be the same object
        assert result is result_holder
        assert result.task_id == "predefined-id"
        assert result.status == SubagentStatus.COMPLETED


# -----------------------------------------------------------------------------
# Async Tool Support Tests (MCP Tools)
# -----------------------------------------------------------------------------


class TestAsyncToolSupport:
    """Test that async-only tools (like MCP tools) work correctly."""

    @pytest.mark.anyio
    async def test_tool_result_capture_keeps_success_and_failure_separate(self, classes, base_config, msg):
        from langchain_core.messages import AIMessage, ToolMessage

        executor = classes["SubagentExecutor"](config=base_config, tools=[], thread_id="test-thread")
        mock_agent = MagicMock()

        async def mock_astream(*args, **kwargs):
            yield {"messages": [
                msg.human("Task"),
                AIMessage(content="", id="call-1", tool_calls=[{"id": "ok-1", "name": "web_fetch", "args": {}}]),
                ToolMessage(content='{"status":"blocked"}', tool_call_id="blocked-1"),
                ToolMessage(content='{"status":"ok"}', tool_call_id="ok-1"),
                msg.ai("Done", "final-1"),
            ]}

        mock_agent.astream = mock_astream
        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")

        assert result.status == classes["SubagentStatus"].COMPLETED
        assert any(message.get("tool_calls") for message in result.ai_messages)
        assert result.tool_results == [
            {"tool_call_id": "blocked-1", "succeeded": False},
            {"tool_call_id": "ok-1", "succeeded": True},
        ]

    @pytest.mark.anyio
    async def test_async_tool_called_in_astream(self, classes, base_config, msg):
        """Test that async tools are properly awaited in astream.

        This verifies the fix for: async MCP tools not being executed properly
        because they were being called synchronously.
        """
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        async_tool_calls = []

        async def mock_async_tool(*args, **kwargs):
            async_tool_calls.append("called")
            await asyncio.sleep(0.01)  # Simulate async work
            return {"result": "async tool result"}

        mock_agent = MagicMock()

        # Simulate agent that calls async tools during streaming
        async def mock_astream(*args, **kwargs):
            await mock_async_tool()
            yield {
                "messages": [
                    msg.human("Task"),
                    msg.ai("Done", "msg-1"),
                ]
            }

        mock_agent.astream = mock_astream

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task")

        assert len(async_tool_calls) == 1
        assert result.status == SubagentStatus.COMPLETED

    def test_sync_execute_with_async_tools(self, classes, base_config, msg):
        """Test that sync execute() properly runs async tools via asyncio.run()."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        async_tool_calls = []

        async def mock_async_tool():
            async_tool_calls.append("called")
            await asyncio.sleep(0.01)
            return {"result": "async result"}

        mock_agent = MagicMock()

        async def mock_astream(*args, **kwargs):
            await mock_async_tool()
            yield {
                "messages": [
                    msg.human("Task"),
                    msg.ai("Done", "msg-1"),
                ]
            }

        mock_agent.astream = mock_astream

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = executor.execute("Task")

        assert len(async_tool_calls) == 1
        assert result.status == SubagentStatus.COMPLETED


# -----------------------------------------------------------------------------
# Thread Safety Tests
# -----------------------------------------------------------------------------


class TestThreadSafety:
    """Test thread safety of executor operations."""

    @pytest.fixture
    def executor_module(self, _setup_executor_classes):
        """Import the executor module with real classes."""
        executor = importlib.import_module("deerflow.subagents.executor")

        return _patch_default_get_app_config(importlib.reload(executor))

    def test_multiple_executors_in_parallel(self, classes, base_config, msg):
        """Test multiple executors running in parallel via thread pool."""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        results = []

        def execute_task(task_id: int):
            def make_astream(*args, **kwargs):
                return async_iterator(
                    [
                        {
                            "messages": [
                                msg.human(f"Task {task_id}"),
                                msg.ai(f"Result {task_id}", f"msg-{task_id}"),
                            ]
                        }
                    ]
                )

            mock_agent = MagicMock()
            mock_agent.astream = make_astream

            executor = SubagentExecutor(
                config=base_config,
                tools=[],
                thread_id=f"thread-{task_id}",
            )

            with patch.object(executor, "_create_agent", return_value=mock_agent):
                return executor.execute(f"Task {task_id}")

        # Execute multiple tasks in parallel
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(execute_task, i) for i in range(5)]
            for future in as_completed(futures):
                results.append(future.result())

        assert len(results) == 5
        for result in results:
            assert result.status == SubagentStatus.COMPLETED
            assert "Result" in result.result

    def test_terminal_status_is_published_after_payload_fields(self, executor_module, monkeypatch):
        """Readers must not observe terminal status before terminal payload is complete."""
        SubagentResult = executor_module.SubagentResult
        SubagentStatus = executor_module.SubagentStatus

        now_entered = threading.Event()
        release_now = threading.Event()
        completed_at = datetime(2026, 5, 1, 12, 0, 0)
        writer_errors: list[BaseException] = []

        class BlockingDateTime:
            @staticmethod
            def now():
                now_entered.set()
                release_now.wait(timeout=5)
                return completed_at

        monkeypatch.setattr(executor_module, "datetime", BlockingDateTime)

        result = SubagentResult(
            task_id="test-terminal-publication-order",
            trace_id="test-trace",
            status=SubagentStatus.RUNNING,
        )
        token_usage_records = [
            {
                "source_run_id": "run-1",
                "caller": "subagent:test-agent",
                "input_tokens": 10,
                "output_tokens": 5,
                "total_tokens": 15,
            }
        ]

        def set_terminal():
            try:
                assert result.try_set_terminal(
                    SubagentStatus.COMPLETED,
                    result="done",
                    token_usage_records=token_usage_records,
                )
            except BaseException as exc:
                writer_errors.append(exc)

        writer = threading.Thread(target=set_terminal)
        writer.start()

        assert now_entered.wait(timeout=3), "try_set_terminal did not reach completed_at assignment"
        assert result.completed_at is None
        assert result.status == SubagentStatus.RUNNING
        assert result.token_usage_records == token_usage_records

        release_now.set()
        writer.join(timeout=3)

        assert not writer.is_alive(), "try_set_terminal did not finish"
        assert writer_errors == []
        assert result.completed_at == completed_at
        assert result.status == SubagentStatus.COMPLETED
        assert result.result == "done"
        assert result.token_usage_records == token_usage_records


# -----------------------------------------------------------------------------
# Cleanup Background Task Tests
# -----------------------------------------------------------------------------


class TestCleanupBackgroundTask:
    """Test cleanup_background_task function for race condition prevention."""

    @pytest.fixture
    def executor_module(self, _setup_executor_classes):
        """Import the executor module with real classes."""
        # Re-import to get the real module with cleanup_background_task
        executor = importlib.import_module("deerflow.subagents.executor")

        return _patch_default_get_app_config(importlib.reload(executor))

    def test_cleanup_removes_terminal_completed_task(self, executor_module, classes):
        """Test that cleanup removes a COMPLETED task."""
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        # Add a completed task
        task_id = "test-completed-task"
        result = SubagentResult(
            task_id=task_id,
            trace_id="test-trace",
            status=SubagentStatus.COMPLETED,
            result="done",
            completed_at=datetime.now(),
        )
        executor_module._background_tasks[task_id] = result

        # Cleanup should remove it
        executor_module.cleanup_background_task(task_id)

        assert task_id not in executor_module._background_tasks

    def test_cleanup_removes_terminal_failed_task(self, executor_module, classes):
        """Test that cleanup removes a FAILED task."""
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        task_id = "test-failed-task"
        result = SubagentResult(
            task_id=task_id,
            trace_id="test-trace",
            status=SubagentStatus.FAILED,
            error="error",
            completed_at=datetime.now(),
        )
        executor_module._background_tasks[task_id] = result

        executor_module.cleanup_background_task(task_id)

        assert task_id not in executor_module._background_tasks

    def test_cleanup_removes_terminal_timed_out_task(self, executor_module, classes):
        """Test that cleanup removes a TIMED_OUT task."""
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        task_id = "test-timedout-task"
        result = SubagentResult(
            task_id=task_id,
            trace_id="test-trace",
            status=SubagentStatus.TIMED_OUT,
            error="timeout",
            completed_at=datetime.now(),
        )
        executor_module._background_tasks[task_id] = result

        executor_module.cleanup_background_task(task_id)

        assert task_id not in executor_module._background_tasks

    def test_cleanup_skips_running_task(self, executor_module, classes):
        """Test that cleanup does NOT remove a RUNNING task.

        This prevents race conditions where task_tool calls cleanup
        while the background executor is still updating the task.
        """
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        task_id = "test-running-task"
        result = SubagentResult(
            task_id=task_id,
            trace_id="test-trace",
            status=SubagentStatus.RUNNING,
            started_at=datetime.now(),
        )
        executor_module._background_tasks[task_id] = result

        executor_module.cleanup_background_task(task_id)

        # Should still be present because it's RUNNING
        assert task_id in executor_module._background_tasks

    def test_cleanup_skips_pending_task(self, executor_module, classes):
        """Test that cleanup does NOT remove a PENDING task."""
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        task_id = "test-pending-task"
        result = SubagentResult(
            task_id=task_id,
            trace_id="test-trace",
            status=SubagentStatus.PENDING,
        )
        executor_module._background_tasks[task_id] = result

        executor_module.cleanup_background_task(task_id)

        assert task_id in executor_module._background_tasks

    def test_cleanup_handles_unknown_task_gracefully(self, executor_module):
        """Test that cleanup doesn't raise for unknown task IDs."""
        # Should not raise
        executor_module.cleanup_background_task("nonexistent-task")

    def test_cleanup_removes_task_with_completed_at_even_if_running(self, executor_module, classes):
        """Test that cleanup removes task if completed_at is set, even if status is RUNNING.

        This is a safety net: if completed_at is set, the task is considered done
        regardless of status.
        """
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        task_id = "test-completed-at-task"
        result = SubagentResult(
            task_id=task_id,
            trace_id="test-trace",
            status=SubagentStatus.RUNNING,  # Status not terminal
            completed_at=datetime.now(),  # But completed_at is set
        )
        executor_module._background_tasks[task_id] = result

        executor_module.cleanup_background_task(task_id)

        # Should be removed because completed_at is set
        assert task_id not in executor_module._background_tasks


# -----------------------------------------------------------------------------
# Cooperative Cancellation Tests
# -----------------------------------------------------------------------------


class TestCooperativeCancellation:
    """Test cooperative cancellation via cancel_event."""

    @pytest.fixture
    def executor_module(self, _setup_executor_classes):
        """Import the executor module with real classes."""
        executor = importlib.import_module("deerflow.subagents.executor")

        return _patch_default_get_app_config(importlib.reload(executor))

    @pytest.mark.anyio
    async def test_aexecute_cancelled_before_streaming(self, classes, base_config, mock_agent, msg):
        """Test that _aexecute returns CANCELLED when cancel_event is set before streaming."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        # The agent should never be called
        call_count = 0

        async def mock_astream(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            yield {"messages": [msg.human("Task"), msg.ai("Done", "msg-1")]}

        mock_agent.astream = mock_astream

        # Pre-create result holder with cancel_event already set
        result_holder = SubagentResult(
            task_id="cancel-before",
            trace_id="test-trace",
            status=SubagentStatus.RUNNING,
            started_at=datetime.now(),
        )
        result_holder.cancel_event.set()

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task", result_holder=result_holder)

        assert result.status == SubagentStatus.CANCELLED
        assert result.error == "Cancelled by user"
        assert result.completed_at is not None
        assert call_count == 0  # astream was never entered

    @pytest.mark.anyio
    async def test_aexecute_cancelled_mid_stream(self, classes, base_config, msg):
        """Test that _aexecute returns CANCELLED when cancel_event is set during streaming."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        cancel_event = threading.Event()

        async def mock_astream(*args, **kwargs):
            yield {"messages": [msg.human("Task"), msg.ai("Partial", "msg-1")]}
            # Simulate cancellation during streaming
            cancel_event.set()
            yield {"messages": [msg.human("Task"), msg.ai("Should not appear", "msg-2")]}

        mock_agent = MagicMock()
        mock_agent.astream = mock_astream

        result_holder = SubagentResult(
            task_id="cancel-mid",
            trace_id="test-trace",
            status=SubagentStatus.RUNNING,
            started_at=datetime.now(),
        )
        result_holder.cancel_event = cancel_event

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
        )

        with patch.object(executor, "_create_agent", return_value=mock_agent):
            result = await executor._aexecute("Task", result_holder=result_holder)

        assert result.status == SubagentStatus.CANCELLED
        assert result.error == "Cancelled by user"
        assert result.completed_at is not None

    def test_request_cancel_sets_event(self, executor_module, classes):
        """Test that request_cancel_background_task sets the cancel_event."""
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        task_id = "test-cancel-event"
        result = SubagentResult(
            task_id=task_id,
            trace_id="test-trace",
            status=SubagentStatus.RUNNING,
            started_at=datetime.now(),
        )
        executor_module._background_tasks[task_id] = result

        assert not result.cancel_event.is_set()

        executor_module.request_cancel_background_task(task_id)

        assert result.cancel_event.is_set()

    def test_request_cancel_nonexistent_task_is_noop(self, executor_module):
        """Test that requesting cancellation on a nonexistent task does not raise."""
        executor_module.request_cancel_background_task("nonexistent-task")

    @pytest.mark.parametrize("cancel_before_publish", [False, True])
    def test_queued_cancel_finishes_without_waiting_for_other_tasks(self, executor_module, base_config, cancel_before_publish):
        from concurrent.futures import ThreadPoolExecutor

        scheduler = ThreadPoolExecutor(max_workers=2)
        release = threading.Event()
        occupied = [threading.Event(), threading.Event()]

        def occupy(event):
            event.set()
            release.wait(timeout=3)

        for event in occupied:
            scheduler.submit(occupy, event)
        gate = executor_module._ProcessSubagentCapacityGate()
        executor = executor_module.SubagentExecutor(base_config, [], thread_id="queued-cancel")
        task_id = "queued-cancel"
        original_submit = scheduler.submit

        def submit(fn):
            future = original_submit(fn)
            if cancel_before_publish:
                executor_module.request_cancel_background_task(task_id)
            return future

        try:
            assert all(event.wait(timeout=1) for event in occupied)
            with (
                patch.object(executor_module, "_scheduler_pool", scheduler),
                patch.object(executor_module, "_process_capacity_gate", gate),
                patch.object(scheduler, "submit", side_effect=submit),
                patch.object(executor, "_aexecute", side_effect=AssertionError("Cancelled queued work must not execute")) as execute,
            ):
                assert executor.execute_async("Task", task_id=task_id) == task_id
                result = executor_module.get_background_task_result(task_id)
                executor_module.request_cancel_background_task(task_id)
                assert result.execution_finished.wait(timeout=0.1)
                assert result.status is executor_module.SubagentStatus.CANCELLED
                assert result.started_at is None
                assert result._scheduler_future.cancelled()
                completed_at = result.completed_at
                executor_module.request_cancel_background_task(task_id)
                assert result.completed_at == completed_at
                assert gate.active == 0
                execute.assert_not_called()
                executor_module.cleanup_background_task(task_id)
                assert executor_module.get_background_task_result(task_id) is None
                assert not release.is_set()
        finally:
            release.set()
            scheduler.shutdown(wait=True, cancel_futures=True)

    def test_cancel_after_scheduler_started_waits_for_its_cleanup(self, executor_module, base_config):
        from concurrent.futures import ThreadPoolExecutor

        scheduler = ThreadPoolExecutor(max_workers=1)
        gate = executor_module._ProcessSubagentCapacityGate()
        entered = threading.Event()
        release = threading.Event()
        original_started = gate.scheduler_started

        def started(result):
            original_started(result)
            entered.set()
            release.wait(timeout=3)

        executor = executor_module.SubagentExecutor(base_config, [], thread_id="starting-cancel")
        try:
            with (
                patch.object(executor_module, "_scheduler_pool", scheduler),
                patch.object(executor_module, "_process_capacity_gate", gate),
                patch.object(gate, "scheduler_started", side_effect=started),
                patch.object(executor, "_aexecute", side_effect=AssertionError("Cancelled work must not execute")) as execute,
            ):
                task_id = executor.execute_async("Task")
                result = executor_module.get_background_task_result(task_id)
                assert entered.wait(timeout=1)
                executor_module.request_cancel_background_task(task_id)
                executor_module.request_cancel_background_task(task_id)
                assert result._scheduler_future.running()
                assert not result.execution_finished.is_set()
                release.set()
                result._scheduler_future.result(timeout=1)
                assert result.execution_finished.is_set()
                assert result.status is executor_module.SubagentStatus.CANCELLED
                assert result.started_at is None
                assert gate.active == 0
                execute.assert_not_called()
                executor_module.cleanup_background_task(task_id)
        finally:
            release.set()
            scheduler.shutdown(wait=True, cancel_futures=True)

    def test_active_cancel_keeps_process_slot_until_async_cleanup(self, executor_module, base_config):
        from concurrent.futures import ThreadPoolExecutor

        scheduler = ThreadPoolExecutor(max_workers=1)
        gate = executor_module._ProcessSubagentCapacityGate()
        entered = threading.Event()
        cleaning = threading.Event()
        release = threading.Event()

        async def execute(task, result_holder=None):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                while not release.is_set():
                    await asyncio.sleep(0.005)

        executor = executor_module.SubagentExecutor(base_config, [], thread_id="active-cancel")
        try:
            with (
                patch.object(executor_module, "_scheduler_pool", scheduler),
                patch.object(executor_module, "_process_capacity_gate", gate),
                patch.object(executor, "_aexecute", side_effect=execute),
            ):
                task_id = executor.execute_async("Task")
                result = executor_module.get_background_task_result(task_id)
                assert entered.wait(timeout=1)
                executor_module.request_cancel_background_task(task_id)
                assert cleaning.wait(timeout=1)
                executor_module.request_cancel_background_task(task_id)
                assert result._scheduler_future.running()
                assert not result.execution_finished.is_set()
                assert gate.active == 1
                release.set()
                result._scheduler_future.result(timeout=1)
                assert result.execution_finished.is_set()
                assert result.status is executor_module.SubagentStatus.CANCELLED
                assert gate.active == 0
                executor_module.cleanup_background_task(task_id)
        finally:
            release.set()
            scheduler.shutdown(wait=True, cancel_futures=True)

    def test_execute_async_runs_without_calling_execute(self, executor_module, classes, base_config):
        """Regression: execute_async should not route through execute()/asyncio.run()."""
        import concurrent.futures

        SubagentExecutor = classes["SubagentExecutor"]
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        def run_inline(fn, *args, **kwargs):
            future = concurrent.futures.Future()
            try:
                future.set_result(fn(*args, **kwargs))
            except Exception as exc:
                future.set_exception(exc)
            return future

        async def fake_aexecute(task, result_holder=None):
            result = result_holder or SubagentResult(
                task_id="inline-task",
                trace_id="test-trace",
                status=SubagentStatus.RUNNING,
            )
            result.status = SubagentStatus.COMPLETED
            result.result = f"done: {task}"
            result.completed_at = datetime.now()
            return result

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
            trace_id="test-trace",
        )

        with (
            patch.object(executor_module._scheduler_pool, "submit", side_effect=run_inline),
            patch.object(executor, "_aexecute", side_effect=fake_aexecute),
            patch.object(executor, "execute", side_effect=AssertionError("execute() should not be called by execute_async")),
        ):
            task_id = executor.execute_async("Task")

        result = executor_module._background_tasks.get(task_id)
        assert result is not None
        assert result.status == SubagentStatus.COMPLETED
        assert result.result == "done: Task"
        assert result.error is None

    def test_execute_async_propagates_user_context_to_isolated_loop(self, executor_module, classes, base_config):
        """Regression: background subagent execution must keep request user context."""
        import concurrent.futures

        from deerflow.runtime.user_context import (
            get_effective_user_id,
            reset_current_user,
            set_current_user,
        )

        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        async def fake_aexecute(task, result_holder=None):
            result = result_holder
            result.status = SubagentStatus.COMPLETED
            result.result = get_effective_user_id()
            result.completed_at = datetime.now()
            return result

        executor = SubagentExecutor(
            config=base_config,
            tools=[],
            thread_id="test-thread",
            trace_id="test-trace",
        )

        scheduler = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        token = set_current_user(SimpleNamespace(id="alice"))
        try:
            with (
                patch.object(executor_module, "_scheduler_pool", scheduler),
                patch.object(executor, "_aexecute", side_effect=fake_aexecute),
                patch.object(executor, "execute", side_effect=AssertionError("execute() should not be called by execute_async")),
            ):
                task_id = executor.execute_async("Task")
                executor_module._scheduler_pool.shutdown(wait=True)
        finally:
            reset_current_user(token)
            scheduler.shutdown(wait=False, cancel_futures=True)

        result = executor_module._background_tasks.get(task_id)
        assert result is not None
        assert result.status == SubagentStatus.COMPLETED
        assert result.result == "alice"
        assert result.error is None

    def test_timeout_does_not_overwrite_cancelled(self, executor_module, classes, base_config, msg):
        """Test that the real timeout handler does not overwrite CANCELLED status.

        This exercises the actual execute_async → run_task → FuturesTimeoutError
        code path in executor.py.  We make execute() block so the timeout fires
        deterministically, pre-set the task to CANCELLED, and verify the RUNNING
        guard preserves it.  Uses threading.Event for synchronisation instead of
        wall-clock sleeps.
        """
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        short_config = classes["SubagentConfig"](
            name="test-agent",
            description="Test agent",
            system_prompt="You are a test agent.",
            max_turns=10,
            timeout_seconds=0.05,  # 50ms – just enough for the future to time out
        )

        # Synchronisation primitives
        execute_entered = threading.Event()  # signals that _aexecute() has started
        run_task_done = threading.Event()  # signals that run_task() has finished

        # A blocking _aexecute() replacement so we control the timing exactly.
        async def blocking_aexecute(task, result_holder=None):
            execute_entered.set()
            await asyncio.Event().wait()

        executor = SubagentExecutor(
            config=short_config,
            tools=[],
            thread_id="test-thread",
            trace_id="test-trace",
        )

        # Wrap _scheduler_pool.submit so we know when run_task finishes
        original_scheduler_submit = executor_module._scheduler_pool.submit

        def tracked_submit(fn, *args, **kwargs):
            def wrapper():
                try:
                    fn(*args, **kwargs)
                finally:
                    run_task_done.set()

            return original_scheduler_submit(wrapper)

        with patch.object(executor, "_aexecute", side_effect=blocking_aexecute), patch.object(executor_module._scheduler_pool, "submit", tracked_submit):
            task_id = executor.execute_async("Task")

            # Wait until _aexecute() is entered on the persistent loop.
            assert execute_entered.wait(timeout=3), "_aexecute() was never called"

            # Set CANCELLED on the result before the timeout handler runs.
            # The 50ms timeout will fire while execute() is blocked.
            with executor_module._background_tasks_lock:
                executor_module._background_tasks[task_id].status = SubagentStatus.CANCELLED
                executor_module._background_tasks[task_id].error = "Cancelled by user"
                executor_module._background_tasks[task_id].completed_at = datetime.now()

            # Wait for run_task to finish — the FuturesTimeoutError handler has
            # now executed and (should have) left CANCELLED intact.
            assert run_task_done.wait(timeout=5), "run_task() did not finish"

        result = executor_module._background_tasks.get(task_id)
        assert result is not None
        # The RUNNING guard in the FuturesTimeoutError handler must have
        # preserved CANCELLED instead of overwriting with TIMED_OUT.
        assert result.status.value == SubagentStatus.CANCELLED.value
        assert result.error == "Cancelled by user"
        assert result.completed_at is not None

    def test_late_completion_after_timeout_does_not_overwrite_timed_out(self, executor_module, classes, msg):
        """Late completion from the execution worker must not overwrite TIMED_OUT."""
        SubagentExecutor = classes["SubagentExecutor"]
        SubagentStatus = classes["SubagentStatus"]

        short_config = classes["SubagentConfig"](
            name="test-agent",
            description="Test agent",
            system_prompt="You are a test agent.",
            max_turns=10,
            timeout_seconds=0.05,
        )

        first_chunk_seen = threading.Event()
        finish_stream = threading.Event()
        execution_done = threading.Event()

        async def mock_astream(*args, **kwargs):
            yield {"messages": [msg.human("Task"), msg.ai("late completion", "msg-late")]}
            first_chunk_seen.set()
            deadline = asyncio.get_running_loop().time() + 5
            while not finish_stream.is_set():
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(0.001)

        mock_agent = MagicMock()
        mock_agent.astream = mock_astream

        executor = SubagentExecutor(
            config=short_config,
            tools=[],
            thread_id="test-thread",
            trace_id="test-trace",
        )
        original_aexecute = executor._aexecute

        async def tracked_aexecute(task, result_holder=None):
            try:
                return await original_aexecute(task, result_holder)
            finally:
                execution_done.set()

        with patch.object(executor, "_create_agent", return_value=mock_agent), patch.object(executor, "_aexecute", tracked_aexecute):
            task_id = executor.execute_async("Task")
            assert first_chunk_seen.wait(timeout=3), "stream did not yield initial chunk"

            result = executor_module._background_tasks[task_id]
            assert result.cancel_event.wait(timeout=3), "timeout handler did not request cancellation"
            assert result.status.value == SubagentStatus.TIMED_OUT.value
            timed_out_error = result.error
            timed_out_completed_at = result.completed_at

            finish_stream.set()
            assert execution_done.wait(timeout=3), "execution worker did not finish"

        result = executor_module._background_tasks.get(task_id)
        assert result is not None
        assert result.status.value == SubagentStatus.TIMED_OUT.value
        assert result.result is None
        assert result.error == timed_out_error
        assert result.completed_at == timed_out_completed_at

    def test_cleanup_removes_cancelled_task(self, executor_module, classes):
        """Test that cleanup removes a CANCELLED task (terminal state)."""
        SubagentResult = classes["SubagentResult"]
        SubagentStatus = classes["SubagentStatus"]

        task_id = "test-cancelled-cleanup"
        result = SubagentResult(
            task_id=task_id,
            trace_id="test-trace",
            status=SubagentStatus.CANCELLED,
            error="Cancelled by user",
            completed_at=datetime.now(),
        )
        executor_module._background_tasks[task_id] = result

        executor_module.cleanup_background_task(task_id)

        assert task_id not in executor_module._background_tasks
