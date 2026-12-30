# NDT Agent

六位常驻专家通过版本化 JSON 向主智能体及依赖节点交付结果。质量意见可追溯到具体原文、分析结果或草稿版本。工作台按本次运行的写入回执显示报告版次。[交接字段与复核判定](contracts/ndt/README.md#常驻专家的-json-交接)

网页搜索采用 DDGS，保留供应商结果顺序并统一标题、链接与摘要。公开网页通过安全直读取得原站内容，使用 Readability 提取正文并转成 Markdown；可恢复的读取或提取失败才尝试 Jina Reader。模板配置用 `default_max_chars` 控制默认正文长度（12,000 字符），用 `max_chars` 限制按需读取的上限（60,000 字符）。有截断且仍可扩大读取时，工具提示子智能体在剩余预算内读取同一地址。URL、权限和响应大小拒绝不会通过换读取服务绕过。无需搜索密钥；`JINA_API_KEY` 可选，用于提高阅读服务限额。搜索服务失败与没有结果分别报告，不追加自定义引擎调度、官方域名评分或关键词硬过滤。网络连通不代表资料相关性或结论正确性。

新安装使用配置版本 19，搜索依赖随后端基础安装提供。旧网页工具配置在加载时映射到当前搜索实现。新 NDT 对话默认开启「联网搜索」。主智能体按本轮授权委派专家查询公开来源。实际调用后才启动网页研究，按需查询和指定目标的研究均由同一会话管理，复用同一份运行预算，同一批次的相同并发读取复用一次请求。

默认只完成用户原问题及必要核验。简单查询取得足够、日期适用的可靠证据后即交接复核并回答，不为额外背景继续搜索；同一范围原则也适用于写作、分析和其他任务。可选扩展不先执行，不作为必答缺口，只在答案末尾用一个简短问题询问是否需要。用户明确要求全面研究、多项内容或交叉核验时，仍完成其完整要求。

主智能体在同一操作和参数失败三次后会阻止原样重试，并可换工具、参数或来源、补问，或交付已核验的部分。无法取得支持原问题的网页证据时交付实际阻塞原因和可用的独立结果。只读检查旧报告可以列出版本、内容和来源缺口，写入报告仍按实际保存与发布规则执行。空的最终答复记为未完成并显示说明。工作台优先显示完整终态答复，报告提交明确被拒且确认未创建运行时可修正后重新开始。

## 项目简介

项目以多套检测软件共用一个工作台为目标。每套 SDK 对应一个可独立发现和选择的 SOP 技能，说明它能处理什么输入、怎样调用、产生什么结果。平台负责项目权限、任务和报告证据。电杆 SDK 是当前已接入的实例，第二套异构 SDK 的端到端验收仍待完成。[检测软件平台基线](docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md#检测软件平台基线)

项目与独立主对话复用 DeerFlow/LangChain 自动摘要，默认按完整输入预算的85%压缩较早轮次（272,000工作窗口下，可用输入250,208，触发点212,677）。压力下允许覆盖最近20条保留数量，完整保留当前真实用户轮次、工具调用与委派回执、动态规则和近期技能。失败或超长当前轮保留历史并在超限时暂停；未知分词使用保守字节上界。自动压缩按账号默认开启，源码更新后需重启或重建后端；参数和部署配置见[当前配置说明](docs/ndt/configuration.md)。

面向无损检测的智能体工作台，支持项目管理、标准证据检索、检测数据管理、方案与报告草稿，以及质量复核。主智能体分析用户目标、派工并审核交付。简单问答也交给临时子智能体，复杂任务按需分配给标准、政策、方案、数据、报告、质检专家或临时子智能体。各子智能体使用独立消息上下文，按账号和项目限制工具权限。Windows 电杆 SDK 已支持受控批量运行与原始 JSON 结果，工程指标准确性与正式审签仍未验收。

对话框左下角的「自动分配额度」默认开启。新任务由服务端绑定用户原请求、账号、项目或独立会话的授权；范围内检索、读取及本任务明确授权的草稿创建和修订自动执行。开关只控制同范围额度追加，不能授予业务权限；关闭后追加额度由用户确认。新增敏感操作、旧资源写入和不透明外部工具仍需具体授权。刷新和恢复沿用原运行策略及累计预算。「仅允许下一步」执行一次工具操作后可用已有回执收尾，缺少必要输入时明确交付缺口。

独立对话上传附件后，资料员可依据本轮文件清单查找资料，主智能体按用户输入的要求核对目标和授权范围。

每阶段默认最多 64 次模型调用和 32 次工具调用，并受同一请求总预算约束；续阶段不重置累计用量。未知写入先核对原回执，不能更换调用标识重复提交。主智能体保持低权限，包括简单任务在内的实际执行都交给独立上下文的子智能体；主智能体通过绑定范围和哈希的结果引用复核正文，不接收完整子对话和工具日志。

自主执行改造的阶段 0–3 机制已验收，阶段 4 正在验证真实任务完成率，尚未部署或通过整体自主性验收。服务器顶层 `ndt_new_run_bundle` 仅选择新运行：默认 `coordination-v1` 启用共同任务合同，`authorization-v1` 保留任务授权而不签发新共同合同；两者都保留交付 v1。已有运行按保存协议恢复，不能由浏览器选择或按新默认升级。见[改造计划](docs/ndt/agent-autonomy-refactor-plan.md)、[阶段 3 记录](docs/ndt/agent-autonomy-phase3-report.md)、[阶段 4 进度](docs/ndt/agent-autonomy-phase4-report.md)和[配置模板](config.example.yaml)。

审批申请、决策、工具回执、完整研究状态和主/子检查点持久化到现有数据库。等待状态为 `waiting_approval`，暂停释放子执行槽位，等待时间不计入研究执行时间；关闭窗口、刷新或断线均保持暂停，同一对话不能发起新运行。调整要求先形成新方案，再次确认后重新规划。Gateway 仍限定单 worker；本地认证下，已保存决策与恢复之间发生重启时会自动接续。旧运行不补造审批记录。部署需更新前后端并保留数据库及检查点；设置开关只影响新运行。

确认调整策略后，原模型回复中尚未执行的工具调用取消并留下持久化回执，恢复时先处理已保存的阶段决策。MCP 工具的只读提示不能代替精确操作授权，远端自报“未执行”不能解除未知结果核验。模型、搜索与读取的累计预算在进入供应商之前保存，等待审批时仍显示已消耗的 token；网页正文更新后，当前结论仅使用该来源最新正文的复核结果，旧证据保留在历史中。Aio 文件审批、版本检查及写入锁使用同一规范路径，避免路径别名绕过并行版本保护。

工具错误文本和结构化失败使用统一判定，写入结果未知时暂停核验；并行恢复只应用一次阶段决策。文件写入绑定内容版本，并在实际写入前再次检查，版本变化须重新确认。启用任务内自动分配时，循环或专家超时保留已有回执并交回主智能体，在原目标和剩余总预算内有界恢复或收尾；关闭自动续额的运行继续使用阶段审批。请求总预算和硬性权限不会因续行重置。非网页专家结束前提交 `stage_progress`，明确实际成果与原任务缺口；计划要求的工具或业务操作未成功时不能通过阶段验收，声明完成仍需主智能体复核。网页缓存区分读取参数，`web_fetch(refresh=true)` 可重新核验时效性资料，计入原请求额度并保留先前正文与证据。

网页缓存默认最多复用 300 秒，由 `subagents.research.fetch_cache_ttl_seconds` 调整，设为 0 禁用缓存复用；超过期限或缺少抓取时间的历史正文自动重新抓取。实时查询可显式刷新，抓取时间不能作为页面事实发布日期或业务正确性的证明。

主智能体用 `route_request` 标明本轮是普通问答、澄清还是委派，并声明目标、依赖、输入和交付要求。普通问答可以直接作答。正式文稿由获准的专家或临时子智能体起草，主图核对派工和交付回执。委派不会自动授予保存、发布或工程批准权限。

网关只在服务端核验结束后发布完整答复。等待期间可以显示运行状态，不能将本地分段或模型的候选文本当成已核验答案的首字流。

明确要求查询时，主智能体可先澄清必要输入，再把查询交给有权限的子智能体。简单公开事实先从最相关来源查起，证据足够即可复核并交付，只有仍缺必要依据时才继续。待复核计划保留已验收节点，接续需要复核或尚未完成的部分。

标准查询使用有相应读取权限的子智能体。标准问答查过本地仍缺可核验原文时，可按本轮授权补查同一目标的公开来源。官网目录信息支持实际发布的目录字段，条款要求和工程判断须用相应授权证据。`web_fetch` 仅接受本任务搜索返回、已读正文出现或任务明确提供的公开 URL。检索触发规则见[主智能体工作流](skills/public/ndt-workflow/SKILL.md)。

临时子智能体的角色和工具由任务需要决定，不固定为某种用途；工具须来自服务端本轮能力清单。全局配置的 MCP 工具在缺少逐用户授权时仅向管理员开放。编程任务可生成代码，代码执行仅在已配置的 Aio 隔离沙箱中开放，不启用宿主执行。详见[智能体架构说明](docs/ndt/agent-architecture.html)。

独立对话可上传会话文件，上传内容按账号和会话隔离。默认本机配置下，临时子智能体只能用受限工具分页读取本会话 UTF-8 文本文件（单文件至多 1 MiB）并写出文本成果（单次至多 100 KiB）；生成文件出现在会话文件区。二进制文件和通用代码执行仍需要已配置的 Aio 隔离沙箱，独立对话不因此获得项目数据或项目成果权限。

离线启动验收 `scripts/ndt_baseline.py ndt-startup` 使用一次性账号和本地脚本模型，经真实 Gateway 检查独立会话的 HTTP 上传、临时子智能体读写、产物下载，以及 CSRF、跨账号和跨会话隔离；它不评价真实模型的任务判断质量。

开启委派的项目会话中，主智能体使用 `delegate_expert` 和 `delegate_temporary` 分派任务，使用 `create_plan`、`inspect_plan` 和 `resume_plan` 管理计划。专家只收到角色与工单共同允许的业务工具。项目读取、草稿保存和独立知识库工具的执行结果均计入委派回执。聊天界面仍可显示历史 `ndt_action` 记录。

每次委派返回服务端执行回执，列出执行器状态、排队／执行／清理耗时、按回调观测的模型尝试／响应／错误与未知用量、工具调用，以及实际进入 NDT 服务审计的动作和产物引用；执行器结束不自动等同于业务完成，纯文本和网页结果仍由主智能体复核。同一运行内可合并在途的相同委派。再次核对动态来源会产生新的观察，带副作用的调用保留原回执以防重复执行。研究续派按 `research_id` 启动新批次。复用回执不代表新增模型消耗，汇总时须按委派 ID 或模型运行 ID 去重。回调模型尝试数不含供应商 SDK 内部重试，已报告 token 不等于账单金额。外部专家的已知模型用量同时计入总调用次数，避免预算只计 token、不计调用。

复杂请求可由主智能体提交最多 12 个节点的可执行计划。服务端校验依赖图后，优先启动较长依赖链，并行执行所有就绪节点，把经过验收的有限上游交付传给后续节点；单节点最多尝试 3 次。文本、外部工具和 NDT 业务动作分别采用互斥的验收等级，需要混合能力时拆成依赖节点；外部工具须有匹配调用的成功结果，业务动作必须声明并实际成功执行指定 operation。服务端在申请授权及执行写操作前核对节点获派的权限。纯文本和外部工具结果均停在主智能体复核门禁，不能凭执行器完成状态自动放行下游；失败或待复核的节点不影响独立分支。缺少关键参数会立即停在人工输入门禁，不浪费重试。若失败尝试已经产生写操作，则停止整节点自动重试，交由后续恢复，避免重复副作用。网页研究可在节点尝试额度内沿用 `research_id` 继续批次，语义复核仍不能由调度器绕过。旧 `steps` 形式继续只记录计划，不自动执行。

项目计划按账号和项目共享，保留发起会话 ID；同项目后续会话可用 `inspect_plan(list_saved=true)` 找到未完成计划、用 `inspect_plan(plan_id=…, node_id=…)` 查看节点并按最新修订号接续。独立对话的计划只对原会话可见，且仅能使用临时子智能体。接续时向 `resume_plan` 提供 `plan_id`、`expected_revision` 和可选的 `retry_nodes`；主智能体复核节点后，以 `reviewed_nodes` 提交节点 ID、原交付的 `answer_sha256` 与具体复核说明。已验收节点不重跑，跨项目和旧修订被拒绝；异常遗留的运行中计划在 Gateway 重启时标记为可接续的中断。计划仅保存有限交付和完整原文哈希，不保存隐藏推理；网页研究批次仍限当前运行。项目记忆在既有会话的后续轮次重新读取，避免沿用旧快照。

分析提交成功只表示任务已排队。报告若依赖检测结果，计划需使用 `analysis_succeeded` 节点并取得已接受的分析结果 ID 与输出哈希，之后才释放报告节点。`result(wait_seconds=60)` 最多等待一分钟；尚无合格结果时计划停在可接续状态，不把失败执行或排队状态当成分析完成。

项目管线可固定方案版本、数据集版本、已接受分析结果与报告版本的来源关系。保存方案后，项目工具返回不可变 `version_id`；同项目分析提交可传 `source_plan_version_id`，报告可引用该方案版本、结果 ID 和已读取标准返回的 `evidence_ref_id`。版本接口保留项目事实快照、结果来源链及证据引用，并在项目事实、方案、数据集或标准状态/索引变化后返回 `revalidation_reasons`，提示复核并另存新版本。历史版本不会被覆盖；旧版报告和独立即时任务仍可没有完整来源链。导出正文只包含专家写入的业务文本，内部 ID 和哈希通过版本接口核验。

复杂任务计划基准位于 `backend/tests/evals/evaluate_ndt_planning.py`，覆盖并行分析、依赖综合和独立复核。`validate` 仅校验本地数据集；真实独立对话评测必须显式提供 `agents --live-model --model <已配置模型>`，并在隔离状态中运行。结构评分只衡量计划采用、依赖形态和完成状态，答案正确率必须由与轨迹摘要绑定的人工复核给出，不能以“工具已执行”替代。

标准证据每次检索/读取都会保存当时的状态、核验来源和日期。续问时若这些信息变化，或许可/文件失效，会停止本轮后续模型调用并清除旧消息和摘要，保留审计记录；重新发送问题后可重新检索。历史版本仍支持按状态和检测日期查询，不能直接沿用旧的“现行标准”结论。升级前缺少状态快照的证据记录会触发一次上下文重置。

智能体可按页发现项目数据集与分析记录，支持访问第 100 条以后的记录；每页最多 100 条，完整查找会根据下一页标记继续读取。翻页期间若有记录增删，需要从首页重新查询。此能力复用现有账号和项目权限，不改变界面及 HTTP 列表接口。

网页研究现按批次交付证据、未解问题和下一步策略。主智能体仅在新一批有望补齐必答缺口时续派，沿用已读取来源及累计预算；4/6/10 次搜索作为批次额度，临时网页专家同样支持续派。默认请求总上限为 40 次搜索、60 次读取、160 次受调度控制的模型调用，研究窗口为 900 秒，可在 `subagents.research` 调整；为主智能体保留最后两次模型调用。可选 `max_reported_tokens` 按本次请求已上报的总 token 数停止后续模型调用，默认不限制；启用后缺少用量回报会保守停止后续调用，已并发启动的调用仍可能使实际用量超过阈值，因此它不是精确费用硬封顶。各专家默认继承主模型，也可在 `subagents.agents.<专家名>.model` 中选择已配置的低成本模型。搜索工具的 `providers` 控制可选引擎。原文片段校验不等于语义核验，主智能体仍需判断是否支持结论；未提交阶段证据的结果标记为部分完成。启用阶段审批后，原运行的检查点、研究证据与累计预算持久化保存，等待用户选择后继续；重启后恢复已保存的决策。详见[第一阶段实现说明](docs/ndt/adaptive-research-phase1.md)。

本地中文 NDT 网页评测集与隔离执行器分别记录引擎可达性、主题来源命中和需要语义复核的任务结果。当前公开网页共用原站读取与受控恢复路径，不按网站或目录地址选择读取策略。早期实验的方法和限制见[网页研究评测记录](docs/ndt/web-research-evaluation-2026-09-28.md)，自主执行的当前验收见[阶段 4 进度](docs/ndt/agent-autonomy-phase4-report.md)。

临时网页任务续派时，可省略工具列表以复用原任务的授权工具；账号、会话、项目、角色仍须匹配，实际工具写入操作审计。研究目标默认沿用首批目标；误改目标时返回可纠正提示，避免把参数问题误报为执行器故障。真实模型诊断与复测见[小样本对照记录](docs/ndt/web-research-model-pilot-2026-09-28.md)。

研究接近调用或时间边界时，专家优先提交阶段证据，最后两次总模型调用用于主智能体交付。必答缺口与额外待查事项分别记录；引文被拒时指出具体条目并保留有效片段。执行中断也返回最多四份已读来源的有限片段，明确保持未审核状态。最终回答遗漏的原文来源链接会补入会话记录与实时显示；链接存在不代表结论已通过语义核验。实现与离线回放见[阶段交接验证](docs/ndt/research-handoff-2026-09-28.md)。

阶段报告优先使用短总结和必要原文，连续空白合并后保存引用。若 `research_progress` 因输出长度限制而形成无法解析的参数，每批最多在剩余总预算内精简重交一次，继续经过权限、截止时间及用量检查；不占用主智能体保留的两次调用。二次截断或资源不足时交回未审核来源与缺口。实现和冻结失败轨迹验证见[交接截断恢复](docs/ndt/research-handoff-retry-2026-09-28.md)。

网页交接不再把专家自由摘要直接作为已核实答案。主智能体在现有预算内通过 `research_review` 对照引文、附近原文和页面性质，记录支持、不支持或不确定；目录详情及栏目列表只支持所显示的元数据，不能升级为正文依据。最终交付使用复核支持的陈述及对应链接，原任务之外的工程建议不自动附加。语义判断仍由模型完成，不等于确定性证明；实现、离线回归及限额模型回放见[结论与原文复核](docs/ndt/research-semantic-review-2026-09-28.md)。

P3 本地评测可在同一 NDT graph 下比较不可续批、一次性大额度与自适应续批三种网页研究策略；运行前检查所选供应商的 SDK 与密钥，并以轨迹绑定的复核标签计算业务质量。首轮真实模型实验受旧虚拟环境的 Exa 导入失败和 Bing 响应异常影响，六组数据不构成有效策略对照；首次授权 67/72 次调用。随后百度官方 API 与 Exa 工具预检通过；追加授权下的两题三策略对照实际使用 70/72 次调用，六组均完成，但没有独立盲审标签，且一组在未执行 `research_review` 时交付了“已核实”表述。现已为未复核研究加入服务端最终交付门禁：预算末次调用直接生成中性交付，其他未复核最终答复也会被替换，仅保留别的批次已复核结论与待核对来源；实时消息流也会隐藏被替换的模型文本。离线回归已覆盖该失败类型。原六组仍不能据此判断策略优劣，修复后尚未重跑付费模型；详情见[P3 评测记录](docs/ndt/orchestration-policy-p3-2026-09-29.md)。

## 已接入的标准知识库

标准查询采用统一收尾规则：说明适用条件、限制和待补充信息后可交接；缺少工程事实时向用户补问。专家到达阶段时间或工具上限、或模型额度仅余一次时，优先使用剩余额度交接已核实结果，再决定是否确需继续。单条条款未核对的维度不等于整个任务缺证据，不要求每条都包含全部适用性维度。该修复已部署到本机 Docker。

原文引用编号只对应该次读取的主正文。专家结果中的邻近条款仅返回位置和读取入口，按各自引用单独读取后才能引用原文，避免把旁边条款的文字绑到主条款上。交接校验逐项检查引文与原文，区分原文变化与引文不一致；这类错误发生在后端，刷新页面不能修复。

2026-11-06 已从正式网页完成真实模型问答验收：约 4 分 17 秒输出完整答案，16 条结论的 19 处原文绑定通过，交接一次成功，重复请求及续行申请均为 0。最终答案的 12 段引文与已读取正文一致（排版空白归一后比对），明确说明适用条件、限制、补充信息及效力待核验。共用 Markdown 渲染器同时保留数值范围中的单个 `~`，避免误显示为删除线；刷新后的原答案已核对。上述结果是本轮实测记录，不等同于全题集或工程适用性验收。

2026-11-06 已在本机 Docker 版（网页端口 2333）正式启用标准迁移库：78 项标准目录，其中 53 项有发布正文，共 21,722 条条款。智能体通过公共标准检索和原文读取工具使用，普通文件列表暂不展示迁移目录。标准效力仍为待核验，自动适用范围判断试验未上线。

本次接入产生的隔离测试库、评测题与输出、专项测试文件、评测脚本、临时部署副本及未上线试验模块已清理。正式检索代码、`scripts/import_ndt_standards.py` 更新命令、Docker 运行数据、发布回执和回退备份保留；清理不触发模型调用或重建正式索引。

以后提供新版完整迁移 ZIP，按“暂存 → 差异核对 → 许可与索引 → 验收 → 启用”更新。实际数据位置、保留文件及回退步骤见 [标准知识库使用与维护](docs/ndt/standards-docker-activation-20261106.md)。

2026-11-09 已将本机 Docker 的运行状态和标准原文迁入原生数据卷 `ndt-agent-local-agent-state`，容器内仍为 `/data/.agent-base`。同一输入两次测量的平均值：单条原文读取 6.18 → 0.46 秒，16 条批量读取 5.81 → 0.38 秒，标准检索 16.57 → 2.08 秒；结果摘要一致，完整文件、权限及引用校验保留。这是全库共用的存储优化。旧 Windows `.agent-base` 仅保留为迁移时备份；更新标准包须在容器内执行，操作说明见 [数据卷维护与回退](docs/ndt/standards-storage-20261109.md)。

同日真实问答复核发现检索摘要仍可能被误绑到另一条已读原文，已统一标记候选结果须读取后才能引用；错配反馈提供该编号当前核验过的正文，帮助修正陈述及引文，仍拒绝错配和变化来源。共用修复已部署，76 项相关回归通过。新会话完整问答用时 74.8 秒，较迁移前同题的 257.2 秒减少约 71%；首次交接成功，11 条结论的 15 处绑定及最终 12 段引文核对通过，重复请求和续行申请均为 0，刷新后答案保持。这是本次实测，完整耗时仍随模型轮次和问题变化。

## 项目框架及代码结构

前端采用 Next.js 16、React 19、TypeScript；后端采用 FastAPI、LangGraph/LangChain，复用 DeerFlow 运行框架，默认使用 SQLite。服务器通过 Nginx 和 Docker Compose 部署。

```text
frontend/src/             前端页面、NDT 工作台与共享组件
backend/app/ndt/          主智能体、六类专家与 NDT 业务
backend/app/gateway/      认证、HTTP API、会话与流式运行
backend/packages/harness/deerflow/  模型、工具、记忆和执行框架
configs/                 NDT 主智能体、提示词及专家配置
instrument-sdks/          各仪器/软件的厂商 SDK，按软件和平台组织
skills/public/           NDT 工作流及六项专家技能
contracts/ndt/           业务与接口契约
docs/ndt/                架构、配置及能力说明
docker/                  Compose、Nginx 与容器构建配置
scripts/                 安装、运维及数据迁移脚本
archive/                 历史资源，不参与默认运行
start.bat / start_web_agent.py     Windows 启动入口
```

离线测试源码、公开/虚构样本、最小录制回放、测试配置及 CI 入口随 Git 分发。实际密钥、机器授权、客户检测原件、真实模型轨迹、浏览器 E2E 与生成结果继续本地保留。

## 新克隆与最小 CI

多 SDK 的平台验收和单个 SDK 的兼容回归分别记录。真实模型效果与 SDK 工程数值精度仍待验收，各软件的精度需用其真实样本、独立参考结果和容差核验。[检测软件平台基线](docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md#检测软件平台基线) · [既有离线验收材料](docs/ndt/acceptance-2026-10-15/README.md)

安装 Python 3.12、uv 0.11.20、Node.js 22.23.3 和 pnpm 10.26.2。Docker Compose CLI 用于离线配置解析，不需要启动 Docker daemon。Windows 的后端门禁还需要 Git Bash；Linux 使用系统 Bash。测试不需要 `.env`、厂商授权或真实模型密钥。

首次依赖下载需要访问官方软件源，可继承系统 HTTP/HTTPS 代理。业务检查使用临时配置与数据，不调用外部模型。

从新克隆的仓库根目录执行：

```text
python scripts/ci_backend_light.py --junitxml test-results/backend.xml
```

后端入口先校验 `backend/uv.lock` 与项目依赖声明一致，再按锁文件安装依赖，按当前清单运行离线回归，覆盖 P0、研究/认证、上传/公共网页读取、请求预留/摘要、诊断、配置发布、动作恢复/并发缓存/数据库韧性、部署就绪与凭据预检、子任务用量的检查点恢复、授权/取消与文件版本守卫，以及模型装配、持久化JSON哈希与知识响应解析、历史窗口外及取消/超时用量、后台记忆模型上限；阶段 4 清单为 Windows 170 项选择、其他平台 169 项选择（原生长路径专项仅在 Windows 执行），含同一评分器的自主性和工程两种模式；最终测试数量以本次报告为准，空测试集或任何跳过都会失败。配置、数据库和工作区都在一次性目录中，不读取本机业务配置。六个依赖 extra 包含 MCP、文档、搜索、通道、ACP 与 Kubernetes 客户端，后者只做对象/配置检查，不连接真实集群。部署测试实际执行临时 HTTP 就绪探针与隔离 Shell 启动流程，不需要 Docker daemon；后端 CI 同样固定 Node.js 22 以执行前端容器探针。

子任务步骤用量随工具结果保存到原检查点，计数与已应用快照同次更新；重启清空进程缓存或归因提交失败后可以重试，已提交状态重放不重复累加。审批暂停后的最终归因包含已保存阶段与新增阶段用量，运行总账仍只登记新调用。真实工具使用独立调用范围交接；旧直接调用的兼容缓存按访问清理，最多512项、300秒，不作为持久化来源。只有已经保存的工具回执或子任务快照可恢复，旧无回执历史和检查点提交前崩溃不能凭空补齐；该计数不代替供应商账单。

POSIX 上传文件默认仅服务账号可读写。Linux 本地 Docker AIO 挂载上传需要在 `sandbox.upload_gid` 指定专用正整数组，Gateway 必须有权赋组，容器文件进程必须保留该补充组；复用旧容器前检查 GroupAdd，缺失时拒绝复用，待空闲后由运维重建。上传目录及现有文件须属于服务账号，其他所有者的旧路径会被拒绝，不自动改所有者。Windows Local 和远程文件同步无需此字段；Windows 本地 AIO 的共享组挂载不受支持，普通 Windows 文件仍依赖部署账号的 NTFS 权限。

NDT 摘要现计入同一请求模型账本；可选成对配置 `max_reserved_tokens` 与 `model_call_token_reserve`，在发送前预留并持久保存，未知用量、取消和恢复均保守处理。此上限控制请求准入，仍不等于供应商实际 token 或账单封顶。管理员可读取 `/api/diagnostics/runtime` 的固定进程数字摘要，涵盖快照、数据库、预算及 SSE；实时指标重启清零，无身份/正文标签。新增 `/api/diagnostics/runtime/history` 查询跨重启的累计快照：每60秒独立保存，最多7天/10080条，最新优先，`limit` 1–100（默认20），用返回的 `next_before_id` 作为下页 `before_id`；各样本不能直接相加。历史位于运行数据根的 `diagnostics/runtime.sqlite3`，仅保存31项固定数值，读写失败不阻断业务，缺存储返回 `storage=unavailable`。严格预算与配置发布的操作及限制见[当前配置](docs/ndt/configuration.md)。

运行恢复与并发更新：单 Gateway 启动会把遗留运行中动作标为中断，保留未知副作用，不自动重做；同一执行标识按参数摘要核验，授权等待可核验后续行。主/子工具共享变更代次，写入期间暂停旧委派结果复用。SQLite 进度保存沿用现有有限重试和终态保护，仅重试真实锁错误；长时间占锁仍会记录保存失败，不支持多个 Gateway 共写运行库。

前端先按锁文件安装依赖，再使用统一入口：

```text
cd frontend
pnpm install --frozen-lockfile
cd ..
python scripts/ci_frontend.py
```

该入口运行 ESLint、类型检查和全部单元测试（阶段 4 已验证 59 文件、415 项）。类型检查先执行 Next typegen，因此新克隆不依赖旧 `.next` 或 `next-env.d.ts`；生产构建通过 `--build` 显式追加，浏览器 E2E 不在默认门禁内。

活动对话在正常 EOF 或网络断开后重新读取原运行的 GET 流，失败重连采用最高30秒退避，不重复提交运行；审批仍使用原运行与服务端游标。重放受服务端事件保留窗口限制，持久消息序号仍用于最终核对。软件发布/删除、标准库构建/激活及共用请求范围在账号、项目或模式切换时取消旧请求，丢弃迟到回调；浏览器取消不撤销服务端已提交的操作，同一未确认请求的重试继续保留原幂等键。

`.github/workflows/ci.yml` 在 push、pull request 或手动触发时运行同一套检查，并保存后端 JUnit。后端 Ruff 门禁保留项目规则，首次接入暂排除已有的 E501/I001 排版问题；这些例外不表示完成了格式收敛。工作流只需仓库读取权限，不依赖部署或模型 Secrets。Actions 与依赖安装方式依据 [uv 官方说明](https://docs.astral.sh/uv/guides/integration/github/)，执行结果以具体运行日志为准。

其他入库测试与离线评测可单独运行，未纳入最小门禁的历史套件不等于全部通过。真实模型检查必须显式启用 `NDT_RUN_LIVE_MODEL_TESTS=1`，实机 SDK 与客户样本保持独立验收；普通 API key 不能自动启用默认联网测试。

NDT 研究正文按运行与哈希不可变保存，预算步骤只更新引用及元数据；恢复校验账号、线程、项目、运行范围与正文完整性。启动时只新增缺少的私有正文表，新代码兼容旧内嵌快照。新引用存储格式为版本 2，旧程序会拒绝恢复；回退代码前需保留新读者或先展开引用，不能直接用旧程序接续这些运行。当前正文保留策略与已有私有 NDT 历史快照一致。

电杆 SDK 的 Windows 发行文件位于 `instrument-sdks/telegraphpole/windows`，任务副本及分析结果保存在账号数据目录，机器授权 `.lic` 在本机配置。现有电杆流程通过历史技能名 `ndt-data-validation` 读取版本化软件 SOP。后续每套检测软件使用自己的技能标识和适配器，检测方法用于目录分类。[SDK 目录](instrument-sdks/README.md)

IAE 冲击回波 SDK 随项目提供 Windows x64 和 Linux x86_64 运行文件。可用 `python scripts/package_iae_sdk.py` 生成双平台发布包。数据分析中心和聊天使用同一分析插件，授权按部署平台配置。 [IAE 构建和部署](backend/native/iae/README.md)

## 启动与配置

| 文件 | 配置内容 |
| --- | --- |
| `.env` | 模型密钥、数据根、认证、代理及部署环境变量；参考 `.env.example` |
| `config.yaml` | 模型、工具、专家、数据库、记忆；参考 `config.example.yaml`，版本 19 |
| `extensions_config.json` | MCP 与技能启用状态；参考同名 `.example.json` |
| `frontend/.env` | 独立前端/容器的配置；参考 `frontend/.env.example`，Windows 根启动器不要求此文件 |
| `docker/docker-compose.server.yaml` | Linux 服务器的端口、镜像、环境变量与持久化挂载 |
| `.env.docker.local` / `docker/docker-compose.local.yaml` | 本地 Docker 的密钥、独立数据目录和 2333 / 2334 端口 |

`config.yaml` 初始 `models: []`，需在管理员设置中添加模型，或替换为以下配置；模型必须支持工具调用：

```yaml
models:
  - name: ndt-default
    use: langchain_openai:ChatOpenAI
    model: your-model-id
    base_url: https://your-provider.example/v1
    api_key: $OPENAI_API_KEY
```

在 `.env` 填写 `OPENAI_API_KEY`。保留认证及 NDT 开关为 `true`、旧业务开关为 `false`；首次访问需凭初始化密钥创建管理员。`start.bat` 与服务器脚本会自动生成密钥；直接使用 `backend/debug.py`、uvicorn 或其他 Compose 入口时，须先在相应环境文件中设置随机 `ADMIN_BOOTSTRAP_TOKEN`，缺少时初始化接口拒绝创建账号。密钥不放入 `NEXT_PUBLIC_*`，实际配置文件不提交 Git。详细参数见 [配置说明](docs/ndt/configuration.md)。

### 本地 Docker（前端 2333、后端 2334）

Windows 启用 Docker Desktop 的 Linux 容器，直接在 PowerShell 使用；Linux 安装 Docker Engine 和 Compose。无需安装宿主机 Python、Node.js。

首次配置：复制 `.env.docker.local.example` 为 `.env.docker.local`，填写模型密钥、三个独立随机密钥（`BETTER_AUTH_SECRET`、`AGENT_BASE_INTERNAL_AUTH_TOKEN`、`ADMIN_BOOTSTRAP_TOKEN`）和 `NDT_DOCKER_DATA_DIR` 绝对路径。每个密钥使用至少 32 字节的加密随机值，Linux 可用 `openssl rand -hex 32`，Windows PowerShell 可用 `[Convert]::ToBase64String([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))`（PowerShell 7）；首次初始化页面填写 `ADMIN_BOOTSTRAP_TOKEN`，不要使用模板占位值。创建该数据目录，将 `config.example.yaml` 和 `extensions_config.example.json` 分别复制为目录内的 `config.yaml` 和 `extensions_config.json`，再配置模型。容器会自动初始化其余数据目录，技能通过仓库 `skills` 只读挂载。

在仓库根目录执行（当前本机已完成配置）：

```powershell
docker compose --env-file .env.docker.local -f docker/docker-compose.local.yaml up -d --build
# 状态 / 日志 / 停止
docker compose --env-file .env.docker.local -f docker/docker-compose.local.yaml ps
docker compose --env-file .env.docker.local -f docker/docker-compose.local.yaml logs -f --tail=100
docker compose --env-file .env.docker.local -f docker/docker-compose.local.yaml down
```

访问前端 `http://127.0.0.1:2333`，后端健康检查 `http://127.0.0.1:2334/health`。端口仅对本机开放；页面通过 Nginx 同源访问后端。默认部署仍使用 `NDT_DOCKER_DATA_DIR` 下的 `.agent-base`。当前本机已完成迁移，`.env.docker.local` 设置 `NDT_DOCKER_STATE_SOURCE=agent-state`，运行数据库、会话及标准库保存在原生数据卷 `ndt-agent-local-agent-state`；`%USERPROFILE%\NDT Agent Docker` 继续保存配置和旧运行数据备份。沿用已有账号，新安装需初始化管理员。`down` 保留数据，勿使用会删除数据卷的 `down -v`。更新代码后重新执行 `up -d --build`；其他安装须完成复制和校验后才能设置数据卷选项，见 [数据卷维护与回退](docs/ndt/standards-storage-20261109.md)。

公共标准资料独立发布。迁移、启用、隔离验收和回退见 [公共标准知识库维护](docs/ndt/standards-library-operations.md)。

镜像包含 `/app/instrument-sdks` 中的 SDK 发行文件，机器授权不打入镜像。当前 Docker 为 Linux 容器，电杆的 Windows 适配器不可在其中执行；已验证的电杆本机计算使用下方 Windows 原生启动入口。

### Windows（原生启动）

安装 Python 3.12 和 Node.js 22，并加入 PATH。在项目根目录执行：

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
if (!(Test-Path config.yaml)) { Copy-Item config.example.yaml config.yaml }
if (!(Test-Path extensions_config.json)) { Copy-Item extensions_config.example.json extensions_config.json }
.\start.bat
```

启动器检查并安装缺少的 uv、pnpm 和项目依赖，随后启动前后端。访问 `http://127.0.0.1:9527`，后端为 `http://127.0.0.1:10086`。默认数据与日志在 `%USERPROFILE%\NDT Agent`；用 `.env` 中的 `NDT_AGENT_HOME` 修改。关闭启动窗口或按 Ctrl+C 停止服务。

首次安装在初始化页面填写 `ADMIN_BOOTSTRAP_TOKEN`。未显式配置时，启动器将随机密钥保存为 `<AGENT_BASE_HOME>/.admin-bootstrap-token`，默认 `%USERPROFILE%\NDT Agent\.agent-base\.admin-bootstrap-token`；启动输出仅提示文件路径，可由部署账号打开读取，密钥不会传入前端进程。

### Linux 服务器（脚本启动 Docker）

安装 Docker Engine、Compose 插件及 Bash，在仓库根目录初始化配置（不覆盖已有文件）：

```bash
cp -n .env.example .env
cp -n config.example.yaml config.yaml
cp -n extensions_config.example.json extensions_config.json
cp -n frontend/.env.example frontend/.env
```

完成模型配置，并在根 `.env` 中设置以下服务器参数；数据目录须对部署账号可写：

```dotenv
AGENT_BASE_HOME=/srv/ndt-agent/data
AGENT_BASE_KNOWLEDGE_ROOT=/srv/ndt-agent/public-knowledge
NDT_TELEGRAPHPOLE_LINUX_LICENSE_PATH=/你的仓库绝对路径/instrument-sdks/telegraphpole/linux/TelegraphPole.lic
NDT_TELEGRAPHPOLE_RUNTIME_HOSTNAME=ndt-sdk-0001
PORT=2026
AGENT_BASE_TRUSTED_ORIGINS=http://你的服务器IP:2026
GATEWAY_CORS_ORIGINS=http://你的服务器IP:2026
```

电杆 Linux SDK 必须位于 `instrument-sdks/telegraphpole/linux`。授权文件不写入镜像，启动脚本会检查上面的宿主机路径，并将它只读挂载到 Gateway 中。Gateway 使用 Ubuntu 26.04 运行层以满足厂商库所需的 glibc 2.43 与 GLIBCXX_3.4.32；`NDT_TELEGRAPHPOLE_RUNTIME_HOSTNAME` 固定授权环境，厂商应按该容器输出的机器码签发授权，签发后不要修改此值。

启用 IAE 时，设置 `NDT_IAE_LINUX_LICENSE_PATH` 为宿主机上 Linux 授权文件的绝对路径。Gateway 和 Worker 只读挂载同一份授权，使用相同的 SDK 容器主机名。 [生成 Linux 机器码](backend/native/iae/README.md)

把 `docker/docker-compose.server.yaml` 的 `ports` 中预设地址 `192.168.20.250` 改为本机 IP，或使用 `"0.0.0.0:${PORT:-2026}:2026"`。容器内网地址由 Compose 设置为 `http://gateway:8001`，无需把 Windows 的 localhost 地址带入；浏览器 API 地址保持未设置。

```bash
set -a
. ./.env
set +a
bash scripts/server-compose.sh up -d --build
# 日志 / 停止（在同一配置环境下）
bash scripts/server-compose.sh logs -f --tail=100
bash scripts/server-compose.sh down
```

访问 `http://服务器IP:2026`。进入项目后可在“数据分析中心”上传同名 BIN/OAC3、查看双通道原始波形、设置参数、分析并导出结果，也可在项目对话中上传文件并要求分析；两条入口使用同一 Linux SDK worker，结果均保存到当前项目。当前 SDK 只返回总体标量结果，逐条记录的结果接口已预留，页面不会虚构逐条计算值。启动脚本提供仓库绝对路径，并生成、持久化内部认证及首次管理员初始化密钥；初始化密钥保存在 `<AGENT_BASE_HOME>/.admin-bootstrap-token`，页面填写其内容。Gateway 不挂载宿主 Docker socket，根 `.env` 只读；模型密钥与 PDF 解析设置保存到独立 `settings.env`，默认 `/srv/agent-base/settings.env`，由 `AGENT_BASE_SERVER_STATE_ROOT` 或 `AGENT_BASE_SETTINGS_ENV_HOST_PATH` 覆盖。该文件仅加载允许的模型及 MinerU 设置，不能覆盖认证、初始化密钥或宿主路径。生产存储目录由部署账号修改宿主 `.env`，迁移数据后重新部署，页面保存会明确拒绝；本地原生部署仍可通过设置页保存。普通 NDT 配置启动 Nginx、前端、Gateway 和 SDK worker。Kubernetes 沙箱需要 provisioner 及已配置的技能、用户数据 PVC，生产禁止 hostPath；本地 Docker AIO 沙箱不受此生产入口支持。`docker-compose-dev.yaml` 用于容器开发，`docker-compose.yaml` 为通用部署入口；服务器优先使用上述专用脚本。机器授权是否匹配仍以目标服务器上的首个真实任务为准。

### 服务器 Docker Compose（直接启动）

服务器入口为前端 `/login` 与 Gateway `/health` 配置五秒内完成的本地探针，六秒外部超时、六十秒启动宽限；Nginx 等两者健康后启动，SDK worker 等 Gateway 健康后启动。Gateway 健康不代表 SDK 授权或原生 worker 已就绪。`unhealthy` 只提供故障状态，现有 `unless-stopped` 在进程退出时处理重启，不能自动恢复仍存活的挂起进程；目标 Linux 容器的启动顺序与故障恢复仍须部署验收。参见 [Compose 启动条件](https://docs.docker.com/compose/how-tos/startup-order/) 与 [Docker 重启策略](https://docs.docker.com/engine/containers/start-containers-automatically/)。

启动脚本统一校验四类持久凭据：`BETTER_AUTH_SECRET`、内部认证、管理员初始化和 provisioner 共享密钥。已有文件为空、纯空白、链接或非普通文件时拒绝继续，避免静默换钥；有效显式配置可修复空白普通文件，链接和目录始终拒绝写入。未配置的空字符串沿用原优先级回退，非空纯空白值直接失败。仍按 Shell、宿主 `.env`、持久文件、旧容器、随机生成的顺序取值，任意历史非空白凭据保持兼容；输出不包含凭据。四项顺序持久化，不能视为一笔原子轮换事务。

两份 Nginx 配置的所有代理路由继承连接五秒、读写空闲间隔六百秒的限制，覆盖知识入库、NDT 与通用 API；六百秒不是整个任务的总时限。已在临时 Windows Nginx 验证超过六十秒的请求及超时负例，Linux 镜像、Docker DNS 和生产服务仍须目标环境验收。参见 [Nginx 代理超时](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_read_timeout)。

也可直接使用 Docker 命令。Linux 安装 Docker Engine + Compose；Windows 使用 Docker Desktop 的 Linux 容器，并在已启用 Docker 集成的 WSL2 终端执行。容器方式无需在宿主机安装项目的 Python、Node.js 依赖。

先完成上一节的四份配置文件、模型、数据目录和端口设置；WSL2 使用 Linux 路径。首次分别运行四次 `openssl rand -hex 32`，将结果填入根 `.env` 的 `BETTER_AUTH_SECRET`、`AGENT_BASE_INTERNAL_AUTH_TOKEN`、`ADMIN_BOOTSTRAP_TOKEN` 和 `PROVISIONER_AUTH_TOKEN`，后续沿用原值。创建一个仅部署账号可读写的空 `settings.env`（权限 `0600`），并在根 `.env` 设置它的绝对路径 `AGENT_BASE_SETTINGS_ENV_HOST_PATH`。首次初始化页面填写 `ADMIN_BOOTSTRAP_TOKEN`。

在仓库根目录执行：

```bash
set -a
. ./.env
set +a
export AGENT_BASE_REPO_ROOT="$(pwd)"

# 检查配置、构建镜像并后台启动
docker compose --env-file .env -f docker/docker-compose.server.yaml config --quiet
docker compose --env-file .env -f docker/docker-compose.server.yaml up -d --build frontend gateway worker nginx

# 查看状态、日志、停止（按需执行）
docker compose --env-file .env -f docker/docker-compose.server.yaml ps
docker compose --env-file .env -f docker/docker-compose.server.yaml logs -f --tail=100
docker compose --env-file .env -f docker/docker-compose.server.yaml down
```

访问 `http://localhost:2026` 或 `http://服务器IP:2026`。更新代码后重新执行 `up -d --build frontend gateway worker nginx`；`down` 移除容器，宿主机挂载的数据目录保留。`worker` 是 Linux SDK 分析队列的唯一消费者，不可省略。脚本启动和直接启动管理的是同一套 `ndt-agent` 服务，选择一种方式即可。

### 运行与账号边界

Gateway 的任务控制和实时流归属当前保存在进程内，因此生产 Compose 固定使用一个 worker；不要对同一运行数据库启动多个 Gateway 实例。认证默认开启，只有显式 `GATEWAY_ENABLE_LOCAL_AUTH=false` 才关闭并产生安全告警。首次管理员初始化同时核验部署密钥并由数据库事务保证只成功一次；改密和管理员密码重置会原子撤销旧会话，登录时也会核对密码是否已被并发修改。

公开注册统一返回处理提示，随后在登录页显式登录；新账号与已存在账号都不在注册响应中暴露身份或签发登录会话。未知账号、无本地密码及损坏密码记录的登录失败均完成一次当前成本的 bcrypt 校验，减少明显的快速失败差异。这不保证形式恒时，公开注册后再尝试登录仍可能间接推断账号是否存在。

内部认证只支持渠道服务：显式稳定密钥与 `channels` 用途标识共同校验，仅允许创建线程、发起 wait/stream 运行和读取模型/记忆；CSRF、线程所有权继续生效，工具身份固定为 `default` 普通用户，平台身份保留为 `channel_user_id`。原生启动器及服务器脚本复用 `<AGENT_BASE_HOME>/.internal-auth-token`，缺文件时生成一次，已有空文件拒绝启动；生产 Compose 必填密钥，开启通道的直接 Gateway 入口也须显式配置。前端进程不接收内部密钥。轮换时修改密钥并统一重启 Gateway/渠道进程；此处是同一部署内的服务身份，尚未建立平台用户与本地账号绑定，旧平台用户文件目录不自动迁移。

委派取消清理最多等待 10 秒；超过后返回清理未完成、实际副作用未知，持久化阻止同阶段自动重试，迟到完成不会改为成功。底层工具仍在运行时保留真实执行容量，最多占用现有 6 个容量；容量排队也有超时。顽固工具需排查或重启，不能把主任务结束当作实际操作已停止。回执标明用量不完整；运行结束后的迟到用量不保证刷新已完成的 SQL 统计，费用核对仍须结合供应商记录。

服务器脚本自动生成并复用 `PROVISIONER_AUTH_TOKEN`，Gateway 与 provisioner 使用相同值；直接 Compose 启动需显式配置。启用 Kubernetes provisioner 时还须设置 `SKILLS_PVC_NAME` 与 `USERDATA_PVC_NAME`，并按命名空间配置最小 RBAC；生产入口禁止 hostPath，默认 LocalSandboxProvider 不需要 PVC。缺配置时拒绝启动/调用；`/api/sandboxes` 不通过 Nginx 公开，只允许内部带 Bearer 服务密钥的请求，`/health` 保持可探测。PVC、RBAC 及真实沙箱生命周期仍须在目标集群验收。

数据分析中心支持“加载更多数据”访问较早的数据集；提交期间切换数据或版本不会把旧任务结果显示在当前波形旁。`needs_attention` 任务可再次点击“分析数据”发起新任务，原任务保留在历史记录；网络响应丢失时仍复用幂等键。

## 开源协议声明

本项目采用 [MIT License](LICENSE)，基于 DeerFlow 开源框架改造，保留上游版权与许可声明。复制、修改或分发时应保留相应声明；第三方依赖及归档资源遵循各自协议。

## 上下文与记忆改造（2026-10-09）

NDT 接入压缩前可靠原文归档、范围内搜索/固定版本读取、休眠及增量整理。设置 → 记忆与通道可分别控制新增/读取、查看归档失败和整理候选、核对原文并恢复变更前内容。默认先启用影子召回，付费抽取和梦境待验收后开启；记忆不替代测量、标准和审批证据。

实现边界、逐步启用与离线检查见 [实施记录](docs/ndt/memory-context-engineering-implementation-20261009.md)。100个业务样例已建立，真实模型三方案及人工质量验收尚未完成。

对话输入框下方显示当前上下文占用进度，输入和生成时更新，压缩后下降；分词不可用时明确标为保守估算。长会话先归档并分批压缩已完成历史，删除只撤销受影响范围，后台按未整理归档与相关记忆处理。实际启动使用 `.env` 的 `AGENT_BASE_CONFIG_PATH`，本机对应配置已同步工程开关；抽取与梦境仍默认关闭。

上下文超限排查：已有服务器安装的挂载配置不会随 Git 拉取或 Docker 重建更新，需要的记忆工程开关仍需单独配置；NDT自动压缩现由账号级开关控制，默认开启。进度条显示配置的输入预算，未知分词时显示保守上界，不能将其视为供应商实测 token 或模型的最大窗口。预览与运行排除检查点的用量和审计数据；摘要在下一次模型调用前检查，关闭时界面明确提示。已启用摘要的预算触发独立于记忆开关，仍保留当前轮、必要回执并检查摘要输入容量。

服务器已有配置由宿主锁定环境中的 `scripts/enable_ndt_context.py --config <配置绝对路径>` 生成独立候选，默认不修改源文件。发布目录包含逐字节回退副本、候选和不含配置值的审计清单；用 `scripts/config_release.py verify <发布目录>` 再次校验，审核后显式选择候选路径并重建或重启。当前镜像不包含 `/app/scripts`，旧 stdin 导入方式不再适用。完整步骤见[配置治理](docs/ndt/configuration.md)。个人记忆设置保持独立，摘要本身仍产生模型调用。

压缩开关更新：右侧产物面板底部的上下文计数旁可切换“自动压缩”，默认开启，按账号保存，下一次运行生效；重启及旧配置启用脚本不会覆盖这个个人选择。关闭且占用达到85%时在当前对话提醒，开启或占用回落后消失，不写入模型历史。上下文压缩和后台记忆提取是独立设置，后者仍在“设置 → 记忆与通道”。

上下文预算更新：默认工作窗口272,000 tokens，回复预留8,192、安全余量13,600（5%），可用输入250,208；若模型profile声明更小窗口或更大输出预留，取更小可用额度。NDT按完整系统规则、工具定义与工作消息达到可用输入的85%（默认212,677）触发压缩，不再由旧32,000/50条条件提前触发。召回可能注入的额度提前预留。压缩在下一次模型调用前执行，关闭时仍在85%提示、超限时暂停；字节上界估算保持明确。

服务器挂载的配置需要显式选择版本。上下文工具的 `--budget-only` 仅调整预算和旧触发条件，生成独立候选并保留记忆工程与个人压缩开关，不会启用后台模型调用。`make config-upgrade` 同样准备候选；启动脚本不再自动升级原文件。显式 `--in-place` 仅供旧单文件挂载兼容，先留校验版本再复核原文件身份与哈希，写入不保证崩溃原子性。

会话运行恢复：切换会话或项目后返回，页面重新连接原运行的回答流，恢复回答框及执行过程；状态读取失败自动重试。HTTP 内网部署的阶段授权确认使用兼容的提交编号，失败显示原因并保留原编号重试；授权后继续原运行。

删除会话后立即退出当前会话，不等待缓存刷新。重新打开已删除或不可访问的会话地址时，清除 thread/session 并保留项目与模式，停止对该会话的后台重试；慢删除响应不会跳离后来打开的会话或项目。

网页读取与后台提醒修正：NDT 保留网页读取失败的具体错误，避免把读取服务连接超时误判为页面反爬；已检索到的中国天气网城市天气页面优先直接读取，继续按正文与日期核验天气事实。阶段确认弹窗隐藏工具名称与调用额度，任务进展折叠展示。导航中的“开启后台提醒”由用户申请浏览器通知权限；桌面浏览器页面仍打开但隐藏或失焦时，对当前待确认申请发送一次系统通知，点击返回确认，恢复执行后清除。内网 HTTP 不具备通知所需的安全上下文，须使用浏览器信任的 HTTPS 入口。
