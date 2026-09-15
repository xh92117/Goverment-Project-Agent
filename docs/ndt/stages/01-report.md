# 阶段 1 报告：Project 复用、NDT 元数据与权限基础

## 结论

**阶段 1 已完成，NDT 阶段 1 门禁关闭。**

实现满足执行计划 v2.1.0 的阶段 1 范围：复用现有 owner-scoped Project 身份，增加受校验的 NDT metadata、应用层 expand-only schema、Project 与 Deliverable 草稿/不可变版本 API、幂等写入、乐观并发和前端 API client。旧 Project 响应和普通项目行为保持不变；旧 Project create/PATCH/DELETE 不能绕过 NDT 权威写入规则。阶段 2 尚未开始。

完整后端复验为 `4,398 passed / 63 failed / 24 skipped`。与阶段 0 关门基线相比新增 8 个通过项；63 个失败 node 和 41 个 Ruff 格式债务文件均逐项一致，没有新增失败。完整命令仍非全绿，既有债务继续如实保留，不改写为 PASS。

## 版本、范围与输入

| 项目 | 记录 |
|---|---|
| 执行计划 | `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md` v2.1.0 |
| 阶段 | 1 |
| 工作分支 | `feature/ndt-stage-0` |
| 阶段基线 commit | `0a9f2f71ef7a` — `docs(ndt): close stage 0 baseline gate` |
| 实施 commit | `76760631e3b3` — `feat(ndt): establish stage 1 project foundation` |
| 报告 commit | 本报告独立文档提交；可用 `git log -1 -- docs/ndt/stages/01-report.md` 查询 |
| 契约版本 | NDT `schema_version = 1.0.0`；Project type `ndt-impact-echo` |
| 样本/外部材料 | 本阶段只用合成测试数据；未收到 U02 native 包、U05 授权标准语料或真实检测样本 |
| 数据库 | 复用现有 SQLAlchemy engine；NDT 使用独立 metadata registry，启动时仅扩展 NDT 自有表 |

U02 缺失只阻塞阶段 5 的真实 native 联调，不阻塞阶段 1。U05 缺失不影响阶段 1 软件基础，但阶段 2/3 不能据合成数据宣称真实业务验收通过。

## 实际实施

| 文件/范围 | 修改与原因 |
|---|---|
| `backend/app/gateway/project_store.py`、`routers/projects.py` | 将旧 Router 内 Project 身份、owner 过滤、目录校验与 `.project.json` 原子写入提取为中性 `ProjectStore`；旧 Router 和 NDT service 共用，领域层不反向调用 Router |
| `backend/app/gateway/routers/ndt_projects.py`、`app.py`、`deps.py` | 注册 `/api/ndt`；从可信认证上下文取得 owner；Gateway 启动后在已有 engine 上执行 NDT expand-only migration |
| `backend/app/ndt/schemas.py` | 冻结严格的 Project、Deliverable 草稿和版本请求/响应；拒绝未知字段，不接受 owner、宿主路径或任意状态 |
| `backend/app/ndt/models.py`、`migrations.py` | 建立 14 张 NDT 自有表：schema revision、Project profile、Artifact、Dataset、Analysis request/attempt/result、Evidence、Deliverable/version/三类引用、幂等记录；复合约束固定 owner/project/父对象关系 |
| `backend/app/ndt/repositories.py`、`services.py` | owner-scoped 仓储、精确响应重放、稳定资源 ID、乐观并发、Project 文件与 SQL 的可恢复写入编排；纯 SQL 资源与幂等完成记录同事务提交 |
| `frontend/src/features/ndt/api.ts` | 复用 `shared/api/client.ts` 的 cookie/CSRF，增加必要类型与 API client；未增加路由、页面或四模式 UI |
| `backend/tests/test_ndt_stage1.py`、`frontend/tests/unit/ndt-api.test.ts` | 覆盖权限矩阵、owner 伪造、猜 ID、旧 API 旁路、错误父子关联、幂等重放、冲突、崩溃恢复、迁移并发/重复及前端请求映射 |
| `contracts/ndt/phase1-api.md`、README/CLAUDE/架构文档 | 冻结阶段 1 HTTP 契约、依赖边界、兼容规则、后续阶段排除项和复跑说明 |

