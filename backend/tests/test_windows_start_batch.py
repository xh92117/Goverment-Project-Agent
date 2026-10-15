from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
REPO_ROOT = Path(__file__).resolve().parents[2]
START_BATCH_PATH = REPO_ROOT / "start.bat"
START_SCRIPT_PATH = REPO_ROOT / "start_web_agent.py"


def test_admin_bootstrap_token_is_persisted_without_logging_the_secret(tmp_path, capsys) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_web_agent_bootstrap", START_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime = tmp_path / "runtime"
    env = {"AGENT_BASE_HOME": str(runtime)}

    token = module.load_admin_bootstrap_token(env)

    assert len(token) >= 32
    assert (runtime / ".admin-bootstrap-token").read_text(encoding="utf-8").strip() == token
    assert module.load_admin_bootstrap_token(env) == token
    assert token not in capsys.readouterr().out
    assert "ADMIN_BOOTSTRAP_TOKEN" not in env


def test_explicit_admin_bootstrap_token_does_not_create_a_file(tmp_path) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_web_agent_explicit_bootstrap", START_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = {"AGENT_BASE_HOME": str(tmp_path / "runtime"), "ADMIN_BOOTSTRAP_TOKEN": "explicit-deployment-token"}

    assert module.load_admin_bootstrap_token(env) == "explicit-deployment-token"
    assert not (tmp_path / "runtime").exists()


def test_empty_admin_bootstrap_token_file_fails_closed(tmp_path) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_web_agent_empty_bootstrap", START_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    secret_path = tmp_path / ".admin-bootstrap-token"
    secret_path.touch()

    with pytest.raises(SystemExit, match="initialization secret is empty"):
        module.load_admin_bootstrap_token({"AGENT_BASE_HOME": str(tmp_path)})
    assert secret_path.read_text(encoding="utf-8") == ""


def test_internal_auth_token_is_stable_outside_source_without_logging(tmp_path, capsys) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_internal_secret", START_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime = tmp_path / "runtime"
    env = {"AGENT_BASE_HOME": str(runtime)}

    token = module.load_internal_auth_token(env)

    assert len(token) >= 32
    assert (runtime / ".internal-auth-token").read_text(encoding="utf-8").strip() == token
    assert module.load_internal_auth_token(env) == token
    assert token not in capsys.readouterr().out
    assert "AGENT_BASE_INTERNAL_AUTH_TOKEN" not in env


@pytest.mark.parametrize("explicit", [
    {"AGENT_BASE_INTERNAL_AUTH_TOKEN": "explicit-secret"},
    {"DEER_FLOW_INTERNAL_AUTH_TOKEN": "explicit-secret"},
    {"AGENT_BASE_INTERNAL_AUTH_TOKEN": "explicit-secret", "DEER_FLOW_INTERNAL_AUTH_TOKEN": "other-secret"},
])
def test_explicit_internal_secret_keeps_precedence_without_creating_file(tmp_path, explicit) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_explicit_internal_secret", START_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime = tmp_path / "runtime"

    assert module.load_internal_auth_token({"AGENT_BASE_HOME": str(runtime), **explicit}) == "explicit-secret"
    assert not runtime.exists()


@pytest.mark.parametrize("invalid_source", ["file", "canonical", "legacy"])
def test_blank_internal_secret_fails_before_any_gateway_starts(tmp_path, invalid_source) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_blank_internal_secret", START_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = {"AGENT_BASE_HOME": str(tmp_path)}
    if invalid_source == "file":
        (tmp_path / ".internal-auth-token").write_text(" \n", encoding="utf-8")
    elif invalid_source == "canonical":
        env.update(AGENT_BASE_INTERNAL_AUTH_TOKEN=" \t", DEER_FLOW_INTERNAL_AUTH_TOKEN="valid-legacy-secret")
    else:
        env["DEER_FLOW_INTERNAL_AUTH_TOKEN"] = " \t"

    with pytest.raises(SystemExit, match="empty|blank"):
        module.load_internal_auth_token(env)


