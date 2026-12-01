import os
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from app.gateway.env_file import env_path_for_config, read_env_file, write_env_values
from app.ndt.kb.embedding_models import EmbeddingUpdate
from app.gateway.routers.models import _load_raw_config, _require_admin_user, _write_raw_config
from deerflow.config.app_config import AppConfig, reload_app_config
from deerflow.config.paths import get_paths
from deerflow.persistence.engine import get_engine
from deerflow.runtime.user_context import get_effective_user_id
from deerflow.workspace_paths import (
    DB_PATH_ENV,
    DRAFTS_ROOT_ENV,
    HOST_BASE_DIR_ENV,
    KNOWLEDGE_ROOT_ENV,
    LEGACY_ENV_ALIASES,
    LOG_ROOT_ENV,
    NDT_AGENT_HOME_ENV,
    PROJECTS_ROOT_ENV,
    RUNTIME_HOME_ENV,
    WORKSPACE_ROOT_ENV,
    resolve_workspace_paths,
)

router = APIRouter(prefix="/api/settings", tags=["settings"])


@router.get("/embedding")
async def embedding_settings(request: Request):
    from app.ndt.kb.embedding_models import settings
    from app.gateway.routers.ndt_standards import _run
    await _require_admin_user(request)
    return await _run(settings)


@router.put("/embedding")
async def update_embedding_settings(request: Request, body: EmbeddingUpdate):
    from app.ndt.kb.embedding_models import save
    from app.gateway.routers.ndt_standards import _run
    await _require_admin_user(request)
    return await _run(save, body)


class EmbeddingTestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: str = Field(pattern=r"^emb_[a-f0-9]{32}$")
    request_id: str = Field(min_length=1, max_length=100)


@router.post("/embedding/test")
async def test_embedding_settings(request: Request, body: EmbeddingTestRequest):
    from app.ndt.kb.embedding_models import test_connection
    from app.gateway.routers.ndt_standards import _run
    await _require_admin_user(request)
    return await _run(test_connection, body.profile, body.request_id)

_MASKED_VALUE = "***"
_MINERU_ENV_KEYS = {
    "api_token": "MINERU_API_TOKEN",
    "api_base_url": "MINERU_API_BASE_URL",
    "model_version": "MINERU_MODEL_VERSION",
    "language": "MINERU_LANGUAGE",
    "timeout_seconds": "MINERU_TIMEOUT_SECONDS",
    "poll_interval_seconds": "MINERU_POLL_INTERVAL_SECONDS",
    "max_wait_seconds": "MINERU_MAX_WAIT_SECONDS",
}


class PdfParserSettingsResponse(BaseModel):
    """PDF parser settings persisted in config.yaml and .env."""

    api_token: str = Field(default="", description="Masked MinerU API token when configured")
    token_configured: bool = Field(default=False, description="Whether MinerU API token is configured")
    api_base_url: str = Field(default="https://mineru.net")
    model_version: str = Field(default="vlm")
    language: str = Field(default="ch")
    timeout_seconds: float = Field(default=60, ge=1, le=600)
    poll_interval_seconds: float = Field(default=5, ge=1, le=120)
    max_wait_seconds: float = Field(default=900, ge=30, le=7200)
    pdf_converter: Literal["auto", "pymupdf4llm", "markitdown"] = "auto"
    env_path: str
    config_path: str


class PdfParserSettingsUpdate(BaseModel):
    """Editable PDF parser settings from the settings page."""

    model_config = ConfigDict(extra="forbid")

    api_token: str | None = Field(default=None, max_length=10000)
    clear_token: bool = Field(default=False)
    api_base_url: str = Field(default="https://mineru.net", max_length=500)
    model_version: str = Field(default="vlm", max_length=100)
    language: str = Field(default="ch", max_length=40)
    timeout_seconds: float = Field(default=60, ge=1, le=600)
    poll_interval_seconds: float = Field(default=5, ge=1, le=120)
    max_wait_seconds: float = Field(default=900, ge=30, le=7200)
    pdf_converter: Literal["auto", "pymupdf4llm", "markitdown"] = "auto"

    @field_validator("api_base_url", "model_version", "language")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value cannot be empty")
        return stripped

    @field_validator("api_token")
    @classmethod
    def _strip_optional_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip()


