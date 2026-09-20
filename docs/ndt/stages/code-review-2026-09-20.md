# NDT 原改造计划逐阶段代码审查问题报告

日期：2026-09-20。审查基线：`main` / `8bbbfec`，工作树在审查开始时无未提交修改。本报告只记录审查发现，不修改业务代码，不将历史阶段报告中的「专项通过」扩大为「阶段通过」。

## 审查依据与方法

- 以 `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md` v2.1.1 为逐阶段验收依据，核对 `docs/reference/NDT_AGENT_REFACTOR_PLAN_CODEX.v1.md`、`docs/ndt/stages/00-report.md` 至 `11-report.md`、`docs/ndt/software-integration-verification.md` 和当前源码。v2.1.1 已把检测软件联调后置，但未取消最终 Linux、真实数值和全链路门槛。
- 代码图在精确仓库根更新并验证：4,955 节点、38,972 边、490 个源码文件；由变化与影响路径收敛到 analysis、worker、结果、成果、Gateway 和部署入口，再逐一核对实际源码和测试。代码图不索引 Git 忽略的测试，因此不以图中的测试缺口数断言「没有测试」。
- 定向复跑：`test_ndt_native_analysis.py -k "linux_runtime or posix_worker_lock"` 为 **3 passed**；`test_ndt_stage8.py` 为 **7 passed**。阶段 1–4、7 的五个测试文件合跑为 **54 passed / 4 failed**，四个失败均在公开标准库身份检查处；详见 F00。上述测试不包含真实 Linux 授权分析与独立数值 Golden。本轮未运行全库测试、真实 Linux 任务、容量压测或生产部署。
- 最新用户指令已删除成果「复核意见等流程」。旧计划的复核/批准条款因此需要重新定稿；本报告不把被用户明确删除的流程当作应恢复的代码缺陷。

## 优先处理的问题

### F00 · P1 · 普通用户无法读取公共标准库，阶段 2/3 现有回归失败

**证据**：`backend/app/gateway/routers/ndt_standards.py:20-23` 对所有 `scope=public` 请求（包括 GET）调用 `require_admin_user`，参数 `write` 未参与判断；`backend/app/ndt/kb/service.py:91-97` 在构造公共库服务时再次要求 admin；`backend/app/ndt/kb/retrieval.py:76-86` 使普通用户的 `scope=auto` 只搜索私有库。`contracts/ndt/phase2-standards.md:38` 明确规定「public 写入为管理员；public 读取允许已认证用户」，执行计划 `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md:108` 也要求 auto 读取当前用户私有库和公共库。本轮五文件回归在 `test_ndt_stage2.py::test_http_owner_public_license_and_generic_knowledge_boundaries`、`test_ndt_stage3.py::test_number_only_query_is_exact_across_auto_scopes`、`test_http_two_users_admin_query_exact_and_evidence_matrix`、`test_fixed_synthetic_golden_and_ab` 共失败 4 项，异常均为公共库构造处的 `PermissionError`。其中测试构造的 admin 未注入新的运行身份上下文，属于测试适配问题；普通用户被路由与服务拒绝公共库读取则是源码可直接确认的功能回归。

**影响**：普通账号无法浏览、搜索、导出或通过 EvidenceRef 读取已获许可的公共标准；Agent 的 auto 检索也无法使用公共标准。这会使标准问答在存在公共资料时仍回答证据不足，且破坏阶段 2/3 的权限与检索契约。

**建议**：将「公共库读取」与「公共库写入」的权限分开，服务层也按操作校验，维持管理员写入限制；让 auto 对所有已认证用户包含公共库。更新测试身份上下文并复跑公共/私有隔离与许可撤销场景。

### F01 · P1 · Linux Gateway 异常退出可留下仍在运行的厂商进程（阶段 6）

**证据**：`backend/app/ndt/software_runtime.py:262-282, 323-335, 363-369` 只在父进程仍能执行 `finally` 时调用 `killpg`；Linux 子进程使用 `start_new_session=True`，未设置父进程死亡时的内核信号或由独立进程监护。`backend/app/ndt/analysis/worker.py:55-68` 在新 Gateway 取得文件锁后开始恢复；`backend/app/ndt/analysis/repository.py:80-92` 仅把数据库中的旧任务标为 `needs_attention`，没有核查或回收旧进程。该处注释所说的 Job Object 随父进程退出自动杀子进程只适用于 Windows。

**影响**：若 Linux Gateway 被强制终止，原厂商进程可能继续占用许可证、CPU 和任务目录。新 Gateway 已取得 worker 锁，可启动另一项分析，因而单计算进程并发限制可能失效；旧结果虽由 attempt 状态挡住接纳，计算资源仍失控。此为代码机制推断，尚需目标 Linux 故障注入复现。

