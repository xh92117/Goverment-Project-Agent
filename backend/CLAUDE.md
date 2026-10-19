# NDT Agent 后端开发约束

报告实现措辞拒绝返回 `wording_feedback`：复用同一有限匹配规则，最多 12 个标题/正文位置、已知短语及截断标志，不回显周围正文或内部标识。行号从 1 开始，start/end 为所检查字段的 Unicode 字符偏移。预检、写事务、历史全文复核及持久化交接共用反馈；模型须只修订命中表述，保留业务限制与事实，不从软件状态推断检测活动或数据缺失。反馈不是补丁，不自动改写来源/正文，不放宽原授权、CAS、两次失败上限或后续语义复核。

报告语义交付复核在 `FormalDraftDelegationMiddleware` 中复用原收尾调用执行 `report_review.review_report_handoff`，仍经过 ResearchRun 准入/计量和上下文预算。`report_source_review` 仅作结构化返回，服务端消费后去除工具调用，不进入执行器或外部目录。按账号/项目读取实际完整报告、登记事实及关联发布快照；原始上下文最多 8 份报告、60000 JSON 字符，超限不截断、不调用供应商。返回后重读版本与来源摘要，不匹配即未复核。结果保存在最终消息，不回写报告、SQL 动作或计划状态，不晋升工程批准；修订仍须重读及原授权/CAS。无完整上下文时按已知零用量释放 token 预留，保守保留已准入的请求次数。

报告前置校验由 `NdtTools` 启用服务/仓库内部 `enforce_report_policy`，不向模型暴露关闭参数；人工 HTTP 与历史版本仍兼容。校验同事务内执行，只有回滚确认后才能记录 `report_validation_failed` 且副作用 `not_started`。`reports.py` 复核实际完整保存版本的发布来源、已识别内部字段和摘要，不能宣称语义或工程合格。专家交接与主回复重新读取，持久化回执保留版本、哈希、复核结果；失败不把已成功写入改成未执行，也不自动重放。测试覆盖入口、实际正文、分页外内容、历史修订、交接版本变化与安全失败。

## 当前架构

复核契约 `ndt-report-review-v2` 按标题/正文的每个含文字行生成块编号，表格各行必须逐一覆盖，只跳过空白和纯 Markdown 分隔行。每份最多 512 块；已发布快照按 JSON 路径展开完整叶值并分配本报告内来源编号，保留字段、数组位置、数字和单位。投影逐项及整体均受 60000 JSON 字符限制，防止重复长路径膨胀；不发送部分材料后声称完整复核。

模型每块返回陈述类型、判定、来源编号和简短问题说明，不抄引文。服务端要求每份每块恰好一次，编号不越界/重复；supported 必须引用来源，not_applicable 仅可用于 none 且无引用，需修订/不确定必须说明原因。服务端按编号回填实际全文行及来源叶值、路径，消除模型改写原句、拼接 JSON 或抄错单位导致的引用错误。旧消息的复核记录保留，后续复核使用新契约；不接受客户端自报批准。

result 被模型判为需修订/不确定，但完整行与一个 result 范围业务叶值原文完全一致时，服务端恢复 supported 并重新绑定原句，保留 model_verdict/model_reason 及 verbatim_business_source_matches 记录。仅规范列表、加粗和边缘空白；不得模糊匹配、删除限定词、换算单位或用登记/警告来源通过该分支。这只验证照录一致性，不授予工程批准。

actual_activity 同时包含已实施和未实施的断言；项目登记或未提供资料不能证明现实活动发生或未发生。仅以登记资料支撑实际活动时服务端降为需修订并保留模型原判定；误标为登记但正文未明确登记/计划性质时同样拦截。逐行覆盖和来源编号保证检查完整性及引用绑定，不证明模型语义判断正确。起草 schema 和报告技能要求保留汇总粒度，不反推完整记录编号、其他单元格状态或未使用设备；模型复核仍须核对每个表格单元格，人工业务复核保留。

服务端对 actual_activity 的已知纯资料范围说明使用有限名词/句式的整句匹配（复用列表与加粗规范化），仅改为 conclusion，记录 information_scope_not_activity 与原类型/判定/理由，不添加来源、不改变判定。活动来源守卫按修正后的类型执行；混合活动、肯定结论及未识别语句保持原守卫。匹配不是通用语义分类器，不扩大为关键词放行；缺引用、模型需修订/不确定、来源变化和原限额保持。模型输入契约与提示沿用原版本，本修正仅约束服务端的范围判断。

来源投影区分 registration、administrative、traceability、limitation 与 vendor_result 业务叶值 result；项目名称/状态、稿件时间可支持相应管理事实，不能充当检测观测。已知活动否定由 reports.unsupported_activity_claims 共用于预检、写事务及语义复核兜底，只在关联发布业务结果中匹配短语，排除 warnings/disclaimer/provenance，保守命中返回 unsupported_activity_claim/grounding_feedback（最多 12 个已知短语）。资料缺口与“不代表实际开展”不是活动否定。逐行复核另对带字母数字编号、只引叙述性叶值的明细表降为需修订，保留模型原判定；汇总表不按该规则拦截。有限模式不能验证所有语义，命中也不自动删除正文；原修订次数、授权、CAS、计量及人工业务复核保持。

报告已知实现术语/工具过程由 `reports.report_body_issues` 共用检查，`implementation_details_in_body` 进入既有有限 `revise_body`；审批前、写事务、历史全文与交接不得分叉规则。枚举/SDK 使用 ASCII 标识边界，避免误拦 SDK-300 等设备型号；中文仅检查已确认工具过程模式，不笼统屏蔽“工具/软件/标准”。不自动替换或删正文，修订仍保留原事实与限制，并经过授权和版本校验。通过仅代表有限模式检查，不能当成语义、工程或正式批准。

本地 NdtTools 的报告保存在新调用的写审批前复用仓库引用/正文校验，先校验专家 schema 与范围；预检只读且不认领业务幂等键。明确拒绝通过原 execute 记录 `report_preflight`、失败动作与 `not_started`，不 dispatch，保留调用计量、回执、委派追踪。已完成/started/unknown 调用先按原恢复路径处理；已有业务幂等记录留给原回放/冲突流程。有效报告仍须授权，审批恢复重新预检，真正写事务继续验证与 CAS，不能以预检替代最终校验。预检非确定异常原样失败，不伪造安全拒绝；外部/MCP 工具不适用该豁免。

