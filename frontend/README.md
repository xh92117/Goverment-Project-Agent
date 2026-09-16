# NDT Agent Frontend

The default home and post-login destination are `/workspace/ndt` (`NEXT_PUBLIC_NDT_ENABLED=false` restores the legacy home). Four modes stream to the real NDT agent; specialist labels survive history reload. The NDT sidebar avoids opening declaration conversations. Shared login/settings/knowledge pages remain available. NDT messages show the correct assistant name and streaming state. See `docs/ndt/stages/runtime-report.md` for Windows verification.

## Agentic UI layout

The NDT workspace uses the reference Agentic UI structure with the existing green
light/dark theme: a global header, collapsible navigation, centered composer,
project-scoped recent conversations and a collapsible artifact panel. The header
selects the real project; its plus button creates a project. Composer model choices
come from `/api/models`. The attachment button opens real dataset intake.

- `/workspace/ndt`: four-mode conversation and real specialist execution history.
- `/workspace/ndt/data`: upload, explicit format validation, waveform preview and downloads.
- `/workspace/ndt/deliverables`: searchable plans/reports, versions, review and export.
- `/workspace/ndt/profile`: authenticated account and logout.
- Knowledge and settings keep their real services within the new shell.

`project`, `mode`, `thread` and `session` URL parameters preserve navigation and
history. Creating a thread updates its URL without interrupting the active stream.
The reference demo login, mock data and browser-side algorithms are not imported.

Checks: `pnpm check`, `pnpm test`, `pnpm build`; real Gateway browser regression:
`.venv/Scripts/python.exe scripts/ndt_stage9_smoke.py --label stage11` from the repo
root after building. Set `PLAYWRIGHT_CHANNEL=msedge` on Windows when needed.
`NDT_UI_BASE_URL` can point the mocked UI regression at an already running frontend.

The following sections describe retained legacy functionality.

The frontend is a Next.js workspace for the government research project
declaration agent. It focuses on proposal preparation workflows: topic planning,
knowledge-base assisted writing, proposal draft management, model configuration,
artifacts, memory, uploads, and settings.

The Knowledge page includes a collapsible impact-echo standards section for
metadata, source permissions, text ingestion and staged publication/rollback.
Pasted text has unknown page numbers. This is the phase 2 management entry point;
NDT evidence Q&A and the four-mode workspace are later stages.

## Tech Stack

- **Framework**: Next.js 16 with App Router
- **UI**: React 19, Tailwind CSS 4, Shadcn UI, MagicUI, and React Bits
- **AI Integration**: LangGraph SDK and Vercel AI Elements
- **State**: TanStack Query and React hooks

## Quick Start

### Prerequisites

- Node.js 22+
- pnpm 10.26.2+

### Installation

```bash
pnpm install
```

### Development

```bash
pnpm dev
```

The project-level startup script serves the frontend at
`http://127.0.0.1:9527`.

### Build And Test

```bash
pnpm typecheck
pnpm lint
pnpm test
pnpm build
```

For E2E tests, install the browser once, then run Playwright:

```bash
pnpm exec playwright install chromium
pnpm test:e2e
```

## Routes

```text
/workspace                                                   # Redirects to the declaration assistant
/workspace/agents/government-project-declaration/chats/new   # New proposal-assistant chat
/workspace/agents/government-project-declaration/chats/[id]  # Proposal-assistant chat thread
/workspace/knowledge                                         # LLM-Wiki knowledge base management
/workspace/proposal-drafts                                   # Markdown proposal draft management
/workspace/settings                                          # Models, tools, skills, memory, and preferences
/login, /setup                                               # Optional local-auth flow
```

## Configuration

For local split-origin development, the root `start_web_agent.py` script sets
the usual frontend and backend URLs. Manual overrides can still be supplied:

```bash
NEXT_PUBLIC_BACKEND_BASE_URL="http://127.0.0.1:10086"
NEXT_PUBLIC_LANGGRAPH_BASE_URL="http://127.0.0.1:9527/api/langgraph"
NEXT_PUBLIC_ENABLE_LOCAL_AUTH="false"
```

Set `NEXT_PUBLIC_ENABLE_LOCAL_AUTH=true` only when the backend also enables
`GATEWAY_ENABLE_LOCAL_AUTH=true`.

## Project Structure

```text
tests/
  e2e/                    # Playwright tests with mocked backend
  e2e-real-backend/       # Playwright tests against a real backend
  unit/                   # Vitest unit tests
src/
  app/                    # Next.js App Router pages
    api/                  # Frontend API proxy routes
    workspace/            # Government declaration workspace pages
    (auth)/               # Optional login/setup routes
  components/
    government/           # Government proposal shell and domain UI
    ui/                   # Reusable UI primitives
    workspace/            # Shared chat, message, artifact, and sidebar components
    ai-elements/          # AI message and composer elements
  core/                   # API clients, domain types, hooks, settings
  hooks/                  # Shared React hooks
  lib/                    # Shared utilities
  styles/                 # Global styles
```

