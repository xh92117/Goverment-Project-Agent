"""CLI entrypoint deployed independently with each built-in SDK package."""

import json
import os
import sys
from pathlib import Path
from threading import Event

# This path is injected by the worker, which starts Python in isolated mode.
sys.path.insert(0, os.environ["NDT_SDK_BACKEND_ROOT"])

from app.ndt import iae_results, iae_runtime, iae_settings, software_inputs, software_runtime
from app.ndt.software_inputs import pair_metadata

PROTOCOL = "ndt-sdk-cli-v1"
OPERATIONS = {"iae": "impact-echo-contour", "telegraphpole": "analyze-original"}


def resolve_parameters(software_id, parameters, metadata, operation_version):
    if software_id == "iae":
        spectrum = metadata["spectrum_values"] if operation_version in (
            iae_runtime.SPECTRUM_OPERATION_VERSION, *iae_runtime.DATA_OPERATION_VERSIONS,
        ) else None
        resolved = iae_runtime.resolve_parameters(
            parameters, spectrum=spectrum, full_settings=operation_version == iae_settings.FULL_SETTINGS_VERSION,
        )
        effective = resolved["effective_parameters"]
        return {**resolved, "image_size": {"width": effective["image_width"]["value"], "height": effective["image_height"]["value"]}}
    software_runtime.pole_arguments(parameters)
    values = metadata["pole_values"]
    effective = parameters or {
        name: {"value": values[field], "unit": "原文件长度单位", "source": "source_oac3"}
        for name, field in (("design_length", "fHDesign"), ("exposed_length", "fHOutLen"), ("mark_height", "fHMark3"))
        if field in values
    }
    return {"effective_parameters": effective, "source": "supplied" if parameters else "source_oac3"}


def sdk_digests(software_id, parameters, *, data_enabled=False):
    support = {Path(module.__file__).name: software_runtime.digest(Path(module.__file__))
               for module in (software_inputs, software_runtime)}
    if software_id == "iae":
        modules = (iae_runtime, iae_settings, iae_results) if data_enabled else (iae_runtime, iae_settings)
        support.update({Path(module.__file__).name: software_runtime.digest(Path(module.__file__)) for module in modules})
        return {**support, **iae_runtime.runtime_binary_hashes(data_enabled=data_enabled)}
    if parameters and software_runtime.PARAMETER_RUNNER_SHA256:
        return {**support, "ndt-telegraphpole.exe": software_runtime.PARAMETER_RUNNER_SHA256,
                "TelegraphPole.dll": software_runtime.WINDOWS_BINARY_HASHES["TelegraphPole.dll"]}
    return {**support, **software_runtime.runtime_binary_hashes()}


def input_pair(request):
    raw, companion = Path(request["raw"]), Path(request["companion"])
    snapshot = request["dataset"]
    if raw.stat().st_size != snapshot["size_bytes"] or companion.stat().st_size != snapshot["companion"]["size_bytes"]:
        raise ValueError("检测原件的大小已改变。")
    source_format, _, metadata = pair_metadata(companion.read_bytes(), raw.stat().st_size, software_id=request["software_id"])
    if source_format != snapshot["source_format"] or metadata != snapshot["software_metadata"]:
        raise ValueError("检测原件的格式或元数据与已固定版本不一致。")
    return raw, companion, metadata


def preflight(request):
    if not request.get("companion"):
        return {"missing": ["同名 OAC3 文件"]}
    software_id = request["software_id"]
    data_enabled = software_id == "iae" and request["operation_version"] in iae_runtime.DATA_OPERATION_VERSIONS
    try:
        _, companion, metadata = input_pair(request)
        resolution = resolve_parameters(software_id, request["parameters"], metadata, request["operation_version"])
        if software_id == "iae" and (overrides := resolution["sdk_settings"].get("evaluation_oac3_overrides")):
            iae_settings.evaluation_oac3(companion.read_bytes(), overrides)
    except OSError:
        return {"input_errors": ["无法读取固定版本的检测原件。"]}
    except ValueError as exc:
        return {"input_errors": [str(exc)]}
    runtime = iae_runtime.runtime_status(data_enabled=data_enabled, parent_process_group=True) if software_id == "iae" else software_runtime.runtime_status()
    blockers = runtime["blockers"]
    if request["parameters"]:
        blockers = [*blockers, *runtime.get("parameter_blockers", [])]
    return {"input_format": request["dataset"]["source_format"], "blockers": blockers, "parameter_resolution": resolution,
            "binary_sha256": sdk_digests(software_id, request["parameters"], data_enabled=data_enabled)}


def run(request):
    software_id = request["software_id"]
    data_enabled = software_id == "iae" and request["operation_version"] in iae_runtime.DATA_OPERATION_VERSIONS
    raw, companion, metadata = input_pair(request)
    snapshot, parameters = request["dataset"], request["parameters"]
    if resolve_parameters(software_id, parameters, metadata, request["operation_version"]) != request.get("parameter_resolution"):
        return {"outcome": "failed", "error_code": "parameter_resolution_changed"}
    expected_digests = sdk_digests(software_id, parameters, data_enabled=data_enabled)
    if request.get("binary_sha256") != expected_digests:
        return {"outcome": "failed", "error_code": "sdk_version_changed"}
    work = Path.cwd() / "vendor"
    if software_id == "iae":
        result = iae_runtime.execute(
            work, raw, companion, snapshot, Event(), parameters,
            spectrum_enabled=data_enabled or request["operation_version"] == iae_runtime.SPECTRUM_OPERATION_VERSION,
            data_enabled=data_enabled,
            full_settings=request["operation_version"] == iae_settings.FULL_SETTINGS_VERSION,
            parent_process_group=True,
        )
        if image := result.get("image_bmp"):
            (work / image).rename(Path.cwd() / image)
    else:
        result = software_runtime.execute_vendor(work, raw, companion, snapshot, Event(), parameters, parent_process_group=True)
    result["binary_sha256"] = {**{name: digest for name, digest in expected_digests.items() if name.endswith(".py")}, **result["binary_sha256"]}
    for field in ("schema_version", "adapter_version", "platform", "elapsed_seconds"):
        result.pop(field, None)
    return result


def main():
    verb, = sys.argv[1:]
    request = json.loads(sys.stdin.buffer.read(512 * 1024 + 1))
    if request["protocol"] != PROTOCOL or OPERATIONS.get(request["software_id"]) != request["operation_id"]:
        raise ValueError("Unsupported plugin request")
    if verb == "preflight":
        reply = preflight(request)
    elif verb == "run":
        reply = run(request)
    else:
        raise ValueError("Unsupported command")
    sys.stdout.buffer.write(json.dumps({"protocol": PROTOCOL, **reply}, ensure_ascii=False, allow_nan=False).encode("utf-8"))


if __name__ == "__main__":
    main()