class KnowledgeImageModelOption(BaseModel):
    """Vision-capable model available to knowledge image extraction."""

    name: str
    display_name: str | None = None
    provider: str | None = None
    model: str | None = None


class KnowledgeImageModelSettingsResponse(BaseModel):
    """Current knowledge image model selection and valid choices."""

    selected_model: str | None = None
    selected_model_valid: bool = False
    vision_models: list[KnowledgeImageModelOption] = Field(default_factory=list)


class KnowledgeImageModelSettingsUpdate(BaseModel):
    """Select or clear the model used for knowledge image extraction."""

    model_config = ConfigDict(extra="forbid")

    model_name: str | None = Field(default=None, max_length=200)

    @field_validator("model_name")
    @classmethod
    def _strip_optional_model_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class KnowledgeModelOption(BaseModel):
    """Configured chat model available to knowledge construction."""

    name: str
    display_name: str | None = None
    provider: str | None = None
    model: str | None = None
    supports_vision: bool = False


class KnowledgeModelSettingsResponse(BaseModel):
    """Knowledge-page model selection used by the next index build."""

    selected_model: str | None = None
    selected_model_valid: bool = False
    models: list[KnowledgeModelOption] = Field(default_factory=list)


class KnowledgeModelSettingsUpdate(BaseModel):
    """Select or clear the model used for knowledge construction."""

    model_config = ConfigDict(extra="forbid")

    model_name: str | None = Field(default=None, max_length=200)

    @field_validator("model_name")
    @classmethod
    def _strip_optional_model_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return value.strip() or None


class RuntimePathSettingsResponse(BaseModel):
    """Configured external storage paths persisted in the project .env file."""

    ndt_agent_home: str
    runtime_home: str
    workspace_root: str
    knowledge_root: str
    drafts_root: str
    projects_root: str
    logs_root: str
    env_path: str
    restart_required: bool = False
    active: dict[str, str] = Field(default_factory=dict)
    saved: dict[str, str] = Field(default_factory=dict)
    effective_storage: dict[str, str] = Field(default_factory=dict)
    sources: dict[str, str] = Field(default_factory=dict)
    conflicts: list[str] = Field(default_factory=list)


