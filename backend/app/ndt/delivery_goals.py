"""User-scoped goal boundaries and source coverage for the lead's final delivery."""

import json
import math
import re
from dataclasses import dataclass, field, replace
from itertools import groupby
from typing import Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

from app.ndt.kb.retrieval import normalize_number, normalize_standard_edition, standard_number_aliases
from app.ndt.review_sections import explicitly_requested_section
from app.ndt.roles import EXPERT_DRAFT_KINDS, READ_ONLY_OPERATIONS
from app.ndt.result_refs import ResultRef

GoalOutput = Literal["answer", "standard_evidence", "plan", "analysis", "report", "review"]
GoalOperation = Literal["read", "compose", "preview", "create", "update", "compute", "review", "publish", "execute_plan"]
RouteRole = Literal["outcome", "source_requirement", "citation_requirement", "output_requirement", "execution_method"]
_OPERATIONS_BY_OUTPUT = {
    "answer": {"read", "execute_plan"},
    "standard_evidence": {"read"},
    "plan": {"read", "preview", "create", "update"},
    "analysis": {"read", "compute", "publish"},
    "report": {"read", "preview", "create", "update"},
    "review": {"review"},
}
_DOCUMENT_WRITE_BY_INTENT = {"create": "draft_create", "update": "draft_update"}
_DOCUMENT_OUTPUTS = set(EXPERT_DRAFT_KINDS.values())
_REGISTERED_ITEMS = r"(?:受检)?(?:试件|试样|样品|构件|工件|模型桩|桩|测点)"
_PROJECT_REGISTRY = r"(?:本项目|当前项目|本工程|当前工程)(?:中|内|里|下)?(?:的)?"
_ALL_ITEMS = r"(?:全部(?:的)?|所有(?:的)?|每(?:一)?(?:个|件|根|组|处|条)?)"
_REGISTRATION = r"(?:已登记|登记|在册)"
_REGISTERED_SCOPE = re.compile(
    rf"{_PROJECT_REGISTRY}\s*(?:{_REGISTRATION}(?:的)?\s*{_ALL_ITEMS}|{_ALL_ITEMS}\s*{_REGISTRATION}(?:的)?)\s*{_REGISTERED_ITEMS}"
    rf"|{_PROJECT_REGISTRY}\s*{_REGISTRATION}(?:的)?\s*{_REGISTERED_ITEMS}\s*(?:全部|逐一|逐件)"
    rf"|{_ALL_ITEMS}\s*{_PROJECT_REGISTRY}\s*{_REGISTRATION}(?:的)?\s*{_REGISTERED_ITEMS}"
    rf"|{_ALL_ITEMS}\s*{_REGISTERED_ITEMS}\s*(?:均)?(?:已)?登记(?:在|于){_PROJECT_REGISTRY}"
    r"|\b(?:all|each of the)\s+(?:(?:registered|recorded)\s+(?:specimens|test pieces|test points|piles)"
    r"|(?:specimens|test pieces|test points|piles)\s+(?:currently\s+)?(?:registered|recorded))"
    r"\s+(?:in|for)\s+(?:this|the current)\s+project\b",
    re.I,
)
_NEGATED_SCOPE = re.compile(
    r"(?:不要|无需|不必|不需要|不能|别|并非|不是|勿)(?:再|逐项|一一|全部|按|为|对|向|给|将|把|使用|列出|列入|纳入|包含|处理|覆盖|针对|\s)*$"
    r"|\b(?:do not|don't|need not|not to)(?:\s+(?:use|include|list|cover|process|draft|for))*\s*$",
    re.I,
)
_SCOPE_EXCEPTION = re.compile(
    rf"(?:除(?!非)[^，。；;\n]{{1,120}}(?:除外|以外|之外|外)|(?:不包括|不包含|先排除|排除)\s*(?:{_REGISTERED_ITEMS}|[A-Za-z0-9])"
    rf"|(?:仅|只)(?:处理|覆盖|列出|纳入|保留|选用|选择|针对|使用|对|为|按)\s*(?:部分|其中|下列|以下|[A-Za-z0-9]))"
    r"|\b(?:except(?: for)?|exclude|only include)\s+\w",
    re.I,
)
_AGGREGATE_ONLY = re.compile(
    r"(?:不|无需|不需要)(?:再)?(?:列示|列出|逐一列出|逐件列出)?(?:逐件明细|试件编号|试件清单|试件表)"
    r"|(?:只|仅)(?:需|要)?(?:输出|提供|列出|给出)?(?:汇总|总数|总量)|\b(?:summary|totals?) only\b",
    re.I,
)
_SCOPE_PREFIX = re.compile(
    r"(?:为|对|给|将|把|面向|针对|根据|依据|按|使用|覆盖|列出|列入|纳入|写入|包含|包括|列示|范围[：:])\s*$"
    r"|\b(?:for|cover|list|include|use|address|based on)\s*$", re.I,
)
_SCOPE_SUFFIX = re.compile(
    r"^\s*(?:(?:均|都|逐件|逐一|一并|全部|各自)?(?:须|要|应|需要|需|请)?(?:纳入|列入|列出|写入|覆盖|编制|生成|起草|更新)"
    r"|(?:must|should|shall)\s+(?:be\s+)?(?:listed|covered|included))",
    re.I,
)
_EXAMPLE_OR_CONDITION = re.compile(r"(?:如果|假如|假设|例如|譬如|举例|示例)|\b(?:if|suppose|for example)\b", re.I)

USER_SUPPLEMENT = "\n用户补充："
_WORK_STEP = "\n本次执行原请求中的步骤："
_SOURCE_CONTEXT = "\n仅用于识别所指来源的用户原文："


def plan_worker_task(task, definition, step_offset):
    """Present the assigned step before the request that authorizes its scope."""
    if type(step_offset) is not int or step_offset <= 0 or not definition.startswith(_WORK_STEP, step_offset) or not task.startswith(definition):
        return task
    scope, step = definition[:step_offset], definition[step_offset + len(_WORK_STEP):]
    return "本节点的执行步骤：\n" + step + task[len(definition):] + "\n原计划范围与限制：\n" + scope


_SOURCE_REFERENCE = re.compile(r"(?:同一(?:份|个|篇|条|则)?|上述|前述)([\u4e00-\u9fff]{2})|\b(?:the same|aforementioned)\s+(\w+)", re.I)
_COORDINATED_CATALOG_FIELD = re.compile(
    r"\s*[,，]?\s*(?:以及|并核实|和|与|及|、)\s*(?:其|该标准的|该规范的)?"
    r"(?:中文名称|英文名称|名称|编号|标准号|发布日期|实施日期|生效日期|废止日期|现行状态|状态|替代关系|发布机构|发布单位)[。！？?]?\s*"
)
CatalogField = Literal["title", "english_title", "publication_date", "implementation_date"]
_CATALOG_FIELDS: dict[CatalogField, str] = {
    "title": r"(?:中文)?(?:标准)?名称",
    "english_title": r"英文(?:标准)?名称",
    "publication_date": r"发布日期",
    "implementation_date": r"实施日期|生效日期",
}
_CATALOG_FIELD_NAMES = re.compile("|".join(f"(?P<{field}>{names})" for field, names in _CATALOG_FIELDS.items()))
_CATALOG_JOIN = re.compile(r"\s*(?:以及|和|与|及|[、，,])\s*")
_CATALOG_READ = re.compile(
    r"(?:请|帮我|只|仅|分别|联网|在线|查阅|查询|查找|核实|核对|核验|确认|核查|查|\s|"
    r"(?:在|用|通过|从|根据|依据)(?:国家|全国)?(?:标准)?官方(?:标准)?(?:目录|详情页))+"
)
_CATALOG_VALUE_SEPARATOR = r"\s*(?:\*{1,2}\s*)?[:：|]?\s*(?:\*{1,2}\s*)?"
_CATALOG_QUOTE_VALUES: dict[CatalogField, re.Pattern] = {
    field: re.compile(rf"(?<!\w)(?:{names}){_CATALOG_VALUE_SEPARATOR}(?:"
                      + (r"\d{4}\s*(?:[-./]|年)\s*\d{1,2}\s*(?:[-./]|月)\s*\d{1,2}(?!\d)"
                         if field.endswith("_date") else r"[^\W\d_][\w\s、，—-]{3,}") + ")")
    for field, names in _CATALOG_FIELDS.items()
}
_CATALOG_IDENTIFIER_LABEL = re.compile(rf"(?<!\w)(?:标准号|标准编号|standard number){_CATALOG_VALUE_SEPARATOR}", re.I)
_SAMR_DETAIL_HEADINGS = re.compile(
    r"(?m)^(?P<title>[^\n]+)\n(?:(?P<english>[A-Za-z][^\n]+)\n)?"
    r"国家标准\s+(?:强制性|推荐性)(?:\s+(?:现行|即将实施|即将废止|废止|已废止))?\n"
    r"国家标准\s*《(?P<record_title>[^《》\n]+)》"
)


@dataclass(frozen=True)
class CatalogFieldRequest:
    identifier: str
    fields: frozenset[CatalogField]


def standard_catalog_fields(text: str, *, inherited_identifier: str | None = None) -> CatalogFieldRequest | None:
    """Recognize a read request naming one standard and only known catalog fields."""
    if inherited_identifier:
        phrase = re.sub(r"^(?:以及|并核实|和|与|及|、)\s*", "", text.strip(" 。！？!?"))
        if field := _CATALOG_FIELD_NAMES.fullmatch(phrase):
            return CatalogFieldRequest(inherited_identifier, frozenset({field.lastgroup}))
    identifiers = [m for m in _STANDARD.finditer(text) if any(c.isdigit() for c in m[0])]
    if len(identifiers) != 1:
        return None
    identifier, = identifiers
    if not _CATALOG_READ.fullmatch(text[:identifier.start()]):
        return None
    fields = text[identifier.end():].strip().removeprefix("的").strip(" 。！？!?")
    matched = [_CATALOG_FIELD_NAMES.fullmatch(field) for field in _CATALOG_JOIN.split(fields)]
    if not matched or any(field is None for field in matched):
        return None
    return CatalogFieldRequest(normalize_number(identifier[0].translate(_DASHES)),
                               frozenset(field.lastgroup for field in matched))


def shared_catalog_context(goals) -> str | None:
    """A single official record can serve parallel field goals with identical source context."""
    if not 2 <= len(goals) <= 8 or any(
        not goal.web or goal.depends_on or goal.output not in (None, "answer") or goal.operation not in (None, "read")
        for goal in goals
    ):
        return None
    contexts = {frozenset(goal.worker_context) for goal in goals}
    if len(contexts) != 1:
        return None
    requests = [standard_catalog_fields(worker_scope(goal.text),
                inherited_identifier=catalog_record_identifier(goal.source_context)) for goal in goals]
    if any(request is None for request in requests):
        return None
    identifiers = {request.identifier for request in requests}
    if len(identifiers) != 1 or not re.search(r"-[0-9]{4}$", next(iter(identifiers))):
        return None
    return "\n".join(dict.fromkeys(
        text for goal in goals for text in (worker_scope(goal.text), *goal.worker_context)))


def samr_detail_heading_fields(content: str) -> dict[CatalogField, str]:
    """Read catalog headings corroborated by the detail page's own record introduction."""
    lines = (re.sub(r"^\s*#{1,6}[ \t]+", "", line) for line in content.splitlines())
    visible = "\n".join(normalized for line in lines if (normalized := " ".join(line.split())))
    titles = {(m["title"], m["english"]) for m in _SAMR_DETAIL_HEADINGS.finditer(visible)
              if m["title"] == m["record_title"] and re.search(r"[\u3400-\u9fff]", m["title"])}
    if len(titles) != 1:
        return {}
    (title, english), = titles
    return {"title": title, "english_title": english} if english else {"title": title}


def quoted_catalog_fields(quote: str, *, headings: dict[CatalogField, str] | None = None) -> set[CatalogField]:
    fields = {field for field, pattern in _CATALOG_QUOTE_VALUES.items() if pattern.search(quote)}
    if headings:
        excerpt = " ".join(quote.split())
        fields.update(field for field, value in headings.items() if re.search(rf"(?<!\w){re.escape(value)}(?!\w)", excerpt))
    return fields


def catalog_record_identifies(text: str, identifier: str) -> bool:
    identifiers = {normalize_number(match[0].translate(_DASHES))
                   for label in _CATALOG_IDENTIFIER_LABEL.finditer(text) if (match := _STANDARD.match(text, label.end()))}
    return identifiers == {identifier}


def catalog_record_identifier(text: str) -> str | None:
    identifiers = {normalize_number(match[0].translate(_DASHES)) for match in _STANDARD.finditer(text)
                   if any(c.isdigit() for c in match[0])}
    return next(iter(identifiers)) if len(identifiers) == 1 else None


SUPPLIED = re.compile(r"(?:根据|仅按|解读|摘要|总结|改写|翻译|润色|解释)(?:以下|下[面列述]|给定|题中|这[些份段条篇则组]|(?:我|已)提供)|(?:是|指|表示)什么[？?。]*$|什么是")
_LOCAL_SOURCES_ONLY = re.compile(
    r"(?:不要|不用|不得|禁止|不必|无需|不允许)\s*(?:联网|上网|使用(?:公开网页|外部来源))|"
    r"(?<!不)(?:只|仅)(?:限|用|查|能|依赖|使用|查询|检索|依据)*\s*(?:本地|知识库)|"
    r"\b(?:offline only|local sources only|do not (?:browse|search the web))\b", re.I)
_NEXT_REQUEST = r"(?:另外|另行|其次|以及|然后|再[请让]?|并请|也请|还请|同时请|第[二三四五六七八九十\d]+(?:件|项|个目标))"
_LIST_ITEM = re.compile(r"(?:^|(?<=[\s。；;：:]))(?:[-*•]\s+|(?:\d+|[一二三四五六七八九十]+)[、.)）](?!\d)\s*|[（(](?:\d+|[一二三四五六七八九十]+)[）)]\s*)", re.M)
_BOUNDARY = re.compile(r"[;；\n]+|[。！？!?，,]\s*(?=" + _NEXT_REQUEST + r")|\s+(?:and then|and also|then)\s+", re.I)
_QUALIFIER = re.compile(r"^(?:请)?(?:不要|不用|不得|不必|无需|仅限|仅供|只需|如果|若|除非|即使|以便)")
_ANSWER_CITATION = re.compile(
    r"(?:请\s*)?(?:(?:仅|只)(?:需|须)?(?:回答|答复)(?:这些|上述|以上)(?:问题|内容|事项)?\s*[，,]?\s*)?"
    r"(?:并|同时)?\s*(?:附上?|注明|标明|标注|给出?|提供)\s*(?:出处|来源|原文位置|来源链接)\s*[。！!]?"
)
_DELIVERY_MODIFIER = re.compile(
    r"(?:(?:并|也|还|同时|再|以及)\s*)?(?:请\s*)?(?:"
    r"(?:将\s*)?(?:结果|答案|答复|结论)?\s*(?:请|须)?\s*(?:用|以|(?:整理|输出|呈现|展示)(?:为|成))"
    r"\s*(?:表格|列表|要点|Markdown|JSON)"
    r"\s*(?:形式|格式)?\s*(?:呈现|展示|输出|作答|回答)?"
    r"|(?:附(?:上|带)?|注明|标明|标注)\s*(?:(?:官方|官网|发布方|发布机构|原文|来源|引用)\s*)*"
    r"(?:链接|网址|出处|来源|原文位置|页码)"
    r"|(?:please\s+)?(?:present|format)\s+(?:the\s+)?(?:results?|answer)\s+(?:as|in)\s+(?:a\s+)?(?:table|list|JSON)"
    r"|(?:please\s+)?(?:cite|include|attach)\s+(?:the\s+)?(?:official\s+|original\s+)?(?:source\s+)?(?:link|URL|citations?))"
    r"\s*[。.!！]?", re.I)
_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|《[^》]*》|"[^"\n]*"')
_LEAD_ONLY = re.compile(r"(?:^|[，,。；;\n])\s*(?:(?:以下|下面|后面)(?:内容|信息|材料)?(?:只|仅)?(?:留在|保留在|供|给)"
                        r"(?:主会话|主智能体)|(?:仅供|只供)(?:主会话|主智能体)(?:使用|查看)?|"
                        r"(?:keep (?:the )?following (?:in|for) (?:the )?(?:lead|parent)(?: chat)?|(?:lead|parent)[ -]only))\s*[:：]", re.I)
_ENUMERATION = re.compile(
    r"(?:(?:请你|请)?(?:分别|逐项|帮我)?(?:完成|处理|回答|做|交付)(?:以下|下面|下列|这)?"
    r"(?:(?P<zh>[两一二三四五六七八九十\d]+)[个项件](?:独立)?(?:事项|事情|任务|问题|请求|成果|目标|事)?|(?:各项|各个)?(?:任务|问题|事项))"
    r"|(?:please\s+)?(?:complete|answer|perform|address)\s+(?:(?:the|these|following|each of the)\s+)*"
    r"(?:(?P<en>\d+|both|two|three|four|five|six|seven|eight|nine|ten)\s+)?(?:independent\s+)?(?:tasks|questions|requests|deliverables))", re.I)
_POINT_LIST_INTRO = re.compile(r"^\s*(?:请你|请)?\s*(?:(?:完成|处理|回答|核对)\s*)?"
                              r"(?:以下|下面|下列)\s*[两一二三四五六七八九十\d]*\s*点\s*[：:]\s*")
_LEADING_GREETING = re.compile(r"^\s*(?:你好|您好|大家好|早上好|上午好|中午好|下午好|晚上好)\s*[，,。！!\n]+\s*")


def leading_greeting(text):
    """Recognize an isolated salutation before a request, without editing the authored text."""
    match = _LEADING_GREETING.match(text)
    return match[0] if match and text[match.end():].strip() else ""


_FORMAL_DRAFT = re.compile(
    r"^\s*(?:(?:请你|请|麻烦|帮我|能否|可以)\s*){0,2}(?:为[^，,。；;?？]{0,24})?"
    r"(?:编写|撰写|起草|拟定|草拟|写|生成|给我一份)\s*(?P<description>[^，,。；;?？]{0,42})"
    r"(?P<kind>通知|公告|报告|方案|公文|邮件|信函|函件)"
)
_SHORT_EXPLANATION = re.compile(r"[一两二三几\d]+(?:句(?:话)?|段(?:话|文字)?|行字)\s*"
                                r"(?:来|简要|简单|通俗地)*(?:解释|解读|说明|阐释|概括|总结|回答)")


