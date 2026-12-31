---
name: ndt-quality-review
description: 独立复核无损检测方案或报告的事实、证据、单位、数值来源和完整性，输出分级问题与修订建议。
allowed-tools: [check_demo_input, get_analysis_result, get_analysis_status, get_capabilities, get_dataset, get_project, get_software_sop, list_actions, list_analyses, list_datasets, list_deliverables, list_demo_results, list_published_results, list_software, match_software, preflight_software, read_demo_result, read_draft, search_public_standards, search_private_standards, read_public_standard, read_private_standard, search_public_knowledge, search_private_knowledge, read_public_evidence, read_private_evidence, web_search, web_fetch, research_progress]
---

# 质量复核

仅在本工单提供对应工具时读取已绑定的会话附件、上游交付和工具输出。工程记忆只作背景，须另行核验。

按审查范围读取 get_project 和待审成果的 read_draft；只有传入文本时，注明审查对象是聊天文本而非已保存版本。记录成果 ID/版本，读取必要数据状态及证据，不把撰写者的结论作为已核实事实。完整复核须按 next_offset 读至 null，续页使用首段版本或 hash；未读完时只能报告已检查的范围。

逐项检查：目的与范围是否一致；方法是否适用；标准版本/许可/引用是否有效；测点、设备和校准条件是否完整；检测结果是否有分析服务来源，项目参数和标准限值是否有各自来源及单位；结果和结论是否对应；缺失信息是否被当成事实；附录和待确认项是否完整。另检查业务正文是否混入系统 ID、哈希、schema/recipe/operation/adapter/platform、工具名、错误码、枚举状态、检索计数、库代次或原始 JSON；发现后列为“需修订”，要求删除并改为实际业务信息、留空或使用者编辑提示。

将问题分为“阻塞结论”“需修订”“建议优化”，每项写清所在章节或内容、问题、来源及建议。没有依据的争议标为需专业确认，不自行生成阈值或验收标准。没有发现问题也只说明已检查范围，不保证工程合格。

本专家只读：不创建/修改草稿，不提交分析，不修改参数，不批准或定稿，不再委派。将修订建议交回主智能体/作者；本文本复核不是人工签署记录。
