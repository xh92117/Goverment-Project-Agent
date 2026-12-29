# 智能体自主执行：阶段 0 契约与入口基线

日期：2026-12-08。配套计划：[agent-autonomy-refactor-plan.md](agent-autonomy-refactor-plan.md)。本文件冻结后续改造的语义和落点，不表示阶段 1—4 已实现或上线。

源码基线为 `outputs/autonomy-refactor/phase-0/20261208-baseline/source-before.json` 所列工作区，不以 Git 提交号代替未提交文件指纹。运行实例、模型配置、完整门禁和验收数据划分由同次阶段 0 总记录提供；本文只声明下列源码核对和定向离线测试的覆盖。未调用真实模型、外部 MCP、沙箱服务或业务 SDK。

## 1. 权威数据链与职责

当前 NDT 对话入口汇合到 `gateway.services.start_run`，由真实认证用户、线程绑定和请求上下文确定独立或项目范围，再选择 `make_ndt_agent`。主智能体派工；固定或临时子智能体使用现有 `SubagentExecutor`；复杂任务使用 `PlanStore` 与 `execute_persisted_plan`。执行结果经阶段回执、专家交接、主复核和 `ndt_delivery` 进入运行收尾，用户从运行消息日志和 SSE 读取结果。

| 责任方 | 当前权威职责 | 不能替代的职责 |
|---|---|---|
| Gateway 认证与范围校验 | 注入真实用户；校验线程、项目、模式、模型和恢复归属 | 模型文字不能提供身份或扩大授权 |
| 主智能体 | 目标分解、委派、受限复核、澄清与汇总 | 不直接搜索、执行文件/沙箱工具或写业务；简单任务也委派 |
| 子智能体 | 执行本次工单获授的工具；返回阶段结果、证据和缺项 | 不能决定自己的实际权限或将口头完成当作执行回执 |
| `ApprovalRuntime` / `ApprovalStore` | 当前阶段准入、授权决定、调用计数、快照和调用回执 | 主模型质量判断不能成为用户业务授权 |
| `PlanStore` / 现有计划执行函数 | 计划 revision、领取、节点结果、依赖与持久交接 | 不由主消息副本或 UI 状态直接释放依赖 |
| `RunManager` / `run_agent` / `RunJournal` | 分别管理运行生命周期、执行/收尾和可见消息持久化 | 生命周期成功不能证明全部目标完整完成 |
| 业务服务/仓库 | 项目归属、资源版本、来源许可、成果与实际副作用 | 聊天授权不取代服务端事务和业务校验 |
| 前端 | 展示、重连、补读、提交用户决定 | 停止动画不等于交付已持久化 |

上述表格冻结各对象的权威责任，不能合并成一个含糊的“完成”。当前写状态的调用分散于 worker 正常/异常/finally、取消、初始化失败和恢复路径；恢复甚至先更改内存 record 再调用 Manager，journal completion 也会更新存储。它们尚未汇合到单一收尾入口，也没有统一的跨对象状态转移验证器。后续在已有 Manager/Store/worker 内收敛，不新增平行调度器。

## 2. 实际入口覆盖表

路径均相对仓库根。表中“保存”指当前落点；并不保证所有异常路径已按目标顺序保存。

