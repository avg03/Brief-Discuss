"""Match explicit, stand-alone intake labels in the unchanged client source."""

import re
from dataclasses import dataclass


_LABELS = {
    "project name": "project_name",
    "project title": "project_name",
    "business name": "business_name",
    "company name": "business_name",
    "organization name": "business_name",
    "client name": "client_name",
    "client representative": "client_name",
    "client role": "client_role",
    "brief contact": "client_contact",
    "contact to include in the brief": "client_contact",
    "prepared for": "delivery_contact",
    "brief recipient": "delivery_contact",
    "target audience": "target_audience",
    "business goal": "project_goal",
    "project goal": "project_goal",
    "required pages": "site_pages",
    "site languages": "site_languages",
    "budget": "budget",
    "launch date": "timeline",
    "timeline": "timeline",
    "launch timeline": "timeline",
    "target launch": "timeline",
}
_FIELD = re.compile(
    r"(?:^|(?<=;))[ \t]*(?:[-*][ \t]+)?(?P<label>" + "|".join(_LABELS)
    + r")[ \t]*:[ \t]*(?P<value>[^;\r\n]+)", re.I | re.M,
)
_UNCERTAIN = re.compile(
    r"\?|\b(?:maybe|might|probably|tentative|unsure|not sure|to be (?:confirmed|decided)|tbd|unknown|"
    r"if|unless|subject to|depending on)\b",
    re.I,
)


@dataclass(frozen=True)
class LabeledDetail:
    rule_id: str
    value: str
    quote: str
    ambiguous: bool


def labeled_details(source: str) -> list[LabeledDetail]:
    details: list[tuple[str, str, str, bool]] = []
    values: dict[str, set[str]] = {}
    for match in _FIELD.finditer(source):
        rule_id = _LABELS[match["label"].casefold()]
        value = match["value"].strip()
        if not value or len(value) > 500:
            continue
        key = " ".join(value.casefold().rstrip(".").split())
        if not key or key in values.setdefault(rule_id, set()):
            continue
        values[rule_id].add(key)
        ambiguous = bool(_UNCERTAIN.search(value)) or key in {"n/a", "none", "not provided"}
        if rule_id == "budget":
            amount = re.search(
                r"(?:[$€£₹]|\b(?:USD|EUR|GBP|INR|CAD|AUD|RS\.?|RUPEES?|DOLLARS?|EUROS?|POUNDS?)\b)",
                value, re.I,
            ) and re.search(r"\d", value)
            ambiguous |= not (amount or key in {"no fixed budget", "no spending limit"})
        if rule_id == "timeline":
            from briefready.numeric_normalization import WRITTEN_NUMBER_PATTERN

            ambiguous |= not bool(re.search(
                rf"\d|\b(?:before|by|ahead of|after)\s+\w+|\b{WRITTEN_NUMBER_PATTERN}\s+(?:days?|weeks?|months?|years?)\b",
                value, re.I,
            ))
        if rule_id == "client_contact":
            # Only labels explicitly about the brief qualify. A website contact stays separate.
            ambiguous |= not bool(re.search(r"@|\d{3}|(?:prefer|do) not (?:to )?include|leave unlisted", value, re.I))
        details.append((rule_id, value, source[match.start("label"):match.end("value")].rstrip(), ambiguous))
    return [LabeledDetail(rule_id, value, quote, ambiguous or len(values[rule_id]) > 1)
            for rule_id, value, quote, ambiguous in details]
