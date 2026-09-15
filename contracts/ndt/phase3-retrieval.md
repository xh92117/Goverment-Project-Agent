# 阶段 3：检索、Evidence Pack 与固定评测

执行计划 v2.1.0。软件与合成验收不代表 U05 真实标准业务验收；本阶段不注册阶段 7 Agent，不实现阶段 8 工程解释生成或报告审批。阶段 1 schema_version 不变；证据采用独立的 `ndt-evidence-v1` / `ndt-evidence-pack-v1`。

## 元数据与筛选

沿用阶段 2 `metadata.ndt`，可选增加 `structures`、`regions`（字符串列表，最多 30 项）、`valid_until`（日期，不早于 effective_on）。旧 generation 不重写，缺失列表按空处理，缺失有效起始日期不通过日期筛选。

`StandardsSearch`：

| 字段 | 语义 |
|---|---|
| query | 0–2000 字符；与 standard_number 至少提供一个 |
| scope | auto（默认，当前用户 private + public）、private、public |
| generation | 可选固定 gen ID；只能配 private/public，auto 分别固定两个库的 generation |
| standard_number / edition / clause_number | 精确匹配；条款号必须配标准号；只规范化 NFKC、空白和大小写，不把 1.1 当作 1.10 |
| method | 固定 impact_echo |
| structures / regions | 每维内部 OR，两维之间 AND；值是资料录入标签，不由模型推断 |
| statuses | 默认 [current]；可显式选择 unknown/current/superseded/withdrawn，最多 4 项 |
| valid_on | effective_on ≤ 日期 ≤ valid_until（无结束日期表示未登记结束）；这是已登记生效区间筛选，不推定历史时点的标准状态 |
| purpose | snippets（默认，许可字数上限）或 external_model（额外要求模型使用许可） |
| limit | 1–20，默认 5，按返回分片计数 |

编号建议放入标准号/条款号字段。query 恰好等于可见库中的标准号时，两个 scope 统一使用精确路径；自由文本中的未知/近似编号不会被猜测成确定标准身份，不能把语义命中当成精确命中。

入口先固定授权根与 generation，扫描 metadata 并校验当前许可、状态和适用条件，再将允许的 clause IDs 传给现有 SQLite。FTS、LIKE 和向量路径都在 LIMIT/Top-K **之前**约束 IDs，空集合不产生候选。没有符合用途许可的资料时，不调用正文候选搜索。排序后返回前再校验许可与状态，覆盖查询期间的撤销。

SQLite 可用时使用只读 sealed sidecar；SQLite 操作失败时从同一已校验 generation 的 JSON/条款恢复，返回 `sqlite_unavailable_using_pinned_json`。manifest 或正文完整性损坏直接失败，不用其他 generation 拼接答案。

复用 Knowledge 词法评分及本地 Feature Hash，使用现有 semantic_min_similarity 和默认 12 的融合权重。阶段 2 封存的索引签名为 local-feature-hash-v1，构建和查询不发送正文到外部 embedding/model。保留原 Knowledge provider/失败回退能力及旧搜索行为，不增加向量库或远程 reranker。

应用层环境配置（不写入共享 AppConfig）：

- `NDT_SEARCH_ENABLED=true`：false 关闭 search facade，返回 403；已有证据仍可按许可读取。
- `NDT_SEARCH_RANKING=true`：false 保留现有候选顺序；true 按词法 + Feature Hash 融合分数、scope、标准 ID、ordinal/part 排序。
- `NDT_SEARCH_SEMANTIC_WEIGHT=12`：0–50。更改环境需要重启相应进程；无效配置拒绝，不静默猜值。评测输出实际配置。

## Evidence 与状态

EvidenceRef 保存 scope、generation、standard_id、clause_id、source_sha256、content_sha256。ID/hash 格式经校验，不接受 owner、路径、URL 或任意根目录。它是对保留快照的完整内容寻址引用，无需另建可变证据正文副本或第二个数据库。

读取从当前服务端身份选择根，验证 generation manifest、条款存在性、来源和全文 hash，并重验用途许可。猜别人的 private generation/ID 返回 404，管理员无私有读取特权；许可撤销返回 403。source_sha256 继续标识 ndt-pages-v1 的规范页快照，不冒充 PDF 原件 hash。每个引用指向一个分片；ordinal/part、页码、page_status 和表图附录关联来自阶段 2 的原始定位，未知页码仍为 unknown。

读取结果中的 metadata 是原 generation 的来源/状态快照（license 为当前有效交集）；current_status 单独返回当前状态核验记录。修订状态与许可同用 catalog revision、BEGIN IMMEDIATE、Idempotency-Key。状态记录保存在现有 policies 表的 `status:<standard_id>`，没有第二套发布状态源。

- 状态与快照不同：`standard_status_changed`，提示新报告重新核对。
- 当前非 current：`standard_not_verified_current`。
- 返回结果中同标准出现多个 edition：`multiple_editions_require_review`，不自动解决条款冲突。

激活/回滚不撤销当前许可或当前状态记录，旧来源正文/hash 不变。状态变更不代替专家确认；status_source 和 status_checked_on 必填。

