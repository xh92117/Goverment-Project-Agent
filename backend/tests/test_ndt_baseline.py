"""The baseline runner must not inherit customer configuration or credentials."""

import json
from pathlib import Path

import yaml
from ndt_baseline import isolated_environment


def test_baseline_uses_disposable_state_and_drops_business_environment(tmp_path, monkeypatch):
    for name in ("OPENAI_API_KEY", "BETTER_AUTH_SECRET", "AGENT_BASE_CONFIG_PATH", "AGENT_BASE_HOME", "NDT_AGENT_HOME", "GP_AGENT_HOME", "MINERU_API_TOKEN", "NDT_NETWORK_PROXY"):
        monkeypatch.setenv(name, "customer-value-must-not-be-used")
    proxies = {name: "http://127.0.0.1:12345" for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")}
    proxies["NO_PROXY"] = "localhost,127.0.0.1"
    for name, value in proxies.items():
        monkeypatch.setenv(name, value)
    env = isolated_environment(tmp_path)
    assert "customer-value-must-not-be-used" not in env.values()
    assert all(env[name] == value for name, value in proxies.items())
    assert env["PYTHON_DOTENV_DISABLED"] == "1"
    for name in ("AGENT_BASE_HOME", "AGENT_BASE_CONFIG_PATH", "AGENT_BASE_EXTENSIONS_CONFIG_PATH", "AGENT_BASE_KNOWLEDGE_ROOT"):
        assert Path(env[name]).is_relative_to(tmp_path)
    config = yaml.safe_load(Path(env["AGENT_BASE_CONFIG_PATH"]).read_text(encoding="utf-8"))
    assert config["models"] == config["tools"] == []
    assert config["sandbox"]["allow_host_bash"] is False
    extensions = json.loads(Path(env["AGENT_BASE_EXTENSIONS_CONFIG_PATH"]).read_text(encoding="utf-8"))
    assert extensions["mcpServers"] == {}


def test_canonical_ndt_templates_are_loadable_without_credentials():
    from deerflow.config.app_config import AppConfig
    from deerflow.config.extensions_config import ExtensionsConfig

    root = Path(__file__).resolve().parents[2]
    config = AppConfig.model_validate(yaml.safe_load((root / "config.example.yaml").read_text(encoding="utf-8")))
    assert config.models == []
    assert config.database.backend == "sqlite"
    assert config.memory.enabled and config.memory.injection_enabled
    assert {tool.name for tool in config.tools} == {"web_search", "web_fetch"}
    extensions = ExtensionsConfig.model_validate_json((root / "extensions_config.example.json").read_text(encoding="utf-8"))
    assert extensions.mcp_servers == {}
