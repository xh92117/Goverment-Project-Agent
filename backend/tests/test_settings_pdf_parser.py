from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
import yaml
from fastapi import HTTPException

from app.gateway.routers import settings as settings_router
from deerflow import workspace_paths as workspace


def _admin_request():
    return SimpleNamespace(state=SimpleNamespace(user=SimpleNamespace(system_role="admin")))


def _runtime_path_update(root):
    workspace = root / "workspace"
    return settings_router.RuntimePathSettingsUpdate(
        ndt_agent_home=str(root),
        runtime_home=str(root / ".agent-base"),
        workspace_root=str(workspace),
        knowledge_root=str(workspace / "knowledge_base"),
        drafts_root=str(workspace / "proposal_drafts"),
        projects_root=str(workspace / "projects"),
        logs_root=str(root / "logs"),
    )


def test_get_runtime_path_settings_reads_env_and_derives_defaults(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("models: []\n", encoding="utf-8")
    root = tmp_path / "configured-ndt-agent"
    (tmp_path / ".env").write_text(f'NDT_AGENT_HOME="{root}"\n', encoding="utf-8")
    monkeypatch.setattr(settings_router.AppConfig, "resolve_config_path", staticmethod(lambda: config_path))

    result = anyio.run(settings_router.get_runtime_path_settings, _admin_request())

    assert result.ndt_agent_home == str(root)
    assert result.runtime_home == str(root / ".agent-base")
    assert result.workspace_root == str(root / "workspace")
    assert result.knowledge_root == str(root / "workspace" / "knowledge_base")
    assert result.restart_required is True
    assert result.saved["runtime_home"] == str(root / ".agent-base")
    assert result.active["runtime_home"] != result.saved["runtime_home"]


def test_update_runtime_path_settings_writes_related_env_values(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("models: []\n", encoding="utf-8")
    monkeypatch.setattr(settings_router.AppConfig, "resolve_config_path", staticmethod(lambda: config_path))
    root = tmp_path / "new-ndt-agent"

    result = anyio.run(
        settings_router.update_runtime_path_settings,
        _admin_request(),
        _runtime_path_update(root),
    )

    env_values = settings_router.read_env_file(tmp_path / ".env")
    assert set(env_values) == {"NDT_AGENT_HOME"}
    restored = workspace.resolve_workspace_paths(env_values)
    assert restored.ndt_agent_home == root
    assert restored.runtime_home == root / ".agent-base"
    assert restored.workspace_root == root / "workspace"
    assert restored.db_path == root / ".agent-base/data/agent_base.db"
    assert result.restart_required is True


def test_update_runtime_path_settings_rejects_source_tree(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("models: []\n", encoding="utf-8")
    monkeypatch.setattr(settings_router.AppConfig, "resolve_config_path", staticmethod(lambda: config_path))
    source_path = workspace.repo_root() / "runtime-data"

    with pytest.raises(HTTPException) as exc_info:
        anyio.run(
            settings_router.update_runtime_path_settings,
            _admin_request(),
            _runtime_path_update(source_path),
        )

    assert exc_info.value.status_code == 400
    assert "outside the source-code tree" in str(exc_info.value.detail)


def test_path_settings_migrate_aliases_and_remain_portable_after_save(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("models: []\n", encoding="utf-8")
    env_path = tmp_path / ".env"
    home = tmp_path / "first-user"
    root = home / "NDT Agent"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(settings_router.AppConfig, "resolve_config_path", staticmethod(lambda: config_path))
    env_path.write_text(f"# Keep unrelated settings\nMODEL_KEY=unchanged\nGP_AGENT_HOME='{root}'\nGOVERNMENT_PROJECT_LOG_ROOT='{root / 'logs'}'\n", encoding="utf-8")
    monkeypatch.setenv("NDT_LEGACY_PATHS_ENABLED", "true")
    monkeypatch.setenv("GP_AGENT_HOME", str(root))
    monkeypatch.setenv("GOVERNMENT_PROJECT_LOG_ROOT", str(root / "logs"))
    payload = _runtime_path_update(root).model_dump()
    payload["gp_agent_home"] = payload.pop("ndt_agent_home")
    payload["knowledge_root"] = str(home / "shared-knowledge")
    result = anyio.run(settings_router.update_runtime_path_settings, _admin_request(), settings_router.RuntimePathSettingsUpdate(**payload))
    saved = settings_router.read_env_file(env_path)
    assert saved == {"NDT_AGENT_HOME": "~/NDT Agent", "AGENT_BASE_KNOWLEDGE_ROOT": "~/shared-knowledge", "MODEL_KEY": "unchanged"}
    assert "# Keep unrelated settings" in env_path.read_text(encoding="utf-8")
    assert result.saved["logs_root"] == str(root / "logs")
    assert result.restart_required is True
    assert "gp_agent_home" not in result.model_dump()
    second_home = tmp_path / "second-user"
    monkeypatch.setenv("HOME", str(second_home))
    monkeypatch.setenv("USERPROFILE", str(second_home))
    paths = workspace.resolve_workspace_paths(saved)
    assert paths.ndt_agent_home == Path.home() / "NDT Agent" == second_home / "NDT Agent"
    assert paths.knowledge_root == second_home / "shared-knowledge"
    assert paths.logs_root == second_home / "NDT Agent/logs"


def test_get_pdf_parser_settings_masks_token(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
uploads:
  pdf_converter: markitdown
""",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "MINERU_API_TOKEN=real-token",
                "MINERU_API_BASE_URL=https://mineru.example",
                "MINERU_MODEL_VERSION=vlm",
                "MINERU_LANGUAGE=ch",
                "MINERU_TIMEOUT_SECONDS=30",
                "MINERU_POLL_INTERVAL_SECONDS=3",
                "MINERU_MAX_WAIT_SECONDS=600",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_router.AppConfig,
        "resolve_config_path",
        staticmethod(lambda: config_path),
    )

    result = anyio.run(settings_router.get_pdf_parser_settings, _admin_request())

    assert result.api_token == "***"
    assert result.token_configured is True
    assert result.api_base_url == "https://mineru.example"
    assert result.timeout_seconds == 30
    assert result.pdf_converter == "markitdown"


def test_update_pdf_parser_settings_writes_env_and_config(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("models: []\n", encoding="utf-8")
    monkeypatch.setattr(
        settings_router.AppConfig,
        "resolve_config_path",
        staticmethod(lambda: config_path),
    )
    monkeypatch.setattr(settings_router, "reload_app_config", lambda path: SimpleNamespace())
    monkeypatch.delenv("MINERU_API_TOKEN", raising=False)

    body = settings_router.PdfParserSettingsUpdate(
        api_token="new-token",
        api_base_url="https://mineru.example/",
        model_version="vlm",
        language="ch",
        timeout_seconds=45,
        poll_interval_seconds=4,
        max_wait_seconds=1200,
        pdf_converter="pymupdf4llm",
    )
    result = anyio.run(settings_router.update_pdf_parser_settings, _admin_request(), body)

    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert "MINERU_API_TOKEN=new-token" in env_text
    assert "MINERU_API_BASE_URL=https://mineru.example" in env_text
    assert saved["uploads"]["pdf_converter"] == "pymupdf4llm"
    assert result.api_token == "***"
    assert result.token_configured is True
    assert result.max_wait_seconds == 1200
    assert settings_router.os.environ["MINERU_API_TOKEN"] == "new-token"


def test_update_pdf_parser_settings_preserves_masked_token(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
uploads:
  pdf_converter: auto
""",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("MINERU_API_TOKEN=existing-token\n", encoding="utf-8")
    monkeypatch.setattr(
        settings_router.AppConfig,
        "resolve_config_path",
        staticmethod(lambda: config_path),
    )
    monkeypatch.setattr(settings_router, "reload_app_config", lambda path: SimpleNamespace())

    body = settings_router.PdfParserSettingsUpdate(
        api_token="***",
        api_base_url="https://mineru.net",
        model_version="vlm",
        language="ch",
        timeout_seconds=60,
        poll_interval_seconds=5,
        max_wait_seconds=900,
        pdf_converter="auto",
    )
    anyio.run(settings_router.update_pdf_parser_settings, _admin_request(), body)

    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MINERU_API_TOKEN=existing-token" in env_text
    assert settings_router.os.environ["MINERU_API_TOKEN"] == "existing-token"


def test_update_pdf_parser_settings_clears_token(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text("models: []\n", encoding="utf-8")
    (tmp_path / ".env").write_text("MINERU_API_TOKEN=existing-token\n", encoding="utf-8")
    monkeypatch.setenv("MINERU_API_TOKEN", "existing-token")
    monkeypatch.setattr(
        settings_router.AppConfig,
        "resolve_config_path",
        staticmethod(lambda: config_path),
    )
    monkeypatch.setattr(settings_router, "reload_app_config", lambda path: SimpleNamespace())

    body = settings_router.PdfParserSettingsUpdate(
        clear_token=True,
        api_base_url="https://mineru.net",
        model_version="vlm",
        language="ch",
        timeout_seconds=60,
        poll_interval_seconds=5,
        max_wait_seconds=900,
        pdf_converter="auto",
    )
    result = anyio.run(settings_router.update_pdf_parser_settings, _admin_request(), body)

    env_text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "MINERU_API_TOKEN" not in env_text
    assert "MINERU_API_TOKEN" not in settings_router.os.environ
    assert result.token_configured is False


def test_get_knowledge_image_model_settings_lists_only_vision_models(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
knowledge_image_model: text-only
models:
  - name: text-only
    model: deepseek-chat
    provider: deepseek
    supports_vision: false
  - name: qwen-vl
    model: qwen-vl-max
    provider: qwen
    display_name: 通义千问视觉
    supports_vision: true
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_router.AppConfig,
        "resolve_config_path",
        staticmethod(lambda: config_path),
    )

    result = anyio.run(settings_router.get_knowledge_image_model_settings, _admin_request())

    assert result.selected_model == "text-only"
    assert result.selected_model_valid is False
    assert [model.name for model in result.vision_models] == ["qwen-vl"]
    assert result.vision_models[0].display_name == "通义千问视觉"


def test_update_knowledge_image_model_settings_persists_valid_model(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
knowledge_image_model: null
models:
  - name: qwen-vl
    model: qwen-vl-max
    provider: qwen
    supports_vision: true
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_router.AppConfig,
        "resolve_config_path",
        staticmethod(lambda: config_path),
    )
    reloaded_paths: list[str] = []
    monkeypatch.setattr(settings_router, "reload_app_config", reloaded_paths.append)

    result = anyio.run(
        settings_router.update_knowledge_image_model_settings,
        _admin_request(),
        settings_router.KnowledgeImageModelSettingsUpdate(model_name="qwen-vl"),
    )

    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["knowledge_image_model"] == "qwen-vl"
    assert result.selected_model == "qwen-vl"
    assert result.selected_model_valid is True
    assert reloaded_paths == [str(config_path)]


def test_update_knowledge_image_model_settings_rejects_non_vision_model(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
models:
  - name: text-only
    model: deepseek-chat
    supports_vision: false
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        settings_router.AppConfig,
        "resolve_config_path",
        staticmethod(lambda: config_path),
    )

    with pytest.raises(HTTPException) as exc_info:
        anyio.run(
            settings_router.update_knowledge_image_model_settings,
            _admin_request(),
            settings_router.KnowledgeImageModelSettingsUpdate(model_name="text-only"),
        )

    assert exc_info.value.status_code == 400
    assert "supports_vision" in str(exc_info.value.detail)


def test_get_knowledge_model_settings_lists_all_models_and_reads_general_selection(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
knowledge_model: text-only
knowledge_image_model: qwen-vl
models:
  - name: text-only
    model: deepseek-chat
    provider: deepseek
    supports_vision: false
  - name: qwen-vl
    model: qwen-vl-max
    provider: qwen
    supports_vision: true
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings_router.AppConfig, "resolve_config_path", staticmethod(lambda: config_path))

    result = anyio.run(settings_router.get_knowledge_model_settings, _admin_request())

    assert result.selected_model == "text-only"
    assert result.selected_model_valid is True
    assert [model.name for model in result.models] == ["text-only", "qwen-vl"]
    assert result.models[0].supports_vision is False
    assert result.models[1].supports_vision is True


def test_get_knowledge_model_settings_does_not_treat_legacy_image_model_as_selection(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
knowledge_image_model: qwen-vl
models:
  - name: qwen-vl
    supports_vision: true
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings_router.AppConfig, "resolve_config_path", lambda: config_path)
    result = anyio.run(settings_router.get_knowledge_model_settings, _admin_request())

    assert result.selected_model is None
    assert result.selected_model_valid is False


def test_update_knowledge_model_settings_accepts_selected_text_model(tmp_path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        """
knowledge_model: null
models:
  - name: text-only
    model: deepseek-chat
    provider: deepseek
    supports_vision: false
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(settings_router.AppConfig, "resolve_config_path", staticmethod(lambda: config_path))
    reloaded_paths: list[str] = []
    monkeypatch.setattr(settings_router, "reload_app_config", reloaded_paths.append)

    result = anyio.run(
        settings_router.update_knowledge_model_settings,
        _admin_request(),
        settings_router.KnowledgeModelSettingsUpdate(model_name="text-only"),
    )

    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["knowledge_model"] == "text-only"
    assert result.selected_model == "text-only"
    assert result.selected_model_valid is True
    assert reloaded_paths == [str(config_path)]
