# 阶段 7：受控 NDT Agent 与执行记录

## 2026-09-15 基础运行补充

根据用户新要求，ndt_action 增加 delegate：输入 expert（六类固定 NDT 专家名）及 task（1–12000 字符）。主 Agent 默认按需委派，服务端全局及单次关闭开关生效。子 Agent 复用既有调度器、继承主模型，只得到当前项目 NDT 工具及模型调用前证据重验，不可再委派。操作表保存 expert、耗时和状态；正文由既有会话/运行事件保存。context.ndt_mode 接受 qa/plan/analysis/report。正式成果限制仍有效，候选草稿面板已支持复核/导出。下文为原阶段 7 基线，其中未接入子智能体和等待阶段 8 的描述由本补充及阶段 8 契约替代。

执行口径：v2.1.0 基线及 v2.1.1 D11 软件后置修订。阶段 3/6 未整体验收，
本契约仅覆盖不依赖真实软件的 Agent 接入；不是原生分析或模型业务验收。

## 运行入口

复用 Gateway `/api/threads/{thread_id}/runs`、`/runs/stream`、`/runs/wait`。
请求使用 `assistant_id: "ndt"`，运行 `context.project_id` 指定已授权 NDT 项目；
`context.agent_name: "ndt"` 同样选择受控工厂。真实 Cookie/CSRF 与线程授权不变。
模型沿用已配置别名与默认模型；没有模型配置时失败，不创建模拟回答。

Gateway 在合并运行参数、写入认证身份之后选择应用层 `make_ndt_agent`。
模型参数不含 owner/project/thread；这些值由服务端选定并核验后闭包绑定。
持久 `(owner, thread)` 首次绑定项目，之后不能换项目；已有其他 Agent 的
AI 历史不能首次绑定为 NDT 对话。项目切换须新开对话。

NDT 只装配 `ndt_action` 与 `ask_clarification`。运行参数、用户 Agent 配置、
bootstrap、subagent、MCP、通用工具组和 Skill 配置不能扩大该列表。
NDT 使用随源码发布的 Prompt/Skill；用户 SOUL 不能替换这份业务规则。
旧科研申报/普通 Agent 保持原工厂及配置行为。

## ndt_action（ndt-tools-v1）

输入为 `{"action": {...}}`，按 `operation` 分辨严格 schema，额外字段拒绝。

| operation | 输入 | 行为 |
|---|---|---|
| project | 无 | 当前项目事实/版本，不返回宿主目录 |
| datasets / analyses | 无 | 当前项目前 100 项；更多分页留由已有 API 查询 |
| dataset | dataset_id、expected_version | 读当前版本；过期拒绝；不返回文件名、OAC 原文、波形点或任意参数注释 |
| capabilities | 无 | 当前无已验证 Recipe，明确返回阻塞材料 |
| status | analysis_id | 共享 AnalysisService，含真实状态、attempt、配方版本；无进度则 null |
| submit | request、idempotency_key | 当前 Dataset 版本重验，再调用同一提交门禁；目前不会创建计算任务 |
| search | search（既有 StandardsSearch） | 强制 external_model 许可，不接受 snippets 降权绕过 |
| evidence | 不可变 reference | 按当前 external_model 许可重验来源/hash/状态 |
| plan | 1–5 个角色步骤枚举 | 保存简短工作步骤与人工确认点；不记录思维链 |
| wait_parameters | dataset_id、expected_version | 保存等待状态及输入版本/hash，然后可调用澄清工具 |
| resume | 等待记录 action_id | 同 owner/project/thread 读取；再次验证当前版本/hash，过期返回 stale_version |
| trace | 可选 limit（1–100）和 cursor | 返回当前账号、项目与对话的操作记录。读取 data.items，将 data.next_cursor 作为下一次的 cursor，直到它为 null。新操作不会推移续页位置。 |

显式开启 legacy_compatibility 时，trace 的 data 仍是记录列表，next_cursor 在回执顶层。两种形式使用同一套排序、归属检查与游标。

返回 `{action_id, state, error_code, data}`。操作状态为 running、succeeded、
waiting_parameters、blocked、failed、interrupted。状态代表工具操作，不是计算任务状态。
错误包括 stale_version、resource_unavailable、permission_denied、tool_timeout、
tool_failed 和 AnalysisService 的受控错误码。失败不返回内部异常/宿主路径。
schema、初始身份或项目绑定失败会拒绝调用/运行，不暴露其他账号记录。

每次模型调用前重验本对话已取证内容的当前许可；撤销后停止发送含旧证据的历史。
这种策略可能要求用户重新开一个没有被撤销证据的对话，不能通过遗忘 UI 标签绕过许可。
模型文字仍是解释或草稿，不是批准、审签或权威数值。正式报告保存和结构化数值绑定
等待阶段 8，真实标准/模型评测等待 U05，native 分析等待 U01/U02/U03b/U04。

## 持久化与恢复边界

expand-only `ndt-phase-7` 新增 `ndt_agent_threads` 与 `ndt_agent_actions`，外键约束
owner/project/thread。已有表/数据不变。操作前提交 running；返回模型前保存结果状态、
工具版本、获准对象 ID/版本/引用、耗时与受控错误码。搜索查询/原文、原始波形、完整
工具输入输出和隐式推理不进入本表。既有聊天消息/运行事件仍由原运行时管理。

等待记录独立于聊天检查点；新工厂实例可读取并重验。resume 是一次验证记录，不表示
用户已批准分析、报告或工程参数。输入改变后必须重新读取/确认。服务端每次 submit
均查当前版本，不依靠 Prompt 执行版本检查。

进程在操作中崩溃可能留下 running：视为结果未知，不自动改成 succeeded，不重跑。
当前不提供 Agent 取消/重试计算工具；继续使用阶段 6 HTTP 取消接口。没有第二套队列。
分析工具未来变为可执行时，仍需接入已冻结的幂等、attempt 与数值门禁。

回滚：停用 NDT Agent 入口并回退代码，保留两张新表与全部数据；无需降级旧 schema。
未实现前端入口、Linux worker、最终成果或真实模型 Golden。本轮不 push、不部署。
