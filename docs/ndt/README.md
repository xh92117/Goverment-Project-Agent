# NDT 阶段文档

系统自主执行按 [NDT 智能体自主执行改造计划](agent-autonomy-refactor-plan.md) 分阶段实施，保留主智能体低权限和上下文隔离。阶段 0 基线、契约及验收集已冻结，验证结果见[阶段 0 总记录](agent-autonomy-phase0-report.md)；[阶段 1](agent-autonomy-phase1-report.md)、[阶段 2](agent-autonomy-phase2-report.md)的相应机制已验收。阶段 2 真实开发首试仅 2/4 完成，整体自主性尚未通过；阶段 3 开始实施，阶段 4 待实施。此处阶段编号独立于下列历史记录。

当前主智能体采用严格编排：六类固定专家处理专业任务，职责之外的任务由主智能体按用户需求定义临时子智能体。项目及独立对话均不回退为主智能体亲自执行。提示词、工具权限和调用过程见 [智能体架构说明](agent-architecture.html) 与 [当前编排契约](../../contracts/ndt/orchestration.md)。下列阶段文档保留历史记录。

当前配置与技能迁移状态见 [迁移修复记录](stages/config-skills-migration-fixes-2026-09-16.md) 和 [配置说明](configuration.md)。以下各阶段段落保留各自验收时的历史边界；四模式工作台目前已经接通，原生分析软件和正式审签仍未验收。

- [Windows 基础运行版：真实模型、六类专家、默认 NDT 入口](stages/runtime-report.md)。用户确认业务材料可后补，先运行智能体；阶段 11 的生产/完整业务验收限制仍保留。