def formal_draft_request(text):
    match = _FORMAL_DRAFT.match(text.removeprefix(leading_greeting(text)))
    if match and _SHORT_EXPLANATION.match(match["description"].lstrip()) and not match["description"].endswith("的正式"):
        return None
    return match


def _lead_only_boundary(text):
    masked = _QUOTED.sub(lambda m: "字" * len(m[0]), text)
    return _LEAD_ONLY.search(masked)


def worker_scope(text):
    boundary = _lead_only_boundary(text)
    return text[:boundary.start()].strip() if boundary else text


def local_sources_only(text):
    return bool(_LOCAL_SOURCES_ONLY.search(_QUOTED.sub("", worker_scope(text))))


_LOOKUP_MISS_ONLY = re.compile(
    r"(?:^|[。；;，,\n])\s*(?:如果|若|如)\s*(?:未|没有|没)(?:能)?(?:收录|查到|找到|检索到|命中)"
    r"[^。；;，,\n]*[，,]\s*(?:就|则|请)?\s*(?:只|仅)(?:需|要)?\s*(?:说明|报告|回答|回复|说)"
    r"\s*(?:本轮|本次)?\s*(?:未|没有|没)(?:查到|找到|检索到|命中)(?=$|[。；;，,！!\n])"
)


def lookup_miss_only(goal):
    """Honor an authored fallback without deriving it from the worker's answer."""
    scope = "\n".join((worker_scope(goal.text), *goal.worker_context))
    return bool(_LOOKUP_MISS_ONLY.search(_QUOTED.sub("", scope)))


def _ordinal_number(value):
    if value.isdecimal():
        return int(value) if len(value) < 4 else 1000
    digits = ("零", "一", "二", "三", "四", "五", "六", "七", "八", "九")
    tens, separator, units = value.replace("两", "二").partition("十")
    if separator and (not tens or tens in digits) and (not units or units in digits):
        return (digits.index(tens) if tens else 1) * 10 + (digits.index(units) if units else 0)
    return digits.index(tens) if not separator and tens in digits else 0


def _outer_list_items(question):
    """Keep indented materials and continuations with their parent deliverable."""
    markers = []
    for match in re.finditer(r"(?m)^([^\S\n]*)(?=\S)", question):
        marker = _LIST_ITEM.match(question, match.end())
        if marker:
            markers.append((len(match[1].expandtabs()), match.start(), marker.end()))
    if not markers:
        return []
    outer = min(row[0] for row in markers)
    starts = [(start, end) for indent, start, end in markers if indent == outer]
    return [question[end:following].strip() for (_, end), (following, _) in zip(starts, [*starts[1:], (len(question), 0)])]


def _referenced_goal_count(question):
    """Honor an explicit count referring back to one coordinated fact request.

    This is an arity check, not semantic segmentation. Ambiguous counts, material
    quantities and other request clauses remain with the normal route classifier.
    """
    visible = _QUOTED.sub(" ", question)
    visible = re.sub(r"```[\s\S]*?```|`[^`]*`|‘[^’]*’|'[^'\n]*'", " ", visible)
    outside, depth = [], 0
    for char in visible:
        if char in "（(":
            depth += 1
        elif char in "）)":
            depth = max(0, depth - 1)
        elif not depth:
            outside.append(char)
    visible = "".join(outside)
    clauses = [part.strip() for part in re.split(r"[。；;！？!?\n]+", visible) if part.strip()]
    if len(clauses) < 2:
        return 0
    request = re.fullmatch(r"(?:请你|请)?(?P<separate>分别|逐项)?(?:核实|核对|确认|查明|查证|验证|回答)(?P<facts>.+)", clauses[0])
    if not request or not re.search(r"\S\s*(?:和|与|及|、|以及)\s*\S", request["facts"]):
        return 0
    number = r"(?P<number>[两一二三四五六七八九十\d]+)"
    counts = set()
    for clause in clauses[1:]:
        match = re.fullmatch(r"(?:请)?(?:只|仅)?(?:需|要)?(?:核实|核对|确认|查明|查证|验证|回答)"
                             + r"(?:这|上述|以上|前述)" + number + r"[项个](?:独立)?(?:事实|问题|目标)(?:即可)?", clause)
        if not match and request["separate"]:
            match = re.fullmatch(r"(?:这|上述|以上|前述)?" + number + r"项(?:都|均|各自)(?:要|需)?"
                                 + r"(?:附(?:上)?|给出|提供|注明|标明|标注|保留|使用).+", clause)
        if not match:
            return 0
        counts.add(_ordinal_number(match["number"]))
    return counts.pop() if len(counts) == 1 else 0


def declared_goal_count(question, *, explicit_only=False, include_references=False):
    header = re.split(r"[。.!?！？：:；;\n]", question, maxsplit=1)[0].strip()
    match = _ENUMERATION.fullmatch(header)
    if not match:
        return _referenced_goal_count(question) if include_references else 0
    number = (match["zh"] or match["en"] or "").casefold().replace("两", "二")
    if match["en"] and not number.isdecimal():
        return 2 if number == "both" else ("two", "three", "four", "five", "six", "seven", "eight", "nine", "ten").index(number) + 2
    if number:
        return _ordinal_number(number)
    return 0 if explicit_only else len(_outer_list_items(question)) or len(_LIST_ITEM.findall(question))


@dataclass(frozen=True)
class UserGoal:
    id: str
    text: str
    need: str = "unclassified"
    reason: str = ""
    clarification_inputs: tuple[int, ...] = ()
    source_context: str = ""
    output: GoalOutput | None = None
    operation: GoalOperation | None = None
    required_rows: tuple[str, ...] = ()
    context: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    worker_context: tuple[str, ...] = ()
    registered_specimen_scope: bool = False
    delivery_requirements: tuple[tuple[str, str], ...] = ()
    execution_methods: tuple[str, ...] = ()
    outcome_basis: str = ""
    input_refs: tuple[str, ...] = ()
    delivery_target: dict | None = None
    work_order: Literal["separate", "final"] | None = None

    @property
    def web(self):
        return self.need == "public_source"

    @property
    def direct(self):
        return self.need == "self_contained"

    @property
    def gap(self):
        if self.need == "unavailable" and self.reason:
            return f"{self.text}：{self.reason}"
        return f"{self.text}：本轮尚未取得该项目标的可核验结果。"


class DeliveryRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["source", "citation", "output"]
    text: str = Field(min_length=1, max_length=12000)


class DeliveryTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    kind: Literal["message", "conversation_file"] = "message"
    filename: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def validate_destination(self):
        if self.kind == "message" and self.filename is not None:
            raise ValueError("A message delivery has no filename")
        if self.filename is not None:
            from app.ndt.conversation_files import _filename
            _filename(self.filename)
        return self


class _OutcomeRoute(BaseModel):
    """A user's requested outcome and the source of facts needed to fulfill it."""
    model_config = ConfigDict(extra="forbid", strict=True)
    outcome_basis: str = Field(default="", max_length=1200)
    task: str = Field(min_length=1, max_length=12000, description="原始用户问题中的连续原文，包含本目标，不得自行扩充。")
    need: Literal["self_contained", "provided_material", "public_source", "project", "standard", "expert", "unavailable"] | None = Field(default=None,
        description="题中材料或稳定常识；本次已绑定附件provided_material；外部公开事实；项目业务服务；授权标准原文；专业判断。文件目的地与来源分开填写。")
    input_refs: list[Annotated[str, Field(min_length=1, max_length=160)]] = Field(default_factory=list, max_length=16,
        description="本成果必须使用的服务端输入目录引用。只选目录已有的input_ref；输入材料本身不另拆成果。")
    delivery_target: DeliveryTarget | None = Field(default=None,
        description="普通answer的交付位置：message或conversation_file；文件名仅在有指定名称时填写。文件交付仍由子工具实际写入，不能用保存声明代替。")
    reason: str = Field(default="", max_length=1200, description="可说明所需能力；unavailable 必须说明缺少哪项输入、访问权或可执行能力。")
    clarification_inputs: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list,
        description="本目标使用的澄清回复序号，从 1 起，按实际回复先后计数。多目标时指明每份补充的归属。")
    source_context: str = Field(default="", max_length=12000,
        description="可选；仅当当前 task 缺少所指主体或来源时，摘录前一个公开目标中最短的主体原文。当前 task 已写明主体时必须留空，不重复补充。不得拼接前后目标、复制整个请求或引用仅供主会话的材料。")
    output: GoalOutput | None = Field(default=None,
        description="普通文本、通知、题内计算和排表都用 answer；analysis 是需要数据工具的分析成果，plan/report 是业务方案或报告。")
    operation: GoalOperation | None = Field(
        default=None, description="answer 的查阅用 read，题内写作、改写、排表用 compose，题内计算用 compute。"
                                  "使用 operation=plan 运行多节点计划并返回执行结果，用 answer/execute_plan。"
                                  "业务方案或报告仅生成正文用 preview，明确另存或新建用 create，明确改原稿用 update。")
    analysis_from_conversation: bool = Field(default=False,
        description="用户要求使用本会话刚才分析或解读的结果，或明确使用本会话当前分析数据起草报告时填 true。明确改用其他来源或仅问报告格式时填 false。")
    inspection_path: Literal["published_result", "project_data", "analyze_originals", "full_inspection"] | None = Field(
        default=None, description="单一报告目标的来源路径。复用已发布结果、按项目数据自动核对是否需要分析、明确要求分析原件、明确要求从标准到报告。普通起草预览留空。")
    source_plan_version_id: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{32}$", description="只在用户原话明确给出已有方案的完整版本 ID 时照录。")
    required_rows: list[Annotated[str, Field(min_length=1, max_length=128)]] = Field(
        default_factory=list, max_length=100, description="用户要求进入方案或报告表格的各试件或测点标识，照录用户给出的值。")
    context: list[Annotated[str, Field(min_length=1, max_length=12000)]] = Field(
        default_factory=list, max_length=24, description="本目标依赖的输入和约束，逐段照录用户原文中 task 以外的内容。")
    depends_on: list[Annotated[int, Field(ge=1)]] = Field(
        default_factory=list, max_length=31, description="本目标必须先取得的其他交付，使用 routes 中从 1 开始的位置。")
    work_order: Literal["separate", "final"] | None = Field(default=None,
        description="用户明确分工时，每个岗位各建一个 separate 目标，唯一负责对用户汇总交付的岗位填 final。普通任务留空。")

    @model_validator(mode="before")
    @classmethod
    def discard_legacy_answer(cls, value):
        # Legacy route answers are never delivery evidence.
        return {k: v for k, v in value.items() if k != "answer"} if isinstance(value, dict) else value


class RouteGoal(_OutcomeRoute):
    """Normalized contract; the default preserves saved pre-role goals."""
    role: RouteRole = "outcome"
    for_goals: list[Annotated[int, Field(ge=1)]] = Field(default_factory=list, max_length=32)
    delivery_requirements: list[DeliveryRequirement] = Field(default_factory=list, max_length=24)
    execution_methods: list[Annotated[str, Field(min_length=1, max_length=12000)]] = Field(default_factory=list, max_length=24)


class CurrentRouteGoal(_OutcomeRoute):
    @model_validator(mode="before")
    @classmethod
    def discard_unused_nulls(cls, value):
        # Keep declared fields and all nonempty extra metadata subject to validation.
        if isinstance(value, dict):
            return {key: val for key, val in value.items() if key in cls.model_fields or val not in (None, "")}
        return value

    outcome_basis: str = Field(min_length=1, max_length=1200, pattern=r"\S",
        description="说明用户要求完成的独立问题、岗位工作或实质成果。去掉已知事实、执行限制、查法、出处和格式后仍须有明确请求。不可将用户的已知陈述改写为问题。本说明不替代 task 原文，不授予权限。")
    role: Literal["outcome"] = Field(description="独立事实问题或成果；去掉来源、引用和呈现方式要求后仍有独立要核实的事实或要交付的产物。")
    task: str = Field(min_length=1, max_length=12000,
        description="逐字复制用户原文中一段连续的独立结果，不改写词序、连接词或标点，不把不相邻片段拼接成新句。单独提出的来源、引用、呈现要求或查法作为带 for_goals 的要求项。")
    context: list[Annotated[str, Field(min_length=1, max_length=12000)]] = Field(default_factory=list, max_length=24,
        description="本结果用到的已知事实、输入材料、背景、访问条件或指代说明，照录 task 以外的原文。已作为要求项的片段不得在此重复。")