| 入口/调用方 | 实际执行链 | 授权与状态归属 | 当前回执/读取落点 |
|---|---|---|---|
| 项目、独立对话及报告生成 UI | `frontend/src/features/ndt/conversation.tsx`、`report-generation-session.ts` → `/api/threads/{thread_id}/runs[/stream\|/wait]` → `start_run` | 认证用户；`validate_ndt_run` 固定项目/独立范围及模式；运行由 `RunManager` 管理 | 运行 store、线程 store、`RunJournal`、执行快照 |
| 无显式线程的兼容运行 API | `backend/app/gateway/routers/runs.py` `/api/runs/stream`、`/wait` → 创建/解析线程 → 同一 `start_run` | 同上，不是另一套智能体运行层 | 同上；`/api/runs/{run_id}/messages` 为范围校验后的别名 |
| 渠道消息 | `backend/app/channels/manager.py` `_create_thread`、`_handle_chat` → Gateway client | 当前 NDT 渠道必须配置账号拥有的 `project_id`；不把渠道适配器描述成已支持独立会话 | 同一 Gateway 运行/消息；渠道映射另存。外部平台实连未验 |
| 主智能体组装 | `gateway/services.py:307,436,540` → `ndt/agent.py:2754` | 项目主工具只允许 `plan/delegate/delegate_temporary`；独立主工具不含项目服务 | 原线程检查点、运行日志；`ndt_delivery` 是中间件消费的内部声明 |
| 固定专家 | `ndt/tools/__init__.py` → `experts.make_delegate` | `roles.py` 固定角色操作集合 ∩ 本次工单范围；服务层再次检查 | 现有子执行器、`delegation.py` 回执、`ExpertHandoff`、审批执行快照 |
| 临时专家与轻量任务 | 独立 `delegate_temporary` / 项目 `ndt_action` → 同一 `make_delegate`、`SubagentExecutor` | 服务器工具目录 ∩ 指定工具；子配置不继承主私有历史/长期记忆 | 同一委派回执；当前简单问答已有子执行和主审，不要求另建计划 |
| 复杂计划与局部续跑 | `ndt_action.plan` → `planning.execute_persisted_plan` → 上述固定/临时委派 | `PlanStore` 以 owner/project/独立 thread 范围及 revision CAS 领取；节点 required_operations 不超 worker | `NdtExecutionPlanRow` 的定义、结果、原文交付、读取进度、尝试和 completion |
| 原生网页和会话文件工具 | `integrations.py`、`conversation_files.py` → 子工具执行 | 联网开关、研究预算/阶段准入；会话文件限定 owner/thread 及路径 | 研究账本与正文、工具回执；会话文件按引用取回 |
| MCP 工具 | `integrations.external_tools` → 缓存工具加来源标记 → 子工具目录 | 当前全局 MCP 无逐用户授予，目录只给 admin；实际调用仍过审批/范围检查。同名不代表原生工具 | 工具调用回执、大输出读取设施；远端自述不是副作用证明 |
| 隔离执行/沙箱 | `integrations.temporary_tools` → 现有 `sandbox/tools.py` | 只有隔离 provider 才开放代码工具；路径、写前版本和文件锁继续校验 | 子回执、文件版本及运行审计；无主工具旁路 |
| 业务 SDK | 专家 `ndt_action` → `software_plugin.py` / `analysis.repository` → `analysis.worker` / 已注册 adapter | 角色权限、项目登记、数据版本、审批和 SDK 能力共同约束；入队和发布再次校验 | 分析任务、原生结果、发布快照、动作回执；未知提交不盲重做 |
| 用户审批与恢复 | `thread_runs.py:494–539` 审批查询/决定 → `approval_service.resume_authorized` | owner/thread/run、proposal revision、幂等键、资源/权限重验；`RunManager.claim_resume` 领取原运行 | `NdtApprovalRow`、`NdtExecutionSnapshotRow`、`NdtToolExecutionRow`；不新建同业务运行 |
| 最终答复恢复 | `/api/threads/{thread_id}/runs/{run_id}/resume-delivery` → `approval_service.resume_delivery` | 限最近可恢复错误运行，核对已完成调用和未知副作用；只收尾，不重新执行业务 | 原运行检查点、回执和消息；当前不是所有错误都允许恢复 |
| 取消、断线、关机 | cancel → `RunManager.cancel`；SSE `on_disconnect`；Gateway lifespan drain | cancel 等子任务清理；interrupt/rollback 有区别；stop 决定不应被恢复重放 | 运行状态、检查点、审批停止决定和实际副作用回执 |
| 重启核对 | `gateway/deps.py:202` 计划恢复；`gateway/app.py:307` 审批恢复；分析 worker 恢复 | 计划 running 转 interrupted；审批只续已有决定；分析按既有任务恢复规则 | 原计划/运行/审批/分析记录；尚无覆盖一切收尾中断的统一恢复 |
| 历史、流重连及用量 | `thread_runs.py` list/get/join/stream/messages/events/token-usage | 每次重查账号和线程/运行归属；历史公开投影 | 运行 store、消息/事件 store、执行 trace；不能以任意新事件冒充最终答复 |
| 手工业务 HTTP | `routers/ndt_projects.py`、`ndt_datasets.py`、`ndt_analysis.py`、`uploads.py` 等 → 领域服务 | 自身认证、资源权限、版本及业务规则；不是主智能体业务工具入口 | 业务仓库、成果/分析版本；不因聊天策略变化扩大 HTTP 授权 |
| 模型上下文预览 | `routers/memory_engineering.py:71` → `make_ndt_agent(context_only=True)` | 有范围校验，仅组装预算/上下文预览 | 不创建任务、不执行委派；不可计为执行入口实跑 |

