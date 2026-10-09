# NDT Agent Backend

FastAPI Gateway 与 DeerFlow / Agent Base 智能体运行框架。Windows 运行与统一配置见 [项目 README](../README.md)；架构细则见 [CLAUDE.md](CLAUDE.md)。

## 目录与职责

| 目录 | 职责 |
| --- | --- |
| `app/gateway` | HTTP、Cookie/CSRF 认证、权限、项目与线程运行接口 |
| `app/ndt` | NDT Agent、专家、标准证据、数据集、任务和草稿服务 |
| `packages/harness/deerflow` | 共享模型、工具、记忆、子智能体、持久化与流式运行框架 |
| `tests` | 单元、权限、接口和回归测试 |
| `docs` | 运行框架设计说明 |

应用层可以使用 harness；harness 不反向依赖 `app`。新增业务接口仍需账号、项目、版本和幂等校验。

主智能体和子智能体通过各自的 OpenAI 兼容 HTTP 客户端调用模型，避免不同异步循环复用连接池。编排权限、临时角色和提示词装配见 [当前契约](../contracts/ndt/orchestration.md)。

管理员登录支持邮箱或用户名。用户名为 3–64 位，以英文字母开头，允许字母、数字、下划线、点和连字符，区分大小写。复用唯一的 `email` 存储/API 字段作为登录账号，已有邮箱账号和用户 ID 保持不变；公开个人注册仍要求邮箱，管理员创建仅允许首次初始化或宿主机授权管理。

## 当前能力与边界

多软件接入支持版本化目录、按需 SOP、同名 BIN/OAC3 入库、批量预检及 Windows 电杆 SDK 原始结果执行。页面与专家共用软件和分析领域服务；Gateway 后台 worker 持久排队、逐项计算、处理取消并保存不可变 JSON。接入包位于 `configs/ndt-software`；接口、安装位置与限制见 [软件接入契约](../contracts/ndt/software-integration.md)。

仪器 SDK 随源码存于 `instrument-sdks/<software_id>/<platform>`，电杆按当前操作系统加载对应平台目录，不读取旧用户工作区副本；`NDT_SOFTWARE_RUNTIME_ROOT` 可显式覆盖根目录。只有任务副本、日志及结果写入账号数据目录。软件清单的 method_family 标注检测方法，elastic_wave 软件共用 ndt-data-validation 和各自 SOP，其他方法另编写并绑定技能。当前电杆 Linux 发行包要求 glibc 2.43 与 GLIBCXX_3.4.32，生产 Gateway 使用 Ubuntu 26.04 运行层；服务器 Compose 通过 `NDT_TELEGRAPHPOLE_RUNTIME_HOSTNAME` 固定 SDK 环境主机名（默认 `ndt-sdk-0001`），机器授权必须按该固定环境输出的机器码签发。

Docker 镜像把 SDK 发行文件打包至 `/app/instrument-sdks`，排除机器授权文件。当前镜像为 Linux，Windows 电杆适配器在容器内保持不可执行；打包 Linux 厂商文件不代表已经具备其依赖、授权及执行适配。

已实现项目隔离、标准元数据/许可与固定版本证据、原始文件与波形预览、NDT 主智能体和六类受控专家、候选草稿版本/本人复核/导出。

主智能体仅负责需求分析、计划、委派、澄清和交付，工具 schema 只含编排操作。六类固定专家之外的任务可由 `delegate_temporary` 按用户需求定义临时角色、任务及最少工具。服务端校验工具清单、身份和范围，复用同一执行器、并发限制、取消清理和用量统计。临时定义不写入常驻配置，也不继承完整对话或项目记忆。

主智能体不直接持有 web、MCP 或沙箱工具。临时子智能体可按需选用已配置的外部工具，项目内 NDT 工具只读；代码执行工具仅对 Aio 隔离沙箱开放。LocalSandboxProvider 下可生成代码但不会获得宿主执行权限。SOUL 保存长期原则，实际能力和阻塞原因由运行时提供。

专家读取长草稿和普通资料使用受控分页，续页必须携带首段返回的版本或内容 hash；质检仍只读。停止运行会取消并等待专家异步工具退出，再允许下一轮；专家模型失败不会算作委派成功，用量会汇总到主运行。中断后续聊复用框架的工具消息配对修复。

`analysis_available` 与 Recipe 随安装检查返回。Windows 电杆已支持固定版本的原文件运行和原始字段读取；中断项需人工核查后重试，不能把返回字段视为已验证的工程指标。标准化 metrics 及正式报告批准/定稿仍未开放，不放宽材料、证据或权限门禁。

NDT 会话创建使用顶层 `assistant_id: ndt`，metadata 同时绑定 `source: ndt-workbench`、`project_id`、`ndt_mode`；运行请求携带相同项目与模式。仅在 metadata 中写 assistant_id 的普通线程不能转换为 NDT 线程。

## 启动与配置

首选在根目录运行 `start.bat`。仅启动后端时，可从本目录执行：

