# Windows 基础运行版

日期：2026-09-15。用户确认当前优先在 Windows 上运行智能体，提示词由实施方按需求简化整理；真实标准、检测软件、正式成果与容量验收后补。此报告不将阶段 11/12 标为通过。

## 已接入

- NDT 主提示词 v2 与六类专家短提示词（标准、政策、方案、数据、报告、质量复核）。主 Agent 默认按需委派；简单交流直接回答；全局和单次关闭开关生效。
- 专家复用现有 SubagentExecutor 调度、模型继承、进程并发与超时能力，只接收当前账号/项目的 NDT 工具。通过可选 extra_middlewares 注入证据重验，Harness 无 app 反向依赖。子 Agent 不获得委派回调，嵌套委派在服务层拒绝。
- delegate 使用固定 expert 枚举、限长 task，复用操作表记录专家、状态、耗时及错误。标准引用在子模型调用前及结果接纳前重验许可。异步取消通知原执行器并安排已有清理流程。
- qa/plan/analysis/report 由后端读取并注入当前工作重点。默认首页、登录跳转及 Windows 预热指向 NDT。NDT 侧栏不再开启旧申报对话，聊天标识和流式状态正确，历史工具结果保留专家标签。
- Windows 实例配置从用户指定的旧项目复制模型定义及必要模型密钥；未复制旧业务目录或数据。config.yaml / .env / extensions_config.json 被 Git 忽略。运行数据独立于原项目。

## 本机入口与配置

- UI：http://127.0.0.1:9527/workspace/ndt；Gateway：http://127.0.0.1:10086/health。
- 运行数据：`C:/Users/Administrator/NDT Agent`。SQLite 检查点、运行事件与项目记录持久化。
- 调试账号由真实初始化接口创建，随机密码保存在该目录的 `local-login.json`，不在报告或 Git 中记录密码。
- 已保留一个“本机调试示例（非真实工程）”项目，内含真实专家协作对话。
- 启动：仓库根执行 `start.bat`，或 `.venv/Scripts/python.exe start_web_agent.py --no-open-browser`。
- 可复用配置模板：`configs/ndt.local.example.yaml`。`subagents.max_turns` 实际约束图执行步数（包括中间件），本机设为 64；不是业务容量验收结论。
- 模型默认使用复制配置的第一个逻辑模型。当前实测 DeepSeek 成功；未逐一测试其他模型。

## 验证证据

| 检查 | 结果 |
|---|---|
| 修改前 stage7 / executor / Harness 回归 | 70 passed |
| 本轮 NDT runtime、stage7/8、executor、Harness、owner、auth 回归 | 141 passed；runtime-final/pytest.log |
| 真实调度器专项（假模型） | 9 passed；覆盖专家读取项目、嵌套委派拒绝、身份复核、四模式及全局开关 |
| 前端全部单元测试 | 106 passed / 28 files |
| TypeScript 与改动前端 ESLint | PASS |
| 改动后端及新验证脚本 Ruff check / format | PASS；启动脚本 lint PASS，保留原有两处格式布局 |
| 全后端 Ruff check / format | lint PASS；format 保留 41 个既有文件失败，无新增；未宣称全库全绿 |
| 真实 DeepSeek → 主 Agent → 方案专家 → 当前项目工具 → 主 Agent 汇总 | PASS；运行状态 success；通过实际 Next.js 代理和 Cookie/CSRF |
| Windows Edge 浏览器登录、默认首页、历史会话/专家记录、四模式 | PASS；无 pageerror |
| 服务重启后恢复账号/项目/历史对话，再从浏览器发送真实请求 | PASS；保留 SQLite 数据，真实模型续聊成功 |
| Impeccable 修改界面静态检测 | 无报告项 |

浏览器第二轮断言曾将 Next.js 的空路由播报 alert 当作错误，确认文本为空后改为检查工作台内的错误提示；最终真实浏览器发送、停止忙碌状态、历史专家标签与四模式切换通过。未绕过 API 或用请求拦截替换后端。

真实模型探针：`.venv/Scripts/python.exe scripts/ndt_local_smoke.py`。此命令会调用付费模型并创建示例项目；仅显式执行时运行。SSE 与消息记录位于本机数据目录 local-smoke.*，不提交真实配置与凭据。首次探针因缺少项目元数据、旧登录路径失败，修正为现有 API 契约后通过；专家测试原 16 步预算不能覆盖中间件和三次模型调用，按实际图预算调整为 64 后通过。

## 边界和后续

基础运行可用不等于真实工程检测验收通过。没有接入检测软件时不能产生权威数值或完成正式报告；一般解释、资料清单和草稿框架可正常生成。通用 MCP、宿主命令、自动记忆和旧申报工具不自动加入 NDT 固定工具集；已有标准库通过许可约束检索。草稿保存/本人复核/下载使用成果面板，聊天回复不自动冒充已保存文档。

本轮未改依赖、未做生产部署、未运行宽/窄屏专项测试。未重新执行完整后端 pytest 或生产 build；Windows 使用 Next.js dev + 真实 Gateway 验证。回滚本轮代码不会删除本机账号、项目、会话或检测原件；重启前停止当前任务。
