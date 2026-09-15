# 阶段 4 报告：通用原件接收、Dataset 与校验版本

> 本文保留初次通用原件交付记录。用户随后提供材料并后置检测软件；当前结论见 [阶段 4 最终格式验收](04-format-report.md)，执行口径已更新为 v2.1.1。

## 初次交付结论与边界

**阶段 4 不依赖 U03 的通用部分已实现并验证；正式输入格式、Importer、软件映射及真实样本验收仍受 U03 阻塞，阶段 4 尚未整体验收通过。** 未将任何非空文件判为 valid，未提供数值曲线、默认采样率、波速或分析任务；没有进入阶段 5。

完整后端为 **4430 passed / 63 failed / 24 skipped**，与阶段 3 的失败节点逐项相同，没有新增失败，格式债务仍为原有 41 项。最终认证相关回归 **266 passed / 3 skipped**；真实 Gateway 使用三个 Cookie 账号，验证了原件接收、hash、下载、历史版本、聊天删除与 CSRF/权限控制。

| 项目 | 记录 |
|---|---|
| 执行计划 | `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md` v2.1.0，阶段 4；用户明确要求启动 |
| 仓库 | `D:/program flies/智能体开发/NDT AGENT/Goverment-Project-Agent` |
| 分支 / 基线 | `feature/ndt-stage-0` / `06e459f39f0314c68ae3aecaf837efddb3e4cdb8`；初始工作树干净 |
| 实施提交 | `a0293bf79994b41d076ca79ba890d61535de32e6` — `feat(ndt): add stage 4 raw datasets and validation snapshots` |
| 环境 | Windows x64、Python 3.12.13、锁定依赖；Ruff 0.15.12；临时数据库/用户/合成字节，无客户数据 |
| 契约 | `contracts/ndt/phase4-datasets.md`；`ndt-dataset-v1` / `raw-intake-v1`，阶段 1 header 仍为 1.0.0 |
| 材料 | U03 未提供，其他 U01–U07 状态沿用台账；开发字节只证明接收和存储行为，不是格式 Golden |

已读取计划、阶段 3 报告及阶段 1 前置记录/契约、材料台账、backend AGENTS/CLAUDE/README、NDT 模型/迁移/服务/仓储、Gateway Project/上传/下载/线程接口、Harness 上传/路径/通用工具及相关测试。先查询代码图中的共享上传调用方，再核对实际源码；当前仓库已有 `services.py`，因此新增等价落点 `app/ndt/datasets.py`，避免仅为目录建议迁移整个服务包。使用 karpathy-ponytail full。

## 实际修改

| 范围 | 改动与原因 |
|---|---|
| `app/ndt/datasets.py` | 流式原件接收、SHA-256、独立存储、故障重试、原件完整性复核、明确等待预览 |
| `app/ndt/dataset_schemas.py` | Dataset/校验/预览契约；参数值、单位和来源受限，不接收客户端 owner 或宿主路径 |
| `app/ndt/repositories.py` | 沿用 SQL 会话与幂等键，原件/对象/快照同事务登记，revision 条件更新 |
| `app/ndt/models.py`、`migrations.py` | 只增加 `ndt_dataset_versions`，migration revision 为 `ndt-phase-4`；旧表和 phase-1 记录保留 |
| `routers/ndt_datasets.py`、`gateway/app.py` | 6 个 HTTP 操作：导入、列表、版本详情、校验、预览、原件下载；接入既有认证/CSRF/上传限额 |
| `tests/test_ndt_stage4.py` | 11 个行为测试，含独立进程并发、迁移、隔离、故障与不可变历史 |
| `scripts/ndt_stage4_smoke.py`、stage3 smoke | 扩展已有 `ndt-startup`，在同一临时服务复用三账号做真实 HTTP 验证 |
| 契约、README、CLAUDE、材料与阶段文档 | 记录请求体、状态、恢复边界、U03/U07 门禁和回滚 |

