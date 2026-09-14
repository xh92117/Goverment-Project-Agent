"""The baseline runner must not inherit customer configuration or credentials."""

import json
from pathlib import Path

import yaml
from ndt_baseline import isolated_environment


def test_baseline_uses_disposable_state_and_drops_business_environment(tmp_path, monkeypatch):
    for name in ("OPENAI_API_KEY", "BETTER_AUTH_SECRET", "AGENT_BASE_CONFIG_PATH", "AGENT_BASE_HOME", "GP_AGENT_HOME", "MINERU_API_TOKEN"):
        monkeypatch.setenv(name, "customer-value-must-not-be-used")
    env = isolated_environment(tmp_path)
    assert "customer-value-must-not-be-used" not in env.values()
    assert env["PYTHON_DOTENV_DISABLED"] == "1"
    for name in ("DEER_FLOW_HOME", "DEER_FLOW_CONFIG_PATH", "DEER_FLOW_EXTENSIONS_CONFIG_PATH", "AGENT_BASE_KNOWLEDGE_ROOT"):
        assert Path(env[name]).is_relative_to(tmp_path)
    config = yaml.safe_load(Path(env["DEER_FLOW_CONFIG_PATH"]).read_text(encoding="utf-8"))
    assert config["models"] == config["tools"] == []
    assert config["sandbox"]["allow_host_bash"] is False
    extensions = json.loads(Path(env["DEER_FLOW_EXTENSIONS_CONFIG_PATH"]).read_text(encoding="utf-8"))
    assert extensions["mcpServers"] == {}
