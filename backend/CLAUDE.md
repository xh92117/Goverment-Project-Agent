# NDT Agent 后端开发约束

## 当前架构

仓库根是 NDT AGENT。`app/ndt` 拥有编排主智能体、六类固定专家、按需求创建的临时子智能体、项目、数据集、标准证据和成果工作流；`app/gateway` 提供认证、HTTP 与流式运行；`packages/harness/deerflow` 是仍在使用的共享运行框架。应用可依赖框架，框架不能反向导入 `app`。

Gateway 与助手发现默认选择 `ndt`，未指定助手的运行同样需要有效账号、明确的项目或独立范围和会话。其他 agent、旧 `/api/projects` 和 `/api/proposal-drafts` 仅在 `NDT_LEGACY_ENABLED=true` 时可用；旧路由自身也有开关依赖。不得以通用 lead agent 回退绕过 NDT 校验。

`agents/runtime.py` 提供公共配置合并、模型选择和摘要构造；`agents/memory/context.py` 提供共享记忆上下文。NDT 不从旧 `lead_agent` 导入这些函数。内置工具按需导入，知识查询扩展仅在旧业务显式开启时应用。旧申报专家契约（`expert_contract.py` 与 8 类申报专家表）已删除，共用执行器与 `task` 工具不再注入业务专家协议；`NDT_LEGACY_ENABLED=true` 只恢复旧路由、旧技能与知识规则，不恢复专家契约。保留 `deerflow` 导入名是依赖兼容，不代表当前产品叫 DeerFlow。

## 必须保持的业务与安全边界

