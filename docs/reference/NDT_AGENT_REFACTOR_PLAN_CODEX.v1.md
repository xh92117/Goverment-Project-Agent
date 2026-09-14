# NDT_AGENT_REFACTOR_PLAN_CODEX

> 面向 Codex 的工程结构无损检测智能体改造执行计划

| 项目 | 内容 |
|---|---|
| 目标仓库 | `https://github.com/xh92117/Goverment-Project-Agent.git` |
| 基础架构 | DeerFlow / Agent Base + FastAPI Gateway + Next.js |
| 目标产品 | 工程结构无损检测大模型 / 智能体工作台 |
| 计划版本 | `1.0.0` |
| 编制日期 | `2026-09-14` |
| 建议存放位置 | `docs/NDT_AGENT_REFACTOR_PLAN_CODEX.md` |
| 前端参考附件 | `_reference/ndt-agent-ui/` |
| 执行方式 | 一次只执行一个阶段，测试通过并提交后再进入下一阶段 |

---

## 1. 本文件的用途

本文件不是产品介绍，也不是要求 Codex 一次完成全部改造的宽泛需求。它是针对现有 `Goverment-Project-Agent` 仓库的工程执行契约，用于指导 Codex 在不破坏已有能力的前提下，将“科研项目申报智能体”逐步改造成“工程结构无损检测大模型 / 智能体”。

Codex 必须把以下原则作为最高优先级：

1. **现有仓库代码是事实来源。** 本文件给出的路径和结构是已知基线，但执行前必须重新读取当前代码；代码已经变化时，以当前代码为准，并在不违背目标和安全约束的前提下调整落点。
2. **保留成熟基础设施，增量增加 NDT 领域层。** 不推倒重写 DeerFlow、Gateway、认证、用户隔离、知识库、Artifacts、Export 和现有前端基础设施。
3. **一次只执行一个阶段。** 未完成当前阶段的验证、测试和交付说明，不得进入下一阶段。
4. **标准问题 Retrieval-first，数值问题 Tool-first。** 标准结论必须来自证据；检测数值必须来自确定性计算结果，不能由大模型心算或猜测。
5. **任何最终工程结论都保留人工复核节点。** 智能体可以生成草稿，不能自动代替责任人员签发。

### 1.1 推荐目录布置

将本文件和参考前端放入目标仓库：

```text
Goverment-Project-Agent/
├── docs/
│   └── NDT_AGENT_REFACTOR_PLAN_CODEX.md
├── _reference/
│   └── ndt-agent-ui/
│       ├── package.json
│       └── src/
├── backend/
├── frontend/
├── configs/
├── contracts/
├── skills/
└── ...
```

参考前端只是产品设计和交互参考，不是待整体覆盖到仓库中的新前端工程。

---

## 2. Codex 执行契约

### 2.1 每个阶段开始前必须执行

Codex 在任何修改前必须：

1. 读取仓库根目录及相关子目录中的 `AGENTS.md`、`README*`、贡献指南和本文件。
2. 检查工作树、当前分支和当前提交，识别用户已有修改。
3. 阅读本阶段涉及的真实代码、测试、配置和调用方。
4. 运行与本阶段相关的现有测试，记录修改前基线。
5. 列出本阶段计划修改的文件、拟新增契约、风险和明确不修改的范围。

建议的只读预检命令如下；如果仓库文档规定了其他命令，以仓库文档为准：

```bash
git status --short
git branch --show-current
git rev-parse --verify HEAD
rg --files -g 'AGENTS.md' -g 'README*' -g 'Makefile' -g 'pyproject.toml' -g 'package.json' -g 'pnpm-lock.yaml'
git diff --stat
```

继续检查关键入口：

```bash
sed -n '1,240p' README.md
test -f README_zh.md && sed -n '1,240p' README_zh.md
sed -n '1,260p' backend/app/gateway/app.py
sed -n '1,320p' backend/app/gateway/routers/knowledge.py
sed -n '1,260p' config.example.yaml
sed -n '1,260p' Makefile
```

如果上述路径不存在，不得凭空创建兼容层来掩盖问题；应先使用 `rg --files` 找到真实入口并在阶段报告中说明差异。

### 2.2 每个阶段的允许范围

每次执行只能修改当前阶段需要的最小文件集合。允许：

- 新增 NDT 领域模型、服务、Router、工具、测试和文档；
- 对现有通用模块做向后兼容的扩展；
- 为新能力增加配置项和兼容读取；
- 增加必要的数据库迁移或文件迁移脚本，但必须是可预演、可重复和可审计的；
- 修复当前阶段直接暴露且会阻塞该阶段的缺陷。

未获用户额外授权时，不允许：

- 顺手重构与当前阶段无关的代码；
- 批量格式化整个仓库；
- 升级全部依赖或迁移上游 DeerFlow 大版本；
- 删除旧 API、旧配置、旧数据目录或兼容导入路径；
- 改写用户未提交的既有修改；
- 向远程仓库 `push`；
- 使用破坏性 Git 命令；
- 将真实标准全文、客户资料或原始检测数据写入公开测试夹具。

### 2.3 全项目硬性禁止项

以下约束在所有阶段生效：

1. **禁止批量替换 `deerflow.*`。** 这些名称可能仍是运行时兼容接口、动态 import 路径、配置键或插件入口。
2. **禁止另建一套独立 NDT FastAPI 后端。** NDT Router 应注册到现有 Gateway。
3. **禁止整体替换现有 Next.js 前端。** 参考附件中的 Vite UI 只能迁移信息架构、视觉和交互概念。
4. **禁止复制附件中的 mock 认证。** 不得移植 `admin/admin`、`user/123456` 或仅依赖 `localStorage` 的模拟登录。
5. **禁止把随机模拟信号当生产数据。** 附件中使用 `Math.random()` 的信号只可作为明确标记的 demo fixture。
6. **禁止把浏览器简化 DSP 当权威计算。** 前端 FFT/滤波只可用于交互预览；正式结果必须由后端确定性计算引擎产生。
7. **禁止破坏知识库隔离。** 必须保持 `public` / `private` 语义及“当前用户私有库 + 公共库”的读取规则，不得读取其他用户的私有知识。
8. **禁止先全库向量检索、后做权限过滤。** ACL/tenant/user 过滤必须在候选检索前生效。
9. **禁止让 LLM 直接生成权威检测数值。** 报告数值必须绑定 `AnalysisResult` 和来源追踪。
10. **禁止把过期或来源不明的标准描述成现行强制要求。** 无法确认版本、状态或适用性时必须提示人工核验。
11. **禁止自动将报告从 `draft` 变为 `final`。** 必须保留审核/批准动作和审计记录。
12. **禁止在业务改造中同时完成基础框架大迁移。** DeerFlow 上游版本迁移应作为单独项目。

### 2.4 必须停止并报告的条件

出现以下任一情况时，Codex 应停止当前阶段，不得猜测后继续：

