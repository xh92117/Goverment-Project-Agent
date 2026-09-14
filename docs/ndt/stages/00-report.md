# 阶段 0 报告：基线、架构与接口调查

## 结论

**计划内实施与基线采集已完成；阶段 0 的 NDT 基线门禁已关闭，可按 v2.1.0 进入阶段 1。**

关门复核再次得到 `4,390 passed / 63 failed / 24 skipped`；63 个失败 node 和 41 个格式失败文件均与冻结清单完全一致，且没有阶段 0 引入的失败。完整后端命令仍非全绿，失败事实保留为既有技术债，不改写为 PASS；这次关闭的是“基线可复跑、失败可解释、无 NDT 新增回归”的阶段 0 NDT 门禁。用户确认 U02 材料暂缺，已登记为阶段 5 真实联调门槛，U02 本身不阻塞阶段 1。

本轮没有开始阶段 1，没有改旧业务 API、前端行为、Harness 源码、数据库 schema、用户数据或依赖锁文件，没有 push。

## 版本、前提与输入

| 项目 | 记录 |
|---|---|
| 执行计划 | `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md` v2.1.0，2026-09-14 |
| 阶段 | 0；本报告为实施验收记录，区别于原计划预检 |
| 真实仓库 | `D:/program flies/智能体开发/NDT AGENT/Goverment-Project-Agent`，上级不是 Git 仓库 |
| 初始分支/源码 commit | `main` / `c2887342d352474a5a8c2009e04501692bb20d0b` |
| 工作分支 | `feature/ndt-stage-0` |
| 计划冻结提交 | `c055aa456c66a938b42fce7465b60248b8ac92ba` — `docs(ndt): freeze v2.1.0 execution baseline` |
| 实施提交 | `92911c33920dacc6a465e8eef00df9699c4c725b` — `feat(ndt): establish inactive contract boundary and isolated baseline` |
| 报告提交 | 本报告独立文档提交；可用 `git log -1 -- docs/ndt/stages/00-report.md` 查询 |
| 门禁复核 | 2026-09-14；完整基线、认证专项、真实 Gateway/Next.js 启动及代码图均已复验 |
| 提交身份 | 用户提供 xiehui / 694054223@qq.com；仅当前仓库配置 |
| 初始用户修改 | `.gitignore` 的代码图排除、执行计划、原始需求副本；保留内容并单独冻结，未覆盖 |
| 需求版本 | 原始 v1.0.0 副本 SHA256 `258D7F2EE8CE5F06CD3CDCB3A1ECD87ADC568F671FC74C98668124E1C440E3E1` |
| 新契约版本 | `schema_version = 1.0.0`，独立于计划版本；不包含业务对象/native ABI |
| 样本 | 仅既有合成测试数据；真实冲击回波输入、软件结果、标准资料均未提供 |

锁文件、配置样例、需求/计划及 28 个参考 UI 文件的 hash/位置见 [冻结输入清单](../baseline-inputs.json)。复查后 `backend/uv.lock`、`frontend/pnpm-lock.yaml`、`config.example.yaml` hash 与初始一致。根 `config.yaml`、`.env` 均未创建。

已读取并使用：全局 AGENTS 与 karpathy-ponytail full；`backend/AGENTS.md → CLAUDE.md`、`backend/CONTRIBUTING.md`、根/后端/前端 README、`frontend/AGENTS.md`、完整执行计划及原始需求的工程约束。源码核验包括 `gateway/app.py/deps.py/auth_middleware.py/authz.py`、Project/上传 Router、Knowledge storage、配置/路径/数据库模块、现有测试 conftest/认证辅助、CI 脚本、Next.js 配置与 server Compose。落点按真实 features/shared 结构确定。

## 已完成的实施

