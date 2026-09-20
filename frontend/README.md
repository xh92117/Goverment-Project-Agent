# NDT Agent Frontend

Next.js 16、React 19、TypeScript 前端。项目根目录为 `NDT AGENT`；统一安装与启动步骤见 [项目 README](../README.md)。

登录页支持管理员用户名或已有邮箱账号；首次管理员初始化也接受用户名。个人注册仍使用邮箱。

测试套件、Vitest/Playwright 配置、验收脚本和原始结果仅保留本地，不随 Git 分发；新克隆需先同步这些资料才能运行测试。当前保留证据见根 `.tools/test-evidence/README.md`。

## 页面与实现位置

数据分析中心在同一界面完成软件选择、同名 BIN/OAC3 上传、逐条原始波形查看、参数设置、分析与结果导出。分析历史默认折叠；运行资格仍由后端预检，提交保留幂等键。实现位于 `features/ndt/software-*` 和 `analysis-*`。

| 路由 | 功能 |
| --- | --- |
| `/setup`、`/login`、`/register` | 管理员初始化、登录和注册 |
| `/workspace/ndt` | 按项目绑定的四模式对话、专家状态和草稿保存 |
| `/workspace/ndt/data` | 数据版本、原件与多通道波形预览；软件目录、批量导入/预检/运行、任务控制与原始结果下载 |
| `/workspace/ndt/deliverables` | 方案/报告草稿、版本、本人复核、MD/DOCX 导出 |
| `/workspace/ndt/profile` | 当前账号与退出 |
| `/workspace/knowledge` | 普通资料与 NDT 标准管理 |
| `/workspace/settings` | 模型、NDT 生效配置、路径、记忆、共享技能和 MCP |

`src/features/ndt` 管理 NDT 页面；`src/features/chat/api.ts` 提供共享流式传输；`src/features/auth` 管理认证；`src/shared` 是 API、主题和兼容布局。旧申报页面仍保留，NDT 历史对话不会进入旧申报会话页。

Windows 电杆 SDK 已通过真实样例运行和生产前端联调；页面只展示实际保存的厂商原始字段，未知单位保留“待确认”。工程准确性与正式报告批准/定稿仍未验收，前端不自行计算或伪造结果。

聊天流支持固定专家委派和按需求创建的临时子智能体，后者展示任务提供的角色与描述。分析页按服务返回的 analysis_available 和 blockers 显示能力状态，不固定写入开发联调文案。

历史消息按持久化序号分页，可加载更早记录；活动运行只增量合并新消息，保留已加载内容。同一专家工具调用显示一次最终状态。草稿保存及本人复核在响应不确定时复用原请求幂等键，成功或输入/范围改变后更新。

## 运行

Windows 首选根目录 `start.bat`，前端端口 9527、Gateway 10086。单独开发时，在本目录执行：

```powershell
pnpm install --frozen-lockfile
pnpm dev --port 9527
```

需要单独覆盖服务地址时参考 [.env.example](.env.example)。浏览器默认走同源 `/api` 代理；SSR/代理地址使用 `AGENT_BASE_INTERNAL_GATEWAY_BASE_URL`。模型密钥不放进 `NEXT_PUBLIC_*`。

Next 会从根 `.env` 补齐未显式设置的两个 `NEXT_PUBLIC_NDT_*` 开关；修改后重启/重新构建。设置 `NEXT_PUBLIC_NDT_ENABLED=false` 恢复旧默认首页。

## 会话与重试约束

- Gateway `messages` 是文本增量，重复字符、空格、换行和文本块必须原样保留；`updates` 用于状态，不重复追加正文。
- 选择框默认“NDT 默认模型”，未手动选择时不发送 `context.model_name`。
- 项目/模式/session 切换会重建会话；thread URL 的切换/清空也重置状态。发布刚创建的 thread ID 必须保留正在进行的流。
- 项目和模板创建在当前页面的不确定失败后保留幂等键；成功或操作内容改变后换键。离开/刷新页面后应先查记录再创建。
- 历史恢复先核对项目、来源、模式；卸载与真正切换时终止旧请求。

## 检查

在本目录执行：

```powershell
pnpm lint
pnpm typecheck
pnpm test
pnpm build
pnpm exec playwright test --config=playwright.ndt.config.ts
```

若已有运行中的前端，设置 `NDT_UI_BASE_URL=http://127.0.0.1:9527` 可让 Mock 浏览器测试复用它。真实 Gateway 测试在根目录执行：

```powershell
.\.venv\Scripts\python.exe scripts/ndt_stage9_smoke.py --label stage11
```

真实烟测使用临时状态和独立端口，要求先生产构建。测试目录分为 `tests/unit`、`tests/e2e`、`tests/e2e-real-backend`。不把合成/离线通过等同真实检测软件或正式业务验收。最新结果见 [修复记录](../docs/ndt/stages/maintenance-2026-09-16.md)。

