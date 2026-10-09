# NDT Agent

网页搜索采用 DDGS 搜索 + Jina Reader / Readability 正文提取。DDGS 保留供应商结果顺序并统一标题、链接与摘要；Jina 将网页正文转成 Markdown，默认保留 12,000 字符，截断时明确提示。Jina 无法读取时，仅对原有三个国家标准目录详情路径沿用受限直读回退。无需搜索密钥；`JINA_API_KEY` 可选，用于提高阅读服务限额。搜索服务失败与没有结果分别报告，不追加自定义引擎调度、官方域名评分或关键词硬过滤。网络连通不代表资料相关性或结论正确性。

新安装使用配置版本 19，搜索依赖随后端基础安装提供。已有 NDT 配置中的 `simple_web`、`agent_reach`、`hybrid_search` 网页工具在加载时映射到当前搜索实现；模型、密钥及显式配置的其他供应商保持原样。六类固定专家均绑定 [web-research](skills/public/web-research/SKILL.md)：政策专家默认联网，其余固定专家由主智能体按任务传 `allow_web=true` 启用；标准专家仍须先查本地授权证据。临时子智能体按本轮工具清单取得同一搜索/读取能力，纯文本任务不自动开启网页研究。旧 Agent-Reach 技能及参考资料已删除，历史技能绑定自动迁移到新技能。Linux 更新后执行 `bash scripts/server-compose.sh up -d --build gateway worker` 重建后端，本机重启后端后生效。

默认只完成用户原问题及必要核验。简单查询取得足够、日期适用的可靠证据后即交接复核并回答，不为额外背景继续搜索；同一范围原则也适用于写作、分析和其他任务。可选扩展不先执行，不作为必答缺口，只在答案末尾用一个简短问题询问是否需要。用户明确要求全面研究、多项内容或交叉核验时，仍完成其完整要求。

## 项目简介

面向无损检测的智能体工作台，支持项目管理、标准证据检索、检测数据管理、方案与报告草稿，以及质量复核。无需工具、项目资料、外部事实核验或专业判断的简短常识问答可由主智能体直接回答；具体工作交给标准、政策、方案、数据、报告、质检六类专家，或根据用户需求临时创建的子智能体。各子智能体使用独立消息上下文，按账号和项目限制工具权限。Windows 电杆 SDK 已支持受控批量运行与原始 JSON 结果，工程指标准确性与正式审签仍未验收。

新 NDT 运行默认启用自适应审批（`subagents.approvals.enabled`）。阶段内的检索、读取及核验自动执行；提交分析、保存修改、发布、删除，以及阶段无有效结果、工具范围或阶段额度需要扩展时暂停，在工作台授权窗口选择后恢复同一任务。每阶段默认最多 64 次模型调用、32 次工具调用，图递归保护为 512；阶段续行不增加请求总预算。发布、删除及未提供可靠资源版本/幂等回执的外部工具仅允许一次精确操作；未知执行结果不能直接重试。账号、项目、标准许可及沙箱边界仍由原服务独立验证。

审批申请、决策、工具回执、完整研究状态和主/子检查点持久化到现有数据库。等待状态为 `waiting_approval`，暂停释放子执行槽位，等待时间不计入研究执行时间；关闭窗口、刷新或断线均保持暂停，同一对话不能发起新运行。调整要求先形成新方案，再次确认后重新规划。Gateway 仍限定单 worker；本地认证下，已保存决策与恢复之间发生重启时会自动接续。旧运行不补造审批记录。部署需更新前后端并保留数据库及检查点；设置开关只影响新运行。

确认调整策略后，原模型回复中尚未执行的工具调用取消并留下持久化回执，恢复时先处理已保存的阶段决策。MCP 工具的只读提示不能代替精确操作授权，远端自报“未执行”不能解除未知结果核验。模型、搜索与读取的累计预算在进入供应商之前保存，等待审批时仍显示已消耗的 token；网页正文更新后，当前结论仅使用该来源最新正文的复核结果，旧证据保留在历史中。Aio 文件审批、版本检查及写入锁使用同一规范路径，避免路径别名绕过并行版本保护。

