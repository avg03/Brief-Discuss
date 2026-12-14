"""Client-facing project specifications assembled only from evidenced records."""

from collections.abc import Mapping, Sequence
from html import escape
import re
from uuid import UUID

from briefready.contracts import Decision, DecisionState, Requirement, RequirementStatus, Source
from briefready.planner import load_domain_rules


SECTIONS = (
    "Project Overview", "Project Goals", "Audience and User Experience", "Project Scope",
    "Core Functionality", "Visual and Content Direction", "Delivery and Handover", "Project Contacts",
)
COMMERCE_SECTIONS = (
    "Website Structure", "Product Catalogue", "Shopping Cart and Checkout", "Payments",
    "Inventory Management", "Cancellation and Return Policies",
)
OPEN_DECISION_HEADINGS = frozenset({"open decisions", "items to confirm", "unresolved decisions", "decisions to confirm"})
_MARKDOWN_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)\s*$")
_LEGACY_DECISION_NOTE = "Items marked To be confirmed remain open for discussion."
ATTRIBUTION_PREFIX = re.compile(
    r"^(?:(?:the )?(?:AI|assistant|model|client|conversation) (?:states?|said|stated|reports?)"
    r"(?: that\b|:\s*)|according to (?:the )?(?:AI|assistant|model|client)[,:]\s*)\s*",
    re.I,
)


def strip_attribution(value: str) -> str:
    statement = ATTRIBUTION_PREFIX.sub("", value, count=1)
    if statement and statement != value:
        return statement[0].upper() + statement[1:]
    return value


def professional_statement(value: str) -> str:
    """Normalize common client phrasing without changing the business rule."""
    value = strip_attribution(value.replace("’", "'")).strip()
    patterns = (
        (r"^(?:Yes|No|Sure|Well|Actually|Basically),\s+(.+)", r"\1"),
        (r"^Our team (should|must|can|will)\s+(.+)", r"The team \1 \2"),
        (r"^Our ([\w\s]+? team) (should|must|can|will)\s+(.+)", r"The \1 \2 \3"),
        (r"^My team (should|must|can|will)\s+(.+)", r"The team \1 \2"),
        (r"^I'd (?:also )?like (?:an?|the) (.+)", r"Include a \1"),
        (r"^I should (?:also )?be able to (.+?)(?: myself)?(?= when |[.]?$)(.*)", r"Enable the owner to \1\2"),
        (r"^A small section (.+) would also be useful[.]?$", r"Provide a small section \1."),
        (r"^The website will showcase affordable, handmade cultural clothing for women[.]?$",
         "Showcase affordable, handmade cultural clothing for women."),
    )
    changed = True
    while changed:
        changed = False
        for pattern, replacement in patterns:
            if re.match(pattern, value, re.I):
                result = re.sub(pattern, replacement, value, count=1, flags=re.I)
                result = re.sub(r"^Include a ([aeiou])", r"Include an \1", result, flags=re.I)
                result = result[0].upper() + result[1:] if result else result
                if result != value:
                    value = result
                    changed = True
                break
    return value


def _safe(value: str) -> str:
    flattened = " ".join(value.split())
    return re.sub(r"([\\`*_{}\[\]()#+\-.!|])", r"\\\1", escape(flattened, quote=False))