| 文件/范围 | 修改与原因 |
|---|---|
| `backend/app/ndt/__init__.py`、`schemas.py` | 20 行未启用领域包，复用 Pydantic；版本必须显式提供，未知/缺失/多余字段拒绝，实例不可变。没有空 service、占位 API 或 native 签名 |
| `contracts/ndt/{header.schema.json,header.example.json,README.md}` | 由 Pydantic 生成的初始 JSON Schema、一个有效示例及版本含义；不抢先冻结 Project/Dataset/AnalysisResult |
| `backend/tests/test_ndt_contracts.py` | 校验有效 JSON、未知版本/非法输入、不可变性与 schema 漂移；独立进程审计 import，不允许写文件、开网络/进程、加载 ctypes 库或导入 Gateway/Harness |
| `backend/tests/test_ndt_baseline.py` | 验证测试环境移除业务密钥/路径，并把配置、运行状态和公共库放入临时目录 |
| `configs/ndt-baseline.example.yaml`、`scripts/ndt_baseline.py` | 复用现有配置机制，空模型/MCP、临时状态、禁用 dotenv；采集全套后端/前端与真实启动日志，失败不会被包装为成功 |
| `docs/ndt/architecture.md` | 当前模块图与 ADR-0001：依赖方向、旧 Project、不可变数据、单一任务、独立 worker/.so、资源隔离、并发恢复、本人审核 |
| `docs/ndt/materials.md` | U01–U07 的负责人角色、材料、关闭条件与阻塞阶段；逐项登记计划 1.3 的 native 核查状态 |
| `docs/ndt/README.md`、三个 baseline JSON、本报告 | 复跑命令、输入与日志 hash、63 个失败 node ID 和 41 个格式文件清单、验收与回滚记录 |
| `backend/README.md`、`backend/CLAUDE.md` | 按仓库约束同步新增包与基线工作流文档 |

依赖只安装已有 lock 中的开发依赖及完整测试需要的 `mcp/documents/search/channels/acp/sandbox-kubernetes` extras；没有更新依赖声明/版本。首次缺少 Git 姓名邮箱的提交失败已记录并通过用户提供身份解决，未绕过 hooks。

代码图开始时为 740 文件、10,957 节点、94,598 边。增量 update 没有纳入尚未跟踪的新文件，随后暂存新源码并执行完整 build，status 验证为 **745 文件、10,972 节点、94,796 边**，分支为 `feature/ndt-stage-0`。该次构建在计划冻结 commit 上读取了本阶段暂存源码；实施提交后源码相同。日志为 `.tools/ndt-stage0/graph-{build,status}.log`，缓存继续被 `.gitignore` 排除。

## 验证结果

环境：Windows x64；项目虚拟环境 Python 3.12.13，脚本启动 Python 3.12.14，uv 0.11.20，Node 24.19.0，项目内 pnpm 10.26.2，Next.js 16.2.6。环境版本/配置与正式 Linux 验收分开。

命令均从真实仓库根执行。`ndt_baseline.py backend` 内部运行锁定 extras 的 `uv run --frozen ... python -m pytest`、`ruff check .`、`ruff format --check .`；frontend 内部逐项运行 `pnpm lint/typecheck/test/build`。完整复跑说明见 [README](../README.md)。以下不同测试集合存在重叠，不能相加当独立覆盖率。

