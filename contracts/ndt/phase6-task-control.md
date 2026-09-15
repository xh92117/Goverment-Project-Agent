# 阶段 6：任务查询与取消请求契约

执行计划 v2.1.1（v2.1.0 基线，D11 软件后置）。本轮交付不依赖 native
的查询与取消请求边界；不是完整阶段 6 验收。U07 于 2026-09-15 再次由用户
确认为“待定”，不据此设置生产队列、并发、超时或磁盘配额。

## 接口

沿用真实认证、CSRF、项目 owner 授权和现有应用数据库。

| 方法/路径（前缀 `/api/ndt/projects/{project_id}/analyses`） | 输入 | 行为 |
|---|---|---|
| GET 空后缀 | limit=50（1–100），offset=0（非负） | 本人当前项目任务；按 created_at、analysis_id 稳定排序，有界分页 |
| GET `/{analysis_id}` | 路径 ID | 当前持久状态、revision、固定输入/Recipe 版本、最新 attempt 标识/状态 |
| POST `/{analysis_id}/cancel` | Idempotency-Key；JSON expected_revision（正整数） | 原子记录取消状态与幂等响应 |

响应中的 `state` 保留数据库原值（包括未知状态），`progress=null` 表示没有
可信的进度来源。`attempt=null` 表示没有 attempt 记录；存在时返回其 ID、
序号和原状态。不返回 worker 身份、PID、服务器路径、原始参数或波形。
所有成功响应设置 `Cache-Control: private, no-store`。

## 取消规则

| 当前状态 | 合法结果 |
|---|---|
| queued | 没有任何 attempt 时，变为 cancelled，revision +1；已有 attempt 先返回 409 等待核查 |
| running | 变为 cancel_requested，revision +1；不修改 attempt，不表示 native 已停止 |
| cancel_requested / cancelled | expected_revision 相符时返回当前快照，不重复递增 |
| succeeded / failed / needs_attention / 未知状态 | 409；保留原状态和 revision |

同 owner、同操作、同幂等键、同 payload（项目、任务、expected_revision）
重放第一次成功响应；同键异 payload 返回 409。每次读取或重放前仍核验
项目及任务权限，跨账号（含管理员）、错项目或不存在对象返回通用 404。
未提交的失败操作不保留幂等占位；数据库不可用返回 503，可用原键重试。

状态修改使用数据库 `WHERE owner/project/id/revision/state` 条件更新，
并与幂等响应在同一事务提交，不使用进程内锁。排队取消还检查不存在任何
attempt；真实 worker 的停止/重试契约尚未确认时，不凭历史 attempt 状态
推断进程已停止。运行取消只写权威请求；后续
worker 必须观察该请求并确认专属进程停止后才能写 cancelled。

重复取消的响应是第一次提交时的快照；需要最新状态时调用 GET。
取消与未来完成操作竞争时，双方都必须检查同一个请求 revision/state；
本轮没有实现结果发布端，不能把取消侧的条件更新声称为完整 attempt fencing。

## 保留门禁与后置工作

提交继续按阶段 5 契约拒绝不可执行分析，空 Recipe、无启用开关、无新任务。
状态/取消不加载软件、不创建 worker、不杀进程、不生成 Result/Artifact。
测试中的任务/attempt 为直接写入隔离数据库的记录，仅验证数据控制行为。

待阶段 5 真实执行链与 U07 就绪后原地接入：受限队列、认领与租约、attempt
fencing、输出接纳、进程身份/停止证明、恢复巡检与人工核查、安全重试、临时
输出配额和保留策略。完成两个 Gateway worker、受限计算 worker、多账号的
完整故障矩阵及真实 Linux 库重复调用/恢复测试后，才能通过阶段 6。

本轮无需迁移。回滚路由/服务/仓库改动时保留任务和幂等记录；后续存在真实
worker 时应先停接新任务并核查运行状态，不能直接删除记录或杀共享进程。
