import asyncio
import logging
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.gateway.config import get_gateway_config
from app.gateway.csrf_middleware import get_configured_cors_origins
from app.gateway.deps import langgraph_runtime
from app.gateway.internal_auth import validate_internal_auth_configuration
from app.gateway.routers import (
    agents,
    artifacts,
    assistants_compat,
    channels,
    diagnostics,
    exports,
    knowledge,
    mcp,
    memory,
    models,
    ndt_analysis,
    ndt_datasets,
    ndt_projects,
    ndt_library,
    ndt_standards,
    ndt_library,
    runs,
    settings,
    skills,
    thread_runs,
    threads,
    uploads,
)
from deerflow.config import app_config as deerflow_app_config
from deerflow.config.agents_config import initialize_agent_from_template, initialize_agent_templates
from deerflow.config.app_config import apply_logging_level
from deerflow.runtime.tenant_logging import configure_tenant_logging
from deerflow.runtime.user_context import DEFAULT_USER_ID

AppConfig = deerflow_app_config.AppConfig
get_app_config = deerflow_app_config.get_app_config

# Default logging; lifespan overrides from config.yaml log_level.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
configure_tenant_logging()

logger = logging.getLogger(__name__)

# Upper bound (seconds) each lifespan shutdown hook is allowed to run.
# Bounds worker exit time so uvicorn's reload supervisor does not keep
# firing signals into a worker that is stuck waiting for shutdown cleanup.
_SHUTDOWN_HOOK_TIMEOUT_SECONDS = 5.0


async def _ensure_admin_user(app: FastAPI) -> None:
    """Startup hook: handle first boot and migrate orphan threads otherwise.

    After admin creation, migrate orphan threads from the LangGraph
    store (metadata.user_id unset) to the admin account. This is the
    "no-auth → with-auth" upgrade path: users who ran Agent Base without
    authentication have existing LangGraph thread data that needs an
    owner assigned.
        First boot (no admin exists):
            - Does NOT create any user accounts automatically.
            - The operator must visit ``/setup`` to create the first admin.

    Subsequent boots (admin already exists):
      - Runs the one-time "no-auth → with-auth" orphan thread migration for
        existing LangGraph thread metadata that has no user_id.

    No SQL persistence migration is needed: the base user_id columns
    (threads_meta, runs, run_events) only come into existence
    alongside the auth module via create_all, so freshly created tables
    never contain NULL-owner rows.
    """
    from sqlalchemy import select

    from app.gateway.deps import get_local_provider
    from deerflow.persistence.engine import get_session_factory
    from deerflow.persistence.user.model import UserRow

    try:
        provider = get_local_provider()
    except RuntimeError:
        # Auth persistence may not be initialized in some test/boot paths.
        # Skip admin migration work rather than failing gateway startup.
        logger.warning("Auth persistence not ready; skipping admin bootstrap check")
        return

    sf = get_session_factory()
    if sf is None:
        return

    admin_count = await provider.count_admin_users()

    if admin_count == 0:
        logger.info("=" * 60)
        logger.info("  First boot detected — no admin account exists.")
        logger.info("  Visit /setup to complete admin account creation.")
        logger.info("=" * 60)
        return

    # Admin already exists — run orphan thread migration for any
    # LangGraph thread metadata that pre-dates the auth module.
    async with sf() as session:
        stmt = select(UserRow).where(UserRow.system_role == "admin").limit(1)
        row = (await session.execute(stmt)).scalar_one_or_none()

    if row is None:
        return  # Should not happen (admin_count > 0 above), but be safe.

    admin_id = str(row.id)

    # LangGraph store orphan migration — non-fatal.
    # This covers the "no-auth → with-auth" upgrade path for users
    # whose existing LangGraph thread metadata has no user_id set.
    store = getattr(app.state, "store", None)
    if store is not None:
        try:
            migrated = await _migrate_orphaned_threads(store, admin_id)
            if migrated:
                logger.info("Migrated %d orphan LangGraph thread(s) to admin", migrated)
        except Exception:
            logger.exception("LangGraph thread migration failed (non-fatal)")


async def _iter_store_items(store, namespace, *, page_size: int = 500):
    """Paginated async iterator over a LangGraph store namespace.

    Replaces the old hardcoded ``limit=1000`` call with a cursor-style
    loop so that environments with more than one page of orphans do
    not silently lose data. Terminates when a page is empty OR when a
    short page arrives (indicating the last page).
    """
    offset = 0
    while True:
        batch = await store.asearch(namespace, limit=page_size, offset=offset)
        if not batch:
            return
        for item in batch:
            yield item
        if len(batch) < page_size:
            return
        offset += page_size