## Scripts

| Command             | Description                    |
| ------------------- | ------------------------------ |
| `pnpm dev`          | Start development server       |
| `pnpm build`        | Build for production           |
| `pnpm start`        | Start production server        |
| `pnpm test`         | Run unit tests with Vitest     |
| `pnpm test:e2e`     | Run E2E tests with Playwright  |
| `pnpm format`       | Check formatting with Prettier |
| `pnpm format:write` | Apply formatting with Prettier |
| `pnpm lint`         | Run ESLint                     |
| `pnpm lint:fix`     | Fix ESLint issues              |
| `pnpm typecheck`    | Run TypeScript type checking   |
| `pnpm check`        | Run lint and typecheck         |

## Development Notes

- The default entry is the government declaration assistant, not the generic
  base chat route.
- Conversation export opens a Word-format dialog before downloading. Users can
  set body font and size, line spacing, heading font, and heading start level;
  the selected values are sent to the server-side DOCX renderer.
- Standalone conversations include a right-side artifact panel. It reloads the
  current thread's generated files from the server, polls while the agent is
  running, survives a page refresh, and downloads each artifact with the
  authenticated file endpoint. The project workspace file tree also downloads
  both project-directory files and output files generated by project threads.
- Standalone and project conversation headers intentionally omit internal
  thread identifiers and model-name badges. Model selection remains available
  in the composer where it affects the next agent run.
- Knowledge-base content is managed through the workspace knowledge area and
  LLM-Wiki index files. Both index-only rebuilds and incoming-file organization
  plus rebuilds use background-job APIs. The page reloads persisted server
  progress every 750 ms while a job is active, so navigation or refresh does not
  interrupt the server task, and it surfaces body coverage, quality score, and
  representative quality issues when the build completes.
- The knowledge-page header selects the chat model used for semantic chunking
  and metadata classification. All configured models are eligible, so the UI
  does not hardcode Qwen; text-only models remain valid for document builds,
  while image evidence requires the selected model to support vision.
- Proposal drafts are stored as Markdown artifacts and surfaced in the draft
  management page.
- Both project-creation entry points require an explicit workspace-directory
  choice. The default option lets the backend allocate the per-user project
  directory; the custom option uses the pre-create native folder selector and
  sends its `root_path` with the create request. Native selection starts with a
  short POST and polls the returned selection ID, avoiding a long-lived
  Next.js proxy request while the user interacts with the Windows dialog.

## License

MIT License. See [LICENSE](../LICENSE) for details.
# NDT 四模式工作台

`/workspace/ndt` 使用真实账号、项目绑定、NDT Agent 流式对话、候选方案/报告、
正文版本编辑、本人复核、Markdown/Word 草稿下载和分析任务查询/取消请求。
知识库、设置和账号菜单沿用原工作台；科研申报路由继续保留。

当前软件未联调，不能提交/重试分析、展示权威结果图表或批准/定稿。
导出选择的是不可变正文版本，复核后 head 修订号可与正文版本号不同。
切换项目或模式会断开当前前端订阅；已接受的后台运行继续，可从项目对话重新读取。
这不等于取消后台计算。分析取消以服务端状态为准。

`NEXT_PUBLIC_NDT_ENABLED=false` 在重新构建后关闭入口。没有新增依赖或数据库变更。
运行 `pnpm lint`、`pnpm typecheck`、`pnpm test`、`pnpm build`；
`pnpm exec playwright test tests/e2e/ndt-workbench.spec.ts` 使用 HTTP 替身验证 UI 状态。
真实 Gateway 页面检查从仓库根运行 `.venv/Scripts/python.exe scripts/ndt_stage9_smoke.py`，
使用临时账号/数据库，需先构建前端并安装 Playwright Chromium；也可设置
`$env:PLAYWRIGHT_CHANNEL="msedge"` 使用已有 Edge，并用
`pnpm exec playwright test --config=playwright.ndt.config.ts` 运行替身 UI。
详见 [阶段 9 报告](../docs/ndt/stages/09-report.md)。

## 阶段 10 检测数据

数据分析模式现支持原件上传、显式 BIN/OAC 或逐点 CSV 校验、数据历史版本、
记录/传感器选择、原始波形预览及原件/CSV 下载。原始预览最多请求 1024 个抽样点，
不代表正式软件结果。格式校验通过后仍需等待真实 Recipe 与软件联调，不能据此生成
工程指标或已分析报告。上传不确定时可原样重试；版本冲突时读取最新版本核对。

`NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED=false` 重新构建后隐藏上传入口，已有数据可读；
关闭服务端新导入请使用既有 `NDT_DATASET_IMPORT_ENABLED=false` 并重启后端。
构建后运行 `.venv/Scripts/python.exe scripts/ndt_stage9_smoke.py --label stage10`（仓库根）。
详见 [阶段 10 契约](../contracts/ndt/phase10-datasets-ui.md) 与
[阶段 10 报告](../docs/ndt/stages/10-report.md)。
