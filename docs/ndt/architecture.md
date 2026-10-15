# NDT 阶段 0：模块图与 ADR-0001

当前智能体编排以 [orchestration 契约](../../contracts/ndt/orchestration.md) 和 [HTML 架构说明](agent-architecture.html) 为准。以下为阶段 0 的历史 ADR，不代表当前提示词或工具装配。

现行路径与部署说明（2026-10-08）：仓库根为 `D:/program flies/智能体开发/NDT AGENT`；领域服务位于 `backend/app/ndt`，HTTP 与运行入口位于 `backend/app/gateway`，共用框架位于 `backend/packages/harness/deerflow`。当前服务器固定一个 Gateway worker，并使用独立 Linux 分析 worker；运行控制和实时流仍归属单 Gateway 进程，不支持对同一运行数据库启动多个 Gateway 实例。下方旧路由和部署数量保留阶段 0 的历史背景，不作为当前能力声明。

依据：执行计划 v2.1.0；源码基线 `c2887342d352474a5a8c2009e04501692bb20d0b`。
状态：接受架构边界；真实 native 接口可行性未验证。此文不是后续阶段已实施的声明。

## 阶段 0 的模块与调用关系

```mermaid
flowchart LR
    FE[Next.js src/app + features] --> API[shared/api/client.ts]
    API --> GW[app/gateway/app.py]
    GW --> AUTH[auth_middleware + authz + user_context]
    GW --> PR[routers/projects.py]
    GW --> DR[routers/proposal_drafts.py + docx_export.py]
    GW --> KB[routers/knowledge.py]
    KB --> KNOW[deerflow/knowledge storage + SQLite index]
    GW --> HR[deerflow/runtime RunManager + worker]
    HR --> TOOLS[deerflow/tools + configured tools + MCP]
    GW --> DB[deerflow/persistence engine + repositories]
    GW --> NDT[app/ndt services + /api/ndt router]
    NDT --> NDTDB[NDT application tables]
```

| 责任 | 已核实位置/事实 | 后续复用边界 |
|---|---|---|
| 页面/请求 | `frontend/src/{app,features,shared,styles}`，`shared/api/client.ts` | 保留 Next.js、cookie/CSRF；旧 README 的 core/components 路径不作为新落点 |
| 应用启动 | `backend/app/gateway/app.py` 的 `create_app/lifespan`，`deps.py::langgraph_runtime` | 一个 Gateway；阶段 1 注册 `/api/ndt` 并在已有 engine 后运行仅新增表的 NDT migration |
| 身份 | `auth_middleware.py` 将真实认证用户写入 request.state 和 ContextVar；`authz.py` 控制权限 | 客户端/模型不得指定 owner；后台必须保存可信身份快照，不能假设跨进程继承 ContextVar |
| Project | `routers/projects.py` 的 CRUD 与 `.project.json` 保存 owner_id、type、metadata | 阶段 1 仅提取必要共用 service，旧 API 与新 API 使用同一身份记录；领域服务不调用 Router |
| 草稿/Word | `routers/proposal_drafts.py`、`gateway/docx_export.py` | 复用渲染；现有 Markdown 版本不是 NDT 审签版本 |
| 文件 | `routers/uploads.py/artifacts.py`，thread 的可删除工作目录 | NDT 原件和正式结果必须另有受控不可变存储，不能依赖聊天生命周期 |
| 知识 | `knowledge/storage.py::search_knowledge_index_entries_combined` | 当前用户 private + public；管理员公共库权限不扩张为私有库读取权 |
| 数据库 | `persistence/engine.py`，`config/database_config.py` | 复用 SQLAlchemy/SQLite WAL；单机不默认新增 Redis/Celery/Postgres |
| 任务 | 现有聊天 Run 与知识 build executor 具有各自生命周期 | NDT AnalysisRequest 是单一持久事实来源，不能直接把聊天 Run 当分析任务 |
| 部署 | 阶段 0 基线的 Gateway 为 4 workers；当前 `docker/docker-compose.server.yaml` 固定 1 个 Gateway worker | 当前聊天运行控制与实时流依赖单进程归属；分析任务的数据库条件更新与 attempt 约束不代表 Gateway 已支持多实例 |
| 参考 UI | 仓库外 `../NDT Agentic UI/NDT Agentic UI/ndt-agent-ui/` | 仅页面组织/交互；已核实 mock 认证、Math.random 信号、浏览器 FFT，均不是生产实现来源 |