async def _migrate_orphaned_threads(store, admin_user_id: str) -> int:
    """Migrate LangGraph store threads with no user_id to the given admin.

    Uses cursor pagination so all orphans are migrated regardless of
    count. Returns the number of rows migrated.
    """
    migrated = 0
    async for item in _iter_store_items(store, ("threads",)):
        metadata = item.value.get("metadata", {})
        if not metadata.get("user_id"):
            metadata["user_id"] = admin_user_id
            item.value["metadata"] = metadata
            await store.aput(("threads",), item.key, item.value)
            migrated += 1
    return migrated


@asynccontextmanager
async def _runtime_diagnostics_history(app: FastAPI) -> AsyncGenerator[None, None]:
    """Keep diagnostic persistence outside business resources and failures."""
    from deerflow.config.paths import get_paths
    from deerflow.runtime.diagnostics import registry
    from deerflow.runtime.diagnostics_history import RuntimeDiagnosticsHistory

    history = None
    try:
        history = RuntimeDiagnosticsHistory(get_paths().base_dir / "diagnostics", registry)
        history.start()
    except Exception:
        try:
            logger.warning("Runtime diagnostic history unavailable")
        except Exception:
            pass
    app.state.runtime_diagnostics_history = history
    from app.ndt.kb.library import recover_library_jobs
    await asyncio.to_thread(recover_library_jobs)
    try:
        yield
    finally:
        if history is not None:
            try:
                await history.close()
            except Exception:
                try:
                    logger.warning("Runtime diagnostic history shutdown failed")
                except Exception:
                    pass


