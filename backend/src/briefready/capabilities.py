"""Conservative activation hints from reviewed, confirmed requirement wording."""

import re
from collections.abc import Iterable
from functools import lru_cache

from briefready.dependency_graph import GraphDefinition
from briefready.models import RequirementRecord


_PATTERNS = {
    "checkout": re.compile(r"\b(checkout|check out|pay(?:ment)? on (?:the )?(?:site|website))\b", re.I),
    "catalog": re.compile(r"\b(catalog|product (?:listing|detail|page)|products online)\b", re.I),
    "online_ordering": re.compile(r"\b(orders? online|order(?:ing)? (?:on|through) (?:the )?(?:site|website))\b", re.I),
    "whatsapp_ordering": re.compile(r"\b(orders? (?:go|through|via|by) (?:through )?whatsapp|whatsapp orders?)\b", re.I),
    "booking": re.compile(r"\b(book(?:ing)? (?:a )?(?:table|appointment|slot)|reservation)\b", re.I),
    "contact_form": re.compile(r"\b(contact|enquiry|inquiry) form\b", re.I),
    "registration": re.compile(r"\bregistration (?:form|page|process)|\bregister for (?:an? |the )?event\b", re.I),
    "multilingual": re.compile(r"\b(multilingual|translations?|English and Hindi|Hindi and English)\b", re.I),
    "delivery": re.compile(r"\b(delivery|shipping|ship orders|pick[ -]?up and drop[ -]?off)\b", re.I),
}
_NEGATION = re.compile(r"\b(no|not|without|do not|don't|does not|doesn't)\b", re.I)


def _positive_match(text: str, pattern: re.Pattern[str]) -> bool:
    for match in pattern.finditer(text):
        prefix = text[max(0, match.start() - 35):match.start()]
        if not _NEGATION.search(prefix):
            return True
    return False


def derive_capabilities(requirements: Iterable[RequirementRecord]) -> set[str]:
    capabilities: set[str] = set()
    for requirement in requirements:
        metadata = requirement.decision_coverage or {}
        if requirement.status != "confirmed" or (metadata.get("conditional") and metadata.get("kind") == "preference"):
            continue
        excluded = (requirement.decision_coverage or {}).get("excluded_capability")
        if excluded:
            capabilities.add(f"exclude:{excluded}")
            if excluded == "online_ordering":
                capabilities.add("no_ordering")
            continue
        text = _COD.sub("", requirement.text)
        for capability, pattern in _PATTERNS.items():
            if _positive_match(text, pattern):
                capabilities.add(capability)
        normalized = text.casefold().replace("_", " ")
        if re.search(r"\b(?:no (?:online )?ordering (?:is )?(?:needed|required)|"
                     r"(?:do not|don't) (?:need|want) (?:any )?(?:online )?ordering)\b", text, re.I):
            capabilities.add("no_ordering")
        _, separator, answer = normalized.partition("ordering method:")
        if separator and answer.strip().rstrip(".") in {"whatsapp", "whatsapp only"}:
            capabilities.update({"whatsapp_ordering", "whatsapp_only"})
        if re.search(r"\b(?:all|only)\b.{0,35}\borders?\b.{0,35}\bwhatsapp\b", text, re.I) or (
            "ordering method" in text.casefold() and "whatsapp" in text.casefold() and "only" in text.casefold()
        ):
            capabilities.add("whatsapp_only")
    if "exclude:online_ordering" in capabilities:
        capabilities.difference_update({"checkout", "online_ordering", "whatsapp_ordering", "delivery"})
    return capabilities


_CLAUSE_BREAK = re.compile(r"[.!?;\n]|\b(?:but|however|instead)\b", re.I)
_EXCLUSION = re.compile(
    r"\b(?:no|without|never|exclude[sd]?|not (?:need|want|include|support)|"
    r"don't (?:need|want|include|support)|out of scope)\b", re.I,
)
_UNCERTAINTY = re.compile(r"\b(?:maybe|might|possibly|if needed|if possible|if feasible|considering|not sure)\b", re.I)
_AREA_DELIVERY = re.compile(r"\b(?:delivery|deliver|ship|shipping)\s+(?:to|in|within|across|outside)\s+[\w-]+", re.I)
_NO_INSPECTION_FEE = re.compile(
    r"\b(?:(?:no|without|do not charge|don't charge)\s+(?:an?\s+)?(?:inspection|consultation)"
    r"(?:\s+or\s+(?:inspection|consultation))?\s+(?:fee|charge)|"
    r"(?:inspection|consultation)\s+(?:fee|charge)\s+(?:is\s+)?(?:waived|free|not charged))\b", re.I,
)
_COD = re.compile(r"\bcash on delivery\b", re.I)
WEBSITE_MAINTENANCE = re.compile(
    r"\b(?:website|site|technical)\s+(?:maintenance|support|backups?)\b|"
    r"\b(?:maintain|support|back\s+up)\s+(?:the\s+|our\s+|my\s+)?(?:website|site)\b|"
    r"\bpost[- ]launch (?:support|maintenance)\b", re.I,
)


@lru_cache(maxsize=512)
def _alias_pattern(aliases: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)(?:" + "|".join(re.escape(alias) for alias in sorted(aliases, key=len, reverse=True)) + r")(?!\w)", re.I)


def simulation_capabilities(
    statement: str, evidence: list[str], graph: GraphDefinition,
) -> tuple[set[str], set[str]]:
    """Require wording support in current evidence and retain explicit negative scope."""
    deterministic = set.intersection(*[
        derive_capabilities([RequirementRecord(status="confirmed", text=text)])
        for text in (statement, " ".join(evidence))
    ])
    # The word "delivery" inside a payment-method name does not define shipping.
    if not all(_PATTERNS["delivery"].search(_COD.sub("", text)) for text in (statement, " ".join(evidence))):
        deterministic.discard("delivery")
    active = {key for key in deterministic if key not in {"whatsapp_only", "no_ordering"}}
    excluded: set[str] = set()
    for node in graph.nodes:
        if node.kind != "capability" or not node.aliases:
            continue
        if node.id == "inspection_fee" and any(_NO_INSPECTION_FEE.search(quote) for quote in evidence):
            excluded.add(node.id)
            continue
        pattern = WEBSITE_MAINTENANCE if node.id == "maintenance" else _alias_pattern(tuple(node.aliases))
        affirmed = False
        for quote in evidence:
            for clause in _CLAUSE_BREAK.split(quote):
                for match in pattern.finditer(clause):
                    prefix = clause[:match.start()]
                    suffix = clause[match.end():]
                    if _EXCLUSION.search(prefix) or re.match(
                        r"\s+(?:is|are)\s+(?:excluded|out of scope|not (?:needed|required|in scope))", suffix, re.I,
                    ):
                        if node.id != "delivery" or not _AREA_DELIVERY.search(clause):
                            excluded.add(node.id)
                    elif not _UNCERTAINTY.search(clause):
                        affirmed = True
        if affirmed and pattern.search(statement):
            active.add(node.id)
        elif any(pattern.search(quote) for quote in evidence):
            active.discard(node.id)
    if deterministic & {"whatsapp_only", "no_ordering"}:
        excluded.add("checkout")
    if "no_ordering" in deterministic:
        excluded.update({"online_ordering", "whatsapp_ordering"})
    return active - excluded, excluded


def has_branch_evidence(capability: str, quotes: list[str], graph: GraphDefinition) -> bool:
    if capability not in {"inspection_pricing", "inspection_fee"}:
        return True
    matched, _ = simulation_capabilities(" ".join(quotes), quotes, graph)
    return capability in matched

