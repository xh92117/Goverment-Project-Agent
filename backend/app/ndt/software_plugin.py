"""Deployment-side binding and process protocol for local SDK plugins."""

from __future__ import annotations

import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from threading import Event
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.ndt import software_runtime
from app.ndt.dataset_schemas import ParameterSource
from app.ndt.iae_results import IaeResult
from app.ndt.iae_runtime import DATA_OPERATION_VERSIONS

PROTOCOL = "ndt-sdk-cli-v1"
MAX_REPLY = 512 * 1024
UNAVAILABLE = "插件执行器缺失、停用或与部署登记的摘要不一致。"


class Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    program: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    enabled: bool = True


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    protocol: Literal["ndt-sdk-cli-v1"]
    binary_sha256: dict[str, str] = Field(default_factory=dict, max_length=24)

    @model_validator(mode="after")
    def validate_digests(self):
        if any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in self.binary_sha256.values()):
            raise ValueError("Invalid SDK digest")
        return self


class PreflightReply(Reply):
    input_format: str | None = None
    input_errors: list[str] = Field(default_factory=list, max_length=24)
    blockers: list[str] = Field(default_factory=list, max_length=24)
    missing: list[str] = Field(default_factory=list, max_length=24)
    parameter_resolution: dict[str, JsonValue] | None = None


class RunReply(Reply):
    outcome: Literal["succeeded", "failed", "cancelled", "needs_attention"]
    error_code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,79}$")
    vendor_result: dict[str, JsonValue] | None = None
    record_results: list[dict[str, JsonValue]] = Field(default_factory=list)
    vendor_json: str | None = None
    image_bmp: Literal["result.bmp"] | None = None
    iae_result: IaeResult | None = None
    warnings: list[str] = Field(default_factory=list, max_length=24)
    exit_code: int | None = None

    @model_validator(mode="after")
    def validate_outcome(self):
        if (self.outcome == "succeeded") != (self.error_code is None):
            raise ValueError("Invalid plugin outcome")
        return self


def binding_path(software_id: str, package_digest: str) -> Path:
    root = Path(os.environ.get("NDT_SOFTWARE_PLUGIN_DEPLOYMENTS_DIR") or software_runtime.runtime_root() / "plugins")
    return root.absolute() / software_id / f"{package_digest}.json"


def read_binding(path: Path) -> Binding:
    if any(item.is_symlink() or item.is_junction() for item in (path, *path.parents)):
        raise ValueError("Redirected deployment")
    if not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > 4096:
        raise ValueError("Invalid deployment")
    return Binding.model_validate_json(path.read_bytes())


