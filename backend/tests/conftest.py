"""Test configuration for the backend test suite.

Sets up sys.path and pre-mocks modules that would cause circular import
issues when unit-testing lightweight config/registry code in isolation.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# Unit tests default to the shipped offline config, not a developer's credentials
# or root .env. The baseline runner and explicitly configured runs take precedence.
os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")
os.environ["PYTHONIOENCODING"] = "utf-8"
os.environ["PYTHONUTF8"] = "1"
if os.name == "nt":
    git_shell = Path("C:/Program Files/Git/usr/bin")
    if (git_shell / "sh.exe").is_file():
        os.environ["PATH"] = str(git_shell) + os.pathsep + os.environ["PATH"]
# Establish isolation before importing modules that install log handlers or
# materialize agent templates. Never use a developer's account data in tests.
_test_state = tempfile.TemporaryDirectory(prefix="ndt-pytest-", ignore_cleanup_errors=True)
os.environ["AGENT_BASE_HOME"] = str(Path(_test_state.name) / "runtime")
os.environ["NDT_AGENT_HOME"] = _test_state.name
os.environ["NDT_SOFTWARE_RUNTIME_ROOT"] = str(Path(_test_state.name) / "instrument-sdks")
os.environ["AGENT_BASE_DB_PATH"] = str(Path(_test_state.name) / "runtime/data/test.db")
os.environ["AGENT_BASE_KNOWLEDGE_ROOT"] = str(Path(_test_state.name) / "knowledge")
os.environ["AGENT_BASE_EXTENSIONS_CONFIG_PATH"] = str(Path(_test_state.name) / "extensions_config.json")
(Path(_test_state.name) / "extensions_config.json").write_text('{"mcpServers": {}, "skills": {}}', encoding="utf-8")
if not (os.getenv("AGENT_BASE_CONFIG_PATH") or os.getenv("DEER_FLOW_CONFIG_PATH")):
    os.environ["AGENT_BASE_CONFIG_PATH"] = str(Path(__file__).resolve().parents[2] / "configs/ndt-baseline.example.yaml")

# Make 'app' and 'deerflow' importable from any working directory
sys.path.insert(0, str(Path(__file__).parent.parent))
sys.path.insert(0, str(Path(__file__).parent.parent / "packages" / "harness"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

# Child-process tests need the same import roots as the parent test process.
_test_root = Path(__file__).resolve().parents[2]
os.environ["PYTHONPATH"] = os.pathsep.join([str(_test_root / "backend"), str(_test_root / "backend/packages/harness"), os.environ.get("PYTHONPATH", "")])

# Legacy unit suites isolate executor imports with a stub. Production cold imports
# are covered in fresh processes by test_ndt_debug_fixes.py; scheduler tests
# explicitly load the real implementation.
_executor_mock = MagicMock()
_executor_mock.SubagentExecutor = MagicMock
_executor_mock.SubagentResult = MagicMock
_executor_mock.SubagentStatus = MagicMock
_executor_mock.MAX_CONCURRENT_SUBAGENTS = 3
_executor_mock.get_background_task_result = MagicMock()

sys.modules["deerflow.subagents.executor"] = _executor_mock


@pytest.fixture()
def provisioner_module():
    """Load docker/provisioner/app.py as an importable test module.

    Shared by test_provisioner_kubeconfig and test_provisioner_pvc_volumes so
    that any change to the provisioner entry-point path or module name only
    needs to be updated in one place.
    """
    repo_root = Path(__file__).resolve().parents[2]
    module_path = repo_root / "docker" / "provisioner" / "app.py"
    spec = importlib.util.spec_from_file_location("provisioner_app_test", module_path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Auto-set user context for every test unless marked no_auto_user
# ---------------------------------------------------------------------------
#
# Repository methods read ``user_id`` from a contextvar by default
# (see ``deerflow.runtime.user_context``). Without this fixture, every
# pre-existing persistence test would raise RuntimeError because the
# contextvar is unset. The fixture sets a default test user on every
# test; tests that explicitly want to verify behaviour *without* a user
# context should mark themselves ``@pytest.mark.no_auto_user``.


@pytest.fixture(autouse=True)
def _reset_gateway_config_cache(monkeypatch):
    from app.gateway import config
    monkeypatch.setattr(config, "_gateway_config", None)


@pytest.fixture(autouse=True)
def _reset_skill_storage_singleton():
    """Reset the SkillStorage singleton between tests to prevent cross-test contamination."""
    try:
        from deerflow.skills.storage import reset_skill_storage
    except ImportError:
        yield
        return
    reset_skill_storage()
    try:
        yield
    finally:
        reset_skill_storage()


@pytest.fixture(autouse=True)
def _restore_title_config_singleton():
    """Reset ``_title_config`` to its pristine default after every test.

    ``AppConfig.from_file()`` writes the on-disk ``title`` block into the
    module-level singleton (``config/app_config.py`` calls
    ``load_title_config_from_dict``). Any test that loads the real
    ``config.yaml`` therefore leaves the singleton in a state that
    ``test_title_middleware_core_logic.py`` does not expect; that suite
    relies on the pristine ``TitleConfig()`` default (``enabled=True``).
    We restore the default after every test so test files stay
    independent regardless of order.
    """
    try:
        from deerflow.config.title_config import reset_title_config
    except ImportError:
        yield
        return

    try:
        yield
    finally:
        reset_title_config()


@pytest.fixture(autouse=True)
def _auto_user_context(request):
    """Inject a default ``test-user-autouse`` into the contextvar.

    Opt-out via ``@pytest.mark.no_auto_user``. Uses lazy import so that
    tests which don't touch the persistence layer never pay the cost
    of importing runtime.user_context.
    """
    if request.node.get_closest_marker("no_auto_user"):
        yield
        return

    try:
        from deerflow.runtime.user_context import (
            reset_current_user,
            set_current_user,
        )
    except ImportError:
        yield
        return

    user = SimpleNamespace(id="test-user-autouse", email="test@local")
    token = set_current_user(user)
    try:
        yield
    finally:
        reset_current_user(token)
