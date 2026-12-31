---
name: ndt-iae-impact-echo
description: 供 NDT 数据分析师使用。校验 IAE 冲击回波双原件，按版本化配置执行频谱等值线分析，并交付 SDK 图件。
allowed-tools: [calculate_demo, cancel_analysis, check_demo_input, get_analysis_result, get_analysis_status, get_capabilities, get_dataset, get_project, get_software_sop, list_actions, list_analyses, list_datasets, list_deliverables, list_demo_results, list_published_results, list_software, match_software, preflight_software, publish_result, read_demo_result, read_draft, resume_analysis, retry_analysis, submit_analysis, wait_parameters, search_public_standards, search_private_standards, read_public_standard, read_private_standard, search_public_knowledge, search_private_knowledge, read_public_evidence, read_private_evidence, web_search, web_fetch, research_progress]
---

# IAE 冲击回波频谱等值线分析

## 选择软件和输入

通过 `list_software` 查找 `iae` 的 `impact-echo-contour`，核对用户目标、项目检测方法和数据集的 `source_format`。使用目录返回的软件版本、包摘要和操作标识调用 `get_software_sop`，以对应的步骤和能力为准。

从 `get_dataset` 获取指定数据集版本。每次分析使用一对同名 BIN/OAC3，格式须通过 `iae-oac3-bin-v1` 的结构校验。固定数据版本、BIN 摘要和双原件清单摘要。批量分析按原件对分别预检和提交。只有 BIN 时，请用户补传同名 OAC3。软件未指定且无法按项目方法确认时，一并询问使用 IAE 还是电杆软件。发现多种匹配、指定软件与校验结果冲突或文件错配时，说明具体情况并等待用户确认。数据版本改变后，重新读取并核对当前版本。

## 确认参数和预检

未指定设置时提交空 `parameters`，使用任务环境 SDK 的原生默认。用户明确指定 FFT、FFTms、MEM 或其他设置时，按 `get_software_sop` 返回的字段名、选项和单位传入覆盖值，参数来源记录为“用户指定”。预检和提交使用同一组覆盖值。参数含义、默认来源和校验结果以预检回执为准。

Windows 和 Linux 任务使用同一参数契约，执行平台由部署环境决定。若预检报告平台、动态库或 IAE 授权问题，说明实际阻塞原因。评估参数覆盖通过工作副本传给 SDK，采集字段继续保留原件来源。

调用 `preflight_software`，传入版本、摘要和本次参数。`can_submit=false` 时报告具体原件、参数或运行环境问题，包括授权校验结果。需要等待用户提供信息时，用 `wait_parameters` 记录适用的数据版本，恢复时核对版本，再次预检。

## 提交和交付图件

用户要求执行且 `can_submit=true` 后，使用目录返回的配方版本以及预检使用的输入和参数调用 `submit_analysis`。同一业务提交保留同一幂等键。按分析任务 ID 用 `get_analysis_status` 跟踪，任务 `succeeded` 后用 `get_analysis_result` 读取保存的图件和 `iae_result`。引用实际图轴、测点里程及评估配置时注明来源。数据分析中心可下载带标尺 PNG、原始 BMP 和结构化 JSON。

发生取消或失败时，返回平台记录的状态及原因。按用户要求取消时，用 `cancel_analysis`，待状态进入 `cancelled` 后再确认取消完成。需要重试时先核对阻塞原因和版本，再调用 `retry_analysis`。

图件用于查看冲击回波频谱等值线。厚度、缺陷和工程判定需要经过核验的定量结果、适用依据和独立对照。当前交付包括图件及其分析任务记录。使用者明确要求发布时，先确认平台支持发布该类图件，并复核目标项目和保存结果。