代码图 status 在本阶段开始时验证为 740 文件、10,957 节点、94,598 边，与基线 commit 一致；图的社区结果用于定位上述边界，再查源码核实。图中测试产生的大量耦合边不是缺陷证明。最终刷新统计见阶段报告；缓存保持 Git 忽略。

## 决策

1. **依赖方向**：`app.ndt` 可使用 Harness 通用设施；Harness 不静态依赖 `app.*`；NDT 服务不依赖 Gateway Router。阶段 1 的 Router 只作 HTTP 适配，调用 NDT service；Harness 仍不知道 NDT ORM。
2. **复用项目与认证**：复用现有 project_id/owner/账号和 public/private/auto 语义。后续添加版本化 metadata，不自动转换科研项目，不新增组织租户或跨账号共享。普通 Project 文件写入不得形成 NDT 权威结果/审签状态的旁路。
3. **不可变对象**：原始 Dataset、结果、Evidence 快照、审签版本独立登记 ID/hash/owner/父对象；下载 URL 仅是访问入口。暂存、校验、发布、关联可恢复；不宣称文件系统和数据库有跨系统原子事务。
4. **单一持久任务**：AnalysisRequest 保存稳定 analysis_id、幂等键、revision 和每次 attempt。同 owner 幂等键约束、数据库认领与结果接纳只维护一份。不另建 MCP 队列。
5. **Linux native 执行**：页面或 Agent → 同一 NDT service → 持久任务 → 独立 Linux worker → 最小适配 → 现有 C++ .so。Gateway 事件循环或线程池均不加载计算库。已有绑定优先；只有实证 C ABI 才声明 ctypes 签名；C++ API 的薄封装待真实头文件评估。
6. **目录与资源隔离**：管理员只读配置库与依赖；任务输入只读、每 attempt 独立工作目录和输出暂存。模型不能提供宿主路径、函数名或任意命令。权限、配额、软件内部线程与 worker 数按 U01/U07 冻结。
7. **native 并发与恢复**：未证明可重入前每计算进程串行。取消须证明 native 已停止；lease 过期不代表进程停止；attempt/revision 拒绝迟到结果，未知状态进入 needs_attention。崩溃/超时/截断输出均不得伪报成功，真实数值和进程故障分层验收。
8. **本人审核**：创建者可本人复核、批准、定稿；Agent 只能产生草稿与 findings。版本/content_hash/人类身份/审计绑定，修改后重审，旧 final 不变。技术检查不会自动批准。

## 接入门槛与影响

U02 已由用户确认为材料暂未提供。当前无法判断 ABI、依赖、使用条件、无 GUI 执行或数值可行性；不创建 native 函数、模拟软件成果或猜测波速/采样率。阶段 5 必须关闭 U01–U04 对应条件；详见 [材料调查](materials.md)。MCP 对外接入、跨主机计算、GUI 自动化、自研算法均不由本 ADR 自动授权。

## 阶段 1 落地补充