**建议**：先实现可独立监护的计算 worker 或 Linux 父进程死亡回收机制；恢复时核查并清理仍存活的旧进程组，再开放下一任务。增加 `SIGKILL` Gateway、worker 重启、旧进程持续运行的集成测试。

### F02 · P1 · Linux 成功结果入库时被标记为 Windows（阶段 5/11）

**证据**：`backend/app/ndt/software_runtime.py:71-72, 290-293, 384-388` 已按实际平台生成 `adapter_version` 与二进制 hash；`backend/app/ndt/analysis/worker.py:114-115` 也传递这些信息。但 `backend/app/ndt/analysis/repository.py:136-143` 保存 `NdtAnalysisResultRow` 时硬编码 `adapter_version=ADAPTER_VERSION`、`environment_json.platform="windows"`。`ADAPTER_VERSION` 是 Windows 版本常量；现有 Linux 测试只验证执行器返回值，未断言成功结果数据库行的平台字段。

**影响**：Linux 成功分析的持久结果与原始执行证据互相矛盾，破坏计划要求的 adapter、运行环境、原始文件到报告的追溯链。HTTP 执行结果读取的是 artifact，不能纠正数据库行的错误标记。

**建议**：保存执行时确认的平台和 `execution["adapter_version"]`，与已固定的二进制 hash 一起验证；补充 Linux 成功结果持久化断言，并核查既有错误记录是否需要可审计的修正策略。

### F03 · P1 · 成果版本没有权威数值与证据的结构化绑定（阶段 8/11）

**证据**：`backend/app/ndt/analysis/repository.py:136` 将成功结果的 `metrics_json` 固定存为 `{}`；`backend/app/ndt/models.py:396-458` 虽定义了成果版本到 EvidenceRef、AnalysisResult 的关联表，当前应用中对这两类关联行没有写入路径。`backend/app/ndt/services.py:186-196, 198-252` 的候选生成、编辑和导出只处理自由文本；导出代码明确说明自由文本不会获得权威证据/结果语义。计划 `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md:271-278, 430-445, 492` 要求报告数字绑定 result 字段和来源。

**影响**：草稿可编辑和下载，但不能按字段从报告数字回查厂商原始输出、软件/配方版本、参数和 Dataset hash。现有提示语正确阻止草稿冒充正式结论，故这是**正式成果验收缺口**，不是当前草稿功能失效。

**建议**：待 U04/U06 的指标、单位、舍入和模板规则确认后，建立结构化指标映射与版本化引用，再由冻结的数据渲染报告数字；在真实样本上逐字段校验一致性。不要从 LLM 自由文本或 OCR 反推权威数字。

### F04 · P1 · 现有 Linux 接入形态尚未满足计划中的独立计算 worker 与 `.so` 真实验收（阶段 5/6/12）

**证据**：计划 `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md:53-73, 380-408, 499-510` 要求独立 Linux 计算进程加载已核验的 C++ `.so`，阶段 12 部署独立 worker。当前 `backend/app/gateway/app.py:243-255` 在 Gateway lifespan 中启动 `NativeAnalysisWorker`；`docker/docker-compose.server.yaml:60` 的服务命令仅启动多进程 Gateway；`backend/app/ndt/software_runtime.py:323-335` 实际执行厂商 `demo` 程序并通过 `LD_LIBRARY_PATH` 加载 `.so`。`docs/ndt/software-integration-verification.md:11,27,89` 亦记载 Linux 固定主机名授权后的真实任务、工程准确性和 Ubuntu 验收未完成。

**影响**：当前 Windows 可运行版和受控 Linux 协议测试有价值，但不能作为 v2.1.1 阶段 5 的实际 `.so` 接口、独立 worker、授权样本和数值正确性通过证据；阶段 6 故障矩阵与阶段 12 部署也尚无完整入口。

**建议**：保留当前受控 demo 适配作为过渡实现，先取得固定主机名机器授权、目标 Linux 环境、ABI/依赖、真实样本与独立预期，再按计划决定最终 worker/绑定方式。分别记录「协议接通」「真实样本成功」「工程数值通过」，不得合并表述。

### F05 · P2 · 最新删除复核流程的决定尚未同步到计划与文档（阶段 8/9/11）

**证据**：`docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md:23,281-287,430-445,578,652,687` 仍要求本人复核、批准与定稿；`docs/ndt/README.md:80-95` 仍称候选成果支持复核，阶段 10 章节仍称 Recipe/正式结果接口未就绪；`contracts/ndt/phase8-drafts.md:1-25` 仍列出已删除的复核/批准路由。当前 `backend/app/gateway/routers/ndt_projects.py:108-125, 230-256` 已无成果复核、批准、定稿路由，`frontend/src/features/ndt/deliverables.tsx:315-454` 只提供编辑、版本查看和草稿导出。保留旧复核表用于兼容既有数据库，不单独构成流程未删除。

