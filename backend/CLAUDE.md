# CLAUDE.md

## NDT local runtime update

`app/ndt/experts.py` composes SubagentExecutor with scoped NdtTools and scope middleware. Harness accepts optional `extra_middlewares` without importing app modules. Server subagent enablement, concurrency, timeout and recursion budgets apply; children never receive the delegation callback. Child model requests and parent result acceptance revalidate evidence. `ndt_mode` selects the task focus. Prompt assets remain code-owned. Regression: `tests/test_ndt_runtime.py`; real-model Windows check: `scripts/ndt_local_smoke.py` (explicit opt-in, synthetic question, local account credentials saved outside Git).

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

DeerFlow is a LangGraph-based AI super agent system with a full-stack architecture. The backend provides a "super agent" with sandbox execution, persistent memory, subagent delegation, and extensible tool integration - all operating in per-thread isolated environments.

**Architecture**:
- **Gateway API** (port 8001): REST API plus embedded LangGraph-compatible agent runtime
- **Frontend** (port 3000): Next.js web interface
- **Nginx** (port 2026): Unified reverse proxy entry point
- **Provisioner** (port 8002, optional in Docker dev): Started only when sandbox is configured for provisioner/Kubernetes mode

**Runtime**:
- `make dev`, Docker dev, and production all run the agent runtime in Gateway via `RunManager` + `run_agent()` + `StreamBridge` (`packages/harness/deerflow/runtime/`). Nginx exposes that runtime at `/api/langgraph/*` and rewrites it to Gateway's native `/api/*` routers.

**Project Structure**:
```
deer-flow/
├── Makefile                    # Root commands (check, install, dev, stop)
├── config.yaml                 # Main application configuration
├── extensions_config.json      # MCP servers and skills configuration
├── backend/                    # Backend application (this directory)
│   ├── Makefile               # Backend-only commands (dev, gateway, lint)
│   ├── langgraph.json         # LangGraph Studio graph configuration
│   ├── packages/
│   │   └── harness/           # deerflow-harness package (import: deerflow.*)
│   │       ├── pyproject.toml
│   │       └── deerflow/
│   │           ├── agents/            # LangGraph agent system
│   │           │   ├── lead_agent/    # Main agent (factory + system prompt)
│   │           │   ├── middlewares/   # 10 middleware components
│   │           │   ├── memory/        # Memory extraction, queue, prompts
│   │           │   └── thread_state.py # ThreadState schema
│   │           ├── sandbox/           # Sandbox execution system
│   │           │   ├── local/         # Local filesystem provider
│   │           │   ├── sandbox.py     # Abstract Sandbox interface
│   │           │   ├── tools.py       # bash, ls, read/write/str_replace
│   │           │   └── middleware.py  # Sandbox lifecycle management
│   │           ├── subagents/         # Subagent delegation system
│   │           │   ├── builtins/      # general-purpose, bash agents
│   │           │   ├── executor.py    # Background execution engine
│   │           │   └── registry.py    # Agent registry
│   │           ├── tools/builtins/    # Built-in tools (present_files, ask_clarification, view_image)
│   │           ├── mcp/               # MCP integration (tools, cache, client)
│   │           ├── models/            # Model factory with thinking/vision support
│   │           ├── skills/            # Skills discovery, loading, parsing
│   │           ├── config/            # Configuration system (app, model, sandbox, tool, etc.)
│   │           ├── community/         # Community tools (tavily, jina_ai, firecrawl, image_search, aio_sandbox)
│   │           ├── reflection/        # Dynamic module loading (resolve_variable, resolve_class)
│   │           ├── utils/             # Utilities (network, readability)
│   │           └── client.py          # Embedded Python client (DeerFlowClient)
│   ├── app/                   # Application layer (import: app.*)
│   │   ├── gateway/           # FastAPI Gateway API
│   │   │   ├── app.py         # FastAPI application
│   │   │   └── routers/       # FastAPI route modules (models, mcp, memory, skills, uploads, threads, artifacts, agents, channels)
│   │   └── channels/          # IM platform integrations
│   ├── tests/                 # Test suite
│   └── docs/                  # Documentation
├── frontend/                   # Next.js frontend application
└── skills/                     # Agent skills directory
    ├── public/                # Public skills (committed)
    └── custom/                # Custom skills (gitignored)
```

## Important Development Guidelines

### Documentation Update Policy
**CRITICAL: Always update README.md and CLAUDE.md after every code change**

When making code changes, you MUST update the relevant documentation:
- Update `README.md` for user-facing changes (features, setup, usage instructions)
- Update `CLAUDE.md` for development changes (architecture, commands, workflows, internal systems)
- Keep documentation synchronized with the codebase at all times
- Ensure accuracy and timeliness of all documentation

## Commands

**Root directory** (for full application):
```bash
make check      # Check system requirements (nginx is warning-only on native Windows)
make install    # Install all dependencies (frontend + backend)
make dev        # Start all services (Gateway + Frontend + Nginx), with config.yaml preflight
make start      # Start production services locally
make stop       # Stop all services
```

On native Windows, `start.bat` is the preferred entrypoint. It validates the
installed backend/frontend dependency state, installs missing or changed
dependencies, including the base OpenAI-compatible, Anthropic, and DeepSeek
provider adapters, and then launches both services through `start_web_agent.py`.
Government-project data paths are resolved through `GP_AGENT_HOME` and the
individual overrides in `.env`; the admin-only `/api/settings/runtime-paths`
endpoint updates those keys and requires a process restart before they apply.

**Backend directory** (for backend development only):
```bash
make install            # Install backend dependencies
make dev                # Run Gateway API with reload (port 8001)
make gateway            # Run Gateway API only (port 8001)
make test               # Run all backend tests
make test-blocking-io   # Run strict Blockbuster runtime gate on tests/blocking_io/
make lint               # Lint with ruff
make format             # Format code with ruff
```

The `detect-blocking-io` target parses `app/`, `packages/harness/deerflow/`,
and `scripts/` with AST. By default it reports only blocking IO candidates that
are inside async code, reachable from async code in the same file, or reachable
from sync-only `AgentMiddleware` before/after hooks that LangGraph can execute
on the async graph path. It prints a concise summary and writes complete JSON
findings to `.deer-flow/blocking-io-findings.json` at the repository root
(both `make detect-blocking-io` from the repo root and `cd backend && make
detect-blocking-io` resolve to the same repo-root path). JSON findings include
`priority`, `location`, `blocking_call`, `event_loop_exposure`, `reason`, and
`code` for model-assisted or manual review. `priority` is a deterministic
review ordering from operation type, not proof of a bug. Bare-name same-file
calls are resolved by function name, so duplicate helper names in one file can
conservatively over-report async reachability. It is intentionally
informational and is not run from CI in this round.

Regression tests related to Docker/provisioner behavior:
- `tests/test_docker_sandbox_mode_detection.py` (mode detection from `config.yaml`)
- `tests/test_provisioner_kubeconfig.py` (kubeconfig file/directory handling)

Blocking-IO runtime gate (`tests/blocking_io/`):
- Wraps every item under `tests/blocking_io/` with a strict Blockbuster
  context scoped to `app.*` and `deerflow.*` (see
  `tests/support/detectors/blocking_io_runtime.py`). Any sync blocking IO
  call whose stack passes through DeerFlow business code while running on
  the asyncio event loop raises `BlockingError` and fails the test.
