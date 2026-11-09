"""Bounded query terms and evidence-backed ranking for broad corpus searches."""

import re
from collections.abc import Callable
from itertools import zip_longest

_WORD = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+")
_CODE = re.compile(r"[a-z]+\d+[a-z0-9]*")
_TERM_LIMIT = 80
_CJK = re.compile(r"[\u4e00-\u9fff]+")


def query_terms(query: str) -> list[str]:
    lower = query.lower()
    terms = dict.fromkeys(lower.split())
    for chunk in _CJK.findall(lower):
        terms[chunk] = None
        # Short Chinese words must survive the bounded term budget for questions.
        for length in (2, 3, 4, 8):
            for start in range(len(chunk) - length + 1):
                terms[chunk[start:start + length]] = None
    return list(terms)[:_TERM_LIMIT]


def lexical_scorer(query: str, terms: list[str]):
    phrase = query.lower().strip()
    weights = [(term, len(term) ** 2) for term in terms]
    total = sum(weight for _, weight in weights) or 1

    def score(content: str, title: str) -> float:
        body, heading = content.lower(), title.lower()
        exact = 2.0 if phrase and phrase in body else 0.0
        coverage = sum(weight for term, weight in weights if term in body) / total
        title_coverage = sum(weight for term, weight in weights if term in heading) / total
        return exact + coverage + 0.25 * title_coverage

    return score


def source_context(text: str, query: str, limit: int) -> tuple[str, int]:
    """Locate a verbatim query passage in an unsplit source."""
    if len(text) <= limit:
        return text, 0
    terms = query_terms(query[:256])
    paragraphs = re.finditer(r"\S[\s\S]*?(?=\n\s*\n|\Z)", text)
    best, score = None, 0
    for paragraph in paragraphs:
        value = paragraph.group().lower()
        weight = sum(len(term) ** 2 for term in terms if term in value)
        if weight > score:
            best, score = paragraph, weight
    if best is None:
        return text[:limit], 0
    if len(best.group()) <= limit:
        start = best.start() - (limit - len(best.group())) // 2
    else:
        value = best.group().lower()
        term = max((term for term in terms if term in value), key=len)
        start = best.start() + value.index(term) - limit // 3
    start = max(0, min(start, len(text) - limit))
    return text[start:start + limit], start


def _window_terms(window: str) -> list[str]:
    by_width = []
    for width in (4, 2, 3, 8):
        grams = []
        last = len(window) - width
        for offset in range(last + 1):
            start = offset // 2 if offset % 2 == 0 else last - offset // 2
            grams.append(window[start:start + width])
        by_width.append(grams)
    return [term for group in zip_longest(*by_width) for term in group if term] or [window]


def balanced_terms(query: str, original: list[str]) -> list[str]:
    if len(original) < _TERM_LIMIT:
        return original
    streams = []
    for word in _WORD.findall(query.lower()):
        if word.isascii():
            streams.append([word])
            continue
        # Overlap adjacent windows so a phrase crossing a boundary can survive.
        for start in range(0, max(1, len(word) - 7), 8):
            streams.append(_window_terms(word[start:start + 15]))
    if len(streams) > 20:
        streams = [streams[index * (len(streams) - 1) // 19] for index in range(20)]
    return list(dict.fromkeys(term for group in zip_longest(*streams) for term in group if term))[:_TERM_LIMIT]


def text_support(query: str, terms: list[str]) -> Callable[[str], bool]:
    words = _WORD.findall(query.lower())
    short = words[0] if len(words) == 1 else ""
    anchors = {term for term in terms if len(term) >= 3 and _WORD.fullmatch(term) and not term.isdecimal()}
    if 2 <= len(short) <= 5 and not short.isdecimal():
        anchors.add(short)
    if not anchors:
        return lambda body: False
    pattern = re.compile("|".join(re.escape(term) for term in sorted(anchors, key=lambda term: (-len(term), term))))

    def supports(body: str) -> bool:
        found = set()
        for match in pattern.finditer(body.lower()):
            term = match.group()
            if len(term) >= 6 or term == short or _CODE.fullmatch(term):
                return True
            found.add(term)
            if len(found) >= 2:
                return True
        return False

    return supports


def broad_order(keyword: list[int], fused: list[int], semantic: list[int], *, pool: int, limit: int,
                supported: Callable[[int], bool], require_support: bool = True) -> list[int]:
    shortlist = list(dict.fromkeys([*fused[:pool * 2], *keyword[:pool], *semantic]))
    grounded = {row for row in shortlist if supported(row)}
    allowed = grounded if require_support else set(shortlist)
    keyword_top = set(keyword[:limit])
    protected = [row for row in keyword[:limit] if row in grounded][:(limit + 1) // 2]
    rest = [row for row in shortlist if row in allowed and row not in protected]
    open_slots = limit - len(protected)
    # Reserve at most one supplement with textual support among the leading vector hits.
    challengers = [row for row in semantic[:limit] if row in grounded and row not in keyword_top]
    if open_slots and challengers and not set(challengers).intersection(rest[:open_slots]):
        supplement = challengers[0]
        rest.remove(supplement)
        rest.insert(open_slots - 1, supplement)
    return protected + rest
