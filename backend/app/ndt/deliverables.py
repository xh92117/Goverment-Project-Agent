"""Phase 8 candidate templates and draft-only review contracts.

No authority is inferred from free-form Markdown or a review finding. Material
gates remain closed until real result/evidence binding and U06 are accepted.
"""

from typing import Literal

from pydantic import Field

from app.ndt.schemas import _RequestModel

TEMPLATE_VERSION = "ndt-candidate-v1"
GATES = ["U04: 工程指标与判据待确认", "U05: 真实标准与专家验收待完成", "U06: 模板、签署字段与舍入规则待确认", "阶段5–7: 真实分析与业务验收待完成"]
SECTIONS = {
    "plan": [
        ("项目概况", "项目地点、结构、构件和现场条件待确认。"),
        ("检测目的与范围", "检测目标、范围及排除项待确认。"),
        ("检测依据", "待绑定获准使用的标准版本和条款证据；不得将无证据文字作为标准要求。"),
        ("设备与校准", "设备型号、编号、校准记录及有效期待确认。"),
        ("方法与测点", "采用冲击回波；测点布置、适用条件和现场参数待确认。"),
        ("流程与质量控制", "已采集文件的接收、完整性核验及异常复核流程待确认；不控制仪器采集。"),
        ("待确认项", "必填字段、签署责任、单位及舍入规则待业务确认。"),
    ],
    "report": [
        ("项目概况", "项目地点、结构、构件和现场条件待确认。"),
        ("检测目的与范围", "检测目标、范围和边界待确认。"),
        ("检测依据", "待绑定获准使用的标准版本和条款证据。"),
        ("设备与校准", "设备编号、校准记录、有效期及参数来源待确认。"),
        ("方法与质量控制", "采用冲击回波；适用条件、测点及质量控制记录待确认。"),
        ("检测结果", "尚无已接纳的软件结果；不生成主峰、厚度或其他工程数值。"),
        ("结果分析", "待软件结果、警告及适用条件核验后填写。"),
        ("检测结论", "工程判据尚未确认，不能作出合格或不合格结论。"),
        ("附录", "待绑定原始数据 hash、实际参数、软件版本、结果字段、图表与证据。"),
    ],
}


class CandidateRequest(_RequestModel):
    kind: Literal["plan", "report"]


class ReviewRequest(_RequestModel):
    expected_version: int = Field(ge=1)
    version_id: str = Field(min_length=1, max_length=64)
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    findings: str = Field(min_length=1, max_length=20000)


def candidate_markdown(kind: Literal["plan", "report"]) -> str:
    title = "冲击回波检测方案" if kind == "plan" else "冲击回波检测报告"
    sections = [f"# {title}候选模板", f"草稿，未经批准，不作为工程结论。模板版本 {TEMPLATE_VERSION}。", *[f"## {heading}\n\n{text}" for heading, text in SECTIONS[kind]]]
    sections.append("## 复核与批准\n\n| 字段 | 记录 |\n| --- | --- |\n| 编制人 | 待确认 |\n| 复核人 | 待确认 |\n| 批准人 | 待确认 |\n| 签署日期 | 待确认 |\n\n本人可以复核；复核记录不表示批准或定稿。")
    return "\n\n".join(sections) + "\n"
