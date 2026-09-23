# NDT Agent 后端开发约束

## 当前架构

仓库根是 NDT AGENT。`app/ndt` 拥有编排主智能体、六类固定专家、按需求创建的临时子智能体、项目、数据集、标准证据和成果工作流；`app/gateway` 提供认证、HTTP 与流式运行；`packages/harness/deerflow` 是仍在使用的共享运行框架。应用可依赖框架，框架不能反向导入 `app`。

Gateway 与助手发现默认选择 `ndt`，未指定助手的运行同样需要有效账号、明确的项目或独立范围和会话。其他 agent、旧 `/api/projects` 和 `/api/proposal-drafts` 仅在 `NDT_LEGACY_ENABLED=true` 时可用；旧路由自身也有开关依赖。不得以通用 lead agent 回退绕过 NDT 校验。

`agents/runtime.py` 提供公共配置合并、模型选择和摘要构造；`agents/memory/context.py` 提供共享记忆上下文。NDT 不从旧 `lead_agent` 导入这些函数。内置工具按需导入，知识查询扩展仅在旧业务显式开启时应用。旧申报专家契约（`expert_contract.py` 与 8 类申报专家表）已删除，共用执行器与 `task` 工具不再注入业务专家协议；`NDT_LEGACY_ENABLED=true` 只恢复旧路由、旧技能与知识规则，不恢复专家契约。保留 `deerflow` 导入名是依赖兼容，不代表当前产品叫 DeerFlow。

## 必须保持的业务与安全边界

- 每个 NDT 运行在创建 RunRecord 前验证账号、范围与模式；项目对话还需持久化项目绑定。`NdtAgentThreadRow` 比可变 metadata 更权威；不得把普通线程直接转换成 NDT 线程。
- 数据版本、成果版本、幂等键、标准许可及 generation/clause/hash 引用必须通过领域服务验证。专家开始调用模型与主智能体接受结果时都要重查证据。
- 证据失效时，`NdtScopeMiddleware` 必须同时重置消息/摘要并保存服务端 `ndt_invalidated_actions`；客户端不得写该标记。错误不能被吞掉后继续使用历史结论。
- 主智能体只持有 plan、delegate、delegate_temporary 和澄清工具，不直接执行检索、写作、分析或编程；具体问答也应委派。关闭委派时不回退为主智能体执行。
- 子智能体每次新建消息上下文，不继承主对话、兄弟上下文或项目记忆。固定专家绑定专业技能；临时角色由任务的 role/task 定义，不持久化到角色或技能配置。工具请求须通过服务端白名单，不允许生成的角色扩大权限或继续委派。
- 专家使用有范围限制的 NdtTools，schema 与执行权限同时收窄；`custom_agents` 不能扩大 NDT 权限。质检及临时子智能体的 NDT 工具只读；成果复核、批准和定稿流程已删除，不能由 Agent 恢复。临时子智能体可按任务选用已配置的 web 工具；全局 MCP 工具当前仅管理员可用。沙箱工具仅在已配置 Aio 隔离提供器时开放，不能用 LocalSandboxProvider 获得宿主执行权限。
- 标准专家先查本地授权证据；若用户授权联网，主智能体以 `allow_web=true` 再次委派。可复用首次委派的 `action_id` 作为 `local_check_action_id`；未提供或记录不可用时，服务自动先执行本地标准核验，再为标准专家装配已配置的 web_search/web_fetch。NDT 子任务的 web_fetch 接受本轮 web_search 返回的 URL，以及任务中用户明确给出的公开 URL；底层仍拒绝内网、凭据和敏感查询参数。官网目录可确认编号、名称、版本、状态、日期、发布机关和适用范围，但不能升格为授权条款、限值或合格判定。主智能体仍不直接持有网页工具；全局 MCP 服务器缺少逐用户授权时，只对管理员开放。
- 长草稿/普通资料经 `draft_read`/`materials_read` 分页读取，续页校验 expected_version/expected_hash；不得返回专家无权执行的 read_file 指令代替正文。完整复核须读完 next_offset。
- 主任务停止须等待专家异步工具清理完成；运行仍在清理时不得接受同线程并发执行。专家模型错误/安全终止必须传播失败，成功、失败与取消均结算已知用量。主智能体保留 DanglingToolCallMiddleware 以支持中断后续聊。
- 主运行与子智能体使用不同异步循环，OpenAI 兼容模型的 HTTP 客户端不能跨模型实例共享连接池；模型工厂使用 Timeout 对象避免库的进程缓存，同时保留配置的超时值。
- 项目记忆按账号/项目隔离，缺项目不能回退到通用用户记忆。摘要前记忆刷新及摘要模型同样受证据检查约束。
- DOCX 本地图片必须在已校验 base_dir 内；缺失 base_dir 时拒绝本地图片。证据 URI 保持账号、许可及核验状态检查。
- 线程读取验证所有权；删除时先清事件再清归属。CSRF、Cookie、下载、路径穿越和账号隔离不得因兼容旧业务而放宽。
- `User.email` 是兼容旧 API 的唯一登录账号字段，支持已校验的邮箱或 3–64 位 ASCII 用户名；用户名以字母开头，仅允许字母、数字、点、下划线和连字符，精确匹配。不得通过特殊账号硬编码绕过密码或角色检查；公开注册仍仅创建普通邮箱用户。
- `analysis_available` 与 Recipe 由实际安装检查决定；Windows 电杆仅开放固定程序版本的原始 JSON 结果。不得推断未确认的单位、工程准确率或正式报告批准。