报告恢复策略由 `reports.report_recovery` 根据真实审计与全文复核生成；`NdtScopeMiddleware` 在主/子模型前读取本轮动作，按账号/项目/线程重读 SQL 审计，不能采信模型自述状态。缺发布、来源失效、复核不可用或结果不明时结束本轮；`ndt_report_recovery_stopped` 是服务器生成标记，阶段交接不能再强制无结果续批。可修订的正文/引用错误累计两次唯一失败写入即停止，版本变化只允许先重读，原审批/CAS/未知结果规则不变。此终止不是业务交付完成，计划节点仍由 report_delivery 阻塞；新真实用户轮解除旧轮拦截，内部阶段消息不解除。

仓库根是 NDT AGENT。`app/ndt` 拥有编排主智能体、六类固定专家、按需求创建的临时子智能体、项目、数据集、标准证据和成果工作流；`app/gateway` 提供认证、HTTP 与流式运行；`packages/harness/deerflow` 是仍在使用的共享运行框架。应用可依赖框架，框架不能反向导入 `app`。

Gateway 与助手发现默认选择 `ndt`，未指定助手的运行同样需要有效账号、明确的项目或独立范围和会话。其他 agent、旧 `/api/projects` 和 `/api/proposal-drafts` 仅在 `NDT_LEGACY_ENABLED=true` 时可用；旧路由自身也有开关依赖。不得以通用 lead agent 回退绕过 NDT 校验。

`agents/runtime.py` 提供公共配置合并、模型选择和摘要构造；`agents/memory/context.py` 提供共享记忆上下文。NDT 不从旧 `lead_agent` 导入这些函数。内置工具按需导入，知识查询扩展仅在旧业务显式开启时应用。旧申报专家契约（`expert_contract.py` 与 8 类申报专家表）已删除，共用执行器与 `task` 工具不再注入业务专家协议；`NDT_LEGACY_ENABLED=true` 只恢复旧路由、旧技能与知识规则，不恢复专家契约。保留 `deerflow` 导入名是依赖兼容，不代表当前产品叫 DeerFlow。

项目与独立主对话都复用 AgentBaseSummarizationMiddleware，以完整请求输入预算80%触发，独立对话不注入项目记忆；子执行器不增加摘要。默认工作窗口272,000，回复预留8,192、安全余量13,600，可用输入250,208，触发点200,167。绑定预算后不采用旧32,000/50条触发条件；压力下可覆盖keep=20，完整保留当前真实用户轮、回执、动态规则与近期技能。失败保留原历史，超限则暂停。实际配置由AGENT_BASE_CONFIG_PATH选择，不能仅凭根配置推断运行时配置。

## 必须保持的业务与安全边界

- NDT 主/子模型统一最多两次框架尝试，SDK 重试为零；每次尝试必须重新进入 ResearchRun 与阶段计量，摘要 SDK 重试也为零。严格准入的未知用量不得通过重试/恢复清零。主模型最终异常必须传播并保留失败节点；其他框架调用默认保留原错误处理策略。
- 最终回复恢复只接受本人对原运行的 resume-delivery 请求，不接收客户端 Command/新输入/配置。仅新代码保存的失败 model 检查点、完整已完成子执行和已收尾工具记录可生成恢复标记；原运行必须为当前线程最新运行，原检查点和策略仍匹配。使用原运行/子执行/调用标识及累计预算，恢复期间禁止模型请求和执行任何新工具；待审批、未知结果、未清理执行及旧无标记失败均拒绝。保存候选成果不等于审核通过。该能力当前是后端接口，不代表工作台已有入口。
- 临时委派及计划节点的 tools schema 使用当前授权目录，运行时继续校验；invalid_tool_selection 只证明选择失败且业务未启动，不能误报为项目文件权限问题。目录元数据不能推导未读取条款的强制要求。
- 草稿新建/更新在同一写事务内、创建成果或版本前核验 analysis_result_ids 与 published_result_ids 的独立命名空间、账号/项目归属及接纳状态。引用不合法仅在回滚成功后返回 invalid_result_reference/effect_status=not_started，动作审计保留该标记且原调用不重新 dispatch；纠正参数仍遵守原审批和幂等规则。回滚失败、提交后响应失败等不得泛化为未启动。报告专家仍只导入用户确认发布到当前项目的结果，不能用源 result_id 或改填 analysis_result_ids 绕过发布。

- 单 Gateway 启动时将遗留 running 动作审计变为 interrupted，保留引用并标 effect_status=unknown。相同调用绑定完整参数摘要与账号/项目/线程；终态或在途动作不得自动重新 dispatch，只有可核验的 waiting_approval 可条件续行，迟到完成不得覆盖恢复终态。回放只返回审计投影，不能重建未保存的正文或认定未知副作用已成功；换新执行标识的业务恢复仍须核验。
- 主/子 NdtTools 在同一次运行共享线程安全的变更代次和在途计数；变更开始及结束都推进代次，失败提交亦失效旧缓存。缓存准入须在同锁内复核代次且无在途变更，锁内不 await；不把请求内缓存保护称为跨进程事务隔离。
- RunManager 的进度写入复用既有五次有限重试，仅真实 SQLite DatabaseError 的 BUSY/LOCKED 低八位错误码可重试；非锁错误及取消不重试。每次重新进入仓库事务，SQL running 条件保护终态。保留 WAL 与每次默认五秒等待，耗尽仍记录失败警告，取消可能等待驱动清理；不叠加第二层重试或扩展多 Gateway。

