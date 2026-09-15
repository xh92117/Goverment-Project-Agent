# 阶段 9：四模式工作台与候选成果中心

## 结论与范围

已完成阶段 9 **现有真实契约可支持的前端开发与验证**，新增 `/workspace/ndt`。
阶段 7/8 未全量通过，U01/U02/U03b/U04/U05/U06 仍未关闭；因此阶段 9 的
全量业务验收仍未通过，不将候选稿、空 Recipe 或测试回答当作首版完整交付。
按执行计划 v2.1.1 D11 继续完成不依赖检测软件的部分，没有进入阶段 10 开发。

| 项目 | 记录 |
| --- | --- |
| 日期 / 环境 | 2026-09-15；Windows、现有锁定前端依赖、Edge headless、隔离真实 Gateway |
| 仓库 / 分支 | Goverment-Project-Agent；feature/ndt-stage-0 |
| 基线 | c245e252d0f50de6fa4dade84abe9913187eafb9；初始工作树干净 |
| 实施提交 | 与本报告同批本地提交；`git log -1 -- docs/ndt/stages/09-report.md` 定位 |
| 读取材料 | 用户 AGENTS、frontend/AGENTS 与 README、当前执行计划、阶段 7/8 报告、阶段 1/6/7/8 契约、实际 Router/service/schema、认证/聊天/工作台源码与现有测试 |
| 技能 | karpathy-ponytail full；impeccable，继承现有工作台视觉体系 |
| 新外部材料 | 无；未配置真实软件或外部模型；无客户数据或生产部署 |

## 修改及行为

- `frontend/src/app/workspace/ndt/page.tsx`、`features/ndt/workbench.tsx`：真实账号入口、
  项目选择/创建、qa/plan/analysis/report 四模式、成果中心；复用知识库、设置、账号菜单。
- `workbench-api.ts`、`hooks.ts`：按现有契约请求，Cookie/CSRF、幂等键、版本、
  owner/project 查询键、AbortSignal、卸载清理。无新后端接口或数据库迁移。
- `conversation.tsx`、`messages.ts`：项目/模式绑定线程、现有 SSE 传输及 MessageList、
  真实工具 trace、历史工具事件、服务端运行查询与停止请求；退出/切换时取消订阅。
  后台已接纳运行按既有 on_disconnect=continue 继续，不将断开网络当成计算取消。
- `deliverables.tsx`：候选方案/报告、列表、正文版本选择、编辑、本人复核、版本 MD/DOCX
  草稿下载。复核使用当前 head revision 与正文 version_id/hash，编辑后重新复核；冲突可见。
  展示服务端 blockers 与历史复核，不生成批准/签章/正式 Export 的假记录。
- `analysis-list.tsx`：分页任务列表、活跃状态轮询、输入/配方/attempt 来源、真实取消请求。
  软件不可用、等待参数、错误/空/加载状态可见；无模拟曲线、结果、进度或重试成功。
- `shared/layout/workspace-shell.tsx`：新增 NDT 导航；NDT 项目和线程不落入旧申报助手入口。
  旧科研项目、知识库、设置和认证路由保留。
- `features/chat/api.ts`：新增可选 agentId，默认仍为旧助手；NDT 显式传 ndt 与项目上下文。
  NDT 工具按返回 state 显示，流结束不合成成功；旧助手的既有默认行为不变。
- `workbench.module.css`：复用 --c-* 工作台 token、原生可聚焦表单和按钮、模式 aria-pressed、
  错误/状态语义；没有引入 AntD/Vite/Zustand 或新依赖。
- 新增单元、替身浏览器与真实 Gateway 浏览器检查；`scripts/ndt_stage9_smoke.py` 使用临时
  应用状态和两个受控子进程，运行后清理。同步 frontend/AGENTS、README 与阶段消费契约。

## 验证与证据

