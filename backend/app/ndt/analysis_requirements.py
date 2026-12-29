"""Method-level input requirements for read-only preparation questions."""

import re
from dataclasses import dataclass

from app.ndt.delivery_goals import USER_SUPPLEMENT, operation_prohibition

_IMPACT_ECHO_DEPTH = r"冲击回波(?:法)?[^。；;！？!?\n]{0,60}反射(?:界面|层|面)?(?:的)?深度"
_ANALYSIS_INPUT_QUESTION = re.compile(
    r"(?:(?:请|先|只|仅)\s*)*(?:指出|列出|列明|说明|告诉我|提供)\s*"
    rf"(?:{_IMPACT_ECHO_DEPTH}\s*)?(?:继续|开始|开展|进行|完成)?(?:分析|核算|计算|检测)"
    rf"(?:\s*{_IMPACT_ECHO_DEPTH})?(?:所需的?|需要的?|的)"
    r"(?:最少|最基本|最低(?:限度)?|必需|必要)?的?(?:原始)?(?:资料|材料|输入|数据)(?:清单)?"
)
_ANALYSIS_INPUT_BACKGROUND = re.compile(
    r"(?:我(?:们)?(?:想|拟|计划|打算|希望)(?:在[^，,]{1,40})?(?:核算|分析|计算|检测).+|"
    r"(?:本轮|目前|当前|暂时)?(?:没有|尚未|未提供|缺少|缺失).+)"
)
_IMPACT_ECHO_REFLECTION_DEPTH = re.compile(_IMPACT_ECHO_DEPTH)


def asks_for_analysis_inputs(task):
    request = task.partition(USER_SUPPLEMENT)[0]
    clauses = [clause.strip() for clause in re.split(r"[。；;！？!?\n]", request) if clause.strip()]
    for index, clause in enumerate(clauses):
        if _ANALYSIS_INPUT_QUESTION.fullmatch(clause):
            return all(operation_prohibition(remaining) for remaining in clauses[index + 1:])
        if not _ANALYSIS_INPUT_BACKGROUND.fullmatch(clause):
            return False
    return False


@dataclass(frozen=True)
class AnalysisInputRequirements:
    required: tuple[str, ...]
    conditional: tuple[tuple[str, str], ...]

    def render(self):
        required = "\n".join(f"- {item}" for item in self.required)
        conditional = "\n".join(f"- **{when}**，{item}" for when, item in self.conditional)
        return f"**通用必需输入**\n\n{required}\n\n**条件输入**\n\n{conditional}"


# An independently measured wave speed and the relevant reflection feature
# suffice for the applicable depth calculation. Known thickness is one way to
# calibrate speed; design thickness serves a separate comparison.
_IMPACT_ECHO_DEPTH_INPUTS = AnalysisInputRequirements(
    required=(
        "可追溯到构件、部位和测点的冲击回波原始记录，附采样信息及单位。已按适用方法提取特征时，可提供可复核的反射时间或对应频率，注明单位和来源。",
        "适用于被测材料和测点的波速，注明单位及实测或标定依据。还没有适用波速时，须先实测或按适用方法取得。",
    ),
    conditional=(
        ("缺少适用波速且选择已知厚度法校准时", "提供标定部位的已知实测厚度、对应的回波记录和标定依据。已有独立测得的适用波速时，无需再提交这组厚度标定资料。"),
        ("需要与设计值比对时", "提供对应部位的设计厚度。单独核算反射深度无需设计厚度。"),
    ),
)


def analysis_input_requirements(task):
    if asks_for_analysis_inputs(task) and _IMPACT_ECHO_REFLECTION_DEPTH.search(task):
        return _IMPACT_ECHO_DEPTH_INPUTS
    return None