## 配置、数据与归档

多软件目录位于 `configs/ndt-software/*/manifest.json`，`NDT_SOFTWARE_PACKAGES_DIR` 可由管理员替换目录。SDK 安装文件随源码存于 `instrument-sdks/<software_id>/<platform>`，以源码位置解析；`NDT_SOFTWARE_RUNTIME_ROOT` 可显式覆盖根，相对值也以源码根解析。电杆使用 telegraphpole/windows，不回退用户工作区旧安装。账号数据目录只保存任务副本、日志和结果。机器授权 `.lic` 被 Git/Docker 忽略，厂商原件不可被换行归一化修改。

目录读取、SOP 与批量预检由 `app.ndt.software` 提供，预检不会创建分析任务。method_family=elastic_wave 的软件共用 ndt-data-validation；其他方法另编写绑定技能。通用流程留在技能，厂商特有格式/参数/平台/结果字段只在相应版本 SOP 中维护。`software_catalog/software_sop/software_preflight` 为受控只读操作，动作审计固定包/SOP 版本。成对 BIN/OAC3 保存原件和双文件 hash；仅结构校验，不推断采样单位或工程结果。清单或个人技能上传不能自行启用 native 执行。

`app.ndt.analysis` 复用现有任务表提供 submit/result/cancel/retry；`software_runtime` 固定 EXE/DLL hash 和控制台协议。一个 Windows 应用目录/数据库使用一个 worker，独立工作副本受 Job Object、超时与输出阈值约束。取消需确认停止，中断任务不自动重跑，重试保留旧任务。结果先保存校验过的不可变 Artifact，再事务接纳；原始 SDK 字段不得填充尚未验证的标准化 metrics。Dataset 通用 analysis_ready 与按操作预检是不同层级。

根 `config.example.yaml` 是唯一 NDT 安装模板，配置版本 18；`configs` 只保留 NDT 主智能体、SOUL、六类专家、离线基线和普通资料索引示例。`skills/public` 发布七项 NDT 专业/工作流技能及 Agent-Reach 公共搜索技能，实际自定义技能仍可按既有规则加载。

Agent-Reach 替代 ndt-multi-search，绑定标准/政策专家及获配网页工具的临时专家。NDT 的 web_tools 在内存中将旧 simple_web 两项默认工具映射至 agent_reach，显式配置的其他供应商保持原样；旧技能绑定在角色解析时迁移。使用既有 MCP SDK 仅调用 Exa 公共 web_search_exa，Jina 读取失败后只允许官方域名直接抓取；不执行上游 CLI，不授予 Shell，不绕过用户/项目隔离或标准联网授权。工具与审计必须区分 failed、no_results 和可读内容，不能把 HTTP 成功当作事实核验完成。

默认数据根为运行账号的 `~/NDT Agent`。禁止凭磁盘上存在旧目录就回退到 GP Agent 或源码内运行目录。`GP_AGENT_HOME`、`GOVERNMENT_PROJECT_*` 只允许在 `NDT_LEGACY_PATHS_ENABLED=true` 的显式迁移中使用；常规配置用 NDT 变量。框架 `AGENT_BASE_*` 是当前有效变量，`DEER_FLOW_*` 仅为旧调用方读取兼容。

旧业务模板、技能和演示脚本在根 `archive/`，不进入镜像，也不自动恢复。上游配置参考在 `docs/reference/harness/configs`，不是安装模板。历史资料不能覆盖账号自定义 SOUL 或当前配置。

本机 `.env`、模型密钥、JWT、数据库和本地备份不能提交。数据迁移使用显式路径、校验副本及可恢复清单。`ProjectStore` 仍是 NDT 共用存储；默认类型是中性的 `project`，NDT 服务显式指定领域类型。

## 开发与验证

按项目分发要求，测试目录、验收脚本、离线测试配置和测试结果仅在本地保留，由 Git 忽略。删除一次性产物时保留最终验收证据及数据回滚清单；新克隆不含测试资料，不能据此声称测试已运行。

Windows 首选根 `start.bat`：Gateway 10086、前端 9527。`ndt-agent.code-workspace` 调试 `backend/debug.py`，走正常 Gateway 认证和项目工作流。容器内 Gateway 8001、前端 3000；`backend/langgraph.json` 注册 `ndt` 图。

