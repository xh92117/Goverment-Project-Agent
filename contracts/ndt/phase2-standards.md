# 阶段 2：标准资料与 generation 契约

执行计划 v2.1.0；本契约不修改阶段 1 schema_version。真实标准验收仍依赖 U05。合成示例不能用于工程判断。

## 存储与兼容

- 标准采用现有 `KnowledgeIndexEntry.metadata.ndt`；标准枚举、许可校验和条款分块在 `app.ndt.kb`，Harness 无反向依赖。
- 旧 JSON/SQLite、科研分块和现有 Knowledge API 保持原行为。旧条目通过 `legacy_standard_metadata` 读取时，缺失的状态、来源 hash 和页码为 `unknown`；不会推断为现行。
- 私有目录：`Paths.user_dir(authenticated_owner)/ndt/standards`；公共目录：`Paths.base_dir/ndt_public/standards`。均不在通用 Knowledge 根、Project 文件或 thread/sandbox 路径内；不自动迁移旧资料。
- 通用 Project 的自定义根目录不能与上述 NDT 保留目录重叠（包含祖先/子目录），以免借旧文件 API 绕过许可。正常独立项目目录不变；历史上覆盖整个用户数据根的自定义项目需改用独立目录。
- 每个 generation 包含 `index.json`、现有 SQLite 索引、源页快照和条款文件。`catalog.sqlite3` 的单一 active 指针为发布事实来源。普通 JSON 和 SQLite 两文件替换不是发布操作。
- `source_format=ndt-pages-v1`：source_sha256 是接收并校验后的页列表的规范 JSON UTF-8 hash，不冒充 PDF/Word 原件 hash。本阶段入口接受已提取文本和可选真实页码，不调用 PDF/OCR/远程提取器；U05 实际资料到位后核验真实版式与提取流程。

## 元数据与条款

导入提供 `metadata`、`pages=[{page: integer|null, text: string}]`、`base_generation: string|null`，可选 `chunk_chars`（1000–20000，默认 8000）。单页最多 200000 字符、单次最多 1000 页且总计最多 2000000 字符。页面编号需有来源，不明用 null。

metadata 必填标准号、edition、title、source 和 license；method 固定 impact_echo。状态为 unknown/current/superseded/withdrawn；已知状态必须提供 status_source 和 status_checked_on。支持 effective_on 和 replaces（历史 standard_id 列表）；关系为录入事实，不能据此自动确认另一版本现行。

条款按明确的数字编号、附录、表图标题边界切分，保留 ordinal/part、number、parent_clause、annex、实际覆盖页列表及 page_status。同名标题具有不同 ID；跨页延续合并；过长条款保持分片顺序。无可靠编号的正文保留为 preamble，不赋予科研章节含义。Markdown 表格内容保留；本阶段不抽取独立图片资产。

同一个 generation 不重复加入相同标准号/edition。新增版本时用 base_generation 复制已通过的历史资料并追加新版本；不提供 base_generation 表示构建完整替换版本。standard_id 标识标准号/edition，完整的内容引用必须同时绑定 generation 与 source_sha256，不能仅用 standard_id。

## 许可

license 包含 `store_full_text/display/snippets/export/external_model/external_embedding` 六项许可、`snippet_chars`（1–2000，默认 240）以及必填 authorization_source。六项默认 false。

- 没有全文保存许可时，带正文的导入在写盘前拒绝；允许只登记 metadata。
- 应用显示、片段、导出、模型读取分别检查相应用途；片段受字数上限约束，标题不作为绕过字数上限的附加文本。
- 阶段 2 所有构建均只使用现有本地 Feature Hash，不调用外部模型或 embedding；external_embedding 只是授权上限，不启用外部传输。
- 每次正文读取重验当前许可。许可修订覆盖所有历史 generation 中的同一 standard_id；有效权限为原始许可与当前许可的交集，不借回滚恢复已撤销的权限。
- 许可变窄不删除历史档案；内容读取立即按新许可限制。要求物理删除已留存资料时需另行确定保留义务与不可逆删除范围。
- 在旧 generation 基础上构建新版本时，也会拒绝复制全文保存许可已撤销的条款。
- 通用 Agent Knowledge 工具和旧文件下载不能访问专用目录。应用层 `read_clause(..., purpose="external_model")` 为后续受控工具提供授权入口；阶段 2 不注册 NDT Agent 或问答工具。

## HTTP

所有端点以 `/api/ndt/standards` 为前缀；scope 为 private（默认）或 public。身份来自可信服务端上下文；public 写入沿用管理员检查，public 读取允许已认证用户；管理员不读取他人 private 数据。

| 方法/路径 | 行为 |
|---|---|
| GET 空路径 | 活动 generation、revision、版本元数据和构建记录；可传 generation 核对历史/待发布版本 |
| POST /builds | 导入并构建，返回 generation/status；不自动发布 |
| POST /activation | `{generation, expected_version}`；激活或回滚到已通过版本 |
| GET /{standard_id}/clauses | 必传 generation；返回条款定位信息，不返回正文或标题 |
| GET /clauses/{clause_id} | 必传 generation；按 display 许可读取 |
| GET /clauses/{clause_id}/export | 必传 generation；按 export 许可输出条款 JSON，非阶段 8 DOCX 导出 |
| PATCH /{standard_id}/license | `{license, expected_version}`；修订当前许可 |

所有写入必带 Idempotency-Key，按 owner/操作/所在库隔离。激活和许可修改共用单调 revision，避免回滚后的 ABA 版本冲突。相同 key 和请求重放；换请求返回 409。错误身份/ID 返回 404，许可拒绝 403，契约错误 422。I/O 错误不伪装成功；失败原因类型保留在构建记录中，不记录正文。

## 发布、读取与故障

1. 持久登记 incomplete，再写唯一暂存目录。意外退出可遗留 incomplete，表示尚未通过质量检查，不冒充运行中/可续算。
2. 同步已有 SQLite，禁止外部 provider；检查索引非空、ID/条款路径唯一、条款正文完整且未被索引配置截断、JSON/SQLite 完整一致、SQLite integrity_check；关闭连接并 checkpoint，保存 quality.json，fsync 文件及 Linux 目录，保存完整文件 hash manifest，标记 ready。
3. 发布前复核 manifest；通过 SQLite BEGIN IMMEDIATE 和 expected_version 事务性修改单一 active 指针、revision、幂等响应。至少两个进程竞争只能一个成功。
4. reader 只解析一次 generation；后续文件和条款都读取该不可变目录。SQLite 查询使用 readonly=True，禁止修改已封存索引的 journal/schema。损坏不回退到其他版本拼接内容。
5. 构建失败标记 failed；崩溃残留 incomplete 可以保留调查，用新幂等键重建。旧目录、失败记录和引用全部保留，当前阶段不提供自动清理。

回滚用 activation 指向上一 ready generation，expected_version 为最新 revision；不删除新版本，不绕过当前许可。代码回退时关闭新 Router 和 UI 入口，保留 catalog 和全部 generation。

阶段 3 再实现精确检索、Evidence Pack、排序与真实 Golden 评测；阶段 7 再注册 Agent 工具。当前 UI 只提供元数据、文本导入、版本核对与发布，粘贴文本页码明确 unknown。
