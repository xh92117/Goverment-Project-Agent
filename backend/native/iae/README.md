# IAE 冲击回波执行器

执行器通过厂商 C++ API 授权、读取同名 BIN/OAC3 原件，并生成原始 BMP。Windows 和 Linux 的新版 SDK 都提供图轴和评估参数接口。NDT Agent 负责准备任务目录、限制运行时间、处理取消和校验输出。

## 双平台发布

IAE 1.5.0 的厂商文件和预编译执行器随项目提供，Windows x64 位于 `instrument-sdks/iae/windows-data`，Linux x86_64 位于 `instrument-sdks/iae/linux`。数据分析中心和聊天均从当前部署的 SDK 目录执行。配置发布包保留这些相对路径，面向同版 NDT Agent 项目。

```text
python scripts/package_iae_sdk.py
```

脚本在 `instrument-sdks/plugins/iae` 登记当前包的清单和 CLI 摘要，并在 `outputs/iae-sdk-package` 生成 ZIP。ZIP 含对应平台的厂商文件、执行器、插件和分析 hook。部署时另行配置厂商授权。

## Windows x64

用 MSVC v143 x64、动态 C++ 运行库和厂商头文件构建。SDK 目录包含 AnaData.h、IAEAnaExport.h 和 IAE_Ana.dll。

### 提供图轴和评估参数的 Windows SDK

使用包含 GetAxis、GetCompIaeewrieevParams 和 GetMachineCode 的对应头文件与 DLL 构建执行器。DLL SHA-256 为 139e7ae384d7129ed22400e9aa7f7e33c62d22e8295f0674ca1853a8c044f74d。

    .\backend\native\iae\build.cmd <SDK_DIRECTORY> <OUTPUT_DIRECTORY> --result-data

项目已提供经过摘要校验的执行器和 DLL。将 Windows 授权放到 `instrument-sdks/iae/windows-data/IAE.lic`。管理员重新构建执行器后，可在 Gateway 和任务执行进程环境登记 `NDT_IAE_DATA_RUNNER_SHA256`。已有运行根目录设置同样适用于该路径。

    $env:NDT_IAE_DATA_RUNNER_SHA256 = (Get-FileHash -Algorithm SHA256 .\instrument-sdks\iae\windows-data\ndt-iae.exe).Hash.ToLowerInvariant()

新版执行器带 --result-data 运行时在 BMP 旁写出同主名的 .iae.json，汇报完成分析后读取的厂商数值。系统接纳任务后可下载结构化 JSON。MEM 和 FFTms 的横轴为 SDK 返回的深度，原生默认也使用深度轴。FFT 使用频率坐标。工作台在 PNG 预览旁显示刻度，下载的 BMP 保留厂商像素。测点里程与图片纵轴各自保留，文件名里程供交叉核对。

### 旧版 Windows SDK

```powershell
.\backend\native\iae\build.cmd <SDK_DIRECTORY> <OUTPUT_DIRECTORY>
```

默认输出目录为 `.tools/iae-runner-build/windows`。部署时在执行器目录放置对应版本的 `IAE_Ana.dll` 及该环境的 `IAE.lic`。

在 NDT Agent 中启用 IAE 时，将 `ndt-iae.exe`、`IAE_Ana.dll` 和 `IAE.lic` 放入 `instrument-sdks/iae/windows`。如部署已配置 `NDT_SOFTWARE_RUNTIME_ROOT`，则使用该目录下的 `iae/windows`。在启动 Gateway 与原生任务进程的环境中登记本次构建的执行器摘要。

```powershell
$env:NDT_IAE_RUNNER_SHA256 = (Get-FileHash -Algorithm SHA256 .\instrument-sdks\iae\windows\ndt-iae.exe).Hash.ToLowerInvariant()
```

数据分析中心选用 IAE 后可导入同名 BIN/OAC3，并在许可预检通过后提交分析。应用开放 1 至 2048 像素的宽高覆盖，默认配置按 SDK 文档显示 500 × 500。任务结果显示 PNG 预览，并提供原始 BMP 下载。

## Linux x86-64

Docker Gateway 和 Worker 镜像使用 Ubuntu 26.04 运行层。Linux x86_64 执行器和厂商库依赖 glibc 2.43、libstdc++（提供 GLIBCXX_3.4.32 或更高版本）及 OpenSSL 3。发行目录中的 `libIAE_Ana.so.1` 保存厂商 `libIAE_Ana.so.1.0.0` 的原始字节，文件名与 ELF SONAME 一致。

```sh
sh backend/native/iae/build.sh <SDK_DIRECTORY> <OUTPUT_DIRECTORY> --result-data
```

本机 Linux 启动时，在 `instrument-sdks/iae/linux` 放置该机器的 `IAE.lic` 并确保执行器可执行。Docker 部署使用宿主机绝对路径 `NDT_IAE_LINUX_LICENSE_PATH` 只读挂载授权。应使用最终部署的机器或容器从执行器直接取得机器码。Compose 使用 `NDT_TELEGRAPHPOLE_RUNTIME_HOSTNAME` 保持 Gateway 和 Worker 的宿主名一致，签发后沿用该值。

```sh
docker compose --env-file .env -f docker/docker-compose.server.yaml exec gateway /app/instrument-sdks/iae/linux/ndt-iae --machine-code
```

Linux 机器使用厂商签发的 Linux 授权。获取授权后可由预检确认，或使用同一容器中的 `ndt-iae --check-license` 检查。

## 调用

运行程序时先调用 `Authorize()`。参数使用不带扩展名的绝对路径，例如 `input.bin` 和 `input.oac3` 使用主名 `input`，输出使用同一目录或已创建的独立目录。每次分析使用新的 BMP 路径。

```text
ndt-iae --check-license
ndt-iae --machine-code
ndt-iae --input-stem INPUT_STEM --output-stem OUTPUT_STEM
ndt-iae --input-stem INPUT_STEM --output-stem OUTPUT_STEM --width 640 --height 480
```

显式设置图像大小时同时传宽和高，两者均为 1 至 4096 的整数。省略时保留 SDK 原生默认设置。Windows 执行器通过宽字符入口接收路径，按厂商接口定义将路径转换为 UTF-8。

| 退出码 | 含义 |
| --- | --- |
| 0 | 授权检查通过，或分析返回成功并产生非空 BMP |
| 2 | 参数、双原件或输出路径无效 |
| 3 | 厂商库拒绝授权 |
| 4 | `AnaFile` 返回非零状态，标准错误包含厂商状态码 |
| 5 | 厂商库返回成功后仍缺少有效输出文件 |
| 6 | 执行器遇到文件系统或 SDK 运行异常 |

## 厂商样例联调

带授权的环境可传完整的 `--spectrum` 或 `--waveform` 参数组，与厂商原始 BMP 对照。程序按 `Authorize`、`SetWaveAnaParams`、`SetSpecParams`、`SetBmpSize`、`AnaFile` 顺序调用，省略的设置组跳过对应调用。

```text
--spectrum analysis_type display_mode fft_type mem_mode pulse_correction amplitude_normalization fft_smoothing sensor_correction sensor_frequency sensor_damping maximum_time minimum_time time_interval start_frequency final_frequency
--waveform baseline_correction noise_treatment smoothing_passes integration_type trigger_noise bandpass_upper bandpass_lower bandpass_transition emd_order emd_skip_points
```

使用样例原件依次验证默认分析、在同一参数组中切换 FFT 和 MEM、仅覆盖图像尺寸。记录每次调用的参数、输出尺寸和图像摘要，与厂商参考图件对照后确定 setter 与 OAC3 的优先级。