- 阶段审批持久化 stage_approval_id，重启不能依赖原时限再次触发门禁；申请与标记之间的中断从同阶段持久化申请恢复。调整后取消原模型回复的未启动工具队列，保留已完成和结果未知的回执；连续调整沿持久化后继申请保留最终要求。阶段授权在共享 resolve 入口重核策略摘要与工具目录，配置变化重新申请，循环与超时恢复同样受约束。MCP 来源工具不因 readOnlyHint 或保留网页工具名称取得只读豁免，远端 not_started 声明不能证明无副作用。
- ResearchRun 在供应商调用前通过所属 ApprovalRuntime 保存累计预留；保存失败不进入供应商。waiting_approval 纳入 include_active 用量汇总，同一逻辑运行恢复后不重复累加。当前网页事实按规范 URL 的最新正文哈希过滤旧复核，历史正文与决策不删。Aio 的审批绑定、版本检查、写入锁及读写使用容器解析的同一规范路径；NDT 审批拒绝最终符号链接，旧无审批调用保持既有行为，不能将进程内锁宣称为跨进程 CAS。
- Gateway 的 RunManager/实时流为进程内实现，部署固定一个 worker；同一运行数据库不支持多个 Gateway 实例。首次管理员创建在同一数据库事务中领取 `admin_bootstrap` 唯一记录并插入用户。密码更改/重置使用 `replace_credentials` 原子更新凭据和数据库会话版本；登录轮换与旧哈希升级都必须比较已验证的密码哈希，不能用普通 `update_user` 覆盖并发凭据修改。
- Kubernetes provisioner 仅用于内部服务调用，Nginx 不公开沙箱管理 API。Gateway 与 provisioner 显式共享独立的 `PROVISIONER_AUTH_TOKEN`；缺密钥拒绝服务，只有健康检查免认证。用户 ID 从 Gateway 的有效用户上下文获取，不能由浏览器直接调用沙箱管理接口。
- 每个 NDT 运行在创建 RunRecord 前验证账号、范围与模式；项目对话还需持久化项目绑定。`NdtAgentThreadRow` 比可变 metadata 更权威；不得把普通线程直接转换成 NDT 线程。
- 数据版本、成果版本、幂等键、标准许可及 generation/clause/hash 引用必须通过领域服务验证。专家开始调用模型与主智能体接受结果时都要重查证据。
- 证据失效时，`NdtScopeMiddleware` 必须同时重置消息/摘要并保存服务端 `ndt_invalidated_actions`；客户端不得写该标记。错误不能被吞掉后继续使用历史结论。
- `search/evidence` 操作在审计 references 中保存逐条证据的 `evidence_statuses` 快照（状态、核验来源和日期）。重查必须比对每次观察；同一条款去重读取不能跳过其他操作的状态比对。状态快照变化或旧记录缺少快照均触发上下文重置，不删除审计、不改写不可变证据引用；重查后的历史版本可继续使用，但不能据此视为现行标准。
- 主智能体只持有 plan、delegate、delegate_temporary 和澄清工具，不直接执行检索、写作、分析或编程；无需工具、项目资料、外部事实核验或专业判断的简短常识问答可直接回答，其余具体问答须委派。关闭委派时仅保留该简单问答例外，不回退执行其他工作。
- 明确要求编写正式通知、报告、方案等文稿时，`FormalDraftDelegationMiddleware` 在首轮只开放并强制选择 `ndt_action`；只有匹配本轮委派调用 ID 的成功执行回执（或已完成计划）才可放行模型交付。模型直接写稿、委派失败或关闭委派时返回安全提示；门禁前的模型文本不流式输出，工具调用消息中夹带的正文被清空。该确定性规则范围刻意窄于全部任务意图，不代表其他委派请求已获得服务端强制路由。
- 子智能体每次新建消息上下文，不继承主对话、兄弟上下文或项目记忆。固定专家绑定专业技能；临时角色由任务的 role/task 定义，不持久化到角色或技能配置。工具请求须通过服务端白名单，不允许生成的角色扩大权限或继续委派。
- 通用主智能体同一模型响应内超出 `max_concurrent_subagents` 的 `task` 调用保留原调用 ID，并逐项返回可见的工具错误，不静默删除。NDT 请求级 `subagents.research.max_reported_tokens` 默认不限制；配置后根据已上报 token 用量停止后续模型调用，缺失用量时保守停止；并发在途调用可能越过阈值，这不是精确费用硬封顶。研究续派只为有望填补原任务必答证据缺口的新查询。
- 新委派必须返回 `ndt-delegation-receipt-v1` 服务端回执：执行器状态、耗时、模型/工具调用统计、按调用 ID 匹配且区分成功/失败的工具结果、NDT action 审计结果及有限产物引用。`execution_status=completed` 不等于业务完成，`verification.business_complete` 保持未判定；主智能体须复核 `unverified_text`/`lead_review_required` 后才能依赖其写入。相同运行、相同权限/附件/项目修订下的完全相同新任务共享执行结果；`research_id` 续派不得被去重为旧批次。成功的状态变更递增共享修订号，避免复用变更前结果。外部用量按去重后的 `source_run_id` 同时累计 token 与 `_llm_call_count`。
- 委派回执的 `usage.model_attempts`、`model_responses`、`model_errors` 与 `unknown_usage_calls` 由该专家的回调运行 ID 去重统计；失败或尚未返回用量的尝试计入未知。`count_source=message_fallback` 表示回调统计不可用，仅以消息数代替，不能当作精确尝试数。供应商 SDK 内部重试不在回调尝试数内。复用回执共享原委派 ID，用量汇总不得重复计费。
- `plan(nodes=...)` 是主智能体唯一的服务端 DAG 调度入口，最多 12 个节点；schema 必须拒绝重复/未知依赖和环。调度器按最长下游深度优先启动就绪节点，并行度仍由既有子智能体 semaphore 控制。节点最多尝试 3 次，只把 `completed` 且满足 acceptance 的有限上游交付作为资料传给依赖节点。`delivery` 只用于不调用工具的纯文本，`tool_executed` 必须逐项命中分配给临时专家的 `required_tools` 且有成功的匹配工具结果，`ndt_action_verified` 必须逐项命中成功审计的 `required_operations`；`analysis_succeeded` 仅供数据专家读取已接受的结果，须同时有结果 ID 与输出哈希；`result(wait_seconds=60)` 可限时等待，超时后保留可接续状态；各类验收不得在临时节点混用，需要混合能力时拆成依赖节点，也不得以任意一次工具调用替代指定动作验收。纯文本和外部工具结果必须停在 `review_required`，主智能体核对原文及证据后用 `reviewed_nodes` 提交节点 ID、完整原文 SHA-256 与具体复核说明，才能在最新修订上放行；无法确认时用 `retry_nodes` 重做。固定专家在 `delivery` 节点实际执行工具时同样不能通过文本验收。任何未由 `required_operations` 声明的成功写操作都必须阻断计划；失败尝试若已有成功的写操作，必须停止整节点重试并进入恢复门禁，避免重复副作用。`waiting_parameters` 与专家动作阻塞不得自动重试，前者进入人工输入门禁。失败、阻塞或 `review_required` 阻止下游但不停止独立分支。研究 needs_more/partial 可在尝试额度内用同一 research_id 续批，ready_for_review 必须停在主智能体语义复核门禁。节点委派继续通过 NdtTools.execute 产生独立 action 审计；计划 action 只保存汇总引用。主智能体没有 `read_file`，因此 `ndt_action` 结构化结果不得被通用长输出机制外置到不可读取路径；节点数、交接长度及产物引用负责限制上下文。旧 `plan(steps=...)` 保留为不执行的兼容契约。一个 plan 工具调用内多个专家的 SSE 用量缓存必须累加，不能由最后完成者覆盖。
- `ndt_execution_plans` 按 owner/project 共享项目计划并记录发起 thread，独立对话仍按 owner/thread 隔离；保存不可变节点定义、有限节点交付、状态和递增 revision；长回答最多保存 4,000 字符，不保存隐藏推理。恢复必须提交同范围 `plan_id` 与最新 `expected_revision`，可用 `retry_nodes` 选择失败根节点；服务端自动包含其未完成后代，拒绝重跑 completed 节点、旧 revision 和跨范围计划。恢复沿用原节点权限与 acceptance，不允许客户端替换定义。网页研究的 ResearchRun 仍限当前运行，跨运行恢复 review/未完成研究节点时重新研究，不伪造旧 research_id 续接。独立对话使用同一持久化调度器，但 schema 执行层仅允许 temporary 且禁止 `ndt_action`，不得出现固定专家或项目能力。
- 复杂计划评测使用 `tests/evals/evaluate_ndt_planning.py` 驱动真实独立 NDT graph；默认只允许离线 `validate`，模型执行必须同时显式传 `--live-model` 和 `--model` 并进入临时隔离状态。计划采用率、结构匹配率和执行完成率不是业务正确率；只有与当前 trace hash 绑定且覆盖全部运行的人工标签才能生成 `task_accuracy`。
- 专家使用有范围限制的 NdtTools，schema 与执行权限同时收窄；`custom_agents` 不能扩大 NDT 权限。质检及临时子智能体的 NDT 工具只读；成果复核、批准和定稿流程已删除，不能由 Agent 恢复。临时子智能体可按任务选用已配置的 web 工具；全局 MCP 工具当前仅管理员可用。沙箱工具仅在已配置 Aio 隔离提供器时开放，不能用 LocalSandboxProvider 获得宿主执行权限。
- 标准专家先查本地授权证据；若用户授权联网，主智能体以 `allow_web=true` 再次委派。可复用首次委派的 `action_id` 作为 `local_check_action_id`；未提供或记录不可用时，服务自动先执行本地标准核验，再为标准专家装配已配置的 web_search/web_fetch。NDT 子任务的 web_fetch 接受本轮 web_search 返回的 URL，以及任务中用户明确给出的公开 URL；底层仍拒绝内网、凭据和敏感查询参数。官网目录可确认编号、名称、版本、状态、日期、发布机关和适用范围，但不能升格为授权条款、限值或合格判定。主智能体仍不直接持有网页工具；全局 MCP 服务器缺少逐用户授权时，只对管理员开放。
- 长草稿/普通资料经 `draft_read`/`materials_read` 分页读取，续页校验 expected_version/expected_hash；不得返回专家无权执行的 read_file 指令代替正文。完整复核须读完 next_offset。
- `datasets/analyses` 工具使用 `limit`（1–100，默认 100）与 `offset`（默认 0）；工具 v2 的 data 为 `{items, offset, limit, next_offset}`，不再是裸列表。复用服务的账号/项目过滤及稳定排序，满页时最多多查一条确认是否还有下一页。完整发现或判定不存在前须读到 `next_offset=null`；并发增删后从首页重查，不把实时 offset 分页视为冻结快照。HTTP 列表契约保持原样。
- 主任务停止须等待专家异步工具清理完成；运行仍在清理时不得接受同线程并发执行。专家模型错误/安全终止必须传播失败，成功、失败与取消均结算已知用量。主智能体保留 DanglingToolCallMiddleware 以支持中断后续聊。
- 主运行与子智能体使用不同异步循环，OpenAI 兼容模型的 HTTP 客户端不能跨模型实例共享连接池；模型工厂使用 Timeout 对象避免库的进程缓存，同时保留配置的超时值。
- 项目记忆按账号/项目隔离，缺项目不能回退到通用用户记忆；既有项目会话的下一轮须刷新已保存记忆。摘要前记忆刷新及摘要模型同样受证据检查约束。
- DOCX 本地图片必须在已校验 base_dir 内；缺失 base_dir 时拒绝本地图片。证据 URI 保持账号、许可及核验状态检查。
- 线程读取验证所有权；删除时先清事件再清归属。CSRF、Cookie、下载、路径穿越和账号隔离不得因兼容旧业务而放宽。
- `User.email` 是兼容旧 API 的唯一登录账号字段，支持已校验的邮箱或 3–64 位 ASCII 用户名；用户名以字母开头，仅允许字母、数字、点、下划线和连字符，精确匹配。不得通过特殊账号硬编码绕过密码或角色检查；公开注册仍仅创建普通邮箱用户。
- `analysis_available` 与 Recipe 由实际安装检查决定；Windows 电杆仅开放固定程序版本的原始 JSON 结果。不得推断未确认的单位、工程准确率或正式报告批准。

