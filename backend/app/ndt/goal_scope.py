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
USER_SUPPLEMENT = "\n用户补充："
_WORK_STEP = "\n本次执行原请求中的步骤："
_SOURCE_CONTEXT = "\n仅用于识别所指来源的用户原文："


def plan_worker_task(task, definition, step_offset):
    """Present the assigned step before the request that authorizes its scope."""
    if type(step_offset) is not int or step_offset <= 0 or not definition.startswith(_WORK_STEP, step_offset) or not task.startswith(definition):
        return task
    scope, step = definition[:step_offset], definition[step_offset + len(_WORK_STEP):]
    return "本节点的执行步骤：\n" + step + task[len(definition):] + "\n原计划范围与限制：\n" + scope


CatalogField = Literal["title", "english_title", "publication_date", "implementation_date"]
_CATALOG_FIELDS: dict[CatalogField, str] = {
    "title": r"(?:中文)?(?:标准)?名称",
    "english_title": r"英文(?:标准)?名称",
    "publication_date": r"发布日期",
    "implementation_date": r"实施日期|生效日期",
}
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


def standard_catalog_fields(text, *, inherited_identifier=None, fields=()):
    identifier = catalog_record_identifier(text) or inherited_identifier
    if identifier and fields and set(fields) <= _CATALOG_FIELDS.keys():
        return CatalogFieldRequest(identifier, frozenset(fields))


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
                fields=goal.constraints.get('catalog_fields'), inherited_identifier=catalog_record_identifier(goal.source_context)) for goal in goals]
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


_LOCAL_SOURCES_ONLY = re.compile(
    r"(?:不要|不用|不得|禁止|不必|无需|不允许)\s*(?:联网|上网|使用(?:公开网页|外部来源))|"
    r"(?<!不)(?:只|仅)(?:限|用|查|能|依赖|使用|查询|检索|依据)*\s*(?:本地|知识库)|"
    r"\b(?:offline only|local sources only|do not (?:browse|search the web))\b", re.I)
_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|《[^》]*》|"[^"\n]*"')
_LEAD_ONLY = re.compile(r"(?:^|[，,。；;\n])\s*(?:(?:以下|下面|后面)(?:内容|信息|材料)?(?:只|仅)?(?:留在|保留在|供|给)"
                        r"(?:主会话|主智能体)|(?:仅供|只供)(?:主会话|主智能体)(?:使用|查看)?|"
                        r"(?:keep (?:the )?following (?:in|for) (?:the )?(?:lead|parent)(?: chat)?|(?:lead|parent)[ -]only))\s*[:：]", re.I)


def _lead_only_boundary(text):
    masked = _QUOTED.sub(lambda m: "字" * len(m[0]), text)
    return _LEAD_ONLY.search(masked)


def worker_scope(text):
    boundary = _lead_only_boundary(text)
    return text[:boundary.start()].strip() if boundary else text


def local_sources_only(text):
    return bool(_LOCAL_SOURCES_ONLY.search(_QUOTED.sub("", worker_scope(text))))


_PROHIBITED_OPERATION = (r"(?:联网|检索|保存|写文件|新建|创建|修改|更新|提交|发送|发布|删除|"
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
_INDEPENDENT_WORKER_QUOTES = re.compile(
    _QUOTED.pattern + r"|```[\s\S]*?(?:```|$)|`[^`\n]*`|(?:^|\n)[ \t]*>[^\n]*"
)


_STANDARD = re.compile(r"(?<![A-Za-z0-9])(?:[A-Z][A-Z0-9]*(?:[/－—–-][A-Z0-9]+)+(?:\s+(?!\d{4}\s*年?版)[A-Z]*\d+[.\d－—–-]*)?|[A-Z]{1,12}\s*\d+[.\d－—–-]*)", re.I)
_DASHES = str.maketrans("－—–", "---")


def takeover_reference(goals, plan_id):
    matches = []
    for goal in goals:
        if goal.need not in {"project", "unclassified"} or goal.operation != "execute_plan":
            continue
        ids = {value.lower() for value in _PLAN_ID.findall(worker_scope(goal.text))}
        if ids == {plan_id}:
            matches.append((goal.id, "id"))
        elif not ids and (selection := goal.constraints.get("plan_selection")):
            matches.append((goal.id, selection))
    return matches[0] if len(matches) == 1 else (None, None)