工具错误文本和结构化失败使用统一判定，写入结果未知时暂停核验；并行恢复只应用一次阶段决策。文件写入绑定内容版本，并在实际写入前再次检查，版本变化须重新确认。循环保护与专家超时保存检查点后进入阶段审批；请求总预算和硬性权限不会因续行重置。非网页专家结束前提交 `stage_progress`，明确实际成果与原任务缺口；计划要求的工具或业务操作未成功时不能通过阶段验收，声明完成仍需主智能体复核。网页缓存区分读取参数，`web_fetch(refresh=true)` 可重新核验时效性资料，计入原请求额度并保留先前正文与证据。

网页缓存默认最多复用 300 秒，由 `subagents.research.fetch_cache_ttl_seconds` 调整，设为 0 禁用缓存复用；超过期限或缺少抓取时间的历史正文自动重新抓取。实时查询可显式刷新，抓取时间不能作为页面事实发布日期或业务正确性的证明。

明确以“编写／撰写／起草”等动词要求交付通知、报告、方案等正式文稿时，主智能体首轮模型调用只开放并强制选择 `ndt_action`，由专家或临时子智能体起草；取得成功执行回执后才可复核交付。模型忽略工具选择、委派失败或本轮关闭委派时，不直接输出正文。该窄范围规则不覆盖一般解释问答，也不替代其他任务的提示词路由和主智能体业务复核。

明确要求“查询／查找／搜索／检索”时，必要信息缺失可先澄清；信息充分时先委派可使用相应工具的专家，再交付已核验结果。待复核计划可先完成研究证据复核，再恢复计划；若未取得有效委派回执，不直接声称没有实时来源。简单公开事实查询先搜索一次、读取一份最相关正文并判断是否足够，只有原问题仍缺必要证据时才继续查询。

标准检索先查本地授权证据并将结果交回主智能体；用户需要标准/规程清单而本地资料不足时，由主智能体根据本地检索结果决定是否再次委派专家联网核对官方公开目录，并传入首次委派的操作 ID。网页信息不替代授权条款证据。NDT 子任务的网页搜索词限 200 字，`web_fetch` 接受本任务搜索返回、已成功读取的正文中出现，以及任务中明确提供的公开 URL；底层抓取通过第三方阅读代理获取公开网页，拒绝本地及 IP 字面地址、URL 凭据和敏感查询参数。检索触发规则见[主智能体工作流](skills/public/ndt-workflow/SKILL.md)。

临时子智能体的角色和工具由任务需要决定，不固定为某种用途；工具须来自服务端本轮能力清单。全局配置的 MCP 工具在缺少逐用户授权时仅向管理员开放。编程任务可生成代码，代码执行仅在已配置的 Aio 隔离沙箱中开放，不启用宿主执行。详见[智能体架构说明](docs/ndt/agent-architecture.html)。

独立对话可上传会话文件，上传内容按账号和会话隔离。默认本机配置下，临时子智能体只能用受限工具分页读取本会话 UTF-8 文本文件（单文件至多 1 MiB）并写出文本成果（单次至多 100 KiB）；生成文件出现在会话文件区。二进制文件和通用代码执行仍需要已配置的 Aio 隔离沙箱，独立对话不因此获得项目数据或项目成果权限。

离线启动验收 `scripts/ndt_baseline.py ndt-startup` 使用一次性账号和本地脚本模型，经真实 Gateway 检查独立会话的 HTTP 上传、临时子智能体读写、产物下载，以及 CSRF、跨账号和跨会话隔离；它不评价真实模型的任务判断质量。

