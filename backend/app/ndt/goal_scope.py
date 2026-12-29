"""User-authored limits, identifiers, numbering and worker-visible request scopes."""

import re
from dataclasses import dataclass
from typing import Literal

from app.ndt.kb.retrieval import normalize_number
from app.ndt.roles import EXPERT_DRAFT_KINDS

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


_PROHIBITED_OPERATION = (r"(?:联网|检索|保存|新建|创建|修改|更新|提交|发送|发布|删除|"
                         r"(?:启动|执行|运行|进行)分析|填(?:写)?估计值)")
_EXECUTION_PROHIBITION = re.compile(
    rf"\s*(?:不要|不得|禁止|不)\s*{_PROHIBITED_OPERATION}"
    rf"(?:\s*(?:、|，|,|或|及|和|并)\s*(?:不要|不得|禁止|不)?\s*{_PROHIBITED_OPERATION})*"
    r"\s*(?:(?:任何|项目|当前项目的)?(?:内容|数据|资料|成果|文件|文稿|结果))?\s*[。！!]?")


def operation_prohibition(text):
    return bool(_EXECUTION_PROHIBITION.fullmatch(text))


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



_ACCESS_LIMIT = re.compile(
    r"(?!.*(?:请|如何|怎样|怎么|能否|可否|是否|为何|为什么|申请|确认|检查|判断|说明|提供|给出|建议|吗|呢))"
    r"(?:本次|本轮|当前|现有|该)(?:运行|测试|工作|本地|远程|用户)?(?:环境|设备|账号|账户|系统|平台|会话)"
    r"(?:已经|已|暂时|尚|仍)?(?:断开|关闭|禁用|缺少|无(?!法)|没有|未开通|未配置|不具备)"
    r"[\w -]{0,20}(?:权限|访问|许可|授权|连接|网络|功能|能力|插件|组件|接口|驱动|[A-Za-z]{2,12})")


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


_CONVERSATION_REPLY = re.compile(r"(?:在|于)?(?:对话|会话|回复)(?:里|中|内)(?:只|仅)?(?:报|列|给出|说明|写|答|输出|呈现)")
_FINAL_PRESENTATION = re.compile(
    r"(?:^|[，,。；;\n])\s*(?:请)?(?:最终|最后|统一)(?:只|仅)?(?:用|以|整理成|合并为)"
    r"(?P<form>[^，,。；;\n]{1,80})(?:交付|输出|呈现|返回|作答|回答)(?=$|[，,。；;！!\n])")


_STANDARD = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z][A-Z0-9]*(?:[/－—–-][A-Z0-9]+)+(?:\s+(?!\d{4}\s*年?版)[A-Z]*\d+[.\d－—–-]*)?|[A-Z]{1,12}\s*\d+[.\d－—–-]*)", re.I)
_DASHES = str.maketrans("－—–", "---")