```powershell
$env:UV_PROJECT_ENVIRONMENT = "..\.venv"
uv sync --frozen
$env:GATEWAY_ENABLE_LOCAL_AUTH = "true"
$env:AGENT_BASE_STRICT_USER_CONTEXT = "true"
..\.venv\Scripts\python.exe -m uvicorn app.gateway.app:app --host 127.0.0.1 --port 10086
```

根 [config.example.yaml](../config.example.yaml) 是 NDT 统一模板；其他 `configs` 示例按需参考，不自动合并。实际 `config.yaml`、`.env`、`extensions_config.json` 被 Git 忽略。先配置支持工具调用的模型再对话。

本地 Docker 使用根目录的 `docker/docker-compose.local.yaml` 与 `.env.docker.local`，前端 2333、后端 2334；数据挂载到容器 `/data`，与 Windows 原生服务分开。镜像安装 MCP、文档、搜索依赖，并包含 NDT SOUL 与专家模板。启动命令见根 README。

数据默认在运行账号的 `~/NDT Agent/.agent-base`，可用 `NDT_AGENT_HOME` 调整；不会自动回退到 GP Agent 或源码内运行目录。GP 旧变量需要显式迁移开关。NDT 草稿正文与版本位于数据库。详见 [配置与迁移说明](../docs/ndt/configuration.md)。

## 验证

测试套件、验收脚本、离线测试配置和原始结果仅保留本地，已从 Git 追踪中移除；新克隆需先同步这些本地资料才能执行下列测试命令。当前保留证据见根 `.tools/test-evidence/README.md`。

从根目录执行隔离验证，避免读写本机业务数据：

```powershell
.\.venv\Scripts\python.exe scripts/ndt_baseline.py backend --label local-check
.\.venv\Scripts\python.exe scripts/ndt_baseline.py ndt-startup --label local-check
```

基线脚本创建临时数据和空模型配置。阶段 7 烟测使用本地脚本模型，并断言错误会话绑定及跨账号访问被拒绝；它不是付费模型或真实工程准确性评测。知识隔离 fixture 对准实际 `knowledge_root`，密钥生成测试只操作临时目录。

真实模型测试默认跳过，显式设置 `NDT_RUN_LIVE_MODEL_TESTS=1`、`AGENT_BASE_CONFIG_PATH` 后才运行 `tests/test_client_live.py`，可能调用所配置的服务。完整后端套件仍有历史失败，最新分类与数量见 [本轮修复记录](../docs/ndt/stages/maintenance-2026-09-16.md)；不能仅以失败总数变化判断新回归。

`ruff check backend` 和 `ruff format --check backend` 可从根目录运行。新增功能和修复需补充有意义的回归，执行前后全量对比，并更新本说明和 CLAUDE.md。

阶段契约与验收状态见 [NDT 文档索引](../docs/ndt/README.md)。

配置/技能迁移：NDT 专家默认绑定六项专业技能；`roles.py` 保存无 Gateway 依赖的角色契约，配置可冷启动校验。专家绑定由管理员接口校验保存；技能缺失、停用或排除必要工具时拒绝运行。质检专家只读权限在工具执行层校验。普通资料的 NDT 分类和图片字段与标准许可链隔离。旧申报执行及技能默认关闭，详见 [技能与配置说明](../docs/ndt/configuration.md)。


遗留优化：默认助手统一为 NDT；旧申报接口与 UI 需要显式兼容开关。旧配置/技能/样例迁出运行目录，共用运行框架保留；详细约束见 CLAUDE.md。调试工作区为 `ndt-agent.code-workspace`。测试运行根在模块导入前隔离。


## 项目与独立对话

左侧项目可展开并新建项目内对话，独立对话单独列出，首页不自动选择项目。明确传 `project_id: ""` 表示独立对话（通用/问答/方案/分析/报告模式），与项目对话共享 SOUL 和主编排规则，通过临时子智能体完成具体任务；不加载项目工具、固定项目专家或共享记忆。省略范围仍拒绝；已有对话不可改变所属范围。项目数据及成果操作仍要求真实项目及持久化绑定。


## 工作台操作与个人设置

新建对话先选择可选项目，再进入空白通用对话；所有模式可在独立对话中进行文本交流，真实项目数据和成果操作仍需项目范围。侧栏项目与对话支持重命名、删除，项目/成果删除采用账号隔离的 `ndt_deleted_resources` 墓碑，保留原始版本与审计。删除项目后领域接口不可继续访问，删除会话先停止运行。回复头部提供重新生成与单一保存入口；成果全文弹窗使用共享 Markdown 渲染和版本校验保存。数据分析中心及成果中心随侧栏项目联动。个人存储接口只显示当前账号工作区与私有知识库。长期记忆开关存储在账号 `memory-preferences.json`，不修改共享配置，队列与项目更新器重查个人开关。公共普通资料及公共标准的读取、检索、下载和写入均限管理员；普通账号默认私有知识库。