2026-09-16 配置/技能迁移约束：公共技能只保留 NDT 主工作流和六项专业技能；旧申报与开发技能分别在 legacy/development，显式开关才能加载。专家技能绑定要求存在、启用并保留必要工具。设置页显示实际绑定与生效状态，必需工作流和绑定中的技能不能关闭。共享 streamRun 必须显式指定 agentId；旧业务页面与后端执行默认关闭。普通知识库使用 NDT 分类，图片可保存 location/measurement_points/instrument，仍待人工核验。回归入口：backend/tests/test_ndt_config_skills_migration.py、frontend/tests/e2e/ndt-skills.spec.ts。


遗留优化：默认助手统一为 NDT；旧申报接口与 UI 需要显式兼容开关。旧配置/技能/样例迁出运行目录，共用运行框架保留；详细约束见 CLAUDE.md。调试工作区为 `ndt-agent.code-workspace`。测试运行根在模块导入前隔离。


## 项目与独立对话

左侧项目可展开查看对话，新建入口统一选择所属项目，独立对话单独列出，首页不自动选择项目。主题切换在个人中心下方。运行仍使用 NDT 助手；明确传 `project_id: ""` 表示独立对话（通用/问答/方案/分析/报告模式），提供文本交流及澄清工具，不加载项目工具、专家、外部集成或共享记忆。省略项目范围仍拒绝；已有对话不可改变所属范围。项目数据、方案、分析、报告和证据工作流仍要求真实项目及持久化绑定。


## 工作台操作与个人设置

新建对话先选择可选项目，再进入空白通用对话；所有模式可在独立对话中进行文本交流，真实项目数据和成果操作仍需项目范围。侧栏项目与对话支持重命名、删除，项目/成果删除采用账号隔离的 `ndt_deleted_resources` 墓碑，保留原始版本与审计。删除项目后领域接口不可继续访问，删除会话先停止运行。回复头部提供重新生成与单一保存入口；成果全文弹窗使用共享 Markdown 渲染和版本校验保存。数据分析中心及成果中心随侧栏项目联动。项目对话上传使用原生文件输入，可在分析运行或状态查询期间选文件并保存到当前项目。设置的“记忆与通道”读取通道对象映射；“存储目录”由管理员修改服务器全局目录并保存到 `.env`，当前账号工作区与私有知识库展示实际生效路径。保存目录不会自动迁移数据，迁移并重启后才生效。长期记忆开关存储在账号 `memory-preferences.json`，不修改共享配置，队列与项目更新器重查个人开关。公共普通资料及公共标准的读取、检索、下载和写入均限管理员；普通账号默认私有知识库。

新建对话弹窗的项目选择器使用完整输入框样式，字段与提交按钮间距为 20px。

项目列表仅展示已有对话，新建统一使用全局入口选择项目。导航栏右边缘和产物面板左边缘支持拖动或方向键调整宽度，并保留折叠功能。


技能设置页移除专家绑定编辑和说明区。新增技能通过 POST /api/skills/personal/upload 上传 ZIP、.skill 或 SKILL.md，解压至当前账号 users/<id>/skills/custom；列表合并个人技能并标识 personal。个人上传不修改系统工作流或专家绑定，共享上传接口仍限管理员。

数据分析中心和成果中心提供所属项目选择器，直接更新当前页面 project 参数；无项目时保留选择入口，切换后以项目 ID 重建数据组件并同步侧栏上下文。

数据分析中心以单页呈现数据、波形和结果。电杆原始波形显示所有已确认通道，共用记录选择、幅值刻度与采样点游标；参数弹窗可选择原文件参数或保存自定义参数到数据新版本。每次分析针对当前数据版本，切换数据可分别查看结果。逐条记录结果使用可选的 `record_results` 接口；当前厂商 SDK 只返回总体 JSON，因此逐条行明确标注未返回，不能作为计算值。操作页不显示 SOP，后台和智能体仍使用版本化流程定义。参数原生调用未验收时保持阻塞，原文件分析仍可运行。详见 [参数与波形](../docs/ndt/telegraphpole-parameters-and-waveform.md)。


项目对话的回形针直接上传检测文件并保存到当前项目，不再跳转到数据中心。同批同名 BIN/OAC3 自动成组，其余文件保留为待确认原件；发送时仅带数据 ID、版本和摘要到主智能体，由数据专家选取匹配的已登记 SDK。上传成功后可发送分析请求；失败项可用原幂等键重试或从本条消息移除，移除不删除项目数据。独立对话需先选择项目。工具调用过程只按实际调用 ID 合并，未带 ID 的流式片段不单独显示为持续运行；“等待补充参数”表示工具已返回并等待用户操作。软件操作界面仍可独立使用，报告可引用对话分析保存的同一批结果。