`assistants_compat.py` 是助手发现兼容面，不是第二套 NDT 执行器。通用 DeerFlow CLI/其他 agent 工厂不能因为共享 harness 就视为通过 NDT 范围校验；本次明确覆盖上述实际 NDT 调用链。任何新增入口必须先接入同一认证、范围和收尾语义。

## 3. 最小共同契约：复用字段与待补项

“共同”指不同现有对象的同一语义，不要求新增总包或新表。空字段必须能区分“不适用”“未知”和“尚未验收”，禁止用空字符串伪造成功。服务端身份字段不得由模型填报成为权威。

| 语义 | 当前可复用字段/对象 | 后续必须补齐或统一的约束 |
|---|---|---|
| 身份与范围 | run/thread/owner/project；delegation_id、task_fingerprint；plan_id/revision/node_id | 简单任务不强造 plan_id；运行、计划、交接及授权策略版本应能独立辨别且校验兼容 |
| 用户目标与工单 | `delivery_goals.UserGoal`、goal_id；`ExpertHandoff.user_goal_ids`；节点 task/depends_on/required_operations | 分开本节点步骤、共同约束、必要上游材料和交付要求，避免兄弟指令进入步骤 |
| 输入和缺项 | `PlanMissingInput(field,question,kind)`；`PlanResumeInput(node_id,field,value,source_message_id)` | 增加/复用持久字段记录职责依据、确认接收节点、真实提问回执与计划修订；用户消息 ID 由服务器绑定 |
| 授权 | `ApprovalRuntime.state`、快照 config、proposal/binding/grant、当前账号/角色权限 | 任务范围/策略版本与阶段资源额度分离；快照不盖过撤销的现实权限；主模型复核不签发授权 |
| 执行事实 | delegation receipt、action ID、call ID、arguments_hash、工具回执状态 | 回执与动作/节点/尝试绑定；未知副作用先查证，不能仅靠 worker 文本宣称 not_started |
| 完成程度 | worker complete/partial/blocked；handoff reported_outcome；goal completed/partial/gap | 语义映射明确；执行结束、目标完成、质量验收三者独立，依赖只释放已验收成果 |
| 成果与证据 | `answer_sha256`、summary/truncated、targets、actions、knowledge_manifest、计划 deliveries | 正文保留原文或可解引用成果；摘要不是正文；引用带范围、版本/哈希与许可复查 |
| 质量决定 | `action_verification`、`quality_review`、计划 acceptance/completion、研究复核 | 决定绑定节点尝试、成果哈希、证据清单并持久化；具体退回意见和有限重派，重启不可用对话摘要代替决定 |
| 最终交付 | `RunStatus`、`ndt_business_outcome`、`RunJournal` 消息 | 阶段 1 增加权威最终消息/成果标识和交付修订、持久化状态；重复收尾幂等，UI 按同一标识核对 |

领域扩展继续由原验证器负责：标准原文许可/连续引文/目录证据、报告完整正文与版本、分析软件配方/数据版本/原生结果、草稿 CAS、工程质量复核。通用契约不识别某个标准号、测试题、文件厂商或用户示例词。

### 必须保存而不能只留在模型消息里的信息

当前已有：运行 metadata 与消息日志；原运行审批配置/运行快照及调用回执；计划定义/结果、完整 deliveries、delivery_reads、attempt_journal_version 与 completion；知识清单与来源哈希；领域成果版本。

