"""Check aggregate presentation and format requirements against delivered answers."""

import math
import re
from itertools import groupby

from app.ndt.goal_scope import _FINAL_PRESENTATION, _INDEPENDENT_WORKER_QUOTES, _QUOTED, _ordinal_number, worker_scope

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
