# 阶段 6 启动：任务查询与持久取消请求

## 范围与结论

用户要求按 v2.1.0 开始阶段 6；仓库现行计划为 v2.1.1，是 v2.1.0 的
检测软件后置修订。用户本轮明确 U07 容量目标“待定”。按 D11 与计划 1.1
推进不依赖检测软件的任务控制边界，保留阶段 5 的分析提交门禁。

**本轮实现任务查询、带版本条件的持久取消与幂等重放；阶段 6 未整体验收通过。**
没有真实 Recipe、计算 worker、认领/租约、attempt fencing、结果接纳或恢复
巡检。U01/U02/U03b/U04 仍阻塞真实执行链，U07 阻塞容量配置与压测验收。
两个 Gateway 进程与测试任务记录的验证不能替代 native 故障矩阵。

| 项目 | 记录 |
|---|---|
| 日期 / 环境 | 2026-09-15，Windows 本机，仓库锁定 Python 依赖 |
| 仓库 | D:/program flies/智能体开发/NDT AGENT/Goverment-Project-Agent |
| 分支 / 基线 | feature/ndt-stage-0 / 38269570040dea9642ceb0b592e6263b9f7adfcf；初始工作树干净 |
| 实施提交 | 本报告同批次本地提交；用 git log -1 -- docs/ndt/stages/06-report.md 定位 |
| 输入 | 当前执行计划、阶段 5 报告、现有 NDT 表/认证/幂等实现；没有新增软件材料 |
| 契约 | contracts/ndt/phase6-task-control.md；ndt-analysis-status-v1 |
| U07 | 用户明确待定；不设置生产队列、并发、超时、配额或性能目标 |

## 变更与兼容性

已读取用户 AGENTS、karpathy-ponytail full、backend/AGENTS 与 CLAUDE、执行
计划与阶段 5 记录，并以代码图缩小到已有 AnalysisService/NdtRepository/
ndt_analysis 及其测试。初次增量更新未刷新图的旧 commit 标记，随后完整
build + status 确认基线，再查询既有幂等方法的调用方；以源码和测试为准。

- `backend/app/ndt/analysis/__init__.py`：查询/取消 DTO 和共享服务；继续使用
  DatasetService 中的服务端 owner、Project service 与 Repository。
- `backend/app/ndt/repositories.py`：单查询读取任务与最新 attempt；现有任务
  表的条件更新和幂等响应同事务提交。复用既有 claim/complete，不改其他写入。
- `backend/app/gateway/routers/ndt_analysis.py`：本人项目分页列表、状态 GET、
  cancel POST；返回 private/no-store，跨账号和错项目为通用 404。
- `backend/tests/test_ndt_stage6.py`：状态边界、取消重放、条件更新竞争、
  未知状态、权限、提交失败/提交结果不确定、两个独立 ASGI 进程共享 SQLite。
- `scripts/ndt_stage6_smoke.py` 与既有 smoke 调用：在限定临时目录中的数据库
  写测试任务，启动第二个真实 Gateway，复用真实三账号 Cookie/CSRF，验证
  并发取消、聊天删除后任务保留及 Gateway 重启后状态/幂等响应仍可查。
- 契约、README、backend/CLAUDE、NDT 索引和材料表：同步当前能力与剩余门槛。

无依赖、schema 迁移、生产配置、Harness、前端或仪器操作变更。
提交仍拒绝不可执行分析，不创建任务/attempt/结果；测试数据只用于隔离验收。

## 状态与安全规则

queued 且没有任何 attempt 才能变为 cancelled；已有 attempt 的 queued 记录
返回 409，等待后续停止/重试契约。running 只变为 cancel_requested，保持
attempt 原状态；不发送进程信号，也不把请求成功当作 native 已停止。

cancel_requested/cancelled 在版本相符时可重放当前状态；终态、needs_attention
与未知状态拒绝取消并保持原值。不同幂等键争用同一 revision 时只有一个状态
修改成功；同键异 payload 冲突。同键重试返回首次快照，GET 获取最新状态。

每次取消（含重放）先核验当前项目和任务权限。所有数据库定位都含 owner 与
project；管理员也不能读取/取消他人任务。响应不含 worker/PID/路径和波形；
progress=null 如实表示没有可信进度来源，不根据耗时推算百分比。

取消侧使用 revision/state 条件更新。后续 worker 的认领、完成、取消确认必须
遵守相同请求版本并增加 attempt/lease fencing；本轮测试中的条件完成 SQL
只验证这个数据库前提，不声称完成了结果发布或原生进程恢复。

