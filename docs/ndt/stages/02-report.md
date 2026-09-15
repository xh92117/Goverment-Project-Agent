# 阶段 2 报告：标准元数据、条款摄取与安全发布

## 结论

阶段 2 的软件实现与合成资料验证已完成，最终完整后端为 **4408 passed / 63 failed / 24 skipped**；63 个失败和 41 个格式债务与阶段 1 完全一致。**真实标准业务门禁未关闭：U05 授权资料、状态来源和专家标注仍缺失。** 不自动进入阶段 3。

本阶段交付标准元数据/许可、条款与页码定位、表图附录关联、不可变 generation、质量门禁、原子发布/回滚和知识库管理入口。未新增依赖、native 适配、Evidence Pack、NDT Agent、审批或四模式 UI。

## 版本与输入

| 项目 | 记录 |
|---|---|
| 执行计划 | `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md` v2.1.0，阶段 2 |
| 分支 | `feature/ndt-stage-0` |
| 阶段基线 | `9f5926313b79` — `docs(ndt): close stage 1 gate`；工作树干净 |
| 实施 commit | `673cda257d31` — `feat(ndt): implement stage 2 standards ingestion and safe publication` |
| 契约 | `contracts/ndt/phase2-standards.md`；不改变阶段 1 schema_version |
| 测试语料 | `test_ndt_stage2.py` 中 SYNTHETIC-IE；浏览器使用 SYNTHETIC-UI，均非工程依据 |
| U01–U07 | 沿用材料台账；U05 未关闭；U01–U04/U06/U07 未因本阶段软件测试关闭 |
| 环境 | Windows x64，已有锁定 Python/Node/pnpm 依赖；独立临时配置、数据库与资料目录 |

实际读取计划、上一阶段报告、材料台账、架构/契约，适用 `backend/AGENTS.md`、`backend/CLAUDE.md`、`frontend/AGENTS.md` 和 README，以及 Knowledge schemas/storage/content_store/generator/semantic_chunking/sqlite_index/quality/build_jobs、相关 Router/工具与测试。以代码图缩小调用范围，再用源码和运行结果验证。

## 实施与契约变化

| 范围 | 修改与原因 |
|---|---|
| `app/ndt/kb/{schemas,service}.py` | 应用层拥有冲击回波标准枚举、状态来源、许可、页快照 hash、条款切分、同名消歧、表图/附录关系、历史版本与当前许可复核 |
| `knowledge/generations.py` | 通用不可变快照构建，JSON/SQLite/源页/条款/质量文件封存；catalog 单指针事务发布、revision、幂等、失败/incomplete 记录和回滚 |
| `knowledge/sqlite_index.py` | 复用已有索引/本地 Feature Hash；增加 local_only 和 readonly，显式关闭 SQLite 连接；metadata 过滤在候选截断之前执行 |
| `knowledge/schemas.py`、`storage.py` | JSON/SQLite 共用同一精确 metadata 匹配，保留 null、对象、数组和数值的旧语义；旧存储格式及业务流程不改 |
| `routers/ndt_standards.py`、`app.py` | 注册构建、版本目录、条款、许可修订、激活/回滚与按许可导出条款 JSON 的接口；HTTP 同步工作卸载到线程 |
| `gateway/project_store.py` | 自定义 Project 根不得覆盖 NDT 保留目录或其祖先/子目录，关闭旧文件 API 的许可旁路 |
| `features/ndt/standards-*`、Knowledge page | 必要元数据/许可/文本入口、构建结果、版本核对和激活；scope 切换重建组件，沿用 cookie/CSRF；局部 CSS 使用现有工作台主题变量 |
| 后端/前端测试、`scripts/ndt_baseline.py` | 合成故障、权限、并发、过滤兼容与 API client 回归；真实 startup 增加未认证 Standards=401 检查 |
| README/CLAUDE/AGENTS/契约/架构/本报告 | 同步路径、兼容边界、接口、已验证范围、材料与回滚说明 |

来源 hash 标识经校验后的 `ndt-pages-v1` 规范 JSON 页列表，不冒充尚未提供的 PDF/Word 原件 hash。入口接受已提取文本和可选真实页码；UI 粘贴文本记为 unknown。无可靠编号正文保留为 preamble，不套用科研章节标签。表格正文和图标题/关联被保留，本阶段不提取独立图片资产。

standard_id 标识标准号/edition，完整不可变引用必须带 generation 和 source_sha256。新增版本可以基于上一 generation 保留历史资料与 replaces；不提供 base_generation 则构建完整替换快照，历史 generation 仍保留。

## 权限、发布与恢复