class CliAdapter:
    adapter_id = PROTOCOL

    def __init__(self, package, operation, package_digest: str):
        self.package = package
        self.operation = operation
        self.package_digest = package_digest
        self.recipe_id = f"{package.software_id}.{operation.id}"
        self.recipe_version = operation.recipe_version
        self.result_kind = operation.result_kind
        self.binding_path = binding_path(package.software_id, package_digest)

    def _program(self, *, require_enabled: bool) -> tuple[Path, str]:
        registration = self.binding_path
        try:
            binding = read_binding(registration)
            program = registration.parent / binding.program
            if require_enabled and not binding.enabled:
                raise ValueError("Disabled deployment")
            if not stat.S_ISREG(program.lstat().st_mode) or program.is_junction() or not 0 < program.stat().st_size <= 64 * 1024 * 1024:
                raise ValueError("Invalid deployment program")
            if (os.name == "nt" and program.suffix.lower() not in {".exe", ".py"}
                or os.name != "nt" and program.suffix.lower() != ".py" and not os.access(program, os.X_OK)):
                raise ValueError("Unsupported deployment program")
        except (OSError, ValueError) as exc:
            raise software_runtime.NativeExecutionError("plugin_unavailable") from exc
        return program, binding.sha256

    def runtime(self, _package, *, for_worker: bool = False) -> dict:
        blockers = []
        if software_runtime.runtime_platform() not in self.package.platforms:
            blockers.append("当前平台不在插件支持范围内。")
        try:
            self._program(require_enabled=not for_worker)
        except software_runtime.NativeExecutionError:
            blockers.append(UNAVAILABLE)
        return {"state": "blocked" if blockers else "ready", "can_execute": not blockers, "blockers": blockers, "warnings": []}

    def project_method_conflict(self, method: str | None) -> str | None:
        return self.operation.method_conflicts.get(method)

    async def input_paths(self, datasets, snapshot):
        raw = await datasets.raw_path(snapshot)
        companion = await datasets.companion_path(snapshot) if self.operation.requires_companion else None
        return raw, companion

    def _call(self, verb: str, work: Path, request: dict, stop: Event, digest: str, program: Path):
        # Calling the interpreter explicitly also supports Windows services without file associations.
        python = program.suffix.lower() == ".py"
        command = [sys.executable, "-I", str(program), verb] if python else [str(program), verb]
        environment = {key: os.environ[key] for key in (
            "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR",
            "NDT_SOFTWARE_RUNTIME_ROOT", "NDT_IAE_RUNNER_SHA256", "NDT_IAE_DATA_RUNNER_SHA256",
        ) if key in os.environ}
        environment["NDT_SDK_BACKEND_ROOT"] = str(Path(__file__).resolve().parents[2])
        options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        job = software_runtime.WindowsJob() if os.name == "nt" else None
        process = None
        attached = False
        started = time.monotonic()
        try:
            with tempfile.TemporaryFile() as input_file, tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
                input_file.write(json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8"))
                input_file.seek(0)
                if stop.is_set():
                    raise software_runtime.NativeExecutionError("cancelled")
                if software_runtime.digest(program) != digest:
                    raise software_runtime.NativeExecutionError("plugin_unavailable")
                process = subprocess.Popen(command, cwd=work, env=environment, stdin=input_file, stdout=output, stderr=error, **options)
                if job:
                    job.attach(process)
                    attached = True
                while process.poll() is None:
                    if stop.wait(0.05):
                        raise software_runtime.NativeExecutionError("cancelled")
                    if time.monotonic() - started > (12 if verb == "preflight" else 60):
                        raise software_runtime.NativeExecutionError("timeout")
                    if os.fstat(output.fileno()).st_size + os.fstat(error.fileno()).st_size > MAX_REPLY:
                        raise software_runtime.NativeExecutionError("output_limit")
                if process.returncode:
                    raise software_runtime.NativeExecutionError("plugin_process_failed")
                if os.fstat(output.fileno()).st_size + os.fstat(error.fileno()).st_size > MAX_REPLY:
                    raise software_runtime.NativeExecutionError("output_limit")
                output.seek(0)
                return (PreflightReply if verb == "preflight" else RunReply).model_validate_json(output.read(MAX_REPLY + 1))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise software_runtime.NativeExecutionError("invalid_plugin_reply") from exc
        finally:
            try:
                if job and attached:
                    job.stop(process)
                elif process and os.name != "nt":
                    # The process group can outlive the child that returned the receipt.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=5)
            except (OSError, subprocess.SubprocessError) as exc:
                raise software_runtime.NativeExecutionError("stop_unconfirmed") from exc
            finally:
                if job:
                    job.close()

    def _request(self, raw: Path, companion: Path | None, snapshot: dict, parameters: dict) -> dict:
        return {
            "protocol": PROTOCOL, "software_id": self.package.software_id, "software_version": self.package.version,
            "package_sha256": self.package_digest, "operation_id": self.operation.id,
            "operation_version": self.operation.version, "dataset": snapshot,
            "raw": str(raw.resolve(strict=True)), "companion": str(companion.resolve(strict=True)) if companion else None,
            "parameters": parameters,
        }

    def preflight(self, raw, companion, snapshot, parameters):
        try:
            program, digest = self._program(require_enabled=True)
            request = self._request(raw, companion, snapshot, parameters)
            with tempfile.TemporaryDirectory(prefix="ndt-sdk-preflight-") as work:
                reply = self._call("preflight", Path(work), request, Event(), digest, program)
            issues = [*reply.input_errors, *(f"缺少 {item}" for item in reply.missing)]
            if reply.input_format != snapshot["source_format"] and not (reply.blockers or issues):
                issues.append("插件预检返回了不匹配的数据格式。")
            resolution = reply.parameter_resolution
            if resolution is not None:
                effective = resolution.get("effective_parameters")
                if not isinstance(effective, dict) or set(effective) - {parameter.name for parameter in self.operation.parameters}:
                    raise ValueError("Invalid effective parameters")
                for value in effective.values():
                    ParameterSource.model_validate(value)
            elif not (reply.blockers or issues):
                raise ValueError("Missing effective parameters")
            return issues, reply.blockers, resolution, digest, reply.binary_sha256
        except (OSError, ValueError, software_runtime.NativeExecutionError) as exc:
            message = UNAVAILABLE if getattr(exc, "code", None) == "plugin_unavailable" else "插件预检失败，请核对执行器、授权及回执。"
            return [], [message], None, None, {}

    def execution_defaults(self):
        return {"adapter_version": PROTOCOL, "platform": software_runtime.runtime_platform(), "binary_sha256": {}, "warnings": []}

    def _matches_vendor_json(self, vendor_json: str, reply: RunReply, snapshot: dict) -> bool:
        if json.loads(vendor_json) == reply.vendor_result:
            return True
        metadata = snapshot.get("software_metadata")
        if self.recipe_id != software_runtime.RECIPE_ID or not isinstance(metadata, dict):
            return False
        # The pole parser requires the console markers, while the CLI carries
        # only the JSON portion. Reuse it without changing the pinned SDK source.
        console_output = ("File opened successfully.\n----- Process completed -----\n" + vendor_json).encode("utf-8")
        try:
            aggregate, _, records = software_runtime.parse_vendor_output(console_output, metadata)
        except software_runtime.NativeExecutionError:
            return False
        return aggregate == reply.vendor_result and records == reply.record_results

    def execute(self, work, raw, companion, snapshot, stop, parameters, *, frozen):
        from app.ndt.analysis.artifacts import MAX_IMAGE_BYTES, _read_bounded
        from app.ndt.datasets import DatasetIntegrityError

        started = time.monotonic()
        try:
            program, digest = self._program(require_enabled=False)
            if digest != frozen.get("executor_sha256"):
                raise software_runtime.NativeExecutionError("plugin_version_changed")
            request = self._request(raw, companion, snapshot, parameters)
            request["parameter_resolution"] = frozen.get("parameter_resolution")
            expected_binaries = frozen.get("sdk_binary_sha256") or {}
            request["binary_sha256"] = expected_binaries
            # Some vendor Windows programs cannot run inside long per-user queue paths.
            with tempfile.TemporaryDirectory(prefix="ndt-sdk-") as scratch:
                reply = self._call("run", Path(scratch), request, stop, digest, program)
                if reply.outcome == "succeeded":
                    if expected_binaries and reply.binary_sha256 != expected_binaries:
                        raise software_runtime.NativeExecutionError("sdk_version_changed")
                    expects_iae_data = self.recipe_id == "iae.impact-echo-contour" and self.operation.version in DATA_OPERATION_VERSIONS
                    if (reply.iae_result is not None) != expects_iae_data:
                        raise ValueError("Unexpected IAE result data")
                    if self.result_kind == "vendor_image_unreviewed":
                        if not reply.image_bmp or reply.vendor_json is not None or reply.record_results:
                            raise ValueError("Unexpected image result")
                        try:
                            image = _read_bounded(Path(scratch) / reply.image_bmp, MAX_IMAGE_BYTES)
                        except (OSError, DatasetIntegrityError) as exc:
                            raise software_runtime.NativeExecutionError("result_image_invalid") from exc
                        work.mkdir(parents=True, exist_ok=False)
                        with (work / reply.image_bmp).open("xb") as output:
                            output.write(image)
                    elif reply.image_bmp or not isinstance(reply.vendor_result, dict) or not reply.vendor_json:
                        raise ValueError("Missing vendor JSON result")
                    elif not self._matches_vendor_json(reply.vendor_json, reply, snapshot):
                        raise ValueError("Vendor JSON does not match structured result")
            result = reply.model_dump(mode="json", exclude={"protocol"})
            json.dumps(result, allow_nan=False)
            if reply.outcome != "succeeded":
                result.update(vendor_result=None, vendor_json=None, image_bmp=None, record_results=[], iae_result=None)
        except (OSError, ValueError, software_runtime.NativeExecutionError) as exc:
            code = getattr(exc, "code", "invalid_plugin_reply")
            result = {"outcome": "needs_attention" if code == "stop_unconfirmed" else "cancelled" if code == "cancelled" else "failed", "error_code": code}
        return {**self.execution_defaults(), **result, "elapsed_seconds": round(time.monotonic() - started, 3)}