- [执行计划 v2.3.0：电杆与 IAE 插件迁移、工作台和对话 hook](../NDT_AGENT_REFACTOR_EXECUTION_PLAN.md#检测软件平台基线)
- [模块图与 ADR-0001](architecture.md)
- [材料调查与 U01–U07](materials.md)
- [冻结输入清单](baseline-inputs.json)
- [阶段 0 报告](stages/00-report.md)
- [阶段 1 报告](stages/01-report.md)
- [阶段 1 API 契约](../../contracts/ndt/phase1-api.md)
- [阶段 2 报告](stages/02-report.md)
- [阶段 2 标准与发布契约](../../contracts/ndt/phase2-standards.md)
- [阶段 3 报告](stages/03-report.md)
- [阶段 3 检索与证据契约](../../contracts/ndt/phase3-retrieval.md)
- [阶段 4 报告](stages/04-report.md)
- [阶段 4 原件与 Dataset 契约](../../contracts/ndt/phase4-datasets.md)
- [阶段 5 启动报告](stages/05-report.md)
- [阶段 5 分析能力与提交门禁](../../contracts/ndt/phase5-analysis.md)
- [阶段 6 启动报告](stages/06-report.md)
- [阶段 6 任务查询与取消请求](../../contracts/ndt/phase6-task-control.md)

## 复跑阶段 0 基线

自第二轮测试入库后，离线测试源码、公开/虚构样本、最小回放与CI入口随Git分发。新克隆优先运行根目录`python scripts/ci_backend_light.py --junitxml test-results/backend.xml`及`python scripts/ci_frontend.py`，版本与依赖要求见[根README](../../README.md)。真实客户样本、模型轨迹、密钥、授权、生成基线和`stages/`历史验收记录仍本地保留；下方全历史基线命令不等同于当前统一门禁。最终证据保留清单见根`.tools/test-evidence/README.md`；旧报告中的中间产物路径可能已在清理中移除。

从真实仓库根执行（Windows PowerShell）：

```powershell
$env:UV_PROJECT_ENVIRONMENT = Join-Path (Get-Location) '.venv'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
Set-Location backend
uv sync --frozen --all-packages --extra mcp --extra documents --extra search --extra channels --extra acp --extra sandbox-kubernetes
Set-Location ../frontend
pnpm install --frozen-lockfile
Set-Location ..
python scripts/ndt_baseline.py backend --label rerun
python scripts/ndt_baseline.py frontend --label rerun
python scripts/ndt_baseline.py startup --label rerun
python scripts/ndt_baseline.py frontend-startup --label rerun
python scripts/ndt_baseline.py backend --label auth-rerun --auth true --tests tests/test_auth.py tests/test_auth_middleware.py tests/test_uploads_router.py::test_upload_limits_endpoint_requires_thread_access tests/test_owner_isolation.py tests/test_shared_admin_boundaries.py tests/test_knowledge_scope_isolation.py
```

基础 `uv sync --frozen` 安装成功，但完整测试还需要已有锁文件中的 MCP、文档、检索、渠道、ACP、Kubernetes extras；这些是既有测试依赖，未引入新产品依赖或修改 lock。pnpm 在仓库内使用 packageManager 指定的 10.26.2。Linux 将环境设置改为 shell 对应写法，不能将 Windows 结果视为 Linux 验收。

`ndt_baseline.py` 对每条命令新建临时应用目录，从 `configs/ndt-baseline.example.yaml` 复制配置；环境只保留系统/工具发现变量，不继承业务配置、模型密钥、客户数据路径；禁用 dotenv 自动加载。临时配置不写入根 `config.yaml`，模型/MCP 为空，公开知识目录、运行状态都在临时根。源码根仍为真实仓库，运行状态/配置通过当前`AGENT_BASE_*`变量指定。测试的自带替身仍存在，真实 startup 在独立 Python 进程运行，不加载 pytest/conftest。

`backend` 按顺序采集全套 pytest、ruff check、ruff format --check，遇到单项失败仍记录后续结果；退出码非零即至少一项失败。该命令结果不是把冻结的既有失败自动改写为通过：阶段 0 是否放行以执行计划的“基线可复跑、失败可解释、无本阶段新增回归”为准，详见阶段报告和失败清单。`--tests tests/test_*.py ...` 可指定相关回归，不能以其代替完整基线。日志与命令结果 JSON 位于 `.tools/ndt-stage0/<label>/`（Git 忽略）；使用不同 label 保留前后记录。

该历史基线命令默认`--auth false`仅用于显式隔离测试，Gateway运行默认开启认证；认证专项必须显式`--auth true`。现有历史套件未统一声明运行前提：部分权限测试要求启用认证，而旧自定义目录测试要求无认证模式。在错误模式下的失败保留，正确模式的验证另列；不通过全局改业务配置来伪造全绿。

`startup` 使用实际 Gateway/Uvicorn、临时 SQLite、真实认证与严格身份上下文：检查 health=200、setup-status=200、未认证 projects=401，然后正常关闭。模型、渠道调用与目标服务器均不在这个 smoke 的覆盖内；配置未指定 checkpointer 时线程 store 为内存，不能据此证明聊天持久化恢复。

`frontend-startup` 要求先完成 build，运行实际 Next.js 生产服务并通过 HTTP 检查现有登录/初始化页，再回收该测试进程；这是 HTTP 启动检查，不是浏览器 E2E。没有新增/执行宽屏或窄屏专项测试。

## 契约检查

阶段 7 按用户指令启动可独立实施的 NDT Agent、严格工具集、项目绑定与持久操作记录。
使用既有线程运行 API，详见 [契约](../../contracts/ndt/phase7-agent.md) 和
[阶段报告](stages/07-report.md)。等待参数后重验 Dataset 版本；证据外发许可撤销后
停止含旧资料的模型请求。真实模型/标准评测、native 分析和正式成果仍未验收。

阶段 5 已按用户指令启动不依赖软件的能力查询与提交门禁。用户再次确认软件材料暂缺；
有效文件提交返回 analysis_unavailable，未创建可执行任务。真实 worker、Recipe、
数值与成果链仍待 U01/U02/U03b/U04，不将本轮入口验证视为阶段 5 整体验收通过。

阶段 3 实现精确/筛选检索、Evidence Pack、当前状态复核与固定口径评测。该阶段验收时真实标准资料 U05 缺失，因此软件及合成验证不等于真实标准问答达标。后续阶段 4 的启动与验收另有记录。详细验证与回滚见阶段 3 报告。阶段 2 的资料摄取、许可与 generation 发布继续沿用。

阶段 4 已完成通用原件、版本校验、样本限定 BIN/OAC 解码、双传感器原始预览与逐点 CSV 交换。用户确认 4 微秒、V，121 份同格式真实样本通过；检测软件按计划 v2.1.1 后置，analysis_ready 保持 false。详见 [最终格式验收](stages/04-format-report.md)。

`python scripts/ndt_baseline.py ndt-startup --label stage4-real-http` 在临时状态中运行真实 Gateway + 三账号 Cookie/CSRF，核查标准检索、条款、Evidence、状态变更及许可撤销，并验证 Dataset 原件、版本、权限和聊天删除。标准搜索评测复用 `scripts/evaluate_search_quality.py --ndt-synthetic`；真实人工标注结果用 `--ndt`，缺失 claim 复核的指标为 N/A，详见阶段 3 契约。

阶段 1 已冻结并注册 owner-scoped NDT Project 与 Deliverable 草稿/版本 API。领域 metadata、状态、版本、幂等记录和引用表存于应用层的 expand-only schema；旧 Project 的 generic metadata、普通文件和旧草稿 API 不能修改 NDT 权威对象。初始 header schema/示例及阶段 1 HTTP 契约均位于 `contracts/ndt/`。阶段 1 验收时未实施的四模式页面已在阶段 9 接通；native analysis 的 Linux 真实验收仍待完成。成果复核/审签流程已按用户最新指令移除。

## 阶段 8 当前进度

新增候选方案/报告、正文编辑、不可变版本和草稿导出；可关联已接纳分析结果的原始字段与来源。单位、判据和正式工程报告仍受材料门槛限制。
见 [契约](../../contracts/ndt/phase8-drafts.md) 和 [阶段报告](stages/08-report.md)。
使用 `tests/test_ndt_stage8.py` 及 `ndt-startup` 的真实 Cookie/CSRF 探针验证。
# 阶段 9 工作台

新增 `/workspace/ndt`，已接通现有可用的四模式、候选成果编辑和草稿版本下载。
实现范围、验收记录及上游材料限制见 [阶段 9 报告](stages/09-report.md)。
真实 Linux 分析、结果图表及首版完整业务验收仍待上游门槛关闭。

## 阶段 10 检测数据界面

新增原件上传、显式格式校验、历史版本、双传感器有界原始预览与认证下载。
已有 Recipe 查询、分析任务和厂商原始结果入口；真实 Linux 软件闭环、工程数值与全量阶段验收继续后置。
见 [消费契约](../../contracts/ndt/phase10-datasets-ui.md) 和 [阶段报告](stages/10-report.md)。

## 阶段 11 验收预检

完成现有能力的权限回归和逐项验收缺口汇总，见 [阶段 11 报告](stages/11-report.md)。
真实软件、标准 Golden、正式成果与故障矩阵仍被上游材料阻塞，阶段 11 未通过，不能进入阶段 12。
真实浏览器回归使用 `scripts/ndt_stage9_smoke.py --label stage11`，独立保存本阶段日志。

检测软件插件的部署、回退与验收见 [检测软件 CLI 插件](sdk-cli-plugins.md)。