| 检查 | 命令/配置 | 结果 | 日志（仓库相对路径） |
|---|---|---|---|
| 基础依赖 | `uv sync --frozen`；`pnpm install --frozen-lockfile` | PASS；网络重试后安装成功 | `.tools/ndt-stage0/{backend,frontend}-install.log` |
| 补齐完整测试依赖 | `uv sync --frozen --all-packages --extra ...`，六项 extras 如上 | PASS，锁文件未变 | `.tools/ndt-stage0/backend-all-test-extras-install.log` |
| 修改前完整后端 | `python scripts/ndt_baseline.py backend --label before-complete`，早期环境配置 | **FAIL：4,339 passed / 77 failed / 25 skipped / 25 errors** | `.tools/ndt-stage0/before-complete/pytest.log` |
| 实施后完整后端 | `python scripts/ndt_baseline.py backend --label after`，最终隔离配置、默认无认证 | **FAIL：4,390 passed / 63 failed / 24 skipped；0 收集错误** | `.tools/ndt-stage0/after/pytest.log` |
| 后端 lint | 上述完整 runner 中 `ruff check .` | PASS，修改前后均通过 | `.tools/ndt-stage0/{before-complete,after}/ruff-check.log` |
| 后端格式 | 上述完整 runner 中 `ruff format --check .` | **FAIL：同样 41 个既有文件**；未批量格式化 | `.tools/ndt-stage0/{before-complete,after}/ruff-format.log` |
| 新增测试 + 导入边界 | `.venv/Scripts/python.exe -m pytest backend/tests/test_ndt_contracts.py backend/tests/test_ndt_baseline.py backend/tests/test_harness_boundary.py -q` | PASS：12 项 | `.tools/ndt-stage0/ndt-new-tests.log` |
| 本次 Python 文件 lint/format | `.venv/Scripts/ruff.exe check/format --check --config backend/ruff.toml`，范围为新包、两个新测试和 runner | PASS：5 个文件 | 命令输出已核验；无全库格式写入 |
| 相关回归 | `backend --label affected-after --tests ...`；20 个具体文件见日志首行 | PASS：243 passed / 3 skipped | `.tools/ndt-stage0/affected-after/pytest.log` |
| 认证/所有权/公共私有库 | `backend --label auth-verification --auth true --tests ...`，6 个具体路径见日志 | PASS：119 项；权限负向用例在认证开启的真实分支检查 | `.tools/ndt-stage0/auth-verification/pytest.log` |
| 运行生命周期/真实 HTTP/replay | `backend --label lifecycle-auth --auth true --tests tests/test_runtime_lifecycle_e2e.py tests/test_setup_agent_http_e2e_real_server.py tests/test_replay_golden.py` | PASS：7 项；测试模型/运行替身，不是在线模型验收 | `.tools/ndt-stage0/lifecycle-auth/pytest.log` |
| AIO 测试污染复核 | `backend --label aio-isolated --tests tests/test_aio_sandbox_provider.py` | PASS：22 项，确认与全套替身污染有关 | `.tools/ndt-stage0/aio-isolated/pytest.log` |
| 设置环境优先级复核 | 同一隔离环境，仅此用例删除 DEER_FLOW_HOME/AGENT_BASE_KNOWLEDGE_ROOT，让测试自建临时 .env 生效；执行 `test_settings_pdf_parser.py::test_get_runtime_path_settings_reads_env_and_derives_defaults` | PASS：1 项；未改变完整套件 FAIL 记录 | `.tools/ndt-stage0/settings-own-paths.log` |
| 前端 lint/typecheck/test/build | `python scripts/ndt_baseline.py frontend --label before` | 全部 PASS；24 个测试文件、87 项单测 | `.tools/ndt-stage0/before/{lint,typecheck,test,build}.log` |
| 真实 Gateway startup | `python scripts/ndt_baseline.py startup --label before/after` | 前后 PASS：真实 Uvicorn/TCP/SQLite/认证；health 200、setup-status 200、匿名 projects 401，正常关闭 | `.tools/ndt-stage0/{before,after}/startup.log` |
| 真实 Next.js startup | `python scripts/ndt_baseline.py frontend-startup --label before/after` | 前后 PASS：实际生产构建的 login/setup 返回 200 HTML，测试进程已回收 | `.tools/ndt-stage0/{before,after}/frontend-startup.log` |
| Git/兼容边界 | `git diff --check`；核验旧 Gateway、Harness、frontend、lock/config 无差异 | PASS；无数据库/业务迁移 | Git diff、输入 hash 清单 |
| 关门复核：完整后端 | `python scripts/ndt_baseline.py backend --label phase0-gate-review` | 条件通过：`4,390 passed / 63 failed / 24 skipped`；失败 node 63/63、格式文件 41/41 均与冻结清单一致；Ruff lint PASS | `.tools/ndt-stage0/phase0-gate-review/{pytest,ruff-check,ruff-format,backend-results}.log/json` |
| 关门复核：认证/所有权 | `python scripts/ndt_baseline.py backend --label phase0-gate-review-auth --auth true --tests ...` | pytest PASS：119 项；Ruff lint PASS；全库格式仍为冻结的 41 项 FAIL | `.tools/ndt-stage0/phase0-gate-review-auth/` |
| 关门复核：前端与实际启动 | `frontend`、`startup`、`frontend-startup` 同标签 | 前端 lint/typecheck/test/build 均 PASS；Gateway 和 Next.js 生产启动均 PASS | `.tools/ndt-stage0/phase0-gate-review/` |
| 代码图刷新 | `code-review-graph update/status --repo <真实仓库>` | PASS：745 文件、10,972 节点、94,796 边，构建于 `ca8cc67` | `.code-review-graph/`（Git 忽略） |
| Linux .so / 数值 Golden / 目标服务器 | 未提供 U01–U04 材料 | **SKIP / 未验证** | [材料调查](../materials.md) |
| 在线模型、浏览器 E2E | 空模型/无在线凭据；本阶段没有运行浏览器 E2E | **NOT RUN**，不以 HTTP startup 或 replay 替代 | 本报告与测试配置 |
| 宽屏/窄屏专项 | 按用户约束未增加、未运行 | NOT RUN（不属于本阶段要求） | 无新增前端测试 |

