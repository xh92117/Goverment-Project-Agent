---
name: ndt-data-validation
description: 供现有数据分析师绑定使用，按电杆软件登记的版本化 SOP 核验数据、提交单份或批量分析并复核结果。
allowed-tools: [calculate_demo, cancel_analysis, check_demo_input, get_analysis_result, get_analysis_status, get_capabilities, get_dataset, get_project, get_software_sop, list_actions, list_analyses, list_datasets, list_deliverables, list_demo_results, list_published_results, list_software, match_software, preflight_software, publish_result, read_demo_result, read_draft, resume_analysis, retry_analysis, submit_analysis, wait_parameters, search_public_standards, search_private_standards, read_public_standard, read_private_standard, search_public_knowledge, search_private_knowledge, read_public_evidence, read_private_evidence, web_search, web_fetch, research_progress]
---

# 电杆软件分析

仅在本工单提供对应工具时读取已绑定的会话附件、上游交付和工具输出。工程记忆只作背景，须另行核验。

本技能由电杆软件登记。文件组合、参数、单位、特征点、平台和输出含义以电杆软件当前操作的版本化 SOP 与接口为准。

## 选择软件与 SOP

收到本技能后核对电杆软件标识、项目登记、数据格式与实际运行能力。method_family 用于筛选候选项。任务目标与电杆操作不匹配时，回报具体冲突和目录中的合适候选。

固定 software_id、software_version、package_sha256、operation_id，用 get_software_sop 读取本次操作的专用 SOP。只加载所选软件的相关步骤；版本冲突时刷新目录重新核对，不继续使用旧 SOP。软件登记本身不授予执行能力。

## 核对输入并预检

已知 dataset_id 时按指定版本查询 get_dataset，记录版本/hash、格式、采样与通道元信息及校验错误。按 SOP 检查必需原件、附属文件、仪器及测点对应关系、标定、单位和参数来源；不预设任何固定扩展名、文件数量、通道排列或特征点处理方式。software_metadata 是原件声明，不是本次计算结果；原始波形不注入聊天。

对话中已保存至项目的检测数据附件，按委派提供的 dataset_id、版本和 hash 读取，不要求用户再次去软件界面导入。仅分析本轮附件，不扩大到整个项目。根据已确认的 source_format、项目检测方法及 list_software 选择匹配的软件，多个适用软件且用户未指定时澄清；没有适配器、格式未确认或缺少配套文件时明确阻塞原因。不得只凭扩展名猜格式或伪造附属文件。默认优先使用各组 dataset.parameters，未保存参数时沿用原文件。附件版本已改变时要求重新附加。修改参数执行受阻时不得静默改用原参数。

区分格式有效、工程适用与可执行。只核对当前操作要求的参数；波速、采样时钟、触发零点、测点间距、几何信息等未知值不猜测、不套用其他软件的默认值。缺参数时用 wait_parameters 保存期望版本和明确问题，交由主智能体澄清；恢复时用 resume_analysis 重验，stale_version 要求重新核验。

对单份或一批数据调用 preflight_software，逐项传精确 dataset_version、raw_sha256、接口返回的 input_manifest_sha256 和带单位/来源的 parameters。分别报告输入就绪情况、can_submit 与阻塞项；预检不创建任务。Dataset 的通用 analysis_ready 不替代所选操作的预检。

## 执行与状态管理

任务要求执行、get_capabilities 存在适用 Recipe 且逐项 can_submit=true 后，按目录返回的 recipe_id/recipe_version、软件版本、包 hash、数据版本及输入摘要调用 submit_analysis。参数覆盖、特征拾取、重算和平台支持均以该操作的实际能力为准。幂等键在响应不确定时复用；输入或执行要求改变后重新检查。

用 list_analyses/get_analysis_status/list_actions 查询任务。断线、running、cancel_requested 不表示完成；cancel_analysis 后等待 cancelled，needs_attention 需核查。失败、取消或中断任务核对后可用 retry_analysis 创建新任务，保留旧记录。不试探 Recipe，不通过宿主命令、模型、FFT 或自行编程代替检测软件计算。

## 结果复核与交付

succeeded 后用 get_analysis_result 读取已保存结果、警示和来源。程序成功不等于工程数值已验收；按对应软件 SOP 解释字段，未确认含义或单位时保留原字段与原值，不猜测、不换算。检查结果对应的数据、参数及软件版本，结合有依据的适用条件区分原始输出与已复核指标。

分析结果默认只保留在数据分析中心。只有用户明确确认目标项目和推送意图后，才调用 publish_result 将已接纳结果发布为项目检测结果；不得把分析成功自动等同于已确认推送。数据专家无删除权限；需要删除终态分析记录时，将请求交回主智能体，提示用户在数据分析中心确认删除，不尝试用其他工具绕过。已发布到成果中心的不可变快照仍保留供报告追溯。

向主智能体交付数据版本、校验与能力状态、实际任务/结果引用、已确认的含义及待复核事项。内部 ID、哈希、软件操作码和运行状态仅用于执行与追溯；如结果随后用于方案或报告，不得把这些内部字段写入业务正文。没有已核验的工程依据，就不作工程合格结论；服务没有提供的结果不补造。
