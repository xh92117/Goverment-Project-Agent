# 阶段 7 启动：NDT Agent、受控工具与执行记录

## 结论与前置门槛

按用户本轮“当前 v2.1.0 执行计划，开始阶段 7”的指令实施。仓库当前计划为
v2.1.1，沿用 v2.1.0 并按 D11 后置检测软件。本轮完成可独立验证的 Agent
接入、工具权限、参数等待/版本重验和持久操作记录，**阶段 7 未整体验收通过**。

阶段 3 的 U05 真实标准/专家评测未完成；阶段 5/6 缺 U01/U02/U03b/U04 的
真实 worker/Recipe/数值结果，U07 仍待定。没有生成模拟分析结果，没有推进
阶段 8 正式报告、审批、导出或阶段 9 前端。原始波形不进入 LLM。

| 项目 | 记录 |
|---|---|
| 日期 / 环境 | 2026-09-15；Windows、锁定 Python 3.12 依赖；隔离临时状态 |
| 仓库 | D:/program flies/智能体开发/NDT AGENT/Goverment-Project-Agent |
| 分支 / 基线 | feature/ndt-stage-0 / ecdef7ad763bab2d9bd9f97551123f46008bd9e6；初始工作树干净 |
| 实施提交 | 本报告同批次本地提交；使用 git log -1 -- docs/ndt/stages/07-report.md 定位 |
| 输入 | 当前执行计划、阶段 3/6 报告、材料台账、既有 NDT 服务与 Agent/运行时源码 |
| 契约版本 | ndt-tools-v1、ndt-prompt-v1、ndt-workflow v1；数据库 ndt-phase-7 |
| 新材料 | 无；本地脚本模型与合成标准仅验证软件路径 |

本轮遵循用户 AGENTS 与 karpathy-ponytail full，读取 backend/AGENTS、
CLAUDE、README、计划与相关源码/测试；没有引入新依赖。代码图首次 update
未刷新 commit 标记，随后 build + status 确认 ecdef7ad763b；查询工厂调用方，
定位到 Gateway start_run，并以实际源码/HTTP 验证动态执行。

## 修改范围

| 文件 | 原因与行为 |
|---|---|
| backend/app/ndt/agent.py | 独立应用层 NDT 工厂、固定 Prompt/Skill、严格工具列表、项目绑定及每次模型请求前的证据许可重验 |
| backend/app/ndt/tools/__init__.py | project/dataset/analysis/standards 共享服务封装；严格操作 schema、参数等待/恢复、操作记录 |
| backend/app/gateway/services.py | 运行参数/真实身份合并后，按 assistant_id 或 agent_name 选择 NDT 工厂；旧 Agent 不变 |
| backend/app/ndt/models.py、migrations.py | expand-only 新增 ndt_agent_threads / ndt_agent_actions，复合外键限定 owner/project/thread |
| backend/app/ndt/datasets.py | max_file_bytes=None 明确禁用此消费端的原件导入；HTTP 已有正数限制不变 |
| configs/ndt.agent.example.yaml、ndt.SOUL.example.md、skills/public/ndt-workflow/SKILL.md | 单主 Agent 按任务覆盖五种角色，无空转子 Agent；软件缺失、证据、复核与人工确认规则 |
| backend/tests/test_ndt_stage7.py | 工具/schema/许可/身份/版本/失败/持久状态及实际编译图测试 |
| backend/tests/test_ndt_stage4.py | 原阶段 1 升级测试增加阶段 7 的 expand-only 表与当前 revision 断言 |
| scripts/ndt_stage7_smoke.py、ndt_stage4_smoke.py | 复用隔离三账号 smoke；新增真实 Gateway→本地 OpenAI 脚本端点→NDT 工具→流式响应验证 |
| README、backend/README/CLAUDE、contracts/ndt、docs/ndt | 同步当前入口、限制、验证与回滚 |

没有 Harness → app 导入，没有 MCP、新队列、库绑定、依赖或前端变化。没有修改
客户数据或业务配置。HTTP 测试仅修改 runner 创建的临时 config，并在退出时恢复。

## 权限、版本与记录规则

- 身份取 require_current_user，项目取服务端运行上下文并由现有 Project 服务授权。
  模型不能指定 owner/project/thread；每次工具调用及模型请求前重验身份/项目。
- `(owner, thread)` 绑定唯一项目；换项目或给已有其他 Agent 的 AI 历史首次绑定 NDT
  会拒绝。固定工具只有 ndt_action、ask_clarification；bootstrap、工具组、MCP、
  subagent、用户 Skill/SOUL 配置不能扩大 NDT 工具集合。
- 模型伪造 approve/native/metrics 等调用无法进入业务服务；数据列表只给受控摘要，
  排除文件名、OAC 原文、任意参数注释与波形点。工具当前不提供批准/定稿/文件读写。