@asynccontextmanager
async def _knowledge_connections():
    from app.ndt.kb.embedding_models import warm_active_connections
    from deerflow.knowledge.embeddings import close_transport_clients, maintain_warm_connections
    stop = asyncio.Event()
    async def maintain():
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=10)
            except TimeoutError:
                try:
                    await asyncio.to_thread(maintain_warm_connections)
                except Exception:
                    logger.warning("Knowledge keepwarm unavailable")
    maintenance = None
    try:
        try:
            warmed = await asyncio.to_thread(warm_active_connections)
            logger.info("Knowledge connection warmup attempted=%s connected=%s failed=%s",
                        warmed["attempted"], warmed["connected"], warmed["failed"])
        except Exception:
            logger.warning("Knowledge connection warmup unavailable; using on-demand initialization")
        maintenance = asyncio.create_task(maintain())
        yield
    finally:
        stop.set()
        if maintenance is not None:
            await maintenance
        await asyncio.to_thread(close_transport_clients)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan handler."""

    # Materialize project-shipped agents before accepting requests. Resolution
    # also initializes templates lazily for authenticated users, while this
    # startup pass guarantees a complete no-auth/default installation.
    from deerflow.config.business_config import legacy_declaration_enabled

    if not legacy_declaration_enabled():
        initialized_agents = ["ndt"] if initialize_agent_from_template("ndt", user_id=DEFAULT_USER_ID) else []
    else:
        initialized_agents = initialize_agent_templates(user_id=DEFAULT_USER_ID)
    if initialized_agents:
        logger.info("Project agent templates ready: %s", ", ".join(initialized_agents))

    # Load config and check necessary environment variables at startup.
    # `startup_config` is a local snapshot used only for one-shot bootstrap
    # work (logging level, langgraph_runtime engines, channels). Request-time
    # config resolution always routes through `get_app_config()` in
    # `app/gateway/deps.py::get_config()` so `config.yaml` edits become
    # visible without a process restart. We deliberately do NOT cache this
    # snapshot on `app.state` to keep that contract enforceable.
    try:
        startup_config = get_app_config()
        validate_internal_auth_configuration((startup_config.model_extra or {}).get("channels"))
        from app.ndt.configuration import validate_ndt_assets

        unavailable_experts = {}
        await asyncio.to_thread(validate_ndt_assets, startup_config, unavailable=unavailable_experts)
        for reason in unavailable_experts.values():
            logger.warning("NDT expert unavailable: %s", reason)
        apply_logging_level(startup_config.log_level)
        logger.info("Configuration loaded successfully")
    except Exception as e:
        error_msg = f"Failed to load configuration during gateway startup: {e}"
        logger.exception(error_msg)
        raise RuntimeError(error_msg) from e
    config = get_gateway_config()
    logger.info(f"Starting API Gateway on {config.host}:{config.port}")

    # Pre-warm tiktoken encoding cache so the first memory-injection request
    # never blocks on the BPE data download (which hits an OpenAI/Azure URL
    # that may be unreachable in restricted networks — see issue #3402).
    try:
        from deerflow.agents.memory.prompt import warm_tiktoken_cache

        warmed = await asyncio.wait_for(
            asyncio.to_thread(warm_tiktoken_cache),
            timeout=5,
        )
        if warmed:
            logger.info("tiktoken encoding cache warmed successfully")
        else:
            logger.warning("tiktoken encoding cache warm-up failed; token counting will use character-based fallback")
    except TimeoutError:
        logger.warning("tiktoken encoding cache warm-up timed out; token counting will use character-based fallback")
    except Exception:
        logger.warning("tiktoken warm-up skipped", exc_info=True)

    # Initialize LangGraph runtime components (StreamBridge, RunManager, checkpointer, store)
    async with _runtime_diagnostics_history(app), _knowledge_connections(), langgraph_runtime(app, startup_config):
        logger.info("LangGraph runtime initialised")

        if config.enable_local_auth:
            # Check admin bootstrap state and migrate orphan threads after admin exists.
            # Must run AFTER langgraph_runtime so app.state.store is available for thread migration.
            await _ensure_admin_user(app)
        else:
            logger.info("Built-in local auth disabled; skipping admin bootstrap and orphan owner migration")

        if config.enable_local_auth:
            from app.gateway.approval_service import recover_decided_approvals
            await recover_decided_approvals(app)

        from app.gateway.approval_service import recover_orphaned_deliveries
        await recover_orphaned_deliveries(app)

        # Start IM channel service if any channels are configured
        try:
            from app.channels.service import start_channel_service

            channel_service = await start_channel_service(startup_config)
            logger.info("Channel service started: %s", channel_service.get_status())
        except Exception:
            logger.exception("No IM channels configured or channel service failed to start")

        from app.ndt.analysis.worker import NativeAnalysisWorker
        from deerflow.config.paths import get_paths
        from deerflow.persistence.engine import get_session_factory

        native_factory = get_session_factory()
        external_native_worker = os.getenv("NDT_NATIVE_WORKER_EXTERNAL", "").lower() in {"1", "true", "yes"}
        native_worker = NativeAnalysisWorker(native_factory, get_paths()) if native_factory is not None and not external_native_worker else None
        if native_worker:
            await native_worker.start()
        from app.ndt.memory.worker import MemoryWorker
        memory_worker = MemoryWorker(native_factory, startup_config) if native_factory is not None else None
        if memory_worker:
            await memory_worker.start()
        try:
            yield
        finally:
            if memory_worker:
                try:
                    await asyncio.wait_for(memory_worker.close(), timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS)
                except TimeoutError:
                    logger.warning("Memory worker shutdown timed out; leases will expire for recovery")
                except Exception:
                    logger.exception("Memory worker shutdown failed; durable jobs retained")
            if native_worker:
                await native_worker.close()

        # Stop channel service on shutdown (bounded to prevent worker hang)
        try:
            from app.channels.service import stop_channel_service

            await asyncio.wait_for(
                stop_channel_service(),
                timeout=_SHUTDOWN_HOOK_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "Channel service shutdown exceeded %.1fs; proceeding with worker exit.",
                _SHUTDOWN_HOOK_TIMEOUT_SECONDS,
            )
        except Exception:
            logger.exception("Failed to stop channel service")

    logger.info("Shutting down API Gateway")


def create_app() -> FastAPI:
    """Create and configure the FastAPI application.

    Returns:
        Configured FastAPI application instance.
    """
    validate_internal_auth_configuration()
    config = get_gateway_config()
    docs_url = "/docs" if config.enable_docs else None
    redoc_url = "/redoc" if config.enable_docs else None
    openapi_url = "/openapi.json" if config.enable_docs else None

    app = FastAPI(
        title="Agent Base API Gateway",
        description="""
## Agent Base API Gateway

API Gateway for Agent Base - a LangGraph-compatible agent backend with sandbox execution capabilities.

### Features

- **Models Management**: Query and retrieve available AI models
- **MCP Configuration**: Manage Model Context Protocol (MCP) server configurations
- **Memory Management**: Access and manage global memory data for personalized conversations
- **Skills Management**: Query and manage skills and their enabled status
- **Artifacts**: Access thread artifacts and generated files
- **Health Monitoring**: System health check endpoints

### Architecture

