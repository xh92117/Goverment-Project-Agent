"""Deployment-pinned IAE runner and the initial native image profile."""

from __future__ import annotations

import json
import math
import os
import platform
import re
import shutil
import stat
import subprocess
import time
from pathlib import Path
from threading import Event

from app.ndt import software_runtime
from app.ndt.iae_results import parse_sdk_result
from app.ndt.iae_settings import EVALUATION_FIELDS, FULL_SETTINGS_VERSION, SWITCH, WAVEFORM_FIELDS, evaluation_oac3, resolve_extra_settings
from app.ndt.software_inputs import FLOAT32_MAX, IAE_SPECTRUM_ENUMS, IAE_SPECTRUM_FLOATS, IAE_SPECTRUM_SWITCHES
from app.ndt.software_runtime import NativeExecutionError

RECIPE_ID = "iae.impact-echo-contour"
RECIPE_VERSION = "1.0.0"
SPECTRUM_OPERATION_VERSION = "1.1.0"
DATA_OPERATION_VERSION = "1.2.0"
DATA_OPERATION_VERSIONS = (DATA_OPERATION_VERSION, FULL_SETTINGS_VERSION)
ADAPTER_VERSION = "iae-native-cli-v1"
PARAMETER_NAMES = ("image_width", "image_height")
PROFILE_VERSION = "iae-native-defaults-v1"
DEFAULT_PARAMETERS = dict.fromkeys(PARAMETER_NAMES, 500)
SPECTRUM_PROFILE_VERSION = "iae-spectrum-v1"
METHODS = ("fft", "fftms", "mem")
SPECTRUM_KEYS = (*IAE_SPECTRUM_ENUMS, *IAE_SPECTRUM_SWITCHES, *IAE_SPECTRUM_FLOATS)
# Public parameter names map to the documented SetSpecParams argument order.
SPECTRUM_FIELDS = {
    "analysis_method": ("m_iSpecAnaType", "选项", METHODS, METHODS),
    "fft_type": ("m_iFFTType", "选项", ("amplitude", "power"), METHODS[:2]),
    "frequency_start": ("fxStart", "SDK 频率单位", (), METHODS[:2]),
    "frequency_end": ("fxFinal", "SDK 频率单位", (), METHODS[:2]),
    "mem_mode": ("m_iMEMMode", "选项", ("auto", "stability", "resolution"), ("mem",)),
    "mem_time_min": ("fTmin", "ms", (), ("mem",)),
    "mem_time_max": ("fTmax", "ms", (), ("mem",)),
    "mem_time_interval": ("fTint", "ms", (), ("mem",)),
}
EXTRA_SPECTRUM_FIELDS = {
    "spectrum_display": ("m_iDspSpec", "选项", ("standard", "logarithmic", "power"), METHODS),
    "pulse_correction": ("m_iMODPULSE", "选项", SWITCH, METHODS),
    "amplitude_normalization": ("m_iNORML", "选项", SWITCH, METHODS),
    "fft_smoothing": ("m_iSMOOTHFFT", "选项", SWITCH, METHODS),
    "sensor_correction": ("m_iMODSENRESN", "选项", SWITCH, METHODS),
    "sensor_frequency": ("m_fSENDOMFRQ", "SDK 频率单位", (), METHODS),
    "sensor_damping": ("m_fSENDAMPRATIO", "比值", (), METHODS),
}
IMAGE_UNIT = "像素"
MIN_DIMENSION = 1
MAX_DIMENSION = 2048
MAX_BMP_BYTES = MAX_DIMENSION * MAX_DIMENSION * 4 + 65536
RUNNER = "ndt-iae.exe"
LIBRARY = "IAE_Ana.dll"
LINUX_RUNNER = "ndt-iae"
LINUX_LIBRARY = "libIAE_Ana.so.1"
LICENSE = "IAE.lic"
LIBRARY_SHA256 = "67e1bfbe4970bbf9a453f8f1d352b530e00e46cadc733abe9394d28671ad8c6f"
DATA_LIBRARY_SHA256 = "139e7ae384d7129ed22400e9aa7f7e33c62d22e8295f0674ca1853a8c044f74d"
DATA_RUNNER_SHA256 = "16b6dee339e55e78e24c3e93bcd814e33bdc67835cd5239d7219727a9e90dc98"
LINUX_LIBRARY_SHA256 = "6c4743d5cb66048ecc9262acd25fdf959f74493cf58f5d7d24af1e9b8b56fb24"
LINUX_RUNNER_SHA256 = "ddca74bd648c79e02461687fee8f1743e2c0f87bf0cf5fda2b6c7230076e62ed"
RESULT_BMP = "result.bmp"
RESULT_DATA = "result.iae.json"
MAX_RESULT_DATA_BYTES = 4096
RESULT_WARNINGS = [
    "等值线图为 IAE 软件原始输出。图中单位、坐标和算法解释仍需对照核验。",
    "本接口提供图件。厚度、缺陷及工程判定需有经验证的数值和适用依据。",
]
DATA_WARNINGS = ["设计厚度和测点距离来自 SDK 评估配置，工程判定需另有实测依据。"]