- 存在会被本阶段覆盖的用户未提交修改，且无法安全绕开；
- 当前仓库结构与本计划关键假设明显冲突；
- 修改前的相关基线测试失败，且无法证明失败与本阶段无关；
- 无法确认认证主体、`user_id`、tenant 或知识库 scope 的来源；
- 需要删除、重命名或不可逆迁移现有数据；
- 数据库迁移不能安全回滚或不支持 dry-run；
- 需要真实标准全文、厂家私有格式或校准参数，但材料尚未提供；
- 某个检测算法的物理公式、单位、边界条件或验收误差未被正式定义；
- 前端参考附件缺失，而当前阶段必须依赖附件中的页面细节；
- 关键安全测试出现跨用户泄漏、越权或认证绕过；
- 依赖升级将造成与当前阶段无关的大面积 lockfile 变化。

停止报告必须包含：阻塞事实、已验证证据、影响范围、建议选项，不得用虚构实现绕过阻塞。

### 2.5 每个阶段完成前必须执行

1. 运行新增测试和全部相关现有测试。
2. 检查格式、类型和 lint。
3. 检查 `git diff`，确保没有无关修改、秘密信息、真实客户数据和大文件误入。
4. 更新必要文档和配置示例。
5. 输出阶段报告：修改文件、接口/契约变化、测试命令与结果、未解决风险、下一阶段前提。
6. 创建一个小粒度 commit；commit 失败时报告原因，不得为成功而绕过 hooks。
7. 不执行 `git push`。

推荐 commit 格式：

```text
feat(ndt): establish domain boundary
feat(ndt): add project and deliverable APIs
feat(ndt-kb): add standards metadata
feat(ndt-analysis): add impact echo recipe
test(ndt): add tenant isolation regression
```

---

## 3. 改造目标和非目标

### 3.1 产品目标

目标系统应成为：

> 一个以标准规程和工程证据为约束、以确定性计算工具为数值基础、以大模型负责检索编排、解释、方案生成和报告生成的工程结构无损检测智能工作台。

首要业务能力：

- 标准规程与专业技术问答；
- 检测方案生成、修订、版本管理和导出；
- 原始检测数据上传、校验、分析、可视化和追溯；
- 检测报告生成、技术复核、版本管理和导出；
- 公共知识库与用户私有知识库；
- 项目、数据集、分析结果、图表和成果文件统一管理；
- 可审计的 Agent 计划、工具调用、证据与结果链。

### 3.2 首期 NDT 业务边界

默认面向房屋建筑、桥梁、道路和一般土木工程结构中的混凝土、钢筋、钢结构及相关构件检测。核电、航空、压力容器等强监管专项 NDT 不作为首期默认适用范围，除非另行明确标准、资质、算法和审核要求。

首期优先支持：

- 标准/规程检索与解释；
- 检测方案；
- 冲击回波/弹性波类时域与频域基础分析；
- 超声与 GPR 的开放格式基础 pipeline；
- 检测报告草稿与审核流程；
- CSV、XLSX、JSON+CSV、NPY/NPZ、HDF5 等开放数据格式。

厂家二进制格式、TDMS、MAT、专用 GPR 格式、深度学习成像和全部视觉识别模型应通过后续 Adapter/Recipe/Model 插件扩展，不在首期一次性承诺。

### 3.3 非目标

- 不把现有项目改造成只有聊天框的“NDT 版 ChatGPT”；
- 不用微调模型代替标准事实库；
- 不让 LLM 代替 NumPy/SciPy 等确定性计算；
- 不在首期选定并锁死唯一模型供应商；
- 不在首期强制引入向量数据库；
- 不在首期删除科研申报旧功能和历史数据；
- 不在没有合法授权的情况下抓取、保存或再分发标准全文；
- 不以本系统替代依法承担责任的检测、审核和签发人员。

---

## 4. 现有能力的保留、泛化和新增

执行时必须先通过源码核对以下判断。

### 4.1 必须保留

| 能力 | 处理原则 |
|---|---|
| DeerFlow / Agent Base Runtime | 保留运行时、工具、工作区、Skills 和多智能体机制 |
| FastAPI Gateway | 在同一 Gateway 增加 NDT Router |
| Auth / User Context | 原样保留真实认证和用户上下文 |
| Threads / Runs / Channels | 复用会话、流式执行和运行记录 |
| Uploads / Artifacts | 复用上传和成果文件能力 |
| public/private Knowledge | 保留 scope 和多用户隔离 |
| Knowledge build jobs | 扩展 NDT metadata，不复制知识平台 |
| Knowledge evaluation | 扩展 NDT Golden Set、Recall、MRR 等评测 |
| Models / MCP / Skills | 通过配置增加 NDT 模型角色和工具 |
| Export | 泛化为检测方案、报告和图表导出 |
| Next.js 前端 | 在现有工程中迁移 NDT 页面和组件 |

### 4.2 需要泛化或逐步弃用

| 现有领域能力 | 目标方向 |
|---|---|
| `projects` | 泛化后复用，或由兼容层映射为 NDT Project |
| `proposal_drafts` | 逐步泛化为 `deliverables`，支持方案和报告 |
| 科研申报 Prompts/Skills | 保留兼容，新增独立 NDT Prompts/Skills |
| `GOVERNMENT_PROJECT_*` | 新增 `NDT_*`，保留旧键 fallback |
| 申报业务 UI | 新增 NDT 工作台；确认无消费者后再讨论退役 |

### 4.3 必须新增

```text
NDT Domain
Dataset / Analysis
Standards Metadata and Evidence
Deterministic Compute Recipes
NDT Tools / Subagents / Skills
Report Review and Approval
NDT UX
NDT Golden Tests
```

---

## 5. 目标架构

```mermaid
flowchart TB
    U["检测工程师 / 管理员"] --> UI["Next.js NDT 工作台"]
    UI --> GW["FastAPI Gateway"]

    GW --> AUTH["Auth / Tenant Context"]
    GW --> RT["DeerFlow / Agent Base"]
    GW --> DOMAIN["NDT Domain Services"]
    GW --> KB["Knowledge & Evidence"]
    GW --> EXP["Deliverable / Export"]

    RT --> ORCH["NDT Orchestrator"]
    ORCH --> AGENTS["NDT 专家智能体"]
    AGENTS --> TOOLS["NDT Tools"]

    TOOLS --> KB
    TOOLS --> DOMAIN
    TOOLS --> COMP["确定性计算层"]

    KB --> PUB["公共知识库"]
    KB --> PRI["当前用户私有知识库"]
    COMP --> DATA["Dataset"]
    COMP --> RESULT["AnalysisResult + Provenance"]
    RESULT --> EXP
```

推荐的领域边界：

```text
backend/app/ndt/
├── schemas/
│   ├── project.py
│   ├── dataset.py
│   ├── analysis.py
│   ├── knowledge.py
│   └── deliverable.py
├── services/
│   ├── projects.py
│   ├── datasets.py
│   ├── analysis.py
│   ├── standards.py
│   └── deliverables.py
├── kb/
│   ├── metadata.py
│   ├── filters.py
│   └── facade.py
├── io/
│   ├── importers.py
│   ├── csv_importer.py
│   ├── xlsx_importer.py
│   ├── numpy_importer.py
│   └── hdf5_importer.py
├── processing/
│   ├── base.py
│   ├── preprocess.py
│   ├── spectral.py
│   ├── impact_echo.py
│   ├── ultrasonic.py
│   ├── gpr.py
│   └── provenance.py
└── tools/
```

Gateway 推荐新增：