临时网页研究携带 research_id 续派且 tools 为空时，从服务端原始绑定继承工具；必须先匹配账号、会话、项目、专家类型和角色，再校验当前目录与完整绑定。不得从客户端摘要推导权限；显式改工具仍拒绝。操作 references.tools 记录实际授权工具。续派目标变化使用 ResearchGoalsChanged，在项目和独立入口均返回 research_goals_changed 与省略 research_goals 的纠正提示，不改写原始目标或暴露任意异常文本。

## 配置、数据与归档

多软件目录位于 `configs/ndt-software/*/manifest.json`，`NDT_SOFTWARE_PACKAGES_DIR` 可由管理员替换目录。SDK 安装文件随源码存于 `instrument-sdks/<software_id>/<platform>`，以源码位置解析；`NDT_SOFTWARE_RUNTIME_ROOT` 可显式覆盖根，相对值也以源码根解析。电杆使用 telegraphpole/windows，不回退用户工作区旧安装。账号数据目录只保存任务副本、日志和结果。机器授权 `.lic` 被 Git/Docker 忽略，厂商原件不可被换行归一化修改。

目录读取、SOP 与批量预检由 `app.ndt.software` 提供，预检不会创建分析任务。method_family=elastic_wave 的软件共用 ndt-data-validation；其他方法另编写绑定技能。通用流程留在技能，厂商特有格式/参数/平台/结果字段只在相应版本 SOP 中维护。`software_catalog/software_sop/software_preflight` 为受控只读操作，动作审计固定包/SOP 版本。成对 BIN/OAC3 保存原件和双文件 hash；仅结构校验，不推断采样单位或工程结果。清单或个人技能上传不能自行启用 native 执行。