def resolve_parameters(values: dict, *, spectrum: dict | None = None, full_settings: bool = False) -> dict:
    """Resolve overrides while preserving every value's origin."""
    spectrum_fields = SPECTRUM_FIELDS
    if full_settings:
        spectrum_fields = SPECTRUM_FIELDS | EXTRA_SPECTRUM_FIELDS | {
            name: (key, unit, choices, ("mem", "fftms"))
            for name, (key, unit, choices, _) in SPECTRUM_FIELDS.items()
            if name.startswith("mem_time_")
        }
    allowed = set(DEFAULT_PARAMETERS)
    if spectrum is not None:
        allowed.update(spectrum_fields)
    if full_settings:
        allowed.update(WAVEFORM_FIELDS, EVALUATION_FIELDS)
    if values.keys() - allowed:
        raise ValueError("包含当前 IAE 操作未开放的分析参数。")
    effective = {}
    for name, default in DEFAULT_PARAMETERS.items():
        if name not in values:
            effective[name] = {"value": default, "unit": IMAGE_UNIT, "source": "sdk_default"}
            continue
        override = values[name]
        value = override["value"]
        if type(value) not in (int, float) or not MIN_DIMENSION <= value <= MAX_DIMENSION or math.trunc(value) != value or override["unit"] != IMAGE_UNIT:
            raise ValueError(f"图像宽度和高度须为 {MIN_DIMENSION}–{MAX_DIMENSION} {IMAGE_UNIT}的整数。")
        effective[name] = {**override, "value": int(value)}
    settings = {}
    if values.keys() & DEFAULT_PARAMETERS.keys():
        settings["image_size"] = {"width": effective["image_width"]["value"], "height": effective["image_height"]["value"]}
    resolution = {
        "profile_version": PROFILE_VERSION if spectrum is None else SPECTRUM_PROFILE_VERSION,
        "effective_parameters": effective,
        "sdk_settings": settings,
        "algorithm_source": "sdk_default_or_oac3",
    }
    if full_settings:
        resolve_extra_settings(values, settings, effective)
        resolution["profile_version"] = "iae-full-settings-v1"
    if spectrum is None:
        return resolution
    if not values.keys() & spectrum_fields.keys():
        effective["analysis_method"] = {"value": "sdk_default", "unit": "选项", "source": "sdk_default"}
        resolution["algorithm_source"] = "sdk_default"
        return resolution

    method = values.get("analysis_method", {}).get("value", METHODS[spectrum["m_iSpecAnaType"]])
    if method not in METHODS:
        raise ValueError("频谱分析方法须为 FFT、FFTms 或 MEM。")
    sdk_spectrum = {key: spectrum[key] for key in SPECTRUM_KEYS}
    for name, (key, unit, choices, methods) in spectrum_fields.items():
        override = values.get(name)
        if method not in methods:
            if override is not None:
                raise ValueError(f"所选分析方法不能使用参数 {name}。")
            continue
        if override is None:
            value = sdk_spectrum[key]
            if choices:
                if not 0 <= value < len(choices):
                    raise ValueError(f"OAC3 参数 {name} 超出可用选项。")
                value = choices[value]
            effective[name] = {"value": value, "unit": unit, "source": "source_oac3"}
            continue
        value = override["value"]
        if override["unit"] != unit:
            raise ValueError(f"参数 {name} 的单位应为 {unit}。")
        if choices:
            if value not in choices:
                raise ValueError(f"参数 {name} 的取值不正确。")
            sdk_spectrum[key] = choices.index(value)
        else:
            if type(value) not in (int, float) or not 0 <= value <= FLOAT32_MAX:
                raise ValueError(f"参数 {name} 须为有效的非负数值。")
            sdk_spectrum[key] = value
        effective[name] = override
    if any(sdk_spectrum[key] not in (0, 1) for key in IAE_SPECTRUM_SWITCHES):
        raise ValueError("OAC3 频谱开关必须为 0 或 1 才能应用自定义设置。")
    if values.keys() & {"mem_time_min", "mem_time_max", "mem_time_interval"}:
        if not (0 <= sdk_spectrum["fTmin"] < sdk_spectrum["fTmax"] and 0 < sdk_spectrum["fTint"] <= sdk_spectrum["fTmax"] - sdk_spectrum["fTmin"]):
            raise ValueError("MEM 时间上限须大于下限，时间间隔须为正且不超过该时间范围。")
    if values.keys() & {"frequency_start", "frequency_end"} and not 0 <= sdk_spectrum["fxStart"] < sdk_spectrum["fxFinal"]:
        raise ValueError("FFT 截止频率须大于起始频率，且起始频率不得小于零。")
    settings["spectrum"] = sdk_spectrum
    resolution["algorithm_source"] = "explicit" if "analysis_method" in values else "source_oac3"
    return resolution


