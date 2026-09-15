# 阶段 8 候选成果与复核契约

当前为 ndt-candidate-v1 / ndt-phase-8；U04/U05/U06 和真实分析验收未关闭。
用户于 2026-09-15 明确先按计划章节制作候选模板，保留待确认项。
本阶段启动交付不表示正式报告、批准或定稿能力已完成。

## HTTP 操作

所有路径相对 `/api/ndt`，沿用真实账号、项目 owner 及 Cookie/CSRF。
写操作需要 `Idempotency-Key`，客户端不能指定 owner、reviewer 或状态。

| 操作 | 输入与结果 |
| --- | --- |
| POST /projects/{project_id}/deliverables/candidate | `{kind: plan或report}`；返回既有 Deliverable draft，复用创建幂等记录 |
| GET /deliverables/{id}/readiness | 当前 head version、version_id、全部历史 reviews、current_reviews、阻塞项；can_approve/can_finalize 固定 false |
| POST /deliverables/{id}/review | expected_version、version_id、content_hash、非空 findings；服务端记录本人身份、标题、时间、版本/hash，保持 draft |
| POST /deliverables/{id}/approve 或 /finalize | expected_version；先授权对象，再返回 409 ndt_materials_required；不写审批/幂等/状态记录 |
| GET /deliverables/{id}/versions/{version_id}/export?format=md或docx | 读取指定不可变版本；草稿标识、版本 ID、原内容 SHA256、未关闭材料；不使用当前可变标题；X-Content-SHA256 为实际下载字节 hash，Cache-Control: no-store |

复核是针对指定草稿的意见记录，不是批准、签章、专家认证或全部 findings 已解决。
复核和编辑共用 head revision 的数据库条件更新；复核成功也使 revision 加一，
但不创建内容版本。故 head version 和内容 version_number 可能不同，内容版本号可有间隔。
消费端先 GET readiness 或 Deliverable head，使用当前 version 做后续写入。
相同幂等键/请求返回原响应，旧 revision、新请求体复用键或不匹配 hash 返回 409。
旧复核永久保留；任何编辑都会创建新内容版本，current_reviews 不包含旧版本复核。

## 当前边界

- 复用阶段 1 的自由文本草稿；正文不能被系统当成权威软件结果、标准证据或真实签署。
- 候选方案覆盖概况、目的范围、依据、设备校准、方法测点、流程质控、待确认项及签署占位。
  候选报告覆盖计划所列十类章节。未知现场事实和签署字段保留待确认。
- 导出核验内容 hash。NDT 调用旧 Word 构建器时传 allow_images=False；本机路径、
  evidence:// 和网络图片均不解析，独立图片行保留“图片未嵌入”占位。
  旧业务默认 allow_images=True 不变，NDT 不借用旧 Evidence 图像授权。
- 草稿导出为只读即时生成，固定正文版本；不是已登记的正式 Export/Artifact。
  DOCX ZIP 容器时间可以变化，不承诺逐字节可重现；以每次响应的字节 hash 为准。
- 候选签署表保持待确认，不把复核事件自动写入已冻结正文。真实复核身份和意见
  从 readiness 的版本化审计记录读取。导出失败不改变内容、状态或版本。
- 尚未实现正式结果字段绑定、证据许可/状态变化提示、授权结果图表、数值舍入、
  正式导出登记及批准/定稿状态机。它们须在材料和对应上游契约验收后接入；
  不提供跳过门槛的配置开关，不以自由文本或测试替身关闭业务验收。
- NDT Agent 现有工具没有 review、approve、finalize 或 export 操作；本次不扩大工具范围。

## 数据与验证

仅新增 ndt_deliverable_reviews，复合外键绑定 owner/project/deliverable/version。
复核记录与幂等响应、head revision 同一事务提交。不修改旧表结构或旧业务数据。
共享编辑函数增加 draft 状态条件，禁止覆盖未来的 final/approved 内容。
升级仍为 expand-only，运行 `tests/test_ndt_stage4.py` 验证旧 schema 升级。

运行 `tests/test_ndt_stage8.py`、既有 NDT/Word/权限回归，以及
`python scripts/ndt_baseline.py ndt-startup --label stage8-http-final`。
后者用真实 Cookie/CSRF，生成两份候选 DOCX 到忽略目录
`.tools/ndt-stage0/stage8-docx/`，供逐页渲染检查。
阶段证据及剩余门槛见 [阶段报告](../../docs/ndt/stages/08-report.md)。