没有修改前端、依赖或锁文件，没有注册 Agent 工具、加载 native、增加队列或第二套数据库。原有标准、Project、知识库与认证行为沿用。

## 不变量与故障语义

1. 原件按 owner/UUID 保存在 `ndt/datasets` 保留目录中；显示文件名不作为存储路径，不与聊天生命周期关联。复用 Project 保留根防护与通用工具路径校验。
2. 原件写入后 fsync、设为只读、唯一目录发布，再事务登记 Artifact、Dataset、版本 1 与幂等响应。下载再次检查所属关系、文件类型/大小/hash；不得把聊天 URL 当原件 ID。
3. 同键同内容重放原响应，同键异内容冲突；不同键或不同账号同名内容均为独立对象。两个独立 Python 进程测试返回同一权威 Dataset，原件只发布一次。
4. 参数为用户声明，必须带单位/来源。补充参数始终产生新 metadata/validation 快照；当前格式未确认，因此仍为 needs_parameters。空文件和完整性失败为 invalid；旧快照不改写。
5. 断传、取消或未发布写入失败只清理本次暂存。已发布但未提交的孤儿保留，修复后重发同键可恢复请求；已提交但确认丢失时重放。没有承诺所有故障下物理字节只存一份。
6. 硬崩溃遗留、配额和清理时限仍需 U07 冻结；当前不自动删除孤儿或按年龄清除原件。Windows 只读位/路径测试不等于目标 Linux OS 账号、挂载与断电持久性验收。

## 验证记录

日志位于 Git 忽略的 `.tools/ndt-stage0/<label>/`；集合重叠，不相加作为覆盖率。

| 检查 | 结果 | 命令或日志 |
|---|---|---|
| 修改前相关基线 | 19 passed；lint PASS | `stage4-before-corrected`；阶段 1、contract、Harness 边界 |
| 首轮修正后专项 | 28 passed | `stage4-focused-fixed`；NDT 4 + 1 + contract + boundary |
| 进程/迁移最终专项 | 12 passed | `stage4-final-focused`；包含 11 个阶段 4 测试及 baseline 测试 |
| 通用工具路径/取消补验 | 2 passed | `stage4-guard-final` |
| 最终认证相关回归 | **266 passed / 3 skipped** | `stage4-final-regressions`；NDT 1–4、认证/路径/上传/下载/启动/边界 |
| 完整后端 | **4430 passed / 63 failed / 24 skipped** | `python scripts/ndt_baseline.py backend --label stage4-full` |
| 失败/格式逐项比较 | 新失败 0，失败消失 0；格式新增 0 | `.tools/ndt-stage4/baseline-comparison.json`，比较 stage3-full 与 stage4-full |
| 全后端 Ruff lint | PASS | `stage4-full/ruff-check.log`、`stage4-final-regressions/ruff-check.log` |
| 全后端 format | 原有 41 个不通过；本轮修改文件通过 | 对应 ruff-format.log；未整理无关格式 |
| smoke 脚本 lint / format | PASS | `.venv/Scripts/ruff.exe check --config backend/ruff.toml scripts/ndt_stage3_smoke.py scripts/ndt_stage4_smoke.py` |
| 真实 Gateway + SQLite + Cookie/CSRF | PASS，无 pytest/conftest mocks | `python scripts/ndt_baseline.py ndt-startup --label stage4-real-http`；startup.log |
| 聊天删除后原件仍可读 | PASS，三个真实账号逐一验证 | 同上；新建并删除真实 thread 后按 hash 原样下载 |
| 两进程同键导入 | PASS | `test_two_processes_share_idempotency`；两个独立 Python/SQLAlchemy 会话 |
| phase-1 → phase-4 expand-only | PASS | `test_expand_only_upgrade_from_phase1`；只新增版本表，两个 revision 记录保留，重复执行无变化 |
| Git whitespace | PASS | `git diff --check` 与 `git diff --cached --check` |
| 代码图 | PASS：771 文件、11383 节点、99257 边，built at `a0293bf79994` | code-review-graph 2.3.8；显式真实仓库根 build/status；`.code-review-graph/` 仍被忽略 |
| 正式格式/真实合法与非法样本 | **BLOCKED / NOT RUN** | U03 未提供；没有批准任何解析格式 |
| 前端/浏览器/宽窄屏专项 | NOT RUN | 无前端变更，API 已用真实 HTTP 验证 |
| 目标 Linux/断电/容量/native | NOT RUN | U01–U04/U07 及后续阶段门禁；本轮 Windows 不替代验收 |

