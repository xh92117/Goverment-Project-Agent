# NDT contracts

检测软件以每套 SDK 的独立 SOP 技能为接入单位。平台共用任务和证据记录，输入、运行适配器及结果类型由所选软件和操作决定。规范、迁移顺序和当前验收状态见[检测软件平台基线](../../docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md#检测软件平台基线)。

## 常驻专家的 JSON 交接

六个常驻角色在委派结果的 `data.expert_handoff` 中返回 `ndt-expert-handoff-v1`。已启动的专家执行抛出带审计回执的异常时，错误响应顶层携带可恢复的 `expert_handoff`。派工前的权限拒绝沿用操作级错误。字段和枚举由运行时模型校验。[JSON Schema](expert-handoff.schema.json)

| 字段 | 来源及接收方用法 |
| --- | --- |
| `delegation_id`、`expert`、`task_fingerprint`、`node_id`、`user_goal_ids` | 主智能体核对原工单、节点和用户目标。直接委派可没有节点。 |
| `execution_status`、`action_verification`、`effect_status` | 描述执行、工具核验和副作用。遇到未知写入效果时使用原任务恢复流程。 |
| `reported_outcome`、`remaining` | 专家自报完成、部分完成、受阻或停止。历史自然语言答复标为 `unreported`。事实依据另查对应对象。 |
| `summary`、`summary_truncated`、`summary_access`、`answer_sha256` | 完整答复由摘要值标识。摘要最多 4,000 字符。下游按授权从原答复或分页读取，未获准的专家说明保持隐藏。 |
| `actions[]` | 每项保留业务操作编号、操作名、状态和错误码。创建或更新成果与读取成果有不同的操作名。 |
| `targets[]` | `document` 携带成果编号、类型、标题、不可变版本标识（`target_id`）、版次、正文摘要和操作编号。`analysis` 携带实际观察到的数据集版本、分析、结果摘要或发布编号。`source` 定位本地原文或已读网页。`claim` 逐项关联陈述、来源编号、连续引文及适用限制。 |
| `knowledge_manifest`、`research_id` | 分别定位知识交接页和网页研究账本。已绑定引文的语义及适用范围仍需复核。 |
| `quality_review` | 记录上游委派编号、总体判定、逐项 `findings`、漏审及未能核验的对象。每条意见包含 `target_id`、`verdict`、`reason` 和修改要求（退回时必填）。单纯查询项目或网页时沿用相应的事实核验流程。 |

有审批阶段时通过 `stage_progress` 提交阶段结论，质检角色填写 `findings`。独立执行时，普通专家可提交 `ndt-worker-result-v1` 的 `outcome`、`summary` 和 `remaining`，质量专家提交含 `summary` 与 `findings` 的 JSON。服务器根据实际读写结果构造对外交接。直接委派质量专家可以用 `review_target_ids` 指定一组不可变对象，计划中的质检节点从 `depends_on` 自动获得上游对象。较长的交接通过 `expert_handoff_ref` 或 `action_outputs_ref` 按节点、摘要和字符偏移读取。

判定包含 `accepted`、`changes_required`、`insufficient_evidence`。对指定版本作肯定或退回判定时须独立取得匹配对象及摘要。漏审、重复或错配无法使整组通过。质量复核结果与工程签发权限分别由复核协议和项目审批流程管理。

整稿通过还要求质检委派的成功 `draft_read` 操作连续覆盖这一版本的全部正文。回执中的 `output_refs.draft_read_range` 保存起始偏移 `start`、开区间终点 `end` 和总字符数 `total`。旧回执缺少区间时，重新使用整稿通过结论需要重新逐页核对。局部已经发现的修改意见仍可交付。

用户明确要求“仅复核「章节标题」章节”或“仅核验第 4 节”时，服务端在指定版本中解析唯一以 `#` 标记的 Markdown 标题，写入 `quality_review.document_sections`，以不可变版本 ID 为键。已定位的章节范围包含子章节，偏移沿用 `draft_read_range`。该版本的成功读取须连续覆盖所选章节，复核结果标明章节范围。缺少对应标题或该标题不能唯一定位时，返回证据不足。

Stage 0 freezes only a required `schema_version` header (`1.0.0`). This is the
contract version, independent of execution-plan v2.1.0 and the future library
version. It is not a Project, Dataset, AnalysisResult, API response, or native ABI.
Missing/unsupported versions and additional fields are rejected; validated
headers cannot be mutated. No default silently upgrades an unversioned object.

`backend/app/ndt/schemas.py::ContractHeader` is the source of truth.
`header.schema.json` is its Pydantic-generated JSON Schema; `header.example.json`
is the only initial example. `test_ndt_contracts.py` checks drift, invalid input,
immutability, and import without filesystem writes/network/process/native loading.
Phase 1 adds the owner-scoped Project and Deliverable draft contract in
[phase1-api.md](phase1-api.md). The Pydantic request/response source of truth
is `backend/app/ndt/schemas.py`; the frontend mirrors its narrow client types
in `frontend/src/features/ndt/api.ts`. These contracts intentionally exclude
Dataset import, native analysis, review/finalization, and four-mode UI work.

Phase 2 standards ingestion/publication is documented in
[phase2-standards.md](phase2-standards.md). Phase 3 adds exact/filtered search,
immutable EvidenceRef/Evidence Pack, status revisions and fixed evaluation in
[phase3-retrieval.md](phase3-retrieval.md). The request schemas are owned by
`backend/app/ndt/kb/schemas.py`; real-corpus acceptance still requires U05.

## 阶段 7

受控 Agent、严格工具操作、项目绑定与持久执行记录见 [phase7-agent.md](phase7-agent.md)。
软件依赖和真实模型/标准评测未通过，不代表完整阶段验收。