阶段 1 待补：最终交付修订/标识及保存状态；保存成功而状态未发布的重启核对；异常与取消统一收尾的幂等记录。现有正常成功先 flush 并不证明所有异常都做到。

阶段 2 待补：版本化任务授权与政策决策绑定；原运行恢复保持累计预算；准入拒绝、内部额度调整和质量退回的不同恢复原因。现有 `ndt_auto_approve_tools` 不等于上述完整任务授权协议。

阶段 3 待补：缺项归属纠正及接收节点集合、对应提问回执、用户消息 ID 的原子提交；质量决定与具体尝试/内容/证据绑定；长交付在各共同路径均可恢复。现有计划已保存大部分交接原文，不应另建平行正文仓库或全面重写已工作的分页。

## 4. 状态转换和用户可见行为

下面是冻结的责任与目标转换规则。**当前代码并未对每个边都集中强制验证**；当前覆盖或缺口逐行注明。生命周期 `success` 不等于业务 completed；子执行器的 terminal 不等于用户任务终态。

| 对象/状态 | 进入条件与责任方 | 允许的下一步及用户行为 | 当前事实/后续责任 |
|---|---|---|---|
| run pending | `RunManager.create_or_reject` 或对原运行 `claim_resume` 成功 | running；取消到 interrupted；创建失败说明原因 | 同线程活动冲突、原运行续行已有保护；初始化失败完整反馈属阶段 1 |
| run running | `run_agent` 启动后经 Manager 写状态 | success/error/timeout/interrupted/waiting_approval；展示实际进度 | trace 是展示数据，不进入模型输入/权限判断 |
| run waiting_approval | 当前调用确需决定，快照保存后暂停 | 有效决定后同 run pending；停止到 interrupted；继续展示具体待办 | `settle_ndt`、`claim_resume`、approval service 已有；阶段 2 减少不必要审批 |
| run success | 当前片段执行正常结束，交付经相应门禁 | 本片段终态；后续用户轮新运行；展示完成程度和已保存结果 | 当前 NDT success 强制状态持久化，正常 settle 先 flush；目标需权威交付修订 |
| run error | 模型/工具/协议/收尾异常，或缺最终答复 | 有限符合条件者只恢复原运行交付；否则交付错误/已有成果及缺口 | 部分异常先 set_status 后 finally flush，阶段 1 统一顺序；不把所有 error 当可业务重试 |
| run timeout | 枚举保留的超时生命周期 | 先停止/核实活动执行，再有说明收尾；未知写入不重做 | 主 worker 没有独立统一 timeout 收尾分支；不得声称所有超时已持久可见 |
| run interrupted | 明确停止、断连取消或运行中断 | 停止请求不可被旧恢复复活；后续显式新任务重验既有副作用 | 当前 cancel 等清理，重复取消幂等；rollback 另有 error 语义，阶段 1 收敛展示 |
| business completed/partial/blocked | 本轮 goal 全 completed / 有完成和缺口 / 全 gap | 自然语言或成果交付；部分和受阻明确剩余项 | `runs/schemas.py` 已分离；无有效 goals 时不编造 outcome |
| business waiting_input/waiting_approval | 经实际澄清/审批回执确认待用户 | 显示准确字段/决定和已有成果；回复后重验绑定 | schema 已有；waiting_input 的完整落点需按入口验，不等同 run 枚举 |
| 子任务 pending/running | 现有 `SubagentExecutor` 创建/领取执行槽 | completed/failed/cancelled/timed_out/waiting_approval，返回真实回执 | waiting_approval 为释放执行槽而算 terminal，不算业务完成 |
| plan running | `PlanStore` 按作用域/revision CAS 领取 | 节点完成并验收后释放依赖；最终 completed/blocked/failed/review_required/waiting_approval | 重启把遗留 running 标 interrupted，显式续跑才再领取 |
| plan blocked/failed/review_required/interrupted/waiting_approval | 调度器聚合缺项、失败、复核和暂停 | 正确节点有条件恢复；未知写入先核实；已有完成节点保留 | 当前 `_RESUMABLE_STATUSES` 支持；错属缺项自动纠正和具体退回闭环属阶段 3 |
| plan completed | 已有成果及节点验收达到计划结束条件并保存 | 可读取成果；失效证据须影响相应验收；不可因运行刷新重做写入 | 当前完成计划存在读取分支；统一协议转换与证据重验仍必须保留 |
| approval pending/decided/stale/cancelled | `ApprovalStore` 创建/原子决定/失效/停止 | 仅有效决定可恢复；版本改变重新绑定；停止不再授权 | 当前 revision、idempotency、scope 与快照已存在 |
| tool receipt started/completed/failed/waiting/unknown | `ApprovalStore.record_call` 与工具执行路径 | 确认完成可复用；读错误可有界重试；未确认写入保持 unknown | 不能从运行 error 推断业务未发生；具体存量 state 按执行器解码保留 |

