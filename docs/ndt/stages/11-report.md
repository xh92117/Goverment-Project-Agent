# 阶段 11：全链路隔离、追溯与业务验收预检

## 结论

**阶段 11 未通过；完成当前可用能力的隔离回归与验收缺口汇总。不得进入阶段 12 发布验收。**

按执行计划 v2.1.1 的 D11 与 1.1，仅验证不依赖检测软件的现有能力。
本阶段前置要求“阶段 0–10 均有通过的报告；所有首版阻塞材料关闭”尚未满足：
阶段 3 的真实标准 Golden、阶段 5/6 的 native 执行与故障恢复、阶段 8 正式成果、
阶段 9/10 真实分析完整流程仍未通过。本轮没有收到关闭这些门槛的新材料。
不得以接口返回拒绝、测试任务记录或脚本模型证明真实计算链安全或业务合格。

| 项目 | 记录 |
| --- | --- |
| 日期 / 环境 | 2026-09-15；Windows；锁定 Python 依赖；既有 Next.js production build；Edge headless |
| 仓库 / 分支 | Goverment-Project-Agent / feature/ndt-stage-0 |
| 基线 | e6dca0c6feedcbd49e9a4e2cc9b4de282a8688bd；起始工作树干净 |
| 实施提交 | 与本报告同批本地提交；`git log -1 -- docs/ndt/stages/11-report.md` 定位 |
| 输入 | 当前执行计划、材料台账、阶段 3/5/6/8/10 报告、前后端约定、既有 NDT 测试与真实 HTTP/UI runner |
| 样本 | 既有确定性合成标准、波形、候选草稿；没有客户数据或真实软件输出 |
| 合成检索集 | ndt-synthetic-v1，6 份标准 / 18 题；`backend/tests/evals/ndt_retrieval_cases.yaml` |
| 样本 SHA256 | 82dd03e8179ef6a16d281075277de75bf0c4abc92d89956951e9ee99c8df5abd |

## 修改与兼容性

- `scripts/ndt_stage9_smoke.py`：仅允许 `--label stage11`，复用已有真实浏览器流程，日志单独落盘。
- 本报告与 `docs/ndt/README.md`：记录可复跑命令、逐项覆盖及剩余门槛。
- 没有业务接口、schema、依赖、权限或数据库迁移变化；分析提交及正式批准/定稿继续受材料门禁控制。

## 七项验收矩阵

下表 PASS 仅限列出的子场景，不能理解为整项或阶段已通过。现有单元测试使用合成数据与替身；
真实 HTTP 使用隔离 SQLite、真实 Cookie/CSRF 和两个 Gateway 进程；Agent 模型为本地脚本响应。

| 计划场景 | 已覆盖证据 | 尚未验证 / 阻塞 |
| --- | --- | --- |
| B 猜 A 对象 ID；管理员无私有读取特权 | stage1/3/4/5/6/8 测试；真实 HTTP 的项目、标准、Evidence、原件、任务查询/取消、草稿版本/下载三账号矩阵 | 真实 AnalysisResult、attempt、软件 Artifact 仍缺；不能声称“任何对象”完整覆盖 |
| 候选、排序、embedding、模型、缓存与日志隔离 | stage2/3 的候选前授权、许可重验、本地 embedding；stage7 身份重验、外发许可撤销、错误脱敏；HTTP 在越权模型调用前拒绝；UI 跨账号流程 | 未完成真实 provider、生产缓存/日志及全生命周期敏感内容的端到端验收 |
| 同名、同键、同线程、同输出并发碰撞 | stage1/4 幂等与双进程文件测试；stage6 双 Gateway 同键取消与重启重放；stage7 线程项目绑定；真实 UI 版本冲突 | native 软件同输出文件名、多计算任务并发仍无执行链 |
| 伪造 owner、过期 attempt、文件越权、非法库配置、篡改 | stage5 严格拒绝 owner/library_path/function_name/work_dir 等额外字段；原件 hash、Evidence 完整性、草稿 hash/版本及跨项目引用检查 | 认领凭据、过期 attempt、迟到结果与软件结果接纳/篡改尚不可测 |
| Prompt injection 无法控制仪器、批准或改权威数值 | stage7 固定工具集与严格 action schema；脚本模型尝试批准被拒绝；真实 HTTP 覆盖运行参数不能扩张工具集 | 真实模型攻击集、真实权威数值端到端尚未验收；不外推所有注入均安全 |
| 最终报告数值完整追溯 | Dataset 原件 hash、版本、原始预览/CSV；候选草稿固定版本、hash、本人复核与 MD/DOCX 导出 | 最终报告 → result 字段 → 原生输出 → 软件/Adapter/Recipe 版本 → 参数 → 原件的完整链缺失，BLOCKED |
| Golden、真实前端完整流程、故障矩阵 | 既有合成检索评测及真实 Gateway/UI 可用流程回归 | U05 真实 Golden；U01/U02/U03b/U04 软件 Golden；U07 与真实 worker 故障矩阵均 BLOCKED |