技能设置页移除专家绑定编辑和说明区。新增技能通过 POST /api/skills/personal/upload 上传 ZIP、.skill 或 SKILL.md，解压至当前账号 users/<id>/skills/custom；列表合并个人技能并标识 personal。个人上传不修改系统工作流或专家绑定，共享上传接口仍限管理员。

电杆原始波形与统一参数的接口、SDK 字段映射和当前 Windows 签名阻塞，见 [参数与波形接入](../docs/ndt/telegraphpole-parameters-and-waveform.md)。修改参数路径尚未开放真实执行；既有原文件分析不受影响。


对话附件通过既有 datasets/raw 或 datasets/pair 接口落入账号和项目存储，运行 context.ndt_dataset_attachments 仅接收最多 100 个唯一数据 ID、版本、原件与配套文件摘要。Gateway 在模型启动前核验项目归属和当前版本，主/子智能体运行前再核验；preflight/submit 限于本轮附件，参数取持久化版本，不能遗漏后静默退回原参数。附件约束仅作用于本轮，报告续问通过 analyses/status/result 读取既有项目结果并使用 draft_create 保存，不重新计算。dataset 摘要提供已保存 parameters，不提供原始文件正文。

DeepSeek 模型工厂在调用方关闭 thinking 且没有专用关闭配置时显式发送 thinking.type=disabled，避免供应商默认开启模式与应用设置不一致，导致委派完成后汇总回复报错；显式 when_thinking_disabled 配置优先。

## 上下文工程与范围记忆（2026-10-09）

`app/ndt/memory` 使用现有数据库提供不可变许可原文、outbox/inbox、单调任务序号、版本及来源、替换式检索投影、休眠和增量候选任务。项目按账号/项目隔离，独立对话按账号/父线程隔离；专家只继承授权范围和任务。压缩在归档提交后进行，失败保留原历史；恢复仅接受保存清单中的同 ID、同哈希检查点。memory.v1 工具支持关键词原文搜索及固定版本分页。

`/api/memory/engineering` 提供个人开关、范围/状态、增量整理、索引重建、人工候选处理、补偿回滚和归档恢复；旧总开关也撤销在途代次。默认影子召回，抽取和梦境关闭。关闭新增不影响已有读取授权，本轮开始前只读不新增任务；采用新系统后停用不回退旧更新器双写。删除清理原文/派生/索引，隔离旧 JSON 与本机迁移备份；外部备份清理仍需保留策略。

完整实现与验收限制见 [实施记录](../docs/ndt/memory-context-engineering-implementation-20261009.md)。本机离线测试不证明真实模型业务质量；100例三方案及人工标注待实际运行。

`POST /api/memory/engineering/context` 在账号/项目/线程校验后读取当前检查点并预估系统、工具、消息及草稿输入，不调用供应商、不创建任务、不唤醒记忆。运行以 `custom/context_budget` 事件报告实际请求估算。共享计数器只使用已知模型分词或显式自定义计数，未知模型保留 UTF-8 字节上界；输入容量扣除回复预留和安全余量。

输入压力可覆盖通常的保留消息数，沿同一可靠归档路径每步最多压缩三批旧历史；当前真实用户轮与执行回执不裁剪。`ndt-memory-v2` 仅新增固定批次关联及按日期索引的预留记录，并一次性回填旧账本。梦境从最早未覆盖归档分批处理，后台最多带入30条相关/置顶记忆；领取只读就绪任务和当天预留，默认并发2（`background_concurrency` 1–4），单范围仍由租约串行处理。删除只推进受影响范围 epoch，所属项目内无法区分线程来源的旧 JSON 仍保守隔离。

上下文预算修正：预览/运行统计供应商实际序列化的消息及工具，排除消息 ID、用量和审计元数据；供应商确实回放的协议字段保留计数。`summarization_enabled` 明确报告摘要配置，关闭新记忆模块也不关闭 NDT 输入预算、实时事件及已启用摘要的压力触发。摘要在调用前检查，空闲预览不产生付费压缩；必要当前轮仍超限时保留历史并说明阻塞原因。已有安装的配置需单独更新，Docker 不覆盖挂载 YAML。

压缩开关更新：NDT 的自动压缩按账号默认开启，GET/PATCH /api/memory/engineering/compression 只读写已认证账号 memory-preferences.json 的 summarization_enabled；不改共享 YAML、记忆开关或其他账号。项目与独立主智能体、上下文预览、配置检查均使用同一偏好，修改从下一次运行生效。摘要模型与保留策略来自服务器配置，NDT触发阈值使用完整输入预算的80%；其他智能体保持原配置语义。

上下文预算更新：默认工作窗口272,000 tokens，回复预留8,192、安全余量13,600（5%），可用输入250,208；若模型profile声明更小窗口或更大输出预留，取更小可用额度。NDT按完整系统规则、工具定义与工作消息达到可用输入的80%（默认200,167）触发压缩，不再由旧32,000/50条条件提前触发。召回可能注入的额度提前预留。压缩在下一次模型调用前执行，关闭时仍在80%提示、超限时暂停；字节上界估算保持明确。
