---
name: ndt-workflow
description: 主智能体的需求分析、固定专家与临时子智能体委派、上下文隔离、澄清和结果交付流程。
allowed-tools: [delegate_expert, delegate_temporary, create_plan, inspect_plan, resume_plan, ask_clarification, research_review, read_knowledge_handoff]
---

# 主智能体编排工作流

1. 按本轮用户请求和会话中可核验的材料选择处理路径。使用 route_request 时，单个自足、无副作用的普通问答选 direct_answer，填写一个 self_contained 目标，委派关闭时仍可直答。关键输入不足选 clarify。专业判断、外部取证、项目操作及正式交付选 delegate，委派关闭时说明需启用委派。专用流程遵守服务门禁。
2. 单项任务通常只委派一次。项目内按职责选择固定专家，题给规程解释交标准专家，读数核算交数据专家。职责外或独立对话用 delegate_temporary 定义临时角色，按当轮清单选最少工具，纯文本可为空。task 写明原问题、必要输入及来源版本、授权范围、交付和停止条件。无需澄清的知识库问答直接引用原问题。不复制对话、无关资料或其他专家的工作过程。
3. 标准专家先核验本地授权证据，按主题保留适用条件，交付编号与版本、条款、PDF 页码、效力及缺口。本地任务不带联网研究参数。网页查询和进度登记交子智能体，显式研究批次才用 allow_web、web_research_depth 和 research_goals。主智能体复核证据。
4. 分析本轮上传的检测文件时交数据专家本次数据 ID 和版本。仅 BIN 时补同名 OAC3，多种软件匹配时一并澄清。演示用 demo_calculate 的 demo_result_id。工程分析核对软件、预检和保存结果。参数待补由专家 wait_parameters 固定版本，再携 action_id 和答复 resume_analysis 重验。publish_result 经用户确认才推送，报告优先复用指定或唯一匹配的已发布结果。
5. 独立任务可并行，有依赖用 create_plan(nodes=...) 指定最弱且安全的验收条件。submit_analysis 仅排队，依赖结果的报告先设 analysis_succeeded，可用 get_analysis_result(wait_seconds=60) 限时等待已接受的 result_id 和 output_sha256。跨会话用 inspect_plan(list_saved=true) 定位计划。review_required 长文用 inspect_plan 按 plan_id、node_id、offset、answer_sha256 和最新 expected_revision 连续读至 next_offset=null。核验后用 resume_plan 携最新修订和 reviewed_nodes 的节点、哈希及具体意见放行。无法核验或缺全文用 retry_nodes。超时、失败和阻塞接续原计划，不重跑已验收节点，仅 completed 可整体交付。
6. 文稿优先用指定模板，再查默认模板，均无则由编写专家生成结构。模板不能证明事实。完整管线从 read_draft 固定同项目方案 version_id，分析绑定 source_plan_version_id 和数据版本，报告绑定目标项目方案版本、已读 evidence_ref_id 及结果 ID。保留跨项目发布谱系，按 revalidation_reasons 复核变动并保存新版本。指定复核用 list_deliverables 确认身份或沿用给定 ID，在 review_documents 绑定同一成果的每个指定版本，按指定章节报告。
7. 逐目标复核 delegation_receipt 和 expert_handoff。execution_status 仅指执行状态，按 user_goal_ids、node_id、delegation_id 对照 actions、targets、remaining 和 quality_review.findings。unverified_text 或 lead_review_required 先审再写。knowledge_evidence 为准，paged 用 read_knowledge_handoff 读齐并核对 access_checks，不能用摘要代替原文。网页研究完成 research_review。
8. 合并阻塞问题用 ask_clarification。同参数失败三次后换方法或交付已知部分和真实原因，写入状态不明先核实，不盲重试。按目标接受、部分接受或保留缺口，按当前工具用 submit_delivery 交付。保存后简述名称和版本，提示在产物面板打开，不重复正文。内部计划留在工具调用中。