`app.ndt.analysis` 复用现有任务表提供 submit/result/cancel/retry；`software_runtime` 固定 EXE/DLL hash 和控制台协议。一个 Windows 应用目录/数据库使用一个 worker，独立工作副本受 Job Object、超时与输出阈值约束。取消需确认停止，中断任务不自动重跑，重试保留旧任务。结果先保存校验过的不可变 Artifact，再事务接纳；原始 SDK 字段不得填充尚未验证的标准化 metrics。Dataset 通用 analysis_ready 与按操作预检是不同层级。

根 `config.example.yaml` 是唯一 NDT 安装模板，配置版本 18；`configs` 只保留 NDT 主智能体、SOUL、六类专家、离线基线和普通资料索引示例。`skills/public` 发布七项 NDT 专业/工作流技能及 Agent-Reach 公共搜索技能，实际自定义技能仍可按既有规则加载。

Agent-Reach 替代 ndt-multi-search，绑定标准/政策专家及获配网页工具的临时专家。NDT 的 web_tools 在内存中将旧 simple_web 两项默认工具映射至 agent_reach，显式配置的其他供应商保持原样；旧技能绑定在角色解析时迁移。搜索默认按百度、Exa、Bing CN 排序，百度只在服务器设置 `BAIDU_SEARCH_API_KEY` 时可用；没有密钥时 auto 使用 Exa。百度走官方千帆网页搜索 API，Exa 走既有 MCP SDK，Bing CN 走公开搜索页面；单次调用只访问一个已启用供应商，失败不自动暗中消耗下一家。验证码、错误结构与未知响应报告失败，不将其当作无结果。Jina 读取失败后只允许官方域名直接抓取；不执行上游 CLI，不授予 Shell，不绕过用户/项目隔离或标准联网授权。

`app/ndt/research.py` 的 ResearchRun 由每次 Gateway 图构造创建，服务端控制搜索/抓取预留及累计用量、主/子执行模型调用次数和研究窗口。跨执行线程用短同步锁保护计数，不持锁等待网络。网页预算从通用 per-task 中间件移交本批包装器，其他工具限制保留。固定和临时网页专家均可通过 research_progress 提交阶段结果；未覆盖所有目标、引用不是已读原文片段时不能接受 complete。ready_for_review 只证明引用可定位，主智能体仍核验语义。研究 ID 只在当前运行及相同权限绑定内续派，保留目标、来源和消耗，不传递父/兄弟对话。来源授权不能从阶段摘要中的 URL 推导。取消等待工具清理后才释放批次预留，不允许旧批次回写。项目研究结果进入既有 action references；当前实现不跨进程恢复研究状态。Token 用量为辅助观测，缺失标未知；摘要/后台记忆等独立模型路径沿用原有用量记录，不计入这项执行模型次数上限。

共享模型额度接近上限时，剩余专家调用仅用于 research_progress 交接及纠正；主智能体最后两次调用禁止新委派。研究窗口或专家执行窗口剩余不足 min(30 秒, 窗口的 20%) 时也进入交接，不增加总额；并发专家共享尾部额度，不保证每个专家都有两次交接机会。工具 schema 收窄和执行拦截同时生效。gaps 仅为原目标必答缺口，optional_followups 不阻止 complete；服务端不自动把必答缺口改成可选。引用错误逐条反馈，省略 claims 或传 null 复用本批有效引用；传列表替换，显式 [] 清空引用，不能恢复被撤回条目。始终保留原文与目标校验。