### 统一错误分类（后续行为，不新增一套调度器）

| 类别 | 判定依据 | 恢复或结束规则 | 实施阶段 |
|---|---|---|---|
| 可重试瞬时错误 | 已确认只读或未开始副作用，网络/限流等临时故障 | 原范围、累计预算内有限重试；耗尽后已有结果和缺口 | 2 |
| 需要改变策略 | 同操作持续无进展、证据不足或方法不适用 | 主收到可操作反馈，改派受影响节点；无收益则收尾 | 2、3 |
| 缺必要输入 | 缺项确实影响本节点目标，且现有输入无法补齐 | 先纠正归属，共同缺项问一次，准确接续已绑定节点 | 3 |
| 权限/外部阻塞 | 无当前许可、登录、保密或超出任务授权 | 仅真实新增授权请求用户；可交已有成果和缺口 | 2 |
| 未知副作用 | 请求可能已提交但无可信结论 | 查原任务/回执；不重放写入，不谎报取消/未执行 | 保留现状，1—3 回归 |
| 终止性错误 | 非支持协议、不可恢复存储/执行故障或预算截止 | 不依赖额外模型的安全说明；存储不可用显示保存/状态未知 | 1 |

当前错误类型散落于中间件、执行器和领域服务；上表冻结共同语义，不宣称已有单一完整分类实现。所有类别必须以真实异常/回执作依据，不能通过关键词直接更改权限或任务成功状态。

## 5. 主低权限与上下文不变量

以下前六项已有定向测试验证；后两项明确列为后续目标。测试通过不代表真实模型质量、外部工具可用性或整个系统已验收。

| 断言 | 当前机制与可执行证据 |
|---|---|
| 主工具不能直接执行业务 | `agent.py:3048` 与 `roles.ORCHESTRATOR_OPERATIONS`；`NdtTools` schema 和 execute 都核权。`test_ndt_orchestration.py::test_operation_schemas_match_real_permissions` |
| 项目/独立、联网开/关均不向主暴露网页执行 | `test_ndt_web_switch.py::test_actual_lead_catalog_never_executes_web_with_or_without_project`；联网开关作用于 worker，委派关闭不回退主执行 |
| 临时 worker 不继承主私有历史和长期记忆 | `experts.py` 创建独立子 config；`test_temporary_workers_are_task_defined_and_do_not_inherit_memory` |
| 子对话和普通工具原包不回流主模型 | `test_parent_gets_worker_delivery_but_not_source_or_worker_messages` 以编译图模型请求核验；不是只检查提示词 |
| 独立范围无项目服务；代码工具仅隔离 provider | `test_standalone_uses_same_orchestration_without_project_access`、`test_only_isolated_provider_enables_code_tools` |
| 投影不破坏原审计，必要证据必须实际读齐 | `HandoffContextMiddleware` 请求副本投影、`project_lead_context_messages` 同时用于摘要；`test_ndt_handoff_context.py`；知识分页同范围且来源重验/实际页入上下文测试 |
| **目标：**所有主请求无完整原始工具包和重试日志 | 当前 projection 删委派 timing/usage/tool_calls/tool_results 与知识私有 snapshot，但保留领域结果和不识别/损坏消息；不能将现有局部保障描述成全量保证。阶段 3 对完整请求快照验收 |
| **目标：**必要证据临时核验后退出常驻视图 | 当前 `read_knowledge_handoff` 可送入有界已读原文，限定范围/哈希/页完整；不是任意检索权。阶段 3 收敛生命周期，摘要不能取代来源核验，不默认多加独立 reviewer |