- 身份来自服务端上下文，拒绝请求内 owner。两个普通身份和一个管理员覆盖 private/public 对象矩阵；管理员不能读取他人 private 标准，public 写入仍需管理员。
- 全文保存许可缺失时带正文导入在写盘前拒绝；允许只登记元数据。display/snippets/export/external_model 分别校验，片段受字数限制；所有构建始终本地执行，不调用远程模型或 embedding。
- 许可变更对所有历史 generation 生效；回滚不能恢复被撤销的许可。基于旧快照构建时也不能复制已撤销保存许可的全文。已有档案不自动物理删除，需单独处理保留义务。
- 标准位于 `users/{owner}/ndt/standards` 和 `ndt_public/standards`，不放进可改写的 Knowledge 文件目录、Project files 或 thread outputs。旧 Agent 文件工具、旧 Knowledge 文件读取和 Project 自定义根旁路有拒绝测试。
- `incomplete → ready/failed` 与 `active` 是不同概念。进程退出残留 incomplete，表示未获发布资格；不声称任务续算。失败保留记录，旧 active 不变。
- 质量门禁检查唯一 ID/条款路径、完整正文、JSON/SQLite 对应、SQLite integrity_check 和文件 hash；通过后才可单事务更新 active、revision 和幂等响应。两个真实独立 Python 进程竞争发布，一个成功、另一个冲突。
- reader 只解析一次 generation，后续读取固定目录；只读 SQLite 不修改封存文件。切换时旧快照仍能读取；损坏快照禁止发布或回滚。
- 默认完整复制上一快照，读取前校验文件 hash；这是本阶段的简单实现，成本随资料和 generation 数增加。U07 容量目标及 Linux 实机文件系统验证仍未完成，不声明吞吐或断电持久性指标。

## 验证记录

日志均在 Git 忽略的 `.tools/ndt-stage0/<label>/`；集合有重叠，不相加计算覆盖率。

| 检查 | 结果 | 命令 / 证据 |
|---|---|---|
| 开发前相关基线 | PASS：65 passed | `python scripts/ndt_baseline.py backend --label stage2-before --tests ...` |
| 初次阶段 2 + 旧 Knowledge/Project/边界回归 | PASS：111 passed | `stage2-third/pytest.log` |
| 认证开启相关回归 | PASS：214 passed | `stage2-final-related/pytest.log`；NDT/Knowledge/auth/shared-admin/path 等 |
| 最终 metadata/旧 JSON/SQLite/Agent/导出兼容 | PASS：134 passed | `stage2-final-compatibility/pytest.log`；含 null、对象键序、列表匹配和截断前过滤 |
| Project 认证组合 | 43 passed / 8 既有 failed | `stage2-final-auth/pytest.log`；8 个 node 与 stage1-auth 完全一致，`failure-comparison.json` |
| 最终完整后端 | 4408 passed / 63 既有 failed / 24 skipped；无新增失败 | `stage2-final-full/pytest.log`；`comparison.json` 与阶段 1 逐项比对；包含 10 项阶段 2 测试全部通过 |
| Ruff lint | PASS | `stage2-final-full/ruff-check.log`；新增行长问题已修复 |
| 全库 Ruff format | 41 个既有文件未通过 | 保留原 storage.py 格式债务，无无关格式清理；与阶段 1 逐文件比较 |
| 前端 lint/typecheck/test/build | PASS：26 文件、92 测试；生产构建通过 | `python scripts/ndt_baseline.py frontend --label stage2-frontend-final` |
| 真实 Gateway startup | PASS：health/setup 200、Project/Standards 未认证 401、SQLite 建库和正常关闭 | `stage2-final-startup/startup.log` |
| 浏览器真实流程 | PASS：录入合成标准→构建 ready→核对→发布 active；重启仍可见活动版本 | 隔离 Gateway + Next.js production；`.tools/ndt-stage2/browser-smoke.md`；本会话 AX 状态及两轮默认视口视觉检查 |
| Git whitespace | PASS | `git diff --check`、`git diff --cached --check` |
| 代码图 | PASS：763 文件、11275 节点、97744 边；built at `673cda257d31` | `code-review-graph build/status --repo <真实仓库根>`；缓存保持 Git 忽略 |
| U05 真实标准/专家验收 | NOT RUN / BLOCKED | 材料缺失；合成资料不替代真实业务验收 |
| Linux/native/容量/宽窄屏专项 | NOT RUN | 不属于本阶段已验证范围；未增加或运行宽/窄屏专项 |

最终完整基线和阶段专项均不得把既有失败重新标为 PASS。初次检查出现的 SQLite 连接未关闭、Windows 只读 fd fsync 和新增行长问题已修复并复验；旧知识库的通用格式债务不顺手清理。

## 收敛审查

采用 `code-convergence-review` 的 `audit × convergence`。代码图只作为静态线索，HTTP 动态调用和覆盖结论由契约测试及实际 Gateway/browser 行为补充；图中默认差异范围包含上一阶段报告，实际审查以当前 Git diff 为界。

标准发布只有 catalog active 一条权威路径；NDT 和科研 Knowledge 的分块/存储差异由许可与不可变版本需求解释，复用同一 Knowledge 条目和 SQLite/Feature Hash，不构建第二套检索引擎。许可统一在 StandardsService 校验；共享 metadata 匹配和 Project 根校验均在公共函数落实。未发现需要跨阶段重构或新增依赖的阻塞性收敛问题。

## 回滚与后续条件

1. 使用 `/api/ndt/standards/activation`、最新 expected_version 和新的幂等键切回上一 ready generation。
2. 保留 catalog、所有 generation、源页、失败记录及当前许可；不要替换两个活动索引文件，也不要删除旧引用。
3. 代码回退时关闭 Standards Router 和 Knowledge 页面入口，保留数据；不能恢复会暴露受许可资料的旧 Project 目录旁路。
4. 不对历史 Project/旧 JSON/SQLite 做破坏性迁移。覆盖整个用户数据根的旧自定义项目需改用独立目录；正常独立项目路径不变。

下一阶段需结合本报告和冻结契约；U05 未提供前不能宣布阶段 2 真实入库或阶段 3 问答业务验收达标。本轮不自动跨阶段，不 push，不部署生产。
