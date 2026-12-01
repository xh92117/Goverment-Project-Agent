"""Resolve an explicitly selected Markdown section to immutable body offsets."""

import re

from app.ndt.document_acceptance import visible_markdown_lines

_EXPLICIT_SECTION = re.compile(
    r"(?:^|[。；;\r\n])\s*(?:请你|请)?\s*(?:仅|只)\s*(?:复核|核验|核对|检查)\s*"
    r"(?:(?:「([^「」\r\n]{1,120})」|“([^“”\r\n]{1,120})”|《([^《》\r\n]{1,120})》)"
    r"\s*(?:这一|这)?(?:章节|一节|节)|第\s*([1-9][0-9]{0,2}(?:\.[0-9]{1,3}){0,3})\s*节)"
    r"(?=$|[\s的，,。；;：:！？!?（(])"
)
_WHOLE_DOCUMENT = re.compile(r"全文|整稿|全稿|整份(?:方案|报告|文稿)")
_ATX = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_CLOSING_HASHES = re.compile(r"[ \t]+#+$")
_NUMBERED_LABEL = re.compile(r"第\s*([1-9][0-9]{0,2}(?:\.[0-9]{1,3}){0,3})\s*节")
_NUMBERED_HEADING = re.compile(r"([1-9][0-9]{0,2}(?:\.[0-9]{1,3}){0,3})(?=$|[ \t、:：]|\.(?![0-9]))")


def explicitly_requested_section(authored_scope: str) -> str | None:
    """Ordinary review keeps whole scope; a quoted heading or section number can opt in."""
    if _WHOLE_DOCUMENT.search(authored_scope):
        return None
    headings = {f"第{match[4]}节" if match[4] else next(value for value in match.groups() if value is not None).strip()
                for match in _EXPLICIT_SECTION.finditer(authored_scope)}
    return next(iter(headings)) if len(headings) == 1 and "" not in headings else None


def section_range(body: str, heading: str) -> dict:
    """Return the exact section, including nested headings, in source coordinates."""
    headings = []
    offset = 0
    for raw, visible in zip(body.splitlines(keepends=True), visible_markdown_lines(body), strict=True):
        if match := _ATX.fullmatch(visible):
            title = _CLOSING_HASHES.sub("", match[2]).strip()
            if title:
                headings.append((offset, len(match[1]), title))
        offset += len(raw)
    numbered = _NUMBERED_LABEL.fullmatch(heading)
    matches = []
    for index, (_, _, title) in enumerate(headings):
        if title == heading:
            matches.append(index)
        elif numbered and (prefix := _NUMBERED_LABEL.match(title) or _NUMBERED_HEADING.match(title)) and prefix[1] == numbered[1]:
            matches.append(index)
    if len(matches) != 1:
        return {"heading": heading, "total": len(body), "issue": "ambiguous" if matches else "missing"}
    index = matches[0]
    start, level, _ = headings[index]
    end = next((position for position, boundary, _ in headings[index + 1:] if boundary <= level), len(body))
    return {"heading": heading, "total": len(body), "start": start, "end": end}
