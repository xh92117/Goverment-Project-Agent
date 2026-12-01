# 检测软件 CLI 插件

数据分析中心与项目数据分析师共用项目软件目录、输入匹配、预检和任务队列。工作台可上传或选择项目数据，自动带出唯一适用的操作，保留用户显式选择并显示格式冲突。对话使用 `software_match`、`software_sop` 和 `software_preflight`。只查询能力或任务的请求走目录或任务读取。两处均可按任务 ID 读取结果。

项目对话中，先上传的单件原件会保存为项目数据。在当前对话里补上传唯一匹配的同名原件时，配对接口重新核对原件的归属、版本和摘要，随后生成一个新的完整数据集。旧数据集和历史任务仍可按原 ID 读取。

## 部署与回退

1. 配置目标机的厂商运行库和授权。电杆和 IAE 分别使用 Windows x64 或 Linux x86_64 的运行目录。在容器部署时，Gateway 和分析 worker 使用相同的只读插件部署目录与版本化清单。
2. 对电杆或 IAE 的 `configs/ndt-software/<software_id>/plugin.json` 原始字节计算 SHA-256。把 `backend/native/ndt_sdk_plugin.py` 复制到部署根目录下对应的软件子目录。部署根目录由 `NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR` 指定，默认是 SDK 安装根下的 `plugins`。
3. 在软件子目录写入 `<清单 SHA-256>.json`。字段为 `program`（同目录的文件名）、`sha256`（该文件的 SHA-256）、`enabled`（布尔值）。绑定和程序由管理员维护。预检时验证部署摘要，任务固定清单、程序和随预检返回的 SDK 二进制摘要。
4. 分别完成授权机器上的验证。将绑定的 `enabled` 设为 `false` 可退回随包保存的 v1 清单。已入队的任务仍读取提交时的清单和程序。更新时保留旧绑定、对应程序及以原始 SHA-256 命名的历史清单。原版本缺失时，任务回执会报告原因。

NDT Agent 默认从 `instrument-sdks/plugins/telegraphpole` 和 `instrument-sdks/plugins/iae` 加载已登记的电杆 1.6.0 与 IAE 1.5.0。工作台与聊天工具共用登记和预检。历史清单按原始摘要保留。

电杆使用原文件参数分析，修改参数仍按厂商接口和执行器的验收条件开放。Windows 本机授权放在 `instrument-sdks/telegraphpole/windows/TelegraphPole.lic`。服务器 Compose 读取 `NDT_TELEGRAPHPOLE_LINUX_LICENSE_PATH` 和 `NDT_IAE_LINUX_LICENSE_PATH`，由 Gateway 与 Worker 只读挂载各自的目标环境授权。 [IAE 构建和部署](../../backend/native/iae/README.md)

## 第三方插件协议

新增软件将 `ndt-software-package-v2` 清单登记为 `<software_id>/manifest.json`，`adapter_id` 为 `ndt-sdk-cli-v1`。在操作中声明已支持的输入格式、是否有配套原件、参数及默认值、项目方法约束、匹配词、配方版本和结果类型。沿用已支持的格式和结果类型时，加入清单及部署绑定即可发现并执行。项目提交仍使用清单返回的 `recipe_id` 与版本。

- 子命令 `preflight` 和 `run` 从标准输入读取一个 UTF-8 JSON 对象，向标准输出写一个 UTF-8 JSON 回执。诊断写到标准错误。两个回执均含 `protocol: "ndt-sdk-cli-v1"`。
- 请求包含软件及操作版本、包摘要、受控原件引用、数据快照和参数。`preflight` 回复包含 `input_format`、`input_errors`、`missing`、`blockers` 与 `parameter_resolution`。成功预检返回 `effective_parameters`，每个值带单位和来源。若提供 `binary_sha256`，执行时需保持一致。
- `run` 接收预检固定的参数与二进制摘要。回复提供 `outcome` 及失败时的 `error_code`。JSON 结果提供 `vendor_json`、`vendor_result` 和可选 `record_results`。图件写入 CLI 临时工作目录的 `result.bmp`，回执提供 `image_bmp`。平台校验并保存 BMP，另生成 PNG 预览。Windows 厂商程序也在临时工作目录读取输入副本，避免项目任务路径过长。

## 验收入口

离线用例覆盖两套插件的 HTTP 工作台与项目对话工具入口、跨入口回读、缺件补传、幂等提交、坏包隔离与停用后继续处理已排队任务。Windows 电杆授权机可设置 `NDT_RUN_REAL_POLE_PLUGIN=1` 后执行 `pytest -q -s tests/test_ndt_sdk_plugins.py`，对照旧配方、HTTP 提交和项目对话工具提交的真实厂商 JSON。

### Windows IAE 工作台

导入同名 BIN/OAC3 后可查看单通道原始波形和切换记录。「分析参数设定」支持 FFT、FFTms、MEM 及对应频谱参数，也可调整图件宽高。未选择自定义设置时沿用 SDK 默认。聊天通过同一插件契约传递用户指定字段。请求设置频谱参数时，插件以 OAC3 声明补齐厂商接口要求的参数，并保留输入原件。

桌面样例已在授权 Windows 环境从浏览器完成导入、波形切换、默认分析、显式 FFT 功率频谱分析和下载。默认图件为 500 × 500，显式参数任务为 640 × 500。项目对话工具入口实跑了 FFTms 功率频谱和宽度覆盖。图件摘要、任务 ID 及参数来源详见本地 `outputs/iae-workbench-windows-20261127/` 验收记录。

此功能由已登记的 Windows 执行器提供。原始波形按采样点和原始幅值显示，频率单位按 SDK 字段保留。Linux Docker 版仍需通过目标环境授权和运行验收。

### Windows 电杆实跑记录

2026-11-27 使用仓库随 Windows SDK 保存的 `1.bin` 和 `1.oac3`，按原文件参数运行。BIN SHA-256 为 `48b64176a8a8cbb3c6728b0283325e1a71d93e8e0badb81e827c6611c23708af`，原件组合摘要为 `20b919718ea24062a83e9960ec28bd78056f3d4c0c6829e1f3003307699d0766`。

| 入口 | 临时验收库任务 ID |
| --- | --- |
| 旧配方 | `62ed945e33f948258bbd4e99e5976ebf` |
| 插件 · 工作台 HTTP | `0a7bfdc048ff406bae9b21b108856667` |
| 插件 · 项目对话工具 | `f3f1090267154d24a3dd9ec7ace10c1c` |
| 插件 · Chromium 工作台 | `3608bcf1361f47d5ade777e99bea5608` |

前三次任务均成功，厂商 JSON 的 SHA-256 同为 `4954411c44c8871038b4c574050f068b3de199ead582056dd9584c9bbbcc565c`，`record_results` 均为空。Chromium 工作台使用电杆插件 1.6.0，完成导入、自动匹配、点击提交、按任务 ID 读取和下载，下载 JSON 摘要相同。

这组实跑覆盖 Windows 原文件参数路径。真实模型自然语言回合、Linux 授权计算和电杆调参需分别验收。