def runtime_directory(*, data_enabled: bool = False) -> Path:
    if software_runtime.runtime_platform() == "linux":
        directory = "linux"
    else:
        directory = "windows-data" if data_enabled else "windows"
    return software_runtime.runtime_root() / "iae" / directory


def runtime_binary_hashes(*, data_enabled: bool = False) -> dict[str, str]:
    if software_runtime.runtime_platform() == "linux":
        if not data_enabled:
            return {}
        runner, library = LINUX_RUNNER, LINUX_LIBRARY
        library_sha256, bundled_runner = LINUX_LIBRARY_SHA256, LINUX_RUNNER_SHA256
    else:
        runner, library = RUNNER, LIBRARY
        library_sha256 = DATA_LIBRARY_SHA256 if data_enabled else LIBRARY_SHA256
        bundled_runner = DATA_RUNNER_SHA256 if data_enabled else ""
    env = "NDT_IAE_DATA_RUNNER_SHA256" if data_enabled else "NDT_IAE_RUNNER_SHA256"
    runner_sha256 = os.getenv(env, bundled_runner).strip().lower()
    hashes = {library: library_sha256}
    if re.fullmatch(r"[0-9a-f]{64}", runner_sha256):
        hashes[runner] = runner_sha256
    return hashes


def _installation_blockers(root: Path, hashes: dict[str, str]) -> list[str]:
    selected = software_runtime.runtime_platform()
    if selected not in {"windows", "linux"} or platform.machine().lower() not in {"amd64", "x86_64"}:
        return ["IAE 执行器支持 Windows x64 和 Linux x86_64。"]
    runner = LINUX_RUNNER if selected == "linux" else RUNNER
    if runner not in hashes:
        return ["尚未配置 IAE 执行器及其 SHA-256。"]
    try:
        if any(parent.is_symlink() or parent.is_junction() for parent in (root, root.parent)):
            raise OSError("redirected IAE runtime")
        blockers = []
        for name, expected in hashes.items():
            path = root / name
            if not path.is_file() or path.is_symlink() or not 0 < path.stat().st_size <= 16 * 1024 * 1024 or software_runtime.digest(path) != expected:
                blockers.append(f"{name} 缺失或与登记的 IAE 版本不一致。")
        if selected == "linux" and (root / runner).is_file() and not os.access(root / runner, os.X_OK):
            blockers.append("IAE Linux 执行器没有执行权限。")
        license_path = root / LICENSE
        if not license_path.is_file() or license_path.is_symlink() or not 0 < license_path.stat().st_size <= 65536:
            blockers.append("尚未配置 IAE 厂商授权文件 IAE.lic。")
        return blockers
    except OSError:
        return ["IAE 安装文件暂不可读取。"]