阶段报告建议 summary 不超过 200 字，只保留必要连续原文与缺口，避免重复 URL 和检索过程；这是生成指导，不改变原有 schema 长度上限。已接受引用合并连续空白，原始正文、哈希与校验规则不变。专家结束时若仅有一个 research_progress 解析失败调用且 finish_reason=length，每批最多在剩余专家总额度和研究窗口内安排一次精简重交；aafter_agent 跳回正常模型循环，重新经过权限与模型计数，不能在 handler 内绕过检查直接重试。替换原消息时保留 ID/usage，清除不完整参数及原始 provider tool_calls/function_call，不修复或执行残缺 JSON。重交时仅开放阶段提交，二次截断、已提交/关闭、资源耗尽或安全/错误/循环终止标记均不再重交；检查后预算若被其他专家消耗，真正模型调用前仍须原子复核。主智能体的两次保留额度不能挪用，失败用量与成功用量都纳入记录。

未提交阶段结果时，source_handoff 返回最近最多四份已读来源，每份最多 1,600 字符，带截断和遗漏数量、完整 URL 与正文哈希，标记 unreviewed，不生成已核实 claims。专家清理完成后重新生成交接包，避免遗漏在清理期间完成的读取。最终来源补全在 ResearchMiddleware.after_agent 执行，仅使用本运行具有有效原文引用的来源，最多补 16 个遗漏链接；不补仅搜索到或仅抓取成功的来源，不声称这些链接必然支持最终结论。更新原 AI 消息且不新增模型调用；RunJournal 的 append 模式只保存补充文本并保留原答案摘要，前端按消息 ID 与追加标记显示新增部分。

网页专家交接的 answer/summary 使用服务端中性说明，纯网页任务的专家原始自由摘要仅留在内部阶段记录，不作为主智能体的事实依据。混合专家尝试过非网页工具时，原输出另存 other_work_unreviewed，便于定位成果或操作记录；该字段明确未复核，不能证明文件存在、操作成功或网页事实，使用前须另行核验。EvidenceClaim.statement 可为空以兼容已有交接，非空时是待复核陈述。主智能体 ResearchMiddleware 注册只读 research_review，临时专家工具目录禁止此保留名称；这不是新增网页或项目执行权限。有引用且批次已结束、尚未复核、调用后仍可保留一次最终答复时，模型只开放此工具并强制选择它，同时拦截其他工具。没有引用时不增加复核调用。每条引用带最多前后各 240 字符的归一化上下文，各来源另给前 600 字符的页面片段，明确截断；不改变原始正文或哈希。

research_review 按当前运行的 research_id/batch 校验批次，逐一覆盖全部引用索引，拒绝重复、遗漏、未知或过期批次，多批次提交原子接受。supported 需要非空窄结论、已识别页面性质及兼容的支持级别；catalog_record 包括单条目录详情，listing 为栏目列表，两者不允许 body 支持级别。document 专指公告、反馈或文件实质正文，metadata 包括标题、状态、日期及替代关系字段。服务端不把关键词命中视为语义证明，记录状态明确为 model_reviewed；页面分类和蕴含关系仍可能被模型误判。续派使旧批次复核失效，最终事实视图仅收录当前批次 supported 条目；已有复核时，来源补全排除 unsupported/uncertain，未复核来源仅沿用“供核对”附录，不宣称支持答案。

语义复核占用同一 ResearchRun 的模型额度，不建立额外付费模型路径；资源尾部通常是一轮复核及一轮答复。仅剩一次时不发起复核，未知结论不晋升为 supported。复核参数因 length 截断时不修复或执行残缺 JSON，清理原始调用元数据并沿正常图进入最终交付，未复核保持未知；不重试复核、不绕过权限和预算，不恢复安全终止。最终交付提示限定用户原问题，逐事实绑定实际支持它的来源，不额外推导工程、检测方案或合同换版建议。模型复核和生成均不构成形式化正确性保证。

默认数据根为运行账号的 `~/NDT Agent`。禁止凭磁盘上存在旧目录就回退到 GP Agent 或源码内运行目录。`GP_AGENT_HOME`、`GOVERNMENT_PROJECT_*` 只允许在 `NDT_LEGACY_PATHS_ENABLED=true` 的显式迁移中使用；常规配置用 NDT 变量。框架 `AGENT_BASE_*` 是当前有效变量，`DEER_FLOW_*` 仅为旧调用方读取兼容。