## 验证

日志位于 Git 忽略的 `.tools/ndt-stage0/`；各集合有重叠，不累计为覆盖率。

| 检查 | 结果 | 日志 |
|---|---|---|
| 改动前完整后端 | 4457 passed / 63 failed / 24 skipped | stage6-before/pytest.log |
| 改动后完整后端 | 4472 passed / 63 failed / 24 skipped；新增 15 项全部通过 | stage6-after/pytest.log |
| 前后失败节点 / 既有格式项比较 | PASS：63 个失败节点与 41 个格式文件完全一致；新增/消失均 0 | stage6-after/baseline-comparison.json |
| TDD 初始检查 | 预期 FAIL：任务状态 GET 尚未实现，404 | stage6-red/pytest.log |
| 相关 NDT、认证、边界与生命周期 | PASS：158 passed；后续增加的提交结果不确定用例由完整回归覆盖 | stage6-focused/pytest.log |
| 两个真实 Gateway | PASS：三账号 Cookie/CSRF、并发取消、聊天删除、重启后读取与重放、跨账号/管理员拒绝 | stage6-http-final/startup.log |
| Ruff | 全后端 lint PASS；改动的 6 个 Python 文件 lint/format PASS；全后端 format 保留既有 41 项 | 本轮命令输出及 stage6-after/ruff-*.log |
| 代码图 | update + status：779 文件、11468 节点、100400 边；基线 commit 上含本轮暂存源码 | 本轮 update/status 输出 |

完整后端命令仍退出非零；前后逐节点比较没有新增回归，不能称全仓库全绿。
改动前 63 个失败节点也与阶段 5 最终基线完全一致。真实 HTTP 未使用 pytest
身份 mock；其中任务记录仍为合成数据。

源码复核：取消服务只有一个 Repository 写入调用，状态列表/详情/取消快照复用
同一查询与序列化；没有第二份任务状态或队列。任务与 attempt 同一 SELECT
读取，取消与幂等响应同事务提交。既有幂等工具、Dataset 原件校验及 Harness
依赖方向未改动。此复核范围不含尚未实现的计算进程、租约与结果发布端。

```powershell
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage6-before
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage6-focused --auth true --tests tests/test_ndt_stage6.py tests/test_ndt_stage5.py tests/test_ndt_stage4.py tests/test_ndt_stage1.py tests/test_ndt_contracts.py tests/test_harness_boundary.py tests/test_owner_isolation.py tests/test_shared_admin_boundaries.py tests/test_auth_middleware.py tests/test_gateway_services.py tests/test_gateway_lifespan_shutdown.py
.venv/Scripts/python.exe scripts/ndt_baseline.py ndt-startup --label stage6-http-final
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage6-after
```

## 剩余故障矩阵与前置条件

| 场景 | 当前证据 / 待完成工作 |
|---|---|
| 取消响应丢失、提交事务结果不确定 | 取消请求重放与数据库状态测试；真实分析提交响应丢失仍待阶段 5 |
| Gateway 重启 | 两进程真实 HTTP 验证已提交状态与幂等响应持久化 |
| 取消与完成竞争 | 取消侧 CAS + 条件 SQL 验证；真实结果接纳端未实现 |
| 计算 worker/宿主重启、native 崩溃/卡住 | BLOCKED：阶段 5 worker/native 契约未实现 |
| 租约过期但旧进程仍运行、迟到输出 | BLOCKED：需真实 attempt/lease/进程身份与输出接纳契约 |
| 输出截断、磁盘满、资源耗尽 | BLOCKED：输出协议、U07 配额和受控计算执行器未就绪；数据库提交失败测试不是输出故障验收 |
| 并发上限、临时文件清理、P95 与容量表 | BLOCKED：U07 待定；未猜测阈值或运行生产压测 |
| needs_attention 人工核查、安全重试 | 当前只保留并展示状态；操作员证明与重新执行流程待真实执行链 |

下一步仍是补齐阶段 5 真实 Linux 环境/.so/输入输出与数值材料，冻结 U07，
再原地接入最小持久调度和完整故障矩阵；本轮不自动推进阶段 7。

## 回滚

回退本轮本地提交可移除查询/取消端点与实现，无 schema 降级需求。保留任务、
attempt、幂等响应、原件和成果，不删除状态记录。当前没有真实计算 worker；
后续若已接入 worker，回退前须停止接新任务并核查已有运行/取消请求。
本轮仅本地提交，不 push、不部署。