class RuntimePathSettingsUpdate(BaseModel):
    """Editable external storage paths from the settings page."""

    model_config = ConfigDict(extra="forbid")

    ndt_agent_home: str = Field(max_length=4096, validation_alias=AliasChoices("ndt_agent_home", "gp_agent_home"))
    runtime_home: str = Field(max_length=4096)
    workspace_root: str = Field(max_length=4096)
    knowledge_root: str = Field(max_length=4096)
    drafts_root: str = Field(max_length=4096)
    projects_root: str = Field(max_length=4096)
    logs_root: str = Field(max_length=4096)

    @field_validator(
        "ndt_agent_home",
        "runtime_home",
        "workspace_root",
        "knowledge_root",
        "drafts_root",
        "projects_root",
        "logs_root",
    )
    @classmethod
    def _strip_required_path(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("path cannot be empty")
        return stripped


def _env_value(env_values: dict[str, str], key: str, default: str) -> str:
    value = env_values.get(key)
    if value is None:
        value = os.environ.get(key)
    return str(value if value not in (None, "") else default)


def _float_env_value(env_values: dict[str, str], key: str, default: float) -> float:
    try:
        return float(_env_value(env_values, key, str(default)))
    except (TypeError, ValueError):
        return default


def _uploads_pdf_converter(data: dict) -> Literal["auto", "pymupdf4llm", "markitdown"]:
    uploads = data.get("uploads")
    if not isinstance(uploads, dict):
        return "auto"
    value = str(uploads.get("pdf_converter") or "auto").strip().lower()
    if value in {"auto", "pymupdf4llm", "markitdown"}:
        return value  # type: ignore[return-value]
    return "auto"


def _knowledge_image_model_settings_response(data: dict) -> KnowledgeImageModelSettingsResponse:
    raw_models = data.get("models", [])
    if not isinstance(raw_models, list):
        raise HTTPException(status_code=500, detail="config.yaml models field must be a list")

    vision_models: list[KnowledgeImageModelOption] = []
    for raw_model in raw_models:
        if not isinstance(raw_model, dict) or not bool(raw_model.get("supports_vision", False)):
            continue
        name = str(raw_model.get("name") or "").strip()
        if not name:
            continue
        vision_models.append(
            KnowledgeImageModelOption(
                name=name,
                display_name=str(raw_model.get("display_name") or "").strip() or None,
                provider=str(raw_model.get("provider") or "").strip() or None,
                model=str(raw_model.get("model") or "").strip() or None,
            )
        )

    selected_model = str(data.get("knowledge_image_model") or "").strip() or None
    return KnowledgeImageModelSettingsResponse(
        selected_model=selected_model,
        selected_model_valid=bool(selected_model and any(model.name == selected_model for model in vision_models)),
        vision_models=vision_models,
    )


def _knowledge_model_settings_response(data: dict) -> KnowledgeModelSettingsResponse:
    raw_models = data.get("models", [])
    if not isinstance(raw_models, list):
        raise HTTPException(status_code=500, detail="config.yaml models field must be a list")

    models: list[KnowledgeModelOption] = []
    for raw_model in raw_models:
        if not isinstance(raw_model, dict):
            continue
        name = str(raw_model.get("name") or "").strip()
        if not name:
            continue
        models.append(
            KnowledgeModelOption(
                name=name,
                display_name=str(raw_model.get("display_name") or "").strip() or None,
                provider=str(raw_model.get("provider") or "").strip() or None,
                model=str(raw_model.get("model") or "").strip() or None,
                supports_vision=bool(raw_model.get("supports_vision", False)),
            )
        )

    selected_model = str(data.get("knowledge_model") or "").strip() or None
    return KnowledgeModelSettingsResponse(
        selected_model=selected_model,
        selected_model_valid=bool(selected_model and any(model.name == selected_model for model in models)),
        models=models,
    )


def _runtime_path_settings_response(
    config_path: Path,
    *,
    restart_required: bool = False,
) -> RuntimePathSettingsResponse:
    env_path = env_path_for_config(config_path)
    # Saved file policy is separate from the environment of the running process.
    managed_keys = set(LEGACY_ENV_ALIASES) | set(LEGACY_ENV_ALIASES.values())
    values = {key: value for key, value in os.environ.items() if key not in managed_keys}
    values.update(read_env_file(env_path))
    try:
        paths = resolve_workspace_paths(values)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    active_paths = resolve_workspace_paths(dict(os.environ))
    fields = ("ndt_agent_home", "runtime_home", "workspace_root", "knowledge_root", "drafts_root", "projects_root", "logs_root", "db_path")
    active = {field: str(getattr(active_paths, field)) for field in fields}
    saved = {field: str(getattr(paths, field)) for field in fields}
    runtime = get_paths()
    active["runtime_home"] = str(runtime.base_dir)
    engine = get_engine()
    if engine is not None:
        active["db_path"] = str(engine.url.database or "")
    owner = get_effective_user_id()
    storage = {
        "账号项目": str(runtime.user_projects_dir(owner)),
        "账号普通资料": str(runtime.user_dir(owner) / "knowledge_base"),
        "账号检测数据": str(runtime.user_dir(owner) / "ndt/datasets"),
        "账号标准": str(runtime.user_dir(owner) / "ndt/standards"),
        "公共标准": str(runtime.base_dir / "ndt_public/standards"),
        "NDT 成果数据库": active["db_path"],
    }
    sources = {
        "runtime_home": next((key for key in ("AGENT_BASE_HOME", "DEER_FLOW_HOME", "NDT_AGENT_HOME", "GP_AGENT_HOME") if os.getenv(key)), "current user home / existing runtime"),
        "db_path": "AGENT_BASE_DB_PATH" if os.getenv("AGENT_BASE_DB_PATH") else "DEER_FLOW_DB_PATH" if os.getenv("DEER_FLOW_DB_PATH") else "database.sqlite_dir / default",
    }
    conflicts = [f"{current} overrides {legacy}" for current, legacy in LEGACY_ENV_ALIASES.items() if values.get(current) and values.get(legacy) and values[current] != values[legacy]]
    return RuntimePathSettingsResponse(
        ndt_agent_home=str(paths.ndt_agent_home),
        runtime_home=str(paths.runtime_home),
        workspace_root=str(paths.workspace_root),
        knowledge_root=str(paths.knowledge_root),
        drafts_root=str(paths.drafts_root),
        projects_root=str(paths.projects_root),
        logs_root=str(paths.logs_root),
        env_path=str(env_path),
        restart_required=restart_required or active != saved,
        active=active,
        saved=saved,
        effective_storage=storage,
        sources=sources,
        conflicts=conflicts,
    )


@router.get(
    "/runtime-paths",
    response_model=RuntimePathSettingsResponse,
    summary="Get Runtime Path Settings",
    description="Read NDT storage paths from .env and active defaults.",
)
async def get_runtime_path_settings(request: Request) -> RuntimePathSettingsResponse:
    await _require_admin_user(request)
    config_path = AppConfig.resolve_config_path()
    return _runtime_path_settings_response(config_path)


@router.put(
    "/runtime-paths",
    response_model=RuntimePathSettingsResponse,
    summary="Update Runtime Path Settings",
    description="Persist portable NDT path overrides to .env. Restart is required.",
)
async def update_runtime_path_settings(
    request: Request,
    body: RuntimePathSettingsUpdate,
) -> RuntimePathSettingsResponse:
    await _require_admin_user(request)
    if os.environ.get("AGENT_BASE_SETTINGS_ENV_PATH"):
        raise HTTPException(status_code=409, detail="DEPLOYMENT_MANAGED_PATHS: configure storage paths in the host deployment .env and redeploy")
    config_path = AppConfig.resolve_config_path()
    values = {
        NDT_AGENT_HOME_ENV: body.ndt_agent_home,
        RUNTIME_HOME_ENV: body.runtime_home,
        HOST_BASE_DIR_ENV: body.runtime_home,
        WORKSPACE_ROOT_ENV: body.workspace_root,
        KNOWLEDGE_ROOT_ENV: body.knowledge_root,
        DRAFTS_ROOT_ENV: body.drafts_root,
        PROJECTS_ROOT_ENV: body.projects_root,
        LOG_ROOT_ENV: body.logs_root,
        DB_PATH_ENV: str(Path(body.runtime_home) / "data" / "agent_base.db"),
    }
    try:
        paths = resolve_workspace_paths(values, allow_runtime_inside_source=False)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    def portable(path: Path) -> str:
        try:
            return (Path("~") / path.relative_to(Path.home().resolve())).as_posix()
        except ValueError:
            return str(path)

    # Store only actual overrides. Derived paths follow the root on another host.
    saved = {NDT_AGENT_HOME_ENV: portable(paths.ndt_agent_home)}
    updates: dict[str, str | None] = {legacy: None for legacy in LEGACY_ENV_ALIASES.values()}
    updates.update(saved)
    for key, field in (
        (RUNTIME_HOME_ENV, "runtime_home"),
        (HOST_BASE_DIR_ENV, "host_base_dir"),
        (WORKSPACE_ROOT_ENV, "workspace_root"),
        (KNOWLEDGE_ROOT_ENV, "knowledge_root"),
        (DRAFTS_ROOT_ENV, "drafts_root"),
        (PROJECTS_ROOT_ENV, "projects_root"),
        (LOG_ROOT_ENV, "logs_root"),
        (DB_PATH_ENV, "db_path"),
    ):
        default = resolve_workspace_paths(saved)
        path = getattr(paths, field)
        updates[key] = None if path == getattr(default, field) else portable(path)
        if updates[key] is not None:
            saved[key] = updates[key]
    write_env_values(env_path_for_config(config_path), updates)
    return _runtime_path_settings_response(config_path, restart_required=True)


def _settings_response(config_path: Path, env_path: Path) -> PdfParserSettingsResponse:
    data = _load_raw_config(config_path)
    env_values = read_env_file(env_path)
    token = env_values.get(_MINERU_ENV_KEYS["api_token"]) or os.environ.get(_MINERU_ENV_KEYS["api_token"], "")
    token_configured = bool(token.strip())
    return PdfParserSettingsResponse(
        api_token=_MASKED_VALUE if token_configured else "",
        token_configured=token_configured,
        api_base_url=_env_value(env_values, _MINERU_ENV_KEYS["api_base_url"], "https://mineru.net"),
        model_version=_env_value(env_values, _MINERU_ENV_KEYS["model_version"], "vlm"),
        language=_env_value(env_values, _MINERU_ENV_KEYS["language"], "ch"),
        timeout_seconds=_float_env_value(env_values, _MINERU_ENV_KEYS["timeout_seconds"], 60),
        poll_interval_seconds=_float_env_value(env_values, _MINERU_ENV_KEYS["poll_interval_seconds"], 5),
        max_wait_seconds=_float_env_value(env_values, _MINERU_ENV_KEYS["max_wait_seconds"], 900),
        pdf_converter=_uploads_pdf_converter(data),
        env_path=str(env_path),
        config_path=str(config_path),
    )


@router.get(
    "/pdf-parser",
    response_model=PdfParserSettingsResponse,
    summary="Get PDF Parser Settings",
    description="Read MinerU PDF parser settings from .env and config.yaml.",
)
async def get_pdf_parser_settings(request: Request) -> PdfParserSettingsResponse:
    await _require_admin_user(request)
    config_path = AppConfig.resolve_config_path()
    return _settings_response(config_path, env_path_for_config(config_path))


@router.put(
    "/pdf-parser",
    response_model=PdfParserSettingsResponse,
    summary="Update PDF Parser Settings",
    description="Persist MinerU PDF parser settings to .env and config.yaml.",
)
async def update_pdf_parser_settings(
    request: Request,
    body: PdfParserSettingsUpdate,
) -> PdfParserSettingsResponse:
    await _require_admin_user(request)
    config_path = AppConfig.resolve_config_path()
    env_path = env_path_for_config(config_path)
    env_values = read_env_file(env_path)

    existing_token = env_values.get(_MINERU_ENV_KEYS["api_token"]) or os.environ.get(_MINERU_ENV_KEYS["api_token"], "")
    incoming_token = (body.api_token or "").strip()
    if body.clear_token:
        token_value: str | None = None
    elif incoming_token and incoming_token != _MASKED_VALUE:
        token_value = incoming_token
    else:
        token_value = existing_token.strip() or None

    env_updates: dict[str, str | None] = {
        _MINERU_ENV_KEYS["api_token"]: token_value,
        _MINERU_ENV_KEYS["api_base_url"]: body.api_base_url.rstrip("/"),
        _MINERU_ENV_KEYS["model_version"]: body.model_version,
        _MINERU_ENV_KEYS["language"]: body.language,
        _MINERU_ENV_KEYS["timeout_seconds"]: f"{body.timeout_seconds:g}",
        _MINERU_ENV_KEYS["poll_interval_seconds"]: f"{body.poll_interval_seconds:g}",
        _MINERU_ENV_KEYS["max_wait_seconds"]: f"{body.max_wait_seconds:g}",
    }
    write_env_values(env_path, env_updates)

    for key, value in env_updates.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value

    data = _load_raw_config(config_path)
    uploads = data.setdefault("uploads", {})
    if not isinstance(uploads, dict):
        raise HTTPException(status_code=500, detail="config.yaml uploads field must be a mapping")
    uploads["pdf_converter"] = body.pdf_converter
    _write_raw_config(config_path, data)
    reload_app_config(str(config_path))

    return _settings_response(config_path, env_path)


@router.get(
    "/knowledge-model",
    response_model=KnowledgeModelSettingsResponse,
    summary="Get Knowledge Model Settings",
    description="Read the model selected by the knowledge page and list all configured chat models.",
)
async def get_knowledge_model_settings(request: Request) -> KnowledgeModelSettingsResponse:
    await _require_admin_user(request)
    config_path = AppConfig.resolve_config_path()
    return _knowledge_model_settings_response(_load_raw_config(config_path))


@router.put(
    "/knowledge-model",
    response_model=KnowledgeModelSettingsResponse,
    summary="Update Knowledge Model Settings",
    description="Persist the model used by semantic chunking and metadata classification; vision extraction additionally requires supports_vision.",
)
async def update_knowledge_model_settings(
    request: Request,
    body: KnowledgeModelSettingsUpdate,
) -> KnowledgeModelSettingsResponse:
    await _require_admin_user(request)
    config_path = AppConfig.resolve_config_path()
    data = _load_raw_config(config_path)
    settings = _knowledge_model_settings_response(data)

    if body.model_name and not any(model.name == body.model_name for model in settings.models):
        raise HTTPException(status_code=400, detail=f"Model {body.model_name} is unavailable.")

    data["knowledge_model"] = body.model_name
    _write_raw_config(config_path, data)
    reload_app_config(str(config_path))
    return _knowledge_model_settings_response(data)


@router.get(
    "/knowledge-image-model",
    response_model=KnowledgeImageModelSettingsResponse,
    summary="Get Knowledge Image Model Settings",
    description="Read the selected knowledge image model and list models with supports_vision enabled.",
)
async def get_knowledge_image_model_settings(request: Request) -> KnowledgeImageModelSettingsResponse:
    await _require_admin_user(request)
    config_path = AppConfig.resolve_config_path()
    return _knowledge_image_model_settings_response(_load_raw_config(config_path))


@router.put(
    "/knowledge-image-model",
    response_model=KnowledgeImageModelSettingsResponse,
    summary="Update Knowledge Image Model Settings",
    description="Persist a vision-capable model as the knowledge image extraction model.",
)
async def update_knowledge_image_model_settings(
    request: Request,
    body: KnowledgeImageModelSettingsUpdate,
) -> KnowledgeImageModelSettingsResponse:
    await _require_admin_user(request)
    config_path = AppConfig.resolve_config_path()
    data = _load_raw_config(config_path)
    settings = _knowledge_image_model_settings_response(data)

    if body.model_name and not any(model.name == body.model_name for model in settings.vision_models):
        raise HTTPException(
            status_code=400,
            detail=f"Model {body.model_name} is unavailable or does not enable supports_vision.",
        )

    data["knowledge_image_model"] = body.model_name
    data["knowledge_model"] = body.model_name
    _write_raw_config(config_path, data)
    reload_app_config(str(config_path))
    return _knowledge_image_model_settings_response(data)


@router.get("/personal-storage")
async def personal_storage():
    from deerflow.config.paths import get_paths
    from deerflow.runtime.user_context import get_effective_user_id
    paths, owner = get_paths(), get_effective_user_id()
    return {"workspace": str(paths.user_projects_dir(owner)), "knowledge": str(paths.user_dir(owner) / "knowledge_base")}
