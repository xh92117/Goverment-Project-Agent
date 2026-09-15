# 阶段 3 报告：标准检索、Evidence Pack 与评测

## 结论与边界

阶段 3 的软件实现、合成检索评测和真实 Gateway 认证流程已验证。完整后端 **4421 passed / 63 failed / 24 skipped**，63 个失败及 41 个格式债务与阶段 2 逐项相同，没有新增失败。最后的评测口径修订另经 15 项专项复验通过。

**U05 未关闭：真实授权标准、版本/状态来源及专家标注负责人仍缺失，真实标准问答业务验收未通过。** 当前 18 题为开发用合成预期，不是计划建议的至少 100 题专家 Golden；引用准确率和条款幻觉率为 N/A。本轮不自动进入阶段 4，不 push，不部署生产。

| 项目 | 记录 |
|---|---|
| 执行计划 | v2.1.0，阶段 3；用户明确要求本轮启动 |
| 仓库 | `D:/program flies/智能体开发/NDT AGENT/Goverment-Project-Agent` |
| 分支 / 基线 | `feature/ndt-stage-0` / `54beb0b0af403b3be1ad487e34dbfef215696d9a`；初始工作树干净 |
| 实施 commit | `9c31aae5bf7937cd74f0ae768ac479fe074bc60e` — `feat(ndt): implement stage 3 retrieval evidence and evaluation` |
| 环境 | Windows x64，Python 3.12.13，已锁定依赖，Ruff 0.15.12；全部测试使用临时状态，无客户数据/密钥 |
| 契约 | `contracts/ndt/phase3-retrieval.md`；不改变阶段 1 header schema_version |
| 合成资料 | `backend/tests/evals/ndt_retrieval_cases.yaml`，ndt-synthetic-v1，6 份标准 / 18 题 |
| 资料 SHA256 | `82dd03e8179ef6a16d281075277de75bf0c4abc92d89956951e9ee99c8df5abd` |
| 材料门禁 | U05 继续阻塞真实业务验收；U01–U04/U06/U07 未因本阶段软件验证关闭 |

读取了执行计划、阶段 2 报告、材料台账、架构/契约、backend AGENTS/CLAUDE/README，以及 NDT schemas/service/Router、Knowledge generations/sqlite_index/storage/embeddings、评测脚本和相关测试。代码图先定位共享候选函数与调用方，再以源码和真实 HTTP 验证动态入口。采用 karpathy-ponytail full；本阶段没有新增依赖或前端代码。

## 修改与契约

| 文件/范围 | 实际改动与原因 |
|---|---|
| `app/ndt/kb/retrieval.py` | 授权根/generation 固定、精确编号、metadata/许可/状态筛选、既有词法与 Feature Hash 融合、可选排序、Evidence 读取及结构化 answer |
| `app/ndt/kb/schemas.py` | StandardsSearch、EvidenceRef/Read、状态修订；metadata 增加可选 structures/regions/valid_until，兼容旧快照 |
| `app/ndt/kb/service.py` | 复用 catalog 增加版本读取、当前状态核验和状态修订；不改变旧来源/正文 |
| `knowledge/sqlite_index.py` | 可选 allowed_index_ids 参数传至 FTS/LIKE/semantic 基础过滤，在候选截断前执行；None 保持旧行为，空集合拒绝全部 |
| `routers/ndt_standards.py` | 新增 search、Evidence read、version GET 和 status PATCH；保留真实身份、public 管理员写入、to_thread 与现有错误映射 |
| `scripts/evaluate_search_quality.py` | 扩展原评测入口，固定 NDT Top-1/Recall/MRR/claim/无答案/泄漏口径；旧 web-search 模式继续通过测试 |
| `scripts/ndt_baseline.py`、`ndt_stage3_smoke.py` | 增加 ndt-startup：真实 Gateway、临时数据库、三账号 Cookie 与 CSRF 全流程 |
| `tests/test_ndt_stage3.py`、合成 YAML | 精确编号/跨 scope、权限、截断、状态/版本、撤销、篡改、回退、评测分母与 A/B |
| README/CLAUDE、契约与阶段文档 | 同步操作入口、范围、许可/状态语义、指标与回滚 |

新增 API：`POST /api/ndt/standards/search`、`POST /evidence/read`、`GET /{standard_id}?generation=...`、`PATCH /{standard_id}/status`。静态路由先于动态标准 ID；所有 API 沿用认证，Cookie POST/PATCH 沿用 CSRF。读取操作无持久写入，不要求幂等键；状态写入必须 Idempotency-Key 和 expected_version。