```text
backend/app/gateway/routers/
├── ndt_projects.py
├── ndt_datasets.py
├── ndt_analysis.py
├── ndt_deliverables.py
└── ndt_standards.py
```

这些是逻辑边界。Codex 必须按照仓库既有命名、依赖注入、Router 注册、存储抽象和测试布局做适配，不得为了与本树形图一致而复制现有基础设施。

---

## 6. 核心领域契约

所有持久化对象必须带有明确所有者/空间、时间、版本和状态；不得只依赖文件路径推断身份。

### 6.1 NDT Project

建议最小字段：

```json
{
  "id": "ndtp_...",
  "owner_user_id": "user_...",
  "tenant_id": null,
  "name": "桥梁桩基低应变检测项目",
  "project_code": "NDT-2026-001",
  "structure_type": "bridge",
  "structure_name": "...",
  "location": "...",
  "client_name": "...",
  "inspection_purpose": "...",
  "ndt_methods": ["low_strain_integrity"],
  "status": "active",
  "created_at": "...",
  "updated_at": "...",
  "schema_version": "1.0.0"
}
```

约束：

- `owner_user_id` 必须从认证上下文获得，不接受客户端越权指定；
- 所有 Project 下游对象读取都必须验证访问权限；
- 业务枚举应集中定义并支持向后兼容，不把中文显示文本作为持久化枚举值。

### 6.2 Dataset

```json
{
  "id": "ndtds_...",
  "project_id": "ndtp_...",
  "owner_user_id": "user_...",
  "name": "P01测点冲击回波数据",
  "method": "impact_echo",
  "source_format": "csv",
  "raw_artifact_id": "artifact_...",
  "raw_sha256": "...",
  "sample_rate_hz": 100000.0,
  "channels": [],
  "units": {},
  "calibration": {},
  "validation_status": "pending",
  "validation_messages": [],
  "created_at": "...",
  "schema_version": "1.0.0"
}
```

约束：

- 原始文件只写入一次或使用不可变版本；
- 先保存原始文件哈希，再解析；
- 采样率、单位、通道、设备、校准来源不得由模型猜测；
- 解析失败必须保留清晰错误，不得静默补齐关键参数。

### 6.3 Analysis Recipe

```json
{
  "recipe_id": "impact_echo.v1",
  "recipe_version": "1.0.0",
  "method": "impact_echo",
  "input_contract": "signal.timeseries.v1",
  "parameter_schema": {},
  "output_contract": "analysis_result.v1",
  "deterministic": true
}
```

Recipe 必须定义：

- 输入类型、必填字段、单位和允许范围；
- 参数默认值及其来源；
- 预处理、计算、质量控制和警告；
- 算法版本与测试夹具；
- 输出指标、图表和 provenance；
- 哪些参数必须由用户或校准记录提供。

### 6.4 AnalysisResult

```json
{
  "analysis_id": "ndta_...",
  "dataset_id": "ndtds_...",
  "project_id": "ndtp_...",
  "owner_user_id": "user_...",
  "algorithm": "impact_echo.v1",
  "algorithm_version": "1.0.0",
  "code_commit": "...",
  "input_sha256": "...",
  "parameters": {},
  "calibration": {},
  "metrics": {},
  "warnings": [],
  "artifacts": [],
  "created_at": "...",
  "status": "succeeded"
}
```

同一份输入、同一算法版本和相同参数必须产生相同数值结果；时间戳、ID 等非计算字段不参与数值一致性判断。

### 6.5 StandardEntry / Clause

```json
{
  "scope": "public",
  "kind": "standard",
  "title": "...",
  "document_code": "...",
  "issuer": "...",
  "standard_level": "national",
  "mandatory": false,
  "publish_date": "...",
  "effective_date": "...",
  "status": "active",
  "supersedes": [],
  "superseded_by": [],
  "region": [],
  "structure_types": ["bridge"],
  "ndt_methods": ["impact_echo"],
  "chapter_path": ["第X章", "第X节"],
  "clause_number": "X.X.X",
  "page_start": 15,
  "page_end": 16,
  "source_type": "official_pdf",
  "source_uri": "...",
  "source_hash_sha256": "...",
  "authority_tier": 4,
  "verification_status": "human_verified",
  "license_policy": "licensed_fulltext"
}
```

约束：

- `status` 至少支持 `active`、`superseded`、`withdrawn`、`unknown`；
- 历史版本不得被删除，应建立替代关系；
- `source_hash_sha256` 用于识别具体版本；
- 标准正文的保存和展示必须遵守授权范围；
- 无法确认状态时不得默认 `active`。

### 6.6 EvidenceRef

```json
{
  "evidence_id": "ev_...",
  "knowledge_item_id": "...",
  "document_code": "...",
  "document_version": "...",
  "clause_number": "...",
  "page_start": 15,
  "page_end": 16,
  "source_hash_sha256": "...",
  "retrieved_at": "...",
  "quote_or_summary": "...",
  "access_scope": "public"
}
```

回答和报告应保存 EvidenceRef，而不是只保存一段无法回溯的自然语言。

### 6.7 Deliverable

```json
{
  "id": "ndtd_...",
  "project_id": "ndtp_...",
  "owner_user_id": "user_...",
  "type": "inspection_report",
  "title": "...",
  "status": "draft",
  "content_version": 1,
  "source_analysis_ids": [],
  "source_evidence_ids": [],
  "review": {
    "status": "not_reviewed",
    "reviewer_user_id": null,
    "findings": []
  },
  "created_at": "...",
  "updated_at": "..."
}
```

状态转换必须显式受控，例如：

```text
draft → under_review → approved → final
                ↘ rejected → draft
```

只有具备权限的人工审核动作才能进入 `approved` / `final`。

---

## 7. 知识库和标准证据层

### 7.1 继续使用现有 Knowledge Service

保留现有接口和能力，例如：

```text
/api/knowledge/search
/api/knowledge/index
/api/knowledge/index/search
/api/knowledge/index/evaluate
/api/knowledge/index/build
/api/knowledge/index/build-jobs
/api/knowledge/index/incremental-update
```

`/api/ndt/standards/search` 是对 Knowledge Service 的 NDT facade，不得复制一套独立索引平台。

### 7.2 Scope 语义

后端统一使用：

```text
public  → 公共知识库
private → 当前用户个人知识库
auto    → 当前用户个人知识库 + 公共知识库
```

禁止把参考前端中的 `system/user` 枚举直接带入后端。UI 可使用中文标签，但发送到后端的值必须与现有契约一致。

### 7.3 公共知识分类

```text
public-knowledge/
├── standards/
├── regulations/
├── policies/
├── qa/
├── plan_templates/
├── report_templates/
├── processing_recipes/
└── reference_cases/
```

目录只用于组织；检索和权限必须依赖结构化 metadata，不能依赖目录名猜测。

### 7.4 条款感知切分

标准文档按以下层级解析：

```text
标准号 → 章 → 节 → 条 → 款 → 项 → 表 → 图 → 附录
```

每个 chunk 至少携带：

```text
document_code
document_version
chapter_path
clause_number
page_start/page_end
effective_date
status
source_hash_sha256
authority_tier
verification_status
license_policy
```

表格、图注和附录应保留与父条款的关系；跨页条款不能因分页而失去上下文。

### 7.5 检索管线

