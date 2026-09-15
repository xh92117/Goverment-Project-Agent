# 阶段 4：原件、波形输入与 Dataset 契约

依据执行计划 v2.1.1 / D11–D12。支持下述明确选择的 BIN/OAC 方言与逐点 CSV，其他文件保留为通用原件。扩展名不触发自动猜测；不解压、不执行公式、不加载 pickle、不转 Markdown、不调用 native 或模型。文件 valid 只表示输入校验通过，软件输入映射及工程数值验收按用户要求后置。

## API

所有路径以 `/api/ndt/projects/{project_id}/datasets` 为前缀，使用现有真实认证和 Cookie CSRF。owner 只取服务端上下文，管理员无其他账号私有 Dataset 的默认权限；越权和对象不存在均返回 404。读写先核验 owner-scoped NDT Project。

| 方法 / 后缀 | 请求 | 响应 |
|---|---|---|
| POST 空后缀 | `?filename=sample.dat`，`Content-Type: application/octet-stream`，原始二进制 body，Idempotency-Key | Dataset v1；HTTP 200 |
| GET 空后缀 | `limit=50`（1–100）、`offset=0` | 当前账号/项目的 Dataset 列表，按创建时间降序、ID 排序 |
| GET `/{dataset_id}` | 可选 `version=N`，N≥1 | 当前或指定历史 metadata/validation 快照 |
| POST `/{dataset_id}/validate` | Idempotency-Key + 下述 JSON | 新快照；不改变原件和历史快照 |
| GET `/{dataset_id}/preview` | 可选 version、record=0、channel=0、limit=1024 | valid 格式返回原始抽样点；最多 2048 点/128 KiB，否则空点与明确状态 |
| GET `/{dataset_id}/exchange` | 可选 `version=N` | valid BIN 版本流式导出下述 CSV；其他状态 409 |
| GET `/{dataset_id}/raw` | 无宿主路径参数 | 重新授权、复核类型/大小/SHA-256 后，强制 attachment 下载 |

导入为单文件原始请求流，拒绝 multipart 和 Content-Encoding 压缩包装；单文件上限复用 `uploads.max_file_size` 与 `uploads.max_total_size` 的较小值及原有配置别名/默认值（默认分别 50/100 MiB）。逐块累计检查，不信任 Content-Length，磁盘写入分片最大 64 KiB。此上限为现有软件保护值，不代表 U07 的容量承诺。文件名仅为显示 metadata：复用 basename 规范化、拒绝控制字符和不安全名称，存储键由服务端 UUID 生成。

校验请求示例（**仅说明契约，数值不是检测默认参数**）：

```json
{
  "expected_version": 1,
  "parameters": {
    "sampling_rate": {
      "value": 8000.0,
      "unit": "Hz",
      "source": "开发合成样例的用户声明，不是 U03 验收材料"
    }
  }
}
```

parameters 为完整替换，省略即空对象；最多 32 项，名称 1–80 字符，value 为有限数值或 1–500 字符字符串，unit 为 1–80 字符，source 为 1–500 字符。空白单位/来源、布尔值、非有限数、未知 JSON 字段拒绝。服务端保留用户声明，不推导采样率、时间轴或波速，也不将自由名称自动映射到软件参数。正式参数集合、单位和适用条件必须随 U03 冻结。

## 明确选择的格式

先接收 BIN 原件，再调用 validate：`{"expected_version":1,"waveform_format":{"kind":"bin-oac-f32le-v1","oac_text":"同名 OAC 的完整 JSON 文本"}}`。OAC 最长 16384 字符，调用方将 UTF-8 BOM 或 GB18030 解码后提交；文本及其 UTF-8 SHA-256 存入不可变快照。该 hash 不是 OAC 原文件字节 hash；本机验收清单另记原文件 hash。

BIN 规则：小端 IEEE-754 float32，记录→点→传感器交错；每记录 8192 点、2 传感器、4 微秒、V。OAC 必须精确匹配 SmpInfo_Scan=8192、SmpInfo_Channels=2、SmpInfo_SmpClk=4、SmpInfo_SmpDatatype=1351、SmpInfo_dataformat=0，SmpInfo_DetDataSaveCounter 为 1–800 整数。大小须等于记录数×8192×2×4，值必须有限。缺 OAC 为 needs_parameters；重复键、格式码/长度错误、非有限值为 invalid。此方言限定于样本交叉验证与用户说明，不代表厂商所有版本的格式规范。

CSV 请求：`{"expected_version":1,"waveform_format":{"kind":"waveform-csv-v1"}}`，不得带 OAC。UTF-8（可 BOM），严格表头 `record,sample,time_us,sensor_1_v,sensor_2_v`；记录与点从 0 连续递增，每记录 8192 行，时间为 sample×4 微秒（绝对比较精度 1e-9 微秒），两个电压须有限且在 float32 范围内。最多 800 记录、每行 256 字符，仍受上传字节限额约束。错列、缺行、公式和时间轴不符均拒绝。原样本目录中的声速/能量 CSV 是分析结果，不属于此交换格式。

BIN 导出保留全部记录和点，用可精确回读的十进制表示电压，重打包 float32 可恢复原 BIN hash。导出可能大于原 BIN，再导入仍遵守上传上限。预览按样本序号均匀抽取实际点、保留首末点；channel 0/1 对应传感器 1/2，record 不得越界。time_origin=record_start，不解释触发延迟或标定；不自动删除说明中未标为有效的记录，不承诺峰值保真。自由 parameters 仅是注释，不覆盖这些采集元数据或控制解析。