- Legacy Project 的 owner-scoped `.project.json` 是唯一项目身份记录。`app.gateway.project_store` 是它的中性复用层；旧 Project Router 与 NDT service 都调用它，NDT 不反向导入 Router。
- NDT `metadata`、draft status/revision、不可变 DeliverableVersion、Dataset/Analysis/Artifact/Evidence 引用与 owner-scoped idempotency 记录位于 `app.ndt.models.NdtBase` 的独立 application schema。迁移在数据库级锁内只扩展缺失表，写 revision 前校验现有同名表的列、主键、复合外键、唯一约束和索引；不扫描、转换或删除旧 `.project.json`。
- `/api/ndt` 的写入都要求 `Idempotency-Key`；Project/Deliverable 编辑还要求 `expected_version`。纯 SQL 资源写入与幂等响应同事务提交；Project 身份文件用同目录原子替换，项目更新先持有数据库写锁再改身份文件，提交中断后可用原请求安全重试。跨 owner/project 的复合外键和 owner 过滤共同阻止错误关联。管理员身份不自动获得其他用户私有 NDT 对象读取权。
- Legacy Project API 对历史项目保持原行为，但不能创建保留的 NDT 类型，并拒绝对 NDT Project 的 generic PATCH/DELETE。普通文件和原有草稿不承载 NDT 权威 metadata、状态、内容版本或审签记录。

阶段 1 没有启动 native 库、Dataset import、Analysis worker、审批/定稿或前端工作台；这些仍遵循原计划后续阶段与 U02 等材料门槛。

## 阶段 2 落地补充

- `app.ndt.kb` 持有标准枚举、来源/状态/许可校验与确定性条款切分；产物仍为已有 `KnowledgeIndexEntry`，领域数据在 `metadata.ndt` 中，Harness 不导入 NDT。
- `deerflow.knowledge.generations` 复用已有 SQLite/Feature Hash，封存 JSON、SQLite、源页、条款与质量记录，再通过一个 SQLite catalog 事务修改活动指针。reader 固定一个 generation；readonly SQLite 查询不能写 journal/schema。没有为标准重建独立向量数据库或模型链。
- 标准采用专用的 owner-scoped `users/{owner}/ndt/standards` 与公共 `ndt_public/standards`。ProjectStore 拒绝与这些保留目录及其祖先/子目录重叠的自定义根，防止旧文件 API 绕过许可。普通项目和旧 Knowledge 继续使用原存储。
- 所有构建只使用本地 embedding。标准许可在每次读取时按用途重验；新增 generation 时也不能复制全文保存许可已撤销的条款。索引回滚不会回滚许可限制。
- 源 hash 标识 `ndt-pages-v1` 规范页快照，未知页码/标准状态保持 unknown；未接收的 PDF 原件、标准状态核验和专家业务验收不被合成测试替代。标准号/edition 的 ID 必须与 generation、source_sha256 合用才是完整证据来源。
- 本阶段为小规模、单服务器资料使用完整快照复制及读取前 hash 校验，成本随资料量和保留 generation 增长；U07 容量目标确认后再评估共享不可变源对象和有验证依据的缓存。不得擅自清理历史引用。
- 现有通用 JSON 和 SQLite 过滤共用精确匹配函数；SQLite 在候选数量截断前应用 metadata 条件，保留 null、对象和数组的旧语义。

阶段 2 不实现阶段 3 Evidence Pack/排序，也不注册阶段 7 NDT Agent 工具。端点、故障状态、许可与回滚见 [阶段 2 契约](../../contracts/ndt/phase2-standards.md)。

## 阶段 3 增量：授权检索与不可变引用

`ndt_standards` Router → `app.ndt.kb.retrieval` → `StandardsService` 固定授权根/generation → metadata/许可/状态筛选 → 通用 SQLite allowed_index_ids 候选约束 → 既有词法/Feature Hash → 再验许可 → Evidence Pack。Harness 不导入应用层；原 Knowledge API 未改为 NDT 路由。

EvidenceRef 指向已有 generation 内的来源与条款 hash，不新建证据正文存储。当前状态放在现有 catalog policies 的 status 命名空间，与许可和发布共用 revision 事务；读取把原始 metadata 和 current_status 分开，不重写旧报告依据。排序开关只是当前候选的顺序选择，不构建远程 reranker。

合成与真实 Golden 分开；结构化 answer 包含来源事实、空的工程解释区、请求适用条件与不确定性。Agent 注册/工程生成仍按后续阶段实施。字段、错误和固定指标见 [阶段 3 契约](../../contracts/ndt/phase3-retrieval.md)。