```text
Query normalization
→ ACL / user / tenant pre-filter
→ 标准号、条款号精确匹配
→ 方法、结构类型、地区、日期、状态 metadata filter
→ 词法/BM25 候选
→ 当前 Feature Hash 候选
→ 可选 Embedding 候选
→ Authority / Status boost
→ RRF 或加权融合
→ Reranker
→ Evidence Pack
```

第一阶段必须保留词法与 Feature Hash 路线。只有 Golden Set 证明向量检索带来增益后，才引入 pgvector、Qdrant 或其他方案。

### 7.6 回答规则

标准回答至少区分：

- 标准事实；
- 工程解释；
- 适用条件；
- 限制和不确定性；
- 当前版本状态；
- 引用证据。

建议内部输出契约：

```json
{
  "standard": "...",
  "version": "...",
  "status": "active",
  "clause": "...",
  "evidence": [],
  "interpretation": "...",
  "applicability": "...",
  "limitations": [],
  "confidence": "..."
}
```

`confidence` 仅表示检索与解释置信度，不能代替工程判断。

---

## 8. 确定性计算层

### 8.1 权威链路

```text
原始设备数据
→ SHA256 / immutable raw
→ Importer
→ schema 与质量校验
→ 单位/格式归一化
→ 预处理
→ 确定性算法 Recipe
→ 工程参数与图表
→ AnalysisResult + Provenance
→ LLM 解释
→ 报告引用
```

LLM 只能：

- 识别用户意图；
- 选择已注册 Recipe；
- 询问缺失参数；
- 解释已计算结果；
- 组织报告文字。

LLM 不能：

- 直接读取一长串波形后心算结果；
- 编造采样率、波速、单位或标定参数；
- 修改 `AnalysisResult.metrics`；
- 把 warning 删除后再生成“确定”结论；
- 用自然语言结果覆盖计算输出。

### 8.2 基础依赖

优先使用成熟数值库，按现有依赖管理方式引入：

```text
numpy
scipy
pandas
openpyxl
pyarrow
h5py
```

只增加当前阶段需要的依赖；不得一次性引入全部可选格式和 GPU 依赖。

### 8.3 冲击回波基础 pipeline

```text
raw waveform
→ finite/shape/sample-rate validation
→ detrend / remove DC
→ optional time gate
→ optional band-pass
→ window
→ zero padding
→ rFFT
→ peak detection
→ engineering constraints
→ target metrics
→ warnings/confidence
```

涉及厚度、波速或缺陷深度的公式及修正系数必须由已确认 Recipe 定义，并记录参数来源。没有波速、标定或适用条件时，应返回缺失参数或受限结果，不能代入隐含常数。

### 8.4 必备质量检查

- `sample_rate <= 0`：拒绝；
- 空数组或样本数不足：拒绝；
- NaN/Inf：按 Recipe 拒绝或清晰告警；
- clipping：检测并告警；
- 时间轴不单调或步长异常：拒绝或告警；
- 单位未知：不得静默假定；
- 峰值不唯一、信噪比低或超出工程约束：输出 warning；
- 同一输入/参数/版本重复计算：数值完全一致；
- 原始数据、预处理数据、频谱和指标之间可追溯。

### 8.5 Golden Test 示例

```python
def test_fft_peak_for_one_khz_tone():
    fs = 10_000.0
    n = 10_000
    t = np.arange(n) / fs
    x = np.sin(2 * np.pi * 1000.0 * t)

    result = compute_spectrum(x, fs, window="hann")
    peak_hz = result.frequencies[np.argmax(result.amplitude)]

    assert peak_hz == pytest.approx(1000.0, abs=1.0)
```

Golden 数据必须使用可公开的合成信号、明确授权的数据或脱敏样本，并同时记录期望值、容差和生成方法。

---

## 9. Agent、Skills 和工具设计

### 9.1 专家角色

| 子智能体 | 职责 | 不得执行 |
|---|---|---|
| `ndt-standards-expert` | 标准版本、条款、适用性和证据 | 无证据宣称标准要求 |
| `ndt-policy-expert` | 政策与监管文件检索 | 用非官方来源覆盖官方来源 |
| `ndt-plan-engineer` | 检测方案、测点、流程、质量控制 | 编造标准、资源和现场事实 |
| `ndt-data-analyst` | 数据校验、Recipe 选择、结果解释 | 自行心算权威数值 |
| `ndt-report-writer` | 用项目事实、证据和结果生成报告 | 为填满报告而寻找或虚构新事实 |
| `ndt-quality-reviewer` | 标准、引用、数值和结论一致性复核 | 自动批准最终报告 |

父 Agent 只负责：

```text
意图识别 → 任务拆分 → 专家路由 → 工具调用 → 证据收集 → 冲突处理 → 汇总
```

### 9.2 可审计执行轨迹

不展示或存储模型隐式思维链。只记录：

```text
任务计划
子智能体名称
工具名称与版本
输入对象 ID
标准/证据 ID
Dataset / Analysis ID
状态、耗时、错误
不确定性和人工确认点
```

参考前端中的 `AgentStep { name, status, detail }` 可迁移为该 action trace 的展示模型。

### 9.3 工具契约要求

每个工具必须：

- 使用结构化 JSON Schema 输入/输出；
- 在服务端从认证上下文确定用户；
- 验证项目和资源访问权限；
- 设置超时、大小限制和可观察错误；
- 返回稳定的错误码，不把异常堆栈直接暴露给前端；
- 对写操作支持幂等键或安全重试；
- 对计算操作记录 Recipe、版本、参数和输入哈希；
- 对知识搜索返回 EvidenceRef；
- 有单元测试和越权测试。

建议工具集合：

```text
ndt_project_get
ndt_project_update
ndt_standard_search
ndt_standard_get_clause
ndt_dataset_import
ndt_dataset_validate
ndt_analysis_run
ndt_analysis_get
ndt_deliverable_create_plan
ndt_deliverable_create_report
ndt_deliverable_review
ndt_deliverable_export
```

工具名称和注册方式必须遵守仓库既有 Harness/Tool 约定。

---

## 10. API 设计

推荐的 NDT API：

```text
GET    /api/ndt/projects
POST   /api/ndt/projects
GET    /api/ndt/projects/{id}
PATCH  /api/ndt/projects/{id}

POST   /api/ndt/datasets/import
GET    /api/ndt/datasets/{id}
GET    /api/ndt/datasets/{id}/preview
POST   /api/ndt/datasets/{id}/validate

POST   /api/ndt/analysis
GET    /api/ndt/analysis/{id}
GET    /api/ndt/analysis/{id}/artifacts

POST   /api/ndt/standards/search
GET    /api/ndt/standards/{id}

GET    /api/ndt/deliverables
POST   /api/ndt/deliverables/plans
POST   /api/ndt/deliverables/reports
POST   /api/ndt/deliverables/{id}/review
POST   /api/ndt/deliverables/{id}/export
```

执行要求：

- 复用现有分页、错误响应、认证、依赖注入和 OpenAPI 风格；
- 不复制 `/api/knowledge/*`；
- 所有 `{id}` 查询执行对象级授权；
- 上传接口复用现有 Uploads/Artifacts 能力；
- 长时间分析复用或扩展现有 Runs/Jobs，不阻塞 Web 请求；
- 如果现有任务队列仅为进程内 executor，应记录限制；多实例部署前迁移到可恢复的持久队列；
- 旧 API 保持工作并通过显式 deprecation 逐步迁移。