class RouteModifier(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    role: Literal["source_requirement", "citation_requirement", "output_requirement", "execution_method"] = Field(
        description="限定已有结果的来源、引用、呈现形式或查找方法；本项自身没有独立待回答的事实或待制作的成果。")
    task: str = Field(min_length=1, max_length=12000, description="用户原文中的来源/引用/输出要求或查法，与 outcome 的 task 不重叠。")
    for_goals: list[Annotated[int, Field(ge=1)]] = Field(min_length=1, max_length=32,
        description="所属 outcome 在 routes 中从 1 开始的位置；可属于多个结果，不得指向其他要求。")
    # A modifier's classification rationale is never an outcome or an instruction.
    reason: str = Field(default="", max_length=1200, validation_alias=AliasChoices("reason", "outcome_basis"),
                        description="可选分类说明，不授予能力或操作权限。")


CurrentRoute = Annotated[CurrentRouteGoal | RouteModifier, Field(discriminator="role")]


_PROHIBITED_OPERATION = (r"(?:联网|检索|保存|新建|创建|修改|更新|提交|发送|发布|删除|"
                         r"(?:启动|执行|运行|进行)分析|填(?:写)?估计值)")
_EXECUTION_PROHIBITION = re.compile(
    rf"\s*(?:不要|不得|禁止|不)\s*{_PROHIBITED_OPERATION}"
    rf"(?:\s*(?:、|，|,|或|及|和|并)\s*(?:不要|不得|禁止|不)?\s*{_PROHIBITED_OPERATION})*"
    r"\s*(?:(?:任何|项目|当前项目的)?(?:内容|数据|资料|成果|文件|文稿|结果))?\s*[。！!]?")


def operation_prohibition(text):
    return bool(_EXECUTION_PROHIBITION.fullmatch(text))


_ACCESS_LIMIT = re.compile(
    r"(?!.*(?:请|如何|怎样|怎么|能否|可否|是否|为何|为什么|申请|确认|检查|判断|说明|提供|给出|建议|吗|呢))"
    r"(?:本次|本轮|当前|现有|该)(?:运行|测试|工作|本地|远程|用户)?(?:环境|设备|账号|账户|系统|平台|会话)"
    r"(?:已经|已|暂时|尚|仍)?(?:断开|关闭|禁用|缺少|无(?!法)|没有|未开通|未配置|不具备)"
    r"[\w -]{0,20}(?:权限|访问|许可|授权|连接|网络|功能|能力|插件|组件|接口|驱动|[A-Za-z]{2,12})")


def _access_limit(route, question):
    """Only a complete, declarative access condition can modify another request."""
    if (route.need not in {"self_contained", "project"} or (route.output, route.operation) != ("answer", "read")
            or route.input_refs or route.work_order or route.delivery_target):
        return False
    clause = route.task.strip().rstrip("。；;")
    return bool(_ACCESS_LIMIT.fullmatch(clause) and
                any(part.strip() == clause for part in re.split(r"[。；;\n]", question)))


_REQUEST_PURPOSE = re.compile(r"^\s*(为(?:了|便于|方便)[^，,。！？；;\n]{2,140})[，,]\s*(?=请\S)")
_PLAN_EXECUTION_COMMAND = re.compile(
    r"(?:^|[，,。；;\n])\s*(?:请(?:你)?\s*)?(?:在(?:本|当前)(?:项目|工程)(?:中|内)?\s*)?"
    r"(?:使用|用|调用|通过)\s*(?:现有(?:的)?\s*)?`?ndt_action`?\s+`?operation\s*=\s*plan`?"
    r"(?:\s*在(?:本|当前)(?:项目|工程)(?:中|内)?)?\s*(?:运行|执行|启动)[^。；;\n！？!?]{1,60}(?:计划|任务图)",
    re.I,
)
_PLAN_REQUEST_PURPOSE = re.compile(
    r"^\s*((?:为(?:了|便于|方便)?|(?:本轮|此次|这次)(?:只是|仅是|仅用于))[^，,。！？；;\n]{2,140})[，,。]\s*")
_PLAN_ADDITIONAL_REQUEST = re.compile(
    r"(?:^|[。！？!?，,；;\n])\s*(?:另请|此外(?:还)?请|另外(?:还)?请|另有一项|and separately\b)", re.I)


def _single_execution_plan(goals, authored):
    """Keep one explicit plan and the classified steps of its DAG in one user goal."""
    roots = [goal for goal in goals if _PLAN_EXECUTION_COMMAND.search(goal.text)]
    if len(roots) != 1 or _PLAN_ADDITIONAL_REQUEST.search(authored) or len(authored) > 12000:
        return goals
    root, = roots
    if root.depends_on or any(goal.need == "unavailable" for goal in goals):
        return goals
    resolved = {root.id}
    while ready := {goal.id for goal in goals if goal.id not in resolved and goal.operation == "execute_plan"
                    and goal.depends_on and set(goal.depends_on) <= resolved}:
        resolved.update(ready)
    if len(resolved) != len(goals):
        return goals
    return (replace(root, id="g1", text=authored, need="project", output="answer", operation="execute_plan",
                    context=(), worker_context=(), delivery_requirements=(), execution_methods=()),)


_COUNTED_OUTCOME_INTRO = re.compile(
    r"(?:^|(?<=[，,。；;\n]))\s*(?:请你|请)?\s*(?:分别|逐项)\s*(?:核实|核对|查证|查明|验证|确认|回答)"
    r"\s*(?:以下|下列|下面)?\s*(?P<count>[两一二三四五六七八九十\d]+)\s*项(?:事实|问题|结果)?\s*[：:]\s*")
_SOURCE_LOOKUP_INTRO = re.compile(
    r"(?P<source>(?:请你|请)?\s*(?P<bare>(?:只|仅)?\s*(?:使用|用|通过|从|在|依据|根据)"
    r"[^，,。！？；;：:\n]{1,100}?))(?P<verb>核实|核对|查证|查明|验证|确认)")
_OFFICIAL_DETAIL_SOURCE = re.compile(r"(?:官方(?:标准)?|官网)\s*的?\s*详情页")
_PRIVATE_KNOWLEDGE_SCOPE = (
    r"(?:只|仅)\s*(?:查(?:阅)?|检索|查找|读取|访问|从|用|使用)\s*"
    r"(?:(?:我(?:自己|本人)?|本人|本账号|当前账号)的)?\s*(?:私人|个人|私有)(?:知识库|文档库)"
)
_PRIVATE_NAMED_SOURCE = re.compile(
    rf"(?P<scope>{_PRIVATE_KNOWLEDGE_SCOPE})\s*[，,]\s*(?:请)?\s*(?:打开|查阅|读取|访问|查找)"
    r"\s*(?:《[^》\n]+》|“[^”\n]+”|「[^」\n]+」)\s*[。.!！]?"
)
_COORDINATED_DOCUMENT_FIELD = re.compile(
    r"\s*[,，]?\s*(?:以及|并报告|和|与|及|、)\s*(?:其|该(?:文档|资料)的)?\s*"
    r"(?:首|起始|开头|末|最后|尾|结尾|第[一二三四五六七八九十\d]+)(?:段|句|行|节|页|章)[^。！？\n]+[。！？]?"
)
_VERIFICATION_PURPOSE_TAIL = re.compile(
    r"(?:^|(?<=[。.!?！？；;\n]))\s*(?P<frame>(?:这是|此为|本次为|本轮为)\s*(?:一次|一项)?\s*"
    r"(?:(?:软件|系统|应用|功能|工具|接口|流程|端到端|集成|回归|联调)\s*)+(?:测试|验证|演练|验收)\s*[。！？!?]?)\s*$"
)


def explicit_official_catalog_lookup(text):
    opening = re.split(r"[。！？；;\n]", worker_scope(text.removeprefix(leading_greeting(text))), maxsplit=1)[0]
    source = _SOURCE_LOOKUP_INTRO.match(opening)
    return bool(source and _OFFICIAL_DETAIL_SOURCE.search(source["source"]) and standard_catalog_fields(opening))


def _counted_outcome_list(question):
    visible = re.sub(r"```[\s\S]*?```|`[^`]*`|‘[^’]*’|'[^'\n]*'", lambda m: "字" * len(m[0]), question)
    visible = _QUOTED.sub(lambda m: "字" * len(m[0]), visible)
    chars, depth = list(visible), 0
    for index, char in enumerate(visible):
        if char in "（(" and (depth or not _LIST_ITEM.match(visible, index)):
            depth += 1
        if depth:
            chars[index] = "字"
            if char in "）)":
                depth -= 1
    visible = "".join(chars)
    intro = _COUNTED_OUTCOME_INTRO.search(visible)
    if not intro or not _LIST_ITEM.match(visible, intro.end()):
        return None, ()
    count = _ordinal_number(intro["count"])
    markers = list(_LIST_ITEM.finditer(visible, intro.end()))
    ordinals = [re.search(r"[两一二三四五六七八九十\d]+", marker[0]) for marker in markers]
    if len(markers) != count or not all(number and _ordinal_number(number[0]) == index
                                        for index, number in enumerate(ordinals, 1)):
        return None, ()
    return intro, tuple(zip([intro.start(), *(marker.start() for marker in markers[1:])],
                            [marker.end() for marker in markers],
                            [*(marker.start() for marker in markers[1:]), len(question)], strict=True))


def _normalize_purpose(request_text, routes, purpose):
    """Split a verified introductory purpose from excerpts that cross its comma."""
    frame = purpose[1]

    def after_frame(excerpt):
        if excerpt in request_text[purpose.end():]:
            return excerpt
        start = request_text.find(excerpt)
        if 0 <= start < purpose.end():
            return excerpt[purpose.end() - start:].lstrip()
        return excerpt

    owners = {index for index, route in enumerate(routes) if any(after_frame(text) != text for text in (route.task, *route.context))}
    if not owners:
        positions = [request_text.find(route.task) for route in routes]
        owners.add(min(range(len(routes)), key=lambda index: positions[index] if positions[index] >= 0 else len(request_text)))
    result = []
    for index, route in enumerate(routes):
        task = after_frame(route.task)
        if not task:
            raise ValueError("The introductory purpose supports an outcome and cannot be a separate one")
        context = [frame] if index in owners else []
        context.extend(fragment for text in route.context if (fragment := after_frame(text)))
        requirements = [item.model_copy(update={"text": fragment}) for item in route.delivery_requirements
                        if (fragment := after_frame(item.text))]
        methods = [fragment for text in route.execution_methods if (fragment := after_frame(text))]
        result.append(route.model_copy(update={"task": task, "context": list(dict.fromkeys(context)),
                                               "delivery_requirements": requirements, "execution_methods": methods}))
    return result


def _normalize_source_lookup_prefix(body, routes):
    """Recover a typed source prefix shared with an outcome's initial read verb."""
    source = _SOURCE_LOOKUP_INTRO.match(body)
    if not source:
        return routes, set()
    anchored = [route for route in routes if any(body.startswith(route.task, start)
                for start in (0, source.start("bare"), source.start("verb"))) and route.need == "public_source"]
    forms = {body[start:end].rstrip(): body[start:source.start("verb")].rstrip()
             for start in (0, source.start("bare")) for end in (source.start("verb"), source.end())}
    aliases = {item.text: forms[item.text] for route in anchored for item in route.delivery_requirements
               if item.kind == "source" and item.text in forms}
    routes = [route.model_copy(update={"context": [aliases.get(text, text) for text in route.context],
        "delivery_requirements": [item.model_copy(update={"text": aliases[item.text]})
            if item.kind == "source" and item.text in aliases else item for item in route.delivery_requirements]})
        for route in routes]
    return routes, set(aliases.values())


def _coordinated_catalog_identifier(question, preceding, field, preceding_source):
    start = question.find(preceding)
    end = question.find(field)
    if (start < 0 or end < start + len(preceding)
            or not _COORDINATED_CATALOG_FIELD.fullmatch(question[start + len(preceding):end] + worker_scope(field))):
        return ""
    identifiers = {match[0] for match in _STANDARD.finditer(preceding_source) if any(char.isdigit() for char in match[0])}
    return next(iter(identifiers)) if len(identifiers) == 1 else ""


def _share_inline_catalog_source(question, routes, *, fresh):
    ordered = sorted(routes, key=lambda route: question.find(route.task))
    requirements, coordinated = {}, {}
    for preceding, field in zip(ordered, ordered[1:]):
        if preceding.need != "public_source" or field.need != "public_source":
            continue
        preceding_source = preceding.source_context or coordinated.get(preceding.task) or worker_scope(preceding.task)
        record = _coordinated_catalog_identifier(question, preceding.task, field.task, preceding_source)
        requested = field.source_context.strip()
        if not record or requested and requested != record or not (fresh or requested):
            continue
        coordinated[field.task] = record
        lookup = _SOURCE_LOOKUP_INTRO.match(worker_scope(preceding.task))
        source = requirements.get(preceding.task) or (lookup["source"].rstrip() if lookup else "")
        if _OFFICIAL_DETAIL_SOURCE.search(source):
            requirements[preceding.task] = requirements[field.task] = source
    scoped = [route.model_copy(update={"delivery_requirements": [*route.delivery_requirements,
                  DeliveryRequirement(kind="source", text=source)]})
              if (source := requirements.get(route.task)) and not any(
                  item.kind == "source" and _OFFICIAL_DETAIL_SOURCE.search(item.text) for item in route.delivery_requirements)
              else route for route in routes]
    return scoped, set(requirements.values())


def _align_private_read_context(question, routes):
    """Bind shared private document constraints and credit overlapping typed annotations once."""
    private_scope = re.compile(_PRIVATE_KNOWLEDGE_SCOPE)
    excerpts = {route.task: (route.task, *route.context, *(item.text for item in route.delivery_requirements), *route.execution_methods)
                for route in routes}
    private_reads = {route.task for route in routes if route.need == "project" and route.operation in {None, "read"}
                     and any(private_scope.search(worker_scope(text)) for text in excerpts[route.task])}
    if not private_reads:
        return routes, set()

    def source_requirements(route):
        return {item.text for item in route.delivery_requirements if item.kind == "source" and private_scope.fullmatch(item.text)}

    contexts = {route.task: list(route.context) for route in routes}
    annotations = set()
    ordered = sorted(routes, key=lambda route: question.find(route.task))
    for route in ordered:
        if route.task not in private_reads:
            continue
        annotations.update(method for method in route.execution_methods if any(
            context != method and (context.rstrip("。.!！?？") == method
                or method.endswith(("。", "!", "！", ".", "?", "？")) and local_sources_only(method)
                and context.startswith(method) and sum(method in spans for spans in excerpts.values()) == 1)
            for context in route.context))
        annotations.update(match["scope"] for context in route.context if (match := _PRIVATE_NAMED_SOURCE.fullmatch(context))
                           and match["scope"] in source_requirements(route))
        annotations.update(item.text for item in route.delivery_requirements if item.kind == "source"
                           and item.text.endswith(("。", "!", "！", ".", "?", "？")) and local_sources_only(item.text)
                           and any(context.startswith(item.text) for context in route.context))
    for preceding, following in zip(ordered, ordered[1:]):
        if (preceding.task not in private_reads or following.need != "project"
                or following.operation not in {None, "read"} or following.output not in {None, "answer"}):
            continue
        start, end = question.find(preceding.task), question.find(following.task)
        if (start < 0 or end < start + len(preceding.task)
                or not _COORDINATED_DOCUMENT_FIELD.fullmatch(question[start + len(preceding.task):end] + following.task)):
            continue
        shared = source_requirements(preceding) & source_requirements(following)
        named = {text for text in contexts[preceding.task] if (match := _PRIVATE_NAMED_SOURCE.fullmatch(text))
                 and match["scope"] in shared}
        if heading := _PRIVATE_NAMED_SOURCE.match(worker_scope(preceding.task)):
            named.add(heading[0])
        own = {match[0] for text in (following.task, *contexts[following.task])
               if (match := _PRIVATE_NAMED_SOURCE.match(worker_scope(text)))}
        if len(named) == 1 and not own - named:
            contexts[following.task].extend(named)
            annotations.update(text for text in named if text in preceding.task and text != preceding.task)
            private_reads.add(following.task)
    if (tail := _VERIFICATION_PURPOSE_TAIL.search(question)) and not any(
            tail["frame"] in text for fragments in excerpts.values() for text in fragments):
        first = next(route.task for route in ordered if route.task in private_reads)
        contexts[first].append(tail["frame"])
    return [route.model_copy(update={"context": list(dict.fromkeys(contexts[route.task]))}) for route in routes], annotations


def shared_private_document(goals):
    """A coordinated read may use one assignment while keeping every goal ID."""
    if not goals or any(goal.need != "project" or goal.operation not in {None, "read"}
                        or goal.output not in {None, "answer"} or goal.depends_on for goal in goals):
        return False
    sources = [{match[0] for text in (worker_scope(goal.text), *goal.worker_context)
                if (match := _PRIVATE_NAMED_SOURCE.match(text))} for goal in goals]
    return len(sources[0]) == 1 and all(source == sources[0] for source in sources)


def _fold_shared_presentation(routes, question):
    """Attach presentation and citation instructions to their declared owners."""
    outcomes = [(index, route) for index, route in enumerate(routes, 1) if route.role == "outcome"]
    if len(outcomes) >= 2 and all(route.output in {None, "answer"}
            and (not route.delivery_target or route.delivery_target.kind == "message") for _, route in outcomes):
        index, last = max(outcomes, key=lambda item: question.find(item[1].task))
        clauses = list(_TABLE_CLAUSE.finditer(_QUOTED.sub(lambda match: "字" * len(match[0]), last.task)))
        for position, clause in enumerate(clauses[1:], 1):
            table = _COMMON_TABLE.fullmatch(clause[0].strip())
            if (not table or table["rows"] is not None and _ordinal_number(table["rows"]) != len(outcomes)
                    or any(not (_DELIVERY_MODIFIER.fullmatch(part[0].strip()) or _TABLE_ROW_CITATION.fullmatch(part[0].strip()))
                           for part in clauses[position + 1:])):
                continue
            # Only a trailing presentation instruction changes ownership; real
            # work, quoted material and saved goal IDs retain their original scope.
            routes = list(routes)
            routes[index - 1] = last.model_copy(update={"task": last.task[:clause.start()].rstrip(" ，,。！？!?；;\n")})
            routes.append(RouteModifier(role="output_requirement", task=last.task[clause.start():],
                                        for_goals=[owner for owner, _ in outcomes]))
            break
    for index, route in enumerate(routes, 1):
        if (not isinstance(route, CurrentRouteGoal) or route.output != "answer"
                or route.delivery_target and route.delivery_target.kind != "message"
                or route.input_refs or route.clarification_inputs or route.source_context or route.context
                or route.required_rows or route.inspection_path or route.analysis_from_conversation or route.source_plan_version_id):
            continue
        owners = set(route.depends_on)
        siblings = {pos: item for pos, item in enumerate(routes, 1) if pos != index and item.role == "outcome"}
        if owners != siblings.keys():
            continue
        if any(item.output not in {None, "answer"} or item.delivery_target and item.delivery_target.kind != "message"
               for item in siblings.values()):
            continue
        if len(owners) == 1 and route.operation in {"read", "compose"} and _ANSWER_CITATION.fullmatch(route.task):
            owner = next(iter(siblings.values()))
            before, match, after = question.rpartition(route.task)
            if (route.need == owner.need == "public_source" and not (route.work_order or owner.work_order)
                    and not owner.depends_on and match and not after.strip("。！! \r\n")
                    and before.rstrip(" \t").endswith(("，", ",", "；", ";", "。", "\n"))
                    and not any(isinstance(item, RouteModifier) and index in item.for_goals for item in routes)):
                normalized = list(routes)
                normalized[index - 1] = RouteModifier(role="citation_requirement", task=route.task, for_goals=list(owners))
                return normalized
        if len(owners) < 2 or route.operation != "compose":
            continue
        clauses = [part[0].strip() for part in _TABLE_CLAUSE.finditer(route.task) if part[0].strip()]
        if not clauses or not (table := _COMMON_TABLE.fullmatch(clauses[0])):
            continue
        if (table["rows"] is not None and _ordinal_number(table["rows"]) != len(owners)
                or any(not (_DELIVERY_MODIFIER.fullmatch(clause) or _TABLE_ROW_CITATION.fullmatch(clause))
                       for clause in clauses[1:])):
            continue
        if any(index in item.depends_on for item in routes if isinstance(item, (CurrentRouteGoal, RouteGoal))):
            continue
        if any(index in item.for_goals and not owners <= set(item.for_goals)
               for item in routes if isinstance(item, RouteModifier)):
            continue
        normalized = list(routes)
        normalized[index - 1] = RouteModifier(role="output_requirement", task=route.task, for_goals=sorted(owners))
        for pos, item in enumerate(routes):
            if isinstance(item, RouteModifier) and index in item.for_goals:
                normalized[pos] = item.model_copy(update={"for_goals": [goal for goal in item.for_goals if goal != index]})
        return normalized
    return routes


def _outcome_routes(routes, question):
    # A standalone execution constraint modifies the sole actual outcome.
    # Keep the authored span and the ordinary coverage and dependency checks.
    constraints = {index for index, route in enumerate(routes, 1) if isinstance(route, CurrentRouteGoal)
                   and not (route.clarification_inputs or route.depends_on or route.required_rows
                            or route.source_context or route.analysis_from_conversation or route.inspection_path
                            or route.source_plan_version_id)
                   and (operation_prohibition(route.task) or _access_limit(route, question))}
    outcomes = [index for index, route in enumerate(routes, 1) if route.role == "outcome" and index not in constraints]
    if (constraints and len(outcomes) == 1
            and all(set(routes[index - 1].context) <= set(routes[outcomes[0] - 1].context) for index in constraints)):
        routes = [RouteModifier(role="execution_method", task=route.task, for_goals=outcomes) if index in constraints else route
                  for index, route in enumerate(routes, 1)]
    routes = [RouteGoal.model_validate(route.model_dump()) for route in routes]
    positions = {}
    for index, route in enumerate(routes, 1):
        if route.role == "outcome":
            positions[index] = len(positions) + 1
    if not positions:
        raise ValueError("Requirements and methods need an independent outcome")
    attached = {i: [] for i in positions}
    for route in routes:
        if route.role == "outcome":
            if route.for_goals or route.need is None:
                raise ValueError("An outcome needs its own capability and cannot be attached as a requirement")
            continue
        if not route.for_goals or not set(route.for_goals) <= positions.keys():
            raise ValueError("A requirement or method must refer to its outcome positions")
        if (route.need is not None or route.output or route.operation or route.depends_on or route.context
                or route.required_rows or route.clarification_inputs or route.source_context
                or route.delivery_requirements or route.execution_methods or route.inspection_path
                or route.analysis_from_conversation or route.source_plan_version_id or route.outcome_basis or route.work_order):
            raise ValueError("A requirement or method cannot carry an independent operation or nested assignment")
        for owner in set(route.for_goals):
            attached[owner].append(route)
    result = []
    for index, route in enumerate(routes, 1):
        if index not in positions:
            continue
        if not set(route.depends_on) <= positions.keys():
            raise ValueError("A dependency must refer to an outcome, not a requirement or method")
        requirements = [*route.delivery_requirements, *(DeliveryRequirement(kind=item.role.removesuffix("_requirement"), text=item.task)
                        for item in attached[index] if item.role != "execution_method")]
        methods = [*route.execution_methods, *(item.task for item in attached[index] if item.role == "execution_method")]
        if len({*route.context, *(item.text for item in requirements), *methods}) > 24:
            raise ValueError("Keep each outcome's supporting inputs within 24 spans")
        result.append(route.model_copy(update={"depends_on": [positions[i] for i in route.depends_on],
                                               "delivery_requirements": requirements, "execution_methods": methods}))
    return result


_SUPPLIED_NUMERIC_INPUT = re.compile(r"^[^。！？；;\n]{1,80}(?:如下|分别为)\s*[：:]")
_SUPPLIED_CALCULATION = re.compile(
    r"(?:^|(?<=[。！？!?；;\n]))\s*(?:请\s*)?(?:只|仅)(?:根据|依据|按|用)\s*"
    r"(?:这些|上述|以上|所给|给定|题中)(?:数字|数值|数据)\s*(?:比较|计算|核算|求出)[^。！？!?；;\n]+[。！？!?]?\s*$"
)
_NUMERIC_INPUT_REQUEST = re.compile(r"请|帮我|比较|对比|计算|核算|求出|回答|交付|给出|输出|报告|列出|说明|多少|什么|哪[个项场份组]")


def _fold_supplied_calculation(question, routes):
    """A numeric record is input when the author asks only for its comparison or calculation."""
    if (len(routes) < 2 or not _SUPPLIED_NUMERIC_INPUT.match(question) or _lead_only_boundary(question)
            or declared_goal_count(question, include_references=True)
            or not (calculation := _SUPPLIED_CALCULATION.search(question))):
        return routes
    inputs, result = routes[:-1], routes[-1]
    if (any((route.need, route.output, route.operation) != ("self_contained", "answer", "compute") for route in routes)
            or set(result.depends_on) != set(range(1, len(routes)))
            or calculation[0].strip(" 。！？!?\n\t") not in result.task
            or _NUMERIC_INPUT_REQUEST.search(_QUOTED.sub("", question[:calculation.start()]))):
        return routes
    given = question[:calculation.start()]
    if any(route.task not in given or not re.search(r"\d", route.task)
           or route.context or route.depends_on or route.required_rows or route.clarification_inputs
           or route.delivery_requirements or route.execution_methods or route.source_context
           or route.analysis_from_conversation or route.inspection_path or route.source_plan_version_id
           for route in inputs):
        return routes
    context = list(dict.fromkeys([*(route.task for route in inputs), *result.context]))
    if len({*context, *(item.text for item in result.delivery_requirements), *result.execution_methods}) > 24:
        return routes
    return [result.model_copy(update={"context": context, "depends_on": []})]


def _explicit_registered_specimen_scope(inputs):
    visible = _QUOTED.sub(" ", "\n".join(inputs))
    if _AGGREGATE_ONLY.search(visible) or _SCOPE_EXCEPTION.search(_REGISTERED_SCOPE.sub(" ", visible)):
        return False
    for part in re.split(r"[。！!?？；;\n]", visible):
        for match in _REGISTERED_SCOPE.finditer(part):
            prefix = re.split(r"[，,]", part[:match.start()])[-1]
            if _NEGATED_SCOPE.search(prefix) or _EXAMPLE_OR_CONDITION.search(prefix):
                continue
            if _SCOPE_PREFIX.search(prefix) or _SCOPE_SUFFIX.match(part[match.end():]) or match.group() == part.strip():
                return True
    return False


def _trim_shared_assignment_context(question, routes):
    """Keep the shared method, never a copy of all sibling assignments in each worker's context."""
    roots = [r for r in routes if not r.depends_on]
    if len(roots) < 2 or not roots[0].input_refs or any(
            r.need != "provided_material" or set(r.input_refs) != set(roots[0].input_refs) for r in roots):
        return routes
    shared = set.intersection(*(set(r.context) | set(r.execution_methods) for r in roots))
    for route in routes:
        if route.depends_on:
            shared.difference_update(route.context, route.execution_methods)
    separators = " \t\r\n，。；、！？,:;!?："
    for header in sorted(shared, key=len, reverse=True):
        match = _INDEPENDENT_WORKERS.match(header)
        if not match or _ordinal_number(next(value for value in match.groups() if value)) != len(roots):
            continue
        for block in shared:
            if block == header or block not in question or not block.startswith(header):
                continue
            tail = block[len(header):]
            for root in sorted(roots, key=lambda r: question.find(r.task)):
                tail = tail.lstrip(separators)
                if not tail.startswith(root.task):
                    break
                tail = tail[len(root.task):]
            else:
                if not tail.strip(separators):
                    # The duplicate may be in either annotation field. Preserve its
                    # role and the exact prefix already assigned to every owner.
                    return [r.model_copy(update={
                        key: [header if text == block else text for text in getattr(r, key)]
                        for key in ("context", "execution_methods")}) for r in routes]
    return routes


def _redundant_method_contexts(question, routes):
    """Cover a complete same-owner context/method once, without rewriting either."""
    contexts, methods = {}, {}
    reserved = {route.task for route in routes} | {item.text for route in routes for item in route.delivery_requirements}
    for index, route in enumerate(routes):
        for fragment in route.context:
            contexts.setdefault(fragment, set()).add(index)
        for fragment in route.execution_methods:
            methods.setdefault(fragment, set()).add(index)
    redundant = set()
    for context, owners in contexts.items():
        for method, assigned in methods.items():
            shorter, longer = sorted((context, method), key=len)
            if (owners == assigned and not {context, method} & reserved
                    and all(contexts.get(text, set()) | methods.get(text, set()) == owners for text in (context, method))
                    and shorter != longer and longer.startswith(shorter)
                    and not longer[len(shorter):].strip(" \t\r\n，。；、！？,:;!?：")
                    and context in question and method in question):
                redundant.add(shorter)
    return redundant


def _output_constraint_tail(question, route, span):
    """Credit only the new prohibition after a repeated presentation clause."""
    if (route.output != "answer" or not any(r.kind == "output" and r.text == span for r in route.delivery_requirements)
            or question.count(span) != 1 or question.count(route.task) != 1
            or span not in _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(question))):
        return None
    start = question.index(span) - question.index(route.task)
    if not 0 < start < len(route.task) or route.task[start - 1] not in "，,。；;：:\n" or route.task[-1] not in "。！？!?":
        return None
    tail = span[len(route.task) - start:]
    if operation_prohibition(tail) or re.fullmatch(r"\s*(?:不要|不得|禁止|不)写(?:入)?文件[。！!]?", tail):
        return tail


