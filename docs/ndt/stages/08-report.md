# 阶段 8 启动 候选成果与本人草稿复核

## 结论与前提

用户要求按当前 v2.1.0 开始阶段 8；仓库计划已为 v2.1.1，延续 v2.1.0 并按
D11 后置检测软件。用户明确答复“先按计划章节制作候选模板，保留待确认项”。

本轮实现可独立验证的候选方案/报告、草稿版本复用、本人复核记录、并发保护、
Markdown/DOCX 草稿导出及批准/定稿门禁。**阶段 8 未整体验收通过。**
未将候选模板当作 U06 关闭，未将自由文本当作标准依据、软件指标或真实签署。

| 项目 | 记录 |
| --- | --- |
| 日期 / 环境 | 2026-09-15；Windows、仓库锁定 Python 3.12 依赖；临时隔离状态 |
| 仓库 / 分支 | D:/program flies/智能体开发/NDT AGENT/Goverment-Project-Agent；feature/ndt-stage-0 |
| 基线 | ed09f0f29d3b6f1f2b4b28e587d67822b3e9c769；初始工作树干净 |
| 实施提交 | 本报告同批次本地提交；git log -1 -- docs/ndt/stages/08-report.md 定位 |
| 输入 | 当前计划、阶段 3/6/7 报告、材料台账、backend AGENTS/CLAUDE/README、NDT/Word/认证源码与测试 |
| 契约 | ndt-candidate-v1；数据库 ndt-phase-8；contracts/ndt/phase8-drafts.md |
| 外部材料 | 未新增真实标准、分析软件、工程判据、确认模板或舍入规则 |

遵循 karpathy-ponytail full；读取 documents 技能用于 DOCX 逐页验收。
代码图在真实仓库 update + status 确认基线 commit；查询共享编辑函数的两个调用方，
核验 patch 和 create-version 均经过该函数。未新增依赖或前端变更。

## 修改与行为

| 文件 | 原因 |
| --- | --- |
| backend/app/ndt/deliverables.py | 两套候选模板与严格复核请求；现场信息、签署、结果及依据保留待确认 |
| backend/app/ndt/services.py | 复用已有草稿 CRUD，增加候选生成、复核、readiness、指定版本草稿导出；补齐编辑时项目授权重验 |
| backend/app/ndt/repositories.py | 复核/hash/身份/时间及幂等响应同事务；与编辑共享 revision 条件；禁止非 draft 编辑 |
| backend/app/ndt/models.py、migrations.py | expand-only 新增 ndt_deliverable_reviews，复合外键绑定 owner/project/deliverable/version |
| backend/app/gateway/routers/ndt_projects.py | 新增候选、复核、readiness、草稿导出和关闭的 approve/finalize；保持现有路由 |
| backend/app/gateway/docx_export.py | 可选 allow_images=False 禁止 NDT 草稿解析本机/旧证据图片；既有调用默认不变 |
| backend/tests/test_ndt_stage8.py、test_ndt_stage4.py | 行为、权限、篡改、并发、失败及旧 schema 升级测试 |
| scripts/ndt_stage8_smoke.py、ndt_stage4_smoke.py | 复用真实三账号 Cookie/CSRF smoke；导出两份候选 DOCX 做视觉验收 |
| README、backend/README/CLAUDE、docs/ndt、contracts/ndt | 同步当前可用范围和未完成依赖 |

实际落点沿用既有 services.py/ndt_projects.py，未为文件名匹配计划示例而拆分模块。
没有改 Harness、认证来源、旧科研业务、知识 scope、Agent 工具列表或 native 路线。

复核仍为 draft 意见记录；本人身份来自认证上下文，不接受 reviewer/owner 字段。
复核成功 head revision 增一但不创建正文版本；编辑创建新正文版本并使旧意见失去
“当前复核”资格，历史仍可读。复核与编辑竞争同一 revision，至多一个提交。
未认证的复核/批准返回 401；其他 owner（含管理员）对象返回 404。
批准/定稿授权后返回材料门槛 409，不能由开关绕过；NDT Agent 没有相应工具。

导出固定指定正文版本并验证 SHA256，不使用可变 head 标题。正文签署仍是候选
占位，真实复核事件在 readiness 审计记录中，未冒充签章。图像不解析，独立图像
保留可见占位；不读取本机路径、网络或旧 evidence://。Word 构建在 to_thread 中
运行。导出异常不更新状态、版本或内容；没有正式 Export/Artifact 登记的假记录。

