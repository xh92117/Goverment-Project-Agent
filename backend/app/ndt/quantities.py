"""Finite, source-bound quantity checks; never infer missing units or accuracy."""

import re
from fractions import Fraction

# ponytail: exact rational conversions for these units only. Extend with method
# acceptance cases, not guessed vendor units or tolerance-based fuzzy matching.
UNITS = {
    "mm": ("length", "0.001"), "毫米": ("length", "0.001"),
    "cm": ("length", "0.01"), "厘米": ("length", "0.01"),
    "m": ("length", "1"), "米": ("length", "1"),
    "μm": ("length", "0.000001"), "µm": ("length", "0.000001"),
    "um": ("length", "0.000001"), "微米": ("length", "0.000001"),
    "m/s": ("velocity", "1"), "km/s": ("velocity", "1000"),
    "s": ("time", "1"), "ms": ("time", "0.001"),
    "μs": ("time", "0.000001"), "µs": ("time", "0.000001"), "us": ("time", "0.000001"),
    "Hz": ("frequency", "1"), "kHz": ("frequency", "1000"), "MHz": ("frequency", "1000000"),
    "Pa": ("pressure", "1"), "kPa": ("pressure", "1000"), "MPa": ("pressure", "1000000"),
    "N": ("force", "1"), "kN": ("force", "1000"), "%": ("ratio", "0.01"),
}
NUMBER = r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
QUANTITY = re.compile(r"(?<![A-Za-z0-9_.+-])(" + NUMBER + r")\s*(" +
    "|".join(re.escape(unit) for unit in sorted(UNITS, key=len, reverse=True)) + r")(?![A-Za-z0-9μµ/^²³])")
UNIT_LIKE = re.compile(r"(?<![A-Za-z0-9_.+-])(" + NUMBER + r")\s*([A-Za-zμµ%℃°²³/][A-Za-z0-9μµ%℃°²³/^]*)(?![A-Za-z0-9])")
NON_FINITE = re.compile(r"(?<![A-Za-z0-9_])[-+]?(?:NaN|Infinity|inf)(?=$|[^A-Za-z0-9_]|(?:" +
    "|".join(re.escape(unit) for unit in sorted(UNITS, key=len, reverse=True)) + r")(?![A-Za-z0-9_]))", re.IGNORECASE)


def _plain_text(text):
    return re.sub(r"\*\*([^*\n]+)\*\*|`([^`\n]+)`", lambda m: m[1] if m[1] is not None else m[2], text)


def quantities(text):
    text = _plain_text(text)
    return [{"text": match.group(), "start": match.start(), "end": match.end(),
             "number": match.group(1), "unit": match.group(2), "position_basis": "markdown_plain_text"}
            for match in QUANTITY.finditer(text)]


def _canonical(number, unit):
    dimension, factor = UNITS[unit]
    exponent = re.search(r"[eE]([-+]?\d+)$", number)
    if len(number) > 128 or exponent and (len(exponent[1]) > 5 or abs(int(exponent[1])) > 1000):
        return None
    return dimension, Fraction(number) * Fraction(factor)


def check_quantities(text, citations, evidence):
    """Bind explicit quantities to cited text or value/unit siblings in one object.

    Selecting a number elsewhere in the bundle never supplies a unit. The model
    still reviews object identity and meaning; this checks value/unit equality.
    """
    candidates = {}

    def bind(number, unit, ids):
        canonical = _canonical(number, unit)
        if canonical is not None:
            candidates.setdefault(canonical, ids)

    for citation in citations:
        if citation["scope"] not in {"result", "standard", "plan"}:
            continue
        for value in quantities(citation["text"]):
            bind(value["number"], value["unit"], [citation["evidence_id"]])
        if citation["scope"] != "result" or not re.fullmatch(NUMBER, citation["text"]):
            continue
        # A unit must be in the same structured measurement object, and both
        # leaves must be selected. Never borrow one from another record.
        for unit in citations:
            if (unit["source_index"] == citation["source_index"] and unit["scope"] == "result"
                    and unit["path"][:-1] == citation["path"][:-1]
                    and unit["path"] and unit["path"][-1] == "unit" and unit["text"] in UNITS):
                bind(citation["text"], unit["text"], [citation["evidence_id"], unit["evidence_id"]])
    checked = []
    explicit = quantities(text)
    for quantity in explicit:
        match = candidates.get(_canonical(quantity["number"], quantity["unit"]))
        checked.append({**quantity, "status": "matched" if match else "unbound",
                        "source_ids": match if match else [],
                        "source_paths": [evidence[i]["path"] for i in match] if match else [],
                        "conversion": "exact_rational" if match else None})
    plain_text = _plain_text(text)
    for match in NON_FINITE.finditer(plain_text):
        checked.append({"text": match.group(), "status": "non_finite", "source_ids": [], "source_paths": [], "conversion": None})
    for match in UNIT_LIKE.finditer(plain_text):
        if match.group(2) not in UNITS:
            checked.append({"text": match.group(), "start": match.start(), "end": match.end(),
                "status": "unsupported_unit", "source_ids": [], "source_paths": [], "conversion": None})
    for left, right in zip(explicit, explicit[1:]):
        operator = plain_text[left["end"]:right["start"]].strip()
        if operator not in {"<", "<=", "≤", ">", ">=", "≥", "=", "=="}:
            continue
        a, b = _canonical(left["number"], left["unit"]), _canonical(right["number"], right["unit"])
        valid = a is not None and b is not None and a[0] == b[0]
        if valid:
            valid = {"<": a[1] < b[1], "<=": a[1] <= b[1], "≤": a[1] <= b[1],
                ">": a[1] > b[1], ">=": a[1] >= b[1], "≥": a[1] >= b[1],
                "=": a[1] == b[1], "==": a[1] == b[1]}[operator]
        if not valid:
            checked.append({"text": plain_text[left["start"]:right["end"]], "status": "invalid_comparison",
                "source_ids": [], "source_paths": [], "conversion": None})
    return checked