def _shared_answer_clause(question, span, owners, routes):
    """An explicitly shared method or output can be a whole clause inside one owner's task."""
    if (any(r.output != "answer" or span in r.context for r in owners)
            or not any(span in worker_scope(r.task) for r in owners)):
        return False
    kinds = {item.kind for r in owners for item in r.delivery_requirements if item.text == span}
    if any(span in r.execution_methods for r in owners):
        if kinds or any(r.need != "provided_material" for r in owners):
            return False
    elif kinds != {"output"}:
        return False
    elif len({r.need for r in owners}) == 1:
        if owners[0].need not in {"public_source", "provided_material"}:
            return False
    else:
        # A dependent writer may share the lookup's presentation, never its source permissions.
        sources = {i for i, r in enumerate(routes, 1) if r in owners and r.need == "public_source"}
        if not sources or any(r.need != "public_source" and not (
                r.need == "self_contained" and r.operation == "compose" and set(r.depends_on) == sources)
                for r in owners):
            return False
    before, _, after = question.partition(span)
    separators = "，。；！？,:;!?：\n"
    return (not any(char in separators for char in span[:-1]) and span not in after
            and span in _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(question))
            and (not before.strip() or before.rstrip(" \t\r")[-1] in separators)
            and (not after.strip() or span[-1] in separators or after.lstrip(" \t\r")[0] in separators))


def assess_request(question, routes, *, supplements=(), clarification_prompts=(), honor_registered_scope=True, coordination_version=None):
    """Bind the lead's semantic decision to the original turn before allowing execution."""
    def canonical(text):
        return re.sub(r"[\s，。；、！？,:;!?：]+", "", text).casefold()
    # Saved RouteGoal contracts keep their issued IDs. Only a fresh classification
    # may be corrected against newly recognized explicit referential counts.
    fresh_route = any(isinstance(route, CurrentRouteGoal) for route in routes)
    if fresh_route and coordination_version == 1 and len(routes) == 1 and routes[0].task == "@current_request":
        route = routes[0]
        if (route.need not in {"self_contained", "provided_material"} or route.output != "answer"
                or route.operation not in {"read", "compose", "compute"} or route.context or route.source_context
                or route.work_order or route.depends_on or _PLAN_EXECUTION_COMMAND.search(question)):
            raise ValueError("仅单个本地答复或文件成果可引用整份原请求。分工、依赖或外部取证须逐项目标摘录原文。")
        # Expand before source coverage, count, scope and input checks. Never save the alias.
        routes = [CurrentRouteGoal.model_validate({**route.model_dump(), "task": question})]
    greeting = leading_greeting(question)
    request_text = question.removeprefix(greeting) if fresh_route else question
    referenced_count = _referenced_goal_count(request_text) if fresh_route else 0
    if fresh_route and not declared_goal_count(request_text, explicit_only=True):
        routes = _fold_shared_presentation(routes, request_text)
    routes = _outcome_routes(routes, request_text if coordination_version == 1 else "")
    if coordination_version not in {None, 1} or isinstance(coordination_version, bool):
        raise ValueError("Unsupported task coordination version")
    if coordination_version is None and any(r.need == "provided_material" or r.input_refs or r.delivery_target for r in routes):
        raise ValueError("Input and delivery references require a server-issued task contract")
    authored = question.removeprefix(greeting)
    explicit_plan = bool(_PLAN_EXECUTION_COMMAND.search(authored))
    if fresh_route and not explicit_plan and coordination_version is None:
        routes = _fold_supplied_calculation(authored, routes)
    purpose = _REQUEST_PURPOSE.match(authored) or (_PLAN_REQUEST_PURPOSE.match(authored) if explicit_plan else None)
    source_prefixes = set()
    if purpose:
        if fresh_route:
            routes = _normalize_purpose(authored, routes, purpose)
        routes, source_prefixes = _normalize_source_lookup_prefix(authored[purpose.end():], routes)
    if referenced_count and len(routes) != referenced_count:
        raise ValueError(f"The user's coordinated fact request declares {referenced_count} outcomes; "
                         "keep each independently answerable fact as an outcome and attach shared requirements to all its outcomes")
    original = canonical(question)
    if supplements:
        # Clarification adds input to an existing goal. Only user-authored spans of
        # the original request can identify a new delivery in this turn.
        supplied = [canonical(USER_SUPPLEMENT + text) for text in supplements]
        scoped = []
        for route in routes:
            anchor = canonical(route.task)
            if anchor not in original and any(anchor in item for item in supplied):
                if any(r.depends_on for r in routes):
                    raise ValueError("A dependency must refer to a goal of the original request")
                continue
            task = route.task if anchor in original else route.task.partition(USER_SUPPLEMENT.strip())[0].strip()
            scoped.append(route.model_copy(update={"task": task}) if task != route.task else route)
        routes = scoped
    tasks = [canonical(r.task) for r in routes]
    if not tasks or len(tasks) != len(set(tasks)) or any(not task or task not in original for task in tasks):
        rejected = [index for index, task in enumerate(tasks, 1)
                    if not task or task not in original or tasks.count(task) > 1]
        raise ValueError("Each goal must have a distinct anchor in the user's request. "
                         f"Invalid task at outcome positions {rejected}。task 须逐字摘录一段连续原文，不改写、拼接或重复目标；"
                         "仅 public_source 的前文主体指代使用 source_context，已提供材料通过 input_refs 绑定。")
    declared = declared_goal_count(request_text)
    if declared and (outer := _outer_list_items(request_text)) and len(outer) == declared:
        if not declared_goal_count(request_text, explicit_only=True):
            # An unnumbered declaration can list typed requirements as well as
            # results. Discount only items entirely covered by owned modifiers;
            # ordinary result items keep the original anti-merge check.
            modifiers = sorted({canonical(text) for route in routes
                                for text in [*(r.text for r in route.delivery_requirements), *route.execution_methods]}, key=len, reverse=True)
            outcomes = []
            for item in outer:
                remaining_item = canonical(item)
                for modifier in modifiers:
                    remaining_item = remaining_item.replace(modifier, "", 1)
                if remaining_item:
                    outcomes.append(item)
            outer, declared = outcomes, len(outcomes)
        if len(routes) != len(outer) or any(sum(task in canonical(item) or canonical(item) in task for task in tasks) != 1
                                             for item in outer):
            raise ValueError("A separately requested outcome is missing or its supporting materials were split")
    if len(routes) < declared:
        raise ValueError("A separately requested outcome is missing from the routing decision")
    intro, items = _counted_outcome_list(question)
    if intro:
        matches = [tuple(route.task for route in routes if (position := question.find(route.task, start, end)) >= 0
                         and canonical(question[max(position, content):position + len(route.task)])) for start, content, end in items]
        if any(len(match) != 1 for match in matches) or {task for match in matches for task in match} != set(r.task for r in routes):
            if fresh_route:
                raise ValueError("Each explicitly numbered outcome needs its own task excerpt")
            intro = None
    routes, inline_sources = _share_inline_catalog_source(question, routes, fresh=fresh_route)
    routes, private_annotations = _align_private_read_context(question, routes)
    if fresh_route and coordination_version == 1:
        routes = _trim_shared_assignment_context(question, routes)
    # Cover the original text, including its constraints. A set of individually
    # valid excerpts is insufficient when one of the requested outcomes is missing.
    # Formatting and grammatical list separators carry no work of their own.
    remaining = question
    contexts = {route.task: list(dict.fromkeys([*route.context, *(r.text for r in route.delivery_requirements), *route.execution_methods]))
                for route in routes}
    contexts_to_cover = {fragment for fragments in contexts.values() for fragment in fragments}
    # Keep typed source and output requirements distinct. Normalizing an
    # introductory purpose can leave a redundant annotation within its owner.
    outcome_excerpts = {route.task for route in routes}
    # An explicitly owned output suffix can also constrain sibling answers.
    # Count its original span once while retaining every declared owner.
    redundant_outputs = {item.text for route in routes if route.output == "answer"
                         for item in route.delivery_requirements if item.kind == "output"
                         and route.task.rstrip("。！？.!?").endswith(item.text.rstrip("。！？.!?"))}
    embedded_citations = {item.text for route in routes for item in route.delivery_requirements if item.kind == "citation"
                          and (intro and route.task.endswith(item.text)
                               or route.task.rstrip("。！？.!?").endswith(item.text.rstrip("。！？.!?"))
                               and sum(item.text in owned for owned in contexts.values()) == 1)}
    contained_annotations = {fragment for route in routes for fragment in contexts[route.task]
                             if fragment not in outcome_excerpts and fragment in route.task
                              and (fragment in redundant_outputs or fragment in embedded_citations
                                   or fragment in source_prefixes or fragment in inline_sources
                                  or purpose and sum(fragment in owned for owned in contexts.values()) == 1)}
    contained_annotations.update(private_annotations - outcome_excerpts)
    if coordination_version == 1:
        # Ownership is independent of coverage. A worker can annotate part of
        # its own task, or refine a shared condition for the same set of owners.
        owners_by_span = {span: {task for task, items in contexts.items() if span in items}
                          for span in contexts_to_cover}
        for span, owners in owners_by_span.items():
            if span in outcome_excerpts or span not in question:
                continue
            if len(owners) == 1 and span in worker_scope(next(iter(owners))):
                contained_annotations.add(span)
            elif fresh_route and len(owners) > 1 and _shared_answer_clause(question, span, [r for r in routes if r.task in owners], routes):
                contained_annotations.add(span)
            elif any(span in longer and longer != span and owners == peers and longer in question
                     and canonical(longer) != canonical(span)
                     and re.search(r"(?:^|[，。；、！？,:;!?：\n])\s*" + re.escape(span), longer)
                     and span in _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(longer))
                     for longer, peers in owners_by_span.items()):
                contained_annotations.add(span)
        # Typed source annotations can be shared within one public lookup or
        # between fields bound to the same attachments. Never infer a new owner.
        for route in routes:
            if route.need == "public_source":
                kinds = {"source"}
            elif route.need == "provided_material" and route.input_refs:
                kinds = {"source", "citation"}
            else:
                continue
            typed = {item.text for item in route.delivery_requirements
                     if item.kind in kinds and item.text in worker_scope(route.task)}
            for fragment in typed - outcome_excerpts:
                owners = [peer for peer in routes if fragment in contexts[peer.task]]
                if all(peer.need == route.need and set(peer.input_refs) == set(route.input_refs)
                       and any(item.text == fragment and item.kind in kinds
                               for item in peer.delivery_requirements) for peer in owners):
                    contained_annotations.add(fragment)
    if any(not canonical(fragment) for fragment in contexts_to_cover):
        raise ValueError("Context must quote a distinct source span of the original request")
    coverage_contexts = list(contexts_to_cover - _redundant_method_contexts(question, routes))
    if fresh_route and coordination_version == 1:
        by_task = {r.task: r for r in routes}
        for index, span in enumerate(coverage_contexts):
            owners = owners_by_span[span]
            if len(owners) == 1 and (tail := _output_constraint_tail(question, by_task[next(iter(owners))], span)):
                coverage_contexts[index] = tail
    for fragment in sorted([*outcome_excerpts, *coverage_contexts], key=len, reverse=True):
        start = remaining.find(fragment)
        while start >= 0 and not question.startswith(fragment, start):
            start = remaining.find(fragment, start + 1)
        if start < 0:
            if fragment in contained_annotations:
                continue
            raise ValueError("Goal and context excerpts must be distinct, nonoverlapping spans of the original request. "
                             f"请核对重复或非原文片段 {fragment[:120]!r}，为每个岗位保留不同的 task，共同条件只摘一次。")
        remaining = remaining[:start] + "\n" * len(fragment) + remaining[start + len(fragment):]
    if intro:
        # The numbered header has no work of its own once every list item is bound.
        remaining = remaining[:intro.start()] + "\n" * len(intro[0]) + remaining[intro.end():]
    remaining = remaining.removeprefix(greeting)
    request_body = question.removeprefix(greeting)
    if ((intro := _POINT_LIST_INTRO.match(request_body)) and _LIST_ITEM.match(request_body, intro.end())
            and remaining.startswith(intro[0])):
        # Numbered points can mix outcomes, conditions and methods. The markers
        # and the list introduction still leave every substantive span to cover.
        remaining = remaining[intro.end():]
    remaining = _LIST_ITEM.sub("", remaining)
    missing = []
    for fragment in re.split(r"[\n，。；、！？,:;!?：]+", remaining):
        fragment = fragment.strip()
        if (fresh_route and coordination_version == 1 and (wait := _WAIT_CLAUSE.fullmatch(fragment))
                and _ordinal_number(wait[1]) >= 2 and question.count(fragment) == 1):
            # Retain an omitted wait only when its immediately following outcome
            # already declares that many distinct upstream inputs.
            following = question.partition(fragment)[2].lstrip(" \t\r\n，,；;：:")
            owners = [r for r in routes if following.startswith(r.task)
                      and len(set(r.depends_on)) == _ordinal_number(wait[1])]
            if len(owners) == 1 and fragment in worker_scope(question):
                contexts[owners[0].task].append(fragment)
                contexts_to_cover.add(fragment)
                continue
        if (fresh_route and coordination_version == 1 and _INDEPENDENT_WORKERS.fullmatch(fragment)
                and fragment in worker_scope(question) and sum(not r.depends_on for r in routes) >= 2):
            # A standalone dispatch directive belongs to the initial assignments.
            # Never discard missing data, instructions or output conditions.
            for route in routes:
                if not route.depends_on:
                    contexts[route.task].append(fragment)
            contexts_to_cover.add(fragment)
            continue
        if fragment and not (_ENUMERATION.fullmatch(fragment) or re.fullmatch(_NEXT_REQUEST, fragment)
                             or re.fullmatch(r"并且?|和|与|及|同时|以及|and(?: also| then)?|also|as well as", fragment, re.I)):
            missing.append(fragment[:160])
            if len(missing) == 4:
                break
    if missing:
        raise ValueError("A separately requested outcome or constraint is missing from the routing decision. "
                         "尚未覆盖的用户原文片段：" + "、".join(map(repr, missing)))
    if any(r.need == "unavailable" and not r.reason.strip() for r in routes):
        raise ValueError("An unavailable goal must explain its missing prerequisite")
    dependencies = {i: tuple(dict.fromkeys(route.depends_on)) for i, route in enumerate(routes, 1)}
    resolved = set()
    while len(resolved) < len(dependencies):
        ready = {i for i, upstream in dependencies.items() if i not in resolved and all(j in resolved for j in upstream)}
        if not ready:
            raise ValueError("Goal dependencies must be acyclic and refer to other goals in the request")
        resolved.update(ready)
    source_contexts = {}
    positions = sorted(question.index(route.task) for route in routes)
    visible_context = {}
    for fragment in contexts_to_cover:
        start = question.index(fragment)
        previous = max((position for position in positions if position < start), default=0)
        visible_context[fragment] = "" if _lead_only_boundary(question[previous:start]) else worker_scope(fragment)
    previous_public = []
    previous_route, previous_source = None, ""
    for route_index, route in sorted(enumerate(routes, 1), key=lambda item: question.index(item[1].task)):
        # This optional public-source annotation never grants input access or
        # covers request text. Keep non-public scopes solely in their bound inputs.
        excerpt = route.source_context.strip() if route.need == "public_source" else ""
        if excerpt and not any(excerpt in text for text in previous_public):
            raise ValueError("Source context must quote an earlier public goal within its worker-visible scope. "
                             f"Invalid source_context at outcome position {route_index}。"
                             "当前 task 已写明主体时 source_context 必须留空；否则仅逐字摘录前一个公开目标中最短的主体，不能复制整个请求或拼接多个目标。")
        if route.need == "public_source":
            text = worker_scope(route.task)
            if fresh_route and not excerpt and previous_route is not None and previous_route.need == "public_source":
                excerpt = _coordinated_catalog_identifier(question, previous_route.task, route.task, previous_source)
            if not excerpt and (ref := _SOURCE_REFERENCE.search(text)):
                noun = (ref[1] or ref[2]).casefold()
                matching = [text for text in previous_public if noun in text.casefold()]
                if len(matching) == 1:
                    excerpt = matching[0]
                elif previous_public:
                    raise ValueError("Resolve the referenced source with an exact source_context or group its dependent fields")
            previous_public.append(text)
            previous_source = excerpt or text
        previous_route = route
        source_contexts[route.task] = excerpt
    goals = tuple(UserGoal(id=f"g{i}", text=r.task, need=r.need, reason=r.reason if r.need == "unavailable" else "",
        clarification_inputs=tuple(dict.fromkeys(r.clarification_inputs)), source_context=source_contexts[r.task],
        output=r.output, operation=r.operation, required_rows=tuple(dict.fromkeys(r.required_rows)),
        context=tuple(contexts[r.task]), depends_on=tuple(f"g{j}" for j in dependencies[i]),
        delivery_requirements=tuple(dict.fromkeys((item.kind, item.text) for item in r.delivery_requirements)),
        execution_methods=tuple(dict.fromkeys(r.execution_methods)), outcome_basis=r.outcome_basis,
        input_refs=tuple(dict.fromkeys(r.input_refs)), work_order=r.work_order if coordination_version == 1 else None,
        delivery_target=r.delivery_target.model_dump(mode="json", exclude_none=True) if r.delivery_target else None,
        worker_context=tuple(dict.fromkeys(visible_context[fragment] for fragment in contexts[r.task] if visible_context[fragment])))
        for i, r in enumerate(routes, 1))
    if any(index > len(supplements) for g in goals for index in g.clarification_inputs):
        raise ValueError("A clarification must refer to an answered field of this request")
    if fresh_route and explicit_plan and len(goals) > 1 and not (declared or supplements):
        goals = _single_execution_plan(goals, authored)
    owners = clarification_owners(goals, question, clarification_prompts or [""] * len(supplements))
    if len(goals) > 1 and any(worker_scope(value) and not group for value, group in zip(supplements, owners, strict=True)):
        raise ValueError("Assign each answered clarification to its original goal")
    checked = []
    for g in goals:
        if explicit_plan and (len(goals) == 1 or _PLAN_EXECUTION_COMMAND.search(g.text)) and g.need != "unavailable":
            g = replace(g, need="project", output="answer", operation="execute_plan")
        if g.operation == "execute_plan" and g.need not in {"project", "unavailable"}:
            raise ValueError("An executable project plan needs project access")
        answer_only = g.output == "answer" and (coordination_version == 1 or g.need == "self_contained")
        if g.need == "provided_material" and not g.input_refs:
            raise ValueError("Provided-material work must select its actual input_refs")
        if g.delivery_target and g.output != "answer":
            raise ValueError("Generic delivery targets apply to answer; domain artifacts keep their own delivery contract")
        if answer_only and g.operation == "preview":
            g = replace(g, operation="compose")
        if (g.output and g.operation and g.operation not in _OPERATIONS_BY_OUTPUT[g.output]
                and not (answer_only and g.operation in {"compose", "compute"})):
            raise ValueError("The proposed operation is incompatible with the expected output")
        if g.required_rows and g.output not in _DOCUMENT_OUTPUTS:
            raise ValueError("Required rows need a document delivery")
        inputs = [worker_scope(g.text), *g.worker_context,
                  *(worker_scope(value) for value, group in zip(supplements, owners, strict=True) if len(goals) == 1 or g.id in group)]
        for row in g.required_rows:
            pattern = re.escape(row)
            if re.fullmatch(r"[A-Za-z0-9._-]+", row):
                pattern = rf"(?<![A-Za-z0-9._-]){pattern}(?![A-Za-z0-9._-])"
            if row != row.strip() or not any(re.search(pattern, value) for value in inputs):
                raise ValueError("Required rows must quote identifiers supplied for this goal")
        if honor_registered_scope and _document_delivery(g) and _explicit_registered_specimen_scope(inputs):
            g = replace(g, registered_specimen_scope=True)
        checked.append(g)
    if fresh_route and coordination_version == 1 and not explicit_plan:
        count = _independent_worker_count(checked)
        if count >= 2 and (not _parallel_stage(checked, count) or any(
                (wait := _WAIT_CLAUSE.match(text)) and len(goal.depends_on) < _ordinal_number(wait[1])
                for goal in checked for text in (goal.text, *goal.worker_context))):
            raise ValueError(f"用户要求 {count} 路独立执行。并行岗位各填一个 work_order=separate 的 outcome 和各自的 input_refs，"
                             "如有共同前置岗位则各路都依赖它。另设汇总目标，用 depends_on 引用全部所需上游。")
        if count >= 2 and len(checked) == count + 1 and not any(g.work_order for g in checked):
            # Restore omitted roles only for an explicit joint reply over all parallel contributors.
            for join in checked:
                if set(join.depends_on) != {g.id for g in checked if g is not join}:
                    continue
                text = _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(join.text))
                if re.search(r"(?:最后|最终|统一)(?:由)?(?:负责人|主管|主笔|组长)", text) and _CONVERSATION_REPLY.search(text):
                    labelled = [replace(g, work_order="final" if g is join else "separate") for g in checked]
                    if final_summary_goal(labelled):
                        checked = labelled
                break
        final = [g for g in checked if g.work_order == "final"]
        if final and (len(final) != 1 or not final[0].depends_on or
                      {g.id for g in checked} - {key for g in checked for key in g.depends_on} != {final[0].id}):
            raise ValueError("唯一汇总岗位必须通过 depends_on 收齐所有分支。存在另行交付的目标时不要标为 final。")
        if final and count >= 2 and len(final[0].depends_on) == count:
            # The requested parallel stage is unambiguous only for peer inputs of the final worker.
            peers = [g for g in checked if g.id in final[0].depends_on]
            if _parallel_stage(peers, count):
                checked = [replace(g, work_order="separate") if g.id in final[0].depends_on else g for g in checked]
    return tuple(checked)