- Regression anchors live there: `test_skills_load.py` (locks the
  `asyncio.to_thread` offload around `LocalSkillStorage.load_skills`, fix
  for #1917); `test_sqlite_lifespan.py` (locks the offload around
  SQLite path resolution plus `ensure_sqlite_parent_dir`, fix for #1912);
  `test_jsonl_run_event_store.py` (locks `JsonlRunEventStore`'s async
  API offloading its file IO via `asyncio.to_thread`, fix #3084); and
  `test_uploads_middleware.py` (locks `UploadsMiddleware.abefore_agent`
  offloading the uploads-directory scan off the event loop).
- `test_gate_smoke.py` is a meta-test asserting the gate actually catches
  unoffloaded blocking IO and that the `@pytest.mark.allow_blocking_io`
  opt-out works.
- Coverage boundary: the gate only sees code that test execution actually
  touches. Static AST coverage is a separate concern (out of scope for
  this PR).
- CI: runs on every PR via `.github/workflows/backend-blocking-io-tests.yml`,
  hard-fail.

Boundary check (harness → app import firewall):
- `tests/test_harness_boundary.py` — ensures `packages/harness/deerflow/` never imports from `app.*`

CI runs these regression tests for every pull request via [.github/workflows/backend-unit-tests.yml](../.github/workflows/backend-unit-tests.yml).

## Architecture

### Multi-user isolation invariants

Production Docker runs with `GATEWAY_ENABLE_LOCAL_AUTH=true` and
`AGENT_BASE_STRICT_USER_CONTEXT=true`. Auth middleware is the only authority
for `user_id`: client-supplied runtime context or configurable IDs must never
override the server-stamped identity or route `thread_id`.

- Private filesystem state belongs under
  `Paths.user_dir(user_id)`: threads, projects, proposal drafts, custom agents,
  memory, private knowledge/cache, and tenant logs.
- The configured `AGENT_BASE_KNOWLEDGE_ROOT` is the shared public knowledge
  base. `scope=public` mutations are admin-only; combined search reads only the
  current private root plus the public root and returns result scope.
- Shared models, MCP definitions, Skills, settings, and channel operations are
  admin-managed. Runtime use of those resources remains common to users.
- Thread/run persistence, RunManager memory filtering, MCP session keys,
  sandbox cache/container IDs, locks, Kubernetes hostPath, and PVC subPath must
  all preserve the authenticated user dimension.
- Missing identity must fail closed in strict mode. Explicit `user_id=None` is
  reserved for migration/admin code; ordinary repository and filesystem paths
  must not use it to bypass filtering.
- Operational stdout is shared infrastructure output. Request-time tenant logs
  and audit JSONL files live in `users/{user_id}/logs/` and must not contain
  request bodies, credentials, or another tenant's identifiers.

### Project workspace directories

- `POST /api/projects` accepts an optional `root_path`. Omitting it preserves
  the per-user default project directory; supplying it creates the standard
  `inputs`, `drafts`, `outputs`, `versions`, and `files` subdirectories there.
- `POST /api/projects/directory/select` starts the native directory picker
  before a project record exists and immediately returns a selection ID.
  `GET /api/projects/directory/select/{selection_id}` reports pending,
  selected, cancelled, or error state so the frontend never holds a proxy
  request open while the Windows dialog is active. The dialog uses a topmost
  invisible owner to remain visible when the launcher is backgrounded.
  Successful paths pass through the same source-tree and strict-user-context
  validation used by the existing project directory endpoints.

Migration behavior is implemented in `scripts/migrate_user_isolation.py` and
documented in `../docs/MULTI_USER_ISOLATION.md`. Add isolation tests whenever a
new file store, cache, background queue, session pool, or resource ID is added.

### Harness / App Split

Phase 8 starts with candidate templates in `app.ndt.deliverables`, shared draft
operations in `NdtProjectService`, and the existing ndt_projects HTTP facade.
`ndt-phase-8` adds append-only owner/version-bound review records. Reviews use
the same database revision condition as editing; they keep draft status and
increment the head revision without creating a content version. Approval and
finalization fail closed pending U04/U05/U06 and real analysis acceptance.
NDT Word export MUST pass `allow_images=False`: never resolve arbitrary Markdown
paths or legacy evidence images. Existing Word consumers retain their default.
Exports are draft-only and do not constitute registered formal Export/Artifact
records. Do not expose review or approval through Agent tools. See
`../contracts/ndt/phase8-drafts.md`, `tests/test_ndt_stage8.py` and the real HTTP
probe `../scripts/ndt_stage8_smoke.py`. No frontend or native work in this phase.

Phase 7 uses `app.ndt.agent` through the Gateway factory resolver, after runtime
options and authenticated identity are merged. Only `ndt_action` and
`ask_clarification` are bound; never load generic sandbox/MCP/delegation, uploads,
memory, image or editable-SOUL middleware into this graph. Reuse model factory,
ThreadState, checkpointer, RunManager, journal and streaming. The shipped NDT
Prompt/Skill are mandatory; user tool groups and bootstrap flags cannot widen
the tool list. `ndt-phase-7` adds project-bound conversation/action tables only.
`NdtTools` shares Project/Dataset/Analysis and standards services with HTTP;
DatasetService with `max_file_bytes=None` denies intake for this read consumer.
Each model call rechecks the external-model license for previously read evidence.
Trace stores operational IDs/versions/status/timing, not source bodies or hidden
reasoning. Interrupted processes may leave unknown running actions; do not infer
success or automatically retry. See `../contracts/ndt/phase7-agent.md` and run
`tests/test_ndt_stage7.py`; `ndt-startup` now includes a real Gateway/CSRF/stream
probe with a local scripted OpenAI endpoint, not a production model evaluation.

NDT phase work follows `../docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md` v2.1.0
and the stage reports in `../docs/ndt/stages/`. Phase 1 activates only
owner-scoped `/api/ndt` Project and draft Deliverable contracts. `app.ndt` may
use Harness facilities, but Harness must never import `app.*`; NDT services
must not import Gateway routers. NDT profile/status/version data is stored in
application-owned expand-only tables, never legacy Project generic metadata or
ordinary project files. All NDT writes use `Idempotency-Key`; version-sensitive
writes also use `expected_version`. Legacy Project create/patch/delete must not
bypass these NDT rules. Do not add native-library loading, Dataset
import, review/finalization, or workspace UI before their assigned stages.
Run `python scripts/ndt_baseline.py` from the repository root with the check
name documented in `../docs/ndt/README.md` to use disposable state.

Phase 2 also enables `/api/ndt/standards` and `app.ndt.kb`: explicit standard
metadata/license schemas, deterministic numbered-clause/page/table/figure/annex
ingestion, and fixed-generation authorized reads. `deerflow.knowledge.generations`
reuses KnowledgeIndexEntry and SQLite indexing with `local_only=True`; it seals
JSON, SQLite, sources, clauses and quality results before a single catalog
transaction activates them. Use `readonly=True` for sealed SQLite searches.
Never publish NDT snapshots through the legacy JSON-then-sidecar writer. Private
standards are stored under `Paths.user_dir(owner)/ndt/standards`; public standards
under `Paths.base_dir/ndt_public/standards`, outside generic file/Agent roots.
ProjectStore rejects custom roots overlapping these reserved NDT directories,
including ancestor roots, so generic Project files cannot bypass source licenses.
Each content read rechecks current purpose-specific license restrictions, including
historical generations after rollback. Source hashes identify canonical extracted
page snapshots, not unprovided PDF originals. Builds never call remote models or
embedding providers. Stage 7 Agent registration remains out of scope.
Run `tests/test_ndt_stage2.py` plus existing Knowledge and isolation
regressions; U05 still blocks real-corpus acceptance.

Phase 3 adds `app.ndt.kb.retrieval`, strict `StandardsSearch`/`EvidenceRef`,
`POST /api/ndt/standards/search`, `POST /evidence/read`, version metadata GET,
and status PATCH. Select authenticated private/public roots first; apply all
license/status/applicability constraints before passing `allowed_index_ids` to
SQLite FTS/LIKE/vector candidate selection. The optional allowlist defaults to
None for legacy callers; an empty set denies all. Use readonly generation files
and existing lexical/Feature Hash scores, with pinned JSON fallback only on
SQLite unavailability. Every Evidence read verifies hashes and current purpose
permissions; status policies use `status:<standard_id>` in the existing catalog,
leaving original metadata unchanged. No new database, provider or vector store.
`NDT_SEARCH_ENABLED`, `NDT_SEARCH_RANKING`, `NDT_SEARCH_SEMANTIC_WEIGHT` configure
only this facade. Stage 3 output is source facts/applicability/uncertainty;
engineering interpretation stays empty until its assigned Agent/report phases.
Run `tests/test_ndt_stage3.py` and the existing Knowledge/auth/MCP regressions.
`python scripts/ndt_baseline.py ndt-startup --label <label>` runs real Gateway,
cookie identities and CSRF in disposable state. The existing search evaluator
supports `--ndt-synthetic` and `--ndt`; do not substitute retrieval hits for expert
claim-support labels. Full HTTP/schema/metric semantics are in
`../contracts/ndt/phase3-retrieval.md`; U05 and >=100 expert questions remain open.

Phase 4 enables raw `/api/ndt/projects/{project_id}/datasets` intake through
`app.ndt.datasets`, metadata/validation snapshots and verified downloads. Reuse
the existing upload limits and path helpers; do not convert raw data to Markdown.
U03a supports the explicit bin-oac-f32le-v1 and waveform-csv-v1 profiles in
app.ndt.waveforms: 8192 points, two sensors, 4 us, V, record-start time origin.
Do not infer other device formats, trigger offsets, calibration or record quality.
Validated files support bounded raw previews and reversible BIN-to-CSV export.
U03b software mapping is deferred under plan D11; analysis_ready remains false.
Parameter declarations are annotations, not parser controls, and require explicit
value/unit/source; each validation is an immutable version with expected_version
and Idempotency-Key. `ndt-phase-4` only adds `ndt_dataset_versions`; preserve all
phase 1 tables and revisions. Raw bytes live in the reserved owner `ndt/datasets`
root, outside Project/thread/Agent roots. Never delete published bytes after an
ambiguous SQL commit. Unregistered crash remnants are retained pending U07 cleanup
policy; retries safely recover the business request. `NDT_DATASET_IMPORT_ENABLED=false`
closes new intake without deleting history. Run `tests/test_ndt_stage4.py`,
`tests/test_ndt_waveforms.py`, existing
upload/auth/path regressions and `ndt-startup` for real HTTP/CSRF/thread-deletion
coverage. See `../contracts/ndt/phase4-datasets.md`; stage 5 remains gated.

Phase 5 starts with `app.ndt.analysis` admission only, under plan v2.1.1 D11.
`GET /api/ndt/capabilities` advertises no recipes; authenticated submission at
`POST /api/ndt/projects/{project_id}/analyses` resolves the exact owner-scoped
Dataset version and verifies its raw object before rejecting invalid inputs or
unavailable software. U01/U02/U03b/U04 remain open. No flag may unlock execution,
and rejected calls create no task/idempotency/result records. Implement the later
native worker against the existing analysis tables after real materials arrive.
Run `tests/test_ndt_stage5.py` and the extended `ndt-startup` Cookie/CSRF probe.
See `../contracts/ndt/phase5-analysis.md`; this is not full Phase 5 acceptance.

Phase 6 starts with owner-scoped analysis list/status/cancel on the same tables.
`AnalysisService` rechecks Project and task ownership before cancellation replay.
`NdtRepository.cancel_analysis_idempotently` commits a conditional revision/state
update and its replay snapshot in one transaction. A queued request can become
cancelled only when it has no attempt; running becomes cancel_requested without
altering an attempt or claiming a process has stopped. Preserve unknown states.
Never use this endpoint as proof of native termination. The eventual worker must
share the request revision boundary and add attempt/lease fencing and stop proof.
No admission unlock, new queue, migration or production capacity defaults are
introduced; U07 remains explicitly TBD. Run `tests/test_ndt_stage6.py`, related NDT
and auth regressions, and `ndt-startup`. Its `ndt_stage6_smoke.py` probe uses two
real Gateway processes sharing disposable SQLite, real Cookie/CSRF and synthetic
task records; it does not verify a native worker. See
`../contracts/ndt/phase6-task-control.md` and `../docs/ndt/stages/06-report.md`.

The backend is split into two layers with a strict dependency direction:

- **Harness** (`packages/harness/deerflow/`): Publishable agent framework package (`deerflow-harness`). Import prefix: `deerflow.*`. Contains agent orchestration, tools, sandbox, models, MCP, skills, config — everything needed to build and run agents.
- **App** (`app/`): Unpublished application code. Import prefix: `app.*`. Contains the FastAPI Gateway API and IM channel integrations (DingTalk, WeChat, WeCom, Feishu).

**Dependency rule**: App imports deerflow, but deerflow never imports app. This boundary is enforced by `tests/test_harness_boundary.py` which runs in CI.

**Import conventions**:
```python
# Harness internal
from deerflow.agents import make_lead_agent
from deerflow.models import create_chat_model

# App internal
from app.gateway.app import app
from app.channels.service import start_channel_service

# App → Harness (allowed)
from deerflow.config import get_app_config

# Harness → App (FORBIDDEN — enforced by test_harness_boundary.py)
# from app.gateway.routers.uploads import ...  # ← will fail CI
```

### Agent System

**Lead Agent** (`packages/harness/deerflow/agents/lead_agent/agent.py`):
- Entry point: `make_lead_agent(config: RunnableConfig)` registered in `langgraph.json`
- Dynamic model selection via `create_chat_model()` with thinking/vision support
- Tools loaded via `get_available_tools()` - combines sandbox, built-in, MCP, community, and subagent tools
- System prompt generated by `apply_prompt_template()` with skills, memory, and subagent instructions

**ThreadState** (`packages/harness/deerflow/agents/thread_state.py`):
- Extends `AgentState` with: `sandbox`, `thread_data`, `title`, `artifacts`, `todos`, `uploaded_files`, `viewed_images`
- Uses custom reducers: `merge_artifacts` (deduplicate), `merge_viewed_images` (merge/clear)

**Runtime Configuration** (via `config.configurable`):
- `thinking_enabled` - Enable model's extended thinking
- `model_name` - Select specific LLM model
- `is_plan_mode` - Enable TodoList middleware
- `subagent_enabled` - Enable task delegation tool

### Middleware Chain

Lead-agent middlewares are assembled in strict append order across `packages/harness/deerflow/agents/middlewares/tool_error_handling_middleware.py` (`build_lead_runtime_middlewares`) and `packages/harness/deerflow/agents/lead_agent/agent.py` (`_build_middlewares`):

1. **ThreadDataMiddleware** - Creates per-thread directories under the user's isolation scope (`backend/.deer-flow/users/{user_id}/threads/{thread_id}/user-data/{workspace,uploads,outputs}`); resolves `user_id` via `get_effective_user_id()` (falls back to `"default"` in no-auth mode); Web UI thread deletion now follows LangGraph thread removal with Gateway cleanup of the local thread directory
2. **UploadsMiddleware** - Tracks and injects newly uploaded files into conversation
3. **SandboxMiddleware** - Acquires sandbox, stores `sandbox_id` in state
4. **DanglingToolCallMiddleware** - Injects placeholder ToolMessages for AIMessage tool_calls that lack responses (e.g., due to user interruption), including raw provider tool-call payloads preserved only in `additional_kwargs["tool_calls"]`
5. **LLMErrorHandlingMiddleware** - Normalizes provider/model invocation failures into recoverable assistant-facing errors before later middleware/tool stages run
6. **GuardrailMiddleware** - Pre-tool-call authorization via pluggable `GuardrailProvider` protocol (optional, if `guardrails.enabled` in config). Evaluates each tool call and returns error ToolMessage on deny. Three provider options: built-in `AllowlistProvider` (zero deps), OAP policy providers (e.g. `aport-agent-guardrails`), or custom providers. See [docs/GUARDRAILS.md](docs/GUARDRAILS.md) for setup, usage, and how to implement a provider.
7. **SandboxAuditMiddleware** - Audits sandboxed shell/file operations for security logging before tool execution continues
8. **ToolErrorHandlingMiddleware** - Converts tool exceptions into error `ToolMessage`s so the run can continue instead of aborting
9. **SummarizationMiddleware** - Context reduction when approaching token limits (optional, if enabled)
10. **TodoListMiddleware** - Task tracking with `write_todos` tool (optional, if plan_mode)
11. **TokenUsageMiddleware** - Records token usage metrics when token tracking is enabled (optional); subagent usage is cached by `tool_call_id` only while token usage is enabled and merged back into the dispatching AIMessage by message position rather than message id
12. **TitleMiddleware** - Auto-generates thread title after first complete exchange and normalizes structured message content before prompting the title model
13. **MemoryMiddleware** - Queues conversations for async memory update (filters to user + final AI responses)
14. **ViewImageMiddleware** - Injects base64 image data before LLM call (conditional on vision support)
15. **DeferredToolFilterMiddleware** - Hides deferred (MCP) tool schemas from the bound model using a build-time deferred-name set + catalog hash, reading per-thread promotions from `ThreadState.promoted` (hash-scoped, no ContextVar); a tool becomes bound on subsequent turns after `tool_search` returns its schema (optional, if `tool_search.enabled`)
16. **SubagentLimitMiddleware** - Truncates excess `task` tool calls from model response to enforce `MAX_CONCURRENT_SUBAGENTS` limit (optional, if `subagent_enabled`)
17. **LoopDetectionMiddleware** - Detects repeated tool-call loops; hard-stop responses clear both structured `tool_calls` and raw provider tool-call metadata before forcing a final text answer
18. **ClarificationMiddleware** - Intercepts `ask_clarification` tool calls, interrupts via `Command(goto=END)` (must be last)

### Configuration System

**Main Configuration** (`config.yaml`):

Setup: Copy `config.example.yaml` to `config.yaml` in the **project root** directory.

**Config Versioning**: `config.example.yaml` has a `config_version` field. On startup, `AppConfig.from_file()` compares user version vs example version and emits a warning if outdated. Missing `config_version` = version 0. Run `make config-upgrade` to auto-merge missing fields. When changing the config schema, bump `config_version` in `config.example.yaml`.

**Config Caching**: `get_app_config()` caches the parsed config, but automatically reloads it when the resolved config path changes or the file's mtime increases. This keeps Gateway and LangGraph reads aligned with `config.yaml` edits without requiring a manual process restart.

**Config Hot-Reload Boundary**: Gateway dependencies route through `get_app_config()` on every request, so per-run fields like `models[*].max_tokens`, `summarization.*`, `title.*`, `memory.*`, `subagents.*`, `tools[*]`, and the agent system prompt pick up `config.yaml` edits on the next message. `AppConfig` is intentionally **not** cached on `app.state` — `lifespan()` keeps a local `startup_config` variable for one-shot bootstrap work and passes it to `langgraph_runtime(app, startup_config)`.

Infrastructure fields are **restart-required**. The authoritative list lives in `packages/harness/deerflow/config/reload_boundary.py::STARTUP_ONLY_FIELDS` and is mirrored by the standardised `"startup-only:"` prefix on the corresponding `Field(description=...)` in `AppConfig`, so IDE hover on those fields surfaces the reason inline (no need to context-switch into this table). Currently registered: `database`, `checkpointer`, `run_events`, `stream_bridge`, `sandbox`, `log_level`, `channels`. Adding a new restart-required field requires updating the registry; drift is pinned by `tests/test_reload_boundary.py`.

Configuration priority:
1. Explicit `config_path` argument
2. `AGENT_BASE_CONFIG_PATH` environment variable
3. `DEER_FLOW_CONFIG_PATH` environment variable (legacy fallback)
4. `config.yaml` in current directory (backend/)
5. `config.yaml` in parent directory (project root - **recommended location**)

Config values starting with `$` are resolved as environment variables (e.g., `$OPENAI_API_KEY`).
Production Compose uses the stable `agent-base` project name. Its Gateway
`config.yaml` bind mount must remain read-write because admin model, knowledge-
model, and PDF-parser settings persist to that file; deployment startup must
reject a host config file that the deployment user cannot write. Other static
mounts remain read-only. `_write_raw_config()` converts read-only/permission
failures to an actionable HTTP 503 instead of leaking an unhandled ASGI 500.
`ModelConfig` also declares `use_responses_api` and `output_version` so OpenAI `/v1/responses` can be enabled explicitly while still using `langchain_openai:ChatOpenAI`.
`ModelConfig.provider` is settings/management metadata. The model factory must
exclude it from constructor and request kwargs; provider routing is determined
by `use` and provider-specific endpoint fields such as `base_url`.

**Extensions Configuration** (`extensions_config.json`):

MCP servers and skills are configured together in `extensions_config.json` in project root:

Configuration priority:
1. Explicit `config_path` argument
2. `AGENT_BASE_EXTENSIONS_CONFIG_PATH` environment variable
3. `DEER_FLOW_EXTENSIONS_CONFIG_PATH` environment variable (legacy fallback)
4. `extensions_config.json` in current directory (backend/)
5. `extensions_config.json` in parent directory (project root - **recommended location**)

### Gateway API (`app/gateway/`)

FastAPI application on port 8001 with health check at `GET /health`. Set `GATEWAY_ENABLE_DOCS=false` to disable `/docs`, `/redoc`, and `/openapi.json` in production (default: enabled). Built-in local auth is optional in Agent Base: set `GATEWAY_ENABLE_LOCAL_AUTH=true` to mount `/api/v1/auth`, initialize the `users` table, enable admin setup, and enforce owner isolation. Set frontend `NEXT_PUBLIC_ENABLE_LOCAL_AUTH=true` at the same time so Web routes use the login/setup flow.

Local password accounts use a last-login-wins session contract. After password verification, `SQLiteUserRepository.rotate_token_version()` atomically increments `users.token_version`; only the JWT carrying the latest value is accepted across all Gateway workers. Older cookies receive structured `401 {code: "session_replaced"}` responses. The workspace auth gate polls `/api/v1/auth/me` every five seconds, including background tabs, and shows a blocking re-login dialog when another browser/device replaces the session. Password changes and admin resets keep the same monotonic version invariant. Do not replace the atomic database update with a read-modify-write sequence, which would allow concurrent logins to share one version.

CORS is same-origin by default when requests enter through nginx on port 2026. Split-origin or port-forwarded browser clients must opt in with `GATEWAY_CORS_ORIGINS` (comma-separated exact origins). When built-in local auth is enabled, Gateway `CORSMiddleware` and `CSRFMiddleware` both read that variable so browser CORS and auth-origin checks stay aligned.

**Routers**:

| Router | Endpoints |
|--------|-----------|
| **Models** (`/api/models`) | `GET /` - list models; `GET /{name}` - model details |
| **MCP** (`/api/mcp`) | `GET /config` - get config; `PUT /config` - update config (saves to extensions_config.json) |
| **Skills** (`/api/skills`) | `GET /` - list skills; `GET /{name}` - details; `PUT /{name}` - update enabled; `POST /install` - install from .skill archive (accepts standard optional frontmatter like `version`, `author`, `compatibility`) |
| **Memory** (`/api/memory`) | `GET /` - memory data; `POST /reload` - force reload; `GET /config` - config; `GET /status` - config + data |
| **Uploads** (`/api/threads/{id}/uploads`) | `POST /` - upload files (auto-converts PDF/PPT/Excel/Word); `GET /list` - list; `DELETE /{filename}` - delete |
| **Threads** (`/api/threads/{id}`) | `DELETE /` - remove DeerFlow-managed local thread data after LangGraph thread deletion; unexpected failures are logged server-side and return a generic 500 detail |
| **Artifacts** (`/api/threads/{id}/artifacts`) | `GET /` - list up to 500 current-thread output files with metadata and download URLs; `GET /{path}` - serve artifacts; active content types (`text/html`, `application/xhtml+xml`, `image/svg+xml`) are always forced as download attachments to reduce XSS risk; `?download=true` still forces download for other file types. Listing resolves the authenticated user's thread output root and offloads recursive filesystem scanning from the event loop. |
| **Thread Runs** (`/api/threads/{id}/runs`) | `POST /` - create background run; `POST /stream` - create + SSE stream; `POST /wait` - create + block; `GET /` - list runs; `GET /{rid}` - run details; `POST /{rid}/cancel` - cancel; `GET /{rid}/join` - join SSE; `GET /{rid}/messages` - paginated messages `{data, has_more}`; `GET /{rid}/events` - full event stream; `GET /../messages` - thread messages; `GET /../token-usage` - aggregate tokens |
| **Runs** (`/api/runs`) | `POST /stream` - stateless run + SSE; `POST /wait` - stateless run + block; `GET /{rid}/messages` - paginated messages by run_id `{data, has_more}` (cursor: `after_seq`/`before_seq`) |

**RunManager / RunStore contract**:
- `RunManager.get()` is async; direct callers must `await` it.
- When a persistent `RunStore` is configured, `get()` and `list_by_thread()` hydrate historical runs from the store. In-memory records win for the same `run_id` so task, abort, and stream-control state stays attached to active local runs.
- `cancel()` and `create_or_reject(..., multitask_strategy="interrupt"|"rollback")` persist interrupted status through `RunStore.update_status()`, matching normal `set_status()` transitions.
- Store-only hydrated runs are readable history. If the current worker has no in-memory task/control state for that run, cancellation APIs can return 409 because this worker cannot stop the task.
- `POST /wait` (both thread-scoped and `/api/runs/wait`) drains the stream bridge via `wait_for_run_completion()` instead of bare `await record.task`, so it honours the run's `on_disconnect` setting and cancels the background run on real client disconnect rather than returning a stale checkpoint (issue #3265).

Proxied through nginx: `/api/langgraph/*` → Gateway LangGraph-compatible runtime, all other `/api/*` → Gateway REST APIs.

### Sandbox System (`packages/harness/deerflow/sandbox/`)

**Interface**: Abstract `Sandbox` with `execute_command`, `read_file`, `write_file`, `list_dir`
**Provider Pattern**: `SandboxProvider` with `acquire`, `acquire_async`, `get`, `release` lifecycle. Async agent/tool paths call async sandbox lifecycle hooks so Docker sandbox creation, discovery, cross-process locking, readiness polling, and release stay off the event loop.
**Implementations**:
- `LocalSandboxProvider` - Local filesystem execution. `acquire(thread_id)` returns a per-thread `LocalSandbox` (id `local:{thread_id}`) whose `path_mappings` resolve `/mnt/user-data/{workspace,uploads,outputs}` and `/mnt/acp-workspace` to that thread's host directories, so the public `Sandbox` API honours the `/mnt/user-data` contract uniformly with AIO. `acquire()` / `acquire(None)` keeps the legacy generic singleton (id `local`) for callers without a thread context. Per-thread sandboxes are held in an LRU cache (default 256 entries) guarded by a `threading.Lock`.
- `AioSandboxProvider` (`packages/harness/deerflow/community/`) - Docker-based isolation

**Virtual Path System**:
- Agent sees: `/mnt/user-data/{workspace,uploads,outputs}`, `/mnt/skills`
- Physical: `backend/.deer-flow/users/{user_id}/threads/{thread_id}/user-data/...`, `deer-flow/skills/`
- Translation: `LocalSandboxProvider` builds per-thread `PathMapping`s for the user-data prefixes at acquire time; `tools.py` keeps `replace_virtual_path()` / `replace_virtual_paths_in_command()` as a defense-in-depth layer (and for path validation). AIO has the directories volume-mounted at the same virtual paths inside its container, so both implementations accept `/mnt/user-data/...` natively.
- Detection: `is_local_sandbox()` accepts both `sandbox_id == "local"` (legacy / no-thread) and `sandbox_id.startswith("local:")` (per-thread)

**Sandbox Tools** (in `packages/harness/deerflow/sandbox/tools.py`):
- `bash` - Execute commands with path translation and error handling
- `ls` - Directory listing (tree format, max 2 levels)
- `read_file` - Read file contents with optional line range
- `write_file` - Write/append to files, creates directories; overwrites by default and exposes the `append` argument in the model-facing schema for end-of-file writes
- `str_replace` - Substring replacement (single or all occurrences); same-path serialization is scoped to `(sandbox.id, path)` so isolated sandboxes do not contend on identical virtual paths inside one process

### Subagent System (`packages/harness/deerflow/subagents/`)

**Built-in Agents**: `general-purpose` (all tools except `task`) and `bash` (command specialist)
**Execution**: `_scheduler_pool` has 6 host workers and submits each task to one persistent isolated asyncio loop; `_ProcessSubagentCapacityGate` applies the hot-reloadable process-wide execution limit (default 4).
**Concurrency**: `SubagentLimitMiddleware` enforces the execution-mode response limit (standard 3, deep 4 by default). `subagents.enabled` is the global authorization switch; callers may disable delegation but cannot override a disabled global switch.
**Budgets**: `ToolCallBudgetMiddleware` hard-limits configured subagent tools (default: `web_search=2`, `web_fetch=3`, `web_extract=1`), and subagents also receive `LoopDetectionMiddleware`. Per-agent timeout/turn settings remain configurable.
**Flow**: `task()` tool → `SubagentExecutor` → process capacity gate → persistent isolated loop → poll 5s → SSE events → result
**Events**: `task_started`, `task_running`, `task_completed`/`task_failed`/`task_timed_out`
**Deferred MCP tools** (if `tool_search.enabled`): `SubagentExecutor._build_initial_state` assembles deferral after policy filtering via the shared `assemble_deferred_tools` (fail-closed), appends the `tool_search` tool, injects the `<available-deferred-tools>` section into the subagent's `SystemMessage`, and threads the setup to `_create_agent`, which attaches `DeferredToolFilterMiddleware` through `build_subagent_runtime_middlewares(deferred_setup=...)`. Subagents thus withhold full MCP schemas until promotion, same as the lead agent; each task run gets a fresh `ThreadState` so promotion is isolated per run

**Government-project heterogeneous experts**:
- `expert_contract.py` defines capability ownership/exclusions and a common evidence-bearing handoff format for the eight declaration experts; these names are capability boundaries, not role-playing personas.
- `task_tool` wraps expert assignments with `project_id`, `project_name`, and `applicant_id`; `SubagentExecutor` propagates safe runtime scope to expert tools.
- Decompose into orthogonal deliverables. Repeating one broad question across agents is allowed only as explicit high-risk independent verification; repeated model claims are not majority-vote truth.
- The proposal writer has no web tools and may only transform supplied decisions/evidence. The compliance reviewer is read-only (no draft-save tool) and uses a different configured model to reduce correlated errors.
- Lead synthesis resolves conflicts by authority/applicability and builds an evidence-to-claim matrix before writing; unresolved eligibility, budget, or technical-route conflicts must remain visible.

### Tool System (`packages/harness/deerflow/tools/`)

`get_available_tools(groups, include_mcp, model_name, subagent_enabled)` assembles:
1. **Config-defined tools** - Resolved from `config.yaml` via `resolve_variable()`
2. **MCP tools** - From enabled MCP servers (lazy initialized, cached with mtime invalidation)
3. **Built-in tools**:
   - `present_files` - Make output files visible to user (only `/mnt/user-data/outputs`)
   - `ask_clarification` - Request clarification (intercepted by ClarificationMiddleware → interrupts)
   - `view_image` - Read image as base64 (added only if model supports vision)
   - `setup_agent` - Bootstrap-only: persist a brand-new custom agent's `SOUL.md` and `config.yaml`. Bound only when `is_bootstrap=True`.
   - `update_agent` - Custom-agent-only: persist self-updates to the current agent's `SOUL.md` / `config.yaml` from inside a normal chat (partial update + atomic write). Bound when `agent_name` is set and `is_bootstrap=False`.
4. **Subagent tool** (if enabled):
   - `task` - Delegate to subagent (description, prompt, subagent_type)

**Community tools** (`packages/harness/deerflow/community/`):
- `tavily/` - Web search (5 results default) and web fetch (4KB limit)
- `jina_ai/` - Web fetch via Jina reader API with readability extraction
- `firecrawl/` - Web scraping via Firecrawl API

**ACP agent tools**:
- `invoke_acp_agent` - Invokes external ACP-compatible agents from `config.yaml`
- ACP launchers must be real ACP adapters. The standard `codex` CLI is not ACP-compatible by itself; configure a wrapper such as `npx -y @zed-industries/codex-acp` or an installed `codex-acp` binary
- Missing ACP executables now return an actionable error message instead of a raw `[Errno 2]`
- Each ACP agent uses a per-thread workspace at `{base_dir}/users/{user_id}/threads/{thread_id}/acp-workspace/`. The workspace is accessible to the lead agent via the virtual path `/mnt/acp-workspace/` (read-only). In docker sandbox mode, the directory is volume-mounted into the container at `/mnt/acp-workspace` (read-only); in local sandbox mode, path translation is handled by `tools.py`
- `image_search/` - Image search via DuckDuckGo

### MCP System (`packages/harness/deerflow/mcp/`)

- Uses `langchain-mcp-adapters` `MultiServerMCPClient` for multi-server management
- **Lazy initialization**: Tools loaded on first use via `get_cached_mcp_tools()`
- **Cache invalidation**: Detects config file changes via mtime comparison
- **Transports**: stdio (command-based), SSE, HTTP
- **OAuth (HTTP/SSE)**: Supports token endpoint flows (`client_credentials`, `refresh_token`) with automatic token refresh + Authorization header injection
- **Runtime updates**: Gateway API saves to extensions_config.json; the Gateway-embedded runtime detects changes via mtime

### Skills System (`packages/harness/deerflow/skills/`)

- **Location**: `deer-flow/skills/{public,custom}/`
- **Format**: Directory with `SKILL.md` (YAML frontmatter: name, description, license, allowed-tools)
- **Loading**: `load_skills()` recursively scans `skills/{public,custom}` for `SKILL.md`, parses metadata, and reads enabled state from extensions_config.json
- **Injection**: Enabled skills listed in agent system prompt with container paths
- **Installation**: `POST /api/skills/install` extracts .skill ZIP archive to custom/ directory

### Model Factory (`packages/harness/deerflow/models/factory.py`)

- `create_chat_model(name, thinking_enabled)` instantiates LLM from config via reflection
- Supports `thinking_enabled` flag with per-model `when_thinking_enabled` overrides
- Supports vLLM-style thinking toggles via `when_thinking_enabled.extra_body.chat_template_kwargs.enable_thinking` for Qwen reasoning models, while normalizing legacy `thinking` configs for backward compatibility
- Supports `supports_vision` flag for image understanding models
- Preserves `provider` for settings metadata but never forwards it to provider clients
- Config values starting with `$` resolved as environment variables
- Missing provider modules surface actionable install hints from reflection resolvers (for example `uv add langchain-google-genai`)

### vLLM Provider (`packages/harness/deerflow/models/vllm_provider.py`)

- `VllmChatModel` subclasses `langchain_openai:ChatOpenAI` for vLLM 0.19.0 OpenAI-compatible endpoints
- Preserves vLLM's non-standard assistant `reasoning` field on full responses, streaming deltas, and follow-up tool-call turns
- Designed for configs that enable thinking through `extra_body.chat_template_kwargs.enable_thinking` on vLLM 0.19.0 Qwen reasoning models, while accepting the older `thinking` alias

### IM Channels System (`app/channels/`)

Bridges external messaging platforms (DingTalk, WeChat, WeCom, Feishu) to the DeerFlow agent via Gateway's LangGraph-compatible API.


**Architecture**: Channels communicate with Gateway through the `langgraph-sdk` HTTP client (same as the frontend), ensuring threads are created and managed server-side. The internal SDK client injects process-local internal auth plus a matching CSRF cookie/header pair so Gateway accepts state-changing thread/run requests from channel workers without relying on browser session cookies.

**Components**:
- `message_bus.py` - Async pub/sub hub (`InboundMessage` → queue → dispatcher; `OutboundMessage` → callbacks → channels)
- `store.py` - JSON-file persistence mapping `channel_name:chat_id[:topic_id]` → `thread_id` (keys are `channel:chat` for root conversations and `channel:chat:topic` for threaded conversations)
- `manager.py` - Core dispatcher: creates threads via `client.threads.create()`, routes commands, uses `client.runs.wait()` for final-response channels, and uses `client.runs.stream(["messages-tuple", "values"])` for Feishu incremental outbound updates
- `base.py` - Abstract `Channel` base class (start/stop/send lifecycle)
- `service.py` - Manages lifecycle of all configured channels from `config.yaml`
- `dingtalk.py` / `feishu.py` / `wechat.py` / `wecom.py` - Platform-specific implementations (`feishu.py` tracks the running card `message_id` in memory and patches the same card in place; `dingtalk.py` optionally uses AI Card streaming for in-place updates when `card_template_id` is configured)

**Message Flow**:
1. External platform -> Channel impl -> `MessageBus.publish_inbound()`
2. `ChannelManager._dispatch_loop()` consumes from queue
3. For chat: look up/create thread through Gateway's LangGraph-compatible API
4. Feishu chat: `runs.stream()` → accumulate AI text → publish multiple outbound updates (`is_final=False`) → publish final outbound (`is_final=True`)
5. WeChat chat: `runs.wait()` → extract final response → publish outbound
6. Feishu channel sends one running reply card up front, then patches the same card for each outbound update (card JSON sets `config.update_multi=true` for Feishu's patch API requirement)
7. DingTalk AI Card mode (when `card_template_id` configured): `runs.stream()` → create card with initial text → stream updates via `PUT /v1.0/card/streaming` → finalize on `is_final=True`. Falls back to `sampleMarkdown` if card creation or streaming fails
8. For commands (`/new`, `/status`, `/models`, `/memory`, `/help`): handle locally or query Gateway API
9. Outbound → channel callbacks → platform reply

**Configuration** (`config.yaml` -> `channels`):
- `langgraph_url` - LangGraph-compatible Gateway API base URL (default: `http://localhost:8001/api`)
- `gateway_url` - Gateway API URL for auxiliary commands (default: `http://localhost:8001`)
- In Docker Compose, IM channels run inside the `gateway` container, so `localhost` points back to that container. Use `http://gateway:8001/api` for `langgraph_url` and `http://gateway:8001` for `gateway_url`, or set `AGENT_BASE_CHANNELS_LANGGRAPH_URL` / `AGENT_BASE_CHANNELS_GATEWAY_URL` (`DEER_FLOW_CHANNELS_*` remains a legacy fallback).
- Per-channel configs: `dingtalk` (client_id, client_secret, optional `card_template_id` for AI Card streaming), `feishu` (app_id, app_secret), `wechat` (bot_token), `wecom` (bot_id, bot_secret)


### Memory System (`packages/harness/deerflow/agents/memory/`)

**Components**:
- `updater.py` - LLM-based memory updates with fact extraction, whitespace-normalized fact deduplication (trims leading/trailing whitespace before comparing), and atomic file I/O
- `queue.py` - Debounced update queue (per-thread deduplication, configurable wait time); captures `user_id` at enqueue time so it survives the `threading.Timer` boundary
- `prompt.py` - Prompt templates for memory updates
- `storage.py` - File-based storage with per-user isolation; cache keyed by `(user_id, agent_name)` tuple
- `project.py` - Strict project memory isolated at `{base_dir}/users/{user_id}/projects/{project_id}/memory.json`

**Per-User Isolation**:
- Memory is stored per-user at `{base_dir}/users/{user_id}/memory.json`
- Per-agent per-user memory at `{base_dir}/users/{user_id}/agents/{agent_name}/memory.json`
- Custom agent definitions (`SOUL.md` + `config.yaml`) are also per-user at `{base_dir}/users/{user_id}/agents/{agent_name}/`. The legacy shared layout `{base_dir}/agents/{agent_name}/` remains read-only fallback for unmigrated installations
- `user_id` is resolved via `get_effective_user_id()` from `deerflow.runtime.user_context`
- In no-auth mode, `user_id` defaults to `"default"` (constant `DEFAULT_USER_ID`)
- Absolute `storage_path` in config opts out of per-user isolation
- **Migration**: Run `PYTHONPATH=. python scripts/migrate_user_isolation.py` to move legacy `memory.json`, `threads/`, and `agents/` into per-user layout. Supports `--dry-run` (preview changes) and `--user-id USER_ID` (assign unowned legacy data to a user, defaults to `default`).

**Data Structure** (stored in `{base_dir}/users/{user_id}/memory.json`):
- **User Context**: `workContext`, `personalContext`, `topOfMind` (1-3 sentence summaries)
- **History**: `recentMonths`, `earlierContext`, `longTermBackground`
- **Facts**: Discrete facts with `id`, `content`, `category` (preference/knowledge/context/behavior/goal), `confidence` (0-1), `createdAt`, `source`

**Workflow**:
1. `MemoryMiddleware` filters messages (user inputs + final AI responses), captures `user_id` via `get_effective_user_id()`, and queues conversation with the captured `user_id`
2. Queue debounces (30s default), batches updates, deduplicates per-thread
3. Background thread invokes LLM to extract context updates and facts, using the stored `user_id` (not the contextvar, which is unavailable on timer threads)
4. Applies updates atomically (temp file + rename) with cache invalidation, skipping duplicate fact content before append
5. Next interaction injects top 15 facts + context into `<memory>` tags in system prompt

**Government-project memory rules**:
- `government-project-declaration` requires `project_id`; without it, middleware skips both update and legacy-memory injection.
- Project memory contains `confirmedFacts`, `workingAssumptions`, and scalar `workflowState`. Automatic LLM extraction reads user-authored messages only and can write only `workingAssumptions`; any model-returned `confirmedFacts` field is ignored.
- Dynamic context injects `<project_memory>` with explicit verified-versus-unverified labels. Project tasks also carry `applicant_id`; cross-project fallback and cross-project aggregation are forbidden.
- Dream-memory distillation, offline clustering, and cross-project consolidation are not implemented in this phase.

Focused regression coverage for the updater lives in `backend/tests/test_memory_updater.py`.

**Configuration** (`config.yaml` → `memory`):
- `enabled` / `injection_enabled` - Master switches
- `storage_path` - Path to memory.json (absolute path opts out of per-user isolation)
- `debounce_seconds` - Wait time before processing (default: 30)
- `model_name` - LLM for updates (null = default model)
- `max_facts` / `fact_confidence_threshold` - Fact storage limits (100 / 0.7)
- `max_injection_tokens` - Token limit for prompt injection (2000)

### Reflection System (`packages/harness/deerflow/reflection/`)

- `resolve_variable(path)` - Import module and return variable (e.g., `module.path:variable_name`)
- `resolve_class(path, base_class)` - Import and validate class against base class

### Tracing System (`packages/harness/deerflow/tracing/`)

LangSmith and Langfuse are both supported. The wiring lives in two layers:

- `factory.py::build_tracing_callbacks()` — returns the LangChain `CallbackHandler` list for the providers currently enabled via env vars (`LANGSMITH_TRACING`, `LANGFUSE_TRACING`, etc.). The handlers are attached at the **graph invocation root** for in-graph runs (`make_lead_agent` and `DeerFlowClient.stream` both append them to `config["callbacks"]` before invoking the graph) so a single run produces one trace with all node / LLM / tool calls as child spans. Standalone callers — anything that invokes a model outside such a graph (e.g. `MemoryUpdater`) — keep `create_chat_model`'s default `attach_tracing=True`, which falls back to model-level callback attachment.
- `metadata.py::build_langfuse_trace_metadata()` — builds the Langfuse-reserved trace attributes for `RunnableConfig.metadata`. The Langfuse v4 `langchain.CallbackHandler` lifts these onto the root trace (see its `_parse_langfuse_trace_attributes`), but only when it sees `on_chain_start(parent_run_id=None)` — which is why the callbacks have to live at the graph root, not the model.

**Trace-attribute injection points**: both `runtime/runs/worker.py::run_agent` (gateway path) and `client.py::DeerFlowClient.stream` (embedded path) merge the metadata into `config["metadata"]` right before constructing the graph. Caller-supplied keys win via `setdefault`, so an external `session_id` override is preserved. Field mapping:

| Langfuse field         | Source                                       |
|-----------------------|----------------------------------------------|
| `langfuse_session_id` | LangGraph `thread_id`                         |
| `langfuse_user_id`    | `get_effective_user_id()` (`default` in no-auth) |
| `langfuse_trace_name` | `RunRecord.assistant_id` / client `agent_name` (defaults to `lead-agent`) |
| `langfuse_tags`       | `env:<AGENT_BASE_ENV>` + `model:<model_name>` |

Returns `{}` when Langfuse is not in the enabled providers — LangSmith-only deployments are unaffected. Set `AGENT_BASE_ENV` to tag traces by deployment environment; `DEER_FLOW_ENV` and `ENVIRONMENT` remain supported as fallbacks. Tests live in `tests/test_tracing_factory.py`, `tests/test_tracing_metadata.py`, `tests/test_worker_langfuse_metadata.py`, and `tests/test_client_langfuse_metadata.py`.

### Config Schema

**`config.yaml`** key sections:
- `models[]` - LLM configs with `use` class path, `supports_thinking`, `supports_vision`, provider-specific fields
- vLLM reasoning models should use `deerflow.models.vllm_provider:VllmChatModel`; for Qwen-style parsers prefer `when_thinking_enabled.extra_body.chat_template_kwargs.enable_thinking`, and DeerFlow will also normalize the older `thinking` alias
- `tools[]` - Tool configs with `use` variable path and `group`
- `tool_groups[]` - Logical groupings for tools
- `sandbox.use` - Sandbox provider class path
- `skills.path` / `skills.container_path` - Host and container paths to skills directory
- `title` - Auto-title generation (enabled, max_words, max_chars, prompt_template)
- `summarization` - Context summarization (enabled, trigger conditions, keep policy)
- `subagents.enabled` - Master switch for subagent delegation
- `memory` - Memory system (enabled, storage_path, debounce_seconds, model_name, max_facts, fact_confidence_threshold, injection_enabled, max_injection_tokens)

**`extensions_config.json`**:
- `mcpServers` - Map of server name → config (enabled, type, command, args, env, url, headers, oauth, description)
- `skills` - Map of skill name → state (enabled)

Both can be modified at runtime via Gateway API endpoints or `DeerFlowClient` methods.

### Embedded Client (`packages/harness/deerflow/client.py`)

`DeerFlowClient` provides direct in-process access to all DeerFlow capabilities without HTTP services. All return types align with the Gateway API response schemas, so consumer code works identically in HTTP and embedded modes.

**Architecture**: Imports the same `deerflow` modules that Gateway API uses. Shares the same config files and data directories. No FastAPI dependency.

**Agent Conversation**:
- `chat(message, thread_id)` — synchronous, accumulates streaming deltas per message-id and returns the final AI text
- `stream(message, thread_id)` — subscribes to LangGraph `stream_mode=["values", "messages", "custom"]` and yields `StreamEvent`:
  - `"values"` — full state snapshot (title, messages, artifacts); AI text already delivered via `messages` mode is **not** re-synthesized here to avoid duplicate deliveries
  - `"messages-tuple"` — per-chunk update: for AI text this is a **delta** (concat per `id` to rebuild the full message); tool calls and tool results are emitted once each
  - `"custom"` — forwarded from `StreamWriter`
  - `"end"` — stream finished (carries cumulative `usage` counted once per message id)
- Agent created lazily via `create_agent()` + `_build_middlewares()`, same as `make_lead_agent`
- Supports `checkpointer` parameter for state persistence across turns
- `reset_agent()` forces agent recreation (e.g. after memory or skill changes)
- See [docs/STREAMING.md](docs/STREAMING.md) for the full design: why Gateway and DeerFlowClient are parallel paths, LangGraph's `stream_mode` semantics, the per-id dedup invariants, and regression testing strategy

**Gateway Equivalent Methods** (replaces Gateway API):

| Category | Methods | Return format |
|----------|---------|---------------|
| Models | `list_models()`, `get_model(name)` | `{"models": [...]}`, `{name, display_name, ...}` |
| MCP | `get_mcp_config()`, `update_mcp_config(servers)` | `{"mcp_servers": {...}}` |
| Skills | `list_skills()`, `get_skill(name)`, `update_skill(name, enabled)`, `install_skill(path)` | `{"skills": [...]}` |
| Memory | `get_memory()`, `reload_memory()`, `get_memory_config()`, `get_memory_status()` | dict |
| Uploads | `upload_files(thread_id, files)`, `list_uploads(thread_id)`, `delete_upload(thread_id, filename)` | `{"success": true, "files": [...]}`, `{"files": [...], "count": N}` |
| Artifacts | `get_artifact(thread_id, path)` → `(bytes, mime_type)` | tuple |

**Key difference from Gateway**: Upload accepts local `Path` objects instead of HTTP `UploadFile`, rejects directory paths before copying, and reuses a single worker when document conversion must run inside an active event loop. Artifact returns `(bytes, mime_type)` instead of HTTP Response. The new Gateway-only thread cleanup route deletes `.deer-flow/threads/{thread_id}` after LangGraph thread deletion; there is no matching `DeerFlowClient` method yet. `update_mcp_config()` and `update_skill()` automatically invalidate the cached agent.

**Tests**: `tests/test_client.py` (77 unit tests including `TestGatewayConformance`), `tests/test_client_live.py` (live integration tests, requires config.yaml)

**Gateway Conformance Tests** (`TestGatewayConformance`): Validate that every dict-returning client method conforms to the corresponding Gateway Pydantic response model. Each test parses the client output through the Gateway model — if Gateway adds a required field that the client doesn't provide, Pydantic raises `ValidationError` and CI catches the drift. Covers: `ModelsListResponse`, `ModelResponse`, `SkillsListResponse`, `SkillResponse`, `SkillInstallResponse`, `McpConfigResponse`, `UploadResponse`, `MemoryConfigResponse`, `MemoryStatusResponse`.

## Development Workflow

### Test-Driven Development (TDD) — MANDATORY

**Every new feature or bug fix MUST be accompanied by unit tests. No exceptions.**

- Write tests in `backend/tests/` following the existing naming convention `test_<feature>.py`
- Run the full suite before and after your change: `make test`
- Tests must pass before a feature is considered complete
- For lightweight config/utility modules, prefer pure unit tests with no external dependencies
- If a module causes circular import issues in tests, add a `sys.modules` mock in `tests/conftest.py` (see existing example for `deerflow.subagents.executor`)

```bash
# Run all tests
make test

# Run a specific test file
PYTHONPATH=. uv run pytest tests/test_<feature>.py -v
```

### Running the Full Application

From the **project root** directory:
```bash
make dev
```

This starts all services and makes the application available at `http://localhost:2026`.
On native Windows, `start_web_agent.py` is the supported nginx-free launcher;
both `make check` and `make doctor` treat a missing nginx executable as a warning.
The local `make dev` / `make start` paths still use nginx, while Docker supplies
nginx inside the container.

**All startup modes:**

| | **Local Foreground** | **Local Daemon** | **Docker Dev** | **Docker Prod** |
|---|---|---|---|---|
| **Dev** | `./scripts/serve.sh --dev`<br/>`make dev` | `./scripts/serve.sh --dev --daemon`<br/>`make dev-daemon` | `./scripts/docker.sh start`<br/>`make docker-start` | — |
| **Prod** | `./scripts/serve.sh --prod`<br/>`make start` | `./scripts/serve.sh --prod --daemon`<br/>`make start-daemon` | — | `./scripts/deploy.sh`<br/>`make up` |

| Action | Local | Docker Dev | Docker Prod |
|---|---|---|---|
| **Stop** | `./scripts/serve.sh --stop`<br/>`make stop` | `./scripts/docker.sh stop`<br/>`make docker-stop` | `./scripts/deploy.sh down`<br/>`make down` |
| **Restart** | `./scripts/serve.sh --restart [flags]` | `./scripts/docker.sh restart` | — |

Dedicated Linux servers use `docker/docker-compose.server.yaml` only through
`scripts/server-compose.sh` or `make server-*`. The stable host state root is
`/srv/agent-base/data`; the public-knowledge bind target is
`/srv/agent-base/public-knowledge` inside the Gateway and must remain outside
the protected `/app` source tree. The wrapper persists and reuses auth secrets,
so direct ad-hoc Compose invocations must not become a second deployment path.

**Nginx routing**:
- `/api/langgraph/*` → Gateway embedded runtime (8001), rewritten to `/api/*`
- `/api/*` (other) → Gateway API (8001)
- `/` (non-API) → Frontend (3000)

### Running Backend Services Separately

From the **backend** directory:

```bash
# Gateway API
make gateway
```

Direct access (without nginx):
- Gateway: `http://localhost:8001`

### Frontend Configuration

The frontend uses environment variables to connect to backend services:
- `NEXT_PUBLIC_LANGGRAPH_BASE_URL` - Defaults to `/api/langgraph` (through nginx)
- `NEXT_PUBLIC_BACKEND_BASE_URL` - Defaults to empty string (through nginx)

When using `make dev` from root, the frontend automatically connects through nginx.

## Key Features

### File Upload

Multi-file upload with automatic document conversion:
- Endpoint: `POST /api/threads/{thread_id}/uploads`
- Supports: PDF, PPT, Excel, Word documents (converted via `markitdown`)
- Rejects directory inputs before copying so uploads stay all-or-nothing
- Reuses one conversion worker per request when called from an active event loop
- Files stored in thread-isolated directories
- Duplicate filenames in a single upload request are auto-renamed with `_N` suffixes so later files do not truncate earlier files
- Agent receives uploaded file list via `UploadsMiddleware`

See [docs/FILE_UPLOAD.md](docs/FILE_UPLOAD.md) for details.

### Knowledge Image Evidence

The declaration knowledge base keeps binary image assets separate from the
text-oriented LLM-Wiki map. `deerflow.knowledge.assets` stores originals,
WebP thumbnails, a JSON registry, and generated `evidence.md` cards under the
knowledge root `.assets/` directory. Only backward-compatible
`entry_type=evidence` pointers are added to `index.json` and the SQLite sidecar.

`deerflow.knowledge.assets` is imported by the Gateway startup path and imports
Pillow directly, so `pillow` must remain a base `deerflow-harness` dependency;
it cannot be supplied only through the optional `documents` extra.

- Knowledge uploads accept JPG/JPEG/PNG/WebP/TIFF in addition to all legacy
  document formats. Legacy documents still go to `_incoming` unchanged.
- Image evidence is scoped and deduplicated by `applicant_id`, starts in
  `needs_review`, and has applicant-validated content/thumbnail endpoints.
- `deerflow.knowledge.evidence_extraction` is the multimodal extraction
  boundary. It must select only a configured model with `supports_vision=true`;
  there is intentionally no Tesseract, pytesseract, filename-OCR, or text-model
  fallback.
- Image upload stores a `pending` evidence card without invoking a model.
  `build_knowledge_index_from_folder()` processes pending/failed cards before
  scanning text sources. The vision model autonomously decides relevance,
  evidence type, structured fields, OCR text, proposal chapters, and tags.
  Missing vision capability and provider/JSON failures must be returned through
  `KnowledgeIndexBuildResponse.warnings` so the existing frontend build status
  can notify the user without breaking text indexing.
- `AppConfig.knowledge_model` is the knowledge-page selection used for text
  chunking, metadata classification, and image extraction. Image processing
  proceeds only when that selected model has `supports_vision=true`; never
  silently substitute the first vision model or the legacy image selection.
  `knowledge_image_model` remains serialized only for older settings clients;
  the legacy PUT endpoint also writes `knowledge_model`. Vision calls use
  temperature zero, a system-level prompt-injection boundary, and a bounded/
  normalized image payload. Model `non_evidence_image` judgments remain
  `needs_review`; only a user review action may change them to `rejected`.
- `GET/PUT /api/settings/knowledge-model` powers the knowledge-page build-model
  status and selection dialog. The response exposes every configured chat
  model, including text-only choices; PUT revalidates the name, persists the
  root `knowledge_model` key, and hot-reloads `AppConfig`. The legacy
  `/knowledge-image-model` endpoints remain migration-compatible. The frontend
  may create a vision-capable model from the same dialog through the existing
  `POST /api/models/config` boundary, then select it through the general model
  endpoint; do not introduce a second model-configuration store.
- `POST /api/knowledge/evidence/batch-review` accepts explicit evidence IDs and
  either `human_verified` or `rejected`. Human verification remains field-
  validated per item; return blocked items in `skipped` instead of failing or
  partially hiding the batch result.
- `POST /api/knowledge/evidence/{id}/extract` re-runs extraction. A transition
  to `human_verified` is rejected unless `holder` plus a certificate number,
  issuer, or date is present; the server records `reviewed_at` and `reviewed_by`.
- `knowledge_search_evidence` and `knowledge_read_evidence` expose structured
  cards without granting the generic `view_image` tool access to the knowledge
  root.
- Human-verified evidence reads expose a stable
  `evidence://<applicant_id>/<evidence_id>` URI and ready-to-use
  `word_image_markdown`. The declaration-agent prompt must proactively search
  with `verification_statuses=["human_verified"]` and place that Markdown in
  relevant drafts/appendices. `app.gateway.docx_export` resolves the URI under
  the effective user, revalidates applicant ownership and review state, embeds
  the original once, converts WebP/TIFF to PNG, and may append verified default-
  applicant `evidence:<id>` citations to a supporting-images section. It must
  never embed unreviewed, missing, malformed, or cross-applicant evidence.
- Project Word export accepts `include_images`, `applicant_id`, and optional
  `model_name`. The default `include_images=false` path must remain a direct,
  model-free export. When enabled, `deerflow.knowledge.export_images` sends
  bounded untrusted Markdown plus only `human_verified` applicant evidence to
  one text-model selection call, validates returned IDs/document indexes, and
  appends `evidence://` Markdown in memory before DOCX generation. Source
  Markdown files are never rewritten. Missing verified evidence, no relevant
  selection, and model failures must surface as explicit HTTP errors rather
  than silently returning a Word file without the requested images.
- Conversation Word export accepts the same validated `DocxFormatOptions`
  fields through `word_format`. `build_conversation_docx()` must apply the
  selected fonts, body size, line spacing, and heading start level while
  preserving its verified-evidence embedding behavior.
- Agent-facing code must request `verification_statuses=["human_verified"]`
  when it needs declaration-ready facts. Other statuses are discovery/review
  material only and must not be asserted as verified qualifications.
- MinerU ZIP extraction preserves referenced image members beside the source
  PDF in `<pdf-name>.assets/`, rewrites Markdown links, invalidates broken old
  caches, and moves/deletes the sidecar with its source PDF.
- Evidence deletion cascades through registry records, generated cards,
  unreferenced binary assets, thumbnails, and LLM-Wiki index pointers.

Focused coverage lives in `tests/test_knowledge_assets.py` and
`tests/test_docx_evidence_images.py`; existing knowledge regressions remain in
`tests/test_knowledge_base.py`.

### Knowledge Text Index and Retrieval

The text index is format-neutral after `extract_text_with_metadata()`: PDF,
DOCX, spreadsheets, Markdown, and plain text all enter the same chunk and
retrieval contract. Do not make chunk eligibility depend on proposal-specific
labels. `deerflow.knowledge.generator` must retain a generic body chunk for
unclassified or heading-free content; a short one-heading document may rely on
its fully indexed document body to avoid a duplicate chunk.

- Generated chunks store all contributing `source_anchors`. Adjacent short
  siblings with the same structural/business context may be merged, including
  recognized business sections. A final postprocessing pass must also merge
  compatible undersized parent summaries and leaf chunks before publishing.
  Semantically indivisible short sections may opt out only through the explicit
  `atomic_short` marker; do not create a general small-chunk escape hatch.
  `semantic_char_count` records the reconstructed semantic body separately from
  the stored body size after link rewriting. Oversized logical sections share a stable
  `chunk_group_id` and carry `chunk_id`, `chunk_sequence`, `chunk_count`,
  previous/next IDs, and related IDs in both front matter and index metadata.
  Every chunk also carries document-order previous/next IDs. Repeated headings
  and split sections must resolve to distinct files by `chunk_id`; matching a
  source anchor alone is never sufficient because it can overwrite content.
- When `knowledge_retrieval.chunking.enabled=true`,
  `deerflow.knowledge.semantic_chunking` uses exactly `AppConfig.knowledge_model`
  as a constrained knowledge-construction subagent. Generator repairs common
  flat MinerU numbering (`第N章`, `N.N`, `N.N.N`, `N）`) before candidate
  generation and sends unmerged adjacent headings to the model with an explicit
  `source_anchor` on every unit. The model receives numbered original-text units
  and may return only contiguous ranges plus allow-listed
  classification metadata; generator code reconstructs every chunk from the
  original units and verifies complete ordered coverage, configured minimum and
  maximum length, enum values, and extractive metadata. A complete source section
  that is itself shorter than `minimum_chunk_chars` may remain intact so the model
  can classify it; an undersized partial range is still invalid. Never hardcode Qwen or choose a default model. A
  missing/invalid selection, provider error, timeout, malformed JSON, or invalid
  range must preserve the current deterministic candidates. Each failed batch
  is retried up to `max_call_attempts`; only `circuit_breaker_failures`
  consecutive failed batches trip the per-build circuit breaker, so one transient
  failure cannot disable semantic planning for the rest of the build. Build stats expose model, calls, planned and
  fallback sections, failures, circuit-open state, and LLM-chunked chunk count.
  Rule fallback spans regain deterministic sibling merging before the final
  short-block postprocessor, while successful model spans keep their semantic
  metadata and original anchor coverage.
- Incoming organization uses a scored classifier: filename/path identity has
  more weight than headings, and headings have more weight than preview body.
  Specific keywords beat generic tokens, and a minimum score is required before
  choosing a category/domain. If a dimension remains at an unresolved default,
  `deerflow.knowledge.semantic_classification` uses the same selected
  `knowledge_model` to choose only from the configured category/domain allow
  lists. A confident rule dimension is never overwritten; low-confidence,
  malformed, unavailable, or out-of-enum model output preserves the rule/default
  result. Organization records expose strategy, model, confidence, reason, and
  fallback warning per file. Keep proposal-section classification separate
  from physical source category; weak body occurrences of “standard” must not
  turn a technical method section into reference material.
- `knowledge_search_index` exposes the group context. Supplying a returned
  `chunk_group_id` retrieves the complete group ordered by sequence.
- `deerflow.knowledge.content_store` is the single path-validation boundary for
  searchable bodies and `knowledge-file://` assets. Never copy absolute asset
  paths into generated Markdown or resolve a URI without root containment.
- The SQLite sidecar schema includes `content_text`; FTS/BM25 and fallback LIKE
  candidate selection therefore search full chunk bodies, not only summaries
  and keywords. JSON remains the compatibility/export store.
- Retrieval defaults to hybrid mode. `AppConfig.knowledge_retrieval.embedding`
  accepts a LangChain-compatible `module:Class` provider. Real vectors are
  batched and tagged with a provider signature; a changed signature requires a
  rebuild. Disabled or failed providers use the deterministic offline feature-
  hash fallback instead of failing text indexing. `embedding.max_input_chars`
  bounds each provider input while the independent SQLite FTS body retains the
  configured `content_max_chars`.
- SQLite stores an `embedding_fingerprint` derived from stable semantic input.
  A sync may reuse a vector only when both that fingerprint and the configured
  provider signature match. Timestamps, parser cache state, source mtimes, and
  chunk bookkeeping must not invalidate a vector. If a remote batch falls back
  while some remote vectors were reusable, rebuild every entry locally so one
  SQLite index never mixes vector spaces. Persist generated/reused counts,
  configured/actual signatures, and fallback state in SQLite metadata and copy
  them into `KnowledgeIndexBuildResponse.scale_stats`.
- `POST /api/knowledge/index/build-jobs` is the non-blocking rebuild entry point.
  `POST /api/knowledge/index/process-incoming-jobs` uses the same persisted job
  contract for the complete organize-and-build pipeline. Its first 15 percent
  represents per-file organization; extraction, semantic chunking, embedding
  synchronization, and quality checks occupy the remaining progress range.
  Poll the returned job through `GET /api/knowledge/index/build-jobs/{job_id}`;
  list recent jobs through `GET /api/knowledge/index/build-jobs`, and use those
  persisted snapshots to restore UI state after refresh. Snapshots live below
  `.index/build_jobs/`, include the organization summary and worker heartbeat
  when applicable, and intentionally omit the full `entries` array. Active jobs
  persist a heartbeat every 15 seconds. Any job read or new submission treats a
  non-terminal snapshot with no heartbeat for five minutes as orphaned, marks it
  failed, and releases its root-level `.index/build.lock`; legacy snapshots use
  their file modification time as the fallback heartbeat. Future callbacks also
  persist unexpected worker-entry exceptions before releasing the lock. The
  executor remains process-local, so recovery makes later retries possible but
  cannot resume interrupted work; resumable horizontal or restart failover still
  requires a shared durable queue.
  Register the static `GET /index/build-jobs` route before
  `GET /index/{index_id}`; otherwise Starlette treats `build-jobs` as an index
  ID and returns a misleading knowledge-entry 404.
- Each build runs `deerflow.knowledge.quality` after synchronization and returns
  `quality_report`. Checks are format-neutral and cover indexed-body coverage,
  empty/short/oversized leaf chunks, exact duplicates, duplicate chunk paths,
  canonical asset targets, chunk-group sequence integrity, and document-order
  neighbor integrity. By default, non-atomic leaf chunks below 500 characters
  are short, below 120 characters are critical in multi-chunk documents, and a
  short-chunk ratio over 5% is reported. A failed threshold currently
  produces `completed_with_warnings`; it is an advisory publish gate until index
  generation is moved behind a staged atomic swap.

Focused V2 and job/quality coverage lives in `tests/test_knowledge_v2.py` and
`tests/test_knowledge_build_jobs.py`; retain the broader
regressions in `tests/test_knowledge_base.py`, `tests/test_knowledge_assets.py`,
`tests/test_knowledge_scope_isolation.py`, and
`tests/test_knowledge_retrieval_eval.py`.

### Plan Mode

TodoList middleware for complex multi-step tasks:
- Controlled via runtime config: `config.configurable.is_plan_mode = True`
- Provides `write_todos` tool for task tracking
- One task in_progress at a time, real-time updates

See [docs/plan_mode_usage.md](docs/plan_mode_usage.md) for details.

### Context Summarization

Automatic conversation summarization when approaching token limits:
- Configured in `config.yaml` under `summarization` key
- Trigger types: tokens, messages, or fraction of max input
- Keeps recent messages while summarizing older ones

See [docs/summarization.md](docs/summarization.md) for details.

### Vision Support

For models with `supports_vision: true`:
- `ViewImageMiddleware` processes images in conversation
- `view_image_tool` added to agent's toolset
- Images automatically converted to base64 and injected into state

## Code Style

- Uses `ruff` for linting and formatting
- Line length: 240 characters
- Python 3.12+ with type hints
- Double quotes, space indentation

## Documentation

See `docs/` directory for detailed documentation:
- [CONFIGURATION.md](docs/CONFIGURATION.md) - Configuration options
- [ARCHITECTURE.md](docs/ARCHITECTURE.md) - Architecture details
- [API.md](docs/API.md) - API reference
- [SETUP.md](docs/SETUP.md) - Setup guide
- [FILE_UPLOAD.md](docs/FILE_UPLOAD.md) - File upload feature
- [PATH_EXAMPLES.md](docs/PATH_EXAMPLES.md) - Path types and usage
- [summarization.md](docs/summarization.md) - Context summarization
- [plan_mode_usage.md](docs/plan_mode_usage.md) - Plan mode with TodoList
