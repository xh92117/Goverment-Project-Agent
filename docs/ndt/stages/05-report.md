# 阶段 5 启动：分析能力与提交门禁

## 范围与结论

本轮按用户“开始阶段 5”指令启动；仓库实际执行计划为 v2.1.1，
这是 v2.1.0 基线按用户要求后置检测软件的修订。用户本轮再次明确
“材料仍未提供，保持软件接入后置”。按计划 1.1 与 D11 仅推进不依赖材料的部分。

**本轮交付分析能力查询与提交门禁；阶段 5 尚未整体验收通过。**
真实 Linux worker、native 契约/绑定、可执行 Recipe、持久任务认领与结果接纳、
数值/成果 provenance 和软件 Golden 均未实现或验收；不推进阶段 6。

| 项目 | 记录 |
|---|---|
| 日期 / 环境 | 2026-09-15，Windows 本机，仓库锁定 Python 依赖 |
| 仓库 | D:/program flies/智能体开发/NDT AGENT/Goverment-Project-Agent |
| 分支 / 起点 | feature/ndt-stage-0 / e9119fdc02c55b6e64e64cbd6bfb161017cd0cb4；开始时工作树干净 |
| 实施提交 | 本报告同批次本地提交；用 git log -1 -- backend/app/ndt/analysis 定位 |
| 执行范围 | 阶段 5 中不依赖软件的入口与拒绝语义；未更改计划验收标准 |
| 前置 | 阶段 4 文件验收通过；U01/U02/U03b/U04 仍缺，U05–U07 状态未改变 |
| 契约 | contracts/ndt/phase5-analysis.md，ndt-analysis-capabilities-v1 |

## 已读取与变更边界

已读取用户 AGENTS 指令、karpathy-ponytail full、backend/AGENTS.md、
其引用 backend/CLAUDE.md、backend/CONTRIBUTING.md、执行计划、阶段 4 最终报告、
材料表、阶段 1/4 契约、Dataset schemas/service、NDT Router/Project service、
持久模型与阶段 1/4/波形测试、现有真实 HTTP smoke 和隔离基线脚本。
图查询用于核查 Dataset 导入依赖，再以源码验证实际调用；图不代替测试。

- `backend/app/ndt/analysis/__init__.py`：最小能力/请求契约与共享提交校验；
  复用 DatasetService 的账号/项目/版本定位及原件完整性校验。
- `backend/app/gateway/routers/ndt_analysis.py`、`app.py`：注册能力查询与提交入口；
  身份沿用认证上下文，HTTP 错误沿用现有 Dataset/NDT 语义。
- `backend/tests/test_ndt_stage5.py`：权限、不可变版本、hash/原件、非法输入、
  valid 文件仍不可分析及拒绝后没有任务/attempt/result 的回归。
- `scripts/ndt_stage4_smoke.py`：复用现有真实 Cookie 三账号，补入能力/提交、
  valid 文件门禁、跨账号和管理员拒绝、匿名认证及 CSRF 检查。
- 契约、README、backend/CLAUDE、NDT 文档索引与材料表：同步当前能力和剩余门槛。

无依赖、数据库迁移、环境启用开关、前端或 Harness 修改。没有第二套队列，
没有 native 函数猜测、数值替身、仪器控制或新 Agent 工具。

## 接口与数据行为

`GET /api/ndt/capabilities` 返回空 Recipe、analysis_available=false 和
U01/U02/U03b/U04；响应 private/no-store。

`POST /api/ndt/projects/{project_id}/analyses` 要求幂等键及明确的 Dataset
版本、原件 hash、Recipe ID/version。先授权再核验原件；非法输入为 422，
非本人/非本项目/不存在版本为通用 404，hash 或文件就绪问题为 409，
有效文件仍因软件未就绪返回 503 analysis_unavailable。

拒绝不会生成 analysis_id 或写入幂等/任务/attempt/result/artifact 记录。
此时重试没有写入副作用；不冒充已完成的“成功任务幂等”机制。
Dataset 参数仍为 value/unit/source 声明，不冒充已验证 Recipe 参数。

## 验证

