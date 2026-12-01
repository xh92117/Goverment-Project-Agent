"""Server-registered execution adapters. Manifests cannot register executable code."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.ndt import iae_runtime, software_runtime

if TYPE_CHECKING:
    from pathlib import Path
    from threading import Event

    from app.ndt.dataset_schemas import DatasetResponse, ParameterSource
    from app.ndt.datasets import DatasetService
    from app.ndt.software import SoftwareOperation, SoftwarePackage


class TelegraphPoleAdapter:
    adapter_id = "telegraphpole-cli-v1"
    software_id = "telegraphpole"
    operation_id = "analyze-original"
    recipe_id = software_runtime.RECIPE_ID
    recipe_version = software_runtime.RECIPE_VERSION
    legacy_skill_name = "ndt-data-validation"
    result_kind = "vendor_json_unreviewed"

    def supports(self, _package: SoftwarePackage, operation: SoftwareOperation) -> bool:
        return (
            operation.version == self.recipe_version
            and tuple(parameter.name for parameter in operation.parameters) == software_runtime.POLE_PARAMETERS
            and operation.input_formats == ["telegraphpole-oac3-bin-v1"]
        )

    @staticmethod
    def runtime(package: SoftwarePackage) -> dict:
        if software_runtime.runtime_platform() not in package.platforms:
            return {"state": "blocked", "can_execute": False, "blockers": ["当前平台不在软件支持范围内。"], "warnings": []}
        return software_runtime.runtime_status()

    @staticmethod
    def parameter_errors(values: dict[str, ParameterSource]) -> list[str]:
        try:
            software_runtime.pole_arguments({name: value.model_dump() for name, value in values.items()})
        except ValueError as exc:
            return [str(exc)]
        return []

    def project_method_conflict(self, method: str | None) -> str | None:
        return software_runtime.native_project_method_conflict(self.recipe_id, method)

    @staticmethod
    async def input_paths(datasets: DatasetService, snapshot: DatasetResponse) -> tuple[Path, Path]:
        raw = await datasets.raw_path(snapshot)
        return raw, await datasets.companion_path(snapshot)

    @staticmethod
    def execution_defaults() -> dict:
        return {
            "adapter_version": software_runtime.runtime_adapter_version(),
            "platform": software_runtime.runtime_platform(),
            "binary_sha256": software_runtime.runtime_binary_hashes(),
            "warnings": software_runtime.RESULT_WARNINGS,
        }

    @staticmethod
    def execute(work: Path, raw: Path, companion: Path, snapshot: dict, stop: Event, parameters: dict) -> dict:
        return software_runtime.execute_vendor(work, raw, companion, snapshot, stop, parameters)

    @staticmethod
    def result_title(vendor_result: dict) -> str:
        return " ".join(str(vendor_result.get(name) or "").strip() for name in ("lineName", "poleNumber")).strip()


class IaeAdapter:
    adapter_id = iae_runtime.ADAPTER_VERSION
    software_id = "iae"
    operation_id = "impact-echo-contour"
    recipe_id = iae_runtime.RECIPE_ID
    recipe_version = iae_runtime.RECIPE_VERSION
    result_kind = "vendor_image_unreviewed"

    def supports(self, _package: SoftwarePackage, operation: SoftwareOperation) -> bool:
        profile = operation.default_profile
        return (
            operation.version == self.recipe_version
            and tuple(parameter.name for parameter in operation.parameters) == iae_runtime.PARAMETER_NAMES
            and operation.input_formats == ["iae-oac3-bin-v1"]
            and profile is not None
            and profile.version == iae_runtime.PROFILE_VERSION
            and profile.parameters == iae_runtime.DEFAULT_PARAMETERS
        )

    @staticmethod
    def runtime(package: SoftwarePackage) -> dict:
        if software_runtime.runtime_platform() not in package.platforms:
            return {"state": "blocked", "can_execute": False, "blockers": ["IAE 当前支持部署 Windows x64 执行器。"], "warnings": iae_runtime.RESULT_WARNINGS}
        return iae_runtime.runtime_status()

    @staticmethod
    def resolve_parameters(values: dict[str, ParameterSource]) -> dict:
        return iae_runtime.resolve_parameters({name: value.model_dump() for name, value in values.items()})

    @staticmethod
    def project_method_conflict(method: str | None) -> str | None:
        if method == "low_strain":
            return "项目已登记为低应变法。IAE 冲击回波分析适用于登记为冲击回波法的项目。"
        return None

    @staticmethod
    async def input_paths(datasets: DatasetService, snapshot: DatasetResponse) -> tuple[Path, Path]:
        raw = await datasets.raw_path(snapshot)
        return raw, await datasets.companion_path(snapshot)

    execution_defaults = staticmethod(iae_runtime.execution_defaults)
    execute = staticmethod(iae_runtime.execute)

    @staticmethod
    def result_title(_vendor_result: dict) -> str:
        return "IAE 冲击回波频谱等值线图"


_telegraphpole = TelegraphPoleAdapter()
_iae = IaeAdapter()
SOFTWARE_ADAPTERS = {_telegraphpole.adapter_id: (_telegraphpole,), _iae.adapter_id: (_iae,)}


def adapters_for(adapter_id: str, software_id: str):
    return tuple(adapter for adapter in SOFTWARE_ADAPTERS.get(adapter_id, ()) if adapter.software_id == software_id)


def adapter_for_recipe(recipe_id: str | None, recipe_version: str | None = None):
    matches = [
        adapter
        for adapters in SOFTWARE_ADAPTERS.values()
        for adapter in adapters
        if adapter.recipe_id == recipe_id and (recipe_version is None or adapter.recipe_version == recipe_version)
    ]
    if len(matches) > 1:
        raise ValueError("分析配方配置存在重复注册。")
    return next(iter(matches), None)


def registered_recipe_ids() -> tuple[str, ...]:
    return tuple(sorted({adapter.recipe_id for adapters in SOFTWARE_ADAPTERS.values() for adapter in adapters}))