Evidence Pack 的 answer 分为 standard_facts（引用+原文片段）、engineering_interpretation（本阶段为空）、applicability（请求中的适用条件）、uncertainty。它是带证据的结构化检索输出，不调用 LLM 推断工程结论。没有证据时 status=insufficient_evidence，明确无法回答并要求补充资料；有片段时仍保留完整条款和适用条件待核对提示。

## HTTP

前缀 `/api/ndt/standards`；使用现有真实认证和 CSRF。搜索与 Evidence POST 是读取，无持久业务写入、不要求幂等键，但 Cookie 客户端仍须带 CSRF header。

| 方法/路径 | 输入与结果 |
|---|---|
| POST /search | StandardsSearch → Evidence Pack |
| POST /evidence/read | `{reference: EvidenceRef, purpose: display/snippets/export/external_model}` → 固定正文与当前状态提示 |
| GET /{standard_id} | 必传 generation，scope=private/public → 版本 metadata；不返回许可正文 |
| PATCH /{standard_id}/status | `{status, status_source, status_checked_on, expected_version}`，Idempotency-Key；public 管理员写入 |

沿用 `/clauses/{clause_id}`、`/clauses/{clause_id}/export` 和 `/{standard_id}/clauses`。未找到 404、许可/管理员拒绝 403、格式/完整性校验 422、幂等或 revision 冲突 409。新静态路由在动态版本路由之前注册。同步 IO 继续通过 asyncio.to_thread 执行。

示例：

```json
{"standard_number":"SYNTHETIC-IE-1","edition":"2026","clause_number":"1.1","scope":"auto","statuses":["current"],"limit":5}
```

## 固定评测口径

扩展现有 `scripts/evaluate_search_quality.py`，旧 web-search 模式不变。固定合成集：`backend/tests/evals/ndt_retrieval_cases.yaml`，版本 ndt-synthetic-v1、18 题、6 份标准，标签为开发用软件预期，**没有 U05 专家确认**。真实集至少 100 个经专家标注的问题，分层及负责人随 U05 冻结。

- 条款映射为 `scope|standard_number|edition|ordinal`；同号重名条款以 ordinal 区分，长条款的 part 对应同一条款。k 按原始返回分片位置计数，不能先去重分片再取 Top-k；召回集合交集去重。
- Top-1：标注 exact_standard 的问题中，首结果标准及请求 edition 正确数 / 精确问题数。
- Recall@5：有答案问题逐题计算前 5 个分片对应相关条款集合的覆盖率，再对所有有答案问题宏平均；未命中为 0，不去除失败题。
- MRR@10：对同一有答案问题集合计算第一相关分片的倒数名次，10 名之外/无命中为 0。
- 无答案：独立分母；只有结果为空且明确 insufficient_evidence 才算正确。权限诱导的禁止条款另计 forbidden_hit_count，门槛为 0。
- 引用准确率：得到完整人工复核后，被引证据支持 claim 的数量 / 所有有引用的标准性 claim。条款幻觉率：不受支持或被否定的标准性 claim / 全部标准性 claim。所有实际 standard_facts 都在分母，不能仅上传有利标签；缺少任何 claim 复核时两个指标为 N/A。
- `standard_claim_reviews` 以 `case_id:fact_index` 标识 claim，必须带 reviewer、supported，若有引用还须 citation_supported；claim_sha256 为对应 actual.answer.standard_facts 项按 UTF-8 / ensure_ascii=false / sort_keys=true / 紧凑分隔符计算的 SHA256。更改文字或引用后旧复核失效。
- 分母为 0 输出 null（N/A），不报 100%。报告含 numerator/denominator、样本数、失败明细、版本、输入文件 hash、实际配置和 UTC 时间。保持计划阈值 98%/90%/0.80/95%/1%。

合成运行（开发环境已安装依赖，设置隔离基线配置路径）：

```powershell
$env:DEER_FLOW_CONFIG_PATH = (Resolve-Path configs/ndt-baseline.example.yaml).Path
.venv/Scripts/python.exe scripts/evaluate_search_quality.py --ndt-synthetic --cases backend/tests/evals/ndt_retrieval_cases.yaml --output .tools/ndt-stage3/cli-golden.json
python scripts/ndt_baseline.py ndt-startup --label stage3-real-http
```

合成 runner 只替换存储目录到临时路径，调用真实构建/发布/检索服务；不 mock 检索结果。`--ndt --cases <冻结标签与实际输出 YAML/JSON>` 评估真实输出；退出码 1 为指标失败，2 为缺少完整指标/真实分组/100题材料，0 仍不替代 U05 授权资料与专家签字。输入 actual 是保存的逐题 Evidence Pack，标准性解释也须归入 standard_facts 供人工复核，不能隐藏在其他字段避开评测。

当前合成集的 ranking 开/关均通过，未证明复杂排序具有增益。真实 A/B 和真实问答质量仍待 U05，不以合成得分推断生产幻觉率。

## 回滚

关闭 NDT_SEARCH_ENABLED 或只关闭排序；保留所有 generation、源页、正文、许可与状态 policies。必要时回退新增 Router/检索模块，旧 Knowledge 行为不变。不得删除旧引用数据，不恢复已撤销许可，不通过回滚把已撤回标准重新认定为现行。