def resolve_registered_project_specimens(goals, registered_ids, *, previously_bound=None):
    """Use only the authenticated project's registration to bind an explicit all-items request."""
    rows = tuple(registered_ids or ())
    result = []
    for goal in goals:
        if not goal.registered_specimen_scope or goal.need == "unavailable":
            result.append(goal)
            continue
        if not rows:
            reason = "本项目尚未登记试件编号，请先登记试件或明确本次所需的试件编号。"
        elif previously_bound is not None and set(previously_bound.get(goal.id, ())) != set(rows):
            reason = "项目登记的试件范围已变化，请按当前登记重新发起本次方案或报告任务。"
        elif set(goal.required_rows) - set(rows):
            reason = "请求中的试件编号与本项目登记清单不一致，请确认本次试件范围。"
        else:
            result.append(replace(goal, required_rows=rows, need="project"))
            continue
        result.append(replace(goal, need="unavailable", reason=reason))
    blocked = {goal.id for goal in result if goal.need == "unavailable" and goal.registered_specimen_scope}
    if blocked:
        while newly_blocked := {goal.id for goal in result if goal.id not in blocked and blocked.intersection(goal.depends_on)}:
            blocked.update(newly_blocked)
        result = [replace(goal, need="unavailable", reason="前置交付的试件范围尚未确认，当前目标须等待该范围明确。")
                  if goal.id in blocked and goal.need != "unavailable" else goal for goal in result]
    return tuple(result)


def user_goals(text, *, attach_delivery=True):
    """Segment requests without a goal contract, with an option to replay old IDs."""
    declared = declared_goal_count(text)
    if declared and (outer := _outer_list_items(text)):
        return tuple(UserGoal(f"g{i}", part) for i, part in enumerate(outer, 1))
    masked = _QUOTED.sub(lambda m: "字" * len(m[0]), text)
    spans = sorted({(m.start(), m.end()) for pattern in (_BOUNDARY, _LIST_ITEM) for m in pattern.finditer(masked)})
    parts, start, previous_start = [], 0, 0
    for end, following in [*spans, (len(text), len(text))]:
        if end < start:
            continue
        piece = text[start:end].strip(" ，,。；;")
        if parts and _QUALIFIER.match(piece):
            parts[-1] += "；" + piece
        elif parts and attach_delivery and not declared and _DELIVERY_MODIFIER.fullmatch(piece.strip()):
            parts[-1] = text[previous_start:end].strip()
        elif piece:
            parts.append(piece)
            previous_start = start
        start = following
    if len(parts) < 2:
        return (UserGoal("g1", text),)
    intro, separator, first = parts[0].partition("。")
    if separator and first and _ENUMERATION.fullmatch(intro):
        parts[0] = first
    return tuple(UserGoal(f"g{i}", part) for i, part in enumerate(parts, 1))


class GoalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    goal_id: str = Field(min_length=1, max_length=20)
    answer: str = Field(default="", max_length=20000, description="已核验的答复。缺证据时可留空，由服务端说明缺口。")
    status: Literal["completed", "partial", "gap"] = "completed"
    source_call_ids: list[str] = Field(default_factory=list, max_length=16)
    result_ref: ResultRef | None = Field(default=None, description="接受子任务原成果时照录其已签发引用；不把summary当正文。")
    review_note: str = Field(default="", max_length=2000, description="说明原成果怎样满足目标与约束，或明确仍缺什么。")


def assigned_goals(goals, assignment, *, web, declared, bound=False):
    """New assignments carry explicit IDs. Recover unambiguous older assignments from their task."""
    candidates = [g for g in goals if bound and declared or g.need == "unclassified" or g.web == web]
    known = {g.id for g in goals}
    if declared and (not isinstance(declared, list) or not all(isinstance(i, str) and i in known for i in declared)):
        return []
    matches = [g.id for g in candidates if (not declared or g.id in declared) and (bound and declared or _has_scope(assignment, g.text))]
    return matches if declared or len(matches) == 1 else []


def _has_scope(task, goal):
    scope = re.sub(r"[^\w]+", "", goal).casefold()
    assigned = re.sub(r"[^\w]+", "", task).casefold()
    return bool(scope and scope in assigned)


_PLAN_ID = re.compile(r"(?<![0-9a-f])[0-9a-f]{32}(?![0-9a-f])", re.I)
_TAKEOVER = re.compile(r"(?:^|[，,。；;\n])\s*(?:请(?:你|帮我)?|麻烦|帮我|现在|我想|我希望|please\s+)*"
                       r"(?:接手|接续|接着|接管|继续|恢复|续办|完成|复核|交付|resume\b|continue\b|take\s+over\b|finish\b|deliver\b)", re.I)
_LATEST_PLAN = re.compile(r"上(?:次|一[次个轮份]?|个|轮)|最近|最新|\b(?:previous|last|latest|most recent)\b", re.I)
_PLAN_REFERENCE = re.compile(r"(?:上[次一轮个]|最近|最新|之前|前[次一个]|原(?:有|来)?|旧|已[有存]|未完成|中断|该|这个|那[个份]|"
                             r"previous|last|latest|recent|existing|interrupted|unfinished|that|the)\s*.{0,18}?(?:计划|任务|工作|plan\b|task\b)", re.I)


def takeover_reference(goals, plan_id):
    """Resolve the user's plan reference independently of the proposed resume call."""
    matches = []
    for goal in goals:
        ids = {value.lower() for value in _PLAN_ID.findall(goal.text)}
        if _TAKEOVER.search(goal.text) and (ids == {plan_id} if ids else _PLAN_REFERENCE.search(goal.text)):
            selection = "id" if ids else "latest" if _LATEST_PLAN.search(goal.text) else "unique"
            matches.append((goal.id, selection))
    return matches[0] if len(matches) == 1 else (None, None)


def clarification_owners(goals, original, prompts):
    """Resolve an issued field against the original order, even if intake reordered the goals."""
    ordered = sorted(goals, key=lambda goal: original.find(goal.text))
    result = []
    for index, prompt in enumerate(prompts, 1):
        owners = set()
        remaining = prompt
        for goal in sorted(ordered, key=lambda g: len(g.text), reverse=True):
            if goal.text in remaining:
                owners.add(goal.id)
                remaining = remaining.replace(goal.text, "\n")
        if not owners:
            # Older questions may name a list position instead of quoting the goal.
            for label in re.findall(r"第\s*([\d零一二两三四五六七八九十]+)\s*(?:项|个(?:目标|问题|任务))", prompt):
                position = _ordinal_number(label)
                if 1 <= position <= len(ordered):
                    owners.add(ordered[position - 1].id)
        routed = {g.id for g in goals if index in g.clarification_inputs}
        if owners and routed - owners:
            raise ValueError("The proposed recipient differs from the issued clarification")
        result.append(routed or (owners if len(owners) == 1 else set()))
    return result