---

## 11. 前端迁移规则

### 11.1 参考附件中应保留的产品概念

工作台四模式：

```typescript
type WorkbenchMode =
  | "qa"
  | "plan"
  | "analysis"
  | "report";
```

用户显示：

```text
标准/技术问答
检测方案
数据分析
检测报告
```

建议路由：

```text
/workspace/ndt
/workspace/ndt/standards
/workspace/ndt/data
/workspace/ndt/reports
/workspace/knowledge
/workspace/settings
```

### 11.2 页面映射

| 参考附件 | 现有 Next.js 中的目标 |
|---|---|
| `Workbench` | NDT 四模式工作台 |
| `DataReport` | Dataset、Analysis 和图表页面 |
| `Achievements` | Deliverables 成果中心 |
| `Knowledge` | 复用现有知识库页面并增加 NDT metadata |
| `Settings` | 复用现有设置和模型配置 |
| `Profile` | 复用真实账号资料 |
| `Login` | 不迁移 mock 登录，使用现有认证 |

成果中心包含：

```text
检测方案
检测报告
图表
分析结果
导出文件
```

### 11.3 技术迁移要求

- 在现有 Next.js、React、数据请求和会话体系内实现；
- 先建立 API client 与类型契约，再接页面；
- 使用现有认证 token/cookie/session，不新建旁路认证；
- 复用现有设计系统；仅迁移附件中有价值的布局、导航和 ECharts 交互；
- 数据分析图表必须明确区分 preview 与 authoritative result；
- 大数据预览采用抽样/降采样，不将完整大文件序列化到浏览器；
- Agent step 展示 action trace，不显示隐式思维链；
- 所有加载、空状态、错误、取消和重试路径可见；
- 保留可访问性、响应式布局和键盘操作。

### 11.4 禁止移植的附件代码

```text
mock 用户和本地口令
localStorage-only 登录
Math.random() 生产信号
浏览器端简化 DSP 的权威结论
硬编码成功结果
假文件、假 URL、假下载
Vite 工程级配置对 Next.js 的整体覆盖
```

---

## 12. 配置和兼容策略

建议新增：

```text
NDT_WORKSPACE_ROOT
NDT_PROJECTS_ROOT
NDT_DATASETS_ROOT
NDT_DELIVERABLES_ROOT
NDT_LOG_ROOT
```

读取时可暂时保留相应 `GOVERNMENT_PROJECT_*` fallback，并在日志中给出一次性 deprecation 提示。禁止在未提供迁移工具、验证和回滚方案时直接移除旧变量。

模型配置保持供应商中立：

```yaml
models:
  ndt_fast:
    # 按现有模型配置格式填写
  ndt_reasoning:
    # 按现有模型配置格式填写
  ndt_vision:
    # 可选
  ndt_embedding:
    # 可选
```

子智能体只引用逻辑模型名。不得在领域代码中写死某家模型或具体型号。

应用、Prompt、Recipe、知识索引和模板分别版本化：

```text
app_version
prompt_version
recipe_version
knowledge_index_version
template_version
```

---

## 13. 分阶段 Runbook

> 任何一次 Codex 会话只执行下面一个阶段。每个阶段都必须先确认上一阶段 commit 和测试正常。

### 阶段 0：Preflight、基线冻结与领域边界

**目标**

- 完整确认仓库实际结构、开发命令和测试基线；
- 建立 `backend/app/ndt` 领域边界，但不改变现有业务行为；
- 形成架构决策记录和契约测试骨架。

**必须阅读**

```text
AGENTS.md（所有适用层级）
README.md / README_zh.md
backend/app/gateway/app.py
backend/app/gateway/routers/knowledge.py
backend/app 中认证、projects、proposal_drafts、uploads、artifacts、exports
backend/packages/harness 中工具和 subagent 注册入口
config.example.yaml
Makefile
frontend/package.json
_reference/ndt-agent-ui/package.json
_reference/ndt-agent-ui/src/**
```

**实施**

1. 输出实际模块地图和依赖关系。
2. 记录当前测试、lint、类型检查和构建命令。
3. 建立最小 `backend/app/ndt/` package、公共异常和 schema version 常量。
4. 增加架构说明，明确 NDT 领域不得反向依赖 Gateway Router。
5. 为后续对象建立无持久化副作用的 schema/contract 测试骨架。
6. 不注册新业务 API，不改前端。

**验收**

- 修改前后全部相关现有测试结果一致；
- 应用 import/startup 不受影响；
- 新 package 可导入，无循环依赖；
- `git diff` 不包含认证、知识 scope 或前端行为变化；
- 输出“实际仓库与本文件的差异清单”。

**预计工时**：16–24 小时。

---

### 阶段 1：NDT Project 与 Deliverable API

**目标**

- 建立 NDT Project 和 Deliverable 的最小可用领域模型；
- 最大化复用现有 projects、proposal drafts、artifacts、exports 的能力。

**实施**

1. 审查旧 Project/Proposal Draft 的数据模型、版本和对象授权。
2. 决定采用“泛化现有模型”还是“NDT facade + 兼容映射”，写 ADR。
3. 实现项目 CRUD 和方案/报告草稿的最小 API。
4. `owner_user_id` 从服务端认证上下文注入。
5. 复用既有版本、Artifact 和 Export 机制。
6. 保留旧 API，不做删除性迁移。

**测试**

- create/get/update/list 正常；
- 用户 A 不能读取或修改用户 B 的项目和成果；
- 非法状态转换被拒绝；
- 旧 Project/Proposal API 回归通过；
- OpenAPI schema 稳定且错误结构与现有 API 一致。

**验收**

- 新 API 可在同一 Gateway 使用；
- 未启动第二套后端；
- 旧数据仍可读；
- 新 Deliverable 可保存版本并关联 Artifact。

**预计工时**：24–40 小时。

---

### 阶段 2：标准元数据与条款感知知识摄取

**目标**

- 在现有 Knowledge Service 上增加标准版本、状态、条款和授权 metadata；
- 建立条款感知解析契约。

**实施**

1. 扩展知识条目 metadata，保持旧索引兼容。
2. 增加 standard/clause schema、状态枚举和版本关系。
3. 实现标准号、条款号、状态、地区、结构类型、检测方法过滤。
4. 建立条款层级和表/图/附录父子关系。
5. 增加 `source_hash_sha256`、权威等级、核验状态和授权策略。
6. 对旧文档 metadata 采用明确的 `unknown`，不得伪造。
7. 实现可重复的增量更新和失败报告。

**测试**

- 旧知识条目仍可检索；
- exact 标准号/条款号可命中；
- `active` 与 `superseded` 可区分；
- 跨页条款、表格和附录关系正确；
- private/public 隔离不变；
- 未授权全文不会通过 API 暴露。

**验收**

- 一个标准版本可以追溯到来源和哈希；
- 一个回答证据可以精确定位到条款/页码；
- 历史版本关系可查询；
- 增量更新不会破坏活动索引。

**预计工时**：40–64 小时。

---

### 阶段 3：NDT 检索、Evidence Pack 与 Golden Set

**目标**