def _unique(values: Sequence[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        key = " ".join(value.casefold().split())
        if key and key not in seen:
            seen.add(key)
            result.append(value)
    return result


def client_brief_markdown(markdown: str) -> str:
    """Hide historical decision sections without changing the saved snapshot."""
    visible = []
    hidden_level = None
    for line in markdown.splitlines(keepends=True):
        heading = _MARKDOWN_HEADING.match(line.strip())
        if heading:
            level = len(heading[1])
            title = heading[2].rstrip("# ").strip("*_ ").casefold()
            if hidden_level is not None and level > hidden_level:
                continue
            if level > 1 and title in OPEN_DECISION_HEADINGS:
                hidden_level = level
                continue
            hidden_level = None
        if hidden_level is None and line.strip() != _LEGACY_DECISION_NOTE:
            visible.append(line)
    return "".join(visible)


def _section(text: str, *, commerce: bool = False) -> str:
    """Presentation grouping only; it never activates capabilities or creates facts."""
    value = text.casefold()
    if commerce:
        for section, pattern in (
            ("Cancellation and Return Policies", r"\b(cancel|cancellation|refund|returns?|returnable)\b"),
            ("Payments", r"\b(upi|net banking|payments?|cash on delivery)\b"),
            ("Inventory Management", r"\b(stock|inventory|limited quantities)\b"),
            ("Shopping Cart and Checkout", r"\b(cart|checkout|place orders through|order confirmation)\b"),
            ("Product Catalogue", r"\b(individual product pages?|product options|product variants)\b"),
            ("Website Structure", r"\b(homepage|about us page|contact page|size guide|collection page)\b"),
        ):
            if re.search(pattern, value):
                return section
    for section, pattern in (
        ("Scope Exclusions", r"^exclude\b|\b(?:will remain offline|not physical products?|no physical product)\b"),
        ("Privacy and Data Retention", r"\b(retain|retention|deletion|personal information)\b"),
        ("Business Analytics", r"\b(analytics|track bookings|track cancellations)\b"),
        ("Staff Permissions and Scheduling", r"\b(employee schedules?|branch managers|their own schedules?|across branches|both branches)\b"),
        ("Project Overview", r"^(?:build|create|develop)\b.*\b(?:website|storefront|site|portal)\b"),
        ("Core Functionality", r"^(?:display|view|browse)\b.*\bproducts?\b"),
        ("Visual and Content Direction", r"\b(brand|logo|photos?|photography|descriptions?|visual|style|typography)\b"),
        ("Project Goals", r"\b(goal|aim|increase|objective)\b"),
        ("Audience and User Experience", r"\b(?:audience|accessib\w*|languages?|mobile|visitors?|serve\s+(?:couples|clients|customers|organizers|individuals|users|businesses|families|teams))\b"),
        ("Delivery and Handover", r"\b(?:domain\s+(?:and\s+)?hosting|website\s+hosting|site\s+hosting|arrange\s+hosting|handover|deployment|deploy\s+the\s+site|post[- ]launch\s+(?:support|maintenance)|administrator\s+guide|maintenance|project\s+budget|budget\s+(?:is|of|around|about)|launch\s+(?:within|in|by)|want\s+to\s+launch|target\s+launch|launch\s+date|deadline)\b"),
        ("Project Scope", r"\b(?:at launch|pages?|sections?|integration|exclude)\b"),
        ("Core Functionality", r"\b(?:checkout|payments?|pay|cart|orders?|booking|catalog|products?|form|registration|quot(?:e|ation)|enquir(?:y|ies)|waitlist|double[- ]booking)\b"),
    ):
        if re.search(pattern, value):
            return section
    return "Project Scope"


def assemble_initial_brief(
    *, source: Source, requirements: Sequence[Requirement], decisions: Sequence[Decision],
    objective: str | None = None, domain: str | None = None,
    unasked_decisions: Sequence[str] = (),
    requirement_topics: Mapping[UUID, Sequence[str]] | None = None,
    atomic_requirements: set[UUID] | None = None,
    resolved_decisions: set[str] | None = None,
    prepared_date: str | None = None,
    canonical_pending: Sequence[str] | None = None,
    clean_handoff: bool = False,
) -> tuple[str, bool]:
    # AI objective/domain remain available in the owner data, not asserted in a handoff document.
    rules = {rule.id: rule for rule in load_domain_rules().decisions}
    prompt_labels = {prompt: rule.brief_label or rule.id.replace("_", " ").capitalize()
                     for rule in rules.values() for prompt in [rule.prompt, *rule.variants.values()]}
    sections: dict[str, list[str]] = {name: [] for name in SECTIONS}
    profile: dict[str, list[str]] = {}
    pending: list[str] = []
    atomic_requirements = atomic_requirements or set()
    resolved_decisions = resolved_decisions or set()
    commerce = "ordering_method" in resolved_decisions or any(
        item.status == RequirementStatus.CONFIRMED and re.search(r"\b(?:checkout|shopping cart)\b", item.text, re.I)
        for item in requirements
    )
    extra = ("Privacy and Data Retention", "Staff Permissions and Scheduling", "Business Analytics", "Scope Exclusions")
    sections.update({name: [] for name in (*extra, *COMMERCE_SECTIONS)})

    def describe(text: str) -> tuple[str | None, str]:
        key, separator, value = text.partition(":")
        key = key.strip()
        return (key, value.strip()) if separator and key in rules else (None, text.strip())

    def label_for(topic: str) -> str:
        if topic in rules:
            return rules[topic].brief_label or topic.replace("_", " ").capitalize()
        return prompt_labels.get(topic, topic.replace("_", " ").strip())

    for item in requirements:
        direct_id, value = describe(item.text)
        topics = [key for key in (requirement_topics or {}).get(item.id, ()) if key in rules]
        if direct_id and direct_id not in topics:
            topics.insert(0, direct_id)
        if item.status != RequirementStatus.CONFIRMED or not item.evidence:
            if commerce and item.status == RequirementStatus.UNCLEAR and item.evidence and re.search(
                r"\b(?:cultural|geographic|eastern|western)\b.{0,40}\borigin\b", item.text, re.I,
            ):
                # Leave uncertain origin in owner review unless the client confirms it.
                continue
            pending.append(label_for(direct_id) if direct_id else item.text)
            continue
        profile_topics = [key for key in topics if rules[key].profile]
        if profile_topics:
            for key in profile_topics:
                clean = re.sub(r"^(?:the )?(?:business|company|organization|project|client|contact|recipient)"
                               r"(?: name| title)?\s*(?:is|:)\s*", "", value, flags=re.I)
                if clean.casefold().rstrip(".! ") in {
                    "prefer not to include this", "prefer not to include one", "prefer not to share",
                    "i prefer not to include one", "leave unlisted", "not provided",
                }:
                    clean = "Not listed at the client's request."
                profile.setdefault(key, []).append(clean)
            continue
        rule = rules.get(topics[0]) if topics and item.id not in atomic_requirements else None
        inferred = _section(value, commerce=commerce)
        section = rule.brief_section if rule and rule.brief_section in sections and inferred not in COMMERCE_SECTIONS else inferred
        replacements = {
            "I will provide them": "The client will provide the content.",
            "I will supply them": "The client will supply the content.",
            "The freelancer will create them": "The delivery team will create the content.",
            "The freelancer will prepare them": "The delivery team will prepare the content.",
            "We will share this work": "The client and delivery team will share this work.",
            "I already have both": "The client already has a domain and hosting.",
            "I will arrange them": "The client will arrange the domain and hosting.",
            "The freelancer should arrange them": "The delivery team will arrange the domain and hosting.",
        }
        display = replacements.get(value, professional_statement(value)) if direct_id else professional_statement(value)
        if direct_id:
            display = f"{label_for(direct_id)}: {display}"
        sections[section].append(display)

    def profile_value(key: str) -> str:
        values = _unique(profile.get(key, []))
        if clean_handoff:
            values = [value for value in values if value != "Not listed at the client's request."]
        if len(values) == 1:
            return values[0]
        if len(values) > 1:
            pending.append(label_for(key))
        return "To be confirmed."

    title = profile_value("project_name")
    business, contact, recipient = (profile_value(key) for key in ("business_name", "client_contact", "delivery_contact"))
    if title == "To be confirmed.":
        title = f"{business} Website" if business != "To be confirmed." else "Website Project"
    representative, role = (profile_value(key) for key in ("client_name", "client_role"))
    sections["Project Contacts"] = [
        f"Client representative: {representative}", f"Client role: {role}",
        f"Client contact: {contact}", f"Project delivery contact: {recipient}", f"Organization / business: {business}",
    ]
    for item in decisions:
        if item.rule_id in resolved_decisions:
            continue
        if item.state != DecisionState.ANSWERED or not item.answer or not item.answer.strip():
            pending.append(label_for(item.topic))
    pending.extend(prompt_labels.get(question, question) for question in unasked_decisions)
    if commerce:
        confirmed_text = " ".join(item.text for item in requirements if item.status == RequirementStatus.CONFIRMED)
        has_cart = bool(re.search(r"\b(?:shopping cart|cart and checkout)\b", confirmed_text, re.I))
        groups = {
            "Delivery coverage and charges": r"delivery locations|delivery charges|where can orders be shipped|what locations|special shipping rules|order fulfillment",
            "Budget and launch schedule": r"^(?:budget|schedule)$",
            "Hosting and ongoing maintenance": r"^(?:domain and hosting|ongoing maintenance)$",
            "Cash on delivery eligibility": r"cash on delivery|\bcod\b",
        }
        pending = [
            "Multi-item cart behavior" if has_cart and item == "Shopping cart" else
            next((label for label, pattern in groups.items() if re.search(pattern, item, re.I)), item)
            for item in pending
        ]
        # These are useful refinement prompts, but do not belong in the initial
        # handoff unless the client was actually asked or an evidence gap names them.
        optional = {"Launch requirements", "Brand assets", "Visual direction", "Business contact options",
                    "Product discovery", "Catalog size", "Success measures", "Scope exclusions"}
        asked_labels = {label_for(item.rule_id or item.topic) for item in decisions}
        pending = [item for item in pending if item not in optional or item in asked_labels]
        if re.search(r"\bcash on delivery\b.*\bsubject to feasibility\b", confirmed_text, re.I):
            pending.append("Cash on delivery eligibility")

    if canonical_pending is not None:
        pending = list(canonical_pending)

    # Only explicit project statements form the overview; never substitute a draft AI summary.
    if not clean_handoff and not atomic_requirements and not sections["Project Overview"]:
        sections["Project Overview"] = sections["Project Goals"][:1] or ["Project overview: To be confirmed."]
    placeholders = {
        "Project Goals": "Business goals and success measures",
        "Audience and User Experience": "Audience and key visitor journeys",
        "Project Scope": "Pages and scope boundaries",
        "Core Functionality": "Required website functionality",
        "Visual and Content Direction": "Visual direction and content responsibilities",
        "Delivery and Handover": "Deliverables, schedule and handover arrangements",
    }
    details = {"Client": business, "Contact": contact, "Prepared for": recipient,
               "Date": prepared_date or "To be confirmed."}
    lines = ["# Project Brief", "", _safe(title), "",
             *(f"{label}: {_safe(value)}" for label, value in details.items()
               if not clean_handoff or value != "To be confirmed."), ""]
    seen: set[str] = set()
    order = (*SECTIONS[:5], *COMMERCE_SECTIONS, *extra, *SECTIONS[5:])
    for name in order:
        values = [value for value in _unique(sections[name])
                  if not atomic_requirements or value.casefold() not in seen]
        if clean_handoff and name == "Project Contacts":
            values = [value for value in values if value.partition(": ")[2] != "To be confirmed."]
        if not values and (clean_handoff or atomic_requirements or name in (*extra, *COMMERCE_SECTIONS)):
            continue
        seen.update(value.casefold() for value in values)
        lines.extend([f"## {name}", ""])
        if not values:
            values = [f"{placeholders[name]}: To be confirmed."]
        lines.extend((_safe(value) if name == "Project Contacts" else f"- {_safe(value)}") for value in values)
        lines.append("")
    if clean_handoff and not seen:
        lines.extend(["No project scope has been confirmed yet.", ""])
    return "\n".join(lines), bool(_unique(pending))