def bind_dispatch(goals, action, *, supplements=(), supplement_owners=(), continuations=None, routed=False, failed_research=None,
                  untried_public=(), standalone_rebind=False):
    """Bind direct jobs and persisted plan nodes before their tool call is recorded."""
    operation = action.get("operation")
    nodes = action.get("nodes") if operation == "plan" else [action] if operation in {"delegate", "delegate_temporary"} else []
    if not nodes:
        return action
    if not isinstance(nodes, list) or any(not isinstance(node, dict) for node in nodes):
        raise ValueError("Expected a list of plan nodes")
    by_id = {goal.id: goal for goal in goals}
    shared_tables = shared_table_requirements(goals)
    candidate_group = standard_candidate_group(goals) if routed and operation == "delegate" else None
    private_fragments = set()
    if operation in {"plan", "delegate", "delegate_temporary"}:
        private_context = (item for g in goals for item in g.context if item not in g.worker_context)
        for item in [*(g.text for g in goals), *supplements, *private_context]:
            if boundary := _lead_only_boundary(item):
                private_fragments.update(re.findall(r"[^\s，。；;：:、]+", item[boundary.end():]))
    bound = []
    for node in nodes:
        node = {key: value for key, value in node.items() if key not in {"document_acceptance", "report_source", "dataset_source", "source_plan_version_id", "require_standard_evidence", "worker_step_offset"}}
        task = node.get("task", "")
        if not isinstance(task, str) or not task.strip():
            raise ValueError("A delegation needs a bounded task")
        tools = node.get("tools") or []
        if not isinstance(tools, list) or not all(isinstance(name, str) for name in tools):
            raise ValueError("Expected a list of tool names")
        ids = node.get("user_goal_ids")
        continued = None
        if node.get("research_id"):
            continued = (continuations or {}).get(node["research_id"]) if isinstance(node["research_id"], str) else None
            if not continued:
                raise ValueError("A continued research job needs its authenticated assignment in this turn")
        if not ids:
            ids = list(continued) if continued else [goal.id for goal in goals if len(goals) == 1 or _has_scope(task, goal.text)]
            if not continued and len(ids) != 1:
                raise ValueError("Ambiguous goals require explicit IDs")
        if not ids or not isinstance(ids, list) or not all(isinstance(i, str) and i in by_id for i in ids):
            raise ValueError("A delegation must refer to this turn's goals")
        selected = [by_id[i] for i in dict.fromkeys(ids)]
        context = "\n".join(dict.fromkeys(g.source_context for g in selected if g.source_context
                           and not any(g.source_context in worker_scope(item.text) for item in selected)))
        suffix = _SOURCE_CONTEXT + context if context else ""
        if suffix:
            task = task.removesuffix(suffix)
        if any(g.id not in ids and _has_scope(task, g.text) and not any(_has_scope(own.text, g.text) for own in selected) for g in goals):
            raise ValueError("A work order contains a different, unassigned user goal")
        if continued and set(continued) != set(ids):
            raise ValueError("A continuation cannot change its assigned user goals")
        if any(g.need == "unavailable" for g in selected):
            raise ValueError("This goal is unavailable")
        if operation != "plan" and any(g.operation == "execute_plan" for g in selected):
            raise ValueError("Execute this goal with one bounded plan and its own nodes")
        if any(g.direct for g in selected) and not (operation == "delegate_temporary" or node.get("worker") == "temporary"):
            raise ValueError("A self-contained goal requires a temporary worker")
        if all(g.output and g.operation for g in selected):
            operations = [node.get(name) or [] for name in ("write_operations", "required_operations")]
            if any(not isinstance(group, list) or not all(isinstance(name, str) for name in group) for group in operations):
                raise ValueError("Expected a list of authorized operation names")
            document_writes = {name for group in operations for name in group if name in _DOCUMENT_WRITE_BY_INTENT.values()}
            permitted_writes = {_DOCUMENT_WRITE_BY_INTENT.get(g.operation) for g in selected if g.output in _DOCUMENT_OUTPUTS}
            if document_writes - permitted_writes:
                raise ValueError("The requested document operation does not permit this write")
        research_goals = node.get("research_goals") or []
        scopes = [worker_scope(g.text) for g in selected]
        if not all(scopes):
            raise ValueError("A lead-only note is not a worker assignment")
        extra_inputs = list(dict.fromkeys(value for g in selected for value in g.worker_context))
        for index, item in enumerate(supplements):
            value = worker_scope(item)
            owners = supplement_owners[index] if index < len(supplement_owners) else set()
            if value and (len(goals) == 1 or owners.intersection(ids)):
                extra_inputs.append(value)
        # Shared presentation belongs to the lead. A worker must not treat
        # the absence of its sibling's answer as unfinished work.
        extra_inputs = list(dict.fromkeys(rest for item in extra_inputs if (rest := shared_tables.get(item, item))))
        permitted = scopes + extra_inputs
        if (review_documents := node.get("review_documents")) and isinstance(review_documents, list):
            # A review request can narrow the quality verdict only through the author's
            # exact, explicit heading. The proposed work step cannot narrow it.
            heading = explicitly_requested_section("\n".join(permitted)) if len(selected) == 1 else None
            node["review_documents"] = [
                {**{key: value for key, value in document.items() if key != "section_heading"},
                 **({"section_heading": heading} if heading else {})}
                if isinstance(document, dict) else document for document in review_documents
            ]
        grouped_web = (len(selected) > 1 and all(g.web for g in selected) and not continued
                       and not node.get("write_operations") and set(tools) <= {"web_search", "web_fetch"})
        if not isinstance(research_goals, list) or not all(isinstance(item, str) and item.strip() for item in research_goals):
            raise ValueError("Expected a list of research questions")
        if grouped_web:
            # The parent owns the fields. Preserve a separate local evidence slot for
            # each even when one work order reads a shared source.
            questions = []
            for scope in scopes:
                anchors = [item for item in research_goals if item in scope and len(item) <= 500
                           and sum(item in other for other in scopes) == 1]
                if len(scope) <= 500:
                    questions.append(scope)
                elif len(anchors) == 1:
                    questions.append(anchors[0])
                else:
                    raise ValueError("Provide one short exact research question per long public goal or split the job")
            if len(questions) > 8:
                raise ValueError("Split this research assignment into groups of at most eight goals")
            node = {**node, "research_goals": questions}
            research_goals = questions
        if any(not any(item.strip() in text for text in permitted) for item in research_goals):
            if len(selected) != 1 or len(research_goals) != 1:
                raise ValueError("Extra research goals must come from the assigned user's request")
            # One paraphrased auxiliary question has no independent authority.
            # The ledger already defaults to the bounded job (or its original
            # questions on continuation). Never send an unanchored extension.
            node = {**node, "research_goals": []}
            if not continued and _has_scope(task, selected[0].text):
                task = selected[0].text
        # The user scope and operation grants remain authoritative. A step
        # only describes how to carry out the existing assignment.
        source = "\n".join(scopes)
        scoped_prefix = source + _WORK_STEP
        quoted = task[len(scoped_prefix):] if task.startswith(scoped_prefix) else None
        classified_plan = operation == "plan" and all(g.need != "unclassified" for g in selected)
        canonical_direct = (routed and operation in {"delegate", "delegate_temporary"}
                            and len(selected) == 1 and node.get("user_goal_ids") == [selected[0].id]
                            and (not tools or selected[0].web and set(tools) <= {"web_search", "web_fetch"})
                            and not node.get("write_operations"))
        direct_step = ""
        local_step = routed and operation == "delegate_temporary" and quoted is not None and local_answer_component(selected)
        if local_step and any(item not in goal.worker_context for goal in selected for item in goal.context):
            raise ValueError("A local revision cannot include lead-only context")
        if local_step:
            direct_step = quoted
        if (canonical_direct and len(goals) == 1 and selected[0].web and source == selected[0].text
                and all(item in selected[0].worker_context for item in selected[0].context)
                and all(worker_scope(item) == item for item in supplements)):
            separators = " \t\r\n，,。；;：:！？!?"
            from app.ndt.integrations import _public_urls

            # Without separate research goals, the first assignment becomes
            # the question of record. A proposed section cannot narrow a page
            # the user supplied. Continuations keep their next step.
            if (not continued and selected[0].need == "public_source"
                    and ("web_fetch" in tools or node.get("allow_web") or node.get("web_research_depth") or node.get("research_goals"))
                    and _public_urls("\n".join([*permitted, context]))):
                task, quoted = source, None
            elif quoted is not None:
                direct_step = quoted
            elif (task.startswith(source) and (tail := task[len(source):])
                  and (source[-1] in separators or tail[0] in separators)):
                direct_step = tail.partition(USER_SUPPLEMENT)[0].lstrip(separators)
        if quoted is not None:
            task = quoted.partition(USER_SUPPLEMENT)[0]
        excerpt = len(selected) == 1 and task.strip() in scopes[0]
        includes_scope = all(_has_scope(task, scope) for scope in scopes)
        if not (excerpt or includes_scope or continued or classified_plan):
            # A validated route already owns the complete read-only assignment. Discard an
            # unanchored rewrite; never use it to authorize a new step, tool or side effect.
            original_standalone_task = (standalone_rebind and len(goals) == 1 and selected[0].need == "unclassified"
                                        and operation == "delegate_temporary" and not tools and not any(action.get(field) for field in (
                                            "research_id", "research_goals", "allow_web", "web_research_depth", "write_operations")))
            if not (canonical_direct or local_step or routed and grouped_web or original_standalone_task):
                raise ValueError("Quote the assigned goal in the work order or route a bounded plan")
        if direct_step or ((excerpt or classified_plan or continued) and task.strip() != source):
            step = worker_scope((direct_step or task).partition(USER_SUPPLEMENT)[0]).strip()
            if any(fragment in step and not any(fragment in text for text in permitted) for fragment in private_fragments):
                raise ValueError("A plan step contains lead-only input")
            if any(owners and owners.isdisjoint(ids) and (value := worker_scope(item)) and value not in source and value in step
                   for item, owners in zip(supplements, supplement_owners)):
                raise ValueError("A plan step contains another goal's clarification")
            if step and step != source:
                if operation == "plan":
                    node["worker_step_offset"] = len(source)
                source += _WORK_STEP + step
        task = source
        task += "".join(USER_SUPPLEMENT + text for text in extra_inputs if text not in task)
        task += suffix
        if candidate_group and candidate_group.permits(node, ids):
            target = candidate_group.clause
            task += (f"\n仅在本工单读取同一{candidate_group.scope_name}标准候选。用 {candidate_group.search_tool} 按标准号 "
                     f"{target.standard}、版次 {target.edition} 做目录查询，填写 goal_id={candidate_group.catalog_id}；"
                     "不添加条款或自由文本过滤。若返回 next_cursor，沿原查询取齐候选。"
                     f"目录仅枚举候选编号和标题。随后用 {candidate_group.read_tool} 原样读取这批候选中{target.label}的引用，"
                     "只读所问条款；在 stage_progress 的 knowledge_claims 中绑定它的实际读取编号和逐字引文，"
                     "分别交接目录和这条原文及页码。全程禁止联网。")
        if operation == "delegate_temporary" and local_answer_component(selected) and any(g.depends_on for g in selected):
            dependencies = "\n本工单内部按以下目标依赖顺序完成，保留各目标的结果和最终交付要求：" + json.dumps(
                [{"goal_id": g.id, "depends_on": list(g.depends_on)} for g in selected], ensure_ascii=False)
            task = task.removesuffix(dependencies) + dependencies
        if len(task) > 12000:
            raise ValueError("The bounded delegation is too long; split the work")
        if failed_research and not node.get("write_operations") and not node.get("required_operations") and set(node.get("tools") or ()) <= {"web_search", "web_fetch"}:
            for rid, (failed_ids, failed_task) in failed_research.items():
                if set(ids) != failed_ids:
                    continue
                if operation != "plan" and untried_public:
                    raise ValueError(f"先派发尚未尝试的公开目标 {', '.join(sorted(untried_public))}，再根据已读正文决定是否续查。")
                new_plan_step = classified_plan and (node.get("depends_on") or _WORK_STEP in task and task != failed_task)
                if not new_plan_step and (not node.get("research_id") or node.get("research_id") == rid and task == failed_task):
                    raise ValueError(f"此项目标已有失败回执 {rid}。先处理其他目标并复核已读正文；确有新路径时沿用该 research_id，写明不同的步骤。")
        if operation in {"plan", "delegate"}:
            producers = [g for g in selected if _is_document_producer(g, node, direct=operation == "delegate")]
            if len(producers) > 1:
                raise ValueError("Separate document deliveries into distinct assignments")
            worker = node.get("worker" if operation == "plan" else "expert")
            document_kind = EXPERT_DRAFT_KINDS.get(worker) if isinstance(worker, str) else None
            writes = node.get("required_operations" if operation == "plan" else "write_operations") or ()
            draft_writes = {name for name in _DOCUMENT_WRITE_BY_INTENT.values() if name in writes}
            if draft_writes and any(_document_delivery(g) and g.output == document_kind for g in selected):
                if not producers or draft_writes != {_DOCUMENT_WRITE_BY_INTENT.get(producers[0].operation)}:
                    raise ValueError("Draft write differs from the user's requested document operation")
            if producers:
                g = producers[0]
                node["document_acceptance"] = {"kind": g.output, "intent": g.operation, "required_rows": list(g.required_rows)}
                if getattr(g, "registered_specimen_scope", False):
                    node["document_acceptance"]["registered_specimen_scope"] = True
        bound.append({**node, "user_goal_ids": [g.id for g in selected], "task": task})
    _verify_dispatch_dependencies(by_id, bound, operation=operation, candidate_group=candidate_group)
    return {**action, "nodes": bound} if operation == "plan" else bound[0]


def _document_delivery(goal):
    return goal.output in _DOCUMENT_OUTPUTS and goal.operation in {"preview", *_DOCUMENT_WRITE_BY_INTENT}


def _is_document_producer(goal, node, *, direct=False):
    worker = node.get("expert" if direct else "worker")
    if not _document_delivery(goal) or not isinstance(worker, str) or EXPERT_DRAFT_KINDS.get(worker) != goal.output:
        return False
    if goal.operation == "preview":
        if direct:
            return not node.get("write_operations")
        acceptance = node.get("acceptance", "delivery")
        required = node.get("required_operations") or []
        return acceptance == "delivery" or (acceptance == "ndt_action_verified" and bool(required)
                                            and all(name in READ_ONLY_OPERATIONS for name in required))
    return _DOCUMENT_WRITE_BY_INTENT[goal.operation] in (node.get("write_operations" if direct else "required_operations") or [])


_WORKER_NUMBER = r"[0-9一二两三四五六七八九十]+"
_WAIT_CLAUSE = re.compile(
    rf"(?:等|待|等待)?({_WORKER_NUMBER})(?:份|个|路|组|支|条)(?:结果|成果|任务|工单|工作流)?"
    r"(?:都|全部|均)?(?:就绪|完成|交接|给出结果)(?:之)?后(?=$|[，,；;：:。\s]|再|才|方可|汇总)"
)
_INDEPENDENT_WORKERS = re.compile(
    r"(?:^|[，。！？；：,.:;!?\n])\s*(?:"
    r"(?:(?:本轮|本次|这次)\s*)?(?:(?:请|应当|需要|要求|先)\s*)?(?:分别\s*)?"
    r"(?:(?:让|安排|指定|使用|调用|委派|分派)\s*"
    rf"({_WORKER_NUMBER})\s*(?:个|名|位|支|路)?\s*(?:可以|相互)?独立(?:完成)?(?:的)?(?:只读)?(?:子任务|子智能体|工单|工作流|工作)"
    rf"|(?:这是|有)({_WORKER_NUMBER})(?:个|支|路|组)(?:可以)?独立(?:完成)?的?(?:只读)?工作流(?=\s*[:：]|$)"
    rf"|(?:分(?:成)?|安排)({_WORKER_NUMBER})(?:路|组|支)独立(?:整理|核查|核对|检查|执行|计算|处理|分析)"
    rf"|安排独立的?({_WORKER_NUMBER})(?:路|组|支)(?:事实)?(?:核对|核查|检查|计算|工作)"
    rf"|(?:并列|并行)完成({_WORKER_NUMBER})个(?:工作流|子任务|工单)"
    rf"|(?:让|安排|分成?|由)?\s*({_WORKER_NUMBER})\s*(?:人|[路组支]|[名位个][\u4e00-\u9fff]{{0,6}}?(?:员|人|专家|智能体|工单))"
    r"(?:\s*(?:拿到|收到|取得|获取|读完|接到)[^，,。；;：:！？!?\n]{1,40}?(?:之)?后\s*再?(?=并行|同时|各自|分别独立))?"
    r"\s*(?:并行|(?:同时|各自|分别独立)(?=核|查|计算|分析|汇|整理|读|审|处理|执行))(?!了|过|的|完成了|工作了))"
    r"|please\s+(?:use|dispatch|schedule|assign)\s+(?P<english>\d+)\s+(?:independent|separate)\s+(?:subtasks|subagents|workers)\b)"
    # Subject-first requirements start a sentence, not a quoted report after a colon.
    r"|(?:^|[。！？；.!?;\n])\s*(?:(?:本轮|本次|这次)\s*)?"
    r"(?P<subject_count>[0-9一二两三四五六七八九十]+)\s*(?:个|名|位)?\s*(?:子任务|子智能体|工单)\s*"
    r"(?:分别|各自)\s*独立(?:地)?\s*(?:检查|核对|核查|读取|计算|分析|处理|执行|完成|翻译)(?![了过的])",
    re.IGNORECASE,
)
_INDEPENDENT_WORKER_QUOTES = re.compile(
    _QUOTED.pattern + r"|```[\s\S]*?(?:```|$)|`[^`\n]*`|(?:^|\n)[ \t]*>[^\n]*"
)


def _independent_worker_count(goals):
    """Keep an explicit worker-count instruction in the authored assignment."""
    instructions = (text for goal in goals for text in (goal.text, *goal.execution_methods, *goal.worker_context))
    return max((_ordinal_number(next(value for value in m.groups() if value)) for text in instructions
                for m in _INDEPENDENT_WORKERS.finditer(_INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(text)))), default=0)


def _parallel_stage(goals, count):
    """Independent workers may start after a common predecessor."""
    groups = {}
    for goal in goals:
        key = frozenset(goal.depends_on)
        groups[key] = groups.get(key, 0) + 1
    return max(groups.values(), default=0) >= count


def _separate_workers(goals):
    return _independent_worker_count(goals) >= 2 or len(goals) > 1 and any(g.work_order for g in goals)


def local_answer_component(goals):
    """One ordinary worker can own a complete local chain without a cross-worker handoff."""
    ids = {goal.id for goal in goals}
    return bool(ids) and not _separate_workers(goals) and all(goal.need in {"self_contained", "provided_material"} and goal.output == "answer"
        and goal.operation in {"read", "compose", "compute"} and set(goal.depends_on) <= ids for goal in goals)


def _requested_project_sources(value):
    visible = _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(value))
    return "\n".join(clause for clause in re.split(r"[，,。；;！？\n]", visible)
                     if not re.match(r"\s*(?:并且?|也)?(?:请)?(?:不要|禁止|不得|无需|勿|不能|不允许|不[查读取访用])", clause))


def project_read_ceiling(text, context=(), *, analysis=False):
    """User-authored source limits are ceilings, not required operations in the plan."""
    if analysis:
        visible = "\n".join(_INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(part)) for part in (text, *context))
        for clause in re.split(r"[。；;，,\n]", visible):
            if (_ACCESS_LIMIT.fullmatch(clause.strip())
                    and re.search(r"SDK|插件|驱动|软件|分析能力", clause, re.I)):
                return {"capabilities"}
        return None
    visible = "\n".join(map(_requested_project_sources, (text, *context)))
    if (re.search(r"(?:仅|只|限)[^\n]{0,12}(?:本|当前)(?:项目|工程)", visible)
            and not re.search(r"软件|SDK|执行环境|分析能力|知识库|标准库|公开网页", visible, re.I)):
        return {"project", "datasets", "dataset", "analyses", "status", "result", "published_results",
                "deliverables", "draft_read", "materials_search", "materials_read"}
    return None


def project_read_operations(text, context=()):
    """Narrow a project lookup to the sources assigned to this worker."""
    task = _requested_project_sources(text)
    shared = "\n".join(map(_requested_project_sources, context))
    visible = task + "\n" + shared
    published = r"已发布(?:的)?(?:分析)?(?:结果|成果|记录|条目)"
    if re.search(r"数据集|原始数据|分析记录|分析结果|成果列表|草稿|知识库|标准库|软件|SDK|执行环境|分析能力", re.sub(published, "", visible), re.I):
        return None
    registry = rf"(?:{_PROJECT_REGISTRY}|项目)\s*(?:{_REGISTERED_ITEMS})?{_REGISTRATION}|{_REGISTRATION}(?:的)?(?:{_REGISTERED_ITEMS}|编号|件)"
    sources = {"project": registry, "published_results": published}
    scope = {key for key, pattern in sources.items() if re.search(pattern, visible)}
    if re.search(registry, shared) and re.search(published, shared):
        # A shared list of permitted sources is a ceiling, not a second assignment.
        own = {key for key, pattern in sources.items() if re.search(pattern, task)}
        if not own and re.search(_REGISTRATION, task):
            own.add("project")
        if own:
            return own
    return scope or None


def independent_answer_plan(goals):
    """Compile explicit read-only branches from the issued goals, without a second tool-selection pass."""
    if not _separate_workers(goals) or len(goals) > 12:
        return None
    by_id = {g.id: g for g in goals}
    nodes = []
    for goal in goals:
        if (goal.output != "answer" or goal.operation not in {"read", "compose", "compute"}
                or (goal.delivery_target or {}).get("kind") == "conversation_file"):
            return None
        # A shared prerequisite does not turn each of its consumers into an aggregator.
        joins = goal.work_order == "final" or (not goal.work_order and len(goal.depends_on) > 1)
        node = {"node_id": goal.id, "worker": "temporary", "role": "汇总复核" if joins else "独立核对",
                "task": worker_scope(goal.text), "user_goal_ids": [goal.id], "review_answer": True,
                "depends_on": list(goal.depends_on), "required_dependency_reads": list(goal.depends_on)}
        inherited = {ref for key in goal.depends_on for ref in by_id[key].input_refs}
        direct = set(goal.input_refs) - inherited
        if (goal.need == "project" and not goal.input_refs
                and (reads := project_read_operations(goal.text, goal.worker_context))):
            node.update(tools=["ndt_action"], required_operations=sorted(reads), acceptance="ndt_action_verified")
        elif goal.need in {"self_contained", "provided_material"}:
            if direct:
                # Mixed direct and inherited inputs need a separately scoped plan.
                if inherited.intersection(goal.input_refs):
                    return None
                node.update(tools=["read_conversation_file"], required_tools=["read_conversation_file"], acceptance="tool_executed")
        else:
            return None
        nodes.append(node)
    return {"operation": "plan", "nodes": nodes}


