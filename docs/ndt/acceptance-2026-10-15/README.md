# 离线验收准备（2026-10-15）

先复制并填写 [SDK 模板](sdk-inputs.template.json) 中一个样本的独立参考结果、单位、容差和复核人。模板不启动任务，未知值保持为空；不要放入密钥、客户原件或授权内容。

本目录发布可复用的离线准备材料。真实模型效果和 SDK 工程数值准确性尚未验收，模板不是应用配置，也不是已完成的人工标注。

| 项目 | 已有语料 | 真实验收状态 |
|---|---|---|
| 网页研究 | `backend/tests/evals/ndt_web_research_cases.yaml`，30题，开发18/保留12，10个家族 | 三策略共90个运行配对待采；质量比较未就绪 |
| 任务规划 | `backend/tests/evals/ndt_planning_cases.yaml`，3题，开发2/保留1，2个家族 | 尚无真实运行，准确率未知 |
| 工程记忆 | 现有 prepare 入口生成100个人工合成案例，20校准/80验收，五类各20 | 三方案共300条真实轨迹及绑定hash标签待采 |
| 电杆 SDK | `sdk-inputs.template.json` | 未提供授权样本、独立真值、已确认单位或容差，未执行 |

研究语料原 `as_of=2026-09-28`，没有在本次准备中联网更新。正式采集前须独立复核官方目录、日期和参考答案；结构校验通过不证明参考事实截至今天仍有效。开发/保留与校准/验收分组不能混用于调参。被测智能体只接收任务，不接收参考答案或人工标注。网页90配对是本语料的一次三策略矩阵，不是通用最低样本量；质量判断仍需同模型重复配对与独立标注。

## 从新克隆复核

先按根 [README](../../../README.md#新克隆与最小-ci) 安装冻结依赖。在仓库根执行下列离线命令；PowerShell 使用 `.venv/Scripts/python.exe`，Linux 使用 `.venv/bin/python`。输出文件必须使用不存在的新路径。

```powershell
& ./.venv/Scripts/python.exe backend/tests/evals/evaluate_ndt_research.py validate --split all
& ./.venv/Scripts/python.exe backend/tests/evals/evaluate_ndt_planning.py validate --split all
& ./.venv/Scripts/python.exe scripts/ndt_memory_eval.py prepare --output test-results/acceptance-memory-cases.json
```

研究题应返回30题/10家族，规划题应返回3题/2家族；记忆语料应为100案例、20校准/80验收。可用 `--split dev` 和 `--split holdout` 分别检查研究与规划分组。这些命令没有 live 标志，不需要模型密钥、SDK许可或客户数据，不执行真实模型/SDK。开发依赖安装可能需要软件源网络。

## 填写与真实采集

1. 验 SDK：使用 [SDK 模板](sdk-inputs.template.json) 登记 BIN/OAC3 双hash、独立参考来源、指标定义/单位/容差和复核人。不得从被测 SDK 输出反推真值。
2. 验模型：先填写 [模型计划](model-run-plan.template.json)，明确模型、任务、总调用/费用预算与复核人；计划预算不代表供应商账单硬上限。研究/规划仍使用既有评测入口，联网工具和模型须分别显式开启。
3. 有实际轨迹后，复制对应的 [研究标注](research-reviews.example.json)、[规划标注](planning-reviews.example.json) 或 [记忆标注](memory-labels.example.json)，绑定真实 case/trace hash，再由复核人填写判断。空值示例不能作为完成标签传入评分；SDK及模型运行前还需落实授权环境和执行安排。

本机旧 `scripts/ndt_bin_acceptance.py` 不随仓库分发，仅处理 BIN/.OAC，硬编码4微秒、2通道和伏特，不能用于当前 BIN/OAC3 的精度验收。当前原始采样点/幅值不能猜成微秒/伏特。改参数 runner 尚无可信签名与实调验收，`PARAMETER_RUNNER_SHA256=None` 继续阻塞；不能绕系统策略或凭编译成功填hash。

## 验证证据的适用范围

2026-10-15 对三个现有评测测试模块实际执行21项检查并独立复跑通过，修复一处测试漏隔离共享摘要模型，原42条断言保留。短对话没有触发摘要推理，不代表摘要质量已验收。上一轮2026-10-14的97模块/2214项和全新克隆通过是历史软件验证；本次发布前比对其1080份源码，除已复核的测试夹具外完全一致，另复跑21项及源码检查通过，没有冒称重新跑过完整门禁或真实业务验收。

`manifest.json` 仅记录本目录材料与现有入口/语料hash、数量和缺项，不包含机器绝对路径、原始日志、工作区补丁、实际配置、授权或真实轨迹。原始本机验收包与详细检查日志继续保留在本机 `test-results/`。供应商账单、目标生产容器恢复和远端 CI 仍须分别验收；仓库推送成功不代表它们通过。