def _run(
    root: Path, arguments: list[str], stop: Event, timeout: float,
    *, working_directory: Path | None = None, parent_process_group: bool = False,
) -> int:
    if stop.is_set():
        raise NativeExecutionError("cancelled")
    deadline = time.monotonic() + timeout
    selected = software_runtime.runtime_platform()
    if selected == "windows":
        runner = RUNNER
        job = software_runtime.WindowsJob()
        process_options = {"creationflags": subprocess.CREATE_NO_WINDOW}
    else:
        runner = LINUX_RUNNER
        job = None if parent_process_group else software_runtime.PosixProcessGroup()
        process_options = {"start_new_session": not parent_process_group}
    process = None
    attached = False
    try:
        process = subprocess.Popen(
            [str(root / runner), *arguments],
            cwd=working_directory or root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **process_options,
        )
        if job:
            job.attach(process)
            attached = True
        while process.poll() is None:
            if stop.wait(0.05):
                raise NativeExecutionError("cancelled")
            if time.monotonic() >= deadline:
                raise NativeExecutionError("timeout")
        if stop.is_set():
            raise NativeExecutionError("cancelled")
        return process.returncode
    except OSError as exc:
        code = "application_control_blocked" if getattr(exc, "winerror", None) == 4551 else "vendor_process_failed"
        raise NativeExecutionError(code) from exc
    except subprocess.SubprocessError as exc:
        raise NativeExecutionError("vendor_process_failed") from exc
    finally:
        try:
            if job and attached:
                job.stop(process)
            elif process and process.poll() is None:
                process.kill()
                process.wait(timeout=5)
        except subprocess.SubprocessError as exc:
            raise NativeExecutionError("stop_unconfirmed") from exc
        finally:
            if job:
                job.close()


def runtime_status(*, data_enabled: bool = False, parent_process_group: bool = False) -> dict:
    root = runtime_directory(data_enabled=data_enabled)
    hashes = runtime_binary_hashes(data_enabled=data_enabled)
    blockers = _installation_blockers(root, hashes)
    if not blockers:
        try:
            exit_code = _run(root, ["--check-license"], Event(), 5, parent_process_group=parent_process_group)
            if exit_code == 3:
                blockers.append("IAE SDK 拒绝当前授权，请核对授权文件和目标机器。")
            elif exit_code in {126, 127} and software_runtime.runtime_platform() == "linux":
                blockers.append("IAE Linux 执行器加载失败，请核对 x86_64、glibc 和动态库。")
            elif exit_code != 0:
                blockers.append("IAE 授权预检未完成，请核对厂商运行库。")
        except NativeExecutionError as exc:
            blockers.append(
                {
                    "application_control_blocked": "Windows 应用控制策略阻止了 IAE 执行器，请部署受信任的构建。",
                    "timeout": "IAE 授权预检超时。",
                }.get(exc.code, "IAE 授权预检未完成，请核对厂商运行库和设备环境。")
            )
    return {
        "state": "blocked" if blockers else "ready",
        "can_execute": not blockers,
        "blockers": blockers,
        "warnings": DATA_WARNINGS if data_enabled else RESULT_WARNINGS,
        "adapter_version": ADAPTER_VERSION,
    }


def execution_defaults(*, data_enabled: bool = False) -> dict:
    return {
        "adapter_version": ADAPTER_VERSION,
        "platform": software_runtime.runtime_platform(),
        "binary_sha256": runtime_binary_hashes(data_enabled=data_enabled),
        "warnings": DATA_WARNINGS if data_enabled else RESULT_WARNINGS,
    }