_CONVERSATION_REPLY = re.compile(r"(?:在|于)?(?:对话|会话|回复)(?:里|中|内)(?:只|仅)?(?:报|列|给出|说明|写|答|输出|呈现)")
_FINAL_PRESENTATION = re.compile(
    r"(?:^|[，,。；;\n])\s*(?:请)?(?:最终|最后|统一)(?:只|仅)?(?:用|以|整理成|合并为)"
    r"(?P<form>[^，,。；;\n]{1,80})(?:交付|输出|呈现|返回|作答|回答)(?=$|[，,。；;！!\n])")


def final_summary_goal(goals):
    """Publish a single requested, reviewed synthesis that covers every read-only branch."""
    if len(goals) < 3 or not _separate_workers(goals):
        return None
    upstream = {key for g in goals for key in g.depends_on}
    joins = [g for g in goals if g.id not in upstream]
    if len(joins) != 1 or len(joins[0].depends_on) < 2:
        return None
    summary = joins[0]
    for goal in goals:
        if (goal.output != "answer" or goal.need not in {"self_contained", "provided_material", "project"}
                or goal.operation not in {"read", "compute", "compose"}
                or (goal.delivery_target or {}).get("kind") == "conversation_file"):
            return None
        text = _INDEPENDENT_WORKER_QUOTES.sub(" ", "\n".join((worker_scope(goal.text), *goal.worker_context)))
        if goal is summary:
            if (goal.work_order != "final" and not _FINAL_PRESENTATION.search(text)
                    and not _CONVERSATION_REPLY.search(text)):
                return None
        else:
            task = _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(goal.text))
            if (any(item[0] != "source" and item not in summary.delivery_requirements for item in goal.delivery_requirements)
                    or re.search(r"交付|展示|输出|返回|呈现|另附|提供|附上", task)):
                return None
            # An explicitly assigned contributor can list inputs for the final
            # worker. Keep standalone or directly addressed answers separate.
            if re.search(r"列出|给出", task) and (
                    summary.work_order != "final" or goal.work_order != "separate" or goal.id not in summary.depends_on
                    or re.search(r"单独|另行|另外|另(?:列出|给出)|分别|对话|会话|回复|用户|[向给为对]我", task)):
                return None
    return summary


def _verify_dispatch_dependencies(goals, nodes, *, operation, candidate_group=None):
    """A dependent goal may start only through a plan with its required upstream goals."""
    count = _independent_worker_count(goals.values())
    if count >= 2:
        stages = {}
        for node in nodes:
            dependencies = node.get("depends_on") or []
            if not isinstance(dependencies, list) or not all(isinstance(key, str) for key in dependencies):
                raise ValueError("Expected a list of plan node dependencies")
            stages.setdefault(frozenset(dependencies), []).append(set(node["user_goal_ids"]))
        if operation != "plan" or not any(len(group) >= count and len(set().union(*group)) == sum(map(len, group))
                                          for group in stages.values()):
            raise ValueError(f"Use an execution plan with at least {count} independent initial workers in the requested stage")
    assigned = {key for key, goal in goals.items() if goal.work_order}
    if assigned and len(goals) > 1 and (operation != "plan" or any(
            len(node["user_goal_ids"]) != 1 for node in nodes if assigned.intersection(node["user_goal_ids"]))):
        raise ValueError("Use separate plan nodes for the user's assigned workers")
    by_node = {node["node_id"]: node for node in nodes if isinstance(node.get("node_id"), str)}
    for node in nodes:
        required = {upstream for goal_id in node["user_goal_ids"] for upstream in goals[goal_id].depends_on}
        if not required:
            continue
        if operation != "plan":
            if candidate_group and candidate_group.permits(node, node["user_goal_ids"]):
                continue
            if operation == "delegate_temporary" and local_answer_component([goals[key] for key in node["user_goal_ids"]]):
                continue
            raise ValueError("Use an execution plan for a goal with required upstream results")
        seen, supplied = {node.get("node_id")}, set()
        pending = [node]
        while pending:
            current = pending.pop()
            dependencies = current.get("depends_on") or []
            if not isinstance(dependencies, list) or not all(isinstance(key, str) for key in dependencies):
                raise ValueError("Expected a list of plan node dependencies")
            for key in dependencies:
                if key not in seen and key in by_node:
                    seen.add(key)
                    upstream = by_node[key]
                    supplied.update(key for key in upstream["user_goal_ids"] if not _document_delivery(goals[key])
                                    or _is_document_producer(goals[key], upstream))
                    pending.append(upstream)
        if required - supplied or required.intersection(node["user_goal_ids"]):
            raise ValueError("Link each required upstream goal to its dependent plan node")


def assemble_goals(goals, declaration, bindings, *, web_enabled, web_notice, ground):
    """Render only accepted goal sections; an uncovered sibling cannot remove a completed one."""
    submitted = {}
    for item in declaration.goal_results:
        submitted[item.goal_id] = None if item.goal_id in submitted else item
    rows = []
    for goal in goals:
        items = bindings.get(goal.id, {})
        item = submitted.get(goal.id)
        gap = goal.gap
        if goal.need == "unavailable":
            body, ids, status = gap, [], "gap"
        elif goal.web and not web_enabled:
            body, ids, status = web_notice, [], "gap"
        elif item and item.status == "gap":
            body, ids, status = gap, [], "gap"
        elif item and item.status in {"completed", "partial"} and item.source_call_ids and set(item.source_call_ids) <= items.keys():
            ids = list(dict.fromkeys(item.source_call_ids))
            body, status = item.answer if item.result_ref is not None else item.answer.strip(), item.status
        else:
            ids, body, status = [], gap, "gap"
        if status != "gap":
            try:
                if not body:
                    raise ValueError("Empty goal result")
                body = ground(goal, body, ids)
            except ValueError:
                # A bad section cannot invalidate independently accepted siblings.
                ids, body, status = [], gap, "gap"
            else:
                if len(goals) == 1 and (table := _table_only_instruction(goal)) is not None:
                    projected = _sole_answer_table(body, table["blank_rows"])
                    if projected:
                        body = projected
                    else:
                        status = "partial"
        # Model submission limits do not truncate the verified original recovered by the server.
        rows.append(GoalResult.model_construct(goal_id=goal.id, answer=body, status=status, source_call_ids=ids,
            result_ref=item.result_ref if item and status != "gap" else None,
            review_note=item.review_note if item and status != "gap" else ""))
    return "\n\n".join(dict.fromkeys(row.answer for row in rows)), rows


_TABLE_COUNT = r"[一二两三四五六七八九十\d]+"
_COMMON_TABLE = re.compile(
    r"(?:(?:请|并请)\s*)?(?:(?:把|将)?\s*(?:这|上述|以上|前述|全部|所有)?\s*"
    r"(?:[一二两三四五六七八九十\d]+项|各项|各个|两者|各自的结果)?\s*(?:结果|任务|答复|答案|内容)?\s*)?"
    r"(?:统一)?\s*(?:(?:放|列|合并|汇总|整理)(?:到|在|成|入|进)|用|以)?\s*"
    rf"(?:同一(?:张|份|个)?|一(?:张|份|个))\s*(?:(?P<rows>{_TABLE_COUNT})\s*行\s*)?表(?:格)?(?:里|内|中)?\s*"
    rf"(?:(?:展示|呈现|输出|给出)\s*(?:(?:这|上述|以上|前述|全部|所有)?\s*(?:{_TABLE_COUNT}项|各项|各个)?\s*"
    r"(?:结果|任务|答复|答案|内容))?)?"
    r"|(?:please\s+)?(?:(?:present|combine|put|summarize)\s+(?:(?:both|all|the)\s+)?(?:results?|answers?|items)?\s*"
    r"(?:in|into|using)\s+)?(?:the same|one shared|a single) table", re.I)
_TABLE_CLAUSE = re.compile(r"[^，,。！？!?；;\n]+")
_TABLE_CITATION_ITEM = r"(?:(?:逐字|连续|出处|来源|原文|官方)\s*)*(?:链接|网址|出处|引文|引用|原文)"
_TABLE_ROW_CITATION = re.compile(
    r"(?:每(?:一)?(?:行|项)|各(?:行|项|自)|分别)\s*(?:(?:均|都)?(?:须|需|要)?)\s*"
    r"(?:附(?:上|带)?|列出|给出|提供|注明)\s*(?:该[^\W_]{1,16}的\s*)?(?:(?:各自|对应)(?:的)?\s*)?"
    rf"{_TABLE_CITATION_ITEM}(?:\s*(?:、|和|与|及|以及)\s*{_TABLE_CITATION_ITEM})*")
_TABLE_ONLY = re.compile(
    r"(?:请)?(?:只|仅)(?:需|要)?(?:提供|给出|输出|返回|保留|生成)\s*"
    rf"(?:(?:一张|一份|一个)?(?:表格|空白表(?:格)?)|表头(?:和|及|与)\s*(?P<blank_rows>{_TABLE_COUNT})\s*行\s*空白(?:记录|数据)?)"
)


def _table_only_instruction(goal):
    if not goal.direct or goal.output not in {None, "answer"}:
        return None
    excerpts = [worker_scope(goal.text), *(text for kind, text in goal.delivery_requirements if kind == "output")]
    for excerpt in excerpts:
        masked = _QUOTED.sub("字", excerpt)
        for part in _TABLE_CLAUSE.finditer(masked):
            if match := _TABLE_ONLY.fullmatch(" ".join(part[0].split())):
                return match
    return None


def shared_table_requirements(goals):
    """Map shared output excerpts to their remaining worker-visible clauses."""
    if len(goals) < 2 or any(goal.output not in {None, "answer"}
                             or (goal.delivery_target or {}).get("kind") == "conversation_file" for goal in goals):
        return {}
    requirements = set.intersection(*(set(goal.delivery_requirements) for goal in goals))
    shared = {}
    for kind, text in requirements:
        if kind != "output":
            continue
        masked = _QUOTED.sub(lambda match: "字" * len(match[0]), text)
        spans = [part.span() for part in _TABLE_CLAUSE.finditer(masked)
                 if (match := _COMMON_TABLE.fullmatch(" ".join(part[0].split())))
                 and (match["rows"] is None or _ordinal_number(match["rows"]) == len(goals))]
        if not spans:
            continue
        remainder = text
        for start, end in reversed(spans):
            remainder = remainder[:max(0, start - 1)] + remainder[end:]
        shared[text] = remainder.strip(" ，,。！？!?；;\n")
    return shared


def _markdown_table_rows(lines):
    if len(lines) < 2:
        return None
    rows = [[cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", line.removeprefix("|").removesuffix("|"))]
            for line in lines]
    headers, separator = rows[:2]
    if (not all(headers) or any(len(row) != len(headers) for row in rows)
            or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in separator)):
        return None
    return rows


def _sole_answer_table(text, blank_rows):
    tables = []
    for is_row, group in groupby((line.strip() for line in text.splitlines()), key=lambda line: "|" in line):
        if not is_row:
            continue
        lines = list(group)
        if rows := _markdown_table_rows(lines):
            tables.append((lines, rows[2:]))
    if len(tables) != 1:
        return None
    lines, values = tables[0]
    if blank_rows is not None and (len(values) != _ordinal_number(blank_rows) or any(any(row) for row in values)):
        return None
    return "\n".join(lines)


def _list_count_issue(text, body):
    """Check a single ordered list only if both request and introduction name its size."""
    requested = re.findall(rf"(?:列出|列举|枚举|给出|概括为|归纳为)[^，。；！？\n]{{0,40}}?({_TABLE_COUNT})\s*([类种条项点])", text)
    if len(requested) != 1 or "```" in body or "~~~" in body:
        return None
    count, unit = requested[0]
    expected = _ordinal_number(count)
    items = list(re.finditer(r"(?m)^([1-9]\d{0,2})(?:\.(?=[ \t\u3400-\u9fff])|[、)）])[ \t]*\S", body))
    if not 2 <= expected <= 999 or len(items) < 2:
        return None
    if any(int(match[1]) != index for index, match in enumerate(items, 1)):
        return None
    intro = body[:items[0].start()].rstrip().rsplit("\n", 1)[-1]
    stated = re.findall(rf"({_TABLE_COUNT})\s*{unit}", intro)
    if len(stated) == 1 and _ordinal_number(stated[0]) == expected:
        if len(items) == expected:
            if unit in "类种" and any(re.fullmatch(r"(?:无|没有)其[他它](?:类别|类型|种类)[。！!]?",
                                              body[m.end() - 1:].partition("\n")[0].strip()) for m in items):
                return "编号中的缺项说明不是类别。请核对直接列明类别的原文，证据不足时单独说明，不要用空项补足编号。"
            return None
        correction = ("按直接列明分类的依据重建列表，每个编号只写一个同级类别。具体取值或示例放在所属类别下，"
                      "另问的规则单独回答。不要沿用混合层级的旧列表。" if unit in "类种" else "按原要求核对条数。")
        return (f"请求和列表引言均为 {expected} {unit}，实际连续编号有 {len(items)} 项。{correction}重交完整正文。"
                "若证据与要求不符，请明确说明差异，不要增删事实凑数。")


def _project_summary_issue(goals, goal, body, project_id):
    """Keep diagnostic details in the receipt, before the worker seals the public text."""
    sources = [g for g in goals if g["id"] in goal["depends_on"] and g.get("need") == "project"]
    if not sources:
        return None
    from app.ndt.reports import internal_field_names, report_body_issues

    request = "\n".join(part for g in [*sources, goal] for part in (worker_scope(g["text"]), *g.get("worker_context", ())))
    needs_id = re.search(r"项目\s*(?:ID|编号|标识)|project[_ ]?id", request, re.I)
    if not needs_id and "internal_identifiers_in_body" in report_body_issues(body, [project_id]) and project_id not in request:
        return "请从正文移除未要求的系统项目标识，保留业务编号、事实和限制。将诊断详情放在 summary，重交 result_body。"
    if re.search(r"(?:原始|内部|接口|系统)字段|字段名|原始回执", request):
        return None
    fields = internal_field_names(body) - internal_field_names(request)
    if needs_id:
        fields.discard("project_id")
    paths = re.findall(r"(?<![a-zA-Z0-9_])(?:registered_inputs|metadata)\.[a-zA-Z_][a-zA-Z0-9_.]*", body)
    if fields or any(path.rstrip(".") not in request for path in paths):
        return "请把系统字段和操作名改为业务表述，保留编号、依据与实际限制。诊断详情放在 summary，重交 result_body。"


_INTEGER_EQUALITY = re.compile(
    r"(?<![a-zA-Z0-9_.,+*/÷×^%＝=-])([0-9]{1,15}(?:[+*×-][0-9]{1,15}){1,7})"
    r"[=＝](-?[0-9]{1,18})(?![a-zA-Z0-9_.+*/÷×^%％＝=-]|,[0-9])"
)


def _calculation_issue(summary):
    """Check explicit integer sums of products in the worker's own calculation note."""
    unquoted = re.sub(r"‘[^’\n]*’|'[^'\n]*'", " ", _INDEPENDENT_WORKER_QUOTES.sub(" ", summary))
    for clause in re.split(r"[，。；！？;\n]", unquoted):
        if re.search(r"错误|有误|不应|不是|反例|假设|原稿|更正|改为", clause):
            continue
        for match in _INTEGER_EQUALITY.finditer(re.sub(r"[ \t]", "", clause).replace("−", "-")):
            expression, stated = match.groups()
            terms = expression.replace("-", "+-").replace("×", "*").split("+")
            actual = sum(math.prod(map(int, term.split("*"))) for term in terms)
            if actual != int(stated):
                return (f"summary 中的整数等式 {match[0]} 不成立，左侧计算结果为 {actual}。"
                        "请对照上游数据核实各项，修正 summary 和 result_body 后重交，不要改写上游。")


def summary_format_issue(goals, goal_ids, body, *, project_id=None, summary=""):
    """Check user-facing content and explicit formats before sealing the worker's original."""
    if len(goal_ids) != 1:
        return None
    goal = next((g for g in goals if g["id"] == goal_ids[0]), None)
    if not goal or goal["output"] != "answer" or (goal.get("delivery_target") or {}).get("kind") == "conversation_file":
        return None
    text = "\n".join((worker_scope(goal["text"]), *goal.get("worker_context", ())))
    if issue := _list_count_issue(_INDEPENDENT_WORKER_QUOTES.sub(" ", text), body):
        return issue
    if len(goal["depends_on"]) < 2:
        return None
    if goal.get("operation") == "compute" and (issue := _calculation_issue(summary)):
        return issue
    if goal.get("work_order") == "final" and (issue := _project_summary_issue(goals, goal, body, project_id)):
        return issue
    # Only intervene when a sole table already names exactly the requested
    # fields. Do not force a table, strip evidence, or rewrite a signed body.
    if goal.get("work_order") == "final" and "|" in body:
        only = re.search(r"(?:^|[，,。；;\n])\s*(?:请)?(?:(?:在|于)(?:对话|会话|回复)[中里])?"
                         r"(?:只|仅)(?:列出|给出|输出|返回)\s*([^，,。；;！？!?\n]{1,240})[。！!]?\s*$",
                         _INDEPENDENT_WORKER_QUOTES.sub(" ", worker_scope(goal["text"])))
        if (only and not re.search(r"附(?!件)|说明|解释|依据|出处|引用|理由|算式|过程|链接", text)
                and all(part in goal["text"] or re.fullmatch(r"(?:不要|不得|禁止|不)[^，,。；;！？!?\n]+[。！!]?", part)
                        for part in goal.get("worker_context", ()))
                and any(line.strip() and "|" not in line for line in body.splitlines())
                and (table := _sole_answer_table(body, None)) and len(table.splitlines()) >= 3):
            fields = re.split(r"\s*(?:、|以及|和|与|及)\s*", only[1].strip())
            headers = [cell.strip() for cell in table.splitlines()[0].strip("|").split("|")]
            if len(fields) > 1 and fields == headers:
                return ("用户限定只列指定字段。将表外说明移入 summary，必要单位或限制保留在相应字段内。"
                        "用 result_body 重交完整结果，无需重新读取上游。")
    presentation = _FINAL_PRESENTATION.search(_INDEPENDENT_WORKER_QUOTES.sub(" ", text))
    if not presentation or not (table := _COMMON_TABLE.match(presentation["form"])):
        return None
    limit = re.fullmatch(rf"(?:加|和|及|与|并附|附上?|\+)\s*({_TABLE_COUNT})\s*句(?:话|结论|说明|总结|点评)?",
                         presentation["form"][table.end():].strip())
    if not limit or not (count := _ordinal_number(limit[1])):
        return None
    lines = [line.strip() for line in body.strip().splitlines()]
    end = next((i for i, line in enumerate(lines) if "|" not in line), len(lines))
    rest = "\n".join(lines[end:]).strip()
    sentences = [s for s in re.split(r"[。！？!?]+|\.(?=\s|$)|\n+", rest) if s.strip(" \t*_")]
    if end < 3 or not _markdown_table_rows(lines[:end]) or "|" in rest or len(sentences) != count:
        return (f"请按原要求重交 result_body，先给一份 Markdown 表格，表后只写 {count} 句。"
                "必要假设和依据放进表内或规定句数内，过程记录放在 summary。无需重新读取已核对的结果。")
    return None