主上下文可包含目标、约束、确认后的状态、关键结论、受范围约束的引用，以及当前复核必要的有界原文。不能写成“绝不接收任何原文”，否则现有来源核验会失真。普通任务由主核对目标/冲突；仅领域规则或明确请求要求时用现有质检角色/临时子任务独立复核，不新建 reviewer 执行体系。

## 6. 版本兼容矩阵

`L` 表示本次基线语义，`N` 表示后续版本化自主执行语义；只是本文记号，不是现在已有配置值。当前运行 metadata、计划记录没有一套统一自治协议/授权策略版本。已有部件版本继续保留，不把所有 v1 解释成同一版本。

| 数据/读写组合 | 当前已知格式或行为 | 冻结的兼容规则 |
|---|---|---|
| L 运行 → L reader | 现有快照和严格布尔 `ndt_auto_approve_tools`、`ndt_web_search_enabled` | 保持原语义；缺省不能重新解释为扩大授权 |
| L 运行 → N reader | 后续新增能力 | 先兼容读取，缺版本明确映射 L；续行不重置预算/授权，不自动转 N |
| N 运行 → N reader | 阶段 1—3 扩展现有 metadata/快照 | 创建固定版本；运行中不混用旧审批和新自动准入，不双执行/双计费 |
| N 运行 → 旧程序 | 尚未实现的兼容场景 | 未证明可读则禁止恢复执行；回退只切新运行，保留兼容 reader 处理存量 |
| 新运行 → 旧共享计划 | 当前计划跨会话限同 owner/project；独立计划限原 thread | 校验运行、计划、交接、授权版本；显式转换保留完成节点、回执、预算与未知副作用，不重新执行 |
| 长期暂停计划/待审批对象 | 活跃进程为零时仍可能存在 | 分别登记活动运行、待审批、暂停计划；转换或写明显式接续办法后才删旧执行分支；历史只读解码保留 |
| 委派/worker/专家交接 | `ndt-delegation-receipt-v1`、`ndt-worker-result-v1`、`ndt-expert-handoff-v1` | 不仅按 schema 名接受：核对 scope、真实 call/目标、资源版本和副作用；新增字段不得伪造旧缺失事实 |
| 计划与尝试 | `ndt-execution-plan-v1`，attempt_journal_version=1；完整正文与 hash/read coverage | 无完整旧正文不能把截短预览当全文；只对安全可重试未完成节点显式续跑 |
| 知识交接 | `ndt-knowledge-handoff-v2` | 跨会话项目接续重新读齐；独立不得跨 thread；许可撤销/正文变动拒绝；摘要不替代清单 |
| 研究快照 | `ApprovalStore.snapshot` 读内联 v1 / 正文引用 v2；引用核 hash 后水合为运行 v1 | 先读后写；旧内联 reader 不能执行 v2 引用；正文缺失/损坏拒绝，不把引用当正文 |
| 领域历史版本 | 既有项目登记/报告/成果验证器各自兼容 | 不强制批量改写领域对象以追平自治协议；当前权限与版本复核继续生效 |

版本切换验收必须同时包含：新/旧运行恢复，旧等待审批的有效决定，项目跨会话旧计划，独立计划拒绝跨会话，暂停计划处置，成果原文可取回。影子比较仅比较决策或回放读证据，不双发业务/付费工具。

## 7. 后续阶段精确文件落点

下面是初始影响清单，不是要求每阶段把所有文件都改一遍。实现前逐项确认调用链；未动文件作为回归边界。新增字段优先放入现有 JSON/模型；确需 NDT 数据库列时，使用 `backend/app/ndt/migrations.py` 的既有扩展式迁移入口；harness 数据模型走其现有迁移机制，不能只改模型或要求重建数据库。共同持久化缺口的直接落点为 `backend/app/ndt/models.py`、`planning.py`、`approval_store.py` 和现有运行 store。