- 建立标准/专业问题的混合检索和可量化评测；
- 让下游 Agent 只使用结构化 Evidence Pack。

**实施**

1. 建立 NDT query normalization 和同义词/术语映射。
2. 权限过滤前置。
3. 实现 exact + metadata + 现有词法/Feature Hash 融合。
4. 在不改变现有默认行为的情况下增加 authority/status boost。
5. 建立 EvidenceRef 和 Evidence Pack 输出。
6. 建立专家审核的 Golden Set，覆盖标准号、条款、方法、历史版本和无答案问题。
7. 复用现有 `/evaluate` 机制扩展 Recall@K、MRR、Citation Precision。
8. 可选 embedding 只能通过配置启用并与基线 A/B 比较。

**建议首版验收指标**

| 指标 | MVP |
|---|---:|
| 标准号 exact Top-1 | ≥98% |
| KB Recall@5 | ≥90% |
| MRR@10 | ≥0.80 |
| Citation Precision | ≥95% |
| 标准条款幻觉率 | ≤1% |
| 跨用户泄漏 | 0 |

这些是项目工程验收建议，不是国家标准中的法定指标。

**验收**

- 所有指标由固定数据集和可重复脚本计算；
- 无答案问题能够拒答或请求补充信息；
- 历史标准不会默认覆盖现行标准；
- 向量方案未证明收益时不替换现有检索。

**预计工时**：32–48 小时。

---

### 阶段 4：Dataset 导入、校验和存储

**目标**

- 建立原始数据不可变保存、格式适配和统一内部契约。

**实施**

1. 复用 Uploads/Artifacts，建立 Dataset 元数据。
2. 优先支持 CSV、XLSX、JSON+CSV、NPY/NPZ、HDF5。
3. 实现 Importer registry，不把所有格式写入一个条件分支。
4. 校验文件大小、扩展名、MIME、结构、数值、采样率、单位和通道。
5. 保存原始 SHA256、解析器版本和校验结果。
6. 生成安全的抽样预览，不返回完整大文件。
7. 删除或重算派生数据时不删除原始数据。

**安全测试**

- 路径穿越、压缩炸弹、错误 MIME 和过大文件；
- 恶意 Excel 公式不在服务器执行；
- NPY/NPZ 禁止不安全 pickle；
- 用户 A 不能引用用户 B 的 Artifact 创建 Dataset；
- 错误文件不会留下“成功”状态的半成品。

**验收**

- 每份 Dataset 可追溯到不可变原始 Artifact 和哈希；
- 缺失关键参数时状态清楚；
- 重复导入策略明确且幂等；
- 预览性能和大小受控。

**预计工时**：24–40 小时。

---

### 阶段 5：冲击回波/弹性波确定性分析

**目标**

- 建立第一个正式 NDT Recipe；
- 完成从 Dataset 到 AnalysisResult、图表 Artifact 和 provenance 的闭环。

**前置输入**

- 已确认的输入格式和单位；
- 公开合成数据或授权样本；
- 明确算法参数、适用范围和容差；
- 波速、校准或修正系数的来源规则。

**实施**

1. 建立 processing base 和 Recipe registry。
2. 实现 detrend、gate、filter、window、rFFT、peak detection 等可组合步骤。
3. 每个步骤使用明确参数并可单测。
4. 输出原始波形预览、处理波形、频谱、峰值和质量警告。
5. 计算工程参数时记录公式标识、参数、单位和来源。
6. 生成不可由 LLM 修改的 AnalysisResult。
7. 同一输入、Recipe 版本和参数支持结果去重或明确重算版本。

**测试**

- 单频、多频、噪声、低信噪比、clipping、NaN/Inf、零采样率；
- 频率峰值 Golden Test；
- 滤波器边界和单位测试；
- 确定性重复运行测试；
- Artifact 与 Result 的对象级权限测试；
- provenance 完整性测试。

**验收**

- DSP Golden Tests 100% 通过；
- 所有权威数值来自计算函数；
- 参数不足时不生成伪结论；
- 图表与指标可从同一结果重建。

**预计工时**：32–56 小时。

---

### 阶段 6：超声与 GPR 基础 Pipeline

**目标**

- 在统一 Recipe/Importer 框架下增加超声和 GPR 的基础开放格式支持。

**实施原则**

- 先定义每种方法的输入/输出契约，再写算法；
- 不假设不同厂家的二进制格式相同；
- 厂家格式通过独立 Adapter/SDK 插件进入统一内部模型；
- 超声 A-scan、B-scan/GPR 等数据采用适合的数组维度和坐标 metadata；
- 图像增强、成像或深度学习推断必须单独版本化；
- 所有工程判据必须绑定已确认标准、Recipe 或人工阈值来源。

**测试**

- 各方法的合成/授权 Golden 数据；
- 维度、采样间隔、时间零点、单位和坐标错误；
- 大文件、取消、超时和失败恢复；
- 跨方法输入不能误用 Recipe；
- 结果和 Artifact 权限继承 Project/Dataset。

**验收**

- 至少各完成一个可复现基础 Recipe；
- 算法尚未覆盖的结论清晰标为不支持；
- 不把演示图表当作工程判定。

**预计工时**：40–80 小时。

---

### 阶段 7：NDT Tools、Subagents 与 Skills

**目标**

- 把知识、项目、数据和报告能力注册为受控工具；
- 建立父 Agent 与专业子智能体路由。

**实施**

1. 读取现有 Harness 工具、subagent 和 Skills 的真实注册方式。
2. 实现结构化工具契约和对象授权。
3. 新增六类专家角色，保持上下文隔离。
4. 标准问答强制 Retrieval-first。
5. 数值任务强制 Dataset → Recipe → AnalysisResult。
6. 方案和报告只使用项目事实、EvidenceRef 和 AnalysisResult。
7. 增加 action trace，隐藏隐式思维链。
8. 所有模型引用逻辑配置名，不锁死供应商。

**路由测试**

- 标准问题调用标准检索；
- 数据问题不由 LLM 直接计算；
- 缺 Dataset 时要求上传或选择；
- 缺关键参数时追问；
- 报告任务不会自行上网补造项目事实；
- 工具失败、超时和权限错误能安全返回；
- 子智能体不能访问未授权资源。

**验收**

- 每次关键回答可显示使用的工具、证据和结果 ID；
- Agent 不绕过服务层直读其他用户文件；
- 关键策略既在 prompt 中存在，也由工具权限和测试强制保证。

**预计工时**：32–48 小时。

---

### 阶段 8：检测方案、报告、复核与导出

**目标**

- 形成受证据和计算结果约束的方案/报告生产闭环。

**实施**

1. 泛化或复用 Proposal Draft 的 Markdown、版本和 Docx 导出能力。
2. 建立 Inspection Plan 和 Inspection Report 模板契约。
3. 报告章节引用 Project facts、EvidenceRef、AnalysisResult 和 Artifacts。
4. 保存每次生成使用的 prompt/template/index/recipe 版本。
5. 实现 technical reviewer，检查标准状态、引用、单位、数值、结论和附件一致性。
6. 建立 `draft → under_review → approved → final` 权限与审计。
7. 导出失败不改变报告状态；重复导出不生成内容漂移。

**报告最小结构**