- NDT 异步摘要与主/子模型共享 ResearchRun 请求账本，语义复核不重复记账。可选 max_reserved_tokens/model_call_token_reserve 成对正整数配置，在锁内预留并在发送前持久化；无 controller 的严格模式拒绝发送。未知用量、取消和发送后异常保留预留；恢复不清零，旧未启用预留而已有调用的运行改启严格模式须拒绝续行。模型报告超预留熔断后续调用；这是准入限制，不能称真实 token/账单封顶。预算同步摘要在记忆钩子和模型调用前拒绝，历史保持；后台记忆仍独立治理。
- 线程用量默认汇总 success/error/timeout/interrupted 四类终态，include_active 才加 running/waiting_approval，pending 不计；已报告用量来自运行记录，不依赖可见消息页或事件保留。total_runs 是逻辑运行数，不是供应商调用数或账单。缺失、迟到和未知用量仍需对账。
- 后台工程记忆沿用每 scope 每日持久尝试预留。Worker 在自身配置副本上约束回复预留与零 SDK 重试，并处理顶层/when_thinking_disabled 及已有 model_kwargs/extra_body 的覆盖；仅复制会修改的字典，保留原配置、None 哨兵及连接客户端。该路径仍独立于 ResearchRun；现有范围预算、供应商协议不等于账号级额度或实际账单上限。
- 运行诊断只允许真实管理员 Cookie 身份，auth-off/内部渠道也拒绝；固定数字摘要，无动态身份/运行/模型/路径/正文标签。实时计数仍重启清零；历史另存每60秒的进程累计快照，最多7天/10080条，固定schema且单条16KiB，查询最新优先/有界游标，不能相加作总量。独立私有SQLite不进入业务ORM；POSIX所有者/700/600核验，Windows继承部署ACL。唯一daemon写者在业务资源外层收尾，关闭等待使用独立async截止而非共享线程池；超时不宣称已停止，强制退出/IO故障可能丢样本。路由成功/权限拒绝响应不缓存；条数限额不是物理DB大小封顶。SQLite 业务指标仅测应用 ORM DML（含锁等待、非精确等待、不含commit/checkpointer）；SSE是保留事件日志。缓冲配置和直接构造均要求正整数，统计保持非负；采集/留存失败不得改变结果或取消。
- 配置工具默认生成独立私有发布、精确回退和无配置值的审计清单，校验不读取dotenv/settings、不展开秘密；启动不自动迁移。schema与发布ID分开，同schema显式missing-only合并保留已有值。激活/重启由运维显式选择。仅 --in-place 可走先留校验版本后的原inode/UID/hash复核；它不保证崩溃原子性或跨进程CAS。Windows仍需部署ACL，发布数据不进入Git。

- 认证默认开启，只有显式 `GATEWAY_ENABLE_LOCAL_AUTH=false` 才关闭并告警；非法布尔值拒绝启动。首次管理员初始化必须恒定时间核验部署期 `ADMIN_BOOTSTRAP_TOKEN`，缺配置拒绝创建，数据库唯一认领规则保持。初始化请求与校验错误不得回显密钥。
- 委派取消的清理 grace 固定上限 10 秒，重复取消不续期；主任务和调度线程有界退出，底层操作未退出则保留真实进程容量，不伪造 execution_finished。容量排队同样有界。cleanup_incomplete 阶段持久化 failed/effect_status=unknown 并禁止自动重试，迟到结果不得覆盖终态。回执 usage.complete=false 保留计量不完整语义，父循环或 SQL 运行结束后的迟到计量仍需供应商记录对账。
- 生产 server Compose 不提供宿主 Docker socket，根 .env 只读；模型和 MinerU 设置保存到私有 settings.env，只允许预定义凭据/设置键，禁止环境插值和控制项覆盖。缺失/不可读文件拒绝加载。生产存储目录仅由宿主部署配置管理，页面修改返回409；本地模式保持原保存方式。生产远程 AIO provisioner 必须使用技能及用户数据 PVC，禁止 hostPath，目标集群的 RBAC 与真实生命周期另行验收。
- 上传、列举和删除的服务端异常只返回固定错误代码/消息；日志保留操作、异常类型和函数行号，不输出原异常文本。上传与转换输出共用安全文件入口，POSIX 在权限调整及截断前核验实际 FD 的服务账号所有权，拒绝链接和非普通文件；不自动迁移旧所有者。上传祖先目录700，文件600；本地 Docker AIO 必须显式配置正整数 upload_gid 并由 Gateway 有权赋组，挂载目录770、文件660/640，只授予指定组。容器创建及复用检查 GroupAdd，实际镜像文件进程仍须部署验收。Windows Local/远程同步沿用主机 ACL，Windows 本地 AIO 共享组挂载拒绝，不能以 chmod 声称完成 NTFS 隔离。

