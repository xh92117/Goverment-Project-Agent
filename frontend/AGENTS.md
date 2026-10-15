# NDT Agent 前端开发约束

审批恢复、项目与独立对话、软件工作台及个人设置的补充约束见 [CLAUDE.md](CLAUDE.md)。本文件与该文件共同适用；历史界面说明不能覆盖当前服务端权限和能力。

默认入口是 `/workspace/ndt`。`features/ndt/agentic-shell.tsx` 负责 NDT、知识库、设置页的账号外壳。旧申报组件和 API 位于 `src/legacy/declaration`，仅显式开启 `NEXT_PUBLIC_NDT_LEGACY_ENABLED=true` 后允许进入；旧路由默认重定向 NDT。兼容外壳延迟加载。共享聊天流、消息、上传和导出仍在 `features/chat` 等通用模块，不要再次混入申报提示词或默认 assistant。

## 必须保持

- 软件分析工作台的数据选择分页追加，不能固定截断到前 50 项。异步分析回写需匹配当前数据集 ID/版本，当前结果同样校验归属。`needs_attention` 属于可再次提交的终态；网络响应未知时仍保留原幂等键。
- 每次运行显式传 `agentId: "ndt"`，并绑定当前账号、项目或明确的独立范围、模式。后端校验是最终权限边界，不能只依赖前端隐藏按钮。
- SSE 保留空白和重复文本增量；默认模型由服务端选择。发布新线程 URL 时保持会话组件身份，不能中断活动流。
- 项目、模板、草稿的幂等键在不确定失败重试中保留，成功或输入/范围改变后更新。
- 切换账号/项目/模式时重验历史线程绑定，不展示上一范围数据。回退/首页导航、活动创建流、保存正文和显式模型覆盖保持可用。
- 默认 NDT 模式下知识库和设置也使用 NDT 外壳。实际存储路径与下次启动配置分开显示；六类专家、技能和 MCP 状态以 API 实际结果为准。
- 临时子智能体通过 ndt_action 的 delegate_temporary 显示实际 role 和任务，不能固定显示为编程专家；其状态仍以服务返回为准。能力提示使用实际阻塞原因，不展示开发阶段编号或联调说明。
- 原生软件分析、批准和正式报告状态不能伪造。草稿保存调用 NDT 版本化 API。
- 延续现有 `--c-*` 主题与 Agentic 布局；去除不必要解释字段，保留预填及说明必填原因的内容。除非用户要求，不添加或运行宽/窄屏专用测试。

## 配置与验证

`tests/unit`、Vitest 配置与最小 CI 入口随 Git 分发；浏览器 E2E、Playwright 配置与生成结果仍本地保留。新克隆按 pnpm 锁文件安装，根目录运行 `python scripts/ci_frontend.py` 检查 lint/typecheck/unit；typecheck 先生成 Next 类型。生产构建用 `--build` 显式追加，除非用户要求，不运行宽/窄屏专项测试。

`frontend/.env.example` 是独立运行前端的参考。根启动器使用前端 9527/Gateway 10086；容器端口为 3000/8001。独立 Next 启动只继承根 `.env` 的公开 NDT 开关；显式前端/进程变量优先。不能将模型密钥放进 `NEXT_PUBLIC_*`。

使用 `pnpm typecheck`、`pnpm test` 与 NDT Playwright 项目验证。单元测试覆盖旧模块时显式从 `legacy/declaration` 导入；保留共享协议和 NDT 回归。代码变更同步 README 与 CLAUDE。历史说明在根 `archive/harness/development-guides/frontend/`，不再作为当前目录结构。
