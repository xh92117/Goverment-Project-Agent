"""Resolve standard and clause references against observed source passages."""

import re
from dataclasses import dataclass, field, replace
from typing import Literal

from app.ndt.goal_scope import _DASHES, _STANDARD, worker_scope
from app.ndt.kb.retrieval import normalize_number, normalize_standard_edition, standard_number_aliases

_LOCATOR_PART = r"(?:[\dA-Za-zＡ-Ｚａ-ｚ零〇一二两三四五六七八九十百千万亿壹贰叁肆伍陆柒捌玖拾佰仟廿卅甲乙丙丁某×?？]+|待定|未知|若干)"
_LOCATOR = re.compile(rf"{_LOCATOR_PART}(?:[.．]{_LOCATOR_PART})*")
_CLAUSE_LIST = re.compile(r"、|，|,|以及|和|与|及")
# Keep a single explicitly delimited, unfamiliar identifier as a gap. Ordinary measure words
# such as “第一份报告” and “第一个条件” do not introduce a clause identifier.
_OPAQUE_LOCATOR = r"(?![零〇一二两三四五六七八九十百千\d]+(?:个|份|步|次|页|项|章|节|批|组|种))[^第条的\s，,、。；;：:！？()（）《》]{1,24}"
_CLAUSE = re.compile(rf"第\s*(?:({_LOCATOR.pattern}(?:\s*(?:条\s*)?(?:{_CLAUSE_LIST.pattern}|至|到|[~～–—-])\s*(?:第\s*)?{_LOCATOR.pattern})*)"
                     rf"|(?P<opaque>{_OPAQUE_LOCATOR}))\s*条(?!件)(?:之(?P<addition>{_LOCATOR_PART}))?")
_EDITION = re.compile(r"(\d{4})\s*(?:年)?版")
_NAMED_STANDARD = re.compile(r"《([^》\n]+)》")
_EXPLICIT_CODE = re.compile(r"(?:标准(?:编号|号)|标准\s+)\s*[为是：:\s]*([A-Za-z][A-Za-z0-9@_/.－—–:+-]*(?:\s+[A-Z]*\d[\w./－—–:-]*)?)")
_HAN_DIGITS = str.maketrans("零〇一二两三四五六七八九壹贰叁肆伍陆柒捌玖拾佰仟", "001223456789123456789十百千")
_HAN_ORDINAL = re.compile(r"(?:([1-9])千)?(?:0?([1-9])百)?(?:0?([1-9]?)十)?(?:0?([1-9]))?")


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


def clause_goals(text, *, location=()):
    want_edition, want_page = "edition" in location, "page" in location
    standards = [m for m in _STANDARD.finditer(text) if any(ch.isdigit() for ch in m[0])]
    names = list(_NAMED_STANDARD.finditer(text))
    goals = []
    for clause in _CLAUSE.finditer(text):
        ref = next((m for m in reversed(standards) if m.start() < clause.start()), None)
        if ref is None and len(standards) == 1:
            ref = standards[0]
        scope = text[ref.end():clause.start()] if ref else text[:clause.start()]
        if ref and ref.start() >= clause.start():
            scope = text[ref.end():]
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


def public_clause_reads(goals):
    """Keep independent, explicitly scoped standard excerpts in individual work orders."""
    if len(goals) < 2:
        return False
    targets = []
    for goal in goals:
        scope = "\n".join((worker_scope(goal.text), *goal.worker_context))
        if (goal.need != "standard" or goal.output not in {None, "answer", "standard_evidence"}
                or goal.operation not in {None, "read"} or goal.depends_on
                or goal.constraints.get("library") != "public"):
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


def standard_candidate_group(goals):
    """Only a named local directory and an explicit read from that directory can share this dependency."""
    if len(goals) != 2:
        return None
    catalog, original = goals
    if (catalog.depends_on or original.depends_on != (catalog.id,)
            or any(g.need != "standard" or g.operation != "read" or g.output not in {"answer", "standard_evidence"} for g in goals)):
        return None
    catalog_scope = "\n".join((worker_scope(catalog.text), *catalog.worker_context))
    scope = catalog.constraints.get("library")
    if not scope or scope != original.constraints.get("library"):
        return None
    names = {normalize_number(match[0].translate(_DASHES)) for match in _STANDARD.finditer(catalog_scope)
             if any(ch.isdigit() for ch in match[0])}
    clauses = clause_goals(original.text, location=original.constraints.get("location", ()))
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
    return StandardCandidateGroup(catalog.id, original.id, scope, replace(clause, standard=standard, edition=edition))


def ground_clauses(answer, goals, sources):
    """On incomplete coverage, render verified originals and explicit per-clause gaps."""
    if not goals:
        return answer
    covered = {goal: goal.sources(sources) for goal in goals}
    # Prefer verbatim verified text. Format locations from the source metadata.
    if len(goals) == 1:
        goal, = goals
        if not goal.want_page and not goal.want_edition and any(answer == s["content"] for s in covered[goal]):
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