def _goal_table_cell(text):
    """Unwrap a worker's complete table before inserting its content in an outer cell."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 3 or not (rows := _markdown_table_rows(lines)) or len(rows[0]) < 2:
        return " ".join(lines)
    headers, _, *values = rows
    if (len(values) == 1 and len(headers) == 2 and values[0][1]
            and headers[0].casefold() in {"项目", "事项", "目标", "任务", "item", "task"}
            and headers[1].casefold() in {"结果", "答复", "答案", "内容", "result", "answer"}):
        return values[0][1]
    return "；".join("，".join(f"{heading}：{value}" for heading, value in zip(headers, row, strict=True) if value)
                    for row in values)


def shared_goal_table(goals, rows):
    """Present verified message results in a user-requested common table."""
    if not shared_table_requirements(goals):
        return None

    def cell(text):
        return " ".join(text.splitlines()).replace("\\", "\\\\").replace("|", "\\|")

    return "\n".join(["| 项目 | 结果 |", "| --- | --- |",
                      *(f"| {cell(goal.text)} | {cell(_goal_table_cell(row.answer))} |" for goal, row in zip(goals, rows, strict=True))])


_LOCATOR_PART = r"(?:[\dA-Za-zＡ-Ｚａ-ｚ零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟廿卅甲乙丙丁某×?？]+|待定|未知|若干)"
_LOCATOR = re.compile(rf"{_LOCATOR_PART}(?:[.．]{_LOCATOR_PART})*")
_CLAUSE_LIST = re.compile(r"、|，|,|以及|和|与|及")
# Keep a single explicitly delimited, unfamiliar identifier as a gap. Ordinary measure words
# such as “第一份报告” and “第一个条件” do not introduce a clause identifier.
_OPAQUE_LOCATOR = r"(?![零〇一二两三四五六七八九十百千\d]+(?:个|份|步|次|页|项|章|节|批|组|种))[^第条的\s，,、。；;：:！？()（）《》]{1,24}"
_CLAUSE = re.compile(rf"第\s*(?:({_LOCATOR.pattern}(?:\s*(?:条\s*)?(?:{_CLAUSE_LIST.pattern}|至|到|[~～–—-])\s*(?:第\s*)?{_LOCATOR.pattern})*)"
                     rf"|(?P<opaque>{_OPAQUE_LOCATOR}))\s*条(?!件)(?:之(?P<addition>{_LOCATOR_PART}))?")
_STANDARD = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z][A-Z0-9]*(?:[/－—–-][A-Z0-9]+)+(?:\s+(?!\d{4}\s*年?版)[A-Z]*\d+[.\d－—–-]*)?|[A-Z]{1,12}\s*\d+[.\d－—–-]*)", re.I)
_EDITION = re.compile(r"(\d{4})\s*(?:年)?版")
_NAMED_STANDARD = re.compile(r"《([^》\n]+)》")
_EXPLICIT_CODE = re.compile(r"(?:标准(?:编号|号)|标准\s+)\s*[为是：:\s]*([A-Za-z][A-Za-z0-9@_/.－—–:+-]*(?:\s+[A-Z]*\d[\w./－—–:-]*)?)")
_DASHES = str.maketrans("－—–", "---")
_HAN_DIGITS = str.maketrans("零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖拾佰仟", "001223456789123456789十百千")
_HAN_ORDINAL = re.compile(r"(?:([1-9])千)?(?:0?([1-9])百)?(?:0?([1-9]?)十)?(?:0?([1-9]))?")
_EDITION_FIELD = r"版本|版次|版号|哪(?:一|个)?版"
_PAGE_FIELD = r"页码|页号|第几页|所在页|哪(?:一|几)?页"
_LOCATION_FIELD = rf"(?:{_EDITION_FIELD}|{_PAGE_FIELD})"
_OMITTED_LOCATION = re.compile(rf"(?:无需|不用|不必|不需要|不要|省略)(?:注明|标注|列出|提供|写明|附上)?"
                               rf"{_LOCATION_FIELD}(?:\s*(?:{_CLAUSE_LIST.pattern})\s*{_LOCATION_FIELD})*")


def normalize_clause_number(value):
    value = normalize_number(str(value)).removeprefix("第").removesuffix("条").translate(_HAN_DIGITS)
    if "条之" in value:
        parent, addition = value.split("条之", 1)
        if not re.fullmatch(_LOCATOR_PART, addition):
            return None
        parent, addition = normalize_clause_number(parent), normalize_clause_number(addition)
        return f"{parent}条之{addition}" if parent and addition else None
    if re.fullmatch(r"[A-Z](?:\.[0-9]+)+", value):
        return value
    parts = []
    for part in value.split("."):
        if part.isascii() and part.isdecimal():
            parts.append(part)
            continue
        match = _HAN_ORDINAL.fullmatch(part)
        if not part or not match:
            return None
        thousands, hundreds, tens, ones = match.groups()
        tens_value = 1 if tens == "" else int(tens or 0)
        number = int(thousands or 0) * 1000 + int(hundreds or 0) * 100 + tens_value * 10 + int(ones or 0)
        parts.append(str(number))
    return ".".join(parts)


def _clause_range(group, addition=None):
    spellings = _LOCATOR.findall(group)
    if addition:
        # A range ending in an inserted article needs the edition's table of contents.
        label = "至".join(spellings) + "条之" + addition
        return [(normalize_clause_number(label) or label, label)]
    numbers = [normalize_clause_number(s) for s in spellings]
    if len(numbers) == 1:
        return [(numbers[0] or spellings[0], spellings[0])]
    if len(numbers) == 2 and all(numbers):
        first, _, start = numbers[0].rpartition(".")
        last, _, end = numbers[1].rpartition(".")
        padded = any(len(part) > 1 and part.startswith("0") for part in (start, end))
        if (first == last and max(len(start), len(end)) <= 4 and (not padded or len(start) == len(end))
                and 0 <= int(end) - int(start) <= 100):
            prefix = first + "." if first else ""
            expanded = [prefix + str(i).zfill(len(start) if padded else 0) for i in range(int(start), int(end) + 1)]
            labels = dict(zip(numbers, spellings))
            return [(number, labels.get(number, number)) for number in expanded]
    # Preserve opaque locators and cross-chapter intervals as one outstanding request.
    label = "至".join(spellings)
    return [(label, label)]


def _source_page(source):
    metadata = source.get("metadata") or {}
    location = source.get("location") or {}
    return (metadata.get("page_start") or metadata.get("page") or (metadata.get("pages") or [None])[0]
            or location.get("source_page") or location.get("page"))


@dataclass(frozen=True)
class ClauseGoal:
    standard: str
    edition: str
    clause: str
    title: str = ""
    spelling: str = field(default="", compare=False)
    want_edition: bool = field(default=False, compare=False)
    want_page: bool = field(default=False, compare=False)

    @property
    def label(self):
        locator = self.spelling or self.clause
        return f"第{locator}" if "条之" in locator else f"第{locator}条"

    def missing_location(self, source):
        meta = source.get("metadata") or {}
        return (self.want_edition and not meta.get("edition")) or (self.want_page and not _source_page(source))

    def matches(self, source):
        meta = source.get("metadata") or {}
        edition = normalize_standard_edition(str(meta.get("edition") or ""))
        aliases = standard_number_aliases(str(meta.get("standard_number") or ""), edition)
        location = source.get("location") or {}
        locator = normalize_clause_number(location.get("clause_number") or meta.get("clause_number") or meta.get("number") or "")
        return (locator == self.clause and (not self.standard or self.standard in aliases)
                and (not self.title or self.title == normalize_number(str(meta.get("title") or meta.get("standard_name") or "")))
                and (not self.edition or normalize_standard_edition(self.edition) == edition))

    def sources(self, rows):
        matches = [s for s in rows if self.matches(s) and str(s.get("content") or "").strip()]
        identities, records = set(), set()
        for s in matches:
            meta = s.get("metadata") or {}
            edition = normalize_standard_edition(str(meta.get("edition") or ""))
            aliases = standard_number_aliases(str(meta.get("standard_number") or meta.get("title") or ""), edition)
            identities.add((min(aliases, key=lambda alias: (len(alias), alias)), edition))
            reference = s.get("reference") or {}
            if document := reference.get("document_id") or reference.get("standard_id"):
                records.add((reference.get("scope"), document, reference.get("source_sha256")))
        return matches if len(identities) <= 1 and len(records) <= 1 else []


def clause_goals(text):
    standards = [m for m in _STANDARD.finditer(text) if any(ch.isdigit() for ch in m[0])]
    names = list(_NAMED_STANDARD.finditer(text))
    location_request = _OMITTED_LOCATION.sub("", text)
    want_edition = bool(re.search(_EDITION_FIELD, location_request))
    want_page = bool(re.search(_PAGE_FIELD, location_request))
    goals = []
    for clause in _CLAUSE.finditer(text):
        ref = next((m for m in reversed(standards) if m.start() < clause.start()), None)
        if ref is None and len(standards) == 1:
            ref = standards[0]
        scope = text[ref.end():clause.start()] if ref else text[:clause.start()]
        if ref and ref.start() >= clause.start():
            scope = re.split(r"[，。；;\n]", text[ref.end():], maxsplit=1)[0]
        editions = _EDITION.findall(scope)
        if ref and (year := re.match(r"\s*[:：]\s*(\d{4})(?!\d)", scope)):
            editions.insert(0, year[1])
        standard = normalize_number(ref[0].translate(_DASHES)) if ref else ""
        if not standard and (code := list(_EXPLICIT_CODE.finditer(scope))):
            standard = normalize_number(code[-1][1].translate(_DASHES))
        name = next((m for m in reversed(names) if m.end() <= clause.start() and (ref is None or m.end() >= ref.start())), None)
        title = normalize_number(name[1]) if name and not standard else ""
        if opaque := clause["opaque"]:
            if clause["addition"]:
                opaque += "条之" + clause["addition"]
            locators = [(normalize_clause_number(opaque) or opaque, opaque)]
        else:
            groups = _CLAUSE_LIST.split(clause[1])
            locators = [item for index, group in enumerate(groups)
                        for item in _clause_range(group, clause["addition"] if index == len(groups) - 1 else None)]
        goals.extend(ClauseGoal(standard, editions[-1] if editions else "", number, title, spelling, want_edition, want_page)
                     for number, spelling in locators)
    return tuple(dict.fromkeys(goals))


_PUBLIC_STANDARD_SCOPE = re.compile(r"(?:只|仅)\s*(?:查(?:阅)?|检索|查询|读取|用|使用)\s*公共(?:标准库|知识库)")


def public_clause_reads(goals):
    """Keep independent, explicitly scoped standard excerpts in individual work orders."""
    if len(goals) < 2:
        return False
    targets = []
    for goal in goals:
        scope = "\n".join((worker_scope(goal.text), *goal.worker_context))
        if (goal.need != "standard" or goal.output not in {None, "answer", "standard_evidence"}
                or goal.operation not in {None, "read"} or goal.depends_on
                or not _PUBLIC_STANDARD_SCOPE.search(_QUOTED.sub("", scope))):
            return False
        clauses = clause_goals(scope)
        if len(clauses) != 1 or not all((clauses[0].standard, clauses[0].edition, clauses[0].clause)):
            return False
        targets.append((clauses[0].standard, clauses[0].edition, clauses[0].clause))
    return len(set(targets)) == len(targets)


@dataclass(frozen=True)
class StandardCandidateGroup:
    catalog_id: str
    clause_id: str
    scope: Literal["public", "private"]
    clause: ClauseGoal

    @property
    def ids(self):
        return (self.catalog_id, self.clause_id)

    @property
    def scope_name(self):
        return "公共" if self.scope == "public" else "私人"

    @property
    def search_tool(self):
        return f"search_{self.scope}_standards"

    @property
    def read_tool(self):
        return f"read_{self.scope}_standard"

    def permits(self, node, ids):
        return (node.get("expert") == "ndt-standards-expert" and set(ids) == set(self.ids)
                and not any(node.get(field) for field in ("tools", "write_operations", "required_operations", "allow_web",
                                                          "research_id", "research_goals", "web_research_depth", "local_check_action_id")))


_CANDIDATE_LIBRARY = re.compile(r"(公共|私人)(?:标准库|知识库)")
_CANDIDATE_SELECTION = re.compile(r"(?:从|在)(?:已(?:全部)?取齐的|已取得的|上述|所列|本次|这些)?\s*"
                                  r"(?:候选(?:结果|条款|清单)?|检索结果)(?:之?中|内)\s*(?:读取|查看|核验|摘录|选读|引用|查阅)")


def standard_candidate_group(goals):
    """Only a named local directory and an explicit read from that directory can share this dependency."""
    if len(goals) != 2:
        return None
    catalog, original = goals
    if (catalog.depends_on or original.depends_on != (catalog.id,)
            or any(g.need != "standard" or g.operation != "read" or g.output not in {"answer", "standard_evidence"} for g in goals)):
        return None
    if not (_CANDIDATE_SELECTION.search(original.text) and re.search(r"列出|列明|清单|目录", catalog.text)):
        return None
    catalog_scope = "\n".join((worker_scope(catalog.text), *catalog.worker_context))
    local = _CANDIDATE_LIBRARY.search(catalog_scope)
    scopes = {match[1] for goal in goals for text in (worker_scope(goal.text), *goal.worker_context)
              for match in _CANDIDATE_LIBRARY.finditer(text)}
    if not local or scopes != {local[1]}:
        return None
    names = {normalize_number(match[0].translate(_DASHES)) for match in _STANDARD.finditer(catalog_scope)
             if any(ch.isdigit() for ch in match[0])}
    clauses = clause_goals(original.text)
    if len(names) != 1 or len(clauses) != 1:
        return None
    standard, = names
    clause, = clauses
    suffix = re.search(r"[-:]([0-9]{4})$", standard)
    editions = {normalize_standard_edition(year) for year in _EDITION.findall(catalog_scope)}
    if suffix:
        editions.add(suffix[1])
    if len(editions) != 1 or clause.title:
        return None
    edition, = editions
    if ((clause.edition and normalize_standard_edition(clause.edition) != edition)
            or (clause.standard and clause.standard not in standard_number_aliases(standard, edition))):
        return None
    scope = "public" if local[1] == "公共" else "private"
    return StandardCandidateGroup(catalog.id, original.id, scope, replace(clause, standard=standard, edition=edition))


def ground_clauses(answer, goals, sources):
    """On incomplete coverage, render verified originals and explicit per-clause gaps."""
    if not goals:
        return answer
    covered = {goal: goal.sources(sources) for goal in goals}
    unknown = {goal.clause for goal, rows in covered.items() if not rows}
    explicit = clause_goals(answer)
    mentioned = {goal.clause for goal in explicit}
    requested = {g.clause for g in goals}
    unexpected = mentioned - requested - {
        str((s.get("metadata") or {}).get("number")) for s in sources}
    # A bare locator cannot distinguish two editions or standards sharing that locator.
    all_addressed = len(goals) == 1 or (requested <= mentioned and (
        len(requested) == len(goals) or all(g in explicit for g in goals)))
    mismatched_reference = any((ref.standard or ref.edition or ref.title) and not any(ref.matches(s) for s in sources)
                               for ref in explicit if ref.clause not in unknown)
    # A matching locator establishes identity only. Keep concise wording if its
    # substantive text is present in the original for that very same locator.
    sentences = [s.strip() for s in re.split(r"[。！？；;\n]+", answer) if s.strip()]
    def accounted(sentence):
        refs = clause_goals(sentence)
        if len(refs) != 1:
            return False
        ref = refs[0]
        if ref.clause in unknown:
            return bool(re.fullmatch(r"第\s*\d+(?:\.\d+)*\s*条\s*(?:未取得|未查到|未找到|缺少)(?:可核验的?)?原文", sentence))
        match = _CLAUSE.match(sentence)
        if not match:
            return False
        statement = re.sub(r"^(?:要求|规定|指出)?[：:\s]*", "", sentence[match.end():]).strip()
        for target, rows in covered.items():
            if target.clause != ref.clause:
                continue
            for source in rows:
                if not ref.matches(source):
                    continue
                original = str(source.get("content") or "").strip().rstrip("。！？；;")
                if original and original in {sentence, statement}:
                    return True
        return False
    if (not any(g.want_edition or g.want_page or g.spelling != g.clause and g.label not in answer for g in goals)
            and not unexpected and not mismatched_reference and all_addressed and len(requested) == len(goals)
            and unknown <= mentioned and sentences and all(accounted(sentence) for sentence in sentences)):
        return answer
    lines = []
    for goal, rows in covered.items():
        label = " ".join(filter(None, [goal.standard or goal.title, goal.edition + "版" if goal.edition else "", goal.label]))
        if not rows:
            lines.append(f"{label}：匹配到多个标准或版本，请指明所需版本。" if any(goal.matches(s) and str(s.get("content") or "").strip() for s in sources)
                         else f"{label}：本轮未取得可核验原文。")
            continue
        for row in rows:
            meta = row.get("metadata") or {}
            page = _source_page(row)
            edition = goal.edition or str(meta.get("edition") or "")
            edition_label = (edition if edition.endswith("版") else edition + "版") if edition else ("版本待核" if goal.want_edition else "")
            page_label = f"（第 {page} 页）" if page else ("（页码待核）" if goal.want_page else "")
            source_label = " ".join(filter(None, [goal.standard or goal.title or meta.get("standard_number"), edition_label, goal.label]))
            lines.append(source_label + page_label + "：" + str(row.get("content") or "").strip())
    return "\n\n".join(dict.fromkeys(lines))
