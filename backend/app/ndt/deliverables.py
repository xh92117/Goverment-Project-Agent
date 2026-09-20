"""NDT candidate draft templates."""

from typing import Literal

from app.ndt.schemas import _RequestModel

TEMPLATE_VERSION = "ndt-candidate-v1"
GATES = ["正式审批与定稿服务不可用", "需完成结果与标准证据的核验绑定", "需确认工程判据、签署责任及报告格式"]
SECTIONS = {
    "plan": [
        ("项目概况", "项目地点、结构、构件和现场条件待确认。"),
        ("检测目的与范围", "检测目标、范围及排除项待确认。"),
        ("检测依据", "待绑定获准使用的标准版本和条款证据；不得将无证据文字作为标准要求。"),
        ("设备与校准", "设备型号、编号、校准记录及有效期待确认。"),
        ("方法与测点", "根据检测对象与目标确认适用方法、测点布置和现场参数。"),
        ("流程与质量控制", "已采集文件的接收、完整性核验及异常复核流程待确认；不控制仪器采集。"),
        ("待确认项", "列明缺失的现场信息、责任人、单位及舍入要求。"),
    ],
    "report": [
        ("项目概况", "项目地点、结构、构件和现场条件待确认。"),
        ("检测目的与范围", "检测目标、范围和边界待确认。"),
        ("检测依据", "待绑定获准使用的标准版本和条款证据。"),
        ("设备与校准", "设备编号、校准记录、有效期及参数来源待确认。"),
        ("方法与质量控制", "根据实际采用的方法填写适用条件、测点及质量控制记录。"),
        ("检测结果", "依据已验证的分析服务结果填写，保留来源、版本和单位；缺失结果明确待补。"),
        ("结果分析", "待软件结果、警告及适用条件核验后填写。"),
        ("检测结论", "依据已核验的结果和适用判据填写；证据不足时不作合格或不合格判定。"),
        ("附录", "待绑定原始数据 hash、实际参数、软件版本、结果字段、图表与证据。"),
    ],
}


class CandidateRequest(_RequestModel):
    kind: Literal["plan", "report"]


def candidate_markdown(kind: Literal["plan", "report"]) -> str:
    title = "无损检测方案" if kind == "plan" else "无损检测报告"
    sections = [f"# {title}候选模板", f"草稿，未经批准，不作为工程结论。模板版本 {TEMPLATE_VERSION}。", *[f"## {heading}\n\n{text}" for heading, text in SECTIONS[kind]]]
    return "\n\n".join(sections) + "\n"