def execute(
    work: Path, raw: Path, companion: Path, snapshot: dict, stop: Event, parameters: dict,
    *, spectrum_enabled: bool = False, data_enabled: bool = False, full_settings: bool = False,
    parent_process_group: bool = False,
) -> dict:
    started = time.monotonic()
    root = runtime_directory(data_enabled=data_enabled)
    defaults = execution_defaults(data_enabled=data_enabled)
    hashes = defaults["binary_sha256"]
    code, exit_code = None, None
    data = None
    try:
        try:
            spectrum = snapshot["software_metadata"]["spectrum_values"] if spectrum_enabled else None
            resolution = resolve_parameters(parameters, spectrum=spectrum, full_settings=full_settings)
        except (ValueError, TypeError, KeyError):
            raise NativeExecutionError("invalid_parameters") from None
        if stop.is_set():
            raise NativeExecutionError("cancelled")
        if _installation_blockers(root, hashes):
            raise NativeExecutionError("runtime_unavailable")
        work.mkdir(parents=True, exist_ok=False)
        work = work.resolve(strict=True)
        # The vendor recommends using the same stem for the input pair and BMP.
        stem = work / "result"
        staged = {stem.with_suffix(".bin"): snapshot["raw_sha256"], stem.with_suffix(".oac3"): snapshot["companion"]["sha256"]}
        for source, target in zip((raw, companion), staged, strict=True):
            shutil.copyfile(source, target)
        if any(software_runtime.digest(path) != expected for path, expected in staged.items()):
            raise NativeExecutionError("input_changed")
        if overrides := resolution["sdk_settings"].get("evaluation_oac3_overrides"):
            metadata = stem.with_suffix(".oac3")
            try:
                metadata.write_bytes(evaluation_oac3(metadata.read_bytes(), overrides))
            except ValueError as exc:
                raise NativeExecutionError("invalid_parameters") from exc
            staged[metadata] = software_runtime.digest(metadata)
        arguments = ["--input-stem", str(stem), "--output-stem", str(stem)]
        if data_enabled:
            arguments.append("--result-data")
        if spectrum_settings := resolution["sdk_settings"].get("spectrum"):
            arguments.extend(["--spectrum", *(str(spectrum_settings[key]) for key in SPECTRUM_KEYS)])
        if waveform_settings := resolution["sdk_settings"].get("waveform"):
            arguments.extend(["--waveform", *(str(waveform_settings[key]) for key in WAVEFORM_FIELDS)])
        if image_size := resolution["sdk_settings"].get("image_size"):
            arguments.extend(["--width", str(image_size["width"]), "--height", str(image_size["height"])])
        exit_code = _run(
            root, arguments, stop, software_runtime.TIMEOUT_SECONDS,
            working_directory=work, parent_process_group=parent_process_group,
        )
        if exit_code:
            raise NativeExecutionError({2: "invalid_parameters", 3: "license_invalid", 5: "invalid_vendor_result"}.get(exit_code, "vendor_process_failed"))
        if any(software_runtime.digest(path) != expected for path, expected in staged.items()):
            raise NativeExecutionError("input_modified_by_vendor")
        bmp = work / RESULT_BMP
        try:
            info = bmp.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 26 <= info.st_size <= MAX_BMP_BYTES:
                raise ValueError("invalid BMP file")
            with bmp.open("rb") as handle:
                if handle.read(2) != b"BM":
                    raise ValueError("invalid BMP signature")
            if data_enabled:
                result_path = work / RESULT_DATA
                info = result_path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAX_RESULT_DATA_BYTES:
                    raise ValueError("invalid IAE result data file")
                with result_path.open("rb") as handle:
                    content = handle.read(info.st_size + 1)
                if len(content) != info.st_size:
                    raise ValueError("IAE result data size changed")
                data = parse_sdk_result(
                    json.loads(content), filename=snapshot["filename"], records=snapshot["software_metadata"]["records"],
                    method=resolution["effective_parameters"]["analysis_method"]["value"],
                ).model_dump(mode="json")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise NativeExecutionError("invalid_vendor_result") from exc
    except NativeExecutionError as exc:
        code = exc.code
    except OSError:
        code = "vendor_process_failed"
    return {
        "schema_version": "ndt-native-execution-v1",
        "outcome": "succeeded" if code is None else "cancelled" if code == "cancelled" else "needs_attention" if code == "stop_unconfirmed" else "failed",
        "error_code": code,
        "vendor_result": None,
        "record_results": [],
        "vendor_json": None,
        "exit_code": exit_code,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        **defaults,
        **({"image_bmp": RESULT_BMP} if code is None else {}),
        **({"iae_result": data} if data is not None and code is None else {}),
    }