## 状态与版本

- schema_version=ndt-dataset-v1；新增可空 waveform_format/waveform。明确格式校验用 waveform-v1，通用路径保持 raw-intake-v1；阶段 1 header 仍为 1.0.0。
- source_format 为 unconfirmed 或上述两种格式；method=impact_echo、analysis_ready=false，不能提交分析。
- 刚接收的非空原件为 needs_parameters；未选择 waveform_format 时沿用 U03_format_and_parameter_mapping_required。明确选择格式并校验通过后才为 valid。
- 空原件：`invalid` / `empty_file`，仍保留空文件 hash 与原件身份，便于追溯失败输入。
- 重新校验发现缺文件、类型/链接/大小/hash 异常：新版本为 `invalid` / `raw_integrity_failed`；旧状态保留，下载/预览实时拒绝异常原件。
- valid 只证明输入规则通过，不证明标定、工程有效性或软件可分析性。
- valid 格式预览为 ready；invalid/needs_parameters 返回空点及相应状态；未选择格式保持 waiting_for_format_confirmation。历史版本按当时快照读取。
- metadata 修改与校验结果在同一事务生成 N+1 快照；expected_version 条件更新使并发修改最多一个成功。分析阶段须固定引用 dataset_id/revision/raw_sha256，不能跟随可变 head。

## 存储、幂等与故障

原件在 `Paths.user_dir(owner)/ndt/datasets/<artifact_id>/raw`；暂存在同根 `.incoming-<artifact_id>/raw`。该目录位于聊天、Project 与通用 Agent 文件根之外。复用现有路径隔离/Project 保留根防护，拒绝 symlink/junction 重定向；用户不能指定存储路径。POSIX 原件模式为 0400，目录 0700；Windows 使用只读位。生产 OS 账号与挂载隔离仍需 U01/U07 的目标 Linux 验证，文件位不代替操作系统隔离。

写入原件并保存 hash → fsync → 唯一目录发布 → 同一 SQL 事务登记 Artifact、Dataset、版本 1 和幂等响应。数据库事实来源仍为现有 NDT 应用表；只增建 `ndt_dataset_versions`，迁移 revision 为 `ndt-phase-4`，保留已有 `ndt-phase-1` 记录，不改/删旧表。无新依赖、第二套队列或外部存储。

| 场景 | 明确行为 |
|---|---|
| 同 owner + 同幂等键 + 同项目/规范化文件名/hash/大小 | 原始导入响应重放，包括版本 1；后续 metadata 修改不会改写该响应 |
| 同键异 payload | 409；不覆盖任何原件 |
| 不同键重复字节、同名文件 | 独立 Dataset/Artifact；不跨账号做内容去重或泄漏文件存在性 |
| 两进程同键并发 | 数据库键约束决定一个权威响应；另一方重放；不依赖进程内锁 |
| 超限、断传、协程取消、写盘失败 | 不登记 Dataset，只清理本次未发布暂存；修复后重新完整发送同键请求，不支持断点续传 |
| 原件已发布但数据库未提交 | 保留未登记孤儿原件；同键重试重新安全接收，不把孤儿当成成功 Dataset |
| 数据库已提交但响应丢失 | 保留正式原件；同键重试返回已提交结果，不删除可能成功的对象 |
| 硬进程崩溃 | 可能留下 `.incoming-*` 或未登记原件；当前不自动清理，不能按文件年龄删除正式对象 |
| 删除聊天/普通项目文件 | 不触及 Dataset；旧 Project DELETE 不能绕过 NDT 规则 |

HTTP：422 输入错误，415 传输类型不支持，413 超限，404 不存在/越权，409 版本/幂等/原件完整性冲突，507 磁盘空间/配额错误，503 存储或数据库暂不可用。错误不返回宿主路径。发生断传的客户端可能收不到 HTTP 响应，应按同键重发。

孤儿不参与列表、下载或分析。当前保留策略优先避免误删，修复连接/空间后重发即可恢复业务请求；清理策略、配额和硬崩溃回收时限随 U07 冻结。运维核查须先停止新写入并备份，再将数据库 `ndt_artifacts.storage_key` 与目录逐项比对；未经核实不删除原件。此次没有自动 GC 或以年龄认定无引用的捷径。

## 验证与回滚

`python scripts/ndt_baseline.py backend --label stage4 --auth true --tests tests/test_ndt_stage4.py tests/test_ndt_stage1.py tests/test_ndt_contracts.py tests/test_harness_boundary.py`

`python scripts/ndt_baseline.py ndt-startup --label stage4-http` 同时运行标准与 Dataset 的真实 Gateway/账号/CSRF 流程；新增 Dataset 检查包含三账号同名导入、下载、版本、删除聊天及跨用户访问拒绝。

设置 `NDT_DATASET_IMPORT_ENABLED=false` 并重启可关闭新导入；保留所有已登记原件、快照和数据库，既有读取/复核可继续。若回退代码，只回退阶段 4 新 Router/服务，保留 expand-only 表。U03 到位后修复/新增解析器必须使用新 validator 版本重新校验，不改历史结果；本轮不进入阶段 5。
