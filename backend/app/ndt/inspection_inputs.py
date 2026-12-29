"""Read-only input selection for an inspection run."""

from app.ndt.analysis import AnalysisAdmissionError
from app.ndt.conversation_inputs import validate_inputs
from app.ndt.services import NdtNotFoundError


async def resolve_inspection_inputs(operations, *, plan_version_id: str | None = None) -> dict:
    await operations.authorize()
    datasets, project = operations.datasets, operations.project_id
    result = {"dataset": None, "plan_version_id": None, "blocked": None}
    # A historical draft is reusable only when the user selects its exact version.
    if plan_version_id is not None:
        try:
            saved = await datasets.projects.require_plan_version(project, plan_version_id)
            current = await datasets.projects.get_current_deliverable_version(saved.deliverable_id)
        except NdtNotFoundError:
            return {**result, "blocked": "当前项目没有可用的指定方案版本。"}
        if current.version_id != plan_version_id or current.revalidation_reasons:
            return {**result, "blocked": "指定的检测方案已更新或需要复核，请确认最新可用版本。"}
        result["plan_version_id"] = plan_version_id
    if attachments := operations.conversation_inputs:
        if len(attachments.inputs) != 1:
            return {**result, "blocked": "本轮附加了多组检测数据，请保留要处理的一组。"}
        try:
            [chosen] = await validate_inputs(datasets, project, attachments)
        except AnalysisAdmissionError as exc:
            return {**result, "blocked": " ".join(exc.blockers)}
        except NdtNotFoundError:
            return {**result, "blocked": "本轮选择的检测数据已不可用，请重新附加。"}
        if chosen.validation_status != "valid":
            return {**result, "blocked": "本轮选择的检测数据尚未通过校验，请补齐配套原件或参数。"}
    else:
        chosen = None
        limit, offset = 50, 0
        while True:
            rows = await datasets.list(project, limit=limit, offset=offset)
            for row in rows:
                if row.validation_status != "valid" or row.companion is None or not row.input_manifest_sha256:
                    continue
                if chosen is not None and row.dataset_id != chosen.dataset_id:
                    return {**result, "blocked": "项目里有多组可用检测数据，请在本轮附加要处理的一组。"}
                chosen = row
            if len(rows) < limit:
                break
            offset += limit
        if chosen is None:
            return {**result, "blocked": "项目中没有已校验的成对检测数据，请先上传主文件和配套原件。"}

    result["dataset"] = {
        "dataset_id": chosen.dataset_id,
        "dataset_version": chosen.version,
        "raw_sha256": chosen.raw_sha256,
        "input_manifest_sha256": chosen.input_manifest_sha256,
    }
    return result