没有新增依赖或修改 lock 文件；没有引入 native 函数签名、Dataset import、Analysis worker、Evidence 检索、审批/定稿、导出或前端工作台。

## 接口与数据行为

阶段 1 HTTP 面如下，所有写操作必须携带非空 `Idempotency-Key`：

- `GET|POST /api/ndt/projects`
- `GET|PATCH /api/ndt/projects/{project_id}`
- `GET|POST /api/ndt/projects/{project_id}/deliverables`
- `GET|PATCH /api/ndt/deliverables/{deliverable_id}`
- `GET|POST /api/ndt/deliverables/{deliverable_id}/versions`
- `GET /api/ndt/deliverables/{deliverable_id}/versions/{version_id}`

Project/Deliverable 编辑和新建 DeliverableVersion 还要求 `expected_version`。相同 owner/operation/key 与相同请求重放首次保存的精确响应；换请求复用 key 或版本过期返回 `409`。跨 owner、猜测 ID 或错误父子关系沿用不泄漏资源存在性的 `404`，数据库复合外键再阻止跨 owner/project/analysis/deliverable 关联。

管理员身份不自动获得其他账号私有 NDT 对象读取权。客户端不能提交 `owner_user_id`；owner 只来自认证 ContextVar。阶段 1 无后台 worker，因此“跨进程保存用户身份快照”暂为 N/A，仍由 ADR 约束后续任务实现。

旧 `/api/projects`：

- 普通项目的请求/响应、目录和文件行为保持兼容；
- create 拒绝保留类型 `ndt-impact-echo`；
- NDT Project 的 generic PATCH/DELETE 返回冲突，不能绕过版本检查；
- 普通文件和旧 generic metadata 不保存 NDT 权威 metadata、状态、版本或审签信息。

## 迁移、幂等与恢复

迁移只创建缺失的 NDT 自有表并登记 `ndt-phase-1` revision，不修改或删除旧表、旧 `.project.json`、旧草稿或用户文件。SQLite 用 `BEGIN IMMEDIATE`，PostgreSQL 用事务级 advisory lock；锁内重新计划并在建表前后校验列、主键、唯一约束、复合外键和索引。已有同名但不兼容的表会使启动失败，不会被误盖 revision。dry-run 不建表，重复运行不改变旧 Project。

纯 SQL Deliverable 写入把资源和幂等响应放在同一事务。Project 身份仍由旧文件存储承担，无法伪装成跨文件系统/数据库原子事务；实现使用稳定 pending intent、同目录临时文件 + `fsync` + 原子替换，并在文件成功而 SQL 未提交的故障后允许原请求安全重试。故障注入分别验证 create 和 update 的恢复，原子替换失败时旧 JSON 保持可读。

回滚遵循 expand-only 规则：关闭 NDT Router 并用新提交回退代码；保留已经创建的表、Project 文件和用户数据，不执行破坏性 down migration。

## 门禁与验证证据

环境与阶段 0 相同：Windows x64、本地锁定 Python/Node/pnpm 依赖。日志位于 Git 忽略目录 `.tools/ndt-stage0/`。不同测试集合有重叠，不相加计算覆盖率。