旧业务模板、技能和演示脚本在根 `archive/`，不进入镜像，也不自动恢复。上游配置参考在 `docs/reference/harness/configs`，不是安装模板。历史资料不能覆盖账号自定义 SOUL 或当前配置。

本机 `.env`、模型密钥、JWT、数据库和本地备份不能提交。数据迁移使用显式路径、校验副本及可恢复清单。`ProjectStore` 仍是 NDT 共用存储；默认类型是中性的 `project`，NDT 服务显式指定领域类型。

## 开发与验证

网页评测位于本地 `backend/tests/evals/evaluate_ndt_research.py`，沿用隔离基线环境，公网检索和真实模型分别显式开启。答案参考不得传入被测智能体，开发集和保留集按标准家族分开。执行完成、官方域名命中及原文片段可定位不能替代语义正确性；未复核指标必须保持空值。国家标准目录 `openstd.samr.gov.cn` 的两个 `newGbInfo` 路径及 `std.samr.gov.cn/gb/search/gbDetailed` 优先直读并保留 Jina 回退；其他页面维持既有读取顺序。不得扩大 URL 授权、直接读取域名或跳转权限来提高评测分数。

P3 评测器支持 `fixed_batch`、`large_batch`、`adaptive` 三臂策略及缺失配对检查；三臂沿用同一总工具额度、模型、问题和证据校验。真实模型调用前必须用根 `.venv`，并通过所选供应商的 SDK/密钥预检；应先以不消耗模型额度的 `collect --live-tools` 验证供应商。若服务异常，`status=completed`、搜索次数或 token 数都不能作为策略效果结论。首轮六组因旧 `backend/.venv` 的 SDK 不兼容而无效；百度接入后追加授权下的六组配对完成，但未做独立盲审。`ut-old/adaptive` 在 `partial`、无 claims、无 `research_review` 时曾生成“已核实”措辞，不得把该轨迹计为已审核成功。现由 ResearchMiddleware 在末次额度前对未复核研究直接生成中性交付，且在最终消息出口替换其他未复核研究的模型答复；只展示其他当前批次的 supported 结论、原目标缺口及明确待核对的有限来源，不复制专家摘要或网页正文。Gateway worker 的运行期流门禁还会抑制未复核主模型消息及其未经替换的 values/updates 快照，保留最终安全状态和安全终止消息；已隐藏的消息 ID 在本轮后续快照中继续隐藏。门禁后的真实模型效果尚未重测；详情见本地 `docs/ndt/orchestration-policy-p3-2026-09-29.md`。

按项目分发要求，测试目录、验收脚本、离线测试配置和测试结果仅在本地保留，由 Git 忽略。删除一次性产物时保留最终验收证据及数据回滚清单；新克隆不含测试资料，不能据此声称测试已运行。

Windows 首选根 `start.bat`：Gateway 10086、前端 9527。`ndt-agent.code-workspace` 调试 `backend/debug.py`，走正常 Gateway 认证和项目工作流。容器内 Gateway 8001、前端 3000；`backend/langgraph.json` 注册 `ndt` 图。

本地 Docker 入口为 `docker/docker-compose.local.yaml`，宿主机仅监听 127.0.0.1:2333 / 2334。`.env.docker.local` 保存密钥与独立数据根，不能提交或进入镜像；正在运行的原生服务与 Docker 不共写 SQLite。镜像必须包含 MCP、documents、search 可选依赖和 `configs/ndt.SOUL.example.md`。

Docker 构建将源码 SDK 发行目录复制到 `/app/instrument-sdks`，须保留厂商 `.so` 和说明文件，但排除 `.lic`。当前 Linux 镜像不能运行 Windows 电杆适配器；不得因 SDK 文件已入镜像就开放分析能力。

根 `.venv` 是唯一开发环境。运行 `scripts/ndt_baseline.py ndt-startup` 验证真实 ASGI/SQLite/CSRF/流式链路；其本地脚本模型还经 HTTP 检查独立会话上传、临时子智能体文件读写、产物下载和账号/会话隔离，不产生付费调用，也不代表真实模型业务判断正确。标准公共资料的已认证读取和候选成果草稿导出应按现行接口断言，不恢复已移除的成果复核/批准/定稿端点。`backend/tests/conftest.py` 在模块导入前隔离运行根、数据库、知识库、扩展配置和日志，禁用隐式 dotenv；不要把测试用户写进真实账号目录。真实模型测试保持显式 opt-in。

每次代码变更同步相关 README 与本文件。为改变的业务边界运行有意义的回归；不能通过关闭权限校验、删掉失败断言或声称未运行的测试通过来完成任务。关键回归包括 `test_ndt_legacy_cleanup.py`、`test_ndt_config_skills_migration.py`、NDT 阶段测试及认证/路径隔离测试。

旧完整框架开发说明保存在 `archive/harness/development-guides/backend/CLAUDE.md`，仅作历史参考；当前约束以本文件及 NDT contracts 为准。


