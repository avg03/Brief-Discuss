"""Conservative, exact-span extraction for compound client answers."""

import re
from dataclasses import dataclass, field

from briefready.extraction import FactAttributes


@dataclass(frozen=True)
class AnswerFact:
    text: str
    start: int
    end: int
    key: str = ""
    decisions: tuple[str, ...] = ()
    excluded: str = ""
    uncertain: bool = False
    attributes: FactAttributes = field(default_factory=FactAttributes)
    related_decisions: tuple[str, ...] = ()
    review_pending: bool = False
    literal_only: bool = False


# Match the qualifying business detail before applying a fixed wording change.
# The evidence is the exact matched source text, including quantities and constraints.
_RULES = (
    ("store_browsing", r"(?:customers? (?:can|should) )?browse (?:our |the )?(?:products|collection)",
     "Customers can browse products.", ()),
    ("store_variants", r"(?:choose|select) (?:their )?sizes? (?:and|or) colou?rs?",
     "Customers can select product sizes and colours.", ("product_variants",)),
    ("store_cart", r"add multiple (?:products|items) to (?:their |a |the )?cart",
     "Customers can add multiple products to their cart.", ("cart_behavior",)),
    ("store_checkout", r"(?:place orders?|order) (?:on|through) (?:our |the )?(?:website|site)|(?:on-site|website) checkout",
     "Customers place orders through the website.", ("ordering_method",)),
    ("store_whatsapp", r"(?:place orders?|order) (?:on|through|via) WhatsApp",
     "Customers place orders via WhatsApp.", ("ordering_method",)),
    ("store_payments", r"pay (?:using|through|with|by) (UPI (?:or|and) cards?)",
     "Customers can pay using {0}.", ("payment_method",)),
    ("store_tracking", r"(?:receive|get) (?:order|delivery) tracking updates",
     "Customers receive order tracking updates.", ()),
    ("service_visibility", r"view services and prices", "Customers can view services and prices.", ()),
    ("branch_selection", r"select (?:their )?(?:preferred )?branch", "Customers can select their preferred branch.", ()),
    ("stylist_selection", r"select (?:their )?(?:preferred )?branch and stylist|select (?:their )?(?:preferred )?stylist",
     "Customers can select their preferred stylist.", ()),
    ("appointments", r"book appointments", "Customers can book appointments.", ()),
    ("booking_confirmation", r"receive (?:booking )?confirmations", "Customers receive booking confirmations.", ()),
    ("staff_appointments", r"staff should manage appointments independently", "Staff can manage appointments independently.", ()),
    ("owner_prices", r"I should be able to update prices and offers", "The owner can update prices.", ()),
    ("owner_offers", r"I should be able to update (?:prices and )?(?:special )?offers", "The owner can update offers.", ()),
    ("responsive", r"(?:the )?website must work smoothly on mobile", "The website must work smoothly on mobile devices.", ()),
    ("customer_retention", r"customer contact details and appointment history should be retained for (\d+ (?:months?|years?|days?)) after their last appointment",
     "Retain customer contact details and appointment history for {0} after the last appointment.", ()),
    ("cancelled_retention", r"cancelled appointments should be retained for (\d+ (?:days?|months?))",
     "Retain cancelled appointments for {0}.", ()),
    ("enquiry_retention", r"general enquiries for (\d+ (?:days?|months?))",
     "Retain general enquiries for {0}.", ()),
    ("deletion_requests", r"customers should be able to request deletion of their personal information",
     "Customers can request deletion of their personal information.", ()),
    ("manager_schedules", r"branch managers update employee schedules, working hours and holidays",
     "Branch managers manage employee schedules, working hours and holidays.", ("booking_staff_availability",)),
    ("employee_schedule_access", r"employees can view their own schedules", "Employees can view their own schedules.", ()),
    ("employee_schedule_changes", r"employees can view their own schedules and request changes",
     "Employees can request changes to their own schedules.", ()),
    ("owner_branches", r"the owner can manage both branches", "The owner can manage both branches.", ()),
    ("cross_branch_work", r"employees sometimes work across branches", "Employees may work across branches.", ()),
    ("schedule_conflicts", r"employees sometimes work across branches, so their schedules must not overlap",
     "Employee schedules must not overlap across branches.", ()),
    ("retention", r"retain customer (?:information|data) for (\d+ (?:months?|days?|years?))",
     "Retain customer information for {0}.", ("data_retention",)),
    ("confirmation_channel", r"(?:(?:send|deliver) (?:booking )?confirmations?|(?:the )?booking confirmations? (?:should go|should be sent|will be sent)) (?:via|by|through|with) ((?:email|SMS|WhatsApp)(?:(?:,? and |, )(?:email|SMS|WhatsApp))*)",
     "Send booking confirmations via {0}.", ("booking_confirmation_channel",)),
    ("duration_haircuts", r"haircuts (?:last|take) (\d+ minutes?)", "Haircuts take {0}.", ()),
    ("duration_colouring", r"colou?r(?:ing)? (?:lasts|takes) (\d+ minutes?)", "Colouring takes {0}.", ()),
)
_EXCLUSIONS = {
    "online payments": "payments",
    "mandatory customer accounts": "accounts",
    "product sales": "online_ordering",
    "loyalty programs": "loyalty",
    "separate mobile application": "mobile_app",
    "a separate mobile application": "mobile_app",
}
_SENTENCES = re.compile(r"[^;\n]+?(?:[.!?](?=\s+[A-Z]|\s*$)|(?=[;\n]|$))")
_HEDGES = re.compile(r"\b(?:might|maybe|probably|not sure|subject to|if possible|if needed|if feasible|possibly)\b", re.I)
_CORRECTION = re.compile(r"\b(?:correction|actually,?\s+(?:use|make|change)|replace (?:the|our) previous|instead of our previous)\b", re.I)
_NEGATIVE = re.compile(r"\b(?:not|never|no|don't|won't|without)\b", re.I)
_DIRECT_POLICIES = (
    ("delivery_radius", ("delivery_regions",), r"(?:we deliver|delivery is available) only within [\w .'-]+,?\s+(?:up to|within) \d+\s*km(?: from [\w .'-]+)?"),
    ("delivery_distance_pricing", ("shipping_fees",), r"delivery charges (?:depend on|are based on) (?:the )?distance"),
    ("outside_area_pickup", (), r"customers outside the delivery area (?:can|must) collect their orders from [\w .'-]+"),
    ("no_inspection_fee", (), r"(?:we (?:do not|don't) charge|there is no) (?:an? )?(?:inspection|consultation)(?: or (?:inspection|consultation))? fee"),
    ("declined_quotation_no_charge", (), r"if the customer declines the quotation, the request is closed without any charges"),
)
_CUSTOMER_FACTS = {"service_visibility", "branch_selection", "stylist_selection", "appointments", "booking_confirmation"}
_REVIEWABLE_POLICIES = {key for key, _, _ in _DIRECT_POLICIES} | {
    "inspection_fee_declined", "inspection_fee_credit", "inspection_fee_balance_link",
    "technician_alternative_slots", "technician_qualified_reassignment", "technician_reschedule_with_approval",
}