配置仅在 NDT 应用层读取：NDT_SEARCH_ENABLED、NDT_SEARCH_RANKING、NDT_SEARCH_SEMANTIC_WEIGHT。复用既有向量签名和失败回退，不引入向量库或远程 reranker；NDT sealed 索引和查询继续使用本地 Feature Hash，未经许可的正文不发给模型。

## 权限、追溯与输出

- private/public/auto 只选择当前用户私有根和公共根；管理员不能读取其他用户 private。过滤在正文候选产生及数量限制之前生效，排序后再次验证许可和状态。
- 精确号只做 NFKC、空白与大小写规范化；不模糊合并标准号、edition、1.1/1.10。同名/重复号由来源 ordinal/part 区分，引用保留真实页码或 unknown。
- EvidenceRef 绑定 scope/generation/standard/clause/来源 hash/正文 hash。每次读取验证 retained manifest、来源关系及当前用途许可；不依赖可改写 URL 或聊天文本。
- 当前状态在现有 policies 表 status 命名空间，通过同一 catalog revision 事务修订。返回原 metadata 与 current_status，旧证据正文/状态快照不变；回滚 generation 不恢复旧许可/状态政策。
- answer 区分 standard_facts、engineering_interpretation、applicability、uncertainty。本阶段只返回原文证据，工程解释区为空，留给计划中的 Agent/报告阶段；无证据明确无法回答。多个 edition/非现行/状态变化均有提示。
- SQLite 不可用时只回退到已验证、同 generation 的 JSON 和条款；hash 损坏不回退成另一版本。无授权资料不进入正文候选搜索。

## 验证记录

日志位于 Git 忽略目录 `.tools/ndt-stage0/<label>/`。集合有重叠，不能相加作为独立覆盖率。

| 检查 | 结果 | 命令/日志 |
|---|---|---|
| 修改前阶段相关基线 | PASS：20 passed；Ruff lint PASS；已有 41 格式债务 | `python scripts/ndt_baseline.py backend --label stage3-before --tests tests/test_ndt_stage2.py tests/test_knowledge_retrieval_eval.py tests/test_knowledge_scope_isolation.py tests/test_harness_boundary.py` |
| 认证开启相关回归 | PASS：220 passed | `stage3-related/pytest.log`；包含 NDT 1–3、Knowledge/V2/build/eval/ACL、认证/管理员/路径、Harness 边界和旧 MCP 4 组 |
| 完整后端 | 4421 passed / 63 既有 failed / 24 skipped | `python scripts/ndt_baseline.py backend --label stage3-full`；pytest.log |
| 最终专项 | PASS：15 passed | `python scripts/ndt_baseline.py backend --label stage3-final-focused --auth true --tests tests/test_ndt_stage3.py tests/test_search_quality_eval.py tests/test_ndt_baseline.py` |
| 基线逐项比较 | 新失败 0；失败消失 0；新增格式债务 0 | `.tools/ndt-stage3/baseline-comparison.json`；比较 stage2-final-full 与 stage3-full 的 FAILED node / Would reformat 文件集合 |
| 后端 Ruff lint | PASS | `stage3-full/ruff-check.log`、`stage3-final-focused/ruff-check.log` |
| 全库 Ruff format | 41 个既有文件不通过；与阶段 2 相同 | 对应 ruff-format.log；未整理无关格式 |
| 修改脚本 Ruff lint | PASS | `.venv/Scripts/ruff.exe check --config backend/ruff.toml scripts/evaluate_search_quality.py scripts/ndt_baseline.py scripts/ndt_stage3_smoke.py` |
| 合成 Golden A/B | 检索/无答案指标通过；不证明复杂排序增益 | `.tools/ndt-stage3/golden.json`、`golden-unranked.json`；test_fixed_synthetic_golden_and_ab |
| 独立评测 CLI | PASS（软件合成模式） | `--ndt-synthetic --cases backend/tests/evals/ndt_retrieval_cases.yaml --output .tools/ndt-stage3/cli-golden.json`；CLI 配置为 ndt-baseline.example.yaml |
| 真实 Gateway HTTP | PASS，无 pytest/conftest mocks | `python scripts/ndt_baseline.py ndt-startup --label stage3-real-http`；真实注册/初始化、Cookie、CSRF、授权、状态与撤销，最后正常关闭 |
| Git whitespace | PASS | `git diff --check`；提交前再次检查 cached diff |
| 代码图 | PASS：766 文件、11325 节点、98488 边；built at `9c31aae5bf79` | code-review-graph 2.3.8；最终 build 后以 status 口径记录；始终显式真实仓库根，缓存仍被 Git 忽略 |
| 真实标准/专家 claim 验收 | NOT RUN / BLOCKED | U05 缺失，不用合成结果替代 |
| 前端、浏览器、宽窄屏专项 | NOT RUN | 本阶段无前端改动，后端 API 用真实 HTTP 验证；不增加宽窄屏专项 |
| Linux/native、容量/生产部署 | NOT RUN | 不属于本轮软件结果，分别受 U01–U04/U07 及后续阶段约束 |