| 检查 | 结果 | 证据 |
|---|---|---|
| 阶段 1 后端测试 | PASS：`8 passed` | `backend/tests/test_ndt_stage1.py`；覆盖两个普通用户、管理员、owner 伪造、旁路、冲突、恢复、迁移和关系约束 |
| Project/Draft/边界相关回归 | PASS：`56 passed` | 阶段 1、契约、旧 Project、旧草稿、Harness 边界、Gateway 恢复/关闭测试 |
| 认证开启组合回归 | 条件通过：`144 passed / 8 failed` | `.tools/ndt-stage0/stage1-auth/pytest.log`；8 项均为阶段 0 已冻结的 Project 自定义目录/远程选择器组合失败，无新增 |
| 完整后端 | 条件通过：`4,398 passed / 63 failed / 24 skipped` | `.tools/ndt-stage0/stage1-full/pytest.log`；失败 node 与 `phase0-gate-review` 63/63 完全一致 |
| Ruff lint | PASS | `.tools/ndt-stage0/stage1-full/ruff-check.log` |
| 全库 Ruff format | 仍 FAIL：41 个既有文件 | 与阶段 0 的 41/41 文件完全一致；本阶段 10 个相关 Python 文件单独 format check 全过 |
| 前端 lint/typecheck/test/build | PASS；25 个测试文件、90 项测试 | `pnpm lint`、`pnpm typecheck`、`pnpm test`、`pnpm build`；Next.js 生产构建完成 |
| 真实 Gateway startup | PASS | `python scripts/ndt_baseline.py startup --label stage1-final-startup`，退出码 0 |
| 迁移 dry-run/重复/并发 | PASS | 两个独立 SQLite engine 并发升级；兼容 schema 重跑无变化；look-alike schema 拒绝 |
| 幂等/并发 | PASS | 精确旧响应重放、换请求 key 冲突、stale `expected_version` 冲突、SQL 回滚重试、Project 文件/SQL 中断恢复 |
| 数据关系 | PASS | 跨 Project Dataset 关联、跨 Analysis attempt/result、跨 Deliverable current version 均被数据库拒绝 |
| Git whitespace | PASS | `git diff --check`、`git diff --cached --check` |
| 代码图 | PASS：754 文件、11,180 节点、96,699 边 | `code-review-graph update/status`；构建于 `76760631e3b3`，缓存继续 Git 忽略 |
| 宽/窄屏专项 | NOT RUN | 按项目约束未增加、未运行；本阶段也没有 UI |
| native/数值 Golden/真实标准语料 | N/A / NOT RUN | 不属于阶段 1，且 U02/U05 材料未提供 |

代码收敛审查采用 `audit × convergence`：Project 身份写入已收敛到 `ProjectStore`；NDT service 不导入 Gateway Router，Harness 不导入 `app.*`；旧 generic mutation 不再形成 NDT 权威旁路；未发现阻塞阶段 1 的重复写入路径、不可达替代实现或新增依赖环。审查不把现有 63 个测试失败和 41 个格式债务重新分类为阶段 1 成果。

## 权限、结果与审核边界

- 权限：阶段 1 对象矩阵通过，泄漏数为 0；admin 仅是第三种身份样本，不扩大到跨账号私有读取。
- 分析结果：本阶段仅建立引用 schema 和父子完整性，不产生 AnalysisResult，不宣称 native 或数值正确。
- Evidence：仅建立不可变引用结构，不执行标准检索，也不宣称引用准确率。
- 人工审核：Deliverable 只有 `draft`；review/approve/finalize 留在阶段 8，Agent 无批准能力。
- 后台恢复：无 worker/attempt 执行；阶段 1 只验证 schema 约束和本阶段写入恢复。

## 关闭门禁与后续条件

阶段 1 门禁关闭依据：阶段 0 已关闭；对象权限矩阵、owner 防伪造、猜 ID、错误关联、旧 API 旁路、乐观并发、幂等、迁移 dry-run/重复/并发、旧 Project/草稿回归、前端 client、生产构建和 Gateway 启动均已验证；完整基线无新增失败。

进入阶段 2 时必须继续使用本报告和 `contracts/ndt/phase1-api.md` 作为冻结边界。U05 尚未提供，因此可以开发可由合成资料验证的软件流程，但不能关闭阶段 2/3 的真实标准业务验收。不得因阶段 1 完成而提前进入 native、分析 worker、审批或四模式 UI。

所有提交仅在本地，未 push。