每次委派返回服务端执行回执，列出执行器状态、排队／执行／清理耗时、按回调观测的模型尝试／响应／错误与未知用量、工具调用，以及实际进入 NDT 服务审计的动作和产物引用；执行器结束不自动等同于业务完成，纯文本和网页结果仍由主智能体复核。同一运行内、相同项目状态下的完全相同新任务会共享一次执行并标记复用；研究续派仍按 `research_id` 启动新批次。复用回执不代表新增模型消耗，汇总时须按委派 ID 或模型运行 ID 去重。回调模型尝试数不含供应商 SDK 内部重试，已报告 token 不等于账单金额。外部专家的已知模型用量同时计入总调用次数，避免预算只计 token、不计调用。

复杂请求可由主智能体提交最多 12 个节点的可执行计划。服务端校验依赖图后，优先启动较长依赖链，并行执行所有就绪节点，把经过验收的有限上游交付传给后续节点；单节点最多尝试 3 次。文本、外部工具和 NDT 业务动作分别采用互斥的验收等级，需要混合能力时拆成依赖节点；外部工具须有匹配调用的成功结果，业务动作必须声明并实际成功执行指定 operation，发生未声明写操作时即使执行成功也会阻断计划。纯文本和外部工具结果均停在主智能体复核门禁，不能凭执行器完成状态自动放行下游；失败或待复核的节点不影响独立分支。缺少关键参数会立即停在人工输入门禁，不浪费重试。若失败尝试已经产生写操作，则停止整节点自动重试，交由后续恢复，避免重复副作用。网页研究可在节点尝试额度内沿用 `research_id` 继续批次，语义复核仍不能由调度器绕过。旧 `steps` 形式继续只记录计划，不自动执行。

项目计划按账号和项目共享，保留发起会话 ID；同项目后续会话可用 `plan(list_saved=true)` 找到未完成计划、用 `inspect_plan_id` 查看节点并按最新修订号接续。独立对话的计划只对原会话可见，且仅能使用临时子智能体。恢复使用 `resume_plan_id`、`expected_revision` 和可选 `retry_nodes`；主智能体复核节点后，以 `reviewed_nodes` 提交节点 ID、原交付的 `answer_sha256` 与具体复核说明。已验收节点不重跑，跨项目和旧修订被拒绝；异常遗留的运行中计划在 Gateway 重启时标记为可接续的中断。计划仅保存有限交付和完整原文哈希，不保存隐藏推理；网页研究批次仍限当前运行。项目记忆在既有会话的后续轮次重新读取，避免沿用旧快照。

分析提交成功只表示任务已排队。报告若依赖检测结果，计划需使用 `analysis_succeeded` 节点并取得已接受的分析结果 ID 与输出哈希，之后才释放报告节点。`result(wait_seconds=60)` 最多等待一分钟；尚无合格结果时计划停在可接续状态，不把失败执行或排队状态当成分析完成。

项目管线可固定方案版本、数据集版本、已接受分析结果与报告版本的来源关系。保存方案后，项目工具返回不可变 `version_id`；同项目分析提交可传 `source_plan_version_id`，报告可引用该方案版本、结果 ID 和已读取标准返回的 `evidence_ref_id`。版本接口保留项目事实快照、结果来源链及证据引用，并在项目事实、方案、数据集或标准状态/索引变化后返回 `revalidation_reasons`，提示复核并另存新版本。历史版本不会被覆盖；旧版报告和独立即时任务仍可没有完整来源链。导出正文只包含专家写入的业务文本，内部 ID 和哈希通过版本接口核验。

复杂任务计划基准位于 `backend/tests/evals/evaluate_ndt_planning.py`，覆盖并行分析、依赖综合和独立复核。`validate` 仅校验本地数据集；真实独立对话评测必须显式提供 `agents --live-model --model <已配置模型>`，并在隔离状态中运行。结构评分只衡量计划采用、依赖形态和完成状态，答案正确率必须由与轨迹摘要绑定的人工复核给出，不能以“工具已执行”替代。