- NDT 新运行默认使用 `subagents.approvals` 的阶段授权。所有主/子工具经过应用层 `ApprovalMiddleware`；框架仅接收通用 execution_controller，不导入 app。主智能体仍只负责委派、规划与交付。审批状态 `waiting_approval` 同步 Run、线程、委派回执和计划节点，不是完成/失败/取消。
- 工具错误文本、空结果与结构化失败统一使用 Harness results 分类，写入错误无可信未启动标记时保持 unknown。阶段决策应用标记与租约一并持久化，重复恢复不重新续额。write_file/str_replace/会话写入绑定 SHA256，并在文件操作锁内、实际写入前复核；版本变化返回 not_started 并重新申请。外部进程写入仍不具备跨进程原子 CAS，不能宣称绝对隔离。
- NDT 循环硬保护改为阶段 interrupt，保存重启后可识别的审批标识；专家时间窗口尽早暂停，硬超时先清理在途调用再保存等待状态，未知写入不能重试，用户取消优先于超时续行。非网页专家必须提交 stage_progress；缺失报告只安排一次受原预算约束的交接，partial/blocked 或计划 required_tools/required_operations 未成功则暂停。成功回执补记按调用 ID 幂等；complete 声明不是语义正确性证明，主智能体仍复核业务交付。
- web_fetch 缓存按 URL 和实际读取参数匹配，refresh=true 显式重抓并计入请求额度。旧正文、引用和 fetched_at 随研究快照保留，工具不扩大 URL 权限。stage_progress 是服务端保留控制工具，不从临时角色/MCP 目录授权引入。
- 网页响应共用 community/response_limits：64 KiB raw 流，传输与解压后正文各限 2 MiB，Content-Length 提前拒绝；有界 gzip/deflate 解压不能先分配无限正文。Jina、直读及旧 hybrid_search/agent_reach 读取均受限，超限不自动 fallback，原 MIME/URL/redirect 权限保持各路径的现行契约。
- 网页 Reader 固定 HTTPS r.jina.ai，跳转前复查端点和嵌套来源；来源 DNS 所有地址必须公开，直读连接固定已核验地址并保留 Host/TLS SNI。默认不读取环境代理，Reader 显式 proxy/trust_env 仅为受信任的运维选择；网关预检不能固定云端 Reader 的 DNS。异步 DNS/同步读取及 AIO 复用检查被取消时，须等待实际阻塞线程结束后再退出，重复取消不能提前释放容量或锁。
- web_fetch 只在同一子智能体已授权 wrapper 内合并相同 URL/实际参数的在途读取，不跨研究批次、身份或角色；refresh=true 与 MCP 来源旁路。私有 Future 不进入研究快照，跨事件循环安全；研究预算、证据与真实请求审计一次，每个逻辑调用仍独立授权/记账及审计。取消单个等待者不取消其他等待者需要的请求，全部取消后等供应商及解析/证据/审计收尾才发布结果并释放 inflight；清理期间的新调用先等清理后重查缓存。失败缓存命中记审计但不续长冷却，所有真实 fetch 审计保存 reader_args，刷新成功不能被旧失败遮住。
- 获得且经子智能体/技能工具策略过滤后仍持有 MCP 的执行才装配服务端 read_tool_output；外部同名工具不得注入。原文保存于账号/会话/项目/稳定子执行范围绑定的私有目录，随机 ID 查找，不接受路径，不挂载到沙箱或产物接口；每页最多 4,000 Unicode 字符，并核验原文 SHA-256。分页预览和历史模型预算必须保留源结果 succeeded/empty/failed，不把长错误或空结果转换为成功。read_tool_output 仍经过身份、阶段额度与执行回执，但不能增加业务 successful_calls/required_tools，主图不装该读取器。
- 子执行器显式 config.skills 列表中的技能正文读取失败、空白或仅含 frontmatter 必须在创建模型前失败；skills=None 自动发现时只保留现行可选正文加载语义，不扩大工具策略。请求级模型预算已由所有 worker 共用的 ResearchMiddleware 强制检查，不能仅因 batch=None 再加一套预算。
- 委派单调时标分别记录调度提交及隔离循环实际开工；queue 包含会话槽、进程 gate 与隔离循环等待，execution 扣除这部分等待且保留准备耗时，cleanup 吸收毫秒舍入差以保持各项和等于 elapsed。child.info.timing_ms 全部累计，旧 execution_ms 仅补入已知 execution/elapsed，审批等待不计入。
- 模型工厂将已解析配置名写入服务端 deerflow_model_name metadata，保留其他字段；专家 collector、主 Journal、SSE 缓存及回执保留模型分桶，实际 provider 名仅作辅助信息。来源调用 ID 去重及阶段恢复不能重复累加；缺少历史分桶的恢复用量归 unknown。RunStore 的 token_usage_by_model 只通过服务端进度/完成参数写入现有 metadata，put 必须移除客户端同名键，桶校验与三项总量一致且不丢其他 metadata；Memory/SQL 的 None 更新均保留旧值。统计读取仅投影计数和模型桶，SQL 按 100 条分批流式累加，不读取 kwargs 中的模型输入。旧完成运行无可信桶时沿用父模型兼容口径，不能声称已精确重建历史模型用量；同一运行可在多个模型桶计数，总运行数保持唯一。
- 授权只使用服务端选项、申请 revision 和请求幂等键；GET/POST 位于 `/api/threads/{thread_id}/runs/{run_id}/approvals`，决策子路由为 `/{approval_id}/decision`，SSE 事件名为 `approval`。普通聊天和客户端 Command 均不能授权。阶段授权绑定账号、项目、对话、阶段号、操作、资源版本及配置摘要；发布/删除与不透明外部操作不得获得宽泛授权。未知结果先核验可信审计；不能自动重试副作用。
- 审批、决策、执行回执和完整研究快照采用 NDT 扩展迁移，不删历史数据。主/子 LangGraph 检查点独立，恢复使用原运行/子任务标识及 interrupt ID；重入节点必须通过稳定调用标识去重。暂停退出子执行槽位，等待期间不得新增模型/工具调用；已开始的调用记录真实结果。阶段续行不清零累计请求额度，计时不包含等待。Gateway 启动恢复仅接续已保存决策，不自动批准；本地认证恢复重新加载账号并校验范围。
- 阶段审批持久化 stage_approval_id，重启不能依赖原时限再次触发门禁；申请与标记之间的中断从同阶段持久化申请恢复。调整后取消原模型回复的未启动工具队列，保留已完成和结果未知的回执；连续调整沿持久化后继申请保留最终要求。阶段授权在共享 resolve 入口重核策略摘要与工具目录，配置变化重新申请，循环与超时恢复同样受约束。MCP 来源工具不因 readOnlyHint 或保留网页工具名称取得只读豁免，远端 not_started 声明不能证明无副作用。
- ResearchRun 在供应商调用前通过所属 ApprovalRuntime 保存累计预留；保存失败不进入供应商。waiting_approval 纳入 include_active 用量汇总，同一逻辑运行恢复后不重复累加。当前网页事实按规范 URL 的最新正文哈希过滤旧复核，历史正文与决策不删。Aio 的审批绑定、版本检查、写入锁及读写使用容器解析的同一规范路径；NDT 审批拒绝最终符号链接，旧无审批调用保持既有行为，不能将进程内锁宣称为跨进程 CAS。