本地 Docker 入口为 `docker/docker-compose.local.yaml`，宿主机仅监听 127.0.0.1:2333 / 2334。`.env.docker.local` 保存密钥与独立数据根，不能提交或进入镜像；正在运行的原生服务与 Docker 不共写 SQLite。镜像必须包含 MCP、documents、search 可选依赖和 `configs/ndt.SOUL.example.md`。

Docker 构建将源码 SDK 发行目录复制到 `/app/instrument-sdks`，须保留厂商 `.so` 和说明文件，但排除 `.lic`。当前 Linux 镜像不能运行 Windows 电杆适配器；不得因 SDK 文件已入镜像就开放分析能力。

根 `.venv` 是唯一开发环境。运行 `scripts/ndt_baseline.py ndt-startup` 验证真实 ASGI/SQLite/CSRF/流式链路；其本地脚本模型不产生付费调用。`backend/tests/conftest.py` 在模块导入前隔离运行根、数据库、知识库、扩展配置和日志，禁用隐式 dotenv；不要把测试用户写进真实账号目录。真实模型测试保持显式 opt-in。

每次代码变更同步相关 README 与本文件。为改变的业务边界运行有意义的回归；不能通过关闭权限校验、删掉失败断言或声称未运行的测试通过来完成任务。关键回归包括 `test_ndt_legacy_cleanup.py`、`test_ndt_config_skills_migration.py`、NDT 阶段测试及认证/路径隔离测试。

旧完整框架开发说明保存在 `archive/harness/development-guides/backend/CLAUDE.md`，仅作历史参考；当前约束以本文件及 NDT contracts 为准。


## 项目与独立对话

左侧项目可展开并新建项目内对话，独立对话单独列出，首页不自动选择项目。主题切换在个人中心下方。明确传 `project_id: ""` 表示独立对话（通用/问答/方案/分析/报告模式），共享主智能体 SOUL 与编排规则；具体工作委派临时子智能体，可按任务使用已配置外部工具，但不加载项目工具、固定项目专家或共享记忆。省略范围仍拒绝；已有对话不可改变所属范围。项目数据及成果操作仍要求真实项目及持久化绑定。


## 工作台操作与个人设置

新建对话先选择可选项目，再进入空白通用对话；所有模式可在独立对话中进行文本交流，真实项目数据和成果操作仍需项目范围。侧栏项目与对话支持重命名、删除，项目/成果删除采用账号隔离的 `ndt_deleted_resources` 墓碑，保留原始版本与审计。删除项目后领域接口不可继续访问，删除会话先停止运行。回复头部提供重新生成与单一保存入口；成果全文弹窗使用共享 Markdown 渲染和版本校验保存。数据分析中心及成果中心随侧栏项目联动。个人存储接口只显示当前账号工作区与私有知识库。长期记忆开关存储在账号 `memory-preferences.json`，不修改共享配置，队列与项目更新器重查个人开关。公共普通资料沿用管理员限制；公共标准允许已认证账号按许可读取、检索和下载，写入仍限管理员。普通账号的私有知识库只属于本人。

技能设置页移除专家绑定编辑和说明区。新增技能通过 POST /api/skills/personal/upload 上传 ZIP、.skill 或 SKILL.md，解压至当前账号 users/<id>/skills/custom；列表合并个人技能并标识 personal。个人上传不修改系统工作流或专家绑定，共享上传接口仍限管理员。

电杆接入包 1.3.1 提供 SetPoleInfo 四参数定义及统一批量输入。参数必须完整、有限且长度关系有效，实际调用程序的 SHA-256 仅在可信签名与真实验收后登记；当前 PARAMETER_RUNNER_SHA256=None 阻止参数路径，保留原文件 demo 分析。worker 从冻结 request.parameters 取值；参数失败不得忽略或回退。raw-preview 复用项目所有权与双原件校验，按已确认的记录/采样点/通道 float32 LE 布局读指定记录，峰谷分桶上限 2048，不声明未知单位。详见 docs/ndt/telegraphpole-parameters-and-waveform.md。


对话附件通过既有 datasets/raw 或 datasets/pair 接口落入账号和项目存储，运行 context.ndt_dataset_attachments 仅接收最多 100 个唯一数据 ID、版本、原件与配套文件摘要。Gateway 在模型启动前核验项目归属和当前版本，主/子智能体运行前再核验；preflight/submit 限于本轮附件，参数取持久化版本，不能遗漏后静默退回原参数。附件约束仅作用于本轮，报告续问通过 analyses/status/result 读取既有项目结果并使用 draft_create 保存，不重新计算。dataset 摘要提供已保存 parameters，不提供原始文件正文。

DeepSeek 模型工厂在调用方关闭 thinking 且没有专用关闭配置时显式发送 thinking.type=disabled，避免供应商默认开启模式与应用设置不一致，导致委派完成后汇总回复报错；显式 when_thinking_disabled 配置优先。