标准证据每次检索/读取都会保存当时的状态、核验来源和日期。续问时若这些信息变化，或许可/文件失效，会停止本轮后续模型调用并清除旧消息和摘要，保留审计记录；重新发送问题后可重新检索。历史版本仍支持按状态和检测日期查询，不能直接沿用旧的“现行标准”结论。升级前缺少状态快照的证据记录会触发一次上下文重置。

智能体可按页发现项目数据集与分析记录，支持访问第 100 条以后的记录；每页最多 100 条，完整查找会根据下一页标记继续读取。翻页期间若有记录增删，需要从首页重新查询。此能力复用现有账号和项目权限，不改变界面及 HTTP 列表接口。

网页研究现按批次交付证据、未解问题和下一步策略。主智能体仅在新一批有望补齐必答缺口时续派，沿用已读取来源及累计预算；4/6/10 次搜索作为批次额度，临时网页专家同样支持续派。默认请求总上限为 40 次搜索、60 次读取、160 次受调度控制的模型调用，研究窗口为 900 秒，可在 `subagents.research` 调整；为主智能体保留最后两次模型调用。可选 `max_reported_tokens` 按本次请求已上报的总 token 数停止后续模型调用，默认不限制；启用后缺少用量回报会保守停止后续调用，已并发启动的调用仍可能使实际用量超过阈值，因此它不是精确费用硬封顶。各专家默认继承主模型，也可在 `subagents.agents.<专家名>.model` 中选择已配置的低成本模型。搜索工具的 `providers` 控制可选引擎。原文片段校验不等于语义核验，主智能体仍需判断是否支持结论；未提交阶段证据的结果标记为部分完成。启用阶段审批后，原运行的检查点、研究证据与累计预算持久化保存，等待用户选择后继续；重启后恢复已保存的决策。详见[第一阶段实现说明](docs/ndt/adaptive-research-phase1.md)。

本地新增中文 NDT 网页评测集与隔离执行器，分别记录引擎可达性、主题来源命中和需要语义复核的任务结果。实测后，两个国家标准官方站点的指定目录详情页改为优先直读，失败时仍回退到 Jina，减少每页重复等待外部读取服务的时间。样例、轨迹和评测脚本按项目要求仅在本地保留；方法和实测限制见[网页研究评测记录](docs/ndt/web-research-evaluation-2026-09-28.md)。

临时网页任务续派时，可省略工具列表以复用原任务的授权工具；账号、会话、项目、角色仍须匹配，实际工具写入操作审计。研究目标默认沿用首批目标；误改目标时返回可纠正提示，避免把参数问题误报为执行器故障。真实模型诊断与复测见[小样本对照记录](docs/ndt/web-research-model-pilot-2026-09-28.md)。

研究接近调用或时间边界时，专家优先提交阶段证据，最后两次总模型调用用于主智能体交付。必答缺口与额外待查事项分别记录；引文被拒时指出具体条目并保留有效片段。执行中断也返回最多四份已读来源的有限片段，明确保持未审核状态。最终回答遗漏的原文来源链接会补入会话记录与实时显示；链接存在不代表结论已通过语义核验。实现与离线回放见[阶段交接验证](docs/ndt/research-handoff-2026-09-28.md)。

阶段报告优先使用短总结和必要原文，连续空白合并后保存引用。若 `research_progress` 因输出长度限制而形成无法解析的参数，每批最多在剩余总预算内精简重交一次，继续经过权限、截止时间及用量检查；不占用主智能体保留的两次调用。二次截断或资源不足时交回未审核来源与缺口。实现和冻结失败轨迹验证见[交接截断恢复](docs/ndt/research-handoff-retry-2026-09-28.md)。

网页交接不再把专家自由摘要直接作为已核实答案。主智能体在现有预算内通过 `research_review` 对照引文、附近原文和页面性质，记录支持、不支持或不确定；目录详情及栏目列表只支持所显示的元数据，不能升级为正文依据。最终交付使用复核支持的陈述及对应链接，原任务之外的工程建议不自动附加。语义判断仍由模型完成，不等于确定性证明；实现、离线回归及限额模型回放见[结论与原文复核](docs/ndt/research-semantic-review-2026-09-28.md)。