### 阶段 1：先统一收尾

- 后端：`backend/packages/harness/deerflow/runtime/runs/worker.py`、`manager.py`、`schemas.py`、`store/base.py`、`store/memory.py`；`backend/packages/harness/deerflow/runtime/journal.py`、`execution_trace.py`；`backend/app/gateway/services.py`、`approval_service.py`、`app.py`、`deps.py`、`routers/thread_runs.py`、`routers/runs.py`；`backend/app/ndt/agent.py`、`approvals.py`。
- 持久化核对：`backend/packages/harness/deerflow/persistence/run/sql.py`、`backend/packages/harness/deerflow/persistence/run/model.py`、`backend/packages/harness/deerflow/runtime/events/store/db.py`；Gateway 有 session_factory 时实际组装 `RunRepository`，不能只更新内存 store。若改变 SQL 列还须补既有 harness 迁移。
- 前端：`frontend/src/features/ndt/conversation.tsx`、`stream-follow.ts`、`stream-rendering.ts`、`report-generation-session.ts`，共享流消费者按调用搜索纳入。
- 检查：`backend/tests/test_ndt_run_outcome_storage.py`、`test_ndt_delivery_recovery.py`、`test_run_journal.py`、`test_run_worker_rollback.py`、`test_gateway_run_recovery.py`、`test_cancel_run_idempotent.py`、`test_run_sqlite_contention.py`；`frontend/tests/unit/ndt-stream-recovery.test.ts`。
- 替代：异常分支先公布终态再补消息；UI 固定次数补读作为交付判据。阶段 2 以前只改变收尾，不提前启用新授权语义。

### 阶段 2：任务授权、预算与有限恢复

- NDT：`backend/app/ndt/approvals.py`、`approval_review.py`、`approval_store.py`、`models.py`、`roles.py`、`integrations.py`、`tools/__init__.py`、`services.py`、`software_plugin.py`、`research.py`、`conversation_files.py`。
- Gateway：`backend/app/gateway/services.py`、`approval_service.py`、`routers/thread_runs.py`；沙箱：`backend/packages/harness/deerflow/sandbox/tools.py`、`file_versions.py`、`file_operation_lock.py`。
- 既有预算边界：`backend/packages/harness/deerflow/agents/middlewares/tool_call_budget_middleware.py`、`token_usage_middleware.py`、`tool_output_budget_middleware.py`；MCP 来源与缓存：`backend/packages/harness/deerflow/tools/mcp_metadata.py`、`backend/packages/harness/deerflow/mcp/cache.py`。不把远端提示当服务端授权规则。
- 前端：`frontend/src/features/ndt/conversation.tsx`、`approval-dialog.tsx`、`approval-notifications.tsx`。
- 检查：`backend/tests/test_ndt_tool_approval_modes.py`、`test_ndt_phase_approvals.py`、`test_ndt_supervised_approval.py`、`test_ndt_approval_execution_guards.py`、`test_ndt_model_admission_budget.py`、`test_ndt_sdk_plugins.py`、`test_ndt_sdk_report_sources.py`、`test_sandbox_tools_security.py`。
- 替代：范围内额度追加的逐次主模型/人工审批、所有写入同强度审批、单工具失败冻结整个研究；保留未知副作用保护和真实用户授权。

### 阶段 3：工单、交接、证据和质量闭环