- Gateway 的 RunManager/实时流为进程内实现，部署固定一个 worker；同一运行数据库不支持多个 Gateway 实例。首次管理员创建在同一数据库事务中领取 `admin_bootstrap` 唯一记录并插入用户。密码更改/重置使用 `replace_credentials` 原子更新凭据和数据库会话版本；登录轮换与旧哈希升级都必须比较已验证的密码哈希，不能用普通 `update_user` 覆盖并发凭据修改。
- Kubernetes provisioner 仅用于内部服务调用，Nginx 不公开沙箱管理 API。Gateway 与 provisioner 显式共享独立的 `PROVISIONER_AUTH_TOKEN`；缺密钥拒绝服务，只有健康检查免认证。用户 ID 从 Gateway 的有效用户上下文获取，不能由浏览器直接调用沙箱管理接口。
- 每个 NDT 运行在创建 RunRecord 前验证账号、范围与模式；项目对话还需持久化项目绑定。`NdtAgentThreadRow` 比可变 metadata 更权威；不得把普通线程直接转换成 NDT 线程。
- 数据版本、成果版本、幂等键、标准许可及 generation/clause/hash 引用必须通过领域服务验证。专家开始调用模型与主智能体接受结果时都要重查证据。
- 证据失效时，`NdtScopeMiddleware` 必须同时重置消息/摘要并保存服务端 `ndt_invalidated_actions`；客户端不得写该标记。错误不能被吞掉后继续使用历史结论。
- `search/evidence` 操作在审计 references 中保存逐条证据的 `evidence_statuses` 快照（状态、核验来源和日期）。重查必须比对每次观察；同一条款去重读取不能跳过其他操作的状态比对。状态快照变化或旧记录缺少快照均触发上下文重置，不删除审计、不改写不可变证据引用；重查后的历史版本可继续使用，但不能据此视为现行标准。
- 主智能体只持有 plan、delegate、delegate_temporary 和澄清工具，不直接执行检索、写作、分析或编程；无需工具、项目资料、外部事实核验或专业判断的简短常识问答可直接回答，其余具体问答须委派。关闭委派时仅保留该简单问答例外，不回退执行其他工作。
- 执行深度由主智能体在正常模型回合按基本交付、依赖和关键风险判断，委派明确最小充分答案及停止条件；不新增复杂度分类模型，不按问句长度、联网需求或工具失败次数升级。基本答案可靠且无关键矛盾时交付；只有影响答案的具体缺口及可行新策略才续行。复杂任务不能漏掉会改变结论的必要因素，子智能体不能自行扩成全面研究。该规则为模型生成契约，离线回放不证明真实模型判断质量。
- 明确要求编写正式通知、报告、方案等文稿时，`FormalDraftDelegationMiddleware` 在首轮只开放并强制选择 `ndt_action`；只有匹配本轮委派调用 ID 的成功执行回执（或已完成计划）才可放行模型交付。模型直接写稿、委派失败或关闭委派时返回安全提示；门禁前的模型文本不流式输出，工具调用消息中夹带的正文被清空。该确定性规则范围刻意窄于全部任务意图，不代表其他委派请求已获得服务端强制路由。
- 明确要求“查询／查找／搜索／检索”时，上述门禁也要求先取得匹配的有效委派回执；必要信息缺失时仍可调用 ask_clarification。待复核计划允许执行 ResearchMiddleware 强制选择的 research_review，再恢复计划；未取得有效交付时仍拦截最终答案。普通解释问答仍走直接回答路径。简单事实查询逐步一次搜索、一份最相关正文；正文足以回答原问题就交接语义复核，不为了其他站点失败或可选指标继续扩展。
- 子智能体每次新建消息上下文，不继承主对话、兄弟上下文或项目记忆。固定专家绑定专业技能；临时角色由任务的 role/task 定义，不持久化到角色或技能配置。工具请求须通过服务端白名单，不允许生成的角色扩大权限或继续委派。
- 通用主智能体同一模型响应内超出 `max_concurrent_subagents` 的 `task` 调用保留原调用 ID，并逐项返回可见的工具错误，不静默删除。NDT 请求级 `subagents.research.max_reported_tokens` 默认不限制；配置后根据已上报 token 用量停止后续模型调用，缺失用量时保守停止；并发在途调用可能越过阈值，这不是精确费用硬封顶。研究续派只为有望填补原任务必答证据缺口的新查询。
- 新委派必须返回 `ndt-delegation-receipt-v1` 服务端回执：执行器状态、耗时、模型/工具调用统计、按调用 ID 匹配且区分成功/失败的工具结果、NDT action 审计结果及有限产物引用。`execution_status=completed` 不等于业务完成，`verification.business_complete` 保持未判定；主智能体须复核 `unverified_text`/`lead_review_required` 后才能依赖其写入。相同运行、相同权限/附件/项目修订下的完全相同新任务共享执行结果；`research_id` 续派不得被去重为旧批次。成功的状态变更递增共享修订号，避免复用变更前结果。外部用量按去重后的 `source_run_id` 同时累计 token 与 `_llm_call_count`。
- 委派回执的 `usage.model_attempts`、`model_responses`、`model_errors` 与 `unknown_usage_calls` 由该专家的回调运行 ID 去重统计；失败或尚未返回用量的尝试计入未知。`count_source=message_fallback` 表示回调统计不可用，仅以消息数代替，不能当作精确尝试数。供应商 SDK 内部重试不在回调尝试数内。复用回执共享原委派 ID，用量汇总不得重复计费。
- `plan(nodes=...)` 是主智能体唯一的服务端 DAG 调度入口，最多 12 个节点；schema 必须拒绝重复/未知依赖和环。调度器按最长下游深度优先启动就绪节点，并行度仍由既有子智能体 semaphore 控制。节点最多尝试 3 次，只把 `completed` 且满足 acceptance 的有限上游交付作为资料传给依赖节点。`delivery` 只用于不调用工具的纯文本，`tool_executed` 必须逐项命中分配给临时专家的 `required_tools` 且有成功的匹配工具结果，`ndt_action_verified` 必须逐项命中成功审计的 `required_operations`；`analysis_succeeded` 仅供数据专家读取已接受的结果，须同时有结果 ID 与输出哈希；`result(wait_seconds=60)` 可限时等待，超时后保留可接续状态；各类验收不得在临时节点混用，需要混合能力时拆成依赖节点，也不得以任意一次工具调用替代指定动作验收。纯文本和外部工具结果必须停在 `review_required`，主智能体核对原文及证据后用 `reviewed_nodes` 提交节点 ID、完整原文 SHA-256 与具体复核说明，才能在最新修订上放行；无法确认时用 `retry_nodes` 重做。固定专家在 `delivery` 节点实际执行工具时同样不能通过文本验收。任何未由 `required_operations` 声明的成功写操作都必须阻断计划；失败尝试若已有成功的写操作，必须停止整节点重试并进入恢复门禁，避免重复副作用。`waiting_parameters` 与专家动作阻塞不得自动重试，前者进入人工输入门禁。失败、阻塞或 `review_required` 阻止下游但不停止独立分支。研究 needs_more/partial 可在尝试额度内用同一 research_id 续批，ready_for_review 必须停在主智能体语义复核门禁。节点委派继续通过 NdtTools.execute 产生独立 action 审计；计划 action 只保存汇总引用。主智能体没有 `read_file`，因此 `ndt_action` 结构化结果不得被通用长输出机制外置到不可读取路径；节点数、交接长度及产物引用负责限制上下文。旧 `plan(steps=...)` 保留为不执行的兼容契约。一个 plan 工具调用内多个专家的 SSE 用量缓存必须累加，不能由最后完成者覆盖。
- `ndt_execution_plans` 按 owner/project 共享项目计划并记录发起 thread，独立对话仍按 owner/thread 隔离；保存不可变节点定义、有限节点交付、状态和递增 revision；长回答对工具只返回最多 4,000 字符预览，完整专家最终正文按节点、全文哈希及尝试保存在同计划 results_json 的内部 deliveries，读取进度按当前会话隔离，不保存工具正文或隐藏推理。plan 的 inspect_node_id 支持有界分页，续页绑定全文哈希与最新 revision；读取进度通过 revision CAS 更新，不覆盖并发保存或恢复。仅在同一会话读齐当前尝试的完整原文、全文哈希仍一致时允许 reviewed_nodes 放行；旧截断记录无全文时拒绝复核，显式重试仍服从原权限及副作用门禁。依赖交接优先保留验收指定动作的成功引用，压缩正文及普通引用并标明遗漏；必要引用超限只阻断相关依赖节点，不清空引用后继续执行。恢复必须提交同范围 `plan_id` 与最新 `expected_revision`，可用 `retry_nodes` 选择失败根节点；服务端自动包含其未完成后代，拒绝重跑 completed 节点、旧 revision 和跨范围计划。恢复沿用原节点权限与 acceptance，不允许客户端替换定义。网页研究的 ResearchRun 仍限当前运行，跨运行恢复 review/未完成研究节点时重新研究，不伪造旧 research_id 续接。独立对话使用同一持久化调度器，但 schema 执行层仅允许 temporary 且禁止 `ndt_action`，不得出现固定专家或项目能力。
- 复杂计划评测使用 `tests/evals/evaluate_ndt_planning.py` 驱动真实独立 NDT graph；默认只允许离线 `validate`，模型执行必须同时显式传 `--live-model` 和 `--model` 并进入临时隔离状态。计划采用率、结构匹配率和执行完成率不是业务正确率；只有与当前 trace hash 绑定且覆盖全部运行的人工标签才能生成 `task_accuracy`。
- 专家使用有范围限制的 NdtTools，schema 与执行权限同时收窄；`custom_agents` 不能扩大 NDT 权限。质检及临时子智能体的 NDT 工具只读；成果复核、批准和定稿流程已删除，不能由 Agent 恢复。临时子智能体可按任务选用已配置的 web 工具；全局 MCP 工具当前仅管理员可用。沙箱工具仅在已配置 Aio 隔离提供器时开放，不能用 LocalSandboxProvider 获得宿主执行权限。
- 标准专家先查本地授权证据；若用户授权联网，主智能体以 `allow_web=true` 再次委派。可复用首次委派的 `action_id` 作为 `local_check_action_id`；未提供或记录不可用时，服务自动先执行本地标准核验，再为标准专家装配已配置的 web_search/web_fetch。NDT 子任务的 web_fetch 接受本任务 web_search 返回、已成功读取的正文中出现，以及任务中用户明确给出的公开 URL；底层仍拒绝内网、凭据和敏感查询参数。官网目录可确认编号、名称、版本、状态、日期、发布机关和适用范围，但不能升格为授权条款、限值或合格判定。主智能体仍不直接持有网页工具；全局 MCP 服务器缺少逐用户授权时，只对管理员开放。
- 长草稿/普通资料经 `draft_read`/`materials_read` 分页读取，续页校验 expected_version/expected_hash；不得返回专家无权执行的 read_file 指令代替正文。完整复核须读完 next_offset。
- `datasets/analyses` 工具使用 `limit`（1–100，默认 100）与 `offset`（默认 0）；工具 v2 的 data 为 `{items, offset, limit, next_offset}`，不再是裸列表。复用服务的账号/项目过滤及稳定排序，满页时最多多查一条确认是否还有下一页。完整发现或判定不存在前须读到 `next_offset=null`；并发增删后从首页重查，不把实时 offset 分页视为冻结快照。HTTP 列表契约保持原样。
- 主任务停止须等待专家异步工具及标准同步网页工具的真实线程清理完成；重复取消不得提前释放在途请求与执行槽位，已完成的网页结果或错误仍记入审计和证据。排队任务保留调度 Future，取消未开始的任务立即结算清理；Future 发布前的取消同样生效，已开始的任务仍等待实际清理。运行仍在清理时不得接受同线程并发执行。专家模型错误/安全终止必须传播失败，成功、失败与取消均结算已知用量。主智能体保留 DanglingToolCallMiddleware 以支持中断后续聊。
- 主运行与子智能体使用不同异步循环，OpenAI 兼容模型的 HTTP 客户端不能跨模型实例共享连接池；模型工厂使用 Timeout 对象避免库的进程缓存，同时保留配置的超时值。
- 项目记忆按账号/项目隔离，缺项目不能回退到通用用户记忆；既有项目会话的下一轮须刷新已保存记忆。摘要前记忆刷新及摘要模型同样受证据检查约束。
- DOCX 本地图片必须在已校验 base_dir 内；缺失 base_dir 时拒绝本地图片。证据 URI 保持账号、许可及核验状态检查。
- 线程读取验证所有权；删除时先清事件再清归属。CSRF、Cookie、下载、路径穿越和账号隔离不得因兼容旧业务而放宽。
- `User.email` 是兼容旧 API 的唯一登录账号字段，支持已校验的邮箱或 3–64 位 ASCII 用户名；用户名以字母开头，仅允许字母、数字、点、下划线和连字符，精确匹配。不得通过特殊账号硬编码绕过密码或角色检查；公开注册仍仅创建普通邮箱用户。
- `analysis_available` 与 Recipe 由实际安装检查决定；Windows 电杆仅开放固定程序版本的原始 JSON 结果。不得推断未确认的单位、工程准确率或正式报告批准。