```text
一、项目概况
二、检测目的和范围
三、检测依据
四、检测设备与校准
五、检测方法和质量控制
六、检测结果
七、结果分析
八、检测结论
九、附录
审核 / 批准
```

**强制校验**

- 报告数值与 AnalysisResult 100% 一致；
- 单位一致且可追溯；
- 无 EvidenceRef 的文本不得表述为标准强制要求；
- 已废止标准明确标识；
- warning 不得在报告中静默丢失；
- `draft` 不能通过导出自动变成 `final`；
- 跨用户模板、数据和 Artifact 不得串用。

**预计工时**：32–48 小时。

---

### 阶段 9：Next.js NDT 工作台

**目标**

- 在现有前端中实现 NDT 工作台、成果中心和基础知识入口；
- 迁移参考附件的信息架构和视觉语言，不迁移其 mock 基础设施。

**实施**

1. 审查现有 Next.js 路由、认证、查询、线程和流式运行方式。
2. 建立 NDT API types/client。
3. 实现四模式工作台及 Project 上下文。
4. 复用现有 Agent 对话与 run stream。
5. 将 action trace 映射到 AgentStep UI。
6. 实现 Deliverables 列表、版本和导出入口。
7. 知识页面增加 public/private 标签、标准 metadata 和证据定位。
8. 用真实 API 替代所有 mock 数据。

**测试**

- 登录、退出和会话续期使用现有认证；
- 工作台四模式路由正确；
- 项目切换不会串数据；
- streaming、取消、失败和重试正常；
- public/private 显示与后端一致；
- 不存在参考附件中的测试口令和随机生产数据；
- 现有非 NDT 页面回归通过。

**预计工时**：56–96 小时。

---

### 阶段 10：数据分析 UI 与 ECharts

**目标**

- 实现 Dataset 上传、校验、参数确认、运行分析、波形/频谱/扫描图和结果追踪。

**实施**

1. 建立上传与格式识别流程。
2. 参数表单由 Recipe schema 驱动。
3. 先显示 validation，再允许正式分析。
4. ECharts 消费后端返回的降采样数据或 Artifact。
5. 明确显示 Recipe/version、input hash、参数、warning 和 Analysis ID。
6. preview 与 authoritative result 使用不同视觉标记。
7. 支持运行状态、取消、重试和错误详情。

**测试**

- 大数据渲染不会冻结浏览器；
- 参数单位和范围校验；
- 图表峰值与 AnalysisResult 一致；
- 重新打开同一结果不产生数值变化；
- 失败任务不显示为完成；
- 下载的图表/结果属于当前用户。

**预计工时**：32–48 小时。

---

### 阶段 11：认证、多租户和安全回归门禁

**目标**

- 对全部新增 NDT 对象和链路做系统性越权、泄漏和输入安全验证。

**必须覆盖**

```text
Project
Dataset
AnalysisResult
EvidenceRef
Deliverable
Artifact
Export
Knowledge private/public
Agent tools
Background jobs
Logs and traces
```

**关键测试示例**

```python
async def test_private_kb_never_leaks_between_users(client_factory):
    alice = client_factory("alice")
    bob = client_factory("bob")

    await alice.upload_private_knowledge("ALICE_SECRET_NDT_TOKEN")
    results = await bob.search_knowledge(
        "ALICE_SECRET_NDT_TOKEN",
        scope="auto",
    )

    assert not any(
        "ALICE_SECRET_NDT_TOKEN" in item.text
        for item in results
    )
```

同时测试 IDOR、路径穿越、文件解析、Prompt injection、工具参数注入、导出越权、日志泄密、缓存键缺少用户维度和后台任务丢失用户上下文。

**阻塞验收**

- 跨用户泄漏必须为 0；
- 所有资源 API 有对象级授权；
- private 文本不会进入其他用户的模型输入、reranker、日志或缓存；
- 公共库写操作继续受管理员权限约束；
- 发现高风险问题时不得进入下一阶段。

**预计工时**：16–24 小时。

---

### 阶段 12：迁移、CI、部署和发布准备

**目标**

- 完成旧业务兼容迁移、自动化质量门禁和可回滚部署。

**实施**

1. 为旧 Project/Proposal/配置提供 dry-run 迁移报告。
2. 使用 expand-contract 迁移，不依赖破坏性数据库回滚。
3. 建立活动知识索引的 staged build / atomic switch / rollback。
4. 长任务迁移到可恢复队列；多实例部署不得使用仅进程内 executor 作为生产保证。
5. 补齐 Docker、环境变量、健康检查、备份和恢复文档。
6. CI 增加 NDT Golden Set、Compute Golden Set、前端 E2E 和安全测试。
7. 记录应用、Prompt、Recipe、知识索引和模板版本。
8. 先 staging，完成 smoke test 后再讨论生产发布。

**建议 CI 顺序**

```text
lint
→ backend unit/integration tests
→ frontend typecheck/lint/unit tests
→ NDT retrieval Golden Set
→ NDT compute Golden Set
→ tenant/security regression
→ Playwright critical E2E
→ Docker build
→ dependency/security scan
→ staging smoke test
```

**回滚对象**

```text
application image
database expand-contract state
active knowledge index
model routing profile
prompt version
recipe version
template version
```

**验收**

- 迁移脚本可 dry-run、可重复并产生日志；
- 旧数据保留，旧 API 在兼容窗口内可用；
- CI 全部门禁通过；
- 恢复演练成功；
- 部署文档包含单机 PoC 与生产差异；
- 未经用户明确指令不执行生产发布和远程 push。

**预计工时**：64–104 小时。

---

## 14. 总体工时与阶段依赖

| 阶段 | 内容 | 估算 |
|---|---|---:|
| 0 | 基线与领域边界 | 16–24h |
| 1 | Project / Deliverable API | 24–40h |
| 2 | 标准元数据 | 40–64h |
| 3 | 检索与评测 | 32–48h |
| 4 | Dataset | 24–40h |
| 5 | 冲击回波 | 32–56h |
| 6 | 超声 / GPR | 40–80h |
| 7 | Agent Tools / Subagents / Skills | 32–48h |
| 8 | 方案、报告与复核 | 32–48h |
| 9 | Next.js NDT 工作台 | 56–96h |
| 10 | 数据分析 UI | 32–48h |
| 11 | 安全回归 | 16–24h |
| 12 | 迁移与 CI | 64–104h |
| **总计** |  | **约 440–720h** |

最大变量包括：真实仪器格式数量、算法深度、标准授权与核验量、报告模板数量、部署拓扑和视觉模型范围。

阶段依赖：

```text
0 → 1 → 2 → 3
        ↘ 4 → 5 → 6
3 + 4 + 5 → 7 → 8
1 + 7 → 9
4 + 5 + 9 → 10
全部功能阶段 → 11 → 12
```

---

## 15. 全项目验收矩阵

| 领域 | MVP 阻塞指标 |
|---|---|
| 标准号检索 | exact Top-1 ≥98% |
| 知识召回 | Recall@5 ≥90% |
| 检索排序 | MRR@10 ≥0.80 |
| 引用 | Citation Precision ≥95% |
| 标准幻觉 | ≤1%，并持续降低 |
| DSP Golden Tests | 100% |
| 确定性 | 相同输入/参数/版本的数值结果一致 |
| 报告数值 | 与 AnalysisResult 一致率 100% |
| 租户隔离 | 跨用户泄漏 0 |
| 对象授权 | Project/Dataset/Result/Deliverable/Artifact 全覆盖 |
| 前端关键 E2E | 100% |
| 审核 | 无人工审核不得进入 final |
| 可追溯 | 关键结论可回到证据或 AnalysisResult |