- 任务与持久化：`backend/app/ndt/delivery_goals.py`、`plan_handoff.py`、`planning.py`、`models.py`；子链：`experts.py`、`delegation.py`、`expert_handoff.py`、`backend/packages/harness/deerflow/subagents/executor.py`。
- 主收敛：`backend/app/ndt/agent.py`、`approvals.py`、`roles.py`、`tools/__init__.py`；上下文：`backend/app/ndt/kb/handoff.py`、`backend/app/ndt/memory/middleware.py`、`backend/packages/harness/deerflow/agents/middlewares/summarization_middleware.py`。
- 规则：`configs/ndt.experts.yaml`、`skills/public/ndt-workflow/SKILL.md`；领域复核按受影响入口核对 `backend/app/ndt/report_review.py`、`reports.py`、`document_acceptance.py`，不撤销已有来源/事实门禁。
- 检查：`backend/tests/test_ndt_auto_delegation.py`、`test_ndt_orchestration.py`、`test_ndt_execution_plan.py`、`test_ndt_plan_handoff.py`、`test_ndt_handoff_context.py`、`test_ndt_knowledge_handoff.py`、`test_ndt_expert_handoff.py`、`test_ndt_goal_contract.py`、`test_ndt_goal_acceptance.py`、`test_ndt_context_window_policy.py`、`test_ndt_delegation_boundaries.py`。
- 替代：兄弟指令混入步骤、首缺项决定唯一归属、短摘要承载完整交付、复核退回只给泛化暂停。复用现有轻量委派和复杂计划；权限/恢复契约先在阶段 2 稳定。

### 阶段 4：真实入口组合、迁移和旧路径退出

- 验收器：`backend/tests/evals/evaluate_ndt_planning.py`、`evaluate_ndt_acceptance.py`；门禁：`scripts/ci_backend_light.py`、`ci_frontend.py`、`ndt_baseline.py`。
- 生命周期与协作检查：`backend/tests/test_runtime_lifecycle_e2e.py`、`test_gateway_run_drain_shutdown.py`、`test_ndt_collaboration_acceptance.py`、`test_ndt_action_recovery.py`，并组合前述恢复/版本检查。
- 开关/启动/迁移按现有落点：`backend/app/gateway/app.py`、`deps.py`、`services.py`、`approval_service.py`、`backend/app/ndt/planning.py`、`approval_store.py`；部署入口先确认实际实例，不从历史容器路径推断本次版本。
- 同步文档：`README.md`、`backend/CLAUDE.md`、`frontend/CLAUDE.md`、`skills/public/ndt-workflow/SKILL.md`、现有 `contracts/ndt/` 相关契约及本阶段记录。阶段 0 不提前改变它们的现行行为说明。
- 退出门槛：新运行单一权威路径；旧活动运行/待审批/暂停计划逐项有归宿；新数据可读的回退演练通过后删除旧执行分支，保留必要历史只读解码。

## 8. 本次定向验证与最小修正

本节定向修正仅涉及 `backend/tests/test_ndt_delegation_boundaries.py:34`：将失效的 `app.ndt.analysis.repository.RECIPE_ID` 导入改为现有定义 `app.ndt.software_runtime.RECIPE_ID`。分析 repository 当前使用 `registered_recipe_ids()` 选择本地原生任务，不再导出该常量；测试需要 TelegraphPole 的真实配方 ID 使合成任务可被原生 worker 领取。未恢复已删除导出、硬编码配方值或修改生产行为。完整门禁另外发现的两个测试构造替身修正见[阶段 0 总记录](agent-autonomy-phase0-report.md)。

完整修改前文件保存在 `outputs/autonomy-refactor/phase-0/20261208-baseline/before/test_ndt_delegation_boundaries.py`。运行命令及日志位于同目录的 `delegation/commands.txt`、`delegation-boundaries.log`、`current-invariants.log`；每组有独立退出码和 JUnit XML。

| 本次检查 | 结果 | 覆盖与限制 |
|---|---|---|
| `test_ndt_delegation_boundaries.py` 整文件 | 13 passed，退出码 0 | 固定/临时委派角色与业务边界；3 条依赖/弃用警告，非断言失败 |
| 现有权限/上下文/轻量委派精选 | 25 passed，退出码 0 | 第 5 节前六项及简单任务必须经过 worker 和主复核；1 条依赖弃用警告 |

未新增镜像实现或重复现有断言的测试文件。未把“原始工具包全路径不回流”“证据复核后自动退出常驻上下文”“所有异常都有最终交付”等尚未实现目标写成通过的测试。全量离线门禁、启动检查、协议数据集和真实模型验收须分别引用阶段 0 总记录，不由上述 38 项结果推定。
