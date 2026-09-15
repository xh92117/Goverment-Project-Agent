# 阶段 4 最终验收：原件、BIN/OAC、CSV 与原始预览

## 结论

**按用户确认的调整范围，阶段 4 文件接收与格式验收通过。** 执行计划已从 v2.1.0 修订为 v2.1.1：检测软件开发放在最后，U03a 文件门槛关闭；U03b 软件输入映射、native 调用与数值验收继续保留。文件 valid 不代表可进行工程分析，analysis_ready 仍为 false。未进入阶段 5，未部署或推送。

本报告补充并更新 [初次通用原件报告](04-report.md)。首版仍仅冲击回波；用户提供的废钢数据仅为同格式输入验收样本。4 微秒采样间隔、双传感器、V 来自用户明确确认。时间从记录起点计，不推断触发延迟、标定或发射/接收角色。

| 项目 | 记录 |
|---|---|
| 日期 / 环境 | 2026-09-15；Windows x64；Python 3.12.13，仓库锁定依赖，Ruff 0.15.12 |
| 仓库 / 分支 | D:/program flies/智能体开发/NDT AGENT/Goverment-Project-Agent；feature/ndt-stage-0 |
| 本次代码提交 | 690e3b061e5a713c8a722eb5231587eb8a8e237b |
| 通用原件基线 | a0293bf79994b41d076ca79ba890d61535de32e6；原始通用验收报告 e41c50f |
| 契约 | contracts/ndt/phase4-datasets.md；ndt-dataset-v1，waveform-v1 |
| 数据处理 | 本机只读源目录；临时隔离数据库和原件存储，运行结束清理临时副本；原始文件不入 Git、不上传外部 |

## 实现与验收矩阵

| 要求 | 结果与证据 |
|---|---|
| 真实文件格式 | 121/121 同名 BIN/OAC 通过；严格匹配已观察方言，不按扩展名猜测 |
| 原件可追溯 | 121 份导入 hash 与原件相同，另记录 OAC 原文件 hash；原件读取继续复核完整性 |
| 原始预览 | 每份末记录两个通道，最多 2048 点/128 KiB；每个返回点按原 BIN 偏移重新读取核对电压和时间 |
| 开放交换 | 首份真实 BIN 全记录导出 CSV、重新导入校验，并按 float32 重新打包；SHA-256 恢复为原 BIN hash |
| 不合法样本 | 真实样本截断副本返回 invalid/bin_size_mismatch；合成边界覆盖 NaN、非法 OAC、重复键、CSV 错列/序列/时间/公式/超范围/超长行 |
| 参数不足 | 缺 OAC 为 needs_parameters；未确认格式继续通用原件路径；不凭注释参数解锁分析 |
| 版本与重试 | 校验产生不可变新版本；旧 valid 版本仍可读，新 invalid 不覆盖旧结果；旧格式校验幂等键跨升级可重放 |
| 权限与生命周期 | 新预览/交换沿用 owner Project 授权；真实三个 Cookie 账号、CSRF、跨用户拒绝与聊天删除检查通过 |
| 故障与隔离 | 原有磁盘/断传/SQL 不确定提交/独立进程并发/路径隔离测试继续通过；保留原件和历史的回滚方式不变 |

BIN 输入为小端 float32、记录→采样点→通道、8192 点/记录、2 通道、4 微秒、V。结构证据见 [样本调查](04-bin-inspection.md)。没有厂商全版本规范，因此此结论只适用于冻结方言；样本结果 CSV 的字段对应是结构佐证，不是软件数值 Golden。预览为样本序号抽点，不承诺保存所有峰值。

## 验证结果与复跑

日志位于 Git 忽略目录；下面集合存在重叠，不能相加当作覆盖率。