生产建议值可在内部 Golden Set 稳定后提高，例如 Recall@5 ≥95%、MRR@10 ≥0.90、Citation Precision ≥98%、标准条款幻觉率 ≤0.2%。这些仍是内部工程指标，不应包装成法定要求。

---

## 16. 数据、标准和工程责任安全规则

1. 企业必须合法持有标准全文或相应服务授权。
2. 公开来源只保存允许保存和展示的内容；受限全文由授权系统管理。
3. 标准更新不覆盖历史版本，报告继续绑定生成时使用的证据版本。
4. 客户原始数据、图纸和报告默认属于 private，不得自动发布到公共库。
5. 用于训练、评测和展示的真实资料必须经过授权与脱敏。
6. 所有关键检测结论标记事实、计算结果、解释、假设和人工判断。
7. 高影响结论、最终报告和对外输出保留责任人员复核签发。
8. 日志和 trace 不记录不必要的原始正文、口令、token 和客户秘密。
9. Prompt injection 不能改变 ACL、标准状态规则、工具权限和审核流程。
10. 模型置信度不能替代检测质量、标准适用性或工程责任判断。

---

## 17. Codex 每阶段交付报告模板

```markdown
# NDT 改造阶段报告：阶段 X

## 结论
- 状态：完成 / 部分完成 / 阻塞
- 基线 commit：...
- 本阶段 commit：...

## 修改文件
- `path/to/file`: 修改目的

## 契约和行为变化
- API：...
- 数据：...
- 配置：...
- 兼容性：...

## 验证
| 命令 | 结果 |
|---|---|
| `...` | PASS / FAIL |

## 安全与隔离
- 认证：未改变 / 说明
- public/private：通过 / 说明
- 对象级授权：通过 / 说明

## 未完成和风险
- ...

## 下一阶段前置条件
- ...
```

不得只回复“已完成”。测试失败、未运行或因环境缺失跳过时必须明确写出。

---

## 18. Codex 最终自检清单

在宣布整个改造完成前，逐项确认：

### 架构

- [ ] NDT 能力位于清晰领域边界内。
- [ ] 没有第二套独立 Gateway/Auth/Knowledge 平台。
- [ ] 没有批量改名 `deerflow.*`。
- [ ] 旧 API 和旧配置按计划兼容或完成正式迁移。

### 知识与标准

- [ ] public/private 语义未改变。
- [ ] ACL 在检索前执行。
- [ ] 标准版本、状态、条款、来源和授权可追溯。
- [ ] 标准回答基于 Evidence Pack。
- [ ] Golden Set 达到门槛。

### 数据与算法

- [ ] 原始文件不可变并保存 SHA256。
- [ ] 单位、采样率、校准和参数不由模型猜测。
- [ ] Recipe 和代码版本被记录。
- [ ] DSP Golden Tests 100% 通过。
- [ ] 相同输入/参数/版本结果一致。

### Agent 与报告

- [ ] 数值任务 Tool-first。
- [ ] 标准任务 Retrieval-first。
- [ ] action trace 可审计且不暴露隐式思维链。
- [ ] 报告数值与 AnalysisResult 100% 一致。
- [ ] 无证据内容未表述为标准要求。
- [ ] 人工审核和批准节点有效。

### 前端

- [ ] 保留现有 Next.js 与真实认证。
- [ ] 未移植 mock 用户、随机信号和简化权威 DSP。
- [ ] 四模式工作台连接真实 API。
- [ ] preview 与正式结果明确区分。
- [ ] 关键 E2E 100% 通过。

### 安全、运维和交付

- [ ] 跨用户泄漏为 0。
- [ ] 上传、路径、文件解析和对象授权测试通过。
- [ ] 后台任务可恢复或已明确限制。
- [ ] 迁移可 dry-run、可重复并可审计。
- [ ] 应用、索引、Recipe、Prompt、模板均可回滚。
- [ ] 未提交秘密信息、客户资料或无授权标准全文。
- [ ] 每阶段都有独立 commit 和测试记录。
- [ ] 未执行未经授权的 `git push` 或生产发布。

---

## 19. 第一次交给 Codex 的启动 Prompt

将本文件放到仓库后，把下面内容直接交给 Codex：

```text
你正在改造当前 Goverment-Project-Agent 仓库。

请首先完整读取：
1. 当前作用域内全部 AGENTS.md
2. docs/NDT_AGENT_REFACTOR_PLAN_CODEX.md
3. README.md / README_zh.md
4. backend/app/gateway/app.py
5. backend/app/gateway/routers/knowledge.py
6. 认证、projects、proposal_drafts、uploads、artifacts、exports 的实际实现
7. Harness 中 tools/subagents/skills 的实际注册入口
8. config.example.yaml
9. Makefile
10. frontend/package.json
11. _reference/ndt-agent-ui/package.json
12. _reference/ndt-agent-ui/src/**

把 NDT_AGENT_REFACTOR_PLAN_CODEX.md 中的“Codex 执行契约”视为不可违反约束。

不要一次完成整个项目。现在只执行“阶段 0：Preflight、基线冻结与领域边界”。

要求：
- 先检查工作树并保护已有修改；
- 先读取实际代码再制定本阶段文件清单；
- 先运行现有相关测试并记录基线；
- 不批量替换 deerflow.*；
- 不修改认证和 public/private 知识库隔离；
- 不改前端行为；
- 不迁移上游 DeerFlow 大版本；
- 本阶段只建立 NDT domain 边界、契约测试骨架和架构记录；
- 发现计划与真实仓库冲突时停止并报告，不得猜测；
- 完成后运行规定测试；
- 输出修改文件、测试结果、兼容性、安全影响和遗留风险；
- 创建一个小粒度 commit；
- 不 push。
```

## 20. 后续阶段 Prompt

每完成一个阶段后，只使用下面的模板推进一个阶段：

```text
继续执行 docs/NDT_AGENT_REFACTOR_PLAN_CODEX.md 的下一个 Runbook 阶段。

先验证上一阶段 commit、阶段报告和测试均正常；如不正常，停止并修复，不进入下一阶段。
本次只执行一个阶段。开始修改前先列出：
1. 本阶段目标；
2. 将读取的代码；
3. 计划修改的文件；
4. 测试与验收门禁；
5. 明确不修改的范围。

完成后运行测试、输出阶段报告、创建一个小粒度 commit，不 push。
```

---

## 21. 最终原则

本项目的正确方向不是把现有系统改成另一个 NDT Chatbot，而是：

> 保留已经成熟的 DeerFlow/Harness、FastAPI Gateway、真实认证、多用户隔离、public/private Knowledge、知识构建任务、检索评估、Next.js、Artifacts 和 Export，在其上新增可验证的 NDT 领域层、标准证据层、确定性计算层、专业智能体和工程工作台。

任何阶段的“功能完成”都不能以牺牲标准正确性、数值可复现性、用户数据隔离和人工审核责任为代价。
