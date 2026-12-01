"""Bounded adapter for the version-pinned Windows and Linux vendor demos.

This is a version-pinned console protocol, not a general command runner. Its
output is vendor JSON for review, never an engineering acceptance decision.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import os
import platform
import shutil
import signal
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

RECIPE_ID = "telegraphpole.analyze-original"
RECIPE_VERSION = "1.1.0"
WINDOWS_ADAPTER_VERSION = "telegraphpole-windows-demo-v1"
LINUX_ADAPTER_VERSION = "telegraphpole-linux-demo-v3"
WINDOWS_BINARY_HASHES = {
    "demo.exe": "0a5b11cdf6fe72d6e94e05d4a79fe855cf6d6cd9ffff95f72254322d2607160e",
    "TelegraphPole.dll": "ecf49af7736fc253d028d7f3e2d063d1e6ddae3aadd48ebf1a4f15ec44ba78aa",
}
LINUX_BINARY_HASHES = {
    "demo": "379992998ae52459e3f8d5d5f07f7204ceae50f7cf6aea5b595bad568a610d20",
    "libTelegraphPole.so": "7922dd938ddebe623d1a84770a10a59b7f92937732fa68ce04455198f73713ee",
}
# Backward-compatible exports used by old execution records and tests.
ADAPTER_VERSION = WINDOWS_ADAPTER_VERSION
BINARY_HASHES = WINDOWS_BINARY_HASHES
# Populate only after trusted signing and a real SetPoleInfo acceptance run.
# The unsigned local build was blocked by Windows Smart App Control (4551).
PARAMETER_RUNNER_SHA256: str | None = None
POLE_PARAMETERS = ("pole_mode", "design_length", "exposed_length", "mark_height")
RESULT_WARNINGS = ["厂商原始输出，指标单位和数值准确性尚待复核；不构成工程合格判定。", "保留原文件参数与已有特征点，未验证无标记数据的自动识别能力。"]
MAX_OUTPUT = 262144
TIMEOUT_SECONDS = 30


def native_project_method_conflict(recipe_id: str | None, registered_method: str | None) -> str | None:
    """Compare known recipes against explicit project methods, independent of the SDK family label."""
    if recipe_id == RECIPE_ID and registered_method == "low_strain":
        return "项目已登记为低应变法。电杆分析配方不适用于该方法，请为本项目选择适用的配方。"
    return None


class NativeExecutionError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def runtime_platform() -> str | None:
    if os.name == "nt":
        return "windows"
    if sys.platform.startswith("linux"):
        return "linux"
    return None


def runtime_binary_hashes(platform_name: str | None = None) -> dict[str, str]:
    selected = platform_name or runtime_platform()
    if selected == "windows":
        return dict(WINDOWS_BINARY_HASHES)
    if selected == "linux":
        return dict(LINUX_BINARY_HASHES)
    return {}


def runtime_adapter_version(platform_name: str | None = None) -> str:
    return LINUX_ADAPTER_VERSION if (platform_name or runtime_platform()) == "linux" else WINDOWS_ADAPTER_VERSION


def runtime_root() -> Path:
    # SDK installations belong to the checkout; user data only holds job copies.
    source_root = Path(__file__).resolve().parents[3]
    root = Path(os.getenv("NDT_SOFTWARE_RUNTIME_ROOT") or source_root / "instrument-sdks").expanduser()
    if not root.is_absolute():
        root = source_root / root
    return root


def runtime_directory(platform_name: str | None = None) -> Path:
    return runtime_root() / "telegraphpole" / (platform_name or runtime_platform() or "unsupported")


def digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def runtime_status() -> dict:
    reasons = []
    selected = runtime_platform()
    root = runtime_directory(selected)
    binary_hashes = runtime_binary_hashes(selected)
    if selected is None:
        reasons.append("当前执行器仅支持 Windows 或 Linux。")
    if selected == "linux" and platform.machine().lower() not in {"x86_64", "amd64"}:
        reasons.append("当前 Linux SDK 仅支持 x86_64 架构。")
    try:
        if root.is_symlink() or root.is_junction():
            raise OSError("redirected runtime")
        for name, expected in binary_hashes.items():
            path = root / name
            if not path.is_file() or path.is_symlink() or path.stat().st_size > 4 * 1024 * 1024 or digest(path) != expected:
                reasons.append(f"{name} 缺失或与已验证版本不一致。")
        if selected == "linux" and (root / "demo").is_file() and not os.access(root / "demo", os.X_OK):
            reasons.append("Linux demo 没有执行权限。")
        license_path = root / "TelegraphPole.lic"
        if not license_path.is_file() or license_path.is_symlink() or not 0 < license_path.stat().st_size <= 65536:
            reasons.append("尚未配置厂商机器授权文件。")
    except OSError:
        reasons.append("软件安装文件暂不可读取。")
    return {"state": "blocked" if reasons else "ready", "can_execute": not reasons, "blockers": reasons, "warnings": RESULT_WARNINGS, "adapter_version": runtime_adapter_version(selected), "parameter_blockers": parameter_runtime_blockers()}


def parameter_runtime_blockers() -> list[str]:
    if runtime_platform() == "linux":
        return ["Linux 修改参数调用尚未完成厂商接口验收。可先按原文件参数分析。"]
    if PARAMETER_RUNNER_SHA256 is None:
        return ["修改参数的执行程序尚待 Windows 可信签名与实际调用验证。可先按原文件参数分析。"]
    path = runtime_directory() / "ndt-telegraphpole.exe"
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 4 * 1024 * 1024 and digest(path) == PARAMETER_RUNNER_SHA256:
            return []
    except OSError:
        pass
    return ["参数执行程序缺失或与已验证版本不一致。"]


def pole_arguments(values: dict) -> list[str]:
    if not values:
        return []
    if set(values) != set(POLE_PARAMETERS):
        raise ValueError("修改参数时须完整提供杆长模式、设计杆长、外露杆长和标记高度。")
    mode = values["pole_mode"]["value"]
    if mode not in ("0", "1") or values["pole_mode"]["unit"] != "选项":
        raise ValueError("请选择杆长已知或未知。")
    numbers = [values[name]["value"] for name in POLE_PARAMETERS[1:]]
    if any(type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1000000 for value in numbers):
        raise ValueError("长度参数须为 0–1000000 的有限数值。")
    if any(values[name]["unit"] != "原文件长度单位" for name in POLE_PARAMETERS[1:]):
        raise ValueError("长度参数须使用原文件长度单位。")
    design, exposed, mark = numbers
    if exposed <= 0 or (mode == "0" and (design <= 0 or exposed > design)):
        raise ValueError("外露杆长须大于 0；杆长已知时，设计杆长不得小于外露杆长。")
    return [mode, *(str(value) for value in (design, exposed, mark))]


def parse_vendor_output(output: bytes, expected: dict) -> tuple[dict, str, list[dict]]:
    try:
        text = output.decode("utf-8")
    except UnicodeDecodeError:
        text = output.decode("gb18030", errors="strict")
    if "未授权" in text:
        raise NativeExecutionError("license_invalid")
    marker = "----- Process completed -----"
    if text.count(marker) != 1 or text.count("File opened successfully.") != 1:
        raise NativeExecutionError("vendor_open_failed")
    payload = text.split(marker, 1)[1].lstrip()

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        result, end = json.JSONDecoder(object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite"))).raw_decode(payload)
        if not isinstance(result, dict) or result.get("schemaVersion") != "0.3":
            raise ValueError("unknown schema")
        dimensions = {"roundCount": "records", "channelCount": "channels", "scanPoints": "points_per_record"}
        for key, source in dimensions.items():
            if type(result.get(key)) is not int or result[key] != expected[source]:
                raise ValueError("dimensions changed")
        for key in ("Fcu", "fB", "fL", "finclination"):
            if type(result.get(key)) not in (float, int) or not math.isfinite(result[key]):
                raise ValueError("missing numeric field")
        results = result.pop("Results", None)
        defects = result.pop("sDetectDefects", None)
        # The updated Linux SDK adds two bounded, known nested fields. Keep the
        # aggregate channel scalar-only and publish per-record values separately.
        if len(result) > 64 or any(
            not isinstance(value, (str, int, float)) or isinstance(value, bool) or (isinstance(value, (int, float)) and not math.isfinite(value)) or (isinstance(value, str) and len(value) > 2000) for value in result.values()
        ):
            raise ValueError("invalid result shape")
        record_results = []
        if results is not None:
            measurement_fields = ("fBottom", "fH", "fTeB", "fTeT", "fTs", "fV")
            fields = {*measurement_fields, "bAbnormality", "index"}
            if not isinstance(results, list) or not 0 < len(results) <= 800:
                raise ValueError("invalid record results")
            indexes = []
            for item in results:
                if not isinstance(item, dict) or set(item) != fields or type(item["index"]) is not int or not 1 <= item["index"] <= 800 or type(item["bAbnormality"]) is not bool:
                    raise ValueError("invalid record result")
                if any(type(item[key]) not in (int, float) or not math.isfinite(item[key]) for key in measurement_fields):
                    raise ValueError("invalid record measurement")
                indexes.append(item["index"])
                record_results.append(
                    {
                        "record_index": item["index"] - 1,
                        "measurements": {key: item[key] for key in measurement_fields} | {"bAbnormality": str(item["bAbnormality"]).lower()},
                    }
                )
            if indexes != list(range(1, len(results) + 1)):
                raise ValueError("invalid record indexes")
        if defects is not None:
            if (
                not isinstance(defects, dict)
                or set(defects) != {"defects", "solvems"}
                or defects["defects"] != []
                or type(defects["solvems"]) not in (int, float)
                or not math.isfinite(defects["solvems"])
            ):
                raise ValueError("invalid defect result")
        if "{" in payload[end:] or "未授权" in payload[end:]:
            raise ValueError("ambiguous output")
    except (ValueError, KeyError, OverflowError, RecursionError) as exc:
        raise NativeExecutionError("invalid_vendor_result") from exc
    return result, payload[:end], record_results


class WindowsJob:
    """Kill-on-close also covers abrupt Gateway exit and native child processes."""

    def __init__(self):
        class Limits(ctypes.Structure):
            _fields_ = [
                ("process_time", ctypes.c_int64),
                ("job_time", ctypes.c_int64),
                ("flags", wintypes.DWORD),
                ("min_working", ctypes.c_size_t),
                ("max_working", ctypes.c_size_t),
                ("active_limit", wintypes.DWORD),
                ("affinity", ctypes.c_size_t),
                ("priority", wintypes.DWORD),
                ("scheduling", wintypes.DWORD),
            ]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Limits), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.kernel.CreateJobObjectW.restype = wintypes.HANDLE
        for name, args in {
            "SetInformationJobObject": [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD],
            "AssignProcessToJobObject": [wintypes.HANDLE, wintypes.HANDLE],
            "TerminateJobObject": [wintypes.HANDLE, wintypes.UINT],
            "QueryInformationJobObject": [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p],
            "CloseHandle": [wintypes.HANDLE],
        }.items():
            getattr(self.kernel, name).argtypes = args
            getattr(self.kernel, name).restype = wintypes.BOOL
        self.handle = self.kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise NativeExecutionError("process_control_unavailable")
        limits = Extended()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.kernel.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise NativeExecutionError("process_control_unavailable")

    def attach(self, process):
        if not self.kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            process.kill()
            process.wait(timeout=5)
            raise NativeExecutionError("process_control_unavailable")

    def stop(self, process):
        if not self.kernel.TerminateJobObject(self.handle, 1):
            raise NativeExecutionError("stop_unconfirmed")
        process.wait(timeout=5)

        class Accounting(ctypes.Structure):
            _fields_ = [("times", ctypes.c_int64 * 4), ("faults", wintypes.DWORD), ("total", wintypes.DWORD), ("active", wintypes.DWORD), ("terminated", wintypes.DWORD)]

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            info = Accounting()
            if not self.kernel.QueryInformationJobObject(self.handle, 1, ctypes.byref(info), ctypes.sizeof(info), None):
                raise NativeExecutionError("stop_unconfirmed")
            if info.active == 0:
                return
            time.sleep(0.02)
        raise NativeExecutionError("stop_unconfirmed")

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None


class PosixProcessGroup:
    """Start-new-session process control used by the Linux adapter."""

    @staticmethod
    def attach(process):
        if not isinstance(process.pid, int) or process.pid <= 0:
            raise NativeExecutionError("process_control_unavailable")

    @staticmethod
    def stop(process):
        if process.poll() is not None:
            return
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            process.wait(timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            raise NativeExecutionError("stop_unconfirmed") from exc

    @staticmethod
    def close():
        return None


def execute_vendor(work: Path, raw: Path, metadata: Path, snapshot: dict, stop: threading.Event, parameters: dict | None = None, *, parent_process_group: bool = False) -> dict:
    """Run one data version in a fresh directory; stop is polled during execution."""
    started = time.monotonic()
    code, result, vendor_json, record_results = None, None, None, []
    process, job = None, None
    exit_code = None
    selected = runtime_platform()
    binary_hashes = runtime_binary_hashes(selected)
    adapter_version = runtime_adapter_version(selected)
    try:
        try:
            arguments = pole_arguments(parameters or {})
        except (ValueError, KeyError, TypeError):
            raise NativeExecutionError("invalid_parameters") from None
        if arguments:
            if parameter_runtime_blockers():
                raise NativeExecutionError("parameter_runtime_unverified")
            binary_hashes = {"ndt-telegraphpole.exe": PARAMETER_RUNNER_SHA256, "TelegraphPole.dll": WINDOWS_BINARY_HASHES["TelegraphPole.dll"]}
            adapter_version = "telegraphpole-set-pole-info-v1"
        if not runtime_status()["can_execute"]:
            raise NativeExecutionError("runtime_unavailable")
        work.mkdir(parents=True, exist_ok=False)
        for name in (*binary_hashes, "TelegraphPole.lic"):
            shutil.copyfile(runtime_directory() / name, work / name)
        if selected == "linux":
            (work / "demo").chmod(0o500)
            (work / "libTelegraphPole.so").chmod(0o400)
            (work / "TelegraphPole.lic").chmod(0o400)
        for name, expected in binary_hashes.items():
            if digest(work / name) != expected:
                raise NativeExecutionError("runtime_changed")
        shutil.copyfile(raw, work / "1.bin")
        shutil.copyfile(metadata, work / "1.oac3")
        hashes = {"1.bin": snapshot["raw_sha256"], "1.oac3": snapshot["companion"]["sha256"]}
        if any(digest(work / name) != expected for name, expected in hashes.items()):
            raise NativeExecutionError("input_changed")
        if stop.is_set():
            raise NativeExecutionError("cancelled")
        job = WindowsJob() if selected == "windows" else None if parent_process_group else PosixProcessGroup()
        with (work / "stdout.bin").open("wb") as output, (work / "stderr.bin").open("wb") as error:
            executable = "ndt-telegraphpole.exe" if arguments else "demo.exe" if selected == "windows" else "demo"
            command = [str(work / executable), *arguments]
            process_options = {"cwd": work, "stdin": subprocess.PIPE, "stdout": output, "stderr": error}
            if selected == "windows":
                process_options["creationflags"] = subprocess.CREATE_NO_WINDOW
            else:
                process_options.update(
                    start_new_session=not parent_process_group,
                    env={"HOME": str(work), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "LD_LIBRARY_PATH": str(work), "PATH": "/usr/bin:/bin", "TMPDIR": str(work)},
                )
            process = subprocess.Popen(command, **process_options)
            if job:
                job.attach(process)
            process.stdin.write(b"1\nexit\n")
            process.stdin.close()
            while process.poll() is None:
                if stop.is_set():
                    raise NativeExecutionError("cancelled")
                if time.monotonic() - started > TIMEOUT_SECONDS:
                    raise NativeExecutionError("timeout")
                if (work / "stdout.bin").stat().st_size + (work / "stderr.bin").stat().st_size > MAX_OUTPUT:
                    raise NativeExecutionError("output_limit")
                time.sleep(0.05)
            exit_code = process.returncode
        if exit_code != 0:
            raise NativeExecutionError("vendor_process_failed")
        if (work / "stdout.bin").stat().st_size + (work / "stderr.bin").stat().st_size > MAX_OUTPUT:
            raise NativeExecutionError("output_limit")
        if any(digest(work / name) != expected for name, expected in hashes.items()):
            raise NativeExecutionError("input_modified_by_vendor")
        result, vendor_json, record_results = parse_vendor_output((work / "stdout.bin").read_bytes(), snapshot["software_metadata"])
    except NativeExecutionError as exc:
        code = exc.code
    except OSError as exc:
        code = "application_control_blocked" if getattr(exc, "winerror", None) == 4551 else "vendor_process_failed"
    except (UnicodeError, subprocess.SubprocessError):
        code = "vendor_process_failed"
    finally:
        if job and process:
            try:
                job.stop(process)
            except (NativeExecutionError, subprocess.SubprocessError):
                code = "stop_unconfirmed"
        if job:
            job.close()
        # Per-attempt license copies are temporary; never expose them as artifacts.
        license_copy = work / "TelegraphPole.lic"
        if license_copy.exists():
            # A mocked Linux run may execute on Windows, where a read-only file
            # cannot be removed until its write bit is restored.
            license_copy.chmod(0o600)
            license_copy.unlink()
    return {
        "schema_version": "ndt-native-execution-v1",
        "outcome": "succeeded" if code is None else "cancelled" if code == "cancelled" else "needs_attention" if code == "stop_unconfirmed" else "failed",
        "error_code": code,
        "vendor_result": result if code is None else None,
        "record_results": record_results if code is None else [],
        "vendor_json": vendor_json if code is None else None,
        "exit_code": exit_code,
        "elapsed_seconds": round(time.monotonic() - started, 3),
        "adapter_version": adapter_version,
        "platform": selected,
        "binary_sha256": binary_hashes,
        "warnings": RESULT_WARNINGS if not parameters else [RESULT_WARNINGS[0], "按本次统一参数调用 SetPoleInfo；原始文件与已有特征点保留。"],
    }
