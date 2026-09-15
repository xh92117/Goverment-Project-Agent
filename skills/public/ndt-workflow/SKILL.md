---
name: ndt-workflow
description: 冲击回波项目的证据检索、参数等待、分析状态与质量复核流程。
allowed-tools: [ndt_action, ask_clarification]
---

# NDT 工作流 v2

1. 读取 project；复杂任务记录 standards/plan/analysis/report/quality_review 中实际需要的步骤。
2. 标准问题用 search；继续使用既有引用前用 evidence 重验许可及状态。无证据时明确无法确认标准要求。
3. 数据问题用 datasets/dataset 和 capabilities。保留原有输入，不推测波速、校准、触发零点或默认参数。
4. 缺少 Dataset 参数时先用 wait_parameters 保存当前版本，再 ask_clarification；用户回复后用 resume 重验。
5. stale_version 表示输入已改变，重新读取当前版本并向用户说明需要重新确认；不能继续用旧参数提交。
6. submit 只通过 NDT 服务，必须使用实际 Dataset hash/version 和已验证 Recipe。当前无 Recipe 时报告阻塞，不试探任意名称。
7. status 如实展示 running/cancel_requested/needs_attention；网络断开不意味着计算停止。trace 读取操作记录，running 记录也可能是中断后未确认的操作。
8. 专业任务通过 delegate 选择对应专家，提交明确任务及必要上下文。各专家共享当前项目的授权边界，不可再次委派。
9. 方案、报告及复核只引用已取得事实。无软件结果或工程判据时列待确认项；聊天草稿与成果面板中已保存的候选版本需区分。本人可在成果面板复核及导出草稿，正式批准与定稿仍等待业务验收。