日志位于 Git 忽略的 `.tools/ndt-stage0/`。各集合有重叠，不累加为覆盖率。

| 检查 | 结果 | 日志目录 |
|---|---|---|
| 改动前完整后端 | 4448 passed / 63 failed / 24 skipped；63 失败节点与阶段 4 最终基线完全一致 | stage5-before/pytest.log |
| 改动后完整后端 | 4457 passed / 63 failed / 24 skipped；新增 9 项通过 | stage5-after/pytest.log |
| 前后逐项比较 | PASS：63 个失败节点、41 个格式问题文件完全一致，新增/消失均 0 | stage5-after/baseline-comparison.json |
| 全后端 Ruff | lint PASS；format 保留原有 41 项失败 | stage5-after/ruff-check.log、ruff-format.log |
| TDD 初始检查 | 预期 FAIL：新模块尚不存在，收集 ImportError；随后实现 | stage5-red/pytest.log |
| 认证与相关回归 | PASS：160 passed；NDT 1/4/5、waveforms、contracts、Harness boundary、Gateway lifecycle/services、auth/owner/admin | stage5-focused/pytest.log |
| 真实 HTTP | PASS：实际 Gateway、临时 SQLite、三账号 Cookie、严格身份与 CSRF；valid 文件仍拒绝分析 | stage5-http-final/startup.log |
| 改动文件 lint/format | PASS：4 个后端文件与 smoke 脚本；脚本显式使用 backend/ruff.toml | 本轮命令输出 |
| 代码图 | update + status 已核验：777 文件、11432 节点、99949 边，起点 e9119fdc02c5 上含本轮暂存源码 | 本轮命令输出 |

完整后端命令仍退出非零，保留 63 个既有测试失败、24 个跳过和 41 个格式问题；
不能称全仓库全绿。本轮没有新增失败，但这不关闭真实软件或业务验收门槛。

第一次 HTTP smoke 的匿名 POST 断言预期 401，但现有 CSRF 在认证前执行，
实际返回 403；修正测试为该拒绝语义后复跑通过，未更改中间件。
匿名 GET 仍单独验证为 401。单测使用隔离测试身份，不代替真实 HTTP 证据；
两种验证均不涉及真实 Linux .so 或软件数值。

```powershell
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage5-before
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage5-focused --auth true --tests tests/test_ndt_stage5.py tests/test_ndt_stage4.py tests/test_ndt_waveforms.py tests/test_ndt_stage1.py tests/test_ndt_contracts.py tests/test_harness_boundary.py tests/test_gateway_services.py tests/test_gateway_lifespan_shutdown.py tests/test_auth_middleware.py tests/test_owner_isolation.py tests/test_shared_admin_boundaries.py
.venv/Scripts/python.exe scripts/ndt_baseline.py ndt-startup --label stage5-http-final
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage5-after
```

源码复核：新增领域模块仅依赖 typing、Pydantic、Dataset schemas/service，
未反向依赖 Gateway。Router 复用现有服务构造和错误映射；只有一个 Dataset
授权及 hash 事实来源。没有新增任务存储、后台线程或进程，没有重复计算路径。
此结论只覆盖当前门禁代码，不替代后置任务故障矩阵或 native 安全验收。

## 剩余门槛与回滚

U01：目标 Linux 镜像/架构、账号、目录/资源与依赖。
U02：真实 .so、头文件/已有绑定、调用样例、版本与使用条件。
U03b：软件输入/输出映射、实际参数及成功/失败样例。
U04：确认指标、单位/校准来源、独立预期与容差。

材料到位后继续本阶段：依据真实 ABI 建最小适配，在独立 Linux 进程完成
一个真实 Recipe，并原地启用现有应用分析表的持久任务/attempt/结果接纳。
未满足这些条件前，不能声称阶段 5 完成或最终首版可交付。

回滚本轮代码提交即可移除新路由与门禁；没有新任务或数据库变更需要恢复。
保留已有 Dataset 原件、校验版本、成果及历史表。未来已有真实任务时，须先停止
接新任务并协调 worker 后再回退。此次仅本地提交，不 push、不部署。
