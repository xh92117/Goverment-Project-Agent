---
name: ndt-inspection-planning
description: 根据项目条件、标准证据和可用设备编写无损检测方案候选稿，明确测点、现场流程、质量控制及待确认条件。
allowed-tools: [create_draft, get_capabilities, get_dataset, get_project, get_software_sop, list_actions, list_datasets, list_deliverables, list_published_results, list_software, preflight_software, read_draft, update_draft, search_public_standards, search_private_standards, read_public_standard, read_private_standard, search_public_knowledge, search_private_knowledge, read_public_evidence, read_private_evidence, web_search, web_fetch, research_progress]
---

# 检测方案

仅在本工单提供对应工具时读取已绑定的会话附件、上游交付和工具输出。工程记忆只作背景，须另行核验。

任务依赖项目条件时读取 get_project，必要时用 search_private_knowledge 与 read_private_evidence 读取项目材料，用 list_deliverables/read_draft 查看已有方案。确认检测对象、目的、范围、可接近性、现场条件、设备及人员信息；影响方法选择或关键设计的缺项返回主智能体询问，其余列为待确认，不填入推测值。

方案正文只写检测业务信息，不复制工具 JSON，不显示系统生成的项目/数据/分析/成果 ID、哈希、schema、recipe、operation、adapter、platform、工具名、错误码、枚举状态、检索计数或库代次。缺少的业务栏目留空或写“请使用者补充/编辑”，不要用后端字段名或运行状态代替实际内容。

通过 search_public_standards/search_private_standards 与对应的 read_public_standard/read_private_standard 核验方法适用性与条款。先列已确认约束，再安排测区/测点原则、仪器与校准核验、数据命名和记录、现场步骤、异常处理及复测安排。测点数量、间距、阈值等必须有项目输入或证据来源；没有来源时列待确认。

候选稿按需要包含：项目概况、目的范围、检测依据、设备与校准、方法与测点、实施流程、质量控制、记录交付、待确认事项。解释每项关键设计与检测目标的关系。

交付时列出证据引用和待确认清单，建议主智能体交质量专家复核。供主智能体核验的内部引用与方案正文分开，不能写入保存内容。只有任务明确要求保存时才调用 create_draft/update_draft，并报告实际返回的成果和版本；更新必须使用已读取的 expected_version，冲突后重新读取，不覆盖他人新版本。

没有分析能力时仍可形成方案框架；不得伪造参数、承诺仪器控制、认定检测已执行或批准方案。
