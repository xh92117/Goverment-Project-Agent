# NDT 逐阶段代码审查修复记录

对应 [问题报告](code-review-2026-09-20.md)，基线为 `main` / `8bbbfec`。本记录区分代码修复、受控验证和依赖现场资料的最终验收；不以合成样本替代工程数值结论。

| 问题 | 本次处理 | 当前状态 |
| --- | --- | --- |
| F00 公共标准读权限 | 公开标准的读操作允许已认证用户，写操作仍要求管理员；`auto` 检索包含私有与公开库 | 代码已修复，阶段 2/3 回归通过；真实授权标准与专家 Golden 仍待资料 |
| F01 Linux 进程遗留 | 生产 Compose 将 native worker 从 Gateway 分离到独立容器，Gateway 不再嵌入 worker；共享锁防重复认领，worker 异常退出触发容器退出，正常停机等待运行中的 native 调用结束 | 部署结构已实现；目标 Linux 上的 `SIGKILL`、子进程存活和恢复故障注入未执行 |
| F02 Linux 结果误记 Windows | 按执行时确认的 `platform`、`adapter_version` 和二进制 hash 入库，结果 API 返回平台；增加持久化回归 | 新结果已修复；旧库中可能存在的错误记录尚未核查或改写 |
| F03 成果缺结构化结果来源 | 成功结果保存厂商原始标量；草稿可显式关联同 owner、同项目的已接纳结果 ID；不可变版本继承或清空关联，导出附录列结果 ID、原始输出 hash、Recipe、Adapter、原件 hash 和原始字段 | 原始输出追溯链已建立；字段单位、映射、舍入、EvidenceRef 和正式报告规则缺 U04/U05/U06，正式验收未通过 |
| F04 Linux 独立 worker 与真实 `.so` | 新增 worker 服务和独立入口，复用现有受控 `demo`/`.so` 运行时 | 架构入口已实现；固定主机名授权、真实 Linux 样本和独立预期数值尚未验证；不能称阶段 5/6/12 已通过 |
| F05 旧复核流程文档 | 执行计划新增 D13，更新阶段 8 契约、NDT README、后端说明与草稿提示语 | 已同步当前草稿流程；复核、批准、定稿路由保持删除状态 |

## 验证

- 后端阶段 1/2/3/4/7/8 与 native 定向合跑：**81 passed, 1 skipped**。跳过项是 Windows 上不运行的 POSIX 进程组契约测试；阶段 4 的多进程测试另有 Windows 子进程输出解码警告，断言通过。
- 前端 `tsc --noEmit` 和变更文件 ESLint 通过；后端变更文件 Ruff、`git diff --check` 通过。
- Compose YAML 可解析，Gateway/worker 使用同一镜像；`scripts/server-compose.sh` 用 Git Bash `bash -n` 通过。当前 Windows 主机 Docker daemon 不可用，未启动 Linux 容器。
- 代码图在仓库根刷新并以 `status` 核验：4,961 节点、39,055 边、490 个源码文件；`.code-review-graph/` 继续由 Git 忽略。

## 仍需现场验收

1. 用户已提供 Linux SDK 目录 `/home/scit/apps/ndt-agent/instrument-sdks/telegraphpole/linux/`；部署脚本默认会从此仓库目录读取 `TelegraphPole.lic`。当前工作机以 `scit@192.168.20.250` 只读 SSH 连接被拒绝，尚不能确认服务器上该文件存在或授权有效。取得访问后，确认固定主机名并运行真实 BIN/OAC3 样本；检查 `.so` 依赖、执行输出、任务恢复和厂商进程清理。
2. 提供独立预期值与容差、指标单位/舍入规则，以及许可明确的标准材料和报告模板。逐字段比对后再决定权威数字与 EvidenceRef 的渲染规则。
3. 对已有生产结果做只读审计：筛选 `environment_json.platform=windows` 但实际来自 Linux 的记录；如存在，再制定保留原记录与修正审计痕迹的迁移方案。

完成上述材料和故障矩阵前，阶段 5/6/8 正式报告、11 全链路与 12 生产验收保持未通过；可用的 Windows 基础功能和草稿能力按各自测试结果陈述。