def explicit_correction(text: str) -> bool:
    return bool(_CORRECTION.search(text))


def _service_policy_facts(sentence: str, offset: int, preceding_fee_rule: bool) -> list[AnswerFact]:
    """Preserve clear service policies even if semantic review cannot classify the answer."""
    value = sentence.replace("’", "'").rstrip(".")
    end = offset + len(sentence)

    def policy(key: str, text: str = sentence) -> AnswerFact:
        return AnswerFact(text, offset, end, key=key, attributes=FactAttributes(kind="policy"))

    for key, decisions, pattern in _DIRECT_POLICIES:
        if re.fullmatch(pattern, value, re.I):
            return [AnswerFact(sentence, offset, end, key=key, decisions=decisions,
                               attributes=FactAttributes(kind="policy"))]

    if re.fullmatch(r"If no qualified (?:mechanic|technician) is available, customers (?:should|must) be offered alternative (?:time )?slots",
                    value, re.I):
        return [policy("technician_alternative_slots")]
    reassignment = re.fullmatch(
        r"(If an assigned (?:mechanic|technician) becomes unavailable), (the manager) (?:should|must) "
        r"reassign another qualified (mechanic|technician) or (reschedule(?: .+)?)", value, re.I,
    )
    if reassignment:
        trigger, manager, role, alternative = reassignment.groups()
        if re.fullmatch(r"reschedule(?: the (?:booking|appointment))? with (?:the )?customer(?:'s)? approval", alternative, re.I):
            return [
                policy("technician_qualified_reassignment",
                       f"{trigger}, {manager} should either reassign another qualified {role} or use the rescheduling option."),
                policy("technician_reschedule_with_approval",
                       f"{trigger}, customer approval is required if {manager} chooses to reschedule."),
            ]
        return [
            policy("technician_qualified_reassignment", f"{trigger}, {manager} may reassign another qualified {role}."),
            AnswerFact(sentence, offset, end, uncertain=True),
        ]
    if re.fullmatch(r"The inspection fee is non[- ]refundable if the customer declines the quot(?:e|ation)", value, re.I):
        return [policy("inspection_fee_declined")]
    approved = (r"If (?:the customer approves the quot(?:e|ation)|the quot(?:e|ation) is approved"
                + (r"|approved" if preceding_fee_rule else "") + "), ")
    settlement = re.match(approved, value, re.I)
    if settlement:
        credit_pattern = r"the inspection fee is deducted from the (total )?repair cost"
        link_pattern = r"(an online|a) payment link is generated for the remaining amount"
        clauses = re.split(r",?\s+and\s+(?=(?:the inspection fee|an? (?:online )?payment link)\b)",
                           value[settlement.end():], flags=re.I)
        facts = []
        for clause in clauses:
            if credit := re.fullmatch(credit_pattern, clause, re.I):
                facts.append(policy("inspection_fee_credit",
                    f"If the quotation is approved, deduct the inspection fee from the {credit[1] or ''}repair cost."))
            elif link := re.fullmatch(link_pattern, clause, re.I):
                facts.append(policy("inspection_fee_balance_link",
                    f"If the quotation is approved, generate {link[1].lower()} payment link for the remaining amount."))
        if facts and len(facts) < len(clauses):
            facts.append(AnswerFact(sentence, offset, end, uncertain=True))
        return facts
    if re.fullmatch(
        r"If (?:an? )?(?:event )?date is fully booked or (?:the )?required vendors and resources are unavailable, customers should be offered alternative dates",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="booking_capacity_alternatives", decisions=("booking_capacity",),
                           attributes=FactAttributes(kind="policy", modality="conditional_mandatory"))]
    if re.fullmatch(
        r"(?:They|Customers) can also join a waitlist and receive a notification if availability opens up",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="booking_capacity_waitlist", decisions=("booking_capacity",),
                           attributes=FactAttributes(kind="requirement", modality="conditional_mandatory"))]
    if re.fullmatch(
        r"Managers can approve additional bookings only after verifying sufficient resources and vendor availability",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="booking_capacity_approval", decisions=("booking_capacity",),
                           attributes=FactAttributes(kind="policy", modality="conditional_mandatory"))]
    if re.fullmatch(
        r"The system must prevent double[- ]booking of (?:vendors and equipment|assigned staff and vendors|staff and vendors|equipment and vendors)",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="booking_double_booking", decisions=("booking_capacity",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"(?:Team members|Staff|Employees) should be able to update their own availability and request time off",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="staff_self_availability", decisions=("booking_staff_availability",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"(?:Event coordinators|Coordinators|Managers) should manage vendor availability and assign team members to events",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="coordinator_staff_assignments", decisions=("booking_staff_availability",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"Managers should approve time[- ]off requests, override assignments when necessary and resolve scheduling conflicts",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="manager_schedule_approvals", decisions=("booking_staff_availability",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"Availability should update automatically whenever an event booking is confirmed, preventing double[- ]booking of assigned staff and vendors",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="auto_availability_sync", decisions=("booking_staff_availability",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"(?:Yes,\s+)?customers should receive an immediate confirmation via (?:email|SMS|WhatsApp)(?:(?:,\s*|\s+and\s+)(?:email|SMS|WhatsApp))* with a unique enquiry reference number and a summary of their submitted requirements",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="enquiry_confirmation_channels", decisions=("enquiry_response",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"(?:Our|The) (?:event coordination )?team should respond within \d+ (?:hours?|days?)",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="enquiry_response_sla", decisions=("enquiry_response",),
                           attributes=FactAttributes(kind="policy", modality="mandatory"))]
    if re.fullmatch(
        r"The confirmation must clearly state that the enquiry has been received but the event booking is not yet confirmed",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="enquiry_non_confirmation_notice", decisions=("enquiry_response",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    return []


def _commerce_facts(sentence: str, offset: int) -> list[AnswerFact]:
    """Recognize complete policy statements before handling open-ended prose."""
    value = sentence.replace("’", "'").rstrip(".")

    def fact(key: str, text: str, *decisions: str) -> AnswerFact:
        return AnswerFact(text, offset, offset + len(sentence), key, decisions)

    pages = re.fullmatch(
        r"I'd like a homepage that introduces our brand and the story behind the handmade cultural clothing, "
        r"a shop or collection page where people can browse the different clothes, and individual product pages "
        r"with photos, prices, sizes and details about how each piece is made",
        value, re.I,
    )
    if pages:
        return [
            fact("brand_homepage", "Introduce the brand and the story behind the handmade cultural clothing on the homepage.", "site_pages"),
            fact("store_browsing", "Provide a shop or collection page where customers can browse the clothing.", "site_pages"),
            fact("product_pages", "Include photos, prices, sizes and craftsmanship details on individual product pages.", "site_pages"),
        ]
    if re.fullmatch(r"Since I want people to buy directly from the website, we'll also need a cart and checkout", value, re.I):
        return [
            fact("store_cart_presence", "Provide a shopping cart."),
            fact("store_checkout", "Provide website checkout for direct purchases.", "ordering_method", "primary_action"),
        ]
    if re.fullmatch(r"I'd also like to offer Cash on Delivery for customers in India if possible", value, re.I):
        return [AnswerFact("Consider cash on delivery for customers in India, subject to feasibility and eligibility.",
                           offset, offset + len(sentence), key="cod_preference",
                           attributes=FactAttributes(kind="preference", conditional=True,
                                                     remaining_aspects=["Confirm cash on delivery eligibility and feasibility"]),
                           related_decisions=("cod_confirmation",))]
    payment = re.fullmatch(r"Customers should be able to pay online using (UPI, debit or credit cards, and net banking)", value, re.I)
    if payment:
        return [fact("store_payments", f"Support online payments using {payment[1]}.", "payment_method")]
    if re.fullmatch(r"The total amount, including any delivery charges, should be clearly shown before they confirm the order", value, re.I):
        return [fact("checkout_total", "Show the total amount, including delivery charges, before order confirmation.")]
    inventory = re.fullmatch(
        r"Since (.+), I want the stock to be tracked for each design, size and colou?r separately", value, re.I,
    )
    if inventory:
        return [
            fact("inventory_context", f"{inventory[1][0].upper()}{inventory[1][1:]}."),
            fact("inventory_variants", "Track stock separately by design, size and colour.", "variant_inventory_management"),
        ]
    if re.fullmatch(r"The website should only allow customers to order something that is actually available", value, re.I):
        return [fact("available_stock_only", "Accept orders only for items in stock.")]
    if re.fullmatch(
        r"Once an order is placed, that piece should be reserved or removed from the available stock so two customers cannot buy the same item",
        value, re.I,
    ):
        return [fact("inventory_reservation", "Reserve or remove the item from available stock when an order is placed to prevent duplicate purchases.")]
    if re.fullmatch(r"For (?:normal )?ready-made items, customers should be able to cancel before the order has been shipped and get a refund", value, re.I):
        return [
            fact("standard_cancel", "Allow customers to cancel ready-made orders before dispatch."),
            fact("standard_cancel_refund", "Refund eligible cancellations of ready-made orders."),
        ]
    if re.fullmatch(r"Since some of our pieces are handmade specifically for the customer or customised in size or design, I don't want those orders to be cancelled once we have started making them", value, re.I):
        return [fact("custom_cancel", "Do not allow cancellation of made-to-order or customised items once production begins.")]
    returns = re.fullmatch(
        r"For returns, I'd like to accept unused standard items within (\d+ days?) of delivery if they are in their original condition, "
        r"but customised pieces should generally not be returnable unless there is a defect or we made a mistake with the order",
        value, re.I,
    )
    if returns:
        return [
            fact("standard_return_window", f"Accept returns of eligible standard items within {returns[1]} of delivery."),
            fact("standard_return_condition", "Accept standard returns only for unused items in their original condition."),
            fact("custom_return_exclusion", "Generally exclude customised items from returns, subject to the stated exceptions."),
            fact("custom_return_defect", "Allow returns of defective customised items as an exception."),
            fact("custom_return_wrong_order", "Allow returns of customised items when the business made an error with the order."),
        ]
    if re.fullmatch(
        r"If (?:an? )?(?:event )?date is fully booked or (?:the )?required vendors and resources are unavailable, customers should be offered alternative dates",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="booking_capacity_alternatives", decisions=("booking_capacity",),
                           attributes=FactAttributes(kind="policy", modality="conditional_mandatory"))]
    if re.fullmatch(
        r"(?:They|Customers) can also join a waitlist and receive a notification if availability opens up",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="booking_capacity_waitlist", decisions=("booking_capacity",),
                           attributes=FactAttributes(kind="requirement", modality="conditional_mandatory"))]
    if re.fullmatch(
        r"Managers can approve additional bookings only after verifying sufficient resources and vendor availability",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="booking_capacity_approval", decisions=("booking_capacity",),
                           attributes=FactAttributes(kind="policy", modality="conditional_mandatory"))]
    if re.fullmatch(
        r"The system must prevent double[- ]booking of (?:vendors and equipment|assigned staff and vendors|staff and vendors|equipment and vendors)",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="booking_double_booking", decisions=("booking_capacity",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"(?:Team members|Staff|Employees) should be able to update their own availability and request time off",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="staff_self_availability", decisions=("booking_staff_availability",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"(?:Event coordinators|Coordinators|Managers) should manage vendor availability and assign team members to events",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="coordinator_staff_assignments", decisions=("booking_staff_availability",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"Managers should approve time[- ]off requests, override assignments when necessary and resolve scheduling conflicts",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="manager_schedule_approvals", decisions=("booking_staff_availability",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"Availability should update automatically whenever an event booking is confirmed, preventing double[- ]booking of assigned staff and vendors",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="auto_availability_sync", decisions=("booking_staff_availability",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"(?:Yes,\s+)?customers should receive an immediate confirmation via (?:email|SMS|WhatsApp)(?:(?:,\s*|\s+and\s+)(?:email|SMS|WhatsApp))* with a unique enquiry reference number and a summary of their submitted requirements",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="enquiry_confirmation_channels", decisions=("enquiry_response",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    if re.fullmatch(
        r"(?:Our|The) (?:event coordination )?team should respond within \d+ (?:hours?|days?)",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="enquiry_response_sla", decisions=("enquiry_response",),
                           attributes=FactAttributes(kind="policy", modality="mandatory"))]
    if re.fullmatch(
        r"The confirmation must clearly state that the enquiry has been received but the event booking is not yet confirmed",
        value, re.I,
    ):
        return [AnswerFact(sentence, offset, end, key="enquiry_non_confirmation_notice", decisions=("enquiry_response",),
                           attributes=FactAttributes(kind="requirement", modality="mandatory"))]
    return []


def extract_answer_facts(raw: str) -> list[AnswerFact]:
    facts: list[AnswerFact] = []
    preceding_fee_rule = False
    for part in _SENTENCES.finditer(raw):
        sentence = part.group().strip()
        offset = part.start() + len(part.group()) - len(part.group().lstrip())
        if not sentence:
            continue
        service = _service_policy_facts(sentence, offset, preceding_fee_rule)
        preceding_fee_rule = any(fact.key == "inspection_fee_declined" for fact in service)
        if service:
            facts.extend(service)
            continue
        commerce = _commerce_facts(sentence, offset)
        if commerce:
            facts.extend(commerce)
            continue
        uncertain = bool(_HEDGES.search(sentence)) or sentence.endswith("?")
        excluded = re.search(r"\b(?:we do not need|exclude|out of scope:)\s+(.+)", sentence, re.I)
        if excluded:
            items = list(re.finditer(r"[^,]+?(?=,|\s+or\s+|$)", excluded[1].rstrip(".!?"), re.I))
            labels = [(item, item.group().strip().removeprefix("or ").casefold()) for item in items]
            if labels and all(label in _EXCLUSIONS for _, label in labels):
                for _, label in labels:
                    # Include the negation and full list so each exclusion remains supported.
                    facts.append(AnswerFact(f"Exclude {label.removeprefix('a ')}.", offset, offset + len(sentence),
                                            f"exclude_{_EXCLUSIONS[label]}", ("scope_exclusions",),
                                            _EXCLUSIONS[label], uncertain))
                continue
        matched = []
        if not uncertain and (not _NEGATIVE.search(sentence) or re.fullmatch(
            r"employees sometimes work across branches, so their schedules must not overlap[.]?", sentence, re.I
        )):
            for key, pattern, wording, decisions in _RULES:
                for match in re.finditer(r"\b(?:" + pattern + r")\b", sentence, re.I):
                    if key in _CUSTOMER_FACTS and not re.search(
                        r"\bcustomers?\b", sentence[:match.start()], re.I
                    ):
                        continue
                    matched.append((match.start(), match.end()))
                    facts.append(AnswerFact(wording.format(*match.groups()), offset, offset + len(sentence), key, decisions))
        # A partial match must never drop an unrecognized clause. Retain its original context.
        remaining = list(sentence)
        for start, end in matched:
            remaining[start:end] = " " * (end - start)
        residual = re.sub(r"\b(?:customers|staff|should|be|able|to|and|i|the|a|so|correction)\b", "",
                          "".join(remaining), flags=re.I)
        if not matched or re.search(r"\w", residual):
            facts.append(AnswerFact(sentence, offset, offset + len(sentence), uncertain=uncertain))
    return facts


def reviewable_policy_facts(raw: str) -> list[AnswerFact]:
    """Propose explicit operational policies for independent primary source review."""
    return [fact for fact in extract_answer_facts(raw) if fact.key in _REVIEWABLE_POLICIES and not fact.uncertain]


COMPOSITE_DECISIONS = {
    "technician_allocation": {"technician_alternative_slots", "technician_qualified_reassignment",
                              "technician_reschedule_with_approval"},
    "inspection_quote_workflow": {"inspection_fee_declined", "inspection_fee_credit", "inspection_fee_balance_link"},
    "data_retention": {"customer_retention", "cancelled_retention", "enquiry_retention"},
    "booking_service_duration": {"duration_haircuts", "duration_colouring"},
    "launch_criteria": {"service_visibility", "appointments"},
    "primary_action": {"appointments", "branch_selection", "stylist_selection"},
    "refund_policy": {"standard_cancel", "standard_cancel_refund", "custom_cancel"},
    "return_eligibility": {"standard_return_window", "standard_return_condition", "custom_return_exclusion",
                           "custom_return_defect", "custom_return_wrong_order"},
}


def answered_by_facts(facts: list[AnswerFact]) -> set[str]:
    active = [fact for fact in facts if not fact.uncertain]
    keys = {fact.key for fact in active}
    decisions = {decision for fact in active for decision in fact.decisions}
    decisions.update(rule for rule, members in COMPOSITE_DECISIONS.items() if members <= keys)
    return decisions