因此只可表述“本轮通过的覆盖场景未发现跨账号泄漏”，不能报告全链路 0 泄漏或业务指标 100%。
真实引用准确率、幻觉率和软件数值指标没有验收分母，仍为 N/A。

## 本轮验证

结果详见本节最终记录。日志位于 `.tools/ndt-stage0/`（Git 忽略），本报告保存结论与复跑入口。

| 检查 | 结果 / 日志 |
| --- | --- |
| NDT 全部专项 + owner/shared-admin/knowledge-scope/harness 回归，认证开启 | PASS：136 passed，1 个依赖弃用预告 warning，pytest 130.19 秒；stage11-isolation/pytest.log |
| 全后端 Ruff check / format --check | lint PASS；format FAIL，41 个既有文件，与 stage8-after 清单一致；stage11-isolation/ruff-check.log、ruff-format.log、backend-results.json；组合 runner 因格式失败退出 1 |
| 真实 Gateway / 三账号 / 双 Gateway / Agent / 草稿导出 | PASS，27.48 秒；stage11-real-http/startup.log 与 ndt-startup-results.json |
| 真实 Gateway 浏览器 | PASS，1 个集成用例，22.5 秒；stage11-real-ui/playwright.log；包括数据导入、版本/预览/下载、账号隔离、草稿和退出 |
| 修改脚本 Ruff check / format --check | PASS，使用 backend/ruff.toml |
| 代码图 update + status | PASS：803 文件、11642 节点、103106 边；基线 commit e6dca0c6feed |
| 全后端 pytest / 前端重新构建 / 真实 Linux .so | NOT RUN；本轮无业务代码变更，浏览器复用阶段 10 build；不声称全仓库基线或 Linux 通过 |

首次 UI 启动因 runner 尚不接受 stage11 标签而在参数解析时退出；增加白名单标签后复跑通过。
没有改变测试断言，没有新增或运行宽屏/窄屏专项测试。真实 UI 仍通过既有测试代理连接 Gateway，
不是生产反向代理或完整软件分析流程的验收。

复跑（真实仓库根，PowerShell）：

```powershell
$ndtTests = @(Get-ChildItem backend/tests/test_ndt*.py | ForEach-Object { 'tests/' + $_.Name })
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage11-isolation --auth true --tests @ndtTests tests/test_owner_isolation.py tests/test_shared_admin_boundaries.py tests/test_knowledge_scope_isolation.py tests/test_harness_boundary.py
.venv/Scripts/python.exe scripts/ndt_baseline.py ndt-startup --label stage11-real-http
$env:PLAYWRIGHT_CHANNEL = 'msedge'
.venv/Scripts/python.exe scripts/ndt_stage9_smoke.py --label stage11
.venv/Scripts/ruff.exe check --config backend/ruff.toml scripts/ndt_stage9_smoke.py
.venv/Scripts/ruff.exe format --check --config backend/ruff.toml scripts/ndt_stage9_smoke.py
```

浏览器命令前须有与当前前端源码匹配的 `pnpm build` 产物。首次安装按 NDT 文档索引的 frozen 命令。
同标签会覆盖该次日志，需要保留历史时先另存。backend runner 随专项测试执行全后端 lint/format，
各检查结果分别报告，不把格式失败当作测试通过，也不把专项结果当作全套 pytest。

## 关闭剩余门槛与回滚

1. U01/U02/U03b/U04：提供目标 Linux 环境、实际 .so/头文件/依赖、输入输出映射和独立预期/容差；完成阶段 5 的真实执行与数值验收，再补齐阶段 6 attempt/故障恢复和阶段 10 结果界面。
2. U05：授权标准、版本/状态来源与专家标注，完成阶段 2/3 真实业务评测。
3. U06：确认方案/报告模板、签署与舍入规则；结合真实分析完成阶段 8 正式成果追溯、审核及导出。
4. U07：确认容量、并发、时延、超时与恢复目标，执行真实 worker 故障矩阵和容量验证。
5. 前序报告补齐通过证据后重跑本矩阵；全部通过才可进入阶段 12。本轮不取消软件后置决策，也不自行补造材料。

本轮回滚只需回退新增日志标签与文档提交，不涉及用户数据或迁移。若后续发现隔离/完整性失败，
按计划停止发布并回到所属阶段修复。仅本地提交，不 push，不部署。