临时网页研究携带 research_id 续派且 tools 为空时，从服务端原始绑定继承工具；必须先匹配账号、会话、项目、专家类型和角色，再校验当前目录与完整绑定。不得从客户端摘要推导权限；显式改工具仍拒绝。操作 references.tools 记录实际授权工具。续派目标变化使用 ResearchGoalsChanged，在项目和独立入口均返回 research_goals_changed 与省略 research_goals 的纠正提示，不改写原始目标或暴露任意异常文本。

## 配置、数据与归档

C20步骤归因随现有ToolMessage检查点保存，不另建账本。同步/异步工具hook使用独立ContextVar及锁内深拷贝，不读未隔离的全局cache；tool文本、Command与既有artifact保持。计数和每call累计快照同次AIMessage更新，丢提交可重试、已应用重放不重复。审批恢复仅向归因交接child.info合并后的累计records，RunJournal仍只report本阶段新records；两者不能重复加总。旧直接调用兼容cache最多512项、TTL300秒、按访问清理，不能当持久来源。只有已保存回执/子快照可恢复，旧无回执或提交前崩溃不声称完整计量；不新增前端步骤UI或供应商账单保证。

C22内部职责拆分须保持执行顺序：completed回执先回放，写授权后再检查停止，额度在锁内预留并先持久化，started审计成功后才进入handler；ContextVar在finally恢复后处理回执与递归重批。专家清理沿用首次取消的deadline，累计child回执与本阶段RunJournal报告分离，计时保留排队/执行/清理分量。不得通过新helper跳过入口校验、提前释放真实执行容量或重复计量。