def test_native_launcher_passes_internal_secret_only_to_backend(monkeypatch, tmp_path) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_child_internal_secret", START_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    env = {
        "AGENT_BASE_HOME": str(tmp_path / "runtime"),
        "NDT_LOG_ROOT": str(tmp_path / "logs"),
        "DEER_FLOW_INTERNAL_AUTH_TOKEN": "legacy-native-secret",
        "ADMIN_BOOTSTRAP_TOKEN": "native-bootstrap-secret",
    }
    captured = {}

    def capture_process(name, _command, _cwd, child_env, _log_dir):
        captured[name] = child_env
        if name == "frontend":
            raise KeyboardInterrupt
        return object()

    monkeypatch.setattr(module, "configure_console_encoding", lambda: None)
    monkeypatch.setattr(module, "parse_args", lambda: SimpleNamespace(host="127.0.0.1", backend_port=10086, frontend_port=9527, reload=False, node="node", backend_timeout=1))
    monkeypatch.setattr(module, "ensure_file", lambda *_args: None)
    monkeypatch.setattr(module, "is_port_open", lambda *_args: False)
    monkeypatch.setattr(module, "stop_existing_next_dev", lambda *_args: None)
    monkeypatch.setattr(module.time, "sleep", lambda *_args: None)
    monkeypatch.setattr(module, "build_env", lambda _args: env)
    monkeypatch.setattr(module, "start_process", capture_process)
    monkeypatch.setattr(module, "wait_for_port", lambda *_args: True)
    monkeypatch.setattr(module, "terminate", lambda *_args: None)

    assert module.main() == 0
    assert captured["backend"]["AGENT_BASE_INTERNAL_AUTH_TOKEN"] == "legacy-native-secret"
    for secret_name in ("ADMIN_BOOTSTRAP_TOKEN", "AGENT_BASE_INTERNAL_AUTH_TOKEN", "DEER_FLOW_INTERNAL_AUTH_TOKEN"):
        assert secret_name not in captured["frontend"]


def _batch_text() -> str:
    return START_BATCH_PATH.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_start_batch_checks_before_installing_and_launching() -> None:
    batch = _batch_text()

    assert 'cd /d "%~dp0"' in batch
    assert "call :check_project_dependencies" in batch
    assert "call :install_project_dependencies" in batch
    assert "uv sync --locked --link-mode copy" in batch
    assert "pnpm install --frozen-lockfile --reporter=append-only" in batch
    assert '".venv\\Scripts\\python.exe" "start_web_agent.py" %*' in batch
    assert "--force" not in batch


def test_start_batch_validates_backend_frontend_and_dependency_state() -> None:
    batch = _batch_text()

    assert "from PIL import Image" in batch
    assert "from app.gateway.app import app" in batch
    assert "frontend\\node_modules\\next\\dist\\bin\\next" in batch
    assert "backend\\uv.lock" in batch
    assert "frontend\\pnpm-lock.yaml" in batch
    assert "frontend\\package.json" in batch


def test_default_user_root_uses_the_active_user_home(monkeypatch, tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_web_agent", START_SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    monkeypatch.setattr(module.Path, "home", classmethod(lambda _cls: tmp_path))

    assert module.default_user_root() == tmp_path / "NDT Agent"


def test_start_environment_derives_all_paths_from_ndt_agent_home(monkeypatch, tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_web_agent_env", START_SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "custom-ndt-agent"
    monkeypatch.setattr(module.os, "environ", {})
    monkeypatch.setattr(module, "load_dotenv", lambda env: env.update({"NDT_AGENT_HOME": str(root)}))

    env = module.build_env(
        SimpleNamespace(
            log_dir=None,
            host="127.0.0.1",
            backend_port=10086,
            frontend_port=9527,
            network_proxy="",
        )
    )

    assert env["AGENT_BASE_HOME"] == str(root / ".agent-base")
    assert env["NDT_WORKSPACE_ROOT"] == str(root / "workspace")
    assert env["AGENT_BASE_KNOWLEDGE_ROOT"] == str(root / "workspace" / "knowledge_base")
    assert env["NDT_DRAFTS_ROOT"] == str(root / "workspace" / "proposal_drafts")
    assert env["NDT_PROJECTS_ROOT"] == str(root / "workspace" / "projects")
    assert env["NDT_LOG_ROOT"] == str(root / "logs")


def test_start_defaults_to_opening_browser(monkeypatch) -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_web_agent_browser_args", START_SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.sys, "argv", [str(START_SCRIPT_PATH)])

    args = module.parse_args()

    assert args.no_open_browser is False


def test_open_default_browser_uses_system_browser() -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_web_agent_browser", START_SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    with patch.object(module.webbrowser, "open", return_value=True) as browser_open:
        assert module.open_default_browser("http://127.0.0.1:9527") is True

    browser_open.assert_called_once_with("http://127.0.0.1:9527", new=2, autoraise=True)


def test_warmup_covers_all_primary_frontend_modules() -> None:
    spec = importlib.util.spec_from_file_location("ndt_start_web_agent_warmup", START_SCRIPT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    args = SimpleNamespace(host="127.0.0.1", frontend_port=9527, backend_port=10086, warmup_timeout=45.0)

    warmed: list[str] = []
    with (
        patch.object(module, "first_project_and_thread", return_value=(None, None)),
        patch.object(module, "request_page", side_effect=lambda url, **_kwargs: warmed.append(url)),
    ):
        module.warm_frontend_routes(args)

    assert warmed == [
        "http://127.0.0.1:9527/login",
        "http://127.0.0.1:9527/setup",
        "http://127.0.0.1:9527/workspace/projects",
        "http://127.0.0.1:9527/workspace/knowledge",
        "http://127.0.0.1:9527/workspace/drafts",
        "http://127.0.0.1:9527/workspace/settings",
        "http://127.0.0.1:9527/workspace/chat",
        "http://127.0.0.1:9527/workspace/ndt",
    ]
