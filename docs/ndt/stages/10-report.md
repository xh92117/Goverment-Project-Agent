# 阶段 10：冲击回波检测数据 UI

## 结论与边界

按当前执行计划 v2.1.1 D11，完成**不依赖检测软件的检测数据界面开发**：
原件上传、显式格式校验、校验版本、原始预览、认证原件/CSV 下载，并保留现有任务查询。
阶段 10 的完整软件分析闭环和全量业务验收仍未通过。

阶段 4 文件验收已通过；阶段 6/9 的软件依赖部分未完成。当前服务端仍返回
`analysis_available=false`、`recipes=[]`、`analysis_ready=false`，尚无可用 Recipe 参数
schema、成功提交/正式结果/ArtifactRef 契约。不猜造算法参数、结果或接口，不引入替代 DSP。
U01/U02/U03b/U04 阻塞真实 Linux worker/.so 与数值/正式图表/报告绑定验收；
正式模板 U06 与容量 U07 等上游门槛仍须关闭。本轮没有进入阶段 11。

| 项目 | 记录 |
| --- | --- |
| 日期 / 环境 | 2026-09-15；Windows、锁定前端依赖、本机 Edge headless、隔离 Gateway |
| 仓库 / 分支 | Goverment-Project-Agent / feature/ndt-stage-0 |
| 基线 | 8400d22540b9347ec927ce3a7c8acfb39e81defc；开始时工作树干净 |
| 实施提交 | 与本报告同批本地提交；用 `git log -1 -- docs/ndt/stages/10-report.md` 定位 |
| 技能 | karpathy-ponytail full、impeccable、code-convergence-review audit/convergence |
| 材料 | 执行计划、阶段 4/6/9 报告、阶段 4/5/6/9 契约、前后端约定、实际 Dataset schema/router/service、现有认证/工作台源码与测试 |
| 测试输入 | 2 条记录 × 8192 点 × 2 通道的确定性合成 BIN/OAC 及其 CSV 交换；不是软件数值 Golden 或工程样本验收 |

## 改动

- `frontend/src/features/ndt/datasets-api.ts`：复用 apiJson 的 Cookie/CSRF；原始字节上传、
  版本校验、列表/历史/预览请求；有界 OAC UTF-8/BOM 与 GB18030 解码。
- `datasets.tsx`：上传幂等重试、50 条分页、显式格式/OAC、乐观版本冲突、历史只读、
  hash/来源详情、认证下载、固定版本/记录/通道的原始电压 SVG。旧参数声明原样保留，
  不将它当作 Recipe schema。波形缩放仅用于画图，不产生权威新数值。
- `workbench.tsx`、`workbench.module.css`：接入分析模式，继承现有颜色与原生键盘控件；
  无新 UI 库。`analysis-list.tsx` 明确显示 needs_attention 为“待人工核查”。
- `tests/unit/ndt-datasets.test.ts`：字节与认证、幂等键、版本/参数、预览固定输入、OAC 边界。
- 浏览器用例：真实 BIN/OAC/CSV/版本/下载/账号流程；替身验证断连重试与迟到响应隔离。
- `scripts/ndt_stage9_smoke.py`：复用既有隔离 runner，增加 `--label stage10` 日志目录。
  前端 README/AGENTS/CLAUDE、NDT 索引与 `contracts/ndt/phase10-datasets-ui.md` 同步。

## 验证

| 检查 | 结果 |
| --- | --- |
| 全前端单元 | PASS：28 文件、105 项 |
| 全前端 lint / typecheck | PASS；初次新增测试的两处冗余类型断言已修正 |
| 生产构建 | PASS：Next production build，包含 `/workspace/ndt` |
| HTTP 替身浏览器 | PASS：4 项，含上传断连同键重试、A→B 后迟到响应不显示、旧四模式/会话替换/退出回归 |
| 真实 Gateway 浏览器 | PASS：同一真实流程覆盖原件 hash 下载、BIN/OAC→CSV 回导、双传感器/记录、两标签页版本冲突、历史数值不变、重新打开持久版本、另一账号拒绝读取/预览/下载、原有草稿/退出行为 |
| 视觉检查 | PASS：检查 intake.png 与 datasets.png；输入、中文标签、来源详情和原始波形无明显重叠，沿用既有暗色工作台 |
| Impeccable detector | PASS：新增数据组件、工作台和样式无发现 |
| Python runner | Ruff check / format PASS |
| 代码图 | 真实仓库 update + status：803 文件、11642 节点、103101 边；暂存新源码后再次更新，查询 useNdtScope/getPreview 调用方并核对父项目卸载清理 |
| 后端全量单元 / 真实 Linux .so | NOT RUN：无后端业务修改；本轮不声称既有后端失败修复或 native 门槛通过 |

首轮真实 UI 因传感器测试定位过于严格超时；随后下载受 `download` 属性与浏览器代理
路径影响而取消。分别修正定位器和附件下载入口，由服务器 Content-Disposition 控制下载，
本报告保留失败原因，不将初次运行记作成功。最终运行日志在
`.tools/ndt-stage0/stage10-real-ui/`（最终真实用例 14.6 秒）；浏览器 trace 由 Playwright 在失败时保存。
真实 UI 的 API 代理只转发到隔离 Gateway，不伪造业务响应；该验证不代表生产反向代理已验收。

复跑（仓库根，PowerShell）：

```powershell
cd frontend
pnpm lint
pnpm typecheck
pnpm test
pnpm build
$env:PLAYWRIGHT_CHANNEL = 'msedge'
pnpm exec playwright test --config=playwright.ndt.config.ts
cd ..
.venv/Scripts/python.exe scripts/ndt_stage9_smoke.py --label stage10
```

仅使用常规浏览器画布；未新增或运行宽屏/窄屏专项测试。浏览器合成波形仅证明
文件界面和追溯行为，不能替代真实 .so、独立数值容差、标定或工程结论验收。
原始样本的 121 份验收证据沿用阶段 4，本轮未重复上传用户原件。

## 收敛与回滚

本轮只新增同一 Dataset 服务的前端消费者，没有第二套解析器、鉴权、队列或算法。
API 文件负责传输；页面内的列表/快照/预览各管理必要的局部状态。查询键含账号与项目，
版本/通道改变后图表只能显示匹配响应；原件/CSV 大文件交给浏览器下载，不放入 React 状态。
未发现需要额外重构的重复业务规则；此结论仅适用本轮改动和已执行测试，不是全仓库健康声明。

回滚：`NEXT_PUBLIC_NDT_DATASET_IMPORT_ENABLED=false` 后重新构建可隐藏新上传入口，
既有数据仍可读取/预览/下载。服务端停收用既有 `NDT_DATASET_IMPORT_ENABLED=false` 并重启。
整体关闭仍可用 `NEXT_PUBLIC_NDT_ENABLED=false`。回退代码不删 Dataset/版本/任务/成果，
没有数据库迁移。仅形成本地提交，不 push、不部署、不对外发送数据。