C23共用实现限定同语义：NDT JSON编码使用`json_utils.canonical_json/canonical_json_hash`，保持原UTF-8、键排序、紧凑分隔符、标准库类型/异常及NaN行为，不加`default=str`或改变已保存哈希；原入口名、`value`/`payload`关键字与KB字节输出保持。知识模型JSON解析共用`knowledge.model_response.response_text`，按原顺序以换行连接字符串及dict中的字符串text，保留未知type与non-list回退。各parser仍负责各自验证/异常；原文/文件hash、记忆归档、工具分类及HTTP错误契约继续各自治理。离线构图夹具须替换主模型和共享摘要工厂，保留真实摘要中间件、ResearchRun及输入预算装配。

多软件目录位于 `configs/ndt-software/*/manifest.json`，`NDT_SOFTWARE_PACKAGES_DIR` 可由管理员替换目录。SDK 安装文件随源码存于 `instrument-sdks/<software_id>/<platform>`，以源码位置解析；`NDT_SOFTWARE_RUNTIME_ROOT` 可显式覆盖根，相对值也以源码根解析。电杆使用 telegraphpole/windows，不回退用户工作区旧安装。账号数据目录只保存任务副本、日志和结果。机器授权 `.lic` 被 Git/Docker 忽略，厂商原件不可被换行归一化修改。

目录读取、SOP 与批量预检由 `app.ndt.software` 提供，预检不会创建分析任务。method_family=elastic_wave 的软件共用 ndt-data-validation；其他方法另编写绑定技能。通用流程留在技能，厂商特有格式/参数/平台/结果字段只在相应版本 SOP 中维护。`software_catalog/software_sop/software_preflight` 为受控只读操作，动作审计固定包/SOP 版本。成对 BIN/OAC3 保存原件和双文件 hash；仅结构校验，不推断采样单位或工程结果。清单或个人技能上传不能自行启用 native 执行。

`app.ndt.analysis` 复用现有任务表提供 submit/result/cancel/retry；`software_runtime` 固定 EXE/DLL hash 和控制台协议。一个 Windows 应用目录/数据库使用一个 worker，独立工作副本受 Job Object、超时与输出阈值约束。取消需确认停止，中断任务不自动重跑，重试保留旧任务。结果先保存校验过的不可变 Artifact，再事务接纳；原始 SDK 字段不得填充尚未验证的标准化 metrics。Dataset 通用 analysis_ready 与按操作预检是不同层级。

根 `config.example.yaml` 是唯一 NDT 安装模板，配置版本 19；`configs` 只保留 NDT 主智能体、SOUL、六类专家、离线基线和普通资料索引示例。`skills/public` 发布七项 NDT 专业/工作流技能及 web-research 公共搜索技能；旧 Agent-Reach 技能及其参考资料已删除，实际自定义技能仍可按既有规则加载。

网页工具采用 DDGS + Jina/Readability。NDT 的 web_tools 在内存中将旧 simple_web、agent_reach、hybrid_search 两项工具映射至 ddg_search / jina_ai，其他显式供应商保持原样。DDGS 保留供应商排序，不追加官方域名评分或关键词过滤；失败与无结果区分。Jina 抽取正文、解析相对链接并转 Markdown，默认最多12,000字符（服务器可配置上限，最大60,000），保留公开URL防护。基础依赖包含搜索及正文提取组件。包装层兼容供应商 JSON 列表和 results 对象，登记URL与证据；不再依赖旧正文长度门槛，短目录记录也可核验。

六类固定专家配置都包含 web_search/web_fetch 与 web-research 技能，政策专家默认联网，其余通过 allow_web 按次启用，web_research_depth 对启用网页的固定专家有效。标准专家额外保留本地核验前置；其他专家不触发标准库前置。未启用网页的固定任务不建立研究批次，质量专家的领域操作仍只读；临时专家仍按显式 tools 授权。历史搜索技能绑定迁移为 web-research；旧名只作为配置迁移输入，不再提供旧技能入口。