## 项目与独立对话

左侧项目可展开并新建项目内对话，独立对话单独列出，首页不自动选择项目。主题切换在个人中心下方。明确传 `project_id: ""` 表示独立对话（通用/问答/方案/分析/报告模式），共享主智能体 SOUL 与编排规则；具体工作委派临时子智能体，可按任务使用已配置外部工具，但不加载项目工具、固定项目专家或共享记忆。省略范围仍拒绝；已有对话不可改变所属范围。项目数据及成果操作仍要求真实项目及持久化绑定。

独立对话的普通上传走现有 thread uploads 接口，UploadsMiddleware 只把当前账号当前会话文件清单交给主智能体；主智能体没有文件工具。默认 LocalSandboxProvider 下，临时子智能体仅可使用 `read_conversation_file` / `write_conversation_file` 对本会话 UTF-8 文本作有界读写，不能访问任意宿主路径或执行代码；已配置 Aio 隔离提供器时沿用沙箱文件工具。输出文件须实际写入本会话 outputs，工作台从同范围 artifacts 接口展示。项目检测数据仍走数据集导入与版本绑定，不得将普通会话上传冒充权威分析输入。


## 工作台操作与个人设置

新建对话先选择可选项目，再进入空白通用对话；所有模式可在独立对话中进行文本交流，真实项目数据和成果操作仍需项目范围。侧栏项目与对话支持重命名、删除，项目/成果删除采用账号隔离的 `ndt_deleted_resources` 墓碑，保留原始版本与审计。删除项目后领域接口不可继续访问，删除会话先停止运行。回复头部提供重新生成与单一保存入口；成果全文弹窗使用共享 Markdown 渲染和版本校验保存。数据分析中心及成果中心随侧栏项目联动。个人存储接口只显示当前账号工作区与私有知识库。长期记忆开关存储在账号 `memory-preferences.json`，不修改共享配置，队列与项目更新器重查个人开关。公共普通资料沿用管理员限制；公共标准允许已认证账号按许可读取、检索和下载，写入仍限管理员。普通账号的私有知识库只属于本人。

技能设置页移除专家绑定编辑和说明区。新增技能通过 POST /api/skills/personal/upload 上传 ZIP、.skill 或 SKILL.md，解压至当前账号 users/<id>/skills/custom；列表合并个人技能并标识 personal。个人上传不修改系统工作流或专家绑定，共享上传接口仍限管理员。

电杆接入包 1.3.1 提供 SetPoleInfo 四参数定义及统一批量输入。参数必须完整、有限且长度关系有效，实际调用程序的 SHA-256 仅在可信签名与真实验收后登记；当前 PARAMETER_RUNNER_SHA256=None 阻止参数路径，保留原文件 demo 分析。worker 从冻结 request.parameters 取值；参数失败不得忽略或回退。raw-preview 复用项目所有权与双原件校验，按已确认的记录/采样点/通道 float32 LE 布局读指定记录，峰谷分桶上限 2048，不声明未知单位。详见 docs/ndt/telegraphpole-parameters-and-waveform.md。

项目管线的来源关系固定在不可变成果版本：报告版本可指向同账号、同项目的方案版本、已接受结果和标准证据引用；分析请求冻结可选 `source_plan_version_id` 与数据集版本。证据读取只保存状态、代次、条款定位和哈希等引用快照，不把授权条款正文写入项目通用数据。版本读取返回项目事实快照与来源链，并据当前项目修订、方案当前版本、数据集当前版本及标准状态/索引生成 `revalidation_reasons`；原因表示需要复核，不自动修改历史版本或认定工程结论。跨项目已发布结果继续用既有发布快照，不能将源项目的方案版本直接挂到目标项目报告。schema 迁移保持 expand-only。


对话附件通过既有 datasets/raw 或 datasets/pair 接口落入账号和项目存储，运行 context.ndt_dataset_attachments 仅接收最多 100 个唯一数据 ID、版本、原件与配套文件摘要。Gateway 在模型启动前核验项目归属和当前版本，主/子智能体运行前再核验；preflight/submit 限于本轮附件，参数取持久化版本，不能遗漏后静默退回原参数。附件约束仅作用于本轮，报告续问通过 analyses/status/result 读取既有项目结果并使用 draft_create 保存，不重新计算。dataset 摘要提供已保存 parameters，不提供原始文件正文。

DeepSeek 模型工厂在调用方关闭 thinking 且没有专用关闭配置时显式发送 thinking.type=disabled，避免供应商默认开启模式与应用设置不一致，导致委派完成后汇总回复报错；显式 when_thinking_disabled 配置优先。

## 上下文与记忆约束（2026-10-09）