P3 本地评测可在同一 NDT graph 下比较不可续批、一次性大额度与自适应续批三种网页研究策略；运行前检查所选供应商的 SDK 与密钥，并以轨迹绑定的复核标签计算业务质量。首轮真实模型实验受旧虚拟环境的 Exa 导入失败和 Bing 响应异常影响，六组数据不构成有效策略对照；首次授权 67/72 次调用。随后百度官方 API 与 Exa 工具预检通过；追加授权下的两题三策略对照实际使用 70/72 次调用，六组均完成，但没有独立盲审标签，且一组在未执行 `research_review` 时交付了“已核实”表述。现已为未复核研究加入服务端最终交付门禁：预算末次调用直接生成中性交付，其他未复核最终答复也会被替换，仅保留别的批次已复核结论与待核对来源；实时消息流也会隐藏被替换的模型文本。离线回归已覆盖该失败类型。原六组仍不能据此判断策略优劣，修复后尚未重跑付费模型；详情见[P3 评测记录](docs/ndt/orchestration-policy-p3-2026-09-29.md)。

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

测试套件、验收脚本和测试结果仅在本地保留，由 Git 忽略；新克隆不包含这些资料，复跑测试需另行同步本地测试资料。

SDK 安装文件随源码放在 [instrument-sdks](instrument-sdks/README.md)，电杆当前使用 `instrument-sdks/telegraphpole/windows`；任务副本及分析结果留在账号数据目录。机器授权 `.lic` 本地配置，不进入 Git 或镜像。`ndt-data-validation` 为通用弹性波检测软件技能，按软件清单读取专用 SOP；其他检测方法另写对应技能。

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

在 `.env` 填写 `OPENAI_API_KEY`。保留认证及 NDT 开关为 `true`、旧业务开关为 `false`；首次访问初始化管理员。密钥不放入 `NEXT_PUBLIC_*`，实际配置文件不提交 Git。详细参数见 [配置说明](docs/ndt/configuration.md)。

### 本地 Docker（前端 2333、后端 2334）

Windows 启用 Docker Desktop 的 Linux 容器，直接在 PowerShell 使用；Linux 安装 Docker Engine 和 Compose。无需安装宿主机 Python、Node.js。

首次配置：复制 `.env.docker.local.example` 为 `.env.docker.local`，填写模型密钥、两个独立随机密钥和 `NDT_DOCKER_DATA_DIR` 绝对路径。创建该数据目录，将 `config.example.yaml` 和 `extensions_config.example.json` 分别复制为目录内的 `config.yaml` 和 `extensions_config.json`，再配置模型。容器会自动初始化其余数据目录，技能通过仓库 `skills` 只读挂载。

在仓库根目录执行（当前本机已完成配置）：

```powershell
docker compose --env-file .env.docker.local -f docker/docker-compose.local.yaml up -d --build
# 状态 / 日志 / 停止
docker compose --env-file .env.docker.local -f docker/docker-compose.local.yaml ps
docker compose --env-file .env.docker.local -f docker/docker-compose.local.yaml logs -f --tail=100
docker compose --env-file .env.docker.local -f docker/docker-compose.local.yaml down
```

访问前端 `http://127.0.0.1:2333`，后端健康检查 `http://127.0.0.1:2334/health`。端口仅对本机开放；页面通过 Nginx 同源访问后端。当前本机数据位于 `%USERPROFILE%\NDT Agent Docker`，由原 Windows 数据的数据库一致性副本初始化，沿用已有账号；此后两套数据独立。新安装需初始化管理员。`down` 保留数据，更新代码后重新执行 `up -d --build`。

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

把 `docker/docker-compose.server.yaml` 的 `ports` 中预设地址 `192.168.2.97` 改为本机 IP，或使用 `"0.0.0.0:${PORT:-2026}:2026"`。容器内网地址由 Compose 设置为 `http://gateway:8001`，无需把 Windows 的 localhost 地址带入；浏览器 API 地址保持未设置。