日志为本机 Git 忽略文件；[日志清单](../baseline-evidence.json) 保存相对位置、大小和 SHA256。提交中的 [失败清单](../baseline-failures.json) 保留每个失败 node ID 与格式文件清单，换机可按同一命令重跑。没有把测试套件内部的 mocks 视为真实应用启动；独立 startup 不经过 pytest/conftest。

## 基线失败的事实、影响与处理边界

最终 63 个失败 node ID 是修改前失败集合的子集，**没有新增失败 node ID**。2026-09-14 的关门复核再次确认 63/63 failure node 和 41/41 格式文件与冻结清单一致。前后安装的可选测试依赖、隔离变量优先级有所调整，计数改善不等同于业务代码修复；本轮没有改任何已有业务 Python 文件。

| 类别 | 全套失败数 | 原因与证据 | 当前处理/后续影响 |
|---|---:|---|---|
| 认证前提/组合运行 | 11 | 默认 auth=false 下部分测试要求 401/403/404、注册路由和 session_replaced；auth=true 专项 119 项与生命周期 7 项通过 | 已接受为旧测试前提混用；阶段 1 的权限用例必须显式启用认证。触及旧认证/Project 自定义目录测试时重新打开并修复 |
| Windows/POSIX | 32 | 缺 sh（15 项）；正反斜杠/虚拟路径映射、POSIX chmod 与 `/dev/null` 假设不成立 | 已接受为 Windows 基线与 Linux/POSIX 契约差异；不加伪 skip 或降低断言。触及 Sandbox/路径时须在 Linux 复验 |
| 旧契约/缺运行材料 | 16 | 渠道旧 header、乱码字符串与 wait/stream 期望 7 项；科研提示资产的 config.yaml/SOUL 路径及旧文案 4 项；Summarization 旧类/事件名 4 项；样例缺 tool_output 1 项 | 作为旧业务测试维护项保留；不为 NDT 门禁写入客户配置或改协议。触及对应模块时修复或确认兼容要求 |
| AIO 替身污染 | 2 | `test_aio_sandbox_local_backend.py` 全局留下 Sandbox=object，后续 client 构造 TypeError；独立模块 22 项通过 | 已接受为测试隔离债务，不据此宣称 Docker 实测；触及 AIO Sandbox 时先修隔离并复验 |
| 设置环境优先级 | 1 | runner 临时路径优先于测试 .env 的 GP_AGENT_HOME；让此测试用自有临时路径后通过 | 已接受为 fixture 环境清理债务；触及设置测试/runner 时明确环境优先级并复验 |
| 聊天 Run 排序 | 1 | `test_feedback` 连续 put 后 newest-first 取到 r1；MemoryRunStore 仅按 created_at 排序，同时间无第二排序键 | 已定位的真实旧缺陷，但不涉及阶段 1 的 Project/权限；触及聊天 Run 存储或追求全绿时修复 |
| 既有格式债务 | 41 个文件 | 修改前后同一批文件，清单已冻结 | 不做无关的全库格式化；阶段 1 及后续修改文件必须自行通过 Ruff format，触及这 41 个文件时随改动格式化 |