主智能体和所有专家共享原任务范围规则：委派 task、research_goals 与计划验收仅包含用户原问题及必要核验。简单查询证据足够且日期/对象适用后立即交接复核并交付；扩展背景、相邻主题和未请求指标不先执行、不列必答 gaps，至多在答案末尾用一个简短问题询问。写作、分析等任务同样适用；明确全面研究、多项要求及必要业务校验仍须完成。此处通过共享提示、工具 schema 与研究交接提示引导，不新增意图分类器、次数硬限制或跳过语义复核的捷径。

`app/ndt/research.py` 的 ResearchRun 由每次 Gateway 图构造创建，服务端控制搜索/抓取预留及累计用量、主/子执行模型调用次数和研究窗口。跨执行线程用短同步锁保护计数，不持锁等待网络。网页预算从通用 per-task 中间件移交本批包装器，其他工具限制保留。固定和临时网页专家均可通过 research_progress 提交阶段结果；未覆盖所有目标、引用不是已读原文片段时不能接受 complete。ready_for_review 只证明引用可定位，主智能体仍核验语义。研究 ID 只在当前运行及相同权限绑定内续派，保留目标、来源和消耗，不传递父/兄弟对话。来源授权不能从阶段摘要中的 URL 推导。取消等待工具清理后才释放批次预留，不允许旧批次回写。项目研究结果进入既有 action references；启用阶段授权时，完整研究状态随 ApprovalRuntime 保存到现有数据库，同一逻辑运行恢复时保留目标、证据和累计预算。本地认证下重启仅自动接续已保存决策，未决申请继续暂停；这不支持多个 Gateway 实例共享运行归属。Token 用量为辅助观测，缺失标未知；摘要/后台记忆等独立模型路径沿用原有用量记录，不计入这项执行模型次数上限。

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

网页评测位于本地 `backend/tests/evals/evaluate_ndt_research.py`，沿用隔离基线环境，公网检索和真实模型分别显式开启。答案参考不得传入被测智能体，开发集和保留集按标准家族分开。执行完成、官方域名命中及原文片段可定位不能替代语义正确性；未复核指标必须保持空值。当前默认网页读取通过 Jina/Readability；按通用读取容错要求，失败后对本任务已授权公开 URL 尝试直读，不绑定天气网站或目录路径。直读仍限制同域跳转，DNS 解析必须全为公网地址，连接固定验证后的 IP 并保留 TLS SNI/证书检查，不用环境代理绕过验证；默认其他直读调用的官方域名名单不变。拒绝二进制内容，正文仍需语义和日期复核。Jina 连接等待最多 5 秒，连接错误按代理/trust_env 路径冷却 60 秒；相同任务/URL/读取参数的连接失败也短暂复用诊断，refresh 显式重试。取消须等待直读线程清理后才释放执行槽位。不得为提高评测分数扩大任务 URL 授权或关闭校验。

P3 评测器支持 `fixed_batch`、`large_batch`、`adaptive` 三臂策略及缺失配对检查；三臂沿用同一总工具额度、模型、问题和证据校验。真实模型调用前必须用根 `.venv`，并通过所选供应商的 SDK/密钥预检；应先以不消耗模型额度的 `collect --live-tools` 验证供应商。若服务异常，`status=completed`、搜索次数或 token 数都不能作为策略效果结论。首轮六组因旧 `backend/.venv` 的 SDK 不兼容而无效；百度接入后追加授权下的六组配对完成，但未做独立盲审。`ut-old/adaptive` 在 `partial`、无 claims、无 `research_review` 时曾生成“已核实”措辞，不得把该轨迹计为已审核成功。现由 ResearchMiddleware 在末次额度前对未复核研究直接生成中性交付，且在最终消息出口替换其他未复核研究的模型答复；只展示其他当前批次的 supported 结论、原目标缺口及明确待核对的有限来源，不复制专家摘要或网页正文。Gateway worker 的运行期流门禁还会抑制未复核主模型消息及其未经替换的 values/updates 快照，保留最终安全状态和安全终止消息；已隐藏的消息 ID 在本轮后续快照中继续隐藏。门禁后的真实模型效果尚未重测；详情见本地 `docs/ndt/orchestration-policy-p3-2026-09-29.md`。

离线测试源码、公开/虚构样本、最小录制回放和门禁依赖随 Git 分发；实际密钥、授权、客户原件、真实模型轨迹与生成结果继续本地保留。统一门禁为根目录 `python scripts/ci_backend_light.py --junitxml test-results/backend.xml`，冻结 Python 3.12 依赖并隔离配置/运行数据，空集或跳过须失败；全历史套件不等于默认门禁。新增资料先确认非私有数据，删除一次性产物时保留最终证据。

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

电杆接入包当前为 1.4.0，登记 Windows 与 Linux 平台，提供 SetPoleInfo 四参数定义及统一批量输入。参数必须完整、有限且长度关系有效，实际调用程序的 SHA-256 仅在可信签名与真实验收后登记；当前 Windows 的 PARAMETER_RUNNER_SHA256=None，Linux 修改参数调用同样未完成验收，均保留原文件 demo 分析。worker 从冻结 request.parameters 取值；参数失败不得忽略或回退。raw-preview 复用项目所有权与双原件校验，按已确认的记录/采样点/通道 float32 LE 布局读指定记录，峰谷分桶上限 2048，不声明未知单位。详见 docs/ndt/telegraphpole-parameters-and-waveform.md。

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

研究快照恢复：ApprovalStore 将每条完整字符串正文保存到按 run/hash 标识、owner/thread/project/run 四字段约束的不可变私有表。数据库引用格式标 research.version=2；snapshot 必须逐来源验证引用、范围与哈希，批量还原后返回逻辑版本1。旧内嵌1兼容，未知/混合格式、缺正文或部分丢引用均拒绝恢复；保存必须先验证完整逻辑1。正文插入与快照更新同事务；预算预留提交失败不得进入供应商。新增表为 expand-only，不删除旧记录。旧程序不能接续新引用快照，代码回退前需保留新读者或展开引用。DEBUG 数字日志不记录正文或配置值；这不表示完成全局可观测性。
