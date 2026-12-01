"""Project-owned, version-pinned attachments for one conversation run."""

import asyncio

from pydantic import Field, model_validator

from app.ndt.analysis import AnalysisAdmissionError
from app.ndt.software import Digest, SoftwareCatalog, StrictModel


class DatasetAttachment(StrictModel):
    dataset_id: str = Field(min_length=1, max_length=64)
    dataset_version: int = Field(ge=1)
    raw_sha256: Digest
    input_manifest_sha256: Digest | None = None


class ConversationInputs(StrictModel):
    inputs: list[DatasetAttachment] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def distinct_inputs(self):
        if len({item.dataset_id for item in self.inputs}) != len(self.inputs):
            raise ValueError("同一组数据不能重复附加。")
        return self


async def validate_inputs(datasets, project_id: str, attachments: ConversationInputs):
    snapshots = []
    for item in attachments.inputs:
        current = await datasets.get(project_id, item.dataset_id)
        if current.version != item.dataset_version or current.raw_sha256 != item.raw_sha256 or current.input_manifest_sha256 != item.input_manifest_sha256:
            raise AnalysisAdmissionError("attachment_stale", blockers=["附件数据版本已改变，请重新附加当前版本。"])
        snapshots.append(current)
    return snapshots


async def attached_input(datasets, project_id: str, attachments: ConversationInputs, request, *, selection=None):
    item = next((item for item in attachments.inputs if item.dataset_id == request.dataset_id), None)
    if item is None or any(getattr(item, name) != getattr(request, name) for name in ("dataset_version", "raw_sha256", "input_manifest_sha256")):
        raise AnalysisAdmissionError("attachment_mismatch", blockers=["本轮分析请求必须使用本次上传的数据及版本。"])
    current = (await validate_inputs(datasets, project_id, ConversationInputs(inputs=[item])))[0]
    if selection is not None and selection.package_sha256 and selection.software_version:
        catalog = SoftwareCatalog()
        if hasattr(selection, "recipe_id"):
            package, _, operation, _ = await asyncio.to_thread(
                catalog.resolve_recipe, selection.recipe_id, selection.recipe_version, selection.software_version, selection.package_sha256
            )
        else:
            package, _ = await asyncio.to_thread(catalog.get, selection.software_id, selection.software_version, selection.package_sha256)
            operation = catalog.operation(package, selection.operation_id)
        if package.is_plugin:
            source = request.parameter_source
            if operation.parameter_mode == "task" and request.parameters:
                return request.model_copy(update={"parameter_source": "override"}) if source in {"original", "saved"} else request
            if source == "original":
                return request.model_copy(update={"parameters": {}})
            if source == "saved":
                return request.model_copy(update={"parameters": current.parameters})
            if operation.parameter_mode == "task":
                return request
            if source == "override":
                return request
    if current.source_format == "iae-oac3-bin-v1":
        # IAE settings apply to this task. Keep the pinned Dataset version as the parameter baseline.
        return request.model_copy(update={"parameters": {**current.parameters, **request.parameters}})
    if request.parameters and request.parameters != current.parameters:
        raise AnalysisAdmissionError("attachment_parameters_mismatch", blockers=["请先保存修改后的参数，再分析对应数据版本。"])
    # Parameters come from the persisted version, never from model defaults.
    return request.model_copy(update={"parameters": current.parameters})
