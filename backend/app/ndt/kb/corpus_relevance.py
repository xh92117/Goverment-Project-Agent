"""Rank natural-language evidence by corpus specificity and question coverage."""

import math
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable
from itertools import zip_longest

from app.ndt.kb.corpus_query import text_support

_WORD = re.compile(r"[\u3400-\u9fff]+|[a-z][a-z0-9]*")
_BREAK = re.compile(r"[,，。！？!?；;：:\n]+")
_NEGATED = re.compile(r"^(?:不是|而不是|并非|不考虑)")
_MAX_TERMS = 384
_GRAM_WEIGHT = {2: 1.0, 3: 1.6, 4: 2.2}


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _terms(text: str, widths: tuple[int, ...] = (2, 3, 4)) -> list[str]:
    terms = []
    for word in _WORD.findall(text):
        if word.isascii():
            if len(word) >= 2:
                terms.append(word)
        else:
            for width in widths:
                terms.extend(word[index:index + width] for index in range(len(word) - width + 1))
    return list(dict.fromkeys(terms))


def _query_parts(query: str, widths: tuple[int, ...] = (2, 3, 4)) -> list[set[str]]:
    pieces = [part.strip() for part in _BREAK.split(_normalize(query)) if len(part.strip()) >= 3]
    active = [part for part in pieces if not _NEGATED.match(part)] or pieces or [_normalize(query)]
    if len(active) > 16:
        active = [active[index * (len(active) - 1) // 15] for index in range(16)]
    streams = [_terms(part, widths) for part in active]
    budget = list(dict.fromkeys(term for column in zip_longest(*streams) for term in column if term))[:_MAX_TERMS]
    chosen = set(budget)
    return [chosen.intersection(stream) for stream in streams]


def _patterns(terms: set[str]) -> list[re.Pattern]:
    patterns = []
    for width in (2, 3, 4):
        grams = sorted(term for term in terms if not term.isascii() and len(term) == width)
        if grams:
            patterns.append(re.compile("(?=(" + "|".join(map(re.escape, grams)) + "))"))
    words = sorted((term for term in terms if term.isascii()), key=lambda term: (-len(term), term))
    if words:
        patterns.append(re.compile(r"(?<![a-z0-9])(" + "|".join(map(re.escape, words)) + r")(?![a-z0-9])"))
    return patterns


def _idf(frequencies: Counter, documents: int) -> dict[str, float]:
    return {term: math.log1p((documents - count + 0.5) / (count + 0.5)) *
            (1.0 if term.isascii() else _GRAM_WEIGHT[len(term)]) for term, count in frequencies.items()}


def rank_source_evidence(
    query: str, rows: Iterable[tuple[int, str, str]], shortlist: set[int], grounded: set[int],
    semantic_scores: dict[int, float], *, limit: int, recover_empty: bool = False,
) -> list[tuple[int, float]]:
    """Reorder a bounded shortlist using authorized clause and heading frequencies."""
    parts = _query_parts(query)
    # Derive anchors from the whole question using the same balanced budget as
    # ranking, rather than the recall route's shorter prefix-biased term list.
    supports = text_support(query, sorted(set().union(*_query_parts(query, (6,))))) if recover_empty else None
    patterns = _patterns(set().union(*parts))
    body_df, heading_df = Counter(), Counter()
    matches = {}
    documents = total_length = 0
    for row_id, text, heading in rows:
        body, metadata = _normalize(text), _normalize(heading)
        length = max(1, len(body))
        documents += 1
        total_length += length
        body_terms = [term for pattern in patterns for term in pattern.findall(body)]
        header_terms = {term for pattern in patterns for term in pattern.findall(metadata)}
        body_df.update(set(body_terms))
        heading_df.update(header_terms)
        if row_id in shortlist:
            matches[row_id] = (length, Counter(body_terms), header_terms, bool(supports and supports(body)))
    if not documents or not matches:
        return []
    body_weights, heading_weights = _idf(body_df, documents), _idf(heading_df, documents)
    part_budgets = [(part, sum(body_weights.get(term, 0.0) for term in sorted(part))) for part in parts]
    average_length = total_length / documents
    ranked = []
    for row_id, (length, body, heading, strong_anchor) in matches.items():
        if not body:
            continue
        length_cost = 1.2 * (0.35 + 0.65 * length / average_length)
        lexical = sum(body_weights[term] * count * 2.2 / (count + length_cost) for term, count in sorted(body.items()))
        lexical += 0.18 * sum(heading_weights[term] for term in sorted(heading))
        coverage = [
            (sum(body_weights[term] for term in sorted(part & body.keys()))
             + 0.20 * sum(heading_weights[term] for term in sorted(part & heading))) / budget
            for part, budget in part_budgets if budget
        ]
        average = sum(coverage) / len(coverage) if coverage else 0.0
        tail = coverage[-1] if coverage else 0.0
        # Empty-pool recovery requires direct source phrases, not similarity alone.
        # Keep the established admission rule for already supported result sets.
        if row_id not in grounded and not strong_anchor and not (
            not recover_empty and average >= 0.035 and tail >= 0.05 and semantic_scores.get(row_id, 0.0) >= 0.50
        ):
            continue
        balance = 0.25 + 0.75 * min(average, tail) / (max(coverage) + 0.01) if len(coverage) > 1 else 1.0
        ranked.append((row_id, lexical * balance))
    ranked.sort(key=lambda item: (-item[1], item[0]))
    if not ranked:
        return []
    # A noticeably weaker tail should not be used to fill an arbitrary Top-K.
    return [item for item in ranked[:limit] if item[1] >= 0.70 * ranked[0][1]]