应用层 `app/ndt/memory` 拥有 scope、task、archive、outbox/inbox、job、version、event、deletion 与 index；Harness 只提供通用配置、预算计数和异步归档回调，不反向导入应用。迁移 ndt-memory-v2 新增 job_batch/attempt 并一次性回填旧清单与预留，必须保持 expand-only。

压缩前原文/outbox 提交为强门禁，不能变成吞异常的最佳努力 hook。许可可见文本脱敏保存，隐藏推理与受控工具正文不复制。memory.v1 不接受模型传入账号/项目/线程 scope；每次读取、注入和后台提交重新检查权限、来源和删除。模型输入全量计算，当前轮与回执不得截断；容量不足保留检查点并暂停。

逻辑任务持久化且只递增一次；专家继承父任务，不额外递增。自动注入不唤醒；显式读取且成功发送后每任务/条目只记录一次。候选不得确认工程事实，不整体覆盖；固定 manifest、租约 generation、scope epoch、expected revision 和原文引文全部通过后同事务提交变更/收据。供应商内置重试关闭，队列尝试预留与调用计费分开，缺失费用标未知。

读写与六个工程开关独立配置，账号设置不修改公共 YAML。采用标记阻止停用后重启旧更新器。删除撤销后台与旧上下文，清理派生和投影并保守隔离无法区分线程来源的旧 JSON；不得删除隔离标记以恢复旧备份。外部备份删除水位未知不得发布。详细状态及验收入口见 docs/ndt/memory-context-engineering-implementation-20261009.md。

上下文预估与硬门禁复用 `deerflow.agents.context_budget`；未知分词不能假用 GPT 分词并宣称精确。压缩前检查完整系统/工具/历史预算，压力下每步最多三次已归档的完整历史块，允许覆盖 keep 数量，保留当前请求、工具调用/回执配对、动态规则与技能保护。压缩失败不替换该块。`/api/memory/engineering/context` 只返回计数，无任务/供应商调用/记忆读取审计副作用；客户端不能写 ndt_context_budget/ndt_memory_epoch/ndt_memory_refs。主运行发 context_budget custom 事件，专家不混入主上下文占用。

删除按所属项目/独立范围及实际来源选择 scope，不推进无关 scope 的 epoch。后台就绪领取、日预算和归档窗口在 SQL 层筛选；固定清单与来源全文不可为预算截断，相关记忆只是可移除的可选输入。被人工拒绝或待复核的梦境窗口不得自动重复建任务；需要显式重试原清单。并发仅跨范围，范围内仍租约串行。

预算修正约束：`input_payload` 优先复用供应商纯序列化器，计入确实回放的协议字段，不计入检查点消息 ID、usage_metadata 或 response_metadata。关闭记忆时仍绑定 `bind_input_budget` 并使用 `ContextBudgetMiddleware`；启用 NDT 摘要后完整旧历史通过有界批次输入摘要，不因旧 trim 默认值裁掉原文。预览与主请求报告 `summarization_enabled`，空闲预览不调用摘要。摘要关闭的超限请求保留历史并明确提示，不能悄悄发送超预算材料或自动改写用户配置。

压缩开关更新：user_summarization_config 在NDT账号未保存偏好时默认开启，复制摘要配置后覆盖enabled，不变更共享配置或原阈值。新接口只接受严格布尔enabled，归属从require_current_user读取，不能从请求指定；只保存压缩偏好不推进记忆epoch或创建后台任务。memory-preferences.json 可仅含压缩偏好，缺少记忆开关时继承服务器记忆配置，不能因切换压缩而隐式开启记忆。预览、配置检查和两个主智能体分支必须报告并执行一致状态。

上下文预算更新：默认工作窗口272,000 tokens，回复预留8,192、安全余量13,600（5%），可用输入250,208；若模型profile声明更小窗口或更大输出预留，取更小可用额度。NDT按完整系统规则、工具定义与工作消息达到可用输入的80%（默认200,167）触发压缩，不再由旧32,000/50条条件提前触发。召回可能注入的额度提前预留。压缩在下一次模型调用前执行，关闭时仍在80%提示、超限时暂停；字节上界估算保持明确。

网页读取诊断与天气直读：search_scoped_web_tools 将供应商纯文本错误保留为有界 error（500字符），并在 fetches 保存 reported_error，恢复研究快照时仍可区分读取服务连接失败与页面无正文。Jina 适配器仅对 www.weather.com.cn 的 /weather/<9位城市码>.shtml 与 /weather1d/<9位城市码>.shtml 优先直接读取；URL仍须先通过当前任务搜索结果授权。复用 _fetch_direct_text 的域名限定、逐跳验证与长度通知，天气允许域名仅由适配器传入，不改变其他直读调用的默认名单；失败回退原读取器，正文仍需日期、地点及语义复核。
