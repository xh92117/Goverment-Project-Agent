import importlib.util
from pathlib import Path


def _load_script_module(relative_path: str, module_name: str):
    repo_root = Path(__file__).resolve().parents[2]
    script_path = repo_root / relative_path
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _assert_hermetic_env(monkeypatch, module, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    cfg = home / "config.yaml"
    extensions = home / "extensions_config.json"
    for key in (
        "PYTHON_DOTENV_DISABLED",
        "AGENT_BASE_PROJECT_ROOT",
        "NDT_AGENT_HOME",
        "AGENT_BASE_HOME",
        "AGENT_BASE_HOST_BASE_DIR",
        "AGENT_BASE_DB_PATH",
        "AGENT_BASE_CONFIG_PATH",
        "AGENT_BASE_EXTENSIONS_CONFIG_PATH",
        "AGENT_BASE_SKILLS_PATH",
        "AGENT_BASE_KNOWLEDGE_ROOT",
        "NDT_WORKSPACE_ROOT",
        "NDT_DRAFTS_ROOT",
        "NDT_PROJECTS_ROOT",
        "NDT_LOG_ROOT",
        "NDT_SOFTWARE_RUNTIME_ROOT",
        "AGENT_BASE_SETTINGS_ENV_PATH",
        "DEER_FLOW_PROJECT_ROOT",
        "GP_AGENT_HOME",
        "DEER_FLOW_HOME",
        "DEER_FLOW_HOST_BASE_DIR",
        "DEER_FLOW_DB_PATH",
        "DEER_FLOW_CONFIG_PATH",
        "DEER_FLOW_EXTENSIONS_CONFIG_PATH",
        "DEER_FLOW_SKILLS_PATH",
        "DEER_FLOW_KNOWLEDGE_ROOT",
        "GOVERNMENT_PROJECT_WORKSPACE_ROOT",
        "GOVERNMENT_PROJECT_DRAFTS_ROOT",
        "GOVERNMENT_PROJECT_PROJECTS_ROOT",
        "GOVERNMENT_PROJECT_LOG_ROOT",
    ):
        monkeypatch.setenv(key, str(tmp_path / "outer-value"))
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "0")

    module._set_hermetic_agent_base_env(
        home=home,
        config_path=cfg,
        extensions_config_path=extensions,
    )

    assert module.os.environ["AGENT_BASE_HOME"] == str(home)
    assert module.os.environ["AGENT_BASE_CONFIG_PATH"] == str(cfg)
    assert module.os.environ["AGENT_BASE_EXTENSIONS_CONFIG_PATH"] == str(extensions)
    assert module.os.environ["DEER_FLOW_HOME"] == str(home)
    assert module.os.environ["DEER_FLOW_CONFIG_PATH"] == str(cfg)
    assert module.os.environ["DEER_FLOW_EXTENSIONS_CONFIG_PATH"] == str(extensions)

    from dotenv import load_dotenv

    from app.ndt.software_runtime import runtime_directory
    from deerflow.config.database_config import DatabaseConfig
    from deerflow.config.paths import Paths
    from deerflow.config.runtime_paths import project_root, runtime_home
    from deerflow.config.settings_env import load_settings_env
    from deerflow.config.skills_config import SkillsConfig
    from deerflow.workspace_paths import resolve_workspace_paths

    assert project_root() == Path(__file__).resolve().parents[2]
    assert runtime_home() == home
    assert Paths().host_base_dir == home
    assert DatabaseConfig(backend="sqlite").sqlite_path == str(home / "db" / "agent_base.db")
    assert SkillsConfig().get_skills_path() == home / "skills"
    workspace = resolve_workspace_paths()
    for path in (
        workspace.ndt_agent_home,
        workspace.runtime_home,
        workspace.host_base_dir,
        workspace.workspace_root,
        workspace.knowledge_root,
        workspace.drafts_root,
        workspace.projects_root,
        workspace.logs_root,
        workspace.db_path,
        runtime_directory("windows"),
        runtime_directory("linux"),
    ):
        assert path.is_relative_to(home), path

    # A configured outer settings file must never be opened, and dotenv must
    # remain disabled even if the calling shell explicitly enabled it.
    assert "AGENT_BASE_SETTINGS_ENV_PATH" not in module.os.environ
    load_settings_env()
    monkeypatch.delenv("NDT_REPLAY_OUTER_DOTENV_SENTINEL", raising=False)
    dotenv_path = tmp_path / "outer.env"
    dotenv_path.write_text("NDT_REPLAY_OUTER_DOTENV_SENTINEL=outer\n", encoding="utf-8")
    assert not load_dotenv(dotenv_path)
    assert "NDT_REPLAY_OUTER_DOTENV_SENTINEL" not in module.os.environ


def test_record_gateway_sets_agent_base_env_and_legacy_aliases(monkeypatch, tmp_path):
    module = _load_script_module("backend/scripts/record_gateway.py", "_record_gateway_env_test")

    _assert_hermetic_env(monkeypatch, module, tmp_path)


def test_replay_gateway_sets_agent_base_env_and_legacy_aliases(monkeypatch, tmp_path):
    module = _load_script_module("backend/scripts/run_replay_gateway.py", "_run_replay_gateway_env_test")

    _assert_hermetic_env(monkeypatch, module, tmp_path)


def test_record_gateway_prefers_agent_base_record_out(monkeypatch, tmp_path):
    module = _load_script_module("backend/scripts/record_gateway.py", "_record_gateway_record_out_test")
    monkeypatch.setenv("AGENT_BASE_RECORD_OUT", str(tmp_path / "agent-base.jsonl"))
    monkeypatch.setenv("DEERFLOW_RECORD_OUT", str(tmp_path / "legacy.jsonl"))

    assert module._resolve_record_out() == str(tmp_path / "agent-base.jsonl")


def test_record_gateway_falls_back_to_legacy_record_out(monkeypatch, tmp_path):
    module = _load_script_module("backend/scripts/record_gateway.py", "_record_gateway_legacy_record_out_test")
    monkeypatch.delenv("AGENT_BASE_RECORD_OUT", raising=False)
    monkeypatch.setenv("DEERFLOW_RECORD_OUT", str(tmp_path / "legacy.jsonl"))

    assert module._resolve_record_out() == str(tmp_path / "legacy.jsonl")


def test_replay_gateway_seed_flag_accepts_agent_base_name(monkeypatch):
    module = _load_script_module("backend/scripts/run_replay_gateway.py", "_run_replay_gateway_seed_test")
    monkeypatch.setenv("AGENT_BASE_ENABLE_TEST_SEED", "1")
    monkeypatch.delenv("DEERFLOW_ENABLE_TEST_SEED", raising=False)

    assert module._is_test_seed_enabled() is True


def test_replay_gateway_seed_flag_accepts_legacy_name(monkeypatch):
    module = _load_script_module("backend/scripts/run_replay_gateway.py", "_run_replay_gateway_legacy_seed_test")
    monkeypatch.delenv("AGENT_BASE_ENABLE_TEST_SEED", raising=False)
    monkeypatch.setenv("DEERFLOW_ENABLE_TEST_SEED", "1")

    assert module._is_test_seed_enabled() is True
