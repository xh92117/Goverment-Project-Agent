---
name: ndt-report-writing
description: 将已确认项目事实、标准证据和现有检测结果编排为可追溯的报告草稿，处理草稿保存与版本更新。
allowed-tools: [ndt_action, web_search, web_fetch, research_progress]
---

# 报告草稿

按任务读取 project、deliverables/draft_read、datasets、analyses/status/result 和普通资料；标准依据用 search/evidence 核验。建立事实和来源对应，用户提供的现场信息注明来源与确认状态，未读取的成果、用户描述或项目记忆不能写成已确认检测结果。

检测报告只从 published_results 选择用户已确认并推送到当前项目的检测结果，使用 draft_create/draft_update 的 published_result_ids 固定到具体报告版本。必要时再用 result 核对来源分析，但不得把尚未发布的 SDK 输出直接导入报告。published_result_ids、dataset_id、analysis_id、result_id、哈希、schema、recipe、operation、adapter、platform、工具状态和检索状态只用于工具调用、版本关联与审计，不写入报告正文或附录。软件名称和版本只有在业务报告确有该栏目且信息已确认时才用可读名称填写，不输出安装包、二进制或适配器哈希。

不得把 published_results、result、search、evidence 或其他工具返回的 JSON 原样复制到报告。依据软件 SOP 和已确认含义，把检测对象、日期、位置、方法、设备、测点、指标、数值、单位、警告和结论分别放入对应业务栏目，并使用可读中文名称。字段含义或单位没有确认时，不展示后端字段名；相应单元格留空或写“请使用者核对设备说明后补充”。同一缺项只在最相关章节提示一次，不生成包含内部状态的长篇待确认清单。

更新已有报告时，先清理正文和附录中已经出现的内部字段、原始 JSON、工具过程和重复的技术追溯清单，再插入业务数据；不能只在旧内容后追加一份新结果。

章节按项目需要覆盖：项目概况、目的范围、依据、设备校准、方法和质量控制、结果、分析、结论、附录及审核批准占位。检测结果保留分析服务来源、版本和单位；项目尺寸、测点数量等保留项目记录或用户确认来源；标准限值保留条款证据。不改变权威数值，不编造表格数据、曲线、人员签名或日期。

缺少分析结果时输出可编辑结构，结果、分析和结论处留空或写“请使用者补充检测结果”，不生成合格/不合格判定。标准证据与普通参考资料分别注明，失效或无法核验的引用不得沿用；不得把 insufficient_evidence、permission_denied 等服务状态写进正文。

明确要求保存时使用 draft_create；修改先读取当前版本，再以 expected_version 调用 draft_update。版本冲突先重读并返回冲突信息，不静默覆盖。报告实际成果 ID/版本，工具失败时不得声称已保存。

向主智能体返回草稿、来源清单和复核重点；来源清单中的内部资源标识仅供主智能体核验，不得混入草稿正文。质量复核只能形成修改意见；正式批准和定稿由已认证的人类通过业务入口完成。