- search/evidence 强制 external_model 许可；历史已取证片段在下次模型请求前重验。
  许可撤销后停止继续发送该对话；不能降成 snippets 用途绕过。
- wait_parameters 记录 Dataset 当前版本/hash；新 NdtTools 实例可读该记录。
  resume 以及 submit 都重新检查当前版本，过期必须重新读取/确认。resume 仅验证
  输入未变，不表示用户批准。能力列表为空时 submit 保持阶段 5 门禁。
- 操作前提交 running，响应模型前记录状态/耗时/错误和获准引用；不存隐式思维链、
  标准正文或查询原文。异常消息映射为受控码。进程硬退出可能留下 running，表示
  未知；没有自动恢复/重派的虚假保证。工具 CancelledError 记录 interrupted。

## 验证记录

日志位于 Git 忽略的 `.tools/ndt-stage0/`。各测试集合有重叠，不累计为覆盖率。

| 检查 | 结果 | 日志 |
|---|---|---|
| 改动前完整后端 | 4472 passed / 63 failed / 24 skipped | stage7-before/pytest.log |
| 改动后完整后端 | 4488 passed / 64 failed / 24 skipped；新增失败仅新 Skill allowed-tools 格式 | stage7-after/pytest.log |
| 认证开启相关回归 | PASS：202 passed；包含 NDT 1–7、身份/边界、Gateway 与旧 Agent Skills | stage7-auth/pytest.log |
| 新 Skill 修正后 | PASS：45 passed，覆盖全部内置 Skill frontmatter、旧 Agent Skill 策略和 NDT 16 项用例 | stage7-skill-verified/pytest.log |
| 真实 HTTP/流式运行 | PASS：真实 Cookie/CSRF、已授权项目工具、其他账号/管理员在模型前拒绝、恶意运行参数不扩权 | stage7-http-final/startup.log |
| Ruff | 全后端 lint PASS；改动 Python lint/format PASS；全后端保留既有 41 个格式文件 | stage7-after/ruff-*.log、最终命令输出 |
| 基线逐项比较 | 原有 63 个失败节点全部保持；唯一新增为已修正的 Skill 格式；新增格式债务 0 | stage7-after/baseline-comparison.json |
| 代码图 | update + status：783 文件、11521 节点、101035 边；基线 commit 上含本轮暂存源码 | 本轮工具输出 |

新 Skill 元数据修正后定点复验，不再重复完整后端。完整套件的原始 64 failed
计数不改写为 63；最终状态须结合定点复验。不能声称全仓库全绿。

开发中还修复了编译图发现的 middleware.tools 属性命名冲突、只读 Dataset
构造限制，以及 Skill 格式问题。脚本模型 HTTP 初次被本机系统代理转发并返回
502；最终在隔离进程给 localhost 设置 NO_PROXY 后通过。另一次定点命令用了
不存在的测试文件而未收集测试，随后使用实际文件重跑，保留失败日志不冒充通过。

HTTP 模型端是本机脚本替身，不加载 pytest/conftest、不调用外部模型、无客户资料。
真实模型对提示注入/伪造标准/引用支持度的业务评测没有运行。确定性测试验证了
非法工具无法执行、许可过滤、无数值结果不会由工具伪造；不能推论模型自然语言
从不出错。真实 Linux .so、工程报告、完整前端及 U07 容量均未运行。

```powershell
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage7-before
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage7-after
.venv/Scripts/python.exe scripts/ndt_baseline.py backend --label stage7-skill-verified --auth true --tests tests/test_skills_bundled.py tests/test_lead_agent_skills.py tests/test_ndt_stage7.py
.venv/Scripts/python.exe scripts/ndt_baseline.py ndt-startup --label stage7-http-final
```

## 收敛复核、未完成项与回滚

源码复核：工厂分流仅影响 NDT，工具不复制 Project、Dataset、Analysis 或标准
业务规则；唯一新增持久状态为对话绑定与操作 trace。数据库引用含 owner/project，
返回正文前按来源许可重验。无工具可以加载库、写成果指标、审批、控制仪器或
调用通用 sandbox。本轮没有生产并发/内存/延迟结论。

下一步材料门槛保持不变：U05 真实标准与专家标注；U01/U02/U03b/U04 真实分析；
U07 容量目标；U06 方案/报告模板。正式报告事实/数值绑定、人类复核与导出留在
阶段 8；本轮不自动跨阶段。阶段 7 全面业务验收须补齐其依赖与真实模型验证。

回滚本轮提交可停用 NDT 工厂和工具，旧 Agent 继续运行；保留新增表、原件、
等待/执行记录、分析任务和证据。expand-only 无需删除新表或降级已有数据。
本轮只形成本地提交，不 push，不部署，不发送报告。
