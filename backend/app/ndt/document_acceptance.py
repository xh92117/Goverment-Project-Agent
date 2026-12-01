"""Check document delivery before releasing dependent work."""

import re
from collections import Counter

DOCUMENT_BLOCK = re.compile(r'^:::ndt-document\{kind="(plan|report)"\}[^\S\n]*\n(.*?)^:::[^\S\n]*$', re.M | re.S)
_SPECIMEN_COLUMN = re.compile(r"(?:受检)?(?:试件|样品|构件|工件|桩|测点)(?:编号|编码|标识|ID)|桩号", re.I)
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
_PIPE = re.compile(r"(?<!\\)(?:\\\\)*\|")


def visible_markdown_lines(body):
    """Exclude examples inside fenced/indented code and HTML comments."""
    fence = None
    in_comment = False
    for line in body.splitlines():
        marker = _FENCE.match(line)
        if fence is not None:
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                fence = None
            yield ""
        elif marker and not in_comment:
            fence = marker[1]
            yield ""
        else:
            if in_comment:
                _, end, line = line.partition("-->")
                in_comment = not end
            line = re.sub(r"<!--.*?-->", "", line)
            if "<!--" in line:
                line = line.partition("<!--")[0]
                in_comment = True
            yield line if not line.startswith(("    ", "\t")) else ""


def _cells(line):
    line = line.strip()
    cells = []
    start = 0
    for separator in _PIPE.finditer(line):
        end = separator.end()
        if end > 1:
            cells.append(line[start:end - 1])
        start = end
    if start < len(line):
        cells.append(line[start:])
    return [cell.strip().strip("*\x60").strip().replace(r"\|", "|") for cell in cells]


def _identifier_tables(body):
    lines = list(visible_markdown_lines(body))
    for i, line in enumerate(lines[:-1]):
        if "|" not in line or line.lstrip().startswith(">"):
            continue
        headings, divider = _cells(line), _cells(lines[i + 1])
        if len(headings) != len(divider) or not all(re.fullmatch(r":?-{3,}:?", cell) for cell in divider):
            continue
        columns = [j for j, title in enumerate(headings) if _SPECIMEN_COLUMN.fullmatch(re.sub(r"\s+", "", title))]
        if len(columns) != 1:
            continue
        rows = []
        for row in lines[i + 2:]:
            if "|" not in row or row.lstrip().startswith(">"):
                break
            values = _cells(row)
            column = columns[0]
            rows.append(values[column] if column < len(values) else "")
        yield Counter(rows)


def document_row_issue(body, expected):
    if not expected:
        return None
    tables = list(_identifier_tables(body))
    if not tables:
        return "正文缺少可核验的受检对象表。请使用含试件、桩或测点编号列的表格。"

    required = set(expected)

    def mismatch_size(counts):
        return len(required - counts.keys()) + sum(
            amount - (identifier in required) for identifier, amount in counts.items()
        )

    best = min(tables, key=mismatch_size)
    if mismatch_size(best) == 0:
        return None
    missing = [item for item in expected if item not in best]
    duplicates = [item for item in expected if best[item] > 1]
    unexpected = sum(amount for item, amount in best.items() if item not in required)
    details = []
    if missing:
        details.append("缺少指定编号 " + "、".join(missing[:8]))
    if duplicates:
        details.append("指定编号重复 " + "、".join(duplicates[:8]))
    if unexpected:
        details.append(f"另有 {unexpected} 行编号为空、占位或超出指定范围")
    return "受检对象表未通过核对。" + "。".join(details) + "。"


def missing_document_rows(body, expected):
    return document_row_issue(body, expected) is not None
