"""Check project facts against exact excerpts of an authorized standard clause."""

from decimal import Decimal
from operator import eq, ge, gt, le, lt
import re
import unicodedata
from typing import Annotated, Literal

from pydantic import Field

from app.ndt.kb.schemas import StrictModel

Dimension = Literal["object", "prerequisite", "exclusion"]
FactKey = Annotated[str, Field(min_length=1, max_length=80)]
FactValue = Annotated[str, Field(min_length=1, max_length=160)]
_DIMENSIONS = {"object": "检测对象", "prerequisite": "前置条件", "exclusion": "排除条件"}
_QUANTITY = re.compile(r"([+-]?[0-9]+(?:\.[0-9]+)?)\s*(.*)")
_EXCLUSION = re.compile(r"不适用|不得|禁止|严禁|不允许|不应")
_COMPOUND = re.compile(r"且|同时|或者|之一|两者|均须|分别")
_UNKNOWN = frozenset({"未知", "不详", "未提供", "待核验", "unknown", "n/a"})
_SENTENCE_PART = re.compile(r"[，,。；;！？!?\n]+")
_COMPARISONS = {
    "eq": (eq, r"(?<![不于或])(?<!不得)(?<!不应)(?:等于)|(?<![<>!=])=(?!=)"),
    "lt": (lt, r"(?<!不)(?<!不得)(?<!不应)(?<!不宜)(?:小于|低于|少于)|<(?![=])"),
    "lte": (le, r"不(?:得|应|宜)?(?:大于|高于|超过)|小于(?:或)?等于|至多|≤|<="),
    "gt": (gt, r"(?<!不)(?<!不得)(?<!不应)(?<!不宜)(?:大于|高于|超过)|>(?![=])"),
    "gte": (ge, r"不(?:得|应|宜)?(?:小于|低于|少于)|大于(?:或)?等于|至少|≥|>="),
}


class ApplicabilityCriterion(StrictModel):
    dimension: Dimension
    fact_key: FactKey
    quote: str = Field(min_length=1, max_length=600, description="Exact excerpt copied from this authorized clause.")
    expected: FactValue = Field(description="Exact condition, fact name or numeric operand in the excerpt.")
    operator: Literal["present", "eq", "lt", "lte", "gt", "gte"] = "present"


class StandardApplicabilityRequest(StrictModel):
    facts: dict[FactKey, FactValue] = Field(default_factory=dict, max_length=24,
                                          description="Known project facts only. Omit missing facts.")
    checks: list[ApplicabilityCriterion] = Field(default_factory=list, max_length=12)


def _normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


def _quantity(value: str) -> tuple[Decimal, str] | None:
    match = _QUANTITY.fullmatch(_normalize(value))
    if not match:
        return None
    return Decimal(match[1]), "".join(match[2].split())


def _criterion_status(criterion: ApplicabilityCriterion, content: str, value: str | None) -> str:
    if criterion.quote not in content or criterion.expected not in criterion.quote:
        return "unverified_evidence"
    exclusion = criterion.dimension == "exclusion"
    operand = re.escape(_normalize(criterion.expected))
    if exclusion:
        evidence_parts = [part for part in _SENTENCE_PART.split(_normalize(criterion.quote))
                          if _EXCLUSION.search(part) and not _COMPOUND.search(part)]
    else:
        evidence_parts = [_normalize(criterion.quote)]
    if exclusion and (criterion.operator == "present" or not any(
            re.search(rf"(?<![非无未不]){operand}", part) for part in evidence_parts)):
        return "unverified_evidence"
    expected = _quantity(criterion.expected)
    numeric = criterion.operator not in {"eq", "present"} or criterion.operator == "eq" and expected is not None
    if numeric:
        if expected is None:
            return "unverified_evidence"
        compare, sign = _COMPARISONS[criterion.operator]
        # An omitted unit or a prefix of a longer unit is not the stated operand.
        boundary = r"(?![a-zA-Z0-9.%°℃μµ/^²³])" if expected[1] else r"(?=\s*(?:[，,。；;！？!?]|$))"
        signs = [match[1] for part in evidence_parts for match in re.finditer(rf"({sign})\s*{operand}{boundary}", part)]
        # A negated lower/upper bound is a prerequisite, not its own exclusion trigger.
        if not any(not exclusion or not sign.startswith("不") for sign in signs):
            return "unverified_evidence"
    if value is None or _normalize(value).casefold() in _UNKNOWN:
        return "missing_fact"
    if criterion.operator == "present":
        return "fact_present"
    if numeric:
        observed = _quantity(value)
        if observed is None or observed[1] != expected[1]:
            return "incomparable_value"
        matches = compare(observed[0], expected[0])
    else:
        matches = _normalize(value) == _normalize(criterion.expected)
    if exclusion:
        return "exclusion_match" if matches else "exclusion_not_matched"
    return "matches" if matches else "differs"


def check_applicability(evidence: dict, request: StandardApplicabilityRequest) -> dict:
    checks = []
    missing_facts = []
    verified_dimensions = set()
    for criterion in request.checks:
        value = request.facts.get(criterion.fact_key)
        status = _criterion_status(criterion, evidence["content"], value)
        item = {"dimension": criterion.dimension, "fact_key": criterion.fact_key,
                "operator": criterion.operator, "status": status}
        if status != "unverified_evidence":
            item.update(quote=criterion.quote, expected=criterion.expected, fact_value=value)
            verified_dimensions.add(criterion.dimension)
        if status == "missing_fact":
            missing_facts.append(criterion.fact_key)
        checks.append(item)
    missing_facts = list(dict.fromkeys(missing_facts))
    unreviewed = [key for key in _DIMENSIONS if key not in verified_dimensions]
    exclusions = [item["fact_key"] for item in checks if item["status"] == "exclusion_match"]
    prompts = [f"请向用户补问项目事实「{key}」，不能通过继续检索标准补齐。" for key in missing_facts]
    if unreviewed:
        prompts.append("本条未核对" + "、".join(_DIMENSIONS[key] for key in unreviewed)
            + "；先结合其他已读条款判断原问题是否仍缺必需依据，不要求每条包含全部维度。")
    prompts.extend(f"请复核「{key}」命中的排除条件。" for key in exclusions)
    prompts.extend(f"请复核「{item['fact_key']}」与原文条件的差异。" for item in checks if item["status"] == "differs")
    if any(item["status"] == "incomparable_value" for item in checks):
        prompts.append("请核对量值格式和单位，并使用与条款相同的单位。")
    if any(item["status"] == "unverified_evidence" for item in checks):
        prompts.append("请重新读取条款并复制含完整条件的连续原文。")
    return {"kind": "applicability_evidence_check", "reference": evidence["reference"],
            "system_effectivity": evidence["current_status"], "checks": checks,
            "missing_facts": missing_facts, "unreviewed_dimensions": unreviewed, "matched_exclusions": exclusions,
            "requires_follow_up": bool(prompts),
            "prompts": prompts, "scope": "仅核对本条已授权原文与已提供事实；未核对维度不等于全任务缺证据，需综合已读条款。说明条件与限制后可交接；工程适用判断仍需真实工程事实和标准效力核验。"}