LangGraph-compatible requests are routed through nginx to this gateway.
This gateway provides runtime endpoints for agent runs plus custom endpoints for models, MCP configuration, skills, and artifacts.
        """,
        version="0.1.0",
        lifespan=lifespan,
        docs_url=docs_url,
        redoc_url=redoc_url,
        openapi_url=openapi_url,
        openapi_tags=[
            {
                "name": "models",
                "description": "Operations for querying available AI models and their configurations",
            },
            {
                "name": "mcp",
                "description": "Manage Model Context Protocol (MCP) server configurations",
            },
            {
                "name": "memory",
                "description": "Access and manage global memory data for personalized conversations",
            },
            {
                "name": "knowledge",
                "description": "Manage knowledge-base documents for declaration workflows",
            },
            {
                "name": "projects",
                "description": "Manage project workspaces and project-scoped files",
            },
            {
                "name": "ndt",
                "description": "Manage owner-scoped NDT projects and draft deliverables",
            },
            {
                "name": "skills",
                "description": "Manage skills and their configurations",
            },
            {
                "name": "artifacts",
                "description": "Access and download thread artifacts and generated files",
            },
            {
                "name": "uploads",
                "description": "Upload and manage user files for threads",
            },
            {
                "name": "threads",
                "description": "Manage Agent Base thread-local filesystem data",
            },
            {
                "name": "agents",
                "description": "Create and manage custom agents with per-agent config and prompts",
            },
            {
                "name": "channels",
                "description": "Manage IM channel integrations (DingTalk, WeChat, WeCom, Feishu)",
            },
            {
                "name": "assistants-compat",
                "description": "LangGraph Platform-compatible assistants API (stub)",
            },
            {
                "name": "runs",
                "description": "LangGraph Platform-compatible runs lifecycle (create, stream, cancel)",
            },
            {
                "name": "health",
                "description": "Health check and system status endpoints",
            },
        ],
    )

    from app.gateway.auth_middleware import AuthMiddleware
    from app.gateway.csrf_middleware import CSRFMiddleware

    # Internal credentials stay bounded even in explicit no-auth development.
    app.add_middleware(AuthMiddleware, enforce_local_auth=config.enable_local_auth)

    # Channel clients send the same double-submit tokens as browser clients.
    app.add_middleware(CSRFMiddleware, internal_only=not config.enable_local_auth)

    # CORS: the unified nginx endpoint is same-origin by default. Split-origin
    # browser clients must opt in with this explicit Gateway allowlist so CORS
    # and CSRF origin checks share the same source of truth.
    cors_origins = sorted(get_configured_cors_origins())
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    # Include routers
    # Models API is mounted at /api/models
    app.include_router(models.router)

    # MCP API is mounted at /api/mcp
    app.include_router(mcp.router)

    # Memory API is mounted at /api/memory
    app.include_router(memory.router)
    from app.gateway.routers import memory_engineering
    app.include_router(memory_engineering.router)

    # Knowledge API is mounted at /api/knowledge
    app.include_router(knowledge.router)

    from deerflow.config.business_config import legacy_declaration_enabled

    if legacy_declaration_enabled():
        from app.gateway.routers import projects, proposal_drafts

        app.include_router(proposal_drafts.router)
        app.include_router(projects.router)

    # NDT API is mounted at /api/ndt; its authoritative metadata is separate
    # from the legacy project's generic filesystem metadata.
    app.include_router(ndt_projects.router)
    app.include_router(ndt_datasets.router)
    app.include_router(ndt_datasets.demo_router)
    app.include_router(ndt_analysis.router)
    app.include_router(ndt_standards.router)
    app.include_router(ndt_library.router)

    # Exports API is mounted at /api/exports
    app.include_router(exports.router)

    # Skills API is mounted at /api/skills
    app.include_router(skills.router)

    # Artifacts API is mounted at /api/threads/{thread_id}/artifacts
    app.include_router(artifacts.router)

    # Uploads API is mounted at /api/threads/{thread_id}/uploads
    app.include_router(uploads.router)

    # Thread cleanup API is mounted at /api/threads/{thread_id}
    app.include_router(threads.router)

    # Agents API is mounted at /api/agents
    app.include_router(agents.router)

    # Channels API is mounted at /api/channels
    app.include_router(channels.router)

    # Settings API is mounted at /api/settings
    app.include_router(settings.router)

    app.include_router(diagnostics.router)

    # Assistants compatibility API (LangGraph Platform stub)
    app.include_router(assistants_compat.router)

    if config.enable_local_auth:
        # Auth API is mounted at /api/v1/auth only when the built-in user system is enabled.
        from app.gateway.routers import auth

        app.include_router(auth.router)

    # Thread Runs API (LangGraph Platform-compatible runs lifecycle)
    app.include_router(thread_runs.router)

    # Stateless Runs API (stream/wait without a pre-existing thread)
    app.include_router(runs.router)

    @app.get("/health", tags=["health"])
    async def health_check() -> dict[str, str]:
        """Health check endpoint.

        Returns:
            Service health status information.
        """
        return {"status": "healthy", "service": "agent-base-gateway"}

    return app


# Create app instance for uvicorn
app = create_app()