## 验证

日志根目录为 Git 忽略的 `.tools/ndt-stage0/`；集合重叠，不累计为覆盖率。

| 检查 | 结果 | 证据 |
| --- | --- | --- |
| 修改前完整后端 | 4489 passed / 63 failed / 24 skipped | stage8-before/pytest.log |
| 修改后完整后端 | 4495 passed / 63 failed / 24 skipped | stage8-after/pytest.log |
| 初次专项 | 49 passed / 1 failed；失败为测试错误使用 TestClient 的异常开关 | stage8-targeted/pytest.log |
| 修正后专项 | 15 passed，含阶段 8 六项及 Word/导出/边界 | stage8-verified/pytest.log |
| 最终认证开启相关回归 | PASS：51 passed；含新增未认证用例 | stage8-final-targeted/pytest.log |
| 真实 Gateway | PASS：候选/复核/重放、批准门禁、MD/DOCX、Cookie/CSRF、跨账号/管理员/匿名拒绝及正常退出 | stage8-http-final/startup.log |
| DOCX 逐页 | PASS：方案 2 页、报告 2 页；四页中文、表格、章节、分页和签署占位检查 | stage8-docx/plan-final、report-final |
| Ruff | 全后端 lint PASS；11 个改动 Python 文件按 backend/ruff.toml 格式检查 PASS；原有 41 个格式文件未增加 | stage8-before、stage8-after、stage8-final-targeted、本轮命令 |
| 基线逐项比较 | 原有 63 个失败节点完全相同；新增失败 0，新增格式债务 0 | stage8-after/baseline-comparison.json |
| 代码图 | update + status：786 文件、11552 节点、101443 边；基线 commit 上含本轮暂存源码 | 本轮工具输出 |

完整后端运行后收尾增加了缺少真实身份返回 401 的用例、显式版本行 owner 范围，
由最终 51 项专项复验覆盖；完整套件原计数保持 4495，不将后补用例折算成完整运行。
初次专项的测试错误已修正：TestClient 默认会重新抛出服务端异常，使用 raises
验证实际导出异常并断言草稿未变。完整后端仍有既有失败，不能宣称全仓库全绿。
根目录脚本格式检查使用已有 backend/ruff.toml；根目录默认配置与既有脚本不同，
未为默认配置而重排旧 smoke 全文件。候选文件 hash 和视觉结论另存
stage8-docx/visual-review.json。

初次 Word 渲染器未在 PATH 找到 soffice；确认本机已有 LibreOffice 后只为当前
渲染进程补 PATH，使用工作区依赖 Python 和 documents/render_docx.py 成功生成
PNG/PDF。第一次逐页检查发现 hash 标签被两端对齐拉开，改为独立段落后重新
经真实 HTTP 导出并检查四页，无文字裁切、乱码或表格越界。检查只覆盖候选稿，
没有真实图表或签章，也未声称满足未提供的 U06 模板。

```powershell
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage8-before
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage8-after
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage8-final-targeted --auth true --tests tests/test_ndt_stage8.py tests/test_ndt_stage1.py tests/test_ndt_stage4.py tests/test_ndt_stage7.py tests/test_docx_evidence_images.py tests/test_exports_router.py tests/test_harness_boundary.py
.venv/Scripts/python.exe scripts/ndt_baseline.py ndt-startup --label stage8-http-final
```

## 尚未完成与回滚

正式权威数值字段绑定、单位/舍入、标准状态/许可变化重验、授权结果图片、正式
Export 记录及批准/定稿状态机未完成。U04/U05/U06 与阶段 5–7 实测材料未关闭，
不可把本轮候选稿验收当成正式工程报告验收。现有自由文本不会被自动判断为
受证据支持；未编造标准、软件结果或合格结论。未进入阶段 9，不运行前端专项。

代码复核确认新增表仅承载有消费者的复核记录；复用现有幂等和版本，不增加新
队列、框架或文档引擎。旧 Word 默认行为有回归。数据库行范围含 owner/project；
稿件不能通过通用路径读取其他账号图片。图记录用于定位，不代替运行验证。

回滚本轮提交停用新增入口，保留新表、复核、已有版本和原始数据。不要删除
审核记录、降级或覆盖 final 内容；本轮自身未生成 final。已有候选正文仍可由
阶段 1 API 读取；只读草稿导出若需在应用回滚后继续提供，应保留本轮导出入口。
本轮只形成本地提交，不 push、不部署、不对外发送报告。
