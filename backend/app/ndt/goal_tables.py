"""Check aggregate presentation and format requirements against delivered answers."""

import math
import re
from itertools import groupby

from app.ndt.goal_scope import _INDEPENDENT_WORKER_QUOTES, worker_scope
from app.ndt.reports import internal_field_names


def shared_table_requirements(goals):
    if len(goals) < 2 or any(g.constraints.get("table") != "shared" or g.output != "answer"
                              or (g.delivery_target or {}).get("kind") == "conversation_file" for g in goals):
        return {}
    shared = set.intersection(*(set(g.delivery_requirements) for g in goals))
    return {text: "" for kind, text in shared if kind == "output"}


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
    if blank_rows is not None and (len(values) != blank_rows or any(any(row) for row in values)):
        return None
    return "\n".join(lines)


_INTEGER_EQUALITY = re.compile(
    r"(?<![a-zA-Z0-9_.,+*/÷×^%＝=-])([0-9]{1,15}(?:[+*×-][0-9]{1,15}){1,7})"
    r"[=＝](-?[0-9]{1,18})(?![a-zA-Z0-9_.+*/÷×^%％＝=-]|,[0-9])"
)


def _calculation_issue(summary):
    """Check explicit integer sums of products in the worker's own calculation note."""
    unquoted = re.sub(r"‘[^’\n]*’|'[^'\n]*'", " ", _INDEPENDENT_WORKER_QUOTES.sub(" ", summary))
    for match in _INTEGER_EQUALITY.finditer(re.sub(r"[ \t]", "", unquoted).replace("−", "-")):
        expression, stated = match.groups()
        terms = expression.replace("-", "+-").replace("×", "*").split("+")
        actual = sum(math.prod(map(int, term.split("*"))) for term in terms)
        if actual != int(stated):
            return (f"summary 中的整数等式 {match[0]} 不成立，左侧计算结果为 {actual}。"
                "请对照上游数据核实各项，修正 summary 和 result_body 后重交，不要改写上游。")


def metadata_display_allowed(key, excerpt, inputs):
    """A display exception must cite the field itself in the final user's instruction."""
    if not excerpt or not any(excerpt in _INDEPENDENT_WORKER_QUOTES.sub("", value) for value in inputs):
        return False
    if key == "show_field_names":
        return "字段名" in excerpt or "field names" in excerpt.lower()
    label = "".join(excerpt.split()).lower()
    return "project_id" in label or "项目id" in label or "项目编号" in label


def _project_summary_issue(goals, goal, config, body, project_id):
    if goal.get("work_order") != "final":
        return None
    upstream = {goal["id"]}
    while more := {dep for g in goals if g["id"] in upstream for dep in g.get("depends_on", ())} - upstream:
        upstream.update(more)
    if not any(g["id"] in upstream and g.get("need") == "project" for g in goals):
        return None
    inputs = [worker_scope(goal["text"]), *goal.get("worker_context", ())]
    request = "\n".join(_INDEPENDENT_WORKER_QUOTES.sub("", text) for text in inputs)
    show_id = metadata_display_allowed("show_project_id", config.get("show_project_id"), inputs)
    if project_id and project_id in body and project_id not in request and not show_id:
        return "请将未要求的系统项目标识移到 summary，正文只保留用户所需的业务编号。"
    if not metadata_display_allowed("show_field_names", config.get("show_field_names"), inputs):
        fields = internal_field_names(body) - internal_field_names(request)
        if show_id:
            fields.discard("project_id")
        paths = re.findall(r"(?<![a-zA-Z0-9_])(?:registered_inputs|metadata)\.[a-zA-Z_][a-zA-Z0-9_.]*", body)
        if fields or any(path.rstrip(".") not in request for path in paths):
            return "请将未要求的系统字段和操作名移到 summary，重交用户可读的正文。"


def summary_format_issue(goals, goal_ids, body, *, project_id=None, summary=""):
    """Check user-facing content and explicit formats before sealing the worker's original."""
    if len(goal_ids) != 1:
        return None
    goal = next((g for g in goals if g["id"] == goal_ids[0]), None)
    if not goal or goal["output"] != "answer" or (goal.get("delivery_target") or {}).get("kind") == "conversation_file":
        return None
    config = goal.get("constraints", {})
    if issue := _project_summary_issue(goals, goal, config, body, project_id):
        return issue
    if count := config.get("list_count"):
        items = re.findall(r"^[ \t]*(?:[-*+][ \t]+|\d+(?:[)）、]|\.(?!\d)))[ \t]*(.+)$", body, re.M)
        found = sum(bool(item.strip(" \t-*—")) for item in items)
        if found != count:
            return f"列表含 {found} 项，请按约定交付 {count} 项。"
    if config.get("table") == "only" and _sole_answer_table(body, config.get("blank_rows")) != body.strip():
        return "请只提交约定的表格。"
    if count := config.get("table_sentences"):
        table = _sole_answer_table(body, None)
        notes = body.strip().removeprefix(table or "")
        sentences = [s for s in re.split(r"[。！？!?]+|\.(?=\s|$)|\n+", notes) if s.strip()]
        if not table or "|" in notes or len(sentences) != count:
            return f"请先提交一份表格，表后只写 {count} 句说明。"
    if (fields := config.get("fields_only")) and "|" in body:
        table = _sole_answer_table(body, None)
        if not table or table != body.strip() or _markdown_table_rows(table.splitlines())[0] != fields:
            return "请只列约定的字段，其他说明移到 summary。"
    return _calculation_issue(summary)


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
