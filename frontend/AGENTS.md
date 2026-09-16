# Frontend Architecture

## Overview

NDT is the default home/auth destination unless NEXT_PUBLIC_NDT_ENABLED=false.
`features/ndt/agentic-shell.tsx` owns the global header, real project selector,
recent conversations and navigation for NDT/knowledge/settings. Legacy routes
retain `workspace-shell.tsx`. `agentic.module.css` uses the existing `--c-*` theme
tokens and takes geometry from the local NDT Agentic UI reference.
`center-pages.tsx` owns the separate data, deliverables and profile pages.
MessageList accepts assistantName and NDT supplies its streaming state.
`chat/api.ts` maps delegate results to specialist labels. Four mode contexts are
consumed by the backend NDT factory. Keep conversation component identity stable
when publishing a newly created thread ID into the URL; explicit project/mode/session
navigation remounts it. Revalidate thread project/source/mode before displaying history.

The frontend is now the government research project declaration workspace. It
keeps the shared LangGraph-compatible chat runtime, artifacts, uploads, memory,
skills, model configuration, and settings, while the visible product surface is
centered on proposal preparation.

## Core Flow

```text
User input
  -> workspace composer
  -> thread hooks and upload handling
  -> LangGraph-compatible Gateway API
  -> streamed messages, tool calls, artifacts, todos, and token usage
  -> workspace message and artifact views
```

## Project Structure

```text
tests/
  e2e/                    # Playwright tests with mocked backend
  e2e-real-backend/       # Playwright tests against a real backend
  e2e-record/             # Record/replay coverage
  unit/                   # Vitest tests mirroring src/ layout
src/
  app/                    # Next.js App Router pages
    api/                  # API proxy routes
    workspace/            # Government declaration workspace routes
    (auth)/               # Optional local-auth setup/login/register routes
  components/
    ui/                   # Reusable UI primitives
    workspace/            # Workspace-specific components
    ai-elements/          # AI message/composer elements
  core/
    agents/               # Agent API and hooks used by the declaration route
    api/                  # API client and stream mode helpers
    artifacts/            # Artifact loading and previews
    auth/                 # Optional local-auth helpers
    i18n/                 # Locale detection and translations
    mcp/                  # MCP client state
    memory/               # Memory API and hooks
    messages/             # Message normalization and usage helpers
    models/               # Model API and types
    settings/             # Local settings store
    skills/               # Skills API and hooks
    threads/              # Thread API, hooks, export, token usage
    todos/                # Todo state helpers
    uploads/              # Upload validation and prompt-file mapping
    utils/                # Shared utilities
  hooks/                  # Shared React hooks
  lib/                    # Utility modules
  styles/                 # Global styles
```

## Technology Stack

- LangGraph SDK for thread creation, run streaming, and state history.
- TanStack Query for server-state caching.
- React hooks for workspace state and user interactions.
- Shadcn UI, MagicUI, React Bits, and Tailwind CSS for the UI layer.

## Ownership Notes

- `src/features/ndt/datasets.tsx` and `datasets-api.ts` own stage 10 raw intake,
  explicit format validation, immutable dataset history and bounded original
  waveform preview. Keep retry keys after uncertain uploads, preserve declared
  parameters on validation, and bind preview queries to version/record/channel.
  Recipe and formal result schemas remain blocked; never infer them from preview.
  `NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED=false` hides upload after rebuild.
  Run the real browser smoke with `scripts/ndt_stage9_smoke.py --label stage10`.

- `/workspace/ndt` and `src/features/ndt/{workbench,conversation,deliverables,analysis-list}`
  own the project-bound four-mode NDT surface. Keep owner/project-scoped queries,
  abort requests on unmount, and retain server material gates. The shared chat
  transport defaults to the legacy agent; NDT explicitly passes `agentId: "ndt"`.
  Never route NDT threads into the declaration chat. `NEXT_PUBLIC_NDT_ENABLED=false`
  disables the entry on the next build without deleting data. Real browser smoke:
  root `.venv/Scripts/python.exe scripts/ndt_stage9_smoke.py` after frontend build.

- `src/app/workspace/agents/government-project-declaration/chats/[thread_id]/page.tsx` owns the proposal-assistant chat flow.
- `src/app/workspace/knowledge/page.tsx` owns LLM-Wiki knowledge-base management.
- `src/features/ndt/standards-panel.tsx` extends the existing Knowledge page with
  standards metadata/license input, staged-build review and generation activation.
  Its CSS module uses the existing `--c-*` workbench tokens; global unlayered
  resets override many Tailwind spacing utilities on this surface. Scope changes
  remount the panel; API calls retain cookie/CSRF and owner-scoped server checks.
- `src/app/workspace/proposal-drafts/page.tsx` owns Markdown proposal draft management.
- `src/features/projects/project-workspace-page.tsx` owns the project Word export
  modal, including the default direct-export path and the opt-in intelligent
  image-selection control. `src/features/projects/api.ts` maps that choice to
  the backend `include_images`, `applicant_id`, and `model_name` fields.
- `src/core/threads/hooks.ts` owns pre-submit upload state and thread submission.
- `src/core/api/stream-mode.ts` owns stream mode selection and fallbacks.
- `src/features/auth/*` owns local-auth API contracts, route policy, page shell,
  workspace gate, account display, and logout cache clearing. A 404 from
  `/api/v1/auth/setup-status` means local auth is disabled and must preserve
  direct workspace access.
- `src/features/settings/settings-page.tsx` owns runtime storage-path editing.
  It persists only through the admin-only `/api/settings/runtime-paths` API,
  which updates the project `.env`; path changes require a backend/frontend
  restart and the UI must keep that restart notice visible after saving.

## Contributing

When adding frontend agent features:

1. Follow the existing `src/core/*` domain boundaries.
2. Add TypeScript types before wiring UI state.
3. Keep optional product-layer flows behind feature flags.
4. Add unit tests under `tests/unit/` and E2E coverage for user workflows.
5. Update this file and `README.md` when routes, ownership, or commands change.

## License

This frontend is part of the Government Project Declaration Agent project.
