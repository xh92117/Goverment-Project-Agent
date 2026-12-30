"""Versioned software packages and shared HTTP/Agent admission checks.

Package discovery never loads native code. A package cannot enable execution by
declaring itself verified; that requires an implemented, validated adapter.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.ndt.dataset_schemas import ParameterSource
from app.ndt.datasets import DatasetIntegrityError, DatasetService
from app.ndt.schemas import NdtProjectRegistration
from app.ndt.services import NdtConflictError, NdtNotFoundError
from app.ndt.software_adapters import adapter_for_recipe, adapters_for
from app.ndt.software_plugin import PROTOCOL, CliAdapter, binding_path, read_binding
from deerflow.config.runtime_paths import project_root

Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,79}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
logger = logging.getLogger(__name__)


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
    group: str | None = Field(default=None, max_length=80)
    preset: int | float | str | None = None
    applies_when: dict[Identifier, list[str]] = Field(default_factory=dict, max_length=1)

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


class SoftwareDefaultProfile(StrictModel):
    version: Identifier
    parameters: dict[Identifier, int | float | str] = Field(min_length=1, max_length=32)


class SoftwareOperation(StrictModel):
    id: Identifier
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=40)
    input_formats: list[str] = Field(min_length=1, max_length=16)
    parameters: list[SoftwareParameter] = Field(default_factory=list, max_length=64)
    default_profile: SoftwareDefaultProfile | None = None
    sop_version: str = Field(min_length=1, max_length=40)
    sop: list[SopStep] = Field(min_length=1, max_length=12)
    verification_required: list[str] = Field(min_length=1, max_length=16)
    recipe_version: str | None = Field(default=None, min_length=1, max_length=40)
    result_kind: Literal["vendor_json_unreviewed", "vendor_image_unreviewed"] | None = None
    requires_companion: bool = True
    parameter_mode: Literal["saved", "task"] = "saved"
    method_conflicts: dict[str, str] = Field(default_factory=dict, max_length=20)
    aliases: list[str] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def unique_names(self):
        parameters = {parameter.name for parameter in self.parameters}
        if len(parameters) != len(self.parameters) or len({s.id for s in self.sop}) != len(self.sop):
            raise ValueError("Duplicate parameter or SOP step")
        if self.default_profile and self.default_profile.parameters.keys() - parameters:
            raise ValueError("Default profile refers to unknown parameters")
        choice_parameters = {field.name: set(field.choices) for field in self.parameters if field.kind == "choice"}
        for field in self.parameters:
            if any(not options or set(options) - choice_parameters.get(selector, set())
                   for selector, options in field.applies_when.items()):
                raise ValueError("Parameter visibility refers to an unknown choice")
        return self


class SoftwarePackage(StrictModel):
    schema_version: Literal["ndt-software-package-v1", "ndt-software-package-v2"]
    software_id: Identifier
    method_family: Identifier = "unspecified"
    name: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=40)
    adapter_id: Identifier
    skill_name: Identifier | None = None
    skill_sha256: Digest | None = None
    platforms: list[Literal["windows", "linux"]] = Field(min_length=1, max_length=2)
    input_extensions: list[Annotated[str, Field(pattern=r"^\.[a-z0-9]{1,12}$")]] = Field(min_length=1, max_length=8)
    operations: list[SoftwareOperation] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def unique_operations(self):
        if len({op.id for op in self.operations}) != len(self.operations):
            raise ValueError("Duplicate software operation")
        if self.skill_sha256 and not self.skill_name:
            raise ValueError("A skill digest requires a skill binding")
        if self.is_plugin and (
            self.adapter_id != PROTOCOL or self.skill_name or self.skill_sha256
            or any(not op.recipe_version or not op.result_kind for op in self.operations)
        ):
            raise ValueError("Invalid CLI plugin contract")
        return self

    @property
    def is_plugin(self) -> bool:
        return self.schema_version == "ndt-software-package-v2"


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
        skill_names = set()
        for path in files:
            try:
                package, digest = self._read_manifest(path)
                if package.is_plugin and package.software_id != path.parent.name:
                    raise ValueError("软件标识与目录不一致。")
                plugin_path = path.with_name("plugin.json")
                if not package.is_plugin and plugin_path.is_file():
                    try:
                        plugin, plugin_digest = self._read_manifest(plugin_path)
                        if not plugin.is_plugin or plugin.software_id != package.software_id:
                            raise ValueError("插件标识与目录不一致。")
                        registration = binding_path(plugin.software_id, plugin_digest)
                        if registration.exists():
                            # A present deployment is selected even if it is invalid. Runtime
                            # reports the blocker instead of silently changing execution routes.
                            try:
                                enabled = read_binding(registration).enabled
                            except (OSError, ValueError):
                                enabled = True
                            if enabled:
                                package, digest = plugin, plugin_digest
                    except (OSError, ValueError):
                        logger.warning("Ignoring invalid SDK plugin manifest in %s", path.parent.name)
            except (OSError, ValueError):
                logger.warning("Ignoring invalid software manifest in %s", path.parent.name)
                continue
            if package.software_id in result:
                if not package.is_plugin and not result[package.software_id][0].is_plugin:
                    raise ValueError("软件目录存在重复的软件标识。")
                logger.warning("Ignoring duplicate SDK plugin in %s", path.parent.name)
                continue
            if skill_name := self.skill_name(package):
                if skill_name in skill_names:
                    raise ValueError("软件目录存在重复的技能绑定。")
                skill_names.add(skill_name)
            result[package.software_id] = package, digest
        return result

    @staticmethod
    def _read_manifest(path: Path) -> tuple[SoftwarePackage, str]:
        if path.is_symlink() or path.parent.is_symlink() or path.parent.is_junction() or not path.is_file() or path.stat().st_size > 131072:
            raise ValueError("软件接入包路径或大小不正确。")
        content = path.read_bytes()
        try:
            package = SoftwarePackage.model_validate_json(content)
        except ValueError as exc:
            raise ValueError("软件接入包格式不正确，请联系管理员核对清单。") from exc
        return package, hashlib.sha256(content).hexdigest()

    def get(self, software_id: str, version: str | None = None, digest: str | None = None):
        item = self.packages().get(software_id)
        if item is not None and (version is None or version == item[0].version) and (digest is None or digest == item[1]):
            return item
        if version and digest and re.fullmatch(r"[a-z][a-z0-9_-]{0,79}", software_id) and re.fullmatch(r"[a-f0-9]{64}", digest):
            directory = self.root / software_id
            for path in (directory / "manifest.json", directory / "plugin.json", directory / "history" / f"{digest}.json"):
                try:
                    if directory.is_symlink() or directory.is_junction():
                        break
                    historical, historical_digest = self._read_manifest(path)
                except (OSError, ValueError):
                    continue
                if historical.software_id == software_id and historical.version == version and historical_digest == digest:
                    return historical, historical_digest
        if item is None:
            raise NdtNotFoundError("Software not found.")
        raise NdtConflictError("软件或 SOP 已更新，请刷新后重新检查。")

    @staticmethod
    def operation(package: SoftwarePackage, operation_id: str) -> SoftwareOperation:
        for operation in package.operations:
            if operation.id == operation_id:
                return operation
        raise NdtNotFoundError("Software operation not found.")

    @staticmethod
    def operation_runtime(package: SoftwarePackage, adapter, skill_name: str | None, *, for_worker: bool = False) -> dict:
        if not adapter:
            return {"state": "blocked", "can_execute": False, "blockers": ["此软件的执行适配器尚未验证。", "当前执行器不支持此操作。"], "warnings": []}
        if package.is_plugin:
            return adapter.runtime(package, for_worker=for_worker)
        runtime = adapter.runtime(package)
        if not skill_name:
            runtime = {**runtime, "state": "blocked", "can_execute": False, "blockers": [*runtime["blockers"], "所选软件未绑定专用 SOP 技能。"]}
        return runtime

    @staticmethod
    def resolve_operation(package: SoftwarePackage, operation: SoftwareOperation, digest: str | None = None):
        if package.is_plugin:
            if digest is None:
                raise ValueError("Plugin package digest required")
            return CliAdapter(package, operation, digest)
        matches = [
            adapter
            for adapter in adapters_for(package.adapter_id, package.software_id)
            if adapter.operation_id == operation.id and adapter.supports(package, operation)
        ]
        if len(matches) > 1:
            raise ValueError("软件操作配置存在重复注册。")
        return next(iter(matches), None)

    @staticmethod
    def skill_name(package: SoftwarePackage) -> str | None:
        if package.is_plugin:
            return None
        if package.skill_name:
            return package.skill_name
        return next((adapter.legacy_skill_name for adapter in adapters_for(package.adapter_id, package.software_id) if getattr(adapter, "legacy_skill_name", None)), None)

    def resolve_recipe(self, recipe_id: str, recipe_version: str, software_version: str, package_sha256: str):
        software_id, separator, operation_id = recipe_id.partition(".")
        adapter = adapter_for_recipe(recipe_id, recipe_version)
        if not separator and adapter is None:
            raise NdtNotFoundError("Analysis recipe not found.")
        package, digest = self.get(adapter.software_id if adapter else software_id, software_version, package_sha256)
        if package.is_plugin:
            operation = self.operation(package, operation_id)
            adapter = self.resolve_operation(package, operation, digest)
            if (adapter.recipe_id, adapter.recipe_version) != (recipe_id, recipe_version):
                raise NdtNotFoundError("Analysis recipe not found.")
            return package, digest, operation, adapter
        if adapter is None:
            raise NdtNotFoundError("Analysis recipe not found.")
        operation = self.operation(package, adapter.operation_id)
        if self.resolve_operation(package, operation) is not adapter:
            raise NdtNotFoundError("Analysis recipe not found.")
        return package, digest, operation, adapter

    def list(self) -> list[dict]:
        result = []
        for package, digest in self.packages().values():
            item = package.model_dump(mode="json", exclude={"operations": {"__all__": {"sop"}}})
            skill_name = self.skill_name(package)
            runtimes = []
            for operation, data in zip(package.operations, item["operations"], strict=True):
                if operation.default_profile is None:
                    data.pop("default_profile")
                adapter = self.resolve_operation(package, operation, digest)
                data["recipe_id"] = adapter.recipe_id if adapter else None
                data["recipe_version"] = adapter.recipe_version if adapter else None
                data["result_kind"] = adapter.result_kind if adapter else None
                if not package.is_plugin and adapter and getattr(adapter, "resolve_parameters", None):
                    data["parameter_mode"] = "task"
                data["runtime"] = self.operation_runtime(package, adapter, skill_name)
                runtimes.append(data["runtime"])
            runtime = next((runtime for runtime in runtimes if runtime["can_execute"]), runtimes[0])
            result.append({**item, "skill_name": skill_name, "package_sha256": digest, "runtime": runtime})
        return result

    def sop(self, software_id: str, version: str, digest: str, operation_id: str) -> dict:
        package, digest = self.get(software_id, version, digest)
        operation = self.operation(package, operation_id)
        return {
            "software_id": software_id,
            "software_version": version,
            "skill_name": self.skill_name(package),
            "skill_sha256": package.skill_sha256,
            "package_sha256": digest,
            "operation_id": operation.id,
            "operation_version": operation.version,
            "sop_version": operation.sop_version,
            "steps": [step.model_dump() for step in operation.sop],
            **({"parameter_contract": operation.model_dump(mode="json", exclude={"sop"}), "plugin_protocol": PROTOCOL} if package.is_plugin else {}),
        }


class SoftwareInput(StrictModel):
    dataset_id: str = Field(min_length=1, max_length=64)
    dataset_version: int = Field(ge=1)
    raw_sha256: Digest
    input_manifest_sha256: Digest | None = None
    parameters: dict[Identifier, ParameterSource] = Field(default_factory=dict, max_length=64)
    parameter_source: Literal["original", "saved", "override"] | None = None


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


class SoftwareMatchRequest(StrictModel):
    software_id: Identifier | None = None
    operation_id: Identifier | None = None
    goal: str = Field(default="", max_length=2000)
    inputs: list[SoftwareInput] = Field(default_factory=list, max_length=100)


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

    async def match(self, project_id: str, body: SoftwareMatchRequest) -> dict:
        project = await self.datasets.projects.get_project(project_id)
        method = project.metadata.method if isinstance(project.metadata, NdtProjectRegistration) else None
        snapshots = [await self.datasets.get(project_id, item.dataset_id) for item in body.inputs]
        if any((row.version, row.raw_sha256, row.input_manifest_sha256) != (item.dataset_version, item.raw_sha256, item.input_manifest_sha256)
               for row, item in zip(snapshots, body.inputs, strict=True)):
            raise NdtConflictError("数据版本或摘要已改变，请重新选择。")
        packages = await asyncio.to_thread(self.catalog.packages)
        goal = body.goal.casefold()
        candidates = []
        for package, digest in packages.values():
            if body.software_id and package.software_id != body.software_id:
                continue
            for operation in package.operations:
                if body.operation_id and operation.id != body.operation_id:
                    continue
                adapter = self.catalog.resolve_operation(package, operation, digest)
                named = any(
                    re.search(rf"(?<![a-z0-9]){re.escape(label.casefold())}(?![a-z0-9])", goal)
                    for label in [package.software_id, package.name, operation.name, *operation.aliases] if label
                )
                blockers, reasons = [], []
                if named:
                    reasons.append("与检测目标匹配。")
                if adapter is None:
                    blockers.append("所选操作没有已登记的执行器。")
                elif conflict := adapter.project_method_conflict(method):
                    blockers.append(conflict)
                for row in snapshots:
                    if row.source_format in operation.input_formats and row.validation_status == "valid":
                        reasons.append(f"{row.filename} 的已验证格式匹配。")
                    elif operation.requires_companion and Path(row.filename).suffix.lower() in package.input_extensions and not row.companion:
                        blockers.append(f"{row.filename} 缺少同名配套原件。")
                    else:
                        blockers.append(f"{row.filename} 的格式或校验状态与此操作不匹配。")
                candidates.append({
                    "software_id": package.software_id, "software_version": package.version, "package_sha256": digest,
                    "operation_id": operation.id, "name": operation.name, "reasons": reasons, "blockers": blockers,
                    "goal_match": named,
                })
        if not body.software_id and not body.operation_id:
            if named_candidates := [candidate for candidate in candidates if candidate["goal_match"]]:
                candidates = named_candidates
            elif snapshots:
                candidates = [candidate for candidate in candidates if not candidate["blockers"]] or candidates
        return {"candidates": candidates, "needs_choice": len(candidates) > 1}

    async def preflight(self, project_id: str, body: SoftwarePreflightRequest, *, execution=None):
        from app.ndt.analysis.authorization import verify_inline_compute
        execution_proof = await verify_inline_compute(body, execution=execution, owner=self.datasets.owner, project_id=project_id)
        project = await self.datasets.projects.get_project(project_id)
        package, digest = await asyncio.to_thread(self.catalog.get, body.software_id, body.software_version, body.package_sha256)
        operation = self.catalog.operation(package, body.operation_id)
        adapter = self.catalog.resolve_operation(package, operation, digest)
        skill_name = self.catalog.skill_name(package)
        runtime = await asyncio.to_thread(self.catalog.operation_runtime, package, adapter, skill_name)
        method = project.metadata.method if isinstance(project.metadata, NdtProjectRegistration) else None
        method_conflict = adapter.project_method_conflict(method) if adapter else None
        # Authorize the complete batch before returning any item results.
        snapshots = [await self.datasets.get(project_id, item.dataset_id, version=item.dataset_version) for item in body.inputs]
        items = []
        for item, snapshot in zip(body.inputs, snapshots, strict=True):
            issues = parameter_errors(operation, item.parameters)
            parameter_resolution = None
            executor_sha256 = None
            sdk_binary_sha256 = {}
            if adapter and not package.is_plugin and not issues:
                if resolve_parameters := getattr(adapter, "resolve_parameters", None):
                    try:
                        parameter_resolution = resolve_parameters(item.parameters)
                    except ValueError as exc:
                        issues.append(str(exc))
                else:
                    issues.extend(adapter.parameter_errors(item.parameters))
            runtime_blockers = runtime["blockers"] + (runtime.get("parameter_blockers", []) if item.parameters else [])
            executable = runtime["can_execute"] and not runtime_blockers
            if snapshot.raw_sha256 != item.raw_sha256 or snapshot.input_manifest_sha256 != item.input_manifest_sha256:
                issues.append("数据摘要与指定版本不一致，请重新选择。")
            if snapshot.source_format not in operation.input_formats:
                issues.append("此数据格式不适用于所选软件操作。")
            if snapshot.validation_status != "valid":
                issues.append("数据尚未通过文件校验。")
            paths = None
            try:
                if adapter and snapshot.source_format in operation.input_formats:
                    paths = await adapter.input_paths(self.datasets, snapshot)
                else:
                    await self.datasets.raw_path(snapshot)
            except DatasetIntegrityError:
                issues.append("原件缺失或已改变，请核对数据完整性。")
            if package.is_plugin and paths and not issues and executable and method_conflict is None:
                await verify_inline_compute(body, execution=execution, owner=self.datasets.owner, project_id=project_id, proof=execution_proof)
                input_errors, blockers, parameter_resolution, executor_sha256, sdk_binary_sha256 = await asyncio.to_thread(
                    adapter.preflight, *paths, snapshot.model_dump(mode="json"),
                    {name: value.model_dump(mode="json") for name, value in item.parameters.items()},
                )
                issues.extend(input_errors)
                runtime_blockers = [*runtime_blockers, *blockers]
                executable = not blockers
            checks = [
                {"id": "input", "state": "blocked" if issues else "passed", "messages": issues},
                {"id": "runtime", "state": "passed" if executable else "blocked", "messages": runtime_blockers},
                {"id": "verification", "state": "warning", "messages": operation.verification_required},
            ]
            if method_conflict:
                checks.insert(0, {"id": "project_method", "state": "blocked", "messages": [method_conflict]})
            items.append(
                {
                    "dataset_id": snapshot.dataset_id,
                    "dataset_version": snapshot.version,
                    "input_manifest_sha256": snapshot.input_manifest_sha256,
                    "input_ready": not issues and method_conflict is None,
                    "can_submit": not issues and method_conflict is None and executable,
                    "checks": checks,
                    **({"parameter_resolution": parameter_resolution} if parameter_resolution else {}),
                    **({"executor_sha256": executor_sha256} if executor_sha256 else {}),
                    **({"sdk_binary_sha256": sdk_binary_sha256} if sdk_binary_sha256 else {}),
                }
            )
        return {
            "software_id": package.software_id,
            "software_version": package.version,
            "skill_name": skill_name,
            "skill_sha256": package.skill_sha256,
            "package_sha256": digest,
            "operation_id": operation.id,
            "operation_version": operation.version,
            "sop_version": operation.sop_version,
            "items": items,
            "summary": {"total": len(items), "input_ready": sum(item["input_ready"] for item in items), "executable": sum(item["can_submit"] for item in items)},
            "creates_tasks": False,
            **({"plugin_protocol": PROTOCOL} if package.is_plugin else {}),
        }