```bash
set -a
. ./.env
set +a
bash scripts/server-compose.sh up -d --build
# 日志 / 停止（在同一配置环境下）
bash scripts/server-compose.sh logs -f --tail=100
bash scripts/server-compose.sh down
```

访问 `http://服务器IP:2026`。进入项目后可在“数据分析中心”上传同名 BIN/OAC3、查看双通道原始波形、设置参数、分析并导出结果，也可在项目对话中上传文件并要求分析；两条入口使用同一 Linux SDK worker，结果均保存到当前项目。当前 SDK 只返回总体标量结果，逐条记录的结果接口已预留，页面不会虚构逐条计算值。启动脚本提供仓库绝对路径、生成并持久化内部认证密钥；配置文件与根 `.env` 可写挂载、技能只读挂载，业务数据保留在宿主机目录。管理员在“设置 → 存储目录”保存全局目录后，修改会写入宿主机根 `.env`；重新部署前须迁移旧数据，启动脚本会读取其中的 `AGENT_BASE_HOME` 与 `AGENT_BASE_KNOWLEDGE_ROOT`。普通 NDT 配置启动 Nginx、前端和 Gateway，Kubernetes 沙箱才需要 provisioner。`docker-compose-dev.yaml` 用于容器开发，`docker-compose.yaml` 为通用部署入口；服务器优先使用上述专用脚本。机器授权是否匹配仍以目标服务器上的首个真实任务为准。

### 服务器 Docker Compose（直接启动）

也可直接使用 Docker 命令。Linux 安装 Docker Engine + Compose；Windows 使用 Docker Desktop 的 Linux 容器，并在已启用 Docker 集成的 WSL2 终端执行。容器方式无需在宿主机安装项目的 Python、Node.js 依赖。

先完成上一节的四份配置文件、模型、数据目录和端口设置；WSL2 使用 Linux 路径。首次分别运行两次 `openssl rand -hex 32`，将结果填入根 `.env` 的 `BETTER_AUTH_SECRET` 和 `AGENT_BASE_INTERNAL_AUTH_TOKEN`，后续沿用原值。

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

Gateway 的任务控制和实时流归属当前保存在进程内，因此生产 Compose 固定使用一个 worker；不要对同一运行数据库启动多个 Gateway 实例。首次管理员初始化由数据库事务保证只成功一次；改密和管理员密码重置会原子撤销旧会话，登录时也会核对密码是否已被并发修改。

启用 Kubernetes provisioner 时，另外生成一个随机密钥，在根 `.env` 配置 `PROVISIONER_AUTH_TOKEN`，Gateway 与 provisioner 使用相同值。未配置时服务拒绝启动/调用；`/api/sandboxes` 不再通过 Nginx 公开，只允许内部带 Bearer 服务密钥的请求，`/health` 保持可探测。普通 NDT 部署无需配置此可选密钥。

数据分析中心支持“加载更多数据”访问较早的数据集；提交期间切换数据或版本不会把旧任务结果显示在当前波形旁。`needs_attention` 任务可再次点击“分析数据”发起新任务，原任务保留在历史记录；网络响应丢失时仍复用幂等键。

## 开源协议声明

本项目采用 [MIT License](LICENSE)，基于 DeerFlow 开源框架改造，保留上游版权与许可声明。复制、修改或分发时应保留相应声明；第三方依赖及归档资源遵循各自协议。

## 上下文与记忆改造（2026-10-09）

NDT 接入压缩前可靠原文归档、范围内搜索/固定版本读取、休眠及增量整理。设置 → 记忆与通道可分别控制新增/读取、查看归档失败和整理候选、核对原文并恢复变更前内容。默认先启用影子召回，付费抽取和梦境待验收后开启；记忆不替代测量、标准和审批证据。