执行过程中只修正了本阶段测试基础设施：低优先级配置 fallback 避免遮住旧测试自行设置的变量，补齐 lock 中已有 extras，并分别验证认证模式。没有删除失败用例、放宽阈值、升级库或借机重构旧业务。Windows 下 `/dev/null` 用例本轮产生的 4 个文本文件已按日志中的确切文件名和内容核验后清理，未动该目录中较早的既有文件。

## 权限、任务、结果与审核证据

- 认证与对象权限：既有认证/所有权/public-private 测试和真实 startup 拦截通过；没有新增 NDT API，因此不宣称完成阶段 1 的新对象权限矩阵。
- 后台用户上下文、不可变原件、任务 attempt/恢复：仅 ADR 约束已完成，未实施 worker/任务存储，当前验收 N/A。
- 分析结果完整性与真实数值：没有 .so、样本、参数或独立预期；未生成 AnalysisResult、软件假结果、默认波速或采样率。
- 人工审核：仅记录“创建者可本人复核、Agent 无权批准/定稿”；未实现审签接口或批准任何成果。

## 未完成事项与下一阶段进入条件

1. 阶段 0 的 **NDT 基线门禁已关闭**：完整基线可复跑、所有残余失败均已分类解释、无 NDT 新增失败，且最小 NDT 包、前端检查及真实启动已通过。该结论不等同于完整后端套件全绿，也不豁免旧业务维护。
2. 阶段 1 及后续不得新增 failure node 或格式失败文件；新建/修改文件必须通过自身 Ruff check/format 和相关回归。若触及认证、Project 自定义目录、Sandbox/路径、聊天 Run、Channel/Prompt 或环境 fixture，必须重新打开对应遗留项并复验。
3. Linux 实际运行、`.so` ABI/依赖/内存/错误/无 GUI 调用及数值验收未完成。U02 的缺失已按用户答复登记；不得生成猜测的 native 接口。U01–U04 的真实验收是阶段 5 门槛，**不额外要求阶段 1 先拿到 .so**。
4. U05 标准资料/标注、U06 模板/签署字段、U07 容量/恢复目标仍缺，负责人角色和材料见材料表；在各自阶段关闭。尚不能给完整首版交期；全套基线与材料边界闭合后再按实际 WBS 估算开发、验证和外部等待。
5. 阶段 1 开始前已完成工作树和代码图刷新；实施时读取本报告，并按计划只实施 Project/权限基础。

## 回滚

本阶段包未接入运行路径，无数据迁移。保持调查和基线记录，可从仓库根撤回唯一新增业务包并形成一个新的本地回滚提交：

```powershell
git rm -- backend/app/ndt/__init__.py backend/app/ndt/schemas.py
git rm -- backend/tests/test_ndt_contracts.py
git commit -m 'revert(ndt): remove inactive stage-0 contract package'
```

随后同步 README/CLAUDE/契约文档中的状态，并按 README 重跑 startup/相关检查。保留 `contracts/ndt` 作为历史契约、`docs/ndt` 调查与测试基线，不删除用户数据、不重置分支、不恢复数据库。若需完整撤销实施提交，可另用 `git revert 92911c3`，但须保留本报告与调查材料；不使用 hard reset。所有提交仅在本地。
