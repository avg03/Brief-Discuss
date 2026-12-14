"""Semantic number, currency, and timeline normalization for evidence-grounded checks."""

import re

_DIGIT_PATTERN = re.compile(r"\d+(?:,\d+)*(?:\.\d+)?")
_WORD_NUMBERS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
    "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40,
    "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "dozen": 12,
}
_SCALES = {
    "hundred": 100,
    "thousand": 1_000,
    "k": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "million": 1_000_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
}
_WORD_PHRASE = re.compile(
    r"\b(?:(?P<tens>twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[-\s]+(?P<ones>one|two|three|four|five|six|seven|eight|nine))?|"
    r"(?P<single>zero|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|dozen))\b",
    re.I,
)
_SCALED_DIGIT = re.compile(
    r"\b(?P<base>\d+(?:,\d+)*(?:\.\d+)?)\s*(?P<scale>lakhs?|lacs?|crores?|thousand|million|hundred|k)\b",
    re.I,
)
_UNCERTAIN = re.compile(
    r"\b(?:maybe|perhaps|possibly|might|not sure|unsure|tbd|to be (?:confirmed|decided)|tentative)\b",
    re.I,
)

WRITTEN_NUMBER_PATTERN = (
    r"(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[-\s]+(?:one|two|three|four|five|six|seven|eight|nine))?|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|dozen)"
)

_BUDGET_RE = re.compile(
    r"(?P<span>\b(?:project\s+)?budget\b[^.!?\n]{0,24}?(?:(?:₹|Rs\.?|rupees?|INR|USD|EUR|GBP|CAD|AUD|dollars?|euros?|pounds?|[$€£])\s*)?"
    r"(?:\d+(?:,\d+)*(?:\.\d+)?(?:\s*(?:lakhs?|lacs?|crores?|thousand|million|k))?|"
    + WRITTEN_NUMBER_PATTERN
    + r"(?:\s+(?:lakhs?|lacs?|crores?|thousand|million))?)"
    r"(?:\s*(?:rupees?|rs\.?|INR|USD|EUR|GBP|CAD|AUD|dollars?|euros?|pounds?))?)",
    re.I,
)
_TIMELINE_RE = re.compile(
    r"(?P<span>\b(?:launch|go\s+live|deliver(?:y)?|complete(?:d)?|ready|deadline|timeline)\b"
    r"(?:\s+(?:within|in|by|around|about|over|within\s+about|in\s+around|after|before))?\s+"
    r"(?:(?:\d+(?:\.\d+)?|"
    + WRITTEN_NUMBER_PATTERN
    + r")\s+(?:days?|weeks?|months?|years?)|"
    r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\s+\d{1,2}(?:st|nd|rd|th)?(?:\s*,?\s*\d{4})?|"
    r"\d{4}-\d{2}-\d{2}))",
    re.I,
)


def _format_num(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return f"{value:g}"


def canonical_numbers(text: str) -> set[str]:
    """Return normalized numeric tokens including comma-stripped numbers, number words, and Indian/K scales."""
    found: set[str] = set()
    for token in _DIGIT_PATTERN.findall(text):
        cleaned = token.replace(",", "")
        if "." in cleaned:
            cleaned = cleaned.rstrip("0").rstrip(".") or "0"
        else:
            cleaned = cleaned.lstrip("0") or "0"
        found.add(cleaned)
    for match in _WORD_PHRASE.finditer(text):
        if match.group("tens"):
            total = _WORD_NUMBERS[match.group("tens").casefold()]
            if match.group("ones"):
                total += _WORD_NUMBERS[match.group("ones").casefold()]
        else:
            total = _WORD_NUMBERS[match.group("single").casefold()]
        found.add(str(total))
    for match in _SCALED_DIGIT.finditer(text):
        base = float(match.group("base").replace(",", ""))
        scale = _SCALES[match.group("scale").casefold()]
        found.add(_format_num(base * scale))
    return found


def numbers_supported(claim_text: str, evidence_text: str) -> bool:
    """Return True when every numeric value in claim_text is supported by evidence_text."""
    return canonical_numbers(claim_text) <= canonical_numbers(evidence_text)


def extract_budget_and_timeline(text: str) -> tuple[str | None, str | None]:
    """Extract exact non-uncertain budget and timeline spans when NLU leaves them unset."""
    budget = None
    timeline = None
    for clause in re.split(r"[.!?\n;]+", text):
        if not clause.strip() or _UNCERTAIN.search(clause):
            continue
        if budget is None:
            m_b = _BUDGET_RE.search(clause)
            if m_b:
                budget = m_b.group("span").strip(" ,.")
        if timeline is None:
            m_t = _TIMELINE_RE.search(clause)
            if m_t:
                timeline = m_t.group("span").strip(" ,.")
    return budget, timeline