完整回归启动时含最初 9 个阶段 4 测试；后续增加两进程和迁移测试、补充工具路径与取消断言、数据库暂不可用映射及 POSIX 目录 fsync，均由最终专项/相关回归覆盖 Windows 路径。POSIX fsync 分支明确未在本环境执行。没有重复全套来制造更大的通过数。

开发期间首个基线命令误用了不存在的测试文件，未运行测试，已更正为实际文件。首轮三个新测试失败来自错误的 Project 字段和 HTTP 异常断言，均修正并复验。随后工具路径测试缺少线程上下文，修正为有效上下文后验证拒绝真实宿主路径/越界路径。没有修改生产权限或断言门槛来迁就测试。

额外 `stage4-related` 在 auth=true 下含旧 Project 目录测试，出现 8 个自定义根/桌面目录选择失败：此模式拒绝用户根以外路径和远程桌面选择。其代码未修改；默认模式完整后端的失败集合与阶段 3 相同。该轮另外 1 个新增工具测试输入问题已由上述最终复验关闭。保留原始日志，不把该轮写成通过，也不修改旧目录行为。

## 收敛审查

使用 code-convergence-review 的 audit × convergence，仅审查当前阶段差异，排除依赖、生成/图缓存、旧债务和历史热点判断。Ruff 0.15.12；`backend/ruff.toml` SHA256 `10ab7e1cb036aac659ddbe58ced045504ed0c79cdcc66f7ac2fde8d8aeb81826`。

**事实**：新生产 Python 模块 3 个、HTTP 操作 6 个、额外数据库/依赖 0、新增应用表 1。所有路由进入同一个 DatasetService，沿用一个 Project 授权来源、同一 SQL 幂等表；原件不进入旧文档转换链。版本表保存不可变快照，Dataset head 只是当前 revision/状态指针，所有 HTTP 版本读取以快照为依据。导入关闭、空输入、断传、存储异常、并发和拒绝访问有测试或真实 HTTP 证据。

**推断**：在本轮源码与 Windows 测试范围内未发现阻断性的重复业务链路、未用新依赖或需跨阶段重构的收敛问题。下载完整 hash 复核为 O(文件大小)，只读等待预览不会生成数据；无需提前创建解析器注册框架。

**未知/保留边界**：U03 正式格式和 U07 配额/孤儿清理没有运行证据，目标 Linux 挂载/账号/断电行为没有实测；本报告不声称整个系统健康或生产容量通过。保留孤儿是避免误删的明确故障策略，不据此自动删减恢复分支。

## 回滚与未完成事项

1. 设置 `NDT_DATASET_IMPORT_ENABLED=false` 并重启 Gateway，关闭新导入；保留已登记原件、数据库、幂等响应和历史版本，读/校验入口可继续。
2. 如需回退代码，撤回本阶段 Router/服务入口；expand-only 表和磁盘对象留存，不执行 downgrade/drop/原件删除。
3. 孤儿清理前停止写入并备份，以数据库 Artifact.storage_key 与实际目录对照；不按年龄清除，不猜测引用关系。U07 确认后再实施受控清理与容量门禁。
4. 用户/算法维护方补充 U03 授权输入、对应软件结果、参数/单位/时间轴来源和失败样例后，冻结真实输入及一种开放交换格式，实施指定 Importer 并验真实样本；修复解析器必须新 validator 版本重验。
5. 不进入阶段 5、不 push、不部署生产。阶段 5 仍需 U01/U02/U03/U04 及阶段 4 对应门禁关闭。