**影响**：后来按旧计划执行的人员可能误以为已删除的复核流程仍是产品要求，或把已有分析接口误判为不存在；阶段 8、9、11 的通过定义因此不一致。

**建议**：将最新用户决策写入执行计划的决策表和阶段门槛，更新 README、契约与阶段状态。若未来仍需要正式工程报告，重新定义其签署责任和状态，而不是自动恢复旧复核意见 UI。

## 按原计划逐阶段核对

| 阶段 | 当前审查结论 | 主要证据或待办 |
| --- | --- | --- |
| 0 基线/调查 | 已记录并关闭 NDT 基线门槛；全后端当时仍有 63 项旧失败、41 个格式债务，不等同于全绿 | `docs/ndt/stages/00-report.md:3-7,87-99` |
| 1 项目/权限 | 阶段报告称已通过；本轮未重跑三账号全矩阵 | `docs/ndt/stages/01-report.md:3-9,72-104` |
| 2 标准摄取 | 合成流程已实现，但公共库读权限回归失败；真实授权标准及状态来源 U05 未关闭；F00 | `backend/app/gateway/routers/ndt_standards.py:20-23`、`docs/ndt/materials.md:39-46` |
| 3 检索评测 | auto 公共库检索回归失败；18 题合成集不能替代至少 100 题专家 Golden；真实问答指标仍 N/A；F00 | `backend/app/ndt/kb/retrieval.py:76-86`、`docs/ndt/stages/03-report.md:3-7` |
| 4 原件/格式 | 用户限定的 121 份 BIN/OAC 同格式文件门槛已通过；不证明软件数值正确 | `docs/ndt/stages/04-format-report.md:3-30` |
| 5 Linux 分析 | Windows SDK 真实链路已有记录；Linux 授权样本与独立数值验收未完成；F02/F04 | `docs/ndt/software-integration-verification.md:3-11,23-29,83-89` |
| 6 任务可靠性 | 排队、取消和 Windows 执行有实现；Linux 父进程异常退出、U07 容量和故障矩阵未验收；F01 | `backend/app/ndt/analysis/worker.py:49-95`、`docs/ndt/materials.md:39-46` |
| 7 Agent/工具 | 固定工具和脚本模型流程已有阶段记录；真实标准、软件数值与完整注入评测受上游材料限制 | `docs/ndt/stages/07-report.md:3-7,64-99` |
| 8 方案/报告 | 候选草稿、版本编辑和导出可用；正式数值追溯与 U06 模板规则未完成；旧复核要求已被用户变更；F03/F05 | `backend/app/ndt/services.py:181-196,229-252`、`docs/ndt/stages/08-report.md:3-9,92-101` |
| 9 四模式前端 | 页面和成果中心已接入；阶段业务验收受 7/8 上游限制，旧状态文档需修订 | `docs/ndt/stages/09-report.md:3-7,91-98`、`docs/ndt/README.md:85-89` |
| 10 数据 UI | 原件预览及 Windows 结果入口存在；计划要求的真实 Linux 完整操作、同 analysis 图表/报告仍未验收 | `docs/ndt/stages/10-report.md:3-12`、`docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md:464-477` |
| 11 全链路验收 | 阶段报告明确未通过；前序门槛与正式报告数字追溯尚缺 | `docs/ndt/stages/11-report.md:3-10,30-46` |
| 12 部署/恢复 | 前置阶段 11 未通过，未见阶段 12 通过报告；不能据当前 Compose 推断发布就绪 | `docs/NDT_AGENT_REFACTOR_EXECUTION_PLAN.md:499-513` |

## 建议处理顺序

1. 先修 F00 的公共库读取回归，复跑阶段 2/3 权限与检索测试；再修 F01、F02，并用 Linux 进程故障注入与结果持久化测试封闭后两处风险。
2. 取得 U01–U04、U07 所需材料，完成真实 Linux 授权任务、独立数值 Golden 和阶段 6 故障/容量矩阵，再关闭 F04。
3. 在确认 U05/U06 与最新成果流程决策后，实现 F03 所需的结构化结果、证据和草稿版本绑定；同步 F05 文档。
4. 重跑阶段 7–11 的依赖链验收。只有阶段 11 通过后，再开展阶段 12 部署和恢复演练。

本报告中的「未通过」表示目前没有满足原计划的完整验收证据，不表示现有 Windows 基础运行版不可用。F01 为静态代码推断，其进程存活时间与资源影响需在目标 Linux 实测；F02/F03 为源码可直接确认的持久化与功能缺口。