| 检查 | 结果 | 证据 |
|---|---|---|
| 真实样本验收 | PASS：121 文件；CSV 往返；截断副本拒绝 | .tools/ndt-stage4/bin-acceptance.json |
| 最终认证与相关回归 | **282 passed / 3 skipped** | .tools/ndt-stage0/stage4-waveform-auth/pytest.log |
| 完整后端 | **4447 passed / 63 failed / 24 skipped** | .tools/ndt-stage0/stage4-waveform-full/pytest.log |
| 基线逐项比较 | 63 失败节点与 stage4-full 完全相同；新增/消失均 0 | .tools/ndt-stage4/waveform-baseline-comparison.json |
| Ruff lint | 全后端及本次脚本 PASS | waveform-full/ruff-check.log；改动文件独立检查 |
| Ruff format | 既有 41 项不通过；与原基线逐项相同；改动文件通过 | waveform-full/ruff-format.log |
| 真实 HTTP | PASS：临时 Gateway/SQLite/真实 Cookie/CSRF，含波形校验、历史预览、交换与越权 | .tools/ndt-stage0/stage4-bin-http/startup.log |
| 代码图 | build + status 已核验：774 文件、11410 节点、99726 边，commit 与代码提交一致 | .tools/ndt-stage4/waveform-graph-build.log |

完整后端命令退出非零，因为保留了原有 63 个测试失败和 41 项格式债务；没有把全仓库说成全部通过。此前针对浮点文本导出精度的失败已修正为可精确回读的十进制表示，并由真实 hash 往返与最终测试验证。

```powershell
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage4-waveform-full
.venv/Scripts/python.exe scripts/ndt_baseline.py ndt-startup --label stage4-bin-http
.venv/Scripts/python.exe scripts/ndt_bin_acceptance.py --source 'D:\program flies\项目研发\黄伯太-废钢（第一期）\数据\2026年5月之前\分析原始数据\A类' --output .tools/ndt-stage4/bin-acceptance.json
```

认证相关集合复用初次报告中的 NDT 1–4、auth middleware、owner/shared admin、paths、uploads、artifacts、Gateway lifespan/services 和 Harness boundary，并新增 tests/test_ndt_waveforms.py，显式 --auth true。完整命令留在对应 pytest.log 首部。

## 代码收敛复核

使用 karpathy-ponytail full 和 code-convergence-review 的 audit × convergence。范围为本次五个生产模块、两个脚本与新增测试，排除生成文件、缓存、依赖和前端；没有开展历史热点或全仓库重构。

- 静态图：五个生产文件有 82 个直接节点、1 跳影响 41 个节点/6 个额外文件。共享 Repository 使工具给出 high 影响提示；该提示不是缺陷结论。实际差异只增加校验快照的格式/元数据字段，已由 NDT 1–4 与完整回归覆盖。
- 源码与入口：HTTP 复用 DatasetService、原件完整性校验与同一 Repository 事务；waveforms 仅负责受限解码、校验、原始抽点和交换，不引入第二套存储、队列或 DSP。Gateway 调用领域模块，领域模块不反向依赖 Gateway；Harness 边界测试通过。
- 运行证据：真实文件服务验收与真实 HTTP 验收分开记录；服务脚本不声称覆盖认证，HTTP smoke 不声称验证客户文件的工程结果。
- 当前范围未发现需另行删除或重构的重复权威链路；未新增依赖。未知设备方言、软件接口与外部消费者保持未验证，不以静态图声称整体系统健康。

## 后置事项与恢复边界

阶段 4 按修订范围没有剩余开发项。检测软件联调仍需 Linux 环境、.so/头文件或已有绑定、软件实际输入参数/输出/失败样例、独立预期与容差（U01/U02/U03b/U04）；这些仍是最终首版验收条件。其他阶段的 U05–U07 材料与业务验收未被本次结论关闭。

NDT_DATASET_IMPORT_ENABLED=false 可关闭新导入，保留既有原件、版本和表；不得通过回退删除原件。以后修正解析规则须使用新 validator 版本重验。Windows 本机验证不替代目标 Linux 部署、OS 隔离、并发容量和备份恢复验收。CSV 可能比 BIN 大，再导入仍受现有上传限额约束。
