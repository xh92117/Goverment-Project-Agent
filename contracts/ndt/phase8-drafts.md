# 阶段 8 候选成果草稿契约

当前为 `ndt-candidate-v1`。方案和报告保持草稿；U04/U05/U06 与真实 Linux 分析验收尚未关闭。用户已要求删除复核意见、批准和定稿流程。

## HTTP 操作

所有路径相对 `/api/ndt`，使用真实账号、项目 owner 和 Cookie/CSRF。写操作需要 `Idempotency-Key`；客户端不能指定 owner 或状态。

| 操作 | 输入与结果 |
| --- | --- |
| POST /projects/{project_id}/deliverables/candidate | `{kind: plan或report}`；创建模板草稿 |
| POST /projects/{project_id}/deliverables | `kind`、`title`、`content`、可选 `analysis_result_ids`；创建草稿及首个不可变版本 |
| GET /projects/{project_id}/deliverables | 列出本人项目成果 |
| GET /deliverables/{id} | 当前草稿 head 与正文 |
| PATCH /deliverables/{id} | `expected_version`，可修改 `title`、`content` 或 `analysis_result_ids`；每次成功修改创建新版本 |
| GET /deliverables/{id}/versions；GET /deliverables/{id}/versions/{version_id} | 历史版本、内容 hash 及该版本关联的结果 ID |
| POST /deliverables/{id}/versions | `expected_version`；创建内容及关联结果相同的新版本 |
| GET /deliverables/{id}/versions/{version_id}/export?format=md或docx | 导出指定不可变版本；标明草稿、版本 ID、内容 SHA256 和尚未关闭的材料门槛 |

`analysis_result_ids` 必须属于同一 owner 和项目且已接纳。省略 PATCH 中该字段会继承前一版本；传空数组会清空关联。重复或越权结果 ID 被拒绝。导出附录只列厂商原始字段和来源，不据此推断单位、舍入或工程结论。自由文本正文不会因关联结果而变成权威数字。

同一幂等键及同一请求返回原响应；旧 `expected_version` 或复用键但请求体变化返回 409。下载响应包含实际字节的 `X-Content-SHA256` 和 `Cache-Control: no-store`。

## 边界与验证

- 候选方案与报告保留未知现场事实的待确认项。未获材料确认前只提供草稿，不能表示已签署或正式工程结论。
- DOCX 导出不解析本机路径、`evidence://` 或网络图片；图片占位保留。导出不改变内容或状态。
- `review`、`approve`、`finalize` 和 `readiness` 路由已删除；既有数据库复核表仅保留迁移兼容性，不构成当前流程。
- 真实标准的 EvidenceRef 版本绑定、数值字段映射、单位、舍入、模板和独立 Golden 仍须在 U04/U05/U06 材料齐备后完成，不能用合成结果关闭正式验收。

回归入口为 `backend/tests/test_ndt_stage8.py` 和 `backend/tests/test_ndt_native_analysis.py`；阶段记录见 [阶段报告](../../docs/ndt/stages/08-report.md)。