实现边界、逐步启用与离线检查见 [实施记录](docs/ndt/memory-context-engineering-implementation-20261009.md)。100个业务样例已建立，真实模型三方案及人工质量验收尚未完成。

对话输入框下方显示当前上下文占用进度，输入和生成时更新，压缩后下降；分词不可用时明确标为保守估算。长会话先归档并分批压缩已完成历史，删除只撤销受影响范围，后台按未整理归档与相关记忆处理。实际启动使用 `.env` 的 `AGENT_BASE_CONFIG_PATH`，本机对应配置已同步工程开关；抽取与梦境仍默认关闭。

上下文超限排查：已有服务器安装的挂载配置不会随 Git 拉取或 Docker 重建更新，需要的记忆工程开关仍需单独配置；NDT自动压缩现由账号级开关控制，默认开启。进度条显示配置的输入预算，未知分词时显示保守上界，不能将其视为供应商实测 token 或模型的最大窗口。预览与运行排除检查点的用量和审计数据；摘要在下一次模型调用前检查，关闭时界面明确提示。已启用摘要的预算触发独立于记忆开关，仍保留当前轮、必要回执并检查摘要输入容量。

服务器已有配置可显式执行 `docker exec -i ndt-agent-gateway /app/backend/.venv/bin/python - < scripts/enable_ndt_context.py`，先备份到持久化数据目录的 `config-backups`，再开启摘要、归档和影子召回；保留模型及其他设置，付费后台仍关闭。摘要本身会产生模型调用。随后按原入口重建或重启服务；个人记忆设置保持独立。

压缩开关更新：输入框上下文计数同一行可切换“自动压缩”，默认开启，按账号保存，下一次运行生效；重启及旧配置启用脚本不会覆盖这个个人选择。关闭且占用达到80%时在当前对话提醒，开启或占用回落后消失，不写入模型历史。上下文压缩和后台记忆提取是独立设置，后者仍在“设置 → 记忆与通道”。

上下文预算更新：默认工作窗口272,000 tokens，回复预留8,192、安全余量13,600（5%），可用输入250,208；若模型profile声明更小窗口或更大输出预留，取更小可用额度。NDT按完整系统规则、工具定义与工作消息达到可用输入的80%（默认200,167）触发压缩，不再由旧32,000/50条条件提前触发。召回可能注入的额度提前预留。压缩在下一次模型调用前执行，关闭时仍在80%提示、超限时暂停；字节上界估算保持明确。

服务器挂载的配置需要单独更新。在部署目录拉取源码后，执行 `docker exec -i ndt-agent-gateway /app/backend/.venv/bin/python - --budget-only < scripts/enable_ndt_context.py`，备份原配置并仅更新上下文预算；随后重建Gateway与worker。此选项保留记忆工程及个人压缩开关，不会启用后台模型调用。

会话运行恢复：切换会话或项目后返回，页面重新连接原运行的回答流，恢复回答框及执行过程；状态读取失败自动重试。HTTP 内网部署的阶段授权确认使用兼容的提交编号，失败显示原因并保留原编号重试；授权后继续原运行。

删除会话后立即退出当前会话，不等待缓存刷新。重新打开已删除或不可访问的会话地址时，清除 thread/session 并保留项目与模式，停止对该会话的后台重试；慢删除响应不会跳离后来打开的会话或项目。

网页读取与后台提醒修正：NDT 保留网页读取失败的具体错误，避免把读取服务连接超时误判为页面反爬；已检索到的中国天气网城市天气页面优先直接读取，继续按正文与日期核验天气事实。阶段确认弹窗隐藏工具名称与调用额度，任务进展折叠展示。导航中的“开启后台提醒”由用户申请浏览器通知权限；桌面浏览器页面仍打开但隐藏或失焦时，对当前待确认申请发送一次系统通知，点击返回确认，恢复执行后清除。内网 HTTP 不具备通知所需的安全上下文，须使用浏览器信任的 HTTPS 入口。
