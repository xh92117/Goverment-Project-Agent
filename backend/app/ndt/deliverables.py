"""NDT candidate draft templates."""

from typing import Literal

from pydantic import Field

from app.ndt.kb.schemas import LibraryReference
from app.ndt.schemas import _RequestModel

SECTIONS = {
    "plan": [
        ("项目概况", "请使用者补充项目地点、检测对象、结构和现场条件。"),
        ("检测目的与范围", "请使用者补充检测目标、范围及排除项。"),
        ("检测依据", "请使用者补充并核对适用的标准名称、编号、版本和条款。"),
        ("设备与校准", "请使用者补充设备名称、型号、编号及校准有效期。"),
        ("方法与测点", "请根据检测对象与目标编辑检测方法、测点布置和现场参数。"),
        ("流程与质量控制", "请使用者编辑现场实施、数据记录、异常复核和质量控制要求。"),
        ("待补充信息", "请列出仍需使用者补充的业务信息。"),
    ],
    "report": [
        ("项目概况", "请使用者补充项目地点、检测对象、结构和现场条件。"),
        ("检测目的与范围", "请使用者补充检测目标、范围和边界。"),
        ("检测依据", "请使用者补充并核对适用的标准名称、编号、版本和条款。"),
        ("设备与校准", "请使用者补充设备名称、型号、编号及校准有效期。"),
        ("检测方法与过程", "请根据实际检测记录填写检测方法、测点和实施过程。"),
        ("检测结果", "请导入成果中心已确认的检测结果，或由使用者补充。"),
        ("结果分析", "请结合已确认的检测结果、单位和适用条件编辑。"),
        ("检测结论", "请依据已核验的结果和适用判据编辑；依据不足时不作合格或不合格判定。"),
        ("附录", "请使用者按项目要求补充图表、照片、校准证书和其他业务附件。"),
    ],
}


class CandidateRequest(_RequestModel):
    kind: Literal["plan", "report"]
    template_reference: LibraryReference | None = None
    published_result_id: str | None = Field(default=None, min_length=1, max_length=64)
    require_template: bool = False


def candidate_markdown(kind: Literal["plan", "report"]) -> str:
    title = "无损检测方案" if kind == "plan" else "无损检测报告"
    sections = [f"# {title}（草稿）", "请使用者核对并补充空缺内容；草稿未经审核批准，不作为正式工程结论。", *[f"## {heading}\n\n{text}" for heading, text in SECTIONS[kind]]]
    return "\n\n".join(sections) + "\n"