| 检查 | 结果 / 实际边界 |
| --- | --- |
| 原有前端单元基线 | PASS：26 文件 / 92 项 |
| 最终 lint / typecheck | PASS：全前端，无新增抑制规则 |
| 最终单元 | PASS：27 文件 / 101 项，包含 9 项新增契约/状态/历史工具测试 |
| 生产构建 | PASS：Playwright webServer 执行 pnpm build 并启动实际 Next production server，NDT 路由可访问 |
| HTTP 替身 UI | PASS：3 项，四模式、NDT agent/project 请求、候选/复核/版本导出、编辑 revision、A/B 切换、会话替换和退出 |
| 真实 Gateway UI | PASS：1 条完整流程，真实 Cookie/CSRF、SQLite、项目创建、版本编辑/复核、Word 下载、A/B 切换、退出；另一账号读成果 404 |
| 视觉检查 | PASS：查看真实候选成果与分析模式截图；中文、输入、状态、版本、按钮无明显重叠；继承现有暗色主题 |
| 基本可访问性 | 浏览器 Enter 切换模式及 aria-pressed PASS；源码检查原生键盘控件、显式 label、focus-visible、role alert/status；无宽窄屏专项测试，无完整屏幕阅读器认证声明 |
| Impeccable detector | PASS：对新增页面组件和样式返回空发现列表 |
| Python smoke runner | Ruff check / format PASS，使用 backend/ruff.toml；真实运行与退出验证 |
| 代码图 | 在真实根 update + status 核验；查询 streamRun 调用方定位现有 startThreadRun，再读源码/跑旧回归 |
| 完整后端 pytest | NOT RUN：本轮无后端业务修改；不将阶段 8 原有 63 项失败记作解决 |
| Linux .so / 真实模型业务评测 / 正式报告 | NOT RUN：材料门槛未关闭；无数值、工程结论或正式图表验收声明 |

日志：`.tools/ndt-stage0/stage9-final/` 保留初轮全检查，含当时测试 import/order 和新增
历史消息 undefined 类型错误。二者已修复，最终全 lint/typecheck/101 项单元与随后生产
构建通过，见本轮命令输出；不能把初次失败日志改写为 PASS。

真实 UI：`.tools/ndt-stage0/stage9-real-ui/{gateway,frontend,playwright}.log`；
截图 `stage9-real-ui/workbench.png` 和 `stage9-mock-ui.png`。真实浏览器的 API 转发仅
连接到临时 Gateway，不替换业务响应；它不证明生产反向代理部署已验收。
真实用例未调用模型；流式问答行为由替身 UI 与既有聊天单元回归覆盖，真实模型验收保留。

初次浏览器因未安装 Chromium 未执行；下载被远端断开后停止安装，使用本机 Edge。
首次真实用例的保留邮箱后缀被校验拒绝，改用 example.com；随后用例已通过，但 runner
打印 Unicode 日志遇到 Windows GBK 错误，修正 stdout 为 UTF-8 后复跑。均为测试环境修复。

复跑（仓库根先构建前端；Windows PowerShell）：

```powershell
cd frontend
pnpm lint
pnpm typecheck
pnpm test
pnpm build
$env:PLAYWRIGHT_CHANNEL = 'msedge'
pnpm exec playwright test --config=playwright.ndt.config.ts
cd ..
.venv/Scripts/python.exe scripts/ndt_stage9_smoke.py
```

也可安装 Playwright Chromium 后不设置 PLAYWRIGHT_CHANNEL。检查使用一个常规浏览器
画布，不增加或运行宽屏/窄屏专项测试。未通过改变验收阈值或模拟软件数值使测试通过。

## 剩余门槛与回滚

正式结果/图表、正式导出版本登记、批准/定稿依赖阶段 5–8 的真实契约与验收；
首版真实模型问答、标准来源授权和工程正确性仍依赖 U05/U04。阶段 10 的上传→参数→
软件任务→结果图表闭环未实现。当前线程列表最多最近 80 条，分析列表按 50 条分页。

收敛复核：只扩展共享聊天传输和导航；授权仍在原服务，前端没有新 owner 信任来源、
队列、算法或审签状态机。没有数据库或旧业务数据变更。生产构建来自当前前端源码。

回滚：设置 NEXT_PUBLIC_NDT_ENABLED=false 后重新构建可关闭页面/导航，旧工作台保留；
或回退本轮提交。保留所有 NDT 项目、对话、版本和复核数据，不降级或覆盖 final。
本轮仅本地提交，不 push、不部署、不对外发送报告。