第一次开发专项的两个失败来自测试语料包含两个同号条款、以及 auto 测试用默认 5 条上限却期望同时看到两个库；已分别保留正确的唯一编号场景和显式 20 条测试上限，并通过后续专项。发现的新增长行/导入排序问题也已修复。没有放宽实际接口或业务指标来迁就测试。

### 合成指标与固定分母

| 指标 | 结果 | 分母/说明 |
|---|---:|---|
| 标准号 Top-1 | 100% | 5 / 5 精确标注问题 |
| Recall@5 | 1.0 | 10 个有答案问题的相关条款召回宏平均 |
| MRR@10 | 1.0 | 同上 10 题，第一相关分片名次；无命中为 0 |
| 无答案处理 | 100% | 8 / 8 无答案/权限/限制问题 |
| 禁止条款命中 | 0 | 跨用户诱导/管理员私有访问等场景 |
| 引用准确率 | N/A | 18 个实际标准性事实、0 个专家复核标签 |
| 条款幻觉率 | N/A | 同上；不能因返回原文就声称人工支持判定已完成 |

ranking=true/false 的合成结果相同，未新增复杂检索。Top-k 先按返回分片取范围，再计算条款集合，避免分片去重抬高结果；无答案响应不能夹带 standard_facts。所有标准性 claim 必须完整、按文字/引用 hash 绑定人工复核，未标全时保持 N/A。详细输入格式、阈值与退出码见阶段 3 契约。

## 收敛审查

采用 code-convergence-review 的 audit × convergence，仅审查本阶段差异；排除依赖、生成文件、图缓存、历史无关债务。Ruff 0.15.12，规则配置 `backend/ruff.toml` SHA256 为 `10ab7e1cb036aac659ddbe58ced045504ed0c79cdcc66f7ac2fde8d8aeb81826`。静态图用于候选范围，真实 HTTP 和测试提供动态入口证据，不以图统计宣称完整运行覆盖。

事实：新增一个生产检索模块、三个读取端点与一个状态写入端点；新增数据库/向量库/外部依赖均为 0。授权根、许可、catalog revision 和来源正文各只有现有的一条权威路径；SQL/JSON 两条候选读取共享已筛选的 ID 集合与同一固定 generation，不构成第二个业务真相源。排序/关闭开关和 SQLite 故障分支均有可运行验证，未留下本轮未用占位模块。

结论：本阶段差异未发现需要跨阶段合并/删除的阻塞性收敛问题。保留 metadata 线性扫描和每次读取 hash 复核，复杂度随资料量/保留 generation 增长；源码有 ponytail 注释与 U07 升级条件。此结论限于当前 Windows 软件/合成验证，不声称生产容量、真实文档相关性或人工判定已通过；没有跨历史窗口的复杂度改善结论。

## 回滚与下一步

1. 设置 NDT_SEARCH_ENABLED=false 并重启 Gateway，关闭新检索；或设置 NDT_SEARCH_RANKING=false 仅关闭融合排序。
2. 保留 catalog、所有 generation/源页/条款、当前 license 和 status policies；已有引用仍可按当前许可读取。需要切换版本时沿用 activation 与最新 revision，不删除旧快照。
3. 必要时回退本阶段 Router/检索入口；不得恢复已撤销许可或把旧状态快照重新当作当前状态。旧 Knowledge 默认搜索保持原行为，历史数据没有破坏性迁移。
4. 用户提供 U05 授权资料、版本/状态来源并指定专家后，冻结至少 100 题真实集与完整 claim 标签，再验真实检索/引用/幻觉指标。
5. 不自动进入阶段 4；阶段 4 的正式格式验收仍需 U03，其他材料门槛按台账保留。
