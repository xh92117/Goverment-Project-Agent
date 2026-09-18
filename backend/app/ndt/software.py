"""Versioned software packages and shared HTTP/Agent admission checks.

Package discovery never loads native code. A package cannot enable execution by
declaring itself verified; that requires an implemented, validated adapter.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.ndt.dataset_schemas import ParameterSource
from app.ndt.datasets import DatasetIntegrityError, DatasetService
from app.ndt.services import NdtConflictError, NdtNotFoundError
from app.ndt.software_runtime import POLE_PARAMETERS, RECIPE_ID, RECIPE_VERSION, pole_arguments, runtime_platform, runtime_status
from deerflow.config.runtime_paths import project_root

Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,79}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class SoftwareParameter(StrictModel):
    name: Identifier
    label: str = Field(min_length=1, max_length=100)
    kind: Literal["number", "integer", "text", "choice"]
    unit: str = Field(min_length=1, max_length=80)
    required: bool = True
    minimum: float | None = None
    maximum: float | None = None
    choices: list[str] = Field(default_factory=list, max_length=32)
    choice_labels: dict[str, str] = Field(default_factory=dict, max_length=32)
    source_field: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def coherent(self):
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError("Invalid parameter bounds")
        if (self.kind == "choice") != bool(self.choices) or len(set(self.choices)) != len(self.choices):
            raise ValueError("Only choice parameters require unique choices")
        return self


class SopStep(StrictModel):
    id: Identifier
    title: str = Field(min_length=1, max_length=100)
    instruction: str = Field(min_length=1, max_length=1200)


class SoftwareOperation(StrictModel):
    id: Identifier
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=40)
    input_formats: list[str] = Field(min_length=1, max_length=16)
    parameters: list[SoftwareParameter] = Field(default_factory=list, max_length=32)
    sop_version: str = Field(min_length=1, max_length=40)
    sop: list[SopStep] = Field(min_length=1, max_length=12)
    verification_required: list[str] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_names(self):
        if len({p.name for p in self.parameters}) != len(self.parameters) or len({s.id for s in self.sop}) != len(self.sop):
            raise ValueError("Duplicate parameter or SOP step")
        return self


class SoftwarePackage(StrictModel):
    schema_version: Literal["ndt-software-package-v1"]
    software_id: Identifier
    method_family: Identifier = "unspecified"
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=40)
    adapter_id: Identifier
    platforms: list[Literal["windows", "linux"]] = Field(min_length=1, max_length=2)
    input_extensions: list[Annotated[str, Field(pattern=r"^\.[a-z0-9]{1,12}$")]] = Field(min_length=1, max_length=8)
    operations: list[SoftwareOperation] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_operations(self):
        if len({op.id for op in self.operations}) != len(self.operations):
            raise ValueError("Duplicate software operation")
        return self


class SoftwareCatalog:
    def __init__(self, root: Path | None = None):
        self.root = root or Path(os.getenv("NDT_SOFTWARE_PACKAGES_DIR", str(project_root() / "configs" / "ndt-software")))

    def packages(self) -> dict[str, tuple[SoftwarePackage, str]]:
        if not self.root.is_dir() or self.root.is_symlink() or self.root.is_junction():
            raise ValueError("软件接入目录不可用，请联系管理员。")
        files = sorted(self.root.glob("*/manifest.json"))
        if len(files) > 256:
            raise ValueError("软件接入包数量超过 256。")
        result = {}
        for path in files:
            if path.is_symlink() or path.parent.is_symlink() or path.parent.is_junction() or path.stat().st_size > 131072:
                raise ValueError("软件接入包路径或大小不正确。")
            content = path.read_bytes()
            try:
                package = SoftwarePackage.model_validate_json(content)
            except ValueError as exc:
                raise ValueError("软件接入包格式不正确，请联系管理员核对清单。") from exc
            if package.software_id in result:
                raise ValueError("软件目录存在重复的软件标识。")
            result[package.software_id] = package, hashlib.sha256(content).hexdigest()
        return result

    def get(self, software_id: str, version: str | None = None, digest: str | None = None):
        item = self.packages().get(software_id)
        if item is None:
            raise NdtNotFoundError("Software not found.")
        package, actual_digest = item
        if (version is not None and version != package.version) or (digest is not None and digest != actual_digest):
            raise NdtConflictError("软件或 SOP 已更新，请刷新后重新检查。")
        return item

    @staticmethod
    def operation(package: SoftwarePackage, operation_id: str) -> SoftwareOperation:
        for operation in package.operations:
            if operation.id == operation_id:
                return operation
        raise NdtNotFoundError("Software operation not found.")

    @staticmethod
    def runtime(package: SoftwarePackage) -> dict:
        if package.software_id == "telegraphpole" and package.adapter_id == "telegraphpole-cli-v1" and runtime_platform() in package.platforms:
            return runtime_status()
        return {"state": "blocked", "can_execute": False, "blockers": ["此软件的执行适配器尚未验证。"], "warnings": []}

    @staticmethod
    def supports_operation(package: SoftwarePackage, operation: SoftwareOperation) -> bool:
        return (
            package.software_id == "telegraphpole"
            and package.adapter_id == "telegraphpole-cli-v1"
            and operation.id == "analyze-original"
            and operation.version == RECIPE_VERSION
            and tuple(p.name for p in operation.parameters) == POLE_PARAMETERS
            and operation.input_formats == ["telegraphpole-oac3-bin-v1"]
        )

    def list(self) -> list[dict]:
        result = []
        for package, digest in self.packages().values():
            item = package.model_dump(mode="json", exclude={"operations": {"__all__": {"sop"}}})
            for operation, data in zip(package.operations, item["operations"], strict=True):
                data["recipe_id"] = RECIPE_ID if self.supports_operation(package, operation) else None
                data["recipe_version"] = RECIPE_VERSION if self.supports_operation(package, operation) else None
            result.append({**item, "package_sha256": digest, "runtime": self.runtime(package)})
        return result

    def sop(self, software_id: str, version: str, digest: str, operation_id: str) -> dict:
        package, digest = self.get(software_id, version, digest)
        operation = self.operation(package, operation_id)
        return {
            "software_id": software_id,
            "software_version": version,
            "package_sha256": digest,
            "operation_id": operation.id,
            "operation_version": operation.version,
            "sop_version": operation.sop_version,
            "steps": [step.model_dump() for step in operation.sop],
        }


class SoftwareInput(StrictModel):
    dataset_id: str = Field(min_length=1, max_length=64)
    dataset_version: int = Field(ge=1)
    raw_sha256: Digest
    input_manifest_sha256: Digest | None = None
    parameters: dict[Identifier, ParameterSource] = Field(default_factory=dict, max_length=32)


class SoftwarePreflightRequest(StrictModel):
    software_id: Identifier
    software_version: str = Field(min_length=1, max_length=40)
    package_sha256: Digest
    operation_id: Identifier
    inputs: list[SoftwareInput] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def distinct_inputs(self):
        if len({(i.dataset_id, i.dataset_version) for i in self.inputs}) != len(self.inputs):
            raise ValueError("批次不能重复选择同一个数据版本。")
        return self


def parameter_errors(operation: SoftwareOperation, values: dict[str, ParameterSource]) -> list[str]:
    expected = {p.name: p for p in operation.parameters}
    errors = ["包含此操作不支持的参数。"] if values.keys() - expected.keys() else []
    for name, spec in expected.items():
        value = values.get(name)
        if value is None:
            if spec.required:
                errors.append(f"请补充{spec.label}。")
            continue
        if value.unit != spec.unit:
            errors.append(f"{spec.label}的单位必须为 {spec.unit}。")
        if spec.kind in {"number", "integer"}:
            if not isinstance(value.value, float) or (spec.kind == "integer" and not value.value.is_integer()):
                errors.append(f"{spec.label}须为{'整数' if spec.kind == 'integer' else '数值'}。")
            elif (spec.minimum is not None and value.value < spec.minimum) or (spec.maximum is not None and value.value > spec.maximum):
                errors.append(f"{spec.label}超出允许范围。")
        elif not isinstance(value.value, str) or (spec.kind == "choice" and value.value not in spec.choices):
            errors.append(f"{spec.label}的取值不正确。")
    if not errors and tuple(p.name for p in operation.parameters) == POLE_PARAMETERS:
        try:
            pole_arguments({name: value.model_dump() for name, value in values.items()})
        except ValueError as exc:
            errors.append(str(exc))
    return errors


class SoftwareService:
    def __init__(self, datasets: DatasetService, catalog: SoftwareCatalog | None = None):
        self.datasets = datasets
        self.catalog = catalog or SoftwareCatalog()

    async def list(self, project_id: str):
        await self.datasets.projects.get_project(project_id)
        return await asyncio.to_thread(self.catalog.list)

    async def sop(self, project_id: str, software_id: str, version: str, digest: str, operation_id: str):
        await self.datasets.projects.get_project(project_id)
        return await asyncio.to_thread(self.catalog.sop, software_id, version, digest, operation_id)

    async def preflight(self, project_id: str, body: SoftwarePreflightRequest):
        await self.datasets.projects.get_project(project_id)
        package, digest = await asyncio.to_thread(self.catalog.get, body.software_id, body.software_version, body.package_sha256)
        operation = self.catalog.operation(package, body.operation_id)
        runtime = await asyncio.to_thread(self.catalog.runtime, package)
        supported = self.catalog.supports_operation(package, operation)
        # Authorize the complete batch before returning any item results.
        snapshots = [await self.datasets.get(project_id, item.dataset_id, version=item.dataset_version) for item in body.inputs]
        items = []
        for item, snapshot in zip(body.inputs, snapshots, strict=True):
            issues = parameter_errors(operation, item.parameters)
            runtime_blockers = runtime["blockers"] + (runtime.get("parameter_blockers", []) if item.parameters else [])
            executable = runtime["can_execute"] and supported and not runtime_blockers
            if snapshot.raw_sha256 != item.raw_sha256 or snapshot.input_manifest_sha256 != item.input_manifest_sha256:
                issues.append("数据摘要与指定版本不一致，请重新选择。")
            if snapshot.source_format not in operation.input_formats:
                issues.append("此数据格式不适用于所选软件操作。")
            if snapshot.validation_status != "valid":
                issues.append("数据尚未通过文件校验。")
            try:
                await self.datasets.raw_path(snapshot)
            except DatasetIntegrityError:
                issues.append("原件缺失或已改变，请核对数据完整性。")
            checks = [
                {"id": "input", "state": "blocked" if issues else "passed", "messages": issues},
                {"id": "runtime", "state": "passed" if executable else "blocked", "messages": runtime_blockers + ([] if supported else ["当前执行器不支持此操作。"])},
                {"id": "verification", "state": "warning", "messages": operation.verification_required},
            ]
            items.append(
                {
                    "dataset_id": snapshot.dataset_id,
                    "dataset_version": snapshot.version,
                    "input_manifest_sha256": snapshot.input_manifest_sha256,
                    "input_ready": not issues,
                    "can_submit": not issues and executable,
                    "checks": checks,
                }
            )
        return {
            "software_id": package.software_id,
            "software_version": package.version,
            "package_sha256": digest,
            "operation_id": operation.id,
            "operation_version": operation.version,
            "sop_version": operation.sop_version,
            "items": items,
            "summary": {"total": len(items), "input_ready": sum(item["input_ready"] for item in items), "executable": sum(item["can_submit"] for item in items)},
            "creates_tasks": False,
        }
